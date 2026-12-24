"""Settings-only contract termination against the offline transport."""
from email.message import Message
from io import BytesIO
import json
import unittest

from app import APP_PAGE, DesktopBridge
from app_settings import Profile
from catch_e_client import CatchEClient
from fields import TARGET_STATUSES
import test_settlement


class TerminationTests(unittest.TestCase):
    def setUp(self):
        self.case = c = test_settlement.SettlementTests()
        c.setUp()
        self.addCleanup(c.doCleanups)
        c.contract.update(TARGET_STATUSES, reg_no="TBA", terminated_date="0000-00-00")
        self.request = dict(op="terminate", contractId="123456", date="2026-12-21")
        self.changes = dict(contract_status_id="100004", terminated_date="2026-12-21")

    def submit(self, prompt=lambda review: True):
        return self.case.ws.handle(self.request, prompt=prompt)

    def test_review_and_verify(self):
        c = self.case
        prompts = []
        before = c.ws.snapshot()
        result = self.submit(lambda review: prompts.append(review) or True)
        self.assertTrue(result["ok"], result)
        self.assertIn("Verified", result["message"])
        self.assertIn("123456", prompts[0]["message"])
        self.assertIn("21/12/2026", prompts[0]["after"])
        self.assertEqual(c.writes(), [self.changes])
        self.assertEqual([m for m, _, _ in c.calls], ["GET", "GET", "PATCH", "GET"])
        self.assertEqual(before, c.ws.snapshot())
        self.assertIn("No changes", self.submit()["message"])
        self.assertEqual(len(c.writes()), 1)

    def test_cancel_or_no_review(self):
        for prompt in (None, lambda review: False):
            self.assertIn("Cancelled", self.submit(prompt)["message"])
        self.assertFalse(self.case.writes())

    def test_existing_date_or_status(self):
        for status, day in (("100004", None), ("100001", "2026-12-19")):
            self.case.contract.update(contract_status_id=status, terminated_date=day)
            self.assertIn("No changes", self.submit()["message"])
        self.assertFalse(self.case.writes())

    def test_changed_during_review(self):
        def change(review):
            self.case.contract["reg_no"] = "CHANGED"
            return True
        self.assertFalse(self.submit(change)["ok"])
        self.assertFalse(self.case.writes())

    def test_bad_inputs_or_wrong_environment(self):
        for key, value in (("date", "2026-02-30"), ("contractId", "123/456")):
            self.assertFalse(self.case.ws.handle(dict(self.request, **{key:value}), prompt=lambda _:True)["ok"])
        self.case.ws.client.profile = Profile("support", "test-only", "example")
        self.assertFalse(self.submit()["ok"])
        self.assertFalse(self.case.calls)

    def test_block_during_lease(self):
        self.case.contract.update(test_settlement.BASELINE_STATUSES)
        self.assertEqual(self.case.start()["state"]["phase"], "lease")
        self.case.calls.clear()
        self.assertFalse(self.submit()["ok"])
        self.assertFalse(self.case.calls)

    def test_lost_response_verified_without_retry(self):
        def transport(api, request, timeout):
            reply = self.case.transport(api, request, timeout)
            if request.method == "PATCH":
                reply.close()
                raise TimeoutError()
            return reply
        self.case.ws.client.transport = transport
        self.assertIn("Verified", self.submit()["message"])
        self.assertEqual(self.case.writes(), [self.changes])

    def test_unconfirmed_save(self):
        def transport(api, request, timeout):
            reply = self.case.transport(api, request, timeout)
            if request.method == "PATCH":
                self.case.contract["terminated_date"] = None
            return reply
        self.case.ws.client.transport = transport
        result = self.submit()
        self.assertFalse(result["ok"])
        self.assertIn("No retry", result["error"])
        self.assertEqual(self.case.writes(), [self.changes])

    def test_scoped_request(self):
        bridge = DesktopBridge(self.case.ws)
        request = dict(self.request, id=1)
        self.assertEqual(bridge.decode(APP_PAGE, json.dumps(request)), request)
        self.assertIsNone(bridge.decode(APP_PAGE, json.dumps(dict(request, status="100001"))))
        for body in (dict(contract_status_id="100004"), dict(terminated_date="2026-12-21"),
                     dict(self.changes, contract_status_id="100001"), dict(self.changes, order_status_id="1")):
            self.assertFalse(CatchEClient.allows_request("PATCH", "/fm/contracts/123456", body))


    def batch(self, count, fail=None):
        c = self.case
        self.ids = [str(123456 + i) for i in range(count)]
        self.request["contractId"] = "\n".join(self.ids)
        self.rows = {key: dict(c.contract, contract_id=key) for key in self.ids}

        def transport(api, request, timeout):
            target = request.selector.split("/")[-1]
            row = self.rows[target]
            body = json.loads(request.data) if request.data else None
            c.calls.append((request.method, request.selector, body))
            if request.method == "PATCH":
                if target == fail:
                    raise TimeoutError()
                row.update(body)
            reply = BytesIO(json.dumps(row).encode())
            reply.headers = Message()
            reply.headers["Content-Type"] = "application/json"
            reply.status = 200
            return reply
        c.ws.client.transport = transport

    def test_twenty_ids_single_review(self):
        self.batch(20)
        prompts = []
        result = self.submit(lambda review: prompts.append(review) or True)
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(prompts), 1)
        self.assertEqual(prompts[0]["termination"], 20)
        for key in self.ids:
            self.assertIn(key, prompts[0]["message"])
            self.assertIn(key, result["message"])
        self.assertEqual(self.case.writes(), [self.changes]*20)
        self.assertEqual(len(self.case.calls), 80)

    def test_reject_before_lookups(self):
        self.batch(21)
        for value in (self.request["contractId"], "123456 123456", "123456 invalid", "", None):
            self.request["contractId"] = value
            self.assertFalse(self.submit()["ok"])
        self.assertFalse(self.case.calls)

    def test_mixed_list_cancel_and_skip(self):
        self.batch(4)
        self.request["contractId"] = "123456, 123457\r\n123458 123459"
        self.rows["123458"]["terminated_date"] = "2025-02-01"
        self.assertFalse(self.submit(lambda review:False)["finished"])
        self.assertFalse(self.case.writes())
        result = self.submit()
        self.assertIn("123458 | Skipped", result["message"])
        self.assertIn("Verified 3 of 3", result["message"])
        self.assertEqual(len(self.case.writes()), 3)

    def test_stop_after_unverified_change(self):
        self.batch(3, fail="123457")
        result = self.submit()
        self.assertFalse(result["ok"])
        self.assertIn("123456 | Terminated and verified", result["error"])
        self.assertIn("123457 | Could not verify", result["error"])
        self.assertIn("123458 | Not attempted", result["error"])
        self.assertEqual(len(self.case.writes()), 2)
