"""VAT-inclusive customer/supplier ledger over disjoint monthly and daily sources."""

from collections import defaultdict
from decimal import Decimal
from itertools import groupby

import pandas as pd

from app.services import erp_table_query_service as common
from app.services.rddbc030_service import (
    COL060_USERNM,
    COL_SALES_MAN,
    vendor_staff_key_match,
)


TITLES = {"sales": "매출원장", "purchase": "매입원장"}
ADDITIONAL_BALANCE_CODES = {"sales": frozenset({"06", "40"}),
                            "purchase": frozenset({"83", "84", "85", "89"})}
MODES = ("거래명세서별", "품목별", "거래처별", "담당자별")
FILTERS = {"vendor_cd", "vendor_name", "staff_cd", "staff_name", "unassigned"}
MONEY = ("공급가액", "세액", "발생액", "현금", "어음", "기타", "기간변동")


def normalize(side, raw=None, today=None):
    raw = dict(raw or {})
    if side not in TITLES or raw.keys() - {
        "date_from",
        "date_to",
        "mode",
        "filters",
        "_display_context",
        "basis",
        "actual_reference",
    }:
        raise ValueError("지원하지 않는 원장 조회조건입니다.")
    if raw.get("basis", "장부") != "장부":
        raise ValueError("실잔고는 별도 ERP 대사 후 제공합니다.")
    mode = raw.get("mode", MODES[0])
    if mode not in MODES or bool(raw.get("date_from")) != bool(raw.get("date_to")):
        raise ValueError("조회단위와 시작·종료일을 확인해 주세요.")
    lo, hi = common.calendar_month_period(today)
    lo, hi = common._day(raw.get("date_from", lo)), common._day(raw.get("date_to", hi))
    requested = raw.get("filters", {})
    if lo > hi or not isinstance(requested, dict) or requested.keys() - FILTERS:
        raise ValueError("기간 또는 조회조건을 확인해 주세요.")
    filters = {
        k: str(v).strip()
        for k, v in requested.items()
        if k != "unassigned" and v and str(v).strip()
    }
    if requested.get("unassigned"):
        if (
            requested["unassigned"] is not True
            or {"staff_cd", "staff_name"} & filters.keys()
        ):
            raise ValueError("담당자와 미등록 조건을 동시에 선택할 수 없습니다.")
        filters["unassigned"] = True
    if not filters:
        raise ValueError("거래처 또는 담당자 조건을 지정해 주세요.")
    return dict(
        date_from=lo,
        date_to=hi,
        mode=mode,
        filters=filters,
        basis="장부",
        actual_reference=raw.get("actual_reference") is True,
        _display_context="panel",
    )


