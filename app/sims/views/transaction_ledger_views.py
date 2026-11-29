"""Ledger forms; result posting and downloads remain in the shared ERP panel."""

import streamlit as st

from app.services import erp_table_query_service as common
from app.services import transaction_ledger as ledger
from app.sims.views.rddbc_io_shared import (
    _fill_vendor_choice,
    _render_io_date_range,
    _render_vendor_candidate_row,
    _trigger_panel_run,
)
from app.sims.views.rddbc_payment_views import _vendor_submission


def _view(side):
    title = ledger.TITLES[side]
    pending = dict(
        title=title, action=title, final=False, data="원장 조회조건을 입력해 주세요."
    )
    try:
        scope = common.query_scope("IO_READ", fresh=False)
        room = str(st.session_state.get("current_room") or "")
        prefix = "_".join(map(str, ("ledger", side, *scope.values(), room)))
        if st.session_state.get(prefix + "_vendor_candidates"):
            common.query_scope("IO_READ", expected=scope)
        with st.form(prefix + "_candidates", clear_on_submit=False, enter_to_submit=False):
            cd, nm, find = _render_vendor_candidate_row(prefix, pick_inside=False)
            a, b, c = st.columns(3)
            filters = dict(
                staff_cd=a.text_input("현재 담당자코드"),
                staff_name=b.text_input("현재 담당자명"),
                unassigned=c.checkbox("담당자 미등록"),
            )
        rows = st.session_state.get(prefix + "_vendor_candidates") or []
        st.selectbox("거래처 후보선택", [""] + [f"{code} | {name}" for code, name in rows],
                     key=prefix + "_vendor_pick", on_change=_fill_vendor_choice, args=(prefix,))
        if find:
            _vendor_submission(prefix, cd, nm, True, False, scope, filters, vendor_scope=side)
        with st.form(prefix + "_query", clear_on_submit=False, enter_to_submit=False):
            start, end = common.calendar_month_period()
            period = _render_io_date_range(prefix, default_from=start, default_to=end)
            mode = st.radio("조회단위", ledger.MODES[:2], horizontal=True)
            actual = st.checkbox("시작월 이전 실잔고 월변동 누적 참고")
            st.caption(
                "장부잔고는 부가세 포함이며, 조회한 거래처 전체 거래를 기준으로 계산합니다."
            )
            submitted = st.form_submit_button(
                "조회", type="primary", on_click=_trigger_panel_run
            )
        if _vendor_submission(prefix, cd, nm, find, submitted, scope, filters, vendor_scope=side):
            filters = {key: value for key, value in filters.items() if key in {"vendor_cd", "vendor_name"}}
            out = ledger._result(
                side,
                dict(
                    date_from=period["date_from"],
                    date_to=period["date_to"],
                    mode=mode,
                    filters=filters,
                    actual_reference=actual,
                ),
                expected_scope=scope,
            )
            if not room or str(st.session_state.get("current_room") or "") != room:
                raise PermissionError(
                    "조회 당시 대화방과 다릅니다. 다시 조회해 주세요."
                )
            out["meta"].update(room_id=room, source_room_id=room)
            return out
    except (ValueError, RuntimeError, PermissionError) as exc:
        st.warning(str(exc))
    return pending


def view_sales(params=None):
    return _view("sales")


def view_purchase(params=None):
    return _view("purchase")
