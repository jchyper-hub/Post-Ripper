"""Optional API metrics with no request identifiers or payloads."""

from collections import Counter, defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
import logging
import re
from time import monotonic
from urllib.parse import urlsplit

_workflow = ContextVar("catch_e_metrics", default=None)
_logger = logging.getLogger("post_ripper.catch_e_metrics")


@dataclass
class ApiMetrics:
    requests: dict = field(default_factory=lambda: defaultdict(Counter))
    cache_hits: Counter = field(default_factory=Counter)
    waits: Counter = field(default_factory=Counter)

    def report(self, workflow, elapsed):
        return {
            "workflow": workflow,
            "elapsedMs": round(elapsed * 1000, 2),
            "requestCount": sum(row["count"] for row in self.requests.values()),
            "requests": [{"endpoint": endpoint, "method": method, "status": status,
                          "count": row["count"], "responseMs": round(row["seconds"] * 1000, 2)}
                         for (endpoint, method, status), row in sorted(self.requests.items())],
            "cacheHits": dict(self.cache_hits),
            "waits": {key: round(value, 3) for key, value in self.waits.items()},
        }


def configure_api_metrics(path):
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


def record_request(request, status, elapsed):
    metrics = _workflow.get()
    if metrics is not None:
        endpoint = re.sub(r"/[0-9]+(?=/|$)", "/{id}", urlsplit(request.full_url).path)
        stats = metrics.requests[(endpoint, request.get_method(), str(status))]
        stats["count"] += 1
        stats["seconds"] += elapsed


def record_cache_hit(reference):
    metrics = _workflow.get()
    if metrics is not None:
        metrics.cache_hits[reference] += 1


def record_wait(kind, seconds):
    metrics = _workflow.get()
    if metrics is not None and seconds > 0:
        metrics.waits[kind + "Count"] += 1
        metrics.waits[kind + "Seconds"] += seconds
