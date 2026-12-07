from dataclasses import asdict
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from app import APP_PAGE, DesktopBridge
from app_settings import SettingsStore
from catch_e_client import APIError, CatchEClient
from contract_workspace import ContractWorkspace
from ecm_budget_update import (execute_budget_update, execute_ecm_batch, prepare_budget_update, prepare_ecm_batch,
                               reconcile_budget_update, reconcile_ecm_batch)
from ecm_review import annual_fbt_check, capture_ecm_review, scoped_ecm_updates
from test_stage5_payments import PROFILE, PaymentSample, SampleResponse


class EcmReviewDate(date):
    @classmethod
    def today(cls):
        return cls(2026, 12, 6)


class EcmSample(PaymentSample):
    def __init__(self, profile=PROFILE):
        self.fbt_requests = []
        self.unavailable_year = None
        self.payroll = None
        self.ecm_updates = []
        self.budget_requests = []
        super().__init__(profile)
        settings = dict(ecm_flag="yes", fbt_benefit_type="statutory", fbt_treatment_type="standard", fbt_value=60000)
        self.contract.update(settings)
        self.quote.update(settings)
        self.quote["budgets"].update(ECM={"amount_net": "420.00", "amount_gst": "42.00"},
                                     ECMC={"amount_net": "-420.00", "amount_gst": "-42.00"})
        self.set_dates("2026-12-10", "2030-12-04", 104)

    def set_dates(self, first, end, count):
        start = date.fromisoformat(first)
        self.contract["contract_end"] = end
        self.billing_state["billing_structure"].update(periodic_start_date=first, periodic_billings=count, total_billings=count)
        self.billing_state["rental_billing_summary"]["final"]["billing_date"] = (start + timedelta(days=14*(count-1))).isoformat()
        self.rows["FIN"] = self.rows["FIN"][:count]
        for row in self.rows["FIN"]:
            row["billing_date"] = (start + timedelta(days=14*(row["billing_period"]-1))).isoformat()
            row["billing_period_item_no"] = 1
        for code, class_id in zip(self.ECM_CLASSES, ("800034", "800045")):
            self.rows[code] = [{**row, "id": f"{code}-{row['billing_period']}", "posting_class_code": code,
                               "posting_class_id": class_id, "amount_net": 0, "amount_gst": 0} for row in self.rows["FIN"]]

    def respond(self, client, request, *, timeout):
        url = urlsplit(request.full_url)
        query = parse_qs(url.query)
        if url.path == "/fm/contract/budgets":
            self.budget_requests.append((query.get("posting_class_code", [None])[0],
                                         query.get("billing_period", [None])[0], query["page"][0]))
        if url.path == "/fm/clients/345":
            return SampleResponse({"client_id": "345", "name": "Synthetic", "gst_on_ecm_flag": "yes"})
        if url.path == "/fm/contracts/123" and query.get("embed") == ["fbt"]:
            year = int(query["fbt_year_ending"][0])
            self.fbt_requests.append(year)
            if year == self.unavailable_year:
                return SampleResponse(self.contract)
            first = max(date.fromisoformat(self.contract["contract_start"]), date(year-1, 4, 1))
            days = (date(year, 4, 1) - date(year-1, 4, 1)).days
            return SampleResponse({**self.contract, "_embedded": {"fbt": {"fbt_year_ending": f"{year}-03-31",
                                   "start_of_year_date": first.isoformat(), "fbt_year_days": days,
                                   "budget_statutory_rate": 0.2, "budget_fringe_benefit": 3846.58,
                                   "actual_fringe_benefit": 0}}})
        return super().respond(client, request, timeout=timeout)

    def pay_run_dates(self, contract_id):
        return self.payroll

    def send_ecm_once(self, plan):
        period = plan.payload["billing_period"]
        self.ecm_updates.append(period)
        for code, amounts in plan.payload["budgets"].items():
            next(row for row in self.rows[code] if row["billing_period"] == period).update(amounts)
        return 201


