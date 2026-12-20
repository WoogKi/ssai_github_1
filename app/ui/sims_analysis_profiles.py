# app/ui/sims_analysis_profiles.py
# -*- coding: utf-8 -*-
"""Pure helpers for SIMS table-scoped LLM analysis.

This module only shapes LLM context and prompt hints. It never mutates
screen/export DataFrames, Streamlit state, database rows, or chat storage
schema.
"""

from __future__ import annotations

from typing import Any, Iterable
import re

import pandas as pd


_SENSITIVE_EXACT = {
    "비밀번호",
    "주민번호",
    "사업자번호",
    "사업자등록번호",
    "전화번호",
    "휴대전화번호",
    "휴대폰",
    "핸드폰",
    "대표자명",
    "대표자",
    "사용자명",
    "로그인ID",
    "로그인아이디",
    "이메일",
    "이메일주소",
    "상세주소",
    "주소",
    "계좌번호",
}

_SENSITIVE_TOKENS = (
    "password",
    "passwd",
    "pwd",
    "token",
    "api_key",
    "apikey",
    "secret",
    "jumin",
    "resident",
    "businessno",
    "bizno",
    "phone",
    "mobile",
    "tel",
    "fax",
    "email",
    "login",
    "account",
    "bank",
    "비밀번호",
    "주민",
    "사업자",
    "전화",
    "휴대",
    "핸드폰",
    "대표자",
    "사용자",
    "로그인",
    "이메일",
    "상세주소",
    "주소",
    "계좌",
)

_SAFE_REGION_COLUMNS = {
    "시도",
    "시도명",
    "시군구",
    "시군구명",
    "구군",
    "구군명",
    "도로명",
    "법정동",
    "법정동명",
    "법정읍면동",
    "법정읍면동명",
    "지역",
    "지역명",
}

_SENSITIVE_LABEL_RE = re.compile(
    r"(전화번호|휴대전화번호|휴대폰|핸드폰|사업자번호|사업자등록번호|대표자명|대표자|이메일|로그인\s*ID|로그인아이디|사용자명|주소|상세주소|도로명주소|계좌번호|password|token|api[_-]?key|secret)"
    r"\s*[:=]?\s*([^/,\n]+)",
    re.IGNORECASE,
)
_PHONE_RE = re.compile(r"\b(?:0\d{1,2})[-\s]?\d{3,4}[-\s]?\d{4}\b")
_BIZNO_RE = re.compile(r"\b\d{3}[-\s]?\d{2}[-\s]?\d{5}\b")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_SECRET_ASSIGN_RE = re.compile(r"\b(password|passwd|pwd|token|api[_-]?key|secret)\b\s*[:=]\s*[^/,\s]+", re.IGNORECASE)

_FREE_TEXT_CONTEXT_KEYS = {
    "query_summary",
    "source_query",
    "condition",
    "message",
    "summary_md",
    "llm_summary_md",
    "analysis_text",
}

_BUSINESS_IDENTIFIER_KEYS = {
    "제품코드",
    "품목코드",
    "상품코드",
    "product_code",
    "goods_code",
    "item_code",
    "prd_cd",
}

_EXACT_SENSITIVE_KEYS = {
    "전화번호",
    "휴대전화번호",
    "휴대폰",
    "핸드폰",
    "사업자번호",
    "사업자등록번호",
    "대표자명",
    "대표자",
    "이메일",
    "이메일주소",
    "로그인ID",
    "로그인아이디",
    "사용자명",
    "주소",
    "상세주소",
    "도로명주소",
    "계좌번호",
}

_ALLOWED_GENERIC_COLUMNS = {
    "거래처명",
    "거래처종류",
    "거래처종류명",
    "거래처그룹",
    "거래처그룹명",
    "제품명",
    "제품코드",
    "품목명",
    "품목코드",
    "제조사",
    "제조사명",
    "제품그룹",
    "제품그룹명",
    "제품분류",
    "제품분류명",
    "제품구분",
    "제품구분명",
    "영업사원",
    "영업사원명",
}


def _clean_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip())


def _compact(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or "").strip()).lower()


def _compact_set(values: Iterable[Any]) -> set[str]:
    return {_compact(v) for v in values}


