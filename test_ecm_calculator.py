"""Offline bridge and transport checks for settled-contract comparisons."""
from email.message import Message
from io import BytesIO
import json
import unittest

from app import APP_PAGE, DesktopBridge
from test_settlement import page
import test_settlement


class CalculatorTests(unittest.TestCase):
    def setUp(self):
        c = test_settlement.SettlementTests()
        c.setUp()
        self.addCleanup(c.doCleanups)
        self.ws = c.ws
        self.ws.client.transport = self.transport
        self.bridge = DesktopBridge(self.ws)
        self.contract = dict(c.contract, contract_start="2027-03-01", contract_end="2027-05-31",
                             fbt_value=36500, ecm_flag="yes")
        self.quote = dict(c.quote, ecm_flag="yes")
        self.budgets = []
        self.calls = []
        for i in range(1,4):
            for code, net in (("FIN",100), ("ECM",500+i), ("ECMC",-500-i)):
                self.budgets.append(dict(contract_id="123456", id=len(self.budgets)+1, posting_class_code=code,
                                         billing_period=i, billing_date=f"2027-0{i+2}-10", billing_type_flag="periodic",
                                         amount_net=net, amount_gst=0, status_flag="billed"))

    def transport(self, api, request, timeout):
        self.assertEqual(request.method, "GET")
        path = request.selector
        self.calls.append(path)
        if path == "/fm/contracts/123456":
            data = self.contract
        elif path == "/qt/quotes/27":
            data = self.quote
        elif path == "/fm/clients/2":
            data = dict(client_id=2, gst_on_ecm_flag="no")
        elif path.startswith("/fm/contract/billing/status?"):
            data = dict(billing_started_flag="yes", billing_structure=dict(periodic_start_date="2027-03-10",
                        periodic_billings=3, billing_interval="monthly", initial_billings=0),
                        rental_billing_summary=dict(final=dict(billing_date="2027-05-10")))
        elif path.startswith("/fm/contract/budgets?"):
            data = page("contract_budgets", self.budgets)
        elif path == "/fm/contracts/123456?embed=fbt&fbt_year_ending=2027":
            data = dict(contract_id=123456, _embedded=dict(fbt=dict(fbt_year_ending="2027-03-31",
                        fbt_year_days=365, start_of_year_date="2027-03-01", budget_statutory_rate=.2,
                        actual_fringe_benefit=0, budget_fringe_benefit=119)))
        elif path == "/fm/contracts/123456?embed=fbt&fbt_year_ending=2028":
            data = dict(contract_id=123456)
        else:
            self.fail(path)
        response = BytesIO(json.dumps(data).encode())
        response.headers = Message()
        response.headers["Content-Type"] = "application/json"
        response.status = 200
        return response

    def submit(self, target="123456"):
        request = self.bridge.decode(APP_PAGE, json.dumps(dict(op="calculate_ecm", id=1, contractId=target)))
        return self.bridge.respond(request)

    def test_operating_saved_comparison(self):
        for record in (self.contract, self.quote):
            record.update(fbt_benefit_type="operating", fbt_business_use=85)
        reply = self.submit()
        self.assertTrue(reply["ok"], reply.get("error"))
        plan = reply["comparison"]
        self.assertEqual([r["proposed"] for r in plan["years"]], ["15.00", "30.00"])
        self.assertEqual(plan["rows"][0]["saved"], ["501.00", "501.00"])
        self.assertFalse(any("embed=fbt" in path for path in self.calls))

    def test_already_billed_read_only(self):
        before = self.ws.snapshot()
        reply = self.submit()
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(before, self.ws.snapshot())
        self.assertEqual(len(self.calls), 7)
        plan = reply["comparison"]
        self.assertEqual(plan["years"][0]["actual"], "0.00")
        self.assertIsNone(plan["years"][1]["actual"])
        self.assertEqual(plan["years"][1]["saved"], "1005.00")
        self.assertEqual(plan["rows"][1]["saved"], ["502.00","503.00"])
        self.assertEqual(plan["rows"][1]["contribution"], ["608.34","0.00","608.34"])
        self.assertEqual(plan["years"][1]["difference"], "0.01")

    def test_existing_budget_guard_and_missing_rows(self):
        self.budgets.pop()
        self.assertIn("Clearing", " ".join(self.submit()["comparison"]["notes"]))
        self.budgets.pop()
        self.assertIsNone(self.submit()["comparison"]["years"][1]["saved"])
        self.budgets.pop()
        self.assertIn("Finance", self.submit()["error"])

    def test_invalid_id_and_exemption(self):
        self.assertFalse(self.submit("1/2")["ok"])
        self.assertFalse(self.calls)
        for record in (self.contract, self.quote):
            record.update(fbt_treatment_type="ev-exempt-reportable", ecm_flag="no")
        self.assertIn("skip", self.submit()["comparison"])
        self.assertEqual(len(self.calls), 2)

    def test_conflicting_quote(self):
        self.quote["ecm_flag"] = "no"
        self.assertIn("conflicting", self.submit()["error"])
        self.assertEqual(len(self.calls), 2)
