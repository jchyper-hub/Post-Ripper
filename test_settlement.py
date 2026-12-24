"""Offline transport fixtures. No network or credentials required."""
from email.message import Message
from datetime import date, timedelta
from hashlib import sha256
from io import BytesIO
import json
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit, parse_qs
from urllib.error import HTTPError

from app_settings import Profile, SettingsStore
from catch_e_client import CatchEClient
from fields import BASELINE_STATUSES, TARGET_STATUSES, next_month
from decimal import Decimal, ROUND_HALF_UP
from test_input import INPUTS
from workspace import Workspace


def page(key, rows):
    return dict(_embedded={key: rows}, page=int(bool(rows)), page_count=int(bool(rows)), total_items=len(rows))


class SettlementTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        account = patch("app_settings.ACCOUNT_MAPPING", sha256(b"live:test-only").hexdigest())
        account.start()
        self.addCleanup(account.stop)
        self.calls = []
        self.entries = []
        self.events = []
        self.fail = None
        self.no_internal = False
        self.link = dict(ecm_flag="no", fbt_benefit_type="statutory", fbt_treatment_type="standard",
                         quote_id="27", client_id="2", driver_id="3", term=48, periods_deferred=1)
        self.contract = dict(self.link, **BASELINE_STATUSES, contract_id="123456", posting_map_id="8",
                             contract_start=None, contract_end=None, fuel_type="Petrol", financier_id="9",
                             finance_pmt_initial=120, finance_pmt_regular=120, report_finance_payments_flag="no")
        self.quote = dict(self.link, pay_cycle_id="4", supplier_id_financier="9", finance_pmt_net=120,
                          finance_pmt_gst=12, budgets={"MFEE":dict(amount_net=10, amount_gst=1)},
                          policy_owner_type="driver")
        self.rates = {}
        self.gst_rates = {}
        self.initial_count = 135
        self.end = "2032-02-28"
        self.billing = dict(billing_started_flag="no", previous_period=0,
                            billing_structure={"periodic_start_date":None})
        self.new_session()

    def new_session(self):
        api = CatchEClient(Profile("live", "test-only", "example"), transport=self.transport, clock=lambda: 0)
        api.verified, api.token, api.expires_at = True, "synthetic", 3600
        self.ws = Workspace(SettingsStore(self.tmp.name))
        self.ws.client = api

    ids = dict(FIN="100006", MFEE="100014", INS="100009", FSL="100068", ISD="100082", INSFEE="100069")

    def schedule(self, entry):
        first = date.fromisoformat(entry["first_payment_due"])
        rows = []
        for i in range(entry["total_payments"] - entry["periods_deferred"]):
            due = first if not i else next_month(first, entry["due_day"], i)
            for code, net in entry["amounts"].items():
                rows.append(dict(contract_payment_structure_id=entry["contract_payment_structure_id"],
                                 payment_period_no=i+1, payment_period_item_no=1, posting_class_id=self.ids[code],
                                 status_flag="pending", payment_date=due.isoformat(), amount_gst=0,
                                 amount_net=entry.get("first_payment", net) if not i else net))
        return rows

    def lease_rows(self):
        structure = self.billing["billing_structure"]
        first = date.fromisoformat(structure["periodic_start_date"])
        count = structure["periodic_billings"]
        cycle = structure["billing_interval"]
        rows = []
        for entry in self.entries:
            if entry["status_flag"] != "active":
                continue
            code = next(iter(entry["amounts"]))
            total = sum(r["amount_net"] for r in self.schedule(entry))
            net = self.rates.get(code, round(total / count, 2))
            gst = float((Decimal(str(net)) / 10).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
            gst = self.gst_rates.get(code, gst)
            if self.gst_rates and self.fail == "wrong-gst" and code == "FIN":
                gst = 0.99
            for i in range(count):
                day = (next_month(first, 1, i) if cycle == "monthly" else
                       first + timedelta(days=i * (7 if cycle == "weekly" else 14)))
                rows.append(dict(id=len(rows)+1, contract_id="123456", posting_class_code=code,
                                 posting_class_id=self.ids[code], billing_type_flag="periodic",
                                 billing_period=i+1, billing_date=day.isoformat(), billing_period_item_no=1,
                                 status_flag="pending", payment_method="eft", amount_net=net, amount_gst=gst))
        return rows

    def transport(self, api, request, timeout):
        url = urlsplit(request.full_url)
        path, query = url.path, parse_qs(url.query)
        method = request.method
        body = json.loads(request.data) if request.data else None
        self.calls.append((method, path, body))
        self.assertEqual(request.get_header("Authorization"), "Bearer synthetic")
        if body:
            self.assertEqual(request.get_header("Content-type"), "application/json")
        if path == "/fm/contracts/123456":
            if body:
                self.contract.update(body)
            data = self.contract
        elif path == "/qt/quotes/27":
            data = self.quote
        elif path == "/gb/pay-cycles/4":
            data = dict(pay_cycle_id="4", pay_cycle_code="fortnightly")
        elif path == "/fm/contract/billing/status":
            data = self.billing
        elif path == "/fm/contract/billing/edit":
            interval = body["billing_interval"]
            default = {"weekly": 270, "fortnightly": self.initial_count, "monthly": 62}[interval]
            count = body.get("periodic_billings", default)
            self.contract.update(contract_start=body["contract_start"], contract_end=self.end,
                                 billing_deferred=0, billing_periods=count)
            first = date.fromisoformat(body["start_periodic"])
            final = (date(2032, 2, 1) if interval == "monthly" else
                     first + timedelta(days=(count - 1) * (7 if interval == "weekly" else 14)))
            self.billing["rental_billing_summary"] = {"final": {"billing_date": final.isoformat()}}
            self.billing["billing_structure"].update(periodic_billings=count, total_billings=count,
                                                     initial_billings=0, payment_method="eft")
            self.billing["billing_structure"].update(periodic_start_date=body["start_periodic"],
                                                     billing_interval=body["billing_interval"])
            if self.fail == "billing":
                raise TimeoutError()
            data = {"result":"OK"}
        elif path == "/fm/suppliers/33":
            data = dict(supplier_id="33", status="Active", supplier_code="VERO", supplier_type="insurer")
        elif path == "/fm/contract/payment-schedules":
            key = query["contract_payment_structure_id"][0]
            entry = next(r for r in self.entries if r["contract_payment_structure_id"] == key)
            rows = self.schedule(entry)
            if self.fail == "incomplete":
                rows.pop()
            data = page("contract_payment_schedules", rows)
        elif path == "/fm/contract/budgets/update":
            for code, pair in body["budgets"].items():
                self.rates[code] = pair["amount_net"]
                if "amount_gst" in pair:
                    self.gst_rates[code] = pair["amount_gst"]
            if self.fail == "vary-timeout":
                raise TimeoutError()
            if self.fail == "collateral":
                self.rates["MFEE"] = 7.55
            data = dict(affected_records=len(body["budgets"]) * self.contract["billing_periods"])
        elif path == "/fm/contract/budgets" and self.entries and all("amounts" in e or e["status_flag"] != "active" for e in self.entries):
            rows = self.lease_rows()
            if "posting_class_code" in query:
                rows = [r for r in rows if r["posting_class_code"] == query["posting_class_code"][0]]
            number = int(query["page"][0])
            size = int(query["page_size"][0])
            data = page("contract_budgets", rows[(number-1)*size:number*size])
            data.update(page=number, page_count=(len(rows)+size-1)//size, total_items=len(rows))
        elif path == "/fm/contract/budgets":
            codes = query.get("posting_class_code", ["FIN", "MFEE"])
            first = date.fromisoformat(self.billing["billing_structure"]["periodic_start_date"])
            data = page("contract_budgets", [
                dict(id=j*self.contract["billing_periods"]+i+1, contract_id="123456", posting_class_code=code, billing_type_flag="periodic",
                     billing_period=i+1, billing_date=(first + timedelta(days=i*14)).isoformat())
                for j, code in enumerate(codes) for i in range(self.contract["billing_periods"])])
            if self.fail in codes:
                data["_embedded"]["contract_budgets"][-1]["billing_date"] = None
        elif path == "/fm/suppliers":
            self.assertEqual(query["supplier_code"], ["INTERNAL"])
            data = page("fm_suppliers", [] if self.no_internal else [dict(supplier_id="10", status="Active", supplier_code="INTERNAL")])
        elif path == "/qt/roadside-assistance-plans":
            data = page("qt_roadside_assistance_plans", [dict(roadside_assistance_plan_id="7", supplier_id="84")])
        elif path == "/qt/fuel-types":
            data = page("qt_fuel_types", [dict(fuel_type_id="25", fuel_type_code="PULP")])
        elif path == "/fm/contract/events":
            self.assertEqual(method, "POST")
            if self.fail == "registration":
                raise HTTPError("", 422, "", {}, BytesIO())
            self.events.extend(body)
            if self.fail == "event_timeout":
                raise TimeoutError()
            data = dict(_embedded={"contract_events": body})
        elif path == "/fm/contract/payment-structures" and method == "GET":
            data = page("contract_payment_structures", [r for r in self.entries if r["status_flag"] == query["status_flag"][0]])
        elif path == "/fm/contract/payment-structures":
            self.assertEqual(len(body), 1)
            item = body[0]
            if self.fail == item["payment_type"]:
                raise HTTPError("", 422, "", {}, None)
            row = dict(item, contract_payment_structure_id=str(len(self.entries)+1), status_flag="active",
                       periods_deferred=item.get("periods_deferred", 0))
            self.entries.append(row)
            if self.fail == "timeout":
                raise TimeoutError()
            data = dict(created=[dict(row, periods=item["total_payments"]-row["periods_deferred"])])
        else:
            raise AssertionError(path)
        response = BytesIO(json.dumps(data).encode())
        response.headers = Message()
        response.headers["Content-Type"] = "application/json"
        response.status = 201 if method == "POST" else 200
        return response

    def start(self):
        return self.ws.handle(dict(op="start", inputs=INPUTS))

    def resume(self):
        return self.ws.handle(dict(op="continue"))

    def writes(self):
        return [body for method, path, body in self.calls if method != "GET"]

    def test_two_clicks(self):
        reply = self.start()
        self.assertEqual(reply["state"]["phase"], "lease", reply)
        self.assertEqual(len(self.calls), 9)
        order, billing = self.writes()
        self.assertEqual(order, TARGET_STATUSES)
        self.assertEqual(billing, dict(contract_id="123456", term=48, posting_map_id="8",
                         contract_start="2028-02-29", start_periodic="2027-01-01",
                         billing_interval="fortnightly", billing_deferred=0, payment_method="eft"))
        reply = self.resume()
        self.assertEqual(reply["state"]["phase"], "done", reply)
        self.assertEqual(len(self.calls), 23)
        vehicle, event, finance, fin, fee = self.writes()[2:]
        self.assertEqual(event, [dict(contract_id="123456", posting_class_id="100040", event_value="TBA",
                                     override_warnings_flag="yes")])
        self.assertEqual(vehicle, dict(start_odometer_date="2028-02-29", reg_renewal="2029-02-28",
                                      ctp_managed_flag="yes", ctp_expiry_date="2029-02-28", fuel_card_flag="yes"))
        self.assertEqual(finance, dict(finance_ref="001", finance_start="2028-02-29", finance_advance_arrears="arrears",
                                       finance_pmt_first_date="2028-03-20", finance_due_day=20, report_finance_payments_flag="yes"))
        self.assertEqual(fin, [dict(contract_id="123456", payment_type="finance", supplier_id="9",
                                    payment_interval="monthly", due_day=20, total_payments=48,
                                    first_payment_due="2028-03-20", periods_deferred=1, first_payment=120,
                                    amounts={"FIN": 120}, first_gst=12, regular_gst=12)])
        self.assertEqual(fee, [dict(contract_id="123456", payment_type="management-fee", supplier_id="10",
                                    payment_interval="monthly", due_day=1, total_payments=48,
                                    first_payment_due="2028-03-01", amounts={"MFEE": 10}, amount_gst=1)])
        self.assertFalse(self.resume()["ok"])
        self.new_session()
        self.assertFalse(self.start()["ok"])
        self.assertEqual(len(self.writes()), 7)

    def test_registration_supplied(self):
        reply = self.ws.handle(dict(op="start", inputs=dict(INPUTS, registration=" 00Ab12 ")))
        self.assertEqual(reply["state"]["inputs"]["registration"], "00Ab12")
        self.assertFalse(self.events)
        self.assertTrue(self.resume()["ok"])
        self.assertEqual(self.events, [dict(contract_id="123456", posting_class_id="100040", event_value="00Ab12",
                                           override_warnings_flag="yes")])
        self.assertNotIn("00Ab12", self.ws.job.path.read_text())
        for invalid in (self.events * 2, [dict(self.events[0], posting_class_id="999")]):
            self.assertFalse(CatchEClient.allows_request("POST", "/fm/contract/events", invalid))

    def test_event_timeout_no_duplicate(self):
        self.start()
        self.fail = "event_timeout"
        self.assertEqual(self.resume()["stage"], "Registration change")
        self.new_session()
        self.fail = None
        self.assertTrue(self.start()["ok"])
        self.assertEqual(self.resume()["stage"], "Registration change")
        self.assertEqual(len(self.events), 1)

    def test_roadside_independent(self):
        self.contract["fuel_type"] = "Electric"
        self.quote["roadside_assistance"] = dict(included_flag="yes", roadside_assistance_plan_id="7")
        self.start()
        self.contract["contract_end"] = "2032-03-04"
        self.assertTrue(self.resume()["ok"])
        vehicle = self.writes()[2]
        self.assertEqual(vehicle["supplier_id_roadside"], "84")
        self.assertEqual(vehicle["roadside_end_date"], "2032-03-04")
        self.assertNotIn("fuel_card_flag", vehicle)
        self.assertNotIn("fuel_card_ordered", vehicle)

    def test_diesel_no_roadside(self):
        self.contract["fuel_type"] = "Diesel"
        self.quote["roadside_assistance"] = dict(included_flag="no")
        self.start()
        self.assertTrue(self.resume()["ok"])
        self.assertNotIn("supplier_id_roadside", self.writes()[2])
        self.assertEqual(self.writes()[2]["fuel_card_flag"], "yes")

    def test_lookup_fuel(self):
        self.contract["fuel_type"] = ""
        self.quote["fuel"] = dict(fuel_type_id="25")
        self.start()
        self.assertTrue(self.resume()["ok"])
        self.assertEqual(self.writes()[2]["fuel_card_flag"], "yes")

    def test_unresolved_roadside(self):
        self.quote["roadside_assistance"] = dict(included_flag="yes")
        self.start()
        self.assertFalse(self.resume()["ok"])
        self.assertEqual(len(self.writes()), 2)

    def test_existing_billing(self):
        self.billing["billing_started_flag"] = "yes"
        self.assertFalse(self.start()["ok"])
        self.assertFalse(self.writes())

    def test_wrong_target(self):
        self.contract["contract_id"] = "456"
        self.assertFalse(self.start()["ok"])
        self.assertFalse(self.writes())

    def test_lost_billing_receipt(self):
        self.fail = "billing"
        self.assertFalse(self.start()["ok"])
        self.new_session()
        self.assertTrue(self.start()["ok"])
        self.assertEqual(len(self.writes()), 2)

    def test_payment_rejection_resume(self):
        self.start()
        self.fail = "management-fee"
        self.assertFalse(self.resume()["ok"])
        self.fail = None
        self.new_session()
        self.assertTrue(self.start()["ok"])
        self.assertTrue(self.resume()["ok"])
        self.assertEqual(len(self.entries), 2)
        self.assertEqual(len(self.writes()), 8)
        self.assertEqual(len(self.events), 1)

    def test_timeout_no_duplicate(self):
        self.start()
        self.fail = "timeout"
        self.assertFalse(self.resume()["ok"])
        self.new_session()
        self.assertTrue(self.start()["ok"])
        self.assertFalse(self.resume()["ok"])
        self.assertEqual(len(self.writes()), 6)

    def test_inactive_duplicate(self):
        self.entries.append(dict(contract_payment_structure_id="7", contract_id="123456", payment_type="finance",
                                 status_flag="inactive"))
        self.start()
        self.assertFalse(self.resume()["ok"])
        self.assertEqual(len(self.writes()), 5)

    def include_vero(self):
        self.quote.update(policy_owner_type="insurer_internal",
                          insurance=dict(included_flag="yes", supplier_id="33", insurance_type_id="100005",
                                         billing_type="monthly", fund_1st_year_flag="no", cost=100, fire_service_levy=3,
                                         broker_fee_monthly=0, stamp_duty=1, annual_insurance=1248))
        self.quote["budgets"]["INS"] = dict(posting_class_id="100009", amount_net=104)
        self.contract.update(supplier_id_insurer="33", policy_owner_type="insurer_internal",
                             insurance_type="Comprehensive", insurance_self_billing="no", insurance_term=48,
                             insurance_start=None, insurance_base=100, insurance_fire_service_levy=3,
                             insurance_broker_fee_monthly=0, insurance_stamp_duty=1)

    def test_vero(self):
        self.include_vero()
        self.start()
        reply = self.resume()
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(len(self.calls), 26)
        self.assertEqual(self.writes()[-1], [dict(contract_id="123456", payment_type="comprehensive-insurance",
                         supplier_id="33", payment_interval="monthly", due_day=1, total_payments=48,
                         first_payment_due="2028-03-01", amount_gst=10.30,
                         amounts={"INS": 100, "FSL": 3, "ISD": 1, "INSFEE": 0})])

    def test_copy_amounts_without_reconciling_quote_and_contract(self):
        self.include_vero()
        self.contract.update(finance_pmt_initial=71.35, finance_pmt_regular=110)
        self.quote.update(term=36, finance_pmt_gst=8.73)
        self.quote["budgets"]["MFEE"].update(amount_net=13.91, amount_gst=1.19)
        self.quote["budgets"]["INS"]["amount_gst"] = 12.54
        self.quote["insurance"].update(insurance_type_id="100004", cost=100.02, fire_service_levy=3.03,
                                       stamp_duty=15.40, broker_fee_monthly=2)
        self.start()
        reply = self.resume()
        self.assertTrue(reply["ok"], reply)
        fin, fee, cover = [row for row, in self.writes()[-3:]]
        self.assertEqual(fin["first_payment"], 71.35)
        self.assertEqual(fin["amounts"], {"FIN": 110})
        self.assertEqual((fin["first_gst"], fin["regular_gst"]), (8.73, 8.73))
        self.assertEqual((fee["amounts"], fee["amount_gst"]), ({"MFEE": 13.91}, 1.19))
        self.assertEqual(cover["first_payment_due"], "2028-02-29")
        self.assertEqual(cover["amounts"], {"INS": 100.02, "FSL": 3.03, "ISD": 15.40, "INSFEE": 2})
        self.assertEqual(cover["amount_gst"], 10.31)
        for row in (fin, fee, cover):
            self.assertEqual(row["total_payments"], 48)

    def test_both_options(self):
        self.quote["roadside_assistance"] = dict(included_flag="yes", roadside_assistance_plan_id="7")
        self.start()
        self.assertTrue(self.resume()["ok"])
        self.assertEqual(len(self.calls), 24)
        vehicle = self.writes()[2]
        self.assertEqual(vehicle["fuel_card_flag"], "yes")
        self.assertEqual(vehicle["supplier_id_roadside"], "84")
        self.assertNotIn("fuel_card_ordered", vehicle)
        self.assertNotIn("fuel_card_pin", vehicle)

    def test_wrong_live_client(self):
        self.ws.client.profile = Profile("live", "other", "example")
        self.assertFalse(self.start()["ok"])
        self.assertFalse(self.calls)

    def test_wrong_lease_target(self):
        self.start()
        self.contract["quote_id"] = "28"
        self.assertFalse(self.resume()["ok"])
        self.assertEqual(len(self.writes()), 2)

    def test_unsupported_vehicle_and_payment_fields(self):
        self.assertFalse(CatchEClient.allows_request("PATCH", "/fm/contracts/123456", {"fuel_card_ordered":"yes"}))
        self.assertFalse(CatchEClient.allows_request("POST", "/fm/contract/payment-structures",
                                                     [{"payment_type":"finance","amounts":{"FIN":1}}]))