def _is_free_text_context_key(key: Any) -> bool:
    return _compact(key) in _compact_set(_FREE_TEXT_CONTEXT_KEYS)


def _is_business_identifier_key(key: Any) -> bool:
    return _compact(key) in _compact_set(_BUSINESS_IDENTIFIER_KEYS)


def _is_aggregate_key(key: Any) -> bool:
    compact = _compact(key)
    if not compact:
        return False
    return (
        compact.endswith("_count")
        or compact.endswith("count")
        or compact.endswith("\uac74\uc218")
        or compact.endswith("\uc218")
    )


def _is_exact_sensitive_mapping_key(key: Any) -> bool:
    name = str(key or "").strip()
    compact = _compact(name)
    if not compact:
        return False
    if name in _EXACT_SENSITIVE_KEYS or compact in _compact_set(_EXACT_SENSITIVE_KEYS):
        return True
    return any(token in compact for token in ("password", "passwd", "pwd", "token", "apikey", "api_key", "secret"))


def is_sensitive_llm_column(column: Any, *, profile_id: str = "") -> bool:
    """Return True when a row-level sample column should be excluded from LLM."""
    name = str(column or "").strip()
    if not name:
        return False
    compact = _compact(name)
    profile = str(profile_id or "").strip()

    if profile == "road_address" and name in _SAFE_REGION_COLUMNS:
        return False
    if name in _ALLOWED_GENERIC_COLUMNS:
        return False

    if name in _SENSITIVE_EXACT:
        return True
    return any(token in compact for token in _SENSITIVE_TOKENS)


def snapshot_grade_analysis_contract(action: str = "", columns: Iterable[Any] = ()) -> str:
    """Shared interpretation contract for product rows and their grouped results."""
    labels = {_clean_text(col) for col in columns}
    relevant = {
        "출고빈도등급", "품목손익등급", "품목기여등급",
        "손익등급", "기여등급", "기여도등급",
        "추정단위손익", "추정손익률", "추정기여금액",
    }
    if action != "제품정보 조회" and not labels.intersection(relevant) and not any(label in action for label in relevant):
        return ""
    cost_columns = {"추정단위손익", "추정손익률", "추정기여금액"}
    cost_contract = ""
    if labels.intersection(cost_columns):
        cost_contract = (
            "- 추정단위손익=평균매출단가-평균매입단가, 추정손익률=추정단위손익/평균매출단가, "
            "추정기여금액=추정단위손익×3개월출고수량. 모두 관리용 추정치이며 실제 매출액이나 회계 확정손익이 아니다.\n"
        )
    return (
        "\n[Snapshot 제품통계 해석 계약]\n"
        "- 출고빈도 A~E는 정상 출고 발생횟수 기준 상대등급이며 A에서 E로 갈수록 낮다. "
        "E는 낮은 출고빈도이며 높은 빈도가 아니다. 단순 제품수 비중으로 빈도 수준을 뒤집지 마라.\n"
        "- F는 선택 재고범위의 최초 정상 입고월 M0~M2 신규품목(3개월 이내 최초 입고 품목), "
        "M3부터 A~E/X 평가. X는 관찰기간 이후 최근 완료 3개월 정상 출고 없음. "
        "자료 부족은 X/E나 손실을 뜻하지 않는다.\n"
        "- 품목손익등급과 품목기여등급은 서로 독립적인 대상제품 내 상대등급 A~E이며 A가 상위, E가 하위다. "
        "출고빈도등급과도 독립이며 등급만으로 확정 흑자/적자를 판단하지 마라.\n"
        "- 집계표에서 그룹 컬럼은 분류 기준이며 수량 등은 그 그룹의 측정값이다. "
        "품목손익등급별 측정값 합계가 가장 큰 그룹은 '측정값 합계가 가장 큰 품목손익등급 그룹'이다. "
        "이를 '최대 기여 등급'으로 재분류하거나 품목기여등급으로 바꾸어 표현하지 마라. "
        "그룹 합계의 순위는 개별 제품의 등급 순위와 다르다.\n"
        + cost_contract +
        "- LLM 분석 버튼은 클릭한 표의 원자료/집계 결과만 분석한다. 집계표를 제품 원본으로 간주하거나 "
        "없는 매출·마진 지표를 제안하지 마라.\n"
    )


