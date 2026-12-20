"""Rddbc070 contract-price history and effective-date lookup."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import logging
import re
import time
from typing import Any, Optional

import pandas as pd

from app.services.erp_table_query_service import (
    execute_bound_select,
    registered_query_limits,
)
from app.services.product_master_filter_contract import (
    append_product_master_filter_clauses,
    build_product_master_enrichment_sql,
    classify_product_di_business_semantic,
    normalize_product_master_filters,
)


TABLE = "rddbc070"
HISTORY_ACTION = "계약단가 이력 조회"
CURRENT_ACTION = "최종 계약단가 조회"
log = logging.getLogger("ssai.sims.rddbc070")


# SQL Server accepts at most 2,100 bound parameters.  R070 deliberately uses
# only the existing safety margin as its early-IN performance window: actual
# company-8 evidence showed that an 893-code IN was slower than the one-query
# compact authority, while a three-code lookup remained beneficial.
SQL_SERVER_PARAMETER_LIMIT = 2100
SQL_PARAMETER_SAFETY_MARGIN = 32
R070_EARLY_PRODUCT_SCOPE_MAX = SQL_PARAMETER_SAFETY_MARGIN


_PRICE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("실입고단가", "실입고단가"),
    ("장부입고단가", "장부입고단가"),
    ("otc 입고단가", "otc 입고단가"),
    ("실줄고단가", "실줄고단가"),
    ("장부출고단가", "장부출고단가"),
    ("otc 출고단가", "otc 출고단가"),
)

_RESULT_COLUMN_ORDER: tuple[str, ...] = (
    "조회순번",
    "단가적용거래처", "단가적용처명",
    "제품코드", "제품명", "제약사", "제품그룹", "제품구분코드", "제품구분", "제품분류",
    "계약시작일자",
    "실입고단가", "장부입고단가", "otc 입고단가",
    "실줄고단가", "장부출고단가", "otc 출고단가",
    "보험단가", "계약여부", "계약상태", "종료단가",
)

_GARBAGE_CANDIDATE_SQL: tuple[str, ...] = (
    "LTRIM(RTRIM(C.Rd07_Cost_Apply_Cd)) <> ''",
    "LTRIM(RTRIM(C.Rd07_Start_Date)) <> '00000000'",
    "NOT ("
    "C.Rd07_In_Amt = 0 AND C.Rd07_In_Ramt = 0 AND C.Rd07_In_Oamt = 0 "
    "AND C.Rd07_Out_Amt = 0 AND C.Rd07_Out_Ramt = 0 AND C.Rd07_Out_Oamt = 0"
    ")",
)

_CONTRACT_PRICE_COLUMN = {
    ("inbound", "real"): "실입고단가",
    ("inbound", "book"): "장부입고단가",
    ("inbound", "otc"): "otc 입고단가",
    ("outbound", "real"): "실줄고단가",
    ("outbound", "book"): "장부출고단가",
    ("outbound", "otc"): "otc 출고단가",
}

_ORDER_CONTRACT_PRICE_COLUMNS = (
    "단가적용거래처", "제품코드", "계약시작일자",
    *(column for column, _label in _PRICE_COLUMNS),
)


@dataclass(frozen=True)
class ContractPriceLookupKey:
    cost_apply_cd: str
    physic_cd: str
    transaction_date: str


def _first_value(row: Any, names: tuple[str, ...]) -> Any:
    for name in names:
        if isinstance(row, dict) and name in row:
            return row.get(name)
        try:
            if name in row:
                return row.get(name)
        except (TypeError, AttributeError):
            continue
    return None


def _transaction_lookup_key(row: Any, *, direction: str) -> ContractPriceLookupKey:
    if direction == "inbound":
        cost_names = ("Rd11_Cost_Apply_Cd", "단가적용처코드", "단가적용코드")
        product_names = ("Rd11_Physic_Cd", "제품코드")
        date_names = ("Rd11_In_YyMmDd", "매입일자", "입고일자")
    elif direction == "outbound":
        cost_names = ("Rd12_Cost_Apply_Cd", "단가적용처코드", "단가적용코드")
        product_names = ("Rd12_Physic_Cd", "제품코드")
        date_names = ("Rd12_Out_YyMmDd", "매출일자", "출고일자")
    else:
        raise ValueError("direction은 inbound 또는 outbound여야 합니다.")

    cost_apply_cd = _clean(_first_value(row, cost_names))
    physic_cd = _clean(_first_value(row, product_names))
    transaction_date = _date_value(
        _first_value(row, date_names), field="거래일자", required=True
    )
    if not cost_apply_cd or not physic_cd:
        raise ValueError("계약단가 선택에는 단가적용코드와 제품코드가 모두 필요합니다.")
    return ContractPriceLookupKey(cost_apply_cd, physic_cd, transaction_date)


def inbound_contract_lookup_key(row: Any) -> ContractPriceLookupKey:
    return _transaction_lookup_key(row, direction="inbound")


def outbound_contract_lookup_key(row: Any) -> ContractPriceLookupKey:
    return _transaction_lookup_key(row, direction="outbound")


def select_latest_effective_contract(
    rows: pd.DataFrame,
    key: ContractPriceLookupKey,
) -> Optional[dict[str, Any]]:
    """Select one exact contract without reviving an older zero-price row."""
    if not isinstance(rows, pd.DataFrame) or rows.empty:
        return None
    required = {
        "단가적용거래처", "제품코드", "계약시작일자",
        *(column for column, _label in _PRICE_COLUMNS),
    }
    if not required.issubset(rows.columns):
        raise ValueError("계약 후보에 식별키 컬럼이 없습니다.")

    work = rows.copy()
    cost = work["단가적용거래처"].astype(str).str.strip()
    product = work["제품코드"].astype(str).str.strip()
    start = work["계약시작일자"].astype(str).str.replace(r"[^0-9]", "", regex=True)
    numeric_prices = pd.DataFrame(
        {
            column: pd.to_numeric(work[column], errors="coerce")
            for column, _label in _PRICE_COLUMNS
        },
        index=work.index,
    )
    all_zero = numeric_prices.eq(0).all(axis=1)
    mask = (
        cost.ne("")
        & ~all_zero
        & start.ne("00000000")
        & cost.eq(key.cost_apply_cd)
        & product.eq(key.physic_cd)
        & start.le(key.transaction_date)
    )
    if "삭제 flag" in work.columns:
        mask &= ~work["삭제 flag"].astype(str).str.strip().str.upper().eq("E")
    candidates = work.loc[mask].copy()
    if candidates.empty:
        return None
    candidates["__contract_start"] = start.loc[candidates.index]
    latest = candidates.sort_values("__contract_start", ascending=False, kind="stable").iloc[0]
    return {k: v for k, v in latest.to_dict().items() if k != "__contract_start"}


def _nonnegative_decimal(value: Any, *, field: str) -> Decimal:
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"{field}이 유효한 숫자가 아닙니다.") from exc
    if not amount.is_finite() or amount < 0:
        raise ValueError(f"{field}은 0 이상이어야 합니다.")
    return amount


def resolve_contract_price(
    *,
    contract_row: Optional[dict[str, Any]],
    direction: str,
    price_basis: str,
    product_type: Any,
    product_type_name: Any = None,
    transaction_insurance_price: Any = None,
    last_purchase_price: Any = None,
) -> dict[str, Any]:
    """Resolve a price from explicit as-of inputs; never reads current master state."""
    price_column = _CONTRACT_PRICE_COLUMN.get((str(direction), str(price_basis)))
    if not price_column:
        raise ValueError("지원하지 않는 거래방향 또는 단가 기준입니다.")

    if contract_row is not None:
        if price_column not in contract_row:
            return {"status": "invalid_contract", "amount": None, "source": "contract"}
        amount = _nonnegative_decimal(contract_row.get(price_column), field=price_column)
        if amount == 0:
            return {
                "status": "terminated",
                "amount": None,
                "source": "contract_zero",
                "price_column": price_column,
            }
        return {
            "status": "resolved",
            "amount": float(amount),
            "source": "contract",
            "price_column": price_column,
        }

    product_type_code = _clean(product_type)
    product_type_semantic = classify_product_di_business_semantic(
        product_type_code, product_type_name
    )
    if product_type_semantic == "insurance":
        if transaction_insurance_price is None:
            return {"status": "input_required", "amount": None, "source": "insurance_as_of"}
        insurance_price = _nonnegative_decimal(
            transaction_insurance_price, field="거래시점 보험가"
        )
        if insurance_price == 0:
            return {"status": "no_price", "amount": None, "source": "insurance_as_of"}
        amount = insurance_price * (Decimal("0.95") if direction == "inbound" else Decimal("1"))
        return {
            "status": "resolved",
            "amount": float(amount),
            "source": "insurance_as_of",
            "product_type": product_type_code,
        }

    if product_type_semantic == "non_insurance":
        if last_purchase_price is None:
            return {"status": "input_required", "amount": None, "source": "last_purchase"}
        last_price = _nonnegative_decimal(last_purchase_price, field="최종 매입단가")
        if last_price == 0:
            return {"status": "no_price", "amount": None, "source": "last_purchase"}
        return {
            "status": "resolved",
            "amount": float(last_price),
            "source": "last_purchase",
            "product_type": product_type_code,
        }

    return {"status": "unsupported_product_type", "amount": None, "source": "none"}


_PRODUCT_MASTER_JOINS, _PRODUCT_MASTER_EXPRESSIONS = build_product_master_enrichment_sql(
    product_alias="P"
)


_SELECT_COLUMNS = f"""
    LTRIM(RTRIM(CAST(C.Rd07_Cost_Apply_Cd AS VARCHAR(50)))) AS [단가적용거래처],
    LTRIM(RTRIM(ISNULL(V.Rd03_Ven_Nm, ''))) AS [단가적용처명],
    C.Rd07_Physic_Cd AS [제품코드],
    LTRIM(RTRIM(ISNULL(P.Rd04_Physic_Nm, ''))) AS [제품명],
    LTRIM(RTRIM(ISNULL({_PRODUCT_MASTER_EXPRESSIONS['maker_nm']}, ''))) AS [제약사],
    LTRIM(RTRIM(ISNULL({_PRODUCT_MASTER_EXPRESSIONS['product_group_nm']}, ''))) AS [제품그룹],
    LTRIM(RTRIM(ISNULL(P.Rd04_Physic_Di, ''))) AS [제품구분코드],
    LTRIM(RTRIM(ISNULL({_PRODUCT_MASTER_EXPRESSIONS['product_di_nm']}, ''))) AS [제품구분],
    LTRIM(RTRIM(ISNULL({_PRODUCT_MASTER_EXPRESSIONS['product_class_nm']}, ''))) AS [제품분류],
    C.Rd07_Start_Date AS [계약시작일자],
    C.Rd07_In_Amt AS [실입고단가],
    C.Rd07_In_Ramt AS [장부입고단가],
    C.Rd07_In_Oamt AS [otc 입고단가],
    C.Rd07_Out_Amt AS [실줄고단가],
    C.Rd07_Out_Ramt AS [장부출고단가],
    C.Rd07_Out_Oamt AS [otc 출고단가],
    C.Rd07_Insu_Price AS [보험단가],
    C.Rd07_Contract_YN AS [계약여부],
    C.Rd07_Sale_Physic_Cd AS [매출처 제품코드],
    C.Rd07_Sale_Unit AS [매출처 단위],
    C.Rd07_Sale_Standard AS [매출처 규격],
    C.Rd07_Acc_Rate AS [매출처 환산단위],
    C.Rd07_Sale_Physic_Nm AS [매출처 제품명],
    C.Rd07_Other AS [기타],
    C.Rd07_Del_Flag AS [삭제 flag],
    C.Rd07_Add_Date AS [등록일자],
    C.Rd07_Add_Cd AS [등록자],
    LTRIM(RTRIM(ISNULL(AU.Rd06_User_Nm, ''))) AS [등록자명],
    C.Rd07_Mod_Date AS [수정일자],
    C.Rd07_Mod_Cd AS [수정자],
    LTRIM(RTRIM(ISNULL(MU.Rd06_User_Nm, ''))) AS [수정자명],
    C.Rd07_Add_Time AS [등록일시],
    C.Rd07_Mod_Time AS [수정일시],
    C.Rd07_Web_Gu AS [WEB 게시여부],
    C.Rd07_Web_Limit_Quantity AS [WEB 매출 한도 수량],
    C.Rd07_Web_Limit_Percent AS [WEB 매출한도 재고 비율]
