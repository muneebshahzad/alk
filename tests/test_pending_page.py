import json
import re
import unittest
from unittest.mock import patch

import main


def admin_client():
    client = main.app.test_client()
    with client.session_transaction() as browser:
        browser[main.ADMIN_PORTAL_SESSION_KEY] = True
    return client


class PendingPageTests(unittest.TestCase):
    def test_slow_refresh_does_not_block_pending_orders_page(self):
        state = {"snapshot": None, "revision": 0, "restored": False, "running": False, "failed": False, "retry_at": 0.0}
        snapshot = ([], [], {"total_items_cost": 0, "paid_pending_value": 0, "unpaid_pending_value": 0})
        client = admin_client()

        with patch.object(main, "pending_refresh_state", state), patch.object(
            main, "tracking_refresh_state", {"running": False, "updated_at": 1}
        ):
            with patch.object(main.threading, "Thread") as worker:
                response = client.get("/pending?embedded=1")
                self.assertEqual(response.status_code, 200)
                self.assertIn(b"Refreshing pending orders", response.data)
                self.assertNotIn(b"No pending Shopify orders", response.data)
                loading_version = re.search(rb'data-version="([^"]+)"', response.data)[1].decode()
                self.assertEqual(client.get("/pending", query_string={"pending_version": loading_version}).status_code, 204)
                self.assertEqual(client.get("/pending").status_code, 200)
                worker.assert_called_once_with(target=main.refresh_pending_dashboard, daemon=True)

            with patch.object(main, "build_pending_items_table_data", return_value=snapshot), patch.object(
                main, "set_app_setting"
            ) as save:
                main.refresh_pending_dashboard()
                save.assert_called_once_with(main.PENDING_SNAPSHOT_KEY, json.dumps(snapshot))
            response = client.get("/pending", query_string={"pending_version": loading_version})
            self.assertIn(b"Pending Order Queue", response.data)
            ready_version = re.search(rb'data-version="([^"]+)"', response.data)[1].decode()
            with patch.object(main, "build_pending_items_table_data", return_value=snapshot):
                main.refresh_pending_dashboard()
            self.assertEqual(client.get("/pending", query_string={"pending_version": ready_version}).status_code, 204)

            with patch.object(main, "build_pending_items_table_data", side_effect=TimeoutError):
                with self.assertLogs(main.app.logger, level="ERROR"):
                    main.refresh_pending_dashboard()
            response = client.get("/pending")
            self.assertEqual(response.status_code, 200)
            self.assertIn(b"Showing the last successful refresh", response.data)
            self.assertIn(b"Pending Order Queue", response.data)

    def test_saved_snapshot_renders_during_initial_sync(self):
        state = {"snapshot": None, "revision": 0, "restored": False, "running": False, "failed": False, "retry_at": 0.0}
        snapshot = ([], [], {"total_items_cost": 0, "paid_pending_value": 0, "unpaid_pending_value": 0})
        with patch.object(main, "pending_refresh_state", state), patch.object(
            main, "tracking_refresh_state", {"running": True, "updated_at": 0}
        ), patch.object(main, "get_app_setting", return_value=json.dumps(snapshot)), patch.object(
            main, "build_pending_items_table_data"
        ) as build:
            main.restore_pending_dashboard()
            response = admin_client().get("/pending")
            self.assertEqual(response.status_code, 200)
            self.assertIn(b"Showing saved pending orders", response.data)
            self.assertIn(b"Pending Order Queue", response.data)
            build.assert_not_called()
