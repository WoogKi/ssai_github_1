"""Offline operation regressions for vendor reports and customer forecasts."""
import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pandas as pd

from app.services import analytics_customer_sales_forecast_service as forecast
from app.services import vendor_balance as balance, vendor_balance_nlq as grammar
from app.services import vendor_turnover_report as turnover
from app.services.erp_table_nlq import resolve_registered_erp_table_nlq
from app.sims.views import analytics_views
from app.ui import chat_middleware as chat
from app.ui.current_table_followups.action_dispatcher import handle_current_table_followup_by_action
from tools.check_vendor_balance_l4_c import SCOPE, row


TODAY = date(2026, 12, 20)


class VendorQueries(unittest.TestCase):
    def setUp(self):
        self.options = self.enterContext(patch.object(balance, "current_vendor_staff_options",
            return_value={"00110": "박표본", "00111": "박시험", "00200": "김예시"}))
        self.kinds = self.enterContext(patch.object(balance, "balance_code_options", return_value={}))

    def resolved(self, q):
        plan = resolve_registered_erp_table_nlq(q, today=TODAY)
        side = plan["table"].split("_")[0]
        grammar.resolve_entities(plan, side, SCOPE)
        normalize = turnover.normalize if plan["table"].endswith("_turnover") else balance.normalize
        return normalize(side, plan["params"], today=TODAY)

    def test_side_required(self):
        self.assertEqual(resolve_registered_erp_table_nlq("기존 거래처 회전일 조회",
                         today=TODAY)["result_status"], "input_required")
        self.options.assert_not_called()
        self.kinds.assert_not_called()

    def test_turnover_panel_parity(self):
        for label, side in (("매출", "sales"), ("매입", "purchase")):
            for prefix in (label + "처", label + " 거래처"):
                for query, filters in (
                    ("회전일 조회", {}),
                    ("표본 회전일 조회", {"vendor_name": "표본"}),
                    ("회전일 조회 담당자 박표본", {"staff_codes": ("00110",)}),
                    ("회전일 보고서 조회 담당자 박", {"staff_codes": ("00110", "00111")}),
                    ("회전일 현황 담당자 코드 00110", {"staff_codes": ("00110",)}),
                    ("회전일조회 담당자 00110", {"staff_codes": ("00110",)}),
                ):
                    with self.subTest(prefix=prefix, query=query):
                        panel = turnover.normalize(side, {"filters": filters}, today=TODAY)
                        self.assertEqual(self.resolved(prefix + " " + query), panel)
        self.options.assert_called_with("purchase", expected_scope=SCOPE)

    def test_balance_shared_staff_and_names(self):
        for prefix in ("매출 거래처", "매입처"):
            for suffix in ("조회", "현황", "보고서"):
                q = f"{prefix} 잔고내역서 {suffix} 담당자 박표본"
                self.assertEqual(self.resolved(q)["filters"], {"staff_codes": ("00110",)})
        self.kinds.assert_not_called()
        for name in ("조회약품", "현황상사", "보고서약국", "가상조회"):
            q = "매출처 회전일 조회 거래처명 " + name
            self.assertEqual(self.resolved(q)["filters"], {"vendor_name": name})

    def test_unknown_and_duplicate_staff_never_broaden(self):
        with self.assertRaises(ValueError):
            self.resolved("매입처 회전일 조회 담당자 불일치")
        self.options.return_value = {"01": "동명", "02": "동명", "03": "무관"}
        self.assertEqual(self.resolved("매출처 회전일 조회 담당자 동명")["filters"],
                         {"staff_codes": ("01", "02")})


