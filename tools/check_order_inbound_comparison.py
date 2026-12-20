"""DB-free integration checks for the order/receipt comparison panel."""
import csv
from decimal import Decimal as D
from io import BytesIO, StringIO
from pathlib import Path
import sys
from unittest import TestCase, main
from unittest.mock import patch

import pandas as pd
from openpyxl import load_workbook
from streamlit.testing.v1 import AppTest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import order_inbound_comparison as c
from app.sims.views import order_inbound_comparison as view
from app.sims.meta.erp_table_feature_registry import iter_action_specs
from app.ui import chat_middleware as chat
from app.ui.sims_table_display import build_sims_table_display_config, render_sims_table


P = dict(date_from="20261201", date_to="20261231", mode="집계")
SCOPE = dict(company_id=901, user_id="fixture", epoch="1")


def event(side, seq, **kwargs):
    row = dict(src=side, txn="20261203", vendor="20202", product="00509", site="50001",
               seq=str(seq), sub="1" if side == "O" else "", status_cd="3" if side == "O" else "001",
               qty=1, bonus=0, price=9000 if side == "O" else 9200, received=0 if side == "O" else None,
               supply=None, vat=None, ref_day="", ref_seq="", ref_sub="",
               product_name="가상품목", spec="1", vendor_name="실거래", site_name="적용",
               maker="21376", maker_name="제약", supplier="00990", supplier_name="기본",
               group_name="그룹", division_name="구분", class_name="분류",
               d1="20261215", p1=1100, d2="20261201", p2=1000, factor=10, unit_name="병", pack="10")
    return dict(row, **kwargs)


def fixture():
    return pd.DataFrame([
        event("O", 1, qty=2), event("O", 2, txn="20261216", price=9900),
        event("I", 11, ref_day="20261203", ref_seq="1", ref_sub="1", supply=8364, vat=836),
        event("I", 12, ref_day="20261203", ref_seq="1", ref_sub="1", supply=8363, vat=836),
        event("I", 13, txn="20261216", price=9900),
        event("O", 3, product="00002", bonus=3),
        event("I", 14, product="00003", ref_day="20261125", ref_seq="8", ref_sub="3"),
    ], dtype=object)


