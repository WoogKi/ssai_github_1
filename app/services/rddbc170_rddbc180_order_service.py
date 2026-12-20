"""Rddbc170/Rddbc180 order-detail and expected-inbound queries."""

from __future__ import annotations

from datetime import date, datetime, timedelta
import logging
from typing import Any, Optional
from xml.etree import ElementTree

import pandas as pd

from app.services.business_calendar_service import RecentBusinessDaysResult, kst_today, recent_business_days
from app.services.erp_table_query_service import (
    build_feature_result, execute_bound_select, filter_predicate, registered_query_limits,
)
from app.services.product_master_filter_contract import (
    append_product_master_filter_clauses,
    build_product_master_enrichment_sql,
    normalize_product_master_filters,
)


TABLE = "rddbc170_rddbc180"
_LOG = logging.getLogger(__name__)
ORDER_ACTION = "발주조회"
EXPECTED_ACTION = "입고예정조회"

_PRODUCT_JOINS, _PRODUCT_EXPRESSIONS = build_product_master_enrichment_sql(
    product_alias="P", aliases={"maker": "PMV"}, include_audit_price=False,
)

_ORDER_SPEC = None
_NORMAL_ORDER_PREDICATE = "(D.Rd18_Quantity + D.Rd18_Oquantity) >= 0"
_EXPECTED_BUSINESS_DAY_COUNT = 4


class BusinessCalendarUnavailableError(RuntimeError):
    """Raised before an ERP query when the shared Calendar authority is unavailable."""


def _expected_business_dates(params: dict[str, Any]) -> tuple[str, ...]:
    existing = tuple(str(value).strip() for value in params.get("_business_dates") or () if str(value).strip())
    if len(existing) == _EXPECTED_BUSINESS_DAY_COUNT:
        return existing
    calendar: RecentBusinessDaysResult = recent_business_days(
        base_date=_date_to_obj(params.get("_today")),
        count=_EXPECTED_BUSINESS_DAY_COUNT,
        include_base=True,
    )
    if calendar.status != "ready" or len(calendar.dates) != _EXPECTED_BUSINESS_DAY_COUNT:
        raise BusinessCalendarUnavailableError(
            f"ssai_business_calendar_unavailable:{calendar.reason_code or calendar.status}"
        )
    return calendar.dates


def _feature_spec():
    global _ORDER_SPEC
    if _ORDER_SPEC is None:
        from app.sims.meta.erp_table_feature_registry import get_action_spec
        _ORDER_SPEC = get_action_spec(ORDER_ACTION)[0]
    return _ORDER_SPEC


_ORDER_STOCK_CD_SQL = (
    "COALESCE(NULLIF(LTRIM(RTRIM(D.Rd18_Stock_Cd)), ''), "
    "CASE WHEN OrderLocation.match_count = 1 THEN OrderLocation.stock_code "
    "ELSE HeadOffice.stock_code END)"
)

_ORDER_STOCK_APPLIES = """
OUTER APPLY (
    SELECT CASE WHEN COUNT(*) = 1 THEN MIN(RTRIM(S.Rd01_Tcode)) END AS stock_code
    FROM dbo.Rddbc010 AS S
    WHERE S.Rd01_Gcode = '0018'
      AND REPLACE(REPLACE(REPLACE(REPLACE(LTRIM(RTRIM(S.Rd01_Hnm)), '.', ''), ' ', ''), '(', ''), ')', '') = N'본사창고'
) AS HeadOffice
OUTER APPLY (
    SELECT COUNT(*) AS match_count, MIN(RTRIM(S.Rd01_Tcode)) AS stock_code
    FROM dbo.Rddbc010 AS S
    CROSS APPLY (
        SELECT REPLACE(REPLACE(REPLACE(LTRIM(RTRIM(S.Rd01_Hnm)), '.', ''), '(', ''), ')', '') AS location_name
    ) AS NameText
    CROSS APPLY (
        SELECT LEFT(NameText.location_name,
            CASE WHEN PATINDEX('%[ _]%', NameText.location_name) > 0
                 THEN PATINDEX('%[ _]%', NameText.location_name) - 1
                 ELSE LEN(NameText.location_name) END) AS first_word
    ) AS NamePart
    CROSS APPLY (
        SELECT CASE WHEN RIGHT(NamePart.first_word, 2) IN (N'창고', N'지점')
                    THEN LEFT(NamePart.first_word, LEN(NamePart.first_word) - 2)
                    ELSE NamePart.first_word END AS keyword
    ) AS LocationKey
    WHERE S.Rd01_Gcode = '0018'
      AND S.Rd01_Tcode IN (__SAVED_STOCK_CODES__)
      AND (RTRIM(S.Rd01_Hnm) LIKE N'%창고' OR RTRIM(S.Rd01_Hnm) LIKE N'%지점')
      AND S.Rd01_Tcode <> HeadOffice.stock_code
      AND LEN(LocationKey.keyword) >= 2
      AND CHARINDEX(LocationKey.keyword,
            REPLACE(COALESCE(H.Rd17_Other1, ''), ' ', '')) > 0
      AND NULLIF(LTRIM(RTRIM(D.Rd18_Stock_Cd)), '') IS NULL
) AS OrderLocation
""".strip()

