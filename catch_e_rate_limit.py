"""Process-wide pacing and HTTP 429 handling for a Catch-e tenant."""

from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from email.message import Message
from email.utils import parsedate_to_datetime
from math import ceil
from threading import Lock
from time import monotonic, sleep, time
from urllib.error import HTTPError

from catch_e_metrics import record_request, record_wait

_progress = ContextVar("catch_e_cooldown_progress", default=None)


@contextmanager
def cooldown_progress(callback):
    token = _progress.set(callback)
    try:
        yield
    finally:
        _progress.reset(token)


_minimum_interval = ContextVar("catch_e_minimum_interval", default=0)


@contextmanager
def catch_e_pacing(interval):
    setting = _minimum_interval.set(max(interval, _minimum_interval.get()))
    try:
        yield
    finally:
        _minimum_interval.reset(setting)


def rate_limit_headers(headers):
    if not isinstance(headers, (Message, Mapping)):
        return {}
    result = {}
    for key, value in headers.items():
        if not isinstance(key, str):
            continue
        key = key.lower()
        if (key == "retry-after" or key.startswith(("ratelimit", "rate-limit", "x-ratelimit", "x-rate-limit"))) and (
            isinstance(value, str) and len(value) <= 128 and value.isprintable()
        ):
            result[key] = value
    return result


def seconds_value(value):
    return int(value) if value and value.isascii() and value.isdecimal() and len(value) <= 12 else None


class RateLimitWait(RuntimeError):
    def __init__(self, delay):
        self.seconds = ceil(delay)


class CatchERateLimiter:
    def __init__(self, *, interval=0.50, clock=monotonic, wall_clock=time, wait=sleep):
        self.interval = interval
        self.clock = clock
        self.wall_clock = wall_clock
        self.wait = wait
        self.lock = Lock()
        self.last_request = float("-inf")
        self.cooldown_until = 0
        self.consecutive_limits = 0
        self.headers = {}

    def cooldown_seconds(self):
        with self.lock:
            return ceil(max(0, self.cooldown_until - self.clock()))

    def _pace(self, deadline):
        while True:
            with self.lock:
                now = self.clock()
                interval = max(self.interval, _minimum_interval.get())
                delay = max(self.last_request + interval, self.cooldown_until) - now
                if deadline is not None and now + max(0, delay) >= deadline:
                    if delay > 0 and self.cooldown_until > now:
                        record_wait("cooldownDeferred", self.cooldown_until - now)
                        raise RateLimitWait(self.cooldown_until - now)
                    raise TimeoutError
                if delay <= 0:
                    self.last_request = now
                    return
                cooldown = max(0, self.cooldown_until - now)
            started = self.clock()
            notify = _progress.get() if cooldown >= 1 else None
            if notify:
                notify(ceil(cooldown))
            try:
                self.wait(delay)
            finally:
                if notify:
                    notify(0)
            waited = self.clock() - started
            record_wait("cooldown", min(cooldown, waited))
            record_wait("pacing", max(0, waited - cooldown))

    def _retry_after(self, header):
        seconds = seconds_value(header)
        if seconds is not None or not header:
            return seconds
        try:
            when = parsedate_to_datetime(header)
            if when.tzinfo is not None:
                return max(0, when.timestamp() - self.wall_clock())
        except (ValueError, TypeError, OverflowError, OSError):
            pass
        return None

    def _observe(self, headers, status):
        values = rate_limit_headers(headers)
        with self.lock:
            if values:
                self.headers.update(values)
            if status == 429:
                self.consecutive_limits += 1
                delay = self._retry_after(values.get("retry-after"))
                if delay is None:
                    delay = (30, 60, 90)[min(self.consecutive_limits - 1, 2)]
            else:
                self.consecutive_limits = 0
                delay = 0
            for prefix in ("ratelimit", "rate-limit", "x-ratelimit", "x-rate-limit"):
                if seconds_value(values.get(prefix + "-remaining")) != 0:
                    continue
                reset = seconds_value(values.get(prefix + "-reset"))
                if reset is not None:
                    delay = max(delay, reset - self.wall_clock() if reset >= 1_000_000_000 else reset)
            if delay > 0:
                now = self.clock()
                extension = now + delay - max(now, self.cooldown_until)
                record_wait("cooldownSet", extension)
                self.cooldown_until = max(self.cooldown_until, now + delay)

    def open(self, opener, request, *, timeout, recheck=None):
        # Only replay writes explicitly rate-limited on the quote status route.
        quote_update = request.get_method() == "PATCH" and request.selector.startswith("/qt/quotes/")
        retryable = request.get_method() == "GET" or quote_update
        recovery = retryable and _progress.get() is not None
        deadline = self.clock() + (180 if recovery else timeout)
        for attempt in range(3):
            self._pace(deadline)
            if recheck is not None:
                recheck()
            started = self.clock()
            remaining = min(timeout, deadline - started)
            if remaining <= 0:
                raise TimeoutError
            try:
                response = opener.open(request, timeout=remaining)
            except HTTPError as error:
                record_request(request, error.code, self.clock() - started, rate_limit_headers(error.headers), retry=attempt)
                self._observe(error.headers, error.code)
                if error.code != 429 or not retryable or attempt == 2:
                    raise
                error.close()
            except Exception:
                record_request(request, "transport-error", self.clock() - started, retry=attempt)
                raise
            else:
                status = getattr(response, "status", 200)
                record_request(request, status, self.clock() - started, rate_limit_headers(getattr(response, "headers", None)), retry=attempt)
                self._observe(getattr(response, "headers", None), status)
                return response


_limiters = {}
_registry_lock = Lock()


def limiter_for(base, client_id):
    with _registry_lock:
        key = (base, client_id)
        if key not in _limiters:
            _limiters[key] = CatchERateLimiter()
        return _limiters[key]


def open_catch_e(reader, request, *, timeout, recheck=None):
    if recheck is None and reader.verified:
        recheck = reader.check_session
    return limiter_for(reader.BASE, reader.client_id).open(reader.opener, request, timeout=timeout, recheck=recheck)
