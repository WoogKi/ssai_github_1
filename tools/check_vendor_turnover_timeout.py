"""SQL branch equivalence and safe read-only source diagnostics."""
from collections import Counter
from contextlib import closing
import sqlite3
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

import pandas as pd
import pyodbc

from app.services import erp_table_query_service as common, vendor_turnover_report as report


def movement_query(side, vendors=('00001',)):
    queries = []
    def read(inputs, sql, args, audit, purpose, **kwargs):
        queries.append((purpose, sql, args))
        return pd.DataFrame(columns=['note_no', 'note_seq'])
    params = report.normalize(side, dict(as_of='20261031'))
    with patch.object(report, '_read', side_effect=read), \
            patch.object(report.balance, 'balance_code_options', return_value={'A': '어음'}):
        report.load_notes(SimpleNamespace(side=side, _scope={}), vendors, params, [])
    return next((sql, args) for source, sql, args in queries if source == 'turnover_note_movements')


class TurnoverTimeout(TestCase):
    def test_union_preserves_original_or_bag_including_diagnostics(self):
        for side, codes in (('sales', ('11','12','14')), ('purchase', ('61','62','63'))):
            code = codes[0]
            with closing(sqlite3.connect(':memory:')) as db:
                db.execute("ATTACH DATABASE ':memory:' AS dbo")
                db.create_function('TRY_CONVERT', 3, lambda kind, value, style:
                    value if value and len(value) == 8 and value.isdigit() else None)
                db.execute('CREATE TABLE dbo.Rddbc310 (Rd31_Ven_Cd TEXT,Rd31_Note_No TEXT,'
                    'Rd31_Note_No_Seq INT,Rd31_Receive_YyMmDd TEXT,Rd31_Receive_Di TEXT,Rd31_Receive_Amt INT)')
                db.execute('CREATE TABLE dbo.Rddbc320 (Rd32_Ven_Cd TEXT,Rd32_Note_No TEXT,'
                    'Rd32_Note_No_Seq INT,Rd32_Maturit_YyMmDd TEXT,Rd32_Receive_Di TEXT)')
                notes = [('00001','both',1,'20261130',code), ('00001','foreign',1,'20261130',code),
                    ('00001','expired',1,'20261030',code), ('00001','bad_date',1,'',code),
                    ('00001','null_owner',1,'20261130',code), ('00001','future',1,'20261130',code),
                    ('00001','wrong_code',1,'20261130',code)]
                payments = [('00001','missing',1,'20261001',code,5),
                    ('00001','both',1,'20261001',code,10), ('99999','foreign',1,'20261001',code,20),
                    ('00001','expired',1,'20261001',code,30), ('00001','bad_date',1,'20261001',code,40),
                    (None,'null_owner',1,None,code,50), ('00001','future',1,'20261115',code,60),
                    ('00001','wrong_code',1,'20261001','99',70)]
                payments.append(payments[1])
                db.executemany('INSERT INTO dbo.Rddbc320 VALUES (?,?,?,?,?)', notes)
                db.executemany('INSERT INTO dbo.Rddbc310 VALUES (?,?,?,?,?,?)', payments)
                sql, args = movement_query(side)
                sql = sql.replace('TRY_CONVERT(date,', "TRY_CONVERT('date',")
                # Recover the two disjoint branches and independently apply A OR B.
                first, second = sql.split('UNION ALL')
                predicate = first.rsplit('AND NOT EXISTS (', 1)[0]
                linked = second.split('WHERE EXISTS (', 1)[1]
                oracle = predicate + ' OR EXISTS (' + linked
                oracle_args = args[:len(args)-2]
                actual = Counter(db.execute(sql, args).fetchall())
                expected = Counter(db.execute(oracle, oracle_args).fetchall())
                self.assertEqual(actual, expected)
                self.assertEqual(sum(actual.values()), 8)
                self.assertEqual(actual[payments[1]], 2)
                self.assertNotIn(payments[3], actual)

    def test_batch_binding_bound_and_no_global_side_rule(self):
        for side in ('sales', 'purchase'):
            sql, args = movement_query(side, tuple(f'{i:05d}' for i in range(500)))
            self.assertEqual(sql.count('?'), len(args))
            self.assertLess(len(args), report.balance.SQL_BIND_SAFE)
            self.assertIn('UNION ALL', sql)
            self.assertNotIn('NOLOCK', sql.upper())
            self.assertNotIn("Receive_Di<'50'", sql)
            self.assertNotIn("Receive_Di>='50'", sql)

    def reader(self):
        db = MagicMock()
        db.cursor.return_value.description = [('amount',)]
        db.cursor.return_value.fetchall.return_value = [(7,)]
        return db

    def test_safe_success_trace_preserves_binding_and_observer(self):
        db, events = self.reader(), []
        with patch('app.services.ssai_auth_service.connect_company_db', return_value=db) as connect, \
                common.observe_detail_query(events.append, request_id='fixture_request'), \
                common.query_source('turnover_note_movements'), self.assertLogs('ssai', level='DEBUG') as log:
            result = common.execute_bound_select('SELECT ? secret_column', ('private-value',), company_id=3)
        connect.assert_called_once_with(3)
        db.cursor.return_value.execute.assert_called_once_with('SELECT ? secret_column', 'private-value')
        self.assertEqual(events, ['source_connect', 'execute', 'fetch'])
        self.assertEqual(result.iloc[0,0], 7)
        self.assertEqual(db.timeout, 10)
        text = ' '.join(log.output)
        for word in ('event=start', 'event=execute', 'event=finish', 'request_id=fixture_request',
                     'source=turnover_note_movements', 'fingerprint=', 'rows=1', 'stages_ms='):
            self.assertIn(word, text)
        for word in ('private-value', 'secret_column', 'SELECT ?'):
            self.assertNotIn(word, text)
        db.close.assert_called_once()

    def test_error_phase_no_retry_no_private_exception_text(self):
        for stage in ('source_connect', 'source_schema', 'execute', 'fetch'):
            db = self.reader()
            exc = pyodbc.OperationalError('HYT00', 'password-server-private')
            options = {}
            if stage == 'source_schema':
                options['prepare'] = MagicMock(side_effect=exc)
            elif stage == 'execute':
                db.cursor.return_value.execute.side_effect = exc
            elif stage == 'fetch':
                db.cursor.return_value.fetchall.side_effect = exc
            with patch('app.services.ssai_auth_service.connect_company_db',
                       side_effect=exc if stage == 'source_connect' else None, return_value=db) as connect, \
                    self.assertLogs('ssai', level='INFO') as log, self.assertRaises(common.BoundSelectError) as raised:
                common.execute_bound_select('SELECT ?', ('private-value',), company_id=3, **options)
            self.assertEqual(raised.exception.sqlstate, 'HYT00')
            connect.assert_called_once()
            self.assertIn('event=error stage='+stage, ' '.join(log.output))
            self.assertNotIn('password-server-private', ' '.join(log.output))
            self.assertNotIn('private-value', ' '.join(log.output))

    def test_static_source_context_resets_and_rejects_values(self):
        with common.query_source('balance.monthly'):
            with common.query_source('turnover_notes'):
                self.assertEqual(common._query_source.get(), 'turnover_notes')
            self.assertEqual(common._query_source.get(), 'balance.monthly')
        self.assertEqual(common._query_source.get(), 'bound_select')
        with self.assertRaises(ValueError):
            with common.query_source('담당자 실제명'):
                pass


if __name__ == '__main__':
    import unittest
    unittest.main()
