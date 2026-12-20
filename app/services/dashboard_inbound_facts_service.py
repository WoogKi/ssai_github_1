"""Read-only inbound-date facts for Dashboard Lite.

This module deliberately owns the single Rddbc110 query used by the dashboard.
Business codes remain strings end to end so leading zeroes are never lost.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from contextlib import nullcontext
import logging
import time
from typing import Any, Mapping

import pandas as pd

from app.db.mssql_client import dashboard_measurement_phase, dashboard_query_measurement, get_active_dashboard_query_measurement
from app.services.rddbc_io_common import query_to_df
from app.services.product_supplier_scope_service import build_product_supplier_scope_sql
from app.services.saved_io_scope import SavedIoScope, bind_io_codes


log = logging.getLogger("ssai.sims.dashboard_inbound")

INBOUND_GCODE = "0012"
NORMAL_INBOUND_TCODES = ("001", "002")
INBOUND_RETURN_TCODES = ("101", "102", "193")
MAX_PRODUCT_SCOPE_BINDS = 1800


def _codes(value: Any) -> list[str]:
    values = value if isinstance(value, (list, tuple, set)) else [value]
    # ERP Gcode/Tcode are business strings.  Never turn numeric values into a
    # plausible-looking code because that would lose leading-zero semantics.
    return [item.strip() for item in values if isinstance(item, str) and item.strip()]


def _pairs(value: Any, expected_gcode: str) -> list[str]:
    out: list[str] = []
    for pair in _codes(value):
        gcode, sep, tcode = pair.partition(":")
        if sep and gcode == expected_gcode and tcode:
            out.append(tcode)
        elif not sep:
            # Production dashboard scope objects expose Tcodes because the
            # Gcode is fixed by each profile field.  Preserve explicit pair
            # support while binding those authoritative raw Tcodes as well.
            out.append(pair)
    return out


def _add_pair_filter(
    clauses: list[str],
    binds: dict[str, Any],
    *,
    gcode_column: str,
    tcode_column: str,
    bind_key: str,
    values: Any,
    expected_gcode: str,
) -> None:
    tcodes = _pairs(values, expected_gcode)
    if tcodes:
        clauses.append(f"{gcode_column} = '{expected_gcode}'")
        _add_in(clauses, binds, tcode_column, bind_key, tcodes)


def _add_in(clauses: list[str], binds: dict[str, Any], column: str, key: str, values: list[str]) -> None:
    if not values:
        return
    names: list[str] = []
    for index, value in enumerate(values):
        bind_key = f"{key}_{index}"
        binds[bind_key] = str(value)
        names.append(f"%({bind_key})s")
    clauses.append(f"{column} IN ({', '.join(names)})")


def _parse_cutoff(value: str) -> date:
    text = "".join(char for char in str(value or "") if char.isdigit())[:8]
    if len(text) != 8:
        return date.today()
    try:
        return datetime.strptime(text, "%Y%m%d").date()
    except ValueError:
        return date.today()


def summarize_transaction_cycle_dates(
    trade_dates: Any,
    *,
    cutoff_date: str,
    period_days: int = 90,
) -> dict[str, Any]:
    """Summarize distinct transaction dates without retaining source rows."""
    cutoff = _parse_cutoff(cutoff_date)
    cutoff_ts = pd.Timestamp(cutoff)
    window_days = max(1, int(period_days))
    window_start = cutoff_ts - pd.Timedelta(days=window_days - 1)
    values = pd.to_datetime(pd.Series(trade_dates), errors="coerce").dropna().dt.normalize()
    recent_days = values.loc[values.between(window_start, cutoff_ts)].drop_duplicates().sort_values()
    latest_date = recent_days.max() if not recent_days.empty else pd.NaT
    gaps = recent_days.diff().dt.days.dropna()
    if recent_days.empty:
        status = "no_data"
    elif len(recent_days) == 1:
        status = "single_trade_day"
    else:
        status = "success"
    return {
        "period_days": window_days,
        "cutoff_date": cutoff.strftime("%Y%m%d"),
        "window_start": window_start.strftime("%Y%m%d"),
        "window_end": cutoff.strftime("%Y%m%d"),
        "latest_date": "" if pd.isna(latest_date) else latest_date.strftime("%Y%m%d"),
        "elapsed_days": None if pd.isna(latest_date) else int((cutoff_ts - latest_date).days),
        "unique_trade_days": int(len(recent_days)),
        "average_interval_days": None if len(recent_days) < 2 else float(gaps.mean()),
        "result_status": status,
    }


def _sql(
    params: Mapping[str, Any], *, start_date: str, cutoff_date: str, io_scope: SavedIoScope | None = None
) -> tuple[str, dict[str, Any]]:
    binds: dict[str, Any] = {"inbound_start": str(start_date), "inbound_cutoff": str(cutoff_date)}
    product_filters: list[str] = []
    supplier_scope_sql = build_product_supplier_scope_sql(
        params, binds, product_code_sql="P.Rd04_Physic_Cd", bind_prefix="inbound_supplier"
    )
    if supplier_scope_sql:
        product_filters.append(supplier_scope_sql)
    _add_pair_filter(product_filters, binds, gcode_column="P.Rd04_Physic_Group_Gcode", tcode_column="P.Rd04_Physic_Group", bind_key="product_group", values=params.get("dashboard_product_group_list") or params.get("product_group_list"), expected_gcode="0013")
    _add_pair_filter(product_filters, binds, gcode_column="P.Rd04_Physic_Di_Gcode", tcode_column="P.Rd04_Physic_Di", bind_key="product_di", values=params.get("dashboard_product_di_list") or params.get("product_di_list"), expected_gcode="0004")
    _add_pair_filter(product_filters, binds, gcode_column="P.Rd04_Physic_Tax_Gcode", tcode_column="P.Rd04_Physic_Tax", bind_key="product_class", values=params.get("dashboard_product_class_list") or params.get("product_class_list"), expected_gcode="0031")
    scope_codes = sorted(set(_codes(params.get("inbound_product_code_list"))))
    if 0 < len(scope_codes) <= MAX_PRODUCT_SCOPE_BINDS:
        _add_in(product_filters, binds, "P.Rd04_Physic_Cd", "inbound_product_code", scope_codes)

    inbound_codes_clause = (
        bind_io_codes(
            "I.Rd11_Io_Gu", (*io_scope.normal_inbound_codes, *io_scope.inbound_return_codes),
            binds, prefix="inbound_io", style="pyformat",
        ) if io_scope is not None else "I.Rd11_Io_Gu IN ('001', '002', '101', '102', '193')"
    )
    transaction_filters = [
        "I.Rd11_Io_Gu_Gcode = '0012'",
        "I.Rd11_In_YyMmDd >= %(inbound_start)s",
        "I.Rd11_In_YyMmDd <= %(inbound_cutoff)s",
        inbound_codes_clause,
    ]
    stock_codes = _codes(params.get("stock_cd_list"))
    if stock_codes:
        transaction_filters.append("I.Rd11_Stock_Cd_Gcode = '0018'")
        _add_in(transaction_filters, binds, "I.Rd11_Stock_Cd", "stock_cd", stock_codes)
    vendor_filters: list[str] = []
    _add_pair_filter(vendor_filters, binds, gcode_column="FilterVendor.Rd03_Ven_Group_Gcode", tcode_column="FilterVendor.Rd03_Ven_Group", bind_key="vendor_group", values=params.get("vendor_group_list"), expected_gcode="0019")
    _add_pair_filter(vendor_filters, binds, gcode_column="FilterVendor.Rd03_Ven_Kind_Gcode", tcode_column="FilterVendor.Rd03_Ven_Kind", bind_key="vendor_kind", values=params.get("vendor_kind_list"), expected_gcode="0009")
    if vendor_filters:
        transaction_filters.append(
            "EXISTS (SELECT 1 FROM dbo.Rddbc030 AS FilterVendor WITH (NOLOCK) "
            "WHERE FilterVendor.Rd03_Ven_Cd = I.Rd11_Ven_Cd AND "
            + " AND ".join(vendor_filters)
            + ")"
        )
    where_sql = "\n  AND ".join(product_filters) if product_filters else "1 = 1"
    on_sql = "\n   AND ".join(transaction_filters)
    return f"""
