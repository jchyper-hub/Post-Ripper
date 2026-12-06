import json
import unittest
from dataclasses import asdict
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest.mock import patch

from app import APP_PAGE, DesktopBridge
from app_settings import SettingsStore
from catch_e_client import APIError, CatchEClient
from contract_setup import payment_variance
from contract_workspace import ContractWorkspace
from test_stage1 import FakeClient, PROFILE, client, structure


DRAFT = {"settlementDate": "2028-02-29", "billingDate": "2028-03-01",
         "financeReference": "  ACTUAL-SYNTHETIC  "}


def line(class_id, net, gst, period=1, due="2028-03-20"):
    return {"posting_class_id": class_id, "amount_net": net, "amount_gst": gst, "status_flag": "pending",
            "payment_date": due, "payment_period_no": period, "payment_period_item_no": 1}


class ReviewClient(FakeClient):
    missing_end = False
    billed = False
    wrong_quote_link = False
    different_initial_amount = False
    mismatched_terms = False
    conflict = None
    deny_budgets = False

    def entity(self, kind, record_id):
        if kind == "contract":
            base = super().entity(kind, record_id)
            return {**base, "quote_id": "987", "term": 2, "posting_map_id": "19",
                    "finance_end": "0000-00-00" if self.missing_end else "2028-07-20", "contract_end": "2028-04-29",
                    "financier_id": "320", "finance_pmt_initial": "95" if self.different_initial_amount else "100",
                    "finance_pmt_regular": "100", "periods_deferred": 1, "report_finance_payments_flag": "yes",
                    "start_odometer": 2, "billing_deferred": 3}
        if kind == "quote":
            return {"quote_id": record_id, "driver_id": "999" if self.wrong_quote_link else "456", "client_id": "789", "pay_cycle_id": "1",
                    "supplier_id_financier": "320", "term": 3 if self.mismatched_terms else 2, "periods_deferred": 0 if self.mismatched_terms else 1,
                    "finance_pmt_net": "100", "finance_pmt_gst": "10", "budgets": {"FIN": {"posting_class_id": "31"},
                    "MFEE": {"posting_class_id": "32", "amount_net": "30", "amount_gst": "3", "total_amount_net": 30,
                             "notes": "never returned from quote", "supplier_id": "999"}}}
        if kind == "supplier":
            return {"supplier_id": record_id, "status": "Active", "bank_account_number": "never returned from supplier"}
        return super().entity(kind, record_id)

    def posting_map(self, _map_id):
        return {"gst_on_finance_payment_method": "standard", "supplier_id_financier": "888"}

    def billing(self, contract_id):
        result = super().billing(contract_id)
        if self.billed:
            result["billing_started_flag"] = "yes"
        return result

    def arrangements(self, contract_id):
        common = {"payment_stop_date_flag": "no", "payment_on_hold_date_flag": "no", "total_payments": 2}
        finance = {**structure(contract=contract_id), **common, "supplier_id": "320", "due_day": 20,
                   "first_payment_due": "2028-03-20", "final_payment_due": "2028-03-20"}
        fee = {**structure(sid="201", contract=contract_id), **common, "supplier_id": "321", "due_day": 1,
               "payment_type": "management-fee", "first_payment_due": "2028-03-01", "final_payment_due": "2028-04-01", "periods_deferred": 0}
        if self.conflict == "inactive":
            finance["status_flag"] = "inactive"
        if self.conflict == "hold":
            finance["payment_on_hold_date_flag"] = "yes"
        if self.conflict == "wrong supplier":
            finance["supplier_id"] = "999"
        if self.conflict == "duplicate":
            return [finance, {**finance, "contract_payment_structure_id": "202"}, fee]
        if self.conflict == "split":
            return [finance, {**finance, "contract_payment_structure_id": "202", "payment_type": "finance-principal-interest"}, fee]
        if self.conflict == "none":
            return []
        return [finance, fee]

    def schedule(self, structure_id):
        if structure_id == "200":
            return [line("31", "100", "10")]
        return [line("32", "30", "3", due="2028-03-01"), line("32", "30", "3", period=2, due="2028-04-01")]

    def budgets(self, _contract_id, code):
        if self.deny_budgets:
            raise APIError("Read denied", 403)
        return [line("31", "100.13", "0")] if code == "FIN" else [line("32", "59.36", "0")]


class ReviewTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = SettingsStore(directory.name)
        self.workspace = ContractWorkspace(self.store, profile=PROFILE, client_factory=ReviewClient)
        self.assertTrue(self.workspace.sign_in(asdict(PROFILE), "synthetic-password")["ok"])
        self.addCleanup(self.workspace.close)

    def load(self, contract="123"):
        self.assertTrue(self.workspace.load_contract(contract)["ok"])
        return self.workspace.snapshot()["contract"]

    def review(self, record, inputs=None):
        result = self.workspace.review_setup(record["id"], record["sourceVersion"], inputs or DRAFT)
        self.assertTrue(result["ok"], result)
        return self.workspace.snapshot()["review"]

    def test_confirmed_setup_rules_and_sources(self):
        record = self.load()
        self.assertIsNone(record["inputs"]["settlementDate"])
        self.assertNotIn("financeEnd", record["inputs"])
        self.assertNotIn("never returned", json.dumps(record))
        review = self.review(record)
        rows = {row["label"]: row for row in review["rows"]}
        expected = {"Registration renewal": "2029-02-28", "Start odometer date": "2028-02-29", "Finance start": "2028-02-29",
                    "Finance reference": "ACTUAL-SYNTHETIC", "First finance payment": "2028-03-20",
                    "Finance due day": 20, "Payment timing": "arrears", "First billing date": "2028-03-01", "Billing interval": "Fortnightly",
                    "Payment method": "eft", "Billing deferral": 0, "Finance deferral": 1, "Management Fee first due": "2028-03-01"}
        for label, value in expected.items():
            with self.subTest(label=label):
                self.assertEqual(rows[label]["proposed"], value)
        self.assertEqual(rows["Contract end"]["value"], "2028-04-29")
        self.assertEqual(rows["Finance end"]["value"], "2028-07-20")
        self.assertIsNone(rows["Finance end"]["proposed"])
        self.assertEqual(rows["Finance end"]["source"], "Populated by Catch-e")
        self.assertEqual(rows["Starting odometer"]["value"], 2)
        for gated in ("Contract end", "Registration renewal", "Initial billings", "Periodic billings", "Management Fee payment count", "Contract status"):
            self.assertEqual(rows[gated]["state"], "Awaiting API proof")
        self.assertIsNone(rows["Management Fee payment count"]["proposed"])
        self.assertEqual(rows["Management Fee payment count"]["value"], 2)
        self.assertEqual(rows["Management Fee payee"]["proposed"], "INTERNAL · 321")
        self.assertEqual(rows["Management Fee monthly amount"]["proposed"], "$30.00 net + $3.00 GST")
        self.assertEqual(rows["Billing interval"]["source"], "Linked quote pay cycle")
        self.assertIsNone(rows["Report finance payments"]["proposed"])
        self.assertEqual(rows["Report finance payments"]["state"], "Already correct")
        self.assertEqual([group["state"] for group in review["paymentGroups"]], ["Already present", "Already present"])
        self.assertEqual([group["variance"]["difference"] for group in review["paymentGroups"]], ["+0.13", "-0.64"])
        self.assertTrue(all(group["variance"]["preferred"] for group in review["paymentGroups"]))

    def test_december_review_succeeds_before_catch_e_populates_finance_end(self):
        self.workspace.reader.missing_end = True
        record = self.load()
        for day in ("2026-12-01", "2026-12-31"):
            review = self.review(record, {**DRAFT, "settlementDate": day})
            rows = {row["label"]: row for row in review["rows"]}
            self.assertIsNone(rows["Finance end"]["value"])
            self.assertIsNone(rows["Finance end"]["proposed"])
            self.assertEqual(rows["Finance end"]["state"], "Awaiting API proof")
            self.assertTrue(any("Finance End is unavailable" in blocker for blocker in review["blockers"]))
            self.assertEqual(rows["First finance payment"]["proposed"], "2027-01-20")
            self.assertEqual(rows["Management Fee first due"]["proposed"], "2027-01-01")
        self.workspace.reader.missing_end = False
        refreshed = self.review(self.load())
        self.assertFalse(any("Finance End is unavailable" in blocker for blocker in refreshed["blockers"]))

    def test_missing_and_invalid_inputs_remove_previous_review(self):
        self.workspace.reader.missing_end = True
        record = self.load()
        for field, value in (("settlementDate", "2026-02-29"), ("settlementDate", "9999-12-01"), ("billingDate", ""),
                             ("financeReference", "   "), ("financeReference", "A" * 19), ("financeReference", "A\nB")):
            self.review(record)
            with self.subTest(field=field, value=value):
                reply = self.workspace.review_setup(record["id"], record["sourceVersion"], {**DRAFT, field: value})
                self.assertFalse(reply["ok"])
                self.assertEqual(reply["field"], field)
                self.assertIsNone(self.workspace.snapshot()["review"])

    def test_billed_and_unknown_billing_block_initial_setup(self):
        for option in ("billed", "unknown_billing"):
            setattr(self.workspace.reader, option, True)
            review = self.review(self.load())
            self.assertFalse(review["billingEligible"])
            self.assertEqual(next(row for row in review["rows"] if row["label"] == "Contract start")["state"], "Initial setup blocked")
            self.assertIn("started" if option == "billed" else "verify", review["blockers"][0])
            setattr(self.workspace.reader, option, False)

    def test_sources_must_reconcile_and_initial_gst_stays_unknown(self):
        self.workspace.reader.different_initial_amount = True
        self.workspace.reader.mismatched_terms = True
        review = self.review(self.load())
        rows = {row["label"]: row for row in review["rows"]}
        self.assertIsNone(rows["First finance amount"]["proposed"])
        self.assertEqual(rows["First finance amount"]["state"], "GST unavailable")
        self.assertIn("$10.00 GST", rows["Regular finance amount"]["proposed"])
        self.assertIn("linked quote 3", rows["Finance term"]["source"])
        self.assertEqual(rows["Finance deferral"]["state"], "Reconciliation needed")
        self.workspace.reader.wrong_quote_link = True
        view = self.load()
        self.assertTrue(any("identifiers do not match" in issue for issue in view["issues"]))
        review = self.review(view)
        self.assertIsNone(review["paymentGroups"][0]["variance"])
        self.assertIsNone(next(row for row in review["rows"] if row["label"] == "Management Fee monthly amount")["proposed"])

    def test_arrangement_conflicts_absence_and_denied_budgets(self):
        for conflict in ("duplicate", "inactive", "split", "hold", "wrong supplier", "none"):
            with self.subTest(conflict=conflict):
                self.workspace.reader.conflict = conflict
                group = self.review(self.load())["paymentGroups"][0]
                self.assertEqual(group["state"], "No arrangement" if conflict == "none" else "Reconciliation needed")
                if conflict not in ("hold", "wrong supplier"):
                    self.assertIsNone(group["variance"])
        self.workspace.reader.conflict = None
        self.workspace.reader.deny_budgets = True
        review = self.review(self.load())
        self.assertEqual(review["paymentGroups"][0]["state"], "Already present")
        self.assertIsNone(review["paymentGroups"][0]["variance"])
        self.assertTrue(review["paymentGroups"][0]["attention"])

    def test_source_binding_edit_reload_failure_sign_out_and_expiration(self):
        original = self.load()
        first = self.review(original)
        self.workspace.invalidate_review(original["sourceVersion"])
        self.assertIsNone(self.workspace.snapshot()["review"])
        self.assertNotEqual(self.review(original)["id"], first["id"])
        refreshed = self.load()
        self.assertNotEqual(refreshed["sourceVersion"], original["sourceVersion"])
        self.assertIsNone(self.workspace.snapshot()["review"])
        self.assertFalse(self.workspace.review_setup("123", original["sourceVersion"], DRAFT)["ok"])
        self.assertFalse(self.workspace.review_setup("124", refreshed["sourceVersion"], DRAFT)["ok"])
        self.review(refreshed)
        self.workspace.reader.fail_contract = True
        self.assertFalse(self.workspace.load_contract("124")["ok"])
        self.assertIsNone(self.workspace.snapshot()["review"])
        self.workspace.reader.fail_contract = False
        self.review(self.load("124"))
        self.workspace.reader.close()
        self.assertEqual(self.workspace.snapshot()["state"], "lost")
        self.assertIsNone(self.workspace.snapshot()["review"])
        self.assertTrue(self.workspace.sign_in(asdict(PROFILE), "synthetic-password")["ok"])
        self.review(self.load())
        self.workspace.sign_out()
        self.assertIsNone(self.workspace.snapshot()["review"])

    def test_parallel_review_and_mid_review_invalidation(self):
        record = self.load()
        started, release, replies = Event(), Event(), []
        from contract_setup import build_review

        def delayed(*args, **kwargs):
            started.set()
            release.wait(5)
            return build_review(*args, **kwargs)

        with patch("contract_workspace.build_review", side_effect=delayed):
            thread = Thread(target=lambda: replies.append(self.workspace.review_setup("123", record["sourceVersion"], DRAFT)))
            thread.start()
            try:
                self.assertTrue(started.wait(5))
                with self.assertRaisesRegex(APIError, "Wait"):
                    self.workspace.review_setup("123", record["sourceVersion"], DRAFT)
                self.workspace.invalidate_review(record["sourceVersion"])
            finally:
                release.set()
                thread.join(5)
        self.assertFalse(replies[0]["ok"])
        self.assertIsNone(self.workspace.snapshot()["review"])

    def test_bridge_only_accepts_scoped_review_inputs(self):
        record = self.load()
        bridge = DesktopBridge(self.workspace)
        valid = {"id": 1, "op": "review_setup", "contractId": "123", "sourceVersion": record["sourceVersion"], "inputs": DRAFT}
        for request in ({**valid, "payload": {}}, {**valid, "sourceVersion": True}, {**valid, "inputs": {**DRAFT, "contract_end": "2028-03-01"}},
                        {**valid, "inputs": {**DRAFT, "financeEnd": "2028-07-20"}},
                        {**valid, "inputs": {**DRAFT, "financeReference": ["A"]}}, {**valid, "op": "apply"}):
            self.assertIsNone(bridge.decode(APP_PAGE, json.dumps(request)))
        reply = bridge.respond(bridge.decode(APP_PAGE, json.dumps(valid)))
        self.assertTrue(reply["ok"])
        self.assertIn("review", reply["state"])
        self.assertNotIn("ACTUAL-SYNTHETIC", self.store.path.read_text())


