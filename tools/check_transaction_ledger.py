"""Database-free ledger, registry, scoped publication and actual XLSX writer contracts."""

from datetime import date
from decimal import Decimal
from io import BytesIO
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, Mock, patch

import pandas as pd
from openpyxl import load_workbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import transaction_ledger as ledger
from app.sims.meta import erp_table_feature_registry as registry
from app.ui import chat_middleware as chat


def sample(kind, day, seq, code, supply=0, tax=0, paid=0, vendor="001FX", **kw):
    return dict(
        dict(
            kind=kind,
            vendor=vendor,
            day=day,
            pk_day=day,
            seq=seq,
            doc=1,
            code=code,
            grp="0023",
            supply=supply,
            tax=tax,
            paid=paid,
            product="00001",
            descr="",
            qty=1,
            vendor_name="표본",
            staff="00001",
            staff_name="담당",
        ),
        **kw,
    )


def xlsx_rows(out):
    """Run the standard exact-cell download path; intercept only auth and the UI sink."""
    with (
        patch.object(ledger.common, "allow_result", return_value=True),
        patch.object(chat.st, "session_state", {"__sims_download_ready::unit": True}),
        patch.object(chat, "_render_sims_result_actions_fragment") as sink,
    ):
        chat._render_sims_result_actions_lazy(
            key_suffix="unit",
            table_key="fixture",
            download_df=out["df"],
            csv_name="unit.csv",
            xlsx_name="unit.xlsx",
            prompt="",
            clicked_action=out["action"],
            clicked_meta=out["meta"],
        )
        content = sink.call_args.kwargs["excel_bytes"]
    wb = load_workbook(BytesIO(content), read_only=True, data_only=True)
    try:
        rows = iter(wb.active.values)
        columns = next(rows)
        return [dict(zip(columns, row)) for row in rows]
    finally:
        wb.close()


