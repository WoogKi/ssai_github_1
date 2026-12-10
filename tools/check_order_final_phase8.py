"""복합 발주조건이 다른 필터에 흡수되지 않는지 확인한다."""
from datetime import date
from app.services.io_nlq import resolve_io_nlq
from unittest.mock import patch
import logging
import pandas as pd
from types import SimpleNamespace
from app.sims.nlq import nlq_goods
from app.services import order_calculation_service as order


def main():
    today = date(2026, 12, 9)
    one = resolve_io_nlq('발주계산 재고위치 본사 + 오토 매입처 유한양행', today=today)['params']
    assert one['stock_nm_list'] == ['본사', '오토']
    assert one['purchase_vendor_nm'] == '유한양행'
    two = resolve_io_nlq('발주계산 재고위치 전주 대표매입처 유한양행', today=today)['params']
    assert two['stock_nm_list'] == ['전주'] and two['major_vendor_nm'] == '유한양행'
    three = resolve_io_nlq('발주조회 거래처 유한양행 202609~202611', today=today)['params']
    assert three['order_vendor_nm'] == '유한양행'
    assert (three['date_from'], three['date_to']) == ('20260901', '20261130')
    duplicate = resolve_io_nlq('발주조회 발주처 삼진 거래처 유한양행', today=today)['params']
    assert duplicate['_unsupported_order_conditions']
    calls = []
    with patch.object(nlq_goods, 'search_goods_full', side_effect=lambda **kw: calls.append(kw) or pd.DataFrame()), patch.object(nlq_goods, 'push_sims_result_to_chat', return_value=None):
        assert nlq_goods.try_handle_goods_nlq('제품조회 발주처 유한양행', room={'room_id': 'fixture', 'messages': []}, session_state={}, make_ts=lambda: 'fixture', next_seq=lambda: 1, logger=logging.getLogger('시험'))
    assert calls[0]['order_vendor_nm_kw'] == '유한양행' and not calls[0]['keyword']
    original = pd.DataFrame([{'제품코드': '00001', '출고빈도등급': 'A'}])
    master = pd.DataFrame([{'제품코드': '00001'}, {'제품코드': '00002'}])
    supplemented = order.supplement_order_master(original, master)
    assert supplemented['제품코드'].tolist() == ['00001', '00002']
    assert supplemented.iloc[0]['출고빈도등급'] == 'A'
    assert supplemented.iloc[1]['출고빈도등급'] == '자료 부족'
    pd.testing.assert_frame_equal(order.supplement_order_master(supplemented, master), supplemented)
    captured = []
    with patch.object(order, 'query_to_df', side_effect=lambda sql, values: captured.append((sql, values)) or master):
        order._master({'order_vendor_nm': '유한양행'})
        order._master({'major_vendor_nm': '유한양행'})
    assert 'CHARINDEX(?, POV.Rd03_Ven_Nm)' in captured[0][0]
    assert 'CHARINDEX(?, POV.Rd03_Ven_Nm)' not in captured[1][0]
    from app.services import order_procurement_policy as policy
    queries = []
    def handling_query(params, sql, values, columns):
        queries.append(sql)
        return pd.DataFrame(columns=columns)
    with patch.object(policy, '_query', side_effect=handling_query), \
         patch.object(policy, 'registered_query_limits', return_value=SimpleNamespace(source_top=5000)):
        policy.load_handling({'company_id': 3, 'stock_cd_list': ['00001'],
                              '_order_saved_stock_cd_list': ['00001', '00247'],
                              'io_gu_list': ['001', '501']}, ['00001'], pd.Timestamp('2026-12-09'))
        try:
            policy.load_handling({'company_id': 3, 'stock_cd_list': ['00001'], 'io_gu_list': ['001', '501']},
                                 ['00001'], pd.Timestamp('2026-12-09'))
        except ValueError as exc:
            assert '전체 저장 재고위치' in str(exc)
        else:
            raise AssertionError('전체 저장 위치 없이 취급 예정 위치 해석')
    assert len(queries) == 2
    assert 'PolicyPending' in queries[1]
    assert 'D.Rd18_Physic_Cd IN (?)' in queries[1].split('GROUP BY')[0]
    from tools.check_order_calculation_contract import fixture
    params, sources = fixture()
    sources['base']['출고빈도등급'] = '자료 부족'
    sources['base']['출고자료상태'] = '승인자료에 제품 없음'
    with patch.object(order, 'get_current_company_id', return_value=params['company_id']), \
         patch.object(order, 'write_manual_validation_evidence', return_value=None):
        result = order.get_order_calculation_result({**params, 'query_mode': '전체'}, source_loader=lambda query: sources)
    row = result['df'].iloc[0]
    assert row['실제 발주수량'] is None or pd.isna(row['실제 발주수량'])
    assert row['계산상태'] == '수요/재고 사용자확인'
    assert '승인 출고등급 확인 필요' in row['조달주의']
    evidence = {'complete': True, 'records': pd.DataFrame([
        {'product': '00001', 'kind': '출고'}, {'product': '00002', 'kind': '입고'},
    ])}
    products = order.supplement_order_master(original, pd.DataFrame({'제품코드': ['00001', '00002', '00003']}))
    stock = pd.DataFrame({'제품코드': ['00001', '00002', '00003'], '현재재고수량': [0, 0, 0]})
    assert policy.source_product_scope({}, products, stock, pd.DataFrame(), evidence) == {
        'history': {'00001'}, 'review': {'00002'}, 'reference': {'00003'},
    }
    assert policy.source_product_scope({'physic_cd': '00003'}, products.iloc[2:], stock,
                                       pd.DataFrame(), evidence)['review'] == {'00003'}
    binds = []
    def inbound_query(params, sql, values, columns):
        binds.append((sql, values))
        return pd.DataFrame(columns=columns)
    with patch.object(policy, '_query', side_effect=inbound_query):
        assert not policy.load_inbound_prices({'io_gu_list': ['001', '501']}, ['00001'], today,
                                               supplier_pairs={('00001', '00002')})
    assert 'PairScope.vendor=I.Rd11_Ven_Cd' in binds[0][0]
    assert binds[0][0].count('?') == len(binds[0][1])
    assert 'c="00001" v="00002"' in binds[0][1][0]
    from app.services.dashboard_inbound_facts_service import _scope_authority_sql
    authority_sql, authority_binds = _scope_authority_sql(
        {'_order_selection_contract': True, 'purchase_vendor_cd': '00002',
         'purchase_date_from': '20260901', 'purchase_date_to': '20260930'},
        cutoff_date='20261209', vendor_lookback_days=30,
    )
    assert authority_sql.count('FROM VendorAggregate') == 1
    assert 'MAX(purchase_vendor_match) OVER (PARTITION BY product_code)' in authority_sql
    assert 'CASE WHEN R.vendor_event_count > 0 THEN R.vendor_code' in authority_sql
    assert authority_binds['aggregate_start'] == '20260901'
    assert authority_binds['vendor_start'] == '20261110'
    seed = policy.empty_book(today)
    seed.update(company_id=3, recent_products={'P'}, year_products={'P'}, inbound_pairs={('P', 'V1')})
    parents = pd.DataFrame([{'제품코드': 'P', '발주처코드': 'V2'}])
    with patch.object(policy, 'load_contract_pairs', return_value=pd.DataFrame()), \
         patch.object(policy, 'load_order_rows', side_effect=AssertionError('duplicate history')), \
         patch.object(policy, 'load_inbound_prices', return_value={}) as fresh:
        policy.hospital_book({'company_id': 3}, {('P', 'A')}, parents, today, seed=seed)
        assert fresh.call_args.kwargs['supplier_pairs'] == {('P', 'V2')}
    print('복합 발주조건 검증 통과')


if __name__ == '__main__':
    main()
