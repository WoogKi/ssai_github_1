"""DB-free coverage of a manual residual row and the unchanged allocation paths."""

from decimal import Decimal as D
from pathlib import Path
import sys
import time
from unittest import TestCase, main
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import hospital_order_calculation_service as service, order_excel_export as export
from app.ui.hospital_order_calculation_display import apply_allocation_edits, build_display
from tools.check_hospital_order_calculation import master, parents, sources, totals


def zero_parents():
    frame = parents()
    frame['발주대상'] = [True, True, False]
    frame['계산상태'] = ['실제수량 확인', '발주 필요 없음', '발주대상 제외']
    frame['실제 발주수량'] = D(0)
    frame['발주일자'] = '2026-12-16'
    frame.loc[1:, '추천 발주수량'] = D(0)
    return frame


def production_zero_path(frame, book=None):
    def parent_result(query, *, source_loader, parent_references):
        source_loader(query)
        return dict(df=frame, meta=dict(result_status='success', query_summary='test',
                                        order_header_metrics={'effective_business_date': '2026-12-16'}))

    with patch.object(service, 'get_current_company_id', return_value=3), \
            patch.object(service, 'validate_parent_stock_application', side_effect=lambda query: query), \
            patch.object(service, 'load_master', return_value=master()), \
            patch.object(service, 'load_allocation_sources') as allocation_load, \
            patch.object(service.base, 'get_order_calculation_result', side_effect=parent_result), \
            patch('app.services.order_vendor_recalculation.verify_query_scope'), \
            patch('app.services.order_vendor_recalculation.remember'):
        result = service.get_hospital_order_calculation_result(
            {'company_id': 3, '_display_context': 'panel'},
            source_loader=lambda query: {'source_params': query, 'price_book': book},
            allocation_loader=allocation_load)
        allocation_load.assert_not_called()
    return result


class HospitalManualDefault(TestCase):
    def test_zero_fast_path_to_manual_quantity_to_zero(self):
        original = zero_parents()
        pair = ('P1', '80001')
        book = {'application_coverage': {pair}}
        with patch('app.services.order_procurement_policy.select_price',
                   return_value=(None, '단가 근거 없음', {})) as price:
            result = production_zero_path(original, book)
            price.assert_called_once_with(book, 'P1', 'V1', '80001')
        self.assertEqual(result['meta']['result_status'], 'success', result.get('data'))
        self.assertTrue(result['meta']['hospital_manual_only'])
        self.assertEqual(result['meta']['positive_allocation_count'], 0)
        frame = result['df']
        self.assertEqual(list(zip(frame['제품코드'], frame['배분 재고적용처코드'])), [('P1', '50001')])
        self.assertIn('수동입력 대기 1행', result['meta']['summary_md'])
        display, mapping = build_display(original, frame, with_mapping=True)
        self.assertEqual(mapping.count(None), 1)
        position = next(i for i, row in enumerate(mapping) if row is not None)
        self.assertEqual(display.iloc[position]['실제 발주수량'], 0)
        self.assertTrue(export.project_orders(frame, company_id=3, hospital=True).empty)
        for quantity in (40, 60, 0):
            frame = apply_allocation_edits(frame, mapping, {position: {'실제 발주수량': quantity}}, selected=False)
            parent = frame.attrs[service.REFERENCE_ATTR][0]
            self.assertEqual(parent['실제 발주수량'], quantity)
            self.assertEqual(parent['추천대비수정수량'], quantity - 540)
            self.assertEqual(parent['추천 발주수량'], 540)
            self.assertEqual(frame.iloc[0]['잔여배정수량'], quantity)
            projected = export.project_orders(frame, company_id=3, hospital=True)
            self.assertEqual(len(projected), int(quantity > 0))
            if quantity:
                self.assertEqual(projected.iloc[0]['예상매출처코드'], '50001')
                self.assertEqual(projected.iloc[0]['수량'], quantity)
                self.assertEqual(tuple(projected.columns[:11]), export.COLUMNS)
        self.assertEqual(original.iloc[0]['실제 발주수량'], 0)
        for index, amount in ((0, 20), (position, -1), (position, 0.5)):
            with self.assertRaises(ValueError):
                apply_allocation_edits(frame, mapping, {index: {'실제 발주수량': amount}}, selected=False)

    def test_mixed_scope_existing_groups_and_user_review(self):
        original = parents()
        original['발주일자'] = '2026-12-16'
        normal = service.allocate(original, company=3, **sources())
        inputs = sources()
        zero = zero_parents().iloc[[0]].assign(제품코드='00004')
        reference = zero.assign(제품코드='00005', 계산상태='수요/재고 사용자확인')
        evidence = zero.assign(제품코드='00006')
        inputs['sales'] = pd.concat([inputs['sales'], totals([('00006', '70001', 30)])], ignore_index=True)
        combined = pd.concat([original, zero, reference, evidence], ignore_index=True)
        mixed = service.allocate(combined, company=3, manual_defaults=True, **inputs)
        pd.testing.assert_frame_equal(pd.DataFrame(mixed, copy=False)[normal.columns].iloc[:-1].reset_index(drop=True),
                                      pd.DataFrame(normal, copy=False), check_dtype=False)
        self.assertEqual(mixed.iloc[-1]['제품코드'], '00004')
        self.assertFalse(mixed.duplicated(list(service.ALLOCATION_KEY)).any())
        selected = service.allocate(combined, company=3, manual_defaults=True, selected=('70001',), **inputs)
        baseline = service.allocate(combined, company=3, selected=('70001',), **inputs)
        pd.testing.assert_frame_equal(selected, baseline)

    def test_scale_only_eligible_products_and_page_reuse(self):
        count, eligible = 6558, 813
        frame = pd.concat([zero_parents().iloc[[0]]] * count, ignore_index=True)
        frame['제품코드'] = [f'{i:05d}' for i in range(count)]
        frame.loc[eligible:, '발주대상'] = False
        frame.loc[eligible:, '계산상태'] = '발주대상 제외'
        started = time.perf_counter()
        payload = production_zero_path(frame)
        loaded = time.perf_counter()
        data = payload['df']
        self.assertEqual(len(data), eligible)
        self.assertEqual(len(data.attrs[service.REFERENCE_ATTR]), count)
        for start in (0, 300, 600):
            plain = pd.DataFrame(data, copy=False).iloc[start:start + 300].copy()
            shown = build_display(frame.iloc[start:start + len(plain)], plain, max_rows=300)
            self.assertLessEqual(len(shown), 300)
        print(f'MANUAL_SCALE parents={count} inputs={eligible} service_ms={(loaded-started)*1000:.1f} '
              f'three_visible_page_builds_ms={(time.perf_counter()-loaded)*1000:.1f}')


if __name__ == '__main__':
    main(verbosity=2)
