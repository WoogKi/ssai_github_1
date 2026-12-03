"""DB-free independent balance validity and B5 opening-policy contracts."""

import sys
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import vendor_balance as balance
from tools.check_vendor_balance_l4_b import item, master, monthly, payment, sources


TODAY = date(2026, 11, 30)
PERIOD = balance.normalize("sales", {"date_from": "20261101", "date_to": "20261129"}, today=TODAY)


def empty_sources(**extra):
    return {"monthly": [], "items": [], "payments": [], "headers": [], **extra}


class OpeningEvidenceContracts(unittest.TestCase):
    def test_no_prior_month_is_zero_for_both_bases(self):
        frame, audit = balance.calculate("sales", PERIOD, [master()], empty_sources(), today=TODAY)
        self.assertEqual((frame.iloc[0]["이월장부잔고"], frame.iloc[0]["기말장부잔고"],
                          frame.iloc[0]["이월실잔고"], frame.iloc[0]["기말실잔고"]), (0, 0, 0, 0))
        self.assertEqual(audit["validation_reasons"]["book"]["zero_opening_no_prior_month"], 1)

    def test_registration_date_does_not_affect_zero_opening(self):
        frame, audit = balance.calculate("sales", PERIOD, [master(added_on="20100101")],
                                         empty_sources(), today=TODAY)
        self.assertEqual((frame.iloc[0]["이월장부잔고"], frame.iloc[0]["기말장부잔고"],
                          frame.iloc[0]["기말실잔고"]), (0, 0, 0))
        self.assertEqual(audit["validation_reasons"]["actual"]["zero_opening_no_prior_month"], 1)

    def test_new_vendor_current_activity_uses_signed_period(self):
        src = empty_sources(items=[item(amount=120)], payments=[payment(amount=20)])
        frame, _ = balance.calculate("sales", PERIOD, [master()], src, today=TODAY)
        self.assertEqual((frame.iloc[0]["이월장부잔고"], frame.iloc[0]["기간장부변동"],
                          frame.iloc[0]["기말장부잔고"]), (0, 100, 100))

    def test_existing_opening_no_current_activity_stays_unchanged(self):
        src = sources(start=125, trade=0, paid=0)
        frame, _ = balance.calculate("sales", PERIOD, [master()], src, today=TODAY)
        self.assertEqual((frame.iloc[0]["이월장부잔고"], frame.iloc[0]["기말장부잔고"]), (125, 125))

    def test_period_cancellation_is_a_real_zero(self):
        src = empty_sources(items=[item(amount=20)], payments=[payment(amount=20)])
        frame, _ = balance.calculate("sales", PERIOD, [master()], src, today=TODAY)
        self.assertEqual(frame.iloc[0]["기말장부잔고"], 0)

    def test_actual_null_does_not_invalidate_book(self):
        src = empty_sources(items=[item(amount=20, actual_nulls=1)])
        frame, audit = balance.calculate("sales", PERIOD, [master()], src, today=TODAY)
        self.assertEqual(frame.iloc[0]["기말장부잔고"], 20)
        self.assertIsNone(frame.iloc[0]["기말실잔고"])
        self.assertEqual(audit["validation_reasons"]["actual"]["period_invalid"], 1)

    def test_monthly_opening_is_not_replaced_by_zero(self):
        src = empty_sources(monthly=[monthly(month="202610")])
        frame, _ = balance.calculate("sales", PERIOD, [master()], src, today=TODAY)
        self.assertEqual(frame.iloc[0]["이월장부잔고"], 1000)
        self.assertEqual(frame.iloc[0]["이월실잔고"], 0)

    def test_completed_month_with_zero_opening_is_counted_once(self):
        period = balance.normalize("sales", {"period_mode": "month", "month_from": "202610",
                                             "month_to": "202610"}, today=TODAY)
        src = empty_sources(monthly=[monthly(month="202610", supply=35),
                                     monthly(basis="actual", month="202610", supply=35)])
        frame, _ = balance.calculate("sales", period, [master()], src, today=TODAY)
        self.assertEqual(frame.iloc[0]["기말장부잔고"], 35)

    def test_registered_monthly_card_name_uses_existing_ledger_rule(self):
        for side, code in (("sales", "04"), ("purchase", "5C")):
            with self.subTest(side=side):
                period = balance.normalize(side, {"date_from": "20261101",
                                                   "date_to": "20261129"}, today=TODAY)
                src = empty_sources(monthly=[monthly(code=code, paid=25)],
                                    code_master=[{"grp": "0023", "code": code,
                                                  "code_name": "카드결제"}])
                frame, _ = balance.calculate(side, period, [master()], src, today=TODAY)
                self.assertEqual(frame.iloc[0]["이월장부잔고"], -25)

    def test_unregistered_monthly_code_is_not_reclassified_as_card(self):
        src = empty_sources(monthly=[monthly(code="07", paid=25)])
        frame, audit = balance.calculate("sales", PERIOD, [master()], src, today=TODAY)
        self.assertIsNone(frame.iloc[0]["기말장부잔고"])
        self.assertEqual(audit["validation_reasons"]["book"]["opening_invalid"], 1)

    def test_opening_invalid_without_monthly_row_remains_unknown(self):
        period = balance.normalize("sales", {"date_from": "20261015", "date_to": "20261031"}, today=TODAY)
        src = empty_sources(items=[item(day="20261010", book_nulls=1)])
        frame, audit = balance.calculate("sales", period, [master()], src, today=TODAY)
        self.assertIsNone(frame.iloc[0]["이월장부잔고"])
        self.assertEqual(frame.iloc[0]["이월실잔고"], 100)
        self.assertEqual(audit["validation_reasons"]["book"]["opening_invalid"], 1)

    def test_load_uses_monthly_sources_without_historical_evidence_sql(self):
        reads = []

        def select(sql, binds, *, company_id):
            self.assertEqual(company_id, 3)
            reads.append(sql)
            if "FROM dbo.Rddbc030 V" in sql:
                return pd.DataFrame([master("V01", added_on="20200101"),
                                     master("V02", added_on="20200101"),
                                     master("V03", added_on="20100101"),
                                     master("V04", added_on="99999999")])
            if "FROM dbo.Rddbc010 WHERE" in sql:
                return pd.DataFrame({"grp": [], "code": [], "code_name": []})
            if "FROM dbo.Rddbc260 M" in sql:
                return pd.DataFrame({"vendor": []})
            if "FROM dbo.Rddbc120 I" in sql or "FROM dbo.Rddbc310 R" in sql:
                return pd.DataFrame({"vendor": [], "product": []})
            if "FROM dbo.Rddbc130 H" in sql:
                return pd.DataFrame({"vendor": []})
            self.fail("Unexpected SELECT")

        with (patch.object(balance.common, "query_scope", return_value={"company_id": 3}),
              patch.object(balance.common, "execute_bound_select", side_effect=select),
              patch.object(balance.common, "registered_query_limits",
                           return_value=SimpleNamespace(source_top=10000))):
            frame, audit = balance.load("sales", {"date_from": "20261101",
                                                  "date_to": "20261129"},
                                        today=TODAY, batch_size=4)
        self.assertEqual(len(reads), 5)
        self.assertTrue(all("book_first" not in sql and "SELECT DISTINCT" not in sql for sql in reads))
        self.assertEqual(audit["master_count"], 4)
        self.assertEqual(audit["vendor_count"], 0)
        self.assertTrue(frame.empty)


if __name__ == "__main__":
    unittest.main()
