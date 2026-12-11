"""Serialized Catch-e session and minimized contract view for the desktop UI."""

from copy import deepcopy
from dataclasses import asdict
from datetime import date
from decimal import Decimal
from pathlib import Path
from threading import Lock, RLock
from uuid import uuid4

from app_settings import Profile, SettingsError
from catch_e_client import APIError, CatchEClient, CatchEConnectionError, IdentityError, identifier
from catch_e_metrics import measure_api_workflow
from catch_e_rate_limit import RateLimitWait, catch_e_pacing, limiter_for
from contract_setup import (CYCLES, PAYMENT_GROUPS, billing_coverage, build_review, calendar_date, normalize_inputs,
                            known_status_account, record_id, reference_prefill, schedule_rows)
from core_setup import (capture_core_before_apply, initial_billing_draft, AFTER_LEASE, BEFORE_LEASE, BILLING_FIELDS, CORE_STEPS, CONTRACT_FIELDS, ProofReader,
                        apply_core, execute, fields, fingerprint, in_billing_count_scope, preview_billing_count, preview_core)
from credentials import CredentialError, load_saved_login
from ecm_budget_update import EcmProofReader, execute_ecm_batch, prepare_ecm_batch, reconcile_ecm_batch
from ecm_review import capture_ecm_review
from payment_setup import (FRESH_CONTRACT_FIELDS, INSURANCE, PAYMENT_OPERATIONS, check_other_attempt, execute_payment,
                           in_payment_creation_scope, inspect_payment, matching_headers, payment_lock, payment_plan,
                           preview_payment, unsupported_payment_term, verify_core)
from payment_variance_review import review_variances
from payroll_advice import excel_workbook, export_pdf, lease_advice, workbook_digest


def text(value):
    if not isinstance(value, (str, int, float, Decimal)) or isinstance(value, bool):
        return None
    result = " ".join(str(value).split())
    return result[:500] if result else None


def date_value(value):
    if value in (None, "", "0000-00-00"):
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except (ValueError, TypeError):
        return "Unavailable"


def cycle_name(value):
    return CYCLES.get(value, value) if isinstance(value, str) else None


def require_link(record, key):
    value = record.get(key)
    if isinstance(value, bool):
        raise IdentityError("The contract has an invalid linked record.")
    return identifier(str(value))


def setup_rows(contract, billing, contract_cycle, quote_cycle, final_billing):
    rows = []

    def row(section, label, value, source, kind="text"):
        rows.append({"section": section, "label": label, "value": date_value(value) if kind == "date" else text(value),
                     "source": source, "kind": kind})

    row("Contract and vehicle", "Contract start", contract.get("contract_start"), "Catch-e contract", "date")
    row("Contract and vehicle", "Contract end", contract.get("contract_end"), "Catch-e contract", "date")
    row("Contract and vehicle", "Registration renewal", contract.get("reg_renewal"), "Catch-e vehicle", "date")
    row("Contract and vehicle", "Start odometer date", contract.get("start_odometer_date"), "Catch-e vehicle", "date")
    row("Billing", "Contract pay cycle", contract_cycle, "Contract pay cycle")
    row("Billing", "Quote pay cycle", quote_cycle, "Linked quote")
    row("Billing", "Billing interval", cycle_name(billing.get("billing_interval")), "Catch-e billing")
    row("Billing", "First billing date", billing.get("periodic_start_date"), "Catch-e billing", "date")
    row("Billing", "Payment method", billing.get("payment_method"), "Catch-e billing")
    row("Billing", "Periodic billings", billing.get("periodic_billings"), "Catch-e billing")
    row("Billing", "Final billing date", final_billing, "Catch-e billing", "date")
    row("Finance", "Finance reference", contract.get("finance_ref"), "Catch-e finance")
    row("Finance", "Finance start", contract.get("finance_start"), "Catch-e finance", "date")
    row("Finance", "Finance end", contract.get("finance_end"), "Populated by Catch-e", "date")
    row("Finance", "Payment timing", contract.get("finance_advance_arrears"), "Catch-e finance")
    row("Finance", "First finance payment", contract.get("finance_pmt_first_date"), "Catch-e finance", "date")
    row("Finance", "Finance due day", contract.get("finance_due_day"), "Catch-e finance")
    return rows


def payments_eligible(contract, billing):
    try:
        verify_core(fields(contract, FRESH_CONTRACT_FIELDS), billing)
    except APIError:
        return False
    return True


