# app/services/io_nlq.py

from __future__ import annotations

import logging
import re
import time
from datetime import date, timedelta

import pandas as pd

from typing import Any, Dict, Mapping, Optional

from app.services.rddbc_io_common import clean_text
from app.services.dashboard_inventory_frequency_snapshot import (
    EXTENDED_FREQUENCY_PROJECTION_GRADES,
    FREQUENCY_INSUFFICIENT_GRADE,
)
from app.services.product_master_filter_contract import (
    MANUFACTURER_CODE, extract_manufacturer_code,
    extract_product_manager_filters,
    extract_product_di_semantic_group,
    extract_product_prescription_semantic,
    has_product_prescription_semantic_conflict,
    strip_product_di_semantic_terms,
    strip_product_prescription_semantic_terms,
)


log = logging.getLogger("ssai")


_IO_PREFIX_WORDS = {
    "정상입고": "0",
    "입고반품": "1",
    "장부입고": "2",
    "미결입고": "3",
    "기타입고": "4",
    "정상출고": "5",
    "출고반품": "6",
    "장부출고": "7",
    "미결출고": "8",
    "기타출고": "9",
}

_PRODUCT_FLOW_WORDS = (
    "제품수불현황",
    "제품수불부",
    "제품수불",
    "수불현황",
    "수불부",
)

_PRODUCT_INVENTORY_WORDS = (
    "제품재고현황",
    "제품재고장",
    "재고장",
)

_CURRENT_STOCK_WORDS = ("현재고",)
_BARE_CURRENT_STOCK_WORDS = ("재고", "재고수량", "재고현황", "재고 현황")
_PRODUCT_INFORMATION_WORDS = (
    "제품정보",
    "제품 정보",
    "제품정보 조회",
    "제품 정보 조회",
    "Snapshot 제품정보 조회",
    "스냅샷 제품정보 조회",
)

_PRODUCT_IO_WORDS = _PRODUCT_FLOW_WORDS + _PRODUCT_INVENTORY_WORDS + _PRODUCT_INFORMATION_WORDS

_TRANSACTION_SIGNAL_WORDS = (
    "내역",
    "거래내역",
    "현황",
    "명세",
    "이력",
    "전표",
    "집계",
    "검증",
    "부적합",
    "수불",
    "재고",
)

_MASTER_QUERY_WORDS = (
    "조회",
    "목록",
    "마스터",
    "검색",
)

_VENDOR_MASTER_ATTR_WORDS = (
    "거래처명",
    "거래처코드",
    "대표자",
    "대표자명",
    "사업자번호",
    "사업자등록번호",
    "주소",
    "소재지",
    "영업사원",
    "영업사원명",
    "매입처",
    "매출처",
    "제조사",
    "발주처",
    "단가적용처",
    "단가적용처명",
    "재고적용처",
    "재고적용처명",
    "수정자",
    "수정자명",
    "수정일자",
)

_PURCHASE_SIDE_VENDOR_WORDS = (
    "매입처",
    "제조사",
    "발주처",
)

_SALES_SIDE_VENDOR_WORDS = (
    "매출처",
)

def has_transaction_query_signal(text: str) -> bool:
    """Return whether text requests transactional/business data, not a master lookup."""
    t = _norm(text)
    return any(w in t for w in _TRANSACTION_SIGNAL_WORDS) or bool(
        re.search(r"(?:^|\s)(?:오늘|어제|그저께|당일)\s*(?:매입|매출)(?:조회)?(?=\s|$)", t)
    )


def _split_compact_relative_day_action(text: str) -> str:
    """Separate a relative day from an existing IO action in the same token."""
    if _QUOTED_VALUE.search(text):
        return "".join(part if i % 2 else _split_compact_relative_day_action(part)
                       for i, part in enumerate(_QUOTED_VALUE.split(text)))
    # Preserve the negative action boundary even when a period directly precedes it.
    text = re.sub(
        rf"(?<!\w){NLQ_PERIOD_CLAUSE}(?=미입고\s*(?:조회|현황))",
        r"\g<0> ", text, flags=re.I,
    )
    return re.sub(
        rf"(?<!\w)({_RELATIVE_PERIOD})((?:입고|출고|매입|매출)(?:현황|조회|명세)?|거래명세서|세금계산서)(?=\s|$)",
        r"\1 \2",
        text,
    )


def _has_transaction_signal(text: str) -> bool:
    return has_transaction_query_signal(text)


def _has_master_query_signal(text: str) -> bool:
    t = _norm(text)
    return any(w in t for w in _MASTER_QUERY_WORDS)


def _looks_vendor_master_query(text: str) -> bool:
    t = _norm(text)
    if "거래처" not in t:
        return False

    # 거래/집계 신호가 같이 있으면 마스터 조회로 보지 않는다.
    if _has_transaction_signal(t):
        return False

    # 거래처 마스터 자체 신호
    if _has_master_query_signal(t):
        return True

    # 거래처 마스터 속성어
    return any(w in t for w in _VENDOR_MASTER_ATTR_WORDS)

def normalize_order_calculation_intent(text: str) -> str:
    return re.sub(r"(?<!\S)병워(?=(?:별)?\s*발주\s*계산)", "병원", text)


def _norm(text: str) -> str:
    normalized = re.sub(r"\s+", " ", str(text or "")).strip()
    # 입고/매입 조회 action의 단일 빈출 오타만 action 판정 전에 보정한다.
    return normalize_order_calculation_intent(normalized.replace("메입", "매입"))


def unregistered_io_status_phrase(text: str) -> str:
    """Keep an unregistered negative status distinct from an IO detail action."""
    match = re.search(
        r"(?<![가-힣A-Za-z0-9])(?:현재\s*)?미\s*(출고)\s*현황"
        r"(?=$|[^가-힣A-Za-z0-9]|조회|[이가은는을를])",
        _norm(text),
    )
    if not match:
        return ""
    phrase = f"미{match.group(1)}현황"
    from app.sims.nlq.action_inventory import implemented_actions

    registered = {
        re.sub(r"\s+", "", label)
        for action in implemented_actions()
        for label in (action.canonical_action, *action.label_aliases, *action.nlq_aliases)
    }
    return "" if phrase in registered or f"{phrase}조회" in registered else phrase


def _has_any(text: str, words: tuple[str, ...]) -> bool:
    return any(w in text for w in words)


_EXPLICIT_COMPACT_DATE_RANGE_RE = re.compile(
    r"(?<![가-힣A-Za-z0-9])((?:19|20)\d{6})\s*[~-]\s*([1-9]\d{7})(?![가-힣A-Za-z0-9])"
)


def _date_from_yyyymmdd(value: str) -> date | None:
    if not re.fullmatch(r"\d{8}", value):
        return None
    try:
        return date(int(value[:4]), int(value[4:6]), int(value[6:8]))
    except ValueError:
        return None


def _valid_compact_date_range(text: str) -> re.Match[str] | None:
    for match in _EXPLICIT_COMPACT_DATE_RANGE_RE.finditer(text):
        if all(_date_from_yyyymmdd(value) for value in match.groups()):
            return match
    return None


_SQL_YEAR = r"((?:19|20)\d{2})"
_SEPARATED_PART = r"\s*[-./]\s*(\d{1,2})"
_KR_MONTH = r"\s*년\s*(\d{1,2})\s*월"
_KR_DAY = r"\s*(\d{1,2})\s*일?"


def _extract_date_range(text: str) -> Dict[str, str]:
    """
    일자 조건 추출.

    지원:
    - 20260419
    - 20260419~20260519
    - 2026-04-19
    - 2026-04-19~2026-05-19
    - 2026.04.19 ~ 2026.05.19
    - 2026/04/19 ~ 2026/05/19
    - 2026년 04월 19일 ~ 2026년 05월 19일
    """
    out: Dict[str, str] = {}
    t = str(text or "")

    def _ymd(y: str, m: str, d: str) -> str:
        return f"{str(y).zfill(4)}{str(m).zfill(2)}{str(d).zfill(2)}"

    # YYYY-MM-DD / YYYY.MM.DD / YYYY/MM/DD 범위
    date_pat = _SQL_YEAR + _SEPARATED_PART * 2
    m = re.search(
        rf"{date_pat}\s*(?:~|부터|에서|to)\s*{date_pat}",
        t,
        flags=re.IGNORECASE,
    )
    if m:
        out["date_from"] = _ymd(m.group(1), m.group(2), m.group(3))
        out["date_to"] = _ymd(m.group(4), m.group(5), m.group(6))
        return out

    # YYYY년 MM월 DD일 범위
    kor_date_pat = _SQL_YEAR + _KR_MONTH + _KR_DAY
    m = re.search(
        rf"{kor_date_pat}\s*(?:~|부터|에서|to)\s*{kor_date_pat}",
        t,
        flags=re.IGNORECASE,
    )
    if m:
        out["date_from"] = _ymd(m.group(1), m.group(2), m.group(3))
        out["date_to"] = _ymd(m.group(4), m.group(5), m.group(6))
        return out

    # YYYYMMDD ~ YYYYMMDD
    compact_range = _valid_compact_date_range(t)
    if compact_range:
        out["date_from"], out["date_to"] = compact_range.groups()
        return out

    # 단일 formatted date 2개 이상
    formatted = re.findall(date_pat, t)
    if len(formatted) >= 2:
        y1, m1, d1 = formatted[0]
        y2, m2, d2 = formatted[1]
        out["date_from"] = _ymd(y1, m1, d1)
        out["date_to"] = _ymd(y2, m2, d2)
        return out
    elif len(formatted) == 1:
        y, mth, d = formatted[0]
        v = _ymd(y, mth, d)
        out["date_from"] = v
        out["date_to"] = v
        return out

    # 단일 Korean date 2개 이상
    formatted_kr = re.findall(kor_date_pat, t)
    if len(formatted_kr) >= 2:
        y1, m1, d1 = formatted_kr[0]
        y2, m2, d2 = formatted_kr[1]
        out["date_from"] = _ymd(y1, m1, d1)
        out["date_to"] = _ymd(y2, m2, d2)
        return out
    elif len(formatted_kr) == 1:
        y, mth, d = formatted_kr[0]
        v = _ymd(y, mth, d)
        out["date_from"] = v
        out["date_to"] = v
        return out

    # 기존 YYYYMMDD 처리
    singles = re.findall(r"(?:19|20)\d{6}", t)
    if len(singles) >= 2:
        out["date_from"], out["date_to"] = singles[0], singles[1]
    elif len(singles) == 1:
        out["date_from"] = singles[0]
        out["date_to"] = singles[0]

    return out


_EXPLICIT_COMPACT_MONTH_RANGE_RE = re.compile(
    r"(?<![가-힣A-Za-z0-9])((?:19|20)\d{2}(?:0[1-9]|1[0-2]))"
    r"\s*[~-]\s*([1-9]\d{3}(?:0[1-9]|1[0-2]))(?![가-힣A-Za-z0-9])"
)


def _extract_month_range(text: str) -> Dict[str, str]:
    """
    월 조건 추출.

    지원:
    - 202604
    - 202604~202605
    - 2026-04
    - 2026-04~2026-05
    - 2026.04 ~ 2026.05
    - 2026년 04월 ~ 2026년 05월
    """
    out: Dict[str, str] = {}
    t = str(text or "")

    def _ym(y: str, m: str) -> str:
        return f"{str(y).zfill(4)}{str(m).zfill(2)}"

    # YYYY-MM / YYYY.MM / YYYY/MM 범위
    month_pat = _SQL_YEAR + _SEPARATED_PART
    m = re.search(
        rf"{month_pat}\s*(?:~|부터|에서|to)\s*{month_pat}",
        t,
        flags=re.IGNORECASE,
    )
    if m:
        out["month_from"] = _ym(m.group(1), m.group(2))
        out["month_to"] = _ym(m.group(3), m.group(4))
        return out

    # YYYY년 MM월 범위
    kor_month_pat = _SQL_YEAR + _KR_MONTH
    m = re.search(
        rf"{kor_month_pat}\s*(?:~|부터|에서|to)\s*{kor_month_pat}",
        t,
        flags=re.IGNORECASE,
    )
    if m:
        out["month_from"] = _ym(m.group(1), m.group(2))
        out["month_to"] = _ym(m.group(3), m.group(4))
        return out
    
    # YYYY년 MM월 / YYYY MM월 단일 또는 2개 이상
    # 예:
    # - 2026년 06월
    # - 2026 06월
    # - 2026년 6월
    flex_kor_month_pat = r"((?:19|20)\d{2})\s*(?:년\s*)?(\d{1,2})\s*월"
    formatted_kr_month = re.findall(flex_kor_month_pat, t, flags=re.IGNORECASE)

    if len(formatted_kr_month) >= 2:
        y1, m1 = formatted_kr_month[0]
        y2, m2 = formatted_kr_month[1]
        out["month_from"] = _ym(y1, m1)
        out["month_to"] = _ym(y2, m2)
        return out
    elif len(formatted_kr_month) == 1:
        y, mth = formatted_kr_month[0]
        v = _ym(y, mth)
        out["month_from"] = v
        out["month_to"] = v
        return out

    # 기존 YYYYMM ~ YYYYMM
    compact_range = _EXPLICIT_COMPACT_MONTH_RANGE_RE.search(t)
    if compact_range:
        out["month_from"], out["month_to"] = compact_range.groups()
        return out

    # 단일 YYYY-MM / YYYY.MM / YYYY/MM
    # 단, YYYY-MM-DD의 앞부분은 월 조건으로 잡지 않는다.
    formatted = re.findall(
        r"((?:19|20)\d{2})\s*[-./]\s*(\d{1,2})(?!\s*[-./]\s*\d{1,2})",
        t,
    )
    if len(formatted) >= 2:
        y1, m1 = formatted[0]
        y2, m2 = formatted[1]
        out["month_from"] = _ym(y1, m1)
        out["month_to"] = _ym(y2, m2)
        return out
    elif len(formatted) == 1:
        y, mth = formatted[0]
        v = _ym(y, mth)
        out["month_from"] = v
        out["month_to"] = v
        return out

    # 기존 YYYYMM 처리
    singles = re.findall(r"(?:19|20)\d{4}", t)
    if len(singles) >= 2:
        out["month_from"], out["month_to"] = singles[0], singles[1]
    elif len(singles) == 1:
        out["month_from"] = singles[0]
        out["month_to"] = singles[0]

    return out

def _extract_year_range_as_months(text: str) -> Dict[str, str]:
    text = _QUOTED_VALUE.sub(" _literal_ ", text)
    out: Dict[str, str] = {}

    # 1900~2026, 2023~2026, 2023년부터 2026년까지
    pairs = re.findall(
        r"(?<!\d)((?:19|20)\d{2})\s*년?\s*(?:~|-|부터|에서|to)\s*((?:19|20)\d{2})\s*년?(?:까지)?(?!\d)",
        text,
        flags=re.IGNORECASE,
    )
    if pairs:
        y1, y2 = pairs[0]
        out["month_from"] = f"{y1}01"
        out["month_to"] = f"{y2}12"
        return out

    # 2025 단독 연도
    singles = re.findall(r"(?<!\d)((?:19|20)\d{2})\s*년?(?!\d)", text)
    if len(singles) == 1:
        y = singles[0]
        out["month_from"] = f"{y}01"
        out["month_to"] = f"{y}12"

    return out


def _last_day_from_yyyymm(yyyymm: str) -> str:
    s = re.sub(r"[^0-9]", "", str(yyyymm or ""))
    if len(s) != 6:
        return ""

    try:
        y = int(s[:4])
        m = int(s[4:6])
    except Exception:
        return ""

    if not (1 <= m <= 12):
        return ""

    if y == 9999 and m == 12:
        return "99991231"
    if m == 12:
        nxt = date(y + 1, 1, 1)
    else:
        nxt = date(y, m + 1, 1)

    return (nxt - timedelta(days=1)).strftime("%Y%m%d")


_NLQ_PERIOD_KIND_KEY = "_nlq_period_kind"

# The same relative vocabulary is used by free-text queries and by consumers
# which must account for every token (a substring match is not sufficient).
_DAY_WORD = r"오늘|어제|그저께|당일|하루|최근\s*1\s*일"
_WEEK_WORD = r"(?:이번|지난)\s*주(?:간)?"
_PAST_WEEKDAY = r"지난\s*(?:주\s*)?[월화수목금토일]요일"
_MONTH_WORD = r"이달|(?:이번|지난)\s*(?:달|월)"
_ROLLING_MONTH = r"(?:최근\s*)?(?:한\s*달|1\s*개월)"
_RELATIVE_PERIOD = rf"(?:{_PAST_WEEKDAY}|{_DAY_WORD}|{_WEEK_WORD}|{_MONTH_WORD}|{_ROLLING_MONTH}(?:간)?|최근\s*30\s*일(?:간)?|다음\s*(?:달|월))"
_QUOTED_VALUE = re.compile(r"""("[^"\n]*"|'[^'\n]*'|“[^”\n]*”|‘[^’\n]*’)""")
_ENTITY_VALUE = re.compile(
    r"(?<!\w)(?:거래처|매입처|매출처|실납처|발주처|제조사|제약사|제품|품목|상품|"
    r"(?:영업|발주|제약)?담당자|영업사원|등록자|수정자)(?:명|코드)?(?:\s*[:：=]\s*|\s+)\S+"
)


def _period_search_text(text: str) -> str:
    """Mask literal slots without moving offsets used by the residual parser."""
    masked = _QUOTED_VALUE.sub(lambda m: "_" * len(m[0]), text)
    return _ENTITY_VALUE.sub(lambda m: "_" * len(m[0]), masked)


def iter_nlq_period_clauses(text: str):
    # Offsets must also be valid in the original text used for name extraction.
    masked = _period_search_text(text)
    for match in _PERIOD_SPAN.finditer(masked):
        # A future forecast horizon is not a filter on historical source rows.
        if (match["relative"] and re.fullmatch(r"다음\s*(?:달|월)", match["relative"])
                and re.match(r"\s*(?:(?:매출|매입|수요|판매)(?:량|액)?\s*)?(?:예상|예측|전망)", masked[match.end():])):
            continue
        yield match


def _without_relative_periods(text: str) -> str:
    for match in reversed(list(iter_nlq_period_clauses(text))):
        if match["relative"]:
            text = text[:match.start()] + " " + text[match.end():]
    return text


_ABS_YEAR = r"[0-9]{4}"
_KR_SHORT_DAY = r"\d{1,2}\s*월\s*\d{1,2}\s*일"
_ABS_MONTH = rf"(?:{_ABS_YEAR}(?:{_SEPARATED_PART}|{_KR_MONTH}|\s*\d{{1,2}}\s*월|\d{{2}})|\d{{1,2}}\s*월)"
_ABS_DAY = rf"(?:{_ABS_YEAR}(?:{_SEPARATED_PART * 2}|{_KR_MONTH + _KR_DAY}|\d{{4}})|{_KR_SHORT_DAY})"
_ABS_POINT = rf"(?:{_ABS_DAY}|{_ABS_MONTH}|{_SQL_YEAR}(?:\s*년)?)"
NLQ_PERIOD_CLAUSE = (
    rf"(?:(?P<first>{_ABS_POINT})(?:\s*(?:~|-|부터|에서|to)\s*(?P<last>{_ABS_POINT})(?:\s*까지)?"
    rf"|\s*(?P<open>이후|부터))?|(?P<relative>{_RELATIVE_PERIOD}))(?:만)?"
)
_PERIOD_PREFIX = re.compile(NLQ_PERIOD_CLAUSE + r"(?=\s|$)", re.I)
_PERIOD_SPAN = re.compile(r"(?<!\w)" + NLQ_PERIOD_CLAUSE + r"(?=\s|$|[,?])", re.I)


def match_nlq_period_prefix(text: str):
    """Match a complete leading period clause; never search past other conditions."""
    return _PERIOD_PREFIX.match(text)


