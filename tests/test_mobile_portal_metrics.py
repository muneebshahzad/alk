import ast
from pathlib import Path
import re
import unittest

from settlement_allocation import cents


tree = ast.parse((Path(__file__).resolve().parents[1] / "main.py").read_text())
wanted = {
    "normalize_scan_term", "scan_term_candidates", "build_payment_operational_metrics",
    "_digidokaan_rows", "_payment_identifier", "build_digidokaan_payment_dashboard",
    "normalize_status_bucket", "is_delivered_status",
}
functions = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in wanted]


def parse_money(value, default=0.0):
    try:
        return round(float(value or default), 2)
    except (TypeError, ValueError):
        return round(float(default), 2)


def parse_int(value, default=0):
    try:
        return int(float(value or default))
    except (TypeError, ValueError):
        return int(default)


namespace = {
    "re": re,
    "parse_money": parse_money,
    "cents": cents,
    "parse_int": parse_int,
    "PAID_FINANCIAL_STATUSES": {"paid", "partially_paid"},
    "is_digidokaan_tracking_number": lambda value: str(value or "").startswith("223"),
    "is_tcs_tracking_number": lambda value: str(value or "").startswith("173"),
    "order_details": [],
}
exec(compile(ast.Module(body=functions, type_ignores=[]), "main.py", "exec"), namespace)


