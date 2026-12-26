"""Data-minimised failure details for run and standalone reports. No network or raw payloads."""
from datetime import datetime, timezone
from http.client import HTTPException
import json
from pathlib import Path
import re
import secrets

VERSION = "1.2.31"
# Only known field names and structured validation codes. Free text may echo input.
FIELDS = set("""contract_id contract_status_id order_status_id term posting_map_id contract_start contract_end periodic_billings start_periodic
posting_class_id event_value event_date override_warnings_flag
billing_period billing_period_item_no update_single_period budgets billing_interval billing_deferred payment_method reg_renewal start_odometer_date ctp_managed_flag ctp_expiry_date
fuel_card_flag supplier_id_roadside roadside_start_date roadside_end_date finance_ref finance_start
finance_advance_arrears finance_pmt_first_date finance_due_day report_finance_payments_flag payment_type
supplier_id payment_interval due_day total_payments first_payment_due periods_deferred first_payment first_gst
regular_gst amounts amount_gst supplier_reference payee_payment_method_id driver_bank_account_id posting_class_code
FIN MFEE INS ISD INSFEE FSL amounts.FIN amounts.MFEE amounts.INS amounts.ISD amounts.INSFEE amounts.FSL""".split())


def validation_details(error):
    """Read bounded validation data before HTTPError.close(). Never retain the body."""
    try:
        raw = error.read(65537)
        if not raw or len(raw) > 65536:
            return {"validation": "empty or oversized response"}
        obj = json.loads(raw)
    except (HTTPException, OSError, ValueError, RecursionError, TypeError, AttributeError):
        return {"validation": "unreadable response"}
    messages = obj.get("validation_messages") if isinstance(obj, dict) else None
    single = True
    if isinstance(messages, list):
        single = len(messages) == 1
        messages = messages[0] if messages else None
    if isinstance(messages, dict) and "0" in messages:
        single = single and len(messages) == 1
        messages = messages["0"]
    if not isinstance(messages, dict):
        return {"validation": "no structured messages"}
    issues = []
    for field, details in messages.items():
        if field not in FIELDS:
            # Catch-e can also return item-level codes rather than field dictionaries.
            if isinstance(details, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,47}", field):
                issues.append(issue("item", {field: details}))
            continue
        if field == "amounts" and isinstance(details, dict):
            for code in ("FIN", "MFEE", "INS", "ISD", "INSFEE", "FSL"):
                if code in details:
                    issues.append(issue("amounts." + code, details[code]))
        issues.append(issue(field, details))
    result = {"validation": issues[:16] or "no recognised fields"}
    reference = messages.get("supplier_reference")
    if (single and len(messages) == 1 and isinstance(reference, dict) and len(reference) == 1
            and isinstance(reference.get("duplicateReference"), str)):
        result["duplicate_reference"] = True
    return result


def issue(field, details):
    codes = []
    if isinstance(details, dict):
        codes = [key for key, value in details.items() if isinstance(value, str)
                 and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,47}", key)][:8]
    result = {"field": field, "codes": codes}
    if isinstance(details, str):
        for pattern, reason in (
                ("duplicate|already exists", "duplicate"),
                ("required|missing|empty", "required"),
                ("not found|does not exist", "not found"),
                ("greater than|less than|maximum|minimum", "range"),
                ("invalid|not valid", "invalid")):
            if re.search(pattern, details, re.IGNORECASE):
                result["reason"] = reason
                break
    return result


def request_info(method, path, form):
    route = re.sub(r"/[0-9]+$", "/{id}", path.partition("?")[0])
    result = {"method": method, "endpoint": route}
    if route == "/authenticate" or not form:
        return result
    row = form[0] if isinstance(form, list) else form
    result["submitted_fields"] = sorted(FIELDS.intersection(row))
    if isinstance(row.get("amounts"), dict):
        result["amount_codes"] = sorted(FIELDS.intersection(row["amounts"]))
    if row.get("payment_type") in ("finance", "management-fee", "comprehensive-insurance"):
        result["payment_type"] = row["payment_type"]
        for key in ("due_day", "total_payments", "periods_deferred"):
            if type(row.get(key)) is int:
                result[key] = row[key]
    return result


def failure_details(action, stage, environment, job, exc):
    data = {"version": VERSION, "utc": datetime.now(timezone.utc).isoformat(),
            "action": action, "stage": stage, "environment": environment,
            "source": "Post Ripper", "exception": type(exc).__name__}
    if job:
        data["phase"] = job.phase
        data["saved"] = [key for key in ("billing", "registration", "finance", "payment-finance",
                         "payment-management-fee", "payment-comprehensive-insurance")
                         if job.receipts.get(key) and not pending(job.receipts[key])]
        data["pending"] = [key for key, value in job.receipts.items() if pending(value)]
    # Settlement may wrap transport exceptions to explain an uncertain outcome.
    current = exc
    locations = []
    for _ in range(5):
        if current is None:
            break
        tb = current.__traceback__
        while tb:
            code = tb.tb_frame.f_code
            name = Path(code.co_filename).name
            if name in {"fields.py", "catch_e_client.py", "settlement.py", "workspace.py",
                        "credentials.py", "app_settings.py", "app.py", "variance.py", "billing_count.py", "ecm.py", "ecm_update.py"}:
                locations.append(f"{name}:{tb.tb_lineno} {code.co_name}")
            tb = tb.tb_next
        if hasattr(current, "request_info"):
            data["request"] = current.request_info
            data["source"] = "Catch-e request"
            if current.status:
                data["http_status"] = current.status
        if hasattr(current, "diagnostic"):
            data.update(current.diagnostic)
        if isinstance(current, KeyError) and current.args and current.args[0] in FIELDS:
            data["missing_field"] = current.args[0]
        current = current.__context__
    data["locations"] = locations
    return data


def report(directory, action, stage, environment, job, exc):
    """Return a reference only after a successful write. Never replace the original failure."""
    try:
        data = failure_details(action, stage, environment, job, exc)
        folder = directory / "diagnostics"
        folder.mkdir(parents=True, exist_ok=True)
        for _ in range(5):
            reference = f"PR-{secrets.randbelow(10000):04}-{secrets.randbelow(10000):04}"
            try:
                with (folder / (reference + ".json")).open("x", encoding="utf-8") as out:
                    json.dump(dict(data, reference=reference), out, indent=2)
                return reference
            except FileExistsError:
                continue
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    return None


def pending(value):
    return isinstance(value, dict) and "pending" in value