WITH InboundEvents AS (
    SELECT
        LTRIM(RTRIM(I.Rd11_Physic_Cd)) AS product_code,
        LTRIM(RTRIM(I.Rd11_In_YyMmDd)) AS inbound_date,
        LTRIM(RTRIM(I.Rd11_Io_Gu)) AS io_tcode,
        LTRIM(RTRIM(I.Rd11_Ven_Cd)) AS vendor_code,
        SUM(COALESCE(I.Rd11_Quantity, 0)) AS quantity,
        SUM(COALESCE(I.Rd11_Oquantity, 0)) AS oquantity,
        SUM(COALESCE(I.Rd11_Supply_Price, 0)) AS supply_price
    FROM dbo.Rddbc110 AS I WITH (NOLOCK)
    WHERE {on_sql}
    GROUP BY
        LTRIM(RTRIM(I.Rd11_Physic_Cd)),
        LTRIM(RTRIM(I.Rd11_In_YyMmDd)),
        LTRIM(RTRIM(I.Rd11_Io_Gu)),
        LTRIM(RTRIM(I.Rd11_Ven_Cd)),
        CASE WHEN COALESCE(I.Rd11_Quantity, 0) + COALESCE(I.Rd11_Oquantity, 0) > 0 THEN 1 ELSE 0 END
)
SELECT
    LTRIM(RTRIM(P.Rd04_Physic_Cd)) AS product_code,
    LTRIM(RTRIM(P.Rd04_Ven_Cd)) AS manufacturer_vendor_code,
    LTRIM(RTRIM(ManufacturerVendor.Rd03_Ven_Nm)) AS manufacturer_vendor_name,
    LTRIM(RTRIM(ManufacturerVendor.Rd03_Sales_Man)) AS manufacturer_staff_code,
    LTRIM(RTRIM(ManufacturerStaff.Rd06_User_Nm)) AS manufacturer_staff_name,
    LTRIM(RTRIM(P.Rd04_Orven_Cd)) AS master_order_vendor_code,
    LTRIM(RTRIM(MasterVendor.Rd03_Ven_Nm)) AS master_order_vendor_name,
    LTRIM(RTRIM(MasterVendor.Rd03_Sales_Man)) AS master_order_staff_code,
    LTRIM(RTRIM(MasterStaff.Rd06_User_Nm)) AS master_order_staff_name,
    I.inbound_date,
    I.io_tcode,
    I.vendor_code,
    LTRIM(RTRIM(InboundVendor.Rd03_Ven_Nm)) AS inbound_vendor_name,
    LTRIM(RTRIM(InboundVendor.Rd03_Sales_Man)) AS inbound_vendor_staff_code,
    LTRIM(RTRIM(InboundStaff.Rd06_User_Nm)) AS inbound_vendor_staff_name,
    CAST(COALESCE(I.quantity, 0) AS decimal(28, 6)) AS quantity,
    CAST(COALESCE(I.oquantity, 0) AS decimal(28, 6)) AS oquantity,
    CAST(COALESCE(I.supply_price, 0) AS decimal(28, 6)) AS supply_price
FROM dbo.Rddbc040 AS P WITH (NOLOCK)
LEFT JOIN InboundEvents AS I
    ON I.product_code = P.Rd04_Physic_Cd
LEFT JOIN dbo.Rddbc030 AS InboundVendor WITH (NOLOCK)
    ON InboundVendor.Rd03_Ven_Cd = I.vendor_code
LEFT JOIN dbo.Rddbc060 AS InboundStaff WITH (NOLOCK)
    ON InboundStaff.Rd06_User_Cd = InboundVendor.Rd03_Sales_Man
LEFT JOIN dbo.Rddbc030 AS MasterVendor WITH (NOLOCK)
    ON MasterVendor.Rd03_Ven_Cd = P.Rd04_Orven_Cd
