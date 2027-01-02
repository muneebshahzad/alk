import asyncio
import secrets
from daraz_auth import callback_url
import base64
import hashlib
import hmac
import os
import smtplib
import threading
import time
import json
import csv
import random
import re
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from flask import Flask, render_template, jsonify, request, flash, redirect, url_for, abort, session, send_from_directory, has_request_context
from markupsafe import Markup
from shopify_order_search import find_portal_customer_id, load_shopify_order_cards, normalize_lookup_phone, search_shopify_orders
from replacement_orders import load_original_order, money as order_money, price_replacement
from portal_access import employee_accounts, enforce_portal_access, valid_employee_session, verify_employee_password
from datetime import datetime, timedelta
from urllib.parse import quote, urlencode, urlparse
import pymssql, shopify
import aiohttp
import lazop
from tenacity import retry, stop_after_attempt, wait_exponential
from aiohttp import ClientTimeout, ClientSession, ClientError, BasicAuth
import pytz
import requests
from flask import send_file, make_response
import io
import functools
from db import (
    add_delivery_followup_contact,
    create_employee_action_request,
    delete_order_status,
    get_app_setting,
    init_db,
    load_admin_passkeys,
    load_employee_passkeys,
    load_employee_action_requests,
    lock_portal_order,
    resolve_employee_action_request,
    load_delivery_followup_contacts,
    load_order_statuses,
    merge_app_setting_json_object,
    load_shipper_advice_action_keys,
    save_admin_passkey,
    save_employee_passkey,
    save_shipper_advice_action,
    set_app_setting,
    update_admin_passkey_usage,
    update_employee_passkey_usage,
    upsert_order_status,
    load_aghaje_item_cost_overrides,
    load_aghaje_order_item_cost_overrides,
    load_aghaje_order_overrides,
    upsert_aghaje_item_cost_override,
    upsert_aghaje_order_item_cost_override,
    upsert_aghaje_order_override,
)
from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import base64url_to_bytes
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)
from shopify_protected_data import (
    add_order_tags,
    cancel_order,
    create_oauth_state,
    exchange_oauth_code_for_token,
    fetch_protected_order_details,
    get_graphql_endpoint,
    get_graphql_token,
    get_install_url,
    get_protected_data_config_status,
    get_shop_domain,
    save_offline_token,
    verify_oauth_hmac,
)
from token_manager import get_access_token, load_tokens, save_tokens
from digidokaan import (
    create_trax_booking,
    fetch_booking_metadata,
    fetch_pending_shipper_advice,
    fetch_payments as fetch_digidokaan_payments,
    fetch_tracking_status as fetch_digidokaan_tracking_status,
    fetch_trax_label,
    generate_trax_load_sheet,
    match_trax_city,
    submit_shipper_advice,
)
from finance import build_entry, finance_dashboard, money, post_journal, reverse_journal
from shipper_advice_state import advice_request_key, remove_acknowledged_advice
from payment_reporting import SHIPMENT_STATUSES, charge_label, cost_breakdown, reporting_metrics, shipment_day
from settlement_allocation import (
    CHEQUE_KEYS as ALLOCATION_CHEQUE_KEYS, TRACKING_KEYS as ALLOCATION_TRACKING_KEYS,
    allocate_cheques, cents, order_reference, partnership_start_date, record_digidokaan_loan, settlement_lines,
    shopify_order_day,
)
from tracking_resolver import (
    clean_tracking_status_label,
    fetch_resolved_tracking_history,
    fetch_resolved_tracking_snapshot,
    fetch_resolved_tracking_status,
)
from trax import is_trax_tracking_number
from tcs import (
    cached_public_tracking_history as cached_tcs_tracking_history,
    fetch_public_tracking_history as fetch_tcs_tracking_history,
    fetch_public_tracking_status as fetch_tcs_tracking_status,
    is_tcs_tracking_number,
)
from leopards import (
    fetch_public_tracking_history as fetch_leopards_tracking_history,
    fetch_public_tracking_status as fetch_leopards_tracking_status,
    is_leopards_tracking_number,
)

app = Flask(__name__)
app.secret_key = os.getenv("APP_SECRET_KEY") or secrets.token_hex(32)
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_SECURE=os.getenv("PORTAL_ALLOW_HTTP") != "1",
                  PERMANENT_SESSION_LIFETIME=timedelta(hours=12))
pre_loaded = 0
order_details = []
daraz_orders = []
daraz_refresh_lock = threading.Lock()
daraz_refresh_attempted = False
daraz_last_error = ""
product_display_cache = {}
tracking_refresh_lock = threading.Lock()
cancelled_dashboard_order_ids = set()
tracking_refresh_state = {"running": False, "error": "", "shopify_count": 0, "daraz_count": 0, "updated_at": 0}
TRACKING_AUTO_REFRESH_SECONDS = max(5 * 60, int(os.getenv("TRACKING_AUTO_REFRESH_SECONDS", "3600")))
abandoned_checkout_cache = {"rows": None, "expires_at": 0.0}
shipper_advice_action_cache = set()
EMPLOYEE_PORTAL_SESSION_KEY = "employee_portal_authenticated"
ADMIN_PORTAL_SESSION_KEY = "admin_portal_authenticated"
AABROO_PORTAL_SESSION_KEY = "aabroo_portal_authenticated"
EMPLOYEE_PORTAL_PASSWORD = os.getenv("EMPLOYEE_PORTAL_PASSWORD", "")
ADMIN_PORTAL_PASSWORD = os.getenv("ADMIN_PORTAL_PASSWORD", "")
AABROO_PORTAL_PASSWORD = os.getenv("AABROO_PORTAL_PASSWORD", "")
AABROO_SETTLEMENTS_KEY = "aabroo_cash_settlements_v1"
ADMIN_PORTAL_RP_ID = os.getenv("ADMIN_PORTAL_RP_ID", "dashboard.alkaramat.com").strip()
ADMIN_PORTAL_ORIGIN = os.getenv("ADMIN_PORTAL_ORIGIN", "https://dashboard.alkaramat.com").rstrip("/")
ADMIN_PASSKEY_CHALLENGE_KEY = "admin_passkey_challenge"
EMPLOYEE_PASSKEY_CHALLENGE_KEY = "employee_passkey_challenge"
SHOPIFY_OAUTH_STATE_SESSION_KEY = "shopify_oauth_state"
PRODUCT_COSTS_SETTING_KEY = "product_cost_overrides_v1"
ABANDONED_VIEWED_SETTING_KEY = "abandoned_checkout_viewed_v1"
TRAX_BOOKING_LOG_SETTING_KEY = "trax_booking_log_v1"
trax_booking_lock = threading.Lock()
TRAX_LOAD_SHEET_LOG_SETTING_KEY = "trax_load_sheet_log_v1"
PAID_FINANCIAL_STATUSES = {"paid", "partially_paid", "partially refunded", "partially_refunded"}
DARAZ_API_URL = os.getenv("DARAZ_API_URL", "https://api.daraz.pk/rest").rstrip("/")
DARAZ_ORDER_STATUSES = tuple(
    status.strip()
    for status in os.getenv("DARAZ_ORDER_STATUSES", "shipped,pending,ready_to_ship,packed").split(",")
    if status.strip()
)
DARAZ_ORDER_LOOKBACK_DAYS = max(int(os.getenv("DARAZ_ORDER_LOOKBACK_DAYS", "365")), 1)
DARAZ_PAGE_LIMIT = min(max(int(os.getenv("DARAZ_PAGE_LIMIT", "50")), 1), 100)
DARAZ_MAX_PAGES_PER_STATUS = max(int(os.getenv("DARAZ_MAX_PAGES_PER_STATUS", "1")), 1)


def normalize_scan_term(term):
    return re.sub(r"[^a-z0-9]", "", str(term or "").strip().lower().replace("#", ""))


def scan_term_candidates(term):
    raw = str(term or "").strip()
    candidates = []
    for value in [raw, *re.findall(r"\d{4,}", raw)]:
        normalized = normalize_scan_term(value)
        if normalized and normalized not in candidates:
            candidates.append(normalized)
    return candidates


def parse_money(value, default=0.0):
    try:
        return round(float(value or default), 2)
    except (TypeError, ValueError):
        return round(float(default), 2)


def parse_int(value, default=0):
    try:
        return int(float(value or default))
    except (TypeError, ValueError):
        return int(default)


def visible_shipper_advice_rows(rows):
    acknowledged = set(shipper_advice_action_cache)
    acknowledged.update(load_shipper_advice_action_keys())
    return remove_acknowledged_advice(rows, acknowledged)


def extract_shopify_money(value, default=0.0):
    if isinstance(value, dict):
        for key in ("amount", "current_total_amount"):
            if key in value:
                return parse_money(value.get(key), default)
        for nested_key in ("shop_money", "presentment_money"):
            nested = value.get(nested_key)
            if isinstance(nested, dict) and "amount" in nested:
                return parse_money(nested.get("amount"), default)
            if nested is not None and hasattr(nested, "amount"):
                return parse_money(getattr(nested, "amount", None), default)
    if value is not None:
        for key in ("amount", "current_total_amount"):
            if hasattr(value, key):
                return parse_money(getattr(value, key, None), default)
        for nested_key in ("shop_money", "presentment_money"):
            nested = getattr(value, nested_key, None)
            if isinstance(nested, dict) and "amount" in nested:
                return parse_money(nested.get("amount"), default)
            if nested is not None and hasattr(nested, "amount"):
                return parse_money(getattr(nested, "amount", None), default)
    return parse_money(value, default)


def get_order_attr(order, name, default=None):
    if isinstance(order, dict):
        return order.get(name, default)
    return getattr(order, name, default)


def get_resource_value(resource, name, default=""):
    if resource is None:
        return default
    if isinstance(resource, dict):
        return resource.get(name, default)
    return getattr(resource, name, default)


def build_shopify_customer_details(order, customer_override=None):
    customer = customer_override or get_order_attr(order, "customer")
    shipping = get_order_attr(order, "shipping_address")
    billing = get_order_attr(order, "billing_address")
    default_address = get_resource_value(customer, "default_address", None)
    sources = (shipping, billing, default_address, customer)

    def first_value(*names):
        for source in sources:
            for name in names:
                value = str(get_resource_value(source, name, "") or "").strip()
                if value:
                    return value
        return ""

    name = first_value("name")
    if not name:
        first_name = first_value("first_name")
        last_name = first_value("last_name")
        name = " ".join(part for part in (first_name, last_name) if part)
    address = " ".join(part for part in (
        first_value("address1"), first_value("address2")
    ) if part)
    note_fields = {}
    for line in str(get_order_attr(order, "note", "") or "").splitlines():
        key, separator, value = line.partition(":")
        if separator and value.strip():
            note_fields[key.strip().casefold()] = value.strip()
    order_phone = str(get_order_attr(order, "phone", "") or "").strip()
    order_email = str(get_order_attr(order, "email", "") or "").strip()
    return {
        "id": str(get_resource_value(customer, "id", "") or "").strip(),
        "name": name or note_fields.get("customer", ""),
        "address": address or note_fields.get("address", ""),
        "city": first_value("city") or note_fields.get("city", ""),
        "phone": first_value("phone") or order_phone or note_fields.get("phone", ""),
        "email": first_value("email") or order_email,
    }


async def load_shopify_customer_details(session, order):
    return build_shopify_customer_details(order)


def enrich_orders_with_protected_customer_data(orders):
    if not orders:
        return orders
    try:
        protected, errors = fetch_protected_order_details([order.get("id") for order in orders if order.get("id")])
    except Exception as error:
        print(f"Could not load Shopify protected customer data: {error}")
        return orders
    for error in errors:
        print(f"Shopify protected data warning: {error}")
    for order in orders:
        details = protected.get(str(order.get("id") or ""))
        if not details:
            continue
        customer = order.setdefault("customer_details", {})
        for field in ("name", "phone", "address", "city"):
            customer[field] = details.get(field) or customer.get(field, "")
        customer["order_count"] = int(details.get("order_count") or customer.get("order_count") or 0)
        customer["recent_orders"] = details.get("recent_orders") or customer.get("recent_orders") or []
    return orders


def get_shopify_order_shipping_total(order):
    shipping_set = get_order_attr(order, "total_shipping_price_set")
    shipping_total = extract_shopify_money(shipping_set, 0)
    if shipping_total:
        return shipping_total

    shipping_lines = get_order_attr(order, "shipping_lines", []) or []
    try:
        return round(sum(extract_shopify_money(getattr(line, "price", None), 0) for line in shipping_lines), 2)
    except TypeError:
        return round(sum(extract_shopify_money((line or {}).get("price"), 0) for line in shipping_lines), 2)


def format_number(value):
    try:
        return f"{int(float(value)):,}"
    except (TypeError, ValueError):
        return str(value or 0)


def format_currency(value):
    try:
        return f"{float(value or 0):,.2f}"
    except (TypeError, ValueError):
        return "0.00"


app.jinja_env.filters["format_number"] = format_number
app.jinja_env.filters["format_currency"] = format_currency


_TAG_STYLES = {
    "Call Courier": "background:#ede7f6;color:#4527a0",
    "Leopards": "background:#e6f6f8;color:#0a5c6e",
    "Order Confirmed": "background:#e8f5e9;color:#1b5e20",
    "Fulfilment Not Set": "background:#fff8e1;color:#e65100",
    "No Throw": "background:#fce4ec;color:#880e4f",
    "Lahore": "background:#fff3cd;color:#8b5a00",
}


def tag_style(label):
    return _TAG_STYLES.get(label, "background:#e8eaf6;color:#283593")


def status_badge(label):
    normalized = normalize_status_bucket(label)
    class_name = "sb-mixed"
    if normalized == "Booked":
        class_name = "sb-booked"
    elif normalized == "Un-Booked":
        class_name = "sb-unbooked"
    elif normalized == "Delivered":
        class_name = "sb-delivered"
    elif normalized == "Out For Delivery":
        class_name = "sb-ofd"
    elif "Return" in normalized:
        class_name = "sb-return"
    elif normalized in {"Undelivered", "Being Return"}:
        class_name = "sb-attention"
    return Markup(f'<span class="sbadge {class_name}">{normalized}</span>')


app.jinja_env.globals["tag_style"] = tag_style
app.jinja_env.globals["status_badge"] = status_badge


def parse_date_for_sort(value):
    if not value:
        return datetime.min
    raw = str(value).replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S %z", "%b %d, %Y", "%Y-%m-%d", "%d-%m-%Y %I:%M %p", "%d-%m-%Y"):
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    return datetime.min


def parse_date_timestamp(value):
    parsed = parse_date_for_sort(value)
    if parsed == datetime.min:
        return 0.0
    try:
        return parsed.timestamp()
    except (OverflowError, OSError, ValueError):
        return 0.0


def format_daraz_date(value):
    if not value:
        return "N/A"
    parsed = parse_date_for_sort(value)
    if parsed == datetime.min:
        return str(value)
    return parsed.strftime("%Y-%m-%d")


def daraz_configuration():
    values = {
        "app_key": (os.getenv("DARAZ_APP_KEY") or "").strip(),
        "app_secret": (os.getenv("DARAZ_APP_SECRET") or "").strip(),
    }
    missing = ["DARAZ_" + name.upper() for name, value in values.items() if not value]
    if missing:
        raise RuntimeError(f"Daraz is not configured. Set {', '.join(missing)}.")
    return values


def execute_daraz_request(client, path, access_token, **parameters):
    api_request = lazop.LazopRequest(path, "GET")
    for key, value in parameters.items():
        if value is not None:
            api_request.add_api_param(key, str(value))
    response = client.execute(api_request, access_token)
    body = response.body if isinstance(response.body, dict) else {}
    code = str(body.get("code", "0"))
    if code != "0":
        message = body.get("message") or body.get("detail") or "Unknown Daraz API error"
        raise RuntimeError(f"Daraz API {path} failed ({code}): {message}")
    return body


def daraz_tracking_statuses(trace_body):
    statuses = {}
    result = trace_body.get("result") or {}
    groups = result.get("data") or []
    if isinstance(groups, dict):
        groups = [groups]
    for group in groups:
        if not isinstance(group, dict):
            continue
        for package in group.get("package_detail_info_list") or []:
            tracking_number = str(package.get("tracking_number") or "").strip()
            events = package.get("logistic_detail_info_list") or []
            latest = events[-1] if events and isinstance(events[-1], dict) else {}
            if tracking_number:
                statuses[tracking_number] = latest.get("title") or "N/A"
    return statuses


def normalize_daraz_order(order, status, items, tracking_statuses):
    shipping = order.get("address_shipping") or {}
    if not isinstance(shipping, dict):
        shipping = {"address": str(shipping)}
    address = shipping.get("address") or " ".join(
        str(shipping.get(key) or "").strip()
        for key in ("address1", "address2", "address3", "address4", "address5")
        if shipping.get(key)
    )
    item_rows = []
    for item in items:
        tracking_number = str(item.get("tracking_code") or "").strip()
        title = str(item.get("name") or "Unknown item").strip()
        variation = str(item.get("variation") or "").strip()
        if variation:
            title = f"{title} - {variation.replace('Color family:', '').strip()}"
        item_rows.append(
            {
                "item_image": item.get("product_main_image") or "",
                "item_title": title,
                "quantity": 1,
                "tracking_number": tracking_number or "N/A",
                "status": tracking_statuses.get(tracking_number, "N/A"),
            }
        )
    customer_name = " ".join(
        part
        for part in (
            str(order.get("customer_first_name") or "").strip(),
            str(order.get("customer_last_name") or "").strip(),
        )
        if part
    ) or "Unknown"
    return {
        "order_id": str(order.get("order_id") or "Unknown"),
        "customer": {
            "name": customer_name,
            "address": address or "N/A",
            "phone": shipping.get("phone") or order.get("customer_phone") or "N/A",
        },
        "status": str(status).replace("_", " ").title(),
        "date": format_daraz_date(order.get("created_at")),
        "created_at": order.get("created_at") or "",
        "total_price": order.get("price") or "0.00",
        "items_list": item_rows,
    }


def get_daraz_orders(statuses=None):
    config = daraz_configuration()
    access_token = get_access_token()
    client = lazop.LazopClient(DARAZ_API_URL, config["app_key"], config["app_secret"], timeout=30)
    created_after = (datetime.now().astimezone() - timedelta(days=DARAZ_ORDER_LOOKBACK_DAYS)).isoformat(timespec="seconds")
    rows = []
    for status in tuple(statuses or DARAZ_ORDER_STATUSES):
        offset = 0
        for _ in range(DARAZ_MAX_PAGES_PER_STATUS):
            body = execute_daraz_request(
                client,
                "/orders/get",
                access_token,
                sort_direction="DESC",
                sort_by="updated_at",
                created_after=created_after,
                update_after=created_after,
                offset=offset,
                limit=DARAZ_PAGE_LIMIT,
                status=status,
            )
            orders = (body.get("data") or {}).get("orders") or []
            for order in orders:
                order_id = order.get("order_id")
                item_body = execute_daraz_request(
                    client, "/order/items/get", access_token, order_id=order_id
                )
                trace_body = execute_daraz_request(
                    client, "/logistic/order/trace", access_token, order_id=order_id
                )
                rows.append(
                    normalize_daraz_order(
                        order,
                        status,
                        item_body.get("data") or [],
                        daraz_tracking_statuses(trace_body),
                    )
                )
            if len(orders) < DARAZ_PAGE_LIMIT:
                break
            offset += DARAZ_PAGE_LIMIT
    rows.sort(key=lambda order: parse_date_timestamp(order.get("created_at")), reverse=True)
    return rows


def get_app_base_url():
    explicit = (
        os.getenv("DARAZ_CALLBACK_BASE_URL")
        or os.getenv("APP_BASE_URL")
        or os.getenv("PUBLIC_APP_BASE_URL")
        or ""
    ).strip()
    if explicit:
        return explicit.rstrip("/")
    if has_request_context():
        return request.url_root.rstrip("/")
    return ""


def get_daraz_callback_url():
    return callback_url()


def get_daraz_authorize_url():
    if not (os.getenv("DARAZ_APP_KEY") or "").strip():
        return ""
    return url_for('daraz_connect')


@app.route('/daraz/connect')
def daraz_connect():
    try:
        callback = get_daraz_callback_url()
        config = daraz_configuration()
    except RuntimeError as error:
        return jsonify({'success': False, 'error': str(error)}), 400
    # TLS can terminate at the hosting proxy; validate the host independently.
    if request.host.lower() != 'dashboard.alkaramat.com':
        return jsonify({'error': 'Start Connect Daraz at https://dashboard.alkaramat.com.'}), 400
    state = secrets.token_urlsafe(32)
    session['daraz_oauth'] = {'state': state, 'created_at': time.time(), 'callback': callback}
    return redirect('https://api.daraz.pk/oauth/authorize?' + urlencode({
        'response_type': 'code', 'redirect_uri': callback,
        'client_id': config['app_key'], 'state': state, 'force_auth': 'true',
    }))


def refresh_daraz_cache_if_needed(force=False):
    global daraz_orders, daraz_refresh_attempted, daraz_last_error
    if daraz_orders and not force:
        return daraz_orders
    if daraz_refresh_attempted and not force:
        return daraz_orders
    if not daraz_refresh_lock.acquire(blocking=False):
        return daraz_orders
    try:
        daraz_refresh_attempted = True
        refreshed = get_daraz_orders()
        daraz_last_error = ""
        if refreshed or force:
            daraz_orders = refreshed
        return daraz_orders
    except Exception as error:
        daraz_last_error = str(error)
        print(f"Could not refresh Daraz cache: {error}")
        return daraz_orders
    finally:
        daraz_refresh_lock.release()


@app.context_processor
def inject_daraz_context():
    staff_view = employee_portal_is_authenticated() and not admin_portal_is_authenticated()
    return {
        "staff_view": staff_view,
        "daraz_oauth_url": "" if staff_view else get_daraz_authorize_url(),
        "embedded_mode": request.args.get("embedded") == "1",
    }


def normalize_customer_lookup_value(value):
    return str(value or "").strip().lower()


def normalize_customer_phone(value):
    if isinstance(value, dict):
        value = value.get("phone") or value.get("number") or ""
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    if digits.startswith("00"):
        digits = digits[2:]
    if digits.startswith("92") and len(digits) > 10:
        digits = digits[2:]
    return digits[-10:] if len(digits) >= 10 else digits


def normalize_country_code(value):
    return str(value or "").strip().upper()


def infer_country_code(country):
    normalized = str(country or "").strip().lower()
    aliases = {
        "pakistan": "PK",
        "united states": "US",
        "usa": "US",
        "united kingdom": "GB",
        "uk": "GB",
        "united arab emirates": "AE",
        "uae": "AE",
        "saudi arabia": "SA",
    }
    return aliases.get(normalized, "")


def get_phone_country_prefix(country_code):
    prefixes = {
        "PK": "92",
        "US": "1",
        "CA": "1",
        "GB": "44",
        "AE": "971",
        "SA": "966",
    }
    return prefixes.get(normalize_country_code(country_code), "")


def format_customer_phone(phone, country_code=""):
    raw = str(phone or "").strip()
    if not raw:
        return ""
    digits = "".join(ch for ch in raw if ch.isdigit())
    if not digits:
        return raw
    if raw.startswith("+"):
        return f"+{digits}"
    if digits.startswith("00"):
        return f"+{digits[2:]}"
    prefix = get_phone_country_prefix(country_code)
    local = normalize_customer_phone(raw)
    if prefix and local:
        return f"+{prefix}{local}"
    return raw


def get_customer_phone_candidates(checkout, shipping, billing, customer):
    default_address = as_dict(checkout.get("default_address"))
    return [
        checkout.get("phone"),
        shipping.get("phone"),
        billing.get("phone"),
        customer.get("phone"),
        default_address.get("phone"),
    ]


def first_present(values):
    for value in values:
        if value:
            return value
    return ""


def format_currency_amount(value, currency="PKR"):
    amount = parse_money(value, 0)
    currency = str(currency or "PKR").upper()
    amount_text = f"{int(amount):,}" if amount == int(amount) else f"{amount:,.2f}"
    symbols = {
        "USD": "$",
        "GBP": "£",
        "EUR": "€",
    }
    if currency in symbols:
        return f"{symbols[currency]}{amount_text} ({currency})"
    if currency == "PKR":
        return f"PKR {amount_text}"
    return f"{amount_text} {currency}"


def shopify_api_base_url():
    shop_url = (os.getenv("SHOP_URL") or "").strip()
    if not shop_url:
        raise RuntimeError("SHOP_URL is not configured.")
    base_url_clean = shop_url.split("/admin")[0].rstrip("/")
    return f"{base_url_clean}/admin/api/2024-04"


async def fetch_shopify_rest_resource(session, resource_path, params=None):
    query = f"?{urlencode(params)}" if params else ""
    return await async_shopify_fetch(session, f"{resource_path}{query}")


async def fetch_shopify_paginated_rest(session, resource_path, params=None, root_key=None, max_pages=10):
    collected = []
    since_id = None
    params = dict(params or {})
    for _ in range(max_pages):
        page_params = dict(params)
        if since_id:
            page_params["since_id"] = since_id
        payload = await fetch_shopify_rest_resource(session, resource_path, page_params)
        if not payload:
            break
        rows = payload.get(root_key) if root_key else None
        if rows is None:
            rows = payload.get(resource_path.split(".", 1)[0], [])
        rows = rows or []
        collected.extend(rows)
        if len(rows) < int(page_params.get("limit", 250)):
            break
        since_id = rows[-1].get("id")
        if not since_id:
            break
    return collected


ABANDONED_CHECKOUT_DAYS = 15


def get_abandoned_created_at_min(days=ABANDONED_CHECKOUT_DAYS):
    return (datetime.now() - timedelta(days=days)).replace(microsecond=0).isoformat()


def as_dict(value):
    return value if isinstance(value, dict) else {}


def graphql_money_amount_and_currency(money_bag):
    money_bag = as_dict(money_bag)
    money = as_dict(money_bag.get("presentmentMoney")) or as_dict(money_bag.get("shopMoney"))
    return parse_money(money.get("amount"), 0), (money.get("currencyCode") or "PKR")


def graphql_checkout_address(address):
    address = as_dict(address)
    name = address.get("name") or " ".join(
        str(value).strip() for value in (address.get("firstName"), address.get("lastName")) if str(value or "").strip()
    )
    return {
        "name": name,
        "address1": address.get("address1") or "",
        "address2": address.get("address2") or "",
        "city": address.get("city") or "",
        "country": address.get("country") or "",
        "country_code": address.get("countryCodeV2") or address.get("countryCode") or "",
        "phone": address.get("phone") or "",
    }


def graphql_checkout_line_item(line_item):
    line_item = as_dict(line_item)
    unit_price, _ = graphql_money_amount_and_currency(
        line_item.get("discountedUnitPriceSet") or line_item.get("originalUnitPriceSet")
    )
    product = as_dict(line_item.get("product"))
    variant = as_dict(line_item.get("variant"))
    image = as_dict(line_item.get("image"))
    return {
        "id": line_item.get("id"),
        "title": line_item.get("title") or product.get("title") or "Product",
        "variant_title": line_item.get("variantTitle") or variant.get("title") or "",
        "quantity": line_item.get("quantity") or 0,
        "price": unit_price,
        "image_url": image.get("url") or image.get("src") or "",
        "product_id": product.get("legacyResourceId"),
        "variant_id": variant.get("legacyResourceId"),
    }


def graphql_abandoned_checkout_to_rest(node):
    node = as_dict(node)
    customer = as_dict(node.get("customer"))
    email = as_dict(customer.get("defaultEmailAddress")).get("emailAddress") or ""
    phone = as_dict(customer.get("defaultPhoneNumber")).get("phoneNumber") or ""
    default_address = graphql_checkout_address(customer.get("defaultAddress"))
    recent_orders = as_dict(customer.get("orders")).get("nodes") or []
    last_order = as_dict(recent_orders[0]) if recent_orders else {}
    previous_orders = [{
        "created_at": order.get("createdAt"),
        "phone": order.get("phone"),
        "shipping_address": graphql_checkout_address(order.get("shippingAddress")),
        "billing_address": graphql_checkout_address(order.get("billingAddress")),
    } for order in recent_orders if order]
    total_price, currency = graphql_money_amount_and_currency(node.get("totalPriceSet"))
    subtotal_price, subtotal_currency = graphql_money_amount_and_currency(
        node.get("subtotalPriceSet") or node.get("totalLineItemsPriceSet")
    )
    return {
        "id": node.get("id"),
        "token": node.get("name") or node.get("id"),
        "cart_token": node.get("defaultCursor") or "",
        "created_at": node.get("createdAt") or "",
        "updated_at": node.get("updatedAt") or "",
        "completed_at": node.get("completedAt") or "",
        "abandoned_checkout_url": node.get("abandonedCheckoutUrl") or "",
        "email": email,
        "phone": phone,
        "customer": {
            "id": customer.get("legacyResourceId"),
            "first_name": customer.get("firstName") or "",
            "last_name": customer.get("lastName") or "",
            "email": email,
            "phone": phone,
            "number_of_orders": customer.get("numberOfOrders"),
            "last_order_at": last_order.get("createdAt") or "",
            "last_order_id": last_order.get("legacyResourceId"),
            "last_order_name": last_order.get("name") or "",
            "previous_orders": previous_orders,
            "default_address": default_address,
        },
        "shipping_address": graphql_checkout_address(node.get("shippingAddress")),
        "billing_address": graphql_checkout_address(node.get("billingAddress")),
        "line_items": [
            graphql_checkout_line_item(item)
            for item in (as_dict(node.get("lineItems")).get("nodes") or [])
        ],
        "total_price": total_price,
        "subtotal_price": subtotal_price,
        "total_line_items_price": subtotal_price,
        "currency": currency or subtotal_currency or "PKR",
        "presentment_currency": currency or subtotal_currency or "PKR",
    }


def fetch_shopify_abandoned_checkouts_graphql(days=ABANDONED_CHECKOUT_DAYS):
    token = get_graphql_token()
    endpoint = get_graphql_endpoint()
    if not token or not endpoint:
        return []
    query_text = f"created_at:>={get_abandoned_created_at_min(days)}"
    query = """
    query AbandonedCheckouts($first: Int!, $after: String, $query: String) {
      abandonedCheckouts(first: $first, after: $after, query: $query, sortKey: CREATED_AT, reverse: true) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id name defaultCursor abandonedCheckoutUrl completedAt createdAt updatedAt
          customer {
            legacyResourceId firstName lastName numberOfOrders
            defaultEmailAddress { emailAddress }
            defaultPhoneNumber { phoneNumber }
            defaultAddress { name address1 address2 city country countryCodeV2 phone }
            orders(first: 10, sortKey: CREATED_AT, reverse: true) {
              nodes {
                legacyResourceId name createdAt phone
                shippingAddress { phone countryCodeV2 }
                billingAddress { phone countryCodeV2 }
              }
            }
          }
          shippingAddress { name address1 address2 city country countryCodeV2 phone }
          billingAddress { name address1 address2 city country countryCodeV2 phone }
          subtotalPriceSet { shopMoney { amount currencyCode } presentmentMoney { amount currencyCode } }
          totalLineItemsPriceSet { shopMoney { amount currencyCode } presentmentMoney { amount currencyCode } }
          totalPriceSet { shopMoney { amount currencyCode } presentmentMoney { amount currencyCode } }
          lineItems(first: 50) {
            nodes {
              id title variantTitle quantity image { url }
              discountedUnitPriceSet { shopMoney { amount currencyCode } presentmentMoney { amount currencyCode } }
              originalUnitPriceSet { shopMoney { amount currencyCode } presentmentMoney { amount currencyCode } }
              product { legacyResourceId title }
              variant { legacyResourceId title }
            }
          }
        }
      }
    }
    """
    headers = {"Content-Type": "application/json", "X-Shopify-Access-Token": token}
    rows, after = [], None
    while True:
        response = requests.post(
            endpoint,
            json={"query": query, "variables": {"first": 25, "after": after, "query": query_text}},
            headers=headers,
            timeout=30,
        )
        response.raise_for_status()
        payload = response.json()
        errors = payload.get("errors") or []
        if errors:
            raise RuntimeError("; ".join(error.get("message", "Unknown Shopify GraphQL error") for error in errors))
        connection = as_dict(as_dict(payload.get("data")).get("abandonedCheckouts"))
        rows.extend(graphql_abandoned_checkout_to_rest(node) for node in (connection.get("nodes") or []))
        page_info = as_dict(connection.get("pageInfo"))
        if not page_info.get("hasNextPage"):
            break
        next_cursor = page_info.get("endCursor")
        if not next_cursor or next_cursor == after:
            raise RuntimeError("Shopify did not return the next abandoned checkout page.")
        after = next_cursor
    return rows


def get_checkout_image_url(line_item):
    image = line_item.get("image_url") or line_item.get("image") or ""
    if isinstance(image, dict):
        return image.get("src") or image.get("url") or ""
    return image or ""


def get_checkout_shipping_total(checkout):
    shipping_lines = checkout.get("shipping_lines") or []
    if isinstance(shipping_lines, dict):
        shipping_lines = [shipping_lines]
    shipping_total = sum(parse_money(as_dict(line).get("price"), 0) for line in shipping_lines)
    if shipping_total:
        return round(shipping_total, 2)

    for key in ("shipping_price", "shipping_rate"):
        value = checkout.get(key)
        if isinstance(value, dict):
            candidate = parse_money(value.get("price"), 0)
        else:
            candidate = parse_money(value, 0)
        if candidate:
            return candidate

    total = parse_money(checkout.get("total_price"), 0)
    subtotal = parse_money(checkout.get("subtotal_price"), 0)
    if total > subtotal:
        return round(total - subtotal, 2)
    return 0.0


async def get_checkout_line_item_image(session, line_item, product_cache):
    image_src = get_checkout_image_url(line_item)
    if image_src:
        return image_src

    product_id = line_item.get("product_id")
    variant_id = line_item.get("variant_id")
    if not product_id:
        return ""

    product_id_key = str(product_id)
    if product_id_key not in product_cache:
        product_cache[product_id_key] = None
        try:
            product_data = await async_shopify_fetch(session, f"products/{product_id}.json")
            product_cache[product_id_key] = as_dict(product_data.get("product") if product_data else {})
        except Exception as error:
            print(f"Could not fetch product image for abandoned checkout item {product_id}: {error}")

    product = as_dict(product_cache.get(product_id_key))
    if not product:
        return ""

    if variant_id:
        for variant in product.get("variants", []) or []:
            variant = as_dict(variant)
            if str(variant.get("id")) == str(variant_id) and variant.get("image_id"):
                for image in product.get("images", []) or []:
                    image = as_dict(image)
                    if str(image.get("id")) == str(variant.get("image_id")):
                        return image.get("src") or ""

    return as_dict(product.get("image")).get("src") or ""


async def preload_checkout_products(session, checkouts, product_cache):
    product_ids = {
        str(item.get("product_id"))
        for checkout in checkouts
        for item in ((checkout.get("line_items") or []) if isinstance(checkout.get("line_items") or [], list) else [])
        if item.get("product_id") and not get_checkout_image_url(item)
    }

    async def load(product_id):
        try:
            product_data = await async_shopify_fetch(session, f"products/{product_id}.json")
            product_cache[product_id] = as_dict(product_data.get("product") if product_data else {})
        except Exception as error:
            product_cache[product_id] = {}
            print(f"Could not preload abandoned checkout product {product_id}: {error}")

    await asyncio.gather(*(load(product_id) for product_id in product_ids))


def build_abandoned_whatsapp_url(phone, customer_name):
    phone = "".join(ch for ch in str(phone or "") if ch.isdigit())
    if not phone:
        return ""
    text = f"Hello {customer_name or ''}, you left items in your cart. Would you like help completing your order?"
    return f"https://wa.me/{phone}?{urlencode({'text': text})}"


def load_abandoned_viewed_tokens():
    try:
        return set(json.loads(get_app_setting(ABANDONED_VIEWED_SETTING_KEY, "[]")) or [])
    except (TypeError, ValueError, json.JSONDecodeError):
        return set()


def save_abandoned_viewed_tokens(tokens):
    cleaned = sorted({str(token) for token in tokens if token})
    return set_app_setting(ABANDONED_VIEWED_SETTING_KEY, json.dumps(cleaned))


def relative_time_label(value):
    created = parse_date_for_sort(value)
    now = datetime.now(created.tzinfo) if created.tzinfo else datetime.now()
    seconds = max(int((now - created).total_seconds()), 0)
    if seconds < 60:
        return "Just now"
    if seconds < 3600:
        minutes = seconds // 60
        return f"{minutes} minute{'s' if minutes != 1 else ''} ago"
    if seconds < 86400:
        hours = seconds // 3600
        return f"{hours} hour{'s' if hours != 1 else ''} ago"
    days = seconds // 86400
    return f"{days} day{'s' if days != 1 else ''} ago"


