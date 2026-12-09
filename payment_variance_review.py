"""Read-only comparison of saved Lease budgets and payment schedules."""

from collections import defaultdict
from decimal import Decimal

from contract_setup import LIFE_STATUSES, calendar_date, integer, money, net_variance, record_id


PAYMENT_CLASSES = {"finance": "FIN", "management-fee": "MFEE", "comprehensive-insurance": "INS"}


def review_variances(reader, contract_id, quote):
    billing = reader.billing(contract_id)
    structure = billing.get("billing_structure") or {}
    count = integer(structure.get("periodic_billings"), 1)
    pending = (billing.get("billing_started_flag", billing.get("billing_started")) == "no"
               and billing.get("previous_period") == 0 and structure.get("initial_billings") == 0)
    quote_budgets = quote.get("budgets")
    if not isinstance(quote_budgets, dict):
        quote_budgets = {}
    groups = defaultdict(list)
    for row in reader.all_budgets(contract_id):
        code = row.get("posting_class_code")
        if isinstance(code, str):
            groups[code].append(row)
    arrangements = reader.arrangements(contract_id)
    results = []
    for kind, code in PAYMENT_CLASSES.items():
        matches = [row for row in arrangements if row.get("payment_type") == kind
                   or (kind == "finance" and row.get("payment_type") == "finance-principal-interest")]
        if kind == "comprehensive-insurance" and not matches and code not in quote_budgets:
            continue
        result = {"kind": kind, "variance": None, "adjustments": [],
                  "notice": "A unique active payment arrangement and complete matching Lease budgets are required."}
        results.append(result)
        if len(matches) != 1 or (matches[0].get("payment_type"), matches[0].get("status_flag")) != (kind, "active"):
            continue
        header = matches[0]
        class_budget = quote_budgets.get(code)
        class_id = record_id(class_budget.get("posting_class_id")) if isinstance(class_budget, dict) else None
        arrangement_id = record_id(header.get("contract_payment_structure_id"))
        term = integer(header.get("total_payments"), 1)
        deferred = integer(header.get("periods_deferred"))
        if (not count or count > 999 or not class_id or not arrangement_id
                or not term or term > 999 or deferred is None or deferred >= term):
            continue
        budget = groups[code]
        if (len(budget) != count or {integer(row.get("billing_period"), 1) for row in budget} != set(range(1, count + 1))
                or any(record_id(row.get("posting_class_id")) != class_id or row.get("status_flag") not in LIFE_STATUSES
                       or row.get("billing_type_flag") != "periodic" or money(row.get("amount_net")) is None for row in budget)):
            continue
        schedule = reader.schedule(arrangement_id, page_size=250)
        if not complete_schedule(schedule, class_id, term - deferred, kind == "comprehensive-insurance"):
            result["notice"] = "The saved payment schedule is incomplete or has conflicting rows."
            continue
        budget_net = sum(money(row["amount_net"]) for row in budget)
        payments_net = sum(money(row["amount_net"]) for row in schedule)
        variance = net_variance(budget_net, payments_net)
        result.update(variance=variance, notice=None)
        if variance["preferred"]:
            continue
        if not pending or any(row.get("status_flag") != "pending" for row in budget):
            result["notice"] = "Review the correction manually because billing is already in progress."
            continue
        rows = sorted(budget, key=lambda row: row["billing_period"])
        dates = [calendar_date(row.get("billing_date")) for row in rows]
        shift = (payments_net - budget_net) * 100
        if not all(dates) or dates != sorted(set(dates)) or shift != int(shift):
            result["notice"] = "Verify the saved billing dates and amounts before spreading the correction."
            continue
        base, remainder = divmod(abs(int(shift)), count)
        split = count - remainder
        sign = -1 if shift < 0 else 1
        deltas = [base] * split + [base + 1] * remainder
        if any(money(row["amount_net"]) + Decimal(sign * cents) / 100 < 0
               for row, cents in zip(rows, deltas, strict=True)):
            result["notice"] = "Spreading this correction evenly would make a billing budget negative."
            continue
        for start, stop, cents in ((0, split, base), (split, count, base + 1)):
            if start < stop and cents:
                result["adjustments"].append({"from": dates[start].isoformat(), "through": dates[stop - 1].isoformat(),
                                              "count": stop - start, "netChange": f"{Decimal(sign * cents) / 100:+.2f}"})
        result["notice"] = "Confirm the GST treatment before changing the Lease budget."
    return results


def complete_schedule(rows, premium_class, periods, insurance):
    seen = set()
    for row in rows:
        period = integer(row.get("payment_period_no"), 1)
        posting_class = record_id(row.get("posting_class_id"))
        key = (period, posting_class)
        if (not period or period > periods or not posting_class or key in seen
                or (not insurance and posting_class != premium_class) or row.get("status_flag") not in LIFE_STATUSES
                or integer(row.get("payment_period_item_no"), 1) != 1 or money(row.get("amount_net")) is None):
            return False
        seen.add(key)
    return all((period, premium_class) in seen for period in range(1, periods + 1))
