"""당월 실적에 따른 실제 발주 초깃값 판단. 정식 예측과 추천은 수정하지 않는다."""
from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class DemandDecision:
    reason: str = ""
    multiplier: Decimal = Decimal(1)
    rate: Decimal = Decimal(0)
    weight: Decimal = Decimal(0)
    hold: bool = False


def decide(*, previous_paid, current_paid, comparable_qty, complete_qty, forecast,
           total_days, completed_days, business_day):
    if (forecast is None or forecast <= 0 or previous_paid is None or previous_paid < 0
            or current_paid is None or current_paid < 0):
        return DemandDecision()
    resumed = previous_paid == 0 and current_paid > 0
    if previous_paid == current_paid == 0:
        return DemandDecision("전월·당월 정상 유상매출 없음", hold=True)
    if comparable_qty is not None and comparable_qty > forecast:
        rate = comparable_qty / forecast - 1
        return DemandDecision(("당월 정상매출 재개 / " if resumed else "") + "월 예상 초과 증가",
                              1 + rate / 2, rate, Decimal("0.5"))
    if resumed:
        return DemandDecision("당월 정상매출 재개")
    if (comparable_qty is None or comparable_qty >= forecast or complete_qty is None
            or complete_qty < 0 or not 0 < completed_days <= business_day <= total_days):
        return DemandDecision()
    expected = forecast * completed_days / total_days
    if complete_qty >= expected or comparable_qty >= forecast * business_day / total_days:
        return DemandDecision()
    early, late = business_day <= 7, business_day > total_days - 7
    if early and late:
        return DemandDecision("월초·월말 구간 중복으로 감소 판단 보류")
    label, weight = (("월초", Decimal("0.5")) if early else
                     ("월말", Decimal(2)) if late else ("월중", Decimal(1)))
    rate = 1 - complete_qty / expected
    return DemandDecision(label + " 완료 영업일 대비 감소", max(Decimal(0), 1-rate*weight), rate, weight)
