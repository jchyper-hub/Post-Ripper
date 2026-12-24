"""Offline reference replacement and partial-run recovery."""
import json
import unittest
from io import BytesIO
from urllib.error import HTTPError

import test_settlement
from app import APP_PAGE, DesktopBridge
from test_input import INPUTS


class FinanceRetryTests(unittest.TestCase):
    def setUp(self):
        self.case = c = test_settlement.SettlementTests()
        c.setUp()
        self.addCleanup(c.doCleanups)
        c.ws.testing = True
        self.assertEqual(c.start()["state"]["phase"], "lease")
        self.reject = 1
        self.fields = {"supplier_reference": {"duplicateReference": "private server text"}}
        self.attempts = []
        self.prompts = []
        c.ws.client.transport = self.transport

    def transport(self, api, request, timeout):
        if request.method == "POST" and request.full_url.endswith("/payment-structures"):
            item = json.loads(request.data)[0]
            if item["payment_type"] == "finance":
                self.attempts.append(item)
                if self.reject:
                    self.reject -= 1
                    data = json.dumps({"validation_messages": {"0": self.fields}}).encode()
                    raise HTTPError("", 422, "", {}, BytesIO(data))
        return self.case.transport(api, request, timeout)

    def proceed(self, *answers):
        replies = iter(answers)
        def answer(item):
            self.prompts.append(item)
            return next(replies)
        return self.case.ws.handle({"op": "continue"}, prompt=answer)

    def test_retry_only_finance(self):
        c = self.case
        result = self.proceed("  000NEW  ")
        self.assertEqual(result["state"]["phase"], "done", result)
        self.assertEqual(result["state"]["inputs"]["financeRef"], "000NEW")
        self.assertEqual([p["duplicate"] for p in self.prompts], [True])
        self.assertEqual(len(self.attempts), 2)
        self.assertEqual(*self.attempts)
        self.assertNotIn("supplier_reference", self.attempts[0])
        self.assertEqual(c.writes()[-3], {"finance_ref": "000NEW"})
        self.assertEqual(len(c.entries), 2)
        self.assertEqual(len(c.events), 1)
        for path in c.ws.store.directory.rglob("*.json"):
            self.assertNotIn("000NEW", path.read_text())
            self.assertNotIn("private server text", path.read_text())

    def test_each_duplicate_requires_an_answer(self):
        self.reject = 2
        result = self.proceed("new", False)
        self.assertEqual(result["state"]["phase"], "partial", result)
        self.assertEqual([p["current"] for p in self.prompts], ["001", "new"])
        self.assertEqual(len(self.attempts), 2)
        self.assertEqual([e["payment_type"] for e in self.case.entries], ["management-fee"])

    def test_mixed_validation_uses_normal_skip(self):
        self.fields["unknown_field"] = {"required": "missing"}
        result = self.proceed(True)
        self.assertEqual(result["state"]["phase"], "partial", result)
        self.assertNotIn("replaceFinance", self.prompts[0])
        self.assertEqual(len(self.attempts), 1)

    def test_changed_reference_stops_before_patch(self):
        def changed(item):
            self.case.contract["finance_ref"] = "changed"
            return "new"
        result = self.case.ws.handle({"op": "continue"}, prompt=changed)
        self.assertFalse(result["ok"])
        self.assertEqual(self.case.contract["finance_ref"], "changed")
        self.assertEqual(len(self.attempts), 1)

    def test_unknown_payment_save_does_not_retry(self):
        self.case.fail = "timeout"
        result = self.proceed("new", True, True)
        self.assertEqual(result["state"]["phase"], "partial", result)
        self.assertIn("pending", self.case.ws.job.receipts["payment-finance"])
        self.assertEqual(len(self.attempts), 2)
        self.assertNotIn("replaceFinance", self.prompts[1])

    def restart(self):
        c = self.case
        c.new_session()
        c.calls.clear()
        def answer(item):
            self.prompts.append(item)
            return item.get("suggested", True)
        return c.ws.handle(dict(op="start", inputs=dict(INPUTS, financeRef="fresh")), prompt=answer)

    def test_legacy_partial_recovery(self):
        c = self.case
        c.ws.client.transport = c.transport
        c.fail = "finance"
        self.assertEqual(self.proceed(True)["state"]["phase"], "partial")
        c.fail = None
        # 1.2.13 stored null for every explicitly rejected payment.
        self.assertNotIn("payment-finance", c.ws.job.receipts)
        c.ws.job.save("payment-finance", None)
        result = self.restart()
        self.assertEqual(result["state"]["phase"], "done", result)
        self.assertFalse(self.prompts[-1]["duplicate"])
        self.assertEqual(len(c.writes()), 2)
        self.assertEqual(c.writes()[0], {"finance_ref":"fresh"})
        self.assertEqual(c.writes()[1][0]["payment_type"], "finance")
        self.assertEqual(len(c.events), 1)

    def test_recovery_blocks_changed_fee(self):
        self.proceed(False)
        self.case.entries[0]["supplier_id"] = "99999"
        self.assertFalse(self.restart()["ok"])
        self.assertFalse(self.case.writes())

    def test_unverified_patch_never_resends_payment(self):
        def ignored_patch(api, request, timeout):
            result = self.transport(api, request, timeout)
            if request.method == "PATCH" and json.loads(request.data) == {"finance_ref": "new"}:
                self.case.contract["finance_ref"] = "001"
            return result
        self.case.ws.client.transport = ignored_patch
        result = self.proceed("new")
        self.assertFalse(result["ok"])
        self.assertEqual(len(self.attempts), 1)
        self.assertIn("finance_change", self.case.ws.job.receipts)

    def test_recovery_blocks_existing_finance(self):
        self.proceed(False)
        self.case.entries.append(dict(self.case.entries[0], payment_type="finance-principal-interest"))
        self.assertFalse(self.restart()["ok"])
        self.assertFalse(self.case.writes())

    def test_bridge_requires_valid_scoped_response(self):
        bridge = DesktopBridge(self.case.ws)
        reply = dict(id=1, op="replace_finance", financeRef="new", token="f"*32)
        self.assertEqual(bridge.decode(APP_PAGE, json.dumps(reply)), reply)
        for change in (dict(token=""), dict(financeRef=True), dict(financeRef=" "*3),
                       dict(financeRef="x"*19), dict(op="acknowledge")):
            self.assertIsNone(bridge.decode(APP_PAGE, json.dumps(dict(reply, **change))))
