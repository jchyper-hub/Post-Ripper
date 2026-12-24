"""Exercise the same blocking acknowledgement used by the desktop bridge."""
from io import BytesIO
from urllib.error import HTTPError
import unittest
import test_settlement


class SkipTests(unittest.TestCase):
    def setUp(self):
        self.case = test_settlement.SettlementTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.prompts = []

    def ok(self, failure):
        self.prompts.append(failure)
        self.assertRegex(failure["reference"], r"^PR-\d{4}-\d{4}$")
        self.assertTrue(failure["after"])
        return True

    def proceed(self):
        return self.case.ws.handle({"op": "continue"}, prompt=self.ok)

    def reject_patch(self, key):
        def transport(api, request, timeout):
            if request.method == "PATCH" and key.encode() in request.data:
                raise HTTPError("", 422, "", {}, BytesIO())
            return self.case.transport(api, request, timeout)
        self.case.ws.client.transport = transport

    def check_partial(self, reply, *names):
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(reply["state"]["phase"], "partial")
        self.assertEqual([i["stage"] for i in reply["state"]["skipped"]], list(names))
        self.assertEqual([i["stage"] for i in self.prompts], list(names))
        self.assertNotIn("complete", self.case.ws.job.receipts)

    def types(self):
        return [item["payment_type"] for item in self.case.entries]

    def test_registration_rejected(self):
        self.case.start()
        self.case.fail = "registration"
        self.check_partial(self.proceed(), "Registration change")
        self.assertIn("Finance", self.prompts[0]["after"])
        self.assertEqual(self.types(), ["finance", "management-fee"])
        self.assertEqual(len([c for c in self.case.calls if c[1] == "/fm/contract/events"]), 1)

    def test_wait_before_next_payment(self):
        self.case.start()
        self.case.fail = "finance"
        def ack(failure):
            self.assertEqual(self.types(), [])
            self.assertEqual(failure["stage"], "Finance payments")
            self.assertIn("Management fee", failure["after"])
            return self.ok(failure)
        reply = self.case.ws.handle({"op":"continue"}, prompt=ack)
        self.check_partial(reply, "Finance payments")
        self.assertEqual(self.types(), ["management-fee"])
        self.assertFalse(self.proceed()["ok"])
        self.assertEqual(self.types(), ["management-fee"])

    def test_recovery_reuses_successful_schedules(self):
        self.case.include_vero()
        self.case.start()
        self.case.fail = "management-fee"
        self.check_partial(self.proceed(), "Management fee")
        self.assertEqual(self.types(), ["finance","comprehensive-insurance"])
        self.case.new_session()
        self.case.fail = None
        self.assertTrue(self.case.start()["ok"])
        self.assertEqual(self.proceed()["state"]["phase"], "done")
        self.assertEqual(self.types(), ["finance","comprehensive-insurance","management-fee"])

    def test_resume_after_three_payment_rejections(self):
        self.case.include_vero()
        self.case.start()

        def reject_payments(api, request, timeout):
            if request.method == "POST" and request.selector == "/fm/contract/payment-structures":
                raise HTTPError("", 422, "", {}, BytesIO())
            return self.case.transport(api, request, timeout)

        self.case.ws.client.transport = reject_payments
        self.check_partial(self.proceed(), "Finance payments", "Management fee", "Comprehensive insurance")
        self.assertEqual(self.types(), [])
        previous_writes = len(self.case.writes())
        self.case.new_session()
        self.assertTrue(self.case.start()["ok"])
        self.assertEqual(self.proceed()["state"]["phase"], "done")
        self.assertEqual(self.types(), ["finance", "management-fee", "comprehensive-insurance"])
        self.assertEqual(len(self.case.writes()) - previous_writes, 3)

    def test_422_and_local_error_before_insurance(self):
        self.case.include_vero()
        self.case.no_internal = True
        self.case.start()
        self.case.fail = "finance"
        self.check_partial(self.proceed(), "Finance payments", "Management fee")
        self.assertNotEqual(self.prompts[0]["reference"], self.prompts[1]["reference"])
        self.assertEqual(self.types(), ["comprehensive-insurance"])

    def test_no_ack_no_next_write(self):
        self.case.fail = "finance"
        self.case.start()
        reply = self.case.ws.handle({"op":"continue"}, prompt=lambda failure:False)
        self.assertFalse(reply["ok"])
        self.assertEqual(self.types(), [])

    def test_roadside_lookup_only(self):
        self.case.quote["roadside_assistance"] = {"included_flag":"yes"}
        self.case.start()
        self.check_partial(self.proceed(), "Roadside assistance")
        self.assertNotIn("supplier_id_roadside", self.case.contract)
        self.assertEqual(self.case.contract["ctp_managed_flag"], "yes")
        self.assertEqual(self.case.contract["fuel_card_flag"], "yes")
        self.assertEqual(self.types(), ["finance","management-fee"])

    def test_vehicle_save_failure(self):
        self.reject_patch("reg_renewal")
        self.case.start()
        self.check_partial(self.proceed(), "Vehicle")
        self.assertEqual(self.types(), ["finance","management-fee"])

    def test_finance_dependency(self):
        self.reject_patch("finance_ref")
        self.case.start()
        self.check_partial(self.proceed(), "Finance")
        self.assertEqual(self.types(), ["management-fee"])

    def test_last_step(self):
        self.case.include_vero()
        self.case.start()
        self.case.fail = "comprehensive-insurance"
        self.check_partial(self.proceed(), "Comprehensive insurance")
        self.assertEqual(self.types(), ["finance","management-fee"])

    def test_session_expired_while_paused(self):
        self.case.start()
        self.case.fail = "finance"
        def expire(failure):
            self.case.ws.client.close()
            return self.ok(failure)
        reply = self.case.ws.handle({"op":"continue"}, prompt=expire)
        self.assertFalse(reply["ok"])
        self.assertFalse(reply["state"]["connected"])
        self.assertEqual(self.types(), [])

    def test_target_mismatch_cannot_skip(self):
        self.case.start()
        self.case.contract["quote_id"] = "100"
        self.assertFalse(self.proceed()["ok"])
        self.assertFalse(self.prompts)
        self.assertEqual(len(self.case.writes()), 2)

    def test_lost_billing_receipt_lease_pause(self):
        self.case.fail = "billing"
        reply = self.case.ws.handle(dict(op="start", inputs=test_settlement.INPUTS), prompt=self.ok)
        self.assertEqual(reply["state"]["phase"], "lease")
        self.assertEqual(len(self.case.writes()), 2)
        self.check_partial(self.proceed(), "Billing")
        self.assertEqual(len(self.case.writes()), 7)

    def test_timeout_never_repeats_uncertain_payment(self):
        self.case.start()
        self.case.fail = "timeout"
        def ack(failure):
            self.case.fail = None
            return self.ok(failure)
        reply = self.case.ws.handle({"op":"continue"}, prompt=ack)
        self.check_partial(reply, "Finance payments")
        self.assertEqual(self.types(), ["finance", "management-fee"])
        self.assertIn("pending", self.case.ws.job.receipts["payment-finance"])

    def test_skip_an_existing_arrangement(self):
        self.case.entries.append(dict(contract_payment_structure_id="7", contract_id="123456",
                                      payment_type="finance",status_flag="inactive"))
        self.case.start()
        self.check_partial(self.proceed(), "Finance payments")
        self.assertEqual(self.types(), ["finance", "management-fee"])

