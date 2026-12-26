"""Read-only Shopify lookups for orders outside the dashboard's current view."""

from collections import defaultdict
import re
import unicodedata

import requests

from shopify_protected_data import get_graphql_endpoint, get_graphql_token

# Bound the result size and Shopify query cost for each interactive lookup.
ORDER_SEARCH_QUERY = """query DashboardOrderSearch($search: String!) {
  orders(first: 20, query: $search, sortKey: CREATED_AT, reverse: true) {
    nodes { ...DashboardOrder }
  }
}
fragment DashboardOrder on Order {
  legacyResourceId
  name
  confirmationNumber
  email
  phone
  createdAt
  cancelledAt
  displayFulfillmentStatus
  shippingAddress { name phone city }
  billingAddress { name phone }
  customer { legacyResourceId firstName lastName defaultPhoneNumber { phoneNumber } }
}"""

CUSTOMER_PHONE_SEARCH_QUERY = """query DashboardPhoneSearch($search: String!) {
  customers(first: 5, query: $search) {
    nodes {
      orders(first: 20, sortKey: CREATED_AT, reverse: true) {
        nodes { ...DashboardOrder }
      }
    }
  }
}
""" + ORDER_SEARCH_QUERY[ORDER_SEARCH_QUERY.index("fragment "):]

PORTAL_CUSTOMER_QUERY = """query PortalCustomerByPhone($search: String!) {
  customers(first: 20, query: $search) {
    pageInfo { hasNextPage }
    nodes {
      legacyResourceId
      defaultPhoneNumber { phoneNumber }
      addressesV2(first: 20) { nodes { phone } }
    }
  }
}"""

ORDER_CARD_QUERY = """query DashboardOrderCards($ids: [ID!]!) {
  nodes(ids: $ids) {
    ... on Order {
      legacyResourceId
      tags
      displayFinancialStatus
      currentTotalPriceSet { shopMoney { amount currencyCode } }
      shippingAddress { address1 address2 }
      billingAddress { address1 address2 }
      lineItems(first: 40) {
        nodes { id name quantity image { url } }
      }
      fulfillments(first: 5) {
        status
        displayStatus
        trackingInfo(first: 1) { number company }
        fulfillmentLineItems(first: 40) {
          nodes { quantity lineItem { id } }
        }
      }
    }
  }
}"""

ORDER_ID = re.compile(r"(?:gid://shopify/Order/|https://admin\.shopify\.com/store/[\w-]+/orders/)([0-9]+)(?:[/?#].*)?", re.I)
PHONE_FORMAT = re.compile(r"\+?[0-9().\s-]+")


def normalize_lookup_phone(value):
    value = unicodedata.normalize("NFKC", value or "").strip()
    if not PHONE_FORMAT.fullmatch(value):
        return ""
    digits = re.sub(r"\D", "", value)
    local = re.fullmatch(r"(?:00920?|920?|0)?(3[0-9]{9})", digits)
    if local:
        return "+92" + local.group(1)
    if digits.startswith("00"):
        digits = digits[2:]
        value = "+"
    return "+" + digits if value.startswith("+") and 8 <= len(digits) <= 15 else ""


def _quote(value):
    return '"' + re.sub(r'([\\":()])', r'\\\1', value) + '"'


def _query_shopify(query, search=None, **variables):
    endpoint, token = get_graphql_endpoint(), get_graphql_token()
    if not endpoint or not token:
        raise RuntimeError("Shopify lookup is not configured")
    if search is not None:
        variables["search"] = search
    response = requests.post(
        endpoint,
        json={"query": query, "variables": variables},
        headers={"X-Shopify-Access-Token": token},
        timeout=(3, 8),
    )
    response.raise_for_status()
    payload = response.json()
    if payload.get("errors") or not isinstance(payload.get("data"), dict):
        raise RuntimeError("Shopify rejected the order lookup")
    return payload["data"]


def _name(value):
    return " ".join((value or "").casefold().split())


