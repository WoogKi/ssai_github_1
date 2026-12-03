"""DB-free L4-B source, date, classification, accuracy and scope contracts."""

import csv
import sys
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import vendor_balance as balance


TODAY = date(2026, 11, 30)
PARAMS = balance.normalize("sales", {"date_from": "20261101", "date_to": "20261129"}, today=TODAY)
SAMPLES = (
    ("B1", "sales", 2679744196, 424442102, 0, 3104186298),
    ("B2", "purchase", 50828534, 45494196, 30000000, 66322730),
    ("S1", "sales", 927175876, 1008383626, 1149955278, 785604224),
    ("S2", "sales", 0, 720719261, 350000000, 370719261),
    ("P1", "purchase", -92504500, 0, 209995500, -302500000),
    ("P2", "purchase", 37107398, 16885858, 53993256, 0),
)


def master(vendor="V01", **kw):
    return dict(vendor=vendor, vendor_name="합성거래처", staff="001", staff_name="담당",
                vendor_class="sales", group_code="01", group_name="그룹",
                kind_code="1", kind_name="종류", **kw)


def monthly(vendor="V01", basis="book", month="202610", code="00", supply=1000, tax=0, paid=0):
    return dict(vendor=vendor, basis=basis, month=month, code=code, grp="0023",
                supply=supply, tax=tax, paid=paid)


def item(vendor="V01", day="20261120", amount=100, name="전문약", di="2", **kw):
    row = dict(vendor=vendor, day=day, io_code="590", product="P01",
                product_name=name, product_di=di, product_di_name="보험(전문)",
                source_rows=1, book_supply=amount, book_tax=0,
                actual_supply=amount, actual_tax=0)
    row["product_di_name"] = {"2": "보험(전문)", "1": "보험(일반)"}.get(di, "기타")
    row.update(kw)
    return row


def payment(vendor="V01", day="20261121", code="01", amount=20, **kw):
    row = dict(vendor=vendor, day=day, code=code, grp="0023", code_name="현금",
               source_rows=1, paid=amount)
    row.update(kw)
    return row


def sources(vendor="V01", start=1000, trade=100, paid=20, side="sales"):
    code = "00" if side == "sales" else "50"
    cash = "01" if side == "sales" else "51"
    result = {"monthly": [monthly(vendor, "book", code=code, supply=start),
                          monthly(vendor, "actual", code=code, supply=start)],
              "items": [item(vendor, amount=trade)] if trade else [],
              "payments": [payment(vendor, code=cash, amount=paid)] if paid else [],
              "headers": [dict(vendor=vendor, month="202611", source_rows=1,
                               supply=trade, tax=0)] if trade else []}
    return result