async def fetch_shopify_abandoned_checkouts(days=ABANDONED_CHECKOUT_DAYS):
    if days == ABANDONED_CHECKOUT_DAYS and abandoned_checkout_cache["rows"] is not None and abandoned_checkout_cache["expires_at"] > time.monotonic():
        return abandoned_checkout_cache["rows"]
    try:
        rows = fetch_shopify_abandoned_checkouts_graphql(days)
        if rows:
            if days == ABANDONED_CHECKOUT_DAYS:
                abandoned_checkout_cache["rows"] = rows
                abandoned_checkout_cache["expires_at"] = time.monotonic() + 5 * 60
            return rows
    except Exception as error:
        print(f"Could not fetch abandoned checkouts through Shopify GraphQL: {error}")
    created_at_min = get_abandoned_created_at_min(days)
    seen = {}
    async with aiohttp.ClientSession() as session:
        for status in ("open", "closed"):
            rows = await fetch_shopify_paginated_rest(
                session,
                "checkouts.json",
                {
                    "limit": 250,
                    "created_at_min": created_at_min,
                    "status": status,
                },
                "checkouts",
            )
            for row in rows:
                row = as_dict(row)
                seen[str(row.get("id") or row.get("token") or row.get("cart_token"))] = row
    rows = list(seen.values())
    if days == ABANDONED_CHECKOUT_DAYS:
        abandoned_checkout_cache["rows"] = rows
        abandoned_checkout_cache["expires_at"] = time.monotonic() + 5 * 60
    return rows


async def fetch_recent_shopify_orders_for_recovery(days=30):
    async with aiohttp.ClientSession() as session:
        return await fetch_shopify_paginated_rest(
            session,
            "orders.json",
            {
                "limit": 250,
                "status": "any",
                "created_at_min": get_abandoned_created_at_min(days),
                "fields": "id,name,created_at,email,phone,total_price,customer,shipping_address,billing_address,checkout_token,cart_token",
            },
            "orders",
        )


def build_order_recovery_indexes(orders):
    by_checkout_token = {}
    by_cart_token = {}
    by_email = {}
    by_phone = {}

    for order in orders or []:
        customer = order.get("customer") or {}
        checkout_token = normalize_customer_lookup_value(order.get("checkout_token"))
        cart_token = normalize_customer_lookup_value(order.get("cart_token"))
        email = normalize_customer_lookup_value(order.get("email") or customer.get("email"))
        phone = normalize_customer_phone(order.get("phone") or customer.get("phone"))
        if checkout_token:
            by_checkout_token.setdefault(checkout_token, []).append(order)
        if cart_token:
            by_cart_token.setdefault(cart_token, []).append(order)
        if email:
            by_email.setdefault(email, []).append(order)
        if phone:
            by_phone.setdefault(phone, []).append(order)

    return {
        "checkout_token": by_checkout_token,
        "cart_token": by_cart_token,
        "email": by_email,
        "phone": by_phone,
    }


def find_recovered_order(checkout, indexes):
    checkout_created_at = parse_date_timestamp(checkout.get("created_at"))
    customer = checkout.get("customer") or {}
    token = normalize_customer_lookup_value(checkout.get("token"))
    cart_token = normalize_customer_lookup_value(checkout.get("cart_token"))
    email = normalize_customer_lookup_value(checkout.get("email") or customer.get("email"))
    phone = normalize_customer_phone(checkout.get("phone") or customer.get("phone"))
    candidates = []

    for key, index in (
        (token, indexes.get("checkout_token", {})),
        (cart_token, indexes.get("cart_token", {})),
        (email, indexes.get("email", {})),
        (phone, indexes.get("phone", {})),
    ):
        if key:
            candidates.extend(index.get(key, []))

    unique_candidates = {str(order.get("id")): order for order in candidates if order.get("id")}.values()
    dated_candidates = [
        order for order in unique_candidates
        if parse_date_timestamp(order.get("created_at")) >= checkout_created_at
    ]
    if not dated_candidates:
        return None
    return sorted(dated_candidates, key=lambda order: parse_date_timestamp(order.get("created_at")))[0]


def build_abandoned_checkout_customer_counts(recovery_orders):
    counts = {}
    for order in recovery_orders or []:
        customer = order.get("customer") or {}
        customer_id = str(customer.get("id") or "").strip()
        email = normalize_customer_lookup_value(order.get("email") or customer.get("email"))
        phone = normalize_customer_phone(order.get("phone") or customer.get("phone"))
        for key in (f"id:{customer_id}" if customer_id else "", f"email:{email}" if email else "", f"phone:{phone}" if phone else ""):
            if key:
                counts[key] = counts.get(key, 0) + 1
    return counts


def get_checkout_customer_total_orders(checkout, fallback_counts):
    customer = checkout.get("customer") or {}
    for field in ("orders_count", "order_count", "number_of_orders"):
        if customer.get(field) is not None:
            try:
                return int(customer.get(field) or 0)
            except (TypeError, ValueError):
                pass

    customer_id = str(customer.get("id") or "").strip()
    email = normalize_customer_lookup_value(checkout.get("email") or customer.get("email"))
    phone = normalize_customer_phone(checkout.get("phone") or customer.get("phone"))
    for key in (f"id:{customer_id}" if customer_id else "", f"email:{email}" if email else "", f"phone:{phone}" if phone else ""):
        if key and key in fallback_counts:
            return fallback_counts[key]
    return 0


def shopify_order_admin_link(order_id):
    if not order_id:
        return ""
    return f"https://admin.shopify.com/store/alkaramat/orders/{order_id}"


def shopify_customer_orders_admin_link(customer_id):
    customer_id = str(customer_id or "").strip()
    if not customer_id:
        return ""
    query = quote(f'customer_id:"{customer_id}"', safe="")
    return f"https://admin.shopify.com/store/alkaramat/orders?query={query}"


def abandoned_checkout_phone(checkout, country_code, orders_by_customer, orders_by_email):
    shipping = as_dict(checkout.get("shipping_address"))
    billing = as_dict(checkout.get("billing_address"))
    customer = as_dict(checkout.get("customer"))
    for candidate in get_customer_phone_candidates(checkout, shipping, billing, customer):
        if normalize_customer_phone(candidate):
            return format_customer_phone(candidate, country_code), False

    customer_id = str(customer.get("id") or "")
    if customer_id:
        recent_orders = orders_by_customer.get(customer_id, [])
    else:
        email = normalize_customer_lookup_value(checkout.get("email") or customer.get("email"))
        recent_orders = orders_by_email.get(email, [])
        if len({as_dict(row.get("customer")).get("id") for row in recent_orders} - {None}) > 1:
            return "", False

    checkout_time = parse_date_timestamp(checkout.get("created_at"))
    orders = sorted(
        [*customer.get("previous_orders", []), *recent_orders],
        key=lambda order: parse_date_timestamp(order.get("created_at")),
        reverse=True,
    )
    for order in orders:
        order_time = parse_date_timestamp(order.get("created_at"))
        if not order_time or order_time > checkout_time:
            continue
        shipping = as_dict(order.get("shipping_address"))
        billing = as_dict(order.get("billing_address"))
        order_country = shipping.get("country_code") or billing.get("country_code") or country_code
        for candidate in (order.get("phone"), shipping.get("phone"), billing.get("phone")):
            if normalize_customer_phone(candidate):
                return format_customer_phone(candidate, order_country), True
    return "", False


async def build_abandoned_checkouts_data(days=ABANDONED_CHECKOUT_DAYS):
    checkouts, recovery_orders = await asyncio.gather(
        fetch_shopify_abandoned_checkouts(days),
        fetch_recent_shopify_orders_for_recovery(max(days, 30)),
    )
    recovery_indexes = build_order_recovery_indexes(recovery_orders)
    fallback_counts = build_abandoned_checkout_customer_counts(recovery_orders)
    orders_by_customer = {}
    for order in recovery_orders:
        customer_id = str(as_dict(order.get("customer")).get("id") or "")
        if customer_id:
            orders_by_customer.setdefault(customer_id, []).append(order)
    viewed_tokens = load_abandoned_viewed_tokens()
    today = datetime.now().date()
    rows = []
    product_cache = {}

    async with aiohttp.ClientSession() as session:
        await preload_checkout_products(session, checkouts, product_cache)
        for checkout in checkouts:
            checkout = as_dict(checkout)
            customer = as_dict(checkout.get("customer"))
            shipping = as_dict(checkout.get("shipping_address"))
            billing = as_dict(checkout.get("billing_address"))
            recovered_order = find_recovered_order(checkout, recovery_indexes)
            completed_at = checkout.get("completed_at")
            is_recovered = bool(completed_at or recovered_order)
            customer_name = (
                shipping.get("name")
                or billing.get("name")
                or " ".join(part for part in [customer.get("first_name"), customer.get("last_name")] if part)
                or checkout.get("email")
                or checkout.get("phone")
                or "No customer"
            )
            checkout_line_items = checkout.get("line_items", []) or []
            if isinstance(checkout_line_items, dict):
                checkout_line_items = [checkout_line_items]
            items = []
            for line_item in checkout_line_items:
                line_item = as_dict(line_item)
                quantity = parse_int(line_item.get("quantity"), 0)
                unit_price = parse_money(line_item.get("price", 0))
                title = line_item.get("title") or line_item.get("name") or "Product"
                variant_title = line_item.get("variant_title") or ""
                items.append(
                    {
                        "title": f"{title} - {variant_title}" if variant_title and variant_title != "Default Title" else title,
                        "quantity": quantity,
                        "unit_price": unit_price,
                        "line_total": round(unit_price * quantity, 2),
                        "image": await get_checkout_line_item_image(session, line_item, product_cache),
                    }
                )

            created_at = checkout.get("created_at", "")
            country = shipping.get("country") or billing.get("country") or ""
            country_code = normalize_country_code(shipping.get("country_code") or billing.get("country_code") or checkout.get("buyer_accepts_sms_marketing_country") or infer_country_code(country))
            customer_phone, phone_from_order = abandoned_checkout_phone(
                checkout, country_code, orders_by_customer, recovery_indexes["email"],
            )
            currency = checkout.get("presentment_currency") or checkout.get("currency") or "PKR"
            total_price = parse_money(checkout.get("total_price", 0))
            subtotal_price = parse_money(checkout.get("subtotal_price", checkout.get("total_line_items_price", total_price)))
            shipping_total = get_checkout_shipping_total(checkout)
            for item in items:
                item["display_line_total"] = format_currency_amount(item.get("line_total"), currency)
                item["display_unit_price"] = format_currency_amount(item.get("unit_price"), currency)
            rows.append(
                {
                    "id": checkout.get("id"),
                    "token": checkout.get("token") or checkout.get("cart_token") or checkout.get("id"),
                    "created_at": created_at,
                    "customer_name": customer_name,
                    "customer_email": checkout.get("email") or customer.get("email") or "",
                    "customer_phone": customer_phone,
                    "phone_from_order": phone_from_order,
                    "customer_city": shipping.get("city") or billing.get("city") or "",
                    "customer_country": country,
                    "customer_country_code": country_code,
                    "customer_address": " ".join(part for part in [shipping.get("address1") or billing.get("address1") or "", shipping.get("address2") or billing.get("address2") or ""] if part),
                    "customer_orders_count": get_checkout_customer_total_orders(checkout, fallback_counts),
                    "customer_orders_link": shopify_customer_orders_admin_link(customer.get("id")),
                    "customer_last_order_at": customer.get("last_order_at") or "",
                    "customer_last_order_date": str(customer.get("last_order_at") or "")[:10],
                    "customer_last_order_age": relative_time_label(customer.get("last_order_at")) if customer.get("last_order_at") else "",
                    "total_price": total_price,
                    "subtotal_price": subtotal_price,
                    "shipping_charges": shipping_total,
                    "currency": currency,
                    "display_total": format_currency_amount(total_price, currency),
                    "display_subtotal": format_currency_amount(subtotal_price, currency),
                    "display_shipping": format_currency_amount(shipping_total, currency),
                    "viewed": str(checkout.get("token") or checkout.get("cart_token") or checkout.get("id")) in viewed_tokens,
                    "abandoned_checkout_url": checkout.get("abandoned_checkout_url") or "",
                    "recovered": is_recovered,
                    "recovered_order_name": (recovered_order or {}).get("name", ""),
                    "recovered_order_link": shopify_order_admin_link((recovered_order or {}).get("id")),
                    "completed_at": completed_at or (recovered_order or {}).get("created_at", ""),
                    "items": items,
                    "created_date": str(created_at or "")[:10],
                    "relative_age": relative_time_label(checkout.get("updated_at") or created_at),
                    "whatsapp_url": build_abandoned_whatsapp_url(customer_phone, customer_name),
                    "is_today": parse_date_for_sort(created_at).date() == today,
                }
            )

    rows = sorted(rows, key=lambda row: parse_date_timestamp(row.get("created_at")), reverse=True)
    summary = {
        "last_15_days": len(rows),
        "today": sum(1 for row in rows if row.get("is_today")),
        "recovered": sum(1 for row in rows if row.get("recovered")),
        "open": sum(1 for row in rows if not row.get("recovered")),
        "viewed": sum(1 for row in rows if row.get("viewed")),
        "not_viewed": sum(1 for row in rows if not row.get("viewed")),
        "value": round(sum(parse_money(row.get("total_price", 0)) for row in rows), 2),
    }
    return rows, summary


async def build_abandoned_checkouts_summary(days=ABANDONED_CHECKOUT_DAYS):
    checkouts = await fetch_shopify_abandoned_checkouts(days)
    viewed_tokens = load_abandoned_viewed_tokens()
    today = datetime.now().date()
    unviewed = [
        checkout for checkout in checkouts
        if str(checkout.get("token") or checkout.get("cart_token") or checkout.get("id")) not in viewed_tokens
    ]
    newest_unviewed = max(unviewed, key=lambda row: parse_date_timestamp(row.get("updated_at") or row.get("created_at")), default=None)
    return {
        "last_15_days": len(checkouts),
        "today": sum(1 for checkout in checkouts if parse_date_for_sort(checkout.get("created_at")).date() == today),
        "recovered": sum(1 for checkout in checkouts if checkout.get("completed_at")),
        "open": sum(1 for checkout in checkouts if not checkout.get("completed_at")),
        "viewed": len(checkouts) - len(unviewed),
        "not_viewed": len(unviewed),
        "newest_unviewed_age": relative_time_label(newest_unviewed.get("updated_at") or newest_unviewed.get("created_at")) if newest_unviewed else "",
        "value": round(sum(parse_money(checkout.get("total_price", 0)) for checkout in checkouts), 2),
    }


def get_abandoned_summary_safe():
    try:
        return asyncio.run(build_abandoned_checkouts_summary())
    except Exception as error:
        print(f"Could not fetch abandoned checkouts: {error}")
        return {"last_15_days": 0, "today": 0, "recovered": 0, "open": 0, "viewed": 0, "not_viewed": 0, "value": 0.0, "error": str(error)}


def is_lahore_city(city):
    normalized = (city or "").strip().lower()
    return "lahore" in normalized or "lhr" in normalized


def is_delivered_status(status):
    normalized = (status or "").strip().upper()
    return normalized == "DELIVERED" or normalized.startswith("DELIVERED ")


def normalize_status_bucket(status):
    raw = (status or "Un-Booked").strip()
    upper = raw.upper()
    upper = re.sub(r"^SHIPMENT(?:\s*[-–—:]\s*|\s+)(?=\S)", "", upper).strip()
    if "PARTIALLY DELIVERED" in upper:
        return "Partially Delivered"
    if upper == "RETURNED" or any(marker in upper for marker in (
        "RETURNED TO SHIPPER", "DELIVERED TO SHIPPER", "RETURN DELIVERED",
        "RETURNED TO SENDER", "RETURN COMPLETED", "RTO DELIVERED",
    )):
        return "RETURNED TO SHIPPER"
    if "BEING RETURN" in upper or "OUT FOR RETURN" in upper or "RETURN SUBMISSION" in upper:
        return "Being Return"
    if any(marker in upper for marker in ("UNDELIVERED", "DELIVERY UNSUCCESSFUL", "DELIVERY FAILED", "REASON VALIDATION")):
        return "Undelivered"
    if "OUT FOR DELIVERY" in upper:
        return "Out For Delivery"
    if is_delivered_status(upper):
        return "Delivered"
    if "PICKED FROM SHIPPER" in upper or "RIDER PICKED" in upper or "PICKED UP" in upper:
        return "Picked From Shipper"
    if "ARRIVED AT ORIGIN" in upper:
        return "Arrived At Origin"
    if "ARRIVED AT TCS FACILITY" in upper:
        return "Arrived at TCS Facility"
    if "IN TRANSIT" in upper:
        return "Delivery In Transit"
    if upper == "BOOKED" or "CONSIGNMENT BOOKED" in upper:
        return "Booked"
    if upper in {"UN-BOOKED", "UNBOOKED"}:
        return "Un-Booked"
    return raw


def is_pending_line_item_status(status):
    normalized = normalize_status_bucket(status)
    return normalized in {"Booked", "Un-Booked"}


def is_need_attention_status(status):
    upper = str(status or "").strip().upper()
    normalized = normalize_status_bucket(status)
    attention_keywords = (
        "UNDELIVERED",
        "DELIVERY UNSUCCESSFUL",
        "DELIVERY FAILED",
        "CONTACTING CONSIGNEE",
        "CONSIGNEE REFUSED",
        "CUSTOMER REFUSED",
        "SHIPPER ADVISE REQUESTED",
        "SHIPPER ADVICE REQUESTED",
        "REASON VALIDATION REQUIRED",
        "ADDRESS CLOSED",
        "MOVED TO ORIGIN BRANCH",
        "RETURN SUBMITTED",
        "RETURN SUBMISSION",
        "BEING RETURN",
        "OUT FOR RETURN",
    )
    return normalized in {"Undelivered", "Being Return"} or any(
        keyword in upper for keyword in attention_keywords
    )


def aggregate_order_status(line_items):
    """Derive one order badge from every active line-item shipment."""
    if not line_items:
        return "Un-Booked"

    normalized_statuses = [normalize_status_bucket(item.get("status")) for item in line_items]
    unique_statuses = set(normalized_statuses)

    if any(status == "RETURNED TO SHIPPER" for status in normalized_statuses):
        return "RETURNED TO SHIPPER"
    if any(status == "Being Return" for status in normalized_statuses):
        return "Being Return"
    if any(status == "Undelivered" for status in normalized_statuses):
        return "Undelivered"
    if any(is_need_attention_status(item.get("status")) for item in line_items):
        return "Need Attention"
    if len(unique_statuses) > 1:
        return "Mixed Status"
    return normalized_statuses[0] if normalized_statuses else "Un-Booked"


RETURN_COURIER_MARKERS = (
    "RETURN SUBMITTED", "RETURN SUBMISSION", "RETURN TO SHIPPER", "RETURNED TO SHIPPER",
    "RETURN TO SENDER", "RETURNED TO SENDER", "RETURN TO ORIGIN", "RETURN - CONFIRM",
    "RETURN CONFIRM", "RETURN - IN TRANSIT", "RETURN - ARRIVED AT ORIGIN",
    "RETURN - DELIVERED TO SHIPPER", "RETURN DELIVERED TO SHIPPER", "OUT FOR RETURN",
    "BEING RETURN", "ASSIGNED TO COURIER FOR RETURN", "RETURN COMPLETED", "RETURN DELIVERED",
    "RTO COMPLETED", "RTO DELIVERED",
)
COMPLETED_RETURN_COURIER_MARKERS = (
    "RETURN SUBMITTED", "RETURN SUBMISSION", "RETURN TO SHIPPER", "RETURNED TO SHIPPER",
    "RETURN TO SENDER", "RETURNED TO SENDER", "RETURN - DELIVERED TO SHIPPER",
    "RETURN DELIVERED TO SHIPPER", "RETURN COMPLETED", "RETURN DELIVERED",
    "RTO COMPLETED", "RTO DELIVERED",
)
FAILED_DELIVERY_MARKERS = (
    "UNDELIVERED", "DELIVERY UNSUCCESSFUL", "DELIVERY FAILED", "DELIVERY ATTEMPT",
    "ATTEMPT TO DELIVER", "CONSIGNEE REFUSED", "CUSTOMER REFUSED", "ADDRESS CLOSED",
    "SHIPPER ADVISE REQUESTED", "SHIPPER ADVICE REQUESTED", "REASON VALIDATION REQUIRED",
    "CALL NOT ATTENDED", "UNTRACEABLE",
)
DISPATCH_COURIER_MARKERS = (
    "ARRIVED AT TCS FACILITY", "PICKED UP",
    "PICKED FROM SHIPPER", "RIDER PICKED", "ARRIVED AT ORIGIN", "IN TRANSIT",
    "OUT FOR DELIVERY", "DELIVERY UNSUCCESSFUL", "DELIVERY FAILED", "DELIVERED",
    "RETURN - CONFIRM", "RETURN - IN TRANSIT", "RETURN - ARRIVED AT ORIGIN",
)
DELIVERY_CONTACT_OUTCOMES = (
    "WhatsApp - Awaiting Reply", "WhatsApp - Customer Interested / Fake Status",
    "WhatsApp - Cancelled", "Call - No Response", "Call - Customer Interested / Fake Status",
    "Call - Cancelled",
)


def status_contains_any(statuses, markers):
    combined = " | ".join(clean_tracking_status_label(value).upper() for value in statuses or [] if value)
    return any(marker in combined for marker in markers)


def dated_order_tag_date(tags, label):
    pattern = re.compile(rf"^{re.escape(label)}\s*\((\d{{4}}-\d{{2}}-\d{{2}})\)$", re.I)
    for tag in tags or []:
        match = pattern.match(str(tag or "").strip())
        if match:
            return match.group(1)
    return ""


def is_return_resolved_order(order):
    tags = (order or {}).get("tags") or []
    return bool(dated_order_tag_date(tags, "Return Received") or dated_order_tag_date(tags, "Claim Received"))


def parse_followup_date(value):
    parsed = parse_date_for_sort(value)
    return None if parsed == datetime.min else parsed.date()


def apply_followup_timeline_dates(item, history):
    """Keep the first dispatch and return scans needed for follow-up age labels."""
    dated_events = []
    for event in history or []:
        event_date = parse_followup_date((event or {}).get("TransactionDate"))
        status = clean_tracking_status_label((event or {}).get("ProcessDescForPortal") or (event or {}).get("ProcessDesc"))
        if event_date and status:
            dated_events.append((event_date, status))
    dispatch_dates = [event_date for event_date, status in dated_events if status_contains_any([status], DISPATCH_COURIER_MARKERS)]
    return_dates = [event_date for event_date, status in dated_events if status_contains_any([status], RETURN_COURIER_MARKERS)]
    if dispatch_dates:
        item["dispatched_at"] = min(dispatch_dates).isoformat()
    if return_dates:
        item["return_marked_at"] = min(return_dates).isoformat()


def build_undelivered_order_view(orders):
    """Classify only failed-delivery and return-journey orders for follow-up."""
    today = datetime.now().date()
    rows = []
    seen = set()
    for source_order in orders or []:
        order_key = str(source_order.get("id") or source_order.get("order_id") or "")
        if not order_key or order_key in seen or is_return_resolved_order(source_order):
            continue
        statuses = [source_order.get("status")] + [item.get("status") for item in source_order.get("line_items") or []]
        has_failed = status_contains_any(statuses, FAILED_DELIVERY_MARKERS)
        has_return = status_contains_any(statuses, RETURN_COURIER_MARKERS)
        if not (has_failed or has_return):
            continue
        completed_return = status_contains_any(statuses, COMPLETED_RETURN_COURIER_MARKERS)
        order = dict(source_order)
        items = [dict(item) for item in source_order.get("line_items") or []]
        order["line_items"] = items
        dispatch_date = dated_order_tag_date(order.get("tags"), "Dispatched")
        dispatch_candidates = [parse_followup_date(item.get("dispatched_at")) for item in items]
        dispatch_candidates = [value for value in dispatch_candidates if value]
        dispatched_on = parse_followup_date(dispatch_date) or (min(dispatch_candidates) if dispatch_candidates else None)
        created_on = parse_followup_date(order.get("created_at")) or today
        dispatched_on = dispatched_on or created_on
        return_candidates = [parse_followup_date(item.get("return_marked_at")) for item in items]
        return_candidates = [value for value in return_candidates if value]
        return_on = min(return_candidates) if return_candidates else None
        order.update({
            "order_age_days": max((today - created_on).days, 0),
            "dispatch_age_days": max((today - dispatched_on).days, 0),
            "dispatch_date": dispatched_on.isoformat(),
            "return_marked_date": return_on.isoformat() if return_on else "",
            "return_marked_days": max((today - return_on).days, 0) if return_on else None,
            "needs_attention": True,
            "followup_section": "return_missed" if completed_return else ("to_be_returned" if has_return else "to_be_contacted"),
        })
        rows.append(order)
        seen.add(order_key)
    return sorted(rows, key=lambda row: parse_date_timestamp(row.get("created_at")), reverse=True)


def build_delivery_followup_sections(orders):
    orders = list(orders or [])
    return [
        {"key": "to_be_contacted", "title": "To Be Contacted", "description": "Failed deliveries and all return journeys requiring customer follow-up.", "orders": orders},
        {"key": "to_be_returned", "title": "To Be Returned", "description": "Returns currently moving back through the courier network.", "orders": [order for order in orders if order.get("followup_section") == "to_be_returned"]},
        {"key": "return_missed", "title": "Return Missed", "description": "Completed courier returns without a dated return or claim receipt.", "orders": [order for order in orders if order.get("followup_section") == "return_missed"], "return_marked_count": sum(1 for order in orders if order.get("followup_section") == "return_missed" and order.get("return_marked_date"))},
    ]


def build_delivery_followup_preview(order):
    order = order or {}
    items = order.get("line_items") or []
    customer = order.get("customer_details") or {}
    return {
        "order_id": order.get("order_id") or "",
        "created_at": str(order.get("created_at") or "")[:10],
        "total_price": parse_money(order.get("total_price"), 0),
        "financial_status": order.get("financial_status") or "",
        "customer": {"name": customer.get("name") or "Customer", "phone": customer.get("phone") or "", "city": customer.get("city") or "", "address": customer.get("address") or ""},
        "items": [{"title": item.get("product_title") or "Product", "image": item.get("image_src") or "", "quantity": int(item.get("quantity") or 0), "status": item.get("status") or "Awaiting courier update", "tracking_number": "" if str(item.get("tracking_number") or "").strip() in {"", "N/A"} else str(item.get("tracking_number"))} for item in items],
    }


def get_delivery_followup_summary(orders=None):
    rows = build_undelivered_order_view(order_details if orders is None else orders)
    contacts = load_delivery_followup_contacts([order.get("id") for order in rows])
    return {"needs_attention": len(rows), "needs_contact": sum(1 for order in rows if not contacts.get(str(order.get("id"))))}


def employee_portal_is_authenticated():
    return admin_portal_is_authenticated() or valid_employee_session(session.get(EMPLOYEE_PORTAL_SESSION_KEY))


def admin_portal_is_authenticated():
    return bool(session.get(ADMIN_PORTAL_SESSION_KEY))


@app.before_request
def enforce_dashboard_access():
    return enforce_portal_access(admin_portal_is_authenticated, employee_portal_is_authenticated, AABROO_PORTAL_SESSION_KEY)


@app.after_request
def protect_portal_responses(response):
    if request.endpoint and request.endpoint != "static":
        response.headers["Cache-Control"] = "private, no-store"
    return response


def _admin_passkey_descriptors(passkeys):
    return [
        PublicKeyCredentialDescriptor(id=bytes(passkey["credential_id"]))
        for passkey in passkeys
    ]


def employee_portal_safe_next_url(candidate):
    if isinstance(candidate, str) and candidate.startswith("/employee_portal") and urlparse(candidate).path in {
        "/employee_portal", "/employee_portal/scanner", "/employee_portal/orders", "/employee_portal/load-sheets", "/employee_portal/work"
    } and candidate.startswith("/employee_portal") and "\\" not in candidate:
        return candidate
    return url_for("employee_portal")


def product_cost_key(product_id=None, variant_id=None, title=""):
    if variant_id:
        return f"variant:{variant_id}"
    if product_id:
        return f"product:{product_id}"
    return f"title:{str(title or '').strip().lower()}"


def load_product_cost_overrides():
    raw = get_app_setting(PRODUCT_COSTS_SETTING_KEY, "{}")
    try:
        data = json.loads(raw or "{}")
        return data if isinstance(data, dict) else {}
    except (TypeError, ValueError):
        return {}


def save_product_cost_overrides(overrides):
    return set_app_setting(PRODUCT_COSTS_SETTING_KEY, json.dumps(overrides or {}))


def get_cost_override_for_item(overrides, product_id=None, variant_id=None, title=""):
    value = find_cost_override_for_item(overrides, product_id=product_id, variant_id=variant_id, title=title)
    return value if value is not None else 0.0


def find_cost_override_for_item(overrides, product_id=None, variant_id=None, title=""):
    for key in (
        product_cost_key(product_id=product_id, variant_id=variant_id, title=title),
        product_cost_key(product_id=product_id, title=title),
        product_cost_key(title=title),
    ):
        entry = overrides.get(key)
        if isinstance(entry, dict):
            return parse_money(entry.get("cost", 0))
    return None


def shopify_inventory_item_costs(inventory_item_ids):
    """Fetch Shopify's Cost per item values in one Admin GraphQL request."""
    numeric_ids = list(dict.fromkeys(
        str(value).split("/")[-1] for value in inventory_item_ids or [] if str(value or "").strip()
    ))
    if not numeric_ids:
        return {}
    endpoint, token = get_graphql_endpoint(), get_graphql_token()
    if not endpoint or not token:
        return {}
    query = """
      query InventoryItemCosts($ids: [ID!]!) {
        nodes(ids: $ids) {
          ... on InventoryItem { id unitCost { amount currencyCode } }
        }
      }
    """
    costs = {}
    for offset in range(0, len(numeric_ids), 250):
        batch = numeric_ids[offset:offset + 250]
        response = requests.post(
            endpoint,
            json={"query": query, "variables": {"ids": [f"gid://shopify/InventoryItem/{value}" for value in batch]}},
            headers={"X-Shopify-Access-Token": token, "Content-Type": "application/json"},
            timeout=45,
        )
        response.raise_for_status()
        payload = response.json()
        if payload.get("errors"):
            raise RuntimeError(payload["errors"][0].get("message") or "Shopify cost query failed")
        for node in (payload.get("data") or {}).get("nodes") or []:
            if not isinstance(node, dict) or not node.get("id"):
                continue
            costs[str(node["id"]).split("/")[-1]] = parse_money((node.get("unitCost") or {}).get("amount"), 0)
    return costs


def shopify_inventory_item_costs_legacy(inventory_item_ids):
    """Compatibility fallback for the store's existing private Admin token."""
    numeric_ids = list(dict.fromkeys(
        str(value).split("/")[-1] for value in inventory_item_ids or [] if str(value or "").strip()
    ))
    costs = {}
    for offset in range(0, len(numeric_ids), 100):
        rows = shopify.InventoryItem.find(ids=",".join(numeric_ids[offset:offset + 100]))
        try:
            rows = list(rows or [])
        except TypeError:
            rows = [rows] if rows else []
        for row in rows:
            item_id = str(getattr(row, "id", "") or "")
            if item_id:
                costs[item_id] = parse_money(getattr(row, "cost", 0), 0)
    return costs


def update_shopify_inventory_item_cost(inventory_item_id, cost):
    endpoint, token = get_graphql_endpoint(), get_graphql_token()
    if not endpoint or not token:
        raise RuntimeError("Shopify Admin API is not connected")
    numeric_id = str(inventory_item_id or "").split("/")[-1]
    mutation = """
      mutation UpdateInventoryItemCost($id: ID!, $input: InventoryItemInput!) {
        inventoryItemUpdate(id: $id, input: $input) {
          inventoryItem { id unitCost { amount } }
          userErrors { field message }
        }
      }
    """
    response = requests.post(
        endpoint,
        json={"query": mutation, "variables": {
            "id": f"gid://shopify/InventoryItem/{numeric_id}", "input": {"cost": parse_money(cost, 0)},
        }},
        headers={"X-Shopify-Access-Token": token, "Content-Type": "application/json"},
        timeout=30,
    )
    response.raise_for_status()
    payload = response.json()
    if payload.get("errors"):
        raise RuntimeError(payload["errors"][0].get("message") or "Shopify cost update failed")
    result = (payload.get("data") or {}).get("inventoryItemUpdate") or {}
    errors = result.get("userErrors") or []
    if errors:
        raise RuntimeError(errors[0].get("message") or "Shopify rejected the cost update")
    return parse_money(((result.get("inventoryItem") or {}).get("unitCost") or {}).get("amount"), cost)


def set_cost_override(overrides, product_id=None, variant_id=None, title="", price=0, cost=0):
    key = product_cost_key(product_id=product_id, variant_id=variant_id, title=title)
    overrides[key] = {
        "product_id": str(product_id or ""),
        "variant_id": str(variant_id or ""),
        "title": title,
        "price": parse_money(price),
        "cost": parse_money(cost),
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }
    return overrides

# NOTE: Global semaphore removed to fix "different event loop" error.
# It is now handled dynamically inside 'limited_request'.

# PostEx Token
POSTEX_TOKEN = "M2E4Y2QyZTJiMjM0NGNjNGI4Y2E1YWYzNDY3MjE1ODY6MjFiOTFkNjVmZTNlNDMyNWI3MzNkYTU4NTM1OTQ3NmU="
POSTEX_BASE_URL = "https://api.postex.pk/services/integration/api"

POSTEX_ADDRESS_CODE = None


# --- RATE LIMIT DEFENDER (Sync) ---
def shopify_api_retry(func):
    """
    Decorator to handle Shopify 429 Too Many Requests errors
    for SYNCHRONOUS library calls.
    """

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        retries = 3
        while retries > 0:
            try:
                return func(*args, **kwargs)
            except Exception as e:
                error_msg = str(e).lower()
                # Check for rate limit indicators in the error message
                if "429" in error_msg or "too many requests" in error_msg:
                    print(f"⚠️ Shopify Rate Limit Hit (Sync). Sleeping 2s... (Retries left: {retries})")
                    time.sleep(2 + random.uniform(0, 1))  # Add jitter
                    retries -= 1
                else:
                    raise e
        return func(*args, **kwargs)

    return wrapper


# --- Shopify Fulfillment Helper (Fixed for API 2025-01 & Rate Limits) ---
@shopify_api_retry
def fulfill_order_sync(order_id, tracking_number):
    try:
        # 1. Find Fulfillment Order
        fulfillment_orders = shopify.FulfillmentOrders.find(order_id=order_id)
        target_fo = next((fo for fo in fulfillment_orders if fo.status == 'open'), None)

        if not target_fo:
            print(f"Skipping fulfillment for {order_id}: No open fulfillment order.")
            return False

        # 2. Construct Payload
        payload = {
            "fulfillment": {
                "message": "Fulfilled via PostEx Integration",
                "notify_customer": True,
                "tracking_info": {
                    "number": tracking_number,
                    "url": f"https://postex.pk/tracking?cn={tracking_number}",
                    "company": "PostEx"
                },
                "line_items_by_fulfillment_order": [
                    {
                        "fulfillment_order_id": target_fo.id
                    }
                ]
            }
        }

        # 3. Request Settings
        url = "/admin/api/2025-01/fulfillments.json"
        headers = {"Content-Type": "application/json"}

        # 4. SEND REQUEST
        response = shopify.ShopifyResource.connection.post(
            url,
            data=json.dumps(payload).encode('utf-8'),
            headers=headers
        )

        # 5. Check Success
        if response.code == 201:
            print(f"SUCCESS: Order {order_id} fulfilled. Tracking: {tracking_number}")
            return True
        else:
            print(f"FAILURE: Shopify returned code {response.code} for {order_id}.")
            return False

    except Exception as e:
        print(f"Shopify Fulfillment Error for {order_id}: {e}")
        if hasattr(e, 'response') and e.response:
            print(f"Response Body: {e.response.body}")
        if "429" in str(e):
            raise e
        return False


@shopify_api_retry
def fulfill_selected_items_with_trax(order_id, tracking_number, selected_items):
    """Fulfil only the booked Shopify quantities and attach the public Al Karamat tracker."""
    requested = {
        str(item.get("line_item_id")): int(item.get("quantity") or 0)
        for item in selected_items or [] if item.get("line_item_id") and int(item.get("quantity") or 0) > 0
    }
    if not requested:
        return False, "No Shopify line items were selected"
    groups = []
    allocated = {key: 0 for key in requested}
    try:
        for fulfillment_order in shopify.FulfillmentOrders.find(order_id=order_id):
            if str(getattr(fulfillment_order, "status", "")).lower() not in {"open", "in_progress", "scheduled"}:
                continue
            rows = []
            for fulfillment_line in getattr(fulfillment_order, "line_items", []) or []:
                line_item_id = str(getattr(fulfillment_line, "line_item_id", ""))
                remaining = int(getattr(fulfillment_line, "remaining_quantity", None) or getattr(fulfillment_line, "quantity", 0) or 0)
                needed = requested.get(line_item_id, 0) - allocated.get(line_item_id, 0)
                quantity = min(remaining, max(needed, 0))
                if quantity:
                    rows.append({"id": fulfillment_line.id, "quantity": quantity})
                    allocated[line_item_id] += quantity
            if rows:
                groups.append({"fulfillment_order_id": fulfillment_order.id, "fulfillment_order_line_items": rows})
        missing = [key for key, quantity in requested.items() if allocated.get(key, 0) != quantity]
        if missing:
            return False, "Selected quantities are no longer available for fulfillment"
        payload = {"fulfillment": {
            "message": "Booked with Trax through DigiDokaan",
            "notify_customer": True,
            "tracking_info": {
                "number": tracking_number,
                "url": f"https://track.alkaramat.com/{quote(str(tracking_number), safe='')}",
                "company": "Trax",
            },
            "line_items_by_fulfillment_order": groups,
        }}
        response = shopify.ShopifyResource.connection.post(
            "/admin/api/2025-01/fulfillments.json",
            data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"},
        )
        if response.code == 201:
            return True, ""
        return False, f"Shopify returned {response.code}"
    except Exception as error:
        if "429" in str(error):
            raise
        return False, str(error)