def _order_names(order):
    customer = order.get("customer") or {}
    return [
        (order.get("shippingAddress") or {}).get("name"),
        (order.get("billingAddress") or {}).get("name"),
        " ".join(part for part in (customer.get("firstName"), customer.get("lastName")) if part),
    ]


def _order_phones(order):
    customer = order.get("customer") or {}
    return [
        order.get("phone"),
        (order.get("shippingAddress") or {}).get("phone"),
        (order.get("billingAddress") or {}).get("phone"),
        (customer.get("defaultPhoneNumber") or {}).get("phoneNumber"),
    ]


def _phone_variants(phone):
    variants = [phone, phone[1:], "00" + phone[1:]]
    if phone.startswith("+92") and len(phone) == 13:
        variants.extend(("0" + phone[3:], phone[3:]))
    return variants


def _customer_phone_search(phone):
    return " OR ".join("phone:" + _quote(v) for v in _phone_variants(phone))


def _find_by_phone(phone):
    order_data = _query_shopify(ORDER_SEARCH_QUERY, " OR ".join(map(_quote, _phone_variants(phone))))
    customer_data = _query_shopify(CUSTOMER_PHONE_SEARCH_QUERY, _customer_phone_search(phone))
    orders = list(order_data["orders"]["nodes"])
    for customer in customer_data["customers"]["nodes"]:
        orders.extend(customer["orders"]["nodes"])
    return [order for order in orders if any(normalize_lookup_phone(value) == phone for value in _order_phones(order))]


def find_portal_customer_id(phone):
    normalized = normalize_lookup_phone(phone)
    if not normalized:
        raise ValueError("Enter a phone number with a valid format to look up the Shopify customer.")
    connection = _query_shopify(PORTAL_CUSTOMER_QUERY, _customer_phone_search(normalized))["customers"]
    if connection["pageInfo"]["hasNextPage"]:
        raise ValueError("Multiple Shopify customers match this phone. Check the customer profiles before submitting.")
    ids = set()
    for customer in connection["nodes"]:
        phones = [(customer.get("defaultPhoneNumber") or {}).get("phoneNumber")]
        phones.extend(address.get("phone") for address in customer["addressesV2"]["nodes"])
        if any(normalize_lookup_phone(number) == normalized for number in phones):
            ids.add(int(customer["legacyResourceId"]))
    if not ids:
        for order in _find_by_phone(normalized):
            customer_id = (order.get("customer") or {}).get("legacyResourceId")
            if customer_id:
                ids.add(int(customer_id))
    if len(ids) > 1:
        raise ValueError("Multiple Shopify customers share this phone. Check the customer profiles before submitting.")
    return next(iter(ids), None)


def _find_by_reference(term):
    quote = _quote(term)
    if id_match := ORDER_ID.fullmatch(term):
        order_id = id_match.group(1)
        search = "id:" + order_id
        match = lambda row: str(row["legacyResourceId"]) == order_id
    elif re.fullmatch(r"#?[0-9]+", term):
        reference = term.lstrip("#")
        search = "name:" + _quote("#" + reference)
        if not term.startswith("#"):
            search += " OR id:" + reference
        match = lambda row: row["name"].lstrip("#") == reference or (
            not term.startswith("#") and str(row["legacyResourceId"]) == reference
        )
    elif re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", term):
        search = "email:" + quote
        match = lambda row: _name(row.get("email")) == _name(term)
    else:
        search = quote
        if re.fullmatch(r"[A-Za-z0-9]+", term):
            search += " OR confirmation_number:" + quote
        match = lambda row: (
            _name(row.get("confirmationNumber")) == _name(term)
            or _name(row["name"]) == _name(term)
            or any(_name(term) in _name(name) for name in _order_names(row))
        )
    data = _query_shopify(ORDER_SEARCH_QUERY, search)
    return [row for row in data["orders"]["nodes"] if match(row)]


