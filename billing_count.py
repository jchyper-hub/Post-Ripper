"""Reconcile the saved Catch-e billing calendar before Lease reconciliation."""
from calendar import monthrange
from datetime import date, timedelta

from catch_e_client import APIError
from run_log import observe


def billing_dates(first, end, interval, count, final, common_day=None):
    """Return period dates strictly before Contract End, preserving monthly anchors."""
    try:
        first, end, final = map(date.fromisoformat, (first, end, final))
        if first >= end or type(count) is not int or count < 1:
            raise ValueError
        if interval in ("weekly", "fortnightly"):
            step = timedelta(days=7 if interval == "weekly" else 14)
            if first + (count - 1) * step != final:
                raise ValueError
            return {i + 1: (first + i * step).isoformat()
                    for i in range((end - first - timedelta(days=1)) // step + 1)}
        if interval != "monthly":
            raise APIError("Cannot check this billing frequency. Review Billing in Catch-e.")

        def monthly(offset, anchor):
            if offset == 0:
                return first
            year, month = divmod(first.month - 1 + offset, 12)
            year += first.year
            return date(year, month + 1, min(anchor, monthrange(year, month + 1)[1]))

        anchors = {first.day}
        if common_day not in (None, ""):
            if type(common_day) not in (int, str) or not str(common_day).isdigit() or not 1 <= int(common_day) <= 31:
                raise APIError("Check the saved monthly Common Day in Catch-e.")
            anchors = {int(common_day)}
        elif first.day == monthrange(first.year, first.month)[1]:
            anchors.add(31)
        months = (end.year - first.year) * 12 + end.month - first.month
        schedules = set()
        for anchor in anchors:
            if monthly(count - 1, anchor) == final:
                dates = (monthly(i, anchor) for i in range(months + 1))
                schedules.add(tuple(day.isoformat() for day in dates if day < end))
        if len(schedules) > 1:
            raise APIError("Monthly dates are ambiguous. Check the month-end rule in Catch-e.")
        if schedules:
            return dict(enumerate(schedules.pop(), 1))
    except (ValueError, TypeError, OverflowError):
        raise APIError("Missing or invalid billing dates or count. Check Billing in Catch-e.") from None
    raise APIError("The final billing date does not match the first date and count. Check Billing in Catch-e.")


def check_schedule(contract, billing, body):
    structure = billing["billing_structure"]
    count = structure.get("periodic_billings")
    if (billing.get("billing_started_flag", billing.get("billing_started")) != "no"
            or billing.get("previous_period") != 0 or structure.get("initial_billings") != 0
            or structure.get("total_billings") != count or contract.get("billing_periods") != count
            or structure.get("payment_method") != body["payment_method"]
            or contract.get("billing_deferred") != body["billing_deferred"]
            or any(contract.get(k) != body[k] for k in ("term", "posting_map_id", "contract_start"))
            or structure.get("billing_interval") != body["billing_interval"]
            or structure.get("periodic_start_date") != body["start_periodic"]):
        raise APIError("The saved billing settings or counts are inconsistent. Check Billing in Catch-e.")
    final = billing.get("rental_billing_summary", {}).get("final", {}).get("billing_date")
    common = contract.get("billing_common_day")
    observe("calendar", structure["periodic_start_date"], final, count, common, contract["contract_end"])
    dates = billing_dates(body["start_periodic"], contract["contract_end"], body["billing_interval"],
                          count, final, common)
    return count, final, dates
