# app/ui/chat_middleware.py (unified, safe drop-in)
# VERSION = "chat_middleware/2025-11-16T-fixed"
# -*- coding: utf-8 -*-
#VERSION = "vendors/2025-12-14-001"
#VERSION = "vendors/2026-05-03-001"
#VERSION = "vendors/2026-05-03-002"
from __future__ import annotations
from typing import Any, Dict, Optional, Iterable, Tuple, List
from decimal import Decimal, InvalidOperation
import os
import io, json, hashlib, logging
import math
from html import escape
import uuid
import streamlit as st
import pandas as pd
import re
try:
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
except Exception:
    ILLEGAL_CHARACTERS_RE = re.compile(r"[\x00-\x08\x0B-\x0C\x0E-\x1F]")
    
from app.sims.views.rddbc_io_shared import (
    _prepare_io_display_df,
    _build_io_display_styler,
)

from app.ui.sims_table_display import (
    apply_sims_export_projection,
    build_sims_table_display_config,
    log_sims_display_fields,
    log_sims_table_mode,
    log_sims_table_render,
    normalize_display_df_for_streamlit,
    is_sims_numeric_display_col,
    prepare_result_dates,
    prepare_sims_table_display_df,
    resolve_sims_table_mode,
    resolve_sims_excel_number_format,
    resolve_sims_numeric_display_kind,
)
from app.ui.sims_analysis_profiles import (
    build_query_scope_summary,
    build_sims_analysis_profile,
    sanitize_llm_mapping,
    sanitize_llm_text,
    sanitize_sims_llm_dataframe,
)
from app.services.nlq_case_log_service import append_nlq_case_record
from app.services.structured_response_contract import build_structured_response_envelope
from app.services.structured_tool_routing import build_sims_internal_tool_route_decision
from app.services.structured_presentation_poc import maybe_create_structured_presentation
from app.services.query_result_status import (
    is_guidance_status, is_tableless_result, query_result_status, tableless_user_message, without_result_table,
)

import datetime as dt
import time

log = logging.getLogger("ssai")

_FAST_TABLE_INT_KPI_COLS = {
    "완료월총매출",
    "월평균매출",
    "완료월평균매출",
    "당월 현재매출",
    "당월 예상매출",
    "당월 잔여예상",
    "전월대비매출",
    "총매출공급가액",
    "매출공급가액",
    "매출세액",
    "매출합계",
    "평가월 현재매출",
    "평가월 예상매출",
    "평가월 잔여예상",
    "다음월예상매출",
    "3개월예상매출",
    "6개월예상매출",
    "부족예상금액",
    "완료월수",
    "매출발생월수",
    "매입처수",
    "총집계건수",
}

_FAST_TABLE_DECIMAL_KPI_COLS = {
    "최근3개월평균매출",
    "최근6개월평균매출",
    "평균공급단가",
    "완료월평균출고수량",
    "최근3개월평균출고수량",
    "최근6개월평균출고수량",
    "당월 예상출고수량",
    "당월 잔여예상출고수량",
    "예상월말재고수량",
    "부족예상수량",
}

_FAST_TABLE_PERCENT_KPI_COLS = {
    "당월 진척률",
    "평가월 진척률",
    "전월대비매출증감률",
    "최근3개월증감률",
    "월시점 최근3개월증감률",
    "적용증감률",
    "월시점 증감률",
    "월시점 적용증감률",
    "월시점 달성률",
    "최근3개월수량증감률",
    "수요증감률",
    "수요적용증감률",
    "평가월 수요진척률",
    "당월 출고진척률",
    "당월 재고충족률",
}

_FAST_TABLE_NUMERIC_KPI_COLS = (
    _FAST_TABLE_INT_KPI_COLS
    | _FAST_TABLE_DECIMAL_KPI_COLS
    | _FAST_TABLE_PERCENT_KPI_COLS
)

def _chat_is_stock_shortage_quantity_int_col(name: Any) -> bool:
    """재고부족/현재표 수량 계열은 화면에서 정수 천단위로 표시한다."""
    s = str(name or "").strip()
    if not s:
        return False
    if any(w in s for w in ("률", "율", "%", "금액", "단가", "매출", "세액", "공급가액")):
        return False
    text_words = (
        "기준",
        "판정",
        "등급",
        "원천",
        "자료원",
    )
    explicit_quantity_words = (
        "수량",
        "재고수량",
        "현재재고수량",
        "실재고수량",
        "장부재고수량",
        "출고수량",
        "수요수량",
        "예상수요",
        "실제수요",
        "잔여수요",
        "부족수량",
        "필요수량",
    )
    if any(w in s for w in text_words) and not any(w in s for w in explicit_quantity_words):
        return False
    return any(w in s for w in explicit_quantity_words)


def _safe_log_value(value: Any, limit: int = 120) -> str:
    try:
        s = str(value if value is not None else "").replace("\n", " ").replace("\r", " ").strip()
    except Exception:
        s = ""
    if len(s) > limit:
        return s[:limit].rstrip() + "..."
    return s


def _chat_runtime_log_context(room: Optional[Dict[str, Any]] = None, **extra: Any) -> Dict[str, Any]:
    """
    chat_middleware는 메인과 로그인 모듈 사이에 있으므로,
    import cycle을 피하려고 로그인 정보는 함수 내부에서 lazy import한다.
    """
    try:
        from app.ui.ssai_login import get_current_user, get_selected_company
        user = get_current_user()
        company = get_selected_company()
    except Exception:
        user = None
        company = None

    if room is None:
        try:
            room = _get_current_room_from_session()
        except Exception:
            room = None

    ctx: Dict[str, Any] = {
        "user_id": getattr(user, "user_id", None),
        "user_type": getattr(user, "user_type", None),
        "user_grade": getattr(user, "user_grade", None),
        "company_id": None,
        "room_id": "",
    }

    if isinstance(company, dict):
        ctx.update(
            {"company_id": company.get("company_id")}
        )

    if isinstance(room, dict):
        ctx["room_id"] = room.get("id") or ""

    blocked = {
        "login_id", "user_name", "username", "company_name", "db_name",
        "server", "host", "port", "path", "file", "chat_file", "legacy_file",
        "partition_root", "connection_string", "dsn", "password", "pwd",
        "api_key", "token", "secret",
    }
    ctx.update({key: value for key, value in extra.items() if str(key).lower() not in blocked})
    return ctx


def _chat_runtime_log_kv(room: Optional[Dict[str, Any]] = None, **extra: Any) -> str:
    ctx = _chat_runtime_log_context(room, **extra)
    order = [
        "user_id",
        "user_type",
        "user_grade",
        "company_id",
        "room_id",
    ]
    order += [k for k in ctx.keys() if k not in order]

    return " ".join(
        f"{key}={_safe_log_value(ctx.get(key))}"
        for key in order
        if ctx.get(key) not in (None, "")
    )



def _chat_log_info_once(key: str, msg: str, *args: Any) -> None:
    """
    채팅 렌더 rerun에서 같은 INFO 로그가 반복되는 것을 줄인다.

    - 첫 발생은 INFO로 남긴다.
    - 같은 key의 반복 발생은 DEBUG로 낮춘다.
    - 기능 동작은 바꾸지 않고 로그 노이즈만 줄인다.
    """
    try:
        skey = str(key or "").strip()
        if not skey:
            log.info(msg, *args)
            return

        ss = st.session_state
        seen = ss.get("__chat_info_log_once_seen")
        if not isinstance(seen, dict):
            seen = {}

        if skey in seen:
            log.debug(msg, *args)
            return

        log.info(msg, *args)
        seen[skey] = time.time()

        # 장시간 사용 시 session_state가 무한히 커지지 않도록 오래된 key를 정리한다.
        if len(seen) > 700:
            try:
                old_keys = sorted(seen, key=lambda k: float(seen.get(k) or 0))[:200]
                for old_key in old_keys:
                    seen.pop(old_key, None)
            except Exception:
                pass

        ss["__chat_info_log_once_seen"] = seen

    except Exception:
        # 로그 억제 유틸 자체가 실패해도 기존 INFO 로그는 유지한다.
        log.info(msg, *args)



# ---------------------------------------------------------------------
# Company stamp guard
# ---------------------------------------------------------------------
def _chat_current_company_sig() -> tuple[str, str]:
    try:
        from app.ui.ssai_login import get_selected_company
        company = get_selected_company()
    except Exception:
        company = None

    if not isinstance(company, dict):
        return "", ""

    return (
        str(company.get("company_id") or "").strip(),
        str(company.get("db_name") or "").strip(),
    )


def _chat_payload_company_sig(payload: Dict[str, Any] | None) -> tuple[str, str]:
    if not isinstance(payload, dict):
        return "", ""

    try:
        meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
        return (
            str(meta.get("_ssai_company_id") or payload.get("_ssai_company_id") or "").strip(),
            str(meta.get("_ssai_db_name") or payload.get("_ssai_db_name") or "").strip(),
        )
    except Exception:
        return "", ""


def _chat_payload_matches_current_company(payload: Dict[str, Any] | None) -> bool:
    payload_company_id, payload_db_name = _chat_payload_company_sig(payload)

    # stamp 없는 legacy payload는 여기서 막지 않는다.
    # 회사 변경 루틴에서 legacy cache를 제거한다.
    if not payload_company_id and not payload_db_name:
        return True

    current_company_id, current_db_name = _chat_current_company_sig()

    if payload_company_id and current_company_id and payload_company_id != current_company_id:
        return False

    if payload_db_name and current_db_name and payload_db_name != current_db_name:
        return False

    return True


# ---------------------------------------------------------------------
# DataFrame 안전 추출/직렬화 유틸
# ---------------------------------------------------------------------
def _pick_df_from_payload(payload: Dict[str, Any]) -> Optional[pd.DataFrame]:
    """payload 내 df/df_display/data/records/meta(df)에서 DataFrame을 안전하게 추출한다."""
    try:
        v = payload.get("df_display")
        if isinstance(v, pd.DataFrame):
            return v

        v = payload.get("df")
        if isinstance(v, pd.DataFrame):
            return v

        v = payload.get("data")
        if isinstance(v, pd.DataFrame):
            return v

        # 1) top-level records/columns 우선 복원
        records = payload.get("records")
        columns = payload.get("columns")
        if isinstance(records, list) and isinstance(columns, list):
            try:
                return pd.DataFrame.from_records(records, columns=columns)
            except Exception:
                try:
                    return pd.DataFrame(records)
                except Exception:
                    pass

        # 2) meta 내부 records/columns 복원
        meta = payload.get("meta") or {}
        records = meta.get("df")
        columns = meta.get("columns")
        if isinstance(records, list) and isinstance(columns, list):
            try:
                return pd.DataFrame.from_records(records, columns=columns)
            except Exception:
                try:
                    return pd.DataFrame(records)
                except Exception:
                    pass
    except Exception:
        pass
    return None

# DataFrame 내 문자열에서 Excel에서 사용할 수 없는 문자를 제거한다.
# (엑셀로 다운로드할 때 오류 방지용)
# openpyxl의 ILLEGAL_CHARACTERS_RE를 사용하되, openpyxl이 설치되어 있지 않은 경우에도 최소한의 대체 패턴을 제공한다.
def _sanitize_excel_value(v):
    from decimal import Decimal
    if v is None:
        return v
    if isinstance(v, Decimal):
        if not v.is_finite():
            raise ValueError("Excel에 저장할 수 없는 숫자입니다.")
        return int(v) if v == v.to_integral_value() else float(v)
    if isinstance(v, str):
        return ILLEGAL_CHARACTERS_RE.sub("", v)
    return v

# DataFrame 전체에 적용하는 함수
# - 컬럼명과 문자열 값 모두에서 Excel에서 사용할 수 없는 문자를 제거한다.
# - openpyxl이 설치되어 있지 않은 경우에도 최소한의 대체 패턴을 사용한다.
# - 이 함수는 다운로드 직전에 호출하는 것을 권장한다 (화면 렌더링용 df_display에는 원본 데이터를 유지하는 것이 좋음).
# - 이 함수는 원본 DataFrame을 수정하지 않고, sanitized된 복사본을 반환한다.
def _sanitize_dataframe_for_excel(df: pd.DataFrame) -> pd.DataFrame:
    if df is None:
        return df

    df = _drop_sensitive_columns(df)
    from app.ui.order_calculation_presentation import excel_projection
    from app.services.utils import trim_result_text
    out = prepare_result_dates(trim_result_text(excel_projection(df)))

    try:
        out.columns = [
            ILLEGAL_CHARACTERS_RE.sub("", c) if isinstance(c, str) else c
            for c in out.columns
        ]
    except Exception:
        pass

    for col in out.columns:
        try:
            if out[col].dtype == "object":
                out[col] = out[col].map(_sanitize_excel_value)
        except Exception:
            pass

    return out


def _apply_sims_excel_number_formats(writer: Any, df: pd.DataFrame, sheet_name: str) -> None:
    from app.services.utils import preserve_result_text_cells
    preserve_result_text_cells(writer, sheet_name)
    if df.attrs.get('order_calculation_presentation') and writer.engine == 'openpyxl':
        from numbers import Number
        from decimal import Decimal
        from openpyxl.styles import Alignment
        from app.ui.order_calculation_presentation import quantity_text, LABELS, INTEGER_COLUMNS
        sheet = writer.sheets[sheet_name]
        policies = []
        right = Alignment(horizontal='right')
        integer = '#,##0;[Red]-#,##0'
        fractional = '#,##0.##;[Red]-#,##0.##'
        for column in df.columns:
            label = str(column)
            key = next((key for key, value in LABELS.items() if value == label), label)
            if label in ('추세증감률', '수요조정률'):
                fixed = '0.00"%";[Red]-0.00"%"'
            elif label in ('추정손익률', '추세계산 증감률', '추세계산 수요조정률'):
                fixed = '0.00%;[Red]-0.00%'
            elif key.endswith('단가'):
                fixed = '#,##0.00;[Red]-#,##0.00'
            else:
                fixed = integer if key in INTEGER_COLUMNS else None
            policies.append((fixed, '코드' in label))
        for row in sheet.iter_rows(min_row=2):
            for cell, (fixed, is_code) in zip(row, policies):
                if isinstance(cell.value, (Number, Decimal)) and not isinstance(cell.value, bool):
                    cell.number_format = fixed or (
                        fractional if '.' in quantity_text(Decimal(str(cell.value))) else integer)
                    cell.alignment = right
                elif is_code:
                    cell.number_format = '@'
        return
    money_cols = {
        "완료월총매출",
        "월평균매출",
        "완료월평균매출",
        "당월 현재매출",
        "당월 예상매출",
        "당월 잔여예상",
        "전월대비매출",
        "총매출공급가액",
        "매출공급가액",
        "매출세액",
        "매출합계",
        "평가월 현재매출",
        "평가월 예상매출",
        "평가월 잔여예상",
        "다음월예상매출",
        "3개월예상매출",
        "6개월예상매출",
        "부족예상금액",
    }
    decimal_money_cols = {
        "최근3개월평균매출",
        "최근6개월평균매출",
        "평균공급단가",
        "완료월평균출고수량",
        "최근3개월평균출고수량",
        "최근6개월평균출고수량",
        "당월 예상출고수량",
        "당월 잔여예상출고수량",
        "예상월말재고수량",
        "부족예상수량",
    }
    percent_cols = {
        "당월 진척률",
        "평가월 진척률",
        "전월대비매출증감률",
        "최근3개월증감률",
        "월시점 최근3개월증감률",
        "적용증감률",
        "월시점 증감률",
        "월시점 적용증감률",
        "월시점 달성률",
        "최근3개월수량증감률",
        "수요증감률",
        "수요적용증감률",
        "평가월 수요진척률",
        "당월 출고진척률",
        "당월 재고충족률",
    }

    try:
        workbook = getattr(writer, "book", None)
        worksheet = writer.sheets.get(sheet_name)
        if worksheet is None:
            return

        if workbook is not None and hasattr(workbook, "add_format"):
            money_fmt = workbook.add_format({"num_format": "#,##0"})
            pct_fmt = workbook.add_format({"num_format": "0.00\\%"})
            header_fmt = workbook.add_format({"bold": True, "bg_color": "#E5E7EB", "border": 1})
            try:
                worksheet.freeze_panes(1, 0)
                if len(df.columns) > 0:
                    worksheet.autofilter(0, 0, max(len(df), 1), len(df.columns) - 1)
                for idx, col in enumerate(df.columns):
                    worksheet.write(0, idx, col, header_fmt)
            except Exception:
                pass
            for idx, col in enumerate(df.columns):
                name = str(col or "").strip()
                width = 24 if name in {"제약사명", "분석자료원"} else None
                if name in money_cols:
                    worksheet.set_column(idx, idx, width, money_fmt)
                elif name in decimal_money_cols:
                    dec_fmt = workbook.add_format({"num_format": "#,##0.00"})
                    worksheet.set_column(idx, idx, width, dec_fmt)
                elif name in percent_cols:
                    worksheet.set_column(idx, idx, width, pct_fmt)
                elif is_sims_numeric_display_col(df, col) or resolve_sims_numeric_display_kind(col) == "fixed2":
                    shared_fmt = workbook.add_format({"num_format": resolve_sims_excel_number_format(col)})
                    worksheet.set_column(idx, idx, width, shared_fmt)
                elif width:
                    worksheet.set_column(idx, idx, width)
            return

        try:
            from openpyxl.styles import Font, PatternFill, Border, Side
            from openpyxl.utils import get_column_letter
            worksheet.freeze_panes = "A2"
            if len(df.columns) > 0:
                worksheet.auto_filter.ref = worksheet.dimensions
            header_fill = PatternFill("solid", fgColor="E5E7EB")
            thin = Side(style="thin", color="D1D5DB")
            for cell in worksheet[1]:
                cell.font = Font(bold=True)
                cell.fill = header_fill
                cell.border = Border(top=thin, left=thin, right=thin, bottom=thin)
            for idx, col in enumerate(df.columns, start=1):
                if str(col or "").strip() in {"제약사명", "분석자료원"}:
                    worksheet.column_dimensions[get_column_letter(idx)].width = 24
        except Exception:
            pass

        for idx, col in enumerate(df.columns, start=1):
            name = str(col or "").strip()
            if name in money_cols:
                fmt = "#,##0"
            elif name in decimal_money_cols:
                fmt = "#,##0.00"
            elif name in percent_cols:
                fmt = "0.00\\%"
            elif is_sims_numeric_display_col(df, col) or resolve_sims_numeric_display_kind(col) == "fixed2":
                fmt = resolve_sims_excel_number_format(col)
            else:
                continue
            for row in range(2, len(df) + 2):
                worksheet.cell(row=row, column=idx).number_format = fmt
    except Exception:
        log.exception("[chat] apply excel number formats failed")


# ---------------------------------------------------------------------
# Security: 표/다운로드/LLM 컨텍스트 민감 컬럼 방어막
# ---------------------------------------------------------------------
_SENSITIVE_COLUMN_EXACT = {
    "비밀번호",
    "주민번호",
    "Rd06_Password",
    "Rd06_Password_ENCrypt",
    "Rd06_Jumin",
    "Rd06_SMS_PW",
    "Rd06_POL_PW",
    "Rd06_Work_PWD",
}

_SENSITIVE_COLUMN_TOKENS = (
    "password",
    "passwd",
    "pwd",
    "비밀번호",
    "jumin",
    "주민",
    "sms_pw",
    "pol_pw",
    "work_pwd",
)


def _is_sensitive_column(col: object) -> bool:
    s = str(col or "").strip()
    s_lower = s.lower()
    if not s:
        return False
    if s in _SENSITIVE_COLUMN_EXACT:
        return True

    low = s.lower().replace(" ", "").replace("-", "_")
    return any(token in low for token in _SENSITIVE_COLUMN_TOKENS)


def _drop_sensitive_columns(df: pd.DataFrame) -> pd.DataFrame:
    if not isinstance(df, pd.DataFrame):
        return df

    try:
        drop_cols = [c for c in df.columns if _is_sensitive_column(c)]
        if drop_cols:
            return df.drop(columns=drop_cols, errors="ignore")
    except Exception:
        pass

    return df
# SIMS 분석 결과로 보이는 payload인지 판정하는 함수
# - action/analysis_type/summary_type 키와 값을 활용해서 판정한다.
# - SIMS 분석 결과로 보이는 경우, 이후에 분석/KPI 등급 컬럼 스타일링이나 숫자 포맷팅 등을 적용할 때 참고할 수 있다.
def _chat_is_analysis_payload(item: Dict[str, Any], meta: Dict[str, Any], title: str = "") -> bool:
    action_name = str(item.get("action") or meta.get("action") or title or "").strip()
    analysis_type = str(meta.get("analysis_type") or "").strip()
    summary_type = str(meta.get("summary_type") or "").strip()

    return (
        bool(meta.get("current_table_followup"))
        or
        action_name in {
            "품목별 매출 추세 분석",
            "품목별 매출 추세 요약표",
            "품목별 매출 예상",
            "매출처별 매출 예상",
            "영업사원별 매출 예상",
            "지역별 매출 예상",
            "제약사별 매출 추세 분석",
            "제약사별 매출 추세 분석 요약표",
            "품목별 재고부족현황",
            "매입처별 재고부족 현황",
            "매입처별 재고부족 현황",
        }
        or analysis_type in {"sales_trend", "sales_forecast", "customer_sales_forecast", "salesperson_sales_forecast", "region_sales_forecast", "stock_shortage", "supplier_stock_shortage", "manufacturer_sales_trend", "manufacturer_sales_trend_summary"}
        or summary_type in {"product_summary", "product_forecast", "product_stock_shortage", "supplier_stock_shortage", "manufacturer_trend_detail", "manufacturer_trend_summary"}
    )


def _chat_parse_num(value: Any) -> float | None:
    if value is None:
        return None

    s = str(value).strip()
    if s in {"", "None", "nan", "NaN", "<NA>", "NaT"}:
        return None

    s = (
        s.replace(",", "")
        .replace("원", "")
        .replace("개", "")
        .replace("건", "")
        .replace("개월", "")
        .replace("%", "")
        .strip()
    )

    if not s:
        return None

    try:
        return float(s)
    except Exception:
        return None

# 분석/KPI 등급 컬럼 스타일링 함수
# - 등급 값에 따라 글자색과 굵기를 반환한다.
def _chat_grade_cell_style(value: Any) -> str:
    v = str(value or "").strip()

    if v in {"증가", "신규/증가", "상승예상", "정상"}:
        return "color:#166534; font-weight:800;"
    if v in {"감소", "감소예상", "2개월내 부족주의", "3개월내 부족주의", "3개월내 부족"}:
        return "color:#9a3412; font-weight:800;"
    if v in {"안정", "안정예상"}:
        return "color:#1d4ed8; font-weight:800;"
    if v in {"반품주의", "재고없음", "1개월내 부족"}:
        return "color:#be123c; font-weight:800;"
    if v in {"자료부족", "수요관찰", "재고없음/수요없음"}:
        return "color:#475569; font-weight:800;"
    if v == "신규확인":
        return "color:#6d28d9; font-weight:800;"
    if any(token in v for token in ("부족", "위험", "주의")):
        return "color:#be123c; font-weight:800;"
    if any(token in v for token in ("정상", "충분", "양호")):
        return "color:#166534; font-weight:800;"

    return ""
# 분석/KPI 등급 컬럼이 있는 DataFrame 스타일러에 스타일을 적용하는 함수
# - 분석/KPI 등급 컬럼이 있는 경우, 해당 셀에 글자색과 굵기를 적용한다.
# - 이 함수는 _build_io_display_styler()로 만든 기본 스타일러 위에 추가로 적용하는 것을 권장한다.
def _apply_chat_analysis_grade_style(styler, df: pd.DataFrame):
    """
    공통 IO 스타일러 위에 분석/KPI 등급 컬럼 글자색만 추가한다.
    숫자 포맷/정렬/음수 처리는 _build_io_display_styler()에 맡긴다.
    """
    if df is None or df.empty:
        return styler

    style_df = pd.DataFrame("", index=df.index, columns=df.columns)

    for grade_col in ["추세판정", "예상등급", "부족등급", "재고부족", "재고등급", "판정", "판정결과"]:
        if grade_col not in df.columns:
            continue

        for idx in df.index:
            extra = _chat_grade_cell_style(df.loc[idx, grade_col])
            if extra:
                style_df.loc[idx, grade_col] = extra

    try:
        styler = styler.apply(lambda _: style_df, axis=None)
    except Exception:
        pass

    return styler


# 채팅 표에서 Styler 대신 빠른 st.dataframe 렌더를 쓸지 판단하는 함수
# - 셀 수가 너무 많으면 Styler 렌더링이 너무 느려질 수 있으므로, cell 수 기준으로 빠른 렌더링 여부를 판단한다.
def _chat_is_large_table_for_fast_render(
    df: pd.DataFrame,
    meta: Dict[str, Any] | None = None,
) -> bool:
    """채팅 표에서 Styler 대신 빠른 st.dataframe 렌더를 쓸지 판단."""
    if df is None or df.empty:
        return False

    return resolve_sims_table_mode(
        df,
        render_path="chat",
        meta=meta,
    ).get("mode") == "fast"


def _chat_is_current_followup_fast_table(df: pd.DataFrame, meta: Dict[str, Any] | None = None) -> bool:
    """현재표 후속 결과 전용 중간 크기 fast 기준."""
    if not isinstance(meta, dict) or not bool(meta.get("current_table_followup")):
        return False
    if df is None or df.empty:
        return False
    try:
        rows = int(len(df))
        cols = int(len(df.columns))
    except Exception:
        return False
    return rows >= 200 or (rows * cols) >= 5000


def _chat_is_nlq_table_meta(meta: Dict[str, Any] | None) -> bool:
    if not isinstance(meta, dict):
        return False
    return bool(
        meta.get("nlq")
        or meta.get("analysis_nlq")
        or meta.get("master_nlq")
        or meta.get("io_nlq")
        or meta.get("nlq_query")
    )


def _chat_is_stock_io_action(action_name: str) -> bool:
    s = str(action_name or "").strip()
    return any(w in s for w in ("제품수불현황", "제품재고현황", "제품수불", "제품재고"))


def _chat_log_stock_table_render(
    *,
    action_name: str,
    rows: int,
    cols: int,
    fast: bool,
) -> None:
    try:
        if fast:
            log.info(
                "[stock.table] fast table mode action=%s rows=%s cols=%s cells=%s",
                action_name,
                rows,
                cols,
                rows * cols,
            )
        else:
            log.info(
                "[stock.table] small table style enabled action=%s rows=%s cols=%s",
                action_name,
                rows,
                cols,
            )
    except Exception:
        pass


def _chat_log_nlq_table_render(
    *,
    action_name: str,
    table_key: str,
    rows: int,
    cols: int,
    fast: bool,
) -> None:
    try:
        log.debug(
            "[chat.nlq.table] render action=%s rows=%s table_key=%s small=%s fast=%s",
            action_name,
            rows,
            table_key,
            not fast,
            fast,
        )
        if fast:
            log.debug(
                "[chat.nlq.table] fast table mode action=%s rows=%s cols=%s cells=%s",
                action_name,
                rows,
                cols,
                rows * cols,
            )
        else:
            log.debug(
                "[chat.nlq.table] small table style enabled action=%s rows=%s cols=%s",
                action_name,
                rows,
                cols,
            )
    except Exception:
        pass


def _render_nlq_table_meta_caption(meta: Dict[str, Any]) -> None:
    """호환용 no-op. NLQ/table_key 진단 정보는 SIMS 헤더 상세 expander에서 표시한다."""
    return


def _render_current_followup_compact_header(
    meta: Dict[str, Any],
    *,
    loaded_rows: int = 0,
    display_rows: int = 0,
) -> None:
    """현재표 후속결과 전용 1~2줄 compact header."""
    try:
        source_rows = _safe_int_for_download(
            meta.get("source_rows")
            or meta.get("source_row_count")
            or meta.get("row_count_total_for_followup")
            or 0,
            0,
        )
        result_rows = _safe_int_for_download(
            loaded_rows
            or meta.get("download_row_count")
            or meta.get("row_count_loaded")
            or meta.get("row_count_total")
            or meta.get("row_count")
            or 0,
            0,
        )
        shown_rows = _safe_int_for_download(display_rows or result_rows, result_rows)
        query_summary = str(meta.get("query_summary") or "").strip()

        condition = ""
        if query_summary:
            parts = [p.strip() for p in query_summary.split("/") if str(p).strip()]
            for part in parts:
                compact = re.sub(r"\s+", "", part)
                if part == "현재표":
                    continue
                if "전체" in part and ("건" in part or "기준" in part):
                    continue
                if "후속분석" in part:
                    continue
                condition = part
                break
        if not condition:
            condition = str(meta.get("filter_column") or meta.get("group_column") or meta.get("query") or "조건").strip()

        if source_rows and result_rows:
            st.caption(f"현재표 {source_rows:,}건 중 {condition} {result_rows:,}건")
        elif result_rows:
            st.caption(f"현재표 {condition} {result_rows:,}건")

        if shown_rows and result_rows and shown_rows != result_rows:
            st.caption(f"화면 {shown_rows:,}건 / 다운로드 {result_rows:,}건")
    except Exception:
        pass


def _chat_clean_display_none_values(df: pd.DataFrame) -> pd.DataFrame:
    """Use the shared display normalizer without changing numeric null dtype."""
    return normalize_display_df_for_streamlit(df)


def _chat_drop_number_config_for_blank_numeric_cols(
    df: pd.DataFrame,
    column_config: dict | None,
) -> dict | None:
    """Compatibility shim: numeric display configs are never removed for nulls."""
    return column_config


def _chat_is_fast_numeric_column(df: pd.DataFrame, col: str) -> bool:
    """
    채팅 빠른 표 모드에서 숫자 처리할 컬럼 판정.

    주의:
    - 제품코드/거래처코드/보험코드/번호/ID는 숫자처럼 보여도 문자 유지
    - 이름/명칭/일자/등급도 문자 유지
    """
    s = str(col or "").strip()
    s_lower = s.lower()

    # 입출고일자는 '출고'를 포함해도 숫자형 KPI가 아닌 날짜 텍스트다.
    if "일자" in s or "날짜" in s or "년월" in s:
        return False

    if is_sims_numeric_display_col(df, col):
        return True

    if s in {"순번", "조회순번"}:
        return True

    if _chat_is_stock_shortage_quantity_int_col(s):
        return True

    if s in _FAST_TABLE_NUMERIC_KPI_COLS:
        return True

    exclude_words = [
        "코드",
        "stock_cd",
        "buy_cd",
        "physic_cd",
        "ven_cd",
        "_cd",
        "ID",
        "번호",
        "일자",
        "날짜",
        "일시",
        "시간",
        "명",
        "이름",
        "기준",
        "판정",
        "등급",
        "원천",
        "재고기준",
        "자료원",
        "추세판정",
        "예상등급",
        "부족등급",
        "예상기준",
    ]
    if any(w in s or w in s_lower for w in exclude_words):
        return False

    include_words = [
        "수량",
        "금액",
        "단가",
        "커버월수",
        "평균",
        "매출",
        "공급가액",
        "세액",
        "율",
        "건수",
        "품목수",
        "거래처수",
        "매입처수",
        "재고적용처수",
        "분석월수",
        "매출발생월수",
        "부족",
        "필요",
    ]

    if any(w in s for w in include_words):
        return True

    try:
        return pd.api.types.is_numeric_dtype(df[col])
    except Exception:
        return False


def _chat_fast_display_df(df: pd.DataFrame) -> pd.DataFrame:
    """공통 열 설정 전까지 원래 숫자 정밀도와 결측값을 유지한다."""
    # Fast, small and history paths converge on build_sims_table_display_config.
    # Do not create object-plus-empty-string numeric columns here.
    return df.copy()


def _chat_fast_column_config(df: pd.DataFrame) -> dict:
    """채팅 빠른 표용 column_config."""
    cfg: dict = {}

    for col in df.columns:
        s = str(col or "").strip()

        if not _chat_is_fast_numeric_column(df, col):
            continue

        kind = resolve_sims_numeric_display_kind(s)
        if s in _FAST_TABLE_PERCENT_KPI_COLS or kind == "percent2":
            cfg[col] = st.column_config.NumberColumn(
                s,
                format="%,.2f%%",
            )
        elif kind == "int":
            cfg[col] = st.column_config.NumberColumn(
                s,
                format="%,.0f",
            )
        elif (
            s in {"순번", "조회순번"}
            or s.endswith("건수")
            or "품목수" in s
            or "거래처수" in s
            or "매입처수" in s
            or "재고적용처수" in s
            or "금액" in s
            or "매출" in s
            or "공급가액" in s
            or "세액" in s
            or "가격" in s
        ):
            cfg[col] = st.column_config.NumberColumn(
                s,
                format="%,.0f",
            )
        else:
            cfg[col] = st.column_config.NumberColumn(
                s,
                format="%,.2f",
            )

    return cfg


def _render_chat_fast_dataframe(
    df: pd.DataFrame,
    *,
    height: int = 520,
    action_name: str = "",
    meta: Dict[str, Any] | None = None,
) -> None:
    """
    채팅 영역 빠른 표 렌더링.

    분석/KPI 큰 표도 공용 column_config를 사용해서
    좌측 고정 칼럼/컬럼폭/숫자 표시를 유지한다.
    """
    full_df = df
    display_df = _limit_chat_display_df(full_df)
    display_rows = int(len(display_df)) if isinstance(display_df, pd.DataFrame) else 0
    full_rows = int(len(full_df)) if isinstance(full_df, pd.DataFrame) else 0
    display_limit = _chat_display_max_rows()
    render_truncated = bool(display_limit > 0 and full_rows > display_rows)

    if render_truncated and _sims_bounded_source_limit_hit(meta or {}, full_rows):
        st.caption(
            f"조회된 {full_rows:,}건 중 처음 {display_rows:,}건만 화면에 표시합니다. "
            "안전 한도에 도달해 전체 건수는 확인되지 않았습니다."
        )
    elif render_truncated:
        st.caption(
            f"전체 {full_rows:,}건 중 처음 {display_rows:,}건만 화면에 표시합니다. "
            "전체 자료는 Excel 또는 CSV 다운로드를 이용하세요."
        )

    display_df = _preserve_product_flow_table_dtypes(display_df)
    # The shared builder performs the single display-only normalization pass.
    view_df = _chat_fast_display_df(display_df)

    try:
        view_df, column_config, table_width, table_height = build_sims_table_display_config(
            view_df,
            action_name=action_name,
            meta=meta or {},
            add_row_no=False,
            row_no_name="순번",
            enable_pinning=True,
            max_pinned_cols=5,
            min_width=720,
            max_width=1650,
            min_height=170,
            max_height=height,
            row_height=32,
        )

        log_sims_table_render(
            full_df,
            action=action_name,
            render_path=str(st.session_state.get("__sims_table_render_path") or "chat"),
            mode="fast",
            renderer="_render_chat_fast_dataframe",
            height=height,
            visible_rows=display_rows,
            width_mode="content",
            column_config_count=len(column_config or {}),
            full_rows=full_rows,
            display_rows=display_rows,
            render_truncated=render_truncated,
            display_limit=display_limit,
        )
        log_sims_display_fields(
            full_df,
            view_df,
            action=action_name,
            render_path=str(st.session_state.get("__sims_table_render_path") or "chat"),
            mode="fast",
        )
        st.dataframe(
            view_df,
            placeholder="",
            width="content",
            hide_index=True,
            height=table_height,
            column_config=column_config if column_config else None,
        )
    except Exception as exc:
        log.exception(
            "[chat] fast common table render failed action=%r render_path=%s "
            "renderer=%s error_type=%s rows=%s cols=%s",
            action_name,
            str(st.session_state.get("__sims_table_render_path") or "chat"),
            "_render_chat_fast_dataframe",
            type(exc).__name__,
            full_rows,
            0 if not isinstance(full_df, pd.DataFrame) else len(full_df.columns),
        )
        # Keep the common types and widths when only rendering failed.
        cfg = column_config or _chat_fast_column_config(view_df)
        log_sims_table_render(
            full_df,
            action=action_name,
            render_path=str(st.session_state.get("__sims_table_render_path") or "chat"),
            mode="fast_fallback",
            renderer="_render_chat_fast_dataframe",
            height=height,
            visible_rows=display_rows,
            width_mode="content",
            column_config_count=len(cfg or {}),
            full_rows=full_rows,
            display_rows=display_rows,
            render_truncated=render_truncated,
            display_limit=display_limit,
        )
        log_sims_display_fields(
            full_df,
            view_df,
            action=action_name,
            render_path=str(st.session_state.get("__sims_table_render_path") or "chat"),
            mode="fast",
        )
        st.dataframe(
            view_df,
            placeholder="",
            width="content",
            hide_index=True,
            height=height,
            column_config=cfg if cfg else None,
        )


#   정리대상 2026/05/19 이후 
# 제품수불 파생표는 current-table generic 경로를 타면 IO 전용 display 보정을 우회한다.
# 명세서번호/제조번호/검수확인 3개가 모두 있는 표에만 03 dtype 정책을 다시 적용한다.
def _preserve_product_flow_table_dtypes(df: pd.DataFrame) -> pd.DataFrame:
    if not isinstance(df, pd.DataFrame) or df.empty:
        return df
    required_cols = {"명세서번호", "제조번호", "검수확인"}
    if not required_cols.issubset({str(c) for c in df.columns}):
        return df
    try:
        from app.services.product_flow_service import _finalize_display_df_250

        out = df.copy()
        target_cols = [c for c in out.columns if str(c) in required_cols]
        if not target_cols:
            return out
        fixed = _finalize_display_df_250(out[target_cols].copy())
        carryover_col = next((c for c in out.columns if str(c) == "입출고일자"), None)
        if carryover_col is not None:
            carryover_mask = out[carryover_col].astype("string").str.strip().eq("이월재고")
            for col in target_cols:
                if col not in fixed.columns:
                    continue
                display_values = fixed[col].astype(object)
                missing = display_values.isna() | display_values.astype(str).str.strip().isin({"None", "<NA>", "nan", "NaN", "NaT"})
                display_values.loc[carryover_mask & missing] = ""
                fixed[col] = display_values
        for col in target_cols:
            if col in fixed.columns:
                out[col] = fixed[col]
        if carryover_col is not None:
            carryover_mask = out[carryover_col].astype("string").str.strip().eq("이월재고")
            for col in target_cols:
                values = out[col].astype(object)
                missing = values.isna() | values.astype(str).str.strip().isin({"None", "<NA>", "nan", "NaN", "NaT"})
                values.loc[carryover_mask & missing] = ""
                original_values = df[col].astype(object)
                literal_missing = original_values.map(
                    lambda value: isinstance(value, str)
                    and value.strip() in {"None", "<NA>", "nan", "NaN", "NaT"}
                )
                values.loc[~carryover_mask & literal_missing] = original_values.loc[
                    ~carryover_mask & literal_missing
                ]
                out[col] = values
        return out
    except Exception:
        log.debug("[chat] product flow dtype preservation skipped", exc_info=True)
        return df


def consume_old_table_history_refresh_once(
    session_state: Any,
    *,
    run_seq: Any = "",
    rerun: Any = None,
    logger: Any = None,
) -> bool:
    """Consume one-shot old-table history refresh without touching DB/push/save state."""
    try:
        refresh_key = str(session_state.pop("__old_table_history_refresh_key_pending", "") or "").strip()
    except Exception:
        refresh_key = ""
    if not refresh_key:
        return False

    refresh_sig = f"{run_seq or ''}::{refresh_key}"
    try:
        if session_state.get("__old_table_history_refresh_done_sig") == refresh_sig:
            return False
        session_state["__old_table_history_refresh_done_sig"] = refresh_sig
        session_state["__ui_rerun_reason"] = "old_table_history_refresh"
    except Exception:
        return False

    try:
        if logger is not None:
            logger.info(
                "[old_table.history_refresh] new_key=%s rerun_scheduled=True already_consumed=False",
                refresh_key,
            )
    except Exception:
        pass

    if callable(rerun):
        rerun()
    return True


def _apply_chat_table_profile(df: pd.DataFrame, meta: Dict[str, Any]) -> tuple[pd.DataFrame, dict]:
    """
    채팅 표 전용 표시 프로필.
    현재는 도로명주소만 먼저 적용한다.
    """
    if not isinstance(df, pd.DataFrame):
        return df, {}

    profile = str((meta or {}).get("table_profile") or "").strip()
    domain = str((meta or {}).get("domain") or "").strip()
    action = str((meta or {}).get("action") or "").strip()

    is_road_address = (
        profile == "road_address"
        or domain == "road_address"
        or action == "도로명주소 조회"
    )

    if not is_road_address:
        return df, {}

    out = df.copy()

    # 혹시 순번이 없으면 보강
    if "순번" not in out.columns and "조회순번" not in out.columns:
        out.insert(0, "순번", range(1, len(out) + 1))

    desired_cols = [
        "순번",
        "도로명코드",
        "도로명코드상세번호",
        "시도명",
        "시구군명",
        "법정읍면동명",
        "도로명",
        "도로명(영문)",
        "동여부",
        "지번본번",
    ]

    use_cols = [c for c in desired_cols if c in out.columns]
    extra_cols = [c for c in out.columns if c not in use_cols]
    out = out[use_cols + extra_cols]

    column_config = {}

    if "순번" in out.columns:
        column_config["순번"] = st.column_config.NumberColumn(
            "순번",
            format="localized",
            step=1,
            width="small",
        )

    for col in [
        "도로명코드",
        "도로명코드상세번호",
        "시도명",
        "시구군명",
        "동여부",
        "지번본번",
    ]:
        if col in out.columns:
            column_config[col] = st.column_config.TextColumn(col, width="small")

    for col in ["법정읍면동명", "도로명", "도로명(영문)"]:
        if col in out.columns:
            column_config[col] = st.column_config.TextColumn(col, width="medium")

    return out, column_config

# 분석/KPI 등급 컬럼 숫자 포맷팅 함수
# - 숫자 값에서 단위(원/개/건/개월/%)를 제거하고, 천 단위 구분 쉼표와 소수점 2자리까지 포맷팅한다.
def _chat_header_num(value: Any, unit: str = "", *, decimals: int | None = None) -> str:
    if decimals is None and unit == "원":
        decimals = 0

    n = _chat_parse_num(value)
    if n is None:
        text = str(value or "").strip()
    else:
        if decimals is not None:
            text = f"{n:,.{decimals}f}"
        elif abs(n - int(n)) < 1e-9:
            text = f"{int(n):,}"
        else:
            text = f"{n:,.2f}".rstrip("0").rstrip(".")

    if not text:
        text = "-"

    return f"{text}{unit}" if unit and text != "-" else text

# 분석 결과 헤더를 렌더링하는 함수
# - meta에서 분석 유형(analysis_type)과 관련 통계를 읽어서, 적절한 제목과 주요 지표들을 화면 상단에 렌더링한다.
# - 이 함수는 채팅 답변의 본문을 렌더링하기 전에 호출하는 것을 권장한다.
def _chat_metric_card(label: str, value: Any, unit: str = "", bg: str = "#f8fafc", border: str = "#dbe4ee", decimals: int | None = None, text_only: bool = False, value_color: str = "#1f2937", stacked: bool = False) -> None:
    """
    채팅창 SIMS 분석/KPI 요약 카드.

    패널에서 쓰던 상세 요약 카드 UX를 채팅창으로 옮긴 버전이다.
    패널은 입력 전용으로 두고, 결과 요약은 채팅 메시지 안에서만 렌더한다.
    """
    value_text = (str(value).strip() if value is not None else "") if text_only else _chat_header_num(value, unit, decimals=decimals)
    value_text = value_text or "-"
    if text_only:
        value_text = escape(value_text)

    html = (
        f'<div style="background:{bg}; border:1px solid {border}; border-radius:10px; '
        f'padding:9px 12px; min-height:42px; display:flex; align-items:{"flex-start" if stacked else "center"}; '
        f'{"flex-direction:column;" if stacked else ""}'
        f'justify-content:space-between; gap:10px; margin-bottom:6px;">'
        f'<span style="font-size:13px; color:#64748b; font-weight:600; white-space:{"normal" if stacked else "nowrap"};">{label}</span>'
        f'<span style="font-size:{20 if stacked else 16}px; font-weight:750; color:{value_color}; line-height:1.2; '
        f'text-align:right; white-space:{"normal" if stacked else "nowrap"};'
        f'{"overflow-wrap:anywhere;max-width:100%;" if stacked else "overflow:hidden;text-overflow:ellipsis;min-width:0;" if text_only else ""}">{value_text}</span>'
        f'</div>'
    )
    st.markdown(html, unsafe_allow_html=True)


def _chat_source_mode_label(source_mode: Any) -> str:
    return {
        "auto": "자동",
        "monthly_book": "월집계-장부재고",
        "monthly_real": "월집계-실재고",
        "detail": "출고상세",
    }.get(str(source_mode or ""), str(source_mode or ""))


def _chat_color_for_trend(label: str) -> tuple[str, str]:
    label = str(label or "").strip()
    if label in {"증가", "신규/증가"}:
        return "#ecfdf3", "#b7ebc6"
    if label in {"감소"}:
        return "#fff7ed", "#fed7aa"
    if label in {"반품주의"}:
        return "#fff1f2", "#fecdd3"
    if label in {"자료부족"}:
        return "#f8fafc", "#cbd5e1"
    if label in {"안정"}:
        return "#eff6ff", "#bfdbfe"
    return "#f8fafc", "#dbe4ee"


def _chat_color_for_forecast(label: str) -> tuple[str, str]:
    label = str(label or "").strip()
    if label == "상승예상":
        return "#ecfdf3", "#b7ebc6"
    if label == "감소예상":
        return "#fff7ed", "#fed7aa"
    if label == "안정예상":
        return "#eff6ff", "#bfdbfe"
    if label == "신규확인":
        return "#f5f3ff", "#ddd6fe"
    if label == "반품주의":
        return "#fff1f2", "#fecdd3"
    if label == "자료부족":
        return "#f8fafc", "#cbd5e1"
    return "#f8fafc", "#dbe4ee"


def _chat_color_for_shortage(label: str) -> tuple[str, str]:
    label = str(label or "").strip()
    if label in {"재고없음", "1개월내 부족"}:
        return "#fff1f2", "#fecdd3"
    if label in {"2개월내 부족주의", "3개월내 부족주의", "3개월내 부족"}:
        return "#fff7ed", "#fed7aa"
    if label == "정상":
        return "#ecfdf3", "#b7ebc6"
    if label in {"수요관찰", "재고없음/수요없음"}:
        return "#f8fafc", "#cbd5e1"
    return "#f8fafc", "#dbe4ee"


def _render_chat_count_card_group(title: str, counts: Dict[str, Any], order: list[str], color_fn) -> None:
    """패널에 있던 등급별 제품수 카드 그룹을 채팅창에 그대로 표시한다."""
    if not isinstance(counts, dict) or not counts:
        return

    keys = [k for k in order if k in counts]
    keys += [k for k in counts.keys() if k not in keys]
    if not keys:
        return

    st.markdown(f"### {title}")
    for start in range(0, len(keys), 6):
        row_keys = keys[start:start + 6]
        cols = st.columns(len(row_keys))
        for i, k in enumerate(row_keys):
            bg, border = color_fn(k)
            with cols[i]:
                _chat_metric_card(str(k), counts.get(k, 0), "개", bg=bg, border=border)


# 분석 결과 헤더를 렌더링하는 함수
# - meta에서 분석 유형(analysis_type)과 관련 통계를 읽어서, 적절한 제목과 주요 지표들을 화면 상단에 렌더링한다.
# - 패널 상세 요약은 이 함수로 옮겨 채팅창에서만 표시한다.
def _render_chat_analysis_header(meta: Dict[str, Any]) -> None:
    if not isinstance(meta, dict):
        return

    analysis_type = str(meta.get("analysis_type") or "").strip()
    summary_type = str(meta.get("summary_type") or "").strip()
    customer_group_forecast_types = {"customer_sales_forecast", "salesperson_sales_forecast", "region_sales_forecast"}
    customer_group_summary_types = {"customer_forecast", "salesperson_forecast", "region_forecast"}
    is_forecast = analysis_type in {"sales_forecast", *customer_group_forecast_types} or summary_type in {"product_forecast", *customer_group_summary_types}
    source_label = str(meta.get("source_label") or _chat_source_mode_label(meta.get("source_mode") or ""))

    if analysis_type == "stock_shortage":
        st.markdown("### 재고부족요약")

        c1, c2, c3, c4 = st.columns(4)
        with c1:
            _chat_metric_card("품목수", meta.get("product_count"), "개", bg="#eff6ff", border="#bfdbfe")
        with c2:
            _chat_metric_card("부족품목수", meta.get("shortage_item_count"), "개", bg="#fff1f2", border="#fecdd3")
        with c3:
            _chat_metric_card("현재재고수량", meta.get("sum_current_stock_qty"), "개", bg="#f0fdf4", border="#bbf7d0")
        with c4:
            _chat_metric_card("현재재고금액", meta.get("sum_current_stock_amt"), "원", bg="#f8fafc", border="#dbe4ee")

        c5, c6, c7, c8 = st.columns(4)
        with c5:
            _chat_metric_card("평가월 예상수요", meta.get("sum_current_month_expected_out_qty"), "개", bg="#f5f3ff", border="#ddd6fe", decimals=2)
        with c6:
            _chat_metric_card("평가월 실제수요", meta.get("sum_current_month_out_qty"), "개", bg="#eff6ff", border="#bfdbfe", decimals=2)
        with c7:
            _chat_metric_card("평가월 잔여예상수요", meta.get("sum_current_month_remaining_out_qty"), "개", bg="#fff7ed", border="#fed7aa", decimals=2)
        with c8:
            _chat_metric_card("평가월 수요진척률", meta.get("current_month_demand_progress_pct"), "%", bg="#f0fdf4", border="#bbf7d0", decimals=2)

        c9, c10, c11, c12 = st.columns(4)
        with c9:
            _chat_metric_card("부족예상수량", meta.get("sum_expected_shortage_qty"), "개", bg="#fff1f2", border="#fecdd3", decimals=2)
        with c10:
            _chat_metric_card("부족예상금액", meta.get("sum_expected_shortage_amt"), "원", bg="#fff1f2", border="#fecdd3")
        with c11:
            _chat_metric_card("재고충족률", meta.get("overall_stock_fill_rate"), "%", bg="#f8fafc", border="#dbe4ee", decimals=2)
        with c12:
            _chat_metric_card("재고기준", meta.get("stock_label") or meta.get("stock_mode"), "", bg="#f5f3ff", border="#ddd6fe")

        c13, c14, c15 = st.columns(3)
        with c13:
            _chat_metric_card("1개월부족수량", meta.get("sum_shortage_1m_qty"), "개", bg="#fff1f2", border="#fecdd3", decimals=2)
        with c14:
            _chat_metric_card("2개월부족수량", meta.get("sum_shortage_2m_qty"), "개", bg="#fff7ed", border="#fed7aa", decimals=2)
        with c15:
            _chat_metric_card("3개월부족수량", meta.get("sum_shortage_3m_qty"), "개", bg="#fff7ed", border="#fed7aa", decimals=2)

        stock_source_label = str(meta.get("stock_source_label") or "")
        st.caption(
            f"자료원: {source_label} / 현재고원천: {stock_source_label or meta.get('stock_label') or ''} / "
            f"현재고기준월: {meta.get('stock_cutoff_month') or ''} / "
            f"조회건수: {meta.get('row_count_total') or meta.get('row_count') or 0}건"
        )

        _render_chat_count_card_group(
            "부족등급별 제품수",
            meta.get("shortage_grade_counts") or {},
            [
                "재고없음",
                "1개월내 부족",
                "2개월내 부족주의",
                "3개월내 부족주의",
                "3개월내 부족",
                "정상",
                "수요관찰",
                "재고없음/수요없음",
                "미분류",
            ],
            _chat_color_for_shortage,
        )
        return

    if analysis_type in {"manufacturer_sales_trend", "manufacturer_sales_trend_summary"} or summary_type in {"manufacturer_trend_detail", "manufacturer_trend_summary"}:
        show_manufacturer_extended = analysis_type == "manufacturer_sales_trend_summary" or summary_type == "manufacturer_trend_summary"
        st.markdown("### 매출추세요약")
        if meta.get("period_caption"):
            st.caption(str(meta.get("period_caption")))
        c1, c2, c3, c4 = st.columns(4)
        with c1:
            _chat_metric_card("총매출액", meta.get("sum_sales_amt"), "원", bg="#f8fafc", border="#dbe4ee")
        with c2:
            _chat_metric_card("매출공급가액", meta.get("sum_supply_amt"), "원", bg="#f8fafc", border="#dbe4ee")
        with c3:
            _chat_metric_card("매출세액", meta.get("sum_tax_amt"), "원", bg="#f8fafc", border="#dbe4ee")
        with c4:
            _chat_metric_card("제약사수", meta.get("manufacturer_count") or meta.get("group_count"), "개", bg="#eff6ff", border="#bfdbfe")

        c5, c6, c7, c8 = st.columns(4)
        with c5:
            _chat_metric_card("제품수", meta.get("product_count"), "개", bg="#eff6ff", border="#bfdbfe")
        with c6:
            _chat_metric_card("매입처수", meta.get("buy_vendor_count") or meta.get("purchase_vendor_count"), "개", bg="#eff6ff", border="#bfdbfe")
        with c7:
            _chat_metric_card("분석월수", meta.get("month_count"), "개월", bg="#f5f3ff", border="#ddd6fe")
        with c8:
            _chat_metric_card("자료원", meta.get("source_label") or "-", "", bg="#f8fafc", border="#dbe4ee")

        if not show_manufacturer_extended:
            st.caption(
                f"평가월: {meta.get('evaluation_month') or '-'} / "
                f"자료원: {meta.get('source_label') or '-'} / "
                f"조회건수: {meta.get('row_count_total') or meta.get('row_count') or 0}건"
            )
            return

        st.markdown(f"### {meta.get('current_progress_title') or ('당월 진행 요약' if meta.get('evaluation_mode') == 'current_monthly' else '평가월 진행 요약')}")
        p1, p2, p3, p4, p5, p6 = st.columns(6)
        with p1:
            _chat_metric_card("완료월수", meta.get("completed_month_count"), "개월", bg="#f5f3ff", border="#ddd6fe")
        with p2:
            _chat_metric_card("완료월평균매출", meta.get("avg_completed_month_sales_amt"), "원", bg="#f8fafc", border="#dbe4ee")
        with p3:
            _chat_metric_card(str(meta.get("current_sales_label") or "당월 현재매출"), meta.get("sum_current_month_sales_amt"), "원", bg="#f8fafc", border="#dbe4ee")
        with p4:
            _chat_metric_card(str(meta.get("current_expected_label") or "당월 예상매출"), meta.get("sum_current_month_expected_amt"), "원", bg="#fff7ed", border="#fed7aa")
        with p5:
            _chat_metric_card(str(meta.get("current_remaining_label") or "당월 잔여예상"), meta.get("sum_current_month_remaining_expected_amt"), "원", bg="#fff7ed", border="#fed7aa")
        with p6:
            _chat_metric_card(str(meta.get("current_progress_label") or "당월 진척률"), meta.get("current_month_progress_pct"), "%", bg="#f0fdf4", border="#bbf7d0", decimals=2)

        trend_counts = meta.get("trend_judge_counts") or {}
        st.markdown("### 추세판정별 제약사수")
        j1, j2, j3, j4 = st.columns(4)
        with j1:
            _chat_metric_card("증가", trend_counts.get("증가", 0), "개", bg="#ecfdf5", border="#bbf7d0")
        with j2:
            _chat_metric_card("감소", trend_counts.get("감소", 0), "개", bg="#fff1f2", border="#fecdd3")
        with j3:
            _chat_metric_card("안정", trend_counts.get("안정", 0), "개", bg="#eff6ff", border="#bfdbfe")
        with j4:
            _chat_metric_card("자료부족", trend_counts.get("자료부족", 0), "개", bg="#f8fafc", border="#dbe4ee")
        st.caption(
            f"평가월: {meta.get('evaluation_month') or '-'} / "
            f"자료원: {meta.get('source_label') or '-'} / "
            f"조회건수: {meta.get('row_count_total') or meta.get('row_count') or 0}건"
        )
        return

    if analysis_type in {"sales_forecast", "customer_sales_forecast", "salesperson_sales_forecast", "region_sales_forecast", "sales_trend"} or is_forecast:
        current_progress = meta.get("current_month_progress_pct")
        if current_progress is None:
            current_expected = float(meta.get("sum_current_month_expected_amt") or 0)
            current_sales = float(meta.get("sum_current_month_sales_amt") or 0)
            current_progress = (current_sales / current_expected * 100) if abs(current_expected) >= 1e-12 else 0

        if is_forecast:
            st.markdown(f"### {meta.get('current_progress_title') or '당월 매출예상 요약'}")

            c1, c2, c3, c4, c5 = st.columns(5)
            with c1:
                _chat_metric_card("완료월평균매출", meta.get("avg_completed_month_sales_amt"), "원", bg="#f8fafc", border="#dbe4ee")
            with c2:
                _chat_metric_card(str(meta.get("current_sales_label") or "당월 현재매출"), meta.get("sum_current_month_sales_amt"), "원", bg="#f8fafc", border="#dbe4ee")
            with c3:
                _chat_metric_card(str(meta.get("current_expected_label") or "당월 예상매출"), meta.get("sum_current_month_expected_amt"), "원", bg="#fff7ed", border="#fed7aa")
            with c4:
                _chat_metric_card(str(meta.get("current_remaining_label") or "당월 잔여예상"), meta.get("sum_current_month_remaining_expected_amt"), "원", bg="#fff7ed", border="#fed7aa")
            with c5:
                _chat_metric_card(str(meta.get("current_progress_label") or "당월 진척률"), current_progress, "%", bg="#f0fdf4", border="#bbf7d0", decimals=2)

            st.markdown("### 중장기 예상")

            f1, f2, f3, f4 = st.columns(4)
            with f1:
                _chat_metric_card("총매출액", meta.get("sum_sales_amt"), "원", bg="#f8fafc", border="#dbe4ee")
            with f2:
                _chat_metric_card("다음월예상매출", meta.get("sum_next_month_forecast_amt"), "원", bg="#fff7ed", border="#fed7aa")
            with f3:
                _chat_metric_card("3개월예상매출", meta.get("sum_3month_forecast_amt"), "원", bg="#fff7ed", border="#fed7aa")
            with f4:
                _chat_metric_card("6개월예상매출", meta.get("sum_6month_forecast_amt"), "원", bg="#fff7ed", border="#fed7aa")

            if analysis_type in customer_group_forecast_types or summary_type in customer_group_summary_types:
                c5, c6, c7, c8 = st.columns(4)
                with c5:
                    _chat_metric_card("매출처수", meta.get("customer_count"), "개", bg="#eff6ff", border="#bfdbfe")
                with c6:
                    _chat_metric_card("영업사원수", meta.get("salesperson_count"), "명", bg="#eff6ff", border="#bfdbfe")
                with c7:
                    _chat_metric_card("지역수", meta.get("region_count"), "개", bg="#eff6ff", border="#bfdbfe")
                with c8:
                    _chat_metric_card("분석월수", meta.get("month_count"), "개월", bg="#f5f3ff", border="#ddd6fe")
                _chat_metric_card("자료원", source_label, "", bg="#f8fafc", border="#dbe4ee")
            else:
                c5, c6, c7, c8, c9 = st.columns(5)
                with c5:
                    _chat_metric_card("출고수량", meta.get("sum_qty"), "개", bg="#f0fdf4", border="#bbf7d0")
                with c6:
                    _chat_metric_card("품목수", meta.get("product_count"), "개", bg="#eff6ff", border="#bfdbfe")
                with c7:
                    _chat_metric_card(str(meta.get("customer_count_label") or "거래처수"), meta.get("customer_count"), "개", bg="#eff6ff", border="#bfdbfe")
                with c8:
                    _chat_metric_card("분석월수", meta.get("month_count"), "개월", bg="#f5f3ff", border="#ddd6fe")
                with c9:
                    _chat_metric_card("자료원", source_label, "", bg="#f8fafc", border="#dbe4ee")
        else:
            st.markdown("### 매출추세요약")

            c1, c2, c3, c4 = st.columns(4)
            with c1:
                _chat_metric_card("총매출액", meta.get("sum_sales_amt"), "원", bg="#f8fafc", border="#dbe4ee")
            with c2:
                _chat_metric_card("매출공급가액", meta.get("sum_supply_amt"), "원", bg="#f8fafc", border="#dbe4ee")
            with c3:
                _chat_metric_card("매출세액", meta.get("sum_tax_amt"), "원", bg="#f8fafc", border="#dbe4ee")
            with c4:
                _chat_metric_card("출고수량", meta.get("sum_qty"), "개", bg="#f0fdf4", border="#bbf7d0")

            c5, c6, c7, c8 = st.columns(4)
            with c5:
                _chat_metric_card("품목수", meta.get("product_count"), "개", bg="#eff6ff", border="#bfdbfe")
            with c6:
                _chat_metric_card(str(meta.get("customer_count_label") or "거래처수"), meta.get("customer_count"), "개", bg="#eff6ff", border="#bfdbfe")
            with c7:
                _chat_metric_card("분석월수", meta.get("month_count"), "개월", bg="#f5f3ff", border="#ddd6fe")
            with c8:
                _chat_metric_card("자료원", source_label, "", bg="#f8fafc", border="#dbe4ee")

            st.markdown("### 당월 진행 요약")

            p1, p2, p3, p4, p5, p6 = st.columns(6)
            with p1:
                _chat_metric_card("완료월수", meta.get("completed_month_count"), "개월", bg="#f5f3ff", border="#ddd6fe")
            with p2:
                _chat_metric_card("완료월평균매출", meta.get("avg_completed_month_sales_amt"), "원", bg="#f8fafc", border="#dbe4ee")
            with p3:
                _chat_metric_card("당월 현재매출", meta.get("sum_current_month_sales_amt"), "원", bg="#f8fafc", border="#dbe4ee")
            with p4:
                _chat_metric_card("당월 예상매출", meta.get("sum_current_month_expected_amt"), "원", bg="#fff7ed", border="#fed7aa")
            with p5:
                _chat_metric_card("당월 잔여예상", meta.get("sum_current_month_remaining_expected_amt"), "원", bg="#fff7ed", border="#fed7aa")
            with p6:
                _chat_metric_card("당월 진척률", current_progress, "%", bg="#f0fdf4", border="#bbf7d0", decimals=2)

        _render_chat_count_card_group(
            "추세판정별 매출처수" if (analysis_type in customer_group_forecast_types or summary_type in customer_group_summary_types) else "추세판정별 제품수",
            meta.get("trend_judge_counts") or {},
            ["증가", "감소", "안정", "반품주의", "신규/증가", "자료부족", "미분류"],
            _chat_color_for_trend,
        )
        _render_chat_count_card_group(
            "예상등급별 매출처수" if (analysis_type in customer_group_forecast_types or summary_type in customer_group_summary_types) else "예상등급별 제품수",
            meta.get("forecast_grade_counts") or {},
            ["상승예상", "감소예상", "안정예상", "신규확인", "반품주의", "자료부족", "미분류"],
            _chat_color_for_forecast,
        )
        return

# DataFrame이 포함된 payload를 JSON 직렬화 가능하도록 변환한다.
# - payload 내 df/df_display/data/records/meta(df)에서 DataFrame을 찾아서,
#   컬럼명과 데이터를 JSON 직렬화 가능한 형태로 변환한다.
# - 이 함수는 채팅 히스토리에 저장하기 전에 호출하는 것을 권장한다 (실제 렌더링용 payload에는 DataFrame을 유지하는 것이 좋음).
# - 이 함수는 payload를 직접 수정한다 (in-place).
# - DataFrame이 없는 경우나, JSON 직렬화가 이미 가능한 경우에는 payload를 그대로 유지한다.
def _json_safe_finite_number(value: Any) -> int | float | None:
    """Convert scalar summary facts without allowing NaN into persisted history."""
    try:
        if value is None:
            return None
        if hasattr(value, "item") and not isinstance(value, (str, bytes)):
            value = value.item()
        number = float(value)
        if not math.isfinite(number):
            return None
        return int(number) if number.is_integer() else number
    except (TypeError, ValueError, OverflowError):
        return None


def _json_safe_table_value(value: Any) -> Any:
    """Convert a table cell for persisted history without manufacturing zeroes."""
    try:
        if hasattr(value, "item") and not isinstance(value, (str, bytes)):
            value = value.item()
    except Exception:
        pass
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    try:
        if pd.isna(value):
            return None
    except Exception:
        pass
    try:
        json.dumps(value, ensure_ascii=False)
        return value
    except (TypeError, ValueError):
        return str(value)


def _json_safe_table_records(df: pd.DataFrame) -> list[Dict[str, Any]]:
    if not isinstance(df, pd.DataFrame):
        return []
    return [
        {str(column): _json_safe_table_value(value) for column, value in row.items()}
        for row in df.to_dict(orient="records")
    ]


def _preserve_product_summary_facts(meta: Dict[str, Any], action_name: Any) -> Dict[str, Any]:
    """Persist bounded product-flow/inventory facts per message, never from a display slice."""
    action = str(action_name or "").strip()
    out = dict(meta or {})
    if "제품재고" in action:
        keys = (
            "sum_carry_qty", "sum_in_qty", "sum_out_qty", "sum_stock_qty",
            "sum_stock_amt", "sum_insu_amt",
        )
        nested_key = "inventory_summary"
    elif "제품수불" in action:
        keys = ("carry_qty", "in_qty", "out_qty", "stock_qty")
        nested_key = "flow_summary"
    else:
        return out

    nested = out.get(nested_key)
    nested = dict(nested) if isinstance(nested, dict) else {}
    for key in keys:
        value = _json_safe_finite_number(out.get(key))
        if value is None:
            value = _json_safe_finite_number(nested.get(key))
        if value is not None:
            out[key] = value
            nested[key] = value
    if nested:
        out[nested_key] = nested
    return out


def _ensure_table_json_safe(payload: Dict[str, Any]) -> None:
    """테이블 payload가 JSON 직렬화 가능하도록 meta(df, columns)를 보장하고 DF 객체를 제거한다."""
    try:
        if payload.get("type") != "table":
            return
        df_ui = _pick_df_from_payload(payload)
        if not isinstance(df_ui, pd.DataFrame):
            return

        df_ui = _drop_sensitive_columns(df_ui)

        meta = _preserve_product_summary_facts(
            dict(payload.get("meta") or {}),
            payload.get("action") or payload.get("title"),
        )
        meta["columns"] = list(df_ui.columns)
        meta["df"] = _json_safe_table_records(df_ui)
        meta.setdefault("row_count", int(len(df_ui)))
        payload["meta"] = meta

        for k in ("df", "df_display", "data"):
            if isinstance(payload.get(k), pd.DataFrame):
                payload.pop(k, None)
    except Exception:
        log.exception("[chat] ensure table json-safe failed")

# ---------------------------------------------------------------------
# 렌더 타겟(이번 턴 답변 아래 컨테이너 등)
# - NLQ/백엔드 푸시가 발생해도 표/버블이 화면 상단으로 튀지 않게,
#   '지정된 컨테이너' 안에서 렌더하도록 한다.
# - Streamlit DeltaGenerator(컨테이너)는 런타임 객체이므로,
#   메인(UI)에서 매 rerun마다 1회 set_chat_render_target(...) 해주는 것을 권장.
# ---------------------------------------------------------------------
_CHAT_RENDER_TARGET = None  # type: ignore

def set_chat_render_target(area: Any) -> None:
    """채팅/테이블 즉시렌더의 출력 위치를 지정한다."""
    global _CHAT_RENDER_TARGET
    _CHAT_RENDER_TARGET = area

def clear_chat_render_target() -> None:
    global _CHAT_RENDER_TARGET
    _CHAT_RENDER_TARGET = None

# ---------------------------------------------------------------------
# DataFrame 안전 선택 유틸
# - pandas.DataFrame는 bool 문맥에서 ValueError를 발생시키므로
#   'A or B' 같은 표현을 쓰지 말고 타입 체크로 선택한다.
# ---------------------------------------------------------------------
def _pick_df(payload: dict, prefer=("df_display", "df")):
    for k in prefer:
        v = payload.get(k)
        if isinstance(v, pd.DataFrame):
            return v
    return None

# ---------------------------------------------------------------------
# Backward/Forward compatibility
# - sims_panel.py / chat_bridge.py가 import 하는 이름을 보장한다.
# ---------------------------------------------------------------------

# SIMS LLM 컨텍스트용 키/제한
KEY_SIMS_CTX = "__sims_ctx"
# ✅ 2번 정책(전부 보여주기): LLM 컨텍스트 JSON에 넣을 최대 행 수
# 0 이면 제한 없음. 단, 너무 큰 테이블 보호를 위해 _shrink_df_for_llm에서 HARD_CAP 적용.
# ✅ 툴콜 붙이기 전 임시 운영: LLM 컨텍스트 JSON에 넣을 최대 행 수(기본 300)
# - 너무 크게 주면 토큰 폭발(수십만 tokens) 발생
# - .env에서 SIMS_CTX_MAX_ROWS=200 처럼 조정 가능
def _get_int_env(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)).strip())
    except Exception:
        return default

SIMS_CTX_MAX_ROWS = int(os.getenv("SIMS_CTX_MAX_ROWS", "300"))  # LLM 컨텍스트 JSON에 넣을 최대 행 수

# ---------------------------------------------------------------------
# 렌더 앵커(UX)
# - SIMS 표/카드가 코드 실행 위치(상단)로 '튀는' 현상을 줄이기 위해
#   메인(UI)에서 지정한 컨테이너(anchor) 내부로 결과를 렌더링할 수 있게 한다.
# - 앵커가 없으면 기존처럼 현재 위치에 렌더링(하위호환).
# ---------------------------------------------------------------------
def _chat_display_max_rows(default: int = 200) -> int:
    return max(0, _get_int_env("SIMS_CHAT_DISPLAY_MAX_ROWS", default))


def chat_display_row_count(rows: int, *, limit: int | None = None) -> int:
    cap = _chat_display_max_rows() if limit is None else int(limit or 0)
    return min(rows, cap) if cap > 0 else rows


def _limit_chat_display_df(df: pd.DataFrame, *, limit: int | None = None) -> pd.DataFrame:
    if not isinstance(df, pd.DataFrame):
        return df

    return df.head(chat_display_row_count(len(df), limit=limit)).copy()


_STOCK_DISPLAY_VALUE_COLS = (
    "재고기준",
    "수요예상기준",
    "분석자료원",
    "현재고원천",
)

_DISPLAY_PLACEHOLDER_STRINGS = {
    "",
    "None",
    "none",
    "NONE",
    "nan",
    "NaN",
    "NAN",
    "<NA>",
    "NaT",
    "NULL",
    "null",
}


def _is_actual_missing_value(value: Any) -> bool:
    if value is None:
        return True
    try:
        return bool(pd.isna(value))
    except Exception:
        return False


def _is_display_placeholder_value(value: Any) -> bool:
    if _is_actual_missing_value(value):
        return True
    return isinstance(value, str) and value.strip() in _DISPLAY_PLACEHOLDER_STRINGS


def _series_actual_non_null_count(series: pd.Series) -> int:
    try:
        return int(series.astype("object").map(lambda v: not _is_actual_missing_value(v)).sum())
    except Exception:
        return 0


def _series_actual_null_count(series: pd.Series) -> int:
    try:
        return int(series.astype("object").map(_is_actual_missing_value).sum())
    except Exception:
        return 0


def _first_value_type_name(series: pd.Series) -> str:
    try:
        if series.empty:
            return ""
        return type(series.iloc[0]).__name__
    except Exception:
        return ""


def _aligned_full_series_for_display(full_df: pd.DataFrame, display_df: pd.DataFrame, col: str) -> pd.Series | None:
    if not isinstance(full_df, pd.DataFrame) or not isinstance(display_df, pd.DataFrame):
        return None
    if col not in full_df.columns:
        return None

    try:
        if len(display_df) == 0:
            return pd.Series(dtype="object", index=display_df.index)
        if display_df.index.isin(full_df.index).all():
            aligned = full_df.loc[display_df.index, col]
            aligned.index = display_df.index
            return aligned
    except Exception:
        pass

    try:
        if len(full_df) == len(display_df):
            return pd.Series(full_df[col].to_numpy(), index=display_df.index)
    except Exception:
        pass

    return None


def _insert_display_column_like_full_order(
    display_df: pd.DataFrame,
    full_df: pd.DataFrame,
    col: str,
    values: pd.Series,
) -> None:
    try:
        full_pos = list(full_df.columns).index(col)
    except Exception:
        full_pos = len(display_df.columns)
    insert_at = min(max(full_pos, 0), len(display_df.columns))
    if col in display_df.columns:
        display_df[col] = values
    else:
        display_df.insert(insert_at, col, values)


def _restore_display_fields_from_full_df(
    display_df: pd.DataFrame,
    full_df: pd.DataFrame,
    *,
    action: Any = "",
    stage: str = "",
) -> pd.DataFrame:
    """Restore display-only business labels from the full export df by row index/order."""
    if not isinstance(display_df, pd.DataFrame) or not isinstance(full_df, pd.DataFrame):
        return display_df

    out = display_df.copy()
    for col in _STOCK_DISPLAY_VALUE_COLS:
        full_present = col in full_df.columns
        display_present_before = col in out.columns
        if not full_present:
            continue

        aligned = _aligned_full_series_for_display(full_df, out, col)
        if aligned is None:
            continue

        restored_count = 0
        inserted = False
        if not display_present_before:
            if _series_actual_non_null_count(aligned) > 0:
                _insert_display_column_like_full_order(out, full_df, col, aligned)
                inserted = True
                restored_count = _series_actual_non_null_count(aligned)
        else:
            current = out[col].astype("object")
            can_restore = aligned.astype("object").map(lambda v: not _is_actual_missing_value(v))
            lost_mask = current.map(_is_display_placeholder_value) & can_restore
            restored_count = int(lost_mask.sum()) if hasattr(lost_mask, "sum") else 0
            if restored_count:
                out.loc[lost_mask, col] = aligned.loc[lost_mask]

        try:
            display_series = out[col] if col in out.columns else pd.Series(dtype="object")
            log.info(
                "[sims.table.field_compare] action=%s stage=%s field=%s full_present=%s display_present=%s inserted=%s restored_count=%s full_dtype=%s display_dtype=%s full_non_null_count=%s display_non_null_count=%s full_actual_null_count=%s display_actual_null_count=%s first_full_type=%s first_display_type=%s",
                str(action or ""),
                str(stage or ""),
                col,
                bool(full_present),
                bool(display_present_before),
                bool(inserted),
                int(restored_count),
                str(full_df[col].dtype),
                str(display_series.dtype),
                _series_actual_non_null_count(full_df[col]),
                _series_actual_non_null_count(display_series),
                _series_actual_null_count(full_df[col]),
                _series_actual_null_count(display_series),
                _first_value_type_name(full_df[col]),
                _first_value_type_name(display_series),
            )
        except Exception:
            pass

    return out


def _apply_chat_display_limit_to_payload(payload: Dict[str, Any]) -> None:
    if not isinstance(payload, dict):
        return

    df_full = payload.get("df")
    df_display = payload.get("df_display")
    if not isinstance(df_display, pd.DataFrame):
        if isinstance(payload.get("data"), pd.DataFrame):
            df_display = payload.get("data")
        elif isinstance(df_full, pd.DataFrame):
            df_display = df_full

    if not isinstance(df_display, pd.DataFrame):
        return

    if isinstance(df_full, pd.DataFrame):
        df_display = _restore_display_fields_from_full_df(
            df_display,
            df_full,
            action=payload.get("action") or payload.get("title") or "",
            stage="payload.limit",
        )
    limited = _limit_chat_display_df(df_display)
    payload["df_display"] = limited
    payload["data"] = limited
    payload["columns"] = list(limited.columns)
    payload["records"] = limited.to_dict(orient="records")

    meta = payload.setdefault("meta", {})
    full_rows = int(len(df_full)) if isinstance(df_full, pd.DataFrame) else int(len(df_display))
    meta["display_row_count"] = int(len(limited))
    meta.setdefault("row_count", full_rows)
    meta.setdefault("row_count_total", full_rows)
    meta.setdefault("download_row_count", full_rows)


def set_chat_render_anchor(anchor) -> None:
    """SIMS 결과 렌더링을 고정할 컨테이너(예: st.container())를 지정."""
    try:
        st.session_state["__chat_render_anchor"] = anchor
    except Exception:
        pass


def _get_chat_render_anchor():
    try:
        return st.session_state.get("__chat_render_anchor")
    except Exception:
        return None

# ──────────────────────────────────────────────────────────────────────────────
# 내부 유틸
# ──────────────────────────────────────────────────────────────────────────────
def _sig(obj: Any) -> str:
    """푸시 중복 방지용 서명."""
    try:
        if isinstance(obj, pd.DataFrame):
            # 내용 + 컬럼명 + shape 기준
            h = hashlib.sha256()
            h.update(str(list(obj.columns)).encode("utf-8"))
            h.update(str(obj.shape).encode("utf-8"))
            # 큰 DF는 샘플만(헤더+앞 50행) 서명
            sample = obj.head(50).to_csv(index=False)
            h.update(sample.encode("utf-8"))
            return "DF:" + h.hexdigest()
        return hashlib.sha256(
            json.dumps(obj, default=str, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
    except Exception:
        return "RAW:" + hashlib.sha256(str(obj).encode("utf-8")).hexdigest()

def _shrink_df_for_llm(df: pd.DataFrame) -> pd.DataFrame:
    """
    LLM 컨텍스트용으로 DataFrame 크기를 줄인다.
    - 행 수를 SIMS_CTX_MAX_ROWS 로 제한 (0이면 무제한)
    - 문자열 값은 strip() 해서 CHAR 패딩/공백을 제거 (조인키/코드 비교 품질 향상)    
    """
    if not isinstance(df, pd.DataFrame):
        return df

    out = df
    try:
        # 문자열 패딩 제거 (원본 DF를 건드리지 않도록 copy)
        obj_cols = [c for c in out.columns if out[c].dtype == "object"]
        if obj_cols:
            out = out.copy()
            for c in obj_cols:
                out[c] = out[c].map(lambda x: x.strip() if isinstance(x, str) else x)
    except Exception:
        # 어떤 문제가 나도 원본 df는 그대로 반환
        out = df

    try:
        max_rows = int(SIMS_CTX_MAX_ROWS or 0)
        if max_rows > 0 and len(out) > max_rows:
            out = out.head(max_rows)
    except Exception:
        pass

    return out

# SIMS 뷰 함수가 반환한 결과가 '최종 결과'인지 판정하는 함수
# - SIMS 패널에서 사용하는 표 구조(df/df_display/records+columns)가 있으면 최종 결과로 간주한다.
# - SIMS 패널에서 명시적으로 is_final=True 를 줄 수도 있다.
# - 최종 결과가 아니면, 예를 들어 "중간 결과"나 "진행 상황" 같은 것으로 간주할 수 있다.
def _is_final_result(result: Any) -> bool:
    """
    SIMS 뷰 함수가 반환한 값이 '최종 결과'인지 판정.
    - df / df_display / records 를 포함한 dict나 DataFrame이면 최종 결과로 간주.
    """
    if result is None:
        return False

    # 순수 DataFrame 은 최종 결과
    if isinstance(result, pd.DataFrame):
        return True

    if isinstance(result, dict):
        # 뷰에서 명시적으로 is_final=True 를 줄 수도 있음
        if result.get("is_final") is True:
            return True

        # SIMS 패널에서 사용하는 표 구조라면 최종 결과로 본다
        if (
            isinstance(result.get("df"), pd.DataFrame)
            or isinstance(result.get("df_display"), pd.DataFrame)
            or ("records" in result and "columns" in result)
        ):
            return True

    return False

# SIMS 뷰 함수가 반환한 결과를 채팅 컨텍스트에 올릴 표준 payload로 변환하는 함수
# - SIMS 패널에서 사용하는 표 구조(df/df_display/records+columns)가 있으면, 이를 활용해서 "type":"table" payload로 래핑한다.
# - 그렇지 않으면, "type":"object" payload로 래핑한다.
def _normalize_result_for_chat(result: Any) -> Dict[str, Any]:
    """
    채팅 컨텍스트에 올릴 표준 payload로 변환.
    반환 스키마:
      {"type":"table|text|object", "title":str, "data":..., "meta":{...}}
    """
    if isinstance(result, dict) and is_tableless_result(result, result.get('meta') or {}):
        payload = without_result_table(result)
        message = tableless_user_message({**payload, 'data': payload.get('data') if isinstance(payload.get('data'), str) else ''})
        payload.update(type='text', data=message, message=message, content=message)
        return payload

    # Product-information history/current payloads are re-authorized here so
    # an older stored full payload cannot bypass the current viewer projection.
    if isinstance(result, dict) and str(result.get("action") or result.get("title") or "").strip() == "제품정보 조회":
        from app.services.snapshot_product_information_service import (
            project_product_information_payload_for_viewer,
        )

        result = project_product_information_payload_for_viewer(result)

    # 0) SIMS 패널 payload(dict)에 df/df_display/records가 있는 경우 우선 처리
    if isinstance(result, dict) and (
        isinstance(result.get("df"), pd.DataFrame)
        or isinstance(result.get("df_display"), pd.DataFrame)
        or ("records" in result and "columns" in result)
    ):
        payload = dict(result)  # 원본 보존
        title = payload.get("title") or payload.get("action") or "SSAI 결과"

        df_disp = payload.get("df_display")
        df_full = payload.get("df")

        # 1) df_full 확보: df_display, records/columns 에서 재구성
        if not isinstance(df_full, pd.DataFrame):
            if isinstance(df_disp, pd.DataFrame):
                df_full = df_disp
            else:
                records = payload.get("records")
                cols = payload.get("columns")
                if isinstance(records, list) and records:
                    try:
                        if isinstance(cols, list) and cols:
                            df_full = pd.DataFrame(records, columns=cols)
                        else:
                            df_full = pd.DataFrame.from_records(records)
                    except Exception:
                        df_full = None

        # 2) DataFrame 이 있다면 df/df_display 를 유지하면서 table payload 로 래핑
        if isinstance(df_full, pd.DataFrame):
            df_full = _drop_sensitive_columns(df_full)
            if isinstance(df_disp, pd.DataFrame):
                df_disp = _drop_sensitive_columns(df_disp)

            if not isinstance(df_disp, pd.DataFrame) or df_disp.empty:
                df_disp = df_full
            else:
                df_disp = _restore_display_fields_from_full_df(
                    df_disp,
                    pd.DataFrame(df_full, copy=False) if str(payload.get("action") or title).strip() == "병원발주계산" else df_full,
                    action=payload.get("action") or title,
                    stage="normalize_result",
                )
            df_disp = _limit_chat_display_df(df_disp)

            sample_df = df_disp
            if SIMS_CTX_MAX_ROWS and len(sample_df) > SIMS_CTX_MAX_ROWS:
                sample_df = sample_df.head(SIMS_CTX_MAX_ROWS)

            meta = payload.get("meta") or {}
            payload["type"] = "table"
            payload["title"] = title
            payload["data"] = df_disp
            payload["meta"] = meta
            payload["df"] = df_full          # ★ 컨텍스트용으로 계속 유지
            payload["df_display"] = df_disp  # ★ 화면/컨텍스트 공용

            try:
                row_count = int(payload.get("count") or len(df_full))
            except Exception:
                row_count = len(df_full)
            meta.setdefault("row_count", row_count)
            meta["display_row_count"] = int(len(df_disp))
            meta.setdefault("row_count_total", row_count)
            meta.setdefault("download_row_count", row_count)
            meta.setdefault("columns", [str(c) for c in sample_df.columns])
            meta.setdefault("source", "SIMS")
            if payload.get("action"):
                meta.setdefault("action", payload.get("action"))

            return payload

        # 3) DataFrame 을 만들지 못하면 그냥 객체로 래핑
        meta = payload.get("meta") or {}
        payload["meta"] = meta
        return {
            "type": "object",
            "title": title,
            "data": payload,
            "meta": meta,
        }

    # 1) 이미 래핑된 형식
    if isinstance(result, dict) and "data" in result:
        payload = dict(result)
        payload.setdefault("type", "object")
        payload.setdefault("title", payload.get("action") or "SSAI 결과")
        payload.setdefault("meta", {})
        return payload

    # 2) 기타 단순 타입들
    if isinstance(result, str):
        return {"type": "text", "title": "결과", "data": result, "meta": {}}
    if isinstance(result, (int, float, bool)):
        return {"type": "text", "title": "값", "data": str(result), "meta": {}}

    # 마지막 fallback
    return {"type": "object", "title": "객체", "data": result, "meta": {}}


# ---------------------------------------------------------------------
# LLM 분석 전용 컨텍스트 builder
# ---------------------------------------------------------------------
def _llm_json_safe_value(v: Any) -> Any:
    """LLM 분석 컨텍스트용 JSON-safe 값 변환."""
    try:
        if v is None:
            return None
        if isinstance(v, float) and pd.isna(v):
            return None
        if not isinstance(v, (list, dict, tuple, set)) and pd.isna(v):
            return None
    except Exception:
        pass

    if isinstance(v, str):
        return v.strip()
    if isinstance(v, (int, float, bool)):
        return v

    try:
        if hasattr(v, "item"):
            return v.item()
    except Exception:
        pass

    try:
        return str(v).strip()
    except Exception:
        return None


def _llm_num_series(df: pd.DataFrame, col: str) -> pd.Series:
    """문자/콤마/단위가 섞인 숫자 컬럼을 float Series로 변환."""
    if not isinstance(df, pd.DataFrame) or col not in df.columns:
        return pd.Series([0.0] * (len(df) if isinstance(df, pd.DataFrame) else 0), dtype="float64")

    return df[col].map(lambda x: _chat_parse_num(x) or 0.0)


def _llm_records_from_df(
    df: pd.DataFrame,
    cols: List[str],
    limit: int = 30,
) -> List[Dict[str, Any]]:
    """LLM 분석용 record 추출. 지정 컬럼만, 지정 건수만."""
    if not isinstance(df, pd.DataFrame) or df.empty:
        return []

    use_cols = [c for c in cols if c in df.columns]
    if not use_cols:
        use_cols = list(df.columns[:20])

    out: List[Dict[str, Any]] = []
    try:
        for _, row in df[use_cols].head(limit).iterrows():
            out.append({c: _llm_json_safe_value(row.get(c)) for c in use_cols})
    except Exception:
        return []

    return out


def _llm_value_counts(df: pd.DataFrame, col: str, limit: int = 50) -> Dict[str, int]:
    if not isinstance(df, pd.DataFrame) or col not in df.columns:
        return {}

    try:
        s = df[col].dropna().astype(str).str.strip()
        s = s[s != ""]
        return {str(k): int(v) for k, v in s.value_counts().head(limit).to_dict().items()}
    except Exception:
        return {}

# LLM 분석 컨텍스트용 숫자 변환 함수
# - 문자열에 섞인 콤마/단위 제거 후 숫자로 변환. 변환 불가하면 0으로 처리.
# - LLM 분석에서 숫자 집계/비교를 할 때, 원본 문자열이 섞여 있으면 품질이 떨어질 수 있으므로, 최대한 숫자 형태로 변환해서 제공한다.
# - 예외가 나도 0으로 처리해서 분석이 중단되지 않도록 한다.
def _analysis_to_num(sr: pd.Series) -> pd.Series:
    """분석 컨텍스트 집계용 숫자 변환."""
    try:
        return pd.to_numeric(
            sr.astype(str).str.replace(",", "", regex=False),
            errors="coerce",
        ).fillna(0)
    except Exception:
        return pd.Series([0] * len(sr), index=sr.index)


def _analysis_safe_text(v: Any) -> str:
    try:
        if pd.isna(v):
            return ""
    except Exception:
        pass
    s = str(v or "").strip()
    if s in {"None", "nan", "NaN", "<NA>", "NaT"}:
        return ""
    return s


def _df_top_records(
    df: pd.DataFrame,
    *,
    sort_col: str,
    cols: list[str],
    n: int = 10,
    ascending: bool = False,
) -> list[dict]:
    """LLM 컨텍스트용 TOP 목록 생성."""
    if not isinstance(df, pd.DataFrame) or df.empty or sort_col not in df.columns:
        return []

    use_cols = [c for c in cols if c in df.columns]
    if sort_col not in use_cols:
        use_cols.append(sort_col)

    tmp = df.copy()
    tmp[sort_col] = _analysis_to_num(tmp[sort_col])

    try:
        tmp = tmp.sort_values(sort_col, ascending=ascending).head(n)
    except Exception:
        tmp = tmp.head(n)

    out = []
    for _, row in tmp[use_cols].iterrows():
        rec = {}
        for c in use_cols:
            v = row.get(c)
            if isinstance(v, (int, float)):
                rec[c] = float(v)
            else:
                rec[c] = _analysis_safe_text(v)
        out.append(rec)

    return out


def _group_summary_records(
    df: pd.DataFrame,
    *,
    group_col: str,
    numeric_cols: list[str],
    n: int = 10,
    sort_col: str | None = None,
) -> list[dict]:
    """제조사/제품그룹/등급별 전체 집계 생성."""
    if not isinstance(df, pd.DataFrame) or df.empty or group_col not in df.columns:
        return []

    tmp = df.copy()
    tmp[group_col] = tmp[group_col].map(_analysis_safe_text).replace("", "미지정")

    agg_dict = {}
    for c in numeric_cols:
        if c in tmp.columns:
            tmp[c] = _analysis_to_num(tmp[c])
            agg_dict[c] = "sum"

    if not agg_dict:
        grouped = tmp.groupby(group_col, dropna=False).size().reset_index(name="건수")
    else:
        grouped = tmp.groupby(group_col, dropna=False).agg(agg_dict).reset_index()
        grouped.insert(1, "건수", tmp.groupby(group_col, dropna=False).size().values)

    sort_target = sort_col if sort_col in grouped.columns else None
    if sort_target:
        grouped = grouped.sort_values(sort_target, ascending=False)
    elif "건수" in grouped.columns:
        grouped = grouped.sort_values("건수", ascending=False)

    grouped = grouped.head(n)

    out = []
    for _, row in grouped.iterrows():
        rec = {}
        for c in grouped.columns:
            v = row.get(c)
            if isinstance(v, (int, float)):
                rec[c] = float(v)
            else:
                rec[c] = _analysis_safe_text(v)
        out.append(rec)

    return out

# 품목별 재고부족현황 분석 컨텍스트 빌더
# - 원본 df에서 전체 집계 + 등급분포 + 위험품목 상세 샘플을 추출해서 LLM 분석 컨텍스트로 만든다.
# - 화면용 styled table과는 분리해서, LLM에는 필요한 정보만 JSON-safe하게 제공한다.
def _build_stock_shortage_analysis_ctx(
    base_df: pd.DataFrame,
    *,
    action_name: str,
    params: Dict[str, Any],
    meta: Dict[str, Any],
) -> Dict[str, Any]:
    """
    품목별 재고부족현황 전용 LLM 분석 컨텍스트.

    원칙:
    - 화면용 styled table과 분리
    - 전체 원본 df 기준으로 집계
    - LLM에는 전체 원본 974x97을 그대로 주지 않고,
      전체 집계 + 등급분포 + 위험품목 상세 샘플을 제공
    """
    df = base_df if isinstance(base_df, pd.DataFrame) else pd.DataFrame()
    if df.empty:
        return {}

    row_count = int(len(df))
    col_count = int(len(df.columns))
    profile = build_sims_analysis_profile(
        action_name,
        params=params,
        meta=meta,
        columns=list(df.columns),
    )
    safe_params = sanitize_llm_mapping(params, profile=profile)
    safe_meta = sanitize_llm_mapping(meta, profile=profile)
    query_scope_summary = build_query_scope_summary(
        params=safe_params if isinstance(safe_params, dict) else {},
        meta=safe_meta if isinstance(safe_meta, dict) else {},
        profile=profile,
    )
    product_cols = [
        "순번",
        "제품코드",
        "제품명",
        "규격",
        "제조사명",
        "제품그룹명",
        "제품구분명",
        "제품분류명",
        "재고기준",
        "현재재고수량",
        "현재재고금액",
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
        "예상등급",
        "추세판정",
    ]

    sum_current_stock_qty = float(_llm_num_series(df, "현재재고수량").sum())
    sum_current_stock_amt = float(_llm_num_series(df, "현재재고금액").sum())
    sum_shortage_1m_qty = float(_llm_num_series(df, "1개월부족수량").sum())
    sum_shortage_2m_qty = float(_llm_num_series(df, "2개월부족수량").sum())
    sum_shortage_3m_qty = float(_llm_num_series(df, "3개월부족수량").sum())

    shortage_grade_counts = (
        meta.get("shortage_grade_counts")
        if isinstance(meta.get("shortage_grade_counts"), dict)
        else _llm_value_counts(df, "부족등급")
    )
    forecast_grade_counts = (
        meta.get("forecast_grade_counts")
        if isinstance(meta.get("forecast_grade_counts"), dict)
        else _llm_value_counts(df, "예상등급")
    )
    trend_judge_counts = (
        meta.get("trend_judge_counts")
        if isinstance(meta.get("trend_judge_counts"), dict)
        else _llm_value_counts(df, "추세판정")
    )

    shortage_grades = {
        "재고없음",
        "1개월내 부족",
        "2개월내 부족",
        "2개월내 부족주의",
        "3개월내 부족",
        "3개월내 부족주의",
    }

    shortage_item_count = 0
    if "부족등급" in df.columns:
        try:
            shortage_item_count = int(
                df["부족등급"].astype(str).str.strip().isin(shortage_grades).sum()
            )
        except Exception:
            shortage_item_count = 0

    work = df.copy()
    grade_priority = {
        "재고없음": 1,
        "1개월내 부족": 2,
        "2개월내 부족": 3,
        "2개월내 부족주의": 4,
        "3개월내 부족": 5,
        "3개월내 부족주의": 6,
        "수요관찰": 7,
        "재고없음/수요없음": 8,
        "정상": 99,
    }

    if "부족등급" in work.columns:
        work["_llm_risk_priority"] = work["부족등급"].map(
            lambda x: grade_priority.get(str(x or "").strip(), 90)
        )
    else:
        work["_llm_risk_priority"] = 90

    work["_llm_shortage_3m"] = _llm_num_series(work, "3개월부족수량")
    work["_llm_shortage_1m"] = _llm_num_series(work, "1개월부족수량")
    work["_llm_negative_stock"] = _llm_num_series(work, "현재재고수량").map(
        lambda x: abs(x) if x < 0 else 0
    )

    try:
        work = work.sort_values(
            by=[
                "_llm_risk_priority",
                "_llm_shortage_3m",
                "_llm_shortage_1m",
                "_llm_negative_stock",
            ],
            ascending=[True, False, False, False],
        )
    except Exception:
        pass

    risk_work = work.drop(
        columns=[
            "_llm_risk_priority",
            "_llm_shortage_3m",
            "_llm_shortage_1m",
            "_llm_negative_stock",
        ],
        errors="ignore",
    )

    risk_products_top = _llm_records_from_df(risk_work, product_cols, limit=50)

    grade_samples: Dict[str, List[Dict[str, Any]]] = {}
    if "부족등급" in df.columns:
        for grade in [
            "재고없음",
            "1개월내 부족",
            "2개월내 부족",
            "3개월내 부족",
            "3개월내 부족주의",
            "수요관찰",
            "정상",
            "재고없음/수요없음",
        ]:
            try:
                sub = df[df["부족등급"].astype(str).str.strip() == grade]
                if not sub.empty:
                    grade_samples[grade] = _llm_records_from_df(sub, product_cols, limit=8)
            except Exception:
                pass

    # 재고 기준/테이블 힌트 정리
    # LLM이 source_mode=auto만 보고 Rddbc220 같은 테이블명을 추정하지 않도록 명시한다.
    stock_mode_raw = (
        params.get("stock_mode")
        or meta.get("stock_mode")
        or meta.get("stock_label")
        or ""
    )
    stock_mode_text = str(stock_mode_raw or "").strip().lower()

    if stock_mode_text in {"real", "실재고", "actual"}:
        stock_basis_label = "실재고 기준"
        source_table_hint = "Rddbc210"
        source_table_label = "실재고월집계(Rddbc210)"
    elif stock_mode_text in {"book", "장부재고", "ledger"}:
        stock_basis_label = "장부재고 기준"
        source_table_hint = "Rddbc220"
        source_table_label = "장부재고월집계(Rddbc220)"
    else:
        stock_basis_label = str(meta.get("stock_label") or stock_mode_raw or "재고 기준 미확정")
        source_table_hint = ""
        source_table_label = ""

    # 재고 기준/테이블 힌트 정리
    # LLM이 source_mode=auto만 보고 Rddbc220 같은 테이블명을 추정하지 않도록 명시한다.
    stock_mode_raw = (
        params.get("stock_mode")
        or meta.get("stock_mode")
        or meta.get("stock_label")
        or ""
    )
    stock_mode_text = str(stock_mode_raw or "").strip().lower()

    if stock_mode_text in {"real", "실재고", "actual"}:
        stock_basis_label = "실재고 기준"
        source_table_hint = "Rddbc210"
        source_table_label = "실재고월집계(Rddbc210)"
    elif stock_mode_text in {"book", "장부재고", "ledger"}:
        stock_basis_label = "장부재고 기준"
        source_table_hint = "Rddbc220"
        source_table_label = "장부재고월집계(Rddbc220)"
    else:
        stock_basis_label = str(meta.get("stock_label") or stock_mode_raw or "재고 기준 미확정")
        source_table_hint = ""
        source_table_label = ""

    summary = {
        "product_count": int(meta.get("product_count") or row_count),
        "shortage_item_count": int(meta.get("shortage_item_count") or shortage_item_count),
        "sum_current_stock_qty": _llm_json_safe_value(meta.get("sum_current_stock_qty") or sum_current_stock_qty),
        "sum_current_stock_amt": _llm_json_safe_value(meta.get("sum_current_stock_amt") or sum_current_stock_amt),
        "sum_shortage_1m_qty": _llm_json_safe_value(meta.get("sum_shortage_1m_qty") or sum_shortage_1m_qty),
        "sum_shortage_2m_qty": _llm_json_safe_value(meta.get("sum_shortage_2m_qty") or sum_shortage_2m_qty),
        "sum_shortage_3m_qty": _llm_json_safe_value(meta.get("sum_shortage_3m_qty") or sum_shortage_3m_qty),
        "stock_label": meta.get("stock_label") or meta.get("stock_mode") or params.get("stock_mode"),

        # 추가적으로 meta에서 summary로 옮겨 담는 값들 (LLM 분석에서 summary를 우선 참고하도록)
        "stock_mode": stock_mode_raw,
        "stock_basis_label": stock_basis_label,
        "source_table": source_table_hint,
        "source_table_label": source_table_label,

    }

    # ------------------------------------------------------------
    # 전체 원본 DataFrame 기준 추가 집계
    # LLM이 대표 샘플만 보지 않고 전체표 구조를 파악하도록 보강한다.
    # ------------------------------------------------------------
    whole_numeric_cols = [
        "현재재고수량",
        "현재재고금액",
        "1개월부족수량",
        "2개월부족수량",
        "3개월부족수량",
        "월평균출고수량",
        "최근3개월평균수량",
        "최근6개월평균수량",
        "재고커버월수",
    ]

    main_cols = [
        "제품코드",
        "제품명",
        "규격",
        "제조사명",
        "제품그룹명",
        "제품구분명",
        "제품분류명",
        "현재재고수량",
        "현재재고금액",
        "월평균출고수량",
        "1개월부족수량",
        "2개월부족수량",
        "3개월부족수량",
        "부족등급",
        "예상등급",
        "추세판정",
    ]

    whole_table_profile = {
        "row_count": row_count,
        "column_count": col_count,
        "shortage_grade_summary": _group_summary_records(
            df,
            group_col="부족등급",
            numeric_cols=whole_numeric_cols,
            n=20,
            sort_col="건수",
        ),
        "maker_shortage_top": _group_summary_records(
            df,
            group_col="제조사명",
            numeric_cols=["1개월부족수량", "2개월부족수량", "3개월부족수량", "현재재고수량", "현재재고금액"],
            n=15,
            sort_col="1개월부족수량",
        ),
        "product_group_shortage_top": _group_summary_records(
            df,
            group_col="제품그룹명",
            numeric_cols=["1개월부족수량", "2개월부족수량", "3개월부족수량", "현재재고수량", "현재재고금액"],
            n=15,
            sort_col="1개월부족수량",
        ),
        "product_type_shortage_top": _group_summary_records(
            df,
            group_col="제품구분명",
            numeric_cols=["1개월부족수량", "2개월부족수량", "3개월부족수량", "현재재고수량", "현재재고금액"],
            n=15,
            sort_col="1개월부족수량",
        ),
        "negative_stock_top": _df_top_records(
            df[df["현재재고수량"].map(lambda x: float(_analysis_to_num(pd.Series([x])).iloc[0])) < 0] if "현재재고수량" in df.columns else df.iloc[0:0],
            sort_col="현재재고수량",
            cols=main_cols,
            n=15,
            ascending=True,
        ),
        "shortage_1m_top": _df_top_records(
            df,
            sort_col="1개월부족수량",
            cols=main_cols,
            n=20,
            ascending=False,
        ),
        "shortage_2m_top": _df_top_records(
            df,
            sort_col="2개월부족수량",
            cols=main_cols,
            n=15,
            ascending=False,
        ),
        "shortage_3m_top": _df_top_records(
            df,
            sort_col="3개월부족수량",
            cols=main_cols,
            n=15,
            ascending=False,
        ),
        "current_stock_amt_low_top": _df_top_records(
            df,
            sort_col="현재재고금액",
            cols=main_cols,
            n=10,
            ascending=True,
        ),
        "current_stock_amt_high_top": _df_top_records(
            df,
            sort_col="현재재고금액",
            cols=main_cols,
            n=10,
            ascending=False,
        ),
    }

    analysis_text = (
        "SIMS_ANALYSIS_CONTEXT_V1\n"
        "중요: 아래 내용은 최신 SIMS 조회 결과 1건만을 대상으로 만든 LLM 분석용 컨텍스트입니다.\n"
        "이전 대화의 표/이전 SIMS 결과는 분석 대상에서 제외하세요.\n"
        "이 컨텍스트의 summary와 *_counts는 전체 원본 DataFrame 기준 집계입니다. 샘플 데이터라고 표현하지 마세요.\n"
        f"- action: {action_name}\n"
        f"- rows: {row_count}\n"
        f"- cols: {col_count}\n"
        f"- screen_purpose: {profile.get('screen_purpose')}\n"
        f"- query_scope_summary: {query_scope_summary}\n"
        f"- analysis_focus: {', '.join(str(x) for x in (profile.get('analysis_focus') or [])[:6])}\n"
        f"- 품목수: {summary.get('product_count')}\n"
        f"- 부족품목수: {summary.get('shortage_item_count')}\n"
        f"- 현재재고수량합계: {summary.get('sum_current_stock_qty')}\n"
        f"- 1개월부족수량합계: {summary.get('sum_shortage_1m_qty')}\n"
        f"- 2개월부족수량합계: {summary.get('sum_shortage_2m_qty')}\n"
        f"- 3개월부족수량합계: {summary.get('sum_shortage_3m_qty')}\n"
        f"- 부족등급분포: {shortage_grade_counts}\n"
        f"- 재고기준: {summary.get('stock_basis_label')}\n"
        f"- 기준테이블: {summary.get('source_table_label') or '명시 안 됨'}\n"
        "답변은 전체 집계(summary/counts)를 우선 근거로 하고, 품목 설명은 risk_products_top과 grade_samples를 사용하세요.\n"
    )

    return {
        "kind": "SIMS_ANALYSIS_CONTEXT_V1",
        "analysis_target": "latest_sims_result_only",
        "analysis_key": str(uuid.uuid4()),
        "action": action_name,
        "params": safe_params,
        "row_count": row_count,
        "column_count": col_count,
        "columns": [str(c) for c in df.columns],
        "analysis_profile_id": profile.get("profile_id"),
        "screen_purpose": profile.get("screen_purpose"),
        "query_scope_summary": query_scope_summary,
        "analysis_focus": profile.get("analysis_focus") or [],
        "analysis_response_mode": profile.get("response_mode"),
        "sensitive_columns_removed": profile.get("sensitive_columns") or [],
        "meta": safe_meta,
        "summary": summary,
        "shortage_grade_counts": shortage_grade_counts,
        "forecast_grade_counts": forecast_grade_counts,
        "trend_judge_counts": trend_judge_counts,
        "risk_products_top": risk_products_top,
        "grade_samples": grade_samples,
        "whole_table_profile": whole_table_profile,

        "stock_basis_label": stock_basis_label,
        "source_table": source_table_hint,
        "source_table_label": source_table_label,

        "llm_rules": [
            "이 컨텍스트는 최신 SIMS 조회 결과 1건만 대상으로 한다.",
            "이전 표, 이전 조회 결과, 이전 답변은 분석 근거로 사용하지 않는다.",
            "summary와 whole_table_profile의 전체 집계를 우선 근거로 답한다.",
            "sample_records는 대표 목록일 수 있으므로 전체 건수/합계 판단에는 사용하지 않는다.",
            "부족등급, 예상등급, 추세판정, 현재재고수량, 부족수량을 중심으로 분석한다.",
            "내부 key 이름은 답변에 노출하지 않는다.",
        ],

        "analysis_text": analysis_text,
    }

def _sims_ctx_find_col(
    df: pd.DataFrame,
    *,
    exact: tuple[str, ...] = (),
    include_any: tuple[str, ...] = (),
    exclude_any: tuple[str, ...] = (),
    numeric_only: bool = False,
    exact_only: bool = False,
) -> str | None:
    if not isinstance(df, pd.DataFrame) or df.empty:
        return None

    cols = [str(c) for c in df.columns]

    for target in exact:
        for c in cols:
            if c.strip() == target and (not numeric_only or _sims_ctx_has_numeric_value(df[c])):
                return c

    if exact_only:
        return None

    for c in cols:
        s = c.strip()
        if include_any and not any(w in s for w in include_any):
            continue
        if exclude_any and any(w in s for w in exclude_any):
            continue
        if numeric_only and not _sims_ctx_has_numeric_value(df[c]):
            continue
        return c

    return None


def _sims_ctx_has_numeric_value(values: pd.Series) -> bool:
    if pd.api.types.is_numeric_dtype(values):
        return bool(values.notna().any())
    parsed = pd.to_numeric(
        values.astype(str).str.replace(",", "", regex=False)
        .str.replace("원", "", regex=False).str.replace("개", "", regex=False).str.strip(),
        errors="coerce",
    )
    return bool(parsed.notna().any())


def _sims_ctx_find_amount_col(df: pd.DataFrame, priority: tuple[str, ...] = ()) -> str | None:
    non_amount_parts = (
        "순번", "코드", "ID", "건수", "처수", "제품수", "품목수", "행수", "개수",
        "월수", "수량", "단가", "비율", "증감률", "율", "세액", "처명", "구분", "상태",
    )
    eligible = [
        col for col in df.columns
        if not any(part in str(col).strip() for part in non_amount_parts)
        and any(part in str(col).strip() for part in ("금액", "가액", "매출", "매입", "손익", "기여"))
    ]
    if not eligible:
        return None
    amounts = df.loc[:, eligible]
    return _sims_ctx_find_col(
        amounts,
        exact=(*priority, "합계금액", "총매출액", "매출합계", "매출금액",
               "출고금액", "입고금액", "공급가액", "입고공급가액", "출고공급가액"),
        include_any=("금액", "가액", "매출", "매입", "손익", "기여"),
        numeric_only=True,
    )


def _sims_ctx_num_series(df: pd.DataFrame, col: str | None) -> pd.Series:
    if not col or col not in df.columns:
        return pd.Series([0] * len(df), index=df.index, dtype="float64")

    s = df[col]

    if pd.api.types.is_numeric_dtype(s):
        return pd.to_numeric(s, errors="coerce").fillna(0)

    return pd.to_numeric(
        s.astype(str)
        .str.replace(",", "", regex=False)
        .str.replace("원", "", regex=False)
        .str.replace("개", "", regex=False)
        .str.strip(),
        errors="coerce",
    ).fillna(0)


def _sims_ctx_to_records(df: pd.DataFrame, limit: int = 20) -> list[dict]:
    if not isinstance(df, pd.DataFrame) or df.empty:
        return []

    out = df.head(limit).copy()

    for col in out.columns:
        try:
            if pd.api.types.is_float_dtype(out[col]):
                out[col] = out[col].round(2)
        except Exception:
            pass

    out = out.where(pd.notna(out), None)
    return out.to_dict(orient="records")

# SIMS 분석 컨텍스트의 업무 용어 보정
# - LLM이 출고/매출/입고/매입 같은 용어를 정확히 구분해서 쓰도록 유도하기 위한 보정값을 제공한다.
def _sims_business_terms(action_name: str, columns: Any = ()) -> dict:
    """
    LLM 분석 컨텍스트 업무 용어 보정.
    내부 key 이름은 sales_*를 유지하더라도, 답변 용어는 action에 맞게 쓰게 한다.
    """
    action = str(action_name or "")

    if action == "발주 계산":
        return {
            "flow_label": "발주 계산", "amount_label": "발주금액(부가세포함)",
            "vendor_label": "발주처", "qty_label": "실제 발주수량",
            "amount_priority": ("발주금액(부가세포함)",),
            "avoid_words": ["반품공급가액", "확정 발주금액"],
            "preferred_words": ["추천 발주수량", "실제 발주수량", "단가 미확정", "금액 부분합"],
        }

    if action == "제품정보 조회":
        try:
            labels = {str(column) for column in columns}
        except TypeError:
            labels = set()
        cost_metrics = [
            column
            for column in ("추정단위손익", "추정손익률", "추정기여금액")
            if column in labels
        ]
        return {
            "flow_label": "제품 통계", "amount_label": cost_metrics[-1] if cost_metrics else "제품수",
            "vendor_label": "제약사", "qty_label": "최근 3개월 출고수량",
            "amount_priority": tuple(reversed(cost_metrics)),
            "avoid_words": ["매출 상위", "매출액", "매출실적", "인기 제품", "확정손익"],
            "preferred_words": ["출고빈도등급", "품목손익등급", "품목기여등급", *cost_metrics, "자료 부족"],
        }

    if action == "현재고 조회":
        labels = {str(column) for column in columns}
        return {
            "flow_label": "현재고", "amount_label": "보험금액" if "보험금액" in labels else "재고금액",
            "vendor_label": "제조사", "qty_label": "재고수량",
            "avoid_words": ["매출액", "매입원가"],
            "preferred_words": ["재고수량", "출고빈도등급", "보험금액"],
        }

    if action == "입고예정조회":
        return {
            "flow_label": "입고예정", "amount_label": "금액",
            "vendor_label": "발주거래처", "qty_label": "미입고수량",
            "qty_source_column": "미입고수량",
            "quantity_meanings": {
                "발주수량": "원발주 수량", "입고수량": "이미 입고된 수량",
                "미입고수량": "아직 입고되지 않은 발주 잔량",
            },
            "preferred_words": ["발주수량", "입고수량", "미입고수량"],
        }

    if (
        "매입처별 재고부족 현황" in action
        or "매입처별 재고부족" in action
        or "배정부족예상금액" in action
        or "배정1개월부족금액" in action
        or "매입처원본재고금액" in action
    ):
        return {
            "flow_label": "매입처별 재고부족",
            "amount_label": "배정부족예상금액",
            "vendor_label": "매입처",
            "qty_label": "부족수량",
            "amount_priority": (
                "배정부족예상금액",
                "배정1개월부족금액",
                "배정2개월부족금액",
                "배정3개월부족금액",
                "매입처원본재고금액",
                "최근6완료월매입금액",
                "전체완료월매입금액",
            ),
            "avoid_words": ["코드", "건수", "월수", "수량"],
            "preferred_words": ["배정부족예상금액", "부족금액", "매입처", "재고금액"],
        }

    if "매출처별 매출 예상" in action or "영업사원별 매출 예상" in action or "지역별 매출 예상" in action:
        return {
            "flow_label": action or "매출 예상",
            "amount_label": "매출액",
            "vendor_label": "매출처",
            "qty_label": "수량",
            "amount_priority": (
                "총매출액",
                "당월 현재매출",
                "평가월 매출",
                "당월 예상매출",
                "평가월 예상매출",
                "다음월예상매출",
                "총매출공급가액",
            ),
            "avoid_words": ["수량", "제품", "제조사"],
            "preferred_words": ["매출처", "총매출액", "당월 현재매출", "평가월 매출", "예상매출"],
        }

    if "제품수불현황" in action or "제품수불" in action:
        return {
            "flow_label": "제품수불",
            "amount_label": "수불금액",
            "vendor_label": "거래처",
            "qty_label": "수불수량",
            "avoid_words": ["매출액", "매출실적", "판매량", "인기 제품", "부진 제품"],
            "preferred_words": ["제품수불", "입고수량", "출고수량", "재고수량", "재고증감", "수불금액"],
        }

    if "실재고월집계" in action or "장부재고월집계" in action or "월집계" in action:
        return {
            "flow_label": "월집계",
            "amount_label": "입출고공급가액",
            "vendor_label": "거래처",
            "qty_label": "입출고수량",
            "avoid_words": ["매출 TOP", "판매량", "인기 제품", "부진 제품"],
            "preferred_words": ["월집계", "입고수량", "출고수량", "입고공급가액", "출고공급가액"],
        }


    if "제품재고현황" in action or "제품재고" in action:
        return {
            "flow_label": "제품재고",
            "amount_label": "재고금액",
            "vendor_label": "제조사",
            "qty_label": "재고수량",
            "avoid_words": ["매출액", "매출실적", "판매량"],
            "preferred_words": ["제품재고", "이월수량", "입고수량", "출고수량", "재고수량", "재고부족"],
        }

    if "검증" in action:
        return {
            "flow_label": "검증",
            "amount_label": "차이금액",
            "vendor_label": "거래처",
            "qty_label": "수량",
            "avoid_words": ["매출 TOP", "판매량", "인기 제품", "부진 제품"],
            "preferred_words": [
                "검증",
                "불일치",
                "누락",
                "공급가액 차이",
                "세액 차이",
                "거래처별 불일치",
                "제품별 불일치",
            ],
        }



    if "입고명세" in action:
        return {
            "flow_label": "입고",
            "amount_label": "입고금액",
            "vendor_label": "매입처",
            "qty_label": "입고수량",
            "avoid_words": ["매출", "매출금액", "매출액", "판매"],
            "preferred_words": ["입고", "매입", "입고금액", "매입처"],
        }

    if "출고명세" in action:
        return {
            "flow_label": "출고",
            "amount_label": "매출금액",
            "vendor_label": "매출처",
            "qty_label": "출고수량",
            "avoid_words": [],
            "preferred_words": ["출고", "매출", "매출금액", "매출처"],
        }

    if "거래명세서" in action:
        return {
            "flow_label": "거래명세서",
            "amount_label": "거래금액",
            "vendor_label": "거래처",
            "qty_label": "수량",
            "avoid_words": ["매출", "매출금액", "매출액", "판매", "판매량", "인기 제품", "부진 제품"],
            "preferred_words": ["거래명세서", "거래금액", "거래처", "매입분", "매출분", "거래명세서구분"],
        }

    if "세금계산서" in action:
        return {
            "flow_label": "세금계산서",
            "amount_label": "계산서금액",
            "vendor_label": "거래처",
            "qty_label": "수량",
            "avoid_words": ["판매", "판매량", "인기 제품", "부진 제품"],
            "preferred_words": ["세금계산서", "계산서금액", "거래처", "매입", "매출"],
        }

    return {
        "flow_label": "분석",
        "amount_label": "금액",
        "vendor_label": "거래처",
        "qty_label": "수량",
        "avoid_words": [],
        "preferred_words": [],
    }


def _apply_business_terms_to_sales_profiles(
    sales_time_profile: dict,
    sales_group_profile: dict,
    terms: dict,
) -> tuple[dict, dict]:
    """
    기존 sales_* profile의 내부 구조는 유지하되,
    records 안의 표시 컬럼명만 업무 용어에 맞게 바꾼다.
    """
    amount_label = str(terms.get("amount_label") or "금액")
    qty_label = str(terms.get("qty_label") or "수량")
    vendor_label = str(terms.get("vendor_label") or "거래처")

    def _rename_record_keys(rows: Any, *, vendor: bool = False) -> Any:
        if not isinstance(rows, list):
            return rows

        new_rows = []
        for r in rows:
            if not isinstance(r, dict):
                new_rows.append(r)
                continue

            nr = dict(r)

            if "매출금액" in nr and amount_label != "매출금액":
                nr[amount_label] = nr.pop("매출금액")

            if "수량" in nr and qty_label != "수량":
                nr[qty_label] = nr.pop("수량")

            if vendor and "거래처명" in nr and vendor_label != "거래처명":
                nr[vendor_label] = nr.pop("거래처명")

            new_rows.append(nr)

        return new_rows

    stp = dict(sales_time_profile or {})
    sgp = dict(sales_group_profile or {})

    for key in (
        "daily_sales_top",
        "daily_sales_top1",
        "monthly_sales",
        "monthly_sales_top",
        "weekday_sales",
        "weekday_sales_top",
    ):
        stp[key] = _rename_record_keys(stp.get(key), vendor=False)

    for key in (
        "product_sales_top",
        "product_quantity_top",
        "staff_sales",
    ):
        sgp[key] = _rename_record_keys(sgp.get(key), vendor=False)

    for key in (
        "vendor_sales_top",
        "vendor_quantity_top",
    ):
        sgp[key] = _rename_record_keys(sgp.get(key), vendor=True)

    stp["business_terms"] = terms
    stp["amount_label"] = amount_label
    stp["qty_label"] = qty_label

    sgp["business_terms"] = terms
    sgp["amount_label"] = amount_label
    sgp["qty_label"] = qty_label
    sgp["vendor_label"] = vendor_label

    return stp, sgp



# 출고/매출 상세 DF에서 일자별·월별·요일별 매출 집계를 만든다.
# LLM이 원본 8만 행을 직접 읽지 않고도 날짜 질문에 답할 수 있게 하는 용도.
def _build_sims_sales_time_profile(df: pd.DataFrame, terms: dict | None = None) -> dict:
    """
    일자별·월별·요일별 금액 집계.

    내부 key 이름은 sales_time_profile로 유지하지만,
    결과 컬럼명은 action별 업무 용어를 사용한다.
    예:
    - 입고명세: 입고금액
    - 출고명세: 매출금액
    """
    if not isinstance(df, pd.DataFrame) or df.empty:
        return {}

    terms = terms or {}
    amount_label = str(terms.get("amount_label") or "금액")
    qty_label = str(terms.get("qty_label") or "수량")
    amount_priority = tuple(str(x) for x in (terms.get("amount_priority") or ()) if str(x or "").strip())

    date_col = _sims_ctx_find_col(
        df,
        exact=("출고일자", "매출일자", "입고일자", "일자", "거래일자", "전표일자"),
        include_any=("일자", "날짜"),
        exclude_any=("등록", "수정", "보험", "유효", "마감"),
    )

    amount_col = _sims_ctx_find_amount_col(df, amount_priority)

    qty_col = (str(terms.get("qty_source_column"))
               if terms.get("qty_source_column") in df.columns else None) or _sims_ctx_find_col(
        df,
        exact=("수량", "출고수량", "입고수량", "매출수량"),
        include_any=("수량",),
        exclude_any=("재고", "이월", "현재", "부족"),
    )

    # 세금계산서의 수량1, 수량2... 는 반복 상세 필드이므로
    # 일반 수량 분석 컬럼으로 사용하지 않는다.
    if qty_col and re.fullmatch(r"수량\d+", str(qty_col).strip()):
        qty_col = None

    try:
        log.info(
            "[SIMS_SALES_TIME_COLS] date_col=%s amount_col=%s qty_col=%s amount_label=%s qty_label=%s columns_head=%s",
            date_col,
            amount_col,
            qty_col,
            amount_label,
            qty_label,
            list(df.columns)[:30],
        )
    except Exception:
        pass

    if not date_col or not amount_col:
        return {
            "available": False,
            "reason": "일자 컬럼 또는 금액 컬럼을 찾지 못했습니다.",
            "date_col": date_col,
            "amount_col": amount_col,
            "qty_col": qty_col,
            "amount_label": amount_label,
            "qty_label": qty_label,
            "business_terms": terms,
        }

    raw_date = (
        df[date_col]
        .astype(str)
        .str.replace(r"\D", "", regex=True)
        .str[:8]
    )
    dt_s = pd.to_datetime(raw_date, format="%Y%m%d", errors="coerce")

    work = pd.DataFrame(
        {
            "_dt": dt_s,
            "_amount": _sims_ctx_num_series(df, amount_col),
            "_qty": _sims_ctx_num_series(df, qty_col),
        }
    )
    work = work.dropna(subset=["_dt"])

    if work.empty:
        return {
            "available": False,
            "reason": "일자 변환 결과가 없습니다.",
            "date_col": date_col,
            "amount_col": amount_col,
            "qty_col": qty_col,
            "amount_label": amount_label,
            "qty_label": qty_label,
            "business_terms": terms,
        }

    weekday_names = ["월", "화", "수", "목", "금", "토", "일"]

    work["일자"] = work["_dt"].dt.strftime("%Y-%m-%d")
    work["월"] = work["_dt"].dt.strftime("%Y-%m")
    work["요일번호"] = work["_dt"].dt.weekday
    work["요일"] = work["요일번호"].map(lambda x: weekday_names[int(x)] if pd.notna(x) else "")

    daily = (
        work.groupby(["일자", "요일"], dropna=False)
        .agg(
            건수=("_amount", "size"),
            **{qty_label: ("_qty", "sum")},
            **{amount_label: ("_amount", "sum")},
        )
        .reset_index()
        .sort_values(amount_label, ascending=False)
    )

    monthly = (
        work.groupby("월", dropna=False)
        .agg(
            건수=("_amount", "size"),
            **{qty_label: ("_qty", "sum")},
            **{amount_label: ("_amount", "sum")},
        )
        .reset_index()
        .sort_values("월", ascending=True)
    )

    weekday = (
        work.groupby(["요일번호", "요일"], dropna=False)
        .agg(
            건수=("_amount", "size"),
            **{qty_label: ("_qty", "sum")},
            **{amount_label: ("_amount", "sum")},
        )
        .reset_index()
        .sort_values("요일번호", ascending=True)
        .drop(columns=["요일번호"])
    )

    def _safe_amount_sort(_df: pd.DataFrame) -> pd.DataFrame:
        if not isinstance(_df, pd.DataFrame) or _df.empty:
            return _df

        for cand in (amount_label, "입고금액", "매출금액", "금액", "합계금액", "공급가액"):
            if cand in _df.columns:
                return _df.sort_values(cand, ascending=False)

        return _df

    return {
        "available": True,
        "date_col": date_col,
        "amount_col": amount_col,
        "qty_col": qty_col,
        "amount_label": amount_label,
        "qty_label": qty_label,
        "business_terms": terms,
        "daily_sales_top": _sims_ctx_to_records(daily, 20),
        "daily_sales_top1": _sims_ctx_to_records(daily, 1),
        "monthly_sales": _sims_ctx_to_records(monthly, 120),
        "monthly_sales_top": _sims_ctx_to_records(
            _safe_amount_sort(monthly),
            20,
        ),
        "weekday_sales": _sims_ctx_to_records(weekday, 7),
        "weekday_sales_top": _sims_ctx_to_records(
            _safe_amount_sort(weekday),
            7,
        ),
    }


def _build_sims_sales_group_profile(df: pd.DataFrame, terms: dict | None = None) -> dict:
    """
    제품/거래처/영업사원 기준 금액·수량 TOP 집계.

    내부 key 이름은 sales_group_profile로 유지하지만,
    결과 컬럼명은 action별 업무 용어를 사용한다.
    """
    if not isinstance(df, pd.DataFrame) or df.empty:
        return {}

    terms = terms or {}
    amount_label = str(terms.get("amount_label") or "금액")
    qty_label = str(terms.get("qty_label") or "수량")
    vendor_label = str(terms.get("vendor_label") or "거래처")
    amount_priority = tuple(str(x) for x in (terms.get("amount_priority") or ()) if str(x or "").strip())

    amount_col = _sims_ctx_find_amount_col(df, amount_priority)
    qty_col = (str(terms.get("qty_source_column"))
               if terms.get("qty_source_column") in df.columns else None) or _sims_ctx_find_col(
        df,
        exact=("수량", "출고수량", "입고수량", "매출수량"),
        include_any=("수량",),
        exclude_any=("재고", "이월", "현재", "부족"),
    )

    # 세금계산서의 수량1, 수량2... 는 반복 상세 필드이므로
    # 일반 수량 분석 컬럼으로 사용하지 않는다.
    if qty_col and re.fullmatch(r"수량\d+", str(qty_col).strip()):
        qty_col = None

    product_col = _sims_ctx_find_col(
        df,
        exact=("제품명", "품목명", "상품명"),
        include_any=("제품명", "품목명", "상품명"),
        exclude_any=("코드", "번호", "분류", "구분"),
    )
    vendor_col = _sims_ctx_find_col(
        df,
        exact=("거래처명", "매출처명", "매입처명", "실납처명", "납품처명"),
        include_any=("거래처", "매출처", "매입처", "실납처", "납품처"),
        exclude_any=("코드", "번호", "분류", "구분"),
    )
    staff_col = _sims_ctx_find_col(
        df,
        exact=("영업사원명", "영업담당자명", "담당자명", "사원명"),
        include_any=("영업사원", "영업담당", "담당자", "사원"),
        exclude_any=("코드", "번호", "ID", "아이디"),
    )

    work = pd.DataFrame(index=df.index)
    work["_amount"] = _sims_ctx_num_series(df, amount_col)
    work["_qty"] = _sims_ctx_num_series(df, qty_col)

    def _group_top(group_col: str | None, label: str, sort_by: str) -> list[dict]:
        if not group_col or group_col not in df.columns or (sort_by == "amount" and not amount_col):
            return []
        if sort_by == "qty" and (not qty_col or not work["_qty"].ne(0).any()):
            return []

        tmp = work.copy()
        tmp[label] = df[group_col].astype(str).str.strip()
        tmp = tmp[tmp[label] != ""]

        if tmp.empty:
            return []

        aggregations = {"건수": ("_qty", "size"), qty_label: ("_qty", "sum")}
        if amount_col:
            aggregations[amount_label] = ("_amount", "sum")
        grouped = tmp.groupby(label, dropna=False).agg(**aggregations).reset_index()

        sort_col = qty_label if sort_by == "qty" else amount_label
        grouped = grouped.sort_values(sort_col, ascending=False)
        return _sims_ctx_to_records(grouped, 20)

    return {
        "amount_col": amount_col,
        "qty_col": qty_col,
        "product_col": product_col,
        "vendor_col": vendor_col,
        "staff_col": staff_col,
        "amount_label": amount_label,
        "qty_label": qty_label,
        "vendor_label": vendor_label,
        "business_terms": terms,
        "product_sales_top": _group_top(product_col, "제품명", "amount"),
        "product_quantity_top": _group_top(product_col, "제품명", "qty"),
        "vendor_sales_top": _group_top(vendor_col, vendor_label, "amount"),
        "vendor_quantity_top": _group_top(vendor_col, vendor_label, "qty"),
        "staff_sales": _group_top(staff_col, "영업사원명", "amount"),
    }

def _build_sims_doc_division_profile(df: pd.DataFrame, action_name: str = "") -> dict:
    """
    거래명세서/세금계산서용 구분별 요약.

    거래명세서 공통:
    - 거래명세서구분명 기준 매입분/매출분 거래금액
    세금계산서 공통:
    - 계산서구분/매입매출 구분이 있으면 같은 방식으로 집계
    """
    if not isinstance(df, pd.DataFrame) or df.empty:
        return {}

    action = str(action_name or "")

    if not any(w in action for w in ("거래명세서", "세금계산서")):
        return {}

    div_col = _sims_ctx_find_col(
        df,
        exact=(
            "거래명세서구분명",
            "거래명세서구분",
            "세금계산서구분명",
            "세금계산서구분",
            "계산서구분명",
            "계산서구분",
            "매입매출구분명",
            "매입매출구분",
        ),
        include_any=("구분", "매입매출"),
        exclude_any=("코드", "번호", "순번"),
    )

    amount_col = _sims_ctx_find_col(
        df,
        exact=("합계금액", "거래금액", "계산서금액", "공급가액"),
        include_any=("합계금액", "거래금액", "계산서금액", "공급가액"),
        exclude_any=("상세합", "단가", "율"),
    )

    supply_col = _sims_ctx_find_col(
        df,
        exact=("공급가액",),
        include_any=("공급가액",),
        exclude_any=("상세합", "단가", "율"),
    )

    tax_col = _sims_ctx_find_col(
        df,
        exact=("세액",),
        include_any=("세액",),
        exclude_any=("상세합", "단가", "율"),
    )

    if not div_col or not amount_col:
        return {
            "available": False,
            "reason": "거래명세서/세금계산서 구분 컬럼 또는 금액 컬럼을 찾지 못했습니다.",
            "division_col": div_col,
            "amount_col": amount_col,
        }

    work = pd.DataFrame({
        "구분": df[div_col].astype(str).str.strip(),
        "_amount": _sims_ctx_num_series(df, amount_col),
        "_supply": _sims_ctx_num_series(df, supply_col) if supply_col else 0,
        "_tax": _sims_ctx_num_series(df, tax_col) if tax_col else 0,
    })

    work = work[work["구분"] != ""]

    if work.empty:
        return {
            "available": False,
            "reason": "구분 값이 비어 있습니다.",
            "division_col": div_col,
            "amount_col": amount_col,
        }

    amount_label = "계산서금액" if "세금계산서" in action else "거래금액"

    grouped = (
        work.groupby("구분", dropna=False)
        .agg(
            건수=("_amount", "size"),
            공급가액=("_supply", "sum"),
            세액=("_tax", "sum"),
            **{amount_label: ("_amount", "sum")},
        )
        .reset_index()
        .sort_values(amount_label, ascending=False)
    )

    total_amount = float(grouped[amount_label].sum()) if amount_label in grouped.columns else 0.0
    if total_amount:
        grouped["비율"] = grouped[amount_label] / total_amount * 100.0

    return {
        "available": True,
        "division_col": div_col,
        "amount_col": amount_col,
        "amount_label": amount_label,
        "division_summary": _sims_ctx_to_records(grouped, 20),
    }

def _build_order_calculation_analysis_profile(df: pd.DataFrame) -> dict[str, Any]:
    """Summarize only order measures; unknown prices never become zero amounts."""
    def numbers(column: str) -> pd.Series:
        return pd.to_numeric(df.get(column, pd.Series(index=df.index, dtype="float64")), errors="coerce")

    recommended = numbers("추천 발주수량")
    actual = numbers("실제 발주수량")
    amount = numbers("발주금액(부가세포함)")
    decision = df.get("단가판정", pd.Series("", index=df.index)).fillna("").astype(str).str.strip()
    price_missing = decision.eq("REVIEW")
    confirmed_amount = amount.where(~price_missing)
    exact_amount = Decimal(0)
    for value in df.get("발주금액(부가세포함)", pd.Series(index=df.index, dtype="object"))[~price_missing]:
        if pd.isna(value):
            continue
        try:
            exact_amount += Decimal(str(value))
        except InvalidOperation:
            continue
    changed = numbers("추천대비수정수량").fillna(0).ne(0)
    return {
        "amount_col": "발주금액(부가세포함)",
        "amount_confirmed_partial_sum": str(exact_amount) if confirmed_amount.notna().any() else None,
        "amount_confirmed_rows": int(confirmed_amount.notna().sum()),
        "amount_unconfirmed_rows": int((price_missing | (actual.gt(0) & amount.isna())).sum()),
        "price_unconfirmed_rows": int(price_missing.sum()),
        "price_unconfirmed_positive_recommended_rows": int((price_missing & recommended.gt(0)).sum()),
        "recommended_quantity_sum": float(recommended.sum()) if recommended.notna().any() else None,
        "actual_quantity_sum": float(actual.sum()) if actual.notna().any() else None,
        "user_edited_rows": int(changed.sum()),
    }


def _build_sims_analysis_context_from_df(
    base_df: pd.DataFrame,
    *,
    result: Dict[str, Any],
    action_name: str,
    params: Dict[str, Any],
    meta: Dict[str, Any],
) -> Dict[str, Any]:
    """화면용 표와 분리된 LLM 분석 전용 컨텍스트 생성."""
    if not isinstance(base_df, pd.DataFrame) or base_df.empty:
        return {}

    action = str(action_name or meta.get("action") or result.get("title") or "").strip()
    if action == "병원발주계산":
        base_df = pd.DataFrame(base_df, copy=False)
    analysis_type = str(meta.get("analysis_type") or "").strip()
    profile = build_sims_analysis_profile(
        action,
        params=params,
        meta=meta,
        columns=list(base_df.columns),
    )
    if action == "발주·입고 비교":
        evidence = meta.get("comparison_facts")
        if (not evidence or not meta.get("query_scope") or meta.get("full_source_verified") is not True
                or len(base_df) != meta.get("row_count_total") or meta.get("analysis_scope") == "partial_source"):
            return {}
        limits = ("기간 실적 비율은 개별 발주의 납품 이행률이 아닙니다. 발주·입고일, 적용처와 "
                  "거래일 기준가를 확인하세요. 비교 불가는 0이 아니며 원발주 연결이나 원인을 추정하지 않습니다.")
        facts = {"comparison_facts": [{"topic": topic, "statement": sanitize_llm_text(statement)}
                                      for topic, statement in evidence],
                 "row_count": len(base_df), "interpretation_limits": limits}
        criteria = meta.get("query_summary") or ""
        if meta.get("current_table_followup"):
            criteria += " / " + str(meta.get("source_query") or "")
        return {"kind": "SIMS_ANALYSIS_CONTEXT_V1", "action": action, "analysis_key": str(uuid.uuid4()),
                "query_scope": meta["query_scope"], "source_room_id": meta.get("source_room_id"),
                "analysis_profile_id": profile["profile_id"], "row_count": len(base_df),
                "display_row_count": meta.get("row_count_display", meta.get("display_row_count")),
                "analysis_scope": "full_source", "whole_table_facts": facts, "sample_records": [],
                "query_scope_summary": sanitize_llm_text(criteria), "llm_rules": limits,
                "analysis_text": limits}
    if action in {"매출처 회전일보고서", "매입처 회전일보고서"}:
        if (not meta.get("turnover_facts") or len(base_df) != meta.get("row_count_total")
                or meta.get("analysis_scope") == "partial_source"):
            return {}
        facts = sanitize_llm_mapping(meta["turnover_facts"], profile=profile)
        return {"kind": "SIMS_ANALYSIS_CONTEXT_V1", "action": action, "analysis_key": str(uuid.uuid4()),
                "query_scope": meta.get("query_scope"), "source_room_id": meta.get("source_room_id"),
                "analysis_profile_id": profile["profile_id"], "row_count": len(base_df),
                "display_row_count": meta.get("row_count_display"), "analysis_scope": "full_source",
                "whole_table_facts": facts, "sample_records": [], "analysis_text": str(facts),
                "query_scope_summary": str(meta.get("query_summary") or ""), "llm_rules": facts["interpretation_limits"]}
    if action in {"매출처 잔고내역서", "매입처 잔고내역서"}:
        if (not meta.get("balance_facts") or len(base_df) != meta.get("row_count_total")
                or meta.get("analysis_scope") == "partial_source"):
            return {}
        limits = "잔고는 같은 기준일 거래처의 합계입니다. 미검증은 0원이 아닙니다. 실잔고는 ERP 직접 대사와 구분하며 차이 원인·회수 가능성을 추정하지 마세요."
        evidence = dict(meta["balance_facts"])
        is_sales = action.startswith("매출")
        evidence["기간 매출금액" if is_sales else "기간 매입금액"] = evidence.pop("합계금액")
        evidence["기간 입금합계" if is_sales else "기간 출금합계"] = evidence.pop("입출금합계")
        metrics = {label: {"aggregation": "sum", "sum": evidence[label]} for label in (
            "기말장부잔고", "기말실잔고", "기말에누리잔고", "이월장부잔고", "기간장부변동",
            "기간 매출금액" if is_sales else "기간 매입금액", "기간 입금합계" if is_sales else "기간 출금합계")}
        facts = {"balance_facts": evidence, "interpretation_limits": limits, "row_count": len(base_df),
                 "numeric_metrics": metrics}
        return {"kind": "SIMS_ANALYSIS_CONTEXT_V1", "action": action, "analysis_key": str(uuid.uuid4()),
                "query_scope": meta.get("query_scope"), "source_room_id": meta.get("source_room_id"),
                "analysis_profile_id": profile["profile_id"], "row_count": len(base_df),
                "display_row_count": meta.get("row_count_display"), "analysis_scope": "full_source",
                "whole_table_facts": facts, "sample_records": [], "analysis_text": str(facts),
                "query_scope_summary": str(meta.get("query_summary") or ""), "llm_rules": limits}
    if action in {"매출원장", "매입원장"} and isinstance(meta.get("ledger_summary"), dict):
        if len(base_df) != meta.get("row_count_total"):
            return {}
        summary = dict(meta["ledger_summary"])
        if {"행구분", "기간변동"}.issubset(base_df.columns):
            period_row = base_df.loc[base_df["행구분"] == "기간계"]
            if len(period_row) == 1:
                summary["기간변동"] = period_row.iloc[0]["기간변동"]
        facts = {
            "ledger_summary": {key: "" if value is None else str(value) for key, value in summary.items()},
            "source_rows": len(base_df),
            "interpretation_limits": (
                "이월·잔액은 시점 값입니다. 상세·소계·월계·기간계를 재합산하지 말고 "
                "검증된 ledger_summary 수치만 사용하세요. 실잔고는 미확정입니다."
            ),
        }
        return {"kind": "SIMS_ANALYSIS_CONTEXT_V1", "action": action,
                "analysis_key": str(uuid.uuid4()), "query_scope": meta.get("query_scope"),
                "source_room_id": meta.get("source_room_id"),
                "analysis_profile_id": profile["profile_id"], "row_count": len(base_df),
                "display_row_count": meta.get("row_count_display"),
                "analysis_scope": "full_source", "whole_table_facts": facts,
                "query_scope_summary": str(meta.get("query_summary") or ""),
                "sample_records": [], "analysis_text": str(facts),
                "llm_rules": facts["interpretation_limits"]}
    if meta.get("analysis_roles"):
        if len(base_df) != meta.get("row_count_total"):
            return {}
        from app.ui.current_table_followups.analysis_facts import build_whole_table_facts
        facts = build_whole_table_facts(base_df, action=action, query="", exact_roles=meta["analysis_roles"])
        return {"kind": "SIMS_ANALYSIS_CONTEXT_V1", "action": action, "analysis_key": str(uuid.uuid4()),
                "query_scope": meta.get("query_scope"), "source_room_id": meta.get("source_room_id"),
                "analysis_profile_id": profile["profile_id"],
                "row_count": len(base_df), "display_row_count": meta.get("row_count_display"),
                "analysis_scope": "full_source", "whole_table_facts": facts,
                "query_scope_summary": (str(meta.get("query_summary") or "현재표 후속 결과")
                                        if meta.get("current_table_followup") or meta.get("source_room_id") else
                                        f"{facts['date_column']}: {params.get('date_from', '')} ~ {params.get('date_to', '')}"),
                "sample_records": [],
                "analysis_text": str(facts), "llm_rules": facts["interpretation_limits"]}
    safe_sample_df = sanitize_sims_llm_dataframe(base_df, profile)
    if action == "발주 계산":
        order_sample_columns = (
            "제품코드", "제품명", "발주처", "추천 발주수량", "실제 발주수량",
            "발주단가", "단가판정", "발주금액(부가세포함)", "추천대비수정수량",
        )
        safe_sample_df = safe_sample_df.loc[:, [col for col in order_sample_columns if col in safe_sample_df.columns]]
    safe_params = sanitize_llm_mapping(params, profile=profile)
    safe_meta = sanitize_llm_mapping(meta, profile=profile)
    if isinstance(safe_params, dict):
        location_names = safe_params.pop("stock_location_name_map", None)
        location_names = location_names if isinstance(location_names, dict) else {}
        selected = (safe_params.get("stock_cds") or safe_params.get("stock_cd_list")
                    or safe_params.get("stock_cd") or [])
        selected_codes = selected if isinstance(selected, (list, tuple)) else [selected]
        if selected_codes:
            safe_params.setdefault("재고위치", ", ".join(
                f"{location_names.get(str(code), str(code))}({code})"
                if str(code) in location_names else str(code)
                for code in dict.fromkeys(selected_codes)
            ))
    query_scope_summary = build_query_scope_summary(
        params=safe_params if isinstance(safe_params, dict) else {},
        meta=safe_meta if isinstance(safe_meta, dict) else {},
        profile=profile,
    )
    io_detail = meta.get("in_detail_summary") or meta.get("out_detail_summary") or {}
    analysis_scope = str(meta.get("analysis_scope") or "")
    if (not analysis_scope and isinstance(io_detail, dict)
            and io_detail.get("summary_basis") == "표시된 결과 기준"):
        analysis_scope = "display_only"
    if analysis_scope in {"display_only", "partial_source"}:
        basis = "화면 표시" if analysis_scope == "display_only" else "확보된 원본"
        query_scope_summary += f" / {basis} {len(base_df):,}건 기준 (전체 합계 미검증)"

    if action in {"품목별 재고부족현황", "매입처별 재고부족 현황"} or analysis_type in {"stock_shortage", "supplier_stock_shortage"}:
        return _build_stock_shortage_analysis_ctx(
            base_df,
            action_name=action,
            params=params,
            meta=meta,
        )

    from app.ui.current_table_followups.analysis_facts import build_whole_table_facts

    group_candidates = (
        ("추세판정", "매출처명", "거래처명", "출고빈도등급")
        if "매출" in action and "추세" in action
        else ("출고빈도등급", "재고상태", "발주거래처명", "발주처명", "매출처명", "매입처명", "거래처명")
    )
    group_col = next((col for col in group_candidates if col in safe_sample_df.columns), "")
    if not group_col:
        # Reuse the existing complete-group calculation only for small dimensions.
        group_col = next((col for col in safe_sample_df.columns
                          if str(col).endswith(("분류", "등급", "상태", "구분"))
                          and 1 < base_df[col].nunique(dropna=False) <= 12), "")
    whole_facts = build_whole_table_facts(base_df, action=action, query=query_scope_summary,
                                          group_column=group_col, complete_groups=True)
    if analysis_scope in {"display_only", "partial_source"}:
        whole_facts["analysis_scope"] = analysis_scope
    for stats in whole_facts["numeric_metrics"].values():
        if stats.get("group_values_complete"):
            stats.pop("top_groups", None)
            stats.pop("bottom_groups", None)

    fallback_cols = list(safe_sample_df.columns[:25])

    # 입고명세/출고명세는 nlq_router에서 만든 전체 집계 meta를 우선 사용한다.
    detail_summary = {}
    if isinstance(meta.get("in_detail_summary"), dict):
        detail_summary = dict(meta.get("in_detail_summary") or {})
    elif isinstance(meta.get("out_detail_summary"), dict):
        detail_summary = dict(meta.get("out_detail_summary") or {})
    elif isinstance(meta.get("trans_doc_summary"), dict):
        detail_summary = dict(meta.get("trans_doc_summary") or {})
    elif isinstance(meta.get("tax_doc_summary"), dict):
        detail_summary = dict(meta.get("tax_doc_summary") or {})
    elif isinstance(meta.get("monthly_stock_detail_summary"), dict):
        detail_summary = dict(meta.get("monthly_stock_detail_summary") or {})
    elif isinstance(meta.get("inventory_summary"), dict):
        detail_summary = dict(meta.get("inventory_summary") or {})



    llm_summary_md = str(meta.get("llm_summary_md") or meta.get("summary_md") or "").strip()
    detail_summary = sanitize_llm_mapping(detail_summary, profile=profile)
    llm_summary_md = sanitize_llm_text(llm_summary_md, label="llm_summary_md")
    if analysis_scope == "display_only":
        detail_summary = {}
        llm_summary_md = ""

    analysis_row_count = int(
        (len(base_df) if analysis_scope in {"full_source", "display_only", "partial_source"} else None)
        or detail_summary.get("row_count_total")
        or detail_summary.get("row_count")
        or meta.get("analysis_row_count")
        or len(base_df)
        or 0
    )

    display_row_count = int(
        detail_summary.get("display_row_count")
        or meta.get("display_row_count")
        or len(base_df)
        or 0
    )

    business_terms = _sims_business_terms(action, base_df.columns)
    try:
        meta_terms = meta.get("business_terms") if isinstance(meta.get("business_terms"), dict) else {}
        if isinstance(meta_terms, dict):
            business_terms.update({k: v for k, v in meta_terms.items() if v not in (None, "")})
        if meta.get("amount_priority"):
            business_terms["amount_priority"] = tuple(
                str(x) for x in (meta.get("amount_priority") or ()) if str(x or "").strip()
            )
        if meta.get("amount_label"):
            business_terms["amount_label"] = str(meta.get("amount_label"))
        if meta.get("flow"):
            business_terms["flow_label"] = str(meta.get("flow"))
    except Exception:
        pass

    order_calculation_profile = _build_order_calculation_analysis_profile(base_df) if action == "발주 계산" else {}
    if order_calculation_profile:
        business_terms = _sims_business_terms(action, base_df.columns)
        sales_time_profile, sales_group_profile = {}, {}
    else:
        sales_time_profile = _build_sims_sales_time_profile(base_df, business_terms)
        sales_group_profile = _build_sims_sales_group_profile(base_df, business_terms)

    if not order_calculation_profile:
        sales_time_profile, sales_group_profile = _apply_business_terms_to_sales_profiles(
            sales_time_profile,
            sales_group_profile,
            business_terms,
        )

    from app.ui.sims_analysis_profiles import snapshot_grade_analysis_contract
    grade_contract = snapshot_grade_analysis_contract(action, base_df.columns)
    if grade_contract:
        # Product statistics contain estimates, not actual sales facts.
        sales_time_profile, sales_group_profile = {}, {}

    doc_division_profile = _build_sims_doc_division_profile(base_df, action)

    # 거래명세서/세금계산서는 sales_*라는 내부 key 이름이 LLM 답변에 노출되기 쉽다.
    # 그래서 문서계열 조회에서는 사용자용 doc_* profile로 복사하고,
    # sales_* profile은 빈 dict로 내려보낸다.
    is_doc_action = any(w in str(action) for w in ("거래명세서", "세금계산서"))
    is_stock_action = any(w in str(action) for w in ("제품수불현황", "제품재고현황", "제품수불", "제품재고"))

    doc_time_profile = {}
    doc_counterparty_profile = {}

    sales_time_profile_out = sales_time_profile
    sales_group_profile_out = sales_group_profile

    if is_doc_action or is_stock_action:
        amount_label = str(business_terms.get("amount_label") or "금액")
        vendor_label = str(business_terms.get("vendor_label") or "거래처")

        doc_time_profile = {
            "available": bool((sales_time_profile or {}).get("available")),
            "date_col": (sales_time_profile or {}).get("date_col"),
            "amount_col": (sales_time_profile or {}).get("amount_col"),
            "amount_label": amount_label,
            "daily_amount_top": (sales_time_profile or {}).get("daily_sales_top") or [],
            "daily_amount_top1": (sales_time_profile or {}).get("daily_sales_top1") or [],
            "monthly_amount": (sales_time_profile or {}).get("monthly_sales") or [],
            "monthly_amount_top": (sales_time_profile or {}).get("monthly_sales_top") or [],
            "weekday_amount": (sales_time_profile or {}).get("weekday_sales") or [],
            "weekday_amount_top": (sales_time_profile or {}).get("weekday_sales_top") or [],
        }

        doc_counterparty_profile = {
            "amount_label": amount_label,
            "vendor_label": vendor_label,
            "vendor_amount_top": (sales_group_profile or {}).get("vendor_sales_top") or [],
            "vendor_quantity_top": (sales_group_profile or {}).get("vendor_quantity_top") or [],
            "staff_amount": (sales_group_profile or {}).get("staff_sales") or [],
        }

        # 중요: 문서계열에서는 sales_* key를 비워서 LLM이 내부명 그대로 답하지 못하게 한다.
        sales_time_profile_out = {}
        sales_group_profile_out = {}


#   임시로그
    try:
        log.info(
            "[SIMS_ANALYSIS_PROFILE] action=%s flow=%s amount_label=%s division_available=%s time_available=%s daily_top=%s monthly=%s product_qty_top=%s product_sales_top=%s",
            action,
            business_terms.get("flow_label"),
            business_terms.get("amount_label"),
            bool((doc_division_profile or {}).get("available")),
            bool((sales_time_profile or {}).get("available")),
            len((sales_time_profile or {}).get("daily_sales_top") or []),
            len((sales_time_profile or {}).get("monthly_sales") or []),
            len((sales_group_profile or {}).get("product_quantity_top") or []),
            len((sales_group_profile or {}).get("product_sales_top") or []),
        )

    except Exception:
        pass
#   임시로그

    keep_meta_keys = {
        "summary_md",
        "llm_summary_md",
        "message",
        "query_summary",
        "condition",
        "trend_judge_counts",
        "forecast_grade_counts",
        "shortage_grade_counts",
        "analysis_type",
        "source_mode",
        "stock_mode",
        "in_detail_summary",
        "out_detail_summary",
        "inventory_summary",
        "inventory_target_scope",
        "zero_stock_count",
        "zero_or_negative_stock_count",
        "negative_stock_count",
        "qty_sum",
        "supply_sum",
        "tax_sum",
        "amount_sum",
        "vendor_count",
        "product_count",
        "stock_location_count",
        "staff_count",
        "display_row_count",
        "analysis_row_count",
        "row_count_total_for_analysis",
        "field_notes",
        "trans_doc_summary",
        "dc_sum",
        "mismatch_count",
        "tax_doc_summary",
        "detail_missing_count",
        "accounting_count",
        "monthly_stock_detail_summary",
        "stock_basis",
        "stock_apply_count",
        "sum_in_qty",
        "sum_in_bonus_qty",
        "sum_in_supply_amt",
        "sum_in_tax_amt",
        "sum_out_qty",
        "sum_out_bonus_qty",
        "sum_out_supply_amt",
        "sum_out_tax_amt",
    }

    analysis_text = (
        "SIMS_ANALYSIS_CONTEXT_V1\n"
        "최신 SIMS 조회 결과 1건만 대상으로 만든 LLM 분석용 컨텍스트입니다.\n"
        "중요: 화면 표는 일부 행만 표시될 수 있습니다.\n"
        "입고명세/출고명세/거래명세서/세금계산서/월집계는 detail_summary와 llm_summary_md의 "
        "전체 집계를 우선 근거로 답하세요.\n"
        f"- action: {action}\n"
        f"- rows_display: {display_row_count}\n"
        f"- rows_for_analysis: {analysis_row_count}\n"
        f"- cols: {len(base_df.columns)}\n"
    )

    analysis_text += (
        f"- screen_purpose: {profile.get('screen_purpose')}\n"
        f"- query_scope_summary: {query_scope_summary}\n"
        f"- analysis_focus: {', '.join(str(x) for x in (profile.get('analysis_focus') or [])[:6])}\n"
    )

    analysis_text += (
        f"- 업무흐름: {business_terms.get('flow_label')}\n"
        f"- 금액표현: {business_terms.get('amount_label')}\n"
        f"- 거래처표현: {business_terms.get('vendor_label')}\n"
        f"- 수량표현: {business_terms.get('qty_label')}\n"
    )
    
    if "거래명세서" in str(action) or "세금계산서" in str(action):
        has_product_col = any(
            str(c).strip() in ("제품명", "제품코드", "품목명", "상품명")
            for c in base_df.columns
        )
        analysis_text += (
            f"- 제품컬럼존재: {'Y' if has_product_col else 'N'}\n"
            "- 제품컬럼존재가 N이면 제품별/품목별/판매량 분석을 제안하지 마세요.\n"
            "- 거래명세서 공통은 거래처별, 거래명세서구분별, 일자별 거래금액 분석을 우선 제안하세요.\n"
            "- 세금계산서 공통은 거래처별, 세금계산서구분별, 일자별 계산서금액 분석을 우선 제안하세요.\n"
            "- 수량 합계가 0이거나 수량 컬럼이 제품 반복필드 일부이면 수량 기반 분석을 하지 마세요.\n"
        )    

    if "거래명세서" in str(action) or "세금계산서" in str(action):
        if (doc_division_profile or {}).get("available"):
            analysis_text += (
                "- 거래명세서/세금계산서 구분별 요약이 포함되어 있습니다.\n"
                "- 답변에는 매입분/매출분 또는 구분별 거래금액 차이를 반드시 포함하세요.\n"
            )
        else:
            analysis_text += (
                "- 거래명세서/세금계산서 구분별 요약을 만들 수 없습니다.\n"
            )


    analysis_text += grade_contract
    if order_calculation_profile:
        analysis_text += (
            "- 발주금액은 확정 단가가 있는 행의 부분합만 제시합니다. "
            "단가 미확정 행의 금액을 0원이나 전체 확정액으로 해석하지 마세요.\n"
            f"- 발주계산 수량/금액 요약: {order_calculation_profile}\n"
        )
    if llm_summary_md:
        analysis_text += "\n[LLM 요약/전체 집계]\n" + llm_summary_md + "\n"

    return {
        "kind": "SIMS_ANALYSIS_CONTEXT_V1",
        "analysis_target": "latest_sims_result_only",
        "analysis_key": str(uuid.uuid4()),
        "action": action,
        "order_query_scope": meta.get('order_query_scope'),
        "source_room_id": meta.get('source_room_id'),
        "params": safe_params,
        "row_count": analysis_row_count,
        "display_row_count": display_row_count,
        "column_count": int(len(base_df.columns)),
        "columns": [str(c) for c in base_df.columns],
        "analysis_profile_id": profile.get("profile_id"),
        "screen_purpose": profile.get("screen_purpose"),
        "query_scope_summary": query_scope_summary,
        "analysis_focus": profile.get("analysis_focus") or [],
        "analysis_response_mode": profile.get("response_mode"),
        "sensitive_columns_removed": profile.get("sensitive_columns") or [],
        "meta": {
            k: (safe_meta or {}).get(k)
            for k, v in meta.items()
            if k in keep_meta_keys
            and (analysis_scope != "display_only" or k in {
                "analysis_type", "query_summary", "condition", "display_row_count",
                "business_terms", "amount_label", "flow", "stock_basis",
            })
        },

        "detail_summary": detail_summary,
        "llm_summary_md": llm_summary_md,
        
        "business_terms": business_terms,
        "order_calculation_profile": order_calculation_profile,
        "doc_division_profile": doc_division_profile,
        "doc_time_profile": doc_time_profile,
        "doc_counterparty_profile": doc_counterparty_profile,
        "sales_time_profile": sales_time_profile_out,
        "sales_group_profile": sales_group_profile_out,
        "whole_table_facts": whole_facts,
        "sample_records": _llm_records_from_df(safe_sample_df, fallback_cols, limit=30),

        "llm_rules": [
            "이 컨텍스트는 최신 SIMS 조회 결과 1건만 대상으로 한다.",
            "이전 표, 이전 조회 결과, 이전 답변은 분석 근거로 사용하지 않는다.",
            "입고명세/출고명세/거래명세서/세금계산서는 detail_summary와 llm_summary_md를 우선 근거로 답한다.",
            "business_terms가 있으면 답변 용어는 반드시 business_terms의 amount_label, vendor_label, flow_label을 사용한다.",
            "action이 입고명세 조회이면 '매출', '매출금액', '매출액'이라고 쓰지 말고 '입고', '매입', '입고금액', '매입처'라고 표현한다.",
            "action이 출고명세 조회이면 '출고', '매출', '매출금액', '매출처'라고 표현한다.",
            "action이 거래명세서 공통 조회이면 '매출', '판매량', '인기 제품', '부진 제품'이라고 단정하지 말고 '거래명세서', '거래금액', '거래처', '매입분/매출분' 중심으로 표현한다.",
            "거래명세서 공통 조회에서 제품명/제품코드 컬럼이 없으면 제품별 분석이나 제품별 판매량 분석을 제안하지 않는다.",
            "거래명세서 공통 조회의 현재 컬럼에 제품명/제품코드가 없으면 '품목별', '제품별', '판매량', '인기 제품', '부진 제품' 분석을 제안하지 않는다.",
            "거래명세서 공통 조회에서는 '매출 추이'라고 단정하지 말고, 매출분 조건이 명시된 경우에만 '매출분 거래금액 추이'라고 표현한다.",
            "action이 거래명세서 공통 조회이면 구분별 요약을 확인해 매입분/매출분 또는 거래명세서구분별 거래금액 요약을 반드시 포함한다.",
            "거래명세서 공통 조회에서 제품명/제품코드 컬럼이 없으면 제품별/품목별/판매량 분석을 제안하지 말고 거래처별, 거래명세서구분별, 일자별 거래금액 분석을 제안한다.",
            "action이 세금계산서 공통 조회이면 '세금계산서', '계산서금액', '거래처', '매입/매출' 중심으로 표현한다.",
            "action이 세금계산서 공통 조회이면 내부 영문 key 이름이나 내부 프로필명을 답변에 노출하지 않는다.",
            "세금계산서 공통 조회에서 표준 제품명/제품코드 컬럼이 없으면 제품별/품목별/판매량 분석을 제안하지 말고 거래처별, 세금계산서구분별, 일자별 계산서금액 분석을 제안한다.",
            "세금계산서 공통 조회에서는 수량 컬럼이 있어도 수량 합계가 0이면 수량 기반 분석을 하지 않는다.",
            "sample_records는 대표 목록일 수 있으므로 전체 건수/합계 판단에는 사용하지 않는다.",
            "group_values_complete가 true이면 그 지표의 모든 그룹을 각각 설명하고 임의의 기타 그룹을 만들지 않는다.",
            "zero_count는 실제 0 값 건수이며 missing_or_invalid_count와 다르다. 0원을 결측으로 단정하지 않는다.",
            "보험금액은 보험약가 기준 재고 평가금액이지 매출액이나 매입원가가 아니다.",
            "화면표시건수와 row_count가 다르면, 화면에는 일부만 표시되고 분석은 전체 조회조건 기준이라고 설명한다.",
            "내부 key 이름은 답변에 노출하지 않는다.",
        ],


        "analysis_text": analysis_text,
    }


def _build_full_source_analysis_ctx(
    full_df: pd.DataFrame, *, action: str, params: Dict[str, Any],
    meta: Dict[str, Any], display_rows: int,
) -> Dict[str, Any]:
    """Use an already fetched, complete export without reusing display-only summaries."""
    if not isinstance(full_df, pd.DataFrame) or full_df.empty:
        return {}
    prepared = len(full_df)
    expected = _expected_analysis_row_count(meta, display_rows)
    limit = _safe_int_for_download(
        meta.get("applied_download_limit_rows") or meta.get("download_limit_rows"), 0)
    confirmed_total = _safe_int_for_download(
        meta.get("row_count_total_for_analysis") or meta.get("expected_rows")
        or meta.get("row_count_total"), 0)
    incomplete = (expected > prepared or bool(meta.get("download_source_status"))
                  or (limit > 0 and prepared >= limit and confirmed_total != prepared))
    clean_meta = {
        key: meta[key] for key in (
            "analysis_type", "query_summary", "condition", "amount_label",
            "amount_priority", "flow", "business_terms", "table_key",
            "source_table_key", "current_table_followup", "ledger_summary", "balance_facts", "turnover_facts",
            "query_scope", "order_query_scope", "source_room_id",
        ) if key in meta
    }
    clean_meta.update(
        display_row_count=display_rows, analysis_row_count=prepared,
        row_count_total=prepared,
        analysis_scope="partial_source" if incomplete else "full_source",
    )
    ctx = _build_sims_analysis_context_from_df(
        full_df, result={}, action_name=action, params=params, meta=clean_meta)
    if ctx:
        ctx["analysis_scope"] = clean_meta["analysis_scope"]
        ctx["whole_table_facts"]["analysis_scope"] = clean_meta["analysis_scope"]
    return ctx


def _sims_analysis_ctx_cache() -> Dict[str, Dict[str, Any]]:
    """Return the compact per-table LLM analysis context cache."""
    ss = st.session_state
    cache = ss.get("__sims_analysis_ctx_by_table_key")
    if not isinstance(cache, dict):
        cache = {}
        ss["__sims_analysis_ctx_by_table_key"] = cache
    return cache


def _cache_sims_analysis_ctx_by_table_key(ctx: Any) -> str:
    """Store a compact SIMS analysis context by its table_key and return that key."""
    if not isinstance(ctx, dict) or ctx.get("kind") != "SIMS_ANALYSIS_CONTEXT_V1":
        return ""
    table_key = str(ctx.get("table_key") or "").strip()
    source_table_key = str(ctx.get("source_table_key") or "").strip()
    current_followup = bool(ctx.get("current_table_followup"))
    collision_blocked = False
    cache = _sims_analysis_ctx_cache()
    existing = cache.get(table_key) if table_key else None
    if current_followup and (not table_key or table_key == source_table_key):
        collision_blocked = True
    if current_followup and isinstance(existing, dict) and not bool(existing.get("current_table_followup")):
        collision_blocked = True
    try:
        log.info(
            "[sims.analysis.context] cache_key=%s table_key=%s source_table_key=%s action=%s collision_blocked=%s",
            table_key,
            table_key,
            source_table_key,
            str(ctx.get("action") or ""),
            collision_blocked,
        )
    except Exception:
        pass
    if collision_blocked:
        return ""
    if not table_key:
        return ""
    cache[table_key] = dict(ctx)
    return table_key


def _normalize_sims_action_name(value: Any) -> str:
    """Normalize harmless spacing differences in SIMS action labels."""
    return re.sub(r"\s+", " ", str(value or "").strip())


def _sims_clicked_llm_context_mismatch(
    ctx: Any,
    clicked_table_key: str = "",
    clicked_action: str = "",
) -> str:
    """Return a mismatch reason when a clicked table cannot use the selected context."""
    if not isinstance(ctx, dict) or ctx.get("kind") != "SIMS_ANALYSIS_CONTEXT_V1":
        return "missing_context"
    try:
        for key in ("expired", "payload_expired", "is_expired", "data_expired", "table_expired"):
            value = ctx.get(key)
            if isinstance(value, str):
                if value.strip().lower() in ("true", "1", "yes", "expired"):
                    return "expired_context"
            elif bool(value):
                return "expired_context"
        status = str(ctx.get("status") or ctx.get("payload_status") or "").strip().lower()
        if status == "expired":
            return "expired_context"
    except Exception:
        pass
    clicked = str(clicked_table_key or "").strip()
    selected = str(ctx.get("table_key") or ctx.get("source_table_key") or "").strip()
    if clicked and selected and clicked != selected:
        return "table_key_mismatch"
    if clicked and not selected:
        return "context_table_key_missing"
    clicked_action_norm = _normalize_sims_action_name(clicked_action)
    selected_action_norm = _normalize_sims_action_name(ctx.get("action"))
    if clicked_action_norm and selected_action_norm and clicked_action_norm != selected_action_norm:
        return "action_mismatch"
    return ""


def _select_sims_analysis_ctx_for_table(
    *,
    table_key: str = "",
    action: str = "",
    meta: Optional[Dict[str, Any]] = None,
    download_df: Optional[pd.DataFrame] = None,
) -> Tuple[Optional[Dict[str, Any]], str]:
    """
    Select the LLM analysis context for the clicked table only.

    The global latest context is intentionally not used as a fallback here,
    because old table action buttons must not analyze a newer table.
    """
    table_key = str(table_key or "").strip()
    action = str(action or "").strip()
    meta = dict(meta or {})
    if not _result_analysis_enabled(action):
        return None, "unavailable"
    if action == "발주·입고 비교" and (
        not table_key or meta.get("table_key") != table_key or not meta.get("comparison_facts")
        or meta.get("full_source_verified") is not True or not isinstance(download_df, pd.DataFrame)
        or len(download_df) != meta.get("row_count_total")
    ):
        return None, "missing"

    if table_key:
        cached = _sims_analysis_ctx_cache().get(table_key)
        if isinstance(cached, dict) and cached.get("kind") == "SIMS_ANALYSIS_CONTEXT_V1":
            cached_copy = dict(cached)
            if action == "발주·입고 비교" and (
                not (cached_copy.get("whole_table_facts") or {}).get("comparison_facts")
                or any(cached_copy.get(key) != meta.get(key) for key in ("query_scope", "source_room_id"))
                or cached_copy.get("row_count") != len(download_df)
            ):
                return None, "mismatch"
            if not _sims_clicked_llm_context_mismatch(cached_copy, table_key, action):
                return cached_copy, "cache"

    if isinstance(download_df, pd.DataFrame) and not download_df.empty:
        selected_action = action or str(meta.get("action") or "").strip()
        selected_params = meta.get("params") if isinstance(meta.get("params"), dict) else {}
        ctx = (_build_full_source_analysis_ctx(
            download_df, action=selected_action, params=selected_params, meta=meta,
            display_rows=_safe_int_for_download(meta.get("display_row_count"), len(download_df)),
        ) if selected_action in {"입고명세 조회", "출고명세 조회"} else {})
        if not ctx:
            ctx = _build_sims_analysis_context_from_df(
                download_df, result={}, action_name=selected_action,
                params=selected_params, meta=meta)
        if isinstance(ctx, dict) and ctx.get("kind") == "SIMS_ANALYSIS_CONTEXT_V1":
            ctx["table_key"] = table_key or str(meta.get("table_key") or "").strip()
            ctx["source_table_key"] = str(meta.get("source_table_key") or "").strip()
            ctx["current_table_followup"] = bool(meta.get("current_table_followup"))
            _cache_sims_analysis_ctx_by_table_key(ctx)
            return dict(ctx), "rebuilt"

    return None, "missing"


def _analysis_frame_version(frame):
    # A stash key alone cannot detect replacement or an in-place change.
    digest = hashlib.sha256(str(tuple(frame.dtypes)).encode())
    # Bind ordered labels as well as values.
    index = frame.index
    dtypes = tuple(index.dtypes) if isinstance(index, pd.MultiIndex) else (index.dtype,)
    digest.update(repr((type(index), tuple(index.names), dtypes)).encode())
    # pandas may hash mixed object labels such as 1 and "1" identically.
    labels = index.map(repr) if index.inferred_type.startswith("mixed") else index
    digest.update(pd.util.hash_pandas_object(labels, index=False).values.tobytes())
    for col in frame:
        digest.update(pd.util.hash_pandas_object(frame[col], index=False).values.tobytes())
    return digest.hexdigest()


def _analysis_meaning(meta, profile, columns):
    """Describe the selected result, not the original grain of a derived table."""
    if meta.get("current_table_followup"):
        return {"행 단위": "현재표 처리 결과", "구분": sanitize_llm_text(meta.get("result_grain") or "")}
    summary = str(meta.get("summary_type") or "")
    grain = {
        "product_summary": "품목별", "product_forecast": "품목별", "product_stock_shortage": "품목별",
        "supplier_stock_shortage": "매입처별 배정", "salesperson_forecast": "영업사원별",
        "customer_forecast": "매출처별", "region_forecast": "지역별",
    }.get(summary)
    if meta.get("balance_facts"):
        grain = meta.get("balance_dimension") or "거래처별"
    elif profile["profile_id"] == "order_inbound_comparison":
        from app.services.order_inbound_comparison import KEY
        grain = "원천별 상세(집계구분 참조)" if "원천" in columns else " × ".join((KEY[0], KEY[3], KEY[5]))
    elif profile["profile_id"] == "master":
        grain = "마스터 등록 행"
    meaning = {"행 단위": grain} if grain else {}
    if meta.get("analysis_type") == "goods_master" and "삭제/사용여부" in columns:
        meaning["삭제/사용여부"] = "제품 목록에는 E도 포함. 사용중 필터는 별도 사용구분 0 기준."
    if summary == "supplier_stock_shortage":
        meaning.update({k: int(meta[k]) for k in ("product_count", "supplier_count")
                        if isinstance(meta.get(k), int)})
    if summary.endswith("_forecast"):
        meaning["진척률"] = "해당 월 현재매출 / 예상매출 (%)"
    roles = meta.get("analysis_roles") or {}
    for key, label in (("date", "업무일"), ("amount", "금액"), ("category", "구분")):
        if isinstance(roles.get(key), str) and roles[key] in columns:
            meaning[label] = roles[key]
    if meta.get("balance_facts"):
        meaning["잔고"] = "이월과 기말은 시점 금액, 입출금과 매출·매입은 기간 금액(원)"
    for key in ("evaluation_month", "date_from", "date_to", "month_from", "month_to", "policy_date"):
        if meta.get(key):
            meaning[key] = sanitize_llm_text(meta[key])
    return meaning


def _bind_analysis_source(payload):
    """Bind fresh delivery only. A history render cannot grant a new owner."""
    from app.services import erp_table_query_service as query
    from app.services.ssai_permission_policy import ACTION_PERMISSION_MAP, get_required_permission
    from app.sims.nlq.action_inventory import implemented_actions
    from app.sims.meta.erp_table_feature_registry import get_action_spec

    state = st.session_state
    meta, action = payload["meta"], payload["action"]
    key = meta["table_key"]
    def rejected(reason):
        log.info("[analysis.attachment] stage=bind reason=%s", reason)

    proof = state.get("__sims_export_table_provenance_by_key", {}).get(key)
    if not proof or not _result_analysis_enabled(action):
        return rejected("missing_proof_or_disabled")
    registered = get_action_spec(action)
    permission = (registered[0].required_permission if registered else
                  ACTION_PERMISSION_MAP.get(action.replace("사용자 목록", "사용자목록")))
    if not permission:
        # Some registered NLQ actions share a panel category but have no standalone menu.
        spec = next((s for s in implemented_actions() if s.canonical_action == action), None)
        if spec:
            permission = get_required_permission(category=spec.panel_category, action=action)
    if not permission:
        return rejected("unmapped_action")
    scope_key = (registered[0].result_scope_key if registered else "") or "query_scope"
    scope = meta.get(scope_key)
    if (query.scoped_action(action) or scope_key != "query_scope") and not scope:
        return rejected("missing_scope")
    if query.scoped_action(action) and (not proof.get("full_source_verified")
                                        or proof.get("source_room_id") != state.get("current_room")):
        return rejected("unverified_source_or_room")
    scope = query.query_scope(permission, expected=scope, fresh=False)
    frame = state["sims_export_tables"][key]
    parent = proof.get("source_table_key")
    if (not payload.get("id") or proof["event_id"] != payload["id"] or proof["action"] != action
            or (proof["user_id"], proof["company_id"], proof["room_id"]) !=
               (scope["user_id"], str(scope["company_id"]), state.get("current_room"))
            or bool(meta.get("current_table_followup")) != bool(parent) or key == parent):
        return rejected("event_or_owner_mismatch")
    if (_expected_analysis_row_count(meta, 0) != len(frame)
            or int(meta.get("db_total_count") or 0) > len(frame)
            or any(meta.get(k) for k in ("fetch_limited", "limit_hit", "source_limit_hit",
                                         "full_source_limit_hit", "download_source_status"))
            or meta.get("full_source_ready") is False or meta.get("full_source_verified") is False
            or meta.get("full_source_truncated") not in (None, False, "false", "False")
            or (meta.get("full_source_bounded") and meta.get("full_source_truncated") is None)):
        return rejected("incomplete_source")
    profile = build_sims_analysis_profile(action, meta=meta, columns=list(frame))
    if not parent and (meta.get("balance_facts") or meta.get("summary_type")):
        profile["screen_purpose"] = sanitize_llm_text(action)
    proof["attachment_analysis"] = dict(
        meaning=_analysis_meaning(meta, profile, frame.columns),
        permission=permission, scope=dict(scope), frame_id=id(frame), version=_analysis_frame_version(frame),
        title=sanitize_llm_text(payload.get("title") or action), profile=profile,
        conditions=build_query_scope_summary(params=payload.get("params"), meta=meta, profile=profile),
        parent=parent, rows=len(frame), action=action, message=payload["id"], room=proof["room_id"],
    )


def _selected_analysis_source(room, key, action, message_id):
    """Return the clicked result and a guard for every model boundary, without a fetch path."""
    from app.services import erp_table_query_service as query
    from app.services.chat_company_scope_policy import room_matches_company
    state = st.session_state
    if key.startswith("dashboard:"):
        from app.sims.views.dashboard_lite import dashboard_analysis_source, DASHBOARD_ANALYSIS_AREAS
        cache = state.get("__dashboard_lite_result") or {}
        room_id = state.get("current_room")
        event_key, separator, area = key[len("dashboard:"):].partition(":")
        def check_room():
            if not (_result_analysis_enabled(action)
                    and message_id and event_key == message_id
                    and (not separator or area in DASHBOARD_ANALYSIS_AREAS)
                    and room_id and room_id == state.get("current_room")
                    and room is _get_current_room_from_session()
                    and room_matches_company(room, cache.get("company_id"))):
                raise PermissionError
        check_room()
        frame, bound, check_cache = dashboard_analysis_source(cache, room_id, message_id, action, area=area)
        def check_dashboard():
            check_room()
            check_cache()
        return frame, bound, check_dashboard
    proof = state.get("__sims_export_table_provenance_by_key", {}).get(key) or {}
    recorded = proof.get("attachment_analysis")
    if not recorded:
        log.info("[analysis.attachment] stage=select reason=missing_binding")
        raise PermissionError
    bound = dict(recorded)
    scope = dict(bound["scope"])
    meta = dict(table_key=key, row_count_total=bound["rows"], current_table_followup=bool(bound["parent"]))

    def check():
        if not (_result_analysis_enabled(action)
                and room is _get_current_room_from_session() and room_matches_company(room, scope["company_id"])
                and state.get("current_room") == proof["room_id"] == bound["room"]
                and proof["user_id"] == scope["user_id"] and proof["company_id"] == str(scope["company_id"])
                and message_id and proof["event_id"] == message_id == bound["message"]
                and action == proof["action"] == bound["action"] and proof["table_key"] == key
                and proof.get("source_table_key") == bound["parent"]
                and state.get("__sims_export_table_provenance_by_key", {}).get(key) is proof
                and proof.get("attachment_analysis") == bound
                and (not query.scoped_action(action) or
                     (proof.get("query_scope") == scope and proof.get("full_source_verified") is True
                      and proof.get("source_room_id") == bound["room"]))):
            log.info("[analysis.attachment] stage=select reason=scope_or_message_mismatch")
            raise PermissionError
        query.query_scope(bound["permission"], expected=scope)
        source = _resolve_payload_full_download_source({"action": action}, meta)
        frame = source["df"]
        if not (source["provenance_status"] == "verified" and source["source_status"] == "full"
                and source["source_table_key"] == key and id(frame) == bound["frame_id"]
                and frame is state.get("sims_export_tables", {}).get(key) and frame.columns.is_unique
                and list(frame) == proof["columns"] and len(frame) == bound["rows"] == proof["rows"]
                and _analysis_frame_version(frame) == bound["version"]):
            log.info("[analysis.attachment] stage=select reason=source_changed_or_incomplete")
            raise PermissionError
        return frame

    return check(), bound, check


def _result_analysis_enabled(action):
    from app.sims.meta.erp_table_feature_registry import get_action_spec
    registered = get_action_spec(action)
    return not registered or registered[0].result_analysis_enabled


def _run_clicked_sims_llm_analysis(
    *,
    prompt: str,
    key_suffix: str,
    table_key: str = "",
    action: str = "",
    message_id: str = "",
    analysis_ctx: Optional[Dict[str, Any]] = None,
    context_source: str = "",
) -> None:
    """Run LLM analysis for the table that owns the clicked button."""
    if not _result_analysis_enabled(action):
        st.info("이 업무의 결과 분석은 아직 제공하지 않습니다.")
        return
    from app.services.erp_table_query_service import allow_result
    if not allow_result(action, analysis_ctx):
        st.warning("조회 당시 회사·권한이 변경되었습니다.")
        return
    runner = st.session_state.get("__sims_llm_analysis_runner")
    selected_table_key = str((analysis_ctx or {}).get("table_key") or (analysis_ctx or {}).get("source_table_key") or "").strip()
    selected_action = str((analysis_ctx or {}).get("action") or "").strip()
    selected_source_key = str((analysis_ctx or {}).get("source_table_key") or "").strip()
    mismatch = _sims_clicked_llm_context_mismatch(analysis_ctx, table_key, action)
    log.info(
        "[chat] LLM analysis clicked runner=%s key=%s clicked_message_id=%s clicked_table_key=%s clicked_action=%s selected_context_table_key=%s selected_context_action=%s selected_context_source_key=%s context_source=%s mismatch=%s",
        callable(runner),
        key_suffix,
        str(message_id or "")[:32],
        str(table_key or ""),
        str(action or ""),
        selected_table_key,
        selected_action,
        selected_source_key,
        str(context_source or ""),
        mismatch,
    )

    if not callable(runner):
        st.warning("LLM 분석 실행기가 아직 준비되지 않았습니다.")
        return
    if mismatch:
        st.warning("이 표의 분석 컨텍스트를 찾을 수 없어 LLM 분석을 실행하지 않았습니다.")
        return

    try:
        runner(
            prompt,
            analysis_ctx_override=analysis_ctx,
            clicked_table_key=str(table_key or "").strip(),
            clicked_action=str(action or "").strip(),
            clicked_message_id=str(message_id or "").strip(),
        )
    except TypeError:
        log.exception("[chat] LLM runner does not accept table-scoped context")
        st.error("LLM 분석 실행기가 표별 컨텍스트를 지원하지 않습니다.")
    except Exception:
        log.exception("[chat] LLM analysis failed")
        st.error("LLM 분석 중 오류가 발생했습니다.")

# SIMS 뷰 함수가 반환한 결과를 채팅 컨텍스트에 올릴 표준 컨테이너로 변환하는 함수
# - 위 _normalize_result_for_chat()로 표준 payload로 변환한 후, LLM이 소비하기 좋은 JSON 컨테이너 + 텍스트로 변환한다.
# - 세션 상태에 '최신 1개 컨텍스트'를 저장한다.
# - 반환값은 컨텍스트 패키지(dict)로, 내부에 원본 payload/result 뿐만 아니라 LLM용 JSON 컨테이너와 텍스트 설명이 포함된다.
def _analysis_query_params_from_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    for candidate in (payload.get("params"), payload.get("args"),
                      meta.get("params")):
        if isinstance(candidate, dict):
            return candidate
    return {}


def _build_sims_context_from_result(
    result: Dict[str, Any],
    action_name: str,
    params: Dict[str, Any],
    df_llm: pd.DataFrame,
) -> Dict[str, Any]:
    """
    SIMS 결과(DataFrame)를 LLM이 소비하기 좋은 JSON 컨테이너 + 텍스트로 변환하고,
    세션 상태에 '최신 1개 컨텍스트'를 저장한다.
    """
    ss = st.session_state
    hospital_started = time.perf_counter() if action_name == "병원발주계산" else None

    def log_hospital_context(stage: str, rows: int) -> None:
        if hospital_started is not None:
            log.info("[hospital.context_perf] stage=%s elapsed_ms=%.1f rows=%s",
                     stage, (time.perf_counter() - hospital_started) * 1000, rows)

    # 0) 기본 값
    cols = [str(c) for c in df_llm.columns]
    now = dt.datetime.now()

    # 🔹 원본 meta 중 LLM 분석에 필요한 요약/집계 정보는 보존한다.
    # - 예전에는 TopN/source 정도만 넘겨서 summary_md, *_counts 등이 LLM에 전달되지 않았다.
    # - 큰 원본(df/records/columns)은 제외하고, JSON 직렬화 가능한 작은 meta만 보존한다.
    original_meta = dict(result.get("meta") or {})
    meta: Dict[str, Any] = {}

    def _is_json_safe_meta_value(v: Any) -> bool:
        if isinstance(v, pd.DataFrame):
            return False
        if callable(v):
            return False
        try:
            json.dumps(v, ensure_ascii=False, default=str)
            return True
        except Exception:
            return False

    drop_meta_keys = {
        "df",
        "df_display",
        "data",
        "records",
        "columns",
        "html",
        "style",
        "styler",
    }

    for k, v in original_meta.items():
        sk = str(k)
        if sk in drop_meta_keys:
            continue

        # 내부 제어 플래그는 LLM에 불필요하다.
        # 단, source/action/summary/summary_md/counts 등 일반 meta는 보존된다.
        if sk.startswith("_"):
            continue

        if not _is_json_safe_meta_value(v):
            continue

        # 긴 문자열은 요약/프롬프트 오염 방지를 위해 제한한다.
        if isinstance(v, str) and len(v) > 6000:
            v = v[:6000] + "\n...(meta 문자열 길이 제한으로 이후 생략)"

        # 너무 큰 dict/list는 대표 요약만 보존한다.
        if isinstance(v, (dict, list, tuple)):
            try:
                raw = json.dumps(v, ensure_ascii=False, default=str)
                if len(raw) > 12000:
                    v = {
                        "_omitted": True,
                        "reason": "meta value too large",
                        "length": len(raw),
                    }
            except Exception:
                continue

        meta[sk] = v

    meta.setdefault("source", original_meta.get("source") or "SIMS")

    #  === 1-1) 전체 DataFrame 확보 (집계/요약용, 주로 로그/텍스트 컨텍스트 용도) ===
    base_df = result.get("df")
    if not isinstance(base_df, pd.DataFrame):
        base_df = df_llm
    if action_name in ("병원발주계산", "발주 계산") and isinstance(base_df, pd.DataFrame):
        # pandas propagates/deep-copies large edit/reference attrs on every analysis slice.
        base_df = pd.DataFrame(base_df, copy=False)

    # 🔴 total_rows 를 '전체 DF' 기준으로 계산 (df_llm 길이 X)
    if isinstance(base_df, pd.DataFrame):
        try:
            total_rows = int(result.get("count") or len(base_df))
        except Exception:
            total_rows = len(base_df)
    else:
        # 그래도 없으면 df_llm 기준으로라도 계산
        try:
            total_rows = int(result.get("count") or len(df_llm))
        except Exception:
            total_rows = len(df_llm)

    # === 1-2) 부서 컬럼 찾아보기 (meta 우선, 없으면 컬럼명으로 추론) ===
    dept_col = meta.get("부서컬럼")
    if not dept_col and isinstance(base_df, pd.DataFrame):
        for cand in ["부서명", "부서", "부서 명"]:
            if cand in base_df.columns:
                dept_col = cand
                break
        # 그래도 없으면 코드라도 사용
        if not dept_col:
            for cand in ["부서 상세코드", "부서코드"]:
                if cand in base_df.columns:
                    dept_col = cand
                    break

    include_dept_summary = str(action_name or "").strip() == "부서별 사용자 수"


    # === 1-3) (선택) 부서별 인원 수 집계 (전체 DF 기준, LLM JSON이 아닌 로그/텍스트용) ===
    dept_counts_df = None
    if include_dept_summary and dept_col and isinstance(base_df, pd.DataFrame) and dept_col in base_df.columns:
        try:
            dept_counts_df = (
                base_df.groupby(dept_col, dropna=False)
                .size()
                .reset_index(name="인원수")
            )
        except Exception:
            log.exception("[SIMS_CTX] dept aggregation failed")

    # 🔹 LLM 에 넘길 샘플 행 수는 별도로 제한 (토큰/속도 최적화)
    #    → 전체 건수(total_rows)는 base_df 기준이므로 df_llm을 줄여도 전체 통계에는 영향 없음
    if isinstance(df_llm, pd.DataFrame):
        pass
#        df_llm = df_llm.head(80)  # 필요시 50/100 등으로 조정 가능

    # 🔹 meta 에 전체/샘플 정보 명시적으로 기록
    meta.setdefault("action", action_name)
    meta.setdefault("params", params)
    meta.setdefault("generated_at", now.isoformat(timespec="seconds"))

    # ✅ 여기서만은 '강제 덮어쓰기'가 맞음 (예전 잘못된 값/키 무시)
    meta["row_count_total"] = int(total_rows)                  # 전체 행 수
    meta.setdefault("row_count", int(total_rows))              # 없으면 전체로
    meta["sample_rows"] = int(len(df_llm))                     # 실제 LLM 샘플 길이

    # 2) 2) LLM 용 JSON 컨테이너 (records는 위에서 head()로 제한된 df_llm 기반)
    data_container: Dict[str, Any] = {
        "columns": cols,
        "records": df_llm.to_dict(orient="records"),
        "meta": meta,   # 🔴 위에서 만든 meta 그대로 사용
    }
    log_hospital_context("sample_ready", len(df_llm))

    # 🔹 (선택) 거래처/영업사원 등 추가 집계도 JSON 안에 넣어둔다.
    #     - records는 샘플일 수 있으므로, "전체 집계"가 필요한 질문은 여기 aggregations를 우선 사용하도록 유도
    try:
        cols2 = list(map(str, base_df.columns))

        def _clean_series(col: str):
            s = base_df[col]
            # dropna → str → strip → 빈값 제거 (NaN이 "nan" 문자열로 변하는 것 방지)
            s2 = s.dropna().astype(str).str.strip()
            return s2[s2 != ""]

        # 1) 영업사원 집계 (거래처 마스터에서 자주 필요)
        sales_name_col = next((c for c in cols2 if "영업사원명" in c), None)
        sales_code_col = next((c for c in cols2 if "영업사원코드" in c), None)
        if sales_name_col or sales_code_col:
            col_for_count = sales_code_col or sales_name_col
            s_sales = _clean_series(col_for_count)
            sales_distinct = int(s_sales.nunique()) if len(s_sales) else 0
            top20 = s_sales.value_counts().head(20).to_dict() if len(s_sales) else {}
            data_container.setdefault("aggregations", {})["sales_reps"] = {
                "column": col_for_count,
                "name_column": sales_name_col,
                "code_column": sales_code_col,
                "distinct_count": sales_distinct,
                "top20": top20,
            }

        # 2) 거래처 분류(종류/등급/그룹) 집계
        kind_col = next((c for c in cols2 if c == "거래처종류명" or ("거래처" in c and "종류" in c and "명" in c)), None)
        rank_col = next((c for c in cols2 if c == "거래처등급명" or ("거래처" in c and "등급" in c and "명" in c)), None)
        group_col = next((c for c in cols2 if c == "거래처그룹명" or ("거래처" in c and "그룹" in c and "명" in c)), None)

        def _attach_counts(key: str, col: str | None):
            if not col:
                return
            s = _clean_series(col)
            data_container.setdefault("aggregations", {})[key] = {
                "column": col,
                "distinct_count": int(s.nunique()) if len(s) else 0,
                "top20": s.value_counts().head(20).to_dict() if len(s) else {},
            }

        _attach_counts("vendor_kind", kind_col)
        _attach_counts("vendor_rank", rank_col)
        _attach_counts("vendor_group", group_col)

    except Exception:
        log.exception("[sims.ctx] build aggregations failed")
    log_hospital_context("aggregations_ready", int(total_rows))

    #     - LLM 에게는 "records 는 샘플, aggregations.by_department.rows 는 전체 집계" 라고 안내할 예정
    if include_dept_summary and dept_counts_df is not None and dept_col:
        data_container.setdefault("aggregations", {})
        data_container["aggregations"]["by_department"] = {
            "column": dept_col,
            "rows": dept_counts_df.to_dict(orient="records"),
        }
        
    # (옵션) 디버그용 로그: meta 에 뭐가 들어갔는지 확인
    try:
        log.debug(
            "[SIMS_CTX_DEBUG] meta.row_count=%r, row_count_total=%r, sample_rows=%r",
            meta.get("row_count"),
            meta.get("row_count_total"),
            meta.get("sample_rows"),
        )
    except Exception:
        pass

    # 3) 텍스트 버전 구성
    # 3-1) 샘플 CSV (상위 20행)
    sample_rows = min(len(df_llm), 20)
    csv_buf = io.StringIO()
    df_llm.head(sample_rows).to_csv(csv_buf, index=False)
    csv_text = csv_buf.getvalue().strip()

    # 3--2) 부서별 인원수 요약 텍스트 (전체 DF 기준, 사람/로그용 설명)
    dept_summary_text = ""
    if dept_counts_df is not None and not dept_counts_df.empty:
        dept_buf = io.StringIO()
        dept_counts_df.to_csv(dept_buf, index=False)
        dept_summary_text = (
            f"\n\n[부서별 인원 수 요약 (전체 {total_rows}행 기준)]\n"
            f"{dept_buf.getvalue().strip()}"
        )

    # 3-3) 최종 컨텍스트 텍스트
    header = (
        "SIMS ERP 데이터 컨텍스트입니다.\n"
        f"- action = {action_name}\n"
        f"- 샘플 행 수(sample_rows) = {len(df_llm)}\n"
    )

    ctx_text = header
    if dept_summary_text:
        ctx_text += dept_summary_text

    ctx_text += "\n\n[상위 행 CSV 샘플]\n" + csv_text

    # 3-4) LLM 분석 전용 컨텍스트 생성
    # 화면용 표와 분리해서, LLM은 최신 분석용 컨텍스트만 보게 한다.

    prev_analysis_ctx = ss.get("__sims_analysis_ctx")

    analysis_ctx: Dict[str, Any] = {}
    try:
        analysis_ctx = _build_sims_analysis_context_from_df(
            base_df,
            result=result,
            action_name=action_name,
            params=params,
            meta=meta,
        )
        log_hospital_context("analysis_ready", int(total_rows))
    

        if analysis_ctx:
            try:
                if not analysis_ctx.get("analysis_profile_id"):
                    profile = build_sims_analysis_profile(
                        action_name,
                        params=params,
                        meta=meta,
                        columns=list(base_df.columns) if isinstance(base_df, pd.DataFrame) else [],
                    )
                    analysis_ctx["analysis_profile_id"] = profile.get("profile_id")
                    analysis_ctx["screen_purpose"] = profile.get("screen_purpose")
                    analysis_ctx["query_scope_summary"] = build_query_scope_summary(
                        params=params,
                        meta=meta,
                        profile=profile,
                    )
                    analysis_ctx["analysis_focus"] = profile.get("analysis_focus") or []
                    analysis_ctx["analysis_response_mode"] = profile.get("response_mode")
                    analysis_ctx["sensitive_columns_removed"] = profile.get("sensitive_columns") or []
            except Exception:
                log.exception("[SIMS_ANALYSIS_PROFILE] enrich failed")

            is_current_table_followup = bool(meta.get("current_table_followup"))
            source_table_key = str(meta.get("source_table_key") or "").strip()
            table_key = str(meta.get("table_key") or "").strip()

            analysis_ctx["current_table_followup"] = is_current_table_followup
            analysis_ctx["source_table_key"] = source_table_key
            analysis_ctx["table_key"] = table_key

            # 현재표 후속 파생표(TOP/상세표)가 만들어져도,
            # LLM이 "현재표 ..." 후속분석을 할 때 볼 원본 분석 컨텍스트는 따로 유지한다.
            if is_current_table_followup:
                if (
                    source_table_key
                    and not isinstance(ss.get("__sims_current_table_source_analysis_ctx"), dict)
                    and isinstance(prev_analysis_ctx, dict)
                ):
                    ss["__sims_current_table_source_analysis_ctx"] = prev_analysis_ctx
            else:
                ss["__sims_current_table_source_analysis_ctx"] = analysis_ctx

            data_container = analysis_ctx
            ctx_text = str(analysis_ctx.get("analysis_text") or ctx_text)
            _cache_sims_analysis_ctx_by_table_key(analysis_ctx)
            log.debug(
                "[SIMS_ANALYSIS_CTX_UPDATED] action=%s rows=%s cols=%s risk_top=%s current_followup=%s source_key=%s",
                action_name,
                analysis_ctx.get("row_count"),
                analysis_ctx.get("column_count"),
                len(analysis_ctx.get("risk_products_top") or []),
                is_current_table_followup,
                source_table_key,
            )


    except Exception:
        log.exception("[SIMS_ANALYSIS_CTX] build failed")

    ctx_pack: Dict[str, Any] = {
        "text": ctx_text,
        "data": data_container,
        "action": action_name,
        "params": params,
        "ts": now.timestamp(),
    }

    # 4) 세션에 저장 — dict 그대로 유지
    try:
        ss["__sims_ctx"] = ctx_pack
        ss["__sims_context"] = ctx_pack
        ss["__sims_context_obj"] = ctx_pack
        ss[KEY_SIMS_CTX] = ctx_pack
        ss["__sims_context_text"] = ctx_text

        if analysis_ctx:
            ss["__sims_analysis_ctx"] = analysis_ctx
            ss["__sims_latest_analysis_key"] = analysis_ctx.get("analysis_key")

        ss.pop("__sims_ctx_hash", None)
        ss["__sims_ctx_dirty"] = True
        ss["__chat_has_new"] = True
    except Exception:
        pass

    # 5) 로그
    try:
        if log.isEnabledFor(logging.DEBUG):
            preview = ctx_text.replace("\n", " ⏎ ")
            if len(preview) > 220:
                preview = preview[:220] + "…"
            log.debug(
                "[SIMS_CTX_UPDATED] action=%s rows=%s cols=%s preview=%s",
                action_name, total_rows, len(cols), preview,
            )
    except Exception:
        pass

    log_hospital_context("context_complete", int(total_rows))

    return ctx_pack

# SIMS 결과를 채팅 컨텍스트에 올릴 때, DataFrame을 CSV/XLSX로 다운로드할 수 있게 변환하는 함수
# - DataFrame을 CSV/XLSX로 변환해서, io.BytesIO 객체로 반환한다.
# - 이 함수는 다운로드 직전에 호출하는 것을 권장한다 (화면 렌더링용 df_display에는 원본 데이터를 유지하는 것이 좋음).
def _write_supplier_stock_shortage_excel_if_any(writer: Any, df: pd.DataFrame) -> bool:
    attrs = getattr(df, "attrs", {}) if isinstance(df, pd.DataFrame) else {}
    detail_df = attrs.get("supplier_detail_df") if isinstance(attrs, dict) else None
    if not isinstance(detail_df, pd.DataFrame):
        detail_key = str((attrs or {}).get("supplier_detail_key") or "").strip()
        detail_store = st.session_state.get("__sims_supplier_stock_shortage_detail_tables") or {}
        if detail_key and isinstance(detail_store, dict):
            detail_df = detail_store.get(detail_key)
    if not isinstance(detail_df, pd.DataFrame) or detail_df.empty:
        return False
    summary_df = _sanitize_dataframe_for_excel(df)
    detail_excel_df = _sanitize_dataframe_for_excel(detail_df)
    summary_df.to_excel(writer, index=False, sheet_name="매입처별요약")
    detail_excel_df.to_excel(writer, index=False, sheet_name="제품매입처상세")
    _apply_sims_excel_number_formats(writer, summary_df, "매입처별요약")
    _apply_sims_excel_number_formats(writer, detail_excel_df, "제품매입처상세")
    return True


def _make_table_downloads(df: pd.DataFrame) -> Tuple[io.BytesIO, io.BytesIO]:
    from app.services.utils import trim_result_text
    from app.ui.hospital_order_calculation_display import write_hospital_excel_if_any
    csv_buf = io.BytesIO()
    xlsx_buf = io.BytesIO()

    # CSV는 Excel에서 바로 열 수 있도록 UTF-8 + BOM으로 인코딩
    csv_text = prepare_result_dates(trim_result_text(df)).to_csv(index=False)
    csv_buf.write(csv_text.encode("utf-8-sig")) # BOM 포함 UTF-8로 인코딩
    csv_buf.seek(0)

    excel_df = df.copy()
    for col in excel_df:
        if resolve_sims_numeric_display_kind(col) == "fixed2":
            excel_df[col] = excel_df[col].map(lambda value: None if pd.isna(value) else _sanitize_excel_value(value))
    with pd.ExcelWriter(xlsx_buf, engine="openpyxl") as writer:
        from app.ui.order_calculation_presentation import write_order_excel_if_any
        if not write_hospital_excel_if_any(
            writer, excel_df, sanitize=_sanitize_dataframe_for_excel,
            format_sheet=_apply_sims_excel_number_formats,
        ) and not _write_supplier_stock_shortage_excel_if_any(writer, excel_df) and not write_order_excel_if_any(
            writer, excel_df, sanitize=_sanitize_dataframe_for_excel, format_sheet=_apply_sims_excel_number_formats,
        ):
            excel_df = _sanitize_dataframe_for_excel(excel_df)
            excel_df.to_excel(writer, index=False, sheet_name="SIMS")
            _apply_sims_excel_number_formats(writer, excel_df, "SIMS")
    xlsx_buf.seek(0)
    return csv_buf, xlsx_buf

def _safe_int_for_download(value: Any, default: int = 0) -> int:
    try:
        if value is None:
            return default
        return int(float(str(value).replace(",", "").strip()))
    except Exception:
        return default


def _download_params_from_item(item: Dict[str, Any], meta: Dict[str, Any]) -> Dict[str, Any]:
    """
    다운로드용 조회 파라미터 추출.
    item.params를 우선 사용하고, 없으면 meta.params를 사용한다.
    """
    params = item.get("params")
    if not isinstance(params, dict):
        params = meta.get("params") if isinstance(meta.get("params"), dict) else {}

    out = dict(params or {})

    # 화면용 top=200이 들어있어도 export 함수에서 다시 덮어쓰지만,
    # 혼동 방지를 위해 여기서 제거한다.
    out.pop("top", None)

    # 내부/렌더링 전용 키 제거
    for k in list(out.keys()):
        sk = str(k)
        if sk.startswith("__") or sk.startswith("_push"):
            out.pop(k, None)

    return out


def _expected_analysis_row_count(meta: Dict[str, Any], fallback_rows: int) -> int:
    """
    LLM 전체 집계에서 계산된 전체 건수 추출.
    """
    if not isinstance(meta, dict):
        return fallback_rows

    direct = (
        meta.get("row_count_total_for_analysis")
        or meta.get("analysis_row_count")
        or meta.get("row_count_total")
        or meta.get("row_count")
    )
    n = _safe_int_for_download(direct, 0)
    if n > 0:
        return n

    for key in (
        "in_detail_summary",
        "out_detail_summary",
        "trans_doc_summary",
        "tax_doc_summary",
        "monthly_stock_detail_summary",
    ):

        d = meta.get(key)
        if isinstance(d, dict):
            n = _safe_int_for_download(d.get("row_count_total") or d.get("row_count"), 0)
            if n > 0:
                return n

    return fallback_rows


def _partial_download_source_status(
    meta: Dict[str, Any],
    *,
    prepared_rows: int,
    expected_rows: int,
) -> str:
    """Classify an incomplete source only when an applied cap is explicit."""
    prepared = max(0, _safe_int_for_download(prepared_rows, 0))
    expected = max(0, _safe_int_for_download(expected_rows, 0))
    if expected <= 0 or expected <= prepared:
        return ""

    applied_limit = 0
    for key in ("download_limit_rows", "applied_download_limit_rows"):
        applied_limit = _safe_int_for_download(meta.get(key), 0)
        if applied_limit > 0:
            break

    if (
        applied_limit > 0
        and meta.get("limit_hit") is True
        and prepared == applied_limit
        and expected > prepared
    ):
        return "partial_limit"
    return "partial_unverified"


def _record_io_full_source_limit_meta(
    meta: Dict[str, Any],
    *,
    action: str,
    prepared_rows: int,
    expected_rows: int,
    applied_limit_rows: int,
) -> str:
    """Record an IO export cap only at the full-source query/cache boundary."""
    if str(action or "").strip() != "출고명세 조회":
        return ""

    prepared = max(0, _safe_int_for_download(prepared_rows, 0))
    expected = max(0, _safe_int_for_download(expected_rows, 0))
    applied_limit = max(0, _safe_int_for_download(applied_limit_rows, 0))
    if applied_limit <= 0:
        return ""

    meta["applied_download_limit_rows"] = applied_limit
    meta["download_limit_rows"] = applied_limit
    meta["download_row_count"] = prepared
    meta["prepared_rows"] = prepared
    if expected > 0:
        meta["expected_rows"] = expected
    meta["limit_hit"] = bool(
        expected > prepared and prepared == applied_limit
    )
    meta.setdefault("source_call_count", 0)

    source_status = _partial_download_source_status(
        meta,
        prepared_rows=prepared,
        expected_rows=expected,
    )
    if source_status:
        meta["download_source_status"] = source_status
    return source_status


def _record_io_full_source_query_meta(meta: Dict[str, Any]) -> None:
    """Count one actual export query without counting cache reuse as a source call."""
    try:
        current = int(meta.get("source_call_count") or 0)
    except Exception:
        current = 0
    meta["source_call_count"] = current + 1
    meta["full_source_query_count"] = int(meta.get("full_source_query_count") or 0) + 1


def _canonical_sims_action(
    item: Dict[str, Any],
    meta: Dict[str, Any],
    requested_action: Any = "",
) -> str:
    """Prefer the action embedded by the producer over a later UI selection."""
    return str(
        item.get("action")
        or meta.get("action")
        or requested_action
        or item.get("title")
        or ""
    ).strip()


def _download_source_context(
    item: Dict[str, Any],
    meta: Dict[str, Any],
    *,
    table_key: str = "",
) -> Dict[str, Any]:
    """Build a minimal, non-display download ownership context."""
    runtime = _chat_runtime_log_context()

    def _first(*values: Any) -> str:
        for value in values:
            normalized = str(value or "").strip()
            if normalized:
                return normalized
        return ""

    context = {
        "user_id": _first(meta.get("user_id"), item.get("user_id"), runtime.get("user_id")),
        "company_id": _first(
            meta.get("_ssai_company_id"), meta.get("company_id"),
            item.get("_ssai_company_id"), item.get("company_id"), runtime.get("company_id"),
        ),
        "room_id": _first(meta.get("room_id"), item.get("room_id"), runtime.get("room_id")),
        "action": _canonical_sims_action(item, meta),
        "table_key": _first(table_key, meta.get("download_table_key"), meta.get("table_key"), item.get("table_key")),
        "event_id": _first(meta.get("dashboard_event_id"), item.get("id")),
    }
    if meta.get("query_scope"):
        context["query_scope"] = dict(meta["query_scope"])
        if meta.get("source_room_id"):
            context["source_room_id"] = meta["source_room_id"]
        context["row_count_total"] = meta.get("row_count_total")
        if meta.get("balance_summary") or meta.get("turnover_params"):
            for key in ("balance_dimension", "balance_staff_catalog", "balance_reference_key", "balance_result_key"):
                if key in meta:
                    context[key] = meta[key]
            if meta.get("balance_query_id"):
                context["balance_query_id"] = meta["balance_query_id"]
                context["balance_condition"] = meta.get("balance_condition", "전체")
            context["balance_period"] = {k: (meta.get("balance_period") or item.get("params") or {}).get(k)
                                         for k in ("date_from", "date_to", "period_mode", "balance_basis", "filters")}
        context["analysis_roles"] = dict(meta.get("analysis_roles") or {})
        for key in ("date_columns", "integer_columns", "pinned_columns", "exact_columns", "decimal_columns"):
            context[key] = list(meta.get(key) or ())
        context["full_source_verified"] = meta.get("full_source_verified") is True
        for key in ("turnover_params", "turnover_dimension", "turnover_detail", "turnover_result_rows", "turnover_vendor_count", "turnover_facts", "turnover_result_conditions"):
            if key in meta:
                context[key] = meta[key]
        if "unrestricted_link_counts" in meta:
            context["unrestricted_link_counts"] = meta["unrestricted_link_counts"] is True
    for key in ("result_metric", "result_grain", "filter_column", "filter_value"):
        value = str(meta.get(key) or "").strip()
        if value:
            context[key] = value
    for key in (
        "applied_download_limit_rows",
        "download_limit_rows",
        "download_row_count",
        "download_column_count",
        "download_columns",
        "prepared_rows",
        "expected_rows",
        "limit_hit",
        "download_source_status",
        "source_call_count",
    ):
        if key in meta:
            context[key] = meta.get(key)
    return context


def _stash_sims_export_provenance(
    table_key: str,
    export_df: pd.DataFrame,
    item: Dict[str, Any],
    meta: Dict[str, Any],
) -> None:
    """Store ownership metadata beside, never inside, the export DataFrame stores."""
    if not table_key or not isinstance(export_df, pd.DataFrame):
        return
    provenance = _download_source_context(item, meta, table_key=table_key)
    if meta.get("current_table_followup") and meta.get("source_table_key"):
        provenance["source_table_key"] = meta["source_table_key"]
    provenance["rows"] = int(len(export_df))
    provenance["columns"] = [str(column) for column in export_df.columns]
    try:
        st.session_state.setdefault("__sims_export_table_provenance_by_key", {})
        store = st.session_state["__sims_export_table_provenance_by_key"]
        existing = store.get(table_key) if isinstance(store, dict) else None
        existing_action = str((existing or {}).get("action") or "").strip()
        new_action = str(provenance.get("action") or "").strip()
        if existing_action and new_action and existing_action != new_action:
            log.warning(
                "[chat.download.provenance] action overwrite blocked table_key=%s existing=%s requested=%s",
                table_key,
                existing_action,
                new_action,
            )
            return
        store[table_key] = provenance
        if meta.get("order_vendor_recalculation_token"):
            from app.services.order_vendor_recalculation import bind_table
            bind_table(meta, provenance)
    except Exception:
        log.warning("[chat.download.provenance] export provenance cache failed")


def _download_source_provenance_matches(
    provenance: Any,
    expected_context: Dict[str, Any],
    *,
    candidate_rows: int,
    candidate_columns: tuple[str, ...] = (),
) -> tuple[bool, str]:
    """Reject a foreign export cache without logging identifiers."""
    if not isinstance(provenance, dict):
        return True, "legacy_unverified"

    for key in ("user_id", "company_id", "room_id", "action", "table_key"):
        expected = str(expected_context.get(key) or "").strip()
        actual = str(provenance.get(key) or "").strip()
        if expected and actual and expected != actual:
            return False, f"{key}_mismatch"

    stored_rows = _safe_int_for_download(provenance.get("rows"), 0)
    if stored_rows > 0 and stored_rows != candidate_rows:
        return False, "row_count_mismatch"
    stored_columns = tuple(str(column) for column in (provenance.get("columns") or ()))
    if stored_columns and candidate_columns and stored_columns != candidate_columns:
        return False, "column_projection_mismatch"
    return True, "verified"


def _export_candidate_covers_display(
    candidate: Any,
    display_df: Any,
    *,
    expected_column_count: int = 0,
    display_column_sources: Optional[Dict[str, str]] = None,
) -> bool:
    """Require an export source to preserve both rows and the visible projection."""
    if not isinstance(candidate, pd.DataFrame) or candidate.empty:
        return False
    if isinstance(display_df, pd.DataFrame):
        if len(candidate) < len(display_df):
            return False
        display_columns = {str(column) for column in display_df.columns}
        candidate_columns = {str(column) for column in candidate.columns}
        sources = display_column_sources or {}
        if not isinstance(sources, dict) or any(
            str(display) not in display_columns or not isinstance(source, str) or not source
            for display, source in sources.items()
        ):
            return False
        if not {str(sources.get(column, column)) for column in display_columns}.issubset(candidate_columns):
            return False
    return expected_column_count <= 0 or len(candidate.columns) >= expected_column_count


def _resolve_payload_full_download_source(
    item: Dict[str, Any],
    meta: Dict[str, Any],
    *,
    display_df: Optional[pd.DataFrame] = None,
) -> Dict[str, Any]:
    """Resolve a verified full export source without promoting a display slice."""
    display_rows = int(len(display_df)) if isinstance(display_df, pd.DataFrame) else 0
    expected_rows = _expected_analysis_row_count(meta, display_rows)
    expected_column_count = _safe_int_for_download(meta.get("download_column_count"), 0)
    table_key = str(meta.get("table_key") or item.get("table_key") or "").strip()
    result: Dict[str, Any] = {
        "df": None,
        "source_name": "not_found",
        "source_status": "not_found",
        "source_table_key": table_key,
        "source_rows": 0,
        "expected_rows": expected_rows,
        "provenance_status": "not_found",
    }
    if is_tableless_result(item, meta) or (isinstance(item.get('df'), pd.DataFrame) and item['df'].empty):
        return {**result, 'expected_rows': 0, 'source_status': 'no_table', 'source_table_key': ''}

    # Current-table follow-ups may use only their own verified export source. They must
    # never borrow a parent/history payload or a different table key.
    current_table_followup = bool(meta.get("current_table_followup"))

    partial_seen = False
    partial_source_rows = 0
    partial_source_name = ""
    partial_source_table_key = table_key
    partial_provenance_status = "not_found"
    expected_context = _download_source_context(item, meta, table_key=table_key)
    candidates: list[tuple[pd.DataFrame, str, str, Any]] = []
    try:
        if not current_table_followup:
            for scope_name, scope in (("payload", item), ("meta", meta)):
                for key in ("df_full", "download_df", "export_df"):
                    value = scope.get(key)
                    if isinstance(value, pd.DataFrame) and not value.empty:
                        candidates.append((value, f"{scope_name}.{key}", table_key, None))

        table_keys: list[str] = []
        source_key_values = (meta.get("table_key"), item.get("table_key")) if current_table_followup else (
            meta.get("table_key"), item.get("table_key"),
            meta.get("download_table_key"), item.get("download_table_key"),
        )
        for key in source_key_values:
            normalized = str(key or "").strip()
            if normalized and normalized not in table_keys:
                table_keys.append(normalized)

        provenance_store = st.session_state.get("__sims_export_table_provenance_by_key")
        for candidate_key in table_keys:
            for store_name in ("sims_export_tables", "__sims_export_tables_by_key"):
                store = st.session_state.get(store_name)
                value = store.get(candidate_key) if isinstance(store, dict) else None
                if isinstance(value, pd.DataFrame) and not value.empty:
                    provenance = provenance_store.get(candidate_key) if isinstance(provenance_store, dict) else None
                    candidates.append((value, f"{store_name}.{candidate_key}", candidate_key, provenance))

        if not current_table_followup:
            payload_df = item.get("df")
            if isinstance(payload_df, pd.DataFrame) and not payload_df.empty:
                candidates.append((payload_df, "payload.df", table_key, None))

        for candidate, source_name, candidate_key, provenance in candidates:
            rows = int(len(candidate))
            candidate_context = dict(expected_context)
            candidate_context["table_key"] = str(candidate_key or table_key or "").strip()
            if current_table_followup and (
                not isinstance(provenance, dict)
                or str(provenance.get("table_key") or "").strip() != table_key
            ):
                continue
            provenance_ok, provenance_status = _download_source_provenance_matches(
                provenance,
                candidate_context,
                candidate_rows=rows,
                candidate_columns=tuple(str(column) for column in candidate.columns),
            )
            if not provenance_ok:
                log.info(
                    "[chat.download.source] source_rejected=%s expected_rows=%s source_rows=%s provenance=%s",
                    source_name,
                    expected_rows,
                    rows,
                    provenance_status,
                )
                continue

            if not _export_candidate_covers_display(
                candidate,
                display_df,
                expected_column_count=expected_column_count,
                display_column_sources=meta.get("display_column_sources"),
            ):
                partial_seen = True
                if rows >= partial_source_rows:
                    partial_source_rows = rows
                    partial_source_name = source_name
                    partial_source_table_key = candidate_key or table_key
                    partial_provenance_status = "column_projection_incomplete"
                continue

            is_complete = expected_rows <= 0 or rows >= expected_rows
            if expected_rows > display_rows and not is_complete:
                partial_status = _partial_download_source_status(
                    meta,
                    prepared_rows=rows,
                    expected_rows=expected_rows,
                )
                if partial_status == "partial_limit":
                    result.update(
                        {
                            "df": candidate,
                            "source_name": source_name,
                            "source_status": "partial_limit",
                            "source_table_key": candidate_key or table_key,
                            "source_rows": rows,
                            "provenance_status": provenance_status,
                        }
                    )
                    return result
                partial_seen = True
                if rows > partial_source_rows:
                    partial_source_rows = rows
                    partial_source_name = source_name
                    partial_source_table_key = candidate_key or table_key
                    partial_provenance_status = provenance_status
                continue

            result.update(
                {
                    "df": candidate,
                    "source_name": source_name,
                    "source_status": "full" if expected_rows > display_rows else "complete_display",
                    "source_table_key": candidate_key or table_key,
                    "source_rows": rows,
                    "provenance_status": provenance_status,
                }
            )
            return result
    except Exception:
        log.warning("[chat.download.source] full source resolver failed")

    result["source_status"] = "partial_unverified" if partial_seen else (
        "display_only_partial" if expected_rows > display_rows else "not_found"
    )
    if partial_seen:
        result.update(
            {
                "source_name": partial_source_name or "partial_unverified",
                "source_table_key": partial_source_table_key,
                "source_rows": partial_source_rows,
                "provenance_status": partial_provenance_status,
            }
        )
    else:
        result["source_name"] = result["source_status"]
    return result


def _resolve_payload_full_df_for_download(
    item: Dict[str, Any],
    meta: Dict[str, Any],
) -> tuple[Optional[pd.DataFrame], str]:
    """Backward-compatible tuple wrapper for callers that only need a DataFrame."""
    source = _resolve_payload_full_download_source(item, meta)
    return source.get("df"), str(source.get("source_name") or "not_found")


def _render_partial_download_source_notice(
    *,
    source_status: str,
    download_rows: int,
    expected_rows: int,
) -> bool:
    """Explain verified partial sources without confusing them with a missing source."""
    if expected_rows <= download_rows:
        return False
    if source_status == "partial_limit":
        st.warning(
            f"전체 예상 {expected_rows:,}건 중 다운로드 상한 {download_rows:,}건이 준비되었습니다. "
            "현재 파일은 전체 자료가 아닙니다."
        )
        st.caption(f"다운로드 준비 {download_rows:,}건 / 전체 예상 {expected_rows:,}건")
        return True
    if source_status == "partial_unverified":
        st.warning("전체 예상 결과보다 적은 원본만 준비되어 있습니다.")
        st.caption(
            f"다운로드 준비 {download_rows:,}건 / 전체 예상 {expected_rows:,}건 "
            "(다운로드 상한 도달 여부는 확인되지 않았습니다.)"
        )
        return True
    if source_status != "display_only_partial":
        return False
    st.warning("전체 원본을 찾지 못했습니다.")
    st.caption("전체 원본을 확인할 때까지 CSV/EXCEL 다운로드를 제공하지 않습니다.")
    st.caption(f"전체 예상 결과는 {expected_rows:,}건입니다.")
    return True


def _pick_payload_full_df_for_download(
    item: Dict[str, Any],
    meta: Dict[str, Any],
) -> Optional[pd.DataFrame]:
    """Backward-compatible DataFrame-only wrapper for the download source resolver."""
    return _resolve_payload_full_df_for_download(item, meta)[0]

def _get_full_download_df_for_sims_item(
    item: Dict[str, Any],
    meta: Dict[str, Any],
    display_df: pd.DataFrame,
) -> pd.DataFrame:
    """
    CSV/Excel 다운로드용 DataFrame.

    원칙:
    - 화면 표시는 df_display를 사용할 수 있다.
    - 다운로드는 payload["df"] 전체 DataFrame이 있으면 그것을 우선 사용한다.
    - 입고/출고/거래명세서/세금계산서는 기존처럼 필요 시 export 재조회한다.
    """
    if not isinstance(display_df, pd.DataFrame) or display_df.empty:
        return display_df

    action = _canonical_sims_action(item, meta)
    table_key_for_action = str(meta.get("table_key") or item.get("table_key") or "").strip()
    provenance_store = st.session_state.get("__sims_export_table_provenance_by_key")
    provenance = (
        provenance_store.get(table_key_for_action)
        if table_key_for_action and isinstance(provenance_store, dict)
        else None
    )
    source_action = str((provenance or {}).get("action") or "").strip()
    if source_action and action and source_action != action:
        log.warning(
            "[chat.download.source] action mismatch corrected table_key=%s payload=%s source=%s",
            table_key_for_action,
            action,
            source_action,
        )
        action = source_action
        item = dict(item)
        item["action"] = source_action
        meta = dict(meta)
        meta["action"] = source_action
        item["meta"] = meta
    detail_perf_started = time.perf_counter()
    applied_download_limit_rows = 0
    if action == "출고명세 조회":
        try:
            from app.services.rddbc120_service import get_rddbc120_export_limit_rows

            applied_download_limit_rows = get_rddbc120_export_limit_rows()
        except Exception as exc:
            log.warning(
                "[io.detail.perf] action=출고명세 조회 stage=export_limit "
                "error_type=%s",
                type(exc).__name__,
            )

    def _log_io_detail_perf(
        stage: str,
        *,
        rows: int = 0,
        cache_used: bool = False,
    ) -> None:
        if action not in export_actions and "검증" not in action:
            return
        params_for_log = item.get("params") or meta.get("params") or {}
        if not isinstance(params_for_log, dict):
            params_for_log = {}
        condition_keys = (
            "date_from", "date_to", "ven_cd", "ven_nm", "physic_cd",
            "physic_nm", "maker_cd", "maker_nm", "product_ven_cd",
            "product_ven_nm", "stock_cd", "stock_nm",
        )
        condition_type_count = sum(
            1 for key in condition_keys if str(params_for_log.get(key) or "").strip()
        )
        log.info(
            "[io.detail.perf] action=%s request_id=%s stage=%s mode=full_source "
            "condition_type_count=%s display_rows=%s result_rows=%s "
            "cache_used=%s elapsed_ms=%s source_call_count=%s",
            action,
            str(meta.get("nlq_trace_request_id") or "")[:64],
            stage,
            condition_type_count,
            display_rows if "display_rows" in locals() else 0,
            rows,
            cache_used,
            int((time.perf_counter() - detail_perf_started) * 1000),
            int(meta.get("source_call_count") or 0),
        )

    export_actions = {
        "입고명세 조회",
        "출고명세 조회",
        "거래명세서 공통 조회",
        "세금계산서 공통 조회",
        "실재고월집계 조회",
        "장부재고월집계 조회",
    }
    registered_export = None
    try:
        from app.sims.meta.erp_table_feature_registry import get_action_spec, resolve_dotted_callable

        registered_action = get_action_spec(action)
        if registered_action:
            export_actions.add(action)
            registered_export = resolve_dotted_callable(registered_action[1].export_function)
    except Exception:
        registered_export = None

    is_in_validation_action = "검증" in action and "입고" in action
    is_out_validation_action = "검증" in action and "출고" in action
    is_validation_action = is_in_validation_action or is_out_validation_action
    is_exportable_action = action in export_actions or is_validation_action

    display_rows = int(len(display_df))

    expected_rows = _expected_analysis_row_count(meta, display_rows)

    table_key = str(meta.get("table_key") or item.get("table_key") or "").strip()

    def _stash_export_df_by_table_key(export_df: pd.DataFrame) -> None:
        """
        전체 다운로드 DF를 현재표 후속표 생성에서 바로 찾을 수 있도록
        cache_key뿐 아니라 table_key 기준 저장소에도 보관한다.
        """
        if not table_key:
            return
        if not isinstance(export_df, pd.DataFrame) or export_df.empty:
            return

        try:
            st.session_state.setdefault("sims_export_tables", {})
            st.session_state.setdefault("__sims_export_tables_by_key", {})

            st.session_state["sims_export_tables"][table_key] = export_df
            st.session_state["__sims_export_tables_by_key"][table_key] = export_df
            _stash_sims_export_provenance(table_key, export_df, item, meta)

            meta["download_table_key"] = table_key
            meta["download_row_count"] = int(len(export_df))
            meta["download_column_count"] = int(len(export_df.columns))
            meta["download_columns"] = [str(column) for column in export_df.columns]
            meta["display_row_count"] = int(display_rows)
            item["meta"] = meta

            log.info(
                "[chat] stash full export by table_key table_key=%s rows=%s display_rows=%s action=%s",
                table_key,
                len(export_df),
                display_rows,
                action,
            )
        except Exception:
            log.warning("[chat.stash.export] full export cache failed")

    resolved_source = _resolve_payload_full_download_source(
        item,
        meta,
        display_df=display_df,
    )
    full_df = resolved_source.get("df")
    full_source = str(resolved_source.get("source_name") or "not_found")
    company_match = not (
        item.get("company_id")
        and meta.get("company_id")
        and str(item.get("company_id")) != str(meta.get("company_id"))
    )
    room_match = not (
        item.get("room_id")
        and meta.get("room_id")
        and str(item.get("room_id")) != str(meta.get("room_id"))
    )

    def _log_download_source(*, source: str, export_rows: int, full_source_found: bool) -> None:
        log.info(
            "[chat.download.source] action=%s table_key_present=%s download_table_key_present=%s "
            "source=%s expected_rows=%s display_rows=%s export_rows=%s full_source_found=%s "
            "company_match=%s room_match=%s",
            action,
            bool(table_key),
            bool(meta.get("download_table_key")),
            source,
            expected_rows,
            display_rows,
            export_rows,
            full_source_found,
            company_match,
            room_match,
        )


    if isinstance(full_df, pd.DataFrame) and not full_df.empty:
        try:
            full_rows = int(len(full_df))

            try:
                params_for_cap = item.get("params") or meta.get("params") or {}
                query_cap = int(
                    meta.get("fetch_limit")
                    or meta.get("display_top")
                    or meta.get("top")
                    or (params_for_cap.get("_max_top") if isinstance(params_for_cap, dict) else 0)
                    or (params_for_cap.get("display_top") if isinstance(params_for_cap, dict) else 0)
                    or (params_for_cap.get("top") if isinstance(params_for_cap, dict) else 0)
                    or os.getenv("SIMS_PANEL_DISPLAY_MAX_ROWS", "0")
                    or 0
                )
            except Exception:
                query_cap = 0

            hit_query_cap = bool(query_cap > 0 and full_rows >= query_cap)

            # payload 안의 df가 이미 기대 전체건수를 만족하면 재조회하지 않는다.
            # 단, 검증 조회가 조회상한에 딱 걸린 경우에는 더 있을 수 있으므로 export 재조회 여지를 둔다.
            if str(resolved_source.get("source_status") or "") == "partial_limit":
                _log_download_source(
                    source=full_source,
                    export_rows=full_rows,
                    full_source_found=True,
                )
                return full_df
            if (not is_exportable_action) or (
                full_rows >= expected_rows and not (is_validation_action and hit_query_cap)
            ) or (
                (not is_validation_action) and expected_rows <= display_rows
            ):
                _chat_log_info_once(
                    f"download_payload_full::{table_key or action}::{full_rows}::{display_rows}::{expected_rows}",
                    "[chat] download uses payload full df action=%s rows=%s display_rows=%s expected_rows=%s",
                    action,
                    full_rows,
                    display_rows,
                    expected_rows,
                )
                _log_download_source(
                    source=full_source,
                    export_rows=full_rows,
                    full_source_found=True,
                )
                return full_df

            _chat_log_info_once(
                f"payload_display_only::{table_key or action}::{full_rows}::{display_rows}::{expected_rows}",
                "[chat] payload df is display-only; prepare export action=%s payload_rows=%s display_rows=%s expected_rows=%s",
                action,
                full_rows,
                display_rows,
                expected_rows,
            )

        except Exception:
            # 판단 실패 시 기존 동작 유지
            return full_df

    if not is_exportable_action:
        _log_download_source(
            source="display_only_partial" if expected_rows > display_rows else "display_only_complete",
            export_rows=display_rows,
            full_source_found=False,
        )
        if expected_rows > display_rows:
            log.warning(
                "[chat.download.source] full export source missing; display dataframe is partial action=%s "
                "expected_rows=%s display_rows=%s",
                action,
                expected_rows,
                display_rows,
            )
        expected_column_count = _safe_int_for_download(meta.get("download_column_count"), 0)
        if expected_column_count > len(display_df.columns):
            log.warning(
                "[chat.download.source] export projection incomplete action=%s expected_columns=%s display_columns=%s",
                action,
                expected_column_count,
                len(display_df.columns),
            )
            return pd.DataFrame()
        return display_df

    # 전체건수가 화면건수와 같으면 굳이 재조회하지 않는다.
    # 검증 화면도 조회상한에 걸리지 않았다면 재조회하지 않는다.
    if expected_rows <= display_rows:
        try:
            params_for_cap = item.get("params") or meta.get("params") or {}
            query_cap = int(
                meta.get("fetch_limit")
                or meta.get("display_top")
                or meta.get("top")
                or (params_for_cap.get("_max_top") if isinstance(params_for_cap, dict) else 0)
                or (params_for_cap.get("display_top") if isinstance(params_for_cap, dict) else 0)
                or (params_for_cap.get("top") if isinstance(params_for_cap, dict) else 0)
                or os.getenv("SIMS_PANEL_DISPLAY_MAX_ROWS", "0")
                or 0
            )
        except Exception:
            query_cap = 0

        if not is_validation_action or not (query_cap > 0 and display_rows >= query_cap):
            _log_download_source(
                source="display_only_complete",
                export_rows=display_rows,
                full_source_found=False,
            )
            return display_df

    params = _download_params_from_item(item, meta)
    _log_io_detail_perf("full_source_prepare")

    # 검증 export는 화면표시 TOP 제한을 제거하고 전체 불일치 기준으로 재조회한다.
    if is_validation_action:
        params.pop("top", None)
        params.pop("display_top", None)
        params.pop("_max_top", None)

    try:
        cache_src = {
            "action": action,
            "params": params,
            "expected_rows": expected_rows,
        }
        cache_key = hashlib.sha256(
            json.dumps(
                cache_src,
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ).encode("utf-8")
        ).hexdigest()

        st.session_state.setdefault("__sims_export_tables", {})
        cached = st.session_state["__sims_export_tables"].get(cache_key)

        if isinstance(cached, pd.DataFrame) and not cached.empty:
            _record_io_full_source_limit_meta(
                meta,
                action=action,
                prepared_rows=len(cached),
                expected_rows=expected_rows,
                applied_limit_rows=applied_download_limit_rows,
            )
            _stash_export_df_by_table_key(cached)
            _log_io_detail_perf(
                "full_source_cache",
                rows=int(len(cached)),
                cache_used=True,
            )
            return cached

        if action == "입고명세 조회":
            from app.services.rddbc110_service import get_rddbc110_export_df

            _log_io_detail_perf("full_source_service_start")
            export_df = get_rddbc110_export_df(params)

        elif action == "출고명세 조회":
            from app.services.rddbc120_service import get_rddbc120_export_df

            _log_io_detail_perf("full_source_service_start")
            export_df = get_rddbc120_export_df(params)

        elif action == "거래명세서 공통 조회":
            from app.services.rddbc130_service import get_rddbc130_export_df

            _log_io_detail_perf("full_source_service_start")
            export_df = get_rddbc130_export_df(params)

        elif action == "세금계산서 공통 조회":
            from app.services.rddbc140_service import get_rddbc140_export_df

            _log_io_detail_perf("full_source_service_start")
            export_df = get_rddbc140_export_df(params)

        elif action == "실재고월집계 조회":
            from app.services.rddbc210_service import get_rddbc210_export_df

            _log_io_detail_perf("full_source_service_start")
            export_df = get_rddbc210_export_df(params)

        elif action == "장부재고월집계 조회":
            from app.services.rddbc220_service import get_rddbc220_export_df

            _log_io_detail_perf("full_source_service_start")
            export_df = get_rddbc220_export_df(params)

        elif callable(registered_export):
            _log_io_detail_perf("full_source_service_start")
            export_df = registered_export(params)

        elif is_in_validation_action:
            from app.services.rddbc110_service import get_rddbc110_export_df

            _log_io_detail_perf("full_source_service_start")
            export_df = get_rddbc110_export_df(params)

        elif is_out_validation_action:
            from app.services.rddbc120_service import get_rddbc120_export_df

            _log_io_detail_perf("full_source_service_start")
            export_df = get_rddbc120_export_df(params)


        else:
            export_df = display_df

        if action in {
            "입고명세 조회", "출고명세 조회", "거래명세서 공통 조회", "세금계산서 공통 조회",
            "실재고월집계 조회", "장부재고월집계 조회",
        } or callable(registered_export) or is_in_validation_action or is_out_validation_action:
            _record_io_full_source_query_meta(meta)

        _log_io_detail_perf(
            "full_source_service_complete",
            rows=int(len(export_df)) if isinstance(export_df, pd.DataFrame) else 0,
        )

        if isinstance(export_df, pd.DataFrame) and not export_df.empty:
            _record_io_full_source_limit_meta(
                meta,
                action=action,
                prepared_rows=len(export_df),
                expected_rows=expected_rows,
                applied_limit_rows=applied_download_limit_rows,
            )
            st.session_state["__sims_export_tables"][cache_key] = export_df
            _stash_export_df_by_table_key(export_df)

            _log_io_detail_perf(
                "full_source_query",
                rows=int(len(export_df)),
            )

            log.info(
                "[chat] full download df prepared action=%s display_rows=%s export_rows=%s expected_rows=%s",
                action,
                display_rows,
                len(export_df),
                expected_rows,
            )
            return export_df
        
    except Exception:
        log.warning("[chat.stash.export] full download dataframe failed action=%s", action)

    expected_column_count = _safe_int_for_download(meta.get("download_column_count"), 0)
    if expected_column_count > len(display_df.columns):
        log.warning(
            "[chat.download.source] export projection unavailable action=%s expected_columns=%s display_columns=%s",
            action,
            expected_column_count,
            len(display_df.columns),
        )
        return pd.DataFrame()
    return display_df

# SIMS 결과를 채팅 컨텍스트에 올릴 때, 현재 선택된 채팅방 객체를 session_state에서 찾아 반환하는 함수
# - SIMS 표를 pending 1회 렌더가 아니라 채팅방 history에 고정하기 위해 사용한다.
# - 반환값은 room dict 또는 None (현재 방이 없거나 찾을 수 없는 경우)이다.
# - 이 함수는 SIMS 결과를 채팅방 history에 고정할 때마다 호출하는 것을 권장한다 (예: SIMS 패널에서 LLM 분석 버튼을 눌렀을 때).
# - SIMS 결과가 채팅방 history에 고정되면, 이후 NLQ/백엔드 푸시가 있어도 해당 결과는 유지되고 새 결과는 그 아래에 쌓이게 된다.
def _get_current_room_from_session() -> Optional[Dict[str, Any]]:
    """
    현재 선택된 채팅방 객체를 session_state.chat_rooms에서 찾는다.
    SIMS 표를 pending 1회 렌더가 아니라 채팅방 history에 고정하기 위해 사용한다.
    """
    try:
        rooms = st.session_state.get("chat_rooms") or []
        room_id = st.session_state.get("current_room")
        if not room_id:
            return None

        for room in rooms:
            if isinstance(room, dict) and room.get("id") == room_id:
                return room
    except Exception:
        pass

    return None


def get_current_chat_room_id() -> str:
    """Return the active persisted chat-room id, or an empty string when unavailable."""
    room = _get_current_room_from_session()
    room_id = str((room or {}).get("id") or "").strip()
    if room_id:
        return room_id

    # ``__chat_current_room_id`` is only a compatibility mirror.  Do not use
    # it unless it still points to an actual room in the current session.
    candidate = str(st.session_state.get("__chat_current_room_id") or "").strip()
    if not candidate:
        return ""
    for saved_room in st.session_state.get("chat_rooms") or []:
        if isinstance(saved_room, dict) and str(saved_room.get("id") or "").strip() == candidate:
            return candidate
    return ""

def clear_product_candidate_tables_from_chat() -> None:
    """
    제품 후보 선택 취소 시, 기존 후보표를 채팅 history/pending/session table에서 제거한다.

    이유:
    - 취소 메시지는 push되지만, 기존 후보표가 current_room.history에 남아 있으면
      다음 rerun에서 후보표가 다시 렌더되어 취소 메시지가 안 보이는 것처럼 보인다.
    """
    ss = st.session_state
    remove_table_keys: set[str] = set()

    def _is_candidate_item(item: Any) -> bool:
        if not isinstance(item, dict):
            return False

        meta = item.get("meta") or {}
        if bool(meta.get("candidate_table")):
            tk = str(meta.get("table_key") or "").strip()
            if tk:
                remove_table_keys.add(tk)
            return True

        # 제품 후보표 계열 보조 판정
        if meta.get("pending_product_candidates") or meta.get("pending_product_action"):
            tk = str(meta.get("table_key") or "").strip()
            if tk:
                remove_table_keys.add(tk)
            return True

        title = str(item.get("title") or item.get("action") or meta.get("action") or "")
        if "제품 후보" in title:
            tk = str(meta.get("table_key") or "").strip()
            if tk:
                remove_table_keys.add(tk)
            return True

        return False

    def _filter_items(items: Any) -> list:
        if not isinstance(items, list):
            return []
        return [x for x in items if not _is_candidate_item(x)]

    for key in ("__chat_pending_items", "__chat_pending_render", "__chat_history"):
        try:
            ss[key] = _filter_items(ss.get(key) or [])
        except Exception:
            pass

    try:
        room_obj = _get_current_room_from_session()
        if isinstance(room_obj, dict):
            room_obj["history"] = _filter_items(room_obj.get("history") or [])
    except Exception:
        log.exception("[chat] clear candidate tables from room history failed")

    try:
        tables = ss.get("sims_tables")
        if isinstance(tables, dict) and remove_table_keys:
            for tk in remove_table_keys:
                tables.pop(tk, None)
    except Exception:
        log.exception("[chat] clear candidate table data failed")

    try:
        log.info(
            "[chat] cleared product candidate tables removed_keys=%s",
            len(remove_table_keys),
        )
    except Exception:
        pass

# SIMS 분석 rerun에서는 SIMS 표를 light 모드로 표시해서 렌더링 속도를 개선한다.
# - rerun 시, SIMS 표는 채팅방 history에 고정된 상태이므로, 
# SIMS 패널에서는 light 모드로 빠르게 렌더링하고, 
# LLM 분석에서는 전체 컨텍스트를 활용해서 심층 분석하도록 유도한다.
# - light 모드에서는 표 스타일링/포맷팅을 최소화해서 렌더링 속도를 개선한다.
def _queue_sims_llm_analysis(prompt: Optional[str] = None) -> None:
    """
    fallback용 LLM 분석 큐.

    원칙:
    - fragment runner가 있으면 이 함수는 사용하지 않는다.
    - fallback으로 전체 rerun이 필요할 때만 사용한다.
    - 표를 감추는 light mode는 사용하지 않는다.
    """
    st.session_state["__sims_auto_user_input"] = (
        prompt
        or "현재 조회 결과를 핵심 요약, 주요 수치, 주의할 점, 다음 조회 제안 순서로 분석해줘"
    )
    st.session_state["__did_user_input"] = True
    st.rerun()

# LLM 분석 버튼 클릭 시, 전체 앱을 rerun하지 않고, 해당 fragment 영역에서만 LLM 분석을 실행하고 답변을 표시하는 fragment.
# - fragment runner가 준비되지 않은 경우에는 fallback으로 전체 rerun을 한다.
# - 이 fragment는 SIMS 표/요약/조회조건을 건드리지 않고, LLM 분석과 답변 표시만 담당한다.
@st.fragment
def _render_sims_llm_analysis_fragment(
    key_suffix: str,
    prompt: str,
    *,
    table_key: str = "",
    clicked_action: str = "",
    clicked_message_id: str = "",
    analysis_ctx: Optional[Dict[str, Any]] = None,
    context_source: str = "",
    button_label: str = "LLM 분석",
) -> None:
    """
    LLM 분석 버튼 전용 fragment.

    목적:
    - 버튼 클릭 시 전체 앱을 rerun하지 않는다.
    - 이미 표시된 SIMS 표/요약/조회조건을 건드리지 않는다.
    - 이 fragment 영역에서만 LLM 분석을 실행하고 답변을 표시한다.
    """
    runner = st.session_state.get("__sims_llm_analysis_runner")

    if st.button(
        button_label,
        key=f"sims_llm_analysis_fragment_btn_{key_suffix}",
        width="stretch",
    ):
        if not callable(runner):
            st.warning("LLM 분석 실행기가 아직 준비되지 않았습니다. 기존 방식으로 실행합니다.")
            _queue_sims_llm_analysis(prompt)
            return

        with st.container(border=True):
            st.caption("LLM 분석 결과")
            try:
                if not table_key and analysis_ctx is None:
                    runner(prompt)
                else:
                    _run_clicked_sims_llm_analysis(
                        prompt=prompt,
                        key_suffix=key_suffix,
                        table_key=table_key,
                        action=clicked_action,
                        message_id=clicked_message_id,
                        analysis_ctx=analysis_ctx,
                        context_source=context_source,
                    )
            except Exception:
                log.exception("[chat] fragment LLM analysis failed")
                st.error("LLM 분석 중 오류가 발생했습니다.")


@st.fragment
def _render_sims_result_actions_fragment(
    *,
    key_suffix: str,
    csv_bytes: bytes,
    csv_name: str,
    excel_bytes: bytes | None,
    xlsx_name: str,
    prompt: str,
    table_key: str = "",
    clicked_action: str = "",
    clicked_message_id: str = "",
    analysis_ctx: Optional[Dict[str, Any]] = None,
    context_source: str = "",
    download_label_prefix: str = "",
    clicked_meta: Optional[Dict[str, Any]] = None,
) -> None:
    """
    SIMS 결과 하단 액션 영역.

    목표:
    - CSV / EXCEL / LLM 분석 버튼은 3개 컬럼으로 한 줄에 표시
    - LLM 분석 결과는 버튼 아래 전체 폭으로 표시
    - fragment 내부에서만 rerun되어 기존 표 화면은 건드리지 않음
    """
    from app.services.erp_table_query_service import allow_result
    if not allow_result(clicked_action, clicked_meta, export=True):
        st.caption("현재 권한으로 다운로드할 수 없습니다.")
        return
    c1, c2, c3 = st.columns(3)

    with c1:
        st.download_button(
            f"{download_label_prefix}CSV 저장",
            data=csv_bytes,
            file_name=csv_name,
            mime="text/csv",
            key=f"sims_csv_{key_suffix}",
            width="stretch",
        )

    with c2:
        if isinstance(excel_bytes, (bytes, bytearray)):
            st.download_button(
                f"{download_label_prefix}EXCEL 저장",
                data=excel_bytes,
                file_name=xlsx_name,
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                key=f"sims_xlsx_{key_suffix}",
                width="stretch",
            )
        else:
            st.caption("Excel 다운로드를 준비하지 못했습니다.")

    with c3:
        run_llm = st.button(
            "LLM 분석",
            key=f"sims_llm_analysis_fragment_btn_{key_suffix}",
            disabled=not _result_analysis_enabled(clicked_action),
            width="stretch",
        )

    # 중요: columns 밖이므로 결과는 전체 폭으로 표시된다.
    # border container를 쓰지 않아 일반 채팅 응답처럼 자연스럽게 표시된다.
    if run_llm:
        runner = st.session_state.get("__sims_llm_analysis_runner")

        if not callable(runner):
            st.warning("LLM 분석 실행기가 아직 준비되지 않았습니다.")
            return

        try:
            _run_clicked_sims_llm_analysis(
                prompt=prompt,
                key_suffix=key_suffix,
                table_key=table_key,
                action=clicked_action,
                message_id=clicked_message_id,
                analysis_ctx=analysis_ctx,
                context_source=context_source,
            )
        except Exception:
            log.exception("[chat] fragment LLM analysis failed")
            st.error("LLM 분석 중 오류가 발생했습니다.")

def _build_sims_detail_analysis_prompt(
    *,
    action_name: str,
    display_rows: int,
    download_rows: int,
    expected_rows: int,
    columns: Any = (),
) -> str:
    action_name = str(action_name or "SSAI 조회 결과").strip()
    from app.ui.sims_analysis_profiles import snapshot_grade_analysis_contract
    grade_contract = snapshot_grade_analysis_contract(action_name, columns)
    if grade_contract:
        labels = {str(column) for column in (() if columns is None else columns)}
        cost_hint = (
            "추정손익률 원자료 0.1은 10%로 읽고 가격 기준월과 자료 부족을 확인하라.\n"
            if "추정손익률" in labels
            else "가격 기준월과 자료 부족을 확인하라.\n"
        )
        return (
            f"현재 클릭한 표 [{action_name}]를 분석해줘. 전체 기준 {expected_rows:,}건, 표시 {display_rows:,}건이다.\n"
            "whole_table_facts의 전체 지표·완전한 등급별 집계와 llm_summary_md를 확인하고, "
            "등급별 건수와 합계가 전체와 맞는지 검산하라. 일부 표를 전체로 일반화하지 마라. "
            + cost_hint
            + grade_contract
        )

    if "제품수불현황" in action_name or "제품수불" in action_name:
        return f"""
현재 SSAI 조회 결과 [{action_name}]를 전체 조회조건 기준으로 분석해줘.

중요 원칙:
- 화면 표시 {display_rows:,}건은 일부일 수 있고, 전체 분석 기준은 {expected_rows:,}건이다.
- 제품수불현황은 보통 제품 1개 기준의 입고/출고/재고 흐름이다.
- 답변 용어는 반드시 제품수불, 입고수량, 출고수량, 재고수량, 재고증감, 수불금액 중심으로 사용해라.
- '매출액', '매출실적', '판매량', '인기 제품', '부진 제품' 중심으로 표현하지 마라.
- 단일 제품 조회이면 제품 간 순위처럼 말하지 말고, 해당 제품의 기간 내 수불 흐름이라고 설명해라.
- 월별 분석을 제안할 때는 월별 입고수량/출고수량/재고증감을 중심으로 제안해라.
- 다음 조회 제안에서 내부 영문 key 이름이나 내부 프로필명을 절대 쓰지 마라.
- 다음 조회 제안에서 '매출 추이'라고 쓰지 말고 '수불 추이', '입고/출고수량 추이', '재고수량 변화'라고 표현해라.
- 단일 제품 수불현황이면 '제품별 분석'을 제안하지 말고, '월별 입고/출고수량', '거래처별 입출고수량', '재고수량 변화'를 제안해라.
- 재고부족 위험 분석은 제품재고현황 또는 재고부족 분석 화면에서 수행하라고 안내하고, 내부 key 이름은 쓰지 마라.
- 내부 영문 key 이름이나 내부 프로필명은 답변에 노출하지 마라.

분석 형식:
① 핵심 요약
② 주요 수치
③ 주의/확인할 점
④ 다음 조회 제안
"""


    if "실재고월집계" in action_name or "장부재고월집계" in action_name or "월집계" in action_name:
        return f"""
현재 SSAI 조회 결과 [{action_name}]를 전체 조회조건 기준으로 분석해줘.

중요 원칙:
- 화면 표시 {display_rows:,}건은 일부일 수 있고, 전체 분석 기준은 {expected_rows:,}건이다.
- 답변 용어는 반드시 월집계, 입고수량, 출고수량, 입고공급가액, 출고공급가액, 입고세액, 출고세액 중심으로 사용해라.
- '매출 TOP', '제품별 매출', '판매량', '인기 제품', '부진 제품' 중심으로 표현하지 마라.
- 금액은 절대 억/조/천억 단위로 환산하지 마라.
- 답변 전체에서 '약 00억', '약 00조', '천억원', '조 원' 같은 환산 표현을 사용하지 마라.
- 공급가액, 세액, 합계금액은 반드시 원 단위 숫자 그대로 쉼표를 붙여 표기해라.
- 예: 28,927,304,358원은 "28,927,304,358원"으로만 표기해라. "약 28조", "약 289억"처럼 바꾸지 마라.
- "세금 포함 총액"이라는 표현을 쓰지 마라. 세액이면 "세액 합계", 공급가액이면 "공급가액 합계"라고 표현해라.
- 월집계 기본 분석에서는 사용자가 명시적으로 요청하지 않은 제품 TOP, 상위 제품 목록을 임의로 만들지 마라.
- 다음 조회 제안은 월별 입고/출고수량, 제품별 입고수량 TOP, 제품별 출고수량 TOP, 거래처별 입고/출고수량 중심으로 제안해라.
- 제품별 현재 재고수량 TOP은 제품재고현황 조회 후 실행하라고 안내해라.
- 수익성, 원가, 이익률, 품목별 수익성 분석은 제안하지 마라.
- 재고 부족 위험 품목은 제품재고현황 또는 재고부족 분석 화면에서 확인하라고 안내해라.
- 내부 영문 key 이름이나 내부 프로필명은 절대 답변에 노출하지 마라.

분석 형식:
① 핵심 요약
② 주요 수치
③ 주의/확인할 점
④ 다음 조회 제안
"""


    if "제품재고현황" in action_name or "제품재고" in action_name:
        return f"""
현재 SSAI 조회 결과 [{action_name}]를 전체 조회조건 기준으로 분석해줘.

중요 원칙:
- 화면 표시 {display_rows:,}건은 일부일 수 있고, 전체 분석 기준은 {expected_rows:,}건이다.
- 답변 용어는 반드시 제품재고, 이월수량, 입고수량, 출고수량, 재고수량, 재고부족 중심으로 사용해라.
- '매출액', '매출실적', '판매량' 중심으로 표현하지 마라.
- 재고수량 0 이하/0 이상/부족 가능 품목은 재고관리 관점으로 설명해라.
- 내부 영문 key 이름이나 내부 프로필명은 답변에 노출하지 마라.

분석 형식:
① 핵심 요약
② 주요 수치
③ 주의/확인할 점
④ 다음 조회 제안
"""

    if "검증" in action_name:
        return f"""
현재 SSAI 조회 결과 [{action_name}]를 전체 조회조건 기준으로 검증 분석해줘.

중요 원칙:
- 화면 표시 {display_rows:,}건은 일부일 수 있고, 전체 분석 기준은 {expected_rows:,}건이다.
- 이 화면은 일반 입고/출고/세금계산서 분석이 아니라 검증 화면이다.
- 답변 용어는 반드시 검증, 불일치, 누락, 공급가액 차이, 세액 차이, 거래처별 불일치, 제품별 불일치 중심으로 사용해라.
- 계산서금액 TOP, 매출 TOP, 판매량, 인기 제품, 부진 제품 중심으로 표현하지 마라.
- 세금계산서/거래명세서 일반 조회처럼 날짜별 계산서금액만 요약하지 마라.
- 불일치 사유가 명확한 컬럼이 있으면 그 컬럼을 우선 설명해라.
- 차이금액/공급가액차이/세액차이 컬럼이 있으면 차이 합계와 상위 거래처/제품을 우선 설명해라.
- 차이 컬럼이 없으면 현재표의 공급가액, 세액, 합계금액, 상세합계일치, 거래명세서/세금계산서 연결 여부를 기준으로 설명해라.
- 내부 영문 key 이름이나 내부 프로필명은 절대 답변에 노출하지 마라.
- 금액은 원 단위 숫자 그대로 쉼표를 붙여 표기해라.

분석 형식:
① 핵심 요약
② 주요 수치
③ 주의/확인할 점
④ 다음 조회 제안

다음 조회 제안은 아래 유형 중심으로 작성해라:
- 현재표 거래처별 불일치 분석
- 현재표 제품별 불일치 분석
- 현재표 월별 불일치 분석
- 특정 거래처/제품의 불일치 상세 확인
"""


    if "세금계산서" in action_name:
        return f"""
현재 SSAI 조회 결과 [{action_name}]를 전체 조회조건 기준으로 분석해줘.

중요 원칙:
- 화면 표시 {display_rows:,}건은 일부일 수 있고, 전체 분석 기준은 {expected_rows:,}건이다.
- 답변 용어는 반드시 세금계산서, 계산서금액, 거래처, 매입/매출, 공급가액, 세액, 합계금액 중심으로 사용해라.
- 내부 영문 key 이름이나 내부 프로필명은 절대 답변에 노출하지 마라.
- 세금계산서 공통에서는 표준 제품명/제품코드 컬럼이 없는 경우 제품별/품목별/판매량/인기 제품/부진 제품 분석을 제안하지 마라.
- 제품1, 제품2, 수량1, 수량2 같은 반복 상세 필드는 표준 제품/수량 컬럼으로 보지 마라.
- 수량 합계가 0이거나 수량 컬럼이 반복 상세 필드이면 수량 기반 분석을 하지 마라.
- 매입 데이터가 없거나 극히 적으면 “매입 자료가 거의 없으므로 매입 분석은 제한적”이라고만 설명해라.
- 다음 조회 제안은 세금계산서 공통 조회, 현재표 거래처별 계산서금액, 세금계산서구분별 계산서금액, 일자별 계산서금액 중심으로 제안해라.
- 제품별/품목별/판매량 분석 제안은 하지 마라.
- 다음 조회 제안에서 '품목', '제품', '판매량', '인기/부진 품목'이라는 표현을 사용하지 마라.
- '거래처별 매출'이라고 쓰지 말고 '거래처별 계산서금액' 또는 '거래처별 매출 계산서금액'이라고 표현해라.

분석 형식:
① 핵심 요약
② 주요 수치
③ 주의/확인할 점
④ 다음 조회 제안
"""


    if "거래명세서" in action_name:
        return f"""
현재 SSAI 조회 결과 [{action_name}]를 전체 조회조건 기준으로 분석해줘.

중요 원칙:
- 화면 표시 {display_rows:,}건은 일부일 수 있고, 전체 분석 기준은 {expected_rows:,}건이다.
- 답변 용어는 반드시 거래명세서, 거래금액, 거래처, 매입분/매출분, 공급가액, 세액, 합계금액 중심으로 사용해라.
- 내부 영문 key 이름이나 내부 프로필명은 절대 답변에 노출하지 마라.
- 제품명/제품코드 컬럼이 없는 거래명세서 공통에서는 제품별/품목별/판매량/인기 제품/부진 제품 분석을 제안하지 마라.
- 다음 조회 제안은 거래명세서구분별 거래금액, 거래처별 거래금액, 일자별 거래금액 중심으로 제안해라.

분석 형식:
① 핵심 요약
② 주요 수치
③ 주의/확인할 점
④ 다음 조회 제안
"""


# "현재표" 후속분석은, 전체 기준은 현재표 후속분석 결과 전체 건수이지 화면 표시 건수가 아니다.
# - 화면 표시 건수는 일부일 수 있다.
    if action_name.startswith("현재표"):
        return f"""
현재표 후속분석 결과 [{action_name}]를 실제 집계 근거에 따라 분석해줘.

중요 원칙:
- 전체 기준은 현재표 후속분석 결과 전체 {download_rows:,}건이다.
- 화면 표시 {display_rows:,}건은 일부일 수 있다.
- 전체 집계에서 중요한 차이·분포·집중도·예외를 선별하고, 표 행을 나열하지 마라.
- 내부 key 이름은 노출하지 마라.
- 근거가 충분한 항목은 수치와 함께 설명하고, 부족하면 판단 불가를 명시해라.
- 불필요하게 긴 다음 조회 제안은 하지 마라.

분석 형식:
① 핵심 요약
② 상위 항목 특징
③ 주의/확인할 점
④ 다음에 볼 만한 현재표 후속질문 2개
"""

# SIMS 결과가 대형표인 경우, 처음에는 CSV/XLSX bytes를 만들지 않고 [Excel 다운로드 준비] 버튼만 표시하는 lazy 버전 액션 영역.
# - 작은 표: 기존처럼 CSV/EXCEL/LLM 버튼 즉시 표시
# - 큰 표: 처음에는 [Excel 다운로드 준비] + [LLM 분석]만 표시
# - [Excel 다운로드 준비]를 누른 뒤에만 CSV/XLSX bytes 생성
def _get_sims_download_lazy_threshold_rows() -> int:
    """
    대형표 다운로드 lazy 기준 행 수.
    기본 5,000건 이상이면 CSV/XLSX bytes를 즉시 만들지 않는다.

    .env 예:
    SIMS_DOWNLOAD_LAZY_ROW_THRESHOLD=5000
    """
    try:
        return max(0, int(os.getenv("SIMS_DOWNLOAD_LAZY_ROW_THRESHOLD", "5000")))
    except Exception:
        return 5000


def _get_sims_excel_eager_max_cells() -> int:
    """Excel bytes를 최초 렌더에서 즉시 만들 최대 셀 수."""
    for key in ("SIMS_EXCEL_EAGER_MAX_CELLS", "SIMS_CHAT_FAST_TABLE_CELL_THRESHOLD", "SIMS_FAST_TABLE_CELL_THRESHOLD"):
        try:
            value = int(os.getenv(key, "").strip())
            if value > 0:
                return value
        except Exception:
            pass
    return 20000

# SIMS 결과가 대형표인 경우, 처음에는 CSV/XLSX bytes를 만들지 않고 [Excel 다운로드 준비] 버튼만 표시하는 lazy 버전 액션 영역.
# - 작은 표: 기존처럼 CSV/EXCEL/LLM 버튼 즉시 표시
# - 큰 표: 처음에는 [Excel 다운로드 준비] + [LLM 분석]만 표시
# - [Excel 다운로드 준비]를 누른 뒤에만 CSV/XLSX bytes 생성
def _download_prompt_columns(download_df: Any, display_df: pd.DataFrame) -> pd.Index:
    return download_df.columns if isinstance(download_df, pd.DataFrame) else display_df.columns


def _render_sims_result_actions_lazy(
    *,
    key_suffix: str,
    table_key: str = "",
    download_df: pd.DataFrame,
    csv_name: str,
    xlsx_name: str,
    prompt: str,
    expected_rows: int | None = None,
    display_rows: int | None = None,
    clicked_message_id: str = "",
    clicked_action: str = "",
    clicked_meta: Optional[Dict[str, Any]] = None,
    download_label_prefix: str = "",
    source_status: str = "",
) -> None:    

    """
    채팅 SIMS 결과 하단 액션 영역 lazy 버전.

    - 작은 표: 기존처럼 CSV/EXCEL/LLM 버튼 즉시 표시
    - 큰 표: 처음에는 [Excel 다운로드 준비] + [LLM 분석]만 표시
    - [Excel 다운로드 준비]를 누른 뒤에만 CSV/XLSX bytes 생성
    """
    from app.services.erp_table_query_service import allow_result, scoped_action
    order_action = str(clicked_action or '').strip() in {'발주 계산', '병원발주계산'}
    if not allow_result(clicked_action, clicked_meta):
        if order_action:
            from app.ui.order_excel_export import revoke_prepared_orders
            revoke_prepared_orders(st.session_state)
        st.caption("조회 당시의 회사·권한을 확인해 주세요.")
        return
    if scoped_action(clicked_action):
        if not isinstance(download_df, pd.DataFrame) or len(download_df) != (clicked_meta or {}).get("row_count_total"):
            st.caption("전체 조회자료가 만료되었습니다. 다시 조회해 주세요.")
            return
        if not allow_result(clicked_action, clicked_meta, export=True):
            if order_action:
                from app.ui.order_excel_export import revoke_prepared_orders
                revoke_prepared_orders(st.session_state)
            st.caption("다운로드에는 EXPORT_EXCEL 권한이 필요합니다.")
            if _result_analysis_enabled(clicked_action) and st.button("LLM 분석", key="sims_analysis_only_"+key_suffix):
                ctx, source = _select_sims_analysis_ctx_for_table(table_key=table_key, action=clicked_action,
                                                                   meta=clicked_meta, download_df=download_df)
                _run_clicked_sims_llm_analysis(prompt=prompt, key_suffix=key_suffix, table_key=table_key,
                                               action=clicked_action, message_id=clicked_message_id,
                                               analysis_ctx=ctx, context_source=source)
            return
    if str(clicked_action or "").strip() == "제품정보 조회" and isinstance(download_df, pd.DataFrame):
        from app.services.snapshot_product_information_service import (
            project_product_information_frame_for_viewer,
        )

        download_df = project_product_information_frame_for_viewer(download_df)
    if order_action:
        from app.ui.order_excel_export import render_order_erp_export
        render_order_erp_export(download_df, clicked_meta or {}, action=clicked_action,
            table_key=table_key, key_suffix=key_suffix, source_status=source_status)
    analysis_ctx, analysis_ctx_source = _select_sims_analysis_ctx_for_table(
        table_key=table_key,
        action=clicked_action,
        meta=clicked_meta,
        download_df=download_df if isinstance(download_df, pd.DataFrame) else None,
    )

    if not isinstance(download_df, pd.DataFrame) or download_df.empty:
        c1, c2, c3 = st.columns(3)
        with c1:
            st.caption(
                "전체 다운로드 원본을 확인할 수 없습니다. 조회를 다시 실행해 주세요."
                if source_status in {"partial_unverified", "display_only_partial", "column_projection_unavailable"}
                else "다운로드할 표가 없습니다."
            )
        with c3:
            run_llm = st.button(
                "LLM 분석",
                key=f"sims_llm_analysis_btn_lazy_empty_{key_suffix}",
                disabled=not _result_analysis_enabled(clicked_action),
                width="stretch",
            )

        if run_llm:
            _run_clicked_sims_llm_analysis(
                prompt=prompt,
                key_suffix=key_suffix,
                table_key=table_key,
                action=clicked_action,
                message_id=clicked_message_id,
                analysis_ctx=analysis_ctx,
                context_source=analysis_ctx_source,
            )

        return

    if not (clicked_meta or {}).get("exact_columns"):
        download_df = apply_sims_export_projection(download_df)
    threshold_rows = _get_sims_download_lazy_threshold_rows()
    row_count = int(len(download_df))
    col_count = int(len(download_df.columns))

    try:
        expected_rows_int = int(expected_rows or row_count)
    except Exception:
        expected_rows_int = row_count

    try:
        display_rows_int = int(display_rows or row_count)
    except Exception:
        display_rows_int = row_count

    # 중요:
    # download_df가 아직 화면 표시용 200건이어도,
    # expected_rows가 9,615건이면 대형표로 판단해야 한다.
    lazy_basis_rows = max(row_count, expected_rows_int)
    lazy_basis_cells = max(row_count, expected_rows_int) * max(1, col_count)
    if clicked_action == '병원발주계산':
        from app.services.hospital_order_calculation_service import REFERENCE_ATTR
        parents = download_df.attrs.get(REFERENCE_ATTR) or ()
        if parents:
            lazy_basis_rows += len(parents)
            lazy_basis_cells += len(parents) * len(parents[0])
    eager_max_cells = _get_sims_excel_eager_max_cells()

    supplier_detail_key = str(getattr(download_df, "attrs", {}).get("supplier_detail_key") or "").strip()
    force_lazy_supplier_excel = bool(supplier_detail_key)
    is_large_download = (
        force_lazy_supplier_excel
        or (threshold_rows > 0 and lazy_basis_rows >= threshold_rows)
        or (eager_max_cells > 0 and lazy_basis_cells > eager_max_cells)
    )
    cache_key_suffix = f"{key_suffix}::{supplier_detail_key}" if supplier_detail_key else key_suffix

    ready_key = f"__sims_download_ready::{cache_key_suffix}"
    bytes_key = f"__sims_download_bytes::{cache_key_suffix}"

    ss = st.session_state
    is_ready = bool(ss.get(ready_key))

    if is_large_download and not is_ready:
        if expected_rows_int > row_count:
            st.caption(
                f"대형표 다운로드: 전체 예상 {expected_rows_int:,}건 × {col_count:,}열입니다. "
                f"현재 화면 표시는 {display_rows_int:,}건입니다. "
                "속도를 위해 전체 export와 CSV/EXCEL 파일은 [Excel 다운로드 준비]를 누른 뒤 생성합니다."
            )
        else:
            st.caption(
                f"대형표 다운로드: {row_count:,}건 × {col_count:,}열입니다. "
                "속도를 위해 CSV/EXCEL 파일은 [Excel 다운로드 준비]를 누른 뒤 생성합니다."
            )

        c1, c2, c3 = st.columns(3)

        with c1:
            if st.button(
                f"{download_label_prefix}Excel 다운로드 준비",
                key=f"sims_prepare_download_{key_suffix}",
                width="stretch",
            ):
                try:
                    ss["__ui_rerun_reason"] = "download_prepare"
                    ss["__sims_download_prepare_table_key"] = str(table_key or "").strip()
                except Exception:
                    pass
                ss[ready_key] = True
                log.info('[chat.download.prepare] requested rows=%s expected_rows=%s cols=%s',
                         row_count, expected_rows_int, col_count)
                st.rerun()

        with c2:
            st.caption("CSV/EXCEL 버튼은 준비 후 표시됩니다.")

        with c3:
            run_llm = st.button(
                "LLM 분석",
                key=f"sims_llm_analysis_btn_lazy_{key_suffix}",
                disabled=not _result_analysis_enabled(clicked_action),
                width="stretch",
            )

        if run_llm:
            _run_clicked_sims_llm_analysis(
                prompt=prompt,
                key_suffix=key_suffix,
                table_key=table_key,
                action=clicked_action,
                message_id=clicked_message_id,
                analysis_ctx=analysis_ctx,
                context_source=analysis_ctx_source,
            )

        return

    cached = ss.get(bytes_key)
    col_sig = tuple(str(c) for c in download_df.columns)

    if (
        isinstance(cached, dict)
        and cached.get("rows") == row_count
        and cached.get("cols") == col_count
        and tuple(cached.get("col_sig") or []) == col_sig
        and isinstance(cached.get("csv_bytes"), (bytes, bytearray))
        and (
            isinstance(cached.get("excel_bytes"), (bytes, bytearray))
            or cached.get("excel_bytes") is None
        )
    ):
        csv_bytes = cached["csv_bytes"]
        excel_bytes = cached["excel_bytes"]
        log.debug(
            "[chat] download bytes cache hit key=%s rows=%s cols=%s",
            key_suffix,
            row_count,
            col_count,
        )
    else:
        t0 = time.perf_counter()
        log.info('[chat.download.prepare] start rows=%s cols=%s', row_count, col_count)

        if (clicked_meta or {}).get("exact_columns"):
            from app.ui.sims_table_display import exact_display_places, prepare_exact_table_cells
            download_df = prepare_exact_table_cells(_drop_sensitive_columns(download_df), clicked_meta)
        try:
            # CSV has no sheet metadata; retain it only on the original Excel source.
            csv_download_df = (download_df if (clicked_meta or {}).get("exact_columns")
                               else _sanitize_dataframe_for_excel(pd.DataFrame(download_df, copy=False)))
            csv_bytes = csv_download_df.to_csv(index=False).encode("utf-8-sig")
        except Exception:
            log.exception(
                "[chat] CSV download bytes failed key=%s rows=%s cols=%s",
                key_suffix,
                row_count,
                col_count,
            )
            csv_bytes = download_df.to_csv(index=False).encode("utf-8-sig")

        excel_bytes: bytes | None = None
        excel_started = time.perf_counter()
        try:
            from app.ui.hospital_order_calculation_display import write_hospital_excel_if_any
            bio = io.BytesIO()
            with pd.ExcelWriter(bio, engine="openpyxl") as writer:
                from app.ui.order_calculation_presentation import write_order_excel_if_any
                if not write_hospital_excel_if_any(
                    writer, download_df, sanitize=_sanitize_dataframe_for_excel,
                    format_sheet=_apply_sims_excel_number_formats,
                ) and not _write_supplier_stock_shortage_excel_if_any(writer, download_df) and not write_order_excel_if_any(
                    writer, download_df, sanitize=_sanitize_dataframe_for_excel, format_sheet=_apply_sims_excel_number_formats,
                ):
                    excel_download_df = _sanitize_dataframe_for_excel(download_df)
                    for col in (clicked_meta or {}).get("exact_columns", ()):
                        if col in download_df:
                            excel_download_df[col] = pd.Series([
                                None if pd.isna(v) else str(int(v)) if abs(int(v)) >= 10**15 else int(v)
                                for v in download_df[col]], index=download_df.index, dtype=object)
                    decimals = (clicked_meta or {}).get("decimal_columns", ())
                    if decimals:
                        for col in decimals:
                            excel_download_df[col] = pd.Series([
                                None if pd.isna(v) or v == "" else
                                str(v) if len(Decimal(str(v)).normalize().as_tuple().digits) > 15
                                else _sanitize_excel_value(Decimal(str(v)))
                                for v in download_df[col]], index=download_df.index, dtype=object)
                    excel_download_df.to_excel(writer, index=False, sheet_name="SIMS")
                    _apply_sims_excel_number_formats(writer, excel_download_df, "SIMS")
                    if decimals:
                        sheet = writer.sheets["SIMS"]
                        sheet.freeze_panes = "C2"
                        for col in decimals:
                            idx = excel_download_df.columns.get_loc(col) + 1
                            for row in range(2, len(excel_download_df) + 2):
                                cell = sheet.cell(row=row, column=idx)
                                fmt = "#,##0.00" if exact_display_places(col) else "#,##0"
                                cell.number_format = fmt + ";[Red]-" + fmt
            excel_bytes = bio.getvalue()
            log.info('[chat.download.excel] complete rows=%s bytes=%s seconds=%.3f',
                     row_count, len(excel_bytes), time.perf_counter() - excel_started)
        except Exception as exc:
            log.warning(
                "[chat] Excel download bytes failed key=%s rows=%s cols=%s error=%s seconds=%.3f",
                key_suffix,
                row_count,
                col_count,
                type(exc).__name__,
                time.perf_counter() - excel_started,
            )

        ss[bytes_key] = {
            "rows": row_count,
            "cols": col_count,
            "col_sig": col_sig,
            "csv_bytes": csv_bytes,
            "excel_bytes": excel_bytes,
        }

        log.info(
            "[chat] download bytes prepared lazy=%s rows=%s cols=%s cells=%s eager_max_cells=%s %.3fs",
            is_large_download,
            row_count,
            col_count,
            row_count * col_count,
            eager_max_cells,
            time.perf_counter() - t0,
        )

    _render_sims_result_actions_fragment(
        key_suffix=key_suffix,
        csv_bytes=csv_bytes,
        csv_name=csv_name,
        excel_bytes=excel_bytes,
        xlsx_name=xlsx_name,
        prompt=prompt,
        table_key=table_key,
        clicked_action=clicked_action,
        clicked_message_id=clicked_message_id,
        analysis_ctx=analysis_ctx,
        context_source=analysis_ctx_source,
        clicked_meta=clicked_meta,
        download_label_prefix=download_label_prefix,
    )


# SIMS 결과 카드 하단 액션 버튼 직접 렌더링.
# - fragment 렌더 이슈를 피하기 위한 안정판.
def _render_sims_result_actions_plain(
    *,
    key_suffix: str,
    csv_bytes: bytes,
    csv_name: str,
    excel_bytes: bytes | None,
    xlsx_name: str,
    prompt: str,
    table_key: str = "",
    clicked_action: str = "",
    clicked_message_id: str = "",
    clicked_meta: Optional[Dict[str, Any]] = None,
    download_df: Optional[pd.DataFrame] = None,
) -> None:
    """
    SIMS 결과 하단 액션 버튼 직접 렌더링.
    fragment 렌더 이슈를 피하기 위한 안정판.
    """
    from app.services.erp_table_query_service import allow_result
    if not allow_result(clicked_action, clicked_meta, export=True):
        return
    _chat_log_info_once(
        f"render_action_buttons::{key_suffix}",
        "[chat] render action buttons key=%s csv=%s xlsx=%s",
        key_suffix,
        csv_name,
        xlsx_name,
    )

    c1, c2, c3 = st.columns(3)

    with c1:
        st.download_button(
            "CSV 저장",
            data=csv_bytes,
            file_name=csv_name,
            mime="text/csv",
            key=f"sims_csv_{key_suffix}",
            width="stretch",
        )

    with c2:
        if isinstance(excel_bytes, (bytes, bytearray)):
            st.download_button(
                "EXCEL 저장",
                data=excel_bytes,
                file_name=xlsx_name,
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                key=f"sims_xlsx_{key_suffix}",
                width="stretch",
            )
        else:
            st.caption("Excel 다운로드를 준비하지 못했습니다.")

    with c3:
        run_llm = st.button(
            "LLM 분석",
            key=f"sims_llm_analysis_btn_{key_suffix}",
            disabled=not _result_analysis_enabled(clicked_action),
            width="stretch",
        )

    if run_llm:
        analysis_ctx, analysis_ctx_source = _select_sims_analysis_ctx_for_table(
            table_key=table_key,
            action=clicked_action,
            meta=clicked_meta,
            download_df=download_df,
        )
        _run_clicked_sims_llm_analysis(
            prompt=prompt,
            key_suffix=key_suffix,
            table_key=table_key,
            action=clicked_action,
            message_id=clicked_message_id,
            analysis_ctx=analysis_ctx,
            context_source=analysis_ctx_source,
        )

# LLM 분석 버튼 클릭 시, fragment runner가 준비되지 않은 경우에 대비한 fallback 함수.
# - 이 함수는 전체 앱을 rerun해서 LLM 분석을 실행하는 기존 방식이다.
def _render_sims_llm_analysis_button(key_suffix: str, prompt: Optional[str] = None) -> None:
    """
    SIMS 결과 카드 하단에 LLM 분석 버튼을 표시한다.

    Streamlit fragment를 사용해서 버튼 클릭 시 전체 화면을 rerun하지 않고,
    버튼/분석 결과 영역만 갱신한다.
    """
    _render_sims_llm_analysis_fragment(
        key_suffix=key_suffix,
        prompt=(
            prompt
            or "현재 조회 결과를 핵심 요약, 주요 수치, 주의할 점, 다음 조회 제안 순서로 분석해줘"
        ),
    )

# ──────────────────────────────────────────────────────────────────────────────
# 퍼블릭 API
# ──────────────────────────────────────────────────────────────────────────────
def wire_chat_context(room: Optional[Dict[str, Any]] = None) -> None:
    """
    채팅 화면에서 사용할 공용 상태를 초기화/연결.
    여러 번 호출해도 안전(idempotent).
    """
    ss = st.session_state
    ss.setdefault("__chat_inbox", [])        # 외부에서 밀어넣는 메시지 큐
    ss.setdefault("__chat_history", [])      # 렌더된 메시지들
    # ✅ "이번 런에서 아래(pending_area)에서 1회 렌더"할 항목 큐
    ss.setdefault("__chat_pending_items", []) 
    ss.setdefault("__sims_last_push_sig", None)
    ss.setdefault("__sims_selected_action", None)
    ss.setdefault("__sims_push_count", 0)
    # ❌ room dict에 inbox/history(DF 포함)를 꽂으면 save_chat_rooms JSON dump에서 터짐
    #    (room은 “저장 객체”, session_state는 “런타임 객체”로 분리 유지)
    # if room is not None:
    #     room.setdefault("inbox", ss["__chat_inbox"])
    #     room.setdefault("history", ss["__chat_history"])

# 내부 유틸리티 함수 (사용자 메시지/LLM 답변과 달리,
# 채팅 history에 저장된 SIMS 표 아이템을 식별하고 관리하는 함수)
def _is_sims_table_history_item(item: Any) -> bool:
    """
    채팅 history에 저장된 SIMS 표 아이템인지 판단한다.
    일반 LLM 답변/사용자 메시지는 제거하지 않는다.
    """
    if not isinstance(item, dict):
        return False

    meta = item.get("meta") or {}

    return (
        item.get("type") == "table"
        or meta.get("kind") == "table"
        or bool(meta.get("table_key"))
    )


def _coerce_sims_display_time(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if re.fullmatch(r"\d{2}:\d{2}:\d{2}", text):
        return text
    try:
        return dt.datetime.fromisoformat(text.replace("Z", "+00:00")).strftime("%H:%M:%S")
    except Exception:
        pass
    m = re.search(r"(\d{2}:\d{2}:\d{2})", text)
    return m.group(1) if m else text[:8]


def _coerce_sims_result_datetime(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        return parsed.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        pass

    m = re.search(
        r"(\d{4})[-/.]?(\d{2})[-/.]?(\d{2})[ T]+(\d{2}):(\d{2}):(\d{2})",
        text,
    )
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)} {m.group(4)}:{m.group(5)}:{m.group(6)}"

    return ""


def _sims_result_datetime_text(item: Dict[str, Any], meta: Dict[str, Any]) -> str:
    for value in (
        meta.get("created_at"),
        item.get("time"),
        meta.get("time"),
        meta.get("ts"),
        meta.get("timestamp"),
    ):
        text = _coerce_sims_result_datetime(value)
        if text:
            return text
    return ""


def _format_sims_elapsed_ms(value: Any) -> str:
    """Format persisted response elapsed milliseconds without noisy decimals."""
    try:
        elapsed_ms = max(0, int(round(float(value))))
    except Exception:
        return ""

    if elapsed_ms < 60_000:
        return f"{elapsed_ms / 1000:.1f}초"

    minutes, seconds = divmod(elapsed_ms // 1000, 60)
    return f"{minutes}분 {seconds}초"


def _sims_response_timing_text(meta: Dict[str, Any]) -> str:
    completed_at = _coerce_sims_result_datetime((meta or {}).get("response_completed_at"))
    elapsed_text = _format_sims_elapsed_ms((meta or {}).get("elapsed_ms"))
    if not completed_at or not elapsed_text:
        return ""
    return f"응답완료 {completed_at} (처리 {elapsed_text})"


def _attach_sims_response_timing(payload: Dict[str, Any], session_state: Dict[str, Any]) -> None:
    """Finalize request timing once and keep restored/history payloads immutable."""
    if not isinstance(payload, dict):
        return

    meta = dict(payload.get("meta") or {})
    order_timing = bool(meta.get("order_calculation_editable"))
    panel_timing = bool(meta.get("panel_request_timing"))
    if not bool(meta.get("nlq")) and not order_timing and not panel_timing:
        return

    # History restoration must never remeasure a completed response.
    if (
        _coerce_sims_result_datetime(meta.get("request_started_at"))
        and _coerce_sims_result_datetime(meta.get("response_completed_at"))
        and isinstance(meta.get("elapsed_ms"), (int, float))
    ):
        return

    context = session_state.get("__sims_nlq_response_timing") or {}
    if (order_timing or panel_timing) and (not bool(meta.get("nlq")) or not context):
        context = meta
    started_at = _coerce_sims_result_datetime(context.get("request_started_at"))
    if not started_at:
        return

    try:
        elapsed_ms = max(
            0,
            int(round((time.monotonic() - float(context.get("request_started_monotonic"))) * 1000)),
        )
    except Exception:
        elapsed_ms = 0

    meta["request_started_at"] = started_at
    meta["response_completed_at"] = dt.datetime.now().isoformat(timespec="seconds")
    meta["elapsed_ms"] = elapsed_ms
    if order_timing or panel_timing:
        meta["elapsed_authority"] = "sims_response_timing_request_to_chat_ready"
        meta.pop("request_started_monotonic", None)
    payload["meta"] = meta
    session_state.pop("__sims_nlq_response_timing", None)


def _append_finalized_nlq_case(payload: Dict[str, Any], session_state: Dict[str, Any]) -> None:
    """Persist one safe case record only after chat delivery and timing are final."""
    meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    if not bool(meta.get("nlq")):
        return
    try:
        question = sanitize_llm_text(str(meta.get("nlq_query") or ""), label="nlq_case_question")
        append_nlq_case_record(
            payload,
            session_state,
            runtime_context=_chat_runtime_log_context(),
            question=question,
            normalized_question=question,
            logger=log,
        )
    except Exception as exc:
        # Logging must never change a completed user response.
        log.warning("[nlq.case] prepare_failed error_class=%s", type(exc).__name__)

# SIMS 표 유지 정책
# - reference: 사용자가 계속 보면서 판단해야 하는 기준표
# - drilldown : 기준표를 보면서 추가 확인하는 보조조회표
REFERENCE_TABLE_ACTIONS = {
    "품목별 매출 추세 분석",
    "품목별 매출 추세 요약표",
    "품목별 매출 예상",
    "매출처별 매출 예상",
    "영업사원별 매출 예상",
    "지역별 매출 예상",
    "제약사별 매출 추세 분석",
    "제약사별 매출 추세 분석 요약표",
    "품목별 재고부족현황",
            "매입처별 재고부족 현황",
            "매입처별 재고부족 현황",
    "제품재고현황 조회",
    "제품재고장",
}

def _sims_table_role_from_action(action_name: Any, meta: Optional[Dict[str, Any]] = None) -> str:
    """
    SIMS 표를 기준표(reference) / 보조조회표(drilldown)로 구분한다.

    reference:
      - 재고부족/매출예상/매출추세/제품재고장처럼 계속 보면서 판단해야 하는 표

    drilldown:
      - 입고/출고/수불/제품/거래처처럼 기준표를 보며 추가 확인하는 표
    """
    meta = meta or {}

    role = str(meta.get("table_role") or "").strip().lower()
    if role in {"reference", "drilldown"}:
        return role

    action = str(action_name or meta.get("action") or meta.get("title") or "").strip()
    analysis_type = str(meta.get("analysis_type") or "").strip()
    summary_type = str(meta.get("summary_type") or "").strip()

    if (
        action in REFERENCE_TABLE_ACTIONS
        or "제품재고장" in action
        or analysis_type in {"sales_trend", "sales_forecast", "customer_sales_forecast", "salesperson_sales_forecast", "region_sales_forecast", "stock_shortage", "supplier_stock_shortage", "manufacturer_sales_trend", "manufacturer_sales_trend_summary"}
        or summary_type in {"product_summary", "product_forecast", "product_stock_shortage", "supplier_stock_shortage", "manufacturer_trend_detail", "manufacturer_trend_summary"}
    ):
        return "reference"

    return "drilldown"


def _sims_table_role_from_item(item: Dict[str, Any]) -> str:
    meta = item.get("meta") or {}
    action_name = (
        item.get("action")
        or item.get("title")
        or meta.get("action")
        or meta.get("title")
        or ""
    )
    return _sims_table_role_from_action(action_name, meta)


def _sims_table_key_from_item(item: Dict[str, Any]) -> str:
    meta = item.get("meta") or {}
    return str(meta.get("table_key") or "").strip()

def _old_sims_table_force_key(item: Dict[str, Any], meta: Dict[str, Any], uid: str = "") -> str:
    raw = (
        str(meta.get("table_key") or "")
        or str(item.get("id") or "")
        or str(item.get("seq") or "")
        or str(uid or "")
        or "unknown"
    )
    safe = re.sub(r"[^0-9A-Za-z가-힣_\-:]+", "_", raw)
    return f"__sims_force_render_old_table::{safe}"


def _is_old_sims_table_force_rendered(item: Dict[str, Any], meta: Dict[str, Any], uid: str = "") -> bool:
    return bool(st.session_state.get(_old_sims_table_force_key(item, meta, uid)))


def _set_old_sims_table_force_rendered(
    item: Dict[str, Any],
    meta: Dict[str, Any],
    uid: str = "",
    enabled: bool = True,
) -> None:
    force_key = _old_sims_table_force_key(item, meta, uid)
    if enabled:
        st.session_state[force_key] = True
    else:
        st.session_state[force_key] = False


def _is_current_balance_reference(item, meta, uid=""):
    """Resolve the immediate visible parent, never the whole chain or a title match."""
    ss = st.session_state
    store = ss.get("__sims_export_table_provenance_by_key") or {}
    current = store.get(ss.get("__sims_current_table_source_key"), {})
    key = meta.get("table_key")
    if not key or ss.get(_old_sims_table_force_key(item, meta, uid)) is False:
        return False
    latest = ss.get("__sims_last_table_key")
    child = store.get(latest, {})
    if latest and latest == ss.get("__sims_latest_followup_table_key") and child.get("source_table_key"):
        source_key = child["source_table_key"]
        source = store.get(source_key, {})
        if key != source.get("balance_result_key", source_key) or key == latest:
            return False
        parent = store.get(key, {})
        runtime = _chat_runtime_log_context()
        return bool(all(runtime.get(k) and str(runtime[k]) == parent.get(k) == child.get(k) == source.get(k)
                        for k in ("user_id", "company_id", "room_id"))
                    and parent["room_id"] == str(ss.get("current_room") or "")
                    and parent.get("query_scope") == source.get("query_scope")
                    and (not child.get("query_scope") or child["query_scope"] == parent.get("query_scope")))
    return bool(key == current.get("balance_reference_key")
                and meta.get("query_scope") and meta["query_scope"] == current.get("query_scope")
                and meta.get("source_room_id") == current.get("source_room_id") == str(ss.get("current_room") or ""))


def _is_current_sims_table_item(item: Dict[str, Any], meta: Dict[str, Any]) -> bool:
    """
    현재 새로 조회한 SIMS 표인지 판정.
    현재표만 무거운 full dataframe 렌더를 수행하고,
    이전 표는 lightweight placeholder로 둔다.
    """
    if not isinstance(item, dict):
        return False

    # 후보표는 항상 즉시 보여야 한다.
    if bool(meta.get("candidate_table")):
        return True

    item_id = str(item.get("id") or "").strip()
    item_table_key = str(meta.get("table_key") or item.get("table_key") or "").strip()

    last_id = str(st.session_state.get("__sims_last_msg_id") or "").strip()
    last_table_key = str(st.session_state.get("__sims_last_table_key") or "").strip()

    if last_id and item_id and item_id == last_id:
        return True

    if last_table_key and item_table_key and item_table_key == last_table_key:
        return True

    return False


_LIGHT_HISTORY_RERUN_REASONS = {
    "sims_panel_open",
    "sims_action_change",
    "current_table_followup",
    "old_table_history_refresh",
    "chat_room_change",
    "download_prepare",
}


def _ui_rerun_reason() -> str:
    try:
        return str(
            st.session_state.get("__ui_rerun_reason_current")
            or st.session_state.get("__ui_rerun_reason")
            or ""
        ).strip()
    except Exception:
        return ""


def _history_render_stats() -> Dict[str, Any]:
    try:
        stats = st.session_state.setdefault("__ui_rerun_perf_stats", {})
        if not isinstance(stats, dict):
            stats = {}
            st.session_state["__ui_rerun_perf_stats"] = stats
        stats.setdefault("history_tables_rendered", 0)
        stats.setdefault("history_tables_skipped", 0)
        return stats
    except Exception:
        return {}


def _record_history_table_render(*, skipped: bool) -> None:
    stats = _history_render_stats()
    key = "history_tables_skipped" if skipped else "history_tables_rendered"
    try:
        stats[key] = int(stats.get(key) or 0) + 1
    except Exception:
        pass


def _is_latest_sims_table_key(item: Dict[str, Any], meta: Dict[str, Any]) -> bool:
    table_key = str(meta.get("table_key") or item.get("table_key") or "").strip()
    latest_followup_key = str(st.session_state.get("__sims_latest_followup_table_key") or "").strip()
    if latest_followup_key:
        return bool(table_key and table_key == latest_followup_key)
    last_table_key = str(st.session_state.get("__sims_last_table_key") or "").strip()
    return bool(table_key and last_table_key and table_key == last_table_key)


def _should_full_render_sims_table(item: Dict[str, Any], meta: Dict[str, Any], uid: str = "") -> bool:
    """
    full dataframe render 여부.
    - 현재 새 조회표: full render
    - 기준표(reference): 유지
    - 사용자가 '이전 표 다시 표시'를 누른 표: full render
    - 그 외 이전 drilldown 표: placeholder
    """
    try:
        role = _sims_table_role_from_item(item)
        render_old_reference = str(
            os.getenv("SIMS_RENDER_OLD_REFERENCE_TABLES", "0")
        ).strip().lower() in {"1", "true", "yes", "y", "on"}

        # 이전 기준표도 기본은 접는다.
        # 현재표만 펼치고, 이전 표는 사용자가 [이전 표 다시 표시]를 눌렀을 때만 렌더한다.
        if role == "reference" and render_old_reference:
            return True
    except Exception:
        pass

    rerun_reason = _ui_rerun_reason()
    render_path = str(st.session_state.get("__sims_table_render_path") or "").strip()
    if _is_old_sims_table_force_rendered(item, meta, uid):
        try:
            log.debug(
                "[old_table.render] message_id=%s table_key=%s mode=full reason=forced current_source_key=%s current_source_action=%s",
                str(item.get("id") or ""),
                str(meta.get("table_key") or item.get("table_key") or "").strip(),
                str(st.session_state.get("__sims_current_table_source_key") or "").strip(),
                str(st.session_state.get("__sims_current_table_source_action") or "").strip(),
            )
        except Exception:
            pass
        return True

    if _is_current_balance_reference(item, meta, uid):
        return True

    try:
        item_table_key = str(meta.get("table_key") or item.get("table_key") or "").strip()
        current_source_key = str(st.session_state.get("__sims_current_table_source_key") or "").strip()
        if item_table_key and current_source_key and item_table_key == current_source_key:
            latest = st.session_state.get("__sims_last_table_key")
            if latest and latest != item_table_key:
                if st.session_state.get(_old_sims_table_force_key(item, meta, uid)) is False:
                    return False
                # Legacy active tables may not carry an export identity. Never use
                # that exception to open another table or contradict a recorded owner.
                owner = (st.session_state.get("__sims_export_table_provenance_by_key") or {}).get(item_table_key, {})
                runtime = _chat_runtime_log_context()
                if any(owner.get(k) and owner[k] != str(runtime.get(k) or "")
                       for k in ("user_id", "company_id", "room_id")):
                    return False
            return True
    except Exception:
        pass

    if render_path == "history" and rerun_reason in _LIGHT_HISTORY_RERUN_REASONS:
        if rerun_reason == "current_table_followup" and _is_latest_sims_table_key(item, meta):
            return True
        if rerun_reason == "download_prepare":
            table_key = str(meta.get("table_key") or item.get("table_key") or "").strip()
            prepare_key = str(st.session_state.get("__sims_download_prepare_table_key") or "").strip()
            if table_key and prepare_key and table_key == prepare_key:
                return True
        return False

    if _is_current_sims_table_item(item, meta):
        return True

    return False


def _render_old_sims_table_placeholder(
    item: Dict[str, Any],
    meta: Dict[str, Any],
    data: pd.DataFrame,
    uid: str,
) -> None:
    """
    이전 SIMS 표는 rerun 때마다 무거운 dataframe을 다시 그리지 않고
    요약만 표시한다.
    """
    action_name = str(item.get("action") or meta.get("action") or item.get("title") or "SSAI 결과").strip()

    try:
        row_count = int(
            meta.get("row_count_total")
            or meta.get("download_row_count")
            or meta.get("row_count")
            or len(data)
            or 0
        )
    except Exception:
        row_count = len(data) if isinstance(data, pd.DataFrame) else 0

    try:
        display_rows = int(meta.get("display_row_count") or len(data) or 0)
    except Exception:
        display_rows = len(data) if isinstance(data, pd.DataFrame) else 0

    try:
        col_count = int(meta.get("column_count") or (len(data.columns) if isinstance(data, pd.DataFrame) else 0))
    except Exception:
        col_count = 0

    st.caption(
        f"저장된 조회 결과: {action_name} / 전체 {row_count:,}건"
        + (f" / 표시 {display_rows:,}건" if display_rows and display_rows != row_count else "")
        + (f" / {col_count:,}열" if col_count else "")
        + " — 속도를 위해 표 렌더링을 생략했습니다."
    )
    try:
        table_key = str(meta.get("table_key") or item.get("table_key") or "").strip()
        reason = _ui_rerun_reason() or "old_table"
        log.debug(
            "[chat.history.table_skip] reason=%s action=%s table_key=%s rows=%s",
            reason,
            action_name,
            table_key,
            row_count,
        )
    except Exception:
        pass
    _record_history_table_render(skipped=True)

    force_key = _old_sims_table_force_key(item, meta, uid)
    try:
        log.debug(
            "[old_table.render] message_id=%s table_key=%s mode=placeholder current_source_key=%s current_source_action=%s",
            str(item.get("id") or ""),
            str(meta.get("table_key") or item.get("table_key") or "").strip(),
            str(st.session_state.get("__sims_current_table_source_key") or "").strip(),
            str(st.session_state.get("__sims_current_table_source_action") or "").strip(),
        )
    except Exception:
        pass

    if st.button(
        "이전 표 다시 표시",
        key=f"show_old_sims_table_{uid}",
        width="content",
    ):
        before_force = _is_old_sims_table_force_rendered(item, meta, uid)
        _set_old_sims_table_force_rendered(item, meta, uid, True)
        try:
            log.info(
                "[old_table.toggle] message_id=%s table_key=%s before_force=%s after_force=%s current_source_key=%s current_source_action=%s",
                str(item.get("id") or ""),
                str(meta.get("table_key") or item.get("table_key") or "").strip(),
                before_force,
                _is_old_sims_table_force_rendered(item, meta, uid),
                str(st.session_state.get("__sims_current_table_source_key") or "").strip(),
                str(st.session_state.get("__sims_current_table_source_action") or "").strip(),
            )
        except Exception:
            pass
        st.rerun()


# SIMS 표 history 유지 정책 함수
# - current-table은 최신 표만 가리킨다.
# - 반면 room/history의 assistant 결과는 사용자가 다시 읽을 수 있어야 한다.
# - 표 렌더링 비용은 기존 history placeholder 정책으로 제어한다.
def _prune_old_sims_table_history(
    new_table_key: Optional[str] = None,
    new_item: Optional[Dict[str, Any]] = None,
    previous_current_source_key: Optional[str] = None,
) -> None:
    """
    SIMS 표 history 유지 정책.

    현재표 교체와 history 보존은 서로 다른 계약이다. 새 표가 들어와도
    이전 assistant table message/table_key를 삭제하지 않는다. 이전 표는
    `_should_full_render_sims_table()`의 placeholder/명시적 재표시 경로로
    렌더 비용을 제한한다.
    """
    ss = st.session_state
    keep_table_keys: set[str] = set()
    if new_table_key:
        keep_table_keys.add(str(new_table_key))
    previous_current_source_key_from_state = str(
        ss.pop("__sims_previous_current_table_source_key_for_prune", "") or ""
    ).strip()
    previous_current_source_target_key = str(
        ss.pop("__sims_previous_current_table_source_target_key_for_prune", "") or ""
    ).strip()
    ss.pop("__sims_previous_current_table_source_action_for_prune", None)
    if (
        previous_current_source_target_key
        and str(new_table_key or "").strip()
        and previous_current_source_target_key != str(new_table_key or "").strip()
    ):
        try:
            if str(ss.get("__old_table_history_refresh_key_pending") or "").strip() == previous_current_source_target_key:
                ss.pop("__old_table_history_refresh_key_pending", None)
        except Exception:
            pass
        previous_current_source_key_from_state = ""
    previous_current_source_key = str(
        previous_current_source_key
        or previous_current_source_key_from_state
        or ""
    ).strip()
    if previous_current_source_key:
        keep_table_keys.add(previous_current_source_key)

    def _source_table_key_from_item(x: Dict[str, Any]) -> str:
        try:
            meta = x.get("meta") if isinstance(x.get("meta"), dict) else {}
            return str(
                meta.get("source_table_key")
                or meta.get("source_key")
                or x.get("source_table_key")
                or ""
            ).strip()
        except Exception:
            return ""

    def _table_key_list(items: list[Any]) -> list[str]:
        out: list[str] = []
        for x in items:
            if isinstance(x, dict) and _is_sims_table_history_item(x):
                tk = _sims_table_key_from_item(x)
                if tk:
                    out.append(tk)
        return out

    def _history_identity(item: Any) -> str:
        if not isinstance(item, dict):
            return f"obj:{id(item)}"
        try:
            msg_id = str(item.get("id") or item.get("message_id") or "").strip()
            if msg_id:
                return f"msg:{msg_id}"
            table_key = _sims_table_key_from_item(item)
            if table_key:
                return f"table:{table_key}"
        except Exception:
            pass
        return f"obj:{id(item)}"

    authoritative_order: dict[str, int] = {}

    def _ordered_reconcile_items(old_items: list[Any], restored_item: Dict[str, Any]) -> list[Any]:
        deduped: list[Any] = []
        seen: set[str] = set()
        restored_ident = _history_identity(restored_item)
        for item in old_items:
            ident = _history_identity(item)
            if ident in seen:
                continue
            seen.add(ident)
            deduped.append(item)
        if restored_ident in seen:
            return deduped
        restored_order = authoritative_order.get(restored_ident)
        if restored_order is None:
            return deduped + [restored_item]
        insert_at = len(deduped)
        for idx, item in enumerate(deduped):
            item_order = authoritative_order.get(_history_identity(item))
            if item_order is not None and item_order > restored_order:
                insert_at = idx
                break
        return deduped[:insert_at] + [restored_item] + deduped[insert_at:]

    room_obj = None
    try:
        room_obj = _get_current_room_from_session()
    except Exception:
        room_obj = None

    prune_containers: list[tuple[str, list[Any], Optional[Dict[str, Any]], Optional[str]]] = []
    try:
        prune_containers.append(("session.__chat_history", list(ss.get("__chat_history") or []), None, "__chat_history"))
    except Exception:
        prune_containers.append(("session.__chat_history", [], None, "__chat_history"))
    if isinstance(room_obj, dict):
        for channel in ("history", "sims_messages", "gen_messages", "messages"):
            try:
                prune_containers.append((f"room.{channel}", list(room_obj.get(channel) or []), room_obj, channel))
            except Exception:
                prune_containers.append((f"room.{channel}", [], room_obj, channel))
        try:
            for idx, item in enumerate(list(room_obj.get("history") or [])):
                authoritative_order.setdefault(_history_identity(item), idx)
        except Exception:
            pass

    protected_previous_item: Optional[Dict[str, Any]] = None
    if previous_current_source_key and isinstance(room_obj, dict):
        try:
            for channel in ("history", "sims_messages", "gen_messages", "messages"):
                for candidate in list(room_obj.get(channel) or []):
                    if not isinstance(candidate, dict) or not _is_sims_table_history_item(candidate):
                        continue
                    if _sims_table_key_from_item(candidate) == previous_current_source_key:
                        protected_previous_item = candidate
                        raise StopIteration
        except StopIteration:
            pass
        except Exception:
            protected_previous_item = None

    all_table_items: list[Dict[str, Any]] = []
    for _container_name, items, _owner, _key in prune_containers:
        for x in items:
            if isinstance(x, dict) and _is_sims_table_history_item(x):
                all_table_items.append(x)
    if isinstance(new_item, dict) and _is_sims_table_history_item(new_item):
        all_table_items.append(new_item)

    source_table_keys: set[str] = set()
    if previous_current_source_key:
        source_table_keys.add(previous_current_source_key)
    for x in all_table_items:
        source_key = _source_table_key_from_item(x)
        if source_key:
            source_table_keys.add(source_key)
            keep_table_keys.add(source_key)

    if isinstance(new_item, dict) and not bool((new_item.get("meta") or {}).get("current_table_followup")):
        new_key_str = str(new_table_key or "").strip()
        for x in reversed(all_table_items):
            try:
                x_meta = x.get("meta") if isinstance(x.get("meta"), dict) else {}
                if bool(x_meta.get("current_table_followup")):
                    continue
                tk = _sims_table_key_from_item(x)
                if tk and tk != new_key_str:
                    source_table_keys.add(tk)
                    keep_table_keys.add(tk)
                    break
            except Exception:
                pass

    def _prune_list(items: list[Any]) -> list[Any]:
        table_items: list[Dict[str, Any]] = []
        normal_items: list[Any] = []

        for x in items:
            if not _is_sims_table_history_item(x):
                normal_items.append(x)
                continue

            if isinstance(x, dict):
                table_items.append(x)

        # 기준표는 전부 유지
        reference_ids: set[int] = set()
        forced_ids: set[int] = set()
        protected_source_ids: set[int] = set()
        drilldown_items: list[Dict[str, Any]] = []

        for x in table_items:
            role = _sims_table_role_from_item(x)
            try:
                x_meta = x.get("meta") if isinstance(x.get("meta"), dict) else {}
                if _is_old_sims_table_force_rendered(x, x_meta or {}, ""):
                    forced_ids.add(id(x))
                    tk = _sims_table_key_from_item(x)
                    if tk:
                        keep_table_keys.add(tk)
            except Exception:
                pass
            try:
                tk = _sims_table_key_from_item(x)
                if tk and tk in source_table_keys:
                    protected_source_ids.add(id(x))
                    keep_table_keys.add(tk)
            except Exception:
                pass
            if role == "reference":
                reference_ids.add(id(x))
                tk = _sims_table_key_from_item(x)
                if tk:
                    keep_table_keys.add(tk)
            else:
                drilldown_items.append(x)

        # Canonical room/history is an audit trail as well as a render source.
        # A drilldown retention limit must not remove an earlier assistant
        # answer merely because a new current-table result was created. The
        # renderer keeps old tables lightweight until a user reopens one.
        keep_drilldown = drilldown_items
        keep_drilldown_ids = {id(x) for x in keep_drilldown}

        for x in keep_drilldown:
            tk = _sims_table_key_from_item(x)
            if tk:
                keep_table_keys.add(tk)

        out: list[Any] = []
        for x in items:
            if not _is_sims_table_history_item(x):
                out.append(x)
                continue

            if isinstance(x, dict):
                if id(x) in reference_ids or id(x) in forced_ids or id(x) in protected_source_ids or id(x) in keep_drilldown_ids:
                    out.append(x)

        return out

    for container_name, old_items, owner, owner_key in prune_containers:
        try:
            restored_previous = False
            if (
                container_name == "session.__chat_history"
                and previous_current_source_key
                and isinstance(protected_previous_item, dict)
                and previous_current_source_key not in set(_table_key_list(old_items))
            ):
                old_items = _ordered_reconcile_items(old_items, protected_previous_item)
                restored_previous = True
            input_keys = _table_key_list(old_items)
            new_items = _prune_list(old_items)
            output_keys = _table_key_list(new_items)
            if owner is None:
                ss[str(owner_key)] = new_items
            elif isinstance(owner, dict) and owner_key:
                owner[str(owner_key)] = new_items
            removed = [k for k in input_keys if k not in set(output_keys)]
            if restored_previous:
                log.info(
                    "[old_table.reconcile] container=%s protected_key=%s restored=True removed=%s",
                    container_name,
                    previous_current_source_key,
                    removed,
                )
            if input_keys or removed:
                log.debug(
                    "[old_table.prune] container=%s new_table_key=%s previous_current_source_key=%s input=%s protected=%s removed=%s",
                    container_name,
                    str(new_table_key or ""),
                    previous_current_source_key,
                    input_keys,
                    sorted(keep_table_keys),
                    removed,
                )
        except Exception:
            log.exception("[chat] prune %s sims tables failed", container_name)

    # 3) session_state에 보관된 DataFrame 정리
    #    화면 history에 남아 있는 table_key + 새 table_key만 유지한다.
    try:
        tables = ss.get("sims_tables")
        if isinstance(tables, dict):
            ss["sims_tables"] = {
                k: v for k, v in tables.items()
                if str(k) in keep_table_keys
            }
    except Exception:
        log.exception("[chat] prune sims_tables by table policy failed")

    try:
        ctx_cache = ss.get("__sims_analysis_ctx_by_table_key")
        if isinstance(ctx_cache, dict):
            ss["__sims_analysis_ctx_by_table_key"] = {
                str(k): v for k, v in ctx_cache.items()
                if str(k) in keep_table_keys
            }
    except Exception:
        log.exception("[chat] prune sims analysis contexts by table policy failed")

    try:
        log.debug(
            "[chat] preserve SIMS table history; current-table pointer stays latest keep_keys=%s",
            len(keep_table_keys),
        )
    except Exception:
        pass

# 채팅 컨텍스트가 필요한 곳에서 이 함수를 호출해서 세션 상태를 보장한다.
# 예: NLQ/백엔드 푸시, 채팅 패널 렌더 루프 등.
def drain_inbox_to_chat(room: Optional[Dict[str, Any]] = None) -> None:
    """
    인박스에 쌓인 항목(테이블/텍스트/오브젝트)을 채팅 히스토리로 이동.

    ✅ 여기서는 "즉시 렌더"하지 않는다.
    - 이유: 이 함수가 채팅 렌더 루프보다 먼저 호출되면(예: NLQ/백엔드 푸시),
      결과가 화면 상단으로 "튀어" 보일 수 있음.
    - 채팅 UI는 메인에서 render_pending_chat_items(...)로 일관된 순서로 출력한다.

    또한 채팅룸을 JSON으로 저장할 수 있도록, 히스토리에는 DataFrame을 직접 넣지 않고
    (records/columns 형태로) 안전하게 보관한다.
    """
    wire_chat_context(room)  # 안전 호출

    ss = st.session_state
    ss.setdefault("__chat_inbox", [])
    ss.setdefault("__chat_history", [])
    ss.setdefault("__chat_pending_items", [])

    inbox = list(ss["__chat_inbox"])
    if not inbox:
        return

    # DataFrame이 JSON 직렬화 문제를 일으키지 않도록, 저장용 아이템에서 DataFrame 제거/변환
    # - 이번 런에 바로 보여줄 pending 아이템은 원본 그대로 둔다 (DataFrame 포함 가능).
    # - 장기 보관용 히스토리 아이템은 DataFrame 제거/변환해서 저장한다.
    # - 이 함수는 채팅방 history에 아이템을 고정하기 전에 호출하는 것을 권장한다 (예: SIMS 패널에서 LLM 분석 버튼을 눌렀을 때).
    # - SIMS 결과가 채팅방 history에 고정되면, 이후 NLQ/백엔드 푸시가 있어도 해당 결과는 유지되고 새 결과는 그 아래에 쌓이게 된다.
    def _history_safe_item(item: Dict[str, Any]) -> Dict[str, Any]:
        """
        DataFrame/비직렬화 객체를 제거한 저장용 아이템.

        중요:
        - 표는 current_room["history"]에 고정되어야 후속 LLM 답변 후에도 사라지지 않는다.
        - 큰 DataFrame 원본은 room JSON에 저장하지 않고, meta.table_key만 저장한다.
        """
        safe = dict(item)

        if safe.get("type") == "table":
            meta = dict(safe.get("meta") or {})

            # table_key가 있으면 session_state["sims_tables"]에서 다시 그릴 수 있다.
            if meta.get("table_key"):
                meta["kind"] = "table"
                meta.setdefault("table_role", _sims_table_role_from_action(
                    safe.get("action") or safe.get("title") or meta.get("action"),
                    meta,
                ))

                # JSON 저장/화면 재렌더에 불필요한 대용량 데이터 제거
                meta.pop("df", None)
                meta.pop("columns", None)

                safe["meta"] = meta
                safe.setdefault("content", safe.get("title") or f"📊 {meta.get('action') or 'SSAI 결과'}")

                for k in ("data", "df", "df_display", "records", "columns"):
                    safe.pop(k, None)

                return safe

                # text/object SIMS payload는 일반 채팅 history 렌더에서 content를 사용한다.
                # content가 없으면 push는 성공해도 화면에는 빈 assistant bubble처럼 보일 수 있다.
                if safe.get("type") in {"text", "object"}:
                    text_content = str(
                        safe.get("content")
                        or safe.get("message")
                        or safe.get("data")
                        or (safe.get("meta") or {}).get("summary_md")
                        or safe.get("title")
                        or ""
                    ).strip()

                    if text_content:
                        safe["content"] = text_content
                        safe.setdefault("role", "assistant")


            # table_key가 없는 예전 payload는 최소한 records/columns로 저장
            df = safe.get("data")
            if not isinstance(df, pd.DataFrame):
                df = safe.get("df_display")
            if not isinstance(df, pd.DataFrame):
                df = safe.get("df")

            if isinstance(df, pd.DataFrame):
                safe["columns"] = list(df.columns)
                safe["records"] = df.to_dict(orient="records")

            for k in ("data", "df", "df_display"):
                safe.pop(k, None)

        return safe
    
    moved = 0
    while ss["__chat_inbox"]:

        item = ss["__chat_inbox"].pop(0)
        _ensure_table_json_safe(item)

        # (A) 이번 런에서 바로 보여줄 pending
        ss["__chat_pending_items"].append(item)

        # (B) 장기 보관/재렌더용 히스토리
        safe_item = _history_safe_item(item)

        # SIMS 표는 최신 1개만 유지한다.
        # 이전 SIMS 표까지 매 rerun마다 렌더링하면 974행 x 97열 같은 큰 표에서 매우 느려진다.
        try:
            if _is_sims_table_history_item(safe_item):
                _prune_old_sims_table_history(
                    new_table_key=(safe_item.get("meta") or {}).get("table_key"),
                    new_item=safe_item,
                )
        except Exception:
            log.exception("[chat] prune old sims table before append failed")

        ss["__chat_history"].append(safe_item)


        # (C) 현재 채팅방 history에도 고정
        #     이것이 없으면 후속 LLM 답변 rerun 때 SIMS 표가 사라진다.
        try:
            room_obj = room or _get_current_room_from_session()
            if isinstance(room_obj, dict):
                room_obj.setdefault("history", [])

                safe_id = safe_item.get("id")
                exists = False
                if safe_id:
                    exists = any(
                        isinstance(x, dict) and x.get("id") == safe_id
                        for x in room_obj.get("history", [])
                    )

                if not exists:
                    room_obj["history"].append(safe_item)
                canonical_exists = any(
                    isinstance(x, dict) and x.get("id") == safe_id
                    for x in room_obj.get("messages", [])
                )
                if safe_id and not canonical_exists:
                    room_obj.setdefault("messages", []).append(safe_item)
        except Exception as exc:
            log.warning("[chat.drain] persist history failed error_type=%s", type(exc).__name__)

        moved += 1

    if moved:
        log.info(
            "[chat.drain] %s moved=%d history_count=%s pending_count=%s",
            _chat_runtime_log_kv(room),
            moved,
            len(ss.get("__chat_history") or []),
            len(ss.get("__chat_pending_items") or []),
        )

    # (C) room/state 동기화: 이번 런에 drained 된 결과가 즉시 반영되도록
    #     마지막에 1회 호출한다.
    wire_chat_context(room)

def render_pending_chat_items(area, room: Optional[Dict[str, Any]] = None) -> None:
    """이번 런에서 생성된(혹은 남아있는) pending 채팅 아이템을 지정 영역에 1회 렌더."""
    wire_chat_context(room)
    ss = st.session_state

    pending = list((ss.get("__chat_pending_items") or ss.get("__chat_pending_render") or []))

    # 이미 현재 rerun에서 history 영역에 렌더된 메시지는 pending에서 한 번 더 그리지 않는다.
    # SIMS 표를 current_room.history에 고정하면, 첫 rerun에서 history + pending 이중 렌더가 생길 수 있다.
    try:
        rendered_ids = set(ss.get("__chat_rendered_ids_this_run") or [])
        if rendered_ids:
            pending = [
                item for item in pending
                if not item.get("id") or item.get("id") not in rendered_ids
            ]
    except Exception:
        pass

    if not pending:
        ss["__chat_pending_items"] = []
        ss["__chat_pending_render"] = []
        return

    # pending은 "한 번만" 보여주고 비운다.
    ss["__chat_pending_items"] = []
    ss["__chat_pending_render"] = []

    log.info("[chat.render.pending] %s pending=%d", _chat_runtime_log_kv(room), len(pending))

    with area:
        for item in pending:
            previous_render_path = ss.get("__sims_table_render_path")
            try:
                ss["__sims_table_render_path"] = "live"
                _render_chat_item(item, target=area)
                room_obj = room or _get_current_room_from_session()
                if isinstance(room_obj, dict):
                    from app.ui.chat_message_controls import render_chat_message_controls
                    from app.ui.ssai_login import get_current_user, get_selected_company

                    company = get_selected_company() or {}
                    render_chat_message_controls(
                        item,
                        room=room_obj,
                        current_user=get_current_user(),
                        current_company_id=(
                            company.get("company_id") if isinstance(company, dict) else None
                        ),
                    )
            except Exception as exc:
                log.warning("[chat.render.pending] item render failed error_type=%s", type(exc).__name__)
            finally:
                if previous_render_path is None:
                    ss.pop("__sims_table_render_path", None)
                else:
                    ss["__sims_table_render_path"] = previous_render_path

_UNSCOPED_QUERY_NOTICES = {
    "input_required": "조회 조건을 확인해 주세요. 지원하지 않는 조건이나 서로 맞지 않는 조건은 실행하지 않았습니다.",
    "permission_denied": "이 조회를 실행할 권한이 없습니다.",
    "query_error": "조회를 완료하지 못했습니다. 다시 시도해 주세요.",
}


def _source_free_query_notice(payload, meta, action):
    """Return only fixed public guidance, never fields from a refused result."""
    from app.sims.meta.erp_table_feature_registry import get_action_spec

    registered = get_action_spec(action)
    scope_key = registered[0].result_scope_key if registered else ""
    if (not meta.get("nlq") or not meta.get("tableless_result") or
            payload.get("type") != "text" or any(
                payload.get(key) is not None for key in ("df", "df_display", "records")
            ) or meta.get("query_scope") or (scope_key and meta.get(scope_key))):
        return None
    status = meta.get("result_status")
    message = _UNSCOPED_QUERY_NOTICES.get(status)
    if not message:
        return None
    return {
        "type": "text", "title": f"{action} 안내", "action": "조회 안내",
        "data": message, "message": message, "content": message, "final": True,
        "meta": {"nlq": True, "parsed_action": action, "route": meta.get("route"),
                 "result_status": status, "tableless_result": True,
                 "service_call_skipped": bool(meta.get("service_call_skipped")), "_force_push": True},
    }


def wssz(result: Any, action: Optional[str] = None, *, detail_source=None,
         raise_on_verification_error=False) -> Dict[str, Any] | None:
    """
    SIMS 최종 결과를 채팅 히스토리로 1회 푸시하고,
    LLM용 SIMS 컨텍스트(JSON)도 동시에 갱신한다.
    """
    push_started = time.perf_counter()
    wire_chat_context()
    ss = st.session_state

    # 새 SIMS 조회 결과가 들어올 때는 화면 표를 정상 전체 렌더링한다.
    # LLM 분석 버튼 때문에 light 모드였던 상태를 새 조회 시 초기화한다.
    ss["__sims_table_render_mode"] = "full"
    ss.pop("__sims_table_light_reason", None)

    # 1) 결과를 dict payload 로 정규화
    try:
        if isinstance(result, dict):
            payload = _normalize_result_for_chat(result)
        else:
            payload = _normalize_result_for_chat(result)
    except Exception as exc:
        log.warning("[chat.sims.push] normalize result failed error_type=%s", type(exc).__name__)
        return None
    if str(action or payload.get('action') or '').strip() == '병원발주계산':
        log.info('[hospital.delivery_perf] stage=payload_normalized elapsed_ms=%.1f',
                 (time.perf_counter() - push_started) * 1000)

    # 2) 액션명/타이틀 보강
    meta = dict(payload.get("meta") or {})
    payload_action = _canonical_sims_action(payload, meta)
    action_name = _canonical_sims_action(payload, meta, action) or "SIMS"
    if payload_action and action and payload_action != str(action).strip():
        log.warning(
            "[chat.sims.push] action override blocked table_key=%s payload=%s requested=%s",
            str(meta.get("table_key") or "").strip(),
            payload_action,
            str(action).strip(),
        )
    payload["action"] = action_name
    meta["action"] = action_name
    payload.pop("_comparison_input", None)
    if isinstance(result, dict) and result.get("_turnover_detail_source") is not None:
        detail_source = result["_turnover_detail_source"]
        payload.pop("_turnover_detail_source", None)
    from app.services.erp_table_query_service import allow_result
    if not allow_result(action_name, meta, raise_on_verification_error=raise_on_verification_error):
        # A rejected result is never delivered. A public notice is a new, text-only item.
        notice = _source_free_query_notice(payload, meta, action_name) if detail_source is None else None
        if notice is None:
            return None
        payload = notice
        action_name = notice["action"]
        meta = notice["meta"]
    if detail_source is not None:
        origin = detail_source["meta"]
        if (not meta.get("query_scope") or meta["query_scope"] != origin.get("query_scope")
                or action_name != detail_source["action"] or not origin.get("room_id")
                or str(ss.get("current_room") or "") != origin["room_id"]
                or origin.get("full_source_verified") is not True
                or not isinstance(detail_source.get("df"), pd.DataFrame)
                or origin.get("row_count_total") != len(detail_source["df"])):
            return None
    meta.setdefault("table_role", _sims_table_role_from_action(action_name, meta))
    payload["meta"] = meta

    if not _chat_payload_matches_current_company(payload):
        payload_company_id, payload_db_name = _chat_payload_company_sig(payload)
        current_company_id, current_db_name = _chat_current_company_sig()

        log.info(
            "[chat.sims.push] skip stale company payload action=%s payload_company_id=%s current_company_id=%s db_mismatch=%s",
            action_name,
            payload_company_id,
            current_company_id,
            bool(payload_db_name and current_db_name and payload_db_name != current_db_name),
        )
        return None

    # 현재표 후속표는 부모 table_key를 provenance로 보존한다.
    # 후속 결과 자체는 현재표로 승격하지 않고, 다음 성공 신규조회 전까지
    # 가장 최근 성공 신규조회의 full source를 계속 사용한다.
    if bool(meta.get("current_table_followup")):
        source_table_key = str(
            meta.get("source_table_key")
            or ss.get("__sims_current_table_source_key")
            or ""
        ).strip()
        if source_table_key:
            meta["source_table_key"] = source_table_key

    payload["meta"] = meta
    payload.setdefault("title", action_name)


    # ✅ 모든 push payload에 고유 id 부여 (스크롤/중복판정 안정화)
    payload.setdefault("id", str(uuid.uuid4()))
    if str(payload.get("type") or "").strip().lower() == "dashboard_lite":
        room_id = get_current_chat_room_id()
        if not room_id:
            log.warning("[dashboard.chat_push] room_resolved=False pushed=False")
            return None
        dashboard_meta = dict(payload.get("meta") or {})
        dashboard_meta["room_id"] = room_id
        dashboard_meta.setdefault("dashboard_event_id", str(payload.get("id") or ""))
        payload["meta"] = dashboard_meta
        meta = dashboard_meta

    if isinstance(payload, dict) and payload.get("type") == "table":
        meta = dict(payload.get("meta") or {})
        meta.setdefault("table_key", f"sims_{uuid.uuid4().hex[:8]}")
        if action_name == "발주·입고 비교" and not meta.get("source_room_id"):
            meta["source_room_id"] = str(ss.get("current_room") or "")
        if (meta.get("balance_summary") or meta.get("turnover_params")) and meta.get("query_scope"):
            if meta.get("turnover_params") and meta.get("current_table_followup") and not meta.get("balance_reference_key"):
                previous_key = ss.get("__sims_last_table_key")
                previous = (ss.get("__sims_export_table_provenance_by_key") or {}).get(previous_key, {})
                if (previous.get("action") == action_name and previous.get("query_scope") == meta["query_scope"]
                        and previous.get("source_room_id") == meta.get("source_room_id")):
                    meta["balance_reference_key"] = previous_key
            if meta.get("turnover_params") and not meta.get("balance_reference_key"):
                meta["balance_reference_key"] = meta["table_key"]
            meta.setdefault("balance_reference_key", meta["table_key"])
            meta["balance_result_key"] = meta["table_key"]
            if detail_source is not None:
                detail_source["meta"]["balance_reference_key"] = meta["balance_reference_key"]
                detail_source["meta"]["balance_result_key"] = meta["table_key"]
        payload["meta"] = meta

    # ✅ NLQ 등에서 동일 조건 반복 호출 시에도 표 버블을 다시 띄우기 위한 플래그
    force_push = bool(meta.get("_force_push")) or bool(ss.pop("__sims_force_push", False))
    if force_push:
        meta.setdefault("_push_nonce", str(uuid.uuid4()))
        payload["meta"] = meta

    delivery_started = time.perf_counter()
    io_detail_action = str(action_name or "").strip() in {
        "입고명세 조회", "출고명세 조회", "거래명세서 공통 조회", "세금계산서 공통 조회",
        "실재고월집계 조회", "장부재고월집계 조회",
    }

    def _log_io_delivery_stage(stage: str) -> None:
        order_action = str(action_name or '').strip() == '발주 계산'
        hospital_action = str(action_name or '').strip() == '병원발주계산'
        if not io_detail_action and not order_action and not hospital_action:
            return
        current_meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
        log.info(
            ("[hospital.delivery_perf] action=%s request_id=%s stage=%s elapsed_ms=%s source_call_count=%s"
             if hospital_action else
             "[order_calculation.delivery_perf] action=%s request_id=%s stage=%s elapsed_ms=%s source_call_count=%s"
             if order_action else "[io.detail.delivery_perf] action=%s request_id=%s stage=%s elapsed_ms=%s source_call_count=%s"),
            action_name,
            str(current_meta.get("nlq_trace_request_id") or "")[:64],
            stage,
            int((time.perf_counter() - delivery_started) * 1000),
            int(current_meta.get("source_call_count") or 0),
        )

    _log_io_delivery_stage("payload_normalized")

    # 3) LLM용 SIMS 컨텍스트 갱신
    try:
        df = payload.get("df")
        df_display = payload.get("df_display")

        # 1) df / df_display / data / records/columns 순으로 최대한 DF 확보
        if not isinstance(df, pd.DataFrame):
            if isinstance(df_display, pd.DataFrame):
                df = df_display
            elif isinstance(payload.get("data"), pd.DataFrame):
                df = payload["data"]
                df_display = df
            elif "records" in payload and "columns" in payload:
                try:
                    df = pd.DataFrame.from_records(
                        payload["records"], columns=payload["columns"]
                    )
                    df_display = df
                except Exception:
                    df = None
            elif isinstance(payload.get("records"), list) and payload.get("records"):
                try:
                    df = pd.DataFrame.from_records(payload["records"])
                    df_display = df
                except Exception:
                    df = None

        # Only a table reference with its own verified provenance may restore a
        # missing frame. An explicit zero-row frame is a completed result.
        if not isinstance(df, pd.DataFrame) and payload.get('type') == 'table':
            try:
                _mk = (payload.get("meta") or {}).get("table_key")
                if _mk and isinstance(ss.get("sims_tables"), dict):
                    _df2 = ss["sims_tables"].get(_mk)
                    origin = (ss.get('__sims_export_table_provenance_by_key') or {}).get(_mk)
                    if isinstance(origin, dict) and origin.get('action') == action_name and isinstance(_df2, pd.DataFrame) and not _df2.empty:
                        context = _download_source_context(payload, meta, table_key=_mk)
                        if _download_source_provenance_matches(origin, context, candidate_rows=len(_df2))[0]:
                            df = _df2
                            df_display = _df2
            except Exception:
                pass

        if isinstance(df, pd.DataFrame) and not df.empty:
            df = _drop_sensitive_columns(df)
            if isinstance(df_display, pd.DataFrame):
                df_display = _drop_sensitive_columns(df_display)

            if not isinstance(df_display, pd.DataFrame) or df_display.empty:
                df_display = df

            payload["df"] = df
            payload["df_display"] = df_display

            # Query conditions and result metadata have different roles. Passing
            # meta as params duplicates detail summaries in the model context.
            params = _analysis_query_params_from_payload(payload)

            df_llm = _shrink_df_for_llm(
                pd.DataFrame(df_display, copy=False) if action_name == "병원발주계산" else df_display
            )

            if not (meta.get("candidate_table") and action_name in {"매출원장", "매입원장"}):
                _build_sims_context_from_result(
                    payload,      # 정규화된 payload 기준
                    action_name,
                    params,
                    df_llm,
                )
        elif str(payload.get("type") or "").strip().lower() != "dashboard_lite":
            log.info(
                "[chat] SIMS result has no DataFrame; skip context build (keys=%s)",
                list(payload.keys()),
            )

            # 신규 조회의 0건/error 결과는 직전 성공 신규조회의 현재표를
            # 교체하지 않는다. 결과 메시지만 기록하고 기존 full source와
            # 분석 컨텍스트는 다음 성공 신규조회까지 보존한다.
            try:
                if not bool(meta.get("current_table_followup")):
                    preserved_source_key = str(
                        ss.get("__sims_current_table_source_key") or ""
                    ).strip()

                    params = payload.get("params") or {}
                    meta = payload.get("meta") or {}

                    query_summary = str(
                        meta.get("query_summary")
                        or payload.get("query_summary")
                        or ""
                    ).strip()

                    if not query_summary:
                        month_from = str(params.get("month_from") or "").strip()
                        month_to = str(params.get("month_to") or "").strip()
                        date_from = str(params.get("date_from") or "").strip()
                        date_to = str(params.get("date_to") or "").strip()

                        if month_from and month_to:
                            query_summary = f"기간 {month_from}~{month_to}"
                        elif date_from and date_to:
                            query_summary = f"기간 {date_from}~{date_to}"

                    # 표가 없더라도 조건 부족, 후보 선택, 확인 필요, 오류는 0건과
                    # 다른 결과다. 서비스가 만든 업무별 안내를 그대로 보존한다.
                    msg = tableless_user_message({**payload, 'data': payload.get('data') if isinstance(payload.get('data'), str) else ''}, str(action_name or ""))
                    preserve_resolution_guidance = is_guidance_status(meta)
                    guidance_message = msg
                    guidance_title = str(payload.get("title") or "")
                    payload = without_result_table(payload)
                    meta = payload['meta']
                    if isinstance(df, pd.DataFrame) and df.empty and query_result_status(meta) in {'', 'success'}:
                        meta.update(result_status='no_data', empty_result=True)
                    payload["type"] = "text"
                    payload["title"] = f"{action_name} 결과 없음"
                    payload["action"] = str(action_name or "")
                    payload["message"] = msg
                    payload["data"] = msg
                    payload["content"] = msg
                    if preserve_resolution_guidance:
                        payload["title"] = guidance_title
                        payload["message"] = guidance_message
                        payload["data"] = guidance_message
                        payload["content"] = guidance_message
                    if query_summary:
                        meta["query_summary"] = query_summary
                        meta["condition"] = query_summary

                    meta["row_count"] = 0
                    meta["row_count_total"] = 0
                    meta["tableless_result"] = True
                    meta["current_table_cleared"] = False
                    meta["current_table_preserved"] = bool(preserved_source_key)
                    payload["meta"] = meta
                    
                    log.info(
                        "[chat.tableless] preserved current SIMS source %s action=%s source_key=%s",
                        _chat_runtime_log_kv(),
                        action_name,
                        preserved_source_key,
                    )

            except Exception as exc:
                log.warning("[chat.sims.push] clear stale context failed error_type=%s", type(exc).__name__)

    except Exception as exc:
        log.warning("[chat.sims.push] build context failed error_type=%s", type(exc).__name__)
    _log_io_delivery_stage("context_ready")

    # 3.5) (옵션) 컨텍스트만 갱신하고 채팅 푸시는 생략
    # - NLQ(자연어 자동조회) 등에서 "표는 채팅버블로 별도 렌더"할 때,
    #   여기서 즉시 렌더/푸시를 하면 표가 화면 '맨 위'에 찍히는 부작용이 있음.
    # - __sims_silent_push 플래그가 True면, SIMS_CTX만 갱신하고 종료한다.
    if ss.pop("__sims_silent_push", False):
        log.debug("[chat.sims.silent_push] %s action=%s", _chat_runtime_log_kv(), action_name)
        return dict(payload.get("meta") or {})

    # 3.55) SIMS 표를 채팅방 history에서 다시 렌더할 수 있도록 session_state에 보관
    # - 화면용 df_display는 sims_tables에 저장
    # - 다운로드용 전체 df는 sims_export_tables에 별도 저장
    # - 채팅방 history에는 table_key만 저장하고, 실제 DF는 session_state에 보관한다.
    _log_io_delivery_stage("table_stash_start")
    try:
        if isinstance(payload, dict) and payload.get("type") == "table":
            df_full_for_export = payload.get("df")
            df_display_for_ui = payload.get("df_display")

            if isinstance(df_full_for_export, pd.DataFrame):
                df_full_for_export = _drop_sensitive_columns(df_full_for_export)
            else:
                df_full_for_export = None

            if isinstance(df_display_for_ui, pd.DataFrame):
                df_display_for_ui = _drop_sensitive_columns(df_display_for_ui)

            if not isinstance(df_display_for_ui, pd.DataFrame):
                if isinstance(df_full_for_export, pd.DataFrame):
                    df_display_for_ui = df_full_for_export
                elif isinstance(payload.get("data"), pd.DataFrame):
                    df_display_for_ui = payload.get("data")
                else:
                    df_display_for_ui = None

            if (isinstance(df_display_for_ui, pd.DataFrame) and not df_display_for_ui.empty
                    and (payload.get("meta") or {}).get("candidate_table")
                    and action_name in {"매출원장", "매입원장"}):
                meta = dict(payload.get("meta") or {})
                ss.setdefault("sims_tables", {})[meta["table_key"]] = df_display_for_ui
            elif isinstance(df_display_for_ui, pd.DataFrame) and not df_display_for_ui.empty:
                ss.setdefault("sims_tables", {})
                ss.setdefault("sims_export_tables", {})
                ss.setdefault("__sims_export_tables_by_key", {})

                meta = dict(payload.get("meta") or {})
                table_key = meta.get("table_key") or f"sims_{uuid.uuid4().hex[:8]}"

                # 현재표 기준 DF/source key 관리
                # - 일반 SIMS/IO 표: 성공한 새 표가 새로운 원본 기준표가 된다.
                # - 현재표 후속 파생표: 부모 원본 key만 provenance로 보존한다.
                if bool(meta.get("current_table_followup")):
                    source_table_key = str(
                        meta.get("source_table_key")
                        or ss.get("__sims_current_table_source_key")
                        or ""
                    ).strip()
                    if source_table_key:
                        meta["source_table_key"] = source_table_key
                else:
                    previous_source_key = str(ss.get("__sims_current_table_source_key") or "").strip()
                    if previous_source_key and previous_source_key != str(table_key):
                        ss["__sims_previous_current_table_source_key_for_prune"] = previous_source_key
                        ss["__sims_previous_current_table_source_target_key_for_prune"] = str(table_key)
                    ss["__sims_current_table_source_key"] = str(table_key)
                    ss["__sims_current_table_source_action"] = str(action_name or "")

                # 화면 렌더용: 제한된 df_display
                if isinstance(df_full_for_export, pd.DataFrame):
                    df_display_for_ui = _restore_display_fields_from_full_df(
                        df_display_for_ui,
                        pd.DataFrame(df_full_for_export, copy=False) if action_name == "병원발주계산" else df_full_for_export,
                        action=action_name,
                        stage="chat.stash",
                    )
                ss["sims_tables"][table_key] = df_display_for_ui

                # 다운로드용: 전체 df 우선
                if isinstance(df_full_for_export, pd.DataFrame) and not df_full_for_export.empty:
                    ss["sims_export_tables"][table_key] = df_full_for_export
                    ss["__sims_export_tables_by_key"][table_key] = df_full_for_export
                    _stash_sims_export_provenance(table_key, df_full_for_export, payload, meta)
                    meta["download_table_key"] = table_key
                    meta["download_row_count"] = int(len(df_full_for_export))
                    meta["download_column_count"] = int(len(df_full_for_export.columns))
                    meta["download_columns"] = [str(column) for column in df_full_for_export.columns]
                    meta["display_row_count"] = int(len(df_display_for_ui))
                    expected_download_rows = _safe_int_for_download(
                        meta.get("row_count_total") or meta.get("expected_rows"),
                        0,
                    )
                    prepared_download_rows = int(len(df_full_for_export))
                    partial_status = _partial_download_source_status(
                        meta,
                        prepared_rows=prepared_download_rows,
                        expected_rows=expected_download_rows,
                    )
                    if partial_status:
                        meta["download_source_status"] = partial_status

                    log.info(
                        "[chat.stash.export] %s table_key=%s rows=%s display_rows=%s action=%s",
                        _chat_runtime_log_kv(),
                        table_key,
                        len(df_full_for_export),
                        len(df_display_for_ui),
                        action_name,
                    )
                    if _chat_is_nlq_table_meta(meta):
                        log.debug(
                            "[chat.nlq.table] stash export table_key=%s rows=%s",
                            table_key,
                            len(df_full_for_export),
                        )
                else:
                    meta["download_row_count"] = int(len(df_display_for_ui))
                    meta.setdefault("display_row_count", int(len(df_display_for_ui)))

                # ------------------------------------------------------------
                # 현재표 후속분석 전체 기준 보정
                # ------------------------------------------------------------
                # 화면표시는 df_display 일부일 수 있지만,
                # 현재표 후속분석은 전체 조회조건 기준이어야 한다.
                # 대형표 lazy 다운로드 때문에 _get_full_download_df_for_sims_item()가
                # 렌더 시점에 호출되지 않으면, 후속분석이 5,000건 화면표시분만 보게 된다.
                try:
                    action_for_export = str(
                        payload.get("action")
                        or meta.get("action")
                        or action_name
                        or payload.get("title")
                        or ""
                    ).strip()

                    display_rows_for_followup = int(len(df_display_for_ui))
                    expected_rows_for_followup = _expected_analysis_row_count(
                        meta,
                        display_rows_for_followup,
                    )

                    full_source_ready = (
                        isinstance(df_full_for_export, pd.DataFrame)
                        and len(df_full_for_export) == expected_rows_for_followup
                        and meta.get("full_source_verified") is True
                    )
                    if expected_rows_for_followup > display_rows_for_followup and not full_source_ready:
                        item_for_export = {
                            "id": payload.get("id"),
                            "action": action_for_export,
                            "title": payload.get("title"),
                            "params": payload.get("params") or meta.get("params") or {},
                            "meta": meta,
                            "df_display": df_display_for_ui,
                        }

                        full_df_for_followup = _get_full_download_df_for_sims_item(
                            item_for_export,
                            meta,
                            df_display_for_ui,
                        )

                        if (
                            isinstance(full_df_for_followup, pd.DataFrame)
                            and not full_df_for_followup.empty
                            and len(full_df_for_followup) > display_rows_for_followup
                        ):
                            ss["sims_export_tables"][table_key] = full_df_for_followup
                            ss["__sims_export_tables_by_key"][table_key] = full_df_for_followup
                            _stash_sims_export_provenance(
                                table_key,
                                full_df_for_followup,
                                item_for_export,
                                meta,
                            )

                            meta["download_table_key"] = table_key
                            meta["download_row_count"] = int(len(full_df_for_followup))
                            meta["display_row_count"] = int(display_rows_for_followup)
                            meta["row_count_total_for_followup"] = int(len(full_df_for_followup))

                            if action_for_export in {"입고명세 조회", "출고명세 조회"}:
                                full_ctx = _build_full_source_analysis_ctx(
                                    full_df_for_followup, action=action_for_export,
                                    params=_analysis_query_params_from_payload(item_for_export),
                                    meta=meta, display_rows=display_rows_for_followup,
                                )
                                if full_ctx:
                                    full_ctx["table_key"] = str(table_key)
                                    full_ctx["source_table_key"] = str(meta.get("source_table_key") or "")
                                    full_ctx["current_table_followup"] = bool(meta.get("current_table_followup"))
                                    _cache_sims_analysis_ctx_by_table_key(full_ctx)
                                    ss["__sims_analysis_ctx"] = full_ctx
                                    ss["__sims_latest_analysis_key"] = full_ctx.get("analysis_key")
                                    if not full_ctx["current_table_followup"]:
                                        ss["__sims_current_table_source_analysis_ctx"] = full_ctx
                                    log.info(
                                        "[sims.analysis.context] action=%s scope=%s "
                                        "display_rows=%s source_rows=%s table_key=%s",
                                        action_for_export, full_ctx["analysis_scope"], display_rows_for_followup,
                                        len(full_df_for_followup), table_key,
                                    )

                            # lazy full source 보정은 신규 조회에만 현재표를 교체한다.
                            # 후속 결과는 자체 export DF를 보존하되 원본 포인터는 유지한다.
                            if not bool(meta.get("current_table_followup")):
                                previous_source_key = str(ss.get("__sims_current_table_source_key") or "").strip()
                                if previous_source_key and previous_source_key != str(table_key):
                                    ss["__sims_previous_current_table_source_key_for_prune"] = previous_source_key
                                    ss["__sims_previous_current_table_source_target_key_for_prune"] = str(table_key)
                                ss["__sims_current_table_source_key"] = str(table_key)
                                ss["__sims_current_table_source_action"] = action_for_export

                            log.info(
                                "[chat.stash.followup] %s action=%s table_key=%s display_rows=%s full_rows=%s expected_rows=%s",
                                _chat_runtime_log_kv(),
                                action_for_export,
                                table_key,
                                display_rows_for_followup,
                                len(full_df_for_followup),
                                expected_rows_for_followup,
                            )
                    elif expected_rows_for_followup > display_rows_for_followup:
                        log.info(
                            "[chat.full_source.reuse] action=%s full_rows=%s display_rows=%s source_call_count=%s",
                            action_for_export,
                            expected_rows_for_followup,
                            display_rows_for_followup,
                            int(meta.get("source_call_count") or 0),
                        )

                except Exception as exc:
                    log.warning("[chat.stash.export] followup full dataframe failed error_type=%s", type(exc).__name__)


                ss["__sims_last_table_key"] = table_key
                ss["__sims_last_table_action"] = action_name
                if bool(meta.get("current_table_followup")):
                    ss["__sims_latest_followup_table_key"] = str(table_key)
                    ss["__ui_rerun_reason"] = "current_table_followup"

                meta["kind"] = "table"
                meta["table_key"] = table_key
                meta.setdefault(
                    "table_role",
                    _sims_table_role_from_action(
                        payload.get("action") or payload.get("title") or meta.get("action"),
                        meta,
                    ),
                )
                meta.setdefault("row_count", int(len(df_full_for_export) if isinstance(df_full_for_export, pd.DataFrame) else len(df_display_for_ui)))
                meta.setdefault("column_count", int(len(df_display_for_ui.columns)))

                if _chat_is_nlq_table_meta(meta):
                    try:
                        source_key_now = str(ss.get("__sims_current_table_source_key") or "").strip()
                        if source_key_now == str(table_key):
                            log.debug(
                                "[chat.nlq.table] promoted current source action=%s table_key=%s rows=%s",
                                action_name,
                                table_key,
                                int(meta.get("download_row_count") or meta.get("row_count") or len(df_display_for_ui)),
                            )
                    except Exception:
                        pass

                if _chat_is_stock_io_action(action_name):
                    try:
                        source_key_now = str(ss.get("__sims_current_table_source_key") or "").strip()
                        if source_key_now == str(table_key):
                            log.info(
                                "[stock.table] promoted current source action=%s table_key=%s rows=%s",
                                action_name,
                                table_key,
                                int(meta.get("download_row_count") or meta.get("row_count") or len(df_display_for_ui)),
                            )
                    except Exception:
                        pass

                payload["meta"] = meta
                payload.setdefault("content", payload.get("title") or f"📊 {action_name}")

    except Exception as exc:
        log.warning("[chat.stash.export] table preparation failed error_type=%s", type(exc).__name__)
    _log_io_delivery_stage("table_stash_complete")


    # 3.56) JSON 저장/재렌더 안전화 (DataFrame → meta records/columns)
    _ensure_table_json_safe(payload)
    _log_io_delivery_stage("json_safe_complete")

    # 4) 중복 PUSH 방지 (NLQ는 동일 결과라도 표를 다시 띄울 수 있게 옵션 허용)
    meta = dict(payload.get("meta") or {})
    force_push = bool(meta.get("_force_push")) or bool(ss.pop("__sims_force_push", False))
    if force_push:
        meta.setdefault("_push_nonce", str(uuid.uuid4()))
        payload["meta"] = meta

    sig = _sig(payload)
    # (UX) 동일한 조건을 연달아 물어볼 때도 표를 다시 보고 싶을 수 있음.
    #      "즉시 중복(같은 스크립트 런/짧은 시간 내 중복)"만 막고, 그 외에는 허용.
    if not force_push:
        try:
            import time as _time
            _now = _time.time()
            _last = ss.get("__sims_last_push") or {}
            if _last.get("sig") == sig and (_now - float(_last.get("t") or 0)) < 0.35:
                log.debug(
                    "[chat.sims.skip_duplicate] %s sig=%s",
                    _chat_runtime_log_kv(),
                    sig[:8],
                )
                return dict(payload.get("meta") or {})
        except Exception:
            # 예외 시에는 기존 동작(중복 허용)으로 진행
            pass
    
    # 4-1) ✅ UI 렌더용 테이블은 session_state에 보관하고,
    #      채팅 히스토리에는 table_key만 남겨 JSON 저장/렌더를 안정화
    try:
        if isinstance(payload, dict) and payload.get('type') == 'table':
            # ✅ pandas.DataFrame 은 bool 평가가 불가하므로(or 사용 금지)
            # NOTE: pandas.DataFrame는 bool 평가가 불가하므로(or 사용 금지)
            _df_for_ui = payload.get('df_display')
            if _df_for_ui is None:
                _df_for_ui = payload.get('df')
            if isinstance(_df_for_ui, pd.DataFrame):
                _df_for_ui = _drop_sensitive_columns(_df_for_ui)
                ss.setdefault('sims_tables', {})
                payload.setdefault('meta', {})
                table_key = payload['meta'].get('table_key') or f"sims_{uuid.uuid4().hex[:8]}"
                ss['sims_tables'][table_key] = _df_for_ui
                payload['meta']['kind'] = 'table'
                payload['meta']['table_key'] = table_key
                payload.setdefault('content', payload.get('title') or f"📊 {action_name}")
                payload.pop('df', None)
                payload.pop('df_display', None)
    except Exception as exc:
        log.warning("[chat.stash.export] table stash failed error_type=%s", type(exc).__name__)

    # 4-2) 최소 필드 보강(정렬/렌더)
    if isinstance(payload, dict):
        payload.setdefault('role', 'assistant')
        now_dt = dt.datetime.now()
        payload.setdefault('time', now_dt.strftime('%Y-%m-%d %H:%M:%S'))
        if payload.get('seq') is None:
            ss.setdefault('__seq', 0)
            ss['__seq'] += 1
            payload['seq'] = ss['__seq']
        try:
            meta_for_display = dict(payload.get("meta") or {})
            created_at = str(meta_for_display.get("created_at") or "").strip()
            if not created_at:
                created_at = now_dt.isoformat(timespec="seconds")
            meta_for_display["created_at"] = created_at
            meta_for_display.setdefault("display_time", _coerce_sims_display_time(created_at) or now_dt.strftime("%H:%M:%S"))
            meta_for_display.setdefault("result_seq", int(ss.get("__sims_push_count", 0)) + 1)
            payload["meta"] = meta_for_display
        except Exception as exc:
            log.warning("[chat.sims.push] display metadata failed error_type=%s", type(exc).__name__)

    # 5) 인박스에 넣고 drain
    # NLQ 응답시간은 전체 원본 준비, 현재표 승격, 다운로드 원본 stash가 끝난
    # 뒤에 한 번만 확정한다. 인박스 전달 이후의 history 복원/Streamlit rerender는 제외한다.
    _log_io_delivery_stage("chat_delivery_start")
    _attach_sims_response_timing(payload, ss)
    try:
        tool_route_decision = build_sims_internal_tool_route_decision(payload)
        structured_response = build_structured_response_envelope(
            payload,
            tool_route_decision=tool_route_decision,
        )
        log.debug(
            "[structured.response] schema=%s route=%s result_status=%s source_call_count=%s table_key=%s source_table_key=%s",
            structured_response["schema_version"],
            structured_response["route"]["kind"],
            structured_response["execution"]["result_status"],
            structured_response["execution"]["source_call_count"],
            structured_response["result"]["table"]["table_key"],
            structured_response["result"]["table"]["source_table_key"],
        )
    except ValueError as exc:
        # The derived trace must never prevent legacy chat delivery.
        log.warning("[structured.response] trace_skipped error_type=%s", type(exc).__name__)
    try:
        presentation_overlay = maybe_create_structured_presentation(payload)
        if presentation_overlay.get("status") != "skipped":
            overlays = ss.setdefault("__structured_presentation_poc_overlays", {})
            if isinstance(overlays, dict):
                overlays[str(payload.get("id") or "")] = presentation_overlay
            log.info(
                "[structured.presentation_poc] status=%s reason_code=%s elapsed_ms=%s retry_count=%s tool_call_count=%s "
                "failure_stage=%s exception_class=%s response_present=%s content_present=%s "
                "json_parse_failed=%s schema_validation_failed=%s finish_reason=%s content_type=%s "
                "content_length=%s content_starts_json_object=%s content_ends_json_object=%s content_has_code_fence=%s",
                presentation_overlay.get("status"),
                presentation_overlay.get("reason_code"),
                presentation_overlay.get("elapsed_ms"),
                presentation_overlay.get("retry_count"),
                presentation_overlay.get("tool_call_count"),
                presentation_overlay.get("failure_stage"),
                presentation_overlay.get("exception_class"),
                presentation_overlay.get("response_present"),
                presentation_overlay.get("content_present"),
                presentation_overlay.get("json_parse_failed"),
                presentation_overlay.get("schema_validation_failed"),
                presentation_overlay.get("finish_reason"),
                presentation_overlay.get("content_type"),
                presentation_overlay.get("content_length"),
                presentation_overlay.get("content_starts_json_object"),
                presentation_overlay.get("content_ends_json_object"),
                presentation_overlay.get("content_has_code_fence"),
            )
    except Exception as exc:
        # The optional presentation must never prevent deterministic chat delivery.
        log.warning("[structured.presentation_poc] trace_skipped error_type=%s", type(exc).__name__)
    if detail_source is not None:
        source_meta = detail_source["meta"]
        if (str(ss.get("current_room") or "") != source_meta["room_id"]
                or not allow_result(action_name, source_meta)):
            return None
    if detail_source is not None and not detail_source["df"].empty:
        source_key = detail_source["meta"]["table_key"]
        source_frame = detail_source["df"]
        # R is the sole visible/exportable card. S owns the next Current Table operation.
        for store_name in ("sims_export_tables", "__sims_export_tables_by_key"):
            ss.setdefault(store_name, {})[source_key] = source_frame
        # For an unprojected query the router passes the same object as both R and S.
        # Only the normalized card has the generated chat event ID.
        source_item = detail_source
        if detail_source is result and source_key == meta.get("table_key") and not detail_source.get("id"):
            source_item = dict(detail_source, id=payload.get("id"))
        _stash_sims_export_provenance(source_key, source_frame, source_item, source_meta)
        provenance = ss["__sims_export_table_provenance_by_key"][source_key]
        provenance["revision_params"] = dict(detail_source["params"])
        if payload["meta"].get("source_aggregate") or payload["meta"].get("turnover_params"):
            ctx = _build_sims_analysis_context_from_df(source_frame, result={}, action_name=action_name,
                        params=detail_source["params"], meta=source_meta)
            if ctx:
                ctx["table_key"] = source_key
                _cache_sims_analysis_ctx_by_table_key(ctx)
                ss["__sims_current_table_source_analysis_ctx"] = ctx
        ss["__sims_current_table_source_key"] = source_key
        ss["__sims_current_table_source_action"] = action_name
    if not meta.get("current_table_followup") and meta.get("table_key") == ss.get("__sims_current_table_source_key"):
        ss.pop("__sims_comparison_input", None)
        if (action_name == "발주·입고 비교" and meta.get("full_source_verified")
                and meta.get("table_key") and isinstance(result, dict) and "_comparison_input" in result):
            ss["__sims_comparison_input"] = (meta["table_key"], meta["query_scope"],
                                             ss.get("current_room"), result["_comparison_input"])
    if payload.get("type") == "table" and isinstance(result, dict):
        try:
            if (result.get("action") or (result.get("meta") or {}).get("action") or action) == action_name:
                _bind_analysis_source(payload)
        except Exception as exc:
            log.warning("[analysis.attachment] source unavailable error_type=%s", type(exc).__name__)
    ss.setdefault("__chat_inbox", [])
    ss["__chat_inbox"].append(payload)
    drain_inbox_to_chat()
    _append_finalized_nlq_case(payload, ss)
    ss["__sims_last_push_sig"] = sig
    try:
        import time as _time
        ss["__sims_last_push"] = {"sig": sig, "t": _time.time()}
    except Exception:
        pass
    ss["__sims_push_count"] += 1
    _log_io_delivery_stage("chat_delivery_complete")

    # ✅ 표 버블로 스크롤(메인에서 pop해서 실행)
    # 메인 렌더는 <div id="jump-{message_id}"> 앵커를 만들기 때문에
    # __scroll_to_msg에도 반드시 "jump-" 접두어가 포함되어야 한다.
    try:
        _mid = payload.get("id") or (payload.get("meta") or {}).get("id")
        if _mid:
            ss["__sims_last_msg_id"] = _mid
            ss["__scroll_to_msg"] = f"jump-{_mid}"
        else:
            ss["__scroll_to_msg"] = f"jump-{payload.get('id')}"
    except Exception:
        ss["__scroll_to_msg"] = f"jump-{payload.get('id')}"

    # 기존 로그 + 디버그용 SIMS_PUSH 로그
    rows = cols = None  # ✅ 항상 기본값 선할당(예외 발생해도 UnboundLocal 방지)
    try:
        # ❗ pandas.DataFrame 에서는 "A or B"가 ValueError를 유발할 수 있어 안전하게 선택
        df_log = (
            payload.get("df") if isinstance(payload.get("df"), pd.DataFrame)
            else (payload.get("df_display") if isinstance(payload.get("df_display"), pd.DataFrame) else None)
        )
        if isinstance(df_log, pd.DataFrame):
            rows = int(df_log.shape[0])
            cols = int(df_log.shape[1])
    except Exception:
        pass

    try:
        meta_log = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
        if rows is None:
            rows = (
                meta_log.get("row_count_total")
                or meta_log.get("download_row_count")
                or meta_log.get("row_count")
                or meta_log.get("display_row_count")
            )
        if cols is None:
            cols = meta_log.get("column_count")
    except Exception:
        pass

    log.info(
        "[chat.sims.push] %s action=%s rows=%s cols=%s sig=%s count=%d table_key=%s",
        _chat_runtime_log_kv(),
        action_name,
        rows,
        cols,
        sig[:8],
        ss["__sims_push_count"],
        (payload.get("meta") or {}).get("table_key") if isinstance(payload.get("meta"), dict) else "",
    )
    timing_meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    if bool(timing_meta.get("nlq")):
        log.info(
            "[sims.response_timing] action=%s message_id=%s request_started_at=%s "
            "response_completed_at=%s elapsed_ms=%s persisted=%s restored=%s",
            action_name,
            str(payload.get("id") or "")[:32],
            timing_meta.get("request_started_at") or "",
            timing_meta.get("response_completed_at") or "",
            timing_meta.get("elapsed_ms") if isinstance(timing_meta.get("elapsed_ms"), (int, float)) else "",
            True,
            False,
        )
    if log.isEnabledFor(logging.DEBUG):
        log.debug(
            "[SIMS_PUSH] %s action=%s rows=%s cols=%s sig=%s count=%d",
            _chat_runtime_log_kv(),
            action_name,
            rows,
            cols,
            sig[:8],
            ss["__sims_push_count"],
        )
    return dict(payload.get("meta") or {})

# 조회조건 텍스트 빌더: meta.query_summary > params 기반 텍스트 
# (meta.query_summary이 있으면 우선 사용, 없으면 params에서 날짜/제품/거래처 등 주요 조건을 뽑아서 조합)   
def _fmt_cond_date_text(value: Any) -> str:
    text = str(value or "").strip()
    digits = "".join(ch for ch in text if ch.isdigit())

    if len(digits) == 8:
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
    if len(digits) == 6:
        return f"{digits[:4]}-{digits[4:6]}"
    return text

def _trans_di_label(value: Any) -> str:
    mapping = {
        "1": "매입분",
        "3": "매출분",
    }
    v = str(value or "").strip()
    return mapping.get(v, v)


def _tax_di_label(value: Any) -> str:
    mapping = {
        "1": "매입",
        "2": "회계매입",
        "3": "매출",
        "4": "회계매출",
    }
    v = str(value or "").strip()
    return mapping.get(v, v)


def _io_prefix_label(value: Any) -> str:
    mapping = {
        "0": "정상입고",
        "1": "입고반품",
        "2": "장부입고",
        "3": "미결입고",
        "4": "기타입고",
        "5": "정상출고",
        "6": "출고반품",
        "7": "장부출고",
        "8": "미결출고",
        "9": "기타출고",
    }
    v = str(value or "").strip()
    return mapping.get(v, v)

def _stock_side_label(value: Any) -> str:
    v = str(value or "").strip().lower()
    if v in {"in", "입고", "매입"}:
        return "입고집계대상"
    if v in {"out", "출고", "매출"}:
        return "출고집계대상"
    return str(value or "").strip()

# =====================================================================
# 조회조건 텍스트 빌더: meta.query_summary > params 기반 텍스트
# (meta.query_summary이 있으면 우선 사용, 없으면 params에서 날짜/제품/거래처 등 주요 조건을 뽑아서 조합)
# =====================================================================
def _build_query_condition_text(item: Dict[str, Any]) -> str:

    params = dict(item.get("params") or {})
    meta = dict(item.get("meta") or {})

    query_summary = str(meta.get("query_summary") or "").strip()

    # 마스터 NLQ는 nlq_goods/nlq_vendors 쪽에서 만든 query_summary가
    # 가장 정확하다. params를 다시 해석하면 거래처명 + 법정읍면동명처럼
    # 불필요한 조건이 섞일 수 있으므로 우선 사용한다.
    if bool(meta.get("master_nlq")) and query_summary:
        return "조회조건: " + query_summary
    # 분석/KPI는 서비스에서 만든 query_summary가 가장 정확하다.
    # 예: 기간 / 분석자료원 / 추세판정
    if bool(meta.get("analytics")) and query_summary:
        return "조회조건: " + query_summary

    bits = []


    date_from = params.get("date_from")
    date_to = params.get("date_to")
    month_from = params.get("month_from")
    month_to = params.get("month_to")

    if date_from or date_to:
        if str(date_from or "") == str(date_to or "") and date_from:
            bits.append(f"기간 {_fmt_cond_date_text(date_from)}")
        else:
            bits.append(
                f"기간 {_fmt_cond_date_text(date_from)} ~ {_fmt_cond_date_text(date_to)}"
            )
    elif month_from or month_to:
        if str(month_from or "") == str(month_to or "") and month_from:
            bits.append(f"기준월 {_fmt_cond_date_text(month_from)}")
        else:
            bits.append(
                f"기준월 {_fmt_cond_date_text(month_from)} ~ {_fmt_cond_date_text(month_to)}"
            )

            
    source_mode = params.get("source_mode") or params.get("분석자료원")
    if source_mode:
        source_label = {
            "auto": "자동",
            "monthly_book": "월집계-장부재고",
            "monthly_real": "월집계-실재고",
            "detail": "출고상세",
        }.get(str(source_mode), str(source_mode))
        bits.append(f"분석자료원 {source_label}")    
    
    
    if params.get("physic_cd"):
        if params.get("physic_nm"):
            bits.append(f"제품 {params.get('physic_cd')} ({params.get('physic_nm')})")
        else:
            bits.append(f"제품 {params.get('physic_cd')}")
    elif params.get("physic_nm"):
        bits.append(f"제품명 {params.get('physic_nm')}")

    if params.get("ven_cd"):
        if params.get("ven_nm"):
            bits.append(f"거래처 {params.get('ven_cd')} ({params.get('ven_nm')})")
        else:
            bits.append(f"거래처 {params.get('ven_cd')}")
    elif params.get("ven_nm"):
        bits.append(f"거래처명 {params.get('ven_nm')}")

    # 거래처 마스터 NLQ 한글 params fallback
    vendor_param_map = [
        ("거래처코드", "거래처코드"),
        ("거래처명", "거래처명"),
        ("대표자명", "대표자명"),
        ("사업자등록번호", "사업자등록번호"),
        ("전화번호", "전화번호"),
        ("영업사원명", "영업사원명"),
        ("단가적용처명", "단가적용처명"),
        ("재고적용처명", "재고적용처명"),
        ("등록자", "등록자"),
        ("등록일자", "등록일자"),
        ("수정자", "수정자"),
        ("수정일자", "수정일자"),
    ]

    for key, label in vendor_param_map:
        v = str(params.get(key) or "").strip()
        if v:
            text = f"{label} {v}"
            if text not in bits:
                bits.append(text)

    if params.get("in_seq"):
        bits.append(f"입고순번 {params.get('in_seq')}")
    if params.get("out_seq"):
        bits.append(f"출고순번 {params.get('out_seq')}")
    if params.get("trans_seq"):
        bits.append(f"거래명세서순번 {params.get('trans_seq')}")
    if params.get("tax_seq"):
        bits.append(f"세금계산서순번 {params.get('tax_seq')}")

    if params.get("trans_di"):
        bits.append(f"거래명세서구분 {_trans_di_label(params.get('trans_di'))}")
    if params.get("tax_di"):
        bits.append(f"세금계산서구분 {_tax_di_label(params.get('tax_di'))}")

    if params.get("io_gu_prefix"):
        bits.append(f"입출고구분 {_io_prefix_label(params.get('io_gu_prefix'))}")

    if params.get("stock_side"):
        bits.append(f"집계방향 {_stock_side_label(params.get('stock_side'))}")

    has_mismatch_trans = str(params.get("only_mismatch_trans") or "").upper() in {"Y", "1", "TRUE"}
    has_mismatch_tax = str(params.get("only_mismatch_tax") or "").upper() in {"Y", "1", "TRUE"}
    has_mismatch_any = str(params.get("only_mismatch") or "").upper() in {"Y", "1", "TRUE"}

    if has_mismatch_trans:
        bits.append("거래명세서 불일치만")

    if has_mismatch_tax:
        bits.append("세금계산서 불일치만")

    if has_mismatch_any and not (has_mismatch_trans or has_mismatch_tax):
        bits.append("불일치만")


    if params.get("ven_group_nm"):
        bits.append(f"거래처그룹명 {params.get('ven_group_nm')}")
    if params.get("ven_kind_nm"):
        bits.append(f"거래처종류명 {params.get('ven_kind_nm')}")

    # 도로명주소 / 지역 조건
    sido_nm = (
        params.get("sido_nm")
        or params.get("road_sido_nm")
        or params.get("시도명")
    )
    if sido_nm:
        bits.append(f"시도명 {sido_nm}")

    gugun_nm = (
        params.get("gugun_nm")
        or params.get("road_gugun_nm")
        or params.get("시구군명")
    )
    if gugun_nm:
        bits.append(f"시구군명 {gugun_nm}")

    dong_nm = (
        params.get("dong_nm")
        or params.get("road_dong_nm")
        or params.get("법정읍면동명")
        or params.get("법정동명")
    )
    if dong_nm:
        bits.append(f"법정읍면동명 {dong_nm}")

    road_nm = (
        params.get("road_nm")
        or params.get("도로명")
    )
    if road_nm:
        bits.append(f"도로명 {road_nm}")

    road_addr_kw = (
        params.get("road_addr_kw")
        or params.get("road_address_kw")
        or params.get("도로명주소")
    )
    if road_addr_kw:
        bits.append(f"도로명주소 {road_addr_kw}")

    addr_kw = (
        params.get("addr_kw")
        or params.get("address_kw")
        or params.get("주소")
        or params.get("상세주소")        
    )
    if addr_kw:
        bits.append(f"주소 {addr_kw}")


    if params.get("maker_cd"):
        if params.get("maker_nm"):
            bits.append(f"제조사 {params.get('maker_cd')} ({params.get('maker_nm')})")
        else:
            bits.append(f"제조사 {params.get('maker_cd')}")
    elif params.get("maker_nm"):
        bits.append(f"제조사명 {params.get('maker_nm')}")

    if params.get("order_cd"):
        if params.get("order_nm"):
            bits.append(f"발주처 {params.get('order_cd')} ({params.get('order_nm')})")
        else:
            bits.append(f"발주처 {params.get('order_cd')}")
    elif params.get("order_nm"):
        bits.append(f"발주처명 {params.get('order_nm')}")

    if params.get("buy_cd"):
        if params.get("buy_nm"):
            bits.append(f"매입처 {params.get('buy_cd')} ({params.get('buy_nm')})")
        else:
            bits.append(f"매입처 {params.get('buy_cd')}")
    elif params.get("buy_nm"):
        bits.append(f"매입처명 {params.get('buy_nm')}")

    if params.get("real_ven_cd"):
        if params.get("real_ven_nm"):
            bits.append(f"실납처 {params.get('real_ven_cd')} ({params.get('real_ven_nm')})")
        else:
            bits.append(f"실납처 {params.get('real_ven_cd')}")
    elif params.get("real_ven_nm"):
        bits.append(f"실납처명 {params.get('real_ven_nm')}")

    if params.get("sales_man"):
        if params.get("sales_man_nm"):
            bits.append(f"영업사원 {params.get('sales_man')} ({params.get('sales_man_nm')})")
        else:
            bits.append(f"영업사원 {params.get('sales_man')}")
    elif params.get("sales_man_nm"):
        bits.append(f"영업사원명 {params.get('sales_man_nm')}")

    if params.get("product_group_nm"):
        bits.append(f"제품그룹명 {params.get('product_group_nm')}")
    if params.get("product_di_nm"):
        bits.append(f"제품구분명 {params.get('product_di_nm')}")
    if params.get("product_class_nm"):
        bits.append(f"제품분류명 {params.get('product_class_nm')}")

    if params.get("add_nm"):
        bits.append(f"등록자명 {params.get('add_nm')}")
    if params.get("mod_nm"):
        bits.append(f"수정자명 {params.get('mod_nm')}")

    if params.get("stock_mode"):
        bits.append(f"기준 {params.get('stock_mode')}")

    if params.get("flow_scope"):
        bits.append(f"범위 {params.get('flow_scope')}")

    if params.get("date_basis"):
        bits.append(f"기준일자 {params.get('date_basis')}")

    if params.get("group_basis"):
        bits.append(f"집계기준 {params.get('group_basis')}")

    if params.get("price_mode"):
        bits.append(f"단가기준 {params.get('price_mode')}")

    stock_cds = params.get("stock_cds")

    if isinstance(stock_cds, (list, tuple)) and stock_cds:
        bits.append("재고위치 " + ",".join(str(x) for x in stock_cds))
    elif params.get("stock_cd"):
        bits.append(f"재고위치 {params.get('stock_cd')}")
    elif params.get("stock_nm"):
        bits.append(f"재고위치명 {params.get('stock_nm')}")

    if params.get("stock_apply_cd"):
        bits.append(f"재고적용처 {params.get('stock_apply_cd')}")
    elif params.get("stock_apply_nm"):
        bits.append(f"재고적용처명 {params.get('stock_apply_nm')}")
    
    query_summary = str(meta.get("query_summary") or "").strip()
    if bits:
        return "조회조건: " + " / ".join(bits)
    if query_summary:
        return "조회조건: " + query_summary
    return ""

def _fmt_metric_num(value: Any) -> str:
    try:
        n = float(pd.to_numeric(value, errors="coerce"))
    except Exception:
        return "0"

    if abs(n) < 1e-12:
        return "0"
    if n.is_integer():
        return f"{int(n):,}"
    return f"{n:,.2f}".rstrip("0").rstrip(".")


def _render_sims_numeric_metric(label: str, value: Any) -> None:
    """Render product-table metrics with a shared negative-value emphasis."""
    numeric_value = pd.to_numeric(pd.Series([value]), errors="coerce").iloc[0]
    value_color = "#dc2626" if pd.notna(numeric_value) and float(numeric_value) < 0 else "#1f2937"
    st.caption(label)
    st.markdown(
        (
            "<div style=\"font-size:1.17rem;font-weight:700;line-height:1.25;"
            f"color:{value_color};\">{_fmt_metric_num(value)}</div>"
        ),
        unsafe_allow_html=True,
    )


def _is_product_flow_action(action_name: str) -> bool:
    return action_name == "제품수불현황 조회"


def _is_product_inventory_action(action_name: str) -> bool:
    return action_name == "제품재고현황 조회"

def _is_monthly_stock_action(action_name: str) -> bool:
    return action_name in {"실재고월집계 조회", "장부재고월집계 조회"}

def _is_sales_trend_action(action_name: str) -> bool:
    return action_name in {
        "품목별 매출 추세 분석",
        "품목별 매출 추세 요약표",
        "품목별 매출 예상",
        "매출처별 매출 예상",
        "영업사원별 매출 예상",
        "지역별 매출 예상",
        "제약사별 매출 추세 분석",
        "제약사별 매출 추세 분석 요약표",
        "품목별 재고부족현황",
            "매입처별 재고부족 현황",
            "매입처별 재고부족 현황",
    }


def _build_product_flow_info_caption(meta: Dict[str, Any]) -> str:
    info = meta.get("product_info") or {}
    if not isinstance(info, dict) or not info:
        return ""

    bits = [
        f"제품코드 {str(info.get('제품코드') or '').strip()}",
        f"제품명 {str(info.get('제품명') or '').strip()}",
        f"규격 {str(info.get('규격') or '').strip()}",
        f"최종보험가 {_fmt_metric_num(info.get('최종보험가'))}",
        f"보험코드 {str(info.get('보험코드') or '').strip()}",
        f"표준코드 {str(info.get('표준코드') or '').strip()}",
        f"제조사명 {str(info.get('제조사명') or '').strip()}",
        f"발주처명 {str(info.get('발주처명') or '').strip()}",
        f"제품그룹명 {str(info.get('제품그룹명') or '').strip()}",
    ]

    product_class_nm = str(info.get("제품분류명") or "").strip()
    if product_class_nm:
        bits.append(f"제품분류명 {product_class_nm}")

    special_nm = str(info.get("특수관리제품명") or "").strip()
    if special_nm:
        bits.append(f"특수관리제품명 {special_nm}")

    bits = [x for x in bits if not x.endswith(" ")]
    return "제품정보: " + " / ".join(bits)


def _build_product_inventory_info_caption(meta: Dict[str, Any], item: Dict[str, Any]) -> str:
    info = meta.get("product_info") or {}
    if not isinstance(info, dict) or not info:
        return ""

    bits = [
        f"제품코드 {str(info.get('제품코드') or '').strip()}",
        f"제품명 {str(info.get('제품명') or '').strip()}",
        f"규격 {str(info.get('규격') or '').strip()}",
        f"제조사명 {str(info.get('제조사명') or '').strip()}",
        f"발주처명 {str(info.get('발주처명') or '').strip()}",
        f"제품그룹명 {str(info.get('제품그룹명') or '').strip()}",
    ]

    product_di_nm = str(info.get("제품구분명") or "").strip()
    if product_di_nm:
        bits.append(f"제품구분명 {product_di_nm}")

    product_class_nm = str(info.get("제품분류명") or "").strip()
    if product_class_nm:
        bits.append(f"제품분류명 {product_class_nm}")

    special_nm = str(info.get("특수관리제품명") or "").strip()
    if special_nm:
        bits.append(f"특수관리제품명 {special_nm}")

    insu_cd = str(info.get("보험코드") or "").strip()
    if insu_cd:
        bits.append(f"보험코드 {insu_cd}")

    std_cd = str(info.get("표준코드") or "").strip()
    if std_cd:
        bits.append(f"표준코드 {std_cd}")

    bits.append(f"현보험약가 {_fmt_metric_num(info.get('현보험약가'))}")

    bits = [x for x in bits if not x.endswith(" ")]
    return "제품정보: " + " / ".join(bits)


def _has_explicit_product_filter(meta: Dict[str, Any]) -> bool:
    if not isinstance(meta, dict):
        return False

    product_code_keys = {
        "제품코드",
        "품목코드",
        "상품코드",
        "product_code",
        "goods_code",
        "item_code",
        "prd_cd",
    }

    product_code_key_norms = {
        re.sub(r"[\s_\-]+", "", key).lower()
        for key in product_code_keys
    }

    def _is_product_code_key(key: Any) -> bool:
        key_s = str(key or "").strip()
        if key_s in product_code_keys:
            return True
        return re.sub(r"[\s_\-]+", "", key_s).lower() in product_code_key_norms

    def _has_value(value: Any) -> bool:
        if value is None:
            return False
        if isinstance(value, (list, tuple, set)):
            return any(_has_value(v) for v in value)
        return bool(str(value).strip())

    def _scan_mapping(mapping: Any) -> bool:
        if not isinstance(mapping, dict):
            return False
        for key, value in mapping.items():
            if _is_product_code_key(key) and _has_value(value):
                return True
        return False

    return any(
        _scan_mapping(candidate)
        for candidate in (
            meta.get("params"),
            meta.get("query_params"),
            meta.get("filters"),
            meta,
        )
    )


def _is_single_product_dataframe(data: Any) -> bool:
    if not isinstance(data, pd.DataFrame) or data.empty:
        return False
    candidate_cols = [
        "제품코드",
        "품목코드",
        "상품코드",
        "product_code",
        "goods_code",
        "item_code",
        "prd_cd",
    ]
    for col in candidate_cols:
        if col not in data.columns:
            continue
        try:
            values = data[col].dropna().astype(str).str.strip()
            values = values[values != ""]
            return bool(values.nunique(dropna=True) == 1)
        except Exception:
            return False
    return False


def _should_show_product_inventory_info(meta: Dict[str, Any], data: Any = None) -> bool:
    return _has_explicit_product_filter(meta) or _is_single_product_dataframe(data)

def _render_product_flow_metrics(meta: Dict[str, Any]) -> None:
    labels = ["이월재고", "입고수량", "출고수량", "재고수량"]
    values = [
        meta.get("carry_qty"),
        meta.get("in_qty"),
        meta.get("out_qty"),
        meta.get("stock_qty"),
    ]

    cols = st.columns(4)
    for col, label, value in zip(cols, labels, values):
        with col:
            _render_sims_numeric_metric(label, value)


def _render_product_inventory_metrics(meta: Dict[str, Any]) -> None:
    top_labels = ["이월수량", "입고수량", "출고수량"]
    top_values = [
        meta.get("sum_carry_qty"),
        meta.get("sum_in_qty"),
        meta.get("sum_out_qty"),
    ]

    bottom_labels = ["재고수량", "재고금액", "보험금액"]
    bottom_values = [
        meta.get("sum_stock_qty"),
        meta.get("sum_stock_amt"),
        meta.get("sum_insu_amt"),
    ]

    top_cols = st.columns(3)
    for col, label, value in zip(top_cols, top_labels, top_values):
        with col:
            _render_sims_numeric_metric(label, value)

    bottom_cols = st.columns(3)
    for col, label, value in zip(bottom_cols, bottom_labels, bottom_values):
        with col:
            _render_sims_numeric_metric(label, value)

def _render_monthly_stock_metrics(meta: Dict[str, Any]) -> None:
    if not meta.get("monthly_stock_summary"):
        return

    st.caption("월집계요약")

    top_labels = ["입고수량", "입고할증수량", "입고공급가액", "입고세액"]
    top_values = [
        _fmt_metric_num(meta.get("sum_in_qty")),
        _fmt_metric_num(meta.get("sum_in_bonus_qty")),
        _fmt_metric_num(meta.get("sum_in_supply_amt")),
        _fmt_metric_num(meta.get("sum_in_tax_amt")),
    ]

    bottom_labels = ["출고수량", "출고할증수량", "출고공급가액", "출고세액"]
    bottom_values = [
        _fmt_metric_num(meta.get("sum_out_qty")),
        _fmt_metric_num(meta.get("sum_out_bonus_qty")),
        _fmt_metric_num(meta.get("sum_out_supply_amt")),
        _fmt_metric_num(meta.get("sum_out_tax_amt")),
    ]

    top_cols = st.columns(4)
    for col, label, value in zip(top_cols, top_labels, top_values):
        with col:
            st.caption(label)
            st.markdown(f"### {value}")

    bottom_cols = st.columns(4)
    for col, label, value in zip(bottom_cols, bottom_labels, bottom_values):
        with col:
            st.caption(label)
            st.markdown(f"### {value}")

def _render_sales_trend_metrics(meta: Dict[str, Any]) -> None:
    """
    품목별 매출 추세 분석 상단 요약 헤더.

    예전에는 간단 숫자형으로만 표시했지만,
    채팅 SSOT 정책에서는 패널의 상세 카드 요약을 채팅창에 그대로 표시한다.
    """
    _render_chat_analysis_header(meta)


# ---------------------------------------------------------------------
# 채팅 결과 집계요약 fallback
# ---------------------------------------------------------------------
def _chat_summary_fmt_num(value: Any) -> str:
    n = _chat_parse_num(value)
    if n is None:
        s = str(value or "").strip()
        return s if s else "0"
    if abs(n - int(n)) < 1e-9:
        return f"{int(n):,}"
    return f"{n:,.2f}".rstrip("0").rstrip(".")


def _chat_summary_num_sum(df: pd.DataFrame, col: str) -> float:
    try:
        if not isinstance(df, pd.DataFrame) or df.empty or col not in df.columns:
            return 0.0
        return float(df[col].map(lambda x: _chat_parse_num(x) or 0.0).sum())
    except Exception:
        return 0.0


def _chat_summary_top_counts(df: pd.DataFrame, col: str, limit: int = 10) -> str:
    try:
        if not isinstance(df, pd.DataFrame) or df.empty or col not in df.columns:
            return ""
        s = df[col].fillna("").astype(str).str.strip()
        s = s[(s != "") & (~s.isin(["None", "nan", "NaN", "<NA>", "NaT"]))]
        if s.empty:
            return ""
        return ", ".join(f"{k} {int(v):,}건" for k, v in s.value_counts().head(limit).items())
    except Exception:
        return ""


def _chat_summary_records_line(label: str, rows: Any, *, value_key: str = "row_count", limit: int = 10) -> str:
    if not isinstance(rows, list) or not rows:
        return ""
    parts = []
    for row in rows[:limit]:
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or row.get("제품명") or row.get("거래처명") or row.get("재고위치") or "").strip()
        if not name:
            name = "(미지정)"
        value = row.get(value_key)
        if value is None and value_key != "row_count":
            value = row.get("row_count")
        unit = "건" if value_key == "row_count" else ""
        parts.append(f"{name} {_chat_summary_fmt_num(value)}{unit}")
    if not parts:
        return ""
    return f"{label}: " + ", ".join(parts)


def _chat_summary_condition_text(meta: Dict[str, Any], item: Dict[str, Any]) -> str:
    try:
        qs = str(meta.get("query_summary") or meta.get("condition") or "").strip()
        if qs:
            return qs
        params = item.get("params") or meta.get("params") or {}
        if not isinstance(params, dict):
            return "전체"
        labels = {
            "date_from": "시작일자", "date_to": "종료일자",
            "month_from": "시작월", "month_to": "종료월",
            "physic_cd": "제품코드", "physic_nm": "제품명",
            "ven_cd": "거래처코드", "ven_nm": "거래처명",
            "stock_cd": "재고위치", "stock_nm": "재고위치명",
            "stock_label_text": "재고위치",
            "trans_di": "거래명세서구분", "tax_di": "세금계산서구분",
        }
        parts = []
        for key, label in labels.items():
            value = params.get(key)
            if isinstance(value, (list, tuple, set)):
                value = ", ".join(str(x).strip() for x in value if str(x).strip())
            value = str(value or "").strip()
            if value:
                parts.append(f"{label} {value}")
        return " / ".join(parts) if parts else "전체"
    except Exception:
        return "전체"


def _chat_is_io_summary_action(action_name: str) -> bool:
    action = str(action_name or "")
    return any(
        key in action
        for key in [
            "입고명세", "출고명세", "거래명세서", "세금계산서",
            "월집계", "제품수불", "제품재고", "계약단가", "검증",
        ]
    )


def _build_chat_fallback_summary_md(
    item: Dict[str, Any],
    meta: Dict[str, Any],
    data: Any,
    action_name: str,
) -> str:
    """
    일부 IO/재고 조회 payload가 summary_md 없이 표만 올라오는 경우를 위한
    채팅 표시용 정량 요약 fallback.

    - LLM 분석이 아니라 pandas/meta 기반의 결정적 요약이다.
    - 기존 summary_md가 있는 경우에는 이 함수가 사용되지 않는다.
    """
    if not _chat_is_io_summary_action(action_name):
        return ""
    if bool(meta.get("candidate_table")) or bool(meta.get("current_table_followup")):
        return ""
    if not isinstance(data, pd.DataFrame) or data.empty:
        return ""

    try:
        row_total = int(
            meta.get("download_row_count")
            or meta.get("row_count_total")
            or meta.get("row_count_loaded")
            or meta.get("row_count")
            or len(data)
            or 0
        )
    except Exception:
        row_total = len(data)

    try:
        row_display = int(meta.get("display_row_count") or len(data) or 0)
    except Exception:
        row_display = len(data)

    lines: list[str] = []
    title = str(action_name or item.get("title") or "SSAI 조회").strip() or "SSAI 조회"
    lines.append(f"{title} 집계 요약")
    lines.append("")
    lines.append("분석 기준: 조회된 전체 결과 기준")
    lines.append(f"조회조건: {_chat_summary_condition_text(meta, item)}")
    lines.append(f"전체 조회건수: {row_total:,}건")
    lines.append(f"화면 표시건수: {row_display:,}건")

    # 월집계 서비스는 전체 SQL 집계 결과를 monthly_stock_detail_summary에 보유한다.
    monthly_detail = meta.get("monthly_stock_detail_summary")
    if isinstance(monthly_detail, dict) and monthly_detail:
        numeric_pairs = [
            ("입고수량합계", monthly_detail.get("in_qty_sum") or meta.get("sum_in_qty")),
            ("입고공급가액합계", monthly_detail.get("in_supply_sum") or meta.get("sum_in_supply_amt")),
            ("입고세액합계", monthly_detail.get("in_tax_sum") or meta.get("sum_in_tax_amt")),
            ("출고수량합계", monthly_detail.get("out_qty_sum") or meta.get("sum_out_qty")),
            ("출고공급가액합계", monthly_detail.get("out_supply_sum") or meta.get("sum_out_supply_amt")),
            ("출고세액합계", monthly_detail.get("out_tax_sum") or meta.get("sum_out_tax_amt")),
        ]
        for label, value in numeric_pairs:
            if value not in (None, ""):
                lines.append(f"{label}: {_chat_summary_fmt_num(value)}")

        for label, key in [
            ("월별 상위", "by_month"),
            ("입출고구분별 상위", "by_io_type"),
            ("제품별 상위", "top_products"),
            ("거래처별 상위", "top_vendors"),
            ("재고위치별 상위", "top_stock_locations"),
        ]:
            line = _chat_summary_records_line(label, monthly_detail.get(key), value_key="row_count")
            if line:
                lines.append(line)

        lines.append("답변 규칙: 위 집계는 전체 조회결과 기준입니다.")
        return "\n".join(lines).strip()

    # 일반 IO/명세/검증/재고 표는 현재 payload DataFrame 기준으로 요약한다.
    numeric_cols = [
        "수량", "할증수량", "공급가액", "세액", "합계금액", "할인금액",
        "입고수량", "입고할증수량", "입고공급가액", "입고세액",
        "출고수량", "출고할증수량", "출고공급가액", "출고세액",
        "이월수량", "이월금액", "재고수량", "재고금액", "보험금액",
        "차이금액", "상세합_공급가액", "상세합_세액",
    ]
    added_numeric = 0
    for col in numeric_cols:
        if col in data.columns:
            total = _chat_summary_num_sum(data, col)
            if abs(total) > 1e-9:
                lines.append(f"{col} 합계: {_chat_summary_fmt_num(total)}")
                added_numeric += 1
            if added_numeric >= 12:
                break

    top_cols = [
        ("일자별 상위", "입고일자"),
        ("일자별 상위", "출고일자"),
        ("일자별 상위", "거래명세서일자"),
        ("일자별 상위", "세금계산서일자"),
        ("제품별 상위", "제품명"),
        ("거래처별 상위", "거래처명"),
        ("매입처별 상위", "매입처명"),
        ("재고위치별 상위", "재고위치"),
        ("입출고구분별 상위", "입출고구분"),
        ("명세서구분별 상위", "거래명세서구분명"),
        ("계산서구분별 상위", "세금계산서구분명"),
        ("매입매출구분별 상위", "매입매출구분"),
        ("제조사별 상위", "제조사"),
        ("제조사별 상위", "제조사명"),
    ]
    seen_labels: set[str] = set()
    for label, col in top_cols:
        if label in seen_labels and label.endswith("상위"):
            # 같은 label은 첫 매칭 컬럼만 사용한다.
            continue
        line = _chat_summary_top_counts(data, col)
        if line:
            lines.append(f"{label}: {line}")
            seen_labels.add(label)

    lines.append("답변 규칙: 위 집계는 조회된 전체 결과 기준입니다.")
    return "\n".join(lines).strip()


def _clean_chat_summary_text(summary_md: Any, cond_text: str = "") -> str:
    summary_text = str(summary_md or "").strip()
    if not summary_text:
        return ""

    if cond_text and summary_text.startswith("조회조건:"):
        lines = summary_text.splitlines()[1:]
        summary_text = "\n".join(lines).strip()

    try:
        cleaned_lines = []
        for line in summary_text.splitlines():
            s = str(line or "").strip()
            if not s:
                cleaned_lines.append(line)
                continue
            if (
                s.startswith("조회결과:")
                or s.startswith("조회 완료:")
                or s.startswith("조회완료:")
            ):
                continue
            cleaned_lines.append(line)
        summary_text = "\n".join(cleaned_lines).strip()
    except Exception:
        pass

    return summary_text


def _render_chat_summary_expander(summary_md: Any, cond_text: str = "") -> None:
    summary_text = _clean_chat_summary_text(summary_md, cond_text)
    if not summary_text:
        return
    with st.expander("집계 요약 펼쳐보기", expanded=False):
        st.markdown(summary_text)

# ──────────────────────────────────────────────────────────────────────────────
# 렌더링
# ──────────────────────────────────────────────────────────────────────────────
_CHAT_DUPLICATE_ROW_COUNT_LABELS = (
    "조회결과",
    "조회 결과",
    "조회 완료",
    "조회완료",
    "전체 조회건수",
    "화면 표시건수",
    "��ȸ���",
    "��ȸ �Ϸ�",
    "��ȸ�Ϸ�",
)


_CHAT_DUPLICATE_CONDITION_LABELS = (
    "조회조건",
    "조회 조건",
)


_CHAT_DUPLICATE_PRODUCT_INFO_LABELS = (
    "제품정보",
    "제품 정보",
)


_CHAT_SUMMARY_PRESERVE_KEYWORDS = (
    "조회 결과가 없습니다",
    "조건에 맞는 자료가 없습니다",
    "일부 자료를 불러오지 못했습니다",
    "오류",
    "권한",
    "검증",
    "경고",
    "주의",
    "확인해 주세요",
    "불러오지 못했습니다",
)


def _summary_norm_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip())


def _strip_summary_markup(value: str) -> str:
    s = str(value or "").strip()
    s = re.sub(r"^\s*[-*+]\s+", "", s)
    s = re.sub(r"^\s*\d+[.)]\s+", "", s)
    s = s.strip()
    if s.startswith("**") and "**" in s[2:]:
        s = s.replace("**", "", 2)
    return s.strip()


def _split_summary_label_body(line: str) -> tuple[str, str]:
    s = _strip_summary_markup(str(line or ""))
    if ":" not in s:
        return "", s
    label, body = s.split(":", 1)
    return _summary_norm_text(_strip_summary_markup(label)), _summary_norm_text(_strip_summary_markup(body))


def _should_preserve_summary_line(line: str) -> bool:
    s = _summary_norm_text(line)
    return bool(s and any(keyword in s for keyword in _CHAT_SUMMARY_PRESERVE_KEYWORDS))


def _is_duplicate_row_count_summary_line(line: str) -> bool:
    s = str(line or "").strip()
    if ":" not in s:
        return False

    label, body = _split_summary_label_body(s)
    if label not in _CHAT_DUPLICATE_ROW_COUNT_LABELS:
        return False

    if not body:
        return False

    row_count = r"\d{1,3}(?:,\d{3})*|\d+"
    pure_count = rf"^(?:{row_count})건$"
    whole_screen = rf"^전체\s*(?:{row_count})건\s*/\s*화면\s*표시\s*(?:{row_count})건$"
    parenthesized_display = rf"^(?:{row_count})건\s*\([^)]*(?:{row_count})건[^)]*\)$"
    partial_display = rf"^(?:{row_count})건\s*중\s*(?:{row_count})건(?:\s*(?:표시|기준))?$"
    return bool(
        re.fullmatch(pure_count, body)
        or re.fullmatch(whole_screen, body)
        or re.fullmatch(parenthesized_display, body)
        or re.fullmatch(partial_display, body)
    )


def _is_duplicate_condition_summary_line(line: str, cond_text: str = "") -> bool:
    label, body = _split_summary_label_body(line)
    if label not in _CHAT_DUPLICATE_CONDITION_LABELS or not body:
        return False
    cond_norm = _summary_norm_text(cond_text)
    if cond_norm.startswith("조회조건:") or cond_norm.startswith("조회 조건:"):
        cond_norm = _summary_norm_text(cond_norm.split(":", 1)[1])
    if not cond_norm:
        return False
    return body == cond_norm or body in cond_norm or cond_norm in body


def _is_duplicate_product_info_summary_line(line: str) -> bool:
    label, body = _split_summary_label_body(line)
    if label not in _CHAT_DUPLICATE_PRODUCT_INFO_LABELS or not body:
        return False
    condition_tokens = ("제품코드", "제품명", "제조사", "제조사명")
    return any(token in body for token in condition_tokens)


def _clean_chat_summary_text_v2(summary_md: Any, cond_text: str = "", *, drop_product_info: bool = False) -> str:
    summary_text = str(summary_md or "").strip()
    if not summary_text:
        return ""

    if cond_text and summary_text.startswith(("조회조건:", "��ȸ����:")):
        summary_text = "\n".join(summary_text.splitlines()[1:]).strip()

    cleaned_lines: list[str] = []
    for line in summary_text.splitlines():
        s = str(line or "").strip()
        if not s:
            cleaned_lines.append(line)
            continue
        if _should_preserve_summary_line(s):
            cleaned_lines.append(line)
            continue
        if _is_duplicate_row_count_summary_line(s):
            continue
        if _is_duplicate_condition_summary_line(s, cond_text):
            continue
        if drop_product_info and _is_duplicate_product_info_summary_line(s):
            continue
        cleaned_lines.append(line)
    return "\n".join(cleaned_lines).strip()


def _render_chat_summary_expander_v2(summary_md: Any, cond_text: str = "", *, drop_product_info: bool = False) -> None:
    summary_text = _clean_chat_summary_text_v2(summary_md, cond_text, drop_product_info=drop_product_info)
    if not summary_text:
        return
    with st.expander("집계 요약 펼쳐보기", expanded=False):
        st.markdown(summary_text)


def _is_internal_admin_for_raw_meta() -> bool:
    candidates = []
    try:
        candidates.extend(
            st.session_state.get(key)
            for key in (
                "user",
                "current_user",
                "auth_user",
                "login_user",
                "__ssai_user",
                "ssai_user",
            )
        )
        candidates.append(st.session_state)
    except Exception:
        candidates = []

    for obj in candidates:
        if not isinstance(obj, dict):
            continue
        user_type = str(obj.get("user_type") or obj.get("type") or "").strip().upper()
        if user_type == "SSART_ADMIN":
            return True
    return False


_SIMS_INTERNAL_OBJECT_KEYS = frozenset(
    {
        "params",
        "df",
        "df_display",
        "source_call_count",
        "physical_source_call_count",
        "trace_id",
        "trace_request_id",
        "nlq_trace_request_id",
        "private_routing_metadata",
        "authority_matches",
        "authority_candidates",
    }
)


def _safe_user_facing_payload_text(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        return ""
    text = value.strip()
    lowered = text.lower()
    if text.startswith("{") or any(
        private_key in lowered for private_key in _SIMS_INTERNAL_OBJECT_KEYS
    ):
        return ""
    return text


def _user_facing_internal_object_message(data: Any) -> str | None:
    """내부 SIMS 자료를 JSON으로 표시하지 않고 안전한 안내문으로 바꾼다."""
    if not isinstance(data, dict):
        return None

    nested_meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    payload_keys = {str(key) for key in data}
    meta_keys = {str(key) for key in nested_meta}
    has_internal_shape = bool(
        payload_keys.intersection(_SIMS_INTERNAL_OBJECT_KEYS)
        or meta_keys.intersection(_SIMS_INTERNAL_OBJECT_KEYS)
        or {"records", "columns"}.issubset(payload_keys)
        or {"records", "columns"}.issubset(meta_keys)
        or any(str(key).startswith("_") for key in payload_keys | meta_keys)
    )
    if not has_internal_shape:
        return None

    for value in (
        data.get("message"),
        data.get("content"),
        nested_meta.get("summary_md"),
        nested_meta.get("summary"),
    ):
        text = _safe_user_facing_payload_text(value)
        if text:
            return text

    result_status = str(
        data.get("result_status") or nested_meta.get("result_status") or ""
    ).strip().lower()
    if result_status in {"candidate_required", "selection_required", "ambiguous"}:
        return "조회 후보가 여러 개입니다. 조회 조건을 더 구체적으로 입력해 주세요."
    if result_status in {"input_required", "confirmation_required"}:
        return "조회에 필요한 조건을 확인해 주세요."
    if result_status in {"no_data", "empty", "not_found"}:
        return "해당 조회조건의 자료가 없습니다."
    return "조회 결과가 저장되었습니다."


def _user_facing_chat_message(item: Dict[str, Any], meta: Dict[str, Any], data: Any) -> str:
    """문자형 응답에서도 내부 사전이나 직렬화된 내부 JSON을 직접 표시하지 않는다."""
    for value in (
        item.get("message"),
        data,
        meta.get("summary_md"),
        meta.get("summary"),
    ):
        text = _safe_user_facing_payload_text(value)
        if text:
            return text
    internal_message = _user_facing_internal_object_message(data)
    if internal_message:
        return internal_message
    result_status = str(meta.get("result_status") or "").strip().lower()
    if result_status in {"no_data", "empty", "not_found"}:
        return "해당 조회조건의 자료가 없습니다."
    if result_status in {"candidate_required", "selection_required", "ambiguous"}:
        return "조회 후보가 여러 개입니다. 조회 조건을 더 구체적으로 입력해 주세요."
    if result_status in {"input_required", "confirmation_required"}:
        return "조회에 필요한 조건을 확인해 주세요."
    if result_status == "error":
        return "조회 처리 중 오류가 발생했습니다. 잠시 후 다시 시도해 주세요."
    return "조회 결과가 저장되었습니다."


def _is_internal_master_summary(meta: Dict[str, Any]) -> bool:
    """
    화면 기본 영역에는 숨기되 LLM 분석 컨텍스트에는 보존할 마스터 자동 집계 summary 판별.

    action 이름 문자열은 깨지거나 지역화될 수 있으므로 보조 신호로만 보고,
    payload가 이미 가진 구조화 meta를 우선한다.
    """
    if not isinstance(meta, dict) or not meta:
        return False

    llm_kind = str(meta.get("llm_summary_kind") or "").strip().lower()
    analysis_type = str(meta.get("analysis_type") or "").strip().lower()
    has_llm_summary = bool(str(meta.get("llm_summary_md") or "").strip())
    has_master_payload = any(
        str(k).endswith("_master_summary") and bool(v)
        for k, v in meta.items()
    )

    if llm_kind.endswith("_master_summary"):
        return True
    if analysis_type.endswith("_master") and (has_llm_summary or has_master_payload):
        return True
    if bool(meta.get("master_nlq")) and (has_llm_summary or has_master_payload):
        return True
    return False


def _render_chat_item(item: Dict[str, Any], *, target=None) -> None:
    """채팅 아이템을 렌더링한다. target이 있으면 해당 컨테이너 안에 렌더."""
    _tgt = target if target is not None else globals().get("_CHAT_RENDER_TARGET", None)

    force_target = target is not None
    try:
        if force_target:
            st.session_state["__chat_render_force_target"] = True

        if _tgt is not None:
            with _tgt:
                _render_chat_item_body(item)
        else:
            _render_chat_item_body(item)
    finally:
        if force_target:
            st.session_state["__chat_render_force_target"] = False


def _render_structured_presentation_poc(item: Dict[str, Any]) -> None:
    """Render the session-only PoC overlay without reading or changing history data."""
    message_id = str(item.get("id") or "").strip()
    overlays = st.session_state.get("__structured_presentation_poc_overlays") or {}
    overlay = overlays.get(message_id) if isinstance(overlays, dict) else None
    if not isinstance(overlay, dict) or overlay.get("status") != "ready":
        return
    presentation = overlay.get("presentation")
    if not isinstance(presentation, dict):
        return
    summary = str(presentation.get("summary") or "").strip()
    key_points = presentation.get("key_points") or []
    notices = presentation.get("notices") or []
    if not summary:
        return
    with st.expander("AI 정리 (PoC)", expanded=False):
        st.markdown(summary)
        for point in key_points:
            st.markdown(f"- {point}")
        for notice in notices:
            st.caption(str(notice))

# SIMS 표 렌더링 캐시 관리: _get_sims_table_render_cache / _get_sims_table_render_cache_key / _clear_other_sims_table_render_cache
# 목적: rerun 때마다 표 렌더링 준비/스타일링을 다시 수행하지 않도록, table_key 기준으로 최신 표 1개만 캐시한다.
def _get_sims_table_render_cache() -> Dict[str, Any]:
    """
    SIMS 표 렌더링 캐시.

    목적:
    - rerun 때마다 _prepare_io_display_df / _build_io_display_styler /
      _apply_chat_analysis_grade_style 를 다시 수행하지 않도록 한다.
    - table_key 기준으로 최신 표 1개만 캐시한다.
    """
    ss = st.session_state
    cache = ss.setdefault("__sims_table_render_cache", {})
    if not isinstance(cache, dict):
        cache = {}
        ss["__sims_table_render_cache"] = cache
    return cache

# SIMS 표 렌더링 캐시 키 생성: table_key + action_name + mode + df shape
# table_key는 meta.table_key 우선, 없으면 item.id, seq 등으로 대체. action_name은 item.action/meta.action/title에서 추출.
# mode는 product_flow/product_inventory/monthly_stock/sales_trend 등 주요 액션 구분. df shape는 행/열 수로 간단히 표현.
def _get_sims_table_render_cache_key(
    item: Dict[str, Any],
    meta: Dict[str, Any],
    action_name: str,
    mode: str,
    df: pd.DataFrame,
) -> str:
    table_key = str(meta.get("table_key") or item.get("id") or "")
    shape_key = f"{len(df)}x{len(df.columns)}"
    return f"{table_key}:{action_name}:{mode}:{shape_key}"

# SIMS 표 렌더링 캐시 관리: 최신 table_key 외의 캐시 제거. 이전 표를 최신 1개만 남기는 정책과 맞춘다.
# table_key가 없으면 제거하지 않는다(안전장치). 예외 발생해도 제거 실패 로그만 남기고 무시한다.
def _clear_other_sims_table_render_cache(current_table_key: str) -> None:
    """
    최신 table_key 외의 렌더 캐시 제거.
    이전 표를 최신 1개만 남기는 정책과 맞춘다.
    """
    if not current_table_key:
        return

    try:
        cache = _get_sims_table_render_cache()
        remove_keys = [
            k for k in cache.keys()
            if not str(k).startswith(f"{current_table_key}:")
        ]
        for k in remove_keys:
            cache.pop(k, None)
    except Exception:
        log.exception("[chat] clear old sims render cache failed")


def _lookup_sims_table_payload_for_render(
    item: Dict[str, Any],
    meta: Dict[str, Any],
) -> tuple[Any, str]:
    """
    저장된 SIMS 표 메시지를 다시 렌더할 때 DataFrame payload를 찾는다.

    순서:
    1. 메시지 자체 data/df/df_display
    2. session_state 표시/다운로드 cache
    3. 현재표 followup source key
    4. records/columns fallback
    """
    data = item.get("data")
    if isinstance(data, pd.DataFrame):
        item_full = item.get("df")
        if isinstance(item_full, pd.DataFrame):
            data = _restore_display_fields_from_full_df(
                data,
                item_full,
                action=(meta or {}).get("action") or item.get("action") or item.get("title") or "",
                stage="history.lookup.data",
            )
        return data, "item.data"

    for key_name in ("df_display", "df"):
        cand = item.get(key_name)
        if isinstance(cand, pd.DataFrame):
            item_full = item.get("df")
            if key_name == "df_display" and isinstance(item_full, pd.DataFrame):
                cand = _restore_display_fields_from_full_df(
                    cand,
                    item_full,
                    action=(meta or {}).get("action") or item.get("action") or item.get("title") or "",
                    stage="history.lookup.item",
                )
            return cand, f"item.{key_name}"

    table_key = str((meta or {}).get("table_key") or item.get("table_key") or "").strip()
    download_key = str((meta or {}).get("download_table_key") or "").strip()
    source_key = str(
        (meta or {}).get("source_table_key")
        or (meta or {}).get("source_key")
        or ""
    ).strip()

    ss = st.session_state
    search_keys: list[tuple[str, str]] = []
    for label, key in (
        ("table_key", table_key),
        ("download_table_key", download_key),
        ("source_key", source_key),
    ):
        if key and (label, key) not in search_keys:
            search_keys.append((label, key))

    stores = (
        ("sims_tables", ss.get("sims_tables")),
        ("sims_export_tables", ss.get("sims_export_tables")),
        ("__sims_export_tables_by_key", ss.get("__sims_export_tables_by_key")),
    )

    for key_label, key in search_keys:
        for store_name, store in stores:
            try:
                if isinstance(store, dict):
                    cand = store.get(key)
                    if isinstance(cand, pd.DataFrame):
                        if store_name == "sims_tables":
                            for export_store_name in ("sims_export_tables", "__sims_export_tables_by_key"):
                                export_store = ss.get(export_store_name)
                                if isinstance(export_store, dict) and isinstance(export_store.get(key), pd.DataFrame):
                                    cand = _restore_display_fields_from_full_df(
                                        cand,
                                        export_store.get(key),
                                        action=(meta or {}).get("action") or item.get("action") or item.get("title") or "",
                                        stage=f"history.lookup.{store_name}",
                                    )
                                    break
                        return cand, f"{store_name}.{key_label}"
            except Exception:
                continue

    try:
        recs = item.get("records")
        cols = item.get("columns")
        if recs is not None and cols is not None:
            return pd.DataFrame(recs, columns=cols, dtype=object if (meta or {}).get("exact_columns") else None), "item.records"
    except Exception:
        pass

    try:
        recs = (meta or {}).get("records") or (meta or {}).get("df")
        cols = (meta or {}).get("columns")
        if recs is not None and cols is not None:
            return pd.DataFrame(recs, columns=cols, dtype=object if (meta or {}).get("exact_columns") else None), "meta.records"
    except Exception:
        pass

    return None, ""


def _sims_table_meta_row_count(meta: Dict[str, Any], data: Any = None) -> tuple[int, int, int]:
    full_rows = _safe_int_for_download(
        meta.get("download_row_count")
        or meta.get("row_count_total_for_followup")
        or meta.get("row_count_total")
        or meta.get("row_count_loaded")
        or meta.get("row_count")
        or meta.get("rows")
        or (len(data) if isinstance(data, pd.DataFrame) else 0),
        0,
    )
    display_rows = _safe_int_for_download(
        meta.get("display_row_count")
        or meta.get("display_rows")
        or (len(data) if isinstance(data, pd.DataFrame) else full_rows)
        or 0,
        0,
    )
    expected_rows = _safe_int_for_download(
        meta.get("expected_rows")
        or meta.get("db_total_count")
        or meta.get("total_count")
        or full_rows,
        0,
    )
    return full_rows, display_rows, expected_rows


def _sims_compact_text(value: Any, *, limit: int = 180) -> str:
    text = re.sub(r"\s+", " ", str(value or "").strip())
    if len(text) > limit:
        return text[: max(0, limit - 1)].rstrip() + "…"
    return text


def _sims_detail_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip())


def _sims_detail_add(lines: list[str], label: str, value: Any) -> None:
    text = _sims_detail_text(value)
    if text:
        lines.append(f"- {label}: {text}")


def _sims_query_summary_for_header(item: Dict[str, Any], meta: Dict[str, Any]) -> tuple[str, str]:
    full_cond = ""
    try:
        meta_summary = str(meta.get("query_summary") or "").strip()
        if meta_summary:
            full_cond = meta_summary
        else:
            full_cond = _build_query_condition_text(item)
            if full_cond.startswith("조회조건:"):
                full_cond = full_cond.split(":", 1)[1].strip()
    except Exception:
        full_cond = ""

    return _sims_compact_text(full_cond, limit=160), full_cond


def _summary_condition_text_for_cleanup(
    item: Dict[str, Any],
    meta: Dict[str, Any],
    *,
    is_sims_table_or_text: bool,
    caption_cond_text: str = "",
) -> str:
    if is_sims_table_or_text:
        try:
            query_summary, full_condition = _sims_query_summary_for_header(item, meta)
            return str(full_condition or query_summary or "").strip()
        except Exception:
            return ""
    return str(caption_cond_text or "").strip()


def _sims_bounded_source_limit_hit(meta: Dict[str, Any], loaded_rows: int) -> bool:
    try:
        limit_rows = int(meta.get("full_source_limit_rows") or 0)
    except (TypeError, ValueError):
        limit_rows = 0
    truncated = meta.get("full_source_truncated")
    return bool(
        meta.get("full_source_limit_hit") is True
        and limit_rows > 0
        and int(loaded_rows or 0) >= limit_rows
        and truncated not in (False, None, "", "false", "False")
    )


def _sims_non_query_notice(meta: Dict[str, Any]) -> bool:
    status = str(meta.get("result_status") or "").strip().lower()
    return bool(meta.get("service_call_skipped")) or status in {
        "input_required", "candidate_required", "routing_error", "query_error", "unsupported",
    }


def _build_sims_result_header_view(
    item: Dict[str, Any],
    meta: Dict[str, Any],
    data: Any = None,
    *,
    title: str = "",
    expired: bool = False,
) -> Dict[str, Any]:
    """
    SIMS 결과 상단 표시용 텍스트만 만든다.
    DataFrame을 자르거나 복사하지 않고, 이미 계산된 meta/행수만 읽는다.
    """
    safe_meta = meta if isinstance(meta, dict) else {}
    action_name = str(
        item.get("action")
        or safe_meta.get("action")
        or title
        or item.get("title")
        or "SSAI 결과"
    ).strip() or "SSAI 결과"
    full_rows, display_rows, expected_rows = _sims_table_meta_row_count(safe_meta, data)
    download_rows = _safe_int_for_download(safe_meta.get("download_row_count") or full_rows, full_rows)
    query_summary, full_condition = _sims_query_summary_for_header(item, safe_meta)
    non_query_notice = _sims_non_query_notice(safe_meta)

    status_suffix = " · 표시 데이터 만료" if expired else ""
    bounded_limit_hit = _sims_bounded_source_limit_hit(safe_meta, full_rows)
    if non_query_notice:
        line1 = "조회 조건 확인 필요"
    elif str(safe_meta.get("entity_resolution_status") or "") == "resolution_unavailable":
        line1 = "조회 조건 확인 필요"
    elif bounded_limit_hit:
        line1 = f"결과: {full_rows:,}건 조회 · 안전 한도 도달 · 전체 건수 미확인"
        if display_rows and display_rows < full_rows:
            line1 += f" · 표 데이터 {display_rows:,}건"
    elif expected_rows and full_rows and expected_rows > full_rows:
        line1 = f"결과: 조건 전체 {expected_rows:,}건 · 조회 {full_rows:,}건"
        if display_rows and display_rows < full_rows:
            line1 += f" · 표 데이터 {display_rows:,}건"
    elif full_rows and display_rows and full_rows > display_rows:
        line1 = f"결과: 전체 {full_rows:,}건 · 표 데이터 {display_rows:,}건"
    elif full_rows:
        line1 = f"결과: {full_rows:,}건"
    elif display_rows:
        line1 = f"결과: {display_rows:,}건"
    else:
        line1 = "결과 정보가 저장되어 있습니다."
    line1 += status_suffix

    followup_available = (
        not expired
        and not non_query_notice
        and not bool(safe_meta.get("current_table_followup"))
        and bool(str(safe_meta.get("table_key") or item.get("table_key") or "").strip())
    )
    line2_parts = []
    if query_summary:
        line2_parts.append(f"조회조건: {query_summary}")
    elif expired:
        line2_parts.append("저장된 조회정보만 표시합니다.")
    if followup_available:
        if safe_meta.get("query_scope"):
            roles = safe_meta.get("analysis_roles") or {}
            line2_parts.append("현재표 건수·금액·기간별 집계 가능" if roles.get("dimensions") else "현재표 전체 건수 확인 가능")
        else:
            line2_parts.append("현재표 후속질문 가능")
    response_timing = _sims_response_timing_text(safe_meta)
    if response_timing:
        if safe_meta.get("panel_request_timing"):
            line2_parts.append(f"소요시간 {_format_sims_elapsed_ms(safe_meta.get('elapsed_ms'))}")
        else:
            line2_parts.append(response_timing)
    line2 = " · ".join(line2_parts)
    compact_lines = []
    order_cards = []
    order_condition_cards = []
    if safe_meta.get("order_calculation_editable") or safe_meta.get("hospital_order_calculation"):
        hospital = bool(safe_meta.get("hospital_order_calculation"))
        line1 = ""
        line2 = ""
        elapsed = safe_meta.get("elapsed_ms")
        time_label = '재계산 시간' if safe_meta.get('order_source_reused') else '처리시간'
        metrics = safe_meta.get("order_header_metrics") or {}
        mode = metrics.get("query_mode")
        order_condition_cards = [
            ("발주일", metrics.get("order_date"), "", None),
            ("조회구분", mode, "", None),
            ("안전재고", metrics.get("safety_days"), "일", None),
            ("적정재고", metrics.get("target_days"), "일", None),
            ("결제일", "현금/당일결제" if metrics.get("closing_day") == 0 else metrics.get("closing_day"), "" if metrics.get("closing_day") == 0 else "일", None),
        ]
        if hospital:
            order_condition_cards.insert(1, ("유효 발주일", metrics.get("effective_business_date"), "", None))
        count_label = "발주대상" if mode == "발주해당자료만" else "확인 필요" if mode == "확인 필요" else "조회대상"
        if hospital:
            display = safe_meta.get("order_display_conditions") or {}
            order_cards = [
                ("조회 부모" if 'positive_parent_count' in safe_meta else count_label,
                 safe_meta.get("parent_product_count"), "건", None),
                ("재고위치", display.get("stock_location"), "", None),
                ("단가적용처", display.get("cost_application"), "", None),
                ("재고적용처", display.get("stock_application"), "", None),
                (time_label, float(elapsed) / 1000 if isinstance(elapsed, (int, float)) else None, "초", 1),
            ]
            compact_lines = [""]
        else:
            order_cards = [
                (count_label, full_rows, "건", None),
                ("재고위치", (safe_meta.get('order_display_conditions') or {}).get('stock_location'), "", None),
                ("화면", display_rows, "건", None),
                ("적용 필요", metrics.get("needed_days"), "영업일", None),
                ("입고예정", f"최근 {metrics['inbound_business_days']}" if metrics.get("inbound_business_days") else None, "영업일", None),
                (time_label, float(elapsed) / 1000 if isinstance(elapsed, (int, float)) else None, "초", 1),
            ]
            compact_lines = [
                "",
                "안내 | 수량은 추천이며 ERP에 등록되지 않습니다.",
            ]
            spike_count = int((safe_meta.get("order_filter_diagnostics") or {}).get("non_order_spike_confirmation_rows") or 0)
            if mode == "발주해당자료만" and spike_count:
                compact_lines.append(
                    f"발주대상 외 당월 출고 급증 확인 {spike_count:,}건은 제외됐습니다. 조회구분 '확인 필요'에서 확인하세요."
                )
        if safe_meta.get('order_source_reused'):
            compact_lines.append('기존 발주 원천자료를 재사용했습니다.')
        if (hospital and 'positive_parent_count' in safe_meta) or (not hospital and 'actual_quantity_total' in safe_meta):
            from app.ui.order_calculation_presentation import quantity_text
            order_cards = [card for card in order_cards if card[0] != '재고위치']
            where = (safe_meta.get('order_display_conditions') or {}).get('stock_location_details')
            if where:
                compact_lines.append('재고위치: ' + where)
            if hospital:
                compact_lines.append(
                    f"발주해당 부모 {safe_meta['positive_parent_count']:,}개 · 양수 배분 "
                    f"{safe_meta['positive_allocation_count']:,}행 · 사용자확인 {safe_meta['parent_review_count']:,}개"
                    f" · 실제 발주수량 {quantity_text(safe_meta['allocation_quantity'])}")
            else:
                counts = safe_meta.get('order_filter_diagnostics') or {}
                compact_lines.append(
                    f"추천 양수 {counts.get('positive_count', 0):,}건 중 확인 필요 "
                    f"{counts.get('positive_review_count', 0):,}건 (단위 미확정 {counts.get('positive_unit_missing', 0):,}, "
                    f"금액 미확정 {counts.get('positive_amount_missing', 0):,}) · 추천 없는 사용자확인 "
                    f"{counts.get('review_reference_count', 0):,}건 · 실제 발주수량 {quantity_text(safe_meta['actual_quantity_total'])}")
        changes = safe_meta.get('vendor_change_counts')
        if changes:
            compact_lines.append('실제 적용 완료: ' + safe_meta['actual_vendor_basis'] + ' · 제품 기준 변경: ' +
                                 ' / '.join(f'{label} {count:,}개' for label, count in changes.items()))

    comparison = safe_meta.get("comparison_metrics")
    if comparison and not expired:
        order_cards = [(label, comparison[key], "개" if key == "products" else "행", None)
                       for label, key in (("전체 제품", "products"), ("비교 행", "rows"),
                                          ("양쪽 존재", "both"), ("발주만", "orders_only"),
                                          ("입고만", "receipts_only"), ("DC율 차이", "changed"))]
        compact_lines = ["", f"입고 DC율 상승 {comparison['higher']:,}행 · 하락 {comparison['lower']:,}행 · "
                         f"차이 없음 {comparison['same']:,}행 · "
                         f"비교 불가 {comparison['rows'] - comparison['changed'] - comparison['same']:,}행"]
        order_cards.extend((key, comparison[key], "원" if key.endswith("금액") else "개", None)
                           for key in ("발주수량", "입고수량", "발주금액", "입고금액"))
    result_time_text = _sims_result_datetime_text(item, safe_meta)
    nlq_query = str(
        safe_meta.get("nlq_query")
        or safe_meta.get("question")
        or safe_meta.get("user_query")
        or ""
    ).strip()
    table_key = str(safe_meta.get("table_key") or item.get("table_key") or "").strip()
    source_key = str(safe_meta.get("source_table_key") or safe_meta.get("source_key") or "").strip()
    source_action = str(safe_meta.get("source_action") or safe_meta.get("source_table_action") or "").strip()
    source = str(safe_meta.get("source") or "").strip()

    details: list[str] = []
    _sims_detail_add(details, "조회명", action_name)
    _sims_detail_add(details, "조회시각", result_time_text)
    _sims_detail_add(details, "응답완료", response_timing)
    _sims_detail_add(details, "전체 조회조건", full_condition)
    if safe_meta.get("hospital_order_calculation") or safe_meta.get("order_calculation_editable"):
        _sims_detail_add(details, "적용 재고위치코드", (safe_meta.get("order_display_conditions") or {}).get("stock_location_codes"))
        _sims_detail_add(details, "적용 재고위치", (safe_meta.get("order_display_conditions") or {}).get("stock_location_details"))
        _sims_detail_add(details, "재고위치 조건 출처", (safe_meta.get('order_display_conditions') or {}).get('stock_location_source'))
        _sims_detail_add(details, "배분 재고적용처", (safe_meta.get("order_display_conditions") or {}).get("stock_application_details") or "전체")
    if safe_meta.get("order_calculation_editable") or safe_meta.get("decimal_columns"):
        _sims_detail_add(details, "계산기준", safe_meta.get("calculation_basis"))
    _sims_detail_add(details, "NLQ 원문", nlq_query)
    if expected_rows and expected_rows != full_rows:
        _sims_detail_add(details, "조건 전체 행수", f"{expected_rows:,}건")
    if full_rows:
        _sims_detail_add(
            details,
            "조회된 결과 행수" if bounded_limit_hit else "전체 결과 행수",
            f"{full_rows:,}건",
        )
    if display_rows:
        _sims_detail_add(details, "표시 행수", f"{display_rows:,}건")
    if download_rows:
        _sims_detail_add(details, "다운로드 행수", f"{download_rows:,}건")
    followup_label = "가능"
    if safe_meta.get("query_scope"):
        followup_label = ("건수·금액·기간·거래처·업무구분" if (safe_meta.get("analysis_roles") or {}).get("dimensions") else "전체 건수")
    _sims_detail_add(details, "현재표 후속질문", followup_label if followup_available else "")
    _sims_detail_add(details, "action", action_name)
    _sims_detail_add(details, "source", source)
    _sims_detail_add(details, "source_action", source_action)
    _sims_detail_add(details, "table_key", table_key)
    _sims_detail_add(details, "source_key", source_key)
    if expired:
        _sims_detail_add(details, "상태", "표시 데이터 만료 또는 현재 세션 payload 없음")

    return {
        "title": action_name,
        "line1": line1,
        "line2": line2,
        "compact_lines": compact_lines,
        "order_cards": order_cards,
        "order_condition_cards": order_condition_cards,
        "details": details,
        "full_rows": full_rows,
        "display_rows": display_rows,
        "download_rows": download_rows,
        "followup_available": followup_available,
        "hospital_order_calculation": bool(safe_meta.get("hospital_order_calculation")),
        "expired": expired,
    }


def _render_sims_result_header_view(view: Dict[str, Any]) -> None:
    if (view or {}).get("compact_lines"):
        lines = view["compact_lines"]
        if view.get("order_condition_cards"):
            with st.container(horizontal=True, gap="small"):
                for label, value, unit, decimals in view["order_condition_cards"]:
                    with st.container(width=190, border=False):
                        _chat_metric_card(label, value, unit, decimals=decimals)
        if lines[0]:
            st.caption(lines[0])
        if view.get("order_cards"):
            with st.container(horizontal=True, gap="small"):
                for label, value, unit, decimals in view["order_cards"]:
                    with st.container(width=235 if unit == "원" else 190, border=False):
                        _chat_metric_card(label, value, unit, decimals=decimals,
                                          text_only=bool(view.get("order_condition_cards") and
                                                         label in {"재고위치", "단가적용처", "재고적용처"}))
        for line in lines[1:]:
            st.caption(line)
    line1 = str((view or {}).get("line1") or "").strip()
    line2 = str((view or {}).get("line2") or "").strip()
    if line1:
        st.caption(line1)
    if line2:
        st.caption(line2)
    details = [str(x).strip() for x in ((view or {}).get("details") or []) if str(x).strip()]
    if details and (not view.get('order_condition_cards') or view.get('expired')):
        with st.expander("상세 조회정보", expanded=False):
            st.markdown("\n".join(details))


def _sims_render_dedupe_key(item: Dict[str, Any], meta: Dict[str, Any], data: Any = None) -> str:
    """한 rerun 화면 안에서 같은 SIMS 결과 카드가 두 번 그려지는 것을 막기 위한 key."""
    if not isinstance(item, dict):
        return ""

    item_type = str(item.get("type") or "").strip().lower()
    if item_type == "dashboard_lite":
        room_id = str(meta.get("room_id") or "").strip()
        event_id = str(meta.get("dashboard_event_id") or item.get("id") or "").strip()
        if room_id and event_id:
            return f"dashboard:{room_id}:{event_id}"
        return ""

    is_sims_like = (
        item_type in {"table", "text", "object"}
        and (
            bool(meta.get("kind") == "table")
            or bool(meta.get("source") == "SIMS")
            or bool(meta.get("analytics"))
            or bool(meta.get("current_table_followup"))
            or bool(item.get("action"))
            or bool(item.get("title"))
        )
    )
    if not is_sims_like:
        return ""

    msg_id = str(item.get("id") or meta.get("id") or "").strip()
    table_key = str(meta.get("table_key") or item.get("table_key") or "").strip()
    if msg_id:
        return f"id:{msg_id}"
    if table_key:
        return f"table:{table_key}"

    action = str(item.get("action") or meta.get("action") or item.get("title") or "").strip()
    full_rows, display_rows, expected_rows = _sims_table_meta_row_count(meta, data)
    created_at = str(
        meta.get("created_at")
        or item.get("time")
        or meta.get("time")
        or meta.get("ts")
        or meta.get("timestamp")
        or ""
    ).strip()
    sig = str(meta.get("sig") or item.get("sig") or "").strip()
    return f"sig:{sig}:{action}:{full_rows}:{display_rows}:{expected_rows}:{created_at}"


def _should_render_sims_message_once(item: Dict[str, Any], meta: Dict[str, Any], data: Any = None) -> bool:
    key = _sims_render_dedupe_key(item, meta, data)
    if not key:
        return True

    table_key = str(meta.get("table_key") or item.get("table_key") or "").strip()
    action = str(item.get("action") or meta.get("action") or item.get("title") or "").strip()
    full_rows, display_rows, expected_rows = _sims_table_meta_row_count(meta, data)
    created_at = str(
        meta.get("created_at")
        or item.get("time")
        or meta.get("time")
        or meta.get("ts")
        or meta.get("timestamp")
        or ""
    ).strip()
    sig = str(meta.get("sig") or item.get("sig") or "").strip()

    candidate_keys = [key]
    if table_key:
        candidate_keys.append(f"table:{table_key}")
    if action:
        candidate_keys.append(f"shape:{sig}:{action}:{full_rows}:{display_rows}:{expected_rows}:{created_at}")

    ss = st.session_state
    rendered = ss.setdefault("__chat_rendered_sims_keys_this_run", set())
    if not isinstance(rendered, set):
        rendered = set(rendered or [])
        ss["__chat_rendered_sims_keys_this_run"] = rendered

    matched_key = next((k for k in candidate_keys if k in rendered), "")
    if matched_key:
        try:
            log.debug(
                "[chat.render.dedupe] skip duplicate sims message key=%s action=%s table_key=%s",
                matched_key,
                action,
                table_key,
            )
        except Exception:
            pass
        return False

    for k in candidate_keys:
        if k:
            rendered.add(k)
    try:
        log.debug(
            "[chat.render.dedupe] render sims message key=%s action=%s table_key=%s",
            key,
            action,
            table_key,
        )
    except Exception:
        pass
    return True


def _render_expired_sims_table_fallback(item: Dict[str, Any], meta: Dict[str, Any]) -> None:
    """DataFrame payload가 사라진 과거 SIMS 표를 요약 카드로 렌더한다."""
    action_name = str(
        item.get("action")
        or meta.get("action")
        or item.get("title")
        or item.get("content")
        or "SSAI 결과"
    ).strip() or "SSAI 결과"
    cond_text = _build_query_condition_text(item)
    if not cond_text:
        query_summary = str(meta.get("query_summary") or "").strip()
        if query_summary:
            cond_text = f"조회조건: {query_summary}"

    st.markdown(f"---\n##### {action_name}")
    _render_sims_result_header_view(
        _build_sims_result_header_view(item, meta, title=action_name, expired=True)
    )

    st.info(
        "표 데이터는 현재 세션에서 만료되어 다시 펼칠 수 없습니다.\n\n"
        "단, 당시 조회 요약은 아래에 남아 있습니다.\n"
        "필요하면 같은 조회를 다시 실행해 주세요."
    )

    summary_md = meta.get("summary_md") or meta.get("summary") or ""
    if isinstance(summary_md, str) and summary_md.strip():
        _render_chat_summary_expander_v2(summary_md, cond_text)

    try:
        log.info(
            "[chat.table.render] payload expired fallback table_key=%s action=%s has_meta=%s",
            str(meta.get("table_key") or item.get("table_key") or "").strip(),
            action_name,
            bool(meta),
        )
        log.info(
            "[chat.table.render] expired table did not clear current source table_key=%s",
            str(meta.get("table_key") or item.get("table_key") or "").strip(),
        )
    except Exception:
        pass


# 채팅 아이템 본문 렌더링. anchor/busy 체크 후 렌더링.
# anchor가 있으면 그 안에 렌더링하고, busy 플래그로 중복 렌더링 방지.
def _is_active_order_card(item, meta):
    table_key = meta.get("table_key") or item.get("table_key")
    return (str(item.get("type") or "").lower() == "table"
            and bool(meta.get("order_calculation_editable") or meta.get("hospital_order_calculation"))
            and not meta.get("hospital_parent_only")
            and bool(table_key) and table_key == st.session_state.get("__sims_current_table_source_key"))


@st.fragment
def _render_active_order_card(item):
    if _is_active_order_card(item, item.get("meta") or {}):
        _render_chat_item_body(item, order_fragment=True)


def _render_chat_item_body(item: Dict[str, Any], *, order_fragment=False) -> None:
    # 명시적 target 렌더 중이면 anchor가 가로채지 않게 한다.
    try:
        force_target = bool(st.session_state.get("__chat_render_force_target", False))
    except Exception:
        force_target = False

    anchor = None if force_target or order_fragment else _get_chat_render_anchor()

    try:
        busy = bool(st.session_state.get("__chat_render_anchor_busy", False))
    except Exception:
        busy = False

    if anchor is not None and not busy:
        try:
            st.session_state["__chat_render_anchor_busy"] = True
            with anchor:
                _render_chat_item(item)
        finally:
            try:
                st.session_state["__chat_render_anchor_busy"] = False
            except Exception:
                pass
        return

    """
    표준 payload를 화면에 표시.
    SIMS 결과/테이블 1건 렌더
    """

    t = str(item.get("type") or "").strip().lower()
    title = item.get("title") or ""
    meta = item.get("meta") or {}
    data = item.get("data")

    if not order_fragment and _is_active_order_card(item, meta):
        # Claim this card once during the app run; widget reruns update that
        # same card (including totals and downloads) without replaying history.
        if _should_render_sims_message_once(item, meta, data):
            _render_active_order_card(item)
        return

    from app.services.erp_table_query_service import allow_result
    if not allow_result(item.get("action") or meta.get("action") or title, meta):
        if (item.get("action") or meta.get("action") or title) in {"발주 계산", "병원발주계산"}:
            from app.ui.order_excel_export import revoke_prepared_orders
            revoke_prepared_orders(st.session_state)
        st.caption("금융 조회 권한 또는 조회 당시 회사·세션이 다릅니다. 다시 조회해 주세요.")
        return

    if t == "dashboard_lite":
        cache = meta.get("dashboard_cache") if isinstance(meta, dict) else None
        if not isinstance(cache, dict):
            return
        from app.sims.views.dashboard_lite import dashboard_lite_chat_render_decision

        if not _should_render_sims_message_once(item, meta, data):
            return
        decision = dashboard_lite_chat_render_decision(cache, meta)
        render_mode = str(decision.get("render_mode") or "chat")
        render_cache = decision.get("render_cache")
        if not isinstance(render_cache, dict):
            render_cache = cache
        role = (item.get("role") or "assistant").lower()
        if role not in ("assistant", "user"):
            role = "assistant"
        with st.chat_message(role):
            from app.sims.views.dashboard_lite import render_dashboard_lite_chat_item, _dashboard_analysis_button

            event = meta.get("dashboard_event_id")
            if not event or event != item.get("id") or event != render_cache.get("dashboard_event_id"):
                # Legacy fingerprint matches may render but cannot authorize analysis.
                render_cache = {k: v for k, v in render_cache.items() if k != "_analysis_binding"}
            if render_dashboard_lite_chat_item(render_cache, render_mode=render_mode):
                _dashboard_analysis_button(render_cache, render_mode, "")
        return

    if not order_fragment and not _should_render_sims_message_once(item, meta, data):
        return

    # 저장된 히스토리(DF 제거)에서도 표를 다시 그릴 수 있게 records/columns 지원

    if t == "table" and not isinstance(data, pd.DataFrame):
        data, _payload_source = _lookup_sims_table_payload_for_render(item, meta)
        if isinstance(data, pd.DataFrame):
            try:
                log.info(
                    "[chat.table.render] payload found table_key=%s action=%s rows=%s",
                    str(meta.get("table_key") or item.get("table_key") or ""),
                    str(item.get("action") or meta.get("action") or title or ""),
                    len(data),
                )
            except Exception:
                pass
        else:
            with st.chat_message((item.get("role") or "assistant").lower() if (item.get("role") or "assistant").lower() in ("assistant", "user") else "assistant"):
                _render_expired_sims_table_fallback(item, meta)
            return

    role = (item.get("role") or "assistant").lower()
    if role not in ("assistant", "user"):
        role = "assistant"

    # 동일 라벨(다운로드 버튼 등) 충돌 방지용 uid
    # ✅ 충돌 방지 강화:
    # - 같은 액션/같은 행수/같은 ts 조합이 같은 rerun에 2번 렌더되면 key 충돌이 나기 쉬움
    # - item.id / item.seq / meta.table_key 등 "고유값"을 uid에 포함시킨다.
    _uid_src = "|".join([
        str(item.get("id") or ""),
        str(item.get("seq") or ""),
        str(meta.get("table_key") or ""),
        str(meta.get("ts") or meta.get("timestamp") or ""),
        str(meta.get("action") or title)[:80],
        str(len(data) if isinstance(data, pd.DataFrame) else 0),
    ])
    uid = hashlib.md5(_uid_src.encode("utf-8", "ignore")).hexdigest()[:12]
    # ✅ 같은 uid 충돌 방지용 suffix(아이템 고유값)
    # item id/seq가 있으면 반드시 포함해서 다운로드 버튼 key가 중복되지 않게 한다.
    _uniq = f"{item.get('id','')}_{item.get('seq','')}"
    if _uniq == "_":
        _uniq = str(meta.get("ts") or meta.get("timestamp") or "")
    uid2 = f"{uid}_{_uniq}"

    # ✅ 채팅 흐름 안으로 렌더(상단으로 튀는 체감 완화)
    with st.chat_message(role):
        # SIMS 결과/현재표 후속표가 일반 LLM 분석 답변과 섞여 보이지 않도록
        # 각 SIMS 아이템 시작부에 구분 헤더를 명확히 표시한다.
        action_name_for_header = str(item.get("action") or meta.get("action") or title or "").strip()
        is_sims_table_or_text = t in {"table", "text", "object"}

        if is_sims_table_or_text:

            header_title = action_name_for_header or str(title or "결과").strip() or "결과"
            is_current_followup = bool(meta.get("current_table_followup"))
            st.markdown(f"---\n##### {header_title}")
            if meta.get("product_selection_note") and header_title in {"발주 계산", "병원발주계산"}:
                st.caption(str(meta["product_selection_note"]))

            try:
                db_total_rows = _safe_int_for_download(
                    meta.get("db_total_count")
                    or meta.get("total_count")
                    or meta.get("matched_row_count")
                    or meta.get("matched_total_count")
                    or 0,
                    0,
                )

                header_loaded_rows = _safe_int_for_download(
                    meta.get("download_row_count")
                    or meta.get("row_count_loaded")
                    or meta.get("row_count_total")
                    or meta.get("row_count")
                    or (len(data) if isinstance(data, pd.DataFrame) else 0)
                    or 0,
                    0,
                )

                header_display_rows = _safe_int_for_download(
                    meta.get("display_row_count")
                    or (len(data) if isinstance(data, pd.DataFrame) else header_loaded_rows)
                    or 0,
                    0,
                )

                if is_current_followup:
                    _render_current_followup_compact_header(
                        meta,
                        loaded_rows=header_loaded_rows,
                        display_rows=header_display_rows,
                    )
                else:
                    header_meta = dict(meta)
                    if db_total_rows:
                        header_meta.setdefault("expected_rows", db_total_rows)
                    header_meta.setdefault("download_row_count", header_loaded_rows)
                    header_meta.setdefault("display_row_count", header_display_rows)
                    _render_sims_result_header_view(
                        _build_sims_result_header_view(
                            item,
                            header_meta,
                            data,
                            title=header_title,
                        )
                    )
            except Exception:
                pass

        elif title:
            st.markdown(f"**{title}**")


        # 현재표 후속계산 text 결과는 표 렌더러/다운로드/meta expander를 타지 않고
        # 일반 assistant 답변처럼 표시한다.
        if bool(meta.get("render_as_text")):
            cond_text = _build_query_condition_text(item)

            try:
                meta_query_summary = str(meta.get("query_summary") or "").strip()
                if meta_query_summary:
                    cond_text = f"조회조건: {meta_query_summary}"
            except Exception:
                pass

            if cond_text:
                st.caption(cond_text)

            try:
                action_name_for_count = str(item.get("action") or meta.get("action") or title or "").strip()
                if "검증" in action_name_for_count:
                    row_count = int(
                        meta.get("row_count_total")
                        or meta.get("download_row_count")
                        or meta.get("row_count")
                        or (len(data) if isinstance(data, pd.DataFrame) else 0)
                        or 0
                    )
                    display_count = int(
                        meta.get("display_row_count")
                        or (len(data) if isinstance(data, pd.DataFrame) else row_count)
                        or 0
                    )

                    if row_count > 0:
                        if row_count > display_count:
                            st.caption(f"조회결과: 전체 {row_count:,}건 중 화면 {display_count:,}건 표시")
                        else:
                            st.caption(f"조회결과: {row_count:,}건")
            except Exception:
                pass

            msg = (
                item.get("message")
                or item.get("content")
                or item.get("data")
                or ""
            )
            if msg:
                st.markdown(str(msg))

            ts = (
                item.get("time")
                or meta.get("time")
                or meta.get("ts")
                or meta.get("timestamp")
                or ""
            )
            if ts and not _sims_result_datetime_text(item, meta):
                st.caption(str(ts))

            return

        action_name = str(item.get("action") or meta.get("action") or title or "").strip()
        is_product_flow = _is_product_flow_action(action_name)
        is_product_inventory = _is_product_inventory_action(action_name)
        is_monthly_stock = _is_monthly_stock_action(action_name)
        non_query_notice = _sims_non_query_notice(meta)
        is_sales_trend = (
            _is_sales_trend_action(action_name)
            or meta.get("analysis_type") in {"sales_trend", "sales_forecast", "customer_sales_forecast", "salesperson_sales_forecast", "region_sales_forecast", "stock_shortage", "supplier_stock_shortage"}
            or meta.get("summary_type") in {"product_summary", "product_forecast", "product_stock_shortage", "supplier_stock_shortage"}
        )

        cond_text = ""
        summary_cond_text = ""
        if not is_sims_table_or_text:
            cond_text = _build_query_condition_text(item)

            # IO/NLQ는 meta.query_summary가 가장 완전한 조회조건이다.
            # 예: 기간 + 기준월 + 최근 1개월 자동적용
            try:
                meta_query_summary = str(meta.get("query_summary") or "").strip()
                if meta_query_summary:
                    cond_text = f"조회조건: {meta_query_summary}"
            except Exception:
                pass

            if bool(meta.get("current_table_followup")):
                cond_text = ""

            if cond_text:
                st.caption(cond_text)

            _render_nlq_table_meta_caption(meta)

        summary_cond_text = _summary_condition_text_for_cleanup(
            item,
            meta,
            is_sims_table_or_text=is_sims_table_or_text,
            caption_cond_text=cond_text,
        )

        if bool(meta.get("candidate_table")):
            # 후보표 안내
            guide_text = ""
            for guide_value in (meta.get("summary_md"), item.get("message"), item.get("data")):
                guide_text = _safe_user_facing_payload_text(guide_value)
                if guide_text:
                    break
            if not guide_text:
                guide_text = _user_facing_internal_object_message(item.get("data")) or ""

            if not guide_text:
                guide_text = "후보 목록입니다. 원하는 번호를 채팅창에 입력해 주세요."

            # st.info는 여백이 커서 표와 따로 노는 느낌이 있으므로 compact 안내문으로 표시
            st.markdown(
                f"""
                <div style="
                    background:#eef6ff;
                    border:1px solid #d5e8ff;
                    border-radius:8px;
                    padding:8px 12px;
                    margin:4px 0 8px 0;
                    font-size:0.92rem;
                    line-height:1.45;
                ">
                {guide_text.replace(chr(10), "<br>")}
                </div>
                """,
                unsafe_allow_html=True,
            )
        elif non_query_notice:
            # The tableless fallback below owns the one user-facing notice.
            pass
        elif is_product_flow and not non_query_notice:
            product_info_text = _build_product_flow_info_caption(meta)
            if product_info_text:
                st.caption(product_info_text)

            _render_product_flow_metrics(meta)
            _render_chat_summary_expander_v2(
                meta.get("summary_md") or meta.get("summary") or _build_chat_fallback_summary_md(item, meta, data, action_name),
                summary_cond_text,
            )

        elif is_product_inventory and not non_query_notice:
            product_info_text = _build_product_inventory_info_caption(meta, item)
            show_product_info = _should_show_product_inventory_info(meta, data)
            if product_info_text and show_product_info:
                st.caption(product_info_text)

            _render_product_inventory_metrics(meta)
            _render_chat_summary_expander_v2(
                meta.get("summary_md") or meta.get("summary") or _build_chat_fallback_summary_md(item, meta, data, action_name),
                summary_cond_text,
                drop_product_info=not show_product_info,
            )

        elif is_monthly_stock and not non_query_notice:
            _render_monthly_stock_metrics(meta)
            _render_chat_summary_expander_v2(
                meta.get("summary_md") or meta.get("summary") or _build_chat_fallback_summary_md(item, meta, data, action_name),
                summary_cond_text,
            )

        elif is_sales_trend and not non_query_notice:
            _render_sales_trend_metrics(meta)
            _render_chat_summary_expander_v2(
                meta.get("summary_md") or meta.get("summary") or _build_chat_fallback_summary_md(item, meta, data, action_name),
                summary_cond_text,
            )

        else:
            if bool(meta.get("current_table_followup")):
                # ??? ???? ?? compact header? ????.
                pass
            elif meta.get("order_calculation_editable") or meta.get('hospital_order_calculation'):
                # The compact common header owns the complete order summary.
                pass
            elif _chat_is_analysis_payload(item, meta, title):
                _render_chat_analysis_header(meta)
                _render_chat_summary_expander_v2(
                    meta.get("summary_md") or meta.get("summary") or _build_chat_fallback_summary_md(item, meta, data, action_name),
                    summary_cond_text,
                )
            else:
                summary_md = meta.get("summary_md") or meta.get("summary") or _build_chat_fallback_summary_md(item, meta, data, action_name)
                summary_text = _clean_chat_summary_text_v2(summary_md, summary_cond_text)
                if summary_text and not _is_internal_master_summary(meta):
                    st.markdown(summary_text)

            debug_meta = str(os.getenv("SSAI_DEBUG_META", "false")).strip().lower() in {
                "1", "true", "yes", "y", "on"
            }

            if (
                meta
                and debug_meta
                and _is_internal_admin_for_raw_meta()
                and not bool(meta.get("hide_meta_expander"))
                and not _is_internal_master_summary(meta)
            ):
                with st.expander("meta", expanded=False):
                    st.json(meta)

        ledger_summary = meta.get("ledger_summary") if isinstance(meta, dict) else None
        if t == "table" and isinstance(ledger_summary, dict) and ledger_summary:
            st.caption(" · ".join(
                f"{label} {ledger_summary.get(label) or '미등록'}"
                for label in ("거래처코드", "거래처명", "담당자명", "조회기간")
            ))
            labels = [key for key in ledger_summary
                      if key not in {"거래처코드", "거래처명", "담당자코드", "담당자명", "조회기간"}]
            for start in (0, 3):
                for column, label in zip(st.columns(3), labels[start:start + 3]):
                    value = ledger_summary[label]
                    column.metric(label, "" if value is None else f"{int(value):,}")

        balance_summary = meta.get("balance_summary") if isinstance(meta, dict) else None
        if t == "table" and isinstance(balance_summary, dict) and balance_summary:
            labels = ["조회 거래처 수", "잔고 보유 거래처 수",
                      *[k for k in balance_summary if k.startswith("기간 ")],
                      "이월 장부잔고", "기말 장부잔고", "기말 실잔고", "기말 에누리잔고"]
            for start in (0, 4):
                for column, label in zip(st.columns(4), labels[start:start + 4]):
                    value = balance_summary[label]
                    count = label.endswith(" 수")
                    bg, border = {"기말 장부잔고": ("#eff6ff", "#93c5fd"),
                                  "기말 실잔고": ("#ecfdf5", "#86efac"),
                                  "기말 에누리잔고": ("#fff7ed", "#fed7aa")}.get(label, ("#f8fafc", "#dbe4ee"))
                    shown_label = "장부잔고 보유 거래처 수" if label == "잔고 보유 거래처 수" else label
                    text = "미검증" if value is None else f"{int(value):,} {'개' if count else '원'}"
                    with column:
                        _chat_metric_card(shown_label, text, text_only=True, bg=bg, border=border,
                                          value_color="#dc2626" if value is not None and value < 0 else "#1f2937", stacked=True)

        _render_structured_presentation_poc(item)

        if t == "table" and not isinstance(data, pd.DataFrame):
            # data가 DF로 안 들어오는 경우(meta에 저장된 records/columns)로 복구
            try:
                _m = item.get("meta") or {}
                if isinstance(_m.get("df"), list) and isinstance(_m.get("columns"), list):
                    try:
                        data = pd.DataFrame.from_records(_m["df"], columns=_m["columns"])
                    except Exception:
                        data = pd.DataFrame(_m["df"])
            except Exception:
                pass

        # 표 렌더링
        # - data가 DataFrame이면 data로, 아니면 df_display로 렌더 시도
        # - 둘 다 아니면 일반 텍스트/JSON 렌더링으로 fallback
        if t == "table" and isinstance(data, pd.DataFrame):

            # 이전 drilldown 표는 매 rerun마다 다시 그리지 않는다.
            # 다운로드 df 준비도 무겁기 때문에 current/reference/강제표시일 때만 수행한다.
            if not _should_full_render_sims_table(item, meta, uid2):
                _render_old_sims_table_placeholder(item, meta, data, uid2)
                return
            if str(st.session_state.get("__sims_table_render_path") or "").strip() == "history":
                _record_history_table_render(skipped=False)
            force_key_for_old_table = _old_sims_table_force_key(item, meta, uid2)
            old_history_table_forced = (
                str(st.session_state.get("__sims_table_render_path") or "").strip() == "history"
                and (_is_old_sims_table_force_rendered(item, meta, uid2) or _is_current_balance_reference(item, meta, uid2))
                and not (
                    _ui_rerun_reason() == "current_table_followup"
                    and _is_latest_sims_table_key(item, meta)
                )
            )

            # 다운로드용 전체 DF는 대형표일 경우 [Excel 다운로드 준비] 전에는 만들지 않는다.
            # 기존에는 여기서 _get_full_download_df_for_sims_item()가 먼저 실행되어
            # 화면 표시 200건짜리 NLQ 결과도 전체 9,615건 export 재조회가 발생했다.
            try:
                display_rows_initial = int(len(data)) if isinstance(data, pd.DataFrame) else 0
            except Exception:
                display_rows_initial = 0

            try:
                expected_rows_initial = _expected_analysis_row_count(meta, display_rows_initial)
            except Exception:
                expected_rows_initial = display_rows_initial

            try:
                threshold_rows = _get_sims_download_lazy_threshold_rows()
            except Exception:
                threshold_rows = 5000

            download_ready_key = f"__sims_download_ready::{uid2}"

            defer_full_export = (
                threshold_rows > 0
                and expected_rows_initial >= threshold_rows
                and expected_rows_initial > display_rows_initial
                and not bool(st.session_state.get(download_ready_key))
            )

            if bool(locals().get("old_history_table_forced", False)):
                download_source_result = _resolve_payload_full_download_source(
                    item,
                    meta,
                    display_df=data,
                )
                verified_history_df = download_source_result.get("df")
                expected_history_columns = _safe_int_for_download(
                    meta.get("download_column_count"),
                    0,
                )
                if isinstance(verified_history_df, pd.DataFrame):
                    raw_download_df = verified_history_df
                elif expected_history_columns > len(data.columns):
                    raw_download_df = None
                    download_source_result["source_status"] = "column_projection_unavailable"
                elif expected_rows_initial > display_rows_initial:
                    raw_download_df = None
                    download_source_result["source_status"] = "display_only_partial"
                else:
                    raw_download_df = data
                    download_source_result["source_name"] = "history_display_only"
                    download_source_result["source_status"] = "complete_display"
                defer_full_export = True
                file_generation_status = "deferred"
            else:
                # Source completeness and file-generation timing are separate
                # contracts.  A deferred workbook may still have a verified full
                # DataFrame in the export store.
                download_source_result = _resolve_payload_full_download_source(
                    item,
                    meta,
                    display_df=data,
                )
                raw_download_df = download_source_result.get("df")
                if not isinstance(raw_download_df, pd.DataFrame) and not meta.get("query_scope"):
                    raw_download_df = _get_full_download_df_for_sims_item(item, meta, data)
                    recovered_rows = int(len(raw_download_df)) if isinstance(raw_download_df, pd.DataFrame) else 0
                    download_source_result["df"] = raw_download_df
                    download_source_result["source_rows"] = recovered_rows
                    if expected_rows_initial > display_rows_initial and recovered_rows < expected_rows_initial:
                        partial_status = _partial_download_source_status(
                            meta,
                            prepared_rows=recovered_rows,
                            expected_rows=expected_rows_initial,
                        )
                        download_source_result["source_status"] = partial_status
                        if partial_status == "partial_unverified":
                            download_source_result["df"] = None
                            raw_download_df = None
                    elif isinstance(raw_download_df, pd.DataFrame):
                        download_source_result["source_status"] = "full" if expected_rows_initial > display_rows_initial else "complete_display"

                file_generation_status = "deferred" if defer_full_export else "ready"
                download_source_result["file_generation_status"] = file_generation_status

            if defer_full_export and not bool(locals().get("old_history_table_forced", False)):
                _chat_log_info_once(
                    f"defer_full_download::{uid2}::{display_rows_initial}::{expected_rows_initial}",
                    "[chat] defer full download df until prepare action=%s display_rows=%s expected_rows=%s key=%s",
                    item.get("action") or meta.get("action") or title,
                    display_rows_initial,
                    expected_rows_initial,
                    uid2,
                )


            # 표 렌더링 캐시 준비
            # 반드시 data가 DataFrame으로 확정된 뒤 여기서 선언해야 한다.
            table_key_for_cache = str(meta.get("table_key") or item.get("id") or "")

            try:
                _clear_other_sims_table_render_cache(table_key_for_cache)
            except Exception:
                log.exception("[chat] clear old sims table render cache failed")

            render_cache = _get_sims_table_render_cache()

            action_name = str(item.get("action") or meta.get("action") or title or "").strip()
            if "제품수불" in action_name or "제품재고" in action_name:
                fact_keys = (
                    ("carry_qty", "in_qty", "out_qty", "stock_qty")
                    if "제품수불" in action_name
                    else ("sum_carry_qty", "sum_in_qty", "sum_out_qty", "sum_stock_qty", "sum_stock_amt", "sum_insu_amt")
                )
                facts = [_json_safe_finite_number(meta.get(key)) for key in fact_keys]
                log.info(
                    "[product.runtime.boundary] action=%s message_id=%s table_key=%s stage=render "
                    "summary_present=%s summary_finite=%s date_non_null_count=%s source_status=%s file_generation_status=%s",
                    action_name,
                    str(item.get("id") or ""),
                    str(meta.get("table_key") or item.get("table_key") or ""),
                    bool(any(value is not None for value in facts)),
                    bool(facts and all(value is not None for value in facts)),
                    int(data.get("입출고일자").notna().sum()) if isinstance(data, pd.DataFrame) and "입출고일자" in data.columns else 0,
                    str(download_source_result.get("source_status") or ""),
                    str(locals().get("file_generation_status") or ""),
                )
            is_nlq_table = _chat_is_nlq_table_meta(meta)
            is_stock_io_table = _chat_is_stock_io_action(action_name)
            nlq_table_key = str(meta.get("table_key") or item.get("table_key") or item.get("id") or "").strip()

            # 후보 선택표는 실제 제품수불현황 표가 아니다.
            # 후보표는 6컬럼 정도의 선택용 목록이므로 전체 폭을 채우지 않고 compact하게 렌더한다.
            # CSV / Excel / LLM 분석 버튼은 후보표에는 붙이지 않는다.
            from app.ui.order_calculation_editor import render_actual_quantity_editor
            order_editor_rendered = False
            if bool(meta.get("hospital_order_calculation")):
                from app.ui.hospital_order_calculation_display import render_hospital_order_table
                order_editor_rendered = render_hospital_order_table(item, meta, download_uid=uid2)
            elif bool(meta.get("order_calculation_editable")) and render_actual_quantity_editor(item, meta, download_uid=uid2):
                order_editor_rendered = True
            elif bool(meta.get("candidate_table")):
                try:
                    candidate_df = data.copy()

                    # product_flow_service.py에서 이미 '번호' 컬럼을 만들지만,
                    # 혹시 없을 때만 보조로 추가한다.
                    if "번호" not in candidate_df.columns and "순번" not in candidate_df.columns:
                        candidate_df.insert(0, "번호", range(1, len(candidate_df) + 1))

                    # 후보표 컬럼 순서 고정
                    preferred_cols = [
                        "번호",
                        "거래처코드",
                        "거래처명",
                        "거래처종류",
                        "거래처그룹",
                        "담당자명",
                        "제품코드",
                        "제품명",
                        "제조사명",
                        "제품그룹명",
                        "제품구분명",
                        "제품분류명",
                    ]
                    use_cols = [c for c in preferred_cols if c in candidate_df.columns]
                    extra_cols = [c for c in candidate_df.columns if c not in use_cols]
                    candidate_df = candidate_df[use_cols + extra_cols]

                    # 코드 컬럼은 앞자리 0 보존
                    for code_col in ["거래처코드", "제품코드", "보험코드", "표준코드", "제조사코드"]:
                        if code_col in candidate_df.columns:
                            candidate_df[code_col] = candidate_df[code_col].astype(str).str.strip()

                    column_config = {}

                    if "번호" in candidate_df.columns:
                        column_config["번호"] = st.column_config.NumberColumn(
                            "번호",
                            format="localized",
                            step=1,
                            width=70,
                        )

                    if "제품코드" in candidate_df.columns:
                        column_config["제품코드"] = st.column_config.TextColumn(
                            "제품코드",
                            width=90,
                        )

                    for name, width in (("거래처코드", 100), ("거래처명", 300),
                                        ("거래처종류", 110), ("거래처그룹", 130),
                                        ("담당자명", 120)):
                        if name in candidate_df.columns:
                            column_config[name] = st.column_config.TextColumn(name, width=width)

                    if "제품명" in candidate_df.columns:
                        column_config["제품명"] = st.column_config.TextColumn(
                            "제품명",
                            width=460,
                        )

                    if "제조사명" in candidate_df.columns:
                        column_config["제조사명"] = st.column_config.TextColumn(
                            "제조사명",
                            width=150,
                        )

                    if "제품그룹명" in candidate_df.columns:
                        column_config["제품그룹명"] = st.column_config.TextColumn(
                            "제품그룹명",
                            width=110,
                        )

                    if "제품구분명" in candidate_df.columns:
                        column_config["제품구분명"] = st.column_config.TextColumn(
                            "제품구분명",
                            width=110,
                        )

                    if "제품분류명" in candidate_df.columns:
                        column_config["제품분류명"] = st.column_config.TextColumn(
                            "제품분류명",
                            width=110,
                        )

                    st.dataframe(
                        candidate_df,
                        placeholder="",
                        width="content",
                        hide_index=True,
                        height=min(460, 80 + 30 * max(len(candidate_df), 1)),
                        column_config=column_config if column_config else None,
                    )

                    log.debug(
                        "[chat] candidate compact table render rows=%s cols=%s",
                        len(candidate_df),
                        len(candidate_df.columns),
                    )

                except Exception:
                    log.exception("[chat] candidate compact table render failed")
                    st.dataframe(
                        data,
                        placeholder="",
                        width="content",
                        hide_index=True,
                        height=min(460, 80 + 30 * max(len(data), 1)),
                    )

                return

            is_io_table = bool(meta.get("registered_erp_table")) or any(
                k in action_name
                for k in (
                    "입고", "출고", "거래명세서", "세금계산서",
                    "실재고", "장부재고", "제품수불현황", "제품재고현황", "계약단가", "검증",
                )
            )

            if order_editor_rendered:
                pass
            elif meta.get("exact_columns"):
                from app.ui.sims_table_display import render_sims_table
                table_mode = log_sims_table_mode(data, action=action_name, render_path="chat", meta=meta)
                if table_mode["mode"] == "small":
                    view_df, column_config, _, table_height = build_sims_table_display_config(
                        data, action_name=action_name, meta=meta)
                    from app.ui.sims_table_display import resolve_sims_table_height
                    table_height = resolve_sims_table_height(len(view_df), fit_content=True)
                    styled_view = _build_io_display_styler(
                        view_df, add_row_no=False, band_size=5,
                        highlight_difference_columns=tuple(meta.get("highlight_difference_columns", ())),
                        prepared_exact_columns=set(meta.get("exact_columns", ()))
                        | set(meta.get("decimal_columns", ()))
                        | set(meta.get("integer_columns", ()))
                        | {c for c in view_df if resolve_sims_numeric_display_kind(c) == "fixed2"},
                    )
                    log_sims_table_render(
                        view_df, action=action_name, render_path="chat", mode="small",
                        renderer="_build_io_display_styler", height=table_height,
                        column_config_count=len(column_config or {}),
                        full_rows=meta.get("row_count_total", len(data)), display_rows=len(data),
                    )
                    st.dataframe(styled_view, width="content", hide_index=True,
                                 height=table_height,
                                 placeholder="",
                                 column_config=column_config if column_config else None)
                else:
                    render_sims_table(data, action_name=action_name, meta=meta)
            elif is_io_table:
                try:
                    if (is_nlq_table or is_stock_io_table) and _chat_is_large_table_for_fast_render(data, meta):
                        if is_stock_io_table:
                            _chat_log_stock_table_render(
                                action_name=action_name,
                                rows=int(len(data)),
                                cols=int(len(data.columns)),
                                fast=True,
                            )
                        if is_nlq_table:
                            _chat_log_nlq_table_render(
                                action_name=action_name,
                                table_key=nlq_table_key,
                                rows=int(len(data)),
                                cols=int(len(data.columns)),
                                fast=True,
                            )
                        _render_chat_fast_dataframe(
                            data.copy(),
                            height=520,
                            action_name=action_name,
                            meta=meta,
                        )
                        raise StopIteration
                    # IO/NLQ 기본표도 sims_table_display.py 공용 설정을 사용한다.
                    # 목적:
                    # - 좌측 고정 pinned 적용
                    # - 컬럼 폭/높이 계산 통일
                    # - 채팅 현재표 후속표와 동일한 표 렌더 규칙 사용
                    render_df = _prepare_io_display_df(data, add_row_no=True)

                    view_df, column_config, table_width, table_height = build_sims_table_display_config(
                        render_df,
                        action_name=action_name,
                        meta=meta,
                        add_row_no=False,      # _prepare_io_display_df에서 이미 순번 보강
                        row_no_name="순번",
                        enable_pinning=True,
                        max_pinned_cols=4,
                        min_width=720,
                        max_width=1650,
                        min_height=170,
                        max_height=520,
                        row_height=32,
                    )

                    log_sims_display_fields(
                        data,
                        view_df,
                        action=action_name,
                        render_path=str(st.session_state.get("__sims_table_render_path") or "chat"),
                        mode="small",
                    )

                    log.debug(
                        "[chat] io common table render action=%s rows=%s cols=%s natural_width=%s height=%s pinned=%s",
                        action_name,
                        len(view_df),
                        len(view_df.columns),
                        table_width,
                        table_height,
                        True,
                    )

                    if is_nlq_table:
                        _chat_log_nlq_table_render(
                            action_name=action_name,
                            table_key=nlq_table_key,
                            rows=int(len(view_df)),
                            cols=int(len(view_df.columns)),
                            fast=False,
                        )
                    if is_stock_io_table:
                        _chat_log_stock_table_render(
                            action_name=action_name,
                            rows=int(len(view_df)),
                            cols=int(len(view_df.columns)),
                            fast=False,
                        )

                    rendered_with_style = False
                    if (is_nlq_table or is_stock_io_table) and not bool(meta.get("current_stock_query")):
                        try:
                            styled_view = _build_io_display_styler(view_df, add_row_no=False, band_size=5)
                            styled_view = _apply_chat_analysis_grade_style(styled_view, view_df)
                            st.dataframe(
                                styled_view,
                                placeholder="",
                                width="content",
                                hide_index=True,
                                height=table_height,
                                column_config=column_config if column_config else None,
                            )
                            rendered_with_style = True
                        except Exception:
                            log.debug("[chat] io small table styler skipped", exc_info=True)

                    if not rendered_with_style:
                        st.dataframe(
                            view_df,
                            placeholder="",
                            width="content",
                            hide_index=True,
                            height=table_height,
                            column_config=column_config if column_config else None,
                        )

                except StopIteration:
                    pass
                except Exception:
                    log.exception("[chat] io common table render failed")
                    try:
                        render_df = _prepare_io_display_df(data, add_row_no=True)
                    except Exception:
                        render_df = data

                    render_df, fallback_config, _fallback_width, fallback_height = build_sims_table_display_config(
                        render_df,
                        action_name=action_name,
                        meta=meta,
                        add_row_no=False,
                        min_height=170,
                        max_height=520,
                    )

                    st.dataframe(
                        render_df,
                        placeholder="",
                        width="content",
                        hide_index=True,
                        height=fallback_height,
                        column_config=fallback_config if fallback_config else None,
                    )


            else:
                view_df = data.copy()

                is_analysis_table = _chat_is_analysis_payload(item, meta, title)

                if is_analysis_table:
                    try:
                        render_df = data.copy()

                        if "순번" not in render_df.columns and "조회순번" not in render_df.columns:
                            render_df.insert(0, "순번", range(1, len(render_df) + 1))

                        render_df = _preserve_product_flow_table_dtypes(render_df)

                        table_render_path = str(st.session_state.get("__sims_table_render_path") or "chat")
                        current_followup_fast = _chat_is_current_followup_fast_table(render_df, meta)
                        table_mode_info = {"mode": "fast" if (current_followup_fast or _chat_is_large_table_for_fast_render(render_df, meta)) else "small"}
                        try:
                            table_mode_info = log_sims_table_mode(render_df, action=action_name, render_path=table_render_path, meta=meta)
                        except Exception:
                            log.debug("[sims.table_mode] chat log failed", exc_info=True)
                        is_large_analysis_table = current_followup_fast or str(table_mode_info.get("mode") or "") == "fast"
                        if is_nlq_table:
                            _chat_log_nlq_table_render(
                                action_name=action_name,
                                table_key=nlq_table_key,
                                rows=int(len(render_df)),
                                cols=int(len(render_df.columns)),
                                fast=bool(is_large_analysis_table),
                            )
                        if is_large_analysis_table and not bool(meta.get("current_table_followup")):
                            st.caption("빠른 표 모드: 채팅 분석/KPI 큰 표는 속도를 위해 셀 색상/굵은 글씨 서식을 생략합니다.")

                        # 분석/KPI 표는 좌측 고정 컬럼이 우선이다.
                        # Pandas Styler 경로는 Streamlit pinned column_config가 적용되지 않는 경우가 있어,
                        # 기본 렌더도 공용 DataFrame renderer로 통일한다.
                        # 단, 분석/KPI 원표는 이미 서비스에서 순번/요약 컬럼을 구성하므로
                        # IO 전용 display_df 변환을 다시 적용하지 않는다. (요약표/컬럼 차이 방지)
                        if is_large_analysis_table:
                            _render_chat_fast_dataframe(
                                render_df.copy(),
                                height=520,
                                action_name=action_name,
                                meta=meta,
                            )
                        else:
                            view_df, column_config, table_width, table_height = build_sims_table_display_config(
                                render_df,
                                action_name=action_name,
                                meta=meta,
                                add_row_no=False,
                                row_no_name="순번",
                                enable_pinning=True,
                                max_pinned_cols=5,
                                min_width=720,
                                max_width=1650,
                                min_height=170,
                                max_height=520,
                                row_height=32,
                            )
                            log_sims_display_fields(
                                data,
                                view_df,
                                action=action_name,
                                render_path=table_render_path,
                                mode="small",
                            )
                            log_sims_table_render(
                                view_df,
                                action=action_name,
                                render_path=table_render_path,
                                mode="small",
                                renderer="build_sims_table_display_config+st.dataframe",
                                height=table_height,
                                visible_rows=min(int(len(view_df)), max(int((int(table_height) - 48) / 32), 0)),
                                width_mode="content",
                                column_config_count=len(column_config or {}),
                            )
                            try:
                                styled_view = _build_io_display_styler(
                                    view_df, add_row_no=False, band_size=5
                                )
                                styled_view = _apply_chat_analysis_grade_style(styled_view, view_df)
                                st.dataframe(
                                    styled_view,
                                    placeholder="",
                                    width="content",
                                    hide_index=True,
                                    height=table_height,
                                    column_config=column_config if column_config else None,
                                )
                            except Exception:
                                log.debug("[chat] small analysis table styler skipped", exc_info=True)
                                st.dataframe(
                                    view_df,
                                    placeholder="",
                                    width="content",
                                    hide_index=True,
                                    height=table_height,
                                    column_config=column_config if column_config else None,
                                )

                    except Exception:
                        log.exception("[chat] analysis table fast/styler render failed")
                        try:
                            fallback_df, column_config, _table_width, table_height = build_sims_table_display_config(
                                data,
                                action_name=action_name,
                                meta=meta,
                                add_row_no=False,
                                row_no_name="순번",
                                enable_pinning=True,
                                max_pinned_cols=5,
                                min_width=720,
                                max_width=1650,
                                min_height=170,
                                max_height=520,
                                row_height=32,
                            )
                            st.dataframe(
                                fallback_df,
                                placeholder="",
                                width="content",
                                hide_index=True,
                                height=table_height,
                                column_config=column_config if column_config else None,
                            )
                        except Exception:
                            st.dataframe(
                                data,
                                placeholder="",
                                width="content",
                                hide_index=True,
                                height=520,
                            )

                else:
                    try:
                        if is_nlq_table and _chat_is_large_table_for_fast_render(view_df, meta):
                            _chat_log_nlq_table_render(
                                action_name=action_name,
                                table_key=nlq_table_key,
                                rows=int(len(view_df)),
                                cols=int(len(view_df.columns)),
                                fast=True,
                            )
                            _render_chat_fast_dataframe(
                                view_df.copy(),
                                height=520,
                                action_name=action_name,
                                meta=meta,
                            )
                            raise StopIteration

                        view_df, column_config, table_width, table_height = build_sims_table_display_config(
                            view_df,
                            action_name=action_name,
                            meta=meta,
                            add_row_no=True,
                            row_no_name="순번",
                            enable_pinning=True,
                            min_width=720,
                            max_width=1650,
                            min_height=170,
                            max_height=520,
                            row_height=32,
                        )

#                        log.info(
                        log.debug(
                            "[chat] common table render action=%s rows=%s cols=%s natural_width=%s height=%s pinned=%s container_width=True",
                            action_name,
                            len(view_df),
                            len(view_df.columns),
                            table_width,
                            table_height,
                            True,
                        )

                        if is_nlq_table:
                            _chat_log_nlq_table_render(
                                action_name=action_name,
                                table_key=nlq_table_key,
                                rows=int(len(view_df)),
                                cols=int(len(view_df.columns)),
                                fast=False,
                            )

                        rendered_with_style = False
                        if is_nlq_table:
                            try:
                                styled_view = _build_io_display_styler(view_df, add_row_no=False, band_size=5)
                                styled_view = _apply_chat_analysis_grade_style(styled_view, view_df)
                                st.dataframe(
                                    styled_view,
                                    placeholder="",
                                    width="content",
                                    hide_index=True,
                                    height=table_height,
                                    column_config=column_config if column_config else None,
                                )
                                rendered_with_style = True
                            except Exception:
                                log.debug("[chat] nlq common small table styler skipped", exc_info=True)

                        if not rendered_with_style:
                            st.dataframe(
                                view_df,
                                placeholder="",
                                width="content",
                                hide_index=True,
                                height=table_height,
                                column_config=column_config if column_config else None,
                            )

                    except StopIteration:
                        pass
                    except Exception:
                        log.exception("[chat] common table render failed")
                        fallback_df = data.copy()
                        if "조회순번" not in fallback_df.columns and "순번" not in fallback_df.columns:
                            fallback_df.insert(0, "순번", range(1, len(fallback_df) + 1))

                        fallback_df, fallback_config, _fallback_width, fallback_height = build_sims_table_display_config(
                            fallback_df,
                            action_name=action_name,
                            meta=meta,
                            add_row_no=False,
                            min_height=170,
                            max_height=520,
                        )

                        st.dataframe(
                            fallback_df,
                            placeholder="",
                            width="content",
                            hide_index=True,
                            height=fallback_height,
                            column_config=fallback_config if fallback_config else None,
                        )

            if bool(locals().get("old_history_table_forced", False)):
                try:
                    table_key_for_log = str(meta.get("table_key") or item.get("table_key") or "").strip()
                    action_for_log = str(item.get("action") or meta.get("action") or action_name or title or "").strip()
                    if st.button(
                        "이전표 접기",
                        key=f"hide_old_sims_table_{uid2}",
                        width="content",
                    ):
                        before_force = _is_old_sims_table_force_rendered(item, meta, uid2)
                        _set_old_sims_table_force_rendered(item, meta, uid2, False)
                        log.info(
                            "[old_table.toggle] message_id=%s table_key=%s before_force=%s after_force=%s current_source_key=%s current_source_action=%s",
                            str(item.get("id") or ""),
                            table_key_for_log,
                            before_force,
                            _is_old_sims_table_force_rendered(item, meta, uid2),
                            str(st.session_state.get("__sims_current_table_source_key") or "").strip(),
                            str(st.session_state.get("__sims_current_table_source_action") or "").strip(),
                        )
                        log.info(
                            "[chat.history.table_collapse] action=%s table_key=%s message_id=%s",
                            action_for_log,
                            table_key_for_log,
                            str(item.get("id") or ""),
                        )
                        st.rerun()
                    else:
                        log.debug(
                            "[chat.history.table_expand] action=%s table_key=%s message_id=%s",
                            action_for_log,
                            table_key_for_log,
                            str(item.get("id") or ""),
                        )
                except Exception:
                    log.debug("[chat.history.table_collapse] render skipped", exc_info=True)

            # 다운로드 (CSV / XLSX)
            try:
                action = item.get("action") or meta.get("action")
                base_name = action or title or "SIMS_RESULT"
                safe_base = re.sub(r"[^\w가-힣\-]+", "_", str(base_name)).strip("_")
                ts_str = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
                csv_name = f"{safe_base}_{ts_str}.csv"
                xlsx_name = f"{safe_base}_{ts_str}.xlsx"

                display_rows_for_download = int(len(data)) if isinstance(data, pd.DataFrame) else 0
                download_rows = int(len(raw_download_df)) if isinstance(raw_download_df, pd.DataFrame) else 0
                expected_rows = _expected_analysis_row_count(meta, display_rows_for_download)
                download_source_status = str(
                    (locals().get("download_source_result") or {}).get("source_status") or ""
                )
                _render_partial_download_source_notice(
                    source_status=download_source_status,
                    download_rows=download_rows,
                    expected_rows=expected_rows,
                )

                bounded_download = _sims_bounded_source_limit_hit(meta, download_rows)
                if (
                    download_source_status == "full"
                    and str(locals().get("file_generation_status") or "") == "deferred"
                ):
                    if bounded_download:
                        st.caption(
                            f"조회된 {download_rows:,}건의 CSV/EXCEL 파일은 [Excel 다운로드 준비]를 누르면 생성합니다. "
                            "안전 한도에 도달해 전체 건수는 확인되지 않았습니다. "
                            f"현재 화면에는 {display_rows_for_download:,}건이 표시됩니다."
                        )
                    else:
                        st.caption(
                            f"전체 {download_rows:,}건의 CSV/EXCEL 파일은 [Excel 다운로드 준비]를 누르면 생성합니다. "
                            f"현재 화면에는 {display_rows_for_download:,}건이 표시됩니다."
                        )
                elif download_source_status == "partial_limit":
                    st.caption(
                        f"CSV/EXCEL 다운로드 기준: 준비된 원본 {download_rows:,}건 "
                        f"(전체 예상 {expected_rows:,}건)"
                    )
                elif download_rows > display_rows_for_download:
                    if bounded_download:
                        st.caption(
                            f"CSV/EXCEL 다운로드 기준: 조회된 {download_rows:,}건 "
                            f"(안전 한도 도달 · 전체 건수 미확인 · 화면 표시 {display_rows_for_download:,}건)"
                        )
                    else:
                        st.caption(
                            f"CSV/EXCEL 다운로드 기준: 전체 조회조건 {download_rows:,}건 "
                            f"(화면 표시 {display_rows_for_download:,}건)"
                        )
                elif expected_rows > download_rows:
                    st.caption(
                        f"CSV/EXCEL 다운로드 기준: {download_rows:,}건 "
                        f"(전체 예상 {expected_rows:,}건, 다운로드 최대건수 설정 확인 필요)"
                    )

                prompt = _build_sims_detail_analysis_prompt(
                    action_name=str(action or action_name or title or ""),
                    display_rows=display_rows_for_download,
                    download_rows=download_rows,
                    expected_rows=expected_rows,
                    columns=_download_prompt_columns(raw_download_df, data),
                )

                _render_sims_result_actions_lazy(
                    key_suffix=uid2,
                    table_key=nlq_table_key,
                    download_df=raw_download_df,
                    csv_name=csv_name,
                    xlsx_name=xlsx_name,
                    prompt=prompt,
                    expected_rows=expected_rows,
                    display_rows=display_rows_for_download,
                    clicked_message_id=str(item.get("id") or ""),
                    clicked_action=str(action or action_name or title or ""),
                    clicked_meta=meta,
                    download_label_prefix=(
                        "화면 데이터 "
                        if download_source_status == "display_only_partial"
                        else ""
                    ),
                    source_status=download_source_status,
                )

            except Exception:
                log.exception("[chat] download buttons render failed")

            if (meta.get("source") == "KPIS" and meta.get("service") == "MA117"
                    and str(meta.get("_ssai_company_id") or "") == _chat_current_company_sig()[0]
                    and bool(_chat_current_company_sig()[0])
                    and _chat_payload_matches_current_company(item)):
                from app.ui.kpis_result_display import render_notice_detail
                render_notice_detail(data, key=str(meta.get("_ssai_company_id")) + "_" + str(uid2))

            return

        # 안내/빈결과 메시지는 type 값보다 message 존재 여부를 우선해서 렌더한다.
        msg_text = _safe_user_facing_payload_text(item.get("message"))

        if t == "text":
            text_to_show = _user_facing_chat_message(item, meta, data)
            if text_to_show in {"해당 자료 없습니다.", "해당 자료가 없습니다.", "조회 결과가 없습니다."}:
                text_to_show = "해당 조회조건의 자료가 없습니다."
            st.info(text_to_show or "해당 조회조건의 자료가 없습니다.")
            if (meta.get('hospital_reference_only') and item.get('action') == '병원발주계산'
                    and meta.get('result_status') == 'no_data'):
                from app.services.order_vendor_recalculation import hospital_zero_references
                from app.ui.hospital_order_calculation_display import render_reference_table
                counts = meta.get('order_reference_counts') or {}
                for name, label in (('hospital_zero', '병원발주 참고표'), ('excluded', '재고위치 제외 제품')):
                    if count := counts.get(name, 0):
                        render_reference_table(lambda window, group=name: hospital_zero_references(meta, window, name=group),
                                               f'{label} {count:,}개', f'hospital_zero::{uid2}::{name}', meta,
                                               hospital=True, record_count=count)
            return

        # type이 달라도 message가 있으면 안내 메시지로 렌더
        if msg_text and not isinstance(data, pd.DataFrame):
            st.info(msg_text)
            return

        if t == "object":
            safe_object_message = _user_facing_internal_object_message(data)
            if safe_object_message is not None:
                st.info(safe_object_message)
                return
            if isinstance(data, (dict, list)):
                st.json(data)
            elif data is not None and str(data).strip():
                st.info(str(data).strip())
            else:
                st.info("표시할 내용이 없습니다.")
            return

        # fallback
        safe_object_message = _user_facing_internal_object_message(data)
        if safe_object_message is not None:
            st.info(safe_object_message)
            return
        if isinstance(data, (dict, list)):
            st.json(data)
        elif data is not None and str(data).strip():
            st.info(str(data).strip())
        else:
            st.info("표시할 내용이 없습니다.")

# ──────────────────────────────────────────────────────────────────────────────
# (선택) 컨트롤 섹션: SIMS 컨텍스트 표시/리셋 버튼
# ──────────────────────────────────────────────────────────────────────────────
def render_sims_context_controls() -> None:
    """
    상단/사이드바 어디서든 호출 가능. 상태만 만지고 UI에 영향 최소화.
    """
    wire_chat_context()
    ss = st.session_state

    ns = str(
        ss.get("__sims_widget_ns")
        or ss.get("__sims_form_id")
        or ss.get("__sims_run_seq")
        or "0"
    )

    with st.expander("SSAI 컨텍스트", expanded=False):
        st.caption("최근 푸시 상태")
        st.write({"push_count": ss.get("__sims_push_count", 0)})

        def _clear_sims_only() -> None:
            # ✅ 채팅 히스토리/인박스는 건드리지 말고 SIMS 컨텍스트만 제거
            ss["__sims_last_push_sig"] = None
            ss["__sims_push_count"] = 0
            for k in (
                KEY_SIMS_CTX,
                "__sims_ctx", "__sims_ctx_hash", "__sims_ctx_dirty",
                "__sims_context", "__sims_context_text", "__sims_context_obj",
                "__sims_analysis_ctx", "__sims_analysis_ctx_by_table_key", "__sims_latest_analysis_key",
            ):
                ss.pop(k, None)

        if st.button(
            "컨텍스트 리셋",
            width="stretch",
            key=f"__sims_ctx_reset_btn::{ns}",
        ):
            _clear_sims_only()
            st.success("SSAI 컨텍스트만 초기화했습니다.")
            
# ---------------------------------------------------------------------
# SSOT 호환: 외부(sims_panel/chat_bridge)에서 기대하는 이름을
# 실제 푸시 함수(wssz)로 확정 매핑
# ---------------------------------------------------------------------
push_sims_result_to_chat = wssz


def replace_sims_table_display(result: Dict[str, Any], action: str, *, query_id: str,
                               room_id: str) -> None:
    """Replace only the card produced by one panel query, without another DB read."""
    from app.services import erp_table_query_service as common

    ss = st.session_state
    meta = dict(result.get("meta") or {})
    scope = meta.get("query_scope")
    common.query_scope("IO_READ", expected=scope)
    room = _get_current_room_from_session()
    if (not isinstance(room, dict) or not room_id
            or str(ss.get("current_room") or "") != room_id
            or str(room.get("id") or "") != room_id
            or not query_id or not common.allow_result(action, meta)):
        raise PermissionError("조회 당시 회사·사용자·대화방과 다릅니다. 다시 조회해 주세요.")
    matches = [item for item in room.get("messages", ())
               if isinstance(item, dict) and item.get("action") == action
               and (item.get("meta") or {}).get("balance_query_id") == query_id]
    if len(matches) != 1 or not _chat_payload_matches_current_company(matches[0]):
        raise ValueError("표시할 원본 결과가 만료되었습니다. 다시 조회해 주세요.")
    target = matches[0]
    message_id = target.get("id")
    old_meta = target.get("meta") or {}
    table_key = str(old_meta.get("table_key") or "")
    if not message_id or not table_key or old_meta.get("query_scope") != scope:
        raise ValueError("표시할 원본 결과가 만료되었습니다. 다시 조회해 주세요.")
    full = result.get("df")
    shown = result.get("df_display")
    if not isinstance(full, pd.DataFrame) or not isinstance(shown, pd.DataFrame):
        raise ValueError("표시할 결과 원본이 없습니다. 다시 조회해 주세요.")
    full, shown = _drop_sensitive_columns(full), _drop_sensitive_columns(shown)
    new_meta = {**old_meta, **meta, "table_key": table_key,
                "download_table_key": table_key, "download_row_count": len(full),
                "download_column_count": len(full.columns),
                "download_columns": [str(column) for column in full.columns],
                "display_row_count": len(shown), "display_source_call_count": 0}
    if "display_column_sources" not in meta:
        new_meta.pop("display_column_sources", None)
    new_meta.pop("download_source_status", None)
    updated = dict(result, meta=new_meta)
    ss["__sims_silent_push"] = True
    try:
        if wssz(updated, action) is None:
            raise PermissionError("결과 표시 권한을 확인할 수 없습니다. 다시 조회해 주세요.")
    finally:
        ss.pop("__sims_silent_push", None)
    cache_suffix = f"_{message_id}_{target.get('seq', '')}"
    for key in tuple(ss):
        if (str(key).startswith(("__sims_download_bytes::", "__sims_download_ready::"))
                and str(key).endswith(cache_suffix)):
            ss.pop(key, None)
    for name in ("sims_tables",):
        ss.setdefault(name, {})[table_key] = shown
    for name in ("sims_export_tables", "__sims_export_tables_by_key"):
        ss.setdefault(name, {})[table_key] = full
    if not full.empty:
        _stash_sims_export_provenance(table_key, full, result, new_meta)
    for collection in (room.get("messages", ()), room.get("history", ()),
                       ss.get("__chat_history", ()), ss.get("__chat_pending_items", ())):
        for item in collection:
            if isinstance(item, dict) and item.get("id") == message_id:
                item.update(meta=dict(new_meta), params=dict(result.get("params") or {}),
                            message=result.get("message"), title=result.get("title"),
                            type="table" if len(full) else "text")
                if not len(full):
                    item["content"] = "해당 표시조건의 자료가 없습니다."
    ss["__sims_current_table_source_key"] = table_key
    ss["__sims_current_table_source_action"] = action
    ss["__sims_last_table_key"] = table_key
    ss["__sims_last_table_action"] = action
    ss["__sims_panel_last_final_payload"] = updated
    ss["__sims_panel_inplace_display_update"] = True
    log.info("[chat.sims.display_replace] action=%s rows=%s display_rows=%s source_calls=0",
             action, len(full), len(shown))

def render_sims_chat_item(item: Dict[str, Any]) -> None:
    """
    Lmstudio_SSAI_chat_main.py의 저장된 SIMS table history 렌더용 공개 wrapper.

    기존 _render_chat_item_body()를 그대로 사용해서
    조회조건 / 헤더 / summary_md / 분석 스타일 / CSV / EXCEL / LLM 분석 버튼을 유지한다.
    """
    prev_force = bool(st.session_state.get("__chat_render_force_target", False))
    prev_render_path = st.session_state.get("__sims_table_render_path")
    st.session_state["__chat_render_force_target"] = True
    st.session_state["__sims_table_render_path"] = "history"

    try:
        _render_chat_item_body(item)
    finally:
        st.session_state["__chat_render_force_target"] = prev_force
        if prev_render_path is None:
            st.session_state.pop("__sims_table_render_path", None)
        else:
            st.session_state["__sims_table_render_path"] = prev_render_path


__all__ = [
    "set_chat_render_anchor",
    "wire_chat_context",
    "drain_inbox_to_chat",
    "push_sims_result_to_chat",
    "render_sims_context_controls",
    "set_chat_render_target",
    "clear_chat_render_target",
    "render_pending_chat_items",
    "render_sims_chat_item",
    "clear_product_candidate_tables_from_chat",
]
