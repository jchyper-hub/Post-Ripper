"""Prepare and verify the scoped Catch-e payment arrangements."""

import json
import os
import re
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.request import Request
from uuid import uuid4

from catch_e_client import APIError, IdentityError, identifier, invalid_number, strict_object
from contract_setup import (CYCLES, LIFE_STATUSES, PAYMENT_GROUPS, arrangement_header_matches, arrangement_matches, calendar_date, finance_terms,
                            integer, known_status_account, money, money_text, net_variance, next_month, payment_variance,
                            record_id, registration_anniversary, schedule_complete, schedule_rows, valid_reference)
from core_setup import (INITIAL_BILLING_REQUIRED, initial_billing_draft, BILLING_FIELDS, BUDGET_FIELDS, CONTRACT_FIELDS, TARGET_STATUSES, ProofReader, fields,
                        fingerprint, journal_path, record_result, unset)


PATH = "/fm/contract/payment-structures"
INSURANCE = "comprehensive-insurance"
PAYMENT_OPERATIONS = {**PAYMENT_GROUPS, INSURANCE: ("Comprehensive Insurance", "INS")}
SCOPE = {kind: {kind} for kind in PAYMENT_OPERATIONS}
SCOPE["finance"].add("finance-principal-interest")
INSURANCE_CLASSES = {"INS": "800009", "FSL": "800068", "INSFEE": "800069", "ISD": "800082"}
INSURANCE_FIELDS = ("supplier_id_insurer policy_owner_type insurance_type insurance_start insurance_term insurance_renewal "
                    "insurance_base insurance_fire_service_levy insurance_broker_fee_monthly insurance_stamp_duty "
                    "insurance_customer_annual insurance_self_billing").split()
QUOTE_INSURANCE_FIELDS = ("supplier_id included_flag billing_type fund_1st_year_flag cost fire_service_levy broker_fee_monthly "
                          "stamp_duty annual_insurance insurance_type_id").split()
HEADER_FIELDS = ("contract_payment_structure_id contract_id supplier_id payment_type payment_interval due_day "
                 "total_payments periods_deferred first_payment_due final_payment_due payment_stop_date_flag "
                 "payment_stop_date payment_on_hold_date_flag payment_on_hold_date status_flag").split()
DETAIL_FIELDS = HEADER_FIELDS + ["supplier_reference", "payee_payment_method_id", "driver_bank_account_id"]
FRESH_CONTRACT_FIELDS = [key for key in CONTRACT_FIELDS if key != "last_edit"] + [
    "csd_rate", "payment_stop_date_flag", "payment_stop_date", "payment_on_hold_date_flag", "payment_on_hold_date"]
QUOTE_FIELDS = ("quote_id driver_id client_id posting_map_id supplier_id_financier term periods_deferred "
                "finance_pmt_net finance_pmt_gst").split()
COMMON_KEYS = {"contract_id", "payment_type", "supplier_id", "payment_interval", "due_day", "total_payments", "first_payment_due"}
TYPE_KEYS = {"finance": {"amounts", "first_payment", "first_gst", "regular_gst", "periods_deferred"},
             "management-fee": {"amounts", "amount_gst"}, INSURANCE: {"amounts", "amount_gst"}}
SUPPORTED_PAYMENT_TERMS = (12, 24, 48, 60)
# Posting map, posting class, deferral, contract deferral, billing cycle, GST method, positive GST.
# The public build has no verified account-specific configurations.
PAYMENT_CREATION_CONFIGURATIONS = {}
VALIDATION_LABELS = {
    "contract_id": "Contract", "payment_type": "Payment type", "supplier_id": "Payee",
    "payment_interval": "Frequency", "due_day": "Due day", "total_payments": "Total periods",
    "first_payment_due": "First due date", "periods_deferred": "Deferred periods",
    "supplier_reference": "Supplier reference", "finance_ref": "Finance reference",
    "amounts": "Net amount", "amounts.FIN": "Regular Finance net", "amounts.MFEE": "Management Fee net",
    "amount_gst": "GST", "first_payment": "First payment net", "first_gst": "First payment GST",
    "regular_gst": "Regular payment GST",
}


class PaymentValidationError(APIError):
    def __init__(self, issues):
        self.issues = issues
        details = ", ".join(f"{VALIDATION_LABELS.get(field, 'Arrangement')} ({code})" for field, code in issues)
        message = "Catch-e rejected the payment request (HTTP 422)."
        if details:
            message += f" Check {details}."
        else:
            message += " Catch-e did not return a usable field or validation code."
        super().__init__(message + " Review the payment again to check for an arrangement.", 422)


