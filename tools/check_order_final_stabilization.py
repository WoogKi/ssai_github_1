"""회귀: 조회 권한 재검증, 중단 진단, 편집의 실패 시 원본 보존."""
from contextlib import ExitStack
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
import logging
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import streamlit as st
from streamlit.runtime.scriptrunner_utils.exceptions import RerunException
from streamlit.runtime.scriptrunner_utils.script_requests import RerunData

from app.services import erp_table_query_service as authz, external_api_management as central
from app.services.external_api_session import marker
from app.ui import chat_middleware as chat, order_calculation_editor as edit
from tools.check_order_calculation_contract import fixture
from app.services.order_calculation_service import assemble_result


class Stabilization(unittest.TestCase):
    def setUp(self):
        self.state = {"current_room": "test-room"}
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(st, "session_state", self.state))
        self.stack.enter_context(patch("app.ui.ssai_login.get_current_user", return_value=SimpleNamespace(user_id=42)))
        self.stack.enter_context(patch("app.ui.ssai_login.get_selected_company", return_value={"company_id": 7}))
        self.stack.enter_context(patch("app.ui.ssai_login.get_current_permissions", return_value={"IO_READ", "EXPORT_EXCEL"}))
        self.scope = {"company_id": 7, "user_id": "42", "epoch": marker(self.state)}
        self.verification = self.stack.enter_context(patch.object(central, "load_current_api_session",
            return_value=SimpleNamespace(permissions={"IO_READ", "EXPORT_EXCEL"}, company_id=7,
                                         user_id="42", epoch=self.scope["epoch"])))
        self.meta = {"table_key":"fixture","order_query_scope":self.scope,"source_room_id":"test-room"}

    def test_script_control_not_reported_as_db_error(self):
        def interrupted(*, diagnostics, **kwargs):
            diagnostics["stage"] = "session_binding"
            raise RerunException(RerunData())
        self.verification.side_effect = interrupted
        with self.assertLogs("ssai", logging.INFO) as captured, self.assertRaises(RerunException):
            authz.query_scope("IO_READ", expected=self.scope)
        self.assertIn("outcome=interrupted", captured.output[-1])
        self.assertIn("central_stage=session_binding central_error_class=RerunException", captured.output[-1])
        self.verification.assert_called_once()

    def test_no_stale_authority_on_error_permission_change_or_company_switch(self):
        self.assertTrue(authz.allow_result("발주 계산", self.meta))
        self.verification.side_effect = central.SessionVerificationError(RuntimeError("NOT_FOR_LOG"), "central_user")
        with self.assertLogs("ssai", logging.ERROR) as captured:
            self.assertFalse(authz.allow_result("발주 계산", self.meta))
            self.assertFalse(authz.allow_result("발주 계산", self.meta, export=True))
        self.assertIn("central_stage=central_user central_error_class=RuntimeError", captured.output[-1])
        self.assertNotIn("NOT_FOR_LOG", str(captured.output))
        self.verification.side_effect = None
        session = self.verification.return_value
        session.permissions = {"EXPORT_EXCEL"}
        self.assertFalse(authz.allow_result("발주 계산", self.meta, export=True))
        session.permissions = {"IO_READ"}
        self.assertTrue(authz.allow_result("발주 계산", self.meta))
        self.assertFalse(authz.allow_result("발주 계산", self.meta, export=True))
        session.epoch += 1
        self.assertFalse(authz.allow_result("발주 계산", self.meta))
        self.state["current_room"] = "other-room"
        self.verification.reset_mock()
        self.assertFalse(authz.allow_result("발주 계산", self.meta))
        self.verification.assert_not_called()

    def test_edit_fresh_failure_then_distinct_events_and_session_history(self):
        params, sources = fixture()
        frame = assemble_result(params, sources)
        self.assertGreater(len(frame), 0)
        self.state.update(sims_export_tables={"fixture": frame}, sims_tables={"fixture":frame},
                          __sims_current_table_source_key="fixture")
        old = {"id":"message","meta":dict(self.meta)}
        item = {"id":"message","meta":dict(self.meta)}
        room = {"id":"test-room","history":[old],"messages":[]}
        denied = central.SessionVerificationError(OSError("NOT_FOR_LOG"), "central_connection")
        with patch("app.db.mssql_client.get_current_company_id", return_value=7), \
             patch("app.ui.order_calculation_presentation.render_order_toolbar", return_value=(1,1)), \
             patch.object(chat, "_get_current_room_from_session", return_value=room), \
             patch.object(chat, "_build_sims_context_from_result") as context, \
             patch.object(st, "data_editor") as widget, patch.object(st, "error"):
            def render():
                edit.render_actual_quantity_editor(item,item["meta"],download_uid="fixture")
                return widget.call_args.kwargs
            def send(w, n):
                self.state[w["key"]] = {"edited_rows":{0:{"실제 발주수량":n}}}
                w["on_change"]()
            w = render()
            self.verification.side_effect = denied
            send(w, 73)
            self.assertIs(self.state["sims_export_tables"]["fixture"], frame)
            self.assertNotIn("quantity_edit_revision", old["meta"])
            context.assert_not_called()
            self.verification.side_effect = None
            approved = render()
            self.assertNotEqual(w["key"], approved["key"])
            send(approved, 74)
            send(approved, 74)
            send(approved, 75)
            updated = self.state["sims_export_tables"]["fixture"].iloc[0]
            self.assertEqual(updated["실제 발주수량"], Decimal(75))
            self.assertEqual(updated["추천대비수정수량"], Decimal(75)-updated["추천 발주수량"])
            self.assertEqual(old["meta"]["quantity_edit_revision"], 2)
            self.assertEqual(context.call_count, 2)
            self.assertEqual(self.verification.call_count, 3)

    def test_parent_only_never_projects_to_erp(self):
        from app.ui.order_excel_export import render_order_erp_export
        from app.services.order_excel_export import project_orders
        p,s = fixture()
        frame = assemble_result(p,s)
        with patch.object(st, "caption") as caption, patch.object(st, "download_button") as button:
            render_order_erp_export(frame, {"hospital_parent_only":True}, action="병원발주계산",
                                    table_key="fixture", key_suffix="fixture", source_status="full")
            button.assert_not_called()
            self.assertIn("대상 0건", caption.call_args.args[0])
        with self.assertRaisesRegex(ValueError, "배분행"):
            project_orders(frame, company_id=7, hospital=True)

    def test_six_parent_rows_and_scoped_code_notice(self):
        import pandas as pd
        from app.services import hospital_order_calculation_service as hospital
        from app.services.exact_product_selection import selection_note

        codes = "10409 39871 39584 40572 33286 39651".split()
        note = selection_note([*codes, "99999"], set(codes))
        self.assertIn("7개 중 허용된 조회조건에서 6개 확인", note)
        self.assertTrue(note.endswith("99999"))
        self.assertNotIn("미존재", note)
        p,s = fixture()
        single = assemble_result(p,s).iloc[0].to_dict()
        for closing in (5,25):
            rows = [{**single,"제품코드":code,"결제일자":closing,"실제 발주수량":0} for code in codes]
            payload = {"df":pd.DataFrame(rows),"meta":{"query_summary":"시험",
                "product_selection_note":note,"order_query_scope":self.scope}}
            with patch("app.services.order_vendor_recalculation.remember"):
                result = hospital._no_allocations({"company_id":7},payload,{}, {},rows,())
                self.assertEqual(result["meta"]["result_status"],"success")
                self.assertEqual(result["meta"]["positive_allocation_count"],0)
                self.assertEqual(result["meta"]["product_selection_note"],note)
                self.assertEqual(list(result["df"]["제품코드"]),codes)
                no_data = hospital._no_allocations({"company_id":7},payload,{}, {},[],())
                self.assertEqual(no_data["meta"]["result_status"],"no_data")
                self.assertNotIn("df",no_data)


if __name__ == "__main__":
    unittest.main(verbosity=2)