class MobilePortalMetricsTests(unittest.TestCase):
    def test_scan_candidates_extract_order_number_from_barcode_url(self):
        candidates = namespace["scan_term_candidates"]("https://shop.test/orders/#981587900?label=abc")
        self.assertIn("981587900", candidates)

    def test_dispatched_cod_uses_shopify_order_value(self):
        namespace["order_details"] = [
            {"total_price": "7900", "financial_status": "pending", "line_items": [{"status": "Delivery In Transit"}]},
            {"total_price": "2500", "financial_status": "paid", "line_items": [{"status": "Delivered"}]},
            {"total_price": "1200", "financial_status": "pending", "line_items": [{"status": "Un-Booked"}]},
        ]
        metrics = {item["key"]: item for item in namespace["build_payment_operational_metrics"]()}
        self.assertEqual(metrics["dispatched"]["count"], 2)
        self.assertEqual(metrics["dispatched"]["value"], 10400)
        self.assertEqual(metrics["dispatched_cod"]["count"], 1)
        self.assertEqual(metrics["dispatched_cod"]["value"], 7900)

    def test_payment_ledger_merges_entries_and_only_marks_explicit_paid_cheque(self):
        payments = {
            "balance": {"deliver_orders_payments": 1200},
            "ledger": {
                "total_cod": 5000, "total_balance": 4600,
                "total_delivery_charges": 300, "total_sales_tax": 50, "total_income_tax": 50,
                "data": [
                    {"tracking_no": "T1", "order_no": "O1", "payment_type": "COD", "amount": 3000, "sub_amount": 0, "cheque_no": "C1"},
                    {"tracking_no": "T1", "order_no": "O1", "payment_type": "DC", "amount": 0, "sub_amount": 200, "cheque_no": "C1"},
                    {"tracking_no": "T2", "order_no": "O2", "payment_type": "COD", "amount": 2000, "sub_amount": 0},
                    {"tracking_no": "T2", "order_no": "O2", "payment_type": "DC", "amount": 0, "sub_amount": 200},
                ],
            },
            "cheques": [{"cheque_no": "C1", "status": "Paid", "amount": 2800, "shipments": {"data": []}}],
        }
        dashboard = namespace["build_digidokaan_payment_dashboard"](payments)
        shipments = {row["tracking_no"]: row for row in dashboard["shipments"]}
        self.assertEqual(len(shipments), 2)
        self.assertEqual(shipments["T1"]["net"], 2800)
        self.assertEqual(shipments["T1"]["payment_status"], "Paid")
        self.assertEqual(shipments["T2"]["net"], 1800)
        self.assertEqual(shipments["T2"]["payment_status"], "No confirmed cheque match")

    def test_unpaid_cheque_status_is_never_classified_as_paid(self):
        payments = {
            "balance": {},
            "ledger": {"data": [{"tracking_no": "T1", "payment_type": "COD", "amount": 1000, "cheque_no": "C1"}]},
            "cheques": [{"cheque_no": "C1", "status": "Unpaid", "shipments": {"data": []}}],
        }
        shipment = namespace["build_digidokaan_payment_dashboard"](payments)["shipments"][0]
        self.assertNotEqual(shipment["payment_status"], "Paid")

    def test_deduction_cheque_does_not_mark_customer_cod_paid(self):
        payments = {
            "balance": {},
            "ledger": {"data": [
                {"tracking_no": "173020134578", "order_status": "Delivered", "price": 4950, "payment_type": "COD", "amount": 4950},
                {"tracking_no": "173020134578", "order_status": "Delivered", "payment_type": "DC", "sub_amount": 198, "cheque_no": "DC-CHEQUE"},
                {"tracking_no": "173020134578", "payment_type": "COD SERVICE FEE", "amount": 50, "cheque_no": "DC-CHEQUE"},
                {"tracking_no": "173020134578", "payment_type": "COD SALES TAX", "amount": 30, "cheque_no": "DC-CHEQUE"},
                {"tracking_no": "173020134578", "payment_type": "COD", "amount": 0, "cheque_no": "DC-CHEQUE"},
            ]},
            "cheques": [{"cheque_no": "DC-CHEQUE", "status": "Paid", "shipments": {"data": []}}],
        }

        shipment = namespace["build_digidokaan_payment_dashboard"](payments)["shipments"][0]

        self.assertEqual(shipment["payment_status"], "No confirmed cheque match")
        self.assertEqual(shipment["payment_entry_type"], "")
        self.assertEqual(shipment["cheque_no"], "")

    def test_only_cod_payment_cheque_marks_shipment_paid(self):
        payments = {
            "balance": {},
            "ledger": {"data": [
                {"tracking_no": "22322370234394", "order_status": "Delivered", "price": 4648, "payment_type": "COD", "amount": 4648, "cheque_no": "PAYMENT-CHEQUE"},
                {"tracking_no": "22322370234394", "order_status": "Delivered", "payment_type": "DC", "sub_amount": 152, "cheque_no": "DC-CHEQUE"},
                {"tracking_no": "22322370234394", "order_status": "Delivered", "payment_type": "WHT SALES TAX", "sub_amount": 92.96, "cheque_no": "TAX-CHEQUE"},
            ]},
            "cheques": [
                {"cheque_no": "PAYMENT-CHEQUE", "status": "Paid", "shipments": {"data": []}},
                {"cheque_no": "DC-CHEQUE", "status": "Paid", "shipments": {"data": []}},
                {"cheque_no": "TAX-CHEQUE", "status": "Paid", "shipments": {"data": []}},
            ],
        }

        dashboard = namespace["build_digidokaan_payment_dashboard"](payments)
        shipment = dashboard["shipments"][0]
        cards = {card["label"]: card for card in dashboard["cards"]}

        self.assertEqual(shipment["payment_status"], "Paid")
        self.assertEqual(shipment["cheque_no"], "PAYMENT-CHEQUE")
        self.assertEqual(shipment["courier_deductions"], 152)
        self.assertEqual(shipment["withholding_tax"], 92.96)
        self.assertEqual(cards["Courier deductions"]["value"], 152)
        self.assertEqual(cards["Withholding tax"]["value"], 92.96)
        self.assertEqual(cards["Total deductions"]["value"], 244.96)

    def test_direct_delivery_exposes_stale_digidokaan_status(self):
        payments = {
            "balance": {},
            "ledger": {"data": [{
                "tracking_no": "22331570686328", "order_status": "Delivery In Transit",
                "price": 7499, "payment_type": "COD", "amount": 7499,
            }]},
            "cheques": [],
        }

        dashboard = namespace["build_digidokaan_payment_dashboard"](
            payments,
            live_tracking_statuses={"22331570686328": "Delivered"},
        )
        card = next(card for card in dashboard["cards"] if card["label"] == "Unsettled delivered · DigiDokaan stale")

        self.assertEqual(card["count"], 1)
        self.assertEqual(card["value"], 7499)
        cards = {item["label"]: item for item in dashboard["cards"]}
        self.assertEqual(cards["Outstanding payment"]["value"], 7499)
        self.assertEqual(cards["Outstanding payment"]["count"], 1)
        self.assertEqual(cards["Delivered COD"]["value"], 7499)
        self.assertEqual(cards["Undelivered value"]["value"], 0)

    def test_stale_delivery_breakdown_only_adds_unmatched_cod_to_outstanding(self):
        payments = {"ledger": {"data": [
            {"tracking_no": "T1", "order_status": "Delivery In Transit", "price": 5000,
             "payment_type": "COD", "amount": 4900, "cheque_no": "C1"},
            {"tracking_no": "T2", "order_status": "Delivery In Transit", "price": 2000,
             "payment_type": "COD", "amount": 2000},
            {"tracking_no": "T3", "order_status": "Delivered", "price": 1000,
             "payment_type": "COD", "amount": 1000},
        ]}, "cheques": [{"cheque_no": "C1", "status": "Paid"}]}
        dashboard = namespace["build_digidokaan_payment_dashboard"](
            payments, live_tracking_statuses={"T1": "Delivered", "T2": "Delivered"}
        )
        cards = {card["label"]: card for card in dashboard["cards"]}
        stale = cards["Unsettled delivered · DigiDokaan stale"]
        outstanding = cards["Outstanding payment"]
        self.assertEqual(stale["value"], 2000)
        self.assertEqual([amount for _, amount in stale["breakdown"]], [7000, 5000])
        self.assertEqual(outstanding["value"], 3000)
        self.assertEqual([amount for _, amount in outstanding["breakdown"]], [2000, 1000])

    def test_returned_and_undelivered_values_reconcile_to_gross_cod(self):
        payments = {
            "balance": {},
            "ledger": {"data": [
                {"tracking_no": "D1", "order_status": "Delivered", "price": 5000, "payment_type": "COD", "amount": 5000},
                {"tracking_no": "R1", "order_status": "Returned", "price": 3000, "payment_type": "COD", "amount": 3000},
                {"tracking_no": "R2", "order_status": "Delivery In Transit", "price": 1000, "payment_type": "COD", "amount": 1000},
                {"tracking_no": "T1", "order_status": "Delivery In Transit", "price": 2000, "payment_type": "COD", "amount": 2000},
                {"tracking_no": "D0", "order_status": "Delivered", "payment_type": "COD", "amount": 0},
                {"tracking_no": "R0", "order_status": "RETURNED TO SHIPPER", "payment_type": "COD", "amount": 0},
            ]},
            "cheques": [],
        }

        dashboard = namespace["build_digidokaan_payment_dashboard"](
            payments, live_tracking_statuses={"R1": "Delivered", "R2": "Returned to Shipper"}
        )
        cards = {card["label"]: card for card in dashboard["cards"]}

        self.assertEqual(cards["Gross COD"]["value"], 11000)
        self.assertEqual(cards["Delivered COD"]["value"], 5000)
        self.assertEqual(cards["Returned value"]["value"], 4000)
        self.assertEqual(cards["Outstanding payment"]["value"], 5000)
        self.assertEqual(cards["Undelivered value"]["value"], 2000)
        self.assertEqual(cards["Undelivered value"]["count"], 1)
        self.assertIsNone(cards["Ready for payout"]["value"])
        self.assertIsNone(cards["Settlement API balance"]["value"])

    def test_cheque_details_add_paid_shipments_and_gross_cod_uses_dispatched_metric(self):
        payments = {
            "balance": {},
            "ledger": {"total_order_price": 1000, "data": []},
            "cheques": [{
                "cheque_no": "C1", "status": "Paid", "amount": 800,
                "shipments": {"data": [
                    {"tracking_no": "T1", "order_no": "O1", "payment_type": "COD", "price": 9000, "amount": 1000, "sub_amount": 0},
                    {"tracking_no": "T1", "order_no": "O1", "payment_type": "DC", "amount": 0, "sub_amount": 200},
                ]},
            }],
        }
        dashboard = namespace["build_digidokaan_payment_dashboard"](payments)
        self.assertEqual(dashboard["cards"][0]["label"], "Gross COD")
        self.assertEqual(dashboard["cards"][0]["value"], 9000)
        self.assertEqual(dashboard["cards"][0]["count"], 1)
        self.assertEqual(dashboard["shipments"][0]["payment_status"], "Paid")
        self.assertEqual(dashboard["shipments"][0]["net"], 800)
        self.assertEqual(dashboard["cheques"][0]["amount"], 800)

    def test_outstanding_reconciles_live_deliveries_against_paid_tracking(self):
        payments = {
            "balance": {"deliver_orders_payments": 3000},
            "ready": {"data": [{"tracking_no": "2232"}]},
            "ledger": {"total_balance": 90335, "data": [
                {"tracking_no": "223PAID0000001", "order_no": "O1", "external_reference_no": "O1", "order_status": "Delivered", "payment_type": "COD", "amount": 5000, "cheque_no": "C1"},
                {"tracking_no": "223OPEN0000002", "order_no": "O2", "external_reference_no": "O2", "order_status": "Delivered", "payment_type": "COD", "amount": 8000},
                {"tracking_no": "223MOVE0000003", "order_no": "O4", "external_reference_no": "O4", "order_status": "Delivery In Transit", "payment_type": "Courier charges", "sub_amount": 200},
            ]},
            "cheques": [{"cheque_no": "C1", "status": "Paid", "amount": 5000, "shipments": {"data": []}}],
        }
        shopify_orders = [
            {"order_num": "O1", "status": "Delivered", "financial_status": "Pending", "total_price": 5000, "line_items": [{"tracking_number": "223PAID0000001"}]},
            {"order_num": "O2", "status": "Delivered", "financial_status": "Pending", "total_price": 8000, "line_items": [{"tracking_number": "223OPEN0000002"}]},
            {"order_num": "O3", "status": "Delivered", "financial_status": "Pending", "total_price": 7000, "line_items": [{"tracking_number": "173000000003"}]},
            {"order_num": "O4", "status": "Delivery In Transit", "financial_status": "Pending", "total_price": 9000, "line_items": [{"tracking_number": "223MOVE0000003"}]},
        ]

        dashboard = namespace["build_digidokaan_payment_dashboard"](payments, shopify_orders=shopify_orders)
        cards = {card["label"]: card for card in dashboard["cards"]}

        self.assertEqual(cards["Outstanding payment"]["value"], 15000)
        self.assertEqual(cards["Outstanding payment"]["count"], 2)
        self.assertEqual(cards["Unsettled delivered · DigiDokaan stale"]["value"], 0)
        self.assertEqual(cards["Settlement API balance"]["value"], 90335)
        self.assertIsNone(cards["Ready for payout"]["count"])
        self.assertEqual(len([row for row in dashboard["shipments"] if namespace["normalize_status_bucket"](row["order_status"]) == "Delivered"]), 2)

    def test_shopify_snapshot_never_erases_unpaid_delivered_ledger_rows(self):
        payments = {
            "balance": {},
            "ledger": {"data": [
                {
                    "tracking_no": "223OPEN0000002", "order_no": "O2",
                    "order_status": "Delivered", "price": 8000,
                    "payment_type": "Courier charges", "sub_amount": 200,
                },
            ]},
            "cheques": [],
        }

        dashboard = namespace["build_digidokaan_payment_dashboard"](payments, shopify_orders=[])
        cards = {card["label"]: card for card in dashboard["cards"]}

        self.assertEqual(cards["Outstanding payment"]["value"], 8000)
        self.assertEqual(cards["Outstanding payment"]["count"], 1)
        self.assertEqual(cards["Delivered COD"]["value"], 8000)

    def test_shopify_total_reconciles_matching_unpaid_ledger_cod(self):
        payments = {
            "balance": {},
            "ledger": {"data": [{
                "tracking_no": "223OPEN0000002", "order_no": "O2",
                "order_status": "Delivered", "price": 8000,
                "payment_type": "COD", "amount": 7800,
            }]},
            "cheques": [],
        }
        shopify_orders = [{
            "order_num": "O2", "status": "Delivered", "financial_status": "Pending",
            "total_price": 9000, "line_items": [{"tracking_number": "223OPEN0000002"}],
        }]

        dashboard = namespace["build_digidokaan_payment_dashboard"](payments, shopify_orders=shopify_orders)
        cards = {card["label"]: card for card in dashboard["cards"]}

        self.assertEqual(cards["Outstanding payment"]["value"], 9000)
        self.assertEqual(cards["Outstanding payment"]["count"], 1)



if __name__ == "__main__":
    unittest.main()