_SELECT_COLUMNS = f"""
    RTRIM(H.Rd17_Or_YyMmDd) AS [발주일자],
    RTRIM(D.Rd18_OrVen_Cd) AS [발주거래처코드],
    ISNULL(OV.Rd03_Ven_Nm, '') AS [발주거래처명],
    D.Rd18_Or_Seq AS [발주순번],
    D.Rd18_Orsub_Seq AS [상세순번],
    RTRIM(H.Rd17_Put_YyMmDd) AS [납기일자],
    RTRIM(D.Rd18_Physic_Cd) AS [제품코드],
    ISNULL(P.Rd04_Physic_Nm, '') AS [제품명],
    RTRIM(D.Rd18_Cost_Apply_Cd) AS [단가적용처코드],
    ISNULL(CV.Rd03_Ven_Nm, '') AS [단가적용처명],
    RTRIM(D.Rd18_Stock_Apply_Cd) AS [재고적용처코드],
    ISNULL(SV.Rd03_Ven_Nm, '') AS [재고적용처명],
    {_ORDER_STOCK_CD_SQL} AS [재고위치코드],
    OrderLocation.match_count AS [__stock_location_match_count],
    ISNULL(ST.Rd01_Hnm, '') AS [재고위치명],
    D.Rd18_Unit_Cost AS [단가],
    D.Rd18_Quantity AS [발주수량],
    D.Rd18_Oquantity AS [할증수량],
    D.Rd18_In_Quantity AS [입고수량],
    CASE D.Rd18_Or_Di
        WHEN '1' THEN D.Rd18_Quantity + D.Rd18_Oquantity
        WHEN '2' THEN D.Rd18_Quantity + D.Rd18_Oquantity - D.Rd18_In_Quantity
        WHEN '3' THEN 0
        ELSE NULL
    END AS [미입고수량],
    RTRIM(D.Rd18_Or_Di) AS [발주상태코드],
    ISNULL(OS.Rd01_Hnm, '') AS [발주상태명],
    RTRIM(H.Rd17_DamDang) AS [발주담당자코드],
    ISNULL(U.Rd06_User_Nm, '') AS [발주담당자명],
    RTRIM(D.Rd18_Pro_Ven_Cd) AS [예상매출처코드],
    ISNULL(PV.Rd03_Ven_Nm, '') AS [예상매출처명],
    RTRIM(D.Rd18_Real_Ven_Cd) AS [실납처코드],
    ISNULL(RV.Rd03_Ven_Nm, '') AS [실납처명]
""".strip()

_JOINS = f"""
FROM dbo.Rddbc180 AS D
INNER JOIN dbo.Rddbc170 AS H
    ON H.Rd17_Or_YyMmDd = D.Rd18_Or_YyMmDd
   AND H.Rd17_Orven_Cd = D.Rd18_OrVen_Cd
   AND H.Rd17_Or_Seq = D.Rd18_Or_Seq
LEFT JOIN dbo.Rddbc040 AS P ON D.Rd18_Physic_Cd = P.Rd04_Physic_Cd
LEFT JOIN dbo.Rddbc030 AS OV ON D.Rd18_OrVen_Cd = OV.Rd03_Ven_Cd
LEFT JOIN dbo.Rddbc030 AS CV ON D.Rd18_Cost_Apply_Cd = CV.Rd03_Ven_Cd
LEFT JOIN dbo.Rddbc030 AS SV ON D.Rd18_Stock_Apply_Cd = SV.Rd03_Ven_Cd
LEFT JOIN dbo.Rddbc030 AS PV ON D.Rd18_Pro_Ven_Cd = PV.Rd03_Ven_Cd
LEFT JOIN dbo.Rddbc030 AS RV ON D.Rd18_Real_Ven_Cd = RV.Rd03_Ven_Cd
{_ORDER_STOCK_APPLIES}
LEFT JOIN dbo.Rddbc010 AS ST
    ON ST.Rd01_Gcode = '0018'
   AND {_ORDER_STOCK_CD_SQL} = ST.Rd01_Tcode
LEFT JOIN dbo.Rddbc010 AS OS
    ON D.Rd18_Or_Di_Gcode = OS.Rd01_Gcode
   AND D.Rd18_Or_Di = OS.Rd01_Tcode
LEFT JOIN dbo.Rddbc060 AS U ON H.Rd17_DamDang = U.Rd06_User_Cd
{_PRODUCT_JOINS}
""".strip()

# Price fallback needs only the R170/R180 detail grain.  Keep this separate
# from the user-facing order lookup so its projection never inherits names or
# product-master joins used exclusively for display and NLQ filters.
_ORDER_PRICE_HISTORY_MINIMAL_COLUMNS = """
    RTRIM(H.Rd17_Or_YyMmDd) AS [발주일자],
    RTRIM(D.Rd18_Physic_Cd) AS [제품코드],
    RTRIM(D.Rd18_Cost_Apply_Cd) AS [단가적용처코드],
    D.Rd18_Unit_Cost AS [단가],
    RTRIM(D.Rd18_Or_Di) AS [발주상태코드],
    RTRIM(D.Rd18_OrVen_Cd) AS [발주거래처코드],
    D.Rd18_Or_Seq AS [발주순번],
    D.Rd18_Orsub_Seq AS [상세순번]
""".strip()

_ORDER_PRICE_HISTORY_MINIMAL_OUTPUT_COLUMNS = """
    [발주일자], [제품코드], [단가적용처코드], [단가],
    [발주상태코드], [발주거래처코드], [발주순번], [상세순번]
""".strip()

_ORDER_PRICE_HISTORY_MINIMAL_JOINS = """
FROM dbo.Rddbc180 AS D
INNER JOIN dbo.Rddbc170 AS H
    ON H.Rd17_Or_YyMmDd = D.Rd18_Or_YyMmDd
   AND H.Rd17_Orven_Cd = D.Rd18_OrVen_Cd
   AND H.Rd17_Or_Seq = D.Rd18_Or_Seq
""".strip()

_ORDER_UNIT_HISTORY_MINIMAL_JOINS = _ORDER_PRICE_HISTORY_MINIMAL_JOINS + "\n" + _ORDER_STOCK_APPLIES

_ORDER_UNIT_HISTORY_MINIMAL_COLUMNS = """
    RTRIM(H.Rd17_Or_YyMmDd) AS [발주일자],
    RTRIM(D.Rd18_OrVen_Cd) AS [발주거래처코드],
    RTRIM(D.Rd18_Physic_Cd) AS [제품코드],
    D.Rd18_Quantity AS [발주수량],
    D.Rd18_Or_Seq AS [발주순번],
    D.Rd18_Orsub_Seq AS [상세순번]
""".strip()

_ORDER_PRICE_SCOPE_MAX_CODES = 200
_ORDER_PRICE_DIRECT_PRODUCT_LIMIT = 64
_EXPECTED_DIRECT_PRODUCT_LIMIT = 64
_ORDER_UNIT_SCOPE_CHUNK_SIZE = 1000
_ORDER_UNIT_SCOPE_MAX_CHUNKS = 25  # Retained for the historical chunk-baseline diagnostic.


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _clean_codes(value: Any) -> tuple[str, ...]:
    if value in (None, ""):
        return ()
    values = value if isinstance(value, (list, tuple, set)) else (value,)
    return tuple(dict.fromkeys(code for code in (_clean(item) for item in values) if code))


