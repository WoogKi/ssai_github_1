"""S1 authority/error contracts. Real session gates and chat submit; all DBs are doubles."""
from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pyodbc

from app.services import erp_table_query_service as common
from app.services import external_api_management as management
from app.services import external_api_session as generation
from app.services import nlq_case_log_service as audit
from app.services import ssai_auth_service as auth
from app.services import vendor_balance as balance
from app.ui import chat_middleware as chat
from app.ui import ssai_login as login
from tools import check_kpis_session_integration as session_fixture
from tools import check_payment_chat_runtime as chat_fixture
from tools.check_vendor_balance_l4_c import row

REAL_SCOPE = common.query_scope
REAL_FINALIZE = chat._append_finalized_nlq_case


class AuthorityContracts(unittest.TestCase):
    def setUp(self):
        for target in ("pyodbc.connect", "socket.socket.connect", "socket.create_connection"):
            self.enterContext(patch(target, side_effect=AssertionError("live connection forbidden")))

    def fixture(self, state=None):
        f = session_fixture.SessionGate(methodName="runTest")
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.user = replace(f.user, user_type="SSART_ADMIN", user_grade="SUPER")
        f.row = asdict(f.user)
        f.permissions[:] = ["IO_READ", "EXPORT_EXCEL"]
        f.state.update({login.SESSION_AUTH_USER: f.user, login.SESSION_COMPANY: {"company_id": 4},
                        login.SESSION_AUTH_PERMISSIONS: list(f.permissions)})
        if state is not None:
            state.update(f.state)
            f.state = state
            self.enterContext(patch.object(login.st, "session_state", state))
        return f

    def test_admin_and_general_users_need_same_read_grant(self):
        f = self.fixture()
        for user_type in ("SSART_ADMIN", "WHOLESALE_USER"):
            f.row["user_type"] = user_type
            f.state[login.SESSION_AUTH_USER] = replace(f.user, user_type=user_type)
            generation.invalidate(f.state)
            scope = REAL_SCOPE("IO_READ")
            self.assertEqual((scope["company_id"], scope["user_id"]), (4, "42"))
            self.assertEqual(REAL_SCOPE("IO_READ", expected=scope), scope)
        self.assertEqual(f.db.timeout, 10)

    def test_missing_local_grant_stops_before_central_or_erp(self):
        f = self.fixture()
        f.state[login.SESSION_AUTH_PERMISSIONS] = []
        with self.assertRaises(PermissionError) as found:
            REAL_SCOPE("IO_READ")
        self.assertEqual(found.exception.authorization_reason, "local_permission_missing")
        auth.connect_ssai_db.assert_not_called()

    def test_export_grant_is_not_implied_by_io_read(self):
        f = self.fixture()
        f.permissions.remove("EXPORT_EXCEL")
        f.state[login.SESSION_AUTH_PERMISSIONS] = list(f.permissions)
        scope = REAL_SCOPE("IO_READ")
        with self.assertRaises(PermissionError):
            REAL_SCOPE("IO_READ", expected=scope, export=True)
        self.assertTrue(common.allow_result("매출처 잔고내역서", {"query_scope": scope}))
        self.assertFalse(common.allow_result("매출처 잔고내역서", {"query_scope": scope}, export=True))

    def test_fresh_grant_revocation_does_not_use_login_cache(self):
        f = self.fixture()
        old = REAL_SCOPE("IO_READ")
        f.permissions.remove("IO_READ")
        with self.assertRaises(PermissionError) as found:
            REAL_SCOPE("IO_READ", expected=old)
        self.assertEqual(found.exception.authorization_reason, "fresh_permission_missing")
        self.assertNotEqual(old["epoch"], generation.marker(f.state))

    def test_company_access_is_separate_even_for_admin(self):
        f = self.fixture()
        f.membership.return_value = [3]
        with self.assertRaises(PermissionError) as found:
            REAL_SCOPE("IO_READ")
        self.assertEqual(found.exception.authorization_reason, "company_inaccessible")
        f.read_permissions.assert_not_called()

    def test_inactive_unapproved_and_missing_user_are_real_denials(self):
        f = self.fixture()
        original = dict(f.row)
        for values in (None, dict(original, is_active=False), dict(original, approval_status="REJECTED")):
            f.row = values
            with self.assertRaises(PermissionError):
                REAL_SCOPE("IO_READ")

    def test_company_user_epoch_changes_fail_closed(self):
        f = self.fixture()
        old = REAL_SCOPE("IO_READ")
        for key, value in (("company_id", 3), ("user_id", "another"), ("epoch", old["epoch"] + 1)):
            with self.subTest(key=key), self.assertRaises(PermissionError):
                REAL_SCOPE("IO_READ", expected=dict(old, **{key: value}))
        f.state[login.SESSION_COMPANY] = {"company_id": 3}
        generation.invalidate(f.state)
        with self.assertRaises(PermissionError):
            REAL_SCOPE("IO_READ", expected=old)

    def test_logout_and_company_selection_mode_stop_without_central(self):
        f = self.fixture()
        for update in ({login.SESSION_AUTH_USER: None}, {login.SESSION_COMPANY_PICK_MODE: True}):
            with patch.dict(f.state, update), self.assertRaises(PermissionError):
                REAL_SCOPE("IO_READ")
        auth.connect_ssai_db.assert_not_called()

    def test_switch_during_central_verification_cannot_attach_old_response(self):
        f = self.fixture()
        def switch(*args, **kwargs):
            f.state[login.SESSION_COMPANY] = {"company_id": 3}
            generation.invalidate(f.state)
            return f.permissions
        f.read_permissions.side_effect = switch
        with self.assertRaises(PermissionError) as found:
            REAL_SCOPE("IO_READ")
        self.assertEqual(found.exception.authorization_reason, "session_changed")

    def test_central_failure_is_not_permission_denied_and_default_api_still_denies(self):
        f = self.fixture()
        before = generation.marker(f.state)
        f.read_permissions.side_effect = pyodbc.OperationalError("08001", "synthetic private connection")
        self.assertIsNone(management.load_current_api_session())
        self.assertNotEqual(generation.marker(f.state), before)
        with self.assertRaises(management.SessionVerificationError) as found:
            REAL_SCOPE("IO_READ")
        self.assertEqual(found.exception.sqlstate, "08001")
        self.assertEqual(found.exception.authorization_stage, "selected_company_permissions")
        self.assertNotIn("private", str(found.exception))
        f.db.close.assert_called()

    def test_central_stage_delay_measured_without_sleep_or_sensitive_values(self):
        f = self.fixture()
        clock = [0.0]
        def delayed(*args, **kwargs):
            clock[0] += 19.161
            raise pyodbc.OperationalError("HYT00", "synthetic-private-password")
        f.read_permissions.side_effect = delayed
        with (patch.object(management, "perf_counter", side_effect=lambda: clock[0]),
              patch.object(common, "perf_counter", side_effect=lambda: clock[0]),
              self.assertLogs("ssai", level="INFO") as captured,
              self.assertRaises(management.SessionVerificationError)):
            REAL_SCOPE("IO_READ")
        text = " ".join(captured.output)
        self.assertIn("19161.0", text)
        self.assertIn("central_stage=selected_company_permissions", text)
        self.assertIn("central_error_class=OperationalError", text)
        self.assertIn("outcome=error", text)
        self.assertNotIn("synthetic-private-password", text)

    def test_cached_result_denied_on_room_change(self):
        f = self.fixture()
        scope = REAL_SCOPE("IO_READ")
        f.state["current_room"] = "other"
        before = f.read_permissions.call_count
        self.assertFalse(common.allow_result("매입처 잔고내역서", {"query_scope": scope, "source_room_id": "original"}))
        self.assertEqual(f.read_permissions.call_count, before)

    def test_source_connect_and_execute_attempts_are_distinct(self):
        events = []
        with (common.observe_detail_query(events.append),
              patch.object(auth, "connect_company_db", side_effect=pyodbc.OperationalError("08001", "private")),
              self.assertRaises(common.BoundSelectError)):
            common.execute_bound_select("SELECT 1", (), company_id=3)
        self.assertEqual(events, ["source_connect"])

    def test_status_contract_preserves_permission_and_true_empty(self):
        for status in ("permission_denied", "timeout", "error", "query_error", "no_data"):
            self.assertEqual(audit._result_status({"result_status": status}, total_rows=0,
                             candidate_count=None), (status, status, "payload"))

    def chat_runtime(self):
        rt = chat_fixture.Runtime(methodName="runTest")
        rt.setUp()
        self.addCleanup(rt.doCleanups)
        f = self.fixture(rt.h.state)
        rt.h.room.update(company_id=4, user_id="42")
        self.enterContext(patch.object(common, "query_scope", side_effect=REAL_SCOPE))
        self.enterContext(patch.object(chat, "_append_finalized_nlq_case", side_effect=REAL_FINALIZE))
        folder = tempfile.TemporaryDirectory(prefix="s1_case_")
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "cases.jsonl"
        self.enterContext(patch.object(audit, "resolve_nlq_case_log_path", return_value=path))
        return rt, f, path

    def test_chat_sales_purchase_normal_no_data_and_real_denial(self):
        rt, f, path = self.chat_runtime()
        frame = pd.DataFrame([row("00008", 10, 9)], dtype=object)
        with patch.object(balance, "load", return_value=(frame, {})) as source:
            for title in ("매출처 잔고내역서", "매입처 잔고내역서"):
                rt.submit("10월 " + title)
                item = rt.h.room["messages"][-1]
                self.assertEqual(item["action"], title, str(item))
                self.assertEqual(item["meta"]["result_status"], "success")
            old_key = rt.h.state["__sims_current_table_source_key"]
            previous = rt.h.state["__sims_export_tables_by_key"][old_key].copy()
            f.state[login.SESSION_AUTH_PERMISSIONS] = []
            before = source.call_count
            rt.submit("10월 매출처 잔고내역서")
            self.assertEqual(source.call_count, before)
            self.assertEqual(rt.h.room["messages"][-1]["meta"]["result_status"], "permission_denied")
            self.assertEqual(rt.h.state["__sims_current_table_source_key"], old_key)
            pd.testing.assert_frame_equal(rt.h.state["__sims_export_tables_by_key"][old_key], previous)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8").splitlines()[-1])["result_status"], "permission_denied")
            f.state[login.SESSION_AUTH_PERMISSIONS] = list(f.permissions)
            source.return_value = (pd.DataFrame(), {})
            rt.submit("10월 매입처 잔고내역서")
            self.assertEqual(rt.h.room["messages"][-1]["meta"]["result_status"], "no_data")
            self.assertEqual(json.loads(path.read_text(encoding="utf-8").splitlines()[-1])["result_status"], "no_data")

    def test_chat_service_entry_authority_timeout_matches_operating_shape(self):
        rt, f, path = self.chat_runtime()
        frame = pd.DataFrame([row("00008", 10, 9)], dtype=object)
        with patch.object(balance, "load", return_value=(frame, {})):
            rt.submit("10월 매출처 잔고내역서")
        old_key = rt.h.state["__sims_current_table_source_key"]
        old_source = rt.h.state["__sims_export_tables_by_key"][old_key].copy()
        old_meta = dict(rt.h.room["messages"][-1]["meta"])
        count = [0]
        def permissions(*args, **kwargs):
            count[0] += 1
            if count[0] == 2:
                raise pyodbc.OperationalError("HYT00", "private SQL and password")
            return f.permissions
        f.read_permissions.side_effect = permissions
        with patch.object(balance, "load") as source, self.assertLogs("ssai", level="INFO") as captured:
            rt.submit("10월 매출처 잔고내역서")
        source.assert_not_called()
        item = rt.h.room["messages"][-1]
        self.assertEqual(item["meta"]["result_status"], "timeout", str(item))
        self.assertEqual(item["meta"]["source_call_count"], 0)
        self.assertEqual(item["meta"]["source_connection_attempts"], 0)
        self.assertEqual(item["meta"]["authorization_stage"], "selected_company_permissions")
        self.assertIn("권한 확인 응답 시간이 초과", str(item))
        self.assertIn("request_id=" + item["meta"]["nlq_trace_request_id"], " ".join(captured.output))
        self.assertNotIn("private", str(item))
        record = json.loads(path.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(record["result_status"], "timeout")
        self.assertEqual(rt.h.state["__sims_current_table_source_key"], old_key)
        pd.testing.assert_frame_equal(rt.h.state["__sims_export_tables_by_key"][old_key], old_source)
        self.assertFalse(common.allow_result("매출처 잔고내역서", old_meta))

    def test_chat_business_db_errors_and_program_error_not_denied(self):
        rt, f, path = self.chat_runtime()
        for exc, expected in ((common.BoundSelectError(pyodbc.OperationalError("HYT00", "private")), "timeout"),
                              (common.BoundSelectError(pyodbc.OperationalError("08001", "private")), "error"),
                              (RuntimeError("private program detail"), "error")):
            with self.subTest(expected=expected), patch.object(balance, "load", side_effect=exc):
                rt.submit("10월 매입처 잔고내역서")
                item = rt.h.room["messages"][-1]
                self.assertEqual(item["meta"]["result_status"], expected)
                if expected == "timeout":
                    self.assertIn("ERP 조회 응답 시간이 초과", str(item))
                self.assertNotIn("private", str(item))
                self.assertEqual(json.loads(path.read_text(encoding="utf-8").splitlines()[-1])["result_status"], expected)

    def test_all_financial_actions_keep_registered_read_export_policy(self):
        for action in ("매출처 잔고내역서", "매입처 잔고내역서", "매출원장", "매입원장", "입출금 조회"):
            self.assertEqual(common.scoped_action(action), "IO_READ")


if __name__ == "__main__":
    unittest.main()
