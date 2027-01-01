"""Shipment and cheque views for the DigiDokaan payments dashboard."""

from datetime import datetime

from settlement_allocation import KARACHI, PAID_STATUSES, cents, identifier, CHEQUE_KEYS


SHIPMENT_STATUSES = ("Delivered", "Returning", "Returned", "In transit", "Problem")


def shipment_day(value):
    raw = " ".join(str(value or "").strip().split())
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return parsed.astimezone(KARACHI).date() if parsed.tzinfo else parsed.date()
    except ValueError:
        pass
    for fmt in (
        "%d-%m-%Y %I:%M %p", "%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M", "%d-%m-%Y",
        "%d/%m/%Y %I:%M %p", "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y",
        "%A %b %d, %Y %H:%M", "%d %b %Y", "%b %d, %Y",
    ):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


def shipment_status(row):
    labels = (str(row.get("live_courier_status") or ""), str(row.get("reconciled_status") or row.get("order_status") or ""))
    courier, recorded = (label.casefold().replace("–", "-").replace("—", "-") for label in labels)
    combined = f"{courier} | {recorded}"
    if any(s == "returned" for s in (courier, recorded)) or any(
        marker in combined for marker in ("returned to", "delivered to shipper", "return delivered", "return completed", "rto delivered")
    ):
        return "Returned"
    status = courier or recorded
    if any(marker in status for marker in ("return", "rto")):
        return "Returning"
    if any(s == "delivered" or s.startswith(("delivered ", "shipment delivered", "shipment - delivered"))
           for s in (courier, recorded)):
        return "Delivered"
    if any(marker in status for marker in ("failed", "undelivered", "advice", "advise", "refused", "lost", "cancel", "unsuccessful", "validation", "attempt", "pending at destination")):
        return "Problem"
    if any(marker in status for marker in ("transit", "dispatch", "picked", "arrived", "out for delivery", "forwarded", "facility")):
        return "In transit"
    return "Problem"


def reporting_metrics(shipments, cheques, estimated_received, today=None):
    today = today or datetime.now(KARACHI).date()
    groups = {status: [] for status in SHIPMENT_STATUSES}
    ages = {label: {"count": 0, "net": 0} for label in ("0–7 days", "8–15 days", "16–29 days", "30+ days", "Date unknown")}
    owed = []
    for row in shipments:
        row["display_status"] = status = shipment_status(row)
        gross = max(0, cents(row.get("price") or row.get("cod")))
        collectible = max(0, cents(row.get("cod"))) if status != "Returned" else 0
        row["report_gross_cents"] = gross
        row["collectible_cod_cents"] = collectible
        row["display_net_cents"] = collectible - cents(row.get("deductions"))
        groups[status].append(row)
        if status != "Delivered" or row.get("payment_status") == "Paid" or not collectible:
            continue
        owed.append(row)
        delivery_date = shipment_day(row.get("delivery_date"))
        age = (today - delivery_date).days if delivery_date else -1
        label = ("Date unknown" if age < 0 else "0–7 days" if age <= 7 else
                 "8–15 days" if age <= 15 else "16–29 days" if age < 30 else "30+ days")
        ages[label]["count"] += 1
        ages[label]["net"] += max(0, row["display_net_cents"])

    paid_cheques = {}
    for cheque in cheques:
        status = identifier(cheque, ("status", "settlement_status")).casefold()
        cheque_id = identifier(cheque, CHEQUE_KEYS).casefold()
        if cheque_id and status in PAID_STATUSES and cheque.get("reported_amount") is not None and not cheque.get("loan_advance"):
            paid_cheques[cheque_id] = cents(cheque["reported_amount"])
    received = sum(paid_cheques.values()) if paid_cheques else None
    delivered = [row for row in groups["Delivered"] if row["report_gross_cents"]]
    returned = [row for row in groups["Returned"] if row["report_gross_cents"]]
    transit = [row for row in groups["In transit"] if row["report_gross_cents"]]
    delivered_gross = sum(row["report_gross_cents"] for row in delivered)
    deductions = sum(cents(row.get("deductions")) for row in shipments)
    completed = len(returned) + len(delivered)
    return {
        "received": received, "paid_cheques": len(paid_cheques),
        "receipt_gap": cents(estimated_received) - received if received is not None else None,
        "estimated_received": cents(estimated_received),
        "owed_count": len(owed), "owed_gross": sum(row["collectible_cod_cents"] for row in owed),
        "owed_net": sum(max(0, row["display_net_cents"]) for row in owed), "ages": ages,
        "transit_count": len(transit), "transit_gross": sum(row["report_gross_cents"] for row in transit),
        "return_count": len(returned), "completed": completed,
        "return_rate": len(returned) / completed * 100 if completed else None,
        "gross_cod": sum(row["report_gross_cents"] for row in shipments),
        "returned_cod": sum(row["report_gross_cents"] for row in returned),
        "return_charges": sum(cents(row.get("deductions")) for row in groups["Returned"]),
        "delivered_cod": delivered_gross,
        "other_cod": sum(row["report_gross_cents"] for status in ("Returning", "In transit", "Problem") for row in groups[status]),
        "deductions": deductions, "deduction_rate": deductions / delivered_gross * 100 if delivered_gross else None,
    }


CHARGE_LABELS = {
    "DC": "Delivery charges",
    "OC": "Other charges",
    "SALES TAX": "Sales tax withheld",
    "INCOME TAX": "Income tax withheld",
    "UNSPECIFIED": "Unspecified charge",
}


def charge_label(code):
    return CHARGE_LABELS.get(code, code)


def cost_breakdown(shipments, delivered_cod, status_filter=""):
    status_filter = status_filter if status_filter in SHIPMENT_STATUSES else ""
    statuses = {status: {"courier": 0, "tax": 0, "total": 0} for status in SHIPMENT_STATUSES}
    codes = {}
    unclassified = 0
    for row in shipments:
        status = row["display_status"]
        total = cents(row.get("deductions"))
        amounts = statuses[status]
        amounts["courier"] += cents(row.get("courier_deductions"))
        amounts["tax"] += cents(row.get("withholding_tax"))
        amounts["total"] += total
        if status_filter and status != status_filter:
            continue
        charges = row.get("charge_amounts") or {}
        unclassified += total - sum(charges.values())
        for code, value in charges.items():
            entry = codes.setdefault(code, {"code": code, "label": charge_label(code), "amount": 0, "shipments": 0})
            entry["amount"] += value
            entry["shipments"] += 1

    total = sum(amounts["total"] for amounts in statuses.values())
    return {
        "statuses": statuses, "status_filter": status_filter,
        "codes": sorted(codes.values(), key=lambda item: (-item["amount"], item["code"])),
        "unclassified": unclassified, "total": total,
        "delivered_rate": statuses["Delivered"]["total"] / delivered_cod * 100 if delivered_cod else None,
        "selected_total": statuses[status_filter]["total"] if status_filter else total,
    }
