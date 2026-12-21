"""Stage 2: actual cache, scope and calculation contracts with synthetic identity/I/O."""
from contextlib import contextmanager, ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import sys
import unittest

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import external_api_management as authority, external_api_session, erp_table_query_service
from app.ui import chat_middleware as chat, ssai_login
from app.ui.current_table_followups.analysis_tools import TableTools


@contextmanager
def selected(frame, roles, parent=None):
    state = {"current_room": "room", "sims_export_tables": {"selected-key": frame}}
    runtime = SimpleNamespace(session_state=state)
    user = SimpleNamespace(user_id="synthetic")
    company = {"company_id": 3}
    permissions = {"IO_READ"}
    verified = SimpleNamespace(company_id=3, user_id=user.user_id, permissions=permissions.copy(),
                               epoch=external_api_session.marker(state))
    with ExitStack() as stack:
        for obj, attr, value in (
            (chat, "st", runtime), (ssai_login, "st", runtime),
            (ssai_login, "get_current_user", lambda: user),
            (ssai_login, "get_selected_company", lambda: company),
            (ssai_login, "get_current_permissions", lambda: permissions),
            (authority, "load_current_api_session", lambda **kw: verified),
        ):
            stack.enter_context(patch.object(obj, attr, value))
        scope = erp_table_query_service.query_scope("IO_READ")
        item = dict(action="입출금 조회", title="합성 실적", df=frame.head(300))
        meta = dict(table_key="selected-key", room_id="room", source_room_id="room",
                    query_scope=scope, query_summary="합성 선택 범위", row_count_total=len(frame),
                    full_source_verified=True, analysis_roles=roles)
        if parent:
            meta.update(current_table_followup=True, source_table_key=parent)
        chat._stash_sims_export_provenance("selected-key", frame, item, meta)
        yield SimpleNamespace(tools=TableTools(item, meta), state=state, user=user, verified=verified,
                              company=company, permissions=permissions, item=item, meta=meta)


ROLES = dict(date="일자", dimensions=["팀", "명칭"], codes=["제품", "거래처"], amount="금액",
             quantities=["수량", "전화번호"])


def fixture():
    return pd.DataFrame(dict(팀=["B", "A", "A", "B"], 명칭=["봄", "봄빛", "눈", "여름"],
                             일자=["20261231", "20270101", "20270102", "20270103"],
                             거래처=["01", "01", "02", None], 제품=["001", "A2", "001", "1"],
                             금액=pd.array([10, 0, -2, None], dtype="Int64"),
                             수량=[4, 2, 3, 1], 전화번호=[1]*4, 잔액=[800]*4))


