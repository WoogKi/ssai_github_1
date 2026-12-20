# app/ui/current_table_followups/generic.py
# 현재표 generic/마스터류 후속분석
# Create 2026-06-17

from __future__ import annotations

import re
from typing import Any, Callable

import pandas as pd

from app.services.dashboard_inventory_frequency_snapshot import EXTENDED_FREQUENCY_PROJECTION_GRADES


def _compact(text: Any) -> str:
    return re.sub(r"\s+", "", str(text or "").strip())


def parse_current_table_rank_request(
    query: Any,
    *,
    default_limit: int = 20,
) -> tuple[str, int]:
    """Return the canonical row-ranking direction and limit.

    The parser deliberately keeps ranking words separate from column names and
    filter values.  An empty direction means that the request is not a rank
    request.  Superlatives without an explicit count select one row.
    """
    compact = _compact(query)
    lower = compact.lower()
    if not compact:
        return "", 0

    low = bool(re.search(r"(?:low|하위|최저|적은순|제일적은|가장적은)", lower))
    high = bool(re.search(r"(?:top|high|상위|최고|1위|많은순|제일많은|가장많은)", lower))
    if "작은" in compact and not any(marker in compact for marker in ("보다작은", "작거나같")):
        low = True
    if "적은" in compact and not any(marker in compact for marker in ("보다적은",)):
        low = True
    if "큰" in compact and not any(marker in compact for marker in ("보다큰", "크거나같")):
        high = True
    if "많은" in compact and not any(marker in compact for marker in ("보다많은",)):
        high = True

    if low == high:
        return "", 0

    limit = 0
    rank_count = re.search(
        r"(?:top|high|low|상위|하위)\s*(\d{1,3})",
        str(query or ""),
        flags=re.IGNORECASE,
    )
    if rank_count:
        limit = int(rank_count.group(1))
    else:
        row_count = re.search(r"(\d{1,3})\s*(?:개|건|행)(?:만)?", str(query or ""))
        if row_count:
            limit = int(row_count.group(1))

    if limit <= 0:
        if any(
            marker in compact
            for marker in ("최고", "최저", "1위", "제일많은", "가장많은", "제일적은", "가장적은")
        ):
            limit = 1
        else:
            limit = max(int(default_limit or 20), 1)
    return ("asc" if low else "desc"), min(limit, 500)


def _explicit_current_table_row_limit(query: Any) -> int:
    """Read only an explicit row-count suffix such as ``10개`` or ``10건만``."""
    match = re.search(r"(\d{1,3})\s*(?:개|건|행)(?:만)?", str(query or ""))
    if not match:
        return 0
    return min(max(int(match.group(1)), 1), 500)


def _clean_group_value(v: Any) -> str:
    try:
        if pd.isna(v):
            return "(미지정)"
    except Exception:
        pass
    s = str(v or "").strip()
    if s in {"", "None", "none", "NONE", "nan", "NaN", "NAN", "<NA>", "NaT", "NULL", "null"}:
        return "(미지정)"
    return s




def _norm_col_name(value: Any) -> str:
    """컬럼명 비교용 정규화: 공백/구분자 제거, 영문 소문자."""
    return re.sub(r"[\s_\-./()\[\]{}·　]+", "", str(value or "").strip()).lower()



def _norm_numeric_query(value: Any) -> str:
    """숫자 조건 비교용 정규화: 컬럼명 매칭용 구분자는 제거하되 소수점은 보존한다."""
    return re.sub(r"[\s_\-/()\[\]{}·　]+", "", str(value or "").strip()).lower()

def _find_col_loose(
    df: pd.DataFrame,
    *,
    exact: tuple[str, ...] = (),
    include_any: tuple[str, ...] = (),
    include_all: tuple[str, ...] = (),
    exclude_any: tuple[str, ...] = (),
) -> str:
    """
    현재표 마스터류 컬럼 탐색 보강.

    기존 helpers['find_col']이 못 잡는 경우를 대비해
    공백/전각공백/괄호/언더스코어 차이를 제거한 뒤 다시 찾는다.
    """
    if not isinstance(df, pd.DataFrame) or df.empty:
        return ""

    cols = [str(c) for c in df.columns]
    norm_pairs = [(_norm_col_name(c), c) for c in cols]

    # 1) 정규화 exact
    exact_norms = [_norm_col_name(x) for x in exact if str(x or "").strip()]
    for target in exact_norms:
        for cn, c in norm_pairs:
            if cn == target:
                return c

    exclude_norms = [_norm_col_name(x) for x in exclude_any if str(x or "").strip()]
    include_all_norms = [_norm_col_name(x) for x in include_all if str(x or "").strip()]
    include_any_norms = [_norm_col_name(x) for x in include_any if str(x or "").strip()]

    # 2) include_all 우선
    if include_all_norms:
        for cn, c in norm_pairs:
            if exclude_norms and any(x in cn for x in exclude_norms):
                continue
            if all(x in cn for x in include_all_norms):
                return c

    # 3) include_any
    if include_any_norms:
        for cn, c in norm_pairs:
            if exclude_norms and any(x in cn for x in exclude_norms):
                continue
            if any(x in cn for x in include_any_norms):
                return c

    return ""


def _find_col_with_helper(
    df: pd.DataFrame,
    find_col: Callable[..., str],
    *,
    exact: tuple[str, ...] = (),
    include_any: tuple[str, ...] = (),
    include_all: tuple[str, ...] = (),
    exclude_any: tuple[str, ...] = (),
) -> str:
    """공통 find_col 호출 후 실패하면 loose finder로 재시도."""
    col = ""
    try:
        col = find_col(
            df,
            exact=exact,
            include_any=include_any,
            exclude_any=exclude_any,
        )
    except Exception:
        col = ""

    if col:
        return col

    return _find_col_loose(
        df,
        exact=exact,
        include_any=include_any,
        include_all=include_all,
        exclude_any=exclude_any,
    )

def _distinct_count_summary(
    df: pd.DataFrame,
    *,
    group_col: str,
    distinct_col: str | None,
    count_label: str,
) -> pd.DataFrame:
    """
    마스터류 현재표 후속분석용 group count.

    - 거래처/제품/사용자 마스터는 금액·수량 컬럼이 없을 수 있으므로
      건수/고유건수 중심으로 집계한다.
    - distinct_col이 있으면 고유건수, 없으면 행수 기준이다.
    """
    if not isinstance(df, pd.DataFrame) or df.empty or group_col not in df.columns:
        return pd.DataFrame()

    work = df.copy()
    work[group_col] = work[group_col].map(_clean_group_value)

    g = work.groupby(group_col, dropna=False)

    out = pd.DataFrame({
        group_col: g.size().index.astype(str),
        "행수": g.size().values,
    })

    if distinct_col and distinct_col in work.columns:
        out[count_label] = g[distinct_col].nunique(dropna=True).values
    else:
        out[count_label] = out["행수"]

    out = out.sort_values([count_label, "행수", group_col], ascending=[False, False, True]).reset_index(drop=True)
    out.insert(0, "순번", range(1, len(out) + 1))
    return out


def _apply_top_if_requested(out: pd.DataFrame, compact_query: str, top_n: int) -> pd.DataFrame:
    if not isinstance(out, pd.DataFrame) or out.empty:
        return out
    if top_n and any(w in compact_query for w in ("TOP", "top", "상위")):
        out = out.head(int(top_n)).copy()
        if "순번" in out.columns:
            out["순번"] = range(1, len(out) + 1)
    return out


def _main_columns_first(out: pd.DataFrame, cols: tuple[str, ...]) -> pd.DataFrame:
    if not isinstance(out, pd.DataFrame) or out.empty:
        return out
    front = [c for c in cols if c in out.columns]
    return out[front + [c for c in out.columns if c not in front]]


# ---------------------------------------------------------------------
# 현재표 공통 컬럼 필터
# ---------------------------------------------------------------------
_COMMON_FILTER_DETAIL_WORDS = (
    "상세", "상세히", "상세하게", "상세표",
    "목록", "리스트", "보여", "보여줘", "보여주세요",
    "조회", "검색", "찾아", "찾아줘", "필터", "추출", "걸러", "만",
)

_COMMON_FILTER_VALUE_SUFFIXES = (
    "상세하게보여주세요", "상세하게보여줘", "상세히보여주세요", "상세히보여줘",
    "자세히보여주세요", "자세히보여줘", "제세히보여주세요", "제세히보여줘",
    "상세표만들어줘", "상세표만들어", "목록으로보여줘", "목록보여줘",
    "리스트보여줘", "보여주세요", "보여줘요", "보여줘", "알려주세요", "알려줘",
    "조회해주세요", "조회해줘", "찾아주세요", "찾아줘", "검색해주세요", "검색해줘",
    "상세하게", "상세히", "제세히", "상세표", "상세", "목록", "리스트", "필터", "추출", "걸러줘",
    "보여", "조회", "검색", "찾아", "알려", "으로", "만", "인것", "인거", "인자료", "인데이터",
)

_COMMON_FILTER_SKIP_COLUMNS = {
    "순번", "행수", "건수", "품목수", "제품수", "거래처수", "매입처수", "재고적용처수",
    "집계건수", "총집계건수", "row_count", "rows",
}


def _normalize_common_filter_query(query: str) -> str:
    t = str(query or "").strip()
    if not t:
        return ""
    t = re.sub(r"현\s*제\s*표", "현재표", t)
    t = re.sub(r"현재\s*표", "현재표", t)
    return re.sub(r"\s+", " ", t).strip()


def _common_filter_body(query: str) -> str:
    compact_query = _compact(_normalize_common_filter_query(query))
    for anchor in ("현재표", "현재조회결과", "현재결과"):
        compact_query = compact_query.replace(anchor, "")
    return compact_query


def _has_common_filter_intent(query: str) -> bool:
    normalized = _normalize_common_filter_query(query)
    compact_query = _compact(normalized)
    if not any(anchor in compact_query for anchor in ("현재표", "현재조회결과", "현재결과")):
        # dispatcher가 현재표 질문만 태우지만, 방어적으로 앵커를 확인한다.
        return False
    body = _common_filter_body(normalized)
    if any(w in body for w in _COMMON_FILTER_DETAIL_WORDS):
        return True
    return bool(re.search(r"\d", body)) and any(
        w in body
        for w in ("이상", "이하", "초과", "미만", "같다", "동일", "다르다", ">=", "<=", ">", "<", "==", "!=")
    )


def _column_filter_aliases(col: str) -> list[str]:
    """현재표 컬럼 필터용 컬럼명 alias 목록."""
    raw = str(col or "").strip()
    norm = _norm_col_name(raw)
    aliases: list[str] = []

    def _add(value: str) -> None:
        v = _norm_col_name(value)
        if len(v) >= 2 and v not in aliases:
            aliases.append(v)

    _add(norm)

    # '제조사명 한미', '거래처명 대학약국'이 기본이다.
    # 다만 사용자가 '제조사 한미', '거래처 대학약국'처럼 '명'을 빼는 경우를 보조한다.
    if raw.endswith("명") and len(raw) >= 3:
        _add(raw[:-1])

    # 코드 컬럼은 값 필터 대상이 될 수 있으므로 '코드' 제거 alias는 만들지 않는다.
    # '제품명'의 alias '제품'은 너무 넓지만, 현재표 필터 질문에서는 유용하다.
    if raw in {"제품명", "품목명", "상품명"}:
        _add("제품")
        _add("품목")
        _add("상품")
    if raw == "규격":
        _add("제품규격")

    alias_map = {
        "제약사명": ("제약사", "제조사", "제조사명"),
        "제조사명": ("제조사", "제약사", "제약사명"),
        "추세판정": ("판정", "추세", "추세판정"),
        "분석자료원": ("자료원", "분석자료원"),
        "기간구분": ("기간", "기간구분"),
        "당월 진척률": ("당월진척률", "진척률"),
        "평가월 진척률": ("평가월진척률", "달성률", "진척률"),
        "총매출액": ("매출액", "총매출", "매출"),
        "부족예상수량": ("부족제품수", "부족수량", "제품부족수량", "부족예상수량"),
        "배정부족예상수량": ("부족제품수", "부족수량", "제품부족수량", "부족예상수량"),
    }
    for extra in alias_map.get(raw, ()):
        _add(extra)

    # 숫자 조건에서는 사용자가 "현재재고수량" 대신 "재고수량"처럼
    # 업무식 짧은 명칭을 쓰는 경우가 많다. 단, 너무 과한 alias는 오탐을 만들 수 있으므로
    # 자주 쓰는 접두어만 보조 alias로 둔다.
    for prefix in ("현재", "기말", "실", "장부", "총"):
        if raw.startswith(prefix) and len(raw) > len(prefix) + 1:
            _add(raw[len(prefix):])

    return aliases


