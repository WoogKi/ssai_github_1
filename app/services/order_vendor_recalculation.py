"""Session-bound reassembly using the original product and source authorities."""
import time
from datetime import date
from uuid import uuid4

import pandas as pd

CACHE = '__order_vendor_recalculation'
TOKEN = 'order_vendor_recalculation_token'
SCOPE = 'order_query_scope'
LATEST = '__order_erp_latest_calculation'


def _quantity_signature(frame, identity):
    columns = [*identity, '실제 발주수량']
    if not set(columns).issubset(frame):
        return None
    plain = pd.DataFrame(frame, copy=False)
    return frozenset(plain.loc[:, columns].itertuples(index=False, name=None))


def _has_quantity_edits(frame, entry):
    initial = entry.get('initial_quantities')
    if initial is None:
        return True
    from app.services.order_calculation_service import ROW_KEY
    from app.services.hospital_order_calculation_service import ALLOCATION_KEY
    identity = ALLOCATION_KEY if entry['allocations'] is not None else ROW_KEY
    return _quantity_signature(frame, identity) != initial


def quantity_reset_required(frame, meta):
    import streamlit as st
    entry = st.session_state.get(CACHE, {}).get(session_token(meta))
    return bool(entry and entry['owner'] == _owner() and _has_quantity_edits(frame, entry))


def bind_table(meta, provenance):
    """재계산 원본은 최초 게시한 세션의 표 한 개에만 연결한다."""
    import streamlit as st
    entry = st.session_state.get(CACHE, {}).get(meta.get(TOKEN))
    owner = tuple(str(provenance.get(k) or '') for k in ('user_id', 'company_id', 'room_id'))
    if (entry and entry['owner'] == owner and all(owner) and meta.get(SCOPE)
            and meta[SCOPE] == entry['query_scope'] and provenance.get('table_key')):
        entry.setdefault('table_key', provenance['table_key'])


def session_token(meta, *, state=None, owner=None):
    import streamlit as st
    state = st.session_state if state is None else state
    if meta.get(TOKEN):
        bound = state.get(CACHE, {}).get(meta[TOKEN], {}).get('table_key')
        if bound and bound != meta.get('table_key'):
            return None
        return meta[TOKEN]
    key = meta.get('table_key')
    if key and meta.get(SCOPE):
        owner = _owner() if owner is None else owner
        for token, entry in state.get(CACHE, {}).items():
            if (entry.get('table_key') == key and entry['owner'] == owner and
                    entry['query_scope'] == meta[SCOPE] and time.monotonic() - entry['created'] <= 1200):
                return token
    return None


def capture_query_scope():
    from streamlit.runtime.scriptrunner import get_script_run_ctx
    if get_script_run_ctx(suppress_warning=True) is None:
        return None
    from app.services.erp_table_query_service import query_scope
    return query_scope('IO_READ')


def verify_query_scope(scope):
    if scope is not None:
        from app.services.erp_table_query_service import query_scope
        query_scope('IO_READ', expected=scope)


def _owner():
    import streamlit as st
    from app.ui.ssai_login import get_current_user, get_selected_company
    user, company = get_current_user(), get_selected_company()
    return (str(getattr(user, 'user_id', '') or ''), str((company or {}).get('company_id') or ''),
            str(st.session_state.get('current_room') or ''))


def remember(payload, sources, *, allocations=None, selected=(), references=None, derived_from=None):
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
    from app.services.hospital_order_calculation_service import ALLOCATION_KEY, REFERENCE_ATTR
    identity = ALLOCATION_KEY if allocations is not None else ROW_KEY
    frame = payload['df']
    parents = pd.DataFrame(frame.attrs.get(REFERENCE_ATTR) or []) if allocations is not None else frame
    row_keys = frozenset(frame.loc[:, list(identity)].itertuples(index=False, name=None)) if set(identity).issubset(frame) else frozenset()
    cache[token] = dict(owner=owner, created=now, sources=sources, allocations=allocations,
                        selected=tuple(selected), params=dict(payload['params']), row_keys=row_keys,
                        initial_quantities=_quantity_signature(frame, identity),
                        query_scope=dict(payload['meta'].get(SCOPE) or {}),
                        products=frozenset(parents.get('제품코드', ())),
                        allocation_products=frozenset(frame.get('제품코드', ())))
    from app.services.order_procurement_policy import VERSION
    cache[token]['policy_runtime_version'] = VERSION
    cache[token]['references'] = references or {}
    payload['meta']['order_reference_counts'] = {name: len(rows) for name, rows in (references or {}).items()}
    payload['meta'][TOKEN] = token
    if derived_from is None or st.session_state.get(LATEST) == derived_from:
        st.session_state[LATEST] = token


