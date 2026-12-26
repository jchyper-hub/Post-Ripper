"""Offline coverage for the settlement activity and completion views."""
import json
import unittest
from unittest.mock import patch

import test_ecm
import test_settlement
from settlement_activity import Activity, observe
from test_input import INPUTS


class ActivityTests(unittest.TestCase):
    def test_active_clock_excludes_approval_and_manual_lease(self):
        view = Activity()
        with patch("settlement_activity.monotonic") as clock:
            clock.return_value = 10
            with view.track(lambda item: None):
                clock.return_value = 16
                observe("popup")
                clock.return_value = 100
                self.assertEqual(view.snapshot()["activeMs"], 6000)
                observe("resume", True)
                clock.return_value = 104
            clock.return_value = 200
            with view.track(lambda item: None):
                clock.return_value = 202
            self.assertEqual(view.snapshot()["activeMs"], 12000)

    def test_ev_summary_without_testing_or_extra_requests(self):
        case = test_settlement.SettlementTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.contract.update(manufacturer_name="Example", model_name="EV", driver_name="private",
                             fbt_treatment_type="ev-exempt-reportable")
        case.quote.update(fbt_treatment_type="ev-exempt-reportable")
        messages = []
        case.ws.handle(dict(op="start", inputs=INPUTS), messages.append)
        state = case.ws.handle(dict(op="continue"), messages.append)["state"]
        self.assertEqual(state["phase"], "done")
        self.assertEqual(len(case.calls), 23)
        self.assertIsNone(state["runReference"])
        self.assertEqual(state["summary"]["vehicle"], "Example EV")
        self.assertEqual(state["summary"]["treatment"], "EV exempt")
        self.assertEqual(state["summary"]["count"], 135)
        self.assertEqual(state["summary"]["cycle"], "fortnightly")
        self.assertEqual(state["summary"]["gst"], "manual")
        self.assertIn("FBT-exempt EV", json.dumps(messages))
        for private in ("private", "synthetic", "/fm/", "driver_id", "client_id"):
            self.assertNotIn(private, json.dumps(messages))
        self.assertEqual(case.ws.handle(dict(op="reset"))["state"]["summary"], {})

    def test_live_facts_only_use_received_values(self):
        view = Activity()
        with view.track(lambda message: None):
            observe("sending", "GET", "/fm/contracts/123456", None)
            observe("received", {"term": "60"})
            observe("sending", "GET", "/fm/contract/billing/status", None)
            observe("received", {"rental_billing_summary": {"next": {"net": "910.01"}}})
            self.assertEqual(view.snapshot()["term"], 60)
            self.assertEqual(view.snapshot()["rental"], "910.01")
            observe("ecm_preview", {"rows": [{"year": "2027", "contribution": ["10","1","11"]}]})
            self.assertNotIn("firstPostTax", view.snapshot())
            observe("decision", "ecm", "verified", "one paired change")
            self.assertEqual(view.snapshot()["firstPostTax"], "11")

    def test_request_failure_does_not_report_success(self):
        view, events = Activity(), []
        with view.track(events.append):
            observe("sending","POST","/fm/contract/budgets/update",{"billing_period":9,"budgets":{"ECM":{}}})
            observe("received", None, TimeoutError())
        self.assertEqual(events[0]["activity"]["waiting"], "Saving ECM from billing 9")
        self.assertFalse(any(m["activity"]["line"] for m in events))

    def test_approved_ecm_and_payment_adjustments(self):
        case = test_ecm.Workflow()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.fixture.begin()
        events = []
        state = case.fixture.case.ws.handle(dict(op="continue"), events.append, lambda item: True)["state"]
        self.assertEqual(state["phase"], "done")
        self.assertFalse(state["ecm"].get("reviewFbt"))
        self.assertEqual(sum("unavailable" in note for note in state["ecm"]["notes"]), 2)
        self.assertEqual(state["summary"]["before"]["Finance"], "+464.75")
        self.assertEqual(state["summary"]["after"]["Finance"], "-0.30")
        activity = [m["activity"] for m in events if isinstance(m, dict) and "activity" in m]
        lines = [item["line"] for item in activity]
        self.assertEqual(sum(line.startswith("Verified ECM and clearing") for line in lines), 3)
        self.assertIn("Verified all saved ECM adjustments", lines)
        self.assertEqual(state["summary"]["firstPostTax"], str(state["ecm"]["rows"][0]["contribution"][2]))
        self.assertFalse(state["summary"].get("incomplete"))

    def test_display_fault_does_not_affect_receipts(self):
        view = Activity()
        with view.track(unittest.mock.Mock(side_effect=RuntimeError)):
            observe("sending","POST","/fm/contract/events",[])
            observe("received",{})
        self.assertTrue(view.snapshot()["incomplete"])
