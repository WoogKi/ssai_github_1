"""Order-document unit evidence, risk display, and ERP bundle mode."""
from datetime import datetime
from decimal import Decimal as D
import unittest

import pandas as pd

from app.services import order_calculation_contract as contract, order_calculation_service as service
from app.services import order_excel_export as export
from app.services import rddbc170_rddbc180_order_service as orders
from app.ui import order_calculation_editor as editor


def detail(day, quantity, *, seq=1, sub=1, status='1', vendor='20060', product='35710'):
    return {'발주일자': day, '제품코드': product, '발주거래처코드': vendor,
            '발주순번': seq, '상세순번': sub, '발주수량': quantity, '발주상태코드': status}


class Phase9(unittest.TestCase):
    def test_order_document_split_is_not_a_package(self):
        for unit, split, product in ((72, (5, 10, 561), '35710'), (100, (20, 5, 175), '23245')):
            history = [detail(date, qty, product=product, status='3')
                       for date, qty in (('20261201', unit), ('20261202', unit), ('20261204', unit * 2))]
            for status in ('1', '2', '3'):
                split_rows = [detail('20261209', qty, sub=i, status=status, product=product)
                              for i, qty in enumerate(split, 1)]
                self.assertIsNone(contract.infer_order_unit(history + split_rows)[0])
                result = service._infer_unit_from_windows(
                    history + split_rows, recent_start='20261109', period=['20260909', '20261209'])
                self.assertEqual((result[0], result[2]), (D(unit), 4))
                result = service._infer_unit_from_windows(
                    history + split_rows[-1:], recent_start='20261109', period=['20260909', '20261209'],
                    complete_history=history + split_rows)
                self.assertEqual((result[0], result[2]), (D(unit), 4))

    def test_separate_documents_and_invalid_details_are_not_silently_combined(self):
        rows = [detail('20261209', 12), detail('20261209', 10, seq=2),
                detail('20261209', 4, vendor='10000'), detail('20261209', 30, product='23245')]
        self.assertEqual(sorted(r['발주수량'] for r in contract.order_unit_observations(rows)), [4, 10, 12, 30])
        for invalid in (detail('20261209', -5, sub=2), detail('20261209', 1)):
            self.assertEqual(contract.order_unit_observations([rows[0], invalid])[0]['발주수량'], None)

    def test_minimum_quantity_unchanged_when_pending_becomes_on_hand(self):
        for target, safety, stock, pending, moved in (
            ('620.83', '124.17', 4, 610, 610),
            ('321.49', '64.30', 7, 308, 10),
            ('321.49', '64.30', 7, 308, 308),
        ):
            args = {'safety_demand': D(safety), 'horizon_demand': D(target)}
            before = contract.calculate_quantities(stock=D(stock), pending=D(pending), **args)
            after = contract.calculate_quantities(stock=D(stock+moved), pending=D(pending-moved), **args)
            self.assertEqual(before['계산 발주수량'], after['계산 발주수량'])
            self.assertEqual(before['추천 발주수량'], 0)
            self.assertEqual(after['추천 발주수량'], 0)
        self.assertEqual(contract.recommend_quantity(D('25'), D(10), increasing=False), 20)

    def test_warning_is_display_only_and_changes_after_edit(self):
        row = {'제품코드': '21664', '계산 발주수량': D('9.37'), '발주단위': D(100), '수량조정단위': D(100),
               '추천 발주수량': D(100), '실제 발주수량': D(100), '월 기준 예상수량': D(29),
               '재고수량': D(0), '입고예정수량': D(3), '조달주의': '기존 근거'}
        frame = pd.DataFrame([row])
        view, _, _ = editor._order_table_display_config(frame, editing=False, business_view=True)
        self.assertIn('월소요량 초과', view.at[0, '조달주의'])
        style = editor._order_readonly_styles(view, editing=False)
        self.assertIn('#fed7aa', style.at[0, '추천 발주수량'])
        self.assertIn('#fed7aa', style.at[0, '실제 발주수량'])
        self.assertEqual(frame.at[0, '조달주의'], '기존 근거')
        self.assertEqual(editor.order_stock_risks(row, actual=10)[:2], (True, False))
        self.assertEqual(editor.order_stock_risks({**row, '월 기준 예상수량': 0})[:2], (False, False))
        self.assertIn('미확정', editor.order_stock_risks({**row, '월 기준 예상수량': None})[2])
        self.assertEqual(editor.order_stock_risks({**row, '월 기준 예상수량': 103})[:2], (False, False))
        self.assertEqual(editor.order_stock_risks({**row, '월 기준 예상수량': 102})[:2], (True, True))
        for product, raw, unit in (('28733', '0.46', 64), ('00087', '0.16', 50)):
            case = {**row, '제품코드': product, '계산 발주수량': D(raw), '수량조정단위': D(unit),
                    '추천 발주수량': D(unit), '실제 발주수량': D(unit)}
            self.assertEqual(editor.order_stock_risks(case)[:2], (True, True))

    def test_history_medium_scope_does_not_increase_source_cap(self):
        query = {'date_from': '20260909', 'date_to': '20261209', 'cost_apply_cd': '50002'}
        for size in (64, 65, 195, 201):
            codes = [str(i).zfill(5) for i in range(size)]
            clauses, values = orders._order_price_history_minimal_filters({**query, 'order_price_product_code_list': codes})
            self.assertEqual(any('Rd18_Physic_Cd IN' in c for c in clauses), size <= 64)
            self.assertIn('D.Rd18_Cost_Apply_Cd = ?', clauses)
            self.assertEqual(values[:2], ['20260909', '20261209'])
            self.assertEqual(values[-size:] == codes, size <= 64)

    def test_bundle_mode_preserves_eleven_columns(self):
        from tools.check_order_excel_export import target, orders as samples
        rows = export.project_orders(samples(), company_id=3, target=target())
        stamp = datetime(2026, 12, 9, 20, 0, 0, 123456)
        general = export.build_download(rows, now=stamp)
        hospital = export.build_download(rows, now=stamp, hospital=True)
        self.assertTrue(general.filename.startswith('발주계산_전체및발주처별_'))
        self.assertTrue(hospital.filename.startswith('병원발주계산_전체및발주처별_'))
        self.assertEqual(len(rows.columns), 11)
        self.assertEqual(general.members, tuple(name.removeprefix('병원') for name in hospital.members))


if __name__ == '__main__':
    unittest.main()
