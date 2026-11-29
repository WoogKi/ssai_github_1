"""Offline transaction report contracts. Execute generated SQL over synthetic records."""

from datetime import date
from io import BytesIO
from pathlib import Path
import re
import sqlite3
import sys
import unittest
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import erp_table_query_service as common
from app.services import transaction_reports as reports
from app.services.payment_nlq import match_payment, parse_payment
from app.ui.current_table_followups.generic import _exact_role_result
from tools import check_payment_chat_runtime as chat_runtime

DAY = date(2026, 11, 28)


def portable_sql(sql):
    """SQLite has no APPLY; expand each scalar projection with the same predicates/binds."""
    idx = iter(range(1, sql.count("?") + 1))
    sql = re.sub(r"\?", lambda _: "?" + str(next(idx)), sql)
    top = re.match(r"SELECT TOP \((\d+)\)", sql)
    sql = "SELECT" + sql[top.end() :] + " LIMIT " + top[1]
    subs = []
    for pat, fn in (
        (
            r"CROSS APPLY \(VALUES \((NULLIF\(.*?\)), CONVERT\(date, (\?\d+), 112\)\)\) Ref\(raw_day, as_of_day\)",
            lambda m: [("Ref.raw_day", m[1]), ("Ref.as_of_day", "iso(" + m[2] + ")")],
        ),
        (
            r"CROSS APPLY \(VALUES \(CONVERT\(int,(CASE WHEN .*? END)\)\)\) Yr\(n\)",
            lambda m: [("Yr.n","CAST(("+m[1]+") AS INTEGER)")],
        ),
        (
            r"CROSS APPLY \(VALUES \((CASE WHEN .*? END)\)\) Due\(day_value\)",
            lambda m: [("Due.day_value", "(" + m[1] + ")")],
        ),
        (
            r"CROSS APPLY \(SELECT (CASE WHEN .*? END)\) Parent\(hit\)",
            lambda m: [("Parent.hit", "(" + m[1] + ")")],
        ),
        (
            r"OUTER APPLY \((SELECT COUNT_BIG\(\*\).*?)\) (C\d{3})",
            lambda m: [(m[2] + ".cnt", "(" + m[1] + ")")],
        ),
    ):
        for m in list(re.finditer(pat, sql)):
            subs.extend(fn(m))
            sql = sql.replace(m[0], "")
    for token, expr in reversed(subs):
        sql = sql.replace(token, expr)
    return (
        sql.replace("dbo.", "")
        .replace("COUNT_BIG(", "COUNT(")
        .replace("N'", "'")
        .replace("LEN(", "length(")
        .replace("NOT LIKE '%[^0-9]%'", "NOT GLOB '*[^0-9]*'")
        .replace("LEFT(", "lft(").replace("RIGHT(", "rgt(")
        .replace(",112)", ")")
        .replace("CONVERT(char(8), ", "compact(")
        .replace("CONVERT(char(7),", "monthof(")
        .replace(",126)", ")")
    )