def _bind_saved_order_locations(
    sql: str, values: list[Any], params: dict[str, Any],
) -> tuple[str, list[Any]]:
    marker = "__SAVED_STOCK_CODES__"
    if marker not in sql:
        return sql, values
    codes = (
        _clean_codes(params.get("_order_saved_stock_cd_list"))
        if "_order_saved_stock_cd_list" in params
        else _clean_codes(params.get("stock_cd_list"))
    )
    if not codes:
        return sql.replace(marker, "NULL"), values
    return sql.replace(marker, ",".join("?" for _ in codes)), [*codes, *values]


def _order_status_codes(value: Any, *, fallback: Any = "") -> tuple[str, ...]:
    codes = _clean_codes(value)
    if not codes and _clean(fallback):
        codes = (_clean(fallback),)
    return tuple(code for code in codes if code in {"1", "2", "3"})


def _date_value(value: Any, *, default: str = "") -> str:
    if isinstance(value, datetime):
        value = value.date()
    if isinstance(value, date):
        return value.strftime("%Y%m%d")
    digits = "".join(ch for ch in _clean(value) if ch.isdigit())
    if len(digits) != 8:
        return default
    try:
        parsed = datetime.strptime(digits, "%Y%m%d")
    except ValueError:
        return default
    if not 1900 <= parsed.year <= 2099:
        return default
    return digits


def _display_date(value: Any) -> str:
    text = _date_value(value)
    return f"{text[:4]}-{text[4:6]}-{text[6:]}" if text else _clean(value)


def _append_query_condition(parts: list[str], label: str, code: Any = "", name: Any = "") -> None:
    code_text = _clean(code)
    name_text = _clean(name)
    if code_text and name_text:
        parts.append(f"{label} {code_text} {name_text}")
    elif code_text:
        parts.append(f"{label} {code_text}")
    elif name_text:
        parts.append(f"{label} {name_text}")


def _expected_inbound_query_summary(params: dict[str, Any]) -> str:
    """Render the already-authoritative Calendar scope without recalculating it."""
    if params.get("_expected_inbound_explicit_period"):
        parts = [
            "발주기간 " + _display_date(params.get("date_from")) + " ~ " + _display_date(params.get("date_to")),
        ]
    else:
        dates = tuple(_date_value(value) for value in params.get("_business_dates") or ())
        dates = tuple(value for value in dates if value)
        if len(dates) != _EXPECTED_BUSINESS_DAY_COUNT:
            raise BusinessCalendarUnavailableError("expected inbound Calendar scope is unavailable")

        lower, upper = params["_expected_inbound_order_range"]
        base_date = _display_date(upper)
        scope_dates = ", ".join(_display_date(value) for value in sorted(dates))
        parts = [f"기준일 {base_date}", f"최근 {_EXPECTED_BUSINESS_DAY_COUNT}영업일: {scope_dates}",
                 f"발주기간 {_display_date(lower)} ~ {base_date}"]
    _append_query_condition(parts, "제품", params.get("physic_cd"), params.get("physic_nm"))
    _append_query_condition(parts, "발주처", params.get("order_vendor_cd"), params.get("order_vendor_nm"))
    _append_query_condition(parts, "단가적용처", params.get("cost_apply_cd"), params.get("cost_apply_nm"))
    _append_query_condition(parts, "재고적용처", params.get("stock_apply_cd"), params.get("stock_apply_nm"))
    stock_codes = _clean_codes(params.get("stock_cd_list"))
    _append_query_condition(parts, "재고위치", ",".join(stock_codes) or params.get("stock_cd"), params.get("stock_nm"))
    status_codes = _order_status_codes(params.get("status_codes"), fallback=params.get("status_code"))
    if status_codes:
        parts.append("발주상태 " + ",".join(status_codes))
    if params.get("has_outstanding"):
        parts.append("미입고 있음")
    return " / ".join(parts)


def normalize_order_params(params: Optional[dict[str, Any]] = None, *, mode: str) -> dict[str, Any]:
    source = dict(params or {})
    today = kst_today()
    out = normalize_product_master_filters(source)
    out.update(source)
    for key in (
        "physic_nm", "order_vendor_cd", "order_vendor_nm", "status_code",
        "cost_apply_cd", "cost_apply_nm", "stock_apply_cd", "stock_apply_nm",
        "stock_cd", "stock_nm", "expected_vendor_cd", "expected_vendor_nm",
        "real_vendor_cd", "real_vendor_nm", "order_staff_nm", "pharma_staff_nm",
    ):
        out[key] = _clean(source.get(key))
    out["status_codes"] = _order_status_codes(source.get("status_codes"), fallback=out["status_code"])
    if len(out["status_codes"]) == 1:
        out["status_code"] = out["status_codes"][0]
    out["stock_cd_list"] = _clean_codes(source.get("stock_cd_list") or source.get("stock_cds"))
    out["order_price_product_code_list"] = _clean_codes(source.get("order_price_product_code_list"))
    out["order_unit_product_code_list"] = _clean_codes(source.get("order_unit_product_code_list"))
    out["_order_unit_selected_scope"] = bool(source.get("_order_unit_selected_scope", False))
    out["pending_product_code_list"] = _clean_codes(source.get("pending_product_code_list"))
    out["_order_price_history_minimal"] = bool(source.get("_order_price_history_minimal", False))
    out['_order_price_tax_evidence'] = bool(source.get('_order_price_tax_evidence', False))
    out["_order_unit_history_minimal"] = bool(source.get("_order_unit_history_minimal", False))
    out["include_blank_stock_cd"] = bool(out["stock_cd_list"] or out["stock_cd"])
    if mode == "order":
        out["date_from"] = _date_value(source.get("date_from"), default=(today - timedelta(days=30)).strftime("%Y%m%d"))
        out["date_to"] = _date_value(source.get("date_to"), default=today.strftime("%Y%m%d"))
    else:
        # IO NLQ's default period policy supplies today's date for its generic
        # display contract.  It is not a user-specified expected-inbound range.
        auto_period = bool(source.get("_expected_inbound_auto_period"))
        explicit_from = "" if auto_period else _date_value(source.get("date_from"))
        explicit_to = "" if auto_period else _date_value(source.get("date_to"))
        out["_expected_inbound_explicit_period"] = bool(explicit_from and explicit_to)
        if out["_expected_inbound_explicit_period"]:
            out["date_from"] = explicit_from
            out["date_to"] = explicit_to
            out["_business_dates"] = ()
            out["_expected_inbound_order_range"] = (explicit_from, explicit_to)
            out["_business_calendar_authority"] = "not_applicable_explicit_period"
        else:
            out["date_from"] = ""
            out["date_to"] = ""
            out["_today"] = _date_value(source.get("_today"), default=today.strftime("%Y%m%d"))
            dates = _expected_business_dates(out)
            out["_business_dates"] = dates
            # Business days locate the start; ERP can post on any date in the window.
            out["_expected_inbound_order_range"] = (min(dates), out["_today"])
            out["_business_calendar_authority"] = "ssai_common_calendar"
    out["due_date_from"] = _date_value(source.get("due_date_from"))
    out["due_date_to"] = _date_value(source.get("due_date_to"))
    out["has_outstanding"] = bool(source.get("has_outstanding", False))
    limits = registered_query_limits(out, source_limit_env=_feature_spec().source_limit_env)
    out.update({"mode": mode, "display_top": limits.display_top, "source_top": limits.source_top, "top": limits.source_top, "_limit_contract": limits})
    return out


