"""Read-only product statistics backed by the approved Snapshot v2.1 projection."""

from __future__ import annotations

from datetime import datetime
import logging
import time
from typing import Any, Callable, Mapping, Optional
from zoneinfo import ZoneInfo

import pandas as pd

from app.db.mssql_client import get_current_company_id
from app.services.product_master_filter_contract import (
    normalize_product_master_filters, append_product_master_filter_clauses,
    build_product_master_enrichment_sql,
)
from app.services.dashboard_inventory_frequency_snapshot import dashboard_profile_fingerprint
from app.services.dashboard_inventory_frequency_snapshot_service import (
    read_approved_frequency_projection,
    resolve_dashboard_profile_stock_scope,
)


ACTION = "제품정보 조회"
log = logging.getLogger("ssai")
TABLE = "snapshot.frequency_product"
_GRADES = frozenset(("A", "B", "C", "D", "E", "F", "X", "unavailable"))
_LIFECYCLE = frozenset(("new_product", "established_product", "unknown_lifecycle"))
STATUS_LABELS = {
    "new_product": "신규품목", "established_product": "기존품목",
    "unknown_lifecycle": "최초 입고정보 없음", "ready": "정상",
    "invalid_lifecycle": "최초 입고정보 확인 필요",
    "stale": "오래된 자료", "unavailable": "자료 부족",
    "no_normal_outbound": "최근 3개월 정상 출고 없음",
    "product_not_in_projection": "승인자료에 제품 없음",
    "excluded_adjustment_only": "금융조정 품목(등급 제외)",
}


def load_product_information_master(params: Mapping[str, Any]) -> pd.DataFrame:
    """One bound, read-only R040 enrichment query using the shared filter contract."""
    from app.db.mssql_client import get_conn

    joins, expressions = build_product_master_enrichment_sql(
        product_alias="P", include_audit_price=False, include_vendor_managers=True,
    )
    clauses: list[str] = []
    values: list[Any] = []
    append_product_master_filter_clauses(clauses, values, params, expressions=expressions)
    from app.services.exact_product_selection import master_filter
    master_filter(params, clauses, values)
    unlabeled_name = _clean(params.get("_product_information_unlabeled_name"))
    if unlabeled_name:
        clauses.append(
            "(P.Rd04_Physic_Nm LIKE ? OR PV.Rd03_Ven_Nm LIKE ? "
            "OR LTRIM(RTRIM(P.Rd04_Physic_Cd)) = ?)"
        )
        values.extend((f"%{unlabeled_name}%", f"%{unlabeled_name}%", unlabeled_name))
    elif params.get("physic_nm"):
        clauses.append("P.Rd04_Physic_Nm LIKE ?")
        values.append(f"%{params['physic_nm']}%")
    sql = f"""
SELECT LTRIM(RTRIM(P.Rd04_Physic_Cd)) AS [제품코드],
       P.Rd04_Physic_Nm AS [제품명], PV.Rd03_Ven_Nm AS [제약사],
       LTRIM(RTRIM(ISNULL({expressions['maker_manager_nm']}, ''))) AS [제약사 담당자],
       LTRIM(RTRIM(ISNULL({expressions['order_vendor_manager_nm']}, ''))) AS [발주처 담당자],
       P.Rd04_Standard AS [규격], P.Rd04_Insu_Cd AS [보험코드],
       PSTD.Rd046_Standard_Cd AS [표준코드],
       PSTD.Rd046_Main_Standard_Cd AS [대표코드],
       PG.Rd01_Hnm AS [제품그룹명], PD.Rd01_Hnm AS [구분명],
       PC.Rd01_Hnm AS [제품분류명]
FROM dbo.Rddbc040 AS P WITH (NOLOCK)
{joins}
WHERE {' AND '.join(clauses) if clauses else '1 = 1'}
"""
    with get_conn() as conn:
        driver = conn.connection.driver_connection
        previous_timeout = driver.timeout
        driver.timeout = 30
        try:
            return pd.read_sql(sql, con=conn, params=tuple(values))
        finally:
            driver.timeout = previous_timeout

