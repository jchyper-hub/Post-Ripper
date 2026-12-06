"""Prepare and verify scoped updates to existing Lease budget pairs."""

import json
import os
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.request import Request

from catch_e_client import APIError, IdentityError
from catch_e_rate_limit import RateLimitWait
from contract_setup import known_status_account, money, record_id
from core_setup import BUDGET_FIELDS, Plan, fields, fingerprint, journal_path, record_result
from ecm_review import BUDGET_UPDATE_PATH, CONTRACT_FIELDS, capture_ecm_review, scoped_ecm_updates
from payment_setup import PaymentReader, cents, read_marker


def budget_snapshot(reader):
    target = reader.contract_id
    baseline = {"contract": fields(reader.entity("contract", target), CONTRACT_FIELDS), "billing": reader.billing(target),
                "budgets": {code: sorted((fields(row, BUDGET_FIELDS) for row in reader.budgets(target, code)),
                                         key=lambda row: str(row["id"])) for code in ("FIN", "MFEE", "INS", *reader.ECM_CLASSES)}}
    arrangements = reader.arrangements(target)
    baseline["arrangements"] = sorted(arrangements, key=lambda row: str(row["contract_payment_structure_id"]))
    baseline["schedules"] = {identifier: reader.schedule(identifier) for identifier in
                             map(lambda row: str(row["contract_payment_structure_id"]), arrangements)}
    return baseline


def row_at(snapshot, code, period, item):
    matches = [row for row in snapshot["budgets"][code] if (row["billing_period"], row["billing_period_item_no"]) == (period, item)]
    if len(matches) != 1 or matches[0]["status_flag"] != "pending":
        raise APIError("The nominated Lease budget row is missing, duplicated or already processed.")
    return matches[0]


def read_ecm_sources(reader, billing_dates_confirmed):
    target = reader.contract_id
    if not known_status_account(reader.profile):
        raise APIError("Lease budget proof requires the verified Live account.")
    contract = reader.entity("contract", target)
    quote_id = record_id(contract.get("quote_id"))
    if not quote_id:
        raise IdentityError("The contract lacks a verified linked quote.")
    quote = reader.entity("quote", quote_id)
    if any(not record_id(contract.get(key)) or record_id(quote.get(key)) != record_id(contract.get(key))
           for key in ("quote_id", "driver_id", "client_id")):
        raise IdentityError("The quote and contract identifiers disagree.")
    review = capture_ecm_review(reader, contract, quote)
    if not review["payrollVerified"] and not billing_dates_confirmed:
        raise APIError("Confirm the Lease billing dates against payroll before preparing an update.")
    return contract, quote, review


def reviewed_snapshot(reader, contract, quote, review):
    before = budget_snapshot(reader)
    if before["contract"] != fields(contract, CONTRACT_FIELDS):
        raise APIError("The contract changed while preparing the update.")
    # Recompute the review from the fresh sources before binding the request to its baseline.
    if capture_ecm_review(reader, contract, quote) != review:
        raise APIError("The ECM assessment changed while preparing the update.")
    return before


def make_ecm_plan(reader, before, update, date_source):
    period, item = update["period"], update["item"]
    row = row_at(before, "ECM", period, item)
    clearing = row_at(before, "ECMC", period, item)
    saved = tuple(map(Decimal, update["before"]))
    if (tuple(money(row[key]) for key in ("amount_net", "amount_gst")) != saved
            or tuple(money(clearing[key]) for key in ("amount_net", "amount_gst")) != tuple(-amount for amount in saved)
            or row["billing_date"] != update["billingDate"] or clearing["billing_date"] != update["billingDate"]):
        raise APIError("The saved ECM pair changed before approval.")
    net, gst = (float(cents(value)) for value in update["after"])
    payload = {"contract_id": reader.contract_id, "update_single_period": "yes", "billing_period": period, "billing_period_item_no": item,
               "budgets": {"ECM": {"amount_net": net, "amount_gst": gst},
                           "ECMC": {"amount_net": -net or 0, "amount_gst": -gst or 0}}}
    return Plan(reader.client_id, reader.profile.environment, reader.contract_id, "ecm", "POST", BUDGET_UPDATE_PATH, payload,
                fingerprint([before, update, date_source]))


