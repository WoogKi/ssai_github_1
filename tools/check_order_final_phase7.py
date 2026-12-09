"""발주 유형 확인과 발주처 적용 전후 표시 계약."""
import sys
from pathlib import Path
from datetime import date
from unittest.mock import patch
from contextlib import ExitStack
from types import SimpleNamespace
import logging
import ast
import time

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services.io_nlq import resolve_io_nlq
from app.sims.nlq.nlq_router import _try_handle_io_nlq
from app.ui.order_calculation_editor import _order_table_display_config, _order_readonly_styles
from app.ui.order_calculation_presentation import quantity_text
from app.services.order_vendor_recalculation import _change_counts
from app.services import order_vendor_recalculation as vendor


def partition(message):
    p = Path(__file__).resolve().parents[1] / 'app/Lmstudio_SSAI_chat_main.py'
    tree = ast.parse(p.read_text(encoding='utf-8-sig'))
    functions = {'_partition_message_payload','_compact_partition_value','_clip_partition_text','_json_sanitize'}
    constants = {'_CHAT_PARTITION_META_ALLOW_KEYS','_CHAT_PARTITION_MESSAGE_ALLOW_KEYS','CHAT_PERSISTENCE_DROP_KEYS'}
    tree.body = [n for n in tree.body if getattr(n,'name','') in functions or
                 isinstance(n,ast.Assign) and isinstance(n.targets[0],ast.Name) and n.targets[0].id in constants]
    ns = dict(Any=object,pd=pd,_CHAT_PARTITION_META_TEXT_LIMIT=8000,_CHAT_PARTITION_TEXT_LIMIT=20000)
    exec(compile(tree,str(p),'exec'),ns)
    return ns['_partition_message_payload'](message)


def main():
    scope = {'company_id':3,'user_id':'검증','epoch':'세션'}
    owner = ('검증','3','대화방')
    for action in ('발주 계산','병원발주계산'):
        live = {'action':action,'table_key':'표','actual_vendor_basis':'제품등록 발주처',
                'row_count_total':1301,vendor.SCOPE:scope,vendor.TOKEN:'최초원본','source_room_id':'대화방'}
        stored = partition({'action':action,'type':'table','meta':live})['meta']
        assert stored['row_count_total']==1301 and stored[vendor.SCOPE]==scope and vendor.TOKEN not in stored
        state={vendor.CACHE:{'최초원본':{'created':time.monotonic(),'owner':owner,'query_scope':scope}}}
        with patch('streamlit.session_state',state),patch.object(vendor,'_owner',return_value=owner):
            vendor.bind_table(live,dict(user_id='검증',company_id='3',room_id='대화방',table_key='표'))
            assert vendor.session_token(stored)=='최초원본'
            assert vendor.session_token({**stored,'table_key':'다른표'}) is None
            assert vendor.session_token({**stored,vendor.SCOPE:{**scope,'epoch':'다른세션'}}) is None
            with patch.object(vendor,'_owner',return_value=('검증','3','다른방')):
                assert vendor.session_token(stored) is None
    for alias in ('병워발주계산', '병워 발주 계산', '병워별 발주계산'):
        plan = resolve_io_nlq(alias + ' 재고위치 전주', today=date(2026, 12, 8))
        assert plan['action'] == '병원발주계산' and plan['params']['stock_nm_list'] == ['전주']
    for prompt in ('병웡발주계산 재고위치 전주', '일반발주계산 또는 병원발주계산'):
        with patch('app.ui.chat_middleware.push_sims_result_to_chat') as send:
            assert _try_handle_io_nlq(prompt, room={}, session_state={}, make_ts=lambda: '',
                                     next_seq=lambda: 1, logger=logging.getLogger('시험'))
            payload = send.call_args.args[0]
            assert payload['meta']['service_call_skipped'] and payload['meta']['source_call_count'] == 0
    assert quantity_text('145121.0') == '145,121' and quantity_text('0.0') == '0'
    frame = pd.DataFrame({'제품코드':['01','02'], '발주처코드':['0001','0002'], '발주단위':[None,2],
                          '발주단가':[None,0], '추천 발주수량':[10,0]})
    other = frame.copy()
    other.loc[0,'발주처코드'] = '0003'
    other.loc[0,'발주단가'] = 0
    assert _change_counts(frame,other.iloc[::-1]) == {'발주처':1,'단위':0,'단가':1,'추천수량':0}
    for editing in (True,False):
        view, config, _ = _order_table_display_config(frame, editing=editing)
        assert view.at[0,'발주단위'] == '미확정' and '10' in config['발주단위']['help']
        assert 'color:#dc2626' in _order_readonly_styles(view,editing=editing).at[0,'발주단위']
    assert pd.isna(frame.at[0,'발주단위'])
    print('발주 유형·원본 보존·수량 표시·변경 집계 검증 통과')


