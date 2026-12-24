"""Reviewed contract changes, independent of the settlement workflow."""
from datetime import date
import re

from app_settings import TERMINATED_STATUS_ID, known_status_account
from catch_e_client import APIError, NotSent, identifier
from fields import TARGET_STATUSES, unset


def contract_key(row):
    return tuple(row.get(k) for k in ("contract_id", "client_id", "quote_id", "driver_id",
                                      "model_name", "reg_no", "contract_start", "contract_status_id", "terminated_date"))


def terminate(api, request, prompt, progress):
    if not api or not known_status_account(api.profile):
        raise APIError("Sign in to the mapped Live account to terminate a contract.")
    api.check_session()
    raw = request["contractId"]
    ids = re.findall(r"[^\s,;]+", raw) if isinstance(raw, str) else []
    if not 1 <= len(ids) <= 20:
        raise APIError("Enter between 1 and 20 contract IDs.")
    targets = [identifier(value) for value in ids]
    if len(set(targets)) != len(targets):
        raise APIError("Remove duplicate contract IDs before reviewing.")
    try:
        day = date.fromisoformat(request["date"])
        if day.isoformat() != request["date"]:
            raise ValueError
    except (TypeError, ValueError):
        raise APIError("Enter a valid termination date.") from None
    display = day.strftime("%d/%m/%Y")
    changes = {"contract_status_id": TERMINATED_STATUS_ID, "terminated_date": day.isoformat()}
    ready = {}
    results = {}
    for i, target in enumerate(targets, 1):
        progress({"termination": f"Checking {i} of {len(targets)} (contract {target})..."})
        try:
            row = api.entity("contract", target)
            if str(row.get("contract_status_id")) == TERMINATED_STATUS_ID or not unset(row.get("terminated_date")):
                results[target] = "Skipped, termination status or date already set."
            else:
                ready[target] = (contract_key(row), describe(target, row))
        except APIError as error:
            raise APIError(f"Contract {target} could not be reviewed. No changes made. {error}") from error
    if not ready:
        return "No changes made." + summary(results), True
    count = len(ready)
    review = dict(approval=True, termination=count,
                  message="\n".join([details for _, details in ready.values()]
                                    + [f"{key} | {text}" for key, text in results.items()]),
                  after=f"Set status to Terminated ({TERMINATED_STATUS_ID}) and the termination date to {display}?")
    if not prompt or prompt(review) is not True:
        return "Cancelled. No changes made.", False

    verified = 0
    for i, (target, (key, _)) in enumerate(ready.items(), 1):
        progress({"termination": f"Saving {i} of {count} (contract {target})..." + summary(results)})
        try:
            save(api, target, key, changes)
        except APIError as error:
            results[target] = str(error)
            for remaining in ready:
                results.setdefault(remaining, "Not attempted.")
            raise APIError(f"Stopped. Verified {verified} of {count}." + summary(results)) from error
        verified += 1
        results[target] = "Terminated and verified."
    return f"Verified {verified} of {count} in Catch-e for {display}." + summary(results), True


def summary(results):
    return "".join(f"\n{target} | {text}" for target, text in results.items())


def describe(target, row):
    current = str(row.get("contract_status_id"))
    if not current.isascii() or not current.isdigit():
        raise APIError("Catch-e did not return a valid contract status. Check the Contract tab.")
    label = "Active" if current == TARGET_STATUSES["contract_status_id"] else "Status " + current
    details = [f"Live contract {target}", label]
    if row.get("model_name"):
        details.append(str(row["model_name"]))
    if row.get("reg_no"):
        details.append("Reg " + str(row["reg_no"]))
    if row.get("contract_start"):
        details.append("Start " + str(row["contract_start"]))
    return " | ".join(details)


def save(api, target, key, changes):
    if contract_key(api.entity("contract", target)) != key:
        raise APIError("The contract changed during review. Check it again before continuing.")
    try:
        receipt = api._request("PATCH", "/fm/contracts/" + target, changes)
    except NotSent:
        raise
    except APIError as error:
        if error.status in (400, 401, 403, 404, 405, 422, 429):
            raise
        # A lost response can still mean the change was saved. Never repeat the PATCH.
        receipt = None
    try:
        saved = api.entity("contract", target)
    except APIError:
        raise APIError(f"Save unconfirmed. Check contract {target} in Catch-e. No retry sent.") from None
    if (receipt is not None and str(receipt.get("contract_id")) != target
            or str(saved.get("contract_status_id")) != TERMINATED_STATUS_ID or saved.get("terminated_date") != changes["terminated_date"]):
        raise APIError(f"Could not verify the change. Check contract {target} in Catch-e. No retry sent.")
