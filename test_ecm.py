from datetime import date, timedelta
from decimal import Decimal
from email.message import Message
from io import BytesIO
import json
import unittest

import ecm
import ecm_update
import test_variance
from catch_e_client import APIError, CatchEClient


def plan(start, first, end, interval="fortnightly", **kwargs):
    dates = []
    while first <= end:
        dates.append(first)
        if interval == "monthly":
            first = date(first.year + (first.month == 12), first.month % 12 + 1, first.day)
        else:
            first += timedelta(days=7 if interval == "weekly" else 14)
    return ecm.project(start, end, dates, interval, Decimal(36500), Decimal(".20"), True, **kwargs)


class Projections(unittest.TestCase):
    def test_example_and_final_partial(self):
        rows, notes = plan(date(2026,12,21), date(2026,12,23), date(2030,12,20))
        first, second = rows[:2]
        self.assertEqual((first["days"], first["target"], first["last"]), ("101/365", "2020.00", 8))
        self.assertEqual(first["contribution"], ["229.55", "22.95", "252.50"])
        self.assertEqual(second["date"], "14/04/2027")
        self.assertEqual(second["days"], "366/366")
        self.assertEqual(second["contribution"], ["255.25", "25.52", "280.77"])
        self.assertEqual(rows[-1]["divisor"], rows[-1]["last"] - rows[-1]["first"] + 1)
        self.assertLess(Decimal(rows[-1]["difference"]), Decimal("0.20"))
        self.assertIn("Final partial year", notes[-1])
        for row in rows:
            self.assertEqual([Decimal(x)+Decimal(y) for x,y in zip(row["contribution"],row["clearing"])], [0]*3)

    def test_final_year_recalculated_across_17_billings(self):
        dates = [date(2026,12,10) + timedelta(days=14*i) for i in range(104)]
        rows, _ = ecm.project(date(2026,12,5), date(2030,12,4), dates, "fortnightly",
                              Decimal(119000), Decimal(".2"), True)
        last = rows[-1]
        self.assertEqual((last["days"], last["target"], last["divisor"]), ("248/365", "16170.96", 17))
        self.assertEqual(last["contribution"], ["864.76", "86.48", "951.24"])
        self.assertEqual(last["difference"], "0.12")

    def test_extra_billing_and_reduction(self):
        for interval, divisor, gross in [("weekly",53,"137.74"), ("fortnightly",27,"270.38")]:
            rows, _ = plan(date(2027,4,1), date(2027,4,1), date(2029,3,31), interval,
                           reduced_on=date(2028,4,1), reduced=Decimal("24000"))
            self.assertEqual(rows[0]["divisor"], divisor)
            self.assertEqual(rows[0]["contribution"][2], gross)
            self.assertEqual(rows[1]["base"], "24000.00")
            self.assertEqual(rows[1]["target"], "4800.00")
            self.assertEqual(rows[1]["divisor"], divisor-1)

    def test_march_single_and_missing(self):
        rows, notes = plan(date(2027,3,20),date(2027,3,24),date(2028,3,31))
        self.assertEqual(rows[0]["contribution"][2], "240.00")
        self.assertFalse(notes)
        for interval, n, extra in [("weekly",4,"35.00"), ("fortnightly",2,"70.00"), ("monthly",1,"140.00")]:
            rows, notes = plan(date(2027,3,25),date(2027,4,7),date(2028,3,31), interval)
            self.assertEqual((rows[0]["last"],rows[0]["recovery"]), (n,extra))
            self.assertEqual(rows[1]["recovery"], "0.00")
            self.assertIn("unconfirmed", notes[0])
            if n == 2:
                self.assertEqual(rows[0]["contribution"][2], "350.77")

    def test_no_gst_and_midyear_reduction(self):
        self.assertEqual(ecm.split(Decimal("101.03"), False), ["101.03","0.00","101.03"])
        rows, _ = plan(date(2027,4,1), date(2027,4,1), date(2028,3,31),
                       reduced_on=date(2027,10,1), reduced=Decimal(24000))
        self.assertEqual([r["days"] for r in rows], ["183/366","183/366"])
        self.assertEqual(rows[1]["date"], "14/10/2027")
        self.assertEqual(rows[0]["contribution"][2], "270.38")
        total = sum(Decimal(r["contribution"][2]) * (r["last"]-r["first"]+1) for r in rows)
        self.assertTrue(Decimal("6050") <= total < Decimal("6050.13"))

    def test_final_year_without_a_billing(self):
        rows, notes = plan(date(2027,4,1), date(2027,4,1), date(2028,4,2))
        self.assertEqual(len(rows), 1)
        self.assertIn("shortfall", notes[-1])

    def test_skip_or_stop_without_reads(self):
        settings = dict(fbt_benefit_type="statutory", fbt_treatment_type="standard", ecm_flag="no")
        snapshot = ({}, {}, [], "")
        for treatment in ("standard", "ev-exempt-reportable"):
            settings.update(fbt_treatment_type=treatment)
            self.assertIn("skip", ecm.preview(None, settings, settings, snapshot, "weekly"))
        with self.assertRaises(APIError):
            ecm.preview(None, settings, {}, snapshot, "weekly")
        with self.assertRaises(APIError):
            ecm.preview(None, settings, settings, ({},{},[dict(posting_class_code="ECM",amount_net=1,amount_gst=0)],""), "weekly")

    def test_read_scope(self):
        self.assertFalse(CatchEClient.allows_request("GET", "/fm/contracts/1?embed=fbt&fbt_year_ending=2027&other=1"))
        self.assertFalse(CatchEClient.allows_request("PATCH", "/fm/clients/2", {}))


