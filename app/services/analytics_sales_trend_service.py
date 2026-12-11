# app/services/analytics_sales_trend_service.py
# -*- coding: utf-8 -*-
# 카테고리
#    분석/KPI
# 작업선택
#    품목별 매출 추세 분석
#    품목별 매출 예상
#    품목별 재고부족현황
# backup (pre_enter_to_submit_false_master_analytics_20260505_223546) 재고수량 구하는 방법변경
from __future__ import annotations

import calendar
import logging
import os
import re
import time
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional

import numpy as np
import pandas as pd

from app.db.mssql_client import (
    dashboard_measurement_phase,
    dashboard_query_measurement,
    get_active_dashboard_query_measurement,
    get_current_company_id,
)
from app.services.product_supplier_scope_service import apply_product_supplier_scope, build_product_supplier_scope_sql
from app.services.product_master_filter_contract import (
    add_named_management_only_exclusion,
    add_named_product_prescription_filter,
)

from app.services.rddbc_io_common import (
    build_result_payload,
    clean_text,
    coalesce_params,
    like_value,
    query_to_df,
    stock_movement_io_prefixes,
)
from app.services.ssai_analysis_profile_service import (
    normalize_business_code,
    normalize_business_code_pair,
)

TABLE = "analytics_sales_trend"
log = logging.getLogger("ssai.sims.analytics_sales_trend")

SQL_SERVER_PARAMETER_LIMIT = 2100
SQL_PARAMETER_SAFETY_MARGIN = 32
DEFAULT_STOCK_QUERY_BATCH_SIZE = 1800

SOURCE_LABELS = {
    "monthly_book": "월집계-장부재고(Rddbc220)",
    "monthly_real": "월집계-실재고(Rddbc210)",
    "detail": "출고상세(Rddbc120)",
    "auto": "자동",
}

STOCK_MODE_LABELS = {
    "book": "장부재고",
    "real": "실재고",
}

SALES_TREND_PUBLIC_COLUMNS = [
    "기준월",
    "제품코드",
    "제품명",
    "규격",
    "제조사코드",
    "제조사명",
    "제품그룹Gcode",
    "제품그룹코드",
    "제품그룹명",
    "제품구분Gcode",
    "제품구분코드",
    "제품구분명",
    "제품분류Gcode",
    "제품분류코드",
    "제품분류명",
    "매입처코드",
    "매입처명",
    "재고적용처코드",
    "재고적용처명",
    "출고수량",
    "출고할증수량",
    "매출공급가액",
    "매출세액",
    "매출합계",
    "매출반품금액",
    "집계건수",
    "매입처수",
    "분석자료원",
    "기간구분",
    "전월대비수량",
    "전월대비매출",
    "최근3개월평균매출",
    "직전3개월평균매출",
    "최근6개월평균매출",
    "월시점 완료월수",
    "월시점 완료월평균매출",
    "월시점 최근3개월평균매출",
    "월시점 직전3개월평균매출",
    "월시점 최근6개월평균매출",
    "월시점 증감률",
    "월시점 추세판정",
    "월시점 판정결과",
    "월시점 실제매출",
    "월시점 예상기준",
    "월시점 적용증감률",
    "월시점 예상매출",
    "월시점 예상대비차이",
    "월시점 잔여예상",
    "월시점 달성률",
    "추세판정",
    "판정결과",
]


def _source_label(source_mode: Any) -> str:
    key = str(source_mode or "").strip()
    return SOURCE_LABELS.get(key, key)


def _effective_source_label(source_mode: Any, df: Any = None) -> str:
    if isinstance(df, pd.DataFrame) and bool(df.attrs.get("mixed_current_month_detail")):
        completed = str(df.attrs.get("source_label_completed") or _source_label(source_mode))
        current = str(df.attrs.get("source_label_current") or "출고상세(Rddbc120)")
        return f"완료월: {completed} / 당월: {current}"
    return _source_label(source_mode)


def _safe_analytics_log_meta(params: Optional[Dict[str, Any]] = None) -> dict[str, Any]:
    """Return count-only query metadata for non-identifying analytics logs."""
    source = dict(params or {})

    def _count(*keys: str) -> int:
        values: list[Any] = []
        for key in keys:
            value = source.get(key)
            if isinstance(value, (list, tuple, set)):
                values.extend(value)
            elif value not in (None, ""):
                values.append(value)
        return len([value for value in values if str(value).strip()])

    mode = str(source.get("product_supplier_scope_mode") or "").strip()
    if mode not in {"manufacturer", "order_vendor"}:
        mode = "manufacturer"
    return {
        "supplier_scope_mode": mode,
        "supplier_vendor_count": _count("manufacturer_codes", "order_vendor_codes"),
        "supplier_manager_count": _count("manufacturer_manager_codes", "purchase_manager_codes"),
        "stock_count": _count("stock_cd_list", "stock_cds", "stock_cd"),
        "io_gu_count": _count("io_gu_list", "io_gu"),
        "stock_mode": str(source.get("stock_mode") or "").strip(),
        "current_stock_io_filter_applied": False,
    }


def _finalize_sales_trend_public_df(df: pd.DataFrame) -> pd.DataFrame:
    if df is None or not isinstance(df, pd.DataFrame) or df.empty:
        return df

    attrs = dict(getattr(df, "attrs", {}) or {})
    attrs = dict(getattr(df, "attrs", {}) or {})
    out = df.copy()
    for col in SALES_TREND_PUBLIC_COLUMNS:
        if col not in out.columns:
            out[col] = ""
    out = out[SALES_TREND_PUBLIC_COLUMNS].copy()
    out.attrs.update(attrs)
    out.attrs.update(attrs)
    return out


def _sum_numeric(df: pd.DataFrame, col: str) -> float:
    if df is None or df.empty or col not in df.columns:
        return 0.0
    return float(pd.to_numeric(df[col], errors="coerce").fillna(0).sum())


def _analytics_stock_scope(params: Optional[Dict[str, Any]] = None) -> tuple[str, ...]:
    source = params or {}
    values = _clean_list_param(source.get("stock_cd_list"))
    if not values:
        values = _clean_list_param(source.get("stock_cds"))
    if not values and clean_text(source.get("stock_cd")):
        values = [clean_text(source.get("stock_cd"))]
    return tuple(sorted({clean_text(value) for value in values if clean_text(value)}))


def _attach_approved_outbound_characteristics(
    df: pd.DataFrame,
    params: Optional[Dict[str, Any]] = None,
    *,
    projection_reader: Any = None,
) -> pd.DataFrame:
    """Attach only product facts authorized by the approved frequency snapshot."""
    if df is None or not isinstance(df, pd.DataFrame) or df.empty or "제품코드" not in df.columns:
        return df

    if projection_reader is None:
        from app.services.dashboard_inventory_frequency_snapshot_service import (
            read_approved_frequency_projection,
        )

        projection_reader = read_approved_frequency_projection

    out = df.copy()
    product_codes = out["제품코드"].fillna("").astype(str).str.strip()
    unique_codes = tuple(sorted({code for code in product_codes.tolist() if code}))
    policy = dict((params or {}).get("_period_source_policy") or _resolve_period_source_policy(params))
    result = projection_reader(
        company_id=get_current_company_id(),
        evaluation_month=policy.get("evaluation_month"),
        stock_codes=_analytics_stock_scope(params),
        product_codes=unique_codes,
        as_of_date=policy.get("effective_date_to"),
    )
    status = clean_text(getattr(result, "status", "missing")) or "missing"
    reason = clean_text(getattr(result, "reason", ""))
    rows = tuple(getattr(result, "rows", ()) or ()) if bool(getattr(result, "usable", False)) else ()
    projection = pd.DataFrame(rows)
    if not projection.empty and {
        "product_code", "frequency_grade", "occurrence_count_3m"
    }.issubset(projection.columns):
        projection["product_code"] = projection["product_code"].fillna("").astype(str).str.strip()
        projection = projection.loc[projection["product_code"].ne("")].drop_duplicates("product_code", keep="last")
        grade_map = projection.set_index("product_code")["frequency_grade"]
        count_map = projection.set_index("product_code")["occurrence_count_3m"]
        out["출고빈도등급"] = product_codes.map(grade_map).fillna("")
        out["출고횟수"] = pd.to_numeric(product_codes.map(count_map), errors="coerce").astype("Int64")
    else:
        out["출고빈도등급"] = ""
        out["출고횟수"] = pd.Series(pd.NA, index=out.index, dtype="Int64")

    available = ["출고빈도등급", "출고횟수"]
    unavailable: list[str] = []
    for source_column, target_column in (
        ("outbound_day_count_3m", "출고일수"),
        ("outbound_customer_count_3m", "출고거래처수"),
    ):
        if not projection.empty and source_column in projection.columns:
            value_map = projection.set_index("product_code")[source_column]
            out[target_column] = pd.to_numeric(product_codes.map(value_map), errors="coerce").astype("Int64")
            available.append(target_column)
        else:
            # v1 approved generations remain valid but cannot authorize these
            # product-level distinct statistics.
            out[target_column] = pd.Series(pd.NA, index=out.index, dtype="Int64")
            unavailable.append(target_column)
    out.attrs.update({
        "outbound_characteristics_snapshot_status": status,
        "outbound_characteristics_snapshot_reason": reason,
        "outbound_characteristics_snapshot_generation_no": getattr(result, "generation_no", None),
        "outbound_characteristics_snapshot_checksum": clean_text(getattr(result, "checksum", "")),
        "outbound_characteristics_stock_scope": list(_analytics_stock_scope(params)),
        "outbound_characteristics_evaluation_month": clean_text(policy.get("evaluation_month")),
        "outbound_characteristics_available": available,
        "outbound_characteristics_unavailable": unavailable,
        "outbound_characteristics_additional_erp_call_count": 0,
    })
    return out


def _normalize_analytics_numeric_columns(df: pd.DataFrame, *, copy: bool = True) -> pd.DataFrame:
    if df is None or not isinstance(df, pd.DataFrame) or df.empty:
        return df

    code_words = (
        "제품코드",
        "제조사코드",
        "거래처코드",
        "매입처코드",
        "재고적용처코드",
        "보험코드",
        "표준코드",
        "바코드",
        "stock_cd",
        "buy_cd",
        "physic_cd",
        "ven_cd",
        "_cd",
        "코드",
    )
    numeric_words = (
        "장부재고평가단가",
        "실재고평가단가",
        "현재재고수량",
        "예상기준월수량",
        "재고커버월수",
        "매출수량",
        "매출금액",
        "공급가액",
        "세액",
        "합계금액",
        "단가",
        "평가금액",
        "재고금액",
        "수량",
        "금액",
        "평가단가",
        "커버월수",
        "평균매출",
        "현재매출",
        "예상매출",
        "잔여예상",
        "진척률",
        "증감률",
        "달성률",
        "완료월평균매출",
        "완료월총매출",
        "실제매출",
        "예상대비차이",
        "완료월수",
    )

    out = df.copy() if copy else df
    for col in out.columns:
        s = str(col or "")
        s_lower = s.lower()
        if any(w in s or w in s_lower for w in code_words):
            out[col] = out[col].map(lambda v: "" if pd.isna(v) else str(v).strip())
            continue
        if any(w in s for w in numeric_words):
            out[col] = pd.to_numeric(out[col], errors="coerce").fillna(0)
    return out

def _ensure_analysis_seq_column(
    df: pd.DataFrame,
    *,
    mode: str = "row",
    product_key_col: str = "제품코드",
) -> pd.DataFrame:
    """
    분석/KPI 결과용 순번 컬럼 보정.

    mode="row"
      - 1행 단위로 1, 2, 3...
      - 요약표/예상/재고부족현황에 적합

    mode="product"
      - 같은 제품코드는 같은 순번
      - 품목별 매출 추세 분석처럼 제품별 월별 행이 여러 줄인 표에 적합
    """
    if df is None:
        return pd.DataFrame()

    if not isinstance(df, pd.DataFrame):
        try:
            df = pd.DataFrame(df)
        except Exception:
            return pd.DataFrame()

    if df.empty:
        return df

    out = df.copy()

    if "순번" in out.columns:
        out = out.drop(columns=["순번"])

    if mode == "product":
        if product_key_col in out.columns:
            key_series = out[product_key_col].fillna("").astype(str).str.strip()
        elif "제품명" in out.columns:
            key_series = out["제품명"].fillna("").astype(str).str.strip()
        else:
            key_series = pd.Series([str(i) for i in range(len(out))], index=out.index)

        seq_map: dict[str, int] = {}
        seq_values: list[int] = []

        for key in key_series:
            key = str(key or "").strip()
            if not key:
                key = f"__row_{len(seq_values)}"

            if key not in seq_map:
                seq_map[key] = len(seq_map) + 1

            seq_values.append(seq_map[key])

        out.insert(0, "순번", seq_values)
    else:
        out.insert(0, "순번", range(1, len(out) + 1))

    return out

def _trend_counts_from_trend_df(df: pd.DataFrame) -> Dict[str, int]:
    """
    품목별 매출 추세 분석 원자료에서 추세판정별 제품 수를 계산한다.

    주의:
    - 추세 분석은 제품별 월별 행이 여러 줄일 수 있다.
    - 따라서 단순 행 수가 아니라 제품코드 기준 중복 제거 후 계산한다.
    """
    if df is None or not isinstance(df, pd.DataFrame) or df.empty:
        return {}

    if "추세판정" not in df.columns:
        return {}

    work = df.copy()

    if "제품코드" in work.columns:
        work["_제품키"] = work["제품코드"].fillna("").astype(str).str.strip()
    elif "제품명" in work.columns:
        work["_제품키"] = work["제품명"].fillna("").astype(str).str.strip()
    else:
        work["_제품키"] = work.index.astype(str)

    work["_판정"] = work["추세판정"].fillna("").astype(str).str.strip()
    work = work[(work["_제품키"] != "") & (work["_판정"] != "")]

    if work.empty:
        return {}

    # 제품별 1건만 남긴 뒤 판정 집계
    work = work.drop_duplicates(subset=["_제품키"], keep="first")

    counts = work["_판정"].value_counts(dropna=True).to_dict()
    return {str(k): int(v) for k, v in counts.items()}


# 텍스트값 빈도 계산. NaN/None/공백은 empty_label로 통합.
# 예: {'A': 10, 'B': 5, '미분류': 3}
# 분석기간/제품코드/제품명/제조사명/매입처명/재고적용처명 등 텍스트값 분포 확인용으로 사용.
def _count_text_values(df: pd.DataFrame, col: str, empty_label: str = "미분류") -> Dict[str, int]:
    if df is None or df.empty or col not in df.columns:
        return {}

    vc = (
        df[col]
        .fillna("")
        .astype(str)
        .str.strip()
        .replace("", empty_label)
        .value_counts()
    )
    return {str(k): int(v) for k, v in vc.items()}

def _digits_only(value: Any) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())


def _last_day_yyyymm(yyyymm: str) -> str:
    y = int(yyyymm[:4])
    m = int(yyyymm[4:6])
    last = calendar.monthrange(y, m)[1]
    return f"{yyyymm}{last:02d}"


def _prev_yyyymm(yyyymm: str) -> str:
    month = _normalize_month(yyyymm)
    if not month:
        return ""
    y = int(month[:4])
    m = int(month[4:6])
    if m == 1:
        return f"{y - 1}12"
    return f"{y}{m - 1:02d}"


def _is_mid_month_date(date_value: Any) -> bool:
    date_to = _normalize_date_to(date_value)
    if not date_to:
        return False
    return date_to != _last_day_yyyymm(date_to[:6])


def _policy_today_yyyymmdd(params: Optional[Dict[str, Any]] = None) -> str:
    params = params or {}
    for key in ("policy_date", "as_of_date", "today"):
        value = _normalize_date_to(params.get(key))
        if value:
            return value
    try:
        return pd.Timestamp.today().strftime("%Y%m%d")
    except Exception:
        return dt.datetime.now().strftime("%Y%m%d")


