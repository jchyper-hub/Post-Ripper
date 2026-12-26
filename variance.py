"""Compare saved net payments with pending Lease budgets, then plan one period-1 Vary."""
from datetime import date
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from itertools import combinations
from hashlib import sha256
import json

from billing_count import check_schedule
from catch_e_client import APIError, LEASE_BUDGETS, NET_BUDGETS
from fields import money, next_month, record_id
from run_log import observe

CENT = Decimal("0.01")
LIMIT = Decimal("2.00")
CLASSES = {"finance": ("FIN", "Finance"), "management-fee": ("MFEE", "Management fee"),
           "comprehensive-insurance": ("INS", "Insurance")}
VERO = {"100009": "INS", "100068": "FSL", "100069": "INSFEE", "100082": "ISD"}


def amount(value):
    result = money(value)
    if result is None or result != result.quantize(CENT):
        raise APIError("A saved amount is missing or is not in whole cents. Review Payments and Lease.")
    return result.quantize(CENT)


def needs_adjustment(code, variance):
    return variance < -LIMIT or (code == "FIN" and variance > LIMIT)


def replacement(code, current, payments, count):
    variance = current * count - payments
    if not needs_adjustment(code, variance):
        return current
    proposed = (current - variance / count).quantize(CENT, rounding=ROUND_HALF_UP)
    if proposed < 0 or abs(proposed * count - payments) > LIMIT:
        raise APIError(f"A single {code} rate cannot reconcile the variance within $2. Review in Catch-e.")
    return proposed


def schedule_total(body, rows, code, class_id):
    # One deferred Finance month. Vero's four components fund one Lease insurance budget.
    periods = body["total_payments"] - body.get("periods_deferred", 0)
    first = date.fromisoformat(body["first_payment_due"])
    classes = VERO if code == "INS" else {class_id: code}
    seen = set()
    total = Decimal(0)
    for row in rows:
        period = row["payment_period_no"]
        component = classes.get(record_id(row["posting_class_id"]))
        if (type(period) is not int or not 1 <= period <= periods or component is None
                or row["payment_period_item_no"] != 1 or row["status_flag"] not in ("pending", "pre-post", "posted")
                or (period, component) in seen):
            raise APIError(f"Unexpected {code} payment schedule. Check the saved periods and components.")
        due = first if period == 1 else next_month(first, body["due_day"], period - 1)
        net = amount(row["amount_net"])
        expected = body["first_payment"] if code == "FIN" and period == 1 else body["amounts"][component]
        if row["payment_date"] != due.isoformat() or net != amount(expected):
            raise APIError(f"Saved {code} payment dates or amounts differ from the settlement.")
        seen.add((period, component))
        total += net
    required = {key for key, value in body["amounts"].items() if value or code != "INS"}
    if not rows or any((i, key) not in seen for i in range(1, periods + 1) for key in required):
        raise APIError(f"The saved {code} payment schedule is incomplete.")
    return total


def capture(api, contract, billing_body, payments, payroll=None):
    target = billing_body["contract_id"]
    billing = api.billing(target)
    count, _, dates = check_schedule(contract, billing, billing_body)
    if count != len(dates):
        raise APIError("Billing count changed. Check the contract before adjusting Lease.")
    schedules = {kind: api.payment_schedule(key) for kind, (key, _) in payments.items()}
    budgets = api.lease_budgets(target)
    if payroll is not None:
        from time import monotonic
        payroll.update(contract=contract, billing=billing, budgets=budgets, at=monotonic())
    return dates, schedules, budgets, contract["contract_end"]


class ManualLease(APIError):
    """A single all-future adjustment cannot be justified from these rows."""


