"""D2 driver type contracts and complete vendor-scope publication flows."""

import ast
import logging
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch

import pandas as pd
import pyodbc

from app.services import erp_table_query_service as common, vendor_balance as balance
from app.ui.current_table_followups.action_dispatcher import (
    handle_current_table_followup_by_action,
)
from tools import check_vendor_balance_l4_d as fixture


def main_publisher(state):
    tree = ast.parse(
        (
            Path(__file__).resolve().parents[1] / "app/Lmstudio_SSAI_chat_main.py"
        ).read_text(encoding="utf-8-sig")
    )
    functions = [
        n
        for n in tree.body
        if isinstance(n, ast.FunctionDef)
        and n.name in {"_current_table_push_table", "_merge_current_table_push_meta"}
    ]
    protected = next(
        ast.literal_eval(n.value.args[0])
        for n in tree.body
        if isinstance(n, ast.Assign)
        and any(
            isinstance(t, ast.Name)
            and t.id == "_CURRENT_TABLE_PUSH_META_PROTECTED_KEYS"
            for t in n.targets
        )
    )
    env = dict(
        pd=pd,
        uuid=uuid,
        log=logging.getLogger("d2"),
        st=SimpleNamespace(session_state=state),
        _CURRENT_TABLE_PUSH_META_PROTECTED_KEYS=protected,
        _current_table_fill_alias_values=lambda df: df,
        _current_table_clean_none_for_display=lambda df: df,
    )
    exec(
        compile(ast.Module(body=functions, type_ignores=[]), "main-publish", "exec"),
        env,
    )
    return env["_current_table_push_table"]


