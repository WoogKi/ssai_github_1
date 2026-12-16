"""Use the bound full download source and existing quantity revision for ERP files."""
import hashlib
import json
import logging
import time
from threading import Lock

import pandas as pd
import streamlit as st
from streamlit.runtime.scriptrunner_utils.exceptions import ScriptControlException

from app.services import order_excel_export as export
from app.services.erp_table_query_service import query_scope
from app.services.order_vendor_recalculation import (
    TOKEN, OpenOrdersChanged, erp_export_source, verify_erp_open_orders,
)


def _binding(state=None):
    from app.ui import ssai_login as login

    if state is None:
        user, company = login.get_current_user(), login.get_selected_company()
        state = st.session_state
    else:
        user, company = state.get(login.SESSION_AUTH_USER), state.get(login.SESSION_COMPANY)
    return (str(getattr(user, 'user_id', '') or ''), str((company or {}).get('company_id') or ''),
            str(state.get('current_room') or ''))


def _delivery_state():
    from streamlit.runtime.scriptrunner import get_script_run_ctx

    ctx = get_script_run_ctx(suppress_warning=True)
    if ctx is None:
        raise PermissionError('다운로드 세션을 확인하지 못했습니다.')
    # The deferred file callback runs outside the script thread.
    return lambda: ctx.session_state.filtered_state


def _source_frame(state, table_key):
    for store in ('sims_export_tables', '__sims_export_tables_by_key'):
        full = (state.get(store) or {}).get(table_key)
        if isinstance(full, pd.DataFrame):
            return full
    return None


def revoke_prepared_orders(state):
    for key in list(state):
        if str(key).startswith('__sims_download_bytes::order_erp::'):
            state.pop(key, None)


