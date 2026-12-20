"""DB-free main submission, SQL binding and verified source follow-ups."""
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import order_inbound_comparison as c, order_inbound_comparison_nlq as n
from app.services.io_nlq import resolve_io_nlq
from app.sims.nlq.nlq_router import resolve_new_sims_nlq_candidate
from tools.check_order_inbound_comparison import event, fixture, P
from tools import check_payment_chat_runtime as runtime


TODAY = date(2026, 12, 19)
QUESTIONS = [
    ("발주입고 비교", "20261119", "20261219", {}),
    ("이번달 발주 입고 비교", "20261201", "20261231", {}),
    ("지난달 제약사 일양약품 발주 입고 비교", "20261101", "20261130", dict(manufacturer_codes=["21376"])),
    ("10월 발주 입고 비교 상세", "20261001", "20261031", dict(mode="상세")),
    ("발주입고 비교 제품코드 00058", "20261119", "20261219", dict(exact_product_codes=["00058"])),
    ("발주입고 비교 기본발주처 일양약품", "20261119", "20261219", dict(order_vendor_codes=["00990"])),
    ("2026년 10월 발주 대비 입고 DC율 비교", "20261001", "20261031", {}),
]
FOLLOWUPS = {
    "현재표 DC율 차이 있는 것만": 2,
    "현재표 입고 DC율이 낮아진 제품": 1,
    "현재표 입고 DC율이 높아진 제품": 1,
    "현재표 발주만 있는 것": 1,
    "현재표 입고만 있는 것": 1,
    "현재표 금액 차이가 큰 순서로": 4,
    "현재표 수량 차이 있는 제품": 1,
    "현재표 제약사별 집계": 1,
    "현재표 매입처별 집계": 1,
    "현재표 재고적용처별 집계": 1,
    "현재표 제품코드별 집계": 4,
    "현재표 발주금액과 입고금액 합계": 1,
}


