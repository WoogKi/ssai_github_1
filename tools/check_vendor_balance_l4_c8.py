"""DB-free small-table rendering contracts for exact ERP balance results."""

import unittest
from datetime import date
from unittest.mock import patch

import pandas as pd
import pyarrow as pa
from streamlit.testing.v1 import AppTest

from app.services import vendor_balance as balance
from app.ui import chat_middleware as chat
from app.ui.sims_table_display import (
    build_sims_table_display_config,
    resolve_sims_table_mode,
)
from tools.check_vendor_balance_l4_c import SCOPE, row


class BalanceSmallTableContracts(unittest.TestCase):
    def setUp(self):
        self.params = balance.normalize("sales", {"date_from": "20261101",
                                                  "date_to": "20261130"},
                                        today=date(2026, 11, 30))

    def _result(self, size, dimension="거래처별"):
        records = []
        for number in range(1, size + 1):
            record = row(f"{number:05d}", number * 100, number * 90)
            record["담당자코드"] = f"{number % 9:03d}"
            records.append(record)
        source = pd.DataFrame(records, dtype=object)
        with patch.object(balance.common, "query_scope", return_value=SCOPE):
            return balance.build_view_result("sales", source, self.params,
                                             dimension=dimension, expected_scope=SCOPE)

    def test_common_mode_uses_display_not_export_columns(self):
        result = self._result(15)
        shown = result["df_display"]
        self.assertEqual(shown.shape, (15, 19))
        self.assertEqual(result["df"].shape, (15, 37))
        info = resolve_sims_table_mode(shown, action=result["action"],
                                       render_path="chat", meta=result["meta"])
        self.assertEqual((info["mode"], info["reason"]),
                         ("small", "registered_erp_semantic_rows"))
        view, config, _, height = build_sims_table_display_config(
            shown, action_name=result["action"], meta=result["meta"], max_height=640)
        self.assertEqual((len(view), len(config), height), (15, 20, 554))
        self.assertEqual(view.iloc[0]["거래처코드"], "00001")
        self.assertEqual(pa.Table.from_pandas(view).num_rows, 15)

    def test_aggregate_modes_and_fast_boundary(self):
        for dimension, count in (("담당자별", 9), ("전체", 1)):
            result = self._result(9, dimension)
            self.assertEqual(len(result["df_display"]), count)
            self.assertEqual(resolve_sims_table_mode(
                result["df_display"], meta=result["meta"])["mode"], "small")
        meta = {"registered_erp_table": True, "semantic_styled_max_rows": 300}
        self.assertEqual(resolve_sims_table_mode(pd.DataFrame(index=range(300),
                         columns=range(37)), meta=meta)["mode"], "small")
        self.assertEqual(resolve_sims_table_mode(pd.DataFrame(index=range(301),
                         columns=range(37)), meta=meta)["mode"], "fast")

    def test_chat_renderer_and_history_keep_small_path(self):
        def screen(item, render_path):
            import streamlit as st
            from app.ui import chat_middleware as current_chat

            st.session_state["__sims_table_render_path"] = render_path
            current_chat._render_chat_item_body(item)

        for dimension, count in (("거래처별", 15),
                                 ("담당자별", 9), ("전체", 1)):
            result = self._result(15, dimension)
            item = {"id": "balance-card", "seq": 1, "type": "table", "title": result["title"],
                    "action": result["action"], "meta": result["meta"],
                    "data": result["df_display"]}
            for render_path in ("chat", "history"):
                with (
                    self.subTest(dimension=dimension, render_path=render_path),
                    patch.object(chat, "_should_full_render_sims_table", return_value=True),
                    patch.object(chat, "_should_render_sims_message_once", return_value=True),
                    patch.object(chat, "_resolve_payload_full_download_source", return_value={
                        "df": result["df"], "source_status": "complete_display",
                        "source_name": "fixture", "source_rows": count}),
                    patch("app.services.erp_table_query_service.allow_result", return_value=True),
                    patch.object(chat.st, "download_button", return_value=False),
                    patch.object(chat.st, "dataframe", wraps=chat.st.dataframe) as rendered,
                ):
                    at = AppTest.from_function(screen, args=(item, render_path)).run()
                    self.assertFalse(at.exception)
                    self.assertTrue(any(len(table.value) == count for table in at.dataframe))
                    # D1 policy: long small tables use the existing 520px viewport.
                    self.assertTrue(any(call.kwargs.get("height") == (520 if count >= 15 else "content")
                                        for call in rendered.call_args_list))


if __name__ == "__main__":
    unittest.main()
