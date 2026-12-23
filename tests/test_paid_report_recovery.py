import base64
import json
import time
import unittest
from uuid import uuid4
from unittest.mock import patch
import test_paid_case_lifecycle as fixture
import paid_report_recovery as recovery
import paid_case_lifecycle as lifecycle
import paypal_checkout as paypal


class ReportTests(unittest.TestCase):
    buy = fixture.LifecycleTests.buy
    api = fixture.LifecycleTests.api
    paid = fixture.LifecycleTests.paid
    send = fixture.LifecycleTests.send

    def setUp(self):
        fixture.LifecycleTests.setUp(self)
        self.app.include_router(recovery.router)
        self.flags = patch.dict("os.environ", {"BOARD_SENSE_PAID_RECOVERY_PILOT":"1"})
        self.flags.start()

    def tearDown(self):
        self.flags.stop()
        fixture.LifecycleTests.tearDown(self)

    def report(self, intent, case, action, receipt="d"*64, sealed=None):
        path = f"/api/paypal/pilot/report/{intent}/{case}/{action}"
        data = {"fingerprint":"a"*64, "receipt_hash":receipt}
        if sealed is not None:
            data["sealed_report"] = base64.b64encode(sealed).decode()
        body = json.dumps(data, separators=(",", ":")).encode()
        stamp, nonce = str(int(time.time())), str(uuid4())
        sig = lifecycle.signature(fixture.SECRET, "POST", path, stamp, nonce, body)
        return self.client.post(path, content=body, headers={"Content-Type":"application/json",
            "X-Bridge-Time":stamp, "X-Bridge-Nonce":nonce, "X-Bridge-Signature":sig})

    def test_atomic_finish_and_recovery(self):
        intent, sub = self.paid()
        case = uuid4()
        self.assertEqual(self.send(intent, case, "reserve").status_code, 200)
        self.assertEqual(self.send(intent, case, "complete").status_code, 409)
        sealed = b"SRF1" + b"x"*40
        self.assertEqual(self.report(intent, case, "finish", sealed=sealed).status_code, 200)
        self.assertEqual(self.report(intent, case, "finish", sealed=b"SRF1"+b"y"*40).status_code, 200)
        sub["status"] = "CANCELLED"
        for _ in range(2):
            r = self.report(intent, case, "recover")
            self.assertEqual(base64.b64decode(r.json()["sealed_report"]), sealed)
        self.assertEqual(self.report(intent, case, "recover", receipt="e"*64).status_code, 404)
        with paypal.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM pilot_paid_reports").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT state FROM pilot_case_lifecycle WHERE case_id=?", (str(case),)).fetchone()[0], "completed")

    def test_failed_finish_releases_hold(self):
        intent, sub = self.paid()
        case = uuid4()
        self.assertEqual(self.send(intent, case, "reserve").status_code, 200)
        sub["status"] = "CANCELLED"
        self.assertEqual(self.report(intent, case, "finish", sealed=b"SRF1"+b"x"*40).status_code, 403)
        self.assertEqual(self.send(intent, case, "reject").status_code, 200)
        self.assertEqual(self.report(intent, case, "recover").status_code, 404)

    def test_rate_limit_and_gate(self):
        intent, _ = self.paid()
        case = uuid4()
        self.assertEqual(self.send(intent, case, "reserve").status_code, 200)
        self.assertEqual(self.report(intent, case, "finish", sealed=b"invalid").status_code, 422)
        self.assertEqual(self.report(intent, case, "finish", sealed=b"SRF1"+b"x"*40).status_code, 200)
        for _ in range(12):
            self.assertEqual(self.report(intent, case, "recover").status_code, 200)
        self.assertEqual(self.report(intent, case, "recover").status_code, 429)
        with patch.dict("os.environ", {"PAYPAL_ENVIRONMENT":"live"}):
            self.assertEqual(self.report(intent, case, "recover").status_code, 404)
