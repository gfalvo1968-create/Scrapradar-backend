import json
import time
import unittest
from uuid import uuid4
from unittest.mock import patch
import test_paid_access_pilot as fixture
import paid_case_lifecycle as lifecycle
import paypal_checkout as paypal

SECRET = "test-bridge-secret-" + "x"*40

class LifecycleTests(unittest.TestCase):
    buy = fixture.PaidJourneyTests.buy
    api = fixture.PaidJourneyTests.api
    paid = fixture.PaidJourneyTests.paid

    def setUp(self):
        fixture.PaidJourneyTests.setUp(self)
        self.app.include_router(lifecycle.router)
        self.env = patch.dict("os.environ", {"BOARD_SENSE_PAID_LIFECYCLE_PILOT": "1",
            "BOARD_SENSE_PAID_BRIDGE_SECRET": SECRET})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        fixture.PaidJourneyTests.tearDown(self)

    def send(self, intent, case, action, fingerprint="a"*64, nonce=None, bad=False):
        path = f"/api/paypal/pilot/lifecycle/{intent}/{case}/{action}"
        body = json.dumps({"fingerprint": fingerprint}, separators=(",", ":")).encode()
        stamp, nonce = str(int(time.time())), nonce or str(uuid4())
        sig = lifecycle.signature(SECRET, "POST", path, stamp, nonce, body)
        return self.client.post(path, content=body, headers={"Content-Type": "application/json",
            "X-Bridge-Time": stamp, "X-Bridge-Nonce": nonce,
            "X-Bridge-Signature": "0"*64 if bad else sig})

    def test_full_journey_and_duplicate_claim(self):
        intent, _ = self.paid()
        case = uuid4()
        for action, state in [("reserve","reserved"), ("pause","awaiting"),
                              ("confirm","confirmed"), ("complete","completed")]:
            r = self.send(intent, case, action)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["state"], state)
            if action in ("reserve", "confirm"):
                self.assertEqual(self.send(intent, case, action).status_code, 409)
        self.assertEqual(self.send(intent, case, "complete").json()["state"], "completed")
        self.assertEqual(self.send(intent, case, "reject").status_code, 409)

    def test_limit_and_release(self):
        intent, _ = self.paid()
        cases = [uuid4() for _ in range(25)]
        for case in cases:
            self.assertEqual(self.send(intent, case, "reserve").status_code, 200)
        self.assertEqual(self.send(intent, uuid4(), "reserve").status_code, 429)
        self.assertEqual(self.send(intent, cases[0], "reject").status_code, 200)
        self.assertEqual(self.send(intent, uuid4(), "reserve").status_code, 200)

    def test_binding_replay_and_gates(self):
        intent, _ = self.paid()
        case, nonce = uuid4(), str(uuid4())
        self.assertEqual(self.send(intent, case, "reserve", bad=True).status_code, 403)
        self.assertEqual(self.send(intent, case, "reserve", nonce=nonce).status_code, 200)
        self.assertEqual(self.send(intent, case, "reserve", nonce=nonce).status_code, 409)
        self.assertEqual(self.send(intent, case, "complete", "b"*64).status_code, 409)
        with patch.dict("os.environ", {"PAYPAL_ENVIRONMENT": "live"}):
            self.assertEqual(self.send(intent, case, "complete").status_code, 404)
        with patch.dict("os.environ", {"BOARD_SENSE_PAID_LIFECYCLE_PILOT": "0"}):
            self.assertEqual(self.send(intent, case, "complete").status_code, 404)

    def test_cancelled_and_expired_cannot_complete(self):
        intent, sub = self.paid()
        case = uuid4()
        self.assertEqual(self.send(intent, case, "reserve").status_code, 200)
        sub["status"] = "CANCELLED"
        self.assertEqual(self.send(intent, case, "complete").status_code, 403)
        self.assertEqual(self.send(intent, case, "reject").status_code, 200)
        sub["status"] = "ACTIVE"
        case = uuid4()
        self.assertEqual(self.send(intent, case, "reserve").status_code, 200)
        with paypal.connect() as db:
            db.execute("UPDATE pilot_case_lifecycle SET expires=0 WHERE case_id=?", (str(case),))
            db.commit()
        self.assertEqual(self.send(intent, case, "complete").status_code, 409)
