"""Exercise the real client with offline response bodies."""
from email.message import Message
import gzip
from io import BytesIO
import json
import unittest

from app_settings import Profile
from catch_e_client import APIError, CatchEClient, ResponseTooLarge
from test_settlement import page


class BudgetTransferTests(unittest.TestCase):
    def setUp(self):
        self.api = CatchEClient(Profile("live", "test-only", "example"), transport=self.reply, clock=lambda: 0)
        self.api.verified = True
        self.api.token = "offline"
        self.api.expires_at = 60
        self.rows = [dict(id=i, contract_id="123", billing_period=i // 17 + 1,
                          amount_net="123.45", amount_gst="12.35", posting_class_id=i % 17)
                     for i in range(2210)]
        self.raw = json.dumps(page("contract_budgets", self.rows)).encode()
        self.encoding = "gzip"
        self.body = gzip.compress(self.raw)

    def reply(self, api, request, timeout):
        self.assertEqual(request.get_header("Accept-encoding"), "gzip")
        response = BytesIO(self.body)
        response.headers = Message()
        response.headers["Content-Type"] = "application/json"
        if self.encoding:
            response.headers["Content-Encoding"] = self.encoding
        return response

    def test_same_rows_with_or_without_compression(self):
        self.assertEqual(self.api.lease_budgets("123"), self.rows)
        self.encoding = None
        self.body = self.raw
        self.assertEqual(self.api.lease_budgets("123"), self.rows)

    def test_reject_invalid_stream(self):
        valid = self.body
        for self.body in (valid[:-1], valid + b"x", b"invalid", valid + valid):
            with self.assertRaises(APIError):
                self.api.lease_budgets("123")

    def test_uncompressed_limit(self):
        self.api.MAX_RESPONSE = len(self.raw) - 1
        with self.assertRaises(ResponseTooLarge):
            self.api.lease_budgets("123")
        self.assertEqual(self.api.budget_page_size, 250)
