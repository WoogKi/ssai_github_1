"""Data-source and authority fences for the common ERP ZIP boundary."""
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, main
from unittest.mock import patch
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from streamlit.runtime.scriptrunner_utils.exceptions import StopException
from app.ui import order_excel_export as ui
from app.services import order_vendor_recalculation as vendor
from app.services.business_calendar_service import kst_today
from app.services.order_vendor_recalculation import OpenOrdersChanged
from tools.check_order_excel_button import full_source


class DownloadFinalize(TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        from app.services.external_api_session import STATE_KEY
        from app.ui import ssai_login as login
        self.state = {"current_room":"room", "__sims_current_table_source_key":"table",
                      login.SESSION_AUTH_USER:SimpleNamespace(user_id=42),
                      login.SESSION_COMPANY:{"company_id":3},
                      login.SESSION_AUTH_PERMISSIONS:['IO_READ','EXPORT_EXCEL'], STATE_KEY:{'epoch':7}}
        self.st = self.stack.enter_context(patch.object(ui, "st"))
        self.st.session_state = self.state
        self.st.button.return_value = True
        self.stack.enter_context(patch("app.ui.ssai_login.get_current_user", return_value=SimpleNamespace(user_id=42)))
        self.stack.enter_context(patch("app.ui.ssai_login.get_selected_company", return_value={"company_id":3}))
        self.scope = {"company_id":3,"user_id":"42","epoch":7}
        self.authorize = self.stack.enter_context(patch.object(ui, "query_scope", return_value=dict(self.scope)))
        self.source = self.stack.enter_context(patch.object(ui, "erp_export_source", side_effect=vendor.erp_export_source))
        self.stack.enter_context(patch.object(vendor, '_owner', return_value=('42', '3', 'room')))
        self.stack.enter_context(patch('streamlit.session_state', self.state))
        self.stack.enter_context(patch.object(ui, '_delivery_state', return_value=lambda: dict(self.state)))
        self.inbound = self.stack.enter_context(patch.object(ui, "verify_erp_open_orders"))
        self.build = self.stack.enter_context(patch.object(ui.export, "build_download", wraps=ui.export.build_download))
        self.key = "__sims_download_bytes::order_erp::qa"

    def set_table(self, hospital=False):
        self.frame = full_source("hospital3" if hospital else "general3")
        self.action = "병원발주계산" if hospital else "발주 계산"
        self.meta = {"table_key":"table","row_count_total":len(self.frame),"order_query_scope":self.scope,
                     "order_vendor_recalculation_token":"token","quantity_edit_revision":0}
        self.state[vendor.LATEST] = 'token'
        self.state[vendor.CACHE] = {'token': dict(owner=('42','3','room'), table_key='table',
            query_scope=self.scope, sources={'erp_order_recheck': (time.monotonic(), {}, {}),
                                            'input_order_date': kst_today().isoformat()})}
        self.state["sims_export_tables"] = {"table":self.frame}
        self.state["__sims_export_table_provenance_by_key"] = {"table":{
            "user_id":"42", "company_id":"3","room_id":"room","table_key":"table",
            "action":self.action,"rows":len(self.frame),"columns":list(self.frame),
        }}

    def render(self):
        ui.render_order_erp_export(self.frame,self.meta,action=self.action,table_key="table",
                                   key_suffix="qa",source_status="full")

    def test_hospital_valid_repeated_render_builds_only_once(self):
        self.set_table(hospital=True)
        self.render()
        self.render()
        self.inbound.assert_called_once()
        self.build.assert_called_once()
        self.assertEqual(self.authorize.call_count,3)
        deliver = self.st.download_button.call_args.kwargs['data']
        self.assertEqual(deliver(), self.state[self.key]['artifact'].data)
        with self.assertRaises(PermissionError):
            deliver()
        self.assertTrue(self.state[self.key]['delivered'])

    def test_file_request_after_switch_rejects_prepared_bytes(self):
        for hospital in (False, True):
            self.state['__sims_current_table_source_key'] = 'table'
            self.set_table(hospital=hospital)
            self.render()
            deliver = self.st.download_button.call_args.kwargs['data']
            self.state['__sims_current_table_source_key'] = 'new_non_order_table'
            with self.assertRaisesRegex(ValueError, '이전 발주 계산'):
                deliver()
            self.state.pop(self.key)

    def test_file_request_after_local_permission_revocation_rejects(self):
        self.set_table()
        self.render()
        deliver = self.st.download_button.call_args.kwargs['data']
        self.state['ssai_auth_permissions'] = ['IO_READ']
        with self.assertRaises(PermissionError):
            deliver()

    def test_general_fresh_preparation_after_revision_or_expiry(self):
        self.set_table()
        self.render()
        self.meta["quantity_edit_revision"] += 1
        self.st.button.return_value = False
        self.render()
        self.assertNotIn(self.key,self.state)
        self.st.button.return_value = True
        self.render()
        self.state[self.key]["prepared_at"] = time.monotonic()-61
        self.render()
        self.assertEqual(self.inbound.call_count,3)
        self.assertEqual(self.build.call_count,3)

    def test_pending_change_or_failure_never_delivers_prior_bytes(self):
        for failure in (OpenOrdersChanged([{"제품코드":"00001","기존 미입고(전체 적용처)":10,
                                           "최신 미입고(전체 적용처)":11}]), TimeoutError("test")):
            self.set_table()
            self.inbound.side_effect = failure
            self.render()
            self.assertNotIn(self.key,self.state)
        self.st.dataframe.assert_called_once()
        self.build.assert_not_called()
        self.st.download_button.assert_not_called()

    def test_stop_propagates_and_no_bytes_published(self):
        self.set_table()
        self.inbound.side_effect = StopException()
        with self.assertRaises(StopException):
            self.render()
        self.assertNotIn(self.key,self.state)
        self.st.download_button.assert_not_called()

    def test_revision_vendor_or_canonical_workbench_change_during_recheck(self):
        changes = [
            lambda:self.meta.update(quantity_edit_revision=1),
            lambda:self.meta.update(actual_vendor_basis="제품등록 발주처"),
            lambda:self.state["sims_export_tables"].update(table=self.frame.copy()),
            lambda:self.state.update(current_room="other"),
        ]
        for change in changes:
            self.state["current_room"] = "room"
            self.set_table()
            self.inbound.side_effect = lambda *args: change()
            self.render()
            self.assertNotIn(self.key,self.state)
        self.build.assert_not_called()
        self.st.download_button.assert_not_called()

    def test_revocation_between_preparation_and_delivery(self):
        self.set_table()
        self.authorize.side_effect = [dict(self.scope), PermissionError()]
        self.render()
        self.build.assert_called_once()
        self.st.download_button.assert_not_called()
        self.assertNotIn(self.key,self.state)

    def test_zero_orders_do_not_verify_pending_or_build(self):
        self.set_table()
        self.frame["실제 발주수량"] = 0
        self.render()
        self.inbound.assert_not_called()
        self.build.assert_not_called()
        self.st.download_button.assert_not_called()


if __name__ == "__main__":
    main(verbosity=2)
