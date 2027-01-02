"""Read-only allocation of DigiDokaan cheques to Shopify order cohorts."""

import os
import re
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from zoneinfo import ZoneInfo


KARACHI = ZoneInfo("Asia/Karachi")
COD_TYPES = {"COD", "COD PAYMENT", "CASH ON DELIVERY"}
PAID_STATUSES = {"paid", "cleared", "completed", "disbursed", "transferred", "success"}
CHEQUE_KEYS = ("cheque_no", "cheque_number", "settlement_id", "payment_id", "batch_id")
TRACKING_KEYS = ("tracking_no", "tracking_number", "consignment_no")

# December 2026 advance confirmed by the merchant. The 30 December invoice
# crossed the running balance into credit before the January cash payout.
DIGIDOKAAN_LOAN_CHEQUE = "1798008883"
DIGIDOKAAN_LOAN_ADVANCE = 150_000_000
DIGIDOKAAN_LOAN_CHEQUE_OFFSETS = {
    # The opening ledger credit of PKR 1 is separate from the loan principal.
    "1798010173": 36_752_200,
    "1798097176": 27_973_600,
    "1798098604": 3_799_800,
    "1798433824": 35_444_600,
    "1798433825": 26_649_900,
    "1798439356": 8_072_400,
    "1798525018": 2_705_400,
    "1798783667": 214_800,
    "f5df242f-f45f-4962-a324-d2b141eb0ee1": 8_387_300,
}
DIGIDOKAAN_LOAN_PARTIAL_PAYOUT = {"f5df242f-f45f-4962-a324-d2b141eb0ee1": 28_049_700}


def record_digidokaan_loan(cheques):
    advance = next((row for row in cheques if identifier(row, CHEQUE_KEYS) == DIGIDOKAAN_LOAN_CHEQUE
                    and cents(row.get("reported_amount")) == DIGIDOKAAN_LOAN_ADVANCE), None)
    if advance is None:
        return {}
    advance["loan_advance"] = DIGIDOKAAN_LOAN_ADVANCE
    matched = {}
    records = []
    for row in cheques:
        cheque_id = identifier(row, CHEQUE_KEYS)
        adjusted = DIGIDOKAAN_LOAN_CHEQUE_OFFSETS.get(cheque_id)
        expected_payout = DIGIDOKAAN_LOAN_PARTIAL_PAYOUT.get(cheque_id, 0)
        if adjusted and row.get("reported_amount") is not None and cents(row["reported_amount"]) == expected_payout:
            if cheque_id in matched:
                continue
            row["loan_adjusted"] = adjusted
            if expected_payout:
                shipment_net = sum(group["net"] for group in shipment_net_basis(ledger_rows(row.get("shipments"))))
                if shipment_net == expected_payout + adjusted:
                    row["net_before_loan"] = shipment_net
            matched[cheque_id] = adjusted
        records.append(row)
    cheques[:] = records
    return {
        "advance": DIGIDOKAAN_LOAN_ADVANCE,
        "cheques": sum(matched.values()),
    }


def partnership_start_date():
    return date.fromisoformat(os.getenv("PARTNERSHIP_START_DATE", "2026-12-16"))


def identifier(row, keys):
    return next((str(row[key]).strip() for key in keys if row.get(key) and str(row[key]).strip()), "")


def order_reference(value):
    text = str(value or "").strip().lstrip("#")
    return text if re.fullmatch(r"[0-9]+", text) else ""


def ledger_rows(payload):
    rows = (payload or {}).get("data")
    if isinstance(rows, dict):
        rows = rows.get("data")
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def cents(value):
    try:
        amount = Decimal(str(value or 0).replace(",", ""))
        return int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)) if amount.is_finite() else 0
    except InvalidOperation:
        return 0


def shopify_order_day(value):
    try:
        stamp = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp.astimezone(KARACHI).date() if stamp.tzinfo else None


def settlement_lines(cheques, ledger):
    """Prefer cheque detail and use open-ledger rows only with an explicit cheque ID."""
    by_cheque = defaultdict(list)
    for row in ledger_rows(ledger):
        key = identifier(row, CHEQUE_KEYS).casefold()
        if key:
            by_cheque[key].append(row)
    return {
        key: ledger_rows(cheque.get("shipments")) or by_cheque[key]
        for cheque in cheques
        if (key := identifier(cheque, CHEQUE_KEYS).casefold())
    }


