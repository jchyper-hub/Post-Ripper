import json
import unittest
from time import monotonic
from types import SimpleNamespace
from unittest.mock import patch
from app_settings import SettingsStore
from payroll_advice import prepare, read_lease
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from app import APP_PAGE, DesktopBridge
from catch_e_client import APIError
from payroll_advice import check_workbook, deductions, excel_matches
from variance import amount


class PayrollTests(unittest.TestCase):
    def setUp(self):
        self.contract = dict(contract_start="2027-03-01", contract_end="2027-06-01",
                             driver_id=4, client_id=3, fbt_treatment_type="standard",
                             fbt_benefit_type="statutory", ecm_flag="yes")
        self.billing = dict(previous_period=0, billing_started_flag="no",
                            billing_structure=dict(initial_billings=0, billing_interval="monthly",
                                                   periodic_start_date="2027-03-10", periodic_billings=3),
                            rental_billing_summary=dict(final=dict(billing_date="2027-05-10"),
                                                        next=dict(billing_date="2027-03-10",net=700,total=770)))
        self.rows = []
        for i, net in enumerate([300, 350, 350], 1):
            for code, n, gst in [("FIN",700,70), ("ECM",net,net/10), ("ECMC",-net,-net/10)]:
                self.rows.append(dict(billing_period=i, posting_class_code=code, status_flag="pending",
                                      billing_type_flag="periodic", billing_date=f"2027-0{i+2}-10",
                                      amount_net=n, amount_gst=gst))

    def calculate(self, cycle="monthly", lcc="0.00"):
        return deductions(self.contract, self.contract.copy(), self.billing, self.rows, cycle, Decimal(lcc))

    def test_operating_uses_verified_lease_amounts(self):
        self.contract.update(fbt_benefit_type="operating", fbt_business_use=85)
        for row in self.rows:
            net, gst = {"ECM": (105, 10.50), "ECMC": (-105, -10.50), "FIN": (700,70)}[row["posting_class_code"]]
            row.update(amount_net=net, amount_gst=gst)
        rate, = self.calculate()["rates"]
        self.assertEqual((rate["count"], rate["preTax"], rate["postTax"]), (3, "595.00", "115.50"))
        self.contract["fbt_business_use"] = 100
        with self.assertRaises(APIError):
            self.calculate()
        for row in self.rows:
            if row["posting_class_code"] != "FIN":
                row.update(amount_net=0, amount_gst=0)
        self.assertEqual(self.calculate()["rates"][0]["postTax"], "0.00")

    def test_ecm(self):
        first, second = self.calculate(lcc="2.50")["rates"]
        self.assertEqual([first], [{"from":"2027-03-10", "through":"2027-03-10", "count":1,
                         "rental":"700.00","invoice":"770.00","ecmGst":"30.00","remitGst":"40.00",
                         "preTax":"402.50","postTax":"330.00","total":"732.50"}])
        self.assertEqual(second["count"], 2)
        self.assertEqual(second["postTax"], "385.00")

    def test_ev(self):
        self.contract.update(fbt_treatment_type="ev-exempt-reportable", ecm_flag="no")
        with self.assertRaises(APIError):
            self.calculate()
        self.rows = self.rows[::3]
        rate, = self.calculate()["rates"]
        self.assertEqual(rate["count"], 3)
        self.assertEqual((rate["preTax"],rate["postTax"],rate["remitGst"]),("700.00","0.00","70.00"))

    def test_rate_change_no_ecm_gst(self):
        for row in self.rows[-2:]:
            row["amount_gst"] = 0
        rates = self.calculate()["rates"][1:]
        self.assertEqual([r["postTax"] for r in rates], ["385.00","350.00"])

    def test_mismatch(self):
        with self.assertRaises(APIError):
            self.calculate("weekly")
        self.rows.append(self.rows[0])
        with self.assertRaises(APIError):
            self.calculate()
        self.rows = self.rows[:-2]
        with self.assertRaises(APIError):
            self.calculate()

    def test_invoice_and_processed(self):
        self.billing["rental_billing_summary"]["next"]["total"] = 771
        with self.assertRaises(APIError):
            self.calculate()
        self.billing["rental_billing_summary"]["next"]["total"] = 770
        self.rows[0]["status_flag"] = "posted"
        with self.assertRaises(APIError):
            self.calculate()

    def test_local_picker_only(self):
        bridge = DesktopBridge(None)
        request = dict(id=1,op="payroll")
        self.assertEqual(bridge.decode(APP_PAGE,json.dumps(request)),request)
        self.assertIsNone(bridge.decode(APP_PAGE,json.dumps(dict(request,path="a.xlsx"))))

    def test_reject_active_content(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "input.xlsx"
            with ZipFile(path,"w") as book:
                book.writestr("xl/vbaProject.bin",b"x")
            with self.assertRaises(APIError):
                check_workbook(path)
    def test_one_cent_and_return_to_original_rate(self):
        self.rows[3]["amount_net"] = "700.01"
        for row in self.rows[4:]:
            if row["posting_class_code"] != "FIN":
                sign = 1 if row["posting_class_code"] == "ECM" else -1
                row.update(amount_net=300*sign,amount_gst=30*sign)
        self.assertEqual([r["preTax"] for r in self.calculate()["rates"]], ["400.00","400.01","400.00"])

    def test_full_term(self):
        self.contract["contract_end"] = "2030-06-01"
        self.billing["billing_structure"]["periodic_billings"] = 39
        self.billing["rental_billing_summary"]["final"]["billing_date"] = "2030-05-10"
        for i in range(4,40):
            y,m = divmod(i+1,12)
            self.rows.extend(dict(r,billing_period=i,billing_date=f"{2027+y}-{m+1:02}-10") for r in self.rows[-3:])
        self.assertEqual(self.calculate()["rates"][-1]["count"],38)
        self.rows.pop()
        with self.assertRaises(APIError):
            self.calculate()

    def test_cached_settlement(self):
        self.contract["contract_id"] = 123456
        saved = dict(contract=self.contract, billing=self.billing, budgets=self.rows, at=monotonic())
        job = SimpleNamespace(target="123456",phase="done",quote=self.contract.copy(),payroll_data=saved)
        api = unittest.mock.Mock()
        self.assertEqual(read_lease(api,"123456","monthly",Decimal("0"),job),self.calculate())
        self.assertFalse(api.mock_calls)
        saved["at"] -= 301
        api.entity.side_effect = APIError("fresh read")
        with self.assertRaisesRegex(APIError,"fresh read"):
            read_lease(api,"123456","monthly",Decimal("0"),job)

    def test_folder_settings(self):
        with TemporaryDirectory() as tmp:
            store = SettingsStore(tmp)
            store.save(payroll_folder=tmp)
            store.save(theme="dark")
            self.assertEqual(SettingsStore(tmp).payroll_folder,tmp)
            store.save(payroll_folder="")
            self.assertEqual(SettingsStore(tmp).payroll_folder,"")

    def test_failed_pair_never_published(self):
        def fail(source, folder, *args):
            (folder/"incomplete.xlsx").write_bytes(b"test")
            raise APIError("PDF failed")
        with TemporaryDirectory() as tmp, patch("payroll_advice.known_status_account",return_value=True), patch("payroll_advice.export",fail):
            path=Path(tmp)/"input.xlsx"
            with ZipFile(path,"w") as book:
                book.writestr("xl/workbook.xml",b"x")
            with self.assertRaisesRegex(APIError,"PDF failed"):
                prepare(unittest.mock.Mock(),lambda:path,lambda _:None)
            self.assertEqual(list(Path(tmp).iterdir()),[path])

    def test_excel_serialization_noise_only(self):
        for value in ("38.450000000000003", "38.449999999999996", 38.45, 38.45000000000001):
            self.assertTrue(excel_matches(value, "38.45"))
        for value in ("38.45000001", "38.44999999", "38.451", "38.46", None, "", "NaN", "Infinity"):
            self.assertFalse(excel_matches(value, "38.45"))
        with self.assertRaises(APIError):
            amount("38.450000000000003")

    def test_luxury_charge_rounds_workbook_formula_only(self):
        from payroll_advice import luxury_charge
        cell = unittest.mock.Mock(Value2=280.42 / 26, HasFormula=True, Formula="=data!C26")
        cell.Calculate.side_effect = lambda: setattr(cell, "Value2", 10.79)
        self.assertEqual(luxury_charge(cell), Decimal("10.79"))
        self.assertEqual(cell.Formula, "=ROUND(data!C26,2)")
        cell.HasFormula = False
        for value in (None, -0.001, 10.785, "invalid", float("nan")):
            cell.Value2 = value
            with self.assertRaises(APIError):
                luxury_charge(cell)
        cell.Value2 = 0
        self.assertEqual(luxury_charge(cell), Decimal("0.00"))
