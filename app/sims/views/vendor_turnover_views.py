"""As-of forms only; the shared chat path owns tables and downloads."""
import time
from datetime import date, datetime

import streamlit as st

from app.services import vendor_turnover_report as report
from app.services import vendor_balance as balance
from app.sims.views.vendor_balance_views import _staff_options, _SCOPE_LABELS
from app.sims.views.rddbc_io_shared import _trigger_panel_run


def _view(side):
    title = report.TITLES[side+"_turnover"]
    pending = dict(title=title, action=title, final=False, data="회전일 조회조건을 입력해 주세요.")
    try:
        scope = report.common.query_scope("IO_READ", fresh=False)
        room = str(st.session_state.get("current_room") or "")
        prefix = "_".join(map(str, ("turnover", side, *scope.values(), room)))
        staff = _staff_options(side, **scope)
        groups = balance.balance_code_options("0019", scope)
        kinds = balance.balance_code_options("0009", scope)
        with st.form(prefix+"_query", clear_on_submit=False, enter_to_submit=False):
            a, b, c = st.columns(3)
            as_of = a.date_input("기준일", value=date.today(), key=prefix+"_as_of")
            basis = b.selectbox("잔고 기준", ("book", "actual"), format_func=lambda v: "장부" if v == "book" else "실", key=prefix+"_basis")
            dimension = c.selectbox("집계 단위", report.DIMENSIONS, key=prefix+"_dimension")
            a, b, c = st.columns(3)
            vendor_cd = a.text_input("거래처코드", key=prefix+"_vendor_cd")
            vendor_name = b.text_input("거래처명", key=prefix+"_vendor_name")
            scope_label = c.selectbox("거래처구분", tuple(_SCOPE_LABELS[side]), key=prefix+"_scope")
            vendor_scope = _SCOPE_LABELS[side][scope_label]
            a, b, c = st.columns(3)
            staff_codes = a.multiselect("현재 담당자", list(staff), format_func=lambda v: f"{v} | {staff[v]}", placeholder="미선택 시 전체", key=prefix+"_staff")
            vendor_group = b.multiselect("거래처그룹", list(groups), format_func=lambda v: f"{v} | {groups[v]}", placeholder="미선택 시 전체", key=prefix+"_group")
            vendor_kind = c.multiselect("거래처종류", list(kinds), format_func=lambda v: f"{v} | {kinds[v]}", placeholder="미선택 시 전체", key=prefix+"_kind")
            a, b, c = st.columns(3)
            include_notes = a.checkbox("미도래어음 포함", value=True, key=prefix+"_notes")
            exclude_stopped = b.checkbox("중지 거래처 제외", value=True, key=prefix+"_stopped")
            amount_mode = c.selectbox("소계 회전금액 계산", ("재계산", "합산"), key=prefix+"_amount_mode")
            a, b, c = st.columns(3)
            third_party = a.checkbox("타수어음 포함", value=True, key=prefix+"_third_party")
            exclude_negative = b.checkbox("음수 총잔고 제외", key=prefix+"_negative")
            exclude_zero = c.checkbox("잔고·발생·입출금 0원 제외", value=True, key=prefix+"_zero")
            a, b, c = st.columns(3)
            unassigned = a.checkbox("담당자 미등록", key=prefix+"_unassigned")
            exclude_deleted = b.checkbox("삭제 거래처 제외", value=True, key=prefix+"_deleted")
            submitted = c.form_submit_button("조회", type="primary", on_click=_trigger_panel_run)
        if submitted:
            started, monotonic = datetime.now().isoformat(timespec="seconds"), time.monotonic()
            filters = dict(vendor_cd=vendor_cd, vendor_name=vendor_name, vendor_scope=vendor_scope,
                           staff_codes=tuple(staff_codes), vendor_group=tuple(vendor_group), vendor_kind=tuple(vendor_kind))
            if unassigned:
                filters["unassigned"] = True
            params = dict(as_of=as_of, basis=basis, dimension=dimension, filters=filters,
                          include_notes=include_notes, amount_mode=amount_mode,
                          include_third_party=third_party, exclude_negative=exclude_negative,
                          exclude_zero=exclude_zero, exclude_deleted=exclude_deleted, exclude_stopped=exclude_stopped)
            with st.spinner("회전일 원천 및 월별 발생금액을 조회하고 있습니다."):
                result = report._result(side, params, expected_scope=scope, room_id=room)
            result["meta"].update(panel_request_timing=True, request_started_at=started,
                                  request_started_monotonic=monotonic)
            return result
    except (ValueError, RuntimeError, PermissionError) as exc:
        st.warning(str(exc))
    return pending


def view_sales(params=None):
    return _view("sales")


def view_purchase(params=None):
    return _view("purchase")
