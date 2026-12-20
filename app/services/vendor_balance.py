"""Company-scoped, vendor-grain book and actual balance vectors for L4/L5.

This service has no menu or NLQ registration. SQL reads bounded source sets;
``calculate`` is deliberately DB-free so source totals and balance policy can be
reconciled independently before a user-facing balance report is published.
"""

from __future__ import annotations

from calendar import monthrange
from collections import defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation
from itertools import batched
from time import perf_counter

import pandas as pd

from app.services import erp_table_query_service as common
from app.services import transaction_ledger as ledger
from app.services.product_master_filter_contract import classify_product_prescription_semantic
from app.services.rddbc030_service import (
    COL060_USERNM,
    COL_SALES_MAN,
    _scope_clause,
    vendor_staff_key_match,
)


SIDES = {"sales": ("120", "Rd12", "Out", "3", "800"),
         "purchase": ("110", "Rd11", "In", "1", "300")}
CLASS_SCOPES = ("maker", "account_purchase", "purchase", "account_sales", "sales")
OPTIONAL_SCOPES = {"sales": {"sales", "account_sales", "cost_apply", "stock_apply"},
                   "purchase": {"purchase", "account_purchase", "maker"}}
PAYMENT_COLUMNS = ("현금", "대체", "어음·유가증권", "카드", "할인", "조정", "기타")
ITEM_COLUMNS = ("전문약금액", "일반약금액", "기타금액", "품목할인액")
BALANCE_COLUMNS = ("이월장부잔고", "이월실잔고", "이월에누리잔고",
                   "기간장부변동", "기간실변동", "기말장부잔고", "기말실잔고", "기말에누리잔고")
ADDITIVE_COLUMNS = ("공급가액", "세액", "합계금액", *ITEM_COLUMNS,
                    "입출금합계", *PAYMENT_COLUMNS, *BALANCE_COLUMNS)
CLASS_LABELS = {"maker": "제조사", "account_purchase": "일반매입",
                "purchase": "매입", "account_sales": "일반매출", "sales": "매출",
                "cost_apply": "단가적용처", "stock_apply": "재고적용처",
                "other": "기타"}
ACTUAL_DAILY_CODES = {"sales": {"01", "02", "03", "04", "11", "12"} | ledger.ADDITIONAL_BALANCE_CODES["sales"],
                      "purchase": {"51", "52", "53", "61", "62", "63"} | ledger.ADDITIONAL_BALANCE_CODES["purchase"]}
SPECIAL_DAILY_CODES = {"21", "22", "31", "32", "71", "72", "81", "82"}
DEFAULT_VENDOR_BATCH_SIZE = 250
DEFAULT_PRODUCT_BATCH_SIZE = 100
MONTHLY_BULK_PAGES = 16
SQL_BIND_SAFE = 2100 - 32


def _text(value):
    return str(value).strip() if value is not None else ""


def _integer(value):
    return ledger._money(value)


def _month(value):
    text = _text(value).replace("-", "")
    if len(text) != 6 or not text.isascii() or not text.isdigit():
        raise ValueError("조회 년월을 확인해 주세요.")
    monthrange(int(text[:4]), int(text[4:]))
    return text


def _balance_bound(value):
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise ValueError("잔고 조건은 정수 금액으로 입력해 주세요.") from None
    if not number.is_finite() or number != number.to_integral_value() or abs(number) >= 10**18:
        raise ValueError("잔고 조건의 금액 범위를 확인해 주세요.")
    return int(number)


def normalize(side, raw=None, *, today=None):
    raw = dict(raw or {})
    allowed = {"period_mode", "date_from", "date_to", "month_from", "month_to",
               "filters", "balance_basis", "balance_min", "balance_max"}
    if side not in SIDES or raw.keys() - allowed:
        raise ValueError("지원하지 않는 잔고내역서 조건입니다.")
    today = today or date.today()
    mode = raw.get("period_mode", "day")
    if mode not in {"day", "month"}:
        raise ValueError("월 또는 일자 조회기준을 선택해 주세요.")
    if mode == "month":
        if raw.get("date_from") or raw.get("date_to"):
            raise ValueError("월과 일자 조건을 함께 입력할 수 없습니다.")
        first = _month(raw.get("month_from", today.strftime("%Y%m")))
        last = _month(raw.get("month_to", first))
        lo, hi = first + "01", last + f"{monthrange(int(last[:4]), int(last[4:]))[1]:02d}"
        if last == today.strftime("%Y%m"):
            hi = min(hi, today.strftime("%Y%m%d"))
    else:
        if raw.get("month_from") or raw.get("month_to") or bool(raw.get("date_from")) != bool(raw.get("date_to")):
            raise ValueError("시작·종료일을 함께 입력해 주세요.")
        lo = common._day(raw.get("date_from", today.replace(day=1)))
        hi = common._day(raw.get("date_to", today))
    if lo > hi:
        raise ValueError("시작일이 종료일보다 늦습니다.")
    requested = raw.get("filters", {})
    allowed_filters = {"vendor_cd", "vendor_codes", "vendor_name", "vendor_names", "staff_codes", "staff_name",
                       "unassigned", "vendor_scope", "vendor_group", "vendor_kind"}
    if not isinstance(requested, dict) or requested.keys() - allowed_filters:
        raise ValueError("지원하지 않는 거래처 조건입니다.")
    requested = requested.copy()
    for key, plural in (("vendor_cd", "vendor_codes"), ("vendor_name", "vendor_names")):
        value = requested.get(key)
        if isinstance(value, str) and value.strip():
            parts = common.split_filter_values(value, codes=key == "vendor_cd")
            if len(parts) > 1:
                if requested.get(plural):
                    raise ValueError("거래처 조건을 중복 지정할 수 없습니다.")
                del requested[key]
                requested[plural] = parts
            else:
                requested[key] = parts[0]
    filters = {}
    for key in ("vendor_cd", "vendor_name", "staff_name", "vendor_scope"):
        value = requested.get(key)
        if value is not None and _text(value):
            if not isinstance(value, str) or len(value.strip()) > 100:
                raise ValueError("거래처 조건 형식을 확인해 주세요.")
            filters[key] = value.strip()
    for key in ("vendor_group", "vendor_kind"):
        values = requested.get(key, ())
        if isinstance(values, str):
            values = (values,) if values.strip() else ()
        if not isinstance(values, (tuple, list)) or len(values) > 100:
            raise ValueError("거래처그룹·종류 선택을 확인해 주세요.")
        values = tuple(dict.fromkeys(_text(value) for value in values))
        if any(not value or len(value) > 30 for value in values):
            raise ValueError("거래처그룹·종류 선택을 확인해 주세요.")
        if values:
            filters[key] = values
    names = requested.get("vendor_names", ())
    if not isinstance(names, (list, tuple)) or len(names) > 100:
        raise ValueError("거래처명 목록을 확인해 주세요.")
    if names:
        if "vendor_name" in filters or any(not isinstance(n, str) or not n.strip() or len(n) > 100 for n in names):
            raise ValueError("거래처명 목록의 형식을 확인해 주세요.")
        filters["vendor_names"] = tuple(dict.fromkeys(n.strip() for n in names))
    vendor_codes = requested.get("vendor_codes", ())
    if isinstance(vendor_codes, str):
        vendor_codes = (vendor_codes,)
    if not isinstance(vendor_codes, (tuple, list)) or len(vendor_codes) >= SQL_BIND_SAFE:
        raise ValueError("거래처코드 목록을 확인해 주세요.")
    vendor_codes = tuple(dict.fromkeys(_text(code) for code in vendor_codes))
    if any(not code or len(code) > 30 for code in vendor_codes) or (vendor_codes and "vendor_cd" in filters):
        raise ValueError("거래처코드 목록과 단일 코드를 함께 사용할 수 없습니다.")
    if vendor_codes:
        filters["vendor_codes"] = vendor_codes
    scope = filters.get("vendor_scope")
    if scope and scope not in OPTIONAL_SCOPES[side]:
        raise ValueError("매출처·매입처 거래처구분을 확인해 주세요.")
    codes = requested.get("staff_codes", ())
    if isinstance(codes, str):
        codes = (codes,)
    if not isinstance(codes, (tuple, list)) or len(codes) > 100:
        raise ValueError("담당자코드 목록을 확인해 주세요.")
    codes = tuple(dict.fromkeys(_text(code) for code in codes))
    if any(not code or len(code) > 20 for code in codes):
        raise ValueError("담당자코드 목록을 확인해 주세요.")
    if codes:
        filters["staff_codes"] = codes
    if requested.get("unassigned") is not None:
        if requested["unassigned"] is not True or codes or filters.get("staff_name"):
            raise ValueError("미등록 담당자와 담당자 조건을 함께 선택할 수 없습니다.")
        filters["unassigned"] = True
    basis = raw.get("balance_basis", "장부")
    if basis not in {"장부", "실"}:
        raise ValueError("장부 또는 실잔고 기준을 선택해 주세요.")
    bounds = {k: _balance_bound(raw[k]) for k in ("balance_min", "balance_max")
              if raw.get(k) is not None and raw[k] != ""}
    if bounds.get("balance_min", -(10**18)) > bounds.get("balance_max", 10**18):
        raise ValueError("잔고 범위의 시작값이 종료값보다 큽니다.")
    return dict(side=side, period_mode=mode, date_from=lo, date_to=hi,
                filters=filters, balance_basis=basis, **bounds)


