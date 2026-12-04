"""L5 source, menu/NLQ, exact export and main-chat contracts without DB access."""
from datetime import date
from decimal import Decimal
from io import BytesIO
from unittest import TestCase
from unittest.mock import patch
from types import SimpleNamespace

import pandas as pd

from app.services import vendor_turnover_report as r
from app.services import vendor_turnover_nlq as n
from tools.check_vendor_turnover_l5_a import TurnoverInputContracts
from tools import check_payment_chat_runtime as runtime_tools


class TurnoverReport(TestCase):
    def setUp(self):
        self.scope = dict(company_id=3, user_id="fixture", epoch="fixture")
        self.enterContext(patch.object(r.common, "query_scope", return_value=self.scope))
        self.enterContext(patch.object(r.engine, "_check_room"))
        self.sql = self.enterContext(patch.object(r.common, "execute_bound_select", side_effect=AssertionError("DB-free")))

    def detail(self):
        f = TurnoverInputContracts()
        frame = pd.DataFrame([f.row("00001", 100, 90), f.row("00002", 200, 180)], dtype=object)
        frame["_turnover_visible"] = True
        frame["약정회전일"] = pd.Series([30, 60], dtype=object)
        frame["미도래어음"] = pd.Series([0, 0], dtype=object)
        frame["총잔고"] = pd.Series([100, 200], dtype=object)
        frame["어음검증상태"] = "미도래어음 없음"
        frame["월발생:202610"] = pd.Series([100, 100], dtype=object)
        frame["월발생:202609"] = pd.Series([100, 200], dtype=object)
        return frame

    def result(self, dimension="거래처별", frame=None):
        p = r.normalize("sales", dict(as_of="20261031", dimension=dimension), today=date(2026, 12, 4))
        return r.build_result("sales", self.detail() if frame is None else frame, p, self.scope, "room")

    def test_verified_days_published_not_globally_null(self):
        result = self.result()
        self.assertEqual(result["df"]["실회전일"].tolist(), [Decimal(31), Decimal(46)])
        self.assertTrue(result["df"]["회전일검증상태"].str.contains("공식 산식 계산완료").all())
        self.sql.assert_not_called()

    def test_null_only_affected_vendor(self):
        frame = self.detail()
        frame.at[0, "총잔고"] = None
        frame.at[0, "어음검증상태"] = "분할어음 정책 미확정"
        result = self.result(frame=frame)
        self.assertIsNone(result["df"].iloc[0]["실회전일"])
        self.assertEqual(result["df"].iloc[1]["실회전일"], 46)
        self.assertIn("분할어음", result["df"].iloc[0]["회전일검증상태"])

    def test_subtotal_recalculates_and_retains_monthly_universe(self):
        frame = self.detail()
        hidden = frame.iloc[[0]].copy()
        hidden["거래처코드"] = "00003"
        hidden["_turnover_visible"] = False
        hidden["월발생:202610"] = 100
        full = pd.concat([frame, hidden], ignore_index=True)
        result = self.result("전체", full)["df"].iloc[0]
        self.assertEqual(result["거래처수"], 2)
        self.assertEqual(result["소계월발생거래처수"], 3)
        self.assertEqual(result["실회전일"], 31)
        self.assertNotEqual(result["실회전일"], 31+46)
        self.assertIn("소계 포함범위", result["회전일검증상태"])

    def test_current_table_group_restore_no_source(self):
        initial = self.result()
        detail = initial["_turnover_detail_source"]
        detail["meta"]["action"] = initial["action"]
        grouped = n.followup("현재표 담당자별 집계", detail["df"], detail["meta"])
        self.assertEqual(grouped["meta"]["source_call_count"], 0)
        next_source = grouped["_turnover_detail_source"]
        next_source["meta"]["action"] = grouped["action"]
        restored = n.followup("현재표 거래처별 회전일 조회", next_source["df"], next_source["meta"])
        pd.testing.assert_frame_equal(initial["df"], restored["df"])
        self.sql.assert_not_called()

    def test_menu_registry_and_handlers(self):
        from app.sims.meta.erp_table_feature_registry import get_action_spec, menu_actions, resolve_dotted_callable
        for side, target in (("sales", "매출처"), ("purchase", "매입처")):
            title = r.TITLES[side+"_turnover"]
            self.assertIn(title, menu_actions(business_group="장부관리", target=target))
            feature, action = get_action_spec(title)
            self.assertTrue(feature.scope_bound)
            self.assertEqual(feature.required_permission, "IO_READ")
            for name in (action.service_function, action.export_function, action.view_function):
                self.assertTrue(callable(resolve_dotted_callable(name)))

    def test_required_nlq_uses_asof_and_staff_lookup(self):
        for question, table in (("매출처 회전일보고서 보여줘", "sales_turnover"),
                                ("매입처 회전일보고서 보여줘", "purchase_turnover"),
                                ("2026년 10월 31일 기준 매입처 회전일 보여줘", "purchase_turnover"),
                                ("윤정아 담당 매입처 회전일 보여줘", "purchase_turnover")):
            self.assertEqual(n.match_turnover(question), table)
            plan = n.parse_turnover(question, table, today=date(2026, 12, 4))
            self.assertEqual(plan["params"]["as_of"], "20261031" if "10월" in question else "20261204")
            if "윤정아" in question:
                self.assertEqual(plan["lookups"]["staff"], ["윤정아"])
                with patch.object(r.balance, "current_vendor_staff_options", return_value={"00006": "윤정아"}):
                    n.grammar.resolve_entities(plan, "purchase", self.scope)
                self.assertEqual(plan["params"]["filters"]["staff_codes"], ["00006"])

    def test_invalid_range_and_future_do_not_query(self):
        for text in ("10월부터 11월 매출처 회전일", "10월~11월 매입처 회전일"):
            with self.assertRaises(ValueError):
                n.parse_turnover(text, n.match_turnover(text), today=date(2026, 12, 4))
        with self.assertRaises(ValueError):
            r.normalize("sales", {"as_of": "20261205"}, today=date(2026, 12, 4))
        self.sql.assert_not_called()

    def test_excel_full_rows_codes_money_and_precision(self):
        from app.ui.chat_middleware import _make_table_downloads
        from openpyxl import load_workbook
        result = self.result()
        csv_data, xlsx_data = _make_table_downloads(result["df"])
        self.assertTrue(csv_data)
        if hasattr(xlsx_data, "getvalue"):
            xlsx_data = xlsx_data.getvalue()
        workbook = load_workbook(BytesIO(xlsx_data), read_only=True, data_only=True)
        rows = list(workbook.active.values)
        self.assertEqual(len(rows)-1, 2)
        self.assertEqual(rows[1][rows[0].index("거래처코드")], "00001")
        self.assertEqual(rows[1][rows[0].index("실회전일(정밀값)")], "31")
        self.assertEqual(sum(row[rows[0].index("총잔고")] for row in rows[1:]), 300)

    def test_export_and_room_authorization(self):
        with patch.object(r.common, "query_scope", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                r.get_export_df(source=self.detail(), expected_scope=self.scope)
        with patch.object(r.engine, "_check_room", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                self.result()

    def test_asof_source_and_effective_scope_cannot_be_forged(self):
        frame = self.detail()
        frame.at[0, "조회종료일"] = "20261103"
        with self.assertRaisesRegex(ValueError, "조회기간"):
            self.result(frame=frame)
        frame = self.detail()
        frame["_turnover_visible"] = [1, 1]
        with self.assertRaisesRegex(ValueError, "유효 거래처"):
            self.result(frame=frame)

    def note_frames(self):
        notes = pd.DataFrame([dict(note_no="0000001", note_seq=1, vendor="00001", note_di="A", code="61", amount=500,
            draft_day="20261001", voucher_day="20261001", maturity_day="20261130", deleted="",
            partition_degree=0, partition_paid=0, partition_discount=0, partition_matured="N")], dtype=object)
        payments = pd.DataFrame([dict(note_no="0000001", note_seq=1, vendor="00001", code="61", amount=500,
                                      registration_day="20261001")], dtype=object)
        collateral = pd.DataFrame(columns=["note_no", "note_seq"], dtype=object)
        return notes, payments, collateral

    def notes(self, frames, **options):
        inputs = SimpleNamespace(side="purchase", _scope=self.scope)
        params = r.normalize("purchase", dict(as_of="20261031", **options), today=date(2026, 12, 4))
        with patch.object(r.balance, "balance_code_options", return_value={"A": "어음", "T": "타수어음"}), \
                patch.object(r, "_read", side_effect=frames) as read:
            result = r.load_notes(inputs, ("00001", "00002"), params, [])
        self.assertEqual(read.call_count, 3)
        return result

    def test_note_unique_fact_once_and_zero_only_when_absent(self):
        values, states = self.notes(self.note_frames())
        self.assertEqual(values, {"00001": 500, "00002": 0})
        self.assertEqual(states["00002"], "미도래어음 없음")

    def test_note_date_bases_and_future_voucher(self):
        notes, payments, collateral = self.note_frames()
        notes.at[0, "voucher_day"] = "20261101"
        self.assertEqual(self.notes((notes, payments, collateral))[0]["00001"], 0)
        self.assertEqual(self.notes((notes, payments, collateral), note_date_basis="registration")[0]["00001"], 500)

    def test_note_duplicates_collateral_partition_only_affected_vendor(self):
        for kind in ("duplicate", "collateral", "partition", "missing", "deleted", "null"):
            notes, payments, collateral = self.note_frames()
            if kind == "duplicate":
                notes = pd.concat([notes, notes], ignore_index=True)
            elif kind == "collateral":
                collateral = pd.DataFrame([dict(note_no="0000001", note_seq=1)])
            elif kind == "partition":
                notes.at[0, "partition_degree"] = 1
            elif kind == "missing":
                payments = payments.iloc[:0]
            elif kind == "deleted":
                notes.at[0, "deleted"] = "1"
            else:
                notes.at[0, "amount"] = None
            amounts, states = self.notes((notes, payments, collateral))
            self.assertIsNone(amounts["00001"], kind)
            self.assertEqual(amounts["00002"], 0, kind)
            self.assertNotEqual(states["00001"], "미도래어음 없음")

    def test_third_party_inclusion_uses_company_catalog_not_numeric_code(self):
        frames = self.note_frames()
        frames[0].at[0, "note_di"] = "T"
        self.assertEqual(self.notes(frames)[0]["00001"], 500)
        self.assertEqual(self.notes(frames, include_third_party=False)[0]["00001"], 0)

    def test_missing_promised_column_is_null_not_zero(self):
        cursor = SimpleNamespace(execute=lambda *a: None, fetchall=lambda: [("Rd03_Ven_Cd",)])
        sql, missing = r._MasterProjection("SELECT V.Rd03_Set_Rotation promised")(cursor)
        self.assertIn("CAST(NULL AS smallint)", sql)
        self.assertEqual(missing, ("Rd03_Set_Rotation",))

    def test_period_revision_preserves_like_and_options(self):
        original = r.normalize("sales", dict(as_of="20261031", filters={"vendor_name": "가상병원"},
                                             basis="actual", include_notes=False), today=date(2026, 12, 4))
        changed = n.parse_turnover("11월 3일로 해줘", "sales_turnover", previous=original, today=date(2026, 12, 4))
        self.assertEqual(changed["params"]["as_of"], "20261103")
        for key in ("filters", "basis", "include_notes"):
            self.assertEqual(changed["params"][key], original[key])

    def test_master_join_preserves_string_keys_and_code_offset_diagnostic(self):
        from app.services.vendor_turnover import TurnoverInputs, MonthlyHistory
        frame = self.detail().loc[:, list(r.engine.SOURCE_COLUMNS)].copy()
        for col in r.balance.ADDITIVE_COLUMNS:
            frame.at[0, col] = 0
        frame.at[0, "입출금코드별금액"] = {"01": 50, "02": -50}
        normalized = r.balance.normalize("sales", dict(date_from="20261001", date_to="20261031"))
        inputs = TurnoverInputs("sales", "20261001", "20261031", self.scope, "room", frame, {}, normalized)
        master = pd.DataFrame([dict(vendor=row["거래처코드"], vendor_name=row["거래처명"], staff=row["담당자코드"],
            staff_name=row["담당자명"], group_code=row["거래처그룹코드"], group_name=row["거래처그룹명"],
            kind_code=row["거래처종류코드"], kind_name=row["거래처종류명"], promised=30, active=1, stopped=0)
            for row in frame.to_dict("records")])
        def history(expanded, *, history_from):
            codes = tuple(sorted(expanded._source["거래처코드"]))
            self.assertEqual(codes, ("00001", "00002"))
            return MonthlyHistory("sales", "20261031", history_from, self.scope, "room", codes,
                {(basis,c,m): 100 for basis in ("book","actual") for c in codes for m in ("202609","202610")}, ())
        with patch.object(r.engine,"load_inputs",return_value=inputs), patch.object(r,"load_master",return_value=master), \
                patch.object(r,"_read",return_value=pd.DataFrame({"oldest":["202609"]})), \
                patch.object(r.engine,"load_monthly_history",side_effect=history), \
                patch.object(r,"load_notes",return_value=({"00001":0,"00002":0},{"00001":"없음","00002":"없음"})):
            detail, *_ = r.load_detail("sales", dict(as_of="20261031"), room_id="room")
        self.assertEqual(detail["거래처코드"].tolist(), ["00001", "00002"])
        self.assertEqual(detail["_turnover_visible"].dtype, bool)
        self.assertTrue(detail.iloc[0]["_turnover_visible"])

    def test_main_chat_route_and_current_table_complete_flow(self):
        runtime = runtime_tools.Runtime()
        runtime.setUp()
        self.addCleanup(runtime.doCleanups)
        # Runtime owns authentication fixtures; service output must carry that exact binding.
        scope = r.common.query_scope("IO_READ")
        for side, label in (("sales", "매출처"), ("purchase", "매입처")):
            def service(params, **kwargs):
                return r.build_result(side, self.detail(), params, scope, str(runtime.h.room["id"]))
            with patch.object(r, f"get_{side}_result", side_effect=service) as source, \
                    patch.object(r.common, "allow_result", return_value=True):
                runtime.submit(f"2026년 10월 31일 기준 {label} 회전일보고서 보여줘")
                self.assertFalse(runtime.h.state["__queue_ai"])
                self.assertEqual(source.call_count, 1)
                self.assertEqual(runtime.h.room["messages"][-1]["action"], r.TITLES[side+"_turnover"])
                for question, expected in (("현재표 담당자별 집계", 1), ("현재표 거래처별 회전일 조회", 2)):
                    runtime.submit(question)
                    last = runtime.h.room["messages"][-1]
                    self.assertFalse(runtime.h.state["__queue_ai"])
                    self.assertEqual(last["meta"]["row_count_total"], expected, str(last))
                    self.assertEqual(source.call_count, 1)


def verify_registered_turnover_runtime():
    """Supplement the frozen official workbook with executed new-action contracts."""
    import io
    import unittest
    suite = unittest.TestSuite(TurnoverReport(name) for name in (
        "test_required_nlq_uses_asof_and_staff_lookup", "test_main_chat_route_and_current_table_complete_flow"))
    stream = io.StringIO()
    checked = unittest.TextTestRunner(stream=stream).run(suite)
    if not checked.wasSuccessful():
        raise AssertionError(stream.getvalue())
    return set(r.TITLES.values())


if __name__ == "__main__":
    import unittest
    unittest.main()
