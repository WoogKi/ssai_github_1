# app/ui/current_table_followups/action_dispatcher.py
# 현재표 후속분석 action kind 매핑 및 dispatcher
# Create 2026-06-07
# =========================================================
# 현재표 후속분석 action kind 매핑
# =========================================================
# 입고↔세금계산서 검증       → validation
# 출고↔세금계산서 검증       → validation
# 입고↔거래명세서 검증       → validation
# 출고↔거래명세서 검증       → validation
# 실재고월집계 조회          → monthly_stock
# 장부재고월집계 조회        → monthly_stock
# 제품재고현황 조회          → inventory
# 제품수불현황 조회          → stock_ledger
# 출고명세 조회              → sales_detail
# 입고명세 조회              → purchase_detail
# 세금계산서 공통 조회       → tax_doc
# 거래명세서 공통 조회       → trans_doc
# 품목별매출추세분석         → analytics_kpi
# 품목별매출추세요약표       → analytics_kpi
# 품목별매출예상"            → analytics_kpi
# 제약사별매출추세분석       → analytics_kpi
# 제약사별매출추세분석요약표 → analytics_kpi
# 목별재고부족현황"          → analytics_kpi
# 현재표 generic/마스터류 후속분석 -> generic
#
# 원칙:
# - 현재표 질문은 질문 단어보다 원본 action을 먼저 본다.
# - action kind별 전용 handler가 먼저 처리한다.
# - 처리하지 못한 경우에만 기존 legacy 현재표 후속분석 블록으로 내려간다.
# - 안정화 후 legacy 블록을 action별 모듈로 이동/삭제한다.
# =========================================================

from __future__ import annotations

import math
import re
from typing import Any, Callable

import pandas as pd
from app.services.dashboard_inventory_frequency_snapshot import (
    EXTENDED_FREQUENCY_PROJECTION_GRADES,
)
from app.ui.current_table_followups.analysis_facts import build_whole_table_facts
from app.ui.current_table_followups.time_grouping import derive_current_table_time_grouping

from app.ui.current_table_followups.monthly_stock import handle_monthly_stock_followup
from app.ui.current_table_followups.validation import handle_validation_followup
from app.ui.current_table_followups.inventory import (
    handle_inventory_followup,
    inventory_detail_row_mask,
)
from app.ui.current_table_followups.stock_ledger import handle_stock_ledger_followup
from app.ui.current_table_followups.sales_detail import handle_sales_detail_followup
from app.ui.current_table_followups.purchase_detail import handle_purchase_detail_followup
from app.ui.current_table_followups.order import handle_order_followup
from app.ui.current_table_followups.tax_doc import handle_tax_doc_followup
from app.ui.current_table_followups.trans_doc import handle_trans_doc_followup
from app.ui.current_table_followups.analytics_kpi import handle_analytics_kpi_followup
from app.ui.current_table_followups.generic import (
    handle_generic_followup,
    handle_common_column_filter_followup,
    handle_common_column_group_followup,
    _find_common_group_column,
    _find_common_top_numeric_column,
    parse_current_table_rank_request,
)


def normalize_current_table_action(value: Any) -> str:
    """현재표 action 비교용 정규화. 의미 있는 문구는 바꾸지 않고 공백 차이만 흡수한다."""
    return re.sub(r"\s+", " ", str(value or "").strip())


def is_explicit_current_trans_doc_validation_request(query: Any) -> bool:
    """Identify a request to validate the currently referenced transaction table."""
    compact = re.sub(r"\s+", "", str(query or ""))
    return bool(
        "현재거래명세서" in compact
        and any(marker in compact for marker in ("검증", "상세합계", "불일치"))
    )


def is_explicit_current_table_followup_reference(query: Any) -> bool:
    """Identify a direct reference to the current in-memory table."""
    compact = re.sub(r"\s+", "", str(query or ""))
    return bool(
        "현재표" in compact
        or "현재조회결과" in compact
        or "현재조회자료" in compact
        or "현재거래명세서" in compact
    )


def is_bound_current_trans_doc_validation_request(
    query: Any,
    *,
    source_action: Any,
    current_table_present: bool,
) -> bool:
    """Identify explicit validation of the currently bound transaction table."""
    if not current_table_present:
        return False
    if normalize_current_table_action(source_action) != "거래명세서 공통 조회":
        return False
    return is_explicit_current_trans_doc_validation_request(query)


def _strip_current_table_referents(compact: str) -> str:
    """Remove words that only point at the current table before intent checks."""
    out = str(compact or "")
    referents = ("현재표", "현재조회결과", "현재결과")
    suffixes = ("에서", "으로", "로", "를", "을", "만", "의", "가", "는", "은")
    for referent in referents:
        for suffix in suffixes:
            out = out.replace(referent + suffix, "")
        out = out.replace(referent, "")
    return out


def current_table_analysis_query_matches(stored_query: Any, current_query: Any) -> bool:
    """Return True only when the one-shot analysis context belongs to this request."""
    stored = re.sub(r"\s+", " ", str(stored_query or "").strip())
    current = re.sub(r"\s+", " ", str(current_query or "").strip())
    return bool(stored and current and stored == current)


def _is_current_table_analysis_ctx_expired(ctx: Any) -> bool:
    """Reuse existing expired/payload_expired style flags when they are present."""
    if not isinstance(ctx, dict):
        return False

    def _truthy_expired(value: Any) -> bool:
        if value is True:
            return True
        if value is False or value is None:
            return False
        if isinstance(value, (int, float)):
            return value == 1
        normalized = str(value).strip().lower()
        if normalized in ("true", "1", "yes", "expired"):
            return True
        if normalized in ("", "false", "0", "no", "none", "null"):
            return False
        return False

    for key in ("expired", "payload_expired", "is_expired", "data_expired", "table_expired"):
        if _truthy_expired(ctx.get(key)):
            return True
    status = str(ctx.get("status") or ctx.get("payload_status") or "").strip().lower()
    return status == "expired"


def classify_current_table_followup_intent(query: str) -> str:
    """
    현재표 후속질문을 표 생성 요청과 일반 LLM 분석 요청으로 분리한다.

    반환값:
    - dataframe_table: pandas handler가 처리해야 하는 명시적 표/집계/필터 요청
    - llm_analysis: current table-scoped context로 LLM 분석해야 하는 서술형 요청
    - empty: 비어 있는 요청
    """
    text = str(query or "").strip()
    compact = re.sub(r"\s+", "", text)
    if not compact:
        return "empty"

    intent_compact = _strip_current_table_referents(compact)

    numeric_condition_re = re.compile(
        r"\d[\d,]*(?:\.\d+)?(?:만원|억원|천원|원|개|건|%|퍼센트|박스|병|정|EA|ea)?(?:이상|이하|초과|미만)"
    )
    if numeric_condition_re.search(intent_compact):
        return "dataframe_table"

    explicit_table_markers = (
        "표로",
        "표를",
        "표만",
        "테이블",
        "목록",
        "리스트",
        "상세표",
        "TOP",
        "top",
        "상위",
        "하위",
        "정렬",
        "필터",
        "조건",
        "같음",
        "동일",
        "=",
        "불일치목록",
        "요약표",
        "집계표",
        # Validation is a deterministic current-source operation. The caller
        # still verifies that the stashed source action supports it.
        "검증",
        "상세합계",
        "불일치",
    )
    if any(marker in intent_compact for marker in explicit_table_markers):
        return "dataframe_table"

    if "집계" in intent_compact:
        return "dataframe_table"

    if intent_compact.startswith("왜") and any(word in intent_compact for word in ("나왔", "계산됐", "산정됐")):
        return "llm_analysis"

    # "분석"은 현재표에 연결된 facts/context를 사용한 LLM 분석이다.
    # 표 집계가 필요하면 위의 명시적 "집계"/"목록"/"정렬" 요청이 처리한다.
    if "분석" in intent_compact:
        return "llm_analysis"

    # "의미가 뭐야/추세 설명"은 현재표의 숫자를 먼저 pandas로 확정한 뒤
    # LLM이 그 facts만 해석해야 한다.
    interpretive_analysis_markers = (
        "의미가",
        "의미를",
        "추세설명",
        "경향설명",
    )
    if any(marker in intent_compact for marker in interpretive_analysis_markers):
        return "llm_analysis"

    if re.search(r"요약(?:을)?(?:좀)?해", intent_compact):
        return "llm_analysis"

    current_table_summary_requests = ("요약", "매출")
    if (
        _requested_current_table_dimensions(text)
        and any(request in intent_compact for request in current_table_summary_requests)
    ):
        return "dataframe_table"

    dimension_markers = (
        "거래처별",
        "제품별",
        "품목별",
        "매입처별",
        "매출처별",
        "제조사별",
        "재고위치별",
        "영업사원별",
        "담당자별",
        "월별",
        "일자별",
        "날짜별",
        "요일별",
        "기간별",
        "연도별",
    )
    aggregate_markers = ("집계", "집계해", "합계", "건수", "금액", "수량")
    if any(dim in intent_compact for dim in dimension_markers) and any(agg in intent_compact for agg in aggregate_markers):
        return "dataframe_table"

    analysis_phrase_markers = (
        "이상항목",
        "문제점",
        "주의사항",
        "확인할점",
        "특징",
        "경향",
    )
    if any(marker in intent_compact for marker in analysis_phrase_markers):
        return "llm_analysis"

    analysis_markers = (
        "분석",
        "점검",
        "요약",
        "요약해",
        "특징",
        "경향",
        "이상항목",
        "문제점",
        "주의사항",
        "확인할점",
        "알려줘",
        "설명",
        "의견",
    )
    if any(marker in intent_compact for marker in analysis_markers):
        return "llm_analysis"

    return "dataframe_table"


def current_table_analysis_ctx_mismatch(
    ctx: Any,
    table_key: str = "",
    action: str = "",
) -> str:
    """current source와 analysis context가 일치하지 않으면 사유를 반환한다."""
    if not isinstance(ctx, dict) or ctx.get("kind") != "SIMS_ANALYSIS_CONTEXT_V1":
        return "missing_context"
    if _is_current_table_analysis_ctx_expired(ctx):
        return "expired_context"

    expected_table_key = str(table_key or "").strip()
    selected_table_key = str(ctx.get("table_key") or ctx.get("source_table_key") or "").strip()
    if expected_table_key and selected_table_key != expected_table_key:
        return "table_key_mismatch" if selected_table_key else "context_table_key_missing"

    expected_action = normalize_current_table_action(action)
    selected_action = normalize_current_table_action(ctx.get("action"))
    if expected_action and not selected_action:
        return "context_action_missing"
    if expected_action and selected_action and expected_action != selected_action:
        return "action_mismatch"

    return ""


def select_current_table_analysis_context(session_state: Any) -> tuple[dict[str, Any] | None, str, str]:
    """
    현재 source table_key/action에 정확히 연결된 analysis context만 선택한다.

    반환값: (context, source, reason)
    - context가 None이면 source는 빈 문자열이고 reason에 차단 사유가 들어간다.
    - 후보는 __sims_analysis_ctx_by_table_key와 __sims_current_table_source_analysis_ctx만 사용한다.
    """
    try:
        table_key = str(session_state.get("__sims_current_table_source_key") or "").strip()
        action = str(session_state.get("__sims_current_table_source_action") or "").strip()
    except Exception:
        return None, "", "invalid_session_state"

    if not table_key:
        return None, "", "missing_current_table_key"
    if not action:
        return None, "", "missing_current_action"

    candidates: list[tuple[str, Any]] = []
    try:
        cache = session_state.get("__sims_analysis_ctx_by_table_key")
        if isinstance(cache, dict):
            candidates.append(("cache", cache.get(table_key)))
    except Exception:
        pass

    for source_name, key in (
        ("current_source", "__sims_current_table_source_analysis_ctx"),
    ):
        try:
            candidates.append((source_name, session_state.get(key)))
        except Exception:
            pass

    last_reason = "missing_context"
    for source_name, ctx in candidates:
        reason = current_table_analysis_ctx_mismatch(ctx, table_key, action)
        if not reason and isinstance(ctx, dict):
            return dict(ctx), source_name, ""
        if reason != "missing_context":
            last_reason = reason

    return None, "", last_reason


def detect_current_table_kind(source_action: str) -> str:
    s = re.sub(r"\s+", "", str(source_action or ""))

    if "검증" in s:
        return "validation"

    if "실재고월집계" in s or "장부재고월집계" in s:
        return "monthly_stock"

    if "제품재고현황" in s or "제품재고" in s or "현재고조회" in s:
        return "inventory"

    if "제품수불현황" in s or "제품수불" in s:
        return "stock_ledger"

    if "출고명세" in s:
        return "sales_detail"

    if "입고명세" in s:
        return "purchase_detail"

    if "입고예정" in s:
        return "expected_inbound"

    if "발주조회" in s:
        return "order"

    if "세금계산서" in s:
        return "tax_doc"

    if "거래명세서" in s:
        return "trans_doc"

    if (
        "품목별매출추세분석" in s
        or "품목별매출추세요약표" in s
        or "품목별매출예상" in s
        or "제약사별매출추세분석" in s
        or "제약사별매출추세분석요약표" in s
        or "제조사별매출추세분석" in s
        or "제조사별매출추세분석요약표" in s
        or "품목별재고부족현황" in s
        or "??????????" in s
    ):
        return "analytics_kpi"

    if s.startswith("현재표") and any(
        marker in s
        for marker in ("매출", "예상", "재고부족", "부족등급", "추세판정", "판정결과")
    ):
        return "analytics_kpi"

    return "generic"