class ContractWorkspace:
    def __init__(self, store, *, profile=None, client_factory=None, saved_login=load_saved_login, core_enabled=False,
                 payments_enabled=False):
        self.store = store
        self.profile = profile or store.profile
        self.core_enabled = core_enabled
        self.payments_enabled = payments_enabled
        self.client_factory = client_factory or (EcmProofReader if payments_enabled else ProofReader if core_enabled else CatchEClient)
        self.saved_login = saved_login
        self.reader = None
        self._lock = RLock()
        self._operation = Lock()
        self._state = "disconnected"
        self._busy = None
        self._version = 0
        self._record = None
        self._sources = None
        self._review = None
        self._core_review = None
        self._core_result = None
        self._core_journal = Path(store.directory) / "stage4-proof"
        self._payment_journal = Path(store.directory) / "stage5-payments"
        self._ecm_journal = Path(store.directory) / "stage3-ecm-proof"
        self._clear_contract()
        self._notice = store.notice

    def _clear_contract(self):
        self._record = self._sources = self._review = self._core_review = None
        self._payment_review = self._payment_plan = None
        self._ecm_review = self._ecm_update = self._ecm_plan = None
        self._payroll_review = self._payroll_input = None
        self._lease_resume = self._lease_confirmed = None
        self._verified_payments = {}

    def snapshot(self):
        with self._lock:
            if self.reader and self._state == "connected":
                try:
                    self.reader.check_session()
                except APIError:
                    self.reader = None
                    self._state = "lost"
                    self._clear_contract()
                    self._notice = "Your Catch-e session expired. Sign in and load the contract again."
                    self._version += 1
            return {"version": self._version, "state": self._state, "busy": self._busy,
                    "profile": asdict(self.profile) if self.profile else None, "theme": self.store.theme,
                    "cooldownSeconds": (limiter_for(CatchEClient.HOSTS[self.profile.environment], self.profile.client_id)
                                        .cooldown_seconds() if self.profile else 0),
                    "readOnly": not self.core_enabled, "contract": deepcopy(self._record), "review": deepcopy(self._review),
                    "coreResult": deepcopy(self._core_result), "notice": self._notice,
                    "leaseConfirmed": self._lease_confirmed, "verifiedPayments": list(self._verified_payments),
                    "paymentsEnabled": self.payments_enabled, "paymentReview": deepcopy(self._payment_review),
                    "ecmReview": deepcopy(self._ecm_review), "ecmUpdate": deepcopy(self._ecm_update),
                    "payrollReview": deepcopy(self._payroll_review)}

    def _start(self, action, *, metrics_name=None):
        if not self._operation.acquire(blocking=False):
            raise APIError("Wait for the current Catch-e request to finish.")
        self._metrics = measure_api_workflow(metrics_name or action)
        self._metrics.__enter__()
        with self._lock:
            self._busy = action
            self._version += 1

    def _finish(self):
        with self._lock:
            self._busy = None
            self._version += 1
        try:
            self._metrics.__exit__(None, None, None)
        finally:
            self._metrics = None
            self._operation.release()

    def sign_in(self, values, password=None, *, use_saved=False):
        self._start("sign_in")
        reader = None
        saved = {}
        try:
            profile = Profile.parse(values)
            with self._lock:
                if self.reader:
                    raise APIError("Sign out before changing the connection.")
                self.profile = profile
                self._clear_contract()
                self._core_result = None
                self._state = "connecting"
                self._notice = None
            if use_saved:
                saved = self.saved_login()
                if saved.get("clientId") != profile.client_id or saved.get("catchUsername") != profile.username:
                    raise CredentialError("The saved login belongs to another account or Client ID. Enter the API password instead.")
                password = saved.get("catchPassword")
            reader = self.client_factory(profile)
            reader.authenticate(password)
            with self._lock:
                self.reader = reader
                self._state = "connected"
                self._notice = "Connected. Load a contract to inspect its setup."
            try:
                self.store.save(profile=profile)
            except SettingsError as error:
                with self._lock:
                    self._notice = "Connected. " + str(error)
            return {"ok": True}
        except (APIError, CredentialError, SettingsError) as error:
            if reader is not None:
                reader.close()
            with self._lock:
                if self.reader is None:
                    self._state = "disconnected"
                    self._clear_contract()
                self._notice = str(error)
            return {"ok": False, "error": str(error)}
        finally:
            password = None
            saved.clear()
            self._finish()

    def sign_out(self):
        self._start("sign_out")
        try:
            with self._lock:
                if self.reader:
                    self.reader.close()
                self.reader = None
                self._clear_contract()
                self._core_result = None
                self._state = "disconnected"
                self._notice = "Signed out."
            return {"ok": True}
        finally:
            self._finish()

    def _optional(self, fetch, label, issues):
        try:
            return fetch()
        except (IdentityError, CatchEConnectionError):
            raise
        except APIError as error:
            if error.status in (401, 429):
                raise
            issues.append(label + ": " + str(error))
            return None

    def _linked_quote(self, reader, contract):
        quote_id = record_id(contract.get("quote_id"))
        if not quote_id:
            raise APIError("The contract has no verified linked quote.")
        quote = reader.entity("quote", quote_id)
        if any(record_id(quote.get(key)) != record_id(contract.get(key)) for key in ("quote_id", "driver_id", "client_id")):
            raise APIError("The linked quote identifiers do not match this contract, driver and employer.")
        return quote

    def _insurance_follow_up(self, reader, quote, issues):
        if not quote or quote.get("policy_owner_type") != "insurer_internal":
            return None
        insurance = quote.get("insurance")
        if not isinstance(insurance, dict) or insurance.get("included_flag") != "yes":
            return None
        supplier = record_id(insurance.get("supplier_id"))
        if supplier:
            payee = self._optional(lambda: reader.entity("supplier", supplier), "Quoted insurer unavailable", issues)
            if payee and payee.get("supplier_code") == "SAMPLE-INSURER":
                return "provider-arranged"
            if payee and payee.get("supplier_code"):
                return None
        return "check-insurer"

    def _review_sources(self, reader, contract, billing_structure, raw_quote, quote_cycle, arrangements, issues):
        def select(row, fields):
            return {key: row[key] for key in fields.split() if type(row.get(key)) in (str, int, float, Decimal)}

        def read(fetch, label):
            return self._optional(fetch, label, issues)

        map_id = record_id(contract.get("posting_map_id"))
        financier_id = record_id(contract.get("financier_id"))
        quote = None
        if raw_quote is not None:
            quote = select(raw_quote, "supplier_id_financier term periods_deferred finance_pmt_net finance_pmt_gst")
            budgets = raw_quote.get("budgets")
            quote["budgets"] = {code: select(budgets[code], "posting_class_id amount_net amount_gst")
                                for _, code in PAYMENT_GROUPS.values()
                                if isinstance(budgets, dict) and isinstance(budgets.get(code), dict)}
        supplier = read(lambda: reader.entity("supplier", financier_id), "Financier unavailable") if financier_id else None
        posting_map = read(lambda: reader.posting_map(map_id), "Posting map unavailable") if map_id else None
        internal = read(reader.internal_supplier, "INTERNAL payee unavailable")
        schedules, budgets = {}, {}
        for kind, (label, code) in PAYMENT_GROUPS.items():
            matches = [row for row in arrangements or [] if row.get("payment_type") == kind]
            if len(matches) != 1 or matches[0].get("status_flag") != "active":
                continue
            structure_id = str(matches[0]["contract_payment_structure_id"])
            schedule = read(lambda: reader.schedule(structure_id), f"{label} schedule unavailable")
            schedules[structure_id] = None if schedule is None else [select(row,
                "posting_class_id payment_period_no payment_period_item_no payment_date amount_net amount_gst status_flag") for row in schedule]
            if schedule and quote and code in quote["budgets"]:
                budget = read(lambda: reader.budgets(str(contract["contract_id"]), code), f"{label} billing budgets unavailable")
                budgets[code] = None if budget is None else [select(row, "posting_class_id amount_net status_flag") for row in budget]

        return {"contract": select(contract, "contract_status_id order_status_id term posting_map_id start_odometer billing_deferred report_finance_payments_flag financier_id finance_pmt_initial finance_pmt_regular periods_deferred"),
                "quoteCycle": quote_cycle, "initialBillings": billing_structure.get("initial_billings", contract.get("initial_billings")),
                "quote": quote, "financier": select(supplier or {}, "status"), "postingMap": select(posting_map or {}, "gst_on_finance_payment_method"),
                "internal": internal, "arrangements": None if arrangements is None else [select(row,
                    "contract_payment_structure_id supplier_id payment_type payment_interval due_day total_payments periods_deferred first_payment_due final_payment_due payment_stop_date_flag payment_stop_date payment_on_hold_date_flag payment_on_hold_date status_flag") for row in arrangements],
                "budgets": budgets, "schedules": schedules}

    def load_contract(self, contract_id):
        self._start("load_contract")
        try:
            with self._lock:
                confirmed = self._lease_confirmed == contract_id
                core_result = self._core_result
                self._clear_contract()
                self._core_result = None
                self._notice = None
                reader = self.reader
                source_version = self._version
            contract_id = identifier(contract_id)
            if reader is None:
                raise APIError("Sign in before loading a contract.")
            reader.check_session()
            if self.core_enabled:
                reader.select_contract(contract_id)
            contract = reader.entity("contract", contract_id)
            driver_id = require_link(contract, "driver_id")
            client_id = require_link(contract, "client_id")
            driver = reader.entity("driver", driver_id)
            if require_link(driver, "client_id") != client_id:
                raise IdentityError("The contract and driver identify different employers. The record was not loaded.")
            issues = []
            quote = self._optional(lambda: self._linked_quote(reader, contract), "Linked quote unavailable", issues)
            employer = self._optional(lambda: reader.entity("client", client_id), "Employer name unavailable", issues)
            cycle_cache = {}

            def load_cycle(cycle_id):
                if cycle_id is None:
                    return None
                if cycle_id not in cycle_cache:
                    cycle_cache[cycle_id] = self._optional(lambda: reader.entity("pay_cycle", cycle_id), "Pay-cycle lookup unavailable", issues)
                return cycle_cache[cycle_id]

            contract_cycle_id = record_id(contract.get("pay_cycle_id"))
            quote_cycle_id = record_id((quote or {}).get("pay_cycle_id"))
            contract_cycle, quote_cycle = load_cycle(contract_cycle_id), load_cycle(quote_cycle_id)
            billing = self._optional(lambda: reader.billing(contract_id), "Billing information unavailable", issues)
            arrangements = self._optional(lambda: reader.arrangements(contract_id), "Payment arrangements unavailable", issues)
            insurance_follow_up = self._insurance_follow_up(reader, quote, issues) if self.payments_enabled else None
            display_name = " ".join(filter(None, (text(driver.get("given_name")), text(driver.get("surname"))))) or None
            vehicle = text(contract.get("description")) or " ".join(filter(None, (text(contract.get("manufacturer_name")), text(contract.get("model_name")), text(contract.get("variant_name"))))) or None
            billing_structure = billing.get("billing_structure", {}) if billing else {}
            summary = billing.get("rental_billing_summary", {}) if billing else {}
            if not isinstance(billing_structure, dict) or not isinstance(summary, dict):
                issues.append("Catch-e returned an invalid billing summary.")
                billing, billing_structure, summary = None, {}, {}
            raw_quote_cycle = quote_cycle.get("pay_cycle_code") if quote_cycle else None
            verified_cycle = raw_quote_cycle if isinstance(raw_quote_cycle, str) and quote_cycle.get("billing_flag") == "yes" else None
            sources = self._review_sources(reader, contract, billing_structure, quote, verified_cycle, arrangements, issues)
            if self.core_enabled:
                sources["coreContractVersion"] = fingerprint(fields(contract, CONTRACT_FIELDS))
            cycle_label = lambda item: text(item.get("description")) or cycle_name(item.get("pay_cycle_code")) if item else None
            final = summary.get("final", {})
            rows = setup_rows(contract, billing_structure, cycle_label(contract_cycle), cycle_label(quote_cycle),
                              final.get("billing_date") if isinstance(final, dict) else None)
            billing_started = billing.get("billing_started_flag", billing.get("billing_started")) if billing else None
            fresh_monthly = (billing_started == "no" and billing.get("previous_period") == 0 and arrangements == []
                             and billing_structure.get("billing_interval") == "monthly"
                             and initial_billing_draft(contract, billing_structure))
            if fresh_monthly and verified_cycle in CYCLES:
                billing_check = {"state": "initial", "message": "Monthly is the Catch-e starting frequency. "
                                 f"Review setup to use the linked quote's billing frequency ({cycle_name(verified_cycle)})."}
            else:
                billing_check = billing_coverage(billing_structure.get("periodic_start_date"), contract.get("contract_end"),
                                                  verified_cycle, billing_structure.get("periodic_billings"),
                                                  final.get("billing_date") if isinstance(final, dict) else None)
                if billing_check and verified_cycle == "fortnightly" and billing_structure.get("billing_interval") != verified_cycle:
                    billing_check = {**billing_check, "state": "review", "count": None, "final": None, "next": None,
                                     "message": "The saved billing interval does not match the linked quote."}
            labels = {"finance": "Finance", "management-fee": "Management Fee", "comprehensive-insurance": "Comprehensive Insurance", "finance-principal-interest": "Finance Principal / Interest", "roadside-assistance": "Roadside Assistance", "sundry-payment": "Sundry Payment"}
            payment_view = None if arrangements is None else [{"id": str(item["contract_payment_structure_id"]),
                "type": labels.get(str(item.get("payment_type")), text(item.get("payment_type")) or "Unlabelled"),
                "interval": cycle_name(item.get("payment_interval")), "status": text(item.get("status_flag")),
                "periods": text(item.get("total_payments")), "deferred": text(item.get("periods_deferred")),
                "firstDue": date_value(item.get("first_payment_due")), "finalDue": date_value(item.get("final_payment_due")),
                "supplier": record_id(item.get("supplier_id")), "schedule": schedule_rows(sources["schedules"].get(str(item["contract_payment_structure_id"]))),
                "scheduleRequested": str(item["contract_payment_structure_id"]) in sources["schedules"]} for item in arrangements]
            valid_date = lambda value: value if calendar_date(value) else None
            record = {"id": contract_id, "sourceVersion": source_version, "quoteId": record_id(contract.get("quote_id")), "driverName": display_name,
                      "employerName": text(employer.get("name")) if employer else None,
                      "employerCode": text(employer.get("client_code")) if employer else None,
                      "employerId": client_id, "vehicle": vehicle, "registration": text(contract.get("reg_no")),
                      "term": text(contract.get("term")), "rows": rows, "arrangements": payment_view, "issues": issues,
                      "insuranceFollowUp": insurance_follow_up, "billingCheck": billing_check,
                      "billingStarted": billing_started,
                      "inputs": {"settlementDate": valid_date(contract.get("contract_start")),
                                 "billingDate": valid_date(billing_structure.get("periodic_start_date")),
                                 "financeReference": reference_prefill(contract.get("finance_ref"))}}
            record["paymentsEligible"] = False
            if (self.payments_enabled and known_status_account(self.profile) and billing and quote_cycle_id == contract_cycle_id
                    and (verified_cycle != "fortnightly" or (billing_check and billing_check["state"] == "verified"))):
                record["paymentsEligible"] = payments_eligible(contract, {
                    **fields(billing_structure, BILLING_FIELDS), "started": record["billingStarted"],
                    "previous": billing.get("previous_period"), "payCycleCode": verified_cycle,
                    "billingFlag": (quote_cycle or {}).get("billing_flag"),
                })
            reader.check_session()
            with self._lock:
                if self.reader is not reader:
                    raise APIError("The Catch-e session changed. Sign in and reload the contract.", 401)
                self._record = record
                self._sources = sources
                if core_result and (core_result["contractId"], core_result["state"]) == (contract_id, "Core setup verified"):
                    self._core_result = core_result
                if confirmed and record["paymentsEligible"]:
                    self._lease_confirmed = contract_id
                if record["paymentsEligible"]:
                    self._notice = "Review the Finance arrangement." if confirmed else "Confirm Lease Overridden before reviewing payments."
                else:
                    self._notice = "Contract loaded. Confirm the settlement details and review setup."
            return {"ok": True}
        except APIError as error:
            with self._lock:
                self._clear_contract()
                self._notice = str(error)
                if error.status == 401 and self.reader:
                    self.reader.close()
                    self.reader = None
                    self._state = "lost"
            return {"ok": False, "error": str(error)}
        finally:
            self._finish()

    def invalidate_review(self, source_version):
        with self._lock:
            if self._record and self._record["sourceVersion"] == source_version:
                self._review = self._core_review = None
                self._payment_review = self._payment_plan = None
                self._ecm_review = self._ecm_update = self._ecm_plan = None
                self._version += 1
        return {"ok": True}

    def review_setup(self, contract_id, source_version, inputs):
        self._start("review_setup")
        try:
            with self._lock:
                record, sources, reader, profile = self._record, self._sources, self.reader, self.profile
                if not reader or not record or (record["id"], record["sourceVersion"]) != (contract_id, source_version):
                    return {"ok": False, "error": "Load the selected contract again before reviewing setup."}
                self._review = self._core_review = None
                review_version = self._version
            reader.check_session()
            values, errors = normalize_inputs(inputs)
            if errors:
                return {"ok": False, "error": next(iter(errors.values())), "field": next(iter(errors))}
            core, unavailable = None, None
            proved_account = self.core_enabled and known_status_account(profile)
            review = build_review(record, sources, values, profile, core_proven=proved_account,
                                  payment_continuation=self.payments_enabled)
            if proved_account and review["billingEligible"]:
                try:
                    current = reader.capture()
                    if fingerprint(current.contract) != sources["coreContractVersion"]:
                        raise APIError("The current contract changed since Load. Reload it before reviewing Apply.")
                    core = preview_core(reader, current, values, self._core_journal, guided=self.payments_enabled)
                except APIError as error:
                    if error.status == 401:
                        raise
                    unavailable = str(error)
            elif self.core_enabled:
                unavailable = "Core Apply requires the verified Live account and an unbilled contract with a verified quote pay cycle."
            reader.check_session()
            with self._lock:
                if self.reader is not reader or self._record is not record or self._version != review_version:
                    return {"ok": False, "error": "The contract or inputs changed. Review setup again."}
                self._core_review = core
                self._review = {"id": uuid4().hex, "sourceVersion": source_version, "contractId": contract_id,
                                "inputs": values, "coreReady": core is not None, "coreUnavailable": unavailable,
                                "coreResuming": bool(core and core.get("resumeSnapshot")),
                                "billingCorrection": core.get("billingCheck") if core else None, **review}
            return {"ok": True}
        except APIError as error:
            return {"ok": False, "error": str(error)}
        finally:
            self._finish()

    def apply_setup(self, review_id):
        self._start("apply_setup")
        try:
            with self._lock:
                review, prepared, reader = self._review, self._core_review, self.reader
                if not self.core_enabled or not reader or not review or review["id"] != review_id or not prepared:
                    return {"ok": False, "error": "Prepare a fresh eligible core setup review before applying."}
                self._review = self._core_review = None
                self._ecm_review = self._ecm_update = self._ecm_plan = None
                result = {"contractId": review["contractId"], "verified": [], "state": "Working"}
                self._core_result = result
                self._notice = "Applying the approved core setup."
            try:
                if self.payments_enabled:
                    current = prepared.get("resumeSnapshot")
                    if current:
                        correction = prepared.get("billingCorrection")
                        if correction:
                            fresh = capture_core_before_apply(reader)
                            if not in_billing_count_scope(fresh) or preview_billing_count(reader, fresh, self._core_journal) != correction:
                                raise APIError("The Billing correction changed. Prepare a fresh review.")
                            current = execute(reader, correction, fresh, correction.approval, self._core_journal)
                        for operation in BEFORE_LEASE:
                            self._record_core_step(result, operation, current)
                    else:
                        for operation, current in apply_core(reader, prepared, self._core_journal, steps=BEFORE_LEASE):
                            self._record_core_step(result, operation, current)
                    with self._lock:
                        coverage = result["billingCheck"]
                        if current.pay_cycle_code == "fortnightly" and (not coverage or coverage["state"] != "verified"):
                            result["verified"].remove(CORE_STEPS["billing"])
                            result["state"] = "Billing needs review"
                            result["error"] = (coverage["message"] if coverage else "Catch-e did not verify the final billing date.")
                            if (coverage and coverage["state"] == "adjustment" and self._record
                                    and in_billing_count_scope(current) and coverage["count"] == coverage["savedCount"] + 1):
                                correction = preview_billing_count(reader, current, self._core_journal)
                                self._refresh_core_record(current, lease_confirmed=False)
                                self._record["inputs"]["financeReference"] = prepared["options"]["finance_reference"]
                                self._core_review = {**prepared, "resumeSnapshot": current, "leaseBinding": current.lease_binding,
                                                     "billingCorrection": correction, "billingCheck": coverage}
                                self._review = {**review, "id": uuid4().hex, "sourceVersion": self._record["sourceVersion"],
                                                "coreResuming": True, "billingCorrection": coverage}
                                result["state"] = "Billing increase ready for approval"
                                result.pop("error", None)
                                self._notice = None
                                return {"ok": True}
                            else:
                                self._clear_contract()
                                self._notice = None
                                if coverage and coverage["state"] == "adjustment":
                                    result["error"] += " The count correction requires a separately verified Catch-e configuration."
                            return {"ok": False}
                        self._lease_resume = {**prepared, "leaseBinding": current.lease_binding}
                        result["state"] = "Waiting for Lease Overridden"
                        self._notice = None
                    return {"ok": True}
                for operation, current in apply_core(reader, prepared, self._core_journal):
                    self._record_core_step(result, operation, current)
                with self._lock:
                    result["state"] = "Core setup verified" if calendar_date(result.get("financeEnd")) else "Finance End needs verification"
            except RateLimitWait:
                with self._lock:
                    self._review, self._core_review = review, prepared
                    result["state"] = "Waiting for Catch-e cooldown"
                return {"ok": False, "resumeAfterCooldown": True}
            except (APIError, OSError) as error:
                with self._lock:
                    result["state"] = "Core setup stopped"
                    result["error"] = str(error) if isinstance(error, APIError) else "A local proof journal could not be written. Reconcile the current contract before retrying."
            with self._lock:
                self._clear_contract()
                self._notice = None
            return {"ok": "error" not in result}
        finally:
            self._finish()

    def _record_core_step(self, result, operation, current):
        with self._lock:
            result["verified"].append(CORE_STEPS[operation])
            result["contractEnd"] = date_value(current.contract["contract_end"])
            result["financeEnd"] = date_value(current.contract["finance_end"])
            result["periodicBillings"] = current.billing["periodic_billings"]
            if operation == "billing":
                result["billingCheck"] = current.coverage
            self._version += 1

    def _refresh_core_record(self, current, *, lease_confirmed):
        contract = current.contract
        billing = current.billing
        cycle = cycle_name(current.pay_cycle_code)
        # ProofReader.capture has verified the quote cycle, unstarted billing and empty arrangement collections.
        eligible = lease_confirmed and payments_eligible(contract, {**billing, "started": "no", "previous": 0,
                                                                  "payCycleCode": current.pay_cycle_code, "billingFlag": "yes"})
        self._version += 1
        self._ecm_review = self._ecm_update = self._ecm_plan = None
        self._record.update(sourceVersion=self._version, billingStarted="no", paymentsEligible=eligible, arrangements=[],
                            billingCheck=current.coverage,
                            rows=setup_rows(contract, billing, cycle, cycle, current.final_billing_date),
                            inputs={"settlementDate": contract["contract_start"], "billingDate": billing["periodic_start_date"],
                                    "financeReference": reference_prefill(contract["finance_ref"])})
        self._sources["contract"].update({key: value for key, value in contract.items() if key in self._sources["contract"]})
        self._sources.update(coreContractVersion=fingerprint(contract), quoteCycle=current.pay_cycle_code, arrangements=[],
                             initialBillings=billing["initial_billings"])
        self._lease_confirmed = self._record["id"] if lease_confirmed else None
        if lease_confirmed:
            self._notice = "Review the Finance arrangement." if eligible else "Core setup verified. Payment review is unavailable for this configuration."

    def confirm_lease(self, contract_id, source_version):
        self._start("confirm_lease")
        try:
            with self._lock:
                record, reader, prepared = self._record, self.reader, self._lease_resume
                if (not self.payments_enabled or not reader or not record
                        or (record["id"], record["sourceVersion"]) != (contract_id, source_version)
                        or not (prepared or record["paymentsEligible"])):
                    return {"ok": False, "error": "The current contract has not reached the Lease Overridden step."}
                if not prepared:
                    self._lease_confirmed = contract_id
                    return {"ok": True}
                self._lease_resume = None
                result = self._core_result
                result["state"] = "Working"
            try:
                for operation, current in apply_core(reader, prepared, self._core_journal, steps=AFTER_LEASE, after_lease=True):
                    self._record_core_step(result, operation, current)
                with self._lock:
                    if calendar_date(result.get("financeEnd")):
                        result["state"] = "Core setup verified"
                        if self._record is record and self.reader is reader:
                            self._refresh_core_record(current, lease_confirmed=True)
                    else:
                        self._clear_contract()
                        result["state"] = "Finance End needs verification"
                return {"ok": True}
            except RateLimitWait:
                with self._lock:
                    self._lease_resume = prepared
                    result["state"] = "Waiting for Catch-e cooldown"
                    result["verified"] = result["verified"][:len(BEFORE_LEASE)]
                return {"ok": False, "resumeAfterCooldown": True}
            except (APIError, OSError) as error:
                with self._lock:
                    self._clear_contract()
                    result["state"] = "Core setup stopped"
                    result["error"] = str(error) if isinstance(error, APIError) else "The local proof journal could not be saved."
                return {"ok": False, "error": result["error"]}
        finally:
            self._finish()

    def review_ecm(self, contract_id, source_version):
        self._start("review_ecm")
        try:
            with self._lock:
                self._ecm_review = self._ecm_update = self._ecm_plan = None
                record, reader, version = self._record, self.reader, self._version
                if (not reader or not record
                        or (record["id"], record["sourceVersion"]) != (contract_id, source_version)):
                    raise APIError("Load the selected contract before reviewing ECM and FBT.")
            contract = reader.entity("contract", contract_id)
            for key in ("quote_id", "driver_id", "client_id"):
                require_link(contract, key)
            quote = self._linked_quote(reader, contract)
            report = capture_ecm_review(reader, contract, quote)
            can_update = known_status_account(self.profile) and hasattr(reader, "send_ecm_once")
            notice = None
            if can_update:
                try:
                    recovered = reconcile_ecm_batch(reader, self._ecm_journal)
                    if recovered:
                        notice = "Verified the saved Lease budgets from the previous attempt."
                except (APIError, OSError) as error:
                    report["issues"].append(str(error) if isinstance(error, APIError) else "Could not read the local Lease journal.")
                    can_update = False
            report["canUpdate"] = can_update
            with self._lock:
                if self.reader is not reader or self._record is not record or self._version != version:
                    raise APIError("The selected contract changed during the ECM review.")
                self._ecm_review = {**report, "sourceVersion": source_version}
            return {"ok": True, "notice": notice}
        except APIError as error:
            return {"ok": False, "error": str(error)}
        finally:
            self._finish()

    def preview_ecm_update(self, contract_id, source_version, period, scope, lease_confirmed, payroll_confirmed):
        self._start("preview_ecm_update")
        try:
            with self._lock:
                self._ecm_plan = self._ecm_update = None
                report, record, reader, version = self._ecm_review, self._record, self.reader, self._version
                if (not report or not report["canUpdate"] or not reader or not record
                        or (record["id"], record["sourceVersion"]) != (contract_id, source_version)
                        or not lease_confirmed):
                    raise APIError("Review ECM for the selected contract and confirm Lease Overridden was unticked.")
            reconcile_ecm_batch(reader, self._ecm_journal)
            batch = prepare_ecm_batch(reader, period, scope, billing_dates_confirmed=payroll_confirmed)
            with self._lock:
                if self.reader is not reader or self._record is not record or self._version != version:
                    raise APIError("The selected contract changed during the Lease budget preview.")
                self._ecm_plan = batch
                self._ecm_update = {"id": uuid4().hex, "sourceVersion": source_version, **batch.preview()}
            return {"ok": True}
        except (APIError, OSError) as error:
            return {"ok": False, "error": str(error) if isinstance(error, APIError) else "Could not verify the local Lease update journal."}
        finally:
            self._finish()

    def apply_ecm_update(self, review_id):
        self._start("apply_ecm_update")
        try:
            with self._lock:
                batch, update, record, reader = self._ecm_plan, self._ecm_update, self._record, self.reader
                if (not batch or not update or update.get("id") != review_id or not reader or not record
                        or record["sourceVersion"] != update["sourceVersion"]):
                    raise APIError("Prepare a fresh Lease budget preview before applying.")
                self._ecm_update = self._ecm_plan = self._ecm_review = None
                self._payroll_review = self._payroll_input = None
            with catch_e_pacing(1.6 if len(batch.plans) > 1 else 0.5):
                verified = execute_ecm_batch(reader, batch, batch.approval, self._ecm_journal)
            try:
                contract = reader.entity("contract", record["id"])
                quote = self._linked_quote(reader, contract)
                report = capture_ecm_review(reader, contract, quote)
            except APIError as error:
                return {"ok": True, "notice": f"Verified {len(verified)} Lease periods. FBT read-back is unavailable. {error}"}
            with self._lock:
                self._ecm_review = {**report, "sourceVersion": record["sourceVersion"], "canUpdate": True}
            count = len(verified)
            affected = {f"{entry['year']}-03-31" for entry in batch.updates}
            checked = [entry for entry in report["years"] if entry["ending"] in affected]
            positive = [entry["ending"][:4] for entry in checked if entry["shortfalls"]]
            missing = sorted(affected - {entry["ending"] for entry in checked if not entry["incomplete"]})
            notices = [f"Verified Employee Contribution and ECM Clearing for {count} billing {'period' if count == 1 else 'periods'}."]
            if positive:
                notices.append(f"Catch-e still shows a post-tax shortfall for FBT {'year' if len(positive) == 1 else 'years'} ending {', '.join(positive)}.")
            if missing:
                notices.append("The FBT cross-check is incomplete for " + ", ".join(day[:4] for day in missing) + ".")
            if not positive and not missing:
                notices.append("Catch-e reported no positive fringe benefit for the updated FBT years.")
            return {"ok": True, "notice": " ".join(notices)}
        except (APIError, OSError) as error:
            return {"ok": False, "error": str(error) if isinstance(error, APIError) else "Check the local Lease journal before updating again."}
        finally:
            self._finish()

    def review_payment_variances(self, contract_id, source_version):
        self._start("review_payment_variances")
        try:
            reader, record = self.reader, self._record
            if not reader or not record or (record["id"], record["sourceVersion"]) != (contract_id, source_version):
                raise APIError("Load the contract before reviewing payment variances.")
            contract = reader.entity("contract", contract_id)
            quote = self._linked_quote(reader, contract)
            results = review_variances(reader, contract_id, quote)
            return {"ok": True, "paymentVariances": results}
        except APIError as error:
            return {"ok": False, "error": str(error)}
        finally:
            self._finish()

    def review_payroll(self, contract_id, source_version, choose_input):
        self._start("review_payroll")
        try:
            with self._lock:
                record, reader = self._record, self.reader
                if (not reader or not record or
                        (record["id"], record["sourceVersion"]) != (contract_id, source_version)):
                    raise APIError("Load the selected contract before preparing payroll advice.")
            source = choose_input()
            if source is None:
                return {"ok": True}
            with self._lock:
                self._payroll_review = self._payroll_input = None
            digest = workbook_digest(source)
            workbook = excel_workbook(source)
            if workbook_digest(source) != digest:
                raise APIError("The workbook changed while being read. Save it and select it again.")
            contract = reader.entity("contract", contract_id)
            advices = lease_advice(reader, contract, self._linked_quote(reader, contract), workbook)
            with self._lock:
                if self.reader is not reader or self._record is not record:
                    raise APIError("The selected contract changed during payroll review.")
                self._payroll_input = (source, digest)
                self._payroll_review = {"id": uuid4().hex, "sourceVersion": source_version,
                                        "filename": source.name, "advices": advices}
            return {"ok": True}
        except (APIError, OSError) as error:
            return {"ok": False, "error": str(error) if isinstance(error, APIError) else "Could not read the selected workbook."}
        finally:
            self._finish()

    def save_payroll_pdf(self, review_id, year, choose_output):
        self._start("save_payroll_pdf")
        try:
            with self._lock:
                review, record, reader = self._payroll_review, self._record, self.reader
                if (not review or not record or not reader or review["id"] != review_id or
                        review["sourceVersion"] != record["sourceVersion"]):
                    raise APIError("Review payroll deductions for this contract before saving a PDF.")
                advice = next((entry for entry in review["advices"] if entry["year"] == year), None)
                if advice is None:
                    raise APIError("Choose a reviewed FBT year.")
                source, digest = self._payroll_input
            contract_id = record["id"]
            destination = choose_output(f"{contract_id} Payroll Advice {year - 1}-{year}.pdf")
            if destination is None:
                return {"ok": True}
            return {"ok": True, "notice": "Saved " + export_pdf(source, digest, advice, destination)}
        except (APIError, OSError) as error:
            return {"ok": False, "error": str(error) if isinstance(error, APIError) else "Could not save the PDF to the selected folder."}
        finally:
            self._finish()

    def review_payment(self, contract_id, source_version, operation):
        self._start("review_payment")
        try:
            with self._lock:
                self._payment_review = self._payment_plan = None
                record, reader = self._record, self.reader
                version = self._version
                if (not self.payments_enabled or self._lease_confirmed != contract_id or operation not in PAYMENT_OPERATIONS
                        or not reader or not record or not record["paymentsEligible"]
                        or (record["id"], record["sourceVersion"]) != (contract_id, source_version)):
                    raise APIError("Load the contract and confirm the manual Lease Overridden step before reviewing payments.")
                predecessors = {"management-fee": ("finance",), INSURANCE: ("finance", "management-fee")}
                required = {kind: self._verified_payments.get(kind) for kind in predecessors.get(operation, ())}
                if operation == INSURANCE and record["insuranceFollowUp"] != "provider-arranged":
                    raise APIError("Review the linked quote for provider-arranged cover.")
                if not all(required.values()):
                    raise APIError("Verify " + " and ".join(PAYMENT_OPERATIONS[kind][0] for kind in required)
                                   + " before reviewing " + PAYMENT_OPERATIONS[operation][0] + ".")
                if operation == "finance":
                    self._verified_payments.clear()
                elif operation == "management-fee":
                    self._verified_payments.pop(INSURANCE, None)
            current = reader.capture_payments(operation)
            for kind, arrangement_id in required.items():
                matches = matching_headers(current, kind)
                if len(matches) != 1 or (matches[0]["payment_type"], matches[0]["status_flag"],
                                        record_id(matches[0]["contract_payment_structure_id"])) != (kind, "active", arrangement_id):
                    with self._lock:
                        self._verified_payments.clear()
                    raise APIError("The verified " + PAYMENT_OPERATIONS[kind][0] + " arrangement changed. Review payments again.")
            plan = payment_plan(reader, current, operation)
            with payment_lock(self._payment_journal, plan):
                result = inspect_payment(reader, plan, current, self._payment_journal)
                if not result:
                    check_other_attempt(plan, self._payment_journal)
            reviewed = {"id": uuid4().hex, "sourceVersion": source_version, "contractId": contract_id,
                        "type": operation, "result": result, "ready": False}
            supported = in_payment_creation_scope(plan)
            if not result:
                reviewed["ready"] = supported
                reviewed["proposal"] = preview_payment(plan, current)
                for key in ("method", "path", "body"):
                    del reviewed["proposal"][key]
                if not supported:
                    reviewed["notice"] = (unsupported_payment_term(operation, plan.expected["term"])
                                          or "This payment configuration still requires a controlled Catch-e proof.")
            with self._lock:
                if self._record is not record or self.reader is not reader or self._version != version:
                    raise APIError("The selected contract changed during the payment review.")
                self._payment_plan = plan if reviewed["ready"] else None
                self._payment_review = reviewed
                if result:
                    self._verified_payments[operation] = result["structureId"]
            return {"ok": True}
        except (APIError, OSError) as error:
            return {"ok": False, "error": str(error) if isinstance(error, APIError)
                    else "The local payment journal could not be read. Reconcile it before continuing."}
        finally:
            self._finish()

    def apply_payment(self, review_id):
        self._start("apply_payment")
        try:
            with self._lock:
                review, plan, reader = self._payment_review, self._payment_plan, self.reader
                if (not self.payments_enabled or not review or review["id"] != review_id
                        or not review["ready"] or not plan or not reader):
                    return {"ok": False, "error": "Prepare a fresh eligible payment review before creating the arrangement."}
                self._payment_plan = None
                self._payment_review = {**review, "ready": False}
                self._ecm_review = self._ecm_update = self._ecm_plan = None
            try:
                result = execute_payment(reader, plan, plan.approval, self._payment_journal)
            except (APIError, OSError) as error:
                with self._lock:
                    self._payment_review = None
                return {"ok": False, "error": str(error) if isinstance(error, APIError)
                        else "The local payment journal could not be saved. Review the current result before any repeat."}
            with self._lock:
                self._payment_review = {**review, "ready": False, "proposal": None, "result": result, "created": True}
                self._verified_payments[plan.operation] = result["structureId"]
                if self._record and self._record["arrangements"] is not None:
                    self._record["arrangements"].append(
                        {"id": result["structureId"], "type": PAYMENT_OPERATIONS[plan.operation][0], "status": "active",
                         "interval": "Monthly", "periods": result["total"], "deferred": result["deferred"],
                         "firstDue": result["firstDue"], "finalDue": result["finalDue"], "supplier": result["supplier"],
                         "schedule": result["schedule"], "scheduleRequested": True})
                self._review = self._core_review = None
            return {"ok": True}
        finally:
            self._finish()

    def close(self):
        with self._lock:
            if self.reader:
                self.reader.close()
            self.reader = None
            self._clear_contract()
            self._core_result = None
            self._state = "disconnected"