def _append_order_stock_filter(
    clauses: list[str], values: list[Any], params: dict[str, Any],
) -> None:
    codes = _clean_codes(params.get("stock_cd_list")) or _clean_codes(params.get("stock_cd"))
    if not codes:
        return
    # Explicit R180 locations stay indexable; blank rows use the same resolved
    # location as the projection and expected-inbound aggregation.
    placeholders = ','.join('?' for _ in codes)
    clause = (
        f"(D.Rd18_Stock_Cd IN ({placeholders}) OR "
        f"(NULLIF(LTRIM(RTRIM(D.Rd18_Stock_Cd)), '') IS NULL "
        f"AND {_ORDER_STOCK_CD_SQL} IN ({placeholders})))"
    )
    clauses.append(clause)
    values.extend(codes)
    values.extend(codes)


def _filters(params: dict[str, Any], *, mode: str) -> tuple[list[str], list[Any]]:
    if mode == "order" and params.get("_order_price_history_minimal"):
        return _order_price_history_minimal_filters(params)
    if mode == "order" and _use_order_unit_history_minimal(params):
        return _order_unit_history_minimal_filters(params)
    clauses = [_NORMAL_ORDER_PREDICATE]
    values: list[Any] = []
    if mode == "expected":
        status_codes = _order_status_codes(params.get("status_codes"), fallback=params.get("status_code"))
        if not status_codes:
            clauses.append("D.Rd18_Or_Di IN ('1', '2')")
        else:
            allowed_statuses = tuple(code for code in status_codes if code in {"1", "2"})
            if allowed_statuses:
                clauses.append(f"D.Rd18_Or_Di IN ({','.join('?' for _ in allowed_statuses)})")
                values.extend(allowed_statuses)
            else:
                clauses.append("1 = 0")
        clauses.extend(("H.Rd17_Or_YyMmDd >= ?", "H.Rd17_Or_YyMmDd <= ?"))
        values.extend(params["_expected_inbound_order_range"])
        pending_codes = params.get("pending_product_code_list") or ()
        if pending_codes and len(pending_codes) <= _ORDER_PRICE_SCOPE_MAX_CODES:
            clauses.append("D.Rd18_Physic_Cd IN (" + ",".join("?" for _ in pending_codes) + ")")
            values.extend(pending_codes)
    else:
        clauses.extend(("H.Rd17_Or_YyMmDd >= ?", "H.Rd17_Or_YyMmDd <= ?"))
        values.extend((params["date_from"], params["date_to"]))
        if params.get("_order_price_history") or params.get("_order_unit_history_minimal"):
            # Order calculation price history accepts only the established normal states.
            status_codes = _order_status_codes(params.get("status_codes")) or ("1", "2", "3")
            clauses.append(f"D.Rd18_Or_Di IN ({','.join('?' for _ in status_codes)})")
            values.extend(status_codes)
    exact = (
        ("order_vendor_cd", "D.Rd18_OrVen_Cd"),
        ("cost_apply_cd", "D.Rd18_Cost_Apply_Cd"), ("stock_apply_cd", "D.Rd18_Stock_Apply_Cd"),
        ("expected_vendor_cd", "D.Rd18_Pro_Ven_Cd"),
        ("real_vendor_cd", "D.Rd18_Real_Ven_Cd"),
    )
    likes = (
        ("physic_nm", "P.Rd04_Physic_Nm"), ("order_vendor_nm", "OV.Rd03_Ven_Nm"),
        ("cost_apply_nm", "CV.Rd03_Ven_Nm"), ("stock_apply_nm", "SV.Rd03_Ven_Nm"),
        ("stock_nm", "ST.Rd01_Hnm"), ("expected_vendor_nm", "PV.Rd03_Ven_Nm"),
        ("real_vendor_nm", "RV.Rd03_Ven_Nm"),
    )
    for key, expression in exact:
        if params.get(key):
            clauses.append(f"{expression} = ?")
            values.append(params[key])
    _append_order_stock_filter(clauses, values, params)
    for key, expression in likes:
        if params.get(key):
            clauses.append(filter_predicate(expression, params[key], values))
    if params.get("order_staff_nm"):
        clauses.append("(RTRIM(H.Rd17_DamDang) = ? OR U.Rd06_User_Nm LIKE ?)")
        values.extend((params["order_staff_nm"], f"%{params['order_staff_nm']}%"))
    if params.get("pharma_staff_nm"):
        clauses.append(
            "EXISTS (SELECT 1 FROM dbo.Rddbc040 AS StaffProduct WITH (NOLOCK) "
            "INNER JOIN dbo.Rddbc030 AS StaffVendor WITH (NOLOCK) "
            "ON StaffProduct.Rd04_Ven_Cd = StaffVendor.Rd03_Ven_Cd "
            "LEFT JOIN dbo.Rddbc060 AS StaffUser WITH (NOLOCK) "
            "ON StaffVendor.Rd03_Sales_Man = StaffUser.Rd06_User_Cd "
            "WHERE StaffProduct.Rd04_Physic_Cd = D.Rd18_Physic_Cd "
            "AND (RTRIM(StaffVendor.Rd03_Sales_Man) = ? OR StaffUser.Rd06_User_Nm LIKE ?))"
        )
        values.extend((params["pharma_staff_nm"], f"%{params['pharma_staff_nm']}%"))
    for key, expression, op in (("due_date_from", "H.Rd17_Put_YyMmDd", ">="), ("due_date_to", "H.Rd17_Put_YyMmDd", "<=")):
        if params.get(key):
            clauses.append(f"{expression} {op} ?")
            values.append(params[key])
    if params.get("has_outstanding"):
        clauses.append("CASE D.Rd18_Or_Di WHEN '1' THEN D.Rd18_Quantity + D.Rd18_Oquantity WHEN '2' THEN D.Rd18_Quantity + D.Rd18_Oquantity - D.Rd18_In_Quantity WHEN '3' THEN 0 END > 0")
    append_product_master_filter_clauses(clauses, values, params, expressions={**_PRODUCT_EXPRESSIONS, "physic_cd": "D.Rd18_Physic_Cd"})
    return clauses, values