class ComparisonNLQ(unittest.TestCase):
    def setUp(self):
        self.rt = runtime.Runtime()
        self.rt.setUp()
        self.addCleanup(self.rt.doCleanups)
        self.enterContext(patch("app.services.datetime_tool.operating_now", return_value=datetime(2026, 12, 19)))
        self.h = self.rt.h
        self.h.sql.return_value = fixture()
        self.lookup = self.enterContext(patch.object(n.suppliers, "resolve_supplier_vendor_codes"))
        self.lookup.side_effect = lambda term, mode, **opts: [
            dict(code="21376" if mode == n.suppliers.SCOPE_MANUFACTURER else "00990", name=term)]

    def submit(self, q):
        before = len(self.h.room["messages"])
        self.rt.submit(q)
        self.assertFalse(self.h.state["__queue_ai"], q)
        cards = [m for m in self.h.room["messages"][before:] if m["role"] == "assistant"]
        self.assertEqual(len(cards), 1, q)
        return cards[0]

    def test_menu_and_submit(self):
        for q, start, end, filters in QUESTIONS:
            with self.subTest(q=q):
                expected = c.get_result(dict(date_from=start, date_to=end, **filters))
                binding = self.h.sql.call_args
                self.h.sql.reset_mock()
                self.assertEqual(resolve_io_nlq(q, today=TODAY)["action"], c.ACTION)
                card = self.submit(q)
                self.assertEqual(card["action"], c.ACTION)
                self.h.sql.assert_called_once()
                self.assertEqual(self.h.sql.call_args, binding)
                for key in ("comparison_metrics", "query_summary", "pinned_columns", "row_count_total"):
                    self.assertEqual(card["meta"][key], expected["meta"][key])
                key = self.h.state["__sims_current_table_source_key"]
                pd.testing.assert_frame_equal(self.h.state["__sims_export_tables_by_key"][key], expected["df"])

    def test_followup_submit(self):
        self.h.sql.return_value = pd.concat([fixture(), pd.DataFrame([
            event("O", 21, product="00004"), event("I", 22, product="00004", qty=2, price=8000),
        ], dtype=object)], ignore_index=True)
        self.submit("202612 발주입고 비교")
        source_key = self.h.state["__sims_current_table_source_key"]
        for q, count in FOLLOWUPS.items():
            with self.subTest(q=q):
                meta = self.submit(q)["meta"]
                self.assertEqual(meta.get("row_count_total"), count)
                self.assertTrue(meta["current_table_followup"])
                self.assertEqual(meta["source_call_count"], 0)
                self.assertEqual(meta["source_table_key"], source_key)
                self.assertEqual(source_key, self.h.state["__sims_current_table_source_key"])
                self.h.sql.assert_called_once()
        result = self.h.state["__sims_export_tables_by_key"][meta["table_key"]]
        self.assertEqual(result.iloc[0].tolist(), [45900, 53500, 4])

    def test_multiple(self):
        q = ("발주입고 비교 제품코드 00058 00001,00058 제품명 가,나 제품그룹 그룹 "
             "제품구분 01 제품분류 갑,을 제약사 일양약품 기본발주처 일양약품")
        with patch.object(c, "classification_options", return_value={
                "0013": {"02":"그룹"}, "0004": {"01":"구분"}, "0028": {"01":"갑", "02":"을"}}) as lookup:
            self.assertEqual(self.submit(q)["action"], c.ACTION)
            lookup.assert_called_once()
        expected = c.normalize(dict(date_from="20261119", date_to="20261219", exact_product_codes=["00058","00001"],
            physic_nm=["가","나"], groups=["02"], divisions=["01"], classes=["01","02"],
            manufacturer_codes=["21376"], order_vendor_codes=["00990"]))
        sql, args = self.h.sql.call_args.args
        self.assertEqual((sql,args), c.build_select(expected, c.query.registered_query_limits(
            expected, source_limit_env=c.FEATURE.source_limit_env).source_top))
        self.assertIn("LIKE ? OR P.Rd04_Physic_Nm LIKE ?", sql)
        self.assertEqual(args.count("00058"), 2)

    def test_boundaries(self):
        for q in ("일반발주계산", "병원발주계산", "발주조회", "미입고현황 202612", "입고예정조회", "입고명세 조회"):
            route = resolve_new_sims_nlq_candidate(q, session_state=self.h.state, room=self.h.room)
            self.assertNotEqual((route or {}).get("action"), c.ACTION)
        self.lookup.side_effect = None
        self.lookup.return_value = [{"code":"00123","name":"가A"},{"code":"00124","name":"가B"}]
        for term in ("가", "가A"):
            self.lookup.return_value = [dict(code="00123", name=term+"A" if term=="가" else term),
                                        dict(code="00124", name=term+"B")]
            self.assertEqual(self.submit("발주입고 비교 기본발주처 " + term)["action"], c.ACTION)
            self.assertTrue(self.lookup.call_args.kwargs["all_name_matches"])
            self.assertEqual(self.lookup.call_args.kwargs["mode"], n.suppliers.SCOPE_ORDER_VENDOR)
            sql, args = self.h.sql.call_args.args
            self.assertIn("Rd04_Orven_Cd", sql)
            self.assertEqual(args[-2:], ["00123", "00124"])
        self.h.sql.reset_mock()
        for condition in ("기본발주처코드 00123,99999", "제품코드 123", "집계 상세", "매입처 가", "20261301", "202612 202610"):
            self.assertEqual(self.submit("발주입고 비교 " + condition)["action"], "조회 안내")
        self.lookup.return_value = []
        self.assertEqual(self.submit("발주입고 비교 기본발주처 미등록")["action"], "조회 안내")
        self.h.sql.assert_not_called()

    def test_full_source(self):
        self.enterContext(patch.dict("os.environ", {"SIMS_PANEL_DISPLAY_MAX_ROWS": "300"}))
        self.h.sql.return_value = pd.DataFrame([event("O", i, product=f"{i:05}") for i in range(1, 322)], dtype=object)
        card = self.submit("202612 발주입고 비교")
        self.assertEqual(card["meta"]["row_count_total"], 321)
        self.assertEqual(card["meta"]["row_count_display"], 300)
        from app.ui import chat_middleware as chat
        from app.ui.current_table_followups.analysis_facts import fit_analysis_context
        meta = card["meta"]
        full = self.h.state["__sims_export_tables_by_key"][meta["table_key"]]
        ctx, _ = chat._select_sims_analysis_ctx_for_table(
            table_key=meta["table_key"], action=c.ACTION, meta=meta, download_df=full)
        delivered = fit_analysis_context(ctx, 9000)
        self.assertEqual(delivered["row_count"], 321)
        self.assertNotIn("query_scope", delivered)
        self.assertIn("2,889,000.00원", str(delivered["whole_table_facts"]))
        self.assertIsNone(chat._select_sims_analysis_ctx_for_table(
            table_key=meta["table_key"], action=c.ACTION, meta=meta, download_df=full.head(300))[0])
        self.assertEqual(self.submit("현재표 발주만 있는 것")["meta"]["row_count_total"], 321)
        total = self.submit("현재표 발주금액과 입고금액 합계")
        result = self.h.state["__sims_export_tables_by_key"][total["meta"]["table_key"]]
        self.assertEqual(result.iloc[0, 0], 321 * 9000)
        self.assertTrue(pd.isna(result.iloc[0, 1]))
        self.h.sql.assert_called_once()

    def test_no_data_and_ownership(self):
        self.submit("발주입고 비교")
        key = self.h.state["__sims_current_table_source_key"]
        self.h.sql.return_value = fixture().iloc[:0]
        card = self.submit("발주입고 비교 제품코드 00000")
        self.assertEqual(card["meta"]["result_status"], "no_data")
        self.assertEqual(card["meta"]["row_count_total"], 0)
        self.assertEqual(key, self.h.state["__sims_current_table_source_key"])
        self.assertFalse(card["meta"].get("table_key"))
        self.h.auth.side_effect = PermissionError()
        self.submit("제약사 일양 발주입고 비교")
        self.lookup.assert_not_called()
        self.assertEqual(self.h.sql.call_count, 2)

    def test_literal_and_filters(self):
        parsed = n.parse_comparison('발주입고 비교 지난달 제품명 "10월 상세",가', today=TODAY)
        self.assertEqual(parsed["params"]["physic_nm"], ["10월 상세", "가"])
        self.assertEqual(parsed["params"]["date_from"], "20261101")
        self.assertEqual(n.parse_comparison("제약사코드 21376 발주입고 비교", today=TODAY)["party_codes"],
                         {"manufacturer_codes": ["21376"]})
        df = c.project(fixture(), P)
        self.assertEqual(n.followup("현재표 발주만 있는 것", df)[0]["제품코드"].tolist(), ["00002"])
        self.assertEqual(n.followup("현재표 입고만 있는 것", df)[0]["제품코드"].tolist(), ["00003"])
        self.assertEqual(n.followup("현재표 입고 DC율이 낮아진 제품", df)[0]["제품코드"].tolist(), ["00509"])
        self.assertEqual(n.followup("현재표 금액 차이가 큰 순서로", df)[0]["제품코드"].iloc[0], "00509")

    def test_modes_and_like(self):
        for suffix in ("집계", "상세", "조회 구분 집계", "조회 구분 상세", "조회구분 상세", "상세로 보여줘"):
            card = self.submit("발주입고 비교 " + suffix)
            self.assertEqual(card["meta"]["row_count_total"], 7 if "상세" in suffix else 3)
        self.assertIn("2026-11-01", self.submit("지난달 발주입고 비교 상세")["meta"]["query_summary"])
        card = self.submit("2026년 10월 발주 대비 입고 DC율 비교")
        self.assertEqual(card["meta"]["display_priority"], c.DC_PRIORITY)
        self.lookup.side_effect = None
        self.lookup.return_value = [dict(code="10063", name="동제"), dict(code="20999", name="동제약")]
        card = self.submit("지난주 발주입고 비교 제약사 동제")
        self.assertIn("10063, 20999", card["meta"]["query_summary"])
        self.assertTrue(self.lookup.call_args.kwargs["all_name_matches"])
        self.assertEqual(self.h.sql.call_args.args[1][:2], ["20261207", "20261213"])
        self.submit("2026년 10월 발주입고 비교 제품코드 00357, 00358, 00468 + 00483 상세")
        self.assertEqual(self.h.sql.call_args.args[1][:6],
                         ["20261001", "20261031", "00357", "00358", "00468", "00483"])
        self.submit("발주입고 비교 제약사코드 10063,20999 + 10063")
        self.assertEqual(self.lookup.call_args.args[0], ["10063", "20999"])
        self.assertEqual(self.h.sql.call_args.args[1][-2:], ["10063", "20999"])
        self.h.sql.reset_mock()
        for bad in ("제약사코드 10063,99999", "제품코드 00357 +", "제품코드 00357,,00358",
                    "기본발주처코드 001", "조회구분 상세 집계"):
            self.assertEqual(self.submit("발주입고 비교 " + bad)["action"], "조회 안내")
        self.h.sql.assert_not_called()
        plan = n.parse_comparison('발주입고 비교 제품명 C++, "A + B", 비타 C 제약사 동제 + 가나', today=TODAY)
        self.assertEqual(plan["params"]["physic_nm"], ["C++", "A + B", "비타 C"])
        self.assertEqual(plan["comparison_terms"]["manufacturer_codes"], ["동제", "가나"])

    def test_replay_and_weighted_rates(self):
        self.submit("202612 발주입고 비교")
        source = self.h.state["__sims_current_table_source_key"]
        for q, count in (("상세로 보여줘",7), ("집계로 보여줘",3), ("입고 DC율이 낮아진 제품",1),
                         ("DC율 차이가 큰 순서로",3), ("DC율이 1%p 이상 낮아진 제품",1),
                         ("제품별 집계",3), ("제품구분별 집계",1), ("제품분류별 집계",1),
                         ("제품그룹별 집계",1), ("기본 발주처별 집계",1), ("일자별 집계",2),
                         ("요일별 집계",2), ("주별 집계",2), ("월별 집계",1),
                         ("제약사별 DC율 비교",1), ("매입처별 DC율 비교",1)):
            with self.subTest(q=q):
                meta = self.submit("현재표 " + q)["meta"]
                self.assertEqual(meta.get("row_count_total"), count)
                self.assertEqual(meta["source_call_count"], 0)
                self.assertEqual(source, self.h.state["__sims_current_table_source_key"])
                df = self.h.state["__sims_export_tables_by_key"][meta["table_key"]]
                if "별" in q:
                    self.assertEqual([sum(df[k].dropna()) for k in ("발주수량","입고수량","발주금액","입고금액")],
                                     [4,4,36900,37500])
                    if count == 1:
                        row = df.iloc[0]
                        self.assertEqual(row["평균 발주 DC율(%)"], 10)
                        self.assertEqual(row["평균 입고 DC율(%)"], round(Decimal(350000)/41000, 6))
                        self.assertEqual(row["발주 대비 입고금액 비율(%)"], round(Decimal(3750000)/36900, 6))
                        self.assertEqual([row[k] for k in c.COUNTS], [3,4])
        self.h.sql.assert_called_once()

    def test_time_order_and_explicit_override(self):
        self.h.sql.return_value = pd.DataFrame([
            event("O", i, txn=day, qty=i) for i, day in enumerate(
                ["20261220", "20261215", "20261130", "20261207"], 1)
        ], dtype=object)
        self.submit("20261101 ~ 20261231 발주입고 비교 상세")
        for question, field, expected in (
            ("요일별 집계", "요일", ["월요일", "화요일", "일요일"]),
            ("일자별 집계", "일자", ["2026-11-30","2026-12-07","2026-12-15","2026-12-20"]),
            ("주별 집계", "주", ["2026-11-30","2026-12-07","2026-12-14"]),
            ("월별 집계", "월", ["2026-11","2026-12"]),
            ("월별 집계 내림차순", "월", ["2026-12","2026-11"]),
            ("일자별 집계 발주수량 내림차순", "발주수량", [4,3,2,1]),
        ):
            meta = self.submit("현재표 " + question)["meta"]
            self.assertEqual(meta["source_call_count"], 0)
            self.assertEqual(self.h.state["__sims_export_tables_by_key"][meta["table_key"]][field].tolist(), expected)
        self.h.sql.assert_called_once()

    def test_clicked_comparison_analysis(self):
        from app.ui import chat_middleware as chat
        from tools.check_llm_analysis_context_fix_20261022 import runtime as llm
        from tools.check_llm_analysis_verified_output_20261022 import saved_message
        first = self.submit("202612 발주입고 비교")
        key = self.h.state["__sims_current_table_source_key"]
        cases = [(first, "36,900.00원", 3),
                 (self.submit("현재표 발주만 있는 것"), "9,000.00원", 1),
                 (self.submit("현재표 상세로 보여줘"), "8.54%", 7),
                 (self.submit("현재표 제약사별 DC율 비교"), "101.63%", 1)]
        env, _, warnings, calls = llm(8192)
        self.h.state["__sims_llm_analysis_runner"] = env["_run_sims_llm_analysis_from_fragment"]
        for card, expected, count in cases:
            meta = card["meta"]
            k = meta["table_key"]
            df = self.h.state["__sims_export_tables_by_key"][k]
            ctx, kind = chat._select_sims_analysis_ctx_for_table(
                table_key=k, action=c.ACTION, meta=meta, download_df=df)
            self.assertTrue(ctx, kind)
            self.assertEqual(ctx["analysis_profile_id"], "order_inbound_comparison")
            self.assertEqual(ctx["row_count"], count)
            self.assertEqual(ctx["sample_records"], [])
            self.assertIn("2026-12-01", ctx["query_scope_summary"])
            chat._run_clicked_sims_llm_analysis(prompt="현재표 분석", key_suffix=k,
                table_key=k, action=c.ACTION, analysis_ctx=ctx)
            self.assertFalse(warnings)
            call = calls[-1]
            options = call["structured_analysis_options"]
            self.assertTrue(options)
            final = saved_message(call["verified_analysis_table"], facts=call["verified_analysis_facts"],
                model_text="허위금액 99999999, 납품률 100%", structured_options=options)["content"]
            self.assertIn(expected, final)
            self.assertNotIn("99999999", final)
            if expected == "9,000.00원":
                self.assertNotIn("36,900", final)
                self.assertIn("입고 실적 없음", final)
                self.assertIn("발주만 있는 것", final)
        self.assertEqual(len(calls), 4)
        self.assertEqual(key, self.h.state["__sims_current_table_source_key"])
        self.assertIsNone(chat._select_sims_analysis_ctx_for_table(
            table_key=key, action=c.ACTION, meta=meta, download_df=df)[0])
        self.h.auth.side_effect = PermissionError()
        chat._run_clicked_sims_llm_analysis(prompt="분석", key_suffix=k,
            table_key=k, action=c.ACTION, analysis_ctx=ctx)
        self.assertEqual(len(calls), 4)
        self.h.sql.assert_called_once()

    def test_zero_and_unknown_evidence(self):
        self.h.sql.return_value = pd.DataFrame([
            event("O", 1, qty=0), event("I", 2, p2=None), event("I", 3, qty=100, status_cd="101")
        ], dtype=object)
        for q in ("발주입고 비교 상세", "현재표 제품별 집계"):
            meta = self.submit(q)["meta"]
            facts = dict(meta["comparison_facts"])
            self.assertIn("수량 0.00", facts["발주"])
            self.assertIn("수량 1.00", facts["입고"])
            self.assertIn("가중 DC율 비교 불가", facts["입고"])
            self.assertIn("입고수량 비교 불가", facts["기간 실적"])
            self.assertIn("비교 불가 1", facts["기간 비교키별 DC율"])

    def test_voucher_identity_and_missing(self):
        data = pd.DataFrame([event("O",1), event("O",1,product="00002",sub="2",p2=None),
                             event("I",2,qty=0), event("I",3,status_cd="101")],dtype=object)
        source = c.project(data, P)
        frame, _, _ = n.followup("현재표 제품그룹별 집계", source, evidence=(data,P,""))
        self.assertEqual(frame.iloc[0][["발주횟수","입고횟수","제품수","대상행수"]].tolist(), [1,1,2,2])
        self.assertTrue(frame[["평균 발주 DC율(%)","평균 입고 DC율(%)",c.DIFF[-1]]].isna().all().all())
        self.assertEqual(frame.iloc[0]["발주 대비 입고수량 비율(%)"], 0)
        with self.assertRaisesRegex(ValueError, "거래일"):
            n.followup("현재표 일자별 집계", source)

    def test_values_and_detail(self):
        summary = c.project(fixture(), P)
        detail = c.project(pd.concat([fixture(), pd.DataFrame([event("I", 23, status_cd="101")])]), dict(P, mode="상세"))
        for df in (summary, detail):
            sums = n.followup("현재표 매입처별 집계", df)[0]
            self.assertEqual(sums.iloc[0].tolist(), ["20202", "실거래", 4, 36900, 4, 37500, len(summary) if df is summary else 7])
            self.assertFalse(any("DC" in k for k in sums))
        with self.assertRaises(ValueError):
            n.followup("현재표 발주만 있는 것", detail)
        with self.assertRaises(ValueError):
            n.followup("현재표 DC율 평균", summary)
        for value, count in (("0.004999",0), ("-0.005",1), ("0.005",1), (None,0)):
            summary.loc[0,c.DIFF[-1]] = Decimal(value) if value else None
            self.assertEqual(len(n.followup("현재표 DC율 차이 있는 것만", summary)[0]), count)


def verify_comparison_runtime():
    checks = unittest.defaultTestLoader.loadTestsFromTestCase(ComparisonNLQ)
    result = unittest.TestResult()
    checks.run(result)
    if not result.wasSuccessful():
        raise AssertionError(result.errors + result.failures)
    return {c.ACTION}


if __name__ == "__main__":
    unittest.main(verbosity=2)
