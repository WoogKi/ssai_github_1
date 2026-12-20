# app/services/rddbc040_service.py
# -*- coding: utf-8 -*-
# VERSION = "rddbc040_service/2026-02-24-001"
# 제품코드(상품) 마스터(Rddbc040)

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

import logging
import time
import pandas as pd

try:
    import streamlit as st  # type: ignore
except Exception:
    st = None

from functools import wraps
from app.db.mssql_client import get_current_company_id, read_df, log_sql
from app.db.schema_map import SCHEMA as S
from app.db.schema_utils import al as _al_shared
from app.db.sql_utils import sql_safe_int
from app.services.product_master_filter_contract import append_product_master_filter_clauses

log = logging.getLogger("ssai")


def _standard_product_join():
    table, cols = _get_table_and_cols()
    vendors, vendor_cols = _get_table_and_cols_030()
    code, name = _al(cols, "physic_cd", "Rd04_Physic_Cd"), _al(cols, "physic_nm", "Rd04_Physic_Nm")
    standard = _al(cols, "standard", "Rd04_Standard")
    maker = _al(cols, "ven_cd", "Rd04_Ven_Cd")
    vendor_code, vendor_name = _al(vendor_cols, "ven_cd", "Rd03_Ven_Cd"), _al(vendor_cols, "ven_nm", "Rd03_Ven_Nm")
    fields = (f"RTRIM(P.{code})", f"RTRIM(P.{name})", f"RTRIM(S.Rd046_Standard_Cd)",
              f"RTRIM(P.{standard})", f"RTRIM(V.{vendor_name})")
    joins = f"""FROM {table} AS P
LEFT JOIN dbo.Rddbc046 AS S ON P.{code} = S.Rd046_Physic_Cd
LEFT JOIN {vendors} AS V ON P.{maker} = V.{vendor_code}"""
    return code, name, fields, joins


STANDARD_PRODUCT_COLUMNS = ["제품코드", "제품명", "표준코드", "규격", "제약사명"]


def search_standard_code_candidates(company_id: int, *, keyword: str = "", physic_cd: str = "") -> pd.DataFrame:
    """명시적 KPIS 검색용 제한 조회. 회사별 연결과 기존 제품 필터를 재사용한다."""
    from app.services.ssai_auth_service import connect_company_db

    keyword, physic_cd = keyword.strip(), physic_cd.strip()
    if (type(company_id) is not int or company_id <= 0 or bool(keyword) == bool(physic_cd)
            or len(keyword) > 100 or len(physic_cd) > 5
            or any(ord(c) < 32 for c in keyword + physic_cd)
            or (keyword and not any(c.isalnum() for c in keyword))):
        raise ValueError("invalid_product_search")
    code, name, fields, joins = _standard_product_join()
    where, params = [], []
    append_product_master_filter_clauses(
        where, params, {"physic_cd": physic_cd, "product_keyword": keyword},
        expressions={"physic_cd": f"P.{code}", "keyword": (f"P.{name}",)},
    )
    sql = f"""
SELECT DISTINCT TOP (201) {', '.join(f'{expr} AS [{label}]' for expr, label in zip(fields, STANDARD_PRODUCT_COLUMNS))}
{joins}
WHERE {" AND ".join(where)}
ORDER BY [제품코드], [표준코드], [제품명], [규격], [제약사명]
"""
    conn, cursor = None, None
    try:
        conn = connect_company_db(company_id)
        conn.timeout = 10
        cursor = conn.cursor()
        cursor.execute(sql, *params)
        rows = cursor.fetchmany(201)
        frame = pd.DataFrame.from_records([tuple(row) for row in rows[:200]], columns=STANDARD_PRODUCT_COLUMNS)
        frame.attrs["kpis_candidates_partial"] = len(rows) > 200
        return frame
    finally:
        try:
            if cursor is not None:
                cursor.close()
        finally:
            if conn is not None:
                conn.close()


