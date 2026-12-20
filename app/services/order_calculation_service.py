"""Read-only source adapter and full-result assembly for ordering calculation."""

from __future__ import annotations

from datetime import date, timedelta, datetime
from calendar import monthrange
from decimal import Decimal, InvalidOperation
import hashlib
import json
import logging
import os
from pathlib import Path
import time
from typing import Any, Callable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from collections import Counter

import pandas as pd

from app.db.mssql_client import get_current_company_id, query_to_df, read_only_request
from app.services.order_calculation_contract import (
    OrderConditions, amounts, amounts_for_row, high_price_value, calculate_quantities, closing_day_relation,
    demand_for_month_counts, demand_trend_adjustment,
    horizon_dates, infer_order_unit, missing_grade_review, order_unit_observations, period_forecasts,
)
from app.services.saved_io_scope import resolve_saved_io_scope
from app.services.erp_table_query_service import filter_predicate, split_filter_values
from app.services.order_short_term_demand import decide as short_term_decision

ACTION = "발주 계산"
TABLE = "order_calculation"
ROW_KEY = ("회사", "발주일자", "발주처코드", "제품코드")
log = logging.getLogger("ssai")
_source_measurement = ContextVar('order_source_measurement', default=None)
_CANONICAL_RESULT_COLUMNS = (
    ("제품코드", "제품코드"),
    ("발주담당자", "발주담당자"),
    ("제약담당자", "제약담당자"),
    ("대표매입처코드", "발주처코드"),
    ("단가적용처", "단가적용처"),
    ("재고적용처", "재고적용처"),
    ("예상수요", "적용 필요예정수량"),
    ("현재고", "재고수량"),
    ("미입고수량", "입고예정수량"),
    ("권장발주수량", "추천 발주수량"),
    ("발주단가", "발주단가"),
    ("발주금액", "발주금액(부가세포함)"),
)
_EVIDENCE_EXCLUDED_PARAM_TOKENS = ("password", "비밀번호", "jumin", "주민", "credential")
_EVIDENCE_STAGE_LABELS = {
    "snapshot_master": "snapshot/master", "master": "master", "representative_vendor": "representative_vendor",
    "representative_vendor_scope_authority": "representative_vendor_scope_authority",
    "early_scope": "early_scope", "forecast_stock": "forecast/stock", "current_customer_source": "current_customer",
    "order_history_unit_source": "order_history_unit",
    "order_history_3m_source": "order_history_3m", "order_history_1y_source": "order_history_1y",
    "pending_four_business_days": "pending",
    "contract_prices": "contract_price", "final_assembly": "final_assembly",
}


def order_calculation_performance_summary(timings: Mapping[str, Any] | None) -> dict[str, float]:
    """Return stable, user-facing phase totals without changing calculation flow."""
    values = dict(timings or {})

    def elapsed(key: str) -> float:
        try:
            return round(float(values.get(key) or 0), 3)
        except (TypeError, ValueError):
            return 0.0

    return {
        "snapshot_ms": elapsed("snapshot_master"),
        "representative_vendor_ms": elapsed("representative_vendor"),
        "forecast_stock_ms": elapsed("forecast_stock"),
        "current_customer_ms": elapsed("current_customer_source") + elapsed("current_customer_mapping"),
        "history_ms": (
            elapsed("order_history_unit_source")
            + elapsed("order_history_3m_source")
            + elapsed("order_history_1y_source")
        ),
        "pending_ms": elapsed("pending_four_business_days"),
        "r230_ms": elapsed("prices_code_names"),
        "contract_ms": elapsed("contract_prices"),
        "post_source_assembly_ms": elapsed("post_source_total"),
    }


def _normalized_product_codes(frame: Any, column: str = "제품코드") -> list[str]:
    if not isinstance(frame, pd.DataFrame) or column not in frame:
        return []
    return sorted({str(value).strip() for value in frame[column].fillna("") if str(value).strip()})


def _canonical_scalar(value: Any) -> Any:
    if value is None or (not isinstance(value, (list, dict, tuple)) and pd.isna(value)):
        return None
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, (datetime, date, pd.Timestamp)):
        return value.isoformat()
    if isinstance(value, float):
        return format(value, ".15g")
    if isinstance(value, (str, int, bool)):
        return value.strip() if isinstance(value, str) else value
    return str(value).strip()


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _safe_evidence_params(params: Mapping[str, Any]) -> dict[str, Any]:
    safe = {}
    for key, value in params.items():
        key_text = str(key)
        key_lower = key_text.lower()
        if key_text.startswith("_") or any(token in key_lower or token in key_text for token in _EVIDENCE_EXCLUDED_PARAM_TOKENS):
            continue
        if isinstance(value, (str, int, float, bool)) or value is None:
            safe[key_text] = _canonical_scalar(value)
        elif isinstance(value, (list, tuple)):
            safe[key_text] = [_canonical_scalar(item) for item in value]
    return safe


def _safe_evidence_question(value: Any) -> str:
    question = str(value or "").strip()
    lowered = question.lower()
    return "[redacted]" if any(token in lowered or token in question for token in _EVIDENCE_EXCLUDED_PARAM_TOKENS) else question


def _scope_evidence(params: Mapping[str, Any]) -> dict[str, str]:
    scopes = []
    for key, kind in (("order_staff_nm", "order_staff"), ("pharma_staff_nm", "pharma_staff")):
        value = str(params.get(key) or "").strip()
        if value:
            scopes.append((kind, value))
    return {
        "kind": "+".join(kind for kind, _ in scopes) or "none",
        "value": "+".join(value for _, value in scopes),
    }


def _canonical_result_evidence(frame: Any) -> dict[str, Any]:
    records = []
    if isinstance(frame, pd.DataFrame):
        for source in frame.to_dict("records"):
            records.append({label: _canonical_scalar(source.get(column)) for label, column in _CANONICAL_RESULT_COLUMNS})
    records.sort(key=lambda row: tuple(str(row.get(key) or "") for key, _ in _CANONICAL_RESULT_COLUMNS))
    return {
        "columns": [label for label, _ in _CANONICAL_RESULT_COLUMNS],
        "row_count": len(records),
        "sha256": hashlib.sha256(_canonical_json(records).encode("utf-8")).hexdigest(),
        "rows": records,
    }


