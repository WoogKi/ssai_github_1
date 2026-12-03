"""DB-free batch, source-completeness and reconciliation contracts for L4-B2."""

import csv
import re
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import vendor_balance as balance
from tools.check_vendor_balance_l4_b import BalanceContracts, RecordingResult, TODAY, master, monthly, item, sources


ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / ".codex_task_output"


class Batches(unittest.TestCase):
    def test_601_vendors_and_products_complete_without_fixed_caps(self):
        codes = [f"V{i:04d}" for i in range(601)]
        calls, current = [], []

        def select(sql, binds, *, company_id):
            self.assertEqual(company_id, 4)
            calls.append((sql, binds))
            if "FROM dbo.Rddbc030 V" in sql:
                top = int(re.search(r"TOP \((\d+)\)", sql)[1])
                after = binds[-1] if binds else ""
                page = [code for code in codes if code > after][:top]
                current[:] = page[:100]
                return pd.DataFrame([master(code) for code in page])
            if "FROM dbo.Rddbc260 M" in sql:
                rows = []
                for code in current:
                    rows.extend((monthly(code, "book"), monthly(code, "actual")))
                return pd.DataFrame(rows)
            if "FROM dbo.Rddbc120 I" in sql:
                return pd.DataFrame([item(code, amount=10, product="P" + code[1:]) for code in current])
            if "FROM dbo.Rddbc310 R" in sql or "FROM dbo.Rddbc130 H" in sql:
                return pd.DataFrame()
            if "FROM dbo.Rddbc040 P" in sql:
                return pd.DataFrame([dict(product=code, product_name="일반약",
                                          product_di="1", product_di_name="보험(일반)") for code in binds])
            if "FROM dbo.Rddbc010 WHERE Rd01_Gcode='0023'" in sql:
                return pd.DataFrame([dict(grp="0023", code="01", code_name="현금")])
            raise AssertionError("unexpected SELECT")

        with (patch.object(balance.common, "query_scope", return_value={"company_id": 4}),
              patch.object(balance.common, "execute_bound_select", side_effect=select)):
            frame, audit = balance.load("sales", {"date_from": "20261101", "date_to": "20261129"},
                                        today=TODAY, batch_size=100)
        self.assertEqual(len(frame), 601)
        self.assertEqual(frame["거래처코드"].nunique(), 601)
        self.assertTrue(frame["기말장부잔고"].eq(1010).all())
        self.assertTrue(frame["일반약금액"].eq(10).all())
        self.assertEqual(audit["batch_count"], 7)
        self.assertEqual(audit["product_count"], 601)
        self.assertEqual(audit["physical_reads"], 43)
        self.assertEqual(audit["source_rows"]["items"], 601)
        self.assertTrue(all(len(binds) < balance.SQL_BIND_SAFE for _, binds in calls))
        print(f"SYNTHETIC_601_CALCULATE_MS={audit['calculate_ms']} TOTAL_MS={audit['total_ms']}")

    def test_mid_batch_failure_returns_no_partial_result(self):
        calls = []

        def select(sql, binds, *, company_id):
            calls.append(sql)
            if "FROM dbo.Rddbc030 V" in sql:
                page = [f"V{i:03d}" for i in range(101)] if not binds else ["V100"]
                return pd.DataFrame([master(code) for code in page])
            if "FROM dbo.Rddbc120 I" in sql and len([s for s in calls if "FROM dbo.Rddbc120 I" in s]) == 2:
                raise RuntimeError("batch failed")
            if "FROM dbo.Rddbc260 M" in sql:
                current = [f"V{i:03d}" for i in range(100)] if len([s for s in calls if "FROM dbo.Rddbc260 M" in s]) == 1 else ["V100"]
                return pd.DataFrame([monthly(code, basis) for code in current for basis in ("book", "actual")])
            if "FROM dbo.Rddbc010 WHERE Rd01_Gcode='0023'" in sql:
                return pd.DataFrame()
            return pd.DataFrame()

        with (patch.object(balance.common, "query_scope", return_value={"company_id": 4}),
              patch.object(balance.common, "execute_bound_select", side_effect=select)):
            with self.assertRaisesRegex(RuntimeError, "batch failed"):
                balance.load("sales", {"date_from": "20261101", "date_to": "20261129"},
                             today=TODAY, batch_size=100)
        self.assertEqual(len([s for s in calls if "FROM dbo.Rddbc120 I" in s]), 2)

    def test_batch_callback_cancels_before_next_sql(self):
        calls = []

        def select(sql, binds, *, company_id):
            calls.append(sql)
            if "FROM dbo.Rddbc030 V" in sql:
                return pd.DataFrame([master(f"V{i:03d}") for i in range(101)])
            if "FROM dbo.Rddbc260 M" in sql:
                return pd.DataFrame([monthly(f"V{i:03d}", basis)
                                     for i in range(100) for basis in ("book", "actual")])
            return pd.DataFrame()

        with (patch.object(balance.common, "query_scope", return_value={"company_id": 4}),
              patch.object(balance.common, "execute_bound_select", side_effect=select)):
            with self.assertRaisesRegex(RuntimeError, "cancelled"):
                balance.load("sales", {"date_from": "20261101", "date_to": "20261129"},
                             today=TODAY, batch_size=100,
                             on_batch=lambda *_: (_ for _ in ()).throw(RuntimeError("cancelled")))
        self.assertEqual(len(calls), 6)

    def test_fresh_permission_precedes_each_sql_and_follows_load(self):
        scope = {"company_id": 4}

        def select(sql, binds, *, company_id):
            if "FROM dbo.Rddbc030 V" in sql:
                return pd.DataFrame([master()])
            return pd.DataFrame()

        with (patch.object(balance.common, "query_scope", return_value=scope) as auth,
              patch.object(balance.common, "execute_bound_select", side_effect=select) as read):
            balance.load("sales", {"date_from": "20261101", "date_to": "20261129"}, today=TODAY)
        self.assertEqual(read.call_count, 5)
        self.assertEqual(sum(call.kwargs.get("fresh") is False for call in auth.call_args_list), 5)
        self.assertEqual(sum(call.kwargs.get("fresh") is not False for call in auth.call_args_list), 7)
        self.assertNotEqual(auth.call_args.kwargs.get("fresh"), False)

    def test_duplicate_at_page_boundary_is_rejected(self):
        def select(sql, binds, *, company_id):
            return pd.DataFrame([master(f"V{i:03d}") for i in range(100)] + [master("V099")])

        with (patch.object(balance.common, "query_scope", return_value={"company_id": 4}),
              patch.object(balance.common, "execute_bound_select", side_effect=select)):
            with self.assertRaisesRegex(ValueError, "중복"):
                balance.load("sales", {"date_from": "20261101", "date_to": "20261129"},
                             today=TODAY, batch_size=100)

    def test_sql_grouping_and_null_flags_are_bound(self):
        p = balance.normalize("sales", {"date_from": "20261029", "date_to": "20261129"}, today=TODAY)
        queries = balance.source_select("sales", p, ("V01",), 100, today=TODAY)
        for name in ("items", "payments"):
            sql, binds = queries[name]
            self.assertIn("GROUP BY", sql)
            self.assertIn("LEFT(", sql)
            self.assertIn("CASE WHEN", sql)
            self.assertEqual(binds[-1], "20261029")
        self.assertIn("book_nulls", queries["items"][0])
        self.assertIn("paid_nulls", queries["payments"][0])
        self.assertIn("GROUP BY M.Rd26_Ven_Cd", queries["monthly"][0])
        self.assertIn("SUM(M.Rd26_Receive_Amt)", queries["monthly"][0])
        self.assertIn("paid_nulls", queries["monthly"][0])

    def test_monthly_prior_rollup_preserves_balance_and_nulls(self):
        params = balance.normalize("sales", {"date_from": "20261101", "date_to": "20261129"}, today=TODAY)
        src = {"monthly": [monthly(month="202609", supply=100),
                           monthly(month="202610", supply=200)],
               "items": [], "payments": [], "headers": []}
        raw, _ = balance.calculate("sales", params, [master()], src, today=TODAY)
        src["monthly"] = [dict(monthly(month="202609", supply=300), source_rows=2)]
        rolled, audit = balance.calculate("sales", params, [master()], src, today=TODAY)
        self.assertEqual(raw.iloc[0]["기말장부잔고"], rolled.iloc[0]["기말장부잔고"])
        self.assertEqual(audit["source_rows"]["monthly"], 2)
        src["monthly"][0]["supply_nulls"] = 1
        invalid, _ = balance.calculate("sales", params, [master()], src, today=TODAY)
        self.assertIsNone(invalid.iloc[0]["기말장부잔고"])

    def test_aggregated_null_is_not_ignored_by_sum(self):
        src = sources(trade=0, paid=0)
        src["items"] = [item(amount=20, source_rows=2, book_nulls=1)]
        src["payments"] = [dict(vendor="V01", day="20261121", code="01", grp="0023",
                                source_rows=2, paid=7, paid_nulls=1, code_name="현금")]
        params = balance.normalize("sales", {"date_from": "20261101", "date_to": "20261129"}, today=TODAY)
        frame, _ = balance.calculate("sales", params, [master()], src, today=TODAY)
        self.assertIsNone(frame.iloc[0]["기말장부잔고"])
        self.assertIsNone(frame.iloc[0]["합계금액"])
        self.assertIsNone(frame.iloc[0]["입출금합계"])

    def test_month_and_day_equivalent_bounds(self):
        month = balance.normalize("sales", {"period_mode": "month", "month_from": "202610",
                                            "month_to": "202610"}, today=TODAY)
        day = balance.normalize("sales", {"date_from": "20261001", "date_to": "20261031"}, today=TODAY)
        self.assertEqual((month["date_from"], month["date_to"]), (day["date_from"], day["date_to"]))
        src = {"monthly": [monthly(month="202609"), monthly(month="202610", supply=40)],
               "items": [item(day="20261020", amount=40)], "payments": [], "headers": []}
        a, _ = balance.calculate("sales", month, [master()], src, today=TODAY)
        b, _ = balance.calculate("sales", day, [master()], src, today=TODAY)
        self.assertEqual(a.iloc[0]["기말장부잔고"], b.iloc[0]["기말장부잔고"])
        self.assertEqual(a.iloc[0]["합계금액"], b.iloc[0]["합계금액"])


if __name__ == "__main__":
    suite = unittest.TestSuite((unittest.defaultTestLoader.loadTestsFromTestCase(BalanceContracts),
                                unittest.defaultTestLoader.loadTestsFromTestCase(Batches)))
    result = unittest.TextTestRunner(verbosity=1, resultclass=RecordingResult).run(suite)
    output = OUT / "vendor_balance_service_L4_B2_20261130_regression.csv"
    with output.open("w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.writer(fh)
        writer.writerow(("test", "status", "detail"))
        writer.writerows(result.records)
    raise SystemExit(0 if result.wasSuccessful() else 1)
