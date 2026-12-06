"""Confirmed Stage 3 setup rules and local review of already-read sources."""

import re
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation


INPUTS = ("settlementDate", "billingDate", "financeReference")
PAYMENT_GROUPS = {"finance": ("Finance", "FIN"), "management-fee": ("Management Fee", "MFEE")}
CYCLES = {"monthly": "Monthly", "fortnightly": "Fortnightly", "weekly": "Weekly", "daily": "Daily",
          "quarterly": "Quarterly", "bi-annual": "Half-yearly", "annual": "Annual", "period": "Period"}
LIFE_STATUSES = {"pending", "pre-post", "posted"}


def known_status_account(profile):
    # Write permissions require a separately verified account.
    return False


def reference_prefill(value):
    value = value.strip() if isinstance(value, str) else ""
    return value if valid_reference(value) else None


def valid_reference(value):
    return bool(0 < len(value) <= 18 and value.isprintable())


def calendar_date(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def normalize_inputs(inputs):
    values, errors = {}, {}
    for key, label in (("settlementDate", "settlement date"), ("billingDate", "first billing date")):
        value = calendar_date(inputs[key])
        if value is None:
            errors[key] = f"Enter a valid {label}."
        else:
            values[key] = value.isoformat()
    if values.get("settlementDate", "")[:4] == "9999":
        errors["settlementDate"] = "Enter a settlement date with a supported following year."
    reference = inputs["financeReference"].strip()
    if not valid_reference(reference):
        errors["financeReference"] = "Enter the actual finance reference (up to 18 characters)."
    else:
        values["financeReference"] = reference
    return values, errors


def next_month(day, due_day, offset=1):
    year, month = divmod(day.year * 12 + day.month - 1 + offset, 12)
    return date(year, month + 1, due_day)


def registration_anniversary(settlement):
    anniversary_day = 28 if (settlement.month, settlement.day) == (2, 29) else settlement.day
    return date(settlement.year + 1, settlement.month, anniversary_day)


def billing_coverage(first_value, end_value, interval, count=None, final_value=None):
    """Check whether the client's next scheduled invoice fits before Contract End."""
    first, end = calendar_date(first_value), calendar_date(end_value)
    final = calendar_date(final_value)
    if not end or not (first or final):
        return None
    saved_count = integer(count, 1)
    result = {"first": first_value if first else None, "leaseEnd": end.isoformat(), "savedCount": saved_count,
              "savedFinal": final.isoformat() if final else None}
    if interval != "fortnightly":
        return {**result, "state": "unsupported", "message": "The final billing check is available for fortnightly schedules."}
    if saved_count is None or not final:
        return {**result, "state": "review", "message": "Catch-e did not return both the final invoice date and the billing count."}
    if final >= end:
        return {**result, "state": "review", "message": "The final invoice falls on or after Contract End. Review the billing count in Catch-e."}
    step = timedelta(days=14)
    if not first or (final - first).days != (saved_count - 1) * step.days:
        return {**result, "state": "review", "message": "The final invoice date could not be reconciled with the saved billing schedule."}
    try:
        next_invoice = final + step
    except OverflowError:
        return {**result, "state": "review", "message": "The next billing date falls outside the supported calendar."}
    additional = ((end - final).days - 1) // step.days
    result.update(count=saved_count + additional, final=(final + additional * step).isoformat(), next=next_invoice.isoformat())
    if additional:
        message = ("One more invoice fits before Contract End." if additional == 1
                   else f"{additional} more invoices fit before Contract End.")
        return {**result, "state": "adjustment", "message": message}
    return {**result, "state": "verified", "message": "The final invoice is the last scheduled billing before Contract End."}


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


def money_text(value):
    if value is None:
        return None
    return format(value, ",.2f") if value == value.quantize(Decimal("0.01")) else f"{value:,f}"


def amount_label(net, gst):
    if net is None or gst is None:
        return None
    return f"${money_text(net)} net + ${money_text(gst)} GST"


def record_id(value):
    return str(value) if type(value) in (str, int) and re.fullmatch(r"[1-9][0-9]{0,9}", str(value)) else None


def integer(value, minimum=0):
    return value if type(value) is int and value >= minimum else None


def finance_terms(contract, quote, supplier, posting_map):
    financier, quote_financier = record_id(contract.get("financier_id")), record_id(quote.get("supplier_id_financier"))
    initial, regular, quoted = (money(v) for v in (contract.get("finance_pmt_initial"), contract.get("finance_pmt_regular"), quote.get("finance_pmt_net")))
    initial_gst = None
    gst = money(quote.get("finance_pmt_gst"))
    term, deferral = integer(contract.get("term"), 1), integer(contract.get("periods_deferred"))
    quote_term, quote_deferral = integer(quote.get("term"), 1), integer(quote.get("periods_deferred"))
    term_matches = term is not None and term == quote_term
    deferral_matches = term is not None and deferral is not None and deferral < term and deferral == quote_deferral
    issues = []
    supplier_matches = financier is not None and financier == quote_financier and supplier.get("status") == "Active"
    if not supplier_matches:
        issues.append("The contract and linked quote need a matching, active financier.")
    if regular is None or quoted is None or regular != quoted:
        issues.append("The contract regular finance amount and linked quote need to reconcile.")
    if not term_matches or not deferral_matches:
        issues.append("Contract and linked quote finance term or deferral is missing or differs.")
    if gst is None or posting_map.get("gst_on_finance_payment_method") != "standard" or regular is None or regular != quoted:
        gst = None
        issues.append("Regular finance GST needs a matching quote amount and a verified standard GST posting map.")
    if initial is not None and initial == regular:
        initial_gst = gst
    else:
        issues.append("First-payment GST is unresolved when the contract first amount is missing or differs from the regular amount.")
    return {"supplier": financier if supplier_matches else None, "financier": financier, "quoteFinancier": quote_financier,
            "initial": initial, "regular": regular, "quoted": quoted, "initialGst": initial_gst,
            "regularGst": gst, "term": term, "deferral": deferral, "quoteTerm": quote_term, "quoteDeferral": quote_deferral,
            "termMatches": term_matches, "deferralMatches": deferral_matches, "issues": issues}


def schedule_rows(rows):
    if rows is None:
        return None
    return [{"period": row.get("payment_period_no"), "item": row.get("payment_period_item_no"),
             "date": row.get("payment_date") if calendar_date(row.get("payment_date")) else None,
             "net": money_text(money(row.get("amount_net"))), "gst": money_text(money(row.get("amount_gst"))),
             "status": row.get("status_flag") if isinstance(row.get("status_flag"), str) else None,
             "classId": record_id(row.get("posting_class_id"))} for row in rows]


def schedule_complete(schedule, class_id, expected_periods):
    return bool(schedule and class_id and len(schedule) == expected_periods
                and {integer(row.get("payment_period_no"), 1) for row in schedule} == set(range(1, len(schedule) + 1))
                and all(record_id(row.get("posting_class_id")) == class_id and row.get("status_flag") in LIFE_STATUSES for row in schedule))


def payment_variance(budgets, schedule, class_id, expected_periods):
    """Compare complete, same-class net data for the scoped single-class arrangement."""
    if not budgets or not schedule_complete(schedule, class_id, expected_periods):
        return None
    totals = []
    for rows in (budgets, schedule):
        if any(record_id(row.get("posting_class_id")) != class_id or row.get("status_flag") not in LIFE_STATUSES for row in rows):
            return None
        amounts = [money(row.get("amount_net")) for row in rows]
        if any(amount is None for amount in amounts):
            return None
        totals.append(sum(amounts, Decimal("0")))
    return net_variance(*totals)


def net_variance(budget, payments):
    difference = budget - payments
    sign = "+" if difference >= 0 else "-"
    return {"budget": money_text(budget), "payments": money_text(payments), "difference": sign + money_text(abs(difference)),
            "preferred": -1 <= difference <= 1}


def arrangement_matches(arrangement, schedules, expected, complete):
    if not complete or not arrangement_header_matches(arrangement, expected):
        return False
    if any(value is None for key in ("firstAmount", "regularAmount") for value in expected[key]):
        return False
    for row in schedules:
        offset = row["payment_period_no"] - 1
        try:
            due = next_month(expected["first"], expected["day"], offset).isoformat()
        except ValueError:
            return False
        amounts = expected["firstAmount"] if offset == 0 else expected["regularAmount"]
        if row.get("payment_date") != due or (money(row.get("amount_net")), money(row.get("amount_gst"))) != amounts:
            return False
    return True


def arrangement_header_matches(arrangement, expected):
    if not expected["supplier"] or not expected["first"] or arrangement.get("payment_interval") != "monthly":
        return False
    if record_id(arrangement.get("supplier_id")) != expected["supplier"] or arrangement.get("due_day") != expected["day"]:
        return False
    if arrangement.get("first_payment_due") != expected["first"].isoformat():
        return False
    if any(arrangement.get(key) != "no" for key in ("payment_stop_date_flag", "payment_on_hold_date_flag")):
        return False
    if any(arrangement.get(key) not in (None, "", "0000-00-00") for key in ("payment_stop_date", "payment_on_hold_date")):
        return False
    if expected["term"] is not None and (arrangement.get("total_payments") != expected["term"] or arrangement.get("periods_deferred") != expected["deferral"]):
        return False
    return True


def build_review(record, sources, values, profile, *, core_proven=False, payment_continuation=False):
    current_rows = {row["label"]: row for row in record["rows"]}
    contract, quote = sources["contract"], sources.get("quote") or {}
    quote_budgets = quote.get("budgets") or {}
    finance = finance_terms(contract, quote, sources.get("financier") or {}, sources.get("postingMap") or {})
    blockers = list(finance["issues"])
    rows = []

    def row(section, label, proposed, source, *, current=None, kind="text", state=None):
        if label in current_rows:
            current, kind = current_rows[label]["value"], current_rows[label]["kind"]
        if state is None:
            state = "Unavailable" if proposed is None else "Already correct" if str(current) == str(proposed) else "Proposed"
        rows.append({"section": section, "label": label, "value": current, "proposed": proposed,
                     "source": source, "kind": kind, "state": state})

    settlement = calendar_date(values["settlementDate"])
    anniversary = registration_anniversary(settlement)
    finance_due, fee_due = next_month(settlement, 20), next_month(settlement, 1)
    vehicle, billing, finance_group, payments = "Contract and vehicle", "Billing", "Finance", "Payments"
    native_state = "Calculated by Catch-e" if core_proven else "Awaiting API proof"
    billing_state = record["billingStarted"]
    billing_gate = "Initial setup blocked" if billing_state != "no" else None
    mapped = known_status_account(profile)
    for label, field, target, target_id in (("Contract status", "contract_status_id", "Active", "800001"),
                                           ("Order status", "order_status_id", "Settled", "800008")):
        value = record_id(contract.get(field))
        matched = mapped and value == target_id
        row(vehicle, label, target, "Verified account mapping" if mapped else "Account mapping unverified",
            current=target if matched else f"ID {value}" if value else None,
            state="Already correct" if matched else "Proposed" if core_proven else "Awaiting API proof")
    if not mapped:
        blockers.append("Active and Settled status IDs have not been verified for this account and environment.")
    row(vehicle, "Contract start", values["settlementDate"], "Settlement date", state=billing_gate)
    row(vehicle, "Contract end", None, "Catch-e Billing calculation", state=native_state)
    row(vehicle, "Contract term", None, "Preserve existing term", current=integer(contract.get("term"), 1), state="Preserve" if integer(contract.get("term"), 1) else "Unavailable")
    posting_map_id = record_id(contract.get("posting_map_id"))
    row(vehicle, "Posting map", None, "Preserve existing posting map", current=posting_map_id, state="Preserve" if posting_map_id else "Unavailable")
    if not posting_map_id:
        blockers.append("The contract posting map is unavailable.")
    row(vehicle, "Registration renewal", anniversary.isoformat(), "Settlement anniversary · Catch-e registration renewal",
        state=None if core_proven else "Awaiting API proof")
    row(vehicle, "Start odometer date", values["settlementDate"], "Settlement date")
    odometer = integer(contract.get("start_odometer"))
    row(vehicle, "Starting odometer", None, "Preserve existing reading", current=odometer, state="Preserve" if odometer is not None else "Unavailable")

    if billing_state != "no":
        blockers.insert(0, "Billing has already started. Initial billing setup is outside scope." if billing_state == "yes" else
                        "Catch-e did not verify the billing state. Initial setup requires an unbilled contract.")
    cycle = sources.get("quoteCycle")
    cycle_label = CYCLES.get(cycle)
    if cycle_label is None:
        blockers.append("Verify the linked quote's pay cycle before initial billing setup.")
    row(billing, "Contract pay cycle", None, "Current contract pay cycle", state="Context")
    row(billing, "Quote pay cycle", None, "Linked quote", state="Context")
    row(billing, "Billing interval", cycle_label, "Linked quote pay cycle", state=billing_gate)
    row(billing, "Billing deferral", 0, "Confirmed zero billing periods", current=integer(contract.get("billing_deferred")), state=billing_gate)
    row(billing, "First billing date", values["billingDate"], "First billing date input", state=billing_gate)
    row(billing, "Payment method", "eft", "Confirmed EFT rule", state=billing_gate)
    for label, current in (("Initial billings", sources.get("initialBillings")), ("Periodic billings", None), ("Final billing date", None)):
        row(billing, label, None, "Catch-e Billing calculation", current=integer(current), state=native_state)

    row(finance_group, "Finance reference", values["financeReference"], "Actual finance reference input")
    row(finance_group, "Finance start", values["settlementDate"], "Settlement date")
    finance_end_available = calendar_date(current_rows["Finance end"]["value"]) is not None
    row(finance_group, "Finance end", None, "Populated by Catch-e", state="Context" if finance_end_available else native_state)
    if not finance_end_available and not core_proven:
        blockers.append("Finance End is unavailable. Verify the date after native Catch-e setup.")
    row(finance_group, "Payment timing", "arrears", "Confirmed arrears rule")
    row(finance_group, "First finance payment", finance_due.isoformat(), "20th of the month after settlement")
    row(finance_group, "Finance due day", 20, "Confirmed finance due day")
    report = contract.get("report_finance_payments_flag")
    row(finance_group, "Report finance payments", None if report == "yes" else "Yes", "Confirmed reporting rule",
        current={"yes": "Yes", "no": "No"}.get(report) if isinstance(report, str) else None, state="Already correct" if report == "yes" else None)
    row(finance_group, "Financier", finance["supplier"], f"Linked quote supplier {finance['quoteFinancier'] or 'unavailable'} · active supplier lookup",
        current=finance["financier"], state=None if finance["supplier"] else "Reconciliation needed")
    row(finance_group, "First finance amount", amount_label(finance["initial"], finance["initialGst"]),
        "Contract initial net · matching regular quote GST when amounts agree", current=money_text(finance["initial"]),
        state=("Payment review" if payment_continuation else "Awaiting API proof") if finance["initialGst"] is not None else "GST unavailable")
    row(finance_group, "Regular finance amount", amount_label(finance["regular"], finance["regularGst"]),
        f"Linked quote net {money_text(finance['quoted']) or 'unavailable'} · quote GST and posting map", current=money_text(finance["regular"]),
        state=("Payment review" if payment_continuation else "Awaiting API proof") if finance["regularGst"] is not None else "Reconciliation needed")
    for label, term_key, quote_key, match_key in (("Finance term", "term", "quoteTerm", "termMatches"),
                                               ("Finance deferral", "deferral", "quoteDeferral", "deferralMatches")):
        quote_value = finance[quote_key] if finance[quote_key] is not None else "unavailable"
        row(finance_group, label, finance[term_key] if finance[match_key] else None, f"Existing contract · linked quote {quote_value}",
            current=finance[term_key], state="Preserve" if finance[match_key] else "Reconciliation needed")

    fee = quote_budgets.get("MFEE") or {}
    internal, fee_net, fee_gst = sources.get("internal"), money(fee.get("amount_net")), money(fee.get("amount_gst"))
    if not internal:
        blockers.append("A unique active INTERNAL payee could not be verified.")
    if fee_net is None or fee_gst is None:
        blockers.append("The linked quote's monthly Management Fee net/GST is incomplete.")
    candidates = {"finance": {"supplier": finance["supplier"], "first": finance_due, "day": 20,
                              "term": finance["term"], "deferral": finance["deferral"],
                              "firstAmount": (finance["initial"], finance["initialGst"]),
                              "regularAmount": (finance["regular"], finance["regularGst"])},
                  "management-fee": {"supplier": internal, "first": fee_due, "day": 1, "term": None, "deferral": None,
                                     "firstAmount": (fee_net, fee_gst), "regularAmount": (fee_net, fee_gst)}}
    groups = review_payments(sources, candidates, quote_budgets, bool(finance["issues"]))
    current_fee = groups[1]["existing"]
    row(payments, "Finance payment interval", "Monthly", "Finance monthly schedule rule",
        current=groups[0]["existing"].get("interval"))
    fee_payee = f"INTERNAL · {internal}" if internal else None
    current_payee = current_fee.get("supplier")
    row(payments, "Management Fee payee", fee_payee, "Exact active supplier-code lookup",
        current=fee_payee if current_payee == internal else current_payee)
    row(payments, "Management Fee monthly amount", amount_label(fee_net, fee_gst), "Linked quote Management Fee budget", current=current_fee.get("amount"))
    row(payments, "Management Fee interval", "Monthly", "Confirmed fee schedule rule", current=current_fee.get("interval"))
    row(payments, "Management Fee due day", 1, "First of the month after settlement", current=current_fee.get("day"))
    row(payments, "Management Fee first due", fee_due.isoformat(), "First of the month after settlement", current=current_fee.get("first"), kind="date")
    row(payments, "Management Fee payment count", None, "Catch-e schedule generation", current=current_fee.get("count"),
        state="Payment review" if payment_continuation else "Awaiting API proof")
    blockers.extend(group["message"] for group in groups if group["attention"])
    if not core_proven:
        blockers.append("Status changes, contract field mappings and Billing date/count generation require API proof.")
    blockers.append("Review payments separately after the manual Lease Overridden step." if payment_continuation
                    else "Payment creation requires native amount/count proof and the manual Lease Overridden step.")
    return {"rows": rows, "blockers": blockers, "paymentGroups": groups,
            "billingEligible": billing_state == "no" and cycle_label is not None}


def review_payments(sources, candidates, quote_budgets, finance_conflict):
    arrangements = sources.get("arrangements")
    groups = []
    for kind, (label, code) in PAYMENT_GROUPS.items():
        group = {"label": label, "existing": {}, "variance": None, "attention": True}
        groups.append(group)
        if arrangements is None:
            group.update(state="Unavailable", message=f"{label} arrangements could not be verified.")
            continue
        matches = [row for row in arrangements if row.get("payment_type") == kind]
        split_finance = kind == "finance" and any(row.get("payment_type") == "finance-principal-interest" for row in arrangements)
        if not matches and not split_finance:
            group.update(state="No arrangement", message=f"No current {label} schedule to compare.", attention=False)
            continue
        if split_finance or len(matches) != 1 or matches[0].get("status_flag") != "active":
            group.update(state="Reconciliation needed", message=f"{label} has inactive, multiple or unsupported arrangements.")
            continue
        item = matches[0]
        group["existing"] = {"supplier": record_id(item.get("supplier_id")), "interval": CYCLES.get(item.get("payment_interval")),
                             "day": integer(item.get("due_day"), 1), "first": item.get("first_payment_due") if calendar_date(item.get("first_payment_due")) else None,
                             "count": integer(item.get("total_payments"), 1)}
        schedule = sources.get("schedules", {}).get(str(item["contract_payment_structure_id"]))
        total, deferred = integer(item.get("total_payments"), 1), integer(item.get("periods_deferred"))
        periods = total - deferred if total is not None and deferred is not None else None
        class_id = record_id((quote_budgets.get(code) or {}).get("posting_class_id"))
        variance = payment_variance(sources.get("budgets", {}).get(code), schedule, class_id, periods)
        group["variance"] = variance
        complete = schedule_complete(schedule, class_id, periods)
        if kind == "management-fee" and complete:
            amounts = {(money(row.get("amount_net")), money(row.get("amount_gst"))) for row in schedule}
            if len(amounts) == 1:
                group["existing"]["amount"] = amount_label(*next(iter(amounts)))
        schedule_matches = arrangement_matches(item, schedule, candidates[kind], complete)
        if schedule_matches and not (kind == "finance" and finance_conflict):
            group.update(state="Already present", message=f"{label} matches the reviewed schedule inputs.", attention=False)
        else:
            group.update(state="Reconciliation needed", message=f"{label} exists but its supplier, schedule or reviewed values could not be fully reconciled.")
        if variance is None:
            group["message"] += " Net variance needs complete matching budget and schedule data."
            group["attention"] = True
        elif not variance["preferred"]:
            group["message"] += " Net variance is outside the preferred range."
            group["attention"] = True
    return groups
