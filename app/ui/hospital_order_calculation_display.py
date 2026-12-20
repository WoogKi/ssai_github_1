"""Reference rows are presentation only; exports/current-table contain allocations."""

import logging
import time
from decimal import Decimal

import pandas as pd

from app.services import hospital_order_calculation_service as service
from app.services.order_calculation_service import ROW_KEY
from app.services.order_calculation_contract import amounts_for_row
from app.ui.order_calculation_editor import (
    _PAGE_SIZE, _order_table_display_config, _select_order_page, _style_order_table, order_stock_risks,
    authorize_order_edit, invalidate_order_edit_outputs, sync_order_edit_history,
)


def build_display(parents: pd.DataFrame, allocations: pd.DataFrame, *, max_rows=300,
                  with_mapping=False, include_review=False, include_unallocated=False, actual_totals=None):
    # Group operations propagate attrs. The full parent reference must not be
    # deep-copied once per product; this local, read-only view contains values only.
    allocations = pd.DataFrame(allocations, copy=False)
    extra = ["배분 재고적용처", "지난달매출수량", "이번달발주수량", "현재발주수량", "배분 단가", "배분 단가출처",
             "잔여배정수량", "선택외 잔여배정", "배분정책"]
    columns = list(parents.rename(columns={"재고적용처": "원계산 재고적용처"}).columns)
    position = columns.index("실제 발주수량") + 1
    columns[position:position] = extra
    if len(columns) != len(set(columns)):
        raise service.AllocationError("병원 표의 표시 컬럼 키가 중복되었습니다.")
    children = {}
    for child in allocations.to_dict('records'):
        children.setdefault(tuple(child[k] for k in ROW_KEY), []).append(child)
    rows = []
    row_keys = []
    risks = []
    visible_parents = parents
    if not include_unallocated and not include_review:
        visible_parents = parents.loc[parents['제품코드'].isin(allocations['제품코드'])]
    for parent in visible_parents.to_dict('records'):
        key = tuple(parent[k] for k in ROW_KEY)
        if key not in children:
            if include_unallocated or (include_review and parent.get('계산상태') == '수요/재고 사용자확인'):
                rows.append({**parent, '원계산 재고적용처': parent.get('재고적용처')})
                row_keys.append(None)
                risks.append(order_stock_risks(parent, actual=Decimal(0)))
            continue
        row = {**parent, '원계산 재고적용처': parent.get('재고적용처')}
        rows.append(row)
        row_keys.append(None)
        rec_risk, actual_risk, reason = order_stock_risks(parent, actual=(
            actual_totals.get(key, Decimal(0)) if actual_totals is not None
            else sum((child['실제 발주수량'] for child in children[key]), Decimal(0))))
        risks.append((rec_risk, False, reason))
        if len(rows) >= max_rows:
            break
        for child in children[key]:
            rows.append({'실제 발주수량': child['실제 발주수량'],
                         '발주처': child['발주처'], '발주처코드': child['발주처코드'],
                         '제품등록 발주처코드': child.get('제품등록 발주처코드', parent.get('제품등록 발주처코드')),
                         '배분 재고적용처': child['배분 재고적용처'],
                         '지난달매출수량': child['지난달매출수량'],
                         '이번달발주수량': child['이번달발주수량'],
                         '현재발주수량': child['현재발주수량'],
                         **{c: child.get(c) for c in ('잔여배정수량', '선택외 잔여배정', '배분정책')},
                         '발주단가': child['발주단가'],
                         **{c: child.get(c) for c in ('발주공급가액', '발주세액', '발주금액(부가세포함)')},
                         '배분 단가': child['발주단가'], '배분 단가출처': child['단가출처']})
            row_keys.append(tuple(child[column] for column in service.ALLOCATION_KEY))
            risks.append((False, actual_risk and child['실제 발주수량'] > 0, reason))
            if len(rows) >= max_rows:
                break
        if len(rows) >= max_rows:
            break
    shown = pd.DataFrame(rows).reindex(columns=columns)
    shown.attrs['_order_stock_risks'] = risks
    return (shown, row_keys) if with_mapping else shown


