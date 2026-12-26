"""Offline parity, privacy and failure tests for settlement reporting."""
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest
from unittest.mock import patch

import test_settlement
from catch_e_metrics import record_request
from compare_runs import comparison, load_reports
from test_input import INPUTS


VARIANTS = [
    ("Petrol", 48, "fortnightly", "100001", True),
    ("Petrol", 60, "weekly", None, False),
    ("Diesel", 36, "monthly", "100001", False),
    ("Electric", 48, "fortnightly", "100005", False),
    ("Electric", 60, "monthly", None, True),
    ("Petrol", 24, "weekly", "100004", True),
]


def configure(case, variant):
    fuel, term, cycle, cover, rsa = variant
    if cover:
        case.include_vero()
        case.contract["insurance_term"] = term
        case.quote["insurance"]["insurance_type_id"] = cover
    case.quote["roadside_assistance"] = {"included_flag": "yes" if rsa else "no", "roadside_assistance_plan_id": "7"}
    case.contract.update(fuel_type=fuel, term=term, registration="SECRET-PLATE", driver_name="PRIVATE-NAME")
    case.quote.update(term=term, email="private@example.com")
    wire = []

    def transport(api, request, timeout):
        wire.append((request.method, request.full_url, request.header_items(), request.data))
        reply = case.transport(api, request, timeout)
        if request.selector == "/gb/pay-cycles/4":
            reply.seek(0)
            reply.truncate()
            reply.write(json.dumps(dict(pay_cycle_id="4", pay_cycle_code=cycle)).encode())
            reply.seek(0)
        record_request(request, reply.status, 0.001)
        return reply

    case.ws.client.transport = transport
    return wire