def _first_series_for_column(df: pd.DataFrame, col: str) -> pd.Series:
    """중복 컬럼명이 있어도 첫 번째 실제 컬럼 Series만 사용한다."""
    try:
        if not isinstance(df, pd.DataFrame) or col not in df.columns:
            return pd.Series(dtype="object")
        idx = list(df.columns).index(col)
        sr = df.iloc[:, idx]
        if isinstance(sr, pd.Series):
            return sr
    except Exception:
        pass
    try:
        value = df[col]
        if isinstance(value, pd.DataFrame):
            return value.iloc[:, 0]
        return value
    except Exception:
        return pd.Series(dtype="object")


def _filter_value_start(value: str, *, strip_particle=True) -> str:
    raw = re.sub(r"^[=:：]+\s*", "", value.strip())
    return re.sub(r"^(?:은|는|이|가|을|를|의)\s+", "", raw) if strip_particle else raw


def _strip_common_filter_value(value: str, *, known_values: pd.Series | None = None) -> str:
    """컬럼명 뒤에 붙은 값에서 실행어/조사/구분자를 제거한다."""
    raw = _filter_value_start(str(value or ""), strip_particle=False)
    v = _norm_col_name(raw)
    if not v:
        return ""

    changed = True
    command_removed = False
    while changed and v:
        changed = False
        rank_suffix = re.search(r"(?:top|상위|하위)\d*$", v, flags=re.IGNORECASE)
        if rank_suffix:
            v = v[:rank_suffix.start()].strip()
            changed = True
            continue
        for suffix in sorted(_COMMON_FILTER_VALUE_SUFFIXES, key=len, reverse=True):
            sx = _norm_col_name(suffix)
            if sx and v.endswith(sx):
                v = v[: -len(sx)].strip()
                command_removed = True
                changed = True
                break

    v = re.sub(r"[?？!！,.。]+$", "", v).strip()
    # "제품명 가 상세조회": only consume a particle when there is a value after it.
    if len(v) > 1 and _filter_value_start(raw) != raw:
        v = v[1:]
    if command_removed and v:
        # Prefer the literal source value when a name itself ends in a particle.
        literal_match = known_values is not None and _series_compact_for_filter(known_values).str.contains(
            re.escape(v), na=False, regex=True,
        ).any()
        if not literal_match:
            v = re.sub(r"(?:에서|은|는|이|가|을|를|에|의)$", "", v)
    return v


def _looks_like_numeric_condition_value(value: str) -> bool:
    """문자 필터가 숫자 비교 조건을 가로채지 않게 판정한다."""
    v = _compact(value)
    if any(w in v for w in ("음수", "마이너스")):
        return True
    if not re.search(r"\d", v):
        return False
    return any(w in v for w in ("이상", "이하", "초과", "미만", "크", "작", "많", "적", "보다", ">", "<", "="))


def _num_text_to_float(raw: str) -> tuple[float, str]:
    """
    숫자 조건의 기준값을 float로 변환한다.

    지원 예:
    - 0, 100, 1.5
    - 100만원 -> 1,000,000
    - 1억원   -> 100,000,000
    - 10만    -> 100,000

    수량/월수 단위(개, 정, 병, 건, 월, %)는 배율을 적용하지 않는다.
    """
    src = str(raw or "").strip()
    compact = src.replace(",", "")

    m = re.search(r"(-?\d+(?:\.\d+)?)", compact)
    if not m:
        return 0.0, "0"

    num_txt = m.group(1)
    try:
        value = float(num_txt)
    except Exception:
        value = 0.0

    tail = compact[m.end():]
    multiplier = 1.0

    # 금액성 단위만 배율 처리한다. '개월/월/건/개/%'는 값 그대로 둔다.
    if tail.startswith("억원") or tail.startswith("억"):
        multiplier = 100_000_000.0
    elif tail.startswith("천만원"):
        multiplier = 10_000_000.0
    elif tail.startswith("백만원"):
        multiplier = 1_000_000.0
    elif tail.startswith("십만원"):
        multiplier = 100_000.0
    elif tail.startswith("만원") or tail.startswith("만"):
        multiplier = 10_000.0
    elif tail.startswith("천원"):
        multiplier = 1_000.0

    threshold = value * multiplier

    unit_match = re.match(r"(억원|억|천만원|백만원|십만원|만원|만|천원|원|개|건|정|병|매|박스|box|BOX|월|개월|%|퍼센트)?", tail)
    unit = unit_match.group(1) if unit_match else ""
    label = f"{num_txt}{unit or ''}"
    return threshold, label


def _common_numeric_filter_op(text: str) -> tuple[str, float, str, str]:
    """
    공통 현재표 숫자 조건 해석.

    반환: (operator, threshold, operator_label, threshold_label)
    """
    compact = str(text or "").replace(" ", "")

    if any(w in compact for w in ("음수", "마이너스")):
        return "<", 0.0, "미만", "0"

    threshold, threshold_label = _num_text_to_float(compact)

    # >=, <= 같은 기호는 정규화 과정에서 사라지지 않게 원문 compact를 본다.
    if any(w in compact for w in ("이상", "크거나같", ">=")):
        return ">=", threshold, "이상", threshold_label

    if any(w in compact for w in ("초과", "보다큰", ">")):
        return ">", threshold, "초과", threshold_label

    if any(w in compact for w in ("이하", "작거나같", "<=")):
        return "<=", threshold, "이하", threshold_label

    if any(w in compact for w in ("미만", "보다작", "<")):
        return "<", threshold, "미만", threshold_label

    if any(w in compact for w in ("다르다", "다른", "!=", "<>")):
        return "!=", threshold, "다름", threshold_label

    if any(w in compact for w in ("같은", "같음", "동일", "인것", "인거", "=", "==")):
        return "==", threshold, "같음", threshold_label

    return "", threshold, "", threshold_label


def _find_common_numeric_filter(df: pd.DataFrame, query: str) -> tuple[str, str, float, str, str]:
    """
    '현재표 <숫자컬럼명> <숫자> 이상/이하/초과/미만' 형태를 찾아
    (컬럼, op, threshold, op_label, threshold_label)을 반환한다.
    """
    if not isinstance(df, pd.DataFrame) or df.empty:
        return "", "", 0.0, "", ""
    if not _has_common_filter_intent(query):
        return "", "", 0.0, "", ""

    q_norm = _norm_numeric_query(query)
    if not q_norm:
        return "", "", 0.0, "", ""

    candidates: list[tuple[int, str, str, int, str]] = []
    for col in [str(c) for c in df.columns]:
        if col in _COMMON_FILTER_SKIP_COLUMNS:
            continue

        for alias in _column_filter_aliases(col):
            pos = q_norm.find(alias)
            if pos < 0:
                continue
            tail = q_norm[pos + len(alias):]
            if tail.startswith("별"):
                continue
            op, threshold, op_label, threshold_label = _common_numeric_filter_op(tail)
            if not op:
                continue
            candidates.append((len(alias), col, alias, pos, tail))

    if not candidates:
        return "", "", 0.0, "", ""

    # 긴 컬럼명/alias 우선. 예: 1개월부족수량 > 부족수량 > 수량
    candidates.sort(key=lambda x: (x[0], -x[3]), reverse=True)

    for _, col, _alias, _pos, tail in candidates:
        op, threshold, op_label, threshold_label = _common_numeric_filter_op(tail)
        if op:
            return col, op, threshold, op_label, threshold_label

    return "", "", 0.0, "", ""


def _to_numeric_for_common_filter(sr: pd.Series) -> pd.Series:
    """현재표 숫자 조건 필터용 숫자 변환."""
    try:
        if pd.api.types.is_numeric_dtype(sr):
            return pd.to_numeric(sr, errors="coerce").fillna(0)
    except Exception:
        pass

    try:
        text = (
            sr.fillna("")
            .astype(str)
            .str.replace(",", "", regex=False)
            .str.replace("−", "-", regex=False)
            .str.replace("△", "-", regex=False)
            .str.replace("▲", "-", regex=False)
            .str.strip()
        )
        # 괄호 음수: (123) -> -123
        text = text.str.replace(r"^\(([-+]?[0-9.]+)\)$", r"-\1", regex=True)
        text = text.str.replace(r"[^0-9.\-+]", "", regex=True)
        return pd.to_numeric(text, errors="coerce").fillna(0)
    except Exception:
        return pd.Series([0.0] * len(sr), index=sr.index, dtype="float64")


def _apply_numeric_mask(nums: pd.Series, op: str, threshold: float) -> pd.Series:
    if op == ">=":
        return nums >= threshold
    if op == ">":
        return nums > threshold
    if op == "<=":
        return nums <= threshold
    if op == "<":
        return nums < threshold
    if op == "==":
        return nums == threshold
    if op == "!=":
        return nums != threshold
    return pd.Series([False] * len(nums), index=nums.index, dtype="bool")


def _fmt_threshold(value: float, label: str = "") -> str:
    label = str(label or "").strip()
    if label and label != "0":
        return label
    try:
        if abs(float(value) - int(float(value))) < 1e-9:
            return f"{int(float(value))}"
    except Exception:
        pass
    return f"{value:g}"


def _reorder_numeric_filter_columns(out: pd.DataFrame, filter_col: str) -> pd.DataFrame:
    if not isinstance(out, pd.DataFrame) or out.empty:
        return out
    front_candidates = [
        "제품코드", "제품명", "규격", "제조사코드", "제조사명",
        "제품그룹명", "제품구분명", "제품분류명",
        "거래처코드", "거래처명", "매입처코드", "매입처명",
        "재고기준", "재고년월", "재고위치", "재고위치명",
        filter_col,
    ]
    front: list[str] = []
    for c in front_candidates:
        if c in out.columns and c not in front:
            front.append(c)
    rest = [c for c in out.columns if c not in front]
    return out.loc[:, front + rest]


def _explicit_common_filter_conditions(df: pd.DataFrame, query: str) -> list[str]:
    """Identify separate labelled source columns before a single-column filter runs."""
    aliases: dict[str, str] = {}
    for col in [str(value) for value in df.columns]:
        if col in _COMMON_FILTER_SKIP_COLUMNS:
            continue
        for alias in _column_filter_aliases(col):
            aliases.setdefault(alias, col)
    if not aliases:
        return []

    pattern = re.compile(
        r"(?<![가-힣A-Za-z0-9_])(?:"
        + "|".join(re.escape(alias) for alias in sorted(aliases, key=len, reverse=True))
        + r")(?=\s|[:=]|$)"
    )
    matches = list(pattern.finditer(str(query or "")))
    conditions: list[str] = []
    seen_columns: set[str] = set()
    for index, match in enumerate(matches):
        col = aliases[match.group(0)]
        if col in seen_columns:
            continue
        tail_end = matches[index + 1].start() if index + 1 < len(matches) else len(query)
        value = _strip_common_filter_value(query[match.end():tail_end])
        if not value or value in {"집계", "요약", "분석", "현황", "조회", "기준"}:
            continue
        conditions.append(f"{match.group(0)} {value}")
        seen_columns.add(col)
    return conditions


def _find_common_column_filter(df: pd.DataFrame, query: str, *, literal=False) -> tuple[str, str]:
    """
    '현재표 <컬럼명> <값> 상세히 보여줘' 형태를 찾아
    (실제 컬럼명, 정규화된 필터값)을 반환한다.
    """
    if not isinstance(df, pd.DataFrame) or df.empty:
        return "", ""

    q_norm = _norm_col_name(query)
    if not q_norm:
        return "", ""
    if _find_common_top_numeric_column(df, query):
        return "", ""
    if "별" in q_norm and _find_common_group_column(df, query):
        # An explicit existing dimension owns the request. A shorter alias
        # such as 제품 must not consume 제품분류별 as a literal filter value.
        return "", ""
    if any(q_norm.endswith(_norm_col_name(word)) for word in ("요약", "분석", "집계", "현황")):
        return "", ""

    candidates: list[tuple[int, str, str, int]] = []
    for col in [str(c) for c in df.columns]:
        if col in _COMMON_FILTER_SKIP_COLUMNS:
            continue

        for alias in _column_filter_aliases(col):
            pos = q_norm.find(alias)
            if pos < 0:
                continue

            # '<컬럼명>별 요약/분석'은 필터가 아니라 그룹 집계다.
            tail = q_norm[pos + len(alias):]
            if tail.startswith("별"):
                continue

            candidates.append((len(alias), col, alias, pos))

    if not candidates:
        return "", ""

    # 긴 컬럼명/alias를 우선한다. 예: 제품구분명 > 제품명 > 제품
    candidates.sort(key=lambda x: (x[0], -x[3]), reverse=True)

    for _, col, alias, pos in candidates:
        tail = q_norm[pos + len(alias):]
        if tail.startswith("별") or tail.startswith("명별"):
            continue
        # Locate the normalized alias end in the original query so whitespace
        # between a column particle and its value survives value extraction.
        normalized_end = pos + len(alias)
        consumed = 0
        raw_end = 0
        for raw_end, character in enumerate(str(query or ""), start=1):
            consumed += len(_norm_col_name(character))
            if consumed >= normalized_end:
                break
        value = _strip_common_filter_value(
            str(query or "")[raw_end:], known_values=_first_series_for_column(df, col),
        )
        if not value:
            continue
        if re.fullmatch(r"(?:요약|분석|집계|현황)(?:해줘|해주세요|해)?", value):
            continue
        if _looks_like_numeric_condition_value(value):
            continue
        if re.fullmatch(
            r"(?:금액|수량|건수|행수|품목수|제품수|거래처수|매입처수|수)?"
            r"(?:top|상위|하위)\d*",
            value,
            re.IGNORECASE,
        ):
            continue
        if value in {"전체", "전부", "모두", "자료", "데이터"}:
            continue
        if literal and col.endswith(("명", "코드")):
            # Use the normalized match only for syntax; retain punctuation, case and separators.
            tail = _filter_value_start(str(query)[raw_end:], strip_particle=len(value) > 1)
            consumed = 0
            for end, char in enumerate(tail, start=1):
                consumed += len(_norm_col_name(char))
                if consumed >= len(value):
                    break
            if consumed and _norm_col_name(tail[:end]) == value:
                value = tail[:end] + re.match(r"[)\]},]*", tail[end:])[0]
        return col, value

    return "", ""


