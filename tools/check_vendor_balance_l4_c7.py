"""C7 DB-free contracts for display forms, export provenance and timing."""

import unittest
from io import BytesIO
from datetime import date, datetime
from time import monotonic
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
from openpyxl import load_workbook
from streamlit.testing.v1 import AppTest

from app.services import vendor_balance as balance
from app.sims.views import vendor_balance_views as view
from app.ui import chat_middleware as chat
from tools.check_vendor_balance_l4_c import SCOPE, row


class BalanceC7Contracts(unittest.TestCase):
    def setUp(self):
        self.params = balance.normalize("sales", {"date_from": "20261101",
                                                  "date_to": "20261130"},
                                        today=date(2026, 11, 30))

    def test_display_form_changes_only_on_apply(self):
        def screen():
            import streamlit as st

            from app.sims.views import vendor_balance_views as current_view

            st.session_state.setdefault("current_room", "room")
            st.session_state["result"] = current_view.view_sales()

        source = pd.DataFrame([row("00001", 100, 90), row("00002", 200, 180)], dtype=object)
        room = {"id": "room", "messages": [], "history": []}
        with (patch.object(balance.common, "query_scope", return_value=SCOPE),
              patch.object(balance.common, "allow_result", return_value=True),
              patch.object(view, "_code_options", return_value={}),
              patch.object(view, "_staff_options", return_value={}),
              patch.object(balance, "load", return_value=(source, {})) as read,
              patch.object(chat, "_get_current_room_from_session", return_value=room),
              patch.object(chat, "_chat_payload_matches_current_company", return_value=True),
              patch.object(chat, "_stash_sims_export_provenance"),
              patch.object(chat, "wssz")):
            at = AppTest.from_function(screen).run()
            next(b for b in at.button if b.label == "조회").click().run()
            first = at.session_state["result"]
            self.assertEqual(first["meta"]["row_count_total"], 2)
            room["messages"].append({"id": "card", "action": "매출처 잔고내역서",
                                     "meta": {"table_key": "balance_key", "query_scope": SCOPE,
                                              "balance_query_id": first["meta"]["balance_query_id"]}})
            next(s for s in at.selectbox if s.label == "집계 단위").set_value("담당자별").run()
            self.assertEqual(room["messages"][0]["meta"].get("row_count_total"), None)
            self.assertEqual(read.call_count, 1)
            next(b for b in at.button if b.label == "표시 적용").click().run()
            self.assertEqual(room["messages"][0]["meta"]["row_count_total"], 1)
            self.assertEqual(len(room["messages"]), 1)
            self.assertEqual(read.call_count, 1)

    def test_in_place_aggregate_export_provenance_is_current(self):
        source_rows = []
        for number in range(31):
            record = row(f"{number:05d}", number * 100, number * 90)
            record["담당자코드"] = f"{number % 9:03d}"
            source_rows.append(record)
        source = pd.DataFrame(source_rows, dtype=object)
        room_item = {"id": "card", "seq": 1, "action": "매출처 잔고내역서",
                     "meta": {"balance_query_id": "query", "table_key": "key",
                              "query_scope": SCOPE, "download_column_count": 37,
                              "download_row_count": 31}}
        room = {"id": "room", "messages": [room_item], "history": [dict(room_item)]}
        state = {"current_room": "room", "sims_export_tables": {},
                 "__sims_export_tables_by_key": {},
                 "__sims_download_bytes::cached_card_1": {"old": True}}
        with (patch.object(chat, "st", SimpleNamespace(session_state=state)),
              patch.object(chat, "_get_current_room_from_session", return_value=room),
              patch.object(chat, "_chat_payload_matches_current_company", return_value=True),
              patch.object(chat, "_chat_runtime_log_context", return_value={
                  "user_id": "tester", "company_id": 3, "room_id": "room"}),
              patch.object(chat, "wssz", return_value={"ok": True}),
              patch.object(balance.common, "query_scope", return_value=SCOPE),
              patch.object(balance.common, "allow_result", return_value=True),
              patch.object(balance.common, "execute_bound_select", side_effect=AssertionError("SQL"))):
            for dimension, count in (("거래처별", 31), ("담당자별", 9),
                                     ("전체", 1), ("거래처별", 31)):
                result = balance.build_view_result("sales", source, self.params,
                                                   dimension=dimension, expected_scope=SCOPE,
                                                   room_id="room")
                result["meta"]["balance_query_id"] = "query"
                chat.replace_sims_table_display(result, "매출처 잔고내역서",
                                                query_id="query", room_id="room")
                meta = room_item["meta"]
                self.assertEqual(meta["download_column_count"], result["df"].shape[1])
                self.assertEqual(meta["download_row_count"], count)
                self.assertEqual(len(state["sims_export_tables"]["key"]), count)
                resolved = chat._resolve_payload_full_download_source(
                    room_item, meta, display_df=state["sims_tables"]["key"])
                self.assertEqual(resolved["source_status"], "complete_display")
                self.assertEqual(len(resolved["df"]), count)
                excel = BytesIO()
                with pd.ExcelWriter(excel, engine="openpyxl") as writer:
                    chat._sanitize_dataframe_for_excel(resolved["df"]).to_excel(
                        writer, index=False, sheet_name="SIMS")
                excel.seek(0)
                self.assertEqual(load_workbook(excel, read_only=True).active.max_row - 1, count)
                self.assertEqual(len(room["messages"]), 1)
            self.assertNotIn("__sims_download_bytes::cached_card_1", state)

    def test_common_response_timing_is_persisted_once(self):
        payload = {"meta": {"panel_request_timing": True,
                            "request_started_at": datetime.now().isoformat(timespec="seconds"),
                            "request_started_monotonic": monotonic() - 2,
                            "query_summary": "거래처 31개 / 결과 9행"}}
        chat._attach_sims_response_timing(payload, {})
        self.assertGreaterEqual(payload["meta"]["elapsed_ms"], 2000)
        self.assertNotIn("request_started_monotonic", payload["meta"])
        prior = dict(payload["meta"])
        chat._attach_sims_response_timing(payload, {})
        self.assertEqual(payload["meta"], prior)
        header = chat._build_sims_result_header_view(
            {"action": "매출처 잔고내역서"}, payload["meta"])
        self.assertIn("소요시간", header["line2"])


if __name__ == "__main__":
    unittest.main()