""".strip()


_JOINS = f"""
FROM dbo.Rddbc070 AS C WITH (NOLOCK)
LEFT JOIN dbo.Rddbc030 AS V WITH (NOLOCK)
    ON C.Rd07_Cost_Apply_Cd = V.Rd03_Ven_Cd
LEFT JOIN dbo.Rddbc040 AS P WITH (NOLOCK)
    ON C.Rd07_Physic_Cd = P.Rd04_Physic_Cd
LEFT JOIN dbo.Rddbc060 AS AU WITH (NOLOCK)
    ON C.Rd07_Add_Cd = AU.Rd06_User_Cd
LEFT JOIN dbo.Rddbc060 AS MU WITH (NOLOCK)
    ON C.Rd07_Mod_Cd = MU.Rd06_User_Cd
{_PRODUCT_MASTER_JOINS}
""".strip()


# Order calculation consumes only the latest-grain keys and six contract prices.
# Keep the registered R070 query above intact for its display/filter authority.
_ORDER_CONTRACT_PRICE_SELECT_COLUMNS = """
    LTRIM(RTRIM(CAST(C.Rd07_Cost_Apply_Cd AS VARCHAR(50)))) AS [단가적용거래처],
    C.Rd07_Physic_Cd AS [제품코드],
    C.Rd07_Start_Date AS [계약시작일자],
    C.Rd07_In_Amt AS [실입고단가],
    C.Rd07_In_Ramt AS [장부입고단가],
    C.Rd07_In_Oamt AS [otc 입고단가],
    C.Rd07_Out_Amt AS [실줄고단가],
    C.Rd07_Out_Ramt AS [장부출고단가],
    C.Rd07_Out_Oamt AS [otc 출고단가]