class Ledger(unittest.TestCase):
    def test_structured_ledger_analysis_final_answer(self):
        from app.ui.current_table_followups.analysis_facts import (
            build_structured_analysis_options, compose_structured_analysis_output,
        )
        from tools.check_llm_analysis_context_fix_20261022 import runtime
        from tools.check_llm_analysis_verified_output_20261022 import saved_message

        frame = pd.DataFrame([
            sample("month", "202609", 0, "00", Decimal("999999999999999999")),
            *self.rows[2:],
        ], dtype=object)
        with (
            patch.object(ledger.common, "query_scope", return_value={"company_id": 4}),
            patch.object(ledger.common, "execute_bound_select", return_value=frame),
        ):
            out = ledger.get_sales_result(self.p)
        ctx = chat._build_sims_analysis_context_from_df(
            out["df"], result=out, action_name="매출원장",
            params=out["params"], meta=out["meta"],
        )
        ctx["table_key"] = "ledger-analysis"
        self.assertEqual(ctx["whole_table_facts"]["ledger_summary"]["기간변동"], "25")
        env, _, warnings, calls = runtime(16384)
        with patch.object(ledger.common, "allow_result", return_value=True):
            env["_run_sims_llm_analysis_from_fragment"](
                "매출원장 분석", analysis_ctx_override=ctx,
                clicked_table_key=ctx["table_key"], clicked_action="매출원장",
            )
        self.assertFalse(warnings)
        self.assertEqual(len(calls), 1)
        call = calls[0]
        options = call["structured_analysis_options"]
        self.assertEqual({item["evidence_id"] for item in options}, {
            "ledger_balance", "ledger_transactions", "ledger_settlement",
        })
        facts = call["verified_analysis_facts"]
        response = json.dumps({"items": [{
            "evidence_id": options[0]["evidence_id"],
            "check_id": options[0]["check_id"],
        }]}, ensure_ascii=False)
        final = saved_message(call["verified_analysis_table"], facts=facts,
                              model_text=response, structured_options=options)["content"]
        self.assertEqual(final, compose_structured_analysis_output(
            call["verified_analysis_table"], response, facts=facts, options=options,
        ))
        for label in ("이월금액", "잔액", "매출금액", "공급가액", "세액", "입금 합계", "기간변동"):
            self.assertIn(label, final)
        self.assertIn("1,000,000,000,000,000,047", final)
        self.assertNotIn("실잔고", final.split("**확인된 특징")[0])

        purchase_params = ledger.normalize("purchase", {
            "date_from": "20261029", "date_to": "20261129",
            "filters": {"vendor_cd": "001FX"},
        })
        purchase_rows = pd.DataFrame([
            sample("month", "202609", 0, "50", 100),
            sample("item", "20261029", 1, "100", 50, 5),
            sample("payment", "20261102", 3, "51", paid=24),
        ], dtype=object)
        with (
            patch.object(ledger.common, "query_scope", return_value={"company_id": 4}),
            patch.object(ledger.common, "execute_bound_select", return_value=purchase_rows),
        ):
            purchase = ledger.get_purchase_result(purchase_params)
        purchase_ctx = chat._build_sims_analysis_context_from_df(
            purchase["df"], result=purchase, action_name="매입원장",
            params=purchase["params"], meta=purchase["meta"],
        )
        purchase_facts = purchase_ctx["whole_table_facts"]
        purchase_options = build_structured_analysis_options(purchase_facts)
        purchase_final = compose_structured_analysis_output(
            "", "", facts=purchase_facts, options=purchase_options,
        )
        for label in ("매입금액", "출금 합계", "기간변동", "이월금액", "잔액"):
            self.assertIn(label, purchase_final)
        self.assertNotIn("매출금액", purchase_final)

    def test_chat_download_source_with_display_amount_alias(self):
        """Exercise the stashed-source resolver and both common action-button paths."""
        fragment = chat._render_sims_result_actions_fragment.__wrapped__
        frame = pd.DataFrame([
            sample("month", "202609", 0, "00", 100),
            *[row for row in self.rows if row["kind"] != "month"],
        ], dtype=object)
        with (
            patch.object(ledger.common, "query_scope", return_value={"company_id": 4}),
            patch.object(ledger.common, "execute_bound_select", return_value=frame) as read,
        ):
            out = ledger.get_sales_result(self.p)
        read.assert_called_once()

        for rows in (65, 278, 863):
            with self.subTest(rows=rows):
                key = f"ledger-{rows}"
                full = pd.concat([out["df"]] * ((rows // len(out["df"])) + 1), ignore_index=True).head(rows)
                display = full.head(min(rows, 300)).drop(
                    columns=set(full.columns) - set(out["df_display"].columns) - {"발생액"},
                    errors="ignore",
                ).rename(columns={"발생액": "매출액"})
                meta = dict(out["meta"], table_key=key, company_id=4, user_id="fixture-user",
                            room_id="fixture-room", row_count_total=rows,
                            download_row_count=rows, download_column_count=len(full.columns))
                item = {"meta": meta, "action": out["action"], "table_key": key}
                state = {"sims_export_tables": {key: full}, "sims_tables": {key: display}}
                with patch.object(chat.st, "session_state", state):
                    chat._stash_sims_export_provenance(key, full, item, meta)
                    resolved = chat._resolve_payload_full_download_source(item, meta, display_df=display)
                    self.assertIs(resolved["df"], full)
                    self.assertEqual(resolved["source_rows"], rows)
                    self.assertEqual(resolved["provenance_status"], "verified")
                    self.assertEqual(resolved["source_status"], "full" if rows > 300 else "complete_display")

                    without_mapping = dict(meta)
                    without_mapping.pop("display_column_sources")
                    rejected = chat._resolve_payload_full_download_source(item, without_mapping, display_df=display)
                    self.assertIsNone(rejected["df"])
                    self.assertEqual(rejected["provenance_status"], "column_projection_incomplete")
                    wrong_mapping = dict(meta, display_column_sources={"매출액": "없는원본"})
                    self.assertIsNone(chat._resolve_payload_full_download_source(
                        item, wrong_mapping, display_df=display,
                    )["df"])
                    for owner_field in ("company_id", "user_id", "room_id"):
                        foreign = dict(meta, **{owner_field: "other"})
                        self.assertIsNone(chat._resolve_payload_full_download_source(
                            item, foreign, display_df=display,
                        )["df"])

                    def click(label, **kwargs):
                        return kwargs.get("key", "").startswith("sims_prepare_download_") and rows > 65

                    with (
                        patch.object(ledger.common, "allow_result", return_value=True),
                        patch.object(chat.st, "columns", side_effect=lambda n: [MagicMock() for _ in range(n)]),
                        patch.object(chat.st, "caption") as caption,
                        patch.object(chat.st, "button", side_effect=click) as button,
                        patch.object(chat.st, "rerun"),
                        patch.object(chat, "_render_sims_result_actions_fragment") as sink,
                        patch.object(chat, "_get_sims_download_lazy_threshold_rows", return_value=5000),
                        patch.object(chat, "_get_sims_excel_eager_max_cells", return_value=2000),
                    ):
                        kwargs = dict(key_suffix=key, table_key=key, download_df=resolved["df"],
                                      csv_name="ledger.csv", xlsx_name="ledger.xlsx", prompt="",
                                      clicked_action=out["action"], clicked_meta=meta,
                                      expected_rows=rows, display_rows=len(display))
                        chat._render_sims_result_actions_lazy(**kwargs)
                        self.assertFalse(any("만료" in str(call) for call in caption.call_args_list))
                        if rows == 65:
                            self.assertIsNotNone(sink.call_args.kwargs["excel_bytes"])
                        else:
                            self.assertTrue(any("sims_prepare_download_" in str(call) for call in button.call_args_list))
                            self.assertTrue(state.get(f"__sims_download_ready::{key}"))
                            chat._render_sims_result_actions_lazy(**kwargs)
                            self.assertIsNotNone(sink.call_args.kwargs["excel_bytes"])
                        if sink.called:
                            workbook = load_workbook(BytesIO(sink.call_args.kwargs["excel_bytes"]), read_only=True)
                            try:
                                self.assertEqual(workbook.active.max_row - 1, rows)
                                self.assertIn("발생액", next(workbook.active.values))
                            finally:
                                workbook.close()
                            facts = sink.call_args.kwargs["analysis_ctx"]["whole_table_facts"]["ledger_summary"]
                            for name in ("이월금액", "출고 공급가액 합계", "출고 세액 합계",
                                         "매출금액 합계", "입금 합계", "잔액"):
                                self.assertEqual(facts[name], str(out["meta"]["ledger_summary"][name]))
                            state["__sims_llm_analysis_runner"] = lambda **kw: None
                            with (
                                patch.object(chat.st, "download_button") as download_button,
                                patch.object(chat.st, "button", return_value=True),
                                patch.object(chat, "_run_clicked_sims_llm_analysis") as analysis,
                            ):
                                fragment(**sink.call_args.kwargs)
                                self.assertEqual(download_button.call_count, 2)
                                analysis.assert_called_once()
                                self.assertEqual(analysis.call_args.kwargs["table_key"], key)

    def test_purchase_display_alias_keeps_verified_full_source(self):
        p = ledger.normalize("purchase", {
            "date_from": "20261029", "date_to": "20261129",
            "filters": {"vendor_cd": "001FX"},
        })
        frame = pd.DataFrame([
            sample("month", "202609", 0, "50", 100),
            sample("payment", "20261102", 3, "51", paid=24),
        ], dtype=object)
        with (
            patch.object(ledger.common, "query_scope", return_value={"company_id": 4}),
            patch.object(ledger.common, "execute_bound_select", return_value=frame) as read,
        ):
            out = ledger.get_purchase_result(p)
        read.assert_called_once()
        self.assertEqual(out["meta"]["display_column_sources"], {"매입액": "발생액"})
        key = "purchase-ledger"
        meta = dict(out["meta"], table_key=key, download_column_count=len(out["df"].columns))
        item = {"meta": meta, "action": out["action"], "table_key": key}
        state = {"sims_export_tables": {key: out["df"]}}
        with patch.object(chat.st, "session_state", state):
            chat._stash_sims_export_provenance(key, out["df"], item, meta)
            resolved = chat._resolve_payload_full_download_source(item, meta, display_df=out["df_display"])
        self.assertIs(resolved["df"], out["df"])
        self.assertEqual(resolved["provenance_status"], "verified")

    def setUp(self):
        self.p = ledger.normalize(
            "sales",
            {
                "date_from": "20261029",
                "date_to": "20261129",
                "filters": {"vendor_cd": "001FX"},
            },
        )
        self.rows = [
            sample("month", "202609", 0, "00", 100),
            sample("actual", "202609", 0, "00", 90),
            sample("item", "20261015", 1, "500", 30, 3),
            sample("payment", "20261016", 1, "01", paid=10),
            sample("item", "20261029", 3, "500", 50, 5),
            sample("item", "20261029", 4, "600", -10, -1),
            sample("payment", "20261101", 8, "11", paid=20),
            sample("payment", "20261102", 9, "01", paid=-1),
            sample("payment", "20261103", 10, "32", paid=50),
        ]

    def test_shared_formatter_missing_and_fractional_price(self):
        from app.ui.sims_table_display import prepare_exact_table_cells

        frame = pd.DataFrame({
            "단가": [None, float("nan"), pd.NaT, Decimal("1.25")],
            "매출액": [None, 0, -5, Decimal("999999999999999999")],
            "일자": ["20261129"] * 4,
        }, dtype=object)
        shown = prepare_exact_table_cells(frame, {
            "exact_columns": ["매출액"], "date_columns": ["일자"],
        })
        self.assertEqual(shown["단가"].tolist(), ["", "", "", Decimal("1.25")])
        self.assertEqual(shown["매출액"].tolist(), [None, 0, -5, 999999999999999999])
        self.assertEqual(shown["일자"].tolist(), ["2026-11-29"] * 4)

    def test_item_display_arrow_and_history_exact_price(self):
        import pyarrow as pa
        from streamlit.dataframe_util import convert_pandas_df_to_arrow_bytes
        from app.ui.sims_table_display import build_sims_table_display_config

        price = Decimal("1234567890123456.1250")
        item = dict(self.rows[4], unit_cost=price)
        frame = pd.DataFrame([self.rows[0], item, self.rows[6]], dtype=object)
        p = dict(self.p, mode="품목별")
        with (
            patch.object(ledger.common, "query_scope", return_value={"company_id": 4}),
            patch.object(ledger.common, "execute_bound_select", return_value=frame),
        ):
            out = ledger.get_sales_result(p)
        source = out["df"]
        self.assertEqual(source.loc[source["행구분"] == "품목", "단가"].iloc[0], price)
        self.assertIsNone(source.loc[source["행구분"] == "입출금", "단가"].iloc[0])

        for display in (out["df_display"], pd.DataFrame(out["records"])):
            with self.subTest(source="result" if display is out["df_display"] else "history"):
                shown, *_ = build_sims_table_display_config(display, meta=out["meta"])
                self.assertEqual(
                    shown.loc[shown["행구분"] == "품목", "단가"].iloc[0],
                    "1,234,567,890,123,456.1250",
                )
                self.assertTrue((shown.loc[shown["행구분"] != "품목", "단가"] == "").all())
                pa.Table.from_pandas(shown, preserve_index=False)
                self.assertTrue(convert_pandas_df_to_arrow_bytes(shown))
        self.assertEqual(out["df"].loc[out["df"]["행구분"] == "품목", "단가"].iloc[0], price)

    def result(self, rows=None, **kw):
        return ledger.calculate(
            "sales",
            dict(self.p, **kw),
            pd.DataFrame(self.rows if rows is None else rows, dtype=object),
        )

    def test_boundaries_and_grain(self):
        for mode in ledger.MODES[:2]:
            df, missing = self.result(mode=mode, actual_reference=True)
            self.assertEqual(missing, 0)
            self.assertEqual(
                (
                    df.iloc[0]["잔고"],
                    df.iloc[0]["시작월 전 실변동 누적(참고)"],
                    df.iloc[-1]["잔고"],
                ),
                (123, 90, 148),
            )
            self.assertEqual(
                df.loc[df["행구분"] == "월계(조회기간 내)", "기간변동"].tolist(),
                [44, -19],
            )
            self.assertEqual(
                df.loc[df["행구분"] == "기간계", "공급가액"].tolist(), [40]
            )
            details = df.loc[df["행구분"].isin(("명세서", "품목", "입출금"))]
            self.assertEqual(sum(details["원본건수"]), 4)
        df, _ = self.result(date_from="20261001")
        self.assertEqual(df.iloc[0]["잔고"], 100)

    def test_missing_opening_and_staff_grain(self):
        rows = self.rows + [sample("month", "202609", 0, "00", 7, vendor="B")]
        df, _ = self.result(rows, mode="담당자별")
        self.assertEqual(
            (len(df), df.iloc[0]["거래처수"], df.iloc[0]["기말잔고"]), (1, 2, 155)
        )
        rows.append(sample("item", "20261029", 1, "500", 10, vendor="C", staff="00002"))
        df, missing = self.result(rows, mode="담당자별")
        self.assertEqual((len(df), missing), (2, 1))
        self.assertIsNone(df.iloc[1]["기말잔고"])
        df, _ = self.result(
            [sample("month", "202609", 0, "00", 0, staff=None)], mode="거래처별"
        )
        self.assertEqual(df.iloc[0]["기말잔고"], 0)

    def test_ambiguous_adjustments_and_wrong_keys(self):
        p = dict(self.p, mode="품목별")
        for r in [
            sample("payment", "20261029", 1, "82", paid=1),
            sample("payment", "20261029", 1, "51", paid=None),
            sample("payment", "20261029", 1, "51", paid=1, grp="9999"),
        ]:
            with self.assertRaises(ValueError):
                ledger.calculate("purchase", p, pd.DataFrame([r], dtype=object))
        with self.assertRaises(ValueError):
            self.result(self.rows + self.rows[:1])
        with self.assertRaises(ValueError):
            self.result([sample("item", "20261029", 1, "500", 1.5)])
        self.assertTrue(self.result([])[0].empty)

    def test_two_actual_note_transactions(self):
        for side, vendor, opening, code in [
            ("sales", "001", "00", "11"),
            ("purchase", "002", "50", "61"),
        ]:
            rows = [
                sample("month", "202609", 0, opening, 100, vendor=vendor),
                sample("payment", "20261029", 1, code, paid=30, vendor=vendor),
                sample("payment", "20261029", 2, code, paid=30, vendor=vendor),
            ]
            df, _ = ledger.calculate(side, self.p, pd.DataFrame(rows, dtype=object))
            self.assertEqual(df.iloc[-1]["잔고"], 40)
            self.assertEqual(len(df[df["행구분"] == "입출금"]), 2)

    def test_sql_normalization(self):
        p = ledger.normalize(
            "purchase",
            {"filters": {"staff_name": "A%", "vendor_cd": "00A"}},
            date(2024, 3, 31),
        )
        self.assertEqual((p["date_from"], p["date_to"]), ("20240229", "20240331"))
        sql, args = ledger.source_select("purchase", p, 100)
        self.assertEqual(sql.count("?"), len(args))
        self.assertIn("TOP (101)", sql)
        self.assertIn("I.Rd11_Trans_Di='1'", sql)
        self.assertIn("I.Rd11_Io_Gu < '300'", sql)
        self.assertIn("P.Rd04_Standard", sql)
        self.assertIn("I.Rd11_Fin_Unit_Cost", sql)
        self.assertNotIn("Rddbc270", sql)
        self.assertNotIn("00A", sql)
        self.assertIn("00A", args)
        self.assertIn("%A[%]%", args)
        for raw in (
            {},
            {"basis": "실", "filters": {"vendor_cd": "1"}},
            {"filters": {"product_group": "X"}},
            {"filters": {"staff_cd": "0001", "unassigned": True}},
        ):
            with self.assertRaises(ValueError):
                ledger.normalize("sales", raw)

    def test_scope_publish_and_excel(self):
        big = Decimal("999999999999999999")
        frame = pd.DataFrame(
            [sample("month", "202609", 0, "00", big), *self.rows[2:]], dtype=object
        )
        with (
            patch.object(
                ledger.common, "query_scope", return_value={"company_id": 8}
            ) as scope,
            patch.object(
                ledger.common, "execute_bound_select", return_value=frame
            ) as read,
        ):
            out = ledger.get_sales_result(self.p)
            read.assert_called_once()
            self.assertEqual(read.call_args.kwargs["company_id"], 8)
            self.assertEqual(scope.call_count, 2)
            x = xlsx_rows(out)
            self.assertEqual(len(x), len(out["df"]))
            self.assertEqual(x[-1]["잔고"], str(big + 48))
            self.assertEqual(x[0]["거래처코드"], "001FX")
            self.assertEqual(x[0]["담당자코드"], "00001")
            self.assertIsNone(x[0]["공급가액"])
            self.assertEqual(out["meta"]["ledger_summary"]["잔액"], big + 48)
            self.assertEqual(out["meta"]["ledger_summary"]["매출금액 합계"], 44)
            self.assertEqual(out["meta"]["ledger_summary"]["입금 합계"], 19)
            ctx = chat._build_sims_analysis_context_from_df(
                out["df"], result=out, action_name="매출원장",
                params=out["params"], meta=out["meta"],
            )
            facts = ctx["whole_table_facts"]
            self.assertEqual(facts["ledger_summary"]["잔액"], str(big + 48))
            self.assertEqual(facts["ledger_summary"]["매출금액 합계"], "44")
            self.assertNotIn("numeric_metrics", facts)
            from app.ui.current_table_followups.generic import _exact_role_result
            grouped, _, _ = _exact_role_result(
                out["df"], "현재표 월별 집계", 10,
                out["meta"]["analysis_roles"],
            )
            self.assertEqual(sum(grouped["금액"]), 44)
            self.assertEqual(sum(grouped["건수"]), 1)
            aliased, _, _ = _exact_role_result(
                out["df"], "현재표 월별 매출액 집계", 10,
                out["meta"]["analysis_roles"],
            )
            self.assertEqual(aliased["금액"].tolist(), grouped["금액"].tolist())
            from app.ui.current_table_followups.action_dispatcher import (
                handle_current_table_followup_by_action,
            )
            publish, notice = Mock(return_value=True), Mock()
            source_meta = dict(out["meta"], table_key="ledger-source", action="매출원장")
            with patch.object(ledger.common, "allow_result", return_value=True):
                self.assertTrue(handle_current_table_followup_by_action(
                    df=out["df"], query="현재표 월별 집계", top_n=10,
                    table_key="ledger-source", source_action="매출원장",
                    helpers={"push_table": publish, "push_notice": notice},
                    log=None, source_meta=source_meta,
                ))
            publish.assert_called_once()
            notice.assert_not_called()
            self.assertEqual(publish.call_args.kwargs["extra_meta"]["source_call_count"], 0)
            self.assertNotIn("거래처명", out["df_display"])
        with (
            patch.object(ledger.common, "query_scope", side_effect=PermissionError),
            patch.object(ledger.common, "execute_bound_select") as read,
        ):
            with self.assertRaises(PermissionError):
                ledger.get_sales_export_df(self.p)
            read.assert_not_called()
        with (
            patch.object(
                ledger.common,
                "query_scope",
                side_effect=[{"company_id": 4}, PermissionError],
            ),
            patch.object(ledger.common, "execute_bound_select", return_value=frame),
        ):
            with self.assertRaises(PermissionError):
                ledger.get_sales_result(self.p)

    def test_single_vendor_service_boundary(self):
        with patch.object(ledger.common, "execute_bound_select") as read:
            for filters, mode in [
                ({}, ledger.MODES[0]),
                ({"staff_cd": "00001"}, ledger.MODES[0]),
                ({"vendor_cd": "001FX"}, ledger.MODES[2]),
                ({"vendor_cd": "001FX", "staff_cd": "00001"}, ledger.MODES[0]),
            ]:
                with self.assertRaises(ValueError):
                    ledger.get_sales_result(dict(self.p, filters=filters, mode=mode))
            read.assert_not_called()

    def test_staff_only_candidate_is_not_ledger_filter(self):
        from app.services import rddbc030_service, ssai_auth_service
        conn = MagicMock()
        conn.cursor.return_value.fetchmany.return_value = [("53831", "표본", "")]
        with patch.object(ssai_auth_service, "connect_company_db", return_value=conn):
            candidates = rddbc030_service.search_vendor_candidates(
                4, scope="sales", staff_nm_kw="담당"
            )
        sql, *binds = conn.cursor.return_value.execute.call_args.args
        self.assertIn("Rddbc060", sql)
        self.assertIn("LIKE ?", sql)
        self.assertIn("%담당%", binds)
        self.assertEqual(candidates.iloc[0]["ERP 거래처코드"], "53831")
        with patch.object(ledger.common, "execute_bound_select") as read:
            with self.assertRaises(ValueError):
                ledger.get_sales_result({"filters": {"staff_name": "담당"}})
            read.assert_not_called()

    def test_detailed_vendor_candidates_one_bound_query(self):
        from app.services import rddbc030_service, ssai_auth_service
        conn = MagicMock()
        conn.cursor.return_value.fetchmany.return_value = [
            ("05381", "표본", "", "매출", "일반", "담당")
        ]
        with patch.object(ssai_auth_service, "connect_company_db", return_value=conn):
            frame = rddbc030_service.search_vendor_candidates(
                4, scope="sales", ven_nm_kw="표본", include_details=True
            )
        sql, *binds = conn.cursor.return_value.execute.call_args.args
        self.assertIn("Rddbc060", sql)
        self.assertIn("VenKind", sql)
        self.assertIn("VenGroup", sql)
        self.assertEqual(binds, ["%표본%"])
        self.assertEqual(frame.iloc[0]["ERP 거래처코드"], "05381")

    def test_submit_real_form(self):
        from streamlit.testing.v1 import AppTest

        code = """import streamlit as st
from app.sims.views.transaction_ledger_views import view_sales
st.session_state.current_room = 'fixture'
result = view_sales()
if result['final']:
    st.session_state['result_meta'] = result['meta']
    st.dataframe(result['df_display'])
"""
        with (
            patch.object(
                ledger.common,
                "query_scope",
                return_value={"company_id": 1, "user_id": "u", "epoch": 1},
            ),
            patch.object(
                ledger.common,
                "execute_bound_select",
                return_value=pd.DataFrame([], dtype=object),
            ) as read,
        ):
            at = AppTest.from_string(code).run()
            self.assertFalse(list(at.exception))
            read.assert_not_called()
            next(field for field in at.text_input if field.label == "거래처코드").input(
                "00A"
            )
            next(btn for btn in at.button if btn.label == "조회").click().run()
            self.assertFalse(list(at.exception))
            read.assert_called_once()
            self.assertIn("00A", read.call_args.args[1])
            self.assertEqual(
                at.session_state["result_meta"]["result_status"], "no_data"
            )
            self.assertEqual(
                at.session_state["result_meta"]["source_room_id"], "fixture"
            )

    def test_form_candidate_to_chat_history_and_excel(self):
        from streamlit.testing.v1 import AppTest
        from app.services import ssai_auth_service

        code = """import streamlit as st
from app.sims.views.transaction_ledger_views import view_sales
from app.ui import chat_middleware as chat, sims_panel as panel
ss = st.session_state
ss.current_room = 'fixture'
ss['__chat_rendered_sims_keys_this_run'] = set()
result = view_sales()
if result['final']:
    panel._apply_panel_display_limit_to_payload(result)
    ss['ledger_output'] = result
    assert chat.push_sims_result_to_chat(result, result['action'])
if ss.get('__chat_history'):
    item = (ss['__chat_pending_items'].pop() if ss['__chat_pending_items']
            else ss['__chat_history'][-1])
    chat._render_chat_item_body(item)
"""
        scope = {"company_id": 4, "user_id": "u", "epoch": 1}
        big = 999999999999999999
        frame = pd.DataFrame([dict(self.rows[0], supply=big), *self.rows[1:]], dtype=object)
        conn = MagicMock()
        cursor = conn.cursor.return_value
        cursor.fetchmany.return_value = [("501FX", "표본", ""), ("502FX", "표본2", "")]
        with (
            patch.object(ledger.common, "query_scope", return_value=scope),
            patch.object(ledger.common, "calendar_month_period", return_value=("20261029", "20261129")),
            patch.object(ssai_auth_service, "connect_company_db", return_value=conn),
            patch.object(ledger.common, "execute_bound_select", return_value=frame) as read,
            patch.object(chat.st, "download_button", return_value=False) as download_button,
        ):
            at = AppTest.from_string(code, default_timeout=30).run()
            def field(label):
                return next(w for w in at.text_input if w.label == label)

            def button(label):
                return next(w for w in at.button if w.label == label)

            field("거래처명").input("표본")
            button("후보검색").click().run()
            read.assert_not_called()
            sql, *args = cursor.execute.call_args.args
            self.assertIn("%표본%", args)
            self.assertIn("'50000'", sql)
            select = next(w for w in at.selectbox if w.label == "거래처 후보선택")
            select.select("502FX | 표본2")
            for run, mode in enumerate(ledger.MODES[:2], 1):
                at.radio[0].set_value(mode)
                button("조회").click().run()
                self.assertFalse(list(at.exception))
                self.assertTrue(any(
                    call.args[0].endswith("EXCEL 저장")
                    for call in download_button.call_args_list
                ))
                self.assertTrue(any(w.label == "LLM 분석" for w in at.button))
                self.assertEqual(len(at.dataframe), 1, [w.value for w in at.caption])
                self.assertEqual(len(at.metric), 6)
                self.assertIn("502FX", read.call_args.args[1])
                self.assertEqual(read.call_count, run)
                out = at.session_state["ledger_output"]
                self.assertEqual(next(m.value for m in at.metric if m.label == "잔액"),
                                 f"{out['df'].iloc[-1]['잔고']:,}")
                self.assertIn(f"회사 4 · 전체 출력 {len(out['df'])}행", out["meta"]["query_summary"])
                excel = xlsx_rows(out)
                view = at.dataframe[0].value
                self.assertEqual(len(view), len(excel))
                self.assertFalse({"거래처코드", "거래처명"} & set(view))
                self.assertTrue({"거래처코드", "거래처명"} <= set(excel[0]))
                for col in set(out["meta"]["exact_columns"] + out["meta"]["integer_columns"]) & set(view):
                    source_col = "발생액" if col in {"매출액", "매입액"} else col
                    self.assertEqual(view[col].tolist(), [
                        "" if row[source_col] is None else format(int(row[source_col]), ",d") for row in excel
                    ], col)
                download_button.reset_mock()
                at.run()
                self.assertFalse(list(at.exception))
                pd.testing.assert_frame_equal(at.dataframe[0].value, view)
                self.assertTrue(any(
                    call.args[0].endswith("EXCEL 저장")
                    for call in download_button.call_args_list
                ))
                self.assertTrue(any(w.label == "LLM 분석" for w in at.button))
                self.assertEqual(read.call_count, run)
            field("거래처코드").input("501FX")
            button("후보검색").click().run()
            self.assertTrue({"501FX", "%표본2%"}.issubset(cursor.execute.call_args.args[1:]))
            self.assertEqual(next(w for w in at.selectbox if w.label == "거래처 후보선택").value, "")
            button("조회").click().run()
            self.assertTrue({"501FX", "%표본2%"}.issubset(read.call_args.args[1]))
            field("거래처명").input("")
            button("후보검색").click().run()
            self.assertIn("501FX", cursor.execute.call_args.args[1:])
            self.assertNotIn("%표본%", cursor.execute.call_args.args[1:])
            purchase = AppTest.from_string(code.replace("view_sales", "view_purchase"), default_timeout=30).run()
            next(w for w in purchase.text_input if w.label == "거래처코드").input("001FX")
            cursor.fetchmany.return_value = [("001FX", "표본", "")]
            next(w for w in purchase.button if w.label == "후보검색").click().run()
            self.assertIn("'3ZZZZ'", cursor.execute.call_args.args[0])
            read.return_value = pd.DataFrame([
                sample("month", "202609", 0, "50", 100),
                sample("payment", "20261102", 3, "51", paid=24),
            ], dtype=object)
            next(w for w in purchase.button if w.label == "조회").click().run()
            self.assertFalse(list(purchase.exception))
            self.assertEqual(purchase.dataframe[0].value.iloc[-1]["잔고"], "76")
            purchase.run()
            self.assertEqual(purchase.dataframe[0].value.iloc[-1]["잔고"], "76")

    def test_archived_exact_records_and_invalid_cells(self):
        from app.ui.sims_table_display import build_sims_table_display_config
        rows = [["", None], [0, -3], [" ", 999999999999999999], [None, ""]]
        meta = {"exact_columns": ["금액"], "integer_columns": ["순번"]}
        with patch.object(chat.st, "session_state", {}):
            for key in ("item", "meta"):
                records = dict(columns=["순번", "금액"], records=rows)
                item = records if key == "item" else {}
                m = dict(meta, **(records if key == "meta" else {}))
                df, source = chat._lookup_sims_table_payload_for_render(item, m)
                self.assertEqual(source, key + ".records")
                shown, *_ = build_sims_table_display_config(df, meta=m)
                self.assertEqual(shown["순번"].tolist(), ["", "0", "", ""])
                self.assertEqual(shown["금액"].tolist(), ["", "-3", "999,999,999,999,999,999", ""])
            with self.assertRaises(ValueError):
                build_sims_table_display_config(pd.DataFrame({"금액": [1.25]}), meta=meta)

    def test_menu_and_no_nlq(self):
        self.assertEqual(
            registry.menu_targets(business_group="장부관리"),
            ("입출금", "어음", "담보", "매출처", "매입처"),
        )
        for title in ledger.TITLES.values():
            f, a = registry.get_action_spec(title)
            self.assertTrue(f.nlq_enabled)
            self.assertTrue(chat._result_analysis_enabled(title))
            self.assertTrue(f.scope_bound)
            self.assertEqual(f.required_permission, "IO_READ")
            for fn in (a.service_function, a.view_function, a.export_function):
                self.assertTrue(callable(registry.resolve_dotted_callable(fn)))
        self.assertEqual(registry.registry_completeness_errors(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
