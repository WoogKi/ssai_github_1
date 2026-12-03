"""ERP panel adapters: condition widgets submit to the registered detail service."""
import streamlit as st

from app.db.labels_map import LABELS
from app.sims.meta.rddbc_payment_meta import NOTE_BUSINESS_CODES
from app.sims.views.master_advanced_filters import render_master_audit_filter
from app.services import rddbc310_service, rddbc320_service, rddbc330_service
from app.services.erp_table_query_service import calendar_month_period, query_scope, scoped_vendor_options as _vendor_candidates
from app.sims.views.rddbc_io_shared import (
    _apply_vendor_pick, _needs_vendor_pick, _render_io_date_range,
    _render_vendor_candidate_row, _trigger_panel_run,
)


def _note_business_selector(prefix):
    options = {"": "전체", **{code: name for name, code in NOTE_BUSINESS_CODES.items()}}
    return st.selectbox("어음 업무구분 (입출금구분)", list(options), format_func=options.get, key=prefix+"_flow")


def _vendor_submission(prefix, cd, nm, find_vendor, submitted, scope, filters, *, vendor_scope=""):
    if find_vendor:
        if vendor_scope:
            if not (cd.strip() or nm.strip() or filters.get("staff_cd") or filters.get("staff_name") or filters.get("unassigned")):
                raise ValueError("거래처 또는 담당자 조건을 입력해 주세요.")
            found = _vendor_candidates(nm, scope, code=cd, vendor_scope=vendor_scope,
                                       staff_cd=filters.get("staff_cd", ""), staff_name=filters.get("staff_name", ""),
                                       unassigned=filters.get("unassigned", False))
            st.session_state[prefix+"_vendor_lookup_inputs"] = (cd.strip(), nm.strip())
        else:
            found = _vendor_candidates(nm, scope)
        st.session_state[prefix+"_vendor_candidates"] = found
        st.session_state[prefix+"_vendor_lookup_name"] = nm.strip()
        st.session_state[prefix+"_vendor_msg"] = f"거래처 후보 {len(found)}건"
        st.rerun()
    if not submitted:
        return False
    vendor = {"ven_cd": cd.strip(), "ven_nm": nm.strip()}
    if _needs_vendor_pick(prefix, vendor):
        raise ValueError("거래처 후보를 선택해 주세요.")
    vendor = _apply_vendor_pick(prefix, vendor)
    if vendor["ven_cd"]:
        filters["vendor_cd"] = vendor["ven_cd"]
    if vendor["ven_nm"] and (not vendor["ven_cd"] or (vendor_scope and cd.strip())):
        filters["vendor_name"] = vendor["ven_nm"]
    return True