class BalanceD2(TestCase):
    def test_staff_add_remove_kind_and_failure_preserve_source(self):
        from tools.check_payment_source_nlq import SourceQuery

        h = SourceQuery()
        h.setUp()
        self.addCleanup(h.doCleanups)
        f = fixture.BalanceNLQ()
        f.setUp()
        self.addCleanup(f.doCleanups)
        with (
            patch.object(balance, "load", return_value=(f.frame, {})) as load,
            patch.object(
                balance,
                "current_vendor_staff_options",
                return_value={"001": "박진석", "002": "정원희"},
            ),
            patch.object(
                balance, "balance_code_options", return_value={"K": "종합병원"}
            ),
            patch.object(common, "allow_result", return_value=True),
        ):
            h.submit("10월 박진석 담당 매출처 잔고내역서")
            self.assertEqual(load.call_args.args[1]["filters"]["staff_codes"], ["001"])
            h.submit("정원희도 포함해줘")
            self.assertEqual(
                load.call_args.args[1]["filters"]["staff_codes"], ["001", "002"]
            )
            h.submit("종합병원만 보여줘")
            self.assertEqual(load.call_count, 2)
            h.submit("담당자 조건은 없애줘")
            self.assertEqual(load.call_args.args[1]["filters"], {"vendor_kind": ["K"]})
            h.submit("거래처종류도 전체로 해줘")
            self.assertEqual(load.call_args.args[1]["filters"], {})
            self.assertEqual(load.call_count, 4)
            key = h.state["__sims_current_table_source_key"]
            with patch.object(
                balance, "load", side_effect=ValueError("source failure")
            ):
                h.submit("11월 1일부터 3일까지로 해줘")
            self.assertEqual(h.state["__sims_current_table_source_key"], key)

    def test_ascii_binding_is_opt_in_and_preserves_unicode_and_values(self):
        connection, cursor = MagicMock(), MagicMock()
        connection.cursor.return_value = cursor
        cursor.description = [("value",)]
        cursor.fetchall.return_value = [(1,)]
        values = ("00008", "20261001", "종합병원", -123456789012345678, None, "")
        with patch(
            "app.services.ssai_auth_service.connect_company_db", return_value=connection
        ):
            common.execute_bound_select("SELECT ?", (v for v in values), company_id=3)
            cursor.setinputsizes.assert_not_called()
            with common.ascii_text_bindings():
                common.execute_bound_select("SELECT ?", values, company_id=3)
            self.assertEqual(
                cursor.setinputsizes.call_args.args[0],
                [
                    (pyodbc.SQL_VARCHAR, 5, 0),
                    (pyodbc.SQL_VARCHAR, 8, 0),
                    None,
                    None,
                    None,
                    (pyodbc.SQL_VARCHAR, 1, 0),
                ],
            )
            self.assertEqual(cursor.execute.call_args.args[1:], values)
            self.assertEqual(connection.timeout, 10)
            cursor.setinputsizes.reset_mock()
            common.execute_bound_select("SELECT ?", values, company_id=3)
            cursor.setinputsizes.assert_not_called()

    def test_ascii_context_resets_after_failure(self):
        with self.assertRaises(RuntimeError), common.ascii_text_bindings():
            raise RuntimeError("failure")
        self.assertFalse(common._ascii_text_binding.get())

    def test_current_table_effective_scope_and_fresh_query(self):
        from tools.check_payment_source_nlq import SourceQuery

        h = SourceQuery()
        h.setUp()
        self.addCleanup(h.doCleanups)
        f = fixture.BalanceNLQ()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.frame["거래처종류명"] = ["종합병원" if i % 2 else "약국" for i in range(305)]
        f.frame["거래처종류코드"] = ["H" if i % 2 else "P" for i in range(305)]
        tree = ast.parse(
            (
                Path(__file__).resolve().parents[1] / "app/Lmstudio_SSAI_chat_main.py"
            ).read_text(encoding="utf-8-sig")
        )
        functions = [
            n
            for n in tree.body
            if isinstance(n, ast.FunctionDef)
            and n.name
            in {"_current_table_push_table", "_merge_current_table_push_meta"}
        ]
        protected = next(
            ast.literal_eval(n.value.args[0])
            for n in tree.body
            if isinstance(n, ast.Assign)
            and any(
                isinstance(t, ast.Name)
                and t.id == "_CURRENT_TABLE_PUSH_META_PROTECTED_KEYS"
                for t in n.targets
            )
        )
        env = dict(
            pd=pd,
            uuid=uuid,
            log=logging.getLogger("d2"),
            st=SimpleNamespace(session_state=h.state),
            _CURRENT_TABLE_PUSH_META_PROTECTED_KEYS=protected,
            _current_table_fill_alias_values=lambda df: df,
            _current_table_clean_none_for_display=lambda df: df,
        )
        exec(
            compile(
                ast.Module(body=functions, type_ignores=[]), "main-publish", "exec"
            ),
            env,
        )
        with (
            patch.object(balance, "load", return_value=(f.frame, {})) as load,
            patch.object(
                balance,
                "balance_code_options",
                return_value={"H": "종합병원", "P": "약국"},
            ),
            patch.object(common, "allow_result", return_value=True),
        ):
            h.submit("10월 매출처 잔고내역서")

            def follow(q):
                key = h.state["__sims_current_table_source_key"]
                frame = h.state["__sims_export_tables_by_key"][key]
                meta = h.state["__sims_export_table_provenance_by_key"][key]
                self.assertTrue(
                    handle_current_table_followup_by_action(
                        df=frame,
                        query=q,
                        top_n=10,
                        table_key=key,
                        source_action="매출처 잔고내역서",
                        helpers={
                            "push_table": env["_current_table_push_table"],
                            "push_notice": Mock(),
                        },
                        log=Mock(),
                        source_meta=meta,
                    )
                )
                new = h.state["__sims_current_table_source_key"]
                return h.state["__sims_export_tables_by_key"][new]

            self.assertEqual(len(follow("현재표 기말장부잔고 상위 10개")), 10)
            self.assertEqual(len(follow("현재표 종합병원만 보여줘")), 5)
            for q in (
                "현재표 담당자별 집계",
                "현재표 전체 합계",
                "현재표 거래처별로 다시 보여줘",
            ):
                self.assertEqual(len(follow(q)), 5)
            self.assertEqual(load.call_count, 1)
            h.submit("종합병원 매출처 잔고내역서")
            self.assertEqual(load.call_count, 2)
            params = load.call_args.args[1]
            self.assertNotIn("display", params)
            self.assertEqual(params["filters"], {"vendor_kind": ["H"]})

    def test_purchase_candidate_and_display_export_sequence(self):
        from tools.check_payment_source_nlq import SourceQuery, vendor_rows
        from tools.check_vendor_balance_l4_c import row

        h = SourceQuery()
        h.setUp()
        self.addCleanup(h.doCleanups)
        with (
            patch.object(
                balance,
                "load",
                return_value=(pd.DataFrame([row("20811", 30, 20)], dtype=object), {}),
            ) as load,
            patch.object(balance, "balance_code_options", return_value={}),
            patch.object(
                common,
                "scoped_vendor_options",
                return_value=vendor_rows(
                    ("10047", "삼진제약"), ("20811", "삼진제약 간납")
                ),
            ),
            patch.object(common, "allow_result", return_value=True),
        ):
            h.submit("10월 삼진제약 매입처 잔고내역서")
            # D3 policy supersedes the old balance-only candidate expectation.
            self.assertEqual(load.call_count, 1)
            self.assertEqual(load.call_args.args[1]["filters"]["vendor_name"], "삼진제약")
            key = h.state["__sims_current_table_source_key"]
            df = h.state["__sims_export_tables_by_key"][key]
            meta = h.state["__sims_export_table_provenance_by_key"][key]
            notice = Mock()
            publish = main_publisher(h.state)
            for q in (
                "입출금 상세로 보여줘",
                "현재표 장부잔고와 실잔고 차이는?",
                "현재표 담당자별 집계",
                "현재표 거래처별로 다시 보여줘",
                "현재표 Excel로 저장해줘",
            ):
                key = h.state["__sims_current_table_source_key"]
                df = h.state["__sims_export_tables_by_key"][key]
                meta = h.state["__sims_export_table_provenance_by_key"][key]
                self.assertTrue(
                    handle_current_table_followup_by_action(
                        df=df,
                        query=q,
                        top_n=10,
                        table_key=key,
                        source_action="매입처 잔고내역서",
                        helpers={"push_notice": notice, "push_table": publish},
                        log=Mock(),
                        source_meta=meta,
                    )
                )
                if "차이" in q or "Excel" in q:
                    self.assertEqual(
                        notice.call_args.kwargs["extra_meta"]["result_status"],
                        "success",
                    )
                self.assertEqual(df.iloc[0]["거래처코드"], "20811")
            self.assertEqual(load.call_count, 1)

    def test_viewport_policy_does_not_truncate_source(self):
        from app.ui.sims_table_display import resolve_sims_table_height

        self.assertEqual(resolve_sims_table_height(1, fit_content=True), "content")
        self.assertEqual(resolve_sims_table_height(10, fit_content=True), "content")
        for n in (15, 39, 56, 71, 300):
            self.assertEqual(resolve_sims_table_height(n, fit_content=True), 520)
        self.assertEqual(resolve_sims_table_height(100, max_height=400), 400)