def lookup_standard_code_products(company_id: int, standard_codes, *, check_scope) -> pd.DataFrame:
    """Batch lookup, preserving distinct products and counting R046 history duplicates."""
    from app.services.ssai_auth_service import connect_company_db

    codes = sorted(set(standard_codes))
    if (type(company_id) is not int or company_id <= 0 or len(codes) > 5000
            or any(not isinstance(v, str) or len(v) != 13 or not v.isascii() or not v.isdigit() for v in codes)):
        raise ValueError("invalid_standard_mapping")
    columns = STANDARD_PRODUCT_COLUMNS + ["연결원천건수"]
    if not codes:
        return pd.DataFrame(columns=columns)
    _, _, fields, joins = _standard_product_join()
    conn, cursor, rows = None, None, []
    try:
        check_scope()
        conn = connect_company_db(company_id)
        conn.timeout = 10
        cursor = conn.cursor()
        # 500 parameters stays below SQL Server's parameter limit; no per-result-row calls.
        for offset in range(0, len(codes), 500):
            check_scope()
            batch = codes[offset:offset + 500]
            remaining = 20001 - len(rows)
            sql = f"""SELECT TOP ({remaining}) {', '.join(fields)}, COUNT_BIG(*)
{joins}
WHERE S.Rd046_Standard_Cd IN ({','.join('?' for _ in batch)})
GROUP BY {', '.join(fields)}
ORDER BY {fields[2]}, {fields[0]}"""
            cursor.execute(sql, *batch)
            rows.extend(tuple(row) for row in cursor.fetchmany(remaining))
            check_scope()
            if len(rows) > 20000:
                raise ValueError("standard_mapping_limit")
        return pd.DataFrame.from_records(rows, columns=columns)
    finally:
        try:
            if cursor is not None:
                cursor.close()
        finally:
            if conn is not None:
                conn.close()


def _cache_data(ttl: int = 60, show_spinner: bool = False):
    def decorate(fn):
        if st is None or not hasattr(st, "cache_data"):
            return fn

        @st.cache_data(ttl=ttl, show_spinner=show_spinner)
        @wraps(fn)
        def cached(*, company_id, **kwargs):
            return fn(**kwargs)

        @wraps(fn)
        def scoped(**kwargs):
            company_id = get_current_company_id()
            if not company_id:
                return fn(**kwargs)
            return cached(company_id=company_id, **kwargs)

        scoped.clear = cached.clear
        return scoped
    return decorate


def _log_sql(sql: str, params: Any = None, tag: str = "[rddbc040]") -> None:
    try:
        log_sql(tag, sql, params)
        return
    except TypeError:
        pass
    try:
        log_sql(sql, params)
        return
    except TypeError:
        pass
    try:
        log_sql(sql)
    except Exception:
        return


def _sql_safe_int(col_ref: str) -> str:
    return sql_safe_int(col_ref)


def _get_table_and_cols() -> Tuple[str, Dict[str, str]]:
    try:
        return S["tables"]["rddbc040"], S["cols"]["rddbc040"]
    except Exception:
        # 최소 fallback (핵심만)
        return "dbo.Rddbc040", {
            "physic_cd": "Rd04_Physic_Cd",
            "insu_cd": "Rd04_Insu_Cd",
            "physic_nm": "Rd04_Physic_Nm",
            "ven_cd": "Rd04_Ven_Cd",
            "orven_cd": "Rd04_Orven_Cd",
            "bar1": "Rd04_Bar_Code1",
            "bar2": "Rd04_Bar_Code2",
            "bar3": "Rd04_Bar_Code3",
            "bar4": "Rd04_Bar_Code4",
            "bar5": "Rd04_Bar_Code5",
            "group_g": "Rd04_Physic_Group_Gcode",
            "group": "Rd04_Physic_Group",
            "di_g": "Rd04_Physic_Di_Gcode",
            "di": "Rd04_Physic_Di",
            "flag_g": "Rd04_Physic_Flag_Gcode",
            "flag": "Rd04_Physic_Flag",
            "cons_g": "Rd04_Cons_Gcode",
            "cons": "Rd04_Cons",
            "physic_gu_g": "Rd04_Physic_Gu_Gcode",
            "physic_gu": "Rd04_Physic_Gu",
            "insu_date": "Rd04_Insu_Date",
            "insu_price": "Rd04_Insu_Price",
            "unit": "Rd04_Unit",
            "standard": "Rd04_Standard",
            "use_gu": "Rd04_Use_Gu",
            "delflag": "Rd04_Del_Flag",
            "add_date": "Rd04_Add_Date",
            "add_cd": "Rd04_Add_Cd",
            "mod_date": "Rd04_Mod_Date",
            "mod_cd": "Rd04_Mod_Cd",
        }