def erp_export_source(meta, *, state=None, owner=None):
    """Use only the current authorized calculation, not restored historical bytes."""
    import streamlit as st
    from app.services.business_calendar_service import kst_today
    state = st.session_state if state is None else state
    owner = _owner() if owner is None else owner
    token = session_token(meta, state=state, owner=owner)
    entry = state.get(CACHE, {}).get(token)
    if (not meta.get('table_key') or meta['table_key'] != state.get('__sims_current_table_source_key')
            or not token or token != state.get(LATEST) or not entry or entry['owner'] != owner
            or not meta.get(SCOPE) or entry['query_scope'] != meta[SCOPE]
            or not entry.get('table_key') or entry['table_key'] != meta.get('table_key')):
        raise ValueError('이전 발주 계산 자료입니다. 일반 조회자료는 보존되며, ERP 등록용 파일은 다시 계산한 뒤 준비하세요.')
    evidence = entry['sources'].get('erp_order_recheck')
    if not evidence or evidence[2] is None or time.monotonic() - evidence[0] > 1200:
        raise ValueError('미입고 확인 자료가 없거나 만료됐습니다. 다시 계산한 뒤 등록용 파일을 준비하세요.')
    if entry['sources'].get('input_order_date') != kst_today().isoformat():
        raise ValueError('오늘을 발주일로 조회한 결과에서만 ERP 등록용 파일을 준비할 수 있습니다.')
    return evidence


class OpenOrdersChanged(ValueError):
    def __init__(self, products):
        super().__init__(f'계산 이후 ERP 미입고가 달라진 제품 {len(products):,}개가 있습니다. 다시 계산하세요.')
        self.products = products


def verify_erp_open_orders(meta, projected):
    from app.db.mssql_client import get_current_company_id, read_only_request
    from app.services.rddbc170_rddbc180_order_service import get_expected_inbound_product_totals

    _, params, old = erp_export_source(meta)
    company = int(meta[SCOPE]['company_id'])
    if get_current_company_id() != company or int(params.get('company_id') or 0) != company:
        raise PermissionError('조회 회사가 변경되었습니다.')
    products = sorted(set(projected['제품코드']))
    if not products or not set(products).issubset(params['pending_product_code_list']):
        raise ValueError('등록용 제품이 최초 미입고 조회 범위와 다릅니다.')
    with read_only_request(timeout_seconds=120):
        fresh = get_expected_inbound_product_totals({**params, 'pending_product_code_list': products})
    current = fresh.attrs.get('erp_order_open_guard')
    if current is None or get_current_company_id() != company:
        raise ValueError('현재 ERP 미입고 상태를 확인하지 못했습니다. 등록용 파일을 제공하지 않습니다.')
    empty = (0, 0, 0)
    if any(old.get(product, empty)[2] or current.get(product, empty)[2] for product in products):
        raise ValueError('미입고 전표의 재고위치가 모호합니다. 등록용 파일을 제공하지 않습니다.')
    changed = [product for product in products if old.get(product, empty) != current.get(product, empty)]
    if changed:
        details = []
        for product, rows in projected.loc[projected['제품코드'].isin(changed)].groupby('제품코드', sort=True):
            before, after = old.get(product, empty), current.get(product, empty)
            details.append({
                '제품코드': product, '제품명': rows['제품명'].iloc[0] if '제품명' in rows else '',
                '기존 미입고(전체 적용처)': before[1], '최신 미입고(전체 적용처)': after[1],
                '실제 발주수량': int(rows['수량'].sum()) if '수량' in rows else None,
                '확인 사유': '정상 미입고수량 변경' if before[1] != after[1] else '정상 미입고 전표행수 변경',
            })
        raise OpenOrdersChanged(details)


def hospital_zero_references(meta, window, *, name='hospital_zero'):
    import streamlit as st
    token = meta.get(TOKEN)
    entry = st.session_state.get(CACHE, {}).get(token)
    if (name not in {'hospital_zero', 'excluded'} or not entry or entry['owner'] != _owner() or not meta.get(SCOPE)
            or entry['query_scope'] != meta[SCOPE] or time.monotonic() - entry['created'] > 1200):
        raise PermissionError('병원발주 참고표 원본이 만료되었거나 회사·권한이 달라졌습니다. 다시 조회하세요.')
    verify_query_scope(meta[SCOPE])
    frame = entry['references'].get(name)
    if not isinstance(frame, pd.DataFrame) or '회사' not in frame or not frame['회사'].eq(int(entry['owner'][1])).all():
        raise PermissionError('현재 회사의 참고표 원본을 확인할 수 없습니다.')
    from app.services.snapshot_product_information_service import project_product_information_frame_for_viewer
    return project_product_information_frame_for_viewer(frame.iloc[window])


