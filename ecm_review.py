"""Read-only Employee Contribution Method and FBT review."""

from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from catch_e_client import APIError, IdentityError
from contract_setup import CYCLES, billing_coverage, calendar_date, integer, money, money_text, record_id
from core_setup import fields


CONTRACT_FIELDS = ("contract_start", "contract_end", "quote_id", "driver_id", "client_id", "ecm_flag",
                   "fbt_benefit_type", "fbt_treatment_type", "fbt_value", "fbt_reduced_value", "fbt_reduced_value_date",
                   "fbt_liability_end_date", "inertia_flag", "last_edit")
CENT = Decimal("0.01")
BUDGET_UPDATE_PATH = "/fm/contract/budgets/update"
ECM_SCOPES = ("period", "year", "future")


def fbt_year_ending(value):
    return value.year + (value.month >= 4)


def amount_pair(contribution, clearing):
    if not isinstance(contribution, dict) or not isinstance(clearing, dict):
        return None
    net, gst = (money(contribution.get(key)) for key in ("amount_net", "amount_gst"))
    offset_net, offset_gst = (money(clearing.get(key)) for key in ("amount_net", "amount_gst"))
    if (net is None or gst is None or net < 0 or gst < 0 or (net == 0 and gst != 0)
            or (offset_net, offset_gst) != (-net, -gst)):
        return None
    return net, gst


def describe_pair(net, gst):
    return {"net": money_text(net), "gst": money_text(gst), "clearingNet": money_text(-net),
            "clearingGst": money_text(-gst)}


