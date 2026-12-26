from unittest.mock import patch

import pytest

import main
from replacement_orders import load_original_order, price_replacement

ORIGINAL = {
    "id": "1000000000001",
    "shopify_customer_id": "4321",
    "name": "#123456789",
    "address": "Original address",
    "city": "Lahore",
    "address_details": {"country_code": "PK"},
    "items": [
        {"id": "1", "variant_id": "10", "title": "Original A", "quantity": 2, "net_total": "1600.00"},
        {"id": "2", "variant_id": "20", "title": "Original B", "quantity": 1, "net_total": "500.00"},
    ],
}
CATALOG = [
    {"variant_id": "10", "title": "Original A", "price": 1100, "image": ""},
    {"variant_id": "20", "title": "Original B", "price": 500, "image": ""},
    {"variant_id": "30", "title": "Cheaper", "price": 600, "image": ""},
    {"variant_id": "40", "title": "More expensive", "price": 1400, "image": ""},
]
REQUEST_ID = "d94264f9-ceaa-4811-8874-b76e60dd8a1e"


def request_payload(variants, extra=0, exchanges=None):
    return {
        "request_id": REQUEST_ID, "order_type": "replacement", "original_id": ORIGINAL["id"],
        "customer_name": "Test Customer", "phone": "03001234567", "city": "Lahore",
        "address": ORIGINAL["address"], "payment_method": "Cash on Delivery",
        "payment_status": "Paid", "delivery_charges": extra,
        "exchange_items": exchanges or [{"id": "1", "quantity": 1}],
        "catalog_items": [{"variant_id": variant, "price": 1, "quantity": 1} for variant in variants],
    }


@pytest.mark.parametrize(("variant", "extra", "due", "status"), [
    ("10", 0, 0, "Paid"),
    ("10", 150, 150, "Unpaid"),
    ("30", 0, 0, "Paid"),
    ("30", 150, 150, "Unpaid"),
    ("40", 150, 750, "Unpaid"),
])
def test_replacement_amount(variant, extra, due, status):
    order = price_replacement(request_payload([variant], extra), ORIGINAL, CATALOG)
    assert order["expected_total"] == due
    assert order["payment_status"] == status
    assert order["replacement_order"] == ORIGINAL["name"]
    assert order["replacement_address"] == ORIGINAL["address_details"]


def test_mixed_exchange_credits_the_unchanged_item_at_its_current_price():
    original_items = [{"id": "1", "quantity": 1}, {"id": "2", "quantity": 1}]
    order = price_replacement(request_payload(["10", "40"], exchanges=original_items), ORIGINAL, CATALOG)
    assert order["expected_total"] == 900
    assert order["discount_amount"] == 1600


@pytest.mark.parametrize("selection", [
    [{"id": "1", "quantity": 3}],
    [{"id": "1", "quantity": 1}, {"id": "1", "quantity": 1}],
    [{"id": "from-another-order", "quantity": 1}],
])
def test_rejects_invalid_exchange_quantities(selection):
    with pytest.raises(ValueError):
        price_replacement(request_payload(["10"], exchanges=selection), ORIGINAL, CATALOG)


def test_uses_discount_allocations_and_shipping_address_from_shopify():
    def pkr(amount):
        return {"shopMoney": {"amount": amount, "currencyCode": "PKR"}}

    order = {
        "legacyResourceId": ORIGINAL["id"], "name": ORIGINAL["name"], "currencyCode": "PKR",
        "shippingAddress": {"name": "Test Customer", "phone": "03001234567", "address1": "Street",
                            "address2": "Apartment", "city": "Lahore", "countryCodeV2": "PK"},
        "lineItems": {"pageInfo": {"hasNextPage": False}, "nodes": [
            {"id": "1", "name": "Original A", "variant": {"legacyResourceId": "10"}, "quantity": 2,
             "isGiftCard": False, "originalTotalSet": pkr("2000.00"),
             "discountAllocations": [{"allocatedAmountSet": pkr("300.00")}, {"allocatedAmountSet": pkr("100.00")}]},
        ]},
    }
    with patch("replacement_orders._query_shopify", side_effect=[
        {"orders": {"nodes": [{"name": ORIGINAL["name"], "legacyResourceId": ORIGINAL["id"]}]}},
        {"order": order},
    ]):
        loaded = load_original_order(ORIGINAL["name"])
    assert loaded["items"][0]["net_total"] == "1600.00"
    assert loaded["address"] == "Street, Apartment"
    assert loaded["phone"] == "03001234567"


