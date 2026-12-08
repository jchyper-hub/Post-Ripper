"""Synthetic payment sources, schedules, transport and interruption checks."""

from copy import deepcopy
from dataclasses import asdict, replace
from datetime import date, timedelta
from decimal import Decimal
from email.message import Message
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from app import APP_PAGE, DesktopBridge
from app_settings import Profile, SettingsStore
from catch_e_client import APIError
from contract_setup import next_month
from core_setup import journal_path
from contract_workspace import ContractWorkspace
from payment_setup import (INSURANCE, PATH, INSURANCE_CLASSES, PaymentReader, execute_payment, inspect_payment, payment_body, payment_lock,
                           payment_plan, read_marker)


PROFILE = Profile("live", "synthetic-payments", "synthetic")
PAYMENT_CONFIG_SAMPLE = {
    "finance": ("800000", "800006", 1, 1, "fortnightly", "standard", True),
    "management-fee": ("800000", "800014", 0, 1, "fortnightly", "standard", True),
    INSURANCE: ("800000", "800009", 0, 1, "fortnightly", "standard", True),
}


class SampleResponse(BytesIO):
    def __init__(self, value, status=200):
        super().__init__(json.dumps(value, default=float).encode())
        self.status = status
        self.headers = Message()
        self.headers["Content-Type"] = "application/json"


