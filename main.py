from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from datetime import date, datetime, timezone
from math import isfinite
import time
from threading import Lock
import yfinance as yf

from scrap_grades import estimate_copper_grades
from material_catalog import build_material_pricing
from operating_profiles import build_profile_router
from membership_catalog import router as membership_router
from customer_accounts import router as customer_router
from paypal_sandbox import router as paypal_router
from paypal_checkout import router as paypal_checkout_router
from paid_access_pilot import router as paid_access_pilot_router
from paid_case_lifecycle import router as paid_case_lifecycle_router
from paid_report_recovery import router as paid_report_recovery_router

app = FastAPI(title="Scrap Radar Market API")
app.include_router(membership_router)
app.include_router(customer_router)
app.include_router(paypal_router)
app.include_router(paypal_checkout_router)
app.include_router(paid_access_pilot_router)
app.include_router(paid_case_lifecycle_router)
app.include_router(paid_report_recovery_router)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)

MARKET_SYMBOLS = {
    "gold": {"ticker": "GC=F", "unit": "troy_oz", "symbol": "XAU"},
    "silver": {"ticker": "SI=F", "unit": "troy_oz", "symbol": "XAG"},
    "copper": {"ticker": "HG=F", "unit": "lb", "symbol": "XCU"},
    "aluminum": {"ticker": "ALI=F", "unit": "metric_ton", "symbol": "AL"},
    "platinum": {"ticker": "PL=F", "unit": "troy_oz", "symbol": "XPT"},
    "palladium": {"ticker": "PA=F", "unit": "troy_oz", "symbol": "XPD"},
}

PRICE_CACHE_TTL_SECONDS = 60
# Daily market bars can pause over weekends and holidays. Older values remain
# visible for context, but must not be presented as current quotes.
MAX_PRICE_AGE_DAYS = 5
_price_cache = {"timestamp": 0.0, "payload": None}
_price_cache_lock = Lock()


def _history_with_price_date(ticker_symbol, period="1mo"):
    data = yf.Ticker(ticker_symbol).history(period=period, interval="1d")
    if data.empty or "Close" not in data:
        return [], None
    closes = data["Close"].dropna()
    valid = []
    for bar_date, raw_price in closes.items():
        try:
            price = float(raw_price)
        except (TypeError, ValueError, OverflowError):
            continue
        if isfinite(price) and price > 0:
            valid.append((bar_date, price))
    if not valid:
        return [], None
    prices = [price for _, price in valid]
    # A daily bar provides a market date, not a trustworthy update time.
    last_date = valid[-1][0]
    price_date = last_date.date() if isinstance(last_date, datetime) else last_date
    return prices, price_date if isinstance(price_date, date) else None


def _market_intelligence(prices):
    if len(prices) < 5:
        return {
            "trend": "UNKNOWN",
            "signal": "WAIT FOR DATA",
            "confidence": 0,
            "change_5d_pct": None,
            "change_20d_pct": None,
            "position_20d": None,
            "forecast_note": "Not enough market history for a useful trend signal.",
        }

    current = prices[-1]
    five_start = prices[-5]
    twenty_window = prices[-20:] if len(prices) >= 20 else prices
    twenty_start = twenty_window[0]
    low20 = min(twenty_window)
    high20 = max(twenty_window)

    change5 = ((current - five_start) / five_start) * 100 if five_start else 0
    change20 = ((current - twenty_start) / twenty_start) * 100 if twenty_start else 0
    position = ((current - low20) / (high20 - low20)) if high20 > low20 else 0.5

    if change5 > 1.0 and change20 > 1.5:
        trend = "RISING"
    elif change5 < -1.0 and change20 < -1.5:
        trend = "FALLING"
    else:
        trend = "SIDEWAYS"

    if trend == "RISING" and position < 0.90:
        signal = "HOLD / WATCH"
        note = "Momentum is positive and the market is not yet at the top of its recent range. Watch for continued strength or a reversal."
    elif position >= 0.90 and change5 <= 0.5:
        signal = "FAVORABLE SELL WINDOW"
        note = "Price is near the top of its recent range while short-term momentum is flattening or weakening."
    elif trend == "FALLING":
        signal = "SELL / PROTECT VALUE"
        note = "Recent momentum is negative. Selling sooner may reduce exposure to further weakness."
    else:
        signal = "WATCH"
        note = "The market does not show a strong directional edge right now."

    strength = min(abs(change5) * 8 + abs(change20) * 3, 45)
    range_certainty = abs(position - 0.5) * 30
    confidence = int(max(35, min(85, 40 + strength + range_certainty)))

    return {
        "trend": trend,
        "signal": signal,
        "confidence": confidence,
        "change_5d_pct": round(change5, 2),
        "change_20d_pct": round(change20, 2),
        "position_20d": round(position, 3),
        "forecast_note": note,
    }


