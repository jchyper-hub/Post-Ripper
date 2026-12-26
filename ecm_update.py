"""Approved, paired ECM changes after settlement. Only hashes and cursors persist."""
from decimal import Decimal

import ecm
import variance
from catch_e_client import APIError, NotSent
from fields import TARGET_STATUSES, money
from run_log import observe

ROUTE = "/fm/contract/budgets/update"


def changes_for(plan, target):
    changes = []
    next_period = 1
    for row in plan["rows"]:
        if Decimal(row["recovery"]):
            raise APIError("March recovery needs manual review. April attribution has not been confirmed.")
        if row["first"] != next_period or row["last"] < next_period:
            raise APIError("ECM does not cover consecutive billings.")
        net, gst, gross = map(Decimal, row["contribution"])
        if net <= 0 or gst < 0 or net + gst != gross:
            raise APIError("Review the ECM net and GST split.")
        pair = {"ECM": dict(amount_net=float(net), amount_gst=float(gst)),
                "ECMC": dict(amount_net=float(-net), amount_gst=float(-gst) or 0)}
        if not changes or changes[-1]["budgets"] != pair:
            changes.append(dict(contract_id=target, billing_period=next_period, billing_period_item_no=1,
                                update_single_period="no", budgets=pair))
        next_period = row["last"] + 1
    if not changes or next_period != plan["count"] + 1:
        raise APIError("ECM does not cover the entire Lease.")
    return changes


def baseline(snapshot, applied):
    """Verify both sides of each rate, then hash the Lease with only ECM amounts zeroed."""
    dates, _, rows, end = snapshot
    expected = {}
    for change in applied:
        expected[change["billing_period"]] = change["budgets"]
    pair = {}
    for period in range(1, len(dates) + 1):
        pair = expected.get(period, pair)
        expected[period] = pair
    seen = set()
    normalized = []
    for row in rows:
        code = row["posting_class_code"]
        if code not in ("ECM", "ECMC"):
            normalized.append(row)
            continue
        period = row["billing_period"]
        if (type(period) is not int or period not in dates or (code, period) in seen
                or row["billing_date"] != dates[period] or row["billing_period_item_no"] != 1
                or row["billing_type_flag"] != "periodic" or row["status_flag"] != "pending"):
            raise APIError("Review the pending ECM and ECM Clearing rows and dates in Lease.")
        seen.add((code, period))
        values = expected[period].get(code, {})
        for field in ("amount_net", "amount_gst"):
            if variance.amount(row[field]) != variance.amount(values.get(field, 0)):
                raise APIError(f"{code} billing {period} differs from the expected net or GST. "
                               "Check Lease in Catch-e. No automatic retry.")
        normalized.append(dict(row, amount_net=0, amount_gst=0))
    if len(seen) != 2 * len(dates):
        raise APIError("Each billing needs one pending ECM and ECM Clearing row. Check Lease in Catch-e.")
    return variance.fingerprint((dates, {}, normalized, end))


def read_lease(job, contract):
    if any(str(contract.get(k)) != v for k, v in TARGET_STATUSES.items()):
        raise APIError("Contract status changed. Check Catch-e before applying ECM.")
    return variance.capture(job.api, contract, job.billing_body, {}, job.payroll_data)


def project_current(job, contract, snapshot):
    quote = job.api.entity("quote", str(contract["quote_id"]))
    if any(str(quote.get(k)) != str(contract[k]) for k in ("driver_id", "client_id")) or ecm.eligibility(contract, quote):
        raise APIError("The linked quote or FBT treatment changed. Review ECM in Catch-e.")
    return ecm.calculate(job.api, contract, snapshot[0], snapshot[2], snapshot[3], job.billing_body["billing_interval"])


def check_baseline(snapshot, changes, state):
    if baseline(snapshot, changes) != state["baseline"]:
        raise APIError("The Lease calendar, another budget or GST changed. Check Catch-e before continuing.")


def apply(job, contract, snapshot, digest):
    state = job.receipts.get("ecm")
    if state:
        job.phase = "lease"
        snapshot = read_lease(job, contract)
        job.ecm = project_current(job, contract, snapshot)
    plan = job.ecm
    changes = changes_for(plan, job.target)
    signature = digest([job.billing_key, contract["client_id"], contract["driver_id"], plan])
    if not state:
        state = dict(baseline=baseline(snapshot, []), signature=signature, verified=0, pending=False)
        job.phase = "lease"
        job.save("ecm", state)
    elif state["signature"] != signature:
        raise APIError("The ECM calculation changed since the last review. Check the saved Lease before continuing.")

    completed = state["verified"] + int(state["pending"])
    check_baseline(snapshot, changes[:completed], state)
    if state["pending"]:
        # Only an exact read-back can resolve an interrupted or uncertain write.
        state.update(verified=completed, pending=False)
        job.save("ecm", state)
    observe("ecm_preview", plan.copy())
    if completed < len(changes):
        review = dict(approval=True, ecm=plan, target=job.target, completed=completed,
                      periods=[c["billing_period"] for c in changes[completed:]])
        observe("popup")
        try:
            accepted = job.confirm and job.confirm(review) is True
        finally:
            observe("resume", False)
        if not accepted:
            observe("decision", "ecm", "paused", "waiting for approval")
            return False

        current = job.contract()
        refreshed = read_lease(job, current)
        if project_current(job, current, refreshed) != plan:
            raise APIError("ECM changed during review. No further updates were sent.")
        check_baseline(refreshed, changes[:completed], state)
        observe("decision", "ecm", "approved", "paired selected and future periods")

    for i in range(completed, len(changes)):
        change = changes[i]
        job.progress({"stage": job.stage, "ecmProgress": f"Applying ECM {i+1} of {len(changes)} from billing {change['billing_period']}…"})
        state["pending"] = True
        job.save("ecm", state)
        try:
            job.api._request("POST", ROUTE, change)
        except APIError as error:
            if isinstance(error, NotSent) or error.status in (400, 401, 403, 404, 405, 422, 429):
                state["pending"] = False
                job.save("ecm", state)
                raise
            # A timeout may follow a successful save. Never replay it.
        job.progress({"stage": job.stage, "ecmProgress": f"Checking all Lease budgets after update {i+1} of {len(changes)}…"})
        if i == len(changes) - 1:
            actual = read_lease(job, job.contract())
        else:
            actual = (snapshot[0], {}, job.api.lease_budgets(job.target), snapshot[3])
        check_baseline(actual, changes[:i+1], state)
        state.update(verified=i+1, pending=False)
        job.save("ecm", state)
        observe("decision", f"ecm_period_{change['billing_period']}", "verified", "all Lease rows, net and GST")

    if not plan.get("operating"):
        fbt = job.api.contract_fbt(job.target, ecm.ending(job.start_date))
        plan["notes"] = list(plan["notes"])
        for key, label in (("budget_fringe_benefit", "Budget"), ("actual_fringe_benefit", "Actual")):
            value = money(fbt.get(key))
            text = "unavailable" if value is None else f"${ecm.cents(value):,.2f}"
            if value is not None and ecm.cents(value) > 0:
                plan["reviewFbt"] = True
            observe("decision", key, text, "first FBT year after ECM")
            plan["notes"].append(f"{label} fringe benefit for the first FBT year after saving: {text}.")
    plan["applied"] = True
    plan["updates"] = len(changes)
    observe("decision", "ecm", "verified", f"{len(changes)} paired changes")
    return True
