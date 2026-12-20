"""Run actual Streamlit editor deltas and measure app vs. card reruns without DB."""

from contextlib import ExitStack
from decimal import Decimal as D
import json
from pathlib import Path
from statistics import median
import sys
from time import perf_counter
from unittest import TestCase, main
from unittest.mock import patch

import pandas as pd
from streamlit.proto.WidgetStates_pb2 import WidgetStates
from streamlit.runtime.scriptrunner import RerunData, ScriptRunner, ScriptRunnerEvent
from streamlit.testing.v1 import AppTest, app_test
from streamlit.testing.v1.local_script_runner import LocalScriptRunner, require_widgets_deltas
from streamlit.testing.v1.element_tree import parse_tree_from_messages

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.ui import chat_middleware as chat, order_calculation_editor as editor
from app.services import hospital_order_calculation_service as hospital, order_excel_export as export
from tools.check_hospital_order_calculation import master, totals
from tools.check_hospital_order_manual_default import zero_parents


def fixture(mode):
    base = zero_parents().iloc[[0, 0]].copy().reset_index(drop=True)
    base['제품코드'] = ['00001', '00002']
    base['발주공급가액'] = D(0)
    base['발주세액'] = D(0)
    base['발주금액(부가세포함)'] = D(0)
    pane = mode == 'hospital'
    if pane:
        from app.ui.hospital_order_calculation_display import build_display

        book = {'application_coverage': {(code, '80001') for code in base['제품코드']}}
        with patch('app.services.order_procurement_policy.select_price', return_value=(D(100), 'fixture', {})):
            full = hospital.allocate(base, company=3, master=master(), sales=totals(), orders=totals(),
                                     contracts={}, manual_defaults=True, manual_price_book=book)
        full.attrs[hospital.REFERENCE_ATTR] = base.to_dict('records')
        full.attrs[hospital.ORIGINAL_ATTR] = full.to_dict('records')
        _, mapping = build_display(base, full, with_mapping=True)
        positions = [idx for idx, key in enumerate(mapping) if key is not None]
    else:
        full, positions = base, [0, 1]
        full['안전재고 기준수량'] = D(3)
        full['적용 필요예정수량'] = D(20)
        full['추천대비수정수량'] = D(0)
        full['발주사유/계산근거'] = 'fixture'
    label = '병원발주계산' if pane else '발주 계산'
    meta = dict(table_key='current', action=label, kind='table', company_id=3,
                order_calculation_editable=not pane, hospital_order_calculation=pane,
                hospital_manual_only=pane, allocation_selected=False,
                source_room_id='room', row_count_total=len(full), parent_product_count=len(base))
    item = dict(type='table', action=label, title=label, id='order', meta=meta,
                data=pd.DataFrame(full, copy=False), params={})
    return item, full, positions


APP = """
import streamlit as st
import pandas as pd
from app.ui.chat_middleware import render_sims_chat_item
from tools.check_order_editor_navigation import fixture
st.session_state['qa_app_runs'] = st.session_state.get('qa_app_runs', 0) + 1
st.session_state['__chat_rendered_sims_keys_this_run'] = set()
if 'qa_item' not in st.session_state:
    item, frame, positions = fixture(st.session_state['qa_mode'])
    st.session_state['qa_item'] = item
    st.session_state['qa_positions'] = positions
    st.session_state['current_room'] = 'room'
    st.session_state['__sims_current_table_source_key'] = 'current'
    st.session_state['sims_export_tables'] = {'current': frame}
    st.session_state['sims_tables'] = {'current': pd.DataFrame(frame, copy=False)}
st.text('unrelated chat content')
render_sims_chat_item(st.session_state['qa_item'])
"""