class ToolsTest(unittest.TestCase):
    def setUp(self):
        self.df = fixture()
        self.env = self.enterContext(selected(self.df, ROLES))
        self.tools = self.env.tools

    def agg(self, *metrics, scope="selected", **opts):
        return self.tools.call("aggregate", dict(scope=scope, metrics=list(metrics), **opts))

    def where(self, *clauses, scope="selected"):
        return self.tools.call("filter", dict(scope=scope, conditions=[
            dict(column=c, op=o, values=v) for c, o, v in clauses]))

    def test_all_rows(self):
        df = pd.concat([self.df]*100, ignore_index=True)
        with selected(df, ROLES) as env:
            self.assertEqual(len(env.item["df"]), 300)
            self.assertEqual(env.tools.describe("전체")["rows"], 400)
            r = env.tools.call("aggregate", dict(scope="selected", metrics=["sum:수량"]))
            self.assertEqual(r["records"][0]["values"]["sum:수량"], 1000)

    def test_filters(self):
        rows = self.where(("명칭", "contains", ["봄", "여름"]), ("제품", "in", ["001", "A2"]))
        self.assertEqual(rows["rows"], 2)
        self.assertEqual(self.where(("금액", "==", ["0"]), scope=rows["id"])["rows"], 1)
        self.assertEqual(self.where(("금액", "!=", ["0"]))["rows"], 2)
        self.assertEqual(self.where(("일자", ">=", ["2027-01-01"]))["rows"], 3)
        self.assertEqual(self.where(("제품", "in", ["1"]))["rows"], 1)
        self.assertEqual(self.where(("금액", "<", ["0"]), scope=rows["id"])["rows"], 0)
        self.assertEqual(self.agg("rows")["rows"], 4)
        pd.testing.assert_frame_equal(self.df, fixture())

    def test_counts_nulls_and_totals(self):
        result = self.agg("rows", "distinct:제품", "distinct:거래처", "sum:금액", "sum:수량", "count:금액")
        self.assertEqual(list(result["records"][0]["values"].values()), [4, 3, 2, 8, 10, 3])
        stats = self.agg("mean:수량", "min:금액", "max:금액")
        self.assertEqual(list(stats["records"][0]["values"].values()), ["2.5", -2, 10])
        for product in ["1", "missing"]:
            key = self.where(("제품", "in", [product]))["id"]
            self.assertIsNone(self.agg("sum:금액", scope=key)["records"][0]["values"]["sum:금액"])

    def test_large_exact(self):
        df = pd.DataFrame({"금액": [10**25, 1, -1, 7]})
        with selected(df, ROLES) as env:
            result = env.tools.call("aggregate", dict(scope="selected", metrics=["sum:금액"]))
            self.assertEqual(result["records"][0]["values"]["sum:금액"], 10**25 + 7)

    def test_periods_and_composite(self):
        self.assertEqual(self.agg("rows", group_by=["팀", "제품"])["groups"], 4)
        for label, expected in [("월", 2), ("일자", 4), ("요일", 4), ("주", 1)]:
            r = self.agg("sum:금액", period=label)
            self.assertEqual(r["groups"], expected)
            self.assertEqual(sum(x["values"]["sum:금액"] or 0 for x in r["records"]), 8)

    def test_competition_and_dependency(self):
        ranked = self.agg("sum:수량", rank_by="sum:수량", top=1, group_by=["팀"])
        self.assertEqual([x["rank"] for x in ranked["records"]], [1, 1])
        share = self.tools.call("leader_share", dict(rank_id=ranked["id"], metric="sum:수량"))
        self.assertEqual([x["percent"] for x in share["leaders"]], ["50.00", "50.00"])
        for kwargs in (dict(metric="sum:금액"), dict(metric="sum:수량", team="A")):
            with self.assertRaises(ValueError):
                self.tools.call("leader_share", dict(rank_id=ranked["id"], **kwargs))
        self.assertEqual(self.tools._facts[share["id"]]["parent"], ranked["id"])
        low = self.agg("rows", rank_by="rows", order="asc", top=1, group_by=["제품"])
        self.assertEqual(len(low["records"]), 2)

    def test_restricted(self):
        self.assertNotIn("전화번호", self.tools.describe("분석")["columns"])
        for metric in ("sum:전화번호", "sum:제품", "sum:잔액", "sum:원가", "exec"):
            with self.assertRaises(ValueError):
                self.agg(metric)
        for tool, args in (("sql", {}), ("python", {}), ("aggregate", {"company_id": 3}),
                           ("leader_share", {"rank_id": "guessed", "metric": "rows"})):
            with self.assertRaises(ValueError):
                self.tools.call(tool, args)
        for term in (("금액", ">", ["nan"]), ("제품", "contains", ["1"]), ("명칭", "in", ["눈"])):
            with self.assertRaises(ValueError):
                self.where(term)

    def test_scope_and_authority(self):
        e = self.env
        for obj, key, value in ((e.company, "company_id", 4), (e.state, "current_room", "other"),
                                (vars(e.user), "user_id", "other"), (vars(e.verified), "permissions", set()),
                                (vars(e.verified), "epoch", 0)):
            with patch.dict(obj, {key: value}), self.assertRaises(PermissionError):
                self.agg("rows")
        e.permissions.clear()
        with self.assertRaises(PermissionError):
            self.tools.describe("요약")

    def test_parent_cannot_expand(self):
        previous = self.where(("팀", "contains", ["A"]))
        with selected(self.df.iloc[:1], ROLES, "parent") as env:
            env.state["sims_export_tables"]["parent"] = self.df
            self.assertEqual(env.tools.describe("요약")["rows"], 1)
            for key in ("parent", previous["id"]):
                with self.assertRaises(ValueError):
                    env.tools.call("aggregate", dict(scope=key, metrics=["rows"]))

    def test_same_column_or_and_cross_column_and(self):
        combined = self.where(("명칭", "contains", ["봄"]), ("명칭", "contains", ["여름"]),
                              ("제품", "in", ["A2"]), ("제품", "in", ["1"]))
        self.assertEqual(combined["rows"], 2)
        self.assertEqual(self.agg("sum:수량", scope=combined["id"])["records"][0]["values"]["sum:수량"], 3)
        self.assertEqual(self.where(("명칭", "contains", ["눈"]), scope=combined["id"])["rows"], 0)

    def test_ledger_and_mixed_directions(self):
        df = self.df.assign(종류=["품목", "소계", "품목", "기간계"], 구분=["입금", "입금", "출금", "출금"])
        roles = dict(ROLES, dimensions=["종류", "구분"], row_filter=("종류", ("품목",)), split="구분")
        with selected(df, roles) as e:
            self.assertEqual(e.tools.describe("전체")["eligible_rows"], 2)
            args = dict(metrics=["sum:수량"], scope="selected")
            with self.assertRaises(ValueError):
                e.tools.call("aggregate", args)
            r = e.tools.call("aggregate", dict(args, group_by=["구분"]))
            self.assertEqual({x["group"]["구분"]: x["values"]["sum:수량"] for x in r["records"]},
                             {"입금": 4, "출금": 3})

    def test_master_and_point_balance_not_additive(self):
        for df in (self.df[["거래처", "명칭"]], self.df[["일자", "거래처", "잔액"]]):
            with selected(df, dict(codes=["거래처"], dimensions=["명칭"], date="일자")) as e:
                self.assertEqual(e.tools.call("aggregate", dict(scope="selected", metrics=["distinct:거래처"]))
                                 ["records"][0]["values"]["distinct:거래처"], 2)
                with self.assertRaises(ValueError):
                    e.tools.call("aggregate", dict(scope="selected", metrics=["sum:잔액"]))

    def test_invalid_receipts_and_denominators(self):
        for col, val in (("수량", 0), ("금액", None)):
            df = self.df.assign(**{col: pd.array([val]*4, dtype="Int64")})
            with selected(df, ROLES) as e:
                metric = "sum:" + col
                r = e.tools.call("aggregate", dict(scope="selected", metrics=[metric],
                                                   group_by=["팀"], rank_by=metric))
                with self.assertRaises(ValueError):
                    e.tools.call("leader_share", dict(rank_id=r["id"], metric=metric))

    def test_fail_closed_on_source_mismatch(self):
        e = self.env
        for change in (dict(table_key="different"), dict(full_source_verified=False),
                       dict(row_count_total=300), dict(analysis_roles={"amount": "잔액"})):
            with self.assertRaises(PermissionError):
                TableTools(e.item, dict(e.meta, **change))
        e.state["sims_export_tables"]["selected-key"] = self.df.copy()
        with self.assertRaises(PermissionError):
            self.agg("rows")

    def test_index_change_expires_filter_and_rank(self):
        for original, changed in (
            ([0, 1], [1, 0]),
            ([0, 1], [10, 20]),
            ([0, 1], [0.0, 1.0]),
            ([0, 1], pd.MultiIndex.from_tuples([(0, 0), (1, 0)])),
            ([1, "1"], ["1", 1]),
            ([3, 3], [3, 4]),
        ):
            df = pd.DataFrame({"팀": ["A", "B"], "금액": [100, 200]}, index=original)
            with self.subTest(index=changed), selected(df, ROLES) as env:
                call = env.tools.call
                before = df.copy(deep=True)
                filtered = call("filter", dict(scope="selected", conditions=[
                    dict(column="팀", op="contains", values=["A"])]))
                args = dict(scope=filtered["id"], metrics=["sum:금액"])
                rank = call("aggregate", dict(scope="selected", metrics=["sum:금액"],
                                              group_by=["팀"], rank_by="sum:금액"))
                self.assertEqual(call("aggregate", args)["records"][0]["values"]["sum:금액"], 100)
                pd.testing.assert_frame_equal(df, before)
                df.index = changed
                after = df.copy(deep=True)
                with self.assertRaisesRegex(PermissionError, "Expired result"):
                    call("aggregate", args)
                with self.assertRaisesRegex(PermissionError, "Expired result"):
                    call("leader_share", dict(rank_id=rank["id"], metric="sum:금액"))
                pd.testing.assert_frame_equal(df, after)

    def test_saved_mask_misalignment(self):
        before = self.df.copy(deep=True)
        key = self.where(("팀", "contains", ["A"]))["id"]
        self.tools._masks[key].index = self.df.index[::-1]
        with self.assertRaisesRegex(PermissionError, "Expired result"):
            self.agg("sum:수량", scope=key)
        with self.assertRaisesRegex(PermissionError, "Expired result"):
            self.where(("제품", "in", ["001"]), scope=key)
        pd.testing.assert_frame_equal(self.df, before)

    def test_expired(self):
        self.df.loc[0, "금액"] = 999
        with self.assertRaises(PermissionError):
            self.agg("rows")
        self.env.state["__sims_export_table_provenance_by_key"].clear()
        with self.assertRaises(PermissionError):
            self.tools.describe("요약")


if __name__ == "__main__":
    unittest.main(verbosity=2)
