"""Exercise the real source resolver and result actions without ERP/central DB access."""
import socket
import hashlib
import json
from contextlib import ExitStack
from io import BytesIO
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile

import pandas as pd
import pyodbc
from openpyxl import load_workbook
from streamlit.testing.v1 import AppTest

from app.services import order_calculation_service as calculation, order_excel_export as export
from app.ui import chat_middleware as chat, order_excel_export as ui, ssai_login as login
from tools.check_order_excel_export import orders, hospital


def full_source(mode):
    is_hospital=mode in ('hospital275','hospital3')
    count=6 if mode in ('general3','hospital3') else 275 if is_hospital else 351 if mode=='preview' else 288
    original=hospital.h.allocate(hospital.parents(),company=3,**hospital.sources()) if is_hospital else orders()
    frame=pd.concat([original.iloc[:1]]*count,ignore_index=True)
    frame['제품코드']=[f'{i:05d}' for i in range(count)]
    if mode in ('general3','hospital3'):
        frame['발주처코드']=[f'{i%3+1:05d}' for i in range(count)]
        frame['발주처']=[f'검증발주처{i%3+1}' for i in range(count)]
    frame.attrs={}
    if is_hospital:
        parents=pd.concat([hospital.parents().iloc[:1]]*count,ignore_index=True)
        parents['제품코드']=frame['제품코드']
        parents['발주처코드']=frame['발주처코드']
        parents['발주처']=frame['발주처']
        frame.attrs[hospital.h.REFERENCE_ATTR]=parents.to_dict('records')
    return frame


SCRIPT='''
import json
from decimal import Decimal
import time
import streamlit as st
from tools.check_order_excel_button import full_source
from app.ui import chat_middleware as chat
from app.services import order_vendor_recalculation as vendor
from app.services.business_calendar_service import kst_today
mode=st.selectbox('시험', ['general288','hospital275','general3','hospital3','preview','partial','expired','foreign','large','unbound','noexport'],key='qa_mode')
quantity=st.number_input('최종 수량',min_value=0,value=17,step=1)
st.session_state['current_room']='room'
st.session_state['__sims_current_table_source_key']='other' if st.session_state.get('qa_inactive') else 'table'
frame=full_source(mode)
frame.at[0,'실제 발주수량']=Decimal(quantity)
action='병원발주계산' if mode.startswith('hospital') else '발주 계산'
display=frame.head(30).copy() if mode in ('preview','partial') else frame.copy()
stored=frame.head(50).copy() if mode=='partial' else frame
meta=dict(table_key='table',user_id='42',company_id=3,room_id='room',row_count_total=len(frame),
          order_query_scope={'company_id':3,'user_id':'42','epoch':7},
          download_row_count=len(frame),download_column_count=len(frame.columns),
          download_columns=list(frame.columns),hospital_order_calculation=mode.startswith('hospital'))
token='fixture-'+mode
scope=meta['order_query_scope']
meta[vendor.TOKEN]=token
st.session_state[vendor.CACHE]={token:dict(owner=('42','3','room'), table_key='table', query_scope=scope,
    sources={'erp_order_recheck':(time.monotonic(), {}, {}),
             'input_order_date':'2026-01-01' if st.session_state.get('qa_past') else kst_today().isoformat()})}
st.session_state[vendor.LATEST]=token if not st.session_state.get('qa_historical') else 'newer'
item=dict(action=action,table_key='table',meta=meta,df=display if mode!='expired' else None)
owner=dict(user_id='42',company_id='4' if mode=='foreign' else '3',room_id='room',
           action=action,table_key='table',rows=len(stored),columns=list(stored))
st.session_state['sims_export_tables']={} if mode=='expired' else {'table':stored}
st.session_state['__sims_export_table_provenance_by_key']={} if mode=='unbound' else {'table':owner}
source=chat._resolve_payload_full_download_source(item,meta,display_df=display)
st.session_state['qa_status']=source['source_status']
st.session_state['qa_source_rows']=source['source_rows']
chat._render_sims_result_actions_lazy(key_suffix='qa',table_key='table',download_df=source['df'],
    csv_name='original.csv',xlsx_name='original.xlsx',prompt='fixture',clicked_action=action,
    clicked_meta=meta,expected_rows=len(frame),display_rows=len(display),source_status=source['source_status'])
'''