def _order_price_history_minimal_filters(params: dict[str, Any]) -> tuple[list[str], list[Any]]:
    """Filters whose aliases are available in the R170/R180-only price path."""
    clauses = [
        _NORMAL_ORDER_PREDICATE,
        "H.Rd17_Or_YyMmDd >= ?",
        "H.Rd17_Or_YyMmDd <= ?",
    ]
    values: list[Any] = [params["date_from"], params["date_to"]]
    status_codes = _order_status_codes(params.get("status_codes")) or ("1", "2", "3")
    clauses.append(f"D.Rd18_Or_Di IN ({','.join('?' for _ in status_codes)})")
    values.extend(status_codes)
    # Price fallback cannot use zero or blank prices. Filtering here preserves
    # the existing "latest positive normal order" selection contract.
    clauses.append("D.Rd18_Unit_Cost > 0")
    if params.get("cost_apply_cd"):
        clauses.append("D.Rd18_Cost_Apply_Cd = ?")
        values.append(params["cost_apply_cd"])
    product_codes = _clean_codes(params.get("order_price_product_code_list"))
    # Medium IN lists can repeat date-range seeks. The calculation already
    # filters a bounded range read to its requested products and checks its cap.
    if product_codes and len(product_codes) <= _ORDER_PRICE_DIRECT_PRODUCT_LIMIT:
        clauses.append(
            "D.Rd18_Physic_Cd IN (" + ",".join("?" for _ in product_codes) + ")"
        )
        values.extend(product_codes)
    return clauses, values


def _use_order_unit_history_minimal(params: dict[str, Any]) -> bool:
    """Keep display/name filters on the registered query and optimize exact-code full scope only."""
    unsupported = (
        "physic_cd", "physic_nm", "order_vendor_nm", "cost_apply_nm", "stock_apply_nm", "stock_nm",
        "expected_vendor_nm", "real_vendor_nm", "order_staff_nm", "pharma_staff_nm",
        "maker_cd", "maker_nm", "product_keyword", "insu_cd", "barcode",
        "product_group_nm", "product_di_nm", "product_di_semantic_group",
        "product_prescription_semantic", "product_class_nm",
        "product_unit_price", "product_final_price_date", "product_add_user_nm", "product_mod_user_nm",
        "product_add_date_from", "product_add_date_to", "product_mod_date_from", "product_mod_date_to",
    )
    selected_scope = bool(params.get("_order_unit_selected_scope") and params.get("order_unit_product_code_list"))
    master_only = {
        "physic_cd", "physic_nm", "maker_cd", "maker_nm", "product_keyword", "insu_cd", "barcode",
        "product_group_nm", "product_di_nm", "product_di_semantic_group",
        "product_prescription_semantic", "product_class_nm", "product_unit_price",
        "product_final_price_date", "product_add_user_nm", "product_mod_user_nm",
        "product_add_date_from", "product_add_date_to", "product_mod_date_from", "product_mod_date_to",
    }
    return bool(
        params.get("_order_unit_history_minimal")
        and not any(_clean(params.get(key)) for key in unsupported if not selected_scope or key not in master_only)
        and not params.get("has_outstanding")
        and not params.get("due_date_from")
        and not params.get("due_date_to")
    )


def _order_unit_history_minimal_filters(params: dict[str, Any]) -> tuple[list[str], list[Any]]:
    """Preserve the full-scope unit-inference filters using only R170/R180 columns."""
    clauses = [
        _NORMAL_ORDER_PREDICATE,
        "H.Rd17_Or_YyMmDd >= ?",
        "H.Rd17_Or_YyMmDd <= ?",
    ]
    values: list[Any] = [params["date_from"], params["date_to"]]
    status_codes = _order_status_codes(params.get("status_codes")) or ("1", "2", "3")
    clauses.append(f"D.Rd18_Or_Di IN ({','.join('?' for _ in status_codes)})")
    values.extend(status_codes)
    if params.get("_order_unit_selected_scope"):
        codes = params.get("order_unit_product_code_list") or ()
        if not codes:
            raise ValueError("단위이력 선택 제품 범위가 비어 있습니다.")
        scope_xml = ElementTree.Element("codes")
        for code in codes:
            ElementTree.SubElement(scope_xml, "c").text = code
        clauses.append(
            "D.Rd18_Physic_Cd IN (SELECT X.C.value('(text())[1]', 'varchar(32)') "
            "FROM (SELECT CAST(? AS xml) AS [scope]) AS S "
            "CROSS APPLY S.[scope].nodes('/codes/c') AS X(C))"
        )
        values.append(ElementTree.tostring(scope_xml, encoding="unicode"))
    for key, expression in (
        ("order_vendor_cd", "D.Rd18_OrVen_Cd"),
        ("cost_apply_cd", "D.Rd18_Cost_Apply_Cd"),
        ("stock_apply_cd", "D.Rd18_Stock_Apply_Cd"),
        ("expected_vendor_cd", "D.Rd18_Pro_Ven_Cd"),
        ("real_vendor_cd", "D.Rd18_Real_Ven_Cd"),
    ):
        if params.get(key):
            clauses.append(f"{expression} = ?")
            values.append(params[key])
    _append_order_stock_filter(clauses, values, params)
    return clauses, values


