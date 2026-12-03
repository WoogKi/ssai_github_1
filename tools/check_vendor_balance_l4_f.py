"""Versioned L4 official examples with independent expectations and offline execution."""
from contextlib import ExitStack
from datetime import date, datetime
from unittest import TestCase
from unittest.mock import patch


DAY = date(2026, 12, 3)
OCT = ("20261001", "20261031")
NOV = ("20261101", "20261130")
DEFAULT = ("20261201", "20261203")
SALES = "10월 매출처 잔고내역서"
BUY = "10월 삼진제약 매입처 잔고내역서"
CASES = []


def source(q, side="sales", dates=DEFAULT, filters=None, view=None, prior=""):
    CASES.append(dict(question=q, side=side, dates=dates, filters=filters or {}, view=view or {},
                      kind="revision" if prior else "source", prior=prior))


source("매출처 잔고내역서")
source("매입처 잔고내역서", "purchase")
source("매출처잔고내역서 조회")
source("매출처 잔고현황")
source("지난달 매출처 잔고내역서", dates=NOV)
source("10월부터 11월까지 매입처 잔고내역서", "purchase", ("20261001", "20261130"))
source("10월 15일부터 11월 3일까지 매출처 잔고내역서", dates=("20261015", "20261103"))
source("11월 말 기준 매입처 잔고내역서", "purchase", ("20261130", "20261130"))
source("10월 대자인병원 매출처 잔고내역서", dates=OCT, filters={"vendor_name": "대자인병원"})
source(BUY, "purchase", OCT, {"vendor_name": "삼진제약"})
source("매입처 잔고내역서 조일팜 20261029 ~ 20261129", "purchase", ("20261029", "20261129"), {"vendor_name": "조일팜"})
source("거래처코드 20811 매입처 잔고내역서", "purchase", filters={"vendor_cd": "20811"})
source("거래처코드 00008 매출처 잔고내역서", filters={"vendor_cd": "00008"})
source("대자인병원과 동수원병원 매출처 잔고내역서", filters={"vendor_names": ["대자인병원", "동수원병원"]})
source("10월 박진석과 정원희 담당 종합병원 매출처 잔고내역서", dates=OCT,
       filters={"staff_codes": ["00008", "00110"], "vendor_kind": ["4"]})
source("거래처그룹 분류1과 분류2 매출처 잔고내역서", filters={"vendor_group": ["G1", "G2"]})
source("거래처종류 종합병원과 병원 매출처 잔고내역서", filters={"vendor_kind": ["4", "5"]})
source("담당자가 등록되지 않은 매입처 잔고내역서", "purchase", filters={"unassigned": True})
source("담당자코드 00008 매출처 잔고", filters={"staff_codes": "00008"})
source("거래처명에 대학병원이 들어가는 매출처 잔고", filters={"vendor_name": "대학병원"})
source("잔고가 있는 매출처 잔고내역서", view={"where": [("기말장부잔고", "비영", 0)]})
source("장부잔고가 1억원 이상인 매출처", view={"where": [("기말장부잔고", "이상", 100000000)]})
source("잔고가 마이너스인 매입처", "purchase", view={"where": [("기말장부잔고", "미만", 0)]})
source("장부잔고와 실잔고가 다른 매출처", view={"where": [("기말에누리잔고", "비영", 0)]})
source("에누리잔고가 있는 매입처", "purchase", view={"where": [("기말에누리잔고", "비영", 0)]})
source("담당자별 매출처 잔고내역서", view={"dimension": "담당자별"})
source("기말장부잔고가 많은 매출처 상위 10개", view={"sort": "기말장부잔고", "limit": 10})
source("11월 1일부터 3일까지로 해줘", dates=("20261101", "20261103"), filters={"vendor_name": "대자인병원"}, prior="10월 대자인병원 매출처 잔고내역서")
source("다시 10월로 해줘", dates=OCT, filters={"vendor_name": "대자인병원"}, prior="11월 대자인병원 매출처 잔고내역서")
source("정원희도 포함해줘", dates=OCT, filters={"staff_codes": ["00110", "00008"]}, prior="10월 박진석 담당 매출처 잔고내역서")
source("담당자 조건은 없애줘", dates=OCT, prior="10월 박진석 담당 매출처 잔고내역서")
source("거래처명 조건은 없애줘", dates=OCT, prior="10월 대자인병원 매출처 잔고내역서")


