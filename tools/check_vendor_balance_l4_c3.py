"""DB-free contracts for the full-report monthly source batching path."""

import sys
import unittest
from dataclasses import replace
from datetime import date
from pathlib import Path
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import vendor_balance as balance
from tools.check_vendor_balance_l4_b import item, master, monthly


TODAY = date(2026, 11, 30)
CODES = tuple(f"V{i:04d}" for i in range(501))


def selector(*, foreign=False, with_items=False):
    calls = []
    current = []

    def read(sql, binds, *, company_id):
        assert company_id == 3
        calls.append(sql)
        if "FROM dbo.Rddbc030 V" in sql:
            after = binds[-1] if binds else ""
            page = [code for code in CODES if code > after][:int(sql.split("TOP (")[1].split(")")[0])]
            current[:] = page[:int(sql.split("TOP (")[1].split(")")[0]) - 1]
            return pd.DataFrame([master(code) for code in page])
        if "FROM dbo.Rddbc260 M" in sql:
            is_bulk = "M.Rd26_Ven_Cd IN (" not in sql
            selected = (*CODES, "FOREIGN") if foreign and is_bulk else (CODES if is_bulk else current)
            return pd.DataFrame([monthly(code, basis, month="202609")
                                 for code in selected for basis in ("book", "actual")])
        if "SELECT DISTINCT I.Rd12_Physic_Cd product" in sql:
            return pd.DataFrame([dict(product="P01", product_name="전문약",
                                      product_di="2", product_di_name="보험(전문)")])
        if "SELECT DISTINCT TOP" in sql and "I.Rd12_Ven_Cd vendor" in sql:
            return pd.DataFrame({"vendor": list(CODES) if with_items else []})
        if "FROM dbo.Rddbc040 P" in sql:
            return pd.DataFrame([dict(product="P01", product_name="전문약",
                                      product_di="2", product_di_name="보험(전문)")])
        if with_items and "FROM dbo.Rddbc120 I" in sql:
            selected = dict.fromkeys(str(value) for value in binds if str(value).startswith("V"))
            return pd.DataFrame([item(code, day="20261120", amount=10) for code in selected])
        return pd.DataFrame()

    return read, calls


