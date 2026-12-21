"""Server-side access policy for the owner, employee and Aabroo portals."""

import hashlib
import json
import os
import secrets
from urllib.parse import urlsplit

from flask import jsonify, redirect, request, session, url_for
from werkzeug.security import check_password_hash

PUBLIC_ENDPOINTS = {
    "static", "admin_portal", "admin_passkey_login_options", "admin_passkey_login_verify",
    "admin_portal_manifest", "admin_portal_service_worker", "employee_portal",
    "employee_passkey_login_options", "employee_passkey_login_verify",
    "employee_portal_manifest", "employee_portal_service_worker", "aabroo_portal",
    "aabroo_portal_manifest", "aabroo_portal_service_worker", "shopify_order_updated",
    "shopify_callback", "daraz_callback", "displayTracking",
}
EMPLOYEE_ENDPOINTS = {
    "employee_portal_orders", "employee_portal_order_editor", "employee_portal_load_sheets", "employee_portal_products",
    "employee_portal_create_order", "employee_replacement_original", "employee_portal_logout", "employee_portal_updates",
    "employee_portal_report", "employee_passkey_registration_options",
    "employee_passkey_registration_verify", "employee_portal_work", "employee_book_order",
    "employee_delivery_contact", "employee_shipper_advice", "scan_single_order",
    "create_scanned_load_sheet", "update_status", "trax_booking_label", "tracking_summary",
    "employee_portal_scanner", "tracking_home", "shopify_order_lookup", "pending_orders", "abandoned_orders",
    "mark_abandoned_viewed", "admin_notifications", "undelivered", "save_undelivered_contact",
    "apply_tag", "apply_bulk_tag", "post_shipper_advice", "book_orders", "bookings_page",
    "create_trax_bookings_api", "retry_trax_fulfillment", "mobile_orders", "employee_scan_lookup",
    "scanner_page", "refresh_data", "refresh_data_status", "refresh_daraz_orders_page",
}
AABROO_ENDPOINTS = {"aabroo_portal_logout", "tracking_summary"}


def employee_accounts():
    value = os.getenv("EMPLOYEE_PORTAL_ACCOUNTS", "").strip()
    if not value:
        return None
    try:
        accounts = json.loads(value)
    except ValueError:
        return {}
    if not isinstance(accounts, dict):
        return {}
    return {str(name).strip().casefold(): password for name, password in accounts.items()
            if isinstance(password, str) and password.startswith(("scrypt:", "pbkdf2:"))}


def credential_version(password_hash):
    return hashlib.sha256(password_hash.encode()).hexdigest()


def verify_employee_password(username, password, shared_password):
    accounts = employee_accounts()
    if accounts is None:
        return True if shared_password and secrets.compare_digest(password.encode(), shared_password.encode()) else None
    name = username.strip().casefold()
    password_hash = accounts.get(name)
    if password_hash and check_password_hash(password_hash, password):
        return {"name": name, "version": credential_version(password_hash)}
    return None


def valid_employee_session(identity):
    accounts = employee_accounts()
    if accounts is None:
        return identity is True
    if not isinstance(identity, dict):
        return False
    password_hash = accounts.get(identity.get("name"))
    return bool(password_hash and credential_version(password_hash) == identity.get("version"))


def cross_origin_write():
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return False
    origin = request.headers.get("Origin")
    return request.headers.get("Sec-Fetch-Site") == "cross-site" or bool(
        origin and urlsplit(origin).netloc.casefold() != request.host.casefold()
    )


def enforce_portal_access(is_admin, is_employee, aabroo_session_key):
    endpoint = request.endpoint
    if not endpoint:
        return None
    if endpoint != "shopify_order_updated" and cross_origin_write():
        return jsonify({"success": False, "error": "Cross-origin request denied."}), 403
    if endpoint in PUBLIC_ENDPOINTS or is_admin():
        return None
    if session.get(aabroo_session_key):
        if endpoint in AABROO_ENDPOINTS or (endpoint == "refresh_aabroo_portal" and request.path != "/aabroo-orders/refresh"):
            return None
    if endpoint in EMPLOYEE_ENDPOINTS and is_employee():
        return None

    api = request.method not in {"GET", "HEAD"} or request.path.startswith("/api/") or request.path.endswith(".csv") or endpoint in {"employee_portal_products", "employee_portal_updates", "tracking_summary"}
    signed_in = is_employee() or session.get(aabroo_session_key)
    if api or signed_in:
        return jsonify({"success": False, "error": "Access denied."}), 403 if signed_in else 401
    if endpoint.startswith("employee_") and endpoint in EMPLOYEE_ENDPOINTS:
        return redirect(url_for("employee_portal", next=request.full_path.rstrip("?")))
    return redirect(url_for("admin_portal", next=request.full_path.rstrip("?")))