def _series_compact_for_filter(sr: pd.Series) -> pd.Series:
    try:
        return sr.fillna("").astype(str).map(_norm_col_name)
    except Exception:
        return pd.Series([""] * len(sr), index=sr.index, dtype="object")


def _display_filter_value(value: str) -> str:
    return str(value or "").strip() or "(빈값)"


def semantic_boolean_mask(series: pd.Series, expected: bool) -> pd.Series:
    """Normalize the boolean/status values used by current-table source contracts."""
    normalized = series.fillna("").astype(str).str.strip().str.upper()
    truthy = normalized.isin({"Y", "YES", "TRUE", "T", "1", "일치", "정상"})
    return truthy if expected else ~truthy


def _available_common_filter_columns(df: pd.DataFrame, limit: int = 40) -> list[str]:
    if not isinstance(df, pd.DataFrame) or df.empty:
        return []

    available: list[str] = []
    for col in [str(c) for c in df.columns]:
        if col in _COMMON_FILTER_SKIP_COLUMNS:
            continue
        if col not in available:
            available.append(col)
        if len(available) >= limit:
            break
    return available


def _extract_common_filter_candidate(query: str) -> str:
    if not _has_common_filter_intent(query):
        return ""

    body = _common_filter_body(query)
    if not body:
        return ""

    for suffix in sorted(_COMMON_FILTER_VALUE_SUFFIXES + _COMMON_FILTER_DETAIL_WORDS, key=len, reverse=True):
        sx = _norm_col_name(suffix)
        if sx and body.endswith(sx):
            body = body[: -len(sx)].strip()

    known_names = (
        "제조사명", "제조사",
        "제품그룹명", "제품그룹",
        "제품구분명", "제품구분",
        "제품분류명", "제품분류",
        "매입처명", "매입처",
        "거래처명", "거래처",
        "재고적용처명", "재고적용처",
        "재고위치명", "재고위치",
        "매출구분명", "매출구분",
        "제품코드", "품목코드", "제조사코드", "거래처코드",
        "제품명", "품목명", "상품명", "제품", "품목", "상품",
        "규격",
    )
    for name in known_names:
        n = _norm_col_name(name)
        if n and body.startswith(n):
            return name

    m = re.match(r"([가-힣A-Za-z0-9_]+)", body)
    return m.group(1) if m else ""


_UNLABELED_CURRENT_TABLE_AUTHORITIES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("product_name", ("제품명", "품목명", "상품명")),
    ("product_code", ("제품코드", "품목코드", "상품코드", "보험코드", "바코드")),
    ("manufacturer", ("제조사명", "제약사명", "제조처명", "메이커명", "제조사", "제약사")),
    ("vendor_name", ("거래처명", "매입처명", "발주처명", "실납처명", "매출처명", "판매처명")),
    ("vendor_code", ("거래처코드", "매입처코드", "발주처코드", "실납처코드", "매출처코드", "판매처코드")),
    ("cost_apply_name", ("단가적용처명", "단가적용거래처명")),
    ("cost_apply_code", ("단가적용처코드", "단가적용거래처", "단가적용코드")),
    ("stock_apply_name", ("재고적용처명", "재고적용거래처명")),
    ("stock_apply_code", ("재고적용처코드", "재고적용코드")),
)


def _approved_unlabeled_search_columns(df: pd.DataFrame) -> list[tuple[str, str, int]]:
    """Return only user-facing identity columns approved for unlabeled lookup."""
    columns: list[tuple[str, str, int]] = []
    actual = [str(col) for col in df.columns]
    for authority, aliases in _UNLABELED_CURRENT_TABLE_AUTHORITIES:
        alias_norms = [_norm_col_name(alias) for alias in aliases]
        for col in actual:
            norm = _norm_col_name(col)
            if norm in alias_norms:
                columns.append((authority, col, alias_norms.index(norm)))
    return columns


def _resolve_unlabeled_current_table_value(df: pd.DataFrame, query: str) -> dict[str, Any]:
    """Resolve one residual value against approved current-table identities only."""
    candidate = _extract_common_filter_candidate(query)
    value_norm = _norm_col_name(candidate)
    approved = _approved_unlabeled_search_columns(df)
    available = list(dict.fromkeys(col for _authority, col, _priority in approved))
    if not candidate or not value_norm or not approved:
        return {"status": "not_applicable", "columns": available}

    explicit_labels = {
        _norm_col_name(alias)
        for _authority, aliases in _UNLABELED_CURRENT_TABLE_AUTHORITIES
        for alias in aliases
    }
    if value_norm in explicit_labels:
        return {"status": "not_applicable", "columns": available}

    matches: list[tuple[str, str, int, int]] = []
    for authority, col, priority in approved:
        source = _first_series_for_column(df, col)
        values = _series_compact_for_filter(source)
        mask = (source.astype("string").str.strip().eq(candidate).fillna(False)
                if authority.endswith("_code") else values.str.contains(value_norm, na=False, regex=False))
        if not bool(mask.any()):
            continue
        exact_count = int(values.eq(value_norm).sum())
        matches.append((authority, col, exact_count, priority))

    if not matches:
        return {
            "status": "no_match",
            "value": candidate,
            "value_norm": value_norm,
            "columns": available,
        }

    authorities = {authority for authority, _col, _exact, _priority in matches}
    if len(authorities) != 1:
        return {
            "status": "ambiguous",
            "value": candidate,
            "value_norm": value_norm,
            "columns": list(dict.fromkeys(col for _authority, col, _exact, _priority in matches)),
        }

    # 동일 authority의 별칭 컬럼은 exact match 수와 정의 우선순위로 결정한다.
    matches.sort(key=lambda row: (row[2], -row[3]), reverse=True)
    authority, col, _exact_count, _priority = matches[0]
    return {
        "status": "resolved",
        "authority": authority,
        "column": col,
        "value": candidate,
        "value_norm": value_norm,
        "columns": available,
    }


def _add_seq_column(out: pd.DataFrame) -> pd.DataFrame:
    if not isinstance(out, pd.DataFrame):
        return out
    out = out.copy().reset_index(drop=True)
    if "순번" in out.columns:
        out = out.drop(columns=["순번"])
    out.insert(0, "순번", range(1, len(out) + 1))
    return out


def _is_verified_product_grain(df: pd.DataFrame, source_action: str) -> bool:
    """제품 원천이며 제품코드가 실제로 행마다 유일한 경우만 제품 grain으로 본다."""
    source = _compact(source_action)
    if not any(label in source for label in ("제품정보조회", "제품코드목록", "제품마스터")):
        return False
    product_col = next(
        (col for col in ("제품코드", "품목코드", "상품코드") if col in df.columns),
        "",
    )
    if not product_col or df.empty:
        return False
    values = df[product_col].fillna("").astype(str).str.strip()
    return bool(values.ne("").all() and values.nunique(dropna=False) == len(df))


def _hide_redundant_product_grain_row_count(
    out: pd.DataFrame,
    *,
    source_df: pd.DataFrame,
    source_action: str,
    distinct_label: str = "제품수",
) -> pd.DataFrame:
    """제품 grain에서만 중복 표시인 행수를 숨기고 검증용 행수는 attrs에 둔다."""
    if (
        isinstance(out, pd.DataFrame)
        and "행수" in out.columns
        and distinct_label in out.columns
        and _is_verified_product_grain(source_df, source_action)
    ):
        result = out.drop(columns=["행수"]).copy()
        result.attrs.update(getattr(out, "attrs", {}))
        result.attrs["source_row_count"] = int(len(source_df))
        result.attrs["row_count_hidden_reason"] = "verified_product_grain"
        return result
    return out


def _drop_current_followup_detail_attrs(out: pd.DataFrame) -> pd.DataFrame:
    if not isinstance(out, pd.DataFrame):
        return out
    for key in ("supplier_detail_key", "supplier_detail_rows", "excel_sheet_names"):
        try:
            out.attrs.pop(key, None)
        except Exception:
            pass
    return out


def _find_common_top_numeric_column(df: pd.DataFrame, query: str) -> str:
    if not isinstance(df, pd.DataFrame) or df.empty:
        return ""
    direction, _limit = parse_current_table_rank_request(query)
    if not direction:
        return ""

    body_norm = _norm_col_name(query)
    body_norm = re.sub(
        r"(top|high|low|상위|하위|최고|최저|1위|큰|작은|많은순|적은순|많은|적은|제일많은|제일적은|가장많은|가장적은)\d*",
        "",
        body_norm,
        flags=re.IGNORECASE,
    )
    body_norm = re.sub(r"\d+", "", body_norm)
    if not body_norm:
        return ""

    candidates: list[tuple[int, str]] = []
    for col in [str(c) for c in df.columns]:
        if col in _COMMON_FILTER_SKIP_COLUMNS:
            continue
        if re.search(r"(?:코드|명|이름|번호|아이디|id)$", _norm_col_name(col), flags=re.IGNORECASE):
            continue
        series = _first_series_for_column(df, col)
        try:
            if pd.api.types.is_numeric_dtype(series):
                has_numeric_value = bool(pd.to_numeric(series, errors="coerce").notna().any())
            else:
                normalized = (
                    series.fillna("").astype(str)
                    .str.replace(",", "", regex=False)
                    .str.replace("−", "-", regex=False)
                    .str.replace("△", "-", regex=False)
                    .str.replace("▲", "-", regex=False)
                    .str.strip()
                    .str.replace(r"^\(([-+]?[0-9.]+)\)$", r"-\1", regex=True)
                )
                nonempty = normalized.loc[normalized.ne("")]
                has_numeric_value = bool(
                    not nonempty.empty and pd.to_numeric(nonempty, errors="coerce").notna().all()
                )
        except Exception:
            has_numeric_value = False
        if not has_numeric_value:
            continue
        for alias in _column_filter_aliases(col):
            alias_norm = _norm_col_name(alias)
            if alias_norm and alias_norm in body_norm:
                candidates.append((len(alias_norm), col))
                break

    if not candidates:
        return ""
    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][1]


# ---------------------------------------------------------------------
# 현재표 공통 컬럼 집계
# ---------------------------------------------------------------------
_COMMON_GROUP_WORDS = ("별", "기준", "집계", "분석", "현황", "요약")
_COMMON_GROUP_SUM_INCLUDE = (
    "공급가액",
    "세액",
    "총매출액",
    "매출액",
    "금액",
    "수량",
    "집계건수",
    "출고건수",
    "예상매출",
    "잔여예상",
)
_COMMON_GROUP_SUM_EXCLUDE = (
    "진척률",
    "달성률",
    "증감률",
    "평균",
    "단가",
    "완료월수",
    "커버월수",
    "비율",
)
_COMMON_GROUP_IDENTIFIER_TOKENS = (
    "코드",
    "명",
    "번호",
    "id",
    "아이디",
    "일자",
    "날짜",
    "구분",
    "상태",
    "순번",
)

# 현재표 원본의 실제 컬럼명과 사용자-facing 차원명은 다를 수 있다.
# 코드/명 쌍은 코드까지 함께 집계 키로 사용해 같은 이름의 서로 다른 적용처를 합치지 않는다.
_COMMON_GROUP_DISPLAY_SPECS: dict[str, tuple[str, str]] = {
    "발주담당자명": ("발주담당자", ""),
    "재고적용처명": ("재고적용처", "재고적용처코드"),
}


def _normalize_common_group_query(query: str) -> str:
    t = _normalize_common_filter_query(query)
    return re.sub(r"\s+", "", t)


def _has_common_group_intent(query: str) -> bool:
    compact = _normalize_common_group_query(query)
    if not any(anchor in compact for anchor in ("현재표", "현재조회결과", "현재결과")):
        return False
    body = _common_filter_body(query)
    return any(w in body for w in ("별", "기준", "집계", "분석", "현황", "요약"))


