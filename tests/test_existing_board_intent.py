import sqlite3
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from fastapi import HTTPException, Response
import paid_access_pilot as pilot


class ExistingIntentTests(unittest.TestCase):
    def database(self):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        db.execute("CREATE TABLE paypal_pilot_intents (id TEXT, customer_id TEXT, plan TEXT, created REAL, subscription TEXT)")
        db.executemany("INSERT INTO paypal_pilot_intents VALUES (?,?,?,?,?)", [
            ("other", "other-owner", "board_sense", 9, "sub1"),
            ("unpaid", "owner", "board_sense", 8, "sub2"),
            ("paid", "owner", "board_sense", 7, "sub3"),
            ("radar", "owner", "scrap_radar", 10, "sub4"),
        ])
        db.commit()
        return db

    def test_restores_only_verified_owner_board_membership(self):
        until = datetime(2027, 1, 23, tzinfo=timezone.utc)
        seen = []
        def verify(db, row, now):
            seen.append(row["id"])
            return until if row["id"] == "paid" else None
        with patch.object(pilot.paypal, "connect", return_value=self.database()), patch.object(pilot, "paid_period", side_effect=verify):
            response = Response()
            result = pilot.existing_board_intent(response, {"id": "owner"})
        self.assertEqual(seen, ["unpaid", "paid"])
        self.assertEqual(result["intent"], "paid")
        self.assertEqual(response.headers["cache-control"], "no-store")

    def test_no_verified_membership_returns_404(self):
        with patch.object(pilot.paypal, "connect", return_value=self.database()), patch.object(pilot, "paid_period", return_value=None):
            with self.assertRaises(HTTPException) as error:
                pilot.existing_board_intent(Response(), {"id": "owner"})
        self.assertEqual(error.exception.status_code, 404)