class EcmReviewTest(unittest.TestCase):
    def setUp(self):
        clock = patch("ecm_review.date", EcmReviewDate)
        clock.start()
        self.addCleanup(clock.stop)
        self.reader = EcmSample()

    def review(self):
        return capture_ecm_review(self.reader, self.reader.contract.copy(), self.reader.quote, as_of=date(2026, 12, 6))

    def test_fbt_amount_display_rounds_live_api_precision(self):
        check = annual_fbt_check(2027, {"budget_fringe_benefit": Decimal("4152.900000000001"), "actual_fringe_benefit": "NaN"})
        self.assertEqual(check, {"ending": "2027-03-31", "budget": "4,152.90", "actual": None,
                                 "shortfalls": ["budget"], "incomplete": True})

    def test_fbt_check_flags_positive_values_in_either_column(self):
        for budget, actual, expected in ((0, 0, []), (0, "0.01", ["actual"]), (22, 1, ["budget", "actual"])):
            with self.subTest(budget=budget, actual=actual):
                check = annual_fbt_check(2027, {"budget_fringe_benefit": budget, "actual_fringe_benefit": actual})
                self.assertFalse(check["incomplete"])
                self.assertEqual(check["shortfalls"], expected)
        self.assertTrue(annual_fbt_check(2028, None)["incomplete"])

    def test_partial_year_and_exact_april_rollover(self):
        report = self.review()
        first, second, *later = report["years"]
        self.assertEqual(first["coveredDays"], 117)
        self.assertEqual([row["period"] for row in first["periods"]], list(range(1, 9)))
        self.assertEqual(first["target"], "3,846.58")
        self.assertEqual(first["periods"][0]["proposed"]["net"], "437.11")
        self.assertEqual(first["periods"][0]["proposed"]["clearingGst"], "-43.71")
        self.assertEqual(second["periods"][0]["period"], 9)
        self.assertEqual(second["periods"][0]["date"], "2027-04-01")
        self.assertEqual(second["coveredDays"], 366)
        self.assertEqual(second["target"], "12,000.00")
        for year in (first, second, *later):
            self.assertEqual(sum(Decimal(row["gross"].replace(",", "")) for row in year["periods"]), Decimal(year["target"].replace(",", "")))
        self.assertEqual(self.reader.fbt_requests, list(range(2027, 2032)))
        self.assertEqual(self.reader.posts, [])

    def test_lease_ends_in_first_fbt_year(self):
        self.reader.set_dates("2026-12-10", "2027-03-08", 7)
        report = self.review()
        self.assertEqual(report["years"][0]["through"], "2027-03-08")
        self.assertEqual(len(report["years"][0]["periods"]), 7)
        self.assertIsNotNone(report["years"][0]["target"])
        self.assertEqual(len(report["years"]), 1)
        self.assertEqual(self.reader.fbt_requests, [2027])

    def test_ecm_not_required_and_missing_fbt_year(self):
        self.reader.unavailable_year = 2028
        self.reader.contract["ecm_flag"] = self.reader.quote["ecm_flag"] = "no"
        self.reader.rows.clear()
        report = self.review()
        self.assertEqual(report["status"], "ECM not indicated")
        self.assertFalse(report["updates"])
        self.assertIsNone(report["years"][1]["budget"])

    def test_progressed_billing_keeps_saved_rollover_and_withholds_estimate(self):
        self.reader.billing_state["previous_period"] = 10
        report = self.review()
        self.assertEqual(report["years"][0]["periods"], [])
        self.assertEqual(report["years"][1]["periods"], [])
        self.assertEqual(report["years"][2]["periods"][0]["date"], "2028-04-13")

    def test_existing_pairs_and_unbalanced_clearing(self):
        for row in self.reader.rows["ECM"]:
            row.update(amount_net="437.11", amount_gst="43.71")
        for row in self.reader.rows["ECMC"]:
            row.update(amount_net="-437.11", amount_gst="-43.71")
        report = self.review()
        self.assertEqual(report["years"][1]["periods"][0]["saved"]["net"], "437.11")
        self.reader.rows["ECMC"][102]["amount_gst"] = "-1.25"
        report = self.review()
        self.assertIn("unbalanced", report["pairStatus"])
        self.assertFalse(report["updates"])

    def test_reduced_base_and_incomplete_billing(self):
        del self.reader.quote["budgets"]["ECM"]
        report = self.review()
        self.assertEqual(report["years"][1]["target"], "12,000.00")
        self.reader.contract["fbt_reduced_value_date"] = "2027-01-01"
        self.assertIsNone(self.review()["years"][0]["target"])
        self.reader.contract.update(fbt_reduced_value_date="2027-04-01", fbt_reduced_value="40000")
        self.assertEqual(self.review()["years"][1]["target"], "8,000.00")
        self.reader.rows["FIN"].pop()
        report = self.review()
        self.assertFalse(report["updates"])
        self.assertIn("incomplete", report["issues"][0])

    def test_actual_pay_dates_control_fbt_year_and_approval_pair(self):
        self.reader.payroll = [{"billing_period": row["billing_period"], "billing_period_item_no": 1,
                                "pay_run_date": row["billing_date"]} for row in self.reader.rows["FIN"]]
        self.reader.payroll[8]["pay_run_date"] = "2027-03-31"
        report = self.review()
        self.assertTrue(report["payrollVerified"])
        self.assertEqual(report["years"][0]["remainingPays"], 9)
        self.assertEqual(report["years"][1]["periods"][0]["period"], 10)

    def test_selected_period_and_year_scope_preserve_rollover(self):
        report = self.review()
        self.assertEqual(report["billingPeriods"][8], {"period": 9, "date": "2027-04-01", "year": 2028,
                                                     "pending": True, "future": True, "assessed": True})
        _, edit = scoped_ecm_updates(report, 8, "period")
        _, year = scoped_ecm_updates(report, 2, "year")
        _, vary = scoped_ecm_updates(report, 8, "future")
        self.assertEqual([row["period"] for row in edit], [8])
        self.assertEqual([row["period"] for row in year], list(range(2, 9)))
        self.assertEqual([row["period"] for row in vary], list(range(8, 105)))
        self.assertNotEqual(vary[0]["after"], vary[1]["after"])

    def test_batch_applies_only_requested_fbt_year_and_keeps_later_budgets(self):
        self.reader.add_provider_sources()
        with patch("ecm_budget_update.known_status_account", return_value=True), TemporaryDirectory() as directory:
            batch = prepare_ecm_batch(self.reader, 7, "year", billing_dates_confirmed=True)
            self.assertEqual(self.reader.fbt_requests, list(range(2027, 2032)))
            for code in ("FIN", *self.reader.ECM_CLASSES):
                self.assertEqual([page for key, period, page in self.reader.budget_requests if key == code and not period],
                                 ["1", "2", "3", "4", "5"])
            self.assertEqual(batch.preview()["last"]["period"], 8)
            self.assertTrue(all(plan.payload["update_single_period"] == "yes" for plan in batch.plans))
            self.assertEqual(execute_ecm_batch(self.reader, batch, batch.approval, Path(directory)), [7, 8])
            self.assertEqual([entry for entry in self.reader.budget_requests if entry[1]],
                             [(None, "7", "1"), (None, "7", "1"), (None, "8", "1"), (None, "8", "1")])
            self.assertEqual(self.reader.ecm_updates, [7, 8])
            self.assertEqual(self.reader.rows["ECM"][8]["amount_net"], 0)
            next_batch = prepare_ecm_batch(self.reader, 9, "period", billing_dates_confirmed=True)
            self.assertEqual(execute_ecm_batch(self.reader, next_batch, next_batch.approval, Path(directory)), [9])
            self.assertEqual(self.reader.ecm_updates, [7, 8, 9])

    def test_batch_reconciles_an_uncertain_period_without_resending_it(self):
        self.reader.add_provider_sources()
        send = self.reader.send_ecm_once

        def timeout_after_commit(plan):
            result = send(plan)
            if plan.payload["billing_period"] == 7:
                raise APIError("Connection closed after send.")
            return result

        self.reader.send_ecm_once = timeout_after_commit
        with patch("ecm_budget_update.known_status_account", return_value=True), TemporaryDirectory() as directory:
            directory = Path(directory)
            batch = prepare_ecm_batch(self.reader, 6, "year", billing_dates_confirmed=True)
            with self.assertRaisesRegex(APIError, "Period 7 needs reconciliation"):
                execute_ecm_batch(self.reader, batch, batch.approval, directory)
            self.assertEqual(self.reader.ecm_updates, [6, 7])
            self.assertEqual(reconcile_ecm_batch(self.reader, directory), [6, 7])
            remaining = prepare_ecm_batch(self.reader, 6, "year", billing_dates_confirmed=True)
            self.assertEqual(execute_ecm_batch(self.reader, remaining, remaining.approval, directory), [8])
            self.assertEqual(self.reader.ecm_updates, [6, 7, 8])

    def test_batch_holds_a_changed_pay_date_before_sending(self):
        self.reader.add_provider_sources()
        self.reader.payroll = [{"billing_period": row["billing_period"], "billing_period_item_no": 1,
                                "pay_run_date": row["billing_date"]} for row in self.reader.rows["FIN"]]
        with patch("ecm_budget_update.known_status_account", return_value=True), TemporaryDirectory() as directory:
            batch = prepare_ecm_batch(self.reader, 9, "period")
            self.reader.payroll[8]["pay_run_date"] = "2027-04-02"
            with self.assertRaisesRegex(APIError, "confirmed pay dates changed"):
                execute_ecm_batch(self.reader, batch, batch.approval, Path(directory))
            self.assertFalse(self.reader.ecm_updates)

    def test_controlled_update_checks_snapshot_and_prevents_a_repeat(self):
        self.reader.add_provider_sources()
        def send(plan):
            for code, amounts in plan.payload["budgets"].items():
                self.reader.rows[code][0].update(amounts)
            return 201

        with patch("ecm_budget_update.known_status_account", return_value=True), TemporaryDirectory() as directory:
            with self.assertRaisesRegex(APIError, "dates against payroll"):
                prepare_budget_update(self.reader, 1)
            plan, before, _ = prepare_budget_update(self.reader, 1, billing_dates_confirmed=True)
            marker = Path(directory) / "proof.json"
            self.reader.send_ecm_once = send
            with self.assertRaisesRegex(APIError, "approved review"):
                execute_budget_update(self.reader, plan, "incorrect", before, marker)
            self.assertFalse(marker.exists())
            self.assertEqual(execute_budget_update(self.reader, plan, plan.approval, before, marker), 1)
            self.assertIn('"state": "verified"', marker.read_text())
            with self.assertRaises(APIError):
                execute_budget_update(self.reader, plan, plan.approval, before, marker)

    def test_ambiguous_update_reconciles_the_full_pair_without_a_second_send(self):
        self.reader.add_provider_sources()
        sends = []

        def send(plan):
            sends.append(plan)
            self.reader.rows["ECM"][0].update(plan.payload["budgets"]["ECM"])
            raise APIError("Connection closed after request.")

        with patch("ecm_budget_update.known_status_account", return_value=True), TemporaryDirectory() as directory:
            plan, before, _ = prepare_budget_update(self.reader, 1, billing_dates_confirmed=True)
            marker = Path(directory) / "proof.json"
            self.reader.send_ecm_once = send
            with self.assertRaisesRegex(APIError, "Connection closed"):
                execute_budget_update(self.reader, plan, plan.approval, before, marker)
            self.assertIn("reconciliation_required", marker.read_text())
            with self.assertRaisesRegex(APIError, "attempt remains held"):
                reconcile_budget_update(self.reader, marker, 1)
            self.reader.rows["ECMC"][0].update(plan.payload["budgets"]["ECMC"])
            reconcile_budget_update(self.reader, marker, 1)
            self.assertIn('"state": "verified"', marker.read_text())
            self.assertEqual(len(sends), 1)

    def test_allowlist_and_unexpected_fbt_year(self):
        path = "/fm/contracts/123?embed=fbt&fbt_year_ending=2027"
        self.assertTrue(CatchEClient.allows_request("GET", path))
        self.assertFalse(CatchEClient.allows_request("PATCH", path))
        self.assertFalse(CatchEClient.allows_request("GET", path + "&fbt_year_ending=2028"))
        self.assertFalse(CatchEClient.allows_request("GET", path.replace("contracts", "drivers")))
        self.reader._request = lambda *_: {"contract_id": "123", "_embedded": {"fbt": {"fbt_year_ending": "2028-03-31"}}}
        with self.assertRaisesRegex(APIError, "requested FBT year"):
            self.reader.contract_fbt("123", 2027)

    def test_desktop_review_requires_current_record_and_clears_after_reload(self):
        with TemporaryDirectory() as directory:
            workspace = ContractWorkspace(SettingsStore(Path(directory)), profile=PROFILE, client_factory=EcmSample)
            self.addCleanup(workspace.close)
            self.assertTrue(workspace.sign_in(asdict(PROFILE), "fixture-password")["ok"])
            self.assertTrue(workspace.load_contract("123")["ok"])
            bridge = DesktopBridge(workspace)
            version = workspace.snapshot()["contract"]["sourceVersion"]
            request = bridge.decode(APP_PAGE, f'{{"id":1,"op":"review_ecm","contractId":"123","sourceVersion":{version}}}')
            self.assertTrue(bridge.respond(request)["ok"])
            self.assertEqual(workspace.snapshot()["ecmReview"]["years"][1]["periods"][0]["period"], 9)
            self.assertTrue(workspace.load_contract("123")["ok"])
            self.assertIsNone(workspace.snapshot()["ecmReview"])
            self.assertFalse(bridge.respond(request)["ok"])
            self.assertEqual(workspace.reader.posts, [])
