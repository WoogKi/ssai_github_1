"""Supplied ERP SQL boundaries, shared as-of date and source-level exclusions."""
import ast
from datetime import date
from decimal import Decimal, localcontext
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import pandas as pd

from app.services import vendor_turnover_report as r
from tools.check_vendor_turnover_l5_def import TurnoverReport as Fixtures


class SqlComparison(TestCase):
    def setUp(self):
        self.fixture = Fixtures()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def test_document_october_formula(self):
        result = r.engine.calculate_monthly_turnover('20231031', 377696,
            {'202310': 100680, '202309': 96619, '202308': 90506, '202307': 86019, '202306': 89935},
            history_from='202306')
        with localcontext() as context:
            context.prec = 50
            self.assertEqual(result['days'], Decimal(123)+Decimal(3872)*30/89935)
        self.assertEqual(result['status'], '계산완료')

    def test_monthly_occurrence_contract_not_globally_replaced_by_50_rule(self):
        for side, occurrence, table in (('sales', '00', '120'), ('purchase', '50', '110')):
            plan = r.engine.monthly_source_select(side, ['00001'], '202201', '20261103')
            self.assertEqual(plan['monthly'][1][-1], occurrence)
            self.assertIn('_Receive_Di=?', plan['monthly'][0])
            self.assertNotIn("_Receive_Di<'50'", plan['monthly'][0])
            self.assertIn('Rddbc'+table, plan['partial'][0])
            self.assertNotIn('Receive_Di', plan['partial'][0])

    def test_one_asof_and_internal_note_modes(self):
        for mode in ('voucher', 'registration'):
            params = r.normalize('sales', dict(as_of='20261031', note_date_basis=mode), today=date(2026, 12, 4))
            self.assertEqual(params['as_of'], '20261031')
            self.assertEqual(params['note_date_basis'], mode)
        for key in ('note_as_of', 'note_date_from', 'note_date_to'):
            with self.assertRaises(ValueError):
                r.normalize('sales', {'as_of': '20261031', key: '20261101'})
        root = Path(__file__).resolve().parents[1]
        tree = ast.parse((root/'app/sims/views/vendor_turnover_views.py').read_text(encoding='utf-8-sig'))
        dates = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
                 and isinstance(n.func, ast.Attribute) and n.func.attr == 'date_input']
        self.assertEqual(len(dates), 1)
        self.assertEqual(dates[0].args[0].value, '기준일')
        self.assertNotIn('어음 날짜 기준', ast.unparse(tree))

    def test_legacy_current_table_does_not_claim_new_source_exclusions(self):
        p = r.normalize('sales', dict(as_of='20261031'), today=date(2026, 12, 4))
        p.pop('exclude_stopped')
        result = r.build_result('sales', self.fixture.detail(), p, self.fixture.scope, 'room')
        self.assertIn('중지 조건 미기록(기존 원본)', result['meta']['query_summary'])
        self.fixture.sql.assert_not_called()

    def note_read(self, frames, side):
        p = r.normalize(side, dict(as_of='20261031'), today=date(2026, 12, 4))
        with patch.object(r.balance, 'balance_code_options', return_value={'A': '어음'}), \
                patch.object(r, '_read', side_effect=frames) as reader:
            result = r.load_notes(SimpleNamespace(side=side, _scope=self.fixture.scope), ('00001', '00002'), p, [])
        return result, reader.call_args_list

    def test_sales_14_is_diagnosed_not_assumed_to_be_cash_or_note(self):
        frames = self.fixture.note_frames()
        frames[0].at[0, 'code'] = frames[1].at[0, 'code'] = '14'
        (amounts, states), calls = self.note_read(frames, 'sales')
        self.assertIsNone(amounts['00001'])
        self.assertIn('업무코드 정의', states['00001'])
        self.assertEqual(amounts['00002'], 0)
        self.assertTrue(all("N.Rd32_Receive_Di IN ('11','12','14')" in c.args[1] for c in calls))
        self.assertIn('14', calls[1].args[2])
        self.assertTrue(all('RADBC100' not in c.args[1].upper() for c in calls))
        self.assertTrue(all('20261031' in c.args[2] for c in calls))

    def test_sales_14_missing_note_remains_diagnostic(self):
        frames = self.fixture.note_frames()
        frames = (frames[0].iloc[:0], frames[1].copy(), frames[2])
        frames[1].at[0, 'code'] = '14'
        (amounts, states), _ = self.note_read(frames, 'sales')
        self.assertIsNone(amounts['00001'])
        self.assertIn('대응 어음', states['00001'])

    def test_note_receipt_roles_must_match_without_global_50_rule(self):
        frames = self.fixture.note_frames()
        frames[1].at[0, 'code'] = '62'
        (amounts, states), calls = self.note_read(frames, 'purchase')
        self.assertIsNone(amounts['00001'])
        self.assertIn('업무코드 불일치', states['00001'])
        self.assertIn("IN ('61','62','63')", calls[0].args[1])
        self.assertNotIn("Receive_Di>='50'", calls[0].args[1])

    def test_stopped_deleted_exclusions_apply_before_monthly_and_note_sources(self):
        frame = self.fixture.detail().loc[:, list(r.engine.SOURCE_COLUMNS)].copy()
        third = frame.iloc[[0]].copy()
        third['거래처코드'] = '00003'
        frame = pd.concat([frame, third], ignore_index=True)
        p = r.balance.normalize('sales', dict(date_from='20261001', date_to='20261031'))
        inputs = r.engine.TurnoverInputs('sales', '20261001', '20261031', self.fixture.scope, 'room', frame, {}, p)
        master = pd.DataFrame([dict(vendor=row['거래처코드'], vendor_name=row['거래처명'], staff=row['담당자코드'],
            staff_name=row['담당자명'], group_code=row['거래처그룹코드'], group_name=row['거래처그룹명'],
            kind_code=row['거래처종류코드'], kind_name=row['거래처종류명'], promised=30,
            active=int(row['거래처코드'] != '00003'), stopped=int(row['거래처코드'] == '00002'))
            for row in frame.to_dict('records')])
        for stopped, deleted, expected in ((True, True, ('00001',)), (False, True, ('00001', '00002')),
                                           (True, False, ('00001', '00003')), (False, False, ('00001', '00002', '00003'))):
            def history(expanded, *, history_from):
                codes = tuple(sorted(expanded._source['거래처코드']))
                self.assertEqual(codes, expected)
                return r.engine.MonthlyHistory('sales', '20261031', history_from, self.fixture.scope, 'room', codes,
                    {(basis, c, m): 100 for basis in ('book', 'actual') for c in codes for m in ('202609', '202610')}, ())
            def notes(_inputs, vendors, params, _audit):
                self.assertEqual(vendors, expected)
                return dict.fromkeys(vendors, 0), dict.fromkeys(vendors, '미도래어음 없음')
            with patch.object(r.engine, 'load_inputs', return_value=inputs), patch.object(r, 'load_master', return_value=master), \
                    patch.object(r, '_read', return_value=pd.DataFrame({'oldest': ['202609']})), \
                    patch.object(r.engine, 'load_monthly_history', side_effect=history), patch.object(r, 'load_notes', side_effect=notes):
                detail, params, scope, room, _ = r.load_detail('sales', dict(as_of='20261031',
                    exclude_stopped=stopped, exclude_deleted=deleted), room_id='room')
                self.assertEqual(tuple(detail['거래처코드']), expected)
                total = r.build_result('sales', detail, params, scope, room, dimension='전체')
                self.assertEqual(total['df'].iloc[0]['소계월발생거래처수'], len(expected))
                self.assertIn('중지 '+('제외' if stopped else '포함'), total['meta']['query_summary'])


if __name__ == '__main__':
    import unittest
    unittest.main()