LEFT JOIN dbo.Rddbc060 AS MasterStaff WITH (NOLOCK)
    ON MasterStaff.Rd06_User_Cd = MasterVendor.Rd03_Sales_Man
LEFT JOIN dbo.Rddbc030 AS ManufacturerVendor WITH (NOLOCK)
    ON ManufacturerVendor.Rd03_Ven_Cd = P.Rd04_Ven_Cd
LEFT JOIN dbo.Rddbc060 AS ManufacturerStaff WITH (NOLOCK)
    ON ManufacturerStaff.Rd06_User_Cd = ManufacturerVendor.Rd03_Sales_Man
WHERE {where_sql}
""", binds


def _scope_authority_sql(
    params: Mapping[str, Any],
    *,
    cutoff_date: str,
    vendor_lookback_days: int,
    io_scope: SavedIoScope | None = None,
) -> tuple[str, dict[str, Any]]:
    """Return the representative-vendor authority at product grain.

    Order staff/vendor predicates depend on the winning recent inbound vendor,
    so they cannot be applied to raw R110 rows.  This query resolves that
    authority first without transferring the full 365-day event stream.
    """
    cutoff = _parse_cutoff(cutoff_date)
    vendor_start = (cutoff - timedelta(days=max(1, int(vendor_lookback_days)) - 1)).strftime("%Y%m%d")
    vendor_count_start = (cutoff - timedelta(days=89)).strftime("%Y%m%d")
    aggregate_start = min(vendor_start, vendor_count_start)
    order_selection = bool(params.get('_order_selection_contract'))
    purchase_expression = '0'
    if order_selection and (params.get('purchase_vendor_cd') or params.get('purchase_vendor_nm')):
        purchase_from = str(params.get('purchase_date_from') or vendor_start)
        purchase_to = str(params.get('purchase_date_to') or cutoff.strftime('%Y%m%d'))
        if _parse_cutoff(purchase_from) > _parse_cutoff(purchase_to) or _parse_cutoff(purchase_to) > cutoff:
            raise ValueError('매입 이력 기간은 계산 기준일 이내의 유효한 범위여야 합니다.')
        aggregate_start = min(aggregate_start, purchase_from)
    binds: dict[str, Any] = {
        "vendor_start": vendor_start,
        "vendor_count_start": vendor_count_start,
        "aggregate_start": aggregate_start,
        "inbound_cutoff": cutoff.strftime("%Y%m%d"),
    }
    if order_selection and (params.get('purchase_vendor_cd') or params.get('purchase_vendor_nm')):
        binds.update(purchase_from=purchase_from, purchase_to=purchase_to)
        predicates = ['I.Rd11_In_YyMmDd >= %(purchase_from)s', 'I.Rd11_In_YyMmDd <= %(purchase_to)s']
        for key, expression in (('purchase_vendor_cd', 'I.Rd11_Ven_Cd'),
                                ('purchase_vendor_nm', 'PurchaseVendor.Rd03_Ven_Nm')):
            if params.get(key):
                from app.services.erp_table_query_service import filter_predicate
                predicates.append(filter_predicate(expression, params[key], binds, key=key, codes=key.endswith('_cd')))
        purchase_expression = 'CASE WHEN ' + ' AND '.join(predicates) + ' THEN 1 ELSE 0 END'
    has_purchase = 'purchase_from' in binds
    purchase_value = 'COALESCE(R.purchase_vendor_match, 0)' if has_purchase else '0'
    order_columns = (', U.master_order_vendor_code, U.master_order_vendor_name, '
                     'U.master_order_staff_code, U.master_order_staff_name, '
                     + purchase_value + ' AS purchase_vendor_match') if order_selection else ''
    purchase_aggregate = ', MAX(' + purchase_expression + ') AS purchase_vendor_match' if has_purchase else ''
    purchase_window = (', MAX(purchase_vendor_match) OVER (PARTITION BY product_code) AS purchase_vendor_match'
                       if has_purchase else '')
    purchase_join = ('LEFT JOIN dbo.Rddbc030 AS PurchaseVendor WITH (NOLOCK) '
                     'ON PurchaseVendor.Rd03_Ven_Cd = I.Rd11_Ven_Cd') if has_purchase and params.get('purchase_vendor_nm') else ''
    product_filters: list[str] = []
    supplier_scope_sql = build_product_supplier_scope_sql(
        params, binds, product_code_sql="P.Rd04_Physic_Cd", bind_prefix="inbound_scope_supplier"
    )
    if supplier_scope_sql:
        product_filters.append(supplier_scope_sql)
    _add_pair_filter(product_filters, binds, gcode_column="P.Rd04_Physic_Group_Gcode", tcode_column="P.Rd04_Physic_Group", bind_key="scope_product_group", values=params.get("dashboard_product_group_list") or params.get("product_group_list"), expected_gcode="0013")
    _add_pair_filter(product_filters, binds, gcode_column="P.Rd04_Physic_Di_Gcode", tcode_column="P.Rd04_Physic_Di", bind_key="scope_product_di", values=params.get("dashboard_product_di_list") or params.get("product_di_list"), expected_gcode="0004")
    _add_pair_filter(product_filters, binds, gcode_column="P.Rd04_Physic_Tax_Gcode", tcode_column="P.Rd04_Physic_Tax", bind_key="scope_product_class", values=params.get("dashboard_product_class_list") or params.get("product_class_list"), expected_gcode="0031")
    order_products = sorted(set(_codes(params.get('inbound_product_code_list')))) if order_selection else []
    if 0 < len(order_products) <= MAX_PRODUCT_SCOPE_BINDS:
        _add_in(product_filters, binds, 'P.Rd04_Physic_Cd', 'scope_order_product', order_products)

    normal_inbound_clause = (
        bind_io_codes("I.Rd11_Io_Gu", io_scope.normal_inbound_codes, binds, prefix="scope_inbound_io", style="pyformat")
        if io_scope is not None else "I.Rd11_Io_Gu IN ('001', '002')"
    )
    transaction_filters = [
        "I.Rd11_Io_Gu_Gcode = '0012'",
        "I.Rd11_In_YyMmDd >= %(aggregate_start)s",
        "I.Rd11_In_YyMmDd <= %(inbound_cutoff)s",
        normal_inbound_clause,
        "COALESCE(I.Rd11_Quantity, 0) + COALESCE(I.Rd11_Oquantity, 0) > 0",
        "LTRIM(RTRIM(I.Rd11_Ven_Cd)) <> ''",
    ]
    stock_codes = _codes(params.get("stock_cd_list"))
    if stock_codes:
        transaction_filters.append("I.Rd11_Stock_Cd_Gcode = '0018'")
        _add_in(transaction_filters, binds, "I.Rd11_Stock_Cd", "scope_stock_cd", stock_codes)
    vendor_filters: list[str] = []
    _add_pair_filter(vendor_filters, binds, gcode_column="FilterVendor.Rd03_Ven_Group_Gcode", tcode_column="FilterVendor.Rd03_Ven_Group", bind_key="scope_vendor_group", values=params.get("vendor_group_list"), expected_gcode="0019")
    _add_pair_filter(vendor_filters, binds, gcode_column="FilterVendor.Rd03_Ven_Kind_Gcode", tcode_column="FilterVendor.Rd03_Ven_Kind", bind_key="scope_vendor_kind", values=params.get("vendor_kind_list"), expected_gcode="0009")
    if vendor_filters:
        transaction_filters.append(
            "EXISTS (SELECT 1 FROM dbo.Rddbc030 AS FilterVendor WITH (NOLOCK) "
            "WHERE FilterVendor.Rd03_Ven_Cd = I.Rd11_Ven_Cd AND "
            + " AND ".join(vendor_filters)
            + ")"
        )
    where_sql = "\n      AND ".join(product_filters) if product_filters else "1 = 1"
    on_sql = "\n       AND ".join(transaction_filters)
    return f"""