def _group_aliases(col: str) -> list[str]:
    aliases = _column_filter_aliases(col)
    raw = str(col or "").strip()
    extra = {
        "제약사명": ("제약사", "제조사", "제조사명"),
        "제조사명": ("제조사", "제약사", "제약사명"),
        "추세판정": ("추세", "판정", "추세판정"),
        "분석자료원": ("자료원",),
        "기간구분": ("기간",),
    }.get(raw, ())
    for v in extra:
        n = _norm_col_name(v)
        if n and n not in aliases:
            aliases.append(n)
    return aliases


def _strip_group_words(value: str) -> str:
    out = _norm_col_name(value)
    for w in _COMMON_GROUP_WORDS:
        out = out.replace(_norm_col_name(w), "")
    return out


def _parse_named_group_clause(body, terms):
    """Match only a complete dimension clause, never a substring of a search value."""
    clause = re.fullmatch(r"(.+?)(집계|합계|조회)[?？]?", _normalize_common_group_query(body))
    if not clause or not terms:
        return ()
    labels = "|".join(map(re.escape, sorted(terms, key=len, reverse=True)))
    token = re.compile(rf"({labels})(별|기준)?")
    remaining, matches = clause[1], []
    while remaining:
        match = token.match(remaining)
        if not match:
            return ()
        matches.append((match[1], match[2]))
        remaining = remaining[match.end():]
    if clause[2] == "조회" and not all(marker for _, marker in matches):
        return ()
    if len(matches) > 1 and not all(marker for _, marker in matches[1:]):
        return ()
    return tuple(label for label, _ in matches)


def _find_common_group_column(df: pd.DataFrame, query: str, source_action: str = "") -> str:
    if not isinstance(df, pd.DataFrame) or df.empty or not _has_common_group_intent(query):
        return ""

    compact = _normalize_common_group_query(query)
    body = _common_filter_body(query)
    body_norm = _norm_col_name(body)
    body_stripped = _strip_group_words(body)
    explicit_product_dimension = re.search(
        r"(제품구분명|제품구분|제품분류명|제품분류|제품그룹명|제품그룹|제품명|품목명|상품명|제품|품목|상품)(?=별|기준|집계|분석|요약|$)",
        body_norm,
    )
    if explicit_product_dimension:
        dimension = explicit_product_dimension.group(1)
        product_source = any(
            token in re.sub(r"\s+", "", str(source_action or ""))
            for token in ("제품정보", "제품코드", "제품조회", "제품마스터", "품목조회")
        )
        if dimension.startswith("제품구분"):
            columns = ("제품구분명", "제품구분", "구분명") if product_source else ("제품구분명", "제품구분")
        elif dimension.startswith("제품분류"):
            columns = ("제품분류명", "제품분류")
        elif dimension.startswith("제품그룹"):
            columns = ("제품그룹명", "제품그룹")
        else:
            columns = ("제품명", "품목명", "상품명")
        return next((column for column in columns if column in df.columns), "")
    # A fully named single dimension outranks substring heuristics. Ambiguous
    # aliases and older ERP-specific requests keep their existing resolution.
    group_terms = {}
    for col in map(str, df.columns):
        if col not in _COMMON_FILTER_SKIP_COLUMNS:
            for term in {*_group_aliases(col), _compact(col)}:
                group_terms.setdefault(term, set()).add(col)
    parsed = _parse_named_group_clause(body, group_terms)
    if len(parsed) == 1 and len(group_terms[parsed[0]]) == 1:
        return next(iter(group_terms[parsed[0]]))
    candidates: list[tuple[int, int, int, str]] = []

    for col in [str(c) for c in df.columns]:
        if col in _COMMON_FILTER_SKIP_COLUMNS:
            continue
        aliases = _group_aliases(col)
        col_norm = _norm_col_name(col)
        if body_norm == col_norm or body_stripped == col_norm:
            candidates.append((2, 10_000, len(col_norm), col))
            continue
        for alias in aliases:
            if not alias:
                continue
            if alias in compact or alias in body_norm or alias == body_stripped:
                position = compact.find(alias) if alias in compact else 9999
                suffix = compact[position + len(alias):] if position >= 0 and position < 9999 else ""
                grouping_marker = int(suffix.startswith(("별", "기준")))
                candidates.append((grouping_marker, -position, len(alias), col))

    if not candidates:
        return ""
    candidates.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
    return candidates[0][3]


def _common_group_display_spec(df: pd.DataFrame, group_col: str) -> tuple[str, str]:
    """Return the user-facing label and optional code key for a known dimension."""
    label, code_col = _COMMON_GROUP_DISPLAY_SPECS.get(group_col, (group_col, ""))
    if code_col not in df.columns:
        code_col = ""
    return label, code_col


def _is_metric_column(col: str) -> bool:
    """Return whether a current-table column is a meaningful additive metric.

    Numeric coercion alone is insufficient: ERP identifier columns often contain
    numeric-looking codes.  A semantic identifier must never be summed, even
    when its name happens to include a metric phrase such as ``예상매출처``.
    """
    s = str(col or "").strip()
    if not s or s == "순번":
        return False
    normalized = _norm_col_name(s)
    if any(_norm_col_name(token) in normalized for token in _COMMON_GROUP_IDENTIFIER_TOKENS):
        return False
    if any(w in s for w in _COMMON_GROUP_SUM_EXCLUDE):
        return False
    return any(w in s for w in _COMMON_GROUP_SUM_INCLUDE)


def _is_same_grouping_dimension(left: str, right: str) -> bool:
    """Return whether two columns are aliases for the same grouping dimension."""
    left_norm = _norm_col_name(left)
    right_norm = _norm_col_name(right)
    if not left_norm or not right_norm:
        return False
    if left_norm == right_norm:
        return True
    left_aliases = {left_norm, *_group_aliases(left)}
    right_aliases = {right_norm, *_group_aliases(right)}
    return bool(left_aliases & right_aliases)


def _distinct_label_for_group(df: pd.DataFrame, *, group_col: str) -> tuple[str, str]:
    """Choose a non-grouping distinct dimension for a generic group summary."""
    for col, label in [
        ("제품코드", "제품수"),
        ("제약사명", "제약사수"),
        ("제조사명", "제조사수"),
        ("제품명", "제품수"),
        ("거래처명", "거래처수"),
        ("매입처명", "매입처수"),
    ]:
        if col in df.columns and not _is_same_grouping_dimension(group_col, col):
            return col, label
    return "", ""


def _common_group_ratio_label(*, distinct_label: str, is_distinct_basis: bool) -> str:
    """공통 그룹 집계의 분자/분모 의미가 드러나는 비율 컬럼명."""
    if not is_distinct_basis:
        return "행수 비율"

    basis_label = str(distinct_label or "고유값수").strip()
    if basis_label.endswith("수") and len(basis_label) > 1:
        basis_label = basis_label[:-1]
    return f"전체 {basis_label} 대비 포함 비율"


def _trend_sort_key(value: Any) -> int:
    order = {
        "증가": 1,
        "신규/증가": 2,
        "안정": 3,
        "감소": 4,
        "반품주의": 5,
        "자료부족": 6,
        "비교자료 부족": 6,
        "미분류": 6,
        "(미지정)": 6,
    }
    return order.get(str(value or "").strip(), 99)


def _build_common_group_summary(
    df: pd.DataFrame,
    group_col: str,
    *,
    group_code_col: str = "",
    include_numeric_sums: bool = True,
    source_action: str = "",
    exact_amount: str = "",
    dimensions: tuple[str, ...] = (),
    split: str = "",
    split_values: tuple[str, ...] = (),
) -> pd.DataFrame:
    work = df.copy()
    if _norm_col_name(group_col) in {"출고빈도", "출고빈도등급"}:
        grade_values = work[group_col].fillna("").astype(str).str.strip()
        work = work.loc[grade_values.isin(EXTENDED_FREQUENCY_PROJECTION_GRADES)].copy()
    work[group_col] = work[group_col].map(_clean_group_value)
    group_cols = [group_col]
    if group_code_col and group_code_col in work.columns:
        work[group_code_col] = work[group_code_col].map(_clean_group_value)
        group_cols.insert(0, group_code_col)
    if group_col == "추세판정":
        work[group_col] = work[group_col].replace({"(미지정)": "자료부족", "": "자료부족"})

    group_cols.extend(c for c in dimensions if c not in group_cols)
    g = work.groupby(group_cols, dropna=False, sort=True)
    if exact_amount:
        # Building from object rows avoids inference to float64 for nullable, large totals.
        groups = list(split_values) if split else [""]
        if split and not work[split].isin(groups).all():
            groups.append("미분류")
        columns = [*group_cols, *(label + suffix for label in groups for suffix in ("건수", "금액"))]
        records = []
        for keys, part in g:
            row = list(keys if isinstance(keys, tuple) else (keys,))
            for label in groups:
                selected = part
                if split:
                    mask = ~part[split].isin(split_values) if label == "미분류" else part[split].eq(label)
                    selected = part.loc[mask]
                nums = [int(v) for v in selected[exact_amount].dropna()]
                row.extend((len(selected), sum(nums) if nums else None if len(selected) else 0))
            records.append(row)
        from app.ui.current_table_followups.time_grouping import sort_time_groups
        return sort_time_groups(pd.DataFrame(records, columns=columns, dtype=object), group_col)
    out = g.size().reset_index(name="행수")

    distinct_col, distinct_label = _distinct_label_for_group(work, group_col=group_col)
    if distinct_col and distinct_col in work.columns:
        out[distinct_label] = g[distinct_col].nunique(dropna=True).values
        total_basis = max(int(work[distinct_col].nunique(dropna=True)), 1)
        ratio_basis = out[distinct_label]
        ratio_label = _common_group_ratio_label(
            distinct_label=distinct_label,
            is_distinct_basis=True,
        )
    else:
        total_basis = max(int(len(work)), 1)
        ratio_basis = out["행수"]
        ratio_label = _common_group_ratio_label(
            distinct_label=distinct_label,
            is_distinct_basis=False,
        )
    out[ratio_label] = pd.to_numeric(ratio_basis, errors="coerce").fillna(0) / total_basis * 100

    sum_cols: list[str] = []
    if include_numeric_sums:
        for col in [str(c) for c in work.columns]:
            if col in group_cols or col in out.columns or col in _COMMON_FILTER_SKIP_COLUMNS:
                continue
            if not _is_metric_column(col):
                continue
            nums = _to_numeric_for_common_filter(work[col])
            if nums.notna().sum() <= 0:
                continue
            work[f"__sum_{len(sum_cols)}"] = nums
            out[col] = g[f"__sum_{len(sum_cols)}"].sum().values
            sum_cols.append(col)

    progress_pairs = [
        ("당월 현재매출", "당월 예상매출", "당월 진척률"),
        ("평가월 매출", "평가월 예상매출", "평가월 진척률"),
        ("월시점 실제매출", "월시점 예상매출", "월시점 달성률"),
    ]
    for actual_col, expected_col, progress_col in (progress_pairs if include_numeric_sums else ()):
        if actual_col in work.columns and expected_col in work.columns:
            work["__actual_for_progress"] = _to_numeric_for_common_filter(work[actual_col])
            work["__expected_for_progress"] = _to_numeric_for_common_filter(work[expected_col])
            actual_sum = g["__actual_for_progress"].sum()
            expected_sum = g["__expected_for_progress"].sum()
            progress = actual_sum.divide(expected_sum.where(expected_sum != 0)).mul(100).fillna(0)
            out[progress_col] = progress.to_numpy()
            break

    front = ["순번", *group_cols, distinct_label, "행수", ratio_label]
    preferred = [
        "총매출공급가액",
        "총매출세액",
        "총매출액",
        "완료월총매출",
        "당월 현재매출",
        "평가월 매출",
        "당월 예상매출",
        "평가월 예상매출",
        "당월 잔여예상",
        "평가월 잔여예상",
        "당월 진척률",
        "평가월 진척률",
    ]
    if group_col in {"일자", "요일", "주", "월", "연도"}:
        from app.ui.current_table_followups.time_grouping import sort_time_groups
        out = sort_time_groups(out, group_col)
    elif group_col == "추세판정":
        out["_sort"] = out[group_col].map(_trend_sort_key)
        out = out.sort_values(["_sort", group_col], ascending=[True, True]).drop(columns=["_sort"])
    else:
        sort_columns = [distinct_label, "행수", *group_cols] if distinct_col else ["행수", *group_cols]
        sort_ascending = [False, False, *([True] * len(group_cols))] if distinct_col else [False, *([True] * len(group_cols))]
        out = out.sort_values(sort_columns, ascending=sort_ascending)
    out = _add_seq_column(out)
    order = [c for c in front if c in out.columns] + [c for c in preferred if c in out.columns and c not in front]
    rest = [c for c in out.columns if c not in order]
    out = out.loc[:, order + rest]
    return _hide_redundant_product_grain_row_count(
        out,
        source_df=df,
        source_action=source_action,
        distinct_label=distinct_label,
    )


