"""Read-only ECM projection from the verified Lease calendar. No budget writes."""
from datetime import date, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP

from catch_e_client import APIError
from fields import money, unset
from variance import amount

CENT = Decimal("0.01")
RECOVERY = {"weekly": 4, "fortnightly": 2, "monthly": 1}


def cents(value):
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def ending(day):
    return day.year + (day.month >= 4)


def split(gross, gst):
    net = cents(gross / Decimal("1.10")) if gst else gross
    return [str(net), str(gross - net), str(gross)]


def project(start, end, dates, interval, base, rate, gst, reduced_on=None, reduced=None, *, annual=None):
    """Group actual billings by FBT year and any confirmed change of base."""
    if (interval not in RECOVERY or end < start or not dates or dates[0] < start or dates[-1] > end
            or dates != sorted(set(dates))):
        raise APIError("Review the saved Lease dates and frequency before projecting ECM.")
    rows, notes = [], []
    recovery = None
    if reduced_on and start < reduced_on <= end:
        notes.append(f"Reduced FBT base of ${reduced:,.2f} applies from {reduced_on:%d/%m/%Y}.")
    for year in range(ending(start), ending(end) + 1):
        april, march = date(year - 1, 4, 1), date(year, 3, 31)
        days = (march - april).days + 1
        first, last = max(start, april), min(end, march)
        final = first == april and last < march and first > start
        bills = [(i, d) for i, d in enumerate(dates, 1) if first <= d <= last]
        cuts = [first, last + timedelta(days=1)]
        if reduced_on and first < reduced_on <= last:
            cuts.insert(1, reduced_on)
        balance = Decimal(0)
        year_target = year_total = Decimal(0)
        for low, high in zip(cuts, cuts[1:]):
            value = reduced if reduced_on and low >= reduced_on else base
            held = (high - low).days
            required = value * rate * held / days
            year_target += required
            periods = [(i, d) for i, d in bills if low <= d < high]
            if not periods:
                if final:
                    notes.append(f"Final period from {low:%d/%m/%Y} has no billings. "
                                 f"Projected shortfall ${cents(required):,.2f}.")
                    continue
                if (low == start and start.month == 3 and high == date(year, 4, 1)
                        and dates[0].year == year and dates[0].month == 4):
                    recovery = required
                    notes.append(f"March shortfall ${cents(required):,.2f}. April recovery is illustrative. "
                                 "Catch-e attribution to March is unconfirmed.")
                    continue
                raise APIError(f"No saved billings for the period starting {low:%d/%m/%Y}. Review ECM manually.")
            divisor = len(periods)
            target = required + balance
            if high == reduced_on and high <= last:
                # A later reduction must not change the earlier billing rate.
                divisor = len(bills)
                target = value * rate * ((last - first).days + 1) / days
            if target <= 0:
                raise APIError("Review the FBT reduction. Earlier contributions already cover the year.")
            gross = (target / divisor).quantize(CENT, rounding=ROUND_CEILING)
            balance += required - gross * len(periods)
            difference = cents(gross * len(periods) - required)
            groups = [(periods, Decimal("0.00"))]
            if recovery is not None:
                n = RECOVERY[interval]
                if len(periods) < n:
                    raise APIError("Not enough April recovery periods before the next ECM change.")
                extra = (recovery / n).quantize(CENT, rounding=ROUND_CEILING)
                groups = [(periods[:n], extra), (periods[n:], Decimal("0.00"))]
                notes.append(f"First {n} deduction(s) include ${extra:,.2f} each for March.")
                recovery = None
            for group, extra in groups:
                if not group:
                    continue
                contribution = split(gross + extra, gst)
                year_total += (gross + extra) * len(group)
                rows.append(dict(year=year, first=group[0][0], last=group[-1][0],
                                 date=group[0][1].strftime("%d/%m/%Y"), base=str(cents(value)),
                                 days=f"{held}/{days}", target=str(cents(required)), divisor=divisor,
                                 contribution=contribution, clearing=[str(-Decimal(x)) for x in contribution],
                                 recovery=str(extra), difference=str(difference)))
        if annual is not None:
            annual[year] = cents(year_target)
        if final and bills:
            delta = year_total - cents(year_target)
            direction = "surplus" if delta >= 0 else "shortfall"
            notes.append(f"Final partial year has {len(bills)} billings over {(last-first).days+1} days. "
                         f"Projected {direction} ${abs(delta):,.2f}.")
    return rows, notes


def preview(api, contract, quote, snapshot, interval):
    calendar, _, budgets, end_text = snapshot
    for row in budgets:
        if row.get("posting_class_code") in ("ECM", "ECMC") and (
                money(row.get("amount_net")) != 0 or money(row.get("amount_gst")) != 0):
            raise APIError("Existing or incomplete ECM budgets. Review the Lease in Catch-e.")
    return eligibility(contract, quote) or calculate(api, contract, calendar, budgets, end_text, interval)


def eligibility(contract, quote):
    keys = ("fbt_benefit_type", "fbt_treatment_type", "ecm_flag")
    settings = tuple(contract.get(k) for k in keys)
    if settings != tuple(quote.get(k) for k in keys):
        raise APIError("Contract and linked quote have conflicting FBT settings. Review ECM in Catch-e.")
    benefit, treatment, flag = settings
    if treatment == "ev-exempt-reportable":
        return {"skip": "FBT-exempt EV"}
    if treatment == "standard" and benefit in ("statutory", "operating", "exempt") and flag == "no":
        return {"skip": "ECM not required"}
    if settings == ("operating", "standard", "yes"):
        business = business_use(quote)
        if business != business_use(contract):
            raise APIError("Business use differs between the contract and linked quote. Review Operating Cost in Catch-e.")
        if business == 100:
            return {"skip": "Operating Cost with 100% business use", "operating": True}
        return None
    if settings != ("statutory", "standard", "yes"):
        raise APIError("Missing or unsupported FBT settings. Review the contract and quote in Catch-e.")


