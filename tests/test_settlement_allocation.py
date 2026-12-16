import unittest
from datetime import date
from decimal import Decimal

from settlement_allocation import allocate_cheques, settlement_lines, shopify_order_day


def cod(tracking, reference, amount, **extra):
    return {"tracking_no": tracking, "external_reference_no": reference,
            "payment_type": "COD", "amount": amount, **extra}


class SettlementAllocationTests(unittest.TestCase):
    def allocate(self, cheques, ledger=None, overrides=None, percent="0.50"):
        dates = {
            "14": shopify_order_day("2026-12-14T12:00:00+05:00"),
            "16": shopify_order_day("2026-12-15T19:00:00Z"),
            "17": shopify_order_day("2026-12-17T12:00:00+05:00"),
        }
        lines = settlement_lines(cheques, ledger or {})
        return allocate_cheques(cheques, lines, dates, {}, overrides or {},
                                (date(2026, 12, 16), Decimal(percent)))

    def cheque(self, key, amount, lines, status="Paid"):
        return {"cheque_no": key, "amount": amount, "status": status,
                "cheque_date": "18 Dec 2026", "shipments": {"data": lines}}

    def test_historical_cutoff_boundary_january_payment_and_mixed_cheques(self):
        old = self.cheque("old", 20000, [cod("A", "14", 20000)])
        new = self.cheque("new", 30000, [cod("B", "16", 30000)])
        mixed = self.cheque("mixed", 60000, [cod("C", "14", 20000), cod("D", "16", 30000), cod("E", "17", 10000)])
        january = self.cheque("jan", 10000, [cod("F", "17", 10000)])
        january["cheque_date"] = "09 Jan 2027"
        results, totals = self.allocate([old, new, mixed, january])
        self.assertEqual([(results[k]["muneeb"], results[k]["split"]) for k in results],
                         [(2000000, 0), (1500000, 1500000), (4000000, 2000000), (500000, 500000)])
        self.assertEqual(totals["paid"]["difference"], 0)

    def test_deductions_net_partial_cheques_and_duplicate_source_rows(self):
        line = cod("A", "14", 800, sub_amount=25)
        deduction = {"tracking_no": "A", "payment_type": "WHT SALES TAX", "sub_amount": 75}
        first = self.cheque("part1", 1200, [line, line.copy(), deduction, cod("B", "16", 500)])
        second = self.cheque("part2", 100, [cod("A", "14", 100)])
        results, totals = self.allocate([first, second, first], {"data": [{**line, "cheque_no": "part1"}]}, percent="0.60")
        self.assertEqual(results["part1"]["muneeb"], 100000)
        self.assertEqual(results["part2"]["muneeb"], 10000)
        self.assertEqual(totals["paid"]["total"], 130000)
        self.assertEqual(totals["paid"]["cheques"], 2)

    def test_unmatched_weight_rounding_paid_and_expected_are_separate(self):
        cheque = self.cheque("pending", "10.01", [cod("A", "16", 100), cod("B", "99", 100)], "Pending")
        results, totals = self.allocate([cheque])
        result = results["pending"]
        self.assertEqual(result["muneeb"] + result["split"] + result["unmatched"], 1001)
        self.assertEqual(result["unmatched"], 500)
        self.assertEqual(result["review"][0]["tracking"], "B")
        self.assertEqual(totals["paid"]["total"], 0)
        self.assertEqual(totals["expected"]["total"], 1001)
        fixed, _ = self.allocate([cheque], overrides={"B": "14"})
        self.assertEqual(fixed["pending"]["unmatched"], 0)

    def test_missing_breakdown_leaves_entire_cheque_for_review(self):
        cheque = self.cheque("fees", 20, [{"tracking_no": "A", "payment_type": "DC", "sub_amount": 20}])
        results, _ = self.allocate([cheque])
        self.assertEqual(results["fees"]["unmatched"], 2000)
        self.assertEqual(results["fees"]["muneeb"], 0)

    def test_explicit_net_settlement_is_not_deducted_again(self):
        cheque = self.cheque("net", 150, [
            cod("A", "14", 150, net_settlement_amount=100),
            {"tracking_no": "A", "payment_type": "DC", "amount": 50},
            cod("B", "16", 50),
        ])
        results, _ = self.allocate([cheque])
        self.assertEqual(results["net"]["muneeb"], 12500)
        self.assertEqual(results["net"]["split"], 2500)
