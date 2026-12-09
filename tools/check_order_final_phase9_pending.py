"""Regression gates for projected stock and minimum order quantities."""
from decimal import Decimal as D
import unittest

import pandas as pd

from app.services.order_calculation_contract import calculate_quantities
from app.services.order_calculation_service import assemble_result
from tools.check_order_calculation_contract import fixture


class FinalPending(unittest.TestCase):
    def test_registration_receipt_states_keep_same_recommendation(self):
        cases = (
            ('04247', '620.83', '124.17', 4, 610, None, 610),
            ('11868', '321.49', '64.30', 7, 308, None, 310),
            ('35710', '618.03', '123.61', 3, 576, 72, 576),
            ('23245', '297.05', '59.41', 23, 200, 100, 200),
        )
        for code, target, safety, stock, incoming, unit, original in cases:
            with self.subTest(code=code):
                args = dict(safety_demand=D(safety), horizon_demand=D(target), unit=None if unit is None else D(unit))
                self.assertEqual(calculate_quantities(stock=D(stock), pending=D(0), **args)['추천 발주수량'], original)
                for received in (0, incoming // 2, incoming):
                    row = calculate_quantities(stock=D(stock + received), pending=D(incoming - received), **args)
                    self.assertEqual(row['가용예정재고'], stock + incoming)
                    self.assertEqual(row['계산 발주수량'], D(target) - stock - incoming)
                    self.assertEqual(row['추천 발주수량'], 0)
                    self.assertFalse(row['최소수량 적용'])

    def test_safety_equality_does_not_force_one_unit(self):
        for unit in (None, D(10), D(100)):
            adjustment = unit or D(10)
            for increasing in (False, True):
                kwargs = dict(stock=D(2), pending=D(8), unit=unit, safety_demand=D(10), increasing=increasing)
                below_unit = calculate_quantities(**kwargs, horizon_demand=D(10) + adjustment - D('0.01'))
                exact_unit = calculate_quantities(**kwargs, horizon_demand=D(10) + adjustment)
                self.assertEqual(below_unit['추천 발주수량'], 0)
                self.assertEqual(below_unit['수량정수화'], '단위 미만 보류')
                self.assertEqual(exact_unit['추천 발주수량'], adjustment)
                self.assertFalse(exact_unit['최소수량 적용'])

    def test_safety_shortage_remains_actionable_regardless_of_receipt_state(self):
        for stock, remaining in ((-3, 7), (0, 4), (4, 0)):
            common = dict(stock=D(stock), pending=D(remaining), safety_demand=D(5))
            falling = calculate_quantities(**common, horizon_demand=D(11), unit=D(10))
            rising = calculate_quantities(**common, horizon_demand=D(27), increasing=True)
            self.assertTrue(falling['최소수량 적용'])
            self.assertEqual(falling['추천 발주수량'], 10)
            self.assertEqual(rising['추천 발주수량'], 30)
        small = calculate_quantities(stock=D(0), pending=D(1), safety_demand=D(3), horizon_demand=D(6))
        self.assertEqual(small['수량조정정책'], '미확정 소량 발주 보류')

    def test_missing_authority_is_not_filled_and_no_double_deduction(self):
        for stock, pending in ((None, D(6)), (D(4), None)):
            row = calculate_quantities(stock=stock, pending=pending, safety_demand=D(10), horizon_demand=D(20))
            self.assertIsNone(row['가용예정재고'])
            self.assertIsNone(row['추천 발주수량'])
        row = calculate_quantities(stock=D(3), pending=D(7), safety_demand=D(12), horizon_demand=D(10))
        self.assertEqual(row['계산 발주수량'], 0)
        self.assertEqual(row['추천 발주수량'], 0)

    def test_urgency_is_reported_independently_from_additional_order_quantity(self):
        params, sources = fixture()
        original = assemble_result(params, sources).iloc[0]
        code = original['제품코드']
        sources['pending'] = pd.DataFrame([{'제품코드': code, '입고예정수량': D(270)}])
        row = assemble_result(params, sources).iloc[0]
        self.assertEqual(row['추천 발주수량'], 0)
        self.assertIn('입고 전 긴급재고 확인', row['조달주의'])
        self.assertIn('가용예정재고가 안전재고 초과', row['발주사유/계산근거'])
        refs = {}
        needed = {**params, 'query_mode': '발주해당자료만', 'only_needed': True}
        self.assertTrue(assemble_result(needed, sources, references=refs).empty)
        self.assertEqual(refs['review']['제품코드'].tolist(), [code])
        self.assertEqual(assemble_result(needed, sources, hospital_parent=True)['제품코드'].tolist(), [code])


if __name__ == '__main__':
    unittest.main()