""".strip()

_ORDER_CONTRACT_PRICE_JOINS = "FROM dbo.Rddbc070 AS C WITH (NOLOCK)"


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _unlabeled_candidate_ctes(*, exact_code: bool) -> str:
    eligible = " AND ".join(("C.Rd07_Del_Flag <> 'E'", *_GARBAGE_CANDIDATE_SQL))
    maker_name = "LTRIM(RTRIM(ISNULL(PV.Rd03_Ven_Nm, '')))"
    product_name = "LTRIM(RTRIM(ISNULL(P.Rd04_Physic_Nm, '')))"
    cost_predicate = (
        "LTRIM(RTRIM(CAST(C.Rd07_Cost_Apply_Cd AS VARCHAR(50)))) = ?"
        if exact_code else "LTRIM(RTRIM(ISNULL(V.Rd03_Ven_Nm, ''))) LIKE ?"
    )
    manufacturer_predicate = (
        "LTRIM(RTRIM(CAST(PV.Rd03_Ven_Cd AS VARCHAR(50)))) = ?"
        if exact_code else f"{maker_name} LIKE ?"
    )
    product_predicate = (
        "LTRIM(RTRIM(CAST(P.Rd04_Physic_Cd AS VARCHAR(50)))) = ?"
        if exact_code else f"{product_name} LIKE ?"
    )
    return f"""
CostCandidates AS (
    SELECT DISTINCT
        CAST('cost_apply' AS VARCHAR(20)) AS match_type,
        LTRIM(RTRIM(CAST(C.Rd07_Cost_Apply_Cd AS VARCHAR(50)))) AS match_code,
        LTRIM(RTRIM(ISNULL(V.Rd03_Ven_Nm, ''))) AS match_value
    FROM dbo.Rddbc070 AS C WITH (NOLOCK)
    LEFT JOIN dbo.Rddbc030 AS V WITH (NOLOCK)
        ON C.Rd07_Cost_Apply_Cd = V.Rd03_Ven_Cd
    WHERE {eligible}
      AND {cost_predicate}
),
ManufacturerCandidates AS (
    SELECT DISTINCT
        CAST('manufacturer' AS VARCHAR(20)) AS match_type,
        LTRIM(RTRIM(CAST(PV.Rd03_Ven_Cd AS VARCHAR(50)))) AS match_code,
        {maker_name} AS match_value
    FROM dbo.Rddbc070 AS C WITH (NOLOCK)
    INNER JOIN dbo.Rddbc040 AS P WITH (NOLOCK)
        ON C.Rd07_Physic_Cd = P.Rd04_Physic_Cd
    INNER JOIN dbo.Rddbc030 AS PV WITH (NOLOCK)
        ON P.Rd04_Ven_Cd = PV.Rd03_Ven_Cd
    WHERE {eligible}
      AND {manufacturer_predicate}
),
ProductCandidates AS (
    SELECT DISTINCT
        CAST('product' AS VARCHAR(20)) AS match_type,
        LTRIM(RTRIM(CAST(P.Rd04_Physic_Cd AS VARCHAR(50)))) AS match_code,
        {product_name} AS match_value
    FROM dbo.Rddbc070 AS C WITH (NOLOCK)
    INNER JOIN dbo.Rddbc040 AS P WITH (NOLOCK)
        ON C.Rd07_Physic_Cd = P.Rd04_Physic_Cd
    WHERE {eligible}
      AND {product_predicate}
),
Candidates AS (
    SELECT match_type, match_code, match_value FROM CostCandidates
    UNION
    SELECT match_type, match_code, match_value FROM ManufacturerCandidates
    UNION
    SELECT match_type, match_code, match_value FROM ProductCandidates
),
CandidateState AS (
    SELECT
        match_type AS __resolved_kind,
        match_code AS __resolved_code,
        match_value AS __resolved_value,
        COUNT(*) OVER () AS __candidate_count,
        SUM(CASE WHEN match_type = 'cost_apply' THEN 1 ELSE 0 END) OVER () AS __cost_apply_match_count,
        SUM(CASE WHEN match_type = 'manufacturer' THEN 1 ELSE 0 END) OVER () AS __manufacturer_match_count,
        SUM(CASE WHEN match_type = 'product' THEN 1 ELSE 0 END) OVER () AS __product_match_count
    FROM Candidates
)
""".strip()


def _unlabeled_result_sql(
    qparams: dict[str, Any],
    *,
    mode: str,
) -> tuple[str, list[Any]]:
    join_clauses = ["X.__candidate_count >= 1", "C.Rd07_Del_Flag <> 'E'", *_GARBAGE_CANDIDATE_SQL]
    values: list[Any] = []
    if mode == "current":
        join_clauses.append("C.Rd07_Start_Date <= ?")
        values.append(qparams["as_of"])
    else:
        date_clauses, date_values = _date_filters(qparams)
        join_clauses.extend(date_clauses)
        values.extend(date_values)
    join_clauses.append(
        "((X.__resolved_kind = 'cost_apply' AND LTRIM(RTRIM(CAST(C.Rd07_Cost_Apply_Cd AS VARCHAR(50)))) = X.__resolved_code) OR "
        "(X.__resolved_kind = 'manufacturer' AND EXISTS ("
        "SELECT 1 FROM dbo.Rddbc040 AS MP WITH (NOLOCK) "
        "WHERE MP.Rd04_Physic_Cd = C.Rd07_Physic_Cd "
        "AND LTRIM(RTRIM(CAST(MP.Rd04_Ven_Cd AS VARCHAR(50)))) = X.__resolved_code)) OR "
        "(X.__resolved_kind = 'product' AND LTRIM(RTRIM(CAST(C.Rd07_Physic_Cd AS VARCHAR(50)))) = X.__resolved_code))"
    )
    phrase = _clean(qparams.get("_r070_unlabeled_name"))
    exact_code = bool(re.fullmatch(r"[0-9]+", phrase))
    candidate_ctes = _unlabeled_candidate_ctes(exact_code=exact_code)
    candidate_join = " AND ".join(join_clauses)
    joined_source = f"""