def _view(spec, run):
    title = spec["title"]
    pending = {"title": title, "action": title, "final": False, "data": "조회조건을 입력해 주세요."}
    try:
        scope = query_scope("IO_READ", fresh=False)
    except PermissionError as exc:
        st.warning(str(exc))
        return pending
    prefix = "__io_detail_" + "_".join(map(str, (spec["table"], *scope.values())))
    if st.session_state.get(prefix + "_vendor_candidates"):
        try:
            query_scope("IO_READ", expected=scope)
        except (PermissionError, RuntimeError) as exc:
            st.warning(str(exc))
            return pending
    labels = LABELS[spec["table"]]
    start, end = calendar_month_period()
    filters = {}
    table = spec["table"]

    def input_row(*keys):
        for col, key in zip(st.columns(len(keys)), keys):
            label = "담보 관리번호" if table=="rddbc330" and key=="note_no" else spec["filter_labels"][key]
            filters[key] = col.text_input(label, key=prefix+"_"+key)

    with st.form(prefix, clear_on_submit=False, enter_to_submit=False):
        role_col, *date_cols = st.columns(3)
        role = role_col.selectbox("조회 기준일", spec["dates"],
                                  format_func=lambda d: labels[spec["date_columns"][d]], key=prefix+"_role")
        period = _render_io_date_range(prefix, default_from=start, default_to=end, columns=date_cols)
        cd, nm, find_vendor = _render_vendor_candidate_row(prefix)
        direction = "all"
        if table == "rddbc310":
            family, code, staff = st.columns(3)
            options = {"all": "전체", "receipt": "입금", "payment": "출금"}
            direction = family.selectbox("입금/출금 구분", list(options), format_func=options.get, key=prefix+"_family")
            filters["flow_code"] = code.text_input(spec["filter_labels"]["flow_code"], key=prefix+"_group_code")
            from app.sims.meta.rddbc_payment_meta import STAFF_HELP
            filters["vendor_staff_name"] = staff.text_input(spec["filter_labels"]["vendor_staff_name"], key=prefix+"_staff", help=STAFF_HELP)
        else:
            input_row("note_type_name" if table == "rddbc320" else "collateral_kind_name", "note_no")
            if table == "rddbc320":
                filters["flow_code"] = _note_business_selector(prefix)
                number_period = st.checkbox("어음번호 검색에도 선택 기간 적용",key=prefix+"_number_period")
            else:
                filters["offer_kind"] = st.selectbox("담보 제공/수취", ("","1","2"),
                    format_func={"":"전체","1":"제공","2":"수취"}.get,key=prefix+"_offer")
            input_row("vendor_staff_cd", "vendor_staff_name")
        with st.expander("추가 조회조건"):
            filters["staff_registration"] = st.selectbox("담당자 등록상태", ("", "등록", "미등록", "명칭 미확인"),
                                                        key=prefix+"_staff_registration")
            if table == "rddbc310":
                input_row("vendor_staff_cd")
                input_row("bank_name", "product_group_name", "sales_user_name")
                input_row("reference_vendor_name", "transfer_vendor_name")
                input_row("note_no", "note_seq")
                input_row("slip_no", "slip_seq", "permit_no", "permit_seq")
                input_row("flow_name", "remark")
            elif table == "rddbc320":
                input_row("note_type","note_seq")
                input_row("bank_name", "note_class_name", "flow_name")
                input_row("slip_no", "slip_seq")
                input_row("issuer", "deleted", "remark")
            else:
                input_row("collateral_kind","note_seq")
                input_row("bank_name", "note_type_name")
                input_row("issuer", "deleted", "remark")
            input_row("amount_from", "amount_to")
            filters.update(render_master_audit_filter(prefix=prefix, ns="audit", embedded=True,
                                                      add_user_label="등록자명", mod_user_label="수정자명"))
        submit = st.form_submit_button("조회", type="primary", on_click=_trigger_panel_run)
    try:
        if not _vendor_submission(prefix, cd, nm, find_vendor, submit, scope, filters):
            return pending
        dates = {} if table=="rddbc320" and filters["note_no"].strip() and not number_period else {
            "date_from":period["date_from"], "date_to":period["date_to"]}
        return run({**dates, "date_role": role,
                    "direction": direction, "filters": filters, "_display_context": "panel"}, expected_scope=scope)
    except (ValueError, PermissionError, RuntimeError) as exc:
        st.warning(str(exc))
        return pending


def view_rddbc310(params=None):
    return _view(rddbc310_service.SPEC, rddbc310_service.get_rddbc310_result)


def view_rddbc320(params=None):
    return _view(rddbc320_service.SPEC, rddbc320_service.get_rddbc320_result)


def view_rddbc330(params=None):
    return _view(rddbc330_service.SPEC, rddbc330_service.get_rddbc330_result)


def _verified_link_keys(state, target, scope, *, owner=None):
    from app.services.erp_table_query_service import allow_result
    from app.services.transaction_reports import NAMES, REPORTS
    from app.sims.meta.rddbc_payment_meta import TITLES

    src = state.get("__sims_current_table_source_key") or state.get("__sims_last_table_key")
    meta = (state.get("__sims_export_table_provenance_by_key") or {}).get(src, {})
    action = meta.get("action")
    room = state.get("current_room")
    if (not room or str(room) != meta.get("source_room_id") or meta.get("table_key") != src
            or meta.get("full_source_verified") is not True
            or meta.get("query_scope") != scope or not allow_result(action, meta)):
        return ()
    df = (state.get("sims_export_tables") or {}).get(src)
    if df is None or len(df) != meta.get("row_count_total"):
        return ()
    if owner and action == TITLES[owner[-3:]]:
        if owner=="link330":
            df=df.loc[df["담보종류코드"].str.strip().eq("1") & df["담보종류 대분류코드"].str.strip().eq("0017")]
    else:
        if (action not in {title for k,title in REPORTS.items() if k.startswith("link")}
                or (owner and action!=REPORTS[owner]) or meta.get("unrestricted_link_counts") is not True):
            return ()
        count=meta.get("analysis_roles", {}).get("related_counts", {}).get(NAMES[target[-3:]])
        if count not in df:
            return ()
        df=df.loc[df[count].gt(0)]
    keys = df.loc[df["어음번호"].str.strip().ne(""), ["어음번호","어음번호순번"]].dropna().drop_duplicates()
    return tuple(keys.itertuples(index=False,name=None))


