"""D3 business contracts: LIKE population, current staff and comparison cards."""

from datetime import date
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
import pandas as pd

from app.services import vendor_balance as balance, vendor_balance_nlq as nlq
from app.ui import chat_middleware as chat
from app.ui.current_table_followups.action_dispatcher import (
    handle_current_table_followup_by_action,
)
from tools.check_vendor_balance_l4_c import row, SCOPE


class BalanceD3(TestCase):
    def test_total_notice_preserves_actual_chat_source(self):
        import ast
        from pathlib import Path
        from tools.check_payment_source_nlq import SourceQuery
        from tools.check_vendor_balance_l4_d2 import main_publisher

        h = SourceQuery()
        h.setUp()
        self.addCleanup(h.doCleanups)
        publish = main_publisher(h.state)
        env = publish.__globals__
        tree = ast.parse(
            (
                Path(__file__).resolve().parents[1] / "app/Lmstudio_SSAI_chat_main.py"
            ).read_text(encoding="utf-8-sig")
        )
        function = next(
            n
            for n in tree.body
            if isinstance(n, ast.FunctionDef) and n.name == "_current_table_push_notice"
        )
        exec(
            compile(
                ast.Module(body=[function], type_ignores=[]), "main-notice", "exec"
            ),
            env,
        )
        with (
            patch.object(balance, "load", return_value=(self.source, {})) as read,
            patch.object(balance.common, "allow_result", return_value=True),
        ):
            h.submit("10월 매출처 잔고내역서")
            key = h.state["__sims_current_table_source_key"]
            before = len(h.room["messages"])
            meta = h.state["__sims_export_table_provenance_by_key"][key]
            frame = h.state["__sims_export_tables_by_key"][key]
            handle_current_table_followup_by_action(
                df=frame,
                query="현재표 전체 합계",
                top_n=10,
                table_key=key,
                source_action="매출처 잔고내역서",
                helpers={
                    "push_notice": env["_current_table_push_notice"],
                    "push_table": publish,
                },
                log=Mock(),
                source_meta=meta,
            )
            self.assertEqual(h.state["__sims_current_table_source_key"], key)
            self.assertEqual(read.call_count, 1)
            self.assertEqual(len(h.room["messages"]), before + 1)
            self.assertNotEqual(h.room["messages"][-1].get("type"), "table")

    def setUp(self):
        scope = patch.object(balance.common, "query_scope", return_value=SCOPE)
        scope.start()
        self.addCleanup(scope.stop)
        self.params = balance.normalize(
            "sales", {"date_from": "20261001", "date_to": "20261031"}
        )
        rows = [row("00001", 100, 90), row("00002", 200, 190), row("00003", 300, 300)]
        for r, code, name in zip(
            rows, ("00008", "00008", "00110"), ("정원희", "정원희", "박진석")
        ):
            r["담당자코드"], r["담당자명"] = code, name
        self.source = pd.DataFrame(rows, dtype=object)

    def test_names_like_or_and_exact_code(self):
        for q, expected in [
            ("10월 대자인병원 매출처 잔고내역서", {"vendor_name": "대자인병원"}),
            ("10월 삼진제약 매입처 잔고내역서", {"vendor_name": "삼진제약"}),
            (
                "대자인병원과 동수원병원 매출처 잔고내역서",
                {"vendor_names": ["대자인병원", "동수원병원"]},
            ),
            ("거래처코드 00008 매출처 잔고내역서", {"vendor_cd": "00008"}),
        ]:
            side = "purchase" if "매입" in q else "sales"
            p = nlq.parse_balance(q, side + "_balance", today=date(2026, 12, 2))
            with patch.object(balance, "balance_code_options", return_value={}):
                nlq.resolve_entities(p, side, SCOPE)
            self.assertEqual(p["params"]["filters"], expected)
            self.assertFalse(p.get("vendor_candidate"))
            normalized = balance.normalize(side, p["params"])
            sql, args = balance.vendor_select(side, normalized, 100)
            if "vendor_names" in expected:
                self.assertIn("(V.Rd03_Ven_Nm LIKE ? OR V.Rd03_Ven_Nm LIKE ?)", sql)
                self.assertEqual(args[-2:], ("%대자인병원%", "%동수원병원%"))
        changed = nlq.parse_balance(
            "거래처명 조건은 없애줘",
            "sales_balance",
            today=date(2026, 12, 2),
            previous={
                "date_from": "20261001",
                "date_to": "20261031",
                "filters": {"vendor_name": "병원", "staff_codes": ["00008"]},
            },
        )
        self.assertEqual(changed["params"]["filters"], {"staff_codes": ["00008"]})
        self.assertTrue(nlq.condition_edit("거래처명 조건은 없애줘"))

    def test_like_period_roundtrip_and_clear_chat(self):
        from tools.check_payment_source_nlq import SourceQuery

        h = SourceQuery()
        h.setUp()
        self.addCleanup(h.doCleanups)
        with (
            patch.object(balance, "load", return_value=(self.source, {})) as read,
            patch.object(
                balance, "balance_code_options", return_value={"H": "종합병원"}
            ),
            patch.object(
                balance.common,
                "scoped_vendor_options",
                side_effect=AssertionError("no candidates"),
            ),
        ):
            h.submit("10월 대자인병원 매출처 잔고내역서")
            self.assertEqual(
                read.call_args.args[1]["filters"], {"vendor_name": "대자인병원"}
            )
            for q, start, end in [
                ("11월 1일부터 3일까지로 해줘", "20261101", "20261103"),
                ("다시 10월로 해줘", "20261001", "20261031"),
            ]:
                h.submit(q)
                self.assertEqual(read.call_args.args[1]["date_from"], start)
                self.assertEqual(read.call_args.args[1]["date_to"], end)
                self.assertEqual(
                    read.call_args.args[1]["filters"], {"vendor_name": "대자인병원"}
                )
            h.submit("거래처명 조건은 없애줘")
            self.assertEqual(read.call_args.args[1]["filters"], {})

    def test_staff_partial_code_and_typo_without_query(self):
        original = balance.build_view_result(
            "sales", self.source, self.params, expected_scope=SCOPE, room_id="r"
        )
        catalog = original["meta"]["balance_staff_catalog"]
        for phrase, expected in [
            ("현재표 담당자 정원 보여줘", 2),
            ("현재표 담당자 정원희 보여줘", 2),
            ("현재표 담당자코드 00008", 2),
            ("현재표 담당자 박진석만", 1),
        ]:
            view = nlq.snapshot_request(
                phrase,
                original["df"],
                self.params,
                dimension="담당자별",
                staff_catalog=catalog,
            )
            result = nlq.project("sales", original["df"], self.params, view, SCOPE, "r")
            self.assertEqual(
                result["meta"]["balance_summary"]["조회 거래처 수"], expected
            )
            self.assertEqual(len(result["df"]), 1)
        for phrase in (
            "현재표 담당자 정원히 보여줘",
            "현재표 담당자 정원회 보여줘",
            "현재표 박진석과 정원회만 보여줘",
        ):
            with self.assertRaises(ValueError):
                nlq.snapshot_request(
                    phrase, original["df"], self.params, staff_catalog=catalog
                )
        with self.assertRaisesRegex(ValueError, "현재 유효"):
            nlq.snapshot_request(
                "현재표 담당자 정원 보여줘",
                original["df"].iloc[2:],
                self.params,
                staff_catalog=catalog,
            )

    def test_summary_notice_preserves_source_and_explicit_table(self):
        out = balance.build_view_result(
            "sales", self.source, self.params, expected_scope=SCOPE, room_id="r"
        )
        meta = dict(out["meta"], table_key="k")
        notice, push = Mock(), Mock(return_value=True)
        with (
            patch.object(balance.common, "allow_result", return_value=True),
            patch.object(balance, "load", side_effect=AssertionError("no ERP")),
        ):
            for phrase in (
                "현재표 전체 합계",
                "현재표 기말장부잔고 합계",
                "현재표 매출금액 합계",
                "현재표 장부잔고 실잔고 차이",
                "현재표 장부와 실의 차이는?",
                "현재표 에누리잔고 합계",
                "현재표 장부재고와 실재고 차이는?",
            ):
                self.assertTrue(
                    handle_current_table_followup_by_action(
                        df=out["df"],
                        query=phrase,
                        top_n=10,
                        table_key="k",
                        source_action=out["action"],
                        helpers={"push_notice": notice, "push_table": push},
                        log=Mock(),
                        source_meta=meta,
                    )
                )
            push.assert_not_called()
            self.assertIn("잔고내역서", notice.call_args.kwargs["message"])
            handle_current_table_followup_by_action(
                df=out["df"],
                query="현재표 전체 집계표로 보여줘",
                top_n=10,
                table_key="k",
                source_action=out["action"],
                helpers={"push_notice": notice, "push_table": push},
                log=Mock(),
                source_meta=meta,
            )
            self.assertEqual(len(push.call_args.kwargs["df"]), 1)

    def test_only_live_reference_is_kept_and_user_collapse_wins(self):
        meta = {"table_key": "original", "query_scope": SCOPE, "source_room_id": "r"}
        item = {"id": "m", "action": "매출처 잔고내역서", "meta": meta}
        state = {
            "current_room": "r",
            "__sims_current_table_source_key": "effective",
            "__sims_export_table_provenance_by_key": {
                "effective": dict(meta, balance_reference_key="original")
            },
        }
        with patch.object(chat, "st", SimpleNamespace(session_state=state)):
            self.assertTrue(chat._should_full_render_sims_table(item, meta))
            self.assertFalse(
                chat._is_current_balance_reference(
                    item, dict(meta, table_key="unrelated")
                )
            )
            chat._set_old_sims_table_force_rendered(item, meta, enabled=False)
            self.assertFalse(chat._should_full_render_sims_table(item, meta))
            chat._set_old_sims_table_force_rendered(item, meta, enabled=True)
            self.assertTrue(chat._should_full_render_sims_table(item, meta))
            state["current_room"] = "other"
            self.assertFalse(chat._is_current_balance_reference(item, meta))

    def test_exact_card_value_and_negative_color(self):
        fake = Mock()
        with patch.object(chat, "st", fake):
            chat._chat_metric_card(
                "잔고",
                "-123,456,789,012,345,678 원",
                text_only=True,
                stacked=True,
                value_color="#dc2626",
            )
        html = fake.markdown.call_args.args[0]
        self.assertIn("-123,456,789,012,345,678 원", html)
        self.assertIn("#dc2626", html)
