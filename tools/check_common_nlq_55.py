"""DB-free regression: chat router -> real detail service -> bound SQL -> delivery."""
import logging
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services import analytics_sales_trend_service as sales
from app.services import product_supplier_scope_service as suppliers
from app.services import rddbc110_service as inbound, rddbc120_service as outbound
from app.sims.nlq import nlq_router as router
from app.ui import chat_middleware
from tools.io_nlq_fixture import io_session


LOG = logging.getLogger(__name__)
PRODUCTS = (
    ("00001", "00110", "동제"),
    ("00002", "A0011", "동제약품"),
    ("00003", "11002", "한국한미"),
    ("00004", "12003", "별도"),
)


def read_fixture(sql, params):
    names = [v.strip("%") for k, v in params.items() if k.startswith("product_ven_nm_like")]
    codes = [v for k, v in params.items() if k.startswith("product_ven_cd_")]
    if not codes and params.get("product_ven_cd"):
        codes = [params["product_ven_cd"]]
    return pd.DataFrame([
        {"제품코드": product} for product, code, name in PRODUCTS
        if (not names or any(term in name for term in names)) and (not codes or code in codes)
    ])


class Runtime(unittest.TestCase):
    def submit(self, question, action="입고명세 조회", *, blocked="", **login):
        with (
            io_session(**login) as session,
            patch.object(chat_middleware, "push_sims_result_to_chat", return_value={}) as push,
            patch.object(inbound, "get_rddbc110_result", wraps=inbound.get_rddbc110_result) as incoming,
            patch.object(outbound, "get_rddbc120_result", wraps=outbound.get_rddbc120_result) as outgoing,
            patch.object(inbound, "query_to_df", side_effect=read_fixture) as sql_in,
            patch.object(outbound, "query_to_df", side_effect=read_fixture) as sql_out,
            patch("app.sims.nlq.nlq_goods.search_goods_full") as goods,
            patch("app.services.product_inventory_service.get_product_inventory_result") as stock,
            patch("app.services.external_api_management.load_current_api_session") as central,
        ):
            self.assertTrue(router.try_handle_nlq(
                question, {"messages": []}, session.session_state, lambda: "fixture", lambda: 1, LOG))
        push.assert_called_once()
        payload = push.call_args.args[0]
        goods.assert_not_called()
        stock.assert_not_called()
        central.assert_not_called()
        if blocked:
            for source in (incoming, outgoing, sql_in, sql_out):
                source.assert_not_called()
            self.assertEqual(payload["meta"]["result_status"], blocked)
            return
        self.assertEqual(payload["action"], action)
        reads = sql_in if action == "입고명세 조회" else sql_out
        self.assertEqual((incoming.call_count, outgoing.call_count),
                         (1, 0) if reads is sql_in else (0, 1))
        self.assertTrue(reads.called)
        sql, bindings = reads.call_args_list[0].args
        for call in reads.call_args_list:
            for key, value in bindings.items():
                if "_like" in key or key.startswith("product_ven_cd_"):
                    self.assertIn(f"%({key})s", call.args[0])
                    self.assertEqual(call.args[1][key], value)
        return sql, bindings, {row["제품코드"] for row in payload.get("records", [])}

    def test_both_calendar_years_and_union(self):
        for year in (2025, 2026):
            prefix = f"{year}년 10월 입고현황 제약사 "
            union = self.submit(prefix + "동제")[2] | self.submit(prefix + "한미")[2]
            sql, params, rows = self.submit(prefix + "동제, 한미")
            self.assertEqual(rows, {"00001", "00002", "00003"})
            self.assertEqual(rows, union)
            self.assertEqual((params["date_from"], params["date_to"]), (f"{year}1001", f"{year}1031"))
            self.assertEqual(params["product_ven_nm"], "동제,한미")
            self.assertEqual([params[f"product_ven_nm_like_{i}"] for i in range(2)], ["%동제%", "%한미%"])
            self.assertIn("LIKE %(product_ven_nm_like_0)s OR Make_Ven.Rd03_Ven_Nm LIKE %(product_ven_nm_like_1)s", sql)
            self.assertNotIn("한미", sql)

    def test_aliases_separators_and_duplicates(self):
        for label, action in (("입고명세", "입고명세 조회"), ("출고현황", "출고명세 조회"),
                              ("출고명세", "출고명세 조회")):
            for names in ("동제,한미", "동제 + 한미", "동제, 한미, 동제"):
                self.assertEqual(self.submit(f"{label} 제약사 {names}", action)[2],
                                 {"00001", "00002", "00003"})

    def test_compound_fields(self):
        for condition in ("제약사 동제,한미 거래처 동제", "거래처 동제 제약사 동제, 한미"):
            _, p, _ = self.submit("입고현황 " + condition)
            self.assertEqual((p["ven_nm_like"], p["product_ven_nm_like_1"]), ("%동제%", "%한미%"))
        sql, p, _ = self.submit("입고명세 제약사 동제, 한미 거래처 서로, 가나")
        self.assertEqual((p["ven_nm_like_0"], p["ven_nm_like_1"]), ("%서로%", "%가나%"))
        self.assertIn("AND (Ven_Cd.Rd03_Ven_Nm LIKE", sql)
        self.assertIn("AND (Make_Ven.Rd03_Ven_Nm LIKE", sql)
        _, p, _ = self.submit("출고명세 실납처 가, 나", "출고명세 조회")
        self.assertEqual(p["real_ven_nm_like_1"], "%나%")

    def test_code_and_name(self):
        sql, p, rows = self.submit("입고현황 제약사 동제, 한미 제약사코드 00110, A0011")
        self.assertIn("AND Physic_Cd.Rd04_Ven_Cd IN (", sql)
        self.assertEqual((p["product_ven_cd_0"], p["product_ven_cd_1"]), ("00110", "A0011"))
        self.assertEqual(rows, {"00001", "00002"})
        self.assertFalse(self.submit("입고현황 제약사 한미 제약사코드 00110")[2])

    def test_literals(self):
        _, p, _ = self.submit("입고명세 제품명 A+B, 값%_")
        self.assertEqual((p["physic_nm_like_0"], p["physic_nm_like_1"]), ("%A+B%", "%값[%][_]%"))

    def test_invalid_or_unbound_never_calls_service(self):
        for q in (
            "제품조회 제약사 동제,,한미", "현재고 제약사코드 1234", "입고명세 제약사 동제,,한미",
            "입고현황 제약사 동제, 10001", "입고현황 제약사코드 00012,한미",
            "입고현황 제약사 동제, 한미, 10001", "입고현황 제약사 동제 + + 한미",
            "2026년 10월 발주입고 제약사 동제, 한미", "입고현황 제약사 동제, 한미 미지정코드 900",
            "입고현황 제약사 동제, 한미 출고현황", "입고현황 발주처 가, 나",
            "재고위치 00001,00002 제품코드 63431 매입조회", "매출분석 오가논",
        ):
            with self.subTest(question=q):
                self.submit(q, blocked="input_required")

    def test_scope(self):
        for login in ({"company": None}, {"permissions": ("EXPORT_EXCEL",)}):
            for action in ("입고현황", "출고명세"):
                self.submit(action + " 제약사 동제, 한미", blocked="permission_denied", **login)

    def test_supplier_codes(self):
        for mode in (suppliers.SCOPE_MANUFACTURER, suppliers.SCOPE_ORDER_VENDOR):
            rows = pd.DataFrame([{"vendor_code": code, "vendor_name": name} for _, code, name in PRODUCTS[:2]])
            with patch.object(suppliers, "query_to_df", return_value=rows) as read:
                result = suppliers.resolve_supplier_vendor_codes("00110, A0011", mode=mode)
                self.assertEqual([r["code"] for r in result], ["00110", "A0011"])
                self.assertIn(" IN (", read.call_args.args[0])
                self.assertEqual(read.call_args.args[1], ("00110", "A0011"))
                read.return_value = rows.head(1)
                self.assertFalse(suppliers.resolve_supplier_vendor_codes("00110, 99999", mode=mode))
                self.assertFalse(suppliers.resolve_supplier_vendor_codes("00110,,99999", mode=mode))
                self.assertEqual(read.call_count, 2)

    def test_analytics_detail_and_monthly(self):
        for spec in (None, sales._monthly_spec("monthly_real"), sales._monthly_spec("monthly_book")):
            p = {"product_class_list": ["01"], "product_class_nm": "가,나",
                 "product_di": "02", "product_di_nm": "다"}
            sql = sales._build_monthly_filters(p, spec) if spec else sales._build_filters(p)
            for key in ("product_class_nm_like_0", "product_class_nm_like_1", "product_di_nm_like"):
                self.assertIn(f"%({key})s", sql)
            self.assertIn("Rd04_Physic_Gu IN", sql)
            self.assertIn("Rd04_Physic_Di = %(product_di)s", sql)

    def test_analytics_explicit_pair_name(self):
        action = "품목별 매출 추세 분석"
        options = [{"code": "01", "name": "사례"}, {"code": "02", "name": "사례둘"}]
        with (
            io_session(),
            patch("app.sims.views.analytics_views._load_code_options", return_value=options),
            patch("app.services.ssai_analysis_profile_service.load_dashboard_profile", return_value={}),
        ):
            for cond in ("제품분류 0031:02 제품분류명 사례", "제품분류명 사례 제품분류 0031:02",
                         "제품분류 0031:02 제품분류명 무관", "제품분류명 사례"):
                text = f"{cond} {action}"
                result = router._apply_company_default_to_analytics_nlq(
                    router._build_analytics_params(text, action), text=text, action=action,
                    session_state={}, logger=LOG)
                if "무관" in cond:
                    self.assertIn("__analytics_filter_error", result)
                else:
                    self.assertEqual(result["dashboard_product_class_list"],
                                     ["0031:02"] if ":" in cond else ["0031:01", "0031:02"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
