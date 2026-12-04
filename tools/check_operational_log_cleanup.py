"""DB-free operational noise policy, lazy diagnostics and unchanged security gates."""
from pathlib import Path
import logging
import tempfile
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from app.services import erp_table_query_service as common
from app.sims.nlq.nlq_router import _make_nlq_trace
from app.ui import sims_table_display as display
from app.utils.logging_setup import setup_rotating_logger


class LogCleanup(TestCase):
    def reader(self):
        db = MagicMock()
        db.cursor.return_value.description = [('amount',)]
        db.cursor.return_value.fetchall.return_value = [(1,)]
        return db

    def test_fast_info_sql_skips_records_hash_uuid_and_preserves_calls(self):
        db, events = self.reader(), []
        with patch('app.services.ssai_auth_service.connect_company_db', return_value=db) as connect, \
                patch.object(common.hashlib, 'sha256', side_effect=AssertionError('unneeded hash')), \
                patch.object(common, 'uuid4', side_effect=AssertionError('unneeded uuid')), \
                common.observe_detail_query(events.append), self.assertNoLogs('ssai', level='INFO'):
            result = common.execute_bound_select('SELECT ?', ('00001',), company_id=3)
        self.assertEqual(events, ['source_connect', 'execute', 'fetch'])
        connect.assert_called_once_with(3)
        db.cursor.return_value.execute.assert_called_once_with('SELECT ?', '00001')
        self.assertEqual(result.iloc[0,0], 1)

    def test_slow_success_warns_with_lazy_diagnostics(self):
        db, clock = self.reader(), [0.0]
        db.cursor.return_value.execute.side_effect = lambda *a: clock.__setitem__(0, 1.2)
        with patch('app.services.ssai_auth_service.connect_company_db', return_value=db), \
                patch.object(common, 'perf_counter', side_effect=lambda: clock[0]), \
                common.query_source('turnover_note_movements'), self.assertLogs('ssai', level='INFO') as log:
            common.execute_bound_select('SELECT ?', ('private-key',), company_id=3)
        self.assertEqual(len(log.records), 1)
        self.assertEqual(log.records[0].levelno, logging.WARNING)
        text = log.output[0]
        for value in ('event=slow', 'fingerprint=', 'query_id=', 'stage=fetch', '1200.000', 'rows=1'):
            self.assertIn(value, text)
        self.assertNotIn('private-key', text)

    def test_nlq_query_debug_guard_skips_condition_serialization(self):
        logger = logging.getLogger('ssai')
        trace = _make_nlq_trace(logger, '', 'fixture', private=True)
        class BadFilters(dict):
            def __iter__(self):
                raise AssertionError('query condition assembly at INFO')
        with self.assertNoLogs('ssai', level='INFO'):
            trace('query', trace_params={'filters': BadFilters(x=1)})
        with self.assertLogs('ssai', level='DEBUG') as log:
            trace('query', trace_action='매출처 회전일보고서', source_call_count=404)
        self.assertIn('[nlq.trace.query]', log.output[0])
        self.assertIn('source_call_count=404', log.output[0])

    def test_nlq_start_finish_and_timeout_remain(self):
        trace = _make_nlq_trace(logging.getLogger('ssai'), '', 'fixture', private=True)
        error = common.BoundSelectError(SimpleNamespace(args=('HYT00','private-error')))
        with self.assertLogs('ssai', level='INFO') as log:
            trace('start')
            trace('finish', rows=35, source_call_count=404, result_status='ok')
            trace('error', error=error, result_status='timeout')
        self.assertEqual(len(log.records), 3)
        self.assertIn('[nlq.trace.finish]', log.output[1])
        self.assertIn('source_call_count=404', log.output[1])
        self.assertEqual(log.records[2].levelno, logging.ERROR)
        self.assertIn('HYT00', log.output[2])
        self.assertNotIn('private-error', ' '.join(log.output))
        with self.assertLogs('ssai', level='INFO') as validation:
            trace('error', error=ValueError('확인 필요'), result_status='input_required')
            trace('error', error=PermissionError(), result_status='permission_denied')
        self.assertEqual([r.levelno for r in validation.records], [logging.INFO, logging.WARNING])

    def test_auth_normal_debug_and_denial_warning_without_gate_change(self):
        from app.ui import ssai_login as login
        from app.services.external_api_session import STATE_KEY
        scope = dict(company_id=3,user_id='42',epoch=7)
        session = SimpleNamespace(**scope, permissions={'IO_READ'})
        state = {STATE_KEY: {'epoch':7}}
        with patch.object(login.st, 'session_state', state), \
                patch.object(login, 'get_current_user', return_value=SimpleNamespace(user_id=42)), \
                patch.object(login, 'get_selected_company', return_value={'company_id':3}), \
                patch.object(login, 'get_current_permissions', return_value=['IO_READ']), \
                patch('app.services.external_api_management.load_current_api_session', return_value=session) as fresh:
            with self.assertNoLogs('ssai', level='INFO'):
                self.assertEqual(common.query_scope('IO_READ'), scope)
            with self.assertLogs('ssai', level='DEBUG') as log:
                self.assertEqual(common.query_scope('IO_READ'), scope)
            self.assertIn('outcome=allowed', log.output[0])
            session.permissions.clear()
            with self.assertLogs('ssai', level='INFO') as denied, self.assertRaises(PermissionError):
                common.query_scope('IO_READ')
            self.assertEqual(denied.records[-1].levelno, logging.WARNING)
            self.assertIn('outcome=denied', denied.output[-1])
            self.assertEqual(fresh.call_count, 3)

    def test_existing_logger_setup_supports_debug_handlers(self):
        root_level = logging.getLogger().level
        with tempfile.TemporaryDirectory() as temp:
            logger = setup_rotating_logger('ssai.log_cleanup_fixture', level=logging.DEBUG,
                log_file=Path(temp)/'fixture.log')
            try:
                self.assertTrue(logger.isEnabledFor(logging.DEBUG))
                self.assertTrue(all(h.level == logging.DEBUG for h in logger.handlers))
            finally:
                for handler in list(logger.handlers):
                    logger.removeHandler(handler)
                    handler.close()
                logging.getLogger().setLevel(root_level)

    def test_render_debug_guard_avoids_unused_row_work(self):
        class BadFrame:
            def __len__(self):
                raise AssertionError('INFO render diagnostic work')
        with self.assertNoLogs('ssai', level='INFO'):
            display.log_sims_table_render(BadFrame(), height=object())


if __name__ == '__main__':
    import unittest
    unittest.main()