_CURRENT_TABLE_DIMENSION_SPECS: tuple[tuple[str, str, tuple[str, ...], tuple[str, ...]], ...] = (
    ("month", "월", ("월별", "월기준"), ("월", "기준월")),
    ("weekday", "요일", ("요일별", "요일기준"), ("요일",)),
    ("day", "일자", ("일자별", "날짜별", "일별"), ("일자", "날짜")),
    (
        "customer",
        "거래처",
        ("거래처별", "거래처명별"),
        ("거래처명", "거래처"),
    ),
    ("product", "제품", ("제품별", "품목별"), ("제품명", "품목명", "상품명", "제품코드", "품목코드", "상품코드")),
    ("manufacturer", "제조사", ("제조사별", "제약사별", "제조사명별", "제약사명별", "제조사분석"), ("제조사명", "제조사", "제약사명", "제약사")),
    ("purchase_vendor", "매입처", ("매입처별", "매입처명별"), ("매입처명", "매입처", "매입처코드")),
    ("order_vendor", "발주처", ("발주처별", "발주처명별", "발주거래처별", "발주거래처명별"), ("발주거래처명", "발주거래처", "발주처명", "발주처", "발주처코드")),
    ("order_vendor_staff", "발주처 담당자", ("발주처담당자별", "발주처담당자"), ("발주처 담당자",)),
    ("manufacturer_staff", "제약사 담당자", ("제약사담당자별", "제약사담당자"), ("제약사 담당자",)),
    ("stock_apply", "재고적용처", ("재고적용처별", "재고적용처명별"), ("재고적용처명", "재고적용처", "재고적용처코드")),
    ("stock_location", "재고위치", ("재고위치별", "재고위치명별"), ("재고위치명", "재고위치", "재고위치코드")),
    ("product_group", "제품그룹", ("제품그룹별",), ("제품그룹명", "제품그룹")),
    ("product_category", "제품구분", ("제품구분별",), ("제품구분명", "제품구분")),
    ("product_class", "제품분류", ("제품분류별",), ("제품분류명", "제품분류")),
    ("forecast_grade", "예상등급", ("예상등급별",), ("예상등급",)),
    (
        "profit_grade",
        "품목손익등급",
        ("품목손익등급별", "품목손익등급분석", "품목손익등급", "품목손익별", "품목손익분석", "품목손익", "손익등급별", "손익등급분석", "손익등급"),
        ("품목손익등급", "품목손익", "손익등급"),
    ),
    (
        "contribution_grade",
        "품목기여등급",
        ("품목기여등급별", "품목기여등급분석", "품목기여등급", "품목기여별", "품목기여분석", "품목기여", "기여등급별", "기여등급분석", "기여등급", "기여도등급별", "기여도등급분석", "기여도등급"),
        ("품목기여등급", "품목기여", "기여등급", "기여도등급"),
    ),
    ("frequency_grade", "출고빈도등급", ("출고빈도등급별", "출고빈도등급분석", "출고빈도별"), ("출고빈도등급", "출고빈도")),
    ("trend_judgement", "추세판정", ("추세판정별",), ("추세판정",)),
    ("judgement_result", "판정결과", ("판정결과별",), ("판정결과",)),
)

_CURRENT_TABLE_METRIC_SPECS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("supply_amount", "공급가액", ("공급가액",)),
    ("purchase_amount", "매입금액", ("매입금액", "입고금액")),
    ("transaction_amount", "거래금액", ("거래금액",)),
    (
        "sales_quantity",
        "출고수량",
        ("총출고수량", "출고수량", "총매출수량", "매출수량"),
    ),
    (
        "sales_bonus_quantity",
        "출고할증수량",
        ("총출고할증수량", "출고할증수량", "매출할증수량"),
    ),
    ("inbound_quantity", "입고수량", ("입고수량", "매입수량")),
    (
        "stock_quantity",
        "재고수량",
        ("재고수량", "현재재고수량", "최종재고수량"),
    ),
    (
        "stock_amount",
        "재고금액",
        ("재고금액",),
    ),
    (
        "sales",
        "매출액",
        (
            "매출합계",
            "총매출액",
            "총매출공급가액",
            "매출공급가액",
            "매출금액",
            "매출액",
            "월평균매출",
            "월시점 실제매출",
        ),
    ),
    (
        "shortage",
        "부족등급 또는 부족수량 또는 현재재고수량",
        (
            "부족등급",
            "1개월부족수량",
            "2개월부족수량",
            "3개월부족수량",
            "부족예상수량",
            "배정부족예상수량",
            "현재재고수량",
        ),
    ),
    (
        "forecast_sales",
        "예상매출",
        (
            "당월 예상매출",
            "월시점 예상매출",
            "평가월 예상매출",
            "예상매출",
        ),
    ),
)

_CURRENT_TABLE_METRIC_GROUPING_SUPPORT: dict[str, frozenset[str]] = {
    "supply_amount": frozenset(
        {"month", "day", "weekday", "product", "manufacturer", "purchase_vendor", "order_vendor", "stock_location"}
    ),
    "purchase_amount": frozenset(
        {"month", "day", "weekday", "customer", "product", "manufacturer", "purchase_vendor", "order_vendor", "stock_location"}
    ),
    "transaction_amount": frozenset(
        {"month", "day", "weekday", "customer", "product", "manufacturer", "purchase_vendor", "order_vendor", "stock_location"}
    ),
    "sales_quantity": frozenset(
        {"month", "day", "weekday", "product", "manufacturer", "purchase_vendor", "order_vendor", "stock_location"}
    ),
    "sales_bonus_quantity": frozenset(
        {"month", "day", "weekday", "product", "manufacturer", "purchase_vendor", "order_vendor", "stock_location"}
    ),
    "inbound_quantity": frozenset(
        {"month", "day", "weekday", "product", "manufacturer", "purchase_vendor", "order_vendor", "stock_location"}
    ),
    "stock_quantity": frozenset(
        {
            "product",
            "manufacturer",
            "purchase_vendor",
            "order_vendor",
            "stock_location",
            "product_group",
            "product_category",
            "product_class",
        }
    ),
    "stock_amount": frozenset(
        {
            "product",
            "manufacturer",
            "purchase_vendor",
            "order_vendor",
            "stock_location",
            "product_group",
            "product_category",
            "product_class",
        }
    ),
    "sales": frozenset(
        {
            "month",
            "day",
            "weekday",
            "customer",
            "product",
            "manufacturer",
            "product_group",
            "product_category",
            "product_class",
            "forecast_grade",
            "trend_judgement",
            "judgement_result",
        }
    ),
    "shortage": frozenset(
        {
            "product",
            "manufacturer",
            "product_group",
            "product_category",
            "product_class",
            "forecast_grade",
        }
    ),
    "forecast_sales": frozenset(
        {
            "product",
            "manufacturer",
            "product_group",
            "product_category",
            "product_class",
            "forecast_grade",
            "trend_judgement",
            "judgement_result",
        }
    ),
}


# Canonical follow-up fields can be derived from native source columns even
# when the canonical result label does not yet exist in the current table.
_ORDER_TIME_GROUPING_ALIASES: dict[str, tuple[str, ...]] = {
    "month": ("발주일자",),
    "day": ("발주일자",),
    "weekday": ("발주일자",),
}

_ORDER_DATE_AUTHORITY: dict[str, Any] = {
    "default": ("발주일자",),
    "explicit": (("납기일자", ("납기일자",)), ("발주일자", ("발주일자",))),
}

_CURRENT_TABLE_SOURCE_GROUPING_ALIASES: dict[str, dict[str, tuple[str, ...]]] = {
    "stock_ledger": {
        "day": ("입출고일자", "수불일자", "입고일자", "출고일자", "기준일자", "일자"),
        "month": ("입출고일자", "수불일자", "입고일자", "출고일자", "기준일자", "일자"),
        "weekday": ("입출고일자", "수불일자", "입고일자", "출고일자", "기준일자", "일자"),
    },
    "order": {
        **_ORDER_TIME_GROUPING_ALIASES,
        "order_vendor": ("발주거래처명", "발주처명", "발주처"),
    },
    "expected_inbound": _ORDER_TIME_GROUPING_ALIASES,
    "purchase_detail": {
        "month": ("입고일자", "매입일자", "일자"),
        "day": ("입고일자", "매입일자", "일자"),
        "weekday": ("입고일자", "매입일자", "일자"),
        "customer": ("거래처명", "매입처명", "입고처명"),
    },
    "sales_detail": {
        "month": ("출고일자", "매출일자", "일자"),
        "day": ("출고일자", "매출일자", "일자"),
        "weekday": ("출고일자", "매출일자", "일자"),
        "customer": ("거래처명", "매출처명", "출고처명"),
    },
    "trans_doc": {
        "month": ("거래명세서일자", "거래일자", "일자"),
        "day": ("거래명세서일자", "거래일자", "일자"),
        "weekday": ("거래명세서일자", "거래일자", "일자"),
        "customer": ("거래처명", "매입처명", "매출처명"),
    },
}

# Source-specific date meanings are declared once so deterministic aggregation
# and interpretive facts resolve the same business date.  Explicit date labels
# take precedence; a bare day/month/weekday request uses the source default.
_CURRENT_TABLE_SOURCE_DATE_AUTHORITIES: dict[str, dict[str, Any]] = {
    "order": _ORDER_DATE_AUTHORITY,
    "expected_inbound": _ORDER_DATE_AUTHORITY,
    "purchase_detail": {
        "default": ("입고일자", "매입일자", "일자"),
        "explicit": (("입고일자", ("입고일자",)), ("매입일자", ("매입일자",))),
    },
    "sales_detail": {
        "default": ("출고일자", "매출일자", "일자"),
        "explicit": (("출고일자", ("출고일자",)), ("매출일자", ("매출일자",))),
    },
    "trans_doc": {
        "default": ("거래명세서일자", "거래일자", "일자"),
        "explicit": (("거래명세서일자", ("거래명세서일자",)), ("거래일자", ("거래일자",))),
        # Existing transaction direction shorthand: these phrases mean
        # purchase/sales direction plus canonical day, not a different source column.
        "contextual_default": ("입고일자", "매입일자", "출고일자", "매출일자"),
    },
    "stock_ledger": {
        "default": ("입출고일자", "수불일자", "입고일자", "출고일자", "기준일자", "일자"),
        "explicit": (
            ("입출고일자", ("입출고일자",)),
            ("수불일자", ("수불일자",)),
            ("입고일자", ("입고일자",)),
            ("출고일자", ("출고일자",)),
        ),
    },
}

_CURRENT_TABLE_SOURCE_METRIC_ALIASES: dict[str, dict[str, tuple[str, ...]]] = {
    "purchase_detail": {
        "purchase_amount": ("합계금액", "총금액", "입고금액", "매입금액", "공급가액", "세액"),
        "supply_amount": ("공급가액",),
        "inbound_quantity": ("수량", "입고수량", "매입수량"),
    },
    "sales_detail": {
        "sales": ("합계금액", "총금액", "출고금액", "매출금액", "공급가액", "세액"),
        "supply_amount": ("공급가액",),
        "sales_quantity": ("수량", "출고수량", "매출수량"),
    },
    "trans_doc": {
        "transaction_amount": ("합계금액", "총금액", "거래금액", "공급가액", "세액"),
        "purchase_amount": ("합계금액", "총금액", "거래금액", "공급가액", "세액"),
        "supply_amount": ("공급가액",),
    },
}

_CURRENT_TABLE_SOURCE_SEMANTIC_FILTER_ALIASES: dict[str, dict[str, tuple[str, ...]]] = {
    "trans_doc": {
        "detail_total_match": ("상세합계일치",),
    },
}


def _requested_source_semantic_filter(kind: str, query: str) -> str:
    compact = re.sub(r"\s+", "", str(query or ""))
    for key, aliases in _CURRENT_TABLE_SOURCE_SEMANTIC_FILTER_ALIASES.get(kind, {}).items():
        if any(alias.replace("일치", "") in compact for alias in aliases) and any(
            marker in compact for marker in ("일치", "불일치", "차이", "안맞", "맞지않")
        ):
            return key
    return ""


def _current_table_interpretive_dimension_body(query: str) -> str | None:
    """Strip grammatical suffixes before an interpretation verb, not entity values."""
    compact = re.sub(r"\s+", "", str(query or ""))
    if any(marker in compact for marker in ("요약표", "집계", "목록", "상세표", "정렬", "필터", "TOP", "top")):
        return None
    verb = re.search(r"분석|요약(?:을)?(?:좀)?해|의미|설명|점검", compact)
    if not verb:
        return None
    body = compact[:verb.start()]
    return re.sub(
        r"(?:을|를|에대해서|에대해|에관해서|에관해|자세히|상세히|상세하게|자세하게|좀|한번|기준으로)+$",
        "", body,
    )


def _requested_current_table_dimensions(query: str) -> list[tuple[str, str, tuple[str, ...]]]:
    compact = re.sub(r"\s+", "", str(query or ""))
    interpretive_body = _current_table_interpretive_dimension_body(query)
    candidates: list[tuple[int, int, str, str, tuple[str, ...]]] = []
    for key, label, phrases, aliases in _CURRENT_TABLE_DIMENSION_SPECS:
        field_terms = (label, *aliases)
        dimension_phrases = tuple(phrases) + tuple(
            f"{alias}{suffix}"
            for alias in field_terms
            for suffix in ("별", "기준", "분석", "집계", "요약")
        )
        for phrase in set(dimension_phrases):
            position = compact.find(phrase)
            if position >= 0:
                candidates.append((position, position + len(phrase), key, label, aliases))
        if interpretive_body is not None:
            for alias in field_terms:
                for match in re.finditer(re.escape(alias) + r"(?=별|기준|과|와|및|그리고|$)", interpretive_body):
                    candidates.append((match.start(), match.end(), key, label, aliases))

    selected: list[tuple[int, int, str, str, tuple[str, ...]]] = []
    selected_keys: set[str] = set()
    for candidate in sorted(candidates, key=lambda item: (-(item[1] - item[0]), item[0])):
        start, end, key, _label, _aliases = candidate
        if key in selected_keys:
            continue
        if any(start < chosen_end and end > chosen_start for chosen_start, chosen_end, *_ in selected):
            continue
        selected.append(candidate)
        selected_keys.add(key)
    return [
        (key, label, aliases)
        for _start, _end, key, label, aliases in sorted(selected, key=lambda item: item[0])
    ]


def _current_table_dimension_columns(df: pd.DataFrame, aliases: tuple[str, ...]) -> list[str]:
    normalized_aliases = {re.sub(r"\s+", "", alias) for alias in aliases}
    return [
        str(column)
        for column in df.columns
        if re.sub(r"\s+", "", str(column)) in normalized_aliases
    ]


