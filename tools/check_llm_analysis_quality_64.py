"""Offline stage 4 review and lossless stage 5 metadata contracts."""
import json
from decimal import Decimal
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import pandas as pd
import pyodbc

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.check_llm_common_tools_61 import fixture, ROLES, selected
from tools.check_llm_analysis_engine_62 import Script, response, call, total
from app.ui.current_table_followups.analysis_engine import Limits, analyze
from app.ui.current_table_followups.analysis_validation import review_issue, validate_draft


class QualityTest(unittest.TestCase):
    def setUp(self):
        self.db = self.enterContext(patch.object(pyodbc, "connect", side_effect=AssertionError("offline")))
        self.frame = fixture()
        self.before = self.frame.copy()
        self.env = self.enterContext(selected(self.frame, ROLES))
        self.draft = "수량은 10개입니다."

    def tearDown(self):
        self.db.assert_not_called()
        pd.testing.assert_frame_equal(self.frame, self.before)

    def ask(self, *turns, env=None, question="수량 합계", requests=10):
        env = env or self.env
        self.client = Script(turns)
        return analyze(env.item, env.meta, question, client=self.client, model="test",
                       verify=True, limits=Limits(requests=requests))

    def test_period_conflicting_review(self):
        df = pd.DataFrame(dict(일자=["20261001"]*2+["20261101"]*2,
                               팀=["North", "South"]*2, 금액=[2800, 1120, 1680, 1820]))
        draft = ("전체 10월 3,920원에서 11월 3,500원으로 420원 감소. "
                 "North 10월 2,800원에서 11월 1,680원으로 1,120원 감소. "
                 "South 10월 1,120원에서 11월 1,820원으로 700원 증가하여 감소를 일부 상쇄했다.")
        args = dict(metrics=["sum:금액"], period="월", scope="selected")
        with selected(df, dict(dimensions=["팀"], date="일자", amount="금액")) as env:
            r = self.ask(response(call("a", **args), call("b", group_by=["팀"], **args)),
                         response(text=draft), response(text="수정: -1,120 + 700 = -420 맞다. OK"),
                         response(text="OK"), env=env, question="월별 매출금액 변화에 기여한 팀")
        self.assertEqual((r["answer"], r["reviews"], r["stats"]["repairs"]), (draft, ["unclear", "ok"], 0))
        self.assertTrue(all(e["id"] in r["evidence"] for l in r["links"] for e in l["evidence"]))

    def test_advisory_preserves_draft(self):
        for kind in ("advice", "style"):
            opinion = json.dumps(dict(kind=kind, quote="수량", reason="표도 고려", id=""))
            r = self.ask(response(total("a")), response(text=self.draft), response(text=opinion))
            self.assertEqual((r["reviews"], r["answer"]), ([kind], self.draft))

    def test_review_integrity(self):
        table = self.env.tools
        ref = table.call("aggregate", dict(scope="selected", metrics=["sum:수량"]))["id"]
        desc = table.describe("수량 합계와 조치")
        links = validate_draft(table, desc, self.draft)[1]
        for kind, quote, reason, rid, expected in (
            ("fact", "10개", "값 불일치", ref, "unclear"),
            ("fact", "수량", "근거 불일치", "not_found", "unclear"),
            ("fact", "수량", "값은 20개", ref, "unclear"),
            ("omission", "조치", "요청 누락", "", "omission"),
            ("omission", "이익", "요청 누락", "", "unclear"),
            ("unsupported", "수량", "판단 근거 부족", "", "unsupported"),
            ("style", "없는 내용", "표현", "", "unclear"),
        ):
            raw = json.dumps(dict(kind=kind, quote=quote, reason=reason, id=rid))
            self.assertEqual(review_issue(raw, self.draft, desc, links, table._facts)[0], expected)

    def test_invalid_review_not_approval(self):
        bad = response(text="OK 수정: 수치 오류")
        r = self.ask(response(total("a")), response(text=self.draft), bad, bad)
        self.assertEqual((r["answer"], r["reason"], r["stats"]["reviews"]), ("", "unclear_review", 2))

    def test_no_wrong_receipt(self):
        table = self.env.tools
        ref = table.call("aggregate", dict(scope="selected", metrics=["sum:금액"]))["id"]
        table.call("aggregate", dict(scope="selected", metrics=["sum:수량"]))
        for suffix in ("[" + ref + "]", "[aaaaaaaaaaaa]", "[bad]"):
            self.assertTrue(validate_draft(table, table.describe("수량"), "수량 10개"+suffix)[0])

    def test_orphan_or_redirected_scope(self):
        table = self.env.tools
        parent = table.call("filter", dict(scope="selected", conditions=[
            dict(column="팀", op="contains", values=["A"])]))["id"]
        child = table.call("aggregate", dict(scope=parent, metrics=["rows"]))["id"]
        desc = table.describe("요약")
        table._facts[child]["parent"] = "selected"
        with self.assertRaises(PermissionError):
            validate_draft(table, desc, "요약")
        table._facts[child]["parent"] = parent
        del table._facts[parent]
        with self.assertRaises(PermissionError):
            validate_draft(table, desc, "요약")

    def test_keep_checked_advice_only(self):
        draft = "수량 10개입니다.\n금액 900원입니다.\n제품별 자료를 추가 확인하세요."
        bad = response(text=draft)
        r = self.ask(response(total("a")), bad, bad, response(text="OK"))
        self.assertEqual((r["status"], r["incomplete"]["verified_text"]), ("partial", True))
        self.assertEqual(r["answer"], draft.replace("금액 900원입니다.\n", ""))
        self.assertTrue(r["incomplete"]["issues"])
        self.assertEqual(json.loads(self.client.sent[-1]["messages"][-1]["content"])["draft"], r["answer"])

    def test_invalid_metric_explained_not_dropped(self):
        for metrics, hint in [(["rows", "수량"], "distinct:"), (["rows"]*7, "at most 6")]:
            bad = call("bad", scope="selected", metrics=metrics)
            r = self.ask(response(bad), response(total("a")), response(text=self.draft), response(text="OK"))
            self.assertIn(hint, self.client.sent[1]["messages"][-1]["content"])
            self.assertEqual((r["answer"], r["stats"]["rejected"], len(r["evidence"])), (self.draft, 1, 1))

    def test_repair_uses_existing_group_context(self):
        frame = pd.DataFrame(dict(팀=["East"]*3, 수량=[5, 7, 9]))
        args = dict(scope="selected", group_by=["팀"], metrics=["sum:수량", "rows", "mean:수량", "count:수량"])
        draft = "East팀 수량 21개, 행수 3행입니다. East팀 행당 평균 수량 7개입니다."
        with selected(frame, dict(dimensions=["팀"], quantities=["수량"])) as env:
            result = self.ask(response(call("a", **args)), response(text="East팀\n수량 21개"),
                              response(text=draft), response(text="OK"), env=env)
        repair = json.loads(self.client.sent[2]["messages"][-1]["content"])
        self.assertEqual(repair["calculated"][0]["groups"], [{"팀": "East"}])
        self.assertEqual((result["answer"], result["stats"]["calls"]), (draft, 1))

    def test_reserve_final_review(self):
        r = self.ask(response(total("a")), response(text=self.draft), response(text="OK"), requests=3)
        self.assertEqual((r["status"], r["stats"]["requests"]), ("complete", 3))
        self.assertEqual([x["tool_choice"] for x in self.client.sent], ["auto", "none", "none"])

    def test_wide_table_last_column(self):
        for width in (71, 158):
            names = ["분석 구분 항목"+str(i) for i in range(width-1)]
            df = pd.DataFrame({**{c: ["가"]*301 for c in names}, "수량": [0]*300+[10]})
            with selected(df, dict(dimensions=names, quantities=["수량"])) as env:
                wire = env.tools.describe("수량 합계", compact=True)
                cols = list(wire["columns"]) if "columns" in wire else [
                    c for group in wire["column_groups"] for c in group["names"]]
                self.assertCountEqual(cols, df.columns)
                self.assertIn("sum:수량", wire["metrics"])
                if width == 158:
                    with self.assertRaises(ValueError):
                        env.tools.describe("수량 합계")
                r = self.ask(response(total("a")), response(text=self.draft), response(text="OK"), env=env)
                self.assertEqual((r["answer"], next(iter(r["evidence"].values()))["total"]), (self.draft, 301))

    def test_expired_during_recheck(self):
        def expire(_):
            self.frame.index = self.frame.index[::-1]
            return response(text="OK")
        try:
            r = self.ask(response(total("a")), response(text=self.draft), response(text="OK?"), expire)
            self.assertEqual((r["status"], r["answer"], r["evidence"]), ("access_lost", "", {}))
        finally:
            self.frame.index = self.before.index


