"""Balance report forms; posted tables use the shared chat renderer."""

from __future__ import annotations

import logging
from datetime import date, datetime
from time import monotonic, perf_counter
from uuid import uuid4

import streamlit as st

from app.services import erp_table_query_service as common
from app.services import vendor_balance as balance
from app.services.vendor_balance import balance_code_options as _code_options
from app.sims.views.rddbc_io_shared import _trigger_panel_run


_SCOPE_LABELS = {
    "sales": {"전체": "", "매출": "sales", "일반매출": "account_sales",
              "단가적용처": "cost_apply", "재고적용처": "stock_apply"},
    "purchase": {"전체": "", "매입": "purchase", "일반매입": "account_purchase",
                 "제조사": "maker"},
}
log = logging.getLogger("ssai")


def _source_prefix(side, scope, room):
    return "__io_balance_" + "_".join(map(str, (side, scope["company_id"], scope["user_id"], scope["epoch"], room)))


def selected_panel_vendors(side, scope, room, query_id, condition):
    """Recover only the live vendor snapshot belonging to this exact panel query."""
    common.query_scope("IO_READ", expected=scope)
    cached = st.session_state.get(_source_prefix(side, scope, room) + "_source")
    if (not room or room != str(st.session_state.get("current_room") or "") or not query_id
            or not cached or cached[3:] != (scope, room, query_id)):
        raise ValueError("거래처별 전체 원본이 만료되었습니다. 다시 조회해 주세요.")
    return balance.select_balance_rows(balance.select_effective_vendors(cached[0]), cached[1]["balance_basis"], condition)


@st.cache_data(ttl=60, show_spinner=False)
def _staff_options(side, company_id, user_id, epoch):
    scope = {"company_id": company_id, "user_id": user_id, "epoch": epoch}
    return balance.current_vendor_staff_options(side, expected_scope=scope)


def _remember_period(key, field):
    st.session_state[key + "_" + field + "_saved"] = st.session_state[key + "_" + field]


def _reset_query(prefix):
    st.session_state[prefix + "_query_version"] = st.session_state.get(prefix + "_query_version", 0) + 1


def _start_balance_query(prefix):
    _trigger_panel_run()
    st.session_state[prefix + "_started_at"] = datetime.now().isoformat(timespec="seconds")
    st.session_state[prefix + "_started_monotonic"] = monotonic()


@st.fragment
def _period_inputs(query_key):
    mode_col, a, b = st.columns(3)
    period_mode = mode_col.radio("조회기간 기준", ("일자 기준", "월 기준"), horizontal=True,
                                 key=query_key + "_period_mode")
    if period_mode == "일자 기준":
        from_key, to_key = query_key + "_day_from", query_key + "_day_to"
        start = a.date_input("From 일자", value=st.session_state.get(from_key + "_saved", date.today().replace(day=1)),
                             key=from_key, on_change=_remember_period, args=(query_key, "day_from"))
        end = b.date_input("To 일자", value=st.session_state.get(to_key + "_saved", date.today()),
                           key=to_key, on_change=_remember_period, args=(query_key, "day_to"))
        period = dict(period_mode="day", date_from=start, date_to=end)
    else:
        from_key, to_key = query_key + "_month_from", query_key + "_month_to"
        start = a.text_input("From 년월", value=st.session_state.get(from_key + "_saved", date.today().strftime("%Y%m")),
                             key=from_key, on_change=_remember_period, args=(query_key, "month_from"))
        end = b.text_input("To 년월", value=st.session_state.get(to_key + "_saved", date.today().strftime("%Y%m")),
                           key=to_key, on_change=_remember_period, args=(query_key, "month_to"))
        period = dict(period_mode="month", month_from=start, month_to=end)
    st.session_state[query_key + "_period"] = period


