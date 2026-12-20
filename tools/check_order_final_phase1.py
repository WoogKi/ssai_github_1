"""Shared ordering presentation and registered-vendor role regression, DB-free."""

from decimal import Decimal as D
from io import BytesIO
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import pandas as pd
import pyarrow as pa

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.ui.order_calculation_editor import _order_table_display_config
from app.ui.order_calculation_presentation import LABELS, excel_projection
from app.services.order_calculation_service import filter_base_by_order_scope
from tools.check_order_calculation_nlq import staff_fixture


class FinalOrderingTests(unittest.TestCase):
    def test_parent_child_boolean_and_internal_numbers(self):
        source = pd.DataFrame(
            {
                "제품코드": ["00001", None, "00003"],
                "제품명": ["a", None, "b"],
                "규격": ["unit", None, "unit"],
                "발주처 차이": pd.Series([True, None, False], dtype=object),
                "trend_rate": [D("-.304705"), None, D(0)],
                "previous_3m_avg": [D("1063.3333333333"), None, D(12)],
                "base_demand_qty": [D("739.33"), None, D(0)],
            }
        )
        original = source.copy(deep=True)
        for editing in (True, False):
            view, config, _ = _order_table_display_config(source, editing=editing)
            pa.Table.from_pandas(view, preserve_index=False)
            self.assertEqual(view["발주처 차이"].tolist(), ["예", "", "아니오"])
            self.assertAlmostEqual(view.at[0,"trend_rate"], -30.4705)
            self.assertEqual(view.at[2,"trend_rate"], 0)
            self.assertEqual(config["trend_rate"]["type_config"]["format"], "%,.2f%%")
            self.assertEqual(view["previous_3m_avg"].dropna().tolist(), [1063.3333333333, 12])
            self.assertTrue(view.loc[1, ["trend_rate","previous_3m_avg"]].isna().all())
            for column in ("trend_rate", "previous_3m_avg", "base_demand_qty"):
                self.assertEqual(config[column]["label"], LABELS[column])
                self.assertEqual(config[column]["alignment"], "right")
            for column in ("제품코드", "제품명", "규격"):
                self.assertTrue(config[column].get("pinned"))
        pd.testing.assert_frame_equal(source, original)

    def test_excel_labels_bool_percentage_and_raw_precision(self):
        from app.ui.chat_middleware import (
            _sanitize_dataframe_for_excel,
            _apply_sims_excel_number_formats,
        )

        source = pd.DataFrame(
            {
                "제품코드": ["00001", "00002", "00003"],
                "발주처 차이": [True, None, False],
                "trend_rate": [D("-.304705"), D(0), None],
                "previous_3m_avg": [D("1063.3333333333"), D(12), None],
                "추천 발주수량": [D(10), D(0), D("12.25")],
            }
        )
        source.attrs["order_calculation_presentation"] = True
        exported = _sanitize_dataframe_for_excel(source)
        self.assertEqual(exported["발주처 차이"].iloc[0], "예")
        self.assertEqual(
            excel_projection(source)[LABELS["trend_rate"]].iloc[0], D("-.304705")
        )
        self.assertEqual(D(str(exported[LABELS["trend_rate"]].iloc[0])), D("-.304705"))
        data = BytesIO()
        with pd.ExcelWriter(data, engine="openpyxl") as writer:
            exported.to_excel(writer, index=False, sheet_name="검증")
            _apply_sims_excel_number_formats(writer, exported, "검증")
        from openpyxl import load_workbook

        sheet = load_workbook(BytesIO(data.getvalue()))["검증"]
        self.assertEqual(sheet["A2"].value, "00001")
        self.assertEqual(sheet["B2"].value, "예")
        self.assertEqual(sheet["C2"].value, -0.304705)
        self.assertIn("%", sheet["C2"].number_format)
        self.assertEqual(sheet["C2"].alignment.horizontal, "right")
        self.assertEqual(sheet["E2"].number_format, "#,##0;[Red]-#,##0")
        self.assertEqual(sheet["E3"].number_format, "#,##0;[Red]-#,##0")
        self.assertEqual(sheet["E4"].number_format, "#,##0;[Red]-#,##0")
        self.assertEqual(sheet['E4'].value, 12.25)  # Display rounding must not change the stored value.
        self.assertEqual(sheet["C3"].number_format, "0.00%;[Red]-0.00%")
        self.assertIsNone(sheet["C4"].value)

    def test_other_features_are_not_relabelled(self):
        source = pd.DataFrame({"base_demand_qty": [1]})
        self.assertIs(excel_projection(source), source)

    def test_staff_and_vendor_are_registered_not_representative(self):
        _, sources = staff_fixture()
        suppliers = sources["suppliers"].copy()
        suppliers.loc[0, "master_order_vendor_code"] = "REGISTERED"
        suppliers.loc[0, "recent_inbound_vendor_staff_name"] = "대표매입처 담당"
        suppliers.loc[0, "recent_inbound_vendor_staff_code"] = "OTHER"
        for params, expected in (
            ({"order_staff_nm": "신"}, ["00001"]),
            ({"order_staff_nm": "OTHER"}, []),
            ({"order_vendor_cd": "REGISTERED"}, ["00001"]),
            ({"order_vendor_cd": "V001"}, []),
            ({"major_vendor_cd": "V001"}, ["00001"]),
        ):
            self.assertEqual(
                filter_base_by_order_scope(sources["base"], suppliers, params)[
                    "제품코드"
                ].tolist(),
                expected,
            )


if __name__ == "__main__":
    with patch("pyodbc.connect", side_effect=AssertionError("DB-free")) as guard:
        result = unittest.TextTestRunner(verbosity=2).run(
            unittest.defaultTestLoader.loadTestsFromTestCase(FinalOrderingTests)
        )
        assert guard.call_count == 0
    sys.exit(0 if result.wasSuccessful() else 1)
