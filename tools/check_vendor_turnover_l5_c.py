"""Official SIMS help: midmonth correction, amount modes, and note date criteria."""

import sys
import unittest
from decimal import Decimal, localcontext
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import vendor_turnover as t


class OfficialHelpContracts(unittest.TestCase):
    def test_august_24_official_example(self):
        result = t.calculate_monthly_turnover("20230824", 107250, {"202308": 360250}, history_from="202308")
        with localcontext() as ctx:
            ctx.prec = 50
            expected = Decimal(107250) * 31 / 360250 - 7
        self.assertEqual(result["days"], expected)
        self.assertLess(abs(result["days"] - Decimal("2.22900763358778625954")), Decimal("1e-19"))
        self.assertEqual(result["steps"][0]["formula"], "기준월 특수")

    def test_october_help_full_month_example(self):
        amounts = {"202310": 100680, "202309": 96619, "202308": 90506, "202307": 86019, "202306": 89935}
        result = t.calculate_monthly_turnover("20231031", 377696, amounts, history_from="202306")
        with localcontext() as ctx:
            ctx.prec = 50
            expected = Decimal(123) + Decimal(3872) * 30 / 89935
        self.assertEqual(result["days"], expected)
        amounts["202310"] = 100680
        partial = t.calculate_monthly_turnover("20231013", 377696, amounts, history_from="202306")
        self.assertEqual(result["days"] - partial["days"], 18)

    def test_equality_and_month_end_preserve_b_rule(self):
        self.assertEqual(t.calculate_monthly_turnover("20230824", 100, {"202308": 100}, history_from="202308")["days"], 24)
        self.assertEqual(t.calculate_monthly_turnover("20230831", 50, {"202308": 100}, history_from="202308")["days"], Decimal("15.5"))

    def test_special_negative_day_not_clamped_to_zero(self):
        result = t.calculate_monthly_turnover("20261204", 50, {"202612": 100}, history_from="202612")
        self.assertEqual(result["days"], Decimal("-11.5"))
        self.assertEqual(sum(t.turnover_amounts(result).values()), 50)

    def test_buckets_follow_days_not_month_index(self):
        full = t.calculate_monthly_turnover("20261031", 100, {"202610": 100}, history_from="202610")
        self.assertEqual(t.turnover_amounts(full)["31 - 60일"], 100)
        partial = t.calculate_monthly_turnover("20261204", 200, {"202612": 100, "202611": 100}, history_from="202611")
        self.assertEqual(t.turnover_amounts(partial)["30일이내"], 100)
        self.assertEqual(t.turnover_amounts(partial)["31 - 60일"], 100)

    def test_exact_30_60_300_day_boundaries(self):
        for day, expected in ((30, "30일이내"), (Decimal("30.01"), "31 - 60일"),
                              (60, "31 - 60일"), (300, "271 - 300일"), (Decimal("300.01"), "300일 이상")):
            result = dict(days=Decimal(day), steps=[dict(cumulative_days=Decimal(day), allocated=7)])
            self.assertEqual(t.turnover_amounts(result)[expected], 7)

    def test_modes_change_amounts_not_group_days(self):
        balances = {"00001": 50, "00002": 150}
        monthly = {"00001": {"202610": 100, "202609": 0}, "00002": {"202610": 0, "202609": 200}}
        recalculated = t.calculate_turnover_subtotal("20261031", balances, monthly, history_from="202609")
        summed = t.calculate_turnover_subtotal("20261031", balances, monthly, history_from="202609", amount_mode="합산")
        self.assertEqual(recalculated["days"], summed["days"])
        self.assertNotEqual(recalculated["turnover_amounts"], summed["turnover_amounts"])
        for result in (recalculated, summed):
            self.assertEqual(sum(result["turnover_amounts"].values()), 200)

    def test_hidden_zero_balance_vendor_can_change_recalculation_denominator(self):
        full = t.calculate_turnover_subtotal("20261031", {"00001": 150, "00002": 0},
             {"00001": {"202610": 100, "202609": 100}, "00002": {"202610": 0, "202609": 100}}, history_from="202609")
        visible = t.calculate_turnover_subtotal("20261031", {"00001": 150},
             {"00001": {"202610": 100, "202609": 100}}, history_from="202609")
        self.assertLess(full["days"], visible["days"])

    def test_invalid_or_null_subtotal_not_partial_success(self):
        with self.assertRaises(ValueError):
            t.calculate_turnover_subtotal("20261031", {"01": 10}, {}, history_from="202610")
        result = t.calculate_turnover_subtotal("20261031", {"01": None}, {"01": {"202610": 10}}, history_from="202610")
        self.assertIsNone(result["turnover_amounts"])

    def test_note_voucher_and_registration_are_distinct(self):
        values = dict(maturity_day="20261130", draft_day="20261001", voucher_day="20261101", registration_day="20261001")
        self.assertFalse(t.unmatured_note_date_rule("20261031", date_basis="voucher", **values)["eligible"])
        self.assertTrue(t.unmatured_note_date_rule("20261031", date_basis="registration", **values)["eligible"])

    def test_note_maturity_missing_date_and_asof_boundary(self):
        for maturity, expected in (("20261031", False), ("20261101", True), ("", None), ("20260230", None)):
            result = t.unmatured_note_date_rule("20261031", date_basis="voucher", maturity_day=maturity,
                                                draft_day="20261031", voucher_day="20261031")
            self.assertIs(result["eligible"], expected)
        self.assertIsNone(t.unmatured_note_date_rule("20261031", date_basis="registration", maturity_day="20261101")["eligible"])

    def test_simple_note_flags_and_uncertainty(self):
        values = dict(date_basis="voucher", maturity_day="20261130", draft_day="20261001", voucher_day="20261002",
                      deleted=False, third_party=False, partitioned=False)
        self.assertEqual(t.simple_unmatured_note_amount("20261031", 123, **values)["amount"], 123)
        for changed in (dict(partitioned=True), dict(deleted=None)):
            self.assertIsNone(t.simple_unmatured_note_amount("20261031", 123, **dict(values, **changed))["amount"])
        self.assertEqual(t.simple_unmatured_note_amount("20261031", 123, **dict(values, deleted=True))["amount"], 0)
        self.assertEqual(t.simple_unmatured_note_amount("20261031", 123, **dict(values, third_party=True, include_third_party=False))["amount"], 0)


if __name__ == "__main__":
    unittest.main()