def _month_end(month):
    return month + f"{monthrange(int(month[:4]), int(month[4:]))[1]:02d}"


def _completed_months(params, *, today=None):
    today = common._day(today or date.today())
    lo, hi = params["date_from"], params["date_to"]
    months = []
    index = int(lo[:4]) * 12 + int(lo[4:6]) - 1
    end_index = int(hi[:4]) * 12 + int(hi[4:6]) - 1
    while index <= end_index:
        year, offset = divmod(index, 12)
        month = f"{year:04d}{offset + 1:02d}"
        if (month + "01" >= lo and _month_end(month) <= hi
                and _month_end(month) < today):
            months.append(month)
        index += 1
    return tuple(months)


def _same_side(side, code):
    code = _text(code)
    return bool(code) and ((code < "50") if side == "sales" else (code >= "50"))


def vendor_select(side, params, limit, *, after_vendor=None):
    """Reuse the existing R030 code-range taxonomy and current-staff join."""
    if side not in SIDES or not 1 <= limit < SQL_BIND_SAFE:
        raise ValueError("거래처 조회상한을 확인해 주세요.")
    f, clauses, args = params["filters"], [], []
    base_scope = "sales_history" if side == "sales" else "purchase_history"
    clauses.append(_scope_clause(base_scope, "V"))
    if f.get("vendor_scope"):
        clauses.append(_scope_clause(f["vendor_scope"], "V"))
    if "vendor_cd" in f:
        clauses.append("LTRIM(RTRIM(V.Rd03_Ven_Cd)) = ?")
        args.append(f["vendor_cd"])
    for key, col in (("vendor_group", "V.Rd03_Ven_Group"),
                     ("vendor_kind", "V.Rd03_Ven_Kind")):
        if key in f:
            values = f[key]
            clauses.append(f"LTRIM(RTRIM({col})) IN ({','.join('?' for _ in values)})")
            args.extend(values)
    if f.get("vendor_codes"):
        clauses.append(f"LTRIM(RTRIM(V.Rd03_Ven_Cd)) IN ({','.join('?' for _ in f['vendor_codes'])})")
        args.extend(f["vendor_codes"])
    for key, col in (("vendor_name", "V.Rd03_Ven_Nm"), ("staff_name", f"U.{COL060_USERNM}")):
        if key in f:
            clauses.append(f"{col} LIKE ?")
            args.append(common.literal_name_pattern(f[key]))
    if f.get("vendor_names"):
        clauses.append("(" + " OR ".join("V.Rd03_Ven_Nm LIKE ?" for _ in f["vendor_names"]) + ")")
        args.extend(common.literal_name_pattern(name) for name in f["vendor_names"])
    if f.get("staff_codes"):
        marks = ",".join("?" for _ in f["staff_codes"])
        clauses.append(f"V.{COL_SALES_MAN} IN ({marks})")
        args.extend(f["staff_codes"])
    if f.get("unassigned"):
        clauses.append(f"NULLIF(LTRIM(RTRIM(V.{COL_SALES_MAN})), '') IS NULL")
    if after_vendor is not None:
        clauses.append("V.Rd03_Ven_Cd > ?")
        args.append(_text(after_vendor))
    if len(args) > SQL_BIND_SAFE:
        raise ValueError("거래처 조건의 SQL 바인딩 수를 확인해 주세요.")
    category = "CASE " + " ".join(
        f"WHEN {_scope_clause(scope, 'V')} THEN '{scope}'" for scope in CLASS_SCOPES
    ) + " ELSE 'other' END"
    sql = f"""SELECT TOP ({limit + 1}) V.Rd03_Ven_Cd vendor,V.Rd03_Ven_Nm vendor_name,
      V.{COL_SALES_MAN} staff,U.{COL060_USERNM} staff_name,
      V.Rd03_Ven_Group group_code,G.Rd01_Hnm group_name,
      V.Rd03_Ven_Kind kind_code,K.Rd01_Hnm kind_name,
      {category} vendor_class
      FROM dbo.Rddbc030 V LEFT JOIN dbo.Rddbc060 U ON {vendor_staff_key_match('V', 'U')}
      LEFT JOIN dbo.Rddbc010 G ON G.Rd01_Gcode=V.Rd03_Ven_Group_Gcode AND G.Rd01_Tcode=V.Rd03_Ven_Group
      LEFT JOIN dbo.Rddbc010 K ON K.Rd01_Gcode=V.Rd03_Ven_Kind_Gcode AND K.Rd01_Tcode=V.Rd03_Ven_Kind
      WHERE {' AND '.join(clauses)} ORDER BY V.Rd03_Ven_Cd"""
    return sql, tuple(args)


def current_vendor_staff_options(side, *, expected_scope=None):
    """Staff assigned to current vendors, including codes lacking an R060 name."""
    if side not in SIDES:
        raise ValueError("매출처·매입처 구분을 확인해 주세요.")
    scope = common.query_scope("IO_READ", expected=expected_scope)
    base_scope = "sales_history" if side == "sales" else "purchase_history"
    sql = f"""SELECT DISTINCT TOP (5001) LTRIM(RTRIM(V.{COL_SALES_MAN})) staff,
      U.{COL060_USERNM} staff_name
      FROM dbo.Rddbc030 V LEFT JOIN dbo.Rddbc060 U ON {vendor_staff_key_match('V', 'U')}
      WHERE {_scope_clause(base_scope, 'V')}
        AND NULLIF(LTRIM(RTRIM(V.{COL_SALES_MAN})), '') IS NOT NULL
      ORDER BY staff"""
    rows = common.execute_bound_select(sql, (), company_id=scope["company_id"])
    common.query_scope("IO_READ", expected=scope)
    if len(rows) > 5000:
        raise ValueError("담당자 목록 상한을 초과했습니다.")
    return {_text(row.staff): _text(row.staff_name) or "명칭 미확인"
            for row in rows.itertuples(index=False) if _text(row.staff)}


def balance_code_options(gcode, scope):
    from app.services import rddbc010_service as codes
    common.query_scope("IO_READ", expected=scope)
    rows = codes.search_rows(company_id=scope["company_id"], session_epoch=scope["epoch"],
                             gcode=gcode, top=2000)
    common.query_scope("IO_READ", expected=scope)
    return {str(row.Rd01_Tcode).strip(): str(row.Rd01_Hnm).strip()
            for row in rows.itertuples(index=False) if str(row.Rd01_Tcode).strip()}