async def get_pickup_address_code():
    global POSTEX_ADDRESS_CODE
    if POSTEX_ADDRESS_CODE:
        return POSTEX_ADDRESS_CODE

    url = f"{POSTEX_BASE_URL}/order/v1/get-merchant-address"
    headers = {'token': POSTEX_TOKEN}

    async with aiohttp.ClientSession() as session:
        try:
            async with session.get(url, headers=headers) as response:
                if response.status == 200:
                    data = await response.json()
                    if data.get('dist') and len(data['dist']) > 0:
                        POSTEX_ADDRESS_CODE = data['dist'][0].get('addressCode')
                        return POSTEX_ADDRESS_CODE
        except Exception as e:
            print(f"Error fetching PostEx address code: {e}")
    return None


async def fetch_postex_cities():
    url = f"{POSTEX_BASE_URL}/order/v2/get-operational-city"
    headers = {'token': POSTEX_TOKEN}

    async with aiohttp.ClientSession() as session:
        try:
            async with session.get(url, headers=headers) as response:
                if response.status == 200:
                    data = await response.json()
                    cities = [c['operationalCityName'] for c in data.get('dist', [])]
                    return sorted(cities)
                return []
        except Exception as e:
            print(f"Error fetching PostEx cities: {e}")
            return []


@app.route('/prepare_postex_booking', methods=['POST'])
def prepare_booking():
    raw_ids = request.form.get('order_ids')
    if not raw_ids:
        return "No orders selected", 400

    selected_ids = json.loads(raw_ids)
    postex_cities = asyncio.run(fetch_postex_cities())
    orders_to_book = []

    for order_id_str in selected_ids:
        try:
            target_id = int(order_id_str)
        except:
            continue

        order_data = next((o for o in order_details if int(o.get('id') or o.get('shopify_id') or 0) == target_id), None)

        if order_data:
            is_paid = order_data.get('financial_status', '').lower() in ['paid', 'partially_refunded']
            cod_amount = 0.0 if is_paid else float(order_data.get('total_price', 0))

            shopify_city = order_data['customer_details'].get('city', '').strip()
            matched_city = ""

            for pc in postex_cities:
                if pc.lower() == shopify_city.lower():
                    matched_city = pc
                    break

            if not matched_city:
                for pc in postex_cities:
                    if shopify_city.lower() in pc.lower():
                        matched_city = pc
                        break

            orders_to_book.append({
                'order_id': order_data.get('id') or order_data.get('shopify_id'),
                'order_num': order_data['order_num'],
                'customer_name': order_data['customer_details']['name'],
                'customer_phone': order_data['customer_details']['phone'],
                'address': order_data['customer_details']['address'],
                'shopify_city': shopify_city,
                'matched_city': matched_city,
                'cod_amount': int(cod_amount)
            })

    return render_template('booking.html', orders=orders_to_book, postex_cities=postex_cities)


@app.route('/submit_postex_booking', methods=['POST'])
def submit_booking():
    data = request.get_json()
    bookings = data.get('bookings', [])

    global POSTEX_ADDRESS_CODE
    if not POSTEX_ADDRESS_CODE:
        POSTEX_ADDRESS_CODE = asyncio.run(get_pickup_address_code())

    if not POSTEX_ADDRESS_CODE:
        return jsonify({'results': [], 'error': 'Could not fetch Pickup Address Code.'}), 500

    results = []

    async def book_order_async(booking_item):
        order_id = int(booking_item['order_id'])
        postex_city = booking_item['postex_city']
        cod_amount = booking_item['cod_amount']

        original_order = next((o for o in order_details if int(o.get('id') or o.get('shopify_id') or 0) == order_id), None)
        if not original_order:
            return {'order_id': order_id, 'success': False, 'message': 'Original data not found'}

        # --- NEW: Generate Item Details String ---
        # Format: "Item 1 Name x Quantity , Item 2 Name x Quantity"
        item_strings = []
        if original_order.get('line_items'):
            for item in original_order['line_items']:
                title = item.get('product_title', 'Unknown Item')
                qty = item.get('quantity', 1)
                item_strings.append(f"{title} x {qty}")

        # Join with comma
        order_detail_str = " , ".join(item_strings)
        # -----------------------------------------

        payload = {
            "orderRefNumber": str(original_order['order_num']),
            "invoicePayment": str(cod_amount),
            "customerName": original_order['customer_details']['name'],
            "customerPhone": original_order['customer_details']['phone'] or "03000000000",
            "deliveryAddress": original_order['customer_details']['address'],
            "cityName": postex_city,
            "invoiceDivision": 1,
            "items": 1,  # Pieces kept as 1 per your requirement
            "orderType": "Normal",
            "transactionNotes": "Urgent Delivery",
            "pickupAddressCode": POSTEX_ADDRESS_CODE,
            "orderDetail": order_detail_str  # <--- ADDED THIS FIELD
        }

        url = f"{POSTEX_BASE_URL}/order/v3/create-order"
        headers = {
            'token': POSTEX_TOKEN,
            'Content-Type': 'application/json'
        }

        async with aiohttp.ClientSession() as session:
            try:
                async with session.post(url, headers=headers, json=payload) as response:
                    resp_data = await response.json()

                    if response.status == 200 and resp_data.get('statusCode') == '200':
                        tracking = resp_data.get('dist', {}).get('trackingNumber', 'N/A')

                        original_order['status'] = 'CONSIGNMENT BOOKED'
                        original_order['tracking_number'] = tracking

                        loop = asyncio.get_event_loop()
                        await loop.run_in_executor(None, fulfill_order_sync, order_id, tracking)

                        return {'order_id': order_id, 'success': True, 'tracking': tracking}
                    else:
                        msg = resp_data.get('statusMessage', 'Unknown Error')
                        return {'order_id': order_id, 'success': False, 'message': msg}

            except Exception as e:
                return {'order_id': order_id, 'success': False, 'message': str(e)}

    async def process_all():
        tasks = [book_order_async(item) for item in bookings]
        return await asyncio.gather(*tasks)

    results = asyncio.run(process_all())

    return jsonify({'results': results})

@app.route('/print_labels')
def print_labels():
    tracking_numbers = request.args.get('tracking_numbers')
    if not tracking_numbers:
        return "No tracking numbers provided", 400

    url = f"{POSTEX_BASE_URL}/order/v1/get-invoice?trackingNumbers={tracking_numbers}"
    headers = {'token': POSTEX_TOKEN}

    async def fetch_pdf():
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers) as resp:
                if resp.status == 200:
                    return await resp.read()
                return None

    pdf_content = asyncio.run(fetch_pdf())

    if pdf_content:
        response = make_response(pdf_content)
        response.headers['Content-Type'] = 'application/pdf'
        response.headers['Content-Disposition'] = 'inline; filename=airway_bills.pdf'
        return response
    else:
        return "Failed to fetch PDF from PostEx", 500


def load_trax_booking_logs():
    try:
        rows = json.loads(get_app_setting(TRAX_BOOKING_LOG_SETTING_KEY, "[]") or "[]")
        return rows if isinstance(rows, list) else []
    except (TypeError, ValueError):
        return []


def save_trax_booking_log(entry):
    rows = load_trax_booking_logs()
    identity = str(entry.get("tracking_no") or entry.get("booking_key") or "")
    rows = [row for row in rows if str(row.get("tracking_no") or row.get("booking_key") or "") != identity]
    rows.insert(0, entry)
    set_app_setting(TRAX_BOOKING_LOG_SETTING_KEY, json.dumps(rows[:1000]))


def load_trax_load_sheet_logs():
    try:
        rows = json.loads(get_app_setting(TRAX_LOAD_SHEET_LOG_SETTING_KEY, "[]") or "[]")
        return rows if isinstance(rows, list) else []
    except (TypeError, ValueError):
        return []


def save_trax_load_sheet_log(entry):
    rows = load_trax_load_sheet_logs()
    rows.insert(0, entry)
    set_app_setting(TRAX_LOAD_SHEET_LOG_SETTING_KEY, json.dumps(rows[:500]))


def trax_booking_key(order_id, selected_items):
    parts = sorted(f"{item.get('line_item_id')}:{int(item.get('quantity') or 0)}" for item in selected_items)
    return f"{order_id}|{'|'.join(parts)}"


def find_cached_order(order_id):
    return next((row for row in order_details if str(row.get("id") or row.get("shopify_id")) == str(order_id)), None)


def validate_booking_selection(order, requested_items):
    available = {
        str(item.get("line_item_id")): item for item in order.get("line_items", [])
        if item.get("line_item_id") and int(item.get("fulfillable_quantity") or item.get("quantity") or 0) > 0
        and str(item.get("tracking_number") or "N/A") in {"", "N/A"}
    }
    selected = []
    for requested in requested_items or []:
        item = available.get(str(requested.get("line_item_id") or ""))
        quantity = int(requested.get("quantity") or 0)
        maximum = int((item or {}).get("fulfillable_quantity") or (item or {}).get("quantity") or 0)
        if not item or quantity < 1 or quantity > maximum:
            raise ValueError("One or more selected item quantities are no longer available")
        selected.append({
            "line_item_id": str(item["line_item_id"]), "quantity": quantity,
            "title": item.get("product_title", ""), "sku": item.get("sku", ""),
            "image": item.get("image_src", ""),
        })
    if not selected:
        raise ValueError("Select at least one item")
    return selected


def build_trax_booking_orders(cities):
    rows = []
    for order in order_details:
        items = [item for item in order.get("line_items", [])
                 if item.get("line_item_id") and int(item.get("fulfillable_quantity") or item.get("quantity") or 0) > 0
                 and str(item.get("tracking_number") or "N/A") in {"", "N/A"}]
        if not items:
            continue
        customer = order.get("customer_details") or {}
        city = match_trax_city(customer.get("city"), cities)
        current_id = str(order.get("id") or order.get("shopify_id") or "")
        previous = next((recent for recent in customer.get("recent_orders") or [] if str(recent.get("id")) != current_id), None)
        customer_order_count = int(customer.get("order_count") or 0)
        previous_status = "First order" if customer_order_count <= 1 else "History unavailable"
        if previous:
            status_text = " ".join([str(previous.get("fulfillment_status") or ""), " ".join(previous.get("tags") or [])]).casefold()
            if previous.get("cancelled") or "return" in status_text or "restock" in status_text:
                previous_status = "Returned"
            elif "fulfilled" in status_text and "unfulfilled" not in status_text:
                previous_status = "Delivered"
            else:
                previous_status = "Pending"
        identity_phone = re.sub(r"\D", "", str(customer.get("phone") or ""))[-10:]
        identity_address = re.sub(r"[^a-z0-9]", "", str(customer.get("address") or "").casefold())
        identity = f"{identity_phone}|{identity_address}" if identity_phone and identity_address else ""
        total = parse_money(order.get("current_total_price") or order.get("total_price"))
        replacement_text = " ".join([str(order.get("note") or ""), " ".join(order.get("tags") or [])]).casefold()
        replacement_reasons = []
        if total == 0:
            replacement_reasons.append("zero-value order")
        if "replacement" in replacement_text:
            replacement_reasons.append("marked Replacement")
        rows.append({
            "id": str(order.get("id") or order.get("shopify_id") or ""),
            "number": str(order.get("order_num") or order.get("order_id") or ""),
            "date": order.get("created_at", ""), "customer": customer,
            "city_match": city, "items": items,
            "total": total,
            "cod": 0 if str(order.get("financial_status", "")).casefold() in PAID_FINANCIAL_STATUSES else total,
            "financial_status": order.get("financial_status", ""),
            "customer_order_count": customer_order_count,
            "last_order_status": previous_status,
            "last_order_name": (previous or {}).get("name", ""),
            "customer_identity": identity,
            "is_replacement": bool(replacement_reasons),
            "replacement_reason": " and ".join(replacement_reasons),
        })
    grouped = {}
    for row in rows:
        if row["customer_identity"]:
            grouped.setdefault((row["is_replacement"], row["customer_identity"]), []).append(row)
    for members in grouped.values():
        if len(members) < 2:
            continue
        group_id = hashlib.sha256(members[0]["customer_identity"].encode()).hexdigest()[:12]
        for row in members:
            row["duplicate_group"] = group_id
            row["duplicate_count"] = len(members)
    return [row for row in rows if not row["is_replacement"]] + [row for row in rows if row["is_replacement"]]


@app.route('/book')
def book_orders():
    return redirect(url_for("bookings_page"))


@app.route('/bookings')
def bookings_page():
    try:
        metadata = fetch_booking_metadata()
        cities, booking_error = metadata.get("cities", []), ""
    except Exception as error:
        cities, booking_error = [], str(error)
    return render_template(
        "bookings.html", booking_orders=build_trax_booking_orders(cities), cities=cities,
        booking_logs=load_trax_booking_logs(), booking_error=booking_error,
    )


@app.route('/api/bookings/trax', methods=['POST'])
def create_trax_bookings_api():
    requested = (request.get_json(silent=True) or {}).get("bookings") or []
    if not isinstance(requested, list) or not 1 <= len(requested) <= 30:
        return jsonify({"success": False, "error": "Select between 1 and 30 orders"}), 400
    with trax_booking_lock:
        return submit_trax_bookings(requested, employee=not admin_portal_is_authenticated())


def submit_trax_bookings(requested, *, employee=False):
    try:
        metadata = fetch_booking_metadata()
    except Exception as error:
        return jsonify({"success": False, "error": str(error)}), 502
    city_by_id = {str(city.get("id")): city for city in metadata.get("cities", [])}
    results = []
    for request_row in requested:
        if not isinstance(request_row, dict):
            results.append({"success": False, "error": "Invalid booking."})
            continue
        try:
            if employee:
                request_row = employee_trax_booking_payload(request_row, list(city_by_id.values()))
            order_requests = request_row.get("orders") or [{"order_id": request_row.get("order_id"), "items": request_row.get("items")}]
            order_selections = []
            for order_request in order_requests:
                order = find_cached_order(order_request.get("order_id"))
                if not order:
                    raise ValueError("One of the orders is no longer available")
                selected_for_order = validate_booking_selection(order, order_request.get("items"))
                order_selections.append({"order": order, "items": selected_for_order})
            replacement_flags = {
                parse_money(selection["order"].get("current_total_price") or selection["order"].get("total_price")) == 0
                or "replacement" in " ".join([
                    str(selection["order"].get("note") or ""),
                    " ".join(selection["order"].get("tags") or []),
                ]).casefold()
                for selection in order_selections
            }
            if True in replacement_flags and not request_row.get("replacement_confirmed"):
                raise ValueError("Confirm the replacement order before booking")
            if len(replacement_flags) > 1:
                raise ValueError("Replacement and regular orders cannot be merged together")
            if len(order_selections) > 1:
                identities = set()
                for selection in order_selections:
                    customer = selection["order"].get("customer_details") or {}
                    phone = re.sub(r"\D", "", str(customer.get("phone") or ""))[-10:]
                    address = re.sub(r"[^a-z0-9]", "", str(customer.get("address") or "").casefold())
                    identities.add(f"{phone}|{address}")
                if len(identities) != 1 or identities == {"|"}:
                    raise ValueError("Only orders with the same customer phone and address can be merged")
            order = order_selections[0]["order"]
            selected = [item for selection in order_selections for item in selection["items"]]
            city = city_by_id.get(str(request_row.get("destination_city_id") or ""))
            if not city:
                raise ValueError("Choose a valid Trax destination city")
            service = str(request_row.get("service_type") or "OVERNIGHT").upper()
            if service not in (city.get("services") or []):
                raise ValueError(f"{service.title()} is unavailable for {city.get('name')}")
            customer_name = str(request_row.get("customer_name") or "").strip()
            customer_phone = re.sub(r"[^0-9+]", "", str(request_row.get("customer_phone") or ""))
            customer_address = str(request_row.get("customer_address") or "").strip()
            if not customer_name or len(re.sub(r"\D", "", customer_phone)) < 10 or not customer_address:
                raise ValueError("Customer name, valid phone and address are required")
            cod_amount = round(parse_money(request_row.get("cod_amount")), 2)
            weight = float(request_row.get("weight") or 0)
            if cod_amount < 0 or not 0 < weight < float("inf"):
                raise ValueError("COD and weight values are invalid")
            booking_key = "merge|" + "|".join(sorted(
                trax_booking_key(selection["order"]["id"], selection["items"])
                for selection in order_selections
            ))
            existing = next((row for row in load_trax_booking_logs() if row.get("booking_key") == booking_key), None)
            if existing:
                raise ValueError(f"These items are already booked as {existing.get('tracking_no')}")
            payload = {
                "destination_city_id": city["id"], "service_type": service,
                "customer_name": customer_name, "customer_phone": customer_phone,
                "customer_address": customer_address, "pieces": sum(item["quantity"] for item in selected),
                "quantity": sum(item["quantity"] for item in selected), "weight": weight,
                "cod_amount": cod_amount, "parcel_value": round(parse_money(request_row.get("parcel_value") or order.get("total_price")), 2),
                "product_name": str(request_row.get("product_name") or ", ".join(item["title"] for item in selected))[:250],
                "reference_number": "+".join(str(selection["order"].get("order_num") or "") for selection in order_selections)[:20],
                "special_instruction": str(request_row.get("special_instruction") or "")[:500],
            }
            booked = create_trax_booking(payload)
            if not booked.get("tracking_no"):
                raise RuntimeError("DigiDokaan created no tracking number")
            log = {
                "booking_key": booking_key, "shopify_order_id": str(order["id"]),
                "shopify_orders": [
                    {"order_id": str(selection["order"]["id"]), "order_number": str(selection["order"].get("order_num") or ""), "items": selection["items"]}
                    for selection in order_selections
                ],
                "order_number": ", ".join(str(selection["order"].get("order_num") or "") for selection in order_selections), "order_no": booked.get("order_no"),
                "tracking_no": booked["tracking_no"], "tracking_url": f"https://track.alkaramat.com/{booked['tracking_no']}",
                "customer_name": customer_name, "customer_phone": customer_phone, "customer_address": customer_address,
                "city": city.get("name"), "service_type": service, "cod_amount": cod_amount, "weight": weight,
                "items": selected, "booked_at": datetime.now().isoformat(timespec="seconds"),
                "shopify_fulfilled": False, "shopify_error": "Pending",
                "booked_by": employee_actor() if employee else "admin",
            }
            save_trax_booking_log(log)
            fulfillment_results = [
                fulfill_selected_items_with_trax(selection["order"]["id"], booked["tracking_no"], selection["items"])
                for selection in order_selections
            ]
            fulfilled = all(result[0] for result in fulfillment_results)
            fulfillment_error = "; ".join(result[1] for result in fulfillment_results if result[1])
            log.update(shopify_fulfilled=fulfilled, shopify_error=fulfillment_error)
            save_trax_booking_log(log)
            results.append({"success": True, **log})
        except Exception as error:
            results.append({"success": False, "order_id": str(request_row.get("order_id") or ""), "error": str(error)})
    return jsonify({"success": all(row["success"] for row in results), "results": results})


@app.route('/api/bookings/<tracking_number>/retry-fulfillment', methods=['POST'])
def retry_trax_fulfillment(tracking_number):
    log = next((row for row in load_trax_booking_logs() if str(row.get("tracking_no")) == str(tracking_number)), None)
    if not log:
        return jsonify({"success": False, "error": "Booking log not found"}), 404
    selections = log.get("shopify_orders") or [{"order_id": log["shopify_order_id"], "items": log.get("items") or []}]
    results = [fulfill_selected_items_with_trax(selection["order_id"], tracking_number, selection.get("items") or []) for selection in selections]
    fulfilled = all(result[0] for result in results)
    error = "; ".join(result[1] for result in results if result[1])
    log.update(shopify_fulfilled=fulfilled, shopify_error=error)
    save_trax_booking_log(log)
    return jsonify({"success": fulfilled, "error": error}), (200 if fulfilled else 502)


@app.route('/bookings/label/<tracking_number>')
def trax_booking_label(tracking_number):
    log = next((row for row in load_trax_booking_logs() if str(row.get("tracking_no")) == str(tracking_number)), None)
    if not log:
        abort(404)
    try:
        label = fetch_trax_label(log.get("order_no"), tracking_number)
        parsed = urlparse(str(label or ""))
        host = (parsed.hostname or "").casefold()
        if parsed.scheme == "https" and (host == "digidokaan.pk" or host.endswith(".digidokaan.pk")):
            return redirect(label)
        return "DigiDokaan did not provide a printable label.", 502
    except Exception as error:
        return f"Could not generate label: {error}", 502

@retry(stop=stop_after_attempt(5), wait=wait_exponential(min=1, max=10))
async def fetch_with_retry(session, url, method="GET", **kwargs):
    async with session.request(method, url, **kwargs) as response:
        if response.status == 429:
            retry_after = int(response.headers.get("Retry-After", 1))
            print(f"Async Rate limit hit. Retrying after {retry_after} seconds...")
            await asyncio.sleep(retry_after)
            response.raise_for_status()

        if response.status == 404:
            print(f"Warning: Resource not found (404) at URL: {url}")
            return None

        response.raise_for_status()
        return await response.json()


# --- FIX FOR SEMAPHORE ERROR: DYNAMIC BINDING ---
async def limited_request(coroutine):
    """
    Ensure requests adhere to rate limits using a loop-bound semaphore.
    This fixes the 'bound to a different event loop' error.
    """
    loop = asyncio.get_running_loop()

    # Check if the current loop already has a semaphore attached to it
    if not hasattr(loop, 'shopify_sem'):
        # If not, create one specifically for this loop
        loop.shopify_sem = asyncio.Semaphore(2)

    async with loop.shopify_sem:
        await asyncio.sleep(0.5)
        return await coroutine


async def async_shopify_fetch(session, resource_path):
    shop_url = os.getenv('SHOP_URL')
    api_key = os.getenv('API_KEY')
    password = os.getenv('PASSWORD')
    API_VERSION = '2024-04'

    base_url_clean = shop_url.split('/admin')[0].rstrip('/')
    shopify_url = f"{base_url_clean}/admin/api/{API_VERSION}/{resource_path.lstrip('/')}"
    auth = BasicAuth(api_key, password)

    return await limited_request(
        fetch_with_retry(session, shopify_url, auth=auth, headers={'Content-Type': 'application/json'})
    )


@app.route('/send-email', methods=['POST'])
def send_email():
    data = request.get_json()
    to_emails = data.get('to', [])
    cc_emails = data.get('cc', [])
    subject = data.get('subject', '')
    body = data.get('body', '')

    try:
        smtp_server = 'smtp.gmail.com'
        smtp_port = 587
        smtp_user = os.getenv('SMTP_USER')
        smtp_password = os.getenv('SMTP_PASSWORD')

        msg = MIMEText(body)
        msg['From'] = smtp_user
        msg['To'] = ', '.join(to_emails)
        msg['Cc'] = ', '.join(cc_emails)
        msg['Subject'] = subject

        server = smtplib.SMTP(smtp_server, smtp_port)
        server.starttls()
        server.login(smtp_user, smtp_password)
        server.sendmail(smtp_user, to_emails + cc_emails, msg.as_string())
        server.quit()
        return jsonify({'message': 'Email sent successfully'}), 200

    except Exception as e:
        return jsonify({'error': str(e)}), 500


async def fetch_tracking_data(session, tracking_number):
    if not tracking_number or str(tracking_number).strip() == "N/A":
        return []
    url = "https://cod.callcourier.com.pk/api/CallCourier/GetTackingHistory"
    timeout = ClientTimeout(total=20)
    try:
        async with session.get(url, params={"cn": tracking_number}, timeout=timeout) as response:
            if response.status != 200:
                return {"error": "Courier tracking is temporarily unavailable. Please try again later."}
            data = await response.json()
            if isinstance(data, dict) and "d" in data:
                data = data["d"]
                if isinstance(data, str):
                    data = json.loads(data)
            if isinstance(data, list):
                return [event for event in data if isinstance(event, dict)
                        and str(event.get("ProcessDescForPortal") or "").strip()]
            return []
    except Exception:
        return {"error": "Courier tracking is temporarily unavailable. Please try again later."}


async def fetch_tracking_status(session, tracking_number):
    if is_digidokaan_tracking_number(tracking_number):
        status = await fetch_resolved_tracking_status(session, tracking_number)
        return status or "Tracking unavailable"
    if is_tcs_tracking_number(tracking_number):
        status = await fetch_tcs_tracking_status(session, tracking_number)
        if status:
            return status
    if is_leopards_tracking_number(tracking_number):
        status = await fetch_leopards_tracking_status(session, tracking_number)
        if status:
            return status
    data = await fetch_tracking_data(session, tracking_number)
    if data and isinstance(data, list) and data[-1].get("ProcessDescForPortal"):
        return data[-1]["ProcessDescForPortal"]
    return "Tracking unavailable"


def is_digidokaan_tracking_number(tracking_number):
    normalized = "".join(character for character in str(tracking_number or "") if character.isdigit())
    return len(normalized) in {14, 15} and normalized.startswith("223")


def tracking_url_for_number(tracking_number):
    normalized = str(tracking_number or "").strip()
    return f"/track/{quote(normalized, safe='')}"

async def process_line_item(session, line_item, fulfillments):
    if line_item.fulfillment_status is None and line_item.fulfillable_quantity == 0:
        return []

    tracking_info = []
    fulfilled_quantity = 0
    for fulfillment in fulfillments:
        if fulfillment.status == "cancelled":
            continue
        for item in fulfillment.line_items:
            if item.id != line_item.id:
                continue
            quantity = max(int(getattr(item, "quantity", 0) or 0), 0)
            if quantity <= 0:
                continue
            fulfilled_quantity += quantity
            tracking_number = fulfillment.tracking_number or "N/A"
            if is_digidokaan_tracking_number(tracking_number):
                # Shopify confirms this fulfillment was booked. Do not make the
                # dashboard's initial order list wait for one or two DigiDokaan
                # requests per CN; the background resolver replaces this safe
                # baseline with the freshest DigiDokaan/Trax event afterwards.
                tracking_details = "Booked"
                tracking_source = "DigiDokaan"
            elif is_tcs_tracking_number(tracking_number):
                history = cached_tcs_tracking_history(tracking_number)
                tracking_details = history[-1]["ProcessDescForPortal"] if history else "Booked"
                tracking_source = "TCS Direct" if history else "DigiDokaan / TCS"
            elif is_leopards_tracking_number(tracking_number):
                tracking_details = "Booked"
                tracking_source = "Leopards"
            else:
                tracking_details = await fetch_tracking_status(session, tracking_number)
                if clean_tracking_status_label(tracking_details).casefold() == "tracking unavailable":
                    # A successful Shopify fulfillment with a tracking number is
                    # already evidence that the shipment was booked. An empty or
                    # temporarily unavailable courier history must not erase it.
                    tracking_details = "Booked"
                tracking_source = "Call Courier"
            tracking_info.append({
                'tracking_number': tracking_number,
                'tracking_url': tracking_url_for_number(tracking_number),
                'status': tracking_details,
                'tracking_source': tracking_source,
                'quantity': quantity,
            })

    pending_quantity = max(int(getattr(line_item, "fulfillable_quantity", 0) or 0), 0)
    if pending_quantity:
        tracking_info.append({
            "tracking_number": "N/A",
            "tracking_url": tracking_url_for_number("N/A"),
            "status": "Un-Booked",
            "tracking_source": "",
            "quantity": pending_quantity,
        })
    if tracking_info:
        return tracking_info

    fallback_quantity = max(int(getattr(line_item, "quantity", 0) or 0) - fulfilled_quantity, 0)
    return [{
        "tracking_number": "N/A",
        "tracking_url": tracking_url_for_number("N/A"),
        "status": "Un-Booked",
        "tracking_source": "",
        "quantity": fallback_quantity,
    }] if fallback_quantity else []


async def fetch_product_display(session, line_item):
    image_src = "https://static.thenounproject.com/png/1578832-200.png"
    variant_name = line_item.variant_title or ""
    if line_item.product_id is None:
        return image_src, variant_name
    cache_key = (str(line_item.product_id), str(line_item.variant_id or ""))
    cached = product_display_cache.get(cache_key)
    if cached:
        return cached

    loop = asyncio.get_running_loop()
    inflight = getattr(loop, "product_display_inflight", None)
    if inflight is None:
        inflight = {}
        loop.product_display_inflight = inflight

    task = inflight.get(cache_key)
    if task is None:
        async def load_product():
            current_image = image_src
            current_variant = variant_name
            try:
                product_data = await async_shopify_fetch(session, f"products/{line_item.product_id}.json")
                product = product_data.get("product") if product_data else None
                if product and product.get("variants"):
                    for variant in product["variants"]:
                        if str(variant.get("id")) != str(line_item.variant_id):
                            continue
                        image_id = variant.get("image_id")
                        if image_id is not None:
                            image_data = await async_shopify_fetch(
                                session, f"products/{line_item.product_id}/images/{image_id}.json"
                            )
                            if image_data and image_data.get("image"):
                                current_image = image_data["image"].get("src") or current_image
                        else:
                            current_image = (product.get("image") or {}).get("src") or current_image
                        break
            except Exception as error:
                print(f"Error fetching product details: {error}")
            return current_image, current_variant

        task = asyncio.create_task(load_product())
        inflight[cache_key] = task
    try:
        result = await task
        product_display_cache[cache_key] = result
        return result
    finally:
        if inflight.get(cache_key) is task:
            inflight.pop(cache_key, None)

async def safe_process_order(session, order):
    loop = asyncio.get_running_loop()
    semaphore = getattr(loop, "order_process_sem", None)
    if semaphore is None:
        semaphore = asyncio.Semaphore(25)
        loop.order_process_sem = semaphore
    async with semaphore:
        return await process_order(session, order)


async def process_order(session, order):
    try:
        order_start_time = time.time()
        created_at_str = order.created_at
        created_at_obj = datetime.fromisoformat(created_at_str)
        formatted_date = created_at_obj.strftime('%Y-%m-%d')
        subtotal_price = parse_money(getattr(order, "current_subtotal_price", None) or getattr(order, "subtotal_price", 0))
        total_price = parse_money(getattr(order, "current_total_price", None) or getattr(order, "total_price", subtotal_price))
        shipping_charges = get_shopify_order_shipping_total(order)
        customer_details = await load_shopify_customer_details(session, order)

        order_info = {
            'order_link': "https://admin.shopify.com/store/alkaramat/orders/" + str(order.id),
            'id': order.id,
            'shopify_id': order.id,
            'order_num': order.name.replace("#", ""),
            'order_id': order.name.replace("#", ""),
            'created_at': formatted_date,
            'shopify_created_at': created_at_str,
            'subtotal_price': subtotal_price,
            'current_subtotal_price': subtotal_price,
            'shipping_charges': shipping_charges,
            'total_discounts': parse_money(getattr(order, "total_discounts", 0)),
            'total_price': total_price,
            'current_total_price': total_price,
            'display_total_price': total_price,
            'line_items': [],
            'financial_status': order.financial_status.title(),
            'fulfillment_status': order.fulfillment_status or "Unfulfilled",
            'customer_details': customer_details,
            'tags': order.tags.split(", ") if order.tags else [],
            'note': str(getattr(order, 'note', '') or '')
        }

        tasks = [process_line_item(session, line_item, order.fulfillments) for line_item in order.line_items]
        results = await asyncio.gather(*tasks)

        for tracking_info_list, line_item in zip(results, order.line_items):
            if tracking_info_list is None: continue

            image_src, variant_name = await fetch_product_display(session, line_item)

            for info in tracking_info_list:
                order_info['line_items'].append({
                    'line_item_id': line_item.id,
                    'fulfillment_status': line_item.fulfillment_status,
                    'image_src': image_src,
                    'product_id': line_item.product_id,
                    'variant_id': line_item.variant_id,
                    'sku': getattr(line_item, 'sku', '') or '',
                    'fulfillable_quantity': int(getattr(line_item, 'fulfillable_quantity', 0) or 0),
                    'unit_price': parse_money(getattr(line_item, 'price', 0)),
                    'product_title': line_item.title + (f" - {variant_name}" if variant_name else ""),
                    'quantity': info['quantity'],
                    'tracking_number': info['tracking_number'],
                    'tracking_url': info.get('tracking_url') or tracking_url_for_number(info['tracking_number']),
                    'status': info['status'],
                    'tracking_source': info.get('tracking_source') or '',
                })
        order_info['status'] = aggregate_order_status(order_info['line_items'])

        order_end_time = time.time()
        return order_info
    except Exception as e:
        print(f"Error processing order {order.order_number}: {e}")
        return None



pending_refresh_lock = threading.Lock()
PENDING_SNAPSHOT_KEY = "pending_orders_snapshot_v1"
pending_refresh_state = {
    "snapshot": None, "revision": 0, "restored": False, "running": False, "failed": False, "retry_at": 0.0,
}


def restore_pending_dashboard():
    try:
        saved = json.loads(get_app_setting(PENDING_SNAPSHOT_KEY) or "null")
        if not isinstance(saved, list) or len(saved) != 3:
            return
        orders, items, summary = saved
        if not isinstance(orders, list) or not isinstance(items, list) or not isinstance(summary, dict):
            return
        with pending_refresh_lock:
            if pending_refresh_state["snapshot"] is None:
                pending_refresh_state.update(snapshot=(orders, items, summary), revision=time.time_ns(), restored=True)
    except (TypeError, ValueError):
        app.logger.warning("Could not restore the saved pending orders snapshot", exc_info=True)


def refresh_pending_dashboard():
    snapshot = None
    try:
        with pending_refresh_lock:
            saved = pending_refresh_state["snapshot"] if pending_refresh_state["restored"] else None
        if saved and not order_details and any(order.get("order_via") == "Shopify" for order in saved[0]):
            raise RuntimeError("Shopify order cache is unavailable")
        snapshot = build_pending_items_table_data()
        with pending_refresh_lock:
            changed = snapshot != pending_refresh_state["snapshot"]
            if changed:
                pending_refresh_state.update(snapshot=snapshot, revision=time.time_ns())
            pending_refresh_state.update(restored=False, failed=False)
        if changed:
            set_app_setting(PENDING_SNAPSHOT_KEY, json.dumps(snapshot))
    except Exception:
        app.logger.exception("Could not refresh pending orders")
    finally:
        with pending_refresh_lock:
            pending_refresh_state.update(
                running=False, failed=snapshot is None, retry_at=time.monotonic() + 30,
            )


@app.route('/pending')
def pending_orders():
    with tracking_refresh_lock:
        initial_sync = tracking_refresh_state["running"] and not tracking_refresh_state["updated_at"]
    with pending_refresh_lock:
        if not initial_sync and not pending_refresh_state["running"] and time.monotonic() >= pending_refresh_state["retry_at"]:
            pending_refresh_state["running"] = True
            try:
                threading.Thread(target=refresh_pending_dashboard, daemon=True).start()
            except RuntimeError:
                app.logger.exception("Could not start pending orders refresh")
                pending_refresh_state.update(running=False, failed=True, retry_at=time.monotonic() + 30)
        state = pending_refresh_state.copy()
    ready = state["snapshot"] is not None
    loading = not ready and (initial_sync or state["running"])
    version = f'{state["revision"]}-{int(loading)}-{int(state["failed"])}-{int(state["restored"])}'
    if request.args.get("pending_version") == version:
        return "", 204, {"Cache-Control": "no-store"}
    all_orders, pending_items, summary = state["snapshot"] or ([], [], {})
    if not admin_portal_is_authenticated():
        all_orders = [{**{k: v for k, v in order.items() if k != "pending_total_cost"},
                       "items_list": [{k: v for k, v in item.items() if k not in {"unit_cost", "line_cost_total"}}
                                      for item in order["items_list"]]} for order in all_orders]
        pending_items = [{k: v for k, v in item.items() if k not in {"unit_cost", "total_cost"}} for item in pending_items]
        summary = {}
    html = render_template(
        "pending.html", all_orders=all_orders, pending_items=pending_items, summary=summary,
        pending_ready=ready, pending_loading=loading, pending_failed=state["failed"], pending_restored=state["restored"],
        pending_version=version, pending_revision=state["revision"],
    )
    return html, 200, {"Cache-Control": "no-store"}


payment_refresh_lock = threading.Lock()
payment_refresh_state = {"dashboard": None, "running": False, "error": "", "retry_at": 0.0}
PAYMENT_SNAPSHOT_KEY = "digidokaan_verified_payments_v4"
SETTLEMENT_ORDER_DATES_KEY = "digidokaan_shopify_order_dates_v1"
SETTLEMENT_ORDER_DATES_QUERY = """query SettlementOrderDates($query: String!) {
  orders(first: 100, query: $query) { nodes { name createdAt } }
}"""


