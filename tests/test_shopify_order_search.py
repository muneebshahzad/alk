from unittest.mock import patch

import pytest

import main
from shopify_order_search import normalize_lookup_phone, search_shopify_orders


@pytest.mark.parametrize("value", [
    "0300 1234567", "300-1234567", "+92 300 123 4567",
    "00923001234567", "923001234567", "+92 (0) 300-1234567", "０３００１２３４５６７",
])
def test_pakistani_phone_formats(value):
    assert normalize_lookup_phone(value) == "+923001234567"


def test_phone_lookup_checks_shipping_only_orders_and_deduplicates():
    order = {
        "legacyResourceId": "1234567890000",
        "name": "#981921100",
        "createdAt": "2026-01-02T12:00:00Z",
        "cancelledAt": None,
        "displayFulfillmentStatus": "UNFULFILLED",
        "shippingAddress": {"name": "Test Customer", "city": "Lahore", "phone": "03001234567"},
        "customer": {"defaultPhoneNumber": None},
    }
    unrelated = {**order, "legacyResourceId": "1234567890001", "shippingAddress": {"phone": "03001234568"}}
    with patch("shopify_order_search._query_shopify", side_effect=[
        {"orders": {"nodes": [unrelated]}},
        {"customers": {"nodes": [{"orders": {"nodes": [order, order, unrelated]}}]}},
    ]) as query:
        results = search_shopify_orders("0092 300 1234567")

    assert len(results) == 1
    assert results[0]["name"] == order["name"]
    assert results[0]["phone"] == "03001234567"
    assert 'phone:"+923001234567"' in query.call_args.args[1]
    assert 'phone:"03001234567"' in query.call_args.args[1]


def test_order_id_is_not_treated_as_phone_and_errors_do_not_show_empty_results():
    assert normalize_lookup_phone("173021104692") == ""
    with patch("shopify_order_search._query_shopify", return_value={"orders": {"nodes": []}}) as query:
        assert search_shopify_orders("https://admin.shopify.com/store/alkaramat/orders/1234567890000") == []
        assert query.call_args.args[1] == "id:1234567890000"

    with patch.object(main, "search_shopify_orders", side_effect=RuntimeError):
        client = main.app.test_client()
        with client.session_transaction() as session:
            session[main.ADMIN_PORTAL_SESSION_KEY] = True
        result = client.post("/api/orders/shopify-search", json={"query": "#981921100"})
        assert result.status_code == 502
        assert "orders" not in result.json


@pytest.mark.parametrize(("role", "status"), [
    (None, 401), (main.AABROO_PORTAL_SESSION_KEY, 403),
    (main.ADMIN_PORTAL_SESSION_KEY, 200), (main.EMPLOYEE_PORTAL_SESSION_KEY, 200),
])
def test_search_access(role, status):
    client = main.app.test_client()
    if role:
        with client.session_transaction() as session:
            session[role] = True
    with patch.object(main, "search_shopify_orders", return_value=[]) as search:
        response = client.post("/api/orders/shopify-search", json={"query": "#981921100"})
        assert response.status_code == status
        if status == 200:
            search.assert_called_once_with("#981921100")
        else:
            search.assert_not_called()
