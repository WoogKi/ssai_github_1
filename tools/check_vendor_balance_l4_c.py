"""DB-free view, grouping, export and Arrow contracts for L4-C."""

import io
import sys
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pyarrow as pa
from streamlit.testing.v1 import AppTest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import vendor_balance as balance
from app.sims.meta import erp_table_feature_registry as registry
from app.ui.sims_table_display import normalize_display_df_for_streamlit, prepare_exact_table_cells


SCOPE = {"company_id": 3, "user_id": "tester", "epoch": "test"}


def row(code, book, actual, payment=0):
    amounts = {column: 0 for column in balance.ADDITIVE_COLUMNS}
    amounts.update(공급가액=100, 세액=10, 합계금액=110, 전문약금액=110,
                   입출금합계=payment, 현금=payment, 이월장부잔고=book,
                   이월실잔고=actual, 기간장부변동=110-payment,
                   기간실변동=110-payment,
                   기말장부잔고=None if book is None else book+110-payment,
                   기말실잔고=None if actual is None else actual+110-payment,
                   기말에누리잔고=None if book is None or actual is None else book-actual)
    return {"거래처코드": code, "거래처명": "표본 " + code,
            "담당자코드": "001", "담당자명": "테스트 담당자",
            "거래처구분": "sales", "거래처그룹명": "그룹", "거래처그룹코드": "G",
            "거래처종류명": "종류", "거래처종류코드": "K",
            "조회시작일": "20261101", "조회종료일": "20261130",
            "장부검증상태": "미검증" if book is None else "계산가능",
            "실검증상태": "미검증" if actual is None else "원천 추가대사 필요",
            "입출금코드별금액": {"01": payment}, "진단": (), **amounts}


