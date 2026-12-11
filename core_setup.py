"""Scoped core setup transport, read-back, and operation journal."""

import hashlib
import json
import os
import re
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError, URLError
from urllib.request import Request

from catch_e_rate_limit import RateLimitWait
from catch_e_client import APIError, CatchEClient, IdentityError, identifier, invalid_number, strict_object
from contract_setup import (CYCLES, billing_coverage, calendar_date, integer, known_status_account, next_month, record_id,
                            registration_anniversary, valid_reference)


BASELINE_STATUSES = {"contract_status_id": "800000", "order_status_id": "800007"}
TARGET_STATUSES = {"contract_status_id": "800001", "order_status_id": "800008"}
CONTRACT_FIELDS = (
    "contract_id quote_id driver_id client_id company_id contract_status_id contract_sub_status_id order_status_id order_status "
    "term posting_map_id pay_cycle_id contract_start contract_end billing_deferred initial_billings periodic_billings "
    "billing_periods billing_common_day inertia_flag reg_no reg_renewal start_odometer start_odometer_date "
    "finance_ref finance_start finance_end finance_advance_arrears finance_pmt_first_date finance_due_day "
    "report_finance_payments_flag financier_id periods_deferred finance_pmt_initial finance_pmt_regular "
    "finance_pmt_final amount_financed quoted_residual adjusted_residual last_edit"
).split()
BILLING_FIELDS = ("billing_interval periodic_start_date payment_method initial_billings periodic_billings total_billings").split()
BUDGET_FIELDS = ("id contract_id posting_class_id posting_class_code billing_period billing_period_item_no "
                 "billing_type_flag billing_interval billing_date payment_method amount_net amount_gst status_flag").split()
BILLING_PATH = "/fm/contract/billing/edit"
INITIAL_BILLING_REQUIRED = "Complete initial Billing setup first. Use Review setup to save the linked quote's billing frequency."
BILLING_KEYS = {"contract_id", "posting_map_id", "term", "contract_start", "start_periodic",
                "billing_interval", "billing_deferred", "payment_method"}
BILLING_COUNT_KEYS = BILLING_KEYS | {"contract_end", "periodic_billings"}
# Filled only for a configuration verified by a controlled Catch-e proof.
PROVED_BILLING_COUNT = set()
BILLINGS_PATH = "/fm/contract/billings"
WARNINGS = ("valueNotSpecified", "billingDateNotAligned", "clientPayrollDateNotConfigured")
VEHICLE_KEYS = {"reg_renewal", "start_odometer_date"}
FINANCE_KEYS = {"finance_ref", "finance_start", "finance_advance_arrears", "finance_pmt_first_date", "finance_due_day"}
PREVIOUS_PROOF = {"billing": "status", "billing_count": "billing", "vehicle": "billing", "finance": "vehicle"}
CORE_STEPS = {"status": "Contract and order status", "billing": "Initial billing", "vehicle": "Vehicle dates", "finance": "Finance fields"}
BEFORE_LEASE = ("status", "billing")
AFTER_LEASE = ("vehicle", "finance")
LEASE_REFRESH_FIELDS = {"last_edit", "finance_pmt_initial", "finance_pmt_regular", "finance_pmt_final",
                        "amount_financed", "quoted_residual", "adjusted_residual"}


def fingerprint(value):
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def fields(record, keys):
    return {key: record.get(key) for key in keys}


def unset(value):
    return value in (None, "", "0000-00-00")


def initial_billing_draft(contract, billing):
    return all(unset(value) for value in (contract.get("contract_start"), contract.get("contract_end"),
                                          billing.get("periodic_start_date")))


@dataclass(frozen=True)
class Snapshot:
    contract: dict
    billing: dict
    pay_cycle_id: str
    pay_cycle_code: str
    budgets: dict
    final_billing_date: str | None = None

    @property
    def coverage(self):
        return billing_coverage(self.billing["periodic_start_date"], self.contract["contract_end"],
                                self.pay_cycle_code, self.billing["periodic_billings"], self.final_billing_date)

    @property
    def version(self):
        return fingerprint([self.contract, self.billing, self.pay_cycle_id, self.pay_cycle_code, self.budgets])

    @property
    def lease_binding(self):
        contract = {key: value for key, value in self.contract.items() if key not in LEASE_REFRESH_FIELDS}
        return fingerprint([contract, self.billing, self.pay_cycle_id, self.pay_cycle_code])


