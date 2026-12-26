import json
from io import BytesIO
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError

import test_input
import test_settlement


class DiagnosticsTests(TestCase):
    def setUp(self):
        self.case = test_settlement.SettlementTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.folder = self.case.ws.store.directory / "diagnostics"

    def read(self, reply):
        self.assertFalse(reply["ok"])
        self.assertRegex(reply["reference"], r"^PR-\d{4}-\d{4}$")
        report = json.loads((self.folder / (reply["reference"] + ".json")).read_text())
        self.assertEqual(report["reference"], reply["reference"])
        self.assertEqual(report["version"], "1.2.31")
        return report

    def reject_finance(self, body):
        self.assertTrue(self.case.start()["ok"])
        transport = self.case.transport
        def reject(api, request, timeout):
            if request.method == "POST" and request.selector == "/fm/contract/payment-structures":
                raise HTTPError(request.full_url, 422, "rejected", {}, BytesIO(body))
            return transport(api, request, timeout)
        self.case.ws.client.transport = reject
        return self.case.resume()

    def test_422_structure_and_privacy(self):
        body = {"validation_messages":{"0":{
            "supplier_reference":{"duplicateReference":"Private finance ref 001-PRIVATE"},
            "amounts":{"FIN":{"invalidValue":"Do not copy this text"}},
            "unknown":{"privateKey":"synthetic"},
            "first_payment":{"private@example.com":"secret"}
        }}}
        reply = self.reject_finance(json.dumps(body).encode())
        self.case.new_session()
        data = self.read(reply)
        self.assertEqual(data["stage"], "Finance payments")
        self.assertEqual(data["request"]["endpoint"], "/fm/contract/payment-structures")
        self.assertEqual(data["request"]["method"], "POST")
        self.assertEqual(data["http_status"], 422)
        self.assertEqual(data["saved"], ["billing", "registration", "finance"])
        self.assertEqual(data["pending"], [])
        self.assertIn({"field":"supplier_reference", "codes":["duplicateReference"]},data["validation"])
        self.assertIn({"field":"amounts.FIN", "codes":["invalidValue"]},data["validation"])
        self.assertNotIn("duplicateReference", json.dumps(reply))
        for private in ("private@", "privateKey", "001-PRIVATE", "synthetic", "123456", "test-only", "Do not copy"):
            self.assertNotIn(private, json.dumps(data))
        self.assertEqual(len(self.case.writes()), 5)

    def test_fee_rejection_and_new_reference(self):
        self.case.fail = "management-fee"
        self.case.start()
        first = self.read(self.case.resume())
        second = self.read(self.case.resume())
        self.assertEqual(first["stage"], "Management fee")
        self.assertEqual(first["http_status"], 422)
        self.assertIn("payment-finance", first["saved"])
        self.assertNotEqual(first["reference"], second["reference"])
        self.assertEqual(len(self.case.entries), 1)

    def test_zero_fee_and_fractional_gst_do_not_block_submission(self):
        self.case.quote["budgets"]["MFEE"].update(amount_net=0, amount_gst=0.555)
        self.case.start()
        self.assertTrue(self.case.resume()["ok"])
        fee = self.case.entries[-1]
        self.assertEqual(fee["payment_type"], "management-fee")
        self.assertEqual((fee["amounts"], fee["amount_gst"]), ({"MFEE": 0}, 0.555))
        self.assertFalse(self.folder.exists())

    def test_no_raw_body(self):
        reply = self.reject_finance(b"<html>test-private-value</html>")
        self.assertIn("422", reply["error"])
        report = self.read(reply)
        self.assertNotIn("test-private-value", json.dumps(report))

    def test_uncertain_outcome(self):
        self.case.fail = "timeout"
        self.case.start()
        data = self.read(self.case.resume())
        self.assertEqual(data["request"]["payment_type"], "finance")
        self.assertEqual(data["pending"], ["payment-finance"])
        self.assertNotIn("http_status", data)

    def test_no_report_when_successful(self):
        self.case.start()
        self.assertTrue(self.case.resume()["ok"])
        self.assertFalse(self.folder.exists())
        self.assertEqual(len(self.case.calls), 23)

    def test_failed_storage_preserves_error(self):
        self.folder.write_text("unavailable")
        self.case.start()
        self.case.fail = "finance"
        reply = self.case.resume()
        self.assertIsNone(reply["reference"])
        self.assertIn("422", reply["error"])
        self.assertIn("could not be saved", reply["error"])

    def test_no_signin_body(self):
        login = test_input.InputTests()
        login.setUp()
        self.addCleanup(login.doCleanups)
        login.responses[1] = HTTPError("", 401, "", {}, BytesIO(b"private-username"))
        reply = login.login()
        self.folder = login.store.directory / "diagnostics"
        data = self.read(reply)
        self.assertEqual(data["request"], {"method":"POST", "endpoint":"/authenticate"})
        for private in ("synthetic", "example", "demo", "private-username", "password"):
            self.assertNotIn(private, json.dumps(data))

    def test_reference_collision(self):
        self.case.billing["billing_started_flag"] = "yes"
        with patch("diagnostics.secrets.randbelow", side_effect=[1,2,1,2,3,4]):
            first = self.read(self.case.start())
            second = self.read(self.case.start())
        self.assertEqual(first["reference"], "PR-0001-0002")
        self.assertEqual(second["reference"], "PR-0003-0004")

    def test_patch_path_redacted(self):
        self.case.start()
        def reject(api, request, timeout):
            if request.method == "PATCH":
                raise HTTPError("", 422, "", {}, BytesIO(b'{"validation_messages":{"reg_renewal":{"invalid":"private"}}}'))
            return self.case.transport(api, request, timeout)
        self.case.ws.client.transport = reject
        data = self.read(self.case.resume())
        self.assertEqual(data["stage"], "Vehicle")
        self.assertEqual(data["request"]["endpoint"], "/fm/contracts/{id}")
        self.assertNotIn("123456", json.dumps(data))
        self.assertEqual(data["validation"][0]["codes"], ["invalid"])

