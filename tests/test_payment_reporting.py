import unittest
from datetime import date

from payment_reporting import reporting_metrics, shipment_day


class PaymentReportingTests(unittest.TestCase):
    def test_cheque_cash_return_net_and_positive_cod_receivables(self):
        rows = [
            {"order_status": "Delivery In Transit - Returned To Sender", "cod": 5000, "deductions": 250},
            {"order_status": "Delivered", "cod": 1000, "deductions": 100, "delivery_date": "16-11-2026 07:30 PM"},
            {"order_status": "Delivered", "cod": 0, "price": 0, "deductions": 20},
            {"order_status": "Delivered", "cod": 900, "deductions": 50, "payment_status": "Paid"},
            {"order_status": "Delivery In Transit", "cod": 100, "deductions": 30, "live_courier_status": "Delivered"},
        ]
        cheques = [
            {"cheque_no": "confirmed", "status": "Paid", "reported_amount": 825},
            {"cheque_no": "confirmed", "status": "Paid", "reported_amount": 825},
            {"cheque_no": "calculated", "status": "Paid", "amount": 50},
            {"cheque_no": "unpaid", "status": "Pending", "reported_amount": 100},
        ]
        metrics = reporting_metrics(rows, cheques, 850, date(2026, 12, 16))
        self.assertEqual(rows[0]["display_status"], "Returned")
        self.assertEqual(rows[0]["display_net_cents"], -25000)
        self.assertEqual(metrics["return_rate"], 25)
        self.assertEqual(metrics["received"], 82500)
        self.assertEqual(metrics["receipt_gap"], 2500)
        self.assertEqual(metrics["owed_count"], 2)
        self.assertEqual(metrics["owed_net"], 97000)
        self.assertEqual(metrics["ages"]["30+ days"]["count"], 1)
        self.assertEqual(metrics["ages"]["Date unknown"]["count"], 1)
        self.assertEqual(metrics["gross_cod"], metrics["delivered_cod"] + metrics["returned_cod"] + metrics["other_cod"])

    def test_provider_dates_and_karachi_day_boundary(self):
        self.assertEqual(shipment_day("Tuesday Dec 8, 2026 19:26"), date(2026, 12, 8))
        self.assertEqual(shipment_day("2026-12-07T20:00:00Z"), date(2026, 12, 8))
        self.assertEqual(shipment_day("08/12/2026 19:26"), date(2026, 12, 8))