def _monthly_select(side, params, limit, *, today=None, vendors=(), vendor_bounds=None,
                    bulk=False):
    """One monthly aggregation shape for selected pages and full-scope ranges."""
    if side not in SIDES or limit < 1 or vendor_bounds is None and bulk:
        raise ValueError("월집계 거래처 범위를 확인해 주세요.")
    vendors = tuple(vendors)
    marks = ",".join("?" for _ in vendors)
    start_month = params["date_from"][:6]
    complete = _completed_months(params, today=today)
    direction = "<" if side == "sales" else ">="
    month_clause = "(M.Rd{n}_Io_YyMm < ?" + (f" OR M.Rd{{n}}_Io_YyMm IN ({','.join('?' for _ in complete)})" if complete else "") + ")"
    def month_source(n, basis):
        prefix = f"Rd{n}_"
        if bulk:
            match = f"M.{prefix}Ven_Cd BETWEEN ? AND ?"
        else:
            range_clause = f"M.{prefix}Ven_Cd BETWEEN ? AND ? AND " if vendor_bounds else ""
            match = f"{range_clause}M.{prefix}Ven_Cd IN ({marks})"
        return f"""SELECT '{basis}' basis,M.{prefix}Ven_Cd vendor,MIN(M.{prefix}Io_YyMm) month,
          M.{prefix}Receive_Di code,M.{prefix}Receive_Di_Gcode grp,
          COUNT_BIG(*) source_rows,
          SUM(M.{prefix}Supply_Price) supply,SUM(M.{prefix}Tax_Price) tax,
          SUM(M.{prefix}Receive_Amt) paid,
          SUM(CASE WHEN M.{prefix}Supply_Price IS NULL THEN 1 ELSE 0 END) supply_nulls,
          SUM(CASE WHEN M.{prefix}Tax_Price IS NULL THEN 1 ELSE 0 END) tax_nulls,
          SUM(CASE WHEN M.{prefix}Receive_Amt IS NULL THEN 1 ELSE 0 END) paid_nulls
          FROM dbo.Rddbc{n}0 M WHERE {match}
          AND M.{prefix}Receive_Di {direction} '50'
          AND {month_clause.format(n=n)}
          GROUP BY M.{prefix}Ven_Cd,M.{prefix}Receive_Di,M.{prefix}Receive_Di_Gcode,
          CASE WHEN M.{prefix}Io_YyMm < ? THEN 'prior' ELSE M.{prefix}Io_YyMm END"""

    sql = f"SELECT TOP ({limit + 1}) * FROM ({month_source('26', 'book')} UNION ALL {month_source('27', 'actual')}) S"
    def args():
        bounds = tuple(vendor_bounds) if vendor_bounds else ()
        return (*bounds, *(vendors if not bulk else ()), start_month, *complete, start_month)
    return sql, (*args(), *args())


def _period_aux_select(side, params, limit, *, vendors=(), vendor_bounds=None, bulk=False):
    """Payment and header aggregates share the exact and full-scope shapes."""
    if side not in SIDES or limit < 1 or (bulk and vendor_bounds is None):
        raise ValueError("기간 원천 거래처 범위를 확인해 주세요.")
    vendors = tuple(vendors)
    marks = ",".join("?" for _ in vendors)
    lo, hi = params["date_from"], params["date_to"]
    table, prefix, io, trans, upper = SIDES[side]
    direction = "<" if side == "sales" else ">="
    scope = "sales_history" if side == "sales" else "purchase_history"

    def relation(alias, vendor_col):
        bounds = f"{alias}.{vendor_col} BETWEEN ? AND ? AND " if vendor_bounds else ""
        if bulk:
            join = f"JOIN dbo.Rddbc030 V ON V.Rd03_Ven_Cd={alias}.{vendor_col}"
            return join, bounds + _scope_clause(scope, "V")
        return "", bounds + f"{alias}.{vendor_col} IN ({marks})"

    payment_join, payment_where = relation("R", "Rd31_Ven_Cd")
    header_join, header_where = relation("H", "Rd13_Ven_Cd")
    payments = f"""SELECT TOP ({limit + 1}) R.Rd31_Ven_Cd vendor,MIN(R.Rd31_Receive_YyMmDd) day,
      R.Rd31_Receive_Di code,R.Rd31_Receive_Di_Gcode grp,
      COUNT_BIG(*) source_rows,SUM(R.Rd31_Receive_Amt) paid,
      SUM(CASE WHEN R.Rd31_Receive_Amt IS NULL THEN 1 ELSE 0 END) paid_nulls
      FROM dbo.Rddbc310 R {payment_join}
      WHERE {payment_where} AND R.Rd31_Receive_YyMmDd BETWEEN ? AND ?
      AND R.Rd31_Receive_Di {direction} '50'
      GROUP BY R.Rd31_Ven_Cd,LEFT(R.Rd31_Receive_YyMmDd,6),
      CASE WHEN R.Rd31_Receive_YyMmDd < ? THEN 0 ELSE 1 END,
      R.Rd31_Receive_Di,R.Rd31_Receive_Di_Gcode"""
    headers = f"""SELECT TOP ({limit + 1}) H.Rd13_Ven_Cd vendor,
      LEFT(H.Rd13_Trans_YyMmDd,6) month,COUNT_BIG(*) source_rows,
      SUM(H.Rd13_Supply_Price) supply,SUM(H.Rd13_Tax_Price) tax
      FROM dbo.Rddbc130 H {header_join} WHERE {header_where}
      AND H.Rd13_Trans_YyMmDd BETWEEN ? AND ? AND H.Rd13_Trans_Di='{trans}'
      GROUP BY H.Rd13_Ven_Cd,LEFT(H.Rd13_Trans_YyMmDd,6)"""
    prefix_binds = (*(vendor_bounds or ()), *(vendors if not bulk else ()))
    return {"payments": (payments, (*prefix_binds, lo[:6] + "01", hi, lo)),
            "headers": (headers, (*prefix_binds, lo, hi))}


def source_select(side, params, vendors, limit, *, today=None, vendor_bounds=None):
    """Four bounded source-set queries; bounds come from the SQL-ordered master page."""
    if side not in SIDES or not vendors or limit < 1:
        raise ValueError("거래처 범위를 좁혀 주세요.")
    vendors = tuple(vendors)
    marks = ",".join("?" for _ in vendors)
    start_month, lo, hi = params["date_from"][:6], params["date_from"], params["date_to"]
    complete = _completed_months(params, today=today)
    if 2 * (len(vendors) + len(complete) + 2) + (4 if vendor_bounds else 0) > SQL_BIND_SAFE:
        raise ValueError("SQL 바인딩 수를 확인해 주세요.")
    if vendor_bounds is not None and (
        len(vendor_bounds) != 2 or tuple(vendor_bounds) != (vendors[0], vendors[-1])
    ):
        raise ValueError("거래처 페이지 범위를 확인해 주세요.")
    months, month_args = _monthly_select(side, params, limit, today=today,
                                         vendors=vendors, vendor_bounds=vendor_bounds)
    table, prefix, io, trans, upper = SIDES[side]
    daily_range = f"I.{prefix}_Ven_Cd BETWEEN ? AND ? AND " if vendor_bounds else ""
    items = f"""SELECT TOP ({limit + 1}) I.{prefix}_Ven_Cd vendor,MIN(I.{prefix}_Trans_YyMmDd) day,
      I.{prefix}_Io_Gu io_code,I.{prefix}_Physic_Cd product,COUNT_BIG(*) source_rows,
      SUM(I.{prefix}_Fin_Supply_Price) book_supply,SUM(I.{prefix}_Fin_Tax_Price) book_tax,
      SUM(I.{prefix}_Supply_Price) actual_supply,SUM(I.{prefix}_Tax_Price) actual_tax,
      SUM(CASE WHEN I.{prefix}_Fin_Supply_Price IS NULL OR I.{prefix}_Fin_Tax_Price IS NULL THEN 1 ELSE 0 END) book_nulls,
      SUM(CASE WHEN I.{prefix}_Supply_Price IS NULL OR I.{prefix}_Tax_Price IS NULL THEN 1 ELSE 0 END) actual_nulls
      FROM dbo.Rddbc{table} I
      WHERE {daily_range}I.{prefix}_Ven_Cd IN ({marks}) AND I.{prefix}_Trans_YyMmDd BETWEEN ? AND ?
      AND I.{prefix}_Trans_Di='{trans}' AND I.{prefix}_Io_Gu<'{upper}'
      GROUP BY I.{prefix}_Ven_Cd,LEFT(I.{prefix}_Trans_YyMmDd,6),
      CASE WHEN I.{prefix}_Trans_YyMmDd < ? THEN 0 ELSE 1 END,I.{prefix}_Io_Gu,I.{prefix}_Physic_Cd"""
    range_binds = tuple(vendor_bounds) if vendor_bounds else ()
    interval = (*range_binds, *vendors, start_month + "01", hi)
    return {"monthly": (months, month_args), "items": (items, (*interval, lo)),
            **_period_aux_select(side, params, limit, vendors=vendors,
                                 vendor_bounds=vendor_bounds)}


def product_select(products, limit):
    products = tuple(dict.fromkeys(_text(code) for code in products))
    if not products or len(products) > SQL_BIND_SAFE or limit < 1:
        raise ValueError("제품 분류 조회범위를 좁혀 주세요.")
    marks = ",".join("?" for _ in products)
    sql = f"""SELECT TOP ({limit + 1}) P.Rd04_Physic_Cd product,
      P.Rd04_Physic_Nm product_name,P.Rd04_Physic_Di product_di,
      D.Rd01_Hnm product_di_name
      FROM dbo.Rddbc040 P LEFT JOIN dbo.Rddbc010 D
      ON D.Rd01_Gcode=P.Rd04_Physic_Di_Gcode AND D.Rd01_Tcode=P.Rd04_Physic_Di
      WHERE P.Rd04_Physic_Cd IN ({marks})"""
    return sql, products


