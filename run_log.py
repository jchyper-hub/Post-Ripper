"""Optional settlement telemetry. Observe only data already used by the desktop app."""
from collections import Counter
from contextvars import ContextVar
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
from pathlib import Path
import re
import secrets
from tempfile import NamedTemporaryFile
from time import monotonic

import settlement_activity
from diagnostics import VERSION, failure_details, request_info

_current = ContextVar("settlement_run", default=None)
WARNING = "Testing report incomplete. Check local storage. Contract processing is unaffected."


def observe(event, *args):
    """An instrumentation failure must never interrupt a write or its receipt handling."""
    settlement_activity.observe(event, *args)
    run = _current.get()
    if run is not None:
        try:
            getattr(run, event)(*args)
        except Exception:
            run.warning = WARNING


def number(value):
    if value is None:
        return None
    try:
        n = Decimal(str(value))
        if n.is_finite() and abs(n) < Decimal("1e15") and n.as_tuple().exponent >= -10:
            return str(n)
    except InvalidOperation:
        pass
    return "unsupported"


def tag(value):
    if not re.fullmatch(r"[0-9]{1,12}", str(value)):
        return None
    return sha256(str(value).encode()).hexdigest()[:10]


def choice(value, allowed):
    key = str(value or "").strip().lower()
    return key if key in allowed.split() else "other" if key else "missing"


def mapping(value):
    return value if isinstance(value, dict) else {}


def sanitise(body):
    """Permit only settlement fields. IDs and finance references are never copied."""
    row = body[0] if isinstance(body, list) else body
    result = {}
    for key, value in row.items():
        if key == "budgets" and isinstance(value, dict) and set(value) == {"ECM", "ECMC"}:
            result["billing_period"] = number(row.get("billing_period"))
            result[key] = {code: {name: number(pair.get(name)) for name in ("amount_net", "amount_gst")}
                           for code, pair in value.items()}
        elif key == "finance_ref":
            result[key] = {"length": len(value), "leading_zero": value.startswith("0")}
        elif key in ("supplier_id", "supplier_id_roadside", "posting_map_id"):
            result[key] = tag(value)
        elif key == "amounts":
            result[key] = {code: number(v) for code, v in value.items()
                           if code in ("FIN", "MFEE", "INS", "ISD", "INSFEE", "FSL")}
        elif key in ("amount_gst", "first_gst", "regular_gst", "first_payment"):
            result[key] = number(value)
        elif key in ("due_day", "term", "total_payments", "periods_deferred", "billing_deferred", "finance_due_day"):
            result[key] = value if type(value) is int else "unsupported"
        elif key in ("contract_start", "start_periodic", "reg_renewal", "start_odometer_date", "ctp_expiry_date",
                     "roadside_start_date", "roadside_end_date", "finance_start", "finance_pmt_first_date",
                     "first_payment_due"):
            result[key] = value if re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(value)) else "unsupported"
        elif key in ("payment_type", "payment_interval", "payment_method", "finance_advance_arrears",
                     "ctp_managed_flag", "fuel_card_flag", "report_finance_payments_flag", "billing_interval"):
            result[key] = choice(value, "finance management-fee comprehensive-insurance monthly weekly fortnightly "
                                        "quarterly annual bi-annual daily period yes no eft arrears")
        elif key in ("contract_status_id", "order_status_id"):
            result[key] = choice(value, "100001 100008")
    return result


def utc_now():
    return datetime.now(timezone.utc).isoformat()


