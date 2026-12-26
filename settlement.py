"""One contract at a time. Keep protected recovery details with atomic operation receipts."""
from contextlib import contextmanager
from datetime import date
from hashlib import sha256
import json
import msvcrt
import os
from tempfile import NamedTemporaryFile

import ecm
import recovery
from recovery import INDEPENDENT, PAYMENT_STAGES
import ecm_update
import variance
from app_settings import known_status_account
from run_log import observe
from billing_count import check_schedule
from catch_e_client import APIError, IdentityError, NotSent
from catch_e_rate_limit import cooldown_progress
from fields import (BASELINE_STATUSES, TARGET_STATUSES, finance_fields,
                    fuel_entry, payment_entry, record_id, roadside_entry, unset, valid_reference, vehicle_entry)


def digest(value):
    return sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def matches(row, values):
    return all(str(row.get(k)) == str(v) for k, v in values.items())


def duplicate_reference(error):
    return error.status == 422 and error.diagnostic.get("duplicate_reference") is True


class Settlement:
    def __init__(self, api, inputs, directory):
        self.api = api
        self.inputs = inputs
        self.target = inputs["contractId"]
        self.start_date = date.fromisoformat(inputs["settlement"])
        self.path = directory / "entries" / (digest([api.profile.environment, api.client_id, self.target]) + ".json")
        self.stage = "Contract"
        self.phase = "start"
        self.lease_reason = ""
        self.receipts = {}
        self.quote = None
        self.ecm = None
        self.payroll_data = {}
        self.progress = lambda message: None
        self.skipped = []
        self.acknowledge = None
        self.protected = self.restore = self.retry_stage = None
        self.payroll_ready = False
        self.keep_recovery = False

    def step(self, name):
        self.stage = name
        observe("stage", name)
        self.progress(name)

    @contextmanager
    def stage_action(self, name, after):
        """Continue only after the operator has acknowledged this specific failure."""
        self.step(name)
        try:
            yield
        except (APIError, KeyError, TypeError, AttributeError, ValueError, ArithmeticError) as exc:
            if (not self.acknowledge or isinstance(exc, IdentityError)
                    or not self.api.verified or getattr(exc, "status", None) in (401, 429)):
                raise
            failure = self.acknowledge(self, exc, after)
            if failure is None:
                raise
            self.skipped.append(failure)
            self.persist()
            self.api.check_session()

    def failed(self, name):
        return any(f["stage"] == name for f in self.skipped)

    @contextmanager
    def exclusive(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.with_suffix(".lock").open("a+b") as lock:
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise APIError("This contract is already being processed in another window.") from None
            data = {}
            if self.path.exists():
                try:
                    data = json.loads(self.path.read_text())
                    if not isinstance(data, dict) or not isinstance(data.get("steps"), dict):
                        raise ValueError
                    protected = data.get("recovery")
                    if protected and protected.get("owner") != recovery.key(self.api.profile, self.path).hex():
                        raise APIError("Resume this unfinished settlement under its original Catch-e profile.")
                    self.receipts = data["steps"]
                except ValueError:
                    raise APIError("Cannot read this contract's recovery record. Check Catch-e before continuing.") from None
            if self.restore and self.restore["revision"] != digest(data):
                raise APIError("Settlement changed in another window. Refresh before resuming.")
            yield

    def close_payroll(self):
        with self.exclusive():
            if self.receipts.get("complete"):
                self.keep_recovery = False
                self.persist()
            elif self.receipts.get("deductions_ready"):
                self.save("payroll_closed", True)

    def save(self, key, value):
        self.receipts[key] = value
        self.persist()

    def persist(self):
        data = {"steps": self.receipts}
        if self.keep_recovery:
            data["recovery"] = recovery.protect(self)
        with NamedTemporaryFile("w", dir=self.path.parent, delete=False) as out:
            json.dump(data, out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(out.name, self.path)

    def contract(self):
        row = self.api.entity("contract", self.target)
        if self.quote and not matches(row, {k: self.quote[k] for k in ("quote_id", "driver_id", "client_id")}):
            raise IdentityError("The linked quote or contract identity changed. Reload the contract.")
        return row

    def patch(self, contract, values):
        if matches(contract, values):
            observe("unchanged")
            return
        receipt = self.api._request("PATCH", "/fm/contracts/" + self.target, values)
        if record_id(receipt.get("contract_id")) != self.target:
            raise IdentityError("Catch-e did not confirm the contract ID. Check the saved fields before continuing.")

    def post(self, name, route, body, *, expected=None):
        receipt = {"pending": digest(body)}
        if expected:
            receipt["expected"] = expected
            if name == "variance":
                receipt["codes"] = sorted(body["budgets"])
            if self.skipped:
                receipt["skipped"] = [entry["stage"] for entry in self.skipped]
        self.save(name, receipt)
        try:
            return self.api._request("POST", route, body)
        except APIError as error:
            # A local pre-dispatch stop and a server rejection are distinct from a lost receipt.
            if isinstance(error, NotSent) or error.status in (400, 401, 403, 404, 405, 422, 429):
                # Reserve null Finance receipts for duplicate references and legacy rejections.
                if name == "payment-finance" and not duplicate_reference(error):
                    self.receipts.pop(name)
                    self.persist()
                else:
                    self.save(name, None)
                raise
            if name in ("variance", "lease_gst"):
                # The request may have committed. Only the subsequent GETs can confirm it.
                return None
            if name == "registration":
                raise APIError("Save outcome unknown. Check Events in Catch-e. PR will not resend this event.") from None
            raise APIError("Save outcome unknown. Check Catch-e. Restart with the same details to check the saved state.") from None

    def run(self, action, progress, acknowledge=None, confirm=None):
        self.confirm = confirm
        self.acknowledge = acknowledge
        self.progress = progress
        self.api.check_session()
        if not known_status_account(self.api.profile):
            raise APIError("Contract entry is available only for the mapped Live account.")
        try:
            def waiting(seconds):
                progress({"cooldown": seconds, "stage": self.stage})

            with self.exclusive(), cooldown_progress(waiting):
                if self.retry_stage and self.retry_stage not in recovery.actions(self.receipts, self.restore["skipped"]):
                    raise APIError("Select an available recovery action for this settlement.")
                if self.restore and (self.receipts.get("complete") or self.retry_stage == "Payroll advice"):
                    self.ecm = self.restore.get("ecm")
                    self.skipped = [dict(stage=name, reference=None) for name in self.restore["skipped"]]
                    self.keep_recovery = True
                    self.restore = None
                    self.phase = "partial" if self.skipped else "done"
                    self.payroll_ready = True
                    self.step("Payroll Advice")
                    return
                if self.receipts.get("complete"):
                    raise APIError("This contract has already been completed on this PC.")
                try:
                    if action == "start":
                        self.begin()
                    elif action in ("continue", "defer_lease") and self.phase == "lease":
                        if action == "defer_lease":
                            if not self.lease_reason or any(self.receipts.get(k) for k in ("lease_gst", "variance", "ecm")):
                                raise APIError("Verify the pending adjustment before continuing.")
                            self.skipped.append(dict(stage="Lease", reference=None))
                            observe("decision", "lease_gst", "deferred", "operator left Lease for later")
                        self.finish()
                    else:
                        raise APIError("Start the contract first.")
                finally:
                    self.restore = None
                    if self.keep_recovery and self.phase != "done":
                        self.persist()
        except OSError:
            raise APIError("Cannot save local recovery information. Check disk access and the last saved step.") from None
        except (TypeError, ValueError, AttributeError, KeyError, ArithmeticError) as exc:
            field = f" ({exc.args[0]})" if isinstance(exc, KeyError) else ""
            raise APIError(f"Catch-e returned missing or unusable data{field}. Check this step in Catch-e.") from None

    def begin(self):
        self.step("Contract")
        if not valid_reference(self.inputs["financeRef"]):
            raise APIError("Finance reference must be printable text up to 18 characters.")
        contract = self.contract()
        billing = self.api.billing(self.target)
        if billing.get("billing_started_flag", billing.get("billing_started")) != "no" or billing.get("previous_period") != 0:
            raise APIError("Billing has already started or could not be established. Only unbilled contracts can be set up.")
        structure = billing["billing_structure"]
        fresh = all(unset(v) for v in (contract["contract_start"], contract["contract_end"], structure["periodic_start_date"]))
        if not fresh and not self.receipts.get("billing"):
            raise APIError("This contract already has billing dates. No setup changes made.")
        self.step("Linked quote")
        self.quote = self.api.entity("quote", str(contract["quote_id"]))
        if not matches(self.quote, {k: contract[k] for k in ("driver_id", "client_id")}):
            raise APIError("The linked quote belongs to another driver or client.")
        if "operating" in (contract.get("fbt_benefit_type"), self.quote.get("fbt_benefit_type")):
            ecm.eligibility(contract, self.quote)
        cycle = self.api.entity("pay_cycle", str(self.quote["pay_cycle_id"]))
        if not cycle.get("pay_cycle_code") or not record_id(contract["posting_map_id"]) or not contract["term"]:
            raise APIError("Catch-e did not supply the billing cycle, posting map or term.")
        body = dict(contract_id=self.target, term=contract["term"], posting_map_id=contract["posting_map_id"],
                    contract_start=self.inputs["settlement"], start_periodic=self.inputs["firstBilling"],
                    billing_interval=cycle["pay_cycle_code"], billing_deferred=0, payment_method="eft")
        self.billing_key = digest([self.quote["quote_id"], body])
        if self.receipts.get("target") not in (None, self.billing_key) and self.receipts.get("billing"):
            raise APIError("Resume this contract with the original billing dates and quote.")
        self.billing_body = body
        if self.receipts.get("target") == self.billing_key:
            if self.receipts.get("deductions_ready") or self.retry_stage:
                if self.receipts.get("finance") not in (None, digest(self.inputs["financeRef"])):
                    raise APIError("Use the Finance reference already saved for this setup.")
                self.check_recovery(contract, billing)
                return self.retry_tasks(contract)
            self.keep_recovery = self.receipts.get("finance") in (None, digest(self.inputs["financeRef"]))
        elif self.restore:
            raise IdentityError("The linked quote or billing setup changed. Review the contract.")
        if self.receipts.get("ecm"):
            self.skipped = [dict(stage=name, reference=None) for name in self.receipts.get("ecm_outstanding", [])]
            if self.receipts.get("finance") != digest(self.inputs["financeRef"]):
                raise APIError("Use the original Finance reference to resume ECM.")
            self.step("Employee contribution")
            if ecm_update.apply(self, contract, None, digest):
                self.complete()
            return
        if self.receipts.get("variance"):
            return self.recover_variance(contract)
        pending = self.receipts.get("finance_change")
        if pending:
            saved = digest(contract.get("finance_ref"))
            if saved not in (pending, self.receipts["finance"]):
                raise IdentityError("Finance reference changed. Review the contract in Catch-e.")
            if self.restore and saved == pending:
                self.inputs["financeRef"] = contract["finance_ref"]
            self.receipts.pop("finance_change")
            self.save("finance", saved)
        # Older partial runs retain an explicit null after a rejected payment.
        if (self.receipts.get("payment-finance", "absent") is None
                and self.receipts.get("payment-management-fee")
                and self.receipts.get("registration") == "saved"
                and self.receipts.get("target") == self.billing_key):
            self.check_finance_retry(contract, billing)
            self.finish_payments(contract, recovery=True)
            return
        if fresh:
            if self.receipts.get("billing"):
                raise APIError("An earlier Billing save is unresolved. Check Billing in Catch-e before trying again.")
            self.step("Order")
            if not (matches(contract, BASELINE_STATUSES) or matches(contract, TARGET_STATUSES)):
                raise APIError("Order is outside initial setup. Check the selected contract in Catch-e.")
            self.keep_recovery = True
            self.save("target", self.billing_key)
            with self.stage_action("Order", "Complete Order in Catch-e. OK checks the saved status before Billing."):
                self.patch(contract, TARGET_STATUSES)
            if self.failed("Order") and not matches(self.contract(), TARGET_STATUSES):
                raise APIError("Billing needs Active and Settled. Complete Order in Catch-e before restarting.")
        with self.stage_action("Billing", "Check or complete Billing in Catch-e. OK rechecks the saved schedule before Lease."):
            if fresh:
                reply = self.post("billing", "/fm/contract/billing/edit", body)
                if reply.get("result") != "OK":
                    raise APIError("Billing was not confirmed. Check the saved dates in Catch-e.")
                contract = self.contract()
                billing = self.api.billing(self.target)
                structure = billing["billing_structure"]
            self.check_dates(contract, structure)
        if self.failed("Billing"):
            contract = self.contract()
            billing = self.api.billing(self.target)
            self.check_dates(contract, billing["billing_structure"])
        if self.receipts.get("finance") not in (None, digest(self.inputs["financeRef"])):
            raise APIError("Use the Finance reference already saved for this setup.")
        checked = self.check_count(contract, billing)
        if not checked:
            return
        contract, dates, budgets = checked
        self.step("Lease")
        try:
            contract = self.reconcile_lease(contract, dates, budgets)
        except APIError as error:
            if not isinstance(error, variance.ManualLease):
                if (not self.acknowledge or self.receipts.get("lease_gst") or isinstance(error, IdentityError)
                        or error.status not in (400, 403, 405, 422)):
                    raise
                item = self.acknowledge(self, error, "OK continues with Vehicle and payment schedules. "
                                        "Variances, ECM and payroll will wait for Lease.")
                if not item:
                    raise
                self.skipped.append(item)
                self.persist()
                return self.finish(contract)
            self.lease_reason = str(error)
            observe("decision", "lease_gst", "manual", self.lease_reason)
            self.phase = "lease"
            return
        self.finish(contract)

    def reconcile_lease(self, contract, dates, budgets):
        snapshot = (dates, {}, budgets, contract["contract_end"])
        prior = self.receipts.get("lease_gst")
        if prior:
            if variance.fingerprint(snapshot) != prior["expected"]:
                raise APIError("Earlier Lease GST save is unresolved. Check Catch-e. PR will not repeat it.")
            self.save("lease_gst", None)
            observe("decision", "lease_gst", "verified", "saved adjustment matched on restart")
            return contract
        if self.failed("Billing"):
            raise variance.ManualLease("Check the manually completed billing setup.")
        changes = variance.gst_plan(snapshot, {})
        if not changes:
            observe("decision", "lease_gst", "unchanged", "all GST allocations reconcile")
            return contract
        body = dict(contract_id=self.target, billing_period=1, billing_period_item_no=1,
                    update_single_period="no", budgets=changes)
        expected = variance.fingerprint(snapshot, changes)
        self.progress("Save Lease GST")
        receipt = self.post("lease_gst", "/fm/contract/budgets/update", body, expected=expected)
        self.progress("Verify Lease GST")
        current = self.contract()
        if not matches(current, TARGET_STATUSES):
            raise IdentityError("Order status changed during Lease reconciliation.")
        actual = variance.capture(self.api, current, self.billing_body, {})
        variance.verify_changed(actual, changes, expected, snapshot)
        if receipt is not None and (type(receipt.get("affected_records")) is not int
                                    or receipt["affected_records"] != len(dates) * len(changes)):
            raise APIError("Check the affected Lease GST row count. Restart to verify the saved result.")
        self.save("lease_gst", None)
        observe("decision", "lease_gst", "verified", "all changed GST rows and untouched amounts verified")
        return current

    def check_count(self, contract, billing):
        self.step("Billing count")
        count, final, dates = check_schedule(contract, billing, self.billing_body)
        required = len(dates)
        correction = dict(self.billing_body, contract_end=contract["contract_end"], periodic_billings=required)
        receipt = self.receipts.get("billing_count")
        if self.receipts.get("lease_gst") and count != required:
            raise APIError("Billing changed during Lease GST recovery. Check Catch-e.")
        if receipt:
            if receipt.get("pending") != digest(correction) or count != required:
                raise APIError("A previous billing correction cannot be confirmed. Check Billing. PR will not resend it.")
        elif count != required:
            if not self.confirm:
                raise APIError("Approval is required to change the billing count.")

            def display(value):
                return date.fromisoformat(value).strftime("%d/%m/%Y")

            proposal = dict(stage=self.stage, approval=True,
                            message=f"Contract {self.target} | {self.billing_body['billing_interval']} | "
                                    f"ends {display(contract['contract_end'])}",
                            after=f"Change {count} billings to {required}. Final billing moves from "
                                  f"{display(final)} to {display(dates[required])}.")
            observe("popup")
            try:
                if not self.confirm(proposal):
                    return False
            finally:
                observe("resume", False)
            self.api.check_session()
            if self.api.arrangements(self.target):
                raise APIError("Payment arrangements already exist. Review the billing count in Catch-e.")
            current = self.contract()
            if (not matches(current, TARGET_STATUSES) or current["contract_end"] != correction["contract_end"]
                    or check_schedule(current, self.api.billing(self.target), self.billing_body) != (count, final, dates)):
                raise APIError("Billing changed during review. Restart to check the current schedule.")
            reply = self.post("billing_count", "/fm/contract/billing/edit", correction)
            if reply.get("result") != "OK":
                raise APIError("Billing correction was not confirmed. Restart to check the saved schedule.")
            saved = self.contract()
            actual = check_schedule(saved, self.api.billing(self.target), self.billing_body)
            if (not matches(saved, TARGET_STATUSES) or saved["contract_end"] != correction["contract_end"]
                    or actual != (required, dates[required], dates)):
                raise APIError("Catch-e did not confirm the approved billing count, dates and contract end.")
            contract = saved
        budgets = self.api.lease_budgets(self.target)
        if receipt or count != required:
            for code in ("FIN", "MFEE"):
                rows = [r for r in budgets if r.get("posting_class_code") == code]
                if (len(rows) != required or any(r.get("billing_type_flag") != "periodic" for r in rows)
                        or {r.get("billing_period"): r.get("billing_date") for r in rows} != dates):
                    raise APIError(f"Cannot verify regenerated {code} dates. Check Billing before saving Lease.")
            self.save("billing_count", None)
        return contract, dates, budgets

    def check_dates(self, contract, structure):
        body = self.billing_body
        if not matches(contract, TARGET_STATUSES):
            raise IdentityError("Order status is not Active and Settled. Check the saved record.")
        if (contract["contract_start"] != body["contract_start"] or unset(contract["contract_end"])
                or structure["periodic_start_date"] != body["start_periodic"]
                or structure["billing_interval"] != body["billing_interval"]):
            raise APIError("Catch-e did not return the expected Billing dates. Check the saved record.")
        self.save("billing", "saved")

    def registration_change(self):
        # Catch-e supplies the event date. Never replay a possibly accepted event.
        previous = self.receipts.get("registration")
        if previous == "saved":
            observe("unchanged")
            return
        if previous:
            raise APIError("The earlier registration event may have been saved. Check Events in Catch-e.")
        event = {"contract_id": self.target, "posting_class_id": self.api.REGISTRATION_POSTING_CLASS_ID,
                 "event_value": self.inputs["registration"], "override_warnings_flag": "yes"}
        self.post("registration", "/fm/contract/events", [event])
        self.save("registration", "saved")

    def finish(self, contract=None):
        if self.receipts.get("complete") or self.receipts.get("target") != self.billing_key:
            raise APIError("This contract was processed in another window. Load another contract.")
        if contract is None:
            self.step("Lease")
            contract = self.contract()
        if self.receipts.get("ecm"):
            if self.receipts.get("finance") != digest(self.inputs["financeRef"]):
                raise APIError("Use the original Finance reference to resume ECM.")
            self.step("Employee contribution")
            if ecm_update.apply(self, contract, None, digest):
                self.complete()
            return
        if self.receipts.get("variance"):
            return self.recover_variance(contract)
        if self.failed("Billing"):
            billing = self.api.billing(self.target)
            self.check_dates(contract, billing["billing_structure"])
            count, _, dates = check_schedule(contract, billing, self.billing_body)
            if count != len(dates) or self.receipts.get("billing_count"):
                raise APIError("Restart with the original details to verify the billing correction before Lease.")
        if contract["contract_start"] != self.inputs["settlement"] or unset(contract["contract_end"]):
            raise APIError("Catch-e did not return the saved Lease dates. Save Lease, then continue.")
        if self.receipts.get("finance") not in (None, digest(self.inputs["financeRef"])):
            raise APIError("Use the Finance reference already saved for this setup.")
        vehicle = {}
        if not self.failed("Vehicle"):
            vehicle = vehicle_entry(self.start_date)
            if not self.failed("Fuel card"):
                with self.stage_action("Fuel card", "OK skips Fuel card and continues with Roadside assistance."):
                    vehicle.update(fuel_entry(self.api, contract, self.quote))
            if not self.failed("Roadside assistance"):
                with self.stage_action("Roadside assistance", "OK skips roadside assistance and saves the remaining Vehicle fields."):
                    vehicle.update(roadside_entry(self.api, contract, self.quote, self.start_date))
            with self.stage_action("Vehicle", "OK skips Vehicle and continues with Registration change."):
                self.patch(contract, vehicle)
        if not self.failed("Registration change"):
            with self.stage_action("Registration change", "OK skips Registration change and continues with Finance."):
                self.registration_change()
        skip_finance = "OK skips Finance and its payment schedule, then continues with Management fee."
        if not self.failed("Finance"):
            with self.stage_action("Finance", skip_finance):
                finance = finance_fields(contract, self.start_date, self.inputs["financeRef"])
                self.patch(contract, finance)
        self.step("Contract refresh")
        contract = self.contract()
        if not self.failed("Vehicle") and not matches(contract, vehicle):
            with self.stage_action("Vehicle", "OK continues with the saved Finance details."):
                raise APIError("Catch-e has not confirmed the Vehicle fields. Check them in Catch-e.")
        if not self.failed("Finance"):
            with self.stage_action("Finance", skip_finance):
                if not matches(contract, finance):
                    raise APIError("Catch-e has not confirmed the Finance fields. Check them in Catch-e.")
                self.save("finance", digest(self.inputs["financeRef"]))

        self.finish_payments(contract)

    def finish_payments(self, contract, recovery=False):
        payments = self.payments(contract, recovery)
        if recovery and self.failed("Finance payments"):
            return self.complete()
        if payments and not self.failed("Lease"):
            snapshot = self.adjust_variances(payments, contract)
            if not self.process_ecm(contract, snapshot):
                return
        self.complete()

    def process_ecm(self, contract, snapshot):
        if any(item["stage"] not in INDEPENDENT for item in self.skipped) or snapshot is None:
            return True
        self.step("Employee contribution")
        self.ecm = ecm.preview(self.api, contract, self.quote, snapshot, self.billing_body["billing_interval"])
        if "skip" in self.ecm:
            observe("ecm_preview", self.ecm)
            observe("skipped")
            return True
        if self.skipped:
            self.receipts["ecm_outstanding"] = [item["stage"] for item in self.skipped]
        return ecm_update.apply(self, contract, snapshot, digest)

    def complete(self):
        # Clear a verified variation in the same local commit as completion.
        if self.skipped:
            self.receipts.pop("variance", None)
            if (self.ecm and (self.ecm.get("applied") or self.ecm.get("skip"))
                    and all(s["stage"] in INDEPENDENT for s in self.skipped)):
                self.receipts["deductions_ready"] = [s["stage"] for s in self.skipped]
                self.receipts.pop("ecm", None)
                self.receipts.pop("ecm_outstanding", None)
                self.payroll_ready = not self.receipts.get("payroll_closed")
            self.phase = "partial"
        else:
            self.receipts.pop("variance", None)
            self.receipts.pop("ecm", None)
            self.receipts.pop("deductions_ready", None)
            self.receipts.pop("ecm_outstanding", None)
            self.keep_recovery = not self.receipts.get("payroll_closed")
            self.payroll_ready = self.keep_recovery
            self.save("complete", True)
            self.phase = "done"

    def check_recovery(self, contract, billing):
        if self.receipts.get("variance") or self.receipts.get("ecm") or self.receipts.get("lease_gst"):
            raise APIError("Verify the pending Lease update before retrying individual stages.")
        count, _, dates = check_schedule(contract, billing, self.billing_body)
        if not matches(contract, TARGET_STATUSES) or count != len(dates) or self.receipts.get("billing") != "saved":
            raise IdentityError("Check the saved Order and Billing before retrying an individual stage.")

    def retry_tasks(self, contract):
        ready = self.receipts.get("deductions_ready")
        if ready and self.restore:
            self.ecm = self.restore.get("ecm")
        pending = list(ready or self.restore["skipped"])
        selected = [self.retry_stage] if self.retry_stage else pending.copy()
        self.skipped = [dict(stage=name, reference=None) for name in pending]
        self.keep_recovery = True
        for name in selected:
            if name not in pending or name not in INDEPENDENT | PAYMENT_STAGES.keys() | {"Finance"}:
                raise APIError("Resume the settlement to check this stage and its dependencies.")
            self.step(name)
            if name == "Registration change":
                self.registration_change()
            elif name in PAYMENT_STAGES:
                kind = PAYMENT_STAGES[name]
                if kind == "finance" and self.receipts.get("payment-finance", "absent") is None:
                    raise APIError("Resume the settlement to review the replacement Finance reference.")
                existing = self.arrangements()
                self.payment(payment_entry(kind, self.api, contract, self.quote, self.start_date), existing)
            else:
                if name == "Finance":
                    fields = finance_fields(contract, self.start_date, self.inputs["financeRef"])
                elif name == "Fuel card":
                    fields = fuel_entry(self.api, contract, self.quote)
                elif name == "Roadside assistance":
                    fields = roadside_entry(self.api, contract, self.quote, self.start_date)
                else:
                    fields = vehicle_entry(self.start_date)
                    if "Fuel card" not in pending:
                        fields.update(fuel_entry(self.api, contract, self.quote))
                    if "Roadside assistance" not in pending:
                        fields.update(roadside_entry(self.api, contract, self.quote, self.start_date))
                self.patch(contract, fields)
                contract = self.contract()
                if not matches(contract, fields):
                    raise APIError("Catch-e did not confirm the retried fields. Check the saved details.")
                if name == "Finance":
                    self.save("finance", digest(self.inputs["financeRef"]))
            pending.remove(name)
            self.skipped = [s for s in self.skipped if s["stage"] != name]
            if ready and pending:
                self.save("deductions_ready", pending.copy())
        if ready and not pending:
            self.complete()
        else:
            if not pending:
                follow_up = "Finance payments" if self.retry_stage == "Finance" else "Payment variances"
                self.skipped = [dict(stage=follow_up, reference=None)]
            self.phase = "partial"
            self.payroll_ready = bool(ready and not self.receipts.get("payroll_closed"))

    def arrangements(self):
        self.step("Payment arrangements")
        existing = self.api.arrangements(self.target)
        if any(not row.get("payment_type") for row in existing):
            raise APIError("An existing payment has no type. Check arrangements in Catch-e.")
        return existing

    def check_finance_retry(self, contract, billing):
        count, _, dates = check_schedule(contract, billing, self.billing_body)
        ref = contract.get("finance_ref")
        if (count != len(dates) or not matches(contract, TARGET_STATUSES)
                or digest(ref) != self.receipts.get("finance")
                or not matches(contract, finance_fields(contract, self.start_date, ref))):
            raise IdentityError("Billing or Finance changed. Check the saved setup in Catch-e.")

    def replace_reference(self, contract, body, existing, duplicate):
        if not self.confirm:
            raise APIError("Confirm a replacement Finance reference to retry.")
        current = contract["finance_ref"]
        suggested = self.inputs["financeRef"]
        observe("popup")
        try:
            ref = self.confirm(dict(stage=self.stage, replaceFinance=True, duplicate=duplicate,
                                    contract=self.target, current=current,
                                    suggested=suggested if suggested != current else ""))
        finally:
            observe("resume", False)
        self.api.check_session()
        reason = "duplicate supplier reference" if duplicate else "missing finance schedule"
        if not ref:
            self.inputs["financeRef"] = current
            observe("skipped")
            observe("decision", "finance_reference", "skipped", reason)
            self.skipped.append(dict(stage=self.stage, reference=None))
            return False
        if not isinstance(ref, str) or not valid_reference(ref.strip()) or ref.strip() == current:
            raise APIError("Enter a different Finance reference of up to 18 characters.")
        ref = ref.strip()
        fresh = self.contract()
        self.check_finance_retry(fresh, self.api.billing(self.target))
        if (self.api.arrangements(self.target) != existing
                or payment_entry("finance", self.api, fresh, self.quote, self.start_date) != body):
            raise IdentityError("Payment details changed. Check Catch-e before retrying.")
        self.save("finance_change", digest(ref))
        self.patch(fresh, {"finance_ref": ref})
        saved = self.contract()
        if (not matches(saved, {**TARGET_STATUSES, **finance_fields(saved, self.start_date, ref)})
                or payment_entry("finance", self.api, saved, self.quote, self.start_date) != body):
            raise IdentityError("Finance reference update could not be verified. Check Catch-e.")
        self.inputs["financeRef"] = ref
        self.keep_recovery = True
        contract.update(saved)
        self.receipts.pop("finance_change")
        self.save("finance", digest(ref))
        observe("decision", "finance_reference", "replaced", reason)
        return True

    def finance_payment(self, contract, body, existing, recovery):
        duplicate = False
        while True:
            if recovery and any(r["payment_type"] in ("finance", "finance-principal-interest") for r in existing):
                raise IdentityError("Finance payments already exist. Check the schedule in Catch-e.")
            if (recovery or duplicate) and not self.replace_reference(contract, body, existing, duplicate):
                return
            try:
                self.payment(body, existing)
                return
            except APIError as error:
                if not self.confirm or not duplicate_reference(error):
                    raise
                duplicate = True

    def payments(self, contract, recovery=False):
        existing = self.arrangements()
        stages = []
        if not self.failed("Finance"):
            stages.append(("finance", "Finance payments"))
        stages.append(("management-fee", "Management fee"))
        cover = self.quote.get("insurance")
        if (self.quote.get("policy_owner_type") == "insurer_internal"
                and not (isinstance(cover, dict) and cover.get("included_flag") == "no")):
            observe("decision", "insurance", "included", "internally arranged cover requested")
            stages.append(("comprehensive-insurance", "Comprehensive insurance"))
        else:
            observe("decision", "insurance", "excluded", "not internally arranged" if
                    self.quote.get("policy_owner_type") != "insurer_internal" else "quote excluded cover")
        stages = [(kind, name) for kind, name in stages if not self.failed(name)]
        confirmed = {}
        if recovery:
            # Validate all previously saved schedules before offering a Finance-only retry.
            if self.receipts.get("payment-comprehensive-insurance") and len(stages) != 3:
                raise IdentityError("Insurance selection changed. Check the saved payment schedules.")
            for kind, name in stages[1:]:
                self.step(name)
                if not self.receipts.get("payment-" + kind) or not any(r["payment_type"] == kind for r in existing):
                    raise APIError("Missing saved payment schedule. Check arrangements in Catch-e.")
                body = payment_entry(kind, self.api, contract, self.quote, self.start_date)
                self.payment(body, existing)
                confirmed[kind] = (self.receipts["payment-" + kind]["id"], body)
            stages = stages[:1]
        for index, (kind, name) in enumerate(stages):
            last = index + 1 == len(stages)
            after = ("OK continues with confirmed schedules only." if last else
                     f"OK skips this step and continues with {stages[index + 1][1]}.")
            with self.stage_action(name, after):
                body = payment_entry(kind, self.api, contract, self.quote, self.start_date)
                if kind == "finance":
                    self.finance_payment(contract, body, existing, recovery)
                else:
                    self.payment(body, existing)
                if not self.failed(name):
                    confirmed[kind] = (self.receipts["payment-" + kind]["id"], body)
            if self.failed(name) and not last:
                # A schedule may have appeared while the operator was handling the error.
                existing = self.arrangements()

        return confirmed

    def recover_variance(self, contract):
        """Verify a pending variation without repeating Lease setup or sending any writes."""
        self.step("Payment variances")
        prior = self.receipts["variance"]
        if (self.receipts.get("target") != self.billing_key or not matches(contract, TARGET_STATUSES)
                or self.receipts.get("complete")):
            raise IdentityError("Cannot match the pending adjustment to this contract and billing setup.")
        if self.receipts.get("finance") not in (None, digest(self.inputs["financeRef"])):
            raise APIError("Use the original Finance reference to verify the pending adjustment.")
        headers = self.api.arrangements(self.target)
        payments = {}
        for kind in variance.CLASSES:
            receipt = self.receipts.get("payment-" + kind)
            if not receipt or not receipt.get("id"):
                continue
            active = [r for r in headers if r["payment_type"] == kind and r["status_flag"] == "active"]
            if len(active) != 1 or str(active[0]["contract_payment_structure_id"]) != receipt["id"]:
                raise APIError("Payment arrangements changed. Review the pending adjustment in Catch-e.")
            body = payment_entry(kind, self.api, contract, self.quote, self.start_date)
            if digest(body) != receipt["body"]:
                raise APIError("Payment inputs changed. Review the pending adjustment in Catch-e.")
            payments[kind] = (receipt["id"], body)
            if kind == "comprehensive-insurance":
                self.progress("Comprehensive insurance")
        self.progress("Verify variation")
        actual = variance.capture(self.api, contract, self.billing_body, payments, self.payroll_data)
        try:
            changes = variance.saved_changes(actual, self.target, prior["pending"], digest, prior.get("codes"))
            variance.verify_changed(actual, changes, prior["expected"])
        except APIError as error:
            raise APIError(f"The previous Lease update is unresolved. {error}") from error
        self.check_remaining(actual, payments)
        observe("decision", "variance_recovery", "verified", "read-only restart")
        self.skipped = [{"stage": stage, "reference": None} for stage in prior.get("skipped", [])]
        if self.process_ecm(contract, actual):
            self.complete()

    def check_remaining(self, actual, payments):
        remaining, verified = variance.review(actual, payments, self.target)
        observe("variances", "after", verified)
        if remaining["budgets"]:
            raise APIError("The saved Lease still requires adjustment. Check the payment variances in Catch-e.")

    def adjust_variances(self, payments, refreshed):
        self.step("Payment variances")

        def read(*, preview=False):
            contract = refreshed if preview else self.contract()
            if not matches(contract, TARGET_STATUSES):
                raise IdentityError("Order status changed. Check the contract before varying Lease.")
            return variance.capture(self.api, contract, self.billing_body, payments, self.payroll_data)

        saved = read(preview=True)
        body, rows = variance.review(saved, payments, self.target)
        observe("variances", "before", rows)
        if not body["budgets"]:
            observe("unchanged")
            return saved
        if not self.confirm:
            raise APIError("Approval is required to adjust Lease budgets.")
        changes = variance.gst_plan(saved, body["budgets"])
        if "FIN" in changes and "finance" not in payments:
            raise APIError("Finance was not confirmed. Review GST and remaining variances manually.")
        gst = ", ".join(f"{code} ${pair['amount_gst']:.2f}" for code, pair in changes.items())
        count = len(saved[0])
        first = date.fromisoformat(saved[0][1]).strftime("%d/%m/%Y")
        proposal = dict(stage=self.stage, approval=True, rows=rows,
                        message=f"Contract {self.target} | {count} billings from period 1 ({first})",
                        after="Current and proposed amounts are net per billing. Variances cover the full lease. "
                              f"GST per billing including rounding adjustments: {gst}.")
        observe("popup")
        try:
            accepted = self.confirm(proposal)
        finally:
            observe("resume", False)
        self.api.check_session()
        if not accepted:
            self.skipped.append({"stage": self.stage, "reference": None})
            return
        baseline = read()
        if variance.fingerprint(baseline) != variance.fingerprint(saved):
            raise APIError("Lease or payment data changed during review. Check the new figures before approving.")
        expected = variance.fingerprint(baseline, body["budgets"])
        self.progress("Save variation")
        receipt = self.post("variance", "/fm/contract/budgets/update", body, expected=expected)
        self.progress("Recover variation" if receipt is None else "Verify variation")
        actual = read()
        variance.verify_changed(actual, body["budgets"], expected, baseline)
        self.check_remaining(actual, payments)
        if receipt is None:
            observe("decision", "variance_recovery", "verified", "read-back after uncertain response")
        else:
            affected = receipt.get("affected_records")
            if type(affected) is not int or not 1 <= affected <= count * len(body["budgets"]):
                raise APIError("Check the affected Lease row count before continuing.")

        return actual

    def payment(self, body, existing):
        kind = body["payment_type"]
        related = {kind}
        if kind == "finance":
            related.add("finance-principal-interest")
        rows = [row for row in existing if row["payment_type"] in related]
        prior = self.receipts.get("payment-" + kind)
        if rows:
            keys = ("payment_type", "supplier_id", "payment_interval", "due_day", "total_payments", "first_payment_due")
            expected = {**{k: body[k] for k in keys}, "status_flag": "active",
                        "periods_deferred": body.get("periods_deferred", 0)}
            if len(rows) == 1 and matches(rows[0], expected) and prior:
                if (prior.get("id") == str(rows[0]["contract_payment_structure_id"]) and
                        prior.get("body") == digest(body)):
                    observe("unchanged")
                    return
            raise APIError("An existing or unconfirmed arrangement was found. No duplicate created. Check it in Catch-e.")
        if prior:
            raise APIError("An earlier payment save is unresolved. Check the arrangement in Catch-e. No repeat sent.")
        receipt = self.post("payment-" + kind, "/fm/contract/payment-structures", [body])
        created = receipt.get("created")
        if (not isinstance(created, list) or len(created) != 1 or not isinstance(created[0], dict)
                or not record_id(created[0].get("contract_payment_structure_id"))
                or not matches(created[0], {"contract_id": self.target, "payment_type": kind})):
            raise APIError("Unclear payment receipt. Check the arrangement in Catch-e. No repeat sent.")
        self.save("payment-" + kind, {"id": str(created[0]["contract_payment_structure_id"]), "body": digest(body)})


