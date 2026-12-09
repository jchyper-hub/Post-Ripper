"""Read-only variance review with a complete and an ambiguous schedule."""

import json
from types import SimpleNamespace
import unittest

from app import APP_PAGE, DesktopBridge
from payment_variance_review import review_variances


class SampleReader:
    def billing(self, target):
        return {"billing_started_flag": "no", "previous_period": 0,
                "billing_structure": {"periodic_billings": 2, "initial_billings": 0}}

    def all_budgets(self, target):
        return [{"posting_class_code": code, "posting_class_id": class_id, "billing_period": period,
                 "billing_date": day, "billing_type_flag": "periodic", "status_flag": "pending", "amount_net": amount}
                for code, class_id, amount in (("FIN", "101", "6"), ("MFEE", "102", "2"), ("INS", "103", "5"))
                for period, day in ((1, "2027-01-01"), (2, "2027-01-15"))]

    def arrangements(self, target):
        return [{"payment_type": kind, "status_flag": "active", "contract_payment_structure_id": class_id,
                 "total_payments": 2, "periods_deferred": 0}
                for kind, class_id in (("finance", "101"), ("management-fee", "102"), ("comprehensive-insurance", "103"))]

    def schedule(self, structure, *, page_size):
        assert page_size == 250
        classes = { "101": [("101", "4.49")], "102": [("102", "2")], "103": [("103", "4"), ("104", "1")] }
        return [{"posting_class_id": code, "amount_net": net, "payment_period_no": period,
                 "payment_period_item_no": 1, "status_flag": "pending"}
                for period in (1, 2) for code, net in classes[structure]]


class VarianceTests(unittest.TestCase):
    def test_full_saved_totals_and_cent_rounding_preview(self):
        quote = {"budgets": {code: {"posting_class_id": class_id} for code, class_id in
                            (("FIN", "101"), ("MFEE", "102"), ("INS", "103"))}}
        finance, fee, insurance = review_variances(SampleReader(), "123", quote)
        self.assertEqual(finance["variance"]["difference"], "+3.02")
        self.assertEqual(finance["adjustments"], [{"from": "2027-01-01", "through": "2027-01-15", "count": 2, "netChange": "-1.51"}])
        self.assertTrue(fee["variance"]["preferred"])
        self.assertTrue(insurance["variance"]["preferred"])

    def test_read_only_bridge_rejects_write_operations_and_extra_fields(self):
        bridge = DesktopBridge(SimpleNamespace(core_enabled=False, payments_enabled=False))
        request = {"id": 1, "op": "review_payment_variances", "contractId": "123", "sourceVersion": 1}
        self.assertEqual(bridge.decode(APP_PAGE, json.dumps(request)), request)
        self.assertIsNone(bridge.decode(APP_PAGE, json.dumps({**request, "body": {}})))
        self.assertIsNone(bridge.decode(APP_PAGE, json.dumps({"id": 2, "op": "apply_setup", "reviewId": "0" * 32})))
