"""Temporary Dashboard product supplier-scope contract.

The ERP vendor and user codes are fixed-width business strings.  This module
therefore deliberately rejects non-string codes instead of guessing a padded
value, and makes the mutually-exclusive scope explicit before SQL is built.
"""

from __future__ import annotations

import re
from typing import Any, Mapping

import pandas as pd

from app.db.mssql_client import query_to_df
from app.services.product_master_filter_contract import extract_manufacturer_code


SCOPE_ALL = "all"
SCOPE_MANUFACTURER = "manufacturer"
SCOPE_ORDER_VENDOR = "order_vendor"
SCOPE_MODES = {SCOPE_ALL, SCOPE_MANUFACTURER, SCOPE_ORDER_VENDOR}

# Membership is independent of the vendor's accounting role. A semi-join
# prevents multiple products from consuming multiple candidate slots.
_MAKER_LINK = "EXISTS (SELECT 1 FROM dbo.Rddbc040 AS P WHERE P.Rd04_Ven_Cd = V.Rd03_Ven_Cd)"
_VENDOR_CODE = "LTRIM(RTRIM(V.Rd03_Ven_Cd))"
_VENDOR_NAME = "LTRIM(RTRIM(V.Rd03_Ven_Nm))"
_NAMED_VENDOR = f"{_VENDOR_CODE} <> '' AND {_VENDOR_NAME} <> ''"
PURCHASE_VENDOR_CODE_EXCLUSIVE_MAX = "50000"


def _codes(value: Any) -> list[str]:
    values = value if isinstance(value, (list, tuple, set)) else [value]
    seen: set[str] = set()
    result: list[str] = []
    for item in values:
        if not isinstance(item, str):
            continue
        code = item.strip()
        if code and code not in seen:
            seen.add(code)
            result.append(code)
    return result


def lookup_manufacturer_candidates(
    keyword: str, *, limit: int, exact_first: bool = False
) -> list[tuple[str, str]]:
    """Name search for the existing IO pickers, retaining their sort and limit."""
    text = str(keyword or "").strip()
    if not text:
        return []
    code = extract_manufacturer_code(text, value_only=True)
    from app.services.erp_table_query_service import filter_predicate
    bindings = []
    condition = filter_predicate(_VENDOR_CODE if code else _VENDOR_NAME, code or text, bindings, codes=bool(code))
    priority = f"CASE WHEN {_VENDOR_NAME} = ? THEN 0 ELSE 1 END," if exact_first and not code else ""
    sql = f"""
        SELECT TOP (?) {_VENDOR_CODE} AS ven_cd, {_VENDOR_NAME} AS ven_nm
        FROM dbo.Rddbc030 AS V
        WHERE {_NAMED_VENDOR} AND {condition} AND {_MAKER_LINK}
        ORDER BY {priority} {_VENDOR_NAME}, {_VENDOR_CODE}
    """
    params = (limit, *bindings) + ((text,) if priority else ())
    df = query_to_df(sql, params)
    if df is None or df.empty:
        return []
    return list(df[["ven_cd", "ven_nm"]].itertuples(index=False, name=None))


def is_purchase_vendor_code(value: Any) -> bool:
    """Return whether a vendor code belongs to the established purchase range."""
    if not isinstance(value, str):
        return False
    code = value.strip()
    return len(code) == 5 and code.isascii() and code.isdigit() and code < PURCHASE_VENDOR_CODE_EXCLUSIVE_MAX


