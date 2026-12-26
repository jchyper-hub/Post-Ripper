"""Offline recovery, stage isolation and write safety across desktop sessions."""
import json
import unittest
from dataclasses import replace
from unittest.mock import patch

import test_ecm
import test_settlement
from test_input import INPUTS


def resume_request(row, stage=""):
    return dict(op="start", resumeKey=row["key"], revision=row["revision"], retryStage=stage)


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.c = test_settlement.SettlementTests()
        self.c.setUp()
        self.addCleanup(self.c.doCleanups)

    def pending(self):
        return self.c.ws.snapshot()["recoveries"]

    def partial(self, error):
        self.c.start()
        self.c.fail = error
        reply = self.c.ws.handle(dict(op="continue"), prompt=lambda item: True)
        self.assertEqual(reply["state"]["phase"], "partial", reply.get("error"))
        self.c.fail = None
        return reply["state"]

    def test_restart_protected_inputs_and_payroll_only(self):
        c = self.c
        inputs = dict(INPUTS, registration="EXAMPLE99", financeRef="PRIVATE998")
        c.ws.handle(dict(op="start", inputs=inputs))
        path = c.ws.job.path
        for value in ("EXAMPLE99", "PRIVATE998", "synthetic"):
            self.assertNotIn(value, path.read_text())
        c.new_session()
        r = self.pending()[0]
        before = len(c.writes())
        reply = c.ws.handle(resume_request(r))
        self.assertEqual(reply["state"]["inputs"], inputs)
        self.assertEqual(len(c.writes()), before)
        self.assertEqual(c.resume()["state"]["phase"], "done")
        c.new_session()
        payroll = self.pending()[0]
        self.assertTrue(payroll["payroll"])
        before = len(c.calls)
        self.assertTrue(c.ws.handle(resume_request(payroll))["state"]["payrollReady"])
        self.assertTrue(c.ws.handle(dict(op="skip_payroll"))["ok"])
        self.assertEqual(len(c.calls), before)
        c.new_session()
        self.assertFalse(self.pending())
        self.assertTrue(json.loads(path.read_text())["steps"]["complete"])
        self.assertFalse(c.start()["ok"])

    def test_wrong_profile_and_stale_revision_blocked(self):
        c = self.c
        c.start()
        c.new_session()
        row = self.pending()[0]
        before = len(c.calls)
        c.ws.client.profile = replace(c.ws.client.profile, username="other")
        self.assertFalse(self.pending())
        self.assertFalse(c.ws.handle(resume_request(row))["ok"])
        c.new_session()
        row["revision"] = "stale"
        self.assertFalse(c.ws.handle(resume_request(row))["ok"])
        self.assertEqual(len(c.calls), before)

    def test_two_unfinished_contracts(self):
        from settlement import Settlement
        from workspace import capture
        c = self.c
        c.start()
        job = Settlement(c.ws.client,capture(dict(INPUTS,contractId="654321")),c.ws.store.directory)
        with job.exclusive():
            job.keep_recovery = True
            job.save("target","example")
        c.new_session()
        self.assertEqual({item["contract"] for item in self.pending()}, {"123456","654321"})

    def test_defer_lease_does_not_post_variance_or_allow_payroll(self):
        c = self.c
        c.start()
        reply = c.ws.handle(dict(op="continue",deferLease=True))
        self.assertEqual(reply["state"]["phase"], "partial")
        self.assertFalse(reply["state"]["payrollReady"])
        self.assertFalse(c.ws.handle(dict(op="payroll"))["ok"])
        self.assertEqual(len(c.entries), 2)
        self.assertFalse(any(p.endswith("budgets/update") for _,p,_ in c.calls))
        c.new_session()
        before = len(c.writes())
        self.assertTrue(c.ws.handle(resume_request(self.pending()[0]))["ok"])
        self.assertEqual(c.ws.job.phase,"done")
        self.assertEqual([set(body["budgets"]) for body in c.writes()[before:]], [{"FIN"}])

    def test_retry_one_payment_then_reconcile(self):
        c = self.c
        state = self.partial("management-fee")
        self.assertFalse(state["payrollReady"])
        c.new_session()
        n = len(c.writes())
        reply = c.ws.handle(resume_request(self.pending()[0],"Management fee"))
        self.assertTrue(reply["ok"],reply.get("error"))
        self.assertEqual(len(c.writes()),n+1)
        self.assertEqual(c.writes()[-1][0]["payment_type"],"management-fee")
        c.new_session()
        self.assertTrue(c.ws.handle(resume_request(self.pending()[0]))["ok"])
        self.assertEqual(c.ws.job.phase,"done")
        self.assertEqual([set(body["budgets"]) for body in c.writes()[n+1:]], [{"FIN"}])

    def test_independent_failure_allows_verified_payroll_then_registration_only(self):
        c = self.c
        c.ws.handle(dict(op="testing",enabled=True))
        state = self.partial("registration")
        self.assertTrue(state["payrollReady"])
        c.new_session()
        n_calls = len(c.calls)
        reply = c.ws.handle(resume_request(self.pending()[0], "Payroll advice"))
        self.assertTrue(reply["state"]["payrollReady"])
        self.assertEqual(reply["state"]["phase"],"partial")
        self.assertEqual(len(c.calls),n_calls)
        with patch("workspace.payroll_advice.prepare",return_value=dict(rates=[])):
            reply = c.ws.handle(dict(op="payroll"))
        self.assertTrue(reply["ok"], reply.get("error"))
        self.assertEqual(reply["state"]["report"]["outcome"],"outstanding_payroll_generated")
        c.new_session()
        n = len(c.writes())
        reply = c.ws.handle(resume_request(self.pending()[0],"Registration change"))
        self.assertEqual(reply["state"]["phase"],"done",reply.get("error"))
        self.assertTrue(reply["state"]["payrollClosed"])
        self.assertEqual(len(c.writes()),n+1)
        self.assertEqual(len(c.events),1)
        c.new_session()
        self.assertFalse(self.pending())

    def test_unknown_event_never_replayed(self):
        self.partial("event_timeout")
        c = self.c
        c.new_session()
        n = len(c.writes())
        reply = c.ws.handle(resume_request(self.pending()[0],"Registration change"))
        self.assertFalse(reply["ok"])
        self.assertEqual(len(c.writes()),n)
        self.assertEqual(len(c.events),1)

    def test_resume_interrupted_ecm_verifies_pending_period_first(self):
        flow = test_ecm.Workflow()
        flow.setUp()
        self.addCleanup(flow.doCleanups)
        f = flow.fixture
        f.begin()
        flow.issue = "lost-read"
        self.assertFalse(f.proceed()["ok"])
        client = f.case.ws.client
        f.case.new_session()
        f.case.ws.client.transport = client.transport
        flow.issue = None
        row = f.case.ws.snapshot()["recoveries"][0]
        self.assertEqual(row["stage"], "Employee contribution")
        prompts = []
        reply = f.case.ws.handle(resume_request(row),prompt=lambda item: prompts.append(item) or True)
        self.assertEqual(reply["state"]["phase"],"done",reply.get("error"))
        self.assertEqual(prompts[0]["completed"],1)
        self.assertEqual([r["billing_period"] for r in flow.updates],[1,9,113])
        self.assertEqual(len(f.posted()),1)
        f.case.new_session()
        payroll = f.case.ws.snapshot()["recoveries"][0]
        self.assertEqual(f.case.ws.handle(resume_request(payroll))["state"]["ecm"],reply["state"]["ecm"])
