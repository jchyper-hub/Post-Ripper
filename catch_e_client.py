"""Catch-e reader: entity mutations are rejected before transport."""

import json
import re
from decimal import Decimal
from http.client import HTTPException
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from catch_e_rate_limit import RateLimitWait, open_catch_e


class APIError(RuntimeError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class IdentityError(APIError):
    pass


class CatchEConnectionError(APIError):
    pass


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,9}", value):
        raise APIError("Enter a Contract ID of up to 10 digits, without leading zeroes.")
    return value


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
    HOSTS = {"live": "https://api.catch-e.com", "support": "https://api.support.catch-e.com"}
    SERVER_NAMES = {"live": "production", "support": "support"}
    MAX_RESPONSE = 4 * 1024 * 1024
    TOKEN_SECONDS = 3600
    FLOAT_TYPE = Decimal
    PAYMENT_CLASSES = ("FIN", "MFEE")
    ECM_CLASSES = ("ECM", "ECMC")
    MAP_FIELDS = "posting_map_id,posting_map_code,gst_on_finance_payment_method"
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
    def allows_request(method, path, form=None):
        if method == "POST":
            return path == "/authenticate" and isinstance(form, dict) and set(form) == {"username", "password", "token_timeout"}
        if method != "GET" or form is not None or not isinstance(path, str):
            return False
        parts = urlsplit(path)
        if parts.scheme or parts.netloc or parts.fragment or "\r" in path or "\n" in path:
            return False
        if parts.path in ("/", "/ping"):
            return not parts.query
        if re.fullmatch(r"/fm/contracts/[1-9][0-9]{0,9}/pay-run-dates", parts.path):
            return not parts.query
        pairs = parse_qsl(parts.query, keep_blank_values=True)
        query = dict(pairs)
        if len(query) != len(pairs):
            return False
        if any(re.fullmatch(prefix + r"[1-9][0-9]{0,9}", parts.path)
               for prefix, _ in CatchEClient.ENTITY_FIELDS.values()):
            if not parts.query:
                return True
            return (parts.path.startswith(CatchEClient.ENTITY_FIELDS["contract"][0])
                    and set(query) == {"embed", "fbt_year_ending"} and query["embed"] == "fbt"
                    and bool(re.fullmatch(r"[1-9][0-9]{3}", query["fbt_year_ending"])))
        contract_id = bool(re.fullmatch(r"[1-9][0-9]{0,9}", query.get("contract_id", "")))
        if parts.path == "/fm/contract/billing/status":
            return contract_id and set(query) == {"contract_id"}
        page_size = query.get("page_size")
        if page_size not in ("25", "100", "250") or not re.fullmatch(r"[1-9][0-9]{0,2}", query.get("page", "")):
            return False
        page = int(query["page"])
        filters = set(query) - {"page", "page_size"}
        if parts.path == "/fm/contract/payment-structures":
            return page_size == "25" and contract_id and filters == {"contract_id", "status_flag"} and query["status_flag"] in ("active", "inactive") and page <= 100
        if parts.path == "/fm/contract/payment-schedules":
            return (filters == {"contract_payment_structure_id"} and page <= 20
                    and bool(re.fullmatch(r"[1-9][0-9]{0,9}", query["contract_payment_structure_id"])))
        if parts.path == "/fm/contract/budgets":
            if filters == {"contract_id"}:
                return contract_id and page_size == "250" and page <= 20
            classes = CatchEClient.PAYMENT_CLASSES + CatchEClient.ECM_CLASSES
            standard = filters == {"contract_id", "posting_class_code"} and query["posting_class_code"] in classes
            ecm_period = (filters == {"contract_id", "posting_class_code", "billing_period"}
                          and query["posting_class_code"] in CatchEClient.ECM_CLASSES
                          and bool(re.fullmatch(r"[1-9][0-9]{0,2}", query["billing_period"])) and page == 1)
            invoice_period = (filters == {"contract_id", "billing_period"}
                              and bool(re.fullmatch(r"[1-9][0-9]{0,2}", query["billing_period"])))
            return contract_id and page <= 20 and (
                standard or (page_size == "25" and (ecm_period or invoice_period)))
        if page_size != "25":
            return False
        if parts.path == "/fm/suppliers":
            return filters == {"supplier_code", "status"} and query["supplier_code"] == "INTERNAL" and query["status"] == "active" and page == 1
        if parts.path == "/gl/posting-maps":
            return filters == {"fields"} and query["fields"] == CatchEClient.MAP_FIELDS and page == 1
        return False

    def close(self):
        self.token = None
        self.verified = False
        self.expires_at = None

    def check_session(self):
        if not self.token or not self.verified or self.expires_at is None or self.clock() >= self.expires_at:
            self.close()
            raise APIError("Your Catch-e session has expired. Sign in again.", 401)

    def _request(self, method, path, form=None, *, array_response=False):
        if not self.allows_request(method, path, form):
            raise APIError("This version of Post Ripper only reads contract information.")
        if path not in ("/", "/authenticate", "/ping"):
            self.check_session()
        headers = {"Client-Id": self.client_id, "Accept": "application/vnd.catch-e-api.v1+json", "Time-Zone": "Australia/Sydney"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        data = None
        if form is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            data = urlencode(form).encode("utf-8")
        request = Request(self.BASE + path, headers=headers, data=data, method=method)
        try:
            with self.transport(self, request, timeout=35) as response:
                raw = response.read(self.MAX_RESPONSE + 1)
                content_type = response.headers.get_content_type()
        except RateLimitWait as error:
            delay = f" Try again in about {error.seconds} seconds." if error.seconds <= 3600 else " Try again when the rate limit clears."
            raise APIError("Catch-e is limiting requests." + delay, 429) from None
        except HTTPError as error:
            status = error.code
            error.close()
            if status == 401:
                self.close()
            message = {
                401: "Catch-e rejected the login or your session expired. Sign in again.",
                403: "Catch-e denied this read (HTTP 403). Check API permissions and access to the selected account/record.",
                404: "Catch-e could not find the requested record (HTTP 404).",
                429: "Catch-e is limiting requests. Wait before trying again.",
            }.get(status, f"Catch-e returned HTTP {status}. No record was changed.")
            raise APIError(message, status) from None
        except (URLError, OSError, HTTPException):
            raise CatchEConnectionError("Catch-e did not complete the request. Check your connection and try again.") from None
        if len(raw) > self.MAX_RESPONSE:
            raise APIError("Catch-e returned more data than expected. The response was not used.")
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

    def entity(self, resource, record_id):
        if resource not in self.ENTITY_FIELDS:
            raise APIError("Unsupported read operation.")
        prefix, key = self.ENTITY_FIELDS[resource]
        result = self._request("GET", prefix + identifier(record_id))
        if str(result.get(key)) != record_id:
            raise IdentityError("Catch-e returned a different record. The response was not used.")
        return result

    def contract_fbt(self, contract_id, year):
        contract_id = identifier(contract_id)
        if type(year) is not int or not 1000 <= year <= 9999:
            raise APIError("Enter a valid FBT year ending.")
        query = urlencode({"embed": "fbt", "fbt_year_ending": year})
        result = self._request("GET", f"/fm/contracts/{contract_id}?{query}")
        if str(result.get("contract_id")) != contract_id:
            raise IdentityError("Catch-e returned FBT for a different contract.")
        embedded = result.get("_embedded", {})
        if not isinstance(embedded, dict):
            raise APIError("Catch-e returned an invalid FBT result.")
        if "fbt" not in embedded:
            return None
        fbt = embedded["fbt"]
        if not isinstance(fbt, dict) or fbt.get("fbt_year_ending") != f"{year}-03-31":
            raise APIError("Catch-e did not return the requested FBT year.")
        return fbt

    def pay_run_dates(self, contract_id):
        return self._request("GET", f"/fm/contracts/{identifier(contract_id)}/pay-run-dates", array_response=True)

    def billing(self, contract_id):
        result = self._request("GET", "/fm/contract/billing/status?" + urlencode({"contract_id": identifier(contract_id)}))
        observed = result.get("billing_started_flag")
        documented = result.get("billing_started")
        if observed is None:
            observed = documented
        if observed not in ("yes", "no") or (documented is not None and documented != observed):
            raise APIError("Catch-e did not return an unambiguous billing state.")
        return result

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

    def schedule(self, structure_id, *, page_size=25):
        rows = self._collection("/fm/contract/payment-schedules", ("contract_payment_schedules", "fm_contract_payment_schedules"),
                                {"contract_payment_structure_id": identifier(structure_id)},
                                ("payment_period_no", "payment_period_item_no", "posting_class_id"), 20, page_size=page_size)
        if any(str(row.get("contract_payment_structure_id")) != structure_id for row in rows):
            raise APIError("A schedule does not belong to the selected payment arrangement.")
        return rows

    def budgets(self, contract_id, code, *, period=None, page_size=25):
        filters = {"contract_id": identifier(contract_id)}
        if code is not None:
            filters["posting_class_code"] = code
        if period is not None:
            if (code is not None and code not in self.ECM_CLASSES) or type(period) is not int or not 1 <= period <= 999:
                raise APIError("Select a valid billing period.")
            filters["billing_period"] = period
        elif code is None:
            raise APIError("Select a billing period to read its Lease budget.")
        rows = self._collection("/fm/contract/budgets", ("contract_budgets", "fm_contract_budgets"),
                                filters, ("id",), 1 if period is not None and code is not None else 20, page_size=page_size)
        if any(str(row.get("contract_id")) != contract_id or (code is not None and row.get("posting_class_code") != code)
               or (period is not None and row.get("billing_period") != period) for row in rows):
            raise APIError("A budget row does not match the selected contract and posting class.")
        return rows

    def all_budgets(self, contract_id):
        target = identifier(contract_id)
        rows = self._collection("/fm/contract/budgets", ("contract_budgets", "fm_contract_budgets"),
                                {"contract_id": target}, ("id",), 20, page_size=250)
        if any(str(row.get("contract_id")) != target for row in rows):
            raise IdentityError("A budget belongs to a different contract.")
        return rows

    def internal_supplier(self):
        rows = self._collection("/fm/suppliers", ("fm_suppliers",), {"supplier_code": "INTERNAL", "status": "active"}, ("supplier_id",), 1)
        if len(rows) != 1 or rows[0].get("supplier_code") != "INTERNAL" or rows[0].get("status") != "Active":
            raise APIError("Catch-e did not return one exact active INTERNAL supplier.")
        return identifier(str(rows[0]["supplier_id"]))

    def posting_map(self, map_id):
        identifier(map_id)
        query = urlencode({"fields": self.MAP_FIELDS, "page_size": 25, "page": 1})
        result = self._request("GET", "/gl/posting-maps?" + query)
        rows = self._page_rows(result, ("gl_posting_maps",))
        matches = [row for row in rows if str(row.get("posting_map_id")) == map_id]
        if len(matches) != 1 or result.get("page") != 1:
            raise APIError("The contract's posting map could not be verified on the bounded configuration read.")
        return matches[0]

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
