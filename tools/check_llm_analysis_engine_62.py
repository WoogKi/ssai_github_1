"""DB-free contract tests for the opt-in stage 3 controller."""
from copy import deepcopy
import json
from pathlib import Path
import sys
from types import SimpleNamespace as Obj
import unittest
from unittest.mock import patch

import pyodbc

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.check_llm_common_tools_61 import ROLES, fixture, selected
from app.ui.current_table_followups.analysis_engine import Limits, analyze


def call(key, name="aggregate", **params):
    return Obj(type="function", id=key, function=Obj(name=name, arguments=json.dumps(params)))


def response(*calls, text="", finish=None):
    message = Obj(content=text, tool_calls=calls)
    return Obj(model="test", choices=[Obj(message=message, finish_reason=finish or (
        "tool_calls" if calls else "stop"))])


def total(key):
    return call(key, metrics=["rows", "sum:수량"], scope="selected")


def rank(key):
    return call(key, group_by=["팀"], rank_by="sum:수량", metrics=["sum:수량"], scope="selected")


class Script:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.sent = []
        self.chat = Obj(completions=self)

    def with_options(self, **options):
        assert options["max_retries"] == 0 and options["timeout"] > 0
        return self

    def create(self, **payload):
        self.sent.append(deepcopy(payload))
        step = next(self.replies)
        if isinstance(step, Exception):
            raise step
        return step(payload["messages"]) if callable(step) else step


