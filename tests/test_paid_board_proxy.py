import asyncio
import os
import sqlite3
import unittest
from email import policy
from email.parser import BytesParser
from unittest.mock import patch
from starlette.requests import Request
from starlette.datastructures import UploadFile
import paid_access_pilot as pilot


class PaidBoardProxyTests(unittest.TestCase):
    def test_multipart_uses_board_supported_extensions(self):
        boundary, body = pilot._multipart([
            ("untrusted.img", "image/png", b"png"),
            ("untrusted.img", "image/jpeg", b"jpeg"),
            ("untrusted.img", "image/webp", b"webp"),
        ])
        message = BytesParser(policy=policy.default).parsebytes(
            ("Content-Type: multipart/form-data; boundary=" + boundary + "\r\n\r\n").encode() + body)
        parts = list(message.iter_parts())
        self.assertEqual([part.get_filename() for part in parts],
                         ["view1.png", "view2.jpg", "view3.webp"])
        self.assertEqual([part.get_payload(decode=True) for part in parts], [b"png", b"jpeg", b"webp"])

    def test_multipart_rejects_unknown_image_type(self):
        with self.assertRaises(pilot.HTTPException) as error:
            pilot._multipart([("view.img", "application/octet-stream", b"data")])
        self.assertEqual(error.exception.status_code, 415)

    def request(self):
        return Request({"type":"http", "method":"POST", "path":"/api/paypal/pilot/access/00000000-0000-4000-8000-000000000001/analyze-case", "headers":[(b"authorization",b"Bearer verified-owner-session")]})

    def test_private_origin_is_fixed(self):
        with patch.dict(os.environ, {"BOARD_SENSE_PILOT_ORIGIN":"http://paidrecoveryboard.railway.internal:8080"}):
            self.assertEqual(pilot._board_origin(), "http://paidrecoveryboard.railway.internal:8080")
        with patch.dict(os.environ, {"BOARD_SENSE_PILOT_ORIGIN":"https://attacker.example"}):
            with self.assertRaises(Exception):
                pilot._board_origin()

    def test_proxy_forwards_verified_headers_and_multipart(self):
        db = sqlite3.connect(":memory:")
        captured = {}
        def forward(url, headers, body, content_type):
            captured.update(url=url, headers=headers, body=body, content_type=content_type)
            return 200, b'{"grade":"MEDIUM","environment":"sandbox"}'
        files = [UploadFile(filename=f"v{i}.png", file=__import__('io').BytesIO(b"PNG"+bytes([i])), headers={"content-type":"image/png"}) for i in (1,2)]
        with patch.object(pilot.paypal, "connect", return_value=db), \
             patch.object(pilot, "check_access", return_value=True), \
             patch.object(pilot, "_forward_board", side_effect=forward), \
             patch.dict(os.environ, {"BOARD_SENSE_PILOT_ORIGIN":"http://paidrecoveryboard.railway.internal:8080"}):
            result = asyncio.run(pilot._paid_board_proxy("analyze-case", "00000000-0000-4000-8000-000000000001", files,
                    "00000000-0000-4000-8000-000000000002", "ab"*32, self.request(), {"id":"owner","email":"support@scrapradarfamily.com"}))
        self.assertEqual(result.status_code, 200)
        self.assertEqual(captured["url"], "http://paidrecoveryboard.railway.internal:8080/pilot/paid/analyze-case")
        self.assertEqual(captured["headers"]["X-Board-Sense-Paid-Request-Id"], "00000000-0000-4000-8000-000000000002")
        self.assertEqual(captured["headers"]["Authorization"], "Bearer verified-owner-session")
        self.assertIn(b'name="files"', captured["body"])
        self.assertIn(b"view1.png", captured["body"])
        self.assertIn(b"view2.png", captured["body"])
        db.close()

    def test_confirmed_analysis_forwards_same_case_and_original_views(self):
        case = "00000000-0000-4000-8000-000000000002"
        db = sqlite3.connect(":memory:")
        captured = {}
        def forward(url, headers, body, content_type):
            captured.update(headers=headers, body=body, content_type=content_type)
            return 200, b'{"status":"success"}'
        files = [UploadFile(filename="view.png", file=__import__('io').BytesIO(data),
                            headers={"content-type":"image/png"}) for data in (b"front", b"back")]
        with patch.object(pilot.paypal, "connect", return_value=db), \
             patch.object(pilot, "check_access", return_value=True), \
             patch.object(pilot, "_forward_board", side_effect=forward), \
             patch.dict(os.environ, {"BOARD_SENSE_PILOT_ORIGIN":"http://paidrecoveryboard.railway.internal:8080"}):
            result = asyncio.run(pilot._paid_board_proxy("analyze-case",
                "00000000-0000-4000-8000-000000000001", files, case, "ab"*32,
                self.request(), {"id":"owner"}, confirm=True))
        message = BytesParser(policy=policy.default).parsebytes(
            ("Content-Type: " + captured["content_type"] + "\r\n\r\n").encode() + captured["body"])
        parts = list(message.iter_parts())
        fields = {p.get_param("name", header="content-disposition"): p.get_payload(decode=True)
                  for p in parts if not p.get_filename()}
        self.assertEqual(fields, {"operator_same_board_confirmation":b"true", "case_id":case.encode()})
        self.assertEqual([p.get_payload(decode=True) for p in parts if p.get_filename()], [b"front", b"back"])
        self.assertEqual(captured["headers"]["X-Board-Sense-Paid-Request-Id"], case)
        db.close()

    def test_confirmation_for_recovery_is_rejected(self):
        with self.assertRaises(pilot.HTTPException):
            asyncio.run(pilot._paid_board_proxy("recover-case", "intent", [], "case",
                        "ab"*32, self.request(), {}, confirm=True))

    def test_default_multipart_has_no_confirmation(self):
        _, body = pilot._multipart([("x", "image/png", b"front")])
        self.assertNotIn(b"operator_same_board_confirmation", body)
        self.assertNotIn(b'name="case_id"', body)

    def test_invalid_receipt_rejected_before_forward(self):
        with self.assertRaises(Exception):
            asyncio.run(pilot._paid_board_proxy("recover-case", "00000000-0000-4000-8000-000000000001", [],
                    "00000000-0000-4000-8000-000000000002", "bad", self.request(), {"id":"owner"}))


if __name__ == "__main__":
    unittest.main()