@dataclass(frozen=True)
class Plan:
    client_id: str
    environment: str
    contract_id: str
    operation: str
    method: str
    path: str
    payload: dict
    source_version: str

    @property
    def approval(self):
        return fingerprint([self.client_id, self.environment, self.contract_id, self.operation,
                            self.method, self.path, self.payload, self.source_version])


class ProofReader(CatchEClient):
    def __init__(self, profile, contract_id=None, **options):
        super().__init__(profile, **options)
        self.contract_id = identifier(contract_id) if contract_id is not None else None

    def select_contract(self, contract_id):
        self.contract_id = identifier(contract_id)

    def allows_request(self, method, path, form=None):
        billing_entries = f"{BILLINGS_PATH}?contract_id={self.contract_id}&page_size=25&page=1"
        return super().allows_request(method, path, form) or (method == "GET" and form is None and path == billing_entries)

    def capture(self):
        contract_id = identifier(self.contract_id)
        first = self.entity("contract", contract_id)
        contract = fields(first, CONTRACT_FIELDS)
        driver_id, client_id, quote_id = (record_id(contract[key]) for key in ("driver_id", "client_id", "quote_id"))
        if not all((driver_id, client_id, quote_id)):
            raise IdentityError("The contract lacks a verifiable driver, employer or quote link.")
        driver = self.entity("driver", driver_id)
        quote = self.entity("quote", quote_id)
        if (record_id(driver.get("client_id")) != client_id or record_id(quote.get("client_id")) != client_id
                or record_id(quote.get("driver_id")) != driver_id):
            raise IdentityError("The contract, driver and quote links disagree.")
        cycle_id = record_id(quote.get("pay_cycle_id"))
        if cycle_id is None:
            raise APIError("The linked quote's billing cycle ID is unavailable.")
        cycle = self.entity("pay_cycle", cycle_id)
        code = cycle.get("pay_cycle_code")
        if not isinstance(code, str) or code not in CYCLES or cycle.get("billing_flag") != "yes":
            raise APIError("The linked quote does not have a verified billing pay cycle.")
        billing = self.billing(contract_id)
        if billing.get("billing_started_flag", billing.get("billing_started")) != "no" or billing.get("previous_period") != 0:
            raise APIError("Initial proof requires an explicitly unbilled contract with no previous billing period.")
        if self.arrangements(contract_id):
            raise APIError("Payment arrangements exist on this contract. Reconcile them before the controlled proof.")
        bills = self._collection(BILLINGS_PATH, ("fm_billings", "billings", "contract_billings", "fm_contract_billings"),
                                 {"contract_id": contract_id}, ("billing_id",), 1)
        if bills:
            raise APIError("Billing entries exist on this contract. Reconcile them before the controlled proof.")
        structure = billing.get("billing_structure")
        if not isinstance(structure, dict):
            raise APIError("The billing structure could not be verified.")
        budgets = {}
        for code_name in self.PAYMENT_CLASSES:
            rows = [fields(row, BUDGET_FIELDS) for row in self.budgets(contract_id, code_name)]
            budgets[code_name] = sorted(rows, key=lambda row: str(row["id"]))
        if fields(self.entity("contract", contract_id), CONTRACT_FIELDS) != contract:
            raise APIError("The contract changed while checking the Live record. Prepare a fresh preview.")
        summary = billing.get("rental_billing_summary")
        final = summary.get("final") if isinstance(summary, dict) else None
        final_date = final.get("billing_date") if isinstance(final, dict) else None
        return Snapshot(contract, fields(structure, BILLING_FIELDS), cycle_id, code, budgets,
                        final_date if calendar_date(final_date) else None)

    def send_once(self, plan):
        self.check_session()
        current_scope = (self.client_id, self.profile.environment, self.contract_id)
        if not known_status_account(self.profile) or current_scope != (plan.client_id, plan.environment, plan.contract_id):
            raise IdentityError("The approved operation does not match the verified Live account and selected contract.")
        patch_body = {"status": plan.payload == TARGET_STATUSES,
                      "vehicle": set(plan.payload) == VEHICLE_KEYS,
                      "finance": set(plan.payload) in (FINANCE_KEYS, FINANCE_KEYS | {"report_finance_payments_flag"})}
        contract_patch = (plan.method == "PATCH" and plan.path == f"/fm/contracts/{self.contract_id}"
                          and patch_body.get(plan.operation, False))
        keys = {"billing": BILLING_KEYS, "billing_count": BILLING_COUNT_KEYS}
        billing = (plan.operation in keys and plan.method == "POST" and plan.path == BILLING_PATH
                   and set(plan.payload) == keys[plan.operation] and plan.payload.get("contract_id") == self.contract_id
                   and plan.payload.get("payment_method") == "eft" and plan.payload.get("billing_deferred") == 0)
        if not (contract_patch or billing):
            raise APIError("The approved operation is outside the Stage 4 proof scope.")
        request = Request(self.BASE + plan.path, data=json.dumps(plan.payload).encode("utf-8"), method=plan.method,
                          headers={"Client-Id": self.client_id, "Authorization": "Bearer " + self.token,
                                   "Accept": "application/vnd.catch-e-api.v1+json", "Content-Type": "application/json",
                                   "Time-Zone": "Australia/Sydney"})
        try:
            with self.transport(self, request, timeout=35) as response:
                raw = response.read(self.MAX_RESPONSE + 1)
                content_type = response.headers.get_content_type()
                response_status = response.status
        except HTTPError as error:
            status_code = error.code
            with error:
                try:
                    raw = error.read(16384)
                except (OSError, TimeoutError):
                    raw = b""
            if status_code == 401:
                self.close()
            codes = [code for code in WARNINGS if re.search(rb"\b" + code.encode() + rb"\b", raw)]
            suffix = " (" + ", ".join(codes) + ")" if codes else ""
            raise APIError(f"Catch-e returned HTTP {status_code}{suffix}. Verify the record before any repeat.", status_code) from None
        except (URLError, OSError, TimeoutError):
            raise APIError("The write outcome is uncertain because Catch-e did not return a complete response.") from None
        if (response_status != (200 if contract_patch else 201) or len(raw) > self.MAX_RESPONSE
                or (content_type != "application/json" and not content_type.endswith("+json"))):
            raise APIError("The write returned an unexpected response. Verify the record before any repeat.")
        try:
            document = json.loads(raw, object_pairs_hook=strict_object, parse_constant=invalid_number)
        except (ValueError, UnicodeError):
            raise APIError("The write returned an unreadable response. Verify the record before any repeat.") from None
        if not isinstance(document, dict) or document.get("error") or document.get("success") is False:
            raise APIError("The write response was ambiguous. Verify the record before any repeat.")
        if contract_patch and record_id(document.get("contract_id")) != self.contract_id:
            raise IdentityError("The PATCH receipt could not be tied to the selected contract.")
        if billing and document.get("result") != "OK":
            raise APIError("Billing Edit did not return the documented success result.")
        return response_status


