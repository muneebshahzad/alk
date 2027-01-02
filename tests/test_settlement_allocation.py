import unittest
from datetime import date

from settlement_allocation import (
    DIGIDOKAAN_LOAN_CHEQUE_OFFSETS, allocate_cheques, record_digidokaan_loan, settlement_lines, shopify_order_day,
)


def cod(tracking, reference, amount, **extra):
    return {"tracking_no": tracking, "external_reference_no": reference,
            "payment_type": "COD", "amount": amount, **extra}


class SettlementAllocationTests(unittest.TestCase):
    def allocate(self, cheques, ledger=None, overrides=None):
        dates = {
            "14": shopify_order_day("2026-12-15T18:59:59Z"),
            "16": shopify_order_day("2026-12-15T19:00:00Z"),
            "17": shopify_order_day("2026-12-17T12:00:00+05:00"),
        }
        lines = settlement_lines(cheques, ledger or {})
        return allocate_cheques(cheques, lines, dates, {}, overrides or {},
                                date(2026, 12, 16))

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
                         [(2000000, 0), (0, 3000000), (2000000, 4000000), (0, 1000000)])
        self.assertEqual(totals["paid"]["difference"], 0)

    def test_deductions_net_partial_cheques_and_duplicate_source_rows(self):
        line = cod("A", "14", 800, sub_amount=25)
        deduction = {"tracking_no": "A", "payment_type": "WHT SALES TAX", "sub_amount": 75}
        first = self.cheque("part1", 1200, [line, line.copy(), deduction, cod("B", "16", 500)])
        second = self.cheque("part2", 100, [cod("A", "14", 100)])
        results, totals = self.allocate([first, second, first], {"data": [{**line, "cheque_no": "part1"}]})
        self.assertEqual(results["part1"]["muneeb"], 70000)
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

    def test_loan_offsets_reconcile_without_allocating_the_advance_to_cod(self):
        advance = {**self.cheque("1798008883", 1500000, []), "reported_amount": 1500000}
        partial_payout = "f5df242f-f45f-4962-a324-d2b141eb0ee1"
        cheques = [advance, *(
            {**self.cheque(key, 280497 if key == partial_payout else 100,
                           [cod(key, "16", 364370 if key == partial_payout else 100)]),
             "reported_amount": 280497 if key == partial_payout else 0}
            for key in DIGIDOKAAN_LOAN_CHEQUE_OFFSETS
        )]
        cheques.append(next(row.copy() for row in cheques if row["cheque_no"] == "1798433825"))
        unrelated = {**self.cheque("unrelated", 2148, [cod("A", "16", 2148)]), "reported_amount": 0}
        cheques.append(unrelated)

        loan = record_digidokaan_loan(cheques)
        self.assertEqual(loan["cheques"], 150000000)
        self.assertEqual(loan["cheques"], loan["advance"])
        self.assertEqual(next(row for row in cheques if row["cheque_no"] == partial_payout)["loan_adjusted"], 8387300)
        self.assertEqual(sum(row.get("loan_adjusted", 0) for row in cheques), loan["cheques"])
        self.assertNotIn("loan_adjusted", unrelated)
        results, totals = self.allocate(cheques)
        self.assertNotIn(advance["cheque_no"], results)
        self.assertEqual(results[partial_payout]["split"], 36437000)
        self.assertEqual(totals["paid"]["unmatched"], 0)
        self.assertEqual(totals["paid"]["split"], (364370 + 800 + 2148) * 100)

    def test_explicit_net_settlement_is_not_deducted_again(self):
        cheque = self.cheque("net", 150, [
            cod("A", "14", 150, net_settlement_amount=100),
            {"tracking_no": "A", "payment_type": "DC", "amount": 50},
            cod("B", "16", 50),
        ])
        results, _ = self.allocate([cheque])
        self.assertEqual(results["net"]["muneeb"], 10000)
        self.assertEqual(results["net"]["split"], 5000)