class EngineTest(unittest.TestCase):
    def setUp(self):
        self.block = self.enterContext(patch.object(pyodbc, "connect", side_effect=AssertionError("offline")))
        self.frame = fixture()
        self.env = self.enterContext(selected(self.frame, ROLES))
        self.done = response(text="분석 결과")

    def tearDown(self):
        self.block.assert_not_called()

    def ask(self, *script, **limits):
        self.client = Script(script)
        return analyze(self.env.item, self.env.meta, "수량 분석", client=self.client,
                       model="test", limits=Limits(**limits))

    def test_parallel_then_dependent(self):
        def share(msg):
            return response(call("s", "leader_share", rank_id=json.loads(msg[-1]["content"])["id"],
                                 metric="sum:수량"))
        result = self.ask(response(total("a"), rank("b")), share, self.done)
        self.assertEqual(result["status"], "complete")
        src = json.loads(self.client.sent[0]["messages"][1]["content"])
        self.assertEqual((src["rows"], src["title"], src["conditions"]), (4, "합성 실적", "합성 선택 범위"))
        self.assertNotIn("전화번호", src["columns"])
        self.assertEqual(src["columns"]["수량"]["unit"], "개")
        returned = [m for m in self.client.sent[-1]["messages"] if m["role"] == "tool"]
        self.assertEqual([m["tool_call_id"] for m in returned], ["a", "b", "s"])
        facts = list(result["evidence"].values())
        self.assertEqual(facts[0]["result"]["records"][0]["values"], {"rows": 4, "sum:수량": 10})
        self.assertEqual([x["percent"] for x in facts[2]["result"]["leaders"]], ["50.00"]*2)
        self.assertEqual(facts[2]["parent"], json.loads(returned[1]["content"])["id"])

    def test_filtered_and_full(self):
        def next_step(msg):
            return response(call("sub", scope=json.loads(msg[-1]["content"])["id"], metrics=["sum:금액"]),
                            call("full", scope="selected", metrics=["sum:금액"]))
        pred = call("f", "filter", scope="selected", conditions=[dict(column="팀", op="contains", values=["A"])])
        result = self.ask(response(pred), next_step, self.done)
        self.assertEqual([f["result"]["rows"] for f in result["evidence"].values()], [2, 2, 4])
        self.assertEqual([f["result"]["records"][0]["values"]["sum:금액"]
                          for f in list(result["evidence"].values())[1:]], [-2, 8])

    def test_reuse(self):
        result = self.ask(response(total("a")), response(total("b")), self.done)
        self.assertEqual((result["stats"]["reused"], len(result["evidence"])), (1, 1))
        self.assertEqual(result["events"][0]["receipt"], result["events"][1]["receipt"])

    def test_no_progress(self):
        result = self.ask(*(response(total(k)) for k in "abc"))
        self.assertEqual((result["status"], result["cause"], result["reason"]), ("partial", "limit", "no_progress"))

    def test_illegal_and_repair(self):
        for bad in (call("i", "erp_query"), call("i", "python"), call("i", "sql"),
                    call("i", scope="another", metrics=["rows"]), call("i", scope="selected", metrics=["sum:원가"]),
                    call("i", scope="selected", metrics=["sum:전화번호"]), call("i", scope="selected", user_id=3),
                    call("i", "leader_share", metric="rows", rank_id="missing")):
            r = self.ask(response(bad), response(total("ok")), self.done)
            self.assertEqual((r["status"], r["stats"]["rejected"], len(r["evidence"])), ("complete", 1, 1))

    def test_early_target(self):
        pred = call("f", "filter", scope="selected", conditions=[dict(column="팀", op="contains", values=["A"])])
        r = self.ask(response(rank("b"), pred), self.done)
        self.assertEqual((r["status"], r["stats"]["rejected"]), ("partial", 1))

    def test_repeated_errors(self):
        r = self.ask(response(call("1", "sql")), response(call("2", "sql")))
        self.assertEqual((r["status"], r["reason"]), ("tool_error", "repeated_error"))

    def test_protocol(self):
        for invalid in (response(finish="length", text="1"), response(), response(text="분석 중..."),
                        response(total("a"), total("a")), response(total("b"), finish="length")):
            self.assertEqual(self.ask(invalid)["status"], "model_error")
        bad = total("e")
        bad.function.arguments = '{"scope":"selected","scope":"x"}'
        self.assertEqual(self.ask(response(bad), self.done)["status"], "tool_error")

    def test_missing(self):
        self.assertEqual(self.ask(response(text="자료 부족: 원가 필요"))["status"], "insufficient")
        guess = response(text="추정 합계 123")
        r = self.ask(guess, guess)
        self.assertEqual((r["status"], r["answer"], r["stats"]["requests"]), ("insufficient", "", 2))

    def test_once_only_correction_without_copying_guess(self):
        r = self.ask(response(text="unsupported guess"), response(total("fix")), self.done)
        self.assertEqual((r["status"], r["stats"]["requests"], r["stats"]["retries"]), ("complete", 3, 0))
        self.assertNotIn("unsupported guess", str(self.client.sent[-1]))

    def test_limits(self):
        for limit, reason in ((dict(context=128), "context"), (dict(requests=0), "requests"),
                              (dict(seconds=0), "deadline"), (dict(calls=0), "tool_calls")):
            r = self.ask(response(total("a")), **limit)
            self.assertEqual((r["status"], r["reason"]), ("limit", reason))
        r = self.ask(response(total("a")), requests=1)
        self.assertEqual((r["status"], r["cause"], len(r["evidence"])), ("partial", "limit", 1))

    def test_model_failure(self):
        exc = RuntimeError("never echo")
        exc.llm_error_code = "timeout"
        r = self.ask(response(total("a")), exc)
        self.assertEqual((r["status"], r["cause"], r["reason"]), ("partial", "model_error", "timeout"))
        self.assertNotIn("never echo", str(r))
        with patch("app.ui.current_table_followups.analysis_engine.sleep"):
            r = self.ask(exc, response(total("a")), self.done, retries=9)
            self.assertEqual((r["status"], r["stats"]["retries"]), ("complete", 1))
            self.assertEqual(self.ask(exc, exc, retries=9)["stats"]["requests"], 2)

    def test_revoked(self):
        def revoke(_):
            self.env.verified.permissions.clear()
            return response(total("b"))
        r = self.ask(response(total("a")), revoke)
        self.assertEqual((r["status"], r["events"], r["evidence"], r["answer"]), ("access_lost", [], {}, ""))

    def test_source_version(self):
        def change(_):
            self.frame.index = self.frame.index[::-1]
            return self.done
        r = self.ask(response(total("a")), change)
        self.assertEqual((r["status"], r["evidence"], r["answer"]), ("access_lost", {}, ""))

    def test_bounded_but_verified(self):
        with patch.dict(self.env.meta, full_source_bounded=True, full_source_truncated=False,
                        full_source_limit_rows=100000, full_source_limit_hit=False):
            self.assertEqual(self.ask(response(total("a")), self.done)["status"], "complete")
        with patch.dict(self.env.meta, full_source_bounded=True, full_source_truncated="unverified",
                        full_source_limit_rows=4, full_source_limit_hit=True):
            self.assertEqual(self.ask()["reason"], "incomplete_source")
            self.assertFalse(self.client.sent)

    def test_budget_includes_tool_history(self):
        first = self.ask(response(total("a")), requests=1)
        budget = first["stats"]["request_bytes"] + 64 * 5 + 1200
        r = self.ask(response(total("a")), self.done, context=budget)
        self.assertEqual((r["status"], r["reason"], len(self.client.sent)), ("partial", "context", 1))

    def test_boundaries(self):
        for key in ("limit_hit", "full_source_bounded", "source_limit_hit", "full_source_limit_hit"):
            with patch.dict(self.env.meta, {key: True}):
                self.assertEqual(self.ask()["status"], "insufficient")
                self.assertFalse(self.client.sent)
        for key, value in (("current_room", "other"), ("__sims_export_table_provenance_by_key", {})):
            with patch.dict(self.env.state, {key: value}):
                self.assertEqual(self.ask()["status"], "access_lost")
                self.assertFalse(self.client.sent)


if __name__ == "__main__":
    unittest.main(verbosity=2)
