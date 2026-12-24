from email.message import Message
from io import BytesIO
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from catch_e_rate_limit import CatchERateLimiter, open_catch_e

from app import APP_PAGE, DesktopBridge
from app_settings import Profile
from catch_e_client import CatchEClient
import test_settlement


class CancellationTests(unittest.TestCase):
    def setUp(self):
        c = test_settlement.SettlementTests()
        c.setUp()
        self.addCleanup(c.doCleanups)
        self.ws = c.ws
        self.ws.client.transport = self.transport
        self.rows = {str(i): dict(quote_id=i, driver_id=i+1, client_id=11,
                                  status_flag="open", quote_status_id=1) for i in range(1, 51)}
        self.statuses = [dict(description="Cancelled", status_flag="active", quote_status_id=7)]
        self.calls = []
        self.writes = []
        self.fail = self.lost = None

    def transport(self, api, request, timeout):
        path = request.selector
        self.calls.append(path)
        if path == "/qt/quote-statuses?description=cancelled&page=1&page_size=25":
            row = dict(page_count=1, _embedded=dict(qt_quote_statuses=self.statuses))
        else:
            target = path.removeprefix("/qt/quotes/")
            row = self.rows[target]
            if request.method == "PATCH":
                self.writes.append((target, json.loads(request.data)))
                if target == self.fail:
                    raise TimeoutError()
                row.update(json.loads(request.data), status_flag="cancelled")
                if target == self.lost:
                    raise TimeoutError()
        response = BytesIO(json.dumps(row).encode())
        response.headers = Message()
        response.headers["Content-Type"] = "application/json"
        response.status = 200
        return response

    def submit(self, ids="1", prompt=lambda review: True):
        bridge = DesktopBridge(self.ws)
        request = bridge.decode(APP_PAGE, json.dumps(dict(id=1, op="cancel_quotes", quoteIds=ids)))
        return bridge.respond(request, prompt=prompt)

    def test_fifty(self):
        reviews = []
        before = self.ws.snapshot()
        reply = self.submit("\r\n".join(self.rows), lambda review: reviews.append(review) or True)
        self.assertTrue(reply["ok"], reply)
        self.assertEqual([r["cancellation"] for r in reviews], [50])
        self.assertEqual(self.writes, [(i, {"quote_status_id": "7"}) for i in self.rows])
        self.assertEqual(reply["message"].count("Update acknowledged"), 50)
        self.assertEqual(self.ws.snapshot(), before)
        self.assertEqual(len(self.calls), 51)
        self.calls.clear()
        self.assertTrue(self.submit(" ".join(self.rows))["ok"])
        self.assertEqual(self.calls, ["/qt/quotes/" + i for i in self.rows])

    def test_validation(self):
        for ids in (" ".join(self.rows) + " 51", "", None, "1,1", "1 x", "02", "0"):
            self.assertFalse(self.submit(ids)["ok"])
        self.ws.client.profile = Profile("support", "test-only", "example")
        self.assertFalse(self.submit()["ok"])
        self.assertFalse(self.calls)
        self.assertFalse(CatchEClient.allows_request("PATCH", "/qt/quotes/1", {"quote_status_id":"7"}))

    def test_every_status_and_decline(self):
        for i, status in enumerate(("accepted", "deleted", "cancelled"), 1):
            self.rows[str(i)]["status_flag"] = status
        self.rows["4"]["quote_status_id"] = 7
        self.assertFalse(self.submit("5", lambda review: False)["finished"])
        self.assertFalse(self.submit("5", None)["finished"])
        self.assertFalse(self.calls)
        reviews = []
        reply = self.submit("1,2 3;4\n5", lambda review: reviews.append(review) or True)
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(reviews[0]["cancellation"], 5)
        self.assertEqual(reply["message"].count("Update acknowledged"), 5)
        expected = [(i, {"quote_status_id": "7"}) for i in "12345"]
        self.assertEqual(self.writes, expected)
        self.assertTrue(self.submit("1 2 3 4 5")["ok"])
        self.assertEqual(self.writes, expected * 2)

    def test_ambiguous_status(self):
        self.statuses *= 2
        self.assertFalse(self.submit()["ok"])
        self.assertFalse(self.writes)

    def test_lost_response_no_retry_or_readback(self):
        self.lost = "2"
        result = self.submit("1 2 3")
        self.assertIn("1 | Update acknowledged", result["error"])
        self.assertIn("2 | Catch-e did not complete", result["error"])
        self.assertIn("3 | Not attempted", result["error"])
        self.assertEqual(len(self.writes), 2)
        self.assertEqual(len(self.calls), 3)

    def test_rate_limit_resumes_same_quote(self):
        api = self.ws.client
        api.transport = open_catch_e
        now = [0]
        def wait(seconds):
            now[0] += seconds
        limiter = CatchERateLimiter(clock=lambda: now[0], wait=wait)
        attempts = []
        def respond(request, timeout):
            if request.method == "PATCH":
                attempts.append(request.selector)
                if len(attempts) == 2:
                    raise HTTPError(request.full_url, 429, "Wait", {"Retry-After": "60"}, BytesIO())
            return self.transport(api, request, timeout)
        with patch("catch_e_rate_limit.limiter_for", return_value=limiter), patch.object(api.opener, "open", respond):
            result = self.submit("1 2 3")
        self.assertTrue(result["ok"], result)
        self.assertGreaterEqual(now[0], 60)
        self.assertEqual(attempts, ["/qt/quotes/" + i for i in "1223"])