def _prepare(df: pd.DataFrame, *, mode: str, copy_frame: bool = True) -> pd.DataFrame:
    if not isinstance(df, pd.DataFrame) or df.empty:
        return df
    out = df.copy() if copy_frame else df
    def quality(value: Any) -> str:
        return "정상" if _date_value(value) else "비정상"
    out["발주일자 품질상태"] = out["발주일자"].map(quality)
    if mode == "expected":
        out["영업일 기준 유효 여부"] = "Y"
    out.insert(0, "조회순번", range(1, len(out) + 1))
    return out


def get_order_df(params: Optional[dict[str, Any]] = None, *, mode: str = "order") -> pd.DataFrame:
    qparams = normalize_order_params(params, mode=mode)
    unit_codes = qparams.get("order_unit_product_code_list") or ()
    clauses, values = _filters(qparams, mode=mode)
    minimal_history = mode == "order" and qparams.get("_order_price_history_minimal")
    minimal_unit_history = mode == "order" and _use_order_unit_history_minimal(qparams)
    selected_unit_scope = bool(minimal_unit_history and qparams.get("_order_unit_selected_scope") and unit_codes)
    large_unit_scope = selected_unit_scope and len(unit_codes) > _ORDER_UNIT_SCOPE_CHUNK_SIZE
    if minimal_history:
        tax_select = (', D.Rd18_Quantity AS [발주수량], D.Rd18_Supply_Price AS [단가근거공급가액], D.Rd18_Tax_Price AS [단가근거세액]'
                      if qparams.get('_order_price_tax_evidence') else '')
        tax_output = ', [발주수량], [단가근거공급가액], [단가근거세액]' if tax_select else ''
        sql = f"""WITH PriceHistory AS (
SELECT
{_ORDER_PRICE_HISTORY_MINIMAL_COLUMNS}{tax_select},
    ROW_NUMBER() OVER (
        PARTITION BY D.Rd18_Physic_Cd, D.Rd18_Cost_Apply_Cd
        ORDER BY H.Rd17_Or_YyMmDd DESC, D.Rd18_OrVen_Cd, D.Rd18_Or_Seq, D.Rd18_Orsub_Seq
    ) AS [__order_price_rank]
{_ORDER_PRICE_HISTORY_MINIMAL_JOINS}
WHERE {' AND '.join(clauses)}
)
SELECT TOP {int(qparams['top'])}
{_ORDER_PRICE_HISTORY_MINIMAL_OUTPUT_COLUMNS}{tax_output}
FROM PriceHistory
WHERE [__order_price_rank] = 1
ORDER BY [발주일자] DESC, [발주거래처코드], [발주순번], [상세순번]"""
    elif minimal_unit_history:
        if large_unit_scope:
            clauses, values = _order_unit_history_minimal_filters({**qparams, "_order_unit_selected_scope": False})
        top = "" if selected_unit_scope else f"TOP {int(qparams['top'])}"
        order_by = "" if large_unit_scope else "ORDER BY H.Rd17_Or_YyMmDd DESC,D.Rd18_OrVen_Cd,D.Rd18_Or_Seq,D.Rd18_Orsub_Seq"
        sql = f"""SELECT {top}
{_ORDER_UNIT_HISTORY_MINIMAL_COLUMNS}
{_ORDER_UNIT_HISTORY_MINIMAL_JOINS}
WHERE {' AND '.join(clauses)}
{order_by}"""
    else:
        sql = f"""SELECT TOP {int(qparams['top'])}\n{_SELECT_COLUMNS}\n{_JOINS}\nWHERE {' AND '.join(clauses)}\nORDER BY H.Rd17_Or_YyMmDd DESC,D.Rd18_OrVen_Cd,D.Rd18_Or_Seq,D.Rd18_Orsub_Seq"""
    sql, values = _bind_saved_order_locations(sql, values, qparams)
    source = execute_bound_select(sql, values)
    ambiguous_rows = 0
    if "__stock_location_match_count" in source.columns:
        ambiguous_rows = int((pd.to_numeric(source.pop("__stock_location_match_count"), errors="coerce") > 1).sum())
    raw_source_rows = len(source)
    if large_unit_scope:
        selected = set(unit_codes)
        normalized_codes = source["제품코드"].fillna("").astype(str).str.strip()
        source = source.loc[normalized_codes.isin(selected)].copy()
        del normalized_codes
    out = _prepare(source, mode=mode, copy_frame=not large_unit_scope)
    del source
    if isinstance(out, pd.DataFrame):
        out.attrs["order_history_query_mode"] = (
            "price_fallback_bounded_minimal" if minimal_history
            else "unit_inference_r170_r180_unscoped_python" if large_unit_scope
            else "unit_inference_r170_r180_scoped_sql" if selected_unit_scope
            else "unit_inference_r170_r180_minimal" if minimal_unit_history
            else "registered_order_display"
        )
        out.attrs["order_price_scope_bind_count"] = (
            len(qparams.get("order_price_product_code_list") or ())
            if minimal_history and len(qparams.get("order_price_product_code_list") or ()) <= _ORDER_PRICE_DIRECT_PRODUCT_LIMIT
            else 0
        )
        if selected_unit_scope:
            key = ["제품코드", "발주일자", "발주거래처코드", "발주순번", "상세순번"]
            duplicate_count = int(out.duplicated(key).sum()) if not out.empty else 0
            out.attrs["order_unit_history_complete_scope"] = duplicate_count == 0
            out.attrs["order_unit_scope_applied"] = True
            out.attrs["order_unit_scope_duplicate_count"] = duplicate_count
            out.attrs["order_unit_raw_source_rows"] = raw_source_rows
            out.attrs["order_unit_scope_out_rows"] = raw_source_rows - len(out)
            out.attrs["order_unit_physical_source_calls"] = 1
        else:
            out.attrs["order_unit_history_complete_scope"] = False
        out.attrs["order_unit_scope_product_count"] = len(unit_codes)
        out.attrs["order_unit_scope_chunk_count"] = 0
        out.attrs["order_location_ambiguous_rows"] = ambiguous_rows
    if ambiguous_rows:
        _LOG.warning("[order.stock_location] ambiguous_saved_remark_rows=%s", ambiguous_rows)
    return out


