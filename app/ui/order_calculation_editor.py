"""Chat-owned actual-quantity editing, without queries or Panel promotion."""

from decimal import Decimal, InvalidOperation
import logging
import pandas as pd
from pandas.io.formats.style import Styler
import streamlit as st

from app.services.order_calculation_contract import amounts_for_row, order_stock_risk
from app.services.order_calculation_service import ROW_KEY, _order_reason, decimal_or_none
from app.ui.sims_table_display import (
    _format_numeric_null_columns_for_display,
    _format_numeric_display_value,
    _infer_width_px,
    _make_column_config,
    is_sims_numeric_display_col,
    prepare_sims_table_display_df,
)


_ORDER_VIEW_LABELS = {
    "출고빈도등급": "출고빈도등급", "추세판정": "추세", "계산 발주수량": "계산수량",
    "추천 발주수량": "추천수량", "실제 발주수량": "발주수량", "입고예정수량": "입고예정",
    "재고수량": "현재재고", "당월 정상출고수량": "당월출고",
    "최근3개월평균": "최근3개월", "이전3개월평균": "이전3개월",
}
_ORDER_VIEW_WIDTHS = {
    "제품코드": 82, "제품명": 230, "규격": 100, "발주처": 155,
    "출고빈도등급": 112, "추세판정": 105, "발주단위": 88,
    "계산 발주수량": 100, "추천 발주수량": 100, "실제 발주수량": 104,
    "입고예정수량": 92, "재고수량": 92, "당월 정상출고수량": 92,
}
_PAGE_SIZE = 300
_ORDER_AFTER_OUTBOUND = ("발주단가", "발주금액(부가세포함)", "계산상태")
_ORDER_QUANTITY_COLORS = {
    "계산 발주수량": "#edf3fb",
    "추천 발주수량": "#e8f4ee",
    "실제 발주수량": "#d8f0e2",
}
_ORDER_STOCK_COLOR = "#f5f3e8"
_ORDER_STOCK_COLUMNS = ("입고예정수량", "재고수량", "당월 정상출고수량")


