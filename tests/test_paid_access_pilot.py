import unittest
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from unittest.mock import patch
import test_paypal_checkout as fixture
import paid_access_pilot as access


class PaidJourneyTests(unittest.TestCase):
    buy = fixture.CheckoutTests.buy

    def setUp(self):
        fixture.CheckoutTests.setUp(self)
        self.app.include_router(access.router)
        self.tx_status = "COMPLETED"
        self.tx_amount = None
        self.provider_down = False

    def tearDown(self):
        fixture.CheckoutTests.tearDown(self)

    def api(self, path, body=None, request_id=None):
        if "/transactions?" in path:
            if self.provider_down:
                raise access.HTTPException(502, "Provider unavailable")
            sub = self.subs[path.split("/")[4]]
            last = sub["billing_info"]["last_payment"]
            return {"transactions": [{"id": "SALE123", "status": self.tx_status,
                "time": last["time"], "amount_with_breakdown": {
                    "gross_amount": self.tx_amount or last["amount"]}}]}
        return fixture.CheckoutTests.api(self, path, body, request_id)

    def paid(self, plan="board_sense"):
        result = self.buy(plan)
        self.assertEqual(result.status_code, 200, result.text)
        now = datetime.now(timezone.utc)
        sub = list(self.subs.values())[-1]
        sub["billing_info"]["last_payment"].update(
            time=(now-timedelta(hours=1)).isoformat(),
            amount={"currency_code": "USD", "value": "44.95" if plan=="family" else "29.95"})
        sub["billing_info"].update(next_billing_time=(now+timedelta(days=29)).isoformat(),
                                   failed_payments_count=0)
        return result.json()["intent"], sub

    def status(self, intent):
        return self.client.get("/api/paypal/pilot/access/"+intent)

    def claim(self, intent, case=None, fingerprint="a"*64):
        return self.client.post("/api/paypal/pilot/access/"+intent+"/cases",
            json={"case_id": str(case or uuid4()), "fingerprint": fingerprint})

    def test_checkout_to_sandbox_access_and_retry(self):
        intent, _ = self.paid()
        self.assertTrue(self.status(intent).json()["board_access"])
        self.assertFalse(self.status(intent).json()["live_access_enabled"])
        case = uuid4()
        self.assertTrue(self.claim(intent, case).json()["reserved"])
        self.assertTrue(self.claim(intent, case).json()["duplicate"])
        self.assertEqual(self.claim(intent, case, "b"*64).status_code, 409)

    def test_unpaid_refunded_mismatch_and_provider_failure(self):
        intent, sub = self.paid()
        self.tx_status = "REFUNDED"
        self.assertFalse(self.status(intent).json()["board_access"])
        self.assertEqual(self.claim(intent).status_code, 403)
        self.tx_status = "COMPLETED"
        self.tx_amount = {"currency_code": "USD", "value": "0.01"}
        self.assertFalse(self.status(intent).json()["board_access"])
        self.provider_down = True
        self.assertEqual(self.status(intent).status_code, 502)

    def test_cancel_expiry_and_binding(self):
        intent, sub = self.paid()
        sub["status"] = "CANCELLED"
        self.assertFalse(self.status(intent).json()["board_access"])
        sub["status"] = "ACTIVE"
        sub["billing_info"]["next_billing_time"] = "2000-01-01T00:00:00Z"
        self.assertFalse(self.status(intent).json()["board_access"])
        sub["custom_id"] = "other"
        self.assertEqual(self.status(intent).status_code, 409)

    def test_owner_and_environment_gate(self):
        intent, _ = self.paid()
        with patch.dict("os.environ", {"PAYPAL_ENVIRONMENT": "live"}):
            self.assertEqual(self.status(intent).status_code, 503)
        self.app.dependency_overrides[fixture.verified_customer] = lambda: dict(fixture.OWNER, email="other@example.com")
        self.assertEqual(self.status(intent).status_code, 403)

    def test_other_account_cannot_read(self):
        intent, _ = self.paid()
        self.app.dependency_overrides[fixture.verified_customer] = lambda: dict(
            fixture.OWNER, id="22222222-2222-4222-8222-222222222222")
        self.assertEqual(self.status(intent).status_code, 404)

    def test_daily_limit_counts_cases(self):
        intent, _ = self.paid("family")
        for _ in range(25):
            self.assertEqual(self.claim(intent).status_code, 200)
        self.assertEqual(self.claim(intent).status_code, 429)

    def test_radar_plan_no_board_access(self):
        intent, _ = self.paid("scrap_radar")
        self.assertFalse(self.status(intent).json()["board_access"])

    def test_review_page_and_configuration_are_sandbox_only(self):
        self.assertEqual(self.client.get("/api/paypal/pilot/review").status_code, 200)
        self.assertEqual(self.client.get("/api/paypal/pilot/review.js").status_code, 200)
        config = self.client.get("/api/paypal/pilot/review-config").json()
        self.assertEqual(set(config), {"url", "publishable_key"})
        with patch.dict("os.environ", {"PAYPAL_ENVIRONMENT": "live"}):
            self.assertEqual(self.client.get("/api/paypal/pilot/review").status_code, 503)
            self.assertEqual(self.client.get("/api/paypal/pilot/review-config").status_code, 503)

    def test_checkout_returns_to_configured_review_origin(self):
        with patch.dict("os.environ", {"PAYPAL_PILOT_PUBLIC_ORIGIN": "https://review.example.org"}):
            result = self.buy()
            self.assertEqual(result.status_code, 200, result.text)
            create = next(body for path, body, _ in self.calls if path == "/v1/billing/subscriptions")
            self.assertTrue(create["application_context"]["return_url"].startswith(
                "https://review.example.org/api/paypal/pilot/review?intent="))

    def test_invalid_return_origin_rejected(self):
        for origin in ["http://review.example.org", "https://user@review.example.org", "https://review.example.org/path"]:
            with self.subTest(origin=origin), patch.dict("os.environ", {"PAYPAL_PILOT_PUBLIC_ORIGIN": origin}):
                with self.assertRaises(access.HTTPException):
                    access.paypal.checkout_return_url()