def reference_frame(meta, full, name, window):
    """Resolve only for the exact session owner, query scope and original main table."""
    import streamlit as st
    from app.services.order_calculation_service import ROW_KEY
    from app.services.hospital_order_calculation_service import ALLOCATION_KEY
    from app.services.snapshot_product_information_service import project_product_information_frame_for_viewer
    entry = st.session_state.get(CACHE, {}).get(session_token(meta))
    if (not entry or entry['owner'] != _owner() or not meta.get(SCOPE)
            or meta[SCOPE] != entry['query_scope'] or time.monotonic() - entry['created'] > 1200):
        raise ValueError('참고표 원본이 만료되었거나 조회 범위가 달라졌습니다. 다시 조회하세요.')
    verify_query_scope(meta[SCOPE])
    identity = ALLOCATION_KEY if entry['allocations'] is not None else ROW_KEY
    full = pd.DataFrame(full, copy=False)
    if (not set(identity).issubset(full) or len(full) != len(entry['row_keys']) or
            frozenset(full.loc[:, list(identity)].itertuples(index=False, name=None)) != entry['row_keys']):
        raise ValueError('현재 표와 최초 조회 범위가 달라 참고표를 표시하지 않았습니다.')
    frame = entry.get('references', {}).get(name)
    if not isinstance(frame, pd.DataFrame) or '회사' not in frame:
        raise ValueError('최초 조회의 참고표 원본을 확인할 수 없습니다. 다시 조회하세요.')
    if not frame['회사'].eq(int(entry['owner'][1])).all():
        raise PermissionError('참고표 회사가 일치하지 않습니다.')
    return project_product_information_frame_for_viewer(frame.iloc[window])


def _change_counts(before, after):
    old = before.set_index('제품코드', verify_integrity=True)
    new = after.set_index('제품코드', verify_integrity=True).loc[old.index]
    counts = {}
    for field, label in (('발주처코드', '발주처'), ('발주단위', '단위'), ('발주단가', '단가'),
                         ('추천 발주수량', '추천수량')):
        a, b = old[field], new[field]
        equal = (a.isna() & b.isna()) | a.eq(b).fillna(False)
        counts[label] = int((~equal).sum())
    return counts


