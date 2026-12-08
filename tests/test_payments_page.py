import unittest
from unittest.mock import AsyncMock, patch

import main


class PaymentsPageTests(unittest.TestCase):
    def test_slow_refresh_starts_once_and_serves_last_success_on_failure(self):
        state = {"dashboard": None, "running": False, "error": "", "retry_at": 0.0}
        dashboard = {"cards": [], "cheques": [], "shipments": []}
        client = main.app.test_client()
        with patch.object(main, "payment_refresh_state", state):
            with patch.object(main.threading, "Thread") as worker:
                response = client.get("/payments")
                self.assertEqual(response.status_code, 200)
                self.assertIn("Refreshing DigiDokaan payments".encode(), response.data)
                self.assertEqual(client.get("/payments").status_code, 200)
                worker.assert_called_once_with(target=main.refresh_payment_dashboard, daemon=True)

            with patch.object(main, "load_payment_dashboard", AsyncMock(return_value=dashboard)):
                main.refresh_payment_dashboard()
            self.assertIn(b"Shipment payment ledger", client.get("/payments").data)

            with patch.object(main, "load_payment_dashboard", AsyncMock(side_effect=TimeoutError)):
                with self.assertLogs(main.app.logger, level="ERROR"):
                    main.refresh_payment_dashboard()
            response = client.get("/payments")
            self.assertEqual(response.status_code, 200)
            self.assertIn(b"Showing the last successful refresh", response.data)
            self.assertIn(b"Shipment payment ledger", response.data)