def prepare_budget_update(reader, period, *, billing_dates_confirmed=False):
    contract, quote, review = read_ecm_sources(reader, billing_dates_confirmed)
    _, updates = scoped_ecm_updates(review, period, "period")
    if not updates:
        raise APIError("The nominated period has no eligible Lease budget change.")
    before = reviewed_snapshot(reader, contract, quote, review)
    return make_ecm_plan(reader, before, updates[0], review["dateSource"]), before, updates[0]


@dataclass(frozen=True)
class EcmBatch:
    scope: str
    targets: list
    updates: list
    plans: list
    before: dict
    quote_id: str
    date_source: str

    @property
    def approval(self):
        return fingerprint([self.scope, self.targets, [plan.approval for plan in self.plans]])

    def preview(self):
        first = self.plans[0]
        return {"scope": self.scope, "contractId": first.contract_id, "environment": first.environment,
                "account": first.client_id, "quoteId": self.quote_id, "dateSource": self.date_source,
                "first": self.targets[0], "last": self.targets[-1], "targetCount": len(self.targets),
                "requests": [{"date": update["billingDate"], "year": update["year"], "before": update["before"],
                              "method": plan.method, "path": plan.path, "body": plan.payload}
                             for update, plan in zip(self.updates, self.plans, strict=True)]}


def prepare_ecm_batch(reader, period, scope, *, billing_dates_confirmed=False):
    contract, quote, review = read_ecm_sources(reader, billing_dates_confirmed)
    targets, updates = scoped_ecm_updates(review, period, scope)
    if not updates:
        raise APIError("The saved ECM and clearing amounts already match this selection.")
    before = reviewed_snapshot(reader, contract, quote, review)
    plans = [make_ecm_plan(reader, before, update, review["dateSource"]) for update in updates]
    return EcmBatch(scope, targets, updates, plans, before, record_id(quote["quote_id"]), review["dateSource"])


def expected_snapshot(before, payload):
    expected = deepcopy(before)
    set_expected_pair(expected, payload)
    return snapshot_version(expected)


def set_expected_pair(expected, payload):
    for code, amounts in payload["budgets"].items():
        row = row_at(expected, code, payload["billing_period"], payload["billing_period_item_no"])
        row.update(amounts)


def snapshot_version(snapshot):
    # API money and JSON request money may use different numeric types or decimal scales.
    normalized = deepcopy(snapshot)
    normalized["contract"].pop("last_edit", None)
    for code in ("ECM", "ECMC"):
        for row in normalized["budgets"][code]:
            for key in ("amount_net", "amount_gst"):
                amount = money(row[key])
                row[key] = str(amount.normalize() if amount else 0) if amount is not None else None
    return fingerprint(normalized)