def current(q, *, prior=SALES, side="sales", kind="current", view=None, count=None, text=""):
    CASES.append(dict(question=q, side=side, dates=OCT, filters={}, view=view or {}, kind=kind,
                      prior=prior, count=count, text=text))


for q, dimension in (("현재표 담당자별 집계", "담당자별"), ("현재표 거래처종류 집계", "거래처종류별"),
                     ("현재표 거래처종류명 집계", "거래처종류별"), ("현재표 거래처그룹별 집계", "거래처그룹별"),
                     ("현재표 거래처구분별 합계", "거래처구분별"), ("현재표 거래처별 상세", "거래처별")):
    current(q, view={"dimension": dimension})
for q, mode in (("현재표 매출상세", "발생 상세"), ("현재표 매출내역 상세히 보여줘", "발생 상세"),
                ("현재표 입출금 자세히 보여줘", "입출금 상세"), ("현재표 입금 상세", "입출금 상세"),
                ("현재표 전체 상세", "전체 상세"), ("현재표 기본 잔고", "기본 잔고")):
    current(q, view={"view_mode": mode})
current("현재표 매입내역 상세히 보여줘", prior=BUY, side="purchase", view={"view_mode": "발생 상세"})
current("현재표 출금 상세", prior=BUY, side="purchase", view={"view_mode": "입출금 상세"})
current("현재표 담당자 정원희 조회", count=8)
current("현재표 담당자 정원 보여줘", count=8)
current("현재표 담당자코드 00008", count=8)
current("현재표 담당자 정원히 보여줘", kind="guidance", text="자동 선택")
current("현재표 전체 합계", kind="notice", text="기말")
current("현재표 기말장부잔고 합계", kind="notice", text="기말")
current("현재표 장부잔고와 실잔고 차이는?", kind="notice", text="8")
current("현재표 장부재고와 실재고 차이는?", kind="notice", text="잔고")
current("현재표 전체 집계표로 보여줘", view={"dimension": "전체"}, count=1)
current("현재표 기말장부잔고 상위 10개", view={"sort": "기말장부잔고", "limit": 10}, count=10)
current("현재표 분석해줘", kind="analysis")
current("현재표 Excel로 저장해줘", kind="notice", text="다운로드")
for q, side in (("매출처잔고매역서 조회", "sales"), ("매입처잔고매역서 조회", "purchase")):
    CASES.append(dict(question=q, side=side, kind="typo", prior="", text="업무명", filters={}, view={}))

for index, case in enumerate(CASES, 351):
    case["id"] = index
    case["action"] = "매출처 잔고내역서" if case["side"] == "sales" else "매입처 잔고내역서"
BY_ID = {c["id"]: c for c in CASES}
TRACE_BY_ID = {}


