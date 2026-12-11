from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import json
from types import SimpleNamespace
from unittest.mock import patch

from app import APP_PAGE, DesktopBridge
from app_settings import SettingsStore
from catch_e_client import APIError
from contract_workspace import ContractWorkspace
from ecm_review import allocation
from payroll_advice import lease_advice


class AdviceReader:
    ECM_CLASSES = ("ECM", "ECMC")

    def __init__(self):
        self.contract = {"contract_id": "123", "contract_start": "2026-12-06", "contract_end": "2030-12-05",
                         "fbt_treatment_type": "standard", "fbt_benefit_type": "statutory",
                         "ecm_flag": "yes", "fbt_value": 119000}
        self.dates = [date(2026, 12, 11) + timedelta(weeks=2 * index) for index in range(104)]
        self.rows = [{"billing_period": index, "billing_period_item_no": 1, "billing_type_flag": "periodic",
                      "billing_date": day.isoformat(), "status_flag": "pending"}
                     for index, day in enumerate(self.dates, 1)]
        self.amounts = {}
        for amount, first, last in (("7563.84", 1, 8), ("23800.00", 9, 35)):
            self.amounts.update({period: (net, gst) for period, _, net, gst
                                 in allocation(Decimal(amount), range(first, last + 1), "yes")})
        self.shortfall = 0
        self.shortfalls = {}
        self.changed_invoice = None
        self.previous = 0

    def billing(self, contract_id):
        return {"previous_period": self.previous, "billing_structure": {"initial_billings": 0,
                    "periodic_start_date": self.dates[0].isoformat(), "periodic_billings": 104,
                    "billing_interval": "fortnightly"}, "rental_billing_summary": {
                    "next": {"billing_date": self.dates[0].isoformat(), "net": 1590.93, "total": 1750.02},
                    "final": {"billing_date": self.dates[-1].isoformat()}}}

    def budgets(self, contract_id, code, *, period=None):
        if code == "FIN":
            return self.rows
        if code is None:
            return [{**self.rows[period - 1], "amount_net": 1590.93, "amount_gst": 159.09}]
        factor = 1 if code == "ECM" else -1
        return [{**row, "amount_net": net * factor, "amount_gst": gst * factor}
                for row in self.rows for net, gst in [self.amounts.get(row["billing_period"], (0, 0))]]

    def entity(self, kind, identifier):
        return self.contract

    def all_budgets(self, contract_id):
        invoices = [{**self.budgets("123", None, period=period)[0], "posting_class_code": "FIN"}
                    for period in range(1, len(self.rows) + 1)]
        if self.changed_invoice:
            invoices[1].update(amount_net=1590.98, amount_gst=159.10)
        return invoices + [{**row, "posting_class_code": code} for code in self.ECM_CLASSES
                           for row in self.budgets("123", code)]

    def contract_fbt(self, contract_id, year):
        return {"budget_fringe_benefit": self.shortfalls.get(year, self.shortfall), "actual_fringe_benefit": 0, "budget_statutory_rate": 0.2,
                "start_of_year_date": "2026-12-06" if year == 2027 else "2027-04-01",
                "fbt_year_days": 365 if year == 2027 else 366}