class EcmProofReader(PaymentReader):
    def send_ecm_once(self, plan):
        self.check_session()
        body = plan.payload
        if (not known_status_account(self.profile) or (plan.client_id, plan.environment, plan.contract_id)
                != (self.client_id, self.profile.environment, self.contract_id) or plan.operation != "ecm"
                or (plan.method, plan.path) != ("POST", BUDGET_UPDATE_PATH) or body.get("contract_id") != self.contract_id
                or body.get("update_single_period") != "yes" or set(body.get("budgets", {})) != set(self.ECM_CLASSES)
                or type(body.get("billing_period")) is not int or not 1 <= body["billing_period"] <= 999
                or type(body.get("billing_period_item_no")) is not int or not 1 <= body["billing_period_item_no"] <= 255
                or set(body) != {"contract_id", "update_single_period", "billing_period", "billing_period_item_no", "budgets"}):
            raise IdentityError("The ECM request does not match the nominated single-period update.")
        contribution, clearing = (body["budgets"][code] for code in self.ECM_CLASSES)
        if any(not isinstance(row, dict) or set(row) != {"amount_net", "amount_gst"} for row in (contribution, clearing)):
            raise APIError("The approved update must contain only the two Lease amounts per class.")
        for key in ("amount_net", "amount_gst"):
            if money(clearing[key]) != -cents(contribution[key]):
                raise APIError("Employee Contribution and ECM Clearing must offset exactly.")
        request = Request(self.BASE + plan.path, data=json.dumps(body).encode("utf-8"), method=plan.method,
                          headers={"Client-Id": self.client_id, "Authorization": "Bearer " + self.token,
                                   "Accept": "application/vnd.catch-e-api.v1+json", "Content-Type": "application/json",
                                   "Time-Zone": "Australia/Sydney"})
        try:
            with self.transport(self, request, timeout=35) as response:
                status = response.status
                return status if status == 201 else None
        except HTTPError as error:
            status = error.code
            error.close()
            if status == 401:
                self.close()
            raise APIError(f"Catch-e returned HTTP {status}. Reconcile the two Lease budget rows before any repeat.", status) from None
        except (URLError, OSError, HTTPException, RateLimitWait):
            raise APIError("Catch-e did not confirm the result. Reconcile the two Lease budget rows before any repeat.") from None


@contextmanager
def lease_budget_lock(directory, plan):
    import msvcrt

    directory.mkdir(parents=True, exist_ok=True)
    lock = journal_path(directory, plan, "ecm-lock").with_suffix(".lock")
    with lock.open("a+b") as stream:
        stream.seek(0)
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise APIError("Another Post Ripper process is checking or updating the Lease budgets.") from None
        try:
            yield
        finally:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)


def execute_budget_update(reader, plan, approval, before, marker):
    with lease_budget_lock(marker.parent, plan):
        if held_ecm_batch(marker.parent, plan):
            raise APIError("Reconcile the earlier Lease budget update before making another request.")
        return execute_single_period_proof(reader, plan, approval, before, marker)


def execute_single_period_proof(reader, plan, approval, before, marker):
    if approval != plan.approval or budget_snapshot(reader) != before:
        raise APIError("The fresh request or Lease budget differs from the approved review.")
    record = {"state": "pending", "period": plan.payload["billing_period"], "approval": approval,
              "before": snapshot_version(before), "expected": expected_snapshot(before, plan.payload)}
    marker.parent.mkdir(parents=True, exist_ok=True)
    try:
        with marker.open("x", encoding="utf-8") as stream:
            json.dump(record, stream)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError:
        raise APIError("A Lease budget proof is already recorded for this contract. Reconcile it before continuing.") from None
    try:
        status = reader.send_ecm_once(plan)
        if status != 201 or snapshot_version(budget_snapshot(reader)) != record["expected"]:
            raise APIError("Catch-e did not verify exactly the approved pair. Reconcile before any further update.")
    except APIError:
        record_result(marker, {**record, "state": "reconciliation_required"})
        raise
    record_result(marker, {**record, "state": "verified"})
    return record["period"]


def reconcile_budget_update(reader, marker, period):
    record = read_marker(marker)
    if not record or record.get("period") != period:
        raise APIError("The nominated period does not match a recorded Lease budget proof.")
    if snapshot_version(budget_snapshot(reader)) != record.get("expected"):
        raise APIError("The current state differs from the exact approved change. The attempt remains held.")
    record_result(marker, {**record, "state": "verified"})


def held_ecm_batch(directory, plan):
    record = read_marker(journal_path(directory, plan, "ecm-batch"))
    return record if record and record["state"] in ("pending", "reconciliation_required") else None