class Comparison(TestCase):
    def test_union_and_independent_totals(self):
        a = c.project(fixture(), P)
        d = c.project(fixture(), dict(P, mode="상세"))
        self.assertEqual((len(a), len(d)), (3, 7))
        first = a.iloc[0]
        self.assertEqual(list(first[c.COUNTS]), [2, 3])
        self.assertEqual(list(first[["발주수량", "입고수량", "발주금액", "입고금액"]]), [3, 3, 27900, 28300])
        self.assertEqual(first["평균 발주단가"], 9300)
        self.assertEqual(first["평균 입고단가"], D("9433.333333"))
        self.assertEqual(first["입고 DC율(%)"], D("8.709677"))
        self.assertEqual(list(first[c.DIFF]), [0, D("133.333333"), 400, D("-1.290323")])
        self.assertEqual(list(d["DC율(%)"])[:5], [10, 10, 8, 8, 10])
        self.assertEqual(first["매입처(발주처)코드"], "20202")
        self.assertEqual(first["기본 발주처코드"], "00990")
        self.assertEqual(d.iloc[2]["장부총액"], 9200)
        self.assertEqual(d.iloc[3]["장부총액-입고금액"], -1)
        self.assertEqual(d.iloc[0]["연결입고건수"], 2)
        self.assertEqual(d.iloc[4]["연결 상태"], "발주 참조 없음")
        self.assertEqual(d.iloc[-1]["연결 상태"], "기간 외 참조")
        self.assertEqual(d.iloc[-1]["원발주일자"], "")
        self.assertIsNone(a.iloc[1]["입고수량"])
        self.assertIsNone(a.iloc[2]["발주금액"])
        self.assertIsNone(a.iloc[1]["금액 차이"])
        for label in c.SIDES:
            for suffix in ("수량", "할증수량", "금액"):
                self.assertEqual(a[label + suffix].sum(), d[label + suffix].sum())

    def test_keys_and_filters(self):
        p = c.normalize(dict(P, exact_product_codes=["00509", "00990", "00509"],
                             groups=["01", "02"], classes=["01", "02"], divisions=["01", "02"],
                             manufacturer_codes=["21376"], order_vendor_codes=["00990"], physic_nm="예시"))
        sql, binds = c.build_select(p, 77)
        self.assertEqual(sql.count("?"), len(binds))
        self.assertIn("TOP (78)", sql)
        self.assertIn("I.Rd11_Fin_Unit_Cost", sql)
        self.assertNotIn("I.Rd11_Unit_Cost", sql)
        self.assertNotIn("21376", sql)
        self.assertIn("P.Rd04_Ven_Cd IN (?)", sql)
        self.assertIn("P.Rd04_Orven_Cd IN (?)", sql)
        self.assertEqual(binds[:4], [P["date_from"], P["date_to"], "00509", "00990"])
        self.assertEqual(binds[:4], binds[4:8])
        for code in ("0013", "0004", "0028", "21376", "%예시%"):
            self.assertIn(code, binds)
        for _, _, field in c.CLASSIFICATIONS.values():
            self.assertIn(f"P.Rd04_Physic_{field}_Gcode = ?", sql)
            self.assertIn(f"P.Rd04_Physic_{field} IN (?,?)", sql)
        for extra in (dict(exact_product_codes=["509"]), dict(date_to="20261131"),
                      dict(manufacturer_codes=[]), dict(date_to="20260101")):
            with self.assertRaises(ValueError):
                c.normalize(dict(P, **extra))

    def test_unmatched_partial_and_excluded(self):
        frame = pd.DataFrame([
            event("O", 1, qty=5), event("O", 1, sub="2"),
            event("I", 1, ref_day="20261203", ref_seq="1", ref_sub="1"),
            event("O", 2, status_cd="9"), event("I", 2, status_cd="101"),
            event("I", 3, site="", ref_day="20261203", ref_seq="1", ref_sub="1"),
            event("O", 4, site="")], dtype=object)
        a = c.project(frame, P)
        self.assertEqual(len(a), 3)
        self.assertEqual(a.attrs["excluded"], 2)
        self.assertEqual(list(a.iloc[0][["발주횟수", "발주수량", "입고수량"]]), [1, 6, 1])
        d = c.project(frame, dict(P, mode="상세"))
        self.assertIn("부분", d.iloc[0]["연결 상태"])
        self.assertEqual(d.iloc[5]["연결 상태"], "연결 미확정")
        self.assertTrue(pd.isna(d.iloc[5]["원발주순번"]))
        with self.assertRaises(ValueError):
            c.project(pd.concat([frame, frame]), P)

    def test_nullable_sequences_after_matching(self):
        records = []
        for n in ("10", "002", "100", "1"):
            records.extend([event("O", n, sub=n), event("I", n, ref_day="20261203", ref_seq=n, ref_sub=n)])
        records.append(event("I", 3, ref_day="20261203", ref_seq="2", ref_sub="002"))
        p = dict(P, mode="상세")
        frame = c.project(pd.DataFrame(records), p)
        self.assertEqual(frame.iloc[-1]["연결 상태"], "연결 미확정")
        self.assertEqual(frame.iloc[1]["연결 상태"], "연결입고")
        view, cfg, *_ = build_sims_table_display_config(frame, meta=c.display_meta(frame, True))
        for name in c.SEQUENCES:
            self.assertEqual(str(frame[name].dtype), "Int64")
            self.assertEqual(str(view[name].dtype), "Int64")
            self.assertEqual(cfg[name]["alignment"], "right")
            self.assertEqual(view[name].iloc[:8].dropna().sort_values().unique().tolist(), [1, 2, 10, 100])
        self.assertEqual(view["입고수불"].iloc[1], "001")
        self.assertEqual(view["제품코드"].iloc[0], "00509")
        for invalid in ("1.5", "1A", "NaN", "1e3"):
            with self.assertRaisesRegex(ValueError, "순번"):
                c.project(pd.DataFrame([event("O", invalid)]), p)

    def test_visible_autosize_not_page_maximum(self):
        head = pd.DataFrame({"거래처명": ["  AB  제약  "] * 15})
        page = pd.concat([head, pd.DataFrame({"거래처명": ["긴이름"*20]*285})], ignore_index=True)
        def width(df):
            return build_sims_table_display_config(df)[1]["거래처명"]["width"]
        self.assertEqual(width(head), width(page))
        self.assertGreater(width(page.iloc[::-1]), width(head))
        self.assertLessEqual(width(page.iloc[::-1]), 280)
        self.assertEqual(page.iloc[0, 0], "  AB  제약  ")

    def test_invalid_prices_and_cutover(self):
        for invalid in (dict(txn="20261130"), dict(factor=0), dict(p2=0), dict(p2=None),
                        dict(d2="20261235"), dict(d1="20261201"), dict(price=None)):
            df = pd.DataFrame([event("I", 1), event("I", 2, **invalid)], dtype=object)
            row = c.project(df, P).iloc[0]
            self.assertIsNone(row["입고 DC율(%)"])
            self.assertTrue(row["입고 DC 사유"])
        df = pd.DataFrame([event("O", 1), event("I", 2, txn="20261215", price=9900)], dtype=object)
        self.assertEqual(c.project(df, P).iloc[0]["DC율 차이(%p)"], 0)

    def test_ownership_and_limits(self):
        self.assertIn(c.ACTION, [a.action for f, a in iter_action_specs(nlq_only=True)])
        self.assertEqual(c.query.scoped_action(c.ACTION), "IO_READ")
        with patch.object(c.query, "execute_bound_select", return_value=fixture()) as read, \
             patch.object(c.query, "query_scope", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                c.get_result(P)
            read.assert_not_called()
        with patch.object(c.query, "execute_bound_select", return_value=fixture()) as read, \
             patch.object(c.query, "query_scope", side_effect=[SCOPE, PermissionError]) as check:
            with self.assertRaises(PermissionError):
                c.get_result(P)
            self.assertEqual(read.call_args.kwargs["company_id"], 901)
            self.assertEqual(check.call_args.kwargs["expected"], SCOPE)
        with patch.object(c.query, "execute_bound_select", return_value=fixture()), \
             patch.object(c.query, "query_scope", return_value=SCOPE), patch.object(c.query, "export_top", return_value=2):
            with self.assertRaises(ValueError):
                c.get_result(P)

    def test_company_classification_and_download_denial(self):
        def codes(sql, args, *, company_id):
            self.assertEqual(args, ("0013", "0004", "0028"))
            return pd.DataFrame([("0013", "01", str(company_id)), ("0028", "01", "분류")])

        with patch.object(c.query, "execute_bound_select", side_effect=codes), \
             patch.object(c.query, "query_scope", return_value=SCOPE):
            for company in (901, 902):
                options = view._options(dict(SCOPE, company_id=company))
                self.assertEqual(options["0013"]["01"], str(company))
                self.assertEqual(options["0028"]["01"], "분류")
        with patch.object(c.query, "query_scope", side_effect=PermissionError), \
             patch.object(c.query, "execute_bound_select") as read:
            with self.assertRaises(PermissionError):
                c.get_export_df(P, expected_scope=SCOPE)
            read.assert_not_called()
            self.assertFalse(c.query.allow_result(c.ACTION, {"query_scope": SCOPE}, export=True))
        with patch.object(view, "get_current_company_id", return_value=902), \
             patch.object(view, "query_scope", return_value=SCOPE), patch.object(view, "_options") as load:
            self.assertFalse(view.view_order_inbound_comparison()["final"])
            load.assert_not_called()

    def test_panel_bridge_empty_is_not_previous(self):
        from app.ui import sims_panel
        state = {}
        with patch.object(c.query, "query_scope", return_value=SCOPE), \
             patch.object(c.query, "execute_bound_select", side_effect=[fixture(), fixture().iloc[:0]]), \
             patch.object(sims_panel.st, "session_state", state), \
             patch.object(sims_panel, "_panel_current_company_stamp", return_value={"company_id": "901"}):
            for submission in ("first", "empty"):
                payload = c.get_result(P)
                payload["meta"]["_panel_submission_id"] = submission
                sims_panel._store_panel_final_payload_for_chat(payload, c.ACTION, submission_id=submission)
                stored = state["__sims_last_final_payload_for_chat"]
                if submission == "first":
                    previous = stored
                else:
                    self.assertEqual(stored["meta"]["result_status"], "no_data")
                    self.assertNotIn("df", stored)
                    self.assertEqual(len(previous["df"]), 3)
                    self.assertNotEqual(stored["meta"]["_panel_source_sig"], previous["meta"]["_panel_source_sig"])

    def test_panel(self):
        with patch.object(view, "get_current_company_id", return_value=901), \
             patch.object(view, "query_scope", return_value=SCOPE), \
             patch.object(view, "resolve_supplier_vendor_codes", return_value=[dict(code="21376", name="가상")]), \
             patch.object(view, "_options", return_value={g: {"01": "A", "02": "B"}
                          for _, g, _ in c.CLASSIFICATIONS.values()}), \
             patch.object(c.query, "query_scope", return_value=SCOPE), \
             patch.object(c.query, "execute_bound_select", return_value=fixture()) as read:
            at = AppTest.from_string(
                "import streamlit as st\nfrom app.sims.views.order_inbound_comparison import view_order_inbound_comparison\n"
                "st.session_state.output = view_order_inbound_comparison()").run()
            self.assertFalse(at.exception)
            read.assert_not_called()
            at.text_input[0].set_value("21376").run()
            self.assertFalse(at.exception)
            next(w for w in at.multiselect if w.label == "제품분류").set_value(["01", "02"])
            at.text_input[-1].set_value("00509,00990")
            at.button[0].click().run()
            self.assertFalse(at.exception)
            result = at.session_state["output"]
            self.assertTrue(result["final"])
            self.assertEqual(result["params"]["manufacturer_codes"], ["21376"])
            self.assertEqual(result["params"]["classes"], ["01", "02"])
            self.assertEqual(result["params"]["exact_product_codes"], ["00509", "00990"])
            self.assertEqual(result["params"]["mode"], "집계")
            chat._attach_sims_response_timing(result, {})
            meta = result["meta"]
            self.assertNotIn(meta["query_summary"], meta["summary_md"])
            header = chat._build_sims_result_header_view(result, meta, result["df"])
            self.assertIn("소요시간", header["line2"])
            self.assertIn("응답완료", str(header["details"]))
            self.assertIn("집계 제외", str(header["details"]))
            self.assertIn("유상 기준", str(header["details"]))
            self.assertEqual(header["line2"].count("조회조건:"), 1)
            timing = meta["response_completed_at"], meta["elapsed_ms"]
            chat._attach_sims_response_timing(result, {})
            self.assertEqual(timing, (result["meta"]["response_completed_at"], result["meta"]["elapsed_ms"]))
            at.selectbox[0].select("상세").run()
            at.button[0].click().run()
            self.assertEqual(len(at.session_state["output"]["df"]), 7)
            self.assertEqual(read.call_count, 2)

    def test_accumulated_candidates_and_scope(self):
        scope = dict(SCOPE)
        def lookup(text, mode, **kwargs):
            return [dict(code=k, name=k) for k in {"a":["00001","21376"], "b":["21376","00002"], "c":["00990"]}.get(text, [])]
        with patch.object(view, "get_current_company_id", side_effect=lambda:scope["company_id"]), \
             patch.object(view, "query_scope", side_effect=lambda *a, **kw:dict(scope)), \
             patch.object(view, "resolve_supplier_vendor_codes", side_effect=lookup) as look, \
             patch.object(view, "_options", return_value={g:{} for _, g, _ in c.CLASSIFICATIONS.values()}), \
             patch.object(c.query, "query_scope", return_value=SCOPE), \
             patch.object(c.query, "execute_bound_select", return_value=fixture()) as read:
            app = AppTest.from_string(
                "import streamlit as st\nfrom app.sims.views.order_inbound_comparison import view_order_inbound_comparison\n"
                "st.session_state.output = view_order_inbound_comparison()").run()
            for i in (0,1):
                app.text_input[i].set_value("a").run()
                app.text_input[i].set_value("b").run()
                self.assertEqual(app.multiselect[i].value, ["00001","21376","00002"])
                app.multiselect[i].set_value(["00001","00002"]).run()
                app.text_input[i].set_value("c").run()
                self.assertEqual(app.multiselect[i].value, ["00001","00002","00990"])
            app.button[0].click().run()
            self.assertFalse(app.exception)
            for k in ("manufacturer_codes","order_vendor_codes"):
                self.assertEqual(app.session_state["output"]["params"][k], ["00001","00002","00990"])
            app.text_input[0].set_value("").run()
            self.assertEqual(app.multiselect[0].value, ["00001","00002","00990"])
            app.multiselect[0].set_value([]).run()
            app.text_input[1].set_value("전체").run()
            self.assertEqual(len(app.multiselect),3)
            app.text_input[0].set_value("a").run()
            scope["company_id"] += 1
            app.run()
            self.assertFalse(app.exception)
            self.assertEqual(len(app.multiselect),3)
            self.assertEqual(look.call_count,7)
            read.assert_called_once()

    def test_trim_after_grouping(self):
        raw = fixture()
        raw["product_name"] = "  Test  Name " + " "*72
        raw["site_name"] = "  site  "
        raw["class_name"] = " class "
        saved = raw.copy()
        for mode in ("집계", "상세"):
            frame = c.project(raw, dict(P,mode=mode))
            base = c.project(fixture(), dict(P,mode=mode))
            changed = ["제품명", "재고적용처명", "제품분류"]
            pd.testing.assert_frame_equal(frame.drop(columns=changed), base.drop(columns=changed))
            self.assertEqual(frame[changed].iloc[0].tolist(), ["Test  Name", "site", "class"])
        pd.testing.assert_frame_equal(raw,saved)

    def test_shared_trim_and_export_boundaries(self):
        from app.services.utils import trim_result_text
        from app.ui import sims_panel
        from datetime import date
        values = ["  A  B ", None, float("nan"), 0, D("1.234567890123456789"), date(2026, 12, 1)]
        mixed = pd.DataFrame({"혼합": values}, dtype=object)
        trimmed = trim_result_text(mixed)["혼합"]
        self.assertEqual(trimmed.iloc[0], "A  B")
        self.assertIsNone(trimmed.iloc[1])
        self.assertTrue(pd.isna(trimmed.iloc[2]))
        self.assertEqual(trimmed.iloc[3:].tolist(), values[3:])
        frame = pd.DataFrame({"제품코드":[" 001 "], "제품명":["  =1+1  "], "재고수량":[0]})
        for meta in ({"current_stock_query":True}, {"exact_columns":["재고수량"]}, {}):
            shown, *_ = build_sims_table_display_config(frame, meta=meta)
            self.assertEqual(shown["제품명"].iloc[0], "=1+1")
            self.assertEqual(shown["제품코드"].iloc[0], "001")
        text, excel = chat._make_table_downloads(frame)
        self.assertIn("001,=1+1,0", text.getvalue().decode("utf-8-sig"))
        for buf in (excel, BytesIO(sims_panel._xlsx_bytes(trim_result_text(frame)))):
            sheet = load_workbook(buf)["SIMS"]
            self.assertEqual([x.value for x in sheet[2]], ["001","=1+1",0])
            self.assertEqual(sheet["B2"].data_type, "s")
        self.assertEqual(frame.iloc[0,0], " 001 ")

    def test_full_summary_and_day_projection(self):
        for mode in ("집계", "상세"):
            with patch.object(c.query, "query_scope", return_value=SCOPE), \
                 patch.object(c.query, "execute_bound_select", return_value=fixture()) as read, \
                 patch.dict("os.environ", {"SIMS_PANEL_DISPLAY_MAX_ROWS": "2"}):
                result = c.get_result(dict(P, mode=mode))
            read.assert_called_once()
            meta = result["meta"]
            header = chat._build_sims_result_header_view({"action":c.ACTION}, meta, result["df_display"])
            self.assertEqual(len(header["order_cards"]), 10)
            m = meta["comparison_metrics"]
            self.assertEqual([m[k] for k in ("rows","both","orders_only","receipts_only","lower")], [3,1,1,1,1])
            if mode == "집계":
                expected = m
            else:
                self.assertEqual(m, expected)
                df = result["df"]
                shown = build_sims_table_display_config(df, meta=meta)[0]
                self.assertEqual(shown["일자"].tolist(), (df["발주일자"] + df["입고일자"]).tolist())
        df = c.project(fixture(), P)
        df.loc[0, "DC율 차이(%p)"] = None
        self.assertEqual(c.comparison_metrics(df)["same"], 0)

    def test_numeric_sort_and_signed_difference(self):
        raw = pd.DataFrame([event("O", 1), event("I", 2, site="50002")], dtype=object)
        with patch.object(c.query, "query_scope", return_value=SCOPE), \
             patch.object(c.query, "execute_bound_select", return_value=raw):
            result = c.get_result(P)
        df, meta = result["df"], result["meta"]
        self.assertEqual(set(df["재고적용처코드"]), {"50001", "50002"})
        self.assertTrue(df[c.DIFF].isna().all().all())
        df = pd.concat([df]*3, ignore_index=True)
        col = c.DIFF[-1]
        df[col] = [D("-0.01"), D("0.01"), None, D("0"), D("-0.0049"), D("0.0049")]
        df["발주수량"] = [2, 10, 1100, 0, -1, None]
        df.at[0, "발주금액"] = D("9876543210")
        original = df.copy()
        shown, cfg, *_ = build_sims_table_display_config(df, meta=meta)
        pd.testing.assert_frame_equal(df, original)
        for asc in (False, True):
            values = shown.sort_values("발주수량", ascending=asc)["발주수량"]
            self.assertEqual(list(values.dropna()), sorted([-1, 0, 2, 10, 1100], reverse=not asc))
            self.assertTrue(pd.isna(values.iloc[-1]))
        self.assertEqual(cfg[col]["type_config"]["format"], "%,.2f")
        self.assertIsNone(cfg[col]["type_config"].get("step"))
        self.assertEqual(cfg["발주금액"]["type_config"]["format"], "%,.0f")
        self.assertGreaterEqual(cfg["발주금액"]["width"], 130)
        self.assertTrue(75 <= cfg["발주횟수"]["width"] <= 105)
        styler = chat._build_io_display_styler(shown, prepared_exact_columns=set(meta["decimal_columns"]),
                                              highlight_difference_columns=(col,))
        css = styler._compute().ctx
        with patch.object(chat.st, "dataframe") as show:
            render_sims_table(df, meta=meta)
            self.assertEqual(show.call_args.kwargs["placeholder"], "")
            fast_css = show.call_args.args[0]._compute().ctx
            render_sims_table(df.iloc[2:], meta=meta)
            self.assertIsInstance(show.call_args.args[0], pd.DataFrame)
        for i in range(len(df)):
            styles = dict(css[i, shown.columns.get_loc(col)])
            self.assertEqual(styles.get("background-color") == "#fff2cc", i in (0, 1))
            self.assertEqual(styles.get("color") == "#d92d20", i == 0)
            for key in ("background-color", "color"):
                self.assertEqual(dict(fast_css[i, shown.columns.get_loc(col)]).get(key), styles.get(key) if i < 2 else None)

    def test_chat_export(self):
        for mode in ("집계", "상세"):
            with patch.object(c.query, "query_scope", return_value=SCOPE), \
                 patch.object(c.query, "execute_bound_select", return_value=fixture()) as read, \
                 patch.dict("os.environ", {"SIMS_PANEL_DISPLAY_MAX_ROWS": "2"}), \
                 patch.object(chat, "_select_sims_analysis_ctx_for_table", return_value=({}, "")), \
                 patch.object(chat, "_render_sims_result_actions_fragment") as render, \
                 patch.object(chat.st, "session_state", {}):
                result = c.get_result(dict(P, mode=mode))
                full, meta = result["df"], result["meta"]
                self.assertEqual(len(result["df_display"]), 2)
                shown, config, *_ = build_sims_table_display_config(result["df_display"], meta=meta)
                self.assertTrue(config["제품코드"]["pinned"])
                self.assertTrue(config["제품명"]["pinned"])
                self.assertEqual(shown["제품코드"].iloc[0], "00509")
                if mode == "상세":
                    self.assertEqual(shown.columns[6:8].tolist(), ["원천", "일자"])
                    self.assertTrue(all(config[k]["pinned"] for k in shown.columns[:7]))
                    self.assertFalse(set(shown) & {"발주일자", "입고일자", "DC 사유"})
                    self.assertEqual(shown["일자"].tolist(), full["발주일자"].iloc[:2].tolist())
                    for name in ("발주상태", "입고수불", *c.REFERENCE_CODES):
                        self.assertEqual(config[name]["type_config"]["type"], "text")
                self.assertFalse(set(shown) & {"발주 DC 사유", "입고 DC 사유", "장부 대사"})
                self.assertIn("장부 대사", full)
                self.assertEqual(list(shown.columns[:6]), ["순번", "제품코드", "제품명", "규격", "매입처(발주처)명", "재고적용처명"])
                for frame in (shown, full):
                    self.assertEqual(list(frame.columns[-4:]), c.REFERENCE_CODES)
                for col in meta["exact_columns"] + meta["decimal_columns"]:
                    self.assertTrue(pd.api.types.is_numeric_dtype(shown[col]), col)
                    self.assertEqual(config[col]["alignment"], "right")
                    self.assertEqual(config[col]["type_config"]["type"], "number")
                chat._render_sims_result_actions_lazy(key_suffix=mode, download_df=full,
                    csv_name="x.csv", xlsx_name="x.xlsx", prompt="", clicked_action=c.ACTION, clicked_meta=meta)
                read.assert_called_once()
                files = render.call_args.kwargs
                data = list(csv.DictReader(StringIO(files["csv_bytes"].decode("utf-8-sig"))))
                sheet = load_workbook(BytesIO(files["excel_bytes"])).active
                self.assertEqual(len(data), len(full))
                self.assertEqual(sheet.max_row, len(full)+1)
                self.assertEqual(sheet["A2"].value, "00509")
                for n, row in enumerate(full.to_dict("records"), start=2):
                    for j, (key, v) in enumerate(row.items(), start=1):
                        cell, csv_value = sheet.cell(n, j).value, data[n-2][key]
                        if v is None or v == "":
                            self.assertIsNone(cell)
                            self.assertEqual(csv_value, "")
                        elif isinstance(v, (D, int)):
                            self.assertEqual(sheet.cell(n, j).data_type, "n", key)
                            if key in c.SEQUENCES:
                                self.assertEqual(sheet.cell(n, j).number_format, "#,##0")
                            self.assertEqual(D(str(cell)), v)
                            self.assertEqual(D(csv_value), v)
                        elif key.endswith("일자"):
                            self.assertEqual(sheet.cell(n, j).data_type, "d")
                            self.assertEqual(cell.strftime("%Y-%m-%d"), v)
                            self.assertEqual(csv_value, v)
                        else:
                            self.assertEqual(cell, v)
                            self.assertEqual(csv_value, v)
                if mode == "집계":
                    self.assertEqual(shown.iloc[0]["평균 입고단가"], 9433.333333)
                    self.assertTrue(pd.isna(shown.iloc[1]["입고수량"]))


if __name__ == "__main__":
    main()
