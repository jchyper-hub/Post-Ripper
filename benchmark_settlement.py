"""Offline settlement benchmark. The fake opener never contacts Catch-e."""
from collections import Counter
from datetime import date, timedelta
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from hashlib import sha256
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

import test_settlement
from catch_e_rate_limit import CatchERateLimiter, open_catch_e
from diagnostics import VERSION
from fields import next_month
from test_input import INPUTS

CASES = [
    (60, "fortnightly", "23/12/2026", 131, "Petrol", "100001", True),
    (60, "fortnightly", "30/12/2026", 130, "Diesel", None, False),
    (60, "fortnightly", "11/01/2027", 129, "Petrol", "100001", True),
    (60, "weekly", "23/12/2026", 261, "Electric", "100005", False),
    (60, "weekly", "04/01/2027", 259, "Petrol", "100001", True),
    (48, "fortnightly", "23/12/2026", 105, "Petrol", "100004", True),
    (36, "fortnightly", "24/12/2026", 78, "Electric", None, False),
    (60, "monthly", "15/01/2027", 60, "Hybrid", "100001", True),
]


def scenario(index, cap=None, *, live_variant=False, lost_response=False):
    term, cycle, first, expected, fuel, product, roadside = CASES[index-1]
    if live_variant and index == 4:
        product, roadside = "100001", True
    if live_variant and index == 6:
        term, expected = 60, 131
    base = term // 12 * {"weekly":52, "fortnightly":26, "monthly":12}[cycle]
    case = test_settlement.SettlementTests()
    case.setUp()
    if product:
        case.include_vero()
        case.quote["insurance"]["insurance_type_id"] = product
        case.contract["insurance_term"] = term
    c6 = index == 6 and not live_variant
    finance = {3:999.35, 4:854.98, 5:989.87, 6:962.78 if c6 else 1162.25, 7:1353.30}.get(index, 1023.87)
    premium, levy, duty = (276.28, 2.76, 15.35) if index == 6 else (196.42, 1.96, 10.91)
    if product:
        case.quote["insurance"].update(cost=premium, fire_service_levy=levy, stamp_duty=duty)
    case.contract.update(term=term, fuel_type=fuel, finance_pmt_initial=finance,
                         finance_pmt_regular=finance, billing_common_day=1)
    case.quote.update(term=term, roadside_assistance=dict(included_flag="yes" if roadside else "no",
                                                        roadside_assistance_plan_id="7"))
    fee = 33 if c6 else 30
    case.quote["budgets"]["MFEE"]["amount_net"] = fee
    case.quote["fuel"] = {"fuel_type_id":"25"}
    case.end = f"{2026 + term//12}-12-20"
    case.rates.update(FIN=round(finance*(term-1)/base, 2), MFEE=round(fee*term/base, 2),
                      INS=round((premium+levy+duty)*term/base, 2))
    if index == 4 and live_variant:
        case.rates["INS"] = 60.76
    codes = "FIN MAINT T REG INS IFEE F MFEE ECM RSA ECMC EW SDR EPPBTM WARRPBTM FPPBTM TWPBTM".split()
    case.rates.update(MAINT=48.46, T=9.23, REG=35.27, IFEE=1.38 if product else 0,
                      F=93.46 if fuel != "Electric" else 0, RSA=2.76 if roadside else 0)
    if not product:
        case.rates["INS"] = 0
    if c6:
        # Reproduce the balanced total with one cent of rounding on Registration.
        case.rates.update(FIN=435.10, MAINT=39.90, T=11.54, REG=33.06, INS=135.87, F=125.66, MFEE=15.23)
        case.gst_rates["REG"] = 3.30
    initial = []
    def gst_for(code):
        rounding = ROUND_DOWN if code in varied else ROUND_HALF_UP
        standard = (Decimal(str(case.rates.get(code, 0))) / 10).quantize(Decimal(".01"), rounding=rounding)
        return case.gst_rates.get(code, float(standard))
    varied = set()
    now = [0.0]
    waits = []
    wire = []
    def sleep(seconds):
        waits.append(seconds)
        now[0] += seconds
    def day(i):
        start = date.fromisoformat(case.billing["billing_structure"]["periodic_start_date"])
        if cycle == "monthly":
            return next_month(start, 1, i) if i else start
        return start + timedelta(days=i*(7 if cycle=="weekly" else 14))

    def respond(request, timeout):
        wire.append((request.method, urlsplit(request.full_url).path, request.data))
        now[0] += 0.2
        path = wire[-1][1]
        response = case.transport(api, request, timeout)
        if path == "/fm/contract/budgets/update":
            change = json.loads(request.data)["budgets"]
            if c6:
                assert case.rates["REG"] == 33.06
                if not case.entries:
                    assert case.rates["FIN"] == 435.10
            if not case.entries:
                initial.append(change)
                return response
            varied.update(change)
            if lost_response:
                now[0] += timeout
                response.close()
                raise TimeoutError()
            if index == 5:
                # Slow server response that would previously have timed out.
                assert timeout > 45
                now[0] += 45
            return response
        if path == "/gb/pay-cycles/4":
            data = dict(pay_cycle_id="4", pay_cycle_code=cycle)
        elif path == "/fm/contract/billing/edit":
            n = json.loads(request.data).get("periodic_billings", base)
            case.contract["billing_periods"] = n
            case.billing["billing_structure"].update(periodic_billings=n, total_billings=n)
            case.billing["rental_billing_summary"]["final"]["billing_date"] = day(n-1).isoformat()
            return response
        elif path == "/fm/contract/budgets":
            query = parse_qs(urlsplit(request.full_url).query)
            code = query.get("posting_class_code", [None])[0]
            n = case.contract["billing_periods"]
            days = [day(i).isoformat() for i in range(n)]
            rows = []
            for j, key in enumerate(codes):
                if code and key != code:
                    continue
                gst = gst_for(key)
                rows.extend(dict(id=j*n+i+1, contract_id="123456", posting_class_code=key,
                                 posting_class_id=case.ids.get(key, str(200000+j)), billing_type_flag="periodic",
                                 billing_period=i+1, billing_date=d, billing_period_item_no=1,
                                 status_flag="pending", payment_method="eft",
                                 amount_net=case.rates.get(key, 0), amount_gst=gst) for i,d in enumerate(days))
            size = min(int(query["page_size"][0]), cap or 10000)
            page = int(query["page"][0])
            data = test_settlement.page("contract_budgets", rows[(page-1)*size:page*size])
            data.update(page=page, page_count=(len(rows)+size-1)//size, total_items=len(rows))
        else:
            return response
        response.seek(0)
        response.truncate()
        response.write(json.dumps(data).encode())
        response.seek(0)
        return response

    api = case.ws.client
    api.opener = SimpleNamespace(open=respond)
    api.transport = open_catch_e
    limiter = CatchERateLimiter(clock=lambda: now[0], wait=sleep)
    def approve(item):
        assert item.get("approval"), item
        return True
    try:
        with patch("catch_e_rate_limit.limiter_for", return_value=limiter):
            case.ws.handle(dict(op="testing", enabled=True))
            inputs = dict(INPUTS, settlement="21/12/2026", firstBilling=first)
            start = case.ws.handle(dict(op="start", inputs=inputs), prompt=approve)
            reply = start
            assert case.contract["billing_periods"] == expected
            if VERSION == "1.2.16":
                assert start["state"]["phase"] == "lease"
                reply = case.ws.handle(dict(op="continue"), prompt=approve)
            else:
                assert start["state"]["phase"] == "done", (index, start.get("error"), start["state"].get("leaseReason"))
            assert reply["state"]["phase"] == "done" and not reply["state"]["runWarning"], reply
            report = case.ws.recording.data
            assert report["request_count"] == len(wire)
            changes = [json.loads(data)["budgets"] for _, path, data in wire if path.endswith("/budgets/update")]
            if VERSION != "1.2.16":
                if c6 and VERSION != "1.2.17":
                    assert initial == [{"FIN":dict(amount_net=435.10, amount_gst=43.50),
                                        "REG":dict(amount_net=33.06, amount_gst=3.31)}], initial
                else:
                    assert len(initial) <= 1 and all(list(c) == ["FIN"] for c in initial)
                assert all(set(pair) == {"amount_net","amount_gst"} for c in changes for pair in c.values())
                if VERSION != "1.2.17":
                    for key in codes:
                        if key != "FIN":
                            net = Decimal(str(case.rates.get(key, 0)))
                            assert Decimal(str(gst_for(key))) == (net/10).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
                total = sum(Decimal(str(v)) for v in case.rates.values())
                assert sum(Decimal(str(gst_for(k))) for k in codes) == (total/10).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
            if c6:
                assert case.rates["FIN"] == 430.96 and case.rates["REG"] == 33.06
                if VERSION == "1.2.17":
                    assert not initial and (gst_for("FIN"), gst_for("REG")) == (43.10, 3.30)
                elif VERSION != "1.2.16":
                    assert (gst_for("FIN"), gst_for("REG")) == (43.09, 3.31)
            changes = changes[len(initial):]
            wanted = [] if expected == base else [["FIN"] if expected > base else ["FIN","INS","MFEE"]]
            assert [sorted(c) for c in changes] == wanted, changes
            for entry in case.entries:
                code = next(iter(entry["amounts"]))
                paid = sum(Decimal(str(r["amount_net"])) for r in case.schedule(entry))
                residual = Decimal(str(case.rates[code])) * expected - paid
                assert residual >= -2 and (code != "FIN" or residual <= 2)
            writes = [(method,path,data) for method,path,data in wire if method != "GET"]
            if index == 8:
                assert report["billing_calendars"][-1]["final"] == "2031-12-01"
            if lost_response:
                assert report["decisions"]["variance_recovery"]["outcome"] == "verified"
            return dict(version=VERSION, initial=initial, budget_rows=report["budget_rows"], scenario=index, billings=expected, attempts=len(wire),
                        variances=report["variances"], gst=report.get("gst_checks", []),
                        methods=dict(Counter(w[0] for w in wire)), write_hash=sha256(repr(writes).encode()).hexdigest(),
                        budget_pages=sum(path.endswith("/budgets") for _,path,_ in wire),
                        pacing_s=round(sum(waits),2), simulated_s=round(now[0],2), changes=wanted)
    finally:
        case.doCleanups()


if __name__ == "__main__":
    print(json.dumps([scenario(i) for i in range(1,9)], indent=2))