FROM CandidateState AS X
LEFT JOIN dbo.Rddbc070 AS C WITH (NOLOCK)
    ON {candidate_join}
LEFT JOIN dbo.Rddbc030 AS V WITH (NOLOCK)
    ON C.Rd07_Cost_Apply_Cd = V.Rd03_Ven_Cd
LEFT JOIN dbo.Rddbc040 AS P WITH (NOLOCK)
    ON C.Rd07_Physic_Cd = P.Rd04_Physic_Cd
LEFT JOIN dbo.Rddbc060 AS AU WITH (NOLOCK)
    ON C.Rd07_Add_Cd = AU.Rd06_User_Cd
LEFT JOIN dbo.Rddbc060 AS MU WITH (NOLOCK)
    ON C.Rd07_Mod_Cd = MU.Rd06_User_Cd
{_PRODUCT_MASTER_JOINS}
""".strip()
    meta_columns = (
        "X.__candidate_count, X.__cost_apply_match_count, "
        "X.__manufacturer_match_count, X.__product_match_count"
    )
    if mode == "current":
        outer_clauses = ["R.__rn = 1"]
        if qparams.get("date_from"):
            outer_clauses.append("(R.[단가적용거래처] IS NULL OR R.[계약시작일자] >= ?)")
            values.append(qparams["date_from"])
        if qparams.get("date_to"):
            outer_clauses.append("(R.[단가적용거래처] IS NULL OR R.[계약시작일자] <= ?)")
            values.append(qparams["date_to"])
        sql = f"""
WITH {candidate_ctes},
R AS (
    SELECT
{_SELECT_COLUMNS},
        {meta_columns},
        ROW_NUMBER() OVER (
            PARTITION BY C.Rd07_Cost_Apply_Cd, C.Rd07_Physic_Cd
            ORDER BY C.Rd07_Start_Date DESC, X.__resolved_kind, X.__resolved_code
        ) AS __rn
    {joined_source}
)
SELECT TOP {int(qparams['top'])}
    R.*
FROM R
WHERE {' AND '.join(outer_clauses)}
ORDER BY R.[단가적용거래처], R.[제품코드]
""".strip()
    else:
        sql = f"""