async def load_cheque_allocations(client, dashboard, payments, shopify_orders):
    lines = settlement_lines(dashboard["cheques"], payments.get("ledger"))
    # Retain only verified Shopify timestamps in the date cache.
    timestamps = json.loads(await asyncio.to_thread(get_app_setting, SETTLEMENT_ORDER_DATES_KEY) or "{}")
    if not isinstance(timestamps, dict):
        timestamps = {}
    original_timestamps = timestamps.copy()
    overrides_config = json.loads(os.getenv("DIGIDOKAAN_SHOPIFY_ORDER_OVERRIDES", "{}"))
    overrides = {str(tracking).strip(): ref for tracking, value in overrides_config.items()
                 if (ref := order_reference(value))}
    tracking_refs = {}
    for order in shopify_orders or []:
        ref = order_reference(order.get("order_num"))
        if not ref:
            continue
        stamp = order.get("shopify_created_at")
        if shopify_order_day(stamp):
            timestamps[ref] = stamp
        for item in order.get("line_items", []):
            tracking = str(item.get("tracking_number") or "").strip()
            if tracking and tracking != "N/A":
                tracking_refs.setdefault(tracking, set()).add(ref)

    refs = set(overrides.values())
    for rows in lines.values():
        for row in rows:
            ref = order_reference(row.get("external_reference_no"))
            if ref:
                refs.add(ref)
            refs.update(tracking_refs.get(_payment_identifier(row, ALLOCATION_TRACKING_KEYS), set()))
    pending = sorted(ref for ref in refs if not shopify_order_day(timestamps.get(ref)))
    token, endpoint = get_graphql_token(), get_graphql_endpoint()
    if pending and token and endpoint:
        headers = {"X-Shopify-Access-Token": token}
        for offset in range(0, len(pending), 40):
            batch = pending[offset:offset + 40]
            search = " OR ".join(f'name:"{ref}"' for ref in batch)
            try:
                async with client.post(
                    endpoint, headers=headers, timeout=ClientTimeout(total=8),
                    json={"query": SETTLEMENT_ORDER_DATES_QUERY, "variables": {"query": search}},
                ) as response:
                    response.raise_for_status()
                    payload = await response.json()
                if payload.get("errors"):
                    raise RuntimeError("Shopify could not verify settlement order dates")
            except Exception:
                app.logger.warning("Shopify order-date lookup unavailable for settlements", exc_info=True)
                break
            verified = {}
            for node in (payload.get("data", {}).get("orders") or {}).get("nodes", []):
                ref = order_reference(node.get("name"))
                if ref in batch and shopify_order_day(node.get("createdAt")):
                    verified.setdefault(ref, []).append(node["createdAt"])
            timestamps.update({ref: stamps[0] for ref, stamps in verified.items() if len(stamps) == 1})
    new_timestamps = {ref: stamp for ref, stamp in timestamps.items() if original_timestamps.get(ref) != stamp}
    await asyncio.to_thread(merge_app_setting_json_object, SETTLEMENT_ORDER_DATES_KEY, new_timestamps)
    cutoff = partnership_start_date()
    allocations, totals = allocate_cheques(
        dashboard["cheques"], lines, {ref: shopify_order_day(stamp) for ref, stamp in timestamps.items()},
        tracking_refs, overrides, cutoff,
    )
    for cheque in dashboard["cheques"]:
        cheque["allocation"] = allocations.get(_payment_identifier(cheque, ALLOCATION_CHEQUE_KEYS).casefold())
    dashboard["allocation_totals"] = totals
    dashboard["partnership"] = {"start": cutoff.isoformat()}


async def load_payment_dashboard():
    async with aiohttp.ClientSession() as client:
        payments = await fetch_digidokaan_payments(client)
        if not _digidokaan_rows(payments.get("ledger")) and not any(
            _digidokaan_rows(cheque.get("shipments")) for cheque in payments.get("cheques", [])
        ):
            raise RuntimeError("DigiDokaan returned no settlement shipment rows")
        tracking_updates = await fetch_payment_live_tracking_statuses(client, payments)
    live_statuses = {number: update["status"] for number, update in tracking_updates.items()}
    with tracking_refresh_lock:
        shopify_orders = list(order_details) if tracking_refresh_state.get("updated_at") else None
    dashboard = build_digidokaan_payment_dashboard(
        payments, shopify_orders=shopify_orders, live_tracking_statuses=live_statuses,
    )
    dashboard["loan"] = record_digidokaan_loan(dashboard["cheques"])
    try:
        async with aiohttp.ClientSession() as client:
            await load_cheque_allocations(client, dashboard, payments, shopify_orders)
    except Exception:
        app.logger.exception("Could not calculate partner-wise settlement allocations")
        dashboard["allocation_error"] = "Partner allocations are unavailable. The cheque ledger is still shown."
    dispatch_dates = {
        str(item["tracking_number"]).strip(): item["dispatched_at"]
        for order in shopify_orders or []
        for item in order.get("line_items", [])
        if item.get("tracking_number") and item.get("dispatched_at")
    }
    for row in dashboard["shipments"]:
        update = tracking_updates.get(row["tracking_no"], {})
        for field in ("dispatch_date", "delivery_date"):
            if not shipment_day(row.get(field)) and update.get(field):
                row[field] = update[field]
        if not row.get("dispatch_date") and row["tracking_no"] in dispatch_dates:
            row["dispatch_date"] = dispatch_dates[row["tracking_no"]]
    return dashboard


def refresh_payment_dashboard():
    dashboard = None
    error = ""
    try:
        if payment_refresh_state["dashboard"] is None:
            try:
                cached = json.loads(get_app_setting(PAYMENT_SNAPSHOT_KEY) or "{}")
            except (TypeError, ValueError):
                cached = {}
            if isinstance(cached, dict) and cached.get("refreshed_at") and cached.get("shipments"):
                if "muneeb_percent" in (cached.get("partnership") or {}):
                    # Keep the saved ledger available while recalculating its allocations.
                    cached.pop("allocation_totals", None)
                    cached.pop("partnership", None)
                    for cheque in cached["cheques"]:
                        cheque.pop("allocation", None)
                with payment_refresh_lock:
                    payment_refresh_state["dashboard"] = cached
        dashboard = asyncio.run(load_payment_dashboard())
        dashboard["refreshed_at"] = datetime.now(pytz.timezone("Asia/Karachi")).strftime("%d %b %Y, %H:%M PKT")
        if dashboard["shipments"]:
            # Cheque detail rows already have a separate durable cache.
            cached_cheques = [
                {key: value for key, value in cheque.items() if key != "shipments"}
                for cheque in dashboard["cheques"]
            ]
            set_app_setting(PAYMENT_SNAPSHOT_KEY, json.dumps({**dashboard, "cheques": cached_cheques}))
    except Exception:
        app.logger.exception("Could not refresh DigiDokaan payments")
        error = "DigiDokaan payments could not be refreshed. Settlement data is incomplete or unavailable."
    finally:
        with payment_refresh_lock:
            if dashboard is not None:
                payment_refresh_state["dashboard"] = dashboard
            payment_refresh_state.update(
                running=False, error=error, retry_at=time.monotonic() + (30 if error else 300),
            )


@app.route('/payments')
def payments_page():
    with payment_refresh_lock:
        if not payment_refresh_state["running"] and time.monotonic() >= payment_refresh_state["retry_at"]:
            payment_refresh_state["running"] = True
            try:
                threading.Thread(target=refresh_payment_dashboard, daemon=True).start()
            except RuntimeError:
                app.logger.exception("Could not start DigiDokaan payments refresh")
                payment_refresh_state.update(
                    running=False, error="DigiDokaan payments could not be refreshed.",
                    retry_at=time.monotonic() + 30,
                )
        state = payment_refresh_state.copy()
    dashboard = state["dashboard"] or {}
    shipments = [dict(row) for row in dashboard.get("shipments", [])]
    cards = {card["label"]: card for card in dashboard.get("cards", [])}
    overview = reporting_metrics(shipments, dashboard.get("cheques", []), cards.get("Payment received", {}).get("value"))
    payment_view = request.args.get("view") or "overview"
    if payment_view not in {"overview", "costs", "cheques", "shipments", "review"}:
        payment_view = "overview"
    query = request.args.get("q", "").strip()[:100]
    courier_filter = request.args.get("courier", "")
    payment_filter = request.args.get("payment", "")
    charge_filter = request.args.get("charge", "").strip()[:80]
    if payment_view == "overview" and (query or courier_filter or payment_filter or charge_filter or "page" in request.args):
        payment_view = "shipments"
    filtered = [row for row in shipments if (
        (not courier_filter or row["display_status"] == courier_filter)
        and (not charge_filter or (row.get("charge_amounts") or {}).get(charge_filter, 0))
        and (not payment_filter or (row.get("payment_status") == "Paid") == (payment_filter == "paid"))
        and (not query or any(query.casefold() in str(row.get(key) or "").casefold()
                              for key in ("order_no", "reference", "tracking_no", "cheque_no")))
    )]
    page_count = max(1, (len(filtered) + 49) // 50)
    page = min(page_count, max(1, request.args.get("page", 1, type=int)))
    ledger_page = {"rows": filtered[(page - 1) * 50:page * 50], "page": page, "pages": page_count,
                   "total": len(filtered), "query": query, "courier": courier_filter, "payment": payment_filter,
                   "charge": charge_filter, "charge_label": charge_label(charge_filter)}
    allocation_review = [
        (cheque, item) for cheque in dashboard.get("cheques", [])
        for item in (cheque.get("allocation") or {}).get("review", [])
    ]
    return render_template(
        "payments.html", payment_dashboard=state["dashboard"],
        payments_loading=state["running"], payments_error=state["error"],
        shipment_review=build_unsettled_shipment_review(shipments), overview=overview, legacy_cards=cards,
        ledger_page=ledger_page, shipment_statuses=SHIPMENT_STATUSES, allocation_review=allocation_review,
        payment_view=payment_view,
        costs=cost_breakdown(shipments, overview["delivered_cod"], courier_filter) if payment_view == "costs" else None,
    )


@app.get("/payments/cheques.csv")
def export_payments_cheques():
    with payment_refresh_lock:
        dashboard = payment_refresh_state["dashboard"]
    if not dashboard or "allocation_totals" not in dashboard:
        return "Cheque allocations are unavailable. Open Payments and wait for the refresh.", 503
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Cheque / Settlement", "Date", "Original amount (PKR)", "Muneeb's Share (PKR)",
                     "Split Share (PKR)", "Unmatched (PKR)", "Reconciliation difference (PKR)", "Status", "Allocation",
                     "Loan adjustment (PKR)", "Reported cheque amount (PKR)"])
    def safe_cell(value):
        text = str(value or "")
        return "'" + text if text.lstrip().startswith(("=", "+", "-", "@")) else text

    for cheque in dashboard["cheques"]:
        allocation = cheque.get("allocation")
        cheque_id = safe_cell(_payment_identifier(cheque, ALLOCATION_CHEQUE_KEYS))
        cheque_date = safe_cell(_payment_identifier(cheque, ("cheque_date", "settlement_date", "payment_date", "created_at")))
        if cheque.get("loan_advance"):
            writer.writerow([cheque_id, cheque_date, f'{cheque["loan_advance"] / 100:.2f}', "", "", "", "",
                             "Disbursed", "Loan advance", "", f'{cheque["loan_advance"] / 100:.2f}'])
            continue
        if not allocation:
            continue
        writer.writerow([
            cheque_id, cheque_date,
            *[f"{allocation[field] / 100:.2f}" for field in ("total", "muneeb", "split", "unmatched", "difference")],
            safe_cell(_payment_identifier(cheque, ("status", "settlement_status"))),
            "Loan offset" if cheque.get("loan_adjusted") else ("Received" if allocation["period"] == "paid" else "Expected"),
            f'{cheque["loan_adjusted"] / 100:.2f}' if cheque.get("loan_adjusted") else "",
            f'{cents(cheque["reported_amount"]) / 100:.2f}' if cheque.get("reported_amount") is not None else "",
        ])
    return output.getvalue(), 200, {
        "Content-Type": "text/csv; charset=utf-8",
        "Content-Disposition": 'attachment; filename="digidokaan-cheque-allocations.csv"',
        "Cache-Control": "no-store",
    }


def _digidokaan_rows(payload):
    data = (payload or {}).get("data") if isinstance(payload, dict) else None
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and isinstance(data.get("data"), list):
        return data["data"]
    return []


def _payment_identifier(row, keys):
    for key in keys:
        value = str((row or {}).get(key) or "").strip()
        if value:
            return value
    return ""


def build_unsettled_shipment_review(shipments, today=None):
    """List dispatched COD shipments that still need a paid-cheque match."""
    pakistan = pytz.timezone("Asia/Karachi")
    if today is None:
        today = datetime.now(pakistan).date()
    dated = []
    missing_date = 0
    for row in shipments:
        if row["payment_status"] == "Paid" or row["cod"] <= 0 or not row["tracking_no"]:
            continue
        statuses = [row.get("order_status"), row.get("live_courier_status")]
        if status_contains_any(statuses, RETURN_COURIER_MARKERS + (
            "RETURN -", "RETURNED", "CANCELLED", "CANCELED",
        )):
            continue
        if not status_contains_any(statuses, DISPATCH_COURIER_MARKERS + (
            "DISPATCHED", "PICKED AT", "PICKED UP", "ARRIVED AT DESTINATION",
            "PENDING AT DESTINATION", "FORWARDED", "INTER TRANSFER",
        ) + FAILED_DELIVERY_MARKERS):
            continue
        date_source = "Dispatch date"
        day = shipment_day(row.get("dispatch_date"))
        if day is None:
            date_source = "Order date"
            day = shipment_day(row.get("order_date"))
        if day is None:
            missing_date += 1
            continue
        age = (today - day).days
        dated.append({
            **row, "review_date": day.isoformat(), "date_source": date_source, "age": age,
        })
    dated.sort(key=lambda row: row["review_date"])
    return {
        "oldest": dated[0] if dated else None,
        "latest": dated[-1] if dated else None,
        "overdue": [row for row in dated if row["age"] >= 30],
        "confirmed_overdue": sum(row["age"] >= 30 and row["date_source"] == "Dispatch date" for row in dated),
        "estimated_dates": sum(row["date_source"] == "Order date" for row in dated),
        "missing_date": missing_date,
    }


async def fetch_payment_live_tracking_statuses(client, payments):
    """Fetch direct courier truth for ledger shipments DigiDokaan still calls active."""
    candidates = {}
    rows = list(_digidokaan_rows((payments or {}).get("ledger") or {}))
    for cheque in (payments or {}).get("cheques") or []:
        rows.extend(_digidokaan_rows((cheque or {}).get("shipments") or {}))
    paid_numbers = {
        _payment_identifier(row, ALLOCATION_TRACKING_KEYS)
        for cheque in payments.get("cheques", [])
        if str(cheque.get("status") or "").casefold() == "paid"
        for row in _digidokaan_rows(cheque.get("shipments"))
        if str(row.get("payment_type") or row.get("payment_mode") or "").strip().upper() in {"COD", "COD PAYMENT", "CASH ON DELIVERY"}
        and parse_money(row.get("amount")) > 0
    }
    for row in rows:
        tracking_number = _payment_identifier(row, ("tracking_no", "tracking_number", "consignment_no"))
        digidokaan_status = str(row.get("order_status") or row.get("courier_status") or "").strip()
        bucket = normalize_status_bucket(digidokaan_status)
        if not tracking_number or bucket == "RETURNED TO SHIPPER" or (bucket == "Delivered" and tracking_number in paid_numbers):
            continue
        if is_digidokaan_tracking_number(tracking_number) or is_tcs_tracking_number(tracking_number):
            candidates[tracking_number] = digidokaan_status
    if not candidates:
        return {}
    semaphore = asyncio.Semaphore(20)

    async def lookup(tracking_number):
        async with semaphore:
            if is_tcs_tracking_number(tracking_number):
                history = await fetch_tcs_tracking_history(client, tracking_number)
                status = (history[-1].get("ProcessDescForPortal") if history
                          else await fetch_tcs_tracking_status(client, tracking_number))
            else:
                snapshot = await fetch_resolved_tracking_snapshot(client, tracking_number)
                history, status = snapshot["history"], snapshot["status"]
            dispatch_days, delivery_days = [], []
            for event in history:
                day = shipment_day(event.get("TransactionDate"))
                label = event.get("ProcessDescForPortal")
                if not day or not label:
                    continue
                if status_contains_any([label], DISPATCH_COURIER_MARKERS):
                    dispatch_days.append(day)
                if normalize_status_bucket(label) == "Delivered":
                    delivery_days.append(day)
            return {"status": status or "", "dispatch_date": min(dispatch_days).isoformat() if dispatch_days else "",
                    "delivery_date": min(delivery_days).isoformat() if delivery_days else ""}

    results = await asyncio.gather(*(lookup(number) for number in candidates), return_exceptions=True)
    return {
        number: update for number, update in zip(candidates, results) if isinstance(update, dict)
    }


def build_digidokaan_payment_dashboard(payments, operational_metrics=None, shopify_orders=None, live_tracking_statuses=None):
    balance = payments.get("balance") or {}
    ledger = payments.get("ledger") or {}
    ledger_rows = _digidokaan_rows(ledger)
    cheque_rows = payments.get("cheques") if isinstance(payments.get("cheques"), list) else []
    cheque_keys = ("cheque_no", "cheque_number", "settlement_id", "payment_id", "batch_id")

    cheque_by_id = {}
    for cheque in cheque_rows:
        cheque_id = _payment_identifier(cheque, cheque_keys)
        if cheque_id:
            cheque_by_id[cheque_id.casefold()] = cheque

    # Cheque details contain the paid shipment ledger lines. Merge them into
    # the open ledger and annotate duplicates, instead of adding their COD and
    # charges twice.
    merged_rows = {}
    def row_signature(row):
        return (
            str(row.get("tracking_no") or "").strip(), str(row.get("order_no") or "").strip(),
            str(row.get("payment_type") or row.get("payment_mode") or "").strip().casefold(),
            str(row.get("amount") or "0"), str(row.get("sub_amount") or "0"),
        )
    for row in ledger_rows:
        merged_rows[row_signature(row)] = dict(row)
    for cheque in cheque_rows:
        for row in _digidokaan_rows(cheque.get("shipments") or {}):
            annotated = dict(row)
            annotated["cheque_no"] = cheque.get("cheque_no")
            annotated["cheque_status"] = cheque.get("status")
            merged_rows[row_signature(row)] = annotated
    ledger_rows = list(merged_rows.values())

    grouped = {}
    for index, row in enumerate(ledger_rows):
        tracking = _payment_identifier(row, ("tracking_no", "tracking_number", "consignment_no"))
        order_no = _payment_identifier(row, ("order_no", "external_reference_no", "reference_no"))
        key = tracking or order_no or f"ledger-{index}"
        group = grouped.setdefault(key, {
            "order_no": order_no, "reference": str(row.get("external_reference_no") or "").strip(),
            "tracking_no": tracking, "order_date": str(row.get("order_date") or "").strip(),
            "order_status": str(row.get("order_status") or "").strip(), "price": 0.0, "rows": [],
        })
        group["rows"].append(row)
        for field, keys in (("dispatch_date", ("dispatch_date", "dispatched_at", "pickup_date")),
                            ("delivery_date", ("delivery_date", "delivered_at", "delivered_on"))):
            date_value = _payment_identifier(row, keys)
            if date_value:
                group[field] = date_value
        group["price"] = max(group["price"], parse_money(row.get("price"), 0))
        for field, value in (("tracking_no", tracking), ("order_no", order_no), ("reference", str(row.get("external_reference_no") or "").strip()), ("order_date", str(row.get("order_date") or "").strip()), ("order_status", str(row.get("order_status") or "").strip())):
            if value:
                group[field] = value

    cod_entry_types = {"COD", "COD PAYMENT", "CASH ON DELIVERY"}
    paid_statuses = {"paid", "cleared", "completed", "disbursed", "transferred", "success"}
    pending_words = ("pending", "ready", "processing", "generated", "issued", "scheduled")
    shipments = []
    for group in grouped.values():
        cod = 0.0
        has_cod_entry = False
        deductions = 0.0
        courier_deductions = 0.0
        withholding_tax = 0.0
        payment_cheque_id = ""
        settlement_status = ""
        payment_entry_type = ""
        confirmed_cod_match = False
        entry_types = []
        charge_amounts = {}
        for row in group.pop("rows"):
            entry_type = str(row.get("payment_type") or row.get("payment_mode") or "").strip().upper()
            if entry_type and entry_type not in entry_types:
                entry_types.append(entry_type)
            amount = parse_money(row.get("amount"), 0)
            charge = parse_money(row.get("sub_amount"), 0)
            if entry_type in cod_entry_types:
                has_cod_entry = has_cod_entry or row.get("amount") not in (None, "")
                cod += amount
            else:
                deduction_value = abs(charge) if charge else (abs(amount) if amount < 0 else 0.0)
                deductions += deduction_value
                if deduction_value:
                    code = entry_type or "UNSPECIFIED"
                    charge_amounts[code] = charge_amounts.get(code, 0) + cents(deduction_value)
                if any(marker in entry_type for marker in ("WHT", "TAX", "WITHHOLD")):
                    withholding_tax += deduction_value
                else:
                    courier_deductions += deduction_value
            row_cheque_id = _payment_identifier(row, cheque_keys)
            if row_cheque_id and entry_type in cod_entry_types and amount > 0:
                cheque = cheque_by_id.get(row_cheque_id.casefold(), {})
                row_status = str(
                    cheque.get("status") or cheque.get("settlement_status") or
                    row.get("cheque_status") or row.get("settlement_status") or row.get("payment_status") or ""
                ).strip()
                row_is_paid = row_status.casefold() in paid_statuses
                if confirmed_cod_match and not row_is_paid:
                    continue
                payment_cheque_id = row_cheque_id
                settlement_status = row_status
                payment_entry_type = entry_type
                confirmed_cod_match = row_is_paid
        normalized_status = settlement_status.casefold()
        explicitly_unpaid = "unpaid" in normalized_status or "not paid" in normalized_status
        if explicitly_unpaid:
            payment_status = "Not paid"
        elif confirmed_cod_match:
            payment_status = "Paid"
        elif payment_cheque_id:
            payment_status = "Pending cheque" if not normalized_status or any(word in normalized_status for word in pending_words) else "Unconfirmed"
        else:
            payment_status = "No confirmed cheque match"
        # For open shipments DigiDokaan's order price is the gross customer COD;
        # its ledger amount may still be absent or adjusted. Settled rows retain
        # the explicit COD ledger amount used by their cheque calculation.
        effective_cod = cod
        if not has_cod_entry and group.get("price", 0) > 0:
            effective_cod = group["price"]
        group.update({
            "cod": round(effective_cod, 2), "deductions": round(deductions, 2),
            "courier_deductions": round(courier_deductions, 2),
            "withholding_tax": round(withholding_tax, 2),
            "charge_amounts": charge_amounts,
            "net": round(effective_cod - deductions, 2), "entry_types": ", ".join(entry_types),
            "cheque_no": payment_cheque_id, "cheque_status": settlement_status,
            "payment_entry_type": payment_entry_type,
            "live_courier_status": str((live_tracking_statuses or {}).get(group.get("tracking_no")) or "").strip(),
            "payment_status": payment_status,
        })
        shipments.append(group)

    total_cod = parse_money(ledger.get("total_order_price"), parse_money(ledger.get("total_cod"), sum(row["cod"] for row in shipments)))
    total_courier_deductions = round(sum(row["courier_deductions"] for row in shipments), 2)
    total_withholding_tax = round(sum(row["withholding_tax"] for row in shipments), 2)
    total_deductions = round(total_courier_deductions + total_withholding_tax, 2)
    paid_shipments = [row for row in shipments if row["payment_status"] == "Paid"]
    for row in shipments:
        reported = normalize_status_bucket(row.get("order_status"))
        courier = normalize_status_bucket(row.get("live_courier_status"))
        if "RETURNED TO SHIPPER" in {reported, courier}:
            row["reconciled_status"] = "RETURNED TO SHIPPER"
        else:
            row["reconciled_status"] = "Delivered" if "Delivered" in {reported, courier} else reported
    deducted_shipments = [row for row in shipments if row["deductions"] > 0]
    courier_deducted_shipments = [row for row in shipments if row["courier_deductions"] > 0]
    tax_deducted_shipments = [row for row in shipments if row["withholding_tax"] > 0]
    # Only COD/payment cheques settle the merchant receivable. Cheques for
    # delivery charges and withholding taxes are deductions, not customer COD.
    received = round(sum(max(row["net"], 0) for row in paid_shipments), 2)
    ledger_balance = ledger.get("total_balance")
    if ledger_balance is not None and ledger_balance != "":
        ledger_balance = parse_money(ledger_balance)
    else:
        ledger_balance = None
    combined_cheques = [
        {**row, "reported_amount": row.get("amount") if row.get("amount") is not None
         else row.get("cheque_amount", row.get("settlement_amount"))}
        for row in cheque_rows
    ]
    known_cheques = {_payment_identifier(row, cheque_keys).casefold() for row in combined_cheques if _payment_identifier(row, cheque_keys)}
    for row in ledger_rows:
        cheque_id = _payment_identifier(row, cheque_keys)
        if cheque_id and cheque_id.casefold() not in known_cheques:
            combined_cheques.append({
                "cheque_no": cheque_id,
                "cheque_date": row.get("cheque_date") or row.get("settlement_date") or row.get("payment_date"),
                "cheque_amount": row.get("cheque_amount") or row.get("settlement_amount"),
                "reported_amount": row.get("cheque_amount") or row.get("settlement_amount"),
                "status": row.get("cheque_status") or row.get("settlement_status") or row.get("payment_status") or "Unconfirmed",
            })
            known_cheques.add(cheque_id.casefold())

    # DigiDokaan frequently omits amount/date from the cheque-list header even
    # though every settled ledger line carries the cheque identifier. Rebuild
    # the cheque total from its COD and deduction rows rather than displaying 0.
    for cheque in combined_cheques:
        cheque_id = _payment_identifier(cheque, cheque_keys)
        if not cheque_id:
            continue
        matching_rows = [
            row for row in ledger_rows
            if _payment_identifier(row, cheque_keys).casefold() == cheque_id.casefold()
        ]
        if parse_money(cheque.get("amount") or cheque.get("cheque_amount"), 0) <= 0 and matching_rows:
            cheque_cod = 0.0
            cheque_deductions = 0.0
            for row in matching_rows:
                entry_type = str(row.get("payment_type") or row.get("payment_mode") or "").strip().upper()
                amount = parse_money(row.get("amount"), 0)
                charge = parse_money(row.get("sub_amount"), 0)
                if entry_type in cod_entry_types:
                    cheque_cod += amount
                elif amount < 0 and not charge:
                    cheque_deductions += abs(amount)
                cheque_deductions += abs(charge)
            cheque["amount"] = round(max(cheque_cod - cheque_deductions, 0), 2)
        if not (cheque.get("cheque_date") or cheque.get("settlement_date") or cheque.get("payment_date")):
            dated_row = next((row for row in matching_rows if row.get("cheque_date") or row.get("settlement_date") or row.get("payment_date")), None)
            if dated_row:
                cheque["cheque_date"] = dated_row.get("cheque_date") or dated_row.get("settlement_date") or dated_row.get("payment_date")

    gross_shipments = [row for row in shipments if row.get("price", 0) > 0 or row.get("cod", 0) > 0]
    gross_cod = round(sum(row.get("price", 0) or row.get("cod", 0) for row in gross_shipments), 2)
    dispatched_count = len(shipments)
    gross_count = len(gross_shipments)
    delivered_shipments = [row for row in shipments if row["reconciled_status"] == "Delivered"]
    ready_shipments = [row for row in delivered_shipments if row["payment_status"] != "Paid"]
    stale_delivered_shipments = [
        row for row in shipments
        if row["reconciled_status"] == "Delivered"
        and normalize_status_bucket(row.get("live_courier_status")) == "Delivered"
        and normalize_status_bucket(row.get("order_status")) != "Delivered"
    ]
    stale_unmatched = [row for row in stale_delivered_shipments if row["payment_status"] != "Paid"]
    stale_outstanding = round(sum(max(row["cod"], 0) for row in stale_unmatched), 2)
    returned_tracking = {row["tracking_no"] for row in shipments if row["reconciled_status"] == "RETURNED TO SHIPPER"}
    paid_tracking = {str(row.get("tracking_no") or "").strip() for row in paid_shipments if row.get("tracking_no")}
    paid_references = {
        str(row.get("reference") or row.get("order_no") or "").strip()
        for row in paid_shipments if row.get("reference") or row.get("order_no")
    }
    ledger_tracking = {str(row.get("tracking_no") or "").strip() for row in shipments if row.get("tracking_no")}
    ledger_references = {
        str(row.get("reference") or row.get("order_no") or "").strip()
        for row in shipments if row.get("reference") or row.get("order_no")
    }
    # Ready for payout is a separate provider balance without shipment-level matching.
    live_outstanding_value = round(sum(max(row["cod"], 0) for row in ready_shipments), 2)
    live_outstanding_count = len(ready_shipments)
    reconciled_ready_rows = set()
    if shopify_orders is not None:
        for order in shopify_orders or []:
            financial_status = str(order.get("financial_status") or "").strip().casefold().replace(" ", "_")
            if financial_status in PAID_FINANCIAL_STATUSES or normalize_status_bucket(order.get("status")) != "Delivered":
                continue
            reference = str(order.get("order_num") or order.get("order_id") or "").strip()
            tracking_numbers = {
                str(item.get("tracking_number") or "").strip()
                for item in order.get("line_items") or []
                if (
                    is_digidokaan_tracking_number(item.get("tracking_number"))
                    or is_tcs_tracking_number(item.get("tracking_number"))
                )
            }
            if not tracking_numbers or reference in paid_references or tracking_numbers.issubset(paid_tracking):
                continue
            unsettled_tracking = tracking_numbers - paid_tracking - returned_tracking
            if not unsettled_tracking:
                continue
            amount = parse_money(order.get("current_total_price", order.get("total_price", 0)), 0)
            if tracking_numbers != unsettled_tracking:
                subtotal = parse_money(order.get("current_subtotal_price", order.get("subtotal_price", 0)), 0)
                unsettled_subtotal = sum(
                    parse_money(item.get("unit_price"), 0) * parse_int(item.get("quantity"), 0)
                    for item in order.get("line_items") or []
                    if str(item.get("tracking_number") or "").strip() in unsettled_tracking
                )
                amount = amount * unsettled_subtotal / subtotal if subtotal > 0 else 0
            matched_ready = [
                row for row in ready_shipments
                if normalize_status_bucket(row.get("order_status")) == "Delivered"
                and (
                    str(row.get("tracking_no") or "").strip() in unsettled_tracking
                    or (
                        reference and reference in {str(row.get("reference") or "").strip(), str(row.get("order_no") or "").strip()}
                    )
                )
            ]
            fresh_matches = [row for row in matched_ready if id(row) not in reconciled_ready_rows]
            if fresh_matches:
                live_outstanding_value += max(amount, 0) - sum(max(row["cod"], 0) for row in fresh_matches)
                reconciled_ready_rows.update(id(row) for row in fresh_matches)
                continue
            if reference in ledger_references or tracking_numbers.issubset(ledger_tracking):
                continue
            live_outstanding_value += max(amount, 0)
            live_outstanding_count += 1
        live_outstanding_value = round(live_outstanding_value, 2)
    ready_for_payout_value = balance.get("deliver_orders_payments")
    if ready_for_payout_value is not None and ready_for_payout_value != "":
        ready_for_payout_value = parse_money(ready_for_payout_value)
    else:
        ready_for_payout_value = None
    def gross_value(rows):
        return round(sum(row["price"] or row["cod"] for row in rows), 2)

    delivered_cod_rows = [row for row in gross_shipments if row["reconciled_status"] == "Delivered"]
    returned_cod_rows = [row for row in gross_shipments if row["reconciled_status"] == "RETURNED TO SHIPPER"]
    undelivered_cod_rows = [
        row for row in gross_shipments if row["reconciled_status"] not in {"Delivered", "RETURNED TO SHIPPER"}
    ]
    stale_cod_rows = [row for row in stale_delivered_shipments if row["price"] > 0 or row["cod"] > 0]
    stale_paid_cod = gross_value(row for row in stale_cod_rows if row["payment_status"] == "Paid")
    cards = [
        {"label": "Gross COD", "value": gross_cod, "count": gross_count, "note": "COD shipments across delivered, returned and other statuses"},
        {"label": "Total shipments", "value": dispatched_count, "count": dispatched_count, "note": f"PKR {gross_cod:,.2f} combined gross COD", "count_primary": True},
        {"label": "Payment received", "value": received, "count": len(paid_shipments), "note": "shipments linked to paid cheques, net of recorded deductions"},
        {"label": "Outstanding payment", "value": live_outstanding_value, "count": live_outstanding_count,
         "note": "delivered COD records without a confirmed paid cheque",
         "breakdown": [
             ("DigiDokaan status stale", stale_outstanding),
             ("Other delivered COD", round(live_outstanding_value - stale_outstanding, 2)),
         ]},
        {"label": "Ready for payout", "value": ready_for_payout_value, "count": None, "note": "DigiDokaan API reported ready-to-pay balance"},
        {"label": "Unsettled delivered · DigiDokaan stale", "value": stale_outstanding,
         "count": sum(row["payment_status"] != "Paid" for row in stale_cod_rows),
         "note": "courier-confirmed shipments included in Outstanding Payment",
         "breakdown": [("All stale deliveries (gross COD)", gross_value(stale_cod_rows)),
                       ("Paid-cheque matches excluded (gross COD)", stale_paid_cod)]},
        {"label": "Courier deductions", "value": total_courier_deductions, "count": len(courier_deducted_shipments), "note": "delivery, insurance, reserve and other courier charges"},
        {"label": "Withholding tax", "value": total_withholding_tax, "count": len(tax_deducted_shipments), "note": "sales-tax and income-tax deductions"},
        {"label": "Total deductions", "value": total_deductions, "count": len(deducted_shipments), "note": "courier deductions plus withholding tax"},
        {"label": "Effective deduction", "value": (total_deductions / gross_cod * 100) if gross_cod else 0, "count": None, "note": "of gross COD", "percent": True},
        {"label": "Delivered COD", "value": gross_value(delivered_cod_rows), "count": len(delivered_cod_rows), "note": "COD shipments delivered, including courier-confirmed updates"},
        {"label": "Returned value", "value": gross_value(returned_cod_rows), "count": len(returned_cod_rows), "note": "COD shipments returned to shipper"},
        {"label": "Undelivered value", "value": gross_value(undelivered_cod_rows), "count": len(undelivered_cod_rows), "note": "COD shipments without confirmed delivery or completed return"},
        {"label": "Settlement API balance", "value": ledger_balance, "count": None, "note": "Reported by DigiDokaan’s settlement API. Merchant Ledger balance is shown in DigiDokaan."},
    ]
    return {"cards": cards, "shipments": shipments, "cheques": combined_cheques}


def build_payment_operational_metrics():
    buckets = {
        "all": [], "dispatched": [], "in_transit": [], "delivered": [],
        "attention": [], "unbooked": [], "paid": [], "unpaid": [],
    }
    for order in order_details:
        statuses = {normalize_status_bucket(item.get("status")) for item in order.get("line_items", [])}
        financial_status = str(order.get("financial_status") or "").strip().lower()
        buckets["all"].append(order)
        if statuses and statuses != {"Un-Booked"}:
            buckets["dispatched"].append(order)
        if statuses & {"Booked", "Picked From Shipper", "Arrived At Origin", "Arrived at TCS Facility", "Delivery In Transit", "Out For Delivery"}:
            buckets["in_transit"].append(order)
        if "Delivered" in statuses:
            buckets["delivered"].append(order)
        if statuses & {"Undelivered", "Being Return", "Partially Delivered", "RETURNED TO SHIPPER"}:
            buckets["attention"].append(order)
        if not statuses or statuses == {"Un-Booked"}:
            buckets["unbooked"].append(order)
        buckets["paid" if financial_status in PAID_FINANCIAL_STATUSES else "unpaid"].append(order)

    def metric(key, label, description):
        orders = buckets[key]
        return {
            "key": key,
            "label": label,
            "count": len(orders),
            "value": round(sum(parse_money(order.get("total_price"), 0) for order in orders), 2),
            "description": description,
        }

    dispatched_unpaid = [
        order for order in buckets["dispatched"]
        if str(order.get("financial_status") or "").strip().lower() not in PAID_FINANCIAL_STATUSES
    ]
    return [
        metric("all", "Loaded Shopify orders", "All Shopify orders currently loaded in the dashboard."),
        metric("dispatched", "Dispatched orders", "Orders with a courier booking or later tracking status."),
        {"key": "dispatched_cod", "label": "Dispatched COD", "count": len(dispatched_unpaid), "value": round(sum(parse_money(order.get("total_price"), 0) for order in dispatched_unpaid), 2), "description": "Unpaid dispatched orders; this is the expected COD price."},
        metric("in_transit", "In transit", "Booked, picked-up, or out-for-delivery orders."),
        metric("delivered", "Delivered", "Orders with at least one delivered shipment."),
        metric("attention", "Needs attention", "Undelivered, returning, returned, or partially delivered orders."),
        metric("unbooked", "Not dispatched", "Orders without an active courier booking."),
        metric("paid", "Shopify paid", "Orders Shopify currently reports as paid or partially paid."),
        metric("unpaid", "Shopify unpaid", "Orders Shopify currently reports as unpaid."),
    ]


@app.route('/api/shipper-advice', methods=['POST'])
def post_shipper_advice():
    return submit_portal_shipper_advice(request.get_json(silent=True) or {})


