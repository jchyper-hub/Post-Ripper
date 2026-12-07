import io
import json
import tempfile
import unittest
from dataclasses import asdict
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError

from app import APP_PAGE, DesktopBridge, allows_page, allows_resource
from app_settings import Profile, SettingsError, SettingsStore
from catch_e_client import APIError, CatchEClient, IdentityError
from catch_e_rate_limit import CatchERateLimiter, catch_e_pacing
from contract_workspace import ContractWorkspace, date_value


PROFILE = Profile("support", "example-client", "example-api")


class RateLimitTests(unittest.TestCase):
    def test_long_rate_limit_returns_to_desktop_with_retry_time(self):
        calls, sleeps = [], []
        headers = Message()
        headers["Retry-After"] = "120"

        def open_response(request, *, timeout):
            calls.append(timeout)
            raise HTTPError(request.full_url, 429, "Throttled", headers, io.BytesIO())

        limiter = CatchERateLimiter(clock=lambda: 10, wait=sleeps.append)
        opener = SimpleNamespace(open=open_response)
        reader = CatchEClient(PROFILE, clock=lambda: 10, opener=opener,
                              transport=lambda _, request, timeout: limiter.open(opener, request, timeout=timeout))
        reader.token, reader.verified, reader.expires_at = "synthetic-token", True, 100
        for _ in range(2):
            with self.assertRaisesRegex(APIError, "Try again in about 120 seconds") as caught:
                reader.entity("contract", "123")
            self.assertEqual(caught.exception.status, 429)
        self.assertEqual(calls, [35])
        self.assertEqual(sleeps, [])
        request = SimpleNamespace(get_method=lambda: "POST")
        with self.assertRaisesRegex(RuntimeError, "120"):
            limiter.open(opener, request, timeout=35)
        self.assertEqual(calls, [35])
        self.assertEqual(sleeps, [])

    def test_batch_pacing_restores_normal_spacing(self):
        now, sent = [10], []
        limiter = CatchERateLimiter(clock=lambda: now[0], wait=lambda delay: now.__setitem__(0, now[0] + delay))
        opener = SimpleNamespace(open=lambda request, timeout: sent.append(now[0]))
        request = SimpleNamespace(get_method=lambda: "GET")
        limiter.open(opener, request, timeout=35)
        with catch_e_pacing(1.6):
            limiter.open(opener, request, timeout=35)
        limiter.open(opener, request, timeout=35)
        self.assertEqual(sent, [10, 11.6, 12.1])

    def test_payroll_invoice_period_is_a_bounded_read(self):
        path = "/fm/contract/budgets?contract_id=123&billing_period=9&page_size=25&page=1"
        self.assertTrue(CatchEClient.allows_request("GET", path))
        self.assertFalse(CatchEClient.allows_request("POST", path))
        self.assertFalse(CatchEClient.allows_request("GET", path.replace("&billing_period=9", "")))
        self.assertFalse(CatchEClient.allows_request("GET", path.replace("page=1", "page=21")))


class Response(io.BytesIO):
    def __init__(self, data, content_type="application/json"):
        super().__init__(data if isinstance(data, bytes) else json.dumps(data).encode())
        self.headers = Message()
        self.headers["Content-Type"] = content_type


class Transport:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def __call__(self, reader, request, timeout):
        self.requests.append(request)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return Response(response)


def client(*responses):
    transport = Transport(*responses)
    reader = CatchEClient(PROFILE, clock=lambda: 10, transport=transport)
    reader.token, reader.verified, reader.expires_at = "synthetic-token", True, 100
    return reader, transport


def structure(sid="200", status="active", contract="123"):
    return {"contract_payment_structure_id": sid, "contract_id": contract, "status_flag": status,
            "payment_type": "finance", "payment_interval": "monthly", "total_payments": 48,
            "periods_deferred": 1, "first_payment_due": "2027-01-20"}


def page(rows, total=None, pages=1, number=1):
    return {"_embedded": {"contract_payment_structures": rows}, "total_items": len(rows) if total is None else total,
            "page_count": pages, "page": number}