WITH {candidate_ctes}
SELECT DISTINCT TOP {int(qparams['top'])}
{_SELECT_COLUMNS},
    {meta_columns}
{joined_source}
ORDER BY C.Rd07_Start_Date DESC, C.Rd07_Cost_Apply_Cd, C.Rd07_Physic_Cd
""".strip()
    authority_values = [phrase, phrase, phrase] if exact_code else [f"%{phrase}%"] * 3
    return sql, [*authority_values, *values]


def _execute_unlabeled_result(
    qparams: dict[str, Any],
    *,
    mode: str,
) -> tuple[pd.DataFrame, list[dict[str, Any]], str]:
    """Resolve authority and fetch R070 rows in one physical execution."""
    sql, values = _unlabeled_result_sql(qparams, mode=mode)
    raw = execute_bound_select(sql, values)
    if not isinstance(raw, pd.DataFrame) or raw.empty:
        return pd.DataFrame(), [], "not_found"
    meta_row = raw.iloc[0]
    try:
        candidate_count = int(meta_row.get("__candidate_count") or 0)
    except (TypeError, ValueError):
        candidate_count = 0
    authority_matches: list[dict[str, Any]] = []
    for match_type, column in (
        ("cost_apply", "__cost_apply_match_count"),
        ("manufacturer", "__manufacturer_match_count"),
        ("product", "__product_match_count"),
    ):
        try:
            match_count = int(meta_row.get(column) or 0)
        except (TypeError, ValueError):
            match_count = 0
        if match_count:
            authority_matches.append({"match_type": match_type, "match_count": match_count})
    phrase = _clean(qparams.get("_r070_unlabeled_name"))
    if re.fullmatch(r"[0-9]+", phrase) and len(authority_matches) > 1:
        return pd.DataFrame(), authority_matches, "ambiguous"
    hidden = [
        "__candidate_count", "__cost_apply_match_count",
        "__manufacturer_match_count", "__product_match_count", "__rn",
    ]
    data = raw.drop(columns=[column for column in hidden if column in raw.columns]).copy()
    if "단가적용거래처" in data.columns:
        data = data.loc[data["단가적용거래처"].notna()].copy()
    if candidate_count < 1:
        return pd.DataFrame(), [], "not_found"
    return _prepare_result_projection(data), authority_matches, "resolved"


def _date_value(value: Any, *, field: str, required: bool = False) -> str:
    if isinstance(value, (date, datetime)):
        return value.strftime("%Y%m%d")
    digits = re.sub(r"[^0-9]", "", _clean(value))
    if not digits:
        if required:
            raise ValueError(f"{field}이 필요합니다.")
        return ""
    if len(digits) != 8:
        raise ValueError(f"{field}은 YYYYMMDD 형식이어야 합니다.")
    try:
        datetime.strptime(digits, "%Y%m%d")
    except ValueError as exc:
        raise ValueError(f"{field}이 올바른 날짜가 아닙니다.") from exc
    return digits


def normalize_rddbc070_params(
    params: Optional[dict[str, Any]],
    *,
    mode: str,
) -> dict[str, Any]:
    out = dict(params or {})
    if _clean(out.get("contract_yn")) or _clean(out.get("del_flag")):
        raise ValueError("계약여부와 삭제 flag의 값 의미가 확정되지 않아 조건으로 사용할 수 없습니다.")
    out["date_from"] = _date_value(out.get("date_from"), field="계약시작일 시작")
    out["date_to"] = _date_value(out.get("date_to"), field="계약시작일 종료")
    if out["date_from"] and out["date_to"] and out["date_from"] > out["date_to"]:
        raise ValueError("계약시작일 시작이 종료보다 늦습니다.")
    if mode == "current":
        out["as_of"] = _date_value(
            out.get("as_of") or date.today(), field="기준일", required=True
        )
    else:
        out.pop("as_of", None)
    product_filters = normalize_product_master_filters(out)
    out.update(product_filters)
    order_product_codes = out.get("order_product_code_list")
    out["order_product_code_list"] = (
        sorted({str(code).strip() for code in order_product_codes if str(code).strip()})
        if isinstance(order_product_codes, (list, tuple, set)) else []
    )
    out["_order_contract_projection_only"] = bool(
        out.get("_order_contract_projection_only")
    )
    pairs = out.get('_order_contract_pairs')
    if pairs is not None:
        if not out['_order_contract_projection_only'] or not isinstance(pairs, (list, tuple)) or not pairs:
            raise ValueError('발주 계약단가의 제품·적용처 범위를 확인하세요.')
        if any(not isinstance(pair, (list, tuple)) or len(pair) != 2 or
               any(not isinstance(v, str) or not v.strip() for v in pair) for pair in pairs):
            raise ValueError('계약단가 식별 코드는 문자열 쌍이어야 합니다.')
        out['_order_contract_pairs'] = sorted(set(tuple(v.strip() for v in pair) for pair in pairs))
    limits = registered_query_limits(out)
    out["display_top"] = limits.display_top
    out["source_top"] = limits.source_top
    out["top"] = limits.source_top
    out["_limit_contract"] = limits
    out["mode"] = mode
    return out


def _entity_filters(params: dict[str, Any]) -> tuple[list[str], list[Any]]:
    clauses: list[str] = ["C.Rd07_Del_Flag <> 'E'", *_GARBAGE_CANDIDATE_SQL]
    values: list[Any] = []
    if _clean(params.get("ven_cd")):
        clauses.append("C.Rd07_Cost_Apply_Cd = ?")
        values.append(_clean(params["ven_cd"]))
    if _clean(params.get("ven_nm")):
        clauses.append("V.Rd03_Ven_Nm LIKE ?")
        values.append(f"%{_clean(params['ven_nm'])}%")
    if _clean(params.get("physic_nm")):
        clauses.append("P.Rd04_Physic_Nm LIKE ?")
        values.append(f"%{_clean(params['physic_nm'])}%")
    order_product_codes = params.get("order_product_code_list") or []
    if order_product_codes:
        clauses.append(
            "C.Rd07_Physic_Cd IN (" + ", ".join("?" for _ in order_product_codes) + ")"
        )
        values.extend(order_product_codes)
    append_product_master_filter_clauses(
        clauses,
        values,
        params,
        expressions={**_PRODUCT_MASTER_EXPRESSIONS, "physic_cd": "C.Rd07_Physic_Cd"},
    )
    return clauses, values


def _use_order_contract_price_minimal_sql(params: dict[str, Any]) -> bool:
    """Use a join-free R070 path only for the exact order-calculation contract."""
    return bool(
        params.get("_order_contract_projection_only")
        and (_clean(params.get("ven_cd")) or params.get('_order_contract_pairs'))
        and not _clean(params.get("ven_nm"))
        and not _clean(params.get("physic_nm"))
    )


def _order_contract_product_scope_plan(params: dict[str, Any]) -> dict[str, Any]:
    product_codes = list(params.get("order_product_code_list") or [])
    # Cost-apply and as-of are always bound by the order-only current query.
    fixed_bind_count = 2
    safe_bind_limit = max(
        0,
        SQL_SERVER_PARAMETER_LIMIT - fixed_bind_count - SQL_PARAMETER_SAFETY_MARGIN,
    )
    early_scope_limit = min(R070_EARLY_PRODUCT_SCOPE_MAX, safe_bind_limit)
    if not product_codes:
        strategy = "full_authority"
    elif len(product_codes) <= early_scope_limit:
        strategy = "bounded_product_in"
    else:
        strategy = "full_authority_post_filter"
    return {
        "strategy": strategy,
        "product_codes": product_codes,
        "safe_bind_limit": safe_bind_limit,
        "early_scope_limit": early_scope_limit,
    }


def _order_contract_price_minimal_filters(
    params: dict[str, Any],
    *,
    apply_product_scope: bool = True,
) -> tuple[list[str], list[Any]]:
    """Preserve the exact R070 eligibility predicates without display-only joins."""
    product_codes = list(params.get("order_product_code_list") or [])
    clauses = [
        "C.Rd07_Del_Flag <> 'E'",
        *_GARBAGE_CANDIDATE_SQL,
    ]
    if params.get('_order_contract_pairs'):
        from xml.etree import ElementTree
        root = ElementTree.Element('pairs')
        for product, application in params['_order_contract_pairs']:
            ElementTree.SubElement(root, 'p', product=product, application=application)
        clauses.append("EXISTS (SELECT 1 FROM (SELECT CAST(? AS xml) payload) S CROSS APPLY S.payload.nodes('/pairs/p') X(P) "
                       "WHERE X.P.value('@product','varchar(50)')=C.Rd07_Physic_Cd "
                       "AND X.P.value('@application','varchar(50)')=C.Rd07_Cost_Apply_Cd)")
        values = [ElementTree.tostring(root, encoding='unicode')]
    else:
        clauses.append('C.Rd07_Cost_Apply_Cd = ?')
        values = [_clean(params['ven_cd'])]
    if apply_product_scope and product_codes:
        clauses.append(
            "C.Rd07_Physic_Cd IN (" + ", ".join("?" for _ in product_codes) + ")"
        )
        values.extend(product_codes)
    return clauses, values


def _filter_order_contract_price_products(
    frame: pd.DataFrame,
    product_codes: list[str],
) -> pd.DataFrame:
    """Filter an already-latest compact authority by exact normalized code."""
    if not isinstance(frame, pd.DataFrame) or frame.empty:
        return frame
    selected = {str(code).strip() for code in product_codes if str(code).strip()}
    if not selected:
        return frame
    normalized = frame["제품코드"].fillna("").astype(str).str.strip()
    return frame.loc[normalized.isin(selected)].copy()


def _date_filters(params: dict[str, Any], *, alias: str = "C") -> tuple[list[str], list[Any]]:
    clauses: list[str] = []
    values: list[Any] = []
    if params.get("date_from"):
        clauses.append(f"{alias}.Rd07_Start_Date >= ?")
        values.append(params["date_from"])
    if params.get("date_to"):
        clauses.append(f"{alias}.Rd07_Start_Date <= ?")
        values.append(params["date_to"])
    return clauses, values


def _add_contract_status(df: pd.DataFrame) -> pd.DataFrame:
    if not isinstance(df, pd.DataFrame) or df.empty:
        return df
    out = df.copy()
    price_columns = [column for column, _label in _PRICE_COLUMNS if column in out]
    if not price_columns:
        out["계약상태"] = "단가 있음"
        out["종료단가"] = ""
        return out
    numeric = out.loc[:, price_columns].apply(pd.to_numeric, errors="coerce")
    zero = numeric.eq(0)
    ended_labels = pd.Series("", index=out.index, dtype="object")
    for column, label in _PRICE_COLUMNS:
        if column not in zero:
            continue
        prefix = ended_labels.mask(ended_labels.eq(""), "").mask(
            ended_labels.ne(""), ended_labels + ", "
        )
        ended_labels = ended_labels.mask(zero[column], prefix + label)
    has_ended = zero.any(axis=1)
    nonzero_count = numeric.notna().mul(numeric.ne(0)).sum(axis=1)
    status = pd.Series("단가 있음", index=out.index, dtype="object")
    status.loc[has_ended & nonzero_count.eq(0)] = "계약 종료(전체 단가 0)"
    status.loc[has_ended & nonzero_count.gt(0)] = "일부 단가 0(해석 미확정)"
    out["계약상태"] = status
    out["종료단가"] = ended_labels
    return out


def _order_contract_price_projection(df: pd.DataFrame) -> pd.DataFrame:
    """Keep only the exact latest-grain price fields used by order calculation."""
    if not isinstance(df, pd.DataFrame) or df.empty:
        return df
    return df.loc[:, [column for column in _ORDER_CONTRACT_PRICE_COLUMNS if column in df]].copy()


def _prepare_result_projection(df: pd.DataFrame) -> pd.DataFrame:
    """Add R070-derived display fields once to the canonical result frame."""
    out = _add_contract_status(df)
    if not isinstance(out, pd.DataFrame) or out.empty:
        return out
    if "조회순번" not in out.columns:
        out.insert(0, "조회순번", range(1, len(out) + 1))
    leading = [column for column in _RESULT_COLUMN_ORDER if column in out.columns]
    trailing = [column for column in out.columns if column not in leading]
    return out.loc[:, [*leading, *trailing]]


def get_rddbc070_history_df(params: Optional[dict[str, Any]] = None) -> pd.DataFrame:
    qparams = normalize_rddbc070_params(params, mode="history")
    clauses, values = _entity_filters(qparams)
    date_clauses, date_values = _date_filters(qparams)
    clauses.extend(date_clauses)
    values.extend(date_values)
    sql = f"""