_COLUMN_LABELS = {
    "product_code": "제품코드",
    "frequency_grade": "출고빈도등급",
    "profit_grade": "품목손익등급",
    "contribution_grade": "품목기여등급",
    "lifecycle_status": "제품수명주기",
    "first_normal_inbound_month": "최초정상입고월",
    "row_status": "출고자료상태",
    "occurrence_count_3m": "3개월출고발생수",
    "outbound_day_count_3m": "3개월출고일수",
    "outbound_customer_count_3m": "3개월출고거래처수",
    "outbound_qty_3m": "3개월출고수량",
    "outbound_paid_qty_3m": "3개월유상출고수량",
    "return_event_count_3m": "3개월반품건수",
    "return_qty_3m": "3개월반품수량",
    "return_supply_amount_3m": "3개월반품공급가액",
    "avg_purchase_unit_cost": "평균매입단가",
    "purchase_price_basis_month": "매입단가기준월",
    "purchase_price_status": "매입단가상태",
    "avg_sales_unit_price": "평균매출단가",
    "sales_price_basis_month": "매출단가기준월",
    "sales_price_status": "매출단가상태",
    "estimated_unit_profit": "추정단위손익",
    "estimated_profit_rate": "추정손익률",
    "estimated_contribution_amount": "추정기여금액",
    "profitability_status": "수익성상태",
}

SENSITIVE_PRODUCT_INFORMATION_COLUMNS = (
    "추정단위손익",
    "추정손익률",
    "추정기여금액",
)


def _current_viewer() -> Any:
    try:
        from app.ui.ssai_login import get_current_user

        return get_current_user()
    except Exception:
        return None


def product_information_cost_visible(viewer_user: Any = None) -> bool:
    from app.services.ssai_permission_policy import is_management_company_user

    return is_management_company_user(_current_viewer() if viewer_user is None else viewer_user)


def _drop_sensitive_product_information_columns(frame: pd.DataFrame) -> pd.DataFrame:
    return frame.drop(
        columns=[column for column in SENSITIVE_PRODUCT_INFORMATION_COLUMNS if column in frame.columns],
        errors="ignore",
    )


def project_product_information_frame_for_viewer(
    frame: pd.DataFrame,
    *,
    viewer_user: Any = None,
) -> pd.DataFrame:
    """Re-authorize a product-information frame at a user-facing boundary."""
    if not isinstance(frame, pd.DataFrame):
        return frame
    if product_information_cost_visible(viewer_user):
        return frame
    return _drop_sensitive_product_information_columns(frame.copy())


def project_product_information_payload_for_viewer(
    payload: Mapping[str, Any],
    *,
    viewer_user: Any = None,
) -> dict[str, Any]:
    """Apply the product-information user projection to every user-facing payload form."""
    projected = dict(payload)
    visible = product_information_cost_visible(viewer_user)
    if visible:
        return projected

    for key in ("df", "df_display", "data"):
        value = projected.get(key)
        if isinstance(value, pd.DataFrame):
            projected[key] = project_product_information_frame_for_viewer(
                value,
                viewer_user=viewer_user,
            )

    columns = projected.get("columns")
    if isinstance(columns, (list, tuple)):
        projected["columns"] = [
            column for column in columns if str(column) not in SENSITIVE_PRODUCT_INFORMATION_COLUMNS
        ]
    records = projected.get("records")
    if isinstance(records, list):
        projected["records"] = [
            {
                key: value
                for key, value in record.items()
                if str(key) not in SENSITIVE_PRODUCT_INFORMATION_COLUMNS
            }
            for record in records
            if isinstance(record, dict)
        ]

    meta = dict(projected.get("meta") or {})
    meta["sensitive_cost_metrics_visible"] = False
    for key in ("columns", "download_columns"):
        values = meta.get(key)
        if isinstance(values, (list, tuple)):
            meta[key] = [
                column for column in values if str(column) not in SENSITIVE_PRODUCT_INFORMATION_COLUMNS
            ]
    summary = str(meta.get("llm_summary_md") or "")
    if summary:
        safe_lines = [
            line for line in summary.splitlines()
            if not any(column in line for column in SENSITIVE_PRODUCT_INFORMATION_COLUMNS)
        ]
        meta["llm_summary_md"] = "\n".join(safe_lines)
    projected["meta"] = meta
    return projected


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _resolve_unlabeled_product_information_authority(
    master: pd.DataFrame,
    token: str,
) -> tuple[str, dict[str, int]]:
    """Classify one-query authority matches by their resulting product sets."""
    product_codes = master.get("제품코드", pd.Series(dtype="object")).fillna("").astype(str).str.strip()
    masks = {
        "제품코드": product_codes.eq(token),
        "제품명": master.get("제품명", pd.Series(dtype="object")).fillna("").astype(str).str.contains(
            token, regex=False
        ),
        "제약사": master.get("제약사", pd.Series(dtype="object")).fillna("").astype(str).str.contains(
            token, regex=False
        ),
    }
    matches = {
        label: frozenset(product_codes.loc[mask].loc[lambda values: values.ne("")])
        for label, mask in masks.items()
        if bool(mask.any())
    }
    counts = {label: len(codes) for label, codes in matches.items()}
    if not matches:
        return "no_match", counts
    if len(matches) == 1:
        return "single", counts

    sets = list(matches.values())
    code_set = matches.get("제품코드")
    if code_set is not None and any(codes != code_set for label, codes in matches.items() if label != "제품코드"):
        return "ambiguous", counts
    compatible = all(left <= right or right <= left for left in sets for right in sets)
    return ("compatible" if compatible else "ambiguous"), counts