class CurrentBalance(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(balance.common, "query_scope", return_value=SCOPE))
        self.allowed = self.enterContext(patch.object(balance.common, "allow_result", return_value=True))
        self.load = self.enterContext(patch.object(balance, "load", side_effect=AssertionError("ERP")))
        self.params = balance.normalize("sales", dict(date_from="20261101", date_to="20261130"), today=TODAY)
        self.frame = pd.DataFrame([row(f"{i:05}", i-2, i) for i in range(305)], dtype=object)
        self.frame.loc[3, "이월장부잔고"] = None

    def source(self, side):
        result = balance.build_view_result(side, self.frame, self.params, expected_scope=SCOPE, room_id="r")
        self.assertEqual(len(result["df_display"]), 300)
        result["meta"].update(balance_period=self.params, table_key="k")
        return result

    def dispatch(self, result, q, *, blocked=False):
        meta = result["meta"]
        push, notice = Mock(return_value=True), Mock(return_value=True)
        handle_current_table_followup_by_action(
            df=result["df"], query="현재표 " + q, top_n=10, table_key=meta["table_key"],
            source_action=result["action"], source_meta=meta, log=Mock(),
            helpers=dict(push_table=push, push_notice=notice))
        self.load.assert_not_called()
        if blocked:
            push.assert_not_called()
            notice.assert_called_once()
            return
        push.assert_called_once()
        payload = push.call_args.kwargs
        self.assertEqual(payload["extra_meta"]["source_call_count"], 0)
        self.assertEqual(payload["source_rows"], len(result["df"]))
        return payload

    def test_full_set_and_chained_membership(self):
        for side in ("sales", "purchase"):
            result = self.source(side)
            before = result["df"].copy(deep=True)
            first = self.dispatch(result, "이월장부잔고 top 10")
            self.assertEqual(first["df"]["거래처코드"].tolist(), [f"{i:05}" for i in range(304,294,-1)])
            sub = first["extra_meta"]["_balance_detail_source"]
            sub["meta"]["balance_period"] = self.params
            second = self.dispatch(sub, "이월장부잔고 하위 2건")
            self.assertEqual(second["df"]["이월장부잔고"].tolist(), [293,294])
            pd.testing.assert_frame_equal(result["df"], before)

    def test_sort_numeric_all_balances(self):
        result = self.source("purchase")
        for col in balance.BALANCE_COLUMNS:
            values = sorted(result["df"][col].dropna())
            for order, expected in (("오름차순", values), ("내림차순", values[::-1]),
                                    ("상위 3건", values[::-1][:3]), ("하위 5개", values[:5])):
                with self.subTest(col=col, order=order):
                    self.assertEqual(self.dispatch(result, f"{col} {order}")["df"][col].tolist(), expected)

    def test_incomplete_or_denied(self):
        result = self.source("purchase")
        self.allowed.return_value = False
        self.dispatch(result, "이월장부잔고 TOP 10", blocked=True)
        self.allowed.return_value = True
        result["df"] = result["df_display"]
        self.dispatch(result, "이월장부잔고 TOP 10", blocked=True)


class CustomerForecast(unittest.TestCase):
    params = dict(month_from="202601", month_to="202607", date_from="20260101",
                  date_to="20260712", policy_date="20260712", top=0)

    def setUp(self):
        self.rows = pd.DataFrame([dict(기준월="202606", 매출처코드="50001", 매출공급가액=110,
                                      매출세액=11, 매출합계=121, 집계건수=1)])
        self.master = self.enterContext(patch.object(forecast, "_load_customer_master", return_value=pd.DataFrame()))
        for source in ("_load_rddbc130_monthly", "_load_rddbc120_monthly_for_exact_io"):
            self.enterContext(patch.object(forecast, source, side_effect=lambda *_: self.rows.copy()))

    def test_filtered_empty_and_nonmatching(self):
        for frame in (pd.DataFrame(), pd.DataFrame({"매출처코드": ["50002"]})):
            self.master.return_value = frame
            for key in forecast.CUSTOMER_SALES_FORECAST_FILTER_KEYS:
                result = forecast.get_customer_sales_forecast_result(dict(self.params, **{key: "표본"}))
                self.assertEqual(result["meta"]["row_count_total"], 0)
                self.assertIn("0건", result["message"])
                self.assertFalse(result["records"])

    def test_selected_io_with_grade_filter_and_empty_master(self):
        with patch.object(forecast, "_load_rddbc130_monthly", side_effect=AssertionError("wrong source")):
            result = forecast.get_customer_sales_forecast_result(
                dict(self.params, io_gu_list=["001"], sales_man_cd="00110", forecast_grade="A"))
        self.assertEqual(result["meta"]["row_count_total"], 0)
        self.assertFalse(result["records"])
        self.assertIn("다음월예상매출", result["columns"])

    def test_unfiltered_missing_master_and_missing_name(self):
        for master in (pd.DataFrame(), pd.DataFrame({"매출처코드": ["50001"], "매출처명": [None]})):
            self.master.return_value = master
            df = forecast.get_customer_sales_forecast_df(self.params)
            self.assertEqual(df["매출처코드"].tolist(), ["50001"])
            self.assertEqual(df["매출처명"].tolist(), [""])
            self.assertEqual(df["총매출액"].tolist(), [121])

    def test_error_preserves_chat_source(self):
        from tools.check_payment_source_nlq import SourceQuery
        h = SourceQuery()
        h.setUp()
        self.addCleanup(h.doCleanups)
        h.state["__sims_current_table_source_key"] = "previous"
        with (patch.object(analytics_views, "_render_customer_sales_forecast_form", return_value=(True, self.params)),
              patch.object(analytics_views, "get_customer_sales_forecast_result", side_effect=ValueError("test-private")),
              self.assertLogs(analytics_views.log, level="ERROR")):
            payload = analytics_views.render_customer_sales_forecast_analysis()
        self.assertEqual(payload["meta"]["result_status"], "query_error")
        self.assertNotIn("test-private", payload["message"])
        before = len(h.room["messages"])
        chat.push_sims_result_to_chat(payload, payload["action"])
        self.assertGreater(len(h.room["messages"]), before)
        self.assertEqual(h.state["__sims_current_table_source_key"], "previous")


