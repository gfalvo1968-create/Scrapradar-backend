"""Owner-only sandbox journey. Never authorizes a live Board Sense analysis."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import re
import sqlite3
import os
from pathlib import Path
from uuid import UUID
import asyncio
import json
import urllib.error
import urllib.request
from secrets import token_hex

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import JSONResponse
from fastapi.responses import FileResponse
from customer_accounts import auth_config
from pydantic import BaseModel, ConfigDict, Field
import paypal_checkout as paypal
from membership_catalog import PLANS

router = APIRouter(prefix="/api/paypal/pilot", tags=["Sandbox access review"])


def sandbox_only():
    if os.environ.get("PAYPAL_ENVIRONMENT") != "sandbox":
        raise HTTPException(503, "Sandbox mode is required")


@router.get("/review", dependencies=[Depends(sandbox_only)], include_in_schema=False)
def review_page():
    return FileResponse(Path(__file__).with_name("paid_access_review.html"),
                        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


@router.get("/review.js", dependencies=[Depends(sandbox_only)], include_in_schema=False)
def review_script():
    return FileResponse(Path(__file__).with_name("paid_access_review.js"),
                        media_type="application/javascript",
                        headers={"Cache-Control": "no-store"})


@router.get("/review-config", dependencies=[Depends(sandbox_only)], include_in_schema=False)
def review_config(response: Response):
    response.headers["Cache-Control"] = "no-store"
    config = auth_config()
    return {"url": config["url"], "publishable_key": config["publishable_key"]}


def instant(value):
    if not isinstance(value, str):
        raise ValueError("Missing timestamp")
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("Timezone required")
    return result.astimezone(timezone.utc)


def money_matches(money, cents):
    try:
        return (money.get("currency_code") == "USD" and
                Decimal(money["value"]) == Decimal(cents) / 100)
    except (AttributeError, KeyError, TypeError, ValueError, InvalidOperation):
        return False


def paid_period(db, row, now):
    """Recheck provider state and a completed transaction for this bound intent."""
    data, state = paypal.refresh_subscription(db, row)
    if state != "ACTIVE" or row["plan"] not in ("board_sense", "family"):
        return None
    try:
        billing = data["billing_info"]
        last = billing["last_payment"]
        paid = instant(last["time"])
        until = instant(billing["next_billing_time"])
        cents = PLANS[row["plan"]]["amount_cents"]
        if (not money_matches(last["amount"], cents) or paid > now or
            until <= now or until <= paid or until - paid > timedelta(days=32) or
            billing.get("failed_payments_count", 0) != 0):
            return None
        start = paid - timedelta(days=1)
        end = min(now, paid + timedelta(days=1))
        stamp = lambda d: d.isoformat().replace("+00:00", "Z")
        from urllib.parse import urlencode
        query = urlencode({"start_time": stamp(start), "end_time": stamp(end)})
        transactions = paypal.api("/v1/billing/subscriptions/" + row["subscription"] +
                                  "/transactions?" + query).get("transactions", [])
        for tx in transactions:
            if (tx.get("id") and tx.get("status") == "COMPLETED" and
                instant(tx["time"]) <= now and
                abs((instant(tx["time"]) - paid).total_seconds()) <= 60 and
                money_matches(tx["amount_with_breakdown"]["gross_amount"], cents)):
                return until
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return None
    return None


def init_cases(db):
    db.execute("""CREATE TABLE IF NOT EXISTS paypal_pilot_board_cases (
        customer TEXT NOT NULL, case_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
        day TEXT NOT NULL, PRIMARY KEY(customer,case_id))""")


def check_access(db, intent, customer, now):
    row = db.execute("""SELECT * FROM paypal_pilot_intents
        WHERE id=? AND customer_id=? AND subscription IS NOT NULL""",
        (str(intent), customer["id"])).fetchone()
    if not row:
        raise HTTPException(404, "Sandbox subscription not found")
    return paid_period(db, row, now)


@router.get("/access/{intent}")
def access(intent: UUID, response: Response, customer=Depends(paypal.pilot)):
    response.headers["Cache-Control"] = "no-store"
    with closing(paypal.connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        until = check_access(db, intent, customer, datetime.now(timezone.utc))
        db.commit()
    return {"environment": "sandbox", "board_access": bool(until),
            "period_end": until.isoformat() if until else None,
            "live_access_enabled": False}


@router.get("/existing-board-intent")
def existing_board_intent(response: Response, customer=Depends(paypal.pilot)):
    """Find an already paid owner intent without starting a checkout."""
    response.headers["Cache-Control"] = "no-store"
    now = datetime.now(timezone.utc)
    with closing(paypal.connect()) as db:
        try:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("""SELECT * FROM paypal_pilot_intents
                WHERE customer_id=? AND plan IN ('board_sense','family')
                AND subscription IS NOT NULL ORDER BY created DESC, rowid DESC""",
                (customer["id"],)).fetchall()
            for row in rows:
                until = paid_period(db, row, now)
                if until:
                    db.commit()
                    return {"intent": row["id"], "period_end": until.isoformat(),
                            "environment": "sandbox"}
            db.commit()
        except Exception:
            db.rollback()
            raise
    raise HTTPException(404, "No verified existing sandbox membership found")


class CaseClaim(BaseModel):
    model_config = ConfigDict(extra="forbid")
    case_id: UUID
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")


@router.post("/access/{intent}/cases")
def claim(intent: UUID, case: CaseClaim, response: Response, customer=Depends(paypal.pilot)):
    """Sandbox simulation only. A real gateway must compute the fingerprint itself."""
    response.headers["Cache-Control"] = "no-store"
    now = datetime.now(timezone.utc)
    day = now.date().isoformat()
    with closing(paypal.connect()) as db:
        try:
            db.execute("BEGIN IMMEDIATE")
            if not check_access(db, intent, customer, now):
                raise HTTPException(403, "No verified sandbox Board Sense payment")
            init_cases(db)
            old = db.execute("""SELECT fingerprint FROM paypal_pilot_board_cases
                WHERE customer=? AND case_id=?""", (customer["id"], str(case.case_id))).fetchone()
            if old:
                if old[0] != case.fingerprint:
                    raise HTTPException(409, "Case identity conflict")
                db.commit()
                return {"reserved": False, "duplicate": True, "environment": "sandbox"}
            used = db.execute("""SELECT COUNT(*) FROM paypal_pilot_board_cases
                WHERE customer=? AND day=?""", (customer["id"], day)).fetchone()[0]
            if used >= 25:
                raise HTTPException(429, "Daily sandbox case limit reached")
            db.execute("INSERT INTO paypal_pilot_board_cases VALUES (?,?,?,?)",
                       (customer["id"], str(case.case_id), case.fingerprint, day))
            db.commit()
            return {"reserved": True, "duplicate": False, "environment": "sandbox"}
        except Exception:
            db.rollback()
            raise


def _board_origin():
    """Private staging service address, fixed by the deployment environment."""
    origin = os.getenv("BOARD_SENSE_PILOT_ORIGIN", "").rstrip("/")
    if origin != "http://paidrecoveryboard.railway.internal:8080":
        raise HTTPException(503, "Board Sense sandbox service is not configured")
    return origin


def _multipart(files, confirmation_case_id=None):
    boundary = "srf-" + token_hex(16)
    chunks = []
    total = 0
    for index, (name, content_type, payload) in enumerate(files, 1):
        total += len(payload)
        if not payload or len(payload) > 6 * 1024 * 1024:
            raise HTTPException(413, "Each synthetic view must be under 6 MB")
        extension = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}.get(content_type)
        if not extension:
            raise HTTPException(415, "Unsupported synthetic image type")
        safe_type = content_type
        chunks.extend([
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"files\"; filename=\"view{index}.{extension}\"\r\n".encode(),
            f"Content-Type: {safe_type}\r\n\r\n".encode(), payload, b"\r\n",
        ])
    if total > 20 * 1024 * 1024:
        raise HTTPException(413, "Synthetic case is too large")
    if confirmation_case_id is not None:
        for name, value in (("operator_same_board_confirmation", "true"),
                            ("case_id", str(UUID(str(confirmation_case_id))))):
            chunks.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    chunks.append(f"--{boundary}--\r\n".encode())
    return boundary, b"".join(chunks)


def _forward_board(url, headers, body, content_type):
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, hdrs, newurl):
            return None

    req = urllib.request.Request(url, data=body, headers={
        **headers, "Content-Type": content_type, "Content-Length": str(len(body)),
        "Accept": "application/json", "Cache-Control": "no-store",
    }, method="POST")
    opener = urllib.request.build_opener(NoRedirect())
    try:
        with opener.open(req, timeout=45) as result:
            raw = result.read(1024 * 1024 + 1)
            return result.status, raw
    except urllib.error.HTTPError as error:
        return error.code, error.read(1024 * 1024 + 1)
    except (urllib.error.URLError, TimeoutError, OSError):
        return 503, b'{"detail":"Board Sense sandbox service unavailable"}'


async def _paid_board_proxy(action, intent, files, request_id, receipt, request, customer, confirm=False):
    if confirm and action != "analyze-case":
        raise HTTPException(400, "Confirmation is only valid for a paused analysis")
    if not re.fullmatch(r"[0-9a-f]{64}", receipt or ""):
        raise HTTPException(400, "Invalid recovery receipt")
    if not 2 <= len(files) <= 6:
        raise HTTPException(422, "Choose two to six synthetic views")
    now = datetime.now(timezone.utc)
    with closing(paypal.connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        if not check_access(db, intent, customer, now):
            db.rollback()
            raise HTTPException(403, "No verified sandbox Board Sense payment")
        db.commit()

    parts = []
    for upload in files:
        data = await upload.read(6 * 1024 * 1024 + 1)
        if len(data) > 6 * 1024 * 1024:
            raise HTTPException(413, "Each synthetic view must be under 6 MB")
        parts.append((upload.filename or "view.img", upload.content_type or "", data))
    boundary, body = _multipart(parts, request_id if confirm else None)
    authorization = request.headers.get("authorization", "")
    if not authorization.startswith("Bearer ") or len(authorization) > 8192:
        raise HTTPException(401, "Customer session is required")
    path = "analyze-case" if action == "analyze-case" else "recover-case"
    status, raw = await asyncio.to_thread(
        _forward_board, _board_origin() + "/pilot/paid/" + path,
        {"Authorization": authorization,
         "X-Board-Sense-Paid-Intent": str(intent),
         "X-Board-Sense-Paid-Request-Id": str(request_id),
         "X-Board-Sense-Recovery-Receipt": receipt}, body,
        "multipart/form-data; boundary=" + boundary)
    if len(raw) > 1024 * 1024:
        raise HTTPException(502, "Board Sense returned an oversized report")
    try:
        payload = json.loads(raw)
    except (ValueError, TypeError):
        raise HTTPException(502, "Board Sense returned an invalid report") from None
    return JSONResponse(payload, status_code=status, headers={"Cache-Control": "no-store"})


@router.post("/access/{intent}/analyze-case")
async def analyze_paid_case(intent: UUID, request: Request,
                            files: list[UploadFile] = File(...),
                            case_id: UUID = Form(...), receipt: str = Form(...),
                            operator_same_board_confirmation: bool = Form(False),
                            customer=Depends(paypal.pilot)):
    return await _paid_board_proxy("analyze-case", intent, files, case_id,
                                   receipt, request, customer,
                                   confirm=operator_same_board_confirmation)


@router.post("/access/{intent}/recover-case")
async def recover_paid_case(intent: UUID, request: Request,
                            files: list[UploadFile] = File(...),
                            case_id: UUID = Form(...), receipt: str = Form(...),
                            customer=Depends(paypal.pilot)):
    return await _paid_board_proxy("recover-case", intent, files, case_id,
                                   receipt, request, customer)

