"""Reviewed Live quote cancellations, independent of settlement."""
import re

from app_settings import known_status_account
from catch_e_client import APIError
from catch_e_rate_limit import cooldown_progress
from termination import summary


def valid_id(value):
    return bool(re.fullmatch(r"[1-9][0-9]{0,9}", str(value)))


def cancel_quotes(api, request, prompt, progress):
    if not api or not known_status_account(api.profile):
        raise APIError("Sign in to the mapped Live account to cancel quotes.")
    api.check_session()
    raw = request["quoteIds"]
    targets = re.findall(r"[^\s,;]+", raw) if isinstance(raw, str) else []
    if not 1 <= len(targets) <= 50 or not all(map(valid_id, targets)):
        raise APIError("Enter 1 to 50 quote IDs of up to 10 digits each, without leading zeroes.")
    if len(set(targets)) != len(targets):
        raise APIError("Remove duplicate quote IDs before reviewing.")

    count = len(targets)
    approval = dict(approval=True, cancellation=count, message="\n".join(targets),
                    after="Set every listed Live quote to Cancelled in Catch-e?")
    if not prompt or prompt(approval) is not True:
        return "No changes made.", False

    results = {}

    def waiting(seconds):
        text = f"Catch-e rate limit. Resuming in {seconds} seconds..." if seconds else "Resuming..."
        progress({"cancellation": text + summary(results)})

    with cooldown_progress(waiting):
        changes = {"quote_status_id": api.cancelled_status()}
        for i, target in enumerate(targets, 1):
            progress({"cancellation": f"Updating {i} of {count} (quote {target})..." + summary(results)})
            try:
                api._request("PATCH", "/qt/quotes/" + target, changes)
            except APIError as error:
                results[target] = str(error)
                for remaining in targets[i:]:
                    results[remaining] = "Not attempted."
                raise APIError(f"Stopped. Catch-e acknowledged {i - 1} of {count} updates." + summary(results)) from error
            results[target] = "Update acknowledged."
    return f"Catch-e acknowledged all {count} updates." + summary(results), True
