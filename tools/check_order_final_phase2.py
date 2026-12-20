"""Ordering scope handoff, business projection, field help and export regressions."""

from contextlib import ExitStack
from decimal import Decimal as D
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import patch

import pandas as pd
import pyarrow as pa
import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import order_calculation_service as base
from app.services import order_vendor_recalculation as change
from app.ui import order_calculation_presentation as presentation
from app.ui.order_calculation_editor import (
    _order_table_display_config,
    _order_readonly_styles,
)
from tools.check_order_integrated_improvement import sources


class OrderPhase2(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.db = self.stack.enter_context(
            patch("pyodbc.connect", side_effect=AssertionError("DB-free"))
        )

    def session(self):
        from app.ui import ssai_login as login

        self.state = {"current_room": "R"}
        self.scope = {"company_id": 7, "user_id": "U", "epoch": "E"}
        self.session_info = SimpleNamespace(
            company_id=7,
            user_id="U",
            epoch="E",
            permissions={"IO_READ", "EXPORT_EXCEL"},
        )
        self.stack.enter_context(patch.object(st, "session_state", self.state))
        self.stack.enter_context(
            patch.object(
                login, "get_current_user", return_value=SimpleNamespace(user_id="U")
            )
        )
        self.stack.enter_context(
            patch.object(login, "get_selected_company", return_value={"company_id": 7})
        )
        self.stack.enter_context(
            patch.object(
                login,
                "get_current_permissions",
                return_value={"IO_READ", "EXPORT_EXCEL"},
            )
        )
        self.stack.enter_context(
            patch("app.services.external_api_session.marker", return_value="E")
        )
        self.stack.enter_context(
            patch(
                "app.services.external_api_management.load_current_api_session",
                return_value=self.session_info,
            )
        )
        self.stack.enter_context(
            patch(
                "streamlit.runtime.scriptrunner.get_script_run_ctx",
                return_value=object(),
            )
        )
        self.stack.enter_context(
            patch.object(base, "get_current_company_id", return_value=7)
        )
        self.stack.enter_context(
            patch(
                "app.services.snapshot_product_information_service.product_information_cost_visible",
                return_value=False,
            )
        )

    def payload(self):
        params, data = sources()
        result = base.get_order_calculation_result(params, source_loader=lambda q: data)
        return result, data

    def test_query_scope_persists_and_bidirectional_change(self):
        self.session()
        initial, _ = self.payload()
        self.assertEqual(initial["meta"][change.SCOPE], self.scope)
        from app.services.erp_table_query_service import allow_result

        self.assertTrue(allow_result(base.ACTION, initial["meta"]))
        self.assertTrue(allow_result(base.ACTION, initial["meta"], export=True))
        self.session_info.permissions = {"IO_READ"}
        self.assertFalse(allow_result(base.ACTION, initial["meta"], export=True))
        self.assertTrue(allow_result(base.ACTION, initial["meta"]))
        self.session_info.permissions = {"IO_READ", "EXPORT_EXCEL"}
        self.assertIn(change.TOKEN, initial["meta"])
        before = initial["df"].copy(deep=True)
        changed = change.recalculate(
            initial["df"], initial["meta"], "제품등록 발주처", confirmed_edits=True
        )
        restored = change.recalculate(
            changed["df"], changed["meta"], "대표매입처", confirmed_edits=True
        )
        self.assertEqual(set(changed["df"]["제품코드"]), set(before["제품코드"]))
        self.assertEqual(changed["df"]["발주처코드"].iloc[0], "00101")
        for column in (
            "재고수량",
            "입고예정수량",
            "계산 발주수량",
            "적용 필요예정수량",
        ):
            pd.testing.assert_series_equal(before[column], changed["df"][column])
        for column in (
            "발주처코드",
            "발주단위",
            "추천 발주수량",
            "발주단가",
            "발주공급가액",
            "발주세액",
            "발주금액(부가세포함)",
        ):
            pd.testing.assert_series_equal(before[column], restored["df"][column])
        self.assertNotEqual(
            initial["meta"][change.TOKEN], changed["meta"][change.TOKEN]
        )
        pd.testing.assert_frame_equal(initial["df"], before)
        self.assertEqual(self.db.call_count, 0)

    def test_permission_metadata_not_sent_to_model(self):
        from app.ui.sims_analysis_profiles import sanitize_llm_mapping
        from app.ui.current_table_followups.analysis_facts import fit_analysis_context

        source = {
            change.SCOPE: {"company_id": 3, "user_id": "PRIVATE"},
            "meta": {change.SCOPE: {"epoch": 1}, change.TOKEN: "PRIVATE"},
            "value": 3,
        }
        sanitized = sanitize_llm_mapping(source)
        self.assertNotIn(change.SCOPE, sanitized)
        self.assertNotIn(change.SCOPE, sanitized["meta"])
        self.assertNotIn(change.TOKEN, sanitized["meta"])
        self.assertNotIn(change.SCOPE, fit_analysis_context(sanitized, 1000))
        self.assertIn(change.SCOPE, source)

    def test_negative_rounded_zero_and_vendor_colors_use_raw_authority(self):
        source = pd.DataFrame(
            {
                "제품코드": ["00001", "00002", "00003"],
                "제품명": ["a", "b", "c"],
                "규격": ["x"] * 3,
                "발주처": ["same", "different", ""],
                "발주처코드": ["001", "002", None],
                "제품등록 발주처코드": ["001"] * 3,
                "수요조정률": [D("-.001"), D(0), None],
                "발주세액": [D("-.4"), D(1), None],
            }
        )
        view, _, _ = _order_table_display_config(source, editing=False)
        styles = _order_readonly_styles(view, editing=False)
        self.assertIn("color:#dc2626", styles.loc[0, "수요조정률"])
        self.assertIn("color:#dc2626", styles.loc[0, "발주세액"])
        self.assertNotIn("color:#2563eb", styles.loc[0, "발주처"])
        self.assertIn("color:#2563eb", styles.loc[1, "발주처"])
        self.assertIn("color:#dc2626", styles.loc[2, "발주처"])

    def test_denied_before_source_and_changed_epoch(self):
        self.session()
        params, data = sources()
        self.session_info.permissions = set()
        loader = self.stack.enter_context(
            patch.object(base, "load_sources", return_value=data)
        )
        with self.assertRaises(PermissionError):
            base.get_order_calculation_result(params, source_loader=loader)
        loader.assert_not_called()
        self.session_info.permissions = {"IO_READ"}
        initial, _ = self.payload()
        self.session_info.epoch = "REVOKED"
        with self.assertRaises(PermissionError):
            change.recalculate(
                initial["df"], initial["meta"], "제품등록 발주처", confirmed_edits=True
            )

    def test_cancel_scope_and_product_tampering_preserve_source(self):
        self.session()
        initial, _ = self.payload()
        original = initial["df"].copy(deep=True)
        for frame, meta, confirmed in (
            (initial["df"].assign(**{"실제 발주수량": 1}), initial["meta"], False),
            (initial["df"].assign(제품코드="HIDDEN"), initial["meta"], True),
            (
                initial["df"],
                {**initial["meta"], change.SCOPE: {**self.scope, "epoch": "OLD"}},
                True,
            ),
        ):
            with self.assertRaises((ValueError, PermissionError)):
                change.recalculate(
                    frame, meta, "제품등록 발주처", confirmed_edits=confirmed
                )
        self.state["current_room"] = "OTHER"
        with self.assertRaises(ValueError):
            change.recalculate(
                initial["df"], initial["meta"], "제품등록 발주처", confirmed_edits=True
            )
        pd.testing.assert_frame_equal(initial["df"], original)

    def test_projection_help_period_numbers_colors_and_arrow(self):
        self.session()
        initial, _ = self.payload()
        source = initial["df"].copy()
        source["발주일자"] = "2026-12-07"
        source["수요조정률"] = D("-15.23526645768025")
        source["발주세액"] = D("23.456")
        for hospital in (False, True):
            if hospital:
                source["배분 재고적용처"] = "병원"
                source["지난달매출수량"] = D(10)
                source["이번달발주수량"] = D(3)
                source["현재발주수량"] = D(7)
            for editing in (True, False):
                view, config, _ = _order_table_display_config(
                    source, editing=editing, business_view=True, hospital=hospital
                )
                expected = presentation.display_columns(
                    source.columns, hospital=hospital
                )
                self.assertEqual(list(view), expected)
                self.assertEqual(
                    list(view)[:5],
                    ["제품코드", "제품명", "규격", "발주처", "배분 재고적용처"]
                    if hospital
                    else ["제품코드", "제품명", "규격", "발주처", "출고빈도등급"],
                )
                self.assertAlmostEqual(view["수요조정률"].iloc[0], -15.23526645768025)
                self.assertEqual(config["수요조정률"]["type_config"]["format"], "%,.2f%%")
                self.assertEqual(config["발주처"]["label"], "실제 발주처")
                self.assertTrue(all(config[c]["help"] for c in view))
                self.assertIn("2026-09~2026-11", config["최근3개월평균"]["help"])
                self.assertIn("2026-06~2026-08", config["이전3개월평균"]["help"])
                self.assertFalse(
                    any(c.endswith("코드") for c in view if c != "제품코드")
                )
                self.assertIn(
                    "color:#dc2626",
                    _order_readonly_styles(view, editing=editing)["수요조정률"].iloc[0],
                )
                pa.Table.from_pandas(view, preserve_index=False)
        self.assertIn(
            "2025-10~2025-12",
            presentation.field_help("최근3개월평균", reference="2026-01-01"),
        )

    def test_edited_quantity_cancel_and_confirmed_reset(self):
        from app.ui.order_calculation_editor import apply_actual_edits
        from app.services.order_excel_export import project_orders

        self.session()
        initial, _ = self.payload()
        edited = apply_actual_edits(
            initial["df"], initial["df"], {0: {"실제 발주수량": 555}}
        )
        saved = edited.copy(deep=True)
        with self.assertRaises(ValueError):
            change.recalculate(edited, initial["meta"], "제품등록 발주처")
        pd.testing.assert_frame_equal(edited, saved)
        changed = change.recalculate(
            edited, initial["meta"], "제품등록 발주처", confirmed_edits=True
        )
        self.assertNotEqual(changed["df"]["실제 발주수량"].iloc[0], 555)
        self.assertEqual(
            changed["df"]["실제 발주수량"].iloc[0],
            changed["df"]["추천 발주수량"].iloc[0],
        )
        exported = project_orders(changed["df"], company_id=7)
        self.assertEqual(set(exported["발주처코드"]), {"00101"})
        self.assertEqual(exported["수량"].sum(), changed["df"]["실제 발주수량"].sum())
        pd.testing.assert_frame_equal(edited, saved)

    def test_excel_business_and_complete_raw_sheet(self):
        from app.ui.chat_middleware import (
            _sanitize_dataframe_for_excel,
            _apply_sims_excel_number_formats,
        )
        from openpyxl import load_workbook

        self.session()
        initial, _ = self.payload()
        frame = initial["df"].copy()
        frame["발주공급가액"] = D("12.345")
        buffer = BytesIO()
        with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
            self.assertTrue(
                presentation.write_order_excel_if_any(
                    writer,
                    frame,
                    sanitize=_sanitize_dataframe_for_excel,
                    format_sheet=_apply_sims_excel_number_formats,
                )
            )
        book = load_workbook(BytesIO(buffer.getvalue()))
        self.assertEqual(book.sheetnames, ["SIMS", "상세원본"])
        self.assertEqual([c.value for c in book["상세원본"][1]], list(frame))
        self.assertEqual(
            [c.value for c in book["SIMS"][1]][:4],
            ["제품코드", "제품명", "규격", "실제 발주처"],
        )
        header = [c.value for c in book["상세원본"][1]]
        value = book["상세원본"].cell(2, header.index("발주공급가액") + 1)
        self.assertEqual(value.value, 12.345)
        self.assertEqual(value.number_format, "#,##0;[Red]-#,##0")


if __name__ == "__main__":
    unittest.main(verbosity=2)