def apply_allocation_edits(full: pd.DataFrame, row_keys: list, changes: dict, *, selected: bool) -> pd.DataFrame:
    if not changes:
        return full
    work = pd.DataFrame(full, copy=False)
    if work.duplicated(list(service.ALLOCATION_KEY)).any():
        raise ValueError('병원 배분행 식별키가 중복되었습니다.')
    parents = {service._text(row['제품코드']): service._quantity(row['실제 발주수량'], nonnegative=True)
               for row in full.attrs.get(service.REFERENCE_ATTR, [])
               if row['실제 발주수량'] is not None}
    if not parents:
        raise ValueError('부모 발주수량 원본을 확인할 수 없습니다.')
    pending = []
    manual_products = set()
    for position, change in changes.items():
        if set(change) != {'실제 발주수량'} or not 0 <= int(position) < len(row_keys):
            raise ValueError('실제 배분수량만 수정할 수 있습니다.')
        key = row_keys[int(position)]
        if key is None:
            raise ValueError('제품 부모 참고행은 수정할 수 없습니다.')
        mask = pd.Series(True, index=work.index)
        for column, value in zip(service.ALLOCATION_KEY, key):
            mask &= work[column].eq(value)
        if mask.sum() != 1:
            raise ValueError('병원 배분행을 원본에서 유일하게 찾지 못했습니다.')
        row = work.loc[mask].iloc[0]
        product = service._text(row['제품코드'])
        code = service._text(row['배분 재고적용처코드'])
        if row['단가출처'] == '과거 기발주 참고' or row['실제 발주수량'] == 0 and row['현재발주수량'] < 0:
            raise ValueError('기발주 전용 참고행은 수정할 수 없습니다.')
        manual_flag = row.get(service.MANUAL_RESIDUAL)
        manual = (not selected and code == service.RESIDUAL_STOCK_APPLY_CODE
                  and pd.notna(manual_flag) and bool(manual_flag))
        if not selected and code == service.RESIDUAL_STOCK_APPLY_CODE and not manual:
            raise ValueError('기본 잔여처 수량은 다른 병원 수량의 변경에 따라 자동 조정됩니다.')
        value = service._quantity(change['실제 발주수량'], nonnegative=True)
        if selected and value > max(Decimal(0), service._quantity(row['현재발주수량'])):
            raise ValueError('선택 그룹의 추가 발주 필요수량을 초과할 수 없습니다.')
        if value == service._quantity(row['실제 발주수량'], nonnegative=True):
            continue
        if manual:
            manual_products.add(product)
        pending.append((mask, value, row['발주단가'], product))
    if not pending:
        return full
    result = pd.DataFrame(work, copy=True)
    original_attrs = full.attrs.copy()
    original_attrs[service.UNALLOCATED_ATTR] = dict(full.attrs.get(service.UNALLOCATED_ATTR, {}))
    touched = set()
    for mask, value, price, product in pending:
        result.loc[mask, '실제 발주수량'] = value
        for column, amount in amounts_for_row(value, result.loc[mask].iloc[0]).items():
            result.loc[mask, column] = amount
        touched.add(product)
    for product in touched:
        mask = result['제품코드'].map(service._text).eq(product)
        allocated = sum((service._quantity(value, nonnegative=True)
                         for value in result.loc[mask, '실제 발주수량']), Decimal(0))
        if selected:
            if allocated > parents[product]:
                raise ValueError('선택 그룹 배분 합계가 부모 발주수량을 초과합니다.')
            original_attrs.setdefault(service.UNALLOCATED_ATTR, {})[product] = parents[product] - allocated
        elif product in manual_products:
            if mask.sum() != 1:
                raise ValueError('수동 입력은 기본 적용처 배분 1행에서만 가능합니다.')
            parents[product] = allocated
            result.loc[mask, '잔여배정수량'] = allocated
        else:
            residual_mask = mask & result['배분 재고적용처코드'].eq(service.RESIDUAL_STOCK_APPLY_CODE)
            old_residual = (service._quantity(result.loc[residual_mask, '실제 발주수량'].iloc[0], nonnegative=True)
                            if residual_mask.any() else Decimal(0))
            new_residual = old_residual + parents[product] - allocated
            if new_residual < 0:
                raise ValueError('기본 잔여처 수량이 부족하여 다른 병원 수량을 임의 변경하지 않았습니다.')
            if not residual_mask.any() and new_residual > 0:
                template = original_attrs.get(service.RESIDUAL_TEMPLATES_ATTR, {}).get(product)
                if template is None:
                    raise ValueError('기본 잔여처의 원계산 단가를 확인할 수 없습니다.')
                result = pd.concat([result, pd.DataFrame([{**template, '실제 발주수량': new_residual}])], ignore_index=True)
                residual_mask = result['제품코드'].map(service._text).eq(product) & result['배분 재고적용처코드'].eq(service.RESIDUAL_STOCK_APPLY_CODE)
            if residual_mask.any():
                result.loc[residual_mask, '실제 발주수량'] = new_residual
                result.loc[residual_mask, '잔여배정수량'] = new_residual
                for column, amount in amounts_for_row(new_residual, result.loc[residual_mask].iloc[0]).items():
                    result.loc[residual_mask, column] = amount
    if result.equals(work):
        return full
    if selected:
        remaining = original_attrs[service.UNALLOCATED_ATTR]
        original_attrs[service.REFERENCE_ATTR] = [
            {**row, '미배분수량': remaining[code]} if (code := service._text(row['제품코드'])) in touched else row
            for row in full.attrs[service.REFERENCE_ATTR]]
    elif manual_products:
        def update_parent(row):
            product = service._text(row['제품코드'])
            if product not in manual_products:
                return row
            value = parents[product]
            return {**row, '실제 발주수량': value,
                    '추천대비수정수량': value - service._quantity(row['추천 발주수량']),
                    **amounts_for_row(value, row)}

        original_attrs[service.REFERENCE_ATTR] = [update_parent(row) for row in full.attrs[service.REFERENCE_ATTR]]
    result.attrs = original_attrs
    return result


