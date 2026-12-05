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