def period_product_select(side, params, limit, *, after_product=""):
    """Read only products actually used by the full report's selected period."""
    if side not in SIDES or limit < 1:
        raise ValueError("제품 분류 조회범위를 확인해 주세요.")
    table, prefix, io, trans, upper = SIDES[side]
    scope = "sales_history" if side == "sales" else "purchase_history"
    sql = f"""SELECT TOP ({limit}) P.Rd04_Physic_Cd product,
      P.Rd04_Physic_Nm product_name,P.Rd04_Physic_Di product_di,D.Rd01_Hnm product_di_name
      FROM (SELECT DISTINCT I.{prefix}_Physic_Cd product
        FROM dbo.Rddbc{table} I JOIN dbo.Rddbc030 V ON V.Rd03_Ven_Cd=I.{prefix}_Ven_Cd
        WHERE {_scope_clause(scope, 'V')} AND I.{prefix}_Trans_YyMmDd BETWEEN ? AND ?
        AND I.{prefix}_Trans_Di='{trans}' AND I.{prefix}_Io_Gu<'{upper}') X
      JOIN dbo.Rddbc040 P ON P.Rd04_Physic_Cd=X.product
      LEFT JOIN dbo.Rddbc010 D ON D.Rd01_Gcode=P.Rd04_Physic_Di_Gcode
        AND D.Rd01_Tcode=P.Rd04_Physic_Di
      WHERE P.Rd04_Physic_Cd > ? ORDER BY P.Rd04_Physic_Cd"""
    return sql, (params["date_from"][:6] + "01", params["date_to"], after_product)


def period_item_vendor_select(side, params, limit, *, after_vendor=""):
    """Find vendors with item rows before fetching full-scope item aggregates."""
    if side not in SIDES or limit < 1:
        raise ValueError("품목 거래처 조회범위를 확인해 주세요.")
    table, prefix, _, trans, upper = SIDES[side]
    scope = "sales_history" if side == "sales" else "purchase_history"
    sql = f"""SELECT DISTINCT TOP ({limit}) I.{prefix}_Ven_Cd vendor
      FROM dbo.Rddbc{table} I JOIN dbo.Rddbc030 V ON V.Rd03_Ven_Cd=I.{prefix}_Ven_Cd
      WHERE {_scope_clause(scope, 'V')} AND I.{prefix}_Ven_Cd > ?
      AND I.{prefix}_Trans_YyMmDd BETWEEN ? AND ?
      AND I.{prefix}_Trans_Di='{trans}' AND I.{prefix}_Io_Gu<'{upper}'
      ORDER BY I.{prefix}_Ven_Cd"""
    return sql, (_text(after_vendor), params["date_from"][:6] + "01", params["date_to"])


def payment_code_select(limit):
    if limit < 1:
        raise ValueError("입출금 코드 조회상한을 확인해 주세요.")
    return (f"SELECT TOP ({limit + 1}) Rd01_Gcode grp,Rd01_Tcode code,Rd01_Hnm code_name "
            "FROM dbo.Rddbc010 WHERE Rd01_Gcode='0023'", ())


def _payment_category(code, name):
    if code in {"01", "51"}:
        return "현금"
    if code in {"02", "52"}:
        return "대체"
    if code in {"11", "12", "61", "62", "63"}:
        return "어음·유가증권"
    if code in {"21", "22", "71", "72"}:
        return "할인"
    if code in {"31", "32", "81", "82"}:
        return "조정"
    if "카드" in name:
        return "카드"
    return "기타"


def _product_category(row):
    name = _text(row.get("product_name"))
    if "할인" in name or "에누리" in name:
        return "품목할인액"
    semantic = classify_product_prescription_semantic(
        row.get("product_di"), None, None, row.get("product_di_name")
    )
    return {"prescription": "전문약금액", "otc": "일반약금액"}.get(semantic, "기타금액")


def _records(frame):
    return frame.to_dict("records") if isinstance(frame, pd.DataFrame) else list(frame)


def _monthly_change(side, row):
    code = _text(row["code"])
    if not _same_side(side, code) or code == "5!":
        raise ValueError("월집계 업무코드 방향 또는 의미 미확인")
    if _text(row["grp"]) != "0023":
        raise ValueError("월집계 코드그룹 미확인")
    if code == ("00" if side == "sales" else "50"):
        if _integer(row.get("supply_nulls", 0)) or _integer(row.get("tax_nulls", 0)):
            raise ValueError("월집계 발생금액 결측")
        return _integer(row["supply"]) + _integer(row["tax"])
    if code in {"00", "50"}:
        raise ValueError("상대 업무 발생코드 혼입")
    if side == "sales" and code == "32" and row["basis"] == "book":
        return 0
    if _integer(row.get("paid_nulls", 0)):
        raise ValueError("월집계 입출금액 결측")
    if row["basis"] == "book":
        return ledger._values(side, {"kind": "month", "code": code, "grp": "0023",
                                     "paid": row["paid"], "descr": _text(row.get("code_name"))})[-1]
    return -_integer(row["paid"])


def _daily_change(side, row, basis):
    code, name, amt = _text(row["code"]), _text(row.get("code_name")), _integer(row["paid"])
    if _text(row["grp"]) != "0023" or code in {"00", "50"} or not _same_side(side, code) or code == "5!":
        raise ValueError("일별 입출금 코드 확인 필요")
    if basis == "book":
        return ledger._values(side, {"kind": "payment", "code": code, "grp": "0023",
                                     "paid": amt, "descr": name})[-1]
    if code in ACTUAL_DAILY_CODES[side] or ("카드" in name and code not in SPECIAL_DAILY_CODES and code != "5!"):
        return -amt
    if amt:
        raise ValueError("일별 실잔고 특수코드 반영 미검증")
    return 0


