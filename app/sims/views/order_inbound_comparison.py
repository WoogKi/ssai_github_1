"""Panel-only adapter. Publication and downloads belong to the common chat path."""
from datetime import datetime, timedelta
import re
import time

import streamlit as st

from app.db.mssql_client import get_current_company_id
from app.services.business_calendar_service import kst_today
from app.services import order_inbound_comparison as comparison
from app.services.erp_table_query_service import query_scope
from app.services.product_supplier_scope_service import (
    SCOPE_MANUFACTURER, SCOPE_ORDER_VENDOR, resolve_supplier_vendor_codes,
)
from app.sims.views.rddbc_io_order_views import _date_value, _order_view_defaults
from app.sims.views.rddbc_io_shared import _trigger_panel_run


@st.cache_data(ttl=300, show_spinner=False)
def _options(scope):
    return comparison.classification_options(scope)


def _select(label, options, key, *, placeholder="전체"):
    return st.multiselect(label, list(options),
                          format_func=lambda c: f"{options[c]} ({c})", key=key, placeholder=placeholder)


def _party(prefix, key, mode, scope):
    label = comparison.LABELS[key]
    text = st.text_input(label + "명 또는 코드", key=prefix + key).strip()
    cache_key = prefix + key + "_options"
    widget_key = prefix + key + "_selected"
    last = st.session_state.get(cache_key)
    previous = last["selected"] if last else {}
    if text and text != "전체" and (not last or last["text"] != text):
        query_scope("IO_READ", expected=scope)
        items = resolve_supplier_vendor_codes(text, mode=mode, all_name_matches=True)
        query_scope("IO_READ", expected=scope)
        matches = {x["code"]: x["name"] for x in items}
    elif not text or text == "전체":
        matches = {}
        if text == "전체":
            previous = {}
            st.session_state.pop(widget_key, None)
    else:
        matches = last["matches"]
    options = {**previous, **matches}
    if options:
        if matches and (not last or last["text"] != text):
            st.session_state[widget_key] = list(options)
        else:
            st.session_state.setdefault(widget_key, list(previous))
        selected = _select(label, options, widget_key, placeholder="선택")
    else:
        selected = []
    st.session_state[cache_key] = dict(text=text, matches=matches,
                                       selected={code: options[code] for code in selected})
    if text and text != "전체" and not matches:
        st.warning(f"{label} 후보가 없습니다. 입력값을 확인하세요.")
        return []
    return selected if selected or matches else None


def view_order_inbound_comparison(params=None):
    action = comparison.ACTION
    idle = {"action": action, "title": action, "final": False}
    try:
        scope = query_scope("IO_READ", fresh=False)
        if scope["company_id"] != get_current_company_id():
            raise PermissionError
        prefix = "__order_inbound_filter_"
        defaults = _order_view_defaults(prefix, dict(params or {}), scope["company_id"])
        if st.session_state.get(prefix + "owner") != scope:
            for state_key in list(st.session_state):
                if str(state_key).startswith((prefix + "manufacturer_codes", prefix + "order_vendor_codes")):
                    st.session_state.pop(state_key)
            st.session_state[prefix + "owner"] = dict(scope)
        choices = _options(scope)
        p = {}
        first, second = st.columns(2)
        for col, key, mode in ((first, "manufacturer_codes", SCOPE_MANUFACTURER),
                               (second, "order_vendor_codes", SCOPE_ORDER_VENDOR)):
            with col:
                codes = _party(prefix, key, mode, scope)
                if codes is not None:
                    p[key] = codes

        with st.form(prefix + "form", clear_on_submit=False, enter_to_submit=False):
            today = kst_today()
            start, end, mode_col = st.columns(3)
            p["date_from"] = start.date_input("시작일자", value=_date_value(defaults.get("date_from"),
                                                       today - timedelta(days=30)), key=prefix + "from")
            p["date_to"] = end.date_input("종료일자", value=_date_value(defaults.get("date_to"), today),
                                           key=prefix + "to")
            p["mode"] = mode_col.selectbox("조회구분", ["집계", "상세"], key=prefix + "mode")
            name, product = st.columns(2)
            p["physic_nm"] = name.text_input("제품명 포함", key=prefix + "name").strip()
            raw = product.text_input("제품코드", key=prefix + "product", placeholder="쉼표 또는 공백으로 구분").strip()
            if raw:
                p["exact_product_codes"] = [v for v in re.split(r"[\s,]+", raw) if v]
            for col, (key, (label, group, _)) in zip(st.columns(3), comparison.CLASSIFICATIONS.items()):
                with col:
                    selected = _select(label, choices[group], prefix + key)
                    if selected:
                        p[key] = selected
            submitted = st.form_submit_button("조회", type="primary", width="stretch", on_click=_trigger_panel_run)
        if not submitted:
            return idle
        started, monotonic = datetime.now().isoformat(timespec="seconds"), time.monotonic()
        payload = comparison.get_result(p, expected_scope=scope)
        payload["meta"].update(panel_request_timing=True, request_started_at=started,
                               request_started_monotonic=monotonic)
        st.session_state[comparison.FEATURE.actions[0].payload_key] = payload
        return payload
    except PermissionError:
        st.error("조회 권한과 선택 회사를 확인해 주세요.")
    except ValueError as exc:
        st.error(str(exc))
    return idle
