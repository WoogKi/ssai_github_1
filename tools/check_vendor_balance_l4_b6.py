"""Approved 0023 code balance signs across L3 ledger and L4 monthly/daily paths."""

import sys
import unittest
from datetime import date
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import transaction_ledger as ledger
from app.services import vendor_balance as balance
from tools.check_transaction_ledger import sample
from tools.check_vendor_balance_l4_b import master, monthly, payment


TODAY = date(2026, 11, 30)
APPROVED = {"sales": {"06": "잡손실(매출)", "40": "선수금(수출)"},
            "purchase": {"83": "선급금(수입)", "84": "잡이익(매입)",
                         "85": "잡손실(매입)", "89": "선급금(영세율)"}}


class ApprovedCodeContracts(unittest.TestCase):
    def test_each_code_signed_monthly_and_daily_for_book_and_actual(self):
        cases = 0
        for side, names in APPROVED.items():
            params = balance.normalize(side, {"date_from": "20261101", "date_to": "20261129"},
                                       today=TODAY)
            for code, name in names.items():
                for amount in (37, -19, 0):
                    with self.subTest(side=side, code=code, amount=amount):
                        months = [monthly(basis=basis, code=code, supply=0, paid=amount)
                                  for basis in ("book", "actual")]
                        monthly_frame, _ = balance.calculate(side, params, [master()],
                                                             {"monthly": months}, today=TODAY)
                        monthly_row = monthly_frame.iloc[0]
                        self.assertEqual(monthly_row["이월장부잔고"], -amount)
                        self.assertEqual(monthly_row["이월실잔고"], -amount)
                        self.assertEqual(monthly_row["기말에누리잔고"], 0)
                        daily_frame, _ = balance.calculate(
                            side, params, [master()],
                            {"payments": [payment(code=code, amount=amount, code_name=name)]},
                            today=TODAY)
                        row = daily_frame.iloc[0]
                        self.assertEqual(row["기간장부변동"], -amount)
                        self.assertEqual(row["기간실변동"], -amount)
                        self.assertEqual(row["기말장부잔고"], -amount)
                        self.assertEqual(row["기말실잔고"], -amount)
                        self.assertEqual(row["입출금코드별금액"], {code: amount})
                        self.assertEqual(row["기타"], amount)
                        self.assertEqual(row["입출금합계"], amount)
                        cases += 1
        self.assertEqual(cases, 18)

    def test_l3_ledger_uses_same_signed_rule(self):
        cases = 0
        for side, names in APPROVED.items():
            params = ledger.normalize(side, {"date_from": "20261101", "date_to": "20261129",
                                             "filters": {"vendor_cd": "001FX"}})
            opening = "00" if side == "sales" else "50"
            for code, name in names.items():
                for amount in (37, -19, 0):
                    with self.subTest(side=side, code=code, amount=amount):
                        rows = pd.DataFrame([
                            sample("month", "202610", 0, opening, supply=100),
                            sample("payment", "20261120", 1, code, paid=amount, descr=name),
                        ], dtype=object)
                        result, _ = ledger.calculate(side, params, rows)
                        self.assertEqual(result.iloc[-1]["잔고"], 100 - amount)
                        self.assertEqual(ledger._values(
                            side, {"kind": "payment", "code": code, "grp": "0023",
                                   "paid": amount, "descr": name})[-1], -amount)
                        cases += 1
        self.assertEqual(cases, 18)

    def test_actual_monthly_source_is_independent_and_aggregation_deduplicates(self):
        params = balance.normalize("sales", {"date_from": "20261101",
                                             "date_to": "20261129"}, today=TODAY)
        frame, _ = balance.calculate("sales", params, [master("A"), master("B")],
                                     {"monthly": [monthly(vendor="A", basis="actual",
                                                          code="06", supply=0, paid=-12),
                                                  monthly(vendor="B", basis="book",
                                                          code="40", supply=0, paid=7)]}, today=TODAY)
        rows = frame.set_index("거래처코드")
        self.assertEqual(rows.loc["A", "기말실잔고"], 12)
        self.assertEqual(rows.loc["A", "기말장부잔고"], 0)
        self.assertEqual(rows.loc["B", "기말실잔고"], 0)
        self.assertEqual(rows.loc["B", "기말장부잔고"], -7)
        self.assertEqual(balance.aggregate(frame).iloc[0]["기말장부잔고"], -7)
        self.assertEqual(balance.aggregate(frame, "담당자별").iloc[0]["기말실잔고"], 12)

    def test_unapproved_nonzero_code_remains_unverified(self):
        params = balance.normalize("sales", {"date_from": "20261101",
                                             "date_to": "20261129"}, today=TODAY)
        frame, _ = balance.calculate("sales", params, [master()],
                                     {"payments": [payment(code="07", amount=13,
                                                           code_name="미확정")]}, today=TODAY)
        self.assertIsNone(frame.iloc[0]["기말장부잔고"])
        self.assertIsNone(frame.iloc[0]["기말실잔고"])
        self.assertEqual(frame.iloc[0]["입출금코드별금액"], {"07": 13})


if __name__ == "__main__":
    unittest.main()