def calculate(side, params, vendors, sources, *, today=None):
    """Vendor-grain exact vectors; unknown components never become zero balances."""
    if side not in SIDES or params.get("side") != side:
        raise ValueError("잔고 업무 범위가 다릅니다.")
    masters = {}
    for row in _records(vendors):
        code = _text(row["vendor"])
        if not code or code in masters:
            raise ValueError("거래처 원본키 중복 또는 누락")
        masters[code] = row
    if not masters:
        return pd.DataFrame(), {"vendor_count": 0, "source_rows": {}, "unverified": 0}
    products = {}
    for row in _records(sources.get("products", ())):
        code = _text(row["product"])
        if not code or code in products:
            raise ValueError("제품 마스터키 중복 또는 누락")
        products[code] = row
    code_names = {}
    for row in _records(sources.get("code_master", ())):
        key = (_text(row["grp"]), _text(row["code"]))
        if not all(key) or key in code_names:
            raise ValueError("입출금 코드 마스터키 중복 또는 누락")
        code_names[key] = row["code_name"]
    complete = set(_completed_months(params, today=today))
    lo, hi = params["date_from"], params["date_to"]
    state = {}
    for code, master in masters.items():
        state[code] = dict(master=master, opening={"book": 0, "actual": 0},
                           opening_seen={"book": False, "actual": False},
                           opening_valid={"book": True, "actual": True},
                           period={"book": 0, "actual": 0},
                           period_valid={"book": True, "actual": True},
                           errors=set(), item={k: 0 for k in ITEM_COLUMNS},
                           supply=0, tax=0, pay={k: 0 for k in PAYMENT_COLUMNS},
                           pay_codes=defaultdict(int), pay_total=0,
                           item_valid=True, pay_valid=True,
                           item_rows=0, payment_rows=0, unclassified=0,
                           header_supply=0, header_tax=0, header_rows=0)
    counts = {}
    for source in ("monthly", "items", "payments", "headers"):
        rows = _records(sources.get(source, ()))
        counts[source] = sum(_integer(r.get("source_rows", 1)) for r in rows)
        for r in rows:
            vendor = _text(r["vendor"])
            if vendor not in state:
                raise ValueError("선택 거래처 밖의 원본자료입니다.")
            s = state[vendor]
            if source == "monthly":
                if code_names:
                    r = {**r, "code_name": code_names.get((_text(r["grp"]), _text(r["code"])))}
                month, basis = _month(r["month"]), _text(r["basis"])
                if basis not in {"book", "actual"} or not (month < lo[:6] or month in complete):
                    raise ValueError("월집계와 일자별 조회기간이 겹칩니다.")
                target = "opening" if month < lo[:6] else "period"
                if target == "opening":
                    s["opening_seen"][basis] = True
                try:
                    s[target][basis] += _monthly_change(side, r)
                except ValueError as exc:
                    s[target + "_valid"][basis] = False
                    s["errors"].add(f"{basis}:{_text(r['code'])}:{exc}")
                continue
            if source == "headers":
                s["header_rows"] += _integer(r["source_rows"])
                s["header_supply"] += _integer(r["supply"])
                s["header_tax"] += _integer(r["tax"])
                continue
            day = common._day(r["day"])
            if day < lo[:6] + "01" or day > hi:
                raise ValueError("일별 원본의 날짜 범위가 다릅니다.")
            opening = day < lo
            in_period = not opening
            use_for_balance = day[:6] not in complete
            if source == "items":
                row = {**r, **{k: v for k, v in products.get(_text(r["product"]), {}).items()
                              if k in {"product_name", "product_di", "product_di_name"}}}
                count = _integer(r["source_rows"])
                book = None
                try:
                    if _integer(r.get("book_nulls", 0)):
                        raise ValueError("품목 장부금액 결측")
                    supply, tax = _integer(r["book_supply"]), _integer(r["book_tax"])
                    book = supply + tax
                except ValueError:
                    if in_period:
                        s["item_valid"] = False
                    s["errors"].add("book:품목 장부금액 결측")
                actual = None
                try:
                    if _integer(r.get("actual_nulls", 0)):
                        raise ValueError("품목 실금액 결측")
                    actual = _integer(r["actual_supply"]) + _integer(r["actual_tax"])
                except ValueError:
                    s["errors"].add("actual:품목 실금액 결측")
                if in_period:
                    s["item_rows"] += count
                    if book is not None:
                        s["supply"] += supply
                        s["tax"] += tax
                        s["item"][_product_category(row)] += book
                    if not _text(r.get("product")) or not _text(row.get("product_name")):
                        s["unclassified"] += count
                        s["errors"].add("품목 마스터 미등록/명칭 미확인")
                if use_for_balance:
                    target = "opening" if opening else "period"
                    if book is None:
                        s[target + "_valid"]["book"] = False
                    else:
                        s[target]["book"] += book
                    if actual is None:
                        s[target + "_valid"]["actual"] = False
                    else:
                        s[target]["actual"] += actual
            else:
                count, code = _integer(r["source_rows"]), _text(r["code"])
                if code_names:
                    r = {**r, "code_name": code_names.get((_text(r["grp"]), code))}
                paid = None
                try:
                    if _integer(r.get("paid_nulls", 0)):
                        raise ValueError("입출금 금액 결측")
                    paid = _integer(r["paid"])
                except ValueError:
                    s["errors"].add(f"입출금 금액 결측:{code}")
                if in_period:
                    s["payment_rows"] += count
                    if code not in {"00", "50"}:
                        if paid is None:
                            s["pay_valid"] = False
                            s["pay_codes"][code] = None
                        else:
                            if s["pay_codes"].get(code, 0) is not None:
                                s["pay_codes"][code] += paid
                            s["pay"][_payment_category(code, _text(r.get("code_name")))] += paid
                            s["pay_total"] += paid
                    if not _text(r.get("code_name")):
                        s["errors"].add(f"입출금 코드명 미등록:{code}")
                if use_for_balance:
                    target = "opening" if opening else "period"
                    for basis in ("book", "actual"):
                        if paid is None:
                            s[target + "_valid"][basis] = False
                        else:
                            try:
                                s[target][basis] += _daily_change(side, r, basis)
                            except ValueError as exc:
                                if paid:
                                    s[target + "_valid"][basis] = False
                                s["errors"].add(f"{basis}:{code}:{exc}")
    output = []
    for vendor, s in state.items():
        def value(basis, step):
            if not s["opening_valid"][basis]:
                return None
            if step == "opening":
                return s["opening"][basis]
            if not s["period_valid"][basis]:
                return None
            if step == "period":
                return s["period"][basis]
            return s["opening"][basis] + s["period"][basis]

        opening_book, opening_actual = value("book", "opening"), value("actual", "opening")
        closing_book, closing_actual = value("book", "closing"), value("actual", "closing")
        period_book = s["period"]["book"] if s["period_valid"]["book"] else None
        period_actual = s["period"]["actual"] if s["period_valid"]["actual"] else None
        if s["item_valid"] and s["supply"] + s["tax"] != sum(s["item"].values()):
            raise ValueError("품목 분류와 공급·세액 합계가 다릅니다.")
        if s["pay_valid"] and (s["pay_total"] != sum(s["pay"].values())
                               or s["pay_total"] != sum(s["pay_codes"].values())):
            raise ValueError("입출금 코드별·업무별 합계가 다릅니다.")
        m = s["master"]
        row = {"거래처코드": vendor, "거래처명": m.get("vendor_name"),
               "담당자코드": _text(m.get("staff")), "담당자명": m.get("staff_name"),
               "거래처구분": _text(m.get("vendor_class")),
               "거래처그룹코드": _text(m.get("group_code")), "거래처그룹명": m.get("group_name"),
               "거래처종류코드": _text(m.get("kind_code")), "거래처종류명": m.get("kind_name"),
               "조회시작일": lo, "조회종료일": hi,
               "공급가액": s["supply"] if s["item_valid"] else None,
               "세액": s["tax"] if s["item_valid"] else None,
               "합계금액": s["supply"] + s["tax"] if s["item_valid"] else None,
               **{k: v if s["item_valid"] else None for k, v in s["item"].items()},
               **{k: v if s["pay_valid"] else None for k, v in s["pay"].items()},
               "입출금합계": s["pay_total"] if s["pay_valid"] else None,
               "입출금코드별금액": dict(sorted(s["pay_codes"].items())),
               "이월장부잔고": opening_book, "이월실잔고": opening_actual,
               "이월에누리잔고": opening_book - opening_actual if opening_book is not None and opening_actual is not None else None,
               "기간장부변동": period_book, "기간실변동": period_actual,
               "기말장부잔고": closing_book, "기말실잔고": closing_actual,
               "기말에누리잔고": closing_book - closing_actual if closing_book is not None and closing_actual is not None else None,
               "장부검증상태": "계산가능" if closing_book is not None else "미검증",
               "실검증상태": "원천 추가대사 필요" if closing_actual is not None else "미검증",
               "진단": tuple(sorted(s["errors"])), "품목원본건수": s["item_rows"],
               "입출금원본건수": s["payment_rows"], "품목분류미확인건수": s["unclassified"],
               "명세서원본건수": s["header_rows"],
               "명세서공급차이": s["header_supply"] - s["supply"] if s["item_valid"] else None,
               "명세서세액차이": s["header_tax"] - s["tax"] if s["item_valid"] else None}
        output.append(row)
    frame = pd.DataFrame(output, dtype=object)
    measure = "기말장부잔고" if params["balance_basis"] == "장부" else "기말실잔고"
    if "balance_min" in params or "balance_max" in params:
        if frame[measure].isna().any():
            raise ValueError("미검증 잔고가 있어 잔고 조건을 정확히 판별할 수 없습니다.")
        low, high = params.get("balance_min", -(10**18)), params.get("balance_max", 10**18)
        frame = frame.loc[frame[measure].map(lambda x: low <= x <= high)].reset_index(drop=True)
    reasons = {}
    for basis in ("book", "actual"):
        reasons[basis] = {
            "zero_opening_no_prior_month": sum(not s["opening_seen"][basis] and s["opening_valid"][basis]
                                               for s in state.values()),
            "opening_invalid": sum(not s["opening_valid"][basis] for s in state.values()),
            "period_invalid": sum(s["opening_valid"][basis] and not s["period_valid"][basis]
                                  for s in state.values()),
        }
    return frame, {"vendor_count": len(masters), "source_rows": counts,
                   "unverified": sum(r["장부검증상태"] == "미검증" or r["실검증상태"] == "미검증" for r in output),
                   "validation_reasons": reasons,
                   "completed_months": tuple(sorted(complete))}


