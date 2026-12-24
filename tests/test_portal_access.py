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
        owner_routes = ["/payments?view=costs", "/payments/cheques.csv", "/finance", "/aabroo-orders", "/product-costs"]
        for url in owner_routes:
            with self.subTest(url=url):
                self.assertEqual(employee.get(url).status_code, 403)
        for url in ("/employee_status/approve", "/product-costs/update", "/finance/transactions"):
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

    def test_admin_login_offers_password_even_with_a_registered_passkey(self):
        client = self.client_for()
        with patch.object(main, "load_admin_passkeys", return_value=[{}]), patch.object(
            main, "ADMIN_PORTAL_PASSWORD", "test-admin-password",
        ):
            page = client.get("/admin_portal")
            self.assertEqual(page.status_code, 200)
            self.assertNotIn('<body class="auto-passkey', page.text)
            self.assertIn('type="password" name="password"', page.text)
            self.assertIn('id="passkeyLoginBtn"', page.text)
            response = client.post("/admin_portal", data={"password": "test-admin-password"})

        self.assertEqual(response.status_code, 302)
        with client.session_transaction() as session:
            self.assertTrue(session[main.ADMIN_PORTAL_SESSION_KEY])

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

    def test_order_editor_does_not_load_pending_orders(self):
        employee = self.client_for(main.EMPLOYEE_PORTAL_SESSION_KEY)
        with patch.object(main, "build_pending_orders_mobile_data") as load_orders:
            response = employee.get("/employee_portal/order-editor?popup=1")
        self.assertEqual(response.status_code, 200)
        self.assertIn('id="draftDeliveryCharges"', response.text)
        self.assertNotIn('id="sortSelect"', response.text)
        load_orders.assert_not_called()

    def test_employee_cannot_submit_negative_delivery_charges(self):
        employee = self.client_for(main.EMPLOYEE_PORTAL_SESSION_KEY)
        with patch.object(main, "create_portal_order_once") as create:
            response = employee.post("/employee_portal/create-order", json={
                "payment_status": "Unpaid", "delivery_charges": "-0.01", "catalog_items": [{"variant_id": 1}],
            })
        self.assertEqual(response.status_code, 400)
        self.assertIn("non-negative", response.json["error"])
        create.assert_not_called()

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
            self.assertEqual([(str(row["line_item_id"]), row["quantity"]) for row in result["items"]], [("1", 2)])
            order["line_items"].append({**line, "tracking_number": "TRAX1"})
            with self.assertRaises(ValueError):
                main.employee_trax_booking_payload({"order_id": "1"}, [])

    def test_cross_site_updates_are_rejected(self):
        employee = self.client_for(main.EMPLOYEE_PORTAL_SESSION_KEY)
        response = employee.post("/update_status", json={}, headers={"Origin": "https://other.example"})
        self.assertEqual(response.status_code, 403)

    def test_staff_shell_has_same_operational_sections_without_financial_tools(self):
        staff = self.client_for(main.EMPLOYEE_PORTAL_SESSION_KEY)
        page = staff.get("/employee_portal").text
        for section in ("dashboard", "scanner", "load-sheets", "employee-orders", "pending", "abandoned", "bookings", "followup"):
            self.assertIn(f'data-section="{section}"', page)
        for section in ("payments", "finance", "product-costs"):
            self.assertNotIn(f'data-section="{section}"', page)
        self.assertIn('src="/employee_portal/scanner"', page)
        self.assertEqual(staff.get("/payments").status_code, 403)

    def test_staff_cancellation_paths_queue_without_changing_provider(self):
        staff = self.client_for(main.EMPLOYEE_PORTAL_SESSION_KEY)
        order = {"id": 81, "order_num": "1001", "order_id": "1001", "status": "Booked", "line_items": [], "customer_details": {}}
        staff_order = {**order, "source": "shopify", "shopify_id": 81, "items": [{"tracking_number": "123"}]}
        with patch.object(main, "order_details", [order]), patch.object(
            main, "build_employee_portal_orders", return_value=[staff_order]
        ), patch.object(main, "find_employee_portal_order", return_value=staff_order), patch.object(
            main, "create_employee_action_request", return_value="pending"
        ) as queue, patch.object(main, "cancel_order") as cancel, patch.object(main, "apply_employee_portal_order_tag") as tag:
            single = staff.post("/apply_tag", json={"order_id": 81, "tag": "Return Submitted"})
            bulk = staff.post("/api/apply_bulk_tag", json={"order_ids": [81], "tag_type": "RETURNED", "warehouse_tag": "Azam Market"})
            scanned = staff.post("/employee_portal/report", json={
                "orders": [{"source": "shopify", "shopify_id": 81}], "mode": "return", "warehouse_tag": "Engineer Town"
            })
            orders = staff.post("/update_status", json={"order_id": "1001", "tracking_number": "123", "status": "Cancelled by Employee"})
            self.assertEqual([single.status_code, bulk.status_code, scanned.status_code, orders.status_code], [200] * 4)
            self.assertTrue(single.json["approval_required"])
            self.assertEqual(bulk.json["queued_count"], 1)
            self.assertEqual(scanned.json["queued_count"], 1)
            self.assertTrue(orders.json["approval_required"])
            self.assertEqual([call.args[0] for call in queue.call_args_list], ["order:shopify:81"] * 4)
            self.assertEqual(queue.call_args_list[2].args[1]["warehouse"], "Engineer Town")
            cancel.assert_not_called()
            tag.assert_not_called()

    def test_staff_courier_return_requires_approval(self):
        from unittest.mock import AsyncMock

        staff = self.client_for(main.EMPLOYEE_PORTAL_SESSION_KEY)
        shipment = {"tracking_no": "22300000000001", "gateway_id": "5", "status_date": "2026-12-16"}
        with patch.object(main, "fetch_pending_shipper_advice", AsyncMock(return_value=[shipment])), patch.object(
            main, "visible_shipper_advice_rows", return_value=[shipment]
        ), patch.object(main, "create_employee_action_request", return_value="pending") as queue, patch.object(
            main, "submit_shipper_advice", AsyncMock()
        ) as send:
            response = staff.post("/api/shipper-advice", json={
                "tracking_number": shipment["tracking_no"], "advice_status": "return", "remarks": "Requested by customer"
            })
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.json["approval_required"])
            self.assertEqual(queue.call_args.args[1]["kind"], "courier_return")
            send.assert_not_awaited()

    def test_approval_cancels_once_and_uses_warehouse_from_saved_request(self):
        staff = self.client_for(main.EMPLOYEE_PORTAL_SESSION_KEY)
        owner = self.client_for(main.ADMIN_PORTAL_SESSION_KEY)
        payload = {"kind": "cancel_order", "source": "shopify", "shopify_id": "81",
                   "requested_status": "Return Received", "warehouse": "Engineer Town"}
        executed = set()

        def resolve(key, decision, apply):
            if key in executed:
                return None
            executed.add(key)
            return apply(payload)

        with patch.object(main, "resolve_employee_action_request", side_effect=resolve), patch.object(
            main, "cancel_order"
        ) as cancel, patch.object(main, "remove_cancelled_dashboard_order"), patch.object(
            main, "apply_employee_portal_order_tag", return_value=True
        ) as tag:
            data = {"request_id": "order:shopify:81", "decision": "approve", "warehouse": "Azam Market"}
            self.assertEqual(staff.post("/employee_status/approve", json=data).status_code, 403)
            self.assertEqual(owner.post("/employee_status/approve", json=data).status_code, 200)
            self.assertEqual(owner.post("/employee_status/approve", json=data).status_code, 409)
            cancel.assert_called_once_with("81")
            self.assertEqual(tag.call_args_list[-1].args, ("shopify", "81", "Engineer Town"))