def test_employee_replacement_requires_admin_approval():
    client = main.app.test_client()
    with client.session_transaction() as session:
        session[main.EMPLOYEE_PORTAL_SESSION_KEY] = True
    payload = request_payload(["10"])
    with patch.object(main, "load_original_order", return_value=ORIGINAL), patch.object(
        main, "get_active_shopify_products", return_value=CATALOG,
    ), patch.object(main, "create_employee_action_request", return_value="pending") as queue, patch.object(
        main, "create_shopify_employee_order",
    ) as create:
        response = client.post("/employee_portal/create-order", json=payload)
        assert response.status_code == 200
        assert response.json["approval_required"] is True
        create.assert_not_called()
        approved_payload = queue.call_args.args[1]

    with patch.object(main, "create_portal_order_once", return_value={"order_name": "#1002"}) as create:
        assert main.apply_employee_action(approved_payload) == "#1002 created."
        submitted = create.call_args.args[0]
        assert submitted["payment_status"] == "Paid"
        assert submitted["discount_amount"] == 1100


def test_employee_standard_order_with_discount_and_shipping_creates_directly():
    client = main.app.test_client()
    with client.session_transaction() as session:
        session[main.EMPLOYEE_PORTAL_SESSION_KEY] = True
    payload = request_payload(["10"])
    payload.update(order_type="standard", discount_amount=100, delivery_charges="175.50", payment_status="Unpaid")
    with patch.object(main, "get_active_shopify_products", return_value=CATALOG), patch.object(
        main, "create_employee_action_request",
    ) as queue, patch.object(
        main, "create_portal_order_once", return_value={"order_name": "#1002"},
    ) as create:
        response = client.post("/employee_portal/create-order", json=payload)

    assert response.status_code == 200
    assert response.json["order_name"] == "#1002"
    queue.assert_not_called()
    order = create.call_args.args[0]
    assert order["discount_amount"] == 100
    assert order["delivery_charges"] == 175.50
    assert order["catalog_items"][0]["price"] == 1100
    assert order["payment_status"] == "Unpaid"


def test_admin_approvals_lists_an_existing_discount_request_and_blocks_employees():
    client = main.app.test_client()
    path = "/admin/employee-approvals?embedded=1"
    with client.session_transaction() as session:
        session[main.EMPLOYEE_PORTAL_SESSION_KEY] = True
    assert client.get(path).status_code == 403
    assert "approvals" not in {section["id"] for section in main.build_admin_mobile_sections(staff=True)}

    with client.session_transaction() as session:
        session[main.ADMIN_PORTAL_SESSION_KEY] = True
    pending = {
        "kind": "create_order", "order_id": "New order", "requested_status": "Discounted order",
        "item_title": "Sample", "order_payload": request_payload(["10"]), "request_id": REQUEST_ID,
    }
    with patch.object(main, "build_employee_approval_items", return_value=[pending]) as load:
        response = client.get(path)
    assert response.status_code == 200
    assert "Discounted order" in response.text
    assert REQUEST_ID in response.text
    assert 'data-decision="approve"' in response.text
    load.assert_called_once_with(require_queue=True)


def test_replacement_draft_applies_tag_and_confirms_shopify_total():
    order = price_replacement(request_payload(["10"]), ORIGINAL, CATALOG)
    order.update(phone="+103001234567", replacement_address={
        "country_code": "US", "province_code": "AZ", "zip": "57000",
    })

    class Draft:
        id = 45
        name = "#D1002"
        order_id = None
        total_price = "0.00"

        def save(self):
            return True

        def complete(self, payload):
            assert payload == {"payment_pending": False}
            self.order_id = 102

    draft = Draft()
    with patch.object(main.shopify, "DraftOrder", return_value=draft) as api:
        api.find.return_value = draft
        result = main.create_shopify_employee_order(order)
    assert draft.shipping_address["country_code"] == "PK"
    assert draft.shipping_address["phone"] == "+923001234567"
    assert "province_code" not in draft.shipping_address
    assert "zip" not in draft.shipping_address
    assert draft.billing_address == draft.shipping_address
    assert draft.customer == {"id": 4321}
    assert draft.tags == "Replacement"
    assert not hasattr(draft, "note")
    assert draft.applied_discount["value"] == 1100
    assert result["order_id"] == 102
    assert result["invoice"]["totals"]["total"] == 0

    draft.order_id = None
    draft.total_price = "10.00"
    with patch.object(main.shopify, "DraftOrder", return_value=draft):
        with pytest.raises(ValueError, match="different total"):
            main.create_shopify_employee_order(order)
    assert draft.order_id is None
