"""Approved warehouse, price and unit contracts without physical DB access."""

from datetime import date
from decimal import Decimal as D
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import order_procurement_policy as p
from app.services import hospital_order_calculation_service as h
from app.services import order_calculation_service as base
from tools.check_hospital_order_calculation import parents, sources


def book():
    b = p.empty_book(date(2026, 12, 8))
    b["application_coverage"] = {("P", "A")}
    b["vendor_coverage"] = {("P", "V")}
    return b


def history(price=200, vendor="V", app="A", day="20261201"):
    return dict(
        제품코드="P",
        발주거래처코드=vendor,
        단가적용처코드=app,
        발주일자=day,
        발주순번=1,
        상세순번=1,
        단가=D(price),
        발주수량=D(10),
    )


class Phase4(unittest.TestCase):
    def test_warehouse_evidence_and_unknown_source(self):
        handling = {
            "complete": True,
            "records": pd.DataFrame(
                [
                    {"product": "I", "kind": "입고"},
                    {"product": "O", "kind": "출고"},
                    {"product": "N", "kind": "예정"},
                ]
            ),
        }
        for product in ("I", "O", "N"):
            self.assertTrue(p.eligibility(product, {}, handling, D(0), D(0))[0])
        for stock, pending in (
            (D(-1), D(0)),
            (D(1), D(0)),
            (D(0), D(2)),
            (None, D(0)),
            (D(0), None),
        ):
            self.assertTrue(p.eligibility("X", {}, handling, stock, pending)[0])
        self.assertFalse(p.eligibility("X", {}, handling, D(0), D(0))[0])
        self.assertTrue(p.eligibility("X", {"physic_cd": "X"}, handling, D(0), D(0))[0])
        with self.assertRaises(ValueError):
            p.eligibility("X", {}, {"complete": False}, D(0), D(0))

    def test_price_priority_and_supplier_isolation(self):
        b = book()
        b["contracts"][("P", "A")] = D(100)
        for name in ("app_recent", "app_year", "vendor_recent", "vendor_year"):
            pair = ("P", "A" if name.startswith("app") else "V")
            b[name][pair] = history(200)
        b["inbound"][("P", "V")] = dict(
            price=D(300),
            day="20261029",
            vendor="V",
            application="B",
            seq=4,
            closing_flag="N",
        )
        stages = [
            ("contracts", ("P", "A"), D(100)),
            ("app_recent", ("P", "A"), D(200)),
            ("app_year", ("P", "A"), D(200)),
            ("vendor_recent", ("P", "V"), D(200)),
            ("vendor_year", ("P", "V"), D(200)),
            ("inbound", ("P", "V"), D(300)),
        ]
        for source, key, value in stages:
            price, label, evidence = p.select_price(b, "P", "V", "A")
            self.assertEqual(price, value)
            self.assertTrue(label)
            self.assertTrue(evidence["단가근거전표"])
            if source == "inbound":
                self.assertEqual("포함", evidence["단가금액계약"])
                self.assertEqual("Rd11_Fin_Unit_Cost", evidence["단가원천필드"])
            del b[source][key]
        self.assertIsNone(p.select_price(b, "P", "V", "A")[0])
        b["vendor_recent"][("P", "OTHER")] = history(1, vendor="OTHER")
        self.assertIsNone(p.select_price(b, "P", "V", "A")[0])
        with self.assertRaises(ValueError):
            p.select_price(b, "P", "V", "OTHER")

    def test_latest_price_deterministic_and_positive(self):
        frame = pd.DataFrame(
            [history(0, day="20261208"), history(10), history(20, day="20261202")]
        )
        self.assertEqual(
            p.history_prices(frame, "발주거래처코드")[("P", "V")]["단가"], D(20)
        )

    def test_price_book_company_boundary(self):
        b = book()
        b["company_id"] = 3
        with (
            patch.object(p, "get_current_company_id", return_value=4),
            self.assertRaises(PermissionError),
        ):
            p.select_price(b, "P", "V", "A")

    def test_hospital_wrapper_requires_complete_saved_location_authority(self):
        params = {"company_id": 3, "stock_cd_list": ["HQ", "AUTO"]}
        prepared = {**params, "_order_saved_stock_cd_list": ["HQ", "AUTO", "BRANCH"]}
        with (
            patch(
                "app.services.order_stock_location_scope.prepare_order_stock_scope",
                return_value=(prepared, None, None),
            ) as prepare,
            patch.object(
                p, "load_handling", side_effect=RuntimeError("선행조건 확인 완료")
            ) as load,
        ):
            source = {"base": pd.DataFrame({"제품코드": ["P"]})}
            with self.assertRaisesRegex(RuntimeError, "선행조건 확인 완료"):
                p.general_sources(params, source, date(2026, 12, 8))
            self.assertEqual(
                load.call_args.args[0]["_order_saved_stock_cd_list"],
                ["HQ", "AUTO", "BRANCH"],
            )
            self.assertEqual(source["source_params"]["stock_cd_list"], ["HQ", "AUTO"])
            prepare.assert_called_once()

    def test_hospital_application_price_not_parent(self):
        frame = parents()
        frame.attrs["procurement_policy_version"] = p.VERSION
        b = p.empty_book(date(2026, 12, 8))
        b["application_coverage"] = {
            (f"P{i}", app) for i in range(1, 4) for app in ("80001", "80002")
        }
        b["vendor_coverage"] = {(f"P{i}", "V1") for i in range(1, 4)}
        b["contracts"] = {(f"P{i}", "80002"): D(50) for i in range(1, 4)}
        for i in range(1, 4):
            row = history(70, vendor="V1", app="80001")
            b["app_recent"][(f"P{i}", "80001")] = row
        data = sources()
        frame["발주단가"] = None
        result = h.allocate(frame, company=3, **data, price_book=b)
        self.assertTrue(
            result.loc[result["단가적용처코드"].eq("80002"), "발주단가"].eq(D(50)).all()
        )
        self.assertTrue(
            result.loc[result["단가적용처코드"].eq("80001"), "발주단가"].eq(D(70)).all()
        )
        self.assertEqual(result["실제 발주수량"].sum(), frame["실제 발주수량"].sum())
        with self.assertRaises(h.AllocationError):
            h.allocate(frame, company=3, **data)

    def test_no_known_child_price_stays_unknown(self):
        frame = parents()
        frame.attrs["procurement_policy_version"] = p.VERSION
        b = p.empty_book(date(2026, 12, 8))
        b["application_coverage"] = {
            (f"P{i}", app) for i in range(1, 4) for app in ("80001", "80002")
        }
        b["vendor_coverage"] = {(f"P{i}", "V1") for i in range(1, 4)}
        result = h.allocate(
            frame, company=3, **{**sources(), "contracts": {}}, price_book=b
        )
        self.assertTrue(result["발주단가"].isna().all())
        self.assertTrue(result["발주금액(부가세포함)"].isna().all())

    def test_expanded_unit_uses_original_inference(self):
        rows = [
            history(100, app="OTHER", day=day)
            for day in ("20261201", "20261202", "20261203")
        ]
        for row, qty in zip(rows, (10, 20, 10)):
            row["발주수량"] = D(qty)
        indexed = base._history_index(pd.DataFrame(rows))[("P", "V")]
        unit, reason, _ = base._infer_unit_from_windows(
            indexed, recent_start="20261108", period=["20260908", "20261208"]
        )
        self.assertEqual(unit, D(10))
        incomplete = base._infer_unit_from_windows(
            indexed,
            recent_start="20261108",
            period=["20260908", "20261208"],
            recent_complete=False,
            full_complete=False,
        )
        self.assertIsNone(incomplete[0])
        self.assertIn("완전성", incomplete[1])

    def test_bounded_sql_and_fin_field(self):
        captured = []

        def query(params, sql, values, columns):
            captured.append((sql, values))
            return pd.DataFrame(columns=columns)

        with patch.object(p, "_query", side_effect=query):
            p.load_order_rows({}, ["00001"], "20260908", "20261208")
            p.load_inbound_prices(
                {"io_gu_list": ["101", "201"]}, ["00001"], date(2026, 12, 8)
            )
        self.assertIn("Rd11_Fin_Unit_Cost", captured[-1][0])
        self.assertNotIn("Fixed_Flag='Y'", captured[-1][0])
        self.assertIn("Rd11_In_YyMmDd<=?", captured[-1][0])
        self.assertIn("<c>00001</c>", captured[-1][1][-1])
        self.assertNotIn("Stock_Apply_Cd=", captured[0][0])

    def test_handling_union_bind_order(self):
        captured = []

        def query(params, sql, values, columns):
            captured.append((sql, values))
            if 'PolicyPending' in sql:
                return pd.DataFrame([
                    ['P', '예정', 1, '20261208', 0],
                    ['NOT_SELECTED', '예정', 1, '20261208', 0],
                ], columns=columns)
            return pd.DataFrame(columns=columns)

        params = {"stock_cd_list": ["S1", "S2"], "_order_saved_stock_cd_list": ["S1", "S2", "S3"],
                  "io_gu_list": ["001", "501"]}
        with patch.object(p, "_query", side_effect=query):
            result = p.load_handling(params, ["P"], date(2026, 12, 8))
        self.assertEqual(result['records']['product'].tolist(), ['P'])
        sql, values = captured[0]
        self.assertEqual(values[:2], ["20251208", "20261208"])
        self.assertEqual(sql.count("?"), len(values))
        self.assertEqual(sum(v.count("P") for _, v in captured), 3)
        self.assertIn('D.Rd18_Physic_Cd IN (?)', captured[1][0].split('GROUP BY')[0])
        self.assertEqual(captured[1][1], ["20261208", "P", "S1", "S2", "S3", "S1", "S2"])
        for sql, values in captured:
            self.assertEqual(sql.count("?"), len(values))
        with patch.object(p, "_query", side_effect=query):
            p.load_handling(params, [f"P{i}" for i in range(452)], date(2026, 12, 8))
        self.assertNotIn('Rd11_Physic_Cd IN (', captured[-2][0])
        self.assertNotIn('Rd12_Physic_Cd IN (', captured[-2][0])
        self.assertNotIn('D.Rd18_Physic_Cd IN (', captured[-1][0])
        self.assertNotIn(".nodes(", captured[-1][0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