def business_use(record):
    value = money(record.get("fbt_business_use"))
    if value is None or not 0 <= value <= 100:
        raise APIError("Operating Cost requires a business-use percentage from 0 to 100 on the quote and contract.")
    return value


def employer_gst(api, contract):
    gst = api.entity("client", str(contract["client_id"])).get("gst_on_ecm_flag")
    if gst not in ("yes", "no"):
        raise APIError("Check the employer's GST on ECM setting in Catch-e.")
    return gst


def operating_plan(calendar, budgets, interval, business, gst, annual=None):
    """Rebuild each original gross billing, even after a partially applied ECM change."""
    private = 100 - business
    costs = {i: Decimal("0.00") for i in calendar}
    seen = set()
    for row in budgets:
        code, i = row.get("posting_class_code"), row.get("billing_period")
        if code in ("ECM", "ECMC"):
            continue
        if (not code or type(i) is not int or i not in calendar or (i, code) in seen
                or row.get("billing_date") != calendar[i] or row.get("billing_type_flag") != "periodic"):
            raise APIError("Review duplicate or misaligned Operating Cost Lease budgets.")
        seen.add((i, code))
        costs[i] += amount(row.get("amount_net")) + amount(row.get("amount_gst"))

    rows, targets = [], {}
    for i in range(1, len(calendar) + 1):
        day = date.fromisoformat(calendar[i])
        year = ending(day)
        cost = costs[i]
        if cost <= 0 or (i, "FIN") not in seen:
            raise APIError(f"Review the gross running costs for billing {i}.")
        raw = cost * private / 100
        targets[year] = targets.get(year, Decimal(0)) + raw
        gross = raw.quantize(CENT, rounding=ROUND_CEILING)
        if rows and rows[-1]["year"] == year and rows[-1]["cost"] == str(cost):
            rows[-1]["last"] = i
            continue
        contribution = split(gross, gst == "yes")
        rows.append(dict(year=year, first=i, last=i, date=day.strftime("%d/%m/%Y"), cost=str(cost),
                         contribution=contribution, clearing=[str(-Decimal(x)) for x in contribution],
                         recovery="0"))
    if annual is not None:
        annual.update({year: cents(total) for year, total in targets.items()})
    return dict(operating=True, business=format(business.normalize(), "f"), private=format(private.normalize(), "f"),
                rows=rows, interval=interval, count=len(calendar), gst=gst,
                notes=["Gross running costs exclude ECM and ECM Clearing. Private use is applied per billing and rounded up to cents."])


def calculate(api, contract, calendar, budgets, end_text, interval, *, first_fbt=None, annual=None):
    saved = [r for r in budgets if r.get("posting_class_code") == "FIN"]
    if len(saved) != len(calendar) or {r["billing_period"]: r["billing_date"] for r in saved} != calendar:
        raise APIError("ECM requires the complete saved Finance billing calendar.")
    dates = [date.fromisoformat(calendar[i]) for i in range(1, len(calendar) + 1)]
    start, end = date.fromisoformat(contract["contract_start"]), date.fromisoformat(end_text)
    liability = contract.get("fbt_liability_end_date")
    if contract.get("inertia_flag") == "yes" or (not unset(liability) and date.fromisoformat(liability) < end):
        raise APIError("Review the FBT liability period before projecting ECM.")
    if contract.get("fbt_benefit_type") == "operating":
        if not dates or dates[0] < start or dates[-1] > end or dates != sorted(set(dates)):
            raise APIError("Review the saved Operating Cost billing dates.")
        return operating_plan(calendar, budgets, interval, business_use(contract), employer_gst(api, contract), annual)
    base = money(contract.get("fbt_value"))
    if base is None or base <= 0:
        raise APIError("Missing or invalid FBT base value.")
    reduction = contract.get("fbt_reduced_value_date")
    reduced_on = None if unset(reduction) else date.fromisoformat(reduction)
    reduced = money(contract.get("fbt_reduced_value"))
    if reduced_on and reduced_on <= end and (reduced is None or not 0 < reduced < base):
        raise APIError("Check the reduced FBT base and effective date in Catch-e.")
    if not reduced_on and reduced:
        raise APIError("The reduced FBT value has no effective date.")

    year = ending(start)
    fbt = first_fbt if first_fbt is not None else api.contract_fbt(str(contract["contract_id"]), year)
    rate = money(fbt.get("budget_statutory_rate"))
    if (rate is None or not 0 < rate <= 1 or fbt.get("start_of_year_date") != start.isoformat()
            or fbt.get("fbt_year_days") != (date(year, 4, 1) - date(year - 1, 4, 1)).days):
        raise APIError("Catch-e's FBT rate or first-year dates need review.")
    gst = employer_gst(api, contract)
    rows, notes = project(start, end, dates, interval, base, rate, gst == "yes", reduced_on, reduced, annual=annual)
    return dict(rows=rows, notes=notes, interval=interval, count=len(dates), gst=gst,
                rate=format((rate * 100).normalize(), "f"), reducedOn=reduced_on.isoformat() if reduced_on else None)