def _calendar_endpoint(token: str, today: date):
    """Return grain and inclusive bounds of one lexically validated endpoint."""
    parts = [int(p) for p in re.findall(r"\d+", token)]
    if re.fullmatch(_ABS_DAY, token):
        if re.fullmatch(_KR_SHORT_DAY, token):
            value = date(today.year, *parts)
        elif len(parts) == 1:
            value = _date_from_yyyymmdd(token)
            if value is None:
                raise ValueError("유효하지 않은 날짜입니다.")
        else:
            value = date(*parts)
        return "day", value, value
    if re.fullmatch(_ABS_MONTH, token):
        compact = token.removesuffix("월").strip()
        if compact.isdigit() and len(compact) == 6:
            parts = [int(compact[:4]), int(compact[4:])]
        elif len(parts) == 1:
            parts.insert(0, today.year)
        y, m = parts
        first = date(y, m, 1)
        end = _last_day_from_yyyymm(f"{y:04d}{m:02d}")
        return "month", first, date(y, m, int(end[-2:]))
    year = parts[0]
    return "year", date(year, 1, 1), date(year, 12, 31)


def resolve_nlq_period_clause(match, *, today: date, rolling_month_start: date | None = None):
    """Resolve just the matched span. A caller may opt into its calendar-month contract."""
    if match["first"]:
        grain, start, end = _calendar_endpoint(match["first"].strip(), today)
        if match["last"]:
            other, _, end = _calendar_endpoint(match["last"].strip(), today)
            if grain != other:
                raise ValueError("같은 단위로 기간을 지정해 주세요.")
        elif match["open"]:
            if grain != "day":
                raise ValueError("시작일을 지정해 주세요.")
            end = today
        if start > end:
            raise ValueError("기간 순서를 확인해 주세요.")
        return start.strftime("%Y%m%d"), end.strftime("%Y%m%d")
    period = _resolve_relative_period(match["relative"], today)
    if rolling_month_start is not None and period.get(_NLQ_PERIOD_KIND_KEY) == "rolling_1month":
        period["date_from"] = rolling_month_start.strftime("%Y%m%d")
    dates = nlq_period_to_date_range(period)
    return dates["date_from"], dates["date_to"]


def _resolve_relative_period(token: str, today: date) -> Dict[str, str]:
    from app.services.datetime_tool import month_range, week_range

    raw = re.sub(r"\s+", "", token).removesuffix("만")
    start = end = today
    kind = "explicit_period"
    if re.fullmatch(_PAST_WEEKDAY, raw):
        weekday = "월화수목금토일".index(raw[-3])
        if raw.startswith("지난주"):
            day = week_range(today, offset_weeks=-1).start + timedelta(days=weekday)
        else:
            day = today - timedelta(days=(today.weekday() - weekday) % 7 or 7)
        start = end = day
    elif re.fullmatch(_DAY_WORD, raw):
        start = end = today - timedelta(days={"어제": 1, "그저께": 2}.get(raw, 0))
        kind = {"어제": "yesterday", "그저께": "two_days_ago"}.get(raw, "today")
    elif re.fullmatch(_WEEK_WORD, raw):
        previous = raw.startswith("지난")
        week = week_range(today, offset_weeks=-1 if previous else 0)
        start, end = week.start, week.end if previous else today
        kind = "previous_calendar_week" if previous else "current_week_to_date"
    elif re.fullmatch(_ROLLING_MONTH, raw.removesuffix("간")):
        start, kind = today - timedelta(days=30), "rolling_1month"
    elif raw.removesuffix("간") == "최근30일":
        start = today - timedelta(days=29)
    elif re.fullmatch(_MONTH_WORD, raw) or raw in ("다음달", "다음월"):
        offset = -1 if raw.startswith("지난") else int(raw.startswith("다음"))
        month = month_range(today, offset_months=offset).start.strftime("%Y%m")
        return {"month_from": month, "month_to": month, _NLQ_PERIOD_KIND_KEY: "calendar_month"}
    else:
        raise ValueError("조회기간을 확인해 주세요.")
    return {"date_from": start.strftime("%Y%m%d"), "date_to": end.strftime("%Y%m%d"), _NLQ_PERIOD_KIND_KEY: kind}


def extract_nlq_natural_period(
    text: str,
    *,
    today: date | None = None,
) -> Dict[str, str]:
    """Resolve the shared natural-language period contract.

    Policy source: docs/02_design/SIMS_AI_NLQ_기간정책_공식기준.md
    """
    raw = _period_search_text(_split_compact_relative_day_action(_norm(text)))
    if not raw:
        return {}
    if today is None:
        # Ordinary NLQ must share the operating KST boundary with Date/Time Tool.
        from app.services.datetime_tool import operating_now
        current_day = operating_now().date()
    else:
        current_day = today

    spans = list(iter_nlq_period_clauses(raw))
    for span in spans:
        if span["last"] or span["open"]:
            try:
                start, end = resolve_nlq_period_clause(span, today=current_day)
                grain = _calendar_endpoint(span["first"].strip(), current_day)[0]
            except ValueError:
                if any(re.fullmatch(_KR_SHORT_DAY, span[name] or '') for name in ('first', 'last')):
                    return {'_unsupported_period_role': True}
                continue  # Legacy detail validation reports malformed/reversed ranges.
            if grain != "day":
                return {"month_from": start[:6], "month_to": end[:6], _NLQ_PERIOD_KIND_KEY: "explicit_period"}
            return {"date_from": start, "date_to": end, _NLQ_PERIOD_KIND_KEY: "explicit_period"}

    short_days = [span for span in spans if re.fullmatch(_KR_SHORT_DAY, span['first'] or '')]
    if short_days:
        try:
            start, _ = resolve_nlq_period_clause(short_days[0], today=current_day)
            _, end = resolve_nlq_period_clause(short_days[-1], today=current_day)
            if start > end:
                raise ValueError('Reversed date bounds')
        except ValueError:
            return {'_unsupported_period_role': True}
        return {'date_from': start, 'date_to': end, _NLQ_PERIOD_KIND_KEY: 'explicit_period'}

    # A user-written absolute date range must win over list-detail defaults.
    # Keep the open-ended candidate for a single date such as "20260101 이후",
    # but never let it consume the first half of an explicit "부터 ... 까지" range.
    open_started = re.search(
        r"((?:19|20)\d{2}(?:\s*[-./]\s*\d{1,2}){2}|(?:19|20)\d{6})\s*(?:이후|부터)",
        raw,
    )
    absolute_period = _extract_date_range(raw)
    if (
        absolute_period.get("date_from")
        and absolute_period.get("date_to")
        and absolute_period["date_from"] != absolute_period["date_to"]
    ):
        return {
            "date_from": absolute_period["date_from"],
            "date_to": absolute_period["date_to"],
            _NLQ_PERIOD_KIND_KEY: "explicit_period",
        }

    if open_started:
        started = _extract_date_range(open_started.group(1)).get("date_from", "")
        if started:
            return {
                "date_from": started,
                "date_to": current_day.strftime("%Y%m%d"),
                _NLQ_PERIOD_KIND_KEY: "explicit_period",
            }

    if absolute_period.get("date_from"):
        return {
            "date_from": absolute_period["date_from"],
            "date_to": absolute_period.get("date_to") or absolute_period["date_from"],
            _NLQ_PERIOD_KIND_KEY: "explicit_period",
        }

    # Registry-backed actions use this helper directly, so preserve compact
    # YYYYMM and Korean/formatted month input before their default-day policy.
    explicit_month = _extract_month_range(raw)
    if explicit_month.get("month_from"):
        month_from = explicit_month["month_from"]
        month_to = explicit_month.get("month_to") or month_from
        return {
            "month_from": month_from,
            "month_to": month_to,
            _NLQ_PERIOD_KIND_KEY: "calendar_month" if month_from == month_to else "explicit_period",
        }

    # Detail actions and product-flow actions share this year contract.  A
    # standalone year must be explicit, not silently replaced by a rolling
    # list-detail default after another filter such as a product code exists.
    explicit_year = _extract_year_range_as_months(raw)
    if explicit_year.get("month_from"):
        return {
            "month_from": explicit_year["month_from"],
            "month_to": explicit_year.get("month_to") or explicit_year["month_from"],
            _NLQ_PERIOD_KIND_KEY: "explicit_period",
        }

    relative = next((span for span in spans if span["relative"]), None)
    if relative:
        return _resolve_relative_period(relative[0], current_day)

    month_match = re.search(r"(?<![\d년])(?:^|\s)(1[0-2]|0?[1-9])\s*월(?=\s|$)", raw)
    if month_match:
        yyyymm = f"{current_day.year:04d}{int(month_match.group(1)):02d}"
        return {
            "month_from": yyyymm,
            "month_to": yyyymm,
            _NLQ_PERIOD_KIND_KEY: "calendar_month",
        }
    return {}


def nlq_period_to_date_range(params: Dict[str, Any]) -> Dict[str, Any]:
    """Expand a parsed calendar month to the date range used by detail services."""
    out = dict(params or {})
    if clean_text(out.get("date_from")) or clean_text(out.get("date_to")):
        return out
    month_from = clean_text(out.get("month_from"))
    month_to = clean_text(out.get("month_to"))
    if month_from:
        out["date_from"] = f"{month_from[:6]}01"
    if month_to:
        out["date_to"] = _last_day_from_yyyymm(month_to[:6])
    return out


def _extract_natural_period(
    text: str,
    *,
    today: date | None = None,
) -> Dict[str, str]:
    """Backward-compatible internal alias for the shared period parser."""
    return extract_nlq_natural_period(text, today=today)


def _classify_parsed_period(params: Dict[str, Any]) -> str:
    if clean_text(params.get("date_from")) or clean_text(params.get("date_to")):
        return "explicit_period"
    month_from = clean_text(params.get("month_from"))
    month_to = clean_text(params.get("month_to"))
    if month_from or month_to:
        return "calendar_month" if month_from and month_from == month_to else "explicit_period"
    return ""


def strip_nlq_period_expressions(text: str) -> str:
    """Remove period syntax before extracting an unlabeled business entity."""
    out = _without_relative_periods(str(text or ""))
    for span in reversed(list(iter_nlq_period_clauses(out))):
        if any(re.fullmatch(_KR_SHORT_DAY, span[name] or '') for name in ('first', 'last')):
            out = out[:span.start()] + ' ' + out[span.end():]
    compact_date = _valid_compact_date_range(out)
    if compact_date:
        out = out[:compact_date.start()] + " " + out[compact_date.end():]
    out = _EXPLICIT_COMPACT_MONTH_RANGE_RE.sub(" ", out)
    patterns = (
        r"(?<![가-힣A-Za-z0-9])(?:19|20)\d{6}(?:\s*[~-]\s*(?:19|20)\d{6})?(?![가-힣A-Za-z0-9])",
        r"(?<![가-힣A-Za-z0-9])(?:19|20)\d{2}[-./]\d{1,2}[-./]\d{1,2}(?:\s*[~-]\s*(?:19|20)\d{2}[-./]\d{1,2}[-./]\d{1,2})?(?![가-힣A-Za-z0-9])",
        r"(?<!\d)(?:19|20)\d{4}(?!\d)",
        r"(?:19|20)\d{2}\s*년\s*\d{1,2}\s*월(?:\s*\d{1,2}\s*일)?",
        r"(?<!\d)(?:19|20)\d{2}\s*년?(?!\d)",
        r"(?<!\d)\d{1,2}\s*월(?!\s*\d)",
    )
    for pattern in patterns:
        out = re.sub(pattern, " ", out)
    return out


def _strip_nlq_period_expressions(text: str) -> str:
    """Backward-compatible internal alias for period syntax consumption."""
    return strip_nlq_period_expressions(text)


def strip_nlq_period_tokens_for_entity_residual(text: str) -> str:
    """Consume only standalone period tokens before resolving an unlabeled entity.

    The common period parser deliberately recognizes date-shaped digits inside a
    larger string. Entity residuals need a narrower boundary: protect an
    embedded-name token before applying the common parser to the full phrase.
    This preserves multi-token natural periods such as ``최근 한달``.
    """
    text = _split_compact_relative_day_action(str(text or ""))
    if _QUOTED_VALUE.search(text):
        return " ".join(part if i % 2 else strip_nlq_period_tokens_for_entity_residual(part)
                       for i, part in enumerate(_QUOTED_VALUE.split(text)))
    for match in reversed(list(iter_nlq_period_clauses(text))):
        if match["first"]:
            try:
                # Do not consume malformed/reversed ranges before the residual guard.
                resolve_nlq_period_clause(match, today=date(9996, 12, 31))
            except (ValueError, OverflowError):
                continue
        text = text[:match.start()] + " " + text[match.end():]
    compact_date = _valid_compact_date_range(text)
    if compact_date:
        text = text[:compact_date.start()] + " " + text[compact_date.end():]
    text = _EXPLICIT_COMPACT_MONTH_RANGE_RE.sub(" ", text)
    protected: dict[str, str] = {}
    tokens: list[str] = []
    for index, token in enumerate(str(text or "").split()):
        token_core = token.strip(" ,:/-~()[]{}")
        if re.fullmatch(
            r"(?:(?:19|20)\d{6}|(?:19|20)\d{4}|(?:19|20)\d{2}|"
            r"(?:19|20)\d{4}\s*(?:~|-)\s*(?:19|20)\d{4})",
            token_core,
        ):
            continue
        remainder = strip_nlq_period_expressions(token)
        if (
            remainder != token
            and re.search(r"[0-9A-Za-z가-힣]", remainder)
        ):
            placeholder = f"__entitytoken{index}__"
            protected[placeholder] = token
            tokens.append(placeholder)
        else:
            tokens.append(token)
    out = strip_nlq_period_expressions(" ".join(tokens))
    for placeholder, token in protected.items():
        out = out.replace(placeholder, token)
    return out


def get_nlq_period_action_class(action: str) -> str:
    """Return the canonical NLQ period policy class without importing UI code."""
    try:
        from app.sims.nlq.action_inventory import implemented_actions

        for spec in implemented_actions():
            if spec.canonical_action != str(action or "").strip():
                continue
            if spec.handler_kind == "analytics":
                if spec.canonical_action in {"품목별 재고부족현황", "매입처별 재고부족 현황"}:
                    return "current_inventory_analysis"
                return "aggregate_analysis"
            if spec.handler_target.endswith("product_flow_service.get_product_flow_result"):
                return "single_entity_history"
            if spec.handler_target.endswith("product_inventory_service.get_product_inventory_result"):
                return "inventory_movement"
            if spec.handler_target.endswith("rddbc210_service.get_rddbc210_result") or spec.handler_target.endswith("rddbc220_service.get_rddbc220_result"):
                return "inventory_snapshot"
            if spec.handler_kind == "erp_table":
                from app.sims.meta.erp_table_feature_registry import get_action_spec

                registered = get_action_spec(spec.canonical_action)
                if registered:
                    return registered[1].nlq_period_policy
                return "list_detail"
            if spec.handler_kind == "io_service":
                return "list_detail"
    except Exception:
        pass
    return "other"


def _has_period_param(params: Dict[str, Any]) -> bool:
    return any(clean_text((params or {}).get(key)) for key in (
        "date_from", "date_to", "month_from", "month_to",
    ))


def _has_explicit_value(params: Dict[str, Any], keys: tuple[str, ...]) -> bool:
    for key in keys:
        value = (params or {}).get(key)
        if isinstance(value, (list, tuple, set)):
            if any(clean_text(item) for item in value):
                return True
        elif clean_text(value):
            return True
    return False


_NLQ_EXPLICIT_CONDITION_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("product", ("physic_cd", "physic_nm")),
    ("product_category", (
        "product_group_cd", "product_group_nm", "product_di", "product_di_list",
        "dashboard_product_di_list", "product_class", "product_class_list",
        "dashboard_product_class_list", "product_di_nm", "product_di_semantic_group",
        "product_prescription_semantic",
    )),
    ("manufacturer", ("maker_cd", "maker_nm", "product_ven_cd", "product_ven_nm")),
    ("vendor", (
        "ven_cd", "ven_nm", "buy_cd", "buy_nm", "sale_cd", "sale_nm",
        "order_cd", "order_nm", "real_ven_cd", "real_ven_nm",
        "order_vendor_cd", "order_vendor_nm", "cost_apply_cd", "cost_apply_nm",
        "stock_apply_cd", "stock_apply_nm", "expected_vendor_cd", "expected_vendor_nm",
        "real_vendor_cd", "real_vendor_nm",
    )),
    ("stock", ("stock_cd", "stock_cds", "stock_cd_list", "stock_nm")),
    ("outbound_frequency", ("frequency_grade",)),
    ("salesperson", ("sales_man", "sales_man_nm", "salesperson_cd", "salesperson_nm")),
    ("region", ("region_cd", "region_nm")),
    ("io_type", ("io_gu", "io_gu_list", "io_gu_prefix")),
    ("status", ("status_code", "has_outstanding")),
)


def get_nlq_explicit_condition_names(
    params: Dict[str, Any],
    condition_sources: Optional[Mapping[str, Any]] = None,
) -> list[str]:
    """Return only user-parsed, result-narrowing condition categories."""
    names = [
        name
        for name, keys in _NLQ_EXPLICIT_CONDITION_GROUPS
        if _has_explicit_value(params, keys)
    ]
    sources = dict(condition_sources or {})
    unlabeled_source = clean_text(
        sources.get("unlabeled_name") or sources.get("nlq_unlabeled_name")
    ).lower()
    if (
        unlabeled_source in {"explicit", "explicit_clear"}
        and clean_text((params or {}).get("nlq_unlabeled_name"))
    ):
        names.append("unlabeled_search")
    return list(dict.fromkeys(names))


def _policy_today(params: Dict[str, Any], today: date | None) -> date:
    """Resolve a testable policy date without treating it as a user period."""
    if today is not None:
        return today
    for key in ("policy_date", "as_of_date"):
        raw = clean_text((params or {}).get(key))
        if re.fullmatch(r"\d{8}", raw):
            try:
                return date(int(raw[:4]), int(raw[4:6]), int(raw[6:8]))
            except ValueError:
                pass
    return date.today()