def contains_sensitive_llm_text(value: Any) -> bool:
    """Return True when a free-text condition appears to contain sensitive values."""
    text = _clean_text(value)
    if not text:
        return False
    return bool(
        _SENSITIVE_LABEL_RE.search(text)
        or _PHONE_RE.search(text)
        or _BIZNO_RE.search(text)
        or _EMAIL_RE.search(text)
        or _SECRET_ASSIGN_RE.search(text)
    )


def sanitize_llm_text(value: Any, *, label: Any = "") -> str:
    """Redact sensitive values from free-text copied into LLM context."""
    text = _clean_text(value)
    if not text:
        return ""

    def _label_repl(match: re.Match[str]) -> str:
        name = _clean_text(match.group(1))
        return f"{name} 조건 적용"

    out = _SENSITIVE_LABEL_RE.sub(_label_repl, text)
    out = _SECRET_ASSIGN_RE.sub(lambda m: f"{m.group(1)} 조건 적용", out)
    out = _PHONE_RE.sub("전화번호 조건 적용", out)
    out = _BIZNO_RE.sub("사업자번호 조건 적용", out)
    out = _EMAIL_RE.sub("이메일 조건 적용", out)

    if label and is_sensitive_llm_column(label):
        return f"{_clean_text(label)} 조건 적용"
    return re.sub(r"\s+", " ", out).strip()


def sanitize_llm_mapping(value: Any, *, profile: dict[str, Any] | None = None, key: Any = "") -> Any:
    """Return a JSON-safe copy for LLM context with key-aware sensitive values removed."""
    if isinstance(value, dict):
        return {
            str(k): sanitize_llm_mapping(v, profile=profile, key=k)
            for k, v in value.items()
            if k not in ('order_query_scope', 'order_vendor_recalculation_token')
        }
    if isinstance(value, (list, tuple, set)):
        return [sanitize_llm_mapping(v, profile=profile, key=key) for v in value]

    if _is_business_identifier_key(key):
        return value
    if _is_aggregate_key(key) and not _is_exact_sensitive_mapping_key(key):
        return value
    if _is_exact_sensitive_mapping_key(key):
        if value is None or _clean_text(value) == "":
            return ""
        return f"{_clean_text(key)} \uc870\uac74 \uc801\uc6a9"
    if isinstance(value, str) and _is_free_text_context_key(key):
        return sanitize_llm_text(value, label=key)
    return value


def sanitize_sims_llm_dataframe(df: pd.DataFrame, profile: dict[str, Any] | None = None) -> pd.DataFrame:
    """Return a copy with sensitive row-level sample columns removed."""
    if not isinstance(df, pd.DataFrame):
        return df
    profile_id = str((profile or {}).get("profile_id") or "")
    drop_cols = [c for c in df.columns if is_sensitive_llm_column(c, profile_id=profile_id)]
    if not drop_cols:
        return df.copy()
    return df.drop(columns=drop_cols, errors="ignore").copy()


def _action_contains(action: str, *needles: str) -> bool:
    return any(n and n in action for n in needles)


def _current_followup_profile(action: str) -> tuple[str, str, list[str]]:
    compact = _compact(action)
    if "top" in compact or "상위" in action:
        return (
            "current_table_top",
            "선택 차원과 기준 지표의 상위 그룹 비교",
            ["상위 그룹", "기준 지표", "집중도", "비정상적으로 큰 값"],
        )
    if "집계" in action or "요약표" in action:
        return (
            "current_table_group",
            "선택 차원별 건수·수량·금액 집계 비교",
            ["차원별 건수", "수량·금액 합계", "집중도", "미지정 그룹"],
        )
    return (
        "current_table_filter",
        "사용자가 지정한 조건으로 제한된 결과의 특징 확인",
        ["필터 조건", "잔여 결과 규모", "주요 수치", "확인할 점"],
    )


