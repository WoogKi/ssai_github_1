"""Scope-bound transaction reports; every result is at one ERP source grain."""

from functools import partial

from app.services import rddbc310_service, rddbc320_service, rddbc330_service
from app.services.erp_table_query_service import (
    _day,
    calendar_month_period,
    literal_name_pattern,
    normalize_detail_params,
    read_detail_result,
)
from app.services.rddbc030_service import vendor_staff_key_match
from app.services.datetime_tool import operating_now
from app.sims.meta.rddbc_payment_meta import REPORT_TITLES as REPORTS
from app.sims.meta.rddbc_payment_meta import COLLATERAL_SIDE_SQL, report_filter_labels


SOURCES = {
    "310": rddbc310_service.SPEC,
    "320": rddbc320_service.SPEC,
    "330": rddbc330_service.SPEC,
}
NAMES = {"310": "입출금", "320": "어음", "330": "담보"}
STATES = ("만기 미도래", "만기 당일", "만기 경과", "만기일 미등록", "날짜 확인 필요")


def report_spec(report, *, as_of=None, related=None):
    if report not in REPORTS and report != "link310":
        raise ValueError("등록되지 않은 거래관리 업무입니다.")
    t = report[-3:]
    p = "Rd" + t[:2] + "_"
    spec = dict(SOURCES[t])
    for name in ("joins", "extra_select"):
        spec[name] = list(spec[name])
    for name in ("filters", "filter_labels", "filter_sources", "group_aliases"):
        spec[name] = dict(spec[name])
    dims = []
    # link310 is an internal projection, never a standalone feature/action.
    spec.update(title=REPORTS.get(report, spec["title"]), dimensions=dims)

    labels = report_filter_labels(report)

    def dimension(key, expr, size=30):
        label = labels[key]
        if label not in SOURCES[t].get("dimensions", ()):
            spec["extra_select"].append(expr + " AS [" + label + "]")
        spec["filters"][key] = (expr, "code", size)
        spec["filter_labels"][key] = label
        spec["filter_sources"][key] = (label, "char")
        spec["group_aliases"][label] = label
        dims.append(label)

    if report.startswith("due"):
        raw = "NULLIF(LTRIM(RTRIM(S.[" + p + "Maturit_YyMmDd])), '')"
        # Compare a canonical YYYYMMDD date only; invalid nonblank dates stay visible.
        spec["joins"].extend(
            (
                f"CROSS APPLY (VALUES ({raw}, CONVERT(date, ?, 112))) Ref(raw_day, as_of_day)",
                # ISDATE validates the month/day in year 2000 (including 02/29).
                # Check the original Gregorian year separately, including years before 1753.
                "CROSS APPLY (VALUES (CONVERT(int,CASE WHEN LEN(Ref.raw_day)=8 AND "
                "Ref.raw_day NOT LIKE '%[^0-9]%' THEN LEFT(Ref.raw_day,4) END))) Yr(n)",
                "CROSS APPLY (VALUES (CASE WHEN LEN(Ref.raw_day)=8 AND Ref.raw_day NOT LIKE '%[^0-9]%' "
                "AND ISDATE(STUFF(Ref.raw_day,1,4,'2000'))=1 AND LEFT(Ref.raw_day,4)<>'0000' "
                "AND (RIGHT(Ref.raw_day,4)<>'0229' OR (Yr.n%4=0 AND (Yr.n%100<>0 OR Yr.n%400=0))) "
                "THEN Ref.raw_day END)) Due(day_value)",
            )
        )
        day = _day(as_of if as_of is not None else operating_now().date())
        date_expr = "Due.day_value"
        spec.update(
            dates=("Maturit_YyMmDd",),
            optional_period=True,
            join_args=(day,),
            extra_date_labels=("만기 비교 기준일",),
            period_expr=date_expr,
            criteria=[
                "만기 비교 기준일: " + day,
                "현재 저장된 만기자료 기준 (등록기간 제한 없음)",
            ],
        )
        spec["extra_select"].append(
            "CONVERT(char(8), Ref.as_of_day,112) AS [만기 비교 기준일]"
        )
        dimension(
            "maturity_status",
            "CASE WHEN Ref.raw_day IS NULL THEN N'만기일 미등록' "
            "WHEN Due.day_value IS NULL THEN N'날짜 확인 필요' WHEN Due.day_value=CONVERT(char(8), Ref.as_of_day,112) THEN N'만기 당일' "
            "WHEN Due.day_value>CONVERT(char(8), Ref.as_of_day,112) THEN N'만기 미도래' ELSE N'만기 경과' END",
        )
        dimension(
            "maturity_month",
            "CASE WHEN Ref.raw_day IS NULL THEN N'미등록' "
            "WHEN Due.day_value IS NULL THEN N'날짜 확인 필요' ELSE STUFF(LEFT(Due.day_value,6),5,0,'-') END",
        )
        for bound in ("from", "to"):
            key = "maturity_" + bound
            spec["filters"][key] = (date_expr, "date", 8)
            spec["filter_labels"][key] = labels[key]
            spec["filter_sources"][key] = (p + "Maturit_YyMmDd", "date")
    else:
        spec["related_counts"] = {
            NAMES[o]: "관련 " + NAMES[o] + " 건수" for o in NAMES if o != t
        }
        spec["relation_keys"] = ("어음번호", "어음번호순번")
        seq = "S." + p + ("Note_Seq" if t == "330" else "Note_No_Seq")
        number = "S." + p + "Note_No"
        valid = f"NULLIF(LTRIM(RTRIM({number})),'') IS NOT NULL AND {seq} IS NOT NULL"
        eligible = "S.Rd33_Mortgage_Kind_Gcode='0017' AND S.Rd33_Mortgage_Kind='1'"
        if t == "330":
            valid += " AND " + eligible
        note = f"(SELECT COUNT_BIG(*) FROM dbo.Rddbc320 M WHERE M.Rd32_Note_No={number} AND M.Rd32_Note_No_Seq={seq})"
        spec["joins"].append(
            f"CROSS APPLY (SELECT CASE WHEN {valid} THEN {note} ELSE 0 END) Parent(hit)"
        )
        spec["cardinality_checks"] = ("__note_matches",)
        spec["extra_select"].append("Parent.hit AS [__note_matches]")
        reason = (
            "WHEN COALESCE(S.Rd33_Mortgage_Kind_Gcode,'')<>'0017' OR COALESCE(S.Rd33_Mortgage_Kind,'') NOT IN ('1','3','4','5','6','7') "
            "THEN N'대상 미확정' WHEN S.Rd33_Mortgage_Kind<>'1' THEN N'비대상' "
            if t == "330"
            else ""
        )
        related = related or {}
        if related and (
            related.get("table") not in NAMES
            or related["table"] == t
            or related.keys()
            - {"table", "vendor", "staff", "vendor_name", "staff_name", "from", "to"}
        ):
            raise ValueError("관련 조건을 적용할 다른 원본을 지정해 주세요.")
        join_args = []
        for other in NAMES:
            if other == t:
                continue
            op = "Rd" + other[:2] + "_"
            pred = (
                f"C.{op}Note_No={number} AND C.{op}"
                + ("Note_Seq" if other == "330" else "Note_No_Seq")
                + f"={seq}"
            )
            if other == "330":
                pred += " AND C.Rd33_Mortgage_Kind_Gcode='0017' AND C.Rd33_Mortgage_Kind='1'"
            if related.get("table") == other:
                spec["required_clauses"] = (f"(C{other}.cnt>0 OR Parent.hit>1)",)
                for field in ("vendor", "staff"):
                    value = related.get(field)
                    if not value:
                        continue
                    if not isinstance(value, str) or not 0 < len(value.strip()) <= 5:
                        raise ValueError("관련 거래처·담당자코드를 확인해 주세요.")
                    pred += (
                        f" AND C.{op}Ven_Cd=?"
                        if field == "vendor"
                        else f" AND EXISTS (SELECT 1 FROM dbo.Rddbc030 V WHERE V.Rd03_Ven_Cd=C.{op}Ven_Cd "
                        "AND V.Rd03_Sales_Man=?)"
                    )
                    join_args.append(value.strip())
                for field, column in (
                    ("vendor_name", "V.Rd03_Ven_Nm"),
                    ("staff_name", "U.Rd06_User_Nm"),
                ):
                    value = related.get(field)
                    if value in ("", None):
                        continue
                    if not isinstance(value, str) or not 0 < len(value.strip()) <= 100:
                        raise ValueError("관련 명칭 조건을 확인해 주세요.")
                    staff_join = (
                        " JOIN dbo.Rddbc060 U ON " + vendor_staff_key_match("V", "U")
                        if field == "staff_name"
                        else ""
                    )
                    pred += (
                        f" AND EXISTS (SELECT 1 FROM dbo.Rddbc030 V{staff_join} WHERE V.Rd03_Ven_Cd=C.{op}Ven_Cd "
                        f"AND {column} LIKE ?)"
                    )
                    join_args.append(literal_name_pattern(value.strip()))
                for bound, operator in (("from", ">="), ("to", "<=")):
                    if related.get(bound):
                        pred += (
                            " AND C."
                            + op
                            + ("Receive_YyMmDd" if other == "310" else "Add_Date")
                            + operator
                            + "?"
                        )
                        join_args.append(_day(related[bound]))
                if (
                    related.get("from")
                    and related.get("to")
                    and _day(related["from"]) > _day(related["to"])
                ):
                    raise ValueError("관련 기간을 확인해 주세요.")
            spec["joins"].append(
                f"OUTER APPLY (SELECT COUNT_BIG(*) AS cnt FROM dbo.Rddbc{other} C WHERE "
                f"Parent.hit=1 AND {pred}) C{other}"
            )
            spec["extra_select"].append(
                f"CASE WHEN {valid} THEN C{other}.cnt END AS [관련 {NAMES[other]} 건수]"
            )
        linked = (
            "(C310.cnt>0 OR C330.cnt>0 OR Parent.hit>1)"
            if t == "320"
            else "Parent.hit>=1"
        )
        dimension(
            "link_status",
            f"CASE {reason}WHEN NOT ({valid}) THEN N'키 없음' "
            f"WHEN {linked} THEN N'연결' ELSE N'대응 없음' END",
        )
        spec["criteria"] = [
            "기준 원본: " + NAMES[t],
            "관련 건수는 기준행별이며 합산하지 않음",
        ]
        spec["join_args"] = tuple(join_args)
        if related:
            spec["criteria"].append("관련 원본: " + NAMES[related["table"]])
            spec["criteria"].extend(
                f"{label}: {related[k]}"
                for k, label in (
                    ("vendor", "관련 거래처코드"),
                    ("staff", "관련 담당자코드"),
                    ("vendor_name", "관련 거래처명"),
                    ("staff_name", "관련 담당자명"),
                    ("from", "관련 시작일"),
                    ("to", "관련 종료일"),
                )
                if related.get(k)
            )
    if "side" in labels:
        dimension("side", (
            "CASE WHEN S.Rd32_Receive_Di_Gcode='0023' AND S.Rd32_Receive_Di IN ('11','12') "
            "THEN N'수취' WHEN S.Rd32_Receive_Di_Gcode='0023' AND S.Rd32_Receive_Di IN ('61','62','63') "
            "THEN N'지급' ELSE N'미확인' END" if t == "320" else
            COLLATERAL_SIDE_SQL))
    business = {"310": ("입출금일자","입출금구분명","금액"), "320": ("어음구분명","금액","발행년월일","만기년월일"),
                "330": ("담보종류명","금액","만기년월일","회수 관련 일자","회수 관련 비고")}[t]
    front = (
        ("만기년월일", "만기 비교 기준일")
        if report.startswith("due")
        else ("어음번호", "어음번호순번", *business, *dims, *spec["related_counts"].values())
    )
    spec["leading"] = tuple(
        dict.fromkeys(("거래처명", "거래처 담당자명", *front, *dims, *spec["leading"]))
    )
    return spec


