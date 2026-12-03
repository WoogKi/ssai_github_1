"""DB-free C6 source-supply and period-widget contracts."""

import unittest
from datetime import date
from unittest.mock import patch

import pandas as pd
from streamlit.testing.v1 import AppTest

from app.services import vendor_balance as balance
from app.sims.views import vendor_balance_views as view
from tools.check_vendor_balance_l4_b import item
from tools.check_vendor_balance_l4_c import SCOPE
from tools.check_vendor_balance_l4_c3 import CODES, TODAY, selector


class BalanceC6Contracts(unittest.TestCase):
    def test_item_vendor_sql_is_scoped_bound_and_paginated(self):
        params = balance.normalize("sales", {"date_from": "20261001",
                                              "date_to": "20261031"}, today=TODAY)
        sql, binds = balance.period_item_vendor_select("sales", params, 20000,
                                                        after_vendor="V0001")
        self.assertIn("SELECT DISTINCT TOP (20000)", sql)
        self.assertIn("JOIN dbo.Rddbc030 V", sql)
        self.assertIn("Rd12_Ven_Cd > ?", sql)
        self.assertEqual(binds, ("V0001", "20261001", "20261031"))
        self.assertEqual(sql.count("?"), len(binds))

    def test_full_item_keys_reduce_reads_without_changing_vendor_vectors(self):
        active = set(CODES[::100])
        prior, calls = selector()

        def read(sql, binds, *, company_id):
            if "SELECT DISTINCT TOP" in sql and "I.Rd12_Ven_Cd vendor" in sql:
                calls.append(sql)
                return pd.DataFrame({"vendor": sorted(active)})
            if "FROM dbo.Rddbc120 I" in sql and "SELECT DISTINCT" not in sql:
                calls.append(sql)
                selected = set(str(value) for value in binds if str(value).startswith("V"))
                return pd.DataFrame([item(code, day="20261120", amount=10)
                                     for code in sorted(selected & active)])
            return prior(sql, binds, company_id=company_id)

        raw = {"date_from": "20261101", "date_to": "20261129"}
        with (patch.object(balance.common, "query_scope", return_value={"company_id": 3}),
              patch.object(balance.common, "execute_bound_select", side_effect=read)):
            full, full_audit = balance.load("sales", raw, today=TODAY)
            exact, exact_audit = balance.load("sales", raw, today=TODAY, batch_size=100)
        pd.testing.assert_frame_equal(full, exact)
        self.assertEqual(full_audit["source_rows"], exact_audit["source_rows"])
        self.assertEqual(full_audit["validation_reasons"], exact_audit["validation_reasons"])
        self.assertEqual(full_audit["vendor_count"], len(CODES))
        self.assertEqual(sum("SELECT DISTINCT TOP" in sql and "I.Rd12_Ven_Cd vendor" in sql
                             for sql in calls), 1)
        self.assertEqual(sum("FROM dbo.Rddbc120 I" in sql and "SELECT DISTINCT" not in sql
                             for sql in calls), 1 + 6)

    def test_item_key_failure_does_not_publish_partial_result(self):
        prior, _ = selector()

        def read(sql, binds, *, company_id):
            if "SELECT DISTINCT TOP" in sql and "I.Rd12_Ven_Cd vendor" in sql:
                raise RuntimeError("item key source failed")
            return prior(sql, binds, company_id=company_id)

        with (patch.object(balance.common, "query_scope", return_value={"company_id": 3}),
              patch.object(balance.common, "execute_bound_select", side_effect=read)):
            with self.assertRaisesRegex(RuntimeError, "item key source failed"):
                balance.load("sales", {"date_from": "20261101", "date_to": "20261129"},
                             today=TODAY)

    def test_large_conditional_product_set_reuses_period_lookup(self):
        products = [dict(product=f"P{i:04d}", product_name="전문약",
                         product_di="2", product_di_name="보험(전문)") for i in range(1001)]
        items = [dict(item("V0001", day="20261120", amount=1), product=row["product"])
                 for row in products]
        calls = []

        def read(sql, binds, *, company_id):
            calls.append(sql)
            if "FROM dbo.Rddbc030 V" in sql:
                return pd.DataFrame([dict(vendor="V0001", vendor_name="test", staff="",
                                          staff_name=None, group_code="", group_name=None,
                                          kind_code="", kind_name=None, vendor_class="sales")])
            if "SELECT DISTINCT I.Rd12_Physic_Cd product" in sql:
                return pd.DataFrame(products)
            if "FROM dbo.Rddbc120 I" in sql:
                return pd.DataFrame(items)
            return pd.DataFrame()

        with (patch.object(balance.common, "query_scope", return_value={"company_id": 3}),
              patch.object(balance.common, "execute_bound_select", side_effect=read)):
            source, audit = balance.load("sales", {"date_from": "20261101",
                                                   "date_to": "20261129",
                                                   "filters": {"vendor_cd": "V0001"}}, today=TODAY)
        self.assertEqual(source.iloc[0]["공급가액"], 1001)
        self.assertEqual(audit["product_count"], 1001)
        self.assertEqual(sum("SELECT DISTINCT I.Rd12_Physic_Cd product" in sql for sql in calls), 1)
        self.assertEqual(sum("FROM dbo.Rddbc040 P" in sql for sql in calls), 0)

    def test_period_fragment_retains_values_without_source_read(self):
        def screen():
            import streamlit as st
            from app.sims.views import vendor_balance_views as view
            st.session_state.setdefault("current_room", "room")
            view.view_sales()

        with (patch.object(balance.common, "query_scope", return_value=SCOPE),
              patch.object(view, "_code_options", return_value={}),
              patch.object(view, "_staff_options", return_value={}),
              patch.object(balance, "load", side_effect=AssertionError("SQL before query")) as load):
            at = AppTest.from_function(screen).run()
            next(field for field in at.date_input if field.label == "From 일자").set_value(date(2026, 10, 1)).run()
            next(field for field in at.radio if field.label == "조회기간 기준").set_value("월 기준").run()
            self.assertEqual(len([field for field in at.text_input if field.label == "From 년월"]), 1)
            next(field for field in at.radio if field.label == "조회기간 기준").set_value("일자 기준").run()
            self.assertEqual(next(field for field in at.date_input if field.label == "From 일자").value,
                             date(2026, 10, 1))
            self.assertFalse(at.exception)
            load.assert_not_called()


if __name__ == "__main__":
    unittest.main()