def recalculate(frame, meta, basis, *, confirmed_edits=False):
    import streamlit as st
    from app.services import order_calculation_service as base
    from app.services import hospital_order_calculation_service as hospital
    from app.services.erp_table_query_service import query_scope
    if meta.get('hospital_manual_only'):
        raise ValueError('기본 적용처 수동입력 표의 발주처를 변경하려면 새로 계산하세요.')
    if basis not in ('대표매입처', '제품등록 발주처'):
        raise ValueError('발주처 적용기준을 확인하세요.')
    if not isinstance(meta.get(SCOPE), dict) or not meta[SCOPE]:
        raise PermissionError('조회 당시 권한 범위를 확인할 수 없습니다. 새로 조회하세요.')
    scope = query_scope('IO_READ', expected=meta[SCOPE])
    source_token = session_token(meta)
    entry = st.session_state.get(CACHE, {}).get(source_token)
    from app.services.order_procurement_policy import VERSION
    if entry and entry.get('policy_runtime_version') != VERSION:
        raise ValueError('업무정책 변경 전의 발주 원본입니다. 새로 조회하세요.')
    if (not entry or entry['owner'] != _owner() or time.monotonic() - entry['created'] > 1200
            or str(scope['company_id']) != entry['owner'][1] or str(scope['user_id']) != entry['owner'][0]):
        raise ValueError('발주 계산 원본이 만료되었거나 소유자가 변경되었습니다. 새로 조회하세요.')
    if entry.get('query_scope') != scope:
        raise PermissionError('조회 당시 권한 범위가 원본과 다릅니다. 새로 조회하세요.')
    if not isinstance(frame, pd.DataFrame) or frame.empty or not frame['회사'].eq(int(scope['company_id'])).all():
        raise ValueError('현재 회사의 발주 원본을 확인하세요.')
    parents = pd.DataFrame(frame.attrs[hospital.REFERENCE_ATTR]) if entry['allocations'] is not None else frame
    if entry['allocations'] is not None:
        current_products = frozenset(frame['제품코드'])
        if current_products != entry.get('allocation_products'):
            parents = parents.loc[parents['제품코드'].isin(frame['제품코드'])].copy()
    products = set(parents['제품코드'])
    if not products or not products.issubset(entry.get('products', ())):
        raise PermissionError('조회 당시 제품 범위를 벗어나 발주처를 변경하지 않았습니다.')
    if basis == (entry['params'].get('actual_vendor_basis') or '대표매입처'):
        raise ValueError('이미 적용된 발주처 기준입니다. 편집 수량을 유지했습니다.')
    edited = _has_quantity_edits(frame, entry)
    if edited and not confirmed_edits:
        raise ValueError('편집 수량 초기화와 단위 재계산을 확인하세요.')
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
    result = base.get_order_calculation_result(params, source_loader=lambda q: sources, parent_references={})
    if result.get('meta', {}).get('result_status') != 'success':
        raise ValueError('발주처 변경 결과를 확인하지 못했습니다. 이전 결과를 유지합니다.')
    updated = result['df']
    if set(updated['제품코드']) != products:
        raise ValueError('발주처 변경 중 제품 범위가 달라졌습니다. 이전 결과를 유지합니다.')
    changes = _change_counts(parents, updated)
    result['params'] = {**entry['params'], 'actual_vendor_basis': basis}
    mode = result['params'].get('query_mode') or (meta.get('order_header_metrics') or {}).get('query_mode')
    if mode:
        result['meta']['order_header_metrics']['query_mode'] = mode
        result['meta']['query_summary'] = result['meta']['query_summary'].replace(' | 조회구분 전체 |', f' | 조회구분 {mode} |', 1)
    references = entry.get('references', {}) if products == entry['products'] else {}
    if 'review' in references:
        result['meta']['order_filter_diagnostics']['review_reference_count'] = len(references['review'])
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
                                    price_book=data.get('price_book'), manual_defaults=data.get('manual_defaults', False),
                                    manual_price_book=sources.get('price_book'),
                                    **{k: data[k] for k in ('master', 'sales', 'orders', 'contracts')})
        updated.attrs[hospital.REFERENCE_ATTR] = result['df'].to_dict('records')
        updated.attrs[hospital.ORIGINAL_ATTR] = updated.to_dict('records')
        updated.attrs['order_calculation_presentation'] = True
        updated.attrs['order_query_conditions'] = {**frame.attrs.get('order_query_conditions', {}),
            **result['df'].attrs.get('order_query_conditions', {}), '실제 발주처 적용기준': basis}
        result.update(action=hospital.ACTION, table=hospital.TABLE)
        result['meta'].update(hospital_order_calculation=True, order_calculation_editable=False,
                              allocation_selected=bool(entry['selected']), parent_product_count=len(products),
                              order_display_conditions=dict(meta.get('order_display_conditions') or {}),
                              parent_review_count=int(result['df']['계산상태'].eq('수요/재고 사용자확인').sum()),
                              positive_parent_count=int(result['df']['추천 발주수량'].gt(0).sum()),
                              positive_allocation_count=int(updated['실제 발주수량'].gt(0).sum()),
                              allocation_policy=hospital.SCOPED_POLICY if entry['selected'] else hospital.POLICY,
                              allocation_quantity=str(sum(updated.get('실제 발주수량', ()))),
                              unallocated_quantity=str(sum(updated.attrs.get(hospital.UNALLOCATED_ATTR, {}).values())))
    shown = updated.head(300).copy() if entry['allocations'] is not None else result['df_display']
    result.update(df=updated, df_display=shown, records=shown.to_dict('records'), columns=list(shown))
    result['meta'].update(order_query_scope=scope, source_call_count=source_calls, row_count_total=len(updated),
                          row_count=len(shown), download_row_count=len(updated), full_source_row_count=len(updated),
                          full_source_ready=True, actual_vendor_basis=basis)
    result['meta']['vendor_change_counts'] = changes
    result['title'] = result['action'] + ' - 발주처 변경 적용'
    reset = ' 편집 수량은 새 추천으로 초기화했습니다.' if edited else ''
    result['message'] = result['data'] = (f'실제 발주처: {basis}. 조회 제품 {len(products):,}개 유지.'
        f'{reset} 수요·재고·미입고 재조회 0회, 추가 배분 계약단가 확인 {source_calls}회.')
    if allocation_sources is not None:
        result['meta']['summary_md'] = result['meta']['llm_summary_md'] = (
            result['message'] + f" 실제 배분 {len(updated):,}행. 합계는 배분행만 포함합니다.")
    query_scope('IO_READ', expected=scope)
    if _owner() != entry['owner']:
        raise PermissionError('대화방 또는 사용자가 변경되었습니다.')
    remember(result, sources, allocations=allocation_sources, selected=entry['selected'],
             references=references, derived_from=source_token)
    return result