def normalize_report(report, params=None, *, today=None):
    raw = dict(params or {})
    window = raw.pop("maturity_window", None)
    if window not in (None, "default", "all") or (window and not report.startswith("due")):
        raise ValueError("만기기간 선택을 확인해 주세요.")
    target = raw.pop("detail_source", None)
    if target is not None:
        if (report not in {"link320", "link330"} or target not in NAMES
                or target == report[-3:] or raw.get("related")):
            raise ValueError("이력의 관련 상세 원본을 확인해 주세요.")
        filters = raw.get("filters") or {}
        if (not isinstance(filters, dict) or not isinstance(filters.get("note_no"),str)
                or not filters["note_no"].strip() or isinstance(filters.get("note_seq"),(tuple,list))):
            raise ValueError("관련 상세는 번호를 입력하거나 직전 조회에서 선택해 주세요.")
        spec, out = normalize_report("link"+target, {**raw,"related":{"table":report[-3:]}},today=today)
        spec["title"] = REPORTS[report]
        spec["literal_contains"] = ("note_no",) if filters.get("note_seq") in ("",None) else ()
        if not spec["literal_contains"]:
            expr, _, size = spec["filters"]["note_no"]
            spec["filters"]["note_no"] = (expr,"code",size)
        spec["criteria"].insert(0, REPORTS[report]+" / "+NAMES[target]+" 원본 상세")
        out.pop("related")
        out["detail_source"] = target
        return spec, out
    as_of = raw.pop("as_of", None)
    related = raw.pop("related", None)
    due = report.startswith("due")
    if as_of is not None and not due:
        raise ValueError("만기현황에서만 기준일을 지정할 수 있습니다.")
    if related and (due or not isinstance(related, dict)):
        raise ValueError("관련 원본 조건을 확인해 주세요.")
    spec = report_spec(report, as_of=as_of or today, related=related)
    f = raw.get("filters") or {}
    if not isinstance(f, dict):
        raise ValueError("조회조건을 확인해 주세요.")
    if (
        not due
        and isinstance(f.get("note_no"), str)
        and f["note_no"].strip()
        and not isinstance(f.get("note_seq"), (tuple, list))
    ):
        spec["optional_period"] = True
    if due:
        bounded = any(f.get(k) for k in ("maturity_from","maturity_to","maturity_status","maturity_month"))
        if window=="default" and bounded:
            raw.pop("date_from",None)
            raw.pop("date_to",None)
            window = None
        if window!="all" and not bounded and not (raw.get("date_from") or raw.get("date_to")):
            anchor = today or operating_now().date()
            raw["date_from"],raw["date_to"] = calendar_month_period(anchor,forward=True)
            window = "default"
    out = normalize_detail_params(spec, raw, today=today)
    f = out["filters"]
    if related:
        out["related"] = dict(related)
    if due:
        if window:
            out["maturity_window"] = window
        out["as_of"] = spec["join_args"][0]
        if f.get("maturity_status") == "기간 내":
            spec["filters"]["maturity_status"] = (
                "CASE WHEN Due.day_value>=CONVERT(char(8), Ref.as_of_day,112) THEN N'기간 내' END",
                "code",
                30,
            )
        lo = max(filter(None, (out["date_from"], f.get("maturity_from"))), default="")
        hi = min(filter(None, (out["date_to"], f.get("maturity_to"))), default="")
        if (lo and hi and lo > hi) or (
            (lo or hi) and f.get("maturity_status") in STATES[3:]
        ):
            raise ValueError("만기일 범위와 상태가 일치하지 않습니다.")
        if "maturity_status" in f and f["maturity_status"] not in (*STATES, "기간 내"):
            raise ValueError("만기 상태를 확인해 주세요.")
    if "side" in f and f["side"] not in (
            {"수취", "지급", "미확인"}
            if report.endswith("320")
            else {"제공", "수취", "미확인"}
        ):
        raise ValueError("원본의 수취·지급 또는 제공·수취 구분을 확인해 주세요.")
    return spec, out


def _result(report, params=None, *, export=False, expected_scope=None):
    spec, normalized = normalize_report(report, params)
    return read_detail_result(
        spec, normalized, export=export, expected_scope=expected_scope
    )


for _report in REPORTS:
    globals()["get_" + _report + "_result"] = partial(_result, _report)
    globals()["get_" + _report + "_export_df"] = partial(_result, _report, export=True)