def _report_view(key, params=None):
    from app.services.datetime_tool import operating_now
    from app.services.transaction_reports import STATES, _result, report_spec

    spec = report_spec(key)
    title = spec["title"]
    pending = dict(title=title, action=title, final=False, data="조회조건을 입력해 주세요.")
    try:
        scope = query_scope("IO_READ", fresh=False)
        today = operating_now().date()
        start, end = calendar_month_period(today)
        form = "_".join(map(str, (key, *scope.values(), st.session_state.get("current_room"))))
        physical_key = key
        detail = None
        if key.startswith("link"):
            from app.services.transaction_reports import NAMES
            grain = st.radio("조회할 업무 기록", [key[-3:], *(t for t in NAMES if t != key[-3:])],
                             format_func=lambda t: NAMES[t]+(" 원본" if t==key[-3:] else " 관련 상세"),
                             horizontal=True, key=form+"_grain")
            physical_key = "link"+grain
            if physical_key != key:
                detail = grain
                spec = report_spec(physical_key)
            form += "_"+grain
        args, filters = {"_display_context": "panel"}, {}
        room = str(st.session_state.get("current_room") or "")
        selected = None
        if st.session_state.get(form+"_vendor_candidates"):
            query_scope("IO_READ", expected=scope)
        with st.form(form, clear_on_submit=False, enter_to_submit=False):
            a,b,c = st.columns(3)
            if key.startswith("due"):
                if st.checkbox("전체 만기기간",key=form+"all_maturities"):
                    args["maturity_window"]="all"
                st.caption("만기 조건 생략 시 오늘부터 다음 달 같은 날까지 조회합니다.")
                args["as_of"] = a.date_input("만기 비교 기준일", today, key=form+"asof")
                filters["maturity_status"] = b.selectbox("만기 상태", ("", *STATES, "기간 내"), key=form+"status")
                filters["side"] = c.selectbox(spec["filter_labels"]["side"],
                    ("", "수취", "지급" if key.endswith("320") else "제공", "미확인"), key=form+"side")
                a,b = st.columns(2)
                for col, bound, label in ((a,"from","이후 (당일 포함)"),(b,"to","까지 (당일 포함)")):
                    value = col.date_input("만기일 "+label, None, key=form+bound)
                    if value:
                        filters["maturity_"+bound] = value
            else:
                exact = bool(detail)
                restrict_number = False if detail else st.checkbox("번호 검색에도 선택 기간 적용",key=form+"number_period")
                if not detail:
                    args["date_role"] = a.selectbox("기준 원본의 날짜", spec["dates"],
                        format_func=lambda r: LABELS[spec["table"]][spec["date_columns"][r]],key=form+"role")
                    lo = b.date_input("기준 시작일", start, key=form+"lo")
                    hi = c.date_input("기준 종료일", end, key=form+"hi")
                    if not exact:
                        args.update(date_from=lo, date_to=hi)
                choices = _verified_link_keys(st.session_state, physical_key, scope, owner=key if detail else None)
                if choices:
                    selected = st.selectbox("최근 보관된 조회표에서 번호 선택 (기간 제한 없음)", options=choices, index=None,
                        format_func=lambda k: f"{k[0]} / {k[1]}", key=form+"parent")
                filters["link_status"] = st.selectbox("연결 상태", ("","연결","키 없음","대응 없음","대상 미확정","비대상"), key=form+"state")
                if "side" in spec["filters"]:
                    filters["side"] = st.selectbox(spec["filter_labels"]["side"],
                        ("","수취","지급" if physical_key.endswith("320") else "제공","미확인"), key=form+"side")
            cd, nm, find_vendor = _render_vendor_candidate_row(form)
            if physical_key.endswith("320"):
                filters["flow_code"] = _note_business_selector(form)
            for keys in (("vendor_staff_cd","vendor_staff_name"),("note_no","note_seq")):
                for col, field in zip(st.columns(len(keys)), keys):
                    label = "담보번호 (관리번호)" if physical_key=="link330" and field=="note_no" else spec["filter_labels"][field]
                    filters[field] = col.text_input(label, key=form+field)
            filters["staff_registration"] = st.selectbox("담당자 등록상태", ("","등록","미등록","명칭 미확인"), key=form+"staff")
            with st.expander("추가 조회조건"):
                for row in (("bank_name", "flow_name", "note_type_name", "collateral_kind_name"),
                            ("amount_from", "amount_to")):
                    fields = [k for k in row if k in spec["filters"]]
                    for col, field in zip(st.columns(len(fields)), fields):
                        filters[field] = col.text_input(spec["filter_labels"][field], key=form+field)
            if not key.startswith("due") and not detail:
                a,b,c=st.columns(3)
                target=a.selectbox("관련 원본", [""]+[t for t in ("310","320","330") if t != key[-3:]],
                    format_func=lambda t: {"":"전체","310":"입출금","320":"어음","330":"담보"}[t],key=form+"target")
                rv=b.text_input("관련 거래처코드", key=form+"rv")
                rs=c.text_input("관련 담당자코드", key=form+"rs")
                a,b=st.columns(2)
                rvn=a.text_input("관련 거래처명", key=form+"rvn")
                rsn=b.text_input("관련 담당자명", key=form+"rsn")
                a,b=st.columns(2)
                rl=a.date_input("관련 시작일 (입출금일/등록일)",None,key=form+"rl")
                rh=b.date_input("관련 종료일 (입출금일/등록일)",None,key=form+"rh")
                if target or rv or rs or rvn or rsn or rl or rh:
                    args["related"] = {"table":target, "vendor":rv, "staff":rs, "vendor_name":rvn, "staff_name":rsn,
                                       "from":rl, "to":rh}
            submitted = st.form_submit_button("조회", type="primary", on_click=_trigger_panel_run)
        if not _vendor_submission(form, cd, nm, find_vendor, submitted, scope, filters):
            return pending
        if selected is not None:
            if selected not in _verified_link_keys(st.session_state, physical_key, scope, owner=key if detail else None):
                raise PermissionError("직전 연계표가 변경되었습니다. 다시 선택해 주세요.")
            if filters["note_no"] or filters["note_seq"] or filters["link_status"] not in ("","연결"):
                raise ValueError("상대 상세 선택과 직접 입력 조건을 동시에 사용할 수 없습니다.")
            filters.update(note_no=selected[0], note_seq=str(selected[1]), link_status="연결")
            args.pop("date_from",None)
            args.pop("date_to",None)
        if not key.startswith("due") and exact and not filters["note_no"].strip():
            raise ValueError("번호를 입력해 주세요.")
        if key.startswith("link") and filters["note_no"].strip() and not restrict_number:
            args.pop("date_from",None)
            args.pop("date_to",None)
        if detail:
            args["detail_source"] = detail
        out = _result(key, dict(args, filters=filters), expected_scope=scope)
        if room != str(st.session_state.get("current_room") or ""):
            raise PermissionError("조회 당시 대화방과 다릅니다. 다시 조회해 주세요.")
        out["meta"].update(room_id=room, source_room_id=room)
        return out
    except (ValueError, PermissionError, RuntimeError) as exc:
        st.warning(str(exc))
        return pending


def view_link320(params=None):
    return _report_view("link320", params)


def view_link330(params=None):
    return _report_view("link330", params)


def view_due320(params=None):
    return _report_view("due320", params)


def view_due330(params=None):
    return _report_view("due330", params)
