"""Isolated sandbox review model. No routes, provider calls, or production grants.

The caller must supply a trusted server-side provider adapter and bind accounts
from verified authentication. UTC day and immediate cancellation denial are
provisional test assumptions pending product policy review.
"""
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone

from membership_catalog import PLANS


class ReviewStore:
    def __init__(self, path):
        self.path = str(path)
        with self.transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS subscriptions (
                id TEXT PRIMARY KEY, customer TEXT NOT NULL, plan TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'UNVERIFIED', paid_until INTEGER NOT NULL DEFAULT 0)""")
            db.execute("""CREATE TABLE IF NOT EXISTS events (
                id TEXT PRIMARY KEY, subscription TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS cases (
                customer TEXT NOT NULL, id TEXT NOT NULL, fingerprint TEXT NOT NULL,
                day TEXT NOT NULL, PRIMARY KEY(customer,id))""")

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.path, timeout=30)) as db:
            with db:
                db.execute("BEGIN IMMEDIATE")
                yield db

    def bind(self, subscription, customer, plan):
        if not subscription or not customer or plan not in PLANS:
            raise ValueError("Invalid binding")
        with self.transaction() as db:
            row = db.execute("SELECT customer,plan FROM subscriptions WHERE id=?", (subscription,)).fetchone()
            if row and row != (customer, plan):
                raise ValueError("Binding conflict")
            db.execute("INSERT OR IGNORE INTO subscriptions(id,customer,plan) VALUES (?,?,?)",
                       (subscription, customer, plan))

    def reconcile(self, subscription, event, trusted_fetch):
        if not event:
            raise ValueError("Missing event")
        with self.transaction() as db:
            seen = db.execute("SELECT subscription FROM events WHERE id=?", (event,)).fetchone()
            if seen:
                if seen[0] != subscription:
                    raise ValueError("Event conflict")
                return
            row = db.execute("SELECT customer,plan FROM subscriptions WHERE id=?", (subscription,)).fetchone()
            if not row:
                raise ValueError("Unknown subscription")
            customer, plan = row
            # Fetch current canonical state, never use the notification's state.
            evidence = trusted_fetch(subscription)
            if (evidence.get("environment") != "sandbox" or
                evidence.get("subscription") != subscription or
                evidence.get("customer") != customer or evidence.get("plan") != plan or
                evidence.get("currency") != "USD" or
                evidence.get("amount_cents") != PLANS[plan]["amount_cents"]):
                raise ValueError("Provider evidence mismatch")
            paid_until = evidence.get("paid_until", 0)
            if type(paid_until) is not int or paid_until < 0:
                raise ValueError("Invalid paid period")
            active = evidence.get("state") == "ACTIVE" and evidence.get("payment_verified") is True
            db.execute("UPDATE subscriptions SET state=?,paid_until=? WHERE id=?",
                       ("ACTIVE" if active else "DENIED", paid_until if active else 0, subscription))
            db.execute("INSERT INTO events VALUES (?,?)", (event, subscription))

    def reserve_board(self, customer, case_id, fingerprint, now):
        """Simulated atomic reservation. Identity and fingerprint must be server-derived."""
        if not customer or not case_id or not fingerprint:
            raise ValueError("Missing trusted case identity")
        day = datetime.fromtimestamp(now, timezone.utc).date().isoformat()
        with self.transaction() as db:
            eligible = db.execute("""SELECT 1 FROM subscriptions WHERE customer=?
                AND plan IN ('board_sense','family') AND state='ACTIVE' AND paid_until>? LIMIT 1""",
                (customer, now)).fetchone()
            if not eligible:
                raise PermissionError("No current paid Board Sense access")
            old = db.execute("SELECT fingerprint FROM cases WHERE customer=? AND id=?",
                             (customer, case_id)).fetchone()
            if old:
                if old[0] != fingerprint:
                    raise ValueError("Case identity conflict")
                return False
            count = db.execute("SELECT COUNT(*) FROM cases WHERE customer=? AND day=?",
                               (customer, day)).fetchone()[0]
            if count >= 25:
                raise PermissionError("Daily case limit reached")
            db.execute("INSERT INTO cases VALUES (?,?,?,?)", (customer, case_id, fingerprint, day))
            return True