class MonthlyBulk(unittest.TestCase):
    def run_load(self, *, batch_size=250, filters=None, foreign=False, with_items=False):
        read, calls = selector(foreign=foreign, with_items=with_items)
        raw = {"date_from": "20261101", "date_to": "20261129"}
        if filters:
            raw["filters"] = filters
        with (patch.object(balance.common, "query_scope", return_value={"company_id": 3}),
              patch.object(balance.common, "execute_bound_select", side_effect=read)):
            frame, audit = balance.load("sales", raw, today=TODAY, batch_size=batch_size)
        return frame, audit, calls

    def test_bulk_equals_exact_vendor_pages(self):
        bulk, bulk_audit, bulk_calls = self.run_load()
        old, old_audit, old_calls = self.run_load(batch_size=100)
        pd.testing.assert_frame_equal(bulk, old)
        self.assertEqual(bulk_audit["source_rows"], old_audit["source_rows"])
        self.assertEqual(bulk_audit["validation_reasons"], old_audit["validation_reasons"])
        self.assertEqual(len([sql for sql in bulk_calls if "FROM dbo.Rddbc260 M" in sql]), 1)
        self.assertEqual(len([sql for sql in old_calls if "FROM dbo.Rddbc260 M" in sql]), 6)
        self.assertTrue(bulk["이월장부잔고"].eq(1000).all())
        self.assertTrue(bulk["이월실잔고"].eq(1000).all())
        self.assertTrue(bulk["기말에누리잔고"].eq(0).all())

    def test_filtered_report_preserves_exact_membership_query(self):
        _, _, calls = self.run_load(filters={"staff_codes": ["001"]})
        month_queries = [sql for sql in calls if "FROM dbo.Rddbc260 M" in sql]
        self.assertEqual(len(month_queries), 3)
        self.assertTrue(all("JOIN dbo.Rddbc030 V" not in sql for sql in month_queries))

    def test_period_product_universe_reuses_master_once(self):
        bulk, bulk_audit, bulk_calls = self.run_load(with_items=True)
        old, old_audit, old_calls = self.run_load(batch_size=100, with_items=True)
        pd.testing.assert_frame_equal(bulk, old)
        self.assertEqual(bulk_audit["source_rows"], old_audit["source_rows"])
        self.assertEqual(bulk_audit["product_count"], 1)
        self.assertTrue(bulk["전문약금액"].eq(10).all())
        self.assertTrue(bulk["기말장부잔고"].eq(1010).all())
        self.assertEqual(sum("SELECT DISTINCT I.Rd12_Physic_Cd product" in sql for sql in bulk_calls), 1)
        self.assertEqual(sum("SELECT DISTINCT I.Rd12_Physic_Cd product" in sql for sql in old_calls), 0)

    def test_period_product_select_is_bounded_and_scoped(self):
        p = balance.normalize("sales", {"date_from": "20261101", "date_to": "20261129"}, today=TODAY)
        sql, binds = balance.period_product_select("sales", p, 20000, after_product="P050")
        self.assertIn("SELECT DISTINCT", sql)
        self.assertIn("JOIN dbo.Rddbc030 V", sql)
        self.assertIn("ORDER BY P.Rd04_Physic_Cd", sql)
        self.assertEqual(binds, ("20261101", "20261129", "P050"))
        self.assertEqual(sql.count("?"), len(binds))

    def test_month_and_day_same_period_use_same_source_sql(self):
        monthly = balance.normalize("sales", {"period_mode": "month", "month_from": "202610",
                                               "month_to": "202610"}, today=TODAY)
        daily = balance.normalize("sales", {"period_mode": "day", "date_from": "20261001",
                                             "date_to": "20261031"}, today=TODAY)
        self.assertEqual((monthly["date_from"], monthly["date_to"]),
                         (daily["date_from"], daily["date_to"]))
        for builder in (balance._monthly_select, balance._period_aux_select,
                        balance.period_product_select):
            kw = ({"vendor_bounds": ("V0001", "V4000"), "bulk": True}
                  if builder is not balance.period_product_select else {})
            self.assertEqual(builder("sales", monthly, 30000, **kw),
                             builder("sales", daily, 30000, **kw))

    def test_bulk_callback_cancellation_stops_before_next_page(self):
        read, calls = selector(with_items=True)
        with (patch.object(balance.common, "query_scope", return_value={"company_id": 3}),
              patch.object(balance.common, "execute_bound_select", side_effect=read)):
            with self.assertRaisesRegex(RuntimeError, "cancelled"):
                balance.load("sales", {"date_from": "20261101", "date_to": "20261129"},
                             today=TODAY,
                             on_batch=lambda *_: (_ for _ in ()).throw(RuntimeError("cancelled")))
        self.assertEqual(sum("FROM dbo.Rddbc120 I" in sql and "SELECT DISTINCT" not in sql
                             for sql in calls), 6)

    def test_bulk_source_failure_never_returns_partial_frame(self):
        read, calls = selector()

        def fail_header(sql, binds, *, company_id):
            if "FROM dbo.Rddbc130 H" in sql:
                raise RuntimeError("header read failed")
            return read(sql, binds, company_id=company_id)

        with (patch.object(balance.common, "query_scope", return_value={"company_id": 3}),
              patch.object(balance.common, "execute_bound_select", side_effect=fail_header)):
            with self.assertRaisesRegex(RuntimeError, "header read failed"):
                balance.load("sales", {"date_from": "20261101", "date_to": "20261129"},
                             today=TODAY)
        self.assertEqual(sum("FROM dbo.Rddbc130 H" in sql for sql in calls), 0)

    def test_bulk_excludes_unselected_monthly_vendor(self):
        frame, audit, _ = self.run_load(foreign=True)
        self.assertEqual(len(frame), len(CODES))
        self.assertEqual(audit["source_rows"]["monthly"], len(CODES) * 2)
        self.assertTrue(frame["기말장부잔고"].eq(1000).all())

    def test_bulk_page_overflow_uses_exact_source_pages(self):
        read, calls = selector()
        limits = balance.common.registered_query_limits({"_display_context": "panel"})

        def overflow(sql, binds, *, company_id):
            if "FROM dbo.Rddbc260 M" in sql and "M.Rd26_Ven_Cd IN (" in sql:
                calls.append(sql)
                selected = dict.fromkeys(value for value in binds
                                         if isinstance(value, str) and value.startswith("V"))
                return pd.DataFrame([monthly(code, basis, month="202609")
                                     for code in selected for basis in ("book", "actual")])
            return read(sql, binds, company_id=company_id)

        with (patch.object(balance.common, "query_scope", return_value={"company_id": 3}),
              patch.object(balance.common, "registered_query_limits",
                           return_value=replace(limits, source_top=1000)),
              patch.object(balance.common, "execute_bound_select", side_effect=overflow)):
            frame, audit = balance.load("sales", {"date_from": "20261101",
                                                    "date_to": "20261129"}, today=TODAY)
        old, old_audit, _ = self.run_load(batch_size=100)
        pd.testing.assert_frame_equal(frame, old)
        self.assertEqual(audit["source_rows"], old_audit["source_rows"])
        self.assertEqual(audit["bulk_fallbacks"], {"monthly": 1})
        self.assertEqual(sum("FROM dbo.Rddbc260 M" in sql for sql in calls), 4)

    def test_bulk_month_sql_preserves_code_and_period(self):
        for side, direction in (("sales", "<"), ("purchase", ">=")):
            p = balance.normalize(side, {"period_mode": "month", "month_from": "202610",
                                         "month_to": "202610"}, today=TODAY)
            sql, binds = balance._monthly_select(side, p, 30000, today=TODAY,
                                                  vendor_bounds=("A", "Z"), bulk=True)
            self.assertEqual(sql.count("?"), len(binds))
            self.assertIn(f"Rd26_Receive_Di {direction} '50'", sql)
            self.assertIn(f"Rd27_Receive_Di {direction} '50'", sql)
            self.assertIn("Receive_Di_Gcode", sql)
            self.assertIn("Supply_Price IS NULL", sql)
            self.assertIn("Io_YyMm IN (?)", sql)
            self.assertNotIn("JOIN dbo.Rddbc030 V", sql)


if __name__ == "__main__":
    unittest.main()
