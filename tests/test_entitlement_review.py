import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from entitlement_review import ReviewStore


class EntitlementReviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = ReviewStore(Path(self.tmp.name) / "review.sqlite")
        self.store.bind("sub", "alice", "board_sense")
        self.proof = dict(environment="sandbox", subscription="sub", customer="alice",
                          plan="board_sense", currency="USD", amount_cents=2995,
                          state="ACTIVE", payment_verified=True, paid_until=2000000000)

    def activate(self):
        self.store.reconcile("sub", "event1", lambda _: self.proof.copy())

    def test_unverified_denied(self):
        with self.assertRaises(PermissionError):
            self.store.reserve_board("alice", "case", "hash", 1800000000)

    def test_binding_immutable(self):
        with self.assertRaises(ValueError):
            self.store.bind("sub", "bob", "board_sense")

    def test_mismatches_fail_closed(self):
        for key, value in [("environment", "live"), ("customer", "bob"),
                           ("plan", "family"), ("amount_cents", 1), ("currency", "EUR"),
                           ("subscription", "other")]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.store.reconcile("sub", "bad", lambda _: dict(self.proof, **{key: value}))
        with self.assertRaises(PermissionError):
            self.store.reserve_board("alice", "case", "hash", 1800000000)

    def test_active_requires_payment(self):
        self.proof["payment_verified"] = False
        self.activate()
        with self.assertRaises(PermissionError):
            self.store.reserve_board("alice", "case", "hash", 1800000000)

    def test_expiry_and_other_customer(self):
        self.activate()
        for customer, now in [("bob", 1800000000), ("alice", 2000000000)]:
            with self.assertRaises(PermissionError):
                self.store.reserve_board(customer, "case", "hash", now)

    def test_cancel_and_replayed_event(self):
        self.activate()
        self.proof["state"] = "CANCELLED"
        self.store.reconcile("sub", "event2", lambda _: self.proof.copy())
        self.store.reconcile("sub", "event1", lambda _: self.fail("Replay fetched"))
        with self.assertRaises(PermissionError):
            self.store.reserve_board("alice", "case", "hash", 1800000000)

    def test_old_notification_uses_current_state(self):
        self.activate()
        self.proof["state"] = "SUSPENDED"
        self.store.reconcile("sub", "older-notification", lambda _: self.proof.copy())
        with self.assertRaises(PermissionError):
            self.store.reserve_board("alice", "case", "hash", 1800000000)

    def test_case_retry_and_conflict(self):
        self.activate()
        self.assertTrue(self.store.reserve_board("alice", "case", "hash", 1800000000))
        self.assertFalse(self.store.reserve_board("alice", "case", "hash", 1800000000))
        with self.assertRaises(ValueError):
            self.store.reserve_board("alice", "case", "different", 1800000000)

    def test_concurrent_limit(self):
        self.activate()
        def reserve(i):
            try:
                return self.store.reserve_board("alice", str(i), str(i), 1800000000)
            except PermissionError:
                return False
        with ThreadPoolExecutor(max_workers=12) as pool:
            self.assertEqual(sum(pool.map(reserve, range(40))), 25)

    def test_next_utc_day(self):
        self.activate()
        for i in range(25):
            self.store.reserve_board("alice", str(i), str(i), 1800000000)
        self.assertTrue(self.store.reserve_board("alice", "next", "next", 1800086400))

    def test_radar_does_not_grant_board(self):
        self.store.bind("radar", "bob", "scrap_radar")
        proof = dict(self.proof, subscription="radar", customer="bob", plan="scrap_radar", amount_cents=1995)
        self.store.reconcile("radar", "r1", lambda _: proof)
        with self.assertRaises(PermissionError):
            self.store.reserve_board("bob", "case", "hash", 1800000000)
