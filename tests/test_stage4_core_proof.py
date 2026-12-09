import json
import unittest
from dataclasses import asdict, replace
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app import APP_PAGE, DesktopBridge
from app_settings import Profile, SettingsStore
from catch_e_client import APIError, IdentityError
from contract_workspace import ContractWorkspace
from contract_setup import billing_coverage
from test_stage1 import Response
from test_stage3 import ReviewClient, DRAFT
from catch_e_rate_limit import RateLimitWait
from core_setup import (BASELINE_STATUSES, BILLING_FIELDS, CONTRACT_FIELDS, TARGET_STATUSES, ProofReader, Snapshot,
                        execute, fields, journal_path, make_plan, verify_outcome)


PILOT_PROFILE = Profile("live", "synthetic-live", "example-api")


class PilotSampleClient(ReviewClient):
    def __init__(self, profile):
        super().__init__(profile)
        self.updates = {**BASELINE_STATUSES, "contract_end": "0000-00-00", "finance_end": "0000-00-00"}
        self.billing_updates = {}
        self.sent = []
        self.fail_step = None
        self.periodic_count = 5
        self.bad_final_budget = False

    @property
    def verified(self):
        return self.open

    @property
    def client_id(self):
        return self.profile.client_id

    def select_contract(self, contract_id):
        self.contract_id = contract_id

    def entity(self, kind, record_id):
        data = super().entity(kind, record_id)
        if kind == "contract":
            return {**data, **self.updates}
        return {**data, "billing_flag": "yes"} if kind == "pay_cycle" else data

    def billing(self, contract_id):
        result = super().billing(contract_id)
        result["previous_period"] = 0
        result["billing_structure"].update(self.billing_updates)
        return result

    def arrangements(self, contract_id):
        return []

    def capture(self):
        self.check_session()
        billing = fields(self.billing(self.contract_id)["billing_structure"], BILLING_FIELDS)
        final = None
        rows = []
        if billing["periodic_start_date"]:
            start = date.fromisoformat(billing["periodic_start_date"])
            final = (start + timedelta(days=14 * (billing["periodic_billings"] - 1))).isoformat()
            rows = [{"billing_type_flag": "periodic", "billing_period": period,
                     "billing_date": (start + timedelta(days=14 * (period - 1))).isoformat()}
                    for period in range(1, billing["periodic_billings"] + 1)]
        budgets = {code: rows for code in ("FIN", "MFEE")}
        if self.bad_final_budget and "billing_count" in self.sent:
            budgets["FIN"] = rows[:-1]
        return Snapshot(fields(self.entity("contract", self.contract_id), CONTRACT_FIELDS),
                        billing, "1", "fortnightly", budgets, final)

    def send_once(self, plan):
        self.sent.append(plan.operation)
        if plan.operation == self.fail_step:
            raise APIError("Synthetic proof failure")
        if plan.operation == "billing_count":
            count = plan.payload["periodic_billings"]
            self.updates.update(billing_periods=count, periodic_billings=None)
            self.billing_updates.update(periodic_billings=count, total_billings=count)
            return 201
        if plan.operation == "billing":
            self.updates.update(contract_start=plan.payload["contract_start"], contract_end="2028-04-29",
                                billing_deferred=0, pay_cycle_id="1")
            self.billing_updates.update(periodic_start_date=plan.payload["start_periodic"], billing_interval="fortnightly",
                                        initial_billings=0, periodic_billings=self.periodic_count,
                                        total_billings=self.periodic_count, payment_method="eft")
            return 201
        self.updates.update(plan.payload)
        if plan.operation == "finance":
            self.updates["finance_end"] = "2028-07-20"
        return 200