class TestingModeTests(unittest.TestCase):
    def fixture(self, testing=True):
        case = test_settlement.SettlementTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        if testing:
            self.assertTrue(case.ws.handle({"op":"testing","enabled":True})["ok"])
        return case

    def report(self, case, reply):
        code = reply["state"]["runReference"]
        self.assertRegex(code, r"^RUN-\d{4}-\d{4}$")
        self.assertIsNone(reply["state"]["runWarning"])
        return load_reports(Path(case.tmp.name)/"runs", [code])[0]

    def test_payroll_export_in_single_report(self):
        from catch_e_client import APIError
        case = self.fixture()
        configure(case, VARIANTS[0])
        case.start()
        done = case.resume()
        self.assertEqual(self.report(case, done)["payroll"]["status"], "pending")
        advice = dict(contractId="123456", folder="private-folder", rates=[
            dict(stem="private-filename", **{"from":"2027-01-01", "through":"2027-12-31",
                 "count":26,"preTax":"750.39","postTax":"145.67","total":"896.06"})])
        with patch("payroll_advice.prepare", side_effect=[APIError("private-folder"), None, advice]):
            failed = case.ws.handle({"op":"payroll"})
            self.assertFalse(failed["ok"])
            self.assertEqual(self.report(case, failed)["outcome"], "settled_payroll_failed")
            case.ws.handle({"op":"payroll"})
            reply = case.ws.handle({"op":"payroll"})
        data = self.report(case, reply)
        self.assertEqual(data["outcome"], "complete")
        payroll = data["payroll"]
        self.assertEqual([a["status"] for a in payroll["attempts"]], ["failed","cancelled","generated"])
        self.assertEqual((payroll["excel"],payroll["pdf"],payroll["verified"]), (1,1,True))
        self.assertEqual(payroll["periods"][0]["postTax"], "145.67")
        self.assertNotIn("private-", json.dumps(data))
        self.assertEqual(len(list((Path(case.tmp.name)/"runs").glob("RUN-*.json"))),1)
        self.assertEqual(case.ws.handle({"op":"reset"})["state"]["report"]["outcome"],"complete")

    def test_payroll_skip_in_single_report(self):
        case = self.fixture()
        configure(case, VARIANTS[0])
        case.start()
        case.resume()
        reply = case.ws.handle({"op":"skip_payroll"})
        self.assertEqual(self.report(case,reply)["outcome"],"settled_payroll_skipped")
        self.assertFalse(case.ws.payroll_pending)

    def test_six_settlements_identical(self):
        reports = []
        for variant in VARIANTS:
            with self.subTest(variant=variant):
                outcomes = []
                for testing in (False, True):
                    case = self.fixture(testing)
                    wire = configure(case, variant)
                    start = case.ws.handle({"op":"start","inputs":dict(INPUTS, financeRef="001-PRIVATE-REF", registration="PLATE123")})
                    self.assertEqual(start["state"]["phase"], "lease", start)
                    reply = case.resume()
                    self.assertEqual(reply["state"]["phase"], "done", reply)
                    outcomes.append((wire, case.contract, case.entries, case.ws.job.receipts))
                    if not testing:
                        self.assertFalse((Path(case.tmp.name)/"runs").exists())
                        continue
                    self.assertEqual(start["state"]["runReference"], reply["state"]["runReference"])
                    data = self.report(case, reply)
                    self.assertFalse(data["incomplete"])
                    self.assertEqual(data["counts"], dict(Counter(x[0] for x in wire)))
                    self.assertEqual(data["request_count"], len(wire))
                    self.assertEqual(sum(sum(s["counts"].values()) for s in data["stages"]), len(wire))
                    self.assertEqual(data["sources"]["pay_cycle"],variant[2])
                    self.assertEqual(data["decisions"]["roadside"]["outcome"], "yes" if variant[-1] else "no")
                    self.assertEqual(data["decisions"]["insurance"]["outcome"], "included" if variant[3] else "excluded")
                    self.assertEqual(data["decisions"]["fuel_card"]["outcome"], "unchanged" if variant[0]=="Electric" else "yes")
                    last_payment = next(r for r in reversed(data["requests"]) if isinstance(r.get("receipt"), list))
                    self.assertEqual(last_payment["receipt"][0]["periods"], str(variant[1]))
                    event = next(req for req in data["requests"] if req["endpoint"] == "/fm/contract/events")
                    self.assertEqual(event["receipt"], {"event_created": True})
                    for secret in ("PLATE123", "synthetic", "test-only", "001-PRIVATE-REF", "SECRET-PLATE","PRIVATE-NAME",
                                   "private@example.com", "/123456", "Bearer ", "Authorization", "password"):
                        self.assertNotIn(secret, json.dumps(data))
                    reports.append(data)
                self.assertEqual(outcomes[0], outcomes[1])
        self.assertEqual(len(reports),6)
        html = comparison(reports)
        for report in reports:
            self.assertIn(report["reference"], html)
        self.assertIn("Vero High Performance", html)
        self.assertIn("amount_gst", html)
        self.assertNotIn("<script", html)

    def test_consolidated_errors_and_timing(self):
        case = self.fixture()
        case.include_vero()
        case.fail = "finance"
        case.no_internal = True
        clock = [0]
        def acknowledge(item):
            self.assertIsNone(item["reference"])
            # The same file already contains this issue while the operator is deciding.
            current = self.report(case, start)
            self.assertEqual(current["issues"][-1]["stage"], item["stage"])
            self.assertFalse(current["issues"][-1]["acknowledged"])
            clock[0] += 5
            return True
        with patch("run_log.monotonic", side_effect=lambda: clock[0]):
            start = case.start()
            self.assertEqual(self.report(case, start)["result"], "lease")
            clock[0] += 80
            result = case.ws.handle({"op":"continue"},prompt=acknowledge)
        data = self.report(case, result)
        self.assertEqual(data["result"], "partial")
        self.assertEqual(data["processing_ms"],0)
        self.assertEqual(data["popup_ms"],10000)
        self.assertEqual(data["lease_ms"],80000)
        self.assertEqual(len(data["issues"]),2)
        self.assertEqual([issue["stage"] for issue in data["issues"]], ["Finance payments", "Management fee"])
        self.assertTrue(any(row.get("status")==422 for row in data["requests"]))
        for issue in data["issues"]:
            self.assertTrue(issue["acknowledged"])
            self.assertNotIn("reference", issue)
            self.assertTrue(issue["locations"])
        self.assertEqual(data["issues"][0]["http_status"], 422)
        self.assertEqual(data["issues"][0]["request"]["payment_type"], "finance")
        self.assertEqual(data["issues"][0]["saved"], ["billing","registration","finance"])
        self.assertNotIn("PR-",json.dumps(data))
        self.assertEqual(len(list((Path(case.tmp.name)/"runs").glob("*.json"))), 1)
        self.assertFalse((Path(case.tmp.name)/"diagnostics").exists())

    def test_dismissed_error_and_resume_share_one_report(self):
        case = self.fixture()
        case.fail = "management-fee"
        start = case.start()
        stopped = case.ws.handle({"op":"continue"}, prompt=lambda item: False)
        self.assertFalse(stopped["ok"])
        self.assertIsNone(stopped["reference"])
        self.assertNotIn("could not be saved", stopped["error"])
        failed = self.report(case, stopped)
        self.assertEqual(len(failed["issues"]), 1)
        self.assertFalse(failed["issues"][0]["acknowledged"])
        case.fail = None
        final = self.report(case, case.resume())
        self.assertEqual(final["reference"], start["state"]["runReference"])
        self.assertEqual(final["result"], "done")
        self.assertEqual(final["issues"], failed["issues"])
        self.assertFalse((Path(case.tmp.name)/"diagnostics").exists())

    def test_new_start_preserves_previous_run(self):
        case = self.fixture()
        case.billing["billing_started_flag"] = "yes"
        first = self.report(case, case.start())
        case.billing["billing_started_flag"] = "no"
        second = self.report(case, case.start())
        self.assertNotEqual(first["reference"], second["reference"])
        self.assertFalse(second["issues"])
        folder = Path(case.tmp.name)/"runs"
        self.assertEqual(load_reports(folder,[first["reference"]])[0],first)
        self.assertEqual(len(list(folder.glob("*.json"))),2)
        self.assertFalse((Path(case.tmp.name)/"diagnostics").exists())

    def test_unavailable_storage(self):
        case = self.fixture()
        (Path(case.tmp.name)/"runs").write_text("unavailable")
        self.assertTrue(case.start()["ok"])
        reply = case.resume()
        self.assertTrue(reply["ok"])
        self.assertIsNone(reply["state"]["runReference"])
        self.assertTrue(reply["state"]["runWarning"])
        self.assertEqual(len(case.writes()),7)

    def test_failed_report_does_not_influence_writes(self):
        case = self.fixture()
        with patch("run_log.Run.received", side_effect=RuntimeError("test fault")):
            case.start()
            result = case.resume()
        self.assertEqual(result["state"]["phase"],"done")
        self.assertTrue(result["state"]["runWarning"])
        self.assertEqual(len(case.writes()),7)

    def test_mode_persists_and_applies_on_start(self):
        case = self.fixture()
        case.new_session()
        self.assertTrue(case.ws.snapshot()["testing"])
        start = case.start()
        case.ws.handle({"op":"testing", "enabled":False})
        self.assertEqual(case.resume()["state"]["runReference"],start["state"]["runReference"])
        case.ws.handle({"op":"reset"})
        case.new_session()
        self.assertFalse(case.ws.snapshot()["testing"])
        self.assertIsNone(case.start()["state"]["runReference"])

    def test_retry_and_early_failure(self):
        case = self.fixture()
        case.billing["billing_started_flag"] = "yes"
        def transport(api, request, timeout):
            if request.selector.startswith("/fm/contracts/"):
                record_request(request,429,0.02)
            response=case.transport(api, request, timeout)
            record_request(request,response.status,0.01)
            return response
        case.ws.client.transport = transport
        reply=case.start()
        data=self.report(case,reply)
        self.assertEqual(data["request_count"],3)
        self.assertEqual(data["result"],"failed")
        self.assertIsNone(reply["reference"])
        self.assertNotIn("reference", data["issues"][0])
        self.assertEqual(data["requests"][0]["attempts"][0]["status"],429)
        self.assertEqual(case.writes(),[])

    def test_compare_escapes_data(self):
        case = self.fixture()
        data = self.report(case, case.start())
        data["sources"]["test"]="<script>test</script>"
        self.assertIn("&lt;script&gt;", comparison([data]))
        with TemporaryDirectory() as temp:
            with self.assertRaises(ValueError):
                load_reports(Path(temp), ["../../preferences"])

