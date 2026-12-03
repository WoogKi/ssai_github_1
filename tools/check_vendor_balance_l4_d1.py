"""User-flow regressions for pending picks and effective vendor scope."""
from datetime import date
from unittest import TestCase
from unittest.mock import patch

from app.services import vendor_balance as balance, vendor_balance_nlq as nlq
from tools import check_vendor_balance_l4_d as fixtures
from tools.check_vendor_balance_l4_d import SCOPE


class BalanceD1(TestCase):
    def test_chat_filtered_source_is_effective_not_initial(self):
        from tools.check_payment_source_nlq import SourceQuery
        harness = SourceQuery()
        harness.setUp()
        self.addCleanup(harness.doCleanups)
        fixture = fixtures.BalanceNLQ()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        with patch.object(balance, "load", return_value=(fixture.frame, {})):
            harness.submit("10월 장부잔고가 400원 이상인 매출처")
        key = harness.state["__sims_current_table_source_key"]
        self.assertEqual(len(harness.state["__sims_export_tables_by_key"][key]),15)
        self.assertIn(305,[len(df) for df in harness.state["__sims_export_tables_by_key"].values()])

    def test_pending_period_then_number_and_revisions(self):
        from tools.check_payment_source_nlq import SourceQuery, vendor_rows
        from tools.check_vendor_balance_l4_c import row
        import pandas as pd
        harness = SourceQuery()
        harness.setUp()
        self.addCleanup(harness.doCleanups)
        with (patch.object(balance, "load", return_value=(pd.DataFrame([row("53831", 10, 10)], dtype=object), {})) as read,
              patch.object(balance, "balance_code_options", return_value={}),
              patch.object(balance.common, "scoped_vendor_options", return_value=vendor_rows(
                  ("53831", "대자인병원"), ("53854", "표본")))):
            harness.submit("10월 대자인병원 매출처 잔고내역서")
            harness.submit("11월 1일부터 3일 까지로 해줘")
            # D3: LIKE result is immediate; no candidate number is required.
            self.assertEqual(read.call_count, 2)
            self.assertEqual(read.call_args.args[1]["date_from"], "20261101")
            self.assertEqual(read.call_args.args[1]["date_to"], "20261103")
            harness.submit("다시 10월로 해줘")
            self.assertEqual(read.call_args.args[1]["date_from"], "20261001")
            self.assertEqual(read.call_args.args[1]["filters"]["vendor_name"], "대자인병원")

    def test_all_display_aliases(self):
        for dimension in ("담당자", "거래처종류", "거래처그룹", "거래처구분", "거래처"):
            for suffix in ("", "명", "별", "별로"):
                phrase = f"현재표 {dimension}{suffix} 집계"
                with self.subTest(phrase=phrase):
                    self.assertEqual(nlq.display_request(phrase)["dimension"], dimension+"별")
        for phrase in ("현재표 잔고 많은 순서", "잔고 많은 순서로 보여줘", "전체 상세로 보여줘"):
            self.assertIsNotNone(nlq.display_request(phrase))

    def test_kind_and_staff_preserve_other_conditions(self):
        old = {"date_from": "20261001", "date_to": "20261031", "filters": {"staff_codes": ["A", "B"]}}
        p = nlq.parse_balance("종합병원만 보여줘", "sales_balance", today=date(2026,12,2), previous=old)
        with patch.object(balance, "balance_code_options", return_value={"K": "종합병원"}):
            nlq.resolve_entities(p, "sales", SCOPE)
        self.assertEqual(p["params"]["filters"], {"staff_codes": ["A","B"], "vendor_kind": ["K"]})
        self.assertEqual(p["params"]["date_from"], "20261001")

    def test_effective_filter_and_rank_membership(self):
        fixture = fixtures.BalanceNLQ()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        original = balance.build_view_result("sales", fixture.frame, fixture.params, expected_scope=SCOPE, room_id="r")
        original["meta"]["table_key"] = "original"
        first = nlq.project("sales", original["df"], fixture.params,
                             {"where": [("기말장부잔고", "이상", 400)]}, SCOPE, "r")
        detail = nlq.effective_detail(first, original, "sales", SCOPE, "r")
        self.assertEqual(len(detail["df"]), 15)
        ranked = nlq.project("sales", detail["df"], fixture.params,
                             {"sort": "기말장부잔고", "limit": 10}, SCOPE, "r")
        snapshot = nlq.effective_detail(ranked, detail, "sales", SCOPE, "r")
        self.assertEqual(len(snapshot["df"]), 10)
        self.assertEqual(snapshot["meta"]["balance_facts"]["기말장부잔고"], sum(range(405,415)))
        for dim, count in (("담당자별",2), ("전체",1), ("거래처별",10)):
            out = nlq.project("sales", snapshot["df"], fixture.params, {"dimension":dim}, SCOPE,"r")
            self.assertEqual(len(out["df"]), count)

    def test_source_narrowing_never_expands(self):
        fixture = fixtures.BalanceNLQ()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        before = fixture.params
        after = dict(before, filters={"vendor_kind":["K"], "staff_codes":["001"]})
        self.assertEqual(len(nlq.narrow_snapshot(fixture.frame, before, after)),304)
        self.assertIsNone(nlq.narrow_snapshot(fixture.frame, after, before))
        self.assertIsNone(nlq.narrow_snapshot(fixture.frame, before, dict(after,date_to="20261103")))
