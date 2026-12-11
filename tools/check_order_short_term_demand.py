"""실제수량 정책 경계 검증. 외부 원천을 호출하지 않는다."""
from decimal import Decimal as D
from datetime import date
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services.order_short_term_demand import decide
from app.services.exact_product_selection import extract_list, requested_codes


def run():
    def test(previous=1, current=49, complete=49, day=7, total=22, forecast=220):
        return decide(previous_paid=previous, current_paid=current,
                      comparable_qty=current, complete_qty=D(complete), forecast=D(forecast),
                      total_days=total, completed_days=day, business_day=day)

    assert test().multiplier == D(".85")
    assert test(current=56, complete=56, day=8).multiplier == D(".7")
    assert test(current=105, complete=105, day=15).multiplier == D(".7")
    assert test(current=112, complete=112, day=16).multiplier == D(".4")
    assert test(current=80, complete=80, day=16).multiplier == 0
    assert test(current=D(308)).multiplier == D("1.2")
    assert test(previous=0, current=D(308)).multiplier == D("1.2")
    assert test(current=220).multiplier == 1
    assert test(current=75, complete=5, day=7).multiplier == 1
    assert test(previous=0, current=0).hold
    assert test(previous=0).multiplier == 1
    assert not test(previous=None).hold
    assert not test(forecast=0).reason
    assert test(day=0).multiplier == 1
    assert test(total=10,day=5).multiplier == 1
    from app.services.erp_table_nlq import resolve_registered_erp_table_nlq
    for text in ("발주계산 제품 00001, 39871 안전재고 5일", "병원발주계산 제품코드 00001 39871"):
        params = resolve_registered_erp_table_nlq(text, today=date(2026,12,11))["params"]
        assert requested_codes(params) == ("00001","39871") and not params.get("physic_cd"), params
    assert extract_list("제품정보 00001, 39871 00001")[1] == ("00001","39871")
    assert extract_list("제품코드 A0001, 00A02, a0001")[1] == ("A0001", "00A02")
    from app.services.io_nlq import resolve_io_nlq
    selection = resolve_io_nlq("제품정보 00001, 39871")
    assert requested_codes(selection["params"]) == ("00001","39871"), selection
    from app.services.order_calculation_service import assemble_result
    from app.services.order_excel_export import project_orders
    from tools.check_order_calculation_contract import fixture
    import pandas as pd
    params, sources = fixture()
    params["order_date"] = "2026-09-09"
    sources["business_dates"] = [x.date() for x in pd.bdate_range("2026-09-01","2026-10-30")]
    data = sources["demand"]
    data["완료월수"] = 6
    data["예상기준월수량"] = 220
    data["전월 유상발생"] = 0
    data["현재재고수량"] = 20
    initial = assemble_result(params,sources).iloc[0]
    sources.update(paid_sales={},paid_completed_through=date(2026,9,8))
    held = assemble_result(params,sources)
    assert held.iloc[0]["추천 발주수량"] == initial["추천 발주수량"] > 0
    assert held.iloc[0]["실제 발주수량"] == 0 and project_orders(held,company_id=7).empty
    data["현재재고수량"] = 32
    sources["paid_sales"] = {"00001":{"당월 유상수량":D(308),"당월 유상발생":1,"완료일 유상수량":D(280)}}
    raised = assemble_result(params,sources)
    parent = assemble_result(params,sources,hospital_parent=True)
    assert raised.iloc[0]["추천 발주수량"] == 0 and raised.iloc[0]["실제 발주수량"] > 0
    assert project_orders(raised,company_id=7)["수량"].sum() == parent.iloc[0]["실제 발주수량"]
    assert raised.iloc[0]["추천대비수정수량"] == raised.iloc[0]["실제 발주수량"]
    assert held.iloc[0]["추천대비수정수량"] == -held.iloc[0]["추천 발주수량"]

    for closing in (5, 9, 10, 20, 25):
        params.update(closing_day=closing, safety_days=20, target_days=22)
        raw = assemble_result(params, {**sources, "paid_sales": None}).iloc[0]
        adjusted = assemble_result(params, sources).iloc[0]
        assert adjusted["다음달 예상수요 원천"] == "완료월 예측 이월"
        assert "202610" in adjusted["단기수요 보정월"]
        for field in ("다음달 예상수요수량", "계산 발주수량", "추천 발주수량", "적용 필요 영업일수"):
            assert raw[field] == adjusted[field], (closing, field)
        assert adjusted["단기 안전재고"] > adjusted["안전재고 기준수량"]
        plans = {"00001": {"202610": D(400)}}
        protected = assemble_result(params, {**sources, "future_plans": plans}).iloc[0]
        assert protected["다음달 예상수요수량"] == 400
        assert "202610" not in protected["단기수요 보정월"]
        if closing <= 9:
            assert protected["단기 안전재고"] == protected["안전재고 기준수량"]

    from app.ui.order_calculation_editor import _order_table_display_config, _order_readonly_styles
    info = pd.DataFrame({"추천 발주수량": [100,100,100,0,100,100],
                         "실제 발주수량": [0,70,130,50,100,100],
                         "단기수요 판단근거": ["","","","","","당월 정상매출 재개"]})
    for editing in (True, False):
        view, _, _ = _order_table_display_config(info, editing=editing)
        style = _order_readonly_styles(view, editing=editing)["추천 발주수량"]
        assert ["#fff1a8" in c for c in style] == [True,True,True,True,False,True]
    print("단기수요 및 제품목록 경계 검증 통과")


if __name__ == "__main__":
    run()
