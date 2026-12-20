"""DB-free contracts for source NLQ, immutable vendor snapshots and verified analysis."""
import json
import unittest
from datetime import date
from unittest.mock import Mock, patch

import pandas as pd

from app.services import vendor_balance as balance
from app.services import vendor_balance_nlq as nlq
from app.sims.nlq import nlq_router as router
from app.ui import chat_middleware as chat
from app.ui.current_table_followups.action_dispatcher import handle_current_table_followup_by_action
from tools.check_vendor_balance_l4_c import SCOPE, row


TODAY = date(2026, 12, 2)
PERIODS = {
    "매출처 잔고내역서": ("20261201", "20261202"),
    "10월 매입처 잔고": ("20261001", "20261031"),
    "10월부터 11월까지 매출처 잔고": ("20261001", "20261130"),
    "2026년 9월~11월 매입잔고": ("20260901", "20261130"),
    "10월 15일부터 11월 3일까지 매출처 잔고": ("20261015", "20261103"),
    "11월 말 기준 매출처 잔고": ("20261130", "20261130"),
    "10월 31일 현재 매입처 잔고": ("20261031", "20261031"),
    "지난달 매입처 잔고현황": ("20261101", "20261130"),
    "올해 매출처 잔고": ("20260101", "20261202"),
}


def plan(q, previous=None):
    return nlq.parse_balance(q, nlq.match_balance(q) or "sales_balance", today=TODAY, previous=previous)