class BalanceViewContracts(unittest.TestCase):
    def setUp(self):
        self.scope_patch = patch.object(balance.common, "query_scope", return_value=SCOPE)
        self.scope_patch.start()
        self.addCleanup(self.scope_patch.stop)
        self.params = balance.normalize("sales", {"date_from": "20261101",
                                                  "date_to": "20261130"},
                                        today=date(2026, 11, 30))

    def test_menu_registry_and_nlq_share_authorized_actions(self):
        for title, target in (("매출처 잔고내역서", "매출처"),
                              ("매입처 잔고내역서", "매입처")):
            feature, action = registry.get_action_spec(title)
            self.assertEqual(action.action, title)
            self.assertEqual(feature.required_permission, "IO_READ")
            self.assertTrue(feature.nlq_enabled)
            self.assertTrue(feature.result_analysis_enabled)
            self.assertIn(title, registry.menu_actions(
                business_group="장부관리", target=target))
            self.assertIn(target, registry.menu_targets(business_group="장부관리"))
            self.assertTrue(callable(registry.resolve_dotted_callable(action.view_function)))
            self.assertIn(title, [a.action for _, a in registry.iter_action_specs(nlq_only=True)])

    def test_io_read_denial_prevents_source_query(self):
        with patch.object(balance.common, "query_scope", side_effect=PermissionError("denied")), \
             patch.object(balance, "load") as read:
            with self.assertRaises(PermissionError):
                balance.get_sales_result({"date_from": "20261101", "date_to": "20261130"})
            read.assert_not_called()

    def test_export_excel_permission_is_required(self):
        source = pd.DataFrame([row("00001", 0, 0)], dtype=object)
        with patch.object(balance.common, "query_scope", side_effect=PermissionError("denied")) as scope:
            with self.assertRaises(PermissionError):
                balance.get_purchase_export_df(source=source)
            self.assertTrue(scope.call_args.kwargs["export"])
        with patch.object(balance.common, "query_scope", return_value=SCOPE) as scope:
            exported = balance.get_purchase_export_df(source=source)
            self.assertTrue(scope.call_args.kwargs["export"])
            self.assertEqual(exported.iloc[0]["거래처코드"], "00001")

    def test_month_current_end_and_zero_boundary(self):
        params = balance.normalize("sales", {"period_mode": "month",
                                             "month_from": "202610", "month_to": "202611"},
                                   today=date(2026, 11, 30))
        self.assertEqual((params["date_from"], params["date_to"]), ("20261001", "20261130"))
        params = balance.normalize("sales", {"period_mode": "month",
                                             "month_from": "202611", "month_to": "202611"},
                                   today=date(2026, 11, 15))
        self.assertEqual(params["date_to"], "20261115")

    def test_full_source_and_group_switch_require_no_sql(self):
        source = pd.DataFrame([row(f"{n:05d}", 1000, 900, 20) for n in range(301)], dtype=object)
        with patch.object(balance.common, "execute_bound_select", side_effect=AssertionError("unexpected SQL")):
            detail = balance.build_view_result("sales", source, self.params,
                                               expected_scope=SCOPE, room_id="room")
            grouped = balance.build_view_result("sales", source, self.params,
                                                dimension="담당자별", view_mode="전체 상세",
                                                expected_scope=SCOPE, room_id="room")
        self.assertEqual((len(detail["df"]), len(detail["df_display"])), (301, 300))
        self.assertEqual(detail["meta"]["row_count_total"], 301)
        self.assertEqual(detail["meta"]["balance_summary"]["기말 장부잔고"], 301*1090)
        self.assertEqual((len(grouped["df"]), grouped["df"].iloc[0]["거래처수"]), (1, 301))
        self.assertEqual(grouped["df"].iloc[0]["기말장부잔고"], 301*1090)
        self.assertEqual(grouped["df"].iloc[0]["집계명"], "테스트 담당자")
        self.assertEqual(detail["df"].iloc[0]["거래처구분"], "매출")
        self.assertEqual(source.iloc[0]["입출금코드별금액"], {"01": 20})
        from app.ui.chat_middleware import _resolve_payload_full_download_source
        download = _resolve_payload_full_download_source(
            detail, detail["meta"], display_df=detail["df_display"])
        self.assertEqual(len(download["df"]), 301)

    def test_unverified_is_neither_zero_nor_positive(self):
        source = pd.DataFrame([row("00001", -110, -110), row("00002", 0, 0),
                               row("00003", None, None)], dtype=object)
        self.assertEqual(len(balance.select_balance_rows(source, "장부", "잔고 없음")), 1)
        self.assertEqual(len(balance.select_balance_rows(source, "장부", "양수")), 1)
        result = balance.build_view_result("sales", source, self.params, expected_scope=SCOPE)
        self.assertIsNone(result["meta"]["balance_summary"]["기말 장부잔고"])
        self.assertIn("미검증 1개", result["meta"]["summary_md"])

    def test_purchase_labels_empty_and_scope_denial(self):
        params = balance.normalize("purchase", {"date_from": "20261101", "date_to": "20261130"},
                                   today=date(2026, 11, 30))
        source = pd.DataFrame([row("00001", 0, 0)], dtype=object)
        result = balance.build_view_result("purchase", source, params, expected_scope=SCOPE)
        self.assertIn("매입금액", result["df"].columns)
        self.assertIn("출금합계", result["df"].columns)
        empty = balance.build_view_result("purchase", source.iloc[:0], params,
                                          expected_scope=SCOPE)
        self.assertEqual(empty["meta"]["result_status"], "no_data")
        with patch.object(balance.common, "query_scope", side_effect=PermissionError("scope changed")):
            with self.assertRaises(PermissionError):
                balance.build_view_result("purchase", source, params, expected_scope=SCOPE)

    def test_business_column_order_in_all_views_and_excel(self):
        source = pd.DataFrame([row("00001", 10, 9)], dtype=object)
        for side in ("sales", "purchase"):
            params = balance.normalize(side, {"date_from": "20261101", "date_to": "20261130"},
                                       today=date(2026, 11, 30))
            for mode in balance.VIEW_MODES:
                for dimension in ("거래처별", "담당자별"):
                    result = balance.build_view_result(side, source, params,
                                                       view_mode=mode, dimension=dimension,
                                                       expected_scope=SCOPE)
                    columns = list(result["df_display"])
                    self.assertEqual(columns.index("이월장부잔고"),
                                     columns.index("거래처명") + 1 if dimension == "거래처별"
                                     else columns.index("거래처수") + 1)
                    self.assertLess(columns.index("기말에누리잔고"),
                                    columns.index("장부검증상태"))
                    self.assertEqual(list(result["df"]),
                                     balance._view_columns(result["df"], side, "전체 상세", dimension))

    def test_product_lookup_after_source_and_existing_small_table_threshold(self):
        sql = balance.source_select("sales", self.params, ("00001",), 100)["items"][0]
        self.assertNotIn("JOIN dbo.Rddbc040", sql)
        self.assertIn("FROM dbo.Rddbc040", balance.product_select(("P01",), 100)[0])
        from app.ui.sims_table_display import resolve_sims_table_mode
        source = pd.DataFrame([row("00001", 10, 9)], dtype=object)
        result = balance.build_view_result("sales", source, self.params,
                                           expected_scope=SCOPE)
        self.assertEqual(resolve_sims_table_mode(result["df_display"],
                                                 meta=result["meta"])["mode"], "small")

    def test_arrow_and_excel_preserve_values(self):
        source = pd.DataFrame([row("00001", 10**16, 10**16-1, -3)], dtype=object)
        result = balance.build_view_result("sales", source, self.params,
                                           view_mode="전체 상세", expected_scope=SCOPE)
        shown = prepare_exact_table_cells(result["df_display"], result["meta"])
        shown = normalize_display_df_for_streamlit(shown, meta=result["meta"])
        self.assertEqual(pa.Table.from_pandas(shown).num_rows, 1)
        from app.ui.chat_middleware import _sanitize_dataframe_for_excel

        export = _sanitize_dataframe_for_excel(prepare_exact_table_cells(result["df"], result["meta"]))
        for column in result["meta"]["exact_columns"]:
            if column in export:
                export[column] = pd.Series(
                    [None if pd.isna(value) else str(int(value)) if abs(int(value)) >= 10**15 else int(value)
                     for value in export[column]], index=export.index, dtype=object)
        buffer = io.BytesIO()
        export.to_excel(buffer, index=False)
        buffer.seek(0)
        exported = pd.read_excel(buffer, dtype={"거래처코드": str})
        self.assertEqual(exported.iloc[0]["거래처코드"], "00001")
        self.assertEqual(int(exported.iloc[0]["기말장부잔고"]), 10**16+113)

    def test_form_query_once_then_display_switch_reuses_source(self):
        source = pd.DataFrame([row("00001", 100, 90), row("00002", 200, 180)], dtype=object)

        def app():
            import streamlit as st
            from app.sims.views.vendor_balance_views import view_sales
            st.session_state["current_room"] = "room"
            result = view_sales()
            st.session_state["test_result"] = result

        from app.sims.views import vendor_balance_views as view
        with patch.object(view, "_code_options", side_effect=lambda group, scope: {"G": "그룹"} if group == "0019" else {"K": "종류"}), \
             patch.object(view, "_staff_options", return_value={"001": "테스트 담당자"}), \
             patch.object(balance, "load", return_value=(source, {"vendor_count": 2})) as read, \
             patch("app.ui.chat_middleware.replace_sims_table_display") as replace:
            at = AppTest.from_function(app).run()
            self.assertFalse(at.exception)
            next(item for item in at.button if item.label == "조회").click().run()
            self.assertFalse(at.exception)
            self.assertEqual(read.call_count, 1)
            self.assertEqual(at.session_state["test_result"]["meta"]["row_count_total"], 2)
            next(item for item in at.selectbox if item.label == "집계 단위").set_value("담당자별").run()
            self.assertEqual(read.call_count, 1)
            next(item for item in at.button if item.label == "표시 적용").click().run()
            self.assertFalse(at.exception)
            self.assertEqual(read.call_count, 1)
            self.assertEqual(replace.call_args.args[0]["meta"]["row_count_total"], 1)

    def test_master_selection_uses_codes_and_book_balance_condition(self):
        source = pd.DataFrame([row("00001", 10, 9)], dtype=object)

        def app():
            import streamlit as st
            from app.sims.views.vendor_balance_views import view_purchase
            st.session_state["current_room"] = "room"
            st.session_state["result"] = view_purchase()

        from app.sims.views import vendor_balance_views as view
        with patch.object(view, "_code_options", side_effect=lambda group, scope: {"G": "그룹"} if group == "0019" else {"K": "종류"}), \
             patch.object(view, "_staff_options", return_value={"001": "현재 담당자"}), \
             patch.object(balance, "load", return_value=(source, {})) as read:
            at = AppTest.from_function(app).run()
            self.assertFalse(at.exception)
            self.assertEqual(len(at.radio), 1)
            next(item for item in at.multiselect if item.label == "현재 담당자").set_value(["001"]).run()
            next(item for item in at.multiselect if item.label == "거래처그룹").set_value(["G"]).run()
            next(item for item in at.multiselect if item.label == "거래처종류").set_value(["K"]).run()
            next(item for item in at.button if item.label == "조회").click().run()
            self.assertFalse(at.exception)
            raw = read.call_args.args[1]
            self.assertEqual(raw["balance_basis"], "장부")
            self.assertEqual(raw["filters"]["staff_codes"], ("001",))
            self.assertEqual(raw["filters"]["vendor_group"], ("G",))
            self.assertEqual(raw["filters"]["vendor_kind"], ("K",))

    def test_common_table_renderer_accepts_balance_display(self):
        from app.ui.sims_table_display import build_sims_table_display_config

        source = pd.DataFrame([row("00001", None, 0), row("00002", 10**16, 0)], dtype=object)
        result = balance.build_view_result("sales", source, self.params,
                                           view_mode="전체 상세", expected_scope=SCOPE)
        shown, _, _, _ = build_sims_table_display_config(
            result["df_display"], action_name=result["action"], meta=result["meta"])
        self.assertEqual(pa.Table.from_pandas(shown).num_rows, 2)

        def app(frame):
            import streamlit as st
            from app.ui.sims_table_display import compose_sims_semantic_styler
            st.dataframe(compose_sims_semantic_styler(frame, band_size=5))

        at = AppTest.from_function(app, args=(shown,)).run()
        self.assertFalse(at.exception)
        self.assertEqual(len(at.dataframe[0].value), 2)


if __name__ == "__main__":
    unittest.main()