def _get_table_and_cols_030() -> Tuple[str, Dict[str, str]]:
    try:
        return S["tables"]["rddbc030"], S["cols"]["rddbc030"]
    except Exception:
        return "dbo.Rddbc030", {"ven_cd": "Rd03_Ven_Cd", "ven_nm": "Rd03_Ven_Nm", "sales_man_cd": "Rd03_Sales_Man"}


def _get_table_and_cols_060() -> Tuple[str, Dict[str, str]]:
    try:
        return S["tables"]["rddbc060"], S["cols"]["rddbc060"]
    except Exception:
        return "dbo.Rddbc060", {"user_cd": "Rd06_User_Cd", "user_nm": "Rd06_User_Nm"}


def _get_table_and_cols_010() -> Tuple[str, Dict[str, str]]:
    try:
        return S["tables"]["rddbc010"], S["cols"]["rddbc010"]
    except Exception:
        return "dbo.Rddbc010", {"gcode": "Rd01_Gcode", "tcode": "Rd01_Tcode", "hnm": "Rd01_Hnm"}


def _al(cols: Dict[str, str], key: str, default: str) -> str:
    return _al_shared(cols, key, default)


def _norm_params(params):
    if params is None:
        return None
    if isinstance(params, list):
        return tuple(params) if params else None
    return params

def _build_from_join() -> Tuple[str, Dict[str, str]]:
    """
    Rddbc040 + 조인:
    - Rddbc030: 제약사명
    - Rddbc010: (gcode,tcode) 코드명들
    - Rddbc060: 등록/수정자명
    """
    T040, C040 = _get_table_and_cols()
    T030, C030 = _get_table_and_cols_030()
    T060, C060 = _get_table_and_cols_060()
    T010, C010 = _get_table_and_cols_010()

    physic_cd = _al(C040, "physic_cd", "Rd04_Physic_Cd")
    ven_cd = _al(C040, "ven_cd", "Rd04_Ven_Cd")
    orven_cd = _al(C040, "orven_cd", "Rd04_Orven_Cd")
    add_cd = _al(C040, "add_cd", "Rd04_Add_Cd")
    mod_cd = _al(C040, "mod_cd", "Rd04_Mod_Cd")

    group_g = _al(C040, "group_g", "Rd04_Physic_Group_Gcode")
    group_t = _al(C040, "group", "Rd04_Physic_Group")
    di_g = _al(C040, "di_g", "Rd04_Physic_Di_Gcode")
    di_t = _al(C040, "di", "Rd04_Physic_Di")
    flag_g = _al(C040, "flag_g", "Rd04_Physic_Flag_Gcode")
    flag_t = _al(C040, "flag", "Rd04_Physic_Flag")
    cons_g = _al(C040, "cons_g", "Rd04_Cons_Gcode")
    cons_t = _al(C040, "cons", "Rd04_Cons")
    pg_g = _al(C040, "physic_gu_g", "Rd04_Physic_Gu_Gcode")
    pg_t = _al(C040, "physic_gu", "Rd04_Physic_Gu")

    ven_cd_030 = _al(C030, "ven_cd", "Rd03_Ven_Cd")
    ven_nm_030 = _al(C030, "ven_nm", "Rd03_Ven_Nm")
    sales_man_cd_030 = _al(C030, "sales_man_cd", "Rd03_Sales_Man")

    user_cd = _al(C060, "user_cd", "Rd06_User_Cd")
    user_nm = _al(C060, "user_nm", "Rd06_User_Nm")

    gcode = _al(C010, "gcode", "Rd01_Gcode")
    tcode = _al(C010, "tcode", "Rd01_Tcode")
    hnm = _al(C010, "hnm", "Rd01_Hnm")

    from_join = f"""
FROM {T040} a
LEFT JOIN {T030} v   ON a.{ven_cd} = v.{ven_cd_030}
LEFT JOIN {T030} ov  ON a.{orven_cd} = ov.{ven_cd_030}
LEFT JOIN {T060} ms  ON v.{sales_man_cd_030} = ms.{user_cd}
LEFT JOIN {T060} os  ON ov.{sales_man_cd_030} = os.{user_cd}
LEFT JOIN {T060} au  ON a.{add_cd} = au.{user_cd}
LEFT JOIN {T060} mu  ON a.{mod_cd} = mu.{user_cd}

LEFT JOIN {T010} g   ON a.{group_g} = g.{gcode} AND a.{group_t} = g.{tcode}
LEFT JOIN {T010} d   ON a.{di_g}    = d.{gcode} AND a.{di_t}    = d.{tcode}
LEFT JOIN {T010} f   ON a.{flag_g}  = f.{gcode} AND a.{flag_t}  = f.{tcode}
LEFT JOIN {T010} c   ON a.{cons_g}  = c.{gcode} AND a.{cons_t}  = c.{tcode}
LEFT JOIN {T010} pg  ON a.{pg_g}    = pg.{gcode} AND a.{pg_t}   = pg.{tcode}
LEFT JOIN dbo.Rddbc046 std ON a.{physic_cd} = std.Rd046_Physic_Cd
""".strip()

    extra = {
        "ven_nm": f"v.{ven_nm_030}",
        "maker_manager_nm": f"ms.{user_nm}",
        "order_vendor_nm": f"ov.{ven_nm_030}",
        "order_vendor_manager_nm": f"os.{user_nm}",
        "group_name": f"g.{hnm}",
        "di_name": f"d.{hnm}",
        "flag_name": f"f.{hnm}",
        "cons_name": f"c.{hnm}",
        "physic_gu_name": f"pg.{hnm}",
        "add_user_nm": f"au.{user_nm}",
        "mod_user_nm": f"mu.{user_nm}",
        "order_key": f"a.{physic_cd}",
        "standard_alias": "std",
    }
    return from_join, extra