def gst_plan(snapshot, changes):
    """Reconcile a uniform Lease. Preserve every untouched non-Finance amount."""
    dates, _, rows, _ = snapshot
    rates, seen = {}, set()
    for row in rows:
        code, period = row.get("posting_class_code"), row.get("billing_period")
        if (not isinstance(code, str) or not code or type(period) is not int or period not in dates or dates[period] != row.get("billing_date")
                or row.get("billing_type_flag") != "periodic" or row.get("status_flag") != "pending"
                or type(row.get("billing_period_item_no")) is not int or row["billing_period_item_no"] != 1
                or row.get("payment_method") != "eft"
                or (code, period) in seen or not record_id(row.get("posting_class_id"))):
            raise ManualLease("Check the Lease dates, billing items and status in Catch-e.")
        seen.add((code, period))
        try:
            net, gst = amount(row.get("amount_net")), amount(row.get("amount_gst"))
        except APIError as error:
            raise ManualLease(str(error)) from error
        rate = (net, gst, str(row["posting_class_id"]))
        if (rates.setdefault(code, rate) != rate or net < 0 or gst < 0
                or (code in ("ECM", "ECMC") and (net or gst))):
            raise ManualLease("Review non-uniform or adjusted Lease budgets in Catch-e.")
    if not {"FIN", "MFEE"} <= rates.keys() or len(seen) != len(dates) * len(rates):
        raise ManualLease("Check missing Finance, fee or periodic Lease rows in Catch-e.")
    if not changes.keys() <= (NET_BUDGETS & rates.keys()):
        raise ManualLease("Check the proposed net changes against the saved Lease budgets.")
    taxable = any(gst for _, gst, _ in rates.values())
    if not taxable and not changes:
        for code, (net, gst, _) in rates.items():
            if net:
                observe("gst_basis", code, net, gst, expected_gst(net, True), len(dates), "All GST zero")
        raise ManualLease("Check the GST basis in Catch-e.")
    # Individual cent rounding can accumulate across classes. Only Finance
    # may already carry the exact balancing difference from a previous save.
    balanced = sum(g for _, g, _ in rates.values()) == expected_gst(sum(n for n, _, _ in rates.values()), taxable)
    # Only tolerate cent differences on incoming uniform rates. Saved updates
    # must still match the exact submitted GST in verify_changed.
    manual = False
    for code, (net, gst, _) in rates.items():
        rounded = expected_gst(net, taxable)
        if gst == rounded or (code == "FIN" and balanced):
            continue
        truncated = (net / 10).quantize(CENT, rounding=ROUND_DOWN)
        acceptable = code in LEASE_BUDGETS and (
            gst == truncated or (gst > 0 and rounded > 0 and abs(gst - rounded) == CENT))
        observe("gst_basis", code, net, gst, rounded, len(dates),
                "Rounding" if acceptable else "Manual review")
        if not acceptable:
            manual = True
    if manual:
        raise ManualLease("Check the GST basis in Catch-e.")
    total, other = Decimal(0), Decimal(0)
    for code, (net, gst, _) in rates.items():
        if code in changes:
            net = amount(changes[code]["amount_net"])
        total += net
        if code == "FIN":
            continue
        # Catch-e rounds these lines separately, even if the total already balances.
        rounded = expected_gst(net, taxable)
        other += rounded
        if code in changes or rounded != gst:
            if code not in LEASE_BUDGETS:
                raise ManualLease("Check GST rounding on an unsupported Lease budget in Catch-e.")
            changes[code] = dict(amount_net=float(net), amount_gst=float(rounded))
    finance = amount(changes["FIN"]["amount_net"]) if "FIN" in changes else rates["FIN"][0]
    reconciled = expected_gst(total, taxable) - other
    if finance <= 0 or reconciled < 0 or (taxable and not rates["FIN"][1]):
        raise ManualLease("Check Finance GST rounding in Catch-e before varying Lease.")
    if "FIN" in changes or reconciled != rates["FIN"][1]:
        changes["FIN"] = dict(amount_net=float(finance), amount_gst=float(reconciled))
    return changes


def review(snapshot, payments, target):
    dates, schedules, budgets, _ = snapshot
    count = len(dates)
    changes, preview = {}, []
    item = None
    for kind, (_, body) in payments.items():
        code, label = CLASSES[kind]
        rows = [r for r in budgets if r["posting_class_code"] == code]
        if (len(rows) != count or {r["billing_period"]: r["billing_date"] for r in rows} != dates
                or any(r["billing_type_flag"] != "periodic" or r["status_flag"] != "pending" for r in rows)):
            raise APIError(f"Expected one pending {label} budget for each saved billing date.")
        class_id = record_id(rows[0]["posting_class_id"])
        if (not class_id or any(record_id(r["posting_class_id"]) != class_id for r in rows)
                or (code == "INS" and VERO.get(class_id) != "INS")):
            raise APIError(f"Cannot verify the {label} posting class.")
        paid = schedule_total(body, schedules[kind], code, class_id)
        nets = [amount(r["amount_net"]) for r in rows]
        variance = sum(nets) - paid
        uniform = len(set(nets)) == 1
        change = needs_adjustment(code, variance)
        if change:
            selected = rows[0]["billing_period_item_no"]
            if (not uniform or type(selected) is not int or not 1 <= selected <= 255
                    or item not in (None, selected) or any(r["billing_period_item_no"] != selected for r in rows)
                    or len({amount(r["amount_gst"]) for r in rows}) != 1):
                raise APIError(f"Review the existing {label} variation or billing items before replacing all periods.")
            item = selected
            proposed = replacement(code, nets[0], paid, count)
            changes[code] = {"amount_net": float(proposed)}
            residual = proposed * count - paid
        else:
            proposed, residual = nets[0], variance
        preview.append(dict(label=label, variance=f"{variance:+,.2f}",
                            current=f"{nets[0]:,.2f}" if uniform else "Varies",
                            proposed=f"{proposed:,.2f}" if change else "Unchanged",
                            residual=f"{residual:+,.2f}"))
    body = dict(contract_id=target, billing_period=1, billing_period_item_no=item,
                update_single_period="no", budgets=changes)
    return body, preview