def render_reference_table(frame, label, key, meta, *, hospital=True, record_count=None):
    import streamlit as st
    panel = st.expander(label, expanded=False, key=key, on_change='rerun')
    if not panel.open:
        return
    with panel:
        from app.ui.order_calculation_presentation import render_help, display_columns
        total = len(frame) if record_count is None else record_count
        page, count = _select_order_page(total, key + '::page')
        window = slice((page - 1) * _PAGE_SIZE, page * _PAGE_SIZE)
        if callable(frame):
            try:
                source = frame(window)
            except (ValueError, PermissionError) as exc:
                st.warning(str(exc))
                return
        else:
            source = frame.iloc[window]
        columns = display_columns(source.columns, hospital=hospital)
        render_help(meta, columns, hospital=hospital)
        view, config, height = _order_table_display_config(source, editing=False, business_view=True, hospital=hospital, meta=meta)
        st.dataframe(_style_order_table(view, editing=False), column_config=config,
                     height=height, hide_index=True, width='content', placeholder='')
        st.caption(f'{page} / {count}페이지 · 전체 {total:,}개 / 현재 {len(view):,}개. 참고행은 실제 발주 합계에 포함되지 않습니다.')


def render_bound_references(full, key, meta):
    from app.services.order_vendor_recalculation import reference_frame
    for name, label in (('review', '추천수량 없는 사용자확인'), ('excluded', '재고위치 제외 제품')):
        count = (meta.get('order_reference_counts') or {}).get(name, 0)
        if count:
            if meta.get('vendor_change_counts'):
                label = '최초 조회 기준 · ' + label
            render_reference_table(lambda window, n=name: reference_frame(meta, full, n, window),
                                   f'{label} {count:,}건', key + '::reference::' + name, meta,
                                   hospital=bool(meta.get('hospital_order_calculation')), record_count=count)


