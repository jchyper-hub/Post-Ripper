"""Offline Lease reconciliation and saved-state recovery."""
import unittest
from datetime import date, timedelta
from unittest.mock import patch

import test_settlement
from settlement import Settlement
from test_input import INPUTS
from variance import ManualLease, gst_plan


class LeaseTests(unittest.TestCase):
    def setUp(self):
        self.case = test_settlement.SettlementTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.case.initial_count = 130
        self.case.end = "2031-12-20"
        self.case.contract.update(term=60)
        self.inputs = dict(INPUTS, settlement="21/12/2026", firstBilling="30/12/2026")
        self.rates = dict(FIN=(401.58,40.16), MAINT=(48.46,4.85), T=(9.23,.92), REG=(35.27,3.53),
                          INS=(96.60,9.66), IFEE=(1.38,.14), F=(93.46,9.35), MFEE=(15.23,1.52), RSA=(2.76,.28))
        self.dates = {i+1:(date(2026,12,30)+timedelta(days=14*i)).isoformat() for i in range(130)}
        self.case.ws.client.lease_budgets = self.rows

    def rows(self, target):
        return [dict(id=j*130+i, contract_id=target, posting_class_code=c, posting_class_id=str(100000+j),
                     billing_period=i, billing_date=d, billing_type_flag="periodic", billing_period_item_no=1,
                     status_flag="pending", payment_method="eft", amount_net=self.case.rates.get(c,net),
                     amount_gst=self.case.gst_rates.get(c,gst))
                for j,(c,(net,gst)) in enumerate(self.rates.items()) for i,d in self.dates.items()]

    def start(self, continued):
        with patch.object(Settlement, "finish") as finish:
            result = self.case.ws.handle(dict(op="start", inputs=self.inputs))
            self.assertEqual(finish.call_count, int(continued), result.get("error"))
        return result

    def posts(self):
        return [b for _,path,b in self.case.calls if path.endswith("/budgets/update")]

    def test_cent_differences_reconcile_once_and_report_original_rates(self):
        self.case.ws.handle(dict(op="testing", enabled=True))
        self.rates.update(FIN=(594.27,59.43), MAINT=(39.61,3.96), INS=(103.04,10.31),
                          F=(110.60,11.06), MFEE=(13.85,1.38))
        state = self.start(True)["state"]
        lines = {row["code"]: row for row in state["report"]["gst_basis"]}
        self.assertEqual(lines["INS"]["difference"], "0.01")
        self.assertEqual(lines["MFEE"]["difference"], "-0.01")
        self.assertEqual(lines["INS"]["rows"], 130)
        self.start(True)
        self.assertEqual(len(self.posts()), 1)
        self.assertEqual(self.posts()[0]["budgets"], {
            "INS": dict(amount_net=103.04, amount_gst=10.30),
            "MFEE": dict(amount_net=13.85, amount_gst=1.39),
            "FIN": dict(amount_net=594.27, amount_gst=59.42)})

    def test_manual_report_identifies_all_outliers_without_saving(self):
        self.case.ws.handle(dict(op="testing", enabled=True))
        self.rates.update(INS=(103.04,10.32), MAINT=(39.61,3.94))
        state = self.start(False)["state"]
        self.assertEqual(state["phase"], "lease")
        lines = {row["code"]: row for row in state["report"]["gst_basis"]}
        self.assertEqual(lines["INS"]["outcome"], "Manual review")
        self.assertEqual(lines["INS"]["net"], "103.04")
        self.assertEqual(lines["INS"]["saved"], "10.32")
        self.assertEqual(lines["INS"]["rounded"], "10.30")
        self.assertEqual(lines["MAINT"]["difference"], "-0.02")
        self.assertFalse(self.posts())

    def test_negative_cent_on_exact_rate(self):
        self.rates["INS"] = (96.60,9.65)
        self.start(True)
        self.assertEqual(self.posts()[0]["budgets"]["INS"]["amount_gst"], 9.66)

    def test_zero_basis_remains_manual_with_diagnostics(self):
        self.case.ws.handle(dict(op="testing", enabled=True))
        self.rates = {code:(net,0) for code,(net,_) in self.rates.items()}
        state = self.start(False)["state"]
        self.assertEqual(state["report"]["gst_basis"][0]["outcome"], "All GST zero")
        self.assertFalse(self.posts())

    def test_initial_reconciliation_and_restart(self):
        self.start(True)
        self.start(True)
        self.assertEqual(self.posts(), [dict(contract_id="123456", billing_period=1, billing_period_item_no=1,
                                              update_single_period="no", budgets={"FIN":dict(amount_net=401.58,amount_gst=40.15)})])

    def test_lost_response_verified_once(self):
        self.case.fail = "vary-timeout"
        self.start(True)
        self.assertEqual(len(self.posts()), 1)
        self.assertFalse(self.case.ws.job.receipts.get("lease_gst"))

    def test_unexpected_saved_gst_never_replayed(self):
        self.case.ws.client.lease_budgets = lambda target: [dict(r, amount_gst=40.16)
            if r["posting_class_code"]=="FIN" and r["billing_period"]==130 else r for r in self.rows(target)]
        self.assertIn("GST", self.start(False)["error"])
        self.assertIn("unresolved", self.start(False)["error"])
        self.assertEqual(len(self.posts()), 1)
        self.case.ws.client.lease_budgets = self.rows
        self.start(True)
        self.assertEqual(len(self.posts()), 1)

    def test_manual_on_unexplained_gst(self):
        self.rates["MAINT"] = (48.46,4.79)
        self.assertEqual(self.start(False)["state"]["phase"], "lease")
        self.assertFalse(self.posts())

    def test_nonuniform_lease_stays_manual(self):
        rows = self.rows("123456")
        rows[-1]["amount_net"] = 2.77
        self.case.ws.client.lease_budgets = lambda _: rows
        self.assertEqual(self.start(False)["state"]["phase"], "lease")
        self.assertFalse(self.posts())

    def test_fee_only_changes_can_require_finance_gst(self):
        self.rates["FIN"] = (401.58,40.15)
        plan = gst_plan((self.dates,{},self.rows("123456"),self.case.end), {"MFEE":{"amount_net":15.25}})
        self.assertEqual(plan, {"MFEE":dict(amount_net=15.25,amount_gst=1.53),
                                "FIN":dict(amount_net=401.58,amount_gst=40.14)})

    def test_c6_balanced_total_still_needs_two_gst_changes(self):
        self.rates.update(FIN=(430.96,43.10), REG=(33.06,3.30), F=(125.66,12.57),
                          INS=(135.87,13.59), MAINT=(39.90,3.99), T=(11.54,1.15))
        self.start(True)
        self.start(True)
        self.assertEqual(len(self.posts()), 1)
        self.assertEqual(self.posts()[0]["budgets"], {
            "FIN": dict(amount_net=430.96, amount_gst=43.09),
            "REG": dict(amount_net=33.06, amount_gst=3.31)})

    def test_gst_only_lines_keep_net_and_share_one_save(self):
        self.rates.update(MAINT=(48.46,4.84), REG=(35.27,3.52), RSA=(2.76,.27), IFEE=(1.38,.13))
        self.start(True)
        self.assertEqual(len(self.posts()), 1)
        self.assertEqual(self.case.gst_rates, dict(MAINT=4.85, REG=3.53, RSA=.28, IFEE=.14, FIN=40.15))
        for code, net in self.case.rates.items():
            self.assertEqual(net, self.rates[code][0])

    def test_gst_only_lines_cannot_be_used_to_change_net(self):
        with self.assertRaises(ManualLease):
            gst_plan((self.dates,{},self.rows("123456"),self.case.end), {"REG":{"amount_net":1}})

    def test_unmapped_rounding_stays_manual(self):
        self.rates["OTHER"] = (33.06,3.30)
        self.assertEqual(self.start(False)["state"]["phase"], "lease")
        self.assertFalse(self.posts())

    def test_active_contribution_stays_manual(self):
        self.rates["ECM"] = (10,1)
        self.assertEqual(self.start(False)["state"]["phase"], "lease")
        self.assertFalse(self.posts())