def rounded_fbt(value):
    """Round derived Catch-e figures that include floating-point precision at the API boundary."""
    if type(value) not in (str, int, float, Decimal):
        return None
    try:
        amount = Decimal(str(value))
        if amount.is_finite() and abs(amount) < Decimal("1e15"):
            return amount.quantize(CENT, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        pass
    return None


def annual_fbt_check(year, fbt):
    values = {kind: rounded_fbt((fbt or {}).get(f"{kind}_fringe_benefit")) for kind in ("budget", "actual")}
    positive = [kind for kind, amount in values.items() if amount is not None and amount > 0]
    return {"ending": f"{year}-03-31", **{kind: money_text(amount) for kind, amount in values.items()},
            "shortfalls": positive, "incomplete": any(amount is None for amount in values.values())}


def saved_calendar(billing, finance, start, end):
    structure, summary = billing.get("billing_structure"), billing.get("rental_billing_summary")
    final = summary.get("final") if isinstance(summary, dict) else None
    if not isinstance(structure, dict) or not isinstance(final, dict) or structure.get("initial_billings") != 0:
        raise APIError("ECM review requires a saved recurring billing calendar with no initial billings.")
    first, count = structure.get("periodic_start_date"), integer(structure.get("periodic_billings"), 1)
    interval = structure.get("billing_interval")
    if not count or not isinstance(interval, str) or interval not in CYCLES:
        raise APIError("Catch-e did not identify the saved billing count and interval.")
    coverage = billing_coverage(first, end.isoformat(), interval, count, final.get("billing_date"))
    if interval == "fortnightly" and (not coverage or coverage["state"] != "verified"):
        raise APIError("Resolve the saved billing coverage before calculating ECM.")
    # Check completeness and dates against the saved count, including any billing count correction.
    by_period = {}
    for row in finance:
        period = integer(row.get("billing_period"), 1)
        day = calendar_date(row.get("billing_date"))
        if (period is None or period in by_period or not day or not start <= day < end
                or row.get("billing_type_flag") != "periodic"):
            raise APIError("The Finance billing budget does not verify one date per saved billing period.")
        by_period[period] = (day, row.get("status_flag"))
    if sorted(by_period) != list(range(1, count + 1)):
        raise APIError("The saved billing calendar is incomplete in the Finance budget.")
    calendar = dict(sorted(by_period.items()))
    dates = [day for day, _ in calendar.values()]
    if (dates[0] != calendar_date(first) or dates[-1] != calendar_date(final.get("billing_date"))
            or dates != sorted(set(dates)) or (interval == "fortnightly"
            and any((day - dates[0]).days != offset * 14 for offset, day in enumerate(dates)))):
        raise APIError("Finance budget dates do not match the saved billing calendar.")
    return calendar


def saved_pairs(calendar, contributions, clearings):
    if not contributions and not clearings:
        return "No saved ECM rows", None
    by_class = []
    for rows in (contributions, clearings):
        mapped = {}
        for row in rows:
            period = integer(row.get("billing_period"), 1)
            if (period not in calendar or period in mapped or row.get("billing_type_flag") != "periodic"
                    or not 1 <= (integer(row.get("billing_period_item_no"), 1) or 0) <= 255
                    or calendar_date(row.get("billing_date")) != calendar[period][0]):
                return "Inconsistent ECM and clearing periods", None
            mapped[period] = row
        by_class.append(mapped)
    contribution, clearing = by_class
    pairs = {}
    for period in calendar:
        first, second = contribution.get(period), clearing.get(period)
        amounts = amount_pair(first, second)
        if (amounts is None or first["billing_period_item_no"] != second["billing_period_item_no"]
                or first.get("status_flag") != second.get("status_flag")):
            return "Missing or unbalanced ECM and clearing amounts", None
        pairs[period] = {"amounts": amounts, "item": first["billing_period_item_no"], "status": first.get("status_flag")}
    return ("Paired contributions saved" if any(p["amounts"][0] > 0 for p in pairs.values()) else "All saved pairs are zero"), pairs


def pay_dates(calendar, pairs, payroll):
    if not payroll or not pairs:
        return None
    dates = {}
    for row in payroll:
        period = integer(row.get("billing_period"), 1)
        if period not in calendar:
            continue
        if row.get("billing_period_item_no") != pairs[period]["item"]:
            continue
        day = calendar_date(row.get("pay_run_date"))
        if period in dates or not day:
            return None
        dates[period] = day
    return dates if dates.keys() == calendar.keys() else None


def amount_for_year(contract, fbt, start, end, year, result):
    year_start, year_end = date(year - 1, 4, 1), date(year, 3, 31)
    covered_start, covered_end = max(start, year_start), min(end, year_end)
    days_held, year_days = (covered_end - covered_start).days + 1, (year_end - year_start).days + 1
    value, rate = money(contract.get("fbt_value")), money(fbt.get("budget_statutory_rate"))
    reduction = contract.get("fbt_reduced_value_date")
    reduced_on = calendar_date(reduction)
    if reduced_on and reduced_on <= covered_start:
        value = money(contract.get("fbt_reduced_value"))
    result.update(fromDate=covered_start.isoformat(), through=covered_end.isoformat(), coveredDays=days_held,
                  yearDays=year_days, fbtValue=money_text(value),
                  ratePercent=money_text(rate * 100) if rate is not None else None)
    liability = contract.get("fbt_liability_end_date")
    if (value is None or value <= 0 or rate is None or not 0 < rate <= 1
            or fbt.get("start_of_year_date") != covered_start.isoformat() or fbt.get("fbt_year_days") != year_days
            or (reduction not in (None, "", "0000-00-00") and (not reduced_on or covered_start < reduced_on <= covered_end))
            or (liability not in (None, "", "0000-00-00") and (not calendar_date(liability) or calendar_date(liability) < end))
            or contract.get("inertia_flag") == "yes"):
        return None
    return (value * rate * days_held / year_days).quantize(CENT, rounding=ROUND_HALF_UP)


def allocation(total, periods, gst_flag):
    cents, extra = divmod(int(total * 100), len(periods))
    for index, period in enumerate(periods):
        gross = Decimal(cents + (index >= len(periods) - extra)) * CENT
        if gst_flag == "yes":
            net = (gross / Decimal("1.10")).quantize(CENT, rounding=ROUND_HALF_UP)
        else:
            net = gross
        yield period, gross, net, gross - net


def build_ecm_review(contract, quote, billing, finance, contributions, clearings, fbt_by_year, *,
                     payroll=None, gst_flag=None, as_of=None):
    start, end = (calendar_date(contract.get(key)) for key in ("contract_start", "contract_end"))
    as_of = as_of or date.today()
    flags = (quote.get("ecm_flag"), contract.get("ecm_flag"))
    benefit, treatment = contract.get("fbt_benefit_type"), contract.get("fbt_treatment_type")
    quote_matches = (quote.get("fbt_benefit_type"), quote.get("fbt_treatment_type")) == (benefit, treatment)
    ev_exempt = treatment == "ev-exempt-reportable"
    years = {year: {**annual_fbt_check(year, fbt), "periods": [], "notes": []}
             for year, fbt in fbt_by_year.items()}
    issues, updates = [], []
    result = {"pairStatus": None, "issues": issues, "years": list(years.values()), "dateSource": None,
              "gstFlag": gst_flag, "updates": updates, "payrollVerified": False, "billingPeriods": [], "evExempt": ev_exempt}
    if ev_exempt:
        if quote.get("fbt_treatment_type") != treatment:
            issues.append("The linked quote and contract have different FBT treatments. Confirm the classification in Catch-e.")
        for year in result["years"]:
            year["shortfalls"] = []
        return {**result, "status": "FBT-exempt EV · no ECM required"}
    if quote_matches and benefit in ("statutory", "operating", "exempt") and treatment == "standard" and flags == ("no", "no"):
        return {**result, "status": "ECM not indicated"}
    if not quote_matches or flags != ("yes", "yes") or treatment != "standard" or benefit != "statutory":
        issues.append("This quote and contract do not establish the statutory ECM configuration for an estimate.")
        return {**result, "status": "ECM treatment needs review"}

    result["status"] = "Statutory ECM review"
    try:
        calendar = saved_calendar(billing, finance, start, end)
    except APIError as error:
        issues.append(str(error))
        return result
    previous = integer(billing.get("previous_period"))
    if previous is None or previous > len(calendar):
        issues.append("Catch-e did not identify the previous billing period.")
        return result
    pair_status, pairs = saved_pairs(calendar, contributions, clearings)
    result["pairStatus"] = pair_status
    verified_dates = pay_dates(calendar, pairs, payroll)
    result["payrollVerified"] = verified_dates is not None
    result["dateSource"] = "Catch-e pay run dates" if verified_dates is not None else "Saved Lease billing dates"
    if verified_dates is None:
        issues.append("Catch-e payroll dates could not be matched. Confirm the saved billing dates against payroll before updating Lease.")
    if gst_flag not in ("yes", "no"):
        issues.append("Confirm the employer's GST on ECM setting before splitting the gross amounts into net and GST.")
    if pairs is None:
        issues.append("Reconcile the two existing Lease budget classes before preparing updates.")

    days = verified_dates or {period: day for period, (day, _) in calendar.items()}
    planned = set()
    for year, detail in years.items():
        total = amount_for_year(contract, fbt_by_year[year] or {}, start, end, year, detail)
        detail["target"] = money_text(total)
        periods = sorted((period for period, day in days.items() if fbt_year_ending(day) == year), key=lambda p: (days[p], p))
        eligible = [period for period in periods if period > previous and days[period] >= as_of
                    and calendar[period][1] == "pending" and (pairs is None or pairs[period]["status"] == "pending")]
        detail["remainingPays"] = len(eligible)
        if date(year, 3, 31) < as_of:
            detail["notes"].append("Closed FBT year.")
        elif total is None:
            detail["notes"].append("Confirm the vehicle's FBT value, days held and statutory rate for this year.")
        elif len(eligible) != len(periods):
            detail["notes"].append("Confirm employee contributions already made in this FBT year before allocating the balance.")
        elif not eligible:
            detail["notes"].append("No remaining pays fall in this FBT year.")
        else:
            detail["remaining"] = money_text(total)
            for period, gross, net, gst in allocation(total, eligible, gst_flag):
                saved = pairs[period]["amounts"] if pairs is not None else None
                proposal = describe_pair(net, gst) if gst_flag in ("yes", "no") else None
                if saved is not None and proposal is not None:
                    planned.add(period)
                detail["periods"].append({"period": period, "date": days[period].isoformat(), "gross": money_text(gross),
                                          "saved": describe_pair(*saved) if saved is not None else None, "proposed": proposal})
                if saved is not None and proposal is not None and saved != (net, gst):
                    updates.append({"year": year, "period": period, "item": pairs[period]["item"],
                                    "billingDate": calendar[period][0].isoformat(), "payDate": days[period].isoformat(),
                                    "before": [format(amount, "f") for amount in saved],
                                    "after": [format(net, ".2f"), format(gst, ".2f")]})
    result["billingPeriods"] = [{"period": period, "date": day.isoformat(), "year": fbt_year_ending(days[period]),
                                 "pending": period > previous and day >= as_of and status == "pending",
                                 "future": day > as_of and period > previous and status == "pending",
                                 "assessed": period in planned} for period, (day, status) in calendar.items()]
    return result


def scoped_ecm_updates(review, period, scope):
    selected = next((row for row in review["billingPeriods"] if row["period"] == period), None)
    if scope not in ECM_SCOPES or not selected or not selected["assessed"]:
        raise APIError("Choose a saved, pending billing period with a verified ECM calculation.")
    end_period = period if scope == "period" else None
    targets = [row for row in review["billingPeriods"] if row["period"] >= period
               and (end_period is None or row["period"] == end_period)
               and (scope != "year" or row["year"] == selected["year"])]
    if any(not row["assessed"] for row in targets):
        raise APIError("The selected range contains a period without a verified ECM calculation. Review its billing or payroll data.")
    selected_periods = {row["period"] for row in targets}
    return targets, [update for update in review["updates"] if update["period"] in selected_periods]


def capture_ecm_review(reader, contract, quote, *, as_of=None, lease_snapshot=None):
    contract_id = record_id(contract.get("contract_id"))
    start, end = (calendar_date(contract.get(key)) for key in ("contract_start", "contract_end"))
    if not contract_id or not start or not end or end < start or not 1000 <= fbt_year_ending(start) <= fbt_year_ending(end) <= 9999:
        raise APIError("Verify the saved contract dates before reviewing ECM and FBT.")
    first, last = fbt_year_ending(start), fbt_year_ending(end)
    if last - first > 10:
        raise APIError("The lease overlaps more FBT years than this review supports.")
    fbt_by_year, issues = {}, []
    for year in range(first, last + 1):
        try:
            fbt_by_year[year] = reader.contract_fbt(contract_id, year)
        except IdentityError:
            raise
        except APIError as error:
            if error.status in (401, 429):
                raise
            fbt_by_year[year] = None
            issues.append(f"FBT year ending {year}: {error}")
    billing, finance, contributions, clearings = {}, [], [], []
    payroll, gst_flag = None, None
    if ((contract.get("ecm_flag"), quote.get("ecm_flag")) == ("yes", "yes")
            and contract.get("fbt_benefit_type") == "statutory"
            and contract.get("fbt_treatment_type") == quote.get("fbt_treatment_type") == "standard"):
        try:
            payroll = reader.pay_run_dates(contract_id)
        except APIError as error:
            if error.status in (401, 429):
                raise
            issues.append(f"Pay run dates: {error}")
        try:
            employer_id = record_id(contract.get("client_id"))
            employer = reader.entity("client", employer_id)
            gst_flag = employer.get("gst_on_ecm_flag")
        except IdentityError:
            raise
        except APIError as error:
            if error.status in (401, 429):
                raise
            issues.append(f"Employer ECM setting: {error}")
        try:
            if lease_snapshot is None:
                billing = reader.billing(contract_id)
                finance, contributions, clearings = (reader.budgets(contract_id, code) for code in ("FIN", *reader.ECM_CLASSES))
            else:
                billing = lease_snapshot["billing"]
                finance, contributions, clearings = (lease_snapshot["budgets"][code] for code in ("FIN", *reader.ECM_CLASSES))
            if billing != reader.billing(contract_id):
                raise APIError("Billing changed during the review. Refresh the ECM review.")
        except IdentityError:
            raise
        except APIError as error:
            if error.status in (401, 429):
                raise
            billing = {}
            issues.append(str(error))
    if fields(reader.entity("contract", contract_id), CONTRACT_FIELDS) != fields(contract, CONTRACT_FIELDS):
        raise APIError("The contract changed during the review. Reload it and review again.")
    report = build_ecm_review(contract, quote, billing, finance, contributions, clearings, fbt_by_year,
                              payroll=payroll, gst_flag=gst_flag, as_of=as_of)
    report["issues"].extend(issues)
    return report
