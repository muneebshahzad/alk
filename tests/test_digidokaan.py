import asyncio
import os
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import digidokaan


class AdviceResponse:
    status = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def json(self, **kwargs):
        return {"code": 200, "msg": "Shipper advice submitted successfully."}


class AdviceSession:
    def __init__(self):
        self.payload = None

    def post(self, url, **kwargs):
        self.payload = kwargs.get("json")
        return AdviceResponse()


class PaymentResponse:
    status = 200

    def __init__(self, path):
        self.path = path

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def json(self, **kwargs):
        # Accounts may omit code or serialize the success code as a string.
        return {"code": "200", "data": [], "path": self.path}


class PaymentSession:
    def post(self, url, **kwargs):
        return PaymentResponse(url.rsplit("/", 1)[-1])


class ChequeHistorySession:
    def __init__(self, detail_code=None):
        self.requested_cheques = []
        self.detail_code = detail_code

    def get(self, url, **kwargs):
        response = PaymentResponse(url)
        response.text = AsyncMock(return_value=(
            '<meta name="csrf-token" content="test-token">'
            '<tr class="cheque"><td>08 Dec 2026</td><td>Cheque - 100015243805</td>'
            '<td>DigiCash</td><td>Rs.248,820</td><td>Rs.-33,029</td></tr>'
            '<tr class="cheque"><td>07 Dec 2026</td><td>'
            '<a href="/merchant-ledger/123456789012">Cheque</a></td>'
            '<td>DigiCash</td><td>Rs.100</td><td>Rs.0</td></tr>'
        ))
        response.read = AsyncMock(return_value=b"")
        return response

    def post(self, url, **kwargs):
        response = PaymentResponse(url)
        if url.endswith("/send-otp"):
            body = {"code": 201}
        elif url.endswith("/login-new-password"):
            body = {"code": 200}
        else:
            self.requested_cheques.append(kwargs["json"]["cheque_no"])
            body = {"data": [{"tracking_no": "example", "payment_type": "COD"}]}
            if self.detail_code and kwargs["json"]["cheque_no"] == "100015243805":
                body = {"code": self.detail_code, "data": None}
        response.json = AsyncMock(return_value=body)
        return response