class ProofTests(unittest.TestCase):
    def setUp(self):
        self.requests = []
        self.profile = Profile("live", "synthetic", "synthetic")
        self.reader = ProofReader(self.profile, "123", clock=lambda: 0, transport=self.transport)
        self.reader.verified, self.reader.token, self.reader.expires_at = True, "synthetic", 100
        patcher = patch("core_setup.known_status_account", lambda profile: profile == self.profile)
        patcher.start()
        self.addCleanup(patcher.stop)
        contract = {key: None for key in CONTRACT_FIELDS}
        contract.update(BASELINE_STATUSES, contract_id="123", term=48, posting_map_id="44", pay_cycle_id="2", start_odometer=42)
        structure = {"periodic_start_date": "", "billing_interval": "monthly", "initial_billings": 0, "periodic_billings": 48}
        self.before = Snapshot(contract, structure, "3", "fortnightly", {"FIN": [], "MFEE": []})
        self.status = make_plan(self.reader, self.before, "status")
        self.active = replace(self.before, contract={**self.before.contract, **TARGET_STATUSES})
        self.billing = make_plan(self.reader, self.active, "billing", settlement="2026-12-05", first_billing="2026-12-10")

    def transport(self, reader, request, timeout):
        self.requests.append(request)
        if request.get_method() == "PATCH":
            response = Response({"contract_id": "123"})
            response.status = 200
        else:
            response = Response({"result": "OK"})
            response.status = 201
        return response

    def test_review_is_bound_to_record_state_and_exact_payload(self):
        self.assertEqual(self.status.payload, TARGET_STATUSES)
        self.assertEqual(self.billing.payload, {"contract_id": "123", "term": 48, "posting_map_id": "44",
                         "contract_start": "2026-12-05", "start_periodic": "2026-12-10", "billing_interval": "fortnightly",
                         "billing_deferred": 0, "payment_method": "eft"})
        drift = replace(self.before, contract={**self.before.contract, "start_odometer": 43})
        self.assertNotEqual(make_plan(self.reader, drift, "status").approval, self.status.approval)
        with self.assertRaises(APIError):
            make_plan(self.reader, self.before, "billing", settlement="2026-12-05", first_billing="2026-12-10")
        self.assertEqual(self.requests, [])

    def test_billing_coverage_compares_the_next_client_billing_with_contract_end(self):
        cases = (
            ("2026-12-11", "2030-12-05", "2030-11-22", 104, "verified", "2030-11-22", "2030-12-06"),
            ("2026-12-09", "2030-12-05", "2030-11-20", 105, "adjustment", "2030-12-04", "2030-12-04"),
            ("2026-12-10", "2030-12-05", "2030-11-21", 104, "verified", "2030-11-21", "2030-12-05"),
        )
        for first, end, saved, count, state, final, next_invoice in cases:
            with self.subTest(first=first):
                check = billing_coverage(first, end, "fortnightly", 104, saved)
                self.assertEqual((check["count"], check["state"], check["final"], check["next"]),
                                 (count, state, final, next_invoice))
        self.assertEqual(billing_coverage("2026-12-11", "2030-12-05", "monthly")["state"], "unsupported")
        self.assertEqual(billing_coverage("2026-12-11", "2030-12-05", "fortnightly", 104, "2030-11-23")["state"], "review")
        overdue = billing_coverage("2026-12-11", "2030-12-05", "fortnightly", 105, "2030-12-06")
        self.assertEqual((overdue["state"], overdue["savedFinal"]), ("review", "2030-12-06"))
        self.assertNotIn("count", overdue)
        multiple = billing_coverage("2026-12-09", "2030-12-05", "fortnightly", 103, "2030-11-06")
        self.assertEqual((multiple["count"], multiple["next"], multiple["final"]), (105, "2030-11-20", "2030-12-04"))
        later_start = billing_coverage("2026-12-23", "2030-12-05", "fortnightly", 103, "2030-11-20")
        self.assertEqual((later_start["state"], later_start["count"], later_start["next"]),
                         ("adjustment", 104, "2030-12-04"))

    def test_capture_uses_quote_pay_cycle_before_default_contract_and_driver_cycles(self):
        contract = {**self.active.contract, "quote_id": "4", "driver_id": "5", "client_id": "6"}
        records = {("contract", "123"): contract,
                   ("driver", "5"): {"client_id": "6", "pay_cycle_id": "2"},
                   ("quote", "4"): {"client_id": "6", "driver_id": "5", "pay_cycle_id": "3"},
                   ("pay_cycle", "3"): {"pay_cycle_code": "fortnightly", "billing_flag": "yes"}}
        with (patch.object(self.reader, "entity", side_effect=lambda kind, key: records[(kind, key)]),
              patch.object(self.reader, "billing", return_value={
                  "billing_started_flag": "no", "previous_period": 0, "billing_structure": self.active.billing}),
              patch.object(self.reader, "arrangements", return_value=[]),
              patch.object(self.reader, "_collection", return_value=[]),
              patch.object(self.reader, "budgets", return_value=[])):
            snapshot = self.reader.capture()
            plan = make_plan(self.reader, snapshot, "billing", settlement="2026-12-05", first_billing="2026-12-10")
        self.assertEqual(snapshot.pay_cycle_id, "3")
        self.assertEqual(plan.payload["billing_interval"], "fortnightly")

    def test_transport_is_scoped_and_does_not_accept_arbitrary_write_fields(self):
        with self.assertRaises(IdentityError):
            self.reader.send_once(replace(self.status, contract_id="124"))
        with self.assertRaises(APIError):
            self.reader.send_once(replace(self.status, payload={**self.status.payload, "start_odometer": 0}))
        with self.assertRaises(APIError):
            self.reader.send_once(replace(self.billing, payload={**self.billing.payload, "override_warnings_flag": "yes"}))
        with self.assertRaises(APIError):
            self.reader._request("PATCH", self.status.path, self.status.payload)
        self.assertEqual(self.requests, [])
        self.assertEqual(self.reader.send_once(self.status), 200)
        self.assertEqual(self.reader.send_once(self.billing), 201)
        self.assertEqual([req.get_method() for req in self.requests], ["PATCH", "POST"])
        self.assertEqual(json.loads(self.requests[0].data), self.status.payload)
        self.assertEqual(json.loads(self.requests[1].data), self.billing.payload)

    def test_status_readback_requires_both_transitions_and_detects_billing_side_effect(self):
        verify_outcome(self.status, self.before, self.active)
        for after in (self.before, replace(self.active, billing={**self.active.billing, "billing_interval": "fortnightly"}),
                      replace(self.active, contract={**self.active.contract, "start_odometer": 0})):
            with self.subTest(after=after), self.assertRaises(APIError):
                verify_outcome(self.status, self.before, after)

    def test_billing_readback_detects_missing_native_calculation(self):
        new_contract = {**self.active.contract, "contract_start": "2026-12-05", "contract_end": "2030-12-04",
                        "billing_deferred": 0, "pay_cycle_id": "3"}
        new_structure = {**self.active.billing, "periodic_start_date": "2026-12-10",
                         "billing_interval": "fortnightly", "periodic_billings": 104, "payment_method": "eft"}
        budgets = {code: [{"billing_type_flag": "periodic"}] for code in ("FIN", "MFEE")}
        after = Snapshot(new_contract, new_structure, "3", "fortnightly", budgets)
        verify_outcome(self.billing, self.active, after)
        for malformed in (replace(after, contract={**new_contract, "contract_end": ""}),
                          replace(after, billing={**new_structure, "periodic_billings": None}),
                          replace(after, budgets={"FIN": [], "MFEE": []})):
            with self.subTest(after=malformed), self.assertRaises(APIError):
                verify_outcome(self.billing, self.active, malformed)

    def test_approval_and_journal_prevent_duplicate_transport(self):
        with TemporaryDirectory() as directory, patch.object(self.reader, "capture", return_value=self.active):
            destination = Path(directory)
            with self.assertRaisesRegex(APIError, "does not match"):
                execute(self.reader, self.status, self.before, "wrong", destination)
            self.assertEqual(self.requests, [])
            after = execute(self.reader, self.status, self.before, self.status.approval, destination)
            self.assertEqual(after, self.active)
            note = json.loads(journal_path(destination, self.status).read_text())
            self.assertEqual(note["state"], "verified")
            with self.assertRaisesRegex(APIError, "journal"):
                execute(self.reader, self.status, self.before, self.status.approval, destination)
            self.assertEqual(len(self.requests), 1)

    def test_uncertain_response_leaves_hold_and_reconciles_without_retry(self):
        with (TemporaryDirectory() as directory,
              patch.object(self.reader, "send_once", side_effect=APIError("timed out")) as send,
              patch.object(self.reader, "capture", return_value=self.active) as read):
            destination = Path(directory)
            with self.assertRaisesRegex(APIError, "timed out"):
                execute(self.reader, self.status, self.before, self.status.approval, destination)
            note = json.loads(journal_path(destination, self.status).read_text())
            self.assertEqual(note["state"], "reconciliation_required")
            self.assertEqual(note["after"], self.active.version)
            send.assert_called_once()
            read.assert_called_once()

    def test_billing_requires_a_verified_status_journal_for_this_baseline(self):
        with TemporaryDirectory() as directory:
            destination = Path(directory)
            for result in (None, {"state": "pending", "after": self.active.version},
                           {"state": "verified", "after": self.before.version}):
                if result is not None:
                    journal_path(destination, self.status).write_text(json.dumps(result), encoding="utf-8")
                with self.subTest(result=result), self.assertRaisesRegex(APIError, "no verified read-back"):
                    execute(self.reader, self.billing, self.active, self.billing.approval, destination)
        self.assertEqual(self.requests, [])


class DesktopPilotTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        for name in ("contract_workspace", "contract_setup", "core_setup"):
            patcher = patch(f"{name}.known_status_account", lambda profile: profile == PILOT_PROFILE)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.workspace = ContractWorkspace(SettingsStore(directory.name), profile=PILOT_PROFILE,
                                           client_factory=PilotSampleClient, core_enabled=True)
        self.addCleanup(self.workspace.close)
        self.assertTrue(self.workspace.sign_in(asdict(PILOT_PROFILE), "synthetic-password")["ok"])
        self.reader = self.workspace.reader
        self.assertTrue(self.workspace.load_contract("123")["ok"])

    def review(self):
        view = self.workspace.snapshot()["contract"]
        self.assertTrue(self.workspace.review_setup("123", view["sourceVersion"], DRAFT)["ok"])
        review = self.workspace.snapshot()["review"]
        self.assertTrue(review["coreReady"], review["coreUnavailable"])
        return review

    def test_desktop_applies_one_review_and_reports_native_results(self):
        review = self.review()
        self.assertEqual(self.reader.sent, [])
        bridge = DesktopBridge(self.workspace)
        self.assertIsNone(bridge.decode(APP_PAGE, json.dumps({"id": 5, "op": "apply_setup", "reviewId": review["id"], "payload": {}})))
        reply = bridge.respond(bridge.decode(APP_PAGE, json.dumps({"id": 5, "op": "apply_setup", "reviewId": review["id"]})))
        self.assertTrue(reply["ok"])
        self.assertEqual(self.reader.sent, ["status", "billing", "vehicle", "finance"])
        result = reply["state"]["coreResult"]
        self.assertEqual((result["state"], result["contractEnd"], result["financeEnd"]), ("Core setup verified", "2028-04-29", "2028-07-20"))
        self.assertFalse(self.workspace.apply_setup(review["id"])["ok"])
        self.assertEqual(len(self.reader.sent), 4)

    def test_desktop_checks_fresh_state_and_stops_after_an_uncertain_operation(self):
        review = self.review()
        self.reader.updates["start_odometer"] = 3
        self.assertFalse(self.workspace.apply_setup(review["id"])["ok"])
        self.assertEqual(self.reader.sent, [])
        self.assertTrue(self.workspace.load_contract("123")["ok"])
        review = self.review()
        self.reader.fail_step = "billing"
        self.assertFalse(self.workspace.apply_setup(review["id"])["ok"])
        self.assertEqual(self.reader.sent, ["status", "billing"])
        result = self.workspace.snapshot()["coreResult"]
        self.assertEqual(result["verified"], ["Contract and order status"])
        self.assertEqual(result["state"], "Core setup stopped")

    def test_guided_setup_pauses_after_billing_and_resumes_after_fresh_lease_read(self):
        self.workspace.payments_enabled = True
        review = self.review()
        version = self.workspace.snapshot()["contract"]["sourceVersion"]
        self.assertFalse(self.workspace.confirm_lease("123", version)["ok"])
        self.assertTrue(self.workspace.apply_setup(review["id"])["ok"])
        self.assertEqual(self.reader.sent, ["status", "billing"])
        self.assertEqual(self.workspace.snapshot()["coreResult"]["state"], "Waiting for Lease Overridden")
        self.reader.updates.update(last_edit="2028-02-29 12:00:00", finance_pmt_regular="110.00")
        self.assertTrue(self.workspace.confirm_lease("123", version)["ok"])
        self.assertEqual(self.reader.sent, ["status", "billing", "vehicle", "finance"])
        state = self.workspace.snapshot()
        self.assertEqual(state["leaseConfirmed"], "123")
        self.assertTrue(state["contract"]["paymentsEligible"])
        self.assertGreater(state["contract"]["sourceVersion"], version)
        current = {row["label"]: row["value"] for row in state["contract"]["rows"]}
        self.assertEqual(current["Registration renewal"], "2029-02-28")
        self.assertEqual(current["Finance end"], "2028-07-20")
        self.assertFalse(self.workspace.confirm_lease("123", version)["ok"])

    def test_guided_setup_can_review_remaining_steps_after_reload(self):
        self.workspace.payments_enabled = True
        self.assertTrue(self.workspace.apply_setup(self.review()["id"])["ok"])
        self.assertTrue(self.workspace.load_contract("123")["ok"])
        review = self.review()
        self.assertTrue(review["coreResuming"])
        self.assertTrue(self.workspace.apply_setup(review["id"])["ok"])
        self.assertEqual(self.reader.sent, ["status", "billing"])
        version = self.workspace.snapshot()["contract"]["sourceVersion"]
        self.assertTrue(self.workspace.confirm_lease("123", version)["ok"])
        self.assertEqual(self.reader.sent, ["status", "billing", "vehicle", "finance"])

    def test_guided_setup_stops_if_protected_fields_change_at_lease_step(self):
        self.workspace.payments_enabled = True
        self.assertTrue(self.workspace.apply_setup(self.review()["id"])["ok"])
        self.reader.updates["start_odometer"] = 9
        version = self.workspace.snapshot()["contract"]["sourceVersion"]
        self.assertFalse(self.workspace.confirm_lease("123", version)["ok"])
        self.assertEqual(self.reader.sent, ["status", "billing"])

    def test_cooldown_resumes_approved_billing_after_verified_status(self):
        self.workspace.payments_enabled = True
        review = self.review()
        send = self.reader.send_once

        def pause_at_billing(plan):
            if plan.operation == "billing":
                raise RateLimitWait(60)
            return send(plan)

        with patch.object(self.reader, "send_once", side_effect=pause_at_billing):
            result = self.workspace.apply_setup(review["id"])
        self.assertTrue(result["resumeAfterCooldown"])
        self.assertEqual(self.reader.sent, ["status"])
        self.assertTrue(self.workspace.apply_setup(review["id"])["ok"])
        self.assertEqual(self.reader.sent, ["status", "billing"])


    def test_guided_setup_stops_before_lease_if_an_invoice_is_missing(self):
        self.workspace.payments_enabled = True
        self.reader.periodic_count = 4
        self.assertFalse(self.workspace.apply_setup(self.review()["id"])["ok"])
        result = self.workspace.snapshot()["coreResult"]
        self.assertEqual(result["state"], "Billing needs review")
        self.assertEqual(result["billingCheck"]["count"], 5)
        self.assertEqual(self.reader.sent, ["status", "billing"])

    def test_guided_correction_requires_separate_approval_and_verifies_saved_budget_dates(self):
        self.workspace.payments_enabled = True
        self.reader.periodic_count = 4
        with patch("core_setup.PROVED_BILLING_COUNT", {("fortnightly", 2, "19")}):
            first_review = self.review()
            self.assertTrue(self.workspace.apply_setup(first_review["id"])["ok"])
            result = self.workspace.snapshot()["coreResult"]
            self.assertEqual(result["state"], "Billing increase ready for approval")
            self.assertEqual(self.reader.sent, ["status", "billing"])
            correction = self.workspace.snapshot()["review"]
            self.assertEqual(correction["billingCorrection"]["count"], 5)
            self.assertFalse(self.workspace.apply_setup(first_review["id"])["ok"])
            self.assertTrue(self.workspace.apply_setup(correction["id"])["ok"])
        result = self.workspace.snapshot()["coreResult"]
        self.assertEqual(result["state"], "Waiting for Lease Overridden")
        self.assertEqual(result["billingCheck"]["state"], "verified")
        self.assertEqual(self.reader.sent, ["status", "billing", "billing_count"])
        version = self.workspace.snapshot()["contract"]["sourceVersion"]
        self.assertTrue(self.workspace.confirm_lease("123", version)["ok"])
        self.assertEqual(self.reader.sent, ["status", "billing", "billing_count", "vehicle", "finance"])

    def test_corrected_count_without_complete_budgets_does_not_unlock_lease(self):
        self.workspace.payments_enabled = True
        self.reader.periodic_count = 4
        self.reader.bad_final_budget = True
        with patch("core_setup.PROVED_BILLING_COUNT", {("fortnightly", 2, "19")}):
            self.assertTrue(self.workspace.apply_setup(self.review()["id"])["ok"])
            self.assertFalse(self.workspace.apply_setup(self.workspace.snapshot()["review"]["id"])["ok"])
        result = self.workspace.snapshot()["coreResult"]
        self.assertEqual(result["state"], "Core setup stopped")
        self.assertIn("FIN billing budget dates", result["error"])
        self.assertEqual(self.reader.sent, ["status", "billing", "billing_count"])


if __name__ == "__main__":
    unittest.main()