def get_expected_inbound_product_totals(
    params: Optional[dict[str, Any]] = None,
) -> pd.DataFrame:
    """Return expected inbound quantity at product grain for one stock scope."""
    qparams = normalize_order_params(params, mode="expected")
    capture_guard = bool(qparams.get('_capture_erp_order_recheck'))
    app_filters = {
        'cost_apply_cd': 'D.Rd18_Cost_Apply_Cd', 'stock_apply_cd': 'D.Rd18_Stock_Apply_Cd',
        'cost_apply_nm': 'CV.Rd03_Ven_Nm', 'stock_apply_nm': 'SV.Rd03_Ven_Nm',
    }
    app_clauses, app_values = [], []
    if capture_guard:
        for name, column in app_filters.items():
            if value := qparams.get(name):
                by_name = name.endswith('_nm')
                if by_name:
                    app_clauses.append(filter_predicate(column, value, app_values))
                else:
                    app_clauses.append(f'{column} = ?')
                    app_values.append(value)
    filter_params = {key: val for key, val in qparams.items() if key not in app_filters} if capture_guard else qparams
    pending_products = qparams['pending_product_code_list']
    post_filter = capture_guard and _EXPECTED_DIRECT_PRODUCT_LIMIT < len(pending_products) <= _ORDER_PRICE_SCOPE_MAX_CODES
    if post_filter:
        # Moderate IN lists can repeat the same warehouse-location resolution.
        filter_params['pending_product_code_list'] = ()
    clauses, values = _filters(filter_params, mode="expected")
    quantity = """CASE D.Rd18_Or_Di
        WHEN '1' THEN D.Rd18_Quantity + D.Rd18_Oquantity
        WHEN '2' THEN D.Rd18_Quantity + D.Rd18_Oquantity - D.Rd18_In_Quantity
        ELSE 0 END"""
    guard_columns = (f', COUNT_BIG(*) AS [_전체적용처행수], SUM({quantity}) AS [_전체적용처미입고], '
                     'SUM(CONVERT(bigint, CASE WHEN OrderLocation.match_count > 1 THEN 1 ELSE 0 END)) AS [_전체적용처위치중복], '
                     'SUM(CONVERT(bigint, AppScope.in_scope)) AS [_선택적용처행수]') if capture_guard else ''
    scope_apply = (f"CROSS APPLY (SELECT CASE WHEN {' AND '.join(app_clauses) or '1=1'} "
                   'THEN 1 ELSE 0 END in_scope) AS AppScope') if capture_guard else ''
    scoped_qty = f'CASE WHEN AppScope.in_scope=1 THEN {quantity} ELSE 0 END' if capture_guard else quantity
    scoped = 'AppScope.in_scope=1 AND ' if capture_guard else ''
    sql = f"""SELECT
    RTRIM(D.Rd18_Physic_Cd) AS [제품코드],
    SUM({scoped_qty}) AS [입고예정수량],
    SUM(CASE WHEN {scoped}NULLIF(LTRIM(RTRIM(D.Rd18_Stock_Cd)), '') IS NULL THEN 1 ELSE 0 END)
        AS [_공백재고위치행수],
    SUM(CASE WHEN {scoped}OrderLocation.match_count > 1 THEN 1 ELSE 0 END)
        AS [_중복재고위치행수]{guard_columns}
{_JOINS}
{scope_apply}
WHERE {' AND '.join(clauses)}
GROUP BY D.Rd18_Physic_Cd
ORDER BY D.Rd18_Physic_Cd"""
    sql, values = _bind_saved_order_locations(sql, [*app_values, *values], qparams)
    out = execute_bound_select(sql, values)
    if post_filter and isinstance(out, pd.DataFrame) and '제품코드' in out:
        out = out.loc[out['제품코드'].map(_clean).isin(set(pending_products))]
    guard = None
    if capture_guard:
        columns = ['제품코드', '_전체적용처행수', '_전체적용처미입고', '_전체적용처위치중복', '_선택적용처행수']
        if (not isinstance(out, pd.DataFrame) or not set(columns).issubset(out)
                or out[columns].isna().any().any()):
            raise ValueError('ERP 발주 검증용 미입고 원천을 확인할 수 없습니다.')
        keys = out['제품코드'].map(_clean)
        if keys.eq('').any() or keys.duplicated().any():
            raise ValueError('ERP 발주 검증용 미입고 제품 키가 유효하지 않습니다.')
        guard = dict(zip(keys, out[columns[1:4]].itertuples(index=False, name=None)))
        out = out.loc[out['_선택적용처행수'].gt(0)]
    include_blank = bool(qparams.get("include_blank_stock_cd"))
    stock_scope = list(_clean_codes(qparams.get("stock_cd_list")) or _clean_codes(qparams.get("stock_cd")))
    attrs = {
        "source_call_count": 1,
        "source_grain": "제품코드",
        "source_detail_grain": "Or_YyMmDd+OrVen_Cd+Or_Seq+Orsub_Seq",
        "business_day_count": _EXPECTED_BUSINESS_DAY_COUNT,
        "business_calendar_authority": qparams.get("_business_calendar_authority", "ssai_common_calendar"),
        "expected_inbound_order_range": qparams["_expected_inbound_order_range"],
        "stock_scope": stock_scope,
        "include_blank_stock_cd": include_blank,
        "blank_stock_location_included_rows": 0,
        "blank_stock_location_excluded_rows": None if not include_blank else 0,
        "ambiguous_saved_remark_rows": 0,
        "preserved_detail_dimensions": ["단가적용처코드", "재고적용처코드", "재고위치코드"],
    }
    if guard is not None:
        attrs['erp_order_open_guard'] = guard
    if out is None or not isinstance(out, pd.DataFrame) or out.empty:
        empty = pd.DataFrame(columns=["제품코드", "입고예정수량"])
        empty.attrs.update(attrs)
        return empty
    blank_series = (
        out["_공백재고위치행수"]
        if "_공백재고위치행수" in out.columns
        else pd.Series(0, index=out.index)
    )
    blank_rows = int(pd.to_numeric(blank_series, errors="coerce").fillna(0).sum())
    ambiguous_rows = int(pd.to_numeric(out.get("_중복재고위치행수", 0), errors="coerce").fillna(0).sum()) if "_중복재고위치행수" in out.columns else 0
    out = out[["제품코드", "입고예정수량"]].copy()
    out["제품코드"] = out["제품코드"].fillna("").astype(str).str.strip()
    out["입고예정수량"] = pd.to_numeric(out["입고예정수량"], errors="coerce").fillna(0)
    out = out.loc[out["제품코드"].ne("")].reset_index(drop=True)
    if out["제품코드"].duplicated().any():
        raise ValueError("expected inbound product projection must be one row per product")
    attrs["blank_stock_location_included_rows"] = blank_rows if include_blank else 0
    attrs["blank_stock_location_excluded_rows"] = 0 if include_blank else None
    attrs["ambiguous_saved_remark_rows"] = ambiguous_rows
    if ambiguous_rows:
        _LOG.warning("[order.stock_location] ambiguous_saved_remark_rows=%s mode=expected", ambiguous_rows)
    out.attrs.update(attrs)
    return out