def expected_gst(net, original_gst):
    return (net / 10).quantize(CENT, rounding=ROUND_HALF_UP) if original_gst else Decimal("0.00")


def saved_changes(snapshot, target, pending, digest, codes=None):
    # Legacy receipts contain only a digest and used at most three classes.
    first = {r["posting_class_code"]: r for r in snapshot[2] if r["billing_period"] == 1
             and r["posting_class_code"] in LEASE_BUDGETS}
    if codes is not None and (not codes or not set(codes) <= first.keys()):
        raise APIError("Saved Lease classes differ from the approved update.")
    legacy = NET_BUDGETS & first.keys()
    candidates = [codes] if codes else (group for n in range(1, len(legacy)+1) for group in combinations(legacy, n))
    for group in candidates:
        item = first[group[0]]["billing_period_item_no"]
        changes = {c: {"amount_net": float(amount(first[c]["amount_net"]))} for c in group}
        body = dict(contract_id=target, billing_period=1, billing_period_item_no=item,
                    update_single_period="no", budgets=changes)
        if digest(body) == pending:
            return changes
        for code in group:
            changes[code]["amount_gst"] = float(amount(first[code]["amount_gst"]))
        if digest(body) == pending:
            return changes
    raise APIError("Saved Lease rates do not match the approved update. PR will not repeat it.")


def verify_changed(after, changes, expected, before=None):
    # Explicit GST must match exactly. Only legacy net-only receipts allow truncation.
    originals = {row["id"]: row for row in before[2]} if before else {}
    checks = {}
    normalized = []
    for row in after[2]:
        code = row["posting_class_code"]
        if code not in changes:
            normalized.append(row)
            continue
        net = amount(changes[code]["amount_net"])
        period = row["billing_period"]
        if amount(row["amount_net"]) != net:
            raise APIError(f"Check {code} billing {period}. The approved net is not confirmed. "
                           "PR will not repeat this update.")
        actual = amount(row["amount_gst"])
        if before and row["id"] not in originals:
            raise APIError(f"Unexpected {code} budget row at billing {period}. Check Lease in Catch-e.")
        basis = amount(originals[row["id"]]["amount_gst"]) if before else actual
        if "amount_gst" in changes[code]:
            rounded = truncated = amount(changes[code]["amount_gst"])
        else:  # Recovery of pre-1.2.17 net-only receipts.
            rounded = expected_gst(net, basis)
            truncated = (net / 10).quantize(CENT, rounding=ROUND_DOWN) if basis else rounded
        if actual not in (rounded, truncated):
            observe("gst_check", code, net, rounded, actual, 1, period, "unexpected")
            raise APIError(f"Check {code} billing {period}. Catch-e returned GST of ${actual:.2f} "
                           f"on ${net:.2f} net. PR will not repeat this update.")
        key = (code, net, rounded, actual)
        summary = checks.setdefault(key, [0, period])
        summary[0] += 1
        normalized.append(row if actual == rounded else dict(row, amount_gst=rounded))
    for (code, net, rounded, actual), (count, period) in checks.items():
        outcome = "truncated" if rounded != actual else "matched"
        observe("gst_check", code, net, rounded, actual, count, period, outcome)
    dates, schedules, _, end = after
    if fingerprint((dates, schedules, normalized, end)) != expected:
        raise APIError("The saved Lease differs from the approved result. Check net amounts, GST and "
                       "unchanged budgets and schedules in Catch-e. PR will not repeat the update.")


def fingerprint(snapshot, changes=None):
    """Hash the relevant fields, including untouched classes, without storing raw schedules."""
    dates, schedules, budgets, end = snapshot
    saved = []
    for row in budgets:
        code = row["posting_class_code"]
        net, gst = amount(row["amount_net"]), amount(row["amount_gst"])
        if changes and code in changes:
            net = amount(changes[code]["amount_net"])
            gst = amount(changes[code].get("amount_gst", expected_gst(net, gst)))
        key = [str(row[k]) for k in ("id", "posting_class_id", "posting_class_code", "billing_period",
               "billing_period_item_no", "billing_date", "billing_type_flag", "payment_method", "status_flag")]
        saved.append(key + [str(net), str(gst)])
    payments = sorted([kind] + [str(row[k]) for k in ("contract_payment_structure_id", "payment_period_no",
                      "payment_period_item_no", "posting_class_id", "payment_date", "status_flag")]
                      + [str(amount(row["amount_net"])), str(amount(row["amount_gst"]))]
                      for kind, rows in schedules.items() for row in rows)
    return sha256(json.dumps([end, dates, payments, sorted(saved)]).encode()).hexdigest()