WITH ProductUniverse AS (
    SELECT
        LTRIM(RTRIM(P.Rd04_Physic_Cd)) AS product_code,
        LTRIM(RTRIM(P.Rd04_Ven_Cd)) AS manufacturer_vendor_code,
        LTRIM(RTRIM(ManufacturerVendor.Rd03_Ven_Nm)) AS manufacturer_vendor_name,
        LTRIM(RTRIM(ManufacturerVendor.Rd03_Sales_Man)) AS manufacturer_staff_code,
        LTRIM(RTRIM(ManufacturerStaff.Rd06_User_Nm)) AS manufacturer_staff_name,
        LTRIM(RTRIM(P.Rd04_Orven_Cd)) AS master_order_vendor_code,
        LTRIM(RTRIM(MasterVendor.Rd03_Ven_Nm)) AS master_order_vendor_name,
        LTRIM(RTRIM(MasterVendor.Rd03_Sales_Man)) AS master_order_staff_code,
        LTRIM(RTRIM(MasterStaff.Rd06_User_Nm)) AS master_order_staff_name
    FROM dbo.Rddbc040 AS P WITH (NOLOCK)
    LEFT JOIN dbo.Rddbc030 AS MasterVendor WITH (NOLOCK)
        ON MasterVendor.Rd03_Ven_Cd = P.Rd04_Orven_Cd
    LEFT JOIN dbo.Rddbc060 AS MasterStaff WITH (NOLOCK)
        ON MasterStaff.Rd06_User_Cd = MasterVendor.Rd03_Sales_Man
    LEFT JOIN dbo.Rddbc030 AS ManufacturerVendor WITH (NOLOCK)
        ON ManufacturerVendor.Rd03_Ven_Cd = P.Rd04_Ven_Cd
    LEFT JOIN dbo.Rddbc060 AS ManufacturerStaff WITH (NOLOCK)
        ON ManufacturerStaff.Rd06_User_Cd = ManufacturerVendor.Rd03_Sales_Man
    WHERE {where_sql}
), VendorAggregate AS (
    SELECT
        U.product_code,
        LTRIM(RTRIM(I.Rd11_Ven_Cd)) AS vendor_code,
        SUM(CASE WHEN I.Rd11_In_YyMmDd >= %(vendor_start)s
                 THEN COALESCE(I.Rd11_Quantity, 0) ELSE 0 END) AS vendor_quantity,
        SUM(CASE WHEN I.Rd11_In_YyMmDd >= %(vendor_start)s
                 THEN COALESCE(I.Rd11_Supply_Price, 0) ELSE 0 END) AS vendor_supply_price,
        MAX(CASE WHEN I.Rd11_In_YyMmDd >= %(vendor_start)s
                 THEN LTRIM(RTRIM(I.Rd11_In_YyMmDd)) END) AS vendor_last_date,
        SUM(CASE WHEN I.Rd11_In_YyMmDd >= %(vendor_start)s THEN 1 ELSE 0 END) AS vendor_event_count,
        SUM(CASE WHEN I.Rd11_In_YyMmDd >= %(vendor_count_start)s THEN 1 ELSE 0 END) AS vendor_count_90_event_count
        {purchase_aggregate}
    FROM ProductUniverse AS U
    INNER JOIN dbo.Rddbc110 AS I WITH (NOLOCK)
        ON I.Rd11_Physic_Cd = U.product_code
       AND {on_sql}
    {purchase_join}
    GROUP BY U.product_code, LTRIM(RTRIM(I.Rd11_Ven_Cd))
), RankedVendor AS (
    SELECT
        product_code, vendor_code, vendor_event_count,
        ROW_NUMBER() OVER (
            PARTITION BY product_code
            ORDER BY CASE WHEN vendor_event_count > 0 THEN 0 ELSE 1 END,
                     vendor_quantity DESC, vendor_supply_price DESC,
                     vendor_last_date DESC, vendor_code ASC
        ) AS vendor_rank,
        SUM(CASE WHEN vendor_count_90_event_count > 0 THEN 1 ELSE 0 END)
            OVER (PARTITION BY product_code) AS recent_inbound_vendor_count_90
        {purchase_window}
    FROM VendorAggregate
)
SELECT
    U.product_code,
    CASE WHEN R.vendor_event_count > 0 THEN R.vendor_code
         ELSE COALESCE(U.master_order_vendor_code, '') END AS recent_inbound_vendor_code,
    CASE WHEN R.vendor_event_count > 0 THEN COALESCE(LTRIM(RTRIM(InboundVendor.Rd03_Ven_Nm)), '')
         ELSE COALESCE(U.master_order_vendor_name, '') END AS recent_inbound_vendor_name,
    CASE WHEN R.vendor_event_count > 0 THEN COALESCE(LTRIM(RTRIM(InboundVendor.Rd03_Sales_Man)), '')
         ELSE COALESCE(U.master_order_staff_code, '') END AS recent_inbound_vendor_staff_code,
    CASE WHEN R.vendor_event_count > 0 THEN COALESCE(LTRIM(RTRIM(InboundStaff.Rd06_User_Nm)), '')
         ELSE COALESCE(U.master_order_staff_name, '') END AS recent_inbound_vendor_staff_name,
    U.manufacturer_vendor_code,
    U.manufacturer_vendor_name,
    U.manufacturer_staff_code,
    U.manufacturer_staff_name,
    COALESCE(R.recent_inbound_vendor_count_90, 0) AS recent_inbound_vendor_count_90,
    CASE WHEN R.vendor_event_count > 0 THEN 'actual_inbound'
         WHEN NULLIF(U.master_order_vendor_code, '') IS NOT NULL THEN 'master_order_vendor'
         ELSE 'none' END AS recent_inbound_vendor_source
    {order_columns}