def render_hospital_order_table(item: dict, meta: dict, *, download_uid: str = '') -> bool:
    import streamlit as st
    from app.db.mssql_client import get_current_company_id
    from app.services.snapshot_product_information_service import project_product_information_frame_for_viewer

    started = time.perf_counter()
    log = logging.getLogger('ssai')
    log.info('[hospital.table] start')
    key = str(meta.get('table_key') or item.get('table_key') or '')
    ss = st.session_state
    full = ss.get('sims_export_tables', {}).get(key)
    records = (full.attrs.get(service.REFERENCE_ATTR) or []) if isinstance(full, pd.DataFrame) else []
    full = pd.DataFrame(full, copy=False) if isinstance(full, pd.DataFrame) else full
    company = get_current_company_id()
    if meta.get('hospital_parent_only'):
        if (company is None or not isinstance(full, pd.DataFrame) or full.empty or
                '회사' not in full or not full['회사'].eq(company).all()):
            st.warning('현재 회사의 병원발주 계산 원본이 없습니다. 다시 조회하세요.')
            return True
        from app.ui.order_calculation_presentation import render_order_toolbar
        page_key = f'hospital_parent::{company}::{key}'
        page, pages = render_order_toolbar(item, meta, full, len(full), page_key, vendor_controls=False)
        source = project_product_information_frame_for_viewer(full.iloc[(page - 1) * _PAGE_SIZE : page * _PAGE_SIZE])
        view, config, height = _order_table_display_config(source, editing=False, business_view=True,
                                                          hospital=True, meta=meta)
        st.dataframe(_style_order_table(view, editing=False), column_config=config, height=height,
                     hide_index=True, width='content', placeholder='')
        st.caption(f'{page} / {pages}페이지 · 부모 계산 {len(full):,}개 · 실제 배분 0행')
        render_bound_references(full, page_key, meta)
        return True
    if (company is None or not isinstance(full, pd.DataFrame) or not records or
            '회사' not in full or not full['회사'].eq(company).all()
            or any(row.get('회사') != company for row in records)):
        st.warning('현재 회사의 병원발주계산 표시 원본이 없습니다. 다시 조회하세요.')
        return True
    from app.ui.order_calculation_presentation import render_order_toolbar
    original = ss.get('sims_export_tables', {}).get(key)
    room = str(meta.get('room_id') or item.get('room_id') or '')
    message = str(item.get('id') or meta.get('message_id') or '')
    page_key = f'hospital_page::{company}::{room}::{key}::{message}'
    allocated_codes = set(full['제품코드'])
    standalone = [r for r in records if r['제품코드'] not in allocated_codes
                  and r.get('발주대상') is not False and
                  (r.get('계산상태') in ('수요/재고 사용자확인', '실제수량 확인') or
                   (r.get('계산상태') == '발주해당' and
                    (service.base.decimal_or_none(r.get('추천 발주수량')) or 0) > 0))]
    page, page_count = render_order_toolbar(item, meta, original, len(full) + len(standalone), page_key,
                                           vendor_controls=not meta.get('hospital_manual_only'))
    start, stop = (page - 1) * _PAGE_SIZE, page * _PAGE_SIZE
    visible = full.iloc[start:stop]
    visible_codes = set(visible['제품코드'])
    standalone_page = standalone[max(0, start-len(full)):max(0, stop-len(full))]
    page_records = [r for r in records if r['제품코드'] in visible_codes] + standalone_page
    parents = project_product_information_frame_for_viewer(
        pd.DataFrame.from_records(page_records, columns=None if page_records else list(records[0])))
    actual_totals = full.loc[full['제품코드'].isin(visible_codes)].groupby(
        list(ROW_KEY), sort=False, dropna=False)['실제 발주수량'].sum().to_dict()
    source, row_keys = build_display(parents, visible, max_rows=len(parents) + len(visible),
                                     with_mapping=True, actual_totals=actual_totals, include_unallocated=True)
    reference_rows = pd.Series([key is None for key in row_keys], index=source.index)
    allocated_refs = reference_rows & source['제품코드'].isin(visible_codes)
    for idx, row in source.loc[allocated_refs].iterrows():
        source.at[idx, '실제 발주수량'] = actual_totals.get(tuple(row[k] for k in ROW_KEY), Decimal(0))
    for column in ('발주공급가액', '발주세액', '발주금액(부가세포함)'):
        if column in source:
            source.loc[reference_rows, column] = None
    source.loc[reference_rows, '제품명'] = source.loc[reference_rows, '제품명'].map(lambda name: '[참고] ' + str(name))
    is_current = ss.get('__sims_current_table_source_key') == key
    view, config, height = _order_table_display_config(source, editing=is_current, business_view=True, hospital=True, meta=meta)
    # Use live parent totals for the warning, but never show them as a second editable allocation.
    view.loc[allocated_refs, '실제 발주수량'] = None
    source.loc[allocated_refs, '실제 발주수량'] = None
    prepared = time.perf_counter()
    log.info('[hospital.table] prepared allocation_rows=%s page=%s page_count=%s page_allocations=%s display_rows=%s seconds=%.3f',
             len(full), page, page_count, len(visible), len(view), prepared - started)
    if is_current:
        view['실제 발주수량'] = pd.array([
            0 if key_ref is None and status in ('수요/재고 사용자확인', '실제수량 확인')
            else None if value is None or pd.isna(value) else int(value)
            for key_ref, status, value in zip(row_keys, source.get('계산상태', [''] * len(source)),
                                               source['실제 발주수량'])], dtype='Int64')
        actual_config = config.get('실제 발주수량') or {}
        config['실제 발주수량'] = st.column_config.NumberColumn(
            '실제 발주수량', min_value=0, step=1, format='%,.0f',
            width=actual_config.get('width'), alignment='right',
            help=actual_config.get('help'))
        widget_key = (f'hospital_actual::{company}::{room}::{key}::{message}::{page}::'
                      f"{meta.get('editor_widget_revision', 0)}")

        def commit():
            try:
                if ss.get('__sims_current_table_source_key') != key or get_current_company_id() != company:
                    raise ValueError('회사 또는 현재표가 변경되어 수정을 적용하지 않았습니다.')
                current = ss.get('sims_export_tables', {}).get(key)
                if not isinstance(current, pd.DataFrame) or not pd.DataFrame(current, copy=False)['회사'].eq(company).all():
                    raise ValueError('현재 회사의 병원 배분 원본을 확인할 수 없습니다.')
                updated = apply_allocation_edits(
                    current, row_keys, ss.get(widget_key, {}).get('edited_rows', {}),
                    selected=bool(meta.get('allocation_selected')))
                if updated is not current:
                    authorize_order_edit(service.ACTION, meta)
            except (ValueError, PermissionError, service.AllocationError) as exc:
                ss[f'hospital_edit_error::{key}'] = str(exc)
                meta['editor_widget_revision'] = int(meta.get('editor_widget_revision', 0)) + 1
                item['meta'] = meta
                return
            ss.pop(f'hospital_edit_error::{key}', None)
            if updated is current:
                return
            invalidate_order_edit_outputs(ss, key, download_uid)
            plain = pd.DataFrame(updated, copy=False)
            display = plain.head(_PAGE_SIZE).copy()
            for store in ('sims_export_tables', '__sims_export_tables_by_key'):
                ss.setdefault(store, {})[key] = updated
            ss.setdefault('sims_tables', {})[key] = display
            item.update(df=updated, df_display=display, records=display.to_dict('records'))
            total = sum(plain['실제 발주수량'], Decimal(0))
            unallocated = sum(updated.attrs.get(service.UNALLOCATED_ATTR, {}).values(), Decimal(0))
            meta['allocation_quantity'] = str(total)
            meta['positive_allocation_count'] = int(plain['실제 발주수량'].gt(0).sum())
            meta['unallocated_quantity'] = str(unallocated)
            meta['row_count_total'] = len(updated)
            meta['download_row_count'] = len(updated)
            meta['quantity_edit_revision'] = int(meta.get('quantity_edit_revision', 0)) + 1
            if len(updated) != len(current):
                meta['editor_widget_revision'] = int(meta.get('editor_widget_revision', 0)) + 1
            scope = (meta.get('order_display_conditions') or {}).get('stock_application', '전체')
            product_label = '전월 매출 제품' if meta.get('allocation_selected') else '배분 대상 제품'
            meta['summary_md'] = (f'병원발주계산: 재고적용처 {scope} / '
                                  f'{product_label} {meta.get("parent_product_count", 0):,}개 / '
                                  f'{service.allocation_row_summary(plain)} / 전체 배분수량 {total:,} / '
                                  f'미배분수량 {unallocated:,}. ERP에 등록되지 않았습니다.')
            meta['llm_summary_md'] = meta['summary_md']
            item.update(meta=meta, data=meta['summary_md'], message=meta['summary_md'])
            sync_order_edit_history(item, meta)
            from app.ui.chat_middleware import _build_sims_context_from_result
            _build_sims_context_from_result({**item, 'df': plain}, service.ACTION,
                                            dict(item.get('params') or {}), plain)
            log.info('[hospital.edit] company_id=%s table_key=%s revision=%s',
                     company, key, meta['quantity_edit_revision'])

        st.data_editor(_style_order_table(view, editing=True), key=widget_key,
                       on_change=commit, hide_index=True, placeholder=' ',
                       disabled=[column for column in view if column != '실제 발주수량'],
                       column_config=config, num_rows='fixed', height=height, width='content')
        error = ss.get(f'hospital_edit_error::{key}')
        if error:
            st.error(error)
    else:
        st.dataframe(_style_order_table(view, editing=False), hide_index=True, width='content',
                     height=height, column_config=config, placeholder='')
    log.info('[hospital.table] submitted seconds=%.3f total_seconds=%.3f',
             time.perf_counter() - prepared, time.perf_counter() - started)
    from app.ui.order_calculation_presentation import quantity_text
    st.caption(f"{page} / {page_count}페이지 · 실제 배분 합계 {quantity_text(meta.get('allocation_quantity'))} / "
               f"미배분 {quantity_text(meta.get('unallocated_quantity', '0'))} / "
               f"전체 배분 {len(full):,}행 / 현재 배분 {len(visible):,}행 / "
               f"참고 포함 화면 {len(view):,}행. Excel 실제배분·CSV·현재표는 전체 배분행 기준.")
    groups = {'review': [], 'no_order': [], 'excluded': []}
    for row in records:
        if row.get('발주대상') is False:
            groups['excluded'].append(row)
        elif row.get('계산상태') in ('수요/재고 사용자확인', '실제수량 확인'):
            continue
        elif row.get('실제 발주수량') == 0:
            groups['no_order'].append(row)
    for name, label in (('review', '사용자 확인 제품'), ('no_order', '발주 불필요 제품'), ('excluded', '발주대상 제외 제품')):
        rows = groups[name]
        if rows:
            render_reference_table(lambda window, entries=rows: project_product_information_frame_for_viewer(
                pd.DataFrame.from_records(entries[window])), f'{label} {len(rows):,}개', page_key + '::' + name,
                meta, record_count=len(rows))
    render_bound_references(original, page_key, meta)
    return True