def _view(side):
    title = "매출처 잔고내역서" if side == "sales" else "매입처 잔고내역서"
    pending = dict(title=title, action=title, final=False, data="조회조건을 입력해 주세요.")
    try:
        scope = common.query_scope("IO_READ", fresh=False)
        group_options = _code_options("0019", scope)
        kind_options = _code_options("0009", scope)
        staff_options = _staff_options(side, scope["company_id"], scope["user_id"], scope["epoch"])
        room = str(st.session_state.get("current_room") or "")
        prefix = _source_prefix(side, scope, room)
        query_key = prefix + "_query_" + str(st.session_state.get(prefix + "_query_version", 0))
        _period_inputs(query_key)
        with st.form(prefix + "_query_form", clear_on_submit=False, enter_to_submit=False):
            c, d, e = st.columns(3)
            vendor_cd = c.text_input("거래처코드", key=query_key + "_vendor_cd")
            vendor_name = d.text_input("거래처명", key=query_key + "_vendor_name")
            vendor_scope = e.selectbox("거래처구분", tuple(_SCOPE_LABELS[side]), key=query_key + "_vendor_scope")
            f, g, h = st.columns(3)
            staff_codes = f.multiselect("현재 담당자", tuple(staff_options),
                                        format_func=lambda code: f"{staff_options[code]} ({code})",
                                        placeholder="미선택 시 전체",
                                        key=query_key + "_staff_codes")
            vendor_group = g.multiselect("거래처그룹", tuple(group_options),
                                         format_func=lambda code: f"{group_options[code]} ({code})",
                                         placeholder="미선택 시 전체",
                                         key=query_key + "_vendor_group")
            vendor_kind = h.multiselect("거래처종류", tuple(kind_options),
                                        format_func=lambda code: f"{kind_options[code]} ({code})",
                                        placeholder="미선택 시 전체",
                                        key=query_key + "_vendor_kind")
            i, j, k = st.columns(3)
            unassigned = i.checkbox("담당자 미등록", key=query_key + "_unassigned")
            submitted = j.form_submit_button("조회", type="primary", on_click=_start_balance_query,
                                             args=(prefix,))
            k.form_submit_button("조회조건 초기화", on_click=_reset_query, args=(prefix,))
        filters = dict(vendor_cd=vendor_cd, vendor_name=vendor_name,
                       vendor_scope=_SCOPE_LABELS[side][vendor_scope],
                       staff_codes=tuple(staff_codes),
                       vendor_group=tuple(vendor_group), vendor_kind=tuple(vendor_kind))
        if unassigned:
            filters["unassigned"] = True
        raw = dict(**st.session_state[query_key + "_period"], filters=filters, balance_basis="장부")
        with st.form(prefix + "_display_form", clear_on_submit=False, enter_to_submit=False):
            a, b, c = st.columns(3)
            balance_condition = a.selectbox("잔고 조건 (장부 기준)", balance.BALANCE_CONDITIONS,
                                            key=prefix + "_balance_condition")
            dimension = b.selectbox("집계 단위", balance.DIMENSIONS,
                                    key=prefix + "_dimension")
            view_mode = c.selectbox("표시 컬럼", balance.VIEW_MODES,
                                    key=prefix + "_view_mode")
            apply_display = st.form_submit_button("표시 적용", key=prefix + "_display_apply")
        if submitted:
            query_started = perf_counter()
            params = balance.normalize(side, raw)
            log.info("[vendor_balance.query] phase=normalized side=%s company_id=%s period=%s..%s filter_keys=%s",
                     side, scope["company_id"], params["date_from"], params["date_to"],
                     ",".join(sorted(params["filters"])) or "none")
            st.session_state.pop(prefix + "_source", None)
            progress = st.empty()
            with st.spinner("잔고 원본을 조회하고 있습니다."):
                source, audit = balance.load(
                    side, raw, expected_scope=scope,
                    on_batch=lambda batches, vendors, elapsed: progress.caption(
                        f"조회 중 · {vendors:,}개 거래처 · {elapsed:.1f}초"),
                )
            progress.empty()
            common.query_scope("IO_READ", expected=scope)
            if not room or str(st.session_state.get("current_room") or "") != room:
                raise PermissionError("조회 당시 대화방과 다릅니다. 다시 조회해 주세요.")
            st.session_state[prefix + "_source"] = (source, params, audit, scope, room, uuid4().hex)
            log.info("[vendor_balance.query] phase=loaded side=%s company_id=%s vendors=%s calculated=%s sql_reads=%s",
                     side, scope["company_id"], audit.get("vendor_count"), len(source),
                     audit.get("physical_reads"))
            st.caption(f"조회 완료 · {perf_counter() - query_started:.1f}초 · 거래처 {len(source):,}개")
        if submitted or apply_display:
            cached = st.session_state.get(prefix + "_source")
            if not cached:
                raise ValueError("전체 조회자료가 없습니다. 먼저 조회해 주세요.")
            source, params, audit, saved_scope, saved_room, query_id = cached
            common.query_scope("IO_READ", expected=saved_scope)
            if saved_scope != scope or saved_room != room or not room:
                raise PermissionError("조회 당시 회사·사용자·대화방과 다릅니다. 다시 조회해 주세요.")
            display_started = perf_counter()
            result = balance.build_view_result(
                side, source, params, dimension=dimension, view_mode=view_mode,
                balance_condition=balance_condition, expected_scope=scope,
                room_id=room, source_audit=audit,
            )
            result["meta"]["balance_query_id"] = query_id
            result["meta"]["balance_condition"] = balance_condition
            if submitted:
                result["meta"].update(panel_request_timing=True,
                                      request_started_at=st.session_state[prefix + "_started_at"],
                                      request_started_monotonic=st.session_state[prefix + "_started_monotonic"])
            log.info("[vendor_balance.query] phase=posted side=%s company_id=%s source=%s selected=%s result=%s sql_ms=%s calculate_ms=%s display_ms=%s query_ms=%s",
                     side, scope["company_id"], len(source),
                     result["meta"].get("balance_summary", {}).get("조회 거래처 수"),
                     result["meta"].get("row_count_total"),
                     sum(elapsed for _, elapsed in audit.get("query_timings_ms", ())),
                     audit.get("calculate_ms", 0), round((perf_counter() - display_started) * 1000),
                     round((perf_counter() - query_started) * 1000) if submitted else None)
            if apply_display and not submitted:
                from app.ui.chat_middleware import replace_sims_table_display
                replace_sims_table_display(result, title, query_id=query_id, room_id=room)
                return pending
            return result
    except (ValueError, RuntimeError, PermissionError) as exc:
        if isinstance(exc, common.BoundSelectError):
            log.warning("[vendor_balance.query] phase=failed side=%s error_class=%s sqlstate=%s sql_error_number=%s",
                        side, exc.error_class, exc.sqlstate, exc.sql_error_number)
        st.warning(str(exc))
    return pending


def view_sales(params=None):
    return _view("sales")


def view_purchase(params=None):
    return _view("purchase")