# 검색/목록: 제품코드(상품) 검색 및 목록 조회. 다양한 검색조건 허용. 결과는 조인된 정보 포함 전체 컬럼.
@_cache_data(ttl=60, show_spinner=False)
def search_goods_full(
    *,
    top: int = 2000,
    keyword: str = "",
    physic_cd: str = "",
    insu_cd: str = "",
    barcode: str = "",
    ven_nm_kw: str = "",
    maker_cd: str = "",
    order_vendor_nm_kw: str = "",
    maker_manager_nm_kw: str = "",
    order_vendor_manager_nm_kw: str = "",
    group_name_kw: str = "",
    di_name_kw: str = "",
    product_di_semantic_group: str = "",
    product_prescription_semantic: str = "",

    physic_gu_name_kw: str = "",
    add_user_nm_kw: str = "",
    add_date_from: str = "",
    add_date_to: str = "",
    mod_user_nm_kw: str = "",
    mod_date_from: str = "",
    mod_date_to: str = "",

    unit_price_kw: str = "",
    final_price_date_kw: str = "",
    only_use: bool = False,
    with_count: bool = True,
    order_numeric: bool = True,
) -> pd.DataFrame:
    """
    제품코드 검색/목록.
    - Rd04_Del_Flag='E'라도 조회에는 포함
    - only_use=True이면 Rd04_Use_Gu='0'
    """
    T040, C040 = _get_table_and_cols()
    from_join, extra = _build_from_join()

    try:
        top = int(top)
    except (TypeError, ValueError):
        top = 2000
    if top < 0:
        top = 2000
    keyword = (keyword or "").strip()
    with_count = bool(with_count)
    order_numeric = bool(order_numeric)
    physic_cd = (physic_cd or "").strip()
    insu_cd = (insu_cd or "").strip()
    barcode = (barcode or "").strip()
    ven_nm_kw = (ven_nm_kw or "").strip()
    order_vendor_nm_kw = (order_vendor_nm_kw or "").strip()
    maker_manager_nm_kw = (maker_manager_nm_kw or "").strip()
    order_vendor_manager_nm_kw = (order_vendor_manager_nm_kw or "").strip()
    group_name_kw = (group_name_kw or "").strip()
    di_name_kw = (di_name_kw or "").strip()
    product_di_semantic_group = (product_di_semantic_group or "").strip()
    product_prescription_semantic = (product_prescription_semantic or "").strip()

    physic_gu_name_kw = (physic_gu_name_kw or "").strip()
    add_user_nm_kw = (add_user_nm_kw or "").strip()
    add_date_from = (add_date_from or "").strip()
    add_date_to = (add_date_to or "").strip()
    mod_user_nm_kw = (mod_user_nm_kw or "").strip()
    mod_date_from = (mod_date_from or "").strip()
    mod_date_to = (mod_date_to or "").strip()

    unit_price_kw = (unit_price_kw or "").strip()
    final_price_date_kw = (final_price_date_kw or "").strip()

    where = ["1=1"]
    params: list[Any] = []

    col_physic_cd = _al(C040, "physic_cd", "Rd04_Physic_Cd")
    col_product_di = _al(C040, "di", "Rd04_Physic_Di")
    col_insu_cd = _al(C040, "insu_cd", "Rd04_Insu_Cd")
    col_nm = _al(C040, "physic_nm", "Rd04_Physic_Nm")
    
    col_use = _al(C040, "use_gu", "Rd04_Use_Gu")
    col_add_date = _al(C040, "add_date", "Rd04_Add_Date")
    col_mod_date = _al(C040, "mod_date", "Rd04_Mod_Date")

    col_bar1 = _al(C040, "bar1", "Rd04_Bar_Code1")
    col_bar2 = _al(C040, "bar2", "Rd04_Bar_Code2")
    col_bar3 = _al(C040, "bar3", "Rd04_Bar_Code3")
    col_bar4 = _al(C040, "bar4", "Rd04_Bar_Code4")
    col_bar5 = _al(C040, "bar5", "Rd04_Bar_Code5")

    col_acc_unit = _al(C040, "acc_unit", "Rd04_Acc_Unit")
    col_insu_date = _al(C040, "insu_date", "Rd04_Insu_Date")
    col_insu_price = _al(C040, "insu_price", "Rd04_Insu_Price")
    col_before_insu_date = _al(C040, "before_insu_date", "Rd04_Before_Insu_Date")
    col_before_insu_price = _al(C040, "before_insu_price", "Rd04_Before_Insu_Price")
    col_physic_gu = _al(C040, "physic_gu", "Rd04_Physic_Gu")

    norm_insu_date_expr = f"ISNULL(NULLIF(LTRIM(RTRIM(a.{col_insu_date})), ''), '00000000')"
    norm_before_insu_date_expr = f"ISNULL(NULLIF(LTRIM(RTRIM(a.{col_before_insu_date})), ''), '00000000')"
    insu_unit_price_expr = f"ISNULL(a.{col_insu_price}, 0) * ISNULL(a.{col_acc_unit}, 0)"
    before_insu_unit_price_expr = f"ISNULL(a.{col_before_insu_price}, 0) * ISNULL(a.{col_acc_unit}, 0)"

    calc_apply = f"""
CROSS APPLY (
    SELECT
        {norm_insu_date_expr} AS norm_insu_date,
        {norm_before_insu_date_expr} AS norm_before_insu_date,
        {insu_unit_price_expr} AS insu_unit_price,
        {before_insu_unit_price_expr} AS before_insu_unit_price,
        CASE
            WHEN {norm_insu_date_expr} >= {norm_before_insu_date_expr}
            THEN {norm_insu_date_expr}
            ELSE {norm_before_insu_date_expr}
        END AS final_price_date,
        CASE
            WHEN {norm_insu_date_expr} >= {norm_before_insu_date_expr}
            THEN {insu_unit_price_expr}
            ELSE {before_insu_unit_price_expr}
        END AS unit_price
) calc
""".strip()

    from_join_calc = f"{from_join}\n{calc_apply}"

    append_product_master_filter_clauses(
        where,
        params,
        {
            "physic_cd": physic_cd,
            "maker_cd": maker_cd,
            "product_keyword": keyword,
            "insu_cd": insu_cd,
            "barcode": barcode,
            "maker_nm": ven_nm_kw,
            "order_nm": order_vendor_nm_kw,
            "maker_manager_nm": maker_manager_nm_kw,
            "order_vendor_manager_nm": order_vendor_manager_nm_kw,
            "product_group_nm": group_name_kw,
            "product_di_nm": di_name_kw,
            "product_di_semantic_group": product_di_semantic_group,
            "product_prescription_semantic": product_prescription_semantic,
            "product_class_nm": physic_gu_name_kw,
            "product_add_user_nm": add_user_nm_kw,
            "product_add_date_from": add_date_from,
            "product_add_date_to": add_date_to,
            "product_mod_user_nm": mod_user_nm_kw,
            "product_mod_date_from": mod_date_from,
            "product_mod_date_to": mod_date_to,
            "product_unit_price": unit_price_kw,
            "product_final_price_date": final_price_date_kw,
            "product_only_use": only_use,
        },
        expressions={
            "use_gu": f"a.{col_use}",
            "maker_cd": f"a.{_al(C040, 'ven_cd', 'Rd04_Ven_Cd')}",
            "physic_cd": f"a.{col_physic_cd}",
            "insu_cd": f"a.{col_insu_cd}",
            "barcodes": tuple(
                f"a.{column}" for column in (col_bar1, col_bar2, col_bar3, col_bar4, col_bar5)
            ),
            "maker_nm": extra["ven_nm"],
            "order_vendor_nm": extra["order_vendor_nm"],
            "maker_manager_nm": extra["maker_manager_nm"],
            "order_vendor_manager_nm": extra["order_vendor_manager_nm"],
            "product_group_nm": extra["group_name"],
            "product_di_nm": extra["di_name"],
            "product_di_cd": f"a.{col_product_di}",
            "product_class_nm": extra["physic_gu_name"],
            "product_add_user_nm": extra["add_user_nm"],
            "product_add_date": f"a.{col_add_date}",
            "product_mod_user_nm": extra["mod_user_nm"],
            "product_mod_date": f"a.{col_mod_date}",
            "product_unit_price": "calc.unit_price",
            "product_final_price_date": "calc.final_price_date",
            "keyword": (f"a.{col_nm}", f"a.{col_physic_cd}", f"a.{col_insu_cd}"),
        },
    )

    where_sql = "WHERE " + " AND ".join(where)

    order_expr = _sql_safe_int(extra["order_key"]) if order_numeric else extra["order_key"]

    top_clause = f"TOP {top}" if top > 0 else ""
    select_sql = f"""
SELECT {top_clause}
    a.*,
    {extra['ven_nm']} AS ven_nm,
    LTRIM(RTRIM(ISNULL({extra['maker_manager_nm']}, ''))) AS maker_manager_nm,
    ISNULL({extra['order_vendor_nm']}, '') AS order_vendor_nm,
    LTRIM(RTRIM(ISNULL({extra['order_vendor_manager_nm']}, ''))) AS order_vendor_manager_nm,
    {extra['group_name']} AS group_name,
    {extra['di_name']} AS di_name,
    {extra['flag_name']} AS flag_name,
    {extra['cons_name']} AS cons_name,
    {extra['physic_gu_name']} AS physic_gu_name,
    {extra['add_user_nm']} AS add_user_nm,
    {extra['mod_user_nm']} AS mod_user_nm,
    std.Rd046_Standard_Nm AS [표준코드제품명],
    std.Rd046_Standard_Cd AS [표준코드],
    std.Rd046_Standard_Cd_Mod_Date AS [표준코드수정일시],
    std.Rd046_Main_Standard_Cd AS [대표코드],
    std.Rd046_Main_Standard_Cd_Mod_Date AS [대표코드수정일시],
    std.Rd046_Insu_Cd AS [Rddbc046 보험코드],
    std.Rd046_Insu_Cd_Mod_Date AS [보험코드수정일시],
    std.Rd046_Web_Stock_Flag AS [WEB 재고사용여부],
    std.Rd046_Insu_Price_Reason AS [보험수가변경사유],
    std.Rd046_Insu_Cd_Reason AS [보험코드변경사유],
    std.Rd046_Add_Cd AS [Rddbc046 등록자코드],
    std.Rd046_Add_Date AS [Rddbc046 등록일자],
    std.Rd046_Mod_Cd AS [Rddbc046 수정자코드],
    std.Rd046_Mod_Date AS [Rddbc046 수정일자],
    std.Rd046_Mod_Gu AS [표준코드정리사용여부],
    std.Rd046_Notice_Unit AS [신고계산단위],
    std.Rd046_Notice_Acc_Unit AS [신고환산단위],
    std.Rd046_Notice_Acc_Gu AS [신고환산단위사용구분],

    a.{col_acc_unit} AS [계산단위],
    calc.norm_insu_date AS [보험수가변경일자],
    a.{col_insu_price} AS [보험가격],
    calc.insu_unit_price AS [보험단가],
    calc.norm_before_insu_date AS [이전보험수가변경일자],
    a.{col_before_insu_price} AS [이전보험가격],
    calc.before_insu_unit_price AS [이전보험단가],
    calc.final_price_date AS [최종단가변경일자],
    calc.unit_price AS [단가],
    a.{col_physic_gu} AS [특수관리제품코드],
    {extra['physic_gu_name']} AS [특수관리제품]
{from_join_calc}
{where_sql}
ORDER BY {order_expr}
""".strip()

    total_count = 0

    if with_count:
        count_sql = f"""
SELECT COUNT(1) AS cnt
{from_join_calc}
{where_sql}
""".strip()

        _log_sql(count_sql, params, tag="[rddbc040] search_goods_full.count")
        df_cnt = read_df(count_sql, _norm_params(params))
        total_count = int(df_cnt.iloc[0]["cnt"]) if df_cnt is not None and not df_cnt.empty else 0

    t0 = time.perf_counter()
    _log_sql(select_sql, params, tag="[rddbc040] search_goods_full.select")
    df = read_df(select_sql, _norm_params(params))
    ms = int((time.perf_counter() - t0) * 1000)

    if not with_count:
        total_count = 0 if df is None else int(len(df))

    try:
        df.attrs["row_count_total"] = int(total_count)
        df.attrs["column_count"] = int(len(df.columns)) if df is not None else 0
        df.attrs["basis"] = "DB"
    except Exception:
        pass

    log.info(
        "[svc.rddbc040] action=search_goods_full rows=%s total=%s %s ms",
        (0 if df is None else len(df)),
        total_count,
        ms,
    )

    return df if df is not None else pd.DataFrame()