def _select_common_group_top_metric(out: pd.DataFrame, query: str) -> tuple[str, str]:
    """차원별 TOP 정렬 기준을 선택한다."""
    if not isinstance(out, pd.DataFrame) or out.empty:
        return "", ""

    compact = _compact(query)

    # 질문에 실제 집계 컬럼명이 명시되면 고정 목록보다 먼저 사용한다.
    # 이 규칙은 재고금액/거래금액처럼 action마다 이름이 다른 지표도
    # DataFrame 계약 안에서 동일하게 처리한다.
    named_numeric_candidates: list[tuple[int, str]] = []
    for column in [str(c) for c in out.columns]:
        if column == "순번" or not _is_metric_column(column):
            continue
        column_norm = _compact(column)
        if column_norm and column_norm in compact:
            nums = _to_numeric_for_common_filter(out[column])
            if nums.notna().any():
                named_numeric_candidates.append((len(column_norm), column))
    if named_numeric_candidates:
        named_numeric_candidates.sort(reverse=True)
        selected = named_numeric_candidates[0][1]
        if "금액" in selected or "매출" in selected or "공급가액" in selected:
            return selected, "금액"
        if "수량" in selected:
            return selected, "수량"
        return selected, "지표"

    def _first_existing(names: tuple[str, ...]) -> str:
        for name in names:
            if name in out.columns:
                return name
        return ""

    amount_cols = (
        "합계금액",
        "수불금액",
        "공급가액",
        "총매출공급가액",
        "총매출액",
        "매출액",
        "부족예상금액",
        "배정부족예상금액",
    )
    default_qty_cols = (
        "합계수량",
        "수불수량",
        "총수량",
        "집계수량",
    )
    explicit_qty_cols = default_qty_cols + (
        "출고수량",
        "입고수량",
        "재고수량",
        "부족예상수량",
        "배정부족예상수량",
    )
    count_cols = ("건수", "행수", "거래처수", "제품수", "품목수", "고유값수")

    if any(w in compact for w in ("건수", "행수")):
        col = _first_existing(count_cols)
        if col:
            return col, "건수"

    def _metric_label(col_name: str) -> str:
        if col_name in count_cols:
            return "건수"
        if col_name in amount_cols:
            return "금액"
        return "수량"

    # 정확한 지표명은 일반 단어("수량")보다 먼저 본다.
    explicit_metric_cols = tuple(
        sorted(
            set(amount_cols + explicit_qty_cols + count_cols),
            key=lambda name: len(_compact(name)),
            reverse=True,
        )
    )
    for col_name in explicit_metric_cols:
        if col_name in out.columns and _compact(col_name) in compact:
            return col_name, _metric_label(col_name)

    short_metric_aliases = (
        ("출고수량", ("출고",)),
        ("입고수량", ("입고",)),
        ("재고수량", ("재고",)),
        ("수불수량", ("수불",)),
        ("부족예상수량", ("부족수량",)),
        ("배정부족예상수량", ("배정부족수량",)),
    )
    for col_name, aliases in short_metric_aliases:
        if col_name in out.columns and any(alias in compact for alias in aliases):
            return col_name, "수량"

    if any(w in compact for w in ("수량",)):
        col = _first_existing(default_qty_cols)
        if col:
            return col, "수량"
        col = _first_existing(count_cols)
        if col:
            return col, "건수"

    if any(w in compact for w in ("금액", "매출", "공급가액", "합계")):
        col = _first_existing(amount_cols)
        if col:
            return col, "금액"

    col = _first_existing(amount_cols)
    if col:
        return col, "금액"
    col = _first_existing(default_qty_cols)
    if col:
        return col, "수량"
    col = _first_existing(count_cols)
    if col:
        return col, "건수"
    return "", ""


def _common_rank_limit(query: str, top_n: int) -> tuple[bool, int]:
    direction, limit = parse_current_table_rank_request(query, default_limit=top_n)
    return bool(direction), limit


def _text_predicate(series, value, *, code=False, quoted=False):
    from app.services.erp_table_query_service import split_filter_values

    values = [value] if quoted else split_filter_values(value, codes=code)
    strings = series.astype("string").str.strip()
    if code:
        return strings.isin(values)
    return strings.str.contains("|".join(map(re.escape, values)), case=False, na=False)


def _apply_role_predicates(df, body, roles, aliases):
    """Consume explicit predicates, leaving group/rank tokens for the same source."""
    from datetime import datetime
    from decimal import Decimal
    from app.ui.current_table_followups.time_grouping import derive_current_table_time_grouping

    work = df
    codes = set(roles.get("codes", ())).intersection(df.columns)
    fields = {**aliases, **{_compact(c): c for c in codes}}
    fields.update({k: v for k, v in roles.get("code_aliases", {}).items() if v in codes})
    fields.update({c: c for c in fields.values()})
    fields = {_compact(k): v for k, v in fields.items()}
    labels = "|".join(r"\s*".join(map(re.escape, k)) for k in sorted(fields, key=len, reverse=True))
    filtered = False

    def text_value(m):
        nonlocal work, filtered
        col, raw = fields[_compact(m[1])], m[3]
        quoted = raw.startswith(("'", '"'))
        value = raw[1:-1] if quoted else raw
        if not quoted and not m[2].strip() and value.endswith("만") and len(value) > 1:
            if not _series_compact_for_filter(work[col]).str.contains(_norm_col_name(value), regex=False).any():
                value = value[:-1]
        if not value or (not quoted and value.upper() in
                {"별","조회","조히","검색","집계","합계","순위","목록","상세","TOP","LOW","금액","상위","하위"}):
            raise ValueError("검색할 컬럼과 값을 함께 입력해 주세요.")
        exact = col in codes or col == roles.get("split") or (m[2].strip() and not col.endswith("명"))
        mask = _text_predicate(work[col], value, code=exact, quoted=quoted)
        work = work.loc[mask]
        filtered = True
        return " "

    # Quoted values may contain spaces; ordinary name and exact code predicates
    # consume one value, not the following predicate or group.
    # Consume a complete grouped label first: a shorter alias (거래처) must
    # not take the rest of 거래처 담당자명별 as a literal search value.
    if fields:
        body = re.sub(rf"(?<!\S)(?:(?:{labels})\s*(?:별|기준)(?=\s|$)|"
                      rf"({labels})(\s*[:=]\s*|\s+)('[^']+'|\"[^\"]+\"|[^\s,]+(?:(?:\s*,\s*|\s+\+\s+)[^\s,]+)*))",
                      lambda m: text_value(m) if m[1] else m[0], body)
    for term, predicates in roles.get("literal_codes", {}).items():
        body, count = re.subn(r"(?<!\S)" + re.escape(term) + r"(?:만)?(?=\s|$)", " ", body)
        if count:
            for column, value in predicates.items():
                if column not in work:
                    raise ValueError("원본 업무코드 컬럼을 확인할 수 없습니다.")
                work = work.loc[work[column].astype("string").str.strip().eq(value)]
            filtered = True
    ops = {"이상": ">=", "이하": "<=", "초과": ">", "미만": "<", "동일": "=="}
    operator = "|".join(ops)
    metric, day = roles["amount"], roles["date"]
    unit_scale = {"": 1, "원": 1, "천원": 1000, "만": 10000, "만원": 10000,
                  "십만원": 100000, "백만원": 1000000, "천만원": 10000000, "억": 100000000, "억원": 100000000}
    if "numeric_units" in roles:
        unit_scale = dict.fromkeys(("", *roles["numeric_units"]), 1)
    number = r"-?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?"
    unit = "|".join(sorted(unit_scale, key=len, reverse=True))
    money = rf"{number}\s*(?:{unit})"
    day_token = r"(?:[0-9]{8}|[0-9]{4}-[0-9]{2}-[0-9]{2})"

    def threshold(s):
        m = re.fullmatch(rf"({number})\s*({unit})", s.strip())
        digits = m[1].replace(",", "")
        if len(digits) > 20:
            raise ValueError("금액 조건의 자릿수를 확인해 주세요.")
        return Decimal(digits) * unit_scale[m[2]]

    def apply_bounds(m, *, is_date):
        nonlocal work, filtered
        def bound(raw):
            if is_date:
                return datetime.strptime(raw.replace("-", ""), "%Y%m%d").strftime("%Y%m%d")
            return threshold(raw)
        low = bound(m["low"])
        values = derive_current_table_time_grouping(work[day], "ymd") if is_date else work[metric]
        valid = values.ne("") if is_date else values.notna()
        if m["high"]:
            high = bound(m["high"])
            if low > high:
                raise ValueError("범위 시작값이 종료값보다 큽니다.")
            mask = values.between(low, high)
        else:
            mask = _apply_numeric_mask(values, ops.get(m["op"], "=="), low)
        work = work.loc[valid & mask]
        filtered = True
        return " "

    bounds = [(re.escape(metric), money, False)]
    if day:
        bounds.append(("(?:"+"|".join(map(re.escape, (day, "일자", "날짜", "기준일")))+")", day_token, True))
    for label, token, is_date in bounds:
        # A money value requires an operator or range; dates also support equality.
        end = "?" if is_date else ""
        pattern = (rf"{label}\s*(?P<low>{token})\s*(?:\s*(?:~|부터)\s*(?P<high>{token})(?:까지)?"
                   rf"|\s*(?P<op>{operator})){end}(?=\s|$)")
        body = re.sub(pattern, lambda m: apply_bounds(m, is_date=is_date), body)

    split = roles.get("split")
    for value in roles.get("split_values", ()):
        # Leave a scoped ranking metric (e.g. 출금 금액 TOP) for metric resolution.
        pat = rf"(?<!\S){re.escape(value)}(?:만|인\s*자료)?(?!\s*{re.escape(metric)})(?=\s|$)"
        body, count = re.subn(pat, " ", body)
        if count:
            work = work.loc[work[split].eq(value)]
            filtered = True
    if filtered:
        body = re.sub(r"(?<!\S)(?:및|그리고)(?!\S)", " ", body)
    return work, body, filtered