class PayrollAdviceTest(unittest.TestCase):
    def setUp(self):
        self.reader = AdviceReader()
        self.book = {"contractId": "123", "cycle": "fortnightly", "lcc": 108.956923076923, "fbtBudget": 0}

    def advice(self):
        return lease_advice(self.reader, self.reader.contract, self.reader.contract.copy(), self.book,
                            as_of=date(2026, 12, 7))

    def test_initial_and_first_april_billing_with_lcc_and_rounding(self):
        current, next_year = self.advice()
        current_rate = current["rates"][0]
        self.assertEqual((current["label"], current["daysHeld"], current["count"]), ("26/27 FBT Year", 116, 8))
        self.assertEqual([current_rate[key] for key in ("preTax", "postTax", "lcc", "total", "invoice")],
                         ["840.36", "945.48", "108.96", "1785.84", "1750.02"])
        self.assertEqual((next_year["rates"][0]["from"], next_year["count"], next_year["annualEcm"]),
                         ("2027-04-02", 27, "23800.00"))
        self.assertEqual([rate["postTax"] for rate in next_year["rates"]], ["881.48", "881.49"])

    def test_ev_has_zero_ecm(self):
        self.reader.contract.update(fbt_treatment_type="ev-exempt-reportable", ecm_flag="no")
        self.reader.amounts.clear()
        current, next_year = self.advice()
        self.assertTrue(current["evExempt"])
        self.assertEqual([row["rates"][0]["postTax"] for row in (current, next_year)], ["0.00", "0.00"])

    def test_saved_invoice_variation_and_ecm_are_reflected_without_recalculation(self):
        self.reader.changed_invoice = True
        self.reader.amounts[8] = (Decimal("900"), Decimal("90"))
        self.reader.shortfalls = {2031: 99, 2028: -1}
        current, _ = self.advice()
        self.assertEqual([rate["invoice"] for rate in current["rates"][:3]], ["1750.02", "1750.08", "1750.02"])
        self.assertEqual(current["rates"][-1]["postTax"], "990.00")
        self.reader.shortfalls[2029] = 0.01
        with self.assertRaisesRegex(APIError, "year ending 2029"):
            self.advice()

    def test_export_uses_reviewed_advice_without_another_catch_e_request(self):
        with TemporaryDirectory() as directory:
            workspace = ContractWorkspace(SettingsStore(directory), payments_enabled=True)
            workspace.reader = object()
            workspace._record = {"id": "123", "sourceVersion": 1}
            reviewed = self.advice()
            workspace._payroll_review = {"id": "review", "sourceVersion": 1, "advices": reviewed}
            source, output = Path(directory) / "source.xlsx", Path(directory) / "advice.pdf"
            workspace._payroll_input = (source, "first-review-digest")
            with patch("contract_workspace.export_pdf", return_value=output.name) as export:
                reply = workspace.save_payroll_pdf("review", 2028, lambda _: output)
            self.assertTrue(reply["ok"])
            export.assert_called_once_with(source, "first-review-digest", reviewed[1], output)

    def test_refuses_mismatched_workbook_existing_billings_and_fbt_shortfall(self):
        self.book["contractId"] = "124"
        with self.assertRaisesRegex(APIError, "Contract ID"):
            self.advice()
        self.book["contractId"] = "123"
        self.reader.previous = 1
        with self.assertRaisesRegex(APIError, "initial deductions"):
            self.advice()
        self.reader.previous = 0
        self.reader.shortfall = 0.01
        with self.assertRaisesRegex(APIError, "FBT tab"):
            self.advice()

    def test_public_bridge_allows_local_advice_and_rejects_writes(self):
        workspace = SimpleNamespace(core_enabled=False, payments_enabled=False)
        bridge = DesktopBridge(workspace, lambda: None, lambda _: None)
        target = {"id": 1, "contractId": "123", "sourceVersion": 1}
        review = {"id": 1, "reviewId": "a" * 32}
        for request in ({**target, "op": "review_payroll"}, {**target, "op": "review_ecm"},
                        {**review, "op": "save_payroll_pdf", "year": 2027}):
            self.assertEqual(bridge.decode(APP_PAGE, json.dumps(request)), request)
        for op in ("apply_setup", "apply_payment", "apply_ecm_update"):
            self.assertIsNone(bridge.decode(APP_PAGE, json.dumps({**review, "op": op})))

    def test_public_workspace_prepares_advice_with_writes_disabled(self):
        with TemporaryDirectory() as directory:
            workspace = ContractWorkspace(SettingsStore(directory))
            workspace.reader = self.reader
            workspace._record = {"id": "123", "sourceVersion": 1}
            with (patch.object(workspace, "_linked_quote", return_value=self.reader.contract.copy()),
                  patch("contract_workspace.workbook_digest", return_value="digest"),
                  patch("contract_workspace.excel_workbook", return_value=self.book),
                  patch("contract_workspace.lease_advice", return_value=self.advice())):
                self.assertTrue(workspace.review_payroll("123", 1, lambda: Path("advice.xlsx"))["ok"])
            self.assertEqual(len(workspace.snapshot()["payrollReview"]["advices"]), 2)