def source_select(side, p, limit):
    """One bounded read; original line keys survive the document projection."""
    sales = side == "sales"
    if side not in TITLES or not isinstance(limit, int) or limit < 1:
        raise ValueError("원장 조회 범위를 확인해 주세요.")
    t, d, io, trans, upper = (
        ("120", "Rd12", "Out", "3", "800")
        if sales
        else ("110", "Rd11", "In", "1", "300")
    )
    where, binds = [], []
    fields = {
        "vendor_cd": "E.vendor",
        "vendor_name": "V.Rd03_Ven_Nm",
        "staff_cd": f"V.{COL_SALES_MAN}",
        "staff_name": f"U.{COL060_USERNM}",
    }
    for k, value in p["filters"].items():
        if k == "unassigned":
            where.append(f"NULLIF(LTRIM(RTRIM(V.{COL_SALES_MAN})), '') IS NULL")
        elif k.endswith("_name"):
            where.append(fields[k] + " LIKE ?")
            binds.append(common.literal_name_pattern(value))
        else:
            where.append(fields[k] + " = ?")
            binds.append(value)
    cut = "<" if sales else ">="
    month = p["date_from"][:6]

    def monthly(num, kind):
        m = f"M.Rd{num}_"
        return f"""SELECT {m}Ven_Cd vendor,'{kind}' kind,{m}Io_YyMm day,{m}Io_YyMm pk_day,
             0 seq,0 doc,{m}Receive_Di code,{m}Receive_Di_Gcode grp,
             {m}Supply_Price supply,{m}Tax_Price tax,{m}Receive_Amt paid,
             '' product,MC.Rd01_Hnm descr,0 qty,'' standard,NULL unit_cost
      FROM dbo.Rddbc{num}0 M LEFT JOIN dbo.Rddbc010 MC ON MC.Rd01_Gcode={m}Receive_Di_Gcode AND MC.Rd01_Tcode={m}Receive_Di
      WHERE {m}Io_YyMm < ? AND {m}Receive_Di {cut} '50'"""

    months = [monthly("26", "month")]
    if p["actual_reference"]:
        months.append(monthly("27", "actual"))
    sql = f"""WITH Events AS (
      {" UNION ALL ".join(months)}
      UNION ALL
      SELECT I.{d}_Ven_Cd,'item',I.{d}_Trans_YyMmDd,I.{d}_{io}_YyMmDd,I.{d}_{io}_Seq,
             I.{d}_Trans_Seq,I.{d}_Io_Gu,'',I.{d}_Fin_Supply_Price,I.{d}_Fin_Tax_Price,0,
             I.{d}_Physic_Cd,P.Rd04_Physic_Nm,I.{d}_Quantity,P.Rd04_Standard,I.{d}_Fin_Unit_Cost
      FROM dbo.Rddbc{t} I LEFT JOIN dbo.Rddbc040 P ON P.Rd04_Physic_Cd=I.{d}_Physic_Cd
      WHERE I.{d}_Trans_Di='{trans}' AND I.{d}_Io_Gu < '{upper}' AND I.{d}_Trans_YyMmDd BETWEEN ? AND ?
      UNION ALL
      SELECT R.Rd31_Ven_Cd,'payment',R.Rd31_Receive_YyMmDd,R.Rd31_Receive_YyMmDd,
             R.Rd31_Receive_Seq,0,R.Rd31_Receive_Di,R.Rd31_Receive_Di_Gcode,0,0,R.Rd31_Receive_Amt,
             '',C.Rd01_Hnm,0,'',NULL
      FROM dbo.Rddbc310 R LEFT JOIN dbo.Rddbc010 C ON C.Rd01_Gcode=R.Rd31_Receive_Di_Gcode AND C.Rd01_Tcode=R.Rd31_Receive_Di
      WHERE R.Rd31_Receive_Di {cut} '50' AND R.Rd31_Receive_YyMmDd BETWEEN ? AND ?
    ) SELECT TOP ({limit + 1}) E.*,V.Rd03_Ven_Nm vendor_name,V.{COL_SALES_MAN} staff,U.{COL060_USERNM} staff_name
      FROM Events E LEFT JOIN dbo.Rddbc030 V ON V.Rd03_Ven_Cd=E.vendor
      LEFT JOIN dbo.Rddbc060 U ON {vendor_staff_key_match("V", "U")} WHERE {" AND ".join(where)}"""
    return sql, (
        *([month] * len(months)),
        month + "01",
        p["date_to"],
        month + "01",
        p["date_to"],
        *binds,
    )


def _money(value):
    if (
        not isinstance(value, (int, Decimal))
        or isinstance(value, bool)
        or value != int(value)
    ):
        raise ValueError("원본 정수 금액 또는 수량을 확인할 수 없습니다.")
    return int(value)


def _values(side, r):
    kind, code = r["kind"], r["code"]
    if kind != "item" and r["grp"] != "0023":
        raise ValueError("월/입출금 코드그룹이 일치하지 않습니다.")
    if kind == "item" or (
        kind == "month" and code == ("00" if side == "sales" else "50")
    ):
        supply, tax = _money(r["supply"]), _money(r["tax"])
        return (supply, tax, supply + tax, 0, 0, 0, supply + tax)
    amt = _money(r["paid"])
    if side == "sales" and code == "32":
        return (
            0,
        ) * 7  # Excluded from both monthly and daily branches of the ERP sales report.
    cash = {"01", "02", "03"} if side == "sales" else {"51", "52", "53"}
    note = {"11", "12"} if side == "sales" else {"61", "62", "63"}
    other = ({"21", "22", "31"} if side == "sales" else {"71", "72", "81"}) | ADDITIONAL_BALANCE_CODES[side]
    if code in cash or ("카드" in (r["descr"] or "") and code not in {"32", "82"}):
        idx = 3
    elif code in note:
        idx = 4
    elif code in other:
        idx = 5
    elif amt == 0:
        return (0,) * 7
    else:
        raise ValueError(
            f"입출금구분 {code}의 잔고 반영을 확인해야 합니다. 확정 잔고를 제공하지 않습니다."
        )
    v = [0] * 7
    v[idx], v[-1] = amt, -amt
    return tuple(v)