def collection(key, rows, *, page=1, pages=1, total=None):
    return {"_embedded": {key: rows}, "page": page, "page_count": pages, "total_items": len(rows) if total is None else total}


class ReviewReadTests(unittest.TestCase):
    def test_various_reads_with_no_additional_mutation_routes(self):
        for path in ("/qt/quotes", "/qt/quotes/12?embed=customer", "/fm/suppliers?page_size=25&page=1",
                     "/fm/suppliers?supplier_code=X&status=active&page_size=25&page=1",
                     "/fm/suppliers?supplier_code=INTERNAL&status=active&page_size=25&page=2",
                     "/fm/contract/budgets?contract_id=123&posting_class_code=INS&page_size=25&page=1",
                     "/fm/contract/payment-schedules?contract_payment_structure_id=200&page_size=25&page=21",
                     "/fm/contract/payment-schedules?contract_payment_structure_id=200&page_size=25&page=1&status=all"):
            self.assertFalse(CatchEClient.allows_request("GET", path), path)
        reader, transport = client()
        for path in ("/fm/contract/billing/edit", "/fm/contract/payment-structures", "/fm/contract/payment-schedules", "/fm/contract/budgets/update"):
            with self.assertRaises(APIError):
                reader._request("POST", path, {})
        self.assertEqual(transport.requests, [])

    def test_supplier_requires_a_unique_exact_active_match(self):
        key = "fm_suppliers"
        supplier = {"supplier_id": "321", "supplier_code": "INTERNAL", "status": "Active"}
        for rows in ([], [supplier, {**supplier, "supplier_id": "322"}], [{**supplier, "status": "Inactive"}], [{**supplier, "supplier_code": "INTERNALX"}]):
            reader, _ = client(collection(key, rows))
            with self.subTest(rows=rows), self.assertRaises(APIError):
                reader.internal_supplier()
        reader, transport = client(collection(key, [supplier]))
        self.assertEqual(reader.internal_supplier(), "321")
        self.assertIn("supplier_code=INTERNAL&status=active", transport.requests[0].full_url)

    def test_bounded_pages_need_owner_matching_ids_and_stable_counts(self):
        key = "contract_payment_schedules"
        first = {**line("31", 30, 3), "contract_payment_structure_id": "200"}
        second = {**first, "payment_period_no": 2}
        good_start = collection(key, [first], pages=2, total=2)
        for end in (collection(key, [second], pages=2, total=2), collection(key, [second], page=2, pages=2, total=3),
                    collection(key, [], page=2, pages=2, total=2), collection(key, [first], page=2, pages=2, total=2),
                    collection(key, [{**second, "contract_payment_structure_id": "201"}], page=2, pages=2, total=2)):
            reader, _ = client(good_start, end)
            with self.subTest(end=end), self.assertRaises(APIError):
                reader.schedule("200")
        reader, _ = client(good_start, collection(key, [second], page=2, pages=2, total=2))
        self.assertEqual(len(reader.schedule("200")), 2)
        reader, _ = client(collection("contract_budgets", [{"id": "b1", "contract_id": "124", "posting_class_code": "FIN"}]))
        with self.assertRaises(APIError):
            reader.budgets("123", "FIN")
        reader, _ = client(collection("contract_budgets", [], page=0, pages=0))
        self.assertEqual(reader.budgets("123", "FIN"), [])

    def test_transport_decodes_money_as_exact_decimal(self):
        from decimal import Decimal
        reader, _ = client(b'{"quote_id":"987","finance_pmt_net":100.000000000000004}')
        self.assertEqual(reader.entity("quote", "987")["finance_pmt_net"], Decimal("100.000000000000004"))

    def test_variance_inclusive_boundaries_and_missing_data(self):
        schedule = [line("31", "100", "999")]
        for net, expected, in_range in (("99", "-1.00", True), ("101", "+1.00", True), ("98.999", "-1.001", False),
                                        ("101.001", "+1.001", False), ("100", "+0.00", True)):
            with self.subTest(net=net):
                result = payment_variance([line("31", net, "0")], schedule, "31", 1)
                self.assertEqual((result["difference"], result["preferred"]), (expected, in_range))
        self.assertIsNone(payment_variance([line("31", "99", "0")], schedule, "31", 2))
        self.assertIsNone(payment_variance([line("32", "99", "0")], schedule, "31", 1))
        self.assertIsNone(payment_variance([line("31", None, "0")], schedule, "31", 1))
        self.assertIsNone(payment_variance([], schedule, "31", 1))


if __name__ == "__main__":
    unittest.main()