def submit_portal_shipper_advice(data, expected_key=None):
    tracking_number = "".join(ch for ch in str(data.get("tracking_number") or "") if ch.isdigit())
    advice_status = str(data.get("advice_status") or "").strip().casefold()
    remarks = str(data.get("remarks") or "").strip()[:500]
    if not tracking_number or advice_status not in {"reattempt", "return"} or not remarks:
        return jsonify({"success": False, "error": "Tracking number, action and remarks are required."}), 400

    async def submit():
        async with aiohttp.ClientSession() as client:
            pending = visible_shipper_advice_rows(await fetch_pending_shipper_advice(client))
            shipment = next(
                (row for row in pending if str(row.get("tracking_no") or "").strip() == tracking_number),
                None,
            )
            if not shipment or (expected_key and advice_request_key(shipment) != expected_key):
                raise ValueError("This shipment is no longer awaiting that advice.")
            if advice_status == "return" and not admin_portal_is_authenticated():
                key = advice_request_key(shipment)
                status = await asyncio.to_thread(create_employee_action_request, f"courier:{key}", {
                    "kind": "courier_return", "source": "DigiDokaan", "advice_key": key,
                    "tracking_number": tracking_number, "order_id": shipment.get("external_reference_no") or tracking_number,
                    "requested_status": "Courier return", "requested_by": employee_actor(), "remarks": remarks,
                    "customer_name": shipment.get("customer_name") or shipment.get("consignee_name") or "",
                })
                return None, {"status": status}
            result = await submit_shipper_advice(
                client,
                tracking_number,
                shipment.get("gateway_id"),
                advice_status,
                remarks,
            )
            return result, shipment

    try:
        result, shipment = asyncio.run(submit())
        if result is None:
            return jsonify({"success": True, "approval_required": True, "message": "Return sent to admin for approval."})
        request_key = advice_request_key(shipment)
        shipper_advice_action_cache.add(request_key)
        if not save_shipper_advice_action(request_key, tracking_number, advice_status, remarks):
            print(f"Shipper advice {tracking_number} was accepted, but its acknowledgement could not be persisted")
        return jsonify({
            "success": True,
            "message": result.get("msg") or result.get("message") or "Shipper advice submitted successfully.",
        })
    except ValueError as error:
        return jsonify({"success": False, "error": str(error)}), 409
    except Exception as error:
        print(f"Could not submit DigiDokaan shipper advice: {error}")
        return jsonify({"success": False, "error": str(error)}), 502


@shopify_api_retry
def fetch_initial_shopify_orders(start_date):
    return shopify.Order.find(limit=250, order="created_at DESC", created_at_min=start_date)


@shopify_api_retry
def fetch_next_shopify_orders_page(orders):
    return orders.next_page()


async def getShopifyOrders(on_page=None):
    start_date = datetime(2024, 9, 1).isoformat()
    order_details = []
    total_start_time = time.time()

    try:
        orders = fetch_initial_shopify_orders(start_date)
    except Exception as e:
        print(f"Error fetching orders: {e}")
        return []

    async with aiohttp.ClientSession() as session:
        while True:
            if on_page:
                dates = {
                    ref: order.created_at
                    for order in orders
                    if (ref := order_reference(getattr(order, "name", None)))
                    and shopify_order_day(getattr(order, "created_at", None))
                }
                try:
                    await asyncio.to_thread(merge_app_setting_json_object, SETTLEMENT_ORDER_DATES_KEY, dates)
                except Exception:
                    app.logger.warning("Could not archive Shopify order dates for cheque allocation", exc_info=True)
            tasks = []
            for order in orders:
                if getattr(order, "cancelled_at", None):
                    remove_cancelled_dashboard_order(order.id)
                elif str(order.id) not in cancelled_dashboard_order_ids:
                    tasks.append(safe_process_order(session, order))
            results = await asyncio.gather(*tasks, return_exceptions=True)

            for result in results:
                if isinstance(result, Exception):
                    print(f"Error processing an order: {result}")
                elif result is not None:
                    order_details.append(result)

            # Make each completed Shopify page visible immediately. A slow
            # later page or courier service must not leave the dashboard at
            # zero until the entire historical catalogue has finished.
            if on_page and order_details:
                on_page(list(order_details))

            try:
                if not orders.has_next_page():
                    break

                time.sleep(1.0)
                orders = fetch_next_shopify_orders_page(orders)

            except Exception as e:
                print(f"Error fetching next page: {e}")
                break

    order_details = enrich_orders_with_protected_customer_data(order_details)
    total_end_time = time.time()
    print(f"Processed {len(order_details)} orders in {total_end_time - total_start_time:.2f} seconds")
    return order_details


def adjust_to_shopify_timezone(from_date, to_date):
    from_date = datetime.strptime(from_date, "%Y-%m-%d").replace(hour=0, minute=0, second=0)
    to_date = datetime.strptime(to_date, "%Y-%m-%d").replace(hour=23, minute=59, second=59)
    from_date_gmt_plus_5 = from_date.strftime('%Y-%m-%dT%H:%M:%S+05:00')
    to_date_gmt_plus_5 = to_date.strftime('%Y-%m-%dT%H:%M:%S+05:00')
    return from_date_gmt_plus_5, to_date_gmt_plus_5


async def getShopifyOrderswithDates(start_date: str, end_date: str):
    order_details = []

    try:
        orders = shopify.Order.find(
            limit=50,
            order="created_at DESC",
            created_at_min=start_date,
            created_at_max=end_date,
            status='any'
        )
    except Exception as e:
        print(f"Error fetching orders: {e}")
        return []

    async with aiohttp.ClientSession() as session:
        while True:
            tasks = [process_order(session, order) for order in orders]
            results = await asyncio.gather(*tasks, return_exceptions=True)

            for result in results:
                if isinstance(result, Exception):
                    print(f"Error processing: {result}")
                elif result is not None:
                    order_details.append(result)

            try:
                if not orders.has_next_page():
                    break

                time.sleep(1.0)
                orders = orders.next_page()
            except Exception as e:
                print(f"Error fetching next page: {e}")
                break

    return enrich_orders_with_protected_customer_data(order_details)


@app.route('/fetch-orders', methods=['POST'])
def fetch_orders():
    data = request.get_json()
    from_date = data.get('fromDate')
    to_date = data.get('toDate')
    from_date_utc, to_date_utc = adjust_to_shopify_timezone(from_date, to_date)

    orders = asyncio.run(getShopifyOrderswithDates(from_date_utc, to_date_utc))
    total_sales = 0.0
    for order in orders:
        try:
            total_sales += float(order['total_price'])
        except:
            pass

    return jsonify({
        'orders': orders,
        'total_sales': total_sales,
        'total_cost': 0.0
    })


def remove_cancelled_dashboard_order(order_id):
    global order_details
    cancelled_id = str(order_id)
    with tracking_refresh_lock:
        cancelled_dashboard_order_ids.add(cancelled_id)
        order_details = [
            order for order in order_details
            if str(order.get("id") or order.get("shopify_id")) != cancelled_id
        ]


CANCELLATION_TAGS = {"returned", "return submitted", "return received", "claim received", "cancelled", "canceled"}


def queue_employee_cancellation(order, source, resource_id, tag, warehouse=""):
    customer = order.get("customer_details") or {}
    item = next(iter(order.get("line_items") or order.get("items") or []), {})
    status = create_employee_action_request(f"order:{source}:{resource_id}", {
        "kind": "cancel_order", "source": source, "shopify_id": str(resource_id),
        "order_id": str(order.get("order_num") or order.get("order_id") or resource_id),
        "requested_status": tag, "warehouse": warehouse, "requested_by": employee_actor(),
        "customer_name": customer.get("name") or order.get("customer_name") or "",
        "item_title": item.get("product_title") or item.get("title") or "",
        "item_image": item.get("image_src") or item.get("image") or "",
    })
    return "Already approved." if status == "approved" else "Sent to admin for approval."


def queue_shopify_cancellation(resource_id, tag, warehouse=""):
    order = find_cached_order(resource_id)
    if not order:
        raise ValueError("Order is no longer in the order queue.")
    return queue_employee_cancellation(order, "shopify", resource_id, tag, warehouse)


def apply_employee_action(payload):
    if payload["kind"] == "create_order":
        result = create_portal_order_once(payload["order_payload"])
        refresh_created_portal_order(result)
        return f'{result["order_name"] or "Shopify order"} created.'
    if payload["kind"] == "courier_return":
        response = submit_portal_shipper_advice({
            "tracking_number": payload["tracking_number"], "advice_status": "return", "remarks": payload["remarks"],
        }, expected_key=payload["advice_key"])
        result = (response[0] if isinstance(response, tuple) else response).get_json()
        if not result.get("success"):
            raise ValueError(result.get("error") or "Courier did not accept the return.")
        return result["message"]

    resource_id, source = payload["shopify_id"], payload["source"]
    if source == "shopify":
        cancel_order(resource_id)
        remove_cancelled_dashboard_order(resource_id)
    if not apply_employee_portal_order_tag(source, resource_id, payload["requested_status"]):
        raise RuntimeError("Could not save the order's return or cancellation tag.")
    if payload.get("warehouse") and not apply_employee_portal_order_tag(source, resource_id, payload["warehouse"], include_date=False):
        raise RuntimeError("Could not save the warehouse tag.")
    return "Order cancelled and inventory restock requested." if source == "shopify" else "Aabroo return receipt recorded."


@app.route('/apply_tag', methods=['POST'])
def apply_tag():
    data = request.json
    order_id = data.get('order_id')
    tag = str(data.get('tag') or '').strip()

    if not order_id or not tag:
        return jsonify({"success": False, "error": "order_id and tag are required."}), 400

    if not admin_portal_is_authenticated():
        if tag.casefold() in CANCELLATION_TAGS:
            try:
                message = queue_shopify_cancellation(order_id, tag)
            except ValueError as error:
                return jsonify({"success": False, "error": str(error)}), 404
            except Exception:
                app.logger.exception("Could not queue employee cancellation")
                return jsonify({"success": False, "error": "Could not queue the request. Try again."}), 503
            return jsonify({"success": True, "approval_required": True, "message": message})
        if tag.casefold() not in {"delivered", "booked", "out for delivery", "being return", "confirmed", "call not attended"}:
            return jsonify({"success": False, "error": "This status is not available to staff."}), 403
        if not find_cached_order(order_id):
            return jsonify({"success": False, "error": "Order not found."}), 404

    if tag.casefold() in CANCELLATION_TAGS:
        try:
            cancel_order(order_id)
        except Exception as error:
            print(f"Could not resolve returned Shopify order {order_id}: {error}")
            return jsonify({"success": False, "error": str(error)}), 500
        remove_cancelled_dashboard_order(order_id)
        try:
            if not apply_shopify_order_tag(order_id, tag, include_date=True):
                raise RuntimeError("Shopify did not save the return tag")
        except Exception as error:
            print(f"Could not tag cancelled Shopify order {order_id}: {error}")
            return jsonify({
                "success": False, "remove_from_list": True,
                "error": "Shopify accepted the cancellation, but the dated tag could not be saved.",
            }), 502
        return jsonify({
            "success": True, "remove_from_list": True,
            "message": "Order cancelled and dated tag applied. Shopify was asked to restock tracked inventory.",
        })

    # Get today's date in YYYY-MM-DD format
    today_date = datetime.now().strftime('%Y-%m-%d')
    tag_with_date = f"{tag.strip()} ({today_date})"

    try:
        # Fetch the order
        order = shopify.Order.find(order_id)

        # If the tag is "Returned", cancel the order
        if tag.strip().lower() == "returned":
            # Attempt to cancel the order
            if order.cancel():
                print("Order Cancelled")
            else:
                print("Order Cancellation Failed")
        if tag.strip().lower() == "delivered":
            if order.close():
                print("Order Cloed")
            else:
                print("Order Closing Failed")

        # Process existing tags
        if order.tags:
            tags = [t.strip() for t in order.tags.split(", ")]  # Remove excess spaces
        else:
            tags = []

        # Remove a specific tag if needed (e.g., "Leopards Courier")
        if "Leopards Courier" in tags:
            tags.remove("Leopards Courier")

        # Add new tag if it doesn't already exist
        if tag_with_date not in tags:
            tags.append(tag_with_date)

        # Update the order with the new tags
        order.tags = ", ".join(tags)

        # Save the order
        if order.save():
            return jsonify({"success": True, "message": "Tag applied successfully."})
        else:
            return jsonify({"success": False, "error": "Failed to save order changes."})

    except Exception as e:
        print(f"Error: {e}")
        return jsonify({"success": False, "error": str(e)})


@app.route('/api/apply_bulk_tag', methods=['POST'])
def apply_bulk_tag():
    data = request.json
    order_ids_to_tag = data.get('order_ids', [])
    # Add 'DELIVERED' to the allowed list
    tag_type = data.get('tag_type')
    warehouse_tag = str(data.get('warehouse_tag') or '').strip()
    allowed_warehouse_tags = {'Azam Market', 'Engineer Town'}

    if (
        not isinstance(order_ids_to_tag, list) or not 1 <= len(order_ids_to_tag) <= 250
        or tag_type not in ['RETURNED', 'DISPATCHED', 'DELIVERED']
        or (tag_type in {'RETURNED', 'DISPATCHED'} and warehouse_tag not in allowed_warehouse_tags)
    ):
        return jsonify({"success": False, "error": "Invalid input."}), 400

    today_date = datetime.now().strftime('%Y-%m-%d')
    results = []

    staff = not admin_portal_is_authenticated()
    queued_count = 0
    for order_shopify_id in order_ids_to_tag:
        if staff and tag_type == "RETURNED":
            try:
                message = queue_shopify_cancellation(order_shopify_id, "Return Received", warehouse_tag)
                results.append({"id": order_shopify_id, "status": "success", "message": message})
                queued_count += 1
            except Exception:
                app.logger.warning("Could not queue a staff bulk return", exc_info=True)
                results.append({"id": order_shopify_id, "status": "failed", "message": "Could not queue approval."})
            continue
        if staff and not find_cached_order(order_shopify_id):
            results.append({"id": order_shopify_id, "status": "failed", "message": "Order not found."})
            continue
        try:
            # 1. FIX FOR BUG #2: Sleep to prevent 429 (Shopify Limit)
            time.sleep(1.0) # Increased to 1.0s to be safe

            base_tag = ""
            order = shopify.Order.find(order_shopify_id)

            if not order:
                results.append({'id': order_shopify_id, 'status': 'failed', 'message': 'Order not found.'})
                continue

            # Handle Tag Logic
            if tag_type == 'RETURNED':
                base_tag = "Return Received"
                # Optional: Cancel order if returned
                # order.cancel()
            elif tag_type == 'DISPATCHED':
                base_tag = "DISPATCHED"
            elif tag_type == 'DELIVERED':
                base_tag = "Delivered"
                # Archive/Close the order in Shopify
                try:
                    order.close()
                except:
                    pass

            final_tag = f"{base_tag} ({today_date})"

            tags = [t.strip() for t in order.tags.split(", ")] if order.tags else []

            # Remove conflicting tags if necessary
            if "Leopards Courier" in tags: tags.remove("Leopards Courier")

            if final_tag not in tags:
                tags.append(final_tag)
            if warehouse_tag and warehouse_tag not in tags:
                tags.append(warehouse_tag)

            order.tags = ", ".join(tags)

            if order.save():
                results.append({'id': order_shopify_id, 'status': 'success', 'message': f'Tag "{final_tag}" applied.'})
            else:
                results.append({'id': order_shopify_id, 'status': 'failed', 'message': 'Failed to save.'})

        except Exception as e:
            # Retry logic or error logging
            if "429" in str(e):
                time.sleep(2)
                results.append({'id': order_shopify_id, 'status': 'error', 'message': 'Rate Limit Hit'})
            else:
                results.append({'id': order_shopify_id, 'status': 'error', 'message': str(e)})

    return jsonify({
        'success': True,
        'tag_applied': tag_type,
        'queued_count': queued_count,
        'total_orders': len(order_ids_to_tag),
        'results': results
    }), 200


def _digits(value):
    return "".join(character for character in str(value or "") if character.isdigit())


def enrich_shipper_advice_orders(advice_rows, shopify_orders):
    """Attach the matching Shopify order summary without trusting a single identifier."""
    by_reference = {}
    by_tracking = {}
    for order in shopify_orders or []:
        reference = _digits(order.get("order_num") or order.get("order_id"))
        if reference:
            by_reference[reference] = order
        for item in order.get("line_items") or []:
            tracking = _digits(item.get("tracking_number"))
            if tracking and tracking != "0":
                by_tracking[tracking] = order

    enriched = []
    for raw_advice in advice_rows or []:
        advice = dict(raw_advice or {})
        reference = _digits(advice.get("external_reference_no") or advice.get("order_id"))
        tracking = _digits(advice.get("tracking_no"))
        order = by_reference.get(reference) or by_tracking.get(tracking)
        if order:
            matching_items = [
                item for item in (order.get("line_items") or [])
                if not tracking or _digits(item.get("tracking_number")) == tracking
            ] or list(order.get("line_items") or [])
            advice["shopify_order"] = {
                "order_num": order.get("order_num") or order.get("order_id") or reference,
                "total": parse_money(order.get("total_price"), 0),
                "display_total": format_currency_amount(order.get("total_price"), "PKR"),
                "items": [{
                    "title": item.get("product_title") or item.get("item_title") or "Product",
                    "image": item.get("image_src") or item.get("item_image") or "",
                    "quantity": parse_int(item.get("quantity"), 1),
                } for item in matching_items],
            }
        else:
            advice["shopify_order"] = None
        enriched.append(advice)
    return enriched


@app.post("/api/orders/shopify-search")
def shopify_order_lookup():
    payload = request.get_json(silent=True)
    term = payload.get("query") if isinstance(payload, dict) else None
    if not isinstance(term, str) or not 3 <= len(term.strip()) <= 160:
        return jsonify({"error": "Enter a search term between 3 and 160 characters."}), 400
    try:
        orders = load_shopify_order_cards(search_shopify_orders(term))
        if admin_portal_is_authenticated():
            for order in orders:
                order["order_link"] = shopify_order_admin_link(order["id"].removeprefix("live-"))
        cards = render_template("shopify_order_results.html", orders=orders) if orders else ""
        return jsonify({"orders": orders, "cards_html": cards})
    except (requests.RequestException, RuntimeError, ValueError):
        app.logger.warning("Live Shopify order lookup failed")
        return jsonify({"error": "Shopify search is temporarily unavailable. Try again."}), 502


@app.route("/")
def tracking_home():
    global order_details
    refresh_daraz_cache_if_needed()
    try:
        async def load_shipper_advice():
            async with aiohttp.ClientSession() as client:
                return await fetch_pending_shipper_advice(client)

        shipper_advice_orders = enrich_shipper_advice_orders(
            visible_shipper_advice_rows(asyncio.run(load_shipper_advice())),
            order_details,
        )
    except Exception as advice_error:
        print(f"Could not load DigiDokaan shipper advice: {advice_error}")
        shipper_advice_orders = []
    owner = admin_portal_is_authenticated()
    visible_orders = order_details if owner else [
        {**{key: order[key] for key in ("id", "order_num", "order_id", "created_at", "total_price", "financial_status",
                                       "status", "fulfillment_status", "tags", "line_items") if key in order},
         "customer_details": {key: (order.get("customer_details") or {}).get(key) for key in ("name", "phone", "city", "address")}}
        for order in order_details
    ]
    total_order_value = sum(parse_money(order.get("total_price", 0)) for order in visible_orders) if owner else 0
    return render_template(
        "track.html",
        order_details=visible_orders,
        darazOrders=daraz_orders,
        shipper_advice_orders=shipper_advice_orders,
        employee_approvals=build_employee_approval_items() if owner else [],
        total_order_value=total_order_value,
        abandoned_summary=get_abandoned_summary_safe(),
        delivery_followup_summary=get_delivery_followup_summary(),
    )


def refresh_tracking_in_background():
    global order_details
    try:
        def publish_shopify_page(partial_orders):
            global order_details
            refreshed_ids = {
                str(order.get("id") or order.get("shopify_id") or "")
                for order in partial_orders
            }
            with tracking_refresh_lock:
                preserved_orders = [
                    order for order in order_details
                    if str(order.get("id") or order.get("shopify_id") or "") not in refreshed_ids
                ]
                order_details = [
                    order for order in partial_orders + preserved_orders
                    if str(order.get("id") or order.get("shopify_id")) not in cancelled_dashboard_order_ids
                ]

        refreshed_orders = asyncio.run(getShopifyOrders(on_page=publish_shopify_page))
        if refreshed_orders:
            publish_shopify_page(refreshed_orders)
            # The dashboard can now render. Reconcile Trax in this same background
            # worker without holding back the Shopify order list.
            try:
                asyncio.run(refresh_trax_tracking_for_orders(order_details))
            except Exception as tracking_error:
                print(f"Direct Trax background reconciliation failed: {tracking_error}")
        elif order_details:
            print("Shopify refresh returned no orders; preserving the existing dashboard cache.")
        daraz_rows = refresh_daraz_cache_if_needed(force=True)
        with tracking_refresh_lock:
            tracking_refresh_state.update(
                running=False,
                error="",
                shopify_count=len(order_details),
                daraz_count=len(daraz_rows),
                updated_at=int(time.time()),
            )
    except Exception as error:
        print(f"Error refreshing data: {error}")
        with tracking_refresh_lock:
            tracking_refresh_state.update(running=False, error=str(error))


def automatic_tracking_refresh_loop():
    """Refresh courier statuses periodically; the lock prevents overlapping runs."""
    while True:
        time.sleep(TRACKING_AUTO_REFRESH_SECONDS)
        with tracking_refresh_lock:
            if tracking_refresh_state["running"]:
                continue
            tracking_refresh_state.update(running=True, error="")
        refresh_tracking_in_background()


@app.route('/refresh', methods=['POST'])
def refresh_data():
    with tracking_refresh_lock:
        if tracking_refresh_state["running"]:
            return jsonify({"message": "Tracking refresh is already running", "status": "running"}), 202
        tracking_refresh_state.update(running=True, error="")
    worker = threading.Thread(target=refresh_tracking_in_background, daemon=True)
    worker.start()
    return jsonify({"message": "Tracking refresh started", "status": "running"}), 202


@app.route('/refresh/status')
def refresh_data_status():
    with tracking_refresh_lock:
        state = dict(tracking_refresh_state)
    state["auto_refresh_seconds"] = TRACKING_AUTO_REFRESH_SECONDS
    state["status"] = "running" if state["running"] else ("failed" if state["error"] else "complete")
    state["message"] = (
        "Refreshing tracking data"
        if state["running"]
        else ("Tracking refresh failed" if state["error"] else "Data refreshed successfully")
    )
    return jsonify(state)


@app.route("/shopify/protected-data/status")
def shopify_protected_data_status():
    return jsonify(get_protected_data_config_status())


@app.route("/shopify/install")
def shopify_install():
    state = create_oauth_state()
    session[SHOPIFY_OAUTH_STATE_SESSION_KEY] = state
    return redirect(get_install_url(state))


@app.route("/shopify/callback")
def shopify_callback():
    shop = (request.args.get("shop") or "").strip()
    code = (request.args.get("code") or "").strip()
    state = (request.args.get("state") or "").strip()
    saved_state = session.get(SHOPIFY_OAUTH_STATE_SESSION_KEY, "")
    if not state or not saved_state or not secrets.compare_digest(state, saved_state):
        return jsonify({"success": False, "error": "Invalid Shopify callback state"}), 400
    if not verify_oauth_hmac(request.query_string):
        return jsonify({"success": False, "error": "Invalid Shopify callback signature"}), 400
    if shop != get_shop_domain() or not code:
        return jsonify({"success": False, "error": "Invalid Shopify store or missing authorization code"}), 400
    try:
        save_offline_token(shop, exchange_oauth_code_for_token(shop, code))
        session.pop(SHOPIFY_OAUTH_STATE_SESSION_KEY, None)
        with tracking_refresh_lock:
            if not tracking_refresh_state["running"]:
                tracking_refresh_state.update(running=True, error="")
                threading.Thread(target=refresh_tracking_in_background, daemon=True).start()
        return redirect("/shopify/protected-data/status?connected=1")
    except Exception as error:
        return jsonify({"success": False, "error": f"Shopify token exchange failed: {error}"}), 500


@app.route('/daraz')
def daraz_callback():
    pending = session.pop('daraz_oauth', None)
    state = request.args.get('state', '')
    try:
        callback = get_daraz_callback_url()
    except RuntimeError as error:
        return jsonify({'success': False, 'error': str(error)}), 400
    if (not pending or not state
            or not secrets.compare_digest(state, pending.get('state', ''))
            or not 0 <= time.time() - pending.get('created_at', 0) <= 600
            or pending.get('callback') != callback
            or request.host.lower() != 'dashboard.alkaramat.com'
            or request.path != '/daraz'):
        return jsonify({'success': False, 'error': 'Invalid or expired Daraz connection. Start Connect Daraz again from Al Karamat; do not edit the callback URL.'}), 400
    code = (request.args.get('code') or '').strip()
    if code:
        try:
            config = daraz_configuration()
            client = lazop.LazopClient(DARAZ_API_URL, config['app_key'], config['app_secret'])
            token_request = lazop.LazopRequest('/auth/token/create')
            token_request.add_api_param('code', code)
            body = client.execute(token_request).body or {}
            if not body.get('access_token'):
                raise RuntimeError(body.get('message') or body.get('code') or 'Daraz authorization failed')
            save_tokens(
                body['access_token'],
                body.get('refresh_token'),
                body.get('expires_in') or 604800,
            )
            refresh_daraz_cache_if_needed(force=True)
            return redirect(url_for('refresh_daraz_orders_page'))
        except Exception as error:
            return jsonify({'success': False, 'error': str(error)}), 400
    return redirect(url_for('tracking_home'))


@app.route('/daraz/orders')
def refresh_daraz_orders_page():
    rows = refresh_daraz_cache_if_needed(force=admin_portal_is_authenticated())
    return render_template('daraz.html', darazOrders=rows, error_message=daraz_last_error)


@app.route('/daraz/token-status')
def daraz_token_status():
    tokens = load_tokens()
    if not tokens:
        return jsonify({'status': 'missing', 'error': daraz_last_error})
    expires_at_raw = str(tokens.get('expires_at') or '')
    try:
        days_left = (datetime.fromisoformat(expires_at_raw) - datetime.now()).days
    except ValueError:
        days_left = None
    return jsonify(
        {
            'status': 'ok',
            'expires_at': expires_at_raw,
            'days_left': days_left,
            'error': daraz_last_error,
        }
    )


@app.route('/track/<tracking_num>')
def displayTracking(tracking_num):
    async def async_func():
        async with aiohttp.ClientSession() as session:
            if is_digidokaan_tracking_number(tracking_num):
                return await fetch_resolved_tracking_history(session, tracking_num)
            if is_tcs_tracking_number(tracking_num):
                history = await fetch_tcs_tracking_history(session, tracking_num)
                if history:
                    return history
            if is_leopards_tracking_number(tracking_num):
                history = await fetch_leopards_tracking_history(session, tracking_num)
                if history:
                    return history
            return await fetch_tracking_data(session, tracking_num)

    data = asyncio.run(async_func())
    if employee_portal_is_authenticated() and is_tcs_tracking_number(tracking_num) and isinstance(data, list) and data and data[-1].get("TrackingSource") == "TCS Direct":
        order, item = find_order_item_by_tracking_number(tracking_num)
        if item is not None:
            apply_courier_tracking_update(order, item, {
                "status": data[-1]["ProcessDescForPortal"], "source": "TCS Direct", "history": data,
            })
    return render_template(
        'trackingdata_alk.html',
        data=data if isinstance(data, list) else [],
        tracking_number=tracking_num,
        tracking_error=data.get("error") if isinstance(data, dict) else None,
        show_customer=employee_portal_is_authenticated(),
    )


def find_order_item_by_tracking_number(tracking_number):
    target = normalize_scan_term(tracking_number)
    for order in order_details:
        for item in order.get("line_items") or []:
            if normalize_scan_term(item.get("tracking_number")) == target:
                return order, item
    return None, None


def build_tracking_summary_payload(tracking_number):
    matched_order, matched_item = find_order_item_by_tracking_number(tracking_number)
    current_status = str((matched_item or {}).get("status") or "").strip()
    terminal = is_delivered_status(current_status) or status_contains_any([current_status], COMPLETED_RETURN_COURIER_MARKERS)

    if is_tcs_tracking_number(tracking_number):
        courier, fetch_history = "TCS", fetch_tcs_tracking_history
    elif is_digidokaan_tracking_number(tracking_number):
        courier, fetch_history = "DigiDokaan / Trax", fetch_resolved_tracking_history
    elif is_leopards_tracking_number(tracking_number):
        courier, fetch_history = "Leopards", fetch_leopards_tracking_history
    else:
        courier, fetch_history = "Call Courier", fetch_tracking_data

    async def lookup():
        if terminal:
            return cached_tcs_tracking_history(tracking_number) if courier == "TCS" else []
        async with aiohttp.ClientSession(timeout=ClientTimeout(total=12)) as client:
            return await fetch_history(client, tracking_number)

    result = asyncio.run(lookup())
    rows = result if isinstance(result, list) else []
    events = [{
        "title": clean_tracking_status_label(row.get("ProcessDescForPortal") or row.get("ProcessDesc") or "Tracking update"),
        "meta": str(row.get("TransactionDate") or ""),
        "reason": str(row.get("ReasonDesc") or "") if str(row.get("ReasonDesc") or "").upper() != "OK" else "",
    } for row in rows if isinstance(row, dict)]
    latest = current_status if terminal or not events else events[-1]["title"]
    return {
        "tracking_number": str(tracking_number),
        "courier": courier,
        "status": latest or "No tracking status",
        "events": events,
    }


@app.route('/tracking-summary/<tracking_num>')
def tracking_summary(tracking_num):
    try:
        return jsonify({"success": True, "tracking": build_tracking_summary_payload(tracking_num)})
    except Exception as error:
        print(f"Tracking summary failed for {tracking_num}: {error}")
        return jsonify({"success": False, "error": "Courier timeline is temporarily unavailable."}), 502


@app.route('/abandoned')
def abandoned_orders():
    try:
        abandoned_checkouts, summary = asyncio.run(build_abandoned_checkouts_data())
        error = None
    except Exception as fetch_error:
        print(f"Could not build abandoned checkouts page: {fetch_error}")
        abandoned_checkouts = []
        summary = {"last_15_days": 0, "today": 0, "recovered": 0, "open": 0, "viewed": 0, "not_viewed": 0, "value": 0.0}
        error = str(fetch_error)
    return render_template(
        "abandoned.html",
        abandoned_checkouts=abandoned_checkouts,
        summary=summary,
        error=error,
    )


@app.route('/abandoned/mark-viewed', methods=['POST'])
def mark_abandoned_viewed():
    data = request.get_json(silent=True) or {}
    token = str(data.get("token") or "").strip()
    if not token:
        return jsonify({"success": False, "error": "Missing checkout token"}), 400
    viewed_tokens = load_abandoned_viewed_tokens()
    viewed_tokens.add(token)
    saved = save_abandoned_viewed_tokens(viewed_tokens)
    return jsonify({"success": saved, "token": token, "viewed_count": len(viewed_tokens)})


@app.route('/api/admin/notifications')
def admin_notifications():
    if not employee_portal_is_authenticated():
        return jsonify({"success": False, "error": "Unauthorized"}), 401

    portal = "/admin_portal" if admin_portal_is_authenticated() else "/employee_portal"

    async def load_notifications():
        async with aiohttp.ClientSession() as client:
            abandoned, advice = await asyncio.gather(
                fetch_shopify_abandoned_checkouts(),
                fetch_pending_shipper_advice(client),
            )
        return abandoned, advice

    try:
        abandoned, advice = asyncio.run(load_notifications())
        advice = visible_shipper_advice_rows(advice)
        viewed_tokens = load_abandoned_viewed_tokens()
        abandoned_items = []
        for checkout in sorted(abandoned, key=lambda row: parse_date_timestamp(row.get("updated_at") or row.get("created_at")), reverse=True):
            token = str(checkout.get("token") or checkout.get("cart_token") or checkout.get("id") or "")
            if not token or token in viewed_tokens:
                continue
            customer = as_dict(checkout.get("customer"))
            shipping = as_dict(checkout.get("shipping_address"))
            name = shipping.get("name") or " ".join(
                part for part in (customer.get("first_name"), customer.get("last_name")) if part
            ) or checkout.get("email") or "Customer"
            abandoned_items.append({
                "id": f"abandoned:{token}",
                "token": token,
                "title": name,
                "age": relative_time_label(checkout.get("updated_at") or checkout.get("created_at")),
                "amount": format_currency_amount(checkout.get("total_price"), checkout.get("presentment_currency") or checkout.get("currency") or "PKR"),
                "url": f"{portal}?section=abandoned",
            })
        advice_items = [{
            "id": f"advice:{str(item.get('tracking_no') or '')}:{str(item.get('status_date') or item.get('advice_date') or '')}",
            "tracking": str(item.get("tracking_no") or ""),
            "title": item.get("customer_name") or item.get("consignee_name") or "Shipment",
            "reason": item.get("courier_status_reason") or "Shipper advice required",
            "url": f"{portal}?section=dashboard",
        } for item in advice]
        return jsonify({
            "success": True,
            "count": len(abandoned_items) + len(advice_items),
            "abandoned": abandoned_items[:20],
            "shipper_advice": advice_items[:20],
        })
    except Exception as error:
        print(f"Could not load admin notifications: {error}")
        return jsonify({"success": False, "error": "Notifications are temporarily unavailable."}), 503


@app.route('/undelivered')
def undelivered():
    rows = build_undelivered_order_view(order_details)
    contacts = load_delivery_followup_contacts([order.get("id") for order in rows])
    for order in rows:
        order["contact_history"] = contacts.get(str(order.get("id")), [])
        order["latest_contact"] = order["contact_history"][0] if order["contact_history"] else None
        order["preview"] = build_delivery_followup_preview(order)
    return render_template(
        "undelivered.html",
        order_details=rows,
        sections=build_delivery_followup_sections(rows),
        contact_outcomes=DELIVERY_CONTACT_OUTCOMES,
    )


@app.route('/undelivered/contact', methods=['POST'])
def save_undelivered_contact():
    data = request.get_json(silent=True) or {}
    if not admin_portal_is_authenticated() and not any(
        str(order.get("id")) == str(data.get("order_id")) for order in build_undelivered_order_view(order_details)
    ):
        return jsonify({"success": False, "error": "Order is not in the delivery follow-up queue."}), 404
    return record_delivery_contact(data)


def record_delivery_contact(data):
    order_id = str(data.get("order_id") or "").strip()
    outcome = str(data.get("outcome") or "").strip()
    remarks = str(data.get("remarks") or "").strip()[:1000]
    if not order_id or outcome not in DELIVERY_CONTACT_OUTCOMES:
        return jsonify({"success": False, "error": "Select a valid contact outcome."}), 400
    record = add_delivery_followup_contact(order_id, outcome, remarks)
    if not record:
        return jsonify({"success": False, "error": "Could not save the contact record."}), 500
    created_at = record.get("created_at")
    return jsonify({"success": True, "contact": {
        "id": record.get("id"), "outcome": record.get("outcome"), "remarks": record.get("remarks") or "",
        "created_at": created_at.isoformat() if hasattr(created_at, "isoformat") else str(created_at or ""),
    }})


@app.route('/report')
def report():
    global order_details
    return render_template("report.html", order_details=order_details)


def verify_shopify_webhook(request):
    shopify_hmac = request.headers.get('X-Shopify-Hmac-Sha256')
    data = request.get_data()
    secret = os.getenv('SHOPIFY_WEBHOOK_SECRET')
    if secret is None: return False
    digest = hmac.new(secret.encode('utf-8'), data, hashlib.sha256).digest()
    computed_hmac = base64.b64encode(digest).decode('utf-8')
    return hmac.compare_digest(computed_hmac, shopify_hmac)


# ----------------------------------------------------------------------
# === FIX: BACKGROUND WEBHOOK PROCESSING ===
# Prevents Gunicorn Timeouts by processing data in a separate thread
# ----------------------------------------------------------------------

def background_webhook_processor(order_shopify_id):
    """
    Runs in a background thread to process the updated order
    without blocking the webhook response.
    """
    global order_details
    print(f"🔄 Webhook: Starting background update for order {order_shopify_id}")

    try:
        # 1. Fetch the fresh order object inside the thread
        # Note: We use the synchronous shopify library here which is fine in a thread
        order = shopify.Order.find(order_shopify_id)
        if not order:
            print(f"❌ Webhook: Order {order_shopify_id} not found in Shopify.")
            return
        if getattr(order, "cancelled_at", None):
            remove_cancelled_dashboard_order(order_shopify_id)
            return

        # 2. Set up a new Async Event Loop for this thread
        # (asyncio.run works, but explicit loop handling is safer in threads)
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        async def run_update():
            async with aiohttp.ClientSession() as session:
                return await process_order(session, order)

        # Run the heavy processing
        updated_order_info = loop.run_until_complete(run_update())
        loop.close()

        if not updated_order_info:
            print(f"❌ Webhook: Failed to process data for {order_shopify_id}")
            return

        # 3. Update the Global List safely
        order_num_to_match = updated_order_info.get('order_num')
        updated = False

        with tracking_refresh_lock:
            if str(order_shopify_id) in cancelled_dashboard_order_ids:
                return
            for idx, existing_order in enumerate(order_details):
                if existing_order.get('order_num') == order_num_to_match:
                    order_details[idx] = updated_order_info
                    updated = True
                    break
            if not updated:
                order_details.insert(0, updated_order_info)

        try:
            asyncio.run(refresh_trax_tracking_for_orders([updated_order_info]))
        except Exception as tracking_error:
            print(f"Webhook Trax reconciliation failed for {order_num_to_match}: {tracking_error}")

        print(f"✅ Webhook: Successfully updated order {order_num_to_match}")

    except Exception as e:
        print(f"❌ Webhook Background Error: {e}")


