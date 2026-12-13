"""Replay outstanding orders through real SQL conditions without an ERP connection."""
import sqlite3
from decimal import Decimal
from unittest import TestCase
from unittest.mock import patch

import pandas as pd

from app.services import order_calculation_service as calculation
from app.services import rddbc170_rddbc180_order_service as source
from tools.check_order_calculation_contract import fixture

DATES=('20261207','20261204','20261203','20261202')


def request():
    return dict(company_id=3,policy_date='20261207',order_staff_nm='product-manager',
                cost_apply_cd='50002',stock_apply_cd='50001',stock_cd_list=['00001'],
                _business_dates=DATES,pending_product_code_list=['24940'])


class PendingStaff(TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.executescript('''
CREATE TABLE head(Rd17_Or_YyMmDd TEXT,Rd17_Orven_Cd TEXT,Rd17_Or_Seq INTEGER,Rd17_DamDang TEXT);
CREATE TABLE detail(Rd18_Or_YyMmDd TEXT,Rd18_OrVen_Cd TEXT,Rd18_Or_Seq INTEGER,
 Rd18_Physic_Cd TEXT,Rd18_Stock_Cd TEXT,Rd18_Cost_Apply_Cd TEXT,Rd18_Stock_Apply_Cd TEXT,
 Rd18_Quantity NUMERIC,Rd18_Oquantity NUMERIC,Rd18_In_Quantity NUMERIC,Rd18_Or_Di TEXT);
CREATE TABLE users(Rd06_User_Cd TEXT,Rd06_User_Nm TEXT);
INSERT INTO users VALUES('00211','order-registrar'),('00128','product-manager');
''')
        self.add()

    def add(self,*,day='20261204',staff='00211',quantity=270,bonus=0,received=0,status='1',
            stock='00001',cost='50002',application='50001',product='24940',vendor='22864'):
        seq=self.db.execute('SELECT COUNT(*)+1 FROM head').fetchone()[0]
        self.db.execute('INSERT INTO head VALUES(?,?,?,?)',(day,vendor,seq,staff))
        self.db.execute('INSERT INTO detail VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                        (day,vendor,seq,product,stock,cost,application,quantity,bonus,received,status))

    def totals(self,params):
        captured=[]
        def execute(sql,values):
            captured.append((sql,values))
            normalized=source.normalize_order_params(params,mode='expected')
            clauses,binds=source._filters(normalized,mode='expected')
            # Evaluate the exact common WHERE and outstanding formula with local fixtures.
            self.assertIn(' AND '.join(clauses),sql)
            self.assertIn("WHEN '2' THEN D.Rd18_Quantity + D.Rd18_Oquantity - D.Rd18_In_Quantity",sql)
            self.assertEqual(list(values)[-len(binds):],binds)
            statement='''SELECT RTRIM(D.Rd18_Physic_Cd) AS [제품코드],
SUM(CASE D.Rd18_Or_Di WHEN '1' THEN D.Rd18_Quantity + D.Rd18_Oquantity
WHEN '2' THEN D.Rd18_Quantity + D.Rd18_Oquantity - D.Rd18_In_Quantity ELSE 0 END) AS [입고예정수량]
FROM detail D JOIN head H ON H.Rd17_Or_YyMmDd=D.Rd18_Or_YyMmDd
AND H.Rd17_Orven_Cd=D.Rd18_OrVen_Cd AND H.Rd17_Or_Seq=D.Rd18_Or_Seq
LEFT JOIN users U ON U.Rd06_User_Cd=H.Rd17_DamDang
CROSS JOIN (SELECT '00001' AS stock_code) HeadOffice
CROSS JOIN (SELECT 0 AS match_count,NULL AS stock_code) OrderLocation
WHERE '''+' AND '.join(clauses)+' GROUP BY D.Rd18_Physic_Cd'
            return pd.read_sql_query(statement,self.db,params=binds)
        with patch.object(source,'execute_bound_select',side_effect=execute):
            result=source.get_expected_inbound_product_totals(params)
        self.assertEqual(len(captured),1)
        return result,captured[0]

    def test_registered_by_different_staff_counts_270(self):
        params=request()
        before,_=self.totals(params)
        self.assertTrue(before.empty)
        actual,(sql,_)=self.totals(calculation.build_pending_params(params))
        self.assertFalse(actual.empty,'A different document registrar must not hide an outstanding order')
        self.assertEqual(actual.iloc[0]['입고예정수량'],270)
        self.assertNotIn('H.Rd17_DamDang',sql.split('\nWHERE ',1)[-1])
        self.assertEqual(params['order_staff_nm'],'product-manager')

    def test_explicit_standalone_staff_filter_stays_effective(self):
        params={**request(),'order_staff_nm':'order-registrar'}
        rows,(sql,_)=self.totals(params)
        self.assertEqual(rows.iloc[0]['입고예정수량'],270)
        self.assertIn('H.Rd17_DamDang',sql.split('\nWHERE ',1)[-1])
        self.assertTrue(self.totals(request())[0].empty)

    def test_remaining_boundaries_and_no_double_subtraction(self):
        self.add(staff='00128',quantity=100,bonus=5,received=40,status='2')
        self.add(quantity=999,status='3')
        self.add(quantity=999,day='20261130')
        self.add(quantity=999,day='20261208')
        self.add(quantity=999,stock='00999')
        self.add(quantity=999,cost='50009')
        self.add(quantity=999,application='50009')
        self.add(quantity=999,product='other')
        self.add(quantity=-50)
        rows,_=self.totals(calculation.build_pending_params(request()))
        self.assertEqual(rows['제품코드'].tolist(),['24940'])
        self.assertEqual(rows.iloc[0]['입고예정수량'],335)

    def test_recent_window_retains_weekend_and_holiday_documents(self):
        # The recent-working-day anchor is not a whitelist of document dates.
        for lower, friday, saturday, sunday, monday, before, after in (
            ('20261209','20261211','20261212','20261213','20261214','20261208','20261215'),
            ('20260929','20261002','20261003','20261004','20261005','20260928','20261006'),
        ):
            with self.subTest(start=lower):
                self.db.execute('DELETE FROM detail')
                self.db.execute('DELETE FROM head')
                anchors=(monday,friday,'20261210' if monday=='20261214' else '20260930',lower)
                for d,q in ((before,900),(lower,10),(friday,1),(saturday,3),(sunday,60),(monday,2),(after,900)):
                    self.add(day=d,quantity=q)
                self.add(day=sunday,quantity=30,bonus=5,received=20,status='2')
                self.add(day=sunday,quantity=900,status='3')
                self.add(day=sunday,quantity=900,status='4')
                self.add(day=sunday,quantity=900,application='50009')
                self.add(day=sunday,quantity=900,stock='00999')
                if monday=='20261005':
                    self.add(day='20261001',quantity=7)  # Off-calendar holiday between lower and upper.
                params={**request(),'policy_date':monday,'_business_dates':anchors}
                g,(sql,binds)=self.totals(calculation.build_pending_params(params))
                self.assertEqual(binds[1:3],[lower,monday])
                self.assertNotIn('H.Rd17_Or_YyMmDd IN',sql)
                self.assertEqual(g.iloc[0]['입고예정수량'],91 if monday=='20261214' else 98)
                h,_=self.totals(calculation.build_pending_params(params,all_applications=True))
                self.assertEqual(h.iloc[0]['입고예정수량']-g.iloc[0]['입고예정수량'],900)
                sunday_params={**params,'policy_date':sunday,'_business_dates':(*anchors[1:],before)}
                sunday_rows,(_,sunday_binds)=self.totals(calculation.build_pending_params(sunday_params))
                self.assertEqual(sunday_binds[1:3],[before,sunday])
                self.assertEqual(sunday_rows.iloc[0]['입고예정수량'],g.iloc[0]['입고예정수량']+898)

    def test_weekend_posted_quantity_prevents_duplicate_recommendation(self):
        self.add(day='20261213',quantity=60)
        params={**request(),'policy_date':'20261214','_business_dates':('20261214','20261211','20261210','20261209')}
        pending,_=self.totals(calculation.build_pending_params(params))
        self.assertEqual(pending.iloc[0]['입고예정수량'],60)
        for value,available,recommendation in ((0,16,60),(60,76,0)):
            result=calculation.calculate_quantities(stock=Decimal(16),pending=Decimal(value),unit=Decimal(20),
                safety_demand=Decimal('19.9332615154326197'),horizon_demand=Decimal('79.7330460617304787'))
            self.assertEqual(result['가용예정재고'],available)
            self.assertEqual(result['추천 발주수량'],recommendation)
            self.assertEqual(result['실제 발주수량'],recommendation)

    def test_unknown_registrar_is_still_stock_on_order(self):
        self.add(staff='',quantity=7)
        self.add(staff='unmapped',quantity=8)
        rows,_=self.totals(calculation.build_pending_params(request()))
        self.assertEqual(rows.iloc[0]['입고예정수량'],285)

    def test_parameter_copy_preserves_authorities_and_product_scope(self):
        params={**request(),'order_vendor_cd':'new-supplier','order_vendor_nm':'new',
                'pharma_staff_nm':'manufacturer-manager','stock_nm':'warehouse','_ssai_company_id':3,
                'date_from':'20261101','date_to':'20261205'}
        updated=calculation.build_pending_params(params)
        for key in ('order_vendor_cd','order_vendor_nm','order_staff_nm','date_from','date_to'):
            self.assertNotIn(key,updated)
        for key in ('company_id','_ssai_company_id','stock_cd_list','stock_nm','stock_apply_cd',
                    'cost_apply_cd','pharma_staff_nm','pending_product_code_list','_business_dates'):
            self.assertEqual(updated[key],params[key])
        self.assertEqual(params['order_staff_nm'],'product-manager')
        self.assertEqual(updated['_today'],'20261207')

    def test_pending_quantity_uses_existing_calculation_and_editor_policy(self):
        params,sources=fixture()
        before=calculation.assemble_result(params,sources).iloc[0]
        code=before['제품코드']
        sources['pending']=pd.DataFrame([{'제품코드':code,'입고예정수량':Decimal(270)}])
        after=calculation.assemble_result(params,sources).iloc[0]
        self.assertEqual(after['입고예정수량'],Decimal(270))
        self.assertEqual(after['재고수량'],before['재고수량'])
        self.assertEqual(after['가용예정재고'],before['재고수량']+Decimal(270))
        self.assertEqual(after['적용 필요예정수량'],before['적용 필요예정수량'])

    def test_covered_demand_needs_no_additional_order_and_full_mode_keeps_row(self):
        for pending,expected in ((0,270),(270,0)):
            result=calculation.calculate_quantities(stock=Decimal(10),pending=Decimal(pending),
                safety_demand=Decimal('54.1734004826429830046669565'),
                horizon_demand=Decimal('270.8670024132149150233347825'),
                unit=None,increasing=True,price=Decimal(93184))
            self.assertEqual(result['추천 발주수량'],Decimal(expected))
        params,sources=fixture()
        before=calculation.assemble_result(params,sources).iloc[0]
        sources['pending']=pd.DataFrame([{'제품코드':before['제품코드'],'입고예정수량':Decimal(270)}])
        with patch.object(calculation,'get_current_company_id',return_value=params['company_id']):
            full=calculation.get_order_calculation_result({**params,'query_mode':'전체'},source_loader=lambda q:sources)
            needed=calculation.get_order_calculation_result({**params,'query_mode':'발주해당자료만'},source_loader=lambda q:sources)
        self.assertEqual(len(full['df']),1)
        self.assertEqual(full['df'].iloc[0]['입고예정수량'],Decimal(270))
        self.assertEqual(full['df'].iloc[0]['실제 발주수량'],Decimal(0))
        self.assertTrue(needed['df'].empty)


if __name__=='__main__':
    import unittest
    unittest.main()
