"""Registry-backed Rddbc170/Rddbc180 order and expected-inbound views."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Optional

import streamlit as st

from app.services.business_calendar_service import kst_today
from app.services.rddbc170_rddbc180_order_service import (
    EXPECTED_ACTION,
    ORDER_ACTION,
    get_expected_inbound_result,
    get_order_result,
)
from app.sims.views.product_master_filters import render_product_master_filters
from app.sims.views.rddbc_io_shared import _render_stock_multiselect, _trigger_panel_run


def _order_view_defaults(prefix: str, defaults: dict[str, Any], company) -> dict[str, Any]:
    owner = prefix + '_condition_company'
    foreign = defaults.get('company_id') is not None and str(defaults['company_id']) != str(company)
    previous = st.session_state.get(owner)
    if previous != company or foreign:
        for key in list(st.session_state):
            if str(key).startswith(prefix):
                st.session_state.pop(key, None)
        if foreign or (previous is not None and previous != company and defaults.get('company_id') is None):
            defaults = {}
        st.session_state[owner] = company
    return defaults


def _order_stock_filter(prefix: str, defaults: dict[str, Any], company) -> dict[str, Any]:
    from app.services.io_nlq import get_current_stock_location_name_map
    from app.services.order_stock_location_scope import prepare_order_stock_scope

    default, error, _ = prepare_order_stock_scope({'company_id': company}, saved_only=True) if company else ({}, 'no_company', [])
    key = f'{prefix}_stock_scope'
    codes = default.get('stock_cd_list', []) if not error else []
    names = get_current_stock_location_name_map() if codes else {}
    requested = {name: defaults[name] for name in ('stock_cd_list', 'stock_cds', 'stock_cd', 'stock_nm', 'stock_nm_list') if defaults.get(name)}
    from app.services.order_stock_location_scope import resolve_order_stock_scope
    seed, seed_error, _ = resolve_order_stock_scope(requested, default_codes=codes, registered_names=names, saved_only=True)
    if requested and seed_error and f'{key}_stock_labels' not in st.session_state:
        st.warning('가져온 재고위치를 현재 회사에서 확인할 수 없습니다. 범위를 다시 선택하세요.')
    options = [('전체', '', '전체'), *((f'{names.get(code) or code} ({code})', code, names.get(code, '')) for code in codes)]
    picked = _render_stock_multiselect(key, default_codes=seed.get('stock_cd_list', []) if requested and not seed_error else [],
        options=options, placeholder='회사 저장 위치 전체' if codes else '저장 위치 확인 필요',
        all_help="미선택 또는 '전체'는 회사에 저장된 재고위치 전체입니다.")
    if codes:
        st.caption('회사 기본 위치: ' + ' · '.join(f'{names[code]} ({code})' if names.get(code) else code for code in codes))
    if not codes:
        return {'_order_stock_terms_invalid': True} if company else {}
    if requested and seed_error and not picked['stock_cds'] and '전체' not in st.session_state.get(f'{key}_stock_labels', []):
        return {'_order_stock_terms_invalid': True}
    result, selection_error, _ = prepare_order_stock_scope({'company_id': company, 'stock_cd_list': picked['stock_cds']},
        default_codes=codes, registered_names=names, saved_only=True)
    return result if not selection_error else {'_order_stock_terms_invalid': True}


def _party_filter(prefix, defaults, fields):
    return {key: col.text_input(label, value=str(defaults.get(key) or ''), key=f'{prefix}_{key}').strip()
            for col, (key, label) in zip(st.columns(len(fields)), fields)}


def _date_text(value: Any, fallback: date) -> str:
    if isinstance(value, date):
        return value.strftime("%Y%m%d")
    text = "".join(ch for ch in str(value or "") if ch.isdigit())
    return text if len(text) == 8 else fallback.strftime("%Y%m%d")


def _date_value(value: Any, fallback: date) -> date:
    text = _date_text(value, fallback)
    try:
        return date.fromisoformat(f"{text[:4]}-{text[4:6]}-{text[6:]}")
    except ValueError:
        return fallback


def _order_vendor_filters(prefix: str, defaults: dict[str, Any]) -> dict[str, Any]:
    c1, c2 = st.columns(2)
    with c1:
        order_vendor_cd = st.text_input("발주처코드", value=str(defaults.get("order_vendor_cd") or ""), key=f"{prefix}_order_vendor_cd")
    with c2:
        order_vendor_nm = st.text_input("발주처명", value=str(defaults.get("order_vendor_nm") or ""), key=f"{prefix}_order_vendor_nm")
    return {
        "order_vendor_cd": str(order_vendor_cd or "").strip(),
        "order_vendor_nm": str(order_vendor_nm or "").strip(),
    }


def _application_filters(prefix: str, defaults: dict[str, Any], *, columns=None, include_stock=True) -> dict[str, Any]:
    c1, c2, c3, c4 = columns if columns is not None else st.columns(4)
    with c1:
        cost_apply_cd = st.text_input("단가적용처코드", value=str(defaults.get("cost_apply_cd") or ""), key=f"{prefix}_cost_apply_cd")
    with c2:
        cost_apply_nm = st.text_input("단가적용처명", value=None if columns is not None and f"{prefix}_cost_apply_nm" in st.session_state else str(defaults.get("cost_apply_nm") or ""), key=f"{prefix}_cost_apply_nm")
    with c3:
        stock_apply_cd = st.text_input("재고적용처코드", value=str(defaults.get("stock_apply_cd") or ""), key=f"{prefix}_stock_apply_cd")
    with c4:
        stock_apply_nm = st.text_input("재고적용처명", value=None if columns is not None and f"{prefix}_stock_apply_nm" in st.session_state else str(defaults.get("stock_apply_nm") or ""), key=f"{prefix}_stock_apply_nm")
    stock_cd, stock_nm = defaults.get("stock_cd"), defaults.get("stock_nm")
    if include_stock:
        c5, c6 = st.columns(2)
        with c5:
            stock_cd = st.text_input("재고위치코드", value=str(defaults.get("stock_cd") or ""), key=f"{prefix}_stock_cd")
        with c6:
            stock_nm = st.text_input("재고위치명", value=str(defaults.get("stock_nm") or ""), key=f"{prefix}_stock_nm")
    return {
        "cost_apply_cd": str(cost_apply_cd or "").strip(),
        "cost_apply_nm": str(cost_apply_nm or "").strip(),
        "stock_apply_cd": str(stock_apply_cd or "").strip(),
        "stock_apply_nm": str(stock_apply_nm or "").strip(),
        "stock_cd": str(stock_cd or "").strip(),
        "stock_nm": str(stock_nm or "").strip(),
    }


def _status_filters(prefix: str, defaults: dict[str, Any], *, expected: bool) -> dict[str, Any]:
    status_labels = {"1": "발주", "2": "입고중"}
    if not expected:
        status_labels['3'] = '입고완료'
    selected = defaults.get('status_codes') or (defaults.get('status_code'),)
    if isinstance(selected, str):
        selected = (selected,)
    c9, c10 = st.columns(2)
    with c9:
        status_codes = st.multiselect('발주상태', list(status_labels), default=[code for code in selected if code in status_labels],
                                      format_func=status_labels.__getitem__, key=f'{prefix}_status_codes', placeholder='전체')
    with c10:
        has_outstanding = st.checkbox("미입고 존재", value=bool(defaults.get("has_outstanding", False)), key=f"{prefix}_outstanding")
    return {
        'status_codes': tuple(status_codes),
        "has_outstanding": bool(has_outstanding),
    }


def _merge_filter_params(*groups: dict[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for group in groups:
        overlap = set(merged).intersection(group)
        if overlap:
            raise ValueError(f"중복 조회조건 키: {sorted(overlap)}")
        merged.update(group)
    return merged


def _view(*, params: Optional[dict[str, Any]], mode: str) -> dict[str, Any]:
    defaults = dict(params or {})
    expected = mode == "expected"
    prefix = "__io180_expected" if expected else "__io170_order"
    payload_key = f"{prefix}_last_payload"
    action = EXPECTED_ACTION if expected else ORDER_ACTION
    from app.db.mssql_client import get_current_company_id
    company = get_current_company_id()
    defaults = _order_view_defaults(prefix, defaults, company)

    with st.form(f"{prefix}_form", clear_on_submit=False, enter_to_submit=False):
        today = kst_today()
        date_filters: dict[str, Any] = {}
        d1, d2, display_col = st.columns([1, 1, 0.8])
        if expected:
            start, end = (None, None) if defaults.get('_expected_inbound_auto_period') else (defaults.get('date_from'), defaults.get('date_to'))
            date_from = d1.date_input('발주일자 시작', value=_date_value(start, today) if start else None,
                                      key=f'{prefix}_date_from', help='두 날짜 모두 비워 두면 최근 4영업일 기준입니다.')
            date_to = d2.date_input('발주일자 종료', value=_date_value(end, today) if end else None, key=f'{prefix}_date_to')
            st.caption('기본 발주기간: 최근 4영업일 범위')
        else:
            date_from = d1.date_input('발주일자 시작', value=_date_value(defaults.get('date_from'), today - timedelta(days=30)), key=f'{prefix}_date_from')
            date_to = d2.date_input('발주일자 종료', value=_date_value(defaults.get('date_to'), today), key=f'{prefix}_date_to')
        display_top = str(defaults.get('display_top') or '')
        shown = display_col.number_input('표시 건수', min_value=1, max_value=999999,
                                         value=int(display_top) if display_top.isdigit() and 1 <= int(display_top) <= 999999 else None,
                                         key=f'{prefix}_display_top')
        if date_from and date_to:
            date_filters.update({"date_from": date_from.strftime("%Y%m%d"), "date_to": date_to.strftime("%Y%m%d")})

        vendor_filters = _order_vendor_filters(prefix, defaults)
        product_filters = render_product_master_filters(
            prefix=f"{prefix}_product", ns="state", defaults=defaults,
            only_use_default=False, include_price_filters=False,
            include_audit_filters=False, include_only_use=False, separate_name=True, include_semantics=True,
        )
        application_filters = _application_filters(prefix, defaults, include_stock=False)
        application_filters.pop('stock_cd')
        application_filters.pop('stock_nm')
        parties = _party_filter(prefix, defaults, (('order_staff_nm', '발주담당자'), ('pharma_staff_nm', '제약담당자'),
            ('expected_vendor_cd', '예상매출처코드'), ('expected_vendor_nm', '예상매출처명'),
            ('real_vendor_cd', '실납처코드'), ('real_vendor_nm', '실납처명')))
        status_filters = _status_filters(prefix, defaults, expected=expected)
        request_params = _merge_filter_params(
            date_filters,
            vendor_filters,
            product_filters,
            application_filters,
            status_filters,
            parties,
            _order_stock_filter(prefix, defaults, company),
        )
        with st.expander('납기일자'):
            due1, due2 = st.columns(2)
            start, end = defaults.get('due_date_from'), defaults.get('due_date_to')
            due_from = due1.date_input('납기일자 시작', value=_date_value(start, today) if start else None, key=f'{prefix}_due_from')
            due_to = due2.date_input('납기일자 종료', value=_date_value(end, today) if end else None, key=f'{prefix}_due_to')
        if due_from and due_to:
            request_params.update({"due_date_from": due_from.strftime("%Y%m%d"), "due_date_to": due_to.strftime("%Y%m%d")})
        if shown is not None:
            request_params['display_top'] = int(shown)
        submitted = st.form_submit_button("조회", type="primary", width="stretch", on_click=_trigger_panel_run)

    request_params["_display_context"] = "panel"
    if submitted:
        if bool(date_from) != bool(date_to) or bool(due_from) != bool(due_to):
            st.error('기간을 지정하려면 시작일과 종료일을 모두 입력해 주세요. 조회하지 않았습니다.')
            return {'action': action, 'title': action, 'final': False, 'params': request_params}
        if any(request_params.get(lower, '') > request_params.get(upper, '') for lower, upper in
               (('date_from', 'date_to'), ('due_date_from', 'due_date_to'))):
            st.error('시작일이 종료일보다 늦습니다. 조회하지 않았습니다.')
            return {'action': action, 'title': action, 'final': False, 'params': request_params}
        payload = get_expected_inbound_result(request_params) if expected else get_order_result(request_params)
        st.session_state[payload_key] = payload
        st.session_state.pop(f"{payload_key}_fresh", None)
        return payload
    st.session_state.pop(f"{payload_key}_fresh", None)
    return {"title": action, "action": action, "params": request_params, "data": "조회 조건을 입력한 뒤 [조회] 버튼을 누르세요.", "message": "조회 조건을 입력한 뒤 [조회] 버튼을 누르세요.", "final": False}


def view_order_query(params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    return _view(params=params, mode="order")


def view_expected_inbound_query(params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    return _view(params=params, mode="expected")
