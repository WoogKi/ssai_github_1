"""고정 자료로 등급 미확정 사용자확인과 실제 발주 경계를 검사한다."""
from datetime import date, timedelta
from decimal import Decimal as D
import unittest

import pandas as pd

from app.services.hospital_order_calculation_service import allocate
from app.services.order_calculation_contract import calculate_quantities
from app.services.order_calculation_service import assemble_result, _order_reason
from app.services.order_excel_export import project_orders
from tools.check_hospital_order_calculation import master, totals
from tools.check_order_calculation_contract import fixture


def review_fixture():
    params, sources = fixture()
    params.update(company_id=3, order_date='2026-12-10')
    sources['business_dates'] = [d for i in range(62) if (d := date(2026, 12, 1) + timedelta(days=i)).weekday() < 5]
    sources['base']['출고자료상태'] = '승인자료에 제품 없음'
    sources['base']['출고빈도등급'] = '자료 부족'
    sources['demand'] = sources['demand'].assign(
        예상기준월수량=D(23), 완료월수=6, 최근3개월평균수요수량=D(0), 직전3개월평균수요수량=D(46),
        수요예상기준='최근6개월평균수요수량', **{'당월 현재출고수량': D(3)})
    sources['pending'] = pd.DataFrame([{'제품코드':'00001','입고예정수량':D(1)}])
    sources['procurement_source_scope'] = {'history':set()}
    sources['procurement_policy_version'] = '고정 취급근거'
    sources['handling'] = {'complete': True, 'by_product': {}}
    return params, sources


class Review(unittest.TestCase):
    def test_separate_reference_and_actual_download(self):
        params, sources = review_fixture()
        full = assemble_result(params, sources)
        row = full.iloc[0]
        self.assertEqual(row['검토용 일평균 예상수요'], 1)
        self.assertEqual(row['검토용 필요 발주수량'], int(row['적용 필요 영업일수']) + 1)
        self.assertEqual(row['검토용 안전재고수량'], 3)
        self.assertEqual(row['추세판정'], '판정불가(승인등급 없음)')
        for field in ('계산 발주수량','추천 발주수량','실제 발주수량','수요조정률'):
            self.assertTrue(pd.isna(row[field]))
        self.assertIn('검토용 필요수량',row['발주사유/계산근거'])
        refs = {}
        unified = assemble_result({**params,'only_needed':True,'query_mode':'발주해당자료만'},
                                  sources,references=refs)
        self.assertEqual(len(unified), 1)
        self.assertEqual(unified.iloc[0]['검토용 필요 발주수량'],row['검토용 필요 발주수량'])
        self.assertIsNone(unified.iloc[0]['추천 발주수량'])
        self.assertTrue(project_orders(unified,company_id=3).empty)
        self.assertTrue(allocate(full, company=3,master=master(),sales=totals(),orders=totals(),contracts={},price_book={}).empty)
        self.assertTrue(project_orders(full,company_id=3).empty)

    def test_insufficient_sources_and_calendar(self):
        for change in ('월수', '결제일', '차월', '달력', '수요없음', '수요결측', '미입고원천'):
            with self.subTest(change=change):
                p,s=review_fixture()
                if change=='월수': s['demand']['완료월수']=5
                if change=='결제일':
                    p['order_date']='2026-12-25'
                    s['business_dates']=[d for d in s['business_dates'] if d.month==12]
                if change=='차월':
                    p['order_date']='2026-12-31'
                    s['demand']['수요예상기준']='비교자료부족'
                if change=='달력': s['calendar_status']='unavailable'
                if change=='수요없음': s['demand']['예상기준월수량']=0
                if change=='수요결측': s['demand']['예상기준월수량']=None
                if change=='미입고원천': del s['pending']
                row=assemble_result(p,s).iloc[0]
                self.assertIsNone(row.get('검토용 필요 발주수량'))
                self.assertIsNone(row['추천 발주수량'])

    def test_closing_cycle_and_excluded(self):
        p,s=review_fixture()
        p['order_date']='2026-12-25'
        row=assemble_result(p,s).iloc[0]
        count=len({d for d in s['business_dates'] if d.month==1})
        self.assertEqual(row['검토용 목표재고수량'],D(23)*p['target_days']/count)
        self.assertIsNone(row['추천 발주수량'])
        p['query_mode']='전체'
        s['demand']['현재재고수량']=0
        s['pending']['입고예정수량']=0
        row=assemble_result(p,s).iloc[0]
        self.assertEqual(row['계산상태'],'발주대상 제외')
        self.assertIsNone(row.get('검토용 필요 발주수량'))

    def test_normal_approved_grades(self):
        for grade in ('A','F','X'):
            p,s=review_fixture()
            s['base']['출고자료상태']='승인'
            s['base']['출고빈도등급']=grade
            row=assemble_result(p,s).iloc[0]
            self.assertIsNotNone(row['계산 발주수량'])
            self.assertIsNone(row.get('검토용 필요 발주수량'))

    def test_reason_tracks_policy(self):
        p,s=review_fixture()
        row=assemble_result(p,s).iloc[0].to_dict()
        row.pop('검토용 필요 발주수량')
        for stock, target, reason in ((0,5,'계산수량 5개 이하'),(0,6,'발주이력 완전성'),(7,12,'안전재고 초과')):
            q=calculate_quantities(stock=D(stock),pending=D(0),safety_demand=D(5),horizon_demand=D(target),
                                   default_unit_allowed=False)
            self.assertIn(reason,_order_reason({**row,**q},15))


if __name__ == '__main__':
    unittest.main()
