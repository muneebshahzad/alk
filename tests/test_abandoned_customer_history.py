from pathlib import Path

import main


TEMPLATE = (Path(__file__).resolve().parents[1] / "templates" / "abandoned.html").read_text()


def test_customer_order_link_uses_shopify_customer_filter():
    assert main.shopify_customer_orders_admin_link("9794804023451") == (
        "https://admin.shopify.com/store/alkaramat/orders?"
        "query=customer_id%3A%229794804023451%22"
    )


def test_abandoned_card_links_order_count_and_shows_last_order_age():
    assert 'href="{{ checkout.customer_orders_link }}"' in TEMPLATE
    assert "Last order {{ checkout.customer_last_order_age }}" in TEMPLATE


def test_fallback_uses_latest_order_phone_before_checkout():
    from main import abandoned_checkout_phone

    checkout = {
        "created_at": "2026-12-30T10:00:00Z",
        "customer": {"id": 123, "previous_orders": [
            {"created_at": "2026-12-29T12:00:00Z"},
            {"created_at": "2026-12-25T12:00:00Z", "shipping_address": {
                "phone": "03001234567", "country_code": "PK",
            }},
        ]},
    }
    later = {"created_at": "2026-12-31T12:00:00Z", "phone": "+923009876543"}

    assert abandoned_checkout_phone(checkout, "", {"123": [later]}, {}) == ("+923001234567", True)
    checkout["shipping_address"] = {"phone": "+923001110000"}
    assert abandoned_checkout_phone(checkout, "", {}, {}) == ("+923001110000", False)


def test_fallback_does_not_use_an_order_from_a_different_customer_id():
    from main import abandoned_checkout_phone

    checkout = {"created_at": "2026-12-30T10:00:00Z", "email": "guest@example.test", "customer": {"id": 123}}
    prior = {"created_at": "2026-12-25T12:00:00Z", "phone": "+923001234567", "customer": {"id": 456}}
    assert abandoned_checkout_phone(checkout, "", {}, {"guest@example.test": [prior]}) == ("", False)
    checkout["customer"] = {}
    assert abandoned_checkout_phone(checkout, "", {}, {"guest@example.test": [prior]}) == ("+923001234567", True)