def _sum(vectors):
    return tuple(map(sum, zip((0,) * len(MONEY), *vectors)))


def calculate(side, p, frame):
    """All views derive from the exact same checked primary-key population."""
    lo, hi, mode = p["date_from"], p["date_to"], p["mode"]
    vendors, seen, summaries, output = defaultdict(list), set(), [], []
    actual = {}
    for raw in frame.to_dict("records"):
        r = {k: v.strip() if isinstance(v, str) else v for k, v in raw.items()}
        k, v, day = r["kind"], r["vendor"], r["day"]
        is_month = k in {"month", "actual"}
        key = (
            (k, v, day, r["code"])
            if is_month
            else (k, v, r["pk_day"], r["seq"])
            if k == "item"
            else (k, day, r["seq"])
        )
        if (
            k not in {"item", "month", "actual", "payment"}
            or not v
            or None in key
            or key in seen
        ):
            raise ValueError("원장 원본키가 누락되었거나 중복되었습니다.")
        common._day(day + "01" if is_month else day)
        if not (day < lo[:6] if is_month else lo[:6] + "01" <= day <= hi):
            raise ValueError("원장 원본의 날짜 범위가 다릅니다.")
        seen.add(key)
        if k == "actual":
            if actual.get(v, 0) is not None:
                try:
                    if r["code"] in {"32", "82"} and _money(r["paid"]):
                        raise ValueError("실잔고 조정할인 미확정")
                    actual[v] = (
                        actual.get(v, 0) + _values(side, dict(r, kind="month"))[-1]
                    )
                except ValueError:
                    actual[v] = None
            continue
        if side == "sales" and k != "item" and r["code"] == "32" and r["grp"] == "0023":
            continue
        r["values"] = _values(side, r)
        vendors[v].append(r)
    for vendor, rr in sorted(vendors.items()):
        master = rr[0]
        base = {
            "거래처코드": vendor,
            "거래처명": master["vendor_name"],
            "담당자코드": master["staff"],
            "담당자명": master["staff_name"],
        }
        prior = [r for r in rr if r["day"] < lo]
        opening = (
            sum(r["values"][-1] for r in prior)
            if any(r["kind"] == "month" for r in prior)
            else None
        )
        balance = opening

        def emit(kind, day, values=None, **extra):
            output.append(
                {
                    **base,
                    "일자": day,
                    "행구분": kind,
                    **dict(zip(MONEY, values or (None,) * 7)),
                    "잔고": balance,
                    **extra,
                }
            )

        emit("기초잔고", lo)
        if p["actual_reference"]:
            output[-1]["시작월 전 실변동 누적(참고)"] = actual.get(vendor)
        events = sorted(
            (r for r in rr if r["day"] >= lo),
            key=lambda r: (
                r["day"],
                r["kind"] != "item",
                r["doc"] if r["kind"] == "item" else r["seq"],
                r["pk_day"],
                r["seq"],
            ),
        )
        total = (0,) * 7
        for month, monthly in groupby(events, key=lambda r: r["day"][:6]):
            month_total = (0,) * 7
            for (day, kind, seq), group in groupby(
                monthly,
                key=lambda r: (
                    r["day"],
                    r["kind"],
                    r["doc"] if r["kind"] == "item" else r["seq"],
                ),
            ):
                lines = list(group)
                val = _sum(r["values"] for r in lines)
                month_total = _sum((month_total, val))
                rows = lines if mode == "품목별" else [lines[0]]
                for r in rows:
                    x = r["values"] if mode == "품목별" else val
                    balance = balance + x[-1] if balance is not None else None
                    item = kind == "item" and mode == "품목별"
                    emit(
                        "품목" if item else "명세서" if kind == "item" else "입출금",
                        day,
                        x,
                        원본키=(
                            f"{r['pk_day']}/{vendor}/{r['seq']}"
                            if item
                            else f"{day}/{seq}"
                            if kind == "payment"
                            else f"{'3' if side == 'sales' else '1'}/{day}/{vendor}/{seq}"
                        ),
                        명세서순번=seq if kind == "item" else None,
                        원본건수=1 if item else len(lines),
                        제품코드=r["product"] if item else None,
                        제품명=r["descr"] if item else None,
                        규격=r.get("standard") if item else None,
                        단가=r.get("unit_cost") if item else None,
                        적요=r["descr"] if item or kind == "payment" else None,
                        수량=_money(r["qty"]) if item else None,
                    )
            emit("월계(조회기간 내)", month, month_total)
            total = _sum((total, month_total))
        emit("기간계", hi, total)
        emit("기말잔고", hi)
        summaries.append(
            {
                **base,
                **dict(zip(MONEY, total)),
                "기초잔고": opening,
                "기말잔고": balance,
            }
        )
        if p["actual_reference"]:
            summaries[-1]["시작월 전 실변동 누적(참고)"] = actual.get(vendor)
    if mode == "담당자별":
        output = []
        for staff, rows in groupby(
            sorted(summaries, key=lambda x: x["담당자코드"] or ""),
            key=lambda x: x["담당자코드"] or "",
        ):
            rows = list(rows)
            output.append(
                {
                    "담당자코드": staff,
                    "담당자명": rows[0]["담당자명"],
                    "거래처수": len(rows),
                    **{
                        k: sum(r[k] for r in rows)
                        if all(r[k] is not None for r in rows)
                        else None
                        for k in (
                            *MONEY,
                            "기초잔고",
                            "기말잔고",
                            *(
                                ["시작월 전 실변동 누적(참고)"]
                                if p["actual_reference"]
                                else []
                            ),
                        )
                    },
                }
            )
    elif mode == "거래처별":
        output = summaries
    df = pd.DataFrame(output, dtype=object)
    leading = [
        "거래처코드",
        "거래처명",
        "담당자코드",
        "담당자명",
        "일자",
        "행구분",
        "명세서순번",
        "제품코드",
        "제품명",
        "규격",
        "단가",
        "적요",
        "수량",
        "기초잔고",
    ]
    return df.reindex(
        columns=list(dict.fromkeys([c for c in leading if c in df] + list(df)))
    ), sum(r["기초잔고"] is None for r in summaries)