def make_plan(reader, before, operation, *, settlement=None, first_billing=None, finance_reference=None):
    if not reader.verified or not known_status_account(reader.profile):
        raise APIError("The selected account has no verified Stage 4 status mapping.")
    c = before.contract
    if record_id(c.get("contract_id")) != reader.contract_id:
        raise IdentityError("The proof source belongs to another contract.")
    if operation in ("status", "billing"):
        if not initial_billing_draft(c, before.billing):
            raise APIError("The contract already has setup dates. Select a fresh unbilled proof record.")
    elif operation in ("vehicle", "finance"):
        settlement = calendar_date(c["contract_start"])
        if settlement is None or settlement.year == 9999 or not calendar_date(before.billing["periodic_start_date"]):
            raise APIError("Read back the approved billing setup before preparing Vehicle or Finance.")
    if operation == "status":
        if fields(c, BASELINE_STATUSES) != BASELINE_STATUSES:
            raise APIError("Current status IDs differ from the verified pre-setup pair. Review the record before changing it.")
        method, path, payload = "PATCH", f"/fm/contracts/{reader.contract_id}", TARGET_STATUSES.copy()
    elif operation == "billing":
        if fields(c, TARGET_STATUSES) != TARGET_STATUSES:
            raise APIError("Read back Active and Settled successfully before preparing Billing Edit.")
        if not calendar_date(settlement) or not calendar_date(first_billing):
            raise APIError("Both approved billing dates must be valid ISO dates.")
        if integer(c["term"], 1) is None or record_id(c["posting_map_id"]) is None:
            raise APIError("The existing term or posting map cannot be preserved.")
        method, path = "POST", BILLING_PATH
        payload = {"contract_id": reader.contract_id, "term": c["term"], "posting_map_id": c["posting_map_id"],
                   "contract_start": settlement, "start_periodic": first_billing, "billing_interval": before.pay_cycle_code,
                   "billing_deferred": 0, "payment_method": "eft"}
    elif operation == "billing_count":
        check = before.coverage
        if (not check or check["state"] != "adjustment" or check["count"] != check["savedCount"] + 1
                or fields(c, TARGET_STATUSES) != TARGET_STATUSES or c["pay_cycle_id"] != before.pay_cycle_id
                or before.billing["billing_interval"] != "fortnightly" or before.billing["payment_method"] != "eft"
                or c["billing_deferred"] != 0 or before.billing["initial_billings"] != 0
                or before.billing["total_billings"] != check["savedCount"]
                or not calendar_date(c["contract_start"]) or integer(c["term"], 1) is None or not record_id(c["posting_map_id"])):
            raise APIError("Billing count correction requires a verified, unstarted fortnightly EFT setup with one missing invoice.")
        method, path = "POST", BILLING_PATH
        payload = {**fields(c, ("contract_id", "posting_map_id", "term", "contract_start", "contract_end", "billing_deferred")),
                   "contract_id": reader.contract_id,
                   "start_periodic": check["first"], "billing_interval": "fortnightly", "payment_method": "eft",
                   "periodic_billings": check["count"]}
    elif operation == "vehicle":
        method, path = "PATCH", f"/fm/contracts/{reader.contract_id}"
        payload = {"reg_renewal": registration_anniversary(settlement).isoformat(), "start_odometer_date": settlement.isoformat()}
    elif operation == "finance":
        if not isinstance(finance_reference, str) or not valid_reference(finance_reference):
            raise APIError("The approved finance reference is missing or invalid.")
        method, path = "PATCH", f"/fm/contracts/{reader.contract_id}"
        payload = {"finance_ref": finance_reference, "finance_start": settlement.isoformat(),
                   "finance_advance_arrears": "arrears", "finance_pmt_first_date": next_month(settlement, 20).isoformat(),
                   "finance_due_day": 20}
        if c["report_finance_payments_flag"] != "yes":
            payload["report_finance_payments_flag"] = "yes"
    else:
        raise APIError("Unknown Stage 4 operation.")
    return Plan(reader.client_id, reader.profile.environment, reader.contract_id, operation,
                method, path, payload, before.version)


