"""DB-free exact month depletion, aggregate source and scope contracts."""

import sys
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import vendor_turnover as t
from tools import check_vendor_balance_l4_c as fixture


class MonthlyTurnoverContracts(unittest.TestCase):
    def calculate(self, amount, months, day="20261204", start="202610"):
        return t.calculate_monthly_turnover(day, amount, months, history_from=start)

    def test_calendar_edges_and_final_proration(self):
        cases = [(4, 100, {"202612": 100}), (34, 200, {"202612": 100, "202611": 100}),
                 (65, 300, {"202612": 100, "202611": 100, "202610": 100}),
                 (Decimal("49.5"), 250, {"202612": 100, "202611": 100, "202610": 100})]
        for expected, amount, months in cases:
            actual = self.calculate(amount, months)
            self.assertEqual(actual["days"], Decimal(expected))
            self.assertEqual(sum(s["allocated"] for s in actual["steps"]), amount)

    def test_real_fraction_37_days(self):
        result = self.calculate(154757090, {"202612": 36112798, "202611": 106767023, "202610": 105542432})
        self.assertLess(abs(result["days"] - Decimal("37.488600101616")), Decimal("1e-12"))

    def test_zero_months_count_calendar_days(self):
        result = self.calculate(100, {"202612": 0, "202611": 0, "202610": 200})
        self.assertEqual(result["days"], Decimal("49.5"))

    def test_zero_null_negative_and_missing_are_distinct(self):
        self.assertEqual(self.calculate(0, {})["days"], 0)
        for amount, months, status in ((None, {}, "잔고 미검증"), (-1, {}, "음수잔고 정책 미확정"),
                                      (1, {}, "월별 원천 부족 또는 NULL"),
                                      (1, {"202612": -1}, "음수 월발생 정책 미확정")):
            result = self.calculate(amount, months)
            self.assertIsNone(result["days"])
            self.assertEqual(result["status"], status)

    def test_insufficient_history_does_not_become_zero(self):
        result = self.calculate(500, {"202612": 100, "202611": 100, "202610": 100})
        self.assertIsNone(result["days"])
        self.assertEqual(result["status"], "과거 원천 범위 부족")

    def test_large_decimal_and_precision_context(self):
        from decimal import localcontext
        with localcontext() as ctx:
            ctx.prec = 6
            result = self.calculate(Decimal("999999999999999999"), {"202612": Decimal("999999999999999999")})
        self.assertEqual(result["days"], 4)
        for value in (1.0, True, Decimal("1.2")):
            with self.assertRaises(ValueError):
                self.calculate(value, {"202612": 100})

    def test_leap_month_and_long_history(self):
        months = {m: 0 for m, _ in t._months_back("20261204", "202405")}
        months["202405"] = 1917650
        result = t.calculate_monthly_turnover("20261204", 252835, months, history_from="202405")
        self.assertLess(abs(result["days"] - Decimal("921.087234375407")), Decimal("1e-12"))
        leap = t.calculate_monthly_turnover("20240301", 100, {"202403": 0, "202402": 100}, history_from="202402")
        self.assertEqual(leap["days"], 30)

    def test_future_null_older_than_satisfied_month_not_used(self):
        result = self.calculate(50, {"202612": 100, "202611": None})
        # L5-C official help: 50*31/100 - (31-4), not 50*4/100.
        self.assertEqual(result["days"], Decimal("-11.5"))

    def test_sql_closed_month_and_partial_ranges(self):
        for side, table in (("sales", "120"), ("purchase", "110")):
            full = t.monthly_source_select(side, ["00002", "00001"], "202201", "20261031")
            self.assertEqual(set(full), {"monthly"})
            self.assertIn("Rddbc260", full["monthly"][0])
            self.assertIn("Rddbc270", full["monthly"][0])
            self.assertIn("202610", full["monthly"][1])
            partial = t.monthly_source_select(side, ["00001"], "202201", "20261103")
            self.assertIn("202610", partial["monthly"][1])
            self.assertIn("Rddbc" + table, partial["partial"][0])
            self.assertEqual(partial["partial"][1][-2:], ("20261101", "20261103"))
            self.assertNotIn("202611", partial["monthly"][1])

    def test_batch_bind_limit_and_single_partial_month(self):
        with self.assertRaises(ValueError):
            t.monthly_source_select("sales", [str(n) for n in range(t.balance.SQL_BIND_SAFE)], "202201", "20261103")
        self.assertEqual(set(t.monthly_source_select("sales", ["00001"], "202611", "20261103")), {"partial"})


