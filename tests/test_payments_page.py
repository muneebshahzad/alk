import unittest
import json
from datetime import date
from unittest.mock import AsyncMock, patch

import main


def admin_client():
    client = main.app.test_client()
    with client.session_transaction() as browser:
        browser[main.ADMIN_PORTAL_SESSION_KEY] = True
    return client


class PaymentsPageTests(unittest.TestCase):
    def test_cheque_allocation_columns_and_csv_use_same_snapshot(self):
        paid = {"muneeb": 4000, "split": 2000, "unmatched": 100, "total": 6100,
                "difference": 0, "cheques": 1, "review_rows": 1}
        cheque = {"cheque_no": "C1", "amount": 61, "status": "Paid", "allocation": {
            **paid, "period": "paid", "review": [{"tracking": "173000000000", "reference": "",
                                                 "amount": 100, "reason": "Unknown order"}],
        }}
        dashboard = {"cards": [], "shipments": [], "cheques": [cheque],
                     "allocation_totals": {"paid": paid, "expected": dict.fromkeys(paid, 0)},
                     "partnership": {"start": "2026-12-16", "muneeb_percent": "50"}}
        state = {"dashboard": dashboard, "running": False, "error": "", "retry_at": float("inf")}
        with patch.object(main, "payment_refresh_state", state):
            client = admin_client()
            html = client.get("/payments?view=cheques").get_data(as_text=True)
            review_html = client.get("/payments?view=review").get_data(as_text=True)
            exported = client.get("/payments/cheques.csv")
        self.assertIn("Muneeb’s Share", html)
        self.assertIn("Unknown order", review_html)
        self.assertIn("data-sort-share=\"split\"", html)
        self.assertEqual(exported.status_code, 200)
        self.assertIn(b"C1,,61.00,40.00,20.00,1.00,0.00,Paid,Received", exported.data)

    def test_shipment_ledger_paginates_and_searches_full_cheque_ids(self):
        rows = [{"tracking_no": str(10000 + i), "order_no": str(i), "order_status": "Delivered",
                 "payment_status": "Paid", "cod": 500, "deductions": 50, "cheque_no": f"long-cheque-id-{i:08}"}
                for i in range(58)]
        state = {"dashboard": {"cards": [], "shipments": rows, "cheques": []},
                 "running": False, "error": "", "retry_at": float("inf")}
        with patch.object(main, "payment_refresh_state", state):
            client = admin_client()
            first = client.get("/payments?view=shipments").get_data(as_text=True)
            second = client.get("/payments?page=2").get_data(as_text=True)
            search = client.get("/payments?q=long-cheque-id-00000057&courier=Delivered&payment=paid").get_data(as_text=True)
        self.assertIn(">10000</td>", first)
        self.assertNotIn(">10057</td>", first)
        self.assertIn(">10057</td>", second)
        self.assertIn("1 matching shipments", search)

    def test_cost_breakdown_uses_the_same_deductions_as_the_ledger(self):
        ledger = [
            {"tracking_no": "10001", "order_status": "Delivered", "price": 1000,
             "payment_type": "COD", "amount": 1000},
            {"tracking_no": "10001", "payment_type": "DC", "sub_amount": -120},
            {"tracking_no": "10001", "payment_type": "SALES TAX", "sub_amount": -20},
            {"tracking_no": "10002", "order_status": "Returned", "price": 500,
             "payment_type": "DC", "sub_amount": -40},
            {"tracking_no": "10002", "payment_type": "OC", "amount": -12},
        ]
        dashboard = main.build_digidokaan_payment_dashboard({"ledger": {"data": ledger}})
        state = {"dashboard": dashboard, "running": False, "error": "", "retry_at": float("inf")}
        with patch.object(main, "payment_refresh_state", state):
            client = admin_client()
            costs = client.get("/payments?view=costs").get_data(as_text=True)
            returned = client.get("/payments?view=costs&courier=Returned").get_data(as_text=True)
            linked = client.get("/payments?view=shipments&charge=OC&courier=Returned").get_data(as_text=True)
        self.assertIn("PKR 192.00", costs)
        self.assertIn("19.20%", costs)
        self.assertIn("14.00%", costs)
        self.assertIn("Sales tax withheld", costs)
        self.assertNotIn("Sales tax withheld", returned)
        self.assertIn("Other charges", returned)
        self.assertIn("10002</td>", linked)
        self.assertNotIn("10001</td>", linked)
        self.assertIn("PKR 12.00", linked)

    def test_saved_verified_snapshot_survives_restart_and_failed_refresh(self):
        state = {"dashboard": None, "running": True, "error": "", "retry_at": 0.0}
        cached = {
            "refreshed_at": "08 Dec 2026, 12:00 PKT", "cards": [], "cheques": [],
            "shipments": [{"tracking_no": "1", "cod": 1000, "payment_status": "Paid"}],
        }
        with patch.object(main, "payment_refresh_state", state), patch.object(
            main, "get_app_setting", return_value=json.dumps(cached)
        ), patch.object(main, "load_payment_dashboard", AsyncMock(side_effect=TimeoutError)), self.assertLogs(
            main.app.logger, level="ERROR"
        ):
            main.refresh_payment_dashboard()
            html = admin_client().get("/payments").data
        self.assertIn(b"08 Dec 2026, 12:00 PKT", html)
        self.assertIn(b"Showing the last successful refresh", html)

    def test_claim_review_uses_dispatch_date_and_excludes_paid_booked_and_returned(self):
        sample = {"cod": 5000, "order_date": "01-11-2026 01:53 PM", "payment_status": "No confirmed cheque match"}
        rows = [
            {**sample, "tracking_no": "1", "order_status": "Delivered", "dispatch_date": "2026-11-09"},
            {**sample, "tracking_no": "2", "order_status": "Delivery In Transit"},
            {**sample, "tracking_no": "3", "order_status": "Booked"},
            {**sample, "tracking_no": "4", "order_status": "Delivered", "payment_status": "Paid"},
            {**sample, "tracking_no": "5", "order_status": "Delivered", "live_courier_status": "Returned to Shipper"},
            {**sample, "tracking_no": "6", "order_status": "Return - Dispatched"},
            {**sample, "tracking_no": "7", "order_status": "Dispatched", "dispatch_date": "2026-11-10"},
        ]
        review = main.build_unsettled_shipment_review(rows, today=date(2026, 12, 9))
        self.assertEqual(review["oldest"]["date_source"], "Order date")
        self.assertEqual(review["latest"]["tracking_no"], "7")
        self.assertEqual([(row["tracking_no"], row["age"]) for row in review["overdue"]], [("2", 38), ("1", 30)])

    def test_empty_settlement_response_does_not_publish_zero_totals(self):
        state = {"dashboard": None, "running": True, "error": "", "retry_at": 0.0}
        with patch.object(main, "payment_refresh_state", state), patch.object(
            main, "fetch_digidokaan_payments", AsyncMock(return_value={"ledger": {"data": []}, "cheques": []})
        ), self.assertLogs(main.app.logger, level="ERROR"):
            main.refresh_payment_dashboard()
        self.assertIsNone(state["dashboard"])
        self.assertIn("Settlement data is incomplete or unavailable", state["error"])

    def test_settlement_failure_cannot_publish_shipment_only_totals(self):
        state = {"dashboard": None, "running": True, "error": "", "retry_at": 0.0}
        with patch.object(main, "payment_refresh_state", state), patch.object(
            main, "fetch_digidokaan_payments", AsyncMock(side_effect=TimeoutError)
        ), self.assertLogs(main.app.logger, level="ERROR"):
            main.refresh_payment_dashboard()
        response = admin_client()
        with patch.object(main, "payment_refresh_state", state):
            html = response.get("/payments").data
        self.assertIn(b"Settlement data is incomplete or unavailable", html)
        self.assertNotIn(b"Gross COD", html)

    def test_slow_refresh_starts_once_and_serves_last_success_on_failure(self):
        state = {"dashboard": None, "running": False, "error": "", "retry_at": 0.0}
        dashboard = {"cards": [], "cheques": [], "shipments": []}
        client = admin_client()
        with patch.object(main, "payment_refresh_state", state):
            with patch.object(main.threading, "Thread") as worker:
                response = client.get("/payments")
                self.assertEqual(response.status_code, 200)
                self.assertIn("Refreshing DigiDokaan payments".encode(), response.data)
                self.assertEqual(client.get("/payments").status_code, 200)
                worker.assert_called_once_with(target=main.refresh_payment_dashboard, daemon=True)

            with patch.object(main, "load_payment_dashboard", AsyncMock(return_value=dashboard)):
                main.refresh_payment_dashboard()
            self.assertIn(b"Shipment payment ledger", client.get("/payments?view=shipments").data)

            with patch.object(main, "load_payment_dashboard", AsyncMock(side_effect=TimeoutError)):
                with self.assertLogs(main.app.logger, level="ERROR"):
                    main.refresh_payment_dashboard()
            response = client.get("/payments?view=shipments")
            self.assertEqual(response.status_code, 200)
            self.assertIn(b"Showing the last successful refresh", response.data)
            self.assertIn(b"Shipment payment ledger", response.data)