def _resolve_current_table_column(df: pd.DataFrame, aliases: tuple[str, ...]) -> str:
    """Resolve one current-table column by the declared canonical alias order."""
    if not isinstance(df, pd.DataFrame):
        return ""
    normalized_columns: dict[str, str] = {}
    for column in df.columns:
        name = str(column)
        normalized_columns.setdefault(re.sub(r"\s+", "", name), name)
    for alias in aliases:
        hit = normalized_columns.get(re.sub(r"\s+", "", str(alias)))
        if hit:
            return hit
    return ""


def _current_table_source_date_terms(kind: str) -> tuple[str, ...]:
    authority = _CURRENT_TABLE_SOURCE_DATE_AUTHORITIES.get(kind, {})
    terms = {
        re.sub(r"\s+", "", str(term))
        for term in (
            *authority.get("default", ()),
            *authority.get("contextual_default", ()),
            *(label for label, _aliases in authority.get("explicit", ())),
            *(alias for _label, aliases in authority.get("explicit", ()) for alias in aliases),
        )
        if str(term).strip()
    }
    return tuple(sorted(terms, key=len, reverse=True))


def _requested_current_table_date_label(query: str) -> str:
    """Return an explicitly named date column, excluding bare canonical time words."""
    text = re.sub(r"\s+", " ", str(query or "")).strip()
    known_terms = {
        term
        for source_kind in _CURRENT_TABLE_SOURCE_DATE_AUTHORITIES
        for term in _current_table_source_date_terms(source_kind)
        if term not in {"일자", "날짜"}
    }
    for term in sorted(known_terms, key=len, reverse=True):
        if term in text:
            return term

    body = _strip_current_table_referents(text)
    match = re.search(
        r"([가-힣A-Za-z0-9_]+?(?:일자|날짜))(?=\s|별|기준|요일|월|집계|합계|분석|요약|조회|보여|$)",
        body,
    )
    if not match:
        return ""
    label = re.sub(r"\s+", "", match.group(1))
    return "" if label in {"일자", "날짜"} else label


def _current_table_source_requested_date_aliases(kind: str, label: str) -> tuple[str, ...]:
    normalized = re.sub(r"\s+", "", str(label or ""))
    authority = _CURRENT_TABLE_SOURCE_DATE_AUTHORITIES.get(kind, {})
    for declared_label, aliases in authority.get("explicit", ()):
        terms = {
            re.sub(r"\s+", "", str(term))
            for term in (declared_label, *aliases)
        }
        if normalized in terms:
            return tuple(aliases)
    contextual_default = {
        re.sub(r"\s+", "", str(term))
        for term in authority.get("contextual_default", ())
    }
    if normalized in contextual_default:
        return tuple(authority.get("default", ()))
    return ()


def _resolve_current_table_dimension_column(
    df: pd.DataFrame,
    *,
    grouping: str,
    kind: str,
    query: str = "",
) -> str:
    if kind == "generic" and grouping == "product_category" and "제품코드" in df.columns:
        # The goods-master delivered label is 구분명. Treat it as the existing
        # product division only when the source schema identifies products.
        return _resolve_current_table_column(df, ("제품구분명", "제품구분", "구분명"))
    if grouping in {"month", "day", "weekday"}:
        authority = _CURRENT_TABLE_SOURCE_DATE_AUTHORITIES.get(kind, {})
        requested_date_label = _requested_current_table_date_label(query)
        if requested_date_label:
            explicit_aliases = _current_table_source_requested_date_aliases(
                kind,
                requested_date_label,
            )
            if not explicit_aliases:
                return ""
            return _resolve_current_table_column(df, explicit_aliases)
        default_aliases = tuple(authority.get("default", ()))
        if default_aliases:
            resolved = _resolve_current_table_column(df, default_aliases)
            if resolved:
                return resolved
    source_aliases = _CURRENT_TABLE_SOURCE_GROUPING_ALIASES.get(kind, {}).get(grouping, ())
    aliases = source_aliases or next(
        (spec_aliases for key, _label, _phrases, spec_aliases in _CURRENT_TABLE_DIMENSION_SPECS if key == grouping),
        (),
    )
    return _resolve_current_table_column(df, aliases)


def _current_table_time_grouping_facts_frame(
    df: pd.DataFrame,
    *,
    grouping: str,
    kind: str,
    query: str,
) -> tuple[pd.DataFrame, str, str]:
    """Build an analysis-only time dimension from the source's date authority."""
    source_column = _resolve_current_table_dimension_column(
        df,
        grouping=grouping,
        kind=kind,
        query=query,
    )
    if (
        grouping not in {"day", "month", "weekday"}
        or kind not in _CURRENT_TABLE_SOURCE_DATE_AUTHORITIES
        or not source_column
    ):
        return df, source_column, ""
    derived_column = {"day": "일자", "month": "월", "weekday": "요일"}[grouping]
    analysis_df = df.copy()
    analysis_df[derived_column] = derive_current_table_time_grouping(
        analysis_df[source_column],
        grouping,
    )
    return analysis_df, derived_column, source_column


def _current_table_metric_columns(
    df: pd.DataFrame,
    metric: str,
    source_kind: str = "",
) -> list[str]:
    source_aliases = _CURRENT_TABLE_SOURCE_METRIC_ALIASES.get(source_kind, {}).get(metric, ())
    if source_aliases:
        matches = _current_table_dimension_columns(df, source_aliases)
        if matches:
            return matches
    for key, _label, aliases in _CURRENT_TABLE_METRIC_SPECS:
        if key == metric:
            return _current_table_dimension_columns(df, aliases)
    return []


def _resolve_current_table_metric_column(
    df: pd.DataFrame,
    metric: str,
    source_kind: str = "",
) -> str:
    source_aliases = _CURRENT_TABLE_SOURCE_METRIC_ALIASES.get(source_kind, {}).get(metric, ())
    if source_aliases:
        hit = _resolve_current_table_column(df, source_aliases)
        if hit:
            return hit
    for key, _label, aliases in _CURRENT_TABLE_METRIC_SPECS:
        if key == metric:
            return _resolve_current_table_column(df, aliases)
    return ""


def _current_table_metric_label(metric: str) -> str:
    for key, label, _aliases in _CURRENT_TABLE_METRIC_SPECS:
        if key == metric:
            return label
    return ""


def _current_table_requested_metrics(query: str) -> list[str]:
    compact = re.sub(r"\s+", "", str(query or ""))
    metrics: list[str] = []
    if "공급가액" in compact:
        metrics.append("supply_amount")
    elif any(term in compact for term in ("매입금액", "입고금액")):
        metrics.append("purchase_amount")
    elif "거래금액" in compact:
        metrics.append("transaction_amount")
    elif any(term in compact for term in ("총출고할증수량", "출고할증수량", "매출할증수량")):
        metrics.append("sales_bonus_quantity")
    elif any(term in compact for term in ("총출고수량", "출고수량", "총매출수량", "매출수량")):
        metrics.append("sales_quantity")
    elif any(term in compact for term in ("입고수량", "매입수량")):
        metrics.append("inbound_quantity")
    elif "예상매출" in compact:
        metrics.append("forecast_sales")
    elif "매출" in compact:
        metrics.append("sales")
    if "부족" in compact:
        metrics.append("shortage")
    if "부족" not in compact and "재고금액" in compact:
        metrics.append("stock_amount")
    elif "부족" not in compact and any(
        term in compact for term in ("재고수량", "현재재고수량", "최종재고수량")
    ):
        metrics.append("stock_quantity")
    elif (
        "재고" in compact
        and "부족" not in compact
        and not any(term in compact for term in ("재고위치", "재고처", "재고적용처"))
    ):
        metrics.append("stock")
    return metrics


def _current_table_unresolved_request_labels(
    query: str,
    *,
    metrics: list[str],
    groupings: list[str],
    kind: str = "",
    source_dimension_aliases: tuple[str, ...] = (),
) -> tuple[str, str]:
    """Return explicit unknown metric/dimension labels without inventing a substitute column."""
    compact = re.sub(r"\s+", "", str(query or ""))
    body = compact
    for marker in ("분석해줘", "분석을해줘", "분석", "의미가뭐야", "의미를설명", "추세설명해줘"):
        if marker in body:
            body = body.split(marker, 1)[0]
            break
    body = body.replace("현재표", "").replace("현재결과", "")
    dimension_body = body
    interpretive_body = _current_table_interpretive_dimension_body(query)

    dimension_terms = sorted(
        {
            re.sub(r"\s+", "", term)
            for _key, label, phrases, aliases in _CURRENT_TABLE_DIMENSION_SPECS
            for term in (label, *phrases, *aliases)
        },
        key=len,
        reverse=True,
    )
    source_date_terms = _current_table_source_date_terms(kind)
    known_dimension_terms = sorted(
        {*dimension_terms, *source_date_terms, *source_dimension_aliases},
        key=len,
        reverse=True,
    )
    for term in known_dimension_terms:
        body = body.replace(term, "")
    for _key, label, aliases in _CURRENT_TABLE_METRIC_SPECS:
        for term in (label, *aliases):
            body = body.replace(re.sub(r"\s+", "", term), "")
    body = body.replace("별", "").replace("기준", "").replace("으로", "").replace("로", "")

    requested_date_label = _requested_current_table_date_label(query)
    unknown_dimension = (
        requested_date_label
        if requested_date_label
        and not _current_table_source_requested_date_aliases(kind, requested_date_label)
        else ""
    )
    unknown_metric = ""
    if interpretive_body is not None:
        residual = _strip_current_table_referents(interpretive_body)
        for term in known_dimension_terms:
            residual = residual.replace(term, "")
        for _key, label, aliases in _CURRENT_TABLE_METRIC_SPECS:
            for term in sorted({label, *aliases}, key=len, reverse=True):
                residual = residual.replace(re.sub(r"\s+", "", term), "")
        residual = re.sub(r"^(?:별|기준|과|와|및|그리고)+|(?:별|기준)$", "", residual)
        # A named unknown dimension, including a conjunction with a known one,
        # must not silently disappear into a broad whole-table interpretation.
        if not unknown_dimension and len(residual) >= 2 and (
            re.search(r"차원|등급|판정|분류|유형|명$", residual)
            or (groupings and re.search(r"과|와|및|그리고", interpretive_body))
        ):
            unknown_dimension = residual
    if not unknown_dimension and dimension_body.endswith("별"):
        for term in known_dimension_terms:
            dimension_body = dimension_body.replace(term, "")
        dimension_body = re.sub(r"(?:별|기준|으로|로|과|와|및|그리고)+", "", dimension_body)
        if len(dimension_body) >= 2:
            unknown_dimension = dimension_body
    if not unknown_dimension and not groupings and "별" in compact:
        before_grouping = compact.split("별", 1)[0]
        before_grouping = before_grouping.replace("현재표", "").replace("현재결과", "")
        for _key, label, phrases, aliases in _CURRENT_TABLE_DIMENSION_SPECS:
            for term in (label, *phrases, *aliases):
                before_grouping = before_grouping.replace(re.sub(r"\s+", "", term), "")
        if len(before_grouping) >= 2:
            unknown_dimension = before_grouping
    if not metrics:
        metric_match = re.search(r"([가-힣A-Za-z0-9_]+(?:수량|금액|가액|건수|율))", body)
        if metric_match:
            unknown_metric = metric_match.group(1)
    return unknown_dimension, unknown_metric


def _is_sales_trend_current_table(source_action: str) -> bool:
    return "매출추세" in re.sub(r"\s+", "", str(source_action or ""))


def _current_table_trans_doc_direction(query: str) -> str:
    """Return an explicit transaction-document direction without guessing one."""
    compact = re.sub(r"\s+", "", str(query or ""))
    wants_purchase = any(term in compact for term in ("매입", "입고"))
    wants_sales = any(term in compact for term in ("매출", "출고"))
    if wants_purchase == wants_sales:
        return ""
    return "purchase" if wants_purchase else "sales"


def _current_table_trans_doc_direction_mask(
    df: pd.DataFrame,
    query: str,
) -> tuple[pd.Series, str]:
    """Scope a transaction-document header fact to an explicit buy/sell direction."""
    direction = _current_table_trans_doc_direction(query)
    if not direction:
        return pd.Series(True, index=df.index, dtype="bool"), ""

    type_column = _resolve_current_table_column(
        df,
        ("거래명세서구분명", "거래명세서구분", "Rd13_Trans_Di"),
    )
    if not type_column:
        return pd.Series(False, index=df.index, dtype="bool"), ""

    type_text = df[type_column].astype("string").fillna("").str.strip()
    if direction == "purchase":
        return (
            type_text.str.contains("매입|입고", regex=True, na=False)
            | type_text.isin(("1", "1.0")),
            type_column,
        )
    return (
        type_text.str.contains("매출|출고", regex=True, na=False)
        | type_text.isin(("3", "3.0")),
        type_column,
    )


def _current_table_metric_label_for_query(metric: str, source_action: str, query: str) -> str:
    """Keep the canonical transaction amount while naming an explicit direction honestly."""
    source_compact = re.sub(r"\s+", "", str(source_action or ""))
    if metric == "transaction_amount" and "거래명세서" in source_compact:
        direction = _current_table_trans_doc_direction(query)
        if direction == "purchase":
            return "매입금액"
        if direction == "sales":
            return "매출금액"
    return _current_table_metric_label(metric)