class Navigation(TestCase):
    def exercise(self, mode, *, partial):
        frames, events = [], []
        sent = None
        storage = None

        class SessionRunner(LocalScriptRunner):
            # AppTest normally starts a fresh fragment store for every call.
            def __init__(self, *args, **kwargs):
                nonlocal storage
                super().__init__(*args, **kwargs)
                if storage is None:
                    storage = self._fragment_storage
                self._fragment_storage = storage

            _on_script_finished = ScriptRunner._on_script_finished

            def run(self, widget_state, query_params, timeout, page_hash):
                self.request_rerun(RerunData(widget_states=widget_state, page_script_hash=page_hash, fragment_id=sent))
                self.start()
                require_widgets_deltas(self, timeout)
                frames.append([(msg.delta.fragment_id, msg.delta.new_element.dataframe.id)
                               for msg in self.forward_msgs() if msg.HasField('delta')
                               and msg.delta.new_element.HasField('dataframe')])
                events.append(self.events)
                return parse_tree_from_messages(self.forward_msgs())

        with ExitStack() as stack:
            stack.enter_context(patch.object(app_test, 'LocalScriptRunner', SessionRunner))
            stack.enter_context(patch('app.db.mssql_client.get_current_company_id', return_value=3))
            authority = stack.enter_context(patch('app.services.erp_table_query_service.allow_result', return_value=True))
            stack.enter_context(patch('app.services.snapshot_product_information_service.project_product_information_frame_for_viewer',
                                      side_effect=lambda frame: frame))
            stack.enter_context(patch.object(chat, '_build_sims_context_from_result'))
            stack.enter_context(patch.object(chat, '_select_sims_analysis_ctx_for_table', return_value=({}, 'fixture')))
            stack.enter_context(patch.object(chat, '_get_sims_download_lazy_threshold_rows', return_value=1))
            stack.enter_context(patch.object(chat, '_get_current_room_from_session', return_value=None))
            stack.enter_context(patch('socket.create_connection', side_effect=AssertionError('no network')))
            stack.enter_context(patch('pyodbc.connect', side_effect=AssertionError('no ERP')))
            if not partial:
                stack.enter_context(patch.object(chat, '_is_active_order_card', return_value=False))

            render_times = []
            from app.ui import hospital_order_calculation_display
            owner = hospital_order_calculation_display if mode == 'hospital' else editor
            format_page = owner._order_table_display_config

            def measured(*args, **kwargs):
                started = perf_counter()
                try:
                    return format_page(*args, **kwargs)
                finally:
                    render_times.append((perf_counter() - started) * 1000)

            stack.enter_context(patch.object(owner, '_order_table_display_config', side_effect=measured))
            app = AppTest.from_string(APP, default_timeout=25)
            app.session_state['qa_mode'] = mode
            app.run()
            self.assertFalse(list(app.exception))
            sent, widget = next((frag or None, key) for frag, key in frames[-1] if 'actual::' in key)
            self.assertEqual(bool(sent), partial)
            positions = app.session_state['qa_positions']
            authority.reset_mock()
            changes = {}
            for position, quantity in zip(positions, (40, 60)):
                changes[position] = {'실제 발주수량': quantity}
                states = WidgetStates()
                states.widgets.add(id=widget, string_value=json.dumps(
                    dict(edited_rows=changes, added_rows=[], deleted_rows=[]), ensure_ascii=False))
                app._run(states)
                self.assertFalse(list(app.exception))
                self.assertEqual(next(key for _, key in frames[-1] if 'actual::' in key), widget)

            frame = app.session_state['sims_export_tables']['current']
            meta = app.session_state['qa_item']['meta']
            self.assertEqual(frame['실제 발주수량'].tolist(), [40, 60])
            self.assertEqual(frame['발주금액(부가세포함)'].tolist(), [4400, 6600])
            self.assertEqual(meta['quantity_edit_revision'], 2)
            self.assertGreaterEqual(authority.call_count, 2)
            if mode == 'hospital':
                self.assertEqual([row['실제 발주수량'] for row in frame.attrs[hospital.REFERENCE_ATTR]], [40, 60])
            self.assertEqual(export.project_orders(frame, company_id=3, hospital=mode == 'hospital')['수량'].sum(), 100)
            app_edits = app.session_state['qa_app_runs'] - 1
            isolated = sum(ScriptRunnerEvent.FRAGMENT_STOPPED_WITH_SUCCESS in row for row in events)
            self.assertEqual((app_edits, isolated), (0, 2) if partial else (2, 0))
            path = 'fragment' if partial else 'app'
            print(f'NAVIGATION mode={mode} path={path} app_reruns={app_edits} card_reruns={isolated} '
                  f'page_projection_median_ms={median(render_times[1:]):.2f}')

    def test_two_order_editors_keep_widget_and_amounts(self):
        for mode in ('general', 'hospital'):
            for partial in (False, True):
                with self.subTest(mode=mode, partial=partial):
                    self.exercise(mode, partial=partial)

    def test_page_format_contract_and_sample_timings(self):
        # The DB-free runner prohibits subprocesses, including git. Use the
        # local baseline captured before the editor change for the optional benchmark.
        baseline = Path(__file__).resolve().parents[1] / '.codex_task_output/order44/baseline/app/ui/order_calculation_editor.py'
        if not baseline.is_file():
            self.skipTest('phase 44 local performance baseline is not present')
        original = baseline.read_text('utf-8-sig')
        scope = {'__name__': 'order_editor_before_phase44'}
        exec(compile(original, 'order_editor_before_phase44.py', 'exec'), scope)
        before = scope['_order_table_display_config']
        from app.ui.hospital_order_calculation_display import build_display

        _, general, _ = fixture('general')
        _, allocations, _ = fixture('hospital')
        hospital_page = build_display(pd.DataFrame(allocations.attrs[hospital.REFERENCE_ATTR]), allocations)
        for mode, data, count in (('general', general, 300), ('hospital', hospital_page, 600)):
            plain = pd.DataFrame(data, copy=False)
            page = pd.concat([plain] * (count // len(plain)), ignore_index=True)
            timings = []
            for method in (before, editor._order_table_display_config):
                samples = []
                for _ in range(5):
                    started = perf_counter()
                    result = method(page, editing=True, hospital=mode == 'hospital', business_view=True)
                    samples.append((perf_counter() - started) * 1000)
                timings.append((result, median(samples)))
            (left, old_ms), (right, new_ms) = timings
            self.assertEqual(list(left[0]), list(right[0]))
            self.assertEqual(left[2], right[2])
            for col in right[0]:
                for key in ('label','help','pinned','alignment'):
                    self.assertEqual(left[1][col].get(key), right[1][col].get(key), col)
                if right[1][col]['type_config']['type'] == 'number':
                    self.assertTrue(pd.api.types.is_numeric_dtype(right[0][col]))
                    expected = pd.to_numeric(page[col], errors='coerce')
                    pd.testing.assert_series_equal(expected, right[0][col], check_dtype=False)
                else:
                    pd.testing.assert_series_equal(left[0][col], right[0][col])
            print(f'PAGE_FORMAT mode={mode} rows={count} before_ms={old_ms:.1f} after_ms={new_ms:.1f}')


if __name__ == '__main__':
    main(verbosity=2)