@app.route('/shopify/webhook/order_updated', methods=['POST'])
def shopify_order_updated():
    global order_details
    time.sleep(1)
    try:
        # 1. Verify HMAC (Fast, keep synchronous)
        if not verify_shopify_webhook(request):
            print("Webhook verification failed.")
            return jsonify({'error': 'Invalid webhook signature'}), 401

        order_data = request.get_json()
        order_shopify_id = order_data.get('id')

        if not order_shopify_id:
            return jsonify({'error': 'No order id found'}), 400

        print(f"Received webhook trigger for order ID: {order_shopify_id}")

        if order_data.get('cancelled_at'):
            remove_cancelled_dashboard_order(order_shopify_id)
            return jsonify({'success': True, 'message': 'Cancelled order removed'}), 200

        # 2. Handle closed/archived orders (Fast)
        if order_data.get('closed_at'):
            print(f"Order {order_shopify_id} is closed. Removing from list.")
            order_details[:] = [o for o in order_details if str(o.get('id') or o.get('shopify_id') or '') != str(order_shopify_id)]
            return jsonify({'success': True, 'message': 'Order removed'}), 200

        # 3. Offload Processing to Background Thread
        # This returns 200 OK to Shopify immediately, preventing the timeout.
        thread = threading.Thread(target=background_webhook_processor, args=(order_shopify_id,))
        thread.daemon = True  # Ensures thread cleans up if app restarts
        thread.start()

        return jsonify({
            'success': True,
            'message': 'Webhook received. Processing in background.'
        }), 200

    except Exception as e:
        print(f"Webhook processing error: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500


def serialize_shopify_order_for_employee(order):
    customer = order.get("customer_details") or {}
    return {
        "source": "shopify",
        "source_label": "Alkaramat",
        "shopify_id": order.get("id") or order.get("shopify_id"),
        "order_id": str(order.get("order_id") or order.get("order_num") or ""),
        "status": order.get("status", ""),
        "customer_name": customer.get("name", ""),
        "customer_phone": customer.get("phone", ""),
        "customer_city": customer.get("city", ""),
        "total_price": order.get("total_price", 0),
        "created_at": order.get("created_at", ""),
        "items": [
            {
                "title": item.get("product_title", ""),
                "quantity": item.get("quantity", 0),
                "image": item.get("image_src", ""),
                "tracking_number": item.get("tracking_number", "N/A"),
                "status": item.get("status", ""),
            }
            for item in order.get("line_items", [])
        ],
    }


def serialize_daraz_order_for_employee(order):
    customer = order.get('customer') or {}
    return {
        'source': 'daraz',
        'source_label': 'Daraz',
        'shopify_id': None,
        'order_id': str(order.get('order_id') or ''),
        'status': order.get('status', ''),
        'customer_name': customer.get('name', ''),
        'customer_phone': customer.get('phone', ''),
        'customer_city': '',
        'total_price': order.get('total_price', 0),
        'created_at': order.get('created_at') or order.get('date', ''),
        'items': [
            {
                'title': item.get('item_title', ''),
                'quantity': item.get('quantity', 0),
                'image': item.get('item_image', ''),
                'tracking_number': item.get('tracking_number', 'N/A'),
                'status': item.get('status', ''),
            }
            for item in order.get('items_list', [])
        ],
    }


def serialize_aabroo_order_for_employee(order):
    return {
        "source": "aabroo",
        "source_label": "Aabroo",
        "shopify_id": order.get("shopify_order_id"),
        "order_id": str(order.get("order_id") or ""),
        "status": order.get("delivery_status") or order.get("fulfillment_status") or "",
        "customer_name": order.get("customer_name") or "",
        "customer_phone": order.get("customer_phone") or "",
        "customer_city": order.get("customer_city") or "",
        "total_price": order.get("order_total") or 0,
        "created_at": order.get("created_at") or "",
        "items": [{
            "title": item.get("title") or "",
            "quantity": item.get("qty") or 0,
            "image": item.get("image") or "",
            "tracking_number": order.get("tracking_number") or "N/A",
            "status": order.get("delivery_status_detail") or order.get("delivery_status") or "",
        } for item in order.get("items") or []],
    }


def build_aabroo_employee_portal_orders():
    try:
        data = build_aabroo_portal_data()
    except Exception as error:
        print(f"Could not load Aabroo employee portal orders: {error}")
        return []
    if data.get("error_message"):
        print(f"Could not load Aabroo employee portal orders: {data['error_message']}")
        return []
    return [serialize_aabroo_order_for_employee(order) for order in data.get("all_orders") or []]


def build_employee_portal_orders():
    try:
        refresh_daraz_cache_if_needed()
        employee_orders = [serialize_shopify_order_for_employee(order) for order in order_details]
        employee_orders.extend(serialize_daraz_order_for_employee(order) for order in daraz_orders)
        employee_orders.extend(build_aabroo_employee_portal_orders())
        return sorted(employee_orders, key=lambda order: parse_date_timestamp(order.get("created_at")), reverse=True)
    except Exception as error:
        print(f"Could not load employee portal orders: {error}")
        return []


def find_employee_portal_order(term):
    candidates = set(scan_term_candidates(term))
    if not candidates:
        return None
    for order in build_employee_portal_orders():
        order_id = normalize_scan_term(order.get("order_id"))
        if order_id in candidates or any(order_id.endswith(candidate) for candidate in candidates):
            return order
        for item in order.get("items", []):
            tracking = normalize_scan_term(item.get("tracking_number"))
            if tracking in candidates:
                return order
    return None


def apply_shopify_order_tag(order_id, tag, include_date=False):
    clean_tag = tag.strip()
    if include_date:
        clean_tag = f"{clean_tag} ({datetime.now().strftime('%Y-%m-%d')})"
    return add_order_tags(order_id, [clean_tag])


def apply_aabroo_order_tag(order_id, tag, include_date=False):
    order_id = str(order_id or "").strip()
    if not order_id:
        return False
    clean_tag = str(tag or "").strip()
    if include_date:
        clean_tag = f"{clean_tag} ({datetime.now().strftime('%Y-%m-%d')})"
    response = requests.get(
        f"{_aabroo_api_base()}/orders/{order_id}.json",
        headers=_aabroo_headers(), params={"fields": "id,tags"}, timeout=20,
    )
    response.raise_for_status()
    order = response.json().get("order") or {}
    tags = [value.strip() for value in str(order.get("tags") or "").split(",") if value.strip()]
    if clean_tag not in tags:
        tags.append(clean_tag)
    update = requests.put(
        f"{_aabroo_api_base()}/orders/{order_id}.json",
        headers=_aabroo_headers(),
        json={"order": {"id": order_id, "tags": ", ".join(tags)}},
        timeout=20,
    )
    update.raise_for_status()
    return True


def apply_employee_portal_order_tag(source, order_id, tag_name, include_date=True):
    source = str(source or "").strip().lower()
    if source == "aabroo":
        return apply_aabroo_order_tag(order_id, tag_name, include_date=include_date)
    if source in {"shopify", "alkaramat", "al-karamat"}:
        return apply_shopify_order_tag(order_id, tag_name, include_date=include_date)
    return False


def employee_portal_source_label(source):
    source = str(source or "").strip().lower()
    if source == "aabroo":
        return "Aabroo"
    if source == "daraz":
        return "Daraz"
    if source in {"shopify", "alkaramat", "al-karamat"}:
        return "Alkaramat"
    return source or "Unknown"


async def revalidate_pending_trax_shipments(orders):
    """Refresh apparently pending courier items before vendor quantities are calculated."""
    lookups = []
    for order in orders or []:
        for item in order.get("line_items", []) or []:
            tracking_number = item.get("tracking_number")
            if (
                (
                    is_trax_tracking_number(tracking_number)
                    or is_tcs_tracking_number(tracking_number)
                    or is_leopards_tracking_number(tracking_number)
                    or str(item.get("tracking_source") or "").strip().casefold() == "call courier"
                )
                and is_pending_line_item_status(item.get("status"))
            ):
                lookups.append((order, item, str(tracking_number)))
    if not lookups:
        return 0
    async with aiohttp.ClientSession() as client:
        semaphore = asyncio.Semaphore(10)

        async def lookup(tracking_number, tracking_source):
            async with semaphore:
                if is_tcs_tracking_number(tracking_number):
                    history = await fetch_tcs_tracking_history(client, tracking_number)
                    return {
                        "status": str((history[-1] if history else {}).get("ProcessDescForPortal") or "").strip(),
                        "source": "TCS Direct",
                        "history": history,
                    }
                if is_leopards_tracking_number(tracking_number):
                    history = await fetch_leopards_tracking_history(client, tracking_number)
                    return {
                        "status": str((history[-1] if history else {}).get("ProcessDescForPortal") or "").strip(),
                        "source": "Leopards Direct",
                        "history": history,
                    }
                if str(tracking_source or "").strip().casefold() == "call courier":
                    history = await fetch_tracking_data(client, tracking_number)
                    history = history if isinstance(history, list) else []
                    return {
                        "status": str((history[-1] if history else {}).get("ProcessDescForPortal") or "").strip(),
                        "source": "Call Courier",
                        "history": history,
                    }
                return await fetch_resolved_tracking_snapshot(client, tracking_number)

        results = await asyncio.gather(*(
            lookup(tracking_number, item.get("tracking_source"))
            for _order, item, tracking_number in lookups
        ), return_exceptions=True)
    updated = 0
    touched_orders = set()
    for (order, item, _tracking_number), result in zip(lookups, results):
        if not isinstance(result, dict) or not result.get("status"):
            continue
        item["status"] = result["status"]
        item["tracking_source"] = result.get("source") or item.get("tracking_source") or ""
        apply_followup_timeline_dates(item, result.get("history") or [])
        touched_orders.add(id(order))
        updated += 1
    for order in orders or []:
        if id(order) in touched_orders:
            order["status"] = aggregate_order_status(order.get("line_items") or [])
    return updated


def apply_courier_tracking_update(order, item, result):
    if not isinstance(result, dict) or not result.get("status"):
        return False
    item["status"] = result["status"]
    item["tracking_source"] = result.get("source") or item.get("tracking_source") or ""
    apply_followup_timeline_dates(item, result.get("history") or [])
    order["status"] = aggregate_order_status(order.get("line_items") or [])
    return True


async def refresh_trax_tracking_for_orders(orders):
    """Reconcile all active courier rows after Shopify orders have been published."""
    lookups = []
    for order in orders or []:
        for item in order.get("line_items", []) or []:
            tracking_number = item.get("tracking_number")
            if (
                is_trax_tracking_number(tracking_number)
                or is_tcs_tracking_number(tracking_number)
                or is_leopards_tracking_number(tracking_number)
                or str(item.get("tracking_source") or "").strip().casefold() == "call courier"
            ):
                lookups.append((order, item, str(tracking_number)))
    if not lookups:
        return 0
    semaphore = asyncio.Semaphore(10)
    async with aiohttp.ClientSession() as client:
        async def lookup(tracking_number, tracking_source):
            async with semaphore:
                if is_tcs_tracking_number(tracking_number):
                    history = await fetch_tcs_tracking_history(client, tracking_number)
                    return {
                        "status": str((history[-1] if history else {}).get("ProcessDescForPortal") or "").strip(),
                        "source": "TCS Direct",
                        "history": history,
                    }
                if is_leopards_tracking_number(tracking_number):
                    history = await fetch_leopards_tracking_history(client, tracking_number)
                    return {
                        "status": str((history[-1] if history else {}).get("ProcessDescForPortal") or "").strip(),
                        "source": "Leopards Direct",
                        "history": history,
                    }
                if str(tracking_source or "").strip().casefold() == "call courier":
                    history = await fetch_tracking_data(client, tracking_number)
                    history = history if isinstance(history, list) else []
                    return {
                        "status": str((history[-1] if history else {}).get("ProcessDescForPortal") or "").strip(),
                        "source": "Call Courier",
                        "history": history,
                    }
                return await fetch_resolved_tracking_snapshot(client, tracking_number)

        async def refresh_item(order, item, tracking_number):
            result = await lookup(tracking_number, item.get("tracking_source"))
            return apply_courier_tracking_update(order, item, result)

        results = await asyncio.gather(*(
            refresh_item(order, item, tracking_number) for order, item, tracking_number in lookups
        ), return_exceptions=True)
    return sum(result is True for result in results)


def build_pending_orders_mobile_data(include_costs=True):
    refresh_daraz_cache_if_needed()
    try:
        asyncio.run(revalidate_pending_trax_shipments(order_details))
    except Exception as error:
        # Cached order data remains safe to display when either courier is down.
        print(f"Could not revalidate pending Trax shipments: {error}")
    all_orders = []
    statuses = load_order_statuses()
    try:
        pending_cancellations = {row["shopify_id"] for row in load_employee_action_requests()
                                 if row.get("kind") == "cancel_order" and row.get("source") == "shopify"}
    except Exception:
        pending_cancellations = set()
    overrides = load_product_cost_overrides() if include_costs else {}
    shopify_products = get_active_shopify_products() if include_costs else []
    costs_by_variant = {
        str(row.get("variant_id")): parse_money(row.get("cost", 0))
        for row in shopify_products if row.get("variant_id")
    }
    costs_by_title = {
        str(row.get("title") or "").strip().casefold(): parse_money(row.get("cost", 0))
        for row in shopify_products if str(row.get("title") or "").strip()
    }
    for daraz_order in daraz_orders:
        if daraz_order.get('status') not in {'Ready To Ship', 'Pending', 'Packed', 'Packed by seller / warehouse'}:
            continue
        items = []
        for item in daraz_order.get('items_list', []):
            tracking_number = item.get('tracking_number', 'N/A')
            normalized_item = dict(item)
            normalized_item.update(
                {
                    'product_id': None,
                    'variant_id': None,
                    'unit_price': 0,
                    'unit_cost': 0,
                    'line_total': 0,
                    'line_cost_total': 0,
                    'applied_status': statuses.get(f"{daraz_order.get('order_id')}:{tracking_number}", ''),
                }
            )
            items.append(normalized_item)
        if not items:
            continue
        customer = daraz_order.get('customer') or {}
        total_price = parse_money(daraz_order.get('total_price', 0))
        all_orders.append(
            {
                'order_via': 'Daraz',
                'shopify_id': None,
                'order_link': None,
                'order_id': daraz_order.get('order_id'),
                'status': daraz_order.get('status', ''),
                'tags': [],
                'customer_name': customer.get('name', ''),
                'customer_phone': customer.get('phone', ''),
                'customer_address': customer.get('address', ''),
                'customer_city': '',
                'is_lahore': False,
                'date': daraz_order.get('created_at') or daraz_order.get('date', ''),
                'items_list': items,
                'financial_status': 'pending',
                'payment_status_label': 'Pending',
                'payment_status_class': 'pending',
                'subtotal_price': total_price,
                'current_subtotal_price': total_price,
                'shipping_charges': 0,
                'total_discounts': 0,
                'total_price': total_price,
                'current_total_price': total_price,
                'display_total_price': total_price,
                'pending_total_price': total_price,
                'pending_total_cost': 0,
            }
        )
    for shopify_order in order_details:
        customer = shopify_order.get("customer_details") or {}
        customer_city = (customer.get("city") or "").strip()
        items = []
        for item in shopify_order.get("line_items", []):
            item_status = normalize_status_bucket(item.get("status", ""))
            if not is_pending_line_item_status(item_status):
                continue
            tracking_number = item.get("tracking_number", "N/A")
            key = f"{shopify_order.get('order_num')}:{tracking_number}"
            quantity = int(item.get("quantity") or 0)
            unit_price = parse_money(item.get("unit_price", 0))
            variant_id = item.get("variant_id")
            item_title = str(item.get("product_title", "") or "")
            explicit_override = find_cost_override_for_item(
                overrides,
                product_id=item.get("product_id"),
                variant_id=variant_id,
                title=item_title,
            )
            unit_cost = explicit_override if explicit_override is not None else costs_by_variant.get(
                str(variant_id), costs_by_title.get(item_title.strip().casefold(), 0.0)
            )
            items.append(
                {
                    "item_image": item.get("image_src", ""),
                    "item_title": item.get("product_title", ""),
                    "product_id": item.get("product_id"),
                    "variant_id": item.get("variant_id"),
                    "quantity": quantity,
                    "unit_price": unit_price,
                    "unit_cost": unit_cost,
                    "line_total": round(unit_price * quantity, 2),
                    "line_cost_total": round(unit_cost * quantity, 2),
                    "tracking_number": tracking_number,
                    "tracking_source": item.get("tracking_source") or "",
                    "status": item_status,
                    "applied_status": "Cancelled by Employee" if str(shopify_order.get("id") or shopify_order.get("shopify_id")) in pending_cancellations else statuses.get(key, ""),
                }
            )
        if not items:
            continue
        financial_status = str(shopify_order.get("financial_status", "") or "").strip().lower()
        payment_label = "Pending"
        payment_class = "pending"
        if financial_status in PAID_FINANCIAL_STATUSES:
            payment_label = "Partially Paid" if "partially" in financial_status else "Paid"
            payment_class = "partial" if "partially" in financial_status else "paid"
        subtotal_price = parse_money(shopify_order.get("current_subtotal_price", shopify_order.get("subtotal_price", 0)))
        total_price = parse_money(shopify_order.get("current_total_price", shopify_order.get("total_price", subtotal_price)))
        shipping_charges = parse_money(shopify_order.get("shipping_charges", 0))
        total_discounts = parse_money(shopify_order.get("total_discounts", 0))
        visible_tags = [tag for tag in shopify_order.get("tags", []) if tag != "Leopards Courier"]
        is_dispatched = any(
            str(tag or "").strip().casefold() == "dispatched"
            or str(tag or "").strip().casefold().startswith("dispatched (")
            for tag in visible_tags
        )
        all_orders.append(
            {
                "order_via": "Shopify",
                "shopify_id": shopify_order.get("id") or shopify_order.get("shopify_id"),
                "order_link": shopify_order.get("order_link"),
                "order_id": shopify_order.get("order_id") or shopify_order.get("order_num"),
                "status": normalize_status_bucket(shopify_order.get("status", "")),
                "tags": visible_tags,
                "is_dispatched": is_dispatched,
                "customer_name": customer.get("name", ""),
                "customer_phone": customer.get("phone", ""),
                "customer_address": customer.get("address", ""),
                "customer_city": customer_city,
                "is_lahore": is_lahore_city(customer_city),
                "date": shopify_order.get("created_at", ""),
                "items_list": items,
                "financial_status": shopify_order.get("financial_status", ""),
                "payment_status_label": payment_label,
                "payment_status_class": payment_class,
                "subtotal_price": subtotal_price,
                "current_subtotal_price": subtotal_price,
                "shipping_charges": shipping_charges,
                "total_discounts": total_discounts,
                "total_price": total_price,
                "current_total_price": total_price,
                "display_total_price": total_price,
                "pending_total_price": round(sum(parse_money(item.get("line_total", 0)) for item in items), 2),
                "pending_total_cost": round(sum(parse_money(item.get("line_cost_total", 0)) for item in items), 2),
            }
        )
    # Shopify display dates can be timezone-naive while Daraz returns ISO dates
    # with an offset. Normalize both to numeric timestamps before comparing them.
    if not include_costs:
        for order in all_orders:
            order.pop("pending_total_cost", None)
            order.pop("order_link", None)
            order.pop("tags", None)
            for item in order["items_list"]:
                item.pop("unit_cost", None)
                item.pop("line_cost_total", None)
    return sorted(all_orders, key=lambda order: parse_date_timestamp(order.get("date")), reverse=True)


def build_pending_items_table_data():
    pending_items = {}
    all_orders = build_pending_orders_mobile_data()
    paid_pending_value = 0.0
    unpaid_pending_value = 0.0
    total_items_cost = 0.0
    for order in all_orders:
        financial_status = str(order.get("financial_status", "") or "").strip().lower()
        pending_value = parse_money(order.get("pending_total_price", 0))
        pending_cost = parse_money(order.get("pending_total_cost", 0))
        total_items_cost += pending_cost
        if financial_status in PAID_FINANCIAL_STATUSES:
            paid_pending_value += pending_value
        else:
            unpaid_pending_value += pending_value
        for item in order.get("items_list", []):
            product_title = item["item_title"]
            quantity = int(item.get("quantity") or 0)
            if product_title not in pending_items:
                pending_items[product_title] = {
                    "item_image": item.get("item_image", ""),
                    "item_title": product_title,
                    "product_id": item.get("product_id"),
                    "variant_id": item.get("variant_id"),
                    "unit_price": parse_money(item.get("unit_price", 0)),
                    "unit_cost": parse_money(item.get("unit_cost", 0)),
                    "quantity": 0,
                    "total_price": 0.0,
                    "total_cost": 0.0,
                    "statuses": {},
                    "has_dispatched": False,
                    "has_undispatched": False,
                }
            pending_items[product_title]["quantity"] += quantity
            pending_items[product_title]["total_price"] += parse_money(item.get("line_total", 0))
            pending_items[product_title]["total_cost"] += parse_money(item.get("line_cost_total", 0))
            status = item.get("status", "")
            pending_items[product_title]["statuses"][status] = pending_items[product_title]["statuses"].get(status, 0) + quantity
            if order.get("is_dispatched"):
                pending_items[product_title]["has_dispatched"] = True
            else:
                pending_items[product_title]["has_undispatched"] = True
    pending_items_sorted = sorted(
        pending_items.values(),
        key=lambda item: str(item.get("item_title", "")).casefold(),
    )
    summary = {
        "paid_pending_value": round(paid_pending_value, 2),
        "unpaid_pending_value": round(unpaid_pending_value, 2),
        "total_items_cost": round(total_items_cost, 2),
    }
    return all_orders, pending_items_sorted, summary


def build_employee_approval_items(*, require_queue=False):
    approvals = []
    statuses = load_order_statuses()
    approval_statuses = {"Delivered in Lahore", "Cancelled by Employee"}
    for shopify_order in order_details:
        customer = shopify_order.get("customer_details") or {}
        for item in shopify_order.get("line_items", []):
            tracking_number = item.get("tracking_number", "N/A")
            key = f"{shopify_order.get('order_num')}:{tracking_number}"
            applied_status = statuses.get(key, "")
            if applied_status not in approval_statuses:
                continue
            approvals.append(
                {
                    "shopify_id": shopify_order.get("id") or shopify_order.get("shopify_id"),
                    "order_id": shopify_order.get("order_id") or shopify_order.get("order_num"),
                    "tracking_number": tracking_number,
                    "requested_status": applied_status,
                    "item_title": item.get("product_title", ""),
                    "item_image": item.get("image_src", ""),
                    "quantity": item.get("quantity", 0),
                    "customer_name": customer.get("name") or "",
                    "customer_city": customer.get("city") or "",
                    "customer_phone": customer.get("phone") or "",
                    "total_price": shopify_order.get("total_price", 0),
                    "date": shopify_order.get("created_at", ""),
                    "tags": shopify_order.get("tags", []),
                }
            )
    try:
        approvals.extend(load_employee_action_requests())
    except Exception:
        if require_queue:
            raise
        app.logger.warning("Could not load new employee approval requests", exc_info=True)
    return sorted(approvals, key=lambda item: parse_date_timestamp(item.get("date")), reverse=True)


def get_active_shopify_products(limit=250, include_costs=True):
    try:
        products = shopify.Product.find(limit=limit, published_status="published")
    except Exception as error:
        print(f"Could not fetch Shopify products: {error}")
        return []

    variants = []
    while True:
        for product in products:
            if getattr(product, "status", "active") != "active":
                continue
            base_image = product.image.src if getattr(product, "image", None) else ""
            for variant in getattr(product, "variants", []) or []:
                variant_title = getattr(variant, "title", "") or ""
                display_title = product.title if variant_title in {"Default Title", ""} else f"{product.title} - {variant_title}"
                variants.append(
                    {
                        "product_id": getattr(product, "id", None),
                        "variant_id": getattr(variant, "id", None),
                        "inventory_item_id": getattr(variant, "inventory_item_id", None),
                        "title": display_title,
                        "product_title": getattr(product, "title", ""),
                        "variant_title": variant_title,
                        "price": parse_money(getattr(variant, "price", 0)),
                        "image": base_image,
                        "sku": getattr(variant, "sku", "") or "",
                    }
                )
        try:
            if not products.has_next_page():
                break
            products = products.next_page()
        except Exception as error:
            print(f"Could not load next Shopify product page: {error}")
            break
    if not include_costs:
        for row in variants:
            row.pop("inventory_item_id", None)
        return variants
    overrides = load_product_cost_overrides()
    try:
        shopify_costs = shopify_inventory_item_costs(row.get("inventory_item_id") for row in variants)
    except Exception as error:
        print(f"Could not fetch Shopify product costs: {error}")
        shopify_costs = {}
    missing_inventory_ids = [
        row.get("inventory_item_id") for row in variants
        if str(row.get("inventory_item_id") or "") not in shopify_costs
    ]
    if missing_inventory_ids:
        try:
            shopify_costs.update(shopify_inventory_item_costs_legacy(missing_inventory_ids))
        except Exception as error:
            print(f"Could not fetch Shopify product costs with legacy credentials: {error}")
    for row in variants:
        override = find_cost_override_for_item(
            overrides, product_id=row.get("product_id"), variant_id=row.get("variant_id"), title=row.get("title"),
        )
        row["cost"] = override if override is not None else shopify_costs.get(str(row.get("inventory_item_id") or ""), 0.0)
        row["cost_source"] = "Portal override" if override is not None else "Shopify"
    return variants


def build_product_cost_rows(limit=250):
    return sorted(get_active_shopify_products(limit=limit), key=lambda row: str(row.get("title", "")).lower())


def employee_catalog_order(payload):
    if not isinstance(payload, dict):
        raise ValueError("Invalid order.")
    if (str(payload.get("payment_status") or "Unpaid").strip().casefold() != "unpaid"
            or payload.get("custom_items")):
        raise ValueError("Employees can create unpaid catalog orders. An admin must enter custom items or payment.")
    delivery_charges = float(order_money(payload.get("delivery_charges")))
    requested = payload.get("catalog_items") or []
    if not isinstance(requested, list) or not requested or len(requested) > 50:
        raise ValueError("Select between 1 and 50 catalog products.")
    products = {str(row["variant_id"]): row for row in get_active_shopify_products(include_costs=False) if row.get("variant_id")}
    items = []
    for item in requested:
        if not isinstance(item, dict):
            raise ValueError("Invalid catalog item.")
        quantity = str(item.get("quantity") or "")
        product = products.get(str(item.get("variant_id")))
        if not product or not quantity.isdigit() or not 1 <= int(quantity) <= 100:
            raise ValueError("Choose an available catalog product and a valid quantity.")
        items.append({
            "variant_id": product["variant_id"], "title": product["title"], "image": product["image"],
            "price": product["price"], "quantity": int(quantity),
        })
    return {**payload, "payment_status": "Unpaid", "discount_amount": float(order_money(payload.get("discount_amount"))),
            "delivery_charges": delivery_charges,
            "catalog_items": items, "custom_items": []}


def build_admin_mobile_sections(staff=False):
    sections = [
        {"id": "dashboard", "label": "Dashboard", "icon": "home", "src": "/?embedded=1"},
        {"id": "scanner", "label": "Scanner", "icon": "scan", "src": "/employee_portal/scanner"},
        {"id": "load-sheets", "label": "Load Sheets", "icon": "orders", "src": "/employee_portal/load-sheets"},
        {"id": "employee-orders", "label": "Orders", "icon": "orders", "src": "/employee_portal/orders"},
        {"id": "approvals", "label": "Approvals", "icon": "approvals", "src": "/admin/employee-approvals?embedded=1"},
        {"id": "pending", "label": "Pending", "icon": "pending", "src": "/pending?embedded=1"},
        {"id": "abandoned", "label": "Abandoned", "icon": "abandoned", "src": "/abandoned?embedded=1"},
        {"id": "bookings", "label": "Bookings", "icon": "orders", "src": "/bookings?embedded=1"},
        {"id": "followup", "label": "Delivery follow-up", "icon": "pending", "src": "/undelivered?embedded=1"},
        {"id": "daraz", "label": "Daraz Orders", "icon": "orders", "src": "/daraz/orders?embedded=1"},
        {"id": "picking", "label": "Picking list", "icon": "orders", "src": "/employee_portal/work?view=picking"},
        {"id": "shipments", "label": "Shipments", "icon": "orders", "src": "/employee_portal/work?view=shipments"},
        {"id": "payments", "label": "Payments", "icon": "payments", "src": "/payments?embedded=1"},
        {"id": "finance", "label": "Finance", "icon": "finance", "src": "/finance?embedded=1"},
        {"id": "product-costs", "label": "Product Costs", "icon": "cost", "src": "/product-costs?embedded=1"},
    ]
    return [section for section in sections if not staff or section["id"] not in {"payments", "finance", "product-costs", "approvals"}]


def split_customer_name(name):
    parts = [part for part in str(name or "").strip().split() if part]
    if not parts:
        return "", "Customer"
    if len(parts) == 1:
        return parts[0], "Customer"
    return parts[0], " ".join(parts[1:])


def build_employee_invoice_payload(order_name, customer_name, phone, city, address, payment_method, payment_status, catalog_items, custom_items, discount_amount, delivery_charges):
    items = []
    subtotal = 0.0
    for item in catalog_items:
        quantity = int(item.get("quantity") or 1)
        unit_price = parse_money(item.get("price"))
        line_total = round(unit_price * quantity, 2)
        subtotal += line_total
        items.append({"title": item.get("title") or "Product", "quantity": quantity, "image": item.get("image") or "", "unit_price": unit_price, "line_total": line_total})
    for item in custom_items:
        quantity = int(item.get("quantity") or 1)
        unit_price = parse_money(item.get("price"))
        line_total = round(unit_price * quantity, 2)
        subtotal += line_total
        items.append({"title": item.get("title") or "Custom product", "quantity": quantity, "image": item.get("image") or "", "unit_price": unit_price, "line_total": line_total})
    total = round(subtotal - discount_amount + delivery_charges, 2)
    amount_paid = total if payment_status == "Paid" else 0.0
    balance_due = round(max(total - amount_paid, 0), 2)
    return {
        "order_id": order_name,
        "customer_name": customer_name,
        "customer_phone": phone,
        "customer_city": city,
        "customer_address": address,
        "status": "Created",
        "items": items,
        "totals": {
            "subtotal": round(subtotal, 2),
            "discount": round(discount_amount, 2),
            "delivery_charges": round(delivery_charges, 2),
            "total": round(total, 2),
            "advance_paid": round(amount_paid, 2),
            "balance_due": round(balance_due, 2),
        },
    }


def refresh_created_portal_order(result):
    order_id = result.get("order_id")
    if order_id:
        threading.Thread(target=background_webhook_processor, args=(order_id,), daemon=True).start()


def create_portal_order_once(payload):
    request_id = payload.get("request_id")
    if not request_id:
        return create_shopify_employee_order(payload)
    key = f"portal-order-draft:{request_id}"
    with lock_portal_order(key):
        return create_shopify_employee_order(payload, draft_key=key)


def create_shopify_employee_order(payload, *, draft_key=None):
    customer_name = (payload.get("customer_name") or "").strip()
    phone = (payload.get("phone") or "").strip()
    city = (payload.get("city") or "").strip()
    address = (payload.get("address") or "").strip()
    payment_method = (payload.get("payment_method") or "").strip()
    payment_status = (payload.get("payment_status") or "Unpaid").strip().title()
    discount_amount = float(order_money(payload.get("discount_amount")))
    delivery_charges = float(order_money(payload.get("delivery_charges")))
    catalog_items = payload.get("catalog_items") or []
    custom_items = payload.get("custom_items") or []
    notes = (payload.get("notes") or "").strip()
    if not customer_name:
        raise ValueError("Customer name is required.")
    if not phone:
        raise ValueError("Phone number is required.")
    normalized_phone = normalize_lookup_phone(phone)
    # Shopify may have prepended +1 to a Pakistani mobile saved under a US address.
    if misprefixed := re.fullmatch(r"\+10(3[0-9]{9})", normalized_phone):
        phone = "+92" + misprefixed.group(1)
    elif normalized_phone.startswith("+92"):
        phone = normalized_phone
    if payment_method not in {"Cash on Delivery", "Bank Deposit"}:
        raise ValueError("Choose Cash on Delivery or Bank Deposit.")
    if payment_status not in {"Paid", "Unpaid"}:
        raise ValueError("Choose Paid or Unpaid.")

    line_items = []
    normalized_custom_items = []
    for item in catalog_items:
        variant_id = item.get("variant_id")
        quantity = int(item.get("quantity") or 1)
        if not variant_id or quantity < 1:
            continue
        line_item = {"variant_id": int(variant_id), "quantity": quantity}
        override_price = parse_money(item.get("price"))
        if override_price > 0:
            line_item["original_unit_price"] = override_price
        line_items.append(line_item)
    for item in custom_items:
        title = (item.get("title") or "").strip()
        if not title:
            continue
        custom_item = {"title": title, "price": parse_money(item.get("price")), "quantity": int(item.get("quantity") or 1), "image": (item.get("image") or "").strip()}
        normalized_custom_items.append(custom_item)
        line_items.append({"title": title, "original_unit_price": custom_item["price"], "quantity": custom_item["quantity"]})
    if not line_items:
        raise ValueError("At least one product is required.")

    first_name, last_name = split_customer_name(customer_name)
    replacement = payload.get("replacement_order")
    subtotal = round(sum(parse_money(item.get("price")) * int(item.get("quantity") or 1)
                         for item in catalog_items + normalized_custom_items), 2)
    if discount_amount > subtotal:
        raise ValueError("The discount cannot exceed the item subtotal.")
    draft_record = json.loads(get_app_setting(draft_key, "{}")) if draft_key else {}
    prior_draft = draft_record.get("id")
    if draft_key:
        fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        if prior_draft and draft_record["fingerprint"] != fingerprint:
            raise ValueError("A draft was already saved for this submission. Reload Add Order before submitting changes.")
    draft_order = shopify.DraftOrder.find(prior_draft) if prior_draft else shopify.DraftOrder()
    completed = bool(getattr(draft_order, "order_id", None))
    customer_id = None
    if not completed:
        if replacement:
            if "shopify_customer_id" in payload:
                customer_id = payload["shopify_customer_id"]
            elif payload.get("original_id"):
                original = load_original_order(f'gid://shopify/Order/{payload["original_id"]}')
                customer_id = original.get("shopify_customer_id")
        if not customer_id:
            customer_id = find_portal_customer_id(phone)
    update_addresses = prior_draft and not completed and any(
        getattr(getattr(draft_order, field, None), "country_code", None) != "PK"
        for field in ("shipping_address", "billing_address")
    )
    draft_order.line_items = line_items
    if notes:
        draft_order.note = notes
    if replacement:
        draft_order.tags = "Replacement"
    order_address = {
        "first_name": first_name, "last_name": last_name or "Customer", "phone": phone,
        "address1": address, "city": city, "country": "Pakistan", "country_code": "PK",
    }
    original_address = payload.get("replacement_address", {})
    if replacement and original_address.get("country_code") == "PK":
        order_address.update({key: original_address[key] for key in ("province_code", "zip") if original_address.get(key)})
    draft_order.shipping_address = order_address
    draft_order.billing_address = order_address
    draft_order.use_customer_default_address = False
    draft_customer_id = getattr(getattr(draft_order, "customer", None), "id", None)
    update_customer = prior_draft and customer_id and str(draft_customer_id) != str(customer_id)
    if customer_id:
        draft_order.customer = {"id": int(customer_id)}
    elif not prior_draft:
        draft_order.customer = {"first_name": first_name, "last_name": last_name or "Customer", "phone": phone}
    if discount_amount > 0:
        label = "Exchange credit" if replacement else "Portal discount"
        draft_order.applied_discount = {"description": label, "value_type": "fixed_amount", "value": discount_amount, "amount": discount_amount, "title": label}
    if delivery_charges > 0:
        draft_order.shipping_line = {"title": "Replacement charges" if replacement else "Delivery Charges", "price": delivery_charges, "custom": True}
    if (not prior_draft or update_addresses or update_customer) and not draft_order.save():
        raise RuntimeError("Shopify could not save the draft order.")
    if not prior_draft and draft_key and not set_app_setting(draft_key, json.dumps({"id": draft_order.id, "fingerprint": fingerprint})):
        raise RuntimeError("Draft saved but could not record its ID. Check Shopify before resubmitting.")
    if not getattr(draft_order, "order_id", None):
        if replacement and (getattr(draft_order, "total_price", None) is None
                            or order_money(draft_order.total_price) != order_money(payload["expected_total"])):
            raise ValueError("Shopify calculated a different total. Review the draft in Shopify before completing it.")
        draft_order.complete({"payment_pending": payment_status != "Paid"})
    refreshed = shopify.DraftOrder.find(draft_order.id)
    order_id = getattr(refreshed, "order_id", None) or getattr(draft_order, "order_id", None)
    order_name = getattr(refreshed, "name", "") or getattr(draft_order, "name", "") or ""
    if not order_id:
        raise RuntimeError("Shopify created the draft, but the completed order ID did not come back.")
    return {
        "draft_order_id": getattr(draft_order, "id", None),
        "order_id": order_id,
        "order_name": order_name,
        "invoice": build_employee_invoice_payload(order_name, customer_name, phone, city, address, payment_method, payment_status, catalog_items, normalized_custom_items, discount_amount, delivery_charges),
    }


@app.route("/orders")
def mobile_orders():
    if not admin_portal_is_authenticated():
        return employee_portal_orders()
    return render_template("orders.html", all_orders=build_pending_orders_mobile_data(), employee_portal_mode=False)


@app.route("/employee_portal", methods=["GET", "POST"])
def employee_portal():
    next_url = employee_portal_safe_next_url(request.values.get("next"))
    if request.method == "POST":
        submitted_password = (request.form.get("password") or "").strip()
        identity = verify_employee_password(request.form.get("username", ""), submitted_password, EMPLOYEE_PORTAL_PASSWORD)
        if identity:
            session.pop(ADMIN_PORTAL_SESSION_KEY, None)
            session.pop(AABROO_PORTAL_SESSION_KEY, None)
            session[EMPLOYEE_PORTAL_SESSION_KEY] = identity
            session.permanent = True
            return redirect(next_url)
        return render_template("admin_portal.html", view="login", staff_shell=True, login_error="Sign-in failed. Try again.", next_url=next_url, named_accounts=employee_accounts() is not None, passkey_available=employee_accounts() is None and bool(load_employee_passkeys())), 401
    named_accounts = employee_accounts() is not None
    if not employee_portal_is_authenticated():
        return render_template("admin_portal.html", view="login", staff_shell=True, login_error="", next_url=next_url,
                               named_accounts=named_accounts, passkey_available=not named_accounts and bool(load_employee_passkeys()))
    sections = build_admin_mobile_sections(staff=True)
    selected = request.args.get("section", "dashboard")
    if selected not in {section["id"] for section in sections}:
        selected = "dashboard"
    return render_template("admin_portal.html", view="portal", staff_shell=True, sections=sections,
                           selected_section=selected, passkey_available=False)


@app.get("/employee_portal/scanner")
def employee_portal_scanner():
    named_accounts = employee_accounts() is not None
    return render_template("employee_portal.html", view="portal", employee_orders=build_employee_portal_orders(),
                           named_accounts=named_accounts, passkey_available=not named_accounts and bool(load_employee_passkeys()))


@app.route("/employee_portal/passkeys/register/options", methods=["POST"])
def employee_passkey_registration_options():
    if not employee_portal_is_authenticated() or employee_accounts() is not None:
        return jsonify({"success": False, "error": "Password login required."}), 401
    options = generate_registration_options(
        rp_id=ADMIN_PORTAL_RP_ID, rp_name="Alkaramat Employee",
        user_id=b"alkaramat-employee", user_name="employee@alkaramat", user_display_name="Alkaramat Employee",
        exclude_credentials=_admin_passkey_descriptors(load_employee_passkeys()),
        authenticator_selection=AuthenticatorSelectionCriteria(resident_key=ResidentKeyRequirement.PREFERRED, user_verification=UserVerificationRequirement.REQUIRED),
    )
    session[EMPLOYEE_PASSKEY_CHALLENGE_KEY] = base64.urlsafe_b64encode(options.challenge).decode().rstrip("=")
    return app.response_class(options_to_json(options), mimetype="application/json")


@app.route("/employee_portal/passkeys/register/verify", methods=["POST"])
def employee_passkey_registration_verify():
    if not employee_portal_is_authenticated() or employee_accounts() is not None:
        return jsonify({"success": False, "error": "Password login required."}), 401
    data = request.get_json(silent=True) or {}
    challenge = session.pop(EMPLOYEE_PASSKEY_CHALLENGE_KEY, "")
    try:
        verified = verify_registration_response(credential=data.get("credential"), expected_challenge=base64url_to_bytes(challenge), expected_rp_id=ADMIN_PORTAL_RP_ID, expected_origin=ADMIN_PORTAL_ORIGIN, require_user_verification=True)
        if not save_employee_passkey(verified.credential_id, verified.credential_public_key, verified.sign_count, str(data.get("device_name") or "Mobile device")[:80]):
            raise RuntimeError("Could not save passkey")
        return jsonify({"success": True, "message": "Fingerprint login is ready."})
    except Exception as error:
        print(f"Employee passkey registration failed: {error}")
        return jsonify({"success": False, "error": "Passkey setup could not be verified."}), 400


@app.route("/employee_portal/passkeys/login/options", methods=["POST"])
def employee_passkey_login_options():
    if employee_accounts() is not None:
        return jsonify({"success": False, "error": "Sign in with your employee account."}), 403
    passkeys = load_employee_passkeys()
    if not passkeys:
        return jsonify({"success": False, "error": "Log in with the password once to enable fingerprint login."}), 404
    options = generate_authentication_options(rp_id=ADMIN_PORTAL_RP_ID, allow_credentials=_admin_passkey_descriptors(passkeys), user_verification=UserVerificationRequirement.REQUIRED)
    session[EMPLOYEE_PASSKEY_CHALLENGE_KEY] = base64.urlsafe_b64encode(options.challenge).decode().rstrip("=")
    return app.response_class(options_to_json(options), mimetype="application/json")


@app.route("/employee_portal/passkeys/login/verify", methods=["POST"])
def employee_passkey_login_verify():
    if employee_accounts() is not None:
        return jsonify({"success": False, "error": "Sign in with your employee account."}), 403
    data = request.get_json(silent=True) or {}; credential = data.get("credential") or {}
    challenge = session.pop(EMPLOYEE_PASSKEY_CHALLENGE_KEY, "")
    try:
        credential_id = base64url_to_bytes(credential.get("id") or "")
        passkey = next((row for row in load_employee_passkeys() if bytes(row["credential_id"]) == credential_id), None)
        if not passkey: raise ValueError("Unknown passkey")
        verified = verify_authentication_response(credential=credential, expected_challenge=base64url_to_bytes(challenge), expected_rp_id=ADMIN_PORTAL_RP_ID, expected_origin=ADMIN_PORTAL_ORIGIN, credential_public_key=bytes(passkey["public_key"]), credential_current_sign_count=int(passkey["sign_count"] or 0), require_user_verification=True)
        update_employee_passkey_usage(credential_id, verified.new_sign_count)
        session.pop(ADMIN_PORTAL_SESSION_KEY, None)
        session.pop(AABROO_PORTAL_SESSION_KEY, None)
        session[EMPLOYEE_PORTAL_SESSION_KEY] = True
        session.permanent = True
        return jsonify({"success": True, "redirect": employee_portal_safe_next_url(data.get("next"))})
    except Exception as error:
        print(f"Employee passkey login failed: {error}")
        return jsonify({"success": False, "error": "Fingerprint login was not verified."}), 401


@app.route("/employee_portal/orders")
def employee_portal_orders():
    if not employee_portal_is_authenticated():
        return redirect(url_for("employee_portal", next="/employee_portal/orders"))
    if request.args.get("show_add_order") == "1":
        return redirect(url_for("employee_portal_order_editor"))
    can_adjust = admin_portal_is_authenticated()
    return render_template("orders.html", all_orders=build_pending_orders_mobile_data(include_costs=can_adjust),
                           employee_portal_mode=True, can_adjust_order=can_adjust)


@app.get("/employee_portal/order-editor")
def employee_portal_order_editor():
    return render_template("orders.html", all_orders=[], employee_portal_mode=True,
                           can_adjust_order=admin_portal_is_authenticated(), order_editor_only=True,
                           order_editor_popup=request.args.get("popup") == "1")


@app.route("/employee_portal/load-sheets")
def employee_portal_load_sheets():
    if not employee_portal_is_authenticated():
        return redirect(url_for("employee_portal", next="/employee_portal/load-sheets"))
    return render_template("load_sheets.html", load_sheets=load_trax_load_sheet_logs())


def employee_actor():
    identity = session.get(EMPLOYEE_PORTAL_SESSION_KEY)
    return identity["name"] if isinstance(identity, dict) else "employee"


def employee_trax_booking_payload(data, cities):
    requested_orders = data.get("orders") or [data]
    if not isinstance(requested_orders, list) or not 1 <= len(requested_orders) <= 30:
        raise ValueError("Select between 1 and 30 orders.")
    order_selections = []
    cod = parcel_value = 0
    shipping_customer = None
    for selection in requested_orders:
        resource_id = str(selection.get("order_id") or "")
        if any(row["order_id"] == resource_id for row in order_selections):
            raise ValueError("Select each order once.")
        order = find_cached_order(resource_id)
        if not order or order.get("cancelled_at") or resource_id in cancelled_dashboard_order_ids:
            raise ValueError("This order is no longer available.")
        items = order.get("line_items") or []
        available = [
            {"line_item_id": item["line_item_id"], "quantity": int(item.get("fulfillable_quantity", item.get("quantity")) or 0)}
            for item in items
            if item.get("line_item_id") and int(item.get("fulfillable_quantity", item.get("quantity")) or 0) > 0
            and str(item.get("tracking_number") or "N/A") == "N/A"
        ]
        selected = validate_booking_selection(order, selection.get("items") if "items" in selection else available)
        selected_quantities = {str(row["line_item_id"]): row["quantity"] for row in selected}
        if len(selected_quantities) != len(selected):
            raise ValueError("Select each item once.")
        payment = str(order.get("financial_status") or "").strip().casefold()
        if payment not in {"paid", "pending", "unpaid"}:
            raise ValueError("Ask an admin to confirm the COD for this payment status.")
        if payment != "paid" and (
            selected_quantities != {str(row["line_item_id"]): row["quantity"] for row in available}
            or any(str(item.get("tracking_number") or "N/A") != "N/A" for item in items)
        ):
            raise ValueError("Ask an admin to allocate COD for a split shipment.")
        total = parse_money(order.get("current_total_price", order.get("total_price")))
        cod += 0 if payment == "paid" else total
        parcel_value += total
        order_selections.append({"order_id": resource_id, "items": selected})
        if shipping_customer is None:
            shipping_customer = order.get("customer_details") or {}
    city = next((city for city in cities if str(city["id"]) == str(data.get("destination_city_id"))), None)
    city = city or match_trax_city(shipping_customer.get("city"), cities)
    if not city:
        raise ValueError("Choose a valid Trax destination city.")
    return {
        "orders": order_selections, "order_id": order_selections[0]["order_id"],
        "items": order_selections[0]["items"], "destination_city_id": city["id"],
        "service_type": data.get("service_type"), "weight": data.get("weight"),
        "customer_name": data.get("customer_name") or shipping_customer.get("name"),
        "customer_phone": data.get("customer_phone") or shipping_customer.get("phone"),
        "customer_address": data.get("customer_address") or shipping_customer.get("address"),
        "special_instruction": data.get("special_instruction"), "product_name": data.get("product_name"),
        "cod_amount": cod, "parcel_value": parcel_value,
        "replacement_confirmed": data.get("replacement_confirmed") in (True, "yes"),
    }


@app.get("/employee_portal/work")
def employee_portal_work():
    view = request.args.get("view", "picking")
    if view not in {"picking", "bookings", "shipments", "followup"}:
        abort(404)
    query = request.args.get("q", "").strip()[:100].casefold()
    rows, logs, advice, contacts, status_options = [], [], [], {}, set()
    error = ""
    if view == "picking":
        counts = {}
        for order in build_pending_orders_mobile_data(include_costs=False):
            for item in order["items_list"]:
                if item.get("applied_status") in {"Packed", "Delivered in Lahore", "Cancelled by Employee"}:
                    continue
                key = (item.get("item_title") or "Item", str(item.get("variant_id") or ""))
                group = counts.setdefault(key, {"title": key[0], "image": item.get("item_image"), "quantity": 0, "orders": set()})
                group["quantity"] += int(item["quantity"] or 0)
                group["orders"].add(order["order_id"])
        rows = sorted(counts.values(), key=lambda row: row["title"].casefold())
    elif view == "bookings":
        try:
            cities = fetch_booking_metadata().get("cities", [])
        except Exception:
            error = "The courier booking service is unavailable. Try again shortly."
        booking_history = load_trax_booking_logs()
        logs = booking_history[:25]
        booked_ids = {str(selection.get("order_id")) for log in booking_history
                      for selection in (log.get("shopify_orders") or [{"order_id": log.get("shopify_order_id")}])}
        for row in build_trax_booking_orders(cities):
            if row["id"] in booked_ids:
                continue
            try:
                booking = employee_trax_booking_payload({"order_id": row["id"]}, cities)
            except ValueError as reason:
                row["booking_error"] = str(reason)
                row["cod"] = None
            else:
                row["cod"] = booking["cod_amount"]
            rows.append(row)
    elif view == "shipments":
        status = request.args.get("status", "")
        for order in build_employee_portal_orders():
            for item in order["items"]:
                bucket = normalize_status_bucket(item.get("status") or order.get("status"))
                tracking = str(item.get("tracking_number") or "")
                status_options.add(bucket)
                if status and bucket != status:
                    continue
                if query and query not in f'{order["order_id"]} {tracking} {item["title"]} {order["customer_name"]}'.casefold():
                    continue
                rows.append({"number": order["order_id"], "title": item["title"], "quantity": item["quantity"],
                             "tracking": tracking if tracking != "N/A" else "", "status": bucket, "source": order["source_label"]})
    else:
        rows = build_undelivered_order_view(order_details)
        contacts = load_delivery_followup_contacts([row.get("id") for row in rows])
        try:
            async def pending_advice():
                async with aiohttp.ClientSession() as client:
                    return visible_shipper_advice_rows(await fetch_pending_shipper_advice(client))
            advice = asyncio.run(pending_advice())
        except Exception:
            error = "Shipper advice is temporarily unavailable."
    page = max(1, request.args.get("page", 1, type=int))
    pages = max(1, (len(rows) + 49) // 50)
    page = min(page, pages)
    if view != "picking":
        rows = rows[(page - 1) * 50:page * 50]
    return render_template("employee_work.html", view=view, rows=rows, logs=logs, advice=advice,
                           contacts=contacts, outcomes=DELIVERY_CONTACT_OUTCOMES, error=error,
                           page=page, pages=pages, status_options=sorted(status_options))


@app.post("/employee_portal/bookings")
def employee_book_order():
    try:
        with trax_booking_lock:
            response = submit_trax_bookings([request.form.to_dict()], employee=True)
        if isinstance(response, tuple):
            message = response[0].get_json().get("error")
            flash(message or "Could not book this order.", "error")
        else:
            result = response.get_json()["results"][0]
            if result["success"]:
                tracking = result["tracking_no"]
                if not result["shopify_fulfilled"]:
                    flash(f"Booked as {tracking}. Ask an admin to retry Shopify fulfillment.", "error")
                else:
                    flash(f"Booked as {tracking}. The label is in Recent bookings.", "success")
            else:
                flash(result.get("error") or "Could not book this order.", "error")
    except (TypeError, ValueError):
        flash("Check the booking details and try again.", "error")
    return redirect(url_for("employee_portal_work", view="bookings"))


@app.post("/employee_portal/followup/contact")
def employee_delivery_contact():
    data = request.form.to_dict()
    eligible = build_undelivered_order_view(order_details)
    if not any(str(order.get("id")) == data.get("order_id") for order in eligible):
        abort(404)
    response = record_delivery_contact(data)
    payload = (response[0] if isinstance(response, tuple) else response).get_json()
    flash(payload.get("error") or "Contact note saved.", "error" if not payload.get("success") else "success")
    return redirect(url_for("employee_portal_work", view="followup"))


@app.post("/employee_portal/followup/advice")
def employee_shipper_advice():
    response = submit_portal_shipper_advice(request.form.to_dict())
    payload = (response[0] if isinstance(response, tuple) else response).get_json()
    flash(payload.get("error") or payload.get("message") or "Advice sent.", "error" if not payload.get("success") else "success")
    return redirect(url_for("employee_portal_work", view="followup"))


@app.route("/employee_portal/products")
def employee_portal_products():
    if not employee_portal_is_authenticated():
        return jsonify({"success": False, "error": "Unauthorized"}), 401
    return jsonify({"success": True, "products": get_active_shopify_products(include_costs=False)})


@app.post("/employee_portal/replacement/original")
def employee_replacement_original():
    data = request.get_json(silent=True)
    reference = data.get("reference") if isinstance(data, dict) else None
    if not isinstance(reference, str) or len(reference) > 160:
        return jsonify({"success": False, "error": "Enter the original Shopify order number or ID."}), 400
    try:
        original = load_original_order(reference)
        return jsonify({"success": True, "original": {key: value for key, value in original.items() if key not in {"address_details", "shopify_customer_id"}}})
    except ValueError as error:
        return jsonify({"success": False, "error": str(error)}), 400
    except (requests.RequestException, RuntimeError):
        return jsonify({"success": False, "error": "Could not look up the original order in Shopify."}), 502


@app.route("/employee_portal/create-order", methods=["POST"])
def employee_portal_create_order():
    if not employee_portal_is_authenticated():
        return jsonify({"success": False, "error": "Unauthorized"}), 401
    data = request.get_json(silent=True)
    try:
        if not isinstance(data, dict):
            raise ValueError("Invalid order.")
        request_id = data.get("request_id")
        if request_id is not None and (not isinstance(request_id, str) or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", request_id)):
            raise ValueError("Invalid order request. Reopen Add Order and try again.")
        for key in ("replacement_order", "replacement_address", "exchange_summary", "expected_total", "shopify_customer_id"):
            data.pop(key, None)
        for key in ("customer_name", "phone", "address", "city", "notes"):
            value = data.get(key, "")
            if not isinstance(value, str) or len(value) > 2000:
                raise ValueError("Check the customer information and notes.")
            data[key] = value.strip()
        owner = admin_portal_is_authenticated()
        replacement = data.get("order_type") == "replacement"
        if replacement:
            original_id = data.get("original_id")
            if not request_id or not isinstance(original_id, str) or not re.fullmatch(r"[0-9]{1,20}", original_id):
                raise ValueError("Load the original order before creating a replacement.")
            original = load_original_order(f"gid://shopify/Order/{original_id}")
            data = price_replacement(data, original, get_active_shopify_products(include_costs=False))
        elif not owner:
            data = employee_catalog_order(data)
        if not owner and replacement:
            if not data["customer_name"] or not data["phone"]:
                raise ValueError("Customer name and phone number are required.")
            if data.get("payment_method") not in {"Cash on Delivery", "Bank Deposit"}:
                raise ValueError("Choose Cash on Delivery or Bank Deposit.")
            items = ", ".join(f'{item["title"]} ×{item["quantity"]}' for item in data["catalog_items"])
            details = (f'Exchange {data["exchange_summary"]} · Extra charges PKR {data["delivery_charges"]:,.2f}'
                       f' · Credit PKR {data["discount_amount"]:,.2f} · Total PKR {data["expected_total"]:,.2f}'
                       f' · {data["payment_status"]}')
            status = create_employee_action_request(f"create-order:{request_id}", {
                "kind": "create_order",
                "order_payload": data,
                "requested_status": "Replacement order",
                "order_id": data["replacement_order"].lstrip("#"),
                "item_title": items,
                "customer_name": data["customer_name"],
                "customer_city": data["city"],
                "customer_phone": data["phone"],
                "requested_by": employee_actor(),
                "remarks": details,
            })
            message = "This order has already been approved." if status == "approved" else "Sent to admin for approval."
            return jsonify({"success": True, "approval_required": True, "message": message})
        result = create_portal_order_once(data)
        refresh_created_portal_order(result)
        return jsonify(
            {
                "success": True,
                "draft_order_id": result.get("draft_order_id"),
                "order_id": result.get("order_id"),
                "order_name": result.get("order_name"),
                "invoice": result.get("invoice"),
            }
        )
    except Exception as error:
        print(f"Employee order create failed: {error}")
        return jsonify({"success": False, "error": str(error)}), 400


@app.route("/employee_portal/logout", methods=["POST"])
def employee_portal_logout():
    session.pop(EMPLOYEE_PORTAL_SESSION_KEY, None)
    return redirect(url_for("employee_portal"))


@app.route("/employee_portal/updates")
def employee_portal_updates():
    if not employee_portal_is_authenticated():
        return jsonify({"success": False, "error": "Unauthorized"}), 401
    orders = build_employee_portal_orders()
    summaries = [
        {
            "id": f"{order.get('source')}:{order.get('order_id')}",
            "order_id": order.get("order_id"),
            "source": order.get("source"),
            "created_at": order.get("created_at"),
        }
        for order in orders
    ]
    summaries.sort(key=lambda item: parse_date_timestamp(item.get("created_at")), reverse=True)
    return jsonify(
        {
            "success": True,
            "count": len(summaries),
            "order_ids": [item["id"] for item in summaries],
            "latest": summaries[:6],
            "generated_at": datetime.now().isoformat(timespec="seconds"),
        }
    )


@app.route("/employee_portal/report", methods=["POST"])
def employee_portal_report():
    if not employee_portal_is_authenticated():
        return jsonify({"success": False, "error": "Unauthorized"}), 401
    data = request.get_json() or {}
    mode = (data.get("mode") or "").strip().lower()
    scanned_orders = data.get("orders") or []
    warehouse_tag = str(data.get("warehouse_tag") or "").strip()
    allowed_warehouse_tags = {"Azam Market", "Engineer Town"}
    if mode not in {"dispatch", "return"}:
        return jsonify({"success": False, "error": "Invalid report mode."}), 400
    if not isinstance(scanned_orders, list) or not 1 <= len(scanned_orders) <= 250:
        return jsonify({"success": False, "error": "Scan between 1 and 250 orders."}), 400
    if warehouse_tag not in allowed_warehouse_tags:
        return jsonify({"success": False, "error": "Select Azam Market or Engineer Town."}), 400
    tag_name = "Dispatched" if mode == "dispatch" else "Return Received"
    tagged_count = 0
    queued_count = 0
    skipped_count = 0
    failed = []
    seen_order_keys = set()
    tagged_by_source = {}
    authorized_orders = {
        (order.get("source"), str(order.get("shopify_id") or "")): order
        for order in build_employee_portal_orders()
    } if not admin_portal_is_authenticated() else None
    for entry in scanned_orders:
        if not isinstance(entry, dict):
            skipped_count += 1
            continue
        source = str(entry.get("source") or "").strip().lower()
        shopify_id = str(entry.get("shopify_id") or "").strip()
        if not source or not shopify_id:
            skipped_count += 1
            continue
        order_key = (source, shopify_id)
        if order_key in seen_order_keys or (authorized_orders is not None and order_key not in authorized_orders):
            skipped_count += 1
            continue
        seen_order_keys.add(order_key)
        try:
            if mode == "return" and authorized_orders is not None:
                if source not in {"shopify", "aabroo"}:
                    raise ValueError("This source needs manual return processing.")
                queue_employee_cancellation(authorized_orders[order_key], source, shopify_id, tag_name, warehouse_tag)
                queued_count += 1
            elif apply_employee_portal_order_tag(source, shopify_id, tag_name):
                if not apply_employee_portal_order_tag(source, shopify_id, warehouse_tag, include_date=False):
                    raise RuntimeError(f"Could not apply warehouse tag: {warehouse_tag}")
                tagged_count += 1
                label = employee_portal_source_label(source)
                tagged_by_source[label] = tagged_by_source.get(label, 0) + 1
            else:
                skipped_count += 1
        except Exception as error:
            failed.append({"source": source, "order_id": entry.get("order_id") or shopify_id, "error": str(error)})
    return jsonify(
        {
            "success": not failed,
            "tagged_count": tagged_count,
            "queued_count": queued_count,
            "skipped_count": skipped_count,
            "failed_count": len(failed),
            "failed": failed[:5],
            "tagged_by_source": tagged_by_source,
            "tag_name": tag_name,
            "warehouse_tag": warehouse_tag,
        }
    ), 207 if failed else 200


@app.route("/dispatch", methods=["GET"])
def dispatch_orders():
    return jsonify(build_employee_portal_orders())


@app.route("/return", methods=["GET"])
def return_orders():
    return jsonify(build_employee_portal_orders())


@app.route("/scan", methods=["GET", "POST"])
def employee_scan_lookup():
    search_term = (request.args.get("term") or request.form.get("search_term") or "").split(",")[0].strip()
    if not search_term:
        return render_template("scan.html")
    order_found = find_employee_portal_order(search_term)
    if request.method == "POST":
        if order_found:
            order_found = {
                "line_items": [
                    {"product_title": item.get("title"), "quantity": item.get("quantity"), "image_src": item.get("image")}
                    for item in order_found.get("items", [])
                ]
            }
        return render_template("scan.html", search_term=search_term, order_found=order_found)
    return jsonify(order_found if order_found else {"error": "Order not found"}), 200 if order_found else 404


@app.route("/update_status", methods=["POST"])
def update_status():
    data = request.get_json() or {}
    order_id = str(data.get("order_id") or "")
    tracking_number = str(data.get("tracking_number") or "N/A")
    status = str(data.get("status") or "")
    key = f"{order_id}:{tracking_number}"
    if status not in {"Packed", "Manufactured", "Delivered in Lahore", "Cancelled by Employee"}:
        return jsonify({"success": False, "error": "Choose a supported order status."}), 400
    if not admin_portal_is_authenticated():
        order = find_employee_portal_order(order_id)
        item_numbers = {str(item.get("tracking_number") or "N/A") for item in (order or {}).get("items", [])}
        if not order or order_id != str(order.get("order_id")) or tracking_number not in item_numbers:
            return jsonify({"success": False, "error": "Order item not found."}), 404
        if status in {"Delivered in Lahore", "Cancelled by Employee"} and (
            order.get("source") != "shopify" or (status == "Delivered in Lahore" and not is_lahore_city(order.get("customer_city")))
        ):
            return jsonify({"success": False, "error": "This order is not eligible for that request."}), 400
    if status == "Cancelled by Employee" and not admin_portal_is_authenticated():
        try:
            message = queue_employee_cancellation(order, "shopify", order["shopify_id"], "Cancelled")
        except Exception:
            app.logger.exception("Could not queue order cancellation")
            return jsonify({"success": False, "error": "Could not queue the request. Try again."}), 503
        return jsonify({"success": True, "approval_required": True, "message": message})
    upsert_order_status(key, status)
    response_message = f"Status updated to {status} for {order_id} ({tracking_number})"

    if status == "Delivered in Lahore" and admin_portal_is_authenticated():
        matching_order = next((order for order in order_details if normalize_scan_term(order.get("order_num")) == normalize_scan_term(order_id)), None)
        if matching_order and matching_order.get("order_id"):
            try:
                if apply_shopify_order_tag(matching_order["order_id"], "Delivered in Lahore"):
                    response_message = f"{response_message}. Shopify tag applied: Delivered in Lahore."
            except Exception as error:
                print(f"Could not apply Lahore tag: {error}")
    return jsonify({"message": response_message})


@app.get("/admin/employee-approvals")
def employee_approvals_page():
    try:
        approvals = build_employee_approval_items(require_queue=True)
    except Exception:
        app.logger.warning("Could not load employee approvals", exc_info=True)
        return render_template("employee_approvals.html", approval_error=True, employee_approvals=[]), 503
    return render_template("employee_approvals.html", employee_approvals=approvals)


@app.route("/employee_status/approve", methods=["POST"])
def approve_employee_status():
    data = request.get_json(silent=True) or {}
    if data.get("request_id"):
        decision = data.get("decision", "approve")
        if decision not in {"approve", "decline"}:
            return jsonify({"success": False, "error": "Choose approve or decline."}), 400
        try:
            message = resolve_employee_action_request(str(data["request_id"]), decision, apply_employee_action)
        except Exception as error:
            return jsonify({"success": False, "error": str(error)}), 502
        if message is None:
            return jsonify({"success": False, "error": "This request is no longer pending or is being processed."}), 409
        return jsonify({"success": True, "message": message})
    order_id = str(data.get("order_id") or "")
    shopify_id = str(data.get("shopify_id") or "").strip()
    tracking_number = str(data.get("tracking_number") or "N/A")
    requested_status = str(data.get("requested_status") or "").strip()
    key = f"{order_id}:{tracking_number}"
    if requested_status not in {"Delivered in Lahore", "Cancelled by Employee"}:
        return jsonify({"success": False, "error": "Unsupported employee approval status."}), 400
    matching_order = next((order for order in order_details if normalize_scan_term(order.get("order_num")) == normalize_scan_term(order_id)), None)
    if not matching_order:
        return jsonify({"success": False, "error": "Shopify order not found."}), 404
    resource_id = str(matching_order.get("id") or matching_order.get("shopify_id") or "").strip()
    if shopify_id and shopify_id != resource_id:
        return jsonify({"success": False, "error": "Shopify order does not match the approval."}), 400
    if load_order_statuses().get(key) != requested_status:
        return jsonify({"success": False, "error": "This request is no longer awaiting approval."}), 409
    if not resource_id:
        return jsonify({"success": False, "error": "Shopify resource ID is missing."}), 404
    try:
        tag_name = "Delivered in Lahore" if requested_status == "Delivered in Lahore" else "Cancelled by Employee"
        if requested_status == "Cancelled by Employee":
            cancel_order(resource_id)
            remove_cancelled_dashboard_order(resource_id)
        if not apply_shopify_order_tag(resource_id, tag_name, include_date=True):
            raise RuntimeError("Could not save the order tag.")
        delete_order_status(key)
        return jsonify({"success": True, "message": f"Approved {requested_status} for {order_id}.", "warnings": []})
    except Exception as error:
        return jsonify({"success": False, "error": str(error)}), 500


@app.route("/product-costs")
def product_costs():
    return render_template("product_costs.html", products=build_product_cost_rows())


def _finance_csrf_token():
    token = session.get("finance_csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["finance_csrf_token"] = token
    return token


def _require_finance_csrf():
    supplied = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token") or ""
    if not supplied or not secrets.compare_digest(supplied, session.get("finance_csrf_token", "")):
        abort(400, "This finance form expired. Reload the page and try again.")


@app.route("/finance")
def finance_page():
    if not admin_portal_is_authenticated():
        return redirect(url_for("admin_portal", section="finance"))
    try:
        period = (request.args.get("period") or datetime.now().strftime("%Y-%m")).strip()
        period_start = datetime.strptime(period, "%Y-%m").date().replace(day=1)
        dashboard = finance_dashboard(period_start)
        error = ""
    except Exception as finance_error:
        print(f"Finance dashboard error: {finance_error}")
        dashboard = {"accounts": [], "journals": [], "by_key": {}, "income": 0, "expenses": 0, "profit": 0}
        error = str(finance_error)
    unpaid_cheques = {"count": 0, "amount": 0, "rows": []}
    try:
        async def load_finance_cheques():
            async with aiohttp.ClientSession() as client:
                return await fetch_digidokaan_payments(client)
        payment_dashboard = build_digidokaan_payment_dashboard(asyncio.run(load_finance_cheques()))
        outstanding_card = next(
            (card for card in payment_dashboard.get("cards", []) if card.get("label") == "Outstanding payment"),
            {},
        )
        unpaid_cheques["amount"] = parse_money(outstanding_card.get("value"), 0)
        unpaid_cheques["count"] = parse_int(outstanding_card.get("count"), 0)
        paid_words = ("paid", "cleared", "completed", "disbursed", "transferred", "success")
        for cheque in payment_dashboard.get("cheques", []):
            status = str(cheque.get("status") or cheque.get("settlement_status") or "").strip().casefold()
            is_unpaid = "unpaid" in status or "not paid" in status or not any(word in status for word in paid_words)
            amount = parse_money(cheque.get("amount") or cheque.get("cheque_amount") or cheque.get("settlement_amount"), 0)
            if is_unpaid and amount > 0:
                unpaid_cheques["rows"].append(cheque)
        unpaid_cheques["cheque_count"] = len(unpaid_cheques["rows"])
    except Exception as cheque_error:
        print(f"Finance unpaid cheque fetch error: {cheque_error}")
    return render_template(
        "finance.html",
        finance=dashboard,
        finance_error=error,
        csrf_token=_finance_csrf_token(),
        today=datetime.now().date().isoformat(),
        period=(request.args.get("period") or datetime.now().strftime("%Y-%m")),
        unpaid_cheques=unpaid_cheques,
    )


@app.route("/finance/transactions", methods=["POST"])
def finance_create_transaction():
    if not admin_portal_is_authenticated():
        return jsonify({"success": False, "error": "Unauthorized"}), 401
    _require_finance_csrf()
    try:
        kind = (request.form.get("kind") or "").strip()
        cash_account = (request.form.get("cash_account") or "bank").strip()
        if kind == "supplier_bill":
            cash_account = "bank"
        submitted_amount = money(request.form.get("amount"))
        foreign_amount = 0
        if cash_account == "payoneer_usd" or (request.form.get("destination") or "").strip() == "payoneer_usd":
            foreign_amount = submitted_amount
            submitted_amount = money(submitted_amount * money(request.form.get("exchange_rate")))
        if kind in {"digidokaan_cheque", "call_courier_invoice"}:
            cash_account = "bank"
        lines = build_entry(
            kind,
            submitted_amount,
            cash_account=cash_account,
            category=(request.form.get("category") or "").strip() or None,
            destination=(request.form.get("destination") or "").strip() or None,
            deduction=request.form.get("deduction") or 0,
            foreign_amount=foreign_amount,
        )
        default_descriptions = {
            "income": "Income received",
            "expense": "Expense paid",
            "digidokaan_cheque": "DigiDokaan cheque",
            "call_courier_invoice": "Call Courier invoice",
            "owner_contribution": "Owner contribution",
            "owner_drawing": "Owner drawing",
            "transfer": "Account transfer",
            "supplier_bill": "Supplier bill",
            "supplier_payment": "Supplier payment",
        }
        public_id = post_journal(
            request.form.get("transaction_date") or datetime.now().date(),
            (request.form.get("description") or "").strip() or default_descriptions.get(kind, "Finance transaction"),
            request.form.get("reference"),
            lines,
        )
        flash(f"Transaction posted: {public_id[:8]}", "success")
    except Exception as error:
        flash(str(error), "error")
    return redirect(url_for("finance_page"))


@app.route("/finance/transactions/<public_id>/reverse", methods=["POST"])
def finance_reverse_transaction(public_id):
    if not admin_portal_is_authenticated():
        return jsonify({"success": False, "error": "Unauthorized"}), 401
    _require_finance_csrf()
    try:
        reverse_journal(public_id)
        flash("Transaction reversed. The original entry remains in the audit trail.", "success")
    except Exception as error:
        flash(str(error), "error")
    return redirect(url_for("finance_page"))


@app.route("/product-costs/update", methods=["POST"])
def update_product_costs():
    data = request.get_json() or {}
    product_id = data.get("product_id")
    variant_id = data.get("variant_id")
    title = (data.get("title") or "").strip()
    submitted_price = parse_money(data.get("price", 0))
    submitted_cost = parse_money(data.get("cost", 0))
    inventory_item_id = data.get("inventory_item_id")
    if not variant_id and not product_id and not title:
        return jsonify({"success": False, "error": "Product identity is required."}), 400
    try:
        if variant_id:
            variant = shopify.Variant.find(int(variant_id))
            variant.price = submitted_price
            if not variant.save():
                raise RuntimeError("Shopify price update failed.")
        if inventory_item_id:
            try:
                submitted_cost = update_shopify_inventory_item_cost(inventory_item_id, submitted_cost)
            except Exception as error:
                # Preserve the portal override when the installed Shopify token has not
                # yet been reauthorized with write_inventory.
                print(f"Shopify cost update unavailable; saving portal override: {error}")
        overrides = load_product_cost_overrides()
        set_cost_override(overrides, product_id=product_id, variant_id=variant_id, title=title, price=submitted_price, cost=submitted_cost)
        if not save_product_cost_overrides(overrides):
            raise RuntimeError("Could not save cost override.")
        return jsonify({"success": True, "price": submitted_price, "cost": submitted_cost})
    except Exception as error:
        return jsonify({"success": False, "error": str(error)}), 500


def safe_admin_destination(candidate):
    candidate = candidate or ""
    if candidate.startswith("/") and not candidate.startswith("//") and "\\" not in candidate and not any(ord(c) < 32 for c in candidate):
        return candidate
    return ""


@app.route("/admin_portal", methods=["GET", "POST"])
def admin_portal():
    selected = (request.values.get("section") or "dashboard").strip().lower()
    sections = build_admin_mobile_sections()
    if selected not in {section["id"] for section in sections}:
        selected = "dashboard"
    next_url = safe_admin_destination(request.values.get("next"))
    if request.method == "POST":
        submitted_password = (request.form.get("password") or "").strip()
        if ADMIN_PORTAL_PASSWORD and secrets.compare_digest(submitted_password.encode(), ADMIN_PORTAL_PASSWORD.encode()):
            session.clear()
            session[ADMIN_PORTAL_SESSION_KEY] = True
            session.permanent = True
            return redirect(next_url or url_for("admin_portal", section=selected))
        return render_template("admin_portal.html", view="login", next_url=next_url, login_error="Wrong password. Try again.", sections=sections, selected_section=selected, passkey_available=bool(load_admin_passkeys())), 401
    if not admin_portal_is_authenticated():
        return render_template("admin_portal.html", view="login", next_url=next_url, login_error="", sections=sections, selected_section=selected, passkey_available=bool(load_admin_passkeys()))
    return render_template("admin_portal.html", view="portal", sections=sections, selected_section=selected, passkey_available=bool(load_admin_passkeys()))


@app.route("/admin_portal/passkeys/register/options", methods=["POST"])
def admin_passkey_registration_options():
    if not admin_portal_is_authenticated():
        return jsonify({"success": False, "error": "Password login required."}), 401
    passkeys = load_admin_passkeys()
    options = generate_registration_options(
        rp_id=ADMIN_PORTAL_RP_ID,
        rp_name="Alkaramat Admin",
        user_id=b"alkaramat-admin",
        user_name="admin@alkaramat",
        user_display_name="Alkaramat Admin",
        exclude_credentials=_admin_passkey_descriptors(passkeys),
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.PREFERRED,
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
    )
    session[ADMIN_PASSKEY_CHALLENGE_KEY] = base64.urlsafe_b64encode(options.challenge).decode().rstrip("=")
    return app.response_class(options_to_json(options), mimetype="application/json")


@app.route("/admin_portal/passkeys/register/verify", methods=["POST"])
def admin_passkey_registration_verify():
    if not admin_portal_is_authenticated():
        return jsonify({"success": False, "error": "Password login required."}), 401
    data = request.get_json(silent=True) or {}
    challenge = session.pop(ADMIN_PASSKEY_CHALLENGE_KEY, "")
    if not challenge or not data.get("credential"):
        return jsonify({"success": False, "error": "Passkey setup expired. Please try again."}), 400
    try:
        verified = verify_registration_response(
            credential=data["credential"],
            expected_challenge=base64url_to_bytes(challenge),
            expected_rp_id=ADMIN_PORTAL_RP_ID,
            expected_origin=ADMIN_PORTAL_ORIGIN,
            require_user_verification=True,
        )
        device_name = str(data.get("device_name") or "Mobile device").strip()[:80]
        if not save_admin_passkey(
            verified.credential_id,
            verified.credential_public_key,
            verified.sign_count,
            device_name,
        ):
            raise RuntimeError("Could not save this passkey.")
        return jsonify({"success": True, "message": "Face ID / fingerprint login is ready."})
    except Exception as error:
        print(f"Admin passkey registration failed: {error}")
        return jsonify({"success": False, "error": "Passkey setup could not be verified."}), 400


@app.route("/admin_portal/passkeys/login/options", methods=["POST"])
def admin_passkey_login_options():
    passkeys = load_admin_passkeys()
    if not passkeys:
        return jsonify({"success": False, "error": "Log in with the password once to enable Face ID or fingerprint."}), 404
    options = generate_authentication_options(
        rp_id=ADMIN_PORTAL_RP_ID,
        allow_credentials=_admin_passkey_descriptors(passkeys),
        user_verification=UserVerificationRequirement.REQUIRED,
    )
    session[ADMIN_PASSKEY_CHALLENGE_KEY] = base64.urlsafe_b64encode(options.challenge).decode().rstrip("=")
    return app.response_class(options_to_json(options), mimetype="application/json")


@app.route("/admin_portal/passkeys/login/verify", methods=["POST"])
def admin_passkey_login_verify():
    data = request.get_json(silent=True) or {}
    credential = data.get("credential") or {}
    challenge = session.pop(ADMIN_PASSKEY_CHALLENGE_KEY, "")
    if not challenge or not credential.get("id"):
        return jsonify({"success": False, "error": "Login expired. Please try again."}), 400
    try:
        credential_id = base64url_to_bytes(credential["id"])
        passkey = next(
            (row for row in load_admin_passkeys() if bytes(row["credential_id"]) == credential_id),
            None,
        )
        if not passkey:
            raise ValueError("Unknown passkey")
        verified = verify_authentication_response(
            credential=credential,
            expected_challenge=base64url_to_bytes(challenge),
            expected_rp_id=ADMIN_PORTAL_RP_ID,
            expected_origin=ADMIN_PORTAL_ORIGIN,
            credential_public_key=bytes(passkey["public_key"]),
            credential_current_sign_count=int(passkey["sign_count"] or 0),
            require_user_verification=True,
        )
        update_admin_passkey_usage(credential_id, verified.new_sign_count)
        session.clear()
        session[ADMIN_PORTAL_SESSION_KEY] = True
        session.permanent = True
        return jsonify({"success": True, "redirect": safe_admin_destination(data.get("next")) or url_for("admin_portal")})
    except Exception as error:
        print(f"Admin passkey login failed: {error}")
        return jsonify({"success": False, "error": "Face ID / fingerprint login was not verified."}), 401


@app.route("/admin_portal/logout", methods=["POST"])
def admin_portal_logout():
    session.pop(ADMIN_PORTAL_SESSION_KEY, None)
    return redirect(url_for("admin_portal"))


@app.route("/employee_portal-manifest.webmanifest")
def employee_portal_manifest():
    return send_from_directory("static", "employee-portal.webmanifest", mimetype="application/manifest+json")


@app.route("/employee_portal-sw.js")
def employee_portal_service_worker():
    return send_from_directory("static", "employee-portal-sw.js", mimetype="application/javascript")


@app.route("/admin_portal-manifest.webmanifest")
def admin_portal_manifest():
    return send_from_directory("static", "admin-portal.webmanifest", mimetype="application/manifest+json")


@app.route("/admin_portal-sw.js")
def admin_portal_service_worker():
    return send_from_directory("static", "admin-portal-sw.js", mimetype="application/javascript")


@app.route('/scanner')
def scanner_page():
    return render_template('scanner.html')


@app.route('/api/scan/order', methods=['POST'])
def scan_single_order():
    scanned_value = (request.get_json(silent=True) or {}).get('scan_input')
    if not scanned_value: return jsonify({'error': 'No input'}), 400
    found_order = find_employee_portal_order(scanned_value)

    if found_order:
        items_list = [
            {
                'title': item.get('title', 'Unknown item'),
                'quantity': item.get('quantity', 0),
                'image_src': item.get('image', ''),
                'tracking_number': item.get('tracking_number', ''),
            }
            for item in found_order.get('items', [])
        ]
        scanned_normalized = normalize_scan_term(scanned_value)
        matched_tracking = [
            item["tracking_number"] for item in items_list
            if normalize_scan_term(item.get("tracking_number")) == scanned_normalized
        ]
        dispatch_tracking_numbers = matched_tracking or [
            item["tracking_number"] for item in items_list
            if is_digidokaan_tracking_number(item.get("tracking_number"))
        ]
        return jsonify({
            'success': True,
            'order': found_order,
            'order_num': found_order.get('order_id'),
            'source': found_order.get('source'),
            'shopify_id': found_order.get('shopify_id'),
            'items': items_list,
            'dispatch_tracking_numbers': list(dict.fromkeys(dispatch_tracking_numbers)),
        }), 200
    else:
        return jsonify({'success': False, 'error': 'Not found'}), 404


@app.route('/api/scan/load-sheet', methods=['POST'])
def create_scanned_load_sheet():
    tracking_numbers = (request.get_json(silent=True) or {}).get('tracking_numbers') or []
    if not isinstance(tracking_numbers, list) or not 1 <= len(tracking_numbers) <= 250:
        return jsonify({"success": False, "error": "Scan between 1 and 250 tracking numbers."}), 400
    tracking_numbers = list(dict.fromkeys(str(number).strip() for number in tracking_numbers))
    if not admin_portal_is_authenticated():
        known = {str(item.get("tracking_number") or "") for order in build_employee_portal_orders() for item in order["items"]}
        if any(number not in known or not is_digidokaan_tracking_number(number) for number in tracking_numbers):
            return jsonify({"success": False, "error": "A tracking number is not in the staff courier queue."}), 400
    try:
        result = generate_trax_load_sheet(tracking_numbers)
        link = str(result.get('link') or '')
        if link.startswith(('https://', 'http://')):
            host = (urlparse(link).hostname or '').casefold()
            if host != 'digidokaan.pk' and not host.endswith('.digidokaan.pk'):
                raise RuntimeError('DigiDokaan returned an unsafe load-sheet address')
        entry = {
            'id': secrets.token_urlsafe(10),
            'created_at': datetime.now().isoformat(timespec='seconds'),
            'shipment_count': int(result.get('shipment_count') or 0),
            'amount': round(parse_money(result.get('amount')), 2),
            'tracking_numbers': result.get('tracking_numbers') or [],
            'link': link,
        }
        save_trax_load_sheet_log(entry)
        return jsonify({'success': True, **result, 'load_sheet_id': entry['id']})
    except ValueError as error:
        return jsonify({'success': False, 'error': str(error)}), 400
    except Exception as error:
        print(f"DigiDokaan load-sheet generation failed: {error}")
        return jsonify({'success': False, 'error': str(error)}), 502


def _aabroo_money(value):
    return parse_money(value, 0)


def _aabroo_shop_domain():
    return (os.getenv("AABROO_SHOP_URL") or os.getenv("AABROO_SHOP_DOMAIN") or "").strip()


def _aabroo_api_base():
    domain = _aabroo_shop_domain()
    if not domain:
        raise RuntimeError("AABROO_SHOP_URL is not configured")
    parsed = urlparse(domain if "://" in domain else f"https://{domain}")
    host = parsed.netloc or parsed.path
    return f"https://{host}/admin/api/{os.getenv('AABROO_ADMIN_API_VERSION', '2026-04')}"


_aabroo_token_cache = {"token": "", "expires_at": 0.0}
_aabroo_product_images_cache = {"images": {}, "product_ids": set(), "expires_at": 0.0}
_aabroo_tracking_cache = {}


def _aabroo_access_token():
    static_token = (os.getenv("AABROO_PASSWORD") or os.getenv("AABROO_ACCESS_TOKEN") or "").strip()
    if static_token:
        return static_token
    now = time.time()
    if _aabroo_token_cache["token"] and now < float(_aabroo_token_cache["expires_at"] or 0):
        return _aabroo_token_cache["token"]
    client_id = (os.getenv("AABROO_CLIENT_ID") or "").strip()
    client_secret = (os.getenv("AABROO_CLIENT_SECRET") or "").strip()
    if not client_id or not client_secret:
        raise RuntimeError("AABROO_CLIENT_ID and AABROO_CLIENT_SECRET are not configured")
    domain = urlparse(_aabroo_api_base()).hostname
    response = requests.post(
        f"https://{domain}/admin/oauth/access_token",
        data={"grant_type": "client_credentials", "client_id": client_id, "client_secret": client_secret},
        headers={"Accept": "application/json"},
        timeout=25,
    )
    response.raise_for_status()
    payload = response.json()
    token = str(payload.get("access_token") or "").strip()
    if not token:
        raise RuntimeError("Shopify did not return an Aabroo access token")
    expires_in = float(payload.get("expires_in") or 86400)
    _aabroo_token_cache.update(token=token, expires_at=now + max(60, expires_in - 120))
    return token


def _aabroo_headers():
    return {"X-Shopify-Access-Token": _aabroo_access_token(), "Accept": "application/json", "Content-Type": "application/json"}


def _aabroo_next_link(value):
    for part in str(value or "").split(","):
        if 'rel="next"' in part:
            candidate = part.split(";", 1)[0].strip().strip("<>")
            if candidate:
                return candidate
    return None


def _aabroo_fetch_orders():
    url = f"{_aabroo_api_base()}/orders.json"
    params = {"status": os.getenv("AABROO_ORDER_FETCH_STATUS", "any"), "limit": 250,
              "created_at_min": os.getenv("AABROO_CREATED_AT_MIN", "2026-01-01T00:00:00+05:00")}
    rows = []
    while url:
        response = requests.get(url, headers=_aabroo_headers(), params=params, timeout=25)
        response.raise_for_status()
        rows.extend(response.json().get("orders") or [])
        url, params = _aabroo_next_link(response.headers.get("Link")), None
    return rows


def _aabroo_product_image_map(orders):
    """Load product and variant images missing from Shopify order line items."""
    product_ids = sorted({
        str(line.get("product_id"))
        for order in orders or []
        for line in order.get("line_items") or []
        if line.get("product_id")
    })
    requested_ids = set(product_ids)
    if time.time() < _aabroo_product_images_cache["expires_at"] and requested_ids.issubset(_aabroo_product_images_cache["product_ids"]):
        return dict(_aabroo_product_images_cache["images"])
    images = {}
    for start in range(0, len(product_ids), 100):
        response = requests.get(
            f"{_aabroo_api_base()}/products.json",
            headers=_aabroo_headers(),
            params={"ids": ",".join(product_ids[start:start + 100]), "limit": 100, "fields": "id,image,images,variants"},
            timeout=25,
        )
        response.raise_for_status()
        for product in response.json().get("products") or []:
            product_id = str(product.get("id") or "")
            product_images = product.get("images") or []
            image_by_id = {str(image.get("id")): image.get("src") or "" for image in product_images if image.get("id")}
            default_image = (product.get("image") or {}).get("src") or (product_images[0].get("src") if product_images else "")
            if product_id and default_image:
                images[(product_id, "")] = default_image
            for variant in product.get("variants") or []:
                variant_id = str(variant.get("id") or "")
                variant_image = image_by_id.get(str(variant.get("image_id") or "")) or default_image
                if product_id and variant_id and variant_image:
                    images[(product_id, variant_id)] = variant_image
    _aabroo_product_images_cache.update(images=images, product_ids=requested_ids, expires_at=time.time() + 10 * 60)
    return images


def _aabroo_line_image(line, product_images):
    direct = str(line.get("image") or line.get("image_src") or "").strip()
    if direct:
        return direct
    product_id = str(line.get("product_id") or "")
    variant_id = str(line.get("variant_id") or "")
    return product_images.get((product_id, variant_id)) or product_images.get((product_id, "")) or "/static/alkaramat-logo-v2.png"


def _aabroo_notes(order):
    return {str(x.get("name") or "").strip(): x.get("value") for x in order.get("note_attributes") or [] if x.get("name")}


def _aabroo_tracking_details(order, notes=None):
    notes = notes or _aabroo_notes(order)
    tracking_number = str(notes.get("hxs_courier_tracking") or "").strip()
    courier_name = str(notes.get("hxs_courier_name") or "").strip()
    fulfillments = list(order.get("fulfillments") or [])
    for fulfillment in reversed(fulfillments):
        if not tracking_number:
            tracking_number = str(fulfillment.get("tracking_number") or "").strip()
            if not tracking_number:
                tracking_numbers = fulfillment.get("tracking_numbers") or []
                tracking_number = str(tracking_numbers[0] if tracking_numbers else "").strip()
        if not courier_name:
            courier_name = str(fulfillment.get("tracking_company") or "").strip()
        if tracking_number and courier_name:
            break
    return tracking_number, courier_name


def _aabroo_tracking_is_terminal(status):
    upper = str(status or "").upper()
    if "UNDELIVERED" in upper:
        return False
    return (
        upper == "DELIVERED"
        or upper.startswith("DELIVERED ")
        or "RETURNED TO SHIPPER" in upper
        or "DELIVERED TO SHIPPER" in upper
        or "CANCELLED" in upper
    )


async def _aabroo_fetch_live_tracking_statuses_async(lookups):
    statuses = {}
    semaphore = asyncio.Semaphore(8)
    async with aiohttp.ClientSession(timeout=ClientTimeout(total=12)) as client:
        async def lookup(tracking_number, courier_name):
            async with semaphore:
                courier = str(courier_name or "").lower()
                if is_digidokaan_tracking_number(tracking_number) or "trax" in courier:
                    snapshot = await fetch_resolved_tracking_snapshot(client, tracking_number)
                    return str((snapshot or {}).get("status") or "").strip()
                # DigiDokaan can book an underlying Call Courier shipment while
                # Shopify still labels the fulfillment company as DigiDokaan.
                # Those CNs do not use DigiDokaan/Trax's 223... number format;
                # resolve them through the same direct courier path used by the
                # main dashboard instead of masking their live state as Booked.
                if "digidokaan" in courier:
                    if is_tcs_tracking_number(tracking_number):
                        status = await fetch_tcs_tracking_status(client, tracking_number)
                        if status:
                            return str(status).strip()
                    snapshot = await fetch_resolved_tracking_snapshot(client, tracking_number)
                    status = str((snapshot or {}).get("status") or "").strip()
                    if status:
                        return status
                    # Retain the legacy partner lookup as a safe fallback for
                    # older DigiDokaan CNs that the aggregator cannot resolve.
                    fallback = await fetch_tracking_status(client, tracking_number)
                    return "" if str(fallback).strip().lower() == "tracking unavailable" else str(fallback or "").strip()
                if "call" in courier and "courier" in courier:
                    status = await fetch_tracking_status(client, tracking_number)
                    return "" if str(status).strip().lower() == "tracking unavailable" else str(status or "").strip()
                return ""

        results = await asyncio.gather(*(
            lookup(tracking_number, courier_name)
            for tracking_number, courier_name in lookups
        ), return_exceptions=True)
    for (tracking_number, _courier_name), result in zip(lookups, results):
        if isinstance(result, str) and result:
            statuses[tracking_number] = clean_tracking_status_label(result)
    return statuses


def _aabroo_resolve_tracking_statuses(raw_orders, force=False):
    """Return live courier states without replacing the last valid status on failure."""
    now = time.time()
    order_lookups = []
    for order in raw_orders or []:
        notes = _aabroo_notes(order)
        tracking_number, courier_name = _aabroo_tracking_details(order, notes)
        if tracking_number and (
            is_digidokaan_tracking_number(tracking_number)
            or "digidokaan" in courier_name.lower()
            or "trax" in courier_name.lower()
            or ("call" in courier_name.lower() and "courier" in courier_name.lower())
        ):
            order_lookups.append((tracking_number, courier_name))
    unique_lookups = list(dict.fromkeys(order_lookups))
    stale = []
    resolved = {}
    for tracking_number, courier_name in unique_lookups:
        cached = _aabroo_tracking_cache.get(tracking_number) or {}
        if not force and cached.get("status") and now < float(cached.get("expires_at") or 0):
            resolved[tracking_number] = cached["status"]
        else:
            stale.append((tracking_number, courier_name))
    if stale:
        try:
            fresh = asyncio.run(_aabroo_fetch_live_tracking_statuses_async(stale))
        except Exception as error:
            print(f"Could not refresh Aabroo courier statuses: {error}")
            fresh = {}
        for tracking_number, _courier_name in stale:
            status = fresh.get(tracking_number)
            if status:
                ttl = 24 * 60 * 60 if _aabroo_tracking_is_terminal(status) else 5 * 60
                _aabroo_tracking_cache[tracking_number] = {"status": status, "expires_at": now + ttl}
                resolved[tracking_number] = status
            else:
                cached = _aabroo_tracking_cache.get(tracking_number) or {}
                if cached.get("status"):
                    resolved[tracking_number] = cached["status"]
    return resolved


def _aabroo_delivery(order, notes, live_status="", tracking_number=""):
    raw = str(live_status or notes.get("hxs_courier_status") or "").strip(); upper = clean_tracking_status_label(raw).upper()
    if order.get("cancelled_at"):
        return (("Returned", raw or "Cancelled after dispatch") if tracking_number or notes.get("hxs_courier_tracking") else ("Cancelled", "Cancelled"))
    if any(x in upper for x in ("RETURN", "UNDELIVER", "REFUS")): return "Returned", raw
    if upper == "DELIVERED" or upper.startswith("DELIVERED "): return "Delivered", raw
    if raw: return "Inprocess", raw
    if tracking_number: return "Inprocess", "Booked"
    return "Inprocess", "Not booked with courier yet"


def _aabroo_item_cost_key(product_id=None, variant_id=None, title=""):
    if variant_id: return f"variant:{variant_id}"
    if product_id: return f"product:{product_id}"
    return f"title:{' '.join(str(title or '').strip().lower().split())}"


def _aabroo_settlements():
    try:
        value = json.loads(get_app_setting(AABROO_SETTLEMENTS_KEY, "[]") or "[]")
        return value if isinstance(value, list) else []
    except (TypeError, ValueError):
        return []


def _add_aabroo_settlement(value):
    amount = _aabroo_money(value)
    if amount == 0:
        raise ValueError("Amount received must not be zero.")
    entries = _aabroo_settlements()
    entries.append({"amount": amount, "created_at": datetime.now().isoformat(timespec="seconds")})
    if not set_app_setting(AABROO_SETTLEMENTS_KEY, json.dumps(entries)):
        raise RuntimeError("Could not save Aabroo received amount.")
    return entries


def _aabroo_day(value):
    parsed = parse_date_for_sort(value)
    return "Undated" if parsed == datetime.min else parsed.date().isoformat()


def _build_aabroo_daily_ledger(orders, settlements):
    daily = {}

    def row(day):
        return daily.setdefault(day, {"date": day, "order_count": 0, "cod_order_count": 0, "cash_entry_count": 0, "cod": 0.0, "cost": 0.0, "cash_paid": 0.0, "change": 0.0, "running_balance": 0.0, "details": []})

    for order in orders:
        if order.get("delivery_status") == "Cancelled":
            continue
        if order.get("fulfilled"):
            cost = _aabroo_money(order.get("item_cost")) + _aabroo_money(order.get("packaging_cost")) + _aabroo_money(order.get("delivery_cost"))
            if cost:
                day = row(_aabroo_day(order.get("created_at")))
                day["order_count"] += 1; day["cost"] += cost
                day["details"].append({"type": "cost", "label": order.get("order_id"), "status": order.get("delivery_status"), "cod": 0.0, "cost": round(cost, 2), "cash_paid": 0.0, "note": "Product, packaging, and delivery cost applied from Shopify order date."})
        received = _aabroo_money(order.get("amount_received"))
        if received:
            day = row(_aabroo_day(order.get("amount_received_updated_at") or order.get("created_at")))
            day["cod_order_count"] += 1; day["cod"] += received
            day["details"].append({"type": "cod", "label": order.get("order_id"), "status": order.get("delivery_status"), "cod": received, "cost": 0.0, "cash_paid": 0.0, "note": "Amount received saved on this date."})
    for entry in settlements:
        amount = _aabroo_money(entry.get("amount"))
        if amount:
            day = row(_aabroo_day(entry.get("created_at")))
            day["cash_entry_count"] += 1; day["cash_paid"] += amount
            day["details"].append({"type": "cash", "label": "Cash paid entry", "status": entry.get("created_at"), "cod": 0.0, "cost": 0.0, "cash_paid": amount, "note": "Manual cash payment entry."})
    running = 0.0
    rows = []
    for key in sorted(daily):
        day = daily[key]
        for field in ("cod", "cost", "cash_paid"): day[field] = round(day[field], 2)
        day["change"] = round(day["cod"] + day["cash_paid"] - day["cost"], 2)
        running = round(running + day["change"], 2); day["running_balance"] = running; rows.append(day)
    return list(reversed(rows))


def _aabroo_fulfilled_filter(order):
    detail = str(order.get("delivery_status_detail") or "").upper()
    if order.get("delivery_status") == "Delivered": return "delivered"
    if "OUT FOR DELIVERY" in detail: return "out-for-delivery"
    if order.get("delivery_status") == "Returned" or any(word in detail for word in ("UNDELIVERED", "RETURN", "REFUS")): return "undelivered"
    return "other"


def build_aabroo_portal_data():
    try:
        raw_orders, error = _aabroo_fetch_orders(), ""
    except Exception as exc:
        raw_orders, error = [], str(exc)
    try:
        product_images = _aabroo_product_image_map(raw_orders)
    except Exception as exc:
        print(f"Could not load Aabroo product images: {exc}")
        product_images = {}
    live_tracking_statuses = _aabroo_resolve_tracking_statuses(raw_orders)
    overrides = load_aghaje_order_overrides() or {}; item_defaults = load_aghaje_item_cost_overrides() or {}; order_items = load_aghaje_order_item_cost_overrides() or {}
    domain = _aabroo_shop_domain(); host = (urlparse(domain if "://" in domain else f"https://{domain}").hostname or "") if domain else ""; shop_name = host.split(".")[0]
    orders = []
    for source in raw_orders:
        order_id = str(source.get("name") or f"#{source.get('order_number', '')}"); notes = _aabroo_notes(source); tracking_number, courier_name = _aabroo_tracking_details(source, notes); delivery, detail = _aabroo_delivery(source, notes, live_tracking_statuses.get(tracking_number, ""), tracking_number)
        items, item_cost, qty = [], 0.0, 0
        for line in source.get("line_items") or []:
            count = int(line.get("current_quantity", line.get("quantity", 0)) or 0)
            if count <= 0: continue
            product_id, variant_id = line.get("product_id"), line.get("variant_id"); title = str(line.get("title") or line.get("name") or "Product"); key = _aabroo_item_cost_key(product_id, variant_id, title)
            default_saved = item_defaults.get(key) or {}; order_saved = (order_items.get(order_id) or {}).get(key) or {}; saved = order_saved or default_saved
            unit_cost = _aabroo_money(saved.get("cost")); unit_price = _aabroo_money(line.get("price")); item_cost += unit_cost * count; qty += count
            items.append({"title": title, "image": _aabroo_line_image(line, product_images), "qty": count, "unit_price": unit_price, "line_price": round(unit_price * count, 2), "unit_cost": unit_cost, "default_unit_cost": _aabroo_money(default_saved.get("cost")), "has_order_cost_override": bool(order_saved), "line_cost": round(unit_cost * count, 2), "cost": unit_cost, "cost_key": key, "product_id": product_id, "variant_id": variant_id})
        saved = overrides.get(order_id) or {}; fulfillment_raw = str(source.get("fulfillment_status") or "unfulfilled").lower(); fulfilled = fulfillment_raw in {"fulfilled", "partial"}
        payment_status = str(saved.get("payment_status") or ("Not Payable" if delivery == "Cancelled" else "Pending")); packaging = _aabroo_money(saved.get("packaging_cost")); courier_cost = _aabroo_money(saved.get("delivery_cost")); received = _aabroo_money(saved.get("amount_received"))
        if delivery == "Cancelled": item_cost = packaging = courier_cost = received = 0.0
        payable = 0.0 if payment_status == "Not Payable" else received - item_cost - packaging - courier_cost
        customer = source.get("customer") or {}; address = source.get("shipping_address") or source.get("billing_address") or {}
        orders.append({"order_id": order_id, "shopify_order_id": source.get("id"), "shopify_link": f"https://admin.shopify.com/store/{shop_name}/orders/{source.get('id')}" if shop_name else "#", "created_at": source.get("created_at", ""),
          "customer_name": address.get("name") or f"{customer.get('first_name','')} {customer.get('last_name','')}".strip(), "customer_phone": address.get("phone") or customer.get("phone") or "", "customer_city": address.get("city") or "", "is_lahore": "lahore" in str(address.get("city") or "").lower(),
          "fulfillment_status": "Partially fulfilled" if fulfillment_raw == "partial" else ("Fulfilled" if fulfilled else "Unfulfilled"), "fulfillment_status_raw": fulfillment_raw, "fulfilled": fulfilled, "delivery_status": delivery, "delivery_status_detail": detail, "payment_status": payment_status, "financial_status": source.get("financial_status") or "",
          "courier_name": courier_name, "tracking_number": tracking_number, "is_postex": "postex" in courier_name.lower().replace(" ", ""), "items": items, "item_qty": qty, "item_cost": round(item_cost,2), "packaging_cost": packaging, "delivery_cost": courier_cost,
          "price": _aabroo_money(source.get("current_subtotal_price", source.get("subtotal_price"))), "order_total": _aabroo_money(source.get("current_total_price", source.get("total_price"))), "amount_received": received, "amount_received_updated_at": saved.get("updated_at") or "", "payable": round(payable,2)})
    orders.sort(key=lambda x: parse_date_for_sort(x.get("created_at")), reverse=True); visible = [x for x in orders if x["delivery_status"] != "Cancelled"]
    closed = [x for x in visible if x["payment_status"] == "Paid"]; fulfilled = [x for x in visible if x["fulfilled"] and x["payment_status"] != "Paid"]; unfulfilled = [x for x in visible if not x["fulfilled"] and x["payment_status"] != "Paid"]
    for order in fulfilled: order["fulfilled_filter_status"] = _aabroo_fulfilled_filter(order)
    settlements = _aabroo_settlements(); cash = sum(_aabroo_money(x.get("amount")) for x in settlements); cost = sum(x["item_cost"] + x["packaging_cost"] + x["delivery_cost"] for x in visible if x["fulfilled"]); cod = sum(x["amount_received"] for x in visible)
    unpaid = lambda rows: round(sum(_aabroo_money(x.get("order_total")) for x in rows if str(x.get("financial_status") or "").lower() not in PAID_FINANCIAL_STATUSES), 2)
    summary = {"total_orders": len(visible), "fulfilled_orders": len(fulfilled), "unfulfilled_orders": len(unfulfilled), "closed_orders": len(closed), "total_items_qty": sum(x["item_qty"] for x in visible), "delivered_orders": sum(x["delivery_status"] == "Delivered" for x in visible), "returned_orders": sum(x["delivery_status"] == "Returned" for x in visible), "other_status_orders": sum(x["delivery_status"] == "Other status" for x in visible), "pending_orders": sum(x["payment_status"] == "Pending" for x in visible), "paid_orders": len(closed), "total_cost": round(cost,2), "total_cod": round(cod,2), "total_cash_paid": round(cash,2), "net_payment_received": round(cash,2), "balance": round(cod + cash - cost,2), "net_payment_received_entries": settlements, "fulfilled_unpaid_value": unpaid(fulfilled), "unfulfilled_unpaid_value": unpaid(unfulfilled), "closed_received_value": round(sum(x["amount_received"] for x in closed),2), "fulfilled_filter_values": {"delivered": round(sum(x["order_total"] for x in fulfilled if x["fulfilled_filter_status"] == "delivered"),2), "out_for_delivery": unpaid([x for x in fulfilled if x["fulfilled_filter_status"] == "out-for-delivery"]), "in_transit": unpaid([x for x in fulfilled if x["fulfilled_filter_status"] != "delivered"])}}
    summary["daily_ledger"] = _build_aabroo_daily_ledger(visible, settlements)
    return {"orders": visible, "all_orders": orders, "fulfilled_orders": fulfilled, "closed_orders": closed, "unfulfilled_orders": unfulfilled, "summary": summary, "error_message": error}


def _aabroo_order_totals(orders):
    totals = {"count": len(orders), "item_qty": 0, "item_cost": 0.0, "packaging_cost": 0.0, "delivery_cost": 0.0, "price": 0.0, "order_total": 0.0, "amount_received": 0.0, "payable": 0.0}
    for order in orders:
        totals["item_qty"] += sum(int(item.get("qty") or 0) for item in order.get("items") or [])
        for field in ("item_cost", "packaging_cost", "delivery_cost", "price", "order_total", "amount_received", "payable"):
            totals[field] += _aabroo_money(order.get(field))
    return {key: round(value, 2) if isinstance(value, float) else value for key, value in totals.items()}


@app.get("/aabroo-orders/paid-order-ids")
def aabroo_paid_order_ids():
    data = build_aabroo_portal_data()
    error_message = str(data.get("error_message") or "").strip()
    if error_message:
        return jsonify({"success": False, "error": error_message, "paid_order_ids": []}), 502
    paid_order_ids = [
        str(order.get("order_id") or "").strip()
        for order in data.get("orders", [])
        if str(order.get("payment_status") or "").strip().lower() == "paid"
    ]
    return jsonify({"success": True, "paid_order_ids": paid_order_ids})


@app.post("/aabroo-orders/update")
def update_aabroo_order():
    data = request.get_json(silent=True) or {}
    order_id = str(data.get("order_id") or "").strip()
    if not order_id:
        return jsonify({"success": False, "error": "Order id is required."}), 400
    payment_status = str(data.get("payment_status") or "Pending").strip() or "Pending"
    delivery_status = str(data.get("delivery_status") or "Inprocess").strip() or "Inprocess"
    amount_received = _aabroo_money(data.get("amount_received"))
    packaging_cost = _aabroo_money(data.get("packaging_cost"))
    delivery_cost = _aabroo_money(data.get("delivery_cost"))
    is_postex = bool(data.get("is_postex")) or "postex" in str(data.get("courier_name") or "").lower().replace(" ", "")
    if is_postex:
        amount_received = delivery_cost = 0.0
    if delivery_status == "Cancelled":
        payment_status, amount_received, packaging_cost, delivery_cost = "Not Payable", 0.0, 0.0, 0.0
    try:
        defaults = load_aghaje_item_cost_overrides()
        for item in data.get("item_costs") or []:
            key, title = str(item.get("cost_key") or "").strip(), str(item.get("title") or "").strip()
            if not key or not title: continue
            cost = _aabroo_money(item.get("cost"))
            if not upsert_aghaje_order_item_cost_override(order_id, key, title, cost, item.get("product_id"), item.get("variant_id")):
                raise RuntimeError(f"Could not save item cost for {title}.")
            if cost and _aabroo_money((defaults.get(key) or {}).get("cost")) == 0:
                if not upsert_aghaje_item_cost_override(key, title, cost, item.get("product_id"), item.get("variant_id")):
                    raise RuntimeError(f"Could not save default item cost for {title}.")
        if not upsert_aghaje_order_override(order_id, amount_received, packaging_cost, delivery_cost, payment_status, delivery_status):
            raise RuntimeError("Could not save Aabroo order override.")
        return jsonify({"success": True, "order_id": order_id, "amount_received": amount_received, "packaging_cost": packaging_cost, "delivery_cost": delivery_cost, "payment_status": payment_status, "delivery_status": delivery_status})
    except Exception as error:
        return jsonify({"success": False, "error": str(error)}), 500


@app.post("/aabroo-orders/update-summary")
def update_aabroo_summary():
    try:
        entries = _add_aabroo_settlement((request.get_json(silent=True) or {}).get("amount_received"))
        return jsonify({"success": True, "total_received": round(sum(_aabroo_money(x.get("amount")) for x in entries), 2), "entries": entries})
    except Exception as error:
        return jsonify({"success": False, "error": str(error)}), 500


@app.post("/aabroo-orders/refresh")
@app.post("/aabroo_portal/refresh")
@app.post("/aabroo-portal/refresh")
def refresh_aabroo_portal():
    if request.path != "/aabroo-orders/refresh" and not session.get(AABROO_PORTAL_SESSION_KEY):
        return jsonify({"success": False, "error": "Not authenticated."}), 401
    try:
        orders = _aabroo_fetch_orders()
        statuses = _aabroo_resolve_tracking_statuses(orders, force=True)
        return jsonify({"success": True, "message": f"Refreshed {len(statuses)} courier statuses across {len(orders)} Aabroo orders.", "refreshed_count": len(orders), "tracking_status_count": len(statuses)})
    except Exception as error:
        return jsonify({"success": False, "error": str(error)}), 500


@app.get("/aabroo-orders")
def aabroo_orders():
    data = build_aabroo_portal_data()
    orders = data.get("all_orders") or []
    fulfilled, closed, unfulfilled, returned, cancelled = [], [], [], [], []
    for order in orders:
        if order.get("delivery_status") == "Cancelled": cancelled.append(order)
        elif order.get("delivery_status") == "Returned": returned.append(order)
        else:
            if order.get("fulfilled"): fulfilled.append(order)
            if order.get("payment_status") == "Paid": closed.append(order)
            elif not order.get("fulfilled"): unfulfilled.append(order)
    unpaid = lambda rows: round(sum(_aabroo_money(x.get("order_total")) for x in rows if str(x.get("financial_status") or "").lower() not in PAID_FINANCIAL_STATUSES), 2)
    return render_template(
        "aabroo_orders.html", orders=orders, fulfilled_orders=fulfilled, closed_orders=closed,
        unfulfilled_orders=unfulfilled, returned_orders=returned, cancelled_orders=cancelled,
        tab_unpaid_values={"fulfilled": unpaid(fulfilled), "unfulfilled": unpaid(unfulfilled)},
        all_order_totals=_aabroo_order_totals(orders),
        all_order_fulfilled_totals=_aabroo_order_totals([x for x in orders if x.get("fulfilled")]),
        summary=data["summary"], error_message=data["error_message"],
    )


@app.route("/aabroo_portal", methods=["GET", "POST"])
@app.route("/aabroo-portal", methods=["GET", "POST"])
def aabroo_portal():
    if request.method == "POST":
        if AABROO_PORTAL_PASSWORD and secrets.compare_digest((request.form.get("password") or "").strip().encode(), AABROO_PORTAL_PASSWORD.encode()):
            session.clear()
            session[AABROO_PORTAL_SESSION_KEY] = True
            session.permanent = True
            return redirect(url_for("aabroo_portal"))
        return render_template("aabroo_portal.html", view="login", login_error="Wrong password. Try again."), 401
    if not session.get(AABROO_PORTAL_SESSION_KEY): return render_template("aabroo_portal.html", view="login", login_error="")
    return render_template("aabroo_portal.html", view="portal", **build_aabroo_portal_data())


@app.post("/aabroo_portal/logout")
@app.post("/aabroo-portal/logout")
def aabroo_portal_logout():
    session.pop(AABROO_PORTAL_SESSION_KEY, None); return redirect(url_for("aabroo_portal"))


@app.route("/aabroo-portal-manifest.webmanifest")
def aabroo_portal_manifest(): return send_from_directory("static", "aabroo-portal.webmanifest", mimetype="application/manifest+json")


@app.route("/aabroo-portal-sw.js")
def aabroo_portal_service_worker(): return send_from_directory("static", "aabroo-portal-sw.js", mimetype="application/javascript")


shop_url = os.getenv('SHOP_URL')
api_key = os.getenv('API_KEY')
password = os.getenv('PASSWORD')
shopify.ShopifyResource.set_site(shop_url)
shopify.ShopifyResource.set_user(api_key)
shopify.ShopifyResource.set_password(password)
init_db()
restore_pending_dashboard()

order_details = []
print("Starting initial order fetch in background...")
with tracking_refresh_lock:
    tracking_refresh_state.update(running=True, error="")
initial_refresh_worker = threading.Thread(target=refresh_tracking_in_background, daemon=True)
initial_refresh_worker.start()
automatic_refresh_worker = threading.Thread(target=automatic_tracking_refresh_loop, daemon=True)
automatic_refresh_worker.start()

if __name__ == "__main__":
    app.run(port=5001)