class Run:
    def __init__(self, directory, environment):
        self.directory = directory / "runs"
        self.reference = None
        self.warning = None
        self.data = dict(version=VERSION, started_utc=utc_now(), environment=environment,
                         result="started", sources={}, decisions={}, stages=[], requests=[], issues=[],
                         lease_ms=0, popup_ms=0, pacing_ms=0, cooldown_ms=0, network_ms=0,
                         budget_pages=0, budget_rows=0, variances={})
        self.waiting_since = None
        self.stage_row = None
        self.request = None
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            for _ in range(5):
                code = f"RUN-{secrets.randbelow(10000):04}-{secrets.randbelow(10000):04}"
                self.path = self.directory / (code + ".json")
                try:
                    self.path.touch(exist_ok=False)
                except FileExistsError:
                    continue
                self.reference = self.data["reference"] = code
                self.persist()
                break
            if not self.reference:
                self.warning = WARNING
        except Exception:
            self.reference = None
            self.warning = WARNING

    def persist(self):
        if not self.reference:
            return
        methods = Counter()
        for req in self.data["requests"]:
            methods[req["method"]] += len(req["attempts"])
        self.data.update(updated_utc=utc_now(), counts=dict(methods), request_count=sum(methods.values()),
                         processing_ms=round(sum(s["ms"] for s in self.data["stages"]), 2),
                         incomplete=bool(self.warning))
        temp = None
        try:
            with NamedTemporaryFile("w", encoding="utf-8", dir=self.directory, delete=False) as stream:
                temp = Path(stream.name)
                json.dump(self.data, stream, indent=2, allow_nan=False)
            temp.replace(self.path)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)

    def begin(self, op):
        if self.waiting_since is not None:
            self.data["lease_ms"] += round(1000 * (monotonic() - self.waiting_since), 2)
            self.waiting_since = None
        self.action = op
        self.data["result"] = "processing"
        self.stage("Start" if op == "start" else "Continue")

    def stage(self, name):
        self.end_stage()
        self.stage_row = dict(stage=name, action=self.action, status="running", ms=0, counts={})
        self.data["stages"].append(self.stage_row)
        self.since = monotonic()

    def end_stage(self):
        if self.stage_row is not None:
            self.stage_row["ms"] = round((monotonic() - self.since) * 1000, 2)
            if self.stage_row["status"] == "running":
                self.stage_row["status"] = "passed"
            self.stage_row = None

    def issue(self, name, job, exc):
        issue = failure_details(self.action, name, self.data["environment"], job, exc)
        issue["acknowledged"] = False
        self.data["issues"].append(issue)
        self.stage_row["status"] = "failed"

    def popup(self):
        self.data["result"] = "waiting for OK"
        self.paused = monotonic()
        self.persist()

    def resume(self, accepted):
        elapsed = monotonic() - self.paused
        self.since += elapsed
        self.data["popup_ms"] += round(elapsed * 1000, 2)
        if accepted:
            self.stage_row["status"] = "skipped"
            self.data["issues"][-1]["acknowledged"] = True
        self.data["result"] = "processing"

    def finish(self, outcome, payroll_ready=False):
        self.end_stage()
        self.data["result"] = outcome
        if outcome == "done" and not payroll_ready:
            self.data["outcome"] = "outstanding_actions_resolved"
        if payroll_ready:
            self.data["payroll"] = {"status": "pending", "attempts": []}
            self.data["outcome"] = "settled_pending_payroll" if outcome == "done" else "outstanding_pending_payroll"
        self.persist()
        if outcome == "lease":
            self.waiting_since = monotonic()

    def payroll(self, status, elapsed=0, advice=None, reason=None):
        """Append an export attempt without capturing names, workbook paths or identifiers."""
        try:
            payroll = self.data["payroll"]
            attempt = {"status": status, "ms": round(elapsed * 1000)}
            if reason:
                attempt["reason"] = reason
            payroll["attempts"].append(attempt)
            if advice:
                periods = [{k: r[k] for k in ("from", "through", "count", "preTax", "postTax", "total")}
                           for r in advice["rates"]]
                payroll.update(periods=periods, excel=len(periods), pdf=len(periods), verified=True)
            if status != "cancelled":
                payroll["status"] = status
                if self.data["result"] == "partial":
                    self.data["outcome"] = "outstanding_payroll_" + status
                else:
                    self.data["outcome"] = "complete" if status == "generated" else "settled_payroll_" + status
            self.persist()
        except Exception:
            self.warning = WARNING

    def transfer(self, size, decoded, read_ms, encoding):
        if self.request is not None:
            self.request.update(body_bytes=size, decoded_bytes=decoded, read_ms=read_ms, encoding=encoding)

    def summary(self):
        keys = ("reference", "result", "outcome", "processing_ms", "request_count", "payroll", "gst_basis")
        data = {key: self.data[key] for key in keys if key in self.data}
        data["issues"] = len(self.data["issues"])
        requests = self.data["requests"]
        data["performance"] = {
            "reads": sum(r.get("elapsed_ms", 0) for r in requests if r["endpoint"] == "/fm/contract/budgets"),
            "saves": sum(r.get("elapsed_ms", 0) for r in requests if r["endpoint"] == "/fm/contract/budgets/update"),
            "wait": self.data["pacing_ms"] + self.data["cooldown_ms"],
            "bytes": sum(r.get("body_bytes", 0) for r in requests),
            "decoded": sum(r.get("decoded_bytes", 0) for r in requests),
            "gzip": sum(r.get("encoding") == "gzip" for r in requests),
        }
        return data

    def decision(self, name, outcome, basis):
        self.data["decisions"][name] = dict(outcome=outcome, basis=basis)

    def skipped(self):
        self.stage_row["status"] = "skipped"

    def unchanged(self):
        self.stage_row["status"] = "already saved"

    def sending(self, method, path, body):
        self.request = None
        info = request_info(method, path, body)
        entry = dict(stage=self.stage_row["stage"], method=method, endpoint=info["endpoint"], attempts=[])
        if body:
            entry["payload"] = sanitise(body)
        self.data["requests"].append(entry)
        self.request = entry
        self.sent = monotonic()

    def calendar(self, first, final, count, common, end):
        def date_only(value):
            return value if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) else None
        calendar = dict(first=date_only(first), final=date_only(final), billings=number(count),
                        common_day=number(common), contract_end=date_only(end))
        history = self.data.setdefault("billing_calendars", [])
        if not history or history[-1] != calendar:
            history.append(calendar)

    def gst_basis(self, code, net, actual, rounded, count, outcome):
        self.data.setdefault("gst_basis", []).append(dict(stage=self.stage_row["stage"], code=code,
            net=number(net), saved=number(actual), rounded=number(rounded), difference=number(actual - rounded),
            rows=count, outcome=outcome))

    def gst_check(self, code, net, rounded, actual, count, period, outcome):
        self.data.setdefault("gst_checks", []).append(dict(code=code, net=number(net), rounded=number(rounded),
            saved=number(actual), rows=count, first_period=number(period), outcome=outcome))

    def ecm_preview(self, preview):
        self.data["ecmPreview"] = preview

    def variances(self, phase, rows):
        self.data["variances"][phase] = {r["label"]: r["variance"] for r in rows}

    def wait(self, kind, seconds):
        key = kind + "_ms"
        self.data[key] = round(self.data[key] + seconds * 1000, 2)
        if self.request is not None:
            self.request[key] = round(self.request.get(key, 0) + seconds * 1000, 2)

    def page(self, count):
        if self.data["requests"]:
            req = self.data["requests"][-1]
            req["rows"] = count
            if req["endpoint"] == "/fm/contract/budgets":
                self.data["budget_pages"] += 1
                self.data["budget_rows"] += count

    def attempt(self, status, seconds, headers=None):
        if self.request is None:
            return
        attempt = dict(status=status, ms=round(seconds * 1000, 2))
        if headers:
            attempt["rate_limit"] = headers
        self.request["attempts"].append(attempt)
        self.data["network_ms"] = round(self.data["network_ms"] + seconds * 1000, 2)
        counts = self.stage_row["counts"]
        method = self.request["method"]
        counts[method] = counts.get(method, 0) + 1

    def response_status(self, status):
        if self.request is not None:
            self.request["status"] = status

    def received(self, result, error=None):
        req = self.request
        if not req:
            return
        seconds = monotonic() - self.sent
        req["elapsed_ms"] = round(1000 * seconds, 2)
        if error is not None:
            req["failure"] = type(error).__name__
            if error.status:
                req["status"] = error.status
            if error.diagnostic.get("validation"):
                req["validation"] = error.diagnostic["validation"]
        # The normal transport records every real attempt, including 429 retries.
        # Alternate transports may supply only a final response.
        if not req["attempts"] and not (error and (error.status == 429 or getattr(error, "not_sent", False))):
            self.attempt(req.get("status", "transport-error"), seconds)
        self.request = None
        if error or not isinstance(result, dict):
            return
        if req["method"] == "GET":
            self.sources(req["endpoint"], result)
        elif req["method"] == "PATCH":
            req["receipt"] = {"contract_id_returned": bool(result.get("contract_id"))}
        elif req["endpoint"] == "/fm/contract/budgets/update":
            req["receipt"] = {"affected_records": number(result.get("affected_records"))}
        elif req["endpoint"] == "/fm/contract/events":
            req["receipt"] = {"event_created": req.get("status") == 201}
        elif isinstance(result.get("created"), list):
            req["receipt"] = [dict(schedule=tag(row.get("contract_payment_structure_id")),
                                   periods=number(row.get("periods"))) for row in result["created"] if isinstance(row, dict)]
        else:
            req["receipt"] = {"result_ok": result.get("result") == "OK"}

    def sources(self, path, row):
        sources = self.data["sources"]
        if path == "/fm/contracts/{id}":
            data = {k: number(row[k]) for k in ("term", "periods_deferred", "finance_pmt_initial", "finance_pmt_regular",
                                                "insurance_base", "insurance_stamp_duty", "insurance_fire_service_levy",
                                                "insurance_broker_fee_monthly") if k in row}
            data["financier"] = tag(row.get("financier_id"))
            data["fuel"] = choice(row.get("fuel_type"), "petrol diesel electric electricity ev ulp pulp unleaded lpg hybrid phev")
            data.update(sanitise({k: row[k] for k in ("contract_start", "finance_pmt_first_date",
                                                     "fuel_card_flag", "ctp_managed_flag") if row.get(k)}))
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(row.get("contract_end"))):
                data["contract_end"] = row["contract_end"]
            sources.setdefault("contract", data)
            sources["latest_contract"] = data
        elif path == "/qt/quotes/{id}":
            budgets = mapping(row.get("budgets"))
            cover = mapping(row.get("insurance"))
            roadside = mapping(row.get("roadside_assistance"))
            sources["quote"] = {k: number(row.get(k)) for k in ("term", "periods_deferred", "finance_pmt_net", "finance_pmt_gst")}
            sources["quote"]["financier"] = tag(row.get("supplier_id_financier"))
            for code in ("MFEE", "RSA", "INS"):
                budget = mapping(budgets.get(code))
                if budget:
                    sources[code] = {k: number(budget.get(k)) for k in ("amount_net", "amount_gst")}
            sources["roadside"] = dict(included=choice(roadside.get("included_flag"), "yes no"),
                                       plan=tag(roadside.get("roadside_assistance_plan_id")))
            sources["insurance"] = dict(included=choice(cover.get("included_flag"), "yes no"),
                product={"100001":"Vero Standard", "100004":"Vero High Performance",
                         "100005":"Vero Prestige Tesla"}.get(str(cover.get("insurance_type_id")), "other"),
                owner=choice(row.get("policy_owner_type"), "insurer_internal driver"),
                **{k:number(cover.get(k)) for k in ("cost", "fire_service_levy", "stamp_duty",
                                                    "broker_fee_monthly", "annual_insurance")})
        elif path == "/gb/pay-cycles/{id}":
            sources["pay_cycle"] = choice(row.get("pay_cycle_code"), "weekly fortnightly monthly daily quarterly annual bi-annual period")
        elif path == "/fm/contract/payment-structures":
            self.data["requests"][-1]["existing_count"] = number(row.get("total_items"))


def activate(run):
    return _current.set(run)


def deactivate(token):
    _current.reset(token)

