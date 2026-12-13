"""Cross-action panel delivery and common Korean date regression checks."""
import ast
from datetime import date, timedelta
import hashlib
import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

import pandas as pd
from streamlit.testing.v1 import AppTest

from app.services.io_nlq import resolve_io_nlq, strip_nlq_period_tokens_for_entity_residual
from app.services.query_result_status import is_tableless_result
from app.ui import chat_middleware as chat
from tools.check_order_ui_nlq_parity import stock_authority_fixture


TODAY = date(2026, 12, 13)
ROOT = Path(__file__).resolve().parents[1]


def exercise_delivery(previous, empty, next_result):
    """Run the real panel bridge, chat stash, history, and download resolver."""
    room = {'id': 'fixture-room', 'history': [], 'messages': []}
    state = {'__sims_was_final': True, 'current_room': room['id'], 'chat_rooms': [room]}
    main = ROOT / 'app' / 'Lmstudio_SSAI_chat_main.py'
    node = next(n for n in ast.parse(main.read_text('utf-8-sig')).body
                if isinstance(n, ast.FunctionDef) and n.name == '_push_panel_result_to_current_chat')
    namespace = dict(st=SimpleNamespace(session_state=state), pd=pd, os=os, hashlib=hashlib, uuid=uuid,
        Any=object, log=logging.getLogger(__name__), _sims_payload_matches_current_company=lambda x: True,
        _ensure_sims_panel_room_title=lambda *a: None, _sync_room_meta=lambda *a, **kw: None,
        _chat_log_kv=lambda *a: 'fixture', save_chat_rooms=lambda: None)
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(main), 'exec'), namespace)
    push = namespace[node.name]

    def submit(result, seq):
        state['__sims_last_final_payload_for_chat'] = {**result, 'meta': {**result['meta'],
            '_panel_submission_id': str(seq), '_panel_source_sig': str(seq)}}
        assert push(room, run_seq=seq)
        assert not push(room, run_seq=seq)
        return state['__chat_history'][-1]

    with patch.object(chat, 'st', SimpleNamespace(session_state=state)), \
         patch.object(chat, '_chat_runtime_log_context', return_value={'company_id': 3, 'room_id': room['id'], 'user_id': 1}), \
         patch.object(chat, '_chat_payload_matches_current_company', return_value=True), \
         patch.object(chat, '_get_current_room_from_session', return_value=room), \
         patch.object(chat, '_append_finalized_nlq_case'), \
         patch('app.services.erp_table_query_service.allow_result', return_value=True):
        first = submit(previous, 1)
        key = first['meta']['table_key']
        source = state['sims_export_tables'][key]
        prior = state['__sims_export_table_provenance_by_key'][key].copy()
        assert prior['action'] == previous['action'] and len(source) == 78
        # Simulate both the reported Current Table fallback and a stale key
        # explicitly left on a tableless message from a caller.
        empty = {**empty, 'meta': {**empty['meta'], 'table_key': key, 'download_table_key': key}}
        zero = submit(empty, 2)
        assert zero['type'] == 'text' and zero['action'] == empty['action']
        assert zero['meta']['result_status'] == 'no_data'
        assert zero['meta']['row_count_total'] == zero['meta']['download_row_count'] == 0
        assert not any(k in zero['meta'] for k in ('table_key', 'download_table_key', 'order_vendor_recalculation_token'))
        assert chat._resolve_payload_full_download_source(zero, zero['meta'])['df'] is None
        assert state['__sims_current_table_source_key'] == key
        assert state['__sims_current_table_source_action'] == previous['action']
        assert state['sims_export_tables'][key] is source
        assert state['__sims_export_table_provenance_by_key'][key] == prior
        assert chat._resolve_payload_full_download_source(first, first['meta'])['df'] is source
        third = submit(next_result, 3)
        assert third['meta']['row_count_total'] > 0 and third['meta']['table_key'] != key
        assert state['__sims_current_table_source_key'] == third['meta']['table_key']
        assert len(room['history']) == len(state['__chat_history']) == 3
        assert any(item['id'] == first['id'] for item in room['history'])
        json.dumps(room['history'], default=str)
        return [first['meta']['row_count_total'], zero['meta']['row_count_total'], third['meta']['row_count_total']]


