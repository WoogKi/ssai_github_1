"""S1-A consumer boundary checks; synthetic authority only, no operating DB."""
import unittest
from unittest.mock import MagicMock, Mock, patch

import pandas as pd
import pyodbc

from app.services import erp_table_query_service as common
from app.services import external_api_management as management
from app.services import ssai_auth_service as auth
from app.services import vendor_balance as balance
from app.sims.views import rddbc_payment_views as views
from app.ui import chat_middleware as chat
from app.ui.current_table_followups.action_dispatcher import handle_current_table_followup_by_action
from tools import check_operation_stabilization_s1 as s1
from tools.check_vendor_balance_l4_c import row


class ConsumerContracts(unittest.TestCase):
    def host(self):
        h = s1.AuthorityContracts(methodName="runTest")
        h.setUp()
        self.addCleanup(h.doCleanups)
        return h

    def test_cached_financial_candidates_handle_central_failure(self):
        scope = {"company_id": 3, "user_id": "42", "epoch": 10}
        for module in (views.rddbc310_service, views.rddbc320_service, views.rddbc330_service):
            spec = module.SPEC
            prefix = "__io_detail_" + "_".join(map(str, (spec["table"], *scope.values())))
            fake = MagicMock()
            fake.session_state = {prefix + "_vendor_candidates": [("00001", "합성") ]}
            exc = management.SessionVerificationError(pyodbc.OperationalError("HYT00", "private"), "central_user")
            run = Mock()
            with (self.subTest(table=spec["table"]), patch.object(views, "st", fake),
                  patch.object(views, "query_scope", side_effect=[scope, exc])):
                result = views._view(spec, run)
                self.assertFalse(result["final"])
                fake.warning.assert_called_once()
                self.assertNotIn("private", str(fake.warning.call_args))
                run.assert_not_called()

    def test_nlq_publication_failure_keeps_central_error_classification(self):
        host = self.host()
        rt, f, path = host.chat_runtime()
        original_push = chat.push_sims_result_to_chat
        frame = pd.DataFrame([row("00008", 10, 9)], dtype=object)
        with patch.object(balance, "load", return_value=(frame, {})):
            rt.submit("10월 매입처 잔고내역서")
        previous_key = rt.h.state["__sims_current_table_source_key"]
        previous_frame = rt.h.state["__sims_export_tables_by_key"][previous_key].copy()
        def publish(result, *args, **kwargs):
            if result.get("meta", {}).get("query_scope"):
                with patch.object(auth, "get_user_permissions", side_effect=pyodbc.OperationalError("HYT00", "private")):
                    return original_push(result, *args, **kwargs)
            return original_push(result, *args, **kwargs)
        with patch.object(balance, "load", return_value=(frame, {})), patch.object(chat, "push_sims_result_to_chat", side_effect=publish):
            rt.submit("10월 매출처 잔고내역서")
        item = rt.h.room["messages"][-1]
        self.assertEqual(item["meta"]["result_status"], "timeout", str(item))
        self.assertEqual(item["meta"]["error_class"], "OperationalError")
        self.assertNotIn("private", str(item))
        self.assertEqual(rt.h.state["__sims_current_table_source_key"], previous_key)
        pd.testing.assert_frame_equal(rt.h.state["__sims_export_tables_by_key"][previous_key], previous_frame)

    def test_restore_download_analysis_and_current_fail_closed(self):
        host = self.host()
        f = host.fixture()
        scope = common.query_scope("IO_READ")
        f.state["current_room"] = "same"
        frame = pd.DataFrame([row("00008", 10, 9)], dtype=object)
        result = balance.build_view_result("sales", frame,
            balance.normalize("sales", {"date_from": "20261001", "date_to": "20261031"}),
            expected_scope=scope, room_id="same")
        meta = dict(result["meta"], table_key="synthetic")
        for failure in (PermissionError("거부"),
                        management.SessionVerificationError(pyodbc.OperationalError("08001", "private"), "central_connection"),
                        management.SessionVerificationError(pyodbc.OperationalError("HYT00", "private"), "central_user")):
            fake = MagicMock()
            fake.session_state = f.state
            with self.subTest(failure=type(failure).__name__), patch.object(management, "load_current_api_session", side_effect=failure), patch.object(chat, "st", fake):
                self.assertFalse(common.allow_result("매출처 잔고내역서", meta))
                self.assertFalse(common.allow_result("매출처 잔고내역서", meta, export=True))
                chat._render_chat_item(dict(type="table", title="매출처 잔고내역서", action="매출처 잔고내역서", meta=meta, data=frame))
                self.assertTrue(fake.caption.called)
                fake.dataframe.assert_not_called()
                chat._render_sims_result_actions_fragment(key_suffix="a", csv_bytes=b"", csv_name="a.csv",
                    excel_bytes=b"", xlsx_name="a.xlsx", prompt="분석", clicked_action="매출처 잔고내역서", clicked_meta=meta)
                fake.download_button.assert_not_called()
                runner = Mock()
                f.state["__sims_llm_analysis_runner"] = runner
                chat._run_clicked_sims_llm_analysis(prompt="분석", key_suffix="a", action="매출처 잔고내역서", analysis_ctx=meta)
                runner.assert_not_called()
                notice, push = Mock(), Mock()
                self.assertTrue(handle_current_table_followup_by_action(df=result["df"], query="현재표 전체 합계", top_n=10,
                    table_key="synthetic", source_action="매출처 잔고내역서", source_meta=meta,
                    helpers=dict(push_notice=notice, push_table=push), log=Mock()))
                self.assertEqual(notice.call_args.kwargs["extra_meta"]["result_status"], "source_unavailable")
                push.assert_not_called()
        self.assertEqual(frame.iloc[0]["거래처코드"], "00008")

    def test_company_room_user_epoch_boundaries_remain_blocked(self):
        host = self.host()
        f = host.fixture()
        scope = common.query_scope("IO_READ")
        f.state["current_room"] = "same"
        for key, value in (("company_id", 3), ("user_id", "another"), ("epoch", scope["epoch"] + 1)):
            self.assertFalse(common.allow_result("매출처 잔고내역서", {"query_scope": dict(scope, **{key: value})}))
        self.assertFalse(common.allow_result("매출처 잔고내역서", {"query_scope": scope, "source_room_id": "other"}))

    def test_strict_option_preserves_normal_grant_and_real_denial(self):
        host = self.host()
        host.fixture()
        scope = common.query_scope("IO_READ")
        meta = {"query_scope": scope}
        self.assertTrue(common.allow_result("매출처 잔고내역서", meta, raise_on_verification_error=True))
        with patch.object(management, "load_current_api_session", side_effect=PermissionError("거부")):
            self.assertFalse(common.allow_result("매출처 잔고내역서", meta, raise_on_verification_error=True))
        error = management.SessionVerificationError(RuntimeError("private"), "central_user")
        with patch.object(management, "load_current_api_session", side_effect=error):
            self.assertFalse(common.allow_result("매출처 잔고내역서", meta))
            with self.assertRaises(management.SessionVerificationError):
                common.allow_result("매출처 잔고내역서", meta, raise_on_verification_error=True)


if __name__ == "__main__":
    unittest.main()