def validation_issues(error):
    """Extract the documented item validation keys without exposing vendor message text."""
    try:
        if error.headers is None:
            return []
        content_type = error.headers.get_content_type()
        if content_type != "application/json" and not content_type.endswith("+json"):
            return []
        raw = error.read(8193)
        if len(raw) > 8192:
            return []
        result = json.loads(raw, object_pairs_hook=strict_object, parse_constant=invalid_number)
    except (OSError, ValueError, HTTPException):
        return []
    messages = result.get("validation_messages") if isinstance(result, dict) else None
    item = messages.get("0") if isinstance(messages, dict) else None
    if not isinstance(item, dict):
        return []
    issues = []
    for field, value in item.items():
        if field in VALIDATION_LABELS and isinstance(value, dict):
            issues.extend((field, code) for code, message in value.items()
                          if isinstance(message, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", code))
        elif isinstance(value, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", field):
            issues.append(("", field))
    return issues[:8]


def cents(value, *, positive=False):
    amount = money(value)
    if (amount is None or amount < 0 or (positive and amount == 0)
            or amount != amount.quantize(Decimal("0.01")) or Decimal(str(float(amount))) != amount):
        raise APIError("A required payment amount or GST is missing or unsupported.")
    return amount


def unrestricted(row):
    return (all(row.get(key) in (None, "no") for key in ("payment_stop_date_flag", "payment_on_hold_date_flag"))
            and all(unset(row.get(key)) for key in ("payment_stop_date", "payment_on_hold_date")))


@dataclass(frozen=True)
class PaymentSnapshot:
    contract: dict
    billing: dict
    quote: dict
    financier: dict
    posting_map: dict
    internal: str | None
    budgets: dict
    arrangements: list

    @property
    def sources(self):
        # Preserve existing journal fingerprints when the quote and driver cycles agree.
        billing = {key: value for key, value in self.billing.items() if key not in ("payCycleCode", "billingFlag")}
        billing.update(driverCycle=self.billing["payCycleCode"], driverBillingFlag=self.billing["billingFlag"])
        return fingerprint([self.contract, billing, self.quote, self.financier, self.posting_map, self.internal, self.budgets])

    @property
    def version(self):
        return fingerprint([self.sources, self.arrangements])


@dataclass(frozen=True)
class PaymentPlan:
    environment: str
    client_id: str
    contract_id: str
    operation: str
    version: str
    payload: dict
    expected: dict

    @property
    def approval(self):
        return fingerprint([self.environment, self.client_id, self.contract_id, self.operation,
                            self.version, self.payload, self.expected])

    @property
    def effect(self):
        return fingerprint([self.payload, self.expected])


class PaymentReader(ProofReader):
    def allows_request(self, method, path, form=None):
        return (super().allows_request(method, path, form)
                or (method == "GET" and form is None
                    and (bool(re.fullmatch(PATH + r"/[1-9][0-9]{0,9}", path))
                         or bool(re.fullmatch(rf"/fm/contract/budgets\?contract_id={self.contract_id}"
                                              r"&posting_class_code=INS&page_size=25&page=(?:[1-9]|1[0-9]|20)", path)))))

    def capture_payments(self, operation):
        if operation not in PAYMENT_OPERATIONS or not known_status_account(self.profile):
            raise APIError("Payment setup requires the verified Live account and a supported payment type.")
        target = identifier(self.contract_id)
        contract_fields = FRESH_CONTRACT_FIELDS + INSURANCE_FIELDS if operation == INSURANCE else FRESH_CONTRACT_FIELDS
        contract = fields(self.entity("contract", target), contract_fields)
        links = {key: record_id(contract[key]) for key in ("quote_id", "driver_id", "client_id")}
        if not all(links.values()):
            raise IdentityError("The contract lacks verified quote, driver or employer links.")
        quote = self.entity("quote", links["quote_id"])
        driver = self.entity("driver", links["driver_id"])
        if (record_id(driver.get("client_id")) != links["client_id"]
                or any(record_id(quote.get(key)) != value for key, value in links.items())):
            raise IdentityError("The contract, driver and linked quote disagree.")
        billing = self.billing(target)
        structure = billing.get("billing_structure")
        if isinstance(structure, dict) and initial_billing_draft(contract, structure):
            raise APIError(INITIAL_BILLING_REQUIRED)
        cycle_id = record_id(quote.get("pay_cycle_id"))
        if not cycle_id or cycle_id != record_id(contract.get("pay_cycle_id")):
            raise APIError("The configured billing cycle must match the linked quote.")
        cycle = self.entity("pay_cycle", cycle_id)
        structure = billing.get("billing_structure")
        if not isinstance(structure, dict):
            raise APIError("The configured billing structure could not be verified.")
        billing = {**fields(structure, BILLING_FIELDS), "started": billing.get("billing_started_flag", billing.get("billing_started")),
                   "previous": billing.get("previous_period"), "payCycleCode": cycle.get("pay_cycle_code"),
                   "billingFlag": cycle.get("billing_flag")}
        contract_map, quote_map = record_id(contract["posting_map_id"]), record_id(quote.get("posting_map_id"))
        if not contract_map or contract_map != quote_map:
            raise APIError("The contract and linked quote posting maps must match.")
        posting_map = fields(self.posting_map(contract_map), ("posting_map_id", "gst_on_finance_payment_method"))
        quote_budgets = quote.get("budgets")
        selected = fields(quote, QUOTE_FIELDS)
        budget_codes = ("INS",) if operation == INSURANCE else self.PAYMENT_CLASSES
        selected["budgets"] = {code: fields(quote_budgets[code], ("posting_class_id", "amount_net", "amount_gst"))
                               for code in budget_codes if isinstance(quote_budgets, dict)
                               and isinstance(quote_budgets.get(code), dict)}
        financier, internal = {}, None
        if operation == "finance":
            supplier_id = record_id(contract["financier_id"])
            if supplier_id:
                financier = fields(self.entity("supplier", supplier_id), ("supplier_id", "status"))
        elif operation == "management-fee":
            internal = self.internal_supplier()
        else:
            quoted_insurance = quote.get("insurance")
            selected["insurance"] = fields(quoted_insurance if isinstance(quoted_insurance, dict) else {}, QUOTE_INSURANCE_FIELDS)
            selected["policy_owner_type"] = quote.get("policy_owner_type")
            insurer = record_id(selected["insurance"]["supplier_id"])
            if insurer:
                selected["insurer"] = fields(self.entity("supplier", insurer),
                                             ("supplier_id", "supplier_code", "supplier_type", "status"))
        page_size = 25 if operation == INSURANCE else 100
        budgets = {code: sorted((fields(row, BUDGET_FIELDS) for row in self.budgets(target, code, page_size=page_size)),
                                key=lambda row: str(row["id"])) for code in budget_codes}
        arrangements = sorted((fields(row, HEADER_FIELDS) for row in self.arrangements(target)),
                              key=lambda row: str(row["contract_payment_structure_id"]))
        if any(not isinstance(row["payment_type"], str) or not row["payment_type"] for row in arrangements):
            raise APIError("An existing payment arrangement has an unverified payment type.")
        if fields(self.entity("contract", target), contract_fields) != contract:
            raise APIError("The contract changed during payment review. Reload and review again.")
        return PaymentSnapshot(contract, billing, selected, financier, posting_map, internal, budgets, arrangements)

    def payment_structure(self, structure_id):
        result = self._request("GET", PATH + "/" + identifier(structure_id))
        if (record_id(result.get("contract_payment_structure_id")) != structure_id
                or record_id(result.get("contract_id")) != self.contract_id):
            raise IdentityError("The payment arrangement detail does not match the selected contract and arrangement.")
        return fields(result, DETAIL_FIELDS)

    def send_payment_once(self, plan):
        self.check_session()
        scope = (self.profile.environment, self.client_id, self.contract_id)
        if not known_status_account(self.profile) or scope != (plan.environment, plan.client_id, plan.contract_id):
            raise IdentityError("The approved payment does not match the verified Live account and contract.")
        body = plan.payload
        keys = TYPE_KEYS.get(plan.operation)
        codes = set(INSURANCE_CLASSES) if plan.operation == INSURANCE else {PAYMENT_OPERATIONS[plan.operation][1]} if keys else set()
        if (keys is None or set(body) != COMMON_KEYS | keys or body["contract_id"] != self.contract_id
                or body["payment_type"] != plan.operation or body["payment_interval"] != "monthly"
                or record_id(body["supplier_id"]) is None
                or not isinstance(body["amounts"], dict) or set(body["amounts"]) != codes):
            raise APIError("The approved payment payload is outside the supported scope.")
        request = Request(self.BASE + PATH, data=payment_body(plan).encode("utf-8"), method="POST",
                          headers={"Client-Id": self.client_id, "Authorization": "Bearer " + self.token,
                                   "Accept": "application/vnd.catch-e-api.v1+json", "Content-Type": "application/json",
                                   "Time-Zone": "Australia/Sydney"})
        try:
            with self.transport(self, request, timeout=35) as response:
                raw = response.read(self.MAX_RESPONSE + 1)
                content_type, status = response.headers.get_content_type(), response.status
        except HTTPError as error:
            status = error.code
            with error:
                if status == 422:
                    raise PaymentValidationError(validation_issues(error)) from None
            if status == 401:
                self.close()
            raise APIError(f"Catch-e returned HTTP {status} for payment creation. Reconcile the outcome before any repeat.", status) from None
        except (URLError, TimeoutError, OSError):
            raise APIError("Catch-e did not return a complete payment receipt. The write outcome requires reconciliation.") from None
        if (status != 201 or len(raw) > self.MAX_RESPONSE
                or (content_type != "application/json" and not content_type.endswith("+json"))):
            raise APIError("Catch-e returned an unexpected payment receipt. Reconcile the outcome.")
        try:
            result = json.loads(raw, object_pairs_hook=strict_object, parse_constant=invalid_number)
        except (ValueError, UnicodeError):
            raise APIError("Catch-e returned an unreadable payment receipt. Reconcile the outcome.") from None
        created = result.get("created") if isinstance(result, dict) else None
        if (not isinstance(created, list) or len(created) != 1 or not isinstance(created[0], dict)
                or result.get("error") or result.get("success") is False):
            raise APIError("Catch-e did not return one unambiguous payment receipt. Reconcile the outcome.")
        item = created[0]
        structure_id = record_id(item.get("contract_payment_structure_id"))
        periods = integer(item.get("periods"), 1)
        if (record_id(item.get("contract_id")) != self.contract_id or item.get("payment_type") != plan.operation
                or item.get("posting_class_code") not in (None, "") or not structure_id or periods != plan.expected["actual"]):
            raise APIError("The returned arrangement or period count could not be tied to the approved payment.")
        return {"structureId": structure_id, "periods": periods, "httpStatus": status}


def payment_body(plan):
    return json.dumps([plan.payload], ensure_ascii=True, indent=2, allow_nan=False)


def verify_core(contract, billing):
    start = calendar_date(contract["contract_start"])
    end, finance_end = (calendar_date(contract[key]) for key in ("contract_end", "finance_end"))
    first_billing = calendar_date(billing["periodic_start_date"])
    if (any(record_id(contract[key]) != value for key, value in TARGET_STATUSES.items())
            or not start or start.year >= 9999 or not end or end < start or not finance_end or finance_end < start
            or not first_billing or not start <= first_billing <= end
            or billing["payCycleCode"] != billing["billing_interval"] or billing["billingFlag"] != "yes"
            or billing["payment_method"] != "eft" or integer(billing["initial_billings"]) != 0
            or not integer(billing["periodic_billings"], 1) or billing["total_billings"] != billing["periodic_billings"]
            or billing["started"] != "no" or integer(billing["previous"]) != 0 or integer(contract["billing_deferred"]) != 0
            or contract["finance_start"] != start.isoformat() or contract["finance_advance_arrears"] != "arrears"
            or contract["finance_pmt_first_date"] != next_month(start, 20).isoformat() or contract["finance_due_day"] != 20
            or contract["report_finance_payments_flag"] != "yes" or unset(contract["finance_ref"])
            or contract["start_odometer_date"] != start.isoformat()
            or contract["reg_renewal"] != registration_anniversary(start).isoformat()):
        raise APIError("Payment creation requires verified Active and Settled core setup, unstarted EFT billing and matching Vehicle and Finance dates.")
    if not unrestricted(contract):
        raise APIError("Catch-e reports a contract payment hold or stop. Reconcile it before payment creation.")
    return start


def payment_plan(reader, snapshot, operation, *, proof_count=None):
    contract, quote = snapshot.contract, snapshot.quote
    start = verify_core(contract, snapshot.billing)
    _, code = PAYMENT_OPERATIONS[operation]
    term = integer(contract["term"], 1)
    if not term or term > 500 or term != integer(quote["term"], 1):
        raise APIError("The contract and linked quote need a matching term within the supported schedule bounds.")
    contract_deferral = integer(contract["periods_deferred"])
    if contract_deferral is None or contract_deferral >= term or contract_deferral != integer(quote["periods_deferred"]):
        raise APIError("The contract and linked quote need a matching payment deferral.")
    class_budget = quote["budgets"].get(code, {})
    class_id = record_id(class_budget.get("posting_class_id"))
    budgets = snapshot.budgets[code]
    budget_count = snapshot.billing["periodic_billings"]
    if (not class_id or len(budgets) != budget_count
            or {integer(row["billing_period"], 1) for row in budgets} != set(range(1, budget_count + 1))
            or any(record_id(row["posting_class_id"]) != class_id or row["billing_type_flag"] != "periodic"
                   or row["status_flag"] not in LIFE_STATUSES or money(row["amount_net"]) is None
                   or money(row["amount_gst"]) is None for row in budgets)):
        raise APIError(f"The complete same-class {code} billing budgets could not be verified.")
    insurance_components = None
    if operation == "finance":
        terms = finance_terms(contract, quote, snapshot.financier, snapshot.posting_map)
        if terms["issues"]:
            raise APIError(" ".join(terms["issues"]))
        if (not unset(contract["csd_rate"]) and money(contract["csd_rate"]) != 0) or terms["deferral"] > 255:
            raise APIError("This Finance configuration is outside the supported standard FIN scope.")
        if not isinstance(contract["finance_ref"], str) or not valid_reference(contract["finance_ref"]):
            raise APIError("The existing Finance reference is outside the supported payment field length.")
        supplier, deferral, day = terms["supplier"], terms["deferral"], 20
        first_net, net = cents(terms["initial"], positive=True), cents(terms["regular"], positive=True)
        first_gst, gst = cents(terms["initialGst"]), cents(terms["regularGst"])
        specific = {"amounts": {"FIN": float(net)}, "periods_deferred": deferral, "first_payment": float(first_net),
                    "first_gst": float(first_gst), "regular_gst": float(gst)}
        count = term
    elif operation == "management-fee":
        supplier, deferral, day = snapshot.internal, 0, 1
        if not supplier:
            raise APIError("The unique active INTERNAL supplier could not be verified.")
        if proof_count is not None and proof_count != term:
            raise APIError("The nominated Management Fee proof count does not match the contract term. Reconcile the count source.")
        count = term
        first_net = net = cents(class_budget.get("amount_net"), positive=True)
        first_gst = gst = cents(class_budget.get("amount_gst"))
        specific = {"amounts": {"MFEE": float(net)}, "amount_gst": float(gst)}
    else:
        supplier, insurance_components = insurance_components_for(contract, quote, class_budget, term, start)
        count, deferral, day = term, 0, 1
        first_net = net = sum(value[0] for value in insurance_components.values())
        first_gst = gst = sum(value[1] for value in insurance_components.values())
        specific = {"amounts": {code: float(amount[0]) for code, amount in insurance_components.items()},
                    "amount_gst": float(gst)}
    first = start if insurance_components else next_month(start, day)
    try:
        final = first if count - deferral == 1 and insurance_components else next_month(first, day, count - deferral - 1)
    except ValueError:
        raise APIError("The last expected payment falls outside the supported calendar.") from None
    payload = {"contract_id": reader.contract_id, "payment_type": operation, "supplier_id": supplier,
               "payment_interval": "monthly", "due_day": day, "total_payments": count,
               "first_payment_due": first.isoformat(), **specific}
    expected = {"supplier": supplier, "first": first, "final": final, "day": day, "term": count, "deferral": deferral,
                "firstAmount": (first_net, first_gst), "regularAmount": (net, gst), "actual": count - deferral,
                "classId": class_id, "postingMap": record_id(contract["posting_map_id"]),
                "gstMethod": snapshot.posting_map["gst_on_finance_payment_method"],
                "contractDeferral": contract_deferral, "billingCycle": snapshot.billing["billing_interval"]}
    if insurance_components:
        expected["components"] = insurance_components
    return PaymentPlan(reader.profile.environment, reader.client_id, reader.contract_id, operation, snapshot.version,
                       payload, expected)


def insurance_components_for(contract, quote, class_budget, term, start):
    cover = quote["insurance"]
    supplier = quote.get("insurer", {})
    supplier_id = record_id(supplier.get("supplier_id"))
    if (not supplier_id or supplier_id != record_id(contract["supplier_id_insurer"])
            or supplier_id != record_id(cover["supplier_id"]) or supplier.get("supplier_code") != "SAMPLE-INSURER"
            or supplier.get("status") != "Active" or supplier.get("supplier_type") != "insurer"
            or quote["policy_owner_type"] != "insurer_internal" or contract["policy_owner_type"] != "insurer_internal"
            or contract["insurance_type"] != "Comprehensive" or cover["included_flag"] != "yes"):
        raise APIError("The contract and linked quote need matching Provider-arranged Comprehensive Insurance with active provider.")
    if (cover["billing_type"] != "monthly" or cover["fund_1st_year_flag"] != "no"
            or record_id(cover["insurance_type_id"]) != "800004"
            or contract["insurance_self_billing"] != "no" or contract["insurance_term"] not in (0, term)
            or not (unset(contract["insurance_start"]) or contract["insurance_start"] == start.isoformat())
            or record_id(class_budget.get("posting_class_id")) != INSURANCE_CLASSES["INS"]):
        raise APIError("The insurance dates, funding or posting configuration are outside the provider proof scope.")
    net = {code: cents(cover[field], positive=code == "INS")
           for code, field in (("INS", "cost"), ("FSL", "fire_service_levy"), ("INSFEE", "broker_fee_monthly"), ("ISD", "stamp_duty"))}
    contract_net = {code: cents(contract[field]) for code, field in
                    (("INS", "insurance_base"), ("FSL", "insurance_fire_service_levy"),
                     ("INSFEE", "insurance_broker_fee_monthly"), ("ISD", "insurance_stamp_duty"))}
    if (net["INSFEE"] != 0 or net != contract_net or sum(net.values()) != cents(class_budget.get("amount_net"))
            or sum(net.values()) * 12 != cents(cover["annual_insurance"])):
        raise APIError("The quoted premium, levy and duty must match the contract and bundled insurance budget. Broker fees need separate proof.")
    def gst(amount):
        return (amount / 10).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    levy_gst = gst(net["FSL"])
    premium_gst = gst(net["INS"] + net["FSL"]) - levy_gst
    return supplier_id, {code: (amount, tax) for (code, amount), tax in
                         zip(net.items(), (premium_gst, levy_gst, Decimal(0), Decimal(0)))}


def in_payment_creation_scope(plan):
    e = plan.expected
    if (e["term"] not in SUPPORTED_PAYMENT_TERMS or not isinstance(e["billingCycle"], str)
            or e["billingCycle"] not in CYCLES):
        return False
    configuration = (e["postingMap"], e["classId"], e["deferral"], e["contractDeferral"],
                     e["gstMethod"], e["regularAmount"][1] > 0)
    return configuration == PAYMENT_CREATION_CONFIGURATIONS.get(plan.operation)


def unsupported_payment_term(operation, term):
    term = integer(term, 1)
    if term is None or term in SUPPORTED_PAYMENT_TERMS:
        return None
    allowed = ", ".join(map(str, SUPPORTED_PAYMENT_TERMS[:-1]))
    payment = PAYMENT_OPERATIONS[operation][0]
    return (f"{payment} creation is unavailable for this {term}-month lease. "
            f"Supported terms are {allowed} and {SUPPORTED_PAYMENT_TERMS[-1]} months.")


def matching_headers(snapshot, operation):
    return [row for row in snapshot.arrangements if row["payment_type"] in SCOPE[operation]]


def read_payment(reader, plan, after, structure_id=None):
    matches = matching_headers(after, plan.operation)
    if len(matches) != 1 or matches[0]["payment_type"] != plan.operation or matches[0]["status_flag"] != "active":
        raise APIError("Existing payment arrangements are missing, conflicting, inactive or ambiguous. Reconcile them.")
    header = matches[0]
    found = record_id(header["contract_payment_structure_id"])
    if not found or (structure_id is not None and structure_id != found):
        raise APIError("The payment arrangement returned by Catch-e does not match the approved receipt.")
    detail = reader.payment_structure(found)
    if any(detail.get(key) != value for key, value in header.items() if key != "final_payment_due"):
        raise APIError("The payment arrangement list and detail disagree. Reconcile the result.")
    expected = plan.expected
    insurance = plan.operation == INSURANCE
    page_size = 25 if insurance else 100
    schedule = sorted(reader.schedule(found, page_size=page_size), key=lambda row: (str(row.get("payment_period_no")).zfill(4),
                                                               str(row.get("payment_period_item_no")), str(row.get("posting_class_id"))))
    matches_schedule = (insurance_schedule_matches(detail, schedule, expected) if insurance else
                        arrangement_matches(detail, schedule, expected,
                                            schedule_complete(schedule, expected["classId"], expected["actual"])))
    stated_finals = [row["final_payment_due"] for row in (header, detail) if not unset(row["final_payment_due"])]
    if (not matches_schedule
            or any(value != expected["final"].isoformat() for value in stated_finals)
            or any(row.get("payment_period_item_no") != 1 for row in schedule)):
        raise APIError("Catch-e's arrangement or generated schedule differs from the reviewed dates, amounts, GST, counts or hold settings.")
    reference_matched = None
    if plan.operation == "finance":
        reference_matched = detail["supplier_reference"] == after.contract["finance_ref"]
        if not reference_matched:
            raise APIError("The native Finance arrangement did not read back the existing contract's supplier reference.")
    if any(not unset(detail[key]) and str(detail[key]) != "0" and not record_id(detail[key])
           for key in ("payee_payment_method_id", "driver_bank_account_id")):
        raise APIError("Catch-e returned unrecognized native payee settings.")
    _, code = PAYMENT_OPERATIONS[plan.operation]
    payment_net = sum(money(row["amount_net"]) for row in schedule)
    if insurance:
        budget_amounts = [money(row["amount_net"]) for row in after.budgets[code]]
        variance = net_variance(sum(budget_amounts), payment_net) if budget_amounts and None not in budget_amounts else None
    else:
        variance = payment_variance(after.budgets[code], schedule, expected["classId"], expected["actual"])
    if variance is None:
        raise APIError("Complete matching net payment variance could not be verified.")
    schedule_view = schedule_rows(schedule)
    if insurance:
        codes = {class_id: code for code, class_id in INSURANCE_CLASSES.items()}
        for row in schedule_view:
            row["classCode"] = codes[row["classId"]]
    return {"type": plan.operation, "structureId": found, "supplier": detail["supplier_id"], "interval": detail["payment_interval"],
            "firstDue": detail["first_payment_due"], "finalDue": schedule[-1]["payment_date"],
            "finalDueSource": "arrangement and schedule" if stated_finals else "generated schedule",
            "total": detail["total_payments"], "deferred": detail["periods_deferred"], "actual": expected["actual"],
            "stop": detail["payment_stop_date_flag"], "hold": detail["payment_on_hold_date_flag"],
            "financeReferenceMatched": reference_matched,
            "net": money_text(payment_net),
            "gst": money_text(sum(money(row["amount_gst"]) for row in schedule)),
            "variance": variance, "schedule": schedule_view}


def insurance_schedule_matches(detail, schedule, expected):
    if not arrangement_header_matches(detail, expected):
        return False
    targets = {INSURANCE_CLASSES[code]: amount for code, amount in expected["components"].items()}
    periods = {period: expected["first"] if period == 1 else next_month(expected["first"], expected["day"], period - 1)
               for period in range(1, expected["actual"] + 1)}
    seen = set()
    for row in schedule:
        period, class_id = integer(row.get("payment_period_no"), 1), record_id(row.get("posting_class_id"))
        key = (period, class_id)
        if (key in seen or period not in periods or class_id not in targets or row.get("status_flag") not in LIFE_STATUSES
                or row.get("payment_date") != periods[period].isoformat()
                or (money(row.get("amount_net")), money(row.get("amount_gst"))) != targets[class_id]):
            return False
        seen.add(key)
    return all((period, class_id) in seen for period in periods for class_id, amounts in targets.items() if any(amounts))


def other_headers(snapshot, operation):
    return [row for row in snapshot.arrangements if row["payment_type"] not in SCOPE[operation]]


def read_marker(path):
    try:
        if path.stat().st_size > 8192:
            raise ValueError
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=strict_object)
        if not isinstance(data, dict) or data.get("state") not in ("pending", "verified", "recovered", "reconciliation_required"):
            raise ValueError
        return data
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise APIError("The local payment journal could not be verified. Reconcile it before continuing.") from None


@contextmanager
def payment_lock(directory, plan):
    import msvcrt

    directory.mkdir(parents=True, exist_ok=True)
    lock = journal_path(directory, plan, "payment-lock").with_suffix(".lock")
    with lock.open("a+b") as stream:
        stream.seek(0)
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise APIError("Another Post Ripper process is checking or applying payments for this contract.") from None
        try:
            yield
        finally:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)


def inspect_payment(reader, plan, snapshot, directory, *, release_rejection=True):
    """Reconcile verified or interrupted writes and refuse ambiguous duplicates."""
    path = journal_path(directory, plan)
    marker = read_marker(path)
    if marker is None and not matching_headers(snapshot, plan.operation):
        return None
    if release_rejection and marker and reconcile_rejection(plan, snapshot, path, marker):
        return None
    if marker and marker.get("effect") != plan.effect:
        raise APIError("The reviewed payment differs from the recorded attempt. Reconcile the existing result in Catch-e.")
    result = read_payment(reader, plan, snapshot, marker.get("structureId") if marker else None)
    state = marker["state"] if marker else "existing"
    if marker and state in {"pending", "reconciliation_required"}:
        if marker.get("sources") != snapshot.sources or marker.get("other") != fingerprint(other_headers(snapshot, plan.operation)):
            raise APIError("Payment sources or other arrangements changed during the interrupted attempt. Reconcile it manually.")
        state = "recovered"
        record_result(path, {**marker, "state": state, "structureId": result["structureId"]})
    return {**result, "state": state}


def reconcile_rejection(plan, snapshot, path, marker):
    # Catch-e documents that a rejected payment-create item creates nothing. Verify the
    # entire collection and the original reviewed baseline before releasing that guard.
    if (marker.get("state") != "reconciliation_required" or marker.get("httpStatus") != 422
            or marker.get("structureId") is not None or matching_headers(snapshot, plan.operation)
            or marker.get("approval") != plan.approval or marker.get("effect") != plan.effect
            or marker.get("sources") != snapshot.sources
            or marker.get("other") != fingerprint(other_headers(snapshot, plan.operation))):
        return False
    path.replace(path.with_name(f"{path.stem}.rejected-{uuid4().hex}.json"))
    return True


def check_other_attempt(plan, directory):
    for operation in PAYMENT_OPERATIONS.keys() - {plan.operation}:
        marker = read_marker(journal_path(directory, plan, operation))
        if marker and marker["state"] in {"pending", "reconciliation_required"}:
            raise APIError("Reconcile the other payment attempt before creating another arrangement.")


def execute_payment(reader, plan, approved, directory, *, controlled=False):
    if approved != plan.approval:
        raise APIError("The payment request does not match the approved review.")
    if not controlled and not in_payment_creation_scope(plan):
        raise APIError(unsupported_payment_term(plan.operation, plan.expected["term"])
                       or "This payment configuration still requires a controlled Catch-e proof.")
    with payment_lock(directory, plan):
        try:
            current = reader.capture_payments(plan.operation)
        except APIError as error:
            if error.status != 429:
                raise
            name = PAYMENT_OPERATIONS[plan.operation][0]
            raise APIError(f"Catch-e paused the preflight. PR did not submit a {name} schedule. "
                           f"Review {name} after the cooldown.", 429) from None
        fresh = payment_plan(reader, current, plan.operation)
        if fresh.approval != plan.approval:
            raise APIError("Catch-e payment sources or arrangements changed after approval. Review them again.")
        if inspect_payment(reader, fresh, current, directory, release_rejection=False):
            raise APIError("The payment already exists. Review the verified arrangement instead.")
        check_other_attempt(plan, directory)
        path = journal_path(directory, plan)
        if controlled and any((read_marker(previous) or {}).get("approval") == approved
                              for previous in path.parent.glob(f"{path.stem}.rejected-*.json")):
            raise APIError("This controlled approval was already used for a rejected request.")
        marker = {"environment": plan.environment, "contractId": plan.contract_id, "operation": plan.operation,
                  "approval": approved, "effect": plan.effect, "sources": current.sources,
                  "other": fingerprint(other_headers(current, plan.operation)),
                  "at": datetime.now(timezone.utc).isoformat(), "state": "pending"}
        with path.open("x", encoding="utf-8") as stream:
            json.dump(marker, stream)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            receipt = reader.send_payment_once(plan)
            marker.update(receipt)
            record_result(path, marker)
            after = reader.capture_payments(plan.operation)
            result = read_payment(reader, plan, after, receipt["structureId"])
            if (current.sources != after.sources
                    or other_headers(current, plan.operation) != other_headers(after, plan.operation)):
                raise APIError("Other arrangements or payment sources changed during creation. Reconcile the result.")
        except APIError as error:
            marker.update(state="reconciliation_required", httpStatus=error.status or marker.get("httpStatus"))
            if isinstance(error, PaymentValidationError):
                marker["validationIssues"] = error.issues
            record_result(path, marker)
            if error.status == 429 and marker.get("structureId"):
                name = PAYMENT_OPERATIONS[plan.operation][0]
                raise APIError(f"Catch-e created {name} arrangement {marker['structureId']}. "
                               f"Verification paused. Use Review {name} after the cooldown to verify the existing schedule.", 429) from None
            raise
        record_result(path, {**marker, "state": "verified"})
        return {**result, **receipt, "state": "verified"}


def preview_payment(plan, snapshot):
    expected = plan.expected
    first_net, first_gst = expected["firstAmount"]
    net, gst = expected["regularAmount"]
    budget_net = sum(money(row["amount_net"]) for row in snapshot.budgets[PAYMENT_OPERATIONS[plan.operation][1]])
    proposal = {"type": plan.operation, "contractId": plan.contract_id, "environment": plan.environment,
            "clientId": plan.client_id, "quoteId": record_id(snapshot.contract["quote_id"]),
            "postingMap": expected["postingMap"], "classId": expected["classId"], "supplier": expected["supplier"],
            "total": expected["term"], "deferred": expected["deferral"], "actual": expected["actual"],
            "dueDay": expected["day"],
            "firstDue": expected["first"].isoformat(), "finalDue": expected["final"].isoformat(),
            "firstNet": money_text(first_net), "firstGst": money_text(first_gst),
            "regularNet": money_text(net), "regularGst": money_text(gst), "budgetNet": money_text(budget_net),
            "method": "POST", "path": PATH, "body": payment_body(plan)}
    if plan.operation == INSURANCE:
        proposal["components"] = {code: [money_text(net), money_text(gst)]
                                  for code, (net, gst) in expected["components"].items()}
    return proposal
