"""Use the bound full download source and existing quantity revision for ERP files."""
import hashlib
import json
import logging
import time

import pandas as pd
import streamlit as st

from app.services import order_excel_export as export
from app.services.erp_table_query_service import query_scope
from app.services.order_vendor_recalculation import TOKEN, erp_export_source, verify_erp_open_orders


def render_order_erp_export(frame, meta, *, action, table_key, key_suffix, source_status):
    if action not in {'발주 계산', '병원발주계산'}:
        return
    ss = st.session_state
    cache_key = f'__sims_download_bytes::order_erp::{key_suffix}'
    if (source_status not in {'full', 'complete_display'} or not isinstance(frame, pd.DataFrame)
            or len(frame) != meta.get('row_count_total')):
        ss.pop(cache_key, None)
        st.caption('ERP 발주등록: 전체 원본을 확인한 뒤 다시 준비하세요.')
        return
    from app.ui.chat_middleware import _download_source_provenance_matches
    from app.ui.ssai_login import get_current_user, get_selected_company
    user, company = get_current_user(), get_selected_company()
    room = str(ss.get('current_room') or '')
    context = dict(user_id=str(getattr(user, 'user_id', '') or ''),
                   company_id=str((company or {}).get('company_id') or ''), room_id=room,
                   action=action, table_key=table_key)
    provenance = ss.get('__sims_export_table_provenance_by_key', {}).get(table_key)
    if (not all(context.values()) or not isinstance(provenance, dict) or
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
    signature = hashlib.sha256(json.dumps([export.EXPORT_FORMAT, context, meta.get(TOKEN), projected.to_dict('records')],
        ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    cached = ss.get(cache_key)
    if (not isinstance(cached, dict) or cached.get('signature') != signature
            or time.monotonic() - cached.get('prepared_at', 0) > 60):
        ss.pop(cache_key, None)
        cached = None
    st.caption('전체 파일과 발주처별 파일은 같은 주문입니다. 둘 중 한 방식으로 한 번만 등록하세요.')
    if cached is None and not st.button('미입고 확인 및 ERP 등록자료 준비', key=f'order_erp_prepare::{key_suffix}'):
        return
    try:
        scope = query_scope('IO_READ', expected=meta['order_query_scope'], export=True)
        if str(scope['company_id']) != context['company_id'] or str(scope['user_id']) != context['user_id']:
            raise PermissionError
        if cached is None:
            verify_erp_open_orders(meta, projected)
            artifact = export.build_download(projected, hospital=action == '병원발주계산')
            query_scope('IO_READ', expected=scope, export=True)
            erp_export_source(meta)
            if str(ss.get('current_room') or '') != room:
                raise PermissionError
            cached = dict(signature=signature, scope=scope, artifact=artifact, prepared_at=time.monotonic())
            ss[cache_key] = cached
        if str(ss.get('current_room') or '') != room:
            raise PermissionError
        artifact = cached['artifact']
        st.download_button('ERP 발주등록 Excel 다운로드', data=artifact.data,
            file_name=artifact.filename, mime=artifact.mime, key=f'order_erp_file::{key_suffix}',
            on_click=lambda: ss.pop(cache_key, None))
    except PermissionError:
        ss.pop(cache_key, None)
        st.warning('현재 회사·사용자·다운로드 권한을 확인하세요.')
    except ValueError as exc:
        ss.pop(cache_key, None)
        st.warning(str(exc))
    except Exception as exc:
        ss.pop(cache_key, None)
        logging.getLogger('ssai').error('[order.erp_export] preparation_failed error_class=%s', type(exc).__name__)
        st.error('ERP 발주등록 Excel 준비에 실패했습니다. 원본과 권한을 확인하세요.')