def write_hospital_excel_if_any(writer, frame, *, sanitize, format_sheet) -> bool:
    if not isinstance(frame, pd.DataFrame) or service.REFERENCE_ATTR not in frame.attrs:
        return False
    from app.services.snapshot_product_information_service import project_product_information_frame_for_viewer

    company = service._company(service.get_current_company_id())
    conditions = dict(frame.attrs.get('order_query_conditions') or {})
    parents = pd.DataFrame(frame.attrs[service.REFERENCE_ATTR])
    frame = pd.DataFrame(frame, copy=False)
    if (parents.empty or not parents['회사'].eq(company).all() or
            not frame['회사'].eq(company).all() or
            frame['배분정책'].nunique() != 1 or
            not frame['배분정책'].isin((service.POLICY, service.SCOPED_POLICY)).all()):
        raise service.AllocationError('병원발주계산 Excel 회사/정책을 확인해야 합니다.')
    parents = project_product_information_frame_for_viewer(parents)
    reference = build_display(parents, frame, max_rows=len(parents) + len(frame),
                              include_review=True, include_unallocated=True)
    parent_rows = reference['제품코드'].notna()
    # Reference totals must not double SUM(actual quantity) in the sample layout.
    reference.loc[parent_rows, '실제 발주수량'] = reference.loc[parent_rows, '실제 발주수량'].map(
        lambda value: '참고: 사용자 확인' if value is None or pd.isna(value) else f'참고: {value:,}')
    from app.ui.order_calculation_presentation import display_columns
    context_columns = [key for key in display_columns(parents.columns, hospital=True) if key not in frame]
    business = frame.merge(parents.loc[:, list(ROW_KEY) + context_columns], on=list(ROW_KEY),
                           how='left', validate='many_to_one', sort=False)
    for name, source in (('실제배분', business.loc[:, display_columns(business.columns, hospital=True)]),
                         ('참고표_합계제외', reference.loc[:, display_columns(reference.columns, hospital=True)]),
                         ('내부_실제배분', frame), ('내부_참고원본', reference)):
        source = source.copy()
        source.attrs['order_calculation_presentation'] = True
        source.attrs['order_calculation_internal_sheet'] = name.startswith('내부_')
        exported = sanitize(source)
        exported.to_excel(writer, index=False, sheet_name=name)
        format_sheet(writer, exported, name)
    from app.ui.order_calculation_presentation import write_query_conditions
    write_query_conditions(writer, conditions=conditions)
    return True