class Evidence66Test(unittest.TestCase):
    def setUp(self):
        self.db = self.enterContext(patch.object(pyodbc, "connect", side_effect=AssertionError("offline")))
        self.df = pd.DataFrame(dict(부서명=["동부"]*2 + ["서부", "남부"], 제품코드=["01","02","02","03"],
                                    사용자코드=["X"]*4))
        self.original = self.df.copy()
        self.env = self.enterContext(selected(self.df, dict(dimensions=["부서명"], codes=["제품코드", "사용자코드"])))
        self.table = self.env.tools
        self.table.call("aggregate", dict(scope="selected", metrics=["rows","distinct:제품코드"]))
        self.args = dict(scope="selected", group_by=["부서명"], metrics=["rows"])
        self.table.call("aggregate", self.args)
        self.desc = self.table.describe("요약", compact=True)

    def tearDown(self):
        self.db.assert_not_called()
        pd.testing.assert_frame_equal(self.df, self.original)

    def test_group_roles(self):
        for text in ("3개 부서", "부서명 그룹 수 3개", "부서명 기준 3개의 그룹"):
            errors, links = validate_draft(self.table, self.desc, text)
            self.assertFalse(errors)
            self.assertEqual(links[0]["evidence"][0]["kind"], "groups")
        for text in ("4개 부서", "부서명 그룹 2개", "부서명 3명", "제품명 그룹 3개", "거래 건수 4행"):
            self.assertTrue(validate_draft(self.table, self.desc, text)[0], text)

    def test_group_not_distinct(self):
        self.assertNotIn("사용자코드", self.desc["columns"])
        desc = dict(self.desc, question="그룹 개수와 고유 제품코드")
        self.assertTrue(validate_draft(self.table, desc, "고유 제품코드 3개")[0])
        self.assertFalse(validate_draft(self.table, desc, "고유 제품코드 3개. 부서명 그룹 3개")[0])

    def test_filtered_and_ranked(self):
        with selected(self.df, dict(dimensions=["부서명"])) as env:
            t = env.tools
            ref = t.call("filter", dict(scope="selected", conditions=[
                dict(column="부서명", op="contains", values=["동부"])]))["id"]
            t.call("aggregate", dict(self.args, scope=ref))
            self.assertTrue(validate_draft(t, self.desc, "전체 부서명 그룹 1개")[0])
            t.call("aggregate", dict(self.args, rank_by="rows", top=1))
            self.assertTrue(validate_draft(t, self.desc, "전체 부서명 그룹 1개")[0])
            self.assertFalse(validate_draft(t, self.desc, "전체 부서명 그룹 3개")[0])

    def test_interval_not_time_series(self):
        interval = "2026-10-01 ~ 2026-10-31"
        desc = dict(self.desc, conditions="조회기간 " + interval)
        self.assertFalse(validate_draft(self.table, desc, "조회기간 "+interval+" 전체 4행")[0])
        for s in ("조회기간 2026-10-01 ~ 2026-10-30", "10월", "조회기간 "+interval+" 11월"):
            self.assertTrue(validate_draft(self.table, desc, s+" 4행")[0])

    def test_profile_not_title(self):
        from app.ui.current_table_followups.analysis_tools import TableTools
        t = TableTools(dict(self.env.item, title="매입처 잔고내역서"),
                       dict(self.env.meta, analysis_type="users_master"))
        self.assertIn("등록 행", t.describe("분석", compact=True)["grain"])

    def test_one_state_group(self):
        with selected(pd.DataFrame({"상태":["유효"]*12}), dict(dimensions=["상태"])) as env:
            env.tools.call("aggregate", dict(scope="selected", group_by=["상태"], metrics=["rows"]))
            d = env.tools.describe("그룹 개수")
            self.assertFalse(validate_draft(env.tools, d, "상태 그룹 1개")[0])
            self.assertFalse(validate_draft(env.tools, d, "유효 (1개 그룹): 12행")[0])
            self.assertTrue(validate_draft(env.tools, d, "유효 (2개 그룹): 12행")[0])
            self.assertTrue(validate_draft(env.tools, d, "상태 그룹 12개")[0])

    def test_repair_keeps_proof_not_failed_history(self):
        script = Script([response(call("bad", scope="selected", metrics=["bad"])),
                         response(call("ok", **self.args)), response(text="부서명 그룹 9개"),
                         response(text="부서명 그룹 3개"), response(text="OK")])
        r = analyze(self.env.item, self.env.meta, "그룹 개수", client=script, model="test", verify=True)
        self.assertEqual((r["status"], r["answer"]), ("complete", "부서명 그룹 3개"))
        repair = script.sent[-2]["messages"]
        self.assertIn("results", json.loads(repair[2]["content"]))
        self.assertFalse(any(m["role"] == "tool" for m in repair))


