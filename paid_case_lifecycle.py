"""Owner-only sandbox lifecycle. No production entitlements or report storage."""
import hashlib
import hmac
import os
import re
import time
from contextlib import closing
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
import paypal_checkout as paypal
from paid_access_pilot import check_access

router = APIRouter(prefix="/api/paypal/pilot", tags=["Sandbox case lifecycle"])
HOLD_SECONDS = 600  # Review assumption, pending release policy.


def signature(secret, method, path, timestamp, nonce, body):
    message = "\n".join((method, path, timestamp, nonce, hashlib.sha256(body).hexdigest()))
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()


async def bridge_request(request: Request):
    if (os.getenv("PAYPAL_ENVIRONMENT") != "sandbox" or
        os.getenv("BOARD_SENSE_PAID_LIFECYCLE_PILOT") != "1"):
        raise HTTPException(404, "Not found")
    secret = os.getenv("BOARD_SENSE_PAID_BRIDGE_SECRET", "")
    stamp = request.headers.get("x-bridge-time", "")
    nonce = request.headers.get("x-bridge-nonce", "")
    supplied = request.headers.get("x-bridge-signature", "")
    try:
        if (len(secret) < 32 or not re.fullmatch(r"[a-f0-9]{64}", supplied) or
            abs(time.time()-int(stamp)) > 60 or str(UUID(nonce)) != nonce):
            raise ValueError()
    except (ValueError, TypeError):
        raise HTTPException(403, "Invalid bridge authentication") from None
    body = await request.body()
    if len(body) > 1024 or not hmac.compare_digest(
        supplied, signature(secret, request.method, request.url.path, stamp, nonce, body)):
        raise HTTPException(403, "Invalid bridge authentication")
    return nonce


class Binding(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")


def schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS pilot_case_lifecycle (
        customer TEXT NOT NULL, case_id TEXT NOT NULL, intent TEXT NOT NULL,
        fingerprint TEXT NOT NULL, day TEXT NOT NULL, expires INTEGER NOT NULL,
        state TEXT NOT NULL, PRIMARY KEY(customer,case_id))""")
    db.execute("""CREATE TABLE IF NOT EXISTS pilot_bridge_nonces (
        nonce TEXT PRIMARY KEY, seen INTEGER NOT NULL)""")


@router.post("/lifecycle/{intent}/{case_id}/{action}")
def transition(intent: UUID, case_id: UUID, action: str, binding: Binding,
               nonce=Depends(bridge_request), customer=Depends(paypal.pilot)):
    if action == "complete" and os.getenv("BOARD_SENSE_PAID_RECOVERY_PILOT") == "1":
        raise HTTPException(409, "Use atomic report completion")
    if action not in {"reserve", "pause", "confirm", "complete", "reject"}:
        raise HTTPException(422, "Invalid case action")
    now = int(time.time())
    day = datetime.fromtimestamp(now, timezone.utc).date().isoformat()
    with closing(paypal.connect()) as db:
        try:
            db.execute("BEGIN IMMEDIATE")
            schema(db)
            if db.execute("SELECT 1 FROM pilot_bridge_nonces WHERE nonce=?", (nonce,)).fetchone():
                raise HTTPException(409, "Bridge request replayed")
            db.execute("INSERT INTO pilot_bridge_nonces VALUES (?,?)", (nonce, now))
            row = db.execute("""SELECT * FROM pilot_case_lifecycle
                WHERE customer=? AND case_id=?""", (customer["id"], str(case_id))).fetchone()
            if row and (row["intent"] != str(intent) or row["fingerprint"] != binding.fingerprint):
                raise HTTPException(409, "Case binding conflict")
            state = row["state"] if row else None
            if row and state in ("reserved", "awaiting", "confirmed") and row["expires"] <= now:
                db.execute("UPDATE pilot_case_lifecycle SET state='expired' WHERE customer=? AND case_id=?",
                           (customer["id"], str(case_id)))
                state = "expired"
            if action in ("reserve", "confirm", "complete") and state != "completed":
                if not check_access(db, intent, customer, datetime.now(timezone.utc)):
                    raise HTTPException(403, "No verified sandbox payment")
            if action == "reserve":
                if state is None:
                    used = db.execute("""SELECT COUNT(*) FROM pilot_case_lifecycle
                        WHERE customer=? AND day=? AND
                        (state='completed' OR (state IN ('reserved','awaiting','confirmed') AND expires>?))""",
                        (customer["id"], day, now)).fetchone()[0]
                    if used >= 25:
                        raise HTTPException(429, "Daily sandbox case limit reached")
                    db.execute("INSERT INTO pilot_case_lifecycle VALUES (?,?,?,?,?,?,?)",
                        (customer["id"], str(case_id), str(intent), binding.fingerprint,
                         day, now + HOLD_SECONDS, "reserved"))
                    state = "reserved"
                else:
                    raise HTTPException(409, "Case already exists")
            else:
                allowed = {"pause": ("reserved", "awaiting"), "confirm": ("awaiting", "confirmed"),
                           "complete": ("reserved", "completed"), "reject": ("reserved", "rejected")}
                previous, target = allowed[action]
                permitted = {previous, target} if action != "confirm" else {previous}
                if action in ("complete", "reject"):
                    permitted.add("confirmed")
                if action == "reject":
                    permitted.add("awaiting")
                if state not in permitted:
                    raise HTTPException(409, "Invalid case transition")
                if state != target:
                    db.execute("UPDATE pilot_case_lifecycle SET state=? WHERE customer=? AND case_id=?",
                               (target, customer["id"], str(case_id)))
                    state = target
            db.commit()
            return {"environment": "sandbox", "case_id": str(case_id), "state": state,
                    "live_access_enabled": False}
        except Exception:
            db.rollback()
            raise