def normalize_product_information_params(params: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    out = dict(params or {})
    out.update(normalize_product_master_filters(out))
    out["physic_nm"] = _clean(out.get("physic_nm"))
    out["physic_cd"] = _clean(out.get("physic_cd"))
    out["_product_information_unlabeled_name"] = _clean(
        (params or {}).get("_product_information_unlabeled_name")
    )
    for key in ("frequency_grade", "profit_grade", "contribution_grade"):
        value = _clean(out.get(key))
        out[key] = value if value in _GRADES else ""
    lifecycle = _clean(out.get("lifecycle_status"))
    out["lifecycle_status"] = lifecycle if lifecycle in _LIFECYCLE else ""
    try:
        out["top"] = min(2000, max(1, int(out.get("top") or 500)))
    except (TypeError, ValueError):
        out["top"] = 500
    return out


def _evaluation_month(params: Mapping[str, Any]) -> str:
    value = "".join(ch for ch in _clean(params.get("evaluation_month")) if ch.isdigit())[:6]
    return value if len(value) == 6 else datetime.now(ZoneInfo("Asia/Seoul")).strftime("%Y%m")


def _company_id(params: Mapping[str, Any]) -> int | None:
    current = get_current_company_id()
    requested = _clean(params.get("company_id"))
    try:
        requested_id = int(requested) if requested else None
    except (TypeError, ValueError):
        return None
    if current is not None and requested_id is not None and int(current) != requested_id:
        return None
    return int(current) if current is not None else requested_id


def _empty_or_error_payload(
    *, params: Mapping[str, Any], status: str, reason: str, message: str,
    snapshot_read_call_count: int = 1,
    source_call_count: int = 0,
) -> dict[str, Any]:
    return {
        "table": TABLE,
        "title": ACTION,
        "action": ACTION,
        "params": dict(params),
        "data": message,
        "message": message,
        "final": True,
        "meta": {
            "row_count": 0,
            "row_count_total": 0,
            "result_status": status,
            "snapshot_status": status,
            "snapshot_reason": reason,
            "source_call_count": source_call_count,
            "snapshot_read_call_count": snapshot_read_call_count,
            "source_grain": "product",
        },
    }


def _get_snapshot_product_information_result(
    params: Optional[Mapping[str, Any]] = None,
    *,
    profile_resolver: Callable[..., Any] = resolve_dashboard_profile_stock_scope,
    projection_reader: Callable[..., Any] = read_approved_frequency_projection,
    master_loader: Callable[..., pd.DataFrame] = load_product_information_master,
    viewer_user: Any = None,
    apply_viewer_projection: bool = True,
    materialize_presentation: bool = True,
) -> dict[str, Any]:
    performance_ms: dict[str, float] = {}
    qparams = normalize_product_information_params(params)
    company_id = _company_id(qparams)
    if company_id is None:
        return _empty_or_error_payload(
            params=qparams,
            status="query_error",
            reason="company_context_missing_or_mismatch",
            message="회사 범위를 확인할 수 없어 제품정보를 조회하지 않았습니다.",
            snapshot_read_call_count=0,
        )
    unsupported = list(qparams.get("_product_information_unsupported_conditions") or ())
    for key, label in (
        ("add_nm", "등록자"), ("mod_nm", "수정자"),
        ("product_add_user_nm", "등록자"), ("product_mod_user_nm", "수정자"),
        ("product_add_date_from", "등록일"), ("product_add_date_to", "등록일"),
        ("product_mod_date_from", "수정일"), ("product_mod_date_to", "수정일"),
        ("product_unit_price", "제품단가"),
        ("product_final_price_date", "최종약가일"),
        ("date_from", "조회기간 시작"), ("date_to", "조회기간 종료"),
        ("month_from", "조회기간 시작"), ("month_to", "조회기간 종료"),
    ):
        value = _clean(qparams.get(key))
        if value:
            condition = f"{label} {value}"
            if condition not in unsupported:
                unsupported.append(condition)
    if unsupported:
        payload = _empty_or_error_payload(
            params=qparams,
            status="input_required",
            reason="unsupported_product_information_conditions",
            message=(
                f"제품정보 조회는 다음 조건을 지원하지 않습니다: {', '.join(unsupported)}. "
                "해당 조건을 제외하고 다시 질문해 주세요."
            ),
            snapshot_read_call_count=0,
            source_call_count=0,
        )
        payload["meta"]["unsupported_conditions"] = unsupported
        return payload
    if qparams.get("_product_manager_condition_invalid"):
        return _empty_or_error_payload(
            params=qparams,
            status="input_required",
            reason="product_manager_name_missing",
            message="담당자 이름을 입력해 주세요.",
            snapshot_read_call_count=0,
        )
    evaluation_month = _evaluation_month(qparams)
    from app.services.exact_product_selection import requested_codes, selection_note
    requested = requested_codes(qparams)
    snapshot_started = time.perf_counter()
    try:
        scope = profile_resolver(company_id=company_id)
        projection = projection_reader(
            company_id=company_id,
            evaluation_month=evaluation_month,
            stock_codes=list(scope.stock_codes),
            product_group_codes=list(scope.product_group_codes),
            product_di_codes=list(scope.product_di_codes),
            product_class_codes=list(scope.product_class_codes),
            stock_mode=scope.stock_mode,
            product_codes=list(requested) or ([qparams["physic_cd"]] if qparams["physic_cd"] else None),
            frequency_grade=qparams["frequency_grade"],
        )
    except Exception as exc:
        return _empty_or_error_payload(
            params=qparams,
            status="query_error",
            reason=f"snapshot_authority_unavailable:{type(exc).__name__}",
            message="승인된 제품정보 Snapshot을 확인하지 못했습니다.",
        )
    performance_ms["snapshot_load"] = (time.perf_counter() - snapshot_started) * 1000
    if projection.status != "ready":
        return _empty_or_error_payload(
            params=qparams,
            status="query_error",
            reason=_clean(projection.reason) or _clean(projection.status),
            message="현재 저장조건과 일치하는 승인된 제품정보 Snapshot이 없습니다.",
        )

    snapshot_meta = {
        "snapshot_manifest_id": projection.manifest_id,
        "snapshot_generation_no": projection.generation_no,
        "snapshot_contract_version": projection.contract_version,
        "profile_fingerprint": dashboard_profile_fingerprint(
            stock_codes=scope.stock_codes, product_group_codes=scope.product_group_codes,
            product_di_codes=scope.product_di_codes, product_class_codes=scope.product_class_codes,
            stock_mode=scope.stock_mode,
        ),
    }
    materialize_started = time.perf_counter()
    snapshot_columns = [column for column in _COLUMN_LABELS if projection.rows and column in projection.rows[0]]
    frame = pd.DataFrame.from_records(projection.rows, columns=snapshot_columns)
    performance_ms["snapshot_projection"] = (time.perf_counter() - materialize_started) * 1000
    master_read = not frame.empty or bool(requested)
    master_started = time.perf_counter()
    try:
        master = master_loader(qparams) if master_read else pd.DataFrame()
    except Exception:
        return _empty_or_error_payload(
            params=qparams, status="query_error", reason="product_master_unavailable",
            message="제품 기본정보를 확인하지 못했습니다.",
            source_call_count=1,
        )
    performance_ms["erp_master"] = (time.perf_counter() - master_started) * 1000
    unlabeled_name = qparams.get("_product_information_unlabeled_name", "")
    if unlabeled_name and not master.empty:
        token = str(unlabeled_name).strip()
        authority_status, authority_counts = _resolve_unlabeled_product_information_authority(master, token)
        log.info(
            "[product_information.authority] company_id=%s token_len=%s status=%s match_counts=%s",
            company_id, len(token), authority_status, authority_counts,
        )
        if authority_status == "ambiguous":
            return _empty_or_error_payload(
                params=qparams,
                status="candidate_required",
                reason="ambiguous_product_information_authority",
                message=(
                    f"'{token}'이(가) 여러 제품정보 조건에 해당합니다. "
                    "제품명, 제품코드 또는 제약사를 붙여 다시 조회해 주세요."
                ),
                source_call_count=1,
            )
    finalize_started = time.perf_counter()
    if not frame.empty:
        snapshot_filter_applied = False
        for key in ("profit_grade", "contribution_grade", "lifecycle_status"):
            if qparams[key] and key in frame.columns:
                frame = frame.loc[frame[key].fillna("").astype(str).eq(qparams[key])]
                snapshot_filter_applied = True
        if snapshot_filter_applied:
            frame = frame.reset_index(drop=True)
        frame.rename(columns=_COLUMN_LABELS, inplace=True)
        frame = frame.merge(master, on="제품코드", how="inner", validate="one_to_one")
        leading = [key for key in ("제품코드", "제품명", "제약사", "규격") if key in frame]
        basic = [key for key in master.columns if key not in leading]
        frame = frame.loc[:, leading + [key for key in frame if key not in leading + basic] + basic]
        managers = ["제약사 담당자", "발주처 담당자"]
        if "품목기여등급" in frame:
            for key in managers:
                if key not in frame:
                    frame[key] = ""
            columns = [key for key in frame if key not in managers]
            position = columns.index("품목기여등급")
            frame = frame.loc[:, columns[:position + 1] + managers + columns[position + 1:]]
        for column in ("제품수명주기", "출고자료상태", "매입단가상태", "매출단가상태", "수익성상태",
                       "출고빈도등급", "품목손익등급", "품목기여등급"):
            if column in frame:
                frame[column] = frame[column].replace(STATUS_LABELS)
        for column in ("최초정상입고월", "매입단가기준월", "매출단가기준월"):
            if column in frame:
                frame[column] = frame[column].map(lambda value: "" if pd.isna(value) else str(value))
        frame.insert(0, "조회순번", range(1, len(frame) + 1))
    performance_ms["merge_finalize"] = (time.perf_counter() - finalize_started) * 1000

    filters = []
    for key, label in (
        ("physic_cd", "제품코드"),
        ("physic_nm", "제품명"), ("product_keyword", "키워드"),
        ("insu_cd", "보험코드"), ("maker_cd", "제약사코드"), ("maker_nm", "제약사"), ("order_nm", "발주처"), ("barcode", "바코드"),
        ("maker_manager_nm", "제약사 담당자"),
        ("order_vendor_manager_nm", "발주처 담당자"),
        ("product_group_nm", "제품그룹"), ("product_di_nm", "구분"),
        ("product_class_nm", "제품분류"),
        ("frequency_grade", "출고빈도"),
        ("profit_grade", "품목손익등급"),
        ("contribution_grade", "품목기여등급"),
        ("lifecycle_status", "제품수명주기"),
    ):
        if qparams[key]:
            filters.append(f"{label} {STATUS_LABELS.get(qparams[key], qparams[key])}")
    condition = " / ".join(filters) if filters else "전체"
    if requested:
        note = selection_note(requested, set(master.get("제품코드", ())))
        condition = (" / ".join(filters) + " / " if filters else "") + note
    if frame.empty:
        payload = _empty_or_error_payload(
            params=qparams,
            status="no_data",
            reason="",
            message=f"해당 조건의 제품정보가 없습니다.\n\n조회조건: {condition}",
            source_call_count=1 if master_read else 0,
        )
        payload["meta"]["snapshot_status"] = "ready"
        payload["meta"].update(
            {"manifest_id": projection.manifest_id, "generation_no": projection.generation_no, **snapshot_meta}
        )
        return payload

    presentation_started = time.perf_counter()
    display = frame.head(qparams["top"]).copy() if materialize_presentation else frame.iloc[:0]
    summary = f"조회조건: {condition}\n\n결과: {len(frame):,}건"
    grade_lines = []
    if materialize_presentation:
        for column in ("출고빈도등급", "품목손익등급", "품목기여등급", "제품수명주기"):
            if column in frame:
                counts = frame[column].fillna("자료 부족").value_counts().to_dict()
                grade_lines.append(f"{column}: " + ", ".join(f"{key} {value}개" for key, value in counts.items()))
        llm_summary = summary + "\n\n" + "\n".join(grade_lines) + (
            "\n출고빈도/품목손익/품목기여 등급은 서로 독립입니다. F는 신규품목, X는 최근 정상출고 없음입니다."
            " 자료 부족을 E/X 또는 손실로 해석하지 마세요. 추정손익률 원자료는 비율(0.1=10%)입니다."
            " 추정단위손익/추정기여금액은 관리용 추정치이며 회계 확정손익이 아닙니다."
            " 전체 등급 분포는 위 집계를 근거로 하고 일부 표 샘플을 전체로 일반화하지 마세요."
        )
        records = display.to_dict(orient="records")
    else:
        llm_summary = summary
        records = []
    performance_ms["presentation"] = (time.perf_counter() - presentation_started) * 1000
    payload = {
        "table": TABLE,
        "title": ACTION,
        "action": ACTION,
        "params": {**qparams, "company_id": company_id, "evaluation_month": evaluation_month},
        "df": frame,
        "df_display": display,
        "records": records,
        "columns": list(frame.columns),
        "data": summary,
        "message": summary,
        "final": True,
        "meta": {
            "row_count": len(display),
            "row_count_total": len(frame),
            "full_source_row_count": len(frame),
            "download_row_count": len(frame),
            "result_status": "success",
            "query_summary": condition,
            "condition": condition,
            "summary_md": summary,
            "llm_summary_md": llm_summary,
            "source_table": TABLE,
            "source_mode": "approved_snapshot_projection",
            "source_grain": "product",
            "source_call_count": 1,
            "snapshot_read_call_count": 1,
            "snapshot_status": "ready",
            "snapshot_reason": "",
            "snapshot_checksum": projection.checksum,
            "presentation_materialized": materialize_presentation,
            "performance_ms": performance_ms,
            **snapshot_meta,
            "semantic_styled_max_rows": 300,
        },
    }
    return (
        project_product_information_payload_for_viewer(payload, viewer_user=viewer_user)
        if apply_viewer_projection
        else payload
    )


def get_snapshot_product_information_result(
    params: Optional[Mapping[str, Any]] = None,
    *,
    profile_resolver: Callable[..., Any] = resolve_dashboard_profile_stock_scope,
    projection_reader: Callable[..., Any] = read_approved_frequency_projection,
    master_loader: Callable[..., pd.DataFrame] = load_product_information_master,
    viewer_user: Any = None,
    apply_viewer_projection: bool = True,
    materialize_presentation: bool = True,
) -> dict[str, Any]:
    """Emit one safe provenance/performance record for each query execution."""
    started = time.perf_counter()
    payload = _get_snapshot_product_information_result(
        params, profile_resolver=profile_resolver,
        projection_reader=projection_reader, master_loader=master_loader,
        viewer_user=viewer_user,
        apply_viewer_projection=apply_viewer_projection,
        materialize_presentation=materialize_presentation,
    )
    meta = payload.get("meta") or {}
    performance_ms = dict(meta.get("performance_ms") or {})
    performance_ms["total"] = (time.perf_counter() - started) * 1000
    meta["performance_ms"] = performance_ms
    query = payload.get("params") or {}
    filters = {key: str(query[key])[:120] for key in (
        "physic_cd", "physic_nm", "product_keyword", "insu_cd", "barcode", "maker_cd", "maker_nm", "order_nm",
        "maker_manager_nm", "order_vendor_manager_nm", "frequency_grade", "profit_grade",
        "contribution_grade", "lifecycle_status", "product_group_nm", "product_di_nm", "product_class_nm",
    ) if query.get(key)}
    log.info(
        "[product_information.query] company_id=%s action=%s filters=%s profile=%s schema=%s "
        "manifest=%s generation=%s filtered_rows=%s display_rows=%s snapshot_reads=%s "
        "erp_source_calls=%s elapsed_ms=%s result_status=%s reason=%s",
        _company_id(query), ACTION, filters, meta.get("profile_fingerprint", ""),
        meta.get("snapshot_contract_version", ""), meta.get("snapshot_manifest_id", meta.get("manifest_id")),
        meta.get("snapshot_generation_no", meta.get("generation_no")),
        meta.get("row_count_total", 0), meta.get("row_count", 0), meta.get("snapshot_read_call_count", 0),
        meta.get("source_call_count", 0), round((time.perf_counter() - started) * 1000, 1),
        meta.get("result_status", ""), meta.get("snapshot_reason", ""),
    )
    return payload


def get_snapshot_product_information_export_df(
    params: Optional[Mapping[str, Any]] = None,
) -> pd.DataFrame:
    payload = get_snapshot_product_information_result(params)
    frame = payload.get("df")
    return frame.copy() if isinstance(frame, pd.DataFrame) else pd.DataFrame()
