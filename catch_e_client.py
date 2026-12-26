"""Catch-e sign-in and scoped initial settlement requests."""

import json
import zlib
from run_log import observe
import re
from decimal import Decimal
from http.client import HTTPException
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from app_settings import TERMINATED_STATUS_ID, known_status_account
from diagnostics import request_info, validation_details
from catch_e_metrics import record_page_rows
from catch_e_rate_limit import RateLimitWait, open_catch_e


# Active Lease lines seen on the mapped account. Only the first three can vary net.
NET_BUDGETS = frozenset({"FIN", "MFEE", "INS"})
LEASE_BUDGETS = NET_BUDGETS | {"REG", "MAINT", "T", "IFEE", "F", "RSA"}


class APIError(RuntimeError):
    def __init__(self, message, status=None, *, diagnostic=None):
        super().__init__(message)
        self.status = status
        self.diagnostic = diagnostic or {}


class NotSent(APIError):
    """A local cooldown or expired session prevented dispatch."""
    not_sent = True


class ResponseTooLarge(APIError):
    pass


class IdentityError(APIError):
    pass


class CatchEConnectionError(APIError):
    pass


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def strict_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON field")
        result[key] = value
    return result


def invalid_number(_value):
    raise ValueError("Non-finite JSON number")


class CatchEClient:
    REGISTRATION_POSTING_CLASS_ID = "100040"  # RC on the mapped Live account
    HOSTS = {"live": "https://api.catch-e.com", "support": "https://api.support.catch-e.com"}
    SERVER_NAMES = {"live": "production", "support": "support"}
    MAX_RESPONSE = 4 * 1024 * 1024
    TOKEN_SECONDS = 3600
    FLOAT_TYPE = Decimal

    ENTITY_FIELDS = {
        "contract": ("/fm/contracts/", "contract_id"), "driver": ("/fm/drivers/", "driver_id"),
        "client": ("/fm/clients/", "client_id"), "pay_cycle": ("/gb/pay-cycles/", "pay_cycle_id"),
        "quote": ("/qt/quotes/", "quote_id"), "supplier": ("/fm/suppliers/", "supplier_id"),
    }

    def __init__(self, profile, *, opener=None, clock=monotonic, transport=open_catch_e):
        self.profile = profile
        self.opener = opener if opener is not None else build_opener(NoRedirects())
        self.clock = clock
        self.transport = transport
        self.budget_page_size = 2500
        self.token = None
        self.verified = False
        self.expires_at = None

    @property
    def BASE(self):
        return self.HOSTS[self.profile.environment]

    @property
    def client_id(self):
        return self.profile.client_id

    @staticmethod
    def allows_request(method, path, form=None, *, cancelled_id=None):
        if path == "/authenticate":
            return method == "POST" and isinstance(form, dict) and set(form) == {"username", "password", "token_timeout"}
        if method == "GET":
            return (form is None and (path in ("/", "/ping", CatchEClient.CANCELLED_LOOKUP) or
                    re.fullmatch(r"/(?:fm/(?:contracts|suppliers|clients)|qt/quotes|gb/pay-cycles)/[1-9][0-9]{0,9}", path) or
                    re.fullmatch(r"/fm/contracts/[1-9][0-9]{0,9}\?embed=fbt&fbt_year_ending=[1-9][0-9]{3}", path) or
                    path.partition("?")[0] in ("/fm/contract/payment-schedules", "/fm/contract/budgets", "/fm/contract/billing/status", "/fm/contract/payment-structures",
                                                "/fm/suppliers",
                                                "/qt/fuel-types", "/qt/roadside-assistance-plans")))
        if method == "PATCH" and re.fullmatch(r"/qt/quotes/[1-9][0-9]{0,9}", path):
            return bool(cancelled_id and form == {"quote_status_id": cancelled_id})
        if method == "PATCH" and re.fullmatch(r"/fm/contracts/[1-9][0-9]{0,9}", path):
            if isinstance(form, dict) and set(form) == {"contract_status_id", "terminated_date"}:
                return (form["contract_status_id"] == TERMINATED_STATUS_ID
                        and isinstance(form["terminated_date"], str)
                        and bool(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", form["terminated_date"])))
            if isinstance(form, dict) and str(form.get("contract_status_id")) == TERMINATED_STATUS_ID:
                return False
            return isinstance(form, dict) and bool(form) and any(set(form) <= allowed for allowed in (
                {"contract_status_id", "order_status_id"},
                {"reg_renewal", "start_odometer_date", "ctp_managed_flag", "ctp_expiry_date",
                 "fuel_card_flag", "supplier_id_roadside", "roadside_start_date", "roadside_end_date"},
                {"finance_ref", "finance_start", "finance_advance_arrears", "finance_pmt_first_date",
                 "finance_due_day", "report_finance_payments_flag"}))
        if method == "POST" and path == "/fm/contract/budgets/update":
            if not isinstance(form, dict) or set(form) != {
                    "contract_id", "billing_period", "billing_period_item_no", "update_single_period", "budgets"}:
                return False
            budgets = form["budgets"]
            item = form["billing_period_item_no"]
            if isinstance(budgets, dict) and budgets.keys() == {"ECM", "ECMC"}:
                contribution, clearing = budgets["ECM"], budgets["ECMC"]
                return (bool(re.fullmatch(r"[1-9][0-9]{0,9}", str(form["contract_id"])))
                        and form["update_single_period"] == "no"
                        and type(form["billing_period"]) is int and 1 <= form["billing_period"] <= 999
                        and type(item) is int and item == 1
                        and all(isinstance(pair, dict) and set(pair) == {"amount_net", "amount_gst"}
                                and all(type(n) in (int, float) and abs(n) < float("inf") and round(n, 2) == n
                                        for n in pair.values()) for pair in (contribution, clearing))
                        and contribution["amount_net"] > 0 and contribution["amount_gst"] >= 0
                        and all(clearing[k] == -v for k, v in contribution.items()))
            return (bool(re.fullmatch(r"[1-9][0-9]{0,9}", str(form["contract_id"])))
                    and form["update_single_period"] == "no" and type(form["billing_period"]) is int
                    and form["billing_period"] == 1 and type(item) is int and 1 <= item <= 255
                    and isinstance(budgets, dict) and bool(budgets) and budgets.keys() <= LEASE_BUDGETS
                    and all(isinstance(pair, dict) and set(pair) == {"amount_net", "amount_gst"}
                            and all(type(n) in (float, int) and 0 <= n < float("inf") and round(n, 2) == n
                                    for n in pair.values()) for pair in budgets.values()))
        if method == "POST" and path == "/fm/contract/billing/edit":
            keys = {
                "contract_id", "term", "posting_map_id", "contract_start", "start_periodic",
                "billing_interval", "billing_deferred", "payment_method"}
            return isinstance(form, dict) and (set(form) == keys or (
                set(form) == keys | {"contract_end", "periodic_billings"}
                and type(form["periodic_billings"]) is int and form["periodic_billings"] > 0))
        if method == "POST" and path == "/fm/contract/events":
            return (isinstance(form, list) and len(form) == 1 and isinstance(form[0], dict)
                    and set(form[0]) == {"contract_id", "posting_class_id", "event_value", "override_warnings_flag"}
                    and form[0]["posting_class_id"] == CatchEClient.REGISTRATION_POSTING_CLASS_ID
                    and form[0]["override_warnings_flag"] == "yes")
        if method == "POST" and path == "/fm/contract/payment-structures":
            if not isinstance(form, list) or len(form) != 1 or not isinstance(form[0], dict):
                return False
            row = form[0]
            keys = {"contract_id", "payment_type", "supplier_id", "payment_interval", "due_day",
                    "total_payments", "first_payment_due", "amounts"}
            kind = row.get("payment_type")
            if kind == "finance":
                keys.update({"first_payment", "periods_deferred", "first_gst", "regular_gst"})
            elif kind in ("management-fee", "comprehensive-insurance"):
                keys.add("amount_gst")
            else:
                return False
            return set(row) == keys
        return False

    CANCELLED_LOOKUP = "/qt/quote-statuses?description=cancelled&page=1&page_size=25"
    _cancelled_id = None

    def cancelled_status(self):
        if self._cancelled_id is not None:
            return self._cancelled_id
        result = self._request("GET", self.CANCELLED_LOOKUP)
        embedded = result.get("_embedded")
        rows = embedded.get("qt_quote_statuses") if isinstance(embedded, dict) else None
        if str(result.get("page_count")) != "1" or not isinstance(rows, list):
            raise APIError("Incomplete Cancelled quote status lookup.")
        matches = [str(row.get("quote_status_id")) for row in rows if isinstance(row, dict)
                   and str(row.get("description")).strip().casefold() == "cancelled"
                   and row.get("status_flag") == "active"]
        if len(matches) != 1 or not re.fullmatch(r"[1-9][0-9]{0,9}", matches[0]):
            raise APIError("Expected one active Cancelled quote status in Catch-e.")
        self._cancelled_id = matches[0]
        return self._cancelled_id

    def close(self):
        self._cancelled_id = None
        self.token = None
        self.verified = False
        self.expires_at = None

    def check_session(self):
        if not self.token or not self.verified or self.expires_at is None or self.clock() >= self.expires_at:
            self.close()
            raise NotSent("Your Catch-e session has expired. Sign in again.", 401)

    def _request(self, method, path, form=None, *, array_response=False):
        if not self.allows_request(method, path, form, cancelled_id=self._cancelled_id):
            raise APIError("This operation is outside initial contract setup.")
        writing = method != "GET" and path != "/authenticate"
        if path not in ("/", "/authenticate", "/ping"):
            self.check_session()
        headers = {"Client-Id": self.client_id, "Accept": "application/vnd.catch-e-api.v1+json", "Time-Zone": "Australia/Sydney"}
        if method == "GET" and path.partition("?")[0] in ("/fm/contract/budgets", "/fm/contract/payment-schedules"):
            headers["Accept-Encoding"] = "gzip"
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        data = None
        if writing:
            if not known_status_account(self.profile):
                raise APIError("Contract changes require the mapped Live account.")
            headers["Content-Type"] = "application/json"
            data = json.dumps(form, allow_nan=False).encode("utf-8")
        elif form is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            data = urlencode(form).encode("utf-8")
        request = Request(self.BASE + path, headers=headers, data=data, method=method)
        observe("sending", method, path, form)
        try:
            result = self._exchange(request, writing, array_response)
        except APIError as error:
            error.request_info = request_info(method, path, form)
            observe("received", None, error)
            raise
        observe("received", result)
        return result

    def _exchange(self, request, writing, array_response):
        method = request.get_method()
        try:
            timeout = 120 if method == "POST" and request.selector == "/fm/contract/budgets/update" else 35
            with self.transport(self, request, timeout=timeout) as response:
                observe("response_status", getattr(response, "status", None))
                if writing and response.status != (200 if method == "PATCH" else 201):
                    raise APIError("Unexpected save response. Check the saved record before retrying.")
                started = monotonic()
                raw = response.read(self.MAX_RESPONSE + 1)
                read_ms = round((monotonic() - started) * 1000, 2)
                encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
                content_type = response.headers.get_content_type()
        except RateLimitWait as error:
            delay = f" Try again in about {error.seconds} seconds." if error.seconds <= 3600 else " Try again when the rate limit clears."
            if writing:
                raise NotSent("Catch-e cooldown. This save was not sent." + delay, 429) from None
            raise APIError("Catch-e is limiting requests." + delay, 429) from None
        except HTTPError as error:
            status = error.code
            try:
                details = validation_details(error) if writing and status in (400, 422) else {}
            finally:
                error.close()
            if status == 401:
                self.close()
            message = {
                401: "Catch-e rejected the login or your session expired. Sign in again.",
                403: "Catch-e denied this request (HTTP 403). Check API permissions and access to the selected account/record.",
                404: "Catch-e could not find the requested record (HTTP 404).",
                422: "Catch-e rejected the submitted values (HTTP 422).",
                429: "Catch-e is limiting requests. Wait before trying again.",
            }.get(status, f"Catch-e returned HTTP {status}.")
            raise APIError(message, status, diagnostic=details) from None
        except (URLError, OSError, HTTPException):
            raise CatchEConnectionError("Catch-e did not complete the request. Check your connection and the last saved step.") from None
        if len(raw) > self.MAX_RESPONSE:
            raise ResponseTooLarge("Catch-e returned more data than expected. The response was not used.")
        transferred = len(raw)
        if encoding == "gzip" and request.get_header("Accept-encoding") == "gzip":
            decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
            try:
                raw = decoder.decompress(raw, self.MAX_RESPONSE + 1)
            except zlib.error:
                raise APIError("Catch-e returned unreadable compressed data.") from None
            if len(raw) > self.MAX_RESPONSE:
                raise ResponseTooLarge("Catch-e returned more data than expected. The response was not used.")
            if not decoder.eof or decoder.unused_data:
                raise APIError("Catch-e returned incomplete or unexpected compressed data.")
        elif encoding != "identity":
            raise APIError("Catch-e returned an unexpected response encoding.")
        observe("transfer", transferred, len(raw), read_ms, encoding)
        if content_type != "application/json" and not content_type.endswith("+json"):
            raise APIError("Catch-e returned an unexpected response type.")
        try:
            result = json.loads(raw, object_pairs_hook=strict_object, parse_constant=invalid_number, parse_float=self.FLOAT_TYPE)
        except (ValueError, UnicodeError):
            raise APIError("Catch-e returned unreadable or ambiguous JSON.") from None
        if array_response and isinstance(result, list) and all(isinstance(row, dict) for row in result):
            return result
        if array_response or not isinstance(result, dict) or result.get("error") or result.get("success") is False:
            raise APIError("Catch-e returned an unsuccessful or unexpected response.")
        return result

    def authenticate(self, password):
        self.close()
        if not isinstance(password, str) or not password or len(password) > 64:
            raise APIError("Enter your Catch-e API password.")
        expected = self.SERVER_NAMES[self.profile.environment]
        identity = self._request("GET", "/")
        if identity.get("environment") != expected:
            raise APIError("The server did not identify the selected environment. Credentials were not sent.")
        started = self.clock()
        result = self._request("POST", "/authenticate", {"username": self.profile.username, "password": password, "token_timeout": str(self.TOKEN_SECONDS)})
        password = None
        nested = result.get("token")
        token = result.get("access_token") or result.get("accessToken")
        if not token:
            token = nested.get("access_token") or nested.get("accessToken") if isinstance(nested, dict) else nested
        if not isinstance(token, str) or not token or re.search(r"[\x00-\x20\x7f]", token):
            raise APIError("Catch-e did not return a usable sign-in token.")
        self.token = token
        try:
            pong = self._request("GET", "/ping").get("pong")
            if not isinstance(pong, dict) or pong.get("environment") != expected or pong.get("clientId") != self.client_id:
                raise APIError("The authenticated environment or Client ID does not match the selected connection.")
            self.expires_at = started + self.TOKEN_SECONDS
            self.verified = True
        except Exception:
            self.close()
            raise

    def contract_fbt(self, target, year, *, optional=False):
        path = f"/fm/contracts/{identifier(target)}?embed=fbt&fbt_year_ending={year}"
        result = self._request("GET", path)
        if str(result.get("contract_id")) != target:
            raise IdentityError("Catch-e returned FBT for a different contract.")
        embedded = result.get("_embedded")
        fbt = embedded.get("fbt") if isinstance(embedded, dict) else None
        if optional and fbt is None:
            return None
        if not isinstance(fbt, dict) or fbt.get("fbt_year_ending") != f"{year}-03-31":
            raise APIError("Catch-e did not return the requested FBT year.")
        return fbt

    def entity(self, resource, record_id):
        if resource not in self.ENTITY_FIELDS:
            raise APIError("Unsupported read operation.")
        prefix, key = self.ENTITY_FIELDS[resource]
        result = self._request("GET", prefix + identifier(record_id))
        if str(result.get(key)) != record_id:
            raise IdentityError("Catch-e returned a different record. The response was not used.")
        return result


    def billing(self, contract_id):
        result = self._request("GET", "/fm/contract/billing/status?" + urlencode({"contract_id": identifier(contract_id)}))
        observed = result.get("billing_started_flag")
        documented = result.get("billing_started")
        if observed is None:
            observed = documented
        if observed not in ("yes", "no") or (documented is not None and documented != observed):
            raise APIError("Catch-e did not return an unambiguous billing state.")
        return result

    def payment_schedule(self, structure_id):
        rows = self._collection("/fm/contract/payment-schedules",
                                ("contract_payment_schedules", "fm_contract_payment_schedules"),
                                {"contract_payment_structure_id": identifier(structure_id)},
                                ("payment_period_no", "payment_period_item_no", "posting_class_id"), 20, page_size=250)
        if any(str(row.get("contract_payment_structure_id")) != structure_id for row in rows):
            raise IdentityError("Payment schedule belongs to another arrangement.")
        return rows

    def lease_budgets(self, contract_id):
        filters = {"contract_id": identifier(contract_id)}

        def fetch():
            return self._collection("/fm/contract/budgets", ("contract_budgets", "fm_contract_budgets"),
                                    filters, ("id",), 20, page_size=self.budget_page_size)

        try:
            rows = fetch()
        except APIError as error:
            # Some installations may reject large pages. Retry only this read, once.
            if self.budget_page_size == 250 or (error.status not in (400, 422) and not isinstance(error, ResponseTooLarge)):
                raise
            self.budget_page_size = 250
            rows = fetch()
        if any(str(r.get("contract_id")) != contract_id for r in rows):
            raise IdentityError("Lease budget does not match the requested contract.")
        return rows

    def arrangements(self, contract_id):
        results = []
        for status in ("active", "inactive"):
            rows = self._collection("/fm/contract/payment-structures", ("contract_payment_structures", "fm_contract_payment_structures"),
                                    {"contract_id": identifier(contract_id), "status_flag": status},
                                    ("contract_payment_structure_id",), 100)
            if any(str(row.get("contract_id")) != contract_id or row.get("status_flag") != status for row in rows):
                raise APIError("A payment arrangement does not match the selected contract or status.")
            for row in rows:
                identifier(str(row["contract_payment_structure_id"]))
            results.extend(rows)
        if len({str(row["contract_payment_structure_id"]) for row in results}) != len(results):
            raise APIError("An arrangement appears under both statuses. Reload the contract.")
        return results


    def catalogue_entry(self, name, target):
        route, key, field = {
            "fuel": ("/qt/fuel-types", "qt_fuel_types", "fuel_type_id"),
            "roadside": ("/qt/roadside-assistance-plans", "qt_roadside_assistance_plans", "roadside_assistance_plan_id"),
        }[name]
        identifier(target)
        for page in range(1, 6):
            result = self._request("GET", route + "?" + urlencode({"page": page, "page_size": 25}))
            matches = [row for row in self._page_rows(result, (key,)) if str(row.get(field)) == target]
            if result.get("page") != page or len(matches) > 1:
                break
            if matches:
                return matches[0]
            if page >= result["page_count"]:
                break
        raise APIError(f"Cannot resolve the linked quote's {name} selection.")

    def active_supplier(self, code):
        rows = self._collection("/fm/suppliers", ("fm_suppliers",), {"supplier_code": code, "status": "active"}, ("supplier_id",), 1)
        if len(rows) != 1 or rows[0].get("supplier_code") != code or rows[0].get("status") != "Active":
            raise APIError(f"Catch-e did not return one exact active {code} supplier.")
        return identifier(str(rows[0]["supplier_id"]))

    @staticmethod
    def _page_rows(result, keys, page_size=25):
        embedded = result.get("_embedded")
        matches = [embedded[key] for key in keys if key in embedded] if isinstance(embedded, dict) else []
        if (len(matches) != 1 or not isinstance(matches[0], list) or len(matches[0]) > page_size
                or any(not isinstance(row, dict) for row in matches[0])):
            raise APIError("The Catch-e collection is unrecognized; it was not treated as empty.")
        return matches[0]

    def _collection(self, path, keys, filters, id_fields, max_pages, *, page_size=25):
        results, seen, expected = [], set(), None
        for page in range(1, max_pages + 1):
            query = urlencode({**filters, "page_size": page_size, "page": page})
            result = self._request("GET", path + "?" + query)
            rows = self._page_rows(result, keys, page_size)
            record_page_rows(len(rows))
            total, count = result.get("total_items"), result.get("page_count")
            returned_page = result.get("page")
            # Catch-e reports page zero for a verified empty collection.
            empty_page = page == 1 and returned_page == 0 and total == count == 0 and not rows
            if (type(total) is not int or type(count) is not int or not 0 <= count <= max_pages or total < 0
                    or type(returned_page) is not int or (returned_page != page and not empty_page)
                    or (total == 0 and (count > 1 or rows))
                    or (total > 0 and (count == 0 or not rows)) or total > count * page_size
                    or (expected is not None and expected != (total, count))):
                raise APIError("Catch-e collection pages could not be verified. Reload the contract.")
            expected = total, count
            for row in rows:
                identity = tuple(row.get(field) for field in id_fields)
                if any(type(value) not in (str, int) or value == "" for value in identity):
                    raise APIError("A Catch-e collection row is missing its identity.")
                key = tuple(map(str, identity))
                if key in seen:
                    raise APIError("Catch-e repeated a collection row. Reload the contract.")
                seen.add(key)
                results.append(row)
            if page >= count:
                if len(results) != total:
                    raise APIError("The Catch-e collection is incomplete. Reload the contract.")
                return results


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,9}", value):
        raise APIError("Enter a Contract ID of up to 10 digits, without leading zeroes.")
    return value