class OrderButton(TestCase):
    def setUp(self):
        self.stack=ExitStack()
        self.addCleanup(self.stack.close)
        guard=AssertionError('DB-free test: no connections allowed')
        self.stack.enter_context(patch.object(pyodbc,'connect',side_effect=guard))
        self.stack.enter_context(patch.object(socket.socket,'connect',side_effect=guard))
        self.stack.enter_context(patch.object(socket,'create_connection',side_effect=guard))
        self.calculation=self.stack.enter_context(patch.object(calculation,'get_order_calculation_result',side_effect=AssertionError('no recalculation')))
        self.stack.enter_context(patch.object(hospital.h,'get_hospital_order_calculation_result',side_effect=AssertionError('no recalculation')))
        self.stack.enter_context(patch.object(login,'get_current_user',return_value=SimpleNamespace(user_id=42)))
        self.stack.enter_context(patch.object(login,'get_selected_company',return_value={'company_id':3}))
        self.stack.enter_context(patch.object(hospital.h,'get_current_company_id',return_value=3))
        self.stack.enter_context(patch.object(chat,'_select_sims_analysis_ctx_for_table',return_value=({},'fixture')))
        self.stack.enter_context(patch.object(chat,'_get_sims_download_lazy_threshold_rows',side_effect=self.threshold))
        self.stack.enter_context(patch.object(chat,'_get_sims_excel_eager_max_cells',return_value=10**9))
        self.stack.enter_context(patch.object(ui,'query_scope',side_effect=self.scope))
        self.guard=self.stack.enter_context(patch.object(ui,'verify_erp_open_orders'))
        self.stack.enter_context(patch('app.services.erp_table_query_service.query_scope', side_effect=self.scope))

    @staticmethod
    def threshold():
        return 1 if chat.st.session_state.get('qa_large') else 10**9

    @staticmethod
    def scope(*args,**kwargs):
        if chat.st.session_state.get('qa_mode')=='noexport' and (kwargs.get('export') or args and args[0]=='EXPORT_EXCEL'):
            raise PermissionError('EXPORT_EXCEL denied')
        return dict(company_id=3,user_id='42',epoch=7)

    def app(self,mode):
        app=AppTest.from_string(SCRIPT,default_timeout=30).run()
        if mode!='general288':
            if mode=='large':
                app.session_state['qa_large']=True
                app.session_state['__sims_download_bytes::order_erp::qa']=None
                app.session_state['__sims_download_bytes::qa']=None
                app.session_state['__sims_download_ready::qa']=False
            app.selectbox[0].set_value(mode).run()
        self.prepare(app)
        self.assertFalse(list(app.exception),list(app.exception))
        self.calculation.assert_not_called()
        return app

    def prepare(self,app):
        button=next((b for b in app.button if b.label=='미입고 확인 및 ERP 등록자료 준비'),None)
        if button:
            button.click().run()

    def labels(self,app):
        return [b.proto.label for b in app.get('download_button')]

    def artifact(self,app):
        return app.session_state['__sims_download_bytes::order_erp::qa']['artifact']

    def verify_excel(self,app,count):
        artifact=self.artifact(app)
        self.assertEqual(artifact.mime,'application/zip')
        with ZipFile(BytesIO(artifact.data)) as archive:
            self.assertEqual(len(archive.namelist()),artifact.vendor_count+1)
            data=archive.read(artifact.members[0])
        book=load_workbook(BytesIO(data))
        rows=list(book['Sheet1'].values)
        self.assertEqual(len(rows)-1,count)
        self.assertTrue(all(r[3] is None and r[6]=='ssai' for r in rows[1:]))
        self.assertEqual(book['Sheet1']['C2'].data_type,'s')
        book.close()
        return rows

    def all_buttons(self,app):
        self.assertTrue({'CSV 저장','EXCEL 저장','ERP 발주등록 Excel 다운로드'}.issubset(self.labels(app)),self.labels(app))
        self.assertEqual(self.labels(app).count('ERP 발주등록 Excel 다운로드'),1)
        self.assertTrue(any(b.label=='LLM 분석' for b in app.button))

    def test_general_288_complete_display(self):
        app=self.app('general288')
        self.assertEqual(app.session_state['qa_status'],'complete_display')
        self.all_buttons(app)
        rows=self.verify_excel(app,288)
        self.assertEqual({r[2] for r in rows[1:]},{'50001'})
        self.assertEqual({r[8] for r in rows[1:]},{'재고적용거래처'})

    def test_hospital_275_complete_display(self):
        app=self.app('hospital275')
        self.assertEqual(app.session_state['qa_status'],'complete_display')
        self.all_buttons(app)
        rows=self.verify_excel(app,275)
        self.assertEqual({r[2] for r in rows[1:]},set(full_source('hospital275')['배분 재고적용처코드']))

    def test_preview_uses_verified_351_rows(self):
        app=self.app('preview')
        self.assertEqual(app.session_state['qa_status'],'full')
        self.verify_excel(app,351)
        self.all_buttons(app)

    def test_partial_expired_foreign_and_unbound_block(self):
        for mode in ('partial','expired','foreign','unbound'):
            with self.subTest(mode=mode):
                app=self.app(mode)
                self.assertNotIn('ERP 발주등록 Excel 다운로드',self.labels(app))

    def test_large_excel_prepare_is_independent(self):
        app=self.app('large')
        self.assertIn('ERP 발주등록 Excel 다운로드',self.labels(app))
        self.assertNotIn('EXCEL 저장',self.labels(app))
        original=self.artifact(app).data
        next(b for b in app.button if b.label=='Excel 다운로드 준비').click().run()
        self.assertFalse(list(app.exception),list(app.exception))
        self.all_buttons(app)
        self.assertEqual(self.artifact(app).data,original)

    def test_edited_quantity_replaces_cached_file(self):
        app=self.app('general288')
        before=self.artifact(app).data
        app.number_input[0].set_value(19).run()
        self.assertFalse(list(app.exception),list(app.exception))
        self.assertNotIn('ERP 발주등록 Excel 다운로드',self.labels(app))
        self.prepare(app)
        rows=self.verify_excel(app,288)
        self.assertEqual(rows[1][4],19)
        self.assertNotEqual(self.artifact(app).data,before)
        self.all_buttons(app)

    def test_export_permission_denied(self):
        app=self.app('noexport')
        self.assertNotIn('ERP 발주등록 Excel 다운로드',self.labels(app))

    def test_single_button_downloads_four_workbooks_for_three_vendors(self):
        for mode in ('general3','hospital3'):
            with self.subTest(mode=mode):
                app=self.app(mode)
                self.all_buttons(app)
                self.verify_excel(app,6)
                self.assertEqual(self.artifact(app).vendor_count,3)
                self.assertEqual(len(self.artifact(app).members),4)

    def test_legacy_single_excel_and_vendor_only_zip_cache_are_rebuilt(self):
        for mime in ('application/vnd.openxmlformats-officedocument.spreadsheetml.sheet','application/zip'):
            with self.subTest(mime=mime):
                app=self.app('general288')
                frame=full_source('general288')
                frame.at[0,'실제 발주수량']=17
                context=dict(user_id='42',company_id='3',room_id='room',action='발주 계산',table_key='table')
                projected=export.project_orders(frame,company_id=3)
                legacy_signature=hashlib.sha256(json.dumps([context,projected.to_dict('records')],
                    ensure_ascii=False,sort_keys=True).encode()).hexdigest()
                app.session_state['__sims_download_bytes::order_erp::qa']=dict(signature=legacy_signature,
                    scope=dict(company_id=3,user_id='42',epoch=7),
                    artifact=SimpleNamespace(data=b'legacy-file',mime=mime,filename='legacy',members=('old.xlsx',)))
                app.run()
                self.assertFalse(list(app.exception),list(app.exception))
                self.prepare(app)
                self.verify_excel(app,288)
                self.assertEqual(len(self.artifact(app).members),2)
                self.all_buttons(app)

    def test_latest_source_and_live_open_orders_are_required(self):
        app=AppTest.from_string(SCRIPT,default_timeout=30).run()
        self.guard.assert_not_called()
        self.guard.side_effect=ValueError('계산 이후 ERP 미입고가 달라진 제품 1개가 있습니다. 다시 계산하세요.')
        self.prepare(app)
        self.guard.assert_called_once()
        self.assertNotIn('ERP 발주등록 Excel 다운로드',self.labels(app))
        self.assertTrue(any('다시 계산' in x.value for x in app.warning))
        app.session_state['qa_historical']=True
        app.run()
        self.assertFalse(any(b.label=='미입고 확인 및 ERP 등록자료 준비' for b in app.button))
        self.assertIn('EXCEL 저장',self.labels(app))
        app.session_state['qa_historical']=False
        app.session_state['qa_past']=True
        app.run()
        self.assertFalse(any(b.label=='미입고 확인 및 ERP 등록자료 준비' for b in app.button))
        self.assertIn('EXCEL 저장',self.labels(app))

    def test_different_query_disables_erp_even_without_new_order_token(self):
        for mode in ('general3', 'hospital3'):
            with self.subTest(mode=mode):
                app = self.app(mode)
                prior_checks = self.guard.call_count
                app.session_state['qa_inactive'] = True
                app.run()
                self.assertFalse(list(app.exception))
                self.assertNotIn('ERP 발주등록 Excel 다운로드', self.labels(app))
                self.assertFalse(any(b.label == '미입고 확인 및 ERP 등록자료 준비' for b in app.button))
                self.assertTrue({'CSV 저장', 'EXCEL 저장'}.issubset(self.labels(app)))
                self.assertEqual(self.guard.call_count, prior_checks)


if __name__=='__main__':
    import unittest
    unittest.main()