def build_sims_analysis_profile(
    action: str,
    *,
    params: dict[str, Any] | None = None,
    meta: dict[str, Any] | None = None,
    columns: Iterable[Any] | None = None,
) -> dict[str, Any]:
    """Classify a SIMS result into a compact LLM analysis profile."""
    action_name = _clean_text(action)
    meta = dict(meta or {})
    analysis_type = _clean_text(meta.get("analysis_type"))
    profile_id = "generic"
    purpose = "현재 조회 조건과 결과 컬럼을 기준으로 주요 분포·수치·결측을 요약"
    focus = ["주요 분포", "중요 수치", "결측 또는 이상값", "확인할 점"]

    if action_name == "발주·입고 비교":
        profile_id, purpose = "order_inbound_comparison", "선택한 결과표의 기간 실적 비교"
        focus = ["유상 수량·금액과 기간 비율", "기준금액 가중 DC율", "한쪽 실적과 비교 불가 구분"]
    elif action_name in {"매출처 회전일보고서", "매입처 회전일보고서"}:
        profile_id, purpose = "vendor_turnover", "같은 기준일의 회전일·잔고·미도래어음 및 검증상태 해석"
        focus = ["현재 유효 거래처 범위", "총잔고와 미도래어음", "회전일은 합계·단순평균하지 않음",
                 "REVIEW 소계와 미검증 어음 구분", "독립 ERP 대사와 구분; 연체·회수·미래 예측 금지"]
    elif bool(meta.get("current_table_followup")) or action_name.startswith("현재표"):
        profile_id, purpose, focus = _current_followup_profile(action_name)
    elif meta.get("analysis_roles"):
        profile_id, purpose, focus = "exact_detail", "원본 행 단위 금액·분포", ["거래처별 원본 금액", "기준일별 금액", "업무구분별 건수"]
    elif action_name == "제품정보 조회":
        profile_id = "snapshot_product_information"
        labels = {_clean_text(column) for column in (() if columns is None else columns)}
        has_cost_metrics = bool(labels.intersection({"추정단위손익", "추정손익률", "추정기여금액"}))
        purpose = "승인된 제품 통계의 출고빈도·수명주기·품목등급 확인"
        focus = ["전체 제품수와 등급 분포", "신규품목 F와 무출고 X 구분", "가격자료의 기준월과 자료 부족", "품목손익등급", "품목기여등급", "샘플을 전체로 일반화 금지"]
        if has_cost_metrics:
            purpose += " 및 관리용 추정손익·추정기여 확인 (실제 매출 분석 아님)"
            focus[5:5] = ["추정단위손익·추정손익률", "추정기여금액 (매출액 아님)"]
    elif _action_contains(action_name, "제품수불현황", "제품수불") or analysis_type == "product_flow":
        profile_id = "product_flow"
        purpose = "제품별 입고·출고·재고 변동과 수불금액 확인"
        focus = ["입고수량", "출고수량", "재고수량", "수불금액", "거래처·제품·영업사원별 편중", "기간 내 변동", "결측 또는 비정상적으로 큰 값"]
    elif (
        _action_contains(action_name, "재고부족", "제품재고", "재고현황")
        or analysis_type in {"stock_shortage", "supplier_stock_shortage", "product_inventory"}
    ):
        profile_id = "stock_risk"
        purpose = "현재 재고, 부족 예상, 배정 부족과 공급 위험 확인"
        focus = ["현재고", "부족예상수량", "부족예상금액", "공급사 또는 제품 집중", "긴급 확인 대상", "데이터에 없는 납기나 원인 단정 금지"]
    elif _action_contains(action_name, "입고명세", "출고명세", "거래명세", "세금계산서", "매출", "매입"):
        profile_id = "trade_document"
        purpose = "기간·거래처·제품별 거래금액과 수량 흐름 확인"
        focus = ["금액과 수량", "기간 변화", "거래처 또는 제품 집중도", "매입/매출 구분", "불일치 컬럼이 있을 때만 언급"]
    elif (
        _action_contains(action_name, "거래처 목록", "제품코드", "제품 목록", "사용자 목록", "업무코드")
        or analysis_type in {"vendor_master", "goods_master", "users_master", "codes_master"}
    ):
        profile_id = "master"
        purpose = "등록 현황, 분류, 상태 및 필수정보 완전성 확인"
        focus = ["분류", "등록·사용 상태", "중복 또는 결측 가능성", "지역·제조사·유형 분포", "개인정보 원문 반복 금지"]
    elif _action_contains(action_name, "도로명주소") or analysis_type == "road_address_master":
        profile_id = "road_address"
        purpose = "검색 조건에 맞는 도로명·지역 주소 후보 확인"
        focus = ["시도·시군구·도로명 범위", "후보 건수", "검색 조건과 결과의 적합성", "상세주소·연락처·사업자번호 분석 금지"]

    if meta.get("analysis_roles") and action_name == "입출금 조회":
        from app.sims.meta.rddbc_payment_meta import STAFF_HELP
        focus = [*focus, STAFF_HELP, "입금/출금 구분과 부호 있는 원본 금액; 실제 현금 이동이나 잔액으로 해석하지 않음"]
    elif meta.get("analysis_roles", {}).get("staff"):
        focus = [*focus, "현재 거래처 담당자를 코드와 이름으로 구분하고 미등록 자료도 포함합니다."]
        if meta["analysis_roles"].get("related_counts") or action_name.endswith("만기현황"):
            focus.append("원천별 기록 금액만 설명합니다. 만기는 보유·결제·잔액이 아니며 관련 건수는 단순 합산하지 않습니다.")
    if meta.get("analysis_roles", {}).get("literal_codes"):
        focus.append("어음 원본의 입출금구분과 어음 자체의 종류는 별개입니다. 관련 입출금의 수취·지급이나 상계 완료를 원본에서 추정하지 않습니다.")

    return {
        "profile_id": profile_id,
        "screen_purpose": purpose,
        "analysis_focus": focus,
        "sensitive_columns": sorted(str(c) for c in (columns or []) if is_sensitive_llm_column(c, profile_id=profile_id)),
        "response_mode": "derived_table" if profile_id.startswith("current_table_") else "source_table",
    }


