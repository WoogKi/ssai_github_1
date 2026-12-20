# app/sims/nlq/nlq_router.py
# -*- coding: utf-8 -*-
from __future__ import annotations

from typing import Callable, Any, Dict, Optional
import logging
import re
import uuid
import datetime as dt
import os
import time

import importlib
import pandas as pd
from app.services.nlq_input_guard import looks_like_pasted_formatted_content
from app.services.ssai_analysis_profile_service import (
    normalize_business_code,
    normalize_business_code_pair,
)
from app.sims.nlq.action_inventory import ANALYTICS_INTENT_ACTIONS
from app.sims.meta.erp_table_feature_registry import ORDER_CALCULATION, filter_labels


_log = logging.getLogger("ssai.sims.nlq_router")


_DASHBOARD_NLQ_ACTION = "SIMS 일일점검"


def _normalize_sims_invocation(text: str) -> str:
    normalized = re.sub(r"(?<![가-힣A-Za-z0-9])심스(?=\s|$)", "SIMS", str(text or ""))
    # The dashboard invocation is commonly mistyped as IMS.  Correct only
    # this complete action prefix; arbitrary IMS product/user terms remain
    # untouched and cannot fall into the user-master handler.
    return re.sub(
        r"(?i)^\s*ims(?=\s*(?:일일점검|운영점검)\b)", "SIMS", normalized,
    )


_DASHBOARD_NLQ_PHRASES = (
    "SIMS 일일점검",
    "오늘의 경영점검",
    "SIMS 운영점검",
)


def _dashboard_nlq_phrase_pattern(phrase: str) -> re.Pattern[str]:
    """Match one Dashboard phrase with zero or more whitespace separators."""
    tokens = [token for token in re.split(r"\s+", str(phrase or "").strip()) if token]
    return re.compile(r"\s*".join(map(re.escape, tokens)), flags=re.IGNORECASE)


_DASHBOARD_NLQ_PHRASE_PATTERNS = tuple(
    _dashboard_nlq_phrase_pattern(phrase)
    for phrase in _DASHBOARD_NLQ_PHRASES
)
_DASHBOARD_STAFF_LABELS = {
    label: filter_labels(ORDER_CALCULATION, key)[0]
    for key in ("order_staff_nm", "pharma_staff_nm")
    for label in filter_labels(ORDER_CALCULATION, key)
}
_DASHBOARD_NLQ_CONDITION_LABELS = (
    *_DASHBOARD_STAFF_LABELS, "제약사명", "제조사명", "제약사", "제조사", "발주처", "담당자",
    "재고기준", "재고위치", "제품그룹", "제품구분", "제품분류",
    "거래처그룹", "거래처종류", "입출고구분",
)


def _dashboard_unrecognized_staff_label(text: str) -> tuple[str, str] | None:
    """Find an incomplete staff label without making it executable syntax."""
    source = _normalize_sims_invocation(text)
    if not _resolve_dashboard_nlq_action(source):
        return None
    for label in _DASHBOARD_NLQ_CONDITION_LABELS:
        if label == "담당자" or not label.endswith("담당자"):
            continue
        shortened = label[:-1]
        if shortened in _DASHBOARD_STAFF_LABELS:
            continue
        if re.search(rf"(?<![가-힣A-Za-z0-9]){re.escape(shortened)}(?!자)(?=\s+\S)", source):
            return shortened, label
    return None


def _resolve_dashboard_nlq_action(text: str) -> str:
    return (
        _DASHBOARD_NLQ_ACTION
        if any(pattern.search(_normalize_sims_invocation(text)) for pattern in _DASHBOARD_NLQ_PHRASE_PATTERNS)
        else ""
    )
 
# =============================================================================
# 키보드 보정(2벌식): 영문으로 잘못 입력된 한글을 한글로 변환
# - 예) "zjsxprtmxm anjdi?" -> "컨텍스트 뭐야?"
# =============================================================================
_CHO = ['ㄱ','ㄲ','ㄴ','ㄷ','ㄸ','ㄹ','ㅁ','ㅂ','ㅃ','ㅅ','ㅆ','ㅇ','ㅈ','ㅉ','ㅊ','ㅋ','ㅌ','ㅍ','ㅎ']
_JUNG = ['ㅏ','ㅐ','ㅑ','ㅒ','ㅓ','ㅔ','ㅕ','ㅖ','ㅗ','ㅘ','ㅙ','ㅚ','ㅛ','ㅜ','ㅝ','ㅞ','ㅟ','ㅠ','ㅡ','ㅢ','ㅣ']
_JONG = ['','ㄱ','ㄲ','ㄳ','ㄴ','ㄵ','ㄶ','ㄷ','ㄹ','ㄺ','ㄻ','ㄼ','ㄽ','ㄾ','ㄿ','ㅀ','ㅁ','ㅂ','ㅄ','ㅅ','ㅆ','ㅇ','ㅈ','ㅊ','ㅋ','ㅌ','ㅍ','ㅎ']

_CONSONANT_KEYS = {
    'r':'ㄱ','R':'ㄲ','s':'ㄴ','e':'ㄷ','E':'ㄸ','f':'ㄹ','a':'ㅁ','q':'ㅂ','Q':'ㅃ',
    't':'ㅅ','T':'ㅆ','d':'ㅇ','w':'ㅈ','W':'ㅉ','c':'ㅊ','z':'ㅋ','x':'ㅌ','v':'ㅍ','g':'ㅎ',
}
_VOWEL_KEYS = {
    'k':'ㅏ','o':'ㅐ','i':'ㅑ','O':'ㅒ','j':'ㅓ','p':'ㅔ','u':'ㅕ','P':'ㅖ','h':'ㅗ','y':'ㅛ',
    'n':'ㅜ','b':'ㅠ','m':'ㅡ','l':'ㅣ',
}
_COMPOUND_VOWEL_KEYS = {'hk':'ㅘ','ho':'ㅙ','hl':'ㅚ','nj':'ㅝ','np':'ㅞ','nl':'ㅟ','ml':'ㅢ'}
_DOUBLE_FINAL_FROM_PAIR = {
    ('ㄱ','ㅅ'):'ㄳ', ('ㄴ','ㅈ'):'ㄵ', ('ㄴ','ㅎ'):'ㄶ', ('ㄹ','ㄱ'):'ㄺ', ('ㄹ','ㅁ'):'ㄻ',
    ('ㄹ','ㅂ'):'ㄼ', ('ㄹ','ㅅ'):'ㄽ', ('ㄹ','ㅌ'):'ㄾ', ('ㄹ','ㅍ'):'ㄿ', ('ㄹ','ㅎ'):'ㅀ',
    ('ㅂ','ㅅ'):'ㅄ',
}
_DOUBLE_FINAL_SPLIT = {v:k for k,v in _DOUBLE_FINAL_FROM_PAIR.items()}

_CHO_MAP = {j:i for i,j in enumerate(_CHO)}
_JUNG_MAP = {j:i for i,j in enumerate(_JUNG)}
_JONG_MAP = {j:i for i,j in enumerate(_JONG) if j}
_CONS_SET = set(_CHO_MAP.keys()) | set(_JONG_MAP.keys()) | set(_DOUBLE_FINAL_SPLIT.keys())
_VOW_SET = set(_JUNG_MAP.keys())

def keyboard_fix(text: str) -> str:
    """영문(2벌식 키 입력)을 한글로 조합. 한글이 이미 있으면 그대로."""
    if not text:
        return text
    if re.search(r"[가-힣]", text):
        return text

    def _keys_to_jamos(s: str):
        out = []
        i = 0
        while i < len(s):
            pair = s[i:i+2]
            if pair in _COMPOUND_VOWEL_KEYS:
                out.append(_COMPOUND_VOWEL_KEYS[pair]); i += 2; continue
            ch = s[i]
            if ch in _CONSONANT_KEYS:
                out.append(_CONSONANT_KEYS[ch]); i += 1; continue
            if ch in _VOWEL_KEYS:
                out.append(_VOWEL_KEYS[ch]); i += 1; continue
            out.append(ch); i += 1
        return out

    def _compose(jamos):
        res = []
        L = V = T = None

        def flush():
            nonlocal L,V,T
            if L is None and V is None and T is None:
                return
            if V is None:
                if L is not None: res.append(L)
                if T is not None: res.append(T)
            else:
                if L is None: L = 'ㅇ'
                li = _CHO_MAP.get(L)
                vi = _JUNG_MAP.get(V)
                ti = _JONG_MAP.get(T, 0) if T else 0
                if li is None or vi is None:
                    if L: res.append(L)
                    if V: res.append(V)
                    if T: res.append(T)
                else:
                    res.append(chr(0xAC00 + (li*21 + vi)*28 + ti))
            L = V = T = None

        i = 0
        while i < len(jamos):
            cur = jamos[i]
            nxt = jamos[i+1] if i+1 < len(jamos) else None

            if cur in _VOW_SET:
                if V is None:
                    if L is None: L = 'ㅇ'
                    V = cur
                else:
                    flush()
                    L = 'ㅇ'; V = cur
                i += 1
                continue

            if cur in _CONS_SET:
                if L is None:
                    L = cur
                elif V is None:
                    flush()
                    L = cur
                elif T is None:
                    if nxt in _VOW_SET:
                        flush()
                        L = cur
                    else:
                        T = cur
                else:
                    if (T, cur) in _DOUBLE_FINAL_FROM_PAIR and not (nxt in _VOW_SET):
                        T = _DOUBLE_FINAL_FROM_PAIR[(T, cur)]
                    else:
                        flush()
                        L = cur
                i += 1
                continue

            flush()
            res.append(cur)
            i += 1

        flush()
        return ''.join(res)

    return _compose(_keys_to_jamos(text))

_VENDOR_MASTER_ATTR_WORDS = (
    "매입처", "매출처", "제조사", "발주처",
    "단가적용처", "단가적용처명",
    "재고적용처", "재고적용처명",
    "영업사원", "영업사원명",
    "수정자", "수정자명", "수정일자",
    "대표자", "대표자명",
    "사업자번호", "사업자등록번호",
    "주소", "소재지",

    "도로명주소", "도로명",
    "시도명", "시구군명",
    "법정읍면동명", "법정동명",
    "지역",

)

_PRODUCT_SIGNAL_WORDS = (
    "제품", "상품", "보험", "바코드", "제품코드", "보험코드", "품목",
)

_PRODUCT_MASTER_ATTR_WORDS = (
    "제품그룹명",
    "구분명",
    "제품분류명",
    "수정자",
    "수정자명",
    "수정일자",
    "제약사",
    "제약사명",
    "제조사",
    "제조사명",
    "보험코드",
    "바코드",
    "제품코드",
    "제품명",
    "상품명",
)

def _normalize_io_action_spacing(txt: str) -> str:
    """
    IO/NLQ action 명칭의 띄어쓰기 변형을 표준 명칭으로 보정한다.

    예:
    - 제품 수불 현황 직듀오서방정
      → 제품수불현황 직듀오서방정
    """
    t = str(txt or "").strip()
    if not t:
        return ""

    replacements = (
        (r"제품\s*수불\s*현황", "제품수불현황"),
        (r"제품\s*수불\s*부", "제품수불부"),
        (r"제품\s*수불", "제품수불"),
        (r"제품\s*재고\s*현황", "제품재고현황"),
        (r"제품\s*재고\s*장", "제품재고장"),
        (r"제품\s*정보\s*조회", "제품정보 조회"),
        (r"실\s*재고\s*월\s*집계", "실재고월집계"),
        (r"장부\s*재고\s*월\s*집계", "장부재고월집계"),
        (r"입고\s*명세", "입고명세"),
        (r"출고\s*명세", "출고명세"),
        (r"거래\s*명세서\s*공통", "거래명세서 공통"),
        (r"세금\s*계산서\s*공통", "세금계산서 공통"),
    )

    for pat, repl in replacements:
        t = re.sub(pat, repl, t)

    return re.sub(r"\s+", " ", t).strip()

# 직전 SIMS 결과를 대상으로 한 후속 분석 질문인지 판단한다.
def _has_recent_sims_context() -> bool:
    try:
        from app.ui.chat_bridge import get_sims_context_data

        try:
            pack = get_sims_context_data(max_age_sec=86400)
        except TypeError:
            pack = get_sims_context_data()

        return isinstance(pack, dict) and bool(pack)
    except Exception:
        return False


def _looks_like_current_sims_followup_analysis(txt: str) -> bool:
    """
    직전 SIMS 결과를 대상으로 한 후속 분석 질문인지 판단한다.

    예:
    - 제품별 매출 금액 및 수량을 조회하고, 상위 20개 제품을 보여줘
    - 거래처별 매출 상위 20개 보여줘
    - 재고위치별 출고수량 합계 알려줘
    - 담당자별 매출금액 분석해줘
    """
    t = str(txt or "").strip()
    if not t:
        return False

    explicit_current_words = (
        "현재표",
        "현재 표",
        "현재 조회",
        "방금 조회",
        "위 표",
        "이 표",
        "조회 결과",
        "현재 결과",
    )

    group_words = (
        "제품별",
        "품목별",
        "거래처별",
        "재고위치별",
        "담당자별",
        "영업사원별",
        "일자별",
        "월별",
    )

    analysis_words = (
        "상위",
        "TOP",
        "top",
        "금액",
        "수량",
        "합계",
        "비중",
        "분포",
        "집계",
        "분석",
        "요약",
        "보여줘",
        "알려줘",
    )

    if any(w in t for w in explicit_current_words):
        return _has_recent_sims_context()

    if any(w in t for w in group_words) and any(w in t for w in analysis_words):
        return _has_recent_sims_context()

    return False


def _append_lookup_verb_for_io(txt: str) -> str:
    """
    IO action은 있는데 '조회'가 빠진 문장도 조회 의도로 처리한다.
    """
    t = str(txt or "").strip()
    if not t:
        return t

    if re.search(r"(조회|검색|찾아|보여줘|알려줘|확인)\s*$", t):
        return t

    if _is_io_inventory_phrase(t) or _is_explicit_io_nlq_phrase(t):
        return f"{t} 조회"

    return t

def _is_io_inventory_phrase(txt: str) -> bool:
    t = _normalize_io_action_spacing(txt)
    if not t:
        return False

    return any(
        k in t
        for k in (
            "제품수불현황",
            "제품수불부",
            "제품수불",
            "제품재고현황",
            "제품재고장",
            "제품정보 조회",
            "재고현황",
            "재고장",
        )
    )

def _is_explicit_io_nlq_phrase(txt: str) -> bool:
    """
    입출고/명세서/재고 action이 문장에 명시된 경우.
    이런 문장은 거래처/제품 마스터 NLQ가 먼저 가로채면 안 된다.
    """
    t = _normalize_io_action_spacing(txt)
    if not t:
        return False

    try:
        from app.sims.meta.erp_table_feature_registry import match_action_in_text

        if match_action_in_text(t):
            return True
    except Exception:
        pass

    explicit_actions = (
        "입고명세",
        "출고명세",
        "거래명세서 공통",
        "세금계산서 공통",
        "실재고월집계",
        "장부재고월집계",
        "제품수불현황",
        "제품수불부",
        "제품수불",
        "제품재고현황",
        "제품재고장",
        "제품정보 조회",
        "재고현황",
        "재고장",
    )

    if any(k in t for k in explicit_actions):
        return True

    # 검증 4종
    has_check = any(k in t for k in ("불일치", "검증", "부적합", "누락"))
    has_side = any(k in t for k in ("입고", "매입", "출고", "매출"))
    has_doc = any(k in t for k in ("거래명세서", "세금계산서"))

    if has_check and has_side and has_doc:
        return True

    return False


_IO_PICK_ORDINALS = {
    "첫번째": 1,
    "첫 번째": 1,
    "첫번": 1,
    "첫 번": 1,
    "두번째": 2,
    "두 번째": 2,
    "두번": 2,
    "두 번": 2,
    "세번째": 3,
    "세 번째": 3,
    "세번": 3,
    "세 번": 3,
    "네번째": 4,
    "네 번째": 4,
    "네번": 4,
    "네 번": 4,
    "다섯번째": 5,
    "다섯 번째": 5,
    "여섯번째": 6,
    "일곱번째": 7,
    "여덟번째": 8,
    "아홉번째": 9,
    "열번째": 10,
}

def _extract_pending_product_choice_index(txt: str) -> int | None:
    t = (txt or "").strip()
    if not t:
        return None

    if re.fullmatch(r"[1-9]\d*", t):
        return int(t)

    m = re.search(r"([1-9]\d*)\s*번(?:으로)?(?:\s*조회|\s*선택)?", t)
    if m:
        try:
            return int(m.group(1))
        except Exception:
            return None

    for key, idx in _IO_PICK_ORDINALS.items():
        if key in t:
            return idx

    return None

def _clear_pending_product_pick(session_state: Dict[str, Any]) -> None:
    """제품 후보 선택 상태를 정리한다."""
    try:
        session_state.pop("__io_pending_product_pick", None)
        session_state.pop("__io_keep_pending_product_pick_after_result", None)
    except Exception:
        pass


def _is_pending_pick_cancel_text(txt: str) -> bool:
    t = str(txt or "").strip().replace(" ", "")
    return t in {
        "취소",
        "후보취소",
        "선택취소",
        "제품선택취소",
        "제품후보취소",
        "그만",
    }


def _has_pending_product_pick(session_state: Dict[str, Any]) -> bool:
    pending = session_state.get("__io_pending_product_pick")
    if not isinstance(pending, dict):
        return False
    candidates = pending.get("candidates")
    return bool(pending.get("action")) and isinstance(candidates, list) and bool(candidates)

def _should_try_goods_before_users(txt: str) -> bool:
    """
    제품 마스터 의도면 goods를 users보다 먼저 태운다.

    예:
    - "수정자 관리자 제품조회" -> True
    - "수정일자 20230329 제품 조회" -> True
    - "제품그룹명 금융 제품 조회" -> True
    - "구분명 의약 제품 조회" -> True
    - "제품분류명 일반 제품 조회" -> True
    - "수정자 홍길동 사용자 조회" -> False
    """
    t = (txt or "").strip()
    if not t:
        return False

    has_product_signal = any(k in t for k in _PRODUCT_SIGNAL_WORDS)
    has_product_attr = any(k in t for k in _PRODUCT_MASTER_ATTR_WORDS)
    has_product_verb = any(k in t for k in (
        "조회", "검색", "목록", "찾아", "찾아줘", "찾아봐", "보여줘", "알려줘",
        "등록", "있어", "있나", "존재", "여부", "확인",
    ))

    # 제품/상품 시그널이 있으면 goods 우선
    if has_product_signal and (has_product_attr or has_product_verb):
        return True

    return False

def _has_vendor_txn_signal(txt: str) -> bool:
    from app.services.io_nlq import has_transaction_query_signal

    text = (txt or "").strip()
    has_vendor_master_label = "거래처" in text and any(
        word in text for word in _VENDOR_MASTER_ATTR_WORDS
    )
    has_explicit_transaction_action = any(
        word in text for word in ("입고", "출고", "명세", "전표", "수불", "현황", "집계", "검증")
    )
    # "재고적용처명" is a vendor-master attribute. Its embedded "재고"
    # must not turn a labeled vendor lookup into an IO request.
    if has_vendor_master_label and not has_explicit_transaction_action:
        return False

    return has_transaction_query_signal(text)

def _should_try_vendors_before_goods(txt: str) -> bool:
    """
    거래처 마스터 의도면 vendors를 goods보다 먼저 태운다.

    예:
    - "동아 제조사 거래처 조회"            -> True
    - "한미 매입처에서 거래처 조회 해줘"   -> True
    - "단가적용처명 다라메 거래처 조회"    -> True
    - "매입처 한미 거래처 내역 조회"       -> False
    - "한미 제조사 제품 조회"              -> False
    """
    t = (txt or "").strip()
    if not t:
        return False

    if any(label in t for label in ("계약단가", "구매원가")):
        return False

    # 거래/집계 신호가 있으면 거래처 마스터 우선 라우팅 금지
    if _has_vendor_txn_signal(t):
        return False

    has_vendor_anchor = any(k in t for k in (
        "거래처", "거래처명", "거래처코드",
        "거래처목록", "거래처 목록",
        "거래처마스터", "거래처 마스터",
        "SIMS", "sims",
    ))
    has_vendor_attr = any(k in t for k in _VENDOR_MASTER_ATTR_WORDS)
    has_vendor_scope_axis = any(k in t for k in (
        "매입처", "매출처", "제약사",
    ))
    has_master_verb = any(k in t for k in (
        "조회", "검색", "목록", "마스터",
        "찾아", "찾아줘", "찾아봐", "보여줘", "알려줘",
        "등록", "있어", "있나", "존재", "여부", "확인",
    ))
    has_product_signal = any(k in t for k in _PRODUCT_SIGNAL_WORDS)

    # 제품 의도가 강하고 거래처 앵커가 없으면 goods로 둔다.
    if has_product_signal and ("거래처" not in t):
        return False

    # 거래처 조회/목록/마스터/검색 + 속성어 조합은 vendors 우선
    if ("거래처" in t) and (has_vendor_attr or has_master_verb):
        return True

    # 거래처라는 명시 앵커가 없어도, 기존 거래처 master handler가
    # 지원하는 매입처/매출처/제약사 축의 단순 목록 조회는 vendor로 보낸다.
    # 제품/거래 신호는 위의 기존 guard가 계속 차단한다.
    if has_vendor_scope_axis and has_master_verb and not has_product_signal:
        return True

    # SIMS 등록/존재 여부 확인 류도 vendors 우선
    if has_vendor_anchor and has_master_verb and any(k in t for k in ("등록", "있어", "있나", "존재", "여부", "확인")):
        return True

    return False

def _should_allow_vendors_fallback(txt: str) -> bool:
    """
    goods가 처리하지 못한 뒤 vendors를 마지막으로 태워도 되는지 판단.
    명시적 거래/집계 의도는 vendors로 보내지 않는다.
    """
    t = (txt or "").strip()
    if not t:
        return False

    if _has_vendor_txn_signal(t):
        return False

    has_product_signal = any(k in t for k in _PRODUCT_SIGNAL_WORDS)
    has_vendor_anchor = any(k in t for k in (
        "거래처", "거래처명", "거래처코드",
        "거래처목록", "거래처 목록",
        "거래처마스터", "거래처 마스터",
        "SIMS", "sims",
    ))

    if has_product_signal and not has_vendor_anchor:
        return False

    return True

def _try_answer_ctx_meta_question(
    txt: str,
    room: Dict[str, Any],
    session_state: Dict[str, Any],
    make_ts: Callable[[], str],
    next_seq: Callable[[], int],
    logger,
) -> bool:
    """컨텍스트(meta) 관련 질문은 LLM 없이 SSOT(chat_bridge)로 즉시 응답."""
    t = (txt or "").strip()
    if not t:
        return False

    # 트리거: 컨텍스트/행수/컬럼/records/meta/집계 등
    meta_pat = r"(컨텍스트|context|행\s*수|몇\s*건|총\s*몇|컬럼|열\s*목록|필드|스키마|meta|records|aggregations|요약)"
    if not re.search(meta_pat, t, flags=re.IGNORECASE):
        return False

    try:
        from app.ui.chat_bridge import get_sims_context_data
    except Exception:
        logger.exception("[nlq.router] failed to import chat_bridge")
        return False

    try:
        pack = get_sims_context_data(max_age_sec=86400)
    except TypeError:
        pack = get_sims_context_data()
    except Exception:
        logger.exception("[nlq.router] get_sims_context_data failed")
        pack = None

    if not isinstance(pack, dict) or not pack:
        msg = "현재 SSAI 조회 결과가 없습니다. 먼저 SSAI 조회(예: 거래처 목록)를 실행해 주세요."
        room.setdefault("messages", []).append({
            "id": str(uuid.uuid4()),
            "role": "assistant",
            "content": msg,
            "time": make_ts(),
            "seq": next_seq(),
        })
        return True

    # chat_bridge 패킹(호환):
    # - pack={action, ts, params, data:{columns,records,meta}} 또는
    # - data_container(dict) 직접
    data = pack.get("data") if isinstance(pack.get("data"), dict) else pack
    meta = (data.get("meta") or {}) if isinstance(data, dict) else {}
    cols = (data.get("columns") or meta.get("columns") or []) if isinstance(data, dict) else []

    action = meta.get("action") or pack.get("action") or "(unknown)"
    params = meta.get("params") or pack.get("params") or {}
    ts = meta.get("ts") or pack.get("ts")

    row_count = meta.get("row_count")
    row_total = meta.get("row_count_total") or row_count
    col_count = meta.get("column_count") or (len(cols) if isinstance(cols, list) else None)

    wants_cols = bool(re.search(r"(컬럼|열\s*목록|필드|columns?)", t, flags=re.IGNORECASE))
    wants_aggs = bool(re.search(r"(집계|aggregations|요약)", t, flags=re.IGNORECASE))

    lines = [
        "현재 SIMS 컨텍스트 요약",
        "",
        f"action: {action}",
        f"rows: {row_total}",
        f"cols: {col_count}",
    ]
    if ts is not None:
        lines.append(f"ts: {ts}")
    if params:
        lines.append(f"params: {params}")

    if wants_cols and isinstance(cols, list) and cols:
        lines.append("")
        lines.append("columns:")
        lines.append(", ".join([str(c) for c in cols[:80]]))
        if len(cols) > 80:
            lines.append(f"... (+{len(cols)-80}개)")

    if wants_aggs:
        aggs = data.get("aggregations") if isinstance(data, dict) else None
        if isinstance(aggs, dict) and aggs:
            keys = ", ".join(list(aggs.keys())[:30])
            tail = "" if len(aggs) <= 30 else f" ... (+{len(aggs)-30}개)"
            lines.append("")
            lines.append(f"aggregations keys: {keys}{tail}")
        else:
            lines.append("")
            lines.append("aggregations: (없음)")

    msg = "\n".join(lines)
    room.setdefault("messages", []).append({
        "id": str(uuid.uuid4()),
        "role": "assistant",
        "content": msg,
        "time": make_ts(),
        "seq": next_seq(),
    })
    return True

# =============================================================================
# 분석/KPI NLQ
# - 품목별 매출 추세 분석
# - 품목별 매출 추세 요약표
# - 품목별 매출 예상
# - 품목별 재고부족현황
# - 제약사별 매출 추세 분석
# - 제약사별 매출 추세 분석 요약표
# =============================================================================

_ANALYTICS_ACTION_SPECS = (
    {
        "action": "매입처별 재고부족 현황",
        "service": "get_supplier_stock_shortage_result",
        "phrases": (
            "매입처별 재고부족 현황",
            "매입처별 재고 부족 현황",
            "매입처별 재고부족",
            "매입처별 재고 부족",
            "매입처별 부족예상",
            "매입처별 부족금액",
        ),
    },
    {
        "action": "품목별 재고부족현황",
        "service": "get_stock_shortage_result",
        "phrases": (
            "품목별 재고부족현황",
            "품목별부족현황",
            "품목별 재고 부족 현황",
            "재고부족현황",
            "재고 부족 현황",
            "품목별 재고부족",
            "품목별 재고 부족",
            "부족품목",
            "부족 품목",
            "부족현황",
            "부족 현황",
            "재고부족",
            "재고 부족",
        ),
    },
    {
        "action": "제약사별 매출 추세 분석 요약표",
        "service": "get_manufacturer_sales_trend_summary_result",
        "phrases": (
            "제약사별 매출 추세 분석 요약표",
            "제약사별 매출추세 분석 요약표",
            "제약사별 매출 추세 요약표",
            "제약사별 매출추세 요약표",
            "제약사별 매출 추세요약표",
            "제약사별 매출추세요약표",
            "제약사 매출 추세 요약표",
            "제조사별 매출 추세 분석 요약표",
            "제조사별 매출 추세 요약표",
            "제조사별 매출추세요약표",
        ),
    },
    {
        "action": "제약사별 매출 추세 분석",
        "service": "get_manufacturer_sales_trend_result",
        "phrases": (
            "제약사별 매출 추세 분석",
            "제약사별 매출추세 분석",
            "제약사별 매출 추세",
            "제약사별 매출추세",
            "제약사 매출 추세 분석",
            "제약사 매출추세 분석",
            "제조사별 매출 추세 분석",
            "제조사별 매출추세 분석",
            "제조사별 매출 추세",
            "제조사별 매출추세",
        ),
    },
    {
        "action": "영업사원별 매출 예상",
        "service": "get_salesperson_sales_forecast_result",
        "phrases": (
            "영업사원별 매출 예상",
            "영업사원별 매출예상",
            "영업사원별 매출예측",
            "담당자별 매출 예상",
            "담당자별 매출예상",
            "사원별 다음달 매출 예상",
            "사원별 매출 예상",
        ),
    },
    {
        "action": "지역별 매출 예상",
        "service": "get_region_sales_forecast_result",
        "phrases": (
            "지역별 매출 예상",
            "지역별 매출예상",
            "시도별 매출 예상",
            "시도별 매출예상",
            "시군구별 매출 예상",
            "시구군별 매출 예상",
        ),
    },
    {
        "action": "매출처별 매출 예상",
        "service": "get_customer_sales_forecast_result",
        "phrases": (
            "매출처별 매출 예상",
            "매출처별 매출예상",
            "거래처별 매출 예상",
            "거래처별 매출예상",
            "고객별 매출 예상",
            "고객별 매출예상",
        ),
    },
    {
        "action": "품목별 매출 예상",
        "service": "get_sales_forecast_result",
        "phrases": (
            "품목별 매출 예상",
            "품목별 매출예상",
            "품목별 판매 예상",
            "품목별 판매예상",
            "매출 예상",
            "매출예상",
            "예상매출",
        ),
    },
    {
        "action": "품목별 매출 추세 요약표",
        "service": "get_sales_trend_summary_result",
        "phrases": (
            "품목별 매출 추세 요약표",
            "품목별 매출추세 요약표",
            "품목별 매출 추세요약표",
            "품목별 매출추세요약표",
            "품목별 추세분석 요약표",
            "품목별 추세 분석 요약표",
            "품목별 추세분석 요약",
            "품목별 추세 분석 요약",
            "품목별추세분석요약표",
            "품목별추세분석요약",
            "품목별 추세 요약표",
            "품목별 추세요약표",
            "품목별추세요약표",
            "매출 추세 요약표",
            "매출추세 요약표",
            "매출 추세요약표",
            "매출추세요약표",
            "추세 요약표",
            "추세요약표",
            "매출 추세 요약",
            "매출추세 요약",
        ),
    },    
    {
        "action": "품목별 매출 추세 분석",
        "service": "get_sales_trend_result",
        "phrases": (
            "품목별 매출 추세 분석",
            "품목별 매출추세 분석",
            "품목별 추세 분석",
            "품목별 추세분석",
            "품목별추세분석",
            "품목별 매출 분석",
            "품목별 매출분석",
            "제품별 매출 분석",
            "제품별 매출분석",
            "품목별 매출 추세",
            "품목별 매출추세",
            "매출 추세 분석",
            "매출추세 분석",
            "매출 추세",
            "매출추세",
            "매출 추이",
            "매출추이",
            "품목별 매출",
        ),
    },
)


_ANALYTICS_TAIL_PATTERNS = (
    r"\s*매입처별\s*부족\s*예상.*$",
    r"\s*부족\s*품목.*$",
    r"\s*제품별\s*매출\s*분석.*$",
    r"\s*제품별\s*매출분석.*$",
    r"\s*품목별\s*추세\s*분석\s*요약표.*$",
    r"\s*품목별\s*추세분석\s*요약표.*$",
    r"\s*품목별\s*추세\s*분석\s*요약.*$",
    r"\s*품목별\s*추세분석\s*요약.*$",
    r"\s*품목별\s*매출\s*추세\s*요약표.*$",
    r"\s*품목별\s*매출추세\s*요약표.*$",
    r"\s*품목별\s*추세\s*분석.*$",
    r"\s*품목별\s*추세분석.*$",
    r"\s*품목별\s*매출\s*추세\s*분석.*$",
    r"\s*품목별\s*매출추세\s*분석.*$",
    r"\s*품목별\s*매출\s*추세.*$",
    r"\s*품목별\s*매출추세.*$",
    r"\s*품목별\s*매출\s*예상.*$",
    r"\s*품목별\s*매출예상.*$",
    r"\s*품목별\s*판매\s*예상.*$",
    r"\s*품목별\s*판매예상.*$",
    r"\s*제약사별\s*매출\s*추세\s*분석\s*요약표.*$",
    r"\s*제약사별\s*매출추세\s*분석\s*요약표.*$",
    r"\s*제약사별\s*매출\s*추세\s*요약표.*$",
    r"\s*제약사별\s*매출추세\s*요약표.*$",
    r"\s*제약사별\s*매출\s*추세.*$",
    r"\s*제약사별\s*매출추세.*$",
    r"\s*제조사별\s*매출\s*추세\s*분석\s*요약표.*$",
    r"\s*제조사별\s*매출추세\s*분석\s*요약표.*$",
    r"\s*제조사별\s*매출\s*추세\s*요약표.*$",
    r"\s*제조사별\s*매출추세\s*요약표.*$",
    r"\s*제조사별\s*매출\s*추세.*$",
    r"\s*제조사별\s*매출추세.*$",
    r"\s*품목별\s*재고\s*부족\s*현황.*$",
    r"\s*품목별\s*재고부족현황.*$",
    r"\s*품목별\s*재고\s*부족.*$",
    r"\s*품목별\s*재고부족.*$",
    r"\s*품목별\s*매출.*$",
    r"\s*품목별\s*매출\s*추세\s*요약표.*$",
    r"\s*품목별\s*매출\s*추세요약표.*$",
    r"\s*품목별\s*매출추세\s*요약표.*$",
    r"\s*품목별\s*매출추세요약표.*$",
    r"\s*품목별\s*추세\s*요약표.*$",
    r"\s*품목별\s*추세요약표.*$",    
    r"\s*매출\s*추세\s*요약표.*$",
    r"\s*매출추세\s*요약표.*$",
    r"\s*매출\s*추세\s*분석.*$",
    r"\s*매출추세\s*분석.*$",
    r"\s*매출\s*추세.*$",
    r"\s*매출추세.*$",
    r"\s*매출\s*예상.*$",
    r"\s*매출예상.*$",
    r"\s*예상매출.*$",
    r"\s*재고\s*부족\s*현황.*$",
    r"\s*재고부족현황.*$",
    r"\s*재고\s*부족.*$",
    r"\s*재고부족.*$",
    r"\s*부족\s*현황.*$",
    r"\s*부족현황.*$",
    
)


_ANALYTICS_GROUPING_TERMS: tuple[tuple[str, str, str], ...] = (
    ("manufacturer", "제약사", "제약사별"),
    ("manufacturer", "제조사", "제조사별"),
    ("customer", "매출처", "매출처별"),
    ("customer", "거래처", "거래처별"),
    ("customer", "고객", "고객별"),
    ("salesperson", "영업사원", "영업사원별"),
    ("salesperson", "담당자", "담당자별"),
    ("region", "지역", "지역별"),
    ("region", "지역", "지역"),
    ("region", "시도", "시도별"),
    ("region", "시군구", "시군구별"),
    ("purchase_vendor", "매입처", "매입처별"),
    ("order_vendor", "발주처", "발주처별"),
    ("supplier", "공급처", "공급처별"),
    ("product", "품목", "품목별"),
    ("product", "제품", "제품별"),
)

_ANALYTICS_METRIC_LABELS = {
    "sales_forecast": "매출 예상",
    "sales_trend": "매출 추세",
    "sales_trend_summary": "매출 추세 요약",
    "stock_shortage": "재고부족현황",
}


def _unregistered_grouped_sales_status(txt: str) -> tuple[str, str] | None:
    """Identify a grouped sales-status request without claiming a registered action."""
    compact = re.sub(r"\s+", "", str(txt or ""))
    if "매출현황" not in compact:
        return None
    for grouping, label, phrase in _ANALYTICS_GROUPING_TERMS:
        if not phrase.endswith("별") or f"{phrase}매출현황" not in compact:
            continue
        if ("sales_status", grouping) not in ANALYTICS_INTENT_ACTIONS:
            return grouping, label
    return None


def _unregistered_grouped_sales_budget(txt: str) -> tuple[str, str] | None:
    """Keep an unregistered sales budget distinct from a sales forecast."""
    compact = re.sub(r"\s+", "", str(txt or ""))
    for grouping, label, phrase in _ANALYTICS_GROUPING_TERMS:
        if phrase.endswith("별") and f"{phrase}매출예산" in compact:
            if ("sales_budget", grouping) not in ANALYTICS_INTENT_ACTIONS:
                return grouping, label
    return None


def _classify_analytics_metric_grouping(txt: str) -> Dict[str, str] | None:
    """Extract explicit Analytics metric and grouping without treating filters as groups."""
    compact = re.sub(r"\s+", "", str(txt or "").strip())
    if not compact:
        return None

    grouping = ""
    grouping_label = ""
    # A requested product grain wins over a manufacturer role used as a
    # filter (for example, "제약사 한미 품목별 매출예상").
    product_term = next(
        (
            (candidate_grouping, candidate_label)
            for candidate_grouping, candidate_label, grouping_phrase in _ANALYTICS_GROUPING_TERMS
            if candidate_grouping == "product" and grouping_phrase in compact
        ),
        None,
    )
    if product_term:
        grouping, grouping_label = product_term
    else:
        for candidate_grouping, candidate_label, grouping_phrase in _ANALYTICS_GROUPING_TERMS:
            if grouping_phrase in compact:
                grouping = candidate_grouping
                grouping_label = candidate_label
                break
    # Product/manufacturer trend actions share one axis x detail/summary
    # contract.  Once an explicit supported axis owns the phrase, ``매출`` may
    # be omitted without losing that axis to a broader fallback route.
    grouped_trend_shorthand = (
        "추세" in compact
        and grouping in {"product", "manufacturer"}
        and not any(domain in compact for domain in ("입고", "출고", "재고", "발주"))
    )
    if (
        "매출예상" in compact or "예상매출" in compact
        or (grouping == "salesperson" and "매출예측" in compact)
    ):
        metric = "sales_forecast"
    elif "매출추세" in compact or grouped_trend_shorthand:
        metric = "sales_trend_summary" if "요약" in compact else "sales_trend"
    elif "재고" in compact and "부족" in compact:
        metric = "stock_shortage"
    else:
        return None

    # "제약사 한미 매출예상" is a manufacturer-grain request even
    # without the suffix "별".  The actual name remains a filter only when
    # the user explicitly requested product grain above.
    if (
        not grouping
        and metric == "sales_forecast"
        and ("제약사" in compact or "제조사" in compact)
    ):
        grouping = "manufacturer"
        grouping_label = "제약사" if "제약사" in compact else "제조사"

    matrix_grouping = grouping
    requested_label = f"{grouping_label}별 {_ANALYTICS_METRIC_LABELS[metric]}" if grouping_label else ""

    return {
        "requested_metric": metric,
        "requested_grouping": grouping,
        "requested_grouping_label": grouping_label,
        "matrix_grouping": matrix_grouping,
        "requested_action_label": requested_label,
    }


def _analytics_grouping_guard(txt: str, resolved_action: str | None) -> Dict[str, str] | None:
    """Return an intent failure only for an explicit grouping that cannot run as resolved."""
    intent = _classify_analytics_metric_grouping(txt)
    if not intent or not intent["requested_grouping"]:
        return None

    supported_action = ANALYTICS_INTENT_ACTIONS.get(
        (intent["requested_metric"], intent["matrix_grouping"])
    )
    if not supported_action:
        return {
            **intent,
            "resolved_action": str(resolved_action or ""),
            "guard_status": "unsupported",
            "consistency_flag": "requested_grouping_unsupported",
        }
    if str(resolved_action or "") != supported_action:
        return {
            **intent,
            "resolved_action": str(resolved_action or ""),
            "guard_status": "routing_error",
            "consistency_flag": "requested_grouping_action_mismatch",
        }
    return None


def _analytics_grouping_guard_payload(
    *,
    text: str,
    guard: Dict[str, str],
) -> Dict[str, Any]:
    requested_action = str(guard.get("requested_action_label") or "요청한 집계")
    guard_status = str(guard.get("guard_status") or "unsupported")
    requested_metric = str(guard.get("requested_metric") or "")
    requested_grouping = str(guard.get("requested_grouping") or "")
    if guard_status == "routing_error":
        message = "요청한 집계와 실행 경로가 일치하지 않아 조회하지 않았습니다."
    elif requested_metric == "sales_forecast" and requested_grouping == "manufacturer":
        message = (
            "요청한 제조사 단위 매출 예상은 현재 지원되지 않습니다. "
            "요청과 다른 품목별 결과로 바꾸지 않고 조회를 중단했습니다."
        )
    else:
        message = "요청한 집계는 아직 지원되지 않습니다. 다른 집계 결과로 대신 조회하지 않았습니다."
    return {
        "final": True,
        "type": "text",
        "title": f"{requested_action} 안내",
        "action": requested_action,
        "data": message,
        "message": message,
        "meta": {
            "nlq": True,
            "nlq_query": text,
            "analysis_nlq": True,
            "analytics": True,
            "route": "analytics",
            "action": requested_action,
            "canonical_action": "",
            "requested_metric": requested_metric,
            "requested_grouping": requested_grouping,
            "resolved_action": guard["resolved_action"],
            "execution_status": guard_status,
            "intent_validation_status": "fail",
            "consistency_flags": [guard["consistency_flag"]],
            "result_status": guard_status,
            "source_call_count": 0,
            "llm_explanation_used": False,
            "llm_explanation_status": "disabled",
            "row_count": 0,
            "row_count_total": 0,
        },
    }


def _unsupported_analytics_metric_guard(txt: str) -> Dict[str, str] | None:
    """Block explicit analytical rankings that have no registered calculation."""
    compact = re.sub(r"\s+", "", str(txt or ""))
    if not compact or any(marker in compact for marker in ("현재표", "현재조회결과", "현재결과")):
        return None

    ranking_requested = any(marker in compact.lower() for marker in ("top", "상위", "하위", "가장", "순위"))
    product_axis = any(marker in compact for marker in ("제품", "품목", "제품군", "품목군"))

    grouping_only_manufacturer = (
        any(marker in compact for marker in ("제조사별", "제약사별"))
        and any(marker in compact for marker in ("집계", "분석", "요약"))
        # Do not preempt an existing domain expression such as "제약사별 입고추세".
        and not any(marker in compact for marker in ("매출", "입고", "출고", "재고", "추세"))
    )
    if grouping_only_manufacturer:
        return {
            "requested_metric": "",
            "requested_grouping": "manufacturer",
            "requested_action_label": "제조사별 집계",
            "resolved_action": "",
            "guard_status": "unsupported",
            "consistency_flag": "unregistered_analytics_metric",
        }

    if ranking_requested and product_axis and "재고회전율" in compact:
        return {
            "requested_metric": "inventory_turnover",
            "requested_grouping": "product_group" if any(marker in compact for marker in ("제품군", "품목군")) else "product",
            "requested_action_label": "재고회전율 순위",
            "resolved_action": "",
            "guard_status": "unsupported",
            "consistency_flag": "unregistered_analytics_metric",
        }

    has_month_comparison = any(marker in compact for marker in ("지난달", "전월")) and "대비" in compact
    has_sales_change = "매출" in compact and any(
        marker in compact for marker in ("상승", "하락", "증가", "감소", "증감", "오른", "내린")
    )
    if ranking_requested and has_month_comparison and has_sales_change:
        return {
            "requested_metric": "month_over_month_sales_change",
            "requested_grouping": "product",
            "requested_action_label": "전월 대비 품목별 매출 증감 순위",
            "resolved_action": "",
            "guard_status": "unsupported",
            "consistency_flag": "unregistered_analytics_metric",
        }
    return None


def _is_stock_shortage_explanation_request(txt: str) -> bool:
    """Keep policy/criterion questions off the stock-shortage query route."""
    compact = re.sub(r"\s+", "", str(txt or ""))
    if "재고부족" not in compact:
        return False
    explanation_markers = ("기준", "판단", "계산", "산정", "뭐야", "무엇", "설명", "어떻게")
    if not any(marker in compact for marker in explanation_markers):
        return False
    query_markers = ("조회", "보여", "목록", "리스트", "현황", "품목", "제품", "이번달", "이번달")
    return not any(marker in compact for marker in query_markers)


def is_general_writing_request(txt: str) -> bool:
    """Classify standalone document-writing requests before ERP routing."""
    compact = re.sub(r"\s+", "", str(txt or ""))
    if not compact:
        return False
    writing_subjects = ("이메일", "메일", "안내문", "소개문", "초안", "문안")
    writing_verbs = ("작성", "만들어", "써줘", "작성해", "만들어줘")
    return any(marker in compact for marker in writing_subjects) and any(
        marker in compact for marker in writing_verbs
    )


def _is_general_explanation_request(txt: str) -> bool:
    """Keep workflow and calculation explanations out of master/NLQ lookup routes."""
    compact = re.sub(r"\s+", "", str(txt or ""))
    if not compact:
        return False

    # Writing requests can include master words such as 거래처 or 제품, but
    # they are not ERP lookup requests. Keep this semantic boundary shared so
    # document-writing prompts do not become master query candidates.
    if is_general_writing_request(compact):
        return True

    explanation_markers = (
        "어떻게",
        "동작",
        "구조",
        "계산방식",
        "계산방법",
        "계산식",
        "산정방식",
        "산정방법",
        "원리",
        "얼마나알고",
    )
    if not any(marker in compact for marker in explanation_markers):
        return False

    # Explicit lookup commands remain master/transaction requests even when
    # their entity names happen to include a workflow-related word.
    lookup_markers = (
        "조회",
        "검색",
        "목록",
        "리스트",
        "코드조회",
        "코드목록",
        "상위",
        "top",
    )
    return not any(marker in compact.lower() for marker in lookup_markers)


def _resolve_analytics_registered_phrase_action(txt: str) -> str | None:
    """Match only phrases explicitly registered for an Analytics action."""
    text = str(txt or "").strip()
    compact = re.sub(r"\s+", "", text)
    for spec in _ANALYTICS_ACTION_SPECS:
        for phrase in spec["phrases"]:
            phrase = str(phrase or "").strip()
            if phrase and (phrase in text or re.sub(r"\s+", "", phrase) in compact):
                return str(spec["action"])
    return None


def _resolve_analytics_action(txt: str) -> str | None:
    """
    분석/KPI 문장에서 실행할 action을 결정한다.

    순서가 중요하다.
    - 재고부족현황
    - 매출 예상
    - 매출 추세 요약표
    - 매출 추세 분석

    보강:
    - 사용자가 '추세요약표', '매출추세요약표'처럼 붙여 쓰는 경우가 많으므로
      원문 비교와 공백 제거 비교를 같이 수행한다.
    """
    t = (txt or "").strip()
    if not t:
        return None
    if _is_stock_shortage_explanation_request(t):
        return None

    compact_t = re.sub(r"\s+", "", t)
    # Broad legacy aliases such as "부족현황" and "추세요약" belong to
    # Analytics only when their business metric is explicit.  Otherwise an
    # inbound/outbound/order question could be replaced by a product analysis.
    trend_judge = _extract_analytics_trend_judge(t)
    allows_sales_data_shortage = trend_judge == "자료부족" and "매출" in compact_t
    explicit_intent = _classify_analytics_metric_grouping(t)
    grouped_sales_trend_shorthand = bool(
        explicit_intent
        and explicit_intent.get("requested_metric") in {"sales_trend", "sales_trend_summary"}
        and explicit_intent.get("requested_grouping") in {"product", "manufacturer"}
    )
    stock_shortage_shorthand = any(
        phrase in compact_t for phrase in ("품목별부족현황", "매입처별부족예상", "부족품목")
    )
    if ("추세" in compact_t and "매출" not in compact_t and not grouped_sales_trend_shorthand) or (
        "부족" in compact_t
        and "재고" not in compact_t
        and not allows_sales_data_shortage
        and not stock_shortage_shorthand
    ):
        return None
    if explicit_intent and explicit_intent["requested_grouping"]:
        supported_action = ANALYTICS_INTENT_ACTIONS.get(
            (explicit_intent["requested_metric"], explicit_intent["matrix_grouping"])
        )
        if supported_action:
            return supported_action

    return _resolve_analytics_registered_phrase_action(t)

def _looks_like_analytics_nlq(txt: str) -> bool:
    """
    분석/KPI NLQ 여부.
    별도 signal word를 중복 관리하지 않고 action 판정으로 일원화한다.
    """
    if _is_stock_shortage_explanation_request(txt):
        return False
    return _resolve_analytics_action(txt) is not None or _classify_analytics_metric_grouping(txt) is not None


_CODES_MASTER_INTENT_WORDS = (
    "업무코드", "코드마스터", "그룹코드", "상세코드", "항목코드",
    "코드종류", "코드종류명", "코드명", "한글명",
)


def _is_explicit_codes_master_intent(txt: str) -> bool:
    """Return whether an explicit business-code request owns route precedence."""
    normalized = keyboard_fix(str(txt or "").strip())
    return bool(normalized) and any(word in normalized for word in _CODES_MASTER_INTENT_WORDS)


def _registered_detail_titles():
    from app.sims.meta.erp_table_feature_registry import ORDER_INBOUND_COMPARISON as comparison
    from app.services.erp_table_nlq import _LEDGER_ACTIONS
    from app.services.vendor_balance_nlq import TITLES
    from app.sims.meta.rddbc_payment_meta import ACTION_TITLES
    from app.services.vendor_turnover_report import TITLES as TURNOVER_TITLES
    return {**ACTION_TITLES, **_LEDGER_ACTIONS, **TITLES, **TURNOVER_TITLES,
            comparison.table_key: comparison.actions[0].action,
            "balance_unspecified": "잔고내역서 조회 안내", "turnover_unspecified": "회전일보고서 조회 안내"}


def _registered_detail_request(text, state, room):
    from app.services.order_inbound_comparison_nlq import match_comparison
    if match_comparison(text):
        return "order_inbound_comparison", text, {}
    from app.services.payment_nlq import is_detail_edit, match_payment, revision
    from app.services.erp_table_nlq import ledger_mode_edit, match_ledger_nlq
    from app.services.vendor_balance_nlq import condition_edit, match_balance
    from app.services.vendor_turnover_nlq import match_turnover
    TITLES = _registered_detail_titles()

    turnover = match_turnover(text)
    if turnover:
        return turnover, text, {}

    pending = (state or {}).get("__sims_registered_pick")
    if pending and (
        re.fullmatch(r"[1-9]\d{0,3}(?:\s*번(?:\s*(?:선택|조회))?)?", text)
        or _is_pending_pick_cancel_text(text)
    ):
        return pending["table"], text, {"pick": pending}
    update = revision(text)
    if update is None:
        update = ledger_mode_edit(text)
    active = (state or {}).get("__sims_current_table_source_action")
    if condition_edit(text) and (active in ("매출처 잔고내역서", "매입처 잔고내역서")
                                or pending and pending["table"].endswith("_balance")):
        update = text
    if pending and pending["table"].endswith("_balance") and update is not None and not pending.get("resolved_once"):
        return pending["table"], text, {"pending_edit": pending}
    if (active in ("매출처 잔고내역서", "매입처 잔고내역서")
            and not re.search("매출|매입", text) and match_balance(text) == "balance_unspecified"):
        update = text
    if (update is None and active in ("매출처 잔고내역서", "매입처 잔고내역서")
            and not re.search(r"현재\s*표|원장|입출금\s*조회|재고|분석|어음|담보", text)
            and not match_balance(text) and re.fullmatch(
                r"(?:(?:지난달|이번\s*달|담당자|모든\s*담당자|거래처종류|전체\s*거래처종류).*(?:해줘|바꿔줘|없애줘)|\S+도\s*포함해줘|\S+만\s*보여줘)", text)):
        update = text
    if pending and update is not None and not pending.get("resolved_once"):
        return None
    if update is not None and state is not None:
        key = state.get("__sims_current_table_source_key")
        previous = (state.get("__sims_export_table_provenance_by_key") or {}).get(
            key, {}
        )
        latest_nlq = next((msg for msg in reversed((room or {}).get("messages") or [])
                           if isinstance(msg, dict) and msg.get("role") == "assistant"
                           and (msg.get("meta") or {}).get("nlq")), {})
        latest_meta = latest_nlq.get("meta") or {}
        if (latest_nlq.get("action") != previous.get("action")
                and latest_meta.get("result_status") in {"candidate_required", "input_required", "selection_required"}):
            return None
        explicit = match_balance(text) or match_ledger_nlq(text) or match_payment(text)
        if (
            key
            and previous.get("revision_params") is not None
            and previous.get("query_scope")
            and room
            and str(room.get("id") or "")
            == str(state.get("current_room") or "")
            == previous.get("room_id")
            and previous.get("action")
            == state.get("__sims_current_table_source_action")
            and previous.get("full_source_verified") is True
            and previous.get("query_scope")
            and key in (state.get("__sims_export_tables_by_key") or {})
        ):
            for table, title in TITLES.items():
                if previous.get("action") == title and (
                    not explicit or explicit == table or explicit == "balance_unspecified" and table.endswith("_balance")
                ):
                    return (
                        (table, update, previous)
                        if explicit or table.endswith(("_ledger", "_balance", "_turnover")) or is_detail_edit(table, update)
                        else None
                    )
        # A condition edit must not silently become an unfiltered new query.
        return (explicit, "", {}) if explicit else None
    table = match_balance(text) or match_ledger_nlq(text) or match_payment(text)
    return (table, text, {}) if table else None


def _make_nlq_trace(logger, txt, trace_request_id, *, private=False):
    trace_started = time.perf_counter()

    def _trace_safe_params(trace_params: Dict[str, Any]) -> Dict[str, Any]:
        """Keep trace diagnostics useful without serializing raw entity values."""
        safe: Dict[str, Any] = {}
        for key in ("as_of", "date_from", "date_to", "month_from", "month_to", "top_n", "stock_mode", "source_mode", "io_gu_list"):
            value = trace_params.get(key)
            if isinstance(value, (list, tuple, set)):
                safe[f"{key}_count"] = len(value)
            elif value not in (None, ""):
                safe[key] = value
        if private and trace_params.get("date_role"):
            safe["date_role"] = trace_params["date_role"]
        return safe

    def _trace(
        stage: str,
        *,
        trace_action: str = "",
        trace_params: Dict[str, Any] | None = None,
        result_status: str = "",
        rows: int | None = None,
        error: BaseException | None = None,
        source_stage: str = "",
        source_call_count: int | None = None,
        source_connection_attempts: int | None = None,
    ) -> None:
        level = logging.DEBUG if stage == "query" else logging.INFO
        if result_status == "permission_denied":
            level = logging.WARNING
        elif result_status not in {"input_required", "candidate_required"} and (error is not None or stage == "error"):
            level = logging.ERROR
        if not logger.isEnabledFor(level):
            return
        current_params = trace_params if isinstance(trace_params, dict) else {}
        extracted_name = str(current_params.get("nlq_unlabeled_name") or "").strip()
        search_fields = sorted(current_params.get("filters", {})) if private else _io_nlq_log_search_fields(trace_action, current_params)
        error_text = "" if private else str(error or "")
        error_number_match = re.search(r"\b(1205|[A-Z]{2,5}\d{3,5})\b", error_text)
        safe_error_number = getattr(error, "sql_error_number", "") or (error_number_match.group(1) if error_number_match else "")
        logger.log(level,
            "[nlq.trace.%s] request_id=%s question=%r action=%r extracted_name=%r "
            "search_mode=%s search_fields=%s date_from=%s date_to=%s safe_params=%s "
            "stage=%s rows=%s result_status=%s error_class=%s sql_error_number=%s "
            "source_call_count=%s elapsed_ms=%s total_elapsed_ms=%s sqlstate=%s authorization_stage=%s authorization_reason=%s source_connection_attempts=%s",
            stage, trace_request_id, txt, trace_action, extracted_name,
            "unlabeled_or" if extracted_name else "labeled_or_none", search_fields,
            current_params.get("date_from") or "", current_params.get("date_to") or "",
            _trace_safe_params(current_params), source_stage, rows, result_status,
            getattr(error, "error_class", type(error).__name__) if error is not None else "",
            safe_error_number,
            source_call_count,
            int((time.perf_counter() - trace_started) * 1000),
            int((time.perf_counter() - trace_started) * 1000),
            getattr(error, "sqlstate", ""),
            getattr(error, "authorization_stage", ""),
            getattr(error, "authorization_reason", ""),
            source_connection_attempts,
        )
    return _trace


def _run_registered_detail(request, room, state):
    from app.services.datetime_tool import operating_now
    from app.services.erp_table_query_service import observe_detail_query, query_scope, scoped_vendor_options
    from app.services.erp_table_nlq import resolve_registered_erp_table_nlq
    from app.sims.meta.erp_table_feature_registry import (
        get_action_spec,
        resolve_dotted_callable,
    )
    from app.ui.chat_middleware import push_sims_result_to_chat
    from app.ui.current_table_followups.generic import _exact_role_result

    table, phrase, previous = request
    TITLES = _registered_detail_titles()
    if table in {"balance_unspecified", "turnover_unspecified"}:
        push_sims_result_to_chat(dict(action="조회 안내", final=True, type="text",
            data=("매출처 회전일과 매입처 회전일 중 어느 쪽인지 지정해 주세요." if table == "turnover_unspecified"
                  else "매출처 잔고와 매입처 잔고 중 어느 쪽인지 지정해 주세요."),
            meta={"nlq": True, "result_status": "input_required", "source_call_count": 0}), "조회 안내")
        return True
    calls, connections, params, phase = 0, 0, {}, "ownership"
    condition_hint = ""
    trace_id = uuid.uuid4().hex
    emit = _make_nlq_trace(logging.getLogger("ssai"), "", trace_id, private=True)

    def trace(event, **kw):
        emit(event, trace_action=TITLES[table], trace_params=params,
             source_stage=phase, source_call_count=calls, source_connection_attempts=connections, **kw)

    def observe(stage):
        nonlocal calls, connections, phase
        phase = stage
        if stage == "source_connect":
            connections += 1
        if stage == "execute":
            calls += 1
            trace("query")

    trace("start")
    room_id = str(room.get("id") or "")
    picked = state.get("__sims_registered_pick") if table.endswith(("_ledger", "_balance")) and previous.get("pick") else state.pop("__sims_registered_pick", None)
    try:
        if not room_id or room_id != str(state.get("current_room") or ""):
            raise PermissionError
        feature, action = get_action_spec(TITLES[table])
        if previous.get("pending_edit"):
            from app.services.vendor_balance_nlq import parse_balance
            pending = previous["pending_edit"]
            if pending["room_id"] != room_id:
                raise PermissionError
            query_scope(feature.required_permission, expected=pending["query_scope"])
            revised = parse_balance(phrase, table, today=operating_now().date(),
                                    previous=pending["plan"]["params"])
            if revised["lookups"] or revised["params"]["filters"] != pending["plan"]["params"]["filters"]:
                raise ValueError("후보 선택 전에는 기간만 변경할 수 있습니다.")
            pending["plan"] = dict(pending["plan"], params=revised["params"])
            state["__sims_registered_pick"] = pending
            push_sims_result_to_chat(dict(action="조회 안내", type="text", final=True,
                data="조회기간을 변경했습니다. 기존 거래처 후보 번호를 선택해 주세요.",
                meta={"nlq": True, "result_status": "candidate_required", "source_call_count": 0}), "조회 안내")
            return True
        if previous.get("pick"):
            if (
                not picked
                or picked is not previous["pick"]
                or picked["room_id"] != room_id
                or picked["source_key"] != state.get("__sims_current_table_source_key")
            ):
                raise PermissionError
            scope = query_scope(
                feature.required_permission, expected=picked["query_scope"]
            )
            if _is_pending_pick_cancel_text(phrase):
                state.pop("__sims_registered_pick", None)
                trace("finish", result_status="cancelled")
                push_sims_result_to_chat(
                    dict(
                        action="조회 안내",
                        final=True,
                        type="text",
                        data="거래처 선택을 취소했습니다.",
                        meta={
                            "result_status": "input_required",
                            "source_call_count": 0,
                        },
                    ),
                    "조회 안내",
                )
                return True
            index = _extract_pending_product_choice_index(phrase)
            if not index or index > len(picked["codes"]):
                raise ValueError("후보 번호를 확인해 주세요.")
            plan = picked["plan"]
            filters = dict(plan["params"]["filters"])
            filters.pop("vendor_name", None)
            filters["vendor_cd"] = picked["codes"][index - 1]
            plan = dict(plan, params=dict(plan["params"], filters=filters))
        else:
            phase = "parse"
            want_pick = table != "order_inbound_comparison" and bool(re.search(r"\s거래처\s*후보선택$", phrase))
            if want_pick:
                phrase = re.sub(r"\s거래처\s*후보선택$", "", phrase)
            plan = resolve_registered_erp_table_nlq(
                phrase,
                today=operating_now().date(),
                detail_table=table,
                previous_params=previous.get("revision_params"),
            )
            if not plan or "params" not in plan:
                condition_hint = (plan or {}).get("condition_hint", "")
                raise ValueError("조건을 확인해 주세요.")
            params = plan["params"]
            if table.endswith("_ledger") and (
                plan.get("candidate_filters") or
                (params["filters"].get("vendor_name") and not params["filters"].get("vendor_cd"))
            ):
                want_pick = True
            trace("parsed")
            phase = "authorization"
            with observe_detail_query(observe, request_id=trace_id):
                scope = query_scope(
                    feature.required_permission, expected=previous.get("query_scope")
                )
            _clear_pending_product_pick(state)
            if table == "order_inbound_comparison":
                from app.services.order_inbound_comparison_nlq import resolve_conditions
                phase = "candidate"
                condition_hint = resolve_conditions(plan, scope)
                if condition_hint:
                    raise ValueError("비교 조건 확인 필요")
            if table.endswith(("_balance", "_turnover")):
                from app.services.vendor_balance_nlq import resolve_entities
                phase = "candidate"
                resolve_entities(plan, table.split("_")[0], scope)
                want_pick = bool(plan.get("vendor_candidate"))
            if want_pick:
                phase = "candidate"
                filters = plan["params"]["filters"]
                if table.endswith(("_ledger", "_balance")):
                    options = scoped_vendor_options(
                        filters.get("vendor_name", ""), scope,
                        code=filters.get("vendor_cd", ""),
                        vendor_scope=table.split("_")[0],
                        include_details=True,
                        **plan.get("candidate_filters", {}),
                    )
                else:
                    if not filters.get("vendor_name") or filters.get("vendor_cd"):
                        raise ValueError("거래처명을 지정해 주세요.")
                    options = scoped_vendor_options(filters["vendor_name"], scope)
                if table.endswith(("_ledger", "_balance")) and len(options) == 1:
                    filters["vendor_cd"] = options[0]["거래처코드"]
                    filters.pop("vendor_name", None)
                    want_pick = False
                else:
                    want_pick = True
            if want_pick:
                if table.endswith(("_ledger", "_balance")) and options:
                    candidate_df = pd.DataFrame(options)
                    candidate_df.insert(0, "번호", range(1, len(candidate_df) + 1))
                else:
                    candidate_df = pd.DataFrame()
                msg = (
                    f"거래처 후보 {len(options):,}건입니다. 번호를 선택하거나 취소해 주세요."
                    if options else "일치하는 거래처 후보가 없습니다."
                )
                receipt = push_sims_result_to_chat(
                    dict(
                        action=action.action,
                        title=action.action,
                        type="table" if not candidate_df.empty else "text",
                        final=True,
                        data=candidate_df if not candidate_df.empty else msg,
                        df=candidate_df if not candidate_df.empty else None,
                        df_display=candidate_df if not candidate_df.empty else None,
                        message=msg,
                        meta={
                            "query_scope": scope,
                            "source_room_id": room_id,
                            "result_status": "candidate_required"
                            if options
                            else "not_found",
                            "nlq": True,
                            "source_call_count": 0,
                            "candidate_call_count": 1,
                            "candidate_table": not candidate_df.empty,
                            "candidate_count": len(options),
                            "row_count": len(candidate_df),
                            "row_count_total": len(candidate_df),
                            "_force_push": True,
                        },
                    ),
                    action.action,
                )
                if options and receipt and state.get("__sims_last_msg_id"):
                    state["__sims_registered_pick"] = dict(
                        table=table,
                        plan=plan,
                        query_scope=scope,
                        room_id=room_id,
                        message_id=state["__sims_last_msg_id"],
                        codes=[row["거래처코드"] for row in options] if table.endswith(("_ledger", "_balance")) else [c for c, _ in options],
                        source_key=state.get("__sims_current_table_source_key"),
                    )
                trace("finish", result_status="candidate_required" if options else "not_found")
                return True
        params = plan["params"]
        phase = "service"
        reused = None
        if table.endswith("_balance") and previous.get("revision_params"):
            from app.services.vendor_balance_nlq import narrow_snapshot
            prior = (state.get("__sims_export_tables_by_key") or {}).get(state.get("__sims_current_table_source_key"))
            reused = narrow_snapshot(prior, previous["revision_params"], params)
        if reused is not None:
            from app.services import vendor_balance
            source = vendor_balance.build_view_result(table.split("_")[0],
                reused.rename(columns={"매출금액": "합계금액", "매입금액": "합계금액",
                                       "입금합계": "입출금합계", "출금합계": "입출금합계"}),
                params, expected_scope=scope, room_id=room_id, effective_source=True)
        else:
            with observe_detail_query(observe, request_id=trace_id):
                source = resolve_dotted_callable(action.service_function)(
                    params, expected_scope=scope
                )
        phase = "verify_source"
        meta = source["meta"]
        if table == "order_inbound_comparison" and plan.get("dc_first"):
            from app.services.order_inbound_comparison import DC_PRIORITY
            meta["display_priority"] = DC_PRIORITY
        if (
            meta.get("query_scope") != scope
            or meta.get("full_source_verified") is not True
        ):
            raise PermissionError
        # The comparison panel intentionally omits df on a verified empty result.
        if (table == "order_inbound_comparison" and "df" not in source
                and meta.get("result_status") == "no_data" and meta["row_count_total"] == 0):
            source["df"] = pd.DataFrame()
        full = source["df"]
        if len(full) != meta["row_count_total"]:
            raise ValueError("전체 원본 건수를 확인할 수 없습니다.")
        meta.update(
            nlq=True,
            route="io",
            canonical_action=action.action,
            parsed_action=action.action,
            source_call_count=calls,
            source_connection_attempts=connections,
            nlq_trace_request_id=trace_id,
            period_policy=plan["period_policy"],
            room_id=room_id,
            source_room_id=room_id,
            _force_push=True,
            table_key="sims_" + uuid.uuid4().hex,
        )
        result = source
        detail_source = source.pop("_turnover_detail_source", source)
        if table.endswith("_turnover"):
            detail_source["meta"].update(nlq=True, source_call_count=calls)
        initial_balance_source = source if table.endswith("_balance") else None
        if table.endswith("_balance"):
            meta["source_call_count"] = 0 if reused is not None else 1
            meta["erp_physical_reads"] = (meta.get("balance_audit") or {}).get("physical_reads")
            source["params"] = dict(params, display=plan.get("display", {}))
            if plan.get("display"):
                from app.services.vendor_balance_nlq import project
                result = project(table.split("_")[0], full, {**params, "balance_basis": "장부"},
                                 plan["display"], scope, room_id)
                result["meta"] = {**meta, **result["meta"], "balance_audit": meta.get("balance_audit", {}),
                                  "source_aggregate": True,
                                  "source_table_key": meta["table_key"], "table_key": "sims_" + uuid.uuid4().hex}
                from app.services.vendor_balance_nlq import effective_detail
                source = effective_detail(result, source, table.split("_")[0], scope, room_id)
                result["meta"]["source_table_key"] = source["meta"]["table_key"]
        op = plan["operation"]
        if op and len(full):
            phase = "aggregate"
            stats = {}
            frame, roles, amounts = _exact_role_result(
                full,
                op,
                10,
                meta["analysis_roles"],
                statistics=stats,
                separate_directions=plan["params"]["direction"] == "all",
            )
            n = len(frame)
            shown = frame.head(len(source["df_display"])).copy()
            summary = (
                f"{meta['query_summary']} / 원본 {len(full):,}건 / {op}: {stats['before_rank']:,}건 중 {n:,}건"
                " / 다운로드·분석: 집계 결과, 현재표: 상세 원본"
            )
            derived = dict(
                meta,
                table_key="sims_" + uuid.uuid4().hex,
                source_table_key=meta["table_key"],
                source_aggregate=True,
                analysis_roles=roles,
                exact_columns=amounts,
                row_count=n,
                row_count_total=n,
                export_row_count=n,
                displayed_rows=len(shown),
                row_count_display=len(shown),
                source_row_count=len(full),
                summary_md=summary,
                query_summary=summary,
                result_status="success" if n else "no_data",
            )
            for field in ("integer_columns", "pinned_columns", "date_columns"):
                derived[field] = [col for col in meta[field] if col in frame]
            derived["integer_columns"] += [col for col in frame if col.endswith("건수")]
            result = dict(
                action=action.action,
                title=action.action,
                final=True,
                params=plan["params"],
                df=frame,
                df_display=shown,
                columns=list(frame),
                records=shown.to_dict("records"),
                message=summary,
                meta=derived,
            )
        phase = "delivery"
        query_scope(feature.required_permission, expected=scope)
        if room_id != str(state.get("current_room") or ""):
            raise PermissionError
        if (
            push_sims_result_to_chat(result, action.action, detail_source=detail_source if table.endswith("_turnover") else source,
                                     raise_on_verification_error=True)
            is None
        ):
            raise PermissionError
        if initial_balance_source is not None and initial_balance_source is not source:
            from app.ui.chat_middleware import _stash_sims_export_provenance
            initial_key = initial_balance_source["meta"]["table_key"]
            for store in ("sims_export_tables", "__sims_export_tables_by_key"):
                state.setdefault(store, {})[initial_key] = initial_balance_source["df"]
            _stash_sims_export_provenance(initial_key, initial_balance_source["df"],
                                         initial_balance_source, initial_balance_source["meta"])
        if previous.get("pick") and picked and table.endswith(("_ledger", "_balance")):
            picked["source_key"] = state.get("__sims_current_table_source_key")
            picked["resolved_once"] = True
        trace("finish", rows=len(result["df"]), result_status="success" if len(full) else "no_data")
    except (ValueError, PermissionError) as exc:
        if isinstance(exc, PermissionError):
            state.pop("__sims_registered_pick", None)
        status = ("permission_denied" if isinstance(exc, PermissionError) else
                  "input_required" if phase in {"ownership", "parse", "candidate"} else "query_error")
        trace("error", error=exc, result_status=status)
        msg = (
            "권한 또는 조회 세션을 확인해 주세요."
            if isinstance(exc, PermissionError)
            else condition_hint or "업무·조회조건·집계 기준 또는 조회 범위를 확인해 주세요."
        )
        push_sims_result_to_chat(
            dict(
                action="조회 안내",
                type="text",
                final=True,
                data=msg,
                message=msg,
                meta={
                    "nlq": True,
                    "_force_push": True,
                    "result_status": status,
                    "nlq_trace_request_id": trace_id,
                    "source_call_count": calls,
                    "source_connection_attempts": connections,
                    "authorization_stage": getattr(exc, "authorization_stage", ""),
                    "authorization_reason": getattr(exc, "authorization_reason", ""),
                },
            ),
            "조회 안내",
        )
    except Exception as exc:
        from app.services.external_api_management import SessionVerificationError
        from app.services.erp_table_query_service import BoundSelectError
        status = "timeout" if getattr(exc, "sqlstate", "") in {"HYT00", "HYT01"} else "error"
        trace("error", error=exc, result_status=status)
        message = "조회 처리 중 오류가 발생했습니다."
        if isinstance(exc, (SessionVerificationError, BoundSelectError)):
            message = str(exc)
            if status == "timeout":
                target = "권한 확인" if isinstance(exc, SessionVerificationError) else "ERP 조회"
                message = f"{target} 응답 시간이 초과되었습니다. 연결 상태를 확인해 주세요."
        push_sims_result_to_chat(
            dict(
                action="조회 안내",
                type="text",
                final=True,
                data=message,
                meta={
                    "nlq": True,
                    "_force_push": True,
                    "result_status": status,
                    "nlq_trace_request_id": trace_id,
                    "error_class": getattr(exc, "error_class", type(exc).__name__),
                    "sql_error_number": getattr(exc, "sql_error_number", None),
                    "source_call_count": calls,
                    "source_connection_attempts": connections,
                    "sqlstate": getattr(exc, "sqlstate", ""),
                    "authorization_stage": getattr(exc, "authorization_stage", ""),
                    "authorization_reason": getattr(exc, "authorization_reason", ""),
                },
            ),
            "조회 안내",
        )
    return True


def resolve_new_sims_nlq_candidate(txt: str, *, session_state=None, room=None) -> Dict[str, str] | None:
    """Resolve a new SIMS action without executing a service or DB query.

    The chat entrypoint uses this only to distinguish a fresh SIMS/NLQ request
    from a current-table follow-up.  Execution remains owned by
    :func:`try_handle_nlq`.
    """
    normalized = keyboard_fix(str(txt or "").strip())
    if not normalized:
        return None
    if _unregistered_grouped_sales_status(normalized) or _unregistered_grouped_sales_budget(normalized):
        return None
    from app.services.erp_table_nlq import is_order_calculation_request
    if is_order_calculation_request(normalized):
        return {"route": "io", "action": "발주 계산"}
    if looks_like_pasted_formatted_content(normalized):
        return None
    if _is_stock_shortage_explanation_request(normalized):
        return None
    if _is_general_explanation_request(normalized):
        return None
    registered = _registered_detail_request(normalized, session_state, room)
    if registered:
        return {"route": "io", "action": _registered_detail_titles()[registered[0]]}

    # Mirror the deterministic codes-first boundary used at execution time.
    # The final code action is chosen only by the handler; this candidate is
    # intentionally a route hint, not a completed-action audit record.
    if _is_explicit_codes_master_intent(normalized):
        return {"route": "master", "action": "업무코드 조회"}

    # A fresh user-list request owns its table even when it contains a stock
    # location filter and a previous SIMS table is available.
    if re.search(r"사용자\s*(?:목록|조회|검색)", normalized):
        return {"route": "users", "action": "사용자목록 + 부서명"}

    dashboard_action = _resolve_dashboard_nlq_action(normalized)
    if dashboard_action:
        return {"route": "dashboard", "action": dashboard_action}

    analytics_action = _resolve_analytics_action(normalized)
    unsupported_metric = _unsupported_analytics_metric_guard(normalized)
    if unsupported_metric and not analytics_action:
        return {"route": "analytics", "action": "analytics_metric_unsupported"}
    analytics_guard = _analytics_grouping_guard(normalized, analytics_action)
    if analytics_guard:
        return {"route": "analytics", "action": f"analytics_grouping_{analytics_guard['guard_status']}"}
    if analytics_action:
        return {"route": "analytics", "action": str(analytics_action)}

    try:
        from app.services.io_nlq import (
            resolve_io_nlq,
            resolve_unlabeled_io_entity_condition,
        )

        io_input = _append_lookup_verb_for_io(_normalize_io_action_spacing(normalized))
        parsed = resolve_io_nlq(io_input)
    except Exception:
        return None

    action = str((parsed or {}).get("action") or "").strip()
    if action:
        return {"route": "io", "action": action}

    # The chat entrypoint uses this non-executing candidate to keep a new
    # vendor-master lookup from being mistaken for a current-table follow-up.
    # Reuse the same boundary as the real vendors-first route so it never
    # steals transaction/detail requests.
    if _should_try_vendors_before_goods(normalized):
        return {"route": "vendors", "action": "거래처 목록"}
    return None


def _last_day_yyyymm(yyyymm: str) -> str:
    s = re.sub(r"[^0-9]", "", str(yyyymm or ""))
    if len(s) < 6:
        return ""

    try:
        y = int(s[:4])
        m = int(s[4:6])
    except Exception:
        return ""

    if not (1 <= m <= 12):
        return ""

    if m == 12:
        nxt = dt.date(y + 1, 1, 1)
    else:
        nxt = dt.date(y, m + 1, 1)

    return (nxt - dt.timedelta(days=1)).strftime("%Y%m%d")


def _extract_analytics_year_range(txt: str) -> Dict[str, str]:
    """
    분석/KPI 기간 해석.

    지원:
    - 2025년
    - 2025
    - 2025~2026
    - 2025년부터 2026년까지

    YYYYMM / YYYYMMDD와 충돌하지 않도록 4자리 연도만 본다.
    """
    t = str(txt or "")
    out: Dict[str, str] = {}

    m = re.search(
        r"(?<!\d)(20\d{2})\s*년?\s*(?:~|-|부터|에서)\s*(20\d{2})\s*년?\s*(?:까지)?(?!\d)",
        t,
    )
    if m:
        y1, y2 = m.group(1), m.group(2)
        out["month_from"] = f"{y1}01"
        out["month_to"] = f"{y2}12"
        out["date_from"] = f"{y1}0101"
        out["date_to"] = f"{y2}1231"
        out["_year_month_range_applied"] = "Y"
        return out

    singles = re.findall(r"(?<!\d)(20\d{2})\s*년?(?!\d)", t)
    singles = list(dict.fromkeys(singles))

    if len(singles) == 1:
        y = singles[0]
        out["month_from"] = f"{y}01"
        out["month_to"] = f"{y}12"
        out["date_from"] = f"{y}0101"
        out["date_to"] = f"{y}1231"
        out["_year_month_range_applied"] = "Y"

    return out


def _apply_analytics_period_defaults(params: Dict[str, Any], txt: str) -> Dict[str, Any]:
    """
    분석/KPI 기간 기본값 보정.

    우선순위:
    1. io_nlq.extract_params()가 잡은 date_from/date_to
    2. io_nlq.extract_params()가 잡은 month_from/month_to
    3. 2025년 같은 연도 표현
    4. 없으면 공통 NLQ 기간 정책에 위임
    """
    out = dict(params or {})

    date_from = str(out.get("date_from") or "").strip()
    date_to = str(out.get("date_to") or "").strip()
    month_from = str(out.get("month_from") or "").strip()
    month_to = str(out.get("month_to") or "").strip()

    # YYYYMMDD가 있으면 month도 같이 보정
    if date_from and not month_from:
        out["month_from"] = date_from[:6]
    if date_to and not month_to:
        out["month_to"] = date_to[:6]

    # YYYYMM만 있으면 date도 같이 보정
    month_from = str(out.get("month_from") or "").strip()
    month_to = str(out.get("month_to") or "").strip()

    if month_from and not out.get("date_from"):
        out["date_from"] = f"{month_from[:6]}01"
    if month_to and not out.get("date_to"):
        out["date_to"] = _last_day_yyyymm(month_to[:6])

    has_period = any(
        str(out.get(k) or "").strip()
        for k in ("date_from", "date_to", "month_from", "month_to")
    )

    # 2025년 단독 또는 2025~2026 연도 범위
    if not has_period:
        year_params = _extract_analytics_year_range(txt)
        if year_params:
            out.update(year_params)

    has_period = any(
        str(out.get(k) or "").strip()
        for k in ("date_from", "date_to", "month_from", "month_to")
    )

    return out


def _analytics_nlq_max_rows(default: int = 30000) -> int:
    try:
        raw = (
            os.getenv("SIMS_PANEL_DISPLAY_MAX_ROWS")
            or os.getenv("SIMS_CHAT_DISPLAY_MAX_ROWS")
            or str(default)
        )
        v = int(str(raw or default).strip())
    except Exception:
        v = int(default)
    if v < 1:
        v = int(default)
    return v

def _match_analytics_top(txt: str) -> re.Match[str] | None:
    t = str(txt or "")
    for pat in (
        r"(?:top|TOP)\s*[:=]?\s*(\d{1,5})",
        r"상위\s*(\d{1,5})",
        r"(\d{1,5})\s*건",
    ):
        match = re.search(pat, t)
        if match:
            return match
    return None


def _extract_analytics_top(txt: str, default: int = 0) -> int:
    env_max = _analytics_nlq_max_rows()
    if not default or default < 1:
        default = env_max
    m = _match_analytics_top(txt)
    if m:
        try:
            v = int(m.group(1))
            return max(1, min(v, env_max))
        except Exception:
            pass

    return int(default)


_ANALYTICS_STOCK_BASIS_RE = re.compile(
    r"장부\s*재고\s*기준|실\s*재고\s*기준|장부\s*기준|실\s*기준|장부\s*재고|실\s*재고"
)


def _resolve_analytics_stock_basis(text: Any) -> Dict[str, Any]:
    """Resolve an explicit stock basis and remove every basis phrase from text."""
    raw_text = str(text or "")
    matched_phrases = _ANALYTICS_STOCK_BASIS_RE.findall(raw_text)
    normalized_phrases = [re.sub(r"\s+", "", phrase) for phrase in matched_phrases]
    # Preserve the previous explicit precedence when both basis terms occur.
    stock_mode = "real" if any(phrase.startswith("실") for phrase in normalized_phrases) else ""
    if not stock_mode and any(phrase.startswith("장부") for phrase in normalized_phrases):
        stock_mode = "book"
    return {
        "stock_mode": stock_mode,
        "explicit": bool(stock_mode),
        "text_without_stock_basis": _ANALYTICS_STOCK_BASIS_RE.sub(" ", raw_text),
    }


def _apply_analytics_source_params(params: Dict[str, Any], txt: str, action: str) -> Dict[str, Any]:
    """
    분석자료원 / 재고기준 해석.

    source_mode:
    - 출고상세 / 상세자료 / 상세 기준 -> detail
    - 월집계 + 실재고 -> monthly_real
    - 월집계 + 장부재고 -> monthly_book
    - 월집계 단독 -> 공통 재고기준 resolver가 결정
    - 그 외 -> auto

    stock_mode:
    - 실재고 기준 -> real
    - 장부재고 기준 -> book
    - 기본값은 Company Default 병합 후 공통 resolver가 결정
    """
    out = dict(params or {})
    t = str(txt or "").strip()
    stock_basis = _resolve_analytics_stock_basis(t)
    stock_mode = str(stock_basis.get("stock_mode") or "")

    has_monthly = ("월집계" in t) or ("월 집계" in t)

    if "출고상세" in t or "상세자료" in t or "상세 기준" in t:
        out["source_mode"] = "detail"
    elif has_monthly and stock_mode == "real":
        out["source_mode"] = "monthly_real"
    elif has_monthly and stock_mode == "book":
        out["source_mode"] = "monthly_book"
    elif has_monthly:
        out.setdefault("source_mode", "auto")
    else:
        out.setdefault("source_mode", "auto")

    if stock_mode:
        out["stock_mode"] = stock_mode

    return out


def _strip_analytics_tail(value: Any) -> str:
    """
    분석/KPI NLQ에서 조건값 뒤에 붙은 액션 문구 제거.

    예:
    - "한미 품목별 매출 예상" -> "한미"
    - "일반 품목별 재고부족현황" -> "일반"
    - "우루사 품목별 매출 추세" -> "우루사"
    """
    s = str(value or "").strip()
    if not s:
        return ""

    for sep in ["/", " / "]:
        if sep in s:
            s = s.split(sep, 1)[0].strip()

    for pat in _ANALYTICS_TAIL_PATTERNS:
        s = re.sub(pat, "", s).strip()

    s = re.sub(r"\s*(조회|검색|보여줘|알려줘|찾아줘|해줘)$", "", s).strip()
    s = re.sub(r"\s+", " ", s).strip()

    return s


def _strip_analytics_action_phrases(value: Any, action: str) -> str:
    """Remove registered phrases for one Analytics action without touching conditions."""
    text = str(value or "")
    canonical_action = str(action or "").strip()
    phrases = {
        str(phrase or "").strip()
        for spec in _ANALYTICS_ACTION_SPECS
        if str(spec.get("action") or "").strip() == canonical_action
        for phrase in spec.get("phrases") or ()
        if str(phrase or "").strip()
    }
    for phrase in sorted(phrases, key=lambda item: len(re.sub(r"\s+", "", item)), reverse=True):
        tokens = [re.escape(token) for token in re.split(r"\s+", phrase) if token]
        if tokens:
            text = re.sub(r"\s*".join(tokens), " ", text, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", text).strip()


_ANALYTICS_GROUP_ACTIONS = {
    "제약사별 매출 추세 분석",
    "제약사별 매출 추세 분석 요약표",
    "품목별 매출 추세 분석",
    "품목별 매출 추세 요약표",
    "품목별 매출 예상",
    "매입처별 재고부족 현황",
    "매출처별 매출 예상",
    "영업사원별 매출 예상",
    "지역별 매출 예상",
}

_CUSTOMER_FORECAST_ACTIONS = frozenset({
    "매출처별 매출 예상", "영업사원별 매출 예상", "지역별 매출 예상",
})

_CUSTOMER_FORECAST_FILTER_LABELS = {
    "maker_cd": "제약사", "maker_nm": "제약사",
    "product_ven_cd": "제약사", "product_ven_nm": "제약사",
    "manufacturer_cd": "제약사", "manufacturer_nm": "제약사",
    "physic_cd": "제품", "physic_nm": "제품",
    "product_group": "제품그룹", "product_group_nm": "제품그룹",
    "product_group_list": "제품그룹",
    "product_di": "제품구분", "product_di_nm": "제품구분",
    "product_di_list": "제품구분",
    "product_class": "제품분류", "product_class_nm": "제품분류",
    "product_class_list": "제품분류",
    "product_prescription_semantic": "제품구분",
    "order_cd": "발주처", "order_nm": "발주처",
    "buy_cd": "매입처", "buy_nm": "매입처",
    "real_ven_cd": "실납처", "real_ven_nm": "실납처",
    "ven_group_nm": "거래처그룹", "ven_kind_nm": "거래처종류",
    "stock_apply_cd": "재고적용처", "stock_apply_nm": "재고적용처",
    "stock_cd": "재고위치", "stock_nm": "재고위치",
    "stock_cd_list": "재고위치", "stock_nm_list": "재고위치",
    "stock_cds": "재고위치",
    "sales_man": "영업사원",
    "sale_cd": "매출처", "sale_nm": "매출처",
    "in_seq": "입고순번", "out_seq": "출고순번",
    "trans_di": "거래명세서구분", "trans_seq": "거래명세서순번",
    "tax_di": "세금계산서구분", "tax_seq": "세금계산서순번",
    "add_nm": "등록자", "mod_nm": "수정자",
}


def _explicit_manufacturer_before_group_action(text: str, action: str) -> str:
    """Read only a token immediately before a grouped analytics action."""
    if action not in _ANALYTICS_GROUP_ACTIONS:
        return ""
    action_pattern = re.escape(action).replace(r"\ ", r"\s*")
    match = re.search(action_pattern, str(text or ""))
    if not match:
        return ""
    prefix = str(text or "")[:match.start()].strip(" ,")
    candidate = re.search(r"([가-힣A-Za-z0-9_-]+)\s*$", prefix)
    if not candidate:
        return ""
    value = candidate.group(1).strip()
    if value in {"조회", "분석", "현황", "요약", "요약표", "예상", "추세", "매출", "실재고", "장부재고"}:
        return ""
    if re.fullmatch(r"\d{1,8}(?:년|월|일)?", value):
        return ""
    return value if any(token in value for token in ("제약", "약품")) else ""


def _cleanup_analytics_named_params(
    params: Dict[str, Any],
    *,
    text: str = "",
    action: str = "",
) -> Dict[str, Any]:
    """
    분석/KPI NLQ 조건값 후처리.
    io_nlq.extract_params()가 액션 문구까지 같이 잡는 경우를 보정한다.
    """
    out = dict(params or {})

    named_keys = [
        "physic_nm",
        "product_ven_nm",
        "maker_nm",
        "product_group_nm",
        "product_di_nm",
        "product_class_nm",
        "ven_nm",
        "buy_nm",
        "real_ven_nm",
        "sales_man_nm",
        "stock_nm",
        "stock_apply_nm",
        "sido_nm",
        "gugun_nm",
        "dong_nm",
        "road_nm",
        "road_addr_kw",
    ]

    for key in named_keys:
        if key in out:
            out[key] = _strip_analytics_tail(out.get(key))

    # Group action words contain labels such as "제약사별".  They are not
    # manufacturer conditions, but a valid explicit manufacturer must survive.
    if action in _ANALYTICS_GROUP_ACTIONS:
        # Remove the grouping action before reusing the labelled IO extractor.
        # Otherwise its trailing "별" can be mistaken for a transaction-vendor
        # value and hide a real label written after the action.
        from app.services.io_nlq import _extract_io_compound_named_values

        group_residual = _strip_analytics_action_phrases(text, action)
        explicit_named = _extract_io_compound_named_values(group_residual)
        for key, value in explicit_named.items():
            if value:
                out[key] = value

        maker = str(out.get("maker_nm") or "").strip()
        product_maker = str(out.get("product_ven_nm") or "").strip()
        explicit_maker = _explicit_manufacturer_before_group_action(text, action)
        if action.startswith("제약사별"):
            maker = maker if maker and maker != "별" else explicit_maker
            product_maker = product_maker if product_maker and product_maker != "별" else maker
        elif not maker and not product_maker and explicit_maker:
            maker = explicit_maker
            product_maker = explicit_maker
        if maker == "별":
            maker = ""
        if product_maker == "별":
            product_maker = ""
        # Group-label cleanup must not turn a parsed manufacturer code into a name LIKE.
        if (out.get("maker_cd") or out.get("product_ven_cd")) and not explicit_named.get("maker_nm"):
            out.pop("maker_nm", None)
            out.pop("product_ven_nm", None)
        else:
            out["maker_nm"] = maker
            out["product_ven_nm"] = product_maker

    # 제조사명은 서비스 쪽에서 product_ven_nm을 주로 사용하므로 동기화
    if out.get("maker_nm") and not out.get("product_ven_nm"):
        out["product_ven_nm"] = out["maker_nm"]

    if out.get("product_ven_nm") and not out.get("maker_nm"):
        out["maker_nm"] = out["product_ven_nm"]

    return out


def _clear_analytics_grouping_artifacts(params: Dict[str, Any], text: str) -> Dict[str, Any]:
    """Do not turn the trailing '별' from a grouping label into a filter."""
    out = dict(params or {})
    compact = re.sub(r"\s+", "", str(text or ""))
    grouping_fields = (
        ("품목별", ("physic_nm", "physic_cd")),
        ("제품별", ("physic_nm", "physic_cd")),
        ("제약사별", ("maker_nm", "maker_cd", "product_ven_nm", "product_ven_cd")),
        ("제조사별", ("maker_nm", "maker_cd", "product_ven_nm", "product_ven_cd")),
        ("매출처별", ("ven_nm", "ven_cd")),
        ("거래처별", ("ven_nm", "ven_cd")),
        ("매입처별", ("buy_nm", "buy_cd")),
        ("영업사원별", ("sales_man", "sales_man_nm", "salesperson_cd", "salesperson_nm")),
    )
    for phrase, fields in grouping_fields:
        if phrase not in compact:
            continue
        for field in fields:
            value = str(out.get(field) or "").strip()
            if value.startswith("별"):
                out[field] = ""
    return out


def _analytics_intent_for_action(action: str, text: str) -> Dict[str, str]:
    """Use the metric/grouping contract in successful Analytics case records."""
    explicit = _classify_analytics_metric_grouping(text) or {}
    for (metric, grouping), mapped_action in ANALYTICS_INTENT_ACTIONS.items():
        if mapped_action == str(action or ""):
            return {
                "requested_metric": str(explicit.get("requested_metric") or metric),
                "requested_grouping": str(explicit.get("requested_grouping") or grouping),
            }
    return {
        "requested_metric": str(explicit.get("requested_metric") or ""),
        "requested_grouping": str(explicit.get("requested_grouping") or ""),
    }


def _analytics_success_intent_validation(
    *,
    action: str,
    payload: Dict[str, Any],
    analytics_intent: Dict[str, str],
) -> Dict[str, Any]:
    """Only mark success intent as verified when the result states its grain."""
    requested_metric = str(analytics_intent.get("requested_metric") or "")
    requested_grouping = str(analytics_intent.get("requested_grouping") or "")
    expected_action = ANALYTICS_INTENT_ACTIONS.get(
        (requested_metric, requested_grouping)
    )
    meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    payload_action = str(payload.get("action") or "").strip()
    payload_title = str(payload.get("title") or "").strip()
    result_grain = str(meta.get("result_grain") or "").strip()

    if (
        expected_action == str(action or "").strip()
        and payload_action == expected_action
        and payload_title == expected_action
        and result_grain == requested_grouping
    ):
        return {
            "intent_validation_status": "pass",
            "consistency_flags": [],
        }
    return {
        "intent_validation_status": "not_checked",
        "consistency_flags": [],
    }


_ANALYTICS_TERMINAL_RESULT_STATUSES = frozenset({
    "success",
    "no_data",
    "input_required",
    "candidate_required",
    "resolution_unavailable",
    "unsupported",
    "column_unavailable",
    "timeout",
    "error",
})


def _finalize_analytics_result_status(meta: Dict[str, Any]) -> str:
    """Derive the terminal route status from a completed Analytics service result."""
    explicit = str(meta.get("result_status") or "").strip()
    if explicit in _ANALYTICS_TERMINAL_RESULT_STATUSES:
        return explicit

    execution = str(meta.get("execution_status") or "").strip()
    if execution in _ANALYTICS_TERMINAL_RESULT_STATUSES and execution != "success":
        return execution

    for key in ("row_count_total", "row_count"):
        value = meta.get(key)
        if value in (None, "") or isinstance(value, bool):
            continue
        try:
            return "success" if int(value) > 0 else "no_data"
        except (TypeError, ValueError):
            continue

    # Missing terminal evidence is not presentation-eligible. Existing chat
    # delivery remains untouched; only the derived status is fail-closed.
    return "unknown"


_ANALYTICS_TREND_JUDGE_PATTERNS = (
    ("반품주의", ("반품주의",)),
    ("자료부족", ("자료부족", "데이터부족")),
    ("신규/증가", ("신규/증가", "신규증가")),
    ("감소", ("감소",)),
    ("증가", ("증가",)),
    ("안정", ("안정",)),
)


def _analytics_trend_judge_phrase_regex(phrase: str) -> re.Pattern[str]:
    """Match one official trend phrase with optional whitespace between tokens."""
    compact = re.sub(r"\s+", "", str(phrase or ""))
    return re.compile(r"\s*".join(re.escape(char) for char in compact))


def _extract_analytics_trend_judge(txt: str) -> str:
    text = str(txt or "")
    for canonical, patterns in _ANALYTICS_TREND_JUDGE_PATTERNS:
        if any(_analytics_trend_judge_phrase_regex(pattern).search(text) for pattern in patterns):
            return canonical

    return ""


def _strip_analytics_trend_judge_phrases(txt: str) -> str:
    """Remove official trend filters before residual manufacturer parsing."""
    out = str(txt or "")
    for _canonical, patterns in _ANALYTICS_TREND_JUDGE_PATTERNS:
        for pattern in patterns:
            out = _analytics_trend_judge_phrase_regex(pattern).sub(" ", out)
    return re.sub(r"\s+", " ", out).strip()


def _extract_analytics_shortage_grade(txt: str) -> str:
    t = str(txt or "").replace(" ", "")

    grade_patterns = [
        ("재고없음/수요없음", ("재고없음/수요없음", "재고없고수요없음", "수요없고재고없음")),
        ("1개월내 부족", ("1개월내부족", "1개월부족")),
        ("2개월내 부족주의", ("2개월내부족주의", "2개월부족주의")),
        ("2개월내 부족", ("2개월내부족", "2개월부족")),
        ("3개월내 부족주의", ("3개월내부족주의", "3개월부족주의")),
        ("3개월내 부족", ("3개월내부족", "3개월부족")),
        ("수요관찰", ("수요관찰",)),
        ("재고없음", ("재고없음", "재고없어", "재고없는")),
        ("정상", ("정상",)),
    ]

    for grade, patterns in grade_patterns:
        if any(p in t for p in patterns):
            return grade
    return ""


def _build_analytics_params(txt: str, action: str) -> Dict[str, Any]:
    from app.services.erp_table_query_service import FilterInputError
    from app.services.product_master_filter_contract import (
        extract_product_prescription_semantic,
        has_product_prescription_semantic_conflict,
        strip_product_prescription_semantic_terms,
    )
    semantic_group = extract_product_prescription_semantic(txt)
    semantic_conflict = has_product_prescription_semantic_conflict(txt)
    semantic_text = strip_product_prescription_semantic_terms(txt) if (semantic_group or semantic_conflict) else txt
    try:
        from app.services.io_nlq import extract_params
        params = extract_params(semantic_text)
    except FilterInputError:
        raise
    except Exception:
        params = {}

    params = _cleanup_analytics_named_params(params, text=txt, action=action)
    if action in _CUSTOMER_FORECAST_ACTIONS:
        # IO uses sales_man for the code; this forecast service binds sales_man_cd.
        if params.get("sales_man") and not params.get("sales_man_cd"):
            params["sales_man_cd"] = params.pop("sales_man")
        residual = _strip_analytics_action_phrases(txt, action)
        for key, label in (
            ("sido_nm", r"(?:시도명|시도)(?!별)"),
            ("gugun_nm", r"(?:시구군명|시군구명|시구군|시군구)(?!별)"),
            ("road_nm", r"도로명(?!주소)"),
        ):
            value = _extract_road_label_token(residual, label)
            if value:
                params[key] = value
    if semantic_group:
        params["product_prescription_semantic"] = semantic_group
    if semantic_conflict:
        params["_product_prescription_semantic_conflict"] = True
    params = _apply_analytics_condition_aliases(params, txt)
    stock_terms = _extract_analytics_stock_location_terms(txt)
    if stock_terms is not None:
        codes, names = stock_terms
        if not codes and not names:
            params["__analytics_stock_scope_error"] = {
                "reason": "location_unresolved", "allowed_codes": [],
            }
        params["stock_cd_list"] = codes
        params["stock_cds"] = codes
        params["stock_cd"] = codes[0] if len(codes) == 1 else ""
        params["stock_nm"] = ""
        params["stock_nm_list"] = names
    params = _clear_analytics_grouping_artifacts(params, txt)
    params = _apply_analytics_period_defaults(params, txt)

    params = _apply_analytics_source_params(params, txt, action)

    trend_judge = _extract_analytics_trend_judge(txt)
    if trend_judge and action != "품목별 재고부족현황":
        params["trend_judge"] = trend_judge

    if action in {"품목별 재고부족현황", "매입처별 재고부족 현황"}:
        shortage_grade = _extract_analytics_shortage_grade(txt)
        if shortage_grade:
            params["shortage_grade"] = shortage_grade

    params["top"] = _extract_analytics_top(txt)

    return params


def _unsupported_customer_forecast_filters(action: str, params: Dict[str, Any], text: str = "") -> list[str]:
    if action not in _CUSTOMER_FORECAST_ACTIONS:
        return []
    from app.services.analytics_customer_sales_forecast_service import CUSTOMER_SALES_FORECAST_FILTER_KEYS

    unsupported = []
    residual = _strip_analytics_action_phrases(text, action)
    region_pair = re.search(
        r"(?:시도명|시도|시구군명|시군구명|시구군|시군구|도로명)\s*"
        r"[가-힣A-Za-z0-9_-]+\s*(?:[+,/]|및|와|과)\s*[가-힣A-Za-z0-9_-]+",
        residual,
    )
    if region_pair:
        unsupported.append(region_pair.group(0).strip())
    top_match = _match_analytics_top(residual)
    if top_match:
        unsupported.append(top_match.group(0).strip())
    for key, label in _CUSTOMER_FORECAST_FILTER_LABELS.items():
        value = params.get(key)
        if key in CUSTOMER_SALES_FORECAST_FILTER_KEYS or not value:
            continue
        values = value if isinstance(value, (list, tuple)) else [value]
        for item in values:
            condition = f"{label} {str(item).strip()}"
            if str(item).strip() and condition not in unsupported:
                unsupported.append(condition)
    return unsupported


def _customer_forecast_filter_guard_payload(
    text: str, action: str, params: Dict[str, Any], conditions: list[str],
) -> Dict[str, Any]:
    message = (
        f"{action}은 현재 다음 조건을 지원하지 않습니다.\n\n"
        f"입력한 조건: {', '.join(conditions)}\n\n"
        "해당 조건을 제외한 전체 조회는 실행하지 않았습니다."
    )
    from app.sims.nlq.action_inventory import implemented_actions
    from app.services.ssai_permission_policy import get_required_permission
    from app.ui.ssai_login import has_permission

    spec = next((item for item in implemented_actions() if item.canonical_action == action), None)
    permission = get_required_permission(category=spec.panel_category, action=action) if spec else None
    if permission and has_permission(permission) and _resolve_analytics_action(action) == action:
        unfiltered = _build_analytics_params(action, action)
        if not _unsupported_customer_forecast_filters(action, unfiltered):
            message += f"\n\n조건 없이 조회하려면 '{action}'으로 질문해 주세요."
    return {
        "final": True, "type": "text", "title": action, "action": action,
        "params": params, "data": message, "message": message,
        "meta": {
            "nlq": True, "analysis_nlq": True, "analytics": True,
            "result_status": "input_required", "execution_status": "input_required",
            "service_call_skipped": True, "source_call_count": 0,
            "unsupported_conditions": conditions, "row_count": 0, "row_count_total": 0,
        },
    }


def _extract_analytics_stock_location_terms(text: str) -> tuple[list[str], list[str]] | None:
    """Read an explicit KPI location list without changing general IO parsing."""
    match = re.search(r"재고위치(?:코드|명)?(?!별)\s*[:=]?\s*(.*)", str(text or ""))
    if not match:
        return None
    from app.services.io_nlq import _trim_io_named_value_at_next_label, _trim_named_value

    raw = _trim_io_named_value_at_next_label(match.group(1))
    parts = re.split(r"\s*[,+/]\s*|(?<=\S)[와과]\s+|\s+[와과]\s*", raw)
    if any(not part.strip() for part in parts):
        return [], []
    codes: list[str] = []
    names: list[str] = []
    for part in parts:
        value = _trim_named_value(part)
        if not value:
            return [], []
        if re.fullmatch(r"\d{1,6}", value):
            codes.append(value)
        else:
            names.append(value)
    return list(dict.fromkeys(codes)), list(dict.fromkeys(names))


def _split_general_stock_location_subject(
    text: str, location_names: Dict[str, str],
) -> tuple[tuple[list[str], list[str]] | None, str, str]:
    """Separate a verified location prefix from a trailing unlabeled subject."""
    from app.services.io_nlq import (
        _has_explicit_all_stock_locations, _trim_io_named_value_at_next_label, _trim_named_value,
        resolve_stock_location_codes,
    )

    match = re.search(r"재고위치(?:코드|명)?(?!별)\s*[:=]?\s*(.*)", text)
    if not match:
        return None, text, ""
    if _has_explicit_all_stock_locations(text):
        entity_text = re.sub(
            r"재고위치(?:코드|명)?\s*(?:(?:전체|모든|전)\s*창고|(?:전체|모든|전)\s*재고위치)",
            " ", text,
        )
        return None, entity_text, ""

    terms = _extract_analytics_stock_location_terms(text)
    if terms is None:
        return None, text, ""
    codes, names = terms
    if codes or len(names) != 1:
        return terms, text, ""
    selected, error, _ = resolve_stock_location_codes(
        [], names, allowed_codes=list(location_names), location_names=location_names,
    )
    if selected and not error:
        return terms, text, ""

    raw = _trim_io_named_value_at_next_label(match.group(1))
    raw_match = re.match(r"\s*" + re.escape(raw), match.group(1)) if raw else None
    if raw_match is None:
        return terms, text, ""
    labelled_tail = match.group(1)[raw_match.end():]
    words = raw.split()
    for split_at in range(len(words) - 1, 0, -1):
        prefix = " ".join(words[:split_at])
        prefix_is_code = bool(re.fullmatch(r"\d{1,6}", prefix))
        selected, error, _ = resolve_stock_location_codes(
            [prefix] if prefix_is_code else [], [] if prefix_is_code else [prefix],
            allowed_codes=list(location_names), location_names=location_names,
        )
        if selected and not error:
            suffix = _trim_named_value(" ".join(words[split_at:]))
            if not suffix:
                break
            entity_text = text[:match.start()] + " " + suffix + labelled_tail + text[match.end():]
            return ([prefix], []) if prefix_is_code else ([], [prefix]), entity_text, suffix
    return terms, text, ""


def _apply_analytics_condition_aliases(params: Dict[str, Any], txt: str) -> Dict[str, Any]:
    """Fill analytics-only name/code aliases without coercing names to codes."""
    out = dict(params or {})
    text = str(txt or "")

    if not _analytics_nlq_code_values(out, "stock_cd_list"):
        stock_match = re.search(r"(?<!\d)(\d{1,6})\s*창고", text)
        if stock_match:
            code = stock_match.group(1)
            out["stock_cds"] = [code]
            out["stock_cd"] = code
    if not _analytics_nlq_name_values(out, "stock_cd_list") and not _analytics_nlq_code_values(out, "stock_cd_list"):
        stock_name_match = re.search(r"([가-힣A-Za-z][가-힣A-Za-z0-9_-]*)\s*창고", text)
        if stock_name_match and stock_name_match.group(1) != "전체":
            out["stock_nm"] = stock_name_match.group(1)

    for code_key, name_key, label in (
        ("product_di_list", "product_di_nm", "제품구분"),
        ("product_class_list", "product_class_nm", "제품분류"),
    ):
        if _analytics_nlq_code_values(out, code_key) or _analytics_nlq_name_values(out, code_key):
            continue
        match = re.search(rf"([가-힣A-Za-z][가-힣A-Za-z0-9_-]*)\s*{label}", text)
        if match and match.group(1) != "전체":
            out[name_key] = match.group(1)
    return out


_ANALYTICS_NLQ_DEFAULT_KEYS = {
    "품목별 매출 추세 분석": {"stock_mode", "stock_cd_list", "product_group_list", "product_di_list", "product_class_list", "io_gu_list"},
    "품목별 매출 추세 요약표": {"stock_mode", "stock_cd_list", "product_group_list", "product_di_list", "product_class_list", "io_gu_list"},
    "품목별 매출 예상": {"stock_mode", "stock_cd_list", "product_group_list", "product_di_list", "product_class_list", "io_gu_list"},
    "제약사별 매출 추세 분석": {"stock_mode", "stock_cd_list", "product_group_list", "product_di_list", "product_class_list", "io_gu_list"},
    "제약사별 매출 추세 분석 요약표": {"stock_mode", "stock_cd_list", "product_group_list", "product_di_list", "product_class_list", "io_gu_list"},
    "매출처별 매출 예상": {"stock_mode", "io_gu_list"},
    "영업사원별 매출 예상": {"stock_mode", "io_gu_list"},
    "지역별 매출 예상": {"stock_mode", "io_gu_list"},
    "품목별 재고부족현황": {"stock_mode", "stock_cd_list", "product_group_list", "product_di_list", "product_class_list", "io_gu_list"},
    "매입처별 재고부족 현황": {"stock_mode", "stock_cd_list", "product_group_list", "product_di_list", "product_class_list", "io_gu_list"},
}


def _profile_tcodes(values: Any) -> list[str]:
    normalized: list[str] = []
    for value in (values or []):
        raw = normalize_business_code(value)
        if not raw:
            continue
        pair = normalize_business_code_pair(raw) if ":" in raw else ""
        normalized.append(pair.rsplit(":", 1)[-1] if pair else raw)
    return list(dict.fromkeys(normalized))


def _profile_code_pairs(values: Any) -> list[str]:
    """Normalize profile code pairs without collapsing their Gcode portion."""
    return list(dict.fromkeys(
        normalize_business_code_pair(value)
        for value in (values or [])
        if normalize_business_code_pair(value)
    ))


def _analytics_nlq_values(params: Dict[str, Any], *keys: str) -> list[str]:
    """Read one alias family without converting names into codes."""
    for key in keys:
        value = params.get(key)
        if isinstance(value, (list, tuple, set)):
            values = [str(item).strip() for item in value if str(item).strip()]
        else:
            text = str(value or "").strip()
            values = [text] if text else []
        if values:
            return list(dict.fromkeys(values))
    return []


def _analytics_nlq_code_values(params: Dict[str, Any], key: str) -> list[str]:
    aliases = {
        "stock_cd_list": ("stock_cd_list", "stock_cds", "stock_cd"),
        "product_di_list": ("dashboard_product_di_list", "product_di_list", "product_di"),
        "product_class_list": ("dashboard_product_class_list", "product_class_list", "product_class"),
        "io_gu_list": ("io_gu_list", "dashboard_io_gu_list", "sales_io_gu_list", "io_gu_pairs", "io_gu"),
    }
    values = _analytics_nlq_values(params, *aliases.get(key, ()))
    normalized: list[str] = []
    for value in values:
        code = normalize_business_code_pair(value) if ":" in value else normalize_business_code(value)
        if code:
            normalized.append(code)
    return list(dict.fromkeys(normalized))


def _analytics_nlq_name_values(params: Dict[str, Any], key: str) -> list[str]:
    aliases = {
        "stock_cd_list": ("stock_nm", "stock_nm_list"),
        "product_di_list": ("product_di_nm", "product_di_nm_list"),
        "product_class_list": ("product_class_nm", "product_class_nm_list"),
    }
    return _analytics_nlq_values(params, *aliases.get(key, ()))


def _analytics_nlq_option_codes(field: str) -> list[str]:
    """Reuse the KPI option universe for Default full-selection handling."""
    gcode = {
        "stock_cd_list": "0018",
        "product_di_list": "0004",
        "product_class_list": "0031",
        "io_gu_list": "0012",
    }.get(str(field or ""))
    if not gcode:
        return []
    try:
        from app.sims.views.analytics_views import get_analytics_code_option_codes

        return list(get_analytics_code_option_codes(gcode) or [])
    except Exception:
        # Do not infer a company-specific universe from a Default profile.
        return []


def _business_pair_patterns(labels: tuple[str, ...]):
    label_pattern = "|".join(re.escape(label) for label in labels)
    code_pattern = r"([A-Za-z0-9_-]+)\s*:\s*([A-Za-z0-9_-]+)"
    return (
        rf"(?<![A-Za-z0-9_-]){code_pattern}\s*(?:{label_pattern})",
        rf"(?:{label_pattern})\s*{code_pattern}(?![A-Za-z0-9_-])",
    )


def _context_business_code_pairs(text: str, labels: tuple[str, ...]) -> list[tuple[str, str]]:
    """Read only pairs directly adjacent to a condition label."""
    found: list[tuple[str, str]] = []
    for pattern in _business_pair_patterns(labels):
        for match in re.finditer(pattern, str(text or "")):
            gcode = normalize_business_code(match.group(1))
            tcode = normalize_business_code(match.group(2))
            if gcode and tcode:
                found.append((gcode, tcode))
    return list(dict.fromkeys(found))


def _resolve_explicit_product_di_contract(text: str) -> list[str]:
    return [f"{gcode}:{tcode}" for gcode, tcode in _context_business_code_pairs(text, ("제품구분",)) if gcode == "0004"]


def _matching_business_codes(gcode, names):
    from app.services.erp_table_query_service import split_filter_values
    from app.sims.views.analytics_views import _load_code_options

    terms = [term.casefold() for name in names for term in split_filter_values(name)]
    return list(dict.fromkeys(
        code for option in _load_code_options(gcode)
        if (code := normalize_business_code(option.get("code")))
        and any(term in str(option.get("name") or "").casefold() for term in terms)
    ))


def _resolve_explicit_product_class_contract(params: Dict[str, Any], text: str) -> dict[str, Any]:
    """Route only product-class-context pairs to 0031 Tax or 0028 legacy."""
    raw_text = str(text or "")
    tax_pairs: list[str] = []
    legacy_codes: list[str] = []
    for gcode, tcode in _context_business_code_pairs(text, ("제품분류", "특수관리제품")):
        if gcode == "0031":
            tax_pairs.append(f"{gcode}:{tcode}")
        elif gcode == "0028":
            legacy_codes.append(tcode)
    if tax_pairs or legacy_codes:
        return {
            "tax_pairs": list(dict.fromkeys(tax_pairs)),
            "legacy_codes": list(dict.fromkeys(legacy_codes)),
        }

    code_match = re.search(r"(?<!\d)(\d{1,6})\s*제품분류", raw_text)
    if code_match:
        tcode = normalize_business_code(code_match.group(1))
        if tcode:
            return {"tax_pairs": [f"0031:{tcode}"], "legacy_codes": []}

    name_values = _analytics_nlq_name_values(params, "product_class_list")
    if not name_values:
        return {}
    matches = _matching_business_codes("0031", name_values)
    if matches:
        return {"tax_pairs": [f"0031:{code}" for code in matches], "legacy_codes": []}
    return {}


def _clear_legacy_product_class_aliases(params: Dict[str, Any]) -> None:
    params["product_class_list"] = []
    params["product_class"] = ""
    params["product_class_nm"] = ""
    params["product_class_nm_list"] = []


def _analytics_nlq_condition_sources(params: Dict[str, Any], sources: Dict[str, Any]) -> str:
    """Build a user-facing summary from applied conditions only."""
    labels = {
        "stock_mode": "재고기준",
        "stock_cd_list": "재고위치",
        "product_di_list": "제품구분",
        "product_class_list": "제품분류",
        "io_gu_list": "입출고구분",
    }
    values = {
        "stock_mode": {"real": "실재고", "book": "장부재고"}.get(str(params.get("stock_mode") or ""), str(params.get("stock_mode") or "")),
        "stock_cd_list": _analytics_nlq_code_values(params, "stock_cd_list")
        or _analytics_nlq_name_values(params, "stock_cd_list"),
        "product_di_list": _analytics_nlq_code_values(params, "product_di_list")
        or _analytics_nlq_name_values(params, "product_di_list"),
        "product_class_list": _analytics_nlq_code_values(params, "product_class_list")
        or _analytics_nlq_name_values(params, "product_class_list"),
        "io_gu_list": _analytics_nlq_code_values(params, "io_gu_list"),
    }
    parts = []
    for key in labels:
        source = dict(sources or {}).get(key)
        if not source:
            continue
        value = values.get(key)
        if source == "explicit_clear":
            text = "전체"
        elif isinstance(value, list):
            display_values = [str(item) for item in value if str(item).strip()]
            if not display_values:
                # An explicit parser condition with no display-safe alias must
                # not be presented as an explicit "전체" condition.
                if source == "explicit":
                    continue
                text = "전체"
            else:
                text = ", ".join(display_values)
        else:
            text = str(value or "")
            if not text:
                if source == "explicit":
                    continue
                text = "전체"
        source_label = "질문에서 지정" if source == "explicit" else (
            "전체 조건" if source == "explicit_clear" else "회사 Default"
        )
        parts.append(f"{labels[key]}: {text} ({source_label})")
    return " / ".join(parts)


def _merge_analytics_nlq_condition_summary(
    existing_summary: str,
    source_summary: str,
) -> str:
    """Append only missing condition values; add provenance for duplicates."""
    existing = str(existing_summary or "").strip()
    if not existing:
        return str(source_summary or "").strip()
    missing: list[str] = []
    provenance: list[str] = []
    for part in (item.strip() for item in str(source_summary or "").split(" / ")):
        if not part:
            continue
        label, separator, rest = part.partition(":")
        if not separator:
            missing.append(part)
            continue
        source_label = rest.rsplit("(", 1)[-1].rstrip(")").strip() if "(" in rest else ""
        if label.strip() and label.strip() in existing:
            provenance.append(f"{label.strip()} {source_label}".strip())
        else:
            missing.append(part)
    suffixes = list(missing)
    if provenance:
        suffixes.append(f"조건 출처: {' / '.join(provenance)}")
    return " / ".join([existing, *suffixes])


def _analytics_nlq_param_log_summary(params: Dict[str, Any], sources: Dict[str, Any]) -> dict[str, Any]:
    """Return only non-identifying parameter shape/counts for NLQ logs."""
    source_values = list(dict(sources or {}).values())
    return {
        "stock_mode_present": bool(str(params.get("stock_mode") or "").strip()),
        "stock_cd_count": len(_analytics_nlq_code_values(params, "stock_cd_list")),
        "product_di_count": len(_analytics_nlq_code_values(params, "product_di_list")),
        "product_class_count": len(_analytics_nlq_code_values(params, "product_class_list")),
        "io_gu_count": len(_analytics_nlq_code_values(params, "io_gu_list")),
        "default_condition_count": source_values.count("default"),
        "explicit_condition_count": source_values.count("explicit"),
        "explicit_clear_count": source_values.count("explicit_clear"),
    }


def _resolve_analytics_stock_location_scope(
    params: Dict[str, Any],
    *,
    saved_codes: list[str],
    location_names: Dict[str, str],
) -> tuple[Dict[str, Any], str]:
    """Bind an explicit KPI location to exactly one or more saved company codes."""
    from app.services.io_nlq import resolve_stock_location_codes

    out = dict(params)
    requested_codes = _analytics_nlq_code_values(out, "stock_cd_list")
    requested_names = _analytics_nlq_name_values(out, "stock_cd_list")
    selected, error, candidates = resolve_stock_location_codes(
        requested_codes, requested_names, allowed_codes=saved_codes, location_names=location_names,
    )
    if error:
        if candidates and error == "location_name_ambiguous":
            out["__analytics_stock_candidates"] = candidates
        return out, {
            "no_registered_locations": "no_saved_locations",
            "outside_registered_locations": "outside_saved_locations",
        }.get(error, error)
    out["stock_cd_list"] = selected
    out["stock_cds"] = list(out["stock_cd_list"])
    out["stock_cd"] = out["stock_cd_list"][0] if len(out["stock_cd_list"]) == 1 else ""
    out["stock_nm"] = ""
    out["stock_nm_list"] = []
    return out, ""


def _apply_company_default_to_analytics_nlq(
    params: Dict[str, Any],
    *,
    text: str,
    action: str,
    session_state: Dict[str, Any],
    logger,
) -> Dict[str, Any]:
    """Apply only code-safe company Defaults to an analytics NLQ request."""
    if params.get("__analytics_stock_scope_error"):
        return params
    supported = set(_ANALYTICS_NLQ_DEFAULT_KEYS.get(action, set()))
    if not supported:
        return params

    try:
        from app.services.ssai_analysis_profile_service import (
            build_company_default_adapter,
            load_dashboard_profile,
            normalize_analytics_multi_code_filter,
        )
        from app.ui.ssai_login import get_selected_company

        company_id = str((get_selected_company() or {}).get("company_id") or "").strip()
    except Exception:
        company_id = ""
    if not company_id:
        if (_analytics_nlq_code_values(params, "stock_cd_list")
                or _analytics_nlq_name_values(params, "stock_cd_list")):
            return {**params, "__analytics_stock_scope_error": {
                "reason": "company_unavailable", "allowed_codes": [],
            }}
        return params

    out = dict(params or {})
    text_compact = re.sub(r"\s+", "", str(text or ""))
    stock_basis = _resolve_analytics_stock_basis(text)
    explicit_keys: set[str] = set()
    clear_keys: set[str] = set()
    if stock_basis.get("explicit"):
        explicit_keys.add("stock_mode")
    stock_code_values = _analytics_nlq_code_values(out, "stock_cd_list")
    stock_name_values = _analytics_nlq_name_values(out, "stock_cd_list")
    if stock_code_values or stock_name_values:
        explicit_keys.add("stock_cd_list")
    if stock_code_values:
        out["stock_cd_list"] = list(stock_code_values)
        out["stock_cds"] = list(stock_code_values)
        out["stock_cd"] = stock_code_values[0] if len(stock_code_values) == 1 else ""
    if any(token in text_compact for token in ("전체제품구분", "전제품구분", "모든제품구분")):
        clear_keys.add("product_di_list")
    if any(token in text_compact for token in ("전체제품분류", "전제품분류", "모든제품분류")):
        clear_keys.add("product_class_list")
    explicit_io_pairs = [
        f"{gcode}:{tcode}"
        for gcode, tcode in _context_business_code_pairs(text, ("입출고구분",))
        if gcode == "0012"
    ]
    explicit_io_values = _analytics_nlq_code_values(out, "io_gu_list")
    if explicit_io_pairs:
        explicit_io_values = explicit_io_pairs
    if explicit_io_values:
        explicit_keys.add("io_gu_list")
    # Keep only the one canonical exact-Tcode field at the KPI boundary.
    for key in ("io_gu", "io_gu_list", "io_gu_pairs", "dashboard_io_gu_list", "sales_io_gu_list", "io_gu_prefix"):
        out.pop(key, None)
    if explicit_io_values:
        out["io_gu_list"] = _profile_tcodes(explicit_io_values)
    product_di_code_values = _analytics_nlq_code_values(out, "product_di_list")
    product_di_name_values = _analytics_nlq_name_values(out, "product_di_list")
    semantic_product_di = str(out.get("product_prescription_semantic") or "").strip()
    explicit_product_di_pairs = _resolve_explicit_product_di_contract(text)
    explicit_product_class = _resolve_explicit_product_class_contract(out, text)
    # Only a second, independently labelled name restricts an explicit
    # business-code pair. A Panel selection caption is not another filter.
    if explicit_product_di_pairs or explicit_product_class:
        from app.services.io_nlq import _extract_io_compound_named_values

        remaining = _strip_analytics_action_phrases(text, action)
        for pattern in reversed(_business_pair_patterns(("제품구분", "제품분류", "특수관리제품"))):
            remaining = re.sub(pattern, " ", remaining)
        names = _extract_io_compound_named_values(remaining)
        for key, gcode, selected in (
            ("product_di_nm", "0004", explicit_product_di_pairs),
            ("product_class_nm", "0031", explicit_product_class.get("tax_pairs")),
            ("product_class_nm", "0028", explicit_product_class.get("legacy_codes")),
        ):
            if not selected or not names.get(key) or not _context_business_code_pairs(
                text, ("제품구분",) if key == "product_di_nm" else ("제품분류", "특수관리제품")
            ):
                continue
            matches = set(_matching_business_codes(gcode, [names[key]]))
            selected[:] = [pair for pair in selected if pair.split(":")[-1] in matches]
            if not selected:
                out["__analytics_filter_error"] = "제품구분·분류 코드와 명칭에 동시에 일치하는 후보가 없습니다."
                return out
    if semantic_product_di:
        explicit_keys.add("product_di_list")
        out["product_di_list"] = []
        out["dashboard_product_di_list"] = []
        out["product_di"] = ""
    elif explicit_product_di_pairs:
        explicit_keys.add("product_di_list")
        out["product_di_list"] = [pair.rsplit(":", 1)[-1] for pair in explicit_product_di_pairs]
        out["dashboard_product_di_list"] = list(explicit_product_di_pairs)
        out["product_di"] = ""
        out["product_di_nm"] = ""
        out["product_di_nm_list"] = []
    elif product_di_code_values or product_di_name_values:
        explicit_keys.add("product_di_list")
    if product_di_code_values and not explicit_product_di_pairs:
        out["product_di_list"] = list(product_di_code_values)
        out["dashboard_product_di_list"] = list(product_di_code_values)
    product_class_code_values = _analytics_nlq_code_values(out, "product_class_list")
    product_class_name_values = _analytics_nlq_name_values(out, "product_class_list")
    if explicit_product_class:
        explicit_keys.add("product_class_list")
        tax_pairs = list(explicit_product_class.get("tax_pairs") or [])
        legacy_codes = list(explicit_product_class.get("legacy_codes") or [])
        if tax_pairs and not legacy_codes:
            _clear_legacy_product_class_aliases(out)
        else:
            out["product_class_list"] = legacy_codes
            out["product_class"] = ""
            out["product_class_nm"] = ""
            out["product_class_nm_list"] = []
        out["dashboard_product_class_list"] = tax_pairs
    elif product_class_code_values or product_class_name_values:
        explicit_keys.add("product_class_list")
    if product_class_code_values and not explicit_product_class:
        out["product_class_list"] = list(product_class_code_values)
        out["dashboard_product_class_list"] = list(product_class_code_values)
    if str(out.get("product_group_nm") or "").strip():
        # The target has a legacy single-value product-group field.  Never
        # squeeze a multi-code Default into it.
        supported.discard("product_group_list")

    try:
        from app.services.ssai_analysis_profile_service import invalidate_analysis_profile_cache

        last_company_key = "__analysis_profile_last_company_id"
        previous_company = str(session_state.get(last_company_key) or "")
        if previous_company and previous_company != company_id:
            invalidate_analysis_profile_cache(session_state, company_id=previous_company)
            invalidate_analysis_profile_cache(session_state, company_id=company_id)
        session_state[last_company_key] = company_id
    except Exception:
        pass

    cache = session_state.setdefault("__analysis_profile_company_cache", {})
    profile = cache.get(company_id) if isinstance(cache, dict) else None
    cache_used = isinstance(profile, dict)
    if not cache_used:
        profile = load_dashboard_profile(company_id=int(company_id))
        if isinstance(cache, dict):
            cache[company_id] = dict(profile or {})

    adapter = build_company_default_adapter(
        profile,
        supported_keys=supported,
        explicit=out,
        explicit_keys=explicit_keys,
        clear_keys=clear_keys,
    )
    for key, value in dict(adapter.get("effective") or {}).items():
        source = (adapter.get("sources") or {}).get(key)
        if source == "explicit":
            continue
        if key == "stock_cd_list":
            values = [] if source == "explicit_clear" else _profile_tcodes(value)
            normalized = normalize_analytics_multi_code_filter(
                values, _analytics_nlq_option_codes(key), expected_gcode="0018"
            )
            values = list(normalized["effective_codes"])
            out["stock_cd_list"] = values
            out["stock_cds"] = values
            out["stock_cd"] = values[0] if len(values) == 1 else ""
            out["_stock_scope_is_full_selection"] = bool(normalized["is_full_selection"])
            if normalized["is_full_selection"]:
                adapter_sources = adapter.get("sources")
                if isinstance(adapter_sources, dict):
                    adapter_sources.pop(key, None)
            logger.info(
                "[analysis_profile.filter_normalize] action=%s field=%s selected_count=%s available_count=%s "
                "full_selection=%s effective_count=%s source=%s",
                action, key, normalized["selected_count"], normalized["available_count"],
                normalized["is_full_selection"], len(values), source,
            )
        elif key == "io_gu_list":
            values = [] if source == "explicit_clear" else _profile_tcodes(value)
            # Company IO is a required, persisted scope for KPI NLQ.  Unlike
            # optional multi-select filters, choosing every configured code
            # still means a concrete company policy and must not collapse to
            # an empty legacy/all scope.
            out["io_gu_list"] = list(dict.fromkeys(values))
            logger.info(
                "[analysis_profile.filter_normalize] action=%s field=%s selected_count=%s available_count=%s "
                "full_selection=%s effective_count=%s source=%s",
                action, key, len(values), len(_analytics_nlq_option_codes(key)),
                False, len(out["io_gu_list"]), source,
            )
        elif key == "product_group_list":
            pairs = [] if source == "explicit_clear" else _profile_code_pairs(value)
            out["product_group_list"] = list(pairs)
            out["dashboard_product_group_list"] = list(pairs)
        elif key in {"product_di_list", "product_class_list"}:
            pairs = [] if source == "explicit_clear" else _profile_code_pairs(value)
            normalized = normalize_analytics_multi_code_filter(
                _profile_tcodes(pairs),
                _analytics_nlq_option_codes(key),
                pairs,
                "0004" if key == "product_di_list" else "0031",
            )
            if key == "product_class_list" and normalized.get("pair_gcode_matches"):
                # Dashboard Company Default product classification is 0031
                # (Rd04_Physic_Tax).  The legacy product_class aliases retain
                # their 0028/Rd04_Physic_Gu meaning and must stay empty.
                out[key] = []
                out["dashboard_product_class_list"] = list(normalized["effective_pairs"])
                out["product_class"] = ""
                out["product_class_nm"] = ""
                out["product_class_nm_list"] = []
            else:
                out[key] = list(normalized["effective_codes"])
                out[f"dashboard_{key}"] = list(normalized["effective_pairs"])
            if normalized["is_full_selection"]:
                legacy_key = key.replace("_list", "")
                out[legacy_key] = ""
                out[f"{legacy_key}_nm"] = ""
                out[f"{legacy_key}_nm_list"] = []
                adapter_sources = adapter.get("sources")
                if isinstance(adapter_sources, dict):
                    adapter_sources.pop(key, None)
            logger.info(
                "[analysis_profile.filter_normalize] action=%s field=%s selected_count=%s available_count=%s "
                "full_selection=%s effective_count=%s source=%s",
                action, key, normalized["selected_count"], normalized["available_count"],
                normalized["is_full_selection"], len(out[key]), source,
            )
        else:
            out[key] = value

    # Clear every legacy alias too.  Some services still inspect the older
    # name/code fields, so clearing only the adapter key is not sufficient.
    if "product_di_list" in clear_keys:
        for key in ("product_di_list", "dashboard_product_di_list", "product_di", "product_di_nm", "product_di_nm_list"):
            out[key] = [] if key.endswith("_list") else ""
    if "product_class_list" in clear_keys:
        for key in ("product_class_list", "dashboard_product_class_list", "product_class", "product_class_nm", "product_class_nm_list"):
            out[key] = [] if key.endswith("_list") else ""

    if "stock_cd_list" in explicit_keys and "stock_cd_list" not in clear_keys:
        saved_codes = _profile_tcodes((profile or {}).get("stock_cd_list"))
        location_names: Dict[str, str] = {}
        if stock_name_values and any(name not in stock_code_values for name in stock_name_values):
            from app.services.io_nlq import get_current_stock_location_name_map

            location_names = get_current_stock_location_name_map()
        out, stock_error = _resolve_analytics_stock_location_scope(
            out, saved_codes=saved_codes, location_names=location_names,
        )
        if stock_error:
            candidate_codes = out.pop("__analytics_stock_candidates", None) or saved_codes
            out["__analytics_stock_scope_error"] = {
                "reason": stock_error, "allowed_codes": candidate_codes,
                "allowed_names": [location_names.get(code, "") for code in candidate_codes],
            }

    out["__analysis_default_sources"] = dict(adapter.get("sources") or {})
    io_source = str((out["__analysis_default_sources"] or {}).get("io_gu_list") or "")
    if io_source == "default":
        io_source = "company_default"
    elif io_source == "explicit_clear":
        io_source = "explicit_all"
    out["io_gu_source"] = io_source or "company_default"
    out["_require_company_io"] = True
    if not _analytics_nlq_code_values(out, "io_gu_list"):
        out["__company_io_missing"] = True

    logger.info(
        "[analysis_profile.adapter] company_id_present=True profile_found=%s target_context=nlq "
        "supported_key_count=%s applied_default_count=%s explicit_override_count=%s explicit_clear_count=%s "
        "unsupported_key_count=%s cache_used=%s reason=nlq_request",
        bool(adapter.get("profile_found")), len(supported), adapter.get("applied_default_count", 0),
        adapter.get("explicit_override_count", 0), adapter.get("explicit_clear_count", 0),
        len(adapter.get("unsupported_default_keys") or []), cache_used,
    )
    logger.info(
        "[NLQ profile 적용] target_action=%s explicit_condition_count=%s default_condition_count=%s "
        "explicit_override_count=%s explicit_clear_count=%s",
        action, len(explicit_keys), adapter.get("applied_default_count", 0),
        adapter.get("explicit_override_count", 0), adapter.get("explicit_clear_count", 0),
    )
    return out


def _get_analytics_handler(action: str):
    try:
        from app.services.analytics_sales_trend_service import (
            get_sales_trend_result,
            get_sales_trend_summary_result,
            get_sales_forecast_result,
            get_stock_shortage_result,
        )
        from app.services.analytics_supplier_stock_shortage_service import (
            get_supplier_stock_shortage_result,
        )
        from app.services.analytics_manufacturer_sales_trend_service import (
            get_manufacturer_sales_trend_result,
            get_manufacturer_sales_trend_summary_result,
        )
        from app.services.analytics_customer_sales_forecast_service import (
            get_customer_sales_forecast_result,
            get_region_sales_forecast_result,
            get_salesperson_sales_forecast_result,
        )
    except Exception:
        raise

    fn_map = {
        "품목별 매출 추세 분석": get_sales_trend_result,
        "품목별 매출 추세 요약표": get_sales_trend_summary_result,
        "품목별 매출 예상": get_sales_forecast_result,
        "매출처별 매출 예상": get_customer_sales_forecast_result,
        "영업사원별 매출 예상": get_salesperson_sales_forecast_result,
        "지역별 매출 예상": get_region_sales_forecast_result,
        "제약사별 매출 추세 분석": get_manufacturer_sales_trend_result,
        "제약사별 매출 추세 분석 요약표": get_manufacturer_sales_trend_summary_result,
        "품목별 재고부족현황": get_stock_shortage_result,
        "매입처별 재고부족 현황": get_supplier_stock_shortage_result,
    }

    return fn_map.get(str(action or "").strip())


def _analytics_manufacturer_filter_text(
    text: str,
    params: Dict[str, Any],
    intent: Dict[str, str],
    *,
    action: str = "",
) -> str:
    """Return one unresolved manufacturer phrase for a product-grain Analytics request."""
    if intent.get("requested_grouping") != "product":
        return ""

    resolved_action = str(action or ANALYTICS_INTENT_ACTIONS.get(
        (str(intent.get("requested_metric") or ""), "product"),
        "",
    )).strip()
    if resolved_action not in {
        "품목별 매출 추세 분석",
        "품목별 매출 추세 요약표",
        "품목별 매출 예상",
        "품목별 재고부족현황",
    }:
        return ""

    for key in ("maker_nm", "product_ven_nm", "manufacturer_nm"):
        value = str((params or {}).get(key) or "").strip()
        if value and value != "별":
            return value

    source = _resolve_analytics_stock_basis(text).get("text_without_stock_basis") or ""
    source = _strip_analytics_trend_judge_phrases(source)
    source = _strip_analytics_action_phrases(source, resolved_action)
    # An explicit product condition must never be repurposed as a
    # manufacturer condition merely because a product-grain forecast was
    # requested.
    if re.search(r"(?:제품명|품목명|상품명|제품)\s+[^\s]+", source):
        return ""

    residual = re.sub(
        r"\d{4}[./-]?\d{1,2}[./-]?\d{0,2}|\d{4}년|\d{1,2}월",
        " ",
        source,
    )
    residual = re.sub(
        r"제약사|제조사|품목별|제품별|매출\s*예상|예상\s*매출|"
        r"매출\s*추세(?:\s*요약표)?|재고\s*부족\s*현황|"
        r"월\s*집계|오늘|어제|금일|전일|최근|기준|조회|검색|보여줘|알려줘|해줘",
        " ",
        residual,
    )
    from app.services.product_master_filter_contract import PRODUCT_PRESCRIPTION_SEMANTIC_TERMS
    for term in PRODUCT_PRESCRIPTION_SEMANTIC_TERMS:
        residual = re.sub(rf"(?:^|\s){re.escape(term)}(?=\s|$)", " ", residual, flags=re.IGNORECASE)
    tokens = re.findall(r"[가-힣A-Za-z][가-힣A-Za-z0-9_-]*", residual)
    return tokens[0] if len(tokens) == 1 else ""


def _resolve_analytics_manufacturer_filter(
    text: str,
    params: Dict[str, Any],
    intent: Dict[str, str],
    logger,
) -> Dict[str, Any]:
    """Resolve one product-grain Analytics manufacturer filter from the shared vendor set."""
    out = dict(params or {})
    if any(str(out.get(key) or "").strip() for key in ("maker_cd", "product_ven_cd", "manufacturer_cd")):
        return {"status": "not_needed", "params": out, "candidates": []}

    # A labelled product, vendor, stock location, or product-category filter
    # owns the residual phrase.  Only a genuinely unlabelled product-grain
    # question may ask the common vendor resolver to infer a manufacturer.
    if any(
        str(out.get(key) or "").strip()
        for key in (
            "physic_cd", "physic_nm",
            "ven_cd", "ven_nm", "buy_cd", "buy_nm", "order_cd", "order_nm",
            "real_ven_cd", "real_ven_nm", "cost_apply_cd", "cost_apply_nm",
            "stock_apply_cd", "stock_apply_nm", "stock_cd", "stock_nm",
            "product_group", "product_group_nm", "product_di", "product_di_nm",
            "product_di_semantic_group", "product_prescription_semantic",
            "product_class", "product_class_nm",
        )
    ) or any(out.get(key) for key in (
        "stock_cds", "stock_cd_list", "product_di_list", "product_class_list",
        "dashboard_product_di_list", "dashboard_product_class_list",
    )):
        return {"status": "not_needed", "params": out, "candidates": []}

    # Explicitly labelled manufacturer names are already safe name predicates.
    # Analytics services preserve them as Make_Ven.Rd03_Ven_Nm LIKE filters, so
    # do not turn a multi-match name scope into a single-code candidate choice.
    from app.services.io_nlq import _extract_io_compound_named_values

    explicit_maker = str(_extract_io_compound_named_values(text).get("maker_nm") or "").strip()
    named_maker = next(
        (
            str(out.get(key) or "").strip()
            for key in ("maker_nm", "product_ven_nm", "manufacturer_nm")
            if str(out.get(key) or "").strip()
        ),
        "",
    )
    if explicit_maker and named_maker:
        return {"status": "not_needed", "params": out, "candidates": []}

    search_text = _analytics_manufacturer_filter_text(text, out, intent)
    if not search_text:
        return {"status": "not_needed", "params": out, "candidates": []}

    allowed_roles = {"manufacturer"}
    started = time.perf_counter()
    try:
        from app.services.product_supplier_scope_service import resolve_common_vendor_candidates

        candidates = resolve_common_vendor_candidates(search_text)
        resolution_scope = "common_vendor"
        lookup_call_count = 1
    except Exception as exc:
        logger.info(
            "[nlq.entity_resolver] resolver_type=analytics_manufacturer status=error "
            "candidate_count=0 elapsed_ms=%s exception_class=%s final_decision=resolution_unavailable",
            int((time.perf_counter() - started) * 1000),
            type(exc).__name__,
        )
        return {
            "status": "resolution_unavailable",
            "params": out,
            "candidates": [],
            "entity_query": search_text,
            "entity_resolution_scope": "common_vendor",
            "entity_lookup_call_count": 1,
            "candidate_count_total": 0,
            "compatible_candidate_count": 0,
        }

    normalized = [
        {
            "code": str(row.get("entity_code") or "").strip(),
            "name": str(row.get("canonical_name") or "").strip(),
            "role": str(row.get("entity_role") or "").strip(),
            "role_source": str(row.get("role_source") or "").strip(),
        }
        for row in candidates
        if isinstance(row, dict) and str(row.get("entity_code") or "").strip()
    ]
    compatible = [row for row in normalized if row["role"] in allowed_roles]
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    resolution_meta = {
        "entity_query": search_text,
        "entity_resolution_scope": resolution_scope,
        "entity_lookup_call_count": lookup_call_count,
        "candidate_count_total": len(normalized),
        "compatible_candidate_count": len(compatible),
    }
    if not normalized:
        logger.info(
            "[nlq.entity_resolver] resolver_type=analytics_manufacturer status=%s "
            "candidate_count=%s elapsed_ms=%s exception_class= final_decision=%s",
            "not_found", 0, elapsed_ms, "not_found",
        )
        return {"status": "not_found", "params": out, "candidates": [], **resolution_meta}
    if not compatible:
        logger.info(
            "[nlq.entity_resolver] resolver_type=analytics_manufacturer status=role_mismatch "
            "candidate_count=%s elapsed_ms=%s exception_class= final_decision=role_mismatch",
            len(normalized), elapsed_ms,
        )
        return {"status": "role_mismatch", "params": out, "candidates": [], **resolution_meta}
    if len(compatible) > 1:
        logger.info(
            "[nlq.entity_resolver] resolver_type=analytics_manufacturer status=ambiguous "
            "candidate_count=%s elapsed_ms=%s exception_class= final_decision=candidate_required",
            len(compatible), elapsed_ms,
        )
        return {"status": "candidate_required", "params": out, "candidates": compatible, **resolution_meta}

    candidate = compatible[0]
    out.update({
        "maker_cd": candidate["code"],
        "product_ven_cd": candidate["code"],
        "maker_nm": candidate["name"],
        "product_ven_nm": candidate["name"],
        "resolved_kind": "manufacturer",
        "resolved_entity_types": ["manufacturer"],
    })
    logger.info(
        "[nlq.entity_resolver] resolver_type=analytics_manufacturer status=success "
        "candidate_count=1 elapsed_ms=%s exception_class= final_decision=resolved",
        elapsed_ms,
    )
    return {
        "status": "resolved",
        "params": out,
        "candidates": compatible,
        "resolved_entity_role": candidate["role"],
        "resolved_entity_code": candidate["code"],
        "resolved_entity_name": candidate["name"],
        **resolution_meta,
    }


def _analytics_manufacturer_resolution_payload(
    *,
    text: str,
    action: str,
    resolution: Dict[str, Any],
    intent: Dict[str, str],
) -> Dict[str, Any]:
    status = str(resolution.get("status") or "candidate_required")
    if status == "resolution_unavailable":
        message = "제조사 조건을 확인하는 중 오류가 발생했습니다. 제조사명을 명시해 다시 조회해 주세요."
        result_status = "resolution_unavailable"
        table = None
        title = "업체 조건 확인 필요"
    elif status == "not_found":
        message = "해당 조건과 일치하는 제조사를 찾지 못했습니다. 제조사명을 확인해 다시 조회해 주세요."
        result_status = "not_found"
        table = None
        title = "업체 조건 확인 필요"
    elif status == "role_mismatch":
        message = "입력한 업체명은 이 조회의 제조사 조건으로 사용할 수 없습니다. 제조사명을 명시해 다시 조회해 주세요."
        result_status = "role_mismatch"
        table = None
        title = "업체 조건 확인 필요"
    else:
        message = "제조사 조건을 하나로 확인할 수 없습니다. 제조사명을 더 구체적으로 입력해 주세요."
        result_status = "candidate_required"
        rows = list(resolution.get("candidates") or [])
        table = pd.DataFrame(rows, columns=["code", "name", "role"]) if rows else None
        title = "업체 조건 선택 필요"
    return {
        "final": True,
        "type": "text",
        "title": title,
        "action": action,
        "data": message,
        "message": message,
        "df": table,
        "meta": {
            "nlq": True,
            "nlq_query": text,
            "analysis_nlq": True,
            "analytics": True,
            "action": action,
            "requested_metric": intent["requested_metric"],
            "requested_grouping": intent["requested_grouping"],
            "resolved_action": action,
            "execution_status": result_status,
            "intent_validation_status": "not_checked",
            "consistency_flags": [],
            "result_status": result_status,
            "candidate_table": table is not None,
            "candidate_count": len(resolution.get("candidates") or []),
            "entity_query": str(resolution.get("entity_query") or ""),
            "entity_resolution_scope": str(resolution.get("entity_resolution_scope") or ""),
            "entity_lookup_call_count": int(resolution.get("entity_lookup_call_count") or 0),
            "candidate_count_total": int(resolution.get("candidate_count_total") or 0),
            "compatible_candidate_count": int(resolution.get("compatible_candidate_count") or 0),
            "row_count": 0,
            "row_count_total": 0,
            "llm_explanation_used": False,
        },
    }

#=============================================================================
# 분석/KPI NLQ 라우팅
# - _looks_like_analytics_nlq()로 판정된 문장은 _try_handle_analytics_nlq()로 처리한다.
# - action 해석 -> params 빌드 -> 서비스 함수 호출 -> 결과를 채팅으로 push
# - 서비스 함수는 dict 또는 str을 반환한다. dict인 경우 meta 필드를 포함할 수 있다.
# - meta 필드로 nlq_query, _force_push, _nlq_nonce 등을 전달해서 채팅에서 NLQ 결과임을 인식하게 한다.
def _try_handle_analytics_nlq(
    txt: str,
    *,
    room: Dict[str, Any],
    session_state: Dict[str, Any],
    make_ts: Callable[[], str],
    next_seq: Callable[[], int],
    logger,
) -> bool:
    """
    분석/KPI NLQ 라우팅.

    예:
    - 품목별 매출 추세 2025년 조회
    - 품목별 매출 추세 요약표 2025년 조회
    - 품목별 매출 예상 2025년 월집계 장부재고 조회
    - 품목별 재고부족현황 2025년 실재고 기준 조회
    """
    t = (txt or "").strip()
    if not t:
        return False

    action = _resolve_analytics_action(t)
    unsupported_metric = _unsupported_analytics_metric_guard(t)
    if unsupported_metric and not action:
        try:
            from app.ui.chat_middleware import push_sims_result_to_chat
        except Exception:
            logger.exception("[nlq.router] failed to import chat_middleware")
            return False
        payload = _analytics_grouping_guard_payload(text=t, guard=unsupported_metric)
        try:
            push_sims_result_to_chat(payload, str(payload["action"]))
        except Exception:
            logger.exception("[nlq.router] push unsupported analytics metric failed")
            return False
        logger.info(
            "[nlq.router] analytics metric blocked requested_metric=%s requested_grouping=%s",
            unsupported_metric["requested_metric"],
            unsupported_metric["requested_grouping"],
        )
        return True
    if not action:
        return False

    try:
        from app.ui.chat_middleware import push_sims_result_to_chat
    except Exception:
        logger.exception("[nlq.router] failed to import chat_middleware")
        return False

    from app.services.io_nlq import _has_explicit_all_stock_locations
    if _has_explicit_all_stock_locations(t):
        message = "분석/KPI에서는 전체창고 명령을 사용하지 않습니다. 재고위치를 지정하지 않으면 저장된 기본 위치로 조회됩니다."
        push_sims_result_to_chat({
            "final": True, "type": "text", "title": action, "action": action,
            "data": message, "message": message,
            "meta": {"nlq": True, "analysis_nlq": True, "result_status": "input_required",
                     "input_required": True, "service_call_skipped": True,
                     "row_count": 0, "row_count_total": 0,
                     "stock_scope_reason": "all_stock_unsupported"},
        }, action)
        return True

    grouping_guard = _analytics_grouping_guard(t, action)
    if grouping_guard:
        payload = _analytics_grouping_guard_payload(text=t, guard=grouping_guard)
        try:
            push_sims_result_to_chat(payload, str(payload["action"]))
        except Exception:
            logger.exception("[nlq.router] push blocked analytics grouping failed")
            return False
        logger.info(
            "[nlq.router] analytics grouping blocked guard_status=%s requested_metric=%s "
            "requested_grouping=%s resolved_action=%s consistency_flag=%s",
            grouping_guard["guard_status"],
            grouping_guard["requested_metric"],
            grouping_guard["requested_grouping"],
            grouping_guard["resolved_action"],
            grouping_guard["consistency_flag"],
        )
        return True

    try:
        fn = _get_analytics_handler(action)
    except Exception:
        logger.exception("[nlq.router] failed to import analytics handler")
        return False

    if not callable(fn):
        return False

    from app.services.erp_table_query_service import FilterInputError
    try:
        params = _build_analytics_params(t, action)
    except FilterInputError as exc:
        push_sims_result_to_chat({
            "final": True, "type": "text", "title": action, "action": action,
            "data": str(exc), "message": str(exc),
            "meta": {"nlq": True, "result_status": "input_required",
                     "service_call_skipped": True, "source_call_count": 0},
        }, action)
        return True
    unsupported_filters = _unsupported_customer_forecast_filters(action, params, t)
    if unsupported_filters:
        payload = _customer_forecast_filter_guard_payload(t, action, params, unsupported_filters)
        push_sims_result_to_chat(payload, action)
        logger.info("[nlq.router] analytics explicit filters blocked action=%s filter_count=%s erp_call_count=0", action, len(unsupported_filters))
        return True
    if (
        (_analytics_nlq_code_values(params, "stock_cd_list")
         or _analytics_nlq_name_values(params, "stock_cd_list"))
        and "stock_cd_list" not in _ANALYTICS_NLQ_DEFAULT_KEYS.get(action, set())
    ):
        params["__analytics_stock_scope_error"] = {
            "reason": "unsupported_action", "allowed_codes": [],
        }
    if params.pop("_product_prescription_semantic_conflict", False):
        message = "전문약과 일반약 제품구분이 함께 지정되었습니다. 한 가지 제품구분만 지정해 다시 조회해 주세요."
        payload = {
            "final": True,
            "type": "text",
            "title": "제품구분 조건 확인 필요",
            "action": action,
            "params": params,
            "data": message,
            "message": message,
            "meta": {
                "nlq": True,
                "analysis_nlq": True,
                "result_status": "input_required",
                "input_required": True,
                "service_call_skipped": True,
                "notice_codes": ["product_prescription_semantic_conflict"],
                "row_count": 0,
                "row_count_total": 0,
            },
        }
        push_sims_result_to_chat(payload, action)
        return True
    analytics_intent = _analytics_intent_for_action(action, t)
    manufacturer_resolution = _resolve_analytics_manufacturer_filter(
        t,
        params,
        analytics_intent,
        logger,
    )
    if manufacturer_resolution["status"] in {
        "candidate_required",
        "resolution_unavailable",
        "not_found",
        "role_mismatch",
    }:
        payload = _analytics_manufacturer_resolution_payload(
            text=t,
            action=action,
            resolution=manufacturer_resolution,
            intent=analytics_intent,
        )
        try:
            push_sims_result_to_chat(payload, action)
        except Exception:
            logger.exception("[nlq.router] push analytics manufacturer resolution payload failed")
            return False
        return True
    params = dict(manufacturer_resolution["params"])
    from app.services.io_nlq import apply_nlq_default_period_policy

    params, period_policy = apply_nlq_default_period_policy(params, action)
    _log_nlq_period_policy(logger, action, period_policy, params)
    params = _apply_company_default_to_analytics_nlq(
        params,
        text=t,
        action=action,
        session_state=session_state,
        logger=logger,
    )
    if message := params.get("__analytics_filter_error"):
        push_sims_result_to_chat({
            "final": True, "type": "text", "title": action, "action": action,
            "data": message, "message": message,
            "meta": {"nlq": True, "result_status": "input_required",
                     "service_call_skipped": True, "source_call_count": 0},
        }, action)
        return True
    from app.services.analytics_sales_trend_service import normalize_analytics_stock_source_params
    params = normalize_analytics_stock_source_params(params)
    adapter_sources = dict(params.pop("__analysis_default_sources", {}) or {})
    service_params = dict(params)
    log_summary = _analytics_nlq_param_log_summary(service_params, adapter_sources)

    stock_scope_error = service_params.pop("__analytics_stock_scope_error", None)
    if stock_scope_error:
        choices = ", ".join(
            f"{code} ({name})" if name else code
            for code, name in zip(
                stock_scope_error.get("allowed_codes") or [],
                stock_scope_error.get("allowed_names") or [""] * len(stock_scope_error.get("allowed_codes") or []),
            )
        )
        reason = stock_scope_error.get("reason")
        if reason == "unsupported_action":
            message = "이 분석은 재고위치 조건을 지원하지 않습니다. 재고위치별 조회는 품목별 매출 추세 분석을 사용해 주세요."
        elif reason == "location_name_ambiguous":
            message = "여러 저장된 재고위치가 일치합니다. 코드 또는 정확한 이름으로 다시 지정해 주세요."
        else:
            message = "재고위치를 확인할 수 없습니다. 이 KPI에 저장된 재고위치로 다시 지정해 주세요."
        if choices:
            message += f" 선택 가능한 위치: {choices}"
        payload = {
            "final": True, "type": "text", "title": action, "action": action,
            "params": service_params, "data": message, "message": message,
            "meta": {
                "nlq": True, "analysis_nlq": True, "analytics": True,
                "result_status": "input_required", "input_required": True,
                "service_call_skipped": True, "row_count": 0, "row_count_total": 0,
                "stock_scope_reason": stock_scope_error.get("reason"),
            },
        }
        push_sims_result_to_chat(payload, action)
        return True

    if service_params.pop("__company_io_missing", False):
        payload = {
            "final": True,
            "type": "text",
            "title": action,
            "action": action,
            "params": service_params,
            "data": "회사 공통 분석용 입출고구분이 설정되지 않았습니다. Dashboard 공통조건에서 설정 후 저장해 주세요.",
            "message": "회사 공통 분석용 입출고구분이 설정되지 않았습니다. Dashboard 공통조건에서 설정 후 저장해 주세요.",
            "meta": {
                "nlq": True,
                "analysis_nlq": True,
                "analytics": True,
                "action": action,
                "io_gu_source": "company_default",
                "company_io_required": True,
                "row_count": 0,
                "row_count_total": 0,
                "period_policy": period_policy,
                "result_status": "input_required",
                "execution_status": "input_required",
                "service_call_skipped": True,
            },
        }
        push_sims_result_to_chat(payload, action)
        return True

    try:
        payload = fn(service_params)
    except Exception as e:
        logger.exception(
            "[nlq.router] analytics service failed action=%r stock_mode_present=%s stock_cd_count=%s "
            "product_di_count=%s product_class_count=%s default_condition_count=%s "
            "explicit_condition_count=%s explicit_clear_count=%s",
            action,
            log_summary["stock_mode_present"], log_summary["stock_cd_count"],
            log_summary["product_di_count"], log_summary["product_class_count"],
            log_summary["default_condition_count"], log_summary["explicit_condition_count"],
            log_summary["explicit_clear_count"],
        )

        payload = {
            "final": True,
            "type": "text",
            "title": f"{action} 오류",
            "action": action,
            "params": service_params,
            "data": f"{action} 처리 중 오류가 발생했습니다: {e}",
            "message": f"{action} 처리 중 오류가 발생했습니다: {e}",
            "meta": {
                "nlq": True,
                "analysis_nlq": True,
                "analytics": True,
                "action": action,
                "row_count": 0,
                "row_count_total": 0,
                "condition": "",
                "query_summary": "",
                "period_policy": period_policy,
                "result_status": "error",
                "execution_status": "error",
            },
        }

        try:
            push_sims_result_to_chat(payload, action)
        except Exception:
            logger.exception("[nlq.router] push analytics error payload failed action=%r", action)

        return True

    if not isinstance(payload, dict):
        payload = {
            "final": True,
            "type": "text",
            "title": action,
            "action": action,
            "params": params,
            "data": str(payload),
            "message": str(payload),
        }

    payload.setdefault("title", action)
    payload.setdefault("action", action)
    payload_params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
    effective_params = {**service_params, **payload_params}
    payload["params"] = effective_params

    meta = dict(payload.get("meta") or {})
    final_result_status = _finalize_analytics_result_status(meta)
    intent_validation = _analytics_success_intent_validation(
        action=action,
        payload=payload,
        analytics_intent=analytics_intent,
    )
    source_summary = _analytics_nlq_condition_sources(effective_params, adapter_sources)
    if source_summary:
        existing_summary = str(meta.get("query_summary") or meta.get("condition") or "").strip()
        merged_summary = _merge_analytics_nlq_condition_summary(existing_summary, source_summary)
        meta["query_summary"] = merged_summary
        meta["condition"] = merged_summary
    analytics_condition_sources = {
        key: (
            "company_default" if source == "default"
            else "explicit_clear" if source == "explicit_clear"
            else "explicit"
        )
        for key, source in adapter_sources.items()
    }
    analytics_period_source = (
        "explicit" if bool(period_policy.get("explicit_period_present")) else "action_default"
    )
    for key in ("date_from", "date_to", "month_from", "month_to"):
        if effective_params.get(key) not in (None, ""):
            analytics_condition_sources.setdefault(key, analytics_period_source)
    meta.update({
        "nlq": True,
        "nlq_query": txt,
        "_force_push": True,
        "_nlq_nonce": str(uuid.uuid4()),
        "analysis_nlq": True,
        "period_policy": period_policy,
        "source_mode": str(effective_params.get("source_mode") or ""),
        "stock_mode": str(effective_params.get("stock_mode") or ""),
        "requested_metric": analytics_intent["requested_metric"],
        "requested_grouping": analytics_intent["requested_grouping"],
        "resolved_action": action,
        "execution_status": final_result_status,
        "result_status": final_result_status,
        "condition_sources": analytics_condition_sources,
        **intent_validation,
    })
    for key in (
        "entity_query",
        "entity_resolution_scope",
        "entity_lookup_call_count",
        "candidate_count_total",
        "compatible_candidate_count",
        "resolved_entity_role",
        "resolved_entity_code",
        "resolved_entity_name",
    ):
        if key in manufacturer_resolution:
            meta[key] = manufacturer_resolution[key]
    payload["meta"] = meta

    try:
        push_sims_result_to_chat(payload, action)
    except Exception:
        logger.exception("[nlq.router] push analytics result failed action=%r", action)
        return False

    session_state["__sims_last_nlq_action"] = action
    session_state["__sims_last_nlq_params"] = effective_params
    session_state["__scroll_to_msg"] = (
        session_state.get("__sims_last_msg_id") or session_state.get("__scroll_to_msg")
    )

    log_summary = _analytics_nlq_param_log_summary(effective_params, adapter_sources)
    logger.info(
        "[nlq.router] analytics handled action=%r stock_mode_present=%s stock_cd_count=%s "
        "product_di_count=%s product_class_count=%s default_condition_count=%s "
        "explicit_condition_count=%s explicit_clear_count=%s",
        action,
        log_summary["stock_mode_present"], log_summary["stock_cd_count"],
        log_summary["product_di_count"], log_summary["product_class_count"],
        log_summary["default_condition_count"], log_summary["explicit_condition_count"],
        log_summary["explicit_clear_count"],
    )
    return True

def _io_has_period_params(params: Dict[str, Any]) -> bool:
    """IO/NLQ params에 기간/월 조건이 이미 있는지 확인."""
    p = params or {}
    return any(
        str(p.get(k) or "").strip()
        for k in ("date_from", "date_to", "month_from", "month_to")
    )


def _apply_io_recent_1month_default(
    params: Dict[str, Any],
    action: str,
) -> Dict[str, Any]:
    """
    IO/NLQ 기본기간 보정.

    원칙:
    - 기간 조건이 없으면 최근 1개월을 자동 적용한다.
    - 화면 표시는 기존처럼 200건만 표시한다.
    - LLM/다운로드는 이 조회조건 전체 건을 기준으로 한다.
    """
    from app.services.io_nlq import apply_nlq_default_period_policy

    out, policy = apply_nlq_default_period_policy(params, action)
    if bool(policy.get("auto_applied")):
        return out

    out = dict(params or {})

    if _io_has_period_params(out):
        return out

    default_actions = {
        "입고명세 조회",
        "출고명세 조회",
        "거래명세서 공통 조회",
        "세금계산서 공통 조회",
        "입고↔거래명세서 검증",
        "입고↔세금계산서 검증",
        "출고↔거래명세서 검증",
        "출고↔세금계산서 검증",
        "실재고월집계 조회",
        "장부재고월집계 조회",
    }

    if str(action or "").strip() not in default_actions:
        return out

    today = dt.date.today()
    date_from = today - dt.timedelta(days=30)
    date_to = today

    out["date_from"] = date_from.strftime("%Y%m%d")
    out["date_to"] = date_to.strftime("%Y%m%d")
    out["month_from"] = date_from.strftime("%Y%m")
    out["month_to"] = date_to.strftime("%Y%m")

    # 조회조건 표시용 플래그
    out["_default_recent_1month_applied"] = "Y"

    return out


def _apply_io_period_policy(
    params: Dict[str, Any],
    action: str,
    condition_sources: Dict[str, Any] | None = None,
) -> tuple[Dict[str, Any], Dict[str, Any]]:
    """Apply the canonical policy and retain its display/logging metadata."""
    from app.services.io_nlq import apply_nlq_default_period_policy

    return apply_nlq_default_period_policy(
        params,
        action,
        condition_sources=condition_sources,
    )


def _log_nlq_period_policy(logger, action: str, policy: Dict[str, Any], params: Dict[str, Any]) -> None:
    """Emit count-only period-policy diagnostics for IO and analytics NLQ."""
    logger.info(
        "[nlq.period_policy] action=%r action_class=%s explicit_period_present=%s "
        "explicit_condition_names=%s explicit_condition_count=%s default_policy=%s "
        "policy_reason=%s final_date_from=%s final_date_to=%s auto_applied=%s",
        action,
        policy.get("action_class"),
        policy.get("explicit_period_present"),
        policy.get("explicit_condition_names"),
        policy.get("explicit_condition_count"),
        policy.get("default_policy"),
        policy.get("policy_reason"),
        policy.get("final_date_from") or params.get("date_from"),
        policy.get("final_date_to") or params.get("date_to"),
        policy.get("auto_applied"),
    )


def _fmt_io_yyyymmdd(value: Any) -> str:
    s = re.sub(r"[^0-9]", "", str(value or ""))
    if len(s) == 8:
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return str(value or "").strip()


def _fmt_io_yyyymm(value: Any) -> str:
    s = re.sub(r"[^0-9]", "", str(value or ""))
    if len(s) == 6:
        return f"{s[:4]}-{s[4:6]}"
    return str(value or "").strip()


def _first_clean_value(*values: Any) -> str:
    for v in values:
        s = str(v or "").strip()
        if s:
            return s
    return ""


def _append_code_name(parts: list[str], label: str, code: Any = "", name: Any = "") -> None:
    code_s = str(code or "").strip()
    name_s = str(name or "").strip()

    if code_s and name_s:
        parts.append(f"{label} {code_s} {name_s}")
    elif code_s:
        parts.append(f"{label} {code_s}")
    elif name_s:
        parts.append(f"{label} {name_s}")


def _period_policy_summary_label(period_policy: Dict[str, Any] | None) -> str:
    policy = dict(period_policy or {})
    policy_name = str(policy.get("default_policy") or "")
    if not bool(policy.get("auto_applied")):
        return {
            "today": "사용자 지정일",
            "calendar_month": "사용자 지정월",
            "rolling_1month": "사용자 지정기간(최근 1개월)",
            "explicit_period": "사용자 지정기간",
        }.get(policy_name, "")
    if policy_name == "rolling_1month":
        condition_labels = {
            "manufacturer": "제약사 조건",
            "product": "제품 조건",
            "vendor": "거래처 조건",
            "stock": "재고위치 조건",
            "salesperson": "영업사원 조건",
            "region": "지역 조건",
            "io_type": "입출고구분 조건",
            "product_category": "제품분류 조건",
            "unlabeled_search": "통합검색 조건",
        }
        names = list(policy.get("explicit_condition_names") or [])
        return f"최근 1개월 자동적용({condition_labels.get(str(names[0]), '명시 조건')})"
    return {
        "completed_6months": "직전 완료 6개월 자동적용",
        "current_evaluation_completed_6months": "평가일 현재 / 수요 직전 완료 6개월 자동적용",
        "today": "오늘 자동적용(추가 조건 없음)",
        "recent_1day": "최근 1일 자동적용(추가 조건 없음)",
        "recent_7days": "최근 7일 자동적용(단일 제품 수불)",
        "current_month_inventory": "현재월 자동적용(재고 월조회)",
        "current_month_snapshot": "기본월 자동적용",
    }.get(str(policy.get("default_policy") or ""), "기본기간 자동적용")


def _begin_sims_nlq_response_timing(session_state: Dict[str, Any]) -> None:
    """Record the request boundary once, before a routed SIMS NLQ does work."""
    started_at = dt.datetime.now().astimezone().isoformat(timespec="milliseconds")
    session_state["__sims_nlq_response_timing"] = {
        "request_started_at": started_at,
        "request_started_monotonic": time.monotonic(),
    }


def _build_io_query_summary(
    action: str,
    params: Dict[str, Any],
    period_policy: Dict[str, Any] | None = None,
    condition_sources: Dict[str, Any] | None = None,
) -> str:
    """
    IO / 명세서 / 재고 NLQ 공통 조회조건 표시용 summary.

    목적:
    - 입고명세/출고명세/공통조회/월집계/검증 payload에도
      meta.query_summary, meta.summary_md를 공통으로 제공한다.
    - 제품수불/제품재고처럼 이미 query_summary가 있는 payload는 건드리지 않는다.
    """
    p = dict(params or {})
    parts: list[str] = []

    # 기간
    date_from = str(p.get("date_from") or "").strip()
    date_to = str(p.get("date_to") or "").strip()
    if date_from or date_to:
        if date_from and date_to and date_from != date_to:
            parts.append(f"기간 {_fmt_io_yyyymmdd(date_from)} ~ {_fmt_io_yyyymmdd(date_to)}")
        else:
            parts.append(f"기간 {_fmt_io_yyyymmdd(date_from or date_to)}")

    # 기준월
    month_from = str(p.get("month_from") or "").strip()
    month_to = str(p.get("month_to") or "").strip()
    if month_from or month_to:
        if month_from and month_to and month_from != month_to:
            parts.append(f"기준월 {_fmt_io_yyyymm(month_from)} ~ {_fmt_io_yyyymm(month_to)}")
        else:
            parts.append(f"기준월 {_fmt_io_yyyymm(month_from or month_to)}")

    # 순번류
    if p.get("in_seq"):
        parts.append(f"입고순번 {p.get('in_seq')}")
    if p.get("out_seq"):
        parts.append(f"출고순번 {p.get('out_seq')}")
    if p.get("trans_seq"):
        parts.append(f"거래명세서순번 {p.get('trans_seq')}")
    if p.get("tax_seq"):
        parts.append(f"세금계산서순번 {p.get('tax_seq')}")

    # 구분류
    trans_di = str(p.get("trans_di") or "").strip()
    if trans_di:
        trans_label = {"1": "매입분", "3": "매출분"}.get(trans_di, trans_di)
        parts.append(f"거래명세서구분 {trans_label}")

    tax_di = str(p.get("tax_di") or "").strip()
    if tax_di:
        tax_label = {
            "1": "매입",
            "2": "회계매입",
            "3": "매출",
            "4": "회계매출",
        }.get(tax_di, tax_di)
        parts.append(f"세금계산서구분 {tax_label}")

    io_gu_prefix = str(p.get("io_gu_prefix") or "").strip()
    if io_gu_prefix:
        parts.append(f"입출고구분앞자리 {io_gu_prefix}")

    stock_side = str(p.get("stock_side") or "").strip()
    if stock_side:
        stock_side_label = {"in": "입고/매입", "out": "출고/매출"}.get(stock_side, stock_side)
        parts.append(f"집계방향 {stock_side_label}")

    # 제품/거래처
    _append_code_name(parts, "제품", p.get("physic_cd"), p.get("physic_nm"))
    _append_code_name(parts, "거래처", p.get("ven_cd"), _first_clean_value(p.get("ven_nm"), p.get("ven_nm_display")))

    # 거래처/제품 관련 참조 조건
    maker_cd = _first_clean_value(p.get("maker_cd"), p.get("product_ven_cd"))
    maker_nm = _first_clean_value(p.get("maker_nm"), p.get("product_ven_nm"))
    _append_code_name(parts, "제조사", maker_cd, maker_nm)

    _append_code_name(parts, "발주처", p.get("order_cd"), p.get("order_nm"))
    _append_code_name(parts, "매입처", p.get("buy_cd"), p.get("buy_nm"))
    _append_code_name(parts, "실납처", p.get("real_ven_cd"), p.get("real_ven_nm"))
    _append_code_name(parts, "영업사원", p.get("sales_man"), p.get("sales_man_nm"))

    sources = dict(condition_sources or {})
    unlabeled_source = str(
        sources.get("unlabeled_name") or sources.get("nlq_unlabeled_name") or ""
    ).strip().lower()
    unlabeled_name = str(p.get("nlq_unlabeled_name") or "").strip()
    if unlabeled_name and unlabeled_source in {"explicit", "explicit_clear"}:
        parts.append(f"통합검색 {unlabeled_name}")

    # 제품/거래처 분류
    if p.get("product_group_nm"):
        parts.append(f"제품그룹명 {p.get('product_group_nm')}")
    if p.get("product_di_nm"):
        parts.append(f"제품구분명 {p.get('product_di_nm')}")
    if p.get("product_class_nm"):
        parts.append(f"제품분류명 {p.get('product_class_nm')}")
    if p.get("ven_group_nm"):
        parts.append(f"거래처그룹명 {p.get('ven_group_nm')}")
    if p.get("ven_kind_nm"):
        parts.append(f"거래처종류명 {p.get('ven_kind_nm')}")

    # 등록/수정자
    if p.get("add_nm"):
        parts.append(f"등록자 {p.get('add_nm')}")
    if p.get("mod_nm"):
        parts.append(f"수정자 {p.get('mod_nm')}")

    # 재고위치
    stock_cds = p.get("stock_cds")
    if isinstance(stock_cds, (list, tuple)) and stock_cds:
        parts.append("재고위치 " + ",".join(str(x) for x in stock_cds if str(x).strip()))
    elif p.get("stock_cd"):
        parts.append(f"재고위치 {p.get('stock_cd')}")
    if p.get("stock_nm"):
        parts.append(f"재고위치명 {p.get('stock_nm')}")

    _append_code_name(parts, "재고적용처", p.get("stock_apply_cd"), p.get("stock_apply_nm"))

    # 제품수불/제품재고 기준류
    if p.get("stock_mode"):
        parts.append(f"기준 {p.get('stock_mode')}")
    if p.get("flow_scope"):
        parts.append(f"범위 {p.get('flow_scope')}")
    if p.get("date_basis"):
        parts.append(f"기준일자 {p.get('date_basis')}")
    if p.get("group_basis"):
        parts.append(f"집계기준 {p.get('group_basis')}")
    if p.get("price_mode"):
        parts.append(f"단가기준 {p.get('price_mode')}")

    # 검증/불일치
    if str(p.get("only_mismatch") or "").upper() == "Y":
        parts.append("불일치만")
    if str(p.get("only_mismatch_trans") or "").upper() == "Y":
        parts.append("거래명세서 불일치만")
    if str(p.get("only_mismatch_tax") or "").upper() == "Y":
        parts.append("세금계산서 불일치만")

    # The canonical policy owns the label for NLQ routes. Legacy parser
    # markers remain only for existing callers without policy metadata.
    policy_label = _period_policy_summary_label(period_policy)
    if policy_label:
        parts.append(policy_label)
    elif period_policy is None:
        if str(p.get("_default_recent_1month_applied") or "").upper() == "Y":
            parts.append("최근 1개월 자동적용")
        elif str(p.get("_default_date_applied") or "").upper() == "Y":
            parts.append("기본기간 자동적용")

        if str(p.get("_default_month_applied") or "").upper() == "Y":
            parts.append("기본월 자동적용")
        if str(p.get("_year_month_range_applied") or "").upper() == "Y":
            parts.append("연도기간 자동적용")


    return " / ".join(str(x).strip() for x in parts if str(x).strip())

def _io_payload_to_df(payload: Dict[str, Any]) -> pd.DataFrame | None:
    """IO payload에서 LLM 요약용 DataFrame을 최대한 안전하게 꺼낸다."""
    if not isinstance(payload, dict):
        return None

    for key in ("df_display", "df", "data"):
        obj = payload.get(key)
        if isinstance(obj, pd.DataFrame):
            return obj

    records = payload.get("records")
    columns = payload.get("columns")
    if isinstance(records, list) and records:
        try:
            if isinstance(columns, list) and columns:
                return pd.DataFrame.from_records(records, columns=columns)
            return pd.DataFrame.from_records(records)
        except Exception:
            return None

    meta = payload.get("meta") or {}
    records = meta.get("df")
    columns = meta.get("columns")
    if isinstance(records, list) and records:
        try:
            if isinstance(columns, list) and columns:
                return pd.DataFrame.from_records(records, columns=columns)
            return pd.DataFrame.from_records(records)
        except Exception:
            return None

    return None


def _io_to_num(value: Any) -> float:
    """문자/콤마/단위가 섞인 값을 숫자로 변환한다."""
    if value is None:
        return 0.0

    s = str(value).strip()
    if not s or s in {"None", "nan", "NaN", "<NA>", "NaT"}:
        return 0.0

    s = (
        s.replace(",", "")
        .replace("원", "")
        .replace("개", "")
        .replace("건", "")
        .replace("%", "")
        .strip()
    )

    try:
        return float(s)
    except Exception:
        return 0.0


def _io_sum_by_columns(df: pd.DataFrame | None, candidates: list[str]) -> float:
    """후보 컬럼명 중 존재하는 첫 컬럼의 합계를 구한다."""
    if not isinstance(df, pd.DataFrame) or df.empty:
        return 0.0

    for col in candidates:
        if col in df.columns:
            try:
                return float(df[col].map(_io_to_num).sum())
            except Exception:
                return 0.0

    return 0.0


def _io_last_by_columns(df: pd.DataFrame | None, candidates: list[str]) -> float:
    """후보 컬럼명 중 존재하는 첫 컬럼의 마지막 값을 구한다."""
    if not isinstance(df, pd.DataFrame) or df.empty:
        return 0.0

    for col in candidates:
        if col in df.columns:
            try:
                s = df[col].map(_io_to_num)
                if len(s) > 0:
                    return float(s.iloc[-1])
            except Exception:
                return 0.0

    return 0.0


def _io_fmt_num(value: Any) -> str:
    n = _io_to_num(value)
    if abs(n - int(n)) < 1e-9:
        return f"{int(n):,}"
    return f"{n:,.2f}".rstrip("0").rstrip(".")


def _product_info_label(product_info: Any, params: Dict[str, Any]) -> str:
    """제품수불현황 LLM 요약용 제품 표시 문자열."""
    if isinstance(product_info, dict):
        code = str(
            product_info.get("제품코드")
            or product_info.get("physic_cd")
            or product_info.get("product_code")
            or product_info.get("code")
            or ""
        ).strip()

        name = str(
            product_info.get("제품명")
            or product_info.get("physic_nm")
            or product_info.get("product_name")
            or product_info.get("name")
            or ""
        ).strip()

        standard = str(product_info.get("규격") or product_info.get("standard") or "").strip()
        maker = str(product_info.get("제조사명") or product_info.get("maker_nm") or "").strip()

        parts = []
        if code or name:
            parts.append(f"{code} {name}".strip())
        if standard:
            parts.append(f"규격 {standard}")
        if maker:
            parts.append(f"제조사 {maker}")

        if parts:
            return " / ".join(parts)

    physic_cd = str(params.get("physic_cd") or "").strip()
    physic_nm = str(params.get("physic_nm") or "").strip()

    if physic_cd and physic_nm:
        return f"{physic_cd} {physic_nm}"
    if physic_cd:
        return f"제품코드 {physic_cd}"
    if physic_nm:
        return f"제품명 {physic_nm}"

    return "제품 미지정"

#=============================================================================
# 제품수불현황 LLM 요약 보강
# - 제품수불현황 NLQ에 대해 LLM이 핵심 수치를 바로 이해할 수 있도록 meta에 요약 정보를 보강한다.
# - 후보표(candidate_table)는 실제 수불표가 아니므로 별도 안내 요약만 제공한다.
# - 제품수불현황이 아닌 다른 NLQ 결과는 건드리지 않는다.
def _ensure_product_flow_llm_summary(
    payload: Dict[str, Any],
    action: str,
    params: Dict[str, Any],
    query_summary: str,
) -> Dict[str, Any]:
    """
    제품수불현황 payload에 LLM 분석용 요약 meta를 보강한다.

    목표:
    - LLM이 표 전체를 보지 않아도 이월/입고/출고/재고 핵심 수치를 이해하게 한다.
    - 후보표(candidate_table)는 실제 수불표가 아니므로 별도 안내 요약만 제공한다.
    """
    if action != "제품수불현황 조회" or not isinstance(payload, dict):
        return payload

    meta = dict(payload.get("meta") or {})
    df = _io_payload_to_df(payload)

    row_count = int(meta.get("row_count_total") or meta.get("row_count") or (len(df) if isinstance(df, pd.DataFrame) else 0) or 0)

    if bool(meta.get("input_required")):
        meta.setdefault("result_status", "input_required")
        meta["llm_summary_kind"] = "product_flow_input_required"
        meta["analysis_type"] = "product_flow"
        payload["meta"] = meta
        return payload

    # 후보표는 실제 수불표가 아니라 제품 선택 안내표다.
    if bool(meta.get("candidate_table")):
        meta.setdefault("result_status", "candidate_required")
        candidate_count = row_count
        summary_md = (
            f"조회조건: {query_summary}\n\n"
            "### 제품 후보 선택 안내\n"
            f"- 후보 제품수: **{candidate_count:,}건**\n"
            "- 원하는 제품 번호를 입력하면 해당 제품으로 제품수불현황을 조회합니다.\n"
            "- 취소하려면 `취소`를 입력합니다."
        )

        meta["summary_md"] = summary_md
        meta["llm_summary_kind"] = "product_flow_candidate"
        meta["analysis_type"] = "product_flow_candidate"
        meta["product_flow_candidate_count"] = candidate_count
        meta.setdefault("message", "제품 후보를 선택하세요.")

        payload["meta"] = meta
        payload.setdefault("message", "제품 후보를 선택하세요.")
        return payload

    # 실제 제품수불표 요약
    product_info = meta.get("product_info") or {}
    product_label = _product_info_label(product_info, params)

    carry_qty = meta.get("carry_qty")
    in_qty = meta.get("in_qty")
    out_qty = meta.get("out_qty")
    stock_qty = meta.get("stock_qty")

    if carry_qty is None:
        carry_qty = _io_last_by_columns(df, ["이월재고", "이월재고수량", "전월재고", "기초재고"])
    if in_qty is None:
        in_qty = _io_sum_by_columns(df, ["입고수량", "매입수량", "입고", "매입"])
    if out_qty is None:
        out_qty = _io_sum_by_columns(df, ["출고수량", "매출수량", "출고", "매출"])
    if stock_qty is None:
        stock_qty = _io_last_by_columns(df, ["재고수량", "현재고", "현재재고", "잔고수량", "잔량"])

    stock_mode = str(meta.get("stock_mode") or params.get("stock_mode") or "").strip()
    date_basis = str(meta.get("date_basis") or params.get("date_basis") or "").strip()
    flow_scope = str(meta.get("flow_scope") or params.get("flow_scope") or "").strip()

    basis_parts = []
    if stock_mode:
        basis_parts.append(f"수불기준 {stock_mode}")
    if date_basis:
        basis_parts.append(f"일자기준 {date_basis}")
    if flow_scope:
        basis_parts.append(f"조회범위 {flow_scope}")

    basis_text = " / ".join(basis_parts) if basis_parts else "기준 미지정"

    flow_summary = {
        "product": product_label,
        "row_count": row_count,
        "query_summary": query_summary,
        "stock_mode": stock_mode,
        "date_basis": date_basis,
        "flow_scope": flow_scope,
        "carry_qty": _io_to_num(carry_qty),
        "in_qty": _io_to_num(in_qty),
        "out_qty": _io_to_num(out_qty),
        "stock_qty": _io_to_num(stock_qty),
    }

    summary_md = (
        f"조회조건: {query_summary}\n\n"
        "### 제품수불현황 요약\n"
        f"- 제품: **{product_label}**\n"
        f"- 기준: {basis_text}\n"
        f"- 조회건수: **{row_count:,}건**\n"
        f"- 이월재고: **{_io_fmt_num(carry_qty)}**\n"
        f"- 입고수량: **{_io_fmt_num(in_qty)}**\n"
        f"- 출고수량: **{_io_fmt_num(out_qty)}**\n"
        f"- 재고수량: **{_io_fmt_num(stock_qty)}**"
    )

    meta["summary_md"] = summary_md
    meta["llm_summary_kind"] = "product_flow_summary"
    meta["analysis_type"] = "product_flow"
    meta["flow_summary"] = flow_summary

    # LLM context builder가 meta 중심으로 보게 하기 위한 직접 키도 같이 제공
    meta["carry_qty"] = flow_summary["carry_qty"]
    meta["in_qty"] = flow_summary["in_qty"]
    meta["out_qty"] = flow_summary["out_qty"]
    meta["stock_qty"] = flow_summary["stock_qty"]
    meta["product_label"] = product_label

    payload["meta"] = meta
    payload.setdefault("message", "제품수불현황 조회 결과입니다.")
    return payload


def _io_text_value(value: Any) -> str:
    """LLM 요약용 안전 문자열."""
    try:
        if value is None:
            return ""
        s = str(value).strip()
        if s in {"", "None", "nan", "NaN", "<NA>", "NaT"}:
            return ""
        return s
    except Exception:
        return ""


def _io_first_by_columns(df: pd.DataFrame | None, candidates: list[str]) -> str:
    """후보 컬럼명 중 존재하는 첫 컬럼의 첫 번째 유효 문자열을 구한다."""
    if not isinstance(df, pd.DataFrame) or df.empty:
        return ""

    for col in candidates:
        if col not in df.columns:
            continue

        try:
            for v in df[col].tolist():
                s = _io_text_value(v)
                if s:
                    return s
        except Exception:
            return ""

    return ""


def _io_distinct_count_by_columns(df: pd.DataFrame | None, candidates: list[str]) -> int:
    """후보 컬럼명 중 존재하는 첫 컬럼의 distinct count."""
    if not isinstance(df, pd.DataFrame) or df.empty:
        return 0

    for col in candidates:
        if col not in df.columns:
            continue

        try:
            s = df[col].map(_io_text_value)
            s = s[s != ""]
            return int(s.nunique())
        except Exception:
            return 0

    return 0

# 제품재고현황 LLM 요약 보강
# - 제품재고현황 NLQ에 대해 LLM이 핵심 수치를 바로 이해할 수 있도록 meta에 요약 정보를 보강한다.    
def _io_top_records_by_stock_qty(df: pd.DataFrame | None, limit: int = 10) -> list[dict]:
    """
    제품재고현황 LLM용 대표 목록.
    재고수량이 적은 순서로 제품/재고위치/수량/금액만 작게 제공한다.
    """
    if not isinstance(df, pd.DataFrame) or df.empty:
        return []

    qty_col = next(
        (
            c for c in [
                "재고수량",
                "현재재고수량",
                "장부재고수량",
                "실재고수량",
                "수량",
            ]
            if c in df.columns
        ),
        None,
    )

    use_cols = [
        c for c in [
            "제품코드",
            "제품명",
            "규격",
            "제조사명",
            "발주처명",
            "재고위치",
            "재고위치명",
            "재고수량",
            "현재재고수량",
            "장부재고수량",
            "실재고수량",
            "재고금액",
            "보험금액",
        ]
        if c in df.columns
    ]

    if not use_cols:
        use_cols = list(df.columns[:12])

    work = df.copy()

    if qty_col:
        try:
            work["_llm_stock_qty"] = work[qty_col].map(_io_to_num)
            work = work.sort_values("_llm_stock_qty", ascending=True)
        except Exception:
            pass

    out: list[dict] = []
    try:
        for _, row in work.head(limit).iterrows():
            rec: dict[str, Any] = {}
            for col in use_cols:
                v = row.get(col)
                if col in {
                    "재고수량",
                    "현재재고수량",
                    "장부재고수량",
                    "실재고수량",
                    "수량",
                    "재고금액",
                    "보험금액",
                }:
                    rec[col] = _io_to_num(v)
                else:
                    rec[col] = _io_text_value(v)
            out.append(rec)
    except Exception:
        return []

    return out

# 제품재고현황 LLM 요약 보강
# - 제품재고현황 NLQ에 대해 LLM이 핵심 수치를 바로 이해할 수 있도록 meta에 요약 정보를 보강한다.
def _ensure_product_inventory_llm_summary(
    payload: Dict[str, Any],
    action: str,
    params: Dict[str, Any],
    query_summary: str,
) -> Dict[str, Any]:
    """
    제품재고현황/제품재고장 payload에 LLM 분석용 요약 meta를 보강한다.

    목표:
    - LLM이 전체 표를 읽지 않아도 품목수/재고위치수/재고수량/재고금액/보험금액을 우선 사용하게 한다.
    - 0건 text 결과는 기존 0건 메시지를 그대로 유지한다.
    """
    if action != "제품재고현황 조회" or not isinstance(payload, dict):
        return payload

    meta = dict(payload.get("meta") or {})
    df = _io_payload_to_df(payload)

    row_count = int(
        meta.get("row_count_total")
        or meta.get("row_count")
        or (len(df) if isinstance(df, pd.DataFrame) else 0)
        or 0
    )

    # 0건 text 결과는 기존 메시지를 유지하되, LLM meta만 최소 표시한다.
    if row_count <= 0 or not isinstance(df, pd.DataFrame) or df.empty:
        meta["llm_summary_kind"] = "product_inventory_empty"
        meta["analysis_type"] = "product_inventory"
        meta.setdefault("inventory_summary", {
            "row_count": 0,
            "query_summary": query_summary,
        })
        payload["meta"] = meta
        return payload

    product_count = _io_distinct_count_by_columns(
        df,
        ["제품코드", "physic_cd", "상품코드"],
    )
    stock_location_count = _io_distinct_count_by_columns(
        df,
        ["재고위치", "재고위치코드", "재고위치명", "stock_cd", "stock_nm"],
    )

    stock_qty = _io_sum_by_columns(
        df,
        [
            "재고수량",
            "현재재고수량",
            "장부재고수량",
            "실재고수량",
            "수량",
        ],
    )
    stock_amt = _io_sum_by_columns(
        df,
        [
            "재고금액",
            "현재재고금액",
            "장부재고금액",
            "실재고금액",
        ],
    )
    insurance_amt = _io_sum_by_columns(
        df,
        [
            "보험금액",
            "보험가금액",
            "현재보험금액",
        ],
    )

    # 제품재고현황 대상 표시
    # - 제품코드/제품명이 명시된 경우: 특정 제품 조회
    # - 제조사/발주처/매입처/제품그룹 등 조건 조회: 첫 번째 제품을 대표처럼 말하면 안 됨
    has_single_product_condition = bool(
        _io_text_value(params.get("physic_cd"))
        or _io_text_value(params.get("physic_nm"))
    )

    is_single_product_result = int(product_count or 0) == 1
    target_scope = "single_product" if (has_single_product_condition or is_single_product_result) else "multi_product_condition"

    product_label = _product_info_label(meta.get("product_info") or {}, params)

    if target_scope != "single_product":
        maker_nm = _first_clean_value(params.get("maker_nm"), params.get("product_ven_nm"))
        order_nm = _first_clean_value(params.get("order_nm"))
        buy_nm = _first_clean_value(params.get("buy_nm"))
        group_nm = _first_clean_value(params.get("product_group_nm"))
        di_nm = _first_clean_value(params.get("product_di_nm"))
        class_nm = _first_clean_value(params.get("product_class_nm"))

        if maker_nm:
            product_label = f"제조사 {maker_nm} 조건 전체 제품"
        elif order_nm:
            product_label = f"발주처 {order_nm} 조건 전체 제품"
        elif buy_nm:
            product_label = f"매입처 {buy_nm} 조건 전체 제품"
        elif group_nm:
            product_label = f"제품그룹명 {group_nm} 조건 전체 제품"
        elif di_nm:
            product_label = f"제품구분명 {di_nm} 조건 전체 제품"
        elif class_nm:
            product_label = f"제품분류명 {class_nm} 조건 전체 제품"
        else:
            product_label = "조회조건 전체 제품"

    elif product_label == "제품 미지정":
        code = _io_first_by_columns(df, ["제품코드", "physic_cd", "상품코드"])
        name = _io_first_by_columns(df, ["제품명", "physic_nm", "상품명"])
        maker = _io_first_by_columns(df, ["제조사명", "maker_nm", "제약사명"])
        parts = []
        if code or name:
            parts.append(f"{code} {name}".strip())
        if maker:
            parts.append(f"제조사 {maker}")
        product_label = " / ".join(parts) if parts else "전체 또는 조건 조회"

    stock_mode = str(meta.get("stock_mode") or params.get("stock_mode") or "").strip()
    group_basis = str(meta.get("group_basis") or params.get("group_basis") or "").strip()
    price_mode = str(meta.get("price_mode") or params.get("price_mode") or "").strip()

    basis_parts = []
    if stock_mode:
        basis_parts.append(f"재고기준 {stock_mode}")
    if group_basis:
        basis_parts.append(f"집계기준 {group_basis}")
    if price_mode:
        basis_parts.append(f"단가기준 {price_mode}")

    basis_text = " / ".join(basis_parts) if basis_parts else "기준 미지정"

    zero_stock_records = _io_records_by_stock_qty_condition(df, mode="zero", limit=50)
    zero_or_negative_stock_records = _io_records_by_stock_qty_condition(df, mode="zero_or_negative", limit=50)
    negative_stock_records = _io_records_by_stock_qty_condition(df, mode="negative", limit=50)

    inventory_summary = {
        "product": product_label,
        "target_scope": target_scope,
        "target_rule": "single_product이면 특정 제품 분석, multi_product_condition이면 조건 전체 제품 분석",
        "row_count": row_count,
        "product_count": int(product_count),
        "stock_location_count": int(stock_location_count),
        "query_summary": query_summary,
        "stock_mode": stock_mode,
        "group_basis": group_basis,
        "price_mode": price_mode,
        "stock_qty": float(stock_qty),
        "stock_amt": float(stock_amt),
        "insurance_amt": float(insurance_amt),
        "low_stock_records": _io_top_records_by_stock_qty(df, limit=10),
        "zero_stock_count": len(zero_stock_records),
        "zero_stock_records": zero_stock_records,
        "zero_or_negative_stock_count": len(zero_or_negative_stock_records),
        "zero_or_negative_stock_records": zero_or_negative_stock_records,
        "negative_stock_count": len(negative_stock_records),
        "negative_stock_records": negative_stock_records,


    }

    summary_md = (
        f"조회조건: {query_summary}\n\n"
        "### 제품재고현황 요약\n"
        f"- 대상: **{product_label}**\n"
        f"- 기준: {basis_text}\n"
        f"- 조회건수: **{row_count:,}건**\n"
        f"- 제품수: **{product_count:,}개**\n"
        f"- 재고위치수: **{stock_location_count:,}개**\n"
        f"- 재고수량: **{_io_fmt_num(stock_qty)}**\n"
        f"- 재고금액: **{_io_fmt_num(stock_amt)}**\n"
        f"- 보험금액: **{_io_fmt_num(insurance_amt)}**\n\n"
        "### 답변 규칙\n"
        "- 제품수가 2개 이상이면 특정 제품 1개의 재고현황처럼 말하지 않는다.\n"
        "- 제조사/발주처/매입처/제품그룹 조건 조회는 조건에 해당하는 전체 제품 집계로 설명한다.\n"
        "- 첫 번째 행의 제품명이나 low_stock_records의 제품을 전체 대표 제품처럼 표현하지 않는다.\n"
        "- 재고수량이 낮은 참고 목록은 부족 확정 목록이 아니므로 단정하지 않는다.\n"
        "- 내부 key 이름은 답변에 쓰지 않는다.\n"
        "- 주요 수치는 조회건수, 제품수, 재고수량, 재고금액, 보험금액, 입고수량, 출고수량을 중심으로 설명한다."
        "- low_stock_records, sample_records, risk_products_top 같은 내부 key 이름을 답변에 쓰지 않는다.\n"
        "- '샘플 데이터'라고 표현하지 말고, 필요한 경우 '참고 목록' 또는 '전체 조회 결과 기준'이라고 표현한다.\n"
        "- 제품재고현황은 재고부족현황 분석표가 아니므로, 부족등급/재고부족 확정 목록처럼 단정하지 않는다.\n"        
    )

    meta["summary_md"] = summary_md
    meta["llm_summary_kind"] = "product_inventory_summary"
    meta["analysis_type"] = "product_inventory"
    meta["inventory_summary"] = inventory_summary

    meta["zero_stock_count"] = len(zero_stock_records)
    meta["zero_or_negative_stock_count"] = len(zero_or_negative_stock_records)
    meta["negative_stock_count"] = len(negative_stock_records)

    meta["inventory_target_scope"] = target_scope

    # LLM context builder가 meta 중심으로 보게 하기 위한 직접 키도 같이 제공
    meta["product_label"] = product_label
    meta["product_count"] = int(product_count)
    meta["stock_location_count"] = int(stock_location_count)
    meta["stock_qty"] = float(stock_qty)
    meta["stock_amt"] = float(stock_amt)
    meta["insurance_amt"] = float(insurance_amt)

    payload["meta"] = meta
    payload.setdefault("message", "제품재고현황 조회 결과입니다.")
    return payload

def _io_records_by_stock_qty_condition(
    df: pd.DataFrame,
    *,
    mode: str = "zero",
    limit: int = 50,
) -> list[dict]:
    if not isinstance(df, pd.DataFrame) or df.empty:
        return []

    stock_col = _io_find_first_column(
        df,
        ["재고수량", "현재재고수량", "장부재고수량", "실재고수량", "수량"],
    )
    if not stock_col:
        return []

    product_code_col = _io_find_first_column(df, ["제품코드", "physic_cd", "상품코드"])
    product_name_col = _io_find_first_column(df, ["제품명", "physic_nm", "상품명"])
    maker_col = _io_find_first_column(df, ["제조사명", "maker_nm", "제약사명"])
    stock_amt_col = _io_find_first_column(df, ["재고금액", "현재재고금액", "장부재고금액", "실재고금액"])
    insu_amt_col = _io_find_first_column(df, ["보험금액", "보험가금액", "현재보험금액"])

    work = df.copy()
    nums = work[stock_col].map(lambda x: _io_to_num(x))

    if mode == "negative":
        sub = work[nums < 0]
    elif mode == "zero_or_negative":
        sub = work[nums <= 0]
    else:
        sub = work[nums == 0]

    if sub.empty:
        return []

    cols = [
        c for c in [
            product_code_col,
            product_name_col,
            maker_col,
            stock_col,
            stock_amt_col,
            insu_amt_col,
        ]
        if c
    ]

    out: list[dict] = []
    for _, row in sub[cols].head(limit).iterrows():
        rec = {}
        for c in cols:
            rec[str(c)] = _io_text_value(row.get(c))
        out.append(rec)

    return out

# 입고명세/출고명세 LLM 요약 보강
# - 입고명세/출고명세 NLQ에 대해 LLM이 핵심 수치를 바로 이해할 수 있도록 meta에 요약 정보를 보강한다.
# - 제품/거래처별 상위 그룹 목록도 같이 제공한다.
def _io_find_first_column(df: pd.DataFrame | None, candidates: list[str]) -> str:
    """후보 컬럼명 중 실제 존재하는 첫 컬럼명."""
    if not isinstance(df, pd.DataFrame) or df.empty:
        return ""

    cols = {str(c): c for c in df.columns}
    for cand in candidates:
        if cand in cols:
            return cols[cand]
    return ""


def _io_top_group_sum_records(
    df: pd.DataFrame | None,
    group_candidates: list[str],
    qty_candidates: list[str],
    amount_candidates: list[str],
    *,
    limit: int = 10,
) -> list[dict]:
    """
    LLM 요약용 상위 그룹 목록.
    예: 상위 거래처, 상위 제품, 상위 영업사원.
    """
    if not isinstance(df, pd.DataFrame) or df.empty:
        return []

    group_col = _io_find_first_column(df, group_candidates)
    if not group_col:
        return []

    qty_col = _io_find_first_column(df, qty_candidates)
    amount_col = _io_find_first_column(df, amount_candidates)

    work = pd.DataFrame()
    work["name"] = df[group_col].map(_io_text_value)

    if qty_col:
        work["qty"] = df[qty_col].map(_io_to_num)
    else:
        work["qty"] = 0.0

    if amount_col:
        work["amount"] = df[amount_col].map(_io_to_num)
    else:
        work["amount"] = 0.0

    work = work[work["name"] != ""]
    if work.empty:
        return []

    try:
        grouped = (
            work.groupby("name", as_index=False)
            .agg(qty=("qty", "sum"), amount=("amount", "sum"))
            .sort_values(["amount", "qty"], ascending=[False, False])
            .head(limit)
        )
    except Exception:
        return []

    out: list[dict] = []
    for _, row in grouped.iterrows():
        out.append(
            {
                "name": _io_text_value(row.get("name")),
                "qty": float(_io_to_num(row.get("qty"))),
                "amount": float(_io_to_num(row.get("amount"))),
            }
        )

    return out


def _io_find_first_column(df: pd.DataFrame | None, candidates: list[str]) -> str:
    """후보 컬럼명 중 실제 존재하는 첫 컬럼명."""
    if not isinstance(df, pd.DataFrame) or df.empty:
        return ""

    cols = {str(c): c for c in df.columns}
    for cand in candidates:
        if cand in cols:
            return cols[cand]
    return ""

# 입고명세/출고명세 LLM 요약 보강
# - 입고명세/출고명세 NLQ에 대해 LLM이 핵심 수치를 바로 이해할 수 있도록 meta에 요약 정보를 보강한다.
# - 제품/거래처별 상위 그룹 목록도 같이 제공한다.
def _io_group_stats_records(
    df: pd.DataFrame | None,
    group_candidates: list[str],
    qty_candidates: list[str],
    supply_candidates: list[str],
    tax_candidates: list[str],
    *,
    limit: int = 10,
) -> list[dict]:
    """
    LLM 분석용 그룹 집계.
    반환:
    - name
    - row_count
    - qty_sum
    - supply_sum
    - tax_sum
    - amount_sum
    """
    if not isinstance(df, pd.DataFrame) or df.empty:
        return []

    group_col = _io_find_first_column(df, group_candidates)
    if not group_col:
        return []

    qty_col = _io_find_first_column(df, qty_candidates)
    supply_col = _io_find_first_column(df, supply_candidates)
    tax_col = _io_find_first_column(df, tax_candidates)

    work = pd.DataFrame()
    work["name"] = df[group_col].map(_io_text_value)

    if qty_col:
        work["qty_sum"] = df[qty_col].map(_io_to_num)
    else:
        work["qty_sum"] = 0.0

    if supply_col:
        work["supply_sum"] = df[supply_col].map(_io_to_num)
    else:
        work["supply_sum"] = 0.0

    if tax_col:
        work["tax_sum"] = df[tax_col].map(_io_to_num)
    else:
        work["tax_sum"] = 0.0

    work["amount_sum"] = work["supply_sum"] + work["tax_sum"]
    work = work[work["name"] != ""]

    if work.empty:
        return []

    try:
        grouped = (
            work.groupby("name", as_index=False)
            .agg(
                row_count=("name", "size"),
                qty_sum=("qty_sum", "sum"),
                supply_sum=("supply_sum", "sum"),
                tax_sum=("tax_sum", "sum"),
                amount_sum=("amount_sum", "sum"),
            )
            .sort_values(["amount_sum", "qty_sum", "row_count"], ascending=[False, False, False])
            .head(limit)
        )
    except Exception:
        return []

    out: list[dict] = []
    for _, row in grouped.iterrows():
        out.append(
            {
                "name": _io_text_value(row.get("name")),
                "row_count": int(_io_to_num(row.get("row_count"))),
                "qty_sum": float(_io_to_num(row.get("qty_sum"))),
                "supply_sum": float(_io_to_num(row.get("supply_sum"))),
                "tax_sum": float(_io_to_num(row.get("tax_sum"))),
                "amount_sum": float(_io_to_num(row.get("amount_sum"))),
            }
        )

    return out


def _io_group_records_to_md(title: str, records: list[dict], *, limit: int = 5) -> str:
    """
    LLM이 바로 읽을 수 있는 그룹 집계 요약 문장.
    내부 key 이름(top_products 등)을 답변에 노출하지 않도록
    자연어 형태로 정리한다.
    """
    title = str(title or "").strip() or "그룹별"
    if not isinstance(records, list) or not records:
        return f"### {title}\n- 집계 대상 없음"

    lines = [f"### {title} 상위 {min(len(records), limit)}개"]

    for i, rec in enumerate(records[:limit], start=1):
        if not isinstance(rec, dict):
            continue

        name = _io_text_value(rec.get("name")) or "(명칭 없음)"
        row_count = int(_io_to_num(rec.get("row_count")))
        qty_sum = _io_to_num(rec.get("qty_sum"))
        supply_sum = _io_to_num(rec.get("supply_sum"))
        tax_sum = _io_to_num(rec.get("tax_sum"))
        amount_sum = _io_to_num(rec.get("amount_sum"))

        lines.append(
            f"- {i}. {name}: "
            f"건수 {_io_fmt_num(row_count)}건 / "
            f"수량 {_io_fmt_num(qty_sum)} / "
            f"공급가액 {_io_fmt_num(supply_sum)} / "
            f"세액 {_io_fmt_num(tax_sum)} / "
            f"합계금액 {_io_fmt_num(amount_sum)}"
        )

    return "\n".join(lines)

# 입고명세/출고명세 LLM 요약 보강
# - 입고명세/출고명세 NLQ에 대해 LLM이 핵심 수치를 바로 이해할 수 있도록 meta에 요약 정보를 보강한다.
# - 제품/거래처별 상위 그룹 목록도 같이 제공한다.
def _doc_group_records_to_md(title: str, records: list[dict], *, limit: int = 5) -> str:
    title = str(title or "").strip() or "그룹별"
    if not isinstance(records, list) or not records:
        return f"### {title}\n- 집계 대상 없음"

    lines = [f"### {title} 상위 {min(len(records), limit)}개"]

    for i, rec in enumerate(records[:limit], start=1):
        if not isinstance(rec, dict):
            continue

        name = _io_text_value(rec.get("name")) or "(명칭 없음)"
        row_count = int(_io_to_num(rec.get("row_count")))
        supply_sum = _io_to_num(rec.get("supply_sum"))
        tax_sum = _io_to_num(rec.get("tax_sum"))
        amount_sum = _io_to_num(rec.get("amount_sum"))
        dc_sum = _io_to_num(rec.get("dc_sum"))
        mismatch_count = int(_io_to_num(rec.get("mismatch_count")))

        lines.append(
            f"- {i}. {name}: "
            f"건수 {_io_fmt_num(row_count)}건 / "
            f"공급가액 {_io_fmt_num(supply_sum)} / "
            f"세액 {_io_fmt_num(tax_sum)} / "
            f"합계금액 {_io_fmt_num(amount_sum)} / "
            f"할인금액 {_io_fmt_num(dc_sum)} / "
            f"불일치 {_io_fmt_num(mismatch_count)}건"
        )

    return "\n".join(lines)


def _get_trans_doc_full_summary(params: Dict[str, Any]) -> Dict[str, Any]:
    """
    거래명세서 공통 LLM 분석용 전체 집계 로딩.
    화면용 TOP 200 DataFrame이 아니라, 서비스의 전체 집계 SQL을 사용한다.
    """
    try:
        from app.services.rddbc130_service import get_rddbc130_analysis_summary

        summary = get_rddbc130_analysis_summary(params)
        return summary if isinstance(summary, dict) else {}
    except Exception:
        return {}


def _get_tax_doc_full_summary(
    params: Dict[str, Any],
    *,
    source_df: Optional[pd.DataFrame] = None,
) -> Dict[str, Any]:
    """
    세금계산서 공통 LLM 분석용 전체 집계 로딩.
    화면용 TOP 200 DataFrame이 아니라, 서비스의 전체 집계 SQL을 사용한다.
    """
    try:
        from app.services.rddbc140_service import get_rddbc140_analysis_summary

        summary = get_rddbc140_analysis_summary(params, source_df=source_df)
        return summary if isinstance(summary, dict) else {}
    except Exception:
        return {}

def _monthly_stock_group_records_to_md(title: str, records: list[dict], *, limit: int = 5) -> str:
    """
    월집계 LLM 분석용 그룹 집계 markdown.

    주의:
    - 월집계는 재고잔량표가 아니라 입고/출고 발생 집계다.
    - 입고+출고 단순합산을 대표 지표처럼 노출하지 않는다.
    - LLM 답변 품질을 고정하기 위해 표 형태로 제공한다.
    """
    title = str(title or "").strip() or "월집계"
    if not isinstance(records, list) or not records:
        return f"### {title}\n- 집계 대상 없음"

    use_records = records[:limit]

    lines = [
        f"### {title} 상위 {min(len(records), limit)}개",
        "",
        "| 구분 | 건수 | 입고수량 | 출고수량 | 입고공급가액 | 출고공급가액 |",
        "|---|---:|---:|---:|---:|---:|",
    ]

    for rec in use_records:
        if not isinstance(rec, dict):
            continue

        name = _io_text_value(rec.get("name")) or "(명칭 없음)"
        row_count = int(_io_to_num(rec.get("row_count")))
        in_qty = _io_to_num(rec.get("in_qty_sum"))
        out_qty = _io_to_num(rec.get("out_qty_sum"))
        in_supply = _io_to_num(rec.get("in_supply_sum"))
        out_supply = _io_to_num(rec.get("out_supply_sum"))

        lines.append(
            f"| {name} "
            f"| {_io_fmt_num(row_count)} "
            f"| {_io_fmt_num(in_qty)} "
            f"| {_io_fmt_num(out_qty)} "
            f"| {_io_fmt_num(in_supply)} "
            f"| {_io_fmt_num(out_supply)} |"
        )

    return "\n".join(lines)


def _get_monthly_stock_full_summary(action: str, params: Dict[str, Any]) -> Dict[str, Any]:
    """
    실재고월집계/장부재고월집계 LLM 분석용 전체 집계 로딩.
    화면용 TOP 200 DataFrame이 아니라, 서비스의 전체 집계 SQL을 사용한다.
    """
    try:
        if action == "실재고월집계 조회":
            from app.services.rddbc210_service import get_rddbc210_analysis_summary

            summary = get_rddbc210_analysis_summary(params)
            return summary if isinstance(summary, dict) else {}

        if action == "장부재고월집계 조회":
            from app.services.rddbc220_service import get_rddbc220_analysis_summary

            summary = get_rddbc220_analysis_summary(params)
            return summary if isinstance(summary, dict) else {}

    except Exception:
        return {}

    return {}


# 입고명세/출고명세 LLM 요약 보강
# - 입고명세/출고명세 NLQ에 대해 LLM이 핵심 수치를 바로 이해할 수 있도록 meta에 요약 정보를 보강한다.
# - 제품/거래처별 상위 그룹 목록도 같이 제공한다.
def _get_io_detail_full_summary(action: str, params: Dict[str, Any]) -> Dict[str, Any]:
    """
    입고명세/출고명세 LLM 분석용 전체 집계 로딩.
    화면용 TOP 200 DataFrame이 아니라, 서비스의 전체 집계 SQL을 사용한다.
    """
    try:
        if action == "입고명세 조회":
            from app.services.rddbc110_service import get_rddbc110_analysis_summary

            summary = get_rddbc110_analysis_summary(params)
            return summary if isinstance(summary, dict) else {}

        if action == "출고명세 조회":
            from app.services.rddbc120_service import get_rddbc120_analysis_summary

            summary = get_rddbc120_analysis_summary(params)
            return summary if isinstance(summary, dict) else {}

    except Exception:
        return {}

    return {}

# 입고명세/출고명세 LLM 요약 보강
# - 입고명세/출고명세 NLQ에 대해 LLM이 핵심 수치를 바로 이해할 수 있도록 meta에 요약 정보를 보강한다.
# - 제품/거래처별 상위 그룹 목록도 같이 제공한다.
def _ensure_io_detail_llm_summary(
    payload: Dict[str, Any],
    action: str,
    params: Dict[str, Any],
    query_summary: str,
) -> Dict[str, Any]:
    """
    입고명세/출고명세 payload에 LLM 분석용 요약 meta를 보강한다.

    화면:
    - summary_md에는 조회조건만 표시한다.

    LLM:
    - llm_summary_md
    - in_detail_summary / out_detail_summary
    - 거래처별/제품별/재고위치별/실납처별/영업사원별 집계
    """
    if action not in {"입고명세 조회", "출고명세 조회"} or not isinstance(payload, dict):
        return payload

    meta = dict(payload.get("meta") or {})
    df = _io_payload_to_df(payload)

    row_count = int(
        meta.get("row_count_total")
        or meta.get("row_count")
        or (len(df) if isinstance(df, pd.DataFrame) else 0)
        or 0
    )

    is_in = action == "입고명세 조회"
    summary_key = "in_detail_summary" if is_in else "out_detail_summary"
    analysis_type = "in_detail" if is_in else "out_detail"
    title_label = "입고명세" if is_in else "출고명세"

    visible_summary_md = f"조회조건: {query_summary}"

    if row_count <= 0 or not isinstance(df, pd.DataFrame) or df.empty:
        meta["summary_md"] = visible_summary_md
        meta["llm_summary_md"] = visible_summary_md
        meta["llm_summary_kind"] = f"{analysis_type}_empty"
        meta["analysis_type"] = analysis_type
        meta.setdefault(
            summary_key,
            {
                "row_count": 0,
                "query_summary": query_summary,
            },
        )
        payload["meta"] = meta
        return payload

    if is_in:
        qty_candidates = [
            "입고수량", "수량", "수량합계",
            "Rd11_Quantity", "Rd11_Oquantity",
        ]
        supply_candidates = [
            "최종공급가액", "공급가액", "공급가", "공급가합계",
            "Rd11_Fin_Supply_Price", "Rd11_Supply_Price",
        ]
        tax_candidates = [
            "최종세액", "세액", "부가세", "세액합계",
            "Rd11_Fin_Tax_Price", "Rd11_Tax_Price",
        ]
        vendor_candidates = [
            "거래처명", "매입처명", "입고처명", "Ven_Nm", "Rd03_Ven_Nm",
        ]
        product_candidates = [
            "제품명", "상품명", "Physic_Nm", "Rd04_Physic_Nm",
        ]
        stock_candidates = [
            "재고위치", "재고위치명", "stock_nm",
        ]
        maker_candidates = [
            "제조사명", "제약사명", "maker_nm", "product_ven_nm",
        ]
        staff_candidates = [
            "등록자", "등록자명",
        ]
    else:
        qty_candidates = [
            "출고수량", "수량", "수량합계",
            "Rd12_Quantity", "Rd12_Oquantity",
        ]
        supply_candidates = [
            "최종공급가액", "공급가액", "공급가", "공급가합계",
            "Rd12_Fin_Supply_Price", "Rd12_Supply_Price",
        ]
        tax_candidates = [
            "최종세액", "세액", "부가세", "세액합계",
            "Rd12_Fin_Tax_Price", "Rd12_Tax_Price",
        ]
        vendor_candidates = [
            "거래처명", "매출처명", "Ven_Nm", "Rd03_Ven_Nm",
        ]
        real_vendor_candidates = [
            "실납처명", "실납처", "Real_Ven_Nm",
        ]
        buy_vendor_candidates = [
            "매입처명", "매입처", "In_Ven_Nm",
        ]
        product_candidates = [
            "제품명", "상품명", "Physic_Nm", "Rd04_Physic_Nm",
        ]
        stock_candidates = [
            "재고위치", "재고위치명", "stock_nm",
        ]
        maker_candidates = [
            "제조사명", "제약사명", "maker_nm", "product_ven_nm",
        ]
        staff_candidates = [
            "영업사원명", "영업사원", "Sales_Man_Nm",
        ]

    qty_sum = _io_sum_by_columns(df, qty_candidates)
    supply_sum = _io_sum_by_columns(df, supply_candidates)
    tax_sum = _io_sum_by_columns(df, tax_candidates)
    amount_sum = supply_sum + tax_sum

    vendor_count = _io_distinct_count_by_columns(df, vendor_candidates)
    product_count = _io_distinct_count_by_columns(df, product_candidates)
    stock_count = _io_distinct_count_by_columns(df, stock_candidates)

    maker_col = _io_find_first_column(df, maker_candidates)
    maker_count = (
        _io_distinct_count_by_columns(df, maker_candidates)
        if maker_col
        else None
    )

    staff_col = _io_find_first_column(df, staff_candidates)
    staff_count = (
        _io_distinct_count_by_columns(df, staff_candidates)
        if staff_col
        else None
    )

    top_vendors = _io_group_stats_records(
        df,
        vendor_candidates,
        qty_candidates,
        supply_candidates,
        tax_candidates,
        limit=10,
    )

    top_products = _io_group_stats_records(
        df,
        product_candidates,
        qty_candidates,
        supply_candidates,
        tax_candidates,
        limit=10,
    )

    top_stock_locations = _io_group_stats_records(
        df,
        stock_candidates,
        qty_candidates,
        supply_candidates,
        tax_candidates,
        limit=10,
    )

    top_real_vendors: list[dict] = []
    top_buy_vendors: list[dict] = []
    top_sales_staff: list[dict] = []

    detail_summary: dict[str, Any] = {
        "row_count": row_count,
        "query_summary": query_summary,
        "qty_sum": float(qty_sum),
        "supply_sum": float(supply_sum),
        "tax_sum": float(tax_sum),
        "amount_sum": float(amount_sum),
        "vendor_count": int(vendor_count),
        "product_count": int(product_count),
        "stock_location_count": int(stock_count),
        "top_products": top_products,
        "top_stock_locations": top_stock_locations,
    }

    if maker_count is not None:
        detail_summary["maker_count"] = int(maker_count)

    if is_in:
        detail_summary["top_purchase_vendors"] = top_vendors
        detail_summary["top_vendors"] = top_vendors
    else:
        top_real_vendors = _io_group_stats_records(
            df,
            real_vendor_candidates,
            qty_candidates,
            supply_candidates,
            tax_candidates,
            limit=10,
        )
        top_buy_vendors = _io_group_stats_records(
            df,
            buy_vendor_candidates,
            qty_candidates,
            supply_candidates,
            tax_candidates,
            limit=10,
        )
        top_sales_staff = _io_group_stats_records(
            df,
            staff_candidates,
            qty_candidates,
            supply_candidates,
            tax_candidates,
            limit=10,
        )

        detail_summary["top_sales_vendors"] = top_vendors
        detail_summary["top_vendors"] = top_vendors
        detail_summary["top_real_vendors"] = top_real_vendors
        detail_summary["top_buy_vendors"] = top_buy_vendors
        detail_summary["top_sales_staff"] = top_sales_staff

        if staff_count is not None:
            detail_summary["staff_count"] = int(staff_count)

    # 화면용 표는 TOP 200일 수 있으므로, LLM 분석용 전체 집계는 서비스에서 별도 조회한다.
    display_row_count = int(row_count)
    full_summary = _get_io_detail_full_summary(action, params)

    if isinstance(full_summary, dict) and int(_io_to_num(full_summary.get("row_count_total") or full_summary.get("row_count"))) > 0:
        total_row_count = int(_io_to_num(full_summary.get("row_count_total") or full_summary.get("row_count")))

        row_count = total_row_count
        qty_sum = _io_to_num(full_summary.get("qty_sum"))
        supply_sum = _io_to_num(full_summary.get("supply_sum"))
        tax_sum = _io_to_num(full_summary.get("tax_sum"))
        amount_sum = _io_to_num(full_summary.get("amount_sum"))
        vendor_count = int(_io_to_num(full_summary.get("vendor_count")))
        product_count = int(_io_to_num(full_summary.get("product_count")))
        stock_count = int(_io_to_num(full_summary.get("stock_location_count")))

        if full_summary.get("staff_count") is not None:
            staff_count = int(_io_to_num(full_summary.get("staff_count")))

        # 전체 집계 결과로 detail_summary를 보강/대체한다.
        detail_summary.update(full_summary)
        detail_summary["display_row_count"] = display_row_count
        detail_summary["row_count"] = total_row_count
        detail_summary["row_count_total"] = total_row_count
        detail_summary["summary_basis"] = "전체 조회조건 기준"
    else:
        detail_summary["display_row_count"] = display_row_count
        detail_summary["row_count_total"] = row_count
        detail_summary["summary_basis"] = "표시된 결과 기준"

    maker_line = ""


    if maker_count is not None:
        maker_line = f"\n- 제조사수: **{maker_count:,}개**"

    staff_line = ""
    if (not is_in) and staff_count is not None:
        staff_line = f"\n- 영업사원수: **{staff_count:,}명**"

    if is_in:
        top_sections = "\n\n".join(
            [
                _io_group_records_to_md("매입처별 입고", detail_summary.get("top_purchase_vendors") or []),
                _io_group_records_to_md("제품별 입고", detail_summary.get("top_products") or []),
                _io_group_records_to_md("재고위치별 입고", detail_summary.get("top_stock_locations") or []),
            ]
        )
    else:
        top_sections = "\n\n".join(
            [
                _io_group_records_to_md("매출처별 출고", detail_summary.get("top_sales_vendors") or []),
                _io_group_records_to_md("실납처별 출고", detail_summary.get("top_real_vendors") or []),
                _io_group_records_to_md("제품별 출고", detail_summary.get("top_products") or []),
                _io_group_records_to_md("영업사원별 출고", detail_summary.get("top_sales_staff") or []),
                _io_group_records_to_md("재고위치별 출고", detail_summary.get("top_stock_locations") or []),
            ]
        )

    maker_line = ""
    if maker_count is not None:
        maker_line = f"\n- 제조사수: **{maker_count:,}개**"

    staff_line = ""
    if (not is_in) and staff_count is not None:
        staff_line = f"\n- 영업사원수: **{staff_count:,}명**"

    llm_summary_md = (
        f"조회조건: {query_summary}\n\n"
        f"### {title_label} 전체 요약\n"
        f"- 조회건수: **{row_count:,}건**\n"
        f"- 화면표시건수: **{display_row_count:,}건**\n"
        f"- 수량합계: **{_io_fmt_num(qty_sum)}**\n"
        f"- 공급가액합계: **{_io_fmt_num(supply_sum)}**\n"
        f"- 세액합계: **{_io_fmt_num(tax_sum)}**\n"
        f"- 합계금액: **{_io_fmt_num(amount_sum)}**\n"
        f"- 거래처수: **{vendor_count:,}개**\n"
        f"- 제품수: **{product_count:,}개**"
        f"{maker_line}\n"
        f"- 재고위치수: **{stock_count:,}개**"
        f"{staff_line}\n\n"
        f"{top_sections}\n\n"
        "### 답변 규칙\n"
        "- 위의 거래처별/제품별/재고위치별/영업사원별 집계를 실제 수치와 함께 요약한다.\n"
        "- 화면표시건수와 조회건수가 다르면, 화면에는 일부만 표시되지만 분석은 전체 조회조건 기준이라고 설명한다.\n"
        "- 내부 key 이름(top_products, top_sales_vendors 등)은 답변에 쓰지 않는다.\n"
        "- maker_count 또는 제조사수 항목이 없으면 제조사수, 제조사 정보 누락, 제조사별 분석 불가를 답변에서 언급하지 않는다.\n"
        "- 별도 요청이 없으면 제조사 정보 추가나 시스템 설정 변경을 다음 조회 제안에 넣지 않는다."
    )

    meta["summary_md"] = visible_summary_md
    meta["llm_summary_md"] = llm_summary_md
    meta["llm_summary_kind"] = f"{analysis_type}_summary"
    meta["analysis_type"] = analysis_type
    meta[summary_key] = detail_summary

    # LLM context builder가 meta 중심으로 보게 하기 위한 직접 키
    meta["qty_sum"] = detail_summary["qty_sum"]
    meta["supply_sum"] = detail_summary["supply_sum"]
    meta["tax_sum"] = detail_summary["tax_sum"]
    meta["amount_sum"] = detail_summary["amount_sum"]
    meta["vendor_count"] = detail_summary["vendor_count"]
    meta["product_count"] = detail_summary["product_count"]
    meta["stock_location_count"] = detail_summary["stock_location_count"]

    meta["display_row_count"] = int(display_row_count)
    meta["analysis_row_count"] = int(row_count)
    meta["row_count_total_for_analysis"] = int(row_count)

    if maker_count is not None:
        meta["maker_count"] = int(maker_count)
    else:
        meta.pop("maker_count", None)

    if (not is_in) and staff_count is not None:
        meta["staff_count"] = int(staff_count)
    else:
        meta.pop("staff_count", None)

    meta["field_notes"] = (
        "maker_count 또는 제조사수 항목이 없으면 제조사수, 제조사 정보 누락, "
        "제조사별 분석 불가를 답변에서 언급하지 말 것. "
        "별도 요청이 없으면 제조사 정보 추가나 시스템 설정 변경을 다음 조회 제안에 넣지 말 것."
    )

    payload["meta"] = meta
    payload.setdefault("message", f"{title_label} 조회 결과입니다.")
    return payload

def _ensure_trans_doc_llm_summary(
    payload: Dict[str, Any],
    action: str,
    params: Dict[str, Any],
    query_summary: str,
) -> Dict[str, Any]:
    """
    거래명세서 공통 payload에 LLM 분석용 전체 요약 meta를 보강한다.
    """
    if action != "거래명세서 공통 조회" or not isinstance(payload, dict):
        return payload

    meta = dict(payload.get("meta") or {})
    df = _io_payload_to_df(payload)

    display_row_count = int(
        meta.get("row_count")
        or (len(df) if isinstance(df, pd.DataFrame) else 0)
        or 0
    )

    visible_summary_md = f"조회조건: {query_summary}"

    validation_requested = str(params.get("validation_requested") or "").strip().lower() in {"y", "1", "true"}
    if validation_requested:
        # The validation payload already contains the complete full-range
        # result. Re-querying the service here repeats base + both detail
        # aggregates for the same user request.
        if not isinstance(df, pd.DataFrame):
            df = pd.DataFrame()
        zero_series = pd.Series(0, index=df.index, dtype="float64")
        supply = pd.to_numeric(df.get("공급가액", df.get("Rd13_Supply_Price", zero_series)), errors="coerce").fillna(0)
        tax = pd.to_numeric(df.get("세액", df.get("Rd13_Tax_Price", zero_series)), errors="coerce").fillna(0)
        total = pd.to_numeric(df.get("합계금액", df.get("Rd13_Tot_Amt", zero_series)), errors="coerce").fillna(0)
        discount = pd.to_numeric(df.get("할인금액", df.get("Rd13_Dc_Amt", zero_series)), errors="coerce").fillna(0)
        match = df.get("상세합계일치", pd.Series(pd.NA, index=df.index))
        full_summary = {
            "row_count_total": int(len(df)), "row_count": int(len(df)),
            "supply_sum": float(supply.sum()), "tax_sum": float(tax.sum()),
            "amount_sum": float(total.sum()), "dc_sum": float(discount.sum()),
            "mismatch_count": int(match.eq("N").sum()),
            "vendor_count": int(df.get("거래처코드", df.get("Rd13_Ven_Cd", pd.Series(dtype="object"))).nunique(dropna=True)),
            "by_trans_type": [], "top_vendors": [], "by_match_status": [], "by_delivery": [],
            "validation_performed": True,
        }
        _log.info("[io.detail.summary_perf] action=거래명세서 공통 조회 stage=validation_payload_reuse rows=%s", len(df))
    else:
        full_summary = _get_trans_doc_full_summary(params)
    row_count = int(_io_to_num(full_summary.get("row_count_total") or full_summary.get("row_count")))

    if row_count <= 0:
        meta["summary_md"] = visible_summary_md
        meta["llm_summary_md"] = visible_summary_md
        meta["llm_summary_kind"] = "trans_doc_empty"
        meta["analysis_type"] = "trans_doc"
        meta.setdefault(
            "trans_doc_summary",
            {
                "row_count": 0,
                "query_summary": query_summary,
                "display_row_count": display_row_count,
            },
        )
        payload["meta"] = meta
        return payload

    supply_sum = _io_to_num(full_summary.get("supply_sum"))
    tax_sum = _io_to_num(full_summary.get("tax_sum"))
    amount_sum = _io_to_num(full_summary.get("amount_sum"))
    dc_sum = _io_to_num(full_summary.get("dc_sum"))
    validation_performed = bool(full_summary.get("validation_performed"))
    mismatch_count = int(_io_to_num(full_summary.get("mismatch_count"))) if validation_performed else None
    vendor_count = int(_io_to_num(full_summary.get("vendor_count")))

    detail_summary = dict(full_summary)
    detail_summary["display_row_count"] = display_row_count
    detail_summary["row_count"] = row_count
    detail_summary["row_count_total"] = row_count
    detail_summary["query_summary"] = query_summary
    detail_summary["summary_basis"] = "전체 조회조건 기준"

    top_section_parts = [
        _doc_group_records_to_md("거래명세서 구분별", detail_summary.get("by_trans_type") or []),
        _doc_group_records_to_md("거래처별 거래명세서", detail_summary.get("top_vendors") or []),
    ]
    if validation_performed:
        top_section_parts.append(_doc_group_records_to_md("상세합계 일치여부별", detail_summary.get("by_match_status") or []))
    top_section_parts.append(_doc_group_records_to_md("배송구분별", detail_summary.get("by_delivery") or []))
    top_sections = "\n\n".join(top_section_parts)
    validation_summary_line = (
        f"- 상세합계 불일치/상세없음 건수: **{mismatch_count:,}건**\n"
        if validation_performed
        else "- 상세합계 검증: **미검증**\n"
    )

    llm_summary_md = (
        f"조회조건: {query_summary}\n\n"
        "### 거래명세서 공통 전체 요약\n"
        f"- 조회건수: **{row_count:,}건**\n"
        f"- 화면표시건수: **{display_row_count:,}건**\n"
        f"- 공급가액합계: **{_io_fmt_num(supply_sum)}**\n"
        f"- 세액합계: **{_io_fmt_num(tax_sum)}**\n"
        f"- 합계금액: **{_io_fmt_num(amount_sum)}**\n"
        f"- 할인금액합계: **{_io_fmt_num(dc_sum)}**\n"
        f"- 거래처수: **{vendor_count:,}개**\n"
        f"{validation_summary_line}\n"
        f"{top_sections}\n\n"
        "### 답변 규칙\n"
        "- 화면표시건수와 조회건수가 다르면, 화면에는 일부만 표시되지만 분석은 전체 조회조건 기준이라고 설명한다.\n"
        "- 거래명세서 구분별과 거래처별 집계를 실제 수치와 함께 요약한다.\n"
        + (
            "- 명시 검증 결과의 상세합계 일치여부별 집계를 실제 수치와 함께 요약한다.\n"
            if validation_performed
            else "- 상세합계 검증을 수행하지 않은 일반 조회이므로 일치 여부를 추정하지 않는다.\n"
        )
        + "- 내부 key 이름(by_trans_type, top_vendors 등)은 답변에 쓰지 않는다."
    )

    meta["summary_md"] = visible_summary_md
    meta["llm_summary_md"] = llm_summary_md
    meta["llm_summary_kind"] = "trans_doc_summary"
    meta["analysis_type"] = "trans_doc"
    meta["trans_doc_summary"] = detail_summary

    meta["display_row_count"] = int(display_row_count)
    meta["analysis_row_count"] = int(row_count)
    meta["row_count_total_for_analysis"] = int(row_count)
    meta["supply_sum"] = float(supply_sum)
    meta["tax_sum"] = float(tax_sum)
    meta["amount_sum"] = float(amount_sum)
    meta["dc_sum"] = float(dc_sum)
    meta["vendor_count"] = int(vendor_count)
    meta["validation_performed"] = validation_performed
    if validation_performed:
        meta["mismatch_count"] = int(mismatch_count)
    else:
        meta.pop("mismatch_count", None)

    payload["meta"] = meta
    payload.setdefault("message", "거래명세서 공통 조회 결과입니다.")
    return payload

def _ensure_tax_doc_llm_summary(
    payload: Dict[str, Any],
    action: str,
    params: Dict[str, Any],
    query_summary: str,
) -> Dict[str, Any]:
    """
    세금계산서 공통 payload에 LLM 분석용 전체 요약 meta를 보강한다.
    """
    if action != "세금계산서 공통 조회" or not isinstance(payload, dict):
        return payload

    meta = dict(payload.get("meta") or {})
    df = _io_payload_to_df(payload)

    display_row_count = int(
        meta.get("row_count")
        or (len(df) if isinstance(df, pd.DataFrame) else 0)
        or 0
    )

    visible_summary_md = f"조회조건: {query_summary}"

    full_source_df = payload.get("df_full")
    if not isinstance(full_source_df, pd.DataFrame):
        try:
            from app.services.rddbc140_service import get_rddbc140_export_df

            full_source_df = get_rddbc140_export_df(params)
            if isinstance(full_source_df, pd.DataFrame):
                # One full-range result serves summary, current-table promotion, and download.
                payload["df_full"] = full_source_df
                meta["source_call_count"] = int(meta.get("source_call_count") or 0) + 1
                meta["full_source_query_count"] = int(meta.get("full_source_query_count") or 0) + 1
                meta["tax_doc_full_source_prepared"] = True
        except Exception:
            full_source_df = None

    full_summary = _get_tax_doc_full_summary(params, source_df=full_source_df)
    row_count = int(_io_to_num(full_summary.get("row_count_total") or full_summary.get("row_count")))

    if row_count <= 0:
        meta["summary_md"] = visible_summary_md
        meta["llm_summary_md"] = visible_summary_md
        meta["llm_summary_kind"] = "tax_doc_empty"
        meta["analysis_type"] = "tax_doc"
        meta.setdefault(
            "tax_doc_summary",
            {
                "row_count": 0,
                "query_summary": query_summary,
                "display_row_count": display_row_count,
            },
        )
        payload["meta"] = meta
        return payload

    supply_sum = _io_to_num(full_summary.get("supply_sum"))
    tax_sum = _io_to_num(full_summary.get("tax_sum"))
    amount_sum = _io_to_num(full_summary.get("amount_sum"))
    mismatch_count = int(_io_to_num(full_summary.get("mismatch_count")))
    detail_missing_count = int(_io_to_num(full_summary.get("detail_missing_count")))
    accounting_count = int(_io_to_num(full_summary.get("accounting_count")))
    vendor_count = int(_io_to_num(full_summary.get("vendor_count")))

    detail_summary = dict(full_summary)
    detail_summary["display_row_count"] = display_row_count
    detail_summary["row_count"] = row_count
    detail_summary["row_count_total"] = row_count
    detail_summary["query_summary"] = query_summary
    detail_summary["summary_basis"] = "전체 조회조건 기준"

    top_sections = "\n\n".join(
        [
            _doc_group_records_to_md("세금계산서 구분별", detail_summary.get("by_tax_type") or []),
            _doc_group_records_to_md("거래처별 세금계산서", detail_summary.get("top_vendors") or []),
            _doc_group_records_to_md("상세합계 상태별", detail_summary.get("by_match_status") or []),
        ]
    )

    llm_summary_md = (
        f"조회조건: {query_summary}\n\n"
        "### 세금계산서 공통 전체 요약\n"
        f"- 조회건수: **{row_count:,}건**\n"
        f"- 화면표시건수: **{display_row_count:,}건**\n"
        f"- 공급가액합계: **{_io_fmt_num(supply_sum)}**\n"
        f"- 세액합계: **{_io_fmt_num(tax_sum)}**\n"
        f"- 합계금액: **{_io_fmt_num(amount_sum)}**\n"
        f"- 거래처수: **{vendor_count:,}개**\n"
        f"- 상세합계 불일치 건수: **{mismatch_count:,}건**\n"
        f"- 상세 없음 건수: **{detail_missing_count:,}건**\n"
        f"- 회계분 건수: **{accounting_count:,}건**\n\n"
        f"{top_sections}\n\n"
        "### 답변 규칙\n"
        "- 화면표시건수와 조회건수가 다르면, 화면에는 일부만 표시되지만 분석은 전체 조회조건 기준이라고 설명한다.\n"
        "- 세금계산서 구분별, 거래처별, 상세합계 상태별 집계를 실제 수치와 함께 요약한다.\n"
        "- 회계매입/회계매출은 상세 입출고 연결이 없을 수 있으므로 이를 불일치로 단정하지 않는다.\n"
        "- 내부 key 이름(by_tax_type, top_vendors 등)은 답변에 쓰지 않는다."
    )

    meta["summary_md"] = visible_summary_md
    meta["llm_summary_md"] = llm_summary_md
    meta["llm_summary_kind"] = "tax_doc_summary"
    meta["analysis_type"] = "tax_doc"
    meta["tax_doc_summary"] = detail_summary

    meta["display_row_count"] = int(display_row_count)
    meta["analysis_row_count"] = int(row_count)
    meta["row_count_total_for_analysis"] = int(row_count)
    meta["supply_sum"] = float(supply_sum)
    meta["tax_sum"] = float(tax_sum)
    meta["amount_sum"] = float(amount_sum)
    meta["vendor_count"] = int(vendor_count)
    meta["mismatch_count"] = int(mismatch_count)
    meta["detail_missing_count"] = int(detail_missing_count)
    meta["accounting_count"] = int(accounting_count)

    payload["meta"] = meta
    payload.setdefault("message", "세금계산서 공통 조회 결과입니다.")
    return payload


def _ensure_monthly_stock_llm_summary(
    payload: Dict[str, Any],
    action: str,
    params: Dict[str, Any],
    query_summary: str,
) -> Dict[str, Any]:
    """
    실재고월집계/장부재고월집계 payload에 LLM 분석용 전체 요약 meta를 보강한다.
    """
    if action not in {"실재고월집계 조회", "장부재고월집계 조회"} or not isinstance(payload, dict):
        return payload

    meta = dict(payload.get("meta") or {})
    df = _io_payload_to_df(payload)

    display_row_count = int(
        meta.get("row_count")
        or (len(df) if isinstance(df, pd.DataFrame) else 0)
        or 0
    )

    visible_summary_md = f"조회조건: {query_summary}"

    full_summary = _get_monthly_stock_full_summary(action, params)
    row_count = int(_io_to_num(full_summary.get("row_count_total") or full_summary.get("row_count")))

    analysis_type = "monthly_real_stock" if action == "실재고월집계 조회" else "monthly_book_stock"
    stock_basis = "실재고" if action == "실재고월집계 조회" else "장부재고"
    title_label = "실재고월집계" if action == "실재고월집계 조회" else "장부재고월집계"

    if row_count <= 0:
        meta["summary_md"] = visible_summary_md
        meta["llm_summary_md"] = visible_summary_md
        meta["llm_summary_kind"] = f"{analysis_type}_empty"
        meta["analysis_type"] = analysis_type
        meta.setdefault(
            "monthly_stock_detail_summary",
            {
                "row_count": 0,
                "query_summary": query_summary,
                "display_row_count": display_row_count,
                "stock_basis": stock_basis,
            },
        )
        payload["meta"] = meta
        return payload

    in_qty_sum = _io_to_num(full_summary.get("in_qty_sum"))
    in_bonus_qty_sum = _io_to_num(full_summary.get("in_bonus_qty_sum"))
    in_supply_sum = _io_to_num(full_summary.get("in_supply_sum"))
    in_tax_sum = _io_to_num(full_summary.get("in_tax_sum"))

    out_qty_sum = _io_to_num(full_summary.get("out_qty_sum"))
    out_bonus_qty_sum = _io_to_num(full_summary.get("out_bonus_qty_sum"))
    out_supply_sum = _io_to_num(full_summary.get("out_supply_sum"))
    out_tax_sum = _io_to_num(full_summary.get("out_tax_sum"))

    total_qty_sum = _io_to_num(full_summary.get("total_qty_sum"))
    total_supply_sum = _io_to_num(full_summary.get("total_supply_sum"))
    total_tax_sum = _io_to_num(full_summary.get("total_tax_sum"))

    product_count = int(_io_to_num(full_summary.get("product_count")))
    vendor_count = int(_io_to_num(full_summary.get("vendor_count")))
    stock_location_count = int(_io_to_num(full_summary.get("stock_location_count")))
    stock_apply_count = int(_io_to_num(full_summary.get("stock_apply_count")))

    detail_summary = dict(full_summary)
    detail_summary["display_row_count"] = display_row_count
    detail_summary["row_count"] = row_count
    detail_summary["row_count_total"] = row_count
    detail_summary["query_summary"] = query_summary
    detail_summary["summary_basis"] = "전체 조회조건 기준"
    detail_summary["stock_basis"] = stock_basis

    top_sections = "\n\n".join(
        [
            _monthly_stock_group_records_to_md("월별 집계", detail_summary.get("by_month") or []),
            _monthly_stock_group_records_to_md("집계방향별", detail_summary.get("by_side") or []),
            _monthly_stock_group_records_to_md("입출고구분별", detail_summary.get("by_io_type") or []),
            _monthly_stock_group_records_to_md("제품별 월집계", detail_summary.get("top_products") or []),
            _monthly_stock_group_records_to_md("거래처별 월집계", detail_summary.get("top_vendors") or []),
            _monthly_stock_group_records_to_md("재고위치별 월집계", detail_summary.get("top_stock_locations") or []),
        ]
    )

    llm_summary_md = (
        f"조회조건: {query_summary}\n\n"
        f"### {title_label} 전체 요약\n"
        f"- 재고기준: **{stock_basis}**\n"
        f"- 조회건수: **{row_count:,}건**\n"
        f"- 화면표시건수: **{display_row_count:,}건**\n"
        f"- 제품수: **{product_count:,}개**\n"
        f"- 거래처수: **{vendor_count:,}개**\n"
        f"- 재고위치수: **{stock_location_count:,}개**\n"
        f"- 재고적용처수: **{stock_apply_count:,}개**\n"
        f"- 입고수량합계: **{_io_fmt_num(in_qty_sum)}**\n"
        f"- 입고할증수량합계: **{_io_fmt_num(in_bonus_qty_sum)}**\n"
        f"- 입고공급가액합계: **{_io_fmt_num(in_supply_sum)}**\n"
        f"- 입고세액합계: **{_io_fmt_num(in_tax_sum)}**\n"
        f"- 출고수량합계: **{_io_fmt_num(out_qty_sum)}**\n"
        f"- 출고할증수량합계: **{_io_fmt_num(out_bonus_qty_sum)}**\n"
        f"- 출고공급가액합계: **{_io_fmt_num(out_supply_sum)}**\n"
        f"- 출고세액합계: **{_io_fmt_num(out_tax_sum)}**\n"

        f"{top_sections}\n\n"
        "### 답변 규칙\n"
        "- 실재고월집계와 장부재고월집계는 반드시 같은 답변 형식으로 작성한다.\n"
        "- 답변은 반드시 ① 핵심 요약, ② 주요 수치, ③ 월별 상위 5개 표, ④ 집계방향별 요약, ⑤ 주의/확인할 점, ⑥ 다음 조회 제안 순서로 작성한다.\n"
        "- 주요 수치에는 반드시 조회건수, 화면표시건수, 제품수, 거래처수, 재고위치수, 입고수량, 출고수량, 입고공급가액, 출고공급가액을 포함한다.\n"
        "- 월별 상위 5개는 반드시 표 형태로 작성한다.\n"
        "- 화면표시건수와 조회건수가 다르면, 화면에는 일부만 표시되지만 분석은 전체 조회조건 기준이라고 설명한다.\n"
        "- 월집계는 재고잔량표가 아니라 입고/출고 발생 월집계이다.\n"
        "- 입고수량/입고공급가액과 출고수량/출고공급가액을 분리해서 설명한다.\n"
        "- 입고+출고 단순합산값을 재고금액, 매출액, 전체 공급가액처럼 표현하지 않는다.\n"
        "- 월별, 집계방향별, 입출고구분별, 제품별, 거래처별, 재고위치별 집계를 실제 수치와 함께 요약한다.\n"
        "- 내부 key 이름(by_month, top_products 등)은 답변에 쓰지 않는다."    
    )

    meta["summary_md"] = visible_summary_md
    meta["llm_summary_md"] = llm_summary_md
    meta["llm_summary_kind"] = f"{analysis_type}_summary"
    meta["analysis_type"] = analysis_type
    meta["monthly_stock_detail_summary"] = detail_summary

    meta["display_row_count"] = int(display_row_count)
    meta["analysis_row_count"] = int(row_count)
    meta["row_count_total_for_analysis"] = int(row_count)
    meta["stock_basis"] = stock_basis
    meta["product_count"] = int(product_count)
    meta["vendor_count"] = int(vendor_count)
    meta["stock_location_count"] = int(stock_location_count)
    meta["stock_apply_count"] = int(stock_apply_count)

    meta["sum_in_qty"] = float(in_qty_sum)
    meta["sum_in_bonus_qty"] = float(in_bonus_qty_sum)
    meta["sum_in_supply_amt"] = float(in_supply_sum)
    meta["sum_in_tax_amt"] = float(in_tax_sum)
    meta["sum_out_qty"] = float(out_qty_sum)
    meta["sum_out_bonus_qty"] = float(out_bonus_qty_sum)
    meta["sum_out_supply_amt"] = float(out_supply_sum)
    meta["sum_out_tax_amt"] = float(out_tax_sum)

    payload["meta"] = meta
    payload.setdefault("message", f"{title_label} 조회 결과입니다.")
    return payload

#=============================================================================
# 입출고/명세서/재고 NLQ 요약 보강
# - 제품수불현황뿐만 아니라 입출고/명세서/재고 NLQ 결과에도 meta에 query_summary, summary_md를 보강한다.
# - 이미 query_summary가 있는 payload는 건드리지 않는다.
def _ensure_io_summary_meta(
    payload: Dict[str, Any],
    action: str,
    params: Dict[str, Any],
    period_policy: Dict[str, Any] | None = None,
    condition_sources: Dict[str, Any] | None = None,
) -> Dict[str, Any]:
    """
    IO NLQ payload에 query_summary / condition / summary_md를 보강한다.
    제품수불현황은 LLM 분석용 flow_summary까지 추가로 보강한다.
    """
    if not isinstance(payload, dict):
        return payload

    meta = dict(payload.get("meta") or {})

    query_summary = str(
        meta.get("query_summary")
        or meta.get("condition")
        or ""
    ).strip()

    unlabeled_summary = _build_io_query_summary(
        action,
        {"nlq_unlabeled_name": params.get("nlq_unlabeled_name")},
        condition_sources=condition_sources,
    )
    if query_summary and unlabeled_summary and unlabeled_summary not in query_summary:
        query_summary = f"{query_summary} / {unlabeled_summary}"

    policy_label = _period_policy_summary_label(period_policy)
    # Calendar-scoped services have already rendered their authoritative date
    # set. Do not append the generic NLQ period label from pre-service params.
    if (
        query_summary
        and policy_label
        and not meta.get("business_dates")
        and not meta.get("expected_inbound_period_kind")
        and policy_label not in query_summary
    ):
        query_summary = f"{query_summary} / {policy_label}"
    elif not query_summary:
        query_summary = _build_io_query_summary(
            action,
            params,
            period_policy,
            condition_sources,
        )

    if not query_summary:
        query_summary = "전체"

    meta["query_summary"] = query_summary
    meta["condition"] = query_summary

    summary_md = str(meta.get("summary_md") or "").strip()

    if summary_md:
        if "조회조건:" in summary_md:
            meta["summary_md"] = re.sub(
                r"(?m)^조회조건:\s*.*$",
                f"조회조건: {query_summary}",
                summary_md,
                count=1,
            )
        else:
            meta["summary_md"] = f"조회조건: {query_summary}\n\n{summary_md}"
    else:
        meta["summary_md"] = f"조회조건: {query_summary}"

    payload["meta"] = meta

    summary_started = time.perf_counter()
    summary_action = action in {
        "입고명세 조회", "출고명세 조회", "거래명세서 공통 조회",
        "세금계산서 공통 조회", "실재고월집계 조회", "장부재고월집계 조회",
    }
    if summary_action:
        _log.info(
            "[io.detail.summary_perf] action=%s stage=summary_prepare_start display_rows=%s",
            action,
            int(meta.get("row_count") or 0),
        )

    # 입고명세/출고명세는 LLM이 사용할 핵심 명세 요약을 추가한다.
    if action in {"입고명세 조회", "출고명세 조회"}:
        payload = _ensure_io_detail_llm_summary(
            payload,
            action,
            params,
            query_summary,
        )

    # 거래명세서 공통은 LLM이 사용할 핵심 거래명세서 요약을 추가한다.
    if action == "거래명세서 공통 조회":
        payload = _ensure_trans_doc_llm_summary(
            payload,
            action,
            params,
            query_summary,
        )

    # 세금계산서 공통은 LLM이 사용할 핵심 세금계산서 요약을 추가한다.
    if action == "세금계산서 공통 조회":
        payload = _ensure_tax_doc_llm_summary(
            payload,
            action,
            params,
            query_summary,
        )

    # 실재고월집계/장부재고월집계는 LLM이 사용할 핵심 월집계 요약을 추가한다.
    if action in {"실재고월집계 조회", "장부재고월집계 조회"}:
        payload = _ensure_monthly_stock_llm_summary(
            payload,
            action,
            params,
            query_summary,
        )

    # 제품수불현황은 기존 보강 함수가 있으면 그대로 사용한다.
    if action == "제품수불현황 조회" and "_ensure_product_flow_llm_summary" in globals():
        payload = _ensure_product_flow_llm_summary(
            payload,
            action,
            params,
            query_summary,
        )

    # 제품재고현황/제품재고장은 기존 보강 함수가 있으면 그대로 사용한다.
    if action == "제품재고현황 조회" and "_ensure_product_inventory_llm_summary" in globals():
        payload = _ensure_product_inventory_llm_summary(
            payload,
            action,
            params,
            query_summary,
        )

    if summary_action:
        summary_meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
        _log.info(
            "[io.detail.summary_perf] action=%s stage=summary_prepare_complete display_rows=%s "
            "analysis_rows=%s elapsed_ms=%s",
            action,
            int(summary_meta.get("display_row_count") or summary_meta.get("row_count") or 0),
            int(summary_meta.get("analysis_row_count") or summary_meta.get("row_count_total_for_analysis") or 0),
            int((time.perf_counter() - summary_started) * 1000),
        )

    return payload

def _dashboard_nlq_residual(text: str) -> str:
    residual = _normalize_sims_invocation(text)
    for pattern in _DASHBOARD_NLQ_PHRASE_PATTERNS:
        residual = pattern.sub(" ", residual)
    residual = re.sub(r"(?:19|20)\d{2}\s*년(?:\s*(?:부터|~|-)\s*(?:19|20)\d{2}\s*년?)?", " ", residual)
    residual = re.sub(r"(?:19|20)\d{2}\s*년(?:\s*\d{1,2}\s*월)?", " ", residual)
    residual = re.sub(r"(?:19|20)\d{4,6}", " ", residual)
    # Dashboard 별칭 뒤에 붙는 일반 요청 종결어는 공급처 후보로 넘기지 않는다.
    # 문장 끝에만 적용해 실제 제약사/발주처 이름은 보존한다.
    residual = re.sub(
        r"(?:\s*(?:조회|검색|보여\s*줘|알려\s*줘|찾아\s*줘|실행(?:\s*해)?\s*줘|점검(?:\s*해)?\s*줘|해\s*줘))+\s*$",
        " ",
        residual,
    )
    residual = re.sub(r"\b(?:부터|까지|조회|보여줘|알려줘|실행)\b", " ", residual)
    # 종결 문장부호만 제거한다. 남은 본문은 제약사/발주처 후보일 수 있다.
    residual = re.sub(r"\s*[.!?…]+\s*$", " ", residual)
    return re.sub(r"\s+", " ", residual).strip(" ,:/-~")


def _extract_dashboard_nlq_conditions(text: str) -> tuple[dict[str, str], str]:
    """Extract labelled Dashboard conditions without depending on their order."""
    source = _normalize_sims_invocation(text)
    labels = "|".join(map(re.escape, _DASHBOARD_NLQ_CONDITION_LABELS))
    # Korean labels are word characters, so a \b boundary can fail when a
    # label is followed by punctuation or another condition.  The label list
    # itself is the boundary contract.
    boundary = rf"(?=\s*(?:{labels})(?=\s|[:=]|$)|\s*(?:19|20)\d{{2}}\s*년|\s*(?:19|20)\d{{4,8}}\b|\s*$)"
    pattern = re.compile(rf"(?P<label>{labels})\s*[:=]?\s*(?P<value>.*?){boundary}")
    conditions: dict[str, str] = {}
    residual_parts: list[str] = []
    cursor = 0
    for match in pattern.finditer(source):
        residual_parts.append(source[cursor:match.start()])
        label = str(match.group("label") or "").strip()
        label = _DASHBOARD_STAFF_LABELS.get(label, label)
        if label in ("제약사명", "제조사명"):
            label = label[:-1]
        value = _dashboard_nlq_residual(str(match.group("value") or ""))
        # A bare supplier label (for example, "발주처 담당자 김") still
        # explicitly selects the Dashboard supplier mode.  Keep it even when
        # the label has no supplier-name value.
        if label:
            conditions[label] = value
        cursor = match.end()
    residual_parts.append(source[cursor:])
    return conditions, _dashboard_nlq_residual(" ".join(residual_parts))


def _dashboard_next_month(yyyymm: str) -> str:
    year, month = int(yyyymm[:4]), int(yyyymm[4:6])
    return f"{year + 1:04d}01" if month == 12 else f"{year:04d}{month + 1:02d}"


def _dashboard_nlq_text_payload(
    message: str,
    *,
    status: str,
    params: Dict[str, Any],
    question: str,
    source_call_count: int = 0,
    reason_code: str = "",
) -> Dict[str, Any]:
    normalized_reason = str(reason_code or "").strip()
    return {
        "final": True, "type": "text", "title": _DASHBOARD_NLQ_ACTION,
        "action": _DASHBOARD_NLQ_ACTION, "params": dict(params),
        "data": message, "message": message,
        "meta": {
            "nlq": True, "nlq_query": question, "result_status": status,
            "row_count": 0, "row_count_total": 0, "source_call_count": int(source_call_count or 0),
            "tableless_result": True, "notice_codes": [normalized_reason or status],
            **({"reason_code": normalized_reason} if normalized_reason else {}),
            "_force_push": True, "_nlq_nonce": str(uuid.uuid4()),
        },
    }


def _dashboard_nlq_scope_label(rows: list[dict[str, str]], *, query: str) -> str:
    """Use the Dashboard's established compact supplier-label policy."""
    codes = [str(row.get("code") or "").strip() for row in rows if str(row.get("code") or "").strip()]
    names = [str(row.get("name") or "").strip() for row in rows]
    if not codes:
        return "전체"
    if len(codes) == 1:
        return f"{names[0]} [{codes[0]}]" if names and names[0] else codes[0]
    return f"'{query}' 포함 {len(codes)}개사"


def _dashboard_nlq_manager_label(rows: list[dict[str, str]]) -> str:
    codes = [str(row.get("code") or "").strip() for row in rows if str(row.get("code") or "").strip()]
    names = [str(row.get("name") or "").strip() for row in rows]
    if not codes:
        return "전체"
    if len(codes) == 1:
        return f"{names[0]} [{codes[0]}]" if names and names[0] else codes[0]
    return f"{len(codes)}명"


def _build_dashboard_nlq_params(
    text: str, *, session_state: Dict[str, Any], logger
) -> tuple[Dict[str, Any], Dict[str, Any] | None]:
    """Merge explicit Dashboard NLQ conditions over one company Default."""
    incomplete_staff = _dashboard_unrecognized_staff_label(text)
    if incomplete_staff:
        return {}, _dashboard_nlq_text_payload(
            f"'{incomplete_staff[0]}' 조건은 확인하지 못했습니다. '{incomplete_staff[1]}' 조건으로 다시 질문해 주세요. 이번 일일점검은 실행하지 않았습니다.",
            status="input_required", params={}, question=text,
            reason_code="unrecognized_staff_condition",
        )
    explicit_conditions, _ = _extract_dashboard_nlq_conditions(text)
    for label in ("발주담당자", "제약담당자"):
        if label in explicit_conditions and not explicit_conditions[label]:
            return {}, _dashboard_nlq_text_payload(
                f"{label} 이름을 지정해 주세요. 담당자 조건을 제외한 일일점검은 실행하지 않았습니다.",
                status="input_required", params={}, question=text,
                reason_code="missing_staff_name",
            )
    from app.services.dashboard_lite_facts import default_dashboard_lite_scope, normalize_dashboard_lite_params
    from app.services.io_nlq import (
        _has_explicit_all_stock_locations, extract_params,
        get_current_stock_location_name_map,
    )
    from app.services.product_supplier_scope_service import (
        SCOPE_ALL, SCOPE_MANUFACTURER, SCOPE_ORDER_VENDOR,
        load_supplier_manager_options, resolve_supplier_vendor_codes,
    )
    from app.services.ssai_analysis_profile_service import load_dashboard_profile, normalize_company_default_conditions
    from app.ui.ssai_login import get_selected_company

    company_id = str((get_selected_company() or {}).get("company_id") or "").strip()
    if not company_id:
        return {}, _dashboard_nlq_text_payload(
            "회사를 먼저 선택해 주세요.", status="input_required", params={}, question=text
        )

    cache = session_state.setdefault("__analysis_profile_company_cache", {})
    cached = cache.get(company_id) if isinstance(cache, dict) else None
    profile = cached if isinstance(cached, dict) else load_dashboard_profile(company_id=int(company_id))
    if isinstance(cache, dict) and not isinstance(cached, dict):
        cache[company_id] = dict(profile or {})
    params: Dict[str, Any] = {
        **default_dashboard_lite_scope(),
        **normalize_company_default_conditions(profile),
        "company_id": company_id,
    }
    params["stock_cd_list"] = _profile_tcodes(params.get("stock_cd_list"))
    params["io_gu_list"] = _profile_tcodes(params.get("io_gu_list"))
    saved_stock_codes = list(params["stock_cd_list"])
    params["_company_grade_scope_company_id"] = company_id
    params["_company_grade_snapshot_scope"] = {
        key: params.get(key) for key in (
            "stock_cd_list", "product_group_list", "product_di_list", "product_class_list", "stock_mode",
        )
    }

    if _has_explicit_all_stock_locations(text):
        return {}, _dashboard_nlq_text_payload(
            "일일점검에서는 전체창고 명령을 사용하지 않습니다. 재고위치를 지정하지 않으면 저장된 기본 위치로 조회됩니다.",
            status="input_required", params=params, question=text,
            reason_code="all_stock_unsupported",
        )

    parsed_conditions = extract_params(text)
    parsed_period = _apply_analytics_period_defaults(parsed_conditions, text)
    explicit_period = any(
        str(parsed_period.get(key) or "").strip()
        for key in ("date_from", "date_to", "month_from", "month_to")
    )
    if explicit_period:
        month_from = str(parsed_period.get("month_from") or parsed_period.get("date_from") or "")[:6]
        month_to = str(parsed_period.get("month_to") or parsed_period.get("date_to") or "")[:6]
        month_from, month_to = month_from or month_to, month_to or month_from
        params.update({
            "month_from": month_from, "month_to": month_to,
            "date_from": str(parsed_period.get("date_from") or f"{month_from}01")[:8],
            "evaluation_month": _dashboard_next_month(month_to),
        })
        date_to = str(parsed_period.get("date_to") or "")[:8]
        if date_to:
            params["date_to"] = date_to
        else:
            params.pop("date_to", None)
    params["dashboard_nlq_explicit_period"] = explicit_period

    stock_basis = _resolve_analytics_stock_basis(text)
    if stock_basis.get("explicit"):
        params["stock_mode"] = stock_basis["stock_mode"]
    stock_text = (
        f"재고위치 {explicit_conditions['재고위치']}"
        if "재고위치" in explicit_conditions else text
    )
    stock_terms = _extract_analytics_stock_location_terms(stock_text)
    if stock_terms is not None:
        stock_codes, stock_names = stock_terms
        requested = {
            "stock_cd_list": stock_codes, "stock_nm_list": stock_names,
        }
        location_names = get_current_stock_location_name_map() if stock_names else {}
        resolved, stock_error = _resolve_analytics_stock_location_scope(
            requested, saved_codes=saved_stock_codes, location_names=location_names,
        )
        if stock_error:
            candidate_codes = resolved.get("__analytics_stock_candidates") or saved_stock_codes
            choices = ", ".join(
                f"{code} ({location_names[code]})" if location_names.get(code) else code
                for code in candidate_codes
            )
            message = (
                "여러 저장된 재고위치가 일치합니다. 코드 또는 정확한 이름으로 다시 지정해 주세요."
                if stock_error == "location_name_ambiguous"
                else "재고위치를 확인할 수 없습니다. 이 일일점검에 저장된 재고위치로 다시 지정해 주세요."
            )
            if choices:
                message += f" 선택 가능한 위치: {choices}"
            return {}, _dashboard_nlq_text_payload(
                message, status="input_required", params=params, question=text,
                reason_code=stock_error,
            )
        params["stock_cd_list"] = resolved["stock_cd_list"]

    for target_key, labels, expected_gcode in (
        ("product_group_list", ("제품그룹",), "0013"),
        ("product_di_list", ("제품구분",), "0004"),
        ("product_class_list", ("제품분류",), "0031"),
        ("vendor_group_list", ("거래처그룹",), "0019"),
        ("vendor_kind_list", ("거래처종류",), "0009"),
        ("io_gu_list", ("입출고구분",), "0012"),
    ):
        pairs = [
            f"{gcode}:{tcode}"
            for gcode, tcode in _context_business_code_pairs(text, labels)
            if gcode == expected_gcode
        ]
        if pairs:
            params[target_key] = (
                _profile_tcodes(pairs)
                if target_key == "io_gu_list"
                else list(dict.fromkeys(pairs))
            )

    conditions, residual = _extract_dashboard_nlq_conditions(
        stock_basis.get("text_without_stock_basis") or text
    )
    if conditions.get("담당자") and not any(
        key in conditions for key in ("발주담당자", "제약담당자", "발주처", "제약사", "제조사")
    ):
        return {}, _dashboard_nlq_text_payload(
            "담당자 역할을 지정해 주세요. 발주담당자 또는 제약담당자로 조회할 수 있습니다.",
            status="input_required", params={**params, "_ambiguous_staff_role": True}, question=text,
        )
    for label, key in (("발주담당자", "dashboard_order_staff_nm"), ("제약담당자", "dashboard_pharma_staff_nm")):
        if conditions.get(label):
            params[key] = conditions[label]
            params["order_staff_label" if label == "발주담당자" else "pharma_staff_label"] = conditions[label]
    mode, supplier_text = SCOPE_ALL, ""
    supplier_mode_explicit = False
    if "발주처" in conditions:
        mode, supplier_text = SCOPE_ORDER_VENDOR, conditions["발주처"]
        supplier_mode_explicit = True
    elif "제약사" in conditions or "제조사" in conditions:
        mode = SCOPE_MANUFACTURER
        supplier_text = conditions.get("제약사") or conditions.get("제조사") or ""
        supplier_mode_explicit = True
    elif residual:
        mode, supplier_text = SCOPE_MANUFACTURER, residual

    # Dashboard permits both "제약사 한미" and "한미 제약사".  The
    # extractor intentionally retains a bare mode label, so consume the
    # remaining supplier phrase only when that explicit label has no value.
    if supplier_mode_explicit and not supplier_text and residual:
        supplier_text = residual
        residual = ""

    # A Dashboard manager-only question has one deterministic default: order
    # vendor.  This avoids an artificial manufacturer/order-vendor ambiguity
    # while preserving explicit supplier modes and unlabelled supplier names.
    manager_text = str(conditions.get("담당자") or "").strip()
    supplier_mode_defaulted = False
    if manager_text and not supplier_mode_explicit and not supplier_text:
        mode = SCOPE_ORDER_VENDOR
        supplier_mode_defaulted = True

    supplier_rows: list[dict[str, str]] = []
    if supplier_text and supplier_text != "전체":
        supplier_rows = resolve_supplier_vendor_codes(supplier_text, mode=mode)
        if not supplier_rows:
            logger.info(
                "[dashboard.nlq.resolve] stage=supplier status=no_match mode=%s supplier_query_present=True "
                "supplier_code_count=0 manager_query_present=%s",
                mode,
                bool(conditions.get("담당자")),
            )
            return {}, _dashboard_nlq_text_payload(
                "해당 제약사 또는 발주처를 찾을 수 없습니다.",
                status="no_data", params=params, question=text,
            )
        logger.info(
            "[dashboard.nlq.resolve] stage=supplier status=resolved mode=%s supplier_query_present=True "
            "supplier_code_count=%s manager_query_present=%s facts_called=False",
            mode,
            len(supplier_rows),
            bool(conditions.get("담당자")),
        )
    else:
        logger.info(
            "[dashboard.nlq.resolve] stage=supplier status=%s mode=%s supplier_query_present=False "
            "supplier_code_count=0 manager_query_present=%s facts_called=False",
            "mode_only" if supplier_mode_explicit else "not_requested",
            mode,
            bool(conditions.get("담당자")),
        )
    supplier_label = _dashboard_nlq_scope_label(supplier_rows, query=supplier_text)
    params.update({
        "product_supplier_scope_mode": mode,
        "manufacturer_codes": [row["code"] for row in supplier_rows] if mode == SCOPE_MANUFACTURER else [],
        "order_vendor_codes": [row["code"] for row in supplier_rows] if mode == SCOPE_ORDER_VENDOR else [],
        "manufacturer_manager_codes": [], "purchase_manager_codes": [],
        "manufacturer_test_query": supplier_text if mode == SCOPE_MANUFACTURER else "",
        "supplier_scope_label": supplier_label,
        "supplier_scope_names": [str(row.get("name") or "").strip() for row in supplier_rows],
        "supplier_manager_label": "전체",
        "supplier_manager_labels": [],
    })

    if manager_text:
        modes = [mode] if (supplier_mode_explicit or supplier_mode_defaulted) else [SCOPE_MANUFACTURER, SCOPE_ORDER_VENDOR]
        matched_by_mode: dict[str, list[dict[str, str]]] = {}
        for candidate_mode in modes:
            # Resolve the manager across the selected supplier *mode*, not
            # only inside a separately named supplier.  The facts SQL applies
            # both code ranges as an AND condition.  Restricting this lookup
            # first turns a valid explicit supplier+manager query into a
            # resolver no-match before facts can distinguish real no-data.
            options = load_supplier_manager_options(mode=candidate_mode)
            matches = [row for row in options if manager_text == str(row.get("code") or "").strip() or manager_text in str(row.get("name") or "").strip()]
            if matches:
                matched_by_mode[candidate_mode] = matches
        if len(matched_by_mode) != 1:
            ambiguous = bool(matched_by_mode)
            message = (
                "담당자 조건이 제약사와 발주처에 모두 존재합니다. 제약사 또는 발주처를 지정해 주세요."
                if ambiguous else "해당 담당자를 찾을 수 없습니다."
            )
            logger.info(
                "[dashboard.nlq.resolve] stage=manager status=%s supplier_mode=%s supplier_code_count=%s "
                "manager_match_mode_count=%s manager_code_count=0 facts_called=False",
                "ambiguous" if ambiguous else "no_match",
                mode,
                len(params.get("manufacturer_codes") or params.get("order_vendor_codes") or []),
                len(matched_by_mode),
            )
            return {}, _dashboard_nlq_text_payload(
                message, status="input_required" if ambiguous else "no_data",
                params=params, question=text,
            )
        resolved_mode, rows = next(iter(matched_by_mode.items()))
        params["product_supplier_scope_mode"] = resolved_mode
        manager_key = "manufacturer_manager_codes" if resolved_mode == SCOPE_MANUFACTURER else "purchase_manager_codes"
        params[manager_key] = list(dict.fromkeys(str(row.get("code") or "").strip() for row in rows))
        params["supplier_manager_label"] = _dashboard_nlq_manager_label(rows)
        params["supplier_manager_labels"] = [str(row.get("name") or "").strip() for row in rows]
        logger.info(
            "[dashboard.nlq.resolve] stage=manager status=resolved supplier_mode=%s supplier_code_count=%s "
            "manager_match_mode_count=1 manager_code_count=%s manager_lookup_supplier_restricted=False facts_called=False",
            resolved_mode,
            len(params.get("manufacturer_codes") or params.get("order_vendor_codes") or []),
            len(params.get(manager_key) or []),
        )

    try:
        normalized = normalize_dashboard_lite_params(params)
    except ValueError as exc:
        if str(exc) != "Dashboard Lite 시작월이 종료월보다 늦습니다.":
            raise
        logger.info(
            "[dashboard.nlq.validation] result_status=validation_error "
            "reason_code=start_month_after_end_month source_call_count=0 facts_called=False"
        )
        return {}, _dashboard_nlq_text_payload(
            "시작월이 종료월보다 늦습니다. 조회기간을 확인해 주세요. "
            "예: 202509 ~ 202510처럼 시작월이 종료월보다 같거나 이전이어야 합니다.",
            status="validation_error",
            reason_code="start_month_after_end_month",
            params=params,
            question=text,
            source_call_count=0,
        )
    logger.info(
        "[dashboard.nlq.params] explicit_period=%s supplier_mode=%s supplier_mode_explicit=%s supplier_mode_defaulted=%s supplier_count=%s manager_count=%s "
        "supplier_query_present=%s manager_query_present=%s profile_found=%s",
        explicit_period, normalized.get("product_supplier_scope_mode"), supplier_mode_explicit, supplier_mode_defaulted,
        len(normalized.get("manufacturer_codes") or normalized.get("order_vendor_codes") or []),
        len(normalized.get("manufacturer_manager_codes") or normalized.get("purchase_manager_codes") or []),
        bool(supplier_text), bool(manager_text),
        bool(profile),
    )
    return normalized, None


def _dashboard_nlq_has_no_facts(facts: Any) -> bool:
    """A deterministic Dashboard NLQ is empty when its product facts are empty."""
    if not isinstance(facts, dict):
        return True
    inventory = facts.get("inventory")
    if not isinstance(inventory, dict):
        return True
    return not bool(inventory.get("readiness_rows") or [])


def _try_handle_dashboard_nlq(
    text: str, *, room: Dict[str, Any], session_state: Dict[str, Any], logger
) -> bool:
    if not _resolve_dashboard_nlq_action(text):
        return False
    from app.ui.chat_middleware import get_current_chat_room_id, push_sims_result_to_chat
    from app.services.dashboard_request_coordinator import (
        DashboardRequestAlreadyRunning,
        DashboardRequestStale,
    )
    from app.sims.views.dashboard_lite import (
        build_dashboard_lite_result_payload,
        dashboard_request_publish_allowed,
        is_dashboard_query_timeout,
    )
    try:
        params, notice = _build_dashboard_nlq_params(text, session_state=session_state, logger=logger)
        if notice is not None:
            push_sims_result_to_chat(notice, _DASHBOARD_NLQ_ACTION)
            return True
        room_id = str(get_current_chat_room_id() or room.get("id") or "").strip()
        payload, cache = build_dashboard_lite_result_payload(
            params,
            room_id=room_id,
            company_id=str(params.get("company_id") or ""),
            action=_DASHBOARD_NLQ_ACTION,
            session_state=session_state,
        )
        if not dashboard_request_publish_allowed(cache, current_room_id=get_current_chat_room_id() or room.get("id") or ""):
            logger.info("[dashboard.nlq.guard] action=skip_stale_publish")
            return True
        facts_params = dict(cache.get("params") or {})
        facts = dict(cache.get("facts") or {})
        source_call_count = int(facts.get("source_call_count") or 0)
        facts_empty = _dashboard_nlq_has_no_facts(facts)
        logger.info(
            "[dashboard.nlq.facts] supplier_mode=%s supplier_code_count=%s manager_code_count=%s "
            "explicit_period=%s facts_called=True valid_fact_rows=%s source_call_count=%s result_status=%s",
            facts_params.get("product_supplier_scope_mode") or "",
            len(facts_params.get("manufacturer_codes") or facts_params.get("order_vendor_codes") or []),
            len(facts_params.get("manufacturer_manager_codes") or facts_params.get("purchase_manager_codes") or []),
            bool(facts_params.get("dashboard_nlq_explicit_period")),
            len((facts.get("inventory") or {}).get("readiness_rows") or []),
            source_call_count,
            "no_data" if facts_empty else "success",
        )
        if facts_empty:
            push_sims_result_to_chat(
                _dashboard_nlq_text_payload(
                    "해당 조회조건의 자료가 없습니다.",
                    status="no_data",
                    params=facts_params,
                    question=text,
                    source_call_count=source_call_count,
                ),
                _DASHBOARD_NLQ_ACTION,
            )
            return True
        meta = dict(payload.get("meta") or {})
        meta.pop("_dashboard_request_guard", None)
        meta.update({
            "nlq": True, "nlq_query": text, "canonical_action": _DASHBOARD_NLQ_ACTION,
            "_force_push": True, "_nlq_nonce": str(uuid.uuid4()),
        })
        meta.setdefault("result_status", "success")
        payload["meta"] = meta
        session_state["__dashboard_lite_result"] = cache
        push_sims_result_to_chat(payload, _DASHBOARD_NLQ_ACTION)
        return True
    except DashboardRequestAlreadyRunning:
        push_sims_result_to_chat(
            _dashboard_nlq_text_payload(
                "SIMS 일일점검이 이미 조회 중입니다. 기존 조회가 끝날 때까지 기다려 주세요.",
                status="already_running",
                params={},
                question=text,
                source_call_count=0,
            ),
            _DASHBOARD_NLQ_ACTION,
        )
        return True
    except DashboardRequestStale:
        logger.info("[dashboard.nlq.guard] action=stop_stale_request")
        return True
    except Exception as exc:
        logger.exception("[nlq.router] dashboard-nlq deterministic handler failed error_type=%s", type(exc).__name__)
        timeout = is_dashboard_query_timeout(exc)
        error_payload = _dashboard_nlq_text_payload(
            (
                "SIMS 일일점검 쿼리가 120초 제한시간을 초과했습니다. 자동 재시도하지 않았습니다."
                if timeout
                else "SIMS 일일점검을 완료하지 못했습니다. 조회 조건을 확인한 뒤 다시 시도해 주세요."
            ),
            status="query_timeout" if timeout else "routing_error",
            params={},
            question=text,
        )
        push_sims_result_to_chat(error_payload, _DASHBOARD_NLQ_ACTION)
        return True


def _apply_current_stock_defaults(
    params: Dict[str, Any], *, session_state: Dict[str, Any]
) -> Dict[str, Any]:
    """Apply only saved stock location/basis; current stock ignores IO kinds."""
    from app.services.ssai_analysis_profile_service import load_dashboard_profile, normalize_company_default_conditions
    from app.ui.ssai_login import get_selected_company

    out = dict(params or {})
    company_id = str((get_selected_company() or {}).get("company_id") or "").strip()
    profile: Dict[str, Any] = {}
    if company_id:
        cache = session_state.setdefault("__analysis_profile_company_cache", {})
        cached = cache.get(company_id) if isinstance(cache, dict) else None
        profile = cached if isinstance(cached, dict) else dict(load_dashboard_profile(company_id=int(company_id)) or {})
        if isinstance(cache, dict) and not isinstance(cached, dict):
            cache[company_id] = dict(profile)
    defaults = normalize_company_default_conditions(profile)
    explicit_stock = any(out.get(key) for key in ("stock_cd", "stock_cds", "stock_cd_list", "stock_nm", "stock_names"))
    if not explicit_stock:
        stock_codes = _profile_tcodes(defaults.get("stock_cd_list"))
        out["stock_cd_list"] = stock_codes
        out["stock_cds"] = stock_codes
        if len(stock_codes) == 1:
            out["stock_cd"] = stock_codes[0]
    if not str(out.get("stock_mode") or "").strip():
        out["stock_mode"] = str(defaults.get("stock_mode") or "real")
    for key in (
        "io_gu", "io_gu_list", "io_gu_pairs", "dashboard_io_gu_list",
        "sales_io_gu_list", "io_gu_prefix",
    ):
        out.pop(key, None)
    out["group_basis"] = "stock"
    out["current_stock_query"] = True
    out["io_gu_scope"] = "all"
    # Frequency-only requests bypass entity resolution, but must keep the
    # same code-to-display-name contract as ordinary current-stock requests.
    if not out.get("stock_location_name_map"):
        from app.services.io_nlq import get_current_stock_location_name_map

        stock_location_name_map = get_current_stock_location_name_map()
        if stock_location_name_map:
            out["stock_location_name_map"] = stock_location_name_map
    return out


def _apply_product_inventory_defaults(
    params: Dict[str, Any],
    *,
    text: str,
    session_state: Dict[str, Any],
    source_out: Dict[str, str] | None = None,
) -> Dict[str, Any]:
    """Apply the saved stock basis/location to a product-inventory NLQ."""
    from app.services.ssai_analysis_profile_service import (
        build_company_default_adapter,
        load_dashboard_profile,
    )
    from app.ui.ssai_login import get_selected_company

    out = dict(params or {})
    company_id = str((get_selected_company() or {}).get("company_id") or "").strip()
    profile: Dict[str, Any] = {}
    if company_id:
        cache = session_state.setdefault("__analysis_profile_company_cache", {})
        cached = cache.get(company_id) if isinstance(cache, dict) else None
        profile = cached if isinstance(cached, dict) else dict(load_dashboard_profile(company_id=int(company_id)) or {})
        if isinstance(cache, dict) and not isinstance(cached, dict):
            cache[company_id] = dict(profile)

    compact_text = re.sub(r"\s+", "", str(text or ""))
    clear_stock = any(token in compact_text for token in (
        "전체재고위치", "재고위치전체", "모든재고위치", "전재고위치",
        "전체창고", "창고전체", "모든창고", "전창고",
    ))
    explicit_stock_codes = _analytics_nlq_values(out, "stock_cd_list", "stock_cds", "stock_cd")
    explicit_stock_names = _analytics_nlq_values(out, "stock_nm", "stock_nm_list", "stock_names")
    explicit_keys: set[str] = set()
    if str(out.get("stock_mode") or "").strip():
        explicit_keys.add("stock_mode")
    if explicit_stock_codes or explicit_stock_names:
        explicit_keys.add("stock_cd_list")

    adapter = build_company_default_adapter(
        profile,
        supported_keys={"stock_mode", "stock_cd_list"},
        explicit={
            "stock_mode": out.get("stock_mode"),
            "stock_cd_list": explicit_stock_codes,
        },
        explicit_keys=explicit_keys,
        clear_keys={"stock_cd_list"} if clear_stock else set(),
    )
    sources = dict(adapter.get("sources") or {})
    effective = dict(adapter.get("effective") or {})

    if sources.get("stock_mode") == "default":
        out["stock_mode"] = effective.get("stock_mode")
    stock_source = sources.get("stock_cd_list")
    if stock_source == "default":
        stock_codes = _profile_tcodes(effective.get("stock_cd_list"))
        out["stock_cd_list"] = stock_codes
        out["stock_cds"] = stock_codes
        out["stock_cd"] = stock_codes[0] if len(stock_codes) == 1 else ""
    elif stock_source == "explicit_clear":
        out["stock_cd_list"] = []
        out["stock_cds"] = []
        out["stock_cd"] = ""
        for key in ("stock_nm", "stock_nm_list", "stock_names"):
            out.pop(key, None)

    if source_out is not None:
        source_out.update({
            key: ("company_default" if source == "default" else source)
            for key, source in sources.items()
            if key in {"stock_mode", "stock_cd_list"}
        })
    return out


#=============================================================================
# 입출고/명세서/재고 NLQ 라우팅
# - _looks_like_io_nlq()로 판정된 문장은 _try_handle_io_nlq()로 처리한다.
# - io_nlq가 action/params 해석
# - 서비스 함수 우선 호출 
# - 서비스 실패 시에만 view fallback 
# - 결과를 채팅 pending 큐로 push
def _io_nlq_log_search_fields(action: str, params: Dict[str, Any]) -> list[str]:
    """Return semantic search roles without changing parser/service parameters."""
    if str(params.get("nlq_unlabeled_name") or "").strip():
        if action == "제품재고현황 조회":
            return ["purchase_vendor", "order_vendor", "product", "manufacturer"]
        if action == "현재고 조회":
            return ["product", "manufacturer"]
        return ["transaction_vendor", "product", "manufacturer"]
    field_map = {
        "ven_nm": "purchase_vendor" if action == "제품재고현황 조회" else "transaction_vendor",
        "order_nm": "order_vendor",
        "maker_nm": "manufacturer",
        "physic_nm": "product",
    }
    return [role for key, role in field_map.items() if str(params.get(key) or "").strip()]


_IO_DETAIL_SOURCE_ACTIONS = frozenset(
    {
        "입고명세 조회",
        "출고명세 조회",
        "거래명세서 공통 조회",
        "세금계산서 공통 조회",
        "실재고월집계 조회",
        "장부재고월집계 조회",
    }
)


def _record_io_display_source_query_meta(meta: Dict[str, Any], action: str) -> None:
    """Record the detail display SELECT once before a possible full-source SELECT."""
    normalized_action = str(action or "").strip()
    if normalized_action == "발주 계산":
        # Calculation owns its measured multi-source budget; display is not another SELECT.
        return
    if normalized_action not in _IO_DETAIL_SOURCE_ACTIONS:
        try:
            from app.sims.meta.erp_table_feature_registry import get_action_spec

            if not get_action_spec(normalized_action):
                return
        except Exception:
            return
    if int(meta.get("display_source_query_count") or 0) > 0:
        return
    # Some services already record the display query. Preserve that count rather
    # than adding it again; older detail services are normalized here.
    if int(meta.get("source_call_count") or 0) <= 0:
        meta["source_call_count"] = 1
    meta["display_source_query_count"] = 1


def _io_payload_df(value: Any) -> pd.DataFrame | None:
    if value is None:
        return None
    if isinstance(value, pd.DataFrame):
        return value
    if isinstance(value, list):
        try:
            return pd.DataFrame(value)
        except Exception:
            return None
    if isinstance(value, dict):
        for key in ("df", "df_display", "table", "records", "rows", "data"):
            nested = value.get(key)
            if isinstance(nested, pd.DataFrame):
                return nested
            if isinstance(nested, list):
                try:
                    return pd.DataFrame(nested)
                except Exception:
                    pass
        try:
            return pd.DataFrame(value)
        except Exception:
            return None
    return None


def _io_payload_table_frames(payload: Dict[str, Any]) -> tuple[pd.DataFrame | None, pd.DataFrame | None]:
    """Preserve a full query frame independently from its bounded display projection."""
    full_df = _io_payload_df(payload.get("df"))
    display_df = _io_payload_df(payload.get("df_display"))
    if not isinstance(full_df, pd.DataFrame):
        for key in ("table", "records", "data"):
            full_df = _io_payload_df(payload.get(key))
            if isinstance(full_df, pd.DataFrame):
                break
    if not isinstance(display_df, pd.DataFrame):
        display_df = full_df
    return full_df, display_df


def _io_payload_user_message(payload: Any, *, fallback: str) -> str:
    """내부 사전을 문자열화하지 않고 승인된 사용자 안내문만 고른다."""
    if isinstance(payload, str):
        return payload.strip() or fallback
    if not isinstance(payload, dict):
        return fallback
    meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    for value in (
        payload.get("message"),
        payload.get("data"),
        meta.get("summary_md"),
        meta.get("summary"),
    ):
        if isinstance(value, str) and value.strip() and not value.lstrip().startswith("{"):
            return value.strip()
    return fallback


def _try_handle_io_nlq(
    txt: str,
    *,
    room: Dict[str, Any],
    session_state: Dict[str, Any],
    make_ts: Callable[[], str],
    next_seq: Callable[[], int],
    logger,
) -> bool:
    """
    입출고/명세서/재고 NLQ 라우팅
    - io_nlq가 action/params 해석
    - service 함수 우선 호출
    - service 실패 시에만 view fallback
    - 결과를 채팅 pending 큐로 push
    """
    trace_request_id = uuid.uuid4().hex
    _trace = _make_nlq_trace(logger, txt, trace_request_id)

    _trace("start")

    try:
        from app.services.io_nlq import (
            _extract_unlabeled_entity_phrase,
            has_unconsumed_detail_condition,
            has_current_stock_executable_structured_filter,
            normalize_current_stock_location_label,
            remove_outbound_frequency_phrase,
            remove_product_inventory_grade_phrases,
            resolve_io_nlq,
            resolve_current_stock_entity_condition,
            resolve_unlabeled_io_entity_condition,
        )
    except Exception:
        logger.exception("[nlq.router] failed to import io_nlq")
        return False

    try:
        from app.ui.chat_middleware import push_sims_result_to_chat
    except Exception:
        logger.exception("[nlq.router] failed to import chat_middleware")
        return False

    parsed = None

    pending_pick = session_state.get("__io_pending_product_pick") or {}
    pick_index = _extract_pending_product_choice_index(txt)

    if pick_index is not None and isinstance(pending_pick, dict):
        pending_action = str(pending_pick.get("action") or "").strip()
        pending_params = dict(pending_pick.get("params") or {})
        candidates = pending_pick.get("candidates") or []

        if pending_action and isinstance(candidates, list) and candidates:

            if 1 <= pick_index <= len(candidates):
                picked = candidates[pick_index - 1] or {}

                picked_code = str(picked.get("제품코드") or "").strip()
                picked_name = str(picked.get("제품명") or "").strip()

                parsed = {
                    "action": pending_action,
                    "params": {
                        **pending_params,
                        "physic_cd": picked_code,
                        "physic_nm": picked_name,
                    },
                }

                # 후보표가 화면에 남아 있는 동안에는
                # 사용자가 3번 선택 후 4번을 다시 입력할 수 있어야 한다.
                # 따라서 후보 pending은 지우지 않고 유지한다.
                session_state["__io_pending_product_pick"] = {
                    "action": pending_action,
                    "params": pending_params,
                    "candidates": candidates,
                    "last_pick_index": pick_index,
                    "last_pick_code": picked_code,
                    "last_pick_name": picked_name,
                }

                # 이번 선택 결과 조회 후에도 pending을 유지하라는 표시
                session_state["__io_keep_pending_product_pick_after_result"] = True

                logger.info(
                    "[nlq.router] io pending product pick resolved idx=%r action=%r code=%r",
                    pick_index,
                    pending_action,
                    picked_code,
                )                
            else:
                payload = {
                    "final": True,
                    "type": "text",
                    "title": pending_action or "제품수불현황 조회",
                    "action": pending_action or "제품수불현황 조회",
                    "params": pending_params,
                    "data": f"후보 번호 {pick_index}번은 없습니다. 1번부터 {len(candidates)}번 중에서 입력해 주세요.",
                    "message": f"후보 번호 {pick_index}번은 없습니다. 1번부터 {len(candidates)}번 중에서 입력해 주세요.",
                    "meta": {
                        "nlq": True,
                        "nlq_query": txt,
                        "nlq_trace_request_id": trace_request_id,
                        "_force_push": True,
                        "_nlq_nonce": str(uuid.uuid4()),
                    },
                }
                push_sims_result_to_chat(payload, payload["action"])
                session_state["__scroll_to_msg"] = (
                    session_state.get("__sims_last_msg_id") or session_state.get("__scroll_to_msg")
                )
                return True

    txt_for_io = normalize_current_stock_location_label(
        _append_lookup_verb_for_io(_normalize_io_action_spacing(txt))
    )
    if not isinstance(parsed, dict):

        parsed = resolve_io_nlq(txt_for_io)

        # 방어 fallback:
        # io_nlq.py가 "제품수불현황 제품명" 형태를 놓쳐도 무응답이 되지 않게 한다.
        if not isinstance(parsed, dict):
            m = re.match(
                r"^(제품수불현황|제품수불부|제품수불)\s+(.+?)(?:\s*조회)?$",
                txt_for_io,
            )
            if m:
                product_text = str(m.group(2) or "").strip()
                product_text = re.sub(
                    r"\s*(조회|검색|찾아줘|찾아봐|찾아|보여줘|알려줘|확인)\s*$",
                    "",
                    product_text,
                ).strip()

                if product_text:
                    parsed = {
                        "action": "제품수불현황 조회",
                        "params": {
                            "physic_nm": product_text,
                        },
                    }

    if not isinstance(parsed, dict):
        return False

    action = str(parsed.get("action") or "").strip()
    params = dict(parsed.get("params") or {})
    if not action:
        return False
    if action == "조회조건 확인" or (action == "발주 계산" and params.get("_ambiguous_order_type")):
        message = parsed["condition_hint"]
        push_sims_result_to_chat({
            "final": True, "type": "text", "title": action if action == "조회조건 확인" else "발주 유형 확인", "action": action,
            "params": {}, "data": message, "message": message,
            "meta": {"nlq": True, "nlq_query": txt, "result_status": "input_required",
                     "service_call_skipped": True, "source_call_count": 0},
        }, action)
        return True
    if parsed.get("scope_bound"):
        # Never run a scoped plan through the generic service/view retry path.
        owned = _registered_detail_request(txt, session_state, room)
        return _run_registered_detail(owned, room, session_state) if owned else False
    if action == '발주조회' and params.pop('_outstanding_period_required', False):
        message = '미입고 조회의 발주기간을 지정해 주세요. 예: 지난달 미입고현황. 기간을 지정하지 않아 조회하지 않았습니다.'
        push_sims_result_to_chat({
            'final': True, 'type': 'text', 'title': '미입고 조회기간 확인', 'action': action,
            'params': params, 'data': message, 'message': message,
            'meta': {'nlq': True, 'nlq_query': txt, 'result_status': 'input_required',
                     'service_call_skipped': True, 'source_call_count': 0, '_force_push': True,
                     '_nlq_nonce': str(uuid.uuid4())},
        }, action)
        _trace('finish', trace_action=action, trace_params=params, result_status='input_required',
               rows=0, source_stage='missing_order_period', source_call_count=0)
        return True
    unsupported_conditions = params.pop("_unsupported_order_conditions", []) if action == "발주조회" else []
    if params.pop("_unsupported_period_role", False):
        unsupported_conditions.append("날짜 역할 또는 기간 범위")
    if unsupported_conditions:
        message = (
            f"{action}는 다음 조건을 지원하지 않습니다: {', '.join(unsupported_conditions)}. "
            "해당 조건을 제외한 전체 조회는 실행하지 않았습니다. "
            "지원되는 조건으로 다시 질문해 주세요."
        )
        push_sims_result_to_chat({
            "final": True, "type": "text", "title": "SIMS 조회조건 확인",
            "action": action, "params": params, "data": message, "message": message,
            "meta": {"nlq": True, "nlq_query": txt, "result_status": "input_required",
                     "execution_status": "input_required", "unsupported_conditions": unsupported_conditions,
                     "service_call_skipped": True, "source_call_count": 0,
                     "row_count": 0, "row_count_total": 0, "_force_push": True,
                     "_nlq_nonce": str(uuid.uuid4())},
        }, action)
        _trace("finish", trace_action=action, trace_params=params,
               result_status="input_required", rows=0, source_stage="unsupported_condition",
               source_call_count=0)
        return True
    entity_txt_for_io = txt_for_io
    trailing_subject = ""
    if action in {"현재고 조회", "제품재고현황 조회"}:
        from app.services.io_nlq import (
            _has_explicit_all_stock_locations, get_current_stock_location_name_map,
            resolve_stock_location_codes,
        )

        all_stock = _has_explicit_all_stock_locations(txt_for_io)
        location_names = get_current_stock_location_name_map() if not all_stock and "재고위치" in txt_for_io else {}
        stock_terms, entity_txt_for_io, trailing_subject = _split_general_stock_location_subject(
            txt_for_io, location_names,
        )
        if all_stock:
            for key in ("stock_nm", "nlq_unlabeled_name"):
                params.pop(key, None)
        if stock_terms is not None and not _has_explicit_all_stock_locations(txt_for_io):
            codes, names = stock_terms
            selected, stock_error, candidates = resolve_stock_location_codes(
                codes, names, allowed_codes=list(location_names), location_names=location_names,
            )
            if stock_error:
                choices = ", ".join(
                    f"{code} ({location_names[code]})" for code in candidates[:5]
                    if stock_error == "location_name_ambiguous" and code in location_names
                )
                message = "재고위치를 확인할 수 없습니다. 등록된 코드 또는 정확한 이름으로 다시 지정해 주세요."
                if stock_error == "location_name_ambiguous":
                    message = "여러 재고위치가 일치합니다. 코드 또는 정확한 이름으로 다시 지정해 주세요."
                if choices:
                    message += f" 선택 가능한 위치: {choices}"
                push_sims_result_to_chat({
                    "final": True, "type": "text", "title": action, "action": action,
                    "params": params, "data": message, "message": message,
                    "meta": {"nlq": True, "nlq_query": txt, "result_status": "input_required",
                             "service_call_skipped": True, "source_call_count": 0,
                             "stock_scope_reason": stock_error, "row_count": 0,
                             "row_count_total": 0, "_force_push": True,
                             "_nlq_nonce": str(uuid.uuid4())},
                }, action)
                return True
            params["stock_cds"] = selected
            params["stock_cd_list"] = list(selected)
            params["stock_cd"] = selected[0] if len(selected) == 1 else ""
            params["stock_location_name_map"] = location_names
            for key in ("stock_nm", "stock_nm_list", "stock_names"):
                params.pop(key, None)
            explicit_product = str(params.get("physic_nm") or "").strip()
            if trailing_subject and explicit_product and explicit_product != trailing_subject:
                message = "제품 검색어가 둘 이상입니다. 제품명을 하나로 지정해 다시 조회해 주세요."
                push_sims_result_to_chat({
                    "final": True, "type": "text", "title": action, "action": action,
                    "params": params, "data": message, "message": message,
                    "meta": {"nlq": True, "nlq_query": txt, "result_status": "input_required",
                             "service_call_skipped": True, "source_call_count": 0,
                             "row_count": 0, "row_count_total": 0, "_force_push": True,
                             "_nlq_nonce": str(uuid.uuid4())},
                }, action)
                return True
            if trailing_subject and (
                action == "제품재고현황 조회" or params.get("maker_nm") or params.get("maker_cd")
            ):
                params["physic_nm"] = trailing_subject
            parsed["params"] = params
    registered_residual_entity = str(params.pop("_registered_unlabeled_entity", "") or "").strip()
    if action in {"발주조회", "입고예정조회", "발주 계산"}:
        from app.services.order_stock_location_scope import prepare_order_stock_scope

        try:
            params, stock_error, candidates = prepare_order_stock_scope(
                params, saved_only=True,
            )
        except Exception:
            logger.exception("[nlq.router] order stock scope validation failed action=%r", action)
            stock_error, candidates = "scope_unavailable", []
        if stock_error:
            message = "재고위치를 확인할 수 없습니다. 등록된 코드 또는 정확한 이름으로 다시 지정해 주세요."
            if stock_error == "location_name_ambiguous":
                message = "여러 재고위치가 일치합니다. 코드 또는 정확한 이름으로 다시 지정해 주세요."
            elif stock_error in {"no_saved_locations", "profile_unavailable"}:
                message = "회사 기본 재고위치가 설정되지 않았습니다. 저장 조건을 확인해 주세요."
            payload = {
                "final": True, "type": "text", "title": action, "action": action,
                "params": params, "data": message, "message": message,
                "meta": {"nlq": True, "nlq_query": txt, "result_status": "input_required",
                         "service_call_skipped": True, "source_call_count": 0,
                         "stock_scope_reason": stock_error, "row_count": 0,
                         "row_count_total": 0, "_force_push": True,
                         "_nlq_nonce": str(uuid.uuid4())},
            }
            push_sims_result_to_chat(payload, action)
            return True
        parsed["params"] = params
    if registered_residual_entity and action in {"최종 계약단가 조회", "계약단가 이력 조회"}:
        # R070's parser keeps the historical physic_nm projection for direct
        # parser callers.  In the production route it is only tentative until
        # the common ERP entity authority identifies the unlabeled subject.
        if str(params.get("physic_nm") or "").strip() == registered_residual_entity:
            params.pop("physic_nm", None)
        params["_r070_unlabeled_name"] = registered_residual_entity
    parsed_condition_keys = set(params)

    _trace("parsed", trace_action=action, trace_params=params)

    if has_unconsumed_detail_condition(txt_for_io, action, params):
        message = (
            "조회 대상이나 분석 종류를 확정하지 못했습니다. 조건 없는 전체 조회는 실행하지 않았습니다. "
            "거래처·제약사·제품 중 대상 종류와 원하는 조회를 지정해 주세요."
        )
        payload = {
            "final": True, "type": "text", "title": "SIMS 조회조건 확인",
            "action": action, "params": params, "data": message, "message": message,
            "meta": {"nlq": True, "nlq_query": txt, "result_status": "input_required",
                     "service_call_skipped": True, "source_call_count": 0,
                     "nlq_trace_request_id": trace_request_id, "_force_push": True,
                     "_nlq_nonce": str(uuid.uuid4())},
        }
        push_sims_result_to_chat(payload, action)
        _trace("finish", trace_action=action, trace_params=params,
               result_status="input_required", rows=0, source_stage="condition_unresolved",
               source_call_count=0)
        logger.info("[sims.help] reason=unconsumed_detail_condition action=%s erp_call_count=0", action)
        return True

    if action in {"입고명세 조회", "출고명세 조회"}:
        # These legacy services do not use the registered ERP query wrapper.
        from app.services.erp_table_query_service import query_scope
        from app.services.ssai_permission_policy import get_required_permission

        try:
            query_scope(get_required_permission(action=action), fresh=False)
        except PermissionError as exc:
            push_sims_result_to_chat({
                "final": True, "type": "text", "action": action, "title": "SIMS 조회 권한 확인",
                "data": str(exc), "message": str(exc),
                "meta": {"nlq": True, "result_status": "permission_denied",
                         "service_call_skipped": True, "source_call_count": 0},
            }, action)
            _trace("finish", trace_action=action, result_status="permission_denied",
                   rows=0, source_stage="authorization", source_call_count=0)
            return True

    try:
        from app.sims.meta.erp_table_feature_registry import get_action_spec

        registered_filter_contract = get_action_spec(action) is not None
    except Exception:
        registered_filter_contract = False

    # Label-free proper nouns are never assigned to a condition by wording
    # alone.  The IO master relationships must identify exactly one semantic
    # target; otherwise retain the existing candidate-table result contract.
    inventory_entity_text = remove_product_inventory_grade_phrases(entity_txt_for_io)
    if action == "현재고 조회" and params.get("frequency_grade"):
        inventory_entity_text = remove_outbound_frequency_phrase(inventory_entity_text)
    inventory_entity_phrase = _extract_unlabeled_entity_phrase(inventory_entity_text, action)
    current_stock_structured_only = (
        action == "현재고 조회"
        and has_current_stock_executable_structured_filter(params)
        and not any(
            str(params.get(key) or "").strip()
            for key in ("physic_cd", "physic_nm", "maker_cd", "maker_nm", "nlq_unlabeled_name")
        )
        and not inventory_entity_phrase
    )
    inventory_grade_only = (
        action in {"현재고 조회", "제품재고현황 조회"}
        and any(str(params.get(key) or "").strip() for key in ("frequency_grade", "profit_grade", "contribution_grade"))
        and not any(
            str(params.get(key) or "").strip()
            for key in ("physic_cd", "physic_nm", "maker_cd", "maker_nm", "nlq_unlabeled_name")
        )
        and not inventory_entity_phrase
    )
    if params.pop("_ambiguous_grouping_label", False):
        entity_resolution = {
            "status": "grouping_scope_required",
            "params": params,
            "resolved_kind": "grouping_scope_required",
        }
    elif params.pop("_product_prescription_semantic_conflict", False):
        entity_resolution = {
            "status": "product_prescription_semantic_conflict",
            "params": params,
            "resolved_kind": "product_prescription_semantic_conflict",
        }
    elif action == "제품정보 조회":
        # 제품정보는 제품코드/제품명/제조사와 제품구분 조건을 한 번의
        # 제품 master 조회 안에서 판정한다. 공통 entity resolver를 먼저
        # 실행하면 추가 ERP round trip 뒤에 전용 service가 차단된다.
        entity_resolution = {
            "status": "resolved",
            "params": params,
            "resolved_kind": "product_information_authority",
        }
    elif (
        registered_residual_entity
        and action in {"최종 계약단가 조회", "계약단가 이력 조회"}
    ):
        # R070 owns a single-statement authority/result contract. Running the
        # common vendor/manufacturer/product resolvers here would add ERP
        # round trips before the final R070 query.
        entity_resolution = {
            "status": "resolved",
            "params": params,
            "resolved_kind": "r070_single_call",
        }
    elif registered_filter_contract and registered_residual_entity:
        entity_resolution = resolve_unlabeled_io_entity_condition(
            txt_for_io,
            action=action,
            params=params,
            residual_phrase=registered_residual_entity,
        )
    elif registered_filter_contract and action in {"입고명세 조회", "출고명세 조회"}:
        # Registry metadata owns labelled filters, but a remaining proper noun
        # still needs the common detail resolver before the handler is called.
        # Explicitly labelled and unfiltered requests remain unchanged there.
        entity_resolution = resolve_unlabeled_io_entity_condition(
            txt_for_io,
            action=action,
            params=params,
        )
    elif registered_filter_contract:
        # Registry-backed parsers own their filter metadata. Reinterpreting the
        # action text as an unlabeled ERP entity blocks valid unfiltered lists.
        entity_resolution = {
            "status": "resolved",
            "params": params,
            "resolved_kind": "registered_filters",
        }
    elif current_stock_structured_only:
        # Product group/division/class, grade, and explicit stock-location
        # filters are complete current-stock conditions. They do not need a
        # manufacturer-or-product master lookup before the inventory service.
        entity_resolution = {
            "status": "resolved",
            "params": params,
            "resolved_kind": "current_stock_structured_filters",
        }
    elif inventory_grade_only:
        # An explicitly labelled grade is already a complete local filter.
        # Do not reinterpret its grade token as a product/manufacturer name.
        entity_resolution = {"status": "resolved", "params": params, "resolved_kind": "inventory_grade_only"}
    else:
        entity_text = inventory_entity_text
        entity_resolution = (
            resolve_current_stock_entity_condition(entity_text, params=params)
            if action == "현재고 조회"
            else resolve_unlabeled_io_entity_condition(entity_text, action=action, params=params)
        )
    resolved_params = entity_resolution.get("params")
    if isinstance(resolved_params, dict):
        # The resolver may remove parser-tentative fields even when no
        # unlabeled entity remains.  Keep that action-consumed cleanup before
        # evaluating its status; otherwise raw action text re-enters params.
        params = dict(resolved_params)
        parsed["params"] = params
    if trailing_subject and action == "제품재고현황 조회":
        # A subject trailing a verified location is a product search, not
        # the broad vendor/product/manufacturer OR lookup for a bare name.
        params.pop("nlq_unlabeled_name", None)
        params["physic_nm"] = trailing_subject
        parsed["params"] = params

    entity_status = str(entity_resolution.get("status") or "")
    if entity_status in {
        "input_required", "candidate_required", "not_found", "resolution_unavailable",
        "product_prescription_semantic_conflict", "grouping_scope_required",
    }:
        candidates = list(entity_resolution.get("candidates") or [])
        show_candidates = entity_status == "candidate_required"
        candidate_labels = {
            "transaction_vendor": "거래처",
            "cost_apply": "단가적용처",
            "manufacturer": "제조사",
            "product": "제품",
        }
        candidate_df = pd.DataFrame([
            {
                "조건 종류": candidate_labels.get(str(row.get("match_type") or ""), "조건"),
                "조건명": str(row.get("match_value") or "").strip(),
            }
            for row in candidates
        ]) if show_candidates else pd.DataFrame()
        if entity_status == "grouping_scope_required":
            from app.ui.knowledge_chat_adapter import SimsHelpIntent, verified_sims_help_text

            subject_match = re.search(r"(발주처|제조사)(?:명)?별\s+([^\s,]+)", txt_for_io)
            message = verified_sims_help_text(
                SimsHelpIntent(
                    "grouping_scope_required", txt,
                    subject_match.group(1) if subject_match else "",
                    subject_match.group(2) if subject_match else "",
                ),
                allowed_actions={action},
            )
        elif entity_status == "product_prescription_semantic_conflict":
            message = "전문약과 일반약 제품구분이 함께 지정되었습니다. 한 가지 제품구분만 지정해 다시 조회해 주세요."
        elif entity_status == "candidate_required":
            if action == "현재고 조회":
                message = "후보가 여러 개입니다. 제조사 또는 제품 후보 중 하나를 선택해 다시 조회해 주세요."
            elif action in {"최종 계약단가 조회", "계약단가 이력 조회"}:
                message = "후보가 여러 개입니다. 단가적용처, 제약사 또는 제품 후보 중 하나를 선택해 다시 조회해 주세요."
            else:
                message = "조건 이름을 확인할 수 없습니다. 거래처, 제약사, 제품 중 하나를 지정해 다시 조회해 주세요."
        elif entity_status == "input_required":
            message = (
                "조회할 제품명·제품코드·제조사 등을 입력해 주세요.\n\n"
                "예: 아스피린 현재고 조회"
            )
        elif entity_status == "resolution_unavailable":
            condition_kinds = "단가적용처·제약사·제품" if action in {"최종 계약단가 조회", "계약단가 이력 조회"} else "거래처·제약사·제품"
            message = f"조회 조건을 확인하는 중 오류가 발생했습니다. {condition_kinds} 중 조건 종류를 명시해 다시 조회해 주세요."
        else:
            if action == "현재고 조회":
                message = "해당 제조사 또는 제품을 찾을 수 없습니다."
            elif action in {"최종 계약단가 조회", "계약단가 이력 조회"}:
                message = "해당 조건과 일치하는 단가적용처·제약사·제품을 찾지 못했습니다."
            else:
                message = "해당 조건과 일치하는 거래처·제약사·제품을 찾지 못했습니다."
        payload = {
            "final": True,
            "type": "table" if not candidate_df.empty else "text",
            "title": action,
            "action": action,
            "params": params,
            "data": candidate_df if not candidate_df.empty else message,
            "message": message,
            "df": candidate_df if not candidate_df.empty else None,
            "df_display": candidate_df if not candidate_df.empty else None,
            "meta": {
                "nlq": True,
                "nlq_query": txt,
                "nlq_trace_request_id": trace_request_id,
                "result_status": (
                    "candidate_required" if entity_status == "candidate_required"
                    else "no_data" if entity_status == "not_found"
                    else "input_required"
                ),
                "input_required": entity_status in {
                    "input_required", "resolution_unavailable", "product_prescription_semantic_conflict",
                    "grouping_scope_required",
                },
                "candidate_table": show_candidates,
                "entity_resolution_status": entity_status,
                "candidate_count": int(len(candidates)),
                "notice_codes": [
                    "candidate_required" if entity_status == "candidate_required"
                    else "resolution_unavailable" if entity_status == "resolution_unavailable"
                    else "product_prescription_semantic_conflict" if entity_status == "product_prescription_semantic_conflict"
                    else "grouping_scope_required" if entity_status == "grouping_scope_required"
                    else "entity_not_found"
                ],
                "row_count": int(len(candidate_df)),
                "row_count_total": int(len(candidate_df)),
                "tableless_result": bool(candidate_df.empty),
                "service_call_skipped": True,
                "source_call_count": 0,
                "_force_push": True,
                "_nlq_nonce": str(uuid.uuid4()),
            },
        }
        if action == "발주 계산":
            payload['meta']['query_summary'] = ' | '.join(
                f"{label} {params.get(key)}{unit}" for key, label, unit in (
                    ('safety_days', '안전재고', '일'), ('target_days', '적정재고', '일'),
                    ('closing_day', '결제/마감일', '일'), ('cost_apply_cd', '단가적용처', ''),
                    ('stock_apply_cd', '재고적용처', '')))
        push_sims_result_to_chat(payload, action)
        _trace(
            "result",
            trace_action=action,
            trace_params=params,
            result_status=str(payload["meta"].get("result_status") or ""),
            rows=int(len(candidate_df)),
            source_stage="entity_resolution",
        )
        _trace(
            "finish",
            trace_action=action,
            trace_params=params,
            result_status=str(payload["meta"].get("result_status") or ""),
        )
        logger.info(
            "[nlq.router] io unlabeled entity action=%r status=%s candidate_count=%s service_call_skipped=True",
            action,
            entity_status,
            len(candidates),
        )
        return True
    resolved_kind = ""
    if entity_status == "resolved":
        resolved_kind = str(entity_resolution.get("resolved_kind") or "").strip()
        logger.info(
            "[nlq.router] io unlabeled entity resolved action=%r resolved_kind=%s",
            action,
            str(entity_resolution.get("resolved_kind") or ""),
        )

    if action == "현재고 조회":
        params = _apply_current_stock_defaults(params, session_state=session_state)
        parsed["params"] = params

    # 제품수불은 단일 제품이 필수다. 빈 조건은 서비스/DB 호출 전에 안내만 남긴다.
    if action == "제품수불현황 조회" and not (
        str(params.get("physic_cd") or "").strip()
        or str(params.get("physic_nm") or "").strip()
    ):
        message = "제품수불현황은 제품 1개를 먼저 지정해 주세요. 예: 제품수불현황 제품명 우루사 조회"
        payload = {
            "final": True,
            "type": "text",
            "title": action,
            "action": action,
            "params": params,
            "data": message,
            "message": message,
            "meta": {
                "nlq": True,
                "nlq_query": txt,
                "nlq_trace_request_id": trace_request_id,
                "input_required": True,
                "result_status": "input_required",
                "notice_codes": ["input_required"],
                "row_count": 0,
                "row_count_total": 0,
                "tableless_result": True,
                "service_call_skipped": True,
                "_force_push": True,
                "_nlq_nonce": str(uuid.uuid4()),
            },
        }
        payload = _ensure_io_summary_meta(payload, action, params)
        push_sims_result_to_chat(payload, action)
        session_state["__sims_last_nlq_action"] = action
        session_state["__sims_last_nlq_params"] = params
        logger.info("[nlq.router] product flow input required; service_call_skipped=True")
        _trace("result", trace_action=action, trace_params=params, result_status="input_required", rows=0, source_stage="input_required")
        _trace("finish", trace_action=action, trace_params=params, result_status="input_required")
        return True

    condition_sources: Dict[str, str] = {}
    explicit_source_keys = {
        "physic_nm": "product_name",
        "maker_nm": "manufacturer_name",
        "product_ven_nm": "manufacturer_name",
        "order_nm": "ordering_vendor_name",
        "sales_man_nm": "sales_person_name",
        "region_nm": "region_name",
        "stock_nm": "stock_location_name",
    }
    explicit_source_keys["ven_nm"] = (
        "purchase_vendor_name" if action == "제품재고현황 조회" else "transaction_vendor_name"
    )
    if resolved_kind != "unlabeled_like":
        for param_key, condition_key in explicit_source_keys.items():
            if param_key in parsed_condition_keys and params.get(param_key) not in (None, "", []):
                condition_sources.setdefault(condition_key, "explicit")
    if "stock_nm" in parsed_condition_keys and any(
        key in params for key in ("stock_cd", "stock_cds", "stock_cd_list")
    ):
        condition_sources.setdefault("stock_codes", "explicit")
    if action in {"제품재고현황 조회", "현재고 조회"} and params.get("frequency_grade") not in (None, ""):
        condition_sources.setdefault("frequency_grade", "explicit")
    if action in {"제품재고현황 조회", "현재고 조회"}:
        for grade_key in ("profit_grade", "contribution_grade"):
            if params.get(grade_key) not in (None, ""):
                condition_sources.setdefault(grade_key, "explicit")
    if resolved_kind == "unlabeled_like" and str(params.get("nlq_unlabeled_name") or "").strip():
        condition_sources.setdefault("unlabeled_name", "explicit")

    params, period_policy = _apply_io_period_policy(
        params,
        action,
        condition_sources=condition_sources,
    )
    if action == "입고예정조회":
        # Keep the generic IO date default distinct from a period explicitly
        # supplied by the user; the service owns the Calendar date set.
        params["_expected_inbound_auto_period"] = bool(period_policy.get("auto_applied"))
    if action == "제품재고현황 조회":
        params = _apply_product_inventory_defaults(
            params,
            text=txt_for_io,
            session_state=session_state,
            source_out=condition_sources,
        )
        if not str(params.get("source_path") or "").strip():
            params["source_path"] = "date_exact" if bool(period_policy.get("explicit_period_present")) else "monthly"
    period_source = "explicit" if bool(period_policy.get("explicit_period_present")) else "action_default"
    for key in ("date_from", "date_to", "month_from", "month_to"):
        if params.get(key) not in (None, ""):
            condition_sources.setdefault(key, period_source)
    if action == "발주 계산":
        # Keep the original question only for the local comparison artifact.
        params["_original_question"] = txt
    parsed["params"] = params

    _log_nlq_period_policy(logger, action, period_policy, params)

    logger.info("[nlq.router] io parsed action=%r params=%r", action, params)

    try:
        from app.ui.chat_middleware import push_sims_result_to_chat
    except Exception:
        logger.exception("[nlq.router] failed to import chat_middleware")
        return False

    def _call_any(fn, params):
        from inspect import signature

        try:
            sig = signature(fn)
        except (TypeError, ValueError):
            return fn(params=params)
        for args, kwargs in (((), {"params": params}), ((params,), {}), ((), params), ((), {})):
            try:
                sig.bind(*args, **kwargs)
            except TypeError:
                continue
            return fn(*args, **kwargs)
        raise TypeError("등록된 조회 서비스의 인자 계약이 일치하지 않습니다.")

    def _wrap_df_payload(df: pd.DataFrame, action: str, params: Dict[str, Any]) -> Dict[str, Any]:
        if df is None:
            df = pd.DataFrame()
        if not isinstance(df, pd.DataFrame):
            try:
                df = pd.DataFrame(df)
            except Exception:
                df = pd.DataFrame()

        return {
            "final": True,
            "type": "table",
            "title": action,
            "action": action,
            "params": params,
            "df": df,
            "df_display": df,
            "columns": list(df.columns),
            "records": df.to_dict(orient="records"),
            "meta": {
                "row_count": int(len(df)),
                "row_count_total": int(len(df)),
            },
        }
# io_nlq 서비스 함수는 dict 또는 str을 반환할 수 있다.
# dict인 경우 실제 표시할 DataFrame이 여러 형태로 들어올 수 있으므로 보정한다.  
# - df_display / df / table / records / data 필드 중에서 DataFrame으로 해석 가능한 것을 찾아서 df/df_display로 보정
# - DataFrame이 없으면 text payload로 보정
    def _normalize_payload(payload, action: str, params: Dict[str, Any]) -> Dict[str, Any]:
        if isinstance(payload, pd.DataFrame):
            return _wrap_df_payload(payload, action, params)

        if not isinstance(payload, dict):
            message = _io_payload_user_message(payload, fallback=f"{action} 조회 결과를 확인해 주세요.")
            return {
                "final": True,
                "type": "text",
                "title": action,
                "action": action,
                "params": params,
                "data": message,
                "message": message,
            }

        payload.setdefault("title", action)
        payload.setdefault("action", action)
        payload.setdefault("params", params)

        full_df, display_df = _io_payload_table_frames(payload)

        table_df = full_df if isinstance(full_df, pd.DataFrame) else display_df
        if isinstance(table_df, pd.DataFrame) and not table_df.empty:
            if not isinstance(full_df, pd.DataFrame):
                full_df = table_df
            if not isinstance(display_df, pd.DataFrame):
                display_df = table_df
            payload["type"] = "table"
            payload["df"] = full_df
            payload["df_display"] = display_df
            payload["records"] = display_df.to_dict(orient="records")
            payload["columns"] = list(display_df.columns)

            meta = dict(payload.get("meta") or {})
            meta.setdefault("row_count", int(len(display_df)))
            meta.setdefault("row_count_total", int(len(full_df)))
            meta.setdefault("result_status", "success")
            payload["meta"] = meta

            return payload

        # 여기까지 왔다는 것은 실제 표시할 DataFrame이 없다는 뜻.
        # 0건 조회 또는 서비스가 메시지만 반환한 경우이므로 text payload로 보정한다.
        meta = dict(payload.get("meta") or {})

        query_summary = str(
            meta.get("query_summary")
            or meta.get("condition")
            or _build_io_query_summary(action, params)
            or "전체"
        ).strip()

        msg = _io_payload_user_message(
            payload,
            fallback=f"해당 조회조건의 자료가 없습니다.\n\n조회조건: {query_summary}",
        )

        payload["type"] = "text"
        payload["data"] = msg
        payload["message"] = msg
        payload.pop("df", None)
        payload.pop("df_display", None)

        meta.setdefault("row_count", 0)
        meta.setdefault("row_count_total", 0)
        meta.setdefault("query_summary", query_summary)
        meta.setdefault("condition", query_summary)
        meta.setdefault("summary_md", msg)
        meta.setdefault("result_status", "no_data")
        payload["meta"] = meta

        return payload

    service_specs = {        
        "입고명세 조회": (
            "app.services.rddbc110_service",
            ["get_rddbc110_result", "get_result"],
        ),
        "출고명세 조회": (
            "app.services.rddbc120_service",
            ["get_rddbc120_result", "get_result"],
        ),
        "거래명세서 공통 조회": (
            "app.services.rddbc130_service",
            ["get_rddbc130_result", "get_result"],
        ),
        "세금계산서 공통 조회": (
            "app.services.rddbc140_service",
            ["get_rddbc140_result", "get_result"],
        ),
        "실재고월집계 조회": (
            "app.services.rddbc210_service",
            ["get_rddbc210_result", "get_result"],
        ),
        "장부재고월집계 조회": (
            "app.services.rddbc220_service",
            ["get_rddbc220_result", "get_result"],
        ),
        "입고↔거래명세서 검증": (
            "app.services.rddbc110_service",
            ["get_rddbc110_trans_check_result", "get_rddbc110_result"],
        ),
        "입고↔세금계산서 검증": (
            "app.services.rddbc110_service",
            ["get_rddbc110_tax_check_result", "get_rddbc110_result"],
        ),
        "출고↔거래명세서 검증": (
            "app.services.rddbc120_service",
            ["get_rddbc120_trans_check_result", "get_rddbc120_result"],
        ),
        "출고↔세금계산서 검증": (
            "app.services.rddbc120_service",
            ["get_rddbc120_tax_check_result", "get_rddbc120_result"],
        ),
        "제품수불현황 조회": (
            "app.services.product_flow_service",
            ["get_product_flow_result"],
        ),
        "제품재고현황 조회": (
            "app.services.product_inventory_service",
            ["get_product_inventory_result"],
        ),
        "현재고 조회": (
            "app.services.product_inventory_service",
            ["get_product_inventory_result"],
        ),
        "제품정보 조회": (
            "app.services.snapshot_product_information_service",
            ["get_snapshot_product_information_result"],
        ),
    }

    from app.sims.meta.erp_table_feature_registry import iter_action_specs

    for _feature, _action_spec in iter_action_specs(nlq_only=True):
        _module_name, _function_name = _action_spec.service_function.rsplit(".", 1)
        service_specs[_action_spec.action] = (_module_name, [_function_name])

    payload = None
    detail_perf_started = time.perf_counter() if action == "출고명세 조회" else 0.0

    spec = service_specs.get(action)
    if spec:
        module_name, preferred_names = spec
        try:
            mod = importlib.import_module(module_name)
            fn = None

            for name in preferred_names:
                cand = getattr(mod, name, None)
                if callable(cand):
                    fn = cand
                    break

            # 검증 action은 일반 get_result로 fallback하면 안 된다.
            # 예: 입고↔거래명세서 검증이 get_rddbc110_result로 떨어지면
            # 최종 action이 입고명세 조회로 바뀌는 문제가 생긴다.
            allow_generic_result_fallback = "검증" not in action

            if fn is None and allow_generic_result_fallback:
                for name in dir(mod):
                    if name.endswith("_result"):
                        cand = getattr(mod, name, None)
                        if callable(cand):
                            fn = cand
                            break

            if fn is not None:
                _trace("query", trace_action=action, trace_params=params, source_stage="display")
                payload = _call_any(fn, params)
                payload = _normalize_payload(payload, action, params)

                if action == "출고명세 조회":
                    condition_types = [
                        key for key in (
                            "ven_cd", "ven_nm", "product_ven_cd", "maker_nm",
                            "physic_cd", "physic_nm", "stock_cd_list",
                        )
                        if params.get(key)
                    ]
                    logger.info(
                        "[io.detail.perf] action=%s stage=router_display_result mode=display "
                        "condition_type_count=%s result_rows=%s source_call_count=%s elapsed_ms=%s",
                        action,
                        len(condition_types),
                        int((payload.get("meta") or {}).get("row_count") or 0),
                        int((payload.get("meta") or {}).get("source_call_count") or 0),
                        int((time.perf_counter() - detail_perf_started) * 1000),
                    )

                # 최종 action/title은 NLQ parser가 결정한 action을 우선한다.
                payload["title"] = action
                payload["action"] = action

                # 서비스가 date_from/date_to/stock_mode/date_basis/flow_scope 등을
                # 보정해서 payload["params"]에 넣어준 경우가 있다.
                # 기존 params로 덮어쓰면 NLQ 결과 조회조건에서 기간이 빠진다.
                service_params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
                if service_params:
                    params = {**params, **service_params}

                payload["params"] = params

        except Exception as exc:
            _trace(
                "error", trace_action=action, trace_params=params, error=exc,
                source_stage="display",
                source_call_count=int(getattr(exc, "source_call_count", 0) or 0),
            )
            logger.exception("[nlq.router] io service failed action=%r module=%r", action, module_name)
            payload = {
                "final": True,
                "type": "text",
                "title": action,
                "action": action,
                "params": dict(params),
                "data": f"{action}를 완료하지 못했습니다. 잠시 후 다시 시도해 주세요.",
                "message": f"{action}를 완료하지 못했습니다. 잠시 후 다시 시도해 주세요.",
                "meta": {
                    "result_status": "query_error",
                    "execution_status": "query_error",
                    "row_count": 0,
                    "row_count_total": 0,
                    "source_call_count": int(getattr(exc, "source_call_count", 0) or 0),
                    "source_call_attempt_count": 1,
                    "tableless_result": True,
                    "notice_codes": ["query_error"],
                },
            }

    if payload is None:
        if action == "현재고 조회":
            payload = {
                "final": True,
                "type": "text",
                "title": action,
                "action": action,
                "params": dict(params),
                "data": "현재고 조회를 완료하지 못했습니다. 조회 조건을 확인한 뒤 다시 시도해 주세요.",
                "message": "현재고 조회를 완료하지 못했습니다. 조회 조건을 확인한 뒤 다시 시도해 주세요.",
                "meta": {
                    "result_status": "routing_error",
                    "row_count": 0,
                    "row_count_total": 0,
                    "source_call_count": 0,
                    "tableless_result": True,
                    "notice_codes": ["routing_error"],
                },
            }

    if payload is None:
        handler = None
        try:
            from app.sims.meta.erp_table_feature_registry import (
                get_action_spec,
                resolve_dotted_callable,
            )

            registered_action = get_action_spec(action)
            if registered_action:
                handler = resolve_dotted_callable(registered_action[1].view_function)
        except Exception:
            logger.exception("[nlq.router] failed to resolve registered io view fallback action=%r", action)
            return False

        if handler is None:
            try:
                from app.sims.views import rddbc_io_views
            except Exception:
                logger.exception("[nlq.router] failed to import io views")
                return False

            from app.sims.nlq.action_inventory import IO_VIEW_FALLBACK_TARGETS

            fallback_name = IO_VIEW_FALLBACK_TARGETS.get(action, "")
            handler = getattr(rddbc_io_views, fallback_name, None) if fallback_name else None
        if not callable(handler):
            logger.warning("[nlq.router] io action mapped but no handler: %r", action)
            return False

        try:
            payload = _call_any(handler, params)
            payload = _normalize_payload(payload, action, params)
        except Exception:
            logger.exception("[nlq.router] io view fallback failed action=%r params=%r", action, params)
            return False

    payload = _ensure_io_summary_meta(
        payload,
        action,
        params,
        period_policy,
        condition_sources,
    )

    meta = dict(payload.get("meta") or {})
    meta.update(
        {
            "nlq": True,
            "route": "io",
            "nlq_query": txt,
            "_force_push": True,
            "_nlq_nonce": str(uuid.uuid4()),
            "period_policy": period_policy,
            "nlq_trace_request_id": trace_request_id,
            "parsed_action": action,
            "canonical_action": str(meta.get("canonical_action") or action),
            "search_mode": "unlabeled_or" if str(params.get("nlq_unlabeled_name") or "").strip() else "",
            "search_fields": _io_nlq_log_search_fields(action, params),
            "condition_sources": condition_sources,
        }
    )
    _record_io_display_source_query_meta(meta, action)
    payload["meta"] = meta
    
    delivery_started = time.perf_counter()
    try:
        delivered_meta = push_sims_result_to_chat(payload, action)
    except Exception as exc:
        _trace("error", trace_action=action, trace_params=params, error=exc, source_stage="delivery")
        logger.exception("[nlq.router] push_sims_result_to_chat failed action=%r", action)
        return False

    if isinstance(delivered_meta, dict):
        meta = dict(delivered_meta)
        payload["meta"] = meta

    _trace(
        "result",
        trace_action=action,
        trace_params=params,
        result_status=str(meta.get("result_status") or "success"),
        rows=int(meta.get("row_count") or 0),
        source_stage="display_and_full_source",
        source_call_count=int(meta.get("source_call_count") or 0),
    )

    if action == "출고명세 조회":
        result_meta = dict(payload.get("meta") or {})
        logger.info(
            "[io.detail.perf] action=%s stage=delivery_with_context mode=display "
            "result_rows=%s source_call_count=%s delivery_elapsed_ms=%s total_elapsed_ms=%s",
            action,
            int(result_meta.get("row_count") or 0),
            int(result_meta.get("source_call_count") or 0),
            int((time.perf_counter() - delivery_started) * 1000),
            int((time.perf_counter() - detail_perf_started) * 1000) if detail_perf_started else 0,
        )

    session_state["__sims_last_nlq_action"] = action
    session_state["__sims_last_nlq_params"] = params

    pending_rows = meta.get("pending_product_candidates")
    pending_action = str(meta.get("pending_product_action") or action).strip()
    pending_params = dict(meta.get("pending_product_params") or params)

    if isinstance(pending_rows, list) and pending_rows:
        logger.info(
            "[nlq.router] pending product candidates action=%r rows=%s meta_keys=%s",
            pending_action,
            len(pending_rows),
            sorted(list(meta.keys())),
        )
        session_state["__io_pending_product_pick"] = {
            "action": pending_action,
            "params": pending_params,
            "candidates": pending_rows,
        }
    else:
        if session_state.pop("__io_keep_pending_product_pick_after_result", False):
            logger.debug("[nlq.router] keep pending product pick after resolved product flow result")
        else:
            session_state.pop("__io_pending_product_pick", None)        

    session_state["__scroll_to_msg"] = (
        session_state.get("__sims_last_msg_id") or session_state.get("__scroll_to_msg")
    )

    logger.info("[nlq.router] io handled action=%r params=%r", action, params)
    _trace(
        "finish",
        trace_action=action,
        trace_params=params,
        result_status=str(meta.get("result_status") or "success"),
        rows=int(meta.get("row_count") or 0),
        source_stage="delivery",
        source_call_count=int(meta.get("source_call_count") or 0),
    )
    return True

def _clean_road_token(value: str) -> str:
    s = str(value or "").strip()
    s = re.sub(r"\s+", "", s)
    s = re.sub(r"(조회|검색|찾아줘|찾아봐|찾아|보여줘|알려줘|해줘)$", "", s).strip()
    s = re.sub(r"(이|가|을|를|은|는|의|도|만)$", "", s).strip()
    return s


def _extract_road_label_token(txt: str, label_patterns: str) -> str | None:
    # 예: 시도명 서울 조회 / 도로명 테헤란로 조회 / 도로명주소 강남대로 조회
    m = re.search(
        rf"{label_patterns}\s*(?:에|이|가|은|는)?\s*([^\s,?.!]+)",
        txt,
    )
    if m:
        v = _clean_road_token(m.group(1) or "")
        return v or None
    return None


def _extract_loose_road_keyword(txt: str) -> str | None:
    """
    예:
      - 강남구 도로명주소 조회 -> 강남구
      - 테헤란로 도로명 조회 -> 테헤란로
      - 없는주소가나다빵 도로명주소 조회 -> 없는주소가나다빵
    """
    t = str(txt or "").strip()
    if not t:
        return None

    # 뒤쪽 실행어 제거
    t = re.sub(
        r"\s*(?:조회|검색|찾아줘|찾아봐|찾아|보여줘|알려줘|해줘)\s*$",
        "",
        t,
    ).strip()

    # 뒤쪽 도로명주소/도로명/주소 앵커만 제거
    # 단어 중간의 '주소'는 제거하지 않는다.
    t = re.sub(
        r"\s*(?:도로명주소|도로명|주소)\s*$",
        "",
        t,
    ).strip()

    t = re.sub(r"\s+", " ", t).strip()
    if not t:
        return None

    stop = {"전체", "전부", "모두", "목록"}
    parts = [_clean_road_token(x) for x in t.split()]
    parts = [x for x in parts if x and x not in stop]

    if not parts:
        return None

    return parts[0]


def _build_road_query_summary(params: Dict[str, Any]) -> str:
    parts = []

    road_cd = str(params.get("road_cd") or "").strip()
    dong_seq = str(params.get("dong_seq") or "").strip()
    sido_nm = str(params.get("sido_nm") or "").strip()
    gugun_nm = str(params.get("gugun_nm") or "").strip()
    dong_nm = str(params.get("dong_nm") or "").strip()
    road_nm = str(params.get("road_nm") or "").strip()
    road_addr_kw = str(params.get("road_addr_kw") or "").strip()
    keyword = str(params.get("keyword") or "").strip()

    if road_cd:
        parts.append(f"도로명코드 {road_cd}")
    if dong_seq:
        parts.append(f"도로명코드상세번호 {dong_seq}")
    if sido_nm:
        parts.append(f"시도명 {sido_nm}")
    if gugun_nm:
        parts.append(f"시구군명 {gugun_nm}")
    if dong_nm:
        parts.append(f"법정읍면동명 {dong_nm}")
    if road_nm:
        parts.append(f"도로명 {road_nm}")
    if road_addr_kw:
        parts.append(f"도로명주소 {road_addr_kw}")
    elif keyword:
        parts.append(f"통합검색 {keyword}")

    return " / ".join(parts)


def _road_summary_line(query_summary: str) -> str:
    qs = str(query_summary or "").strip()
    return f"조회조건: {qs}" if qs else "조회조건: 전체"


def _try_handle_road_address_nlq(
    txt: str,
    *,
    room: Dict[str, Any],
    session_state: Dict[str, Any],
    make_ts: Callable[[], str],
    next_seq: Callable[[], int],
    logger,
) -> bool:
    """
    Rddbc021 도로명주소 단독 NLQ.
    거래처가 포함된 문장은 nlq_vendors 쪽에서 처리한다.

    지원 조건:
    - 시도명
    - 시구군명
    - 법정읍면동명 / 법정동명
    - 도로명
    - 도로명주소 통합검색

    건물명/우편번호는 현재 도로명주소 화면 레이아웃에 없으므로 처리하지 않는다.
    """
    t = (txt or "").strip()
    if not t:
        return False

    road_signals = (
        "도로명주소",
        "도로명",
        "시도명",
        "시구군명",
        "법정읍면동명",
        "법정동명",
    )
    if not any(k in t for k in road_signals):
        return False

    # 거래처 주소 조건은 거래처 NLQ가 처리한다.
    if "거래처" in t:
        return False

    try:
        from app.services import rddbc021_service as R21
        from app.sims.views.road_address import _prepare_road_address_display
        from app.ui.chat_middleware import push_sims_result_to_chat
    except Exception:
        logger.exception("[nlq.router] failed to import road address handler")
        return False

    sido_nm = _extract_road_label_token(t, r"(?:시도명|시도)")
    gugun_nm = _extract_road_label_token(t, r"(?:시구군명|시군구명|시구군|시군구|구군)")
    dong_nm = _extract_road_label_token(t, r"(?:법정읍면동명|법정동명|읍면동명|동명)")
    road_addr_kw = _extract_road_label_token(t, r"(?:도로명주소)")
    road_nm = _extract_road_label_token(t, r"(?:도로명)(?!주소)")

    keyword = ""
    if not any([sido_nm, gugun_nm, dong_nm, road_nm, road_addr_kw]):
        keyword = _extract_loose_road_keyword(t) or ""

    params = {
        "sido_nm": sido_nm or "",
        "gugun_nm": gugun_nm or "",
        "dong_nm": dong_nm or "",
        "road_nm": road_nm or "",
        "road_addr_kw": road_addr_kw or "",
        "keyword": keyword or "",
    }

    query_summary = _build_road_query_summary(params)
    summary_line = _road_summary_line(query_summary)

    try:
        df_raw = R21.search_road_address(
            sido_nm=params["sido_nm"],
            gugun_nm=params["gugun_nm"],
            dong_nm=params["dong_nm"],
            road_nm=params["road_nm"],
            keyword=params["road_addr_kw"] or params["keyword"],
            top=5000,
        )

        df_view = _prepare_road_address_display(df_raw)

        # 0건 처리
        if df_view is None or df_view.empty:
            display_message = f"해당 조회조건의 자료가 없습니다.\n\n{summary_line}"

            payload = {
                "final": True,
                "type": "text",
                "title": "도로명주소 조회",
                "action": "도로명주소 조회",
                "params": params,
                "data": display_message,
                "message": display_message,
                "meta": {
                    "nlq": True,
                    "master_nlq": True,
                    "domain": "road_address",
                    "source": "도로명주소마스터(Rddbc021)",
                    "nlq_query": txt,
                    "_force_push": True,
                    "_nlq_nonce": str(uuid.uuid4()),
                    "row_count": 0,
                    "row_count_total": 0,
                    "display_row_count": 0,
                    "show_n": 0,
                    "condition": query_summary or "전체",
                    "query_summary": query_summary,
                    "summary_md": summary_line,
                    "note": "조회결과: **0건**",
                    "analysis_type": "road_address_master",
                    "summary_basis": "전체 조회결과 기준",
                    "ts": dt.datetime.now().isoformat(timespec="seconds"),
                },
            }

            push_sims_result_to_chat(payload, "도로명주소 조회")
            session_state["__scroll_to_msg"] = (
                session_state.get("__sims_last_msg_id") or session_state.get("__scroll_to_msg")
            )
            logger.info("[nlq.router] road address handled no rows params=%r", params)
            return True

        # 정상 table 처리
        total = int(len(df_view))
        show_n = min(total, 500)
        df_show = df_view.head(show_n).copy()

        if show_n >= total:
            note = f"조회결과: **{total:,}건** (전부 표시)"
        else:
            note = f"조회결과: **{total:,}건** (표시는 상위 {show_n:,}건)"

        payload = {
            "final": True,
            "type": "table",
            "title": "도로명주소 조회",
            "action": "도로명주소 조회",
            "params": params,
            "df": df_view,
            "df_display": df_show,
            "columns": list(df_show.columns),
            "records": df_show.to_dict(orient="records"),
            "message": f"도로명주소 조회 {total:,}건",
            "meta": {
                "nlq": True,
                "master_nlq": True,
                "domain": "road_address",
                "source": "도로명주소마스터(Rddbc021)",
                "nlq_query": txt,
                "_force_push": True,
                "_nlq_nonce": str(uuid.uuid4()),
                "row_count": total,
                "row_count_total": total,
                "display_row_count": show_n,
                "show_n": show_n,
                "condition": query_summary or "전체",
                "query_summary": query_summary,
                "summary_md": f"{summary_line}\n\n{note}",
                "note": note,
                "analysis_type": "road_address_master",
                "llm_summary_kind": "road_address_master_summary",
                "analysis_row_count": total,
                "row_count_total_for_analysis": total,
                "summary_basis": "전체 조회결과 기준",
                "table_profile": "road_address",
                "hide_meta_expander": True,
                "field_notes": (
                    "도로명주소 마스터 분석은 전체 조회결과 기준으로 답합니다. "
                    "화면 표시는 일부 행으로 제한될 수 있습니다."
                ),
                "ts": dt.datetime.now().isoformat(timespec="seconds"),
            },
        }

        push_sims_result_to_chat(payload, "도로명주소 조회")
        session_state["__scroll_to_msg"] = (
            session_state.get("__sims_last_msg_id") or session_state.get("__scroll_to_msg")
        )
        logger.info("[nlq.router] road address handled params=%r rows=%s", params, total)
        return True

    except Exception:
        logger.exception("[nlq.router] road address nlq failed params=%r", params)
        return False    

def try_handle_nlq(
    user_text: str,
    room: Dict[str, Any],
    session_state: Dict[str, Any],
    make_ts: Callable[[], str],
    next_seq: Callable[[], int],
    logger,
) -> bool:
    """
    자연어 입력을 가로채어(가능하면) DB 조회 표로 반환한다.
    - 성공하면: room.messages에 assistant 메시지(표/텍스트)를 추가하고 True
    - 실패/미해당이면: False (기존 LLM 흐름 진행)
    """
    original = (user_text or "").strip()
    # A leading invocation word is not an entity value. Keep the caller's
    # original text in chat history; only the executable NLQ text is normalized.
    raw = re.sub(r"(?i)^sims\s+", "", original).strip()
    if raw != original:
        logger.info("[nlq.router] invocation_prefix_removed original_chars=%s", len(original))
    if not raw:
        return False
    from app.ui.knowledge_chat_adapter import parse_incomplete_sims_help_request
    help_intent = parse_incomplete_sims_help_request(
        original if _resolve_dashboard_nlq_action(original) else raw
    )
    if help_intent and help_intent.reason in {
        "action_confirmation", "condition_confirmation", "single_action_required",
        "document_type_confirmation",
        "dashboard_action_order",
        "dashboard_condition_confirmation",
        "unregistered_grouped_sales_status",
        "unregistered_grouped_sales_budget",
        "unregistered_io_status",
    }:
        logger.info("[nlq.router] condition or action confirmation required; erp_call_count=0")
        return False
    from app.services.erp_table_nlq import is_order_calculation_request
    if is_order_calculation_request(raw):
        logger.info("[nlq.router] explicit order calculation intent")
    if looks_like_pasted_formatted_content(raw):
        logger.info("[nlq.router] pasted formatted content; defer to normal answer route")
        return False
    # Policy/criterion questions must remain on the explanatory route. They
    # are not a request to execute an inventory-shortage analytics action.
    if _is_stock_shortage_explanation_request(raw):
        return False
    if _is_general_explanation_request(raw):
        logger.info("[nlq.router] general explanation question; defer to normal answer route")
        return False

    # A shared push boundary completes this record.  Starting here captures
    # routing, service work, and result preparation rather than render time.
    _begin_sims_nlq_response_timing(session_state)


#  NLQ 라우팅 우선순위:
# 1) 코드마스터 화면에서 코드마스터 NLQ
# 2) 분석/KPI NLQ
# 3) 입출고/명세서/재고 NLQ (명시적 입출고/명세서/재고 NLQ는 거래처 마스터 NLQ보다 우선)
# 4) 거래처 마스터 NLQ
#   - 거래처 마스터 NLQ는 '재고' 단어가 있어도 입출고/재고 NLQ보다 우선한다.
# 5) 그 외 화면에서 코드마스터 NLQ
#   - 코드마스터 NLQ는 '업무코드' 단어가 없어도 코드마스터 화면에서는 우선 태운다.
#   - 예: "그룹코드 거래처 조회"는 코드마스터 NLQ로 해석한다. "업무코드 거래처 조회"도 코드마스터 NLQ로 해석한다.
#   - 단, 코드마스터 화면이더라도 '업무코드' 단어가 없는 문장이 코드마스터 NLQ로 보이지 않는다면
#    분석/KPI NLQ로 먼저 태운다. 예: "품목별 재고부족현황" 같은 문장은 "재고" 신호 때문에 입출고 계열과 혼동될 수 있다.
# 6) 그 외 화면에서 코드마스터 NLQ
#   - 코드마스터 NLQ는 '업무코드' 단어가 없어도 코드마스터 화면에서는 우선 태운다.
#   - 예: "그룹코드 거래처 조회"는 코드마스터 NLQ로 해석한다. "업무코드 거래처 조회"도 코드마스터 NLQ로 해석한다.
#  - 단, 코드마스터 화면이더라도 '업무코드' 단어가 없는 문장이 코드마스터 NLQ로 보이지 않는다면
#   분석/KPI NLQ로 먼저 태운다. 예: "품목별 재고부족현황" 같은 문장은 "재고" 신호 때문에 입출고 계열과 혼동될 수 있다.
#   - 단, 코드마스터 화면이더라도 '업무코드' 단어가 없는 문장이 코드마스터 NLQ로 보이지 않는다면
#   분석/KPI NLQ로 먼저 태운다. 예: "품목별 재고부족현황" 같은 문장은 "재고" 신호 때문에 입출고 계열과 혼동될 수 있다.
#  - 단, 코드마스터 화면이더라도 '업무코드' 단어가 없는 문장이 코드마스터 NLQ로 보이지 않는다면
#  분석/KPI NLQ로 먼저 태운다. 예: "품목별 재고부족현황" 같은 문장은 "재고" 신호 때문에 입출고 계열과 혼동될 수 있다.
# - 단, 코드마스터 화면이더라도 '업무코드' 단어가 없는 문장이 코드마스터 NLQ로 보이지 않는다면

    # 1) 키보드 보정
    txt = keyboard_fix(raw)

    registered = _registered_detail_request(txt, session_state, room)
    if registered:
        return _run_registered_detail(registered, room, session_state)

    session_state.pop("__sims_registered_pick", None)
    txt_io = _normalize_io_action_spacing(txt)
    if txt_io != txt:
        logger.debug("[nlq.router] io-action-spacing-fix: %r -> %r", txt, txt_io)

    if txt != raw:
        logger.debug("[nlq.router] keyboard-fix: %r -> %r", raw, txt)

    # 후보 선택 취소: 명시적으로 취소하면 안내 메시지를 표준 SIMS push 경로로 띄운다.
    if _is_pending_pick_cancel_text(txt):
        had_pending_pick = _has_pending_product_pick(session_state)

        _clear_pending_product_pick(session_state)

        try:
            from app.ui.chat_middleware import clear_product_candidate_tables_from_chat
            clear_product_candidate_tables_from_chat()
        except Exception:
            logger.exception("[nlq.router] clear product candidate tables failed")

        msg = "제품 후보 선택을 취소했습니다."

        try:
            from app.ui.chat_middleware import push_sims_result_to_chat

            payload = {
                "final": True,
                "type": "text",
                "title": "제품 후보 선택 취소",
                "action": "제품 후보 선택 취소",
                "data": msg,
                "message": msg,
                "content": msg,
                "meta": {
                    "nlq": True,
                    "nlq_query": txt,
                    "_force_push": True,
                    "_nlq_nonce": str(uuid.uuid4()),
                    "row_count": 0,
                    "row_count_total": 0,
                    "condition": "제품 후보 선택 취소",
                    "query_summary": "제품 후보 선택 취소",
                    "summary_md": msg,
                    "had_pending_product_pick": had_pending_pick,
                },
            }

            push_sims_result_to_chat(payload, payload["action"])

            session_state["__scroll_to_msg"] = (
                session_state.get("__sims_last_msg_id")
                or session_state.get("__scroll_to_msg")
            )

        except Exception:
            logger.exception("[nlq.router] pending product pick cancel push failed")

            msg_id = str(uuid.uuid4())
            room.setdefault("messages", []).append(
                {
                    "id": msg_id,
                    "role": "assistant",
                    "content": msg,
                    "time": make_ts(),
                    "seq": next_seq(),
                }
            )
            session_state["__scroll_to_msg"] = msg_id

        logger.info(
            "[nlq.router] pending product pick cancel handled had_pending=%s",
            had_pending_pick,
        )

        return True
    
    # 후보표가 열려 있는데 번호 선택이 아닌 다른 정상 NLQ가 들어오면
    # 기존 후보 선택 상태를 조용히 닫는다.
    pending_choice_idx = _extract_pending_product_choice_index(txt)
    if _has_pending_product_pick(session_state) and pending_choice_idx is None:
        _clear_pending_product_pick(session_state)
        logger.debug("[nlq.router] cleared pending product pick by new NLQ text=%r", txt)


    current_selected = session_state.get("__sims_selected") or {}
    current_category = str(current_selected.get("category") or "").strip()

    def _looks_like_codes_short_query(text: str) -> bool:
        t = (text or "").strip()
        if not t:
            return False
        if "업무코드" in t:
            return True
        code_signals = (
            "그룹코드", "그룹코드명", "그룹명",
            "상세코드", "항목코드",
            "코드종류", "코드종류명",
            "코드명", "한글명", "이름",
            "영문명", "영문이름", "약칭",
            "기타", "기타1", "기타2", "기타3",
            "설명", "비고", "메모",
            "수정자", "수정자명", "변경자",
            "수정일자", "수정일", "변경일자", "변경일",
        )
        return any(k in t for k in code_signals)

    # 2) 코드마스터 화면에 있을 때는 '업무코드' 문구가 없어도 codes NLQ를 먼저 태운다.
    #    예:
    #    - 그룹코드 거래처 조회
    #    - 그룹명 거래처 조회
    #    - 코드종류명 거래처 조회
    try:
        if current_category == "코드마스터" and _looks_like_codes_short_query(txt):
            from app.sims.nlq.nlq_codes import try_handle_codes_nlq

            txt_for_codes = txt if "업무코드" in txt else f"업무코드 {txt}"
            if try_handle_codes_nlq(
                txt_for_codes,
                room=room,
                session_state=session_state,
                make_ts=make_ts,
                next_seq=next_seq,
                logger=logger,
            ):
                return True
    except Exception:
        logger.exception("[nlq.router] failed in codes-category-first routing")

    # An explicit business-code anchor owns its label even when the label
    # contains IO vocabulary, for example "업무코드 입출고구분 조회".
    # The code-master handler already rejects product/vendor/user code domains.
    try:
        if _is_explicit_codes_master_intent(txt):
            from app.sims.nlq.nlq_codes import try_handle_codes_nlq

            if try_handle_codes_nlq(
                txt,
                room=room,
                session_state=session_state,
                make_ts=make_ts,
                next_seq=next_seq,
                logger=logger,
            ):
                return True
    except Exception:
        logger.exception("[nlq.router] explicit code-master routing failed")

    # 2-1) Dashboard deterministic NLQ.  It owns its facts and never falls
    # through to Analytics/IO/LLM routing once the canonical phrase matches.
    try:
        if _try_handle_dashboard_nlq(
            original if _resolve_dashboard_nlq_action(original) else txt,
            room=room,
            session_state=session_state,
            logger=logger,
        ):
            return True
    except Exception:
        logger.exception("[nlq.router] dashboard-nlq handler failed")
        return True

    # 2-2) 분석/KPI NLQ
    # 반드시 io_nlq보다 먼저 태운다.
    # 이유:
    # - "품목별 재고부족현황" 같은 문장은 "재고" 신호 때문에 입출고 계열과 혼동될 수 있다.
    # - "요약" 단어는 컨텍스트 meta 질문보다 먼저 분석 요약표로 처리해야 한다.
    try:
        if _try_handle_analytics_nlq(
            txt,
            room=room,
            session_state=session_state,
            make_ts=make_ts,
            next_seq=next_seq,
            logger=logger,
        ):
            return True
    except Exception:
        logger.exception("[nlq.router] analytics-nlq handler failed")

    # 2-1-1) 도로명주소 단독 NLQ
    # "도로명주소 강남대로 조회"는 거래처 주소가 아니라
    # Rddbc021 도로명주소 마스터로 먼저 처리한다.
    try:
        if _try_handle_road_address_nlq(
            txt,
            room=room,
            session_state=session_state,
            make_ts=make_ts,
            next_seq=next_seq,
            logger=logger,
        ):
            return True
    except Exception:
        logger.exception("[nlq.router] road-address-nlq handler failed")

    # 2-1-1-1) 현재 SIMS 결과 후속 분석 질문
    # 예:
    # - 제품별 매출 금액 및 수량을 조회하고, 상위 20개 제품을 보여줘
    # - 거래처별 매출 상위 20개 보여줘
    # - 재고위치별 출고수량 합계 알려줘
    #
    # 이런 문장은 새 출고명세/입고명세 조회가 아니라,
    # 직전 SIMS 결과 컨텍스트를 LLM이 분석해야 한다.
    try:
        if _looks_like_current_sims_followup_analysis(txt):
            logger.info(
                "[nlq.router] current SIMS follow-up analysis → let LLM handle content=%r",
                txt,
            )
            return False
    except Exception:
        logger.exception("[nlq.router] current SIMS follow-up analysis guard failed")

    # 2-1-2) 명시적 입출고/명세서/재고 NLQ
    # 예:
    # - 입고명세 거래처명 동제 조회
    # - 출고명세 영업사원명 김 조회
    # - 거래명세서 공통 거래처명 동제 조회
    # - 입고 거래명세서 불일치 조회
    #
    # 이런 문장은 거래처 마스터 NLQ가 먼저 가로채면 안 된다.
    try:
        from app.services.io_nlq import is_io_validation_explanation_request

        if is_io_validation_explanation_request(txt_io):
            logger.info(
                "[nlq.router] IO validation explanation question; defer to normal answer route"
            )
        elif _is_explicit_io_nlq_phrase(txt_io):
            if _try_handle_io_nlq(
                txt_io,

                room=room,
                session_state=session_state,
                make_ts=make_ts,
                next_seq=next_seq,
                logger=logger,
            ):
                return True
    except Exception:
        logger.exception("[nlq.router] explicit io-nlq handler failed")

    # 2-2) 거래처 마스터 NLQ
    # 거래처 마스터 NLQ는 "재고적용처"처럼 '재고' 단어가 들어가도
    # 입출고/재고 NLQ가 아니라 거래처 마스터 조건으로 우선 해석한다.
    try:
        master_vendor_words = (
            "거래처",
            "거래처명",
            "거래처코드",
            "대표자",
            "대표자명",
            "사업자",
            "사업자번호",
            "사업자등록번호",
            "영업사원",
            "영업사원명",
            "단가적용처",
            "단가적용처명",
            "재고적용처",
            "재고적용처명",
            "전화",
            "전화번호",
            "연락처",
            "휴대폰",
            "핸드폰",
            "팩스",
            "팩스번호",
            "주소",
            "소재지",
        )

        if (
            not _is_explicit_io_nlq_phrase(txt)
            and not _has_vendor_txn_signal(txt)
            and (
                any(w in txt for w in master_vendor_words)
                or _should_try_vendors_before_goods(txt)
            )
        ):
            from app.sims.nlq.nlq_vendors import try_handle_vendors_nlq

            if try_handle_vendors_nlq(
                txt,
                room=room,
                session_state=session_state,
                make_ts=make_ts,
                next_seq=next_seq,
                logger=logger,
            ):
                return True
    except Exception:
        logger.exception("[nlq.router] vendors nlq failed")

    # 3) 입출고/명세서/재고 NLQ 우선 처리
    try:
        from app.services.io_nlq import is_io_validation_explanation_request

        if not is_io_validation_explanation_request(txt):
            if _try_handle_io_nlq(
                txt,
                room=room,
                session_state=session_state,
                make_ts=make_ts,
                next_seq=next_seq,
                logger=logger,
            ):
                return True
    except Exception:
        logger.exception("[nlq.router] io-nlq handler failed")

    # 3-1) 도로명주소 단독 NLQ
    try:
        if _try_handle_road_address_nlq(
            txt,
            room=room,
            session_state=session_state,
            make_ts=make_ts,
            next_seq=next_seq,
            logger=logger,
        ):
            return True
    except Exception:
        logger.exception("[nlq.router] road-address-nlq handler failed")

    # 4) 컨텍스트 meta 질문
    try:
        if _try_answer_ctx_meta_question(
            txt,
            room=room,
            session_state=session_state,
            make_ts=make_ts,
            next_seq=next_seq,
            logger=logger,
        ):
            return True
    except Exception:
        logger.exception("[nlq.router] ctx-meta handler failed")

    # 5) 업무코드 명시 의도면 codes를 users보다 먼저 태운다.
    try:
        if _is_explicit_codes_master_intent(txt):
            from app.sims.nlq.nlq_codes import try_handle_codes_nlq
            if try_handle_codes_nlq(
                txt,
                room=room,
                session_state=session_state,
                make_ts=make_ts,
                next_seq=next_seq,
                logger=logger,
            ):
                return True
    except Exception:
        logger.exception("[nlq.router] failed in codes-first routing")

    # 6) 제품 마스터 의도면 goods를 users보다 먼저 태운다.
    try:
        if _should_try_goods_before_users(txt) and not _is_io_inventory_phrase(txt_io):
            from app.sims.nlq.nlq_goods import try_handle_goods_nlq
            if try_handle_goods_nlq(
                txt,
                room=room,
                session_state=session_state,
                make_ts=make_ts,
                next_seq=next_seq,
                logger=logger,
            ):
                return True
    except Exception:
        logger.exception("[nlq.router] failed in goods-first routing")

    # 7) 거래처 등록/수정 속성 질의는, 거래처 anchor가 분명할 때만
    #    users보다 먼저 vendors로 보낸다.
    #    - 예: 거래처 등록자 관리자 조회
    #    - 예: 등록일자 201508 거래처 조회
    #    - 예: 영업사원명 김 거래처 조회
    #    - 단, 사용자/제품/업무코드 anchor가 있으면 여기서 가로채지 않는다.
    try:
        vendor_anchor_words = (
            "거래처", "거래처명", "거래처코드",
            "거래처목록", "거래처 목록",
            "거래처마스터", "거래처 마스터",
        )
        vendor_master_attr_words = (
            "등록자", "등록자명", "등록일자", "등록일",
            "수정자", "수정자명", "수정일자", "수정일",
            "대표자", "대표자명",
            "영업사원", "영업사원명",
            "사업자번호", "사업자등록번호",
            "주소", "소재지",
            "매입처", "매출처", "제조사", "발주처",
            "단가적용처", "단가적용처명",
            "재고적용처", "재고적용처명",
        )
        user_anchor_words = (
            "사용자", "사용자명", "사용자코드", "사용자ID", "사번",
            "부서", "직책", "영업지역", "재고위치",
        )
        goods_anchor_words = (
            "제품", "상품", "제품코드", "제품명", "상품명",
            "보험코드", "바코드", "제품그룹", "제품분류",
        )
        code_anchor_words = (
            "업무코드", "그룹코드", "상세코드", "항목코드",
            "코드종류", "코드종류명", "코드명",
        )

        has_vendor_anchor = any(k in txt for k in vendor_anchor_words)
        has_vendor_attr = any(k in txt for k in vendor_master_attr_words)
        has_user_anchor = any(k in txt for k in user_anchor_words)
        has_goods_anchor = any(k in txt for k in goods_anchor_words)
        has_code_anchor = any(k in txt for k in code_anchor_words)

        if (
            has_vendor_anchor
            and has_vendor_attr
            and not _has_vendor_txn_signal(txt)
            and not has_user_anchor
            and not has_goods_anchor
            and not has_code_anchor
        ):
            from app.sims.nlq.nlq_vendors import try_handle_vendors_nlq
            if try_handle_vendors_nlq(
                txt,
                room=room,
                session_state=session_state,
                make_ts=make_ts,
                next_seq=next_seq,
                logger=logger,
            ):
                return True
    except Exception:
        logger.exception("[nlq.router] failed in vendors-anchored-first routing")




    # 8) 사용자 NLQ
    try:
        from app.sims.nlq.nlq_users import try_handle_users_nlq
        if try_handle_users_nlq(
            txt,
            room=room,
            session_state=session_state,
            make_ts=make_ts,
            next_seq=next_seq,
            logger=logger,
        ):
            return True
    except Exception:
        logger.exception("[nlq.router] failed to import/handle users handler")

    # 9) 거래처 마스터 의도면 vendors를 goods보다 먼저 태운다.
    try:
        if _should_try_vendors_before_goods(txt):
            from app.sims.nlq.nlq_vendors import try_handle_vendors_nlq
            if try_handle_vendors_nlq(
                txt,
                room=room,
                session_state=session_state,
                make_ts=make_ts,
                next_seq=next_seq,
                logger=logger,
            ):
                return True
    except Exception:
        logger.exception("[nlq.router] failed in vendors-first routing")

    # 10) 제품(상품) NLQ fallback
    try:
        if not _is_io_inventory_phrase(txt):
            from app.sims.nlq.nlq_goods import try_handle_goods_nlq
            if try_handle_goods_nlq(
                txt,
                room=room,
                session_state=session_state,
                make_ts=make_ts,
                next_seq=next_seq,
                logger=logger,
            ):
                return True
    except Exception:
        logger.exception("[nlq.router] failed to import/handle goods handler")
        

    # 11) 업무코드 NLQ
    try:
        from app.sims.nlq.nlq_codes import try_handle_codes_nlq
        if try_handle_codes_nlq(
            txt,
            room=room,
            session_state=session_state,
            make_ts=make_ts,
            next_seq=next_seq,
            logger=logger,
        ):
            return True
    except Exception:
        logger.exception("[nlq.router] failed to import/handle codes handler")

    return False
