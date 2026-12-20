"""Exact current-result filtering, scope retention and shared day alignment."""
from decimal import Decimal
from io import BytesIO
from unittest import TestCase
from unittest.mock import patch

import pandas as pd
from openpyxl import load_workbook

from app.services import vendor_turnover_nlq as nlq, vendor_turnover_report as report
from app.ui import chat_middleware as chat
from app.ui.current_table_followups.generic import _apply_role_predicates
from app.ui.sims_table_display import build_sims_table_display_config
from app.sims.views.rddbc_io_shared import _build_io_display_styler
from tools.check_vendor_turnover_l5_def import TurnoverReport
from tools import check_payment_chat_runtime as runtime_tools


class FinalUiNlq(TestCase):
    setUp = TurnoverReport.setUp

    def detail(self):
        sample = TurnoverReport.detail(self)
        rows = []
        for i in range(150):
            row = sample.iloc[i % 2].copy()
            row['거래처코드'] = f'{i+1:05d}'
            row['_turnover_visible'] = i < 35
            row['담당자코드'] = f'{i%2+1:05d}'
            row['담당자명'] = f'표본담당{i%2+1}'
            row['월발생:202610'] = 100000
            row['월발생:202609'] = 300000
            row['총잔고'] = [389900, 390000, 390100, 0, None][i % 5]
            rows.append(row)
        return pd.DataFrame(rows, dtype=object)

    def initial(self, side='sales', dimension='거래처별'):
        params = report.normalize(side, dict(as_of='20261031', dimension=dimension))
        return report.build_result(side, self.detail(), params, self.scope, 'room')

    def follow(self, result, text):
        source = result['_turnover_detail_source']
        source['meta']['action'] = result['action']
        return nlq.followup(text, source['df'], source['meta'])

    def codes(self, result):
        source = result['_turnover_detail_source']['df']
        return set(source.loc[source['_turnover_visible'], '거래처코드'])

    def test_three_actual_expressions_same_visible_subset(self):
        for side in ('sales', 'purchase'):
            initial = self.initial(side)
            self.assertEqual(len(initial['df']), 35)
            self.assertEqual(len(initial['_turnover_detail_source']['df']), 150)
            expected = set(initial['df'].loc[initial['df']['실회전일'].notna()
                & initial['df']['실회전일'].ge(Decimal(60)), '거래처코드'])
            for text in ('현재표 회전일 60 일 이상', '현재표 실회전일 60 이상', '현재표 실회전일 60일 이상'):
                result = self.follow(initial, text)
                self.assertEqual(self.codes(result), expected, text)
                self.assertTrue(expected.issubset(set(initial['df']['거래처코드'])))
                self.assertEqual(len(result['_turnover_detail_source']['df']), len(expected))
                self.assertEqual(result['meta']['source_call_count'], 0)
        self.sql.assert_not_called()

    def test_all_operators_day_units_and_null(self):
        initial = self.initial()
        source = initial['df']
        for operator, compare in (('이상', lambda x: x >= 60), ('초과', lambda x: x > 60),
                                  ('이하', lambda x: x <= 60), ('미만', lambda x: x < 60)):
            for unit in ('', '일', ' 일 '):
                result = self.follow(initial, f'현재표 실회전일 60{unit} {operator}')
                expected = set(source.loc[source['실회전일'].map(lambda x: x is not None and compare(x)), '거래처코드'])
                self.assertEqual(self.codes(result), expected)
                self.assertFalse(result['df']['실회전일'].isna().any())

    def test_decimal_boundary_not_rounded_display_or_float(self):
        frame = pd.DataFrame({'실회전일': [Decimal('59.9999999999999999999'), Decimal(60),
            Decimal('60.0000000000000000001'), None]}, dtype=object)
        selected, residual, used = _apply_role_predicates(frame, '실회전일 60 일 이상',
            dict(amount='실회전일', date=None, numeric_units=('일',)), {})
        self.assertTrue(used)
        self.assertFalse(residual.strip())
        self.assertEqual(selected.index.tolist(), [1, 2])
        self.assertIsInstance(selected.iloc[-1]['실회전일'], Decimal)

    def test_promised_metric_is_not_actual_metric(self):
        initial = self.initial()
        selected = self.follow(initial, '현재표 약정회전일 60일 이상')
        expected = set(initial['df'].loc[initial['df']['약정회전일'].ge(60), '거래처코드'])
        self.assertEqual(self.codes(selected), expected)
        self.assertNotEqual(self.codes(selected), self.codes(self.follow(initial, '현재표 실회전일 60일 이상')))

    def test_filter_group_restore_and_excel_keep_effective_scope(self):
        initial = self.initial()
        original = initial['df'].copy(deep=True)
        selected = self.follow(initial, '현재표 회전일 60일 이상')
        expected = self.codes(selected)
        for text in ('현재표 담당자별 집계', '현재표 거래처종류별 집계', '현재표 거래처별 회전일 조회'):
            selected = self.follow(selected, text)
            self.assertEqual(self.codes(selected), expected)
            self.assertEqual(selected['meta']['source_call_count'], 0)
        _, data = chat._make_table_downloads(selected['df'])
        book = load_workbook(BytesIO(data.getvalue()), read_only=True, data_only=True)
        rows = list(book.active.values)
        self.assertEqual({r[rows[0].index('거래처코드')] for r in rows[1:]}, expected)
        book.close()
        pd.testing.assert_frame_equal(initial['df'], original)
        self.sql.assert_not_called()

    def test_grouped_current_filters_vendor_result_not_subtotal(self):
        result = self.follow(self.initial(dimension='담당자별'), '현재표 회전일 60일 이상')
        expected = self.codes(self.follow(self.initial(), '현재표 회전일 60일 이상'))
        self.assertEqual(self.codes(result), expected)
        self.assertEqual(result['meta']['turnover_dimension'], '담당자별')
        self.assertEqual(sum(result['df']['거래처수']), len(expected))

    def test_promised_alignment_both_modes_and_nulls(self):
        for side in ('sales', 'purchase'):
            for dimension in ('거래처별', '담당자별', '거래처종류별'):
                result = self.initial(side, dimension)
                original = result['df'].copy(deep=True)
                view, config, _, _ = build_sims_table_display_config(original, meta=result['meta'])
                self.assertEqual(config['약정회전일']['alignment'], 'right')
                self.assertEqual(config['실회전일']['alignment'], 'right')
                if dimension != '거래처별':
                    self.assertFalse(view.empty)
                    self.assertTrue(pd.api.types.is_numeric_dtype(view['약정회전일']))
                    self.assertTrue(view['약정회전일'].isna().all())
                    self.assertEqual(config['약정회전일']['type_config']['type'], 'number')
                    self.assertEqual(config['약정회전일']['type_config']['format'], '%,.0f')
                styled = _build_io_display_styler(view, add_row_no=False,
                    prepared_exact_columns=set(result['meta']['integer_columns']) | set(result['meta']['exact_columns']) | {'실회전일'})
                styles = styled._compute().ctx
                column = list(view).index('약정회전일')
                self.assertIn(('text-align', 'right'), styles[(0, column)])
                pd.testing.assert_frame_equal(result['df'], original)

    def test_main_chat_numeric_filter_preserves_previous_and_no_erp(self):
        rt = runtime_tools.Runtime()
        rt.setUp()
        self.addCleanup(rt.doCleanups)
        scope = report.common.query_scope('IO_READ')
        def service(params, **kwargs):
            return report.build_result('sales', self.detail(), params, scope, str(rt.h.room['id']))
        with patch.object(report, 'get_sales_result', side_effect=service) as source, \
                patch.object(report.common, 'allow_result', return_value=True):
            rt.submit('2026년 10월 31일 기준 매출처 회전일보고서')
            first = rt.h.room['messages'][-1]
            rt.submit('현재표 회전일 60 일 이상')
            selected = rt.h.room['messages'][-1]
            self.assertEqual(selected['action'], first['action'])
            self.assertEqual(selected['meta']['row_count_total'], 14)
            self.assertIn('회전일 조건', selected['meta']['query_summary'])
            self.assertEqual(selected['meta']['balance_reference_key'], first['meta']['table_key'])
            rt.submit('현재표 담당자별 집계')
            rt.submit('현재표 거래처별 회전일 조회')
            self.assertEqual(rt.h.room['messages'][-1]['meta']['row_count_total'], 14)
            self.assertEqual(source.call_count, 1)
            self.assertFalse(rt.h.state['__queue_ai'])

    def test_scope_denial_and_unparsed_condition_fail_closed(self):
        initial = self.initial()
        with patch.object(report.common, 'query_scope', side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                self.follow(initial, '현재표 회전일 60일 이상')
        for text in ('현재표 회전일 60만원 이상', '현재표 실회전일 60일 이상 알수없는조건'):
            with self.assertRaises(ValueError):
                self.follow(initial, text)
        self.sql.assert_not_called()


if __name__ == '__main__':
    import unittest
    unittest.main()