def hospital_ui():
    from streamlit.testing.v1 import AppTest
    from app.services.order_excel_export import project_orders
    script = """
import streamlit as st
from app.services import hospital_order_calculation_service as h, order_vendor_recalculation as v
from app.ui import chat_middleware as chat
from app.ui.hospital_order_calculation_display import render_hospital_order_table
from tools.check_order_integrated_improvement import sources
from tools.check_hospital_order_calculation import sources as allocation_sources
from tools.check_order_final_phase7 import partition
s=st.session_state
s['current_room']='방'
s.setdefault('chat_rooms',[{'id':'방','history':[], 'messages':[]}])
if not s.get('__sims_current_table_source_key'):
    params, raw = sources()
    parent = h.base.get_order_calculation_result(params,source_loader=lambda q:raw, parent_references={})
    data = allocation_sources()
    for k in ('sales','orders'):
        data[k]=data[k].loc[data[k]['product'].eq('P1')].assign(product='00001')
    data['contract_scope']={('00001',c) for c in ('80001','80002')}
    frame=h.allocate(parent['df'],company=7,**{k:data[k] for k in ('master','sales','orders','contracts')})
    frame.attrs[h.REFERENCE_ATTR]=parent['df'].to_dict('records')
    frame.attrs[h.ORIGINAL_ATTR]=frame.to_dict('records')
    p={**parent,'action':h.ACTION,'table':h.TABLE,'df':frame,'df_display':frame,
       'columns':list(frame),'records':frame.to_dict('records'),'meta':{**parent['meta'],
       'row_count_total':len(frame),'hospital_order_calculation':True,'order_calculation_editable':False}}
    v.remember(p,raw,allocations=data)
    chat.wssz(p,h.ACTION)
msg=partition(s['chat_rooms'][0]['messages'][-1])
render_hospital_order_table(msg,msg['meta'],download_uid=msg['meta']['table_key'])
"""
    with ExitStack() as stack:
        for path,value in (
            ('app.services.erp_table_query_service.query_scope',{'company_id':7,'user_id':'시험','epoch':'세션'}),
            ('app.ui.ssai_login.get_current_user',SimpleNamespace(user_id='시험')),
            ('app.ui.ssai_login.get_selected_company',{'company_id':7}),
            ('app.services.order_calculation_service.get_current_company_id',7),
            ('app.db.mssql_client.get_current_company_id',7),
            ('app.services.snapshot_product_information_service.product_information_cost_visible',False)):
            stack.enter_context(patch(path,return_value=value))
        app=AppTest.from_string(script,default_timeout=45).run()
        assert not app.exception, app.exception
        initial=app.session_state['__sims_current_table_source_key']
        app.radio[0].set_value('제품등록 발주처')
        assert not app.checkbox
        app.button(key='order_vendor_cancel::'+initial).click().run()
        assert not app.exception and app.session_state['__sims_current_table_source_key']==initial
        for basis,code in (('제품등록 발주처','00101'),('대표매입처','00100')):
            key=app.session_state['__sims_current_table_source_key']
            app.radio[0].set_value(basis)
            assert not app.checkbox
            app.button(key='order_vendor_apply::'+key).click().run()
            assert not app.exception,app.exception
            new=app.session_state['__sims_current_table_source_key']
            assert key!=new,[w.value for w in app.warning]
            assert app.radio[0].value==basis
            frame=app.session_state['sims_export_tables'][new]
            assert set(project_orders(frame,company_id=7,hospital=True)['발주처코드'])=={code}


if __name__ == '__main__':
    main()
    hospital_ui()