def _exact_role_result(df, query, top_n, roles, *, statistics=None, separate_directions=False):
    """Resolve only fully understood operations on a verified additive source."""
    from decimal import Decimal
    from numbers import Integral
    from app.ui.current_table_followups.time_grouping import derive_current_table_time_grouping

    metric, date = roles["amount"], roles["date"]
    dims = [c for c in roles["dimensions"] if c in df.columns]
    split, split_values = roles.get("split", ""), tuple(roles.get("split_values", ()))
    if not {metric, date}.issubset(df.columns) or (split and split not in dims):
        raise ValueError("기준일·금액·구분 역할을 확인할 수 없습니다.")
    if not all(isinstance(v, (Integral, Decimal)) and not isinstance(v, bool)
               and (not isinstance(v, Decimal) or v.is_finite()) and v == int(v)
               for v in df[metric].dropna()):
        raise ValueError("원본 금액의 정수 정밀도를 확인할 수 없습니다.")

    body = re.sub(r"^(현재\s*표|현재\s*조회\s*결과|현재\s*결과)", "", _normalize_common_filter_query(query)).strip()
    body = re.sub(r"^에서\s*", "", body)
    for alias in roles.get("metric_aliases", ()):
        body = re.sub(re.escape(alias), metric, body)
    for target, count_col in roles.get("related_counts", {}).items():
        if re.fullmatch(r"(?:전체\s*|고유\s*)?(?:연결|관련)\s*"+re.escape(target)+r"\s*건수(?:\s*(?:집계|합계))?[?]?", body):
            keys = list(roles["relation_keys"])
            data = df.loc[df[count_col].notna() & df[count_col].gt(0), [*keys, count_col]]
            unique = data.drop_duplicates()
            if unique.duplicated(keys).any():
                raise ValueError("같은 연결키의 관련 건수가 일치하지 않습니다.")
            label = "고유 "+count_col
            out = pd.DataFrame([{label:sum(map(int,unique[count_col]))}], dtype=object)
            if statistics is not None:
                statistics["before_rank"] = 1
            return out, {"date":"","category":"","vendor":"","amount":label}, [label]
    if re.search(r"현재\s*표", body):
        raise ValueError("두 현재표 질문은 각각 입력해 주세요. 두 기준을 함께 보려면 '현재표 월별 거래처별 집계'처럼 입력하세요.")
    work = df
    row_filter = roles.get("row_filter")
    if row_filter:
        column, values = row_filter
        if column not in df or not values:
            raise ValueError("원본 상세행 범위를 확인할 수 없습니다.")
        work = df.loc[df[column].isin(values)]
    aliases = {alias: col for col in dims for alias in _group_aliases(col)}
    aliases.update({_compact(alias): col for alias, col in roles.get("aliases", {}).items() if col in dims})
    aliases.update({_compact(c): c for c in dims})
    if roles.get("category") in dims:
        aliases["업무구분"] = roles["category"]
    if split:
        aliases[_compact(split).removesuffix("구분")] = split
    time_terms = {"일자": ("day","일자"), "날짜": ("day","일자"), "일": ("day","일자"),
                  "월": ("month","월"), "요일": ("weekday","요일"), "연도": ("year","연도"),
                  "년도": ("year","연도"), "년": ("year","연도")}
    time_terms[_compact(date)] = ("day", "일자")
    group_terms = set(time_terms) | set(aliases)
    named_groups = _parse_named_group_clause(body, group_terms)
    if named_groups:
        body, filtered = "", False
    else:
        work, body, filtered = _apply_role_predicates(work, body, roles, aliases)
    metric_re = re.escape(metric)
    selected_metric = ""
    if split:
        metric_names = "|".join(map(re.escape, split_values))
        pattern = rf"(?<![가-힣])({metric_names})\s*{metric_re}"
        requested = set(re.findall(pattern, body))
        if len(requested) > 1:
            raise ValueError("입금금액 또는 출금금액 중 한 가지 기준을 지정해 주세요.")
        if requested:
            selected_metric = requested.pop()
            work = work.loc[work[split].eq(selected_metric)]
            body = re.sub(pattern, metric, body)
    direction, limit = parse_current_table_rank_request(body, default_limit=top_n)
    if not direction and "순위" in body:
        direction, limit = "desc", top_n
    body = re.sub(r"(?:TOP|LOW|상위|하위)\s*\d{0,3}(?:건|개)?(?!\d)", " ", body, flags=re.I)
    compact = _compact(body)
    group_pattern = re.compile("(" + "|".join(map(re.escape, sorted(
        group_terms, key=len, reverse=True))) + ")(?:별|기준)")
    group_keys = []
    for token in named_groups or tuple(m[1] for m in group_pattern.finditer(compact)):
        if token in time_terms:
            period, col = time_terms[token]
            dimension = roles.get("time_dimensions", {}).get(period)
            if dimension and dimension in dims:
                col = dimension
            else:
                work = work.assign(**{col: derive_current_table_time_grouping(work[date], period)})
        else:
            col = aliases[token]
        if col == roles.get("vendor") and "거래처코드" in work:
            group_keys.append("거래처코드")
        staff_code = roles.get("staff_keys", {roles.get("staff"): "거래처 담당자코드"}).get(col)
        if staff_code and staff_code in work:
            codes = work[staff_code].astype("string").str.strip().fillna("")
            names = work[col].astype("string").str.strip().replace("", pd.NA)
            work = work.assign(**{staff_code: codes, col: names.fillna("명칭 미확인").where(codes.ne(""), "미등록")})
            group_keys.append(staff_code)
        group_keys.append(col)
    compact = group_pattern.sub("", compact)
    aggregate = bool(group_keys or (selected_metric and not direction) or any(w in compact for w in ("합계","집계","건수","행수","총액","요약")))
    if filtered:
        compact = re.sub(r"(?:조회|검색|조히)$", "", compact)
    detail = any(w in compact for w in ("목록","상세","내역","보여","필터"))
    remaining = re.sub(r"보여주세요|보여줘|해주세요|해줘|합계|집계|건수|행수|총액|요약|목록|상세|내역|전체|필터|금액|순위|그리고|[?,·]", "", compact)
    remaining = remaining.replace(_compact(metric), "")
    for term, column in roles.get("distinct_terms", {}).items():
        if term in remaining:
            raise ValueError(f"이 표의 집계 기준은 {term}이 아닙니다. '현재표 {column}별 집계'로 확인해 주세요.")
    if remaining or not (aggregate or direction or filtered or detail):
        raise ValueError("지원하는 기준(기간·거래처·업무구분), 금액 또는 필터 조건을 확인해 주세요.")
    if not aggregate:
        out = work
        if statistics is not None:
            statistics["before_rank"] = len(work)
        if direction:
            out = out.dropna(subset=[metric]).sort_values(metric, ascending=direction=="asc", kind="stable").head(limit)
        return out, dict(roles), [metric]
    keys = list(dict.fromkeys(group_keys))
    if not keys:
        work = work.assign(전체="전체")
        keys = ["전체"]
    use_split = bool(split and not selected_metric and split not in keys and
                     (separate_directions or (not direction and
                      any(c in {"일자", "월", roles.get("vendor"), roles.get("staff")} for c in keys))))
    out = _build_common_group_summary(work, keys[0], dimensions=tuple(keys[1:]),
                                      exact_amount=metric, split=split if use_split else "", split_values=split_values)
    for staff_code in roles.get("staff_keys", {}).values():
        if staff_code in out:
            out[staff_code] = out[staff_code].replace("(미지정)", "")
    if selected_metric:
        out = out.rename(columns={c: selected_metric + c for c in ("건수", "금액")})
    amounts = [c for c in out if c.endswith("금액")]
    if "일자" in keys and "요일" not in keys:
        out.insert(out.columns.get_loc("일자")+1, "요일", derive_current_table_time_grouping(out["일자"], "weekday"))
    if direction and not out.empty:
        if statistics is not None:
            statistics["before_rank"] = len(out)
        rank = out[amounts[0]].tolist()
        if "건수" in compact or "행수" in compact:
            if metric in compact:
                raise ValueError("금액 또는 건수 중 순위 기준 하나를 지정해 주세요.")
            rank = [sum(row) for row in out[[c for c in out if c.endswith("건수")]].itertuples(index=False, name=None)]
        out = out.assign(_rank=pd.Series(rank, index=out.index, dtype=object)).dropna(subset=["_rank"])
        out = out.sort_values("_rank", ascending=direction=="asc", kind="stable").head(limit).drop(columns="_rank")
    if statistics is not None:
        statistics.setdefault("before_rank", len(out))
    result_roles = dict(date=next((c for c in keys if c in ("일자","월","연도","요일")), ""),
                        category=keys[-1], vendor=roles.get("vendor",""), amount=amounts[0], amounts=amounts)
    return out, result_roles, amounts


def handle_common_column_group_followup(
    *,
    df: pd.DataFrame,
    query: str,
    top_n: int,
    table_key: str,
    source_action: str,
    helpers: dict[str, Callable[..., Any]],
    log: Any,
) -> bool:
    if not isinstance(df, pd.DataFrame) or df.empty:
        return False

    t = str(query or "").strip()
    if helpers.get("_exact_roles"):
        out, roles, amounts = _exact_role_result(df, t, top_n, helpers["_exact_roles"])
        source = helpers.get("_source_display", {})
        amounts = list(dict.fromkeys([*amounts, *(c for c in source.get("exact_columns", ()) if c in out)]))
        display = {k: [c for c in source.get(k, ()) if c in out]
                   for k in ("date_columns", "integer_columns", "pinned_columns")}
        display["integer_columns"].extend(c for c in out if c.endswith("건수") and c not in df)
        if "일자" in out and "일자" not in display["date_columns"]:
            display["date_columns"].append("일자")
        return bool(helpers["push_table"](title=t, action=source_action, df=out,
                    query_summary=t, source_query=t, source_rows=len(df), source_table_key=table_key,
                    extra_meta={**display, "analysis_roles": roles, "exact_columns": amounts,
                                **({"source_room_id": source["source_room_id"]} if source.get("source_room_id") else {}),
                                "query_scope": helpers["_query_scope"], "source_call_count": 0}))
    group_col = str(helpers.get("_requested_group_column") or "") or _find_common_group_column(df, t, source_action)
    if group_col and group_col not in df.columns:
        return False
    if not group_col:
        return False

    push_table = helpers.get("push_table")
    if not callable(push_table):
        return False

    count_only = bool(helpers.get("_common_group_count_only"))
    if count_only:
        compact = _compact(t)
        for column in [str(c) for c in df.columns]:
            if column == group_col or not _is_metric_column(column):
                continue
            if _norm_col_name(column) not in compact:
                continue
            if _to_numeric_for_common_filter(df[column]).notna().any():
                # The source does not define a default aggregation for price
                # columns.  An explicit price metric must stay fail-closed.
                return False

    group_label, group_code_col = _common_group_display_spec(df, group_col)
    out = _build_common_group_summary(
        df,
        group_col,
        group_code_col=group_code_col,
        include_numeric_sums=not count_only,
        source_action=source_action,
    )
    if group_label != group_col and group_col in out.columns:
        out = out.rename(columns={group_col: group_label})
    rank_direction, rank_limit = parse_current_table_rank_request(t, default_limit=top_n)
    has_top = bool(rank_direction)
    metric_col = ""
    metric_label = ""
    if has_top and rank_limit:
        metric_col, metric_label = _select_common_group_top_metric(out, t)
        if metric_col and metric_col in out.columns:
            nums = _to_numeric_for_common_filter(out[metric_col])
            out = out.assign(__sort_metric=nums)
            out = out.sort_values(
                ["__sort_metric", group_label],
                ascending=[rank_direction == "asc", True],
                kind="mergesort",
            ).drop(columns=["__sort_metric"])
        out = out.head(rank_limit).copy()
        out = _add_seq_column(out)
    out = _drop_current_followup_detail_attrs(out)

    rank_label = "LOW" if rank_direction == "asc" else "TOP"
    title = f"현재표 {group_label}별 {rank_label} {rank_limit}" if has_top and rank_limit else f"현재표 {group_label}별 집계"
    try:
        log.info(
            "[chat.followup.generic_group] query=%r source_action=%r group_column=%r metric_column=%r source_rows=%s result_rows=%s table_key=%s",
            t,
            source_action,
            group_col,
            metric_col,
            len(df),
            len(out),
            table_key,
        )
    except Exception:
        pass

    return bool(push_table(
        title=title,
        action=title,
        df=out,
        query_summary=(
            f"현재표 / {group_label}별 {rank_label} {rank_limit} · 기준: {metric_col or metric_label or '건수'} / 전체 {len(df):,}건 기준"
            if has_top and rank_limit
            else f"현재표 / {group_label}별 집계 / 전체 {len(df):,}건 기준"
        ),
        source_query=t,
        source_table_key=table_key,
        source_rows=len(df),
        display_limit=rank_limit if has_top else None,
        extra_meta={
            "group_column": group_col,
            "group_display_label": group_label,
            "group_top_metric": metric_col,
            "source_row_count": int(len(df)),
        },
    ))


