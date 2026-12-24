"""Account-specific field mappings and payment values for initial contract entry."""
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

import re

from catch_e_client import APIError
from run_log import observe





BASELINE_STATUSES = {"contract_status_id": "100000", "order_status_id": "100007"}
TARGET_STATUSES = {"contract_status_id": "100001", "order_status_id": "100008"}


VERO_STANDARD = "100001"
VERO_HIGH_PERFORMANCE = "100004"
VERO_PRESTIGE_TESLA = "100005"


def valid_reference(value):
    return bool(0 < len(value) <= 18 and value.isprintable())


def next_month(day, due_day, offset=1):
    year, month = divmod(day.year * 12 + day.month - 1 + offset, 12)
    return date(year, month + 1, due_day)


def registration_anniversary(settlement):
    anniversary_day = 28 if (settlement.month, settlement.day) == (2, 29) else settlement.day
    return date(settlement.year + 1, settlement.month, anniversary_day)


def money(value):
    if type(value) not in (str, int, float, Decimal):
        return None
    try:
        amount = Decimal(str(value))
        if amount.is_finite() and abs(amount) < Decimal("1e15") and amount.as_tuple().exponent >= -10:
            return amount
    except InvalidOperation:
        pass
    return None


def record_id(value):
    return str(value) if type(value) in (str, int) and re.fullmatch(r"[1-9][0-9]{0,9}", str(value)) else None


def unset(value):
    return value in (None, "", "0000-00-00")


def vehicle_fields(settlement):
    return {"reg_renewal": registration_anniversary(settlement).isoformat(), "start_odometer_date": settlement.isoformat()}


def finance_fields(contract, settlement, reference):
    if not isinstance(reference, str) or not valid_reference(reference):
        raise APIError("The Finance reference is missing or invalid.")
    payload = {"finance_ref": reference, "finance_start": settlement.isoformat(),
               "finance_advance_arrears": "arrears", "finance_pmt_first_date": next_month(settlement, 20).isoformat(),
               "finance_due_day": 20}
    if contract["report_finance_payments_flag"] != "yes":
        payload["report_finance_payments_flag"] = "yes"
    return payload


def roadside_included(quote):
    cover = quote.get("roadside_assistance")
    if isinstance(cover, dict) and cover.get("included_flag") in ("yes", "no"):
        observe("decision", "roadside", cover["included_flag"], "quote inclusion flag")
        return cover["included_flag"] == "yes"
    # Some Live quotes expose roadside only through a funded RSA budget.
    budget = (quote.get("budgets") or {}).get("RSA")
    if budget is None and not cover:
        observe("decision", "roadside", "no", "no quoted cover or RSA budget")
        return False
    net = money(budget.get("amount_net")) if isinstance(budget, dict) else None
    if net is None:
        raise APIError("Roadside inclusion is unclear on the linked quote.")
    observe("decision", "roadside", "yes" if net > 0 else "no", "RSA net budget")
    return net > 0


def vehicle_entry(settlement):
    values = vehicle_fields(settlement)
    values.update(ctp_managed_flag="yes", ctp_expiry_date=values["reg_renewal"])
    return values


def fuel_entry(api, contract, quote):
    fuel_source = "contract fuel"
    fuel = str(contract.get("fuel_type") or "").strip().casefold()
    liquid = {"petrol", "diesel", "ulp", "pulp", "unleaded", "unleaded petrol", "premium unleaded"}
    if fuel not in liquid | {"electric", "electricity", "ev", "lpg"}:
        fuel_id = record_id((quote.get("fuel") or {}).get("fuel_type_id"))
        if fuel_id:
            fuel_source = "quoted fuel catalogue"
            fuel = api.catalogue_entry("fuel", fuel_id)["fuel_type_code"].casefold()
        elif not fuel:
            raise APIError("Catch-e did not supply a fuel type for the Fuel Card field.")
    observe("decision", "fuel_card", "yes" if fuel in liquid else "unchanged",
            fuel_source + " / " + (fuel if fuel in liquid | {"electric", "electricity", "ev", "lpg"} else "other"))
    return {"fuel_card_flag": "yes"} if fuel in liquid else {}


def roadside_entry(api, contract, quote, settlement):
    values = {}
    if roadside_included(quote):
        plan_id = record_id((quote.get("roadside_assistance") or {}).get("roadside_assistance_plan_id"))
        if not plan_id:
            raise APIError("Roadside cover has no linked plan. Check the roadside supplier in Catch-e.")
        plan = api.catalogue_entry("roadside", plan_id)
        supplier = record_id(plan.get("supplier_id"))
        if not supplier:
            raise APIError("The quoted roadside plan has no supplier.")
        values.update(supplier_id_roadside=supplier, roadside_start_date=settlement.isoformat(),
                      roadside_end_date=contract["contract_end"])
    return values


def payment_entry(kind, api, contract, quote, start):
    common = dict(contract_id=str(contract["contract_id"]), payment_type=kind,
                  payment_interval="monthly", total_payments=contract["term"])
    if kind == "finance":
        supplier = record_id(contract["financier_id"])
        if not supplier:
            raise APIError("Catch-e did not supply a financier for the contract.")
        gst = float(quote["finance_pmt_gst"])
        return dict(common, supplier_id=supplier, due_day=20,
                    first_payment_due=contract["finance_pmt_first_date"], periods_deferred=1,
                    first_payment=float(contract["finance_pmt_initial"]),
                    amounts={"FIN": float(contract["finance_pmt_regular"])},
                    first_gst=gst, regular_gst=gst)

    first = next_month(start, 1).isoformat()
    if kind == "management-fee":
        fee = quote["budgets"]["MFEE"]
        return dict(common, supplier_id=api.active_supplier("INTERNAL"), due_day=1, first_payment_due=first,
                    amounts={"MFEE": float(fee["amount_net"])}, amount_gst=float(fee["amount_gst"]))
    if kind != "comprehensive-insurance":
        raise APIError("Unknown payment type.")

    cover = quote.get("insurance")
    if not isinstance(cover, dict) or cover.get("included_flag") != "yes":
        raise APIError("Catch-e did not specify whether the linked quote includes insurance.")
    insurer = api.entity("supplier", str(cover["supplier_id"]))
    if insurer.get("supplier_code") != "VERO":
        raise APIError("The quoted insurer is not Vero.")
    product = str(cover["insurance_type_id"])
    if product == VERO_HIGH_PERFORMANCE:
        first = start.isoformat()
    elif product not in (VERO_STANDARD, VERO_PRESTIGE_TESLA):
        raise APIError("The quoted Vero product has no configured payment date.")

    # Vero payment GST uses the premium and levy only, rounded together.
    premium = Decimal(str(cover["cost"]))
    levy = Decimal(str(cover["fire_service_levy"]))
    gst = ((premium + levy) / 10).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    amounts = {"INS": float(premium), "FSL": float(levy), "ISD": float(cover["stamp_duty"]),
               "INSFEE": float(cover["broker_fee_monthly"])}
    return dict(common, supplier_id=str(cover["supplier_id"]), due_day=1, first_payment_due=first,
                amounts=amounts, amount_gst=float(gst))