def render_order_erp_export(frame, meta, *, action, table_key, key_suffix, source_status):
    if action not in {'발주 계산', '병원발주계산'}:
        return
    ss = st.session_state
    cache_key = f'__sims_download_bytes::order_erp::{key_suffix}'
    if meta.get('hospital_parent_only'):
        ss.pop(cache_key, None)
        st.caption('ERP 발주등록 대상 0건 · 실제 배분 없음')
        return
    if (source_status not in {'full', 'complete_display'} or not isinstance(frame, pd.DataFrame)
            or len(frame) != meta.get('row_count_total')):
        ss.pop(cache_key, None)
        st.caption('ERP 발주등록: 전체 원본을 확인한 뒤 다시 준비하세요.')
        return
    from app.ui.chat_middleware import _download_source_provenance_matches
    binding = _binding()
    context = dict(zip(('user_id', 'company_id', 'room_id'), binding),
                   action=action, table_key=table_key)
    provenance = ss.get('__sims_export_table_provenance_by_key', {}).get(table_key)
    original = _source_frame(ss, table_key)
    if (not all(context.values()) or not isinstance(provenance, dict) or
            original is not frame or
            any(str(provenance.get(k) or '') != v for k, v in context.items()) or
            provenance.get('rows') != len(frame) or
            tuple(provenance.get('columns') or ()) != tuple(str(c) for c in frame) or
            not _download_source_provenance_matches(provenance, context, candidate_rows=len(frame),
                candidate_columns=tuple(str(c) for c in frame))[0]):
        ss.pop(cache_key, None)
        st.caption('ERP 발주등록: 회사·사용자·채팅방에 연결된 원본을 확인하세요.')
        return
    try:
        projected = export.project_orders(frame, company_id=int(context['company_id']),
            hospital=action == '병원발주계산', target=meta.get('erp_order_export_target'))
    except ValueError as exc:
        ss.pop(cache_key, None)
        st.warning(str(exc))
        return
    st.caption(f'ERP 발주등록 대상 {len(projected):,}건 · 발주처 {projected["발주처코드"].nunique():,}개')
    if projected.empty:
        ss.pop(cache_key, None)
        return
    try:
        erp_export_source(meta)
    except ValueError as exc:
        ss.pop(cache_key, None)
        st.caption(str(exc))
        return
    expected_scope = dict(meta.get('order_query_scope') or {})
    token = meta.get(TOKEN)
    revision = meta.get('quantity_edit_revision', 0)
    basis = meta.get('actual_vendor_basis')
    signature = hashlib.sha256(json.dumps([export.EXPORT_FORMAT, context, expected_scope, token,
        revision, basis, projected.to_dict('records')],
        ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    cached = ss.get(cache_key)
    if (not isinstance(cached, dict) or cached.get('signature') != signature
            or cached.get('scope') != expected_scope
            or cached.get('delivered')
            or time.monotonic() - cached.get('prepared_at', 0) > 60):
        ss.pop(cache_key, None)
        cached = None
    st.caption('전체 파일과 발주처별 파일은 같은 주문입니다. 둘 중 한 방식으로 한 번만 등록하세요.')
    if cached is None and not st.button('미입고 확인 및 ERP 등록자료 준비', key=f'order_erp_prepare::{key_suffix}'):
        return

    def check_current():
        if _binding() != binding:
            raise PermissionError
        if (_source_frame(ss, table_key) is not original
                or ss.get('__sims_export_table_provenance_by_key', {}).get(table_key) is not provenance
                or meta.get('quantity_edit_revision', 0) != revision or meta.get('actual_vendor_basis') != basis
                or meta.get(TOKEN) != token or meta.get('order_query_scope') != expected_scope):
            raise ValueError('발주 원본 또는 수정수량이 변경되었습니다. 현재 자료로 다시 준비하세요.')
        erp_export_source(meta)

    try:
        scope = query_scope('IO_READ', expected=expected_scope, export=True)
        if scope != expected_scope or str(scope['company_id']) != context['company_id'] or str(scope['user_id']) != context['user_id']:
            raise PermissionError
        check_current()
        if cached is None:
            verify_erp_open_orders(meta, projected)
            check_current()
            artifact = export.build_download(projected, hospital=action == '병원발주계산')
            if query_scope('IO_READ', expected=scope, export=True) != scope:
                raise PermissionError
            check_current()
            cached = dict(signature=signature, scope=scope, artifact=artifact,
                          prepared_at=time.monotonic(), delivery_lock=Lock())
        read_delivery_state = _delivery_state()
        artifact = cached['artifact']
        source_pin = dict(meta)

        def deliver():
            from app.services.external_api_session import STATE_KEY
            from app.ui import ssai_login as login

            with cached['delivery_lock']:
                live = read_delivery_state()
                if (_binding(live) != binding or live.get(login.SESSION_COMPANY_PICK_MODE)
                        or not {'IO_READ', 'EXPORT_EXCEL'}.issubset(live.get(login.SESSION_AUTH_PERMISSIONS) or ())
                        or (live.get(STATE_KEY) or {}).get('epoch') != expected_scope.get('epoch')
                        or live.get(cache_key) is not cached or cached.get('delivered')
                        or time.monotonic() - cached['prepared_at'] > 60
                        or _source_frame(live, table_key) is not original
                        or live.get('__sims_export_table_provenance_by_key', {}).get(table_key) is not provenance
                        or meta.get('quantity_edit_revision', 0) != revision or meta.get('actual_vendor_basis') != basis):
                    raise PermissionError('현재 발주표 또는 다운로드 권한이 변경되었습니다. 다시 준비하세요.')
                erp_export_source(source_pin, state=live, owner=binding)
                cached['delivered'] = True
                return artifact.data

        ss[cache_key] = cached
        st.download_button('ERP 발주등록 Excel 다운로드', data=deliver,
            file_name=artifact.filename, mime=artifact.mime, key=f'order_erp_file::{key_suffix}',
            on_click='ignore')
    except PermissionError:
        ss.pop(cache_key, None)
        st.warning('현재 회사·사용자·다운로드 권한을 확인하세요.')
    except OpenOrdersChanged as exc:
        ss.pop(cache_key, None)
        try:
            if query_scope('IO_READ', expected=expected_scope, export=True) != expected_scope:
                raise PermissionError
            check_current()
        except Exception:
            st.warning('현재 원본 또는 권한을 확인할 수 없어 등록자료를 제공하지 않습니다.')
            return
        st.warning(str(exc))
        st.dataframe(exc.products[:50], hide_index=True)
        if len(exc.products) > 50:
            st.caption('변경 제품 중 처음 50개를 표시합니다.')
    except ValueError as exc:
        ss.pop(cache_key, None)
        st.warning(str(exc))
    except ScriptControlException:
        ss.pop(cache_key, None)
        raise
    except Exception as exc:
        ss.pop(cache_key, None)
        logging.getLogger('ssai').error('[order.erp_export] preparation_failed error_class=%s', type(exc).__name__)
        st.error('ERP 발주등록 Excel 준비에 실패했습니다. 원본과 권한을 확인하세요.')