def verify_outcome(plan, before, after):
    allowed = {"last_edit"}
    if (before.pay_cycle_id, before.pay_cycle_code) != (after.pay_cycle_id, after.pay_cycle_code):
        raise APIError("The linked quote's pay cycle changed during setup.")
    if plan.operation == "status":
        allowed.update(TARGET_STATUSES)
        if fields(after.contract, TARGET_STATUSES) != TARGET_STATUSES:
            raise APIError("The approved Active and Settled statuses were not both returned.")
        if before.billing != after.billing or before.budgets != after.budgets:
            raise APIError("The status change altered billing data or budgets. Stop for reconciliation.")
    elif plan.operation in ("billing", "billing_count"):
        allowed.update(("contract_start", "contract_end", "billing_deferred", "initial_billings", "periodic_billings",
                        "billing_periods", "billing_common_day", "pay_cycle_id", "finance_end"))
        expected_contract = {"contract_start": plan.payload["contract_start"], "billing_deferred": 0,
                             "pay_cycle_id": before.pay_cycle_id}
        expected_billing = {"periodic_start_date": plan.payload["start_periodic"],
                            "billing_interval": before.pay_cycle_code, "payment_method": "eft"}
        if fields(after.contract, expected_contract) != expected_contract or fields(after.billing, expected_billing) != expected_billing:
            raise APIError("Billing Edit did not return all of the approved dates, interval, deferral and EFT settings.")
        end = calendar_date(after.contract["contract_end"])
        if end is None or end <= calendar_date(plan.payload["contract_start"]):
            raise APIError("Billing Edit did not produce a usable native Contract End.")
        if integer(after.billing["initial_billings"]) is None or integer(after.billing["periodic_billings"], 1) is None:
            raise APIError("Billing Edit did not produce usable native billing counts.")
        if not all(any(row["billing_type_flag"] == "periodic" for row in rows) for rows in after.budgets.values()):
            raise APIError("The expected Finance and Management Fee periodic billing budgets could not be verified.")
        if plan.operation == "billing_count":
            verify_billing_count(plan, after)
            if after.contract["finance_end"] != before.contract["finance_end"]:
                raise APIError("The billing correction changed Finance End. Reconcile the result before continuing.")
    else:
        allowed.update(plan.payload)
        if plan.operation == "finance":
            allowed.add("finance_end")
        if fields(after.contract, plan.payload) != plan.payload:
            raise APIError("Catch-e did not return every approved field on read-back.")
        if before.billing != after.billing or before.budgets != after.budgets:
            raise APIError("The field update altered billing or budgets. Stop for reconciliation.")
    changed = [key for key in before.contract if before.contract[key] != after.contract[key] and key not in allowed]
    if changed:
        raise APIError("Unexpected contract changes require review: " + ", ".join(changed) + ".")