def resolve_common_vendor_candidates(search_text: Any) -> list[dict[str, str]]:
    """Run the active vendor-master LIKE lookup once and retain its role data."""
    text = " ".join(str(search_text or "").split())
    if not text or text == "전체":
        return []

    from app.services.rddbc030_service import _vendor_identity_filters

    # Keep non-matches for NLQ role-mismatch diagnostics, but do not let
    # them displace linked manufacturers before the existing TOP limit.
    filters, params = _vendor_identity_filters(scope="", ven_cd="", ven_nm_kw=text, only_active=True)
    sql = f"""
        SELECT TOP (200) {_VENDOR_CODE} AS Rd03_Ven_Cd, {_VENDOR_NAME} AS Rd03_Ven_Nm,
               CASE WHEN {_MAKER_LINK} THEN 1 ELSE 0 END AS is_manufacturer
        FROM dbo.Rddbc030 AS V
        WHERE {_NAMED_VENDOR} AND {" AND ".join(filters)}
        ORDER BY is_manufacturer DESC, V.Rd03_Ven_Cd
    """
    df = query_to_df(sql, tuple(params))
    if not isinstance(df, pd.DataFrame) or df.empty:
        return []

    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    for _, row in df.iterrows():
        code = str(row.get("Rd03_Ven_Cd") or "").strip()
        name = str(row.get("Rd03_Ven_Nm") or "").strip()
        if not code or not name or code in seen:
            continue
        seen.add(code)
        if row["is_manufacturer"] == 1:
            role = "manufacturer"
        elif is_purchase_vendor_code(code):
            role = "purchase_vendor"
        else:
            role = "vendor"
        rows.append(
            {
                "entity_code": code,
                "canonical_name": name,
                "entity_role": role,
                "role_source": "rddbc040_ven_cd" if role == "manufacturer" else "rddbc030_vendor_code_scope",
            }
        )
    return rows


