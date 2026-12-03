"""DB-free contracts for common Styler reuse by exact ERP small tables."""

import unittest
from decimal import Decimal

import pandas as pd
import pyarrow as pa

from app.sims.views.rddbc_io_shared import _build_io_display_styler
from app.ui.sims_table_display import build_sims_table_display_config


class CommonExactStylerContracts(unittest.TestCase):
    def test_exact_values_and_common_semantic_styles(self):
        source = pd.DataFrame({
            "거래처코드": ["00001", "00002", "00003"],
            "거래처명": ["A", "B", "C"],
            "기말장부잔고": [Decimal("-123456789012345678"), Decimal(0), None],
        })
        meta = {"exact_columns": ["기말장부잔고"],
                "pinned_columns": ["거래처코드", "거래처명"]}
        view, config, _, _ = build_sims_table_display_config(source, meta=meta)
        styled = _build_io_display_styler(
            view, add_row_no=False, prepared_exact_columns={"기말장부잔고"},
        )
        html = styled.to_html()
        self.assertIn("color: #d92d20", html)
        self.assertIn("text-align: right", html)
        self.assertIn("text-align: center", html)
        self.assertEqual(view["기말장부잔고"].tolist(),
                         ["-123,456,789,012,345,678", "0", ""])
        self.assertEqual(view["거래처코드"].tolist(), ["00001", "00002", "00003"])
        self.assertEqual(pa.Table.from_pandas(view).num_rows, 3)
        self.assertEqual(source.loc[0, "기말장부잔고"], Decimal("-123456789012345678"))
        self.assertIn("기말장부잔고", config)

    def test_normal_io_styler_contract_unchanged(self):
        frame = pd.DataFrame({"거래처코드": ["00001"], "금액": [-123]})
        styled = _build_io_display_styler(frame, add_row_no=False)
        self.assertIn("color: #d92d20", styled.to_html())
        self.assertEqual(styled.data.loc[0, "거래처코드"], "00001")


if __name__ == "__main__":
    unittest.main()