def _safe_condition_piece(key: Any, value: Any, *, profile_id: str = "") -> str:
    label = _clean_text(key)
    if not label or value is None:
        return ""
    if isinstance(value, (list, tuple, set)):
        values = [_clean_text(v) for v in value if _clean_text(v)]
        raw = ", ".join(values[:3])
    else:
        raw = _clean_text(value)
    if not raw:
        return ""
    if is_sensitive_llm_column(label, profile_id=profile_id):
        return f"{label} 조건"
    if _is_business_identifier_key(label) or _is_aggregate_key(label):
        if len(raw) > 80:
            raw = raw[:80].rstrip() + "..."
        return f"{label} {raw}"
    raw = sanitize_llm_text(raw, label=label)
    if len(raw) > 80:
        raw = raw[:80].rstrip() + "..."
    return f"{label} {raw}"


def build_query_scope_summary(
    *,
    params: dict[str, Any] | None = None,
    meta: dict[str, Any] | None = None,
    profile: dict[str, Any] | None = None,
) -> str:
    """Build a deterministic, sanitized scope summary from existing metadata."""
    params = dict(params or {})
    meta = dict(meta or {})
    profile_id = str((profile or {}).get("profile_id") or "")

    summary = ""
    for key in ("query_summary", "source_query", "condition"):
        raw = _clean_text(meta.get(key))
        if raw and len(raw) <= 220:
            sanitized = sanitize_llm_text(raw, label=key)
            if sanitized:
                summary = sanitized
                break

    pieces: list[str] = [summary] if summary else []
    for start_key, end_key in (("date_from", "date_to"), ("month_from", "month_to"),
                               ("start_date", "end_date"), ("from_date", "to_date"),
                               ("시작일", "종료일")):
        start = _clean_text(params.get(start_key) or meta.get(start_key))
        end = _clean_text(params.get(end_key) or meta.get(end_key))
        if start or end:
            if not summary or start not in summary or end not in summary:
                pieces.append(f"기간 {start or '?'} ~ {end or '?'}")
            break

    allowed_keys = (
        "거래처",
        "거래처명",
        "제품",
        "제품명",
        "제품코드",
        "제조사",
        "재고위치",
        "분류",
        "상태",
        "시도",
        "시군구",
        "도로명",
        "keyword",
        "search",
    )
    combined = {**params, **meta}
    for key, value in combined.items():
        label = _clean_text(key)
        compact_label = _compact(label)
        if not label or label in {"table_key", "source_table_key", "action", "analysis_text"}:
            continue
        if not any(_compact(k) in compact_label for k in allowed_keys):
            continue
        piece = _safe_condition_piece(label, value, profile_id=profile_id)
        if piece and piece not in pieces:
            pieces.append(piece)
        if len(pieces) >= 5:
            break

    for keys, label in ((("stock_cd_list", "stock_cds"), "재고위치"),
                        (("product_group_list", "dashboard_product_group_list"), "제품그룹"),
                        (("product_di_list", "dashboard_product_di_list"), "제품구분"),
                        (("product_class_list", "dashboard_product_class_list"), "제품분류")):
        values = next((params[key] for key in keys if isinstance(params.get(key), (list, tuple))
                       and params[key]), None)
        if isinstance(values, (list, tuple)) and values and label not in " / ".join(pieces):
            pieces.append(f"{label} {len(values)}개 적용")

    if pieces:
        return " / ".join(pieces)
    return "별도 제한 조건이 확인되지 않아 전체 조회 결과를 기준으로 분석합니다."


