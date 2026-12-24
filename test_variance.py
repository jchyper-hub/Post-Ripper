from decimal import Decimal
import unittest
from unittest.mock import patch

from catch_e_client import APIError, CatchEClient
import test_settlement
from test_input import INPUTS
from variance import replacement


class VarianceTests(unittest.TestCase):
    def setUp(self):
        self.case = test_settlement.SettlementTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.case.initial_count = 131
        self.case.end = "2031-12-19"
        self.case.contract.update(term=60, finance_pmt_initial=1023.87, finance_pmt_regular=1023.87)
        self.case.rates.update(FIN=464.68, MFEE=13.85)
        self.inputs = dict(INPUTS, settlement="20/12/2026", firstBilling="23/12/2026")
        self.prompts = []

    def begin(self):
        reply = self.case.ws.handle(dict(op="start", inputs=self.inputs))
        self.assertEqual(reply["state"]["phase"], "lease", reply)

    def proceed(self, approve=True):
        def prompt(item):
            self.assertTrue(item["approval"])
            self.prompts.append(item)
            return approve
        return self.case.ws.handle(dict(op="continue"), prompt=prompt)

    def posted(self):
        return [body for _, path, body in self.case.calls if path == "/fm/contract/budgets/update"]

    def test_finance_example_and_ignored_surpluses(self):
        self.case.include_vero()
        self.case.rates["INS"] = 75
        self.case.ws.handle(dict(op="testing", enabled=True))
        self.begin()
        reply = self.proceed()
        self.assertEqual(reply["state"]["phase"], "done", reply)
        self.assertEqual(len(self.prompts), 1)
        rows = self.prompts[0]["rows"]
        self.assertEqual(rows[0], dict(label="Finance", variance="+464.75", current="464.68",
                                       proposed="461.13", residual="-0.30"))
        self.assertEqual([r["proposed"] for r in rows[1:]], ["Unchanged", "Unchanged"])
        self.assertEqual(self.posted(), [dict(contract_id="123456", billing_period=1, billing_period_item_no=1,
                                              update_single_period="no", budgets={"FIN": {"amount_net": 461.13, "amount_gst": 46.11}})])

    def test_combined_shortfalls(self):
        self.case.include_vero()
        self.case.rates.update(FIN=400, MFEE=1, INS=30)
        self.begin()
        reply = self.proceed()
        self.assertEqual(reply["state"]["phase"], "done", reply)
        self.assertEqual(len(self.posted()), 1)
        self.assertEqual(self.posted()[0]["budgets"], {"FIN": {"amount_net": 461.13, "amount_gst": 46.11},
                         "MFEE": {"amount_net": 4.58, "amount_gst": 0.46}, "INS": {"amount_net": 47.63, "amount_gst": 4.76}})

    def test_boundaries(self):
        for code in ("FIN", "MFEE", "INS"):
            for change in ("-2.00", "0", "2.00", "2.01", "-2.01"):
                current = Decimal("10")
                variance = Decimal(change)
                target = replacement(code, current, 1000 - variance, 100)
                self.assertEqual(target != current, variance < -2 or (code == "FIN" and variance > 2))

    def test_skip(self):
        self.begin()
        reply = self.proceed(False)
        self.assertEqual(reply["state"]["phase"], "partial")
        self.assertEqual(reply["state"]["skipped"][0]["stage"], "Payment variances")
        self.assertFalse(self.posted())

    def test_changed_before_approval(self):
        self.begin()
        def prompt(item):
            self.case.rates["FIN"] = 480
            return True
        reply = self.case.ws.handle(dict(op="continue"), prompt=prompt)
        self.assertIn("changed during review", reply["error"])
        self.assertFalse(self.posted())

    def test_incomplete_schedule(self):
        self.case.fail = "incomplete"
        self.begin()
        self.assertIn("incomplete", self.proceed()["error"])
        self.assertFalse(self.prompts)
        self.assertFalse(self.posted())

    def test_timeout_recovers_without_reposting(self):
        self.case.fail = "vary-timeout"
        self.begin()
        reply = self.proceed()
        self.assertEqual(reply["state"]["phase"], "done", reply)
        self.assertEqual(len(self.posted()), 1)

    def test_prior_three_budget_recovery_is_read_only(self):
        self.case.include_vero()
        self.case.rates.update(FIN=400, MFEE=1, INS=30)
        self.begin()
        with patch("variance.verify_changed", side_effect=APIError("Interrupted verification")):
            self.assertFalse(self.proceed()["ok"])
        # Simulate the 1.2.17 receipt format.
        self.case.ws.job.receipts["variance"].pop("codes")
        self.case.ws.job.persist()
        self.case.new_session()
        before = len(self.case.writes())
        reply = self.case.ws.handle(dict(op="start", inputs=self.inputs))
        self.assertEqual(reply["state"]["phase"], "done", reply)
        self.assertEqual(len(self.case.writes()), before)
        self.assertIsNone(self.case.ws.job.receipts.get("variance"))

    def test_unconfirmed_timeout_without_saved_change(self):
        original = self.case.transport
        def interrupt(api, request, timeout):
            if request.selector == "/fm/contract/budgets/update":
                self.case.calls.append(("POST", request.selector, {}))
                raise TimeoutError()
            return original(api, request, timeout)
        self.case.ws.client.transport = interrupt
        self.begin()
        reply = self.proceed()
        self.assertFalse(reply["ok"])
        self.assertTrue(reply["state"]["pendingVariance"])
        self.case.new_session()
        reply = self.case.ws.handle(dict(op="start", inputs=self.inputs))
        self.assertIn("unresolved", reply["error"])
        self.assertEqual(len(self.posted()), 1)

    def test_one_cent_error_outside_rounding_rules_is_rejected(self):
        original = self.case.lease_rows
        def wrong_gst():
            rows = original()
            if self.posted():
                rows[0]["amount_gst"] = 46.12  # Both allowed calculations give 46.11.
            return rows
        self.case.lease_rows = wrong_gst
        self.check_mismatch(None)

    def test_zero_gst_is_preserved(self):
        original = self.case.lease_rows
        self.case.lease_rows = lambda: [dict(row, amount_gst=0) for row in original()]
        self.begin()
        reply = self.proceed()
        self.assertEqual(reply["state"]["phase"], "done", reply)

    def check_mismatch(self, failure):
        self.case.fail = failure
        self.begin()
        self.assertIn("GST", self.proceed()["error"])
        self.assertIn("unresolved", self.proceed()["error"])
        self.assertEqual(len(self.posted()), 1)

    def test_bad_gst(self):
        self.check_mismatch("wrong-gst")

    def test_unrelated_change(self):
        self.check_mismatch("collateral")

    def test_write_scope(self):
        body = dict(contract_id="123456", billing_period=1, billing_period_item_no=1,
                    update_single_period="no", budgets={"FIN": {"amount_net": 1.00}})
        self.assertFalse(CatchEClient.allows_request("POST", "/fm/contract/budgets/update", body))
        body["budgets"]["FIN"]["amount_gst"] = .10
        self.assertTrue(CatchEClient.allows_request("POST", "/fm/contract/budgets/update", body))
        for change in [dict(billing_period=2), dict(update_single_period="yes"), dict(payment_method="eft"),
                       dict(budgets={"ECM": {"amount_net": 1}}), dict(budgets={"FIN": {"amount_net": -1}})]:
            self.assertFalse(CatchEClient.allows_request("POST", "/fm/contract/budgets/update", dict(body, **change)))

    def test_variance_includes_gst_only_registration_and_recovers_once(self):
        original = self.case.lease_rows
        def lease_rows():
            rows = original()
            reg = [dict(r, id=r["id"]+10000, posting_class_code="REG", posting_class_id="200003",
                        amount_net=33.06, amount_gst=self.case.gst_rates.get("REG",3.30))
                   for r in rows if r["posting_class_code"]=="FIN"]
            return rows + reg
        self.case.lease_rows = lease_rows
        self.begin()
        with patch("variance.verify_changed", side_effect=APIError("Interrupted verification")):
            self.assertFalse(self.proceed()["ok"])
        self.assertEqual(self.posted()[0]["budgets"], {
            "FIN":dict(amount_net=461.13, amount_gst=46.10),
            "REG":dict(amount_net=33.06, amount_gst=3.31)})
        self.assertIn("REG $3.31", self.prompts[0]["after"])
        self.case.new_session()
        before = len(self.case.writes())
        reply = self.case.ws.handle(dict(op="start", inputs=self.inputs))
        self.assertEqual(reply["state"]["phase"], "done", reply.get("error"))
        self.assertEqual(len(self.case.writes()), before)
