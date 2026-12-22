"""DB-free result delivery, attachment summaries and source guards."""
import ast
from contextlib import nullcontext
from decimal import Decimal
import json
import logging
import os
from pathlib import Path
import sys
from types import SimpleNamespace as Obj
from typing import Any, Dict, List, Optional
import unittest
from unittest.mock import Mock, patch
import uuid

import pandas as pd
import pyodbc

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.services import external_api_management as authority, external_api_session
from app.services.attachment_summary_policy import build_attachment_summary_plan
from app.services.llm_health import extract_chat_completion_text
from app.ui import chat_middleware as chat, ssai_login as login


def reply(text):
    return Obj(choices=[Obj(message=Obj(content=text), finish_reason="stop")])


class AttachmentResult(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tree = ast.parse((ROOT / "app/Lmstudio_SSAI_chat_main.py").read_text(encoding="utf-8-sig"))
        names = {"_summarize_result_frame", "summarize_text_long", "_tabular_text_for_attachment",
                 "_split_into_chunks", "stream_and_append_assistant", "_run_sims_attachment_analysis",
                 "_message_time_key", "_message_dedupe_key", "_build_room_render_messages"}
        nodes = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name in names]
        cls.code = compile(ast.Module(nodes, type_ignores=[]), "attachment", "exec")
        # Execute the app's actual registration instead of installing a test runner.
        registration, = [n for n in ast.walk(tree) if isinstance(n, ast.Assign)
                         and any(isinstance(t, ast.Subscript) and isinstance(t.slice, ast.Constant)
                                 and t.slice.value == "__sims_llm_analysis_runner" for t in n.targets)]
        cls.registration = compile(ast.Module([registration], type_ignores=[]), "registration", "exec")

    def setUp(self):
        self.enterContext(patch.dict(os.environ, APP_ENV="dev", SSAI_INSTANCE_ID="HO1"))
        self.db = self.enterContext(patch.object(pyodbc, "connect", side_effect=AssertionError("offline")))
        self.user = Obj(user_id="test", user_type="WHOLESALE_USER", user_grade="USER")
        self.company = {"company_id": 3}
        self.room = dict(id="r", company_id=3)
        self.state = dict(current_room="r", chat_rooms=[self.room])
        self.ui = Mock(session_state=self.state, spinner=lambda _: nullcontext(), chat_message=lambda _: nullcontext())
        self.perms = {"IO_READ", "MASTER_READ", "KPI_READ"}
        self.state[login.SESSION_AUTH_USER] = self.user
        self.state[login.SESSION_COMPANY] = self.company
        self.state[login.SESSION_AUTH_PERMISSIONS] = self.perms
        self.auth = Obj(company_id=3, user_id="test", permissions=set(self.perms),
                        epoch=external_api_session.marker(self.state))
        for module, name, value in (
            (chat, "st", self.ui), (login, "st", self.ui),
            (authority, "load_current_api_session", lambda **kw: self.auth),
        ):
            self.enterContext(patch.object(module, name, value))
        self.model = Mock(return_value=reply("형식이나 식별자 없는 자유로운 해석입니다."))
        self.save = Mock()
        self.ns = dict(globals(), st=self.ui, current_room=self.room, make_ts=lambda: "now", normalize_ts=str,
                       _next_seq=lambda: 1, _sync_room_meta=Mock(), _message_meta=lambda _: {},
                       _render_assistant_message_controls=Mock(), save_chat_rooms=self.save,
                       EXPECTED_LM_MODEL="fixture", _llm_request_config_ready=lambda _: (True, ""),
                       _llm_model_ready=lambda _: (True, ""), call_chat_with_retry=self.model,
                       log=logging.getLogger("ssai"), MAX_CHUNK_CHARS=6000, CHUNK_OVERLAP=200,
                       MAX_ATTACHMENT_ANALYSIS_CHARS=20000)
        exec(self.code, self.ns)
        exec(self.registration, self.ns)

    def tearDown(self):
        self.db.assert_not_called()

    def push(self, df, action="제품코드 목록", **extra):
        meta = dict(row_count_total=len(df), query_summary="합성 조건", **extra)
        return self.deliver(dict(type="table", action=action, title=action, df=df, df_display=df.head(300), meta=meta))

    def deliver(self, result, **kwargs):
        action = result["action"]
        chat.wssz(result, action=action, **kwargs)
        card = self.room["messages"][-1]
        key = card["meta"]["table_key"]
        full = self.state["sims_export_tables"][key]
        ctx, _ = chat._select_sims_analysis_ctx_for_table(table_key=key, action=action, meta=card["meta"], download_df=full)
        self.assertTrue(ctx)
        return dict(prompt="분석", key_suffix=key, table_key=key, action=action, message_id=card["id"], analysis_ctx=ctx)

    def click(self, args):
        chat._run_clicked_sims_llm_analysis(**args)

    def test_rows_decimal_missing_and_once(self):
        df = pd.DataFrame(dict(제품코드=["00001"]*300+["END"], 단가=[Decimal("1.230000000000001")]*300+[None]))
        before = df.copy()
        self.click(self.push(df))
        self.model.assert_called_once()
        request = self.model.call_args.kwargs["messages"][-1]["content"]
        for part in ('["END",null]', '1.230000000000001', '00001', '합성 조건'):
            self.assertIn(part, request)
        self.assertNotIn("tools", self.model.call_args.kwargs)
        self.save.assert_called_once()
        self.assertEqual(len(self.room["sims_messages"]), 1)
        text = self.room["messages"][-1]["content"]
        self.assertIn("상세 입력 301행", text)
        self.assertIn("자유로운 해석", text)
        pd.testing.assert_frame_equal(df, before)

    def test_user_projection(self):
        df = pd.DataFrame(dict(부서명=["A"]*231, 사용자명=["PRIVATE"]*231, 등록자=["PRIVATE"]*231,
                               연락처=["PRIVATE"]*231, 비고=["PRIVATE"]*231))
        self.click(self.push(df, "사용자목록 + 부서명", analysis_type="users_master"))
        self.assertNotIn("PRIVATE", str(self.model.call_args_list))
        self.save.assert_called_once()

    def test_business_results(self):
        from tools.check_vendor_balance_l4_c import balance, row, date
        from tools.check_order_inbound_comparison import P, fixture
        from app.services import order_inbound_comparison as compare
        for side in ("purchase", "sales"):
            params = balance.normalize(side, dict(date_from="20261101", date_to="20261130"),
                                       today=date(2026, 11, 30))
            data = pd.DataFrame([dict(row(str(i), 500, 200, 20), 거래처구분=side) for i in range(371)])
            result = balance.build_view_result(side, data, params, room_id="r")
            self.model.reset_mock()
            self.click(self.deliver(result))
            self.assertIn("40810", str(self.model.call_args_list))
            self.assertIn("7420", str(self.model.call_args_list))
        with patch.object(compare.query, "execute_bound_select", return_value=fixture()) as sql:
            for mode in ("집계", "상세"):
                result = compare.get_result(dict(P, mode=mode))
                count = sql.call_count
                self.model.reset_mock()
                self.click(self.deliver(result))
                self.assertTrue(self.model.called)
                self.assertEqual(sql.call_count, count)
        self.assertEqual(self.save.call_count, 4)

    def test_stock_io_sales(self):
        for action in ("입고명세 조회", "출고명세 조회", "제품재고현황 조회", "품목별 매출 추세 분석"):
            self.model.reset_mock()
            self.click(self.push(pd.DataFrame({"제품코드": ["001"], "금액": [Decimal("-3.75")]}), action))
            self.assertIn("-3.75", str(self.model.call_args_list))

    def test_parent_cannot_expand(self):
        df = pd.DataFrame(dict(제품코드=["A", "B"]))
        self.state["sims_export_tables"] = {"parent": pd.DataFrame(dict(제품코드=["OUTSIDE"]))}
        args = self.push(df, current_table_followup=True, source_table_key="parent")
        self.click(args)
        self.model.assert_called_once()
        self.assertNotIn("OUTSIDE", str(self.model.call_args_list))

    def test_large_wide(self):
        df = pd.DataFrame({f"분류{i}": ["표본"]*1000 for i in range(74)})
        self.click(self.push(df))
        self.assertGreater(self.model.call_count, 2)
        text = self.room["messages"][-1]["content"]
        for part in ("1,000행", "전체 구간 분산 발췌", "74개"):
            self.assertIn(part, text)
        self.assertNotIn("앞부분 발췌", text)
        self.save.assert_called_once()

    def test_scope_and_authority(self):
        args = self.push(pd.DataFrame(dict(제품코드=["001"])))
        for obj, key, value in ((self.company, "company_id", 4), (self.state, "current_room", "other"),
                                (vars(self.user), "user_id", "other"), (vars(self.auth), "permissions", set()),
                                (vars(self.auth), "epoch", 0), (self.room, "company_id", 7)):
            with patch.dict(obj, {key: value}):
                self.click(args)
        self.perms.clear()
        self.click(args)
        self.model.assert_not_called()
        self.save.assert_not_called()

    def test_expired(self):
        args = self.push(pd.DataFrame(dict(제품코드=["001"])))
        df = self.state["sims_export_tables"][args["table_key"]]
        df.loc[0, "제품코드"] = "999"
        self.click(args)
        self.state["__sims_export_table_provenance_by_key"].clear()
        self.click(args)
        self.model.assert_not_called()

    def test_ordered_index_guard(self):
        for old, new in (([0, 1], [1, 0]), ([0, 1], [10, 20]), ([0, 1], [0., 1.]),
                         ([0, 1], pd.MultiIndex.from_tuples([(0, 0), (1, 0)])),
                         ([1, "1"], ["1", 1]), ([3, 3], [3, 4])):
            df = pd.DataFrame({"금액": [100, 200]}, index=old)
            before = chat._analysis_frame_version(df)
            df.index = new
            self.assertNotEqual(before, chat._analysis_frame_version(df))

    def test_inflight(self):
        args = self.push(pd.DataFrame(dict(제품코드=["001", "002"])))
        def change(**kwargs):
            self.state["sims_export_tables"][args["table_key"]].index = [1, 0]
            return reply("discard")
        self.model.side_effect = change
        self.click(args)
        self.model.assert_called_once()
        self.save.assert_not_called()
        self.ui.markdown.assert_not_called()

    def test_inflight_revoked(self):
        args = self.push(pd.DataFrame(dict(제품코드=["001"])))
        def revoke(**kwargs):
            self.auth.permissions.clear()
            return reply("discard")
        self.model.side_effect = revoke
        self.click(args)
        self.model.assert_called_once()
        self.save.assert_not_called()

    def test_fail_closed_on_source_mismatch(self):
        args = self.push(pd.DataFrame(dict(제품코드=["001"])))
        self.click(dict(args, message_id="other"))
        key = args["table_key"]
        self.state["sims_export_tables"][key] = self.state["sims_export_tables"][key].copy()
        self.click(args)
        self.model.assert_not_called()

    def test_failure_no_fallback(self):
        self.model.side_effect = RuntimeError("private")
        self.click(self.push(pd.DataFrame(dict(제품코드=["001"]))))
        self.model.assert_called_once()
        self.save.assert_not_called()
        self.assertNotIn("private", str(self.ui.warning.call_args_list))

    def test_partial_source(self):
        self.click(self.push(pd.DataFrame(dict(제품코드=["001"])), fetch_limited=True))
        self.model.assert_not_called()

    def test_upload_unchanged(self):
        text = self.ns["_tabular_text_for_attachment"](pd.DataFrame({"금액": [1, None]}), preview=False)
        self.assertNotIn("NaN", text)
        self.assertEqual(self.ns["summarize_text_long"](text), text.strip())
        self.model.assert_not_called()

    def test_environment(self):
        expected = None
        self.ui.button.return_value = True
        self.ui.container.side_effect = lambda **_: nullcontext()
        fragment = chat._render_sims_llm_analysis_fragment
        for instance, env in (("HO1", "dev"), ("HO2", "prod")):
            for role, grade in (("WHOLESALE_USER", "USER"), ("SSART_ADMIN", "SUPER")):
                with self.subTest(instance=instance, role=role), patch.dict(
                        os.environ, SSAI_INSTANCE_ID=instance, APP_ENV=env), patch.dict(
                        vars(self.user), user_type=role, user_grade=grade), patch.object(
                        chat, "_render_sims_llm_analysis_fragment", fragment.__wrapped__):
                    self.state.pop("__sims_llm_analysis_runner")
                    exec(self.registration, self.ns)
                    self.assertIs(self.state["__sims_llm_analysis_runner"], self.ns["_run_sims_attachment_analysis"])
                    self.model.reset_mock()
                    self.save.reset_mock()
                    table = self.push(pd.DataFrame({"제품코드": ["001", "002"], "상태": ["A", "B"]}))
                    self.click(table)
                    dash, _, cache, args = self.dashboard()
                    for area in (*dash.DASHBOARD_ANALYSIS_AREAS, ""):
                        dash._dashboard_analysis_button(cache, "primary", area)
                    self.assertEqual((self.model.call_count, self.save.call_count), (8, 8))
                    requests = [c.kwargs["messages"] for c in self.model.call_args_list]
                    if expected is None:
                        expected = requests
                    self.assertEqual(requests, expected)
                    # Neither a local nor a central permission loss can be bypassed by role.
                    for obj, key in ((self.state, login.SESSION_AUTH_PERMISSIONS), (vars(self.auth), "permissions")):
                        with patch.dict(obj, {key: set()}):
                            self.click(table)
                            self.click(args)
                            self.click(self.area_args(args, "detail"))
                    self.assertEqual((self.model.call_count, self.save.call_count), (8, 8))

    def test_nlq_same_detail_source(self):
        from tools.check_vendor_balance_l4_c import balance, row, date
        from tools.check_order_inbound_comparison import P, fixture
        from app.services import order_inbound_comparison as compare
        from tools import check_payment_basic_query as payment
        results = []
        for side in ("purchase", "sales"):
            params = balance.normalize(side, dict(date_from="20261101", date_to="20261130"),
                                       today=date(2026, 11, 30))
            data = pd.DataFrame([dict(row(str(i), 500, 200, 20), 거래처구분=side) for i in range(319)])
            results.append(balance.build_view_result(side, data, params, room_id="r"))
        with patch.object(compare.query, "execute_bound_select", return_value=fixture()):
            results.append(compare.get_result(dict(P, mode="집계")))
        with patch.object(payment.common, "execute_bound_select", return_value=payment.fixture()):
            results.append(payment.rddbc310_service.get_rddbc310_result({}))
        for result in results:
            with self.subTest(action=result["action"]), patch.object(chat, "_append_finalized_nlq_case"):
                result["meta"].update(table_key="sims_"+uuid.uuid4().hex, nlq=True,
                                      room_id="r", source_room_id="r")
                self.model.reset_mock()
                args = self.deliver(result, detail_source=result, raise_on_verification_error=True)
                self.click(args)
                self.assertTrue(self.model.called)
                self.assertIn("SIMS ERP", str(self.model.call_args_list))
                with patch.dict(vars(self.auth), permissions=set()):
                    self.model.reset_mock()
                    self.click(args)
                    self.model.assert_not_called()

    def test_canonical_permissions(self):
        for action in ("현재고 조회", "업무코드 조회", "거래처 목록", "매입처별 재고부족 현황",
                       "거래명세서 공통 조회", "품목별 매출 예상"):
            with self.subTest(action=action):
                self.model.reset_mock()
                args = self.push(pd.DataFrame({"금액":[11]}), action)
                self.click(args)
                self.model.assert_called_once()
        self.model.reset_mock()
        self.click(self.push(pd.DataFrame({"금액":[11]}), "미등록 재고 조회"))
        self.model.assert_not_called()

    def test_history_owns_output(self):
        args = self.push(pd.DataFrame({"제품코드":["A"]}))
        render = self.ns["_build_room_render_messages"]
        for n in (1, 2):
            self.click(args)
            for _ in range(2):
                answers = [m for m in render(self.room) if "자유로운 해석" in str(m.get("content"))]
                self.assertEqual(len(answers), n)
                self.assertEqual(len({m["id"] for m in answers}), n)
            self.assertEqual(self.save.call_count, n)
        self.ui.markdown.assert_not_called()
        self.ns["_render_assistant_message_controls"].assert_not_called()
        self.assertEqual(self.ui.rerun.call_count, 2)

    def test_distributed_rows(self):
        df = pd.DataFrame({"제품코드": ["FIRST"] + ["M"] * 998 + ["LAST"],
                           "상태": ["정상"] * 811 + ["확인"] * 189,
                           **{f"항목{i}": ["일반자료"]*1000 for i in range(58)}})
        self.click(self.push(df))
        calls = self.model.call_args_list
        self.assertGreater(len(calls), 2)
        self.assertLessEqual(len(calls), 10)
        for call in calls:
            self.assertLessEqual(sum(len(m["content"]) for m in call.kwargs["messages"]), 16384)
        for token in ("FIRST", "LAST", "811", "189"):
            self.assertIn(token, str(calls))
        self.assertIn("분산", self.room["sims_messages"][-1]["content"])

    def dashboard(self, count=4, action="SIMS 일일점검"):
        from datetime import date
        from app.sims.views import dashboard_lite as dash
        from app.services import dashboard_lite_facts as service
        self.enterContext(patch.object(dash, "st", self.ui))
        params = dict(month_from="202605", month_to="202606", evaluation_month="202607",
                      date_from="20260501", date_to="20260630", policy_date="20260719")
        sales = pd.DataFrame([{"제약사명": "합성", "완료월총매출": 180000, "완료월수": 2,
                               "당월 현재매출": 60000, "당월 예상매출": 100000,
                               "2026-05 매출": 80000, "2026-06 매출": 100000, "추세판정": "증가"}])
        stock = pd.DataFrame([{"제품코드": f"P{i:04}", "제품명": f"합성{i}", "현재재고수량": i * 50,
                               "당월 잔여예상출고수량": 100, "당월 예상출고수량": 150,
                               "당월 현재출고수량": 50, "부족예상수량": max(100-i*50, 0),
                               "현재재고금액": i*5000, "부족예상금액": max(100-i*50, 0)*100,
                               "재고평가단가": 100}
                              for i in range(count)])
        facts = service.build_dashboard_lite_facts(
            params, manufacturer_summary_payload={"df": sales, "meta": {}},
            stock_shortage_payload={"df": stock, "meta": {}}, inbound_facts_df=pd.DataFrame(),
            sales_transaction_cycle_df=pd.DataFrame(columns=["trade_date", "io_code"]),
            today=date(2026, 7, 19), frequency_projection_reader=lambda **_: service.FrequencyProjectionReadResult(
                status="missing", reason="offline"),
            business_day_context_loader=lambda **_: service.BusinessDayMonthContext(
                "20260719", "202607", 31, 19, 19/31, 23, 14, 14/23, "ready"))
        facts["filters"]["dashboard_order_staff_name"] = "PRIVATE"
        facts["inventory"]["inventory_status_detail_rows"][0]["주요매입처명"] = "PRIVATE"
        source = self.enterContext(patch.object(dash, "build_dashboard_lite_facts", return_value=facts))
        payload, cache = dash.build_dashboard_lite_result_payload(params, room_id="r", company_id="3", action=action)
        source.reset_mock()
        self.addCleanup(source.assert_not_called)
        self.state["__dashboard_lite_result"] = cache
        payload["meta"].pop("_dashboard_request_guard")
        chat.wssz(payload, action=action)
        card = self.room["messages"][-1]
        self.assertNotIn("_analysis_binding", card["meta"]["dashboard_cache"])
        event = cache["dashboard_event_id"]
        key = f"dashboard:{event}"
        self.assertEqual(event, card["id"])
        args = dict(prompt="조회자료 분석", key_suffix=key, table_key=key, action=action, message_id=event,
                    analysis_ctx=dict(kind="SIMS_ANALYSIS_CONTEXT_V1", action=action, table_key=key))
        return dash, card, cache, args

    def test_dashboard_button_and_history(self):
        dash, card, cache, args = self.dashboard()
        before = repr(cache)
        self.state["__chat_render_force_target"] = True
        self.ui.button.return_value = True
        self.ui.container.side_effect = lambda **_: nullcontext()
        # Exercise the actual button body without a Streamlit fragment scheduler.
        fragment = chat._render_sims_llm_analysis_fragment
        with patch.object(dash, "_render_dashboard_result_in_primary_area"), patch.object(
                chat, "_render_sims_llm_analysis_fragment", fragment.__wrapped__):
            chat._render_chat_item_body(card)
        self.ui.button.assert_called_once()
        self.assertEqual(self.ui.button.call_args.args[0], "LLM 분석")
        self.model.assert_called_once()
        self.save.assert_called_once()
        messages = self.model.call_args.kwargs["messages"]
        for value in ("20260719", "월말 예상매출", "60000", "100000", "월간 소진", "입고예정", "출고빈도",
                      "합성3", "제약사 기준 상위 10개 매출 집중도(%)", "위험보정부족예상수량", "제약사 수"):
            self.assertIn(value, str(messages))
        self.assertNotIn("PRIVATE", str(messages))
        self.assertEqual(before, repr(cache))
        self.click(args)
        self.assertEqual(self.save.call_count, 2)
        for _ in range(2):
            rendered = self.ns["_build_room_render_messages"](self.room)
            self.assertEqual(sum("자유로운 해석" in str(m.get("content")) for m in rendered), 2)
        self.model.reset_mock()
        self.click(self.push(pd.DataFrame({"제품명":["합성"]})))
        self.assertEqual(self.model.call_args.kwargs["messages"][0], messages[0])

    def test_dashboard_submitted_filter(self):
        dash, card, cache, args = self.dashboard(311, "Dashboard Lite v0.1")
        ns = dash._dashboard_render_namespace(cache, render_mode="inventory-status-detail")
        key = f"__dashboard_lite_inventory_detail_applied::{ns}"
        self.state[key] = dash._inventory_detail_filter_values(inventory_status="전체", frequency_grade="전체",
            risk_filter="전체", demand_surge_filter="전체", vendor_key="전체", search_text="합성310")
        self.click(args)
        self.model.assert_called_once()
        sent = str(self.model.call_args)
        for value in ("관리 311품목", "상세 입력 1행", "합성310"):
            self.assertIn(value, sent)
        self.assertNotIn("합성309", sent)
        self.state[key]["search_text"] = "NO_SUCH_ITEM"
        self.click(args)
        self.assertIn("상세 해당 행 없음", str(self.model.call_args))
        self.assertNotIn("합성310", str(self.model.call_args))

    def test_dashboard_expiry_and_scope(self):
        dash, card, cache, args = self.dashboard()
        for attr, value in [(self.company, 4), (self.room, 5)]:
            with patch.dict(attr, company_id=value):
                self.click(args)
        with patch.object(self.user, "user_id", "other"):
            self.click(args)
        with patch.dict(self.state, current_room="other"):
            self.click(args)
        with patch.dict(self.state, __dashboard_session_token="other"):
            self.click(args)
        with patch.dict(cache, expired=True):
            self.click(args)
        self.perms.remove("KPI_READ")
        self.click(args)
        self.perms.add("KPI_READ")
        with patch.dict(self.state, __dashboard_lite_result=card["meta"]["dashboard_cache"]):
            self.click(args)
        self.click(dict(args, message_id="other"))
        cache["facts"]["inventory"]["inventory_status_detail_rows"].pop()
        self.click(args)
        self.model.assert_not_called()
        self.save.assert_not_called()

    def test_dashboard_large_and_replaced(self):
        dash, card, cache, args = self.dashboard(311)
        self.click(args)
        self.assertGreater(self.model.call_count, 1)
        self.assertLessEqual(self.model.call_count, 13)
        self.assertIn("합성310", str(self.model.call_args_list))
        self.assertIn("관리 311품목", self.room["sims_messages"][-1]["content"])
        self.model.reset_mock()
        self.dashboard()
        self.click(args)
        self.model.assert_not_called()

    def test_dashboard_inflight(self):
        dash, card, cache, args = self.dashboard()
        def change(**kwargs):
            cache["facts"]["sales"]["metrics"]["current_month_sales"]["value"] = 0
            return reply("미검증")
        self.model.side_effect = change
        self.click(args)
        self.model.assert_called_once()
        self.save.assert_not_called()

    def test_dashboard_area_buttons(self):
        dash, card, cache, args = self.dashboard()
        self.ui.container.side_effect = lambda **_: nullcontext()
        self.ui.button.return_value = True
        fragment = chat._render_sims_llm_analysis_fragment
        cases = {
            "sales": ("월말 예상매출", "80000", "제품코드", "합성0"),
            "stock": ("월간 소진상태", "재고보유영업일", "월말 예상매출", "출고빈도등급"),
            "grades": ("출고빈도등급", "품목기여등급", "현재재고금액", "위험 유형"),
            "risk": ("수요급증여부", "위험보정잔여예상수요", "입고예정수량", "품목손익등급"),
            "inbound": ("입고예정수량", "부족위험 상세 행수", "출고빈도등급", "월말 예상매출"),
            "detail": ("선택 상세 행수", "입고예정수량", "제약사 매출 추세별", "frequency_counts"),
            "": ("월말 예상매출", "출고빈도등급", "PRIVATE", "dashboard_order_staff_name"),
        }
        prompts, keys = set(), set()
        with patch.object(chat, "_render_sims_llm_analysis_fragment", fragment.__wrapped__):
            dash._dashboard_analysis_button(cache, "chat", "sales")
            self.ui.button.assert_not_called()
            for area, (first, second, absent, unrelated) in cases.items():
                with self.subTest(area=area):
                    self.model.reset_mock()
                    dash._dashboard_analysis_button(cache, "primary", area)
                    keys.add(self.ui.button.call_args.kwargs["key"])
                    self.model.assert_called_once()
                    messages = self.model.call_args.kwargs["messages"]
                    prompts.add((messages[0]["content"], messages[-1]["content"].splitlines()[0]))
                    sent = messages[-1]["content"]
                    for token in (first, second, "20260719"):
                        self.assertIn(token, sent)
                    for token in (absent, unrelated, "PRIVATE"):
                        self.assertNotIn(token, sent)
                    self.assertIn(dash.DASHBOARD_ANALYSIS_AREAS.get(area, "전체 종합 분석"),
                                  self.room["sims_messages"][-1]["content"])
        self.assertEqual((len(keys), len(prompts), self.save.call_count), (7, 1, 7))
        self.assertEqual(len({m["id"] for m in self.room["sims_messages"] if m.get("type") == "sims_analysis_answer"}), 7)

    def area_args(self, args, area):
        key = args["table_key"] + ":" + area
        return dict(args, table_key=key, key_suffix=key, analysis_ctx=dict(args["analysis_ctx"], table_key=key))

    def test_dashboard_area_filter_and_reanalysis(self):
        dash, _, cache, args = self.dashboard()
        ns = dash._dashboard_render_namespace(cache, render_mode="inventory-status-detail")
        key = f"__dashboard_lite_inventory_detail_applied::{ns}"
        self.state[key] = dash._inventory_detail_filter_values(inventory_status="전체", frequency_grade="전체",
            risk_filter="전체", demand_surge_filter="전체", vendor_key="전체", search_text="합성2")
        for area in ("detail", "detail", "risk", "sales"):
            self.click(self.area_args(args, area))
            body = self.model.call_args.kwargs["messages"][-1]["content"]
            if area != "sales":
                self.assertIn("합성2", body)
                self.assertIn("상세 입력 1행", body)
                self.assertNotIn("합성3", body)
            else:
                self.assertNotIn("상세 조건", body)
                self.assertNotIn("합성2", body)
        self.assertEqual((self.save.call_count, self.model.call_count), (4, 4))
        self.state[key]["search_text"] = "NONE"
        self.click(self.area_args(args, "detail"))
        self.assertIn("상세 해당 행 없음", str(self.model.call_args))
        self.assertNotIn("합성2", str(self.model.call_args))

    def test_dashboard_area_guard(self):
        dash, _, cache, args = self.dashboard()
        self.click(self.area_args(args, "other"))
        self.click(self.area_args(args, "stock:grades"))
        self.perms.remove("KPI_READ")
        self.click(self.area_args(args, "sales"))
        self.perms.add("KPI_READ")
        cache["facts"]["inventory"]["inbound_summary"]["delayed_products"] = 200
        self.click(self.area_args(args, "inbound"))
        self.dashboard()
        self.click(self.area_args(args, "grades"))
        self.model.assert_not_called()
        self.save.assert_not_called()

    def long_summary(self, respond):
        self.model.side_effect = respond
        return self.ns["summarize_text_long"](
            ("x"*99 + "\n")*464, system_prompt="s", table_context="h"*7255,
            check_source=Mock(), input_limit=16384)

    def test_merge_preserves_all_observations(self):
        # Eight chunks, four pairs, two intermediate merges, one final.
        def respond(**kwargs):
            body = kwargs["messages"][-1]["content"]
            self.assertLessEqual(len(body) + 1, 16384)
            if self.model.call_count <= 8:
                return reply(f"[{self.model.call_count}]" + "관"*3600)
            markers = "".join(f"[{i}]" for i in range(1, 9) if f"[{i}]" in body)
            return reply(markers if "최종 분석" in body else markers + "측"*3600)
        self.assertEqual(self.long_summary(respond), "[1][2][3][4][5][6][7][8]")
        self.assertEqual(self.model.call_count, 15)

    def test_merge_carries_singleton(self):
        def respond(**kwargs):
            if "최종 분석" in kwargs["messages"][-1]["content"]:
                return reply("최종")
            return reply("가"*(2900 if self.model.call_count <= 8 else 3100))
        self.assertEqual(self.long_summary(respond), "최종")
        self.assertEqual(self.model.call_count, 13)

    def test_merge_oversized_and_no_progress(self):
        def respond(**kwargs):
            text = kwargs["messages"][-1]["content"]
            self.assertLessEqual(len(text) + 1, 16384)
            if "최종 분석" in text:
                return reply("통합 완료")
            return reply("가"*(10000 if self.model.call_count <= 8 else 700))
        self.assertEqual(self.long_summary(respond), "통합 완료")
        self.model.reset_mock()
        with self.assertRaisesRegex(ValueError, "table merge stalled"):
            self.long_summary(lambda **kw: reply("가"*5100))
        self.assertEqual(self.model.call_count, 16)
        self.save.assert_not_called()

    def test_summary_grain(self):
        for kind, label in (("salesperson_forecast", "영업사원별"), ("supplier_stock_shortage", "매입처별")):
            args = self.push(pd.DataFrame({"금액": [20]}), "영업사원별 매출 예상" if kind.startswith("sales")
                             else "매입처별 재고부족 현황", summary_type=kind)
            self.click(args)
            self.assertIn(label, str(self.model.call_args))
            if kind.startswith("sales"):
                self.assertIn("현재매출 / 예상매출", str(self.model.call_args))

    def test_full_group_totals(self):
        df = pd.DataFrame({"분류": ["X"]*310 + ["Y"]*90, "수량": [4]*330 + [2]*70,
                           "금액": [400]*330 + [200]*70})
        self.click(self.push(df, "입고명세 조회"))
        request = self.model.call_args.kwargs["messages"][-1]["content"]
        header = json.loads(next(line for line in request.splitlines() if line.startswith("{")))
        groups = header["전체 분류별 합계 [그룹, 행수, 합계]"]
        self.assertIn(["Y", 90, 220], groups["수량"])
        self.assertIn(["X", 310, 124000], groups["금액"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
