"""Sandbox-only opaque report storage, atomic with the paid case ledger."""
import base64
import binascii
import hmac
import os
import re
import time
from contextlib import closing
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from starlette.concurrency import run_in_threadpool
import paypal_checkout as paypal
import paid_case_lifecycle as lifecycle

router = APIRouter(prefix="/api/paypal/pilot", tags=["Sandbox report recovery"])
MAX_SEALED = 16 * 1024 * 1024 + 32
MAX_BODY = ((MAX_SEALED + 2) // 3) * 4 + 1024
HEX = re.compile(r"^[a-f0-9]{64}$")


async def authenticate(request: Request):
    if os.getenv("PAYPAL_ENVIRONMENT") != "sandbox" or os.getenv("BOARD_SENSE_PAID_RECOVERY_PILOT") != "1" or os.getenv("BOARD_SENSE_PAID_LIFECYCLE_PILOT") != "1":
        raise HTTPException(404, "Not found")
    secret = os.getenv("BOARD_SENSE_PAID_BRIDGE_SECRET", "")
    stamp = request.headers.get("x-bridge-time", "")
    nonce = request.headers.get("x-bridge-nonce", "")
    supplied = request.headers.get("x-bridge-signature", "")
    try:
        if len(secret) < 32 or not HEX.fullmatch(supplied) or abs(time.time()-int(stamp)) > 60 or str(UUID(nonce)) != nonce:
            raise ValueError()
    except (ValueError, TypeError):
        raise HTTPException(403, "Invalid bridge authentication") from None
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BODY:
            raise HTTPException(413, "Report too large")
        body.extend(chunk)
    if not hmac.compare_digest(supplied, lifecycle.signature(secret, request.method, request.url.path, stamp, nonce, body)):
        raise HTTPException(403, "Invalid bridge authentication")
    import json
    try:
        data = json.loads(body)
    except (ValueError, UnicodeError):
        raise HTTPException(422, "Invalid request") from None
    return nonce, data


def process(intent, case_id, action, auth, customer):
    nonce, data = auth
    keys = {"fingerprint", "receipt_hash"} | ({"sealed_report"} if action == "finish" else set())
    if action not in ("finish", "recover") or not isinstance(data, dict) or set(data) != keys:
        raise HTTPException(422, "Invalid request")
    if any(not isinstance(data[k], str) or not HEX.fullmatch(data[k]) for k in ("fingerprint", "receipt_hash")):
        raise HTTPException(422, "Invalid binding")
    sealed = None
    if action == "finish":
        try:
            value = data["sealed_report"]
            if not isinstance(value, str) or len(value) > ((MAX_SEALED+2)//3)*4:
                raise ValueError()
            sealed = base64.b64decode(value, validate=True)
            if not sealed.startswith(b"SRF1") or not 32 <= len(sealed) <= MAX_SEALED:
                raise ValueError()
        except (ValueError, binascii.Error):
            raise HTTPException(422, "Invalid sealed report") from None
    now = int(time.time())
    with closing(paypal.connect()) as db:
        try:
            db.execute("BEGIN IMMEDIATE")
            lifecycle.schema(db)
            db.execute("""CREATE TABLE IF NOT EXISTS pilot_paid_reports (
                customer TEXT NOT NULL, case_id TEXT NOT NULL, receipt_hash TEXT NOT NULL,
                sealed_report BLOB NOT NULL, PRIMARY KEY(customer,case_id))""")
            db.execute("""CREATE TABLE IF NOT EXISTS pilot_report_reads (
                customer TEXT NOT NULL, minute INTEGER NOT NULL, count INTEGER NOT NULL,
                PRIMARY KEY(customer,minute))""")
            if db.execute("SELECT 1 FROM pilot_bridge_nonces WHERE nonce=?", (nonce,)).fetchone():
                raise HTTPException(409, "Bridge request replayed")
            db.execute("INSERT INTO pilot_bridge_nonces VALUES (?,?)", (nonce, now))
            row = db.execute("""SELECT * FROM pilot_case_lifecycle WHERE customer=? AND case_id=?""",
                             (customer["id"], str(case_id))).fetchone()
            if not row or row["intent"] != str(intent) or row["fingerprint"] != data["fingerprint"]:
                raise HTTPException(404, "Case unavailable")
            stored = db.execute("SELECT * FROM pilot_paid_reports WHERE customer=? AND case_id=?",
                                (customer["id"], str(case_id))).fetchone()
            if action == "recover":
                minute = now // 60
                db.execute("INSERT INTO pilot_report_reads VALUES (?,?,1) ON CONFLICT(customer,minute) DO UPDATE SET count=count+1", (customer["id"], minute))
                count = db.execute("SELECT count FROM pilot_report_reads WHERE customer=? AND minute=?", (customer["id"], minute)).fetchone()[0]
                if count > 12:
                    db.commit()
                    raise HTTPException(429, "Recovery rate limit")
                if row["state"] != "completed" or not stored or not hmac.compare_digest(stored["receipt_hash"], data["receipt_hash"]):
                    db.commit()
                    raise HTTPException(404, "Report unavailable")
                result = {"sealed_report": base64.b64encode(stored["sealed_report"]).decode()}
            else:
                if stored:
                    if row["state"] != "completed" or not hmac.compare_digest(stored["receipt_hash"], data["receipt_hash"]):
                        raise HTTPException(409, "Report binding conflict")
                else:
                    if row["state"] not in ("reserved", "confirmed") or row["expires"] <= now:
                        raise HTTPException(409, "Case unavailable")
                    if not lifecycle.check_access(db, intent, customer, datetime.now(timezone.utc)):
                        raise HTTPException(403, "No verified sandbox payment")
                    db.execute("INSERT INTO pilot_paid_reports VALUES (?,?,?,?)",
                               (customer["id"], str(case_id), data["receipt_hash"], sealed))
                    db.execute("UPDATE pilot_case_lifecycle SET state='completed' WHERE customer=? AND case_id=?",
                               (customer["id"], str(case_id)))
                result = {"state": "completed"}
            db.commit()
            return {"environment": "sandbox", "live_access_enabled": False, "case_id": str(case_id), **result}
        except Exception:
            db.rollback()
            raise


@router.post("/report/{intent}/{case_id}/{action}")
async def report(intent: UUID, case_id: UUID, action: str, auth=Depends(authenticate), customer=Depends(paypal.pilot)):
    return await run_in_threadpool(process, intent, case_id, action, auth, customer)