def _date_to_obj(value: Any) -> date | None:
    text = _date_value(value)
    return datetime.strptime(text, "%Y%m%d").date() if text else None


def _result(params: Optional[dict[str, Any]], *, mode: str, title: str) -> dict[str, Any]:
    if not (params or {}).get("_order_stock_scope_resolved") or (params or {}).get("_order_stock_scope_policy") == "registered":
        from app.services.order_stock_location_scope import prepare_order_stock_scope

        scoped, error, _ = prepare_order_stock_scope(params or {}, saved_only=True)
        if error:
            message = "재고위치를 확인할 수 없습니다. 등록된 위치를 다시 지정해 주세요."
            if error in {"no_saved_locations", "profile_unavailable"}:
                message = "회사 기본 재고위치가 설정되지 않았습니다. 저장 조건을 확인해 주세요."
            return {
                "final": True, "type": "text", "title": title, "action": title,
                "params": dict(params or {}), "data": message, "message": message,
                "meta": {"result_status": "input_required", "input_required": True,
                         "stock_scope_reason": error, "service_call_skipped": True,
                         "source_call_count": 0, "row_count": 0, "row_count_total": 0,
                         "tableless_result": True},
            }
        params = scoped
    qparams = normalize_order_params(params, mode=mode)
    limits = qparams.pop("_limit_contract")
    df = get_order_df(qparams, mode=mode)
    display = df.head(int(qparams["display_top"])).copy()
    query_summary = (
        _expected_inbound_query_summary(qparams)
        if mode == "expected"
        else qparams["date_from"] + "~" + qparams["date_to"]
    )
    if mode == "order" and qparams.get("stock_cd_list"):
        query_summary += " / 재고위치 " + ",".join(qparams["stock_cd_list"])
    if qparams.get("maker_cd") or qparams.get("maker_nm"):
        parts = [query_summary]
        _append_query_condition(parts, "제약사", qparams.get("maker_cd"), qparams.get("maker_nm"))
        query_summary = " / ".join(parts)
    summary = f"조회조건: {query_summary}\n\n결과: {len(df):,}건"
    payload = build_feature_result(table=TABLE, title=title, params=qparams, df=df, summary_md=summary)
    payload.update({"df": df, "df_display": display, "records": display.to_dict(orient="records"), "columns": list(display.columns)})
    limit_hit = len(df) >= int(limits.source_top)
    meta = dict(payload.get("meta") or {})
    meta.update({
        "source_table": "Rddbc170+Rddbc180", "source_mode": mode,
        "source_grain": "Or_YyMmDd+OrVen_Cd+Or_Seq+Orsub_Seq", "source_call_count": 1,
        "full_source_ready": True, "full_source_bounded": True,
        "full_source_limit_rows": int(limits.source_top), "full_source_limit_source": limits.source_limit_source,
        "full_source_limit_hit": limit_hit, "full_source_truncated": "unverified" if limit_hit else False,
        "display_row_count": len(display), "row_count": len(display), "row_count_total": len(df),
        "display_top": int(qparams["display_top"]), "display_limit_source": limits.display_limit_source,
        "business_calendar_authority": qparams.get("_business_calendar_authority", "not_applicable") if mode == "expected" else "not_applicable",
        "business_day_count": _EXPECTED_BUSINESS_DAY_COUNT if mode == "expected" and not qparams.get("_expected_inbound_explicit_period") else 0,
        "business_dates": tuple(qparams.get("_business_dates") or ()) if mode == "expected" else (),
        "expected_inbound_order_range": qparams.get("_expected_inbound_order_range") if mode == "expected" else None,
        "expected_inbound_period_kind": "explicit_order_period" if qparams.get("_expected_inbound_explicit_period") else "recent_business_days",
        "query_summary": query_summary,
        "condition": query_summary,
        "ambiguous_saved_remark_rows": int(df.attrs.get("order_location_ambiguous_rows") or 0),
    })
    payload["meta"] = meta
    return payload


def get_order_result(params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    return _result(params, mode="order", title=ORDER_ACTION)


def get_expected_inbound_result(params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    return _result(params, mode="expected", title=EXPECTED_ACTION)


def get_order_export_df(params: Optional[dict[str, Any]] = None) -> pd.DataFrame:
    from app.services.order_stock_location_scope import prepare_order_stock_scope

    scoped, error, _ = prepare_order_stock_scope(params or {}, saved_only=True)
    if error:
        raise ValueError("재고위치를 확인할 수 없습니다.")
    return get_order_df(scoped, mode="order")


def get_expected_inbound_export_df(params: Optional[dict[str, Any]] = None) -> pd.DataFrame:
    from app.services.order_stock_location_scope import prepare_order_stock_scope

    scoped, error, _ = prepare_order_stock_scope(params or {}, saved_only=True)
    if error:
        raise ValueError("재고위치를 확인할 수 없습니다.")
    return get_order_df(scoped, mode="expected")
