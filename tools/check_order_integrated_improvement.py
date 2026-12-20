"""DB-free order selection, source reuse, presentation and export contracts."""
from contextlib import ExitStack
from datetime import date, timedelta
from decimal import Decimal as D
from io import BytesIO
import re
import socket
import sqlite3
import time
import unittest
from unittest.mock import patch

import pandas as pd
import pyarrow as pa
import pyodbc
from streamlit.testing.v1 import AppTest

from app.services import order_calculation_service as service
from app.services import dashboard_inbound_facts_service as inbound
from app.services import order_vendor_recalculation as change
from app.ui import order_calculation_presentation as presentation
from app.ui.order_calculation_editor import _order_table_display_config
from tools import check_order_calculation_contract as fixture


def sources():
    params, data = fixture.fixture()
    params.update(order_date='2026-09-14', target_days=5, query_mode='전체')
    data['business_dates'] = [date(2026, 9, d) for d in range(1, 31) if date(2026, 9, d).weekday() < 5]
    data['demand']['당월 예상출고수량'] = D(90)
    data['contract_purchase_prices'] = {('00001','00007'):D(100)}
    data['suppliers']['master_order_vendor_code'] = '00101'
    data['suppliers']['master_order_vendor_name'] = 'registered vendor'
    history = []
    for vendor, quantity in [('00100', 10), ('00101', 50)]:
        for n in range(3):
            history.append(dict(제품코드='00001', 발주거래처코드=vendor, 발주일자=f'202609{10+n:02d}',
                                발주수량=D(quantity), 발주상태코드='1', 단가=D(100),
                                단가적용처코드='00007', 발주순번=str(n), 상세순번='1'))
    data['order_history_unit'] = pd.DataFrame(history)
    return params, data