class Workflow(unittest.TestCase):
    def setUp(self):
        self.fixture = f = test_variance.VarianceTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.inputs.update(settlement="21/12/2026")
        c = f.case
        c.contract.update(ecm_flag="yes", fbt_value="36500.00")
        c.quote.update(ecm_flag="yes")
        c.ws.handle(dict(op="testing", enabled=True))
        self.extra = []
        self.updates = []
        self.issue = None
        original = c.lease_rows

        def lease_rows():
            if self.issue == "lost-read" and self.updates:
                raise TimeoutError()
            rows = original()
            finance = [r for r in rows if r["posting_class_code"] == "FIN"]
            for entry in finance:
                period = entry["billing_period"]
                for code in ("ECM", "ECMC"):
                    values = dict(amount_net=0, amount_gst=0)
                    for update in self.updates:
                        if period >= update["billing_period"] and self.issue != "ignored":
                            values = update["budgets"][code].copy()
                    if self.updates and self.issue == "wrong-clearing" and code == "ECMC":
                        values["amount_gst"] = 0
                    rows.append(dict(entry, id=len(rows)+1, posting_class_code=code,
                                     posting_class_id="9" if code == "ECM" else "10", **values))
            if self.issue == "changed-gst" and self.updates:
                finance[-1]["amount_gst"] += .01
            return rows
        c.lease_rows = lease_rows
        self.fbt = dict(fbt_year_ending="2027-03-31", start_of_year_date="2026-12-21",
                        fbt_year_days=365, budget_statutory_rate="0.20")
        def transport(api, request, timeout):
            if request.selector == ecm_update.ROUTE and "ECM" in json.loads(request.data)["budgets"]:
                self.assertEqual(request.method, "POST")
                self.updates.append(json.loads(request.data))
                if self.issue == "lost-response":
                    raise TimeoutError()
                data = dict(affected_records=2*(132-self.updates[-1]["billing_period"]))
            elif request.selector == "/fm/contracts/123456?embed=fbt&fbt_year_ending=2027":
                data = dict(contract_id="123456", _embedded=dict(fbt=self.fbt))
            elif request.selector == "/fm/clients/2":
                data = dict(client_id="2", gst_on_ecm_flag="yes")
            else:
                return c.transport(api, request, timeout)
            self.extra.append(request.method)
            response = BytesIO(json.dumps(data).encode())
            response.headers = Message()
            response.headers["Content-Type"] = "application/json"
            response.status = 201 if request.method == "POST" else 200
            return response
        c.ws.client.transport = transport

    def check_fbt_status(self, review, **balances):
        self.fbt.update(balances)
        self.fixture.begin()
        state = self.fixture.proceed()["state"]
        self.assertEqual(state["phase"], "done")
        self.assertTrue(state["ecm"]["applied"])
        self.assertEqual(bool(state["ecm"].get("reviewFbt")), review)

    def test_unavailable_budget_zero_actual(self):
        self.check_fbt_status(False, actual_fringe_benefit=0)

    def test_zero_budget_negative_actual(self):
        self.check_fbt_status(False, budget_fringe_benefit=0, actual_fringe_benefit=-0.01)

    def test_positive_budget_missing_actual(self):
        self.check_fbt_status(True, budget_fringe_benefit=0.01)

    def test_positive_actual_negative_budget(self):
        self.check_fbt_status(True, budget_fringe_benefit=-0.02, actual_fringe_benefit=0.01)

    def operating(self):
        for record in (self.fixture.case.contract, self.fixture.case.quote):
            record.update(fbt_benefit_type="operating", fbt_business_use=85)
        self.fbt.update(budget_fringe_benefit=100, actual_fringe_benefit=100)

    def test_operating_recovery_excludes_pair_and_ignores_statutory_balance(self):
        self.operating()
        f = self.fixture
        f.begin()
        self.issue = "lost-read"
        self.assertFalse(f.proceed()["ok"])
        self.assertEqual(len(self.updates), 1)
        self.issue = None
        f.case.ws.handle(dict(op="reset"))
        reply = f.case.ws.handle(dict(op="start", inputs=f.inputs), prompt=lambda review: True)
        self.assertTrue(reply["ok"], reply.get("error"))
        plan = reply["state"]["ecm"]
        self.assertTrue(plan["operating"] and plan["applied"])
        self.assertEqual(plan["private"], "15")
        self.assertFalse(plan.get("reviewFbt"))
        self.assertEqual(len(self.updates), 1)
        self.assertEqual(self.extra.count("GET"), 3)  # employer GST only

    def test_operating_mismatch_before_writes(self):
        self.operating()
        f = self.fixture
        f.case.quote["fbt_business_use"] = 86
        reply = f.case.ws.handle(dict(op="start", inputs=f.inputs))
        self.assertIn("Business use differs", reply["error"])
        self.assertFalse([verb for verb, _, _ in f.case.calls if verb != "GET"])

    def test_operating_change_during_approval(self):
        self.operating()
        f = self.fixture
        f.begin()
        def change(review):
            if "ecm" in review:
                f.case.contract["fbt_business_use"] = f.case.quote["fbt_business_use"] = 84
            return True
        reply = f.case.ws.handle(dict(op="continue"), prompt=change)
        self.assertIn("changed during review", reply["error"])
        self.assertFalse(self.updates)

    def test_operating_billing_costs_and_rounding(self):
        dates = {1: "2027-03-24", 2: "2027-04-07", 3: "2027-04-21", 4: "2027-05-05"}
        rows = [dict(billing_period=i, billing_type_flag="periodic", billing_date=day,
                     posting_class_code="FIN", amount_net=net, amount_gst=gst)
                for (i, day), (net, gst) in zip(dates.items(), [("882.83","88.28"), ("882.82","88.28"),
                                                                (800,80), ("882.83","88.28")])]
        annual = {}
        plan = ecm.operating_plan(dates, rows, "fortnightly", Decimal(85), "yes", annual)
        self.assertEqual(plan["rows"][0]["contribution"], ["132.43", "13.24", "145.67"])
        self.assertEqual(annual[2027], Decimal("145.67"))
        changes = ecm_update.changes_for(plan, "123456")
        self.assertEqual([c["billing_period"] for c in changes], [1,3,4])
        self.assertEqual(changes[1]["budgets"]["ECMC"], dict(amount_net=-120, amount_gst=-12))
        plan = ecm.operating_plan(dates, rows, "fortnightly", Decimal(85), "no")
        self.assertEqual(plan["rows"][0]["contribution"], ["145.67", "0.00", "145.67"])
        with self.assertRaises(APIError):
            ecm.operating_plan(dates, rows + rows, "fortnightly", Decimal(85), "yes")

    def test_after_variance(self):
        f = self.fixture
        f.begin()
        self.assertFalse(self.extra)
        reply = f.proceed()
        self.assertTrue(reply["ok"], reply)
        report = reply["state"]["ecm"]
        self.assertEqual(report["rows"][0]["contribution"][2], "252.50")
        self.assertTrue(report["applied"])
        self.assertEqual([u["billing_period"] for u in self.updates], [1,9,113])
        self.assertEqual(self.extra.count("POST"), 3)
        self.assertEqual(f.prompts[-1]["periods"], [1,9,113])
        for change in self.updates:
            self.assertEqual(change["update_single_period"], "no")
            self.assertEqual(change["contract_id"], "123456")
            self.assertEqual(change["billing_period_item_no"], 1)
            pair = change["budgets"]
            self.assertEqual(set(pair), {"ECM","ECMC"})
            self.assertEqual(pair["ECMC"], {k:-v for k,v in pair["ECM"].items()})
        self.assertEqual(f.case.ws.recording.data["ecmPreview"]["rows"], report["rows"])
        self.assertFalse(reply["state"]["runWarning"])
        self.assertEqual(len(f.posted()), 1)
        self.assertFalse({"ECM","ECMC"} & f.posted()[0]["budgets"].keys())

    def test_wrong_year_stops_and_recovery_does_not_repeat_variance(self):
        f = self.fixture
        f.begin()
        self.fbt.update(fbt_year_ending="2028-03-31")
        reply = f.proceed()
        self.assertFalse(reply["ok"])
        self.assertEqual(reply["stage"], "Employee contribution")
        self.fbt.update(fbt_year_ending="2027-03-31")
        reply = f.proceed()
        self.assertTrue(reply["ok"], reply)
        self.assertTrue(reply["state"]["ecm"]["rows"])
        self.assertEqual(len(f.posted()), 1)

    def test_later_then_resume_without_variance_replay(self):
        f = self.fixture
        f.begin()
        reply = f.case.ws.handle(dict(op="continue"), prompt=lambda review: "ecm" not in review)
        self.assertTrue(reply["state"]["pendingEcm"], reply)
        self.assertEqual(reply["state"]["phase"], "lease")
        self.assertFalse(self.updates)
        reply = f.proceed()
        self.assertEqual(reply["state"]["phase"], "done", reply)
        self.assertEqual(len(f.posted()), 1)

    def test_stale_approval(self):
        f = self.fixture
        f.begin()
        def change(review):
            if "ecm" in review:
                f.case.contract["fbt_value"] = 38000
            return True
        reply = f.case.ws.handle(dict(op="continue"), prompt=change)
        self.assertIn("changed during review", reply["error"])
        self.assertFalse(self.updates)

    def test_lost_receipt_verified_once(self):
        f = self.fixture
        f.begin()
        self.issue = "lost-response"
        reply = f.proceed()
        self.assertEqual(reply["state"]["phase"], "done", reply)
        self.assertEqual(len(self.updates), 3)

    def test_interrupted_restart(self):
        f = self.fixture
        f.begin()
        self.issue = "lost-read"
        self.assertFalse(f.proceed()["ok"])
        self.assertEqual(len(self.updates), 1)
        self.issue = None
        f.case.ws.handle(dict(op="reset"))
        prompts = []
        reply = f.case.ws.handle(dict(op="start", inputs=f.inputs), prompt=lambda r: prompts.append(r) or True)
        self.assertEqual(reply["state"]["phase"], "done", reply)
        self.assertEqual(prompts[0]["completed"], 1)
        self.assertEqual([u["billing_period"] for u in self.updates], [1,9,113])
        self.assertEqual(len(f.posted()), 1)

    def check_stop(self, problem):
        f = self.fixture
        f.begin()
        self.issue = problem
        for _ in range(2):
            reply = f.proceed()
            self.assertFalse(reply["ok"], reply)
            self.assertEqual(len(self.updates), 1)
            self.assertTrue(reply["state"]["pendingEcm"])

    def test_ignored_post(self):
        self.check_stop("ignored")

    def test_unrelated_gst(self):
        self.check_stop("changed-gst")

    def test_wrong_clearing(self):
        self.check_stop("wrong-clearing")

    def test_narrow_write_scope(self):
        good = dict(contract_id="123456", billing_period=9, billing_period_item_no=1,
                    update_single_period="no", budgets={"ECM":dict(amount_net=20, amount_gst=2),
                                                       "ECMC":dict(amount_net=-20, amount_gst=-2)})
        def allowed(**changes):
            return CatchEClient.allows_request("POST", ecm_update.ROUTE, dict(good, **changes))
        self.assertTrue(allowed())
        self.assertFalse(allowed(billing_period=0))
        self.assertFalse(allowed(update_single_period="yes"))
        self.assertFalse(allowed(budgets=dict(good["budgets"], ECMC=dict(amount_net=-20, amount_gst=0))))
        self.assertFalse(allowed(budgets=dict(good["budgets"], FIN=dict(amount_net=0, amount_gst=0))))
