"""Stage 4 independent, offline regressions with actual authorization and receipt handling."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pyodbc

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.check_llm_common_tools_61 import fixture, ROLES, selected
from tools.check_llm_analysis_engine_62 import Script, response, call, total
from app.ui.current_table_followups.analysis_engine import analyze
from app.ui.current_table_followups.analysis_validation import validate_draft


class ValidationTest(unittest.TestCase):
    def setUp(self):
        self.db = self.enterContext(patch.object(pyodbc, "connect", side_effect=AssertionError("offline")))
        self.frame = fixture()
        self.before = self.frame.copy()
        self.env = self.enterContext(selected(self.frame, ROLES))
        self.table = self.env.tools
        self.receipt = self.aggregate("sum:금액", "sum:수량", "rows", "distinct:거래처")

    def tearDown(self):
        pd.testing.assert_frame_equal(self.frame, self.before)
        self.db.assert_not_called()

    def aggregate(self, *metrics, **kw):
        return self.table.call("aggregate", dict(scope="selected", metrics=list(metrics), **kw))["id"]

    def issues(self, text, q="요약"):
        return validate_draft(self.table, self.table.describe(q), text)[0]

    def ask(self, *turns):
        self.client = Script(turns)
        return analyze(self.env.item, self.env.meta, "수량 합계", client=self.client, model="test", verify=True)

    def test_value_sign(self):
        for draft in ("금액 -8원", "금액 9원", "금액 8.1원"):
            self.assertTrue(self.issues(draft))

    def test_wrong_subject(self):
        self.aggregate("sum:금액", group_by=["팀"])
        self.assertFalse(self.issues("A팀 금액 -2원"))
        self.assertTrue(self.issues("B팀 금액 -2원"))

    def test_metric(self):
        for draft in ("수량 8개", "금액 10원", "전체 2행", "고유 거래처 4개"):
            self.assertTrue(self.issues(draft))
        self.assertFalse(self.issues("고유 거래처 2개"))

    def test_scale(self):
        self.assertFalse(self.issues("금액 0.0008만원"))
        self.assertTrue(self.issues("금액 8억원"))
        self.assertTrue(self.issues("금액 8만원"))

    def test_time(self):
        self.aggregate("sum:금액", period="월")
        self.assertTrue(self.issues("2026-12 금액 -2원"))
        self.assertFalse(self.issues("2027-01 금액 -2원"))
        self.assertTrue(self.issues("2027-02 금액 -2원"))

    def share(self):
        rid = self.aggregate("sum:수량", group_by=["팀"], rank_by="sum:수량")
        self.table.call("leader_share", dict(rank_id=rid, metric="sum:수량"))

    def test_denominator(self):
        self.share()
        self.assertFalse(self.issues("A팀 수량 비중 50%"))
        self.assertTrue(self.issues("A팀 수량 비중 100%"))
        self.assertTrue(self.issues("A팀 수량 증가율 50%"))

    def test_percentage_point(self):
        self.share()
        self.assertTrue(self.issues("A팀 수량 비중 50%p"))

    def test_balance(self):
        self.assertTrue(self.issues("기말잔액의 기간 합계는 8원이다."))

    def test_causal(self):
        self.assertTrue(self.issues("금액 8원. 부실 때문이다."))
        self.assertTrue(self.issues("금액 8원. 위험군입니다."))

    def test_compound(self):
        self.assertTrue(self.issues("금액 8원", "금액과 수량을 보여줘"))
        self.assertFalse(self.issues("금액 8원, 수량 10개", "금액과 수량을 보여줘"))

    def test_no_basis(self):
        self.assertTrue(self.issues("차이가 큽니다."))
        self.assertTrue(self.issues("금액 8원", "구성비 분석"))

    def test_foreign_source(self):
        self.assertTrue(self.issues("금액 8원 [abcdef123456]"))
        with patch.dict(self.table._facts[self.receipt], source="other"):
            with self.assertRaises(PermissionError):
                self.issues("금액 8원")

    def test_unsupported(self):
        for prefix, reason in (("자료 부족", "missing_basis"), ("산식 미지원", "unsupported_formula")):
            r = analyze(self.env.item, self.env.meta, "이익률", client=Script([
                response(text=prefix + ": 원가 근거가 필요합니다."), response(text="OK")]), model="test", verify=True)
            self.assertEqual((r["status"], r["reason"]), ("insufficient", reason))

    def test_free_style(self):
        for s in ("금액은 8원입니다.", "총 8원의 매출입니다!", "이번 금액 **8원**", "계산한 결과는 8원입니다."):
            self.assertFalse(self.issues(s))
        r = self.aggregate("sum:수량")
        issues, links = validate_draft(self.table, self.table.describe("요약"),
                                       f"금액 8원, 수량 10개 [{self.receipt}][{r}]")
        self.assertFalse(issues)
        self.assertEqual(len(links[0]["evidence"]), 2)

    def test_advice(self):
        self.assertFalse(self.issues("금액 8원. 반품 가능성이 있으므로 다음에는 원전표를 점검하세요."))

    def test_loop(self):
        bad = response(text="총 수량 11개")
        r = self.ask(response(total("a")), bad, bad)
        self.assertEqual((r["status"], r["answer"], len(self.client.sent)), ("validation_failed", "", 3))

    def test_expiry(self):
        for key in ("index", "value"):
            def change(_):
                if key == "index":
                    self.frame.index = self.frame.index[::-1]
                else:
                    self.frame.loc[0, "수량"] = 99
                return response(text="OK")
            r = self.ask(response(total("a")), response(text="총 수량 10개"), change)
            self.assertEqual((r["status"], r["answer"], r["evidence"]), ("access_lost", "", {}))
            self.frame.index = self.before.index
            self.frame.loc[0, "수량"] = self.before.loc[0, "수량"]

    def test_scope(self):
        for obj, field, other in ((self.env.verified, "company_id", 4), (self.env.user, "user_id", "b"),
                                  (self.env.verified, "permissions", set())):
            with patch.object(obj, field, other):
                self.assertEqual(self.ask()["status"], "access_lost")
        with patch.dict(self.env.meta, table_key="other"):
            self.assertEqual(self.ask()["status"], "access_lost")

    def test_repair_reuse(self):
        r = self.ask(response(total("a")), response(text="수량 7개"), response(total("b")),
                     response(text="수량 10개"), response(text="OK"))
        self.assertEqual((r["status"], r["stats"]["reused"], r["stats"]["repairs"]), ("complete", 1, 1))

    def test_filter(self):
        self.table.call("filter", dict(scope="selected", conditions=[dict(column="팀", op="contains", values=["A"])]))
        self.assertTrue(self.issues("전체 2행"))
        self.assertFalse(self.issues("A팀 2행"))

    def test_uncited(self):
        self.assertTrue(self.issues("금액 8원. 수량 25개."))
        self.assertTrue(self.issues(f"금액 123원 [{self.receipt}]"))

    def test_recheck(self):
        r = self.ask(response(total("a")), response(text="수량은 10개입니다."), response(text="수정: 수량 20개"),
                     response(text="수량 20개"), response(text="수량은 10개입니다."), response(text="OK"))
        self.assertEqual((r["answer"], r["status"]), ("수량은 10개입니다.", "complete"))

    def test_contribution(self):
        frame = pd.DataFrame(dict(일자=["20261001", "20261001", "20261101", "20261101"],
                                  팀=["North", "South"]*2, 금액=[2800,1120,1680,1820]))
        with selected(frame, dict(dimensions=["팀"], date="일자", amount="금액")) as e:
            self.table = e.tools
            q = "월별 매출금액 변화에 기여한 팀"
            self.aggregate("sum:금액", period="월")
            r = self.aggregate("sum:금액", group_by=["팀"], rank_by="sum:금액")
            self.table.call("leader_share", dict(rank_id=r, metric="sum:금액"))
            base = "전체 10월 3,920원에서 11월 3,500원으로 420원 감소."
            self.assertTrue(self.issues(base+" North 누적 비중 60.38%가 감소의 원인이다.", q))
            self.aggregate("sum:금액", group_by=["팀"], period="월")
            text = (base+" North 10월 2,800원에서 11월 1,680원으로 1,120원 감소. "
                    "South 10월 1,120원에서 11월 1,820원으로 700원 증가하여 감소를 일부 상쇄했다.")
            self.assertFalse(self.issues(text, q))
            self.assertTrue(self.issues(text.replace("700원 증가", "700원 감소"), q))
            self.assertTrue(self.issues(text.replace("700원 증가", "38.46% 증가"), q))

    def test_gap(self):
        frame = pd.DataFrame({"A금액": [420], "B금액": [320]})
        with selected(frame, dict(amounts=list(frame))) as e:
            self.table = e.tools
            self.aggregate("sum:A금액", "sum:B금액")
            base = "A금액 420원이며, B금액 320원입니다. "
            self.assertFalse(self.issues(base + "두 금액 차이는 100원입니다."))
            for text in ("차액은 100원입니다.", base+"차이는 150원입니다.", base+"차이는 -100원입니다."):
                self.assertTrue(self.issues(text))

    def test_quantity_leader_amount(self):
        self.aggregate("sum:금액", "sum:수량", group_by=["팀"])
        self.assertFalse(self.issues("수량 선두인 B팀(10원)"))
        self.assertTrue(self.issues("B팀 수량은 10원"))

    def test_repeated_delta_and_rate(self):
        df = pd.DataFrame(dict(일자=["20261001", "20261101"], 금액=[300, 200]))
        with selected(df, dict(date="일자", amount="금액")) as e:
            self.table = e.tools
            self.aggregate("sum:금액", period="월")
            base = "10월 300원에서 11월 200원으로 100원 감소."
            self.assertFalse(self.issues(base+" 감소액은 100원입니다."))
            self.assertFalse(self.issues("10월 300원에서 11월 200원으로 감소율 33.33%"))
            self.assertTrue(self.issues("10월 300원에서 11월 200원으로 감소율 50%"))
            self.assertTrue(self.issues(base+" 감소액은 99원입니다."))

    def test_null_and_zero(self):
        self.aggregate("sum:금액", group_by=["명칭"])
        self.assertFalse(self.issues("봄빛 0원"))
        self.assertTrue(self.issues("여름 0원"))


class FollowupTest(unittest.TestCase):
    def setUp(self):
        self.db = self.enterContext(patch.object(pyodbc, "connect", side_effect=AssertionError("offline")))
        self.df = pd.DataFrame(dict(팀=["Alpha", "Beta", "Gamma"], 수량=[600, 1680, 1080],
                                    금액=[8757, 3717, 11277]))
        self.before = self.df.copy()
        self.env = self.enterContext(selected(self.df, dict(dimensions=["팀"], quantities=["수량"], amount="금액")))
        self.args = dict(scope="selected", metrics=["sum:수량", "sum:금액"], group_by=["팀"])
        for metric in self.args["metrics"]:
            self.env.tools.call("aggregate", dict(self.args, rank_by=metric))

    def tearDown(self):
        pd.testing.assert_frame_equal(self.before, self.df)
        self.db.assert_not_called()

    def verify(self, text, env=None):
        table = (env or self.env).tools
        return validate_draft(table, table.describe("요약"), text)

    def run_script(self, *turns, env=None, question="실적 요약"):
        e = env or self.env
        return analyze(e.item, e.meta, question, client=Script(turns), model="test", verify=True)

    def test_rank_metric(self):
        self.assertTrue(self.verify("Beta팀 수량 기준 3위입니다. Beta팀 수량은 1,680개입니다.")[0])
        errors, links = self.verify("Beta팀 수량 1위, 금액 기준 3위입니다.")
        self.assertFalse(errors)
        self.assertEqual([p["metric"] for p in links[0]["evidence"]], ["sum:수량", "sum:금액"])

    def test_coincident_positions(self):
        self.env.tools.call("aggregate", dict(self.args, rank_by="sum:금액", order="asc"))
        issues, links = self.verify("Beta 수량 1위. Beta 금액 오름차순 1위.")
        self.assertFalse(issues)
        self.assertEqual([(p["metric"], p["order"]) for l in links for p in l["evidence"]],
                         [("sum:수량", "desc"), ("sum:금액", "asc")])
        self.assertTrue(self.verify("Beta 금액 내림차순 1위")[0])
        self.assertTrue(self.verify("Beta 수량 오름차순 1위")[0])

    def test_equal_values_wrong_unit(self):
        df = pd.DataFrame(dict(금액=[40], 수량=[40]))
        with selected(df, dict(amount="금액", quantities=["수량"])) as e:
            e.tools.call("aggregate", dict(scope="selected", metrics=["sum:금액", "sum:수량"]))
            self.assertTrue(self.verify("금액은 40개", e)[0])
            self.assertTrue(self.verify("수량은 40원", e)[0])

    def test_superlatives(self):
        base = "Gamma팀 매출은 11,277원이며 매출이 가장 "
        self.assertTrue(self.verify(base+"낮습니다.")[0])
        self.assertFalse(self.verify(base+"높습니다.")[0])
        self.assertTrue(self.verify("Gamma 매출 11,277원으로 최하위")[0])
        self.assertFalse(self.verify("Beta 매출 3,717원으로 최저")[0])

    def test_extrema_functions(self):
        self.env.tools.call("aggregate", dict(scope="selected", metrics=["min:수량", "max:수량"]))
        self.assertFalse(self.verify("최솟값 600개, 최댓값 1,680개")[0])
        self.assertTrue(self.verify("최댓값 600개")[0])

    def test_direction_without_delta(self):
        with selected(pd.DataFrame(dict(일자=["20261001", "20261101"], 금액=[300, 220])),
                      dict(date="일자", amount="금액")) as e:
            e.tools.call("aggregate", dict(scope="selected", period="월", metrics=["sum:금액"]))
            self.assertTrue(self.verify("10월 300원에서 11월 220원으로 증가", e)[0])
            self.assertFalse(self.verify("10월 300원에서 11월 220원으로 감소", e)[0])

    def test_engine_counterexamples(self):
        for text in ("Beta팀 수량 기준 3위입니다. Beta팀 수량은 1,680개입니다.",
                     "Gamma팀 매출은 11,277원이며 매출이 가장 낮습니다."):
            result = self.run_script(response(call("q", rank_by="sum:수량", **self.args),
                                              call("m", rank_by="sum:금액", **self.args)),
                                     response(text=text), response(text=text))
            self.assertEqual((result["status"], result["answer"], result["stats"]["reviews"]),
                             ("validation_failed", "", 0))

    def test_valid_rows(self):
        self.env.tools.call("aggregate", dict(self.args, metrics=["count:금액", "rows"]))
        self.assertFalse(self.verify("Beta 유효 행수 1행")[0])
        for unit in ("개", "건"):
            self.assertIn("유효 행수", self.verify("Beta 유효 행수 1"+unit)[0][-1])

    def test_payment_repair(self):
        frame = pd.DataFrame(dict(구분=["입금", "출금", "입금"], 금액=[1400, 1000, 500]))
        with selected(frame, dict(dimensions=["구분"], amount="금액", split="구분")) as e:
            good = "입금 금액은 1,900원입니다. 출금 금액은 1,000원입니다. 현금 여부는 결제수단을 확인하세요."
            r = self.run_script(response(call("a", scope="selected", metrics=["sum:금액", "count:금액"],
                                              group_by=["구분"])),
                                response(text="입금 1,900원(2개), 출금 1,000원(1개)"),
                                response(text=good), response(text="OK"), env=e)
            self.assertIn("유효 행수", r["feedback"][0][0])
            self.assertEqual((r["answer"], r["status"]), (good, "complete"))

    def test_mean_repair(self):
        df = pd.DataFrame(dict(팀=["Gamma"]*120, 수량=[9]*120))
        with selected(df, dict(dimensions=["팀"], quantities=["수량"])) as e:
            draft = "Gamma 수량 1,080개, 행수 120행입니다. Gamma 행당 평균 수량 9개입니다."
            r = self.run_script(response(call("a", metrics=["sum:수량", "rows"], scope="selected", group_by=["팀"])),
                                response(text=draft), response(call("b", metrics=["mean:수량", "count:수량", "rows"],
                                                                  scope="selected", group_by=["팀"])),
                                response(text=draft), response(text="OK"), env=e)
            self.assertIn("mean:", r["feedback"][0][0])
            self.assertEqual((r["status"], r["answer"]), ("complete", draft))
            self.assertEqual(r["links"][-1]["evidence"][0]["metric"], "mean:수량")

    def test_null_denominator(self):
        with selected(pd.DataFrame(dict(수량=pd.array([9, None], dtype="Int64"))), dict(quantities=["수량"])) as e:
            e.tools.call("aggregate", dict(scope="selected", metrics=["mean:수량", "count:수량", "rows"]))
            self.assertTrue(self.verify("행당 평균 수량 9개", e)[0])
            self.assertFalse(self.verify("유효값 평균 수량 9개", e)[0])

    def test_markdown(self):
        table = "| 팀 | 수량(개) | 수량 순위 | 금액(원) | 금액 순위 |\n|---|---:|---:|---:|---:|\n|Beta|1,680|1|3,717|3|"
        self.assertFalse(self.verify(table)[0])
        for bad in (table.replace("|1|", "|3|"), table.replace("3,717", "3,718"), table+"\n총 50원"):
            self.assertTrue(self.verify(bad)[0])

    def test_rank_heading_and_ordinal(self):
        draft = "### 1. 팀별 수량 순위 및 선두 비중\n1. Beta팀 1,680개\n2. Gamma팀 1,080개\n3. Alpha팀 600개"
        issues, links = self.verify(draft)
        self.assertFalse(issues)
        self.assertEqual(sum(p["kind"] == "rank" for l in links for p in l["evidence"]), 3)
        self.assertTrue(self.verify(draft.replace("2. Gamma", "1. Gamma"))[0])

    def test_summary_with_range(self):
        self.env.tools.call("aggregate", dict(self.args, metrics=["min:금액", "max:금액", "mean:금액"]))
        draft = "Beta 합계 3,717원 (평균 3,717원, 최소 3,717원, 최대 3,717원)"
        self.assertFalse(self.verify(draft)[0])
        self.assertTrue(self.verify(draft.replace("평균 3,717", "평균 3,719"))[0])

    def test_rank_table_equal_digits(self):
        frame = pd.DataFrame(dict(팀=["A", "B"], 수량=[11, 22], 금액=[11, 22]))
        with selected(frame, dict(dimensions=["팀"], quantities=["수량"], amount="금액")) as env:
            env.tools.call("aggregate", dict(self.args, rank_by="sum:금액"))
            self.assertTrue(self.verify("B팀 수량 기준 1위, 수량 22개", env)[0])
            self.assertFalse(self.verify("B팀 금액 기준 1위, 금액 22원", env)[0])

    def test_list(self):
        text = "1. **Beta** 수량 1,680개, 금액 3,717원\n2) Gamma 금액 11,277원"
        self.assertFalse(self.verify(text)[0])
        self.assertTrue(self.verify(text.replace("11,277", "11,276"))[0])

    def partial(self, review):
        bad = response(text="Beta 수량 1,680개입니다.\nGamma 금액 99원입니다.")
        return self.run_script(response(call("a", **self.args)), bad, bad, review, question="Beta 수량")

    def test_partial_review(self):
        r = self.partial(response(text="OK"))
        self.assertEqual((r["status"], r["reason"], r["answer"]),
                         ("partial", "unverified_supplement", "Beta 수량 1,680개입니다."))
        self.assertEqual((len(r["links"]), r["stats"]["reviews"]), (1, 1))

    def test_partial_keeps_advice_for_recheck(self):
        good = "Beta 수량 1,680개입니다.\n품목별 자료를 추가 확인하세요."
        bad = response(text=good+"\n"*21+"Gamma 금액 99원입니다.")

        def review(messages):
            self.assertIn("품목별 자료", messages[-1]["content"])
            self.assertNotIn("99원", messages[-1]["content"])
            return response(text="OK")

        r = self.run_script(response(call("a", **self.args)), bad, bad, review)
        self.assertEqual((r["status"], r["answer"]), ("partial", good))

    def test_partial_review_reject(self):
        r = self.partial(response(text="수정: 근거 부족"))
        self.assertEqual((r["status"], r["answer"]), ("validation_failed", ""))

    def test_partial_expiry(self):
        def change(_):
            self.df.index = self.df.index[::-1]
            return response(text="OK")
        try:
            r = self.partial(change)
            self.assertEqual((r["status"], r["answer"], r["evidence"]), ("access_lost", "", {}))
            self.assertNotIn("links", r)
        finally:
            self.df.index = self.before.index


if __name__ == "__main__":
    unittest.main(verbosity=2)