def wants_summary_only(user_text: str) -> bool:
    compact = _compact(user_text)
    if any(token in compact for token in ("의견", "문제점", "주의사항", "확인할점", "이상항목", "분석")):
        return False
    return any(token in compact for token in ("요약", "정리"))


def wants_opinion(user_text: str) -> bool:
    compact = _compact(user_text)
    return any(token in compact for token in ("의견", "문제점", "주의사항", "확인할점", "이상항목", "분석"))


def build_response_format_instruction(user_text: str, *, default_include_opinion: bool = True,
                                      current_table_analysis: bool = False) -> str:
    """Return a compact Korean response-shape instruction for SIMS analysis."""
    if current_table_analysis:
        return (
            "현재표 분석에서는 일반 SIMS 답변의 짧게 정리/고정 섹션 지침보다 이 지침을 우선하세요. "
            "사용자의 질문에 직접 답하고, 전체 표 분석자료에서 중요한 차이·분포·집중도·확인할 항목을 스스로 선별하세요. "
            "요약 요청은 간결하게, 자세히/상세히/점검/분석 요청은 자료의 복잡도에 맞게 충분히 설명하세요. "
            "고정 줄수, 수치 개수, 의견 문장수, 필수 섹션은 없습니다. 반복으로 길이를 늘리지 마세요. "
            "중요 판단에는 실제 그룹·항목·수치를 근거로 제시하고, 현재 자료에서 확인 가능한 내용을 먼저 설명하세요. "
            "지표별 집계 방식과 단위를 구분하고 평균을 합계처럼 해석하지 마세요. "
            "전체 통계와 일부 참고 행을 구분하고, 생략된 그룹의 순위를 추정하지 마세요. "
            "음수·결측·큰 값은 확인 항목이지 오류나 원인의 확정이 아닙니다. 데이터에 없는 사실·원인은 추측하지 마세요."
            " 수치의 부호나 크기만으로 충분/부족/부채를 판정하지 마세요. 판단 기준 컬럼이 있어야 합니다. "
            "제공되지 않은 반품·미결제·납기·수요 같은 원인을 가능성 목록으로 제시하는 것도 금지합니다. "
            "원인 자료가 없으면 확인된 값과 그룹 차이만 설명하고 원인은 이 표로 판단할 수 없다고 명시하세요."
        )
    summary_only = wants_summary_only(user_text)
    if summary_only:
        direction = "요약 요청에는 핵심 사실을 간결하게 답하고 불필요한 의견은 덧붙이지 마세요."
    else:
        direction = "고정 목차나 문장 수를 강제하지 말고, 질문과 자료에서 중요한 특징을 골라 충분히 해석하세요."

    return (
        f"{direction} 결과의 규모와 확인된 지표에 맞게 설명의 깊이를 조절하세요. "
        "조회조건, 전체 집계, 실제 항목의 차이와 집중도를 근거로 필요한 확인·관리 제안을 하세요. "
        "참고 행과 전체 집계를 혼동하거나 데이터에 없는 원인을 단정하지 마세요. "
        "존재하지 않는 제품·금액·비율·원인을 만들어내지 마세요."
    )