def handle_common_column_filter_followup(
    *,
    df: pd.DataFrame,
    query: str,
    top_n: int,
    table_key: str,
    source_action: str,
    helpers: dict[str, Callable[..., Any]],
    log: Any,
) -> bool:
    """
    현재표 공통 컬럼 필터.

    지원 예:
    - 현재표 제조사명 한미약품 상세히 보여줘
    - 현재표 제품구분명 전문 목록
    - 현재표 예상등급 상승예상 상세히 보여줘
    - 현재표 추세판정 감소 조회
    - 현재표 현재재고수량 0 이하 보여줘
    - 현재표 1개월부족수량 100 이상 보여줘
    - 현재표 총매출액 100만원 초과 보여줘

    주의:
    - LLM이 표를 직접 필터링하지 않는다.
    - 컬럼/값/숫자조건 의도만 규칙으로 해석하고, 실제 필터는 pandas로 수행한다.
    """
    if not isinstance(df, pd.DataFrame) or df.empty:
        return False

    t = str(query or "").strip()

    push_table = helpers.get("push_table")
    push_notice = helpers.get("push_notice")
    if not callable(push_table):
        return False

    conditions = _explicit_common_filter_conditions(df, t)
    if len(conditions) > 1 and callable(push_notice):
        return bool(push_notice(
            title="현재표 조회조건 확인",
            action="현재표 조회조건 확인",
            message=(
                f"현재표에서 {', '.join(conditions)} 조건을 함께 적용하는 조회는 지원하지 않습니다. "
                "일부 조건만 적용한 조회는 실행하지 않았습니다. 조건을 하나씩 지정해 주세요."
            ),
            query_summary=f"현재표 / 복합 조건 미지원 / 원본 {len(df):,}건 유지",
            source_query=t,
            extra_meta={"result_status": "input_required", "execution_status": "input_required",
                        "source_call_count": 0, "unsupported_conditions": conditions},
        ))

    # 0) 조건 없는 숫자 순위: 현재표 배정부족예상금액 TOP 20 / low 10
    rank_direction, rank_limit = parse_current_table_rank_request(t, default_limit=top_n)
    if rank_direction:
        try:
            if _find_common_group_column(df, t):
                return False
        except Exception:
            pass

    top_col = _find_common_top_numeric_column(df, t)
    if top_col and top_col in df.columns and rank_limit:
        try:
            nums = _to_numeric_for_common_filter(_first_series_for_column(df, top_col))
            out = df.copy()
            out[top_col] = nums.values
            out = out.sort_values(
                top_col,
                ascending=rank_direction == "asc",
                kind="mergesort",
            ).head(int(rank_limit)).copy()
            out = _reorder_numeric_filter_columns(out, top_col)
            out = _add_seq_column(out)
            out = _drop_current_followup_detail_attrs(out)
        except Exception:
            try:
                log.exception("[chat.followup_table] common numeric top failed col=%r top_n=%r", top_col, top_n)
            except Exception:
                pass
            return False

        rank_label = "LOW" if rank_direction == "asc" else "TOP"
        title = f"현재표 {top_col} {rank_label} {rank_limit}"
        try:
            log.info(
                "[chat.followup.generic_top] query=%r source_action=%r top_column=%r source_rows=%s rows=%s table_key=%s",
                t,
                source_action,
                top_col,
                len(df),
                len(out),
                table_key,
            )
        except Exception:
            pass

        return bool(push_table(
            title=title,
            action=title,
            df=out,
            query_summary=f"현재표 / {top_col} {rank_label} {rank_limit} / 전체 {len(df):,}건 기준",
            source_query=t,
            source_table_key=table_key,
            source_rows=len(df),
            display_limit=rank_limit,
            extra_meta={
                "top_column": top_col,
                "top_n": int(rank_limit),
                "rank_direction": rank_direction,
                "source_row_count": int(len(df)),
            },
        ))

    # 1) 숫자 조건 필터: 현재표 현재재고수량 0 이하 보여줘
    num_col, op, threshold, op_label, threshold_label = _find_common_numeric_filter(df, t)
    if num_col and num_col in df.columns and op:
        try:
            nums = _to_numeric_for_common_filter(_first_series_for_column(df, num_col))
            mask = _apply_numeric_mask(nums, op, threshold)
            filtered = df.loc[mask].copy()
            if not filtered.empty:
                filtered[num_col] = nums.loc[filtered.index].values
        except Exception:
            try:
                log.exception(
                    "[chat.followup_table] common numeric filter failed col=%r op=%r threshold=%r",
                    num_col,
                    op,
                    threshold,
                )
            except Exception:
                pass
            return False

        threshold_text = _fmt_threshold(threshold, threshold_label)
        filtered_rows = int(len(filtered))

        if filtered_rows <= 0:
            if not callable(push_notice):
                return False
            return bool(push_notice(
                title=f"현재표 {num_col} {threshold_text} {op_label} 자료 없음",
                action=f"현재표 {num_col} {threshold_text} {op_label} 자료 없음",
                message=f"현재표에서 {num_col} 컬럼이 {threshold_text} {op_label}인 자료가 없습니다.",
                query_summary=f"현재표 / {num_col} {threshold_text} {op_label} / 전체 {len(df):,}건 중 0건",
                source_query=t,
            ))

        rank_direction, rank_limit = parse_current_table_rank_request(t, default_limit=top_n)
        explicit_limit = _explicit_current_table_row_limit(t)
        result_limit = rank_limit if rank_direction else explicit_limit
        out = filtered.copy()
        if result_limit:
            try:
                if rank_direction:
                    out = out.sort_values(
                        num_col,
                        ascending=rank_direction == "asc",
                        kind="mergesort",
                    )
                out = out.head(int(result_limit)).copy()
            except Exception:
                out = out.head(int(result_limit)).copy()
        out = _reorder_numeric_filter_columns(out, num_col)
        out = _add_seq_column(out)
        out = _drop_current_followup_detail_attrs(out)

        title = (
            f"현재표 {num_col} {threshold_text} {op_label} {result_limit}개"
            if result_limit
            else f"현재표 {num_col} {threshold_text} {op_label} 목록"
        )

        try:
            log.info(
                "[chat.followup.generic_filter] query=%r source_action=%r filter_column=%r operator=%s filter_value=%s source_rows=%s result_rows=%s table_key=%s",
                t,
                source_action,
                num_col,
                op,
                threshold_label,
                len(df),
                filtered_rows,
                table_key,
            )
            log.info(
                "[chat.followup_table] common numeric filter built source_action=%r col=%r op=%s threshold=%s source_rows=%s filtered_rows=%s rows=%s table_key=%s",
                source_action,
                num_col,
                op,
                threshold,
                len(df),
                filtered_rows,
                len(out),
                table_key,
            )
        except Exception:
            pass

        return bool(push_table(
            title=title,
            action=title,
            df=out,
            query_summary=f"현재표 / {num_col} {threshold_text} {op_label} / 전체 {len(df):,}건 중 {filtered_rows:,}건 기준",
            source_query=t,
            source_table_key=table_key,
            source_rows=len(df),
            display_limit=result_limit or None,
            extra_meta={
                "filter_column": num_col,
                "filter_operator": op,
                "filter_value": threshold_label,
                "source_row_count": int(len(df)),
                "result_limit": int(result_limit or 0),
                "rank_direction": rank_direction,
            },
        ))

    # 2) 문자/코드값 포함 필터: 현재표 제조사명 한미 상세히 보여줘
    col, value_norm = _find_common_column_filter(df, t, literal=True)
    code = col.endswith("코드")
    if not col or col not in df.columns or not value_norm:
        if callable(push_notice) and _has_common_filter_intent(t):
            candidate = _extract_common_filter_candidate(t)
            if candidate:
                unlabeled = _resolve_unlabeled_current_table_value(df, t)
                if unlabeled.get("status") == "resolved":
                    col = str(unlabeled.get("column") or "")
                    value_norm = str(unlabeled.get("value_norm") or "")
                    code = unlabeled["authority"].endswith("_code")
                    if code:
                        value_norm = unlabeled["value"]
                elif unlabeled.get("status") == "ambiguous":
                    columns = [str(v) for v in unlabeled.get("columns") or []]
                    return bool(push_notice(
                        title=f"현재표 '{candidate}' 검색 조건 확인",
                        action=f"현재표 '{candidate}' 검색 조건 확인",
                        message=(
                            f"'{candidate}'이(가) 여러 검색 의미에서 확인됩니다: {', '.join(columns)}.\n"
                            "제품명·제조사명·거래처명처럼 검색할 컬럼을 함께 입력해 주세요."
                        ),
                        query_summary=f"현재표 / 비라벨 값 {candidate} / 후보 확인",
                        source_query=t,
                        extra_meta={
                            "result_status": "candidate_required",
                            "execution_status": "candidate_required",
                            "candidate_columns": columns,
                            "unlabeled_value": candidate,
                        },
                    ))
                elif unlabeled.get("status") == "no_match":
                    columns = [str(v) for v in unlabeled.get("columns") or []]
                    return bool(push_notice(
                        title=f"현재표 '{candidate}' 검색 결과 없음",
                        action=f"현재표 '{candidate}' 검색 결과 없음",
                        message=(
                            f"현재표의 승인된 검색 컬럼에서 '{candidate}'을(를) 찾지 못했습니다.\n"
                            f"검색 가능한 컬럼: {', '.join(columns) or '(없음)'}"
                        ),
                        query_summary=f"현재표 / 비라벨 값 {candidate} / 0건",
                        source_query=t,
                        extra_meta={
                            "result_status": "no_data",
                            "execution_status": "no_data",
                            "unlabeled_value": candidate,
                        },
                    ))
            if col and value_norm:
                pass
            elif candidate:
                available = _available_common_filter_columns(df)
                available_text = ", ".join(available)
                try:
                    log.info(
                        "[chat.followup_table] current table filter column not found query=%r candidate=%r available=%r",
                        t,
                        candidate,
                        available_text,
                    )
                except Exception:
                    pass
                return bool(push_notice(
                    title=f"현재표 {candidate} 상세표 불가",
                    action=f"현재표 {candidate} 상세표 불가",
                    message=(
                        f"현재표에는 '{candidate}' 컬럼이 없어 상세표를 만들 수 없습니다.\n"
                        "현재표에서 가능한 컬럼은 다음과 같습니다:\n"
                        f"{available_text or '(확인 가능한 컬럼 없음)'}"
                    ),
                    query_summary=f"현재표 / {candidate} 상세표 불가 / 컬럼 없음",
                    source_query=t,
                ))
        if not col or col not in df.columns or not value_norm:
            return False

    try:
        series = _first_series_for_column(df, col)
        if code or col.endswith("명"):
            quoted = len(value_norm) >= 2 and value_norm[0] in ("'", '"') and value_norm[-1] == value_norm[0]
            mask = _text_predicate(series, value_norm[1:-1] if quoted else value_norm, code=code, quoted=quoted)
        else:
            mask = _series_compact_for_filter(series).str.contains(value_norm, na=False, regex=False)
        filtered = df.loc[mask].copy()
    except ValueError as exc:
        return bool(push_notice(title="검색조건 확인", action="조회 안내", message=str(exc),
                                query_summary="현재표 / 검색조건 확인", source_query=t))
    except Exception:
        try:
            log.exception("[chat.followup_table] common column filter failed col=%r value=%r", col, value_norm)
        except Exception:
            pass
        return False

    value_label = _display_filter_value(value_norm)
    filtered_rows = int(len(filtered))

    if filtered_rows <= 0:
        try:
            log.info(
                "[chat.followup_table] current table filter no rows query=%r column=%r value=%r source_rows=%s",
                t,
                col,
                value_label,
                len(df),
            )
        except Exception:
            pass
        if not callable(push_notice):
            return False
        return bool(push_notice(
            title=f"현재표 {col} {value_label} 자료 없음",
            action=f"현재표 {col} {value_label} 자료 없음",
            message=(
                f"현재표에서 {col}에 '{value_label}'이 포함된 행을 찾지 못했습니다.\n"
                "다른 검색어로 다시 시도해 주세요."
            ),
            query_summary=f"현재표 / {col}={value_label} / 전체 {len(df):,}건 중 0건",
            source_query=t,
        ))

    has_top = any(w in _compact(t) for w in ("TOP", "top", "상위"))
    out = filtered.copy()
    if has_top and top_n:
        out = out.head(int(top_n)).copy()
    out = _drop_current_followup_detail_attrs(out)

    title = (
        f"현재표 {col} {value_label} TOP {top_n}"
        if has_top
        else f"현재표 {col} '{value_label}' 상세표"
    )

    try:
        log.info(
            "[chat.followup.generic_filter] query=%r source_action=%r filter_column=%r operator=%s filter_value=%r source_rows=%s result_rows=%s table_key=%s",
            t,
            source_action,
            col,
            "contains",
            value_label,
            len(df),
            filtered_rows,
            table_key,
        )
        log.info(
            "[chat.followup_table] current table filter detail detected query=%r column=%r value=%r source_rows=%s matched_rows=%s",
            t,
            col,
            value_label,
            len(df),
            filtered_rows,
        )
    except Exception:
        pass

    return bool(push_table(
        title=title,
        action=title,
        df=out,
        query_summary=f"현재표 / {col}={value_label} / 전체 {len(df):,}건 중 {filtered_rows:,}건 기준",
        source_query=t,
        source_table_key=table_key,
        source_rows=len(df),
        display_limit=top_n if has_top else None,
        extra_meta={
            "filter_column": col,
            "filter_operator": "contains",
            "filter_value": value_label,
            "source_row_count": int(len(df)),
        },
    ))


