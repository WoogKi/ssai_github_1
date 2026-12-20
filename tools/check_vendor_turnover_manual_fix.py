"""L5 manual-test regressions through shared chat, rendering and analysis paths."""
import csv
import json
from decimal import Decimal
from io import BytesIO, StringIO
from unittest import TestCase
from unittest.mock import patch

import pandas as pd
import pyarrow as pa
from openpyxl import load_workbook

from app.services import vendor_turnover_report as report
from app.services import vendor_turnover_nlq as nlq
from app.ui import chat_middleware as chat
from app.ui import sims_table_display as display
from app.sims.views.rddbc_io_shared import _build_io_display_styler
from tools.check_vendor_turnover_l5_def import TurnoverReport
from tools import check_payment_chat_runtime as runtime_tools


class ManualFix(TestCase):
    setUp = TurnoverReport.setUp
    detail = TurnoverReport.detail
    result = TurnoverReport.result

    def test_dimension_grammar_variants(self):
        for text in ("거래처별 회전일 조회", "거래처별 회전일로 조회", "현재표 거래처별 회전일 조회"):
            self.assertEqual(nlq.display_request(text), {"dimension": "거래처별"})
        for text in ("매입처 회전일보고서", "거래처 목록 조회", "10월 매출처 회전일"):
            self.assertIsNone(nlq.display_request(text), text)

    def test_main_route_restore_and_previous_reference_both_sides(self):
        rt = runtime_tools.Runtime()
        rt.setUp()
        self.addCleanup(rt.doCleanups)
        scope = report.common.query_scope("IO_READ")
        for side, label in (("sales", "매출처"), ("purchase", "매입처")):
            def service(params, **kwargs):
                return report.build_result(side, self.detail(), params, scope, str(rt.h.room["id"]))
            with patch.object(report, f"get_{side}_result", side_effect=service) as source, \
                    patch.object(report.common, "allow_result", return_value=True):
                rt.submit(f"2026년 10월 31일 기준 {label} 회전일보고서 보여줘")
                original = rt.h.room["messages"][-1]
                previous = original
                for text, rows in (("현재표 거래처종류별 집계", 1), ("거래처별 회전일 조회", 2),
                                   ("현재표 담당자별 집계", 1), ("거래처별 회전일로 조회", 2),
                                   ("현재표 거래처별 회전일 조회", 2)):
                    rt.submit(text)
                    last = rt.h.room["messages"][-1]
                    meta = last["meta"]
                    self.assertEqual(last["action"], report.TITLES[side+"_turnover"])
                    self.assertEqual(meta["row_count_total"], rows, str(last))
                    self.assertEqual(meta["source_call_count"], 0)
                    self.assertFalse(rt.h.state["__queue_ai"])
                    self.assertEqual(source.call_count, 1)
                    self.assertEqual(meta["balance_reference_key"], previous["meta"]["table_key"])
                    rt.h.state.update(__ui_rerun_reason_current="current_table_followup", __sims_table_render_path="history")
                    self.assertTrue(chat._should_full_render_sims_table(previous, previous["meta"]))
                    force = chat._old_sims_table_force_key(previous, previous["meta"])
                    rt.h.state[force] = False
                    self.assertFalse(chat._should_full_render_sims_table(previous, previous["meta"]))
                    rt.h.state.pop(force)
                    self.assertEqual(rt.h.state["__sims_export_table_provenance_by_key"]
                                     [original["meta"]["table_key"]]["rows"], 2)
                    current_key = rt.h.state["__sims_current_table_source_key"]
                    from app.ui.current_table_followups.action_dispatcher import select_current_table_analysis_context
                    cached, _, reason = select_current_table_analysis_context(rt.h.state)
                    self.assertEqual(reason, "")
                    self.assertEqual(cached["table_key"], current_key)
                    self.assertEqual(cached["whole_table_facts"]["row_count"], rows)
                    previous = last

    def display_fixture(self):
        return pd.DataFrame({"거래처코드": ["00001", "00002", "00003", "00004"],
            "실회전일": [Decimal("63.248549999999999999999"), Decimal(0), None, Decimal("-1.239")],
            "총잔고": [Decimal("123456789012345678"), 0, None, -1],
            "실회전일(정밀값)": ["63.248549999999999999999", "0", "", "-1.239"]}, dtype=object)

    def test_shared_small_fast_display_arrow_and_precision(self):
        frame = self.display_fixture()
        original = frame.copy(deep=True)
        meta = {"exact_columns": ["총잔고"]}
        for copies in (1, 150):
            source = pd.concat([frame]*copies, ignore_index=True)
            before = source.copy(deep=True)
            with patch.dict("os.environ", {"SIMS_CHAT_FAST_TABLE_CELL_THRESHOLD": "2000"}):
                mode = display.resolve_sims_table_mode(source, render_path="chat", meta=meta)["mode"]
            self.assertEqual(mode, "small" if copies == 1 else "fast")
            if mode == "small":
                view, config, _, _ = display.build_sims_table_display_config(source, meta=meta)
                styled = _build_io_display_styler(view, add_row_no=False, prepared_exact_columns={"총잔고", "실회전일"})
            else:
                with patch.object(display.st, "dataframe") as show:
                    view = display.render_sims_table(source, meta=meta)
                styled = show.call_args.args[0]
                config = show.call_args.kwargs["column_config"]
                self.assertEqual(show.call_args.kwargs["placeholder"], "")
            cfg = config["실회전일"]
            self.assertEqual(cfg["alignment"], "right")
            self.assertEqual(cfg["type_config"]["type"], "number")
            self.assertEqual(cfg["type_config"]["format"], "%,.2f")
            self.assertIsNone(cfg["type_config"].get("step"))
            arrow = pa.Table.from_pandas(view)
            self.assertEqual(arrow.num_rows, len(source))
            days = arrow.column("실회전일")
            self.assertTrue(pa.types.is_floating(days.type))
            self.assertEqual(days.to_pylist(), [63.24855, 0, None, -1.239] * copies)
            self.assertEqual([f"{v:,.2f}" if v is not None else "" for v in days.slice(0, 4).to_pylist()],
                             ["63.25", "0.00", "", "-1.24"])
            styles = styled._compute().ctx
            idx = view.columns.get_loc("실회전일")
            for row in range(4):
                self.assertEqual(dict(styles[row, idx]).get("color") == "#d92d20", row == 3)
            pd.testing.assert_frame_equal(source, before)
            self.assertEqual(source.at[0, "실회전일"], Decimal("63.248549999999999999999"))
        pd.testing.assert_frame_equal(frame, original)

    def test_excel_numeric_two_decimals_and_precision_text(self):
        frame = self.display_fixture()
        original = frame.copy(deep=True)
        csv_data, data = chat._make_table_downloads(frame)
        rows = list(csv.DictReader(StringIO(csv_data.getvalue().decode("utf-8-sig"))))
        self.assertEqual([r["실회전일"] for r in rows], ["63.248549999999999999999", "0", "", "-1.239"])
        self.assertEqual(rows[0]["거래처코드"], "00001")
        self.assertEqual(rows[0]["총잔고"], "123456789012345678")
        book = load_workbook(BytesIO(data.getvalue() if hasattr(data, "getvalue") else data))
        sheet = book.active
        for row in (2, 3, 5):
            self.assertEqual(sheet.cell(row, 2).data_type, "n")
            self.assertEqual(sheet.cell(row, 2).number_format, "#,##0.00")
        self.assertEqual(sheet.cell(3, 2).value, 0)
        self.assertIsNone(sheet.cell(4, 2).value)
        self.assertEqual(sheet.cell(2, 4).value, str(frame.iloc[0]["실회전일"]))
        self.assertEqual(sheet.cell(2, 1).value, "00001")
        pd.testing.assert_frame_equal(frame, original)

    def test_unrelated_day_and_money_formats_unchanged(self):
        frame = pd.DataFrame({"회전일": [Decimal("1.234567")], "금액": [1234], "거래처코드": ["00001"]})
        view, *_ = display.build_sims_table_display_config(frame)
        self.assertNotEqual(str(view.iloc[0]["회전일"]), "1.23")
        self.assertEqual(view.iloc[0]["거래처코드"], "00001")

    def test_analysis_delivery_all_dimensions_both_sides(self):
        from tools.check_llm_analysis_context_fix_20261022 import runtime
        from tools.check_llm_analysis_verified_output_20261022 import saved_message
        from app.sims.meta.erp_table_feature_registry import get_action_spec
        for side in ("sales", "purchase"):
            for dimension in report.DIMENSIONS:
                params = report.normalize(side, dict(as_of="20261031", dimension=dimension))
                result = report.build_result(side, self.detail(), params, self.scope, "room")
                action = result["action"]
                self.assertTrue(get_action_spec(action)[0].result_analysis_enabled)
                ctx = chat._build_sims_analysis_context_from_df(result["df"], result=result,
                    action_name=action, params=params, meta=result["meta"])
                ctx["table_key"] = "turnover-test"
                env, _, warnings, calls = runtime(16384)
                with patch.object(report.common, "allow_result", return_value=True), \
                        patch.object(chat, "st", session_state={"__sims_llm_analysis_runner": env["_run_sims_llm_analysis_from_fragment"]}):
                    chat._run_clicked_sims_llm_analysis(prompt="현재표 분석해줘", key_suffix="test",
                        table_key=ctx["table_key"], action=action, analysis_ctx=ctx)
                self.assertFalse(warnings, warnings)
                self.assertEqual(len(calls), 1)
                call = calls[0]
                options = call["structured_analysis_options"]
                item = next(o for o in options if o["topic"] == "총잔고")
                reply = json.dumps({"items": [{k: item[k] for k in ("evidence_id", "check_id")}]})
                final = saved_message(call["verified_analysis_table"], facts=call["verified_analysis_facts"],
                    model_text=reply, structured_options=options)["content"]
                self.assertIn("300", final)
                self.assertNotIn("300개", final)
                self.assertIn("300원", final)
                self.assertTrue(any(o["topic"] == "검증상태" for o in options))
                self.assertIn("독립 ERP", ctx["whole_table_facts"]["interpretation_limits"])
                self.assertNotIn("실회전일", ctx["whole_table_facts"]["numeric_metrics"])
        self.sql.assert_not_called()

    def test_analysis_null_and_hidden_scope_not_confirmed(self):
        frame = self.detail()
        frame.at[0, "총잔고"] = None
        hidden = frame.iloc[[1]].copy()
        hidden["거래처코드"] = "00003"
        hidden["_turnover_visible"] = False
        result = self.result(frame=pd.concat([frame, hidden], ignore_index=True))
        facts = result["meta"]["turnover_facts"]
        self.assertEqual(facts["vendor_count"], 2)
        self.assertEqual(facts["monthly_source_vendor_count"], 3)
        self.assertIsNone(facts["numeric_metrics"]["총잔고"]["sum"])
        statement = next(x["statement"] for x in facts["turnover_facts"] if x["topic"] == "총잔고")
        self.assertIn("전체 확정 합계 아님", statement)

    def test_analysis_permission_denial_never_invokes_runner(self):
        result = self.result()
        ctx = chat._build_sims_analysis_context_from_df(result["df"], result=result, action_name=result["action"],
            params=result["params"], meta=result["meta"])
        ctx["table_key"] = "denied"
        from unittest.mock import Mock
        runner = Mock()
        with patch.object(report.common, "allow_result", return_value=False), \
                patch.object(chat, "st", session_state={"__sims_llm_analysis_runner": runner}, warning=Mock()):
            chat._run_clicked_sims_llm_analysis(prompt="분석", key_suffix="test", table_key="denied",
                action=result["action"], analysis_ctx=ctx)
        runner.assert_not_called()

    def test_zero_amount_rows_keep_registered_and_blank_staff(self):
        frame = self.detail()
        for field in report.balance.ADDITIVE_COLUMNS:
            frame[field] = 0
        frame["총잔고"] = 0
        frame.at[0, "담당자코드"] = "00008"
        frame.at[0, "담당자명"] = "표본 담당자"
        frame.at[1, "담당자코드"] = ""
        frame.at[1, "담당자명"] = ""
        result = self.result(frame=frame)["df"]
        self.assertEqual(result["담당자코드"].tolist(), ["00008", ""])
        self.assertEqual(result["담당자명"].tolist(), ["표본 담당자", ""])
        self.assertEqual(result["실회전일"].tolist(), [Decimal(0), Decimal(0)])

    def test_main_current_analysis_uses_group_facts_without_erp(self):
        rt = runtime_tools.Runtime()
        rt.setUp()
        self.addCleanup(rt.doCleanups)
        scope = report.common.query_scope("IO_READ")
        def service(params, **kwargs):
            return report.build_result("purchase", self.detail(), params, scope, str(rt.h.room["id"]))
        with patch.object(report, "get_purchase_result", side_effect=service) as source, \
                patch.object(report.common, "allow_result", return_value=True):
            rt.submit("2026년 10월 31일 기준 매입처 회전일보고서")
            rt.submit("현재표 담당자별 집계")
            rt.submit("현재표 분석해줘")
            override = rt.h.state["__current_table_analysis_ctx_override"]
            self.assertEqual(override["whole_table_facts"]["row_count"], 1)
            self.assertEqual(override["whole_table_facts"]["vendor_count"], 2)
            self.assertEqual(override["whole_table_facts"]["dimension"], "담당자별")
            self.assertEqual(source.call_count, 1)


if __name__ == "__main__":
    import unittest
    unittest.main()
