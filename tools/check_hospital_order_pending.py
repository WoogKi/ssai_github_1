"""DB-free application-scope, parent calculation and real Panel adapter regressions."""
from contextlib import ExitStack
from decimal import Decimal as D
from unittest import TestCase
from unittest.mock import Mock, patch
import socket

import pandas as pd
import pyodbc
from streamlit.testing.v1 import AppTest

from app.services import hospital_order_calculation_service as h
from tools import check_hospital_order_calculation as hospital_fixture
from tools import check_order_pending_staff as pending_fixture
from tools.check_order_ui_nlq_parity import stock_authority_fixture


class HospitalPending(TestCase):
    def setUp(self):
        self.stack=ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(pyodbc,'connect',side_effect=AssertionError('No ERP/central DB connection')))
        self.stack.enter_context(patch.object(socket.socket,'connect',side_effect=AssertionError('No network')))
        self.fixture=pending_fixture.PendingStaff('runTest')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def test_hospital_pending_includes_both_stock_and_cost_application_pairs(self):
        self.fixture.db.execute('DELETE FROM head')
        self.fixture.db.execute('DELETE FROM detail')
        self.fixture.add(quantity=555)
        self.fixture.add(quantity=55,cost='hospital-cost',application='hospital-stock')
        self.fixture.add(quantity=20,cost='different-cost')
        params=pending_fixture.request()
        general,_=self.fixture.totals(h.base.build_pending_params(params))
        hospital,(sql,_)=self.fixture.totals(h.base.build_pending_params(params,all_applications=True))
        self.assertEqual(general.iloc[0]['입고예정수량'],555)
        self.assertEqual(hospital.iloc[0]['입고예정수량'],630)
        where=sql.split('\nWHERE ',1)[-1]
        self.assertNotIn('D.Rd18_Cost_Apply_Cd = ?',where)
        self.assertNotIn('D.Rd18_Stock_Apply_Cd = ?',where)
        self.assertNotIn('H.Rd17_DamDang',where)
        self.assertEqual(params['stock_apply_cd'],'50001')

    def test_all_applications_keeps_dates_locations_products_status_and_partial_receipts(self):
        self.fixture.add(quantity=100,bonus=5,received=40,status='2',application='hospital',cost='hospital')
        for kwargs in ({'status':'3'},{'stock':'wrong'},{'day':'20261101'},{'day':'20261208'},
                       {'product':'other'},{'quantity':-100}):
            self.fixture.add(**kwargs)
        rows,_=self.fixture.totals(h.base.build_pending_params(pending_fixture.request(),all_applications=True))
        self.assertEqual(rows['제품코드'].tolist(),['24940'])
        self.assertEqual(rows.iloc[0]['입고예정수량'],335)

    def test_default_parent_loader_passes_scope_without_changing_application_settings(self):
        query={'company_id':3,'_display_context':'panel','stock_apply_cd':'50001','cost_apply_cd':'50002'}
        def calculate(q,*,source_loader,parent_references):
            self.assertEqual(parent_references, {})
            source_loader(q)
            return {'meta':{'result_status':'success'},'df':pd.DataFrame()}
        with patch.object(h,'get_current_company_id',return_value=3), \
             patch.object(h,'validate_parent_stock_application',side_effect=lambda q:q), \
             patch.object(h,'load_master',return_value=hospital_fixture.master()), \
             patch.object(h.base,'load_sources',return_value={'source_params':query}) as load, \
             patch.object(h.base,'get_order_calculation_result',side_effect=calculate):
            h.get_hospital_order_calculation_result(query)
        load.assert_called_once_with(query,pending_all_applications=True)
        normal=h.base.build_pending_params({**query,'policy_date':'20261207'})
        self.assertEqual((normal['stock_apply_cd'],normal['cost_apply_cd']),('50001','50002'))

    def test_company_mismatch_still_stops_before_loading_sources(self):
        loader=Mock(side_effect=AssertionError('No source on company mismatch'))
        with patch.object(h,'get_current_company_id',return_value=3),self.assertRaises(h.AllocationError):
            h.get_hospital_order_calculation_result({'company_id':4,'_display_context':'panel'},source_loader=loader)
        loader.assert_not_called()

    def test_empty_pending_source_keeps_verified_hospital_scope(self):
        sources={'pending':pd.DataFrame(columns=['제품코드','입고예정수량'])}
        query={'company_id':3,'stock_apply_cd':'50001'}
        with patch.object(h.base,'load_sources',return_value=sources) as load:
            actual=h.load_parent_sources(query)
        load.assert_called_once_with(query,pending_all_applications=True)
        self.assertTrue(actual['pending'].empty)
        self.assertEqual(actual['pending'].attrs['application_scope'],'all_applications')

    def test_representative_amounts_use_projected_stock_for_additional_orders(self):
        cases=[('620.8335030300946',4,555,610,None,0,0),
               ('1217.263374418219',56,1026,1160,None,0,0),
               ('756.2708049805881',12,703,740,None,0,0),
               ('180.1659340430202',20,10,100,100,100,0)]
        for demand,stock,old,new,unit,before,after in cases:
            with self.subTest(demand=demand):
                kwargs=dict(stock=D(stock),safety_demand=D(demand)/5,horizon_demand=D(demand),
                            unit=D(unit) if unit else None,increasing=False)
                initial=h.base.calculate_quantities(pending=D(old),**kwargs)
                self.assertEqual(initial['추천 발주수량'],before)
                actual=h.base.calculate_quantities(pending=D(new),**kwargs)
                self.assertEqual(actual['추천 발주수량'],after)
                if unit:
                    self.assertGreater(initial['추천 발주수량'],0)
                    self.assertFalse(actual['최소수량 적용'])
                    self.assertGreater(actual['계산 발주수량'],0)

    def test_allocation_preserves_parent_budget_without_subtracting_orders_twice(self):
        parents=hospital_fixture.parents().iloc[:1].copy()
        data=hospital_fixture.sources()
        for key in ('sales','orders'):
            data[key]=data[key].loc[data[key]['product'].eq(parents.iloc[0]['제품코드'])].copy()
        parents['실제 발주수량']=D(40)
        original=parents.copy(deep=True)
        result=h.allocate(parents,company=3,**data)
        self.assertEqual(sum(result['실제 발주수량']),40)
        pd.testing.assert_frame_equal(parents,original)

    def panel(self,hospital):
        from app.sims.views import order_calculation_view as view
        calls=[]
        def backend(q,*,pending_all_applications=False):
            calls.append(pending_all_applications)
            pending=pd.DataFrame(columns=['제품코드','입고예정수량'])
            if pending_all_applications:
                pending.attrs['application_scope']='all_applications'
            return {'snapshot':{'meta':{'snapshot_status':'ready'}},'source_params':{**q,'_order_selection_contract':True},'pending':pending}
        def service(q,*,source_loader):
            source_loader({k:v for k,v in q.items() if k not in ('query_mode','only_needed',h.SELECTION)})
            return {'action':h.ACTION if hospital else h.base.ACTION,'final':True,'data':'fixture'}
        self.stack.enter_context(patch('app.db.mssql_client.get_current_company_id',return_value=3))
        self.stack.enter_context(patch.object(h,'group_options',return_value={'50001':'group'}))
        self.stack.enter_context(patch.object(view,'render_product_master_filters',return_value={}))
        self.stack.enter_context(stock_authority_fixture())
        self.stack.enter_context(patch.object(h.base,'load_sources',side_effect=backend))
        self.stack.enter_context(patch.object(view,'load_sources',side_effect=backend))
        self.stack.enter_context(patch.object(h,'get_hospital_order_calculation_result',side_effect=service))
        self.stack.enter_context(patch.object(view,'get_order_calculation_result',side_effect=service))
        script=("from app.sims.views.order_calculation_view import view_order_calculation\n"
                f"view_order_calculation({{'company_id':3,'order_date':'2026-12-05'}},hospital={hospital})")
        app=AppTest.from_string(script,default_timeout=30).run()
        app.button[0].click().run()
        self.assertFalse(list(app.exception),list(app.exception))
        return app,calls

    def test_panel_invalidates_old_hospital_scope_then_reuses_confirmed_scope(self):
        app,calls=self.panel(True)
        self.assertEqual(calls,[True])
        key='__io_hospital_order_calculation_last_source'
        source=app.session_state[key]
        source['sources']['pending'].attrs={}
        app.session_state[key]=source
        mode=next(s for s in app.selectbox if s.label=='조회구분')
        mode.set_value('전체')
        app.button[0].click().run()
        self.assertFalse(list(app.exception),list(app.exception))
        self.assertEqual(calls,[True,True])
        mode=next(s for s in app.selectbox if s.label=='조회구분')
        mode.set_value('발주해당자료만')
        app.button[0].click().run()
        self.assertFalse(list(app.exception),list(app.exception))
        self.assertEqual(calls,[True,True])

    def test_general_panel_keeps_existing_application_scope_and_reuse(self):
        app,calls=self.panel(False)
        self.assertEqual(calls,[False])
        next(s for s in app.selectbox if s.label=='조회구분').set_value('전체')
        app.button[0].click().run()
        self.assertFalse(list(app.exception),list(app.exception))
        self.assertEqual(calls,[False])


if __name__=='__main__':
    import unittest
    unittest.main()
