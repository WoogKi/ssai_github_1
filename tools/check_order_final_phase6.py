"""발주 주표, 별도 참고표, 수량 편집 및 매입 추정단위의 경계를 검증한다."""
import sys
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services.order_calculation_contract import infer_order_unit, recommend_quantity
from app.services.order_calculation_service import assemble_result
from app.ui.order_calculation_editor import apply_actual_edits
from tools.check_order_calculation_contract import fixture
from tools.order_inbound_unit_review import review as review_inbound_units


def main():
    params, sources = fixture()
    sources['business_dates'] = [d for n in range(75)
                                 if (d := date(2026, 9, 1) + timedelta(days=n)).weekday() < 5]
    sources['base'] = pd.concat([sources['base'], sources['base'].assign(제품코드='00002')], ignore_index=True)
    refs = {}
    with patch('pyodbc.connect', side_effect=AssertionError('추가 조회 금지')):
        all_rows = assemble_result({**params, 'query_mode': '전체'}, sources)
        needed = {**params, 'query_mode': '발주해당자료만', 'only_needed': True}
        main_rows = assemble_result(needed, sources, references=refs)
        assert list(main_rows['제품코드']) == ['00001']
        assert list(refs['review']['제품코드']) == ['00002']
        assert main_rows.iloc[0]['발주단위'] is None or pd.isna(main_rows.iloc[0]['발주단위'])
        pd.testing.assert_frame_equal(main_rows, all_rows.iloc[:1].reset_index(drop=True))
        edited = apply_actual_edits(main_rows, main_rows, {0: {'실제 발주수량': 0}})
        assert len(edited) == 1 and edited.iloc[0]['추천 발주수량'] > 0 and edited.iloc[0]['실제 발주수량'] == 0
        review = assemble_result({**params, 'query_mode': '확인 필요'}, sources)
        assert set(review['제품코드']) == {'00001', '00002'}
        parents = assemble_result(needed, sources, hospital_parent=True)
        assert list(parents['제품코드']) == list(all_rows['제품코드'])
    orders = [('20261007', 960), ('20261204', 55), ('20261204', 555)]
    receipts = list(zip(('20260911', '20260915', '20260921', '20260929', '20261008', '20261022'),
                        (192, 192, 96, 96, 960, 192)))
    def infer(rows):
        return infer_order_unit([{'발주일자': d, '발주수량': q} for d, q in rows])[0]
    assert infer(orders) is None and infer(receipts) == 96
    sample = [dict(입출고구분='매입', 재고위치코드='00001', 입고일자=d, 제품코드='04247',
                   거래처코드='10104', 유상수량=q) for d, q in receipts]
    result = list(review_inbound_units([*sample, {**sample[0], '입출고구분': '이동매입', '유상수량': 1}],
                         start='20260908', end='20261208', recent_start='20261108', stocks={'00001'}))
    assert len(result) == 1 and result[0][:4] == ('04247', '10104', 96, 6)
    for raw, old in [('61.83', 60), ('53.93', 50)]:
        assert recommend_quantity(Decimal(raw), None, increasing=False) == old
        assert recommend_quantity(Decimal(raw), infer(receipts), increasing=False) == 96
    print('주표·참고표 분리, 양수 미확정, 영수량 편집, 배분 부모 보존 및 후보단위 비교 통과')


if __name__ == '__main__':
    main()