def verify_official_case(row):
    """No socket/ODBC access; real parser, main submit and result consumers."""
    import pandas as pd
    from app.services import vendor_balance as balance, vendor_balance_nlq as nlq, erp_table_nlq
    from app.services import datetime_tool
    from tools.check_payment_chat_runtime import Runtime
    from tools.check_vendor_balance_l4_c import row as vendor_row

    c = BY_ID[int(row["순번"])]
    test = TestCase()
    test.assertEqual(row["질문"], c["question"])
    test.assertEqual(row.get("선행질문") or "", c["prior"])
    test.assertEqual(row["기준 기능 (action)"], c["action"])
    rt = Runtime()
    rt.setUp()
    staff = {"00008": "정원희", "00110": "박진석"}
    catalogs = {"0009": {"4": "종합병원", "5": "병원"}, "0019": {"G1": "분류1", "G2": "분류2"}}
    source_frames = []

    def load(side, p, **_):
        records = []
        for i in range(12):
            code = ("53831" if side == "sales" else "20811") if i == 0 else "23114" if side == "purchase" and i == 11 else f"{i+1:05}"
            book = 200000000+i if i < 8 else -200000000 if i == 8 else -110 if i == 9 else 100+i
            r = vendor_row(code, book, book-1 if i < 8 else book)
            r.update(거래처명=("대자인병원 대학병원" if i < 8 else "동수원병원") if side == "sales" else ("조일팜" if i == 11 else "삼진제약"),
                     담당자코드="00008" if i < 8 else "00110" if i < 10 else "",
                     담당자명="정원희" if i < 8 else "박진석" if i < 10 else None,
                     거래처종류코드="4" if i < 8 else "5", 거래처종류명="종합병원" if i < 8 else "병원",
                     거래처그룹코드="G1" if i < 6 else "G2", 거래처그룹명="분류1" if i < 6 else "분류2",
                     거래처구분=side, 조회시작일=p["date_from"], 조회종료일=p["date_to"])
            records.append(r)
        frame = pd.DataFrame(records, dtype=object)
        for key, values in p["filters"].items():
            values = [values] if isinstance(values, str) else values
            column = {"vendor_cd": "거래처코드", "staff_codes": "담당자코드", "vendor_kind": "거래처종류코드", "vendor_group": "거래처그룹코드"}.get(key)
            if column:
                frame = frame.loc[frame[column].isin(values)]
            elif key in ("vendor_name", "vendor_names"):
                frame = frame.loc[frame["거래처명"].map(lambda name: any(v in name for v in values))]
            elif key == "unassigned":
                frame = frame.loc[frame["담당자코드"].eq("")]
        source_frames.append(frame.copy())
        return frame, {"fixture": True}

    try:
        with ExitStack() as stack:
            stack.enter_context(patch.object(datetime_tool, "operating_now", return_value=datetime(2026, 12, 3)))
            stack.enter_context(patch.object(erp_table_nlq, "kst_today", return_value=DAY))
            read = stack.enter_context(patch.object(balance, "load", side_effect=load))
            stack.enter_context(patch.object(balance, "current_vendor_staff_options", return_value=staff))
            stack.enter_context(patch.object(balance, "balance_code_options", side_effect=lambda group, *_: catalogs[group]))
            stack.enter_context(patch.object(balance.common, "allow_result", return_value=True))
            if c["prior"]:
                rt.submit(c["prior"])
                test.assertEqual(read.call_count, 1)
            before = read.call_count
            old_key = rt.h.state.get("__sims_current_table_source_key")
            source_meta = dict(rt.h.room["messages"][-1].get("meta", {})) if c["prior"] else {}
            rt.submit(c["question"])
            item = rt.h.room["messages"][-1]
            TRACE_BY_ID[c["id"]] = dict(action=item.get("action"), source_calls=read.call_count-before,
                status=item.get("meta", {}).get("result_status"),
                rows=item.get("meta", {}).get("row_count_total"),
                params=read.call_args.args[1] if read.call_args else {},
                current_key=rt.h.state.get("__sims_current_table_source_key"))
            if c["kind"] == "analysis":
                import json
                from app.ui import chat_middleware as chat
                from tools.check_llm_analysis_context_fix_20261022 import runtime as analysis_runtime
                from tools.check_llm_analysis_verified_output_20261022 import saved_message

                test.assertEqual(read.call_count, before)
                test.assertTrue(rt.h.state.get("__queue_ai"))
                test.assertEqual(rt.h.state["__sims_current_table_source_key"], old_key)
                frame = rt.h.state["__sims_export_tables_by_key"][old_key]
                meta = source_meta
                params = meta["balance_period"]
                ctx = chat._build_sims_analysis_context_from_df(frame, result={"df": frame, "meta": meta},
                    action_name=c["action"], params=params, meta=meta)
                ctx["table_key"] = old_key
                env, _, warnings, calls = analysis_runtime(16384)
                with patch.object(chat, "st", session_state={"__sims_llm_analysis_runner": env["_run_sims_llm_analysis_from_fragment"]}, warning=warnings.append, error=warnings.append):
                    chat._run_clicked_sims_llm_analysis(prompt=c["question"], key_suffix="official-f",
                        table_key=old_key, action=c["action"], analysis_ctx=ctx)
                test.assertFalse(warnings)
                test.assertEqual(len(calls), 1)
                call = calls[0]
                options = call["structured_analysis_options"]
                evidence = next(o for o in options if o["topic"] == "기말장부잔고")
                reply = json.dumps({"items": [{k: evidence[k] for k in ("evidence_id", "check_id")}]})
                final = saved_message(call["verified_analysis_table"], facts=call["verified_analysis_facts"],
                    model_text=reply, structured_options=options)["content"]
                test.assertIn(f"{sum(frame['기말장부잔고']):,}", final)
                TRACE_BY_ID[c["id"]].update(action=c["action"], rows=len(frame), status="structured_evidence_verified", model_mock_calls=1)
                return "메인 선행질문·분석 큐→동일 원본 Context·분석버튼→모델 대역→최종 정확금액; 실DB/모델0"
            if c["kind"] in ("typo", "guidance", "notice"):
                test.assertEqual(read.call_count, before)
                test.assertIn(c["text"], str(item))
                test.assertEqual(rt.h.state.get("__sims_current_table_source_key"), old_key)
                test.assertFalse(rt.h.state.get("__queue_ai"), str(item))
                return "실제 메인 제출→정확 금액/안전 안내; ERP0·현재 원본 유지"
            test.assertEqual(item["action"], c["action"], str(item))
            test.assertEqual(item["meta"]["result_status"], "success", str(item))
            if c["kind"] in ("source", "revision"):
                test.assertEqual(read.call_count, before+1)
                p = read.call_args.args[1]
                test.assertEqual((p["date_from"], p["date_to"]), c["dates"])
                test.assertEqual(p["filters"], c["filters"])
                # Display predicates are checked against independently authored data.
                if not c["prior"]:
                    plan = nlq.parse_balance(c["question"], c["side"]+"_balance", today=DAY)
                    test.assertEqual(plan["display"], c["view"])
                oracle = source_frames[-1].copy()
            else:
                test.assertEqual(read.call_count, before)
                oracle = source_frames[0].copy()
            for field, op, bound in c["view"].get("where", []):
                series = oracle[field]
                methods = {"비영": "ne", "인": "eq", "이상": "ge", "미만": "lt"}
                oracle = oracle.loc[getattr(series, methods[op])(bound)]
            if c.get("count") == 8 and "담당자" in c["question"]:
                oracle = oracle.loc[oracle["담당자코드"] == "00008"]
            if c["view"].get("limit"):
                oracle = oracle.sort_values("기말장부잔고", ascending=False).head(c["view"]["limit"])
            expected = len(oracle)
            dimension = c["view"].get("dimension", "거래처별")
            dim_col = {"담당자별": "담당자코드", "거래처종류별": "거래처종류코드", "거래처그룹별": "거래처그룹코드", "거래처구분별": "거래처구분"}.get(dimension)
            if dimension == "전체":
                expected = 1
            elif dim_col:
                expected = oracle[dim_col].nunique(dropna=False)
            test.assertEqual(item["meta"]["row_count_total"], c.get("count") or expected, str(item))
            test.assertEqual(item["meta"]["balance_facts"]["기말장부잔고"], sum(oracle["기말장부잔고"]))
            if "view_mode" in c["view"]:
                frame = rt.h.state["sims_tables"][item["meta"]["table_key"]]
                key = {"발생 상세": "공급가액", "입출금 상세": "현금", "전체 상세": "담당자코드", "기본 잔고": "기말장부잔고"}[c["view"]["view_mode"]]
                test.assertIn(key, frame)
            if c["kind"] == "current":
                test.assertIn(old_key, rt.h.state["__sims_export_tables_by_key"])
            return "실제 메인 제출→공통 서비스 대역/현재표→카드·전체 원본·정확 Facts; 실DB/모델0"
    finally:
        rt.doCleanups()


class OfficialBalanceContracts(TestCase):
    def test_official_balance_cases(self):
        for c in CASES:
            with self.subTest(id=c["id"], question=c["question"]):
                verify_official_case({"순번": c["id"], "질문": c["question"], "선행질문": c["prior"], "기준 기능 (action)": c["action"]})
