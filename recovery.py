"""Windows-user protected settlement inputs stored with the existing atomic receipts."""
from base64 import b64decode, b64encode
from dataclasses import asdict
from datetime import datetime
from hashlib import sha256
import json
import re

import win32crypt

from catch_e_client import APIError


INDEPENDENT = {"Vehicle", "Fuel card", "Roadside assistance", "Registration change"}
PAYMENT_STAGES = {"Finance payments": "finance", "Management fee": "management-fee",
                  "Comprehensive insurance": "comprehensive-insurance"}


def actions(steps, skipped):
    if steps.get("complete") or steps.get("billing") != "saved" or any(
            steps.get(k) for k in ("lease_gst", "variance", "ecm", "finance_change", "billing_count")):
        return []
    retry = []
    if steps.get("deductions_ready") and not steps.get("payroll_closed"):
        retry.append("Payroll advice")
    for name in skipped:
        if name in INDEPENDENT or name == "Finance":
            retry.append(name)
        elif name in PAYMENT_STAGES and not steps.get("deductions_ready"):
            field = "payment-" + PAYMENT_STAGES[name]
            if not steps.get(field) and not (name == "Finance payments" and field in steps):
                retry.append(name)
    return retry


def key(profile, path):
    return sha256(json.dumps([asdict(profile), path.stem], sort_keys=True).encode()).digest()


def protect(job):
    inputs = dict(job.inputs)
    for field in ("settlement", "firstBilling"):
        inputs[field] = datetime.fromisoformat(inputs[field]).strftime("%d/%m/%Y")
    data = dict(inputs=inputs, stage=job.stage, skipped=[s["stage"] for s in job.skipped])
    if job.ecm and (job.ecm.get("applied") or job.ecm.get("skip")):
        data["ecm"] = job.ecm
    raw = json.dumps(data).encode()
    if job.protected and job.protected[0] == raw:
        return job.protected[1]
    entropy = key(job.api.profile, job.path)
    try:
        blob = win32crypt.CryptProtectData(raw, None, entropy, None, None, 1)
    except win32crypt.error:
        raise APIError("Windows could not protect the settlement details. Check your Windows profile.") from None
    record = dict(owner=entropy.hex(), data=b64encode(blob).decode())
    job.protected = raw, record
    return record


def decode(profile, path, data):
    record = data.get("recovery")
    entropy = key(profile, path)
    if not record or record.get("owner") != entropy.hex():
        return None
    raw = win32crypt.CryptUnprotectData(b64decode(record["data"]), entropy, None, None, 1)[1]
    saved = json.loads(raw)
    saved["revision"] = sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    return saved


def load(directory, profile, token):
    if isinstance(token, str) and re.fullmatch("[0-9a-f]{64}", token):
        try:
            path = directory / "entries" / (token + ".json")
            saved = decode(profile, path, json.loads(path.read_text()))
            if saved:
                return saved
        except (OSError, ValueError, KeyError, AttributeError, TypeError, win32crypt.error):
            pass
    raise APIError("This recovery record is unavailable. Refresh the settlement list.")


def listing(directory, profile):
    items, warning = [], False
    for path in (directory / "entries").glob("*.json"):
        try:
            data = json.loads(path.read_text())
            saved = decode(profile, path, data)
            if not saved:
                continue
            steps = data["steps"]
            inputs = saved["inputs"]
            stage = ("Payroll advice" if steps.get("complete") else "Employee contribution" if steps.get("ecm")
                     else "Payment variances" if steps.get("variance") else saved["stage"])
            retry = actions(steps, saved["skipped"])
            items.append(dict(key=path.stem, revision=saved["revision"], contract=inputs["contractId"], retry=retry,
                              settlement=inputs["settlement"], stage=stage, skipped=saved["skipped"],
                              updated=path.stat().st_mtime, payroll=bool(steps.get("complete"))))
        except (OSError, ValueError, KeyError, AttributeError, TypeError, win32crypt.error):
            warning = True
    return sorted(items, key=lambda item: item["updated"], reverse=True), warning