class MonthlySourceContracts(unittest.TestCase):
    def setUp(self):
        self.auth = patch.object(t.TurnoverInputs, "_authorize")
        self.auth.start()
        self.addCleanup(self.auth.stop)
        rows = [fixture.row("00001", 0, 0), fixture.row("00002", 0, 0)]
        for row in rows:
            row.update(조회시작일="20261001", 조회종료일="20261031")
        self.inputs = t.TurnoverInputs("sales", "20261001", "20261031", fixture.SCOPE,
                                      "room", pd.DataFrame(rows, dtype=object), {}, {})

    def frame(self):
        return pd.DataFrame([
            dict(basis=basis, vendor=code, month="202610", amount=value, source_rows=1, null_rows=0)
            for basis in ("book", "actual") for code, value in (("00001", 100), ("00002", 200))], dtype=object)

    def test_complete_source_group_recalculation_and_reuse(self):
        with patch.object(t.balance.common, "execute_bound_select", return_value=self.frame()) as read:
            history = t.load_monthly_history(self.inputs, history_from="202609")
            self.assertEqual(read.call_count, 1)
            with patch.object(t.balance.common, "query_scope", return_value=fixture.SCOPE):
                for dimension in t.balance.DIMENSIONS:
                    result = t.evaluate_monthly_turnover(self.inputs, history, dimension=dimension)
                    self.assertTrue(result["실회전일"].isna().all())
                    self.assertFalse(result.attrs["publication_ready"])
            self.assertEqual(read.call_count, 1)

    def test_null_poison_and_group_not_average(self):
        frame = self.frame()
        frame.loc[0, ["amount", "null_rows"]] = [None, 1]
        with patch.object(t.balance.common, "execute_bound_select", return_value=frame):
            history = t.load_monthly_history(self.inputs, history_from="202610")
        result = t.evaluate_monthly_turnover(self.inputs, history, dimension="전체")
        self.assertIsNone(result.iloc[0]["원천기반계산일수"])

    def test_error_no_partial_history_or_retry(self):
        with patch.object(t.balance.common, "execute_bound_select", side_effect=TimeoutError("timeout")) as read:
            with self.assertRaises(TimeoutError):
                t.load_monthly_history(self.inputs, history_from="202201")
            self.assertEqual(read.call_count, 1)

    def test_duplicate_unexpected_key_and_missing_schema(self):
        for frame in (pd.concat([self.frame(), self.frame()]), self.frame().assign(vendor="99999"), pd.DataFrame()):
            with patch.object(t.balance.common, "execute_bound_select", return_value=frame):
                with self.assertRaises(ValueError):
                    t.load_monthly_history(self.inputs, history_from="202201")

    def test_company_user_epoch_room_side_date_and_vendor_binding(self):
        with patch.object(t.balance.common, "execute_bound_select", return_value=self.frame()):
            history = t.load_monthly_history(self.inputs, history_from="202201")
        for changed in (replace(history, _scope=dict(fixture.SCOPE, company_id=4)),
                        replace(history, _scope=dict(fixture.SCOPE, user_id="other")),
                        replace(history, _scope=dict(fixture.SCOPE, epoch="other")),
                        replace(history, _room_id="other"), replace(history, _side="purchase"),
                        replace(history, _as_of="20261103"), replace(history, _vendors=("00001",))):
            with self.assertRaises(PermissionError):
                t.evaluate_monthly_turnover(self.inputs, changed)

    def test_denial_before_read(self):
        with patch.object(t.TurnoverInputs, "_authorize", side_effect=PermissionError("denied")), \
             patch.object(t.balance.common, "execute_bound_select") as read:
            with self.assertRaises(PermissionError):
                t.load_monthly_history(self.inputs, history_from="202201")
            read.assert_not_called()

    def test_later_batch_failure_is_atomic(self):
        original = self.inputs._source.iloc[0].to_dict()
        rows = [dict(original, 거래처코드=f"{n:05d}") for n in range(1200)]
        inputs = replace(self.inputs, _source=pd.DataFrame(rows, dtype=object))
        empty = pd.DataFrame(columns=self.frame().columns)
        with patch.object(t.balance.common, "execute_bound_select", side_effect=[empty, TimeoutError("batch2")]) as read:
            with self.assertRaises(TimeoutError):
                t.load_monthly_history(inputs, history_from="202201")
            self.assertEqual(read.call_count, 2)

    def test_aggregate_recomputes_from_combined_inputs(self):
        with patch.object(t.balance.common, "execute_bound_select", return_value=self.frame()):
            history = t.load_monthly_history(self.inputs, history_from="202610")
        grouped = t.evaluate_monthly_turnover(self.inputs, history, dimension="전체")
        expected = t.calculate_monthly_turnover("20261031", 220, {"202610": 300}, history_from="202610")
        self.assertEqual(grouped.iloc[0]["원천기반계산일수"], expected["days"])
        self.assertEqual(sum(s["allocated"] for s in grouped.iloc[0]["월별계산근거"]), 220)


if __name__ == "__main__":
    unittest.main()