def aggregate(frame, dimension="전체"):
    """Sum distinct vendor snapshots at one as-of date; never add month balances."""
    roles = {"거래처별": "거래처코드", "담당자별": "담당자코드",
             "거래처구분별": "거래처구분", "거래처그룹별": "거래처그룹코드",
             "거래처종류별": "거래처종류코드", "전체": None}
    if dimension not in roles:
        raise ValueError("지원하지 않는 잔고 집계기준입니다.")
    if frame.empty:
        return pd.DataFrame()
    if frame["조회종료일"].nunique() != 1 or frame["거래처코드"].duplicated().any():
        raise ValueError("기준일 또는 거래처 원본키가 중복되었습니다.")
    key = roles[dimension]
    # The same unassigned key is used when narrowing a ranked group back to vendors.
    groups = [("전체", frame)] if key is None else frame.groupby(frame[key].fillna(""), sort=True)
    rows = []
    for value, part in groups:
        result = {"집계기준": dimension, "집계값": _text(value) or "미등록",
                  "거래처수": len(part), "조회종료일": part.iloc[0]["조회종료일"]}
        name_column = {"거래처별": "거래처명", "담당자별": "담당자명",
                       "거래처그룹별": "거래처그룹명", "거래처종류별": "거래처종류명"}.get(dimension)
        if dimension == "거래처구분별":
            result["집계명"] = CLASS_LABELS.get(_text(value), _text(value) or "미등록")
        elif name_column:
            names = {_text(name) for name in part[name_column] if _text(name)}
            result["집계명"] = next(iter(names)) if len(names) == 1 else "미등록" if not names else "명칭 불일치"
        for column in ADDITIVE_COLUMNS:
            values = part[column].tolist()
            result[column] = sum(values) if all(v is not None for v in values) else None
        result["장부검증상태"] = "계산가능" if part["장부검증상태"].eq("계산가능").all() else "미검증 포함"
        result["실검증상태"] = "원천 추가대사 필요" if part["실검증상태"].eq("원천 추가대사 필요").all() else "미검증 포함"
        rows.append(result)
    return pd.DataFrame(rows, dtype=object)


BALANCE_CONDITIONS = ("전체", "잔고 있음", "잔고 없음", "양수", "음수")
VIEW_MODES = ("기본 잔고", "발생 상세", "입출금 상세", "전체 상세")
DIMENSIONS = ("거래처별", "담당자별", "거래처구분별", "거래처그룹별", "거래처종류별", "전체")


def _view_columns(frame, side, mode, dimension):
    label = "매출" if side == "sales" else "매입"
    payment = "입금" if side == "sales" else "출금"
    identity = (["거래처코드", "거래처명"] if dimension == "거래처별" else
                ["집계기준", "집계값", "집계명", "거래처수"])
    opening = ["이월장부잔고", "이월실잔고", "이월에누리잔고"]
    amounts = ["공급가액", "세액", f"{label}금액", *ITEM_COLUMNS]
    payments = [*PAYMENT_COLUMNS, f"{payment}합계"]
    changes = ["기간장부변동", "기간실변동"]
    closing = ["기말장부잔고", "기말실잔고", "기말에누리잔고"]
    owner = ["담당자코드", "담당자명", "거래처구분", "거래처그룹명", "거래처종류명"]
    statuses = ["장부검증상태", "실검증상태"]
    if mode == "기본 잔고":
        primary = [*identity, *opening, f"{label}금액", f"{payment}합계",
                   *changes, *closing, *owner]
    elif mode == "발생 상세":
        primary = [*identity, *opening, *amounts, *changes, *closing, *owner]
    elif mode == "입출금 상세":
        primary = [*identity, *opening, *payments, *changes, *closing, *owner]
    else:
        primary = [*identity, *opening, *amounts, *payments, *changes, *closing, *owner]
    if mode == "전체 상세":
        primary += [column for column in frame if column not in primary and column not in statuses]
    return list(dict.fromkeys(column for column in [*primary, *statuses] if column in frame))


def select_balance_rows(frame, basis="장부", condition="전체"):
    """Apply a view predicate without equating an unverified balance to zero."""
    if basis not in {"장부", "실"} or condition not in BALANCE_CONDITIONS:
        raise ValueError("잔고 기준 또는 잔고 조건을 확인해 주세요.")
    if frame.empty or condition == "전체":
        return frame.copy()
    column = "기말장부잔고" if basis == "장부" else "기말실잔고"
    def matches(value):
        if pd.isna(value):
            return False
        if condition == "잔고 있음":
            return value != 0
        if condition == "잔고 없음":
            return value == 0
        return value > 0 if condition == "양수" else value < 0

    return frame.loc[frame[column].map(matches)].copy()


def select_effective_vendors(frame):
    """Keep every nonzero or unverified vendor; discard only proven all-zero rows."""
    if frame.empty:
        return frame.copy()
    missing = set(ADDITIVE_COLUMNS) - set(frame.columns)
    if missing:
        raise ValueError("잔고 원본의 금액 컬럼이 누락되었습니다.")
    money = frame.loc[:, list(ADDITIVE_COLUMNS)]
    zero = money.notna().all(axis=1) & money.eq(0).all(axis=1)
    for status in ("장부검증상태", "실검증상태"):
        if status not in frame:
            raise ValueError("잔고 원본의 검증 상태가 누락되었습니다.")
    zero &= frame["장부검증상태"].eq("계산가능")
    zero &= frame["실검증상태"].eq("원천 추가대사 필요")
    if "입출금코드별금액" in frame:
        zero &= frame["입출금코드별금액"].map(
            lambda amounts: isinstance(amounts, dict)
            and all(value is not None and not pd.isna(value) and value == 0
                    for value in amounts.values()))
    if "진단" in frame:
        zero &= frame["진단"].map(lambda reasons: isinstance(reasons, (tuple, list)) and not reasons)
    for column in ("명세서공급차이", "명세서세액차이"):
        if column in frame:
            zero &= frame[column].notna() & frame[column].eq(0)
    return frame.loc[~zero].copy()


def build_view_result(side, source, params, *, dimension="거래처별",
                      view_mode="기본 잔고", balance_condition="전체",
                      expected_scope=None, room_id="", source_audit=None, effective_source=False):
    """Build a posted result from one verified vendor snapshot, with no SQL read."""
    if side not in SIDES or dimension not in DIMENSIONS or view_mode not in VIEW_MODES:
        raise ValueError("잔고내역서 표시조건을 확인해 주세요.")
    scope = common.query_scope("IO_READ", expected=expected_scope, fresh=False)
    if not isinstance(source, pd.DataFrame):
        raise ValueError("전체 거래처 원본이 없습니다. 다시 조회해 주세요.")
    effective = source if effective_source else select_effective_vendors(source)
    selected = select_balance_rows(effective, params["balance_basis"], balance_condition)
    if not selected.empty and (selected["거래처코드"].duplicated().any()
                               or selected["조회종료일"].nunique() != 1):
        raise ValueError("잔고 원본키 또는 기준일이 일치하지 않습니다.")
    grouped = selected if dimension == "거래처별" else aggregate(selected, dimension)
    internal = {"입출금코드별금액", "진단", "품목원본건수", "입출금원본건수",
                "품목분류미확인건수", "명세서원본건수", "명세서공급차이", "명세서세액차이"}
    full = grouped.drop(columns=internal, errors="ignore").copy()
    if "거래처구분" in full:
        full["거래처구분코드"] = full["거래처구분"]
        full["거래처구분"] = full["거래처구분"].map(
            lambda value: CLASS_LABELS.get(_text(value), _text(value) or "미등록"))
    label = "매출" if side == "sales" else "매입"
    payment = "입금" if side == "sales" else "출금"
    full = full.rename(columns={"합계금액": f"{label}금액", "입출금합계": f"{payment}합계"})
    full = full.loc[:, _view_columns(full, side, "전체 상세", dimension)]
    balance_col = "기말장부잔고" if params["balance_basis"] == "장부" else "기말실잔고"
    unknown = 0 if effective.empty else int(effective[balance_col].isna().sum())
    totals = aggregate(selected, "전체") if not selected.empty else pd.DataFrame()
    total = totals.iloc[0] if not totals.empty else {}
    summary_metrics = {
        "조회 거래처 수": len(selected),
        "잔고 보유 거래처 수": 0 if selected.empty else int(selected["기말장부잔고"].dropna().ne(0).sum()),
        "이월 장부잔고": total.get("이월장부잔고", 0),
        f"기간 {label}금액": total.get("합계금액", 0),
        f"기간 {payment}합계": total.get("입출금합계", 0),
        "기말 장부잔고": total.get("기말장부잔고", 0),
        "기말 실잔고": total.get("기말실잔고", 0),
        "기말 에누리잔고": total.get("기말에누리잔고", 0),
    }
    shown = full.loc[:, _view_columns(full, side, view_mode, dimension)].head(300)
    filters = params.get("filters") or {}
    filter_names = {"vendor_cd": "거래처코드", "vendor_name": "거래처명", "vendor_names": "거래처명(OR)",
                    "vendor_codes": "거래처코드", "staff_codes": "담당자코드", "staff_name": "담당자명",
                    "unassigned": "담당자 미등록", "vendor_scope": "거래처구분",
                    "vendor_group": "거래처그룹", "vendor_kind": "거래처종류"}
    conditions = ", ".join(f"{filter_names.get(k, k)} {CLASS_LABELS.get(v, v) if k == 'vendor_scope' else v}"
                           for k, v in filters.items()) or "전체"
    summary = (f"회사 {scope['company_id']} · {params['date_from']}~{params['date_to']} "
               f"({params['period_mode']}) · {conditions} · {dimension} · {params['balance_basis']}잔고 "
               f"· {balance_condition} · 거래처 {len(selected):,}개 / 결과 {len(full):,}행")
    if unknown:
        summary += f" · 선택 잔고 미검증 {unknown:,}개 (0원과 구분)"
    if params["balance_basis"] == "실":
        summary += " · 실잔고는 계산 가능 여부와 ERP 직접 대사 여부가 다릅니다."
    title = "매출처 잔고내역서" if side == "sales" else "매입처 잔고내역서"
    result = common.build_feature_result(table=side + "_balance", title=title,
                                         params=params, df=shown, summary_md=summary)
    result.update(df=full, df_display=shown, columns=list(shown.columns),
                  records=shown.to_dict("records"))
    result["meta"].update(query_scope=scope, room_id=room_id, source_room_id=room_id,
                          full_source_verified=True, source_table=side + "_balance",
                          row_count_total=len(full), row_count=len(full),
                          row_count_display=len(shown), displayed_rows=len(shown),
                          export_row_count=len(full), exact_columns=[c for c in full if c in ADDITIVE_COLUMNS or c in {f"{label}금액", f"{payment}합계", "거래처수"}],
                          query_summary=summary, balance_summary=summary_metrics, balance_source_count=len(source),
                          balance_period={key: params[key] for key in ("date_from", "date_to", "period_mode", "balance_basis", "filters")},
                          balance_dimension=dimension,
                          balance_staff_catalog={} if source.empty else dict(source[["담당자코드", "담당자명"]].itertuples(index=False, name=None)),
                          balance_effective_count=len(effective),
                          balance_zero_excluded=len(source) - len(effective),
                          balance_audit=source_audit or {})
    result["meta"]["balance_facts"] = snapshot_facts(selected, total, summary_metrics)
    return result