def search_shopify_orders(term):
    term = unicodedata.normalize("NFKC", term).strip()
    phone = normalize_lookup_phone(term)
    # A bare legacy ID can resemble a local phone number. A full Shopify ID
    # or admin URL always takes the direct ID path.
    orders = _find_by_phone(phone) if phone else _find_by_reference(term)
    if not orders and phone and term.isascii() and term.isdigit():
        orders = _find_by_reference(term)

    summaries = {}
    for order in orders:
        names = _order_names(order)
        phones = _order_phones(order)
        summaries[order["legacyResourceId"]] = {
            "id": str(order["legacyResourceId"]),
            "name": order["name"],
            "created_at": order["createdAt"],
            "status": "Cancelled" if order["cancelledAt"] else order["displayFulfillmentStatus"].replace("_", " ").title(),
            "customer": next((name for name in names if name), ""),
            "phone": next((value for value in phones if normalize_lookup_phone(value) == phone and phone),
                          next((value for value in phones if value), "")),
            "city": (order.get("shippingAddress") or {}).get("city") or "",
        }
    return sorted(summaries.values(), key=lambda order: order["created_at"], reverse=True)[:20]

def load_shopify_order_cards(matches):
    """Enrich only matched orders, in small batches to bound GraphQL query cost."""
    cards = []
    for offset in range(0, len(matches), 3):
        batch = matches[offset:offset + 3]
        nodes = _query_shopify(ORDER_CARD_QUERY, ids=[f'gid://shopify/Order/{row["id"]}' for row in batch])["nodes"]
        by_id = {str(node["legacyResourceId"]): node for node in nodes if node}
        cards.extend(_build_order_card(match, by_id[match["id"]]) for match in batch if match["id"] in by_id)
    return cards


def _build_order_card(match, order):
    shipments = defaultdict(list)
    for fulfillment in order["fulfillments"]:
        if fulfillment["status"] in {"CANCELLED", "ERROR", "FAILURE"}:
            continue
        tracking = next(iter(fulfillment["trackingInfo"]), {})
        for shipment in fulfillment["fulfillmentLineItems"]["nodes"]:
            shipments[shipment["lineItem"]["id"]].append({
                "quantity": shipment["quantity"],
                "status": (fulfillment["displayStatus"] or "Fulfilled").replace("_", " ").title(),
                "tracking_number": tracking.get("number") or "",
                "courier_name": tracking.get("company") or "",
            })

    items = []
    for item in order["lineItems"]["nodes"]:
        product = {
            "product_title": item["name"],
            "image_src": (item["image"] or {}).get("url") or "",
        }
        tracked = shipments[item["id"]]
        items.extend({**product, **line} for line in tracked)
        remaining = item["quantity"] - sum(line["quantity"] for line in tracked)
        if remaining > 0:
            status = "Un-Booked" if match["status"] in {"Unfulfilled", "Partial"} else match["status"]
            items.append({**product, "quantity": remaining, "status": status, "tracking_number": ""})

    address = order["shippingAddress"] or order["billingAddress"] or {}
    amount = order["currentTotalPriceSet"]["shopMoney"]
    statuses = {item["status"] for item in items}
    if match["status"] == "Cancelled":
        status = "Cancelled"
    elif len(statuses) == 1:
        status = next(iter(statuses))
    else:
        status = "Mixed Status" if statuses else match["status"]

    return {
        "id": "live-" + match["id"],
        "order_id": match["name"].lstrip("#"),
        "created_at": match["created_at"],
        "status": status,
        "total_price": amount["amount"],
        "currency": amount["currencyCode"],
        "financial_status": (order["displayFinancialStatus"] or "").replace("_", " ").title(),
        "customer_details": {
            "name": match["customer"],
            "phone": match["phone"],
            "city": match["city"],
            "address": ", ".join(part for part in (address.get("address1"), address.get("address2")) if part),
        },
        "tags": order["tags"],
        "line_items": items,
    }