def _resolve_period_source_policy(params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    params = params or {}
    today = _policy_today_yyyymmdd(params)
    requested_date_to = _normalize_date_to(params.get("date_to")) or today
    effective_date_to = min(requested_date_to, today)
    effective_month_to = effective_date_to[:6]
    is_past = requested_date_to < today
    is_month_end = effective_date_to == _last_day_yyyymm(effective_month_to)
    use_hybrid = bool(is_past and not is_month_end)
    if not is_past:
        evaluation_mode = "current_monthly"
    elif is_month_end:
        evaluation_mode = "historical_month_end"
    else:
        evaluation_mode = "historical_midmonth"
    month_from = _normalize_month(params.get("month_from"))
    basis_months = [
        m for m in _iter_yyyymm(month_from, effective_month_to)
        if m and m < effective_month_to
    ] if month_from and effective_month_to else []
    return {
        "today": today,
        "requested_date_to": requested_date_to,
        "effective_date_to": effective_date_to,
        "effective_month_to": effective_month_to,
        "evaluation_month": effective_month_to,
        "basis_months": basis_months,
        "evaluation_mode": evaluation_mode,
        "is_month_end": is_month_end,
        "use_hybrid": use_hybrid,
        "use_hybrid_detail": use_hybrid,
        "use_monthly_only": not use_hybrid,
    }


def _apply_period_source_policy_params(params: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(params or {})
    policy = _resolve_period_source_policy(out)
    out["date_to"] = policy["effective_date_to"]
    out["month_to"] = policy["effective_month_to"]
    out["_period_source_policy"] = policy
    return out


def _normalize_month(value: Any) -> str:
    s = _digits_only(value)
    if len(s) >= 6:
        return s[:6]
    return ""


def _normalize_date_from(value: Any) -> str:
    s = _digits_only(value)
    if len(s) >= 8:
        return s[:8]
    if len(s) == 6:
        return s + "01"
    return ""


def _normalize_date_to(value: Any) -> str:
    s = _digits_only(value)
    if len(s) >= 8:
        return s[:8]
    if len(s) == 6:
        return _last_day_yyyymm(s)
    return ""


def _apply_month_or_date_params(params: Dict[str, Any]) -> Dict[str, Any]:
    """
    분석 기간 보정.
    우선순위:
    1. date_from/date_to
    2. month_from/month_to
    3. 없으면 현재 연도 1월 ~ 현재월은 view/NLQ 쪽에서 기본값 부여 권장
    """
    out = dict(params or {})

    date_from = _normalize_date_from(out.get("date_from"))
    date_to = _normalize_date_to(out.get("date_to"))

    month_from = _normalize_month(out.get("month_from"))
    month_to = _normalize_month(out.get("month_to"))

    if not date_from and month_from:
        date_from = month_from + "01"
    if not date_to and month_to:
        date_to = _last_day_yyyymm(month_to)

    if date_from:
        out["date_from"] = date_from
    if date_to:
        out["date_to"] = date_to

    return out


def _add_filter(clauses: list[str], condition: str) -> None:
    if condition and condition.strip():
        clauses.append(condition.strip())


def _clean_list_param(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        raw_values = [value]
    elif isinstance(value, (list, tuple, set)):
        raw_values = list(value)
    else:
        return []
    return [normalize_business_code(v) for v in raw_values if normalize_business_code(v)]


def _add_in_filter(
    clauses: list[str],
    params: Dict[str, Any],
    field_sql: str,
    key_prefix: str,
    values: list[str],
) -> bool:
    clean_values = _clean_list_param(values)
    if not clean_values:
        return False

    names: list[str] = []
    for i, value in enumerate(clean_values):
        key = f"{key_prefix}_in_{i}"
        params[key] = value
        names.append(f"%({key})s")
    _add_filter(clauses, f"{field_sql} IN ({', '.join(names)})")
    return True


def _add_dashboard_code_pair_filter(
    clauses: list[str],
    params: Dict[str, Any],
    *,
    gcode_sql: str,
    tcode_sql: str,
    key: str,
) -> bool:
    """Bind Dashboard Gcode:Tcode selections without SQL string values."""
    pairs = []
    for value in _clean_list_param(params.get(key)):
        pair = normalize_business_code_pair(value)
        gcode, sep, tcode = pair.partition(":")
        if sep:
            pairs.append((gcode, tcode))
    if not pairs:
        return False
    checks: list[str] = []
    for index, (gcode, tcode) in enumerate(pairs):
        gkey, tkey = f"{key}_g_{index}", f"{key}_t_{index}"
        params[gkey], params[tkey] = gcode, tcode
        checks.append(f"({gcode_sql} = %({gkey})s AND {tcode_sql} = %({tkey})s)")
    _add_filter(clauses, "(" + " OR ".join(checks) + ")")
    return True


_IO_GU_SCOPE_PARAM_KEYS = (
    "io_gu",
    "io_gu_list",
    "io_gu_pairs",
    "dashboard_io_gu_list",
    "sales_io_gu_list",
    "purchase_io_gu_list",
)


def _sales_io_scope(params: Dict[str, Any]) -> tuple[str, list[str]]:
    """Return the sales-only IO scope without numeric coercion or prefix expansion."""
    if "io_gu_list" not in params:
        if bool(params.get("_require_company_io")):
            raise ValueError("회사 공통 분석용 입출고구분이 설정되지 않았습니다. Dashboard 공통조건에서 설정 후 저장해 주세요.")
        return "legacy_broad_fallback", []

    raw_values = params.get("io_gu_list")
    if raw_values is None:
        return "explicit_all", []
    if isinstance(raw_values, str):
        values = [raw_values]
    elif isinstance(raw_values, (list, tuple, set)):
        values = list(raw_values)
    else:
        raise ValueError("io_gu_list 업무코드는 문자열 또는 문자열 목록이어야 합니다.")

    codes: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            raise ValueError("io_gu_list 업무코드는 문자열이어야 합니다.")
        code = normalize_business_code(value)
        if code and code not in seen:
            codes.append(code)
            seen.add(code)
    if not codes and bool(params.get("_require_company_io")):
        raise ValueError("회사 공통 분석용 입출고구분이 설정되지 않았습니다. Dashboard 공통조건에서 설정 후 저장해 주세요.")
    return ("exact_selected", codes) if codes else ("explicit_all", [])


def _add_sales_io_scope_filter(
    clauses: list[str],
    params: Dict[str, Any],
    *,
    gcode_sql: str,
    tcode_sql: str,
) -> tuple[str, int]:
    """Bind selected 0012 Tcodes exactly; retain legacy broad scope only when absent."""
    mode, codes = _sales_io_scope(params)
    params["_sales_io_filter_mode"] = mode
    params["_sales_io_selected_count"] = len(codes)
    if mode != "exact_selected":
        return mode, 0

    params["sales_io_gu_gcode"] = "0012"
    names: list[str] = []
    for index, code in enumerate(codes):
        key = f"sales_io_gu_{index}"
        params[key] = code
        names.append(f"%({key})s")
    _add_filter(
        clauses,
        f"({gcode_sql} = %(sales_io_gu_gcode)s AND {tcode_sql} IN ({', '.join(names)}))",
    )
    return mode, len(codes)


def _copy_current_stock_params_without_io_scope(params: Dict[str, Any]) -> tuple[Dict[str, Any], int]:
    """Keep stock balances independent from demand/sales IO scope aliases."""
    out = dict(params or {})
    selected_count = 0
    for key in _IO_GU_SCOPE_PARAM_KEYS:
        value = out.get(key)
        if isinstance(value, str):
            selected_count += int(bool(value.strip()))
        elif isinstance(value, (list, tuple, set)):
            selected_count += sum(1 for item in value if isinstance(item, str) and item.strip())
        out.pop(key, None)
    return out, selected_count


def _build_filters(params: Dict[str, Any]) -> str:
    params.update(apply_product_supplier_scope(params))
    clauses: list[str] = []

    # 기간
    if clean_text(params.get("date_from")):
        _add_filter(clauses, "Out_Put.Rd12_Out_YyMmDd >= %(date_from)s")
    if clean_text(params.get("date_to")):
        _add_filter(clauses, "Out_Put.Rd12_Out_YyMmDd <= %(date_to)s")

    # Explicit Dashboard/KPI selection is exact Tcode scope.  Historical
    # callers without io_gu_list retain the former broad 5xx/6xx behavior.
    sales_io_mode, _ = _add_sales_io_scope_filter(
        clauses,
        params,
        gcode_sql="Out_Put.Rd12_Io_Gu_Gcode",
        tcode_sql="Out_Put.Rd12_Io_Gu",
    )
    if sales_io_mode != "exact_selected":
        _add_filter(clauses, "LEFT(Out_Put.Rd12_Io_Gu, 1) IN ('5', '6')")

    # 제품
    if clean_text(params.get("physic_cd")):
        _add_filter(clauses, "Out_Put.Rd12_Physic_Cd = %(physic_cd)s")
    _add_in_filter(
        clauses,
        params,
        "Out_Put.Rd12_Physic_Cd",
        "order_product_code",
        _clean_list_param(params.get("order_product_code_list")),
    )
    supplier_scope_sql = build_product_supplier_scope_sql(
        params, params, product_code_sql="Out_Put.Rd12_Physic_Cd", bind_prefix="detail_supplier"
    )
    if supplier_scope_sql:
        _add_filter(clauses, supplier_scope_sql)

    if like_value(params.get("physic_nm")):
        params["physic_nm_like"] = like_value(params.get("physic_nm"))
        _add_filter(clauses, "Physic_Cd.Rd04_Physic_Nm LIKE %(physic_nm_like)s")

    # 거래처
    if clean_text(params.get("ven_cd")):
        _add_filter(clauses, "Out_Put.Rd12_Ven_Cd = %(ven_cd)s")

    if like_value(params.get("ven_nm")):
        params["ven_nm_like"] = like_value(params.get("ven_nm"))
        _add_filter(clauses, "Ven_Cd.Rd03_Ven_Nm LIKE %(ven_nm_like)s")

    # 매입처
    if clean_text(params.get("buy_cd")):
        _add_filter(clauses, "Out_Put.Rd12_In_Ven_Cd = %(buy_cd)s")

    if like_value(params.get("buy_nm")):
        params["buy_nm_like"] = like_value(params.get("buy_nm"))
        _add_filter(clauses, "In_Ven_Cd.Rd03_Ven_Nm LIKE %(buy_nm_like)s")

    # 실납처
    if clean_text(params.get("real_ven_cd")):
        _add_filter(clauses, "Out_Put.Rd12_Real_Ven_Cd = %(real_ven_cd)s")

    if like_value(params.get("real_ven_nm")):
        params["real_ven_nm_like"] = like_value(params.get("real_ven_nm"))
        _add_filter(clauses, "Real_Ven_Cd.Rd03_Ven_Nm LIKE %(real_ven_nm_like)s")

    # 제조사 / 제약사
    if clean_text(params.get("product_ven_cd")):
        _add_filter(clauses, "Physic_Cd.Rd04_Ven_Cd = %(product_ven_cd)s")

    if like_value(params.get("product_ven_nm")):
        params["product_ven_nm_like"] = like_value(params.get("product_ven_nm"))
        _add_filter(clauses, "Make_Ven.Rd03_Ven_Nm LIKE %(product_ven_nm_like)s")

    # 제품그룹 / 제품구분 / 제품분류
    # 코드값이 있으면 코드로 우선 필터링하고, 명칭은 보조 LIKE 조건으로 사용한다.
    if clean_text(params.get("product_group")):
        _add_filter(clauses, "Physic_Cd.Rd04_Physic_Group = %(product_group)s")
    elif like_value(params.get("product_group_nm")):
        params["product_group_nm_like"] = like_value(params.get("product_group_nm"))
        _add_filter(clauses, "Physic_Group_Nm.Rd01_Hnm LIKE %(product_group_nm_like)s")

    if _add_in_filter(
        clauses,
        params,
        "Physic_Cd.Rd04_Physic_Di",
        "product_di",
        _clean_list_param(params.get("product_di_list")),
    ):
        pass
    elif clean_text(params.get("product_di")):
        _add_filter(clauses, "Physic_Cd.Rd04_Physic_Di = %(product_di)s")
    elif like_value(params.get("product_di_nm")):
        params["product_di_nm_like"] = like_value(params.get("product_di_nm"))
        _add_filter(clauses, "Physic_Di_Nm.Rd01_Hnm LIKE %(product_di_nm_like)s")

    add_named_product_prescription_filter(
        clauses,
        params,
        product_code_expression="Physic_Cd.Rd04_Physic_Cd",
        product_di_code_expression="Physic_Cd.Rd04_Physic_Di",
        product_di_gcode_expression="Physic_Cd.Rd04_Physic_Di_Gcode",
        bind_prefix="analytics_product_prescription",
    )
    add_named_management_only_exclusion(
        clauses,
        product_code_expression="Physic_Cd.Rd04_Physic_Cd",
        product_di_code_expression="Physic_Cd.Rd04_Physic_Di",
    )

    if _add_in_filter(
        clauses,
        params,
        "Physic_Cd.Rd04_Physic_Gu",
        "product_class",
        _clean_list_param(params.get("product_class_list")),
    ):
        pass
    elif clean_text(params.get("product_class")):
        _add_filter(clauses, "Physic_Cd.Rd04_Physic_Gu = %(product_class)s")
    elif like_value(params.get("product_class_nm")):
        params["product_class_nm_like"] = like_value(params.get("product_class_nm"))
        _add_filter(clauses, "Physic_Gu_Nm.Rd01_Hnm LIKE %(product_class_nm_like)s")

    _add_dashboard_code_pair_filter(clauses, params, gcode_sql="Physic_Cd.Rd04_Physic_Group_Gcode", tcode_sql="Physic_Cd.Rd04_Physic_Group", key="dashboard_product_group_list")
    _add_dashboard_code_pair_filter(clauses, params, gcode_sql="Physic_Cd.Rd04_Physic_Di_Gcode", tcode_sql="Physic_Cd.Rd04_Physic_Di", key="dashboard_product_di_list")
    _add_dashboard_code_pair_filter(clauses, params, gcode_sql="Physic_Cd.Rd04_Physic_Tax_Gcode", tcode_sql="Physic_Cd.Rd04_Physic_Tax", key="dashboard_product_class_list")

    for pair_key, gcol, tcol in (
        ("vendor_group_list", "Ven_Cd.Rd03_Ven_Group_Gcode", "Ven_Cd.Rd03_Ven_Group"),
        ("vendor_kind_list", "Ven_Cd.Rd03_Ven_Kind_Gcode", "Ven_Cd.Rd03_Ven_Kind"),
    ):
        _add_dashboard_code_pair_filter(clauses, params, gcode_sql=gcol, tcode_sql=tcol, key=pair_key)


    # 재고위치
    if _add_in_filter(
        clauses,
        params,
        "Out_Put.Rd12_Stock_Cd",
        "stock_cd",
        _clean_list_param(params.get("stock_cd_list")),
    ):
        pass
    elif clean_text(params.get("stock_cd")):
        _add_filter(clauses, "Out_Put.Rd12_Stock_Cd = %(stock_cd)s")

    if like_value(params.get("stock_nm")):
        params["stock_nm_like"] = like_value(params.get("stock_nm"))
        _add_filter(clauses, "Stock_Cd.Rd01_Hnm LIKE %(stock_nm_like)s")

    # 영업사원
    if clean_text(params.get("sales_man")):
        _add_filter(clauses, "Out_Put.Rd12_Sales_Man = %(sales_man)s")

    if like_value(params.get("sales_man_nm")):
        params["sales_man_nm_like"] = like_value(params.get("sales_man_nm"))
        _add_filter(clauses, "Sales_Man.Rd06_User_Nm LIKE %(sales_man_nm_like)s")

    # 지역 조건: 거래처 도로명주소 기준
    if like_value(params.get("sido_nm")):
        params["sido_nm_like"] = like_value(params.get("sido_nm"))
        _add_filter(clauses, "Road1.Rd021_Sido LIKE %(sido_nm_like)s")

    if like_value(params.get("gugun_nm")):
        params["gugun_nm_like"] = like_value(params.get("gugun_nm"))
        _add_filter(clauses, "Road1.Rd021_Gugun LIKE %(gugun_nm_like)s")

    if like_value(params.get("dong_nm")):
        params["dong_nm_like"] = like_value(params.get("dong_nm"))
        _add_filter(clauses, "Road1.Rd021_DongNm LIKE %(dong_nm_like)s")

    if like_value(params.get("road_nm")):
        params["road_nm_like"] = like_value(params.get("road_nm"))
        _add_filter(clauses, "Road1.Rd021_RoadNm LIKE %(road_nm_like)s")

    if like_value(params.get("road_addr_kw")):
        params["road_addr_kw_like"] = like_value(params.get("road_addr_kw"))
        _add_filter(
            clauses,
            """(
                Road1.Rd021_Sido LIKE %(road_addr_kw_like)s
                OR Road1.Rd021_Gugun LIKE %(road_addr_kw_like)s
                OR Road1.Rd021_DongNm LIKE %(road_addr_kw_like)s
                OR Road1.Rd021_RoadNm LIKE %(road_addr_kw_like)s
                OR Ven_Cd.Rd03_Address LIKE %(road_addr_kw_like)s
                OR Ven_Cd.Rd03_Address2 LIKE %(road_addr_kw_like)s
            )""",
        )

    return ("\n      AND " + "\n      AND ".join(clauses)) if clauses else ""

def _needs_detail_source(params: Dict[str, Any]) -> bool:
    """
    월집계로 정확히 표현하기 어려운 조건이면 Rddbc120 상세로 보낸다.

    월집계의 Ven_Cd는 현재 매입처 scope에 가깝게 쓰므로,
    매출처/지역/영업사원/실납처 기준은 상세 테이블을 사용한다.
    """
    detail_keys = [
        "ven_cd",
        "ven_nm",
        "real_ven_cd",
        "real_ven_nm",
        "sales_man",
        "sales_man_nm",
        "sido_nm",
        "gugun_nm",
        "dong_nm",
        "road_nm",
        "road_addr_kw",
    ]
    return any(clean_text(params.get(k)) for k in detail_keys)


def _resolve_source_mode(params: Dict[str, Any]) -> str:
    mode = clean_text(params.get("source_mode")).lower()

    if mode in {"detail", "rddbc120", "출고상세", "상세"}:
        return "detail"

    if mode in {"monthly_real", "real", "rddbc210", "실재고", "월집계실재고"}:
        return "monthly_real"

    if mode in {"monthly_book", "book", "rddbc220", "장부재고", "월집계장부"}:
        return "monthly_book"

    # auto
    if _needs_detail_source(params):
        return "detail"

    return "monthly_real"


def normalize_analytics_stock_source_params(params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Resolve the shared Analytics stock basis without overriding detail sources."""
    out = dict(params or {})
    mode = clean_text(out.get("source_mode")).lower()
    stock_mode = clean_text(out.get("stock_mode")).lower()

    if stock_mode not in {"real", "book"}:
        stock_mode = "book" if mode in {"monthly_book", "book", "rddbc220", "장부재고", "월집계장부"} else "real"
    out["stock_mode"] = stock_mode

    if mode in {"detail", "rddbc120", "출고상세", "상세"}:
        out["source_mode"] = "detail"
    elif mode in {"monthly_real", "real", "rddbc210", "실재고", "월집계실재고"}:
        out["source_mode"] = "monthly_real"
        out["stock_mode"] = "real"
    elif mode in {"monthly_book", "book", "rddbc220", "장부재고", "월집계장부"}:
        out["source_mode"] = "monthly_book"
        out["stock_mode"] = "book"
    elif mode and mode != "auto":
        # Group forecast handlers own non-stock source modes such as transaction_statement.
        return out
    elif not _needs_detail_source(out):
        out["source_mode"] = "monthly_real" if stock_mode == "real" else "monthly_book"

    return out


def normalize_stock_shortage_time_axis(params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Separate the shortage evaluation date from its completed-month demand basis."""
    out = dict(params or {})
    evaluation_date = _normalize_date_to(
        out.get("_shortage_evaluation_date") or out.get("date_to")
    ) or _policy_today_yyyymmdd(out)
    evaluation_ts = pd.Timestamp(evaluation_date)
    completed_month_end = evaluation_ts.replace(day=1) - pd.Timedelta(days=1)
    analysis_start = completed_month_end.replace(day=1) - pd.DateOffset(months=5)
    out.update({
        "_shortage_evaluation_date": evaluation_date,
        "_shortage_analysis_date_from": analysis_start.strftime("%Y%m%d"),
        "_shortage_analysis_date_to": completed_month_end.strftime("%Y%m%d"),
        "date_from": analysis_start.strftime("%Y%m%d"),
        "date_to": evaluation_date,
        "month_from": analysis_start.strftime("%Y%m"),
        "month_to": evaluation_date[:6],
    })
    return out


def _resolved_stock_mode(source_mode: str, params: Dict[str, Any]) -> str:
    if source_mode == "monthly_real":
        return "real"
    if source_mode == "monthly_book":
        return "book"
    return clean_text(params.get("stock_mode")).lower()


def _monthly_spec(source_mode: str) -> Dict[str, str]:
    if source_mode == "monthly_real":
        return {
            "table": "dbo.Rddbc210",
            "alias": "M",
            "prefix": "Rd21",
            "title": "월집계-실재고",
            "out_prefixes": "'5','6','8','9'",
        }

    return {
        "table": "dbo.Rddbc220",
        "alias": "M",
        "prefix": "Rd22",
        "title": "월집계-장부재고",
        "out_prefixes": "'5','6','7','9'",
    }

def _build_monthly_filters(params: Dict[str, Any], spec: Dict[str, str]) -> str:
    clauses: list[str] = []
    p = spec["prefix"]
    a = spec["alias"]

    if clean_text(params.get("month_from")):
        _add_filter(clauses, f"{a}.{p}_Stock_YyMm >= %(month_from)s")
    if clean_text(params.get("month_to")):
        _add_filter(clauses, f"{a}.{p}_Stock_YyMm <= %(month_to)s")

    # date_from/date_to만 넘어온 경우 YYYYMM으로 변환
    if not clean_text(params.get("month_from")) and clean_text(params.get("date_from")):
        params["month_from"] = _digits_only(params.get("date_from"))[:6]
        _add_filter(clauses, f"{a}.{p}_Stock_YyMm >= %(month_from)s")

    if not clean_text(params.get("month_to")) and clean_text(params.get("date_to")):
        params["month_to"] = _digits_only(params.get("date_to"))[:6]
        _add_filter(clauses, f"{a}.{p}_Stock_YyMm <= %(month_to)s")

    # Monthly source must honor the same canonical IO contract as the
    # detail/fast source.  The direction guard below remains for legacy and
    # explicit-all requests; selected codes are exact Gcode=0012 Tcodes.
    _add_sales_io_scope_filter(
        clauses,
        params,
        gcode_sql=f"{a}.{p}_Io_Gu_Gcode",
        tcode_sql=f"{a}.{p}_Io_Gu",
    )

    # 출고 계열만
    _add_filter(clauses, f"LEFT({a}.{p}_Io_Gu, 1) IN ({spec['out_prefixes']})")

    if clean_text(params.get("physic_cd")):
        _add_filter(clauses, f"{a}.{p}_Physic_Cd = %(physic_cd)s")
    _add_in_filter(
        clauses,
        params,
        f"{a}.{p}_Physic_Cd",
        "order_product_code_monthly",
        _clean_list_param(params.get("order_product_code_list")),
    )
    if _add_in_filter(
        clauses,
        params,
        "Physic_Cd.Rd04_Ven_Cd",
        "dashboard_manufacturer_monthly",
        _clean_list_param(params.get("dashboard_manufacturer_codes")),
    ):
        pass

    if like_value(params.get("physic_nm")):
        params["physic_nm_like"] = like_value(params.get("physic_nm"))
        _add_filter(clauses, "Physic_Cd.Rd04_Physic_Nm LIKE %(physic_nm_like)s")

    if clean_text(params.get("product_ven_cd")):
        _add_filter(clauses, "Physic_Cd.Rd04_Ven_Cd = %(product_ven_cd)s")

    if like_value(params.get("product_ven_nm")):
        params["product_ven_nm_like"] = like_value(params.get("product_ven_nm"))
        _add_filter(clauses, "Make_Ven.Rd03_Ven_Nm LIKE %(product_ven_nm_like)s")
#   제품그룹 / 제품구분 / 제품분류는 코드값이 있으면 코드로 우선 필터링하고, 명칭은 보조 LIKE 조건으로 사용한다.

    if clean_text(params.get("product_group")):
        _add_filter(clauses, "Physic_Cd.Rd04_Physic_Group = %(product_group)s")
    elif like_value(params.get("product_group_nm")):
        params["product_group_nm_like"] = like_value(params.get("product_group_nm"))
        _add_filter(clauses, "Physic_Group_Nm.Rd01_Hnm LIKE %(product_group_nm_like)s")

    if _add_in_filter(
        clauses,
        params,
        "Physic_Cd.Rd04_Physic_Di",
        "product_di_monthly",
        _clean_list_param(params.get("product_di_list")),
    ):
        pass
    elif clean_text(params.get("product_di")):
        _add_filter(clauses, "Physic_Cd.Rd04_Physic_Di = %(product_di)s")
    elif like_value(params.get("product_di_nm")):
        params["product_di_nm_like"] = like_value(params.get("product_di_nm"))
        _add_filter(clauses, "Physic_Di_Nm.Rd01_Hnm LIKE %(product_di_nm_like)s")

    add_named_product_prescription_filter(
        clauses,
        params,
        product_code_expression="Physic_Cd.Rd04_Physic_Cd",
        product_di_code_expression="Physic_Cd.Rd04_Physic_Di",
        product_di_gcode_expression="Physic_Cd.Rd04_Physic_Di_Gcode",
        bind_prefix="analytics_month_product_prescription",
    )
    add_named_management_only_exclusion(
        clauses,
        product_code_expression="Physic_Cd.Rd04_Physic_Cd",
        product_di_code_expression="Physic_Cd.Rd04_Physic_Di",
    )

    if _add_in_filter(
        clauses,
        params,
        "Physic_Cd.Rd04_Physic_Gu",
        "product_class_monthly",
        _clean_list_param(params.get("product_class_list")),
    ):
        pass
    elif clean_text(params.get("product_class")):
        _add_filter(clauses, "Physic_Cd.Rd04_Physic_Gu = %(product_class)s")
    elif like_value(params.get("product_class_nm")):
        params["product_class_nm_like"] = like_value(params.get("product_class_nm"))
        _add_filter(clauses, "Physic_Gu_Nm.Rd01_Hnm LIKE %(product_class_nm_like)s")

    if _add_in_filter(
        clauses,
        params,
        f"{a}.{p}_Stock_Cd",
        "stock_cd_monthly",
        _clean_list_param(params.get("stock_cd_list")),
    ):
        pass
    elif clean_text(params.get("stock_cd")):
        _add_filter(clauses, f"{a}.{p}_Stock_Cd = %(stock_cd)s")

    _add_dashboard_code_pair_filter(clauses, params, gcode_sql="Physic_Cd.Rd04_Physic_Group_Gcode", tcode_sql="Physic_Cd.Rd04_Physic_Group", key="dashboard_product_group_list")
    _add_dashboard_code_pair_filter(clauses, params, gcode_sql="Physic_Cd.Rd04_Physic_Di_Gcode", tcode_sql="Physic_Cd.Rd04_Physic_Di", key="dashboard_product_di_list")
    _add_dashboard_code_pair_filter(clauses, params, gcode_sql="Physic_Cd.Rd04_Physic_Tax_Gcode", tcode_sql="Physic_Cd.Rd04_Physic_Tax", key="dashboard_product_class_list")

    if like_value(params.get("stock_nm")):
        params["stock_nm_like"] = like_value(params.get("stock_nm"))
        _add_filter(clauses, "Stock_Cd.Rd01_Hnm LIKE %(stock_nm_like)s")

    # 월집계의 Ven_Cd는 매입처 scope로 사용
    if clean_text(params.get("buy_cd")):
        _add_filter(clauses, f"{a}.{p}_Ven_Cd = %(buy_cd)s")

    if like_value(params.get("buy_nm")):
        params["buy_nm_like"] = like_value(params.get("buy_nm"))
        _add_filter(clauses, "Buy_Ven.Rd03_Ven_Nm LIKE %(buy_nm_like)s")

    return ("\n      AND " + "\n      AND ".join(clauses)) if clauses else ""


_MONTHLY_FAST_MASTER_FILTER_KEYS = (
    "physic_nm",
    "product_ven_cd",
    "product_ven_nm",
    "product_group",
    "product_group_nm",
    "product_di",
    "product_di_nm",
    "product_di_list",
    "product_class",
    "product_class_nm",
    "product_class_list",
    "dashboard_product_group_list",
    "dashboard_product_di_list",
    "dashboard_product_class_list",
    "buy_nm",
    "ven_nm",
    "real_ven_nm",
)


def _monthly_fast_path_reason(params: Dict[str, Any], source_mode: str) -> str:
    if source_mode not in {"monthly_book", "monthly_real"}:
        return "source_mode"

    if not clean_text(params.get("month_from")) and not clean_text(params.get("date_from")):
        return "missing_month_from"
    if not clean_text(params.get("month_to")) and not clean_text(params.get("date_to")):
        return "missing_month_to"

    for key in _MONTHLY_FAST_MASTER_FILTER_KEYS:
        if key.endswith("_list"):
            if _clean_list_param(params.get(key)):
                return "master_code_filter"
        elif like_value(params.get(key)) or clean_text(params.get(key)):
            return "master_name_filter"

    stock_codes = _clean_list_param(params.get("stock_cd_list"))
    if not stock_codes and clean_text(params.get("stock_cd")):
        stock_codes = [clean_text(params.get("stock_cd"))]
    if like_value(params.get("stock_nm")) and not stock_codes:
        return "stock_name_filter"

    return ""


def _can_use_monthly_fast_path(params: Dict[str, Any], source_mode: str) -> bool:
    return _monthly_fast_path_reason(params, source_mode) == ""


def _chunk_values(values: list[str], size: int = 1800):
    for i in range(0, len(values), size):
        yield values[i:i + size]


def _load_monthly_product_master_for_codes(product_codes: list[str]) -> pd.DataFrame:
    codes = sorted({clean_text(x) for x in product_codes if clean_text(x)})
    columns = [
        "제품코드",
        "제품명",
        "규격",
        "제조사코드",
        "제조사명",
        "제품그룹Gcode",
        "제품그룹코드",
        "제품그룹명",
        "제품구분Gcode",
        "제품구분코드",
        "제품구분명",
        "제품분류Gcode",
        "제품분류코드",
        "제품분류명",
    ]
    if not codes:
        return pd.DataFrame(columns=columns)

    frames: list[pd.DataFrame] = []
    for batch_idx, batch in enumerate(_chunk_values(codes)):
        bind_params: Dict[str, Any] = {}
        placeholders: list[str] = []
        for i, cd in enumerate(batch):
            key = f"physic_cd_{batch_idx}_{i}"
            bind_params[key] = cd
            placeholders.append(f"%({key})s")

        sql = f"""
SELECT
    P.Rd04_Physic_Cd AS [제품코드],
    P.Rd04_Physic_Nm AS [제품명],
    P.Rd04_Standard AS [규격],
    P.Rd04_Ven_Cd AS [제조사코드],
    Make_Ven.Rd03_Ven_Nm AS [제조사명],
    P.Rd04_Physic_Group_Gcode AS [제품그룹Gcode],
    P.Rd04_Physic_Group AS [제품그룹코드],
    Physic_Group_Nm.Rd01_Hnm AS [제품그룹명],
    P.Rd04_Physic_Di_Gcode AS [제품구분Gcode],
    P.Rd04_Physic_Di AS [제품구분코드],
    Physic_Di_Nm.Rd01_Hnm AS [제품구분명],
    P.Rd04_Physic_Tax_Gcode AS [제품분류Gcode],
    P.Rd04_Physic_Tax AS [제품분류코드],
    Physic_Tax_Nm.Rd01_Hnm AS [제품분류명]
FROM dbo.Rddbc040 AS P WITH (NOLOCK)
LEFT JOIN dbo.Rddbc030 AS Make_Ven WITH (NOLOCK)
    ON P.Rd04_Ven_Cd = Make_Ven.Rd03_Ven_Cd
LEFT JOIN dbo.Rddbc010 AS Physic_Group_Nm WITH (NOLOCK)
    ON Physic_Group_Nm.Rd01_Gcode = P.Rd04_Physic_Group_Gcode
   AND Physic_Group_Nm.Rd01_Tcode = P.Rd04_Physic_Group
LEFT JOIN dbo.Rddbc010 AS Physic_Di_Nm WITH (NOLOCK)
    ON Physic_Di_Nm.Rd01_Gcode = P.Rd04_Physic_Di_Gcode
   AND Physic_Di_Nm.Rd01_Tcode = P.Rd04_Physic_Di
LEFT JOIN dbo.Rddbc010 AS Physic_Tax_Nm WITH (NOLOCK)
    ON Physic_Tax_Nm.Rd01_Gcode = P.Rd04_Physic_Tax_Gcode
   AND Physic_Tax_Nm.Rd01_Tcode = P.Rd04_Physic_Tax
WHERE P.Rd04_Physic_Cd IN ({",".join(placeholders)})
"""
        measurement = get_active_dashboard_query_measurement()
        with dashboard_measurement_phase(
            measurement,
            source="sales",
            phase="sales_product_master_enrichment",
        ) if measurement is not None else nullcontext({}) as phase_state:
            df = query_to_df(sql, bind_params)
            if isinstance(phase_state, dict) and isinstance(df, pd.DataFrame):
                phase_state["result_rows"] = len(df)
                phase_state["result_cols"] = len(df.columns)
        if df is not None and not df.empty:
            frames.append(df)

    if not frames:
        return pd.DataFrame(columns=columns)

    out = pd.concat(frames, ignore_index=True)
    out["제품코드"] = out["제품코드"].fillna("").astype(str).str.strip()
    return out.drop_duplicates(subset=["제품코드"], keep="first")


def _load_monthly_vendor_names_for_codes(vendor_codes: list[str]) -> pd.DataFrame:
    codes = sorted({clean_text(x) for x in vendor_codes if clean_text(x)})
    columns = ["거래처코드", "거래처명"]
    if not codes:
        return pd.DataFrame(columns=columns)

    frames: list[pd.DataFrame] = []
    for batch_idx, batch in enumerate(_chunk_values(codes)):
        bind_params: Dict[str, Any] = {}
        placeholders: list[str] = []
        for i, cd in enumerate(batch):
            key = f"ven_cd_{batch_idx}_{i}"
            bind_params[key] = cd
            placeholders.append(f"%({key})s")

        sql = f"""
SELECT
    V.Rd03_Ven_Cd AS [거래처코드],
    V.Rd03_Ven_Nm AS [거래처명]
FROM dbo.Rddbc030 AS V WITH (NOLOCK)
WHERE V.Rd03_Ven_Cd IN ({",".join(placeholders)})
"""
        measurement = get_active_dashboard_query_measurement()
        with dashboard_measurement_phase(
            measurement,
            source="sales",
            phase="sales_vendor_master_enrichment",
        ) if measurement is not None else nullcontext({}) as phase_state:
            df = query_to_df(sql, bind_params)
            if isinstance(phase_state, dict) and isinstance(df, pd.DataFrame):
                phase_state["result_rows"] = len(df)
                phase_state["result_cols"] = len(df.columns)
        if df is not None and not df.empty:
            frames.append(df)

    if not frames:
        return pd.DataFrame(columns=columns)

    out = pd.concat(frames, ignore_index=True)
    out["거래처코드"] = out["거래처코드"].fillna("").astype(str).str.strip()
    return out.drop_duplicates(subset=["거래처코드"], keep="first")


def _build_dashboard_monthly_common_predicates(
    params: Dict[str, Any],
    spec: Dict[str, str],
    *,
    supplier_bind_prefix: str,
    stock_bind_prefix: str,
    table_alias: str = "M",
) -> tuple[list[str], Dict[str, Any]]:
    """Build only the Dashboard monthly predicates shared by sales and purchase."""
    clauses: list[str] = []
    bind_params = apply_product_supplier_scope(params)
    p = spec["prefix"]
    a = table_alias

    if clean_text(bind_params.get("month_from")):
        _add_filter(clauses, f"{a}.{p}_Stock_YyMm >= %(month_from)s")
    if clean_text(bind_params.get("month_to")):
        _add_filter(clauses, f"{a}.{p}_Stock_YyMm <= %(month_to)s")

    if clean_text(bind_params.get("physic_cd")):
        _add_filter(clauses, f"{a}.{p}_Physic_Cd = %(physic_cd)s")
    _add_in_filter(
        clauses,
        bind_params,
        f"{a}.{p}_Physic_Cd",
        "order_product_code_fast",
        _clean_list_param(bind_params.get("order_product_code_list")),
    )

    supplier_scope_sql = build_product_supplier_scope_sql(
        bind_params, bind_params, product_code_sql=f"{a}.{p}_Physic_Cd", bind_prefix=supplier_bind_prefix
    )
    if supplier_scope_sql:
        _add_filter(clauses, supplier_scope_sql)

    stock_codes = _clean_list_param(bind_params.get("stock_cd_list"))
    if stock_codes:
        names: list[str] = []
        for i, cd in enumerate(stock_codes):
            key = f"{stock_bind_prefix}_{i}"
            bind_params[key] = clean_text(cd)
            names.append(f"%({key})s")
        _add_filter(clauses, f"{a}.{p}_Stock_Cd IN ({','.join(names)})")
    elif clean_text(bind_params.get("stock_cd")):
        bind_params["stock_cd"] = clean_text(bind_params.get("stock_cd"))
        _add_filter(clauses, f"{a}.{p}_Stock_Cd = %(stock_cd)s")

    if clean_text(bind_params.get("buy_cd")):
        _add_filter(clauses, f"{a}.{p}_Ven_Cd = %(buy_cd)s")

    return clauses, bind_params


def build_dashboard_product_dimension_scope_predicates(
    params: Dict[str, Any],
    bind_params: Dict[str, Any],
    *,
    product_alias: str,
) -> list[str]:
    """Build exact Dashboard product-dimension code-pair predicates once.

    The caller owns the product-master relation.  Keeping this separate from
    movement predicates lets compact projections share the same Gcode:Tcode
    contract as the established enriched Dashboard frame.
    """
    clauses: list[str] = []
    _add_dashboard_code_pair_filter(
        clauses,
        bind_params,
        gcode_sql=f"{product_alias}.Rd04_Physic_Group_Gcode",
        tcode_sql=f"{product_alias}.Rd04_Physic_Group",
        key="dashboard_product_group_list",
    )
    _add_dashboard_code_pair_filter(
        clauses,
        bind_params,
        gcode_sql=f"{product_alias}.Rd04_Physic_Di_Gcode",
        tcode_sql=f"{product_alias}.Rd04_Physic_Di",
        key="dashboard_product_di_list",
    )
    _add_dashboard_code_pair_filter(
        clauses,
        bind_params,
        gcode_sql=f"{product_alias}.Rd04_Physic_Tax_Gcode",
        tcode_sql=f"{product_alias}.Rd04_Physic_Tax",
        key="dashboard_product_class_list",
    )
    return clauses


def _build_dashboard_sales_branch_predicates(
    params: Dict[str, Any],
    spec: Dict[str, str],
    bind_params: Dict[str, Any],
    *,
    table_alias: str,
) -> list[str]:
    """Build the sales-only movement predicates after the shared scope."""
    p = spec["prefix"]
    clauses: list[str] = []
    _add_sales_io_scope_filter(
        clauses,
        bind_params,
        gcode_sql=f"{table_alias}.{p}_Io_Gu_Gcode",
        tcode_sql=f"{table_alias}.{p}_Io_Gu",
    )
    # Monthly stock tables contain inbound and outbound movements together.
    # Exact selection narrows the requested Tcodes; this guard preserves the
    # sales-source direction and prevents selected inbound Tcodes entering sales.
    _add_filter(clauses, f"LEFT({table_alias}.{p}_Io_Gu, 1) IN ({spec['out_prefixes']})")
    return clauses


def _build_monthly_fast_where(params: Dict[str, Any], spec: Dict[str, str]) -> tuple[str, Dict[str, Any]]:
    clauses, bind_params = _build_dashboard_monthly_common_predicates(
        params,
        spec,
        supplier_bind_prefix="fast_supplier",
        stock_bind_prefix="fast_stock_cd",
    )
    clauses.extend(
        _build_dashboard_sales_branch_predicates(
            params,
            spec,
            bind_params,
            table_alias="M",
        )
    )

    return ("\n  AND " + "\n  AND ".join(clauses)) if clauses else "", bind_params


def _get_sales_trend_monthly_df_fast(params: Optional[Dict[str, Any]] = None, source_mode: str = "monthly_book") -> pd.DataFrame:
    t0 = time.perf_counter()
    params = coalesce_params(params)
    params = _apply_month_or_date_params(params)

    spec = _monthly_spec(source_mode)
    p = spec["prefix"]
    where_sql, bind_params = _build_monthly_fast_where(params, spec)

    sql = f"""
SELECT
    LEFT(M.{p}_Stock_YyMm, 6) AS [기준월],
    M.{p}_Physic_Cd AS [제품코드],
    M.{p}_Ven_Cd AS [매입처코드],
    M.{p}_Stock_Apply_Cd AS [재고적용처코드],

    SUM(COALESCE(M.{p}_Out_Quantity, 0)) AS [출고수량],

    SUM(COALESCE(M.{p}_Out_Oquantity, 0)) AS [출고할증수량],

    SUM(COALESCE(M.{p}_Out_Supply_Price, 0)) AS [매출공급가액],

    SUM(COALESCE(M.{p}_Out_Tax_Price, 0)) AS [매출세액],

    SUM(COALESCE(M.{p}_Out_Supply_Price, 0) + COALESCE(M.{p}_Out_Tax_Price, 0)) AS [매출합계],

    SUM(
        CASE WHEN LEFT(M.{p}_Io_Gu, 1) = '6'
        THEN ABS(
            COALESCE(M.{p}_Out_Supply_Price, 0)
            + COALESCE(M.{p}_Out_Tax_Price, 0)
        )
        ELSE 0 END
    ) AS [매출반품금액],

    COUNT(*) AS [집계건수],
    COUNT(DISTINCT M.{p}_Ven_Cd) AS [매입처수],
    '{spec["title"]}' AS [분석자료원]

FROM {spec["table"]} AS M WITH (NOLOCK)

WHERE 1 = 1
{where_sql}

GROUP BY
    LEFT(M.{p}_Stock_YyMm, 6),
    M.{p}_Physic_Cd,
    M.{p}_Ven_Cd,
    M.{p}_Stock_Apply_Cd

ORDER BY
    M.{p}_Physic_Cd,
    LEFT(M.{p}_Stock_YyMm, 6),
    M.{p}_Ven_Cd
OPTION (RECOMPILE)
"""

    raw_df = query_to_df(sql, bind_params)
    t_monthly = time.perf_counter()
    if raw_df is None:
        raw_df = pd.DataFrame()

    product_code_count = int(raw_df["제품코드"].nunique()) if "제품코드" in raw_df.columns else 0
    vendor_codes: set[str] = set()
    if "매입처코드" in raw_df.columns:
        vendor_codes.update(raw_df["매입처코드"].fillna("").astype(str).str.strip().tolist())
    if "재고적용처코드" in raw_df.columns:
        vendor_codes.update(raw_df["재고적용처코드"].fillna("").astype(str).str.strip().tolist())
    vendor_codes.discard("")

    product_df = _load_monthly_product_master_for_codes(
        raw_df["제품코드"].fillna("").astype(str).str.strip().tolist()
        if "제품코드" in raw_df.columns
        else []
    )
    t_product = time.perf_counter()

    vendor_df = _load_monthly_vendor_names_for_codes(list(vendor_codes))
    t_vendor = time.perf_counter()

    merged = raw_df.copy()
    if product_df is not None and not product_df.empty:
        merged["제품코드"] = merged["제품코드"].fillna("").astype(str).str.strip()
        merged = merged.merge(product_df, on="제품코드", how="left")
    if vendor_df is not None and not vendor_df.empty:
        for col in ["매입처코드", "재고적용처코드"]:
            if col in merged.columns:
                merged[col] = merged[col].fillna("").astype(str).str.strip()
        merged = merged.merge(
            vendor_df.rename(columns={"거래처코드": "매입처코드", "거래처명": "매입처명"}),
            on="매입처코드",
            how="left",
        )
        merged = merged.merge(
            vendor_df.rename(columns={"거래처코드": "재고적용처코드", "거래처명": "재고적용처명"}),
            on="재고적용처코드",
            how="left",
        )

    final_cols = [
        "기준월",
        "제품코드",
        "제품명",
        "규격",
        "제조사코드",
        "제조사명",
        "제품그룹Gcode",
        "제품그룹코드",
        "제품그룹명",
        "제품구분Gcode",
        "제품구분코드",
        "제품구분명",
        "제품분류Gcode",
        "제품분류코드",
        "제품분류명",
        "매입처코드",
        "매입처명",
        "재고적용처코드",
        "재고적용처명",
        "출고수량",
        "출고할증수량",
        "매출공급가액",
        "매출세액",
        "매출합계",
        "매출반품금액",
        "집계건수",
        "매입처수",
        "분석자료원",
    ]
    for col in final_cols:
        if col not in merged.columns:
            merged[col] = ""
    merged = merged[final_cols]
    t_merge = time.perf_counter()

    df = _add_trend_columns(merged)
    df = _normalize_analytics_numeric_columns(df)
    t_done = time.perf_counter()
    log.info(
        "[analytics.sales_trend.fast_path] enabled=True source_mode=%s raw_rows=%s product_codes=%s vendor_codes=%s monthly_sql=%.3fs product_master=%.3fs vendor_master=%.3fs merge=%.3fs total=%.3fs",
        source_mode,
        0 if raw_df is None else len(raw_df),
        product_code_count,
        len(vendor_codes),
        t_monthly - t0,
        t_product - t_monthly,
        t_vendor - t_product,
        t_merge - t_vendor,
        t_done - t0,
    )
    return df


def _build_dashboard_purchase_vendor_where(params: Dict[str, Any], spec: Dict[str, str]) -> tuple[str, Dict[str, Any]]:
    """Build the purchase branch filters without changing the sales fast-path filters."""
    clauses, bind_params = _build_dashboard_monthly_common_predicates(
        params,
        spec,
        supplier_bind_prefix="purchase_supplier",
        stock_bind_prefix="dashboard_purchase_stock_cd",
    )
    return ("\n  AND " + "\n  AND ".join(clauses)) if clauses else "", bind_params


@dataclass(frozen=True)
class DashboardSalesPurchaseGrains:
    """Dashboard consumers' explicit grains derived from the legacy source frames.

    This is intentionally an in-memory contract.  The production SQL and the
    legacy ``sales_df`` remain untouched until the equality gate proves that a
    smaller transport shape preserves every downstream fact.
    """

    sales_product_month_df: pd.DataFrame
    manufacturer_vendor_df: pd.DataFrame
    purchase_product_vendor_df: pd.DataFrame
    purchase_product_month_df: pd.DataFrame
    purchase_diagnostics: Dict[str, int]


@dataclass(frozen=True)
class DashboardNarrowSalesPurchaseBundle:
    """Narrow, consumer-shaped Dashboard sales/purchase projections.

    This is deliberately an in-memory preparation contract.  It records the
    minimum typed frames a later DB-side implementation must return, without
    changing the current raw Dashboard source or its routing.
    """

    product_identity_df: pd.DataFrame
    product_month_sales_df: pd.DataFrame
    manufacturer_month_df: pd.DataFrame
    sales_month_total_df: pd.DataFrame
    purchase_month_total_df: pd.DataFrame
    purchase_diagnostics: Dict[str, int]
    sales_attrs: Dict[str, Any]
    sales_columns: tuple[str, ...]


def _dashboard_text_column(frame: pd.DataFrame, column: str) -> pd.Series:
    if column not in frame.columns:
        return pd.Series("", index=frame.index, dtype="object")
    return frame[column].fillna("").astype(str).str.strip()


def _dashboard_add_months(yyyymm: str, delta: int) -> str:
    value = str(yyyymm or "").strip()
    if len(value) != 6 or not value.isdigit():
        return ""
    year, month = int(value[:4]), int(value[4:])
    total = year * 12 + (month - 1) + int(delta)
    return f"{total // 12:04d}{(total % 12) + 1:02d}"


def build_dashboard_sales_purchase_grains(
    sales_df: pd.DataFrame | None,
    purchase_vendor_df: pd.DataFrame | None,
    *,
    evaluation_month: str,
    history_month_from: str,
) -> DashboardSalesPurchaseGrains:
    """Build typed Dashboard facts without changing the legacy source contract.

    Each projection deliberately follows the current consumers' grain.  This
    function is a preparation boundary for a later DB aggregation change; it
    does not issue SQL or alter ``source_call_count``.
    """

    sales_source = sales_df.copy() if isinstance(sales_df, pd.DataFrame) else pd.DataFrame()
    sales_text_columns = (
        "기준월", "제품코드", "제품명", "규격", "제조사코드", "제조사명",
        "제품그룹Gcode", "제품그룹코드", "제품그룹명", "제품구분Gcode", "제품구분코드", "제품구분명",
        "제품분류Gcode", "제품분류코드", "제품분류명", "매입처코드", "매입처명",
        "재고적용처코드", "재고적용처명", "분석자료원",
    )
    sales_numeric_columns = ("출고수량", "출고할증수량", "매출공급가액", "매출세액", "매출합계", "매출반품금액", "집계건수")
    for column in sales_text_columns:
        sales_source[column] = _dashboard_text_column(sales_source, column)
    for column in sales_numeric_columns:
        numeric_source = sales_source[column] if column in sales_source.columns else pd.Series(0.0, index=sales_source.index)
        sales_source[column] = pd.to_numeric(numeric_source, errors="coerce").fillna(0.0)

    sales_group_columns = [
        "기준월", "제품코드", "제품명", "규격", "제조사코드", "제조사명",
        "제품그룹Gcode", "제품그룹코드", "제품그룹명", "제품구분Gcode", "제품구분코드", "제품구분명",
        "제품분류Gcode", "제품분류코드", "제품분류명", "분석자료원",
    ]
    if sales_source.empty:
        sales_product_month_df = pd.DataFrame(columns=[*sales_group_columns, *sales_numeric_columns, "매입처수"])
        manufacturer_vendor_df = pd.DataFrame(columns=["제품코드", "제조사코드", "제조사명", "매입처코드"])
    else:
        sales_product_month_df = (
            sales_source.groupby(sales_group_columns, dropna=False, as_index=False)[list(sales_numeric_columns)]
            .sum()
        )
        vendor_counts = (
            sales_source.groupby(["기준월", "제품코드"], dropna=False)["매입처코드"]
            .nunique()
            .rename("매입처수")
            .reset_index()
        )
        sales_product_month_df = sales_product_month_df.merge(
            vendor_counts,
            on=["기준월", "제품코드"],
            how="left",
            validate="one_to_one",
        )
        manufacturer_vendor_df = (
            sales_source.loc[:, ["제품코드", "제조사코드", "제조사명", "매입처코드"]]
            .drop_duplicates()
            .sort_values(["제조사코드", "제조사명", "매입처코드", "제품코드"], kind="stable")
            .reset_index(drop=True)
        )

    purchase_columns = ["기준월", "제품코드", "매입처코드", "매입처명", "입고수량", "매입금액", "매입발생건수"]
    purchase_source = purchase_vendor_df.copy() if isinstance(purchase_vendor_df, pd.DataFrame) else pd.DataFrame()
    for column in purchase_columns:
        if column not in purchase_source.columns:
            purchase_source[column] = "" if column in purchase_columns[:4] else 0.0
    for column in purchase_columns[:4]:
        purchase_source[column] = _dashboard_text_column(purchase_source, column)
    numeric_invalid = pd.Series(False, index=purchase_source.index)
    for column in purchase_columns[4:]:
        raw = purchase_source[column]
        numeric = pd.to_numeric(raw, errors="coerce")
        numeric_invalid |= raw.notna() & raw.astype(str).str.strip().ne("") & numeric.isna()
        purchase_source[column] = numeric.fillna(0.0)

    product_missing = purchase_source["제품코드"].eq("")
    month_missing = purchase_source["기준월"].eq("")
    month_valid = purchase_source["기준월"].str.fullmatch(r"\d{6}", na=False)
    period_valid = (
        month_valid
        & purchase_source["기준월"].between(str(history_month_from or "000000"), str(evaluation_month or "999999"))
        & purchase_source["기준월"].lt(str(evaluation_month or ""))
    )
    classification = pd.Series("classified", index=purchase_source.index, dtype="object")
    classification.loc[product_missing] = "missing_product_code"
    classification.loc[classification.eq("classified") & month_missing] = "missing_month"
    classification.loc[classification.eq("classified") & numeric_invalid] = "invalid_numeric"
    classification.loc[classification.eq("classified") & ~period_valid] = "other_excluded"
    classified = purchase_source.loc[classification.eq("classified")].copy()
    if not classified.empty:
        classified["_positive_purchase"] = (classified["매입금액"] > 1e-9) | (classified["입고수량"] > 1e-9)
        recent_from = _dashboard_add_months(str(evaluation_month), -6)
        recent_to = _dashboard_add_months(str(evaluation_month), -1)
        recent_mask = classified["기준월"].between(recent_from, recent_to)
        classified["_recent_purchase_amount"] = classified["매입금액"].where(recent_mask, 0.0)
        classified["_recent_inbound_qty"] = classified["입고수량"].where(recent_mask, 0.0)
        classified["_recent_purchase_event_count"] = classified["매입발생건수"].where(recent_mask, 0.0)
        purchase_product_vendor_df = (
            classified.groupby(["제품코드", "매입처코드", "매입처명"], dropna=False, as_index=False)
            .agg(
                최근6완료월순매입금액=("_recent_purchase_amount", "sum"),
                최근6완료월순입고수량=("_recent_inbound_qty", "sum"),
                최근6완료월매입발생건수=("_recent_purchase_event_count", "sum"),
                지원기간순매입금액=("매입금액", "sum"),
                지원기간순입고수량=("입고수량", "sum"),
                지원기간매입발생건수=("매입발생건수", "sum"),
            )
        )
        positive = classified.loc[classified["_positive_purchase"]]
        if not positive.empty:
            keys = ["제품코드", "매입처코드", "매입처명"]
            latest = positive.groupby(keys, dropna=False)["기준월"].max().rename("지원기간최근매입월").reset_index()
            recent_latest = positive.loc[positive["기준월"].between(recent_from, recent_to)].groupby(keys, dropna=False)["기준월"].max().rename("최근6완료월최근매입월").reset_index()
            purchase_product_vendor_df = purchase_product_vendor_df.merge(latest, on=keys, how="left", validate="one_to_one")
            purchase_product_vendor_df = purchase_product_vendor_df.merge(recent_latest, on=keys, how="left", validate="one_to_one")
        else:
            purchase_product_vendor_df["지원기간최근매입월"] = ""
            purchase_product_vendor_df["최근6완료월최근매입월"] = ""
    else:
        purchase_product_vendor_df = pd.DataFrame(columns=["제품코드", "매입처코드", "매입처명"])

    trend_source = purchase_source.loc[purchase_source["기준월"].str.fullmatch(r"\d{6}", na=False)].copy()
    if trend_source.empty:
        purchase_product_month_df = pd.DataFrame(columns=["기준월", "제품코드", "매입금액", "입고수량", "매입발생건수"])
    else:
        purchase_product_month_df = (
            trend_source.groupby(["기준월", "제품코드"], dropna=False, as_index=False)[["매입금액", "입고수량", "매입발생건수"]]
            .sum()
        )
    diagnostics = {
        "purchase_source_rows": int(len(purchase_source)),
        "purchase_positive_rows": int(classified.get("_positive_purchase", pd.Series(dtype="bool")).sum()),
        "purchase_nonpositive_rows": int(len(classified) - classified.get("_positive_purchase", pd.Series(dtype="bool")).sum()),
        "purchase_unclassified_rows": int(classification.ne("classified").sum()),
        "missing_product_code_rows": int(classification.eq("missing_product_code").sum()),
        "missing_month_rows": int(classification.eq("missing_month").sum()),
        "invalid_numeric_rows": int(classification.eq("invalid_numeric").sum()),
        "other_excluded_rows": int(classification.eq("other_excluded").sum()),
    }
    return DashboardSalesPurchaseGrains(
        sales_product_month_df=sales_product_month_df,
        manufacturer_vendor_df=manufacturer_vendor_df,
        purchase_product_vendor_df=purchase_product_vendor_df,
        purchase_product_month_df=purchase_product_month_df,
        purchase_diagnostics=diagnostics,
    )


def _dashboard_normalized_manufacturer(value: Any) -> str:
    text = str(value or "").strip()
    return text if text else "제약사 미지정"


def build_dashboard_narrow_sales_purchase_bundle(
    sales_df: pd.DataFrame | None,
    purchase_vendor_df: pd.DataFrame | None,
    *,
    evaluation_month: str,
    history_month_from: str,
) -> DashboardNarrowSalesPurchaseBundle:
    """Derive production-shaped narrow frames from the legacy source frames.

    The function issues no SQL.  Its purpose is to make the future transport
    contract explicit and equality-testable before production routing changes.
    """

    legacy = build_dashboard_sales_purchase_grains(
        sales_df,
        purchase_vendor_df,
        evaluation_month=evaluation_month,
        history_month_from=history_month_from,
    )
    identity_columns = [
        "제품코드", "제품명", "규격", "제조사코드", "제조사명",
        "제품그룹Gcode", "제품그룹코드", "제품그룹명",
        "제품구분Gcode", "제품구분코드", "제품구분명",
        "제품분류Gcode", "제품분류코드", "제품분류명", "분석자료원",
    ]
    sales_source = sales_df.copy() if isinstance(sales_df, pd.DataFrame) else pd.DataFrame()
    for column in identity_columns:
        sales_source[column] = _dashboard_text_column(sales_source, column)
    sales_source["제품코드"] = _dashboard_text_column(sales_source, "제품코드")

    identity_key = "__dashboard_product_identity_id"
    if sales_source.empty:
        product_identity_df = pd.DataFrame(columns=[identity_key, *identity_columns, "매입처수"])
    else:
        identity_source = sales_source.loc[:, identity_columns].drop_duplicates(keep="first").copy()
        identity_source.insert(0, identity_key, [str(index) for index in range(len(identity_source))])
        vendor_counts = (
            sales_source.groupby(identity_columns, dropna=False)["매입처코드"]
            .nunique()
            .rename("매입처수")
            .reset_index()
        )
        product_identity_df = (
            identity_source
            .merge(
                vendor_counts,
                on=identity_columns,
                how="left",
                validate="one_to_one",
            )
            .sort_values(["제품코드", identity_key], kind="stable")
            .reset_index(drop=True)
        )

    sales_metric_columns = [
        "출고수량", "출고할증수량", "매출공급가액", "매출세액", "매출합계", "매출반품금액", "집계건수",
    ]
    product_month_sales_df = legacy.sales_product_month_df.merge(
        product_identity_df.loc[:, [identity_key, *identity_columns]],
        on=identity_columns,
        how="left",
        validate="many_to_one",
    ).reindex(columns=["기준월", "제품코드", identity_key, *sales_metric_columns]).copy()
    product_month_sales_df = product_month_sales_df.sort_values(
        ["제품코드", identity_key, "기준월"], kind="stable"
    ).reset_index(drop=True)

    manufacturer_source = legacy.sales_product_month_df.copy()
    manufacturer_source["제약사명"] = manufacturer_source.get(
        "제조사명", pd.Series("", index=manufacturer_source.index)
    ).map(_dashboard_normalized_manufacturer)
    if manufacturer_source.empty:
        manufacturer_month_df = pd.DataFrame(columns=[
            "제약사명", "기준월", "매출공급가액", "매출세액", "매출합계", "매출반품금액", "집계건수", "제품수", "매입처수",
        ])
    else:
        manufacturer_month_df = (
            manufacturer_source.groupby(["제약사명", "기준월"], dropna=False, as_index=False)
            .agg(
                매출공급가액=("매출공급가액", "sum"),
                매출세액=("매출세액", "sum"),
                매출합계=("매출합계", "sum"),
                매출반품금액=("매출반품금액", "sum"),
                집계건수=("집계건수", "sum"),
                제품수=("제품코드", "nunique"),
                매입처수=("매입처수", "sum"),
            )
            .sort_values(["제약사명", "기준월"], kind="stable")
            .reset_index(drop=True)
        )
        # Per-product month vendor counts are not additive.  Recompute the
        # normalized manufacturer/month distinct set from the authoritative
        # legacy rows while retaining the narrow product identity contract.
        vendor_source = sales_source.loc[:, ["기준월", "제품코드", "제조사명", "매입처코드"]].copy()
        vendor_source["제약사명"] = vendor_source["제조사명"].map(_dashboard_normalized_manufacturer)
        vendor_counts = (
            vendor_source.groupby(["제약사명", "기준월"], dropna=False)["매입처코드"]
            .nunique()
            .rename("매입처수")
            .reset_index()
        )
        manufacturer_month_df = manufacturer_month_df.drop(columns=["매입처수"]).merge(
            vendor_counts,
            on=["제약사명", "기준월"],
            how="left",
            validate="one_to_one",
        )

    sales_month_total_df = (
        product_month_sales_df.groupby("기준월", dropna=False, as_index=False)[["매출합계", "매출반품금액"]]
        .sum()
        .sort_values("기준월", kind="stable")
        .reset_index(drop=True)
        if not product_month_sales_df.empty
        else pd.DataFrame(columns=["기준월", "매출합계", "매출반품금액"])
    )
    purchase_month_total_df = (
        legacy.purchase_product_month_df.groupby("기준월", dropna=False, as_index=False)["매입금액"]
        .sum()
        .sort_values("기준월", kind="stable")
        .reset_index(drop=True)
        if not legacy.purchase_product_month_df.empty
        else pd.DataFrame(columns=["기준월", "매입금액"])
    )
    return DashboardNarrowSalesPurchaseBundle(
        product_identity_df=product_identity_df,
        product_month_sales_df=product_month_sales_df,
        manufacturer_month_df=manufacturer_month_df,
        sales_month_total_df=sales_month_total_df,
        purchase_month_total_df=purchase_month_total_df,
        purchase_diagnostics=dict(legacy.purchase_diagnostics),
        sales_attrs=dict(getattr(sales_df, "attrs", {}) or {}),
        sales_columns=tuple(sales_df.columns) if isinstance(sales_df, pd.DataFrame) else (),
    )


def adapt_dashboard_narrow_bundle_for_forecast(
    bundle: DashboardNarrowSalesPurchaseBundle,
) -> pd.DataFrame:
    """Return the bounded product-month input accepted by the existing forecast code."""

    frame = bundle.product_month_sales_df.merge(
        bundle.product_identity_df,
        on="__dashboard_product_identity_id",
        how="left",
        validate="many_to_one",
    )
    frame = frame.drop(columns=["제품코드_y", "__dashboard_product_identity_id"]).rename(columns={"제품코드_x": "제품코드"})
    source_columns = [
        column for column in bundle.sales_columns
        if column in frame.columns and column not in {"매입처코드", "매입처명", "재고적용처코드", "재고적용처명"}
    ]
    if "매입처수" not in source_columns:
        source_columns.append("매입처수")
    frame = frame.loc[:, source_columns]
    frame.attrs.update(bundle.sales_attrs)
    return frame


def adapt_dashboard_narrow_bundle_for_manufacturer(
    bundle: DashboardNarrowSalesPurchaseBundle,
) -> pd.DataFrame:
    """Mark normalized manufacturer-month aggregates for the existing service."""

    frame = bundle.manufacturer_month_df.copy()
    frame["제조사명"] = frame.get("제약사명", pd.Series("", index=frame.index))
    frame["__dashboard_narrow_manufacturer_month"] = True
    frame.attrs.update(bundle.sales_attrs)
    return frame


def adapt_dashboard_narrow_bundle_for_visual(
    bundle: DashboardNarrowSalesPurchaseBundle,
) -> pd.DataFrame:
    """Return the only purchase fields consumed by the visual trend."""

    return bundle.purchase_month_total_df.copy()


_DASHBOARD_PURCHASE_DIAGNOSTIC_COLUMNS = (
    "purchase_source_rows",
    "purchase_positive_rows",
    "purchase_nonpositive_rows",
    "purchase_unclassified_rows",
    "missing_product_code_rows",
    "missing_month_rows",
    "invalid_numeric_rows",
    "other_excluded_rows",
)


def build_dashboard_narrow_bundle_from_projections(
    product_identity_df: pd.DataFrame,
    sales_facts_df: pd.DataFrame,
    purchase_facts_df: pd.DataFrame,
    *,
    sales_attrs: Optional[Dict[str, Any]] = None,
) -> DashboardNarrowSalesPurchaseBundle:
    """Validate and assemble a DB-side narrow projection result.

    This is fail-closed by design: a missing projection or diagnostic field is
    a contract error, not a request to recreate a legacy raw frame.
    """

    identity_key = "__dashboard_product_identity_id"
    identity_columns = [
        identity_key, "제품코드", "제품명", "규격", "제조사코드", "제조사명",
        "제품그룹Gcode", "제품그룹코드", "제품그룹명",
        "제품구분Gcode", "제품구분코드", "제품구분명",
        "제품분류Gcode", "제품분류코드", "제품분류명", "분석자료원", "매입처수",
    ]
    sales_columns = [
        "projection_kind", "기준월", identity_key, "제품코드", "제약사명",
        "출고수량", "출고할증수량", "매출공급가액", "매출세액", "매출합계", "매출반품금액", "집계건수",
        "제품수", "매입처수",
    ]
    purchase_columns = ["projection_kind", "기준월", "매입금액", *_DASHBOARD_PURCHASE_DIAGNOSTIC_COLUMNS]
    for name, frame, columns in (
        ("product_identity", product_identity_df, identity_columns),
        ("sales_facts", sales_facts_df, sales_columns),
        ("purchase_facts", purchase_facts_df, purchase_columns),
    ):
        missing = [column for column in columns if column not in frame.columns]
        if missing:
            raise ValueError(f"dashboard narrow {name} missing columns: {missing}")

    identity = product_identity_df.loc[:, identity_columns].copy()
    if identity[identity_key].duplicated().any():
        raise ValueError("dashboard narrow product_identity has duplicate identity key")
    sales = sales_facts_df.loc[:, sales_columns].copy()
    purchase = purchase_facts_df.loc[:, purchase_columns].copy()
    product_month = sales.loc[sales["projection_kind"].eq("product_month_sales")].drop(columns=["projection_kind", "제약사명", "제품수", "매입처수"])
    product_month = product_month.reindex(columns=[
        "기준월", "제품코드", identity_key,
        "출고수량", "출고할증수량", "매출공급가액", "매출세액", "매출합계", "매출반품금액", "집계건수",
    ])
    manufacturer_month = sales.loc[sales["projection_kind"].eq("manufacturer_month")].drop(columns=["projection_kind", identity_key, "제품코드", "출고수량", "출고할증수량"])
    manufacturer_month = manufacturer_month.reindex(columns=[
        "제약사명", "기준월", "매출공급가액", "매출세액", "매출합계", "매출반품금액", "집계건수", "제품수", "매입처수",
    ])
    sales_month_total = sales.loc[
        sales["projection_kind"].eq("sales_month_total"),
        ["기준월", "매출합계", "매출반품금액"],
    ].copy()
    if len(product_month) + len(manufacturer_month) + len(sales_month_total) != len(sales):
        raise ValueError("dashboard narrow sales_facts has unknown projection_kind")

    purchase_month_total = purchase.loc[purchase["projection_kind"].eq("purchase_month_total"), ["기준월", "매입금액"]].copy()
    diagnostic_rows = purchase.loc[purchase["projection_kind"].eq("purchase_diagnostics")]
    if len(diagnostic_rows) != 1 or len(purchase_month_total) + len(diagnostic_rows) != len(purchase):
        raise ValueError("dashboard narrow purchase_facts must contain one diagnostics row and known kinds only")
    diagnostics: Dict[str, int] = {}
    for column in _DASHBOARD_PURCHASE_DIAGNOSTIC_COLUMNS:
        value = pd.to_numeric(diagnostic_rows.iloc[0][column], errors="coerce")
        diagnostics[column] = 0 if pd.isna(value) else int(value)
    source_columns = (
        "기준월", "제품코드", "제품명", "규격", "제조사코드", "제조사명",
        "제품그룹Gcode", "제품그룹코드", "제품그룹명", "제품구분Gcode", "제품구분코드", "제품구분명",
        "제품분류Gcode", "제품분류코드", "제품분류명", "출고수량", "출고할증수량",
        "매출공급가액", "매출세액", "매출합계", "매출반품금액", "집계건수", "매입처코드", "분석자료원",
    )
    return DashboardNarrowSalesPurchaseBundle(
        product_identity_df=identity,
        product_month_sales_df=product_month.sort_values(["제품코드", identity_key, "기준월"], kind="stable").reset_index(drop=True),
        manufacturer_month_df=manufacturer_month.sort_values(["제약사명", "기준월"], kind="stable").reset_index(drop=True),
        sales_month_total_df=sales_month_total.sort_values("기준월", kind="stable").reset_index(drop=True),
        purchase_month_total_df=purchase_month_total.sort_values("기준월", kind="stable").reset_index(drop=True),
        purchase_diagnostics=diagnostics,
        sales_attrs=dict(sales_attrs or {}),
        sales_columns=source_columns,
    )


def get_dashboard_sales_source_bundle(params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Load Dashboard sales and purchase-vendor candidates in one monthly SQL result.

    The normal public sales-trend API remains unchanged.  Dashboard alone splits
    the union result so purchase evidence cannot enter sales/forecast calculations.
    """
    t0 = time.perf_counter()
    params = coalesce_params(params)
    params = _apply_month_or_date_params(params)
    params = _apply_period_source_policy_params(params)
    source_policy = params.get("_period_source_policy") or {}
    source_mode = _resolve_source_mode(params)
    measurement = get_active_dashboard_query_measurement()

    # The compact representation is a source representation, not a Dashboard-only
    # shortcut.  Keeping selection here preserves the public bundle seam used by
    # callers and by injected regression fixtures.
    from app.services.dashboard_narrow_sales_candidate_service import (
        can_use_dashboard_narrow_sales_candidate,
        load_dashboard_narrow_sales_candidate,
    )

    candidate_allowed, representation_reason = can_use_dashboard_narrow_sales_candidate(params)
    log.info(
        "[analytics.dashboard_sales_representation] company_id=%s source_mode=%s evaluation_month=%s use_hybrid=%s "
        "product_group_count=%s product_di_count=%s product_class_count=%s exclude_product_group_count=%s "
        "exclude_product_di_count=%s exclude_product_class_count=%s candidate_allowed=%s representation_reason=%s",
        params.get("company_id") or "",
        source_mode,
        params.get("evaluation_month") or "",
        bool(source_policy.get("use_hybrid") or source_policy.get("use_hybrid_detail")),
        len(_clean_list_param(params.get("dashboard_product_group_list") or params.get("product_group_list"))),
        len(_clean_list_param(params.get("dashboard_product_di_list") or params.get("product_di_list"))),
        len(_clean_list_param(params.get("dashboard_product_class_list") or params.get("product_class_list"))),
        len(_clean_list_param(params.get("exclude_product_group_list"))),
        len(_clean_list_param(params.get("exclude_product_di_list"))),
        len(_clean_list_param(params.get("exclude_product_class_list"))),
        candidate_allowed,
        representation_reason,
    )
    if candidate_allowed:
        candidate = load_dashboard_narrow_sales_candidate(params)
        return {
            "narrow_bundle": candidate["bundle"],
            "vendor_relation_df": candidate.get("vendor_relation_df"),
            "perf": dict(candidate.get("perf") or {}),
            "representation": "narrow_monthly_v1",
            "representation_reason": representation_reason,
        }

    if source_mode not in {"monthly_book", "monthly_real"}:
        detail_params = dict(params)
        detail_params["_dashboard_skip_detail_row_trend"] = True
        detail_params["_dashboard_compact_detail"] = True
        sales_df = get_sales_trend_df(detail_params)
        return {
            "sales_df": sales_df,
            "purchase_vendor_df": pd.DataFrame(columns=["기준월", "제품코드", "매입처코드", "매입처명", "입고수량", "매입금액", "매입발생건수"]),
            "perf": {"purchase_source_sql_included": False, "purchase_source_rows": 0, "elapsed_ms": int((time.perf_counter() - t0) * 1000)},
            "representation": "legacy_row_bundle",
            "representation_reason": representation_reason,
        }

    spec = _monthly_spec(source_mode)
    p = spec["prefix"]
    sales_where, sales_bind = _build_monthly_fast_where(params, spec)
    purchase_where, purchase_bind = _build_dashboard_purchase_vendor_where(params, spec)
    bind_params = dict(sales_bind)
    for key, value in purchase_bind.items():
        if key not in bind_params:
            bind_params[key] = value

    real_mode = source_mode == "monthly_real"
    in_qty_expr = (
        f"CAST(ISNULL(M.{p}_In_Quantity, 0) AS FLOAT) + CAST(ISNULL(M.{p}_In_Oquantity, 0) AS FLOAT)"
        if real_mode
        else f"CAST(ISNULL(M.{p}_In_Quantity, 0) AS FLOAT)"
    )
    sql = f"""
SELECT
    'sales' AS [_dashboard_source_kind],
    LEFT(M.{p}_Stock_YyMm, 6) AS [기준월],
    M.{p}_Physic_Cd AS [제품코드],
    M.{p}_Ven_Cd AS [매입처코드],
    M.{p}_Stock_Apply_Cd AS [재고적용처코드],
    SUM(COALESCE(M.{p}_Out_Quantity, 0)) AS [출고수량],
    SUM(COALESCE(M.{p}_Out_Oquantity, 0)) AS [출고할증수량],
    SUM(COALESCE(M.{p}_Out_Supply_Price, 0)) AS [매출공급가액],
    SUM(COALESCE(M.{p}_Out_Tax_Price, 0)) AS [매출세액],
    SUM(COALESCE(M.{p}_Out_Supply_Price, 0) + COALESCE(M.{p}_Out_Tax_Price, 0)) AS [매출합계],
    SUM(CASE WHEN LEFT(M.{p}_Io_Gu, 1) = '6' THEN ABS(COALESCE(M.{p}_Out_Supply_Price, 0) + COALESCE(M.{p}_Out_Tax_Price, 0)) ELSE 0 END) AS [매출반품금액],
    COUNT(*) AS [집계건수],
    COUNT(DISTINCT M.{p}_Ven_Cd) AS [매입처수],
    CAST(0 AS FLOAT) AS [입고수량],
    CAST(0 AS FLOAT) AS [매입금액],
    CAST(0 AS INT) AS [매입발생건수],
    '{spec["title"]}' AS [분석자료원]
FROM {spec["table"]} AS M WITH (NOLOCK)
WHERE 1 = 1
{sales_where}
GROUP BY LEFT(M.{p}_Stock_YyMm, 6), M.{p}_Physic_Cd, M.{p}_Ven_Cd, M.{p}_Stock_Apply_Cd

UNION ALL

SELECT
    'purchase_vendor' AS [_dashboard_source_kind],
    LEFT(M.{p}_Stock_YyMm, 6) AS [기준월],
    M.{p}_Physic_Cd AS [제품코드],
    M.{p}_Ven_Cd AS [매입처코드],
    '' AS [재고적용처코드],
    CAST(0 AS FLOAT) AS [출고수량],
    CAST(0 AS FLOAT) AS [출고할증수량],
    CAST(0 AS FLOAT) AS [매출공급가액],
    CAST(0 AS FLOAT) AS [매출세액],
    CAST(0 AS FLOAT) AS [매출합계],
    CAST(0 AS FLOAT) AS [매출반품금액],
    CAST(0 AS INT) AS [집계건수],
    CAST(0 AS INT) AS [매입처수],
    SUM({in_qty_expr}) AS [입고수량],
    SUM(CAST(ISNULL(M.{p}_In_Supply_Price, 0) AS FLOAT)) AS [매입금액],
    SUM(CASE WHEN CAST(ISNULL(M.{p}_In_Supply_Price, 0) AS FLOAT) > 0 OR {in_qty_expr} > 0 THEN 1 ELSE 0 END) AS [매입발생건수],
    '{spec["title"]}' AS [분석자료원]
FROM {spec["table"]} AS M WITH (NOLOCK)
WHERE 1 = 1
{purchase_where}
GROUP BY LEFT(M.{p}_Stock_YyMm, 6), M.{p}_Physic_Cd, M.{p}_Ven_Cd
OPTION (RECOMPILE)
"""
    with dashboard_measurement_phase(
        measurement,
        source="sales",
        phase="sales_monthly_sql",
        source_mode=source_mode,
    ) if measurement is not None else nullcontext({}) as phase_state:
        raw_df = query_to_df(sql, bind_params)
        if isinstance(phase_state, dict) and isinstance(raw_df, pd.DataFrame):
            phase_state["result_rows"] = len(raw_df)
            phase_state["result_cols"] = len(raw_df.columns)
    t_sql = time.perf_counter()
    if raw_df is None:
        raw_df = pd.DataFrame()
    raw_bundle_rows = int(len(raw_df))
    t_branch_prepare = time.perf_counter()
    sales_raw = raw_df.loc[raw_df.get("_dashboard_source_kind", pd.Series(index=raw_df.index, dtype="object")).eq("sales")].copy()
    purchase_df = raw_df.loc[raw_df.get("_dashboard_source_kind", pd.Series(index=raw_df.index, dtype="object")).eq("purchase_vendor")].copy()
    branch_prepare_elapsed_ms = int((time.perf_counter() - t_branch_prepare) * 1000)
    if measurement is not None:
        measurement.add_phase(
            phase="sales_branch_prepare",
            source_name="sales",
            source_mode=source_mode,
            input_rows=raw_bundle_rows,
            result_rows=len(sales_raw),
            input_cols=len(raw_df.columns),
            result_cols=len(sales_raw.columns),
            elapsed_ms=branch_prepare_elapsed_ms,
            copy_occurred=True,
        )
        measurement.add_phase(
            phase="purchase_branch_prepare",
            source_name="sales",
            source_mode=source_mode,
            input_rows=raw_bundle_rows,
            result_rows=len(purchase_df),
            input_cols=len(raw_df.columns),
            result_cols=len(purchase_df.columns),
            elapsed_ms=0,
            copy_occurred=True,
        )

    t_code_normalize = time.perf_counter()
    for frame, code_columns in (
        (sales_raw, ("제품코드", "매입처코드", "재고적용처코드")),
        (purchase_df, ("제품코드", "매입처코드")),
    ):
        for col in code_columns:
            if col in frame.columns:
                frame[col] = frame[col].fillna("").astype(str).str.strip()
    code_normalize_elapsed_ms = int((time.perf_counter() - t_code_normalize) * 1000)
    if measurement is not None:
        measurement.add_phase(
            phase="code_normalize",
            source_name="sales",
            source_mode=source_mode,
            input_rows=len(sales_raw) + len(purchase_df),
            result_rows=len(sales_raw) + len(purchase_df),
            input_cols=max(len(sales_raw.columns), len(purchase_df.columns)),
            result_cols=max(len(sales_raw.columns), len(purchase_df.columns)),
            elapsed_ms=code_normalize_elapsed_ms,
            copy_occurred=False,
        )

    product_codes = sales_raw.get("제품코드", pd.Series(dtype="object"))
    product_codes = product_codes.loc[product_codes.ne("")].drop_duplicates().tolist()
    product_df = _load_monthly_product_master_for_codes(product_codes)
    vendor_codes: set[str] = set()
    for frame in (sales_raw, purchase_df):
        if "매입처코드" in frame.columns:
            vendor_codes.update(frame.loc[frame["매입처코드"].ne(""), "매입처코드"].drop_duplicates().tolist())
        if "재고적용처코드" in frame.columns:
            vendor_codes.update(frame.loc[frame["재고적용처코드"].ne(""), "재고적용처코드"].drop_duplicates().tolist())
    vendor_df = _load_monthly_vendor_names_for_codes(list(vendor_codes))

    t_sales_finalize = time.perf_counter()
    merged = sales_raw
    t_sales_merge = time.perf_counter()
    if not merged.empty and product_df is not None and not product_df.empty:
        merged = merged.merge(product_df, on="제품코드", how="left")
    if vendor_df is not None and not vendor_df.empty:
        purchase_vendor_names = vendor_df.rename(columns={"거래처코드": "매입처코드", "거래처명": "매입처명"})
        stock_vendor_names = vendor_df.rename(columns={"거래처코드": "재고적용처코드", "거래처명": "재고적용처명"})
        merged = merged.merge(purchase_vendor_names, on="매입처코드", how="left")
        merged = merged.merge(stock_vendor_names, on="재고적용처코드", how="left")
    merge_elapsed_ms = int((time.perf_counter() - t_sales_merge) * 1000)

    final_cols = [
        "기준월", "제품코드", "제품명", "규격", "제조사코드", "제조사명",
        "제품그룹Gcode", "제품그룹코드", "제품그룹명", "제품구분Gcode", "제품구분코드", "제품구분명",
        "제품분류Gcode", "제품분류코드", "제품분류명", "매입처코드", "매입처명", "재고적용처코드", "재고적용처명",
        "출고수량", "출고할증수량", "매출공급가액", "매출세액", "매출합계", "매출반품금액", "집계건수", "매입처수", "분석자료원",
    ]
    t_final_column_build = time.perf_counter()
    merged = merged.reindex(columns=final_cols, fill_value="")
    final_column_build_elapsed_ms = int((time.perf_counter() - t_final_column_build) * 1000)
    if measurement is not None:
        measurement.add_phase(
            phase="sales_merge",
            source_name="sales",
            source_mode=source_mode,
            input_rows=len(sales_raw),
            result_rows=len(merged),
            input_cols=len(sales_raw.columns),
            result_cols=len(merged.columns),
            elapsed_ms=merge_elapsed_ms,
            copy_occurred=True,
        )
        measurement.add_phase(
            phase="final_column_build",
            source_name="sales",
            source_mode=source_mode,
            input_rows=len(merged),
            result_rows=len(merged),
            input_cols=len(merged.columns),
            result_cols=len(final_cols),
            elapsed_ms=final_column_build_elapsed_ms,
            copy_occurred=True,
        )
    t_trend_columns = time.perf_counter()
    sales_df = _add_trend_columns(merged)
    trend_columns_elapsed_ms = int((time.perf_counter() - t_trend_columns) * 1000)
    t_normalize = time.perf_counter()
    # _add_trend_columns returns a new frame owned by this bundle, so a second
    # whole-frame copy here only increases the large monthly-bundle peak.
    sales_df = _normalize_analytics_numeric_columns(sales_df, copy=False)
    normalize_elapsed_ms = int((time.perf_counter() - t_normalize) * 1000)
    if measurement is not None:
        measurement.add_phase(
            phase="sales_trend_columns",
            source_name="sales",
            source_mode=source_mode,
            input_rows=len(merged),
            result_rows=len(sales_df),
            input_cols=len(merged.columns),
            result_cols=len(sales_df.columns),
            elapsed_ms=trend_columns_elapsed_ms,
            copy_occurred=True,
        )
        measurement.add_phase(
            phase="numeric_normalize",
            source_name="sales",
            source_mode=source_mode,
            input_rows=len(merged),
            result_rows=len(sales_df),
            input_cols=len(merged.columns),
            result_cols=len(sales_df.columns),
            elapsed_ms=normalize_elapsed_ms,
            copy_occurred=True,
        )
    t_current_detail_mix = time.perf_counter()
    sales_df = _apply_monthly_current_detail_mix(sales_df, params, source_mode=source_mode, source_policy=source_policy)
    current_detail_mix_elapsed_ms = int((time.perf_counter() - t_current_detail_mix) * 1000)
    if measurement is not None:
        measurement.add_phase(
            phase="sales_current_detail_mix",
            source_name="sales",
            source_mode=source_mode,
            input_rows=len(sales_df),
            result_rows=len(sales_df),
            input_cols=len(sales_df.columns),
            result_cols=len(sales_df.columns),
            elapsed_ms=current_detail_mix_elapsed_ms,
            copy_occurred=True,
        )
    sales_finalize_ms = int((time.perf_counter() - t_sales_finalize) * 1000)

    t_purchase_finalize = time.perf_counter()
    if vendor_df is not None and not vendor_df.empty and "매입처코드" in purchase_df.columns:
        purchase_df = purchase_df.merge(
            purchase_vendor_names,
            on="매입처코드",
            how="left",
        )
    purchase_cols = ["기준월", "제품코드", "매입처코드", "매입처명", "입고수량", "매입금액", "매입발생건수"]
    for col in purchase_cols:
        if col not in purchase_df.columns:
            purchase_df[col] = "" if col in {"기준월", "제품코드", "매입처코드", "매입처명"} else 0
    purchase_df = purchase_df.loc[:, purchase_cols].copy()
    for col in ("입고수량", "매입금액", "매입발생건수"):
        purchase_df.loc[:, col] = pd.to_numeric(purchase_df[col], errors="coerce").fillna(0)
    purchase_min_frame_ms = int((time.perf_counter() - t_purchase_finalize) * 1000)
    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    if measurement is not None:
        measurement.add_phase(
            phase="sales_bundle_finalize",
            source_name="sales",
            source_mode=source_mode,
            input_rows=len(sales_df) + len(purchase_df),
            result_rows=len(sales_df) + len(purchase_df),
            input_cols=len(sales_df.columns),
            result_cols=len(sales_df.columns),
            elapsed_ms=purchase_min_frame_ms,
            copy_occurred=True,
        )
    perf = {
        "purchase_source_sql_included": True,
        "source_scan_mode": "union_branches",
        "raw_bundle_rows": raw_bundle_rows,
        "sales_rows": int(len(sales_df)),
        "purchase_source_rows": int(len(purchase_df)),
        "sales_finalize_ms": sales_finalize_ms,
        "sales_merge_ms": merge_elapsed_ms,
        "sales_normalize_ms": normalize_elapsed_ms,
        "sales_current_detail_mix_ms": current_detail_mix_elapsed_ms,
        "purchase_min_frame_ms": purchase_min_frame_ms,
        "sql_ms": int((t_sql - t0) * 1000),
        "elapsed_ms": elapsed_ms,
    }
    sales_df.attrs.update(perf)
    log.info("[analytics.sales_io_scope] filter_mode=%s selected_count=%s gcode_applied=%s direction_guard_applied=True prefix_expansion=False", sales_bind.get("_sales_io_filter_mode", "legacy_broad_fallback"), int(sales_bind.get("_sales_io_selected_count") or 0), sales_bind.get("_sales_io_filter_mode") == "exact_selected")
    log.info("[analytics.sales_trend.dashboard_bundle] source_mode=%s source_scan_mode=%s raw_bundle_rows=%s sales_rows=%s purchase_source_rows=%s purchase_source_sql_included=True sql_ms=%s sales_finalize_ms=%s purchase_min_frame_ms=%s elapsed_ms=%s", source_mode, perf["source_scan_mode"], raw_bundle_rows, len(sales_df), len(purchase_df), perf["sql_ms"], sales_finalize_ms, purchase_min_frame_ms, elapsed_ms)
    return {
        "sales_df": sales_df,
        "purchase_vendor_df": purchase_df,
        "perf": perf,
        "representation": "legacy_row_bundle",
        "representation_reason": representation_reason,
    }


def get_sales_trend_monthly_df(params: Optional[Dict[str, Any]] = None, source_mode: str = "monthly_book") -> pd.DataFrame:
    params = coalesce_params(params)
    params = _apply_month_or_date_params(params)
    reason = _monthly_fast_path_reason(params, source_mode)
    if not reason:
        return _get_sales_trend_monthly_df_fast(params, source_mode=source_mode)

    log.info(
        "[analytics.sales_trend.fast_path] enabled=False reason=%s source_mode=%s",
        reason,
        source_mode,
    )
    return _get_sales_trend_monthly_df_legacy(params, source_mode=source_mode)


def _get_sales_trend_monthly_df_legacy(params: Optional[Dict[str, Any]] = None, source_mode: str = "monthly_book") -> pd.DataFrame:
    params = coalesce_params(params)
    params = _apply_month_or_date_params(params)

    spec = _monthly_spec(source_mode)
    p = spec["prefix"]
    a = spec["alias"]
    where_sql = _build_monthly_filters(params, spec)

    sql = f"""
SELECT
    LEFT({a}.{p}_Stock_YyMm, 6) AS 기준월,

    {a}.{p}_Physic_Cd AS 제품코드,
    Physic_Cd.Rd04_Physic_Nm AS 제품명,
    Physic_Cd.Rd04_Standard AS 규격,

    Physic_Cd.Rd04_Ven_Cd AS 제조사코드,
    Make_Ven.Rd03_Ven_Nm AS 제조사명,

    Physic_Cd.Rd04_Physic_Group_Gcode AS 제품그룹Gcode,
    Physic_Cd.Rd04_Physic_Group AS 제품그룹코드,
    Physic_Group_Nm.Rd01_Hnm AS 제품그룹명,
    Physic_Cd.Rd04_Physic_Di_Gcode AS 제품구분Gcode,
    Physic_Cd.Rd04_Physic_Di AS 제품구분코드,
    Physic_Di_Nm.Rd01_Hnm AS 제품구분명,
    Physic_Cd.Rd04_Physic_Tax_Gcode AS 제품분류Gcode,
    Physic_Cd.Rd04_Physic_Tax AS 제품분류코드,
    Physic_Tax_Nm.Rd01_Hnm AS 제품분류명,

    {a}.{p}_Ven_Cd AS 매입처코드,
    Buy_Ven.Rd03_Ven_Nm AS 매입처명,

    {a}.{p}_Stock_Apply_Cd AS 재고적용처코드,
    Stock_Apply.Rd03_Ven_Nm AS 재고적용처명,

    SUM(COALESCE({a}.{p}_Out_Quantity, 0)) AS 출고수량,

    SUM(COALESCE({a}.{p}_Out_Oquantity, 0)) AS 출고할증수량,

    SUM(COALESCE({a}.{p}_Out_Supply_Price, 0)) AS 매출공급가액,

    SUM(COALESCE({a}.{p}_Out_Tax_Price, 0)) AS 매출세액,

    SUM(COALESCE({a}.{p}_Out_Supply_Price, 0) + COALESCE({a}.{p}_Out_Tax_Price, 0)) AS 매출합계,

    SUM(
        CASE WHEN LEFT({a}.{p}_Io_Gu, 1) = '6'
        THEN ABS(
            COALESCE({a}.{p}_Out_Supply_Price, 0)
            + COALESCE({a}.{p}_Out_Tax_Price, 0)
        )
        ELSE 0 END
    ) AS 매출반품금액,

    COUNT(*) AS 집계건수,
    COUNT(DISTINCT {a}.{p}_Ven_Cd) AS 매입처수,

    '{spec["title"]}' AS 분석자료원

FROM {spec["table"]} AS {a} WITH (NOLOCK)

LEFT JOIN dbo.Rddbc040 AS Physic_Cd WITH (NOLOCK)
    ON {a}.{p}_Physic_Cd = Physic_Cd.Rd04_Physic_Cd

LEFT JOIN dbo.Rddbc030 AS Make_Ven WITH (NOLOCK)
    ON Physic_Cd.Rd04_Ven_Cd = Make_Ven.Rd03_Ven_Cd

LEFT JOIN dbo.Rddbc030 AS Buy_Ven WITH (NOLOCK)
    ON {a}.{p}_Ven_Cd = Buy_Ven.Rd03_Ven_Cd

LEFT JOIN dbo.Rddbc030 AS Stock_Apply WITH (NOLOCK)
    ON {a}.{p}_Stock_Apply_Cd = Stock_Apply.Rd03_Ven_Cd

LEFT JOIN dbo.Rddbc010 AS Physic_Group_Nm WITH (NOLOCK)
    ON Physic_Group_Nm.Rd01_Gcode = Physic_Cd.Rd04_Physic_Group_Gcode
   AND Physic_Group_Nm.Rd01_Tcode = Physic_Cd.Rd04_Physic_Group

LEFT JOIN dbo.Rddbc010 AS Physic_Di_Nm WITH (NOLOCK)
    ON Physic_Di_Nm.Rd01_Gcode = Physic_Cd.Rd04_Physic_Di_Gcode
   AND Physic_Di_Nm.Rd01_Tcode = Physic_Cd.Rd04_Physic_Di

LEFT JOIN dbo.Rddbc010 AS Physic_Tax_Nm WITH (NOLOCK)
    ON Physic_Tax_Nm.Rd01_Gcode = Physic_Cd.Rd04_Physic_Tax_Gcode
   AND Physic_Tax_Nm.Rd01_Tcode = Physic_Cd.Rd04_Physic_Tax

LEFT JOIN dbo.Rddbc010 AS Stock_Cd WITH (NOLOCK)
    ON {a}.{p}_Stock_Cd_Gcode = Stock_Cd.Rd01_Gcode
   AND {a}.{p}_Stock_Cd = Stock_Cd.Rd01_Tcode

WHERE 1 = 1
{where_sql}

GROUP BY
    LEFT({a}.{p}_Stock_YyMm, 6),

    {a}.{p}_Physic_Cd,
    Physic_Cd.Rd04_Physic_Nm,
    Physic_Cd.Rd04_Standard,

    Physic_Cd.Rd04_Ven_Cd,
    Make_Ven.Rd03_Ven_Nm,

    Physic_Cd.Rd04_Physic_Group_Gcode,
    Physic_Cd.Rd04_Physic_Group,
    Physic_Group_Nm.Rd01_Hnm,
    Physic_Cd.Rd04_Physic_Di_Gcode,
    Physic_Cd.Rd04_Physic_Di,
    Physic_Di_Nm.Rd01_Hnm,
    Physic_Cd.Rd04_Physic_Tax_Gcode,
    Physic_Cd.Rd04_Physic_Tax,
    Physic_Tax_Nm.Rd01_Hnm,

    {a}.{p}_Ven_Cd,
    Buy_Ven.Rd03_Ven_Nm,

    {a}.{p}_Stock_Apply_Cd,
    Stock_Apply.Rd03_Ven_Nm

ORDER BY
    제품코드,
    기준월,
    매입처코드
"""

    df = query_to_df(sql, params)
    if df is None:
        df = pd.DataFrame()

    df = _add_trend_columns(df)
    df = _normalize_analytics_numeric_columns(df)
    return df


def _build_sales_month_workforward_metrics(df: pd.DataFrame, params: Optional[Dict[str, Any]] = None) -> pd.DataFrame:
    if df is None or df.empty or "제품코드" not in df.columns or "기준월" not in df.columns:
        return pd.DataFrame()

    t0 = time.perf_counter()
    work = df.copy()
    work["기준월"] = work["기준월"].map(_parse_yyyymm)
    for col in ["출고수량", "매출합계"]:
        if col in work.columns:
            work[col] = pd.to_numeric(work[col], errors="coerce").fillna(0)
        else:
            work[col] = 0

    t_normalized = time.perf_counter()
    monthly = (
        work.groupby(["제품코드", "기준월"], dropna=False, as_index=False)[["출고수량", "매출합계"]]
        .sum()
        .sort_values(["제품코드", "기준월"])
        .reset_index(drop=True)
    )

    t_grouped = time.perf_counter()
    months = sorted({_parse_yyyymm(v) for v in monthly["기준월"].dropna().tolist()})
    completed_months, current_month, future_months = _split_sales_period_months(months, params)
    completed_set = set(completed_months)
    future_set = set(future_months)

    def _period_label(value: Any) -> str:
        m = _parse_yyyymm(value)
        if m in completed_set:
            return "완료월"
        if current_month and m == current_month:
            return "당월진행"
        if m in future_set:
            return "미래월"
        return "완료월"

    monthly_grp = monthly.groupby("제품코드", dropna=False)
    monthly["기간구분"] = monthly["기준월"].map(_period_label)
    monthly["전월대비수량"] = monthly_grp["출고수량"].diff().fillna(0)
    monthly["전월대비매출"] = monthly_grp["매출합계"].diff().fillna(0)
    monthly["_이전월매출"] = monthly_grp["매출합계"].shift(1)
    monthly["월시점 완료월수"] = monthly_grp.cumcount()
    monthly["월시점 완료월총매출"] = monthly_grp["매출합계"].cumsum().shift(1)
    monthly["월시점 완료월총매출"] = monthly["월시점 완료월총매출"].where(monthly["월시점 완료월수"] > 0, 0).fillna(0)
    monthly["월시점 완료월평균매출"] = (
        monthly["월시점 완료월총매출"] / monthly["월시점 완료월수"].replace(0, 1)
    ).where(monthly["월시점 완료월수"] > 0, 0)
    prev_nonzero_sales = monthly["_이전월매출"].fillna(0).ne(0).astype(int)
    monthly["월시점 매출발생월수"] = (
        prev_nonzero_sales.groupby(monthly["제품코드"], dropna=False).cumsum()
    )
    monthly["월시점 최근3개월평균매출"] = (
        monthly.groupby("제품코드", dropna=False)["_이전월매출"]
        .rolling(3, min_periods=1)
        .mean()
        .reset_index(level=0, drop=True)
        .fillna(0)
    )
    previous3_source = monthly.groupby("제품코드", dropna=False)["_이전월매출"].shift(3)
    monthly["월시점 직전3개월평균매출"] = (
        previous3_source.groupby(monthly["제품코드"], dropna=False)
        .rolling(3, min_periods=1)
        .mean()
        .reset_index(level=0, drop=True)
        .fillna(0)
    )
    monthly["월시점 최근6개월평균매출"] = (
        monthly.groupby("제품코드", dropna=False)["_이전월매출"]
        .rolling(6, min_periods=1)
        .mean()
        .reset_index(level=0, drop=True)
        .fillna(0)
    )
    monthly["최근3개월평균매출"] = monthly["월시점 최근3개월평균매출"]
    monthly["직전3개월평균매출"] = monthly["월시점 직전3개월평균매출"]
    monthly["최근6개월평균매출"] = monthly["월시점 최근6개월평균매출"]
    recent3_avg = monthly["월시점 최근3개월평균매출"]
    recent6_avg = monthly["월시점 최근6개월평균매출"]
    monthly["월시점 증감률"] = (
        recent3_avg.sub(recent6_avg)
        .div(recent6_avg.where(recent6_avg.abs().ge(1e-12), np.nan))
        .mul(100)
        .fillna(0)
    )
    prev_negative_seen = (
        monthly.assign(_neg=monthly["매출합계"].lt(0))
        .groupby("제품코드", dropna=False)["_neg"]
        .cummax()
        .shift(1)
    )
    monthly["_누계반품월여부"] = prev_negative_seen.eq(True) & monthly["월시점 완료월수"].gt(0)
    monthly["월시점 추세판정"] = _vectorized_trend_judge(
        monthly["월시점 완료월총매출"],
        recent3_avg,
        recent6_avg,
        monthly["_누계반품월여부"],
        previous3=monthly["월시점 직전3개월평균매출"],
        completed_count=monthly["월시점 완료월수"],
    )
    monthly["월시점 판정결과"] = monthly["월시점 추세판정"]
    monthly["추세판정"] = monthly["월시점 추세판정"]
    monthly["판정결과"] = monthly["월시점 판정결과"]
    monthly["월시점 실제매출"] = monthly["매출합계"]

    t_trend = time.perf_counter()
    projection_src = pd.DataFrame({
        "완료월총매출": monthly["월시점 완료월총매출"],
        "완료월수": monthly["월시점 완료월수"],
        "완료월평균매출": monthly["월시점 완료월평균매출"],
        "월평균매출": monthly["월시점 완료월평균매출"],
        "최근3개월평균매출": monthly["월시점 최근3개월평균매출"],
        "직전3개월평균매출": monthly["월시점 직전3개월평균매출"],
        "최근6개월평균매출": monthly["월시점 최근6개월평균매출"],
        "최근3개월증감률": monthly["월시점 증감률"],
        "매출발생월수": monthly["월시점 매출발생월수"],
        "추세판정": monthly["월시점 추세판정"],
    })
    projection_label, projection_rate, projection_sales, _ = _vectorized_forecast_projection(projection_src)
    if not projection_src.empty:
        monthly["월시점 예상기준"] = projection_label
        monthly["월시점 적용증감률"] = projection_rate
        monthly["월시점 예상매출"] = projection_sales
    else:
        monthly["월시점 예상기준"] = "자료부족"
        monthly["월시점 적용증감률"] = 0
        monthly["월시점 예상매출"] = 0
    monthly["월시점 예상대비차이"] = monthly["월시점 실제매출"] - monthly["월시점 예상매출"]
    monthly["월시점 잔여예상"] = (monthly["월시점 예상매출"] - monthly["월시점 실제매출"]).clip(lower=0)
    monthly["월시점 달성률"] = (
        monthly["월시점 실제매출"]
        .div(monthly["월시점 예상매출"].where(monthly["월시점 예상매출"].abs().ge(1e-12), np.nan))
        .mul(100)
        .fillna(0)
    )
    result = monthly.drop(columns=[c for c in ["_이전월매출", "_누계반품월여부"] if c in monthly.columns])
    t_finish = time.perf_counter()
    log.info(
        "[analytics.sales_workforward.perf] input_rows=%s monthly_rows=%s normalize=%.3fs group=%.3fs trend=%.3fs forecast=%.3fs total=%.3fs rowwise_apply=False",
        len(df),
        len(result),
        t_normalized - t0,
        t_grouped - t_normalized,
        t_trend - t_grouped,
        t_finish - t_trend,
        t_finish - t0,
    )
    return result


def _add_trend_columns(df: pd.DataFrame) -> pd.DataFrame:
    if df is None or df.empty:
        return df

    out = df.copy()

    num_cols = [
        "출고수량",
        "출고할증수량",
        "매출공급가액",
        "매출세액",
        "매출합계",
    ]

    for col in num_cols:
        if col in out.columns:
            out[col] = pd.to_numeric(out[col], errors="coerce").fillna(0)

    if "제품코드" not in out.columns or "기준월" not in out.columns:
        return out

    out["기준월"] = out["기준월"].map(_parse_yyyymm)
    out = out.sort_values(["제품코드", "기준월"]).reset_index(drop=True)
    monthly = _build_sales_month_workforward_metrics(out)
    derived_cols = [
        "기간구분",
        "전월대비수량",
        "전월대비매출",
        "최근3개월평균매출",
        "직전3개월평균매출",
        "최근6개월평균매출",
        "월시점 완료월수",
        "월시점 완료월평균매출",
        "월시점 최근3개월평균매출",
        "월시점 직전3개월평균매출",
        "월시점 최근6개월평균매출",
        "월시점 증감률",
        "월시점 추세판정",
        "월시점 판정결과",
        "월시점 실제매출",
        "월시점 예상기준",
        "월시점 적용증감률",
        "월시점 예상매출",
        "월시점 예상대비차이",
        "월시점 잔여예상",
        "월시점 달성률",
        "추세판정",
        "판정결과",
    ]
    out = out.drop(columns=[c for c in derived_cols if c in out.columns])
    if not monthly.empty:
        monthly_for_merge = monthly[["제품코드", "기준월"] + [c for c in derived_cols if c in monthly.columns]].copy()
        out = out.merge(
            monthly_for_merge,
            on=["제품코드", "기준월"],
            how="left",
            validate="many_to_one",
        )

    if "매출공급가액" in out.columns and "출고수량" in out.columns:
        supply = _numeric_series(out, "매출공급가액")
        qty = _numeric_series(out, "출고수량")
        out["평균공급단가"] = supply.div(qty.where(qty.ne(0), np.nan)).fillna(0)

    return out


def _month_point_trend_judge(row: pd.Series) -> str:
    completed_count = int(float(row.get("월시점 완료월수") or 0))
    if completed_count <= 0:
        return "자료부족"

    return _trend_judge(
        float(row.get("월시점 완료월총매출") or 0),
        float(row.get("월시점 최근3개월평균매출") or 0),
        float(row.get("월시점 최근6개월평균매출") or 0),
        bool(row.get("_누계반품월여부")),
        previous3=float(row.get("월시점 직전3개월평균매출") or 0),
    )


def _numeric_series(frame: pd.DataFrame, column: str) -> pd.Series:
    """Return one numeric Series without changing the caller's DataFrame."""
    if column not in frame.columns:
        return pd.Series(0.0, index=frame.index, dtype="float64")
    return pd.to_numeric(frame[column], errors="coerce").fillna(0.0)


def _vectorized_trend_judge(
    total_sales: pd.Series,
    recent3: pd.Series,
    recent6: pd.Series,
    has_negative_month: pd.Series,
    *,
    previous3: pd.Series | None = None,
    completed_count: pd.Series | None = None,
) -> pd.Series:
    """Vectorized form of _trend_judge with its existing decision order."""
    index = total_sales.index
    total = pd.to_numeric(total_sales, errors="coerce").fillna(0.0)
    r3 = pd.to_numeric(recent3, errors="coerce").fillna(0.0)
    r6 = pd.to_numeric(recent6, errors="coerce").fillna(0.0)
    prior3 = (
        pd.to_numeric(previous3, errors="coerce").fillna(0.0)
        if previous3 is not None
        else r6.mul(2.0).sub(r3)
    )
    negative = has_negative_month.fillna(False).astype(bool)
    values = np.full(len(index), "안정", dtype=object)

    # Later conditions deliberately do not overwrite an earlier, stricter one.
    no_history = (total <= 0) & (r6 <= 0) & (r3 <= 0)
    past_but_inactive = (total > 0) & (r6 <= 0) & (r3 <= 0)
    new_or_rising = (prior3 <= 0) & (r3 > 0)
    ratio = r3.div(r6.where(r6.ne(0), np.nan)).fillna(0.0)
    values[ratio.ge(1.15).to_numpy()] = "증가"
    values[ratio.le(0.85).to_numpy()] = "감소"
    values[new_or_rising.to_numpy()] = "신규/증가"
    values[past_but_inactive.to_numpy()] = "감소"
    values[no_history.to_numpy()] = "자료부족"
    values[(negative | total.lt(0)).to_numpy()] = "반품주의"
    if completed_count is not None:
        insufficient = pd.to_numeric(completed_count, errors="coerce").fillna(0).le(0)
        values[insufficient.to_numpy()] = "자료부족"
    return pd.Series(values, index=index, dtype="object")


def _vectorized_forecast_projection(
    frame: pd.DataFrame,
) -> tuple[pd.Series, pd.Series, pd.Series, pd.Series]:
    """Vectorized equivalent of forecast base, grade, and projection helpers."""
    index = frame.index
    recent3 = _numeric_series(frame, "최근3개월평균매출")
    recent6 = _numeric_series(frame, "최근6개월평균매출")
    previous3 = (
        _numeric_series(frame, "직전3개월평균매출")
        if "직전3개월평균매출" in frame.columns
        else recent6.mul(2.0).sub(recent3)
    )
    completed_avg = _numeric_series(frame, "완료월평균매출")
    average = _numeric_series(frame, "월평균매출")
    completed_total = _numeric_series(frame, "완료월총매출")
    total_sales = completed_total.where(completed_total.gt(0), _numeric_series(frame, "총매출액"))
    active_months = _numeric_series(frame, "매출발생월수")
    rate = _numeric_series(frame, "최근3개월증감률")
    judge = frame.get("추세판정", pd.Series("", index=index)).fillna("").astype(str).str.strip()

    base = pd.Series(0.0, index=index, dtype="float64")
    label = pd.Series("자료부족", index=index, dtype="object")
    for values, name in (
        (average, "월평균매출"),
        (completed_avg, "완료월평균매출"),
        (recent6, "최근6개월평균매출"),
        (recent3, "최근3개월평균매출"),
    ):
        mask = values.gt(0)
        base = base.where(~mask, values)
        label = label.where(~mask, name)

    grade = pd.Series("안정예상", index=index, dtype="object")
    avg_sales = completed_avg.where(completed_avg.ne(0), average)
    grade = grade.mask((avg_sales.gt(0)) & recent3.le(avg_sales * 0.75), "감소예상")
    grade = grade.mask((avg_sales.gt(0)) & recent3.ge(avg_sales * 1.15), "상승예상")
    grade = grade.mask(rate.le(-20), "감소예상")
    grade = grade.mask(rate.ge(20), "상승예상")
    grade = grade.mask(recent6.gt(0) & recent3.le(0), "감소예상")
    grade = grade.mask(previous3.le(0) & recent3.gt(0), "신규확인")
    grade = grade.mask(active_months.le(1), "자료부족")
    grade = grade.mask(total_sales.le(0), "자료부족")
    grade = grade.mask(judge.eq("반품주의") | total_sales.lt(0), "반품주의")

    adjusted_rate_pct = rate.div(100.0).clip(lower=-0.30, upper=0.30).mul(0.5).mul(100.0)
    next_month = base.mul(1.0 + adjusted_rate_pct.div(100.0)).clip(lower=0)
    next_month = next_month.where(~grade.isin({"반품주의", "자료부족"}), base.clip(lower=0))
    return label, adjusted_rate_pct, next_month, grade


def get_dashboard_sales_transaction_dates(
    params: Optional[Dict[str, Any]] = None,
    *,
    date_from: str,
    date_to: str,
) -> pd.DataFrame:
    """Return only scoped normal-sales date candidates for Dashboard cycles.

    The predicate builder is the existing sales-detail contract.  This keeps
    IO, supplier scope, product, customer, and location conditions identical
    to Dashboard sales facts while avoiding detail amounts or display columns.
    """
    query_params = coalesce_params(params)
    query_params["date_from"] = str(date_from)
    query_params["date_to"] = str(date_to)
    where_sql = _build_filters(query_params)
    sql = f"""
SELECT DISTINCT
    Out_Put.Rd12_Out_YyMmDd AS trade_date,
    Out_Put.Rd12_Io_Gu AS io_code
FROM dbo.Rddbc120 AS Out_Put
LEFT JOIN dbo.Rddbc030 AS Ven_Cd
    ON Out_Put.Rd12_Ven_Cd = Ven_Cd.Rd03_Ven_Cd
LEFT JOIN dbo.Rddbc030 AS In_Ven_Cd
    ON Out_Put.Rd12_In_Ven_Cd = In_Ven_Cd.Rd03_Ven_Cd
LEFT JOIN dbo.Rddbc030 AS Real_Ven_Cd
    ON Out_Put.Rd12_Real_Ven_Cd = Real_Ven_Cd.Rd03_Ven_Cd
LEFT JOIN dbo.Rddbc040 AS Physic_Cd
    ON Out_Put.Rd12_Physic_Cd = Physic_Cd.Rd04_Physic_Cd
LEFT JOIN dbo.Rddbc030 AS Make_Ven
    ON Physic_Cd.Rd04_Ven_Cd = Make_Ven.Rd03_Ven_Cd
LEFT JOIN dbo.Rddbc010 AS Physic_Group_Nm
    ON Physic_Group_Nm.Rd01_Gcode = Physic_Cd.Rd04_Physic_Group_Gcode
   AND Physic_Group_Nm.Rd01_Tcode = Physic_Cd.Rd04_Physic_Group
LEFT JOIN dbo.Rddbc010 AS Physic_Di_Nm
    ON Physic_Di_Nm.Rd01_Gcode = Physic_Cd.Rd04_Physic_Di_Gcode
   AND Physic_Di_Nm.Rd01_Tcode = Physic_Cd.Rd04_Physic_Di
LEFT JOIN dbo.Rddbc010 AS Physic_Gu_Nm
    ON Physic_Gu_Nm.Rd01_Gcode = Physic_Cd.Rd04_Physic_Tax_Gcode
   AND Physic_Gu_Nm.Rd01_Tcode = Physic_Cd.Rd04_Physic_Tax
LEFT JOIN dbo.Rddbc010 AS Stock_Cd
    ON Out_Put.Rd12_Stock_Cd_Gcode = Stock_Cd.Rd01_Gcode
   AND Out_Put.Rd12_Stock_Cd = Stock_Cd.Rd01_Tcode
LEFT JOIN dbo.Rddbc060 AS Sales_Man
    ON Out_Put.Rd12_Sales_Man = Sales_Man.Rd06_User_Cd
LEFT JOIN dbo.Rddbc021 AS Road1
    ON LTRIM(RTRIM(Road1.Rd021_RoadCd)) = LTRIM(RTRIM(Ven_Cd.Rd03_RoadCd))
   AND LTRIM(RTRIM(Road1.Rd021_DongSeq)) = LTRIM(RTRIM(Ven_Cd.Rd03_DongSeq))
WHERE 1 = 1
{where_sql}
"""
    df = query_to_df(sql, query_params)
    if df is None:
        return pd.DataFrame(columns=["trade_date", "io_code"])
    return df.reindex(columns=["trade_date", "io_code"])


def get_sales_trend_detail_df(params: Optional[Dict[str, Any]] = None) -> pd.DataFrame:
    params = coalesce_params(params)
    params = _apply_month_or_date_params(params)

    where_sql = _build_filters(params)
    compact = bool(params.get("_dashboard_compact_detail"))
    customer_select = "" if compact else "Out_Put.Rd12_Ven_Cd AS 거래처코드, Ven_Cd.Rd03_Ven_Nm AS 거래처명,"
    region_select = "" if compact else "Road1.Rd021_Sido AS 시도명, Road1.Rd021_Gugun AS 시구군명, Road1.Rd021_DongNm AS 법정읍면동명,"
    customer_group = "" if compact else "Out_Put.Rd12_Ven_Cd, Ven_Cd.Rd03_Ven_Nm,"
    region_group = "" if compact else ", Road1.Rd021_Sido, Road1.Rd021_Gugun, Road1.Rd021_DongNm"
    customer_count = "" if compact else ", COUNT(DISTINCT Out_Put.Rd12_Ven_Cd) AS 거래처수"
    order_sql = "매입처코드" if compact else "거래처코드"

    sql = f"""
SELECT
    LEFT(Out_Put.Rd12_Out_YyMmDd, 6) AS 기준월,

    Out_Put.Rd12_Physic_Cd AS 제품코드,
    Physic_Cd.Rd04_Physic_Nm AS 제품명,
    Physic_Cd.Rd04_Standard AS 규격,

    Physic_Cd.Rd04_Ven_Cd AS 제조사코드,
    Make_Ven.Rd03_Ven_Nm AS 제조사명,

    Physic_Cd.Rd04_Physic_Group_Gcode AS 제품그룹Gcode,
    Physic_Cd.Rd04_Physic_Group AS 제품그룹코드,
    Physic_Group_Nm.Rd01_Hnm AS 제품그룹명,
    Physic_Cd.Rd04_Physic_Di_Gcode AS 제품구분Gcode,
    Physic_Cd.Rd04_Physic_Di AS 제품구분코드,
    Physic_Di_Nm.Rd01_Hnm AS 제품구분명,
    Physic_Cd.Rd04_Physic_Tax_Gcode AS 제품분류Gcode,
    Physic_Cd.Rd04_Physic_Tax AS 제품분류코드,
    Physic_Tax_Nm.Rd01_Hnm AS 제품분류명,

    {customer_select}

    Out_Put.Rd12_In_Ven_Cd AS 매입처코드,
    In_Ven_Cd.Rd03_Ven_Nm AS 매입처명,

    {region_select}

    SUM(COALESCE(Out_Put.Rd12_Quantity, 0)) AS 출고수량,

    SUM(COALESCE(Out_Put.Rd12_Oquantity, 0)) AS 출고할증수량,

    SUM(COALESCE(Out_Put.Rd12_Fin_Supply_Price, Out_Put.Rd12_Supply_Price, 0)) AS 매출공급가액,

    SUM(COALESCE(Out_Put.Rd12_Fin_Tax_Price, Out_Put.Rd12_Tax_Price, 0)) AS 매출세액,

    SUM(
        COALESCE(Out_Put.Rd12_Fin_Supply_Price, Out_Put.Rd12_Supply_Price, 0)
        + COALESCE(Out_Put.Rd12_Fin_Tax_Price, Out_Put.Rd12_Tax_Price, 0)
    ) AS 매출합계,

    SUM(
        CASE WHEN LEFT(Out_Put.Rd12_Io_Gu, 1) = '6'
        THEN ABS(
            COALESCE(Out_Put.Rd12_Fin_Supply_Price, Out_Put.Rd12_Supply_Price, 0)
            + COALESCE(Out_Put.Rd12_Fin_Tax_Price, Out_Put.Rd12_Tax_Price, 0)
        )
        ELSE 0 END
    ) AS 매출반품금액,

    COUNT(*) AS 출고건수{customer_count}

FROM dbo.Rddbc120 AS Out_Put WITH (NOLOCK)

LEFT JOIN dbo.Rddbc030 AS Ven_Cd WITH (NOLOCK)
    ON Out_Put.Rd12_Ven_Cd = Ven_Cd.Rd03_Ven_Cd

LEFT JOIN dbo.Rddbc030 AS In_Ven_Cd WITH (NOLOCK)
    ON Out_Put.Rd12_In_Ven_Cd = In_Ven_Cd.Rd03_Ven_Cd

LEFT JOIN dbo.Rddbc030 AS Real_Ven_Cd WITH (NOLOCK)
    ON Out_Put.Rd12_Real_Ven_Cd = Real_Ven_Cd.Rd03_Ven_Cd

LEFT JOIN dbo.Rddbc040 AS Physic_Cd WITH (NOLOCK)
    ON Out_Put.Rd12_Physic_Cd = Physic_Cd.Rd04_Physic_Cd

LEFT JOIN dbo.Rddbc030 AS Make_Ven WITH (NOLOCK)
    ON Physic_Cd.Rd04_Ven_Cd = Make_Ven.Rd03_Ven_Cd

LEFT JOIN dbo.Rddbc010 AS Physic_Group_Nm WITH (NOLOCK)
    ON Physic_Group_Nm.Rd01_Gcode = Physic_Cd.Rd04_Physic_Group_Gcode
   AND Physic_Group_Nm.Rd01_Tcode = Physic_Cd.Rd04_Physic_Group

LEFT JOIN dbo.Rddbc010 AS Physic_Di_Nm WITH (NOLOCK)
    ON Physic_Di_Nm.Rd01_Gcode = Physic_Cd.Rd04_Physic_Di_Gcode
   AND Physic_Di_Nm.Rd01_Tcode = Physic_Cd.Rd04_Physic_Di

LEFT JOIN dbo.Rddbc010 AS Physic_Tax_Nm WITH (NOLOCK)
    ON Physic_Tax_Nm.Rd01_Gcode = Physic_Cd.Rd04_Physic_Tax_Gcode
   AND Physic_Tax_Nm.Rd01_Tcode = Physic_Cd.Rd04_Physic_Tax

LEFT JOIN dbo.Rddbc010 AS Stock_Cd WITH (NOLOCK)
    ON Out_Put.Rd12_Stock_Cd_Gcode = Stock_Cd.Rd01_Gcode
   AND Out_Put.Rd12_Stock_Cd = Stock_Cd.Rd01_Tcode

LEFT JOIN dbo.Rddbc060 AS Sales_Man WITH (NOLOCK)
    ON Out_Put.Rd12_Sales_Man = Sales_Man.Rd06_User_Cd

LEFT JOIN dbo.Rddbc021 AS Road1 WITH (NOLOCK)
    ON LTRIM(RTRIM(Road1.Rd021_RoadCd)) = LTRIM(RTRIM(Ven_Cd.Rd03_RoadCd))
   AND LTRIM(RTRIM(Road1.Rd021_DongSeq)) = LTRIM(RTRIM(Ven_Cd.Rd03_DongSeq))

WHERE 1 = 1
{where_sql}

GROUP BY
    LEFT(Out_Put.Rd12_Out_YyMmDd, 6),

    Out_Put.Rd12_Physic_Cd,
    Physic_Cd.Rd04_Physic_Nm,
    Physic_Cd.Rd04_Standard,

    Physic_Cd.Rd04_Ven_Cd,
    Make_Ven.Rd03_Ven_Nm,

    Physic_Cd.Rd04_Physic_Group_Gcode,
    Physic_Cd.Rd04_Physic_Group,
    Physic_Group_Nm.Rd01_Hnm,
    Physic_Cd.Rd04_Physic_Di_Gcode,
    Physic_Cd.Rd04_Physic_Di,
    Physic_Di_Nm.Rd01_Hnm,
    Physic_Cd.Rd04_Physic_Tax_Gcode,
    Physic_Cd.Rd04_Physic_Tax,
    Physic_Tax_Nm.Rd01_Hnm,

    {customer_group}

    Out_Put.Rd12_In_Ven_Cd,
    In_Ven_Cd.Rd03_Ven_Nm
    {region_group}

ORDER BY
    제품코드,
    기준월,
    {order_sql}
"""

    df = query_to_df(sql, params)

    if df is None:
        df = pd.DataFrame()

    if not params.get("_dashboard_skip_detail_row_trend"):
        df = _add_trend_columns(df)
    df = _normalize_analytics_numeric_columns(df)
    return df


def get_outbound_customer_counts_df(params: Optional[Dict[str, Any]] = None) -> pd.DataFrame:
    """Return the exact detail-query customer authority at product grain.

    Order calculation only consumes the distinct current-month customer count.
    Aggregating that projection in SQL avoids transferring and regrouping the
    full product/customer detail frame while retaining the established filters.
    """
    params = _apply_month_or_date_params(coalesce_params(params))
    requested_codes = _clean_list_param(params.get("order_product_code_list"))
    safe_bind_limit = SQL_SERVER_PARAMETER_LIMIT - SQL_PARAMETER_SAFETY_MARGIN
    full_authority_post_filter = len(requested_codes) > safe_bind_limit
    query_params = dict(params)
    if full_authority_post_filter:
        query_params["order_product_code_list"] = []
    where_sql = _build_filters(query_params)
    capture = bool(params.get("_order_capture_paid_sales"))
    # The dimension joins are filters; they must not multiply transaction quantities.
    extra = "" if not capture else """,
    SUM(Out_Put.Rd12_Quantity) AS [당월 유상수량],
    MAX(CASE WHEN Out_Put.Rd12_Quantity > 0 THEN 1 ELSE 0 END) AS [당월 유상발생],
    SUM(CASE WHEN Out_Put.Rd12_Out_YyMmDd <= %(completed_through)s
             THEN Out_Put.Rd12_Quantity ELSE 0 END) AS [완료일 유상수량],
    COUNT_BIG(*) - COUNT_BIG(Out_Put.Rd12_Quantity) AS [유상수량 결측건수]"""
    sql = f"""
SELECT
    LTRIM(RTRIM(Out_Put.Rd12_Physic_Cd)) AS [제품코드],
    COUNT(DISTINCT NULLIF(LTRIM(RTRIM(Out_Put.Rd12_Ven_Cd)), '')) AS [거래처수]{extra}
FROM dbo.Rddbc120 AS Out_Put WITH (NOLOCK)
WHERE EXISTS (SELECT 1 FROM (VALUES (1)) AS scope_row(n)
LEFT JOIN dbo.Rddbc030 AS Ven_Cd WITH (NOLOCK)
    ON Out_Put.Rd12_Ven_Cd = Ven_Cd.Rd03_Ven_Cd
LEFT JOIN dbo.Rddbc030 AS In_Ven_Cd WITH (NOLOCK)
    ON Out_Put.Rd12_In_Ven_Cd = In_Ven_Cd.Rd03_Ven_Cd
LEFT JOIN dbo.Rddbc030 AS Real_Ven_Cd WITH (NOLOCK)
    ON Out_Put.Rd12_Real_Ven_Cd = Real_Ven_Cd.Rd03_Ven_Cd
LEFT JOIN dbo.Rddbc040 AS Physic_Cd WITH (NOLOCK)
    ON Out_Put.Rd12_Physic_Cd = Physic_Cd.Rd04_Physic_Cd
LEFT JOIN dbo.Rddbc030 AS Make_Ven WITH (NOLOCK)
    ON Physic_Cd.Rd04_Ven_Cd = Make_Ven.Rd03_Ven_Cd
LEFT JOIN dbo.Rddbc010 AS Physic_Group_Nm WITH (NOLOCK)
    ON Physic_Group_Nm.Rd01_Gcode = Physic_Cd.Rd04_Physic_Group_Gcode
   AND Physic_Group_Nm.Rd01_Tcode = Physic_Cd.Rd04_Physic_Group
LEFT JOIN dbo.Rddbc010 AS Physic_Di_Nm WITH (NOLOCK)
    ON Physic_Di_Nm.Rd01_Gcode = Physic_Cd.Rd04_Physic_Di_Gcode
   AND Physic_Di_Nm.Rd01_Tcode = Physic_Cd.Rd04_Physic_Di
LEFT JOIN dbo.Rddbc010 AS Physic_Tax_Nm WITH (NOLOCK)
    ON Physic_Tax_Nm.Rd01_Gcode = Physic_Cd.Rd04_Physic_Tax_Gcode
   AND Physic_Tax_Nm.Rd01_Tcode = Physic_Cd.Rd04_Physic_Tax
LEFT JOIN dbo.Rddbc010 AS Stock_Cd WITH (NOLOCK)
    ON Out_Put.Rd12_Stock_Cd_Gcode = Stock_Cd.Rd01_Gcode
   AND Out_Put.Rd12_Stock_Cd = Stock_Cd.Rd01_Tcode
LEFT JOIN dbo.Rddbc060 AS Sales_Man WITH (NOLOCK)
    ON Out_Put.Rd12_Sales_Man = Sales_Man.Rd06_User_Cd
LEFT JOIN dbo.Rddbc021 AS Road1 WITH (NOLOCK)
    ON LTRIM(RTRIM(Road1.Rd021_RoadCd)) = LTRIM(RTRIM(Ven_Cd.Rd03_RoadCd))
   AND LTRIM(RTRIM(Road1.Rd021_DongSeq)) = LTRIM(RTRIM(Ven_Cd.Rd03_DongSeq))
WHERE 1 = 1
{where_sql}
)
GROUP BY LTRIM(RTRIM(Out_Put.Rd12_Physic_Cd))
"""
    result = query_to_df(sql, query_params)
    if result is None:
        return pd.DataFrame(columns=["제품코드", "거래처수"])
    extra_cols = ["당월 유상수량", "당월 유상발생", "완료일 유상수량", "유상수량 결측건수"]
    verified = capture and set(extra_cols).issubset(result.columns)
    result = result.reindex(columns=["제품코드", "거래처수"] + (extra_cols if verified else [])).copy()
    result["제품코드"] = result["제품코드"].fillna("").astype(str).str.strip()
    result["거래처수"] = pd.to_numeric(result["거래처수"], errors="coerce").fillna(0).astype(int)
    if full_authority_post_filter:
        result = result.loc[result["제품코드"].isin(set(requested_codes))].copy()
    result.attrs["order_product_scope_mode"] = (
        "full_authority_post_filter" if full_authority_post_filter else "bounded_product_in"
        if requested_codes else "full_authority"
    )
    result.attrs["order_product_scope_count"] = len(requested_codes)
    result.attrs["paid_sales_complete"] = verified
    return result


def _apply_monthly_current_detail_mix(
    monthly_df: pd.DataFrame,
    params: Dict[str, Any],
    *,
    source_mode: str,
    source_policy: Optional[Dict[str, Any]] = None,
) -> pd.DataFrame:
    """
    월중 종료일 조회에서 완료월은 월집계, 종료월은 출고상세로 교체한다.

    월집계의 종료월 행과 상세 종료월 행을 더하면 중복 집계되므로,
    종료월 월집계 행은 제거하고 Rddbc120의 1일~date_to 집계만 붙인다.
    """
    if monthly_df is None or monthly_df.empty:
        return monthly_df

    policy = source_policy or params.get("_period_source_policy") or _resolve_period_source_policy(params)
    if not policy.get("use_hybrid"):
        return monthly_df

    date_to = str(policy.get("effective_date_to") or "")
    if not date_to:
        return monthly_df

    end_month = date_to[:6]
    detail_params = dict(params)
    detail_params["source_mode"] = "detail"
    detail_params["date_from"] = f"{end_month}01"
    detail_params["date_to"] = date_to
    detail_params["month_from"] = end_month
    detail_params["month_to"] = end_month
    detail_df = get_sales_trend_detail_df(detail_params)

    work = monthly_df.copy()
    if "기준월" in work.columns:
        work["_기준월_정규화"] = work["기준월"].map(_parse_yyyymm)
        work = work[work["_기준월_정규화"] != end_month].drop(columns=["_기준월_정규화"])

    if detail_df is not None and not detail_df.empty:
        detail_df = detail_df.copy()
        detail_df["분석자료원"] = "출고상세(Rddbc120)"
        for col in work.columns:
            if col not in detail_df.columns:
                detail_df[col] = ""
        for col in detail_df.columns:
            if col not in work.columns:
                work[col] = ""
        mixed = pd.concat([work, detail_df[work.columns]], ignore_index=True, sort=False)
    else:
        mixed = work

    if mixed.empty:
        return mixed

    mixed = _add_trend_columns(mixed)
    mixed = _normalize_analytics_numeric_columns(mixed)
    mixed.attrs.update(monthly_df.attrs)
    mixed.attrs["mixed_current_month_detail"] = True
    mixed.attrs["mixed_current_month"] = end_month
    mixed.attrs["source_label_completed"] = _source_label(source_mode)
    mixed.attrs["source_label_current"] = "출고상세(Rddbc120)"
    return mixed

def get_sales_trend_df(params: Optional[Dict[str, Any]] = None) -> pd.DataFrame:
    t0 = time.perf_counter()
    params = coalesce_params(params)
    params = _apply_month_or_date_params(params)
    params = _apply_period_source_policy_params(params)
    source_policy = params.get("_period_source_policy") or {}

    source_mode = _resolve_source_mode(params)
    params["resolved_source_mode"] = source_mode

    if source_mode in {"monthly_book", "monthly_real"}:
        df = get_sales_trend_monthly_df(params, source_mode=source_mode)
        df = _apply_monthly_current_detail_mix(df, params, source_mode=source_mode, source_policy=source_policy)
    else:
        df = get_sales_trend_detail_df(params)

    log.info(
        "[analytics.sales_trend.perf] source_mode=%s dashboard_compact=%s rows=%s elapsed=%.3fs",
        source_mode,
        bool(params.get("_dashboard_compact_detail")),
        0 if df is None else len(df),
        time.perf_counter() - t0,
    )
    return _finalize_sales_trend_public_df(df)

def get_sales_trend_summary_df(
    params: Optional[Dict[str, Any]] = None,
    raw_df: Optional[pd.DataFrame] = None,
) -> pd.DataFrame:
    """
    품목별 매출 추세 요약표.
    기존 get_sales_trend_df() 결과를 제품 1줄 단위로 재집계한다.

    원자료 단위:
      - 월집계: 기준월 + 제품 + 매입처
      - 출고상세: 기준월 + 제품 + 거래처

    요약표 단위:
      - 제품코드 + 제품명 + 규격 + 제조사명 + 제품그룹/구분/분류
    """
    t0 = time.perf_counter()
    params = coalesce_params(params)
    params = _apply_month_or_date_params(params)
    params = _apply_period_source_policy_params(params)

    raw = raw_df if raw_df is not None else get_sales_trend_df(params)
    t_raw = time.perf_counter()
    if raw is None or raw.empty:
        log.info(
            "[analytics.sales_trend_summary.perf] raw_rows=%s out_rows=0 months=0 raw=%.3fs group=0.000s pivot_sales=0.000s pivot_qty=0.000s merge=0.000s calc=0.000s sort=0.000s total=%.3fs",
            0 if raw is None else len(raw),
            t_raw - t0,
            time.perf_counter() - t0,
        )
        return pd.DataFrame()

    df = raw.copy()

    if "기준월" not in df.columns or "제품코드" not in df.columns:
        return pd.DataFrame()

    df["기준월"] = df["기준월"].map(_parse_yyyymm)

    for c in ["출고수량", "출고할증수량", "매출공급가액", "매출세액", "매출합계"]:
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce").fillna(0)

    product_cols = [
        "제품코드",
        "제품명",
        "규격",
        "제조사코드",
        "제조사명",
        "제품그룹명",
        "제품구분명",
        "제품분류명",
    ]
    product_cols = [c for c in product_cols if c in df.columns]

    months = _month_list_for_summary(params, df)

    # 제품별 기본 합계
    agg_dict: Dict[str, Any] = {}

    for c in ["출고수량", "출고할증수량", "매출공급가액", "매출세액", "매출합계"]:
        if c in df.columns:
            agg_dict[c] = "sum"

    if "출고건수" in df.columns:
        agg_dict["출고건수"] = "sum"
    if "집계건수" in df.columns:
        agg_dict["집계건수"] = "sum"

    # 월집계 + 당월 상세 혼합 시 숫자 컬럼의 str/int 혼합 방지
    # agg_dict에서 합산하는 모든 컬럼을 groupby 전에 숫자형으로 통일한다.
    for col, agg_func in agg_dict.items():
        if agg_func != "sum" or col not in df.columns:
            continue

        raw_series = df[col]

        if not pd.api.types.is_numeric_dtype(raw_series):
            raw_series = (
                raw_series.astype(str)
                .str.replace(",", "", regex=False)
                .str.strip()
            )

        df[col] = pd.to_numeric(
            raw_series,
            errors="coerce",
        ).fillna(0)

    base = (
        df.groupby(product_cols, dropna=False)
        .agg(agg_dict)
        .reset_index()
    )

    base = base.rename(columns={
        "출고수량": "총출고수량",
        "출고할증수량": "총출고할증수량",
        "매출공급가액": "총매출공급가액",
        "매출세액": "총매출세액",
        "매출합계": "총매출액",
        "출고건수": "총출고건수",
        "집계건수": "총집계건수",
    })

    # 거래처/매입처 수
    count_col = None
    count_label = None
    if "거래처코드" in df.columns:
        count_col = "거래처코드"
        count_label = "거래처수"
    elif "매입처코드" in df.columns:
        count_col = "매입처코드"
        count_label = "매입처수"
    elif "재고적용처코드" in df.columns:
        count_col = "재고적용처코드"
        count_label = "재고적용처수"

    if count_col:
        cnt = (
            df.groupby(product_cols, dropna=False)[count_col]
            .nunique()
            .reset_index()
            .rename(columns={count_col: count_label})
        )
        base = base.merge(cnt, on=product_cols, how="left")
    elif "매입처수" in df.columns:
        # Narrow Dashboard adapters retain the legacy distinct vendor count at
        # product grain, without expanding a product-month row back to one row
        # per vendor merely for this summary API.
        cnt = (
            df.groupby(product_cols, dropna=False)["매입처수"]
            .max()
            .reset_index()
        )
        base = base.merge(cnt, on=product_cols, how="left")
    t_group = time.perf_counter()

    # 월별 매출/수량 pivot
    pivot_sales = (
        df.pivot_table(
            index=product_cols,
            columns="기준월",
            values="매출합계",
            aggfunc="sum",
            fill_value=0,
        )
        .reset_index()
    )

    t_pivot_sales = time.perf_counter()

    pivot_qty = (
        df.pivot_table(
            index=product_cols,
            columns="기준월",
            values="출고수량",
            aggfunc="sum",
            fill_value=0,
        )
        .reset_index()
    )

    t_pivot_qty = time.perf_counter()

    # 누락월 0 채우기
    for m in months:
        if m not in pivot_sales.columns:
            pivot_sales[m] = 0
        if m not in pivot_qty.columns:
            pivot_qty[m] = 0

    if months:
        pivot_sales = pivot_sales[product_cols + months]
        pivot_qty = pivot_qty[product_cols + months]

    sales_rename = {m: f"{_fmt_yyyymm_col(m)} 매출" for m in months}
    qty_rename = {m: f"{_fmt_yyyymm_col(m)} 수량" for m in months}

    pivot_sales = pivot_sales.rename(columns=sales_rename)
    pivot_qty = pivot_qty.rename(columns=qty_rename)

    out = base.merge(pivot_sales, on=product_cols, how="left")
    out = out.merge(pivot_qty, on=product_cols, how="left")
    t_merge = time.perf_counter()

    # 월별 컬럼 NaN 보정
    month_sales_cols = [f"{_fmt_yyyymm_col(m)} 매출" for m in months]
    month_qty_cols = [f"{_fmt_yyyymm_col(m)} 수량" for m in months]
    completed_months, current_month, future_months = _split_sales_period_months(months, params)
    completed_sales_cols = [
        f"{_fmt_yyyymm_col(m)} 매출"
        for m in completed_months
        if f"{_fmt_yyyymm_col(m)} 매출" in out.columns
    ]
    current_sales_col = f"{_fmt_yyyymm_col(current_month)} 매출" if current_month else ""

    for c in month_sales_cols + month_qty_cols:
        if c in out.columns:
            out[c] = pd.to_numeric(out[c], errors="coerce").fillna(0)

    # 월평균 / 최근 평균 / 증감률 / 판정
    month_count = max(len(months), 1)

    if "총매출액" not in out.columns:
        out["총매출액"] = 0

    completed_month_count = len(completed_sales_cols)
    if completed_sales_cols:
        completed_total_sales = out[completed_sales_cols].sum(axis=1)
    else:
        completed_total_sales = pd.Series(0, index=out.index, dtype="float64")

    out["완료월총매출"] = completed_total_sales
    out["완료월수"] = completed_month_count
    out["완료월평균매출"] = completed_total_sales / max(completed_month_count, 1)
    out["월평균매출"] = out["완료월평균매출"]

    if current_sales_col and current_sales_col in out.columns:
        current_sales = pd.to_numeric(out[current_sales_col], errors="coerce").fillna(0)
    else:
        current_sales = pd.Series(0, index=out.index, dtype="float64")

    out["당월 현재매출"] = current_sales

    # 기간 중 실제 매출이 발생한 월수
    # 예측등급에서 자료부족/감소예상을 구분하는 기준으로 사용한다.
    if completed_sales_cols:
        out["매출발생월수"] = out[completed_sales_cols].ne(0).sum(axis=1).astype(int)
    else:
        out["매출발생월수"] = 0


    recent3_cols = completed_sales_cols[-3:] if completed_sales_cols else []
    recent6_cols = completed_sales_cols[-6:] if completed_sales_cols else []
    previous3_cols = completed_sales_cols[-6:-3] if len(completed_sales_cols) > 3 else []

    if recent3_cols:
        out["최근3개월평균매출"] = out[recent3_cols].sum(axis=1) / len(recent3_cols)
    else:
        out["최근3개월평균매출"] = 0

    if recent6_cols:
        out["최근6개월평균매출"] = out[recent6_cols].sum(axis=1) / len(recent6_cols)
    else:
        out["최근6개월평균매출"] = 0

    if previous3_cols:
        out["직전3개월평균매출"] = out[previous3_cols].sum(axis=1) / len(previous3_cols)
    else:
        out["직전3개월평균매출"] = 0

    out["최근3개월증감률"] = (
        out["최근3개월평균매출"]
        .sub(out["최근6개월평균매출"])
        .div(out["최근6개월평균매출"].where(out["최근6개월평균매출"].abs().ge(1e-12), np.nan))
        .mul(100)
        .fillna(0)
    )

    out["_has_negative_month"] = False
    if completed_sales_cols:
        out["_has_negative_month"] = out[completed_sales_cols].lt(0).any(axis=1)

    out["추세판정"] = _vectorized_trend_judge(
        completed_total_sales,
        out["최근3개월평균매출"],
        out["최근6개월평균매출"],
        out["_has_negative_month"],
        previous3=out["직전3개월평균매출"],
    )

    if "_has_negative_month" in out.columns:
        out = out.drop(columns=["_has_negative_month"])

    forecast_label, forecast_rate, forecast_sales, _ = _vectorized_forecast_projection(out)
    if not out.empty:
        out["_당월예상기준"] = forecast_label
        out["_당월적용증감률"] = forecast_rate
        out["당월 예상매출"] = forecast_sales if current_month else 0
    else:
        out["_당월예상기준"] = "자료부족"
        out["_당월적용증감률"] = 0
        out["당월 예상매출"] = 0

    monthly_workforward = _build_sales_month_workforward_metrics(df, params)
    if current_month and not monthly_workforward.empty:
        eval_monthly = monthly_workforward[monthly_workforward["기준월"].astype(str) == current_month].copy()
        if not eval_monthly.empty:
            eval_cols = [
                "제품코드",
                "월시점 완료월총매출",
                "월시점 완료월수",
                "월시점 완료월평균매출",
                "월시점 매출발생월수",
                "월시점 최근3개월평균매출",
                "월시점 직전3개월평균매출",
                "월시점 최근6개월평균매출",
                "월시점 증감률",
                "월시점 추세판정",
                "월시점 실제매출",
                "월시점 예상매출",
                "월시점 잔여예상",
                "월시점 달성률",
            ]
            eval_monthly = eval_monthly[[c for c in eval_cols if c in eval_monthly.columns]].drop_duplicates("제품코드")
            out = out.merge(eval_monthly, on="제품코드", how="left")
            override_pairs = {
                "월시점 완료월총매출": "완료월총매출",
                "월시점 완료월수": "완료월수",
                "월시점 완료월평균매출": "완료월평균매출",
                "월시점 매출발생월수": "매출발생월수",
                "월시점 최근3개월평균매출": "최근3개월평균매출",
                "월시점 직전3개월평균매출": "직전3개월평균매출",
                "월시점 최근6개월평균매출": "최근6개월평균매출",
                "월시점 증감률": "최근3개월증감률",
                "월시점 추세판정": "추세판정",
                "월시점 실제매출": "당월 현재매출",
                "월시점 예상매출": "당월 예상매출",
                "월시점 잔여예상": "당월 잔여예상",
                "월시점 달성률": "당월 진척률",
            }
            for src, dst in override_pairs.items():
                if src in out.columns:
                    out[dst] = out[src]
            if "완료월평균매출" in out.columns:
                out["월평균매출"] = out["완료월평균매출"]
            out = out.drop(columns=[c for c in override_pairs if c in out.columns])

    out["당월 잔여예상"] = (out["당월 예상매출"] - out["당월 현재매출"]).clip(lower=0)
    out["당월 진척률"] = (
        _numeric_series(out, "당월 현재매출")
        .div(_numeric_series(out, "당월 예상매출").where(_numeric_series(out, "당월 예상매출").abs().ge(1e-12), np.nan))
        .mul(100)
        .fillna(0)
    )

    round_cols = ["완료월총매출", "월평균매출", "완료월평균매출", "직전3개월평균매출", "당월 현재매출", "당월 예상매출", "당월 잔여예상"]
    for c in round_cols:
        if c in out.columns:
            out[c] = pd.to_numeric(out[c], errors="coerce").fillna(0).round(0)
    out = out.drop(
        columns=[c for c in ["_당월예상기준", "_당월적용증감률", "_당월예상매출"] if c in out.columns]
    )
    t_calc = time.perf_counter()

    # 컬럼 순서
    front_cols = [c for c in [
        "제품코드",
        "제품명",
        "규격",
        "제조사코드",
        "제조사명",
        "제품그룹명",
        "제품구분명",
        "제품분류명",
        "총출고수량",
        "총출고할증수량",
        "총매출공급가액",
        "총매출세액",
        "총매출액",
        "완료월총매출",
        "월평균매출",
        "완료월수",
        "완료월평균매출",
        "당월 현재매출",
        "당월 예상매출",
        "당월 잔여예상",
        "당월 진척률",
        "매출발생월수",
        "최근3개월평균매출",
        "직전3개월평균매출",
        "최근6개월평균매출",
        "최근3개월증감률",
        "추세판정",
        "거래처수",
        "매입처수",
        "재고적용처수",
        "총출고건수",
        "총집계건수",
    ] if c in out.columns]

    monthly_cols = []
    for m in months:
        s_col = f"{_fmt_yyyymm_col(m)} 매출"
        q_col = f"{_fmt_yyyymm_col(m)} 수량"
        if s_col in out.columns:
            monthly_cols.append(s_col)
        if q_col in out.columns:
            monthly_cols.append(q_col)

    rest_cols = [c for c in out.columns if c not in front_cols + monthly_cols]
    out = out[front_cols + monthly_cols + rest_cols]

    t_projection = time.perf_counter()
    # 기본 정렬: 총매출액 큰 순
    if "총매출액" in out.columns:
        out = out.sort_values(["총매출액", "제품코드"], ascending=[False, True]).reset_index(drop=True)
    else:
        out = out.sort_values(["제품코드"]).reset_index(drop=True)

    t_sort = time.perf_counter()
    out = _normalize_analytics_numeric_columns(out, copy=False)
    out.attrs.update(getattr(raw, "attrs", {}))
    t_attributes = time.perf_counter()
    out = _attach_approved_outbound_characteristics(
        out,
        params,
        projection_reader=params.get("_outbound_characteristics_projection_reader"),
    )
    t_done = time.perf_counter()
    log.info(
        "[analytics.sales_trend_summary.perf] raw_rows=%s out_rows=%s months=%s raw=%.3fs group=%.3fs pivot_sales=%.3fs pivot_qty=%.3fs merge=%.3fs calc=%.3fs projection=%.3fs sort=%.3fs numeric=%.3fs attributes=%.3fs total=%.3fs",
        len(raw),
        len(out),
        len(months),
        t_raw - t0,
        t_group - t_raw,
        t_pivot_sales - t_group,
        t_pivot_qty - t_pivot_sales,
        t_merge - t_pivot_qty,
        t_calc - t_merge,
        t_projection - t_calc,
        t_sort - t_projection,
        t_attributes - t_sort,
        t_done - t_attributes,
        t_done - t0,
    )
    return out

def _parse_yyyymm(value: Any) -> str:
    s = _digits_only(value)
    if len(s) >= 6:
        return s[:6]
    return ""


def _iter_yyyymm(month_from: str, month_to: str) -> list[str]:
    mf = _parse_yyyymm(month_from)
    mt = _parse_yyyymm(month_to)

    if not mf or not mt:
        return []

    y = int(mf[:4])
    m = int(mf[4:6])

    y2 = int(mt[:4])
    m2 = int(mt[4:6])

    out: list[str] = []

    while (y < y2) or (y == y2 and m <= m2):
        out.append(f"{y:04d}{m:02d}")
        m += 1
        if m > 12:
            y += 1
            m = 1

    return out


def _fmt_yyyymm_col(yyyymm: str) -> str:
    s = _parse_yyyymm(yyyymm)
    if len(s) == 6:
        return f"{s[:4]}-{s[4:6]}"
    return str(yyyymm or "")


def _month_list_for_summary(params: Dict[str, Any], df: pd.DataFrame) -> list[str]:
    months = _iter_yyyymm(params.get("month_from"), params.get("month_to"))
    if months:
        return months

    if isinstance(df, pd.DataFrame) and not df.empty and "기준월" in df.columns:
        vals = []
        for v in df["기준월"].dropna().unique().tolist():
            s = _parse_yyyymm(v)
            if s:
                vals.append(s)
        return sorted(set(vals))

    return []


def _current_yyyymm() -> str:
    try:
        return pd.Timestamp.today().strftime("%Y%m")
    except Exception:
        return dt.datetime.now().strftime("%Y%m")


def _split_sales_period_months(months: list[str], params: Optional[Dict[str, Any]] = None) -> tuple[list[str], str, list[str]]:
    """
    조회월을 완료월/진행 중인 당월/미래월로 분리한다.

    - 조회 종료월이 과거이면 모든 조회월을 완료월로 본다.
    - 현재월은 완료월 평균/추세 계산에서 제외한다.
    - 미래월도 평균/추세 계산에서 제외한다.
    """
    clean_months = [_parse_yyyymm(m) for m in months]
    clean_months = [m for m in clean_months if len(m) == 6]
    if not clean_months:
        return [], "", []

    if params is not None:
        policy = _resolve_period_source_policy(params)
        evaluation_month = str(policy.get("evaluation_month") or "")
    else:
        evaluation_month = _current_yyyymm()

    if not evaluation_month:
        return clean_months, "", []

    completed = [m for m in clean_months if m < evaluation_month]
    current = evaluation_month if evaluation_month in clean_months else ""
    future = [m for m in clean_months if m > evaluation_month]
    return completed, current, future


def _trend_judge(
    total_sales: float,
    recent3: float,
    recent6: float,
    has_negative_month: bool,
    *,
    previous3: Optional[float] = None,
) -> str:
    """
    품목별 추세판정.

    핵심 보정:
    - 총매출이 있는데 최근 3/6개월이 모두 0이면 '자료부족'이 아니라 '감소'로 본다.
    - 총매출 자체가 없고 최근값도 없을 때만 '자료부족'으로 본다.
    """
    total_sales = float(total_sales or 0)
    recent3 = float(recent3 or 0)
    recent6 = float(recent6 or 0)
    previous3 = float(previous3) if previous3 is not None else (recent6 * 2.0 - recent3)

    if has_negative_month or total_sales < 0:
        return "반품주의"

    # 기간 내 매출 자체가 없으면 자료부족
    if total_sales <= 0 and recent6 <= 0 and recent3 <= 0:
        return "자료부족"

    # 과거 매출은 있는데 최근 3/6개월 모두 없으면 감소
    if total_sales > 0 and recent6 <= 0 and recent3 <= 0:
        return "감소"

    if previous3 <= 0 and recent3 > 0:
        return "신규/증가"

    ratio = recent3 / recent6 if recent6 else 0

    if ratio >= 1.15:
        return "증가"
    if ratio <= 0.85:
        return "감소"

    return "안정"

def _pct_change(recent3: float, recent6: float) -> float:
    try:
        if abs(float(recent6 or 0)) < 1e-12:
            return 0
        return ((float(recent3 or 0) - float(recent6 or 0)) / float(recent6 or 0)) * 100
    except Exception:
        return 0

def _fmt_num_for_summary(value: Any) -> str:
    try:
        v = float(value or 0)
        if v.is_integer():
            return f"{int(v):,}"
        return f"{v:,.2f}"
    except Exception:
        return "0"

def _summary_meta(df: pd.DataFrame) -> Dict[str, Any]:
    if df is None or df.empty:
        return {
            "row_count": 0,
            "row_count_total": 0,
            "sum_qty": 0,
            "sum_sales_amt": 0,
            "product_count": 0,
            "customer_count": 0,
            "month_count": 0,
        }

    out = df.copy()

    def _sum(col: str) -> float:
        if col not in out.columns:
            return 0
        return float(pd.to_numeric(out[col], errors="coerce").fillna(0).sum())

    if "거래처코드" in out.columns:
        customer_label = "거래처수"
    elif "매입처코드" in out.columns:
        customer_label = "매입처수"
    elif "재고적용처코드" in out.columns:
        customer_label = "재고적용처수"
    else:
        customer_label = "거래처수"


    return {
        "row_count": int(len(out)),
        "row_count_total": int(len(out)),
        "sum_qty": _sum("출고수량"),
        "sum_sales_amt": _sum("매출합계"),
        "sum_supply_amt": _sum("매출공급가액"),
        "sum_tax_amt": _sum("매출세액"),
        "product_count": int(out["제품코드"].nunique()) if "제품코드" in out.columns else 0,
        "customer_count": (
            int(out["거래처코드"].nunique())
            if "거래처코드" in out.columns
            else int(out["매입처코드"].nunique())
            if "매입처코드" in out.columns
            else int(out["재고적용처코드"].nunique())
            if "재고적용처코드" in out.columns
            else 0
        ),
        "customer_count_label": customer_label,
        "month_count": int(out["기준월"].nunique()) if "기준월" in out.columns else 0,
    }


def _period_policy_meta_from_summary_df(df: pd.DataFrame) -> Dict[str, Any]:
    if df is None or df.empty:
        return {
            "completed_month_count": 0,
            "sum_completed_month_sales_amt": 0,
            "avg_completed_month_sales_amt": 0,
            "sum_current_month_sales_amt": 0,
            "sum_current_month_expected_amt": 0,
            "sum_current_month_remaining_expected_amt": 0,
            "current_month_progress_pct": 0,
        }

    out = df.copy()

    def _sum(col: str) -> float:
        if col not in out.columns:
            return 0.0
        return float(pd.to_numeric(out[col], errors="coerce").fillna(0).sum())

    completed_month_count = 0
    if "완료월수" in out.columns:
        try:
            completed_month_count = int(pd.to_numeric(out["완료월수"], errors="coerce").fillna(0).max())
        except Exception:
            completed_month_count = 0

    sum_completed_sales = _sum("완료월총매출")
    sum_current_sales = _sum("당월 현재매출")
    sum_current_expected = _sum("당월 예상매출")
    current_progress = (
        sum_current_sales / sum_current_expected * 100
        if abs(sum_current_expected) >= 1e-12
        else 0
    )

    return {
        "completed_month_count": completed_month_count,
        "sum_completed_month_sales_amt": sum_completed_sales,
        "avg_completed_month_sales_amt": (
            sum_completed_sales / completed_month_count if completed_month_count > 0 else 0
        ),
        "sum_current_month_sales_amt": sum_current_sales,
        "sum_current_month_expected_amt": sum_current_expected,
        "sum_current_month_remaining_expected_amt": _sum("당월 잔여예상"),
        "current_month_progress_pct": current_progress,
    }


def get_sales_trend_result(params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    params = coalesce_params(params)
    df = get_sales_trend_df(params)
    df = _ensure_analysis_seq_column(df, mode="product")
    summary_for_counts = pd.DataFrame()

    try:
        summary_for_counts = get_sales_trend_summary_df(params, raw_df=df)
        trend_judge_counts = _trend_judge_counts(summary_for_counts)

        trend_judge_filter = _normalize_trend_judge_filter(params.get("trend_judge"))
        if trend_judge_filter and isinstance(summary_for_counts, pd.DataFrame) and not summary_for_counts.empty:
            if "제품코드" in summary_for_counts.columns and "추세판정" in summary_for_counts.columns:
                product_codes = (
                    summary_for_counts[
                        summary_for_counts["추세판정"].fillna("").astype(str).str.strip() == trend_judge_filter
                    ]["제품코드"]
                    .fillna("")
                    .astype(str)
                    .str.strip()
                    .tolist()
                )
                product_codes = [x for x in product_codes if x]

                if product_codes and isinstance(df, pd.DataFrame) and "제품코드" in df.columns:
                    df = df[df["제품코드"].fillna("").astype(str).str.strip().isin(product_codes)].copy()
                    df = df.reset_index(drop=True)
                elif isinstance(df, pd.DataFrame):
                    df = df.iloc[0:0].copy()
    except Exception:
        log.exception("[analytics.sales_trend] failed to build trend_judge_counts")
        trend_judge_counts = {}

    trend_judge_filter = _normalize_trend_judge_filter(params.get("trend_judge"))

    # 월별 원자료에도 제품별 판정과 승인 Snapshot 보조지표를 붙인다.
    if (
        isinstance(summary_for_counts, pd.DataFrame)
        and not summary_for_counts.empty
        and "제품코드" in summary_for_counts.columns
        and isinstance(df, pd.DataFrame)
        and not df.empty
        and "제품코드" in df.columns
    ):
        characteristic_cols = [
            col for col in (
                "추세판정", "출고빈도등급", "출고횟수", "출고일수", "출고거래처수"
            ) if col in summary_for_counts.columns
        ]
        map_df = summary_for_counts[["제품코드", *characteristic_cols]].copy()
        map_df["제품코드"] = map_df["제품코드"].fillna("").astype(str).str.strip()
        map_df = map_df.loc[map_df["제품코드"].ne("")].drop_duplicates("제품코드", keep="first")
        df = df.copy()
        product_key = df["제품코드"].fillna("").astype(str).str.strip()
        for col in characteristic_cols:
            value_map = map_df.set_index("제품코드")[col]
            mapped = product_key.map(value_map)
            if col in ("출고횟수", "출고일수", "출고거래처수"):
                df[col] = pd.to_numeric(mapped, errors="coerce").astype("Int64")
            else:
                df[col] = mapped.fillna("")
        df.attrs.update(getattr(summary_for_counts, "attrs", {}))

    row_count = 0 if df is None else int(len(df))

    log.info("[analytics.sales_trend] rows=%s meta=%s", row_count, _safe_analytics_log_meta(params))

    source_mode = _resolve_source_mode(params)
    stock_mode = _resolved_stock_mode(source_mode, params)
    source_label = _effective_source_label(source_mode, df)
    query_summary = _fmt_analytics_query_summary(params, source_label)
    trend_judge_filter = _normalize_trend_judge_filter(params.get("trend_judge"))    

    if row_count == 0:
        return {
            "table": TABLE,
            "title": "품목별 매출 추세 분석",
            "action": "품목별 매출 추세 분석",
            "params": params,
            "data": "해당 조회조건의 자료가 없습니다.",
            "message": "해당 조회조건의 자료가 없습니다.",
            "final": True,
            "type": "text",
            "meta": {
                "row_count": 0,
                "row_count_total": 0,
                "analytics": True,
                "analysis_type": "sales_trend",
                "source_mode": source_mode,
                "stock_mode": stock_mode,
                "source_label": source_label,
                "trend_judge_counts": trend_judge_counts,
                "query_summary": query_summary,
                "condition": query_summary,
                "summary_md": (
                    f"조회조건: {query_summary}\n\n"
                    f"매출추세분석: 해당 조회조건의 자료가 없습니다. / "
                    f"자료원 {source_label}"
                ),
            },            
        }
    
    if isinstance(df, pd.DataFrame) and "추세판정" in df.columns and "판정결과" not in df.columns:
        insert_at = list(df.columns).index("추세판정") + 1
        df.insert(insert_at, "판정결과", df["추세판정"])

    payload = build_result_payload(
        table=TABLE,
        title="품목별 매출 추세 분석",
        action="품목별 매출 추세 분석",
        params=params,
        df=df,
        message=f"품목별 매출 추세 분석 {row_count:,}건",
    )

    meta = dict(payload.get("meta") or {})
    meta.update(_summary_meta(df))
    meta.update(_period_policy_meta_from_summary_df(summary_for_counts))
    meta.update({
        key: value for key, value in getattr(summary_for_counts, "attrs", {}).items()
        if str(key).startswith("outbound_characteristics_")
    })

    meta.update({
        "analytics": True,
        "analysis_type": "sales_trend",
        "source_mode": source_mode,
        "stock_mode": stock_mode,
        "source_label": source_label,
        "trend_judge_counts": trend_judge_counts,
        "trend_judge_filter": trend_judge_filter,
        "query_summary": _fmt_analytics_query_summary(params, source_label),
        "condition": _fmt_analytics_query_summary(params, source_label),                
        "summary_md": (
            f"매출추세분석: "
            f"조회조건 {query_summary} / "
            f"총매출액 {_fmt_num_for_summary(meta.get('sum_sales_amt'))} / "
            f"출고수량 {_fmt_num_for_summary(meta.get('sum_qty'))} / "
            f"품목수 {_fmt_num_for_summary(meta.get('product_count'))} / "
            f"{meta.get('customer_count_label') or '거래처수'} {_fmt_num_for_summary(meta.get('customer_count'))} / "
            f"분석월수 {_fmt_num_for_summary(meta.get('month_count'))} / "
            f"{'현재 조회대상 추세판정 ' + trend_judge_filter + ' / ' if trend_judge_filter else ''}"
            f"전체 추세판정 분포 {_fmt_counts_for_summary(trend_judge_counts)} / "
            f"자료원 {source_label}"
        ),
    })
    payload["meta"] = meta

    # 최종 안전 보정: 회귀 테스트와 화면 헤더에서 사용하는 추세판정별 제품수
    payload.setdefault("meta", {})
    payload["meta"]["trend_judge_counts"] = trend_judge_counts

    return payload

def _trend_judge_counts(summary_df: pd.DataFrame) -> Dict[str, int]:
    return _count_text_values(summary_df, "추세판정")

# 요약표는 원자료 기준으로 계산해야 총매출/총수량이 정확하다.
# 따라서 summary_df가 아니라 raw_df를 사용한다.
def _forecast_grade_counts(df: pd.DataFrame) -> Dict[str, int]:
    return _count_text_values(df, "예상등급")

TREND_JUDGE_ORDER = ["감소", "안정", "증가", "신규/증가", "자료부족", "반품주의"]


def _normalize_trend_judge_filter(value: Any) -> str:
    s = clean_text(value)
    if not s:
        return ""

    s = s.replace(" ", "")

    aliases = {
        "감소": "감소",
        "감소품목": "감소",
        "감소추세": "감소",
        "안정": "안정",
        "안정품목": "안정",
        "증가": "증가",
        "증가품목": "증가",
        "증가추세": "증가",
        "신규증가": "신규/증가",
        "신규/증가": "신규/증가",
        "자료부족": "자료부족",
        "데이터부족": "자료부족",
        "반품주의": "반품주의",
    }

    return aliases.get(s, "")


def _fmt_counts_for_summary(counts: Dict[str, int]) -> str:
    if not isinstance(counts, dict) or not counts:
        return "없음"

    keys = [k for k in TREND_JUDGE_ORDER if k in counts]
    keys += [k for k in counts.keys() if k not in keys]

    return ", ".join(f"{k} {int(counts.get(k) or 0):,}개" for k in keys)


def _apply_trend_judge_filter(df: pd.DataFrame, params: Dict[str, Any]) -> pd.DataFrame:
    judge = _normalize_trend_judge_filter(params.get("trend_judge"))

    if not judge:
        return df

    if df is None or df.empty or "추세판정" not in df.columns:
        return df

    out = df[df["추세판정"].fillna("").astype(str).str.strip() == judge].copy()
    return out.reset_index(drop=True)

def _filter_raw_df_by_product_df(raw_df: pd.DataFrame, product_df: pd.DataFrame) -> pd.DataFrame:
    if not isinstance(raw_df, pd.DataFrame) or raw_df.empty:
        return pd.DataFrame()

    if not isinstance(product_df, pd.DataFrame) or product_df.empty:
        return raw_df.iloc[0:0].copy()

    if "제품코드" not in raw_df.columns or "제품코드" not in product_df.columns:
        return raw_df

    codes = (
        product_df["제품코드"]
        .fillna("")
        .astype(str)
        .str.strip()
        .tolist()
    )
    codes = {x for x in codes if x}

    if not codes:
        return raw_df.iloc[0:0].copy()

    out = raw_df[
        raw_df["제품코드"].fillna("").astype(str).str.strip().isin(codes)
    ].copy()

    return out.reset_index(drop=True)


def _fmt_analytics_query_summary(params: Dict[str, Any], source_label: str = "") -> str:
    bits: list[str] = []

    date_from = _digits_only(params.get("date_from"))
    date_to = _digits_only(params.get("date_to"))

    def _fmt_date(s: str) -> str:
        if len(s) >= 8:
            return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
        return s

    evaluation_date = _digits_only(params.get("_shortage_evaluation_date"))
    analysis_from = _digits_only(params.get("_shortage_analysis_date_from"))
    analysis_to = _digits_only(params.get("_shortage_analysis_date_to"))
    if evaluation_date:
        bits.append(f"평가일 {_fmt_date(evaluation_date)}")
        if analysis_from and analysis_to:
            bits.append(f"수요분석기간 {_fmt_date(analysis_from)} ~ {_fmt_date(analysis_to)}")
    elif date_from and date_to and date_from != date_to:
        bits.append(f"기간 {_fmt_date(date_from)} ~ {_fmt_date(date_to)}")
    elif date_from:
        bits.append(f"기간 {_fmt_date(date_from)}")
    elif date_to:
        bits.append(f"기간 {_fmt_date(date_to)}")

    if source_label:
        bits.append(f"분석자료원 {source_label}")

    if clean_text(params.get("sido_nm")):
        bits.append(f"시도명 {params.get('sido_nm')}")
    if clean_text(params.get("gugun_nm")):
        bits.append(f"시구군명 {params.get('gugun_nm')}")
    if clean_text(params.get("road_nm")):
        bits.append(f"도로명 {params.get('road_nm')}")

    trend_judge = _normalize_trend_judge_filter(params.get("trend_judge"))
    if trend_judge:
        bits.append(f"추세판정 {trend_judge}")

    return " / ".join(bits)

# 요약표 결과. 총매출/총수량/품목수/거래처수/분석월수 등.
# trend_judge_counts와 forecast_grade_counts는 판정/등급별 품목수.
# summary_md는 요약표 상단에 표시할 간략한 텍스트. trend_judge_counts와 forecast_grade_counts를 함께 보여준다.
def get_sales_trend_summary_result(params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    params = coalesce_params(params)
    params = _apply_month_or_date_params(params)

    # meta는 원자료 기준으로 계산해야 총매출/총수량이 정확하다.
    raw_df = get_sales_trend_df(params)
    summary_df = get_sales_trend_summary_df(params, raw_df=raw_df)

    # 전체 추세판정 분포는 필터 전 요약표 기준
    trend_counts = _trend_judge_counts(summary_df)
    trend_judge_filter = _normalize_trend_judge_filter(params.get("trend_judge"))
    if trend_judge_filter:
        summary_df = _apply_trend_judge_filter(summary_df, params)

    # 필터된 제품 기준으로 원자료도 같이 줄여야 금액/수량/거래처수가 맞는다.
    raw_for_meta = _filter_raw_df_by_product_df(raw_df, summary_df)

    summary_df = _ensure_analysis_seq_column(summary_df, mode="row")
    row_count = 0 if summary_df is None else int(len(summary_df))

    log.info("[analytics.sales_trend_summary] rows=%s meta=%s", row_count, _safe_analytics_log_meta(params))

    source_mode = _resolve_source_mode(params)
    stock_mode = _resolved_stock_mode(source_mode, params)
    source_label = _effective_source_label(source_mode, raw_df)
    query_summary = _fmt_analytics_query_summary(params, source_label)

    if row_count == 0:
        return {
            "table": TABLE,
            "title": "품목별 매출 추세 요약표",
            "action": "품목별 매출 추세 요약표",
            "params": params,
            "data": "해당 조회조건의 자료가 없습니다.",
            "message": "해당 조회조건의 자료가 없습니다.",
            "final": True,
            "type": "text",
            "meta": {
                "row_count": 0,
                "row_count_total": 0,
                "analytics": True,
                "analysis_type": "sales_trend",
                "sales_trend_summary": True,
                "summary_type": "product_summary",
                "source_mode": source_mode,
                "stock_mode": stock_mode,
                "source_label": source_label,
                "trend_judge_counts": trend_counts,
                "trend_judge_filter": trend_judge_filter,
                "query_summary": query_summary,
                "condition": query_summary,
            },
        }

    payload = build_result_payload(
        table=TABLE,
        title="품목별 매출 추세 요약표",
        action="품목별 매출 추세 요약표",
        params=params,
        df=summary_df,
        message=f"품목별 매출 추세 요약표 {row_count:,}건",
    )

    meta = dict(payload.get("meta") or {})
    meta.update(_summary_meta(raw_for_meta))
    meta.update(_period_policy_meta_from_summary_df(summary_df))
    meta.update({
        key: value for key, value in getattr(summary_df, "attrs", {}).items()
        if str(key).startswith("outbound_characteristics_")
    })

    meta.update({
        "row_count": int(row_count),
        "row_count_total": int(row_count),
        "analytics": True,
        "analysis_type": "sales_trend",
        "sales_trend_summary": True,
        "summary_type": "product_summary",
        "source_mode": source_mode,
        "stock_mode": stock_mode,
        "source_label": source_label,
        "trend_judge_counts": trend_counts,
        "trend_judge_filter": trend_judge_filter,
        "query_summary": query_summary,
        "condition": query_summary,
        "summary_md": (
            f"매출추세요약: "
            f"조회조건 {query_summary} / "
            f"총매출액 {_fmt_num_for_summary(meta.get('sum_sales_amt'))} / "
            f"출고수량 {_fmt_num_for_summary(meta.get('sum_qty'))} / "
            f"품목수 {_fmt_num_for_summary(row_count)} / "
            f"거래처수 {_fmt_num_for_summary(meta.get('customer_count'))} / "
            f"분석월수 {_fmt_num_for_summary(meta.get('month_count'))} / "
            f"{'현재 조회대상 추세판정 ' + trend_judge_filter + ' / ' if trend_judge_filter else ''}"
            f"전체 추세판정 분포 {_fmt_counts_for_summary(trend_counts)} / "
            f"자료원 {source_label}"
        ),        
    })

    payload["meta"] = meta
    return payload

# 유틸리티 함수
def _safe_float(value: Any) -> float:
    try:
        return float(value or 0)
    except Exception:
        return 0.0

# 값이 너무 크거나 작은 경우, 또는 비율 계산에서 분모가 0인 경우 등을 방지하기 위한 클램프 함수
def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _forecast_base_and_label(row: pd.Series) -> tuple[float, str]:
    """
    예상 기준값 선택.
    우선순위:
    1. 최근3개월평균매출
    2. 최근6개월평균매출
    3. 완료월평균매출
    4. 월평균매출
    """
    recent3 = _safe_float(row.get("최근3개월평균매출"))
    recent6 = _safe_float(row.get("최근6개월평균매출"))
    completed_avg = _safe_float(row.get("완료월평균매출"))
    avg = _safe_float(row.get("월평균매출"))

    if recent3 > 0:
        return recent3, "최근3개월평균매출"
    if recent6 > 0:
        return recent6, "최근6개월평균매출"
    if completed_avg > 0:
        return completed_avg, "완료월평균매출"
    if avg > 0:
        return avg, "월평균매출"

    return 0.0, "자료부족"


def _forecast_grade(row: pd.Series) -> str:
    """
    품목별 매출 예상등급.

    추세판정과 1:1 매핑하지 않고,
    매출발생월수 / 최근3개월 / 최근6개월 / 증감률을 함께 본다.
    """
    judge = str(row.get("추세판정") or "").strip()

    total_sales = _safe_float(row.get("완료월총매출"))
    if total_sales <= 0:
        total_sales = _safe_float(row.get("총매출액"))
    avg_sales = _safe_float(row.get("완료월평균매출")) or _safe_float(row.get("월평균매출"))
    recent3 = _safe_float(row.get("최근3개월평균매출"))
    recent6 = _safe_float(row.get("최근6개월평균매출"))
    previous3 = (
        _safe_float(row.get("직전3개월평균매출"))
        if "직전3개월평균매출" in row.index
        else recent6 * 2.0 - recent3
    )
    rate = _safe_float(row.get("최근3개월증감률"))
    active_months = int(_safe_float(row.get("매출발생월수")))

    # 반품은 예측에서도 별도 주의
    if judge == "반품주의" or total_sales < 0:
        return "반품주의"

    # 기간 전체에 매출이 없으면 예측 불가
    if total_sales <= 0:
        return "자료부족"

    # 매출발생월이 너무 적으면 감소/상승으로 단정하지 않는다.
    if active_months <= 1:
        return "자료부족"

    # 직전 3개월에는 매출이 없고 최근 3개월에 발생하면 신규/재상승 후보
    if previous3 <= 0 and recent3 > 0:
        return "신규확인"

    # 최근 6개월 평균은 있는데 최근 3개월이 0이면 확실한 감소
    if recent6 > 0 and recent3 <= 0:
        return "감소예상"

    # 최근3개월 증감률 기준
    if rate >= 20:
        return "상승예상"
    if rate <= -20:
        return "감소예상"

    # 평균 대비 최근 흐름 보조판정
    if avg_sales > 0:
        if recent3 >= avg_sales * 1.15:
            return "상승예상"
        if recent3 <= avg_sales * 0.75:
            return "감소예상"

    return "안정예상"


def _forecast_projection_from_row(row: pd.Series) -> tuple[str, float, float]:
    base, base_label = _forecast_base_and_label(row)

    raw_rate = _safe_float(row.get("최근3개월증감률")) / 100.0
    safe_rate = _clamp(raw_rate, -0.30, 0.30)
    adjusted_rate = safe_rate * 0.5

    grade = _forecast_grade(row)
    if grade in {"반품주의", "자료부족"}:
        next_month = max(base, 0)
    else:
        next_month = max(base * (1.0 + adjusted_rate), 0)

    return base_label, adjusted_rate * 100, next_month


def _forecast_meta_from_df(df: pd.DataFrame) -> Dict[str, Any]:
    if df is None or df.empty:
        return {
            "row_count": 0,
            "row_count_total": 0,
            "sum_qty": 0,
            "sum_sales_amt": 0,
            "sum_supply_amt": 0,
            "sum_tax_amt": 0,
            "product_count": 0,
            "customer_count": 0,
            "customer_count_label": "거래처수",
            "month_count": 0,
        }

    out = df.copy()

    def _sum(col: str) -> float:
        if col not in out.columns:
            return 0.0
        return float(pd.to_numeric(out[col], errors="coerce").fillna(0).sum())

    month_sales_cols = [
        c for c in out.columns
        if isinstance(c, str) and c.endswith(" 매출") and c[:4].isdigit()
    ]

    if "거래처수" in out.columns:
        customer_count = _sum("거래처수")
        customer_label = "거래처수합계"
    elif "매입처수" in out.columns:
        customer_count = _sum("매입처수")
        customer_label = "매입처수합계"
    elif "재고적용처수" in out.columns:
        customer_count = _sum("재고적용처수")
        customer_label = "재고적용처수합계"
    else:
        customer_count = 0
        customer_label = "거래처수"

    return {
        "row_count": int(len(out)),
        "row_count_total": int(len(out)),
        "sum_qty": _sum("총출고수량"),
        "sum_sales_amt": _sum("총매출액"),
        "sum_supply_amt": _sum("총매출공급가액"),
        "sum_tax_amt": _sum("총매출세액"),
        "product_count": int(out["제품코드"].nunique()) if "제품코드" in out.columns else int(len(out)),
        "customer_count": customer_count,
        "customer_count_label": customer_label,
        "month_count": int(len(month_sales_cols)),
    }


def project_sales_forecast_next_two_months(
    forecast_df: pd.DataFrame,
    evaluation_month: str,
) -> pd.DataFrame:
    """Project two future months from the already-loaded product forecast.

    The second month rolls the existing forecast projection forward using the
    evaluation-month projection and the first future-month projection. No new
    ERP source or alternative growth formula is introduced.
    """
    if not isinstance(forecast_df, pd.DataFrame) or forecast_df.empty:
        return pd.DataFrame()
    month = str(evaluation_month or "").replace("-", "").strip()
    if not re.fullmatch(r"\d{6}", month):
        return pd.DataFrame()
    required = {"제품코드", "당월 예상매출", "다음월예상매출"}
    if not required.issubset(forecast_df.columns):
        return pd.DataFrame()
    if forecast_df["제품코드"].astype(str).duplicated().any():
        raise ValueError("product forecast must be one row per product")
    completed_cols = sorted(
        (col for col in forecast_df.columns
         if re.fullmatch(r"\d{4}-\d{2} 매출", str(col))
         and str(col)[:7].replace("-", "") < month),
        key=lambda col: str(col)[:7],
    )
    if not completed_cols:
        return pd.DataFrame()
    history = [pd.to_numeric(forecast_df[col], errors="coerce").fillna(0.0) for col in completed_cols]
    current_projection = pd.to_numeric(forecast_df["당월 예상매출"], errors="coerce").fillna(0.0)
    next_projection = pd.to_numeric(forecast_df["다음월예상매출"], errors="coerce").fillna(0.0)
    history.extend([current_projection, next_projection])
    recent3 = sum(history[-3:]) / min(3, len(history))
    recent6 = sum(history[-6:]) / min(6, len(history))
    previous3 = sum(history[-6:-3]) / len(history[-6:-3]) if len(history) > 3 else recent3.mul(0)
    total = sum(history)
    rate = recent3.sub(recent6).div(recent6.where(recent6.abs().ge(1e-12))).mul(100).fillna(0)
    work = forecast_df.copy()
    work["최근3개월평균매출"] = recent3
    work["최근6개월평균매출"] = recent6
    work["직전3개월평균매출"] = previous3
    work["최근3개월증감률"] = rate
    work["완료월총매출"] = total
    work["완료월수"] = len(history)
    work["완료월평균매출"] = total / len(history)
    work["월평균매출"] = work["완료월평균매출"]
    work["매출발생월수"] = sum(value.ne(0).astype(int) for value in history)
    work["추세판정"] = _vectorized_trend_judge(
        total, recent3, recent6, pd.concat(history, axis=1).lt(0).any(axis=1), previous3=previous3,
    )
    _, _, following_projection, _ = _vectorized_forecast_projection(work)
    return pd.DataFrame({
        "제품코드": forecast_df["제품코드"].astype(str),
        "다음월예상매출": next_projection,
        "다다음월예상매출": following_projection.round(0),
    })


def get_sales_forecast_df(
    params: Optional[Dict[str, Any]] = None,
    raw_df: Optional[pd.DataFrame] = None,
) -> pd.DataFrame:
    """
    품목별 매출 예상.
    품목별 매출 추세 요약표를 기반으로 예상값을 계산한다.
    """
    t0 = time.perf_counter()
    params = coalesce_params(params)
    params = _apply_month_or_date_params(params)

    df = get_sales_trend_summary_df(params, raw_df=raw_df)
    t_summary = time.perf_counter()
    if df is None or df.empty:
        log.info(
            "[analytics.sales_forecast.perf] rows=0 summary=%.3fs numeric=0.000s calc=0.000s finish=0.000s total=%.3fs",
            t_summary - t0,
            time.perf_counter() - t0,
        )
        return pd.DataFrame()

    out = df.copy()

    required_num_cols = [
        "총매출액",
        "완료월총매출",
        "월평균매출",
        "완료월수",
        "완료월평균매출",
        "당월 현재매출",
        "당월 예상매출",
        "당월 잔여예상",
        "당월 진척률",
        "매출발생월수",
        "최근3개월평균매출",
        "직전3개월평균매출",
        "최근6개월평균매출",
        "최근3개월증감률",
        "총출고수량",
    ]

    for c in required_num_cols:
        if c in out.columns:
            out[c] = pd.to_numeric(out[c], errors="coerce").fillna(0)
    t_numeric = time.perf_counter()

    base_label, adjusted_rate_pct, next_month, grade = _vectorized_forecast_projection(out)
    forecast_df = pd.DataFrame(
        {
            "예상기준": base_label,
            "적용증감률": adjusted_rate_pct,
            "다음월예상매출": next_month,
            "3개월예상매출": next_month * 3,
            "6개월예상매출": next_month * 6,
            "예상등급": grade,
        },
        index=out.index,
    )
    out = pd.concat([out, forecast_df], axis=1)
    for c in ["다음월예상매출", "3개월예상매출", "6개월예상매출"]:
        if c in out.columns:
            out[c] = pd.to_numeric(out[c], errors="coerce").fillna(0).round(0)
    t_calc = time.perf_counter()

    front_cols = [c for c in [
        "제품코드",
        "제품명",
        "규격",
        "제조사코드",
        "제조사명",
        "제품그룹명",
        "제품구분명",
        "제품분류명",
        "총출고수량",
        "총출고할증수량",
        "총매출공급가액",
        "총매출세액",
        "총매출액",
        "완료월총매출",
        "월평균매출",
        "완료월수",
        "완료월평균매출",
        "당월 현재매출",
        "당월 예상매출",
        "당월 잔여예상",
        "당월 진척률",
        "매출발생월수",
        "최근3개월평균매출",
        "직전3개월평균매출",
        "최근6개월평균매출",
        "최근3개월증감률",
        "추세판정",
        "예상기준",
        "적용증감률",
        "다음월예상매출",
        "3개월예상매출",
        "6개월예상매출",
        "예상등급",
        "출고빈도등급",
        "출고횟수",
        "출고일수",
        "출고거래처수",
        "거래처수",
        "매입처수",
        "재고적용처수",
        "총출고건수",
        "총집계건수",
    ] if c in out.columns]

    monthly_cols = [
        c for c in out.columns
        if isinstance(c, str)
        and (c.endswith(" 매출") or c.endswith(" 수량"))
        and c not in front_cols
    ]

    rest_cols = [c for c in out.columns if c not in front_cols + monthly_cols]
    out = out[front_cols + monthly_cols + rest_cols]

    if "다음월예상매출" in out.columns:
        out = out.sort_values(
            ["다음월예상매출", "제품코드"],
            ascending=[False, True],
        ).reset_index(drop=True)
    else:
        out = out.reset_index(drop=True)

    if "순번" in out.columns:
        out = out.drop(columns=["순번"])

    out.insert(0, "순번", range(1, len(out) + 1))

    out = _normalize_analytics_numeric_columns(out, copy=False)
    out.attrs.update(getattr(df, "attrs", {}))
    t_finish = time.perf_counter()
    log.info(
        "[analytics.sales_forecast.perf] rows=%s summary=%.3fs numeric=%.3fs calc=%.3fs finish=%.3fs total=%.3fs",
        len(out),
        t_summary - t0,
        t_numeric - t_summary,
        t_calc - t_numeric,
        t_finish - t_calc,
        t_finish - t0,
    )
    return out


def get_sales_forecast_result(params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    품목별 매출 예상 결과 빌드.
    """
    params = coalesce_params(params)
    params = _apply_month_or_date_params(params)

    df = get_sales_forecast_df(params)
    if df is None:
        df = pd.DataFrame()

    source_mode = _resolve_source_mode(params)
    stock_mode = _resolved_stock_mode(source_mode, params)
    source_label = _effective_source_label(source_mode, df)
    trend_judge_filter = _normalize_trend_judge_filter(params.get("trend_judge"))
    query_summary = _fmt_analytics_query_summary(params, source_label)

    # 필터 전 전체 추세판정 분포
    trend_counts_all = _trend_judge_counts(df)

    # 추세판정 필터 적용
    if trend_judge_filter:
        df = _apply_trend_judge_filter(df, params)

    df = _ensure_analysis_seq_column(df, mode="row")
    row_count = 0 if df is None else int(len(df))

    log.info("[analytics.sales_forecast] rows=%s meta=%s", row_count, _safe_analytics_log_meta(params))

    trend_counts_filtered = _trend_judge_counts(df)
    forecast_counts = _forecast_grade_counts(df)

    sum_next_forecast = _sum_numeric(df, "다음월예상매출")
    sum_3m_forecast = _sum_numeric(df, "3개월예상매출")
    sum_6m_forecast = _sum_numeric(df, "6개월예상매출")

    if row_count == 0:
        return {
            "table": TABLE,
            "title": "품목별 매출 예상",
            "action": "품목별 매출 예상",
            "params": params,
            "data": "해당 조회조건의 자료가 없습니다.",
            "message": "해당 조회조건의 자료가 없습니다.",
            "final": True,
            "type": "text",
            "meta": {
                "row_count": 0,
                "row_count_total": 0,
                "analytics": True,
                "analysis_type": "sales_forecast",
                "sales_trend_summary": True,
                "summary_type": "product_forecast",
                "source_mode": source_mode,
                "stock_mode": stock_mode,
                "source_label": source_label,
                "trend_judge_counts": {},
                "trend_judge_counts_all": trend_counts_all,
                "trend_judge_filter": trend_judge_filter,
                "forecast_grade_counts": {},
                "sum_next_month_forecast_amt": 0,
                "sum_3month_forecast_amt": 0,
                "sum_6month_forecast_amt": 0,
                "query_summary": query_summary,
                "condition": query_summary,
                "summary_md": (
                    f"매출예상요약: 해당 자료가 없습니다. / "
                    f"조회조건 {query_summary} / "
                    f"자료원 {source_label}"
                ),
            },
        }

    payload = build_result_payload(
        table=TABLE,
        title="품목별 매출 예상",
        action="품목별 매출 예상",
        params=params,
        df=df,
        message=f"품목별 매출 예상 {row_count:,}건",
    )

    meta = dict(payload.get("meta") or {})
    meta.update(_forecast_meta_from_df(df))
    meta.update(_period_policy_meta_from_summary_df(df))
    meta.update({
        key: value for key, value in getattr(df, "attrs", {}).items()
        if str(key).startswith("outbound_characteristics_")
    })

    meta.update({
        "row_count": int(row_count),
        "row_count_total": int(row_count),
        "analytics": True,
        "analysis_type": "sales_forecast",
        "sales_trend_summary": True,
        "summary_type": "product_forecast",
        "source_mode": source_mode,
        "stock_mode": stock_mode,
        "source_label": source_label,

        # 현재 조회대상 기준
        "trend_judge_counts": trend_counts_filtered,
        "forecast_grade_counts": forecast_counts,

        # 전체 분포 참고용
        "trend_judge_counts_all": trend_counts_all,
        "trend_judge_filter": trend_judge_filter,

        "sum_next_month_forecast_amt": sum_next_forecast,
        "sum_3month_forecast_amt": sum_3m_forecast,
        "sum_6month_forecast_amt": sum_6m_forecast,

        "query_summary": query_summary,
        "condition": query_summary,
        "summary_md": (
            f"매출예상요약: "
            f"조회조건 {query_summary} / "
            f"총매출액 {_fmt_num_for_summary(meta.get('sum_sales_amt'))} / "
            f"다음월예상매출 {_fmt_num_for_summary(sum_next_forecast)} / "
            f"3개월예상매출 {_fmt_num_for_summary(sum_3m_forecast)} / "
            f"6개월예상매출 {_fmt_num_for_summary(sum_6m_forecast)} / "
            f"품목수 {_fmt_num_for_summary(row_count)} / "
            f"{'현재 조회대상 추세판정 ' + trend_judge_filter + ' / ' if trend_judge_filter else ''}"
            f"현재 조회대상 추세판정 분포 {_fmt_counts_for_summary(trend_counts_filtered)} / "
            f"전체 추세판정 분포 {_fmt_counts_for_summary(trend_counts_all)} / "
            f"예상등급 분포 {_fmt_counts_for_summary(forecast_counts)} / "
            f"자료원 {source_label}"
        ),
    })

    payload["meta"] = meta
    return payload

def _stock_mode_label(stock_mode: str) -> str:
    return STOCK_MODE_LABELS.get(str(stock_mode or "").strip(), "실재고")


def _stock_qty_col(stock_mode: str) -> str:
    return "실재고수량" if str(stock_mode or "").strip() == "real" else "장부재고수량"


def _stock_amt_col(stock_mode: str) -> str:
    return "실재고금액" if str(stock_mode or "").strip() == "real" else "장부재고금액"


def _stock_shortage_has_demand(row: pd.Series) -> bool:
    return any(
        _safe_float(row.get(column)) > 0
        for column in (
            "예상기준월수량",
            "평가월 예상수요수량",
            "평가월 실제수요수량",
            "평가월 잔여예상수요수량",
        )
    )


def _stock_shortage_grade(row: pd.Series) -> str:
    """
    품목별 재고부족 등급 v1.

    기준:
    - 예상기준월수량이 없으면 수요 없음/관찰로 분리
    - 수요가 있는데 재고가 없으면 재고없음
    - 이후는 재고커버월수 기준으로 판정

    재고커버월수:
    - 현재재고수량 / 예상기준월수량
    """
    stock_qty = _safe_float(row.get("현재재고수량"))
    avg_qty = _safe_float(row.get("예상기준월수량"))
    cover_months = _safe_float(row.get("재고커버월수"))

    demand_exists = _stock_shortage_has_demand(row)

    # 정상 수요기준이 없으면 수요 없음/관찰로 분리한다. 평가월 실제수요가
    # 있으면 예상기준이 0이어도 수요 없음으로 낮추지 않는다.
    if avg_qty <= 0:
        if stock_qty <= 0:
            return "재고없음" if demand_exists else "재고없음/수요없음"
        return "수요관찰"

    # 수요는 있는데 재고가 없는 경우
    if stock_qty <= 0:
        return "재고없음"

    # 재고커버월수 기준
    if cover_months < 1:
        return "1개월내 부족"

    if cover_months < 2:
        return "2개월내 부족"

    if cover_months < 3:
        return "3개월내 부족"

    if cover_months <= 3:
        return "3개월내 부족주의"

    return "정상"

def _stock_shortage_current_judge(row: pd.Series) -> str:
    shortage_qty = _safe_float(row.get("부족예상수량"))
    remaining_qty = _safe_float(row.get("당월 잔여예상출고수량"))
    fill_rate = _safe_float(row.get("당월 재고충족률"))

    if shortage_qty > 0:
        return "부족"
    if remaining_qty <= 0:
        return "적정" if _stock_shortage_has_demand(row) else "수요없음"
    if fill_rate < 120:
        return "주의"
    return "적정"

def _shortage_grade_counts(df: pd.DataFrame) -> Dict[str, int]:
    return _count_text_values(df, "부족등급")

# 현재 재고 수량과 금액을 Rddbc040에서 가져온다. 제품코드 기준으로.
# 제품코드가 너무 많으면 SQL Server의 IN 절 파라미터 제한에 걸릴 수 있으므로, 최대 2000개까지만 처리한다.
# 반환값 컬럼: 제품코드, 장부재고수량, 실재고수량, 장부재고단가, 실재고단가
# 제품코드가 없는 경우나 조회 결과가 없는 경우는 빈 데이터프레임을 반환한다.
# backup (pre_enter_to_submit_false_master_analytics_20260505_223546)

def _stock_current_cutoff_month(params: Dict[str, Any]) -> str:
    """
    현재고 산정 기준월.

    재고부족현황의 현재고는 조회 기간의 시작월과 무관하게,
    종료월까지의 월집계 누계로 계산한다.

    예:
      20250101~20260531 조회
      → 현재고는 202605까지 전체 누계
    """
    month_to = _normalize_month(params.get("month_to"))
    if month_to:
        return month_to

    date_to = _normalize_date_to(params.get("date_to"))
    if date_to:
        return date_to[:6]

    return pd.Timestamp.today().strftime("%Y%m")


def _stock_current_monthly_spec(stock_mode: str) -> Dict[str, Any]:
    """
    재고부족현황 현재고 산정용 월집계 테이블 spec.
    source_mode와 별개로 stock_mode만 보고 결정한다.
    """
    io_prefixes = stock_movement_io_prefixes(stock_mode)
    if str(stock_mode or "").strip() == "real":
        return {
            "table": "dbo.Rddbc210",
            "prefix": "Rd21",
            "qty_col": "실재고수량",
            "amt_col": "실재고금액",
            "unit_col": "실재고평가단가",
            "fallback_unit_col": "Rd04_In_Real_Unit_Cost",
            "source_table": "Rddbc210",
            "source_label": "실재고월집계(Rddbc210) 누계",
            "inbound_io_prefixes": io_prefixes["inbound"],
            "outbound_io_prefixes": io_prefixes["outbound"],
        }

    return {
        "table": "dbo.Rddbc220",
        "prefix": "Rd22",
        "qty_col": "장부재고수량",
        "amt_col": "장부재고금액",
        "unit_col": "장부재고평가단가",
        "fallback_unit_col": "Rd04_In_Acc_Unit_Cost",
        "source_table": "Rddbc220",
        "source_label": "장부재고월집계(Rddbc220) 누계",
        "inbound_io_prefixes": io_prefixes["inbound"],
        "outbound_io_prefixes": io_prefixes["outbound"],
    }


def _stock_shortage_source_labels(
    params: Optional[Dict[str, Any]] = None,
    *,
    stock_mode: str = "book",
) -> Dict[str, Any]:
    policy = _resolve_period_source_policy(params)
    monthly_source = (
        "월집계-실재고(Rddbc210)"
        if str(stock_mode or "").strip() == "real"
        else "월집계-장부재고(Rddbc220)"
    )
    monthly_stock_source = (
        "실재고월집계(Rddbc210) 누계"
        if str(stock_mode or "").strip() == "real"
        else "장부재고월집계(Rddbc220) 누계"
    )

    if bool(policy.get("use_hybrid_detail")):
        display_source = (
            f"완료월: {monthly_source} / "
            "평가월: 출고상세(Rddbc120) / "
            "현재재고: 전월말+입출고상세"
        )
        stock_source = "전월말재고 + 평가월 입고상세(Rddbc110) - 출고상세(Rddbc120)"
    else:
        display_source = monthly_source
        stock_source = monthly_stock_source

    return {
        "display_source": display_source,
        "stock_source": stock_source,
        "monthly_source": monthly_source,
        "monthly_stock_source": monthly_stock_source,
        **policy,
    }


STOCK_SHORTAGE_INTERNAL_COLUMNS = {
    "당월입고수량",
    "당월출고수량",
    "당월재고증감수량",
    "제품코드_RAW",
    "입고총수량",
    "출고총수량",
    "현재재고수량원본",
    "입고공급가액합계",
    "거래처코드",
    "거래처명",
    "시도명",
    "시구군명",
    "법정읍면동명",
    "출고건수",
}

STOCK_SHORTAGE_USER_CORE_COLUMNS = (
    "순번", "제품코드", "제품명", "규격", "제조사명", "제품구분명", "제품분류명",
    "현재재고수량", "최근3개월평균수요수량", "최근6개월평균수요수량", "수요증감률",
    "평가월 예상수요수량", "평가월 실제수요수량", "평가월 잔여예상수요수량",
    "부족예상수량", "입고예정수량", "입고예정 반영 부족수량", "재고커버월수",
    "부족등급", "재고부족판정", "당월 재고충족률", "출고빈도등급", "출고횟수",
    "출고일수", "출고거래처수", "1개월부족수량", "2개월부족수량", "3개월부족수량",
)

STOCK_SHORTAGE_USER_DUPLICATE_COLUMNS = {
    "당월 현재출고수량", "당월 예상출고수량", "당월 잔여예상출고수량", "당월 출고진척률",
    "최근3개월평균출고수량", "최근6개월평균출고수량", "최근3개월평균수량",
    "최근6개월평균수량", "최근3개월수량증감률", "완료월총출고수량",
    "완료월평균출고수량", "월평균출고수량", "1개월필요수량",
    "장부재고수량", "실재고수량", "장부재고금액", "실재고금액",
    "장부재고평가단가", "실재고평가단가",
}


def _stock_shortage_user_projection(df: pd.DataFrame) -> pd.DataFrame:
    """Return the concise display/export view while retaining full analytical source."""
    if not isinstance(df, pd.DataFrame):
        return df
    core = [column for column in STOCK_SHORTAGE_USER_CORE_COLUMNS if column in df.columns]
    remainder = [
        column for column in df.columns
        if column not in core and column not in STOCK_SHORTAGE_USER_DUPLICATE_COLUMNS
    ]
    out = df.loc[:, core + remainder].copy()
    out.attrs.update(dict(getattr(df, "attrs", {}) or {}))
    return out


def _finalize_stock_shortage_public_df(df: pd.DataFrame) -> pd.DataFrame:
    if df is None or not isinstance(df, pd.DataFrame) or df.empty:
        return df

    attrs = dict(getattr(df, "attrs", {}) or {})
    drop_cols = [
        c for c in df.columns
        if str(c or "").endswith(("_x", "_y"))
        or str(c or "").strip() in STOCK_SHORTAGE_INTERNAL_COLUMNS
    ]
    out = df.drop(columns=drop_cols, errors="ignore").copy()
    out.attrs.update(attrs)
    return out


def _merge_expected_inbound_projection(
    shortage_df: pd.DataFrame,
    inbound_df: pd.DataFrame,
) -> pd.DataFrame:
    """Merge an authoritative product-grain inbound projection one-to-one."""
    if not isinstance(shortage_df, pd.DataFrame) or "제품코드" not in shortage_df.columns:
        raise ValueError("shortage product projection is invalid")
    if not isinstance(inbound_df, pd.DataFrame):
        raise TypeError("expected inbound product projection must be a DataFrame")
    required = {"제품코드", "입고예정수량"}
    if not inbound_df.empty and not required.issubset(inbound_df.columns):
        raise ValueError("expected inbound product projection columns are invalid")

    attrs = dict(getattr(shortage_df, "attrs", {}) or {})
    inbound_attrs = dict(getattr(inbound_df, "attrs", {}) or {})
    out = shortage_df.copy()
    out["제품코드"] = out["제품코드"].fillna("").astype(str).str.strip()
    inbound_product_count = 0
    attached_product_count = 0
    if inbound_df.empty:
        out["입고예정수량"] = 0.0
    else:
        inbound = inbound_df[["제품코드", "입고예정수량"]].copy()
        inbound["제품코드"] = inbound["제품코드"].fillna("").astype(str).str.strip()
        inbound["입고예정수량"] = pd.to_numeric(inbound["입고예정수량"], errors="coerce").fillna(0)
        inbound = inbound.loc[inbound["제품코드"].ne("")]
        if inbound["제품코드"].duplicated().any():
            raise ValueError("expected inbound product projection must be one row per product")
        inbound_product_count = int(len(inbound))
        shortage_products = set(out["제품코드"].tolist())
        attached_product_count = int(inbound["제품코드"].isin(shortage_products).sum())
        out = out.merge(inbound, on="제품코드", how="left", validate="one_to_one")
        out["입고예정수량"] = pd.to_numeric(out["입고예정수량"], errors="coerce").fillna(0)
    out["입고예정 반영 부족수량"] = (
        pd.to_numeric(out["부족예상수량"], errors="coerce").fillna(0)
        - pd.to_numeric(out["입고예정수량"], errors="coerce").fillna(0)
    ).clip(lower=0)
    out.attrs.update(attrs)
    out.attrs.update({
        "expected_inbound_attached": True,
        "expected_inbound_source_call_count": int(inbound_attrs.get("source_call_count") or 0),
        "expected_inbound_business_day_count": int(inbound_attrs.get("business_day_count") or 4),
        "expected_inbound_stock_scope": list(inbound_attrs.get("stock_scope") or []),
        "expected_inbound_full_default_scope": bool(inbound_attrs.get("full_default_scope", False)),
        "expected_inbound_scope_source": clean_text(inbound_attrs.get("scope_source")),
        "expected_inbound_selected_stock_count": int(inbound_attrs.get("selected_stock_count") or 0),
        "expected_inbound_default_stock_count": int(inbound_attrs.get("default_stock_count") or 0),
        "expected_inbound_blank_stock_location_included_rows": int(
            inbound_attrs.get("blank_stock_location_included_rows") or 0
        ),
        "expected_inbound_blank_stock_location_excluded_rows": inbound_attrs.get(
            "blank_stock_location_excluded_rows"
        ),
        "expected_inbound_product_rows": inbound_product_count,
        "expected_inbound_attached_product_count": attached_product_count,
        "expected_inbound_merge_grain": "제품코드",
        "expected_inbound_detail_dimensions_preserved": list(
            inbound_attrs.get("preserved_detail_dimensions")
            or ["단가적용처코드", "재고적용처코드", "재고위치코드"]
        ),
        "expected_inbound_historical_authority": clean_text(
            inbound_attrs.get("historical_authority")
        ),
    })
    return out

def _chunks(values: list[str], size: int):
    for i in range(0, len(values), size):
        yield values[i:i + size]


def _stock_query_batch_plan(
    *,
    stock_cd_count: int,
    io_gu_count: int,
    configured_value: Any = None,
) -> Dict[str, int]:
    """Keep stock-query product batches safely below SQL Server's bind limit."""
    raw_value = configured_value
    if raw_value is None:
        raw_value = os.getenv("SIMS_STOCK_QUERY_BATCH_SIZE")
    try:
        configured = int(str(raw_value).strip()) if raw_value is not None else DEFAULT_STOCK_QUERY_BATCH_SIZE
    except (TypeError, ValueError):
        configured = DEFAULT_STOCK_QUERY_BATCH_SIZE
    if configured <= 0:
        configured = DEFAULT_STOCK_QUERY_BATCH_SIZE

    # stock_month_to and io_gu_gcode are always bound.  Location and IO-code
    # selections each add one parameter per selected value.
    fixed_count = 2 + max(0, int(stock_cd_count)) + max(0, int(io_gu_count))
    safe_product_count = SQL_SERVER_PARAMETER_LIMIT - fixed_count - SQL_PARAMETER_SAFETY_MARGIN
    if safe_product_count < 1:
        raise ValueError("stock query fixed parameter count exceeds the safe SQL Server limit")
    effective = max(1, min(configured, safe_product_count))
    return {
        "configured_batch_size": configured,
        "effective_chunk_size": effective,
        "fixed_parameter_count": fixed_count,
        "stock_cd_parameter_count": max(0, int(stock_cd_count)),
        "io_gu_parameter_count": max(0, int(io_gu_count)),
        "total_parameter_count": fixed_count + effective,
    }


def _load_product_current_month_stock_movements(
    product_codes: list[str],
    *,
    stock_mode: str,
    date_to: str,
    stock_cd_list: Any = None,
    stock_cd: Any = None,
    stock_apply_cd: Any = None,
) -> pd.DataFrame:
    # Compatibility input only: stock application does not scope stock quantity.
    _ = stock_apply_cd
    codes = sorted({str(x or "").strip() for x in product_codes if str(x or "").strip()})
    columns = ["제품코드", "당월입고수량", "당월출고수량", "당월재고증감수량"]
    if not codes:
        return pd.DataFrame(columns=columns)

    date_to = _normalize_date_to(date_to)
    if not date_to:
        return pd.DataFrame(columns=columns)
    date_from = f"{date_to[:6]}01"

    real_mode = str(stock_mode or "").strip() == "real"
    io_prefixes = stock_movement_io_prefixes(stock_mode)
    inbound_prefix_sql = ", ".join(f"'{value}'" for value in io_prefixes["inbound"])
    outbound_prefix_sql = ", ".join(f"'{value}'" for value in io_prefixes["outbound"])
    in_date_field = "T.Rd11_In_YyMmDd" if real_mode else "T.Rd11_Trans_YyMmDd"
    out_date_field = "T.Rd12_Out_YyMmDd" if real_mode else "T.Rd12_Trans_YyMmDd"
    in_qty_expr = (
        "CAST(ISNULL(T.Rd11_Quantity, 0) AS FLOAT) + CAST(ISNULL(T.Rd11_Oquantity, 0) AS FLOAT)"
        if real_mode
        else "CAST(ISNULL(T.Rd11_Quantity, 0) AS FLOAT)"
    )
    out_qty_expr = (
        "CAST(ISNULL(T.Rd12_Quantity, 0) AS FLOAT) + CAST(ISNULL(T.Rd12_Oquantity, 0) AS FLOAT)"
        if real_mode
        else "CAST(ISNULL(T.Rd12_Quantity, 0) AS FLOAT)"
    )
    stock_codes = _clean_list_param(stock_cd_list)
    if not stock_codes and clean_text(stock_cd):
        stock_codes = [clean_text(stock_cd)]

    def _stock_filter(field: str, bind_params: Dict[str, Any], prefix: str) -> str:
        if not stock_codes:
            return ""
        names: list[str] = []
        for i, cd in enumerate(stock_codes):
            key = f"{prefix}_stock_cd_{i}"
            bind_params[key] = clean_text(cd)
            names.append(f"%({key})s")
        return f"\n      AND {field} IN ({', '.join(names)})"

    def _query_batch(batch_codes: list[str]) -> pd.DataFrame:
        bind_params: Dict[str, Any] = {
            "date_from": date_from,
            "date_to": date_to,
            "io_gu_gcode": "0012",
        }
        placeholders: list[str] = []
        for i, cd in enumerate(batch_codes):
            key = f"cd{i}"
            bind_params[key] = cd
            placeholders.append(f"%({key})s")

        in_stock_filter = _stock_filter("T.Rd11_Stock_Cd", bind_params, "in")
        out_stock_filter = _stock_filter("T.Rd12_Stock_Cd", bind_params, "out")
        sql = f"""
WITH InAgg AS (
    SELECT
        LTRIM(RTRIM(T.Rd11_Physic_Cd)) AS [제품코드],
        SUM({in_qty_expr}) AS [당월입고수량]
    FROM dbo.Rddbc110 AS T WITH (NOLOCK)
    WHERE T.Rd11_Physic_Cd IN ({",".join(placeholders)})
      AND NULLIF(LTRIM(RTRIM({in_date_field})), '') IS NOT NULL
      AND {in_date_field} >= %(date_from)s
      AND {in_date_field} <= %(date_to)s
      AND T.Rd11_Io_Gu_Gcode = %(io_gu_gcode)s
      AND LEFT(LTRIM(RTRIM(T.Rd11_Io_Gu)), 1) IN ({inbound_prefix_sql})
      {in_stock_filter}
    GROUP BY LTRIM(RTRIM(T.Rd11_Physic_Cd))
),
OutAgg AS (
    SELECT
        LTRIM(RTRIM(T.Rd12_Physic_Cd)) AS [제품코드],
        SUM({out_qty_expr}) AS [당월출고수량]
    FROM dbo.Rddbc120 AS T WITH (NOLOCK)
    WHERE T.Rd12_Physic_Cd IN ({",".join(placeholders)})
      AND NULLIF(LTRIM(RTRIM({out_date_field})), '') IS NOT NULL
      AND {out_date_field} >= %(date_from)s
      AND {out_date_field} <= %(date_to)s
      AND T.Rd12_Io_Gu_Gcode = %(io_gu_gcode)s
      AND LEFT(LTRIM(RTRIM(T.Rd12_Io_Gu)), 1) IN ({outbound_prefix_sql})
      {out_stock_filter}
    GROUP BY LTRIM(RTRIM(T.Rd12_Physic_Cd))
)
SELECT
    COALESCE(I.[제품코드], O.[제품코드]) AS [제품코드],
    CAST(ISNULL(I.[당월입고수량], 0) AS FLOAT) AS [당월입고수량],
    CAST(ISNULL(O.[당월출고수량], 0) AS FLOAT) AS [당월출고수량],
    CAST(ISNULL(I.[당월입고수량], 0) - ISNULL(O.[당월출고수량], 0) AS FLOAT) AS [당월재고증감수량]
FROM InAgg AS I
FULL OUTER JOIN OutAgg AS O
    ON I.[제품코드] = O.[제품코드]
"""
        df = query_to_df(sql, bind_params)
        return df if isinstance(df, pd.DataFrame) else pd.DataFrame(columns=columns)

    frames: list[pd.DataFrame] = []
    for batch in _chunks(codes, 1800):
        df = _query_batch(batch)
        if df is not None and not df.empty:
            frames.append(df)
    if not frames:
        return pd.DataFrame(columns=columns)
    out = pd.concat(frames, ignore_index=True)
    for c in columns:
        if c not in out.columns:
            out[c] = 0 if c != "제품코드" else ""
    out["제품코드"] = out["제품코드"].fillna("").astype(str).str.strip()
    for c in ["당월입고수량", "당월출고수량", "당월재고증감수량"]:
        out[c] = pd.to_numeric(out[c], errors="coerce").fillna(0)
    return out.groupby("제품코드", as_index=False)[["당월입고수량", "당월출고수량", "당월재고증감수량"]].sum()


def _load_product_current_stock(
    product_codes: list[str],
    *,
    stock_mode: str,
    month_to: str,
    date_to: Any = None,
    policy_date: Any = None,
    stock_cd_list: Any = None,
    stock_cd: Any = None,
    stock_apply_cd: Any = None,
    ignored_io_gu_count: int = 0,
    product_scope_params: Optional[Mapping[str, Any]] = None,
    order_real_stock_full_sum: bool = False,
) -> pd.DataFrame:
    """
    품목별 재고부족현황의 현재고를 월집계 누계로 가져온다.

    요청 product code 집합은 현재고를 붙일 authoritative product universe다.
    Dashboard 제품 scope가 있더라도 이 집합이 한 safe batch에 들어가면 exact
    code query를 사용한다. 그보다 크면 DB에서 profile scope를 한 번 적용하고
    Python에서 authoritative code 집합으로 다시 제한한다.
    """
    # Compatibility input only: stock application does not scope stock quantity.
    _ = stock_apply_cd
    t0 = time.perf_counter()
    measurement = get_active_dashboard_query_measurement()
    codes = [str(x or "").strip() for x in product_codes if str(x or "").strip()]
    codes = sorted(set(codes))

    stock_codes = _clean_list_param(stock_cd_list)
    if not stock_codes and clean_text(stock_cd):
        stock_codes = [clean_text(stock_cd)]
    stock_codes = [clean_text(x) for x in stock_codes if clean_text(x)]
    batch_plan_started = time.perf_counter()
    batch_plan = _stock_query_batch_plan(stock_cd_count=len(stock_codes), io_gu_count=0)
    scope_bind_params = dict(product_scope_params or {})
    scope_clauses = build_dashboard_product_dimension_scope_predicates(
        scope_bind_params,
        scope_bind_params,
        product_alias="P_SCOPE",
    )
    exact_product_single_batch = (
        bool(scope_clauses)
        and bool(codes)
        and len(codes) <= batch_plan["effective_chunk_size"]
    )
    use_profile_scope_query = bool(scope_clauses) and not exact_product_single_batch
    stock_query_strategy = (
        "exact_product_single_batch"
        if exact_product_single_batch
        else "profile_scope_single_query"
        if use_profile_scope_query
        else "product_code_batches"
    )
    if measurement is not None:
        measurement.add_phase(
            phase="stock_batch_plan",
            source_name="stock",
            input_rows=len(codes),
            result_rows=len(codes),
            elapsed_ms=int((time.perf_counter() - batch_plan_started) * 1000),
        )

    if order_real_stock_full_sum and stock_mode != "real":
        raise ValueError("발주계산 전체기간 재고는 실재고만 사용할 수 있습니다.")
    spec = _stock_current_monthly_spec(stock_mode)
    table = spec["table"]
    pfx = spec["prefix"]
    qty_col = spec["qty_col"]
    amt_col = spec["amt_col"]
    unit_col = spec["unit_col"]
    fallback_unit_col = spec["fallback_unit_col"]
    source_policy_started = time.perf_counter()
    source_policy = _resolve_period_source_policy({"date_to": date_to, "policy_date": policy_date})
    stock_month_to = _normalize_month(month_to) or source_policy["effective_month_to"]
    detail_date_to = str(source_policy.get("effective_date_to") or "")
    use_mid_month_detail = bool(source_policy.get("use_hybrid")) and not order_real_stock_full_sum
    monthly_stock_month_to = _prev_yyyymm(detail_date_to[:6]) if use_mid_month_detail else stock_month_to
    if not monthly_stock_month_to:
        monthly_stock_month_to = stock_month_to
    inbound_prefix_sql = ", ".join(f"'{value}'" for value in spec["inbound_io_prefixes"])
    outbound_prefix_sql = ", ".join(f"'{value}'" for value in spec["outbound_io_prefixes"])
    if measurement is not None:
        measurement.add_phase(
            phase="stock_source_policy",
            source_name="stock",
            input_rows=len(codes),
            result_rows=len(codes),
            elapsed_ms=int((time.perf_counter() - source_policy_started) * 1000),
        )

    def _with_stock_attrs(
        df: pd.DataFrame,
        *,
        batches: int,
        elapsed: float,
        sql_elapsed: float = 0.0,
        aggregate_elapsed: float = 0.0,
    ) -> pd.DataFrame:
        df.attrs["stock_source_table"] = spec["source_table"]
        df.attrs["stock_source_label"] = (
            "실재고월집계(Rddbc210) 전체기간 누계"
            if order_real_stock_full_sum
            else f"전월말 {spec['source_label']} + 당월 입출고상세"
            if use_mid_month_detail else spec["source_label"]
        )
        df.attrs["stock_cutoff_month"] = (
            "" if order_real_stock_full_sum else detail_date_to if use_mid_month_detail else stock_month_to
        )
        df.attrs["stock_query_codes"] = len(codes)
        df.attrs["stock_query_batches"] = batches
        df.attrs["stock_query_elapsed_sec"] = elapsed
        df.attrs["stock_sql_ms"] = int(sql_elapsed * 1000)
        df.attrs["stock_aggregate_ms"] = int(aggregate_elapsed * 1000)
        df.attrs["current_stock_io_filter_applied"] = False
        df.attrs["current_stock_io_tcode_parameter_count"] = 0
        df.attrs["selected_io_count_ignored"] = max(0, int(ignored_io_gu_count or 0))
        df.attrs["stock_query_mode"] = stock_query_strategy
        df.attrs["stock_profile_scope_applied"] = use_profile_scope_query
        df.attrs.update(batch_plan)
        return df

    if not codes:
        return _with_stock_attrs(pd.DataFrame(), batches=0, elapsed=0.0)

    if str(stock_mode or "").strip() == "real":
        in_qty_expr = (
            f"CAST(ISNULL(M.{pfx}_In_Quantity, 0) AS FLOAT)"
            f" + CAST(ISNULL(M.{pfx}_In_Oquantity, 0) AS FLOAT)"
        )
        out_qty_expr = (
            f"CAST(ISNULL(M.{pfx}_Out_Quantity, 0) AS FLOAT)"
            f" + CAST(ISNULL(M.{pfx}_Out_Oquantity, 0) AS FLOAT)"
        )
    else:
        in_qty_expr = f"CAST(ISNULL(M.{pfx}_In_Quantity, 0) AS FLOAT)"
        out_qty_expr = f"CAST(ISNULL(M.{pfx}_Out_Quantity, 0) AS FLOAT)"

    if order_real_stock_full_sum:
        inbound_aggregate = f"SUM({in_qty_expr})"
        outbound_aggregate = f"SUM({out_qty_expr})"
        stock_aggregate = (
            f"SUM(ISNULL(M.{pfx}_In_Quantity, 0) + ISNULL(M.{pfx}_In_Oquantity, 0) "
            f"- ISNULL(M.{pfx}_Out_Quantity, 0) - ISNULL(M.{pfx}_Out_Oquantity, 0))"
        )
        stock_source_filter = ""
    else:
        inbound_aggregate = (
            f"SUM(CASE WHEN LEFT(LTRIM(RTRIM(M.{pfx}_Io_Gu)), 1) IN ({inbound_prefix_sql}) "
            f"THEN {in_qty_expr} ELSE 0 END)"
        )
        outbound_aggregate = (
            f"SUM(CASE WHEN LEFT(LTRIM(RTRIM(M.{pfx}_Io_Gu)), 1) IN ({outbound_prefix_sql}) "
            f"THEN {out_qty_expr} ELSE 0 END)"
        )
        stock_aggregate = (
            f"SUM(CASE WHEN LEFT(LTRIM(RTRIM(M.{pfx}_Io_Gu)), 1) IN ({inbound_prefix_sql}) "
            f"THEN {in_qty_expr} ELSE 0 END - "
            f"CASE WHEN LEFT(LTRIM(RTRIM(M.{pfx}_Io_Gu)), 1) IN ({outbound_prefix_sql}) "
            f"THEN {out_qty_expr} ELSE 0 END)"
        )
        stock_source_filter = (
            f"AND M.{pfx}_Stock_YyMm <= %(stock_month_to)s\n"
            f"      AND M.{pfx}_Io_Gu_Gcode = %(io_gu_gcode)s\n"
            f"      AND LEFT(LTRIM(RTRIM(M.{pfx}_Io_Gu)), 1) IN "
            f"({inbound_prefix_sql}, {outbound_prefix_sql})"
        )

    def _query_batch(batch_codes: list[str]) -> pd.DataFrame:
        bind_params: Dict[str, Any] = {} if order_real_stock_full_sum else {
            "stock_month_to": monthly_stock_month_to,
            "io_gu_gcode": "0012",
        }
        placeholders: list[str] = []

        for i, cd in enumerate(batch_codes):
            key = f"cd{i}"
            bind_params[key] = cd
            placeholders.append(f"%({key})s")

        stock_filter_sql = ""
        if stock_codes:
            stock_names: list[str] = []
            for i, cd in enumerate(stock_codes):
                key = f"stock_cd_{i}"
                bind_params[key] = cd
                stock_names.append(f"%({key})s")
            stock_filter_sql = f"\n      AND M.{pfx}_Stock_Cd IN ({', '.join(stock_names)})"
        if len(bind_params) >= SQL_SERVER_PARAMETER_LIMIT:
            raise ValueError("stock query parameter count reached the SQL Server limit")

        sql = f"""
WITH StockAgg AS (
    SELECT
        M.{pfx}_Physic_Cd AS [제품코드_RAW],

        {inbound_aggregate} AS [입고총수량],
        {outbound_aggregate} AS [출고총수량],
        {stock_aggregate} AS [현재재고수량원본],

        SUM(
            CAST(ISNULL(M.{pfx}_In_Supply_Price, 0) AS FLOAT)
        ) AS [입고공급가액합계]

    FROM {table} AS M WITH (NOLOCK)

    WHERE M.{pfx}_Physic_Cd IN ({",".join(placeholders)})
      {stock_source_filter}
      {stock_filter_sql}

    GROUP BY
        M.{pfx}_Physic_Cd
)
SELECT
    LTRIM(RTRIM(S.[제품코드_RAW])) AS [제품코드],

    CAST(ISNULL(S.[현재재고수량원본], 0) AS FLOAT) AS [{qty_col}],

    CAST(
        CASE
            WHEN ABS(ISNULL(S.[입고총수량], 0)) > 0
                THEN ISNULL(S.[입고공급가액합계], 0) / NULLIF(S.[입고총수량], 0)
            ELSE ISNULL(P.{fallback_unit_col}, 0)
        END
        AS FLOAT
    ) AS [{unit_col}],

    CAST(
        ISNULL(S.[현재재고수량원본], 0)
        *
        CASE
            WHEN ABS(ISNULL(S.[입고총수량], 0)) > 0
                THEN ISNULL(S.[입고공급가액합계], 0) / NULLIF(S.[입고총수량], 0)
            ELSE ISNULL(P.{fallback_unit_col}, 0)
        END
        AS FLOAT
    ) AS [{amt_col}]

FROM StockAgg AS S

LEFT JOIN dbo.Rddbc040 AS P WITH (NOLOCK)
    ON S.[제품코드_RAW] = P.Rd04_Physic_Cd
OPTION (RECOMPILE)
"""

        batch_df = query_to_df(sql, bind_params)
        if batch_df is None:
            return pd.DataFrame()
        return batch_df

    def _query_profile_scope() -> pd.DataFrame:
        bind_params: Dict[str, Any] = dict(scope_bind_params)
        if not order_real_stock_full_sum:
            bind_params.update({
                "stock_month_to": monthly_stock_month_to,
                "io_gu_gcode": "0012",
            })
        stock_filter_sql = ""
        if stock_codes:
            stock_names: list[str] = []
            for i, cd in enumerate(stock_codes):
                key = f"stock_cd_{i}"
                bind_params[key] = cd
                stock_names.append(f"%({key})s")
            stock_filter_sql = f"\n      AND M.{pfx}_Stock_Cd IN ({', '.join(stock_names)})"
        scope_filter_sql = "\n      AND " + "\n      AND ".join(scope_clauses)
        sql = f"""
WITH StockAgg AS (
    SELECT
        M.{pfx}_Physic_Cd AS [제품코드_RAW],
        {inbound_aggregate} AS [입고총수량],
        {outbound_aggregate} AS [출고총수량],
        {stock_aggregate} AS [현재재고수량원본],
        SUM(CAST(ISNULL(M.{pfx}_In_Supply_Price, 0) AS FLOAT)) AS [입고공급가액합계]
    FROM {table} AS M WITH (NOLOCK)
    WHERE 1=1
      {stock_source_filter}
      {stock_filter_sql}
      AND EXISTS (
          SELECT 1
          FROM dbo.Rddbc040 AS P_SCOPE WITH (NOLOCK)
          WHERE P_SCOPE.Rd04_Physic_Cd = M.{pfx}_Physic_Cd
            {scope_filter_sql}
      )
    GROUP BY M.{pfx}_Physic_Cd
)
SELECT
    LTRIM(RTRIM(S.[제품코드_RAW])) AS [제품코드],
    CAST(ISNULL(S.[현재재고수량원본], 0) AS FLOAT) AS [{qty_col}],
    CAST(CASE WHEN ABS(ISNULL(S.[입고총수량], 0)) > 0
              THEN ISNULL(S.[입고공급가액합계], 0) / NULLIF(S.[입고총수량], 0)
              ELSE ISNULL(P.{fallback_unit_col}, 0) END AS FLOAT) AS [{unit_col}],
    CAST(ISNULL(S.[현재재고수량원본], 0)
         * CASE WHEN ABS(ISNULL(S.[입고총수량], 0)) > 0
                THEN ISNULL(S.[입고공급가액합계], 0) / NULLIF(S.[입고총수량], 0)
                ELSE ISNULL(P.{fallback_unit_col}, 0) END AS FLOAT) AS [{amt_col}]
FROM StockAgg AS S
LEFT JOIN dbo.Rddbc040 AS P WITH (NOLOCK)
    ON S.[제품코드_RAW] = P.Rd04_Physic_Cd
OPTION (RECOMPILE)
"""
        scoped_df = query_to_df(sql, bind_params)
        if scoped_df is None or scoped_df.empty:
            return pd.DataFrame()
        normalized = scoped_df["제품코드"].fillna("").astype(str).str.strip()
        return scoped_df.loc[normalized.isin(set(codes))].copy()

    # The effective size accounts for every non-product parameter in the
    # statement, rather than assuming a fixed product-only chunk size.
    chunk_size = batch_plan["effective_chunk_size"]
    batches = [codes] if use_profile_scope_query else list(_chunks(codes, chunk_size))
    frames: list[pd.DataFrame] = []

    sql_started_at = time.perf_counter()
    with dashboard_measurement_phase(
        measurement,
        source="stock",
        phase="stock_batch_query",
        source_mode=str(stock_mode or ""),
        input_rows=len(codes),
    ) if measurement is not None else nullcontext({}) as phase_state:
        if use_profile_scope_query:
            batch_df = _query_profile_scope()
            if batch_df is not None and not batch_df.empty:
                frames.append(batch_df)
        else:
            for batch in batches:
                batch_df = _query_batch(batch)
                if batch_df is not None and not batch_df.empty:
                    frames.append(batch_df)
        if isinstance(phase_state, dict):
            phase_state["result_rows"] = sum(len(frame) for frame in frames)
            phase_state["result_cols"] = max((len(frame.columns) for frame in frames), default=0)
    sql_elapsed = time.perf_counter() - sql_started_at
    aggregate_started_at = time.perf_counter()

    with dashboard_measurement_phase(
        measurement,
        source="stock",
        phase="stock_batch_concat",
        source_mode=str(stock_mode or ""),
        input_rows=sum(len(frame) for frame in frames),
    ) if measurement is not None else nullcontext({}) as phase_state:
        if frames:
            stock_df = pd.concat(frames, ignore_index=True)
        else:
            stock_df = pd.DataFrame()
        if isinstance(phase_state, dict):
            phase_state["result_rows"] = len(stock_df)
            phase_state["result_cols"] = len(stock_df.columns)
            phase_state["copy_occurred"] = bool(frames)

    if use_mid_month_detail:
        movement_df = _load_product_current_month_stock_movements(
            codes,
            stock_mode=stock_mode,
            date_to=detail_date_to,
            stock_cd_list=stock_cd_list,
            stock_cd=stock_cd,
        )
        if movement_df is not None and not movement_df.empty:
            if stock_df is None or stock_df.empty:
                stock_df = movement_df[["제품코드"]].copy()
                stock_df[qty_col] = 0
                stock_df[unit_col] = 0
                stock_df[amt_col] = 0
            stock_df["제품코드"] = stock_df["제품코드"].fillna("").astype(str).str.strip()
            stock_df = stock_df.merge(movement_df, on="제품코드", how="outer")
            for c in [qty_col, unit_col, amt_col, "당월입고수량", "당월출고수량", "당월재고증감수량"]:
                if c not in stock_df.columns:
                    stock_df[c] = 0
                stock_df[c] = pd.to_numeric(stock_df[c], errors="coerce").fillna(0)
            stock_df[qty_col] = stock_df[qty_col] + stock_df["당월재고증감수량"]
            stock_df[amt_col] = stock_df[qty_col] * stock_df[unit_col]

    with dashboard_measurement_phase(
        measurement,
        source="stock",
        phase="stock_current_normalize",
        source_mode=str(stock_mode or ""),
        input_rows=len(stock_df),
        input_cols=len(stock_df.columns),
    ) if measurement is not None else nullcontext({}) as phase_state:
        product_col = "제품코드"
        if not stock_df.empty and product_col in stock_df.columns:
            dup_count = int(stock_df[product_col].fillna("").astype(str).str.strip().duplicated().sum())
            if dup_count:
                log.warning(
                    "[analytics.stock.load.duplicate_product_code] duplicates=%s codes=%s batches=%s",
                    dup_count,
                    len(codes),
                    len(batches),
                )
        if isinstance(phase_state, dict):
            phase_state["result_rows"] = len(stock_df)
            phase_state["result_cols"] = len(stock_df.columns)

    aggregate_elapsed = time.perf_counter() - aggregate_started_at
    elapsed = time.perf_counter() - t0
    stock_df = _with_stock_attrs(
        stock_df,
        batches=len(batches),
        elapsed=elapsed,
        sql_elapsed=sql_elapsed,
        aggregate_elapsed=aggregate_elapsed,
    )
    log.info(
        "[analytics.stock.load.perf] strategy=%s codes=%s batches=%s rows=%s elapsed=%.3fs sql_ms=%s aggregate_ms=%s stock_mode=%s stock_cutoff_month=%s configured_batch_size=%s effective_chunk_size=%s fixed_parameter_count=%s stock_cd_parameter_count=%s io_gu_parameter_count=%s total_parameter_count=%s",
        stock_query_strategy,
        len(codes),
        len(batches),
        len(stock_df),
        elapsed,
        int(sql_elapsed * 1000),
        int(aggregate_elapsed * 1000),
        stock_mode,
        "all" if order_real_stock_full_sum else detail_date_to if use_mid_month_detail else stock_month_to,
        batch_plan["configured_batch_size"],
        batch_plan["effective_chunk_size"],
        batch_plan["fixed_parameter_count"],
        batch_plan["stock_cd_parameter_count"],
        batch_plan["io_gu_parameter_count"],
        batch_plan["total_parameter_count"],
    )

    return stock_df

def _month_qty_columns(df: pd.DataFrame) -> list[str]:
    if df is None or df.empty:
        return []

    cols = []
    for c in df.columns:
        s = str(c or "")
        if s.endswith(" 수량") and len(s) >= 8 and s[:4].isdigit():
            cols.append(c)

    return sorted(cols)


def _build_qty_workforward_metrics_from_wide(
    df: pd.DataFrame,
    qty_month_pairs: list[tuple[str, str]],
    params: Optional[Dict[str, Any]] = None,
) -> pd.DataFrame:
    if df is None or df.empty or "제품코드" not in df.columns or not qty_month_pairs:
        return pd.DataFrame()

    frames: list[pd.DataFrame] = []
    for month, col in qty_month_pairs:
        if col not in df.columns:
            continue
        part = df[["제품코드", col]].copy()
        part["기준월"] = month
        part["수요수량"] = pd.to_numeric(part[col], errors="coerce").fillna(0)
        frames.append(part[["제품코드", "기준월", "수요수량"]])

    if not frames:
        return pd.DataFrame()

    monthly = (
        pd.concat(frames, ignore_index=True)
        .groupby(["제품코드", "기준월"], dropna=False, as_index=False)["수요수량"]
        .sum()
        .sort_values(["제품코드", "기준월"])
        .reset_index(drop=True)
    )
    months = sorted({_parse_yyyymm(v) for v in monthly["기준월"].dropna().tolist()})
    _completed_months, evaluation_month, _future_months = _split_sales_period_months(months, params)

    grp = monthly.groupby("제품코드", dropna=False)
    monthly["_이전월수요"] = grp["수요수량"].shift(1)
    monthly["평가월 이전 완료월수"] = grp.cumcount()
    monthly["완료월총수요수량"] = grp["수요수량"].cumsum().shift(1)
    monthly["완료월총수요수량"] = monthly["완료월총수요수량"].where(monthly["평가월 이전 완료월수"] > 0, 0).fillna(0)
    monthly["완료월평균수요수량"] = (
        monthly["완료월총수요수량"] / monthly["평가월 이전 완료월수"].replace(0, 1)
    ).where(monthly["평가월 이전 완료월수"] > 0, 0)
    monthly["최근3개월평균수요수량"] = (
        monthly.groupby("제품코드", dropna=False)["_이전월수요"]
        .rolling(3, min_periods=1)
        .mean()
        .reset_index(level=0, drop=True)
        .fillna(0)
    )
    monthly["최근6개월평균수요수량"] = (
        monthly.groupby("제품코드", dropna=False)["_이전월수요"]
        .rolling(6, min_periods=1)
        .mean()
        .reset_index(level=0, drop=True)
        .fillna(0)
    )
    monthly["직전3개월평균수요수량"] = (
        monthly.groupby("제품코드", dropna=False)["수요수량"]
        .shift(4)
        .groupby(monthly["제품코드"], dropna=False)
        .rolling(3, min_periods=3)
        .mean()
        .reset_index(level=0, drop=True)
        .fillna(0)
    )
    monthly["최근3개월대직전3개월증감률"] = [
        _pct_change(recent3, previous3)
        for recent3, previous3 in zip(
            monthly["최근3개월평균수요수량"].tolist(),
            monthly["직전3개월평균수요수량"].tolist(),
        )
    ]
    monthly["수요증감률"] = [
        _pct_change(r3, r6)
        for r3, r6 in zip(monthly["최근3개월평균수요수량"].tolist(), monthly["최근6개월평균수요수량"].tolist())
    ]
    projection_src = pd.DataFrame({
        "완료월총매출": monthly["완료월총수요수량"],
        "완료월수": monthly["평가월 이전 완료월수"],
        "완료월평균매출": monthly["완료월평균수요수량"],
        "월평균매출": monthly["완료월평균수요수량"],
        "최근3개월평균매출": monthly["최근3개월평균수요수량"],
        "최근6개월평균매출": monthly["최근6개월평균수요수량"],
        "최근3개월증감률": monthly["수요증감률"],
        "매출발생월수": monthly["평가월 이전 완료월수"],
        "추세판정": "",
    })
    projection_label, projection_rate, projection_qty, _projection_grade = _vectorized_forecast_projection(
        projection_src
    )
    if not projection_src.empty:
        monthly["수요예상기준"] = projection_label.replace({
            "최근3개월평균매출": "최근3개월평균수요수량",
            "최근6개월평균매출": "최근6개월평균수요수량",
            "완료월평균매출": "완료월평균수요수량",
            "월평균매출": "완료월평균수요수량",
            "자료부족": "비교자료부족",
        })
        monthly["수요적용증감률"] = projection_rate
        monthly["평가월 예상수요수량"] = projection_qty
    else:
        monthly["수요예상기준"] = "비교자료부족"
        monthly["수요적용증감률"] = 0
        monthly["평가월 예상수요수량"] = 0
    monthly["예상기준월수량"] = np.select(
        [
            projection_src["최근3개월평균매출"].gt(0),
            projection_src["최근6개월평균매출"].gt(0),
            projection_src["완료월평균매출"].gt(0),
            projection_src["월평균매출"].gt(0),
        ],
        [
            projection_src["최근3개월평균매출"],
            projection_src["최근6개월평균매출"],
            projection_src["완료월평균매출"],
            projection_src["월평균매출"],
        ],
        default=0.0,
    )
    monthly.loc[monthly["평가월 이전 완료월수"] <= 0, "평가월 예상수요수량"] = 0
    monthly.loc[monthly["평가월 이전 완료월수"] <= 0, "예상기준월수량"] = 0
    monthly["평가월 실제수요수량"] = monthly["수요수량"]
    monthly["평가월 잔여예상수요수량"] = (monthly["평가월 예상수요수량"] - monthly["평가월 실제수요수량"]).clip(lower=0)
    monthly["평가월 수요진척률"] = [
        (actual / expected * 100) if abs(float(expected or 0)) >= 1e-12 else 0
        for actual, expected in zip(monthly["평가월 실제수요수량"].tolist(), monthly["평가월 예상수요수량"].tolist())
    ]

    if evaluation_month:
        monthly = monthly[monthly["기준월"].astype(str) == evaluation_month].copy()
    return monthly.drop(columns=[c for c in ["_이전월수요"] if c in monthly.columns])


def get_stock_shortage_df(
    params: Optional[Dict[str, Any]] = None,
    sales_raw_df: Optional[pd.DataFrame] = None,
    sales_forecast_df: Optional[pd.DataFrame] = None,
    product_universe_df: Optional[pd.DataFrame] = None,
    expected_inbound_df: Optional[pd.DataFrame] = None,
    *,
    include_expected_inbound: bool = False,
    order_real_stock_full_sum: bool = False,
) -> pd.DataFrame:
    """
    품목별 재고부족현황 1차.

    기준:
    - 판매/출고 흐름: get_sales_forecast_df() 재사용
    - 현재재고: Rddbc210/Rddbc220 누계와 필요 시 평가월 Rddbc110/Rddbc120 상세
    - 부족판정: 최근 수량 평균 대비 현재재고 커버월수
    """
    params = coalesce_params(params)
    params = normalize_stock_shortage_time_axis(params)
    params = _apply_month_or_date_params(params)
    params = _apply_period_source_policy_params(params)
    t0 = time.perf_counter()
    measurement = get_active_dashboard_query_measurement()

    def _record_stock_phase(
        phase: str,
        started_at: float,
        *,
        input_df: Optional[pd.DataFrame] = None,
        result_df: Optional[pd.DataFrame] = None,
    ) -> None:
        if measurement is None:
            return
        measurement.add_phase(
            phase=phase,
            source_name="stock",
            input_rows=0 if input_df is None else len(input_df),
            result_rows=0 if result_df is None else len(result_df),
            input_cols=0 if input_df is None else len(input_df.columns),
            result_cols=0 if result_df is None else len(result_df.columns),
            elapsed_ms=int((time.perf_counter() - started_at) * 1000),
            copy_occurred=input_df is not result_df,
        )

    params_started = time.perf_counter()
    stock_mode = "real" if order_real_stock_full_sum else str(params.get("stock_mode") or "real").strip()
    stock_label = _stock_mode_label(stock_mode)
    source_labels = _stock_shortage_source_labels(params, stock_mode=stock_mode)
    if order_real_stock_full_sum:
        source_labels.update({
            "display_source": "발주계산 실재고(Rddbc210) 전체기간 누계",
            "stock_source": "실재고월집계(Rddbc210) 전체기간 누계",
            "use_hybrid_detail": False,
        })
    _record_stock_phase("stock_params_prepare", params_started)

    universe_started = time.perf_counter()
    forecast_raw = sales_raw_df
    if (
        not isinstance(sales_forecast_df, pd.DataFrame)
        and not isinstance(forecast_raw, pd.DataFrame)
        and bool(params.get("_order_product_month_forecast"))
    ):
        from app.services.dashboard_narrow_sales_candidate_service import (
            load_order_product_month_sales,
        )

        forecast_raw = load_order_product_month_sales(params)
    base = (
        sales_forecast_df.copy()
        if isinstance(sales_forecast_df, pd.DataFrame)
        else get_sales_forecast_df(params, raw_df=forecast_raw)
    )
    forecast_attrs = dict(getattr(base, "attrs", {}) or {})
    t_base = time.perf_counter()
    # ``None`` means normal Dashboard scope.  An explicit DataFrame, including
    # an empty one, is a supplier-filtered master universe and must constrain
    # the result rather than silently falling back to sales products.
    master_universe_applied = isinstance(product_universe_df, pd.DataFrame)
    universe = product_universe_df.copy() if master_universe_applied else pd.DataFrame()
    if not universe.empty:
        if "product_code" in universe.columns and "제품코드" not in universe.columns:
            universe = universe.rename(columns={"product_code": "제품코드"})
        if "제품코드" in universe.columns:
            universe["제품코드"] = universe["제품코드"].fillna("").astype(str).str.strip()
            universe = universe.loc[universe["제품코드"].ne("")].drop_duplicates("제품코드", keep="first")
        else:
            universe = pd.DataFrame()
    if master_universe_applied:
        if universe.empty:
            base = pd.DataFrame()
        elif base is None or base.empty:
            base = universe.copy()
        elif "제품코드" in base.columns:
            base = universe.merge(base, on="제품코드", how="left", suffixes=("", "_sales"))
            base.attrs.update(forecast_attrs)
    _record_stock_phase("stock_product_universe_prepare", universe_started, input_df=sales_forecast_df if isinstance(sales_forecast_df, pd.DataFrame) else sales_raw_df, result_df=base)
    if base is None or base.empty:
        log.info(
            "[analytics.stock_shortage.perf] base_empty elapsed=%.3fs meta=%s",
            t_base - t0,
            _safe_analytics_log_meta(params),
        )
        return pd.DataFrame()

    out = base.copy()

    if "제품코드" not in out.columns:
        return pd.DataFrame()

    product_codes = out["제품코드"].fillna("").astype(str).str.strip().tolist()

    stock_cutoff_month = _stock_current_cutoff_month(params)
    stock_spec = _stock_current_monthly_spec(stock_mode)
    current_stock_params, ignored_io_count = _copy_current_stock_params_without_io_scope(params)

    stock_df = _load_product_current_stock(
        product_codes,
        stock_mode=stock_mode,
        month_to=stock_cutoff_month,
        date_to=current_stock_params.get("date_to"),
        policy_date=current_stock_params.get("policy_date") or current_stock_params.get("as_of_date") or current_stock_params.get("today"),
        stock_cd_list=current_stock_params.get("stock_cd_list"),
        stock_cd=current_stock_params.get("stock_cd"),
        ignored_io_gu_count=ignored_io_count,
        product_scope_params=current_stock_params,
        order_real_stock_full_sum=order_real_stock_full_sum,
    )
    t_stock = time.perf_counter()
    log.info(
        "[analytics.current_stock_io_scope] tcode_filter_applied=False selected_io_count_ignored=%s stock_mode=%s",
        ignored_io_count,
        stock_mode,
    )

    if stock_df is None or stock_df.empty:
        out["장부재고수량"] = 0
        out["실재고수량"] = 0
        out["장부재고금액"] = 0
        out["실재고금액"] = 0
    else:
        stock_df = stock_df.copy()

        for c in [
            "장부재고수량",
            "실재고수량",
            "장부재고금액",
            "실재고금액",
            "장부재고평가단가",
            "실재고평가단가",
        ]:
            if c in stock_df.columns:
                stock_df[c] = pd.to_numeric(stock_df[c], errors="coerce").fillna(0)

        master_merge_started = time.perf_counter()
        out = out.merge(stock_df, on="제품코드", how="left")
        _record_stock_phase("stock_master_merge", master_merge_started, input_df=base, result_df=out)


    for c in ["장부재고수량", "실재고수량", "장부재고금액", "실재고금액"]:
        if c not in out.columns:
            out[c] = 0
        out[c] = pd.to_numeric(out[c], errors="coerce").fillna(0)

    sales_merge_started = time.perf_counter()
    qty_cols = _month_qty_columns(out)
    qty_month_pairs: list[tuple[str, str]] = []
    for c in qty_cols:
        label = str(c or "").strip()
        month = _parse_yyyymm(label[:7])
        if month:
            qty_month_pairs.append((month, c))
    qty_month_pairs = sorted(qty_month_pairs, key=lambda x: x[0])
    months = [m for m, _c in qty_month_pairs]
    qty_workforward = _build_qty_workforward_metrics_from_wide(out, qty_month_pairs, params)
    if qty_workforward is not None and not qty_workforward.empty:
        qty_cols_for_merge = [
            "제품코드",
            "평가월 이전 완료월수",
            "완료월총수요수량",
            "완료월평균수요수량",
            "최근3개월평균수요수량",
            "최근6개월평균수요수량",
            "직전3개월평균수요수량",
            "최근3개월대직전3개월증감률",
            "수요증감률",
            "수요적용증감률",
            "수요예상기준",
            "예상기준월수량",
            "평가월 예상수요수량",
            "평가월 실제수요수량",
            "평가월 잔여예상수요수량",
            "평가월 수요진척률",
        ]
        out = out.merge(
            qty_workforward[[c for c in qty_cols_for_merge if c in qty_workforward.columns]].drop_duplicates("제품코드"),
            on="제품코드",
            how="left",
            validate="one_to_one",
        )
    _record_stock_phase("stock_sales_forecast_merge", sales_merge_started, input_df=base, result_df=out)
    for c in [
        "평가월 이전 완료월수",
        "완료월총수요수량",
        "완료월평균수요수량",
        "최근3개월평균수요수량",
        "최근6개월평균수요수량",
        "직전3개월평균수요수량",
        "최근3개월대직전3개월증감률",
        "수요증감률",
        "수요적용증감률",
        "예상기준월수량",
        "평가월 예상수요수량",
        "평가월 실제수요수량",
        "평가월 잔여예상수요수량",
        "평가월 수요진척률",
    ]:
        if c not in out.columns:
            out[c] = 0
        out[c] = pd.to_numeric(out[c], errors="coerce").fillna(0)
    if "수요예상기준" not in out.columns:
        out["수요예상기준"] = "비교자료부족"
    out["완료월수"] = out["평가월 이전 완료월수"]
    out["완료월총출고수량"] = out["완료월총수요수량"]
    out["완료월평균출고수량"] = out["완료월평균수요수량"]
    out["월평균출고수량"] = out["완료월평균출고수량"]
    out["최근3개월평균수량"] = out["최근3개월평균수요수량"]
    out["최근6개월평균수량"] = out["최근6개월평균수요수량"]
    out["최근3개월평균출고수량"] = out["최근3개월평균수요수량"]
    out["최근6개월평균출고수량"] = out["최근6개월평균수요수량"]
    out["최근3개월수량증감률"] = out["수요증감률"]
    out["당월 현재출고수량"] = out["평가월 실제수요수량"]
    out["당월 예상출고수량"] = out["평가월 예상수요수량"]
    out["당월 잔여예상출고수량"] = out["평가월 잔여예상수요수량"]
    out["당월 출고진척률"] = out["평가월 수요진척률"]

    shortage_calc_started = time.perf_counter()
    stock_qty_col = _stock_qty_col(stock_mode)
    stock_amt_col = _stock_amt_col(stock_mode)
    stock_unit_col = "실재고평가단가" if stock_mode == "real" else "장부재고평가단가"

    out["재고기준"] = stock_label
    out["현재재고수량"] = pd.to_numeric(out[stock_qty_col], errors="coerce").fillna(0)
    out["현재재고금액"] = pd.to_numeric(out[stock_amt_col], errors="coerce").fillna(0)
    if stock_unit_col not in out.columns:
        out[stock_unit_col] = 0
    out["재고평가단가"] = pd.to_numeric(out[stock_unit_col], errors="coerce").fillna(0)

    out["1개월필요수량"] = out["예상기준월수량"]
    out["2개월필요수량"] = out["예상기준월수량"] * 2
    out["3개월필요수량"] = out["예상기준월수량"] * 3

    out["1개월부족수량"] = (out["1개월필요수량"] - out["현재재고수량"]).clip(lower=0)
    out["2개월부족수량"] = (out["2개월필요수량"] - out["현재재고수량"]).clip(lower=0)
    out["3개월부족수량"] = (out["3개월필요수량"] - out["현재재고수량"]).clip(lower=0)

    avg_qty = pd.to_numeric(out["예상기준월수량"], errors="coerce").fillna(0.0)
    stock_qty = pd.to_numeric(out["현재재고수량"], errors="coerce").fillna(0.0)
    positive_demand_stock = avg_qty.gt(0) & stock_qty.gt(0)
    out["재고커버월수"] = np.select(
        [avg_qty.le(0) & stock_qty.gt(0), positive_demand_stock],
        [999.0, stock_qty.div(avg_qty.where(avg_qty.ne(0), np.nan)).fillna(0.0)],
        default=0.0,
    )

    demand_exists = pd.concat(
        [
            pd.to_numeric(out.get(column, 0), errors="coerce").fillna(0.0).gt(0)
            for column in (
                "예상기준월수량",
                "평가월 예상수요수량",
                "평가월 실제수요수량",
                "평가월 잔여예상수요수량",
            )
        ],
        axis=1,
    ).any(axis=1)
    cover = pd.to_numeric(out["재고커버월수"], errors="coerce").fillna(0.0)
    out["부족등급"] = np.select(
        [
            avg_qty.le(0) & stock_qty.le(0) & demand_exists,
            avg_qty.le(0) & stock_qty.le(0) & ~demand_exists,
            avg_qty.le(0) & stock_qty.gt(0),
            avg_qty.gt(0) & stock_qty.le(0),
            cover.lt(1),
            cover.lt(2),
            cover.lt(3),
            cover.le(3),
        ],
        [
            "재고없음",
            "재고없음/수요없음",
            "수요관찰",
            "재고없음",
            "1개월내 부족",
            "2개월내 부족",
            "3개월내 부족",
            "3개월내 부족주의",
        ],
        default="정상",
    )

    remaining_out_qty = pd.to_numeric(out["당월 잔여예상출고수량"], errors="coerce").fillna(0)
    current_stock_qty = pd.to_numeric(out["현재재고수량"], errors="coerce").fillna(0)
    unit_price = pd.to_numeric(out["재고평가단가"], errors="coerce").fillna(0)
    out["예상월말재고수량"] = current_stock_qty - remaining_out_qty
    out["부족예상수량"] = (remaining_out_qty - current_stock_qty).clip(lower=0)
    out["부족예상금액"] = out["부족예상수량"] * unit_price.clip(lower=0)
    if include_expected_inbound:
        inbound_started = time.perf_counter()
        inbound = expected_inbound_df.copy() if isinstance(expected_inbound_df, pd.DataFrame) else None
        if inbound is None and str(source_labels.get("evaluation_mode") or "").startswith("historical"):
            inbound = pd.DataFrame(columns=["제품코드", "입고예정수량"])
            inbound.attrs.update({
                "source_call_count": 0,
                "business_day_count": 4,
                "historical_authority": "unavailable",
            })
        if inbound is None:
            from app.services.rddbc170_rddbc180_order_service import (
                get_expected_inbound_product_totals,
            )
            from app.services.ssai_analysis_profile_service import (
                resolve_company_default_stock_scope,
            )

            inbound_params = dict(params)
            stock_scope = _analytics_stock_scope(params)
            scope = resolve_company_default_stock_scope(
                company_id=get_current_company_id(),
                selected_codes=stock_scope,
                explicit_full=bool(params.get("_stock_scope_is_full_selection", False)),
            )
            inbound_params["_order_saved_stock_cd_list"] = scope.get("default_codes") or []
            inbound_params["include_blank_stock_cd"] = "00001" in stock_scope
            inbound_params["_today"] = dict(params.get("_period_source_policy") or {}).get(
                "effective_date_to"
            ) or params.get("date_to")
            inbound = get_expected_inbound_product_totals(inbound_params)
            inbound.attrs.update({
                "full_default_scope": bool(scope["is_full_default_scope"]),
                "scope_source": clean_text(scope.get("scope_source")),
                "selected_stock_count": int(scope.get("selected_count") or 0),
                "default_stock_count": int(scope.get("default_count") or 0),
                "scope_authority_status": clean_text(scope.get("status")),
            })
        out = _merge_expected_inbound_projection(out, inbound)
        if not out.attrs.get("expected_inbound_stock_scope"):
            out.attrs["expected_inbound_stock_scope"] = list(_analytics_stock_scope(params))
        out.attrs["expected_inbound_elapsed_s"] = round(time.perf_counter() - inbound_started, 6)
        log.info(
            "[analytics.expected_inbound_merge] full_default_scope=%s scope_source=%s "
            "selected_stock_count=%s default_stock_count=%s blank_included_rows=%s "
            "blank_excluded_rows=%s product_rows=%s attached_products=%s elapsed=%.3fs",
            out.attrs.get("expected_inbound_full_default_scope"),
            out.attrs.get("expected_inbound_scope_source"),
            out.attrs.get("expected_inbound_selected_stock_count"),
            out.attrs.get("expected_inbound_default_stock_count"),
            out.attrs.get("expected_inbound_blank_stock_location_included_rows"),
            out.attrs.get("expected_inbound_blank_stock_location_excluded_rows"),
            out.attrs.get("expected_inbound_product_rows"),
            out.attrs.get("expected_inbound_attached_product_count"),
            out.attrs.get("expected_inbound_elapsed_s"),
        )
    out["당월 재고충족률"] = (
        current_stock_qty.clip(lower=0)
        .div(remaining_out_qty.where(remaining_out_qty.gt(0), np.nan))
        .mul(100)
        .fillna(100.0)
    )
    fill_rate = pd.to_numeric(out["당월 재고충족률"], errors="coerce").fillna(0.0)
    shortage_qty = pd.to_numeric(out["부족예상수량"], errors="coerce").fillna(0.0)
    out["재고부족판정"] = np.select(
        [
            shortage_qty.gt(0),
            remaining_out_qty.le(0) & demand_exists,
            remaining_out_qty.le(0) & ~demand_exists,
            fill_rate.lt(120),
        ],
        ["부족", "적정", "수요없음", "주의"],
        default="적정",
    )
    _record_stock_phase("stock_shortage_calculation", shortage_calc_started, input_df=base, result_df=out)

    shortage_grade_filter = clean_text(
        params.get("shortage_grade") or params.get("shortage_grade_filter")
    )
    if shortage_grade_filter and shortage_grade_filter != "전체":
        out = out[
            out["부족등급"].fillna("").astype(str).str.strip() == shortage_grade_filter
        ].copy()

    # 표시/다운로드용 소수점 정리
    # - 재고부족현황 원본표에서 평균/예상/커버/필요/부족 수량이
    #   12.333333333 처럼 길게 보이지 않도록 2자리로 정리한다.
    shortage_decimal_cols = [
        "최근3개월평균수량",
        "최근6개월평균수량",
        "최근3개월평균출고수량",
        "최근6개월평균출고수량",
        "월평균출고수량",
        "완료월총출고수량",
        "완료월평균출고수량",
        "완료월총수요수량",
        "완료월평균수요수량",
        "최근3개월평균수요수량",
        "최근6개월평균수요수량",
        "수요증감률",
        "수요적용증감률",
        "평가월 예상수요수량",
        "평가월 실제수요수량",
        "평가월 잔여예상수요수량",
        "평가월 수요진척률",
        "예상기준월수량",
        "당월 예상출고수량",
        "당월 잔여예상출고수량",
        "예상월말재고수량",
        "부족예상수량",
        "입고예정수량",
        "입고예정 반영 부족수량",
        "부족예상금액",
        "재고커버월수",
        "1개월필요수량",
        "2개월필요수량",
        "3개월필요수량",
        "1개월부족수량",
        "2개월부족수량",
        "3개월부족수량",
    ]

    for c in shortage_decimal_cols:
        if c in out.columns:
            out[c] = pd.to_numeric(out[c], errors="coerce").fillna(0).round(2)

    front_cols = [c for c in [
        "제품코드",
        "제품명",
        "규격",
        "제조사명",
        "매입처명",
        "제품그룹명",
        "제품구분명",
        "제품분류명",
        "재고기준",

        "완료월평균출고수량",
        "최근3개월평균수요수량",
        "최근6개월평균수요수량",
        "수요증감률",
        "수요적용증감률",
        "평가월 예상수요수량",
        "평가월 실제수요수량",
        "평가월 잔여예상수요수량",
        "당월 현재출고수량",
        "당월 예상출고수량",
        "당월 잔여예상출고수량",
        "당월 출고진척률",
        "현재재고수량",
        "재고평가단가",
        "예상월말재고수량",
        "부족예상수량",
        "입고예정수량",
        "입고예정 반영 부족수량",
        "부족예상금액",
        "당월 재고충족률",
        "재고부족판정",
        "현재재고금액",
        "장부재고평가단가",
        "실재고평가단가",
        "완료월수",
        "완료월총출고수량",
        "최근3개월평균출고수량",
        "최근6개월평균출고수량",
        "최근3개월수량증감률",
        "최근3개월평균수량",

        "최근6개월평균수량",
        "월평균출고수량",
        "예상기준월수량",
        "재고커버월수",
        "1개월필요수량",
        "1개월부족수량",
        "2개월필요수량",
        "2개월부족수량",
        "3개월필요수량",
        "3개월부족수량",
        "부족등급",
        "총출고수량",
        "총매출액",
        "월평균매출",
        "최근3개월평균매출",
        "최근6개월평균매출",
        "추세판정",
        "예상등급",
        "매입처수",
        "거래처수",
        "재고적용처수",
    ] if c in out.columns]

    monthly_cols = [
        c for c in out.columns
        if isinstance(c, str) and (c.endswith(" 매출") or c.endswith(" 수량")) and c not in front_cols
    ]

    rest_cols = [c for c in out.columns if c not in front_cols + monthly_cols]
    out = out[front_cols + monthly_cols + rest_cols]

    out = out.sort_values(
        ["부족예상금액", "부족예상수량", "당월 재고충족률", "제품코드"],
        ascending=[False, False, True, True],
    ).reset_index(drop=True)

    if "순번" in out.columns:
        out = out.drop(columns=["순번"])

    out.insert(0, "순번", range(1, len(out) + 1))

    out["분석자료원"] = source_labels["display_source"]
    out["현재고원천"] = source_labels["stock_source"]

    risk_base_started = time.perf_counter()
    out = _finalize_stock_shortage_public_df(out)
    if (params.get("_order_product_month_forecast") and isinstance(forecast_raw, pd.DataFrame)
            and {"기준월", "제품코드", "유상발생", "유상완전성"}.issubset(forecast_raw)):
        month = pd.Period(params["evaluation_month"], freq="M") - 1
        previous = month.strftime("%Y%m")
        bounds = forecast_raw.attrs.get("paid_month_scope", ())
        if len(bounds) == 2 and all(bounds) and bounds[0] <= previous <= bounds[1]:
            evidence = forecast_raw.loc[forecast_raw["기준월"].astype(str).eq(previous)].set_index("제품코드")
            presence = evidence["유상발생"].where(evidence["유상발생"].eq(1) | evidence["유상완전성"].ge(0))
            out["전월 유상발생"] = out["제품코드"].map(presence).where(out["제품코드"].isin(presence.index), 0)
    _record_stock_phase("stock_risk_base_prepare", risk_base_started, input_df=base, result_df=out)

    out.attrs["stock_source_table"] = stock_spec.get("source_table")
    out.attrs["stock_source_label"] = source_labels["stock_source"]
    out.attrs["display_source_label"] = source_labels["display_source"]
    out.attrs["evaluation_mode"] = source_labels.get("evaluation_mode")
    out.attrs["use_hybrid_detail"] = bool(source_labels.get("use_hybrid_detail"))
    out.attrs["stock_cutoff_month"] = "" if order_real_stock_full_sum else stock_cutoff_month
    out.attrs["stock_mode"] = stock_mode
    out.attrs["evaluation_date"] = clean_text(params.get("_shortage_evaluation_date"))
    out.attrs["demand_analysis_date_from"] = clean_text(params.get("_shortage_analysis_date_from"))
    out.attrs["demand_analysis_date_to"] = clean_text(params.get("_shortage_analysis_date_to"))
    # Preserve the loader timings through the public shortage result so the
    # Dashboard can report SQL, aggregation, and build costs separately.
    out.attrs["stock_sql_ms"] = int(getattr(stock_df, "attrs", {}).get("stock_sql_ms") or 0)
    out.attrs["stock_query_batches"] = int(getattr(stock_df, "attrs", {}).get("stock_query_batches") or 0)
    out.attrs["stock_aggregate_ms"] = int(getattr(stock_df, "attrs", {}).get("stock_aggregate_ms") or 0)
    for key in (
        "configured_batch_size",
        "effective_chunk_size",
        "fixed_parameter_count",
        "stock_cd_parameter_count",
        "io_gu_parameter_count",
        "total_parameter_count",
        "current_stock_io_tcode_parameter_count",
        "selected_io_count_ignored",
    ):
        out.attrs[key] = int(getattr(stock_df, "attrs", {}).get(key) or 0)
    out.attrs["current_stock_io_filter_applied"] = bool(
        getattr(stock_df, "attrs", {}).get("current_stock_io_filter_applied", False)
    )

    log.info(
        "[analytics.stock_shortage.source] evaluation_mode=%s use_hybrid_detail=%s display_source=%s stock_source=%s",
        source_labels.get("evaluation_mode"),
        bool(source_labels.get("use_hybrid_detail")),
        source_labels["display_source"],
        source_labels["stock_source"],
    )

    source_finalize_started = time.perf_counter()
    _record_stock_phase("stock_source_finalize", source_finalize_started, input_df=out, result_df=out)
    t_done = time.perf_counter()
    out.attrs["stock_shortage_build_ms"] = int((t_done - t_stock) * 1000)
    out.attrs["stock_shortage_total_ms"] = int((t_done - t0) * 1000)
    out.attrs["forecast_source_rows"] = int(getattr(base, "attrs", {}).get("forecast_source_rows") or 0)
    out.attrs["forecast_source_sql_ms"] = int(getattr(base, "attrs", {}).get("forecast_source_sql_ms") or 0)
    out.attrs["forecast_source_query_count"] = int(getattr(base, "attrs", {}).get("forecast_source_query_count") or 0)
    out.attrs["forecast_source_representation"] = str(
        getattr(base, "attrs", {}).get("forecast_source_representation") or "legacy"
    )
    log.info(
        "[analytics.stock_shortage.perf] base_rows=%s stock_rows=%s out_rows=%s base=%.3fs stock=%.3fs build=%.3fs total=%.3fs stock_mode=%s stock_cutoff_month=%s",
        len(base),
        0 if stock_df is None else len(stock_df),
        len(out),
        t_base - t0,
        t_stock - t_base,
        t_done - t_stock,
        t_done - t0,
        stock_mode,
        stock_cutoff_month,
    )

    return _normalize_analytics_numeric_columns(out)


def _stock_shortage_meta_from_df(df: pd.DataFrame) -> Dict[str, Any]:
    if df is None or df.empty:
        return {
            "row_count": 0,
            "row_count_total": 0,
            "product_count": 0,
            "sum_current_stock_qty": 0,
            "sum_current_stock_amt": 0,
            "sum_completed_month_avg_out_qty": 0,
            "sum_current_month_out_qty": 0,
            "sum_current_month_expected_out_qty": 0,
            "sum_current_month_remaining_out_qty": 0,
            "current_month_demand_progress_pct": 0,
            "sum_expected_shortage_qty": 0,
            "sum_expected_inbound_qty": 0,
            "sum_expected_shortage_after_inbound_qty": 0,
            "sum_expected_shortage_amt": 0,
            "overall_stock_fill_rate": 100,
            "sum_shortage_1m_qty": 0,
            "sum_shortage_2m_qty": 0,
            "sum_shortage_3m_qty": 0,
            "shortage_item_count": 0,
            "shortage_grade_counts": {},
            "stock_shortage_judge_counts": {},
        }

    out = df.copy()

    if "재고부족판정" in out.columns:
        shortage_item_count = int((out["재고부족판정"].fillna("").astype(str) == "부족").sum())
    elif "부족등급" in out.columns:
        shortage_item_count = int(
            out["부족등급"]
            .fillna("")
            .astype(str)
            .isin(["재고없음", "1개월내 부족", "2개월내 부족", "3개월내 부족주의", "3개월내 부족"])
            .sum()
        )
    else:
        shortage_item_count = 0

    expected_total = _sum_numeric(out, "당월 예상출고수량")
    actual_total = _sum_numeric(out, "당월 현재출고수량")
    demand_progress_pct = (actual_total / expected_total * 100) if expected_total > 0 else 0.0

    remaining_total = _sum_numeric(out, "당월 잔여예상출고수량")
    current_stock_positive_total = 0.0
    if "현재재고수량" in out.columns:
        current_stock_positive_total = float(pd.to_numeric(out["현재재고수량"], errors="coerce").fillna(0).clip(lower=0).sum())
    overall_fill_rate = (
        current_stock_positive_total / remaining_total * 100
        if remaining_total > 0
        else 100.0
    )

    shortage_by_current_policy = _sum_numeric(out, "부족예상수량")
    if shortage_by_current_policy > 0 and "부족예상수량" in out.columns:
        shortage_item_count = int((pd.to_numeric(out["부족예상수량"], errors="coerce").fillna(0) > 0).sum())

    return {
        "row_count": int(len(out)),
        "row_count_total": int(len(out)),
        "product_count": int(out["제품코드"].nunique()) if "제품코드" in out.columns else int(len(out)),
        
        "sum_current_stock_qty": _sum_numeric(out, "현재재고수량"),
        "sum_current_stock_amt": _sum_numeric(out, "현재재고금액"),
        "sum_completed_month_avg_out_qty": _sum_numeric(out, "완료월평균출고수량"),
        "sum_current_month_out_qty": _sum_numeric(out, "당월 현재출고수량"),
        "sum_current_month_expected_out_qty": _sum_numeric(out, "당월 예상출고수량"),
        "sum_current_month_remaining_out_qty": _sum_numeric(out, "당월 잔여예상출고수량"),
        "sum_eval_actual_demand_qty": actual_total,
        "sum_eval_expected_demand_qty": expected_total,
        "sum_eval_remaining_demand_qty": remaining_total,
        "current_month_demand_progress_pct": demand_progress_pct,
        "eval_demand_progress_pct": demand_progress_pct,
        "sum_expected_shortage_qty": _sum_numeric(out, "부족예상수량"),
        "sum_expected_inbound_qty": _sum_numeric(out, "입고예정수량"),
        "sum_expected_shortage_after_inbound_qty": _sum_numeric(out, "입고예정 반영 부족수량"),
        "sum_expected_shortage_amt": _sum_numeric(out, "부족예상금액"),
        "overall_stock_fill_rate": overall_fill_rate,
        "sum_shortage_1m_qty": _sum_numeric(out, "1개월부족수량"),
        "sum_shortage_2m_qty": _sum_numeric(out, "2개월부족수량"),
        "sum_shortage_3m_qty": _sum_numeric(out, "3개월부족수량"),

        "shortage_item_count": shortage_item_count,
        "shortage_grade_counts": _shortage_grade_counts(out),
        "stock_shortage_judge_counts": _count_text_values(out, "재고부족판정"),
    }


def get_stock_shortage_result(
    params: Optional[Dict[str, Any]] = None,
    sales_raw_df: Optional[pd.DataFrame] = None,
    sales_forecast_df: Optional[pd.DataFrame] = None,
    product_universe_df: Optional[pd.DataFrame] = None,
) -> Dict[str, Any]:
    params = coalesce_params(params)
    params = normalize_stock_shortage_time_axis(params)
    params = _apply_month_or_date_params(params)

    df = get_stock_shortage_df(
        params,
        sales_raw_df=sales_raw_df,
        sales_forecast_df=sales_forecast_df,
        product_universe_df=product_universe_df,
        include_expected_inbound=True,
    )
    row_count = 0 if df is None else int(len(df))

    log.info("[analytics.stock_shortage] rows=%s meta=%s", row_count, _safe_analytics_log_meta(params))

    stock_mode = str(params.get("stock_mode") or "real").strip()
    stock_label = _stock_mode_label(stock_mode)
    stock_source_labels = _stock_shortage_source_labels(params, stock_mode=stock_mode)
    source_mode = _resolve_source_mode(params)
    source_label = str(getattr(df, "attrs", {}).get("display_source_label") or stock_source_labels["display_source"])
    query_summary = _fmt_analytics_query_summary(params, source_label)
    if stock_label:
        query_summary = (f"{query_summary} / 재고기준 {stock_label}" if query_summary else f"재고기준 {stock_label}")
    shortage_grade_filter = clean_text(
        params.get("shortage_grade") or params.get("shortage_grade_filter")
    )
    if shortage_grade_filter and shortage_grade_filter != "전체":
        query_summary = (
            f"{query_summary} / 부족등급 {shortage_grade_filter}"
            if query_summary
            else f"부족등급 {shortage_grade_filter}"
        )

    if row_count == 0:
        return {
            "table": TABLE,
            "title": "품목별 재고부족현황",
            "action": "품목별 재고부족현황",
            "params": params,
            "data": "해당 조회조건의 자료가 없습니다.",
            "message": "해당 조회조건의 자료가 없습니다.",
            "final": True,
            "type": "text",
            "meta": {
                "row_count": 0,
                "row_count_total": 0,
                "analytics": True,
                "analysis_type": "stock_shortage",
                "summary_type": "product_stock_shortage",
                "source_mode": source_mode,
                "source_label": source_label,
                "stock_mode": stock_mode,
                "stock_label": stock_label,
                "stock_source_label": stock_source_labels["stock_source"],
                "display_source_label": stock_source_labels["display_source"],
                "evaluation_mode": stock_source_labels.get("evaluation_mode"),
                "use_hybrid_detail": bool(stock_source_labels.get("use_hybrid_detail")),
                "shortage_grade_counts": {},
                "stock_shortage_judge_counts": {},
                "query_summary": query_summary,
                "condition": query_summary,
                "summary_md": (
                    f"조회조건: {query_summary}\n\n"
                    "재고부족요약: 해당 조회조건의 자료가 없습니다."
                ),
            },
        }

    payload = build_result_payload(
        table=TABLE,
        title="품목별 재고부족현황",
        action="품목별 재고부족현황",
        params=params,
        df=df,
        message=f"품목별 재고부족현황 {row_count:,}건",
    )
    user_df = _stock_shortage_user_projection(df)
    df.attrs["sims_export_columns"] = list(user_df.columns)
    payload["df"] = df
    payload["df_display"] = user_df
    payload["records"] = user_df.to_dict(orient="records")
    payload["columns"] = list(user_df.columns)

    grade_counts = _shortage_grade_counts(df)

    meta = dict(payload.get("meta") or {})
    meta.update(_stock_shortage_meta_from_df(df))
    for key in (
        "stock_sql_ms",
        "stock_query_batches",
        "stock_aggregate_ms",
        "stock_shortage_build_ms",
        "stock_shortage_total_ms",
        "configured_batch_size",
        "effective_chunk_size",
        "fixed_parameter_count",
        "stock_cd_parameter_count",
        "io_gu_parameter_count",
        "total_parameter_count",
    ):
        if key in getattr(df, "attrs", {}):
            meta[key] = int(df.attrs.get(key) or 0)
    meta.update({
        key: value for key, value in getattr(df, "attrs", {}).items()
        if str(key).startswith("expected_inbound_")
    })

    stock_source_table = df.attrs.get("stock_source_table", "")
    stock_source_label = df.attrs.get("stock_source_label", "") or stock_source_labels["stock_source"]
    display_source_label = df.attrs.get("display_source_label", "") or stock_source_labels["display_source"]
    stock_cutoff_month = df.attrs.get("stock_cutoff_month", "")

    meta.update({
        "row_count": int(row_count),
        "row_count_total": int(row_count),
        "analytics": True,
        "semantic_styled_max_rows": 300,
        "analysis_type": "stock_shortage",
        "summary_type": "product_stock_shortage",
        "source_mode": source_mode,
        "source_label": display_source_label,
        "stock_mode": stock_mode,
        "stock_label": stock_label,
        "shortage_grade_counts": grade_counts,

        "stock_source_table": stock_source_table,
        "stock_source_label": stock_source_label,
        "display_source_label": display_source_label,
        "evaluation_mode": df.attrs.get("evaluation_mode") or stock_source_labels.get("evaluation_mode"),
        "use_hybrid_detail": bool(df.attrs.get("use_hybrid_detail") or stock_source_labels.get("use_hybrid_detail")),
        "stock_cutoff_month": stock_cutoff_month,
        "evaluation_date": clean_text(df.attrs.get("evaluation_date")),
        "demand_analysis_date_from": clean_text(df.attrs.get("demand_analysis_date_from")),
        "demand_analysis_date_to": clean_text(df.attrs.get("demand_analysis_date_to")),
        "query_summary": query_summary,
        "condition": query_summary,

        "summary_md": (
            f"조회조건 {query_summary} / "
            f"재고부족요약: "
            f"품목수 {_fmt_num_for_summary(row_count)} / "
            f"완료월평균출고수량 {_fmt_num_for_summary(meta.get('sum_completed_month_avg_out_qty'))} / "
            f"평가월실제수요 {_fmt_num_for_summary(meta.get('sum_current_month_out_qty'))} / "
            f"평가월예상수요 {_fmt_num_for_summary(meta.get('sum_current_month_expected_out_qty'))} / "
            f"평가월잔여예상수요 {_fmt_num_for_summary(meta.get('sum_current_month_remaining_out_qty'))} / "
            f"평가월수요진척률 {_fmt_num_for_summary(meta.get('current_month_demand_progress_pct'))}% / "
            f"현재재고수량 {_fmt_num_for_summary(meta.get('sum_current_stock_qty'))} / "
            f"부족예상수량 {_fmt_num_for_summary(meta.get('sum_expected_shortage_qty'))} / "
            f"입고예정수량 {_fmt_num_for_summary(meta.get('sum_expected_inbound_qty'))} / "
            f"입고예정 반영 부족수량 {_fmt_num_for_summary(meta.get('sum_expected_shortage_after_inbound_qty'))} / "
            f"부족예상금액 {_fmt_num_for_summary(meta.get('sum_expected_shortage_amt'))} / "
            f"전체재고충족률 {_fmt_num_for_summary(meta.get('overall_stock_fill_rate'))}% / "
            f"자료원 {display_source_label} / "
            f"재고기준 {stock_label} / "
            f"현재고원천 {stock_source_label or stock_label} / "
            f"현재고기준월 {stock_cutoff_month}"
        ),
    })

    payload["meta"] = meta
    return payload
