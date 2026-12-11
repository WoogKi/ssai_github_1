"""DB-free warehouse presentation, bounded supplier source and large references."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import pandas as pd
from streamlit.testing.v1 import AppTest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services.dashboard_inbound_facts_service import _scope_authority_sql, MAX_PRODUCT_SCOPE_BINDS
from app.services.order_stock_location_scope import stock_display_conditions
from app.ui.order_calculation_editor import _order_table_display_config
from app.ui.order_calculation_presentation import GENERAL_FIELDS, HOSPITAL_FIELDS


class OrderPhase3(unittest.TestCase):
    def test_bounded_supplier_query_is_order_only(self):
        params = {'inbound_product_code_list': ['00168', '00002'], '_order_selection_contract': True}
        sql, binds = _scope_authority_sql(params, cutoff_date='20261208', vendor_lookback_days=90)
        self.assertIn('P.Rd04_Physic_Cd IN', sql)
        self.assertEqual(sorted(v for k, v in binds.items() if k.startswith('scope_order_product')), ['00002', '00168'])
        legacy, legacy_binds = _scope_authority_sql({'inbound_product_code_list': ['00168']}, cutoff_date='20261208', vendor_lookback_days=90)
        self.assertNotIn('scope_order_product', legacy)
        self.assertFalse(any(k.startswith('scope_order_product') for k in legacy_binds))
        large = {**params, 'inbound_product_code_list': [f'{i:06}' for i in range(MAX_PRODUCT_SCOPE_BINDS + 1)]}
        _, binds = _scope_authority_sql(large, cutoff_date='20261208', vendor_lookback_days=90)
        self.assertFalse(any(k.startswith('scope_order_product') for k in binds))

    def test_company_names_and_fixed_business_columns(self):
        display = stock_display_conditions({'stock_cd_list': ['A', 'B'], '_order_stock_display_names': {'A': '동부', 'B': '서부'}, '_order_stock_scope_source': 'explicit'})
        self.assertEqual(display['stock_location'], '동부·서부')
        self.assertEqual(display['stock_location_source'], 'explicit')
        for hospital, fields in ((False, GENERAL_FIELDS), (True, HOSPITAL_FIELDS)):
            source = pd.DataFrame([{key: None for key in fields}])
            source['발주처'] = 'supplier'
            for editing in (False, True):
                _, config, _ = _order_table_display_config(source, editing=editing, hospital=hospital, business_view=True)
                for key in ('제품코드', '제품명', '규격', '발주처') + (('배분 재고적용처',) if hospital else ()):
                    self.assertTrue(config[key]['pinned'])

    def test_large_reference_real_renderer_lazy_and_pages(self):
        script = '''
import pandas as pd
import streamlit as st
from tools.check_hospital_order_calculation import parents, sources
from app.services.hospital_order_calculation_service import allocate, REFERENCE_ATTR
from app.ui.hospital_order_calculation_display import render_hospital_order_table
if 'sims_export_tables' not in st.session_state:
    original = parents()
    original['계산상태'] = '발주해당'
    full = allocate(original, company=3, **sources())
    template = original.iloc[0].to_dict()
    review = pd.DataFrame([{**template, '제품코드':f'R{i:05}', '계산상태':'수요/재고 사용자확인', '실제 발주수량':None} for i in range(8321)])
    no_order = pd.DataFrame([{**template, '제품코드':f'N{i:05}', '계산상태':'발주 필요 없음', '실제 발주수량':0} for i in range(1000)])
    full.attrs[REFERENCE_ATTR] = pd.concat([original,review,no_order],ignore_index=True).to_dict('records')
    st.session_state['sims_export_tables'] = {'fixture':full}
render_hospital_order_table({'id':'M','room_id':'R'}, {'table_key':'fixture'})
'''
        key = 'hospital_page::3::R::fixture::M'
        limit = pd.get_option('styler.render.max_elements')
        with patch('pyodbc.connect', side_effect=AssertionError('No DB')) as db, \
             patch('app.db.mssql_client.get_current_company_id', return_value=3), \
             patch('app.services.snapshot_product_information_service.project_product_information_frame_for_viewer', side_effect=lambda f:f.copy()):
            app = AppTest.from_string(script).run(timeout=60)
            self.assertFalse(app.exception)
            self.assertEqual(len(app.dataframe), 1)
            app.selectbox(key=key).set_value(2)
            app.run(timeout=60)
            self.assertFalse(app.exception)
            self.assertEqual(len(app.dataframe[-1].value), 300)
            allocations = len(app.session_state['sims_export_tables']['fixture'])
            last_page = (allocations + 8321 + 299) // 300
            app.selectbox(key=key).set_value(last_page)
            app.run(timeout=60)
            self.assertFalse(app.exception)
            self.assertEqual(len(app.dataframe[-1].value), (allocations + 8321 - 1) % 300 + 1)
            self.assertIn('R08320', app.dataframe[-1].value['제품코드'].tolist())
            app.session_state[key + '::no_order'] = True
            app.run(timeout=60)
            app.selectbox(key=key + '::no_order::page').set_value(4)
            app.session_state[key + '::no_order'] = True
            app.run(timeout=60)
            self.assertFalse(app.exception)
            self.assertEqual(len(app.dataframe[-1].value), 100)
            from tools.check_hospital_order_calculation import parents
            self.assertEqual(len(app.session_state['sims_export_tables']['fixture'].attrs['hospital_reference_records']), 9321 + len(parents()))
            db.assert_not_called()
        self.assertEqual(pd.get_option('styler.render.max_elements'), limit)

    def test_excel_conditions_keep_resolved_names_and_raw_values(self):
        from io import BytesIO
        from openpyxl import load_workbook
        from app.ui.order_calculation_presentation import write_order_excel_if_any
        from app.ui.chat_middleware import _sanitize_dataframe_for_excel, _apply_sims_excel_number_formats
        from decimal import Decimal
        frame = pd.DataFrame([{'제품코드':'00168', '발주공급가액':Decimal('12.345')}])
        frame.attrs.update(order_calculation_presentation=True, order_query_conditions={'재고위치':'동부 (A), 서부 (B)', '재고위치 조건 출처':'explicit'})
        buffer = BytesIO()
        with pd.ExcelWriter(buffer,engine='openpyxl') as writer:
            write_order_excel_if_any(writer,frame,sanitize=_sanitize_dataframe_for_excel,format_sheet=_apply_sims_excel_number_formats)
        book = load_workbook(BytesIO(buffer.getvalue()))
        self.assertEqual(book.sheetnames,['SIMS','상세원본','조회조건'])
        self.assertEqual(book['조회조건']['B2'].value,'동부 (A), 서부 (B)')
        self.assertEqual(book['상세원본']['A2'].value,'00168')
        self.assertEqual(book['상세원본']['B2'].value,12.345)


if __name__ == '__main__':
    unittest.main(verbosity=2)