class DigiDokaanTrackingTests(IsolatedAsyncioTestCase):
    def setUp(self):
        digidokaan._status_cache.clear()
        digidokaan._inflight.clear()

    def test_requires_credentials(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(digidokaan.configuration())

    def test_delivery_failure_reason_becomes_undelivered_status(self):
        body = {
            "data": {
                "tracking_response": {
                    "courier_status": "Awaiting Shipper advice",
                    "data": [
                        {
                            "status": "Shipment - Shipper Advise Requested",
                            "status_reason": "Consignee Refused",
                        },
                        {
                            "status": "Shipment - Out for Delivery",
                            "status_reason": None,
                        },
                    ],
                }
            }
        }
        self.assertEqual(
            digidokaan.display_status_from_detail(body, "Second Attempt"),
            "Undelivered - Consignee Refused",
        )

    def test_web_ledger_money_parser_ignores_currency_period(self):
        self.assertEqual(digidokaan._money_from_text("Rs.15,472"), 15472)
        self.assertEqual(digidokaan._money_from_text("Rs.-18,227"), -18227)

    def test_only_delivered_paid_records_are_terminal_payment_history(self):
        self.assertTrue(digidokaan._is_completed_paid_record({"shipment_status": "Shipment Delivered", "payment_status": "Settled"}))
        self.assertFalse(digidokaan._is_completed_paid_record({"shipment_status": "Delivered", "payment_status": "Not paid"}))
        self.assertFalse(digidokaan._is_completed_paid_record({"shipment_status": "In Transit", "payment_status": "Settled"}))

    def test_booking_phone_is_normalized_from_shopify_format(self):
        self.assertEqual(digidokaan.normalize_booking_phone("+92 333 5032786"), "03335032786")
        self.assertEqual(digidokaan.normalize_booking_phone("3335032786"), "03335032786")
        self.assertEqual(digidokaan.normalize_booking_phone("03335032786"), "03335032786")

    def test_booking_phone_rejects_invalid_number(self):
        with self.assertRaisesRegex(ValueError, "valid Pakistani mobile"):
            digidokaan.normalize_booking_phone("12345")

    async def test_concurrent_requests_are_deduplicated_and_cached(self):
        async def delayed_status(*args):
            await asyncio.sleep(0)
            return "Delivered"

        environment = {
            "DIGIDOKAAN_PHONE": "923000000000",
            "DIGIDOKAAN_PASSWORD": "secret",
        }
        with patch.dict(os.environ, environment, clear=True), patch.object(
            digidokaan, "_fetch_status", AsyncMock(side_effect=delayed_status)
        ) as fetch:
            statuses = await asyncio.gather(
                digidokaan.fetch_tracking_status(object(), "223 22367960798"),
                digidokaan.fetch_tracking_status(object(), "22322367960798"),
            )
            cached = await digidokaan.fetch_tracking_status(object(), "22322367960798")

        self.assertEqual(statuses, ["Delivered", "Delivered"])
        self.assertEqual(cached, "Delivered")
        fetch.assert_awaited_once()

    async def test_submit_shipper_advice_uses_validated_payload(self):
        session = AdviceSession()
        config = {
            "base_url": "https://digidokaan.pk",
            "phone": "923000000000",
            "password": "secret",
            "gateway_id": "5",
        }
        with patch.object(digidokaan, "configuration", return_value=config), patch.object(
            digidokaan, "_access_token", AsyncMock(return_value="private-token")
        ):
            result = await digidokaan.submit_shipper_advice(
                session, "223 17467960795", 5, "Reattempt", "Please attempt tomorrow"
            )

        self.assertEqual(result["code"], 200)
        self.assertEqual(
            session.payload,
            {
                "phone": "923000000000",
                "gateway_id": "5",
                "tracking_no": "22317467960795",
                "shipper_advice_status": "reattempt",
                "shipper_advice_remarks": "Please attempt tomorrow",
            },
        )

    async def test_submit_shipper_advice_requires_remarks(self):
        with self.assertRaisesRegex(ValueError, "Remarks are required"):
            await digidokaan.submit_shipper_advice(object(), "22317467960795", 5, "return", "")

    async def test_cheque_history_imports_numeric_digicash_ids_and_details(self):
        client = ChequeHistorySession()
        config = {"base_url": "https://api.example", "web_url": "https://web.example",
                  "phone": "923000000000", "password": "test"}
        with patch.object(digidokaan, "load_digidokaan_terminal_payments", return_value={}), patch.object(
            digidokaan, "save_digidokaan_terminal_payments"
        ) as save:
            cheques = await digidokaan._fetch_cheque_history(client, config, {})

        self.assertEqual(client.requested_cheques, ["100015243805", "123456789012"])
        self.assertEqual(cheques[0]["amount"], 248820)
        self.assertEqual(cheques[0]["shipments"]["data"][0]["payment_type"], "COD")
        save.assert_called_once()

    async def test_missing_numeric_cheque_details_keep_ledger_amount_without_caching_details(self):
        client = ChequeHistorySession(detail_code=404)
        config = {"base_url": "https://api.example", "web_url": "https://web.example",
                  "phone": "923000000000", "password": "test"}
        with patch.object(digidokaan, "load_digidokaan_terminal_payments", return_value={}), patch.object(
            digidokaan, "save_digidokaan_terminal_payments"
        ) as save:
            cheque, complete_cheque = await digidokaan._fetch_cheque_history(client, config, {})

        self.assertEqual(cheque["amount"], 248820)
        self.assertEqual(cheque["status"], "Paid")
        self.assertTrue(cheque["detail_unavailable"])
        self.assertNotIn("shipments", cheque)
        save.assert_called_once_with("cheque", {"123456789012": complete_cheque})

    async def test_payments_accept_success_payload_without_code(self):
        digidokaan._payments_cache = None
        digidokaan._payments_cache_expires_at = 0
        config = {
            "base_url": "https://digidokaan.pk",
            "web_url": "https://web.digidokaan.pk",
            "phone": "923000000000",
            "password": "secret",
            "gateway_id": "5",
        }
        with patch.object(digidokaan, "configuration", return_value=config), patch.object(
            digidokaan, "_access_token", AsyncMock(return_value="private-token")
        ), patch.object(
            digidokaan, "_fetch_cheque_history", AsyncMock(return_value=[])
        ):
            result = await digidokaan.fetch_payments(PaymentSession())

        self.assertEqual(result["balance"]["data"], [])
        self.assertEqual(result["ready"]["data"], [])
        self.assertEqual(result["ledger"]["data"], [])


if __name__ == "__main__":
    import unittest
    unittest.main()