SELECT TOP {int(qparams['top'])}
{_SELECT_COLUMNS}
{_JOINS}
WHERE {' AND '.join(clauses)}
ORDER BY C.Rd07_Start_Date DESC, C.Rd07_Cost_Apply_Cd, C.Rd07_Physic_Cd
""".strip()
    return _prepare_result_projection(execute_bound_select(sql, values))


def get_rddbc070_current_df(params: Optional[dict[str, Any]] = None) -> pd.DataFrame:
    qparams = normalize_rddbc070_params(params, mode="current")
    profile_started = time.perf_counter()
    profile: dict[str, Any] = {
        "input_product_code_count": len(qparams.get("order_product_code_list") or []),
        "cost_apply_code": _clean(qparams.get("ven_cd")),
    }
    order_contract_minimal = _use_order_contract_price_minimal_sql(qparams)
    order_scope_plan: dict[str, Any] = {}
    if order_contract_minimal:
        order_scope_plan = _order_contract_product_scope_plan(qparams)
        scope_strategy = str(order_scope_plan["strategy"])
        clauses, values = _order_contract_price_minimal_filters(
            qparams,
            apply_product_scope=scope_strategy == "bounded_product_in",
        )
        select_columns = _ORDER_CONTRACT_PRICE_SELECT_COLUMNS
        joins = _ORDER_CONTRACT_PRICE_JOINS
        profile["r070_sql_mode"] = {
            "bounded_product_in": "order_contract_minimal_bounded_product_in",
            "full_authority_post_filter": "order_contract_minimal_full_authority_post_filter",
            "full_authority": "order_contract_minimal_full_authority",
        }[scope_strategy]
        profile["r070_sql_tables"] = ["Rddbc070"]
        profile["latest_selection_mode"] = "eligible_max_start_then_tie_rank"
        profile["product_scope_strategy"] = scope_strategy
        profile["product_scope_safe_bind_limit"] = int(order_scope_plan["safe_bind_limit"])
        profile["product_scope_early_in_limit"] = int(order_scope_plan["early_scope_limit"])
        profile["product_scope_bind_count"] = (
            len(order_scope_plan["product_codes"])
            if scope_strategy == "bounded_product_in" else 0
        )
    else:
        clauses, values = _entity_filters(qparams)
        select_columns = _SELECT_COLUMNS
        joins = _JOINS
        profile["r070_sql_mode"] = "registered_r070_full"
        profile["r070_sql_tables"] = ["Rddbc070", "Rddbc030", "Rddbc040", "Rddbc060", "Rddbc010"]
    clauses.append("C.Rd07_Start_Date <= ?")
    values.append(qparams["as_of"])
    outer_clauses = ["R.__rn = 1"]
    if qparams.get("date_from"):
        outer_clauses.append("R.[계약시작일자] >= ?")
        values.append(qparams["date_from"])
    if qparams.get("date_to"):
        outer_clauses.append("R.[계약시작일자] <= ?")
        values.append(qparams["date_to"])
    if order_contract_minimal:
        sql = f"""
