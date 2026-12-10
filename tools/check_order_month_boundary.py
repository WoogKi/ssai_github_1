"""월 경계에 필요한 예측과 영업일 분모를 결과 조립 단계에서 검증한다."""
from datetime import date, timedelta
from decimal import Decimal as D
import unittest

import pandas as pd

from app.services.order_calculation_service import assemble_result
from app.services.order_excel_export import project_orders
from tools.check_order_missing_grade_review import review_fixture


def sample():
    params, src = review_fixture()
    params.update(safety_days=20, target_days=22, closing_day=25, query_mode='전체')
    src['business_dates'] = [d for offset in range(100)
                             if (d := date(2026, 12, 1) + timedelta(days=offset)).weekday() < 5
                             and d not in {date(2026, 12, 25), date(2027, 1, 1)}]
    src['base']['출고자료상태'] = '승인'
    src['base']['출고빈도등급'] = 'D'
    src['demand'] = src['demand'].assign(현재재고수량=D(49), 예상기준월수량=D(151),
        수요예상기준='최근3개월평균수요수량', 최근3개월평균수요수량=D(151), 직전3개월평균수요수량=D(385)/3)
    src['pending']['입고예정수량'] = 0
    src['order_history_unit'] = pd.DataFrame([{'제품코드':'00001','발주거래처코드':'00100',
        '발주일자':day,'발주수량':36} for day in ('20261201','20261202','20261203')])
    return params, src


class MonthBoundary(unittest.TestCase):
    def test_three_cases(self):
        p,s = sample()
        plan = D(151)*(1+(D(151)/(D(385)/3)-1)/2)
        for safe, target, closing, horizon, safety, adjusted in (
                (3,15,25,plan*14/22,plan*3/22,0),
                (20,22,25,plan*14/22,plan*14/22+plan*6/20,72),
                (20,22,2,plan*22/20,plan,144)):
            p.update(safety_days=safe,target_days=target,closing_day=closing)
            r=assemble_result(p,s).iloc[0]
            self.assertAlmostEqual(r['안전재고 기준수량'],safety)
            self.assertAlmostEqual(r['적용 필요예정수량'],horizon)
            self.assertEqual(r['추천 발주수량'],adjusted)
            self.assertEqual(r['실제 발주수량'],adjusted)
            self.assertEqual(r['다음달 예상수요월'],'202701' if safe>3 else '')

    def test_precedence_and_missing(self):
        p,s=sample()
        s['future_plans']={'00001':{'202701':D(100)}}
        r=assemble_result(p,s).iloc[0]
        self.assertEqual(r['다음달 예상 일수요'],5)
        self.assertAlmostEqual(r['안전재고 기준수량'],r['적용 필요예정수량']+30)
        for why in ('명시적 미확정','당월 예상만 존재','차월 달력 없음','차차월'):
            p,s=sample()
            if why=='명시적 미확정': s['future_plans']={'00001':{'202701':None}}
            if why=='당월 예상만 존재': s['demand']['예상기준월수량']=None
            if why=='차월 달력 없음': s['business_dates']=[d for d in s['business_dates'] if d.year==2026]
            if why=='차차월': p['safety_days']=38
            r=assemble_result(p,s).iloc[0]
            self.assertIsNone(r['안전재고 기준수량'],why)
            self.assertIsNone(r['추천 발주수량'],why)

    def test_month_and_payment_boundaries(self):
        for day,closing,safe,month in ((1,25,3,''),(10,25,14,''),(10,25,15,'202701'),
                                       (10,10,3,'202701'),(10,9,3,'202701'),(31,0,3,'202701')):
            p,s=sample()
            p.update(order_date=f'2026-12-{day:02d}',closing_day=closing,safety_days=safe,target_days=15)
            r=assemble_result(p,s).iloc[0]
            self.assertEqual(r['다음달 예상수요월'],month)
            self.assertIsNotNone(r['안전재고 기준수량'])

    def test_review_and_approved_exclusions(self):
        for grade in ('F','X','자료 부족'):
            p,s=sample()
            s['base']['출고빈도등급']=grade
            if grade=='자료 부족':
                s['base']['출고자료상태']='승인자료에 제품 없음'
            f=assemble_result(p,s,hospital_parent=True)
            r=f.iloc[0]
            if grade=='자료 부족':
                self.assertIsNotNone(r['검토용 필요 발주수량'])
                self.assertIsNone(r['추천 발주수량'])
                self.assertTrue(project_orders(f,company_id=3).empty)
            else:
                self.assertEqual(r['다음달 예상수요수량'],151)

    def test_repeat_and_inverted_target(self):
        p,s=sample()
        first=assemble_result(p,s).iloc[0]
        s['pending']['입고예정수량']=first['추천 발주수량']
        again=assemble_result(p,s).iloc[0]
        self.assertLess(again['가용예정재고'],again['안전재고 기준수량'])
        self.assertGreater(again['가용예정재고'],again['적용 필요예정수량'])
        self.assertEqual(again['추천 발주수량'],0)
        p['safety_days']=24
        self.assertGreater(assemble_result(p,s).iloc[0]['안전재고 기준수량'],again['안전재고 기준수량'])


if __name__=='__main__':
    unittest.main()
