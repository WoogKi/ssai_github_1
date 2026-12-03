"""D4 grammar, immediate comparison identity, and main chat submission contracts."""
from datetime import date
from unittest import TestCase
from unittest.mock import patch

import pandas as pd

from app.services import vendor_balance as balance, vendor_balance_nlq as nlq
from tools import check_payment_chat_runtime as runtime_tools
from tools.check_vendor_balance_l4_c import row


class BalanceD4(TestCase):
    def frame(self):
        rows = [row(f"{i:05}", i + 100, i + 100) for i in range(10)]
        for i, r in enumerate(rows):
            r["담당자코드"], r["담당자명"] = ("00008", "정원희") if i < 8 else ("00110", "박진석")
            r["거래처종류코드"], r["거래처종류명"] = "4", "종합병원"
        return pd.DataFrame(rows, dtype=object)

    def test_malformed_action_is_not_an_unlabeled_name(self):
        for text in ("매출처잔고매역서 조회", "매입처잔고매역서 조회", "매출처 잔고내역셔 조회"):
            table = "purchase_balance" if "매입" in text else "sales_balance"
            with self.assertRaisesRegex(ValueError, "업무명"):
                nlq.parse_balance(text, table, today=date(2026, 12, 2))
        for text in ("매출처 잔고내역서 조회", "매출처잔고내역서 조회", "매출처 잔고내역서 보여줘",
                     "매출처잔고내역 조회", "매출잔고내역서 조회"):
            self.assertEqual(nlq.parse_balance(text, "sales_balance", today=date(2026, 12, 2))["lookups"], {})
        p = nlq.parse_balance("거래처명 매역서 매출처 잔고내역서", "sales_balance", today=date(2026, 12, 2))
        self.assertEqual(p["params"]["filters"], {"vendor_name": "매역서"})

    def test_display_aliases_preserve_dimension(self):
        phrases = {
            "발생 상세": ("매출금액 상세로 보여줘", "매출내역 상세히 보여줘", "매출 상세 조회",
                      "매입금액 상세로 보여줘", "매입내역 상세히 보여줘", "매입 상세 조회", "발생 상세로 보여줘", "매출상세"),
            "입출금 상세": ("입금 상세로 보여줘", "출금 상세로 보여줘", "입출금 상세로 보여줘",
                        "입출금 자세히 보여줘", "입금내역 보여줘", "출금내역 보여줘", "입출금 상세히 보여줘"),
            "전체 상세": ("전체 상세로 보여줘", "모든 컬럼 보여줘"),
            "기본 잔고": ("기본 잔고로 보여줘",),
        }
        for mode, variants in phrases.items():
            for phrase in variants:
                with self.subTest(phrase=phrase):
                    p = nlq.display_request("현재표 " + phrase)
                    self.assertEqual(p, {"view_mode": mode})
                    self.assertEqual(nlq.snapshot_request(phrase, pd.DataFrame(), {}, dimension="담당자별"),
                                     {"dimension": "담당자별", "view_mode": mode})
        self.assertIsNone(nlq.display_request("입출금 조회해줘"))
        self.assertIsNone(nlq.display_request("매출원장 품목별 조회"))
        self.assertEqual(nlq.display_request("현재표 거래처별 상세"), {"dimension": "거래처별"})

    def test_staff_commands_and_explicit_vendor_dimension(self):
        frame = self.frame()
        params = {"date_from": "20261001", "date_to": "20261031", "filters": {}}
        for q in ("현재표 담당자 정원희 조회", "현재표 담당자 정원희 보여줘", "현재표 담당자 정원희 알려줘"):
            p = nlq.snapshot_request(q, frame, params, dimension="담당자별")
            self.assertEqual(p["source_filters"], [("담당자명", ["정원희"])])
            self.assertEqual(p["dimension"], "담당자별")
        p = nlq.snapshot_request("현재표 담당자 정원희 거래처별 상세", frame, params, dimension="담당자별")
        self.assertEqual(p["source_filters"], [("담당자명", ["정원희"])])
        self.assertEqual(p["dimension"], "거래처별")

    def runtime(self):
        rt = runtime_tools.Runtime()
        rt.setUp()
        self.addCleanup(rt.doCleanups)
        self.enterContext(patch.object(balance, "load", return_value=(self.frame(), {})))
        self.enterContext(patch.object(balance, "current_vendor_staff_options", return_value={"00008": "정원희", "00110": "박진석"}))
        self.enterContext(patch.object(balance, "balance_code_options", return_value={"4": "종합병원"}))
        self.enterContext(patch.object(balance.common, "allow_result", return_value=True))
        return rt

    def test_main_submit_typo_and_display_chain_no_extra_source(self):
        rt = self.runtime()
        with patch.object(balance, "load", return_value=(self.frame(), {})) as load:
            rt.submit("매출처잔고매역서 조회")
            load.assert_not_called()
            self.assertFalse(rt.h.state["__queue_ai"])
            self.assertIn("업무명", str(rt.h.room["messages"][-1]))
            rt.submit("10월 대자인병원 매출처 잔고내역서")
            for text in ("11월 1일부터 3일까지로 해줘", "다시 10월로 해줘"):
                rt.submit(text)
                self.assertEqual(load.call_args.args[1]["filters"], {"vendor_name": "대자인병원"})
            calls = load.call_count
            for phrase, column in (("현재표 매출금액 상세", "공급가액"), ("입출금 상세히 보여줘", "현금"),
                                   ("현재표 기본 잔고", "기말장부잔고")):
                rt.submit(phrase)
                self.assertFalse(rt.h.state["__queue_ai"], phrase)
                meta = rt.h.room["messages"][-1]["meta"]
                self.assertIn(column, rt.h.state["sims_tables"][meta["table_key"]])
                self.assertEqual(load.call_count, calls)

    def test_main_immediate_comparison_chain_and_total_keeps_source(self):
        rt = self.runtime()
        with patch.object(balance, "load", return_value=(self.frame(), {})) as load:
            rt.submit("10월 박진석과 정원희 담당 종합병원 매출처 잔고내역서")
            last = rt.h.room["messages"][-1]
            original = last["meta"]["table_key"]
            for phrase, count in (("현재표 담당자별 집계", 2), ("현재표 담당자 정원희 조회", 1),
                                  ("현재표 거래처별 상세", 8), ("현재표 매출내역 상세히 보여줘", 8),
                                  ("현재표 입출금 자세히 보여줘", 8)):
                previous = last["meta"]["table_key"]
                rt.submit(phrase)
                last = rt.h.room["messages"][-1]
                meta = last["meta"]
                self.assertEqual(meta["row_count_total"], count, phrase)
                self.assertEqual(meta["balance_reference_key"], previous, phrase)
                self.assertEqual(meta["balance_result_key"], meta["table_key"])
                source_key = rt.h.state["__sims_current_table_source_key"]
                source = rt.h.state["__sims_export_table_provenance_by_key"][source_key]
                self.assertEqual(source["balance_reference_key"], previous)
                self.assertEqual(source["balance_result_key"], meta["table_key"])
            for phrase in ("현재표 전체 합계", "현재표 기말장부잔고 합계"):
                rt.submit(phrase)
                self.assertEqual(rt.h.state["__sims_current_table_source_key"], source_key)
            self.assertEqual(load.call_count, 1)
            self.assertIn(original, rt.h.state["__sims_export_tables_by_key"])

    def test_reference_scope_manual_overrides_and_legacy_history_gate(self):
        from tools.check_chat_table_history_regression import main
        self.assertEqual(main(), 0)

    def test_main_existing_ledger_candidates_and_independent_payment(self):
        from decimal import Decimal
        from tools.check_transaction_ledger import sample
        from tools.check_payment_source_nlq import vendor_rows
        from tools.check_payment_basic_query import fixture
        from app.sims.nlq import nlq_router as router

        rt = self.runtime()
        rt.submit("10월 매출처 잔고내역서")
        for side, title in (("sales", "매출원장"), ("purchase", "매입원장")):
            opening, item = ("00", "500") if side == "sales" else ("50", "100")
            def read(sql, args, **kwargs):
                balance.common._stage("execute")
                month, start, end = args[:3]
                y, m = divmod(int(month[:4]) * 12 + int(month[4:]) - 2, 12)
                return pd.DataFrame([sample("month", f"{y:04}{m+1:02}", 0, opening, Decimal(100), vendor="00001"),
                                     sample("item", start, 1, item, Decimal(30), vendor="00001")], dtype=object)
            rt.h.sql.side_effect = read
            with patch.object(balance.common, "scoped_vendor_options", return_value=vendor_rows(
                ("00001", "가상병원"), ("00002", "가상의원"))):
                rt.submit("가상 " + title)
                self.assertTrue(rt.h.room["messages"][-1]["meta"]["candidate_table"])
                rt.submit("1번")
                self.assertEqual(rt.h.room["messages"][-1]["action"], title)
        rt.h.sql.side_effect = None
        rt.h.sql.return_value = fixture("310")
        rt.submit("입출금 조회")
        self.assertEqual(rt.h.room["messages"][-1]["action"], "입출금 조회", str(rt.h.room["messages"][-1]))
        self.assertEqual(router.resolve_new_sims_nlq_candidate("현재고 조회", session_state=rt.h.state,
                                                             room=rt.h.room)["action"], "현재고 조회")
