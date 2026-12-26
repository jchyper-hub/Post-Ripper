"""Compare settled Lease budgets with the settlement projection using Catch-e reads only."""
from datetime import date
from decimal import Decimal

import ecm
from app_settings import known_status_account
from billing_count import billing_dates
from catch_e_client import APIError, identifier
from catch_e_rate_limit import cooldown_progress
from fields import money
from variance import amount


def saved_amounts(calendar, budgets, notes):
    pairs = {"ECM": {}, "ECMC": {}}
    for row in budgets:
        code = row.get("posting_class_code")
        if code not in pairs:
            continue
        period = row.get("billing_period")
        if (type(period) is not int or period not in calendar or period in pairs[code]
                or row.get("billing_type_flag") != "periodic" or row.get("billing_date") != calendar[period]):
            raise APIError(f"Duplicate or misaligned {code} rows. Check the saved Lease.")
        pairs[code][period] = amount(row.get("amount_net")), amount(row.get("amount_gst"))
    saved = pairs["ECM"]
    if not saved and not pairs["ECMC"]:
        notes.append("No saved ECM or ECM Clearing budget rows were returned.")
        return {}
    if saved.keys() != calendar.keys():
        notes.append("Some ECM rows are missing. Incomplete saved totals are shown as unavailable.")
    if saved.keys() != pairs["ECMC"].keys() or any(
            pairs["ECMC"][i] != (-net, -gst) for i, (net, gst) in saved.items()):
        notes.append("Saved ECM Clearing is missing or does not offset saved ECM net and GST.")
    return {i: net + gst for i, (net, gst) in saved.items()}


def comparison(plan, calendar, saved, annual, fbts):
    proposed = {}
    for row in plan["rows"]:
        periods = range(row["first"], row["last"] + 1)
        proposed.update(dict.fromkeys(periods, Decimal(row["contribution"][2])))
        amounts = [saved[i] for i in periods if i in saved]
        row["saved"] = ([str(min(amounts)), str(max(amounts))] if len(amounts) == len(periods) else None)

    def benefit(fbt, key):
        value = money(fbt.get(key))
        return str(ecm.cents(value)) if value is not None else None

    plan["years"] = []
    for year, target in annual.items():
        periods = [i for i, day in calendar.items() if ecm.ending(date.fromisoformat(day)) == year]
        total = sum((proposed[i] for i in periods), Decimal("0.00"))
        existing = sum((saved[i] for i in periods), Decimal("0.00")) if saved.keys() >= set(periods) else None
        fbt = fbts.get(year) or {}
        plan["years"].append(dict(year=year, target=str(target), proposed=str(total),
                                  saved=str(existing) if existing is not None else None,
                                  difference=str(total-target),
                                  budget=benefit(fbt, "budget_fringe_benefit"),
                                  actual=benefit(fbt, "actual_fringe_benefit")))
    return plan


def compare_contract(api, target, progress):
    if not api or not known_status_account(api.profile):
        raise APIError("Sign in to the mapped Live account to calculate ECM.")
    api.check_session()
    target = identifier(target.strip() if isinstance(target, str) else "")

    def status(text):
        progress({"calculator": text})

    with cooldown_progress(lambda seconds: status(f"Catch-e cooldown · {seconds}s" if seconds else "Resuming…")):
        status("Reading contract and linked quote…")
        contract = api.entity("contract", target)
        quote = api.entity("quote", str(contract.get("quote_id")))
        if any(not contract.get(k) or str(contract[k]) != str(quote.get(k)) for k in ("client_id", "driver_id")):
            raise APIError("The contract and quote have different client or driver details.")
        skip = ecm.eligibility(contract, quote)
        if skip:
            return skip
        try:
            start, end = (date.fromisoformat(contract[k]) for k in ("contract_start", "contract_end"))
        except (TypeError, ValueError, KeyError):
            raise APIError("This contract needs saved Lease start and end dates.") from None
        status("Reading saved Lease billings and budgets…")
        billing = api.billing(target)
        try:
            structure = billing["billing_structure"]
            interval = structure["billing_interval"]
            count = structure["periodic_billings"]
            final = billing["rental_billing_summary"]["final"]["billing_date"]
            if structure.get("initial_billings", 0) != 0:
                raise APIError("Review initial billings before comparing recurring ECM.")
            calendar = billing_dates(structure["periodic_start_date"], end.isoformat(), interval,
                                     count, final, contract.get("billing_common_day"))
        except (TypeError, KeyError, AttributeError):
            raise APIError("Catch-e did not supply a complete recurring billing calendar.") from None
        if len(calendar) != count:
            raise APIError("The saved billing count does not cover the contract dates.")
        budgets = api.lease_budgets(target)
        if contract.get("fbt_benefit_type") == "operating":
            annual = {}
            plan = ecm.calculate(api, contract, calendar, budgets, end.isoformat(), interval, annual=annual)
            saved = saved_amounts(calendar, budgets, plan["notes"])
            return comparison(plan, calendar, saved, annual, {})
        first = ecm.ending(start)
        status(f"Reading FBT for {first} and employer GST…")
        fbts = {first: api.contract_fbt(target, first)}
        annual = {}
        plan = ecm.calculate(api, contract, calendar, budgets, end.isoformat(), interval,
                             first_fbt=fbts[first], annual=annual)
        saved = saved_amounts(calendar, budgets, plan["notes"])
        for year in annual:
            if year == first:
                continue
            status(f"Reading Catch-e FBT for {year}…")
            try:
                fbt = api.contract_fbt(target, year, optional=True)
            except APIError as error:
                if error.status != 404:
                    raise
                fbt = None
            fbts[year] = fbt
            if fbt and money(fbt.get("budget_statutory_rate")) not in (None, money(fbts[first]["budget_statutory_rate"])):
                plan["notes"].append(f"{year} has a different statutory rate. Projection uses the first year's rate.")
        return comparison(plan, calendar, saved, annual, fbts)