def _subtract_months(month_start: date, months: int) -> date:
    index = month_start.year * 12 + (month_start.month - 1) - int(months)
    return date(index // 12, index % 12 + 1, 1)


def apply_nlq_default_period_policy(
    params: Dict[str, Any],
    action: str,
    *,
    today: date | None = None,
    condition_sources: Optional[Mapping[str, Any]] = None,
) -> tuple[Dict[str, Any], Dict[str, Any]]:
    """Apply one canonical NLQ default-period policy after parsing user input.

    The function receives parser output before company or screen defaults are
    injected, so its condition list remains limited to user-specified filters.
    """
    out = dict(params or {})
    action_class = get_nlq_period_action_class(action)
    # Parser may have populated a legacy default range before the canonical
    # action is known. That is not a user-specified period and must not win
    # over this policy.
    parser_default_date = clean_text(out.get("_default_date_applied")).upper() == "Y"
    parsed_period_kind = clean_text(out.pop(_NLQ_PERIOD_KIND_KEY, ""))
    explicit_period_present = _has_period_param(out) and not parser_default_date
    explicit_period_kind = parsed_period_kind or ("explicit_period" if explicit_period_present else "")
    explicit_condition_names = get_nlq_explicit_condition_names(out, condition_sources)
    policy = {
        "action": str(action or "").strip(),
        "action_class": action_class,
        "explicit_period_present": explicit_period_present,
        "explicit_condition_names": explicit_condition_names,
        "explicit_condition_count": len(explicit_condition_names),
        "default_policy": explicit_period_kind or "none",
        "policy_reason": "explicit_period" if explicit_period_present else "not_applicable",
        "auto_applied": False,
        "final_date_from": clean_text(out.get("date_from")),
        "final_date_to": clean_text(out.get("date_to")),
    }

    if clean_text(out.get("_default_month_applied")):
        policy.update({
            "explicit_period_present": False,
            "default_policy": "current_month_snapshot",
            "policy_reason": "monthly_inventory",
            "auto_applied": True,
        })
        return out, policy

    if explicit_period_present and action_class != "current_inventory_analysis":
        # For order lookup a calendar month is still a user-specified order
        # period, never a list-detail default.  Keep the common month parser
        # intact while making the action policy explicit for downstream NLQ
        # provenance and default-overwrite protection.
        if str(action or "").strip() == "발주조회" and explicit_period_kind == "calendar_month":
            policy["default_policy"] = "explicit_period"
        return out, policy

    if action_class == "explicit_only":
        policy.update({
            "default_policy": "explicit_only",
            "policy_reason": "registered_action_explicit_period_only",
        })
        return out, policy

    current_day = _policy_today(out, today)
    if action_class == "current_inventory_analysis":
        evaluation_day = current_day
        explicit_evaluation = clean_text(out.get("date_to") or out.get("date_from"))
        if explicit_evaluation and re.fullmatch(r"\d{8}", explicit_evaluation):
            try:
                evaluation_day = date(
                    int(explicit_evaluation[:4]),
                    int(explicit_evaluation[4:6]),
                    int(explicit_evaluation[6:8]),
                )
            except ValueError:
                evaluation_day = current_day
        completed_month_end = evaluation_day.replace(day=1) - timedelta(days=1)
        date_from = _subtract_months(completed_month_end.replace(day=1), 5)
        date_to = evaluation_day
        out["_shortage_evaluation_date"] = evaluation_day.strftime("%Y%m%d")
        out["_shortage_analysis_date_from"] = date_from.strftime("%Y%m%d")
        out["_shortage_analysis_date_to"] = completed_month_end.strftime("%Y%m%d")
        default_policy = "current_evaluation_completed_6months"
        policy_reason = "stock_shortage_current_evaluation"
    elif action_class == "aggregate_analysis":
        completed_month_end = current_day.replace(day=1) - timedelta(days=1)
        date_from = _subtract_months(completed_month_end.replace(day=1), 5)
        date_to = completed_month_end
        default_policy = "completed_6months"
        policy_reason = "analytics_completed_months"
    elif action_class == "single_entity_history":
        date_from = current_day - timedelta(days=6)
        default_policy = "recent_7days"
        policy_reason = "single_product_history"
    elif action_class == "inventory_movement":
        # 제품재고현황/제품재고장은 입출고 계산을 포함하는 월 조회다.
        # 조건 유무와 무관하게 기간이 없으면 현재월 시작일부터 평가일까지
        # 동일하게 잡는다.
        date_from = current_day.replace(day=1)
        default_policy = "current_month_inventory"
        policy_reason = "inventory_month_query"
    elif action_class == "list_detail":
        if explicit_condition_names:
            date_from = current_day - timedelta(days=30)
            default_policy = "rolling_1month"
            policy_reason = "explicit_condition"
        else:
            date_from = current_day
            default_policy = "today"
            policy_reason = "no_explicit_condition"
    else:
        return out, policy

    out["date_from"] = date_from.strftime("%Y%m%d")
    out["date_to"] = date_to.strftime("%Y%m%d") if action_class in {"aggregate_analysis", "current_inventory_analysis"} else current_day.strftime("%Y%m%d")
    out["month_from"] = date_from.strftime("%Y%m")
    out["month_to"] = out["date_to"][:6]
    out.pop("_default_date_applied", None)
    policy.update({
        "default_policy": default_policy,
        "policy_reason": policy_reason,
        "auto_applied": True,
        "final_date_from": out["date_from"],
        "final_date_to": out["date_to"],
    })
    return out, policy


def _apply_date_params_for_product_flow(params: Dict[str, Any], text: str) -> Dict[str, Any]:
    """
    제품수불현황은 실제 조회에 date_from/date_to가 필요하다.
    2024~2026 같은 연도 표현 또는 202605 같은 월 표현을 date range로 보정한다.
    """
    out = dict(params or {})

    date_from = clean_text(out.get("date_from"))
    date_to = clean_text(out.get("date_to"))

    # 이미 일자 범위가 있으면 월만 보조로 채운다.
    if date_from or date_to:
        # 일자 조건이 명확하면 기준월은 일자에서 다시 만든다.
        if date_from:
            out["month_from"] = date_from[:6]
        if date_to:
            out["month_to"] = date_to[:6]
        elif date_from:
            out["month_to"] = date_from[:6]
        return out
    
    month_from = clean_text(out.get("month_from"))
    month_to = clean_text(out.get("month_to"))

    # 2024~2026 같은 4자리 연도 범위 보정
    if not month_from and not month_to:
        year_params = _extract_year_range_as_months(text)
        if year_params:
            out.update(year_params)
            out["_year_month_range_applied"] = "Y"
            month_from = clean_text(out.get("month_from"))
            month_to = clean_text(out.get("month_to"))

    # 월 범위를 일자로 변환
    if month_from and not clean_text(out.get("date_from")):
        out["date_from"] = f"{month_from[:6]}01"

    if month_to and not clean_text(out.get("date_to")):
        out["date_to"] = _last_day_from_yyyymm(month_to[:6])

    return out

def _apply_date_params_for_product_inventory(params: Dict[str, Any], text: str) -> Dict[str, Any]:
    """
    제품재고현황/제품재고장은 실제 조회에 date_from/date_to가 필요하다.
    제품수불현황과 동일하게 2023~2026, 202605 같은 기간 표현을 date range로 보정한다.
    """
    out = dict(params or {})
    raw_date_from = clean_text(out.get("date_from"))
    raw_date_to = clean_text(out.get("date_to"))
    raw_month_from = clean_text(out.get("month_from"))
    raw_month_to = clean_text(out.get("month_to"))
    if raw_date_from or raw_date_to:
        out["source_path"] = "date_exact"
    elif raw_month_from or raw_month_to or clean_text(out.get(_NLQ_PERIOD_KIND_KEY)) == "calendar_month":
        out["source_path"] = "monthly"
    else:
        out["source_path"] = "monthly"
    out = _apply_date_params_for_product_flow(out, text)
    date_from = clean_text(out.get("date_from"))
    date_to = clean_text(out.get("date_to"))

    # A single explicit day is an inventory movement cutoff, not a one-day
    # movement query. Preserve explicit ranges, including a same-day range.
    has_explicit_range = bool(
        re.search(r"(?:~|부터|까지|에서|\bto\b|\d{8}\s*-\s*\d{8})", text or "", re.IGNORECASE)
    )
    if date_from and date_from == date_to and not has_explicit_range:
        out["date_from"] = f"{date_to[:6]}01"
        out["month_from"] = date_to[:6]

    # 명시 일자 범위의 잔여 문구가 제품명으로 잘못 남는 경우 제거한다.
    # 예: "2026년 8월 1일부터 8월 19일까지 제품재고장"
    #     -> physic_nm="1일부터 19일까지" 제거
    if clean_text(out.get("source_path")) == "date_exact":
        product_name = clean_text(out.get("physic_nm"))
        if (
            product_name
            and re.search(r"(?:년|월|일|부터|까지|에서|~|/|-|\.)", product_name)
            and re.fullmatch(r"[0-9\s년월일부터까지에서./~\-]+", product_name)
        ):
            out.pop("physic_nm", None)

    return out

_NAMED_CONDITION_VALUE_KEYS = (
    "physic_nm", "maker_nm", "product_ven_nm", "ven_nm", "buy_nm",
    "sale_nm", "order_nm", "real_ven_nm", "sales_man_nm", "stock_nm",
    "stock_apply_nm", "product_group_nm", "product_di_nm", "product_class_nm",
    "ven_group_nm", "ven_kind_nm", "add_nm", "mod_nm", "region_nm",
)


def _action_suffix_phrases(action: str) -> tuple[str, ...]:
    """Return registered action labels that are safe to remove only at value tails."""
    normalized_action = str(action or "").strip()
    phrases = {normalized_action}
    try:
        from app.sims.nlq.action_inventory import implemented_actions

        for spec in implemented_actions():
            phrases.add(str(spec.canonical_action or "").strip())
            phrases.add(str(spec.panel_action or "").strip())
            phrases.update(str(alias or "").strip() for alias in spec.label_aliases)
    except Exception:
        pass

    # These are parser-supported aliases for the two product services.  They
    # are action labels, not value-specific exceptions.
    phrases.update(_PRODUCT_FLOW_WORDS)
    phrases.update(_PRODUCT_INVENTORY_WORDS)

    # Detail routing accepts compact transaction phrases such as 입고현황 and
    # 출고내역 even though the canonical actions are 입고/출고명세 조회. Build
    # those value boundaries from the shared routing vocabulary so FIELD +
    # VALUE + ACTION and ACTION + FIELD + VALUE produce identical parameters.
    detail_roots: tuple[str, ...] = ()
    if normalized_action.startswith("입고"):
        detail_roots = ("입고", "매입")
    elif normalized_action.startswith("출고"):
        detail_roots = ("출고", "매출")
    for root in detail_roots:
        for signal in (*_TRANSACTION_SIGNAL_WORDS, *_MASTER_QUERY_WORDS):
            phrases.add(f"{root}{signal}")
            phrases.add(f"{root} {signal}")
    return tuple(sorted((item for item in phrases if item), key=len, reverse=True))


def sanitize_io_named_condition_values(
    params: Dict[str, Any],
    *,
    action: str,
) -> Dict[str, Any]:
    """Remove a trailing resolved action phrase from parsed named conditions.

    Label-based parsing intentionally captures the rest of a sentence.  This
    shared boundary prevents a final action phrase (for example ``출고명세
    조회``) from becoming part of a manufacturer, vendor, or product value.
    It only removes registered action labels at the *end* of a value.
    """
    out = dict(params or {})
    suffixes = _action_suffix_phrases(action)
    cleaned_fields: list[tuple[str, int, int]] = []

    for key in _NAMED_CONDITION_VALUE_KEYS:
        raw_value = clean_text(out.get(key))
        if not raw_value:
            continue
        if _QUOTED_VALUE.fullmatch(raw_value):
            out[key] = raw_value[1:-1]
            continue

        value = raw_value
        for phrase in suffixes:
            # Canonical labels may include 조회/현황/목록 themselves.  The
            # shortened form is also accepted only when it is a value tail.
            base = re.sub(r"\s*(?:조회|현황|목록|검색|확인)\s*$", "", phrase).strip()
            for candidate in (phrase, base):
                if not candidate:
                    continue
                pattern = rf"(?:\s+|,\s*){re.escape(candidate)}(?:\s*(?:조회|현황|목록|검색|확인))?\s*$"
                stripped = re.sub(pattern, "", value).strip()
                if stripped != value:
                    value = stripped
                    break
            if value != raw_value:
                break

        value = _trim_named_list(value)
        if value != raw_value:
            out[key] = value
            cleaned_fields.append((key, len(raw_value), len(value)))

    if cleaned_fields:
        # Do not emit business values or inject diagnostics into service
        # parameters. The log is limited to field names and value lengths.
        log.info(
            "[nlq.condition_cleanup] action=%s suffix_removed=%s fields=%s value_lengths=%s",
            str(action or ""),
            True,
            [field for field, _, _ in cleaned_fields],
            [(before, after) for _, before, after in cleaned_fields],
        )
    return out


def _apply_date_params_for_io_detail(params: Dict[str, Any], text: str) -> Dict[str, Any]:
    """
    입고명세/출고명세/거래명세서/세금계산서 같은 일자 기준 조회에서
    2026, 2024~2026, 202605 같은 표현을 date_from/date_to로 보정한다.
    """
    out = dict(params or {})

    date_from = clean_text(out.get("date_from"))
    date_to = clean_text(out.get("date_to"))

    if date_from or date_to:
        # 일자 조건이 명확하면 기준월은 일자에서 다시 만든다.
        # _extract_month_range()가 YYYY-MM-DD의 일부를 월로 오인해
        # month_from=202600 같은 값을 만든 경우를 방지한다.
        if date_from:
            out["month_from"] = date_from[:6]
        if date_to:
            out["month_to"] = date_to[:6]
        elif date_from:
            out["month_to"] = date_from[:6]
        return out
    
    month_from = clean_text(out.get("month_from"))
    month_to = clean_text(out.get("month_to"))

    if not month_from and not month_to:
        year_params = _extract_year_range_as_months(text)
        if year_params:
            out.update(year_params)
            out["_year_month_range_applied"] = "Y"
            month_from = clean_text(out.get("month_from"))
            month_to = clean_text(out.get("month_to"))

    if month_from and not clean_text(out.get("date_from")):
        out["date_from"] = f"{month_from[:6]}01"

    if month_to and not clean_text(out.get("date_to")):
        out["date_to"] = _last_day_from_yyyymm(month_to[:6])

    return out

def _ensure_default_date_range_for_heavy_check(params: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(params or {})
    if (
        clean_text(out.get("date_from"))
        or clean_text(out.get("date_to"))
        or clean_text(out.get("month_from"))
        or clean_text(out.get("month_to"))
    ):
        return out

    today = date.today()
    first_day = today.replace(day=1)

    out["date_from"] = first_day.strftime("%Y%m%d")
    out["date_to"] = today.strftime("%Y%m%d")
    out["_default_date_applied"] = "Y"
    return out

def _apply_month_params_for_monthly_stock(params: Dict[str, Any], text: str) -> Dict[str, Any]:
    out = dict(params or {})

    # date_from/date_to 로 들어온 경우 월집계용 month_from/month_to 로 보정
    date_from = clean_text(out.get("date_from"))
    date_to = clean_text(out.get("date_to"))

    if not clean_text(out.get("month_from")) and date_from:
        out["month_from"] = date_from[:6]

    if not clean_text(out.get("month_to")) and date_to:
        out["month_to"] = date_to[:6]

    # 2025 같은 4자리 연도는 202501~202512 로 해석
    if (
        not clean_text(out.get("month_from"))
        and not clean_text(out.get("month_to"))
        and not clean_text(out.get("date_from"))
        and not clean_text(out.get("date_to"))
    ):
        year_params = _extract_year_range_as_months(text)
        if year_params:
            out.update(year_params)
            out["_year_month_range_applied"] = "Y"

    # 월도 일자도 연도도 없으면 이번 달 기본 적용
    if (
        not clean_text(out.get("month_from"))
        and not clean_text(out.get("month_to"))
        and not clean_text(out.get("date_from"))
        and not clean_text(out.get("date_to"))
    ):
        this_month = date.today().strftime("%Y%m")
        out["month_from"] = this_month
        out["month_to"] = this_month
        out["_default_month_applied"] = "Y"
        
    # 월집계에서 매입/입고, 매출/출고 방향을 별도 조건으로 보관
    # 매입처/매출처라는 단어는 거래처 속성이므로 방향 조건으로 보지 않음
    if "입고" in text or ("매입" in text and "매입처" not in text):
        out["stock_side"] = "in"
    elif "출고" in text or ("매출" in text and "매출처" not in text):
        out["stock_side"] = "out"

    return out

def _extract_code(text: str, label: str, digits: int) -> Optional[str]:
    patterns = [
        rf"{label}\s*[:=]?\s*(\d{{{digits}}})",
        rf"{label}\s+(\d{{{digits}}})",
    ]
    for pat in patterns:
        m = re.search(pat, text)
        if m:
            return m.group(1)
    return None


def _is_product_code_token(value: Any, *, explicit: bool = False) -> bool:
    """제품코드는 숫자 변환 없이 5자리 업무코드 문자열로만 판정한다."""
    token = str(value or "").strip()
    if re.fullmatch(r"\d{5}", token):
        return True
    if explicit and re.fullmatch(r"[A-Za-z0-9]{5}", token):
        return True
    return bool(
        re.fullmatch(r"[A-Za-z0-9]{5}", token)
        and re.search(r"\d", token)
    )


def extract_labeled_product_code(text: str, *, generic_only: bool = False) -> Optional[str]:
    """명시적인 제품코드/제품 5자리 조건을 문자열 그대로 추출한다."""
    t = _norm(text)
    for match in re.finditer(
        r"(?P<label>제품코드|제품)\s*[:=]?\s*(?P<code>[A-Za-z0-9]{5})(?![A-Za-z0-9])",
        t,
    ):
        label = match.group("label")
        if generic_only and label != "제품":
            continue
        code = match.group("code")
        if _is_product_code_token(code, explicit=(label == "제품코드")):
            return code
    return None


def _extract_product_code_for_io(text: str) -> Optional[str]:
    """IO 문장의 명시·단독 제품코드를 문자열 그대로 추출한다."""
    t = _norm(text)
    labeled_code = extract_labeled_product_code(t)
    if labeled_code:
        return labeled_code

    if _has_any(t, _PRODUCT_IO_WORDS):
        # An unlabeled five-digit product code cannot be the value of a
        # different explicit code label, notably 재고위치 00001.
        residual = re.sub(r"재고위치(?:코드)?\s*[:=]?\s*\d{1,6}(?:\s*[,/]\s*\d{1,6})*", " ", t)
        residual = MANUFACTURER_CODE.sub(" ", residual)
        for match in re.finditer(r"(?<![A-Za-z0-9])([A-Za-z0-9]{5})(?![A-Za-z0-9])", residual):
            code = match.group(1)
            if _is_product_code_token(code):
                return code
    return None

def _extract_code_flex(text: str, label: str, min_digits: int = 1, max_digits: int = 6) -> Optional[str]:
    patterns = [
        rf"{label}\s*[:=]?\s*(\d{{{min_digits},{max_digits}}})",
        rf"{label}\s+(\d{{{min_digits},{max_digits}}})",
    ]
    for pat in patterns:
        m = re.search(pat, text)
        if m:
            return m.group(1)
    return None


def _extract_product_inventory_frequency_grade(text: str) -> str:
    """Extract only an explicitly labelled product-inventory frequency filter."""
    compact = re.sub(r"\s+", "", _norm(text))
    if not compact:
        return ""
    grade_pattern = "|".join(re.escape(grade) for grade in EXTENDED_FREQUENCY_PROJECTION_GRADES)
    match = re.search(
        rf"출고빈도(?:등급|구분)?(?:[:=])?(전체|{grade_pattern}|빈도자료부족|자료부족)",
        compact,
        flags=re.IGNORECASE,
    )
    if not match:
        return ""
    value = match.group(1)
    return FREQUENCY_INSUFFICIENT_GRADE if value in {"빈도자료부족", "자료부족"} else value.upper()


def _remove_product_inventory_frequency_phrase(params: Dict[str, Any], frequency_grade: str) -> Dict[str, Any]:
    """Keep an explicit frequency phrase from becoming a product-name condition."""
    if not frequency_grade:
        return params
    out = dict(params or {})
    product_name = clean_text(out.get("physic_nm"))
    compact = re.sub(r"\s+", "", product_name)
    grade_pattern = "|".join(re.escape(grade) for grade in EXTENDED_FREQUENCY_PROJECTION_GRADES)
    if re.fullmatch(
        rf"출고빈도(?:등급|구분)?(?:[:=])?(전체|{grade_pattern}|빈도자료부족|자료부족)(?:조회)?",
        compact,
        flags=re.IGNORECASE,
    ):
        out.pop("physic_nm", None)
    return out


_PRODUCT_INVENTORY_GRADE_PHRASE = re.compile(
    r"(?:품목\s*)?(?:손익|기여(?:도)?)(?:\s*등급)?\s*[:=]?\s*(?:[A-EX]|등급\s*자료\s*부족|자료\s*부족)(?:\s*등급)?",
    re.IGNORECASE,
)


def extract_product_inventory_grade_filters(text: str) -> Dict[str, str]:
    """Parse labelled profit/contribution grades for both inventory routes."""
    compact = re.sub(r"\s+", "", _norm(text))
    filters: Dict[str, str] = {}
    for key, label in (("profit_grade", "손익"), ("contribution_grade", "기여(?:도)?")):
        match = re.search(
            rf"(?:품목)?{label}(?:등급)?[:=]?(등급자료부족|자료부족|[A-EX])(?:등급)?",
            compact,
            re.IGNORECASE,
        )
        if match:
            value = match.group(1)
            filters[key] = "자료 부족" if "자료부족" in value else value.upper()
    return filters


def remove_product_inventory_grade_phrases(text: str) -> str:
    """Do not resolve a labelled grade as a product or manufacturer name."""
    return _PRODUCT_INVENTORY_GRADE_PHRASE.sub(" ", str(text or ""))


def remove_outbound_frequency_phrase(text: str) -> str:
    """Keep a labelled outbound-frequency condition out of entity resolution."""
    grade_pattern = "|".join(re.escape(grade) for grade in EXTENDED_FREQUENCY_PROJECTION_GRADES)
    return re.sub(
        rf"출고빈도(?:등급|구분)?\s*(?:[:=])?\s*(?:전체|{grade_pattern}|빈도\s*자료\s*부족|자료\s*부족)",
        " ",
        str(text or ""),
        flags=re.IGNORECASE,
    )


def _normalize_stock_code_token(value: str) -> str:
    digits = re.sub(r"[^0-9]", "", str(value or ""))
    if not digits:
        return ""

    # 업무코드 자릿수는 Rddbc010.Rd01_Col_Num 기준이다.
    # 여기서 임의로 5자리/6자리 보정하지 않는다.
    # 예: 00001은 00001 그대로, 000001은 000001 그대로 둔다.
    if 1 <= len(digits) <= 6:
        return digits

    return ""

def _extract_stock_codes(text: str) -> list[str]:
    codes: list[str] = []

    # 재고위치 000001,000002 / 재고위치코드 1/2 형태만 코드로 인정
    # 공백 뒤의 2026 같은 연도는 재고위치코드로 잡지 않는다.
    block_matches = re.findall(
        r"(?:재고위치코드|재고위치)\s*[:=]?\s*(\d{1,6}(?:\s*[,/]\s*\d{1,6})*)",
        text,
    )

    for block in block_matches:
        for raw_code in re.findall(r"\d{1,6}", block):
            # 2025, 2026 같은 단독 연도는 재고위치코드가 아니다.
            if re.fullmatch(r"(?:19|20)\d{2}", raw_code):
                continue

            code = _normalize_stock_code_token(raw_code)
            if code and code not in codes:
                codes.append(code)

    return codes


_ALL_STOCK_LOCATIONS_RE = re.compile(
    r"(?:(?:전체|모든|전)\s*(?:재고\s*위치|창고)|(?:재고\s*위치|창고)\s*전체)"
)


def _has_explicit_all_stock_locations(text: str) -> bool:
    """Return whether the question explicitly clears the stock-location scope."""
    return bool(_ALL_STOCK_LOCATIONS_RE.search(_norm(text)))

_NAME_STOP_WORDS = (
    # 공통 종료어
    "조회", "검색", "보여줘", "알려줘", "찾아줘", "찾아", "목록",
    "기준", "으로", "로", "만", "중", "그리고", "및",

    # 입출고/재고/수불 액션어
    "현황", "수불", "수불부", "수불현황",
    "제품수불", "제품수불부", "제품수불현황",
    "재고", "재고장", "재고현황",
    "제품재고장", "제품재고현황",
    "제품정보", "제품 정보",
    "실수불", "장부수불", "실재고", "장부재고",
    "입출고일자", "명세서일자",

    # 제품재고장 조건/기준어
    "총평균단가", "최종매입가", "기준가", "현보험약가",
    "제조사", "발주처", "매입처",
    "제품그룹명", "제품그룹",
    "제품구분명", "제품구분", "구분명",
    "제품분류명", "제품분류", "분류명",

    # 분석/KPI 액션어
    # extract_params()를 분석/KPI NLQ에서도 재사용하므로
    # "제조사명 일동 품목별 매출 예상 조회" 같은 문장에서
    # 조건값이 "일동 품목별 매출 예상"으로 길어지는 것을 방지한다.
    "품목별",
    "매출",
    "매출추세",
    "매출예상",
    "예상매출",
    "예상",
    "추세",
    "요약",
    "요약표",
    "분석",
    "KPI",
    "kpi",
    "재고부족",
    "부족현황",
    "부족",
)

_MANUFACTURER_GROUPING_LABELS = frozenset(("제조사", "제조사명", "제약사", "제약사명"))
_GROUPING_SUFFIX_FOLLOWING_WORDS = (
    "매출", "추세", "집계", "분석", "조회", "예상", "재고", "부족", "현황",
    "기준", "목록", "TOP", "top", "상위",
)


def _named_filter_label_pattern(label: str) -> str:
    """Match a role label without treating its grouping suffix as a name."""
    pattern = re.escape(label)
    if label == "거래처":
        return r"거래처(?!그룹|종류|코드)"
    if label == "그룹명":
        return r"(?<!거래처)그룹명"
    if label not in _MANUFACTURER_GROUPING_LABELS:
        return pattern

    following = "|".join(_GROUPING_SUFFIX_FOLLOWING_WORDS)
    return rf"{pattern}(?!\s*별(?:로)?(?=\s*(?:{following}|$)))"

def _looks_like_date_token(value: str) -> bool:
    """
    제품명/거래처명 같은 명칭 추출 중 날짜/월/연도 토큰을 만나면
    그 뒤를 조건값으로 보지 않기 위한 판정.

    예:
    - 2025
    - 202501
    - 20250101
    - 2026-04
    - 2026-04-19
    - 2026-04-19~2026-05-19
    """
    raw = str(value or "").strip()
    if not raw:
        return False

    compact = re.sub(r"\s+", "", raw)

    # YYYY-MM-DD / YYYY.MM.DD / YYYY/MM/DD 단일 또는 범위
    if re.fullmatch(
        r"(?:19|20)\d{2}[-./]\d{1,2}[-./]\d{1,2}"
        r"(?:(?:~|부터|에서|to)(?:19|20)\d{2}[-./]\d{1,2}[-./]\d{1,2})?",
        compact,
        flags=re.IGNORECASE,
    ):
        return True

    # YYYY-MM / YYYY.MM / YYYY/MM 단일 또는 범위
    if re.fullmatch(
        r"(?:19|20)\d{2}[-./]\d{1,2}"
        r"(?:(?:~|부터|에서|to)(?:19|20)\d{2}[-./]\d{1,2})?",
        compact,
        flags=re.IGNORECASE,
    ):
        return True

    # YYYY년MM월DD일 / YYYY년MM월
    if re.fullmatch(
        r"(?:19|20)\d{2}년\d{1,2}월(?:\d{1,2}일?)?"
        r"(?:(?:~|부터|에서|to)(?:19|20)\d{2}년\d{1,2}월(?:\d{1,2}일?)?)?",
        compact,
        flags=re.IGNORECASE,
    ):
        return True

    if re.search(r"[A-Za-z가-힣]", re.sub(r"년|월|일|부터|까지|에서|to", "", raw)):
        return False
    s = re.sub(r"[^0-9]", "", raw)
    if not s:
        return False

    # 4자리 연도: 2025
    if len(s) == 4:
        try:
            y = int(s)
            return 1900 <= y <= 2099
        except Exception:
            return False

    # YYYYMM / YYYYMMDD
    if len(s) in (6, 8):
        return True

    # YYYYMMDD~YYYYMMDD처럼 붙은 범위
    if len(s) == 16 and re.fullmatch(r"(?:19|20)\d{6}(?:19|20)\d{6}", s):
        return True

    # YYYYMM~YYYYMM처럼 붙은 범위
    if len(s) == 12 and re.fullmatch(r"(?:19|20)\d{4}(?:19|20)\d{4}", s):
        return True

    return False

def _trim_named_value(value: str) -> str:
    v = _norm(value)
    if not v:
        return ""
    literal = _QUOTED_VALUE.match(v)
    if literal:
        return literal[0]

    # 날짜 범위 제거 후 남는 "~", "-", "/" 같은 기호가
    # 제품명/거래처명 앞뒤에 붙지 않도록 정리한다.
    v = re.sub(r"^[\s~\-–—:/,.]+", "", v).strip()
    v = re.sub(r"[\s~\-–—:/,.]+$", "", v).strip()

    if not v:
        return ""

    # 값 전체가 날짜/월/연도 토큰인 경우만 제거한다.
    # 기존처럼 문자열 안에 날짜가 포함됐다는 이유만으로 전체를 버리면
    # "삼진제약 2023~2026년 조회" 같은 제조사명이 사라진다.
    date_only_text = re.sub(r"\s+", "", v)

    if re.fullmatch(r"(?:(?:19|20)\d{2}|(?:19|20)\d{4}|(?:19|20)\d{6})", date_only_text):
        return ""
    if re.fullmatch(r"(?:(?:19|20)\d{2}|(?:19|20)\d{4}|(?:19|20)\d{6})년?", date_only_text):
        return ""
    if re.fullmatch(
        r"(?:(?:19|20)\d{2}|(?:19|20)\d{4}|(?:19|20)\d{6})\s*(?:~|-|부터|에서|to)\s*(?:(?:19|20)\d{2}|(?:19|20)\d{4}|(?:19|20)\d{6})년?",
        v,
        flags=re.IGNORECASE,
    ):
        return ""

    for sep in [",", "/", " / ", " , ", " 그리고 ", " 및 "]:

        if sep in v:
            v = v.split(sep, 1)[0].strip()

    parts = v.split()
    kept: list[str] = []
    for index, p in enumerate(parts):
        if re.match(r"^(?:이달|(?:이번|지난)\s*(?:달|월)|오늘|어제|그저께)(?:\s|$)", " ".join(parts[index:])):
            break
        if _looks_like_date_token(p):
            break
        if p in _NAME_STOP_WORDS:
            break
        kept.append(p)

    return " ".join(kept).strip()

def _extract_vendor_name_before_side_label(text: str, labels: tuple[str, ...]) -> str:
    """
    '한미 매입처 거래내역 조회'처럼
    거래처명이 매입처/매출처 라벨 앞에 오는 표현을 보정한다.
    """
    t = _norm(text)
    if not t:
        return ""

    labels_sorted = sorted(labels, key=len, reverse=True)
    labels_pat = "|".join(re.escape(x) for x in labels_sorted)

    m = re.search(rf"(.+?)\s*(?:{labels_pat})(?:에서|의)?(?:\s|$)", t)
    if not m:
        return ""

    prefix = _norm(m.group(1))

    # 앞쪽에 붙은 action/불필요어 제거
    prefix = re.sub(
        r"(입고명세|출고명세|거래명세서\s*공통|세금계산서\s*공통|"
        r"입고|출고|매입|매출|명세|내역|거래내역|조회|검색|보여줘|알려줘)",
        " ",
        prefix,
    )

    prefix = _norm(prefix)
    if not prefix:
        return ""

    # 여러 단어가 남으면 마지막 단어를 거래처명 후보로 본다.
    parts = [p for p in prefix.split() if p and not _looks_like_date_token(p)]
    if not parts:
        return ""

    return _trim_named_value(parts[-1])

def _extract_vendor_name_before_side_label(text: str, labels: tuple[str, ...]) -> str:
    """
    '한미 매입처 거래내역 조회',
    '한미 매입처에서 거래내역 조회',
    '대학약국 매출처 거래내역 조회'
    처럼 거래처명이 매입처/매출처 라벨 앞에 오는 표현을 보정한다.
    """
    t = _norm(text)
    if not t:
        return ""

    labels_sorted = sorted(labels, key=len, reverse=True)
    labels_pat = "|".join(re.escape(x) for x in labels_sorted)

    m = re.search(rf"(.+?)\s*(?:{labels_pat})(?:에서|의)?(?:\s|$)", t)
    if not m:
        return ""

    prefix = _norm(m.group(1))

    # 앞쪽 action/불필요어 제거 후 마지막 단어를 거래처명 후보로 사용
    prefix = re.sub(
        r"(입고명세|출고명세|거래명세서\s*공통|세금계산서\s*공통|"
        r"입고|출고|매입|매출|명세|내역|거래내역|조회|검색|보여줘|알려줘)",
        " ",
        prefix,
    )
    prefix = _norm(prefix)

    if not prefix:
        return ""

    parts = [p for p in prefix.split() if p and not _looks_like_date_token(p)]
    if not parts:
        return ""

    return _trim_named_value(parts[-1])

def _normalize_io_detail_vendor_params(
    params: Dict[str, Any],
    *,
    action: str,
    raw: str,
) -> Dict[str, Any]:
    """
    입고/출고 명세의 거래처 조건 보정.

    IO 상세에서는 사용자가 말하는
    - 입고명세 매입처명 XXX
    - 출고명세 매출처명 XXX
    은 제품마스터의 매입처/매출처가 아니라
    실제 명세의 거래처 조건으로 보는 것이 자연스럽다.

    따라서 입고명세의 매입처명은 ven_nm으로,
    출고명세의 매출처명도 ven_nm으로 보정한다.
    """
    out = dict(params or {})
    a = str(action or "").strip()
    t = str(raw or "").strip()

    is_in_detail = a in {
        "입고명세 조회",
        "입고↔거래명세서 검증",
        "입고↔세금계산서 검증",
    }

    is_out_detail = a in {
        "출고명세 조회",
        "출고↔거래명세서 검증",
        "출고↔세금계산서 검증",
    }

    # 입고명세 매입처명 한미 → 거래처명 한미
    if is_in_detail and "매입처" in t:
        prefix_ven_nm = _extract_vendor_name_before_side_label(t, ("매입처명", "매입처"))
        side_label_form = bool(re.search(
            r"(?:매입처명|매입처)(?:에서|의)?(?:\s+(?:거래내역|내역|조회|검색)|$)",
            t,
        ))

        if clean_text(prefix_ven_nm) and side_label_form:
            out["ven_nm"] = clean_text(prefix_ven_nm)
            out.pop("buy_nm", None)
        elif clean_text(out.get("buy_nm")):
            out["ven_nm"] = clean_text(out.get("buy_nm"))
            out.pop("buy_nm", None)
        elif clean_text(prefix_ven_nm):
            out["ven_nm"] = clean_text(prefix_ven_nm)

        if not clean_text(out.get("ven_cd")) and clean_text(out.get("buy_cd")):
            out["ven_cd"] = clean_text(out.get("buy_cd"))
            out.pop("buy_cd", None)

    # 출고명세 매출처명 대학약국 → 거래처명 대학약국
    # 현재 extract_params()는 매출처명을 별도 추출하지 않으므로 여기서 직접 보강한다.
    if is_out_detail and "매출처" in t:
        prefix_ven_nm = _extract_vendor_name_before_side_label(t, ("매출처명", "매출처"))
        sales_ven_nm = prefix_ven_nm or _extract_named_text(t, ("매출처명", "매출처"))
        sales_ven_cd = _extract_code(t, "매출처", 5) or _extract_code(t, "매출처코드", 5)

        if not clean_text(out.get("ven_nm")) and clean_text(sales_ven_nm):
            out["ven_nm"] = clean_text(sales_ven_nm)

        if not clean_text(out.get("ven_cd")) and clean_text(sales_ven_cd):
            out["ven_cd"] = clean_text(sales_ven_cd)

    return out

def _extract_named_text(text: str, labels: tuple[str, ...]) -> Optional[str]:
    """
    라벨 뒤의 명칭 조건을 추출한다.

    주의:
    - "제조사명"과 "제조사"처럼 접두어가 겹치는 라벨이 있으므로
      긴 라벨을 먼저 매칭한다.
    - 실제 값은 _trim_named_value()에서 액션어/날짜/불필요어를 제거한다.
    """
    labels_sorted = sorted(labels, key=len, reverse=True)
    labels_pat = "|".join(_named_filter_label_pattern(x) for x in labels_sorted)

    patterns = [
        rf"(?:{labels_pat})\s*[:：=]?\s*([^\n]+)",
    ]

    for pat in patterns:
        m = re.search(pat, text)
        if m:
            val = _trim_named_list(m.group(1))
            if val:
                return val

    return None


def normalize_current_stock_location_label(text: str) -> str:
    """Normalize a known stock-location label typo only in current-stock requests."""
    if "현재고" not in text:
        return text
    def replace(match: re.Match[str]) -> str:
        if re.search(r"(?:제품명|품목명|상품명)\s*[:：=]?\s*$", text[:match.start()]):
            return match.group(0)
        return "재고위치"
    return re.sub(
        r"(?<![0-9A-Za-z가-힣])제고위치(?=(?:코드|명)?(?:\s|[:：=]|$))",
        replace, text,
    )


def _trim_io_named_value_at_next_label(value: Optional[str]) -> str:
    """Keep one labelled IO value from absorbing the next labelled condition."""
    raw = clean_text(value)
    if not raw:
        return ""
    next_label = re.compile(
        r"\s+(?=(?:제품명|제품코드|제품|제조사명|제조사|제약사명|제약사|발주처명|발주처|"
        r"매입처명|매입처|재고위치명|재고위치|출고빈도등급|출고빈도구분|출고빈도)\s*(?:[:=]|\s))"
    )
    return clean_text(next_label.split(raw, maxsplit=1)[0])


def _trim_named_list(raw: str) -> str:
    """Consume the action/period on the last value, not the rest of the list."""
    from app.services.erp_table_query_service import FilterInputError, split_filter_values

    raw = re.split(r",\s*(?=(?:제품|품목|제약사|제조사|거래처|발주처|재고위치|매입처)(?:코드|명)?\s)", raw)[0]
    if "," not in raw and " + " not in raw:
        return _trim_named_value(raw)
    terms = split_filter_values(raw)
    values = [_trim_named_value(part) for part in terms]
    if not all(values) or any(re.search(r"(?:^|\s)\+(?:\s|$)", term) for term in values):
        raise FilterInputError("명칭과 검색 구분자를 확인해 주세요.")
    return ",".join(dict.fromkeys(values))


def _io_name_labels():
    return (
        ("product_group_nm", ("제품그룹명", "제품그룹")),
        ("product_di_nm", ("제품구분명", "제품구분")),
        ("product_class_nm", ("제품분류명", "제품분류")),
        ("ven_group_nm", ("거래처그룹명", "거래처그룹")),
        ("ven_kind_nm", ("거래처종류명", "거래처종류")),
        ("ven_nm", ("거래처명", "거래처", "매출처명", "매출처")),
        ("physic_nm", ("제품명", "품목명", "상품명", "제품")),
        ("maker_nm", ("제조사명", "제조사", "제약사명", "제약사")),
        ("order_nm", ("발주처명", "발주처")),
        ("buy_nm", ("매입처명", "매입처")),
        ("real_ven_nm", ("실납처명", "실납처")),
        ("sales_man_nm", ("영업담당자명", "영업담당자", "영업사원명", "영업사원")),
        ("stock_nm", ("재고위치명", "재고위치")),
    )


def _extract_io_compound_named_values(text: str) -> dict[str, str]:
    """Extract labelled IO values without letting one label consume the next."""
    raw = _norm(MANUFACTURER_CODE.sub(" ", text))
    if not raw:
        return {}

    label_specs = _io_name_labels()
    def label_pattern(label: str) -> str:
        if label == "제품":
            return r"제품(?!그룹명|그룹|구분명|구분|분류명|분류|코드|명)"
        if label in {"영업사원", "영업담당자"}:
            return rf"{re.escape(label)}(?!코드)"
        return _named_filter_label_pattern(label)

    all_labels = tuple(label for _, labels in label_specs for label in labels) + (
        "출고빈도등급", "출고빈도구분", "출고빈도", "제품코드", "거래처코드",
        "재고위치코드",
    )
    all_labels_pat = "|".join(label_pattern(label) for label in sorted(all_labels, key=len, reverse=True))
    values: dict[str, str] = {}
    for key, labels in label_specs:
        labels_pat = "|".join(label_pattern(label) for label in sorted(labels, key=len, reverse=True))
        match = re.search(
            rf"(?:^|\s)(?:{labels_pat})\s*[:=]?\s*(.+?)(?=\s+(?:{all_labels_pat})\s*(?:[:=]|\s)|$)",
            raw,
        )
        if match:
            value = _trim_named_list(match.group(1))
            if value:
                values[key] = value
    return values

def _extract_implicit_product_name(text: str) -> Optional[str]:
    m = re.search(r"([가-힣A-Za-z0-9._()\-/]+)\s+제품(?:\s|$)", text)
    if not m:
        return None

    cand = _trim_named_value(m.group(1))
    if not cand:
        return None

    if _looks_like_date_token(cand):
        return None

    if cand in {"제품", "제품명", "제품코드"}:
        return None

    return cand

def _extract_product_name_after_label_for_io(text: str) -> Optional[str]:
    """
    IO/재고/수불 NLQ에서 '제품 xxx', '제품명 xxx' 형태의 제품명을 추출한다.

    주의:
    - 원문에는 '제품수불현황'처럼 '제품'이 액션어 안에 들어갈 수 있으므로
      먼저 액션어를 제거한 뒤 라벨을 찾는다.
    - '제품 00029'처럼 5자리 숫자는 제품코드로 보고 제품명으로 반환하지 않는다.
    """
    t = _norm(text)
    if not t:
        return None

    # 액션어 제거: '제품수불현황 제품 스토린액 조회'에서 앞의 제품수불현황 제거
    t = re.sub(
        r"(제품수불현황|제품수불부|제품수불|수불현황|수불부|"
        r"제품재고현황|제품재고장|재고현황|재고장)",
        " ",
        t,
    )
    t = _norm(t)

    m = re.search(
        r"(?:제품명|품목명|상품명)\s*[:=]?\s*([^\n,]+)",
        t,
    )

    if not m:
        # '제품' 단독 라벨만 허용한다.
        # 제품그룹명/제품구분명/제품분류명/제품코드 안의 '제품'은 제품명 라벨로 보면 안 된다.
        m = re.search(
            r"(?<![가-힣A-Za-z0-9])제품(?!그룹명|그룹|구분명|구분|분류명|분류|코드|명)\s+([^\n,]+)",
            t,
        )
        
    if not m:
        return None

    val = _trim_named_value(m.group(1))
    if not val:
        return None

    # 제품 00029 같은 경우는 제품코드 조건이므로 이름으로 보지 않는다.
    if _is_product_code_token(val):
        return None

    if _looks_like_date_token(val):
        return None

    if val in {"제품", "제품명", "제품코드", "품목", "품목명", "상품", "상품명"}:
        return None

    return val


def _extract_loose_product_name_for_io(text: str) -> Optional[str]:
    t = _norm(text)
    if not t:
        return None

    # 제품 00029 / 제품코드 00029처럼 제품코드가 명확한 문장은
    # 남은 기호(~ 등)를 제품명으로 추정하지 않는다.
    if re.search(r"(?:제품코드|제품)\s*[:=]?\s*[A-Za-z0-9]{5}(?![A-Za-z0-9])", t):
        return None

    # 제조사/발주처/그룹/구분/분류/거래처/재고위치 등
    # 명시 조건 라벨이 있는 문장은 남은 단어를 제품명으로 추정하지 않는다.
    #
    # 예:
    # - 제품재고현황 제조사 건일제약 2023~2026년 조회
    #   → 제조사명 건일제약만 조건이어야 함
    #   → 제품명 건일제약으로 중복 추정하면 안 됨
    #
    # - 제품재고장 2025 제품그룹명 일반 조회
    #   → 제품그룹명 일반만 조건이어야 함
    #   → 제품명 일반으로 중복 추정하면 안 됨
    #
    # 제품명/제품 xxx처럼 제품을 명시한 경우는
    # 이 함수보다 앞의 _extract_product_name_after_label_for_io()에서 처리한다.
    explicit_non_product_filter_labels = (
        "제조사명",
        "제조사",
        "제약사명",
        "제약사",
        "발주처명",
        "발주처",
        "매입처명",
        "매입처",
        "거래처명",
        "거래처",
        "실납처명",
        "실납처",
        "영업사원명",
        "영업사원",
        "재고위치명",
        "재고위치",
        "제품그룹명",
        "제품그룹",
        "그룹명",
        "제품구분명",
        "제품구분",
        "구분명",
        "제품분류명",
        "제품분류",
        "분류명",
    )

    if any(label in t for label in explicit_non_product_filter_labels):
        return None

    # 액션/불필요 표현 제거
    t = re.sub(
        r"(제품수불현황|제품수불부|제품수불|수불현황|수불부|"
        r"제품재고현황|제품재고장|재고현황|재고장|"
        r"조회|검색|보여줘|알려줘|찾아줘|찾아|해줘)",
        " ",
        t,
    )

    # 날짜/월/연도 제거
    t = re.sub(r"(?:19|20)\d{6}", " ", t)  # YYYYMMDD
    t = re.sub(r"(?:19|20)\d{4}", " ", t)  # YYYYMM
    t = re.sub(
        r"(?<!\d)(?:19|20)\d{2}\s*년?\s*(?:~|-|부터|에서|to)\s*(?:19|20)\d{2}\s*년?(?!\d)",
        " ",
        t,
        flags=re.IGNORECASE,
    )
    t = re.sub(r"(?<!\d)(?:19|20)\d{2}\s*년?(?!\d)", " ", t)


    # 재고위치/코드 표현 제거
    t = re.sub(r"(재고위치코드|재고위치)\s*[:=]?\s*\d{1,6}", " ", t)
    t = re.sub(r"(제품코드|제품)\s*[:=]?\s*[A-Za-z0-9]{5}(?![A-Za-z0-9])", " ", t)

    # 기준/범위 표현 제거
    t = re.sub(
        r"(실수불|장부수불|실재고|장부재고|"
        r"입출고일자|명세서일자|"
        r"총평균단가|최종매입가|기준가|현보험약가|"
        r"제조사기준|발주처기준|매입처기준|"
        r"제조사|발주처|매입처|"
        r"제품그룹명|제품구분명|구분명|제품분류명)",
        " ",
        t,
    )

    # 구두점/다중공백 정리
    # 날짜 범위 제거 후 남은 "~"도 제거한다.
    # A standalone month left after parsing a year/month expression is not an
    # implicit product name (for example, "2026년 6월 제품재고").
    t = re.sub(r"(?<!\d)\d{1,2}\s*월(?!\d)", " ", t)
    # Range connectors are syntax, never an implicit product name after the
    # surrounding date tokens have been removed.
    t = re.sub(r"\b(?:부터|까지|에서|to)\b", " ", t, flags=re.IGNORECASE)
    t = re.sub(r"[,/()]+", " ", t)
    t = re.sub(r"[~\-–—]+", " ", t)
    t = re.sub(r"\s+", " ", t).strip()

    
    cand = _trim_named_value(t)
    if not cand:
        return None
    if _looks_like_date_token(cand):
        return None

    return cand


def _resolve_single_product_code_by_name_with_error(name: str) -> tuple[Optional[str], Optional[Exception]]:
    if not clean_text(name):
        return None, None

    try:
        from app.services.rddbc_io_common import query_to_df
        df = query_to_df(
            """
            SELECT TOP 2
                LTRIM(RTRIM(Rd04_Physic_Cd)) AS physic_cd,
                LTRIM(RTRIM(Rd04_Physic_Nm)) AS physic_nm
            FROM dbo.Rddbc040
            WHERE Rd04_Physic_Nm LIKE %(physic_nm_like)s
            GROUP BY Rd04_Physic_Cd, Rd04_Physic_Nm
            ORDER BY Rd04_Physic_Cd
            """,
            {"physic_nm_like": f"%{clean_text(name)}%"},
        )
    except Exception as exc:
        return None, exc

    if df is None or len(df) != 1:
        return None, None

    try:
        row = df.iloc[0]
        if clean_text(row["physic_nm"]) != clean_text(name):
            return None, None
        return clean_text(row["physic_cd"]), None
    except Exception as exc:
        return None, exc


def _resolve_single_product_code_by_name(name: str) -> Optional[str]:
    """Compatibility wrapper for callers that need only an unambiguous code."""
    code, _ = _resolve_single_product_code_by_name_with_error(name)
    return code


def _action_consumed_aliases(action: str) -> tuple[str, ...]:
    """Return registered aliases for the already-resolved IO action only."""
    normalized_action = clean_text(action)
    phrases = {normalized_action, re.sub(r"\s*조회\s*$", "", normalized_action)}
    try:
        from app.sims.nlq.action_inventory import implemented_actions

        for spec in implemented_actions():
            if clean_text(spec.canonical_action) != normalized_action:
                continue
            phrases.add(clean_text(spec.panel_action))
            phrases.update(clean_text(alias) for alias in spec.label_aliases)
    except Exception:
        pass

    if normalized_action == "제품수불현황 조회":
        phrases.update(_PRODUCT_FLOW_WORDS)
    elif normalized_action == "제품재고현황 조회":
        phrases.update(_PRODUCT_INVENTORY_WORDS)
    elif normalized_action == "현재고 조회":
        phrases.update(_CURRENT_STOCK_WORDS)
        phrases.update(_BARE_CURRENT_STOCK_WORDS)
        phrases.update(f"{phrase} 조회" for phrase in _BARE_CURRENT_STOCK_WORDS)
    elif normalized_action == "제품정보 조회":
        phrases.update(_PRODUCT_INFORMATION_WORDS)
    elif normalized_action in {"입고명세 조회", "출고명세 조회"}:
        # Detail actions accept their registered transaction nouns with or
        # without a space.  They are action syntax, never an unlabeled entity.
        roots = ("입고", "매입") if normalized_action.startswith("입고") else ("출고", "매출")
        for root in roots:
            phrases.add(root)
            phrases.add(f"{root}명세서")
            phrases.add(f"{root} 명세서")
            phrases.add(f"{root}명세조회")
            phrases.add(f"{root} 명세조회")
            for signal in (*_TRANSACTION_SIGNAL_WORDS, *_MASTER_QUERY_WORDS):
                phrases.add(f"{root}{signal}")
                phrases.add(f"{root} {signal}")
    return tuple(sorted((phrase for phrase in phrases if phrase), key=len, reverse=True))


def _single_edit_distance_at_most_one(left: str, right: str) -> bool:
    """Return a strict, bounded edit-distance match for one action token."""
    if left == right:
        return True
    if abs(len(left) - len(right)) > 1:
        return False
    left_index = right_index = edits = 0
    while left_index < len(left) and right_index < len(right):
        if left[left_index] == right[right_index]:
            left_index += 1
            right_index += 1
            continue
        edits += 1
        if edits > 1:
            return False
        if len(left) == len(right):
            left_index += 1
            right_index += 1
        elif len(left) < len(right):
            right_index += 1
        else:
            left_index += 1
    return edits + (len(left) - left_index) + (len(right) - right_index) <= 1


def _consume_io_action_text(text: str, action: str) -> str:
    """Remove action-consumed text before considering an unlabeled entity.

    Parsing resolves an action from the full user input, while entity resolution
    must only receive what remains after that action.  Exact registered aliases
    are removed normally.  A one-token, one-character near match is also
    consumed only when it is the full action token, so a keyboard/STT typo does
    not become an OR-LIKE entity predicate.
    """
    source = _norm(text)
    if _QUOTED_VALUE.search(source):
        return " ".join(part if i % 2 else _consume_io_action_text(part, action)
                        for i, part in enumerate(_QUOTED_VALUE.split(source))).strip()
    if not source:
        return ""

    aliases = _action_consumed_aliases(action)
    min_alias_length = 2 if clean_text(action) in {
        "현재고 조회", "입고명세 조회", "출고명세 조회",
    } else 3 if clean_text(action) == "제품재고현황 조회" else 4
    alias_tokens = {
        re.sub(r"\s+", "", phrase)
        for phrase in aliases
        if len(re.sub(r"\s+", "", phrase)) >= min_alias_length
    }
    parts = source.split()
    normalized_parts = [
        re.sub(r"^[^가-힣A-Za-z0-9]+|[^가-힣A-Za-z0-9]+$", "", part)
        for part in parts
    ]
    # Registered action aliases may contain spaces (for example, "매출 조회").
    # Consume an exact consecutive token sequence before the existing
    # single-token typo tolerance so the residual remains the user's entity.
    alias_sequences = sorted(
        {
            tuple(
                re.sub(r"^[^가-힣A-Za-z0-9]+|[^가-힣A-Za-z0-9]+$", "", token)
                for token in phrase.split()
            )
            for phrase in aliases
            if len(phrase.split()) > 1
        },
        key=len,
        reverse=True,
    )
    retained_parts: list[str] = []
    index = 0
    while index < len(parts):
        part = parts[index]
        token = normalized_parts[index]
        if any(
            tuple(normalized_parts[index:index + len(sequence)]) == sequence
            for sequence in alias_sequences
            if index + len(sequence) <= len(normalized_parts)
        ):
            matched_length = next(
                len(sequence)
                for sequence in alias_sequences
                if index + len(sequence) <= len(normalized_parts)
                and tuple(normalized_parts[index:index + len(sequence)]) == sequence
            )
            index += matched_length
            continue
        compact_token = re.sub(r"\s+", "", token)
        if compact_token and any(
            _single_edit_distance_at_most_one(compact_token, alias)
            for alias in alias_tokens
        ):
            index += 1
            continue
        retained_parts.append(part)
        index += 1
    return " ".join(retained_parts)


def _has_bare_current_stock_intent(text: str) -> bool:
    """Recognize a terminal generic stock request without stealing explanations."""
    normalized = _norm(text)
    return bool(re.search(
        r"(?:^|\s)(?:재고(?:\s*현황|수량)?)(?:\s*(?:조회|검색|확인|보여줘|알려줘))?\s*$",
        normalized,
    ))


_TRANSACTION_STATEMENT_DIRECTION_TOKENS = {
    "입고": "1",
    "입고분": "1",
    "입고만": "1",
    "매입": "1",
    "매입분": "1",
    "매입만": "1",
    "출고": "3",
    "출고분": "3",
    "출고만": "3",
    "매출": "3",
    "매출분": "3",
    "매출만": "3",
}
_DOCUMENT_DIRECTION_RESIDUAL_TOKENS = frozenset(_TRANSACTION_STATEMENT_DIRECTION_TOKENS)


def _extract_transaction_statement_direction(text: str) -> str:
    """Return one explicit transaction-statement direction from syntax tokens.

    Direction words belong to the statement condition, not to an unlabeled
    entity.  Match standalone tokens plus the compact ``출고거래명세서`` form;
    never inspect arbitrary substrings in a vendor or product name.
    """
    source = _norm(text)
    if not source:
        return ""

    directions: set[str] = set()
    for token, trans_di in _TRANSACTION_STATEMENT_DIRECTION_TOKENS.items():
        if re.search(rf"(?:^|\s){re.escape(token)}\s*거래\s*명세서", source):
            directions.add(trans_di)

    for part in source.split():
        token = re.sub(r"^[^가-힣A-Za-z0-9]+|[^가-힣A-Za-z0-9]+$", "", part)
        trans_di = _TRANSACTION_STATEMENT_DIRECTION_TOKENS.get(token)
        if trans_di:
            directions.add(trans_di)

    return next(iter(directions)) if len(directions) == 1 else ""


def _consume_document_query_syntax_residual(text: str, action: str) -> str:
    """Remove document-only condition tokens before entity resolution.

    Transaction statements and tax invoices use direction tokens as structured
    conditions.  They are not candidate entity names after their action has
    been resolved.  Keep this token-based and action-scoped so labelled names
    containing those syllables remain untouched.
    """
    if action not in {"거래명세서 공통 조회", "세금계산서 공통 조회"}:
        return text

    raw_tokens = [
        re.sub(r"^[^가-힣A-Za-z0-9]+|[^가-힣A-Za-z0-9]+$", "", part)
        for part in text.split()
    ]
    validation_requested = any(
        re.fullmatch(r"(?:검증|부적합(?:자료)?|불일치|상세합계)(?:조회|확인)?", re.sub(r"\s+", "", token))
        for token in raw_tokens
    )
    retained_parts: list[str] = []
    for part in text.split():
        token = re.sub(r"^[^가-힣A-Za-z0-9]+|[^가-힣A-Za-z0-9]+$", "", part)
        compact = re.sub(r"\s+", "", token)
        is_validation_syntax = bool(
            re.fullmatch(r"(?:검증|부적합(?:자료)?|불일치|상세합계)(?:조회|확인)?", compact)
        )
        if (
            token in _DOCUMENT_DIRECTION_RESIDUAL_TOKENS
            or token == "공통"
            or is_validation_syntax
            or (validation_requested and compact in {"전체", "전부", "모두"})
        ):
            continue
        retained_parts.append(part)
    return " ".join(retained_parts)


def _extract_unlabeled_entity_phrase(text: str, action: str) -> str:
    """Return a conservative proper-noun candidate left after IO syntax removal.

    This is intentionally narrow: labelled conditions remain the parser's source
    of truth, and a phrase is considered only when it is the sole residual token
    around a resolved IO action.
    """
    candidate = _norm(strip_nlq_period_tokens_for_entity_residual(
        _consume_io_action_text(strip_product_prescription_semantic_terms(text), action)
    ))
    if not candidate:
        return ""

    # Action spelling is intentionally normalized here rather than per query.
    # In particular, removing ``출고명세`` before ``출고명세서`` leaves a
    # dangling "서" token and silently drops the preceding search phrase.
    action_patterns = (
        r"입고\s*명세(?:서)?",
        r"출고\s*명세(?:서)?",
        r"(?:입고|매입)\s*현황",
        r"(?:출고|매출)\s*현황",
        r"거래\s*명세서(?:\s*공통)?",
        r"세금\s*계산서(?:\s*공통)?",
        r"제품\s*수불(?:현황|부)?",
        r"제품\s*재고(?:현황|장)?",
        r"현재\s*고",
        re.escape(action.replace(" 조회", "")),
        r"(?:조회|검색)(?:해\s*주세요|해\s*줘(?:요)?)?|찾아줘|찾아봐|보여줘|알려줘|확인",
    )
    for pattern in action_patterns:
        if pattern:
            candidate = re.sub(pattern, " ", candidate)

    candidate = _ALL_STOCK_LOCATIONS_RE.sub(" ", candidate)
    # The location label can precede an all-warehouses token. Consume both
    # together so a dangling "창고" cannot become an ERP entity search.
    if _has_explicit_all_stock_locations(text):
        candidate = re.sub(r"(?<!\S)재고위치(?:명|코드)?\s*(?=\s|$)", " ", candidate)
    if action in {"제품재고현황 조회", "현재고 조회"}:
        # A separately parsed stock-location condition does not consume a
        # preceding unlabeled product/manufacturer search phrase.
        candidate = re.sub(
            r"(?<!\S)재고위치(?:명|코드)?\s*[:=]?\s*.*?"
            r"(?=\s+(?:제품명|제품코드|제품|제조사명|제조사|제약사명|제약사|"
            r"발주처명|발주처|매입처명|매입처|출고빈도등급|출고빈도구분|출고빈도)\s*(?:[:=]|\s)|$)",
            " ", candidate,
        )

    # Standalone date syntax was consumed before action cleanup. Do not run a
    # second substring matcher here: it would remove date-like digits from a
    # retained entity token such as ``ABC202609정``.
    candidate = re.sub(r"(?:실\s*재고|장부\s*재고|실\s*수불|장부\s*수불)", " ", candidate)
    candidate = _consume_document_query_syntax_residual(candidate, action)
    candidate = re.sub(r"\s+", " ", candidate).strip(" ,:/-~")
    if not candidate or _looks_like_date_token(candidate):
        return ""
    if len(candidate.split()) != 1:
        return ""
    return candidate


def has_unconsumed_detail_condition(text: str, action: str, params: Dict[str, Any]) -> bool:
    """Reject an unbound detail subject before an unfiltered source query."""
    if action not in {"입고명세 조회", "출고명세 조회"}:
        return False
    from app.services.erp_table_query_service import bound_filter_pattern, split_filter_values

    # Never consume labels that have no predicate in this detail service.
    unsupported = ("order_cd", "order_nm", "ven_group_nm", "ven_kind_nm")
    if action == "입고명세 조회":
        unsupported += ("sales_man", "sales_man_nm", "real_ven_cd", "real_ven_nm", "buy_cd", "buy_nm")
    if any(clean_text(params.get(key)) for key in unsupported):
        return True
    start = clean_text(params.get("date_from"))
    end = clean_text(params.get("date_to"))
    start_day = _date_from_yyyymmdd(start) if start else None
    end_day = _date_from_yyyymmdd(end) if end else None
    if (start and not start_day) or (end and not end_day) or (start_day and end_day and start_day > end_day):
        return True
    action_roots = ("입고", "매입") if action == "입고명세 조회" else ("출고", "매출")
    if not any(root in text for root in action_roots):
        return False
    detail_fields = (
        "ven_cd", "ven_nm", "physic_cd", "physic_nm", "product_ven_cd", "product_ven_nm",
        "buy_cd", "buy_nm", "real_ven_cd", "real_ven_nm", "nlq_unlabeled_name",
        "product_group_nm", "product_di_nm", "product_class_nm", "stock_nm", "sales_man_nm",
    )
    has_bound_name = any(clean_text(params.get(key)) for key in detail_fields + ("stock_cd", "stock_cds", "sales_man"))
    if not has_bound_name and _extract_unlabeled_entity_phrase(text, action):
        return False
    residual = _consume_io_action_text(
        strip_nlq_period_tokens_for_entity_residual(_consume_io_action_text(text, action)),
        action,
    )
    if has_bound_name:
        # Quoted text was deliberately kept intact until periods/actions were consumed.
        residual = _QUOTED_VALUE.sub(lambda m: m[0][1:-1], residual)
        # A detail label is consumed only when the existing parser bound its
        # value. Keep unsupported labels in the residual so they still block.
        product_code = clean_text(params.get("physic_cd"))
        if product_code:
            residual = re.sub(
                rf"(?<![가-힣A-Za-z0-9])제품코드\s*[:=]?\s*{re.escape(product_code)}(?![가-힣A-Za-z0-9])",
                " ", residual,
            )
        stock_codes = list(params.get("stock_cds") or [])
        if len(stock_codes) > 1:
            return True
        if len(stock_codes) == 1 and clean_text(params.get("stock_cd")) == clean_text(stock_codes[0]):
            stock_clause = re.compile(
                r"(?<![가-힣A-Za-z0-9])(?:재고위치코드|재고위치)\s*[:=]?\s*\d{1,6}(?:\s*[,/]\s*\d{1,6})*"
            )
            residual = stock_clause.sub(
                lambda match: " " if _extract_stock_codes(match.group(0)) == stock_codes else match.group(0),
                residual,
            )
        labels = {key: "|".join(names) for key, names in _io_name_labels()}
        labels["stock_nm"] += "|재고명"
        labels["product_ven_nm"] = labels["maker_nm"]
        labels["product_ven_cd"] = r"(?:제조사|제약사)\s*(?:코드)?"
        labels["ven_cd"] = "거래처코드|매출처코드|매입처코드"
        labels["real_ven_cd"] = "실납처코드"
        labels["buy_cd"] = "매입처코드"
        if action == "입고명세 조회":
            labels["ven_nm"] += "|" + labels["buy_nm"]
        sales_code = clean_text(params.get("sales_man"))
        if sales_code:
            residual = re.sub(
                rf"(?<![가-힣A-Za-z0-9])(?:영업담당자코드|영업사원코드|영업담당자|영업사원)\s*[:=]?\s*{re.escape(sales_code)}(?![가-힣A-Za-z0-9])",
                " ", residual,
            )
        # Consume complete labelled spans before unlabelled terms. Removing
        # all occurrences of one value can erase another field's list item.
        for key in sorted(detail_fields, key=lambda k: -len(clean_text(params.get(k)))):
            value = clean_text(params.get(key))
            if value:
                # A second action can be swallowed into a labelled name.
                # Reuse the pure action parser on later value tokens before
                # accepting that entire captured value as one condition.
                codes = key.endswith("_cd")
                parts = split_filter_values(value, codes=codes)
                if re.search(r"(?:^|[,\s])\w*코드\s*[:=]?\s+\S", value):
                    return True
                for token in " ".join(parts).split()[1:]:
                    other_action = resolve_io_nlq(token)
                    if other_action and other_action.get("action"):
                        return True
                pattern = bound_filter_pattern(parts, codes=codes)
                prefix = rf"(?:{labels[key]})\s*[:=：]?\s*" if key in labels else ""
                for label in (prefix, ""):
                    match = re.search(
                        rf"(?<![가-힣A-Za-z0-9]){label}({pattern})(?![가-힣A-Za-z0-9])", residual,
                    )
                    if match and split_filter_values(match[1], codes=codes) == parts:
                        residual = residual[:match.start()] + " " + residual[match.end():]
                        break
    residual = re.sub(r"(?:^|\s)(?:조회|검색|확인|보여줘|알려줘|전체|모든)(?=\s|$)", " ", residual)
    return bool(re.search(r"[가-힣A-Za-z0-9]", residual))


_EXPLICIT_NAME_LABEL_RE = re.compile(
    r"(?:거래처(?:명|코드)?|매입처(?:명|코드)?|매출처(?:명|코드)?|실납처(?:명|코드)?|"
    r"제조사(?:명|코드)?|제약사(?:명|코드)?|발주처(?:명|코드)?|"
    r"제품명|품목명|상품명|제품(?!수불|재고|코드|명|그룹|구분|분류))\s*(?:[:=]|\s)"
)


def _has_explicit_name_label(text: str) -> bool:
    """Return whether the user explicitly chose one name-search semantic."""
    t = _norm(text)
    if not t:
        return False

    return bool(_EXPLICIT_NAME_LABEL_RE.search(t))


def _log_entity_resolver(
    *,
    action: str,
    resolver_type: str,
    status: str,
    candidate_count: int,
    elapsed_ms: int,
    exception_class: str = "",
    safe_error_code: str = "",
    final_decision: str = "",
) -> None:
    """Emit only resolver metadata; entity values and SQL stay out of logs."""
    log.info(
        "[nlq.entity_resolver] action=%s resolver_type=%s status=%s "
        "candidate_count=%s elapsed_ms=%s exception_class=%s safe_error_code=%s final_decision=%s",
        action,
        resolver_type,
        status,
        candidate_count,
        elapsed_ms,
        exception_class,
        safe_error_code,
        final_decision,
    )


def _safe_entity_resolver_error_code(exc: Optional[Exception]) -> str:
    """Return a stable, non-sensitive master-resolution error category."""
    if exc is None:
        return ""
    return {
        "NameError": "runtime_name_error",
        "ProgrammingError": "master_query_contract",
        "OperationalError": "master_connection",
        "TimeoutError": "master_timeout",
    }.get(type(exc).__name__, "master_resolver_error")


def _lookup_transaction_vendor_candidates(name: str, *, action: str = "") -> dict[str, Any]:
    """Resolve historical counterparties by the canonical transaction name.

    ``Rd03_Del_Flag='E'`` prevents new registration only.  Historical outbound
    detail lookups must still be able to resolve that counterparty, so this
    deliberately does not use the UI's active-vendor filter.
    """
    started_at = time.perf_counter()
    name = clean_text(name)
    action_text = clean_text(action)
    scope = "purchase_history" if "입고" in action_text else "sales_history"
    try:
        from app.services.rddbc030_service import search_rows

        vendor_df = search_rows(
            scope=scope,
            ven_nm_kw=name,
            top=30,
            only_active=False,
        )
        rows: list[dict[str, str]] = []
        if isinstance(vendor_df, pd.DataFrame):
            seen_codes: set[str] = set()
            for _, row in vendor_df.iterrows():
                vendor_name = clean_text(row.get("Rd03_Ven_Nm"))
                vendor_code = clean_text(row.get("Rd03_Ven_Cd"))
                if name != vendor_name or not vendor_code or vendor_code in seen_codes:
                    continue
                seen_codes.add(vendor_code)
                rows.append({
                    "match_type": "transaction_vendor",
                    "match_value": vendor_name,
                    "match_code": vendor_code,
                })
        return {"candidates": rows, "error": None, "started_at": started_at}
    except Exception as exc:
        return {"candidates": [], "error": exc, "started_at": started_at}


def _lookup_unlabeled_io_entity_candidates(name: str, *, action: str = "") -> dict[str, Any]:
    """Verify an unlabeled name against existing IO master relationships.

    Exact-name matching is deliberate.  A partial match must not silently turn
    into a transaction-vendor, manufacturer, or product predicate.
    """
    name = clean_text(name)
    if not name:
        return {"candidates": [], "outcomes": []}

    out: list[dict[str, str]] = []
    outcomes: list[dict[str, Any]] = []

    def record(resolver_type: str, candidate_count: int, started_at: float, exc: Optional[Exception] = None) -> None:
        elapsed_ms = int((time.perf_counter() - started_at) * 1000)
        status = "error" if exc is not None else ("success" if candidate_count else "not_found")
        outcome = {
            "resolver_type": resolver_type,
            "status": status,
            "candidate_count": int(candidate_count),
            "elapsed_ms": elapsed_ms,
            "exception_class": type(exc).__name__ if exc is not None else "",
            "safe_error_code": _safe_entity_resolver_error_code(exc),
        }
        outcomes.append(outcome)
        _log_entity_resolver(action=action, final_decision="", **outcome)

    vendor_lookup = _lookup_transaction_vendor_candidates(name, action=action)
    vendor_rows = list(vendor_lookup.get("candidates") or [])
    out.extend(vendor_rows)
    record(
        "transaction_vendor",
        len(vendor_rows),
        float(vendor_lookup.get("started_at") or time.perf_counter()),
        vendor_lookup.get("error"),
    )

    started_at = time.perf_counter()
    try:
        # Supplier scope already verifies that the vendor is actually linked
        # to active product master rows.
        from app.services.product_supplier_scope_service import (
            SCOPE_MANUFACTURER,
            resolve_supplier_vendor_codes,
        )

        manufacturer_rows = resolve_supplier_vendor_codes(name, mode=SCOPE_MANUFACTURER)
        order_action = action in {"발주조회", "입고예정조회", "발주 계산"}
        selected_rows = [row for row in manufacturer_rows if order_action or clean_text(row.get("name")) == name]
        matched = len(selected_rows) if order_action else int(bool(selected_rows))
        if matched:
            for row in selected_rows:
                if clean_text(row.get("code")):
                    out.append({
                        "match_type": "manufacturer",
                        "match_value": clean_text(row.get("name")) or name,
                        "match_code": clean_text(row.get("code")),
                    })
        record("manufacturer", matched, started_at)
    except Exception as exc:
        record("manufacturer", 0, started_at, exc)

    # Keep the existing single-product resolver as the product-master proof
    # path. It deliberately returns a code only for one unambiguous product.
    started_at = time.perf_counter()
    product_code, product_error = _resolve_single_product_code_by_name_with_error(name)
    if product_code:
        out.append({"match_type": "product", "match_value": name, "match_code": product_code})
    record("product", int(bool(product_code)), started_at, product_error)

    return {"candidates": out, "outcomes": outcomes}


def resolve_unlabeled_io_entity_condition(
    text: str,
    *,
    action: str,
    params: Optional[Dict[str, Any]] = None,
    residual_phrase: str = "",
) -> Dict[str, Any]:
    """Prepare the common name-search contract without overriding labels.

    ``candidate_required`` is returned when master evidence points to more than
    one semantic condition.  The router owns the existing chat candidate-table
    contract and therefore decides how it is presented to the user.
    """
    out = dict(params or {})
    phrase = clean_text(residual_phrase) or _extract_unlabeled_entity_phrase(text, action)

    # Detail and inventory lists are multi-result searches.  A bare token may
    # have been tentatively placed in ``physic_nm`` by the generic parser (for
    # example, "한미약품 제품재고장").  Reclassify it only when the question
    # contains no explicit semantic label, then preserve the common OR-LIKE
    # contract for transaction vendor, product and manufacturer names.
    if (
        action in {"입고명세 조회", "출고명세 조회", "제품재고현황 조회"}
        and not _has_explicit_name_label(text)
        and not clean_text(out.get("physic_cd"))
        and not any(clean_text(out.get(key)) for key in ("sales_man", "sales_man_nm"))
    ):
        # Generic parsing may tentatively put raw residual text in physic_nm
        # before the action is known.  It is authoritative only after the
        # common action-consumed residual contract below confirms a phrase.
        out.pop("physic_nm", None)
        if phrase:
            out["nlq_unlabeled_name"] = phrase
            _log_entity_resolver(
                action=action,
                resolver_type="detail_name_search",
                status="success",
                candidate_count=0,
                elapsed_ms=0,
                final_decision="resolved_like",
            )
            return {
                "status": "resolved",
                "params": out,
                "phrase": phrase,
                "resolved_kind": "unlabeled_like",
                "candidates": [],
            }

    explicit_keys = (
        "ven_cd", "ven_nm", "physic_cd", "physic_nm", "maker_cd",
        "maker_nm", "product_ven_cd", "product_ven_nm", "order_cd",
        "order_nm", "buy_cd", "buy_nm", "real_ven_cd", "real_ven_nm",
        "stock_cd", "stock_nm", "sales_man", "sales_man_nm",
    )
    if any(clean_text(out.get(key)) for key in explicit_keys):
        return {"status": "not_applicable", "params": out, "candidates": []}

    if not phrase:
        return {"status": "not_applicable", "params": out, "candidates": []}

    # Detail and inventory lists are multi-result searches.  They must not
    # resolve a name through master candidates: the service applies one OR LIKE
    # predicate over transaction vendor, product, and manufacturer names.
    if action in {"입고명세 조회", "출고명세 조회", "제품재고현황 조회"}:
        out["nlq_unlabeled_name"] = phrase
        _log_entity_resolver(
            action=action,
            resolver_type="detail_name_search",
            status="success",
            candidate_count=0,
            elapsed_ms=0,
            final_decision="resolved_like",
        )
        return {
            "status": "resolved",
            "params": out,
            "phrase": phrase,
            "resolved_kind": "unlabeled_like",
            "candidates": [],
        }

    lookup = _lookup_unlabeled_io_entity_candidates(phrase, action=action)
    # Accept the pre-closure list return in monkeypatch callers while the
    # production path keeps outcome metadata for errors and timeouts.
    if isinstance(lookup, list):
        candidates = lookup
        outcomes: list[dict[str, Any]] = []
    else:
        candidates = list(lookup.get("candidates") or [])
        outcomes = list(lookup.get("outcomes") or [])
    candidate_keys = {
        (str(row.get("match_type") or ""), clean_text(row.get("match_code")) or clean_text(row.get("match_value")))
        for row in candidates
    }
    kinds = {kind for kind, _ in candidate_keys}
    has_resolver_error = any(str(row.get("status") or "") in {"error", "timeout"} for row in outcomes)
    error_codes = ",".join(sorted({
        str(row.get("safe_error_code") or "")
        for row in outcomes
        if row.get("safe_error_code")
    }))
    if has_resolver_error:
        _log_entity_resolver(
            action=action,
            resolver_type="all",
            status="error",
            candidate_count=len(candidates),
            elapsed_ms=sum(int(row.get("elapsed_ms") or 0) for row in outcomes),
            exception_class=",".join(sorted({str(row.get("exception_class") or "") for row in outcomes if row.get("exception_class")})),
            safe_error_code=error_codes,
            final_decision="resolution_unavailable",
        )
        return {
            "status": "resolution_unavailable",
            "params": out,
            "phrase": phrase,
            "candidates": candidates,
            "resolver_outcomes": outcomes,
        }

    if action == "입고예정조회" and not candidate_keys:
        # Keep partial product-name search only when exact master candidates
        # are absent; a verified vendor must retain its vendor role.
        out["physic_nm"] = phrase
        _log_entity_resolver(
            action=action, resolver_type="expected_inbound_product_name_like",
            status="success", candidate_count=0, elapsed_ms=0,
            final_decision="resolved_like",
        )
        return {
            "status": "resolved", "params": out, "phrase": phrase,
            "resolved_kind": "product_name_like", "candidates": [],
            "resolver_outcomes": outcomes,
        }

    if len(candidate_keys) != 1:
        status = "candidate_required" if candidates else "not_found"
        _log_entity_resolver(
            action=action,
            resolver_type="all",
            status="ambiguous" if candidates else "not_found",
            candidate_count=len(candidates),
            elapsed_ms=sum(int(row.get("elapsed_ms") or 0) for row in outcomes),
            final_decision=status,
        )
        return {
            "status": status,
            "params": out,
            "phrase": phrase,
            "candidates": candidates,
            "resolver_outcomes": outcomes,
        }

    kind = next(iter(kinds))
    if kind == "transaction_vendor":
        candidate = candidates[0]
        if action in {"발주조회", "입고예정조회", "발주 계산"}:
            out["order_vendor_cd"] = clean_text(candidate.get("match_code"))
            out["order_vendor_nm"] = phrase
            out["order_vendor_nm_display"] = phrase
        else:
            out["ven_cd"] = clean_text(candidate.get("match_code"))
            out["ven_nm_display"] = phrase
    elif kind == "manufacturer":
        if action in {"발주조회", "입고예정조회", "발주 계산"}:
            out["maker_nm"] = phrase
        elif action in {"최종 계약단가 조회", "계약단가 이력 조회"}:
            out["maker_nm"] = phrase
        else:
            candidate = candidates[0]
            out["product_ven_cd"] = clean_text(candidate.get("match_code"))
            out["maker_nm_display"] = phrase
            out["product_ven_nm_display"] = phrase
    elif kind == "product":
        out["physic_nm"] = phrase
    else:
        return {"status": "not_applicable", "params": out, "candidates": []}

    _log_entity_resolver(
        action=action,
        resolver_type="all",
        status="success",
        candidate_count=len(candidates),
        elapsed_ms=sum(int(row.get("elapsed_ms") or 0) for row in outcomes),
        exception_class="",
        final_decision="resolved",
    )
    return {
        "status": "resolved",
        "params": out,
        "phrase": phrase,
        "resolved_kind": kind,
        "candidates": candidates,
        "resolver_outcomes": outcomes,
    }


def _resolve_current_stock_code_sets(
    maker_phrase: str = "",
    product_phrase: str = "",
) -> dict[str, Any]:
    """Resolve current-stock master scopes once and retain safe diagnostics."""
    maker_phrase = clean_text(maker_phrase)
    product_phrase = clean_text(product_phrase)
    maker_rows: list[dict[str, str]] = []
    product_rows: list[dict[str, str]] = []
    errors: list[str] = []
    maker_started = time.perf_counter()
    if maker_phrase:
        try:
            from app.services.product_supplier_scope_service import resolve_common_vendor_candidates

            maker_rows = [
                {
                    "match_type": "manufacturer",
                    "match_code": clean_text(row.get("entity_code")),
                    "match_value": clean_text(row.get("canonical_name")),
                }
                for row in resolve_common_vendor_candidates(maker_phrase)
                if str(row.get("entity_role") or "") == "manufacturer" and clean_text(row.get("entity_code"))
            ]
        except Exception as exc:
            errors.append(type(exc).__name__)
    maker_elapsed_ms = round((time.perf_counter() - maker_started) * 1000, 1)

    product_started = time.perf_counter()
    if product_phrase:
        try:
            from app.services.rddbc040_service import search_goods_full

            goods = search_goods_full(top=2000, keyword=product_phrase, with_count=False)
            if isinstance(goods, pd.DataFrame):
                for _, row in goods.iterrows():
                    code = clean_text(row.get("Rd04_Physic_Cd") or row.get("제품코드") or row.get("physic_cd"))
                    name = clean_text(row.get("Rd04_Physic_Nm") or row.get("제품명") or row.get("physic_nm"))
                    if code and name:
                        product_rows.append({"match_type": "product", "match_code": code, "match_value": name})
        except Exception as exc:
            errors.append(type(exc).__name__)
    product_elapsed_ms = round((time.perf_counter() - product_started) * 1000, 1)

    def _unique(rows: list[dict[str, str]]) -> list[dict[str, str]]:
        return list({clean_text(row.get("match_code")): row for row in rows if clean_text(row.get("match_code"))}.values())

    maker_rows = _unique(maker_rows)
    product_rows = _unique(product_rows)
    return {
        "maker_rows": maker_rows,
        "product_rows": product_rows,
        "maker_elapsed_ms": maker_elapsed_ms,
        "product_elapsed_ms": product_elapsed_ms,
        "errors": errors,
    }


def _apply_current_stock_code_scope(
    out: Dict[str, Any],
    *,
    scope: str,
    maker_rows: list[dict[str, str]],
    product_rows: list[dict[str, str]],
) -> None:
    maker_codes = list(dict.fromkeys(clean_text(row.get("match_code")) for row in maker_rows if clean_text(row.get("match_code"))))
    product_codes = list(dict.fromkeys(clean_text(row.get("match_code")) for row in product_rows if clean_text(row.get("match_code"))))
    maker_complete = len(maker_codes) < 200
    product_complete = len(product_codes) < 2000
    out["current_stock_entity_scope"] = scope
    out["current_stock_manufacturer_codes"] = maker_codes if maker_complete else []
    out["current_stock_product_codes"] = product_codes if product_complete else []
    out["current_stock_maker_filter_mode"] = "code_in" if maker_codes and maker_complete else "like"
    out["current_stock_product_filter_mode"] = "code_in" if product_codes and product_complete else "like"
    out["current_stock_code_in_used"] = bool(
        (scope in {"manufacturer", "manufacturer_or_product", "manufacturer_and_product"} and maker_codes and maker_complete)
        or (scope in {"product", "manufacturer_or_product", "manufacturer_and_product"} and product_codes and product_complete)
    )
    fallback_reasons = []
    if maker_codes and not maker_complete:
        fallback_reasons.append("manufacturer_code_limit")
    if product_codes and not product_complete:
        fallback_reasons.append("product_code_limit")
    out["current_stock_fallback_to_like_or"] = bool(fallback_reasons)
    out["current_stock_fallback_reason"] = ",".join(fallback_reasons)
    out["current_stock_predicate_mode"] = (
        f"maker_{out['current_stock_maker_filter_mode']}_and_product_{out['current_stock_product_filter_mode']}"
        if scope == "manufacturer_and_product"
        else f"maker_{out['current_stock_maker_filter_mode']}_or_product_{out['current_stock_product_filter_mode']}"
        if scope == "manufacturer_or_product"
        else f"maker_{out['current_stock_maker_filter_mode']}"
        if scope == "manufacturer"
        else f"product_{out['current_stock_product_filter_mode']}"
    )


def get_current_stock_location_name_map() -> dict[str, str]:
    """Return the existing shared stock-location display map."""
    stock_location_name_map: dict[str, str] = {}
    try:
        from app.sims.views.rddbc_io_shared import _load_stock_code_options

        for option in _load_stock_code_options():
            # Shared UI options are (label, code, name); older test helpers
            # return (code, name), so accept both without changing the source.
            if not isinstance(option, (tuple, list)):
                continue
            if len(option) >= 3:
                _, code, name = option[:3]
            elif len(option) == 2:
                code, name = option
            else:
                continue
            code = clean_text(code)
            name = clean_text(name)
            if code and name:
                stock_location_name_map[code] = name
    except Exception:
        return {}
    return stock_location_name_map


def resolve_stock_location_codes(
    codes: list[str], names: list[str], *,
    allowed_codes: list[str], location_names: Mapping[str, str],
) -> tuple[list[str], str, list[str]]:
    """Resolve every requested location against one company's permitted codes."""
    allowed = list(dict.fromkeys(clean_text(code) for code in allowed_codes if clean_text(code)))
    selected = list(dict.fromkeys(clean_text(code) for code in codes if clean_text(code)))
    if not allowed:
        return [], "no_registered_locations", []
    if any(code not in allowed for code in selected):
        return [], "outside_registered_locations", allowed

    def normalize(value: str) -> str:
        cleaned = clean_text(value)
        wrapped = re.fullmatch(r"\(([^()]*)\)", cleaned)
        if wrapped:
            cleaned = wrapped.group(1).strip()
        return re.sub(r"\s+", "", re.sub(r"^[^\w]+", "", cleaned)).casefold()

    for name in names:
        requested = normalize(name)
        exact = [code for code in allowed if requested and normalize(location_names.get(code, "")) == requested]
        raw_requested = re.sub(r"\s+", "", re.sub(r"^[^\w]+", "", clean_text(name))).casefold()
        raw_matches = [
            code for code in allowed
            if raw_requested and raw_requested in normalize(location_names.get(code, ""))
        ] if raw_requested != requested else []
        matches = exact or raw_matches or [
            code for code in allowed
            if requested and requested in normalize(location_names.get(code, ""))
        ]
        if len(matches) != 1:
            return [], "location_name_ambiguous" if matches else "location_name_unresolved", matches or allowed
        if matches[0] not in selected:
            selected.append(matches[0])
    if not selected:
        return [], "location_unresolved", allowed
    return selected, "", []


def has_current_stock_executable_structured_filter(params: Optional[Mapping[str, Any]]) -> bool:
    """Return whether current stock can run without an entity-name lookup."""
    values = dict(params or {})
    scalar_keys = (
        "product_group_nm",
        "product_di_nm",
        "product_di_semantic_group",
        "product_prescription_semantic",
        "product_class_nm",
        "frequency_grade",
        "profit_grade",
        "contribution_grade",
        "stock_cd",
        "stock_nm",
    )
    if any(clean_text(values.get(key)) for key in scalar_keys):
        return True
    return any(
        any(clean_text(item) for item in (values.get(key) or []))
        for key in ("stock_cds", "stock_cd_list", "stock_names")
        if isinstance(values.get(key), (list, tuple, set))
    )


def resolve_current_stock_entity_condition(
    text: str,
    *,
    params: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Resolve the required manufacturer-or-product scope for current stock."""
    out = dict(params or {})
    lookup_text = str(text or "")
    if (
        has_current_stock_executable_structured_filter(out)
        and not any(
            clean_text(out.get(key))
            for key in ("physic_cd", "physic_nm", "maker_cd", "maker_nm", "nlq_unlabeled_name")
        )
        and not _extract_unlabeled_entity_phrase(lookup_text, "현재고 조회")
    ):
        return {
            "status": "resolved",
            "params": out,
            "resolved_kind": "structured_filters",
            "candidates": [],
        }
    if (
        not any(
            clean_text(out.get(key))
            for key in ("physic_cd", "physic_nm", "maker_cd", "maker_nm", "nlq_unlabeled_name")
        )
        and "재고위치" not in lookup_text
        and not _extract_unlabeled_entity_phrase(lookup_text, "현재고 조회")
    ):
        return {
            "status": "resolved",
            "params": out,
            "resolved_kind": "unfiltered_current_stock",
            "candidates": [],
        }
    stock_location_name_map = get_current_stock_location_name_map()
    if stock_location_name_map:
        out["stock_location_name_map"] = stock_location_name_map
    if "재고위치" in lookup_text and not (out.get("stock_cds") or out.get("stock_cd_list")):
        requested_name = clean_text(out.get("stock_nm"))
        if requested_name:
            selected, stock_error, _ = resolve_stock_location_codes(
                [], [requested_name], allowed_codes=list(stock_location_name_map),
                location_names=stock_location_name_map,
            )
            if stock_error:
                return {
                    "status": "input_required", "params": out,
                    "resolved_kind": "stock_location_unresolved", "candidates": [],
                }
            out["stock_cds"] = selected
            out["stock_cd_list"] = list(selected)
            out.pop("stock_nm", None)
    if clean_text(out.get("maker_cd")):
        # The inventory service binds this exact R040 code alongside other filters.
        return {"status": "resolved", "params": out, "resolved_kind": "manufacturer", "candidates": []}
    explicit_maker = clean_text(out.get("maker_nm"))
    explicit_product = clean_text(out.get("physic_nm") or out.get("physic_cd"))
    has_explicit_label = _has_explicit_name_label(text)
    if not has_explicit_label and not clean_text(out.get("physic_cd")):
        explicit_product = ""
        out.pop("physic_nm", None)
    phrase = explicit_maker or explicit_product or _extract_unlabeled_entity_phrase(lookup_text, "현재고 조회")
    if not phrase:
        return {
            "status": "resolved",
            "params": out,
            "resolved_kind": (
                "structured_filters"
                if has_current_stock_executable_structured_filter(out)
                else "unfiltered_current_stock"
            ),
            "candidates": [],
        }

    # Explicit labels are independent AND conditions.  They must never be
    # reinterpreted through the unlabeled manufacturer-or-product resolver.
    search_maker = bool(explicit_maker) or not explicit_product
    search_product = bool(explicit_product) or not explicit_maker
    resolved = _resolve_current_stock_code_sets(
        maker_phrase=(explicit_maker or phrase) if search_maker else "",
        product_phrase=(explicit_product or phrase) if search_product else "",
    )
    maker_rows = list(resolved["maker_rows"])
    product_rows = list(resolved["product_rows"])
    candidates = maker_rows + product_rows
    errors = list(resolved["errors"])
    if errors and not candidates:
        return {"status": "resolution_unavailable", "params": out, "candidates": [], "error_types": errors}
    if not candidates:
        return {"status": "not_found", "params": out, "candidates": []}

    if explicit_maker and explicit_product:
        resolved_kind = "manufacturer_and_product"
    elif explicit_maker:
        resolved_kind = "manufacturer"
        out["maker_nm"] = explicit_maker
        out["maker_nm_display"] = explicit_maker
    elif explicit_product:
        resolved_kind = "product"
        out["physic_nm"] = explicit_product
        out["physic_nm_display"] = explicit_product
    elif maker_rows and product_rows:
        resolved_kind = "manufacturer_or_product"
        out["current_stock_entity_phrase"] = phrase
    elif maker_rows:
        resolved_kind = "manufacturer"
        out["maker_nm"] = phrase
        out["maker_nm_display"] = phrase
    else:
        resolved_kind = "product"
        out["physic_nm"] = phrase
        out["physic_nm_display"] = phrase

    _apply_current_stock_code_scope(
        out,
        scope=resolved_kind,
        maker_rows=maker_rows,
        product_rows=product_rows,
    )
    log.info(
        "[current_stock.resolver] scope=%s manufacturer_elapsed_ms=%s manufacturer_candidate_count=%s manufacturer_code_count=%s product_elapsed_ms=%s product_candidate_count=%s product_code_count=%s code_in_used=%s fallback_to_like_or=%s fallback_reason=%s",
        resolved_kind,
        resolved["maker_elapsed_ms"], len(maker_rows), len(out.get("current_stock_manufacturer_codes") or []),
        resolved["product_elapsed_ms"], len(product_rows), len(out.get("current_stock_product_codes") or []),
        bool(out.get("current_stock_code_in_used")), bool(out.get("current_stock_fallback_to_like_or")),
        clean_text(out.get("current_stock_fallback_reason")),
    )
    return {
        "status": "resolved", "params": out, "phrase": phrase,
        "resolved_kind": resolved_kind, "candidates": candidates,
    }

def extract_params(text: str, *, today: date | None = None) -> Dict[str, Any]:
    text = _norm(text)
    params: Dict[str, Any] = {}

    period_text = _period_search_text(text)
    spans = list(iter_nlq_period_clauses(period_text))
    has_short_day = any(re.fullmatch(_KR_SHORT_DAY, m[name] or '') for m in spans for name in ('first', 'last'))
    if not has_short_day:
        params.update(_extract_date_range(period_text))
        params.update({k: v for k, v in _extract_month_range(period_text).items() if k not in params})
    parsed_period_kind = _classify_parsed_period(params)
    if not parsed_period_kind or any(m["last"] or m["open"] for m in spans):
        params.update(_extract_natural_period(text, today=today))
    else:
        params[_NLQ_PERIOD_KIND_KEY] = parsed_period_kind

    text = _without_relative_periods(text)

    ven_cd = _extract_code(text, "거래처", 5) or _extract_code(text, "거래처코드", 5)
    ven_nm = _extract_named_text(text, ("거래처명", "거래처"))

    physic_cd = (
        _extract_product_code_for_io(text)
        or _extract_code(text, "제품", 5)
        or _extract_code(text, "제품코드", 5)
    )

    maker_cd = extract_manufacturer_code(text)
    order_cd = _extract_code(text, "발주처", 5)
    buy_cd = _extract_code(text, "매입처", 5)

    real_ven_cd = _extract_code(text, "실납처", 5) or _extract_code(text, "실납처코드", 5)
    sales_man = (_extract_code(text, "영업사원", 5) or _extract_code(text, "영업사원코드", 5)
                 or _extract_code(text, "영업담당자", 5) or _extract_code(text, "영업담당자코드", 5))

    # Keep every labelled value inside its own condition boundary.  This also
    # preserves legacy product-code handling because matching code values are
    # removed from physic_nm below.
    compound_named_values = _extract_io_compound_named_values(text)
    ven_nm = compound_named_values.get("ven_nm") or ven_nm
    physic_nm = compound_named_values.get("physic_nm") or (
        _extract_named_text(text, ("제품명", "품목명", "상품명"))
        or (
            _extract_product_name_after_label_for_io(text)
            if _has_any(text, _PRODUCT_IO_WORDS)
            else None
        )
        or (
            _extract_loose_product_name_for_io(text)
            if _has_any(text, _PRODUCT_IO_WORDS)
            else None
        )
        or _extract_implicit_product_name(text)
    )

    if physic_cd and physic_nm:
        # 제품코드가 명확히 잡힌 경우에는 제품명 보조조건이
        # 액션어/날짜/불필요어/기호로 잘못 남는 것을 제거한다.
        if (
            str(physic_nm).strip() == str(physic_cd).strip()
            or
            _looks_like_date_token(physic_nm)
            or not re.search(r"[가-힣A-Za-z0-9]", str(physic_nm or ""))
            or physic_nm in {"~", "-", "–", "—", "~년"}
            or physic_nm in _PRODUCT_IO_WORDS
            or physic_nm in _PRODUCT_FLOW_WORDS
            or physic_nm in _PRODUCT_INVENTORY_WORDS
            or physic_nm in {"제품수불현황", "제품수불부", "제품수불", "수불현황", "수불부"}
        ):
            physic_nm = ""

    maker_nm = compound_named_values.get("maker_nm") or _extract_named_text(
        MANUFACTURER_CODE.sub(" ", text), ("제조사명", "제약사명", "제조사", "제약사"))
    order_nm = compound_named_values.get("order_nm") or _extract_named_text(text, ("발주처명", "발주처"))
    buy_nm = compound_named_values.get("buy_nm") or _extract_named_text(text, ("매입처명", "매입처"))
    real_ven_nm = compound_named_values.get("real_ven_nm") or _extract_named_text(text, ("실납처명", "실납처"))
    sales_man_nm = compound_named_values.get("sales_man_nm") or _extract_named_text(text, ("영업담당자명", "영업사원명"))

    product_group_nm = compound_named_values.get("product_group_nm") or _extract_named_text(text, ("제품그룹명", "제품그룹", "그룹명"))
    product_di_nm = compound_named_values.get("product_di_nm") or _extract_named_text(text, ("제품구분명", "제품구분", "구분명"))
    product_class_nm = compound_named_values.get("product_class_nm") or _extract_named_text(text, ("제품분류명", "제품분류", "분류명"))

    ven_group_nm = compound_named_values.get("ven_group_nm") or _extract_named_text(text, ("거래처그룹명", "거래처그룹"))
    ven_kind_nm = compound_named_values.get("ven_kind_nm") or _extract_named_text(text, ("거래처종류명", "거래처종류"))


    in_seq = _extract_code(text, "입고순번", 5)
    out_seq = _extract_code(text, "출고순번", 5)

    trans_seq = (
        _extract_code_flex(text, "거래명세서순번", 1, 6)
        or _extract_code_flex(text, "거래명세서", 1, 6)
    )

    tax_seq = (
        _extract_code_flex(text, "세금계산서순번", 1, 6)
        or _extract_code_flex(text, "세금계산서", 1, 6)
    )
    parsed_month = clean_text(params.get("month_from"))

    def period_consumed_as_sequence(value: Any, label: str) -> bool:
        candidate = clean_text(value)
        if not candidate or re.search(rf"{label}순번\s*[:=]?\s*{re.escape(candidate)}", text):
            return False
        if re.fullmatch(r"(?:19|20)\d{4}", candidate):
            return clean_text(params.get("month_to")) == parsed_month == candidate
        if re.fullmatch(r"(?:19|20)\d{2}", candidate):
            return (parsed_month == candidate + "01"
                    and clean_text(params.get("month_to")) == candidate + "12")
        return False

    if period_consumed_as_sequence(trans_seq, "거래명세서"):
        trans_seq = None
    if period_consumed_as_sequence(tax_seq, "세금계산서"):
        tax_seq = None
    trans_di = _extract_code(text, "거래명세서구분", 1)
    tax_di = _extract_code(text, "세금계산서구분", 1)

    stock_nm = compound_named_values.get("stock_nm") or _extract_named_text(text, ("재고위치명", "재고명"))
    stock_apply_cd = _extract_code(text, "재고적용처", 5) or _extract_code(text, "재고적용처코드", 5)
    stock_apply_nm = _extract_named_text(text, ("재고적용처명", "재고적용처"))

    add_nm = _extract_named_text(text, ("등록자명", "등록자"))
    mod_nm = _extract_named_text(text, ("수정자명", "수정자"))

    stock_cds = _extract_stock_codes(text)

    # "재고위치 본사창고" 같은 이름 조건 보정
    # 단, "재고위치 000001"처럼 숫자 코드는 stock_cds로 이미 잡히므로 이름으로 중복 처리하지 않는다.
    if not stock_nm and not stock_cds and not _has_explicit_all_stock_locations(text):
        stock_nm = _extract_named_text(text, ("재고위치",))
    if _has_explicit_all_stock_locations(text):
        stock_nm = ""
    stock_nm = _trim_io_named_value_at_next_label(stock_nm)
    if stock_cds and stock_nm in stock_cds:
        # A numeric stock code is not a location-name LIKE condition.
        stock_nm = ""

    if ven_cd:
        params["ven_cd"] = ven_cd
    if ven_nm:
        params["ven_nm"] = ven_nm

    if physic_cd:
        params["physic_cd"] = physic_cd
    if physic_nm:
        params["physic_nm"] = physic_nm

    if maker_cd:
        params["maker_cd"] = maker_cd
        params["product_ven_cd"] = maker_cd
    if maker_nm:
        params["maker_nm"] = maker_nm
        params["product_ven_nm"] = maker_nm

    if order_cd:
        params["order_cd"] = order_cd
    if order_nm:
        params["order_nm"] = order_nm

    if buy_cd:
        params["buy_cd"] = buy_cd
    if buy_nm:
        params["buy_nm"] = buy_nm

    if real_ven_cd:
        params["real_ven_cd"] = real_ven_cd
    if real_ven_nm:
        params["real_ven_nm"] = real_ven_nm

    if sales_man:
        params["sales_man"] = sales_man
    if sales_man_nm:
        params["sales_man_nm"] = sales_man_nm

    if product_group_nm:
        params["product_group_nm"] = product_group_nm

    if product_di_nm:
        params["product_di_nm"] = product_di_nm

    if product_class_nm:
        params["product_class_nm"] = product_class_nm

    if ven_group_nm:
        params["ven_group_nm"] = ven_group_nm
    if ven_kind_nm:
        params["ven_kind_nm"] = ven_kind_nm

    if in_seq:
        params["in_seq"] = in_seq
    if out_seq:
        params["out_seq"] = out_seq

    if trans_di:
        params["trans_di"] = trans_di
    if tax_di:
        params["tax_di"] = tax_di

    if stock_nm:
        params["stock_nm"] = stock_nm

    if stock_apply_cd:
        params["stock_apply_cd"] = stock_apply_cd
    if stock_apply_nm:
        params["stock_apply_nm"] = stock_apply_nm


    if add_nm:
        params["add_nm"] = add_nm
    if mod_nm:
        params["mod_nm"] = mod_nm


    if trans_seq:
        params["trans_seq"] = trans_seq
    if tax_seq:
        params["tax_seq"] = tax_seq

    if stock_cds:
        params["stock_cds"] = stock_cds
        if len(stock_cds) == 1:
            params["stock_cd"] = stock_cds[0]

    for word, prefix in _IO_PREFIX_WORDS.items():
        if word in text:
            params["io_gu_prefix"] = prefix
            break

    if "거래명세서" in text:
        trans_di = _extract_transaction_statement_direction(text)
        if trans_di:
            params.setdefault("trans_di", trans_di)


    if "세금계산서" in text:
        if "회계매입" in text:
            params.setdefault("tax_di", "2")
        elif "회계매출" in text:
            params.setdefault("tax_di", "4")
        elif "매입분" in text or "매입만" in text or "매입" in text:
            params.setdefault("tax_di", "1")
        elif "매출분" in text or "매출만" in text or "매출" in text:
            params.setdefault("tax_di", "3")
            
    # 제품수불현황용
    if _has_any(text, _PRODUCT_FLOW_WORDS):
        if "실수불" in text:
            params["stock_mode"] = "실수불"
        elif "장부수불" in text:
            params["stock_mode"] = "장부수불"

        if "조회범위 전체" in text or "전체로 조회" in text:
            params["flow_scope"] = "전체"
        elif "조회범위 매입" in text or "매입만" in text:
            params["flow_scope"] = "매입"
        elif "조회범위 매출" in text or "매출만" in text:
            params["flow_scope"] = "매출"

        if "입출고일자" in text:
            params["date_basis"] = "입출고일자"
        elif "명세서일자" in text:
            params["date_basis"] = "명세서일자"

    # 제품재고현황용
    if "실재고" in text and "월집계" not in text:
        params["stock_mode"] = "실재고"
    elif "장부재고" in text and "월집계" not in text:
        params["stock_mode"] = "장부재고"

    if (
        "재고집계기준 제조사" in text
        or "제조사로 조회" in text
        or "제조사 기준" in text
    ):
        params["group_basis"] = "제조사"
    elif (
        "재고집계기준 발주처" in text
        or "발주처로 조회" in text
        or "발주처 기준" in text
    ):
        params["group_basis"] = "발주처"
    elif (
        "재고집계기준 매입처" in text
        or "매입처로 조회" in text
        or "매입처 기준" in text
    ):
        params["group_basis"] = "매입처"

    if (
        "재고단가기준 총평균단가" in text
        or "총평균단가로 조회" in text
        or "총평균단가 기준" in text
    ):
        params["price_mode"] = "총평균단가"
    elif (
        "재고단가기준 최종매입가" in text
        or "최종매입가로 조회" in text
        or "최종매입가 기준" in text
    ):
        params["price_mode"] = "최종매입가"
    elif (
        "재고단가기준 기준가" in text
        or "기준가로 조회" in text
        or "기준가 기준" in text
    ):
        params["price_mode"] = "기준가"
    elif (
        "재고단가기준 현보험약가" in text
        or "현보험약가로 조회" in text
        or "현보험약가 기준" in text
    ):
        params["price_mode"] = "현보험약가"

    return params

# Current-user text is the sole source for outbound validation intent.  In
# particular, retrieved RAG context and an already-resolved action must never
# add validation work to a detail query.
_OUTBOUND_DETAIL_ACTIONS = {
    "출고명세 조회",
    "출고↔거래명세서 검증",
    "출고↔세금계산서 검증",
}
_VALIDATION_DOCUMENT_ACTIONS = {"거래명세서 공통 조회", "세금계산서 공통 조회"}
_IO_VALIDATION_EXPLANATION_WORDS = (
    "무슨뜻",
    "방법",
    "설명",
    "원인",
    "문서",
    "rag",
    "사용법",
    "왜",
    "이유",
    "검색",
    "자료",
)


def _is_structured_outbound_validation_request(raw: str) -> bool:
    # This comparison is intentionally limited to validation intent. The
    # general parser still receives its original normalized text.
    normalized = re.sub(r"\s+", "", _norm(raw))
    if not (
        any(word in normalized for word in ("출고", "매출"))
        and any(document in normalized for document in ("거래명세서", "세금계산서"))
        and any(word in normalized for word in ("검증", "불일치"))
    ):
        return False
    return not is_io_validation_explanation_request(normalized)


def is_io_validation_explanation_request(raw: str) -> bool:
    """Return whether a transaction/tax question has explanation or RAG intent."""
    normalized = re.sub(r"\s+", "", _norm(raw))
    if not any(document in normalized for document in ("거래명세서", "세금계산서")):
        return False
    lowered = normalized.lower()
    # "부적합자료" and "불일치 자료" are result requests, not help/RAG intent.
    # Keep actual explanation terms authoritative so existing help questions remain outside IO execution.
    if any(marker in normalized for marker in ("검증", "부적합", "불일치", "상세합계")):
        return (
            any(word in lowered for word in ("무슨뜻", "방법", "설명", "원인", "사용법", "왜", "이유"))
            or "rag" in lowered
            or "문서에서" in normalized
            or "자료에서" in normalized
        )
    return any(word in lowered for word in _IO_VALIDATION_EXPLANATION_WORDS)


def is_outbound_validation_explanation_request(raw: str) -> bool:
    """Backward-compatible alias for the shared IO validation explanation guard."""
    return is_io_validation_explanation_request(raw)


def _apply_outbound_validation_intent(
    params: Dict[str, Any],
    *,
    action: str,
    raw: str,
) -> Dict[str, Any]:
    """Attach outbound validation flags after the structured action is known."""
    result = dict(params or {})
    if action not in _OUTBOUND_DETAIL_ACTIONS:
        return result

    for key in (
        "validation_requested",
        "validation_trans",
        "validation_tax",
        "only_mismatch",
        "only_mismatch_trans",
        "only_mismatch_tax",
        "validation_intent_source",
    ):
        result.pop(key, None)

    result.update(
        {
            "validation_requested": False,
            "validation_trans": False,
            "validation_tax": False,
        }
    )
    if not _is_structured_outbound_validation_request(raw):
        return result

    normalized = re.sub(r"\s+", "", _norm(raw))
    has_transaction = "거래명세서" in normalized
    has_tax = "세금계산서" in normalized
    if not has_transaction and not has_tax:
        # A generic outbound validation has no existing single-side contract.
        # Validate both correlations rather than guessing one of them.
        has_transaction = True
        has_tax = True

    result.update(
        {
            "validation_requested": True,
            "validation_trans": has_transaction,
            "validation_tax": has_tax,
            "validation_intent_source": "user_text",
        }
    )
    if "불일치" in normalized:
        result["only_mismatch"] = "Y"
        if has_transaction:
            result["only_mismatch_trans"] = "Y"
        if has_tax:
            result["only_mismatch_tax"] = "Y"
    return result


def _apply_transaction_document_validation_intent(
    params: Dict[str, Any],
    *,
    action: str,
    raw: str,
) -> Dict[str, Any]:
    """Attach validation only when a common-document user explicitly requests it."""
    result = dict(params or {})
    if action not in _VALIDATION_DOCUMENT_ACTIONS:
        return result

    for key in ("validation_requested", "only_mismatch", "validation_intent_source", "validation_scope"):
        result.pop(key, None)

    normalized = re.sub(r"\s+", "", _norm(raw))
    if is_io_validation_explanation_request(normalized):
        return result

    validation_requested = any(token in normalized for token in ("검증", "부적합", "불일치", "상세합계"))
    if not validation_requested:
        return result

    result["validation_requested"] = True
    result["validation_intent_source"] = "user_text"
    # A new deterministic NLQ has no current-table ownership. Its explicit
    # validation contract is the full common-document condition set, not display TOP.
    result["validation_scope"] = "full_range"
    if "불일치" in normalized or "부적합" in normalized:
        result["only_mismatch"] = "Y"
    return result


# 입출고/재고 NLQ 해석의 최상위 함수
# 입출고/재고 관련 신호가 있는지 보고, 관련 신호가 있으면 extract_params()로 파싱한 뒤
# 입출고/재고 NLQ 의도를 판정한다.
def resolve_io_nlq(text: str, *, today: date | None = None) -> Optional[Dict[str, Any]]:
    from app.services.erp_table_query_service import FilterInputError
    try:
        return _resolve_io_nlq(text, today=today)
    except FilterInputError as exc:
        return {"action": "조회조건 확인", "params": {}, "result_status": "input_required",
                "condition_hint": str(exc)}


def _resolve_io_nlq(text: str, *, today: date | None = None) -> Optional[Dict[str, Any]]:
    raw = normalize_current_stock_location_label(_split_compact_relative_day_action(_norm(text)))
    if not raw:
        return None

    if unregistered_io_status_phrase(raw):
        return None

    from app.services.erp_table_nlq import is_order_calculation_request, resolve_registered_erp_table_nlq
    if is_order_calculation_request(raw):
        return resolve_registered_erp_table_nlq(raw, today=today)

    registered = resolve_registered_erp_table_nlq(raw, today=today)
    if isinstance(registered, dict):
        return registered

    # Explanation/help questions must continue to the normal answer or RAG
    # route.  They are not structured requests for an outbound DB result.
    if is_io_validation_explanation_request(raw):
        return None

    semantic_group = extract_product_prescription_semantic(raw)
    semantic_conflict = has_product_prescription_semantic_conflict(raw)
    semantic_source = strip_product_prescription_semantic_terms(raw) if (semantic_group or semantic_conflict) else raw
    grade_filters = extract_product_inventory_grade_filters(semantic_source) if _has_any(raw, (*_CURRENT_STOCK_WORDS, *_PRODUCT_INVENTORY_WORDS)) else {}
    params = extract_params(remove_product_inventory_grade_phrases(semantic_source) if grade_filters else semantic_source, today=today)
    if semantic_group:
        params["product_prescription_semantic"] = semantic_group
    if semantic_conflict:
        params["_product_prescription_semantic_conflict"] = True
    frequency_grade = _extract_product_inventory_frequency_grade(raw)

    def _result(action: str, params_in: Dict[str, Any]) -> Dict[str, Any]:
        fixed_params = _normalize_io_detail_vendor_params(
            params_in,
            action=action,
            raw=raw,
        )
        fixed_params = sanitize_io_named_condition_values(
            fixed_params,
            action=action,
        )
        fixed_params = _apply_outbound_validation_intent(
            fixed_params,
            action=action,
            raw=raw,
        )
        fixed_params = _apply_transaction_document_validation_intent(
            fixed_params,
            action=action,
            raw=raw,
        )
        if action == "제품재고현황 조회" and re.search(r"(?:발주처|제조사)(?:명)?별\s+\S+", raw):
            # '<dimension>별 <name>' does not identify whether the name is a
            # group value or an independent filter. Fail closed before ERP.
            for key in ("order_nm", "maker_nm", "product_ven_nm"):
                fixed_params.pop(key, None)
            fixed_params["_ambiguous_grouping_label"] = True
        return {"action": action, "params": fixed_params}

    # 입고/출고/명세서/세금계산서 일자 기준 조회에서도
    # "2026", "2024~2026", "202605" 같은 기간 표현을 date_from/date_to로 보정한다.
    if (
        not _has_any(raw, _PRODUCT_IO_WORDS)
        and "월집계" not in raw
        and any(k in raw for k in ("입고명세", "출고명세", "거래명세서", "세금계산서", "입고", "출고", "매입", "매출"))
    ):
        params = _apply_date_params_for_io_detail(params, raw)

    if _has_any(raw, _PRODUCT_INFORMATION_WORDS):
        from app.services.exact_product_selection import extract_list
        raw, exact_products = extract_list(raw)
        # Consume the registered action aliases before the common entity extractor.
        manager_filters, manager_residual = extract_product_manager_filters(raw)
        entity_text = manager_residual
        for alias in sorted(_PRODUCT_INFORMATION_WORDS, key=len, reverse=True):
            entity_text = entity_text.replace(alias, " ")
        info_frequency = re.search(r"(?:출고)?빈도(?:등급|구분)?\s*[:=]?\s*([A-FX])(?:\s*등급)?", raw, re.IGNORECASE)
        if info_frequency:
            frequency_grade = info_frequency.group(1).upper()
            entity_text = entity_text.replace(info_frequency.group(0), " ")
        di_semantic = extract_product_di_semantic_group(raw)
        if di_semantic:
            entity_text = strip_product_di_semantic_terms(entity_text)
        params = extract_params(entity_text, today=today)
        params.update(manager_filters)
        product_name = clean_text(params.get("physic_nm"))
        next_condition = re.search(
            r"\s+(?=(?:등록자명|등록자|수정자명|수정자)(?:\s|[:：=]))",
            product_name,
        )
        if next_condition:
            product_name = clean_text(product_name[:next_condition.start()])
            params["physic_nm"] = product_name
        for key, labels in (
            ("add_nm", ("등록자명", "등록자")),
            ("mod_nm", ("수정자명", "수정자")),
        ):
            value = clean_text(params.get(key))
            if value and product_name and any(
                re.match(rf"{label}\s+{re.escape(value)}(?:\s|$)", product_name)
                for label in labels
            ):
                params.pop(key, None)
        unsupported_dates = []
        for label in ("등록일자", "등록일", "수정일자", "수정일"):
            match = re.search(
                rf"(?<![0-9A-Za-z가-힣]){label}\s*[:=]?\s*(\d{{4}}(?:[-./]?\d{{2}}){{0,2}})(?!\d)",
                entity_text,
            )
            if match and not re.search(
                rf"(?:제품명|품목명|상품명)\s*[:=]?\s*{label}(?:\s|$)", entity_text
            ):
                unsupported_dates.append(f"{label} {match.group(1)}")
        if unsupported_dates:
            params["_product_information_unsupported_conditions"] = unsupported_dates
        from app.services.erp_table_nlq import _extract_name, _extract_code
        from app.sims.meta.erp_table_feature_registry import RDDBC230, filter_labels
        for key in ("product_keyword", "maker_nm", "product_group_nm", "product_di_nm", "product_class_nm"):
            if key == "maker_nm" and params.get("maker_cd"):
                continue
            value = _extract_name(entity_text, filter_labels(RDDBC230, key))
            if value:
                params[key] = value
        for key in ("insu_cd", "barcode"):
            value = _extract_code(entity_text, filter_labels(RDDBC230, key))
            if value:
                params[key] = value
        semantic_group = extract_product_prescription_semantic(raw)
        if semantic_group:
            params["product_prescription_semantic"] = semantic_group
        if di_semantic and not params.get("product_di_nm"):
            params["product_di_semantic_group"] = di_semantic
        if semantic_conflict:
            params["_product_prescription_semantic_conflict"] = True
        unlabeled_source = strip_product_prescription_semantic_terms(manager_residual) if semantic_group else manager_residual
        if di_semantic:
            unlabeled_source = strip_product_di_semantic_terms(unlabeled_source)
        if info_frequency:
            unlabeled_source = unlabeled_source.replace(info_frequency.group(0), " ")
        unlabeled_name = _extract_unlabeled_entity_phrase(unlabeled_source, "제품정보 조회")
        if (
            unlabeled_name
            and not _has_explicit_name_label(raw)
            and not clean_text(params.get("physic_cd"))
        ):
            if clean_text(params.get("physic_nm")) == unlabeled_name:
                params.pop("physic_nm", None)
            params["_product_information_unlabeled_name"] = unlabeled_name
        if frequency_grade:
            params["frequency_grade"] = "unavailable" if frequency_grade == "빈도자료 부족" else frequency_grade
        for key, label_pattern in (
            ("profit_grade", r"(?:품목\s*)?손익"),
            ("contribution_grade", r"(?:품목\s*)?기여(?:도)?"),
        ):
            match = re.search(
                rf"{label_pattern}\s*등급\s*[:=]?\s*([A-EX])(?:\s*등급)?",
                raw,
                re.IGNORECASE,
            )
            if match:
                params[key] = match.group(1).upper()
        if "신규품목" in raw or "신규 제품" in raw:
            params["lifecycle_status"] = "new_product"
        elif "기존품목" in raw or "기존 제품" in raw:
            params["lifecycle_status"] = "established_product"
        elif "최초 입고정보 없음" in raw:
            params["lifecycle_status"] = "unknown_lifecycle"
        if exact_products:
            params.pop("physic_cd", None)
            params["exact_product_codes"] = list(exact_products)
        return _result("제품정보 조회", params)

    # A terminal generic stock request asks for the current stock view unless a
    # product-inventory ledger intent is explicit.  Do not treat "재고" merely
    # appearing inside a policy/explanation question as an executable action.
    compact_raw = re.sub(r"\s+", "", raw)
    is_explicit_product_inventory = _has_any(raw, _PRODUCT_INVENTORY_WORDS) or _has_any(
        compact_raw,
        tuple(re.sub(r"\s+", "", phrase) for phrase in _PRODUCT_INVENTORY_WORDS),
    )
    if _has_any(raw, _CURRENT_STOCK_WORDS) or (
        _has_bare_current_stock_intent(raw) and not is_explicit_product_inventory
    ):
        params = _apply_date_params_for_product_inventory(params, raw)
        params.update(grade_filters)
        if frequency_grade:
            params["frequency_grade"] = frequency_grade
            params = _remove_product_inventory_frequency_phrase(params, frequency_grade)
        return _result("현재고 조회", params)

    if _has_any(raw, _PRODUCT_FLOW_WORDS):

        params = _apply_date_params_for_product_flow(params, raw)

    is_common_doc_query = "공통" in raw
    is_check_query = ("불일치" in raw or "검증" in raw or "부적합" in raw or "누락" in raw)

    if not is_common_doc_query and is_check_query:
        if ("입고" in raw or "매입" in raw) and "거래명세서" in raw:
            check_params = _ensure_default_date_range_for_heavy_check(params)
            return _result(
                "입고↔거래명세서 검증",
                {**check_params, "only_mismatch_trans": "Y"},
            )

        if ("입고" in raw or "매입" in raw) and "세금계산서" in raw:
            check_params = _ensure_default_date_range_for_heavy_check(params)
            return _result(
                "입고↔세금계산서 검증",
                {**check_params, "only_mismatch_tax": "Y"},
            )

        if (
            ("출고" in raw or "매출" in raw)
            and "거래명세서" in raw
            and "세금계산서" in raw
            and _is_structured_outbound_validation_request(raw)
        ):
            check_params = _ensure_default_date_range_for_heavy_check(params)
            return _result("출고명세 조회", check_params)

        if (
            ("출고" in raw or "매출" in raw)
            and "거래명세서" in raw
            and _is_structured_outbound_validation_request(raw)
        ):
            check_params = _ensure_default_date_range_for_heavy_check(params)
            return _result(
                "출고↔거래명세서 검증",
                check_params,
            )

        if (
            ("출고" in raw or "매출" in raw)
            and "세금계산서" in raw
            and _is_structured_outbound_validation_request(raw)
        ):
            check_params = _ensure_default_date_range_for_heavy_check(params)
            return _result(
                "출고↔세금계산서 검증",
                check_params,
            )

        if (
            ("출고" in raw or "매출" in raw)
            and "출고명세" in raw
            and _is_structured_outbound_validation_request(raw)
        ):
            check_params = _ensure_default_date_range_for_heavy_check(params)
            return _result("출고명세 조회", check_params)

    # 월집계는 제품수불/제품재고보다 먼저 판정한다.
    # 예: "실재고월집계 2025 제품 00029 조회"
    if "실재고" in raw and "월집계" in raw:
        stock_params = _apply_month_params_for_monthly_stock(params, raw)
        return _result("실재고월집계 조회", stock_params)

    if "장부재고" in raw and "월집계" in raw:
        stock_params = _apply_month_params_for_monthly_stock(params, raw)
        return _result("장부재고월집계 조회", stock_params)


    if _has_any(raw, _PRODUCT_FLOW_WORDS):
        return _result("제품수불현황 조회", params)

    if is_explicit_product_inventory:
        params = _apply_date_params_for_product_inventory(params, raw)
        params.update(grade_filters)
        if frequency_grade:
            params["frequency_grade"] = frequency_grade
            params = _remove_product_inventory_frequency_phrase(params, frequency_grade)
        return _result("제품재고현황 조회", params)

    # 명시적으로 입고명세 / 출고명세를 말한 경우에는
    # 거래명세서순번 / 세금계산서순번이 들어 있어도 상세 조회를 우선한다.
    if "출고명세" in raw:
        return _result("출고명세 조회", params)

    if "입고명세" in raw:
        return _result("입고명세 조회", params)

    # 공통 조회는 '공통'을 명시했을 때 우선
    if "거래명세서 공통" in raw:
        return _result("거래명세서 공통 조회", params)

    if "세금계산서 공통" in raw:
        return _result("세금계산서 공통 조회", params)

    # 상세 명시가 없을 때만 공통 조회로 해석
    if "거래명세서" in raw and "입고명세" not in raw and "출고명세" not in raw:
        return _result("거래명세서 공통 조회", params)

    if "세금계산서" in raw and "입고명세" not in raw and "출고명세" not in raw:
        return _result("세금계산서 공통 조회", params)
    
    txn_signal = _has_transaction_signal(raw)

    # 거래처 마스터 의도가 분명하면 io_nlq가 가로채지 않는다.
    # 예:
    # - "한미 매입처에서 거래처 조회 해줘" -> None (vendors NLQ)
    # - "거래처 마스터에서 대표자명 김 조회" -> None (vendors NLQ)
    # - "수정일자 20250714 거래처 조회" -> None (vendors NLQ)
    if _looks_vendor_master_query(raw):
        return None

    # 명시 액션(입고명세/출고명세)이 있으면 거래축 조건어보다 우선한다.
    if "입고" in raw or ("매입" in raw and "매입처" not in raw):
        return _result("입고명세 조회", params)

    if "출고" in raw or ("매출" in raw and "매출처" not in raw):
        return _result("출고명세 조회", params)
    
    # 거래처 속성어 + 거래/집계 신호는 거래축 조건어로 해석
    # 예:
    # - "한미 매입처에서 거래처 내역 조회 해줘" -> 입고명세 조회
    # - "동아 제조사 거래처 내역 조회"       -> 입고명세 조회
    # - "백합 발주처 거래내역 조회"          -> 입고명세 조회
    # - "한미 매출처 거래내역 보여줘"        -> 출고명세 조회
    if txn_signal and any(w in raw for w in _PURCHASE_SIDE_VENDOR_WORDS):
        return _result("입고명세 조회", params)

    if txn_signal and any(w in raw for w in _SALES_SIDE_VENDOR_WORDS):
        return _result("출고명세 조회", params)
    

    # 일반 fallback
    # - "매입처", "매출처" 단독은 입고/출고 의미로 보지 않는다.

    if "출고" in raw:
        return _result("출고명세 조회", params)

    if "입고" in raw:
        return _result("입고명세 조회", params)

        return None