FROM ProductUniverse AS U
LEFT JOIN RankedVendor AS R
    ON R.product_code = U.product_code AND R.vendor_rank = 1
LEFT JOIN dbo.Rddbc030 AS InboundVendor WITH (NOLOCK)
    ON InboundVendor.Rd03_Ven_Cd = R.vendor_code AND R.vendor_event_count > 0
LEFT JOIN dbo.Rddbc060 AS InboundStaff WITH (NOLOCK)
    ON InboundStaff.Rd06_User_Cd = InboundVendor.Rd03_Sales_Man
""", binds


def get_dashboard_inbound_scope_authority(
    params: dict,
    *,
    data_cutoff_date: str,
    vendor_lookback_days: int = 90,
    io_scope: SavedIoScope | None = None,
) -> pd.DataFrame:
    """Resolve order staff/vendor scope without loading detailed R110 facts."""
    started = time.perf_counter()
    sql, binds = _scope_authority_sql(
        params or {}, cutoff_date=data_cutoff_date, vendor_lookback_days=vendor_lookback_days,
        io_scope=io_scope,
    )
    query_started = time.perf_counter()
    authority = query_to_df(sql, binds)
    query_elapsed_ms = int((time.perf_counter() - query_started) * 1000)
    if authority is None:
        authority = pd.DataFrame()
    source_rows = len(authority)
    for column in authority.columns:
        if column != "product_code" and authority[column].dtype == object:
            authority[column] = authority[column].fillna("").astype(str).str.strip()
    if "product_code" in authority:
        authority["product_code"] = authority["product_code"].fillna("").astype(str).str.strip()
        authority = authority.drop_duplicates("product_code", keep="last").reset_index(drop=True)
    if "recent_inbound_vendor_count_90" in authority:
        authority["recent_inbound_vendor_count_90"] = (
            pd.to_numeric(authority["recent_inbound_vendor_count_90"], errors="coerce").fillna(0).astype(int)
        )
    authority.attrs["inbound_scope_authority_rows"] = len(authority)
    authority.attrs["inbound_scope_authority_elapsed_ms"] = int((time.perf_counter() - started) * 1000)
    authority.attrs["inbound_source_rows"] = source_rows
    authority.attrs["inbound_query_elapsed_ms"] = query_elapsed_ms
    authority.attrs["inbound_query_count"] = 1
    products = sorted(set(_codes((params or {}).get('inbound_product_code_list')))) if (params or {}).get('_order_selection_contract') else []
    bounded = 0 < len(products) <= MAX_PRODUCT_SCOPE_BINDS
    authority.attrs["inbound_product_scope_sql_mode"] = "bounded_order_compact_authority" if bounded else "profile_compact_authority"
    authority.attrs["inbound_product_scope_bind_count"] = len(products) if bounded else 0
    authority.attrs["inbound_product_scope_count"] = len(products)
    return authority


def build_dashboard_inbound_facts_frame(
    source_df: pd.DataFrame | None,
    *,
    data_cutoff_date: str,
    cycle_lookback_days: int = 365,
    vendor_lookback_days: int = 90,
    io_scope: SavedIoScope | None = None,
) -> pd.DataFrame:
    """Reduce the one-query row source to one vectorized inbound facts row per product."""
    started = time.perf_counter()
    columns = [
        "product_code", "last_normal_inbound_date", "normal_inbound_day_count_365",
        "avg_inbound_cycle_days", "inbound_delay_days", "inbound_delay_threshold_days",
        "inbound_data_status", "inbound_delayed_candidate", "normal_inbound_raw_qty_365",
        "normal_inbound_positive_qty_365", "inbound_return_raw_qty_365",
        "normal_inbound_90_exists", "normal_inbound_365_exists", "recent_inbound_vendor_code",
        "recent_inbound_vendor_name", "recent_inbound_vendor_qty_90", "recent_inbound_vendor_last_date", "recent_inbound_vendor_source",
        "recent_inbound_vendor_staff_code", "recent_inbound_vendor_staff_name",
        "manufacturer_vendor_code", "manufacturer_vendor_name",
        "manufacturer_staff_code", "manufacturer_staff_name",
        "recent_inbound_vendor_count_90", "master_order_staff_code", "master_order_staff_name",
        "recent_inbound_vendor_fallback", "inbound_cycle_days", "inbound_vendor_days", "data_cutoff_date",
    ]
    raw = source_df.copy() if isinstance(source_df, pd.DataFrame) else pd.DataFrame()
    if raw.empty or "product_code" not in raw.columns:
        result = pd.DataFrame(columns=columns)
        result.attrs["inbound_build_elapsed_ms"] = int((time.perf_counter() - started) * 1000)
        log.info("[dashboard.inbound.build] source_rows=0 product_rows=0 normalize_ms=0 event_aggregate_ms=0 gap_aggregate_ms=0 vendor_aggregate_ms=0 merge_finalize_ms=0 build_elapsed_ms=%s", result.attrs["inbound_build_elapsed_ms"])
        return result

    normalize_started = time.perf_counter()
    for key in (
        "inbound_date", "io_tcode", "vendor_code", "inbound_vendor_name",
        "inbound_vendor_staff_code", "inbound_vendor_staff_name",
        "manufacturer_vendor_code", "manufacturer_vendor_name",
        "manufacturer_staff_code", "manufacturer_staff_name",
        "master_order_vendor_code", "master_order_vendor_name",
        "master_order_staff_code", "master_order_staff_name",
    ):
        if key not in raw.columns:
            raw[key] = ""
        raw[key] = raw[key].fillna("").astype(str).str.strip()
    raw["product_code"] = raw["product_code"].fillna("").astype(str).str.strip()
    raw = raw.loc[raw["product_code"].ne("")].copy()
    for key in ("quantity", "oquantity", "supply_price"):
        if key not in raw.columns:
            raw[key] = 0.0
        raw[key] = pd.to_numeric(raw[key], errors="coerce").fillna(0.0)
    cutoff = _parse_cutoff(data_cutoff_date)
    cutoff_ts = pd.Timestamp(cutoff)
    cycle_start_ts = cutoff_ts - pd.Timedelta(days=max(1, int(cycle_lookback_days)) - 1)
    vendor_start_ts = cutoff_ts - pd.Timedelta(days=max(1, int(vendor_lookback_days)) - 1)
    purchase_vendor_count_start_ts = cutoff_ts - pd.Timedelta(days=89)
    raw["inbound_date_value"] = pd.to_datetime(raw["inbound_date"], format="%Y%m%d", errors="coerce")
    raw["event_qty"] = raw["quantity"] + raw["oquantity"]
    raw["within_cycle"] = raw["inbound_date_value"].between(cycle_start_ts, cutoff_ts, inclusive="both")
    raw["within_vendor"] = raw["inbound_date_value"].between(vendor_start_ts, cutoff_ts, inclusive="both")
    raw["within_purchase_vendor_count_90"] = raw["inbound_date_value"].between(
        purchase_vendor_count_start_ts, cutoff_ts, inclusive="both"
    )
    normal_codes = io_scope.normal_inbound_codes if io_scope is not None else NORMAL_INBOUND_TCODES
    return_codes = io_scope.inbound_return_codes if io_scope is not None else INBOUND_RETURN_TCODES
    raw["is_normal"] = raw["within_cycle"] & raw["io_tcode"].isin(normal_codes)
    raw["is_return"] = raw["within_cycle"] & raw["io_tcode"].isin(return_codes)
    raw["is_positive_normal"] = raw["is_normal"] & raw["event_qty"].gt(0)
    normalize_ms = int((time.perf_counter() - normalize_started) * 1000)

    master_columns = [
        "manufacturer_vendor_code", "manufacturer_vendor_name",
        "manufacturer_staff_code", "manufacturer_staff_name",
        "master_order_vendor_code", "master_order_vendor_name",
        "master_order_staff_code", "master_order_staff_name",
    ]
    master = raw[["product_code", *master_columns]].copy()
    master[master_columns] = master[master_columns].replace("", pd.NA)
    master = master.groupby("product_code", as_index=False, sort=False).first().fillna("")
    positive = raw.loc[raw["is_positive_normal"], [
        "product_code", "inbound_date_value", "event_qty", "quantity", "supply_price",
        "vendor_code", "inbound_vendor_name", "inbound_vendor_staff_code", "inbound_vendor_staff_name",
        "within_vendor", "within_purchase_vendor_count_90",
    ]].copy()
    event_aggregate_started = time.perf_counter()
    normal_raw = raw.loc[raw["is_normal"]].groupby("product_code", sort=False)["event_qty"].sum().rename("normal_inbound_raw_qty_365")
    normal_positive = positive.groupby("product_code", sort=False)["event_qty"].sum().rename("normal_inbound_positive_qty_365")
    returns = raw.loc[raw["is_return"]].groupby("product_code", sort=False)["event_qty"].sum().rename("inbound_return_raw_qty_365")
    history_365 = positive.groupby("product_code", sort=False).size().rename("_history_365_count")
    history_90 = positive.loc[positive["within_vendor"]].groupby("product_code", sort=False).size().rename("_history_90_count")
    vendor_count_90 = (
        positive.loc[positive["within_purchase_vendor_count_90"] & positive["vendor_code"].ne("")]
        .groupby("product_code", sort=False)["vendor_code"]
        .nunique()
        .rename("recent_inbound_vendor_count_90")
    )
    event_stats = pd.concat(
        [normal_raw, normal_positive, returns, history_365, history_90, vendor_count_90],
        axis=1,
    ).reset_index()
    event_aggregate_ms = int((time.perf_counter() - event_aggregate_started) * 1000)
    gap_started = time.perf_counter()
    normal_days = positive[["product_code", "inbound_date_value"]].drop_duplicates().sort_values(["product_code", "inbound_date_value"], kind="stable")
    normal_days["gap_days"] = normal_days.groupby("product_code", sort=False)["inbound_date_value"].diff().dt.days
    day_stats = normal_days.groupby("product_code", as_index=False, sort=False).agg(
        last_date=("inbound_date_value", "max"),
        normal_inbound_day_count_365=("inbound_date_value", "size"),
        avg_inbound_cycle_days=("gap_days", "mean"),
    )
    gap_aggregate_ms = int((time.perf_counter() - gap_started) * 1000)

    vendor_started = time.perf_counter()
    recent = positive.loc[positive["within_vendor"] & positive["vendor_code"].ne("")].copy()
    if recent.empty:
        vendor_top = pd.DataFrame(columns=[
            "product_code", "recent_inbound_vendor_code", "recent_inbound_vendor_name",
            "recent_inbound_vendor_staff_code", "recent_inbound_vendor_staff_name",
            "recent_inbound_vendor_qty_90", "recent_inbound_vendor_last_date",
        ])
    else:
        recent["inbound_vendor_name"] = recent["inbound_vendor_name"].replace("", pd.NA)
        vendor_top = recent.groupby(["product_code", "vendor_code"], as_index=False, sort=False).agg(
            recent_inbound_vendor_qty_90=("quantity", "sum"),
            _supply_price=("supply_price", "sum"),
            _last_date=("inbound_date_value", "max"),
            recent_inbound_vendor_name=("inbound_vendor_name", "first"),
            recent_inbound_vendor_staff_code=("inbound_vendor_staff_code", "first"),
            recent_inbound_vendor_staff_name=("inbound_vendor_staff_name", "first"),
        )
        vendor_top = vendor_top.sort_values(
            ["product_code", "recent_inbound_vendor_qty_90", "_supply_price", "_last_date", "vendor_code"],
            ascending=[True, False, False, False, True], kind="stable",
        ).drop_duplicates("product_code", keep="first")
        vendor_top = vendor_top.rename(columns={"vendor_code": "recent_inbound_vendor_code", "_last_date": "recent_inbound_vendor_last_date"})
        vendor_top["recent_inbound_vendor_name"] = vendor_top["recent_inbound_vendor_name"].fillna("")
        vendor_top["recent_inbound_vendor_staff_code"] = vendor_top["recent_inbound_vendor_staff_code"].fillna("")
        vendor_top["recent_inbound_vendor_staff_name"] = vendor_top["recent_inbound_vendor_staff_name"].fillna("")
        vendor_top["recent_inbound_vendor_last_date"] = vendor_top["recent_inbound_vendor_last_date"].dt.strftime("%Y%m%d")
        vendor_top = vendor_top[[
            "product_code", "recent_inbound_vendor_code", "recent_inbound_vendor_name",
            "recent_inbound_vendor_staff_code", "recent_inbound_vendor_staff_name",
            "recent_inbound_vendor_qty_90", "recent_inbound_vendor_last_date",
        ]]
    vendor_aggregate_ms = int((time.perf_counter() - vendor_started) * 1000)

    finalize_started = time.perf_counter()
    result = master.merge(day_stats, on="product_code", how="left").merge(event_stats, on="product_code", how="left").merge(vendor_top, on="product_code", how="left")
    for key in ("normal_inbound_raw_qty_365", "normal_inbound_positive_qty_365", "inbound_return_raw_qty_365", "recent_inbound_vendor_qty_90"):
        result[key] = pd.to_numeric(result.get(key), errors="coerce").fillna(0.0)
    result["normal_inbound_day_count_365"] = result["normal_inbound_day_count_365"].fillna(0).astype(int)
    result["recent_inbound_vendor_count_90"] = result["recent_inbound_vendor_count_90"].fillna(0).astype(int)
    result["normal_inbound_365_exists"] = result["_history_365_count"].fillna(0).gt(0)
    result["normal_inbound_90_exists"] = result["_history_90_count"].fillna(0).gt(0)
    result["inbound_delay_days"] = (cutoff_ts - result["last_date"]).dt.days
    result["inbound_delay_threshold_days"] = result["avg_inbound_cycle_days"].mul(2.0).clip(lower=14.0)
    result["inbound_delayed_candidate"] = result["normal_inbound_day_count_365"].ge(2) & result["inbound_delay_days"].gt(result["inbound_delay_threshold_days"])
    result["inbound_data_status"] = "normal"
    result.loc[result["normal_inbound_day_count_365"].le(1), "inbound_data_status"] = "insufficient"
    result.loc[result["inbound_delayed_candidate"], "inbound_data_status"] = "delayed_candidate"
    has_actual = result["recent_inbound_vendor_code"].fillna("").astype(str).ne("")
    has_master = result["master_order_vendor_code"].fillna("").astype(str).ne("")
    result["recent_inbound_vendor_source"] = "none"
    result.loc[has_master & ~has_actual, "recent_inbound_vendor_source"] = "master_order_vendor"
    result.loc[has_actual, "recent_inbound_vendor_source"] = "actual_inbound"
    result.loc[~has_actual & has_master, "recent_inbound_vendor_code"] = result.loc[~has_actual & has_master, "master_order_vendor_code"]
    result.loc[~has_actual & has_master, "recent_inbound_vendor_name"] = result.loc[~has_actual & has_master, "master_order_vendor_name"]
    result.loc[~has_actual & has_master, "recent_inbound_vendor_staff_code"] = result.loc[~has_actual & has_master, "master_order_staff_code"]
    result.loc[~has_actual & has_master, "recent_inbound_vendor_staff_name"] = result.loc[~has_actual & has_master, "master_order_staff_name"]
    result["recent_inbound_vendor_fallback"] = result["recent_inbound_vendor_source"].eq("master_order_vendor")
    result["last_normal_inbound_date"] = result["last_date"].dt.strftime("%Y%m%d").fillna("")
    result["recent_inbound_vendor_last_date"] = result["recent_inbound_vendor_last_date"].fillna("")
    result["recent_inbound_vendor_name"] = result["recent_inbound_vendor_name"].fillna("")
    result["recent_inbound_vendor_code"] = result["recent_inbound_vendor_code"].fillna("")
    result["recent_inbound_vendor_staff_code"] = result["recent_inbound_vendor_staff_code"].fillna("")
    result["recent_inbound_vendor_staff_name"] = result["recent_inbound_vendor_staff_name"].fillna("")
    result["inbound_cycle_days"] = int(cycle_lookback_days)
    result["inbound_vendor_days"] = int(vendor_lookback_days)
    result["data_cutoff_date"] = cutoff.strftime("%Y%m%d")
    result = result.reindex(columns=columns)
    merge_finalize_ms = int((time.perf_counter() - finalize_started) * 1000)
    result.attrs["inbound_build_elapsed_ms"] = int((time.perf_counter() - started) * 1000)
    # This is a bounded aggregate from the already-loaded inbound source.  It
    # deliberately keeps no daily source rows in the Dashboard facts/snapshot.
    purchase_cycle = summarize_transaction_cycle_dates(
        positive.loc[positive["within_vendor"], "inbound_date_value"],
        cutoff_date=cutoff.strftime("%Y%m%d"),
        period_days=vendor_lookback_days,
    )
    result.attrs["purchase_transaction_cycle"] = {
        "period_days": purchase_cycle["period_days"],
        "cutoff_date": purchase_cycle["cutoff_date"],
        "latest_date": purchase_cycle["latest_date"],
        "elapsed_days": purchase_cycle["elapsed_days"],
        "unique_trade_days": purchase_cycle["unique_trade_days"],
        "average_interval_days": purchase_cycle["average_interval_days"],
        "data_status": {
            "no_data": "missing",
            "single_trade_day": "insufficient",
            "success": "normal",
        }[purchase_cycle["result_status"]],
    }
    log.info(
        "[dashboard.inbound.build] source_rows=%s product_rows=%s normalize_ms=%s event_aggregate_ms=%s gap_aggregate_ms=%s vendor_aggregate_ms=%s merge_finalize_ms=%s build_elapsed_ms=%s",
        len(raw), len(result), normalize_ms, event_aggregate_ms, gap_aggregate_ms, vendor_aggregate_ms, merge_finalize_ms, result.attrs["inbound_build_elapsed_ms"],
    )
    return result


def get_dashboard_inbound_facts(
    params: dict,
    *,
    data_cutoff_date: str,
    cycle_lookback_days: int = 365,
    vendor_lookback_days: int = 90,
    io_scope: SavedIoScope | None = None,
) -> pd.DataFrame:
    """Execute exactly one read-only Rddbc110 query and return product facts."""
    started = time.perf_counter()
    cutoff = _parse_cutoff(data_cutoff_date)
    cycle_days = max(1, int(cycle_lookback_days))
    vendor_days = max(1, int(vendor_lookback_days))
    start_date = (cutoff - timedelta(days=cycle_days - 1)).strftime("%Y%m%d")
    sql, binds = _sql(params or {}, start_date=start_date, cutoff_date=cutoff.strftime("%Y%m%d"), io_scope=io_scope)
    query_started = time.perf_counter()
    measurement = get_active_dashboard_query_measurement()
    phase_context = (
        dashboard_measurement_phase(
            measurement,
            source="inbound",
            phase="inbound_sql",
            source_mode="detail_required",
        )
        if measurement is not None
        else nullcontext({})
    )
    with phase_context as phase_state:
        source = query_to_df(sql, binds)
        if isinstance(phase_state, dict) and isinstance(source, pd.DataFrame):
            phase_state["result_rows"] = len(source)
            phase_state["result_cols"] = len(source.columns)
    query_elapsed_ms = int((time.perf_counter() - query_started) * 1000)
    build_started = time.perf_counter()
    phase_context = (
        dashboard_measurement_phase(
            measurement,
            source="inbound",
            phase="inbound_pandas",
            source_mode="detail_required",
            input_rows=len(source) if isinstance(source, pd.DataFrame) else 0,
            input_cols=len(source.columns) if isinstance(source, pd.DataFrame) else 0,
        )
        if measurement is not None
        else nullcontext({})
    )
    with phase_context as phase_state:
        facts = build_dashboard_inbound_facts_frame(
            source,
            data_cutoff_date=cutoff.strftime("%Y%m%d"),
            cycle_lookback_days=cycle_days,
            vendor_lookback_days=vendor_days,
            io_scope=io_scope,
        )
        if isinstance(phase_state, dict):
            phase_state["result_rows"] = len(facts)
            phase_state["result_cols"] = len(facts.columns)
    facts.attrs["inbound_source_rows"] = int(len(source))
    facts.attrs["inbound_query_elapsed_ms"] = query_elapsed_ms
    facts.attrs["inbound_build_elapsed_ms"] = int((time.perf_counter() - build_started) * 1000)
    facts.attrs["inbound_source_elapsed_ms"] = int((time.perf_counter() - started) * 1000)
    facts.attrs["inbound_query_count"] = 1
    facts.attrs["inbound_sql_shape"] = "r110_event_grain_single_scan"
    facts.attrs["inbound_access_mode"] = "date_pk_range_single_scan_python_facts"
    scope_codes = sorted(set(_codes((params or {}).get("inbound_product_code_list"))))
    facts.attrs["inbound_product_scope_count"] = len(scope_codes)
    scope_is_bound = 0 < len(scope_codes) <= MAX_PRODUCT_SCOPE_BINDS
    facts.attrs["inbound_product_scope_sql_mode"] = (
        "bounded_product_in" if scope_is_bound else "oversized_profile_scope" if scope_codes else "none"
    )
    facts.attrs["inbound_product_scope_bind_count"] = len(scope_codes) if scope_is_bound else 0
    facts.attrs["inbound_product_scope_payload_count"] = len(scope_codes) if scope_is_bound else 0
    facts.attrs["inbound_sql"] = sql
    facts.attrs["inbound_binds"] = dict(binds)
    log.info(
        "[dashboard.inbound.source] sql_shape=r110_event_grain_single_scan access_mode=date_pk_range_single_scan_python_facts cycle_days=%s vendor_days=%s product_scope_count=%s scope_sql_mode=%s bind_count=%s source_rows=%s product_rows=%s query_elapsed_ms=%s query_count=1 cache_used=False",
        cycle_days, vendor_days, facts.attrs["inbound_product_scope_count"],
        facts.attrs["inbound_product_scope_sql_mode"], facts.attrs["inbound_product_scope_bind_count"],
        len(source), len(facts), query_elapsed_ms,
    )
    return facts