def snapshot_facts(frame, total, summary):
    facts = {"조회 거래처 수": len(frame), "잔고 보유 거래처 수": summary["잔고 보유 거래처 수"],
             **{k: total.get(k, 0) for k in ADDITIVE_COLUMNS}}
    if not frame.empty:
        book = frame["기말장부잔고"]
        facts["장부 미검증 거래처 수"] = int(book.isna().sum())
        facts["실잔고 미검증 거래처 수"] = int(frame["기말실잔고"].isna().sum())
        facts["음수 장부잔고 거래처 수"] = int(book.dropna().lt(0).sum())
        positive = book.dropna().loc[lambda values: values.gt(0)]
        if not book.isna().any() and not positive.empty:
            facts["양수 장부잔고 상위 5곳 집중도(%)"] = str((
                Decimal(int(sum(sorted(positive, reverse=True)[:5]))) * 100 / Decimal(int(sum(positive)))
            ).quantize(Decimal("0.01")))
        facts["잔고 0원 중 기간 순발생 또는 순입출금이 있는 거래처 수"] = int((
            book.notna() & book.eq(0) & ((frame["합계금액"].notna() & frame["합계금액"].ne(0))
                                       | (frame["입출금합계"].notna() & frame["입출금합계"].ne(0)))
        ).sum())
        top = frame.loc[book.notna()].sort_values("기말장부잔고", ascending=False, kind="stable").head(5)
        facts["기말장부잔고 상위 거래처"] = [
            (str(code), str(name), str(value)) for code, name, value in
            top[["거래처코드", "거래처명", "기말장부잔고"]].itertuples(index=False, name=None)]
        for label, amounts in (
            ("기간 장부잔고 증가 상위", frame["기간장부변동"]),
            ("기간 발생액 대비 입출금 부족액 상위", frame["합계금액"] - frame["입출금합계"]),
            ("기말에누리잔고 상위", frame["기말에누리잔고"]),
        ):
            positives = amounts.dropna().loc[lambda values: values.gt(0)].sort_values(ascending=False, kind="stable").head(5)
            facts[label] = [(str(frame.at[i, "거래처코드"]), str(frame.at[i, "거래처명"]), str(v))
                            for i, v in positives.items()]
        paid = total.get("입출금합계")
        if paid is not None and paid != 0:
            for bucket in ("현금", "대체", "어음·유가증권", "카드", "할인", "조정", "기타"):
                if total.get(bucket) is not None:
                    facts[f"{bucket} 순입출금 비중(%)"] = str((
                        Decimal(int(total[bucket])) * 100 / Decimal(int(paid))
                    ).quantize(Decimal("0.01")))
        staff = aggregate(frame, "담당자별").dropna(subset=["기말장부잔고"])
        facts["담당자별 장부잔고 상위"] = [
            (str(code), str(name), str(value)) for code, name, value in
            staff.sort_values("기말장부잔고", ascending=False, kind="stable").head(5)[
                ["집계값", "집계명", "기말장부잔고"]].itertuples(index=False, name=None)]
    return facts