def _select_order_page(row_count: int, page_key: str) -> tuple[int, int]:
    page_count = max(1, (row_count + _PAGE_SIZE - 1) // _PAGE_SIZE)
    state = st.session_state
    state[page_key] = min(max(int(state.get(page_key, 1)), 1), page_count)
    if page_count > 1:
        page = st.selectbox(
            "페이지", range(1, page_count + 1), key=page_key,
            format_func=lambda number: f"{number} / {page_count}",
            width=120,
        )
        return page, page_count
    return 1, page_count


def _order_table_display_config(source: pd.DataFrame, *, editing: bool, business_view=False, hospital=False, meta=None) -> tuple[pd.DataFrame, dict, int]:
    from app.ui.order_calculation_presentation import (
        LABELS, INTERNAL_NUMERIC_COLUMNS, boolean_column,
        boolean_text, explanation, PERCENT_COLUMNS, display_columns, field_help, numeric_text,
    )
    original = source
    risk_rows = original.attrs.get('_order_stock_risks')
    if risk_rows is None and '수량조정단위' in original:
        risk_rows = [order_stock_risks(row) for row in original.to_dict('records')]
    if business_view:
        source = source.loc[:, display_columns(source.columns, hospital=hospital)].copy()
    view = prepare_sims_table_display_df(source, action_name="발주 계산")
    if "발주단위" in view:
        units = view["발주단위"].replace("", pd.NA)
        numeric_units = pd.to_numeric(units, errors="coerce")
        view["발주단위"] = (
            numeric_units if numeric_units.notna().sum() == units.notna().sum()
            else units.astype("string").fillna("")
        )
    forecast_column = "월 기준 예상수량"
    if forecast_column in view:
        numeric = pd.to_numeric(view[forecast_column], errors="coerce")
        if numeric.notna().sum() == view[forecast_column].notna().sum():
            view[forecast_column] = numeric.round(2)
    formatted = set()
    if not editing:
        view, formatted = _format_numeric_null_columns_for_display(view)
    if forecast_column in view and view[forecast_column].isna().any():
        view[forecast_column] = view[forecast_column].map(
            lambda value: _format_numeric_display_value(value, "decimal2")
        ).astype("string")
        formatted.add(forecast_column)
    config = {}
    dates = original['발주일자'].dropna() if '발주일자' in original else ()
    reference = next(iter(dates), None)
    for column in view.columns:
        numeric = is_sims_numeric_display_col(source, column) or column in INTERNAL_NUMERIC_COLUMNS or column in PERCENT_COLUMNS or column in ('월 기준 예상수량', '안전재고 기준수량', '발주단위')
        if boolean_column(source[column]):
            numeric = False
            view[column] = source[column].map(boolean_text).astype('string')
            formatted.add(column)
        if numeric and column != '실제 발주수량':
            view[column] = source[column].map(lambda value: numeric_text(column, value)).astype('string')
            formatted.add(column)
        if column == '발주단위':
            missing_unit = source[column].isna() | source[column].eq('').fillna(False)
            if hospital and '제품코드' in source:
                missing_unit &= source['제품코드'].notna() & source['제품코드'].ne('')
            view.loc[missing_unit, column] = '미확정'
        if column in ('발주사유/계산근거', '조달주의', '발주단위 근거'):
            view[column] = view[column].map(explanation)
        if column == '조달주의' and risk_rows:
            view[column] = [' / '.join(filter(None, (explanation(value) if isinstance(value, str) else '', reason)))
                            for value, (_, _, reason) in zip(source[column], risk_rows)]
        width = _ORDER_VIEW_WIDTHS.get(column)
        if width is None:
            width = _infer_width_px(view, column)
        cell = _make_column_config(
            view, column, width=width, pinned=column in {"제품코드", "제품명", "규격", "발주처", "배분 재고적용처"},
            force_text=column in formatted, align_numbers=True,
        )
        cell["label"] = LABELS.get(column, column)
        cell['help'] = field_help(column, meta, reference)
        if numeric:
            cell['alignment'] = 'right'
        if editing and column == "계산 발주수량" and cell.get("type_config", {}).get("type") == "number":
            cell["type_config"]["format"] = "%,.2f"
        if column == "월 기준 예상수량":
            if cell.get("type_config", {}).get("type") == "number":
                cell["type_config"]["format"] = "%,.2f"
            cell["alignment"] = "right"
        if column == "발주단위":
            cell["alignment"] = "right"
        config[column] = cell
    view.attrs['_order_numeric_columns'] = tuple(c for c in view if config[c].get('alignment') == 'right')
    view.attrs['_order_negative_rows'] = {c: [number is not None and number < 0
        for number in source[c].map(decimal_or_none)] for c in view.attrs['_order_numeric_columns']}
    view.attrs['_order_stock_risks'] = risk_rows or ()
    if '계산상태' in original:
        review = original['계산상태'].eq('수요/재고 사용자확인')
        for column in ('추천 발주수량', '실제 발주수량'):
            if column in view:
                view.loc[review & original[column].isna(), column] = (
                    '0' if isinstance(view[column].dtype, pd.StringDtype) else 0)
    if {'추천 발주수량', '실제 발주수량'}.issubset(original):
        recommended = pd.to_numeric(original['추천 발주수량'], errors='coerce')
        actual = pd.to_numeric(original['실제 발주수량'], errors='coerce')
        warning = recommended.notna() & actual.notna() & recommended.ne(actual)
        if '단기수요 판단근거' in original:
            warning |= original['단기수요 판단근거'].fillna('').ne('')
        view.attrs['_order_demand_warning'] = warning.fillna(False).tolist()
    if '발주처' in view and '발주처코드' in original and '제품등록 발주처코드' in original:
        actual = original['발주처코드'].fillna('').astype(str).str.strip()
        registered = original['제품등록 발주처코드'].fillna('').astype(str).str.strip()
        view.attrs['_order_vendor_colors'] = ['#dc2626' if not code else '#2563eb' if code != master else ''
                                              for code, master in zip(actual, registered)]
    height = min(520, max(170, 32 * (len(view) + 1) + 42))
    return view, config, height


def order_stock_risks(row, *, actual=None):
    recommended = order_stock_risk(row, row.get('추천 발주수량'))
    raw, rec = (decimal_or_none(row.get(c)) for c in ('계산 발주수량', '추천 발주수량'))
    current = order_stock_risk(row, row.get('실제 발주수량') if actual is None else actual) if (
        raw is not None and rec is not None and rec > raw
    ) else (False, '')
    reason = ' / '.join(dict.fromkeys(filter(None, (recommended[1], current[1]))))
    return recommended[0], current[0], reason


def _order_display_columns(columns: list[str]) -> list[str]:
    from app.ui.order_calculation_presentation import display_columns
    return display_columns(columns)


def _order_readonly_styles(view: pd.DataFrame, *, editing: bool) -> pd.DataFrame:
    styles = pd.DataFrame("", index=view.index, columns=view.columns)
    readonly = [column for column in view if not (editing and column == "실제 발주수량")]
    for column in ("제품코드", "제품명", "규격"):
        if column in view:
            styles[column] += "color:#1f2937;"
    band_columns = [column for column in readonly if column not in _ORDER_QUANTITY_COLORS and column not in _ORDER_STOCK_COLUMNS]
    if band_columns and len(view) > 5:
        styles.loc[[i % 10 >= 5 for i in range(len(view))], band_columns] += "background-color:#F0F2F5;"
    for column, color in _ORDER_QUANTITY_COLORS.items():
        if column in view and (not editing or column != "실제 발주수량"):
            styles[column] += f"background-color:{color};"
    for column in _ORDER_STOCK_COLUMNS:
        if column in view:
            styles[column] += f"background-color:{_ORDER_STOCK_COLOR};"
    risk_rows = view.attrs.get('_order_stock_risks', ())
    if risk_rows:
        for column, mask in (
            ('추천 발주수량', [r[0] for r in risk_rows]),
            ('실제 발주수량', [r[1] for r in risk_rows]),
            ('조달주의', [r[0] or r[1] for r in risk_rows]),
        ):
            if column in styles:
                styles.loc[mask, column] += "background-color:#fed7aa;"
    if '_order_demand_warning' in view.attrs:
        for column in ('추천 발주수량', '조달주의'):
            if column in styles:
                styles.loc[view.attrs['_order_demand_warning'], column] += "background-color:#fff1a8;"
    for column in readonly:
        if column in view.attrs.get('_order_numeric_columns', ()) or is_sims_numeric_display_col(view, column):
            if column in view.attrs.get('_order_negative_rows', {}):
                negative = pd.Series(view.attrs['_order_negative_rows'][column], index=view.index)
            else:
                negative = pd.to_numeric(view[column].astype('string').str.replace(',', '').str.rstrip('%'), errors="coerce").lt(0).fillna(False)
            styles.loc[negative, column] += "color:#dc2626;"
    if '발주처' in styles:
        for index, color in zip(styles.index, view.attrs.get('_order_vendor_colors', ())):
            if color:
                styles.loc[index, '발주처'] += f'color:{color};'
    if '발주단위' in styles:
        styles.loc[view['발주단위'].eq('미확정').fillna(False), '발주단위'] += 'color:#dc2626;'
    if "추세판정" in view:
        trend = view["추세판정"].astype("string").str.strip()
        styles.loc[trend.eq("증가").fillna(False), "추세판정"] += "color:#2563eb;"
        styles.loc[trend.isin(("유지", "감소")), "추세판정"] += "color:#dc2626;"
    return styles


def _style_order_table(view: pd.DataFrame, *, editing: bool) -> Styler:
    return view.style.apply(_order_readonly_styles, axis=None, editing=editing)


def _log_order_table_render(*, path: str, mode: str, renderer: str, page: int, page_count: int,
                            full: pd.DataFrame, visible: pd.DataFrame, editable: bool) -> None:
    logging.getLogger("ssai").info(
        "[order_calculation.table_render] render_path=%s mode=%s renderer=%s page=%s page_count=%s rows_on_page=%s full_rows=%s cols=%s editable=%s",
        path, mode, renderer, page, page_count, len(visible), len(full), len(visible.columns), editable,
    )


def apply_actual_edits(full: pd.DataFrame, visible: pd.DataFrame, changes: dict) -> pd.DataFrame:
    if not changes:
        return full
    result = full
    if result.duplicated(list(ROW_KEY)).any():
        raise ValueError("수정행 식별 key가 중복됩니다.")
    for position, change in changes.items():
        if set(change) - {"실제 발주수량"}:
            raise ValueError("실제 발주수량만 수정할 수 있습니다.")
        if not 0 <= int(position) < len(visible):
            raise ValueError("수정행 범위를 확인하세요.")
        source = visible.iloc[int(position)]
        mask = pd.Series(True, index=result.index)
        for key in ROW_KEY:
            mask &= result[key].eq(source[key])
        if mask.sum() != 1:
            raise ValueError("수정행을 원본에서 식별할 수 없습니다.")
        if source.get('발주대상') is False or source.get('계산상태') == '발주대상 제외':
            raise ValueError('취급 근거로 제외된 제품입니다. 제품을 직접 지정하여 새로 조회하세요.')
        if decimal_or_none(source["추천 발주수량"]) is None:
            raise ValueError("수요/재고 근거를 먼저 확인하세요.")
        try:
            value = Decimal(str(change["실제 발주수량"]).strip())
        except (InvalidOperation, KeyError) as exc:
            raise ValueError("실제 발주수량을 숫자로 입력하세요.") from exc
        if decimal_or_none(result.loc[mask, "실제 발주수량"].iloc[0]) == value:
            continue
        calculated = amounts_for_row(value, source)
        if result is full:
            result = full.copy()
        result.loc[mask, "실제 발주수량"] = value
        result.loc[mask, "추천대비수정수량"] = value - decimal_or_none(source["추천 발주수량"])
        for column, amount in calculated.items():
            result.loc[mask, column] = amount
        edited = result.loc[mask].iloc[0]
        result.loc[mask, "발주사유/계산근거"] = _order_reason(
            edited, int(edited.get("적용 horizon 영업일수") or 0), user_edit=True,
        )
    return result


def authorize_order_edit(action, meta):
    from app.services.erp_table_query_service import allow_result

    if not allow_result(action, meta):
        raise PermissionError("현재 회사·사용자 및 발주 수량 수정 권한을 확인할 수 없어 적용하지 않았습니다.")


def invalidate_order_edit_outputs(state, key, download_uid):
    for cache_key in list(state.get("__sims_table_render_cache", {})):
        if str(cache_key).startswith(key + ":"):
            state["__sims_table_render_cache"].pop(cache_key, None)
    for prefix in ("__sims_download_ready::", "__sims_download_bytes::", "__sims_download_bytes::order_erp::"):
        state.pop(prefix + download_uid, None)


def sync_order_edit_history(item, meta):
    """Update the bound room's copies, not a transient renderer copy or another room."""
    from app.ui.chat_middleware import _get_current_room_from_session

    room = _get_current_room_from_session()
    message_id = item.get("id")
    if not message_id or not isinstance(room, dict) or str(room.get("id") or "") != meta.get("source_room_id"):
        return
    state = st.session_state
    channels = [room.get(key, ()) for key in ("messages", "history", "sims_messages", "gen_messages")]
    channels.extend(state.get(key, ()) for key in ("__chat_history", "__chat_pending_items"))
    for channel in channels:
        for entry in channel or ():
            previous = entry.get("meta") or {} if isinstance(entry, dict) else {}
            if (isinstance(entry, dict) and entry.get("id") == message_id
                    and previous.get("order_query_scope") == meta.get("order_query_scope")
                    and previous.get("table_key") == meta.get("table_key")):
                entry["meta"] = dict(meta)


def render_actual_quantity_editor(item: dict, meta: dict, *, download_uid: str):
    ss = st.session_state
    key = str(meta.get("table_key") or item.get("table_key") or "")
    if not key:
        return
    from app.db.mssql_client import get_current_company_id
    full = ss.get("sims_export_tables", {}).get(key)
    if not isinstance(full, pd.DataFrame):
        full = ss.get("__sims_export_tables_by_key", {}).get(key)
    if not isinstance(full, pd.DataFrame) or '회사' not in full:
        return
    if not full["회사"].eq(get_current_company_id()).all():
        return
    from app.ui.order_calculation_presentation import render_order_toolbar
    from app.ui.hospital_order_calculation_display import render_bound_references
    page_key = f"order_page::{key}"
    if full.empty:
        if meta.get('order_reference_counts'):
            st.caption('추천 발주수량이 양수인 제품이 없습니다.')
            render_bound_references(full, page_key, meta)
            return True
        return
    page, page_count = render_order_toolbar(item, meta, full, len(full), page_key)
    # The editor reads the current page, not the full frame's export attrs.
    visible = pd.DataFrame(full, copy=False).iloc[(page - 1) * _PAGE_SIZE:page * _PAGE_SIZE]
    existing_display = ss.get("sims_tables", {}).get(key)
    display_columns = list(existing_display.columns) if isinstance(existing_display, pd.DataFrame) else list(full.columns)
    widget_reset_key = f"order_edit_reset::{key}::{page}"
    widget_key = f"order_actual::{key}::{page}::{ss.get(widget_reset_key, 0)}"
    display_source = visible.copy()
    raw = pd.to_numeric(display_source['계산 발주수량'], errors='coerce')
    display_source.loc[raw.le(0), '계산 발주수량'] = None
    render_path = str(ss.get("__sims_table_render_path") or "chat")
    is_current = ss.get("__sims_current_table_source_key") == key
    if not is_current:
        view, column_config, height = _order_table_display_config(display_source, editing=False, business_view=True, meta=meta)
        _log_order_table_render(path=render_path, mode="view", renderer="st.dataframe", page=page,
                                page_count=page_count, full=full, visible=view, editable=False)
        st.dataframe(_style_order_table(view, editing=False), hide_index=True, width="stretch", height=height,
                     column_config=column_config)
        render_bound_references(full, page_key, meta)
        return True
    editor, column_config, height = _order_table_display_config(display_source, editing=True, business_view=True, meta=meta)
    editor["실제 발주수량"] = pd.array([
        0 if (v is None or pd.isna(v)) and status == '수요/재고 사용자확인'
        else None if v is None or pd.isna(v) else int(v)
        for v, status in zip(visible["실제 발주수량"], visible.get("계산상태", ['']*len(visible)))], dtype="Int64")
    actual_config = column_config.get("실제 발주수량") or {}
    column_config["실제 발주수량"] = st.column_config.NumberColumn(
        "실제 발주수량", min_value=0, step=1, format="%,.0f",
        width=actual_config.get("width"), pinned=actual_config.get("pinned"), alignment="right",
        help=actual_config.get('help'))

    def commit():
        state = ss.get(widget_key, {})
        try:
            if ss.get("__sims_current_table_source_key") != key or not full["회사"].eq(get_current_company_id()).all():
                raise ValueError("회사가 변경되었거나 현재표 소유권이 바뀌어 수정을 적용하지 않았습니다.")
            current = ss.get("sims_export_tables", {}).get(key)
            if not isinstance(current, pd.DataFrame) or not current["회사"].eq(get_current_company_id()).all():
                raise ValueError("현재 회사의 발주계산 원본을 확인할 수 없습니다.")
            updated = apply_actual_edits(current, visible, state.get("edited_rows", {}))
            if updated is not current:
                authorize_order_edit("발주 계산", meta)
        except (ValueError, PermissionError) as exc:
            ss[f"order_edit_error::{key}"] = str(exc)
            ss[widget_reset_key] = int(ss.get(widget_reset_key, 0)) + 1
            return
        ss.pop(f"order_edit_error::{key}", None)
        if updated is current:
            return
        invalidate_order_edit_outputs(ss, key, download_uid)
        display = updated.head(_PAGE_SIZE).loc[:, display_columns].copy()
        for store in ("sims_export_tables", "__sims_export_tables_by_key"):
            ss.setdefault(store, {})[key] = updated
        ss.setdefault("sims_tables", {})[key] = display
        item.update(df=updated, df_display=display, records=display.to_dict("records"))
        if isinstance(item.get("data"), pd.DataFrame):
            item["data"] = display
        meta["quantity_edit_revision"] = int(meta.get("quantity_edit_revision", 0)) + 1
        meta['actual_quantity_total'] = str(updated['실제 발주수량'].sum())
        item["meta"] = meta
        sync_order_edit_history(item, meta)
        from app.ui.chat_middleware import _build_sims_context_from_result
        _build_sims_context_from_result(item, "발주 계산", dict(item.get("params") or {}), updated)
        logging.getLogger("ssai").info("[order_calculation.edit] company_id=%s table_key=%s edited_rows=%s revision=%s",
            get_current_company_id(), key, len(state.get("edited_rows", {})), meta["quantity_edit_revision"])

    _log_order_table_render(path=render_path, mode="edit", renderer="st.data_editor", page=page,
                            page_count=page_count, full=full, visible=editor, editable=True)
    st.data_editor(_style_order_table(editor, editing=True), key=widget_key, on_change=commit, hide_index=True,
        placeholder=" ",
        disabled=[c for c in editor if c != "실제 발주수량"], column_config=column_config,
        num_rows="fixed", height=height, width="stretch")
    error = ss.get(f"order_edit_error::{key}")
    if error:
        st.error(error)
    render_bound_references(full, page_key, meta)
    return True