WITH LatestStart AS (
    SELECT
        C.Rd07_Cost_Apply_Cd,
        C.Rd07_Physic_Cd,
        MAX(C.Rd07_Start_Date) AS Rd07_Start_Date
    FROM dbo.Rddbc070 AS C WITH (NOLOCK)
    WHERE {' AND '.join(clauses)}
    GROUP BY C.Rd07_Cost_Apply_Cd, C.Rd07_Physic_Cd
),
R AS (
    SELECT
{select_columns},
        ROW_NUMBER() OVER (
            PARTITION BY C.Rd07_Cost_Apply_Cd, C.Rd07_Physic_Cd
            ORDER BY C.Rd07_Start_Date DESC
        ) AS __rn
    {joins}
    INNER JOIN LatestStart AS L
        ON C.Rd07_Cost_Apply_Cd = L.Rd07_Cost_Apply_Cd
       AND C.Rd07_Physic_Cd = L.Rd07_Physic_Cd
       AND C.Rd07_Start_Date = L.Rd07_Start_Date
)
SELECT TOP {int(qparams['top'])}
    R.*
FROM R
WHERE {' AND '.join(outer_clauses)}
ORDER BY R.[단가적용거래처], R.[제품코드]
""".strip()
    else:
        sql = f"""
WITH R AS (
    SELECT
{select_columns},
        ROW_NUMBER() OVER (
            PARTITION BY C.Rd07_Cost_Apply_Cd, C.Rd07_Physic_Cd
            ORDER BY C.Rd07_Start_Date DESC
        ) AS __rn
    {joins}
    WHERE {' AND '.join(clauses)}
)
SELECT TOP {int(qparams['top'])}
    R.*