def _current_table_source_metric_hint(
    source_action: str,
    df: pd.DataFrame | None = None,
    source_meta: dict[str, Any] | None = None,
    query: str = "",
) -> str:
    """Infer a metric only from an unambiguous source action and real metric column."""
    if isinstance(source_meta, dict):
        persisted_metric = str(
            source_meta.get("result_metric") or source_meta.get("source_metric") or ""
        ).strip()
        if persisted_metric in _CURRENT_TABLE_METRIC_GROUPING_SUPPORT:
            if df is None or _current_table_metric_columns(df, persisted_metric):
                return persisted_metric

    compact = re.sub(r"\s+", "", str(source_action or ""))
    if "재고부족" in compact:
        candidate = "shortage"
    elif "예상매출" in compact:
        candidate = "forecast_sales"
    elif "매출추세" in compact or ("현재표" in compact and "매출" in compact):
        candidate = "sales"
    elif "거래명세서" in compact:
        query_compact = re.sub(r"\s+", "", str(query or ""))
        requested_groupings = [key for key, _label, _aliases in _requested_current_table_dimensions(query)]
        _unknown_dimension, unknown_metric = _current_table_unresolved_request_labels(
            query,
            metrics=[],
            groupings=requested_groupings,
            kind="trans_doc",
        )
        # 거래명세서 header의 합계금액은 방향을 지정하지 않은 기본 집계에서만
        # 공식 거래금액이다. 명시하지 않은 수수료/비용 등은 대체하지 않는다.
        if unknown_metric or not any(marker in query_compact for marker in ("집계", "요약", "분석", "TOP", "top", "상위")):
            return ""
        candidate = "transaction_amount"
    else:
        return ""
    metric_source_kind = "trans_doc" if "거래명세서" in compact else ""
    if df is not None and not _current_table_metric_columns(df, candidate, metric_source_kind):
        return ""
    return candidate


def _is_product_top_request(query: str) -> bool:
    compact = re.sub(r"\s+", "", str(query or ""))
    return (
        any(word in compact for word in ("제품", "품목"))
        and any(
            marker in compact
            for marker in ("TOP", "top", "상위", "1위", "최고", "가장많은", "가장큰")
        )
    )


def _current_table_has_rank_dimension_target(query: str) -> bool:
    """Detect a standalone rank target after removing the TOP expression."""
    compact = re.sub(r"\s+", "", str(query or ""))
    compact = re.sub(
        r"(TOP|top|high|low|상위|하위|최고|최저|1위|큰|작은|많은순|적은순|많은|적은|제일많은|제일적은|가장많은|가장적은)\d*",
        "",
        compact,
        flags=re.IGNORECASE,
    )
    compact = re.sub(r"\d+", "", compact)
    return bool(
        re.search(
            r"(?:제품|품목|거래처|매입처|제조사|제약사|담당자|영업사원|부서|직책)$",
            compact,
        )
    )