# 상세조회: 제품코드(상품) 하나에 대한 상세정보 조회. 검색조건은 제품코드(physic_cd) 단일값으로만 허용.
@_cache_data(ttl=60, show_spinner=False)
def get_goods_detail_full(*, physic_cd: str) -> pd.DataFrame:
    physic_cd = (physic_cd or "").strip()
    if not physic_cd:
        return pd.DataFrame()

    T040, C040 = _get_table_and_cols()
    from_join, extra = _build_from_join()

    col_physic_cd = _al(C040, "physic_cd", "Rd04_Physic_Cd")
    col_acc_unit = _al(C040, "acc_unit", "Rd04_Acc_Unit")
    col_insu_date = _al(C040, "insu_date", "Rd04_Insu_Date")
    col_insu_price = _al(C040, "insu_price", "Rd04_Insu_Price")
    col_before_insu_date = _al(C040, "before_insu_date", "Rd04_Before_Insu_Date")
    col_before_insu_price = _al(C040, "before_insu_price", "Rd04_Before_Insu_Price")
    col_physic_gu = _al(C040, "physic_gu", "Rd04_Physic_Gu")

    norm_insu_date_expr = f"ISNULL(NULLIF(LTRIM(RTRIM(a.{col_insu_date})), ''), '00000000')"
    norm_before_insu_date_expr = f"ISNULL(NULLIF(LTRIM(RTRIM(a.{col_before_insu_date})), ''), '00000000')"

    expr_final_price_date = f"""
CASE
    WHEN {norm_insu_date_expr} >= {norm_before_insu_date_expr}
    THEN {norm_insu_date_expr}
    ELSE {norm_before_insu_date_expr}
END
""".strip()

    expr_unit_price = f"""
CASE
    WHEN {norm_insu_date_expr} >= {norm_before_insu_date_expr}
    THEN ISNULL(a.{col_insu_price}, 0) * ISNULL(a.{col_acc_unit}, 0)
    ELSE ISNULL(a.{col_before_insu_price}, 0) * ISNULL(a.{col_acc_unit}, 0)
END
""".strip()

    sql = f"""
SELECT TOP 1
    a.*,
    {extra['ven_nm']} AS ven_nm,
    LTRIM(RTRIM(ISNULL({extra['maker_manager_nm']}, ''))) AS maker_manager_nm,
    ISNULL({extra['order_vendor_nm']}, '') AS order_vendor_nm,
    LTRIM(RTRIM(ISNULL({extra['order_vendor_manager_nm']}, ''))) AS order_vendor_manager_nm,
    {extra['group_name']} AS group_name,
    {extra['di_name']} AS di_name,
    {extra['flag_name']} AS flag_name,
    {extra['cons_name']} AS cons_name,
    {extra['physic_gu_name']} AS physic_gu_name,
    {extra['add_user_nm']} AS add_user_nm,
    {extra['mod_user_nm']} AS mod_user_nm,
    std.Rd046_Standard_Nm AS [표준코드제품명],
    std.Rd046_Standard_Cd AS [표준코드],
    std.Rd046_Standard_Cd_Mod_Date AS [표준코드수정일시],
    std.Rd046_Main_Standard_Cd AS [대표코드],
    std.Rd046_Main_Standard_Cd_Mod_Date AS [대표코드수정일시],
    std.Rd046_Insu_Cd AS [Rddbc046 보험코드],
    std.Rd046_Insu_Cd_Mod_Date AS [보험코드수정일시],
    std.Rd046_Web_Stock_Flag AS [WEB 재고사용여부],
    std.Rd046_Insu_Price_Reason AS [보험수가변경사유],
    std.Rd046_Insu_Cd_Reason AS [보험코드변경사유],
    std.Rd046_Add_Cd AS [Rddbc046 등록자코드],
    std.Rd046_Add_Date AS [Rddbc046 등록일자],
    std.Rd046_Mod_Cd AS [Rddbc046 수정자코드],
    std.Rd046_Mod_Date AS [Rddbc046 수정일자],
    std.Rd046_Mod_Gu AS [표준코드정리사용여부],
    std.Rd046_Notice_Unit AS [신고계산단위],
    std.Rd046_Notice_Acc_Unit AS [신고환산단위],
    std.Rd046_Notice_Acc_Gu AS [신고환산단위사용구분],

    a.{col_acc_unit} AS [계산단위],
    a.{col_insu_date} AS [보험수가변경일자],
    a.{col_insu_price} AS [보험가격],
    ISNULL(a.{col_insu_price}, 0) * ISNULL(a.{col_acc_unit}, 0) AS [보험단가],
    a.{col_before_insu_date} AS [이전보험수가변경일자],
    a.{col_before_insu_price} AS [이전보험가격],
    ISNULL(a.{col_before_insu_price}, 0) * ISNULL(a.{col_acc_unit}, 0) AS [이전보험단가],
    {expr_final_price_date} AS [최종단가변경일자],
    {expr_unit_price} AS [단가],
    a.{col_physic_gu} AS [특수관리제품코드],
    {extra['physic_gu_name']} AS [특수관리제품]
{from_join}
WHERE a.{col_physic_cd} = ?
""".strip()

    t0 = time.perf_counter()
    _log_sql(sql, (physic_cd,), tag="[rddbc040] get_goods_detail_full")
    df = read_df(sql, (physic_cd,))
    ms = int((time.perf_counter() - t0) * 1000)

    log.info("[svc.rddbc040] action=get_goods_detail_full physic_cd=%s rows=%s %s ms",
             physic_cd, (0 if df is None else len(df)), ms)
    return df if df is not None else pd.DataFrame()
