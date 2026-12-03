"""DB-free checks for exact small-table threshold and content rendering."""

import os
import unittest
from decimal import Decimal
from unittest.mock import patch

import pandas as pd
import pyarrow as pa

from app.ui.sims_table_display import (
    build_sims_table_display_config,
    resolve_sims_table_mode,
)


class ExactSmallTableContracts(unittest.TestCase):
    def setUp(self):
        self.meta = {
            "registered_erp_table": True,
            "semantic_styled_max_rows": 300,
            "exact_columns": ["금액"],
            "pinned_columns": ["거래처코드"],
        }
        self.frame = pd.DataFrame({
            "거래처코드": [f"{index:05d}" for index in range(15)],
            "금액": [Decimal(index) for index in range(15)],
            **{f"정보{index}": ["x"] * 15 for index in range(17)},
        })

    def test_chat_threshold_takes_precedence_for_exact_columns_only(self):
        for threshold, expected in ((100, "fast"), (2000, "small"),
                                    (20000, "small")):
            with self.subTest(threshold=threshold), patch.dict(os.environ, {
                "SIMS_CHAT_FAST_TABLE_CELL_THRESHOLD": str(threshold),
                "SIMS_FAST_TABLE_CELL_THRESHOLD": "1",
            }):
                exact = resolve_sims_table_mode(self.frame, meta=self.meta)
                self.assertEqual(exact["mode"], expected)
                self.assertEqual(exact["resolved_threshold"], threshold)
                self.assertEqual(exact["env_key"],
                                 "SIMS_CHAT_FAST_TABLE_CELL_THRESHOLD")
                other = resolve_sims_table_mode(self.frame, meta={
                    "registered_erp_table": True,
                    "semantic_styled_max_rows": 300,
                })
                self.assertEqual(other["mode"], "small")

    def test_fallback_panel_and_history_threshold(self):
        with patch.dict(os.environ, {"SIMS_FAST_TABLE_CELL_THRESHOLD": "200"}):
            with patch.dict(os.environ, {"SIMS_CHAT_FAST_TABLE_CELL_THRESHOLD": ""}):
                self.assertEqual(resolve_sims_table_mode(
                    self.frame, render_path="chat", meta=self.meta,
                )["mode"], "small")
            with patch.dict(os.environ, {"SIMS_CHAT_FAST_TABLE_CELL_THRESHOLD": "200"}):
                for path in ("chat", "history", "panel"):
                    with self.subTest(path=path):
                        self.assertEqual(resolve_sims_table_mode(
                            self.frame, render_path=path, meta=self.meta,
                        )["mode"], "fast")
            with patch.dict(os.environ, {}, clear=True):
                os.environ["SIMS_FAST_TABLE_CELL_THRESHOLD"] = "200"
                info = resolve_sims_table_mode(self.frame, meta=self.meta)
                self.assertEqual(info["env_key"], "SIMS_FAST_TABLE_CELL_THRESHOLD")
                self.assertEqual(info["mode"], "fast")

    def test_exact_display_keeps_code_and_decimal(self):
        frame = self.frame.copy()
        frame.loc[0, "금액"] = Decimal("123456789012345678")
        frame.loc[1, "금액"] = None
        frame.loc[2, "금액"] = Decimal("-5")
        view, config, _, _ = build_sims_table_display_config(frame, meta=self.meta)
        self.assertEqual(view.loc[0, "거래처코드"], "00000")
        self.assertEqual(view.loc[0, "금액"], "123,456,789,012,345,678")
        self.assertEqual(view.loc[1, "금액"], "")
        self.assertEqual(view.loc[2, "금액"], "-5")
        self.assertIn("금액", config)
        self.assertEqual(pa.Table.from_pandas(view).num_rows, 15)
        self.assertEqual(frame.loc[0, "금액"], Decimal("123456789012345678"))


if __name__ == "__main__":
    unittest.main()