def shipment_net_basis(rows):
    """Build signed net settlement weights per shipment within one cheque."""
    shipments = {}
    seen = set()
    for row in rows:
        tracking = identifier(row, TRACKING_KEYS)
        ref = order_reference(row.get("external_reference_no"))
        order_no = identifier(row, ("order_no", "order_id"))
        shipment_key = tracking or order_no or ref or "unknown"
        kind = " ".join(identifier(row, ("payment_type", "payment_mode")).upper().split())
        amount, charge = cents(row.get("amount")), abs(cents(row.get("sub_amount")))
        row_id = identifier(row, ("ledger_entry_id", "transaction_id", "ledger_id"))
        fingerprint = ("id", row_id) if row_id else (shipment_key, kind, amount, charge)
        group = shipments.setdefault(shipment_key, {
            "tracking": tracking, "references": set(), "net": 0, "has_cod": False, "explicit_net": [],
        })
        if ref:
            group["references"].add(ref)
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        if kind in COD_TYPES:
            group["net"] += amount - charge
            group["has_cod"] |= amount > 0
            if row.get("net_settlement_amount") not in (None, ""):
                group["explicit_net"].append(cents(row["net_settlement_amount"]))
        else:
            known_deduction = kind == "DC" or any(
                marker in kind for marker in ("FEE", "CHARGE", "TAX", "WHT", "WITHHOLD", "DEDUCTION", "INSURANCE", "RESERVE")
            )
            group["net"] -= charge or (abs(amount) if known_deduction else max(-amount, 0))
    for group in shipments.values():
        if group["explicit_net"]:
            group["net"] = sum(group["explicit_net"])
            group["has_cod"] |= group["net"] > 0
    return list(shipments.values())


def proportional_cents(total, weights):
    """Allocate every paisa deterministically using largest remainders."""
    denominator = sum(weights)
    parts = [divmod(total * weight, denominator) for weight in weights]
    missing = total - sum(part for part, _ in parts)
    rounded_up = set(sorted(range(len(parts)), key=lambda index: -parts[index][1])[:missing])
    return [part + (index in rounded_up) for index, (part, _) in enumerate(parts)]


def allocate_cheques(cheques, lines, dates_by_reference, tracking_references, overrides, cutoff):
    totals = {status: dict.fromkeys(("muneeb", "split", "unmatched", "total", "difference", "cheques", "review_rows"), 0)
              for status in ("paid", "expected")}
    results = {}
    for cheque in cheques:
        cheque_id = identifier(cheque, CHEQUE_KEYS).casefold()
        if not cheque_id or cheque_id in results or cheque.get("loan_advance"):
            continue
        total = cheque.get("net_before_loan") or cents(
            cheque.get("amount") or cheque.get("cheque_amount") or cheque.get("settlement_amount")
        )
        groups = [group for group in shipment_net_basis(lines.get(cheque_id, [])) if group["net"]]
        review = []
        muneeb = split = unmatched = 0
        if not groups or not any(group["has_cod"] for group in groups) or sum(group["net"] for group in groups) <= 0:
            unmatched = total
            if total:
                review.append({"tracking": "", "reference": "", "amount": total, "reason": "No usable net COD shipment breakdown"})
        else:
            for group, amount in zip(groups, proportional_cents(total, [g["net"] for g in groups])):
                tracking = group["tracking"]
                references = group["references"] | tracking_references.get(tracking, set())
                override = overrides.get(tracking)
                reference = override or (next(iter(references)) if len(references) == 1 else "")
                original_date = dates_by_reference.get(reference)
                if original_date is None:
                    unmatched += amount
                    reason = "Shopify order or creation timestamp unavailable"
                    if len(references) > 1 and not override:
                        reason = "Conflicting Shopify order references"
                    review.append({"tracking": tracking, "reference": reference or ", ".join(sorted(references)),
                                   "amount": amount, "reason": reason})
                elif original_date < cutoff:
                    muneeb += amount
                else:
                    split += amount
        status = identifier(cheque, ("status", "settlement_status"))
        period = "paid" if status.casefold() in PAID_STATUSES else "expected"
        allocation = {"muneeb": muneeb, "split": split, "unmatched": unmatched, "total": total,
                      "difference": total - muneeb - split - unmatched, "period": period, "review": review}
        results[cheque_id] = allocation
        for field in ("muneeb", "split", "unmatched", "total", "difference"):
            totals[period][field] += allocation[field]
        totals[period]["cheques"] += 1
        totals[period]["review_rows"] += len(review)
    return results, totals