def _current_table_followup_intent(
    query: str,
    source_action: str = "",
    df: pd.DataFrame | None = None,
    source_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    requested_dimensions = _requested_current_table_dimensions(query)
    metrics = _current_table_requested_metrics(query)
    kind = detect_current_table_kind(source_action)
    source_dimension_aliases: tuple[str, ...] = ()
    if (
        kind == "generic"
        and isinstance(df, pd.DataFrame)
        and {"제품코드", "구분명"}.issubset(df.columns)
        and any(token in re.sub(r"\s+", "", str(source_action or ""))
                for token in ("제품정보", "제품코드", "제품조회", "제품마스터", "품목조회"))
        and _find_common_group_column(df, query, source_action) == "구분명"
    ):
        source_dimension_aliases = ("구분명", "구분")
        if not requested_dimensions:
            requested_dimensions = [next(
                (key, label, aliases)
                for key, label, _phrases, aliases in _CURRENT_TABLE_DIMENSION_SPECS
                if key == "product_category"
            )]
    source_is_trans_doc = "거래명세서" in re.sub(r"\s+", "", str(source_action or ""))
    # 거래명세서 공통은 매입/매출 별도의 금액 컬럼을 만들지 않는다. 시간 단위
    # 집계에서 명시한 매입/매출 방향은 header의 공식 합계금액을 구분으로 좁힌다.
    # 다른 source의 전역 sales metric 해석에는 영향을 주지 않는다.
    compact_query = re.sub(r"\s+", "", str(query or ""))
    is_trans_doc_sales_amount = (
        _current_table_trans_doc_direction(query) == "sales"
        and any(term in compact_query for term in ("매출금액", "출고금액"))
    )
    is_trans_doc_directional_time_aggregate = (
        any(key in {"month", "day", "weekday"} for key, _label, _aliases in requested_dimensions)
        and any(term in compact_query for term in ("매입", "입고", "매출", "출고"))
        and any(term in compact_query for term in ("집계", "합계"))
    )
    if source_is_trans_doc and (is_trans_doc_sales_amount or is_trans_doc_directional_time_aggregate):
        metrics = ["transaction_amount"]
    # A real numeric source column is the strongest interpretation for a
    # current-table rank request.  Do this before inferred grouping so a
    # metric such as "관련제품수" is not mistaken for a product dimension.
    exact_rank_column = _find_common_top_numeric_column(df, query) if isinstance(df, pd.DataFrame) else ""
    semantic_rank_target = _current_table_has_rank_dimension_target(query)
    source_metric = _current_table_source_metric_hint(source_action, df, source_meta, query)
    if not metrics and source_metric and (
        _is_product_top_request(query) or len(requested_dimensions) == 1
    ):
        # 질문이 지표를 생략한 경우에도 원본 action과 실제 컬럼이 함께 하나의
        # 공식 지표를 확정할 때만 이를 재사용한다.
        metrics.append(source_metric)
    groupings = [key for key, _label, _aliases in requested_dimensions]
    ambiguous_staff = (
        classify_current_table_followup_intent(query) == "llm_analysis"
        and "담당자" in compact_query
        and not any(key in {"order_vendor_staff", "manufacturer_staff"} for key in groupings)
        and isinstance(df, pd.DataFrame)
        and sum(str(column).endswith("담당자") for column in df.columns) > 1
    )
    if not groupings and (not exact_rank_column or semantic_rank_target) and len(metrics) == 1:
        inferred_grouping = _current_table_requested_grouping(query, metrics[0], source_action)
        if inferred_grouping:
            groupings.append(inferred_grouping)
    unresolved_dimension = ""
    unresolved_metric = ""
    if classify_current_table_followup_intent(query) == "llm_analysis" or (source_is_trans_doc and not metrics):
        unresolved_dimension, unresolved_metric = _current_table_unresolved_request_labels(
            query,
            metrics=metrics,
            groupings=groupings,
            kind=kind,
            source_dimension_aliases=source_dimension_aliases,
        )
        # The source name can precede a real time dimension in an interpretive
        # request ("현재표 거래명세서 일자별 분석"). It is not an unknown
        # DataFrame column when this current table is already transaction docs.
        if source_is_trans_doc and unresolved_dimension in {"거래명세서", "거래명세서공통"}:
            unresolved_dimension = ""
    return {
        "requested_metrics": metrics,
        "requested_groupings": groupings,
        "requested_metric": metrics[0] if len(metrics) == 1 else "",
        "requested_grouping": groupings[0] if len(groupings) == 1 else "",
        "exact_rank_column": exact_rank_column,
        "requested_dimensions": requested_dimensions,
        "unresolved_dimension_label": unresolved_dimension,
        "unresolved_metric_label": unresolved_metric,
        "ambiguous_staff_dimension": ambiguous_staff,
    }


def _current_table_requested_grouping(query: str, metric: str, source_action: str = "") -> str:
    requested = _requested_current_table_dimensions(query)
    if len(requested) == 1:
        return requested[0][0]

    # "재고부족 품목 TOP"은 문장상 "품목별"이 생략됐어도 제품 단위
    # 부족 순위를 요구한다. 일반 제품 단어만으로 차원을 추정하지 않는다.
    compact = re.sub(r"\s+", "", str(query or ""))
    rank_request = any(marker in compact for marker in ("TOP", "top", "상위", "1위", "최고", "가장많은", "가장큰"))
    if rank_request and "요일" in compact:
        day_only_text = compact.replace("요일별", "").replace("요일", "")
        if not any(marker in day_only_text for marker in ("일자", "날짜", "일별")):
            return "weekday"
    if rank_request and any(marker in compact for marker in ("일자", "날짜", "일별")):
        return "day"
    # An exact numeric field named 부족제품수 is a count on the source row;
    # its embedded 제품 is not a request to regroup by product.
    shortage_dimension_text = compact.replace("부족제품수", "")
    if metric == "shortage" and any(word in shortage_dimension_text for word in ("제품", "품목")):
        return "product"
    if metric == "shortage" and "부족제품수" not in compact and any(word in compact for word in ("TOP", "top", "상위")):
        return "product"
    if metric == "sales" and _is_product_top_request(query):
        return "product"
    return ""


def _looks_like_formatted_amount(value: Any) -> bool:
    """Detect a money-formatted value in a product-name output without flagging normal codes/names."""
    if value is None or pd.isna(value):
        return False
    text = str(value).strip()
    return bool(re.fullmatch(r"[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)\.\d{2}", text))


def _current_table_result_contract_error(
    df: Any,
    capability: dict[str, Any],
    *,
    source_kind: str = "",
) -> str:
    """Return a stable reason when a metric/grouping result cannot be delivered safely."""
    if not capability.get("requires_result_contract"):
        return ""
    if not isinstance(df, pd.DataFrame) or df.empty:
        return ""

    grouping = str(capability.get("requested_grouping") or "")
    metric = str(capability.get("requested_metric") or "")
    dimension_aliases = next(
        (aliases for key, _label, _phrases, aliases in _CURRENT_TABLE_DIMENSION_SPECS if key == grouping),
        (),
    )
    if not _current_table_dimension_columns(df, dimension_aliases):
        return "result_grouping_missing"
    metric_columns = _current_table_metric_columns(df, metric)
    # 거래명세서 공통 handler는 매입/입고 방향을 먼저 원본 행에서 필터한 뒤
    # 기존 계약대로 결과 합계를 "거래금액" 열로 표시한다. 이 경우에는
    # 표시 열이 거래금액이어도 요청한 매입/입고 금액의 결과 계약을 충족한다.
    if (
        not metric_columns
        and source_kind == "trans_doc"
        and metric == "purchase_amount"
    ):
        metric_columns = _current_table_metric_columns(df, "transaction_amount")
    if not metric_columns:
        return "result_metric_missing"

    if grouping == "product":
        product_code_cols = _current_table_dimension_columns(df, ("제품코드", "품목코드", "상품코드"))
        product_name_cols = _current_table_dimension_columns(df, ("제품명", "품목명", "상품명"))
        if not product_code_cols and not product_name_cols:
            return "result_product_missing"
        product_key = product_code_cols[0] if product_code_cols else product_name_cols[0]
        if df[product_key].astype(str).str.strip().duplicated().any():
            return "result_product_grain_mismatch"
        if product_name_cols and df[product_name_cols[0]].map(_looks_like_formatted_amount).any():
            return "result_product_name_metric_contamination"
        if product_code_cols and product_name_cols:
            mapping_counts = (
                df[[product_code_cols[0], product_name_cols[0]]]
                .dropna(subset=[product_code_cols[0]])
                .groupby(product_code_cols[0], dropna=False)[product_name_cols[0]]
                .nunique(dropna=True)
            )
            if (mapping_counts > 1).any():
                return "result_product_code_name_mapping_mismatch"
    return ""


def _current_table_followup_capability(
    *,
    df: pd.DataFrame,
    query: str,
    source_action: str,
    kind: str,
    source_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    intent = _current_table_followup_intent(query, source_action, df, source_meta)
    metrics = intent["requested_metrics"]
    groupings = intent["requested_groupings"]
    metric = intent["requested_metric"]
    grouping = intent["requested_grouping"]
    requested = intent["requested_dimensions"]
    unresolved_dimension = str(intent.get("unresolved_dimension_label") or "")
    unresolved_metric = str(intent.get("unresolved_metric_label") or "")
    if intent.get("ambiguous_staff_dimension"):
        return {
            "status": "input_required",
            "issue_codes": ["ambiguous_staff_dimension"],
            "available_columns": [str(column) for column in df.columns if str(column).endswith("담당자")],
            "missing_columns": [],
            "requested_metric": "",
            "requested_grouping": "",
        }
    missing_columns: list[str] = []
    available_columns: list[str] = []
    requested_date_label = _requested_current_table_date_label(query)
    for grouping_key, label, aliases in requested:
        resolved = _resolve_current_table_dimension_column(
            df,
            grouping=grouping_key,
            kind=kind,
            query=query,
        )
        if resolved:
            available_columns.append(resolved)
        else:
            missing_columns.append(
                requested_date_label
                if grouping_key in {"month", "day", "weekday"} and requested_date_label
                else label
            )

    exact_rank_column = str(intent.get("exact_rank_column") or "")
    resolved_metric = exact_rank_column or _resolve_current_table_metric_column(df, metric, kind)
    metric_columns = [resolved_metric] if resolved_metric else []
    semantic_filter = _requested_source_semantic_filter(kind, query)
    if semantic_filter:
        semantic_aliases = _CURRENT_TABLE_SOURCE_SEMANTIC_FILTER_ALIASES[kind][semantic_filter]
        semantic_columns = _current_table_dimension_columns(df, semantic_aliases)
        if semantic_columns:
            available_columns.extend(semantic_columns)
        else:
            missing_columns.append("상세합계일치")
    if kind == "trans_doc" and _current_table_trans_doc_direction(query):
        type_column = _resolve_current_table_column(
            df,
            ("거래명세서구분명", "거래명세서구분", "Rd13_Trans_Di"),
        )
        if type_column:
            available_columns.append(type_column)
        else:
            missing_columns.append("거래명세서구분")
    base = {
        "requested_metrics": metrics,
        "requested_groupings": groupings,
        "requested_metric": metric,
        "requested_grouping": grouping,
        "missing_columns": missing_columns,
        "available_columns": available_columns,
        "metric_columns": metric_columns,
        "issue_codes": [],
    }
    if unresolved_dimension:
        missing_columns.append(unresolved_dimension)
    if unresolved_metric:
        missing_columns.append(unresolved_metric)
    if missing_columns:
        return {
            **base,
            "missing_columns": list(dict.fromkeys(missing_columns)),
            "status": "column_unavailable",
            "requires_result_contract": bool(metric and grouping),
        }
    compact_query = re.sub(r"\s+", "", str(query or ""))
    if (
        any(token in compact_query for token in ("판정결과", "추세판정"))
        and any(token in compact_query for token in ("TOP", "top", "상위"))
        and not grouping
    ):
        return {
            **base,
            "status": "unsupported",
            "requires_result_contract": False,
            "issue_codes": ["filter_grouping_required"],
        }
    if len(metrics) > 1 or len(groupings) > 1:
        return {
            **base,
            "status": "unsupported",
            "requires_result_contract": False,
            "issue_codes": ["multiple_metric_or_grouping_unsupported"],
        }
    if metric == "stock":
        return {
            **base,
            "status": "unsupported",
            "requires_result_contract": False,
            "issue_codes": ["stock_metric_undefined"],
        }
    # A requested metric must be present even when the question does not name a
    # grouping. Otherwise a generic TOP path could silently rank another value.
    metric_missing = bool(metric and not metric_columns)
    if metric_missing:
        return {
            **base,
            "status": "column_unavailable",
            "missing_columns": [_current_table_metric_label(metric)],
            "metric_columns": [],
            "requires_result_contract": True,
        }

    if grouping == "frequency_grade":
        frequency_column = _resolve_current_table_dimension_column(
            df,
            grouping=grouping,
            kind=kind,
            query=query,
        )
        frequency_values = (
            df[frequency_column].fillna("").astype(str).str.strip()
            if frequency_column
            else pd.Series(dtype="object")
        )
        # The common grouping contract intentionally aggregates only approved
        # A~F/X projection grades. Snapshot-unavailable labels must not become
        # a fabricated business bucket or an empty success table.
        if not frequency_values.isin(EXTENDED_FREQUENCY_PROJECTION_GRADES).any():
            return {
                **base,
                "status": "no_data",
                "issue_codes": ["frequency_projection_grades_unavailable"],
                "requires_result_contract": bool(metric and grouping),
            }

    if requested and not any(
        df[column].notna().astype(bool).any()
        and df[column].astype(str).str.strip().replace({"nan": "", "None": "", "<NA>": ""}).ne("").any()
        for column in available_columns
    ):
        return {
            **base,
            "status": "no_data",
            "requires_result_contract": bool(metric and grouping),
        }

    if (
        kind == "analytics_kpi"
        and metric
        and grouping
        and grouping not in _CURRENT_TABLE_METRIC_GROUPING_SUPPORT.get(metric, frozenset())
    ):
        return {
            **base,
            "status": "unsupported",
            "requires_result_contract": True,
        }

    if kind in {"sales_detail", "purchase_detail"} and len(requested) > 1:
        return {
            **base,
            "status": "unsupported",
            "requested_grouping": "",
            "requires_result_contract": False,
        }

    return {
        **base,
        "status": "success",
        "requires_result_contract": bool(metric and grouping),
    }


def _current_table_source_limit_contract(
    df: pd.DataFrame,
    source_meta: dict[str, Any] | None,
) -> dict[str, Any]:
    """Expose a verified source cap without treating a capped table as complete."""
    if not isinstance(source_meta, dict):
        return {}

    def _positive_int(value: Any) -> int:
        try:
            return max(0, int(value or 0))
        except (TypeError, ValueError):
            return 0

    expected_rows = _positive_int(
        source_meta.get("expected_rows")
        or source_meta.get("row_count_total_for_analysis")
        or source_meta.get("analysis_row_count")
    )
    limit_rows = _positive_int(
        source_meta.get("applied_download_limit_rows")
        or source_meta.get("download_limit_rows")
    )
    prepared_rows = int(len(df))
    limited = bool(
        source_meta.get("limit_hit") is True
        and limit_rows > 0
        and prepared_rows == limit_rows
        and expected_rows > prepared_rows
    )
    if not limited:
        return {}

    return {
        "analysis_scope": "limited_source",
        "analysis_scope_label": (
            f"조회된 최대 {prepared_rows:,}건 기준 (전체 예상 {expected_rows:,}건)"
        ),
        "source_limit_hit": True,
        "source_limit_rows": limit_rows,
        "source_expected_rows": expected_rows,
    }


def build_current_table_interpretive_facts(
    *,
    df: pd.DataFrame,
    query: str,
    source_action: str,
    source_meta: dict[str, Any] | None = None,
    max_rows: int = 100,
) -> dict[str, Any]:
    """Build the exact, compact facts an LLM may interpret for a current-table analysis.

    Explicit dimension/metric requests retain their exact aggregation contract.
    Other interpretations scan safe detail rows and deliver bounded statistics.
    """
    if not isinstance(df, pd.DataFrame) or df.empty:
        return {"status": "no_data", "facts": [], "available_columns": []}

    if str(source_action or "").strip() == "제품정보 조회":
        from app.services.snapshot_product_information_service import project_product_information_frame_for_viewer
        df = project_product_information_frame_for_viewer(df)

    kind = detect_current_table_kind(source_action)
    capability = _current_table_followup_capability(
        df=df,
        query=query,
        source_action=source_action,
        kind=kind,
        source_meta=source_meta,
    )
    metric = str(capability.get("requested_metric") or "")
    grouping = str(capability.get("requested_grouping") or "")

    if capability.get("status") == "column_unavailable":
        return {
            "status": "column_unavailable",
            "capability": capability,
            "facts": [],
            "available_columns": [str(column) for column in df.columns],
        }

    if not metric or not grouping:
        if capability.get("status") != "success":
            return {"status": capability.get("status"), "capability": capability, "facts": []}
        detail_mask = pd.Series(True, index=df.index, dtype="bool")
        if kind == "inventory":
            product_column = _resolve_current_table_column(df, ("제품명", "품목명", "상품명"))
            detail_mask = inventory_detail_row_mask(df, product_column=product_column)
            location_column = _resolve_current_table_column(df, ("재고위치명",))
            if location_column:
                detail_mask &= ~df[location_column].astype("string").eq("제품 합계").fillna(False)
        elif kind == "trans_doc":
            detail_mask, _ = _current_table_trans_doc_direction_mask(df, query)
        if grouping == "frequency_grade":
            grade_column = _resolve_current_table_dimension_column(
                df, grouping=grouping, kind=kind, query=query,
            )
            detail_mask &= df[grade_column].fillna("").astype(str).str.strip().isin(
                EXTENDED_FREQUENCY_PROJECTION_GRADES
            )
        detail = df.loc[detail_mask].reset_index(drop=True)
        if detail.empty:
            return {"status": "no_data", "capability": capability, "facts": []}
        facts_detail, group_column, date_source_column = _current_table_time_grouping_facts_frame(
            detail,
            grouping=grouping,
            kind=kind,
            query=query,
        ) if grouping else (detail, "", "")
        whole = build_whole_table_facts(
            facts_detail,
            action=source_action,
            query=query,
            group_column=group_column or "",
        )
        if grouping and group_column and not whole.get("group_column"):
            return {
                "status": "column_unavailable",
                "capability": {**capability, "missing_columns": [group_column]},
                "facts": [],
                "available_columns": [str(column) for column in df.columns],
            }
        return {"status": "success", "capability": capability,
                "whole_table_facts": whole, "input_row_count": len(df),
                "source_row_count": len(detail), "excluded_summary_row_count": int((~detail_mask).sum()),
                "fact_row_count": whole.get("group_count", 0), "facts": [],
                "date_source_column": date_source_column,
                **_current_table_source_limit_contract(df, source_meta)}
    if capability.get("status") != "success":
        return {
            "status": str(capability.get("status") or "unsupported"),
            "capability": capability,
            "facts": [],
            "available_columns": [str(column) for column in df.columns],
        }

    facts_source_df, group_column, date_source_column = _current_table_time_grouping_facts_frame(
        df,
        grouping=grouping,
        kind=kind,
        query=query,
    )
    metric_column = _resolve_current_table_metric_column(df, metric, kind)
    if not group_column or not metric_column:
        missing_columns = list((capability.get("missing_columns") or []))
        if not group_column:
            missing_columns.append(
                next(
                    (label for key, label, _phrases, _aliases in _CURRENT_TABLE_DIMENSION_SPECS if key == grouping),
                    grouping,
                )
            )
        if not metric_column:
            missing_columns.append(_current_table_metric_label(metric) or metric)
        return {
            "status": "column_unavailable",
            "capability": {**capability, "missing_columns": list(dict.fromkeys(missing_columns))},
            "facts": [],
            "available_columns": [str(column) for column in df.columns],
        }

    detail_mask = pd.Series(True, index=df.index, dtype="bool")
    if kind == "inventory":
        product_column = _resolve_current_table_column(df, ("제품명", "품목명", "상품명"))
        detail_mask = inventory_detail_row_mask(df, product_column=product_column)
    elif kind == "trans_doc":
        detail_mask, _type_column = _current_table_trans_doc_direction_mask(df, query)
    if grouping == "frequency_grade":
        grade_column = _resolve_current_table_dimension_column(
            df, grouping=grouping, kind=kind, query=query,
        )
        detail_mask &= df[grade_column].fillna("").astype(str).str.strip().isin(
            EXTENDED_FREQUENCY_PROJECTION_GRADES
        )

    detail_df = facts_source_df.loc[detail_mask]
    work = pd.DataFrame(
        {
            group_column: detail_df[group_column].astype("string").fillna("").str.strip(),
            metric_column: pd.to_numeric(
                detail_df[metric_column].astype("string").str.replace(",", "", regex=False),
                errors="coerce",
            ).fillna(0),
        }
    )
    work[group_column] = work[group_column].mask(work[group_column].eq(""), "미지정")
    facts_df = (
        work.groupby(group_column, dropna=False, as_index=False)
        .agg(**{metric_column: (metric_column, "sum"), "행수": (metric_column, "size")})
        .sort_values([metric_column, group_column], ascending=[False, True], kind="mergesort")
        .reset_index(drop=True)
    )
    max_fact_rows = max(1, int(max_rows))
    facts_compacted = len(facts_df) > max_fact_rows
    if facts_compacted:
        explicit_row_count = max(0, max_fact_rows - 1)
        explicit_facts = facts_df.head(explicit_row_count).copy()
        remainder = facts_df.iloc[explicit_row_count:]
        summary_bucket = {
            group_column: "기타합산",
            metric_column: float(remainder[metric_column].sum()),
            "행수": int(remainder["행수"].sum()),
            "kind": "summary_bucket",
            "label": "기타합산",
        }
        limited_facts = [
            {**row, "kind": "group"}
            for row in explicit_facts.to_dict(orient="records")
        ] + [summary_bucket]
    else:
        limited_facts = [
            {**row, "kind": "group"}
            for row in facts_df.to_dict(orient="records")
        ]

    metric_total = float(facts_df[metric_column].sum())
    metric_ratio_available = not math.isclose(metric_total, 0.0, rel_tol=0.0, abs_tol=1e-12)
    for row in limited_facts:
        row["비율"] = (
            float(row.get(metric_column) or 0) / metric_total * 100.0
            if metric_ratio_available
            else None
        )
    metric_ratio_total = (
        float(sum(float(row.get("비율") or 0) for row in limited_facts))
        if metric_ratio_available
        else None
    )
    facts_value_total = float(
        sum(float(row.get(metric_column) or 0) for row in limited_facts)
    )
    if (
        not math.isclose(metric_total, facts_value_total, rel_tol=0.0, abs_tol=1e-9)
        or (
            metric_ratio_available
            and not math.isclose(float(metric_ratio_total or 0), 100.0, rel_tol=0.0, abs_tol=1e-9)
        )
    ):
        return {
            "status": "integrity_error",
            "capability": capability,
            "facts": [],
            "available_columns": [str(column) for column in df.columns],
        }
    source_limit_contract = _current_table_source_limit_contract(df, source_meta)
    return {
        "status": "success",
        "capability": capability,
        "grouping": grouping,
        "grouping_label": next(
            (label for key, label, _phrases, _aliases in _CURRENT_TABLE_DIMENSION_SPECS if key == grouping),
            group_column,
        ),
        "metric": metric,
        "metric_label": _current_table_metric_label_for_query(metric, source_action, query) or metric_column,
        "group_column": group_column,
        "metric_column": metric_column,
        "input_row_count": int(len(df)),
        "source_row_count": int(len(detail_df)),
        "excluded_summary_row_count": int((~detail_mask).sum()),
        "fact_row_count": int(len(facts_df)),
        "metric_total": metric_total,
        "facts_value_total": facts_value_total,
        "metric_ratio_available": metric_ratio_available,
        "metric_ratio_total": metric_ratio_total,
        "facts": limited_facts,
        "facts_truncated": facts_compacted,
        "facts_compacted": facts_compacted,
        "summary_bucket_label": "기타합산" if facts_compacted else "",
        "available_columns": [str(column) for column in df.columns],
        "date_source_column": date_source_column,
        **source_limit_contract,
    }


def _current_table_exact_filter_value(df: pd.DataFrame, column: str, query: str) -> str:
    """Return one exact, maximal judgement value mentioned by the user."""
    compact = re.sub(r"\s+", "", str(query or ""))
    values = [
        str(value).strip()
        for value in df[column].dropna().astype("string").tolist()
        if str(value).strip() and str(value).strip().lower() not in {"nan", "none", "<na>"}
    ]
    unique_values = list(dict.fromkeys(values))
    matches = [value for value in unique_values if re.sub(r"\s+", "", value) in compact]
    maximal = [
        value for value in matches
        if not any(
            value != other
            and re.sub(r"\s+", "", value) in re.sub(r"\s+", "", other)
            for other in matches
        )
    ]
    return maximal[0] if len(maximal) == 1 else ""


def _has_unlabeled_judgement_value(query: str) -> bool:
    compact = re.sub(r"\s+", "", str(query or ""))
    return any(
        re.sub(r"\s+", "", value) in compact
        for value in ("감소", "안정", "증가", "신규/증가", "자료부족", "반품주의")
    )


def _current_table_product_top_filter(
    *,
    df: pd.DataFrame,
    query: str,
    source_action: str,
    source_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Apply a canonical trend-judgement filter before an analytics product TOP."""
    result = {
        "df": df,
        "status": "success",
        "filter_column": "",
        "filter_value": "",
        "missing_columns": [],
        "issue_codes": [],
    }
    if (
        _current_table_source_metric_hint(source_action, df, source_meta) != "sales"
        or not _is_product_top_request(query)
    ):
        return result

    compact = re.sub(r"\s+", "", str(query or ""))

    explicit_columns = []
    explicit_label = ""
    if "판정결과" in compact:
        explicit_columns = _current_table_dimension_columns(df, ("판정결과",))
        explicit_label = "판정결과"
    elif "추세판정" in compact:
        explicit_columns = _current_table_dimension_columns(df, ("추세판정",))
        explicit_label = "추세판정"

    if explicit_label and not explicit_columns:
        return {
            **result,
            "status": "column_unavailable",
            "missing_columns": [explicit_label],
            "issue_codes": ["filter_column_missing"],
        }

    judgement_columns = explicit_columns
    if not explicit_label:
        judgement_columns = [
            column
            for column in _current_table_dimension_columns(df, ("추세판정", "판정결과"))
            if _current_table_exact_filter_value(df, column, query)
        ]
        if not judgement_columns:
            if not _has_unlabeled_judgement_value(query):
                return result
            return {
                **result,
                "status": "unsupported",
                "issue_codes": ["filter_value_not_found"],
            }
    if len(judgement_columns) != 1:
        return {
            **result,
            "status": "unsupported" if judgement_columns else "column_unavailable",
            "missing_columns": ([] if judgement_columns else [explicit_label or "판정 컬럼"]),
            "issue_codes": ["filter_column_ambiguous" if judgement_columns else "filter_column_missing"],
        }

    column = judgement_columns[0]
    filter_value = _current_table_exact_filter_value(df, column, query)
    if not filter_value:
        return {
            **result,
            "status": "unsupported",
            "issue_codes": ["filter_value_ambiguous_or_missing"],
        }
    filtered = df[df[column].astype("string").str.strip().eq(filter_value)].copy()
    return {
        **result,
        "df": filtered,
        "status": "no_data" if filtered.empty else "success",
        "filter_column": column,
        "filter_value": filter_value,
    }



def _current_followup_kind_label(kind: str, source_action: str) -> str:
    label_map = {
        "validation": "검증",
        "monthly_stock": "월집계",
        "inventory": "제품재고현황",
        "stock_ledger": "제품수불현황",
        "sales_detail": "출고명세",
        "purchase_detail": "입고명세",
        "expected_inbound": "입고예정",
        "tax_doc": "세금계산서 공통",
        "trans_doc": "거래명세서 공통",
        "analytics_kpi": "분석/KPI",
    }
    return label_map.get(kind, str(source_action or "현재표"))


def _current_followup_hint(kind: str) -> str:
    hint_map = {
        "validation": (
            "검증 현재표에서는 불일치/일치/거래처별/제품별/월별 검증 요약처럼 "
            "검증 결과에 포함된 컬럼 기준의 후속분석을 사용해 주세요."
        ),
        "monthly_stock": (
            "월집계 현재표에서는 월별/제품별/재고위치별/입고수량/출고수량/재고수량 "
            "기준 후속분석을 사용해 주세요."
        ),
        "inventory": (
            "제품재고현황 현재표에서는 제품별/제조사별/재고위치별/재고수량/0 이하/0 이상 "
            "기준 후속분석을 사용해 주세요."
        ),
        "stock_ledger": (
            "제품수불현황 현재표에서는 일자별/월별/입고수량/출고수량/재고수량 "
            "기준 후속분석을 사용해 주세요."
        ),
        "sales_detail": (
            "출고명세 현재표에서는 거래처별/제품별/영업사원별/일자별/월별 매출금액, "
            "출고수량, 매출횟수 후속분석을 사용해 주세요. 매입/입고 분석은 입고명세 조회 후 실행해야 합니다."
        ),
        "purchase_detail": (
            "입고명세 현재표에서는 거래처별/매입처별/제품별/일자별/월별 매입금액, "
            "입고수량, 입고횟수 후속분석을 사용해 주세요. 매출/출고 분석은 출고명세 조회 후 실행해야 합니다."
        ),
        "tax_doc": (
            "세금계산서 공통 현재표에서는 거래처별/일자별/월별/세금계산서구분별 계산서금액 "
            "후속분석을 사용해 주세요. 제품별 분석은 입고명세 또는 출고명세 조회 후 실행해야 합니다."
        ),
        "trans_doc": (
            "거래명세서 공통 현재표에서는 거래처별/일자별/월별/거래명세서구분별 거래금액 "
            "후속분석을 사용해 주세요. 제품별/입고수량/출고수량 분석은 입고명세 또는 출고명세 조회 후 실행해야 합니다."
        ),
        "analytics_kpi": (
            "분석/KPI 현재표에서는 추세판정별/예상등급별/부족등급별/제조사별/거래처별 등 "
            "현재 분석표에 포함된 컬럼 기준의 후속분석을 사용해 주세요."
        ),
    }
    return hint_map.get(kind, "현재표 원본 action에 맞는 후속분석 질문을 사용해 주세요.")


def _push_dispatch_notice(
    *,
    helpers: dict[str, Callable[..., Any]],
    title: str,
    action: str,
    message: str,
    query_summary: str,
    source_query: str,
    extra_meta: dict[str, Any] | None = None,
) -> bool:
    push_notice = helpers.get("push_notice")
    if not callable(push_notice):
        return False
    return bool(
        push_notice(
            title=title,
            action=action,
            message=message,
            query_summary=query_summary,
            source_query=source_query,
            extra_meta=extra_meta,
        )
    )


def _known_action_handlers() -> dict[str, Callable[..., Any]]:
    return {
        "validation": handle_validation_followup,
        "monthly_stock": handle_monthly_stock_followup,
        "inventory": handle_inventory_followup,
        "stock_ledger": handle_stock_ledger_followup,
        "sales_detail": handle_sales_detail_followup,
        "purchase_detail": handle_purchase_detail_followup,
        "order": handle_order_followup,
        "expected_inbound": handle_order_followup,
        "tax_doc": handle_tax_doc_followup,
        "trans_doc": handle_trans_doc_followup,
        "analytics_kpi": handle_analytics_kpi_followup,
    }


def handle_current_table_followup_by_action(
    *,
    df: pd.DataFrame,
    query: str,
    top_n: int,
    table_key: str,
    source_action: str,
    helpers: dict[str, Callable[..., Any]],
    log: Any,
    source_meta: dict[str, Any] | None = None,
) -> bool:
    """
    현재표 후속질문을 원본 action 기준으로 먼저 처리한다.

    True  = action 전용 handler가 처리 완료 또는 notice 표시 완료
    False = generic/legacy 처리 가능

    중요:
    - source_action으로 kind가 확정된 경우에는 다른 action의 legacy 로직으로 넘기지 않는다.
    - handler가 False를 반환하거나 예외가 나도 사용자에게 notice를 표시해서
      질문에 답 없이 끝나는 일을 막는다.
    """
    from app.services.erp_table_query_service import scoped_action, allow_result
    if scoped_action(source_action) or (source_meta or {}).get("query_scope"):
        meta = source_meta or {}
        authorized = (allow_result(source_action, meta) and len(df) == meta.get("row_count_total")
                      and meta.get("action", source_action) == source_action
                      and meta.get("table_key", table_key) == table_key)
        status = "unsupported"
        if not authorized:
            message, status = "전체 조회자료 또는 조회 당시 권한을 확인할 수 없습니다.", "source_unavailable"
        elif re.fullmatch(r"(?:현재\s*표\s*)?(?:전체\s*)?(?:건수|행수|몇\s*건)(?:\s*알려줘)?[?\s]*", query.strip()):
            count = meta.get("turnover_result_rows", len(df)) if meta.get("turnover_detail") else len(df)
            message, status = f"현재표의 전체 행수는 {count:,}건입니다.", "success"
        elif source_action == "발주·입고 비교" and meta.get("full_source_verified") is True:
            from app.services.order_inbound_comparison_nlq import followup
            from app.ui.chat_middleware import st
            try:
                state = st.session_state
                cached = state.get("__sims_comparison_input")
                evidence = None
                if (cached and table_key == state.get("__sims_current_table_source_key")
                        and cached[:3] == (table_key, meta["query_scope"], state.get("current_room"))):
                    evidence = cached[3]
                frame, summary, display = followup(query, df, evidence=evidence)
                return bool(helpers["push_table"](
                    title=query, action=source_action, df=frame, query_summary=summary,
                    source_query=query, source_rows=len(df), source_table_key=table_key,
                    display_limit=300, extra_meta=dict(display, query_scope=meta["query_scope"],
                        source_room_id=meta.get("source_room_id") or meta.get("room_id"),
                        full_source_verified=True, source_call_count=0)))
            except ValueError as exc:
                message = str(exc)
        elif source_action in ("매출처 회전일보고서", "매입처 회전일보고서") and meta.get("full_source_verified") is True:
            from app.services.vendor_turnover_nlq import followup
            from app.ui.chat_middleware import push_sims_result_to_chat
            try:
                result = followup(query, df, meta)
                return push_sims_result_to_chat(result, source_action) is not None
            except (ValueError, PermissionError) as exc:
                message = str(exc)
                status = "source_unavailable" if isinstance(exc, PermissionError) else "unsupported"
        elif source_action in ("매출처 잔고내역서", "매입처 잔고내역서") and meta.get("full_source_verified") is True:
            from app.services.vendor_balance_nlq import effective_detail, normalize_result_request, project, snapshot_request
            try:
                raw = normalize_result_request(query)
                raw = re.sub(r"잔고\s+(있는|없는)", r"잔고가 \1", raw)
                scalar = re.fullmatch(r"(매출금액|매입금액|(?:기말)?장부잔고|(?:기말)?실잔고|(?:기말)?에누리잔고)\s*합계(?:는)?", raw)
                difference = re.fullmatch(r"(?:장부잔고\s*(?:와)?\s*실잔고|장부와?\s*실(?:의)?)\s*차이(?:는)?", raw)
                field = "기말에누리잔고" if difference else scalar[1] if scalar else None
                if field and field in {"장부잔고", "실잔고", "에누리잔고"}:
                    field = "기말" + field
                if re.fullmatch(r"(?:excel|엑셀)(?:로)?\s*(?:저장|다운로드)(?:해줘)?", raw, re.I):
                    if not allow_result(source_action, meta, export=True):
                        raise PermissionError
                    message, status = "현재 결과 카드의 Excel 다운로드를 누르면 화면 표시분이 아닌 해당 결과 전체를 받습니다.", "success"
                elif re.fullmatch(r"장부재고\s*와?\s*실재고\s*차이(?:는)?", raw):
                    message = "현재표는 재고가 아닌 잔고내역서입니다. '현재표 장부잔고와 실잔고 차이'로 확인해 주세요."
                    status = "input_required"
                elif re.fullmatch(r"전체\s*합계", raw):
                    from app.services.vendor_balance import aggregate
                    total = {}
                    label = "매출" if source_action.startswith("매출") else "매입"
                    fields = [("이월장부잔고", "이월 장부잔고"), ("합계금액", label + "금액"),
                              ("입출금합계", "입금합계" if label == "매출" else "출금합계"),
                              ("기말장부잔고", "기말 장부잔고"), ("기말실잔고", "기말 실잔고"),
                              ("기말에누리잔고", "기말 에누리잔고")]
                    # Export labels differ from calculation labels, so normalize before aggregating.
                    if not df.empty:
                        summary_source = df
                        if "거래처코드" not in df and meta.get("balance_query_id"):
                            from app.sims.views.vendor_balance_views import selected_panel_vendors
                            summary_source = selected_panel_vendors("sales" if label == "매출" else "purchase",
                                meta["query_scope"], meta["source_room_id"], meta["balance_query_id"], meta["balance_condition"])
                        normalized = summary_source.astype(object).where(summary_source.notna(), None).rename(columns={label+"금액": "합계금액",
                            ("입금합계" if label=="매출" else "출금합계"): "입출금합계"})
                        total = aggregate(normalized, "전체").iloc[0]
                    message = "\n".join(f"- {name}: " + ("미검증 포함" if total.get(key) is None
                                           else f"{int(total[key]):,}원") for key, name in fields)
                    status = "success"
                elif field and field in df:
                    series = df[field]
                    value = "미검증 포함" if series.isna().any() else f"{sum(series):,}원"
                    message, status = f"{field} 합계: {value}", "success"
                else:
                    params = meta.get("balance_period") or {}
                    if not meta.get("source_room_id") or not all(params.get(k) for k in ("date_from","date_to","balance_basis","period_mode")):
                        raise ValueError("조회기간을 확인할 수 없는 원본입니다.")
                    side = "sales" if source_action.startswith("매출") else "purchase"
                    source = df
                    if "거래처코드" not in df and meta.get("balance_query_id"):
                        from app.sims.views.vendor_balance_views import selected_panel_vendors
                        source = selected_panel_vendors(side, meta["query_scope"], meta["source_room_id"],
                            meta["balance_query_id"], meta["balance_condition"])
                    view = snapshot_request(raw, source, params, dimension=meta.get("balance_dimension", "거래처별"),
                                            staff_catalog=meta.get("balance_staff_catalog"))
                    result = project(side, source, params, view, meta["query_scope"], meta["source_room_id"])
                    detail = effective_detail(result, {"params": params, "meta": meta}, side,
                                              meta["query_scope"], meta["source_room_id"])
                    return bool(helpers["push_table"](title=query, action=source_action, df=result["df"],
                        query_summary=result["meta"]["query_summary"], source_query=query, source_rows=len(df),
                        source_table_key=table_key, display_limit=300, extra_meta={
                            **{k: result["meta"][k] for k in ("balance_facts","balance_summary","exact_columns",
                                                               "source_room_id","query_scope")},
                            "_balance_detail_source": detail,
                            "balance_dimension": result["meta"]["balance_dimension"],
                            "balance_staff_catalog": detail["meta"]["balance_staff_catalog"],
                            "balance_reference_key": meta.get("balance_result_key", table_key),
                            "balance_period": params,
                            "balance_visible_columns": list(result["df_display"]), "source_call_count": 0}))
            except PermissionError:
                message, status = "원본 조회 권한 또는 대화방을 확인해 주세요.", "source_unavailable"
            except ValueError as exc:
                message = str(exc)
        elif meta.get("full_source_verified") is True and (meta.get("analysis_roles") or {}).get("dimensions"):
            try:
                handle_common_column_group_followup(
                    df=df, query=query, top_n=top_n, table_key=table_key, source_action=source_action,
                    helpers={**helpers, "_exact_roles": meta["analysis_roles"], "_query_scope": meta["query_scope"],
                             "_source_display": meta},
                    log=log)
                return True
            except (ValueError, ArithmeticError) as exc:
                message = str(exc)
        else:
            message = "원본 조회의 분석 기준을 확인할 수 없습니다. 다시 조회해 주세요."
        helpers["push_notice"](title="현재표", action=source_action if authorized else "현재표",
            message=message, query_summary="현재표 조회 범위", source_query=query, source_table_key=table_key,
            source_rows=len(df) if authorized else 0, extra_meta={"source_call_count": 0, "table_created": False,
                "result_status": status, "execution_status": status,
                **({"query_scope": meta["query_scope"]} if authorized else {})})
        return True
    followup_intent = classify_current_table_followup_intent(query)
    kind = detect_current_table_kind(source_action)
    if str(source_action or "").strip() == "제품정보 조회":
        from app.services.snapshot_product_information_service import (
            SENSITIVE_PRODUCT_INFORMATION_COLUMNS,
            project_product_information_frame_for_viewer,
        )

        df = project_product_information_frame_for_viewer(df)
        requested_sensitive = any(
            column in str(query or "") for column in SENSITIVE_PRODUCT_INFORMATION_COLUMNS
        )
        available_sensitive = any(
            column in df.columns for column in SENSITIVE_PRODUCT_INFORMATION_COLUMNS
        )
        if requested_sensitive and not available_sensitive:
            return bool(helpers["push_notice"](
                title="현재표 권한 제한",
                action="현재표 권한 제한",
                message="현재 권한에서 제공되지 않는 제품정보 항목입니다.",
                query_summary="현재표 / 권한 제한 / 제품정보",
                source_query="현재표 제한 항목 요청",
                source_table_key=table_key,
                source_rows=len(df),
                extra_meta={
                    "execution_status": "permission_denied",
                    "result_status": "permission_denied",
                    "source_action": source_action,
                    "source_call_count": 0,
                    "table_created": False,
                    "issue_codes": ["product_information_cost_metric_restricted"],
                },
            ))
    if (
        kind == "generic"
        and isinstance(source_meta, dict)
        and str(source_meta.get("result_metric") or "").strip()
        in _CURRENT_TABLE_METRIC_GROUPING_SUPPORT
    ):
        kind = "analytics_kpi"
    filter_result = _current_table_product_top_filter(
        df=df,
        query=query,
        source_action=source_action,
        source_meta=source_meta,
    )
    dispatch_df = filter_result["df"]
    dispatch_query = str(query or "")
    if filter_result["filter_column"]:
        # The generic analytics handler must not rediscover the already-applied
        # source filter as a second, differently named column filter.
        for token in ("추세판정", "판정결과", filter_result["filter_value"]):
            dispatch_query = dispatch_query.replace(str(token), " ")
    capability = _current_table_followup_capability(
        df=dispatch_df,
        query=query,
        source_action=source_action,
        kind=kind,
        source_meta=source_meta,
    )
    requested_grouping = str(capability.get("requested_grouping") or "")
    if requested_grouping in {"profit_grade", "contribution_grade", "frequency_grade"}:
        actual_group_column = _resolve_current_table_dimension_column(
            dispatch_df,
            grouping=requested_grouping,
            kind=kind,
            query=query,
        )
        if actual_group_column and actual_group_column not in dispatch_query:
            dimension_spec = next(
                (
                    (label, phrases, aliases)
                    for key, label, phrases, aliases in _CURRENT_TABLE_DIMENSION_SPECS
                    if key == requested_grouping
                ),
                None,
            )
            if dimension_spec:
                label, phrases, aliases = dimension_spec
                for legacy in sorted({label, *phrases, *aliases}, key=len, reverse=True):
                    if legacy and legacy in dispatch_query:
                        suffix = next(
                            (value for value in ("분석", "집계", "요약", "기준", "별") if legacy.endswith(value)),
                            "",
                        )
                        dispatch_query = dispatch_query.replace(
                            legacy,
                            actual_group_column + suffix,
                            1,
                        )
                        break
    if filter_result["status"] != "success":
        capability = {
            **capability,
            "status": filter_result["status"],
            "missing_columns": filter_result["missing_columns"],
            "issue_codes": filter_result["issue_codes"],
        }
    capability_meta = {
        "source_action": source_action,
        "source_call_count": 0,
        "requested_metrics": capability["requested_metrics"],
        "requested_groupings": capability["requested_groupings"],
        "requested_metric": capability["requested_metric"],
        "requested_grouping": capability["requested_grouping"],
        "missing_columns": capability["missing_columns"],
        "issue_codes": capability["issue_codes"],
        "filter_column": filter_result["filter_column"] or str(
            (source_meta or {}).get("filter_column") or ""
        ).strip(),
        "filter_value": filter_result["filter_value"] or str(
            (source_meta or {}).get("filter_value") or ""
        ).strip(),
    }
    capability_meta.update(_current_table_source_limit_contract(df, source_meta))

    def _push_table_with_capability(**kwargs: Any) -> bool:
        extra_meta = dict(kwargs.pop("extra_meta", {}) or {})
        result_frame = kwargs.get("df")
        source_total_label = {
            ("purchase_detail", "purchase_amount"): "매입금액",
            ("sales_detail", "sales"): "매출금액",
        }.get((kind, capability["requested_metric"]))
        if (
            source_total_label
            and isinstance(result_frame, pd.DataFrame)
            and "합계금액" in result_frame.columns
            and source_total_label not in result_frame.columns
            and "합계금액" in df.columns
        ):
            kwargs["df"] = result_frame.rename(columns={"합계금액": source_total_label})
        contract_error = _current_table_result_contract_error(
            kwargs.get("df"),
            capability,
            source_kind=kind,
        )
        if contract_error:
            return _push_notice_with_capability(
                title="현재표 결과 계약 불일치",
                action="현재표 결과 계약 불일치",
                message=(
                    "현재표 후속분석 결과가 요청한 지표와 집계 단위를 충족하지 않아 표를 만들지 않았습니다.\n"
                    "다른 지표나 집계 결과로 대신 조회하지 않았습니다."
                ),
                query_summary=f"현재표 / 결과 계약 불일치 / 원본={source_action}",
                source_query=query,
                source_table_key=table_key,
                source_rows=len(df),
                extra_meta={
                    "execution_status": "routing_error",
                    "result_status": "routing_error",
                    "consistency_flags": ["result_contract_mismatch"],
                    "issue_codes": ["result_contract_mismatch", contract_error],
                },
            )
        extra_meta.setdefault("execution_status", "success")
        extra_meta.setdefault("result_status", "success")
        extra_meta.setdefault("result_metric", capability["requested_metric"])
        extra_meta.setdefault("result_grain", capability["requested_grouping"])
        extra_meta.setdefault(
            "intent_validation_status",
            "pass" if capability["requires_result_contract"] else "not_checked",
        )
        extra_meta.setdefault("table_created", True)
        extra_meta.setdefault("issue_codes", [])
        for key, value in capability_meta.items():
            extra_meta.setdefault(key, value)
        scope_label = str(extra_meta.get("analysis_scope_label") or "").strip()
        if scope_label:
            title = str(kwargs.get("title") or "").strip()
            if title and scope_label not in title:
                kwargs["title"] = f"{title} ({scope_label})"
        if filter_result["filter_column"]:
            kwargs["source_query"] = query
            title = str(kwargs.get("title") or "")
            if title.startswith("현재표 제품별"):
                kwargs["title"] = f"{filter_result['filter_column']} ‘{filter_result['filter_value']}’{title[3:]}"
                kwargs["action"] = kwargs["title"]
        kwargs.setdefault("source_table_key", table_key)
        kwargs.setdefault("source_rows", len(df))
        return bool(helpers["push_table"](**kwargs, extra_meta=extra_meta))

    def _push_notice_with_capability(**kwargs: Any) -> bool:
        extra_meta = dict(kwargs.pop("extra_meta", {}) or {})
        status = str(extra_meta.get("execution_status") or capability["status"] or "unsupported")
        extra_meta.setdefault("execution_status", status)
        extra_meta.setdefault("result_status", status)
        extra_meta.setdefault("result_metric", "")
        extra_meta.setdefault("result_grain", "")
        extra_meta.setdefault("intent_validation_status", "not_checked")
        extra_meta.setdefault("table_created", False)
        extra_meta.setdefault("issue_codes", capability["issue_codes"])
        for key, value in capability_meta.items():
            extra_meta.setdefault(key, value)
        kwargs.setdefault("source_table_key", table_key)
        kwargs.setdefault("source_rows", len(df))
        return bool(helpers["push_notice"](**kwargs, extra_meta=extra_meta))

    dispatch_helpers = dict(helpers)
    dispatch_helpers["_requested_grouping"] = capability["requested_grouping"]
    if kind == "order" and requested_grouping == "order_vendor" and capability["status"] == "success":
        dispatch_helpers["_requested_group_column"] = _resolve_current_table_dimension_column(
            dispatch_df, grouping="order_vendor", kind=kind, query=query,
        )
    dispatch_helpers["_is_deterministic_request"] = (
        classify_current_table_followup_intent(query) == "dataframe_table"
    )
    dispatch_helpers["_resolved_date_column"] = _resolve_current_table_dimension_column(
        dispatch_df,
        grouping=requested_grouping,
        kind=kind,
        query=query,
    ) if requested_grouping in {"month", "day", "weekday"} else ""
    source_table_name = str((source_meta or {}).get("source_table") or "").strip().lower()
    if source_table_name == "rddbc070" or "계약단가" in str(source_action or ""):
        # Contract-price columns have no safe implicit sum metric. Literal
        # grouping remains a row/distinct-count operation unless the source
        # later declares an explicit aggregation contract.
        dispatch_helpers["_common_group_count_only"] = True
    dispatch_helpers["push_table"] = _push_table_with_capability
    dispatch_helpers["push_notice"] = _push_notice_with_capability
    handlers = _known_action_handlers()
    handler = handlers.get(kind)
    normalized_query = re.sub(r"\s+", "", str(query or ""))

    if followup_intent == "llm_analysis":
        # 일반/마스터 표의 실제 컬럼(등록자, 수정자, 직책 등)에 대한
        # ``<컬럼>별 분석``은 결정적 집계다. 업무별 분석 계약은 기존
        # 전용 경로에 남겨 두어 의미를 바꾸지 않는다.
        if kind == "generic":
            try:
                if handle_common_column_group_followup(
                    df=df,
                    query=dispatch_query,
                    top_n=top_n,
                    table_key=table_key,
                    source_action=source_action,
                    helpers=dispatch_helpers,
                    log=log,
                ):
                    return True
            except Exception:
                try:
                    log.exception("[chat.followup_table] deterministic generic analysis group failed")
                except Exception:
                    pass
        return False

    source_contract_priority = capability["status"] == "success" and ((
        kind in _CURRENT_TABLE_SOURCE_GROUPING_ALIASES
        and capability["requested_grouping"] in {"month", "day", "weekday", "customer"}
    ) or (
        kind in {"sales_detail", "purchase_detail"}
        and capability["requested_grouping"] == "product"
        and bool(capability["requested_metric"])
    ) or (
        kind == "sales_detail"
        and capability["requested_grouping"] in {"purchase_vendor", "stock_location"}
        and capability["requested_metric"] == "sales"
    ) or (
        bool(_requested_source_semantic_filter(kind, query))
    ))
    if source_contract_priority:
        try:
            if handler(
                df=dispatch_df,
                query=dispatch_query,
                top_n=top_n,
                table_key=table_key,
                source_action=source_action,
                helpers=dispatch_helpers,
                log=log,
            ):
                return True
        except Exception as exc:
            try:
                log.exception("[chat.followup_table] source-contract handler failed kind=%s", kind)
            except Exception:
                pass
            return _push_dispatch_notice(
                helpers=dispatch_helpers,
                title="현재표 source 계약 처리 오류",
                action="현재표 source 계약 처리 오류",
                message="현재표 원본 컬럼 계약 처리 중 오류가 발생했습니다.",
                query_summary=f"현재표 / source 계약 처리 오류 / 원본={source_action}",
                source_query=query,
                extra_meta={
                    "execution_status": "routing_error",
                    "result_status": "routing_error",
                    "issue_codes": ["source_contract_handler_error", type(exc).__name__],
                },
            )
        return _push_dispatch_notice(
            helpers=dispatch_helpers,
            title="현재표 source 계약 미지원",
            action="현재표 source 계약 미지원",
            message="현재표 원본 컬럼 계약에서 요청한 계산을 처리하지 못했습니다.",
            query_summary=f"현재표 / source 계약 미지원 / 원본={source_action}",
            source_query=query,
            extra_meta={
                "execution_status": "unsupported",
                "result_status": "unsupported",
                "issue_codes": ["source_contract_handler_unavailable"],
            },
        )

    # Current-stock product quantity TOP has a fixed product-identifying
    # output contract.  Let the inventory handler consume it before the
    # generic column grouper can reduce the result to quantity-only rows.
    inventory_product_stock_top = (
        kind == "inventory"
        and "재고수량" in normalized_query
        and any(marker in normalized_query for marker in ("제품별", "품목별"))
        and any(marker in normalized_query for marker in ("TOP", "top", "상위"))
    )
    if inventory_product_stock_top:
        try:
            if handler(
                df=df,
                query=query,
                top_n=top_n,
                table_key=table_key,
                source_action=source_action,
                helpers=dispatch_helpers,
                log=log,
            ):
                return True
        except Exception:
            try:
                log.exception("[chat.followup_table] inventory product stock TOP handler failed")
            except Exception:
                pass

    # Exact columns can safely satisfy row ranking, numeric filtering, and
    # literal value filtering regardless of the source action.  Apply this
    # before capability notices so source-specific columns such as 이월수량 or
    # 확정단가 are not rejected as unknown canonical metrics.
    common_rank_direction, _common_rank_limit_value = parse_current_table_rank_request(
        query,
        default_limit=top_n,
    )
    semantic_rank_target = _current_table_has_rank_dimension_target(query)
    semantic_group_rank = bool(
        common_rank_direction
        and (
            capability.get("requested_grouping")
            or semantic_rank_target
            or _requested_source_semantic_filter(kind, query)
            or (
                kind == "analytics_kpi"
                and any(label in normalized_query for label in ("판정결과", "추세판정"))
            )
        )
    )
    try:
        if not semantic_group_rank and handle_common_column_filter_followup(
            df=df,
            query=query,
            top_n=top_n,
            table_key=table_key,
            source_action=source_action,
            helpers=dispatch_helpers,
            log=log,
        ):
            return True
    except Exception:
        try:
            log.exception("[chat.followup_table] exact common filter/rank failed kind=%s", kind)
        except Exception:
            pass

    # Generic/master tables may expose dimensions that are intentionally not
    # part of the global metric/dimension vocabulary.  Let exact existing
    # columns handle literal group/filter/TOP before an unsupported notice,
    # while retaining fail-closed behavior for unknown or canonical metrics.
    normalized_columns = {
        re.sub(r"\s+", "", str(column))
        for column in df.columns
    }
    unresolved_metric_like = any(
        re.search(r"(?:금액|가액|단가|수량|비율|율|건수)$", re.sub(r"\s+", "", str(label)))
        and re.sub(r"\s+", "", str(label)) not in normalized_columns
        for label in capability.get("missing_columns", [])
    )
    group_metric_tail = ""
    group_metric_match = re.search(
        r"별(.+?)(?:집계|분석|현황|요약|조회|보여)",
        normalized_query,
    )
    if group_metric_match:
        group_metric_tail = str(group_metric_match.group(1) or "").strip()
    if (
        group_metric_tail
        and re.search(r"(?:금액|가액|단가|수량|비율|율|건수)$", group_metric_tail)
        and group_metric_tail not in normalized_columns
    ):
        unresolved_metric_like = True
    literal_precedence = (
        kind == "generic"
        and capability["status"] in {"unsupported", "column_unavailable"}
        and not capability.get("requested_metrics")
        and "multiple_metric_or_grouping_unsupported" not in capability.get("issue_codes", [])
        and not unresolved_metric_like
    )
    if literal_precedence:
        try:
            if handle_common_column_group_followup(
                df=df,
                query=dispatch_query,
                top_n=top_n,
                table_key=table_key,
                source_action=source_action,
                helpers=dispatch_helpers,
                log=log,
            ):
                return True
            if handle_common_column_filter_followup(
                df=df,
                query=dispatch_query,
                top_n=top_n,
                table_key=table_key,
                source_action=source_action,
                helpers=dispatch_helpers,
                log=log,
            ):
                return True
        except Exception:
            try:
                log.exception("[chat.followup_table] exact literal precedence failed kind=%s", kind)
            except Exception:
                pass

    if capability["status"] == "column_unavailable":
        labels = ", ".join(capability["missing_columns"])
        requested_label = " / ".join(
            value
            for value in (
                _current_table_metric_label(capability["requested_metric"]),
                next(
                    (
                        label
                        for key, label, _phrases, _aliases in _CURRENT_TABLE_DIMENSION_SPECS
                        if key == capability["requested_grouping"]
                    ),
                    "",
                ),
            )
            if value
        )
        shortage_hint = ""
        if capability["requested_metric"] == "shortage":
            shortage_hint = (
                "\n먼저 `품목별 재고부족현황 2026 조회`를 실행한 뒤, "
                "새 결과표에서 부족등급별 요약 또는 재고부족 품목 TOP을 요청해 주세요."
            )
        return _push_dispatch_notice(
            helpers=dispatch_helpers,
            title="현재표 컬럼 부족",
            action="현재표 컬럼 부족",
            message=(
                f"현재표에 {labels} 컬럼이 없어 요청한 {requested_label or '집계'}를 만들 수 없습니다.\n"
                f"다른 집계 결과로 대신 조회하지 않았습니다.{shortage_hint}"
            ),
            query_summary=f"현재표 / 컬럼 부족 / 원본={source_action}",
            source_query=query,
            extra_meta={"execution_status": "column_unavailable", "result_status": "column_unavailable"},
        )

    if capability["status"] == "unsupported":
        return _push_dispatch_notice(
            helpers=dispatch_helpers,
            title="현재표 후속분석 미지원",
            action="현재표 후속분석 미지원",
            message=(
                f"현재표 원본 [{source_action}]에서는 요청한 복합 집계를 지원하지 않습니다.\n"
                "다른 집계 결과로 대신 조회하지 않았습니다."
            ),
            query_summary=f"현재표 / 미지원 / 원본={source_action}",
            source_query=query,
            extra_meta={"execution_status": "unsupported", "result_status": "unsupported"},
        )

    if capability["status"] == "no_data":
        return _push_dispatch_notice(
            helpers=dispatch_helpers,
            title="현재표 계산 결과 없음",
            action="현재표 계산 결과 없음",
            message="현재표의 요청 차원으로 계산한 결과가 없습니다.",
            query_summary=f"현재표 / 결과 없음 / 원본={source_action}",
            source_query=query,
            extra_meta={"execution_status": "no_data", "result_status": "no_data"},
        )

    if kind == "generic":
        # generic/마스터류는 기존 전용 요약을 먼저 시도하고,
        # 처리하지 못한 경우에만 공통 컬럼 필터를 적용한다.
        try:
            handled = bool(
                handle_generic_followup(
                    df=df,
                    query=dispatch_query,
                    top_n=top_n,
                    table_key=table_key,
                    source_action=source_action,
                    helpers=dispatch_helpers,
                    log=log,
                )
            )
            if handled:
                return True
        except Exception:
            try:
                log.exception("[chat.followup_table] generic handler failed")
            except Exception:
                pass

        try:
            handled = bool(
                handle_common_column_group_followup(
                    df=df,
                    query=dispatch_query,
                    top_n=top_n,
                    table_key=table_key,
                    source_action=source_action,
                    helpers=dispatch_helpers,
                    log=log,
                )
            )
            if handled:
                return True
        except Exception:
            try:
                log.exception("[chat.followup_table] common column group failed")
            except Exception:
                pass

        try:
            return bool(
                handle_common_column_filter_followup(
                    df=df,
                    query=dispatch_query,
                    top_n=top_n,
                    table_key=table_key,
                    source_action=source_action,
                    helpers=dispatch_helpers,
                    log=log,
                )
            )
        except Exception:
            try:
                log.exception("[chat.followup_table] common column filter failed")
            except Exception:
                pass
            return False

    try:
        log.info(
            "[chat.followup.dispatch] kind=%s source_action=%r query=%r rows=%s table_key=%s",
            kind,
            source_action,
            query,
            len(df) if isinstance(df, pd.DataFrame) else -1,
            table_key,
        )
    except Exception:
        pass

    handlers = _known_action_handlers()
    handler = handlers.get(kind)

    # 아직 action 전용 모듈이 없는 generic만 기존 legacy 현재표 후속분석으로 내려간다.
    if handler is None:
        return False

    label = _current_followup_kind_label(kind, source_action)
    normalized_query = re.sub(r"\s+", "", str(query or ""))
    requires_manufacturer_dimension = kind == "analytics_kpi" and any(
        marker in normalized_query
        for marker in ("제조사별", "제조사명별", "제조사분석", "제조사집계")
    )
    has_manufacturer_dimension = any(
        "제조사" in str(column) or "제약사" in str(column)
        for column in df.columns
    )
    if requires_manufacturer_dimension and not has_manufacturer_dimension:
        return _push_dispatch_notice(
            helpers=dispatch_helpers,
            title="현재표 제조사별 분석 불가",
            action="현재표 제조사별 분석 불가",
            message="현재표에서 제조사명 또는 제약사명 컬럼을 찾지 못했습니다.",
            query_summary=f"현재표 / 제조사별 분석 불가 / 전체 {len(df):,}건 기준",
            source_query=query,
        )

    # 매출/재고부족처럼 지표와 집계 단위가 함께 명시된 분석/KPI 질문은
    # 제품별 매출/재고부족 TOP은 원본 행을 집계해야 하므로 일반 컬럼 TOP보다
    # action 전용 집계를 먼저 실행한다. 기존 제조사·추세판정 공통 집계는 유지한다.
    requires_metric_grouping_handler = (
        kind == "analytics_kpi"
        and capability["requires_result_contract"]
        and capability["requested_grouping"] in {"product", "manufacturer"}
        and capability["requested_metric"] in {"sales", "shortage"}
    )
    if requires_metric_grouping_handler:
        try:
            if handler(
                df=dispatch_df,
                query=dispatch_query,
                top_n=top_n,
                table_key=table_key,
                source_action=source_action,
                helpers=dispatch_helpers,
                log=log,
            ):
                return True
        except Exception:
            try:
                log.exception("[chat.followup_table] analytics metric/grouping handler failed")
            except Exception:
                pass
        return _push_dispatch_notice(
            helpers=dispatch_helpers,
            title="현재표 후속분석 미지원",
            action="현재표 후속분석 미지원",
            message=(
                "현재표에서 요청한 지표와 집계 단위를 처리하지 못했습니다.\n"
                "다른 지표나 집계 결과로 대신 조회하지 않았습니다."
            ),
            query_summary=f"현재표 / 미지원 / 원본={source_action}",
            source_query=query,
            extra_meta={
                "execution_status": "unsupported",
                "result_status": "unsupported",
                "consistency_flags": ["requested_metric_grouping_handler_unavailable"],
            },
        )

    # "현재표 <컬럼명> <값> 상세히" 형태는 action별 미지원 안내보다 먼저
    # 실제 현재표 df.columns 기반 공통 필터 상세표로 처리한다.
    try:
        if not semantic_group_rank and handle_common_column_filter_followup(
            df=df,
            query=query,
            top_n=top_n,
            table_key=table_key,
            source_action=source_action,
            helpers=dispatch_helpers,
            log=log,
        ):
            return True
    except Exception:
        try:
            log.exception("[chat.followup_table] common column filter failed kind=%s", kind)
        except Exception:
            pass

    # "현재표 추세판정 집계"처럼 현재 DataFrame의 실제 컬럼 기준으로
    # 처리할 수 있는 그룹 요청은 분석/KPI 전용 handler의 제품/기준월 필수
    # 안내보다 먼저 공통 집계로 처리한다.
    try:
        if handle_common_column_group_followup(
            df=df,
            query=dispatch_query,
            top_n=top_n,
            table_key=table_key,
            source_action=source_action,
            helpers=dispatch_helpers,
            log=log,
        ):
            return True
    except Exception:
        try:
            log.exception("[chat.followup_table] common column group failed kind=%s", kind)
        except Exception:
            pass

    try:
        handled = bool(
            handler(
                df=df,
                query=query,
                top_n=top_n,
                table_key=table_key,
                source_action=source_action,
                helpers=dispatch_helpers,
                log=log,
            )
        )
    except Exception as e:
        try:
            log.exception("[chat.followup_table] %s handler failed", kind)
        except Exception:
            pass

        return _push_dispatch_notice(
            helpers=dispatch_helpers,
            title=f"현재표 {label} 후속분석 오류",
            action=f"현재표 {label} 후속분석 오류",
            message=(
                f"현재표 원본은 [{source_action}]입니다.\n"
                "해당 action 전용 후속분석 처리 중 오류가 발생했습니다.\n"
                "질문에 답이 없이 끝나지 않도록 오류 메시지로 표시합니다.\n\n"
                f"질문: {query}\n"
                f"오류: {type(e).__name__}: {e}"
            ),
            query_summary=f"현재표 / {label} 후속분석 오류 / 원본={source_action}",
            source_query=query,
            extra_meta={
                "execution_status": "routing_error",
                "result_status": "routing_error",
                "issue_codes": ["source_handler_error", type(e).__name__],
            },
        )

    if handled:
        return True

    # action 전용 handler가 처리하지 못한 차원별 집계/TOP은 공통 group handler로 먼저 처리한다.
    # 예: 제품수불현황 현재표에서 "영업사원별 TOP 20"은 영업사원 컬럼 자체의 row TOP이 아니라
    #     영업사원별 집계 결과를 TOP N으로 잘라야 한다.
    try:
        if handle_common_column_group_followup(
            df=df,
            query=query,
            top_n=top_n,
            table_key=table_key,
            source_action=source_action,
            helpers=dispatch_helpers,
            log=log,
        ):
            return True
    except Exception:
        try:
            log.exception("[chat.followup_table] common column group failed kind=%s", kind)
        except Exception:
            pass

    # action 전용 handler가 처리하지 못한 경우에도,
    # "현재표 <컬럼명> <값> 상세히" 형태는 모든 현재표에서 공통 필터로 처리한다.
    try:
        if not semantic_group_rank and handle_common_column_filter_followup(
            df=df,
            query=query,
            top_n=top_n,
            table_key=table_key,
            source_action=source_action,
            helpers=dispatch_helpers,
            log=log,
        ):
            return True
    except Exception:
        try:
            log.exception("[chat.followup_table] common column filter failed kind=%s", kind)
        except Exception:
            pass

    # action kind가 확정된 현재표 질문은 legacy로 넘기지 않는다.
    # 예: 입고명세 현재표에서 '매출거래처별 매출금액'을 물으면
    #     매입표로 오답을 만들지 말고 명확한 notice를 낸다.
    return _push_dispatch_notice(
        helpers=dispatch_helpers,
        title=f"현재표 {label} 후속분석 미지원",
        action=f"현재표 {label} 후속분석 미지원",
        message=(
            f"현재표 원본은 [{source_action}]입니다.\n"
            "이 질문은 현재표 원본 action의 전용 후속분석에서 처리하지 못했습니다.\n"
            "다른 action의 분석으로 임의 변환하지 않고 중단합니다.\n\n"
            f"질문: {query}\n\n"
            f"{_current_followup_hint(kind)}"
        ),
        query_summary=f"현재표 / {label} 후속분석 미지원 / 원본={source_action}",
        source_query=query,
        extra_meta={
            "execution_status": "unsupported",
            "result_status": "unsupported",
            "issue_codes": ["source_handler_unavailable"],
        },
    )