def handle_generic_followup(
    *,
    df: pd.DataFrame,
    query: str,
    top_n: int,
    table_key: str,
    source_action: str,
    helpers: dict[str, Callable[..., Any]],
    log: Any,
) -> bool:
    """
    전용 action handler가 없는 generic 현재표 후속분석 중
    마스터/기초정보 표에 대한 간단한 그룹 집계를 처리한다.

    현재 1차 대상:
    - 거래처 목록 → 거래처그룹명별 거래처수
    - 거래처 목록 → 영업사원별 거래처수
    - 제품코드 목록 → 제약사/제조사별 제품수

    처리하지 못한 질문은 False를 반환해서 기존 legacy 현재표 후속분석으로 내려가게 한다.
    """
    if not isinstance(df, pd.DataFrame) or df.empty:
        return False

    t = str(query or "").strip()
    compact = _compact(t)
    source = str(source_action or "").strip()

    if not t:
        return False

    find_col = helpers["find_col"]
    push_table = helpers["push_table"]
    push_notice = helpers["push_notice"]

    # ------------------------------------------------------------
    # 사용자 목록: 부서별 사용자수
    # ------------------------------------------------------------
    is_user_source = any(w in source for w in ("사용자목록", "사용자 목록", "사용자"))
    if is_user_source and any(w in compact for w in ("부서별", "부서명별")):
        user_code_col = find_col(
            df,
            exact=("사용자코드", "사용자ID", "사용자아이디", "사번", "Rd06_User_Cd"),
            include_any=("사용자코드", "사용자ID", "사용자아이디", "사번"),
            exclude_any=("부서", "직책", "권한"),
        )

        dept_col = find_col(
            df,
            exact=("부서명", "부서", "부서 명"),
            include_any=("부서명", "부서"),
            exclude_any=("코드", "상세코드", "대분류코드", "번호", "순번"),
        )

        if not dept_col:
            dept_col = find_col(
                df,
                exact=("부서 상세코드", "부서코드", "부서 상세 코드"),
                include_any=("부서",),
                exclude_any=("대분류", "번호", "순번"),
            )

        if not dept_col:
            return bool(push_notice(
                title="현재표 부서별 요약 불가",
                action="현재표 부서별 요약 불가",
                message=(
                    "현재표에서 부서명/부서 컬럼을 찾지 못했습니다.\n\n"
                    f"현재표 주요 컬럼: {', '.join(str(c) for c in list(df.columns)[:40])}"
                ),
                query_summary=f"현재표 / 부서별 요약 불가 / 원본={source}",
                source_query=t,
            ))

        out = _distinct_count_summary(
            df,
            group_col=dept_col,
            distinct_col=user_code_col,
            count_label="사용자수",
        ).rename(columns={dept_col: "부서명"})

        out = _main_columns_first(out, ("순번", "부서명", "사용자수", "행수"))
        out = _apply_top_if_requested(out, compact, top_n)

        try:
            log.info(
                "[chat.followup_table] generic user dept summary built dept_col=%s source_rows=%s rows=%s table_key=%s",
                dept_col,
                len(df),
                len(out),
                table_key,
            )
        except Exception:
            pass

        return bool(push_table(
            title="현재표 부서별 사용자수",
            action="현재표 부서별 사용자수",
            df=out,
            query_summary=f"현재표 / 부서별 사용자수 / 전체 {len(df):,}건 기준",
            source_query=t,
            source_table_key=table_key,
            source_rows=len(df),
            display_limit=None,
        ))
    
    # ------------------------------------------------------------
    # 거래처 목록: 거래처그룹명별/영업사원별 거래처수
    # ------------------------------------------------------------
    is_vendor_source = any(w in source for w in ("거래처 목록", "거래처목록", "거래처"))
    if is_vendor_source:
        vendor_code_col = _find_col_with_helper(
            df,
            find_col,
            exact=(
                "거래처코드", "거래처 코드", "거래처", "코드",
                "Rd03_Code", "rd03_code", "ven_cd", "ven_code", "vendor_code",
            ),
            include_any=("거래처코드", "거래처 코드", "Rd03_Code", "rd03_code", "ven_cd", "ven_code"),
            exclude_any=("그룹", "종류", "등급"),
        )

        if any(w in compact for w in ("거래처그룹명별", "거래처그룹별", "그룹명별", "그룹별")):
            group_col = _find_col_with_helper(
                df,
                find_col,
                exact=(
                    # 표시명 후보
                    "거래처그룹명", "거래처 그룹명", "거래처그룹", "거래처 그룹",
                    "거래처분류명", "거래처 분류명", "그룹명", "분류명",

                    # Rddbc030 원본/서비스 alias 후보
                    "ven_group_nm", "ven_group_name", "Ven_Group_Nm", "Ven_Group_Name",
                    "Rd03_Ven_Group", "rd03_ven_group",
                    "Rd03_Ven_Group_Gcode", "rd03_ven_group_gcode",
                    "거래처그룹 상세코드", "거래처그룹　상세코드",
                    "거래처그룹 대분류코드", "거래처그룹　대분류코드",
                ),
                include_any=(
                    "거래처그룹", "거래처 그룹", "그룹명", "거래처분류", "분류명",
                    "ven_group", "vengroup", "rd03_ven_group", "rd03vengroup",
                ),
                include_all=("거래처", "그룹"),
                exclude_any=("순번", "번호"),
            )

            if not group_col:
                try:
                    log.warning(
                        "[chat.followup_table] generic vendor group column not found source_rows=%s columns=%s",
                        len(df),
                        [str(c) for c in list(df.columns)[:120]],
                    )
                except Exception:
                    pass

                return bool(push_notice(
                    title="현재표 거래처그룹명별 분석 불가",
                    action="현재표 거래처그룹명별 분석 불가",
                    message=(
                        "현재표에서 거래처그룹명 컬럼을 찾지 못했습니다.\n\n"
                        f"현재표 주요 컬럼: {', '.join(str(c) for c in list(df.columns)[:40])}"
                    ),
                    query_summary=f"현재표 / 거래처그룹명별 분석 / 원본={source}",
                    source_query=t,
                ))

            out = _distinct_count_summary(
                df,
                group_col=group_col,
                distinct_col=vendor_code_col,
                count_label="거래처수",
            ).rename(columns={group_col: "거래처그룹명"})
            out = _main_columns_first(out, ("순번", "거래처그룹명", "거래처수", "행수"))
            out = _apply_top_if_requested(out, compact, top_n)

            try:
                log.info(
                    "[chat.followup_table] generic vendor group summary built group_col=%s source_rows=%s rows=%s table_key=%s",
                    group_col,
                    len(df),
                    len(out),
                    table_key,
                )
            except Exception:
                pass

            return bool(push_table(
                title="현재표 거래처그룹명별 거래처수",
                action="현재표 거래처그룹명별 거래처수",
                df=out,
                query_summary=f"현재표 / 거래처그룹명별 거래처수 / 전체 {len(df):,}건 기준",
                source_query=t,
                source_table_key=table_key,
                source_rows=len(df),
                display_limit=None,
            ))

        if "영업사원별" in compact or "담당자별" in compact:
            staff_col = _find_col_with_helper(
                df,
                find_col,
                exact=(
                    # 표시명 후보
                    "영업사원명", "영업 사원명", "영업담당자명", "영업 담당자명",
                    "담당자명", "담당사원명", "관리사원명", "사원명",
                    "영업사원", "영업담당자", "담당사원", "관리사원", "영업사원코드",

                    # Rddbc030 원본/서비스 alias 후보
                    "sales_man_nm", "salesman_nm", "Sales_Man_Nm", "sales_man_name",
                    "Rd03_Sales_Man", "rd03_sales_man",
                    "Rd06_User_Nm", "rd06_user_nm",
                ),
                include_any=(
                    "영업사원명", "영업사원", "영업담당", "담당자명",
                    "담당사원", "관리사원", "사원명",
                    "sales_man", "salesman", "rd03_sales_man", "rd03salesman",
                ),
                exclude_any=("번호", "ID", "아이디"),
            )

            if not staff_col:
                try:
                    log.warning(
                        "[chat.followup_table] generic vendor staff column not found source_rows=%s columns=%s",
                        len(df),
                        [str(c) for c in list(df.columns)[:120]],
                    )
                except Exception:
                    pass

                return bool(push_notice(
                    title="현재표 영업사원별 거래처수 불가",
                    action="현재표 영업사원별 거래처수 불가",
                    message=(
                        "현재표에서 영업사원명 컬럼을 찾지 못했습니다.\n\n"
                        f"현재표 주요 컬럼: {', '.join(str(c) for c in list(df.columns)[:40])}"
                    ),
                    query_summary=f"현재표 / 영업사원별 거래처수 불가 / 원본={source}",
                    source_query=t,
                ))

            out = _distinct_count_summary(
                df,
                group_col=staff_col,
                distinct_col=vendor_code_col,
                count_label="거래처수",
            ).rename(columns={staff_col: "영업사원명"})
            out = _main_columns_first(out, ("순번", "영업사원명", "거래처수", "행수"))
            out = _apply_top_if_requested(out, compact, top_n)

            try:
                log.info(
                    "[chat.followup_table] generic vendor staff summary built staff_col=%s source_rows=%s rows=%s table_key=%s",
                    staff_col,
                    len(df),
                    len(out),
                    table_key,
                )
            except Exception:
                pass

            return bool(push_table(
                title="현재표 영업사원별 거래처수",
                action="현재표 영업사원별 거래처수",
                df=out,
                query_summary=f"현재표 / 영업사원별 거래처수 / 전체 {len(df):,}건 기준",
                source_query=t,
                source_table_key=table_key,
                source_rows=len(df),
                display_limit=None,
            ))

    # ------------------------------------------------------------
    # 제품코드 목록: 제품그룹별 제품수
    # ------------------------------------------------------------
    is_goods_source = any(w in source for w in ("제품코드 목록", "제품코드목록", "제품"))
    if is_goods_source and any(w in compact for w in ("제품그룹별", "제품그룹명별", "그룹별")):
        product_code_col = find_col(
            df,
            exact=("제품코드", "상품코드", "품목코드"),
            include_any=("제품코드", "상품코드", "품목코드"),
            exclude_any=("그룹", "구분", "분류"),
        )

        group_col = find_col(
            df,
            exact=("제품그룹명", "제품 그룹명", "제품그룹", "제품 그룹", "그룹명"),
            include_any=("제품그룹", "제품 그룹", "그룹명"),
            exclude_any=("코드", "번호", "순번"),
        )

        if not group_col:
            group_col = find_col(
                df,
                exact=("제품그룹코드", "제품그룹 코드", "제품그룹코드 분류"),
                include_any=("제품그룹",),
                exclude_any=("대분류번호", "순번"),
            )

        if not group_col:
            return bool(push_notice(
                title="현재표 제품그룹별 요약 불가",
                action="현재표 제품그룹별 요약 불가",
                message=(
                    "현재표에서 제품그룹명/제품그룹코드 컬럼을 찾지 못했습니다.\n\n"
                    f"현재표 주요 컬럼: {', '.join(str(c) for c in list(df.columns)[:40])}"
                ),
                query_summary=f"현재표 / 제품그룹별 요약 불가 / 원본={source}",
                source_query=t,
            ))

        out = _distinct_count_summary(
            df,
            group_col=group_col,
            distinct_col=product_code_col,
            count_label="제품수",
        ).rename(columns={group_col: "제품그룹명"})
        out = _hide_redundant_product_grain_row_count(
            out,
            source_df=df,
            source_action=source_action,
        )

        out = _main_columns_first(out, ("순번", "제품그룹명", "제품수", "행수"))
        out = _apply_top_if_requested(out, compact, top_n)

        try:
            log.info(
                "[chat.followup_table] generic goods group summary built group_col=%s source_rows=%s rows=%s table_key=%s",
                group_col,
                len(df),
                len(out),
                table_key,
            )
        except Exception:
            pass

        return bool(push_table(
            title="현재표 제품그룹별 제품수",
            action="현재표 제품그룹별 제품수",
            df=out,
            query_summary=f"현재표 / 제품그룹별 제품수 / 전체 {len(df):,}건 기준",
            source_query=t,
            source_table_key=table_key,
            source_rows=len(df),
            display_limit=None,
        ))

    # ------------------------------------------------------------
    # 제품코드 목록: 제조사/제약사별 제품수
    # ------------------------------------------------------------
    is_goods_source = any(w in source for w in ("제품코드 목록", "제품코드목록", "제품"))
    if is_goods_source and any(w in compact for w in ("제약사별", "제조사별", "제조처별", "메이커별")):
        product_code_col = _find_col_with_helper(
            df,
            find_col,
            exact=("제품코드", "상품코드", "품목코드"),
            include_any=("제품코드", "상품코드", "품목코드"),
            exclude_any=("그룹", "구분", "분류"),
        )
        maker_col = _find_col_with_helper(
            df,
            find_col,
            exact=("제조사명", "제약사명", "제조처명", "메이커명", "제조사", "제약사"),
            include_any=("제조사", "제약사", "제조처", "메이커"),
            exclude_any=("코드", "번호", "순번"),
        )

        if not maker_col:
            return bool(push_notice(
                title="현재표 제조사별 제품수 불가",
                action="현재표 제조사별 제품수 불가",
                message=(
                    "현재표에서 제조사명/제약사명 컬럼을 찾지 못했습니다.\n\n"
                    f"현재표 주요 컬럼: {', '.join(str(c) for c in list(df.columns)[:40])}"
                ),
                query_summary=f"현재표 / 제조사별 제품수 불가 / 원본={source}",
                source_query=t,
            ))

        out = _distinct_count_summary(
            df,
            group_col=maker_col,
            distinct_col=product_code_col,
            count_label="제품수",
        ).rename(columns={maker_col: "제조사명"})
        out = _hide_redundant_product_grain_row_count(
            out,
            source_df=df,
            source_action=source_action,
        )
        out = _main_columns_first(out, ("순번", "제조사명", "제품수", "행수"))
        out = _apply_top_if_requested(out, compact, top_n)

        try:
            log.info(
                "[chat.followup_table] generic goods maker summary built maker_col=%s source_rows=%s rows=%s table_key=%s",
                maker_col,
                len(df),
                len(out),
                table_key,
            )
        except Exception:
            pass

        return bool(push_table(
            title="현재표 제조사별 제품수",
            action="현재표 제조사별 제품수",
            df=out,
            query_summary=f"현재표 / 제조사별 제품수 / 전체 {len(df):,}건 기준",
            source_query=t,
            source_table_key=table_key,
            source_rows=len(df),
            display_limit=None,
        ))

    return False
