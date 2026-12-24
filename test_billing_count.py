import unittest

import test_settlement
from billing_count import billing_dates
from catch_e_client import APIError
from test_input import INPUTS


class CalendarTests(unittest.TestCase):
    def test_previous_live_examples(self):
        for first, final, expected in [("2026-12-11", "2030-11-22", 104), ("2026-12-09", "2030-11-20", 105)]:
            dates = billing_dates(first, "2030-12-05", "fortnightly", 104, final)
            self.assertEqual(len(dates), expected)
            self.assertLess(dates[expected], "2030-12-05")

    def test_end_excluded(self):
        for interval, end in [("weekly", "2027-01-08"), ("fortnightly", "2027-01-15"), ("monthly", "2027-02-01")]:
            self.assertEqual(billing_dates("2027-01-01", end, interval, 2, end), {1: "2027-01-01"})

    def test_leap_month_and_anchor(self):
        self.assertEqual(billing_dates("2028-01-31", "2028-04-01", "monthly", 2, "2028-02-29"),
                         {1: "2028-01-31", 2: "2028-02-29", 3: "2028-03-31"})
        with self.assertRaises(APIError):
            billing_dates("2028-02-29", "2028-05-01", "monthly", 1, "2028-02-29")

    def test_common_day_after_first_period(self):
        dates = billing_dates("2027-01-15", "2031-12-20", "monthly", 60, "2031-12-01", 1)
        self.assertEqual((dates[1], dates[2], dates[60]), ("2027-01-15", "2027-02-01", "2031-12-01"))
        self.assertEqual(len(dates), 60)
        self.assertEqual(billing_dates("2028-01-15", "2028-03-31", "monthly", 1, "2028-01-15", "31"),
                         {1:"2028-01-15", 2:"2028-02-29"})
        for day in [32, -1, 0, True, "bad", 15]:
            with self.assertRaises(APIError):
                billing_dates("2027-01-15", "2031-12-20", "monthly", 60, "2031-12-01", day)

    def test_invalid(self):
        for final in [None, "2026-12-31", "2027-01-14"]:
            with self.assertRaises(APIError):
                billing_dates("2027-01-01", "2027-02-01", "weekly", 2, final)


class CorrectionTests(unittest.TestCase):
    def setUp(self):
        self.case = test_settlement.SettlementTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.case.initial_count = 134

    def start(self, prompt):
        return self.case.ws.handle(dict(op="start", inputs=INPUTS), prompt=prompt)

    def test_common_day_resume_after_original_billing_save(self):
        from unittest.mock import patch
        import json
        def monthly(api, request, timeout):
            response = self.case.transport(api, request, timeout)
            if request.selector == "/gb/pay-cycles/4":
                response.seek(0)
                response.truncate()
                response.write(json.dumps(dict(pay_cycle_id="4", pay_cycle_code="monthly")).encode())
                response.seek(0)
            if request.selector == "/fm/contract/billing/edit":
                self.case.contract.update(billing_common_day=1, billing_periods=60)
                self.case.billing["billing_structure"].update(periodic_billings=60, total_billings=60)
                self.case.billing["rental_billing_summary"]["final"]["billing_date"] = "2031-12-01"
            return response
        self.case.end = "2031-12-20"
        self.case.contract["term"] = self.case.quote["term"] = 60
        self.case.ws.client.transport = monthly
        request = dict(op="start",inputs=dict(INPUTS, settlement="21/12/2026",firstBilling="15/01/2027"))
        with patch("billing_count.billing_dates", side_effect=APIError("earlier calendar mismatch")):
            self.assertFalse(self.case.ws.handle(request)["ok"])
        self.case.new_session()
        self.case.ws.client.transport = monthly
        reply = self.case.ws.handle(request)
        self.assertEqual(reply["state"]["phase"], "lease", reply)
        self.assertEqual(len(self.case.writes()), 2)

    def test_decline_then_approve(self):
        prompts = []
        reply = self.start(lambda item: prompts.append(item) or False)
        self.assertTrue(reply["ok"])
        self.assertEqual(reply["state"]["phase"], "start")
        self.assertTrue(prompts[0]["approval"])
        self.assertIn("134 billings to 135", prompts[0]["after"])
        self.assertEqual(len(self.case.writes()), 2)
        reply = self.start(lambda item: True)
        self.assertEqual(reply["state"]["phase"], "lease", reply)
        _, initial, correction = self.case.writes()
        self.assertEqual(correction, dict(initial, contract_end="2032-02-28", periodic_billings=135))
        self.assertEqual(self.case.resume()["state"]["phase"], "done")

    def test_remove_excess(self):
        self.case.initial_count = 136
        self.assertEqual(self.start(lambda item: True)["state"]["phase"], "lease")
        self.assertEqual(self.case.writes()[-1]["periodic_billings"], 135)

    def test_changed_during_approval(self):
        def approve(item):
            self.case.contract["contract_end"] = "2032-03-01"
            return True
        self.assertFalse(self.start(approve)["ok"])
        self.assertEqual(len(self.case.writes()), 2)

    def test_bad_budget_blocks_lease_then_recovers(self):
        self.case.fail = "MFEE"
        reply = self.start(lambda item: True)
        self.assertFalse(reply["ok"])
        self.assertIn("MFEE", reply["error"])
        self.case.fail = None
        self.case.new_session()
        self.assertEqual(self.case.start()["state"]["phase"], "lease")
        self.assertEqual(len(self.case.writes()), 3)

    def test_uncertain_save_not_repeated(self):
        def approve(item):
            self.case.fail = "billing"
            return True
        self.assertFalse(self.start(approve)["ok"])
        self.case.new_session()
        self.assertEqual(self.case.start()["state"]["phase"], "lease")
        self.assertEqual(len(self.case.writes()), 3)