class SmokeRegression(unittest.TestCase):
    def test_panel_history_stash_and_source_transition(self):
        old = pd.DataFrame({'제품코드': [f'{i:05}' for i in range(78)], '미입고수량': [1] * 78})
        new = pd.DataFrame({'제품코드': ['01047'], '입고예정수량': [60], '실제 발주수량': [0]})
        first = {'action': '입고예정조회', 'df': old, 'df_display': old, 'meta': {'table_key': 'inbound'}}
        empty = {'action': '발주 계산', 'type': 'table', 'df': new.iloc[:0], 'df_display': new.iloc[:0],
                 'meta': {'query_summary': '발주해당자료만', 'order_vendor_recalculation_token': 'invalidated'}}
        third = {'action': '발주 계산', 'df': new, 'df_display': new, 'meta': {'table_key': 'order'}}
        self.assertEqual(exercise_delivery(first, empty, third), [78, 0, 1])

    def test_terminal_message_never_resolves_explicit_old_download_key(self):
        previous = pd.DataFrame({'old': [1]})
        state = {'sims_export_tables': {'old': previous}}
        envelope = {'type': 'text', 'data': '조회 완료: 0건', 'meta': {'table_key': 'old'}}
        with patch.object(chat, 'st', SimpleNamespace(session_state=state)):
            self.assertIsNone(chat._resolve_payload_full_download_source(envelope, envelope['meta'])['df'])
        normalized = chat._normalize_result_for_chat({**envelope, 'df': previous})
        self.assertNotIn('df', normalized)
        self.assertNotIn('table_key', normalized['meta'])

    def test_legacy_hospital_parent_review_is_not_a_zero_row_message(self):
        meta = {'tableless_result': True, 'hospital_parent_only': True, 'result_status': 'success'}
        self.assertFalse(is_tableless_result({'type': 'table'}, meta))
        self.assertTrue(is_tableless_result({'type': 'table'}, {**meta, 'result_status': 'no_data'}))

    def test_korean_day_before_and_after_action_is_consumed(self):
        expected = {
            '12월 9일 미입고조회': ('20261209', '20261209', True),
            '미입고조회 12월 9일': ('20261209', '20261209', True),
            '미입고조회 20261209': ('20261209', '20261209', True),
            '미입고현황 202612': ('20261201', '20261231', True),
            '미입고현황 20261201 ~ 20261231': ('20261201', '20261231', True),
            '발주조회 12월 9일': ('20261209', '20261209', False),
            '발주조회 12월 9일~12월 11일': ('20261209', '20261211', False),
        }
        for question, bounds in expected.items():
            with self.subTest(question=question):
                parsed = resolve_io_nlq(question, today=TODAY)
                self.assertEqual(parsed['action'], '발주조회')
                q = parsed['params']
                self.assertEqual((q['date_from'], q['date_to'], q.get('has_outstanding', False)), bounds)
                self.assertNotIn('_registered_unlabeled_entity', q)
        received = resolve_io_nlq('12월 9일 입고현황', today=TODAY)
        self.assertEqual((received['action'], received['params']['date_from']), ('입고명세 조회', '20261209'))
        self.assertEqual(resolve_io_nlq('입고예정자료 조회', today=TODAY)['action'], '입고예정조회')
        self.assertTrue(resolve_io_nlq('미입고조회', today=TODAY)['params']['_outstanding_period_required'])
        self.assertTrue(resolve_io_nlq('2월 30일 발주조회', today=TODAY)['params']['_unsupported_period_role'])
        self.assertEqual(strip_nlq_period_tokens_for_entity_residual('12월 9일 fixture'), 'fixture')

    def test_order_and_inbound_panel_have_distinct_date_defaults(self):
        for view, expected in (('view_order_query', False), ('view_expected_inbound_query', True)):
            script = f'from app.sims.views.rddbc_io_order_views import {view}\n{view}()'
            with stock_authority_fixture(), patch('app.db.mssql_client.get_current_company_id', return_value=3), \
                 patch('app.sims.views.rddbc_io_order_views.kst_today', return_value=TODAY), \
                 patch('app.sims.views.product_master_filters.product_code_name_options', return_value=['전체']):
                app = AppTest.from_string(script, default_timeout=20).run()
                self.assertFalse(list(app.exception))
                actual = tuple(widget.value for widget in app.date_input if widget.label.startswith('발주일자'))
                self.assertEqual(actual, (None, None) if expected else (TODAY - timedelta(days=30), TODAY))
                self.assertTrue(any('회사 기본 위치:' in cap.value for cap in app.caption))


if __name__ == '__main__':
    unittest.main()