FROM R
WHERE {' AND '.join(outer_clauses)}
ORDER BY R.[단가적용거래처], R.[제품코드]
""".strip()
    fetch_started = time.perf_counter()
    df = execute_bound_select(sql, values)
    profile["r070_sql_fetch_ms"] = round((time.perf_counter() - fetch_started) * 1000, 3)
    profile["r070_sql_rows"] = int(len(df)) if isinstance(df, pd.DataFrame) else 0
    if (
        order_contract_minimal
        and order_scope_plan.get("strategy") == "full_authority_post_filter"
        and isinstance(df, pd.DataFrame)
        and len(df) >= int(qparams["top"])
    ):
        raise ValueError("R070 compact authority가 source 안전 한도에 도달해 대량 제품 범위를 검증할 수 없습니다.")
    normalize_started = time.perf_counter()
    if isinstance(df, pd.DataFrame) and "__rn" in df.columns:
        df = df.drop(columns=["__rn"])
    profile["pre_product_filter_rows"] = int(len(df)) if isinstance(df, pd.DataFrame) else 0
    filter_started = time.perf_counter()
    if (
        order_contract_minimal
        and order_scope_plan.get("strategy") == "full_authority_post_filter"
    ):
        df = _filter_order_contract_price_products(
            df,
            list(order_scope_plan.get("product_codes") or []),
        )
    profile["product_scope_filter_ms"] = round((time.perf_counter() - filter_started) * 1000, 3)
    profile["post_product_filter_rows"] = int(len(df)) if isinstance(df, pd.DataFrame) else 0
    profile["result_dataframe_normalize_ms"] = round((time.perf_counter() - normalize_started) * 1000, 3)
    if not isinstance(df, pd.DataFrame) or df.empty:
        empty = df if isinstance(df, pd.DataFrame) else pd.DataFrame()
        empty.attrs["order_contract_price_profile"] = profile
        return empty
    latest_started = time.perf_counter()
    keys = df.loc[:, [column for column in ("단가적용거래처", "제품코드") if column in df]]
    profile["latest_duplicate_count"] = int(len(keys) - len(keys.drop_duplicates()))
    profile["unique_key_count"] = int(len(keys.drop_duplicates()))
    profile["latest_duplicate_handling_ms"] = round((time.perf_counter() - latest_started) * 1000, 3)
    profile["input_shape"] = list(df.shape)
    finalize_started = time.perf_counter()
    if qparams.get("_order_contract_projection_only"):
        out = _order_contract_price_projection(df)
        profile["projection_mode"] = "order_contract_price_only"
        profile["contract_status_mode"] = "not_required_by_order_calculation"
    else:
        out = _prepare_result_projection(df)
        profile["projection_mode"] = "registered_r070_full"
        profile["contract_status_mode"] = "registered_r070_display"
    profile["final_price_dataframe_ms"] = round((time.perf_counter() - finalize_started) * 1000, 3)
    profile["code_name_normalize_ms"] = 0.0
    profile["cost_apply_mapping_ms"] = 0.0
    profile["output_shape"] = list(out.shape)
    profile["total_python_ms"] = round((time.perf_counter() - profile_started) * 1000 - profile["r070_sql_fetch_ms"], 3)
    out.attrs["order_contract_price_profile"] = profile
    if qparams.get("_order_contract_projection_only"):
        log.info("[order_calculation.perf] contract_prices_profile=%s", profile)
    return out


def _query_summary(params: dict[str, Any], *, mode: str, row_count: int, df: pd.DataFrame) -> str:
    parts: list[str] = []
    if params.get("unlabeled_name"):
        parts.append(f"통합명칭 {_clean(params.get('unlabeled_name'))}")
    if params.get("ven_cd") or params.get("ven_nm"):
        parts.append(f"단가적용거래처 {_clean(params.get('ven_cd')) or _clean(params.get('ven_nm'))}")
    if params.get("physic_cd") or params.get("physic_nm") or params.get("product_keyword"):
        parts.append(
            f"제품 {_clean(params.get('physic_cd')) or _clean(params.get('physic_nm')) or _clean(params.get('product_keyword'))}"
        )
    for key, label in (
        ("maker_cd", "제약사코드"), ("maker_nm", "제약사"),
        ("product_group_nm", "제품그룹"),
        ("product_di_nm", "제품구분"),
        ("product_di_semantic_group", "상위 제품구분"),
        ("product_prescription_semantic", "전문/일반"),
        ("product_class_nm", "제품분류"),
        ("insu_cd", "보험코드"),
        ("barcode", "바코드"),
        ("product_unit_price", "제품마스터 단가"),
    ):
        if params.get(key):
            parts.append(f"{label} {_clean(params.get(key))}")
    if params.get("date_from") or params.get("date_to"):
        parts.append(f"계약시작일 {_clean(params.get('date_from')) or '처음'}~{_clean(params.get('date_to')) or '마지막'}")
    if mode == "current":
        parts.append(f"기준일 {params.get('as_of')}")
    condition = " / ".join(parts) if parts else "전체"
    return (
        f"조회조건: {condition}\n\n"
        f"결과: {row_count:,}건\n\n"
        "최신 계약의 선택 단가가 0이면 과거 계약단가로 대체하지 않습니다."
    )


def _result(params: Optional[dict[str, Any]], *, mode: str, action: str) -> dict[str, Any]:
    qparams = normalize_rddbc070_params(params, mode=mode)
    limits = qparams.pop("_limit_contract")
    display_top = int(qparams["display_top"])
    unlabeled_name = _clean(qparams.get("_r070_unlabeled_name"))
    authority_matches: list[dict[str, Any]] = []
    authority_status = ""
    if unlabeled_name:
        df, authority_matches, authority_status = _execute_unlabeled_result(
            qparams,
            mode=mode,
        )
    else:
        df = get_rddbc070_current_df(qparams) if mode == "current" else get_rddbc070_history_df(qparams)
    qparams.pop("_r070_unlabeled_name", None)
    if unlabeled_name:
        qparams["unlabeled_name"] = unlabeled_name

    if authority_status in {"not_found", "ambiguous"}:
        message = (
            "입력한 숫자 코드가 여러 조건 종류에 존재합니다. "
            "단가적용처코드·제조사코드·제품코드 중 하나를 명시해 주세요."
            if authority_status == "ambiguous"
            else "해당 조건과 일치하는 단가적용처·제약사·제품을 찾지 못했습니다."
        )
        return {
            "table": TABLE,
            "action": action,
            "title": action,
            "params": qparams,
            "df": pd.DataFrame(),
            "df_display": pd.DataFrame(),
            "records": [],
            "columns": [],
            "data": message,
            "message": message,
            "final": True,
            "meta": {
                "source_table": "Rddbc070",
                "source_mode": mode,
                "source_call_count": 1,
                "physical_source_call_count": 1,
                "authority_source": "r070_single_statement",
                "entity_resolution_status": authority_status,
                "result_status": "candidate_required" if authority_status == "ambiguous" else authority_status,
                "candidate_count": sum(int(row.get("match_count") or 0) for row in authority_matches),
                "authority_matches": authority_matches,
                "candidate_table": False,
                "row_count": 0,
                "row_count_total": 0,
                "service_call_skipped": False,
                "full_source_ready": False,
                "summary_md": message,
            },
        }
    summary = _query_summary(qparams, mode=mode, row_count=len(df), df=df)
    row_count = int(len(df)) if isinstance(df, pd.DataFrame) else 0
    payload = {
        "table": TABLE,
        "title": action,
        "action": action,
        "params": qparams,
        "data": summary if row_count else "해당 자료가 없습니다.",
        "message": f"{action} {row_count:,}건" if row_count else "해당 자료가 없습니다.",
        "final": True,
    }
    meta = {
        "row_count": row_count,
        "row_count_total": row_count,
        "result_status": "success" if row_count else "no_data",
        "source_call_count": 1,
        "summary_md": summary,
        "registered_erp_table": True,
        "semantic_styled_max_rows": 300,
    }
    display_df = df.head(display_top).copy() if isinstance(df, pd.DataFrame) else pd.DataFrame()
    full_source_limit = int(limits.source_top)
    full_source_limit_hit = bool(
        isinstance(df, pd.DataFrame) and len(df) >= full_source_limit
    )
    payload["df"] = df
    payload["df_display"] = display_df
    payload["records"] = display_df.to_dict(orient="records")
    payload["columns"] = list(display_df.columns)
    meta.update(
        {
            "source_table": "Rddbc070",
            "source_mode": mode,
            "physical_source_call_count": 1,
            "authority_source": "r070_single_statement" if unlabeled_name else "explicit_filter",
            "entity_resolution_status": authority_status or "explicit_or_none",
            "resolved_kind": (
                _clean(authority_matches[0].get("match_type"))
                if len(authority_matches) == 1 else ("combined" if authority_matches else "")
            ),
            "candidate_count": sum(int(row.get("match_count") or 0) for row in authority_matches),
            "authority_matches": authority_matches,
            "authority_candidates": [],
            "query_summary": summary.split("\n", 1)[0].replace("조회조건: ", ""),
            "condition": summary.split("\n", 1)[0].replace("조회조건: ", ""),
            "effective_date_strategy": "latest_start_date_lte_as_of" if mode == "current" else "history",
            "candidate_data_policy": "exclude_trim_empty_cost_apply_zero_start_date_and_all_six_prices_zero",
            "zero_price_contract": "partial_zero_preserved_selected_price_zero_no_revive",
            "required_result_columns": [
                "조회순번", "단가적용거래처", "제품코드", "계약시작일자",
                "제약사", "제품그룹", "제품구분코드", "제품구분", "제품분류", "보험단가"
            ],
            "row_number_source": "result_display_projection",
            "display_row_count": int(len(display_df)),
            "row_count": int(len(display_df)),
            "row_count_total": int(len(df)),
            "full_source_ready": True,
            "full_source_bounded": True,
            "full_source_limit_rows": full_source_limit,
            "full_source_limit_source": limits.source_limit_source,
            "export_limit_rows": int(limits.export_limit_rows),
            "source_safety_limit_rows": int(limits.source_safety_limit_rows),
            "full_source_limit_hit": full_source_limit_hit,
            "full_source_truncated": "unverified" if full_source_limit_hit else False,
            "display_top": display_top,
            "display_limit_rows": int(limits.display_limit_rows),
            "display_limit_source": limits.display_limit_source,
            "requested_display_top": limits.requested_display_top,
            "limit_policy": "common_display_export_safety",
        }
    )
    payload["meta"] = meta
    return payload


def get_rddbc070_history_result(params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    return _result(params, mode="history", action=HISTORY_ACTION)


def get_rddbc070_current_result(params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    return _result(params, mode="current", action=CURRENT_ACTION)


def _export(params: Optional[dict[str, Any]], *, mode: str) -> pd.DataFrame:
    qparams = dict(params or {})
    qparams.pop("top", None)
    qparams.pop("display_top", None)
    qparams["_display_context"] = "chat"
    return get_rddbc070_current_df(qparams) if mode == "current" else get_rddbc070_history_df(qparams)


def get_rddbc070_history_export_df(params: Optional[dict[str, Any]] = None) -> pd.DataFrame:
    return _export(params, mode="history")


def get_rddbc070_current_export_df(params: Optional[dict[str, Any]] = None) -> pd.DataFrame:
    return _export(params, mode="current")