class BusinessEvidence67Test(unittest.TestCase):
    def setUp(self):
        self.db = self.enterContext(patch.object(pyodbc, "connect", side_effect=AssertionError("offline")))
        self.df = pd.DataFrame(dict(
            분류=["A", "B", "C", "D"], 일자=["20261101", "20261201", "20261202", "20261203"],
            금액=[Decimal("9007199254740993.007"), Decimal("-0.002"), Decimal(0), None],
            수량=[Decimal("2.50"), Decimal("2.5"), Decimal("1.25"), Decimal("0")],
            단가=[Decimal("1.009"), Decimal("2.501"), None, None],
            실회전일=[1]*4, DC율=[2]*4, 기말잔고=[3]*4, 재고준비율=[4]*4))
        self.before = self.df.copy()
        roles = dict(date="일자", dimensions=["분류"], amounts=["금액", "실회전일", "DC율", "기말잔고", "재고준비율"],
                     quantities=["수량"], unit_prices=["단가"])
        self.env = self.enterContext(selected(self.df, roles))
        self.t = self.env.tools

    def tearDown(self):
        self.db.assert_not_called()
        pd.testing.assert_frame_equal(self.df, self.before)

    def agg(self, *metrics, scope="selected", **kw):
        return self.t.call("aggregate", dict(metrics=list(metrics), scope=scope, **kw))

    def test_precision_and_null(self):
        result = self.agg("sum:금액", "count:금액", "min:금액", "max:금액", "mean:금액")
        values = result["records"][0]["values"]
        self.assertEqual(values["count:금액"], 3)
        self.assertEqual(values["sum:금액"], "9007199254740993.005")
        self.assertEqual(values["min:금액"], "-0.002")
        self.assertEqual(values["max:금액"], "9007199254740993.007")
        self.assertTrue(values["mean:금액"].startswith("3002399751580331.00166666"))
        json.dumps(result, allow_nan=False)

    def test_decimal_bounds(self):
        ref = self.t.call("filter", dict(scope="selected", conditions=[
            dict(column="금액", op="<=", values=["0"])]))
        self.assertEqual(ref["rows"], 2)
        self.assertEqual(self.agg("sum:금액", scope=ref["id"])["records"][0]["values"]["sum:금액"], "-0.002")

    def test_exact_not_display_rounding(self):
        self.agg("sum:금액")
        desc = self.t.describe("금액 합계")
        errors, _ = validate_draft(self.t, desc, "금액 합계 9,007,199,254,740,993.01원")
        self.assertIn("9,007,199,254,740,993.005원", " ".join(errors))
        self.assertFalse(validate_draft(self.t, desc, "금액 합계 9,007,199,254,740,993.005원")[0])

    def test_prices(self):
        values = self.agg("min:단가", "max:단가")["records"][0]["values"]
        self.assertEqual(values, {"min:단가": "1.009", "max:단가": "2.501"})
        d = self.t.describe("단가 최소")
        self.assertFalse(validate_draft(self.t, d, "단가 최소 1.009원")[0])
        for wrong in ("단가 최소 1.01원", "단가 합계 1.009원", "금액 최소 1.009원"):
            self.assertTrue(validate_draft(self.t, d, wrong)[0])

    def test_non_additive(self):
        for m in ("sum:단가", "mean:단가", "sum:기말잔고", "sum:실회전일", "mean:DC율", "sum:재고준비율"):
            with self.assertRaises(ValueError, msg=m):
                self.agg(m)

    def test_competition_tie_and_share(self):
        rank = self.agg("sum:수량", group_by=["분류"], rank_by="sum:수량")
        self.assertEqual([r["rank"] for r in rank["records"]], [1, 1, 3, 4])
        result = self.t.call("leader_share", dict(rank_id=rank["id"], metric="sum:수량"))
        self.assertEqual(Decimal(result["denominator"]), Decimal("6.25"))
        self.assertEqual([v["percent"] for v in result["leaders"]], ["40.00", "40.00"])

    def test_negative_or_missing(self):
        rank = self.agg("sum:금액", group_by=["분류"], rank_by="sum:금액")
        self.assertEqual(rank["excluded_nulls"], 1)
        self.assertFalse(rank["complete"])
        with self.assertRaises(ValueError):
            self.t.call("leader_share", dict(rank_id=rank["id"], metric="sum:금액"))

    def test_decimal_growth(self):
        from app.ui.current_table_followups.analysis_validation import _points
        self.agg("sum:수량", period="월")
        pts = {p.kind: p.value for p in _points(self.t._facts)}
        self.assertEqual((pts["change"], pts["growth"]), (Decimal("1.25"), Decimal(50)))

    def test_expired_decimal(self):
        self.agg("sum:금액")
        self.env.permissions.clear()
        with self.assertRaises(PermissionError):
            self.agg("sum:금액")

    def test_master_grain(self):
        from app.ui.current_table_followups.analysis_tools import TableTools
        t = TableTools(self.env.item, dict(self.env.meta, analysis_type="users_master"))
        t.call("aggregate", dict(scope="selected", metrics=["rows"]))
        d = t.describe("행수", compact=True)
        self.assertTrue(validate_draft(t, d, "전체 4행. 이는 실제 인원입니다.")[0])
        self.assertFalse(validate_draft(t, d, "전체 4행. 실제 인원은 판단할 수 없습니다.")[0])

    def test_balance_limits(self):
        from app.ui.current_table_followups.analysis_tools import TableTools, chat
        item = dict(self.env.item, action="매입처 잔고내역서")
        meta = dict(self.env.meta, table_key="balance-key")
        self.env.state["sims_export_tables"]["balance-key"] = self.df
        chat._stash_sims_export_provenance("balance-key", self.df, item, meta)
        t = TableTools(item, meta)
        t.call("aggregate", dict(scope="selected", metrics=["rows"]))
        d = t.describe("행수", compact=True)
        for claim in ("차이는 미결제 금액입니다.", "차액은 연체 채무입니다.", "이는 기말잔고입니다.",
                      "한 행은 개별 거래 한 건을 뜻합니다.", "계산가능은 대사 완료를 의미합니다."):
            self.assertTrue(validate_draft(t, d, "전체 4행. "+claim)[0], claim)
        self.assertFalse(validate_draft(t, d, "전체 4행. 미결제 여부는 전표 확인이 필요합니다.")[0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
