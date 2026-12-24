"""Optional API metrics with no request identifiers or payloads."""

from collections import Counter, defaultdict
from run_log import observe
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import hashlib
import json
import logging
from pathlib import Path
import re
import sys
from time import monotonic
from urllib.parse import parse_qsl, urlsplit

_workflow = ContextVar("catch_e_metrics", default=None)
_logger = logging.getLogger("post_ripper.catch_e_metrics")
_build_id = None


@dataclass
class ApiMetrics:
    requests: dict = field(default_factory=lambda: defaultdict(Counter))
    cache_hits: Counter = field(default_factory=Counter)
    waits: Counter = field(default_factory=Counter)
    attempts: list = field(default_factory=list)
    started: float = field(default_factory=monotonic)

    def report(self, workflow, elapsed):
        return {
            "workflow": workflow,
            "buildId": _build_id,
            "elapsedMs": round(elapsed * 1000, 2),
            "requestCount": sum(row["count"] for row in self.requests.values()),
            "requests": [{"endpoint": endpoint, "method": method, "status": status,
                          "count": row["count"], "responseMs": round(row["seconds"] * 1000, 2)}
                         for (endpoint, method, status), row in sorted(self.requests.items())],
            "attempts": self.attempts,
            "cacheHits": dict(self.cache_hits),
            "waits": {key: round(value, 3) for key, value in self.waits.items()},
        }


def configure_api_metrics(path):
    global _build_id
    source = Path(__file__).resolve().parent
    files = (Path(sys.executable),) if getattr(sys, "frozen", False) else sorted(source.glob("*.py"))
    build = hashlib.sha256()
    for file in files:
        with file.open("rb") as stream:
            build.update(hashlib.file_digest(stream, "sha256").digest())
    _build_id = build.hexdigest()[:16]
    handler = logging.FileHandler(path, encoding="utf-8")
    _logger.addHandler(handler)
    _logger.setLevel(logging.INFO)
    _logger.propagate = False


@contextmanager
def measure_api_workflow(name, *, collect=False):
    if not collect and not _logger.handlers:
        yield None
        return
    started = monotonic()
    metrics = ApiMetrics()
    token = _workflow.set(metrics)
    try:
        yield metrics
    finally:
        _workflow.reset(token)
        if _logger.handlers:
            _logger.info("%s", json.dumps(metrics.report(name, monotonic() - started)))


def record_request(request, status, elapsed, headers=None, *, retry=0):
    safe_headers = {key: int(value) for key, value in (headers or {}).items()
                    if re.fullmatch(r"(?:retry-after|(?:x-)?rate-?limit-(?:limit|remaining|reset))", key)
                    and re.fullmatch(r"[0-9]{1,12}", value)}
    observe("attempt", status, elapsed, safe_headers)
    metrics = _workflow.get()
    if metrics is not None:
        parts = urlsplit(request.full_url)
        endpoint = re.sub(r"/[0-9]+(?=/|$)", "/{id}", parts.path)
        method = request.get_method()
        stats = metrics.requests[(endpoint, method, str(status))]
        stats["count"] += 1
        stats["seconds"] += elapsed
        filters = dict(parse_qsl(parts.query))
        # Export only filter names and bounded pagination numbers.
        paging = {key: int(filters[key]) for key in ("page_size", "page")
                  if key in filters and re.fullmatch(r"[0-9]{1,4}", filters[key])}
        metrics.attempts.append({"offsetMs": round(max(0, monotonic() - metrics.started - elapsed) * 1000, 2),
                                 "method": method, "endpoint": endpoint, "status": status, "retry": retry,
                                 "responseMs": round(elapsed * 1000, 2), "filters": sorted(filters.keys() & {"contract_id", "posting_class_code", "billing_period",
                                               "contract_payment_structure_id", "supplier_code", "status_flag",
                                               "status", "payment_type", "fields", "embed", "fbt_year_ending"}),
                                 **paging, "rateLimit": safe_headers})


def record_page_rows(count):
    observe("page", count)
    metrics = _workflow.get()
    if metrics is not None and metrics.attempts:
        metrics.attempts[-1]["rowCount"] = count


def record_cache_hit(reference):
    metrics = _workflow.get()
    if metrics is not None:
        metrics.cache_hits[reference] += 1


def record_wait(kind, seconds):
    if seconds > 0 and kind in ("cooldown", "pacing"):
        observe("wait", kind, seconds)
    metrics = _workflow.get()
    if metrics is not None and seconds > 0:
        metrics.waits[kind + "Count"] += 1
        metrics.waits[kind + "Seconds"] += seconds