def load(side, raw=None, *, expected_scope=None, today=None,
         batch_size=DEFAULT_VENDOR_BATCH_SIZE,
         product_batch_size=DEFAULT_PRODUCT_BATCH_SIZE, on_batch=None):
    """Read every matching vendor in bounded, disjoint keyset batches."""
    started_total = perf_counter()
    p = normalize(side, raw, today=today)
    if not isinstance(batch_size, int) or isinstance(batch_size, bool) or not 1 <= batch_size < SQL_BIND_SAFE // 2:
        raise ValueError("거래처 배치 크기를 확인해 주세요.")
    if (not isinstance(product_batch_size, int) or isinstance(product_batch_size, bool)
            or not 1 <= product_batch_size < SQL_BIND_SAFE):
        raise ValueError("제품 분류 배치 크기를 확인해 주세요.")
    scope = common.query_scope("IO_READ", expected=expected_scope)
    limits = common.registered_query_limits({"_display_context": "panel"})
    frames, source_rows, product_cache, checked_products = [], defaultdict(int), {}, set()
    validation_reasons = {basis: defaultdict(int) for basis in ("book", "actual")}
    timings, code_master = [], None
    bulk_fallbacks = defaultdict(int)
    full_products_loaded = False
    vendor_count = master_count = unverified = batch_count = 0
    calculate_ms = 0

    def read(name, sql, binds, *, allow_page_overflow=False):
        common.query_scope("IO_READ", expected=scope)
        started = perf_counter()
        with common.ascii_text_bindings(), common.query_source("balance."+name):
            frame = common.execute_bound_select(sql, binds, company_id=scope["company_id"])
        timings.append((name, round((perf_counter() - started) * 1000)))
        common.query_scope("IO_READ", expected=scope, fresh=False)
        if len(frame) > limits.source_top and not allow_page_overflow:
            raise ValueError("원본 조회상한을 초과했습니다. 기간 또는 거래처를 좁혀 주세요.")
        return frame

    def master_pages():
        after = None
        while True:
            sql, binds = vendor_select(side, p, batch_size, after_vendor=after)
            page = read("vendors", sql, binds)
            if len(page) > batch_size + 1:
                raise ValueError("거래처 페이지 크기가 잘못되었습니다.")
            if page.empty:
                return
            masters = page.iloc[:batch_size].copy()
            vendors = tuple(_text(value) for value in masters["vendor"])
            if (not all(vendors) or len(set(vendors)) != len(vendors)
                    or (after is not None and vendors[0] <= after)
                    or (len(page) > batch_size and _text(page.iloc[batch_size]["vendor"]) <= vendors[-1])):
                raise ValueError("거래처 페이지 원본키가 중복되거나 순서가 잘못되었습니다.")
            yield masters
            if len(page) <= batch_size:
                return
            after = vendors[-1]

    def load_period_products():
        nonlocal full_products_loaded
        if full_products_loaded:
            return
        after_product = ""
        product_page_size = min(limits.source_top, 20000)
        while True:
            sql, binds = period_product_select(side, p, product_page_size,
                                               after_product=after_product)
            products = read("products", sql, binds)
            for row in products.to_dict("records"):
                code = _text(row["product"])
                if not code or code in product_cache:
                    raise ValueError("제품 마스터키 중복 또는 누락")
                product_cache[code] = row
            if len(products) < product_page_size:
                break
            after_product = _text(products.iloc[-1]["product"])
            if not after_product:
                raise ValueError("제품 마스터 페이지 원본키 누락")
        full_products_loaded = True

    # Only the unfiltered full report uses contiguous master ranges. A filtered
    # report keeps exact selected-vendor membership in the existing source path.
    bulk_monthly = not p["filters"] and batch_size == DEFAULT_VENDOR_BATCH_SIZE
    item_rows_by_vendor = None
    for page_group in batched(master_pages(), MONTHLY_BULK_PAGES if bulk_monthly else 1):
        if bulk_monthly and len(page_group) > 1 and item_rows_by_vendor is None:
            item_rows_by_vendor = defaultdict(list)
            item_vendor_codes = []
            after_item_vendor = ""
            key_page_size = min(limits.source_top, 20000)
            while True:
                sql, binds = period_item_vendor_select(side, p, key_page_size,
                                                       after_vendor=after_item_vendor)
                item_keys = read("item_vendors", sql, binds)
                codes = tuple(_text(code) for code in item_keys["vendor"])
                if (not all(codes) or len(set(codes)) != len(codes)
                        or (codes and codes[0] <= after_item_vendor)):
                    raise ValueError("품목 거래처 원본키가 중복되거나 누락되었습니다.")
                item_vendor_codes.extend(codes)
                if len(codes) < key_page_size:
                    break
                after_item_vendor = codes[-1]
            for item_batch in batched(item_vendor_codes, 100):
                item_batch = tuple(item_batch)
                sql, binds = source_select(side, p, item_batch, limits.source_top, today=today,
                                           vendor_bounds=(item_batch[0], item_batch[-1]))["items"]
                items = read("items", sql, binds)
                for row in items.to_dict("records"):
                    vendor = _text(row["vendor"])
                    if vendor not in item_batch:
                        raise ValueError("품목 거래처 원본 범위가 다릅니다.")
                    item_rows_by_vendor[vendor].append(row)
        bulk = {}
        if bulk_monthly and len(page_group) > 1:
            load_period_products()
            selected = {_text(code) for page in page_group for code in page["vendor"]}
            first, last = _text(page_group[0].iloc[0]["vendor"]), _text(page_group[-1].iloc[-1]["vendor"])
            queries = {"monthly": _monthly_select(side, p, limits.source_top, today=today,
                                                   vendor_bounds=(first, last), bulk=True),
                       **_period_aux_select(side, p, limits.source_top,
                                            vendor_bounds=(first, last), bulk=True)}
            for name, (sql, binds) in queries.items():
                frame = read(name, sql, binds, allow_page_overflow=True)
                if len(frame) > limits.source_top:
                    bulk_fallbacks[name] += 1
                    continue
                bulk[name] = frame
                if bulk[name].empty:
                    continue
                if name == "monthly":
                    bulk[name] = bulk[name].loc[bulk[name]["vendor"].map(_text).isin(selected)]
                elif {_text(code) for code in bulk[name]["vendor"]} - selected:
                    raise ValueError(f"{name} 선택 거래처 범위가 다릅니다.")
        for masters in page_group:
            master_count += len(masters)
            vendors = tuple(_text(value) for value in masters["vendor"])
            queries = source_select(side, p, vendors, limits.source_top, today=today,
                                    vendor_bounds=(vendors[0], vendors[-1]))
            for name in bulk:
                del queries[name]
            if item_rows_by_vendor is not None:
                del queries["items"]
            sources = {name: read(name, query, values) for name, (query, values) in queries.items()}
            for name, frame in bulk.items():
                sources[name] = frame.loc[frame["vendor"].map(_text).isin(vendors)] if not frame.empty else frame
            if item_rows_by_vendor is not None:
                page_items = [row for vendor in vendors for row in item_rows_by_vendor.get(vendor, ())]
                sources["items"] = (pd.DataFrame(page_items, dtype=object) if page_items else
                                    pd.DataFrame(columns=("vendor", "product"), dtype=object))
            active = {_text(value) for name in ("monthly", "items", "payments", "headers")
                      for value in sources[name].get("vendor", ())}
            masters = masters.loc[masters["vendor"].map(_text).isin(active)].copy()
            if masters.empty:
                batch_count += 1
                if on_batch is not None:
                    on_batch(batch_count, vendor_count, perf_counter() - started_total)
                continue
            product_codes = tuple(dict.fromkeys(code for value in sources["items"].get("product", ())
                                                    if (code := _text(value))))
            if not full_products_loaded and len(product_codes) > product_batch_size * 10:
                load_period_products()
            if full_products_loaded:
                checked_products.update(product_codes)
            else:
                for product_batch in batched((code for code in product_codes if code not in checked_products),
                                             product_batch_size):
                    sql, binds = product_select(product_batch, limits.source_top)
                    products = read("products", sql, binds)
                    for row in products.to_dict("records"):
                        code = _text(row["product"])
                        if not code or code in product_cache:
                            raise ValueError("제품 마스터키 중복 또는 누락")
                        product_cache[code] = row
                    checked_products.update(product_batch)
            sources["products"] = [product_cache[code] for code in product_codes if code in product_cache]
            if code_master is None:
                sql, binds = payment_code_select(limits.source_top)
                code_master = read("code_master", sql, binds)
            sources["code_master"] = code_master
            started_calculate = perf_counter()
            frame, audit = calculate(side, p, masters, sources, today=today)
            calculate_ms += round((perf_counter() - started_calculate) * 1000)
            frames.append(frame)
            vendor_count += audit["vendor_count"]
            unverified += audit["unverified"]
            for basis, reasons in audit["validation_reasons"].items():
                for reason, count in reasons.items():
                    validation_reasons[basis][reason] += count
            for name, count in audit["source_rows"].items():
                source_rows[name] += count
            batch_count += 1
            if on_batch is not None:
                on_batch(batch_count, vendor_count, perf_counter() - started_total)
    common.query_scope("IO_READ", expected=scope)
    if not frames:
        return pd.DataFrame(), {"vendor_count": 0, "master_count": master_count,
                                "source_rows": {}, "unverified": 0,
                                "batch_count": 0, "physical_reads": len(timings),
                                "bulk_fallbacks": dict(bulk_fallbacks),
                                "query_timings_ms": timings, "calculate_ms": 0,
                                "total_ms": round((perf_counter() - started_total) * 1000)}
    result = pd.concat(frames, ignore_index=True)
    if result["거래처코드"].duplicated().any() or len(result) != vendor_count:
        raise ValueError("배치 간 거래처 원본키가 중복되었습니다.")
    return result, {"vendor_count": vendor_count, "master_count": master_count,
                    "source_rows": dict(source_rows),
                    "unverified": unverified, "completed_months": _completed_months(p, today=today),
                    "validation_reasons": {basis: dict(reasons) for basis, reasons in validation_reasons.items()},
                    "batch_size": batch_size, "batch_count": batch_count,
                    "product_batch_size": product_batch_size,
                    "product_count": len(checked_products), "physical_reads": len(timings),
                    "bulk_fallbacks": dict(bulk_fallbacks),
                    "query_timings_ms": timings, "calculate_ms": calculate_ms,
                    "total_ms": round((perf_counter() - started_total) * 1000)}


def _result(side, params=None, *, expected_scope=None):
    scope = common.query_scope("IO_READ", expected=expected_scope)
    source, audit = load(side, params, expected_scope=scope)
    normalized = normalize(side, params)
    return build_view_result(side, source, normalized, expected_scope=scope,
                             source_audit=audit)


def get_sales_result(params=None, **kwargs):
    return _result("sales", params, **kwargs)


def get_purchase_result(params=None, **kwargs):
    return _result("purchase", params, **kwargs)


def _export_df(source=None, *, expected_scope=None):
    common.query_scope("IO_READ", expected=expected_scope, export=True)
    if not isinstance(source, pd.DataFrame):
        raise RuntimeError("전체 조회자료가 만료되었습니다. 다시 조회해 주세요.")
    return source.copy()


def get_sales_export_df(params=None, **kwargs):
    return _export_df(kwargs.get("source"), expected_scope=kwargs.get("expected_scope"))


def get_purchase_export_df(params=None, **kwargs):
    return _export_df(kwargs.get("source"), expected_scope=kwargs.get("expected_scope"))