class PaymentSample(PaymentReader):
    def __init__(self, profile=PROFILE):
        super().__init__(profile, "123", transport=self.respond)
        self.authenticate("fixture-password")
        self.created = []
        self.schedules = {}
        self.posts = []
        self.read_pages = []
        self.fail = None
        self.regular = Decimal("200.10")
        self.contract = dict(contract_id="123", quote_id="456", driver_id="234", client_id="345",
                             contract_status_id="800001", order_status_id="800008", term=48, periods_deferred=1,
                             posting_map_id="800000", financier_id="800270", pay_cycle_id="800123",
                             contract_start="2026-12-05", contract_end="2030-12-04", reg_renewal="2027-12-05",
                             start_odometer_date="2026-12-05", finance_start="2026-12-05", finance_end="2030-11-05",
                             finance_ref="Synthetic ref", finance_advance_arrears="arrears",
                             finance_pmt_first_date="2027-01-20", finance_due_day=20, report_finance_payments_flag="yes",
                             finance_pmt_initial=self.regular, finance_pmt_regular=self.regular, billing_deferred=0)
        self.quote = dict(quote_id="456", driver_id="234", client_id="345", term=48, periods_deferred=1,
                          posting_map_id="800000", supplier_id_financier="800270", pay_cycle_id="800123",
                          policy_owner_type="insurer_internal", insurance={"included_flag": "yes", "supplier_id": "800272"},
                          finance_pmt_net=self.regular, finance_pmt_gst=Decimal("20.01"),
                          budgets={"FIN": {"posting_class_id": "800006"},
                                   "MFEE": {"posting_class_id": "800014", "amount_net": Decimal("30"), "amount_gst": Decimal("3")}})
        self.billing_state = {"billing_started_flag": "no", "previous_period": 0,
                              "rental_billing_summary": {"final": {}},
                              "billing_structure": {"billing_interval": "fortnightly", "initial_billings": 0,
                                                    "payment_method": "eft",
                                                    "periodic_start_date": "2026-12-10"}}
        self.rows = {}
        self.set_term(48)

    def set_term(self, term):
        start = date.fromisoformat(self.contract["contract_start"])
        end = next_month(start, start.day, term) - timedelta(days=1)
        self.contract.update(term=term, contract_end=end.isoformat(),
                             finance_end=next_month(start, start.day, term - 1).isoformat())
        self.quote["term"] = term
        billing = self.billing_state["billing_structure"]
        first_billing = date.fromisoformat(billing["periodic_start_date"])
        count = (end - first_billing - timedelta(days=1)).days // 14 + 1
        billing.update(periodic_billings=count, total_billings=count)
        last_billing = first_billing + timedelta(days=14 * (count - 1))
        self.billing_state["rental_billing_summary"]["final"]["billing_date"] = last_billing.isoformat()
        for code, class_id, net, gst, delta in (("FIN", "800006", self.regular, Decimal("20.01"), Decimal("1")),
                                                 ("MFEE", "800014", Decimal("30"), Decimal("3"), Decimal("-1"))):
            result_net = net * (term - 1 if code == "FIN" else term)
            self.rows[code] = [{"id": f"{code}-{n}", "contract_id": "123", "posting_class_code": code,
                                "posting_class_id": class_id, "billing_period": n, "billing_type_flag": "periodic",
                                "status_flag": "pending", "amount_net": (result_net + delta) if n == 1 else 0,
                                "amount_gst": gst if n == 1 else 0} for n in range(1, count + 1)]

    def add_provider_sources(self):
        self.quote["insurance"].update(billing_type="monthly", fund_1st_year_flag="no", cost="300.00", fire_service_levy="3.00",
                                       broker_fee_monthly=0, stamp_duty="18.00", annual_insurance="3852.00", insurance_type_id="800004")
        self.quote["budgets"]["INS"] = {"posting_class_id": "800009", "amount_net": "321.00", "amount_gst": "32.10"}
        self.contract.update(supplier_id_insurer="800272", insurance_type="Comprehensive", policy_owner_type="insurer_internal",
                             insurance_term=0, insurance_start="0000-00-00", insurance_self_billing="no", insurance_base="300.00",
                             insurance_fire_service_levy="3.00", insurance_broker_fee_monthly=0, insurance_stamp_duty="18.00")
        budget_net = Decimal("321.00") * self.contract["term"] + Decimal("0.37")
        self.rows["INS"] = [{**row, "id": f"INS-{n}", "posting_class_code": "INS", "posting_class_id": "800009",
                             "amount_net": budget_net if n == 1 else 0} for n, row in enumerate(self.rows["FIN"], 1)]

    def respond(self, _client, request, *, timeout):
        parts = urlsplit(request.full_url)
        path = parts.path
        query = {key: values[0] for key, values in parse_qs(parts.query).items()}
        method = request.get_method()
        if path == "/":
            return SampleResponse({"environment": "production"})
        if path == "/authenticate":
            return SampleResponse({"access_token": "synthetic"})
        if path == "/ping":
            return SampleResponse({"pong": {"environment": "production", "clientId": self.client_id}})
        if method == "POST" and path == PATH:
            body = json.loads(request.data)
            self.posts.append(body)
            return self.create(body[0])
        supplier = {"supplier_id": "800003", "supplier_code": "INTERNAL", "status": "Active"}
        direct = {"/fm/contracts/123": self.contract, "/fm/drivers/234": {"driver_id": "234", "client_id": "345",
                  "pay_cycle_id": "800124"}, "/qt/quotes/456": self.quote, "/fm/suppliers/800270":
                  {"supplier_id": "800270", "status": "Active"}, "/fm/clients/345": {"client_id": "345", "name": "Synthetic"},
                  "/fm/suppliers/800272": {"supplier_id": "800272", "supplier_code": "SAMPLE-INSURER", "status": "Active", "supplier_type": "insurer"},
                  "/gb/pay-cycles/800123": {"pay_cycle_id": "800123", "pay_cycle_code": "fortnightly", "billing_flag": "yes"},
                  "/fm/contract/billing/status": self.billing_state}
        if path in direct:
            return SampleResponse(direct[path])
        if path.startswith(PATH + "/"):
            return SampleResponse(next(row for row in self.created if row["contract_payment_structure_id"] == path.split("/")[-1]))
        if path == PATH:
            result = "fm_contract_payment_structures", [row for row in self.created if row["status_flag"] == query["status_flag"]]
        elif path == "/fm/contract/payment-schedules":
            self.read_pages.append(int(query["page"]))
            result = "fm_contract_payment_schedules", self.schedules[query["contract_payment_structure_id"]]
        elif path == "/fm/contract/budgets":
            code = query.get("posting_class_code")
            rows = self.rows[code] if code else [row for rows in self.rows.values() for row in rows]
            if "billing_period" in query:
                rows = [row for row in rows if row["billing_period"] == int(query["billing_period"])]
            result = "fm_contract_budgets", rows
        elif path == "/fm/suppliers":
            result = "fm_suppliers", [supplier] * (2 if self.fail == "suppliers" else 1)
        elif path == "/gl/posting-maps":
            result = "gl_posting_maps", [{"posting_map_id": "800000", "gst_on_finance_payment_method": "standard"}]
        else:
            raise AssertionError(path)
        key, rows = result
        page = int(query["page"])
        size = int(query["page_size"])
        total = len(rows)
        page_rows = rows[size*(page-1):size*page]
        if self.fail == "short page" and path.endswith("payment-schedules") and page == min(2, (total+size-1)//size):
            page_rows = page_rows[:-1]
        return SampleResponse({"_embedded": {key: page_rows}, "total_items": total, "page_count": (total+size-1)//size,
                               "page": page if total else 0})

    def create(self, body):
        if self.fail == "validation rejected":
            response = SampleResponse({"status": 422, "validation_messages": {"0": {
                "supplier_reference": {"duplicateReference": "Do not store the raw reference"},
                "unknown": {"unknownCode": "Do not expose arbitrary details"},
            }}})
            raise HTTPError("https://api.catch-e.com" + PATH, 422, "Failed Validation", response.headers, response)
        if self.fail == "timeout without commit":
            raise TimeoutError
        kind = body["payment_type"]
        finance = kind == "finance"
        first = date.fromisoformat(body["first_payment_due"])
        count = body["total_payments"] - body.get("periods_deferred", 0)
        structure_id = str(800 + len(self.created))
        detail = {key: value for key, value in body.items() if key not in ("first_payment", "first_gst", "regular_gst", "amounts", "amount_gst")}
        detail.update(status_flag="active", contract_payment_structure_id=structure_id,
                      periods_deferred=body.get("periods_deferred", 0), final_payment_due=next_month(first, body["due_day"], count-1).isoformat(),
                      payment_stop_date_flag="no", payment_stop_date="0000-00-00",
                      payment_on_hold_date_flag="no", payment_on_hold_date="0000-00-00")
        if self.fail == "hold":
            detail["payment_on_hold_date_flag"] = "yes"
        if finance:
            detail["supplier_reference"] = self.contract["finance_ref"]
            detail.pop("final_payment_due")
        self.created.append(detail)
        schedule = []
        for offset in range(count):
            if kind == INSURANCE:
                due = first if offset == 0 else next_month(first, body["due_day"], offset)
                for code, gst in (("INS", "30.00"), ("FSL", "0.30"), ("INSFEE", "0"), ("ISD", "0")):
                    schedule.append({"contract_payment_structure_id": structure_id, "posting_class_id": INSURANCE_CLASSES[code],
                                     "payment_period_no": offset + 1, "payment_period_item_no": 1, "status_flag": "pending",
                                     "payment_date": due.isoformat(), "amount_net": body["amounts"][code], "amount_gst": gst})
                continue
            net = (body["first_payment"] if offset == 0 else body.get("amounts", {}).get("FIN", 0)) if finance else body["amounts"]["MFEE"]
            gst = (body["first_gst"] if offset == 0 else body["regular_gst"]) if finance else body["amount_gst"]
            if self.fail == "bad GST" and offset == 30:
                gst = Decimal("0")
            schedule.append({"contract_payment_structure_id": structure_id,
                             "posting_class_id": "800006" if finance else "800014", "payment_period_no": offset+1,
                             "payment_period_item_no": 1, "status_flag": "pending",
                             "payment_date": next_month(first, first.day, offset).isoformat(), "amount_net": net, "amount_gst": gst})
        self.schedules[structure_id] = schedule
        if self.fail == "timeout after commit":
            raise TimeoutError
        return SampleResponse({"created": [{"contract_id": "999" if self.fail == "wrong receipt" else "123",
                                            "contract_payment_structure_id": structure_id, "periods": count,
                                            "payment_type": kind, "posting_class_code": None}]}, 201)


class PaymentsTest(unittest.TestCase):
    def setUp(self):
        fixture = patch("payment_setup.known_status_account", lambda profile: profile == PROFILE)
        fixture.start()
        self.addCleanup(fixture.stop)
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.journal = Path(tmp.name)
        self.reader = PaymentSample()

    def plan(self, operation="finance"):
        before = self.reader.capture_payments(operation)
        return payment_plan(self.reader, before, operation)

    def apply(self, plan):
        return execute_payment(self.reader, plan, plan.approval, self.journal, controlled=True)

    def test_rate_limited_finance_preflight_leaves_no_create_attempt(self):
        plan = self.plan()
        with patch.object(self.reader, "capture_payments", side_effect=APIError("Rate limited", 429)):
            with self.assertRaisesRegex(APIError, "did not submit a Finance schedule"):
                self.apply(plan)
        self.assertFalse(journal_path(self.journal, plan).exists())
        self.assertEqual(self.reader.posts, [])

    def test_rate_limited_fee_readback_recovers_existing_schedule(self):
        before = self.reader.capture_payments("management-fee")
        plan = payment_plan(self.reader, before, "management-fee")
        with patch.object(self.reader, "capture_payments", side_effect=[before, APIError("Rate limited", 429)]):
            with self.assertRaisesRegex(APIError, "created Management Fee arrangement"):
                self.apply(plan)
        marker = json.loads(journal_path(self.journal, plan).read_text(encoding="utf-8"))
        self.assertEqual((marker["state"], marker["structureId"]), ("reconciliation_required", "800"))
        current = self.reader.capture_payments("management-fee")
        result = inspect_payment(self.reader, plan, current, self.journal)
        self.assertEqual((result["state"], result["actual"]), ("recovered", 48))
        self.assertEqual(len(self.reader.posts), 1)

    def test_both_types_exact_payloads_complete_native_readback_and_inclusive_variance(self):
        finance = self.plan()
        self.assertEqual(json.loads(payment_body(finance)), [{
            "contract_id": "123", "payment_type": "finance", "supplier_id": "800270", "payment_interval": "monthly",
            "due_day": 20, "total_payments": 48, "first_payment_due": "2027-01-20", "periods_deferred": 1,
            "amounts": {"FIN": 200.10}, "first_payment": 200.10, "first_gst": 20.01, "regular_gst": 20.01}])
        result = self.apply(finance)
        self.assertEqual((result["total"], result["deferred"], result["actual"]), (48, 1, 47))
        self.assertEqual((result["net"], result["gst"]), ("9,404.70", "940.47"))
        self.assertEqual((result["variance"]["difference"], result["variance"]["preferred"]), ("+1.00", True))
        self.assertEqual(self.reader.read_pages, [1])
        self.assertEqual((result["finalDue"], result["finalDueSource"]), ("2030-11-20", "generated schedule"))
        fee = self.plan("management-fee")
        self.assertEqual(fee.payload, {"contract_id": "123", "payment_type": "management-fee", "supplier_id": "800003",
                         "payment_interval": "monthly", "due_day": 1, "total_payments": 48, "first_payment_due": "2027-01-01",
                         "amounts": {"MFEE": 30.0}, "amount_gst": 3.0})
        fee_result = self.apply(fee)
        self.assertEqual((fee_result["total"], fee_result["deferred"], fee_result["actual"]), (48, 0, 48))
        self.assertEqual((fee_result["net"], fee_result["gst"]), ("1,440.00", "144.00"))
        self.assertEqual((fee_result["variance"]["difference"], fee_result["variance"]["preferred"]), ("-1.00", True))
        self.assertEqual(self.reader.read_pages, [1, 1])
        with self.assertRaisesRegex(APIError, "changed after approval"):
            self.apply(finance)
        reloaded = self.reader.capture_payments("finance")
        existing = inspect_payment(self.reader, payment_plan(self.reader, reloaded, "finance"), reloaded, self.journal)
        self.assertEqual(existing["state"], "verified")
        self.assertEqual(len(self.reader.posts), 2)
        self.assertNotIn("Synthetic ref", journal_path(self.journal, finance).read_text(encoding="utf-8"))

    def test_outside_range_is_signed_and_visible(self):
        self.reader.rows["FIN"][0]["amount_net"] += Decimal("0.01")
        result = self.apply(self.plan())
        self.assertEqual((result["variance"]["difference"], result["variance"]["preferred"]), ("+1.01", False))

    def test_provider_payload_and_every_component_after_possible_commit(self):
        self.reader.add_provider_sources()
        plan = self.plan(INSURANCE)
        self.assertEqual(plan.payload, {"contract_id": "123", "payment_type": INSURANCE, "supplier_id": "800272",
                                        "payment_interval": "monthly", "due_day": 1, "total_payments": 48,
                                        "first_payment_due": "2026-12-05",
                                        "amounts": {"INS": 300.00, "FSL": 3.00, "INSFEE": 0.0, "ISD": 18.00}, "amount_gst": 30.30})
        with patch("payment_setup.PAYMENT_CREATION_CONFIGURATIONS", {}):
            with self.assertRaisesRegex(APIError, "controlled Catch-e proof"):
                execute_payment(self.reader, plan, plan.approval, self.journal)
        self.reader.fail = "timeout after commit"
        with self.assertRaisesRegex(APIError, "requires reconciliation"):
            self.apply(plan)
        current = self.reader.capture_payments(INSURANCE)
        fresh = payment_plan(self.reader, current, INSURANCE)
        rows = self.reader.schedules["800"]
        rows[-1]["amount_gst"] = "0.01"
        with self.assertRaisesRegex(APIError, "generated schedule differs"):
            inspect_payment(self.reader, fresh, current, self.journal)
        rows[-1]["amount_gst"] = "0"
        result = inspect_payment(self.reader, fresh, current, self.journal)
        self.assertEqual((result["state"], result["actual"], len(result["schedule"])), ("recovered", 48, 192))
        self.assertEqual((result["finalDue"], result["net"], result["gst"]), ("2030-11-01", "15,408.00", "1,454.40"))
        self.assertEqual((result["variance"]["difference"], result["variance"]["preferred"]), ("+0.37", True))
        self.assertEqual(self.reader.read_pages, list(range(1, 9)) * 2)
        self.assertEqual(len(self.reader.posts), 1)

    def test_native_zero_regular_amount_without_fin_input_is_not_a_match(self):
        plan = self.plan()
        legacy_payload = {key: value for key, value in plan.payload.items() if key != "amounts"}
        self.reader.create(legacy_payload)
        after = self.reader.capture_payments("finance")
        with self.assertRaisesRegex(APIError, "generated schedule differs"):
            inspect_payment(self.reader, payment_plan(self.reader, after, "finance"), after, self.journal)
        self.assertEqual(self.reader.posts, [])

    def test_bad_sources_block_before_a_write(self):
        self.reader.contract["finance_pmt_initial"] = 100
        with self.assertRaisesRegex(APIError, "First-payment GST"):
            self.plan()
        self.reader.contract["finance_pmt_initial"] = self.reader.regular
        self.reader.rows["FIN"].pop()
        with self.assertRaisesRegex(APIError, "same-class FIN"):
            self.plan()
        self.reader.fail = "suppliers"
        with self.assertRaises(APIError):
            self.plan("management-fee")
        self.assertEqual(self.reader.posts, [])

    def test_stale_or_unapproved_plan_and_unproved_configuration_do_not_send(self):
        plan = self.plan()
        with self.assertRaisesRegex(APIError, "approved review"):
            execute_payment(self.reader, plan, "wrong", self.journal, controlled=True)
        with patch("payment_setup.PAYMENT_CREATION_CONFIGURATIONS", {}):
            with self.assertRaisesRegex(APIError, "controlled Catch-e proof"):
                execute_payment(self.reader, plan, plan.approval, self.journal)
        self.reader.rows["FIN"][0]["amount_net"] += 10
        with self.assertRaisesRegex(APIError, "changed after approval"):
            self.apply(plan)
        self.assertEqual(self.reader.posts, [])

    def test_timeout_after_commit_recovers_without_a_second_write(self):
        plan = self.plan()
        self.reader.fail = "timeout after commit"
        with self.assertRaisesRegex(APIError, "requires reconciliation"):
            self.apply(plan)
        self.assertEqual(read_marker(journal_path(self.journal, plan))["state"], "reconciliation_required")
        current = self.reader.capture_payments("finance")
        fresh = payment_plan(self.reader, current, "finance")
        result = inspect_payment(self.reader, fresh, current, self.journal)
        self.assertEqual(result["state"], "recovered")
        with self.assertRaisesRegex(APIError, "already exists"):
            self.apply(fresh)
        self.assertEqual(len(self.reader.posts), 1)

    def test_validation_rejection_is_explained_and_archived_after_verified_readback(self):
        plan = self.plan()
        self.reader.fail = "validation rejected"
        with self.assertRaisesRegex(APIError, r"Supplier reference \(duplicateReference\)"):
            self.apply(plan)
        path = journal_path(self.journal, plan)
        self.assertEqual(read_marker(path)["validationIssues"], [["supplier_reference", "duplicateReference"]])
        self.assertNotIn("Do not store", path.read_text(encoding="utf-8"))
        with self.assertRaisesRegex(APIError, "missing"):
            self.apply(plan)
        current = self.reader.capture_payments("finance")
        self.assertIsNone(inspect_payment(self.reader, plan, current, self.journal))
        self.assertFalse(path.exists())
        self.assertEqual(len(list(self.journal.glob("*.rejected-*.json"))), 1)
        with self.assertRaisesRegex(APIError, "already used"):
            self.apply(plan)
        self.assertEqual(len(self.reader.posts), 1)

    def test_validation_rejection_remains_held_when_reviewed_sources_change(self):
        plan = self.plan()
        self.reader.fail = "validation rejected"
        with self.assertRaises(APIError):
            self.apply(plan)
        self.reader.rows["FIN"][0]["amount_net"] += 1
        current = self.reader.capture_payments("finance")
        fresh = payment_plan(self.reader, current, "finance")
        with self.assertRaisesRegex(APIError, "missing"):
            inspect_payment(self.reader, fresh, current, self.journal)
        self.assertTrue(journal_path(self.journal, plan).exists())
        self.assertEqual(len(self.reader.posts), 1)

    def test_timeout_with_no_arrangement_blocks_same_or_other_type(self):
        plan = self.plan()
        self.reader.fail = "timeout without commit"
        with self.assertRaises(APIError):
            self.apply(plan)
        with self.assertRaisesRegex(APIError, "missing"):
            self.apply(plan)
        with self.assertRaisesRegex(APIError, "other payment attempt"):
            self.apply(self.plan("management-fee"))
        self.assertEqual(len(self.reader.posts), 1)

    def test_inactive_conflicting_and_ambiguous_existing_arrangements_are_not_replaced(self):
        plan = self.plan()
        self.reader.create(plan.payload)
        item = self.reader.created[0]
        for overrides in ({"status_flag": "inactive"}, {"payment_type": "finance-principal-interest"}):
            with self.subTest(overrides=overrides):
                before = deepcopy(item)
                item.update(overrides)
                with self.assertRaisesRegex(APIError, "conflicting"):
                    self.apply(self.plan())
                item.clear()
                item.update(before)
        self.reader.create(plan.payload)
        with self.assertRaisesRegex(APIError, "ambiguous"):
            self.apply(self.plan())
        self.assertEqual(self.reader.posts, [])

    def test_bad_receipt_or_schedule_never_reports_verification(self):
        for error in ("short page", "bad GST", "hold", "wrong receipt"):
            with self.subTest(error=error), TemporaryDirectory() as directory:
                self.reader = PaymentSample()
                self.journal = Path(directory)
                plan = self.plan()
                self.reader.fail = error
                with self.assertRaises(APIError):
                    self.apply(plan)
                self.assertEqual(read_marker(journal_path(self.journal, plan))["state"], "reconciliation_required")
                self.assertEqual(len(self.reader.posts), 1)

    def test_scoped_transport_and_shared_lock(self):
        plan = self.plan()
        invalid = replace(plan, payload={**plan.payload, "driver_bank_account_id": "42"})
        with self.assertRaisesRegex(APIError, "outside"):
            self.reader.send_payment_once(invalid)
        self.assertFalse(self.reader.allows_request("POST", PATH, []))
        self.assertFalse(self.reader.allows_request("GET", PATH + "/123?extra=1"))
        with payment_lock(self.journal, plan):
            with self.assertRaisesRegex(APIError, "Another Post Ripper"):
                with payment_lock(self.journal, plan):
                    self.fail("Lock must be shared across payment types and callers.")

    def test_desktop_creates_and_verifies_each_supported_payment_term(self):
        cases = (
            ("finance", 1, "2027-01-20", "11-20", 1, Decimal("200.10"), Decimal("20.01"), "+1.00"),
            ("management-fee", 0, "2027-01-01", "12-01", 1, Decimal("30"), Decimal("3"), "-1.00"),
            (INSURANCE, 0, "2026-12-05", "11-01", 4, Decimal("321"), Decimal("30.30"), "+0.37"),
        )
        for term, final_year in ((12, 2027), (24, 2028), (48, 2030), (60, 2031)):
            with (self.subTest(term=term), TemporaryDirectory() as directory,
                  patch("contract_workspace.known_status_account", lambda profile: profile == PROFILE),
                  patch("payment_setup.PAYMENT_CREATION_CONFIGURATIONS", PAYMENT_CONFIG_SAMPLE)):
                workspace = ContractWorkspace(SettingsStore(directory), profile=PROFILE, client_factory=PaymentSample,
                                              core_enabled=True, payments_enabled=True)
                self.addCleanup(workspace.close)
                self.assertTrue(workspace.sign_in(asdict(PROFILE), "fixture-password")["ok"])
                fixture = workspace.reader
                fixture.set_term(term)
                fixture.add_provider_sources()
                self.assertTrue(workspace.load_contract("123")["ok"])
                version = workspace.snapshot()["contract"]["sourceVersion"]
                self.assertTrue(workspace.confirm_lease("123", version)["ok"])
                for index, (kind, deferred, first, final_month, components, net, gst, variance) in enumerate(cases):
                    with self.subTest(kind=kind):
                        reviewed = workspace.review_payment("123", version, kind)
                        self.assertTrue(reviewed["ok"], reviewed.get("error"))
                        review = workspace.snapshot()["paymentReview"]
                        self.assertTrue(review["ready"])
                        self.assertEqual(len(fixture.posts), index)
                        proposal = review["proposal"]
                        count = term - deferred
                        final = f"{final_year}-{final_month}"
                        self.assertEqual((proposal["total"], proposal["deferred"], proposal["actual"],
                                          proposal["firstDue"], proposal["finalDue"]), (term, deferred, count, first, final))
                        applied = workspace.apply_payment(review["id"])
                        self.assertTrue(applied["ok"], applied.get("error"))
                        result = workspace.snapshot()["paymentReview"]["result"]
                        self.assertEqual((result["state"], result["firstDue"], result["finalDue"]), ("verified", first, final))
                        self.assertEqual(len(result["schedule"]), count * components)
                        self.assertEqual((result["net"], result["gst"], result["variance"]["difference"]),
                                         (f"{net * count:,.2f}", f"{gst * count:,.2f}", variance))
                        self.assertFalse(workspace.apply_payment(review["id"])["ok"])
                        self.assertEqual(len(fixture.posts), index + 1)

    def test_payment_creation_rejects_unsupported_term_before_submission(self):
        self.reader.set_term(36)
        plan = self.plan()
        with patch("payment_setup.PAYMENT_CREATION_CONFIGURATIONS", PAYMENT_CONFIG_SAMPLE):
            with self.assertRaisesRegex(APIError, "Supported terms are 12, 24, 48 and 60 months"):
                execute_payment(self.reader, plan, plan.approval, self.journal)
        self.assertEqual(self.reader.posts, [])

    def test_desktop_requires_manual_reload_review_then_consumes_the_exact_approval(self):
        patcher = patch("contract_workspace.known_status_account", lambda profile: profile == PROFILE)
        patcher.start()
        self.addCleanup(patcher.stop)
        workspace = ContractWorkspace(SettingsStore(self.journal), profile=PROFILE, client_factory=PaymentSample,
                                      core_enabled=True, payments_enabled=True)
        self.addCleanup(workspace.close)
        workspace.sign_in(asdict(PROFILE), "fixture-password")
        self.assertTrue(workspace.load_contract("123")["ok"])
        self.assertEqual(workspace.snapshot()["contract"]["insuranceFollowUp"], "provider-arranged")
        bridge = DesktopBridge(workspace)
        version = workspace.snapshot()["contract"]["sourceVersion"]
        request = {"id": 1, "op": "review_payment", "kind": "finance",
                   "contractId": "123", "sourceVersion": version}
        self.assertFalse(bridge.respond(request)["ok"])
        self.assertIsNone(bridge.decode(APP_PAGE, json.dumps({**request, "leaseCleared": True})))
        self.assertFalse(workspace.confirm_lease("123", version + 1)["ok"])
        self.assertTrue(workspace.confirm_lease("123", version)["ok"])
        self.assertFalse(bridge.respond({**request, "kind": "management-fee"})["ok"])
        self.assertFalse(bridge.respond(bridge.decode(APP_PAGE, json.dumps({**request, "kind": INSURANCE})))["ok"])
        self.assertIsNone(bridge.decode(APP_PAGE, json.dumps({"id": 2, "op": "apply_payment", "body": {}})))
        with patch("payment_setup.PAYMENT_CREATION_CONFIGURATIONS", {}):
            self.assertTrue(bridge.respond(bridge.decode(APP_PAGE, json.dumps(request)))["ok"])
            self.assertFalse(workspace.snapshot()["paymentReview"]["ready"])
        with patch("payment_setup.PAYMENT_CREATION_CONFIGURATIONS", PAYMENT_CONFIG_SAMPLE):
            reviewed = bridge.respond(bridge.decode(APP_PAGE, json.dumps(request)))["state"]["paymentReview"]
            self.assertTrue(reviewed["ready"])
            self.assertNotIn("body", reviewed["proposal"])
            self.assertIsNone(bridge.decode(APP_PAGE, json.dumps({"id": 2, "op": "apply_payment", "reviewId": reviewed["id"],
                                                                "body": [{"payment_type": "sundry-payment"}]})))
            stale = {"id": 2, "op": "apply_payment", "reviewId": reviewed["id"]}
            workspace.invalidate_review(version)
            self.assertFalse(bridge.respond(stale)["ok"])
            reviewed = bridge.respond(request)["state"]["paymentReview"]
            apply = bridge.decode(APP_PAGE, json.dumps({**stale, "reviewId": reviewed["id"]}))
            self.assertTrue(bridge.respond(apply)["ok"])
            self.assertFalse(bridge.respond(apply)["ok"])
            self.assertTrue(bridge.respond({**request, "kind": "management-fee"})["ok"])
            self.assertEqual(len(workspace.reader.posts), 1)
            self.assertTrue(workspace.load_contract("123")["ok"])
            after = bridge.respond({**request, "sourceVersion": workspace.snapshot()["contract"]["sourceVersion"]})
            self.assertEqual(after["state"]["paymentReview"]["result"]["state"], "verified")
            self.assertFalse(after["state"]["paymentReview"]["ready"])


if __name__ == "__main__":
    unittest.main()
