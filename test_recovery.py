"""Fault injection through the production rate limiter with a virtual clock and no network."""
from io import BytesIO
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError

from catch_e_rate_limit import CatchERateLimiter, open_catch_e
import test_variance


class RecoveryTests(TestCase):
    def setUp(self):
        self.fixture = test_variance.VarianceTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.case = self.fixture.case
        self.api = self.case.ws.client
        self.now = 0
        self.events = []
        self.sent = []
        self.intercept = lambda request: None
        self.api.transport = open_catch_e
        self.api.opener = SimpleNamespace(open=self.send)
        self.api.clock = lambda: self.now
        self.limiter = CatchERateLimiter(clock=self.api.clock, wait=self.wait)
        limiter = patch("catch_e_rate_limit.limiter_for", return_value=self.limiter)
        limiter.start()
        self.addCleanup(limiter.stop)
        self.case.ws.handle({"op":"testing", "enabled":True})

    def wait(self, delay):
        self.now += delay

    def send(self, request, timeout):
        limit = 120 if request.selector == "/fm/contract/budgets/update" else 35
        self.assertLessEqual(timeout, limit)
        if limit == 120:
            self.assertGreater(timeout, 119)
        self.sent.append((request.method, request.selector.split("?")[0]))
        self.now += 0.1
        self.intercept(request)
        return self.case.transport(self.api, request, timeout)

    def proceed(self):
        return self.case.ws.handle({"op":"continue"}, progress=self.events.append,
                                   prompt=lambda item: item["approval"])

    @staticmethod
    def throttle(delay):
        raise HTTPError("", 429, "", {"Retry-After": str(delay), "X-RateLimit-Remaining":"0",
                                      "X-RateLimit-secret":"987654"}, BytesIO())

    def test_readback_recovers_and_records_wait(self):
        self.fixture.begin()
        def intercept(request):
            if self.fixture.posted():
                self.intercept = lambda request: None
                self.throttle(60)
        self.intercept = intercept
        result = self.proceed()
        self.assertEqual(result["state"]["phase"], "done", result)
        self.assertEqual(len(self.fixture.posted()), 1)
        self.assertIn({"cooldown":60,"stage":"Payment variances"}, self.events)
        data = self.case.ws.recording.data
        self.assertEqual(data["cooldown_ms"], 60000)
        self.assertGreater(data["pacing_ms"], 0)
        self.assertEqual(data["network_ms"], len(self.sent)*100)
        self.assertEqual(data["request_count"], len(self.sent))
        self.assertEqual(data["budget_rows"], 131*8)
        self.assertEqual(data["budget_pages"], 4)
        self.assertEqual(data["variances"]["before"]["Finance"], "+464.75")
        self.assertEqual(data["variances"]["after"]["Finance"], "-0.30")
        retry = next(r for r in data["requests"] if len(r["attempts"]) == 2)
        self.assertEqual(retry["attempts"][0]["rate_limit"], {"retry-after":60,"x-ratelimit-remaining":0})

    def test_no_patch_replay(self):
        def intercept(request):
            if request.method == "PATCH":
                self.throttle(60)
        self.intercept = intercept
        self.assertFalse(self.case.start()["ok"])
        self.assertEqual(sum(m=="PATCH" for m,_ in self.sent), 1)

    def test_no_post_replay(self):
        self.fixture.begin()
        def intercept(request):
            if request.selector.endswith("/budgets/update"):
                self.throttle(60)
        self.intercept = intercept
        self.assertFalse(self.proceed()["ok"])
        self.assertEqual(self.sent.count(("POST","/fm/contract/budgets/update")), 1)
        self.assertFalse(self.fixture.posted())

    def test_throttled_before_post(self):
        self.case.initial_count = 135
        self.case.end = "2032-02-28"
        def intercept(request):
            if request.method == "PATCH":
                self.limiter.cooldown_until = self.now + 65
        self.intercept = intercept
        reply = self.case.start()
        self.assertIn("not sent",reply["error"])
        self.assertFalse(self.case.ws.job.receipts.get("billing"))
        self.assertFalse(any(method=="POST" for method,_ in self.sent))
        self.assertTrue(self.case.start()["ok"])
        self.assertEqual(self.sent.count(("POST","/fm/contract/billing/edit")),1)

    def test_session_expires_during_cooldown(self):
        self.api.expires_at = 30
        self.intercept = lambda request: self.throttle(60)
        self.assertIn("expired",self.case.start()["error"])
        self.assertEqual(len(self.sent), 1)

    def test_read_retry_limit(self):
        self.intercept = lambda request: self.throttle(15)
        self.assertFalse(self.case.start()["ok"])
        self.assertEqual(len(self.sent),3)

    def test_read_deadline(self):
        self.intercept = lambda request: self.throttle(300)
        self.assertFalse(self.case.start()["ok"])
        self.assertEqual(len(self.sent),1)

    def test_rejected_page_size_falls_back_once(self):
        self.fixture.begin()
        rejected = []
        def intercept(request):
            if "page_size=2500" in request.selector:
                rejected.append(request.selector)
                raise HTTPError("",422,"",{},BytesIO())
        self.intercept = intercept
        self.assertEqual(self.proceed()["state"]["phase"],"done")
        self.assertEqual(len(rejected),1)
        self.assertEqual(self.api.budget_page_size,250)

    def test_delayed_verification_resumes_without_resending(self):
        self.fixture.begin()
        def intercept(request):
            if self.fixture.posted():
                self.intercept = lambda request: None
                self.throttle(240)
        self.intercept = intercept
        self.assertFalse(self.proceed()["ok"])
        self.assertIn("expected", self.case.ws.job.receipts["variance"])
        self.now += 241
        self.assertEqual(self.proceed()["state"]["phase"], "done")
        self.assertEqual(len(self.fixture.posted()),1)