class IntegratedOrder(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(pyodbc, 'connect', side_effect=AssertionError('No DB')))
        self.stack.enter_context(patch.object(socket.socket, 'connect', side_effect=AssertionError('No network')))

    def authority(self, **params):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript('''
        CREATE TABLE Rddbc040(Rd04_Physic_Cd TEXT,Rd04_Ven_Cd TEXT,Rd04_Orven_Cd TEXT);
        CREATE TABLE Rddbc030(Rd03_Ven_Cd TEXT,Rd03_Ven_Nm TEXT,Rd03_Sales_Man TEXT);
        CREATE TABLE Rddbc060(Rd06_User_Cd TEXT,Rd06_User_Nm TEXT);
        CREATE TABLE Rddbc110(Rd11_Physic_Cd TEXT,Rd11_Ven_Cd TEXT,Rd11_In_YyMmDd TEXT,
          Rd11_Io_Gu_Gcode TEXT,Rd11_Io_Gu TEXT,Rd11_Quantity NUMERIC,Rd11_Oquantity NUMERIC,
          Rd11_Supply_Price NUMERIC,Rd11_Stock_Cd_Gcode TEXT,Rd11_Stock_Cd TEXT);
        INSERT INTO Rddbc030 VALUES('001','삼진','S1'),('002','타사','S2');
        INSERT INTO Rddbc060 VALUES('S1','신민우'),('S2','다른담당자');
        INSERT INTO Rddbc040 VALUES('A','001','001'),('B','001','002'),('C','001','001');
        INSERT INTO Rddbc110 VALUES('A','002','20261204','0012','001',50,0,500,'0018','00001');
        INSERT INTO Rddbc110 VALUES('A','001','20261204','0012','001',5,0,50,'0018','00001');
        INSERT INTO Rddbc110 VALUES('B','001','20261204','0012','001',100,0,1000,'0018','00001');
        INSERT INTO Rddbc110 VALUES('C','001','20261204','0012','101',100,0,1000,'0018','00001');
        ''')
        sql, binds = inbound._scope_authority_sql(
            {'_order_selection_contract':True,'stock_cd_list':['00001'],**params},
            cutoff_date='20261207',vendor_lookback_days=90)
        sql = re.sub(r'%\((\w+)\)s', r':\1', sql.replace('dbo.', '').replace('WITH (NOLOCK)', ''))
        frame = pd.read_sql_query(sql, db, params=binds)
        return frame, binds

    def test_three_vendor_selection_roles_are_independent(self):
        authority, _ = self.authority(purchase_vendor_nm='삼진')
        base = pd.DataFrame({'제품코드':['A','B','C']})
        for key, expected in [('order_vendor_nm',['A','C']),('purchase_vendor_nm',['A','B']),('major_vendor_nm',['B','C'])]:
            actual = service.filter_base_by_order_scope(base,authority,{key:'삼진'})
            self.assertEqual(actual['제품코드'].tolist(),expected)
            self.assertEqual([r['product_code'] for r in authority.to_dict('records') if service.order_scope_row_matches({key:'삼진'},r)],expected)

    def test_registered_vendor_staff_not_major_or_registrar(self):
        authority, _ = self.authority()
        actual = service.filter_base_by_order_scope(pd.DataFrame({'제품코드':['A','B','C']}),authority,{'order_staff_nm':'신민우'})
        self.assertEqual(actual['제품코드'].tolist(),['A','C'])
        self.assertEqual(authority.loc[authority.product_code.eq('A'),'recent_inbound_vendor_staff_name'].iloc[0],'다른담당자')

    def test_inclusive_n_days_and_explicit_purchase_period_only(self):
        _, binds = self.authority(purchase_vendor_nm='삼진',purchase_date_from='20261001',purchase_date_to='20261031')
        self.assertEqual(binds['vendor_start'],(date(2026,12,7)-timedelta(days=89)).strftime('%Y%m%d'))
        self.assertEqual(binds['purchase_from'],'20261001')
        for days in (1,30,90):
            _,custom=inbound._scope_authority_sql({'_order_selection_contract':True},cutoff_date='20261207',vendor_lookback_days=days)
            self.assertEqual(custom['vendor_start'],(date(2026,12,7)-timedelta(days=days-1)).strftime('%Y%m%d'))
        frame, _ = self.authority(purchase_vendor_nm='삼진',purchase_date_from='20261001',purchase_date_to='20261031')
        self.assertFalse(frame.purchase_vendor_match.any())
        self.assertEqual(frame.loc[frame.product_code.eq('B'),'recent_inbound_vendor_code'].iloc[0],'001')

    def test_future_or_reversed_period_rejected(self):
        for start,end in [('20261208','20261208'),('20261201','20261101')]:
            with self.subTest(start=start), self.assertRaises(ValueError):
                self.authority(purchase_vendor_nm='삼진',purchase_date_from=start,purchase_date_to=end)

    def test_nlq_and_standalone_order_boundaries(self):
        from app.services.erp_table_nlq import resolve_registered_erp_table_nlq as resolve
        for word,key in [('발주처','order_vendor_nm'),('매입처','purchase_vendor_nm'),('대표매입처','major_vendor_nm')]:
            for action in ('발주계산','병원발주계산'):
                result=resolve(f'{action} {word} 삼진',today=date(2026,12,5))
                self.assertEqual(result['params'][key],'삼진')
                self.assertFalse(result['params'].get('_hospital_nlq_error'))
        result=resolve('지난달 발주계산 매입처 삼진',today=date(2026,12,5))
        self.assertEqual((result['params']['purchase_date_from'],result['params']['purchase_date_to']),('20261101','20261130'))
        self.assertNotIn('purchase_vendor_nm',resolve('발주조회 발주처 삼진',today=date(2026,12,5))['params'])
        params=resolve('발주계산 대표매입처코드 001',today=date(2026,12,5))['params']
        self.assertEqual(params['major_vendor_cd'],'001')
        self.assertNotIn('purchase_vendor_cd',params)
        self.assertNotIn('order_vendor_cd',params)

    def test_same_product_calculations_identical_for_selection_roles(self):
        params,data=sources()
        data['suppliers']['master_order_vendor_name']='same'
        data['suppliers']['recent_inbound_vendor_name']='same'
        data['suppliers']['purchase_vendor_match']=1
        results=[service.assemble_result({**params,key:'same'},data).iloc[0] for key in ('order_vendor_nm','major_vendor_nm','purchase_vendor_nm')]
        for row in results[1:]:
            for key in ('계산 발주수량','추천 발주수량','발주단위','발주단가','입고예정수량','재고수량'):
                self.assertEqual(row[key],results[0][key])

    def reprice_state(self, *, hospital=False):
        import streamlit as st
        params,data=sources()
        scope={'company_id':7,'user_id':'U','permission_epoch':1}
        self.stack.enter_context(patch.object(service,'get_current_company_id',return_value=7))
        self.stack.enter_context(patch('app.services.snapshot_product_information_service.product_information_cost_visible',return_value=False))
        self.stack.enter_context(patch('app.services.erp_table_query_service.query_scope',return_value=scope))
        self.stack.enter_context(patch.object(change,'_owner',return_value=('U','7','R')))
        result=service.get_order_calculation_result(params,source_loader=lambda q:data)
        entry=dict(owner=('U','7','R'),created=time.monotonic(),sources=data,allocations=None,selected=(),params=params,
                   query_scope=scope,products=frozenset(result['df']['제품코드']),
                   allocation_products=frozenset(result['df']['제품코드']))
        from app.services.order_procurement_policy import VERSION
        entry['policy_runtime_version'] = VERSION
        state={change.CACHE:{'token':entry}}
        self.stack.enter_context(patch.object(st,'session_state',state))
        meta={**result['meta'],change.TOKEN:'token',change.SCOPE:scope}
        return result['df'],meta,entry

    def test_vendor_change_keeps_products_stock_demand_pending_and_revalidates_unit(self):
        frame,meta,entry=self.reprice_state()
        before=frame.iloc[0]
        after=change.recalculate(frame,meta,'제품등록 발주처',confirmed_edits=True)
        row=after['df'].iloc[0]
        self.assertEqual(set(frame['제품코드']),set(after['df']['제품코드']))
        self.assertEqual(row['발주처코드'],'00101')
        self.assertEqual(row['발주단위'],50)
        self.assertNotEqual(row['추천 발주수량'],before['추천 발주수량'])
        for key in ('재고수량','입고예정수량','적용 필요예정수량','계산 발주수량','발주단가'):
            self.assertEqual(row[key],before[key])
        self.assertEqual(after['meta']['source_call_count'],0)
        self.assertEqual(row['실제 발주수량'],row['추천 발주수량'])
        self.assertEqual(row['발주공급가액'],D(5000))
        self.assertEqual(row['발주세액'],D(500))
        self.assertEqual(row['발주금액(부가세포함)'],D(5500))

    def test_reprice_rejects_unconfirmed_edits_missing_vendor_and_expiry(self):
        frame,meta,entry=self.reprice_state()
        with self.assertRaises(ValueError):
            change.recalculate(frame,meta,'제품등록 발주처')
        entry['created']-=1201
        with self.assertRaises(ValueError):
            change.recalculate(frame,meta,'제품등록 발주처',confirmed_edits=True)
        entry['created']=time.monotonic()
        entry['sources']['suppliers']['master_order_vendor_name']=float('nan')
        with self.assertRaises(ValueError):
            change.recalculate(frame,meta,'제품등록 발주처',confirmed_edits=True)
        entry['sources']['suppliers']['master_order_vendor_name']='registered vendor'
        entry['sources']['suppliers']['master_order_vendor_code']=''
        with self.assertRaises(ValueError):
            change.recalculate(frame,meta,'제품등록 발주처',confirmed_edits=True)

    def test_reprice_rejects_company_user_room_epoch_and_missing_scope(self):
        frame,meta,entry=self.reprice_state()
        for owner in [('U','8','R'),('other','7','R'),('U','7','other')]:
            with patch.object(change,'_owner',return_value=owner),self.assertRaises(ValueError):
                change.recalculate(frame,meta,'제품등록 발주처',confirmed_edits=True)
        with patch('app.services.erp_table_query_service.query_scope',side_effect=PermissionError),self.assertRaises(PermissionError):
            change.recalculate(frame,meta,'제품등록 발주처',confirmed_edits=True)
        with self.assertRaises(PermissionError):
            change.recalculate(frame,{**meta,change.SCOPE:None},'제품등록 발주처',confirmed_edits=True)

    def test_reprice_rejects_old_policy_cache_without_weakening_scope(self):
        frame, meta, entry = self.reprice_state()
        entry.pop('policy_runtime_version')
        with self.assertRaisesRegex(ValueError, '업무정책 변경 전'):
            change.recalculate(frame, meta, '제품등록 발주처', confirmed_edits=True)

    def test_hospital_reprice_conserves_budget_and_actual_export_vendor(self):
        from app.services import hospital_order_calculation_service as hospital
        from app.services import order_excel_export as export
        from tools import check_hospital_order_calculation as allocation_fixture
        frame,meta,entry=self.reprice_state()
        data=allocation_fixture.sources()
        data['contract_scope']={('00001',code) for code in ('80001','80002')}
        for key in ('sales','orders'):
            data[key]=data[key].loc[data[key]['product'].eq('P1')].assign(product='00001')
        allocation=hospital.allocate(frame,company=7,**{k:data[k] for k in ('master','sales','orders','contracts')})
        allocation.attrs[hospital.REFERENCE_ATTR]=frame.to_dict('records')
        entry['allocations']=data
        updated=change.recalculate(allocation,meta,'제품등록 발주처',confirmed_edits=True)
        self.assertEqual(sum(updated['df']['실제 발주수량']),50)
        self.assertEqual(set(updated['df']['발주처코드']),{'00101'})
        parents=pd.DataFrame(updated['df'].attrs[hospital.REFERENCE_ATTR])
        self.assertEqual(sum(parents['실제 발주수량']),50)
        projected=export.project_orders(updated['df'],company_id=7,hospital=True)
        self.assertEqual(set(projected['발주처코드']),{'00101'})
        self.assertEqual(sum(projected['수량']),50)

    def test_newly_orderable_contract_pairs_are_verified_once_not_assumed_zero(self):
        from app.services import hospital_order_calculation_service as hospital
        from tools import check_hospital_order_calculation as allocation_fixture
        data=allocation_fixture.sources()
        parent=allocation_fixture.parents().iloc[:1].copy()
        for key in ('sales','orders'):
            data[key]=data[key].loc[data[key]['product'].eq('P1')].copy()
        data['contract_scope']=set()
        with patch.object(hospital,'_load_contract_products',return_value=pd.DataFrame()) as load:
            verified=hospital.complete_allocation_contracts(data,parent,{'company_id':3},date(2026,11,16),())
            self.assertEqual(load.call_count,2)
            self.assertEqual(verified['contract_scope'],{('P1','80001'),('P1','80002')})
            again=hospital.complete_allocation_contracts(verified,parent,{'company_id':3},date(2026,11,16),())
            self.assertEqual(load.call_count,2)
            self.assertEqual(again['contracts'],data['contracts'])
        pd.testing.assert_frame_equal(verified['sales'],data['sales'])
        pd.testing.assert_frame_equal(verified['orders'],data['orders'])

    def test_filtered_hospital_result_does_not_restore_hidden_parent_scope(self):
        from app.services import hospital_order_calculation_service as hospital
        from tools import check_hospital_order_calculation as allocation_fixture
        frame,meta,entry=self.reprice_state()
        data=allocation_fixture.sources()
        for key in ('sales','orders'):
            data[key]=data[key].loc[data[key]['product'].eq('P1')].assign(product='00001')
        data['contract_scope']={('00001',c) for c in ('80001','80002')}
        allocation=hospital.allocate(frame,company=7,**{k:data[k] for k in ('master','sales','orders','contracts')})
        hidden=frame.assign(제품코드='hidden')
        allocation.attrs[hospital.REFERENCE_ATTR]=pd.concat([frame,hidden],ignore_index=True).to_dict('records')
        keys=frozenset(allocation.loc[:,list(hospital.ALLOCATION_KEY)].itertuples(index=False,name=None))
        entry.update(allocations=data,row_keys=keys | {('hidden-origin-row',)},
                     allocation_products=frozenset(('00001','hidden')))
        updated=change.recalculate(allocation,meta,'제품등록 발주처',confirmed_edits=True)
        self.assertEqual({r['제품코드'] for r in updated['df'].attrs[hospital.REFERENCE_ATTR]},{'00001'})
        self.assertEqual(set(updated['df']['제품코드']),{'00001'})

    def test_company_change_clears_recalculation_sources(self):
        import streamlit as st
        from app.ui.ssai_login import _clear_company_dependent_state
        state={change.CACHE:{'secret-source':object()},'sims_export_tables':{'K':pd.DataFrame()}}
        with patch.object(st,'session_state',state), \
             patch('app.services.dashboard_request_coordinator.invalidate_dashboard_session_state',return_value=0), \
             patch('app.sims.views.dashboard_lite.clear_dashboard_lite_session_state'):
            _clear_company_dependent_state()
        self.assertNotIn(change.CACHE,state)
        self.assertFalse(state['sims_export_tables'])

    def test_real_result_controls_apply_and_reset_edits_without_queries(self):
        from types import SimpleNamespace
        from app.ui import chat_middleware as chat
        posted=[]
        self.stack.enter_context(patch.object(service,'get_current_company_id',return_value=7))
        self.stack.enter_context(patch('app.db.mssql_client.get_current_company_id',return_value=7))
        self.stack.enter_context(patch('app.services.erp_table_query_service.query_scope',return_value={'company_id':7,'user_id':'U'}))
        self.stack.enter_context(patch.object(change,'_owner',return_value=('U','7','R')))
        self.stack.enter_context(patch('app.ui.ssai_login.get_current_user',return_value=SimpleNamespace(user_id='U')))
        self.stack.enter_context(patch('app.ui.ssai_login.get_selected_company',return_value={'company_id':7}))
        def publish(result, action):
            import streamlit as st
            published = chat.wssz(result, action)
            if published and published.get('table_key'):
                posted.append(result)
                st.session_state['payload'] = {**result, 'meta':published}
            return published
        self.stack.enter_context(patch.object(chat,'push_sims_result_to_chat',side_effect=publish))
        script='''
import streamlit as st
from tools.check_order_integrated_improvement import sources
from app.services.order_calculation_service import get_order_calculation_result
from app.ui.order_calculation_editor import apply_actual_edits, render_actual_quantity_editor
st.session_state['current_room']='R'
st.session_state.setdefault('chat_rooms',[{'id':'R','history':[], 'messages':[]}])
if 'payload' not in st.session_state:
    params,data=sources()
    result=get_order_calculation_result(params,source_loader=lambda q:data)
    result['meta'].update(table_key='K',query_scope={'company_id':7,'user_id':'U'})
    st.session_state['payload']=result
    edited=apply_actual_edits(result['df'],result['df'].head(1),{0:{'실제 발주수량':1}})
    st.session_state['sims_export_tables']={'K':edited}
    st.session_state['sims_tables']={'K':result['df_display']}
    st.session_state['__sims_current_table_source_key']='K'
    st.session_state['__sims_export_table_provenance_by_key']={'K':dict(user_id='U',company_id='7',room_id='R',action='발주 계산',table_key='K')}
result=st.session_state['payload']
render_actual_quantity_editor(result,result['meta'],download_uid='K')
'''
        app=AppTest.from_string(script,default_timeout=30).run()
        self.assertFalse(list(app.exception))
        self.assertEqual(app.session_state['sims_export_tables']['K'].iloc[0]['실제 발주수량'],1)
        app.radio[0].set_value('제품등록 발주처')
        app.button[0].click().run()
        self.assertFalse(posted)
        self.assertEqual(app.session_state['sims_export_tables']['K'].iloc[0]['실제 발주수량'],1)
        app.checkbox[0].check()
        app.button[0].click().run()
        self.assertFalse(list(app.exception))
        self.assertEqual(len(posted),1)
        self.assertEqual(posted[0]['df'].iloc[0]['발주단위'],50)
        self.assertEqual(posted[0]['meta']['source_call_count'],0)
        first_key = app.session_state['__sims_current_table_source_key']
        self.assertNotEqual(first_key, 'K')
        self.assertEqual(app.session_state['sims_export_tables'][first_key].iloc[0]['발주처코드'], '00101')
        app.radio[0].set_value('대표매입처')
        self.assertFalse(list(app.checkbox))
        app.button(key='order_vendor_cancel::'+first_key).click().run()
        self.assertFalse(list(app.exception))
        self.assertEqual(len(posted), 1)
        self.assertEqual(app.radio[0].value, '제품등록 발주처')
        app.radio[0].set_value('대표매입처')
        app.button(key='order_vendor_apply::'+first_key).click().run()
        self.assertFalse(list(app.exception))
        self.assertEqual(len(posted), 2)
        self.assertEqual(posted[-1]['meta']['actual_vendor_basis'], '대표매입처')

    def test_display_max_two_decimals_null_codes_percent_and_precision(self):
        source=pd.DataFrame({'제품코드':['00001','00002','00003'],'적용 필요예정수량':[D('620.8335030300946'),D(0),None],
                             '월 기준 예상수량':[D('12.34567'),D(-2),None],'추세증감률':[D('12.3456'),D(0),None]})
        saved=source.copy(deep=True)
        for editing in (False,True):
            view,config,_=_order_table_display_config(source,editing=editing)
            for col in ('적용 필요예정수량','월 기준 예상수량','추세증감률'):
                self.assertEqual(view[col].dropna().tolist(), [float(v) for v in source[col].dropna()])
                self.assertTrue(pd.isna(view.at[2,col]))
                self.assertEqual(config[col]['type_config']['format'], '%,.2f%%' if col=='추세증감률' else '%,.2f')
            self.assertEqual(config['적용 필요예정수량']['label'],'적정재고 수량')
            self.assertEqual(config['월 기준 예상수량']['label'],'월 매출예상수량')
            self.assertEqual(config['월 기준 예상수량']['alignment'],'right')
            pa.Table.from_pandas(view)
        pd.testing.assert_frame_equal(source,saved)
        self.assertEqual(presentation.explanation('필요 620.8335030300946, 코드 04247'), '필요 620.83, 코드 04247')

    def test_help_popover_and_real_editor_app(self):
        frame,meta,_=self.reprice_state()
        # Use a genuine Streamlit widget rendering run, not only a formatter call.
        app=AppTest.from_string("from app.ui.order_calculation_presentation import render_help\nrender_help()\n").run()
        self.assertFalse(list(app.exception))
        self.assertTrue(any('620.83' in m.value for m in app.markdown))
        self.assertGreaterEqual(len(presentation.HELP),24)

    def test_general_excel_titles_numeric_precision_and_erp_layout_unchanged(self):
        from app.ui.chat_middleware import _make_table_downloads
        from openpyxl import load_workbook
        frame,_,_=self.reprice_state()
        frame['적용 필요예정수량']=D('620.8335030300946')
        raw=frame.iloc[0]['적용 필요예정수량']
        _,stream=_make_table_downloads(frame)
        workbook=load_workbook(BytesIO(stream.getvalue()))
        sheet=workbook['SIMS']
        labels=[c.value for c in sheet[1]]
        self.assertIn('적정재고 수량',labels)
        self.assertNotIn('적용 필요예정수량',labels)
        cell=sheet.cell(2,labels.index('적정재고 수량')+1)
        self.assertEqual(cell.data_type,'n')
        self.assertAlmostEqual(cell.value,float(raw))
        self.assertIn('0.##',cell.number_format)
        self.assertEqual(frame.iloc[0]['적용 필요예정수량'],raw)


if __name__=='__main__':
    unittest.main()