def verify_billing_count(plan, snapshot):
    check = snapshot.coverage
    count = plan.payload["periodic_billings"]
    contract_values = fields(plan.payload, ("contract_id", "posting_map_id", "term", "contract_start", "contract_end",
                                           "billing_deferred"))
    expected_contract = {**contract_values, **TARGET_STATUSES, "pay_cycle_id": snapshot.pay_cycle_id, "billing_periods": count}
    expected_billing = {"periodic_start_date": plan.payload["start_periodic"], "billing_interval": "fortnightly",
                        "payment_method": "eft", "initial_billings": 0, "periodic_billings": count, "total_billings": count}
    if (not check or check["state"] != "verified" or check["count"] != count
            or fields(snapshot.contract, expected_contract) != expected_contract
            or fields(snapshot.billing, expected_billing) != expected_billing):
        raise APIError("Catch-e did not return the approved count, final invoice and unchanged lease end.")
    first = calendar_date(check["first"])
    dates = {period: (first + timedelta(days=(period - 1) * 14)).isoformat() for period in range(1, count + 1)}
    for code, rows in snapshot.budgets.items():
        if (len(rows) != count or any(row["billing_type_flag"] != "periodic" for row in rows)
                or {row["billing_period"]: row["billing_date"] for row in rows} != dates):
            raise APIError(f"The regenerated {code} billing budget dates could not be verified.")


def journal_path(directory, plan, operation=None):
    # One file per account, record and operation blocks duplicate transport across processes.
    return directory / (fingerprint([plan.environment, plan.client_id, plan.contract_id, operation or plan.operation]) + ".json")


def record_result(path, result):
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(result, stream)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def core_marker(directory, plan, operation):
    try:
        prior = json.loads(journal_path(directory, plan, operation).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}
    return prior if isinstance(prior, dict) and prior.get("state") == "verified" else {}


