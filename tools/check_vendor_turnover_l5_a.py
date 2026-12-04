"""DB-free L5 input contracts; no financial turnover formula has been approved."""

import sys
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import vendor_turnover as turnover
from tools import check_vendor_balance_l4_c as fixture


class TurnoverInputContracts(unittest.TestCase):
    def setUp(self):
        self.room = patch.object(turnover, "_check_room")
        self.room.start()
        self.addCleanup(self.room.stop)
        self.auth = patch.object(turnover.balance.common, "query_scope", return_value=fixture.SCOPE)
        self.auth_mock = self.auth.start()
        self.addCleanup(self.auth.stop)
        self.sql = patch.object(turnover.balance.common, "execute_bound_select",
                                side_effect=AssertionError("ERP SQL 금지"))
        self.sql.start()
        self.addCleanup(self.sql.stop)
        self.raw = dict(date_from="20261001", date_to="20261031")
        self.source = pd.DataFrame([self.row("00001", 1000, 900),
                                    self.row("00002", -100, -200)], dtype=object)

    def row(self, code, book, actual):
        row = fixture.row(code, book, actual, 20)
        row.update(조회시작일="20261001", 조회종료일="20261031")
        return row

    def load(self, source=None, raw=None, side="sales"):
        with patch.object(turnover.balance, "load", return_value=(
                self.source if source is None else source, {"source_call_count": 7})) as load:
            result = turnover._load_inputs(side, self.raw if raw is None else raw,
                                          room_id="room", today=date(2026, 12, 4))
        self.assertEqual(load.call_count, 1)
        self.assertNotIn("side", load.call_args.args[1])
        return result

    def test_sales_purchase_shared_source(self):
        for side in ("sales", "purchase"):
            result = self.load(side=side)
            self.assertEqual(result.side, side)
            self.assertEqual(result.metadata()["covered_calendar_days"], 31)
            self.assertFalse(result.metadata()["publication_ready"])

    def test_pending_measures_are_null_not_zero(self):
        for dimension in turnover.balance.DIMENSIONS:
            frame = self.load().measures(dimension)
            for column in turnover.PENDING_MEASURES:
                self.assertTrue(all(value is None for value in frame[column]))
            self.assertTrue(frame["회전일검증상태"].eq(turnover.POLICY_STATUS).all())

    def test_exact_group_totals(self):
        inputs = self.load()
        for dimension in turnover.balance.DIMENSIONS:
            grouped = inputs.measures(dimension)
            for column in turnover.balance.ADDITIVE_COLUMNS:
                self.assertEqual(sum(grouped[column]), sum(self.source[column]))
        overall = inputs.measures("전체").iloc[0]
        self.assertEqual(overall["이월장부잔고"], 900)
        self.assertEqual(overall["합계금액"], 220)
        self.assertEqual(overall["입출금합계"], 40)
        self.assertEqual(overall["기말장부잔고"], 1080)
        self.assertEqual(overall["기말에누리잔고"], 200)

    def test_raw_codes_diagnostics_and_detached_copy(self):
        inputs = self.load()
        frame = inputs.measures()
        self.assertEqual(frame.iloc[0]["거래처코드"], "00001")
        frame.iloc[0]["입출금코드별금액"]["01"] = 999
        frame.loc[0, "기말장부잔고"] = 0
        self.assertEqual(inputs.measures().iloc[0]["입출금코드별금액"], {"01": 20})
        self.assertEqual(inputs.measures().iloc[0]["기말장부잔고"], 1090)
        self.source.iloc[0]["입출금코드별금액"]["01"] = 888
        self.assertEqual(inputs.measures().iloc[0]["입출금코드별금액"], {"01": 20})

    def test_no_additional_zero_filter(self):
        source = self.source.copy(deep=True)
        for column in turnover.balance.ADDITIVE_COLUMNS:
            source[column] = pd.Series([0, 0], dtype=object)
        source.at[0, "입출금코드별금액"] = {"01": 50, "02": -50}
        source.at[1, "진단"] = ("원천 확인 필요",)
        frame = self.load(source).measures()
        self.assertEqual(len(frame), 2)
        self.assertEqual(frame.iloc[0]["입출금코드별금액"]["02"], -50)

    def test_null_and_nan_do_not_become_zero(self):
        for value in (None, float("nan"), pd.NA):
            source = self.source.copy(deep=True)
            source.at[0, "기말실잔고"] = value
            source.at[0, "실검증상태"] = "미검증"
            inputs = self.load(source)
            self.assertIsNone(inputs.measures("전체").iloc[0]["기말실잔고"])
            self.assertEqual(inputs.measures("전체").iloc[0]["기말장부잔고"], 1080)
            self.assertEqual(inputs.measures("전체").iloc[0]["실검증상태"], "미검증 포함")

    def test_decimal_and_large_integer_preserved(self):
        source = self.source.copy(deep=True)
        source.at[0, "공급가액"] = Decimal("999999999999999999")
        frame = self.load(source).measures()
        self.assertIsInstance(frame.iloc[0]["공급가액"], Decimal)
        self.assertEqual(frame.iloc[0]["공급가액"], Decimal("999999999999999999"))

    def test_float_fraction_bool_money_rejected(self):
        for value in (1.0, Decimal("1.1"), True, float("inf")):
            source = self.source.copy(deep=True)
            source.at[0, "공급가액"] = value
            with self.assertRaises((ValueError, OverflowError)):
                self.load(source)

    def test_invalid_source_not_silenced(self):
        for source in (pd.DataFrame([{"거래처코드": "1"}]),
                       pd.concat([self.source, self.source]),
                       self.source.assign(조회시작일="20260901"),
                       self.source.assign(조회종료일="20261101"),
                       self.source.assign(거래처코드=[1, 2])):
            with self.assertRaises(ValueError):
                self.load(source)

    def test_empty_source_is_not_one_row_zero_report(self):
        inputs = self.load(pd.DataFrame())
        self.assertEqual(inputs.metadata()["source_vendor_count"], 0)
        for dimension in turnover.balance.DIMENSIONS:
            self.assertEqual(len(inputs.measures(dimension)), 0)

    def test_same_name_staff_codes_are_separate(self):
        source = self.source.assign(담당자코드=["00001", "00002"])
        grouped = self.load(source).measures("담당자별")
        self.assertEqual(len(grouped), 2)
        self.assertEqual(set(grouped["집계값"]), {"00001", "00002"})

    def test_group_export_and_metadata_reuse_original(self):
        inputs = self.load()
        with patch.object(turnover.balance, "load", side_effect=AssertionError("중복 조회")):
            for dimension in turnover.balance.DIMENSIONS:
                inputs.measures(dimension)
                inputs.measures(dimension, export=True)
                inputs.metadata()
        self.assertTrue(any(c.kwargs.get("export") for c in self.auth_mock.call_args_list))

    def test_denial_before_load(self):
        self.auth_mock.side_effect = PermissionError("denied")
        with patch.object(turnover.balance, "load") as source:
            with self.assertRaises(PermissionError):
                turnover._load_inputs("sales", self.raw, room_id="room")
            source.assert_not_called()

    def test_changed_scope_after_load_and_cached_access(self):
        with patch.object(turnover.balance, "load", return_value=(self.source, {})):
            self.auth_mock.side_effect = [fixture.SCOPE, PermissionError("scope changed")]
            with self.assertRaises(PermissionError):
                turnover._load_inputs("sales", self.raw, room_id="room")
        self.auth_mock.side_effect = None
        inputs = self.load()
        for error in (PermissionError("company/user/epoch changed"), RuntimeError("central unavailable")):
            self.auth_mock.side_effect = error
            for call in (inputs.measures, inputs.metadata, lambda: inputs.measures(export=True)):
                with self.assertRaises(type(error)):
                    call()

    def test_export_denial_does_not_destroy_source(self):
        inputs = self.load()
        self.auth_mock.side_effect = lambda *a, **k: (_ for _ in ()).throw(
            PermissionError("no export")) if k.get("export") else fixture.SCOPE
        with self.assertRaises(PermissionError):
            inputs.measures(export=True)
        self.assertEqual(len(inputs.measures()), 2)

    def test_room_guard_uses_actual_session(self):
        from app.ui import ssai_login as login
        self.room.stop()
        with patch.object(login.st, "session_state", {"current_room": "room"}):
            inputs = self.load()
            login.st.session_state["current_room"] = "other"
            with self.assertRaises(PermissionError):
                inputs.measures()
            with patch.object(turnover.balance, "load") as source:
                with self.assertRaises(PermissionError):
                    turnover._load_inputs("sales", self.raw, room_id="room")
                source.assert_not_called()

    def test_load_failure_no_retry_or_empty_conversion(self):
        with patch.object(turnover.balance, "load", side_effect=TimeoutError("timeout")) as source:
            with self.assertRaises(TimeoutError):
                turnover._load_inputs("sales", self.raw, room_id="room")
            self.assertEqual(source.call_count, 1)

    def test_period_coverage_and_month_day_equivalence(self):
        for raw, lo, hi, days, today in (
                ({"period_mode": "month", "month_from": "202610"}, "20261001", "20261031", 31, date(2026, 12, 4)),
                ({"period_mode": "month", "month_from": "202611"}, "20261101", "20261103", 3, date(2026, 11, 3)),
                ({"date_from": "20240228", "date_to": "20240301"}, "20240228", "20240301", 3, date(2026, 12, 4)),
                ({"date_from": "20261103", "date_to": "20261103"}, "20261103", "20261103", 1, date(2026, 12, 4)),
                ({"date_from": "20261015", "date_to": "20261103"}, "20261015", "20261103", 20, date(2026, 12, 4))):
            source = self.source.assign(조회시작일=lo, 조회종료일=hi)
            with patch.object(turnover.balance, "load", return_value=(source, {})):
                inputs = turnover._load_inputs("sales", raw, room_id="room", today=today)
            self.assertEqual(inputs.metadata()["covered_calendar_days"], days)
        monthly = self.load(raw={"period_mode": "month", "month_from": "202610"})
        pd.testing.assert_frame_equal(monthly.measures(), self.load().measures())

    def test_unsupported_conditions_not_ignored(self):
        for side, raw in (("other", self.raw), ("sales", dict(self.raw, balance_min=1)),
                          ("sales", dict(self.raw, formula="guess")),
                          ("sales", {"date_from": "20261103", "date_to": "20261001"})):
            with patch.object(turnover.balance, "load") as source:
                with self.assertRaises(ValueError):
                    turnover._load_inputs(side, raw, room_id="room")
                source.assert_not_called()

    def test_filter_provenance_is_preserved_and_detached(self):
        raw = dict(self.raw, filters={"vendor_codes": ["00001"], "staff_codes": ["00008"],
                                     "vendor_kind": ["001", "002"], "vendor_group": ["003"]})
        inputs = self.load(raw=raw)
        filters = inputs.metadata()["query_params"]["filters"]
        self.assertEqual(filters["vendor_codes"], ("00001",))
        self.assertEqual(filters["staff_codes"], ("00008",))
        self.assertEqual(filters["vendor_kind"], ("001", "002"))
        filters["vendor_codes"] = ("99999",)
        self.assertEqual(inputs.metadata()["query_params"]["filters"]["vendor_codes"], ("00001",))

    def test_common_formatter_and_arrow_without_new_renderer(self):
        import pyarrow as pa
        from app.ui.sims_table_display import normalize_display_df_for_streamlit, prepare_exact_table_cells

        source = self.source.copy(deep=True)
        source.at[0, "공급가액"] = Decimal("999999999999999999")
        source.at[1, "기말실잔고"] = None
        frame = self.load(source).measures()
        columns = ["거래처코드", "공급가액", "기말장부잔고", "기말실잔고", *turnover.PENDING_MEASURES]
        meta = {"exact_columns": list(turnover.balance.ADDITIVE_COLUMNS)}
        display = normalize_display_df_for_streamlit(prepare_exact_table_cells(frame[columns], meta), meta=meta)
        self.assertEqual(pa.Table.from_pandas(display, preserve_index=False).num_rows, 2)
        self.assertEqual(display.iloc[0]["거래처코드"], "00001")
        self.assertEqual(frame.iloc[0]["공급가액"], Decimal("999999999999999999"))

    def test_scope_binding_is_passed_to_common_authority(self):
        inputs = self.load()
        inputs.measures()
        self.assertEqual(self.auth_mock.call_args.kwargs["expected"], fixture.SCOPE)
        self.assertNotIn("fresh", self.auth_mock.call_args.kwargs)
        self.assertTrue(self.auth_mock.call_args.kwargs["expected"]["epoch"])

    def test_public_query_is_one_as_of_date_for_both_sides(self):
        for side in ("sales", "purchase"):
            with patch.object(turnover.balance, "load", return_value=(self.source, {})) as source:
                inputs = turnover.load_inputs(side, "20261031", room_id="room",
                                              filters={"staff_codes": ["00008"]})
            self.assertEqual(source.call_count, 1)
            self.assertEqual(source.call_args.args[1], {
                "date_from": "20261001", "date_to": "20261031", "filters": {"staff_codes": ["00008"]}})
            self.assertEqual(inputs.metadata()["as_of_date"], "20261031")
            self.assertNotIn("평균장부잔고", inputs.measures())

    def test_public_as_of_default_and_partial_month(self):
        for as_of, today, lo, hi, days in (
                (None, date(2026, 12, 4), "20261201", "20261204", 4),
                ("20261103", date(2026, 12, 4), "20261101", "20261103", 3),
                ("20260301", date(2026, 12, 4), "20260301", "20260301", 1)):
            source = self.source.assign(조회시작일=lo, 조회종료일=hi)
            with patch.object(turnover.balance, "load", return_value=(source, {})):
                inputs = turnover.load_inputs("sales", as_of, room_id="room", today=today)
            self.assertEqual(inputs.metadata()["covered_calendar_days"], days)
            self.assertEqual(inputs.date_to, hi)

    def test_public_period_or_invalid_as_of_rejected_before_source(self):
        for value in (self.raw, "20260230", "2026-10-01~2026-10-31"):
            with patch.object(turnover.balance, "load") as source:
                with self.assertRaises(ValueError):
                    turnover.load_inputs("sales", value, room_id="room")
                source.assert_not_called()


if __name__ == "__main__":
    unittest.main()
