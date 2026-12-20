"""Exercise source query, derived card and explicit revision with synthetic ERP rows."""

from contextlib import ExitStack
import ast
from datetime import date, datetime
from pathlib import Path
import logging
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import patch
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.check_payment_basic_query import AMOUNT, SCOPE, common, fixture
from app.sims.nlq import nlq_router as router
from app.ui import chat_middleware as chat


def vendor_rows(*pairs):
    return [dict(거래처코드=code, 거래처명=name, 거래처종류="매출처",
                 거래처그룹="일반", 담당자명="현재담당") for code, name in pairs]


class SourceQuery(unittest.TestCase):
    def test_shared_candidate_number_entry_and_ledger_lifecycle(self):
        from tools.check_transaction_ledger import sample

        source = Path(__file__).resolve().parents[1] / "app/Lmstudio_SSAI_chat_main.py"
        tree = ast.parse(source.read_text(encoding="utf-8-sig"))
        candidate_check = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                               and node.name == "_is_pending_product_pick_text")
        env = {"st": SimpleNamespace(session_state=self.state)}
        exec(compile(ast.Module(body=[candidate_check], type_ignores=[]), str(source), "exec"), env)
        is_pick = env["_is_pending_product_pick_text"]
        self.sql.return_value = pd.DataFrame([
            sample("month", "202609", 0, "00", 100, vendor="53831"),
            sample("item", "20261029", 1, "500", 50, 5, vendor="53831"),
        ], dtype=object)
        self.assertFalse(is_pick("1"))
        with patch.object(common, "scoped_vendor_options", return_value=vendor_rows(
            ("53831", "대자인병원"), ("53832", "대자인의원")
        )):
            self.submit("대자인 매출원장")
        self.assertTrue(all(is_pick(value) for value in ("1", "1번", "2번 선택", "취소")))
        self.assertFalse(is_pick("입금이란 무엇인가"))
        self.room["messages"].append({
            "id": "intervening-general-answer", "role": "assistant", "content": "일반 답변",
        })
        self.submit("1")
        self.assertEqual(self.sql.call_count, 1)
        self.assertTrue(self.state["__sims_registered_pick"]["resolved_once"])
        self.assertIn("53831", self.sql.call_args.args[1])
        self.submit("2번")
        self.assertEqual(self.sql.call_count, 2)
        self.assertIn("53832", self.sql.call_args.args[1])
        self.submit("9")
        self.assertEqual(self.sql.call_count, 2)
        self.assertIn("__sims_registered_pick", self.state)
        self.submit("1")
        self.assertEqual(self.sql.call_count, 3)
        self.submit("취소")
        self.assertNotIn("__sims_registered_pick", self.state)
        self.assertFalse(is_pick("1"))

        with patch.object(common, "scoped_vendor_options", return_value=vendor_rows(
            ("53831", "대자인병원"), ("53832", "대자인의원")
        )):
            self.submit("대자인 매출원장")
        self.sql.return_value = fixture("330")
        self.submit("담보")
        self.assertNotIn("__sims_registered_pick", self.state)
        self.assertFalse(is_pick("1"))

        self.state["__io_pending_product_pick"] = {
            "action": "제품수불현황 조회", "candidates": [{"제품코드": "0001", "제품명": "표본"}],
        }
        self.assertTrue(is_pick("1"))
        self.assertEqual(router._extract_pending_product_choice_index("1"), 1)
        self.assertIsNone(router._extract_pending_product_choice_index("최근 30일"))

    def test_ledger_candidate_room_and_permission_guard(self):
        with patch.object(common, "scoped_vendor_options", return_value=vendor_rows(
            ("53831", "대자인병원"), ("53832", "대자인의원")
        )):
            self.submit("대자인 매출원장")
        self.state["current_room"] = "different-room"
        self.assertTrue(router.try_handle_nlq(
            "1", self.room, self.state, None, None, logging.getLogger("offline"),
        ))
        self.sql.assert_not_called()
        self.assertNotIn("__sims_registered_pick", self.state)
        self.state["current_room"] = self.room["id"]
        with patch.object(common, "scoped_vendor_options", return_value=vendor_rows(
            ("53831", "대자인병원"), ("53832", "대자인의원")
        )):
            self.submit("대자인 매출원장")
        self.auth.side_effect = PermissionError()
        self.submit("1")
        self.sql.assert_not_called()
        self.assertNotIn("__sims_registered_pick", self.state)

    def setUp(self):
        self.submissions = []
        from tools.check_kpis_erp_direct import DirectChecks

        context = DirectChecks()
        context.setUp()
        self.addCleanup(context.doCleanups)
        self.state = context.state
        self.room = dict(
            id="synthetic-source", user_id="42", company_id=8, messages=[], history=[]
        )
        self.state.update(current_room=self.room["id"], chat_rooms=[self.room])
        stack = self.enterContext(ExitStack())
        for target in (
            "pyodbc.connect",
            "socket.socket.connect",
            "socket.create_connection",
        ):
            stack.enter_context(patch(target, side_effect=AssertionError("offline")))
        now = datetime(2026, 11, 27)

        class FixtureDay(date):
            @classmethod
            def today(cls):
                return now.date()

        stack.enter_context(patch("app.services.datetime_tool.operating_now", return_value=now))
        stack.enter_context(patch.object(common, "date", FixtureDay))
        stack.enter_context(patch.object(chat, "_append_finalized_nlq_case"))
        stack.enter_context(
            patch.object(
                chat,
                "maybe_create_structured_presentation",
                return_value={"status": "skipped"},
            )
        )
        self.auth = stack.enter_context(
            patch.object(common, "query_scope", return_value=SCOPE)
        )
        frame = fixture()
        frame["입금/출금 구분"] = ["입금", "출금", "출금"]
        self.sql = stack.enter_context(
            patch.object(common, "execute_bound_select", return_value=frame)
        )

    def submit(self, question):
        self.submissions.append(question)
        candidate = router.resolve_new_sims_nlq_candidate(
            question, session_state=self.state, room=self.room
        )
        self.assertIsNotNone(candidate, question)
        self.assertTrue(
            router.try_handle_nlq(
                question,
                self.room,
                self.state,
                None,
                None,
                logging.getLogger("offline"),
            )
        )
        chat.drain_inbox_to_chat(self.room)
        return self.room["messages"][-1]

    def test_ledger_candidate_revision_and_business_switch(self):
        from tools.check_transaction_ledger import sample

        self.sql.return_value = pd.DataFrame([
            sample("month", "202609", 0, "00", 100, vendor="53831"),
            sample("item", "20261029", 1, "500", 50, 5, vendor="53831"),
        ], dtype=object)
        with patch.object(common, "scoped_vendor_options", return_value=vendor_rows(
            ("53831", "대자인병원"), ("53832", "대자인의원")
        )) as choices:
            self.submit("대자인 매출원장")
            choices.assert_called_once()
            self.sql.assert_not_called()
            candidate = self.room["messages"][-1]
            self.assertEqual(candidate["meta"]["result_status"], "candidate_required")
            self.assertTrue(candidate["meta"]["candidate_table"])
            candidate_df = self.state["sims_tables"][candidate["meta"]["table_key"]]
            self.assertEqual(candidate_df["번호"].tolist(), [1, 2])
            self.assertEqual(candidate_df["거래처코드"].tolist(), ["53831", "53832"])
            self.assertNotIn("__sims_current_table_source_key", self.state)
            self.submit("1번")
        self.assertEqual(self.sql.call_count, 1)
        self.assertEqual(self.room["messages"][-1]["action"], "매출원장")
        self.assertEqual(self.state["__sims_last_table_action"], "매출원장")
        for expression in (
            "품목별 보여줘", "품목별 조회해줘", "품목별로 조회해줘",
            "명세서별 보여줘", "명세서별로 보여줘", "거래명세서별 조회",
            "명세별 보여줘", "명세별로 조회해줘",
        ):
            with self.subTest(expression=expression):
                candidate = router.resolve_new_sims_nlq_candidate(
                    expression, session_state=self.state, room=self.room,
                )
                self.assertIsNotNone(candidate)
                self.assertEqual(candidate["action"], "매출원장")
                before = self.sql.call_count
                self.submit(expression)
                self.assertEqual(self.sql.call_count, before + 1)
                self.assertIn("53831", self.sql.call_args.args[1])
                self.assertEqual(self.room["messages"][-1]["action"], "매출원장")
        self.state["__sims_last_table_action"] = "조회 안내"
        source_calls = self.sql.call_count
        self.assertEqual(
            router.resolve_new_sims_nlq_candidate(
                "품목별로 보여줘", session_state=self.state, room=self.room
            )["action"], "매출원장"
        )
        self.submit("품목별로 보여줘")
        self.assertEqual(self.sql.call_count, source_calls + 1)
        self.assertEqual(self.state["__sims_last_table_action"], "매출원장")
        self.submit("지난달로 다시 조회")
        self.assertEqual(self.sql.call_count, source_calls + 2)
        self.assertIn("53831", self.sql.call_args.args[1])
        self.submit("품목별로 보여줘")
        self.assertEqual(self.sql.call_count, source_calls + 3)
        self.assertEqual(self.state["__sims_last_table_action"], "매출원장")

    def test_ledger_parser_period_position_and_ownership(self):
        from datetime import date
        from app.services.erp_table_nlq import match_ledger_nlq, parse_ledger_nlq

        cases = (
            ("지난달 대자인병원 매출원장", "20261001", "20261031"),
            ("대자인병원 지난달 매출원장", "20261001", "20261031"),
            ("이번달 삼진제약 매입원장 품목별", "20261101", "20261130"),
        )
        for question, start, end in cases:
            table = match_ledger_nlq(question)
            self.assertIsNotNone(table)
            plan = parse_ledger_nlq(question, table, today=date(2026, 11, 29))
            self.assertEqual((plan["params"]["date_from"], plan["params"]["date_to"]), (start, end))
        code = parse_ledger_nlq("거래처코드 53831 거래처명 대자인병원 매출원장",
                                "sales_ledger", today=date(2026, 11, 29))
        self.assertEqual(code["params"]["filters"], {
            "vendor_cd": "53831", "vendor_name": "대자인병원"
        })
        named = parse_ledger_nlq("거래처명 A1234 매출원장", "sales_ledger",
                                 today=date(2026, 11, 29))
        self.assertEqual(named["params"]["filters"], {"vendor_name": "A1234"})
        staff = parse_ledger_nlq("담당자명 홍길동 매입원장", "purchase_ledger",
                                 today=date(2026, 11, 29))
        self.assertEqual(staff["candidate_filters"], {"staff_name": "홍길동"})
        self.assertEqual(staff["params"]["filters"], {})
        self.assertIsNone(match_ledger_nlq("현재표 매출원장 건수"))
        self.assertIsNone(match_ledger_nlq("매출원장 조회 방법"))
        self.assertIsNone(match_ledger_nlq("거래처명 매출원장약국 조회"))
        with self.assertRaises(ValueError):
            parse_ledger_nlq("대자인병원 이번달 지난달 매출원장", "sales_ledger", today=date(2026, 11, 29))

    def test_purchase_ledger_direct_code_and_permission(self):
        from tools.check_transaction_ledger import sample

        self.sql.return_value = pd.DataFrame([
            sample("month", "202609", 0, "00", 100, vendor="20811"),
            sample("item", "20261029", 1, "100", 50, 5, vendor="20811"),
        ], dtype=object)
        self.submit("20811 매입원장")
        self.assertEqual(self.sql.call_count, 1)
        self.assertEqual(self.state["__sims_last_table_action"], "매입원장")
        self.auth.side_effect = PermissionError()
        self.submit("지난달로 다시 조회")
        self.assertEqual(self.sql.call_count, 1)

    def test_ledger_staff_only_is_candidate_condition(self):
        from tools.check_transaction_ledger import sample

        self.sql.return_value = pd.DataFrame([
            sample("month", "202609", 0, "00", 100, vendor="53831"),
            sample("item", "20261029", 1, "500", 50, 5, vendor="53831"),
        ], dtype=object)
        with patch.object(common, "scoped_vendor_options", return_value=vendor_rows(
            ("53831", "대자인병원")
        )) as choices:
            self.submit("담당자명 홍길동 매출원장")
        choices.assert_called_once()
        self.assertEqual(choices.call_args.kwargs["staff_name"], "홍길동")
        self.assertEqual(self.sql.call_count, 1)
        self.assertIn("53831", self.sql.call_args.args[1])
        self.assertNotIn("홍길동", self.sql.call_args.args[1])

    def test_ledger_staff_multi_candidate_pick(self):
        from tools.check_transaction_ledger import sample

        self.sql.return_value = pd.DataFrame([
            sample("month", "202609", 0, "00", 100, vendor="53831"),
            sample("item", "20261029", 1, "500", 50, 5, vendor="53831"),
        ], dtype=object)
        with patch.object(common, "scoped_vendor_options", return_value=vendor_rows(
            ("53831", "대자인병원"), ("53832", "대자인의원")
        )):
            self.submit("담당자명 홍길동 매출원장")
            self.sql.assert_not_called()
            self.submit("1번")
        self.sql.assert_called_once()
        self.assertIn("53831", self.sql.call_args.args[1])

    def test_ledger_full_source_reused_without_export_query(self):
        from tools.check_transaction_ledger import sample
        from app.services import transaction_ledger

        rows = [sample("month", "202609", 0, "00", 100, vendor="53831")]
        rows.extend(sample("item", "20261029", i, "500", 50, 5,
                           vendor="53831") for i in range(1, 306))
        frame = pd.DataFrame(rows, dtype=object)

        def read_once(*args, **kwargs):
            common._stage("execute")
            return frame

        self.sql.side_effect = read_once
        with patch.object(transaction_ledger, "get_sales_export_df",
                          side_effect=AssertionError("duplicate ERP query")) as export:
            self.submit("지난달 53831 매출원장 품목별")
        self.sql.assert_called_once()
        export.assert_not_called()
        key = self.state["__sims_current_table_source_key"]
        self.assertGreater(len(self.state["sims_export_tables"][key]), 300)
        self.assertEqual(len(self.state["sims_tables"][key]), 300)
        self.assertEqual(self.room["messages"][-1]["meta"]["source_call_count"], 1)

    def test_ledger_candidate_keeps_previous_source_and_can_cancel(self):
        from tools.check_transaction_ledger import sample

        self.sql.return_value = pd.DataFrame([
            sample("month", "202609", 0, "00", 100, vendor="53831"),
            sample("item", "20261029", 1, "500", 50, 5, vendor="53831"),
        ], dtype=object)
        self.submit("53831 매출원장")
        source_key = self.state["__sims_current_table_source_key"]
        with patch.object(common, "scoped_vendor_options", return_value=vendor_rows(
            ("53831", "대자인병원"), ("53832", "대자인의원")
        )):
            self.submit("대자인 매출원장")
            self.assertEqual(self.state["__sims_current_table_source_key"], source_key)
            self.assertEqual(self.sql.call_count, 1)
            self.assertIsNone(router._registered_detail_request(
                "품목별로 보여줘", self.state, self.room
            ))
            self.submit("취소")
        self.assertEqual(self.state["__sims_current_table_source_key"], source_key)
        self.assertEqual(self.sql.call_count, 1)
        self.assertNotIn("__sims_registered_pick", self.state)

    def test_split_and_revision(self):
        self.submit("거래처별 월별 입출금 집계")
        self.assertEqual(self.sql.call_count, 1)
        self.assertEqual(len(self.room["messages"]), 1)
        s = self.state["__sims_current_table_source_key"]
        r = self.state["__sims_last_table_key"]
        self.assertNotEqual(s, r)
        stores = self.state["sims_export_tables"]
        self.assertEqual(stores[s]["금액"].tolist(), [AMOUNT, -AMOUNT, None])
        self.assertEqual(stores[r]["입금금액"].tolist(), [AMOUNT])
        self.assertEqual(stores[r]["출금금액"].tolist(), [-AMOUNT])
        for i, (q, binds) in enumerate(
            (
                ("지난달로 다시 조회", ("20261001", "20261031")),
                ("거래처 삼일로 변경", ("20261001", "20261031", "%삼일%")),
                ("출금만 보여줘", ("20261001", "20261031", "%삼일%", "50")),
            ),
            2,
        ):
            self.submit(q)
            self.assertEqual(self.sql.call_count, i)
            self.assertEqual(self.sql.call_args.args[1], binds)
        self.sql.return_value = fixture("320")
        self.submit("어음 조회")
        self.assertEqual(self.sql.call_args.args[1], ("20261027", "20261127"))

    def test_invalid_and_denied(self):
        for query in (
            "어음 조회 금액",
            "입금 금액 23원 또는 은행명 예시",
            "입금 입출금구분코드 5C",
        ):
            self.submit(query)
        self.sql.assert_not_called()
        self.auth.side_effect = PermissionError()
        self.submit("담보")
        self.sql.assert_not_called()
        self.assertFalse(self.state.get("sims_export_tables"))

    def test_permission_change_after_read(self):
        self.auth.side_effect = [SCOPE, SCOPE, PermissionError()]
        self.submit("입금")
        self.sql.assert_called_once()
        self.assertFalse(self.state.get("sims_export_tables"))

    def test_detail_rank_keeps_original_rows(self):
        self.submit("입출금 출금금액 TOP 2")
        r = self.state["sims_export_tables"][self.state["__sims_last_table_key"]]
        self.assertIn("입출금순번", r)
        self.assertEqual(r["금액"].tolist(), [-AMOUNT])

    def scenario(self, case):
        from app.ui.current_table_followups.action_dispatcher import (
            handle_current_table_followup_by_action,
        )
        from unittest.mock import Mock

        if case in ("T0448", "T0449", "T0451", "T0463"):
            self.sql.return_value = fixture("320")
            self.submit("어음 은행명 기존가상 지난달")
            if case == "T0451":
                self.auth.side_effect = PermissionError()
            q = {
                "T0448": "어음 같은 조건으로 다시 조회",
                "T0449": "어음 같은 조건으로 은행명 새가상으로 변경해서 다시 조회",
                "T0451": "어음 같은 조건으로 다시 조회",
                "T0463": "어음 지난달만",
            }[case]
            self.submit(q)
            self.assertEqual(self.sql.call_count, 1 if case == "T0451" else 2)
            expected = ("20261001", "20261031")
            if case != "T0463":
                expected += ("%새가상%" if case == "T0449" else "%기존가상%",)
            self.assertEqual(self.sql.call_args.args[1], expected)
        elif case == "T0450":
            self.submit("입출금")
            self.state["current_room"] = "B"
            self.assertIsNone(
                router._registered_detail_request(
                    "같은 조건으로 다시 조회", self.state, {"id": "B"}
                )
            )
            self.sql.assert_called_once()
        elif case == "T0452":
            self.submit("지난달 입출금")
            self.sql.return_value = fixture("330")
            self.submit("담보")
            self.assertEqual(self.sql.call_args.args[1], ("20261027", "20261127"))
        elif case in ("T0453", "T0454", "T0455"):
            with patch.object(
                common,
                "scoped_vendor_options",
                return_value=[("001", "합성"), ("002", "합성")],
            ) as candidates:
                self.submit("입출금 거래처명 합성 거래처 후보선택")
                candidates.assert_called_once()
                self.sql.assert_not_called()
                self.assertTrue(self.state.get("__sims_registered_pick"))
                if case == "T0455":
                    self.auth.side_effect = PermissionError()
                self.submit("취소" if case == "T0453" else "2번")
                if case == "T0454":
                    self.sql.assert_called_once()
                    self.assertEqual(
                        self.sql.call_args.args[1], ("20261027", "20261127", "002")
                    )
                else:
                    self.sql.assert_not_called()
                self.assertNotIn("__sims_registered_pick", self.state)
        elif case == "T0456":
            self.test_invalid_and_denied()
        elif case == "T0457":
            self.test_permission_change_after_read()
        elif case == "T0458":
            self.submit("입출금")
            s = self.state["__sims_current_table_source_key"]
            meta = self.state["__sims_export_table_provenance_by_key"][s]

            def authority(permission, *, expected, export=False, **kw):
                self.assertEqual(expected, SCOPE)
                if export:
                    raise PermissionError()
                return SCOPE

            self.auth.side_effect = authority
            self.assertTrue(common.allow_result("입출금 조회", meta))
            self.assertFalse(common.allow_result("입출금 조회", meta, export=True))
        elif case in ("T0459", "T0460", "T0461", "T1315", "T1316"):
            frame = fixture(count=305)
            frame["거래처명"] = "합성"
            frame["Rd31_Ven_Cd"] = ["001"] * 304 + ["002"]
            frame["입금/출금 구분"] = "입금"
            frame.loc[304, "Rd31_Receive_Amt"] = None
            self.sql.return_value = frame
            self.submit("입출금 거래처별 월별 집계")
            s = self.state["__sims_current_table_source_key"]
            r = self.state["__sims_last_table_key"]
            self.assertNotEqual(s, r)
            full = self.state["sims_export_tables"]
            self.assertEqual((len(full[s]), len(full[r])), (305, 2))
            meta = self.state["__sims_export_table_provenance_by_key"][s]
            if case == "T0459":
                ctx, _ = chat._select_sims_analysis_ctx_for_table(
                    table_key=r,
                    action="입출금 조회",
                    meta=self.state["__sims_export_table_provenance_by_key"][r],
                    download_df=full[r],
                )
                self.assertEqual(ctx["row_count"], 2)
                self.assertEqual(
                    self.state["__sims_current_table_source_analysis_ctx"]["row_count"],
                    305,
                )
            elif case == "T1315":
                self.assertEqual(full[r]["입금금액"].tolist(), [AMOUNT * 301, None])
                self.assertEqual(full[r]["출금금액"].tolist(), [0, 0])
            elif case == "T0461":
                del self.state["__sims_export_tables_by_key"][s]
                del full[s]
                self.assertIsNone(
                    router._registered_detail_request(
                        "지난달로 다시 조회", self.state, self.room
                    )
                )
            else:
                if case == "T1316":
                    self.state["current_room"] = "other"
                push, notice = Mock(return_value=True), Mock(return_value=True)
                handle_current_table_followup_by_action(
                    df=full[s],
                    query="현재표 월별 집계",
                    top_n=10,
                    table_key=s,
                    source_action="입출금 조회",
                    helpers={"push_table": push, "push_notice": notice},
                    log=None,
                    source_meta=meta,
                )
                if case == "T1316":
                    push.assert_not_called()
                    notice.assert_called_once()
                else:
                    push.assert_called_once()
                    self.assertEqual(push.call_args.kwargs["source_rows"], 305)
            self.sql.assert_called_once()
        elif case == "T0462":
            from app.services.chat_composer_submission import (
                queue_text_dispatch_after_echo,
                consume_text_dispatch_event_after_echo,
            )

            ctx = {"room_id": self.room["id"]}
            queue_text_dispatch_after_echo(
                self.state, text="입금", context=ctx, event_id="synthetic"
            )
            for _ in range(2):
                q, event, status = consume_text_dispatch_event_after_echo(
                    self.state, context=ctx
                )
                if status == "ready":
                    self.submit(q)
            self.sql.assert_called_once()
            self.assertEqual(len(self.room["messages"]), 1)
        elif case == "T1312":
            with patch.dict("os.environ", SIMS_IO_QUERY_MAX_ROWS="2"):
                self.submit("입출금 월별 거래처별 집계")
            self.sql.assert_called_once()
            self.assertFalse(self.state.get("sims_export_tables"))
        else:
            raise AssertionError(case)


if __name__ == "__main__":
    unittest.main()
