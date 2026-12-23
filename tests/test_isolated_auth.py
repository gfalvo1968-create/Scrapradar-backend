import json
import unittest
from unittest.mock import patch
from fastapi import HTTPException
import customer_accounts as accounts


class IsolatedAuthTests(unittest.TestCase):
    def test_required_config_fails_closed(self):
        with patch.dict("os.environ", {"CUSTOMER_AUTH_ISOLATED_REQUIRED":"1", "CUSTOMER_AUTH_ISOLATED_CONFIG":""}):
            with self.assertRaises(HTTPException):
                accounts.auth_config()

    def test_original_project_rejected(self):
        with patch.dict("os.environ", {"CUSTOMER_AUTH_ISOLATED_REQUIRED":"1",
                "CUSTOMER_AUTH_ISOLATED_CONFIG":json.dumps(accounts.CONFIG)}):
            with self.assertRaises(HTTPException):
                accounts.auth_config()

    def test_distinct_project(self):
        config = {"url":"https://isolatedexample.supabase.co", "publishable_key":"test-public-key"}
        with patch.dict("os.environ", {"CUSTOMER_AUTH_ISOLATED_REQUIRED":"1",
                "CUSTOMER_AUTH_ISOLATED_CONFIG":json.dumps(config)}):
            self.assertEqual(accounts.auth_config(), config)