class BalanceContracts(unittest.TestCase):
    def test_six_independent_erp_closing_samples(self):
        for vendor, side, opening, trade, paid, expected in SAMPLES:
            with self.subTest(vendor=vendor):
                p = balance.normalize(side, {"date_from": "20261101", "date_to": "20261129"}, today=TODAY)
                df, audit = balance.calculate(side, p, [master(vendor)],
                                              sources(vendor, opening, trade, paid, side), today=TODAY)
                self.assertEqual(df.iloc[0]["기말장부잔고"], expected)
                self.assertEqual(df.iloc[0]["기말실잔고"], expected)
                self.assertEqual(df.iloc[0]["기말에누리잔고"], 0)
                self.assertEqual(audit["vendor_count"], 1)

    def test_month_and_day_bounds(self):
        p = balance.normalize("sales", {"period_mode": "month", "month_from": "202610",
                                        "month_to": "202611"}, today=TODAY)
        self.assertEqual((p["date_from"], p["date_to"]), ("20261001", "20261130"))
        self.assertEqual(balance._completed_months(p, today=TODAY), ("202610",))
        leap = balance.normalize("sales", {"period_mode": "month", "month_from": "202402"}, today=TODAY)
        self.assertEqual(leap["date_to"], "20240229")

    def test_partial_and_completed_months_do_not_double_count(self):
        p = balance.normalize("sales", {"date_from": "20261029", "date_to": "20261130"},
                              today=date(2026, 12, 1))
        self.assertEqual(balance._completed_months(p, today=date(2026, 12, 1)), ("202611",))
        src = {"monthly": [monthly(month="202609"), monthly(month="202611", supply=150)],
               "items": [item(day="20261028", amount=10), item(day="20261029", amount=20),
                         item(day="20261120", amount=100)],
               "payments": [payment(day="20261029", amount=5)], "headers": []}
        df, audit = balance.calculate("sales", p, [master()], src, today=date(2026, 12, 1))
        self.assertEqual(df.iloc[0]["이월장부잔고"], 1010)
        self.assertEqual(df.iloc[0]["기간장부변동"], 165)
        self.assertEqual(df.iloc[0]["기말장부잔고"], 1175)
        self.assertEqual(df.iloc[0]["합계금액"], 120)
        self.assertEqual(audit["completed_months"], ("202611",))

    def test_product_categories_are_exclusive_and_signed(self):
        src = sources(trade=0, paid=0)
        src["items"] = [item(amount=100, name="전문약", di="2"),
                        item(amount=30, name="일반약", di="1"),
                        item(amount=20, name="기타", di="G"),
                        item(amount=-10, name="할인 품목", di="2")]
        df, _ = balance.calculate("sales", PARAMS, [master()], src, today=TODAY)
        row = df.iloc[0]
        self.assertEqual((row["전문약금액"], row["일반약금액"], row["기타금액"], row["품목할인액"]),
                         (100, 30, 20, -10))
        self.assertEqual(row["공급가액"] + row["세액"], row["합계금액"])
        self.assertEqual(sum(row[c] for c in balance.ITEM_COLUMNS), row["합계금액"])

    def test_missing_product_keeps_amount_and_diagnostic(self):
        src = sources(trade=0, paid=0)
        src["items"] = [item(amount=40, name=None, di="G")]
        df, _ = balance.calculate("sales", PARAMS, [master()], src, today=TODAY)
        self.assertEqual(df.iloc[0]["기타금액"], 40)
        self.assertEqual(df.iloc[0]["품목분류미확인건수"], 1)
        self.assertTrue(df.iloc[0]["진단"])

    def test_product_master_labels_drive_classification(self):
        src = sources(trade=0, paid=0)
        src["items"] = [item(amount=-17, product="P01", name=None, di=None)]
        src["products"] = [dict(product="P01", product_name="에누리 품목",
                                product_di="2", product_di_name="보험(전문)")]
        df, _ = balance.calculate("sales", PARAMS, [master()], src, today=TODAY)
        self.assertEqual(df.iloc[0]["품목할인액"], -17)
        self.assertEqual(df.iloc[0]["전문약금액"], 0)
        self.assertEqual(df.iloc[0]["품목분류미확인건수"], 0)

    def test_blank_product_code_does_not_block_registered_products(self):
        src = sources(trade=0, paid=0)
        src["items"] = [item(amount=10, product=""), item(amount=20, product="P01")]
        src["products"] = [dict(product="P01", product_name="일반약",
                                product_di="1", product_di_name="보험(일반)")]
        df, _ = balance.calculate("sales", PARAMS, [master()], src, today=TODAY)
        self.assertEqual(df.iloc[0]["품목분류미확인건수"], 1)
        self.assertEqual(df.iloc[0]["일반약금액"], 20)

    def test_payment_classification_and_raw_code_totals(self):
        src = sources(trade=0, paid=0)
        src["payments"] = [payment(code="01", amount=30),
                           payment(code="02", amount=20, code_name="상계"),
                           payment(code="11", amount=10, code_name="받을어음"),
                           payment(code="04", amount=5, code_name="카드수금")]
        df, _ = balance.calculate("sales", PARAMS, [master()], src, today=TODAY)
        r = df.iloc[0]
        self.assertEqual((r["현금"], r["대체"], r["어음·유가증권"], r["카드"]), (30, 20, 10, 5))
        self.assertEqual(r["입출금합계"], sum(r["입출금코드별금액"].values()))
        self.assertEqual(r["기말장부잔고"], 935)

    def test_00_50_not_double_counted(self):
        src = sources(trade=0, paid=0)
        src["payments"] = [payment(code="00", amount=50, code_name="매출금액")]
        df, _ = balance.calculate("sales", PARAMS, [master()], src, today=TODAY)
        self.assertEqual(df.iloc[0]["입출금합계"], 0)
        self.assertIsNone(df.iloc[0]["기말장부잔고"])

    def test_72_82_monthly_source_bases_are_distinct(self):
        p = balance.normalize("purchase", {"date_from": "20261101", "date_to": "20261129"}, today=TODAY)
        src = sources(start=1000, trade=0, paid=0, side="purchase")
        src["monthly"] += [monthly(basis="book", code="72", supply=0, paid=100),
                           monthly(basis="actual", code="82", supply=0, paid=50)]
        df, _ = balance.calculate("purchase", p, [master()], src, today=TODAY)
        self.assertEqual(df.iloc[0]["이월장부잔고"], 900)
        self.assertEqual(df.iloc[0]["이월실잔고"], 950)
        self.assertEqual(df.iloc[0]["이월에누리잔고"], -50)

    def test_72_daily_book_known_actual_unverified_only_for_that_vendor(self):
        p = balance.normalize("purchase", {"date_from": "20261101", "date_to": "20261129"}, today=TODAY)
        a = sources("A", 1000, 0, 0, "purchase")
        a["payments"] = [payment("A", code="72", amount=100, code_name="매입할인")]
        b = sources("B", 2000, 0, 0, "purchase")
        combined = {key: a[key] + b[key] for key in a}
        df, _ = balance.calculate("purchase", p, [master("A"), master("B")], combined, today=TODAY)
        self.assertEqual(df.loc[df["거래처코드"] == "A", "기말장부잔고"].iloc[0], 900)
        self.assertIsNone(df.loc[df["거래처코드"] == "A", "기말실잔고"].iloc[0])
        self.assertEqual(df.loc[df["거래처코드"] == "B", "기말실잔고"].iloc[0], 2000)

    def test_82_daily_does_not_become_zero_or_book_balance(self):
        p = balance.normalize("purchase", {"date_from": "20261101", "date_to": "20261129"}, today=TODAY)
        src = sources(side="purchase", trade=0, paid=0)
        src["payments"] = [payment(code="82", amount=100, code_name="조정할인")]
        df, _ = balance.calculate("purchase", p, [master()], src, today=TODAY)
        self.assertIsNone(df.iloc[0]["기말장부잔고"])
        self.assertIsNone(df.iloc[0]["기말실잔고"])
        self.assertEqual(df.iloc[0]["입출금코드별금액"], {"82": 100})

    def test_sales_32_keeps_l3_book_exclusion(self):
        src = sources(trade=0, paid=0)
        src["payments"] = [payment(code="32", amount=40, code_name="조정할인")]
        df, _ = balance.calculate("sales", PARAMS, [master()], src, today=TODAY)
        self.assertEqual(df.iloc[0]["기말장부잔고"], 1000)
        self.assertIsNone(df.iloc[0]["기말실잔고"])
        self.assertEqual(df.iloc[0]["조정"], 40)

    def test_missing_monthly_opening_is_zero_by_official_source_policy(self):
        src = {"monthly": [], "items": [item()], "payments": [], "headers": []}
        df, _ = balance.calculate("sales", PARAMS, [master()], src, today=TODAY)
        self.assertEqual(df.iloc[0]["이월장부잔고"], 0)
        self.assertEqual(df.iloc[0]["기말장부잔고"], 100)
        self.assertEqual(df.iloc[0]["기간장부변동"], 100)

    def test_balance_filter_does_not_silently_drop_unknown(self):
        p = balance.normalize("sales", {"date_from": "20261101", "date_to": "20261129",
                                         "balance_min": 0}, today=TODAY)
        with self.assertRaisesRegex(ValueError, "미검증 잔고"):
            balance.calculate("sales", p, [master()],
                              {"items": [item(book_nulls=1)]}, today=TODAY)

    def test_aggregation_sums_one_snapshot_per_vendor(self):
        a, b = sources("A", 100, 20, 10), sources("B", 200, 30, 20)
        frame, _ = balance.calculate("sales", PARAMS, [master("A"), master("B")],
                                     {key: a[key] + b[key] for key in a}, today=TODAY)
        overall = balance.aggregate(frame)
        self.assertEqual(overall.iloc[0]["거래처수"], 2)
        self.assertEqual(overall.iloc[0]["기말장부잔고"], 320)
        self.assertEqual(balance.aggregate(frame, "담당자별").iloc[0]["기말장부잔고"], 320)
        with self.assertRaisesRegex(ValueError, "중복"):
            balance.aggregate(pd.concat([frame, frame.iloc[:1]], ignore_index=True))

    def test_master_scope_and_parameter_binding(self):
        p = balance.normalize("sales", {"filters": {"vendor_name": "삼일%", "staff_codes": ["001", "002"],
                                                   "vendor_scope": "sales"}}, today=TODAY)
        sql, binds = balance.vendor_select("sales", p, 500)
        self.assertIn("Rd03_Ven_Cd", sql)
        self.assertNotIn("삼일%", sql)
        self.assertEqual(binds[-2:], ("001", "002"))
        with self.assertRaises(ValueError):
            balance.normalize("purchase", {"filters": {"vendor_scope": "account_sales"}}, today=TODAY)

    def test_source_select_is_four_bounded_set_queries(self):
        queries = balance.source_select("sales", PARAMS, ("V01", "V02"), 100, today=TODAY)
        self.assertEqual(set(queries), {"monthly", "items", "payments", "headers"})
        for sql, binds in queries.values():
            self.assertIn("TOP (101)", sql)
            self.assertNotIn("V01", sql)
            self.assertIn("V01", binds)
        self.assertEqual(queries["headers"][1][-2:], ("20261101", "20261129"))
        self.assertNotIn("Rddbc220", " ".join(x[0] for x in queries.values()))

    def test_load_has_one_master_and_four_source_reads(self):
        masters = pd.DataFrame([master()])
        src = sources()
        returns = [masters] + [pd.DataFrame(src[name]) for name in ("monthly", "items", "payments", "headers")]
        returns += [pd.DataFrame([dict(product="P01", product_name="전문약", product_di="2",
                                       product_di_name="보험(전문)")]),
                    pd.DataFrame([dict(grp="0023", code="01", code_name="현금")])]
        with (patch.object(balance.common, "query_scope", return_value={"company_id": 4}) as auth,
              patch.object(balance.common, "execute_bound_select", side_effect=returns) as read):
            df, _ = balance.load("sales", {"date_from": "20261101", "date_to": "20261129"}, today=TODAY)
        self.assertEqual(read.call_count, 7)
        self.assertGreaterEqual(auth.call_count, 6)
        self.assertEqual(df.iloc[0]["기말장부잔고"], 1080)

    def test_wrong_vendor_and_overlapping_month_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "선택 거래처 밖"):
            balance.calculate("sales", PARAMS, [master()], {"items": [item("OTHER")]}, today=TODAY)
        with self.assertRaisesRegex(ValueError, "겹칩니다"):
            balance.calculate("sales", PARAMS, [master()],
                              {"monthly": [monthly(month="202611")]}, today=TODAY)

    def test_null_money_invalidates_only_affected_vendor(self):
        a, b = sources("A", 100, 0, 0), sources("B", 200, 10, 0)
        a["items"] = [item("A", amount=0, book_supply=None)]
        a["payments"] = [payment("A", amount=None)]
        frame, _ = balance.calculate("sales", PARAMS, [master("A"), master("B")],
                                     {key: a[key] + b[key] for key in a}, today=TODAY)
        bad = frame.loc[frame["거래처코드"] == "A"].iloc[0]
        good = frame.loc[frame["거래처코드"] == "B"].iloc[0]
        self.assertIsNone(bad["합계금액"])
        self.assertIsNone(bad["입출금합계"])
        self.assertIsNone(bad["기말장부잔고"])
        self.assertEqual(good["기말장부잔고"], 210)

    def test_18_digit_negative_and_zero_exact(self):
        high = 999999999999999999
        src = sources(start=1000, trade=0, paid=0)
        src["items"] = [item(amount=high), item(amount=-high), item(amount=0)]
        frame, _ = balance.calculate("sales", PARAMS, [master()], src, today=TODAY)
        self.assertEqual(frame.iloc[0]["합계금액"], 0)
        self.assertEqual(frame.iloc[0]["기말장부잔고"], 1000)
        self.assertIsInstance(frame.iloc[0]["공급가액"], int)

    def test_alphanumeric_card_and_ambiguous_registered_code(self):
        p = balance.normalize("purchase", {"date_from": "20261101", "date_to": "20261129"}, today=TODAY)
        src = sources(side="purchase", trade=0, paid=0)
        src["payments"] = [payment(code="5C", amount=10, code_name="카드결제")]
        frame, _ = balance.calculate("purchase", p, [master()], src, today=TODAY)
        self.assertEqual(frame.iloc[0]["기말장부잔고"], 990)
        self.assertEqual(frame.iloc[0]["카드"], 10)
        src = sources(trade=0, paid=0)
        src["payments"] = [payment(code="5!", amount=10, code_name="카드드")]
        frame, _ = balance.calculate("sales", PARAMS, [master()], src, today=TODAY)
        self.assertIsNone(frame.iloc[0]["기말장부잔고"])
        self.assertEqual(frame.iloc[0]["입출금코드별금액"], {"5!": 10})

    def test_side_code_filter_is_lexicographic(self):
        queries = balance.source_select("purchase", balance.normalize("purchase", {
            "date_from": "20261101", "date_to": "20261129"}, today=TODAY), ("V01",), 100, today=TODAY)
        self.assertIn("Rd31_Receive_Di >= '50'", queries["payments"][0])
        self.assertIn("Rd26_Receive_Di >= '50'", queries["monthly"][0])
        self.assertFalse(balance._same_side("sales", "5C"))
        self.assertTrue(balance._same_side("purchase", "5C"))

    def test_permission_denied_prevents_any_source_read(self):
        with (patch.object(balance.common, "query_scope", side_effect=PermissionError("denied")),
              patch.object(balance.common, "execute_bound_select") as read):
            with self.assertRaises(PermissionError):
                balance.load("sales", {"date_from": "20261101", "date_to": "20261129"}, today=TODAY)
        read.assert_not_called()

    def test_scope_change_after_master_discards_sources(self):
        with (patch.object(balance.common, "query_scope", side_effect=[{"company_id": 4},
                                                                      {"company_id": 4},
                                                                      PermissionError("changed")]),
              patch.object(balance.common, "execute_bound_select", return_value=pd.DataFrame([master()])) as read):
            with self.assertRaises(PermissionError):
                balance.load("sales", {"date_from": "20261101", "date_to": "20261129"}, today=TODAY)
        self.assertEqual(read.call_count, 1)

    def test_source_aggregation_precedes_master_lookup(self):
        queries = balance.source_select("sales", PARAMS, ("V01",), 100, today=TODAY)
        self.assertNotIn("JOIN dbo.Rddbc040", queries["items"][0])
        self.assertNotIn("JOIN dbo.Rddbc010", queries["payments"][0])
        sql, binds = balance.product_select(("00001", "A02"), 100)
        self.assertNotIn("00001", sql)
        self.assertEqual(binds, ("00001", "A02"))

    def test_duplicate_master_keys_are_rejected_before_amounts(self):
        src = sources()
        src["products"] = [dict(product="P01", product_name="A"),
                           dict(product="P01", product_name="B")]
        with self.assertRaisesRegex(ValueError, "제품 마스터키 중복"):
            balance.calculate("sales", PARAMS, [master()], src, today=TODAY)
        src.pop("products")
        src["code_master"] = [dict(grp="0023", code="01", code_name="현금"),
                              dict(grp="0023", code="01", code_name="다른명")]
        with self.assertRaisesRegex(ValueError, "코드 마스터키 중복"):
            balance.calculate("sales", PARAMS, [master()], src, today=TODAY)


class RecordingResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.records = []

    def addSuccess(self, test):
        super().addSuccess(test)
        self.records.append((test._testMethodName, "PASS", ""))

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self.records.append((test._testMethodName, "FAIL", err[0].__name__))

    def addError(self, test, err):
        super().addError(test, err)
        self.records.append((test._testMethodName, "ERROR", err[0].__name__))


if __name__ == "__main__":
    output = Path(__file__).resolve().parents[1] / ".codex_task_output" / "vendor_balance_service_L4_B_20261130_regression.csv"
    output.parent.mkdir(parents=True, exist_ok=True)
    result = unittest.TextTestRunner(verbosity=2, resultclass=RecordingResult).run(
        unittest.defaultTestLoader.loadTestsFromTestCase(BalanceContracts))
    with output.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(("test", "status", "detail"))
        writer.writerows(result.records)
    reconciliation = output.with_name("vendor_balance_service_L4_B_20261130_reconciliation.csv")
    with reconciliation.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(("sample", "side", "erp_opening", "period_trade", "period_payment",
                         "erp_closing", "calculated_closing", "difference", "evidence"))
        for vendor, side, opening, trade, paid, expected in SAMPLES:
            params = balance.normalize(side, {"date_from": "20261101", "date_to": "20261129"}, today=TODAY)
            frame, _ = balance.calculate(side, params, [master(vendor)],
                                         sources(vendor, opening, trade, paid, side), today=TODAY)
            actual = frame.iloc[0]["기말장부잔고"]
            writer.writerow((vendor, side, opening, trade, paid, expected, actual,
                             actual - expected, "L4-A2 anonymous ERP sample; DB not re-queried"))
    raise SystemExit(0 if result.wasSuccessful() else 1)