class Contracts(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:", check_same_thread=False)
        self.addCleanup(self.db.close)

        def iso(v):
            try:
                return date.fromisoformat(str(v)).isoformat()
            except ValueError:
                return None

        self.db.create_function("iso", 1, iso)
        self.db.create_function("ISDATE",1,lambda v: int(iso(v) is not None))
        self.db.create_function("lft",2,lambda v,n: v[:n] if v else v)
        self.db.create_function("rgt",2,lambda v,n: v[-n:] if v else v)
        self.db.create_function("STUFF",4,lambda v,i,n,s: v[:i-1]+s+v[i-1+n:] if v else v)
        self.db.create_function(
            "compact", 1, lambda v: v.replace("-", "") if v else None
        )
        self.db.create_function("monthof", 1, lambda v: v[:7] if v else None)
        self.db.executescript("""
            CREATE TABLE Rddbc030(Rd03_Ven_Cd,Rd03_Ven_Nm,Rd03_Sales_Man);
            INSERT INTO Rddbc030 VALUES ('A','가상A','001'),('B','가상B','002'),('C','가상C',''),('D','가상D','007');
            CREATE TABLE Rddbc060(Rd06_User_Cd,Rd06_User_Nm);
            INSERT INTO Rddbc060 VALUES ('001','동명'),('002','동명');
            CREATE TABLE Rddbc010(Rd01_Tcode,Rd01_Gcode,Rd01_Hnm);
        """)
        for t, spec in reports.SOURCES.items():
            fields = ",".join("[" + f.column + "]" for f in spec["fields"])
            self.db.execute(f"CREATE TABLE Rddbc{t} ({fields})")
        self.calls = []
        self.scope = {"company_id": 8, "user_id": "42", "epoch": 12345}
        self.enterContext(patch.object(common, "query_scope", return_value=self.scope))
        self.enterContext(
            patch.object(common, "execute_bound_select", side_effect=self.read)
        )
        for i, amount in enumerate((100, -30)):
            self.insert(
                "310",
                "A",
                "0001",
                0,
                amount,
                Receive_Seq=i,
                Receive_Di_Gcode="0023", Receive_Di=("11","61")[i],
                Receive_YyMmDd="20261128",
                Real_Sales_Man="002",
            )
        for i, (vendor, no, day, amount) in enumerate(
            (
                ("A", "0001", "20261128", 70),
                ("B", "0002", "20261129", 40),
                ("C", "0003", "20261127", 5),
                ("D", "0004", " ", 11),
                ("A", "0005", "20260230", -1),
                ("A", "0006", None, None),
                ("A", "0007", "20261201", 999999999999999997),
            )
        ):
            self.insert(
                "320",
                vendor,
                no,
                0,
                amount,
                Maturit_YyMmDd=day,
                Receive_Di=("11", "61", "62", "63", "12", "99", "11")[i],
                Receive_Di_Gcode="0023",
                Add_Date="20240101",
            )
        for vendor, kind, number, seq, amount in (
            ("B", "1", "0001", 0, 20),
            ("C", "1", "0001", 0, 20),
            ("D", "1", "0001", 0, 30),
            ("A", "2", "0001", 0, 12),
            ("A", "7", "0001", 0, 18),
            ("B", "1", "", 0, 0),
            ("B", "1", "0001", 1, -9),
        ):
            self.insert(
                "330",
                vendor,
                number,
                seq,
                amount,
                Mortgage_Kind=kind,
                Mortgage_Kind_Gcode="0017",
                Maturit_YyMmDd="20261129",
                Offer_Di="1" if vendor == "B" else "2",
                Add_Date="20261128",
            )

    def insert(self, t, vendor, no, seq, amount, **extra):
        p = "Rd" + t[:2] + "_"
        values = dict(Ven_Cd=vendor, Note_No=no, **extra)
        values["Note_Seq" if t == "330" else "Note_No_Seq"] = seq
        values["Receive_Amt" if t == "310" else "Note_Amt"] = amount
        self.db.execute(
            f"INSERT INTO Rddbc{t} ("
            + ",".join(p + k for k in values)
            + ") VALUES ("
            + ",".join("?" for _ in values)
            + ")",
            tuple(values.values()),
        )

    def read(self, sql, params, **options):
        self.calls.append((sql, params))
        self.assertEqual(options["company_id"], 8)
        c = self.db.execute(portable_sql(sql), params)
        return pd.DataFrame(
            c.fetchall(), columns=[x[0] for x in c.description], dtype=object
        )

    def run_report(self, key, filters=None, **params):
        # Historical fixtures that exercise ALL rows explicitly request that report.
        if key.startswith("due") and not params.get("date_from") and not any(
            k.startswith("maturity_") for k in (filters or {})
        ):
            params.setdefault("maturity_window","all")
        return reports._result(
            key, dict(filters=filters or {}, **params), expected_scope=self.scope
        )

    def test_grain(self):
        counts = {"link310": (2, 70), "link320": (1, 70), "link330": (5, 100)}
        for key, (count, total) in counts.items():
            f = self.run_report(key, {"note_no": "0001", "note_seq": 0})["df"]
            self.assertEqual((len(f), sum(f["금액"])), (count, total))
        out = self.run_report("link310", {"note_no": "0001", "note_seq": 0})
        self.assertEqual(out["df"]["관련 담보 건수"].tolist(), [3, 3])
        u, _, _ = _exact_role_result(
            out["df"], "현재표 고유 관련 담보 건수", 10, out["meta"]["analysis_roles"]
        )
        self.assertEqual(u.iloc[0, 0], 3)
        out = self.run_report("link330", date_from="20261101", date_to="20261130")
        self.assertCountEqual(
            out["df"]["연결 상태"],
            ["연결"] * 3 + ["대상 미확정", "비대상", "키 없음", "대응 없음"],
        )
        out = self.run_report(
            "link320",
            {"note_no": "0001", "note_seq": 0},
            related={"table": "330", "vendor": "B", "staff": "002"},
        )
        self.assertEqual(out["df"]["관련 담보 건수"].tolist(), [1])

    def test_maturity(self):
        f = self.run_report("due320", as_of=DAY)["df"]
        self.assertCountEqual(
            f["만기 상태"],
            ["만기 미도래"] * 2
            + [
                "만기 당일",
                "만기 경과",
                "만기일 미등록",
                "만기일 미등록",
                "날짜 확인 필요",
            ],
        )
        self.assertEqual(f["금액"].tolist()[-1], 999999999999999997)
        self.assertEqual(
            f["어음 수취/지급"].tolist(),
            ["수취", "지급", "지급", "지급", "수취", "미확인", "수취"],
        )
        for key, expected in (("maturity_from", 3), ("maturity_to", 2)):
            self.assertEqual(
                len(self.run_report("due320", {key: "20261128"}, as_of=DAY)["df"]),
                expected,
            )
        self.assertEqual(len(self.run_report("due330", as_of=DAY)["df"]), 7)
        self.assertEqual(
            self.run_report("due330", {"side": "제공"}, as_of=DAY)["df"][
                "금액"
            ].tolist(),
            [0, 20, -9],
        )

    def test_owner_and_filters(self):
        for t, n in (("320", 5), ("330", 5)):
            out = self.run_report("due" + t, {"vendor_staff_name": "동명"}, as_of=DAY)
            self.assertEqual(len(out["df"]), n)
            grouped, _, _ = _exact_role_result(
                out["df"], "현재표 담당자별 집계", 10, out["meta"]["analysis_roles"]
            )
            self.assertCountEqual(grouped["거래처 담당자코드"], ["001", "002"])
        for state, owner in (("미등록", "C"), ("명칭 미확인", "D")):
            self.assertEqual(
                self.run_report("due320", {"staff_registration": state}, as_of=DAY)[
                    "df"
                ]["거래처코드"].tolist(),
                [owner],
            )

    def test_chat(self):
        rt = chat_runtime.Runtime()
        rt.setUp()
        self.addCleanup(rt.doCleanups)
        rt.h.sql.side_effect = self.read
        for q, action, size in (
            ("어음 만기현황", "어음 만기현황", 3),
            ("만기 당일만 다시 조회", "어음 만기현황", 1),
            ("담보 만기현황 제공만", "담보 만기현황", 3),
            ("어음번호 0001 순번 0에 연결된 담보", "담보이력조회", 3),
        ):
            with self.subTest(q=q):
                before = len(self.calls)
                rt.submit(q)
                self.assertEqual(len(self.calls), before + 1)
                msg = rt.h.room["messages"][-1]
                self.assertEqual(msg.get("action"), action)
                key = rt.h.state["__sims_last_table_key"]
                self.assertEqual(len(rt.h.state["sims_export_tables"][key]), size)

    def test_grammar(self):
        for q, ky, k, v in (
            (
                "20261201 이후 만기인 담보 만기현황",
                "due330",
                "maturity_from",
                "20261201",
            ),
            ("어음 만기현황 담당자 미등록", "due320", "staff_registration", "미등록"),
            ("어음번호 0001 순번 0에 연결된 담보", "link330", "note_seq", 0),
        ):
            self.assertEqual(match_payment(q), ky)
            self.assertEqual(parse_payment(q, ky, today=DAY)["params"]["filters"][k], v)
        self.assertEqual(match_payment("다음달 만기 어음 조회"), "320")
        self.assertIsNone(match_payment("어음 만기현황이란 무엇인가"))
        self.assertIsNone(match_payment("지금어음 조회"))

    def test_practical_chat(self):
        rt=chat_runtime.Runtime()
        rt.setUp()
        self.addCleanup(rt.doCleanups)
        rt.h.sql.side_effect=self.read
        self.db.executemany("INSERT INTO Rddbc010 VALUES (?,?,?)", [
            ("4","0016","어음"),("11","0023","받을어음"),("61","0023","지급어음"),
            ("5","0017","보증보험"),("7","0017","부동산")])
        self.db.execute("UPDATE Rddbc320 SET Rd32_Note_Di_Gcode='0016',Rd32_Note_Di='4',Rd32_Add_Date='20261128'")
        self.insert("320","C","A20261030-00447",2,9,Add_Date="20200101",Maturit_YyMmDd="20261209",
                    Note_Di="4",Note_Di_Gcode="0016",Receive_Di_Gcode="0023",Receive_Di="11")
        self.insert("320","B","oct-note",0,23,Add_Date="20261002",Maturit_YyMmDd="20261015",
                    Note_Di="4",Note_Di_Gcode="0016",Receive_Di_Gcode="0023",Receive_Di="11")
        self.db.execute("UPDATE Rddbc330 SET Rd33_Mortgage_Kind='5',Rd33_Maturit_YyMmDd='20261211' WHERE Rd33_Mortgage_Kind='2'")
        for q,title,size in (
                ("받을어음 조회","어음 조회",2),("지급어음 조회","어음 조회",1),
                ("지난달 받을어음 조회","어음 조회",1),("받을어음 어음구분코드 4 조회","어음 조회",2),
                ("어음 조회 어음구분명 어음","어음 조회",7),
                ("받을어음 만기현황","어음 만기현황",3),("지급어음 만기현황","어음 만기현황",1),
                ("미도래 지급어음현황","어음 만기현황",1),("담당자별 받을어음 집계","어음 조회",1),
                ("담보 만기 조회","담보 만기현황",7),("지급어음 만기 조회","어음 만기현황",1),
                ("거래처별 지급어음 집계","어음 조회",1),
                ("어음조회 어음번호 20261030","어음 조회",1),("어음번호 00447 조회","어음 조회",1),
                ("다음달 만기 받을어음","어음 만기현황",2),("담당자별 지급어음 집계","어음 조회",None),
                ("거래처별 미도래 받을어음","어음 만기현황",2),
                ("부동산 담보 조회","담보 조회",1),("보증보험 담보 조회","담보 조회",1),
                ("제공담보 조회","담보 조회",3),("수취담보 조회","담보 조회",4),
                ("담보 제공만","담보 조회",3),("담보 부동산 수취 조회","담보 조회",1),
                ("담당자별 부동산 담보현황","담보 조회",1),("다음달 만기 보증보험","담보 만기현황",1),
                ("거래처별 담보종류별 집계","담보 조회",None),("미도래 어음현황","어음 만기현황",4)):
            with self.subTest(q=q):
                before=len(self.calls)
                rt.submit(q)
                self.assertEqual(len(self.calls),before+1)
                self.assertEqual(rt.h.room["messages"][-1].get("action"),title)
                df=rt.h.state["sims_export_tables"][rt.h.state["__sims_last_table_key"]]
                if q.startswith("지난달"):
                    self.assertEqual(df["금액"].tolist(),[23])
                if size is not None:
                    self.assertEqual(len(df),size)
                else:
                    self.assertEqual(sum(df["건수"]),1 if title=="어음 조회" else 7)

    def test_note_origin_and_events(self):
        from app.ui.chat_middleware import _build_sims_analysis_context_from_df
        self.db.executemany("INSERT INTO Rddbc010 VALUES (?,?,?)",
                            [("4","0016","어음"),("11","0023","받을어음"),("61","0023","지급어음")])
        self.db.execute("UPDATE Rddbc320 SET Rd32_Note_Di_Gcode='0016',Rd32_Note_Di='4'")
        self.insert("320","A","other-group",0,999,Receive_Di_Gcode="0999",Receive_Di="11",
                    Note_Di="4",Note_Di_Gcode="0999")
        base = self.run_report("due320", {"flow_code":"11","note_type":"4"}, as_of=DAY)
        self.assertEqual(base["df"]["금액"].tolist(),[70,999999999999999997])
        ctx = _build_sims_analysis_context_from_df(base["df"],result=base,action_name=base["title"],params={},meta=base["meta"])
        self.assertEqual(ctx["whole_table_facts"]["numeric_metrics"]["금액"]["sum"],1000000000000000067)
        self.assertEqual(base["meta"]["analysis_roles"]["category"],"입출금구분명")
        full = self.run_report("due320", as_of=DAY)
        roles = full["meta"]["analysis_roles"]
        for q, expected in (("현재표 받을어음",[70,999999999999999997]),("현재표 지급어음",[40])):
            frame, _, _ = _exact_role_result(full["df"], q, 10, roles)
            self.assertCountEqual(frame["금액"], expected)
        g, _, _ = _exact_role_result(full["df"], "현재표 입출금구분별 집계", 10, roles)
        self.assertEqual(int(g.loc[g["입출금구분명"].eq("받을어음"),"건수"].iloc[0]),2)
        source = self.run_report("link320", {"note_no":"0001","note_seq":0})["df"]
        self.db.execute("UPDATE Rddbc310 SET Rd31_Ven_Cd='B' WHERE Rd31_Receive_Seq=1")
        events = self.run_report("link310", {"note_no":"0001","note_seq":0})["df"]
        self.assertEqual(list(zip(source["입출금구분"],source["금액"],source["관련 입출금 건수"])),[("11",70,2)])
        self.assertCountEqual(zip(events["입출금순번"],events["입출금구분코드"],events["금액"]),
                              [(0,"11",100),(1,"61",-30)])

    def test_default_window_and_number_keys(self):
        for t in ("due320","due330"):
            for anchor,end in (("20261129","20261229"),("20240131","20240229"),("20250131","20250228"),("20261231","20270131")):
                spec,p=reports.normalize_report(t,{},today=date.fromisoformat(anchor))
                self.assertEqual((p["date_from"],p["date_to"]),(anchor,end))
                self.assertEqual(reports.normalize_report(t,p)[1],p)
                sql,_,_,_=common.build_detail_select(spec,p)
                self.assertNotIn("TRY_CONVERT",sql.upper())
        self.insert("320","C","X0001",1,300,Add_Date="20190101")
        self.insert("310","C","X0001",1,42,Receive_YyMmDd="20261128",Receive_Seq=9)
        self.insert("310","C","X0001",99,31,Receive_YyMmDd="20261128",Receive_Seq=10)
        r=self.run_report("link320",{"note_no":"0001"},detail_source="310")
        self.assertCountEqual(r["df"]["금액"],[100,-30,42])
        self.assertCountEqual(self.run_report("link320",{"note_no":"0001","note_seq":0},detail_source="310")["df"]["금액"],[100,-30])

    def test_pick_from_independent_query(self):
        from app.sims.views.rddbc_payment_views import _verified_link_keys
        self.db.execute("INSERT INTO Rddbc010 VALUES ('7','0017','부동산')")
        rt=chat_runtime.Runtime()
        rt.setUp()
        self.addCleanup(rt.doCleanups)
        rt.h.sql.side_effect=self.read
        rt.submit("어음번호 0001 조회")
        state=rt.h.state
        self.assertEqual(_verified_link_keys(state,"link310",self.scope,owner="link320"),(("0001",0),))
        self.assertFalse(_verified_link_keys(state,"link310",{**self.scope,"company_id":9},owner="link320"))
        rt.submit("수취담보 조회")
        self.assertEqual(_verified_link_keys(state,"link320",self.scope,owner="link330"),(("0001",0),))
        rt.submit("부동산 담보 조회")
        key=state["__sims_current_table_source_key"]
        self.assertEqual(state["sims_export_tables"][key]["담보종류코드"].tolist(),["7"])
        self.assertFalse(_verified_link_keys(state,"link320",self.scope,owner="link330"))

    def test_sql_calendar_quality_and_period_overrides(self):
        self.db.execute("DELETE FROM Rddbc320")
        for i,d in enumerate(("16000229","00010101","19000229","20000229","21000229","20260431","20261200","2026X229",None)):
            self.insert("320","A",str(i),0,5,Maturit_YyMmDd=d)
        rows=self.run_report("due320",as_of=DAY)["df"]
        self.assertCountEqual(rows["만기 상태"],["만기 경과"]*3+["날짜 확인 필요"]*5+["만기일 미등록"])
        ref=date(2026,11,29)
        p=reports.normalize_report("due320",{"as_of":"20200101"},today=ref)[1]
        self.assertEqual((p["as_of"],p["date_from"],p["date_to"]),("20200101","20261129","20261229"))
        prev=parse_payment("어음 만기현황 담당자코드 001 만기 경과","due320",today=ref)["params"]
        changed=parse_payment("전체","due320",today=ref,previous=prev)["params"]
        self.assertEqual((changed["date_from"],changed["date_to"],changed["filters"]),(None,None,{"vendor_staff_cd":"001"}))
        for q,lo,hi,filters in (
            ("어음 만기현황","20261129","20261229",{}),("담보 만기현황","20261129","20261229",{}),
            ("다음달 만기어음","20261201","20261231",{}),("이번달 만기담보","20261101","20261130",{}),
            ("12월 15일 만기어음","20261215","20261215",{}),
            ("12월 15일 이후 만기어음",None,None,{"maturity_from":"20261215"}),
            ("미도래 어음현황",None,None,{"maturity_status":"기간 내"}),("전체 어음 만기현황",None,None,{})):
            with self.subTest(q=q):
                p=parse_payment(q,match_payment(q),today=ref)["params"]
                self.assertEqual((p["date_from"],p["date_to"],p["filters"]),(lo,hi,filters))

    def test_history_detail_chat(self):
        rt = chat_runtime.Runtime()
        rt.setUp()
        self.addCleanup(rt.doCleanups)
        rt.h.sql.side_effect = self.read
        for title, token, amounts in (
            ("어음이력조회", "입출금", [100, -30]),
            ("어음이력조회", "담보", [20, 20, 30]),
            ("담보이력조회", "어음", [70]),
            ("담보이력조회", "입출금", [100, -30]),
        ):
            with self.subTest(title=title, token=token):
                before = len(self.calls)
                rt.submit(f"{title} 어음번호 0001 순번 0 관련 {token} 상세")
                self.assertEqual(len(self.calls), before + 1)
                self.assertEqual(rt.h.room["messages"][-1].get("action"), title)
                key = rt.h.state["__sims_last_table_key"]
                rows = rt.h.state["sims_export_tables"][key]
                self.assertCountEqual(rows["금액"], amounts)
                if token == "담보":
                    self.assertCountEqual(rows["거래처코드"], ["B", "C", "D"])
        self.assertIsNone(match_payment("입출금 연계 조회"))
        self.assertNotIn("link310", reports.REPORTS)
        self.assertEqual(match_payment("입출금 조회"), "310")

    def test_history_number_and_recovery(self):
        f = self.run_report("link330", {"note_no": "0001"})["df"]
        self.assertCountEqual(f["금액"], [20,20,30,12,18,-9])
        self.assertIn("회수 관련 비고", f)
        self.assertIn("회수 관련 일자", f)
        self.assertCountEqual(f["어음번호순번"], [0,0,0,0,0,1])
        for number, seq in (("", None), ("", 0)):
            before = len(self.calls)
            with self.assertRaises(ValueError):
                self.run_report("link330", {"note_no":number,"note_seq":seq}, detail_source="310")
            self.assertEqual(len(self.calls), before)

    def test_history_panel_detail(self):
        from streamlit.testing.v1 import AppTest
        from app.sims.views import rddbc_payment_views as views

        with patch.object(views, "query_scope", return_value=self.scope):
            app = AppTest.from_string(
                "import streamlit as st\nfrom app.sims.views.rddbc_payment_views import view_link320\n"
                "r=view_link320()\nif r.get('final'): st.write(r['df']['금액'].tolist())"
            ).run()
            app.radio[0].set_value("330").run()
            self.assertFalse(app.exception)
            self.assertFalse(self.calls)
            self.assertFalse(app.date_input)
            next(w for w in app.text_input if w.label.startswith("담보번호")).set_value("0001")
            next(w for w in app.text_input if w.label=="어음번호순번").set_value("0")
            next(b for b in app.button if b.label=="조회").click().run()
            self.assertFalse(app.exception)
            self.assertEqual(len(self.calls), 1)
            self.assertIn("30", app.json[0].value)
            app.run()
            self.assertEqual(len(self.calls), 1)

    def test_cardinality_and_missing_keys(self):
        self.insert("310", "B", "", None, 8, Receive_Seq=5, Receive_YyMmDd="20261128")
        self.insert("310", "B", "0001", 1, 1, Receive_Seq=6, Receive_YyMmDd="20261128")
        f = self.run_report("link310", date_from=DAY, date_to=DAY)["df"]
        self.assertEqual(
            f["연결 상태"].tolist(), ["연결", "연결", "키 없음", "대응 없음"]
        )
        self.assertEqual(f["관련 담보 건수"].tolist()[-1], 0)
        self.insert("320", "B", "0001", 0, 17)
        for key in ("link310", "link320", "link330"):
            with self.assertRaises(ValueError):
                self.run_report(key, {"note_no": "0001", "note_seq": 0})
        self.db.execute("INSERT INTO Rddbc060 VALUES ('001','중복')")
        with self.assertRaises(ValueError):
            self.run_report("due320")

    def test_report_forms(self):
        from streamlit.testing.v1 import AppTest
        from app.sims.views import rddbc_payment_views as views

        for key in reports.REPORTS:
            with (
                self.subTest(key=key),
                patch.object(views, "query_scope", return_value=self.scope),
                patch.object(
                    views, "_vendor_candidates", return_value=[]
                ) as candidates,
            ):
                before = len(self.calls)
                app = AppTest.from_string(
                    f"import streamlit as st\nfrom app.sims.views.rddbc_payment_views import view_{key}\n"
                    f"r=view_{key}()\nif r.get('final'): st.write(len(r['df']))"
                ).run()
                self.assertFalse(app.exception)
                self.assertEqual(len(self.calls), before)
                next(b for b in app.button if b.label == "후보검색").click().run()
                candidates.assert_called_once()
                self.assertEqual(len(self.calls), before)
                if key.endswith("320"):
                    next(w for w in app.selectbox if w.label=="어음 업무구분 (입출금구분)").set_value("61")
                next(b for b in app.button if b.label == "조회").click().run()
                self.assertFalse(app.exception)
                self.assertEqual(len(self.calls), before + 1)
                if key.endswith("320"):
                    self.assertIn("61",self.calls[-1][1])
                app.run()
                self.assertEqual(len(self.calls), before + 1)

    def test_source_and_current_table(self):
        from unittest.mock import Mock
        from app.ui.current_table_followups.action_dispatcher import (
            handle_current_table_followup_by_action,
        )

        rt = chat_runtime.Runtime()
        rt.setUp()
        self.addCleanup(rt.doCleanups)
        rt.h.sql.side_effect = self.read
        rt.submit("전체 어음 만기현황 담당자별 월별 집계")
        state = rt.h.state
        source, derived = (
            state[k]
            for k in ("__sims_current_table_source_key", "__sims_last_table_key")
        )
        self.assertNotEqual(source, derived)
        df = state["sims_export_tables"][source]
        grouped = state["sims_export_tables"][derived]
        self.assertEqual(len(df), 7)
        self.assertEqual(sum(grouped["건수"]), 7)
        self.assertEqual(set(grouped["거래처 담당자코드"]), {"001", "002", "", "007"})
        self.assertIn("날짜 확인 필요", set(grouped["만기월"]))
        push, notice = Mock(return_value=True), Mock(return_value=True)
        handle_current_table_followup_by_action(
            df=df,
            query="현재표 만기 상태별 집계",
            top_n=10,
            table_key=source,
            source_action="어음 만기현황",
            helpers={"push_table": push, "push_notice": notice},
            log=None,
            source_meta=state["__sims_export_table_provenance_by_key"][source],
        )
        push.assert_called_once()
        notice.assert_not_called()
        self.assertEqual(len(self.calls), 1)
        rt.submit("담보 만기현황 담당자코드 002 20261128 이후")
        rt.submit("제공만 다시 조회")
        self.assertEqual(len(self.calls), 3)
        pk = state["__sims_last_table_key"]
        self.assertEqual(state["sims_export_tables"][pk]["금액"].tolist(), [0, 20, -9])
        for q in (
            "어음 만기현황 입출금 당시 담당자 가상",
            "담보 만기현황 위험점수",
            "실제 보유 중인 담보",
        ):
            rt.submit(q)
            self.assertEqual(len(self.calls), 3)

    def test_scope_and_master_snapshots(self):
        before = self.run_report("due320", {"note_no": "0001"})["df"]
        self.db.execute(
            "UPDATE Rddbc030 SET Rd03_Sales_Man='002' WHERE Rd03_Ven_Cd='A'"
        )
        after = self.run_report("due320", {"note_no": "0001"})["df"]
        self.assertEqual(before["거래처 담당자코드"].tolist(), ["001"])
        self.assertEqual(after["거래처 담당자코드"].tolist(), ["002"])
        self.db.execute("UPDATE Rddbc330 SET Rd33_Offer_Di=NULL WHERE Rd33_Ven_Cd='B'")
        self.assertEqual(len(self.run_report("due330", {"side": "미확인"})["df"]), 3)
        self.db.execute(
            "UPDATE Rddbc330 SET Rd33_Mortgage_Kind_Gcode=NULL WHERE Rd33_Ven_Cd='B'"
        )
        out = self.run_report("link330", date_from=DAY, date_to=DAY)["df"]
        self.assertEqual(len(out[out["연결 상태"] == "대상 미확정"]), 4)

    def test_related_scope_and_calendar(self):
        self.db.execute(
            "UPDATE Rddbc320 SET Rd32_Add_Date='20261003' WHERE Rd32_Note_No='0001'"
        )
        plan = parse_payment(
            "지난달 등록 어음의 연결 입출금 건수", "link320", today=DAY
        )
        result = reports._result("link320", plan["params"], expected_scope=self.scope)
        group, _, _ = _exact_role_result(
            result["df"], plan["operation"], 10, result["meta"]["analysis_roles"]
        )
        self.assertEqual(group.iloc[0, 0], 2)
        for val, n in (("동명", 1), ("미일치", 0)):
            related = {
                "table": "330",
                "staff_name": val,
                "vendor_name": "가상B",
                "from": "20261128",
                "to": "20261128",
            }
            f = self.run_report(
                "link320", {"note_no": "0001", "note_seq": 0}, related=related
            )["df"]
            self.assertEqual(len(f), n)
            if n:
                self.assertEqual(f["관련 담보 건수"].tolist(), [1])
        for q in (
            "다음달 어음 만기현황을 담당자별로",
            "11월 28일 이후 만기인 담보 만기현황",
        ):
            t = match_payment(q)
            plan = parse_payment(q, t, today=DAY)
            if t == "due320":
                self.assertEqual(plan["operation"], "거래처 담당자명별 집계")
                self.assertEqual(plan["params"]["date_from"], "20261201")
            else:
                self.assertEqual(plan["params"]["filters"]["maturity_from"], "20261128")
        with self.assertRaises(ValueError):
            parse_payment("어음번호 0001에 연결된 담보", "link330", today=DAY)

    def test_policy_samples(self):
        # Separate identical names, same owner across vendors, and missing vs unresolved owner.
        self.db.execute("DELETE FROM Rddbc320")
        self.db.execute(
            "UPDATE Rddbc030 SET Rd03_Sales_Man='001' WHERE Rd03_Ven_Cd='B'"
        )
        for i, (v, day, amount) in enumerate(
            (
                ("A", "20261128", 7),
                ("B", "20261130", -2),
                ("B", "20261201", 9),
                ("A", "", 4),
            )
        ):
            self.insert(
                "320", v, str(i), 0, amount, Maturit_YyMmDd=day, Add_Date="20240101"
            )
        out = self.run_report("due320", {"vendor_staff_cd": "001"}, as_of=DAY)
        for term, col, expected in (
            ("거래처", "거래처코드", {"A": 11, "B": 7}),
            ("월", "만기월", {"2026-11": 5, "2026-12": 9, "미등록": 4}),
        ):
            g, _, _ = _exact_role_result(
                out["df"],
                "현재표 담당자별 " + term + "별 집계",
                10,
                out["meta"]["analysis_roles"],
            )
            self.assertEqual(dict(zip(g[col], g["금액"])), expected)
        for suffix, expected in (("이후", 3), ("초과", 2)):
            p = parse_payment("어음 만기현황 20261128 " + suffix, "due320", today=DAY)[
                "params"
            ]
            self.assertEqual(len(reports._result("due320", p)["df"]), expected)
        self.assertEqual(
            len(
                self.run_report(
                    "due320", {"maturity_from": "20261130", "maturity_to": "20261201"}
                )["df"]
            ),
            2,
        )
        self.db.execute("UPDATE Rddbc320 SET Rd32_Note_No_Seq=2 WHERE Rd32_Note_No='2'")
        self.insert("320", "A", "2", 1, 12)
        self.assertEqual(
            self.run_report("link320", {"note_no": "2", "note_seq": 1})["df"][
                "금액"
            ].tolist(),
            [12],
        )

    def test_maturity_edges(self):
        for t in ("320", "330"):
            self.db.execute(f"DELETE FROM Rddbc{t}")
            for i, day in enumerate(
                (
                    "20261127",
                    "20261128",
                    "20261129",
                    "00000000",
                    "",
                    None,
                    "20240301",
                    "20261231",
                )
            ):
                self.insert(
                    t,
                    "A",
                    str(i),
                    0,
                    7,
                    Maturit_YyMmDd=day,
                    **({"Mortgage_Kind": "1"} if t == "330" else {}),
                )
            key = "due" + t
            rows = self.run_report(key, {"maturity_status": "기간 내"}, as_of=DAY)["df"]
            self.assertCountEqual(rows["어음번호"], ["1", "2", "7"])
            for day, status, num in (
                ("20240229", "만기 미도래", "6"),
                ("20270101", "만기 경과", "7"),
            ):
                f = self.run_report(key, {"note_no": num}, as_of=day)["df"]
                self.assertEqual(f["만기 상태"].tolist(), [status])
            for lo, hi, n in (("20261128", "20261128", 1), ("20261128", "20261129", 2)):
                f = self.run_report(key, {"maturity_from": lo, "maturity_to": hi})["df"]
                self.assertEqual(len(f), n)
            before = len(self.calls)
            with self.assertRaises(ValueError):
                self.run_report(
                    key,
                    {"maturity_from": "20261128", "maturity_status": "만기일 미등록"},
                )
            self.assertEqual(before, len(self.calls))
            f = self.run_report(key, as_of=DAY)
            grouped, _, _ = _exact_role_result(
                f["df"], "현재표 담당자별 월별 집계", 10, f["meta"]["analysis_roles"]
            )
            self.assertCountEqual(
                grouped["만기월"],
                ["미등록", "날짜 확인 필요", "2024-03", "2026-11", "2026-12"],
            )
            self.assertEqual(sum(grouped["금액"]), 56)

    def test_full_export_and_scope(self):
        from openpyxl import load_workbook
        from app.ui import chat_middleware as chat
        import os

        for i in range(444):
            self.insert("320", "A", str(i + 5000), 0, -3, Maturit_YyMmDd="20261130")
        with patch.dict(os.environ, {"SIMS_CHAT_DISPLAY_MAX_ROWS": "300"}):
            r = self.run_report("due320", as_of=DAY)
        df, meta = r["df"], r["meta"]
        self.assertEqual((len(df), len(r["df_display"])), (451, 300))
        ctx = chat._build_sims_analysis_context_from_df(
            df, result=r, action_name=r["title"], params={}, meta=meta
        )
        expected = 999999999999999997 + 70 + 40 + 5 + 11 - 1 - 444 * 3
        self.assertEqual(
            ctx["whole_table_facts"]["numeric_metrics"]["금액"]["sum"], expected
        )
        with (
            patch.object(chat.st, "session_state", {"__sims_download_ready::r4": True}),
            patch.object(chat, "_render_sims_result_actions_fragment") as render,
        ):
            chat._render_sims_result_actions_lazy(
                key_suffix="r4",
                table_key="r4",
                download_df=df,
                csv_name="r4.csv",
                xlsx_name="r4.xlsx",
                prompt="",
                expected_rows=451,
                display_rows=300,
                clicked_action=r["title"],
                clicked_meta=meta,
            )
        payload = render.call_args.kwargs
        book = load_workbook(BytesIO(payload["excel_bytes"]), read_only=True)
        values = list(book.active.values)
        book.close()
        col = values[0].index("금액")
        self.assertEqual(
            (
                len(values) - 1,
                sum(int(row[col]) for row in values[1:] if row[col] is not None),
            ),
            (451, expected),
        )
        self.assertNotIn("__note_matches", values[0])
        with (
            patch.dict(os.environ, {"SIMS_IO_QUERY_MAX_ROWS": "4"}),
            self.assertRaisesRegex(ValueError, "상한"),
        ):
            self.run_report("due320")
        for key in reports.REPORTS:
            for seq, calls in (
                ([PermissionError()], 0),
                ([self.scope, PermissionError()], 1),
            ):
                before = len(self.calls)
                with (
                    patch.object(common, "query_scope", side_effect=seq),
                    self.assertRaises(PermissionError),
                ):
                    self.run_report(key)
                self.assertEqual(len(self.calls) - before, calls)

    def test_drill_and_scoped_card(self):
        from app.sims.views.rddbc_payment_views import _verified_link_keys

        rt = chat_runtime.Runtime()
        rt.setUp()
        self.addCleanup(rt.doCleanups)
        rt.h.sql.side_effect = self.read
        rt.submit("어음이력조회 어음번호 0001")
        state = rt.h.state
        original = state["__sims_current_table_source_key"]
        self.assertEqual(
            _verified_link_keys(state, "link330", self.scope), (("0001", 0),)
        )
        for k, value in (("company_id", 9), ("user_id", "other"), ("epoch", 8)):
            self.assertEqual(
                _verified_link_keys(state, "link330", {**self.scope, k: value}), ()
            )
        self.assertEqual(
            _verified_link_keys(
                {**state, "current_room": "other"}, "link330", self.scope
            ),
            (),
        )
        rt.submit("어음번호 0001 순번 0에 연결된 담보")
        key = state["__sims_current_table_source_key"]
        self.assertNotEqual(original, key)
        self.assertEqual(len(self.calls), 2)
        df = state["sims_export_tables"][key]
        self.assertEqual(df["금액"].tolist(), [20, 20, 30])
        self.assertEqual(df["거래처 담당자코드"].tolist(), ["002", "", "007"])
        self.assertEqual(
            state["sims_export_tables"][original]["거래처 담당자코드"].tolist(),
            ["001"],
        )
        for t in ("due320", "due330"):
            with patch.object(common, "query_scope", side_effect=PermissionError):
                self.assertFalse(
                    common.allow_result(
                        reports.REPORTS[t], {"query_scope": self.scope}, export=True
                    )
                )

    def test_all_collateral_kinds_and_export_denial(self):
        from app.ui import chat_middleware as chat

        self.db.execute("DELETE FROM Rddbc330")
        for i in range(1, 9):
            self.insert(
                "330",
                "A",
                "0001",
                0,
                20,
                Mortgage_Kind=str(i),
                Mortgage_Kind_Gcode="0017",
                Add_Date="20261128",
            )
        r = self.run_report("link330", date_from=DAY, date_to=DAY)
        self.assertCountEqual(
            r["df"]["연결 상태"], ["연결"] + ["대상 미확정"] * 2 + ["비대상"] * 5
        )
        self.assertEqual(
            self.run_report("link320", {"note_no": "0001", "note_seq": 0})["df"][
                "관련 담보 건수"
            ].tolist(),
            [1],
        )

        def checks(permission, *, export=False, **kw):
            if export:
                raise PermissionError()
            return self.scope

        with (
            patch.object(common, "query_scope", side_effect=checks),
            patch.object(chat.st, "session_state", {}),
            patch.object(chat.st, "button", return_value=False),
            patch.object(chat, "_render_sims_result_actions_fragment") as render,
        ):
            chat._render_sims_result_actions_lazy(
                key_suffix="deny",
                table_key="deny",
                download_df=r["df"],
                csv_name="x.csv",
                xlsx_name="x.xlsx",
                prompt="",
                clicked_action=r["title"],
                clicked_meta=r["meta"],
            )
            render.assert_not_called()

    def test_independent_filters_and_read_failures(self):
        for t in ("320", "330"):
            out = self.run_report("due" + t, {"vendor_name": "없는거래처"})
            self.assertTrue(out["df"].empty)
            self.assertTrue(out["meta"]["full_source_verified"])
            before = len(self.calls)
            with self.assertRaises(sqlite3.OperationalError):
                self.db.execute(
                    f"ALTER TABLE Rddbc{t} RENAME COLUMN Rd{t[:2]}_Maturit_YyMmDd TO MissingDue"
                )
                self.run_report("due" + t)
            self.assertEqual(len(self.calls), before + 1)
        self.db.execute(
            "UPDATE Rddbc310 SET Rd31_Real_Sales_Man=NULL WHERE Rd31_Receive_Seq=1"
        )
        self.assertEqual(
            len(
                self.run_report(
                    "link310", {"vendor_staff_cd": "001"}, date_from=DAY, date_to=DAY
                )["df"]
            ),
            2,
        )
        self.assertEqual(
            len(
                self.run_report(
                    "link310", {"sales_user_cd": "002"}, date_from=DAY, date_to=DAY
                )["df"]
            ),
            1,
        )

    def test_status_is_not_accounting_and_unknown_staff(self):
        for t in ("320", "330"):
            p = "Rd" + t[:2] + "_"
            self.db.execute(f"DELETE FROM Rddbc{t}")
            self.db.execute(
                "UPDATE Rddbc030 SET Rd03_Sales_Man=NULL WHERE Rd03_Ven_Cd='A'"
            )
            for i, (ven, amount) in enumerate((("A", 5), ("C", 7), ("D", 11))):
                self.insert(
                    t,
                    ven,
                    str(i),
                    0,
                    amount,
                    Del_Flag="1",
                    Add_Date="20240101",
                    Maturit_YyMmDd="20261201",
                    **(
                        {"Mortgage_Kind": "2", "Collect_YyMmDd": "20260101"}
                        if t == "330"
                        else {}
                    ),
                )
            key = "due" + t
            r = self.run_report(key, {"maturity_status": "만기 미도래"}, as_of=DAY)
            self.assertEqual(len(r["df"]), 3)
            self.assertIn("현재 저장된", r["meta"]["query_summary"])
            for flag, n, amt in (("미등록", 2, 12), ("명칭 미확인", 1, 11)):
                f = self.run_report(key, {"staff_registration": flag})["df"]
                self.assertEqual((len(f), sum(f["금액"])), (n, amt))
            self.assertEqual(
                self.run_report(
                    key, {"maturity_status": "만기 경과"}, as_of="20270101"
                )["df"]["금액"].sum(),
                23,
            )

    def test_revision_and_derived_download(self):
        from app.ui import chat_middleware as chat
        from openpyxl import load_workbook

        rt = chat_runtime.Runtime()
        rt.setUp()
        self.addCleanup(rt.doCleanups)
        rt.h.sql.side_effect = self.read
        rt.submit("어음 만기현황 담당자코드 001 만기 미도래")
        rt.submit("기준일 20261130으로 변경")
        state = rt.h.state
        m = state["__sims_export_table_provenance_by_key"][
            state["__sims_current_table_source_key"]
        ]
        self.assertEqual(m["revision_params"]["as_of"], "20261130")
        self.assertEqual(
            m["revision_params"]["filters"],
            {"vendor_staff_cd": "001", "maturity_status": "만기 미도래"},
        )
        rt.submit("전체 어음 만기현황 담당자별 집계")
        key = state["__sims_last_table_key"]
        frame = state["sims_export_tables"][key]
        meta = state["__sims_export_table_provenance_by_key"][key]
        self.assertEqual(sum(frame["건수"]), 7)
        ctx = chat._build_sims_analysis_context_from_df(
            frame, result={}, action_name="어음 만기현황", params={}, meta=meta
        )
        self.assertEqual(ctx["whole_table_facts"]["row_count"], len(frame))
        with patch.object(chat, "_render_sims_result_actions_fragment") as render:
            chat._render_sims_result_actions_lazy(
                key_suffix="r4gr",
                table_key=key,
                download_df=frame,
                csv_name="r.csv",
                xlsx_name="r.xlsx",
                prompt="",
                expected_rows=len(frame),
                display_rows=len(frame),
                clicked_action="어음 만기현황",
                clicked_meta=meta,
            )
        book = load_workbook(
            BytesIO(render.call_args.kwargs["excel_bytes"]), read_only=True
        )
        rows = list(book.active.values)
        book.close()
        self.assertEqual(len(rows) - 1, len(frame))
        self.assertEqual(
            sum(int(row[rows[0].index("금액")]) for row in rows[1:]), sum(frame["금액"])
        )
        rt.submit("입출금 조회")
        self.assertEqual(len(self.calls), 4)
        m = state["__sims_export_table_provenance_by_key"][
            state["__sims_current_table_source_key"]
        ]
        self.assertEqual(m["revision_params"]["filters"], {})


def verify_official_history_case(row):
    """Run the workbook's actual question, against signed synthetic records at DAY."""
    from app.ui.current_table_followups.action_dispatcher import handle_current_table_followup_by_action
    from unittest.mock import Mock

    case = int(row["순번"])
    title = row["기준 기능 (action)"]
    q = row["질문"]
    db, rt = Contracts(), chat_runtime.Runtime()
    large = 999999999999999997
    # Deliberately different sets for 0016 (kind), 0023 (direction), date and owner.
    expected = {315:[70], 316:[100,-30], 317:[20,20,30,12,18,-9], 318:[70], 319:[9],
                320:[70,large], 321:[40], 322:[70], 323:[18], 324:[0,20,-9],
                325:[20,30,12,18], 326:[70,40,large,-12], 327:[20,20,30,12,18,0,-9],
                328:[large], 329:[40], 330:[70,40,large,-12,9], 331:[70,large], 333:[70]}
    try:
        db.setUp()
        rt.setUp()
        rt.h.sql.side_effect = db.read
        db.db.executemany("INSERT INTO Rddbc010 VALUES (?,?,?)", [
            ("4","0016","어음"), ("11","0023","받을어음"), ("61","0023","지급어음"),
            ("12","0023","유가증권"), ("62","0023","구매"), ("63","0023","타수"),
            ("99","0023","기타"), ("7","0017","부동산")])
        db.db.execute("UPDATE Rddbc320 SET Rd32_Note_Di_Gcode='0016', Rd32_Note_Di='4', Rd32_Add_Date='20261128'")
        db.db.execute("UPDATE Rddbc320 SET Rd32_Note_Di='9' WHERE Rd32_Note_No='0007'")
        for no, day, code, amt in (("A00447Z","20270115","61",9),("edge","20261228","63",-12)):
            db.insert("320","C",no,2,amt,Add_Date="20200101",Maturit_YyMmDd=day,Receive_Di_Gcode="0023",Receive_Di=code)
        if row["선행질문"]:
            rt.submit(row["선행질문"])
            rt.assertEqual(len(db.calls), 1)
        before = len(db.calls)
        state = rt.h.state
        if case == 334:
            key = state["__sims_current_table_source_key"]
            rt.assertNotEqual(key, state["__sims_last_table_key"])
            df = state["sims_export_tables"][key]
            push, notice = Mock(return_value=True), Mock(return_value=True)
            handle_current_table_followup_by_action(df=df, query=q, top_n=10, table_key=key, source_action=title,
                helpers={"push_table":push,"push_notice":notice}, log=None,
                source_meta=state["__sims_export_table_provenance_by_key"][key])
            push.assert_called_once()
            notice.assert_not_called()
            card = push.call_args.kwargs
            rt.assertEqual((len(db.calls)-before,card["action"],card["source_table_key"],card["source_rows"]),
                           (0,title,key,9))
            out = card["df"].set_index("입출금구분명")
            rt.assertEqual(out["건수"].to_dict(),{"받을어음":2,"지급어음":2,"타수":2,"구매":1,"기타":1,"유가증권":1})
            rt.assertEqual(out["금액"]["받을어음"],large+70)
            rt.assertEqual(out["금액"]["지급어음"],49)
            return "상세 원본 9건 → 0023 기준 6그룹; 추가 본조회 0"
        start = len(rt.h.room["messages"])
        rt.submit(q)
        rt.assertEqual((len(db.calls)-before,len(rt.h.room["messages"])-start),(1,2))
        rt.assertEqual(rt.h.room["messages"][-1].get("action"),title)
        out = state["sims_export_tables"][state["__sims_last_table_key"]]
        if case == 332:
            values = [(r[0],r[1],r[2],None if pd.isna(r[3]) else int(r[3]))
                      for r in out[["거래처 담당자코드","만기월","건수","금액"]].itertuples(index=False,name=None)]
            rt.assertCountEqual(values,[("001","2026-11",1,70),("002","2026-11",1,40),
                ("","2026-11",1,5),("007","미등록",1,11),("001","날짜 확인 필요",1,-1),
                ("001","미등록",1,None),("001","2026-12",1,large),("","2027-01",1,9),("","2026-12",1,-12)])
        else:
            rt.assertCountEqual(out["금액"],expected[case])
        if case == 315:
            rt.assertEqual(out["관련 입출금 건수"].tolist(),[2])
        if case == 316:
            rt.assertCountEqual(zip(out["입출금순번"],out["입출금구분코드"]),[(0,"11"),(1,"61")])
        if case == 317:
            rt.assertEqual(len(out.drop_duplicates(["거래처코드","담보종류코드","어음번호","어음번호순번"])),6)
        if case in (326,327):
            for day in ("20261128","20261228"):
                rt.assertIn(day,db.calls[-1][1])
        if case == 333:
            rt.assertIn("001",db.calls[-1][1])
            rt.assertEqual(out["거래처 담당자코드"].tolist(),["001"])
        return f"{title}: 본조회 1회·카드 1개, {len(out)}행 및 원본 금액 대조"
    finally:
        rt.doCleanups()
        db.doCleanups()


if __name__ == "__main__":
    unittest.main()