def _build_prices_payload(checked_at=None):
    metals = {}
    available = 0
    current = 0
    checked_at = checked_at or datetime.now(timezone.utc)

    for name, config in MARKET_SYMBOLS.items():
        try:
            history, price_date = _history_with_price_date(config["ticker"], "1mo")
            price = round(history[-1], 4) if history else None
            intelligence = _market_intelligence(history)
        except Exception as exc:
            print(f"[Price Feed Error] {name}: {exc}")
            price = None
            price_date = None
            intelligence = _market_intelligence([])

        is_available = price is not None
        is_stale = is_available and (
            price_date is None or (checked_at.date() - price_date).days > MAX_PRICE_AGE_DAYS
            or price_date > checked_at.date()
        )
        if is_stale:
            intelligence = _market_intelligence([])
            intelligence["signal"] = "STALE MARKET DATA"
            intelligence["forecast_note"] = "Market date is too old or unknown; refresh the source before using a trend signal."
        if is_available:
            available += 1
            if not is_stale:
                current += 1

        metals[name] = {
            "symbol": config["symbol"],
            "ticker": config["ticker"],
            "price": price,
            "currency": "USD",
            "unit": config["unit"],
            "available": is_available,
            "source_price_date": price_date.isoformat() if price_date else None,
            "stale": is_stale,
            "intelligence": intelligence,
        }

    copper_price = metals.get("copper", {}).get("price")
    scrap_grades = {
        "copper": estimate_copper_grades(copper_price),
    }
    materials = build_material_pricing(metals)

    return {
        "status": "live" if current else "stale" if available else "unavailable",
        "source": "Yahoo Finance futures/reference market data",
        "price_type": "market_reference",
        "currency": "USD",
        "updated_at": checked_at.isoformat(),
        "checked_at": checked_at.isoformat(),
        "available_metals": available,
        "metals": metals,
        "scrap_grades": scrap_grades,
        "materials": materials,
        "note": "Market reference prices are not scrap-yard payout prices. Copper grade values are transparent benchmark-derived estimates. Aluminum grades show live benchmark context but require a local yard quote. Other scrap grades remain local-quote items until a verified buyer/refiner price is supplied. Trend and sell/hold signals are decision-support estimates, not guarantees.",
    }


@app.get("/prices")
def prices():
    now = time.monotonic()
    if _price_cache["payload"] is not None and now - _price_cache["timestamp"] < PRICE_CACHE_TTL_SECONDS:
        payload = dict(_price_cache["payload"])
        payload["cache"] = "hit"
        return payload

    # All public consumers share one refresh. Concurrent misses must not
    # multiply the six upstream market requests.
    with _price_cache_lock:
        now = time.monotonic()
        if _price_cache["payload"] is not None and now - _price_cache["timestamp"] < PRICE_CACHE_TTL_SECONDS:
            payload = dict(_price_cache["payload"])
            payload["cache"] = "hit"
            return payload
        payload = _build_prices_payload()
        _price_cache["timestamp"] = time.monotonic()
        _price_cache["payload"] = payload
    response = dict(payload)
    response["cache"] = "miss"
    return response


@app.get("/materials")
def materials():
    payload = prices()
    return {
        "status": payload.get("status"),
        "currency": payload.get("currency", "USD"),
        "updated_at": payload.get("updated_at"),
        "source": payload.get("source"),
        "categories": payload.get("materials", []),
        "note": payload.get("note"),
    }


app.include_router(build_profile_router(prices))


@app.get("/health")
def health():
    """Cheap deployment probe; does not fetch prices or reveal private profiles."""
    return {"status": "ok", "service": "Scrap Radar Market API", "release": "launch-20261006-memberships"}


@app.get("/market")
def market():
    copper = prices()["metals"]["copper"]
    if not copper["available"]:
        return {"error": "Not enough data"}
    return {
        "current": copper["price"],
        "intelligence": copper["intelligence"],
        "scrap_grades": estimate_copper_grades(copper["price"]),
        "source_price_date": copper["source_price_date"],
        "stale": copper["stale"],
    }


@app.get("/", response_class=HTMLResponse)
def home():
    return """
<!DOCTYPE html>
<html>
<head><title>ScrapRadar Market API</title><meta name="viewport" content="width=device-width, initial-scale=1" /></head>
<body style="font-family:Arial;padding:20px;background:#111;color:#0f0;">
<h1>📡 Scrap Radar Market API</h1>
<p>Central market pricing, trend, material catalog, sell-window and scrap-grade intelligence for Scrap Radar Family.</p>
<p><a href="/prices" style="color:#00d4ff;">Open /prices JSON</a></p>
<p><a href="/materials" style="color:#00d4ff;">Open /materials JSON</a></p>
<pre id="output" style="background:#000;padding:12px;color:#0f0;">Loading prices...</pre>
<script>
fetch('/prices?nocache=' + Date.now()).then(r=>r.json()).then(data=>document.getElementById('output').innerText=JSON.stringify(data,null,2)).catch(()=>document.getElementById('output').innerText='Error loading prices');
</script>
</body>
</html>
"""
