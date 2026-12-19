import json
import os
import unittest
from unittest.mock import patch

from werkzeug.security import generate_password_hash

import main


class PortalAccessTests(unittest.TestCase):
    def client_for(self, role=None):
        client = main.app.test_client()
        if role:
            with client.session_transaction() as browser:
                browser[role] = True
        return client

    def test_employee_cannot_read_or_change_owner_data(self):
        employee = self.client_for(main.EMPLOYEE_PORTAL_SESSION_KEY)
        owner_routes = ["/", "/payments?view=costs", "/payments/cheques.csv", "/pending",
                        "/finance", "/aabroo-orders", "/product-costs", "/abandoned"]
        for url in owner_routes:
            with self.subTest(url=url):
                self.assertEqual(employee.get(url).status_code, 403)
        for url in ("/employee_status/approve", "/product-costs/update", "/apply_tag", "/api/bookings/trax"):
            with self.subTest(url=url):
                self.assertEqual(employee.post(url, json={}).status_code, 403)
        self.assertEqual(self.client_for().get("/payments/cheques.csv").status_code, 401)
        self.assertEqual(self.client_for().post("/api/scan/load-sheet", json={}).status_code, 401)

    def test_owner_routes_require_login_including_embedded_mode(self):
        guest = self.client_for()
        response = guest.get("/payments?embedded=1")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/admin_portal?", response.location)
        self.assertIn("no-store", response.headers["Cache-Control"])
        with patch.object(main, "ADMIN_PORTAL_PASSWORD", "test-admin-password"):
            response = guest.post("/admin_portal", data={"password": "test-admin-password", "next": "/payments?view=costs"})
        self.assertEqual(response.location, "/payments?view=costs")

    def test_named_employee_revocation_invalidates_existing_session(self):
        account = {"picker": generate_password_hash("test-picker-password", method="pbkdf2:sha256:1000")}
        browser = self.client_for()
        with patch.dict(os.environ, {"EMPLOYEE_PORTAL_ACCOUNTS": json.dumps(account)}):
            self.assertEqual(browser.post("/employee_portal", data={"username": "picker", "password": "test-picker-password"}).status_code, 302)
            with patch.object(main, "get_active_shopify_products", return_value=[{"title": "Shawl"}]) as catalog:
                self.assertEqual(browser.get("/employee_portal/products").json["products"], [{"title": "Shawl"}])
                catalog.assert_called_once_with(include_costs=False)
        with patch.dict(os.environ, {"EMPLOYEE_PORTAL_ACCOUNTS": "{}"}):
            self.assertEqual(browser.get("/employee_portal/products").status_code, 401)

    def test_employee_order_uses_catalog_price_and_cannot_be_marked_paid(self):
        employee = self.client_for(main.EMPLOYEE_PORTAL_SESSION_KEY)
        item = {"variant_id": 1, "quantity": 2, "price": 1}
        with patch.object(main, "create_shopify_employee_order", side_effect=ValueError("Captured")) as create, patch.object(
            main, "get_active_shopify_products", return_value=[{"variant_id": 1, "title": "Shawl", "image": "", "price": 4950}]
        ):
            self.assertEqual(employee.post("/employee_portal/create-order", json={"payment_status": "Paid", "catalog_items": [item]}).status_code, 400)
            create.assert_not_called()
            employee.post("/employee_portal/create-order", json={"payment_status": "Unpaid", "catalog_items": [item]})
        payload = create.call_args.args[0]
        self.assertEqual(payload["catalog_items"][0]["price"], 4950)
        self.assertEqual(payload["payment_status"], "Unpaid")

    def test_picking_groups_quantities_and_excludes_packed_items(self):
        employee = self.client_for(main.EMPLOYEE_PORTAL_SESSION_KEY)
        item = {"item_title": "Shawl", "variant_id": 10, "quantity": 2, "unit_cost": 789}
        orders = [
            {"order_id": "1", "items_list": [item, {**item, "quantity": 9, "applied_status": "Packed"}]},
            {"order_id": "2", "items_list": [{**item, "quantity": 3}]},
        ]
        with patch.object(main, "build_pending_orders_mobile_data", return_value=orders) as pending:
            response = employee.get("/employee_portal/work?view=picking")
        pending.assert_called_once_with(include_costs=False)
        self.assertEqual(response.status_code, 200)
        self.assertIn("×5", response.text)
        self.assertNotIn("789", response.text)
        self.assertIn("no-store", response.headers["Cache-Control"])

    def test_employee_booking_uses_order_cod_and_rejects_already_booked_lines(self):
        line = {"line_item_id": 1, "quantity": 3, "fulfillable_quantity": 2, "tracking_number": "N/A"}
        order = {"id": 1, "financial_status": "pending", "current_total_price": 4950, "line_items": [line]}
        with patch.object(main, "find_cached_order", return_value=order), patch.object(main, "match_trax_city", return_value={"id": 5}):
            result = main.employee_trax_booking_payload({"order_id": "1", "cod_amount": 1, "weight": 0.5}, [])
            self.assertEqual(result["cod_amount"], 4950)
            self.assertEqual(result["items"], [{"line_item_id": 1, "quantity": 2}])
            order["line_items"].append({**line, "tracking_number": "TRAX1"})
            with self.assertRaises(ValueError):
                main.employee_trax_booking_payload({"order_id": "1"}, [])

    def test_cross_site_updates_are_rejected(self):
        employee = self.client_for(main.EMPLOYEE_PORTAL_SESSION_KEY)
        response = employee.post("/update_status", json={}, headers={"Origin": "https://other.example"})
        self.assertEqual(response.status_code, 403)
