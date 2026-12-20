"""Offline parity, current-table membership, and reference ownership checks."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

from app.services import vendor_balance as balance, vendor_balance_nlq as grammar
from app.services import vendor_turnover_report as turnover
from app.services.erp_table_nlq import resolve_registered_erp_table_nlq
from app.ui import chat_middleware as chat
from app.ui.current_table_followups import generic
from tools import check_operation_stabilization_52 as prior
from tools.check_vendor_balance_l4_c import SCOPE, row


class Conditions(unittest.TestCase):
    def test_classification_codes_never_fall_back_to_names(self):
        from app.services import order_inbound_comparison_nlq as comparison

        catalog = {"0013": {"01": "가", "02": "가A", "03": "잘못"}}
        with patch.object(comparison.comparison, "classification_options", return_value=catalog):
            for label, expected in (("제품그룹명 가", ["01", "02"]), ("제품그룹코드 02", ["02"]),
                                    ("제품그룹코드 잘못", None)):
                plan = comparison.parse_comparison("발주입고 비교 "+label, today=prior.TODAY)
                hint = comparison.resolve_conditions(plan, SCOPE)
                self.assertEqual(bool(hint), expected is None)
                self.assertEqual(plan["params"].get("groups"), expected)

    def plan(self, text):
        return resolve_registered_erp_table_nlq(text, today=prior.TODAY)

    def test_role_and_panel(self):
        for role, code, side in (("매출처", "53831", "sales"), ("매입처", "20240", "purchase")):
            for title, module in (("회전일", turnover), ("잔고내역서", balance)):
                for label in ("", role + "코드 ", "거래처코드 "):
                    plan = self.plan(f"{role} {label}{code} {title} 조회")
                    self.assertEqual(plan["lookups"], {})
                    actual = module.normalize(side, plan["params"], today=prior.TODAY)
                    panel = module.normalize(side, dict(filters=dict(vendor_cd=code)), today=prior.TODAY)
                    self.assertEqual(actual, panel)
                    sql, values = balance.vendor_select(side, actual, 100)
                    self.assertIn("Rd03_Ven_Cd)) = ?", sql)
                    self.assertIn(code, values)
                    self.assertNotIn("%"+code+"%", values)

    def test_multi_or_and(self):
        plan = self.plan("매출 거래처 매출처코드 00001, A0100 + 00001 거래처명 가, 나 잔고내역서")
        p = balance.normalize("sales", plan["params"], today=prior.TODAY)
        self.assertEqual(p["filters"], {"vendor_codes": ("00001", "A0100"), "vendor_names": ("가", "나")})
        panel = balance.normalize("sales", {"filters": dict(vendor_cd="00001 A0100", vendor_name="가 + 나")},
                                  today=prior.TODAY)
        sql, args = balance.vendor_select("sales", p, 100)
        self.assertEqual((sql, args), balance.vendor_select("sales", panel, 100))
        self.assertIn("IN (?,?)", sql)
        self.assertIn("LIKE ? OR V.Rd03_Ven_Nm LIKE ?", sql)
        self.assertEqual(args[:4], ("00001", "A0100", "%가%", "%나%"))

    def test_invalid_does_not_fall_back(self):
        for token in ("123", "00001,,00002", "00001,한글", "00001 +", "20261201", "00_01"):
            self.assertEqual(self.plan("매출처 거래처코드 "+token+" 회전일 조회")["result_status"],
                             "input_required", token)
        self.assertEqual(self.plan("매입처 12약국 회전일")["lookups"], {"entity": ["12약국"]})
        self.assertEqual(self.plan("매출처 202611 잔고내역서")["params"]["date_from"], "20261101")
        self.assertEqual(self.plan("매입처 10000 이상 잔고")["display"]["where"], [("기말장부잔고", "이상", 10000)])
        self.assertEqual(self.plan('매입처 거래처명 "서울 약국" 회전일')["params"]["filters"],
                         {"vendor_name": "서울 약국"})

    def test_staff_and_catalog_partial(self):
        plan = self.plan("매출처 담당자 가, 나 거래처그룹명 새, 새봄 거래처종류명 약 잔고내역서")
        with patch.object(balance, "current_vendor_staff_options", return_value={"01":"가", "02":"가나", "03":"나"}), \
             patch.object(balance, "balance_code_options", side_effect=lambda code, scope:
                          {"1":"새", "2":"새봄"} if code=="0019" else {"3":"약", "4":"약국"}):
            grammar.resolve_entities(plan, "sales", SCOPE)
        self.assertEqual(plan["params"]["filters"], dict(staff_codes=["01","02","03"],
                         vendor_group=["1","2"], vendor_kind=["3","4"]))


class Current(unittest.TestCase):
    def test_generic_codes_and_names(self):
        df = pd.DataFrame({"제품코드":["00001", "000010", "A0002"], "제품명":["가", "가A", "나+B"]})
        for field, text, expected in (("제품코드", "00001, A0002", [0,2]), ("제품코드", "00001", [0]),
                                      ("제품명","가, 나+B",[0,1,2]), ("제품명","가",[0,1])):
            col, value = generic._find_common_column_filter(df, "현재표 "+field+" "+text+" 상세조회", literal=True)
            self.assertEqual(col, field)
            mask = generic._text_predicate(df[col], value, code=col.endswith("코드"))
            self.assertEqual(df.index[mask].tolist(), expected)
            part, rest, applied = generic._apply_role_predicates(df, field+" "+text,
                    {"codes":["제품코드"], "amount":"금액", "date":None}, {"제품명":"제품명"})
            self.assertTrue(applied)
            self.assertFalse(rest.strip())
            self.assertEqual(part.index.tolist(), expected)

    def test_visible_subset_and_null_group(self):
        base = prior.CurrentBalance()
        base.setUp()
        self.addCleanup(base.doCleanups)
        base.frame.loc[[302,304],"거래처명"] = ["가", "가상"]
        base.frame.loc[[302,304],"담당자코드"] = [None, ""]
        result = base.source("sales")
        subset = base.dispatch(result, "거래처코드 00302,00304 거래처명 가")
        self.assertEqual(subset["df"]["거래처코드"].tolist(), ["00302", "00304"])
        detail = subset["extra_meta"]["_balance_detail_source"]
        detail["meta"]["balance_period"] = base.params
        group = base.dispatch(detail, "담당자별 집계")["df"]
        self.assertEqual(group["집계값"].tolist(), ["미등록"])
        self.assertEqual(group["거래처수"].tolist(), [2])
        self.assertEqual(group["이월장부잔고"].tolist(), [602])

    def test_history_direct_parent_and_user_choice(self):
        case = prior.ChatSubmission()
        case.setUp()
        self.addCleanup(case.doCleanups)
        rt = case.rt
        src = pd.DataFrame([row(f"{i:05}", i, i) for i in range(305)], dtype=object)
        src["거래처구분"] = "purchase"
        cards = []
        with patch.object(balance, "load", return_value=(src, {})) as read:
            for text in ("11월 매입처 잔고내역서", "현재표 이월장부잔고 top 10", "현재표 이월장부잔고 하위 2건"):
                rt.submit(text)
                cards.append(rt.h.room["messages"][-1])
        read.assert_called_once()
        def visible():
            return [chat._should_full_render_sims_table(c,c["meta"]) for c in cards]
        self.assertEqual(visible(), [False,True,True])
        parent = cards[1]
        chat._set_old_sims_table_force_rendered(parent,parent["meta"],enabled=False)
        self.assertEqual(visible(), [False,False,True])
        chat._set_old_sims_table_force_rendered(parent,parent["meta"],enabled=True)
        self.assertEqual(visible(), [False,True,True])

    def test_owner_mismatch(self):
        owner = dict(user_id="42", company_id="8", room_id="room")
        state = dict(current_room="room", __sims_current_table_source_key="old",
                     __sims_last_table_key="new", __sims_latest_followup_table_key="new",
                     __sims_export_table_provenance_by_key={"old":owner, "new":dict(owner, source_table_key="old")})
        with patch.object(chat, "st", SimpleNamespace(session_state=state)), \
             patch.object(chat, "_chat_runtime_log_context", return_value=owner) as runtime:
            self.assertTrue(chat._is_current_balance_reference({}, {"table_key":"old"}))
            for field in owner:
                runtime.return_value = {**owner, field:"other"}
                self.assertFalse(chat._is_current_balance_reference({}, {"table_key":"old"}))
                self.assertFalse(chat._should_full_render_sims_table({}, {"table_key":"old"}))


if __name__ == "__main__":
    unittest.main(verbosity=2)
