"""Load Shopify originals and calculate replacement totals from verified item prices."""

from collections import Counter
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re

from shopify_order_search import ORDER_ID, _query_shopify, _quote

ORIGINAL_ORDER_QUERY = """query ReplacementOriginal($search: String!) {
  orders(first: 3, query: $search) {
    nodes { legacyResourceId name }
  }
}"""

ORIGINAL_ORDER_ITEMS_QUERY = """query ReplacementOriginalItems($id: ID!, $after: String) {
  order(id: $id) {
    legacyResourceId name phone
    shippingAddress { name address1 address2 city provinceCode zip countryCodeV2 phone }
    billingAddress { name address1 address2 city provinceCode zip countryCodeV2 phone }
    customer { legacyResourceId firstName lastName defaultPhoneNumber { phoneNumber } }
    currencyCode
    lineItems(first: 50, after: $after) {
      pageInfo { hasNextPage endCursor }
      nodes {
        id name quantity isGiftCard variant { legacyResourceId }
        originalTotalSet { shopMoney { amount currencyCode } }
        discountAllocations { allocatedAmountSet { shopMoney { amount currencyCode } } }
      }
    }
  }
}"""

CENT = Decimal("0.01")


def money(value):
    try:
        amount = Decimal(str(value if value not in ("", None) else 0))
        if not amount.is_finite() or not 0 <= amount <= 100_000_000:
            raise ValueError
        return amount.quantize(CENT, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        raise ValueError("Enter a valid non-negative PKR amount.") from None


def _pkr(bag):
    value = bag["shopMoney"]
    if value["currencyCode"] != "PKR":
        raise ValueError("Replacement orders currently support PKR only.")
    return money(value["amount"])


def load_original_order(reference):
    reference = str(reference or "").strip()
    if gid := ORDER_ID.fullmatch(reference):
        return _load_original_details(gid.group(1))
    if re.fullmatch(r"#?[0-9]{1,20}", reference):
        name = "#" + reference.lstrip("#")
        resource_id = reference if reference.isdigit() else None
        search = f"name:{_quote(name)}"
        if resource_id:
            search += " OR id:" + resource_id
    else:
        raise ValueError("Enter the original Shopify order number or ID.")

    rows = _query_shopify(ORIGINAL_ORDER_QUERY, search)["orders"]["nodes"]
    matches = [row for row in rows if row["name"] == name or str(row["legacyResourceId"]) == resource_id]
    if len(matches) != 1:
        raise ValueError("Original order not found or ambiguous. Use the Shopify order number with #.")

    return _load_original_details(matches[0]["legacyResourceId"])


def _load_original_details(resource_id):
    gid = f"gid://shopify/Order/{resource_id}"
    order = _query_shopify(ORIGINAL_ORDER_ITEMS_QUERY, id=gid)["order"]
    if not order:
        raise ValueError("Original Shopify order not found.")
    if order["currencyCode"] != "PKR":
        raise ValueError("Replacement orders currently support PKR only.")
    connection = order["lineItems"]
    nodes = list(connection["nodes"])
    while connection["pageInfo"]["hasNextPage"]:
        cursor = connection["pageInfo"]["endCursor"]
        connection = _query_shopify(ORIGINAL_ORDER_ITEMS_QUERY, id=gid, after=cursor)["order"]["lineItems"]
        nodes.extend(connection["nodes"])
    address = order["shippingAddress"] or order["billingAddress"] or {}
    customer = order.get("customer") or {}
    lines = []
    for row in nodes:
        if row["isGiftCard"] or not row["quantity"]:
            continue
        net = _pkr(row["originalTotalSet"]) - sum(_pkr(value["allocatedAmountSet"]) for value in row["discountAllocations"])
        lines.append({
            "id": row["id"], "title": row["name"], "quantity": row["quantity"],
            "variant_id": str((row["variant"] or {}).get("legacyResourceId") or ""),
            "net_total": str(max(Decimal(0), net)),
        })
    return {
        "id": str(order["legacyResourceId"]), "name": order["name"], "items": lines,
        "shopify_customer_id": customer.get("legacyResourceId"),
        "customer_name": address.get("name") or " ".join(filter(None, [customer.get("firstName"), customer.get("lastName")])),
        "phone": address.get("phone") or order.get("phone") or (customer.get("defaultPhoneNumber") or {}).get("phoneNumber") or "",
        "address": ", ".join(filter(None, [address.get("address1"), address.get("address2")])),
        "city": address.get("city") or "",
        "address_details": {"province_code": address.get("provinceCode"), "zip": address.get("zip"), "country_code": address.get("countryCodeV2")},
    }


def _quantity(value, maximum):
    value = str(value)
    if not re.fullmatch(r"[0-9]{1,6}", value) or not 1 <= int(value) <= maximum:
        raise ValueError("Check the quantity selected for each item.")
    return int(value)


def price_replacement(payload, original, products):
    selection = payload.get("exchange_items")
    if not isinstance(selection, list) or not 1 <= len(selection) <= len(original["items"]):
        raise ValueError("Select the items being exchanged from the original order.")
    original_lines = {row["id"]: row for row in original["items"]}
    exchange_quantities = {}
    for item in selection:
        line_id = item.get("id") if isinstance(item, dict) else None
        if not isinstance(line_id, str) or line_id not in original_lines or line_id in exchange_quantities:
            raise ValueError("Select each original item only once.")
        exchange_quantities[line_id] = _quantity(item.get("quantity"), original_lines[line_id]["quantity"])

    requested = payload.get("catalog_items")
    if not isinstance(requested, list) or not 1 <= len(requested) <= 50 or payload.get("custom_items"):
        raise ValueError("Select at least one catalog product for the replacement.")
    catalog = {str(row["variant_id"]): row for row in products}
    replacement_variants = Counter()
    replacement_prices = {}
    replacement_items = []
    subtotal = Decimal(0)
    for item in requested:
        product = catalog.get(str(item.get("variant_id"))) if isinstance(item, dict) else None
        if not product:
            raise ValueError("Choose an available catalog product for the replacement.")
        quantity = _quantity(item.get("quantity"), 100)
        variant_id = str(product["variant_id"])
        price = money(product["price"])
        replacement_variants[variant_id] += quantity
        replacement_prices[variant_id] = price
        subtotal += price * quantity
        replacement_items.append({
            "variant_id": variant_id, "title": product["title"], "image": product.get("image", ""),
            "price": float(price), "quantity": quantity,
        })

    unchanged_discount = Decimal(0)
    exchange_credit = Decimal(0)
    exchange_titles = []
    for line_id, line in original_lines.items():
        quantity = exchange_quantities.get(line_id, 0)
        if not quantity:
            continue
        variant_id = line["variant_id"]
        same_quantity = min(quantity, replacement_variants[variant_id])
        if same_quantity:
            unchanged_discount += replacement_prices[variant_id] * same_quantity
            replacement_variants[variant_id] -= same_quantity
        exchange_credit += (money(line["net_total"]) * (quantity - same_quantity) / line["quantity"]).quantize(CENT, rounding=ROUND_HALF_UP)
        exchange_titles.append(f'{line["title"]} ×{quantity}')

    extra = money(payload.get("delivery_charges"))
    discount = min(subtotal, unchanged_discount + exchange_credit)
    due = subtotal - discount + extra
    return {
        **payload, "catalog_items": replacement_items, "custom_items": [],
        "discount_amount": float(discount), "delivery_charges": float(extra),
        "payment_status": "Paid" if due == 0 else "Unpaid",
        "expected_total": float(due), "replacement_order": original["name"],
        "exchange_summary": ", ".join(exchange_titles),
        "shopify_customer_id": original.get("shopify_customer_id"),
        "replacement_address": original["address_details"] if (
            payload.get("address") == original["address"] and payload.get("city") == original["city"]
        ) else {},
    }