def _snapshot_evidence(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    meta = dict(snapshot.get("meta") or {}) if isinstance(snapshot, Mapping) else {}
    return {
        "status": str(meta.get("snapshot_status") or ""),
        "reason": str(meta.get("snapshot_reason") or ""),
        "manifest_id": meta.get("snapshot_manifest_id", meta.get("manifest_id")),
        "generation_no": meta.get("snapshot_generation_no", meta.get("generation_no")),
        "evaluation_month": str((snapshot.get("params") or {}).get("evaluation_month") or "") if isinstance(snapshot, Mapping) else "",
    }


def build_manual_validation_evidence(
    *,
    params: Mapping[str, Any],
    sources: Mapping[str, Any] | None,
    result_frame: Any,
    measurement: Mapping[str, Any] | None,
    elapsed_ms: float,
    result_status: str,
    error: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    source_data = dict(sources or {})
    candidate_codes = list(source_data.get("diagnostic_candidate_product_codes") or _normalized_product_codes(source_data.get("base")))
    scoped_codes = list(source_data.get("diagnostic_scoped_product_codes") or candidate_codes)
    final_codes = _normalized_product_codes(result_frame)
    sets = {}
    for name, codes in (("candidate_product_codes", candidate_codes), ("scoped_product_codes", scoped_codes), ("final_result_product_codes", final_codes)):
        normalized = sorted({str(code).strip() for code in codes if str(code).strip()})
        sets[name] = {"count": len(normalized), "sha256": hashlib.sha256(_canonical_json(normalized).encode("utf-8")).hexdigest(), "codes": normalized}
    snapshot = source_data.get("snapshot", {})
    snapshot_detail = _snapshot_evidence(snapshot)
    if not snapshot_detail["evaluation_month"]:
        snapshot_detail["evaluation_month"] = str(params.get("order_date") or "")[:7].replace("-", "")
    return {
        "schema_version": "order_calculation_manual_validation_v1",
        "company_id": params.get("company_id"),
        "question": _safe_evidence_question(params.get("_original_question")),
        "parsed_params": _safe_evidence_params(params),
        "scope": _scope_evidence(params),
        "order_date": str(params.get("order_date") or ""),
        "evaluation_month": str(params.get("order_date") or "")[:7].replace("-", ""),
        "result_status": result_status,
        "result_rows": len(result_frame) if isinstance(result_frame, pd.DataFrame) else 0,
        "source_call_count": len((measurement or {}).get("queries") or []),
        "total_elapsed_ms": round(float(elapsed_ms), 1),
        "product_sets": sets,
        "canonical_result": _canonical_result_evidence(result_frame),
        "stages": dict(source_data.get("diagnostic_stage_evidence") or {}),
        "snapshot": snapshot_detail,
        "error": dict(error or {}),
    }


def write_manual_validation_evidence(params: Mapping[str, Any], evidence: Mapping[str, Any]) -> str:
    """Persist a safe comparison artifact without letting diagnostics affect the query."""
    root = str(params.get("_order_calculation_diagnostic_dir") or os.getenv("ORDER_CALC_DIAGNOSTIC_DIR") or "logs/order_calculation_diagnostics")
    try:
        artifact_dir = Path(root)
        artifact_dir.mkdir(parents=True, exist_ok=True)
        digest = str(evidence.get("canonical_result", {}).get("sha256") or "noresult")[:12]
        company = str(evidence.get("company_id") or "unknown")
        filename = f"order_calculation_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}_company{company}_{digest}.json"
        path = artifact_dir / filename
        path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
        return str(path)
    except Exception as exc:
        log.warning("[order.calc.perf] diagnostic_artifact_write_failed=%s", type(exc).__name__)
        return ""


def apply_application_defaults(params):
    q = dict(params)
    for field, code in (("cost_apply", "50002"), ("stock_apply", "50001")):
        if not str(q.get(field + "_cd") or "").strip() and not str(q.get(field + "_nm") or "").strip():
            q[field + "_cd"] = code
    explicit_mode = str(q.get("query_mode") or "").strip()
    if explicit_mode:
        q["query_mode"] = explicit_mode
    elif "only_needed" in q:
        q["query_mode"] = "발주해당자료만" if bool(q.get("only_needed")) else "전체"
    else:
        q["query_mode"] = "발주해당자료만"
    q["only_needed"] = q["query_mode"] == "발주해당자료만"
    return q


@contextmanager
def _phase(timings, stage, company_id):
    started = time.perf_counter()
    try:
        yield
    finally:
        elapsed = round((time.perf_counter() - started) * 1000, 3)
        timings[stage] = timings.get(stage, 0) + elapsed
        log.info("[order_calculation.perf] company_id=%s stage=%s elapsed_ms=%s",
                 company_id, stage, elapsed)


def _groups(frame, columns):
    if frame is None or frame.empty:
        return {}
    prepared = frame.copy()
    for column in columns:
        prepared[column] = prepared[column].astype(str).str.strip()
    return {key: group for key, group in prepared.groupby(columns, sort=False)}


def _history_index(frame):
    if frame is None or frame.empty:
        return {}
    grouped = {}
    columns = ['제품코드', '발주거래처코드', '발주일자', '발주수량']
    columns.extend(c for c in ('발주순번', '상세순번') if c in frame)
    for row in frame[columns].to_dict('records'):
        key = (str(row['제품코드']).strip(), str(row['발주거래처코드']).strip())
        grouped.setdefault(key, []).append(row)
    return grouped


def _positive_decimal(value: Any) -> Decimal | None:
    amount = decimal_or_none(value)
    return amount if amount is not None and amount > 0 else None


def _latest_order_price_by_window(
    frame: pd.DataFrame,
    *,
    reference: date,
    months: int,
) -> dict[tuple[str, str], Decimal | None]:
    """Select one deterministic positive R170/R180 unit cost per product/application."""
    return _latest_order_prices_by_windows(
        frame, reference=reference, months=(months,)
    ).get(months, {})


def _latest_order_prices_by_windows(
    frame: pd.DataFrame,
    *,
    reference: date,
    months: tuple[int, ...],
) -> dict[int, dict[tuple[str, str], Decimal | None]]:
    """Derive deterministic order-price maps from one normalized, sorted history frame."""
    required = {
        "제품코드", "단가적용처코드", "발주일자", "발주거래처코드",
        "발주순번", "상세순번", "단가",
    }
    windows = tuple(sorted({int(month) for month in months if int(month) > 0}))
    if not windows:
        return {}
    empty = {month: {} for month in windows}
    if not isinstance(frame, pd.DataFrame) or frame.empty or not required.issubset(frame.columns):
        return empty
    earliest_start = (pd.Timestamp(reference) - pd.DateOffset(months=max(windows))).strftime("%Y%m%d")
    optional = {"발주상태코드"} if "발주상태코드" in frame else set()
    work = frame.loc[:, list(required | optional)].copy()
    for column in ("제품코드", "단가적용처코드", "발주일자", "발주거래처코드"):
        work[column] = work[column].fillna("").astype(str).str.strip()
    work["__price"] = work["단가"].map(_positive_decimal)
    work = work.loc[
        work["제품코드"].ne("")
        & work["단가적용처코드"].ne("")
        & work["발주일자"].str.fullmatch(r"\d{8}", na=False)
        & work["발주일자"].between(earliest_start, reference.strftime("%Y%m%d"))
        & work["__price"].notna()
    ].copy()
    if "발주상태코드" in work:
        work = work.loc[work["발주상태코드"].fillna("").astype(str).str.strip().isin({"1", "2", "3"})].copy()
    if work.empty:
        return empty
    grain = ["발주일자", "발주거래처코드", "발주순번", "상세순번"]
    work = work.sort_values(
        ["발주일자", "발주거래처코드", "발주순번", "상세순번"],
        ascending=[False, True, True, True],
        kind="stable",
    )
    maps: dict[int, dict[tuple[str, str], Decimal | None]] = {}
    for month in windows:
        start = (pd.Timestamp(reference) - pd.DateOffset(months=month)).strftime("%Y%m%d")
        window = work.loc[work["발주일자"].ge(start)].copy()
        duplicated = window.duplicated(grain, keep=False)
        ambiguous_keys = set(zip(window.loc[duplicated, "제품코드"], window.loc[duplicated, "단가적용처코드"]))
        selected = window.drop_duplicates(["제품코드", "단가적용처코드"], keep="first")
        prices = {
            (str(row["제품코드"]), str(row["단가적용처코드"])): row["__price"]
            for row in selected.to_dict("records")
        }
        for key in ambiguous_keys:
            prices[key] = None
        maps[month] = prices
    return maps


def _first_positive_price(row: Mapping[str, Any], columns: tuple[str, ...]) -> Decimal | None:
    for column in columns:
        price = _positive_decimal(row.get(column))
        if price is not None:
            return price
    return None


def decimal_or_none(value: Any) -> Decimal | None:
    if value is None or pd.isna(value):
        return None
    try:
        result = Decimal(str(value))
        return result if result.is_finite() else None
    except InvalidOperation:
        return None


def _exact_three_month_averages(demand: Mapping[str, Any], reference: date,
                                recent: Decimal | None, previous: Decimal | None,
                                completed_months: int) -> tuple[Decimal | None, Decimal | None]:
    """Recover exact thirds from the six existing integral monthly quantities."""
    if completed_months < 6 or recent is None or previous is None:
        return recent, previous
    year, month = reference.year, reference.month
    values: list[Decimal] = []
    for _ in range(6):
        month -= 1
        if month == 0:
            year, month = year - 1, 12
        value = decimal_or_none(demand.get(f"{year:04d}-{month:02d} 수량"))
        if value is None or value != value.to_integral_value():
            return recent, previous
        values.append(value)
    exact_recent = sum(values[:3], Decimal(0)) / Decimal(3)
    exact_previous = sum(values[3:], Decimal(0)) / Decimal(3)
    if float(exact_recent) != float(recent) or float(exact_previous) != float(previous):
        return recent, previous
    return exact_recent, exact_previous


def _trend_display_label(adjustment: Decimal, reason: str) -> str:
    labels = {
        "current_month_actual_pace": "판정불가(당월실적기반)",
        "frequency_F_new_product_excluded": "판정불가(신규품목)",
        "frequency_X_no_recent_outbound_excluded": "판정불가(최근출고없음)",
        "insufficient_six_completed_months": "판정불가(이전3개월자료없음)",
        "previous_3m_non_positive": "판정불가(이전3개월자료없음)",
    }
    if reason in labels:
        return labels[reason]
    return "증가" if adjustment > 0 else "감소" if adjustment < 0 else "유지"


def _display_quantity(value: Any) -> str:
    number = decimal_or_none(value)
    return f'{number:,.2f}'.rstrip('0').rstrip('.') if number is not None else '자료 없음'


def _order_reason(row: Mapping[str, Any], horizon_days: int, *, user_edit=False) -> str:
    missing = []
    if row["계산상태"] == "수요/재고 사용자확인":
        if decimal_or_none(row.get("검토용 필요 발주수량")) is not None:
            missing.append(f"승인 출고빈도등급이 없어 자동 발주추천 제외. {row['예측 산출근거']} 기준 "
                           f"검토용 필요수량 {_display_quantity(row['검토용 필요 발주수량'])}개(단위 조정 전)")
        elif row["수요근거"] == "수요근거 없음":
            missing.append("수요근거 없음")
        if row["추세판정"] in {"판정불가(신규품목)", "판정불가(최근출고없음)"}:
            missing.append({"판정불가(신규품목)": "신규품목 출고이력 부족",
                            "판정불가(최근출고없음)": "최근 3개월 정상출고 없음"}[row["추세판정"]])
        if row["적용 필요예정수량"] is None and not missing:
            missing.append("적용기간 수요자료 확인 필요")
        if row["재고수량"] is None:
            missing.append("현재고 자료 확인 필요")
        if row["입고예정수량"] is None:
            missing.append("입고예정 자료 확인 필요")
    parts = [row["계산상태"], *missing]
    trigger = row.get("발주trigger")
    triggered = trigger is not None and not pd.isna(trigger) and bool(trigger)
    raw = decimal_or_none(row.get("계산 발주수량"))
    recommended = decimal_or_none(row.get("추천 발주수량"))
    unit = decimal_or_none(row.get("발주단위"))
    policy = str(row.get("수량조정정책") or "")
    if trigger is not None and not pd.isna(trigger) and not triggered:
        parts.append("가용예정재고가 안전재고 초과—발주 대기")
    elif triggered and recommended is not None:
        parts.append("가용예정재고가 안전재고 이하—발주 판단")
    if row["안전재고 기준수량"] is not None:
        parts.append(f"안전기준 {_display_quantity(row['안전재고 기준수량'])}")
    if row["적용 필요예정수량"] is not None:
        parts.append(f"적정재고 {horizon_days}영업일 {_display_quantity(row['적용 필요예정수량'])}")
    parts.extend((f"현재고 {_display_quantity(row['재고수량'])}",
                  f"입고예정 {_display_quantity(row['입고예정수량'])}"))
    if raw is not None:
        parts.append(f"가용재고 차감 원계산 {_display_quantity(raw)}")
    if recommended is not None:
        if triggered and raw is not None and raw > 0 and policy and policy != "미적용":
            if policy == "고가 조정단위1":
                policy_reason = "고가 정책으로 조정단위1 적용"
            elif policy == "기본 조정단위10":
                policy_reason = "기본 조정단위10 적용"
            elif policy == "확정 이력단위":
                policy_reason = "확정 이력단위 적용"
            elif policy == "미확정 소량 발주 보류":
                policy_reason = "발주단위 미확정 및 계산수량 5개 이하로 발주 보류"
            else:
                policy_reason = "발주이력 완전성 확인 중"
            rounding = str(row.get("수량정수화") or "")
            if rounding in {"올림", "내림"}:
                policy_reason += f" / {'증가 추세' if rounding == '올림' else '증가 외'} {rounding}"
            elif rounding == "단위 미만 보류":
                policy_reason += " / 가용예정재고가 안전재고를 충족하여 단위 미만 잔량은 발주 보류"
            minimum = row.get("최소수량 적용")
            if minimum is not None and not pd.isna(minimum) and bool(minimum):
                policy_reason += " / " + ("구색 확보 최소10" if policy == "기본 조정단위10" else "최소 조정단위 1회분")
            parts.append(f"{policy_reason} / 발주단위 {_display_quantity(unit) if unit is not None else '미확정'}")
        parts.append(f"추천 {_display_quantity(recommended)}")
        label = "사용자 입력" if user_edit else "실제 발주수량"
        parts.append(f"{label} {_display_quantity(row.get('실제 발주수량'))}")
        difference = decimal_or_none(row.get("추천대비수정수량"))
        if difference is not None:
            parts.append(f"추천대비 수정차이 {_display_quantity(difference)}")
        parts.append("ERP 미등록")
    reason = row.get("단기수요 판단근거")
    if isinstance(reason, str) and reason:
        parts.append(reason)
    return " / ".join(parts)


def _master(params):
    from app.services.product_master_filter_contract import (
        add_named_management_only_exclusion,
        append_product_master_filter_clauses,
        build_product_master_enrichment_sql,
    )
    joins, expressions = build_product_master_enrichment_sql(product_alias="P", include_audit_price=False,
                                                            include_vendor_managers=True)
    clauses, binds = [], []
    master_params = {k: v for k, v in params.items() if k not in ('order_vendor_cd', 'order_vendor_nm')}
    append_product_master_filter_clauses(clauses, binds, master_params, expressions=expressions)
    from app.services.exact_product_selection import master_filter
    master_filter(params, clauses, binds)
    add_named_management_only_exclusion(
        clauses,
        product_code_expression="P.Rd04_Physic_Cd",
        product_di_code_expression="P.Rd04_Physic_Di",
    )
    if params.get("physic_nm"):
        clauses.append(filter_predicate("P.Rd04_Physic_Nm", params["physic_nm"], binds))
    if params.get("order_vendor_cd"):
        clauses.append("LTRIM(RTRIM(P.Rd04_Orven_Cd)) = ?")
        binds.append(str(params["order_vendor_cd"]).strip())
    if params.get("order_vendor_nm"):
        terms = split_filter_values(params["order_vendor_nm"])
        clauses.append("(" + " OR ".join("CHARINDEX(?, POV.Rd03_Ven_Nm) > 0" for _ in terms) + ")")
        binds.extend(terms)
    for field, gcode, column in (
        ('product_group', '0013', 'Physic_Group'),
        ('product_di', '0004', 'Physic_Di'),
        ('product_class', '0031', 'Physic_Tax'),
    ):
        selected = params.get('_order_profile_' + field) or []
        if selected:
            pairs = [str(value).split(':') for value in selected]
            if any(len(pair) != 2 or pair[0] != gcode or not pair[1] for pair in pairs):
                raise ValueError('발주 제품 Profile 범위가 올바르지 않습니다.')
            clauses.append(f"P.Rd04_{column}_Gcode = ? AND P.Rd04_{column} IN ({','.join('?' for _ in pairs)})")
            binds.extend([gcode, *(pair[1] for pair in pairs)])
    return query_to_df(f"""SELECT RTRIM(P.Rd04_Physic_Cd) AS [제품코드],
        P.Rd04_Physic_Nm AS [제품명], PV.Rd03_Ven_Nm AS [제약사],
        P.Rd04_Standard AS [규격], P.Rd04_In_Real_Unit_Cost AS [제품등록실단가],
        RTRIM(P.Rd04_Physic_Tax_Gcode) AS [제품세금분류대분류], RTRIM(P.Rd04_Physic_Tax) AS [제품세금분류코드],
        TaxClass.Rd01_Hnm AS [제품세금분류],
        P.Rd04_In_Acc_Unit_Cost AS [제품등록장부단가],
        RTRIM(P.Rd04_Orven_Cd) AS [제품등록 발주처코드], POV.Rd03_Ven_Nm AS [제품등록 발주처],
        RTRIM(POV.Rd03_Sales_Man) AS [제품등록 발주담당자코드], POS.Rd06_User_Nm AS [제품등록 발주담당자]
        FROM dbo.Rddbc040 P WITH (NOLOCK) {joins}
        LEFT JOIN dbo.Rddbc010 TaxClass WITH (NOLOCK) ON TaxClass.Rd01_Gcode=P.Rd04_Physic_Tax_Gcode AND TaxClass.Rd01_Tcode=P.Rd04_Physic_Tax
        WHERE {' AND '.join(clauses) if clauses else '1=1'}""", tuple(binds))


def supplement_order_master(snapshot_frame: pd.DataFrame, master: pd.DataFrame) -> pd.DataFrame:
    """Order eligibility is broader than the approved three-month grade universe."""
    if master.empty:
        return snapshot_frame
    codes = master['제품코드'].fillna('').astype(str).str.strip()
    if codes.eq('').any() or codes.duplicated().any():
        raise ValueError('발주 제품마스터의 제품 식별자가 올바르지 않습니다.')
    present = set(snapshot_frame.get('제품코드', pd.Series(dtype=str)).astype(str).str.strip())
    extra = master.loc[~codes.isin(present)].copy()
    if extra.empty:
        return snapshot_frame
    extra['출고빈도등급'] = '자료 부족'
    extra['출고자료상태'] = '승인자료에 제품 없음'
    return pd.concat([snapshot_frame, extra], ignore_index=True)


def build_demand_params(source_params: dict, scope) -> dict:
    demand_params = dict(source_params)
    for key in ("product_group", "product_di", "product_class"):
        demand_params["dashboard_" + key + "_list"] = demand_params.pop(key + "_list", [])
    demand_params["product_ven_nm"] = source_params.get("maker_nm", "")
    demand_params["product_ven_cd"] = source_params.get("maker_cd", "")
    demand_params["io_gu_list"] = list(resolve_saved_io_scope(scope.io_gu_codes).outbound_codes)
    if not demand_params["io_gu_list"]:
        raise ValueError("저장조건에 정상출고 수요 코드가 없습니다.")
    demand_params["_order_product_month_forecast"] = True
    return demand_params


def build_pending_params(source_params: dict, *, all_applications: bool = False) -> dict:
    pending = {**source_params, "_today": source_params["policy_date"]}
    pending.pop("date_to", None)
    pending.pop("date_from", None)
    # Order-vendor filters belong to the selected representative supplier, not
    # to outstanding orders already placed with potentially different vendors.
    pending.pop("order_vendor_cd", None)
    pending.pop("order_vendor_nm", None)
    # Staff already selects products; R170's staff is the document registrar.
    pending.pop("order_staff_nm", None)
    if all_applications:
        for field in ("cost_apply_cd", "cost_apply_nm", "stock_apply_cd", "stock_apply_nm"):
            pending.pop(field, None)
    return pending


def build_order_price_history_params(source_params: dict, *, reference: date) -> dict:
    """Keep price-history authority to product/application, not the requesting staff."""
    history = build_pending_params(source_params)
    # Staff scope selects the products to calculate.  Historical purchase prices
    # remain valid for the selected product/application even when an earlier
    # document was entered by a different staff member.
    history.pop("order_staff_nm", None)
    history.pop("pharma_staff_nm", None)
    history.pop("stock_apply_cd", None)
    history.pop("stock_apply_nm", None)
    history.pop("stock_cd", None)
    history.pop("stock_nm", None)
    history.pop("stock_cd_list", None)
    history.update({
        "date_from": (pd.Timestamp(reference) - pd.DateOffset(months=12)).strftime("%Y%m%d"),
        "date_to": reference.strftime("%Y%m%d"),
        "status_codes": ["1", "2", "3"],
        "_order_price_history": True,
    })
    return history


def build_order_unit_history_params(source_params: dict, *, reference: date) -> dict:
    """Read company/product/vendor unit history across all stock locations."""
    history = build_pending_params(source_params)
    # Staff scope selects the products being calculated.  The historical
    # ordering unit remains valid regardless of which staff member entered an
    # earlier order, exactly like the price-history authority below.
    history.pop("order_staff_nm", None)
    history.pop("pharma_staff_nm", None)
    for key in ("stock_cd", "stock_nm", "stock_cd_list", "stock_cds"):
        history.pop(key, None)
    history.update({
        "date_from": (pd.Timestamp(reference) - pd.DateOffset(months=3)).strftime("%Y%m%d"),
        "date_to": reference.strftime("%Y%m%d"),
        "status_codes": ["1", "2", "3"],
        "_order_unit_history_minimal": True,
    })
    return history


def _infer_unit_from_windows(history: list[dict], *, recent_start: str, period: list[str],
                             recent_complete: bool = True, full_complete: bool = True,
                             complete_history=()) -> tuple[Decimal | None, str, int]:
    """Keep one-month authority when confirmed; expand only insufficient evidence."""
    history = order_unit_observations(history, complete_history=complete_history)
    recent = [row for row in history if recent_start <= str(row.get('발주일자') or '').strip() <= period[1]]
    if not recent_complete:
        return None, f"발주이력 완전성 사용자확인 / 기간 {recent_start}~{period[1]}", len(recent)
    unit, reason = infer_order_unit(recent)
    adopted = [recent_start, period[1]]
    considered = recent
    if unit is None and reason in {
        '단위 산정기간 내 발주이력 없음', '반복 발주일 부족', '최소 발주수량 반복 부족',
    }:
        if not full_complete:
            return None, f"발주이력 완전성 사용자확인 / 기간 {period[0]}~{period[1]}", len(recent)
        unit, reason = infer_order_unit(history, period_label='최근3개월')
        adopted = period
        considered = history
        if unit is not None and recent:
            recent_min = min(Decimal(str(row['발주수량'])) for row in recent)
            recent_min_days = {str(row.get('발주일자') or '').strip() for row in recent
                               if Decimal(str(row['발주수량'])) == recent_min}
            if len(recent_min_days) >= 2 and recent_min != unit:
                unit, reason = None, '최근 최소 발주수량 변화 사용자확인'
    order_days = len({str(row.get('발주일자') or '').strip() for row in considered})
    repeat_days = (
        len({str(row.get('발주일자') or '').strip() for row in considered
             if Decimal(str(row.get('발주수량'))) == unit}) if unit is not None else 0
    )
    evidence = f"기간 {adopted[0]}~{adopted[1]} / 발주일 {order_days}일"
    if unit is not None:
        evidence += f" / 관측최소 {unit} ({repeat_days}일 반복)"
    elif reason == '최소 발주수량 반복 부족' and considered:
        observed = [Decimal(str(row['발주수량'])) for row in considered]
        candidate = min(observed)
        if all(quantity % candidate == 0 for quantity in observed):
            evidence += f" / 관측최소 {candidate} (추정 후보, 확정 발주단위 아님)"
    return unit, f"{reason} / {evidence}", len(recent)


def _unit_history_completeness(frame: pd.DataFrame, *, recent_start: str, top: int) -> tuple[bool, bool]:
    """A capped newest-first read may still contain the whole recent month."""
    if frame.attrs.get('order_unit_scope_duplicate_count', 0):
        return False, False
    if frame.empty:
        return True, True
    key = ['제품코드', '발주일자', '발주거래처코드', '발주순번', '상세순번']
    dates = frame['발주일자'].fillna('').astype(str).str.strip()
    recent = frame.loc[dates.ge(recent_start)]
    limit_hit = len(frame) >= top and not frame.attrs.get('order_unit_history_complete_scope', False)
    full_complete = not limit_hit and not frame.duplicated(key).any()
    recent_complete = (not limit_hit or dates.min() < recent_start) and not recent.duplicated(key).any()
    return recent_complete, full_complete


def build_order_price_history_window_params(
    source_params: dict,
    *,
    date_from: date,
    date_to: date,
) -> dict:
    """Build one R170/R180-only history query; product scope is applied in Python."""
    history = build_order_price_history_params(source_params, reference=date_to)
    history.update({
        "date_from": date_from.strftime("%Y%m%d"),
        "date_to": date_to.strftime("%Y%m%d"),
        "_order_price_history_minimal": True,
        "_order_price_tax_evidence": True,
    })
    return history


def _filter_order_price_history_products(frame: pd.DataFrame, product_codes: list[str]) -> pd.DataFrame:
    """Apply the already-authoritative selected product universe after the minimal SQL read."""
    if not isinstance(frame, pd.DataFrame) or frame.empty or "제품코드" not in frame:
        return frame
    selected = {str(code).strip() for code in product_codes if str(code).strip()}
    if not selected:
        return frame.iloc[0:0].copy()
    normalized_codes = frame["제품코드"].fillna("").astype(str).str.strip()
    return frame.loc[normalized_codes.isin(selected)].copy()


def _without_master_resolved_semantics(query: dict, *, enabled: bool) -> dict:
    if not enabled:
        return query
    return {key: value for key, value in query.items()
            if key not in {"product_prescription_semantic", "product_di_semantic_group"}}


def _contract_purchase_price_map(frame: pd.DataFrame) -> dict[tuple[str, str], Decimal]:
    """Return only unambiguous positive R070 purchase prices by product/application."""
    result: dict[tuple[str, str], Decimal] = {}
    for (application, product), candidates in _groups(frame, ["단가적용거래처", "제품코드"]).items():
        if len(candidates) != 1:
            continue
        price = _first_positive_price(candidates.iloc[0], ("실입고단가", "장부입고단가", "otc 입고단가"))
        if price is not None:
            result[(str(product).strip(), str(application).strip())] = price
    return result


def _unresolved_order_price_codes(
    product_codes: list[str],
    *,
    cost_apply_code: str,
    contract_prices: Mapping[tuple[str, str], Decimal],
    order_price_3m: Mapping[tuple[str, str], Decimal | None],
) -> list[str]:
    """Return only products that still need the older one-year price window."""
    if not cost_apply_code:
        return []
    return [
        code for code in product_codes
        if (code, cost_apply_code) not in contract_prices
        and order_price_3m.get((code, cost_apply_code)) is None
    ]


def build_contract_price_params(params: dict) -> dict:
    # Order/forecast periods must not become a contract-start-date filter.
    query = {k: v for k, v in params.items() if k not in
             ('date_from', 'date_to', 'month_from', 'month_to')}
    query.update(ven_cd=params.get('cost_apply_cd'),
                 ven_nm=None if params.get('cost_apply_cd') else params.get('cost_apply_nm'),
                 as_of=date.fromisoformat(params['order_date']).strftime('%Y%m%d'))
    query['_order_contract_projection_only'] = True
    return query


def load_application_names(codes: list[str]) -> pd.DataFrame:
    """Read exact application identities using the current company connection."""
    if not codes:
        return pd.DataFrame(columns=['code', 'name'])
    return query_to_df(
        "SELECT RTRIM(Rd03_Ven_Cd) AS code, RTRIM(Rd03_Ven_Nm) AS name FROM dbo.Rddbc030 WHERE Rd03_Ven_Cd IN ("
        + ','.join('?' for _ in codes) + ')', tuple(codes))


def load_sources(params: dict, *, pending_all_applications: bool = False) -> dict:
    from app.services.snapshot_product_information_service import get_snapshot_product_information_result
    from app.services.dashboard_inventory_frequency_snapshot_service import resolve_dashboard_profile_stock_scope
    from app.services.analytics_sales_trend_service import get_stock_shortage_df
    from app.services.dashboard_inbound_facts_service import (
        get_dashboard_inbound_facts, get_dashboard_inbound_scope_authority,
    )
    from app.services.rddbc170_rddbc180_order_service import get_expected_inbound_product_totals
    from app.services.business_calendar_service import business_day_month_context, next_business_day_on_or_after, kst_today
    from app.services.ssai_business_calendar_repository import load_official_holidays
    from app.services.ssai_analysis_profile_service import load_dashboard_profile_checked, normalize_company_default_conditions

    input_reference = date.fromisoformat(params["order_date"])
    effective_business_day = next_business_day_on_or_after(input_reference)
    reference = (
        date.fromisoformat(effective_business_day.effective_date)
        if effective_business_day.status == "ready" else input_reference
    )
    source_request = {**params, "order_date": reference.isoformat()}
    timings = {}
    stage_evidence: dict[str, dict[str, Any]] = {}
    def call(stage, function, *a, input_rows: int | None = None, **kw):
        measurement = _source_measurement.get()
        before = len(measurement['queries']) if measurement is not None else 0
        with _phase(timings, stage, params['company_id']):
            value = function(*a, **kw)
        queries = measurement['queries'][before:] if measurement is not None else []
        physical_queries = [
            {
                "query_index": before + index + 1,
                "tables": [
                    name for name in str(record.get("tables") or "").split(",") if name
                ],
                "rows": record.get("rows"),
                "elapsed_ms": record.get("elapsed_ms"),
                "status": record.get("status"),
            }
            for index, record in enumerate(queries)
        ]
        for record in queries:
            if record.get('tables') == ['Rddbc010']:
                timings['code_names_sql'] = record.get('elapsed_ms', 0)
        sql_ms = sum(r.get('elapsed_ms', 0) for r in queries)
        timings[stage + '_sql'] = sql_ms
        timings[stage + '_python_other'] = max(0, timings[stage] - sql_ms)
        result_frame = value.get("df") if isinstance(value, Mapping) else value
        stage_evidence[stage] = {
            "label": _EVIDENCE_STAGE_LABELS.get(stage, stage),
            "elapsed_ms": round(timings[stage], 3),
            "sql_elapsed_ms": round(sql_ms, 3),
            "python_elapsed_ms": round(timings[stage + '_python_other'], 3),
            "input_rows": input_rows,
            "rows": len(result_frame) if isinstance(result_frame, pd.DataFrame) else None,
            "source_call_count": len(queries),
            "physical_queries": physical_queries,
        }
        log.info('[order_calculation.perf] company_id=%s stage=%s calls=%s sql_ms=%s python_other_ms=%s',
                 params['company_id'], stage, len(queries), sql_ms, timings[stage + '_python_other'])
        if physical_queries:
            log.info(
                '[order_calculation.query] company_id=%s stage=%s physical_queries=%s',
                params['company_id'], stage, physical_queries,
            )
        return value
    codes = [params.get(field + "_cd") for field in ("cost_apply", "stock_apply") if params.get(field + "_cd")]
    names = {}
    if codes:
        applications = call('application_codes', load_application_names, codes, input_rows=len(codes))
        names = dict(zip(applications['code'], applications['name']))
        for field in ("cost_apply", "stock_apply"):
            code = params.get(field + "_cd")
            if code and code not in names:
                raise ValueError(f"회사 {params['company_id']}에 적용처 코드 {code}가 없습니다. 대체하지 않았습니다.")
            if code:
                params[field + "_nm"] = names[code]
    from app.services.order_excel_export import general_target
    erp_target = general_target(names, params['company_id'])
    scope = resolve_dashboard_profile_stock_scope(company_id=params["company_id"])
    from app.services.order_stock_location_scope import prepare_order_stock_scope

    if (params.get("_order_stock_scope_resolved")
            and params.get("_order_stock_scope_policy") == "saved"):
        stock_codes = list(params.get("stock_cd_list") or [])
    else:
        scoped, stock_error, _ = prepare_order_stock_scope(
            params, default_codes=list(scope.stock_codes), saved_only=True,
        )
        if stock_error:
            raise ValueError(f"발주 계산 재고위치를 확인할 수 없습니다: {stock_error}")
        stock_codes = list(scoped["stock_cd_list"])
    if not stock_codes:
        raise ValueError("발주 계산 재고위치가 비어 있습니다.")
    from app.services.io_nlq import get_current_stock_location_name_map
    location_names = params.get('_order_stock_display_names') or get_current_stock_location_name_map()
    params['_order_stock_display_names'] = {code: location_names[code] for code in stock_codes if location_names.get(code)}
    source_params = {**source_request, "evaluation_month": reference.strftime("%Y%m"),
                     "policy_date": reference.strftime("%Y%m%d"), "today": reference.strftime("%Y%m%d"),
                     "date_to": reference.strftime("%Y%m%d"), "stock_cd_list": stock_codes,
                     "product_group_list": list(scope.product_group_codes),
                     "product_di_list": list(scope.product_di_codes),
                     "product_class_list": list(scope.product_class_codes), "stock_mode": scope.stock_mode}
    source_params["io_gu_list"] = list(scope.io_gu_codes)
    source_params["stock_cd"] = stock_codes[0] if len(stock_codes) == 1 else ""
    source_params["stock_cds"] = list(stock_codes)
    # Blank order locations are resolved against the whole verified profile,
    # even when the request selects only a subset of its warehouses.
    source_params['_order_saved_stock_cd_list'] = list(scope.stock_codes)
    source_params['_order_stock_display_names'] = dict(params['_order_stock_display_names'])
    source_params['_order_stock_scope_source'] = params.get('_order_stock_scope_source', 'company_default')
    source_params.pop("stock_nm", None)
    source_params["_require_company_io"] = True
    inbound_io_scope = resolve_saved_io_scope(scope.io_gu_codes, confirmed_trade_roles=True)
    for field in ("cost_apply", "stock_apply"):
        if source_params.get(field + "_cd"):
            source_params.pop(field + "_nm", None)
    master_frames = []
    def master(query):
        query = {**query, **{
            '_order_profile_' + key: source_params[key + '_list']
            for key in ('product_group', 'product_di', 'product_class')
        }}
        value = call('master', _master, query)
        master_frames.append(value)
        return value
    snapshot_request = {key: value for key, value in source_request.items()
                        if key not in ('date_from', 'date_to', 'month_from', 'month_to')}
    snapshot_request['evaluation_month'] = reference.strftime('%Y%m')
    snapshot = call('snapshot_master', get_snapshot_product_information_result,
        snapshot_request, master_loader=master,
        apply_viewer_projection=False, materialize_presentation=False, input_rows=0)
    if snapshot.get("meta", {}).get("snapshot_status") != "ready":
        return {"snapshot": snapshot}
    if not master_frames and not any(params.get(key) for key in (
        'frequency_grade', 'profit_grade', 'contribution_grade', 'lifecycle_status',
    )):
        master(snapshot_request)
    frame = snapshot.get("df", pd.DataFrame())
    if master_frames and not any(params.get(key) for key in (
        'frequency_grade', 'profit_grade', 'contribution_grade', 'lifecycle_status',
    )):
        frame = supplement_order_master(frame, master_frames[0])
    if frame.empty:
        return {"snapshot": snapshot, "base": frame}
    candidate_codes = _normalized_product_codes(frame)
    profile = load_dashboard_profile_checked(company_id=params["company_id"])
    defaults = normalize_company_default_conditions(profile.profile)
    vendor_lookback_days = int(defaults.get("major_purchase_vendor_days", 90))
    vendor_period = [
        (reference - timedelta(days=max(1, vendor_lookback_days) - 1)).strftime('%Y%m%d'),
        reference.strftime('%Y%m%d'),
    ]
    source_params['_order_selection_contract'] = True
    scope_started = time.perf_counter()
    scope_authority = None
    if order_scope_active(params):
        scope_authority = call(
            'representative_vendor_scope_authority', get_dashboard_inbound_scope_authority,
            {**source_params, 'inbound_product_code_list': candidate_codes}, data_cutoff_date=reference.strftime("%Y%m%d"),
            vendor_lookback_days=vendor_lookback_days, io_scope=inbound_io_scope,
            input_rows=len(candidate_codes),
        )
        frame = filter_base_by_order_scope(frame, scope_authority, params)
    selected_codes = _normalized_product_codes(frame)
    master_semantics_resolved = bool(
        source_params.get("product_prescription_semantic")
        or source_params.get("product_di_semantic_group")
    )
    timings['representative_vendor_scope_filter'] = (time.perf_counter() - scope_started) * 1000
    stage_evidence['early_scope'] = {
        "label": _EVIDENCE_STAGE_LABELS['early_scope'],
        "elapsed_ms": round(timings['representative_vendor_scope_filter'], 3),
        "input_rows": len(candidate_codes), "rows": len(selected_codes), "source_call_count": 0,
    }
    if not selected_codes:
        return {
            "snapshot": snapshot, "base": frame, "demand": pd.DataFrame(),
            "suppliers": scope_authority if isinstance(scope_authority, pd.DataFrame) else pd.DataFrame(),
            "pending": pd.DataFrame(), "prices": {"df": pd.DataFrame(), "meta": {}}, "contracts": {},
            "business_dates": [], "calendar_status": "not_needed", "elapsed_days": 0,
            "normal_outbound_verified": True, "source_params": source_params,
            "current_customer_counts": {}, "order_history": pd.DataFrame(), "order_history_complete": True,
            "performance_ms": timings, "order_history_period": [],
            "diagnostic_candidate_product_codes": candidate_codes,
            "diagnostic_scoped_product_codes": selected_codes,
            "diagnostic_stage_evidence": stage_evidence,
            "input_order_date": input_reference.isoformat(),
            "effective_business_date": reference.isoformat(),
            "business_date_shifted": effective_business_day.shifted,
            "business_date_shift_days": effective_business_day.shift_days,
            "effective_business_date_status": effective_business_day.status,
            "business_date_authority": effective_business_day.authority,
        }
    inbound_params = {**source_params, "inbound_product_code_list": selected_codes}
    if order_scope_active(params):
        # The product-grain compact authority already resolved the winning
        # R110 vendor and both staff roles.  Re-reading 365-day detail after
        # early scope only recreates the same order fields at much higher cost.
        selected_set = set(selected_codes)
        supplier_started = time.perf_counter()
        suppliers = scope_authority.loc[
            scope_authority["product_code"].fillna("").astype(str).str.strip().isin(selected_set)
        ].copy()
        suppliers.attrs.update(dict(getattr(scope_authority, "attrs", {}) or {}))
        suppliers.attrs["inbound_product_scope_count"] = len(selected_codes)
        suppliers.attrs["inbound_product_scope_sql_mode"] = "reused_profile_compact_authority"
        suppliers.attrs["inbound_product_scope_bind_count"] = 0
        timings['representative_vendor'] = (time.perf_counter() - supplier_started) * 1000
        stage_evidence['representative_vendor'] = {
            "label": _EVIDENCE_STAGE_LABELS['representative_vendor'],
            "elapsed_ms": round(timings['representative_vendor'], 3),
            "rows": len(suppliers),
            "source_call_count": 0,
        }
    else:
        suppliers = call('representative_vendor', get_dashboard_inbound_scope_authority, inbound_params,
            data_cutoff_date=reference.strftime("%Y%m%d"),
            vendor_lookback_days=vendor_lookback_days, io_scope=inbound_io_scope,
            input_rows=len(selected_codes))
    if isinstance(suppliers, pd.DataFrame):
        stage_evidence['representative_vendor'].update({
            "configured_days": vendor_lookback_days,
            "source_period": vendor_period,
            "input_rows": len(candidate_codes),
            "source_rows": int(suppliers.attrs.get("inbound_source_rows", 0)),
            "query_elapsed_ms": int(suppliers.attrs.get("inbound_query_elapsed_ms", 0)),
            "product_scope_count": int(suppliers.attrs.get("inbound_product_scope_count", 0)),
            "scope_sql_mode": suppliers.attrs.get("inbound_product_scope_sql_mode", "none"),
            "scope_bind_count": int(suppliers.attrs.get("inbound_product_scope_bind_count", 0)),
        })
    if order_scope_active(params) and _normalized_product_codes(suppliers, "product_code") != selected_codes:
        raise ValueError("대표매입처 compact authority와 선택 제품 집합이 일치하지 않습니다.")
    if order_scope_active(params) or params.get("exact_product_codes"):
        source_params["order_product_code_list"] = selected_codes
    timings['representative_vendor_scope_product_count'] = len(selected_codes)
    # No new forecast model; the existing service supplies stock and quantity forecast together.
    # Saved classification is R040 Tax scope, not the legacy Physic_Gu filter.
    demand_params = build_demand_params(source_params, scope)
    demand = call('forecast_stock', get_stock_shortage_df, demand_params,
                  product_universe_df=frame[["제품코드"]], order_real_stock_full_sum=True,
                  input_rows=len(selected_codes))
    for key in (
        'stock_sql_ms', 'stock_aggregate_ms', 'stock_shortage_build_ms', 'stock_shortage_total_ms',
        'forecast_source_rows', 'forecast_source_sql_ms', 'forecast_source_query_count',
    ):
        timings[key] = demand.attrs.get(key, 0)
    timings['forecast_source_representation'] = demand.attrs.get('forecast_source_representation', 'legacy')
    from app.services.analytics_sales_trend_service import get_outbound_customer_counts_df
    from app.services.rddbc170_rddbc180_order_service import get_order_df, normalize_order_params
    customer_params = _without_master_resolved_semantics({**demand_params,
        'date_from': reference.replace(day=1).strftime('%Y%m%d'),
        'date_to': reference.strftime('%Y%m%d')}, enabled=master_semantics_resolved)
    customer_params['order_product_code_list'] = selected_codes
    today = kst_today()
    completed_through = reference if reference < today else reference - timedelta(days=1)
    customer_params.update(_order_capture_paid_sales=reference <= min(input_reference, today),
                           completed_through=completed_through.strftime('%Y%m%d'))
    current_customer_counts = call('current_customer_source', get_outbound_customer_counts_df,
                                   customer_params, input_rows=len(selected_codes))
    processing_started = time.perf_counter()
    customer_counts = (
        current_customer_counts.set_index('제품코드')['거래처수'].astype(int).to_dict()
        if not current_customer_counts.empty else {}
    )
    timings['current_customer_mapping'] = (time.perf_counter() - processing_started) * 1000
    pending_params = _without_master_resolved_semantics(
        build_pending_params(source_params, all_applications=pending_all_applications),
        enabled=master_semantics_resolved,
    )
    pending_params['pending_product_code_list'] = selected_codes
    pending_params['_capture_erp_order_recheck'] = True
    pending_observed = time.monotonic()
    pending_source = call('pending_four_business_days', get_expected_inbound_product_totals,
                          pending_params, input_rows=len(selected_codes))
    pending = (_filter_order_price_history_products(pending_source, selected_codes)
               if master_semantics_resolved else pending_source)
    stage_evidence['pending_four_business_days'].update({
        'source_rows': len(pending_source), 'scoped_rows': len(pending),
    })
    from app.services.order_procurement_policy import general_sources, load_handling, source_product_scope

    handling = call('warehouse_handling', load_handling, source_params, selected_codes, reference,
                    input_rows=len(selected_codes))
    evidence_scope = source_product_scope(source_params, frame, demand, pending, handling)
    selected_codes = sorted(evidence_scope['history'])
    history_request = {**source_params, 'order_product_code_list': selected_codes}
    stage_evidence['warehouse_handling'].update({key + '_count': len(codes) for key, codes in evidence_scope.items()})
    contracts = {}
    if selected_codes and (params.get("cost_apply_cd") or params.get("cost_apply_nm")):
        from app.services.rddbc070_service import get_rddbc070_current_result
        contracts = call('contract_prices', get_rddbc070_current_result, build_contract_price_params(history_request), input_rows=len(selected_codes))
        contract_profile = dict(
            (contracts.get("df").attrs.get("order_contract_price_profile") or {})
            if isinstance(contracts, Mapping) and isinstance(contracts.get("df"), pd.DataFrame) else {}
        )
        if contract_profile:
            timings.update({
                f"contract_prices_{key}": value
                for key, value in contract_profile.items()
                if isinstance(value, (int, float))
            })
            contract_detail_ms = {
                "contract_prices_sql": contract_profile.get("r070_sql_fetch_ms", 0),
                "contract_prices_normalize": contract_profile.get("result_dataframe_normalize_ms", 0),
                "contract_prices_dedupe": contract_profile.get("latest_duplicate_handling_ms", 0),
                # R070 has no independent code/name or cost-apply join. Those
                # remain in the existing merge_mapping phase after all sources load.
                "contract_prices_map_build": 0.0,
                "contract_prices_merge": 0.0,
                "contract_prices_finalize": contract_profile.get("final_price_dataframe_ms", 0),
            }
            timings.update(contract_detail_ms)
            stage_evidence["contract_prices"].update({
                "r070_profile": contract_profile,
                "unique_key_count": contract_profile.get("unique_key_count"),
                "duplicate_count": contract_profile.get("latest_duplicate_count"),
                "dataframe_shape": contract_profile.get("output_shape"),
                "detail_elapsed_ms": contract_detail_ms,
            })
            log.info(
                "[order_calculation.perf] company_id=%s stage=contract_prices_detail %s",
                params["company_id"],
                contract_detail_ms,
            )
    contract_prices = _contract_purchase_price_map(contracts.get("df", pd.DataFrame()))
    cost_apply_code = str(params.get("cost_apply_cd") or "").strip()
    unit_history_params = _without_master_resolved_semantics(
        build_order_unit_history_params(history_request, reference=reference),
        enabled=master_semantics_resolved,
    )
    unit_history_params['order_unit_product_code_list'] = selected_codes
    unit_history_params['_order_unit_selected_scope'] = True
    unit_recent_start = (pd.Timestamp(reference) - pd.DateOffset(months=1)).strftime('%Y%m%d')
    order_history_unit_source = call(
        'order_history_unit_source', get_order_df, unit_history_params,
        mode='order', input_rows=len(selected_codes),
    ) if selected_codes else pd.DataFrame()
    order_history_recent_complete, order_history_unit_complete = _unit_history_completeness(
        order_history_unit_source, recent_start=unit_recent_start,
        top=normalize_order_params(unit_history_params, mode='order')['top'],
    )
    order_history_unit = (
        _filter_order_price_history_products(order_history_unit_source, selected_codes)
        if master_semantics_resolved and not order_history_unit_source.attrs.get('order_unit_scope_applied')
        else order_history_unit_source
    )
    if 'order_history_unit_source' in stage_evidence and isinstance(order_history_unit, pd.DataFrame):
        stage_evidence['order_history_unit_source'].update({
            'query_mode': order_history_unit.attrs.get('order_history_query_mode', 'registered_order_display'),
            'dataframe_shape': list(order_history_unit.shape),
            'source_rows': int(order_history_unit_source.attrs.get('order_unit_raw_source_rows', len(order_history_unit_source))),
            'scoped_rows': len(order_history_unit),
            'scope_out_rows': int(order_history_unit_source.attrs.get('order_unit_scope_out_rows', 0)),
            'duplicate_count': int(order_history_unit_source.attrs.get('order_unit_scope_duplicate_count', 0)),
            'selected_scope_complete': bool(order_history_unit_source.attrs.get('order_unit_history_complete_scope')),
            'selected_scope_product_count': int(order_history_unit_source.attrs.get('order_unit_scope_product_count', 0)),
            'physical_source_calls': int(order_history_unit_source.attrs.get('order_unit_physical_source_calls', 0)),
        })
    unresolved_after_contract = _unresolved_order_price_codes(
        selected_codes,
        cost_apply_code=cost_apply_code,
        contract_prices=contract_prices,
        order_price_3m={},
    )
    three_month_start = (pd.Timestamp(reference) - pd.DateOffset(months=3)).date()
    history_3m_params = build_order_price_history_window_params(
        history_request,
        date_from=three_month_start,
        date_to=reference,
    )
    history_3m_params['order_price_product_code_list'] = unresolved_after_contract
    order_history_3m_source = (
        call(
            'order_history_3m_source', get_order_df, history_3m_params,
            mode='order', input_rows=len(unresolved_after_contract),
        )
        if unresolved_after_contract else pd.DataFrame()
    )
    history_scope_started = time.perf_counter()
    order_history_3m = _filter_order_price_history_products(order_history_3m_source, selected_codes)
    timings['order_history_3m_scope_filter'] = (time.perf_counter() - history_scope_started) * 1000
    stage_evidence.setdefault('order_history_3m_source', {
        'label': _EVIDENCE_STAGE_LABELS['order_history_3m_source'],
        'elapsed_ms': 0.0, 'rows': 0, 'source_call_count': 0,
    }).update({
        'source_rows': len(order_history_3m_source), 'scoped_rows': len(order_history_3m),
        'selected_product_count': len(selected_codes), 'unresolved_after_contract': len(unresolved_after_contract),
        'query_mode': order_history_3m_source.attrs.get('order_history_query_mode', 'skipped_no_unresolved_contract'),
        'scope_bind_count': int(order_history_3m_source.attrs.get('order_price_scope_bind_count', 0)),
        'python_other_ms': round(
            timings.get('order_history_3m_source_python_other', 0) + timings['order_history_3m_scope_filter'], 3
        ),
    })
    order_price_3m = _latest_order_prices_by_windows(
        order_history_3m, reference=reference, months=(3,),
    )[3]
    unresolved_price_codes = _unresolved_order_price_codes(
        selected_codes,
        cost_apply_code=cost_apply_code,
        contract_prices=contract_prices,
        order_price_3m=order_price_3m,
    )
    log.info(
        '[order_calculation.perf] company_id=%s stage=order_price_history_scope selected_product_count=%s '
        'unresolved_after_contract=%s unresolved_after_3m=%s',
        params['company_id'], len(selected_codes), len(unresolved_after_contract), len(unresolved_price_codes),
    )
    order_history_1y = pd.DataFrame()
    order_history_1y_source = pd.DataFrame()
    order_price_1y: dict[tuple[str, str], Decimal | None] = {}
    history_1y_params = None
    if unresolved_price_codes:
        history_1y_params = build_order_price_history_window_params(
            history_request,
            date_from=(pd.Timestamp(reference) - pd.DateOffset(months=12)).date(),
            date_to=three_month_start - timedelta(days=1),
        )
        history_1y_params['order_price_product_code_list'] = unresolved_price_codes
        order_history_1y_source = call(
            'order_history_1y_source', get_order_df, history_1y_params,
            mode='order', input_rows=len(unresolved_price_codes),
        )
        history_scope_started = time.perf_counter()
        order_history_1y = _filter_order_price_history_products(order_history_1y_source, unresolved_price_codes)
        timings['order_history_1y_scope_filter'] = (time.perf_counter() - history_scope_started) * 1000
        stage_evidence['order_history_1y_source'].update({
            'source_rows': len(order_history_1y_source), 'scoped_rows': len(order_history_1y),
            'selected_product_count': len(selected_codes),
            'unresolved_after_contract_and_3m': len(unresolved_price_codes),
            'query_mode': order_history_1y_source.attrs.get('order_history_query_mode', 'registered_order_display'),
            'scope_bind_count': int(order_history_1y_source.attrs.get('order_price_scope_bind_count', 0)),
            'python_other_ms': round(
                timings['order_history_1y_source_python_other'] + timings['order_history_1y_scope_filter'], 3
            ),
        })
        order_price_1y = _latest_order_prices_by_windows(
            order_history_1y, reference=reference, months=(12,),
        )[12]
    order_history_parts = [
        frame
        for frame in (order_history_3m, order_history_1y)
        if isinstance(frame, pd.DataFrame) and not frame.empty
    ]
    order_history = (
        pd.concat(order_history_parts, ignore_index=True)
        if order_history_parts
        else pd.DataFrame()
    )
    history_params = history_1y_params or history_3m_params
    history_source_frames = (order_history_3m_source, order_history_1y_source)
    order_price_history_complete = all(
        len(frame) < normalize_order_params(query, mode='order')['top']
        for frame, query in ((order_history_3m_source, history_3m_params), (order_history_1y_source, history_1y_params))
        if query is not None
    )
    if any(not frame.empty and frame.duplicated(['발주일자', '발주거래처코드', '발주순번', '상세순번']).any() for frame in history_source_frames):
        order_price_history_complete = False
    log.info(
        '[order_calculation.downstream_scope] company_id=%s selected_products=%s semantic_resolved=%s '
        'customer_scope_mode=%s unit_query_mode=%s raw_source_rows=%s scoped_rows=%s scope_out_rows=%s '
        'duplicate_count=%s complete=%s physical_source_calls=%s unit_elapsed_ms=%s '
        'pending_source_rows=%s pending_scoped_rows=%s',
        params['company_id'], len(selected_codes), master_semantics_resolved,
        current_customer_counts.attrs.get('order_product_scope_mode', 'unknown'),
        order_history_unit_source.attrs.get('order_history_query_mode', 'unknown'),
        int(order_history_unit_source.attrs.get('order_unit_raw_source_rows', len(order_history_unit_source))),
        len(order_history_unit), int(order_history_unit_source.attrs.get('order_unit_scope_out_rows', 0)),
        int(order_history_unit_source.attrs.get('order_unit_scope_duplicate_count', 0)),
        order_history_unit_complete,
        stage_evidence.get('order_history_unit_source', {}).get('source_call_count', 0),
        timings.get('order_history_unit_source', 0),
        len(pending_source), len(pending),
    )
    end = reference + timedelta(days=max(120, int(params["target_days"]) * 4 + 62))
    end = end.replace(day=monthrange(end.year, end.month)[1])
    authority = call('official_calendar', load_official_holidays, start_date=reference.replace(day=1), end_date=end, input_rows=0)
    business_dates = []
    if authority.status == "ready":
        cursor = reference.replace(day=1)
        while cursor <= end:
            if cursor.weekday() < 5 and cursor.strftime("%Y%m%d") not in authority.holiday_dates:
                business_dates.append(cursor)
            cursor += timedelta(days=1)
    context = business_day_month_context(evaluation_date=reference)
    calendar_status = authority.status if effective_business_day.status == "ready" else "unavailable"
    result = {"snapshot": snapshot, "base": frame, "demand": demand, "erp_order_export_target": erp_target,
            "suppliers": suppliers, "pending": pending, "contracts": contracts,
            "business_dates": business_dates, "calendar_status": calendar_status,
            "elapsed_days": context.elapsed_business_days,
            "input_order_date": input_reference.isoformat(),
            "effective_business_date": reference.isoformat(),
            "business_date_shifted": effective_business_day.shifted,
            "business_date_shift_days": effective_business_day.shift_days,
            "effective_business_date_status": effective_business_day.status,
            "business_date_authority": effective_business_day.authority,
            "normal_outbound_verified": True,
            "source_params": source_params, "current_customer_counts": customer_counts,
            "paid_sales": (_index(current_customer_counts)
                           if current_customer_counts.attrs.get('paid_sales_complete') else None),
            "paid_completed_through": completed_through,
            "order_history": order_history, "order_history_3m": order_history_3m,
            "order_history_1y": order_history_1y,
            "order_history_unit": order_history_unit,
            "order_history_complete": order_history_unit_complete,
            "order_history_recent_complete": order_history_recent_complete,
            "order_history_price_complete": order_price_history_complete,
            "order_history_price_truncated": not order_price_history_complete,
            "order_price_3m": order_price_3m, "order_price_1y": order_price_1y,
            "contract_purchase_prices": contract_prices,
            "performance_ms": timings,
            "order_history_period": [history_params['date_from'], history_params['date_to']],
            "order_history_3m_period": [history_3m_params['date_from'], history_3m_params['date_to']],
            "order_history_1y_period": ([history_1y_params['date_from'], history_1y_params['date_to']]
                                        if history_1y_params else []),
            "order_history_unit_period": [unit_history_params['date_from'], unit_history_params['date_to']],
            "order_history_unit_recent_period": [unit_recent_start, unit_history_params['date_to']],
            "representative_vendor_period": vendor_period,
            "representative_vendor_days": vendor_lookback_days,
            "diagnostic_candidate_product_codes": candidate_codes,
            "diagnostic_scoped_product_codes": sorted(set().union(*evidence_scope.values())),
            "handling": handling, "procurement_source_scope": evidence_scope,
            'erp_order_recheck': (pending_observed, pending_params, pending_source.attrs.get('erp_order_open_guard')),
            "diagnostic_stage_evidence": stage_evidence}
    result.update(call('procurement_policy', general_sources, source_params, result, reference))
    return result


def _index(frame: pd.DataFrame, column="제품코드") -> dict:
    if frame is None or frame.empty or column not in frame:
        return {}
    if frame[column].duplicated().any():
        raise ValueError(f"원천 제품 grain 충돌: {column}")
    return {str(row[column]).strip(): row for row in frame.to_dict("records")}


def vendor_identity(basic, supplier, *, registered=False):
    prefix = 'master_order_vendor_' if registered else 'recent_inbound_vendor_'
    result = []
    for suffix, column in (('code', '제품등록 발주처코드'), ('name', '제품등록 발주처')):
        key = prefix + suffix
        value = supplier[key] if key in supplier else basic.get(column) if registered else None
        result.append('' if value is None or pd.isna(value) else str(value).strip())
    return tuple(result)


def filter_base_by_order_scope(
    base: pd.DataFrame,
    suppliers: pd.DataFrame,
    params: Mapping[str, Any],
) -> pd.DataFrame:
    """Apply the final order staff/vendor predicates before expensive sources.

    ``suppliers`` is already the authoritative, one-row-per-product result of
    representative inbound-vendor selection.  Keeping this predicate shared
    with result assembly prevents a staff query from calculating demand and
    prices for products that can never appear in its result.
    """
    if not isinstance(base, pd.DataFrame) or base.empty:
        return base
    if not order_scope_active(params):
        return base
    if not isinstance(suppliers, pd.DataFrame) or suppliers.empty or "product_code" not in suppliers:
        suppliers = pd.DataFrame(columns=["product_code"])
    elif suppliers["product_code"].duplicated().any():
        # Keep the existing source-grain contract from _index(): a duplicate
        # product row is an authority error, never a row-order tie-break.
        raise ValueError("원천 제품 grain 충돌: product_code")

    # Representative-vendor facts have already been calculated from the
    # unscoped R110 source.  Use only the authority columns needed for this
    # final predicate instead of materializing every Snapshot/facts row as a
    # Python dictionary.
    def scope_text(value: Any) -> str:
        return str(value or "").strip()

    authority_columns = {
        "master_order_staff_code": "_order_staff_code",
        "master_order_staff_name": "_order_staff_name",
        "manufacturer_staff_code": "_pharma_staff_code",
        "manufacturer_staff_name": "_pharma_staff_name",
        "master_order_vendor_code": "_vendor_code",
        "master_order_vendor_name": "_vendor_name",
        "recent_inbound_vendor_code": "_major_code",
        "recent_inbound_vendor_name": "_major_name",
        "purchase_vendor_match": "_purchase_match",
    }
    supplier_columns = set(suppliers.columns)
    supplier_view = suppliers.reindex(columns=["product_code", *authority_columns]).copy()
    for source in authority_columns:
        if source not in supplier_columns:
            supplier_view[source] = ""
    supplier_view["_product_code"] = supplier_view["product_code"].map(scope_text)
    # _index() used a dict comprehension and consequently retained the last
    # normalized key if differently formatted source keys collided.
    supplier_view = supplier_view.drop_duplicates("_product_code", keep="last").set_index("_product_code")
    for source, target in authority_columns.items():
        supplier_view[target] = supplier_view[source].map(scope_text)

    base_codes = base["제품코드"].map(scope_text) if "제품코드" in base else pd.Series("", index=base.index)
    aligned = supplier_view.reindex(base_codes)
    aligned.index = base.index
    mask = pd.Series(True, index=base.index)
    order_filter = scope_text(params.get("order_staff_nm"))
    pharma_filter = scope_text(params.get("pharma_staff_nm"))
    order_vendor_code = params.get("order_vendor_cd")
    if order_filter:
        mask &= aligned["_order_staff_code"].eq(order_filter) | aligned["_order_staff_name"].str.contains(order_filter, regex=False, na=False)
    if pharma_filter:
        mask &= aligned["_pharma_staff_code"].eq(pharma_filter) | aligned["_pharma_staff_name"].str.contains(pharma_filter, regex=False, na=False)
    if order_vendor_code:
        mask &= aligned["_vendor_code"].eq(order_vendor_code)
    for key, column in (("order_vendor_nm", "_vendor_name"), ("major_vendor_nm", "_major_name")):
        if params.get(key):
            found = pd.Series(False, index=base.index)
            for term in split_filter_values(params[key]):
                found |= aligned[column].str.contains(term, regex=False, na=False)
            mask &= found
    if params.get('major_vendor_cd'):
        mask &= aligned['_major_code'].eq(params['major_vendor_cd'])
    if params.get('purchase_vendor_cd') or params.get('purchase_vendor_nm'):
        mask &= aligned['_purchase_match'].isin(('1', '1.0', 'True'))
    # The former ``DataFrame(rows, ...)`` construction also reset the index.
    # Preserve that caller-visible frame contract while avoiding record copies.
    return base.loc[mask].reset_index(drop=True).copy()


def order_scope_active(params: Mapping[str, Any]) -> bool:
    return any(str(params.get(key) or "").strip() for key in (
        "order_staff_nm", "pharma_staff_nm", "order_vendor_cd", "order_vendor_nm",
        "purchase_vendor_cd", "purchase_vendor_nm", "major_vendor_cd", "major_vendor_nm",
    ))


def order_scope_row_matches(params: Mapping[str, Any], supplier: Mapping[str, Any]) -> bool:
    """Return the authoritative post-representative-vendor scope decision."""
    order_code = str(supplier.get("master_order_staff_code") or "").strip()
    order_name = str(supplier.get("master_order_staff_name") or "").strip()
    pharma_code = str(supplier.get("manufacturer_staff_code") or "").strip()
    pharma_name = str(supplier.get("manufacturer_staff_name") or "").strip()
    vendor_code = str(supplier.get("master_order_vendor_code") or "").strip()
    vendor_name = str(supplier.get("master_order_vendor_name") or "").strip()
    order_filter = str(params.get("order_staff_nm") or "").strip()
    pharma_filter = str(params.get("pharma_staff_nm") or "").strip()
    if order_filter and order_filter != order_code and order_filter not in order_name:
        return False
    if pharma_filter and pharma_filter != pharma_code and pharma_filter not in pharma_name:
        return False
    if params.get("order_vendor_cd") and params["order_vendor_cd"] != vendor_code:
        return False
    if params.get("order_vendor_nm") and not any(term in vendor_name for term in split_filter_values(params["order_vendor_nm"])):
        return False
    if params.get('major_vendor_cd') and params['major_vendor_cd'] != str(supplier.get('recent_inbound_vendor_code') or '').strip():
        return False
    if params.get('major_vendor_nm') and not any(term in str(supplier.get('recent_inbound_vendor_name') or '')
                                                 for term in split_filter_values(params['major_vendor_nm'])):
        return False
    if (params.get('purchase_vendor_cd') or params.get('purchase_vendor_nm')) and str(supplier.get('purchase_vendor_match')) not in ('1', '1.0', 'True'):
        return False
    return True


def assemble_result(params: Mapping[str, Any], sources: dict, *, references=None, hospital_parent=False) -> pd.DataFrame:
    assembly_started = time.perf_counter()
    timings = sources.setdefault('performance_ms', {})
    input_order_date = str(params["order_date"])
    effective_order_date = str(sources.get("effective_business_date") or input_order_date)
    reference = date.fromisoformat(effective_order_date)
    conditions = OrderConditions(reference, int(params["safety_days"]),
                                 int(params["target_days"]), int(params["closing_day"]))
    next_month_date = (
        date(reference.year + 1, 1, 1)
        if reference.month == 12 else date(reference.year, reference.month + 1, 1)
    )
    next_month_key = next_month_date.strftime("%Y%m")
    closing_relation = closing_day_relation(conditions)
    closing_cycle_next_month_policy = closing_relation in {"ON", "AFTER"}
    dates = sources.get("business_dates", [])
    horizon = horizon_dates(conditions, dates)
    safety = sorted(d for d in dates if d > reference)[:conditions.safety_days]
    month_day_counts = Counter(d.strftime('%Y%m') for d in set(dates))
    horizon_month_counts = Counter(d.strftime('%Y%m') for d in horizon)
    safety_month_counts = Counter(d.strftime('%Y%m') for d in safety)
    plan_month = next_month_key if closing_cycle_next_month_policy else reference.strftime("%Y%m")
    if closing_cycle_next_month_policy:
        horizon_month_counts = {next_month_key: conditions.target_days}
        safety_month_counts = {next_month_key: conditions.safety_days}
    needs_next = next_month_key in horizon_month_counts or next_month_key in safety_month_counts
    mapping_started = time.perf_counter()
    demand_rows = _index(sources.get("demand", pd.DataFrame()))
    vendors = _index(sources.get("suppliers", pd.DataFrame()), "product_code")
    pending = _index(sources.get("pending", pd.DataFrame()))
    history_groups = _history_index(sources.get('order_history_unit', pd.DataFrame()))
    policy_book = sources.get('price_book')
    expanded_units = _history_index(policy_book['unit_history']) if policy_book else {}
    order_price_3m = sources.get('order_price_3m')
    order_price_1y = sources.get('order_price_1y')
    if order_price_3m is None or order_price_1y is None:
        order_price_maps = _latest_order_prices_by_windows(
            sources.get('order_history', pd.DataFrame()), reference=reference, months=(3, 12),
        )
        order_price_3m = order_price_maps[3]
        order_price_1y = order_price_maps[12]
    contract_purchase_prices = sources.get('contract_purchase_prices')
    if contract_purchase_prices is None:
        contract_purchase_prices = _contract_purchase_price_map(sources.get('contracts', {}).get('df', pd.DataFrame()))
    timings['merge_mapping'] = (time.perf_counter() - mapping_started) * 1000
    month_days = len({d for d in dates if (d.year, d.month) == (reference.year, reference.month)})
    current_month = reference.strftime('%Y%m')
    monthly_dates = {d for d in dates if (d.year, d.month) == (reference.year, reference.month)}
    cutoff = sources.get("paid_completed_through")
    complete_days = sum(d <= cutoff for d in monthly_dates) if cutoff else 0
    business_day = sum(d <= reference for d in monthly_dates)
    unit_ms = 0
    demand_ms = price_ms = quantity_ms = 0
    output = []
    for basic in sources.get("base", pd.DataFrame()).to_dict("records"):
        code = str(basic["제품코드"]).strip()
        demand = demand_rows.get(code, {})
        supplier = vendors.get(code, {})
        major_code, major_name = vendor_identity(basic, supplier)
        master_code, master_name = vendor_identity(basic, supplier, registered=True)
        use_master = params.get('actual_vendor_basis', '대표매입처') == '제품등록 발주처'
        vendor_code, vendor_name = (master_code, master_name) if use_master else (major_code, major_name)
        order_staff_code = supplier.get('master_order_staff_code', basic.get('제품등록 발주담당자코드'))
        order_staff_name = supplier.get('master_order_staff_name', basic.get('제품등록 발주담당자'))
        order_staff_code = '' if order_staff_code is None or pd.isna(order_staff_code) else str(order_staff_code).strip()
        order_staff_name = '' if order_staff_name is None or pd.isna(order_staff_name) else str(order_staff_name).strip()
        pharma_staff_code = str(supplier.get("manufacturer_staff_code") or "").strip()
        pharma_staff_name = str(supplier.get("manufacturer_staff_name") or "").strip()
        if not order_scope_row_matches(params, supplier):
            continue
        demand_started = time.perf_counter()
        stock = decimal_or_none(demand.get("현재재고수량"))
        if stock is None:
            stock = decimal_or_none(demand.get("실재고수량"))
        if params.get("stock_apply_nm") and not params.get("stock_apply_cd"):
            # A name-only application cannot safely constrain stock by an exact code.
            stock = None
        forecast_plan = decimal_or_none(demand.get("당월 예상출고수량"))
        base_plan = decimal_or_none(demand.get("예상기준월수량"))
        if base_plan is None:
            base_plan = forecast_plan
        basis = str(demand.get("수요예상기준") or "")
        current_actual = decimal_or_none(demand.get("당월 현재출고수량"))
        recent_3m_avg = decimal_or_none(demand.get("최근3개월평균수요수량"))
        if recent_3m_avg is None:
            recent_3m_avg = decimal_or_none(demand.get("최근3개월평균출고수량"))
        previous_3m_avg = decimal_or_none(demand.get("직전3개월평균수요수량"))
        completed_months = int(decimal_or_none(demand.get("완료월수")) or 0)
        recent_3m_avg, previous_3m_avg = _exact_three_month_averages(
            demand, reference, recent_3m_avg, previous_3m_avg, completed_months,
        )
        frequency_grade = str(basic.get("출고빈도등급") or demand.get("출고빈도등급") or "").strip().upper()
        grade_missing = basic.get('출고자료상태') == '승인자료에 제품 없음'
        trend_rate, trend_adjustment, trend_reason = (None, Decimal(0), "승인 출고빈도등급 없음") if grade_missing else demand_trend_adjustment(
            recent_3m_avg=recent_3m_avg,
            previous_3m_avg=previous_3m_avg,
            completed_months=completed_months,
            frequency_grade=frequency_grade,
        )
        adjusted_plan = base_plan * (Decimal(1) + trend_adjustment) if base_plan is not None and not grade_missing else None
        # Missing grade authority must not bypass the existing F/X exclusions.
        forecast_ready = bool(
            adjusted_plan is not None and adjusted_plan > 0 and basis and "부족" not in basis
            and not grade_missing and frequency_grade not in ('UNAVAILABLE', '자료 부족')
        )
        # A current-month projection or actual pace alone is not evidence for the next month.
        model_backed = (frequency_grade in {"A", "B", "C", "D", "E", "F", "X"}
                        and decimal_or_none(demand.get("예상기준월수량")) is not None
                        and basis in {"최근3개월평균수요수량", "최근6개월평균수요수량", "완료월평균수요수량"})
        plans = period_forecasts(plan_month, adjusted_plan if forecast_ready else None,
                                 next_month_key, needs_next, model_backed)
        # Explicit month-specific evidence takes precedence, including an unavailable forecast.
        explicit_plans = sources.get("future_plans", {}).get(code, {})
        if not grade_missing:
            plans.update(explicit_plans)
        next_month_plan = decimal_or_none(plans.get(next_month_key))
        next_month_business_days = int(month_day_counts.get(next_month_key, 0))
        next_month_daily = (
            next_month_plan / Decimal(next_month_business_days)
            if needs_next and next_month_plan is not None and next_month_business_days > 0
            else None
        )
        if needs_next and next_month_key in plans:
            plans[next_month_key] = next_month_plan
        hd, missing = demand_for_month_counts(horizon_month_counts, month_day_counts, plans)
        sd, safety_missing = demand_for_month_counts(safety_month_counts, month_day_counts, plans)
        elapsed = sources.get("elapsed_days")
        daily = (
            next_month_daily if closing_cycle_next_month_policy
            else adjusted_plan / Decimal(month_days) if reference.strftime("%Y%m") in plans and month_days else None
        )
        forecast_basis = basis
        basis = (
            "다음달 예측기반" if closing_cycle_next_month_policy and next_month_daily is not None
            else "예측기반" if reference.strftime("%Y%m") in plans
            else "수요근거 없음"
        )
        fallback_reason = trend_reason
        if (not grade_missing and not closing_cycle_next_month_policy and not plans and sources.get("normal_outbound_verified")
                and current_actual is not None and current_actual > 0 and elapsed):
            daily = current_actual / Decimal(elapsed)
            # Actual-pace fallback is allowed only within the known current month.
            hd = (current_actual * len(horizon) / Decimal(elapsed)
                  if all(d.month == reference.month for d in horizon) else None)
            sd = (current_actual * len(safety) / Decimal(elapsed)
                  if all(d.month == reference.month for d in safety) else None)
            basis = "실적기반"
            fallback_reason = "current_month_actual_pace"
            missing = tuple(m for m in missing if m != reference.strftime("%Y%m"))
            safety_missing = tuple(m for m in safety_missing if m != reference.strftime("%Y%m"))
        calendar_ready = sources.get("calendar_status") == "ready"
        if not calendar_ready or len(safety) < conditions.safety_days:
            hd = sd = None
            daily = None
        pending_qty = decimal_or_none(pending.get(code, {}).get("입고예정수량", 0))
        included, handling_reason, excluded_reason = True, '', ''
        if sources.get('procurement_policy_version'):
            from app.services.order_procurement_policy import eligibility
            included, handling_reason, excluded_reason = eligibility(code, params, sources.get('handling'), stock, pending_qty)
        increasing = trend_adjustment > 0
        demand_ms += (time.perf_counter() - demand_started) * 1000
        unit_started = time.perf_counter()
        selected_history = history_groups.get((code, vendor_code), [])
        expanded = expanded_units.get((code, vendor_code), [])
        unit_period = sources.get('order_history_unit_period') or []
        recent_period = sources.get('order_history_unit_recent_period') or []
        if vendor_code and len(unit_period) == 2 and len(recent_period) == 2:
            unit, unit_reason, recent_order_count = _infer_unit_from_windows(
                selected_history, recent_start=recent_period[0], period=unit_period,
                recent_complete=bool(sources.get('order_history_recent_complete', sources.get('order_history_complete', False))),
                full_complete=bool(sources.get('order_history_complete', False)),
                complete_history=expanded,
            )
        elif vendor_code:
            observations = order_unit_observations(selected_history, complete_history=expanded)
            unit, unit_reason = infer_order_unit(observations)
            recent_order_count = len(observations)
        else:
            unit, unit_reason, recent_order_count = None, '대표매입처 사용자확인', 0
        if len(unit_period) != 2 and not sources.get('order_history_complete', False):
            unit, unit_reason = None, '발주이력 완전성 사용자확인'
        if unit is None and included and policy_book and '완전성' not in unit_reason:
            if expanded:
                unit, expanded_reason, recent_order_count = _infer_unit_from_windows(
                    expanded, recent_start=recent_period[0], period=unit_period,
                    recent_complete=True, full_complete=True)
                unit_reason = '다른 적용처 포함 / ' + expanded_reason
        unit_ms += (time.perf_counter() - unit_started) * 1000
        price_started = time.perf_counter()
        price = None
        price_source = "미확정"
        price_decision = "REVIEW"
        price_key = (code, str(params.get("cost_apply_cd") or "").strip())
        if params.get("cost_apply_cd") or params.get("cost_apply_nm"):
            contract_payload = sources.get("contracts", {})
            if contract_payload.get("meta", {}).get("full_source_limit_hit"):
                price_source = "미확정"
            else:
                price = contract_purchase_prices.get(price_key)
                if price is not None:
                    price_source, price_decision = "계약단가", "확정"
        if price is None and not sources.get("order_history_price_truncated", False):
            price = order_price_3m.get(price_key)
            if price is not None:
                price_source, price_decision = "최근3개월발주단가", "확정"
            else:
                price = order_price_1y.get(price_key)
                if price is not None:
                    price_source, price_decision = "최근1년발주단가", "확정"
        if price is None:
            price_source, price_decision = "미확정", "REVIEW"
        price_evidence = {}
        history_scope = sources.get('procurement_source_scope')
        history_loaded = history_scope is None or code in history_scope['history']
        if included and policy_book and history_loaded:
            from app.services.order_procurement_policy import select_price
            price, price_source, price_evidence = select_price(policy_book, code, vendor_code, price_key[1])
            price_decision = '확정' if price is not None else 'REVIEW'
        price_ms += (time.perf_counter() - price_started) * 1000
        quantity_started = time.perf_counter()
        default_unit_allowed = "완전성 사용자확인" not in unit_reason
        quantity = calculate_quantities(stock=stock, pending=pending_qty, safety_demand=sd,
                                       horizon_demand=hd, unit=unit, increasing=increasing,
                                       default_unit_allowed=default_unit_allowed, price=high_price_value(price, price_evidence))
        current_month_spike = bool(
            not closing_cycle_next_month_policy and forecast_ready
            and sources.get("normal_outbound_verified")
            and current_actual is not None and adjusted_plan is not None
            and stock is not None and pending_qty is not None
            and current_actual >= adjusted_plan * Decimal(3)
            and current_actual - adjusted_plan >= Decimal(10)
            and current_actual > quantity["가용예정재고"]
            and quantity["추천 발주수량"] == 0
        )
        quantity_ms += (time.perf_counter() - quantity_started) * 1000
        row = {**basic, **quantity, "회사": params["company_id"], "발주일자": effective_order_date,
               "입력 발주일자": input_order_date,
               "영업일 보정 여부": bool(sources.get("business_date_shifted", False)),
               "영업일 보정 일수": int(sources.get("business_date_shift_days") or 0),
               "발주처코드": vendor_code, "발주처": vendor_name, "대표매입처출처": supplier.get("recent_inbound_vendor_source"),
               "제품등록 발주처코드": master_code, "제품등록 발주처": master_name,
               "대표매입처코드": major_code, "대표매입처": major_name,
               "발주처 적용기준": params.get('actual_vendor_basis', '대표매입처'),
               "발주처 차이": bool(master_code and major_code and master_code != major_code),
               "재고수량": stock, "입고예정수량": pending_qty,
               "안전재고 기준수량": sd, "안전재고일수": conditions.safety_days,
               "적정재고일수": conditions.target_days, "결제일자": conditions.closing_day,
               "적용 horizon 영업일수": len(horizon), "horizon 예정수량": hd,
               "적용 필요 영업일수": len(horizon), "적용 필요예정수량": hd,
               "당월 정상출고수량": current_actual, "수요근거": basis,
               "월 기준 예상수량": adjusted_plan if basis in ("예측기반", "다음달 예측기반") else None,
               "다음달 예상수요월": next_month_key if needs_next else "",
               "다음달 예상수요수량": next_month_plan if needs_next else None,
               "다음달 예상 일수요": next_month_daily,
               "다음달 영업일수": next_month_business_days if needs_next else None,
               "결제일 다음달 수요정책": closing_cycle_next_month_policy,
               "다음달 예상수요 원천": (
                   "별도 월별 계획" if next_month_key in explicit_plans else
                   "완료월 예측 이월" if needs_next and next_month_key in plans else None
               ),
               "결제일 관계": closing_relation,
               "수요 authority 월": next_month_key if closing_cycle_next_month_policy else reference.strftime("%Y%m"),
               "예측 산출근거": forecast_basis,
               "해당 월 전체 영업일수": month_days if calendar_ready else None,
               "경과 영업일수": elapsed, "기준 1영업일 예상수량": daily,
               "horizon 필요예정수량": hd,
               "수요 사용자확인월": ",".join(sorted(set(missing + safety_missing))),
               "발주단위": unit,
               "추세": "증가" if increasing else "유지/감소/증가근거 부족", "최근 발주횟수": recent_order_count,
               "당월 출고 거래처수": sources.get('current_customer_counts', {}).get(code, 0) if 'current_customer_counts' in sources else None,
               "발주단위 근거": unit_reason,
               "조달주의": '' if unit is not None else unit_reason, "발주단가": price, "단가출처": price_source,
               "단가판정": price_decision,
               "재고적용처코드": params.get("stock_apply_cd", ""), "재고적용처": params.get("stock_apply_nm", ""),
               "단가적용처코드": params.get("cost_apply_cd", ""), "단가적용처": params.get("cost_apply_nm", ""),
               "발주담당자코드": order_staff_code, "발주담당자": order_staff_name,
               "제약담당자코드": pharma_staff_code, "제약담당자": pharma_staff_name,
               "매입거래처수": int(supplier.get("recent_inbound_vendor_count_90") or 0),
               "base_demand_qty": base_plan, "recent_3m_avg": recent_3m_avg,
               "previous_3m_avg": previous_3m_avg, "trend_rate": trend_rate,
               "trend_adjustment": trend_adjustment, "adjusted_demand_qty": adjusted_plan,
               "raw_order_qty": quantity.get("계산 발주수량"),
               "final_recommended_qty": quantity.get("추천 발주수량"),
               "fallback_reason": fallback_reason}
        row["추세판정"] = _trend_display_label(trend_adjustment, fallback_reason)
        row["최근3개월평균"] = recent_3m_avg
        row["이전3개월평균"] = previous_3m_avg
        row["추세증감률"] = trend_rate * 100 if trend_rate is not None else None
        row["수요조정률"] = trend_adjustment * 100
        actual = quantity["실제 발주수량"]
        small_unit_review = quantity["수량조정정책"] == "미확정 소량 발주 보류"
        sales = sources.get("paid_sales")
        if (sales is not None and included and forecast_ready and calendar_ready and actual is not None
                and not small_unit_review and not grade_missing and completed_months and cutoff):
            event = sales.get(code, {})
            zero = Decimal(0)
            paid = decimal_or_none(event.get("당월 유상수량", zero))
            paid_flag = decimal_or_none(event.get("당월 유상발생", zero))
            closed = decimal_or_none(event.get("완료일 유상수량", zero))
            if event.get("유상수량 결측건수", 0) != 0:
                paid = closed = None
                if not paid_flag:
                    paid_flag = None
            decision = short_term_decision(previous_paid=decimal_or_none(demand.get("전월 유상발생")),
                                         current_paid=paid_flag, comparable_qty=paid, complete_qty=closed,
                                         forecast=adjusted_plan, completed_days=complete_days,
                                         business_day=business_day, total_days=month_days)
            if decision.reason:
                note = decision.reason
                if decision.hold:
                    actual = zero
                elif decision.multiplier != 1:
                    adjustable = {current_month}
                    if needs_next and model_backed:
                        adjustable.add(next_month_key)
                    adjusted_months = adjustable.intersection(plans).difference(explicit_plans)
                    short_plans = {month: qty * decision.multiplier if month in adjusted_months else qty
                                   for month, qty in plans.items()}
                    short_sd, _ = demand_for_month_counts(safety_month_counts, month_day_counts, short_plans)
                    short_hd, _ = demand_for_month_counts(horizon_month_counts, month_day_counts, short_plans)
                    adjusted = calculate_quantities(stock=stock, pending=pending_qty, safety_demand=short_sd,
                                                    horizon_demand=short_hd, unit=unit, increasing=increasing,
                                                    default_unit_allowed=default_unit_allowed,
                                                    price=high_price_value(price, price_evidence))
                    actual = adjusted["실제 발주수량"]
                    row.update({"단기 안전재고": short_sd, "단기 목표재고": short_hd,
                                "단기수요 보정월": ", ".join(sorted(adjusted_months))})
                    note += f" (차이 {decision.rate:.1%}, 반영계수 {decision.weight})"
                    if next_month_key in adjusted_months:
                        note += " / 완료월 예측 이월 차월 보정"
                    elif next_month_key in explicit_plans:
                        note += " / 별도 차월 수요계획 유지"
                row.update({"단기수요 판단근거": note, "단기수요 배율": decision.multiplier,
                            "단기수요 초기수량": actual, "실제 발주수량": actual})
                row["조달주의"] = " / ".join(filter(None, (row["조달주의"], "단기수요 확인: " + note)))
        recommended = quantity["추천 발주수량"]
        row["추천대비수정수량"] = actual - recommended if actual is not None and recommended is not None else None
        row.update(amounts_for_row(actual, {**row, **price_evidence}) if actual is not None else amounts(Decimal(0), None))
        row["계산상태"] = "수요/재고 사용자확인" if actual is None or small_unit_review else (
            "발주해당" if actual > 0 else "실제수량 확인" if quantity["추천 발주수량"] > 0 else "발주 필요 없음")
        if grade_missing:
            row.update({'추세': '판정불가(승인등급 없음)', '추세판정': '판정불가(승인등급 없음)',
                        '수요조정률': None, 'trend_adjustment': None})
            if not history_loaded and unit is None:
                row['발주단위 근거'] = '발주단위 이력 조회 대상 아님'
                row['조달주의'] = '단위·가격 이력 조회 대상 아님' if price is None else row['발주단위 근거']
                row['최근 발주횟수'] = None
            if (sources.get('procurement_policy_version') and included and calendar_ready and sources.get('pending') is not None and
                    len(safety) >= conditions.safety_days):
                # 정식 계산과 같은 결제 주기의 기초예측만 사용한다. 당월 실적 대체나 추세 적용은 없다.
                row.update(missing_grade_review(
                    base_plan=decimal_or_none(demand.get('예상기준월수량')), basis=forecast_basis,
                    completed_months=completed_months, recent=recent_3m_avg, previous=previous_3m_avg,
                    available=quantity['가용예정재고'], plan_month=plan_month,
                    month_days=month_day_counts,
                    horizon_counts=horizon_month_counts, safety_counts=safety_month_counts, next_month=next_month_key))
            row['조달주의'] = ' / '.join(filter(None, (row['조달주의'], '승인 출고등급 확인 필요')))
        if small_unit_review:
            row["조달주의"] += " / 미확정 단위 소량 발주 보류·재고위험 사용자확인"
        row["발주사유/계산근거"] = _order_reason(row, len(horizon))
        if quantity['수량조정정책'] == '확정 이력단위' and quantity['최소수량 적용']:
            row['조달주의'] += ' / 최소 발주단위 1회분 적용/원 필요수량보다 큰 추천수량 확인'
        if stock is not None and sd is not None and stock < sd:
            covered = quantity["가용예정재고"] is not None and quantity["가용예정재고"] >= sd
            warning = ("실재고 안전기준 미달·입고 전 긴급재고 확인" if covered
                       else "실재고 안전기준 미달·긴급재고 확인")
            row['조달주의'] = ' / '.join(filter(None, (warning, row['조달주의'])))
        if pending_qty is not None and pending_qty > 0 and unit is None:
            row["조달주의"] += " / 입고예정 잔량은 발주단위 근거 아님"
        if current_month_spike:
            warning = (
                f"당월 출고 급증 사용자확인 (정상출고 {_display_quantity(current_actual)}, 월 예상 {_display_quantity(adjusted_plan)}); "
                "추천수량 자동 변경 없음"
            )
            row["조달주의"] += f" / {warning}" if row["조달주의"] else warning
            row["발주사유/계산근거"] += f" / {warning}"
        if not vendor_code:
            row["조달주의"] += " / 대표매입처 사용자확인"
        if params.get("stock_apply_nm") and not params.get("stock_apply_cd"):
            row["조달주의"] += " / 재고적용처별 현재고 authority 확인 필요"
        if sources.get('procurement_policy_version'):
            row.update({'발주대상': included, '대상선정근거': handling_reason, '제외사유': excluded_reason, **price_evidence})
            if price is not None and (price_evidence.get('단가금액계약') == '미확정' or price_evidence.get('과세구분') == '미확정'):
                row['단가판정'] = '단가확정·금액 세금근거 확인 필요'
            if not included:
                row['계산상태'] = '발주대상 제외'
                row['실제 발주수량'] = None
                row['추천대비수정수량'] = None
                row.update(amounts(Decimal(0), None))
        output.append(row)
    build_started = time.perf_counter()
    result = pd.DataFrame(output)
    timings['full_result_build'] = (time.perf_counter() - build_started) * 1000
    if not result.empty and result.duplicated(list(ROW_KEY)).any():
        raise ValueError("발주계산 결과 grain 충돌")
    filter_started = time.perf_counter()
    status_counts = (
        {str(key): int(value) for key, value in result["계산상태"].value_counts(dropna=False).items()}
        if not result.empty and "계산상태" in result else {}
    )
    spike_warning = result["조달주의"].fillna("").astype(str).str.contains(
        "당월 출고 급증 사용자확인", regex=False,
    ) if "조달주의" in result else pd.Series(False, index=result.index)
    receipt_risk = pd.Series(
        [stock is not None and not pd.isna(stock) and available is not None and not pd.isna(available)
         and safety is not None and not pd.isna(safety) and stock < safety <= available
         for stock, available, safety in zip(result.get("재고수량", ()), result.get("가용예정재고", ()),
                                              result.get("안전재고 기준수량", ()))],
        index=result.index, dtype=bool,
    )
    before_rows = len(result)
    filter_diagnostics = {
        "total_product_rows": before_rows,
        "demand_evidence_rows": int(result["적용 필요예정수량"].notna().sum()) if "적용 필요예정수량" in result else 0,
        "demand_evidence_definition": "full_horizon_demand_ready",
        "next_month_forecast_ready_rows": int(result["다음달 예상 일수요"].notna().sum()) if "다음달 예상 일수요" in result else 0,
        "at_or_below_safety_stock_rows": int(
            (
                pd.to_numeric(result["재고수량"], errors="coerce")
                <= pd.to_numeric(result["안전재고 기준수량"], errors="coerce")
            ).fillna(False).sum()
        ) if not result.empty and {"재고수량", "안전재고 기준수량"}.issubset(result.columns) else 0,
        "projected_at_or_below_safety_stock_rows": int(result["발주trigger"].eq(True).sum())
        if "발주trigger" in result else 0,
        "calculated_order_positive_rows": int((pd.to_numeric(result["계산 발주수량"], errors="coerce") > 0).sum()) if "계산 발주수량" in result else 0,
        "recommended_order_positive_rows": int((pd.to_numeric(result["추천 발주수량"], errors="coerce") > 0).sum()) if "추천 발주수량" in result else 0,
        "expected_inbound_positive_rows": int((pd.to_numeric(result["입고예정수량"], errors="coerce") > 0).sum()) if "입고예정수량" in result else 0,
        "calculation_status_counts": status_counts,
        "only_needed_before_rows": before_rows,
        "non_order_spike_confirmation_rows": int((
            result["계산상태"].ne("발주해당") & spike_warning
        ).sum()) if "계산상태" in result else 0,
    }
    if sources.get('procurement_policy_version') and params.get('query_mode') != '전체' and not result.empty:
        excluded = result.loc[~result['발주대상'], ['회사', '제품코드', '제품명', '규격', '제외사유']
                              if '규격' in result else ['회사', '제품코드', '제품명', '제외사유']]
        filter_diagnostics['warehouse_excluded_count'] = len(excluded)
        filter_diagnostics['warehouse_exclusion_reasons'] = excluded['제외사유'].value_counts().to_dict()
        if references is not None and not excluded.empty:
            references['excluded'] = excluded
        result = result.loc[result['발주대상']].copy()
    if not result.empty:
        positive = result["추천 발주수량"].gt(0).fillna(False)
        review = result["계산상태"].str.contains("확인", na=False)
        needs_check = (review | result["발주단가"].isna() | result["발주처코드"].eq("")
                       | (positive & (result["발주단위"].isna() | result["발주금액(부가세포함)"].isna()))
                       | spike_warning.reindex(result.index, fill_value=False)
                       | receipt_risk.reindex(result.index, fill_value=False))
        risk_reference = receipt_risk.reindex(result.index, fill_value=False) & ~positive
        filter_diagnostics.update(positive_count=int(positive.sum()),
                                  positive_review_count=int((positive & needs_check).sum()),
                                  positive_unit_missing=int((positive & result["발주단위"].isna()).sum()),
                                  positive_amount_missing=int((positive & result["발주금액(부가세포함)"].isna()).sum()),
                                  review_reference_count=int(((review & ~positive) | risk_reference).sum()))
        if params.get("only_needed"):
            actual_positive = result["실제 발주수량"].gt(0).fillna(False)
            separate = risk_reference & ~review & ~actual_positive
            if not hospital_parent and references is not None and separate.any():
                references['review'] = result.loc[separate].copy()
            result = result.loc[actual_positive | positive | review | (separate & hospital_parent)].copy()
            priority = actual_positive.loc[result.index].astype(int)*2 + positive.loc[result.index].astype(int)
            result = result.loc[priority.sort_values(ascending=False, kind="stable").index]
        elif params.get("query_mode") == "확인 필요":
            result = result.loc[needs_check].copy()
    timings['only_needed_filter'] = (time.perf_counter() - filter_started) * 1000
    filter_diagnostics["only_needed_after_rows"] = len(result)
    filter_diagnostics["excluded_by_only_needed_rows"] = before_rows - len(result) if params.get("only_needed") else 0
    filter_diagnostics["exclusion_reason_counts"] = {
        "needs_confirmation": int(status_counts.get("수요/재고 사용자확인", 0)),
        "no_order_required": int(status_counts.get("발주 필요 없음", 0)),
    }
    result.attrs["order_filter_diagnostics"] = filter_diagnostics
    if sources.get('procurement_policy_version'):
        result.attrs['procurement_policy_version'] = sources['procurement_policy_version']
    log.info(
        "[order_calculation.filter_diagnostics] company_id=%s query_mode=%s diagnostics=%s",
        params["company_id"], params.get("query_mode"), filter_diagnostics,
    )
    timings['unit_inference'] = unit_ms
    timings['product_demand_calculation'] = demand_ms
    timings['product_quantity_calculation'] = quantity_ms
    timings['product_price_mapping'] = price_ms
    timings['assembly_total'] = (time.perf_counter() - assembly_started) * 1000
    log.info('[order_calculation.perf] company_id=%s stages_ms=%s', params['company_id'], timings)
    return result.reset_index(drop=True)


def get_order_calculation_result(params=None, *, source_loader: Callable = load_sources, parent_references=None):
    started = time.perf_counter()
    request_started_at = datetime.now().isoformat(timespec="seconds")
    request_started_monotonic = time.monotonic()
    q = apply_application_defaults({"safety_days": 3, "target_days": 15, "closing_day": 25, **dict(params or {})})
    if q.get('actual_vendor_basis', '대표매입처') not in ('대표매입처', '제품등록 발주처'):
        raise ValueError('실제 발주처 적용기준을 확인하세요.')
    if q.pop("_ambiguous_staff_role", False):
        message = "담당자 역할을 지정해 주세요. 발주담당자 또는 제약담당자로 조회할 수 있습니다."
        return {
            "table": TABLE, "action": ACTION, "title": ACTION, "params": q,
            "data": message, "message": message, "records": [], "columns": [], "final": True,
            "meta": {"result_status": "input_required", "input_required": True,
                     "service_call_skipped": True, "source_call_count": 0,
                     "row_count": 0, "row_count_total": 0, "tableless_result": True},
        }
    mode = q.get("query_mode") or ("발주해당자료만" if q.get("only_needed") else "전체")
    if mode not in ("전체", "발주해당자료만", "확인 필요"):
        raise ValueError("발주 계산 조회구분을 확인하세요.")
    q["query_mode"] = mode
    q["only_needed"] = mode == "발주해당자료만"
    from app.services.business_calendar_service import kst_today
    q.setdefault("order_date", kst_today().isoformat())
    current = get_current_company_id()
    if current is None or (q.get("company_id") is not None and int(q["company_id"]) != int(current)):
        raise ValueError("현재 회사와 발주계산 회사가 일치하지 않습니다.")
    q["company_id"] = int(current)
    from app.services.order_vendor_recalculation import capture_query_scope, verify_query_scope, _owner
    bound_scope = capture_query_scope()
    bound_owner = _owner() if bound_scope is not None else None
    if bound_scope is not None and int(bound_scope['company_id']) != int(current):
        raise PermissionError('발주 조회 회사와 권한 범위가 다릅니다.')
    if source_loader is load_sources and not (
        q.get("_order_stock_scope_resolved")
        and q.get("_order_stock_scope_policy") == "saved"
    ):
        from app.services.order_stock_location_scope import prepare_order_stock_scope

        q, stock_error, _ = prepare_order_stock_scope(q, saved_only=True)
        if stock_error:
            message = "재고위치를 확인할 수 없습니다. 등록된 코드 또는 정확한 이름으로 다시 지정해 주세요."
            return {
                "table": TABLE, "action": ACTION, "title": ACTION, "params": q,
                "data": message, "message": message, "records": [], "columns": [], "final": True,
                "meta": {"result_status": "input_required", "input_required": True,
                         "stock_scope_reason": stock_error, "service_call_skipped": True,
                         "source_call_count": 0, "row_count": 0, "row_count_total": 0,
                         "tableless_result": True},
            }
    OrderConditions(date.fromisoformat(q["order_date"]), int(q["safety_days"]), int(q["target_days"]), int(q["closing_day"]))
    with read_only_request(timeout_seconds=120) as measurement:
        token = _source_measurement.set(measurement)
        try:
            source_query = {k: v for k, v in q.items() if k not in ("query_mode", "only_needed")}
            try:
                sources = source_loader(source_query)
            except Exception as exc:
                exc.source_call_count = len(measurement["queries"])
                log.error(
                    "[order_calculation.source_error] company_id=%s source_call_count=%s error_class=%s",
                    q["company_id"], exc.source_call_count, type(exc).__name__,
                )
                raise
            for field in ("cost_apply", "stock_apply"):
                if source_query.get(field + "_nm"):
                    q[field + "_nm"] = source_query[field + "_nm"]
        finally:
            _source_measurement.reset(token)
        snapshot = sources.get("snapshot", {})
        if snapshot.get("meta", {}).get("snapshot_status") != "ready":
            snapshot_meta = dict(snapshot.get("meta") or {})
            reason = str(snapshot_meta.get("snapshot_reason") or "")
            error_class = reason.split(":", 1)[1] if ":" in reason else reason or "SnapshotUnavailable"
            error_stage = (
                "snapshot_authority" if reason.startswith("snapshot_authority_unavailable")
                else "snapshot_master" if reason == "product_master_unavailable"
                else "snapshot_validation"
            )
            evidence = build_manual_validation_evidence(
                params=q, sources=sources, result_frame=pd.DataFrame(), measurement=measurement,
                elapsed_ms=(time.perf_counter() - started) * 1000,
                result_status=str(snapshot_meta.get("result_status") or "query_error"),
                error={
                    "error_stage": error_stage,
                    "exception_class": error_class,
                    "exception_message": str(snapshot.get("message") or ""),
                },
            )
            artifact_path = write_manual_validation_evidence(q, evidence)
            snapshot_meta.update({
                "source_call_count": len(measurement["queries"]),
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
                "manual_validation_evidence": evidence,
                "manual_validation_artifact_path": artifact_path,
            })
            log.info(
                "[order.calc.perf] company_id=%s scope=%s scope_value=%s scoped_products=%s result_rows=0 source_calls=%s elapsed_ms=%s canonical_sha256=%s status=%s",
                q["company_id"], evidence["scope"]["kind"], evidence["scope"]["value"],
                evidence["product_sets"]["scoped_product_codes"]["count"], len(measurement["queries"]),
                evidence["total_elapsed_ms"], evidence["canonical_result"]["sha256"], evidence["result_status"],
            )
            return {**snapshot, "action": ACTION, "title": ACTION, "table": TABLE, "meta": snapshot_meta}
        post_source_started = time.perf_counter()
        references = {} if parent_references is None else parent_references
        frame = assemble_result(q, sources, references=references, hospital_parent=parent_references is not None)
        order_filter_diagnostics = dict(frame.attrs.get("order_filter_diagnostics") or {})
    timings = sources.setdefault("performance_ms", {})
    primary = ["제품코드", "제품명", "규격", "제품등록 발주처코드", "제품등록 발주처",
               "대표매입처코드", "대표매입처", "발주처코드", "발주처", "발주처 차이", "출고빈도등급", "추세판정", "발주단위",
               "계산 발주수량", "추천 발주수량", "실제 발주수량", "입고예정수량", "재고수량",
               "당월 정상출고수량", "최근3개월평균", "이전3개월평균", "추세증감률", "수요조정률",
               "월 기준 예상수량", "가용예정재고", "안전재고 기준수량", "적용 필요예정수량",
               "발주단위 근거", "제약사", "발주담당자", "단가적용처", "재고적용처",
               "발주단가", "단가출처", "단가판정",
               "발주금액(부가세포함)", "계산상태", "조달주의", "발주사유/계산근거"]
    detail = ["기준 1영업일 예상수량", "당월 정상출고수량", "당월 출고 거래처수", "3개월출고수량",
              "3개월출고거래처수", "매입거래처수", "발주담당자코드", "발주담당자",
              "제약담당자코드", "제약담당자",
              "발주단위", "발주단위 근거", "단가출처",
              "단가적용처코드", "단가적용처", "재고적용처코드", "재고적용처", "계산상태", "조달주의",
              "품목기여등급", "품목손익등급", "출고빈도등급"]
    if frame.empty and not len(frame.columns):
        frame = pd.DataFrame(columns=primary)
    else:
        required = [column for column in primary if column != "규격"]
        missing_columns = [column for column in required if column not in frame]
        if missing_columns:
            raise ValueError(f"발주 계산 결과 필수 컬럼 누락: {', '.join(missing_columns)}")
        if "규격" not in frame:
            frame["규격"] = ""
    export_order = list(dict.fromkeys(primary + detail + list(frame.columns)))
    result_projection_started = time.perf_counter()
    frame = frame.loc[:, [c for c in export_order if c in frame]]
    frame.attrs['order_calculation_presentation'] = True
    timings["result_projection"] = (time.perf_counter() - result_projection_started) * 1000
    projection_started = time.perf_counter()
    display = frame.head(300).loc[:, primary].copy()
    timings['display_projection'] = (time.perf_counter() - projection_started) * 1000
    summary = f"결과: 발주 계산 {len(frame):,}건 | 화면 {len(display):,}건 | Excel/CSV 전체 {len(frame):,}건\n수량은 추천이며 ERP 등록되지 않습니다."
    if frame.empty and int(order_filter_diagnostics.get("only_needed_before_rows") or 0) > 0:
        exclusion = dict(order_filter_diagnostics.get("exclusion_reason_counts") or {})
        summary += (
            f"\n필터 전 {int(order_filter_diagnostics['only_needed_before_rows']):,}건: "
            f"확인 필요 {int(exclusion.get('needs_confirmation') or 0):,}건, "
            f"발주 필요 없음 {int(exclusion.get('no_order_required') or 0):,}건. "
            "'확인 필요' 조회로 자료 부족 품목을 확인하세요."
        )
    spike_count = int(order_filter_diagnostics.get("non_order_spike_confirmation_rows") or 0)
    if q.get("only_needed") and spike_count:
        summary += (
            f"\n발주대상 외 당월 출고 급증 확인 {spike_count:,}건은 이 조회에서 제외됐습니다. "
            "조회구분 '확인 필요'에서 확인하세요."
        )
    input_order_date = q["order_date"]
    effective_order_date = str(sources.get("effective_business_date") or input_order_date)
    reference = date.fromisoformat(effective_order_date)
    calendar_dates = sources.get("business_dates", [])
    calendar_ready = sources.get("calendar_status") == "ready"
    month_days = len({d for d in calendar_dates if (d.year, d.month) == (reference.year, reference.month)})
    conditions = OrderConditions(reference, int(q["safety_days"]), int(q["target_days"]), int(q["closing_day"]))
    needed_days = len(horizon_dates(conditions, calendar_dates))
    mode = q.get('query_mode') or ('발주해당자료만' if q.get('only_needed') else '전체')
    payment = (
        f"결제일 {conditions.closing_day}일"
        + (
            f"(적용 {conditions.effective_closing_day}일)"
            if conditions.closing_day != conditions.effective_closing_day else ""
        )
        if conditions.closing_day else "결제일 현금/당일결제"
    )
    query_summary = (f"입력 발주일 {input_order_date}"
                     + (f" | 유효 발주일 {effective_order_date}" if effective_order_date != input_order_date else "")
                     + f" | 조회구분 {mode}"
                     f" | 단가적용처코드 {q.get('cost_apply_cd') or ''}"
                     f" | 단가적용처명 {q.get('cost_apply_nm') or ''}"
                     f" | 재고적용처코드 {q.get('stock_apply_cd') or ''}"
                     f" | 재고적용처명 {q.get('stock_apply_nm') or ''}"
                     f" | 안전재고 {conditions.safety_days}일 | 적정재고 {conditions.target_days}일 | {payment}")
    location_params = {**q, **{k: v for k, v in (sources.get('source_params') or {}).items() if k.startswith('_order_stock') or k == 'stock_cd_list'}}
    from app.services.order_stock_location_scope import stock_display_conditions
    stock_display = stock_display_conditions(location_params)
    query_summary += ' | 재고위치 ' + stock_display['stock_location_details']
    product_selection_note = ""
    if q.get("exact_product_codes"):
        from app.services.exact_product_selection import selection_note
        candidate = sources.get("diagnostic_candidate_product_codes")
        product_selection_note = selection_note(q["exact_product_codes"], set(
            candidate if candidate is not None else _normalized_product_codes(sources.get("base"))))
        query_summary += ' | ' + product_selection_note
        if frame.empty:
            summary += '\n' + product_selection_note
    if stock_display['stock_location_codes']:
        frame.attrs['order_query_conditions'] = {
            '입력 발주일': input_order_date, '유효 발주일': effective_order_date,
            '재고위치코드': stock_display['stock_location_codes'], '재고위치': stock_display['stock_location_details'],
            '재고위치 조건 출처': stock_display['stock_location_source'],
            '실제 발주처 적용기준': q.get('actual_vendor_basis', '대표매입처'),
            '단가적용처코드': q.get('cost_apply_cd') or '', '재고적용처코드': q.get('stock_apply_cd') or '',
        }
    for field, label in (("physic_cd", "제품코드"),
                         ("physic_nm", "제품명"), ("order_vendor_nm", "발주처"),
                         ("order_staff_nm", "발주담당자"), ("pharma_staff_nm", "제약담당자"),
                         ("maker_cd", "제약사코드"), ("order_vendor_cd", "발주처코드"),
                         ("product_keyword", "제품 키워드"), ("insu_cd", "보험코드"),
                         ("maker_nm", "제약사"),
                         ("stock_cd", "재고위치코드"), ("stock_nm", "재고위치")):
        if q.get(field):
            query_summary += f" | {label} {q[field]}"
    closing_relation = closing_day_relation(conditions)
    next_cycle_policy = closing_relation in {"ON", "AFTER"}
    next_month = (reference.replace(day=1) + timedelta(days=32)).replace(day=1).strftime("%Y%m")
    calculation_basis = (
        f"계산기준: {payment} | {next_month} 예상수요 | "
        f"안전 {conditions.safety_days}영업일 | 목표 {conditions.target_days}영업일"
        if calendar_ready and next_cycle_policy else
        f"계산기준: {reference.month}월 영업일 {month_days}일 | 적용 필요 {needed_days}영업일"
        if calendar_ready else "계산기준: 공식 영업일 자료 확인 필요"
    )
    summary = calculation_basis + " | 입고예정 최근 4영업일\n\n" + summary
    meta = {**snapshot.get("meta", {}), "company_id": int(current), "result_status": "success", "row_count_total": len(frame),
            "erp_order_export_target": sources.get('erp_order_export_target'),
            "actual_vendor_basis": q.get('actual_vendor_basis', '대표매입처'),
            "procurement_policy_version": sources.get('procurement_policy_version'),
            "order_display_conditions": stock_display,
            "row_count": len(display), "full_source_row_count": len(frame), "download_row_count": len(frame),
            "source_call_count": len(measurement["queries"]), "source_queries": measurement["queries"],
            "performance_ms": dict(sources.get('performance_ms', {})),
            "source_grain": "+".join(ROW_KEY), "source_mode": "read_only_order_calculation",
            "expected_inbound_source": dict(sources.get("pending", pd.DataFrame()).attrs),
            "current_outbound_customer_authority": "Analytics R120 정상출고 상세/당월/제품별 distinct 거래처코드",
            "outbound_customer_3m_authority": "approved profile-exact Snapshot 2.1",
            "order_unit_authority": "R170/R180 최근1개월 확정 우선/근거부족 시 최근3개월 대표매입처/반복발주 v2",
            "order_history_period": sources.get('order_history_period'),
            "order_history_unit_period": sources.get('order_history_unit_period'),
            "order_history_unit_recent_period": sources.get('order_history_unit_recent_period'),
            "representative_vendor_period": sources.get('representative_vendor_period'),
            "representative_vendor_days": sources.get('representative_vendor_days'),
            "order_price_authority": "R170/R180 정상상태(1,2,3)/단가적용처+제품/최근3개월 후 최근1년/latest order grain",
            "order_demand_contract": "monthly_forecast_full_business_days_v1",
            "closing_day_demand_contract": "before_current_month_on_after_next_month_product_quantity_forecast_v2",
            "order_demand_trend_contract": "completed_recent3_vs_previous3_deadband10_half_cap30_before_stock_pending_unit_v1",
            "summary_md": summary, "llm_summary_md": summary + "\n계산/추천/실제수량은 독립입니다. 단가와 수요 확인 필요 상태를 정상값으로 해석하지 마세요. ERP 발주 확정 또는 회계 확정손익이 아닙니다.",
            "order_calculation_editable": True, "query_summary": query_summary,
            "product_selection_note": product_selection_note,
            "calculation_basis": calculation_basis + " | 입고예정 최근 4영업일",
            "order_header_metrics": {"needed_days": needed_days if calendar_ready else None,
                                     "query_mode": mode, "inbound_business_days": 4,
                                     "order_date": input_order_date, "safety_days": conditions.safety_days,
                                     "target_days": conditions.target_days, "closing_day": conditions.closing_day,
                                     "effective_closing_day": conditions.effective_closing_day,
                                     "effective_business_date": effective_order_date,
                                     "business_date_shifted": bool(sources.get("business_date_shifted", False)),
                                     "business_date_shift_days": int(sources.get("business_date_shift_days") or 0),
                                     "business_date_shift_policy": "next_official_business_day_on_or_after",
                                     "business_date_authority": sources.get("business_date_authority", "ssai_common_calendar"),
                                     "closing_relation": closing_relation,
                                     "demand_authority_month": next_month if next_cycle_policy else reference.strftime("%Y%m"),
                                     "maker_nm": q.get("maker_nm", "")},
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
            "elapsed_authority": "order_calculation_request_to_result_ready",
            "request_started_at": request_started_at,
            "request_started_monotonic": request_started_monotonic,
            "purchase_customer_3m_authority": "R110 정상입고 / 기준일 포함 최근 90일 / 제품별 DISTINCT 매입거래처코드",
            "order_staff_authority": "제품등록 R040 Orven_Cd -> R030 Sales_Man -> R060 사용자명",
            "pharma_staff_authority": "제품마스터 제약사코드(R040 Rd04_Ven_Cd) -> R030 Sales_Man -> R060 사용자명",
            "order_staff_resolution": {
                "missing_order_vendor": int(frame.get("발주처코드", pd.Series(dtype="object")).fillna("").astype(str).str.strip().eq("").sum()),
                "missing_sales_man": int((frame.get("발주처코드", pd.Series(dtype="object")).fillna("").astype(str).str.strip().ne("") & frame.get("발주담당자코드", pd.Series(dtype="object")).fillna("").astype(str).str.strip().eq("")).sum()),
                "unmatched_user": int((frame.get("발주담당자코드", pd.Series(dtype="object")).fillna("").astype(str).str.strip().ne("") & frame.get("발주담당자", pd.Series(dtype="object")).fillna("").astype(str).str.strip().eq("")).sum()),
            },
             "order_filter_diagnostics": order_filter_diagnostics,
             "actual_quantity_total": str(frame["실제 발주수량"].sum()),
             "settlement_rounding_status": "정산 반올림 미적용(원 계산 보존)", "full_source_ready": True}
    timings["post_source_result_ready"] = (time.perf_counter() - post_source_started) * 1000
    timings["post_source_total"] = (time.perf_counter() - post_source_started) * 1000
    evidence = build_manual_validation_evidence(
        params=q, sources=sources, result_frame=frame, measurement=measurement,
        elapsed_ms=(time.perf_counter() - started) * 1000, result_status="success",
    )
    evidence["stages"]["final_assembly"] = {
        "label": _EVIDENCE_STAGE_LABELS["final_assembly"],
        "elapsed_ms": round(float(sources.get("performance_ms", {}).get("assembly_total", 0)), 3),
        "rows": len(frame), "source_call_count": 0,
    }
    evidence["stages"]["result_projection"] = {
        "label": "result_projection",
        "elapsed_ms": round(float(timings.get("result_projection", 0)), 3),
        "rows": len(frame), "source_call_count": 0,
    }
    evidence["stages"]["display_projection"] = {
        "label": "display_projection",
        "elapsed_ms": round(float(timings.get("display_projection", 0)), 3),
        "rows": len(display), "source_call_count": 0,
    }
    evidence["stages"]["post_source_assembly"] = {
        "label": "post_source_assembly",
        "elapsed_ms": round(float(timings.get("post_source_total", 0)), 3),
        "rows": len(frame), "source_call_count": 0,
    }
    perf_summary = order_calculation_performance_summary(timings)
    artifact_path = write_manual_validation_evidence(q, evidence)
    # The complete diagnostic stays in its audit file, not in every chat/context copy.
    meta["manual_validation_evidence"] = {
        **evidence,
        "product_sets": {k: {n: v for n, v in info.items() if n != 'codes'}
                         for k, info in evidence["product_sets"].items()},
        "canonical_result": {k: v for k, v in evidence["canonical_result"].items() if k != 'rows'},
    }
    meta["manual_validation_artifact_path"] = artifact_path
    log.info("[order_calculation.query] company_id=%s rows=%s snapshot=%s source_call_count=%s elapsed_ms=%s",
              current, len(frame), meta.get("snapshot_manifest_id"), meta["source_call_count"],
              round((time.perf_counter() - started) * 1000, 1))
    log.info(
        "[order.calc.perf] company_id=%s scope=%s scope_value=%s scoped_products=%s result_rows=%s source_calls=%s "
        "snapshot_ms=%s representative_vendor_ms=%s forecast_stock_ms=%s current_customer_ms=%s history_ms=%s "
        "pending_ms=%s r230_ms=%s contract_ms=%s post_source_assembly_ms=%s total_ms=%s canonical_sha256=%s status=success",
        current, evidence["scope"]["kind"], evidence["scope"]["value"],
        evidence["product_sets"]["scoped_product_codes"]["count"], len(frame), meta["source_call_count"],
        perf_summary["snapshot_ms"], perf_summary["representative_vendor_ms"], perf_summary["forecast_stock_ms"],
        perf_summary["current_customer_ms"], perf_summary["history_ms"], perf_summary["pending_ms"],
        perf_summary["r230_ms"], perf_summary["contract_ms"], perf_summary["post_source_assembly_ms"],
        evidence["total_elapsed_ms"], evidence["canonical_result"]["sha256"],
    )
    payload = {"table": TABLE, "action": ACTION, "title": ACTION, "params": q, "df": frame,
            "df_display": display, "records": display.to_dict("records"), "columns": list(display),
            "data": summary, "message": summary, "meta": meta, "final": True}
    from app.services.snapshot_product_information_service import project_product_information_payload_for_viewer
    viewer_projection_started = time.perf_counter()
    projected_payload = project_product_information_payload_for_viewer(payload)
    if bound_scope is not None:
        verify_query_scope(bound_scope)
        if bound_owner != _owner():
            raise PermissionError('조회 중 사용자 또는 대화방이 변경되었습니다.')
        projected_payload['meta']['order_query_scope'] = dict(bound_scope)
        projected_payload['meta']['source_room_id'] = bound_owner[2]
    timings["viewer_projection"] = (time.perf_counter() - viewer_projection_started) * 1000
    meta["performance_ms"] = dict(timings)
    from app.services.order_vendor_recalculation import remember
    if parent_references is None:
        remember(projected_payload, sources, references=references)
    return projected_payload


def get_order_calculation_export_df(params=None):
    """Never regenerate an ordering calculation to prepare a download."""
    import streamlit as st
    query = dict(params or {})
    key = str(query.get("table_key") or query.get("download_table_key") or "")
    frame = st.session_state.get("sims_export_tables", {}).get(key)
    company = get_current_company_id()
    if not key or not isinstance(frame, pd.DataFrame) or company is None:
        raise ValueError("발주 계산 전체 원본이 없습니다. 새 조회를 제출하세요.")
    if "회사" not in frame or not frame["회사"].eq(company).all():
        raise ValueError("발주 계산 다운로드 회사가 일치하지 않습니다.")
    return frame.copy()
