"""Session-bound reassembly using the original product and source authorities."""
import time
from datetime import date
from uuid import uuid4

import pandas as pd

CACHE = '__order_vendor_recalculation'
TOKEN = 'order_vendor_recalculation_token'


def _owner():
    import streamlit as st
    from app.ui.ssai_login import get_current_user, get_selected_company
    user, company = get_current_user(), get_selected_company()
    return (str(getattr(user, 'user_id', '') or ''), str((company or {}).get('company_id') or ''),
            str(st.session_state.get('current_room') or ''))


def remember(payload, sources, *, allocations=None, selected=()):
    from streamlit.runtime.scriptrunner import get_script_run_ctx
    if get_script_run_ctx(suppress_warning=True) is None:
        return
    import streamlit as st
    owner = _owner()
    if not all(owner) or str(payload.get('meta', {}).get('company_id')) != owner[1]:
        return
    now = time.monotonic()
    cache = st.session_state.setdefault(CACHE, {})
    for key in tuple(cache):
        if cache[key]['owner'] != owner or now - cache[key]['created'] > 1200:
            cache.pop(key)
    while len(cache) >= 4:
        cache.pop(next(iter(cache)))
    token = uuid4().hex
    from app.services.order_calculation_service import ROW_KEY
    from app.services.hospital_order_calculation_service import ALLOCATION_KEY
    identity = ALLOCATION_KEY if allocations is not None else ROW_KEY
    frame = payload['df']
    row_keys = frozenset(frame.loc[:, list(identity)].itertuples(index=False, name=None)) if set(identity).issubset(frame) else frozenset()
    cache[token] = dict(owner=owner, created=now, sources=sources, allocations=allocations,
                        selected=tuple(selected), params=dict(payload['params']), row_keys=row_keys)
    payload['meta'][TOKEN] = token


def recalculate(frame, meta, basis, *, confirmed_edits=False):
    import streamlit as st
    from app.services import order_calculation_service as base
    from app.services import hospital_order_calculation_service as hospital
    from app.services.erp_table_query_service import query_scope
    if basis not in ('대표매입처', '제품등록 발주처'):
        raise ValueError('발주처 적용기준을 확인하세요.')
    if not isinstance(meta.get('query_scope'), dict) or not meta['query_scope']:
        raise PermissionError('조회 당시 권한 범위를 확인할 수 없습니다. 새로 조회하세요.')
    scope = query_scope('IO_READ', expected=meta['query_scope'])
    entry = st.session_state.get(CACHE, {}).get(meta.get(TOKEN))
    if (not entry or entry['owner'] != _owner() or time.monotonic() - entry['created'] > 1200
            or str(scope['company_id']) != entry['owner'][1] or str(scope['user_id']) != entry['owner'][0]):
        raise ValueError('발주 계산 원본이 만료되었거나 소유자가 변경되었습니다. 새로 조회하세요.')
    if not isinstance(frame, pd.DataFrame) or frame.empty or not frame['회사'].eq(int(scope['company_id'])).all():
        raise ValueError('현재 회사의 발주 원본을 확인하세요.')
    if not confirmed_edits:
        raise ValueError('편집 수량 초기화와 단위 재계산을 확인하세요.')
    parents = pd.DataFrame(frame.attrs[hospital.REFERENCE_ATTR]) if entry['allocations'] is not None else frame
    if entry['allocations'] is not None:
        current_keys = frozenset(frame.loc[:, list(hospital.ALLOCATION_KEY)].itertuples(index=False, name=None))
        if current_keys != entry.get('row_keys', current_keys):
            parents = parents.loc[parents['제품코드'].isin(frame['제품코드'])].copy()
    products = set(parents['제품코드'])
    sources = dict(entry['sources'])
    sources['base'] = sources['base'].loc[sources['base']['제품코드'].isin(products)].copy()
    if set(sources['base']['제품코드']) != products:
        raise ValueError('조회 제품 원본이 달라 발주처를 변경하지 않았습니다.')
    identities = base._index(sources['suppliers'], 'product_code')
    for row in sources['base'].to_dict('records'):
        authority = identities.get(row['제품코드'], {})
        code, name = base.vendor_identity(row, authority, registered=basis == '제품등록 발주처')
        if not code or not name:
            raise ValueError('선택 기준의 발주처 코드·명칭이 불명확한 제품이 있습니다. 임의 대체하지 않았습니다.')
    params = {**entry['params'], 'actual_vendor_basis': basis, 'query_mode': '전체', 'only_needed': False}
    result = base.get_order_calculation_result(params, source_loader=lambda q: sources)
    if result.get('meta', {}).get('result_status') != 'success':
        raise ValueError('발주처 변경 결과를 확인하지 못했습니다. 이전 결과를 유지합니다.')
    updated = result['df']
    if set(updated['제품코드']) != products:
        raise ValueError('발주처 변경 중 제품 범위가 달라졌습니다. 이전 결과를 유지합니다.')
    source_calls = 0
    allocation_sources = entry['allocations']
    if allocation_sources is not None:
        data = entry['allocations']
        # Original allocation facts can include other initially queried products.
        data = {**data, **{k: data[k].loc[data[k]['product'].isin(products)].copy() for k in ('sales', 'orders')}}
        from app.db.mssql_client import read_only_request
        with read_only_request(timeout_seconds=120) as measurement:
            data = hospital.complete_allocation_contracts(data, updated, sources.get('source_params') or params,
                date.fromisoformat(updated['발주일자'].iloc[0]), entry['selected'])
        source_calls = len(measurement['queries'])
        allocation_sources = data
        updated = hospital.allocate(updated, company=int(scope['company_id']), selected=entry['selected'],
                                    **{k: data[k] for k in ('master', 'sales', 'orders', 'contracts')})
        updated.attrs[hospital.REFERENCE_ATTR] = result['df'].to_dict('records')
        updated.attrs[hospital.ORIGINAL_ATTR] = updated.to_dict('records')
        updated.attrs['order_calculation_presentation'] = True
        result.update(action=hospital.ACTION, table=hospital.TABLE)
        result['meta'].update(hospital_order_calculation=True, order_calculation_editable=False,
                              allocation_selected=bool(entry['selected']), parent_product_count=len(products),
                              allocation_policy=hospital.SCOPED_POLICY if entry['selected'] else hospital.POLICY,
                              allocation_quantity=str(sum(updated.get('실제 발주수량', ()))),
                              unallocated_quantity=str(sum(updated.attrs.get(hospital.UNALLOCATED_ATTR, {}).values())))
    shown = updated.head(300).copy() if entry['allocations'] is not None else result['df_display']
    result.update(df=updated, df_display=shown, records=shown.to_dict('records'), columns=list(shown))
    result['meta'].update(query_scope=scope, source_call_count=source_calls, row_count_total=len(updated),
                          row_count=len(shown), download_row_count=len(updated), full_source_row_count=len(updated),
                          full_source_ready=True, actual_vendor_basis=basis)
    result['title'] = result['action'] + ' - 발주처 변경 적용'
    result['message'] = result['data'] = f'실제 발주처: {basis}. 조회 제품 {len(products):,}개 유지. 편집 수량은 새 추천으로 초기화했습니다. 수요·재고·미입고 재조회 0회, 추가 배분 계약단가 확인 {source_calls}회.'
    query_scope('IO_READ', expected=scope)
    if _owner() != entry['owner']:
        raise PermissionError('대화방 또는 사용자가 변경되었습니다.')
    remember(result, sources, allocations=allocation_sources, selected=entry['selected'])
    return result