def _result(side, raw=None, *, expected_scope=None, export=False):
    p = normalize(side, raw)
    if p["mode"] not in MODES[:2] or not p["filters"].get("vendor_cd"):
        raise ValueError("원장은 거래처 한 곳을 선택하고 거래명세서별 또는 품목별로 조회해 주세요.")
    if set(p["filters"]) - {"vendor_cd", "vendor_name"}:
        raise ValueError("담당자는 거래처 후보검색에서 선택해 주세요.")
    scope = common.query_scope("IO_READ", expected=expected_scope, export=export)
    limits = common.registered_query_limits(p)
    sql, binds = source_select(side, p, limits.source_top)
    src = common.execute_bound_select(sql, binds, company_id=scope["company_id"])
    common.query_scope("IO_READ", expected=scope, export=export)
    if len(src) > limits.source_top:
        raise ValueError(
            "원본 조회상한을 초과했습니다. 거래처 또는 기간을 좁혀 주세요."
        )
    df, unknown = calculate(side, p, src)
    if len(df) > limits.export_limit_rows:
        raise ValueError("전체 원장 출력상한을 초과했습니다. 조회조건을 좁혀 주세요.")
    if export:
        return df
    shown = df.head(limits.display_top)
    summary = f"{p['date_from']} ~ {p['date_to']} · 장부(세포함) · {p['mode']} · 월계는 조회기간 내 거래만 포함"
    summary += " · " + (
        "현금/어음/기타=수금" if side == "sales" else "현금/어음/기타=지불"
    )
    summary += f" · 회사 {scope['company_id']} · 전체 출력 {len(df):,}행"
    if not df.empty and p["mode"] in MODES[:2]:
        detail = "명세서" if p["mode"] == MODES[0] else "품목"
        counts = df["행구분"].value_counts()
        summary += f" ({detail} {counts.get(detail, 0):,}행, 입출금 {counts.get('입출금', 0):,}행, 잔고·계 행 포함)"
    labels = {
        "vendor_cd": "거래처코드",
        "vendor_name": "거래처명",
        "staff_cd": "담당자코드",
        "staff_name": "담당자명",
    }
    summary += " · " + ", ".join(
        "담당자 미등록" if key == "unassigned" else f"{labels[key]}: {val}"
        for key, val in p["filters"].items()
    )
    if p["actual_reference"]:
        summary += " · 실 참고값은 시작월 이전 R270 변동 누적(공란: 미확정), 조회 종료일 실잔고가 아닙니다."
    if unknown:
        summary += f" · 이전 월자료 없는 {unknown}개 거래처: 기초·기말 미확정(공란)"
    out = common.build_feature_result(
        table=side + "_ledger",
        title=TITLES[side],
        params=p,
        df=shown,
        summary_md=summary,
    )
    out.update(
        df=df,
        df_display=shown,
        columns=list(df.columns),
        records=shown.to_dict("records"),
    )
    out["meta"].update(
        query_scope=scope,
        query_summary=summary,
        full_source_verified=True,
        exact_columns=list(MONEY)
        + ["잔고", "기초잔고", "기말잔고", "수량", "시작월 전 실변동 누적(참고)"],
        date_columns=["일자"],
        integer_columns=["원본건수", "명세서순번", "거래처수"],
        row_count_total=len(df),
        row_count=len(df),
        row_count_display=len(shown),
        displayed_rows=len(shown),
        export_row_count=len(df),
        source_table=side + "_ledger",
        analysis_roles={
            "date": "일자", "amount": "발생액",
            "metric_aliases": ("매출액" if side == "sales" else "매입액",),
            "vendor": "거래처명", "staff": "담당자명",
            "staff_keys": {"담당자명": "담당자코드"},
            "dimensions": ("거래처명", "담당자명", "행구분", "제품명"),
            "codes": ("거래처코드", "담당자코드", "제품코드"),
            "row_filter": ("행구분", ("명세서", "품목")),
        },
    )
    opening = df.iloc[0]["잔고"] if not df.empty else None
    total_row = df.loc[df["행구분"] == "기간계"] if "행구분" in df else df
    closing = df.iloc[-1]["잔고"] if not df.empty else None
    if len(total_row) == 1:
        total = total_row.iloc[0]
        out["meta"]["ledger_summary"] = {
            "거래처코드": p["filters"]["vendor_cd"],
            "거래처명": df.iloc[0]["거래처명"],
            "담당자코드": df.iloc[0]["담당자코드"],
            "담당자명": df.iloc[0]["담당자명"],
            "조회기간": f"{p['date_from']} ~ {p['date_to']}",
            "이월금액": opening,
            ("출고 공급가액 합계" if side == "sales" else "입고 공급가액 합계"): total["공급가액"],
            ("출고 세액 합계" if side == "sales" else "입고 세액 합계"): total["세액"],
            ("매출금액 합계" if side == "sales" else "매입금액 합계"): total["발생액"],
            ("입금 합계" if side == "sales" else "출금 합계"): sum(total[k] for k in ("현금", "어음", "기타")),
            "잔액": closing,
        }
    hidden = ["거래처코드", "거래처명", "담당자코드", "담당자명",
              "원본키", "원본건수", "명세서순번"]
    if p["mode"] == "거래명세서별":
        hidden += ["제품코드", "제품명", "규격", "단가", "수량"]
    else:
        hidden += ["적요"]
    amount_label = "매출액" if side == "sales" else "매입액"
    out["df_display"] = shown.drop(columns=hidden, errors="ignore").rename(columns={"발생액": amount_label})
    out["meta"]["display_column_sources"] = {amount_label: "발생액"}
    out["meta"]["exact_columns"] = list(dict.fromkeys(
        [*out["meta"]["exact_columns"], amount_label]
    ))
    out["columns"] = list(out["df_display"].columns)
    out["records"] = out["df_display"].to_dict("records")
    return out


def get_sales_result(params=None, **kw):
    return _result("sales", params, **kw)


def get_purchase_result(params=None, **kw):
    return _result("purchase", params, **kw)


def get_sales_export_df(params=None, **kw):
    return _result("sales", params, export=True, **kw)


def get_purchase_export_df(params=None, **kw):
    return _result("purchase", params, export=True, **kw)
