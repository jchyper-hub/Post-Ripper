"""Display only the current settlement. No file writes or extra Catch-e calls."""
from contextlib import contextmanager
from contextvars import ContextVar
from time import monotonic

from diagnostics import request_info

_current = ContextVar("settlement_activity", default=None)
READS = {
    "/fm/contracts/{id}": "contract details", "/qt/quotes/{id}": "linked quote",
    "/gb/pay-cycles/{id}": "pay cycle", "/fm/contract/billing/status": "billing calendar",
    "/fm/contract/budgets": "Lease budgets", "/fm/contract/payment-schedules": "payment schedule",
    "/fm/contract/payment-structures": "payment arrangements", "/fm/clients/{id}": "employer GST settings",
    "/qt/fuel-types": "fuel type", "/qt/roadside-assistance-plans": "roadside cover",
    "/fm/suppliers": "supplier details", "/fm/suppliers/{id}": "supplier details",
}
SAVES = {
    "/fm/contract/billing/edit": "billing settings", "/fm/contract/events": "registration change",
    "/fm/contract/payment-structures": "payment arrangement", "/fm/contract/budgets/update": "Lease budgets",
    "/fm/contracts/{id}": "contract details",
}


def observe(event, *args):
    current = _current.get()
    if current is not None:
        try:
            current.event(event, *args)
        except Exception:
            # Display failures must never interrupt a request or recovery receipt.
            current.data["incomplete"] = True


class Activity:
    def __init__(self):
        self.data = {}
        self.seconds = 0
        self.started = None
        self.stage = ""
        self.progress = None

    def pause(self):
        if self.started is not None:
            self.seconds += monotonic() - self.started
            self.started = None

    def snapshot(self):
        elapsed = self.seconds + (monotonic() - self.started if self.started is not None else 0)
        return dict(self.data, activeMs=round(elapsed * 1000))

    @contextmanager
    def track(self, progress):
        token = _current.set(self)
        self.started = monotonic()
        self.progress = progress
        try:
            yield
        finally:
            self.pause()
            self.progress = None
            _current.reset(token)

    def emit(self, *, waiting="", line=""):
        self.progress({"activity": dict(self.snapshot(), waiting=waiting, line=line)})

    def event(self, event, *args):
        if event == "stage":
            self.stage = args[0]
        elif event == "popup":
            self.pause()
        elif event == "resume":
            self.started = monotonic()
        elif event == "sending":
            method, path, form = args
            self.route = request_info(method, path, None)["endpoint"]
            self.read = method == "GET"
            self.subject = (READS if self.read else SAVES).get(self.route, "settlement details")
            if method == "PATCH" and self.route == "/fm/contracts/{id}":
                self.subject = {"Order": "order status", "Finance": "finance details", "Vehicle": "vehicle details"}.get(self.stage, self.subject)
            if self.route == "/fm/contract/payment-structures" and method == "POST":
                self.subject = self.stage.lower()
            if "?embed=fbt" in path:
                self.subject = "FBT balances"
            if self.route == "/fm/contract/budgets/update" and isinstance(form, dict):
                if "ECM" in form.get("budgets", {}):
                    self.subject = "ECM from billing " + str(form.get("billing_period"))
            self.emit(waiting=("Reading " if self.read else "Saving ") + self.subject)
        elif event == "received":
            if len(args) > 1 and args[1] is not None:
                self.emit(waiting="Checking the Catch-e response")
                return
            row = args[0]
            if isinstance(row, dict) and self.read:
                if self.route == "/fm/contracts/{id}":
                    term = str(row.get("term", ""))
                    if term.isdecimal() and 0 < len(term) <= 3 and int(term):
                        self.data["term"] = int(term)
                    parts = [row.get(k) for k in ("manufacturer_name", "model_name", "variant_name")]
                    vehicle = " ".join(p.strip() for p in parts if isinstance(p, str) and p.strip())
                    if not vehicle and isinstance(row.get("description"), str):
                        vehicle = row["description"].strip()
                    if vehicle:
                        self.data["vehicle"] = vehicle[:160]
                    if row.get("fbt_treatment_type") == "ev-exempt-reportable":
                        self.data["treatment"] = "EV exempt"
                    elif row.get("ecm_flag") == "yes":
                        self.data["treatment"] = "ECM \u00b7 Operating" if row.get("fbt_benefit_type") == "operating" else "ECM \u00b7 Statutory"
                elif self.route == "/fm/contract/billing/status":
                    upcoming = (row.get("rental_billing_summary") or {}).get("next") or {}
                    net = upcoming.get("net") if isinstance(upcoming, dict) else None
                    self.data["rental"] = str(net) if net is not None and str(net).replace(".", "", 1).isdecimal() else None
                elif self.route == "/gb/pay-cycles/{id}" and isinstance(row.get("pay_cycle_code"), str):
                    self.data["cycle"] = row["pay_cycle_code"]
            self.emit(line="Received " + self.subject if self.read else "Save response received · " + self.subject)
        elif event == "calendar":
            first, final, count, common, end = args
            if count != self.data.get("count"):
                self.data.update(count=count, first=first)
                self.emit(line=f"Checked {count} billing dates against the contract term")
        elif event == "variances":
            phase, rows = args
            self.data[phase] = {r["label"]: r["variance"] for r in rows}
            self.emit(line="Compared payment schedules with saved Lease budgets")
        elif event == "decision":
            key, outcome, basis = args
            if key == "finance_reference" and outcome == "replaced":
                self.emit(line="Verified the replacement finance reference")
            elif key == "lease_gst":
                self.data["gst"] = outcome
                self.emit(line={"manual": "Lease GST needs manual review", "verified": "Verified saved Lease GST",
                                "unchanged": "Lease GST already reconciled"}.get(outcome, "Checked Lease GST"))
            elif key.startswith("ecm_period_") and outcome == "verified":
                self.emit(line="Verified ECM and clearing from billing " + key.rsplit("_", 1)[1])
            elif key == "ecm" and outcome == "verified":
                if getattr(self, "first_post_tax", None):
                    self.data["firstPostTax"] = self.first_post_tax
                self.emit(line="Verified all saved ECM adjustments")
            elif key == "insurance":
                self.data["insurance"] = outcome
                self.emit(line="Insurance payments " + outcome)
        elif event == "ecm_preview":
            plan = args[0]
            if plan.get("skip"):
                self.emit(line=plan["skip"])
            elif plan.get("rows"):
                first = plan["rows"][0].get("contribution") or []
                self.first_post_tax = str(first[2]) if len(first) == 3 else None
                years = len({r["year"] for r in plan["rows"]})
                self.emit(line=f"Calculated employee contributions across {years} FBT years")