def normalize_product_supplier_scope(params: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return one supplier group only; legacy manufacturer aliases are input-only."""
    source = dict(params or {})
    raw_mode = str(source.get("product_supplier_scope_mode") or "").strip()
    legacy_all = raw_mode == SCOPE_ALL
    # "all" is a legacy input-only value. New Dashboard requests always use
    # a concrete supplier family with empty details to mean all products.
    if raw_mode not in {SCOPE_MANUFACTURER, SCOPE_ORDER_VENDOR}:
        raw_mode = SCOPE_MANUFACTURER
    manufacturer_codes = [] if legacy_all else _codes(source.get("manufacturer_codes"))
    if not manufacturer_codes and raw_mode == SCOPE_MANUFACTURER and not legacy_all:
        manufacturer_codes = _codes(source.get("manufacturer_test_codes") or source.get("dashboard_manufacturer_codes"))
    result = {
        "product_supplier_scope_mode": raw_mode,
        "manufacturer_codes": manufacturer_codes if raw_mode == SCOPE_MANUFACTURER else [],
        "manufacturer_manager_codes": _codes(source.get("manufacturer_manager_codes")) if raw_mode == SCOPE_MANUFACTURER and not legacy_all else [],
        "order_vendor_codes": _codes(source.get("order_vendor_codes")) if raw_mode == SCOPE_ORDER_VENDOR else [],
        "purchase_manager_codes": _codes(source.get("purchase_manager_codes")) if raw_mode == SCOPE_ORDER_VENDOR else [],
    }
    result["inactive_scope_cleared"] = any(
        _codes(source.get(key))
        for key in (
            ("order_vendor_codes", "purchase_manager_codes") if raw_mode == SCOPE_MANUFACTURER else
            ("manufacturer_codes", "manufacturer_manager_codes", "manufacturer_test_codes", "dashboard_manufacturer_codes")
        )
    )
    return result


def supplier_scope_filter_active(params: Mapping[str, Any] | None) -> bool:
    """Return whether a supplier condition, not merely its mode, narrows products."""
    scope = normalize_product_supplier_scope(params)
    if scope["product_supplier_scope_mode"] == SCOPE_MANUFACTURER:
        return bool(scope["manufacturer_codes"] or scope["manufacturer_manager_codes"])
    return bool(scope["order_vendor_codes"] or scope["purchase_manager_codes"])


def apply_product_supplier_scope(params: Mapping[str, Any] | None) -> dict[str, Any]:
    """Copy and normalize scope, retaining the legacy SQL alias only as an adapter."""
    out = dict(params or {})
    scope = normalize_product_supplier_scope(out)
    out.update(scope)
    out["dashboard_manufacturer_codes"] = list(scope["manufacturer_codes"]) if scope["product_supplier_scope_mode"] == SCOPE_MANUFACTURER else []
    return out


def supplier_scope_fingerprint(params: Mapping[str, Any] | None) -> tuple[Any, ...]:
    scope = normalize_product_supplier_scope(params)
    return (
        scope["product_supplier_scope_mode"],
        tuple(sorted(scope["manufacturer_codes"])),
        tuple(sorted(scope["manufacturer_manager_codes"])),
        tuple(sorted(scope["order_vendor_codes"])),
        tuple(sorted(scope["purchase_manager_codes"])),
    )


def build_product_supplier_scope_sql(
    params: Mapping[str, Any] | None,
    binds: dict[str, Any],
    *,
    product_code_sql: str,
    bind_prefix: str,
) -> str:
    """Build one product-master EXISTS predicate for the active scope only."""
    scope = normalize_product_supplier_scope(params)
    mode = scope["product_supplier_scope_mode"]
    if mode == SCOPE_MANUFACTURER:
        product_column, codes, managers = "Rd04_Ven_Cd", scope["manufacturer_codes"], scope["manufacturer_manager_codes"]
    else:
        product_column, codes, managers = "Rd04_Orven_Cd", scope["order_vendor_codes"], scope["purchase_manager_codes"]
    product_alias = "SupplierProduct"
    vendor_alias = "SupplierVendor"
    conditions = [f"{product_alias}.Rd04_Physic_Cd = {product_code_sql}"]
    if codes:
        names = []
        for index, code in enumerate(codes):
            key = f"{bind_prefix}_vendor_{index}"
            binds[key] = code
            names.append(f"%({key})s")
        conditions.append(f"{product_alias}.{product_column} IN ({', '.join(names)})")
    if managers:
        names = []
        for index, code in enumerate(managers):
            key = f"{bind_prefix}_manager_{index}"
            binds[key] = code
            names.append(f"%({key})s")
        conditions.append(f"{vendor_alias}.Rd03_Sales_Man IN ({', '.join(names)})")
    if len(conditions) == 1:
        return ""
    return (
        f"EXISTS (SELECT 1 FROM dbo.Rddbc040 AS {product_alias} WITH (NOLOCK) "
        f"LEFT JOIN dbo.Rddbc030 AS {vendor_alias} WITH (NOLOCK) ON {product_alias}.{product_column} = {vendor_alias}.Rd03_Ven_Cd "
        "WHERE " + " AND ".join(conditions) + ")"
    )


def resolve_supplier_vendor_codes(search_text: Any, *, mode: str, all_name_matches=True) -> list[dict[str, str]]:
    """Resolve confirmed codes exactly and names against the whole role-specific catalog."""
    from app.services.erp_table_query_service import literal_name_pattern, split_filter_values
    codes = _codes(search_text) if isinstance(search_text, (list, tuple)) else []
    text = str(search_text or "").strip() if all_name_matches else " ".join(str(search_text or "").split())
    if not text or text == "전체" or mode not in {SCOPE_MANUFACTURER, SCOPE_ORDER_VENDOR}:
        return []
    if isinstance(search_text, (list, tuple)) and not codes:
        return []
    maker_code = extract_manufacturer_code(text, value_only=True)
    if maker_code:
        codes = split_filter_values(maker_code, codes=True)
    elif not codes and re.match(r"^(?:코드\s*[:=]?\s*|\d+\s*[,+])", text):
        return []
    if not codes and text.isdigit() and not maker_code:
        return []
    if mode == SCOPE_MANUFACTURER:
        code_sql = _VENDOR_CODE
        base = (
            f"SELECT {_VENDOR_CODE} AS vendor_code, {_VENDOR_NAME} AS vendor_name "
            f"FROM dbo.Rddbc030 AS V WHERE {_NAMED_VENDOR} AND {_MAKER_LINK} "
        )
    else:
        code_sql = "LTRIM(RTRIM(P.Rd04_Orven_Cd))"
        base = (
            f"SELECT DISTINCT {code_sql} AS vendor_code, "
            f"COALESCE(NULLIF({_VENDOR_NAME}, ''), {code_sql}) AS vendor_name "
            "FROM dbo.Rddbc040 AS P WITH (NOLOCK) LEFT JOIN dbo.Rddbc030 AS V WITH (NOLOCK) "
            f"ON P.Rd04_Orven_Cd = V.Rd03_Ven_Cd WHERE {code_sql} <> '' "
        )
    if codes:
        if len(codes) > 2090:
            raise ValueError("거래처 코드 수를 줄여 주세요.")
        marks = ",".join("?" for _ in codes)
        operator = "= ?" if len(codes) == 1 else f"IN ({marks})"
        df = query_to_df(base + f"AND {code_sql} {operator} ORDER BY vendor_name, vendor_code", tuple(codes))
    elif all_name_matches:
        df = query_to_df(base + f"AND {_VENDOR_NAME} LIKE ? ORDER BY vendor_name, vendor_code", (literal_name_pattern(text),))
    else:
        df = query_to_df(base + f"AND {code_sql} = ? ORDER BY vendor_name, vendor_code", (text,))
    if (codes or all_name_matches) and (not isinstance(df, pd.DataFrame) or df.empty):
        return []
    if not isinstance(df, pd.DataFrame) or df.empty:
        df = query_to_df(
            base + f"AND {_VENDOR_NAME} = ? ORDER BY vendor_name, vendor_code", (text,)
        )
    if not isinstance(df, pd.DataFrame) or df.empty:
        df = query_to_df(base + f"AND {_VENDOR_NAME} LIKE ? ORDER BY vendor_name, vendor_code", (f"%{text}%",))
    if not isinstance(df, pd.DataFrame):
        return []
    rows: list[dict[str, str]] = []
    for _, row in df.iterrows():
        code = str(row.get("vendor_code") or "").strip()
        if code:
            rows.append({"code": code, "name": str(row.get("vendor_name") or "").strip()})
    if codes and set(codes) != {row["code"] for row in rows}:
        return []
    return rows


def load_supplier_manager_options(*, mode: str, vendor_codes: Any = None) -> list[dict[str, str]]:
    """Load only managers attached to actual product supplier links."""
    if mode not in {SCOPE_MANUFACTURER, SCOPE_ORDER_VENDOR}:
        return []
    product_column = "Rd04_Ven_Cd" if mode == SCOPE_MANUFACTURER else "Rd04_Orven_Cd"
    bind_values: tuple[str, ...] = ()
    predicate = ""
    codes = _codes(vendor_codes)
    if codes:
        predicate = f" AND P.{product_column} IN ({', '.join('?' for _ in codes)})"
        bind_values = tuple(codes)
    sql = (
        "SELECT ManagerRows.user_code, ManagerRows.user_name FROM ("
        "SELECT DISTINCT LTRIM(RTRIM(V.Rd03_Sales_Man)) AS user_code, "
        "COALESCE(NULLIF(LTRIM(RTRIM(U.Rd06_User_Nm)), ''), LTRIM(RTRIM(V.Rd03_Sales_Man))) AS user_name "
        "FROM dbo.Rddbc040 AS P WITH (NOLOCK) INNER JOIN dbo.Rddbc030 AS V WITH (NOLOCK) "
        f"ON P.{product_column} = V.Rd03_Ven_Cd LEFT JOIN dbo.Rddbc060 AS U WITH (NOLOCK) "
        "ON V.Rd03_Sales_Man = U.Rd06_User_Cd WHERE LTRIM(RTRIM(V.Rd03_Sales_Man)) <> ''"
        + predicate + ") AS ManagerRows ORDER BY ManagerRows.user_name, ManagerRows.user_code"
    )
    df = query_to_df(sql, bind_values)
    if not isinstance(df, pd.DataFrame):
        return []
    return [{"code": str(row.get("user_code") or "").strip(), "name": str(row.get("user_name") or "").strip()} for _, row in df.iterrows() if str(row.get("user_code") or "").strip()]


def load_dashboard_staff_options() -> dict[str, list[dict[str, str]]]:
    """Load both Dashboard staff roles in one option-query round trip."""
    sql = """
    SELECT StaffRows.staff_role, StaffRows.user_code, StaffRows.user_name
    FROM (
        SELECT DISTINCT 'pharma' AS staff_role,
            LTRIM(RTRIM(V.Rd03_Sales_Man)) AS user_code,
            COALESCE(NULLIF(LTRIM(RTRIM(U.Rd06_User_Nm)), ''), LTRIM(RTRIM(V.Rd03_Sales_Man))) AS user_name
        FROM dbo.Rddbc040 AS P WITH (NOLOCK)
        INNER JOIN dbo.Rddbc030 AS V WITH (NOLOCK) ON P.Rd04_Ven_Cd = V.Rd03_Ven_Cd
        LEFT JOIN dbo.Rddbc060 AS U WITH (NOLOCK) ON V.Rd03_Sales_Man = U.Rd06_User_Cd
        WHERE LTRIM(RTRIM(V.Rd03_Sales_Man)) <> ''
        UNION
        SELECT DISTINCT 'order' AS staff_role,
            LTRIM(RTRIM(V.Rd03_Sales_Man)) AS user_code,
            COALESCE(NULLIF(LTRIM(RTRIM(U.Rd06_User_Nm)), ''), LTRIM(RTRIM(V.Rd03_Sales_Man))) AS user_name
        FROM dbo.Rddbc040 AS P WITH (NOLOCK)
        INNER JOIN dbo.Rddbc030 AS V WITH (NOLOCK) ON P.Rd04_Orven_Cd = V.Rd03_Ven_Cd
        LEFT JOIN dbo.Rddbc060 AS U WITH (NOLOCK) ON V.Rd03_Sales_Man = U.Rd06_User_Cd
        WHERE LTRIM(RTRIM(V.Rd03_Sales_Man)) <> ''
    ) AS StaffRows
    ORDER BY StaffRows.staff_role, StaffRows.user_name, StaffRows.user_code
    """
    df = query_to_df(sql, ())
    result = {"order": [], "pharma": []}
    if not isinstance(df, pd.DataFrame):
        return result
    seen: dict[str, set[str]] = {"order": set(), "pharma": set()}
    for _, row in df.iterrows():
        role = str(row.get("staff_role") or "").strip()
        code = str(row.get("user_code") or "").strip()
        if role not in result or not code or code in seen[role]:
            continue
        seen[role].add(code)
        result[role].append({"code": code, "name": str(row.get("user_name") or "").strip() or code})
    return result


def supplier_scope_summary(params: Mapping[str, Any] | None, *, vendor_rows: Any = None, manager_rows: Any = None) -> dict[str, str]:
    scope = normalize_product_supplier_scope(params)
    mode = scope["product_supplier_scope_mode"]
    label = {SCOPE_ALL: "전체", SCOPE_MANUFACTURER: "제약사", SCOPE_ORDER_VENDOR: "발주처"}[mode]
    vendor_label = "전체" if not (scope["manufacturer_codes"] or scope["order_vendor_codes"]) else f"{len(scope['manufacturer_codes'] or scope['order_vendor_codes'])}개사"
    manager_label = "전체" if not (scope["manufacturer_manager_codes"] or scope["purchase_manager_codes"]) else f"{len(scope['manufacturer_manager_codes'] or scope['purchase_manager_codes'])}명"
    return {"mode_label": label, "vendor_label": vendor_label, "manager_label": manager_label}
