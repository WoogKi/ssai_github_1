"""Verify the post-registration safety boundary without SQL connections."""
from datetime import date
from types import SimpleNamespace
from unittest import TestCase, main
from unittest.mock import patch

import pandas as pd
from streamlit.testing.v1 import AppTest

from app.services import order_vendor_recalculation as authority
from app.services import rddbc170_rddbc180_order_service as orders


class PostRegistration(TestCase):
    def test_single_aggregate_retains_selected_application_and_all_application_guard(self):
        cells = pd.DataFrame([
            ('00001', 555, 1, 0, 2, 610, 0, 1),
            ('00002', 0, 0, 0, 1, 50, 0, 0),
        ], columns=['제품코드','입고예정수량','_공백재고위치행수','_중복재고위치행수',
                    '_전체적용처행수','_전체적용처미입고','_전체적용처위치중복','_선택적용처행수'])
        with patch.object(orders, 'execute_bound_select', return_value=cells) as run:
            result = orders.get_expected_inbound_product_totals({
                '_capture_erp_order_recheck': True, 'date_from':'20261204', 'date_to':'20261209',
                'stock_cd_list':['00001'], '_order_saved_stock_cd_list':['00001','00901'],
                'cost_apply_cd':'50002', 'stock_apply_cd':'50001', 'pending_product_code_list':['00001','00002'],
            })
        sql, bind = run.call_args.args
        self.assertEqual(sql.count('?'), len(bind))
        self.assertEqual(list(bind[:4]), ['00001','00901','50002','50001'])
        self.assertEqual(result.to_dict('records'), [{'제품코드':'00001','입고예정수량':555}])
        self.assertEqual(result.attrs['erp_order_open_guard'], {'00001':(2,610,0), '00002':(1,50,0)})
        run.assert_called_once()

    def test_registration_in_other_application_invalidates_same_product(self):
        frame = pd.DataFrame({'제품코드':['00001']})
        recent = pd.DataFrame({'제품코드':['00001'],'입고예정수량':[555]})
        recent.attrs['erp_order_open_guard'] = {'00001':(3,670,0)}
        with patch.object(authority, 'erp_export_source', return_value=(0, {'company_id':3,
                    'pending_product_code_list':['00001','00002']}, {'00001':(2,610,0)})), \
             patch('app.db.mssql_client.get_current_company_id', return_value=3), \
             patch.object(orders, 'get_expected_inbound_product_totals', return_value=recent) as query:
            with self.assertRaisesRegex(ValueError, '미입고가 달라진 제품 1개'):
                authority.verify_erp_open_orders({authority.SCOPE: {'company_id':3}}, frame)
        self.assertEqual(query.call_args.args[0]['pending_product_code_list'], ['00001'])

    def test_medium_scope_aggregates_warehouse_once_then_filters_guard_and_pending(self):
        products = [f'{i:05d}' for i in range(150)]
        cells = pd.DataFrame([('00001', 7, 0, 0, 1, 8, 0, 1), ('00150', 20, 0, 0, 1, 20, 0, 1)],
                            columns=['제품코드','입고예정수량','_공백재고위치행수','_중복재고위치행수',
                                     '_전체적용처행수','_전체적용처미입고','_전체적용처위치중복','_선택적용처행수'])
        with patch.object(orders, 'execute_bound_select', return_value=cells) as run:
            result = orders.get_expected_inbound_product_totals({
                '_capture_erp_order_recheck': True, 'date_from':'20261204', 'date_to':'20261209',
                'stock_cd_list':['00001'], 'pending_product_code_list':products,
            })
        self.assertNotIn('D.Rd18_Physic_Cd IN (', run.call_args.args[0])
        self.assertEqual(result['제품코드'].tolist(), ['00001'])
        self.assertEqual(result.attrs['erp_order_open_guard'], {'00001': (1,8,0)})

    def test_hospital_zero_saved_message_restores_parent_only_table(self):
        script = '''
import json
import streamlit as st
from app.services import hospital_order_calculation_service as hospital
from app.ui import chat_middleware as chat
from tools.check_hospital_order_calculation import parents
st.session_state['current_room']='fixture'
if 'restored' not in st.session_state:
    st.session_state['__sims_current_table_source_key']='previous'
    rows=parents().to_dict('records')
    for row in rows:
        row['실제 발주수량']=None
        row['계산상태']='수요/재고 사용자확인'
    import pandas as pd
    payload=hospital._no_allocations({'company_id':3}, {'df':pd.DataFrame(rows), 'meta':{'query_summary':'시험',
        'order_query_scope':{'company_id':3,'user_id':'42','epoch':7}, 'source_room_id':'fixture'}}, {}, {}, rows, ())
    chat.wire_chat_context({'room_id':'fixture','messages':[]})
    chat.push_sims_result_to_chat(payload,hospital.ACTION)
    message=st.session_state['__chat_history'][-1]
    st.session_state['restored']=json.loads(json.dumps(message,ensure_ascii=False,default=str))
st.session_state['__chat_rendered_sims_keys_this_run']=set()
chat.render_sims_chat_item(st.session_state['restored'])
'''
        scope = {'company_id':3,'user_id':'42','epoch':7}
        with patch('app.ui.ssai_login.get_current_user', return_value=SimpleNamespace(user_id=42)), \
             patch('app.ui.ssai_login.get_selected_company', return_value={'company_id':3}), \
             patch('app.db.mssql_client.get_current_company_id', return_value=3), \
             patch('app.services.erp_table_query_service.query_scope', return_value=scope):
            app = AppTest.from_string(script, default_timeout=20).run().run()
        self.assertFalse(list(app.exception), list(app.exception))
        self.assertEqual(app.session_state['restored']['meta']['result_status'], 'success')
        self.assertTrue(app.session_state['restored']['meta']['hospital_parent_only'])
        self.assertTrue(any('실제 배분 0행' in c.value for c in app.caption), str(app))
        self.assertTrue(app.dataframe)
        self.assertFalse(any('ERP 발주등록' in b.label for b in app.get('download_button')))

    def test_missing_erp_evidence_not_treated_as_zero(self):
        with patch.object(orders, 'execute_bound_select', return_value=pd.DataFrame()):
            with self.assertRaisesRegex(ValueError, '미입고 원천을 확인할 수 없습니다'):
                orders.get_expected_inbound_product_totals({'_capture_erp_order_recheck': True,
                    'date_from':date(2026,12,4), 'date_to':date(2026,12,9)})


if __name__ == '__main__':
    main()