def billing_marker(directory, plan):
    initial = core_marker(directory, plan, "billing")
    if not journal_path(directory, plan, "billing_count").exists():
        return initial
    correction = core_marker(directory, plan, "billing_count")
    return correction if initial and correction.get("before") == initial.get("after") else {}


def preview_billing_count(reader, before, directory):
    if not in_billing_count_scope(before):
        raise APIError("The billing count correction is outside the supported fortnightly EFT configuration.")
    plan = make_plan(reader, before, "billing_count")
    if core_marker(directory, plan, "billing").get("after") != before.version:
        raise APIError("The current snapshot must match Post Ripper's verified initial Billing Edit.")
    if any(journal_path(directory, plan, step).exists() for step in ("billing_count", *AFTER_LEASE)):
        raise APIError("A later setup step is already recorded. Reconcile it before changing Billing.")
    return plan


def in_billing_count_scope(snapshot):
    return (snapshot.pay_cycle_code, integer(snapshot.contract["term"], 1),
            record_id(snapshot.contract["posting_map_id"])) in PROVED_BILLING_COUNT


def execute(reader, plan, before, approved, directory, *, after_lease=False):
    if approved != plan.approval or plan.source_version != before.version:
        raise APIError("The current Live preview does not match the approved operation.")
    directory.mkdir(parents=True, exist_ok=True)
    if plan.operation == "billing_count" and preview_billing_count(reader, before, directory) != plan:
        raise APIError("The billing correction does not match the verified schedule.")
    previous = PREVIOUS_PROOF.get(plan.operation)
    if previous:
        prior_result = billing_marker(directory, plan) if plan.operation == "vehicle" else core_marker(directory, plan, previous)
        key, version = ("leaseBinding", before.lease_binding) if after_lease and plan.operation == "vehicle" else ("after", before.version)
        if prior_result.get(key) != version:
            raise APIError(f"The {previous} proof has no verified read-back matching this baseline.")
    path = journal_path(directory, plan)
    record = {"environment": plan.environment, "contractId": plan.contract_id, "operation": plan.operation,
              "approval": approved, "before": before.version, "at": datetime.now(timezone.utc).isoformat(), "state": "pending"}
    if after_lease:
        record["beforeLeaseBinding"] = before.lease_binding
    try:
        with path.open("x", encoding="utf-8") as stream:
            json.dump(record, stream)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError:
        raise APIError("This operation already has a Stage 4 journal entry. Reconcile it before continuing.") from None
    try:
        try:
            record["httpStatus"] = reader.send_once(plan)
        except RateLimitWait:
            path.unlink()
            raise
        except APIError:
            if reader.verified:
                try:
                    record["after"] = reader.capture().version
                except APIError:
                    pass
            raise
        after = reader.capture()
        record["after"] = after.version
        verify_outcome(plan, before, after)
        if plan.operation in ("billing", "billing_count"):
            record["leaseBinding"] = after.lease_binding
    except APIError as error:
        record_result(path, {**record, "state": "reconciliation_required", "httpStatus": error.status or record.get("httpStatus")})
        raise
    record_result(path, {**record, "state": "verified"})
    return after