class ClientTests(unittest.TestCase):
    def test_mutations_and_arbitrary_routes_never_reach_transport(self):
        reader, transport = client()
        for method, path, form in [("PATCH", "/fm/contracts/123", None), ("POST", "/fm/contract/payment-structures", {}),
                                    ("GET", "https://example.com/", None), ("GET", "/fm/contracts/123?embed=fbt", None),
                                    ("GET", "/gb/api/permissions", None), ("POST", "/authenticate", {"password": "x"})]:
            with self.subTest(method=method, path=path), self.assertRaises(APIError):
                reader._request(method, path, form)
        self.assertEqual(transport.requests, [])

    def test_server_environment_verified_before_password_submission(self):
        reader, transport = client({"environment": "production"})
        with self.assertRaisesRegex(APIError, "Credentials were not sent"):
            reader.authenticate("synthetic-password")
        self.assertEqual(len(transport.requests), 1)
        self.assertEqual(transport.requests[0].get_method(), "GET")
        self.assertIsNone(transport.requests[0].data)

    def test_authenticated_tenant_mismatch_discards_token(self):
        reader, _ = client({"environment": "support"}, {"token": "synthetic-token"},
                           {"pong": {"environment": "support", "clientId": "other-client"}})
        with self.assertRaises(APIError):
            reader.authenticate("synthetic-password")
        self.assertIsNone(reader.token)
        self.assertFalse(reader.verified)

    def test_successful_authentication_is_the_only_post(self):
        reader, transport = client({"environment": "support"}, {"token": {"access_token": "synthetic-token"}},
                                   {"pong": {"environment": "support", "clientId": PROFILE.client_id}})
        reader.authenticate("synthetic-password")
        self.assertTrue(reader.verified)
        self.assertEqual([x.get_method() for x in transport.requests], ["GET", "POST", "GET"])
        self.assertTrue(transport.requests[1].full_url.endswith("/authenticate"))

    def test_duplicate_and_nonfinite_json_rejected(self):
        for data in [b'{"contract_id":"123","contract_id":"999"}', b'{"contract_id":"123","term":NaN}']:
            reader, _ = client(data)
            with self.subTest(data=data), self.assertRaises(APIError):
                reader.entity("contract", "123")

    def test_wrong_contract_identity_rejected(self):
        reader, _ = client({"contract_id": "999"})
        with self.assertRaises(IdentityError):
            reader.entity("contract", "123")

    def test_oversized_response_rejected(self):
        reader, _ = client(b"x" * 101)
        reader.MAX_RESPONSE = 100
        with self.assertRaisesRegex(APIError, "more data"):
            reader.entity("contract", "123")

    def test_expired_session_makes_no_request(self):
        reader, transport = client()
        reader.expires_at = 9
        with self.assertRaises(APIError):
            reader.entity("contract", "123")
        self.assertEqual(transport.requests, [])
        self.assertIsNone(reader.token)

    def test_billing_flag_requires_explicit_unambiguous_value(self):
        for response in [{}, {"billing_started_flag": None}, {"billing_started_flag": "unknown"},
                         {"billing_started_flag": "no", "billing_started": "yes"}]:
            reader, _ = client(response)
            with self.subTest(response=response), self.assertRaises(APIError):
                reader.billing("123")
        reader, _ = client({"billing_started_flag": "no"})
        self.assertEqual(reader.billing("123")["billing_started_flag"], "no")

    def test_arrangements_paginate_and_include_inactive(self):
        reader, transport = client(page([structure("200")], 2, 2), page([structure("201")], 2, 2, 2), page([structure("202", "inactive")]))
        self.assertEqual(len(reader.arrangements("123")), 3)
        self.assertIn("page=2", transport.requests[1].full_url)
        self.assertIn("status_flag=inactive", transport.requests[2].full_url)

    def test_unknown_arrangement_shape_is_not_empty(self):
        reader, _ = client({"_embedded": {"unknown": []}, "total_items": 0, "page_count": 0})
        with self.assertRaisesRegex(APIError, "not treated as empty"):
            reader.arrangements("123")

    def test_arrangement_owner_and_duplicate_ids_checked(self):
        for responses in [(page([structure(contract="999")]),), (page([structure(), structure()]),)]:
            reader, _ = client(*responses)
            with self.assertRaises(APIError):
                reader.arrangements("123")

    def test_incomplete_and_changing_payment_pages_rejected(self):
        for responses in [(page([], total=1),), (page([structure()], 2, 2), page([structure("201")], 3, 2, 2))]:
            reader, _ = client(*responses)
            with self.assertRaises(APIError):
                reader.arrangements("123")

    def test_401_discards_token(self):
        reader, _ = client(HTTPError("https://example.invalid/", 401, "denied", Message(), None))
        with self.assertRaises(APIError):
            reader.entity("contract", "123")
        self.assertIsNone(reader.token)

    def test_route_query_must_be_narrow(self):
        for path in ["/fm/contract/billing/status", "/fm/contract/billing/status?contract_id=123&contract_id=999",
                     "/fm/contract/payment-structures?contract_id=123&status_flag=all&page_size=-1&page=1"]:
            self.assertFalse(CatchEClient.allows_request("GET", path))


