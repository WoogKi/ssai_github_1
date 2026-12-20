"""DB-free checks across the actual product form, NLQ and SQL builders."""
import logging
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import pandas as pd
from streamlit.testing.v1 import AppTest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services import io_nlq, order_calculation_service, product_supplier_scope_service as suppliers
from app.services import rddbc040_service as goods, rddbc170_rddbc180_order_service as orders
from app.services.rddbc030_service import _scope_clause
from app.sims.nlq import nlq_goods, nlq_router
from app.sims.views import product_master_filters


class ManufacturerSearch(unittest.TestCase):
    def setUp(self):
        self.sql = []
        for guard in (
            patch.object(goods, "get_current_company_id", return_value=None),
            patch.object(goods, "read_df", side_effect=self.read),
            patch.object(product_master_filters, "product_code_name_options", return_value=["전체"]),
        ):
            guard.start()
            self.addCleanup(guard.stop)

    def read(self, sql, params):
        self.sql.append((" ".join(sql.rsplit("WHERE ", 1)[1].split("ORDER BY")[0].split()), tuple(params)))
        return pd.DataFrame()

    def nlq(self, text):
        with patch.object(nlq_goods, "_push_goods_text", return_value=True) as push:
            self.assertTrue(nlq_goods.try_handle_goods_nlq(
                text, room={}, session_state={}, make_ts=None, next_seq=None, logger=logging.getLogger("test"),
            ))
            return push.call_args.kwargs["params_out"]

    def test_panel_and_nlq_same_sql_and_condition(self):
        at = AppTest.from_string(
            "import streamlit as st\nfrom app.sims.views.goods import view_goods_list\n"
            "st.session_state['result'] = view_goods_list()"
        ).run()
        for value in ("10101", "21376", "00990", "일양약품", "일양"):
            with self.subTest(value=value):
                next(w for w in at.text_input if w.label == "제약사명 포함").set_value(value)
                next(w for w in at.button if w.label == "조회").click().run()
                self.assertFalse(at.exception)
                panel = at.session_state["result"]["params"]
                count, listing = self.sql[-2:]
                self.assertEqual(count, listing)
                nlq = self.nlq("제품조회 제조사 " + value)
                self.assertEqual(self.sql[-1], listing)
                where, args = listing
                label = "제약사코드" if value.isdigit() else "제약사명"
                self.assertEqual(panel[label], value)
                self.assertEqual(nlq[label], value)
                self.assertIn("a.Rd04_Use_Gu = ?", where)
                self.assertNotIn("18999", where)
                self.assertNotIn("Orven", where)
                if value.isdigit():
                    self.assertIn("a.Rd04_Ven_Cd = ?", where)
                    self.assertEqual(args, ("0", value))
                else:
                    self.assertIn("v.Rd03_Ven_Nm LIKE ?", where)
                    self.assertEqual(args, ("0", f"%{value}%"))

    def test_label_ownership(self):
        self.nlq("제품조회 일양약품")
        self.assertNotIn("Rd03_Ven_Nm", self.sql[-1][0])
        self.nlq("제품조회 제약사코드 00990 제품코드 01234")
        self.assertEqual(self.sql[-1][1], ("0", "01234", "00990"))
        self.nlq("제품조회 제조사 21376 발주처 예시")
        self.assertIn("ov.Rd03_Ven_Nm", self.sql[-1][0])
        self.assertIn("a.Rd04_Ven_Cd = ?", self.sql[-1][0])

    def test_io_and_orders(self):
        for action in ("입고현황", "출고현황", "현재고", "제품재고장", "제품정보 조회", "발주계산",
                       "병원발주계산", "발주조회", "입고예정조회", "최종 계약단가 조회", "최종 매입단가 조회"):
            for term in ("제조사 00990", "제약사코드 00990"):
                with self.subTest(action=action, term=term):
                    params = io_nlq.resolve_io_nlq(action + " " + term)["params"]
                    self.assertEqual(params.get("maker_cd"), "00990")
                    for key in ("physic_cd", "maker_nm", "product_ven_nm", "_hospital_nlq_error"):
                        self.assertFalse(params.get(key), key)
                    if action in ("발주조회", "입고예정조회"):
                        params.update(date_from="20261201", date_to="20261218",
                                      _expected_inbound_order_range=("20261215", "20261218"))
                        clauses, binds = orders._filters(params, mode="order" if action == "발주조회" else "expected")
                        self.assertIn("P.Rd04_Ven_Cd = ?", clauses)
                        self.assertEqual(binds.count("00990"), 1)
        text = "제약사 21376 품목별 매출 예상"
        parsed = nlq_router._cleanup_analytics_named_params(
            io_nlq.extract_params(text), text=text, action="품목별 매출 예상"
        )
        self.assertEqual(parsed["product_ven_cd"], "21376")
        self.assertFalse(parsed.get("product_ven_nm"))

    def test_distinct_roles_and_dashboard(self):
        with patch.object(order_calculation_service, "query_to_df") as read:
            order_calculation_service._master({"maker_cd": "21376", "order_vendor_cd": "00990"})
            sql, args = read.call_args.args
            self.assertEqual(sql.count("P.Rd04_Ven_Cd = ?"), 1)
            self.assertIn("LTRIM(RTRIM(P.Rd04_Orven_Cd)) = ?", sql)
            self.assertEqual(args, ("21376", "00990"))
        for text in ("제약사명 일양", "제조사명 일양"):
            conditions, residual = nlq_router._extract_dashboard_nlq_conditions(text)
            self.assertEqual(list(conditions.values()), ["일양"])
            self.assertEqual(residual, "")
        rows = pd.DataFrame([("21376", "겸업", 1)],
                            columns=["Rd03_Ven_Cd", "Rd03_Ven_Nm", "is_manufacturer"])
        with patch.object(suppliers, "query_to_df", return_value=rows):
            maker = suppliers.resolve_common_vendor_candidates("겸업")[0]
            self.assertEqual(maker["entity_role"], "manufacturer")
            self.assertTrue(suppliers.is_purchase_vendor_code(maker["entity_code"]))

    def test_unlinked_code_never_falls_back_to_name(self):
        with patch.object(suppliers, "query_to_df", return_value=pd.DataFrame()) as query:
            self.assertEqual(suppliers.resolve_supplier_vendor_codes("21376", mode="manufacturer"), [])
            query.assert_called_once()
            self.assertNotIn("LIKE", query.call_args.args[0])
            self.assertEqual(suppliers.lookup_manufacturer_candidates("00990", limit=30), [])
            self.assertEqual(query.call_args.args[1], (30, "00990"))
        self.assertTrue(suppliers.is_purchase_vendor_code("21376"))
        self.assertIn("3ZZZZ", _scope_clause("purchase"))
        self.assertEqual(io_nlq.resolve_io_nlq("입고현황 거래처 일양 202610")["params"]["ven_nm"], "일양")

    def test_cache_separates_company_and_refuses_denied_read(self):
        def source(*args):
            if company.return_value == 903:
                raise PermissionError
            return pd.DataFrame({"company": [company.return_value]})

        with patch.object(goods, "get_current_company_id", return_value=901) as company, \
             patch.object(goods, "read_df", side_effect=source) as read:
            def lookup():
                return goods.search_goods_full(maker_cd="00990", with_count=False)
            self.assertEqual(lookup().iloc[0, 0], 901)
            self.assertEqual(lookup().iloc[0, 0], 901)
            company.return_value = 902
            self.assertEqual(lookup().iloc[0, 0], 902)
            company.return_value = 903
            with self.assertRaises(PermissionError):
                lookup()
            self.assertEqual(read.call_count, 3)


if __name__ == "__main__":
    unittest.main()