class ChatSubmission(unittest.TestCase):
    def setUp(self):
        from tools.check_payment_chat_runtime import Runtime
        self.rt = Runtime()
        self.rt.setUp()
        self.addCleanup(self.rt.doCleanups)
        self.enterContext(patch.object(balance.common, "allow_result", return_value=True))

    def test_staff_passed_to_registered_service(self):
        from tools.check_vendor_turnover_l5_def import TurnoverReport

        def result(params, **kwargs):
            detail = TurnoverReport().detail()
            detail["담당자코드"] = "00110"
            detail["담당자명"] = "박표본"
            return turnover.build_result("sales", detail, params, turnover.common.query_scope("IO_READ"),
                                         self.rt.h.room["id"])

        with (patch.object(balance, "current_vendor_staff_options", return_value={"00110": "박표본"}),
              patch.object(balance, "balance_code_options", side_effect=AssertionError("spurious lookup")),
              patch.object(turnover, "get_sales_result", side_effect=result) as service):
            self.rt.submit("2026년 10월 31일 기준 매출처 회전일 조회 담당자 박표본")
        service.assert_called_once()
        self.assertEqual(self.rt.h.room["messages"][-1]["meta"]["row_count_total"], 2)
        params = service.call_args.args[0]
        self.assertEqual(turnover.normalize("sales", params)["filters"], {"staff_codes": ("00110",)})

    def test_purchase_balance_top_and_history(self):
        source = pd.DataFrame([row(f"{i:05}", i, i) for i in range(305)], dtype=object)
        source["거래처구분"] = "purchase"
        with patch.object(balance, "load", return_value=(source, {})) as read:
            self.rt.submit("11월 매입처 잔고내역서")
            old = self.rt.h.room["messages"][-1]["meta"]["table_key"]
            self.rt.submit("현재표 이월장부잔고 top 10")
            first = self.rt.h.room["messages"][-1]["meta"]
            self.assertEqual(first["row_count_total"], 10)
            self.assertNotEqual(first["table_key"], old)
            self.rt.submit("현재표 이월장부잔고 하위 2건")
            messages = self.rt.h.room["messages"]
            second = messages[-1]["meta"]
            self.assertEqual(second["row_count_total"], 2)
            self.assertEqual(self.rt.h.state["__sims_export_tables_by_key"][second["table_key"]]
                             ["이월장부잔고"].tolist(), [295, 296])
            self.assertTrue(any(m.get("meta", {}).get("table_key") == old for m in messages))
            self.assertFalse(self.rt.h.state["__queue_ai"])
        read.assert_called_once()


class ScopeDenial(unittest.TestCase):
    def test_stale_scope_stops_before_central_lookup(self):
        from app.services import erp_table_query_service as common, external_api_session
        from app.ui import ssai_login as login

        state = {"current_room": "active", external_api_session.STATE_KEY: {"epoch": 42}}
        original = dict(company_id=3, user_id="tester", epoch=42)
        with (patch.object(login.st, "session_state", state),
              patch.object(login, "get_current_permissions", return_value={"IO_READ", "EXPORT_EXCEL"}),
              patch.object(login, "get_selected_company", return_value={"company_id": 3}),
              patch.object(login, "get_current_user", return_value=SimpleNamespace(user_id="tester")),
              patch("app.services.external_api_management.load_current_api_session") as verify):
            for changed in (dict(company_id=7), dict(user_id="other"), dict(epoch=43), {}):
                meta = dict(query_scope={**original, **changed}, source_room_id="active" if changed else "other")
                for export in (False, True):
                    self.assertFalse(common.allow_result("매입처 잔고내역서", meta, export=export))
            verify.assert_not_called()
            verify.return_value = SimpleNamespace(**original, permissions={"IO_READ", "EXPORT_EXCEL"})
            self.assertTrue(common.allow_result("매입처 잔고내역서", dict(query_scope=original, source_room_id="active")))
            verify.assert_called_once()


if __name__ == "__main__":
    unittest.main(verbosity=2)