class FakeClient:
    def __init__(self, profile):
        self.profile = profile
        self.open = False
        self.fail_contract = False
        self.wrong_employer = False
        self.optional_denied = False
        self.unknown_billing = False

    def authenticate(self, password):
        if password != "synthetic-password":
            raise APIError("Sign-in failed", 401)
        self.open = True

    def close(self):
        self.open = False

    def check_session(self):
        if not self.open:
            raise APIError("Session expired", 401)

    def entity(self, kind, record_id):
        if kind == "contract":
            if self.fail_contract:
                raise APIError("Not found", 404)
            return {"contract_id": record_id, "driver_id": "456", "client_id": "789", "pay_cycle_id": "2",
                    "description": "Example vehicle", "contract_start": "0000-00-00", "finance_end": "2030-11-05", "finance_ref": "SYNTHETIC-REF", "term": 48}
        if kind == "driver":
            return {"driver_id": record_id, "client_id": "000" if self.wrong_employer else "789", "pay_cycle_id": "1", "given_name": "Example", "surname": "Driver", "home_email": "excluded@example.invalid"}
        if kind == "client":
            if self.optional_denied:
                raise APIError("Read denied", 403)
            return {"client_id": record_id, "name": "Example employer", "bank_account_number": "NEVER-EXPOSE"}
        return {"pay_cycle_id": record_id, "pay_cycle_code": "monthly" if record_id == "2" else "fortnightly",
                "description": "Monthly" if record_id == "2" else "Fortnightly", "billing_flag": "yes"}

    def billing(self, contract_id):
        if self.unknown_billing:
            raise APIError("Billing state unverified")
        return {"billing_started_flag": "no", "billing_structure": {"billing_interval": "monthly", "periodic_start_date": "", "periodic_billings": 48}, "rental_billing_summary": {}}

    def arrangements(self, contract_id):
        if self.optional_denied:
            raise APIError("Read denied", 403)
        return []

    def internal_supplier(self):
        return "321"


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = SettingsStore(self.directory.name)
        self.workspace = ContractWorkspace(self.store, profile=PROFILE, client_factory=FakeClient,
            saved_login=lambda: {"clientId": PROFILE.client_id, "catchUsername": PROFILE.username, "catchPassword": "synthetic-password"})

    def sign_in(self):
        self.assertTrue(self.workspace.sign_in(asdict(PROFILE), use_saved=True)["ok"])

    def test_loaded_view_is_minimized_and_pay_cycles_remain_distinct(self):
        self.sign_in()
        self.assertTrue(self.workspace.load_contract("123")["ok"])
        view = self.workspace.snapshot()["contract"]
        self.assertEqual(view["driverName"], "Example Driver")
        self.assertEqual(view["employerName"], "Example employer")
        self.assertFalse(any("different pay cycles" in x for x in view["issues"]))
        self.assertEqual(view["inputs"]["settlementDate"], None)
        self.assertNotIn("financeEnd", view["inputs"])
        self.assertEqual(next(row["value"] for row in view["rows"] if row["label"] == "Finance end"), "2030-11-05")
        self.assertNotIn("home_email", json.dumps(view))
        self.assertNotIn("NEVER-EXPOSE", json.dumps(view))

    def test_failed_lookup_clears_previous_record(self):
        self.sign_in(); self.workspace.load_contract("123")
        self.workspace.reader.fail_contract = True
        self.assertFalse(self.workspace.load_contract("999")["ok"])
        self.assertIsNone(self.workspace.snapshot()["contract"])

    def test_mismatched_employer_blocks_record(self):
        self.sign_in(); self.workspace.reader.wrong_employer = True
        self.assertFalse(self.workspace.load_contract("123")["ok"])
        self.assertIsNone(self.workspace.snapshot()["contract"])

    def test_optional_denials_are_unavailable_not_empty(self):
        self.sign_in(); self.workspace.reader.optional_denied = True
        self.assertTrue(self.workspace.load_contract("123")["ok"])
        view = self.workspace.snapshot()["contract"]
        self.assertIsNone(view["arrangements"])
        self.assertIsNone(view["employerName"])
        self.assertGreaterEqual(len(view["issues"]), 2)

    def test_unknown_billing_state_is_not_no(self):
        self.sign_in(); self.workspace.reader.unknown_billing = True
        self.assertTrue(self.workspace.load_contract("123")["ok"])
        self.assertIsNone(self.workspace.snapshot()["contract"]["billingStarted"])

    def test_expired_session_and_sign_out_clear_record(self):
        self.sign_in(); self.workspace.load_contract("123"); self.workspace.reader.close()
        self.assertEqual(self.workspace.snapshot()["state"], "lost")
        self.assertIsNone(self.workspace.snapshot()["contract"])
        self.sign_in(); self.workspace.load_contract("123"); self.workspace.sign_out()
        self.assertIsNone(self.workspace.snapshot()["contract"])

    def test_saved_account_must_match_before_authentication(self):
        self.workspace.saved_login = lambda: {"clientId": "wrong-client", "catchUsername": PROFILE.username, "catchPassword": "synthetic-password"}
        self.assertFalse(self.workspace.sign_in(asdict(PROFILE), use_saved=True)["ok"])
        self.assertIsNone(self.workspace.reader)

    def test_parallel_read_rejected_without_changing_current_request(self):
        self.sign_in(); self.workspace._start("load_contract")
        try:
            with self.assertRaisesRegex(APIError, "Wait"):
                self.workspace.load_contract("123")
            self.assertEqual(self.workspace.snapshot()["busy"], "load_contract")
        finally:
            self.workspace._finish()

    def test_preferences_never_contain_password_or_contract(self):
        self.sign_in(); self.workspace.load_contract("123")
        saved = self.store.path.read_text()
        self.assertNotIn("synthetic-password", saved)
        self.assertNotIn("SYNTHETIC-REF", saved)
        self.assertEqual(set(json.loads(saved)), {"theme", "profile"})

    def test_zero_and_invalid_dates_are_not_defaulted_to_today(self):
        self.assertIsNone(date_value("0000-00-00"))
        self.assertEqual(date_value("2026-02-30"), "Unavailable")

    def test_bridge_rejects_writes_origins_and_extra_keys(self):
        bridge = DesktopBridge(self.workspace)
        for source, request in [("https://other.example/index.html", {"id": 1, "op": "get_state"}),
                                (APP_PAGE, {"id": 1, "op": "apply"}),
                                (APP_PAGE, {"id": 1, "op": "get_state", "path": "/fm/contracts/123"}),
                                (APP_PAGE, {"id": True, "op": "get_state"})]:
            self.assertIsNone(bridge.decode(source, json.dumps(request)))
        self.assertIsNotNone(bridge.decode(APP_PAGE, '{"id":1,"op":"get_state"}'))
        self.assertIsNone(bridge.decode(APP_PAGE, '{"id":1,"op":"sign_out","op":"get_state"}'))

    def test_local_content_rules_reject_external_or_nonget_resources(self):
        self.assertTrue(allows_page(APP_PAGE))
        self.assertFalse(allows_page(APP_PAGE + "?x=1"))
        self.assertFalse(allows_resource("https://evil.example/app.js", "GET"))
        self.assertFalse(allows_resource(APP_PAGE, "POST"))

    def test_profile_never_accepts_password_or_endpoint(self):
        for extra in [{"password": "x"}, {"host": "https://other.example"}]:
            with self.assertRaises(SettingsError):
                Profile.parse({**asdict(PROFILE), **extra})

    def test_theme_preference_roundtrips_without_record_data(self):
        self.store.save(profile=PROFILE, theme="dark")
        restored = SettingsStore(self.directory.name)
        self.assertEqual(restored.theme, "dark")
        self.assertEqual(restored.profile, PROFILE)

    def test_wrong_optional_entity_identity_is_not_hidden(self):
        self.sign_in()
        original = self.workspace.reader.entity
        def wrong(kind, record_id):
            if kind == "client":
                raise IdentityError("Wrong record")
            return original(kind, record_id)
        self.workspace.reader.entity = wrong
        self.assertFalse(self.workspace.load_contract("123")["ok"])
        self.assertIsNone(self.workspace.snapshot()["contract"])


if __name__ == "__main__":
    unittest.main()