class BalanceNLQ(unittest.TestCase):
    def setUp(self):
        self.params = plan("매출처 잔고")["params"]
        self.params.update(date_from="20261101", date_to="20261130")
        self.frame = pd.DataFrame([row(f"{i:05}", i, i) for i in range(305)], dtype=object)
        self.frame.loc[304, "담당자코드"] = "002"
        self.scope = patch.object(balance.common, "query_scope", return_value=SCOPE)
        self.scope.start()
        self.addCleanup(self.scope.stop)

    def test_periods_and_ownership(self):
        for q, expected in PERIODS.items():
            with self.subTest(q=q):
                p = plan(q)["params"]
                self.assertEqual((p["date_from"], p["date_to"]), expected)
                self.assertEqual(p["filters"], {})
        for q in ("재고 잔고", "매출원장", "입금 조회", "매출처 잔고 분석해줘", "현재표 매입잔고"):
            self.assertIsNone(nlq.match_balance(q))
        self.assertEqual(nlq.match_balance("거래처 잔고내역서"), "balance_unspecified")

    def test_conditions_and_revisions(self):
        p = plan("거래처코드 00001 담당자코드 00008 매출처 잔고")
        self.assertEqual(p["params"]["filters"], {"vendor_cd": "00001", "staff_codes": "00008"})
        with patch.object(balance, "current_vendor_staff_options", return_value={"00009": "추가직원"}):
            edit = plan("추가직원도 포함해줘", p["params"])
            nlq.resolve_entities(edit, "sales", SCOPE)
        self.assertEqual(edit["params"]["filters"]["staff_codes"], ["00008", "00009"])
        clear = plan("담당자 조건은 없애줘", edit["params"])
        self.assertEqual(clear["params"]["filters"], {"vendor_cd": "00001"})
        p = plan("거래처명에 표본이 들어가는 매입처 잔고")
        self.assertEqual(p["params"]["filters"]["vendor_name"], "표본")
        p = plan("장부잔고 5천만원 이상 1억원 미만인 매출처")
        self.assertEqual(p["lookups"], {})
        self.assertEqual([v for _, _, v in p["display"]["where"]], [50000000, 100000000])
        self.assertEqual(nlq.display_request("이월잔고 대비 잔고 증가액 상위 10개"),
                         {"sort": "기간장부변동", "limit": 10})
        report = plan("담당자 표본 매출처 잔고")
        catalog = {"01": "표본", "02": "표본", "03": "표본추가", "04": "무관"}
        with patch.object(balance, "current_vendor_staff_options", return_value=catalog):
            nlq.resolve_entities(report, "sales", SCOPE)
            self.assertEqual(report["params"]["filters"], {"staff_codes": ["01", "02", "03"]})
            with self.assertRaises(ValueError):
                nlq.resolve_entities(plan("담당자 미일치 매출처 잔고"), "sales", SCOPE)

    def test_registered_dispatch_rank_on_full_source(self):
        q = "기말장부잔고가 많은 매출처 상위 10개"
        state = {"current_room": "r"}
        request = router._registered_detail_request(q, state, {"id": "r"})
        with patch.object(balance, "load", return_value=(self.frame, {"physical_reads": 7})) as load, \
             patch.object(chat, "push_sims_result_to_chat", return_value="ok") as push:
            router._run_registered_detail(request, {"id": "r"}, state)
        load.assert_called_once()
        result = push.call_args.args[0]
        self.assertIn("df", result, result.get("meta"))
        # D1: ranked membership, not the unfiltered original, owns the next follow-up.
        self.assertEqual(len(push.call_args.kwargs["detail_source"]["df"]), 10)
        self.assertEqual(result["df"]["거래처코드"].tolist(), [f"{i:05}" for i in range(304, 294, -1)])
        self.assertEqual(result["meta"]["balance_facts"]["기말장부잔고"], sum(range(405, 415)))

    def test_current_table_cycle_and_denial(self):
        full = balance.build_view_result("sales", self.frame, self.params, expected_scope=SCOPE, room_id="r")
        meta = dict(full["meta"], table_key="k", balance_period=self.params)
        notice, push = Mock(), Mock(return_value=True)
        def dispatch(q):
            return handle_current_table_followup_by_action(df=full["df"], query=q, top_n=10, table_key="k",
                source_action="매출처 잔고내역서", helpers=dict(push_table=push, push_notice=notice), log=Mock(),
                source_meta=meta)
        with patch.object(balance, "load", side_effect=AssertionError("unexpected ERP query")), \
             patch.object(balance.common, "allow_result", return_value=True):
            for q, expected in [("현재표 담당자별로 집계해줘", 2), ("현재표 전체 집계표로 보여줘", 1),
                                ("현재표 거래처별로 다시 보여줘", 305)]:
                self.assertTrue(dispatch(q))
                self.assertEqual(len(push.call_args.kwargs["df"]), expected)
            dispatch("현재표 기말장부잔고 합계는?")
            self.assertIn(f"{sum(range(110,415)):,}", notice.call_args.kwargs["message"])
        with patch.object(balance.common, "allow_result", return_value=False):
            dispatch("현재표 전체 합계")
        self.assertEqual(notice.call_args.kwargs["extra_meta"]["result_status"], "source_unavailable")
        self.assertEqual(push.call_count, 3)
        from app.sims.views import vendor_balance_views as panel
        store = {"current_room": "r", panel._source_prefix("sales", SCOPE, "r") + "_source":
                 (self.frame, self.params, {}, SCOPE, "r", "active")}
        with patch.object(panel, "st", session_state=store):
            self.assertEqual(len(panel.selected_panel_vendors("sales", SCOPE, "r", "active", "전체")), 305)
            for room, query_id in [("elsewhere", "active"), ("r", "expired")]:
                with self.assertRaises(ValueError):
                    panel.selected_panel_vendors("sales", SCOPE, room, query_id, "전체")

    def test_structured_answer_delivery(self):
        from tools.check_llm_analysis_context_fix_20261022 import runtime
        from tools.check_llm_analysis_verified_output_20261022 import saved_message
        out = balance.build_view_result("sales", self.frame, self.params, expected_scope=SCOPE, room_id="r")
        ctx = chat._build_sims_analysis_context_from_df(out["df"], result=out, action_name="매출처 잔고내역서",
                                                        params=self.params, meta=out["meta"])
        ctx["table_key"] = "balance-test"
        env, _, warnings, calls = runtime(16384)
        with (patch.object(balance.common, "allow_result", return_value=True),
              patch.object(chat, "st", session_state={"__sims_llm_analysis_runner":
                                                      env["_run_sims_llm_analysis_from_fragment"]})):
            chat._run_clicked_sims_llm_analysis(prompt="현재표 분석해줘", key_suffix="test",
                table_key=ctx["table_key"], action="매출처 잔고내역서", analysis_ctx=ctx)
        self.assertFalse(warnings)
        self.assertEqual(len(calls), 1)
        call = calls[0]
        options = call["structured_analysis_options"]
        item = next(o for o in options if o["topic"] == "기말장부잔고")
        reply = json.dumps({"items": [{k: item[k] for k in ("evidence_id", "check_id")}]})
        final = saved_message(call["verified_analysis_table"], facts=call["verified_analysis_facts"],
                              model_text=reply, structured_options=options)["content"]
        self.assertIn(f"{sum(range(110,415)):,}", final)

    def test_chat_candidate_then_period_revision(self):
        from tools.check_payment_source_nlq import SourceQuery, vendor_rows
        harness = SourceQuery()
        harness.setUp()
        self.addCleanup(harness.doCleanups)
        with (patch.object(balance, "load", return_value=(self.frame.iloc[:1], {})) as read,
              patch.object(balance, "balance_code_options", return_value={}),
              patch.object(balance.common, "scoped_vendor_options", return_value=vendor_rows(
                  ("00001", "표본 하나"), ("00002", "표본 둘"))),
              patch.object(balance.common, "allow_result", return_value=True)):
            # D3 balance reports search all LIKE matches; ledgers still use candidates.
            item = harness.submit("표본 매출처 잔고내역서")
            self.assertEqual(read.call_count, 1)
            self.assertEqual(item["action"], "매출처 잔고내역서", item.get("meta"))
            self.assertEqual(read.call_args.args[1]["filters"]["vendor_name"], "표본")
            edited = harness.submit("지난달로 해줘")
            self.assertEqual(edited["action"], item["action"])
            self.assertEqual(read.call_count, 2)
            self.assertEqual(read.call_args.args[1]["date_from"], "20261001")
            self.assertEqual(read.call_args.args[1]["filters"]["vendor_name"], "표본")
