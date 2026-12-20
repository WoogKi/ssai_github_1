"""DB-free: exercise the actual parsers, scoped resolvers and final predicates."""
from datetime import date
import unittest
from unittest.mock import patch

import pandas as pd
from streamlit.testing.v1 import AppTest

from app.services import (
    analytics_sales_trend_service as sales, erp_table_query_service as common,
    io_nlq, order_inbound_comparison_nlq as comparison, product_inventory_service as stock,
    product_supplier_scope_service as suppliers, rddbc110_service, rddbc120_service,
    rddbc210_service, rddbc220_service, vendor_balance as balance, vendor_balance_nlq as grammar,
)
from app.sims.nlq import nlq_codes, nlq_router, nlq_users, nlq_vendors
from app.ui.current_table_followups import generic
from tools import check_manufacturer_search_consistency as product
from tools.check_vendor_balance_l4_c import SCOPE


CATALOG = {"00001": "동제", "20002": "동제약품", "A0003": "한미", "40004": "한미동제", "50005": "무관"}


def matching(patterns):
    return {code for code, name in CATALOG.items() if any(p[1:-1] in name for p in patterns)}


class Search(unittest.TestCase):
    def setUp(self):
        for target in ("pyodbc.connect", "socket.socket.connect", "socket.create_connection"):
            self.enterContext(patch(target, side_effect=AssertionError("offline")))

    def test_inventory_candidate_union_and_final_in(self):
        self.enterContext(patch.object(io_nlq, "get_current_stock_location_name_map", return_value={}))

        def read(sql, args):
            self.assertIn("Rd04_Ven_Cd", sql)
            if len(args) > 1:
                self.assertIn(" LIKE ? OR ", sql)
            return pd.DataFrame([dict(Rd03_Ven_Cd=c, Rd03_Ven_Nm=CATALOG[c], is_manufacturer=1)
                                 for c in sorted(matching(args))])

        def run(term):
            q = "현재고 제약사 " + term
            p = io_nlq.resolve_io_nlq(q)["params"]
            self.assertEqual(p["product_ven_nm"], p["maker_nm"])
            with patch.object(suppliers, "query_to_df", side_effect=read) as query:
                result = io_nlq.resolve_current_stock_entity_condition(q, params=p)
            query.assert_called_once()
            self.assertEqual(result["status"], "resolved")
            binds, clauses = {}, []
            stock._apply_master_filters(clauses, binds, result["params"], "BuyCode")
            self.assertIn("Rd04_Ven_Cd IN (", " ".join(clauses))
            return set(binds.values())

        actual = run("동제, 한미")
        self.assertEqual(actual, run("동제") | run("한미"))
        self.assertEqual(actual, set(CATALOG) - {"50005"})

    def test_goods_panel_and_nlq_sql(self):
        case = product.ManufacturerSearch()
        case.setUp()
        self.addCleanup(case.doCleanups)
        at = AppTest.from_string(
            "from app.sims.views.goods import view_goods_list\nview_goods_list()"
        ).run(timeout=20)
        next(w for w in at.text_input if w.label == "제약사명 포함").set_value("동제, 한미")
        next(w for w in at.button if w.label == "조회").click().run(timeout=20)
        self.assertFalse(at.exception)
        count, listing = case.sql[-2:]
        self.assertEqual(count, listing)
        case.nlq("제품조회 제약사 동제, 한미")
        self.assertEqual(case.sql[-1], listing)
        sql, args = listing
        self.assertIn("LIKE ? OR v.Rd03_Ven_Nm LIKE ?", sql)
        self.assertEqual(args, ("0", "%동제%", "%한미%"))
        single = set()
        for name in ("동제", "한미"):
            case.nlq("제품조회 제약사 " + name)
            single.update(matching(case.sql[-1][1][1:]))
        self.assertEqual(single, matching(args[1:]))
        case.nlq("제품조회 제약사 동제 + 한미 제품명 예시 제약사코드 00001, A0003")
        self.assertIn("IN (?, ?)", case.sql[-1][0])
        self.assertTrue({"00001", "A0003", "%동제%", "%한미%", "%예시%"}.issubset(case.sql[-1][1]))

    def test_io_analytics_final_predicates(self):
        q = "제약사 동제, 한미 제약사코드 00001, A0003"
        for service in (rddbc110_service, rddbc120_service, rddbc210_service, rddbc220_service, sales):
            with self.subTest(service=service.__name__):
                text = q + (" 품목별 매출 예상" if service is sales else " 입고현황 202610")
                if service is sales:
                    p = nlq_router._cleanup_analytics_named_params(io_nlq.extract_params(text),
                                                                  text=text, action="품목별 매출 예상")
                    sql = sales._build_filters(p)
                else:
                    p = io_nlq.resolve_io_nlq(text)["params"]
                    sql = service._base_filters(p)
                self.assertIn("Rd04_Ven_Cd IN (", sql)
                self.assertIn("LIKE %(product_ven_nm_like_0)s OR ", sql)
                self.assertNotIn("{name_filter}", sql)
                self.assertEqual([p[f"product_ven_nm_like_{i}"] for i in range(2)], ["%동제%", "%한미%"])
                self.assertEqual([p[f"product_ven_cd_{i}"] for i in range(2)], ["00001", "A0003"])
                self.assertEqual(p["product_ven_cd"], "00001,A0003")

    def test_multiple_lists_and_literal_binds(self):
        for conditions in ("제품그룹명 새, 옛 제약사 A%_, B+C", "제약사 A%_, B+C 제품그룹명 새, 옛"):
            params = io_nlq.resolve_io_nlq("현재고 " + conditions)["params"]
            binds, clauses = {}, []
            stock._apply_master_filters(clauses, binds, params, "BuyCode")
            self.assertEqual(set(binds.values()), {"%새%", "%옛%", "%A[%][_]%", "%B+C%"})
            self.assertEqual(len(clauses), 2)
            self.assertTrue(all(c.startswith("(") and " OR " in c for c in clauses))

    def test_invalid_lists_never_fall_through(self):
        for condition in ("제약사코드 1234", "제약사 동제, 00001", "제약사코드 00001, 동제", "제약사 동제,,한미"):
            self.assertEqual(io_nlq.resolve_io_nlq("현재고 " + condition)["result_status"], "input_required")
        plan = comparison.parse_comparison("발주입고 비교 제약사 동제, 00001", today=date(2026, 12, 20))
        self.assertEqual(plan["result_status"], "input_required")

    def test_role_boundaries(self):
        q = "실재고월집계 조회 거래처그룹명 가, 나 제약사 동제, 한미"
        params = io_nlq.extract_params(q)
        self.assertEqual(params["ven_group_nm"], "가,나")
        self.assertNotIn("ven_nm", params)
        self.assertNotIn("product_group_nm", params)
        binds = dict(params)
        sql = rddbc210_service._base_filters(binds)
        self.assertIn("G.Rd01_Hnm LIKE %(ven_group_nm_like_0)s OR ", sql)
        self.assertEqual(binds["product_ven_nm_like_1"], "%한미%")
        self.assertEqual(binds["ven_group_nm_like_1"], "%나%")

    def test_registered_order_and_inventory_routes(self):
        for prefix in ("발주조회", "일반발주계산", "병원발주계산", "제품재고장", "제품정보 조회", "제품수불부"):
            q = nlq_router._append_lookup_verb_for_io(
                nlq_router._normalize_io_action_spacing(prefix + " 제약사 동제, 한미"))
            p = io_nlq.resolve_io_nlq(q)["params"]
            self.assertEqual(common.split_filter_values(p["maker_nm"]), ["동제", "한미"])

    def test_comparison_intersection_and_no_match(self):
        def candidates(value, *, mode, **kw):
            codes = value if isinstance(value, list) else matching(["%" + value + "%"])
            return [dict(code=k, name=CATALOG[k]) for k in codes]

        for label, field in (("제약사", "manufacturer_codes"), ("기본발주처", "order_vendor_codes")):
            for code, expected in (("00001, A0003", ["00001"]), ("50005", None)):
                q = f"발주입고 비교 {label} 동제 {label}코드 {code}"
                plan = comparison.parse_comparison(q, today=date(2026, 12, 20))
                with patch.object(common, "query_scope", return_value=SCOPE) as guard, \
                     patch.object(suppliers, "resolve_supplier_vendor_codes", side_effect=candidates):
                    hint = comparison.resolve_conditions(plan, SCOPE)
                self.assertEqual(guard.call_count, 4)
                self.assertEqual(bool(hint), expected is None)
                self.assertEqual(plan["params"].get(field), expected)

    def test_homonyms_and_separate_code(self):
        with patch.object(balance, "current_vendor_staff_options",
                          return_value={"00110": "가", "00111": "가", "00112": "가나다", "00113": "나"}):
            for prefix, want in (("", ["00110", "00111", "00112"]), ("담당자코드 00111 ", ["00111"])):
                plan = io_nlq.resolve_io_nlq("매출처 잔고내역서 " + prefix + "담당자 가")
                grammar.resolve_entities(plan, "sales", SCOPE)
                self.assertEqual(plan["params"]["filters"]["staff_codes"], want)
            plan = io_nlq.resolve_io_nlq("매출처 잔고내역서 담당자코드 00113 담당자 가")
            with self.assertRaises(ValueError):
                grammar.resolve_entities(plan, "sales", SCOPE)

    def test_master_labels(self):
        for extract, label in ((nlq_users._extract_user_name, "사용자명"),
                               (nlq_codes._extract_hnm_kw, "한글명"),
                               (nlq_vendors._extract_vendorname_keyword, "거래처명"),
                               (nlq_vendors._extract_salesman_keyword, "영업사원명")):
            self.assertEqual(extract(label + " 가나다, 라마바 조회"), "가나다,라마바")

    def test_current_table_full_or_and(self):
        frame = pd.DataFrame({"거래처명": ["기타"] * 300 + ["동제", "한미", "동제한미"],
                              "거래처코드": ["99999"] * 300 + ["00001", "A0003", "00004"]})
        with patch.object(suppliers, "query_to_df", side_effect=AssertionError("no source")):
            subset = frame[generic._text_predicate(frame["거래처명"], "동제, 한미", code=False)]
            self.assertEqual(subset.index.tolist(), [300, 301, 302])
            final = subset[generic._text_predicate(subset["거래처코드"], "00001,A0003", code=True)]
            self.assertEqual(final.index.tolist(), [300, 301])

    def test_calendar_edges(self):
        for reference, expected in ((date(2027, 1, 1), date(2026, 12, 1)),
                                    (date(2026, 3, 31), date(2026, 2, 28)),
                                    (date(2024, 3, 31), date(2024, 2, 29))):
            self.assertEqual(common.calendar_month_period(reference), (expected, reference))
        self.assertEqual(common.calendar_month_period(date(2026, 12, 31), forward=True)[1], date(2027, 1, 31))


if __name__ == "__main__":
    unittest.main(verbosity=2)
