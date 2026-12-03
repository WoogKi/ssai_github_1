"""DB-free screen contracts for balance filters, period switching and staff scope."""

import sys
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import pandas as pd
from streamlit.testing.v1 import AppTest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import vendor_balance as balance
from app.sims.views import vendor_balance_views as view
from tools.check_vendor_balance_l4_c import row


def widget(items, label):
    return next(item for item in items if item.label == label)


def screen(side="sales"):
    import streamlit as st
    from app.sims.views import vendor_balance_views as balance_view

    st.session_state.setdefault("current_room", "room")
    st.session_state["result"] = (balance_view.view_sales() if side == "sales"
                                  else balance_view.view_purchase())


class BalanceScreenContracts(unittest.TestCase):
    def setUp(self):
        self.scope = {"company_id": 3, "user_id": "tester", "epoch": "test"}
        patches = (patch.object(balance.common, "query_scope", return_value=self.scope),
                   patch.object(view, "_code_options", side_effect=lambda group, scope:
                                {"G": "그룹"} if group == "0019" else {"K": "종류"}),
                   patch.object(view, "_staff_options", return_value={"001": "현재 담당자"}))
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def test_single_vendor_then_reset_restores_full_source(self):
        source = pd.DataFrame([row("00001", 100, 90), row("00002", 200, 180)], dtype=object)

        def load(side, raw, **kwargs):
            filters = balance.normalize(side, raw)["filters"]
            selected = source.loc[source["거래처코드"].eq(filters["vendor_cd"])] if "vendor_cd" in filters else source
            return selected.copy(), {"vendor_count": len(selected), "physical_reads": 1}

        with patch.object(balance, "load", side_effect=load) as read:
            at = AppTest.from_function(screen).run()
            widget(at.text_input, "거래처코드").set_value("00001").run()
            self.assertEqual(read.call_count, 0)
            widget(at.button, "조회").click().run()
            self.assertEqual(at.session_state["result"]["meta"]["row_count_total"], 1)
            widget(at.button, "조회조건 초기화").click().run()
            self.assertEqual(read.call_count, 1)
            self.assertEqual(widget(at.text_input, "거래처코드").value, "")
            widget(at.button, "조회").click().run()
            self.assertEqual(at.session_state["result"]["meta"]["row_count_total"], 2)
            self.assertEqual(balance.normalize("sales", read.call_args.args[1])["filters"], {})

    def test_period_switch_is_immediate_and_keeps_each_period(self):
        source = pd.DataFrame([row("00001", 100, 90)], dtype=object)
        with patch.object(balance, "load", return_value=(source, {"vendor_count": 1})) as read:
            at = AppTest.from_function(screen).run()
            widget(at.date_input, "From 일자").set_value(date(2026, 10, 9)).run()
            widget(at.radio, "조회기간 기준").set_value("월 기준").run()
            self.assertEqual(read.call_count, 0)
            self.assertEqual({item.label for item in at.text_input if "년월" in item.label},
                             {"From 년월", "To 년월"})
            widget(at.text_input, "From 년월").set_value("202610").run()
            widget(at.radio, "조회기간 기준").set_value("일자 기준").run()
            self.assertEqual(widget(at.date_input, "From 일자").value, date(2026, 10, 9))
            widget(at.radio, "조회기간 기준").set_value("월 기준").run()
            self.assertEqual(widget(at.text_input, "From 년월").value, "202610")
            widget(at.text_input, "To 년월").set_value("202610").run()
            widget(at.button, "조회").click().run()
            self.assertEqual(read.call_count, 1)
            params = balance.normalize("sales", read.call_args.args[1])
            self.assertEqual((params["date_from"], params["date_to"]),
                             ("20261001", "20261031"))

    def test_current_staff_query_uses_vendor_assignment_and_company(self):
        rows = pd.DataFrame([{"staff": "001", "staff_name": "현재 담당자"},
                             {"staff": "002", "staff_name": None}])
        with patch.object(balance.common, "execute_bound_select", return_value=rows) as read:
            options = balance.current_vendor_staff_options("sales", expected_scope=self.scope)
        self.assertEqual(options, {"001": "현재 담당자", "002": "명칭 미확인"})
        sql, binds = read.call_args.args
        self.assertIn("V.Rd03_Sales_Man", sql)
        self.assertIn("U.Rd06_User_Cd = V.Rd03_Sales_Man", sql)
        self.assertIn("BETWEEN '50000' AND '9ZZZZ'", sql)
        self.assertEqual(binds, ())
        self.assertEqual(read.call_args.kwargs["company_id"], 3)

    def test_multiple_staff_and_clear_restore_all(self):
        source = pd.DataFrame([row("00001", 100, 90), row("00002", 200, 180)], dtype=object)
        with (patch.object(view, "_staff_options", return_value={"001": "현재 담당자", "002": "다른 담당자"}),
              patch.object(balance, "load", return_value=(source, {"vendor_count": 2})) as read):
            at = AppTest.from_function(screen, kwargs={"side": "purchase"}).run()
            widget(at.multiselect, "현재 담당자").set_value(["001", "002"]).run()
            widget(at.button, "조회").click().run()
            self.assertEqual(balance.normalize("purchase", read.call_args.args[1])["filters"]["staff_codes"],
                             ("001", "002"))
            widget(at.multiselect, "현재 담당자").set_value([]).run()
            widget(at.button, "조회").click().run()
            self.assertNotIn("staff_codes", balance.normalize("purchase", read.call_args.args[1])["filters"])

    def test_company_switch_does_not_reuse_staff_selection_or_source(self):
        def scoped(permission, *, expected=None, **kwargs):
            import streamlit as st

            scope = {"company_id": st.session_state.get("company_id", 3),
                     "user_id": "tester", "epoch": "test"}
            if expected is not None and expected != scope:
                raise PermissionError("company changed")
            return scope

        source = pd.DataFrame([row("00001", 100, 90)], dtype=object)
        with (patch.object(balance.common, "query_scope", side_effect=scoped),
              patch.object(view, "_staff_options", side_effect=lambda side, company_id, *_:
                           {"001": "회사3 담당자"} if company_id == 3 else {"900": "회사1 담당자"}),
              patch.object(balance, "load", return_value=(source, {"vendor_count": 1})) as read):
            at = AppTest.from_function(screen).run()
            widget(at.multiselect, "현재 담당자").set_value(["001"]).run()
            widget(at.button, "조회").click().run()
            self.assertEqual(read.call_count, 1)
            at.session_state["company_id"] = 1
            at.run()
            self.assertEqual(widget(at.multiselect, "현재 담당자").value, [])
            self.assertEqual(len(widget(at.multiselect, "현재 담당자").options), 1)
            self.assertTrue(widget(at.multiselect, "현재 담당자").options[0].endswith("(900)"))
            widget(at.button, "표시 적용").click().run()
            self.assertEqual(read.call_count, 1)
            widget(at.button, "조회").click().run()
            self.assertEqual(read.call_count, 2)
            self.assertNotIn("staff_codes", balance.normalize("sales", read.call_args.args[1])["filters"])


if __name__ == "__main__":
    unittest.main()
