import json
import tempfile
import unittest
from email.message import Message
from io import BytesIO
from urllib.error import HTTPError

from app import DesktopBridge, APP_PAGE
from app_settings import SettingsStore
from workspace import CatchEClient, Workspace, capture


PROFILE = {"environment": "support", "client_id": "example", "username": "demo"}
INPUTS = {"contractId": "123456", "settlement": "29/02/2028",
          "firstBilling": "01/01/2027", "financeRef": "001"}


class InputTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = SettingsStore(folder.name)
        self.requests = []
        self.now = 0
        self.responses = [{"environment": "support"}, {"token": {"access_token": "test-token"}},
                          {"pong": {"environment": "support", "clientId": "example"}}]
        self.workspace = Workspace(self.store, lambda profile: CatchEClient(
            profile, transport=self.transport, clock=lambda: self.now),
            lambda: {"clientId": "example", "catchUsername": "demo", "catchPassword": "synthetic"})

    def transport(self, client, request, timeout):
        self.requests.append(request)
        value = self.responses.pop(0)
        if isinstance(value, Exception):
            raise value
        response = BytesIO(json.dumps(value).encode())
        response.headers = Message()
        response.headers["Content-Type"] = "application/json"
        return response

    def login(self):
        return self.workspace.handle(dict(op="sign_in_saved", profile=PROFILE))

    def test_support_cannot_write(self):
        self.assertTrue(self.login()["ok"])
        reply = self.workspace.handle(dict(op="start", inputs=INPUTS))
        self.assertFalse(reply["ok"])
        self.assertEqual(capture(INPUTS), dict(INPUTS, settlement="2028-02-29", firstBilling="2027-01-01", registration="TBA"))
        self.assertEqual([r.selector for r in self.requests], ["/", "/authenticate", "/ping"])
        self.assertEqual(self.requests[-1].get_header("Authorization"), "Bearer test-token")
        for text in ("synthetic", "test-token", "123456"):
            self.assertNotIn(text, self.store.path.read_text()+json.dumps(reply))
        self.workspace.handle(dict(op="sign_out"))
        self.assertIsNone(self.workspace.inputs)
        self.assertFalse(self.workspace.snapshot()["connected"])

    def test_blank_registration(self):
        self.assertEqual(capture(dict(INPUTS, registration="   "))["registration"], "TBA")
        self.assertEqual(capture(dict(INPUTS, registration=""))["registration"], "TBA")

    def test_wrong_environment(self):
        self.responses[0]["environment"] = "production"
        self.assertFalse(self.login()["ok"])
        self.assertEqual(len(self.requests), 1)

    def test_wrong_saved_user(self):
        self.assertFalse(self.workspace.handle(dict(op="sign_in_saved", profile=dict(PROFILE, username="another")))["ok"])
        self.assertFalse(self.requests)

    def test_wrong_client(self):
        self.responses[-1]["pong"]["clientId"] = "other"
        self.assertFalse(self.login()["ok"])
        self.assertFalse(self.workspace.snapshot()["connected"])

    def test_unauthorized(self):
        self.responses[-1] = HTTPError("", 401, "", {}, None)
        self.assertFalse(self.login()["ok"])
        self.assertFalse(self.workspace.snapshot()["connected"])

    def test_expiry(self):
        self.assertTrue(self.workspace.handle(dict(op="sign_in", profile=PROFILE, password="synthetic"))["ok"])
        self.now = 3601
        reply = self.workspace.handle(dict(op="start", inputs=INPUTS))
        self.assertFalse(reply["ok"])
        self.assertFalse(reply["state"]["connected"])

    def test_desktop_options_roundtrip(self):
        options = dict(self.store.options, landing="quick", remember=False, systemTheme=True)
        reply = self.workspace.handle(dict(op="options", options=options))
        self.assertTrue(reply["ok"])
        self.assertEqual(SettingsStore(self.store.directory).options, options)
        for invalid in (dict(options, autoOpen=1), dict(options, landing="bad"), {}, None):
            self.assertFalse(self.workspace.handle(dict(op="options", options=invalid))["ok"])
        self.assertEqual(SettingsStore(self.store.directory).options, options)

    def test_renewal_preserves_session_only_for_same_account(self):
        responses = self.responses.copy()
        self.assertTrue(self.login()["ok"])
        old = self.workspace.client
        self.workspace.inputs = INPUTS
        self.responses.extend(responses)
        self.assertTrue(self.workspace.handle({"op":"reconnect"})["ok"])
        self.assertFalse(old.verified)
        self.assertEqual(self.workspace.inputs, INPUTS)
        self.now = 3601
        state = self.workspace.snapshot()
        self.assertTrue(state["expired"])
        self.assertIsNone(self.workspace.inputs)
        self.responses.extend(responses)
        self.assertTrue(self.workspace.handle({"op":"reconnect"})["ok"])
        self.assertEqual(self.workspace.inputs, INPUTS)
        self.now += 3601
        self.workspace.snapshot()
        self.responses.extend(responses)
        self.assertTrue(self.workspace.handle(dict(op="sign_in",profile=dict(PROFILE,username="new"),
                                                   password="synthetic"))["ok"])
        self.assertIsNone(self.workspace.inputs)

    def test_default_accent(self):
        self.assertEqual(self.store.accent, "#155be0")
        self.store.save(theme="dark")
        self.assertEqual(SettingsStore(self.store.directory).accent, "#155be0")

    def test_appearance(self):
        self.workspace.handle(dict(op="appearance", theme="dark", accent="#abcdef"))
        loaded = SettingsStore(self.store.directory)
        self.assertEqual((loaded.theme, loaded.accent), ("dark", "#abcdef"))

    def test_input_format(self):
        with self.assertRaises(ValueError):
            capture(dict(INPUTS, settlement="31/02/2026"))

    def test_reject_other_actions(self):
        bridge = DesktopBridge(self.workspace)
        self.assertIsNone(bridge.decode(APP_PAGE, json.dumps(dict(op="apply", id=1))))
        self.assertIsNone(bridge.decode("https://example.org", json.dumps(dict(op="get_state", id=1))))
        self.assertFalse(CatchEClient.allows_request("PATCH", "/fm/contracts/123456"))