def preview_core(reader, before, inputs, directory, *, guided=False):
    """Prepare exact requests from the approved inputs; derive actual state only by read-back."""
    options = {"settlement": inputs["settlementDate"], "first_billing": inputs["billingDate"],
               "finance_reference": inputs["financeReference"]}
    scope = Plan(reader.client_id, reader.profile.environment, reader.contract_id, "status", "", "", {}, before.version)
    initial_billing = core_marker(directory, scope, "billing") if guided else {}
    recorded_billing = billing_marker(directory, scope) if guided else {}
    if (recorded_billing.get("leaseBinding") == before.lease_binding
            and core_marker(directory, scope, "status").get("after") == initial_billing.get("before")
            and not any(journal_path(directory, scope, step).exists() for step in AFTER_LEASE)):
        if (options["settlement"], options["first_billing"]) != (before.contract["contract_start"], before.billing["periodic_start_date"]):
            raise APIError("Keep the verified settlement and first billing dates to resume after Lease Overridden.")
        plans = [make_plan(reader, before, step, **options) for step in AFTER_LEASE]
        result = {"target": reader.contract_id, "version": before.version, "options": options,
                "payloads": {plan.operation: plan.payload for plan in plans}, "leaseBinding": before.lease_binding,
                "resumeSnapshot": before}
        if before.pay_cycle_code == "fortnightly":
            check = before.coverage
            if check and check["state"] == "adjustment":
                if not in_billing_count_scope(before):
                    raise APIError("Billing count correction for this configuration still needs a controlled Catch-e proof.")
                result["billingCorrection"] = preview_billing_count(reader, before, directory)
                result["billingCheck"] = check
            elif not check or check["state"] != "verified":
                raise APIError("Verify the final periodic billing in Catch-e before continuing.")
        return result
    status_saved = core_marker(directory, scope, "status").get("after") == before.version
    for operation in CORE_STEPS:
        if operation == "status" and status_saved:
            continue
        if journal_path(directory, scope, operation).exists():
            raise APIError("A previous core setup attempt is recorded for this contract. Reconcile it before using Apply again.")
    status = None if status_saved else make_plan(reader, before, "status")
    approved_status = before if status_saved else replace(before, contract={**before.contract, **status.payload})
    billing = make_plan(reader, approved_status, "billing", **options)
    approved_dates = replace(approved_status, contract={**approved_status.contract, "contract_start": options["settlement"]},
                             billing={**approved_status.billing, "periodic_start_date": options["first_billing"]})
    vehicle = make_plan(reader, approved_dates, "vehicle", **options)
    finance = make_plan(reader, approved_dates, "finance", **options)
    return {"target": reader.contract_id, "version": before.version, "options": options,
            "payloads": {plan.operation: plan.payload for plan in (status, billing, vehicle, finance) if plan is not None}}


def capture_core_before_apply(reader):
    try:
        return reader.capture()
    except APIError as error:
        if error.status == 429:
            raise RateLimitWait(0) from error
        raise


def apply_core(reader, reviewed, directory, *, steps=tuple(CORE_STEPS), after_lease=False):
    """Run each pre-approved operation once, yielding only independently verified results."""
    current = capture_core_before_apply(reader)
    matches = current.lease_binding == reviewed.get("leaseBinding") if after_lease else current.version == reviewed["version"]
    scope = Plan(reader.client_id, reader.profile.environment, reader.contract_id, "status", "", "", {}, current.version)
    completed = []
    previous_version = reviewed["version"]
    for operation in steps:
        marker = core_marker(directory, scope, operation)
        if not marker:
            break
        if not completed and after_lease:
            approved_baseline = marker.get("beforeLeaseBinding") == reviewed.get("leaseBinding")
        elif operation not in reviewed["payloads"]:
            approved_baseline = marker.get("after") == previous_version
        else:
            approved_baseline = marker.get("before") == previous_version
        if not approved_baseline:
            raise APIError("A completed core step does not match the approved setup.")
        completed.append(operation)
        previous_version = marker.get("after")
    if completed:
        matches = core_marker(directory, scope, completed[-1]).get("after") == current.version
    if reader.contract_id != reviewed["target"] or not matches:
        raise APIError("The Catch-e record changed after review. Reload the contract and prepare a fresh review.")
    if after_lease and current.pay_cycle_code == "fortnightly":
        check = current.coverage
        if not check or check["state"] != "verified":
            raise APIError("Verify the final periodic billing before continuing after Lease Overridden.")
    for operation in steps:
        if operation in completed:
            yield operation, current
            continue
        plan = make_plan(reader, current, operation, **reviewed["options"])
        if plan.payload != reviewed["payloads"][operation]:
            raise APIError(f"The required {CORE_STEPS[operation].lower()} changes differ from the reviewed values.")
        current = execute(reader, plan, current, plan.approval, directory, after_lease=after_lease)
        yield operation, current
