"""DB-free C5 contracts for effective vendors and in-place display changes."""

import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
from streamlit.testing.v1 import AppTest

from app.services import vendor_balance as balance
from app.sims.views import vendor_balance_views as view
from app.ui import chat_middleware as chat
from tools.check_vendor_balance_l4_c import SCOPE, row


def zero_row(code):
    result = row(code, 0, 0)
    result.update({name: 0 for name in balance.ADDITIVE_COLUMNS})
    return result


class BalanceC5Contracts(unittest.TestCase):
    def setUp(self):
        self.params = balance.normalize("sales", {"date_from": "20261101",
                                                  "date_to": "20261130"},
                                        today=date(2026, 11, 30))

    def test_multiselect_normalization_and_sql_and_or(self):
        raw = {"filters": {"staff_codes": ("001", "002"),
                           "vendor_group": ("A", "B"),
                           "vendor_kind": ("K", "L")}}
        params = balance.normalize("sales", raw)
        sql, binds = balance.vendor_select("sales", params, 100)
        self.assertIn("Rd03_Sales_Man IN (?,?)", sql)
        self.assertIn("Rd03_Ven_Group)) IN (?,?)", sql)
        self.assertIn("Rd03_Ven_Kind)) IN (?,?)", sql)
        self.assertEqual(binds, ("A", "B", "K", "L", "001", "002"))
        self.assertEqual(balance.normalize("sales", {"filters": {"vendor_group": []}})["filters"], {})

    def test_only_verified_all_zero_rows_are_excluded(self):
        none = zero_row("00002")
        none["세액"] = None
        invalid = zero_row("00003")
        invalid["장부검증상태"] = "미검증"
        closing_zero = row("00004", -110, -110)
        actual_only = zero_row("00005")
        actual_only["기말실잔고"] = -1
        code_activity = zero_row("00006")
        code_activity["입출금코드별금액"] = {"01": 100, "02": -100}
        diagnosed = zero_row("00007")
        diagnosed["진단"] = ("원천 차이",)
        source = pd.DataFrame([zero_row("00001"), none, invalid, closing_zero,
                               actual_only, code_activity, diagnosed], dtype=object)
        kept = balance.select_effective_vendors(source)
        self.assertEqual(kept["거래처코드"].tolist(),
                         ["00002", "00003", "00004", "00005", "00006", "00007"])
        with patch.object(balance.common, "query_scope", return_value=SCOPE):
            detail = balance.build_view_result("sales", source, self.params,
                                               expected_scope=SCOPE, room_id="room")
            grouped = balance.build_view_result("sales", source, self.params,
                                                dimension="담당자별", expected_scope=SCOPE,
                                                room_id="room")
        self.assertEqual(detail["meta"]["balance_zero_excluded"], 1)
        self.assertEqual(detail["meta"]["balance_effective_count"], 6)
        self.assertEqual(grouped["df"].iloc[0]["거래처수"], 6)
        self.assertEqual(len(source), 7)

    def test_query_form_clears_multiselects_without_reset_or_intermediate_sql(self):
        def screen():
            import streamlit as st
            from app.sims.views import vendor_balance_views as balance_view
            st.session_state.setdefault("current_room", "room")
            st.session_state["result"] = balance_view.view_sales()

        source = pd.DataFrame([row("00001", 100, 90)], dtype=object)
        with patch.object(balance.common, "query_scope", return_value=SCOPE), \
             patch.object(view, "_code_options", side_effect=lambda group, scope:
                          {"G": "그룹"} if group == "0019" else {"K": "종류"}), \
             patch.object(view, "_staff_options", return_value={"001": "담당자"}), \
             patch.object(balance, "load", return_value=(source, {})) as read:
            at = AppTest.from_function(screen).run()
            self.assertFalse(at.exception)
            for label, value in (("현재 담당자", ["001"]),
                                 ("거래처그룹", ["G"]), ("거래처종류", ["K"])):
                next(item for item in at.multiselect if item.label == label).set_value(value).run()
            self.assertEqual(read.call_count, 0)
            next(item for item in at.button if item.label == "조회").click().run()
            self.assertEqual(read.call_count, 1)
            self.assertEqual(set(read.call_args.args[1]["filters"]),
                             {"vendor_cd", "vendor_name", "vendor_scope", "staff_codes",
                              "vendor_group", "vendor_kind"})
            for label in ("현재 담당자", "거래처그룹", "거래처종류"):
                next(item for item in at.multiselect if item.label == label).set_value([]).run()
            next(item for item in at.button if item.label == "조회").click().run()
            self.assertEqual(read.call_count, 2)
            self.assertEqual(balance.normalize("sales", read.call_args.args[1])["filters"], {})

    def test_display_replaces_exact_card_without_new_message_or_sql(self):
        source = pd.DataFrame([row("00001", 100, 90)], dtype=object)
        with patch.object(balance.common, "query_scope", return_value=SCOPE):
            result = balance.build_view_result("sales", source, self.params,
                                               expected_scope=SCOPE, room_id="room")
        result["meta"]["balance_query_id"] = "current"
        old = {"id": "old", "action": "매출처 잔고내역서",
               "meta": {"balance_query_id": "prior", "table_key": "old_key"}}
        target = {"id": "new", "action": "매출처 잔고내역서",
                  "meta": {"balance_query_id": "current", "table_key": "new_key",
                           "query_scope": SCOPE}}
        room = {"id": "room", "messages": [old, target],
                "history": [dict(old), dict(target)]}
        state = {"current_room": "room"}
        with patch.object(chat, "st", SimpleNamespace(session_state=state)), \
             patch.object(chat, "_get_current_room_from_session", return_value=room), \
             patch.object(chat, "_chat_payload_matches_current_company", return_value=True), \
             patch.object(chat, "_stash_sims_export_provenance"), \
             patch.object(chat, "wssz"), \
             patch.object(balance.common, "query_scope", return_value=SCOPE), \
             patch.object(balance.common, "allow_result", return_value=True), \
             patch.object(balance.common, "execute_bound_select", side_effect=AssertionError("SQL")):
            chat.replace_sims_table_display(result, "매출처 잔고내역서",
                                            query_id="current", room_id="room")
        self.assertEqual(len(room["messages"]), 2)
        self.assertEqual(room["messages"][0], old)
        self.assertEqual(room["messages"][1]["meta"]["row_count_total"], 1)
        self.assertEqual(state["sims_export_tables"]["new_key"].iloc[0]["거래처코드"], "00001")
        self.assertTrue(state["__sims_panel_inplace_display_update"])

    def test_display_rejection_keeps_existing_card_and_tables(self):
        source = pd.DataFrame([row("00001", 100, 90)], dtype=object)
        with patch.object(balance.common, "query_scope", return_value=SCOPE):
            result = balance.build_view_result("sales", source, self.params,
                                               expected_scope=SCOPE, room_id="room")
        target = {"id": "target", "action": "매출처 잔고내역서",
                  "meta": {"balance_query_id": "current", "table_key": "key",
                           "query_scope": SCOPE}}
        room = {"id": "room", "messages": [target]}
        state = {"current_room": "room", "sims_tables": {"key": "prior"}}
        with patch.object(chat, "st", SimpleNamespace(session_state=state)), \
             patch.object(chat, "_get_current_room_from_session", return_value=room), \
             patch.object(chat, "_chat_payload_matches_current_company", return_value=True), \
             patch.object(chat, "wssz", return_value=None), \
             patch.object(balance.common, "query_scope", return_value=SCOPE), \
             patch.object(balance.common, "allow_result", return_value=True):
            with self.assertRaises(PermissionError):
                chat.replace_sims_table_display(result, "매출처 잔고내역서",
                                                query_id="current", room_id="room")
        self.assertEqual(room["messages"], [target])
        self.assertEqual(state["sims_tables"]["key"], "prior")
        self.assertNotIn("__sims_panel_inplace_display_update", state)

    def test_screen_display_apply_uses_current_source_and_existing_card(self):
        def screen():
            import streamlit as st
            from app.sims.views import vendor_balance_views as balance_view
            st.session_state.setdefault("current_room", "room")
            st.session_state["result"] = balance_view.view_sales()

        source = pd.DataFrame([row("00001", 100, 90), row("00002", 200, 180)], dtype=object)
        room = {"id": "room", "messages": [], "history": []}
        with patch.object(balance.common, "query_scope", return_value=SCOPE), \
             patch.object(balance.common, "allow_result", return_value=True), \
             patch.object(view, "_code_options", return_value={}), \
             patch.object(view, "_staff_options", return_value={}), \
             patch.object(balance, "load", return_value=(source, {})) as read, \
             patch.object(chat, "_get_current_room_from_session", return_value=room), \
             patch.object(chat, "_chat_payload_matches_current_company", return_value=True), \
             patch.object(chat, "_stash_sims_export_provenance"), \
             patch.object(chat, "wssz"):
            at = AppTest.from_function(screen).run()
            next(item for item in at.button if item.label == "조회").click().run()
            query_id = at.session_state["result"]["meta"]["balance_query_id"]
            room["messages"].append({"id": "target", "action": "매출처 잔고내역서",
                                     "meta": {"table_key": "target_key", "query_scope": SCOPE,
                                              "balance_query_id": query_id}})
            next(item for item in at.selectbox if item.label == "집계 단위").set_value("담당자별").run()
            next(item for item in at.button if item.label == "표시 적용").click().run()
            self.assertFalse(at.exception)
            self.assertEqual(read.call_count, 1)
            self.assertEqual(len(room["messages"]), 1)
            self.assertEqual(room["messages"][0]["meta"]["row_count_total"], 1)
            self.assertEqual(room["messages"][0]["meta"]["display_source_call_count"], 0)


if __name__ == "__main__":
    unittest.main()
