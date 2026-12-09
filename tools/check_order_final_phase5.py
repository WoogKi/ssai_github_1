"""가격 원천별 부가세·재사용·병원 배분 금액의 독립 검증."""

from datetime import date
from decimal import Decimal as D
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services.order_calculation_contract import (
    amounts,
    amounts_for_row,
    high_price_value,
)
from app.services import order_procurement_policy as p
from app.services import hospital_order_calculation_service as h
from tools.check_order_final_phase4 import book, history
from tools.check_hospital_order_calculation import parents, sources


class Phase5(unittest.TestCase):
    def test_confirmed_receipt_example(self):
        row = {
            "발주단가": D("106080"),
            "단가출처": "정상입고 확정단가",
            "과세구분": "과세",
        }
        result = amounts_for_row(D(50), row)
        self.assertEqual(list(result.values()), [D(4821818), D(482182), D(5304000)])
        self.assertEqual(row["발주단가"], D(106080))

    def test_exclusive_legacy_precision(self):
        self.assertEqual(
            list(amounts(D(3), D("1.235")).values()),
            [D("3.705"), D(".3705"), D("4.0755")],
        )

    def test_tax_modes_and_rounding(self):
        for mode in ("과세", "면세", "영세"):
            for price in ("1.5", "0.5", "106080", "1.235"):
                for qty in (1, 50, 100000):
                    row = {
                        "발주단가": D(price),
                        "단가금액계약": "포함",
                        "과세구분": mode,
                    }
                    result = amounts_for_row(D(qty), row)
                    self.assertEqual(
                        result["발주공급가액"] + result["발주세액"],
                        result["발주금액(부가세포함)"],
                    )
                    self.assertEqual(
                        result["발주세액"] == 0,
                        mode != "과세"
                        or result["발주공급가액"] == result["발주금액(부가세포함)"],
                    )
        self.assertEqual(
            amounts_for_row(
                D(1), {"발주단가": D("1.5"), "단가금액계약": "포함", "과세구분": "면세"}
            )["발주공급가액"],
            D(2),
        )

    def test_unknown_not_zero(self):
        for row in (
            {"발주단가": None},
            {"발주단가": D(10), "단가금액계약": "미확정"},
            {"발주단가": D(10), "과세구분": "미확정"},
            {"발주단가": D(10), "단가출처": "정상입고 확정단가"},
        ):
            self.assertTrue(all(v is None for v in amounts_for_row(D(2), row).values()))

    def test_order_evidence_not_blanket_conversion(self):
        row = {**history(110), "단가근거공급가액": D(1000), "단가근거세액": D(100)}
        self.assertEqual(p.order_price_basis(row), "포함")
        row["단가"] = D(100)
        self.assertEqual(p.order_price_basis(row), "별도")
        row["단가"] = D(99)
        self.assertEqual(p.order_price_basis(row), "미확정")
        row["단가근거세액"] = None
        self.assertEqual(p.order_price_basis(row), "미확정")
        row.update(단가=D(100), 단가근거세액=D(0))
        self.assertEqual(p.order_price_basis(row, tax_mode="과세"), "미확정")
        self.assertEqual(p.order_price_basis(row, tax_mode="면세"), "별도")

    def test_high_price_normalization(self):
        self.assertEqual(p.product_tax_mode("면세품"), "면세")
        self.assertEqual(p.product_tax_mode("일반"), "과세")
        self.assertEqual(p.product_tax_mode("의료기"), "미확정")
        self.assertEqual(
            high_price_value(D(1100000), {"단가금액계약": "포함", "과세구분": "과세"}),
            D(1000000),
        )
        self.assertEqual(
            high_price_value(D(1100000), {"단가금액계약": "포함", "과세구분": "면세"}),
            D(1100000),
        )

    def test_hospital_application_amounts_not_parent(self):
        frame = parents()
        frame.attrs["procurement_policy_version"] = p.VERSION
        b = p.empty_book(date(2026, 12, 8))
        b["tax_contract_verified"] = True
        b["application_coverage"] = {
            (f"P{i}", a) for i in range(1, 4) for a in ("80001", "80002")
        }
        b["vendor_coverage"] = {(f"P{i}", "V1") for i in range(1, 4)}
        b["tax_modes"] = {f"P{i}": "과세" for i in range(1, 4)}
        for i in range(1, 4):
            b["app_recent"][(f"P{i}", "80001")] = {
                **history(110, vendor="V1", app="80001"),
                "단가근거공급가액": D(1000),
                "단가근거세액": D(100),
            }
            b["contracts"][(f"P{i}", "80002")] = D(50)
            b["contract_records"][(f"P{i}", "80002")] = {"실입고단가": D(50)}
        result = h.allocate(frame, company=3, **sources(), price_book=b)
        self.assertEqual(result["실제 발주수량"].sum(), frame["실제 발주수량"].sum())
        for row in result.to_dict("records"):
            expected = amounts_for_row(D(str(row["실제 발주수량"])), row)
            for field, value in expected.items():
                self.assertEqual(row[field], value)

    def test_source_reuse_and_boundary(self):
        seed = book()
        seed.update(
            company_id=3, recent_products={"P"}, unit_history=pd.DataFrame([history()])
        )
        parent = pd.DataFrame(
            [{"제품코드": "P", "발주처코드": "V", "과세구분": "과세"}]
        )
        with (
            patch.object(p, "load_contract_pairs", return_value=pd.DataFrame()),
            patch.object(p, "load_order_rows", side_effect=AssertionError("중복 조회")),
            patch.object(
                p, "load_inbound_prices", side_effect=AssertionError("불필요 입고 조회")
            ),
        ):
            out = p.hospital_book(
                {"company_id": 3}, {("P", "A")}, parent, date(2026, 12, 8), seed=seed
            )
            self.assertEqual(out["query_count"], 0)
            self.assertEqual(out["app_recent"][("P", "A")]["단가"], D(200))
            with self.assertRaises(ValueError):
                p.hospital_book(
                    {"company_id": 4},
                    {("P", "A")},
                    parent,
                    date(2026, 12, 8),
                    seed=seed,
                )


if __name__ == "__main__":
    unittest.main(verbosity=2)