def verify_target_pair(reader, plan, snapshot):
    period, item = plan.payload["billing_period"], plan.payload["billing_period_item_no"]
    budgets = {code: [fields(row, BUDGET_FIELDS) for row in reader.budgets(plan.contract_id, code, period=period)]
               for code in reader.ECM_CLASSES}
    for code in reader.ECM_CLASSES:
        actual = row_at({"budgets": budgets}, code, period, item)
        expected = row_at(snapshot, code, period, item)
        amounts = ("amount_net", "amount_gst")
        if (any(actual[key] != expected[key] for key in BUDGET_FIELDS if key not in amounts)
                or any(money(actual[key]) != money(expected[key]) for key in amounts)):
            raise APIError(f"Catch-e did not match the expected Lease budget for period {period}.")


def execute_ecm_batch(reader, batch, approval, directory):
    if batch.approval != approval:
        raise APIError("Prepare a fresh Lease budget update before applying.")
    first = batch.plans[0]
    marker = journal_path(directory, first, "ecm-batch")
    with lease_budget_lock(directory, first):
        legacy = read_marker(journal_path(directory, first, "ecm"))
        if (legacy and legacy["state"] in ("pending", "reconciliation_required")) or held_ecm_batch(directory, first):
            raise APIError("Reconcile the earlier Lease budget update before making another request.")
        _, quote, review = read_ecm_sources(reader, batch.date_source == "Saved Lease billing dates")
        targets, updates = scoped_ecm_updates(review, batch.targets[0]["period"], batch.scope)
        if (targets, updates, record_id(quote["quote_id"]), review["dateSource"]) != (batch.targets, batch.updates,
                                                                                     batch.quote_id, batch.date_source):
            raise APIError("The ECM calculation or confirmed pay dates changed. Refresh and review the update again.")
        current = budget_snapshot(reader)
        if snapshot_version(current) != snapshot_version(batch.before):
            raise APIError("The saved Contract, Lease or Payments changed. Refresh and review the update again.")
        previous = read_marker(marker)
        if previous:
            record_result(journal_path(directory, first, "ecm-history-" + previous["approval"]), previous)

        verified = []
        for plan in batch.plans:
            verify_target_pair(reader, plan, current)
            before = snapshot_version(current)
            set_expected_pair(current, plan.payload)
            period = plan.payload["billing_period"]
            record = {"state": "pending", "approval": approval, "period": period, "verified": verified,
                      "before": before, "expected": snapshot_version(current)}
            record_result(marker, record)
            try:
                if reader.send_ecm_once(plan) != 201:
                    raise APIError(f"Catch-e did not confirm the write for period {period}.")
                verify_target_pair(reader, plan, current)
            except APIError as error:
                record_result(marker, {**record, "state": "reconciliation_required"})
                raise APIError(f"Period {period} needs reconciliation. {error}", error.status) from None
            verified = [*verified, period]
            record = {**record, "state": "verified", "verified": verified}
            record_result(marker, record)

        try:
            if snapshot_version(budget_snapshot(reader)) != record["expected"]:
                raise APIError("The complete saved budget differs from the approved result.")
        except APIError as error:
            record_result(marker, {**record, "state": "reconciliation_required"})
            raise APIError(f"Reconcile the complete Lease budget before further updates. {error}", error.status) from None
    return verified


def reconcile_ecm_batch(reader, directory):
    scope = Plan(reader.client_id, reader.profile.environment, reader.contract_id, "ecm", "", "", {}, "")
    marker = journal_path(directory, scope, "ecm-batch")
    if not held_ecm_batch(directory, scope):
        return None
    with lease_budget_lock(directory, scope):
        record = held_ecm_batch(directory, scope)
        if record is None:
            return None
        if snapshot_version(budget_snapshot(reader)) != record.get("expected"):
            raise APIError("The saved Lease budget does not match the expected read-back. The earlier attempt remains held.")
        verified = sorted({*record["verified"], record["period"]})
        record_result(marker, {**record, "state": "verified", "verified": verified})
        return verified
