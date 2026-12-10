"""Pure ordering calculation; dates and demand are supplied by authorities."""

from __future__ import annotations

from calendar import monthrange
from dataclasses import dataclass
from collections import Counter
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, localcontext
from typing import Mapping, Sequence


@dataclass(frozen=True)
class OrderConditions:
    reference_date: date
    safety_days: int = 3
    target_days: int = 15
    closing_day: int = 25

    def __post_init__(self):
        if self.safety_days < 0 or self.target_days < 0:
            raise ValueError("재고일수는 음수일 수 없습니다.")
        if not 0 <= self.closing_day <= 31:
            raise ValueError("마감일은 0~31일입니다.")
    @property
    def effective_closing_day(self) -> int:
        """Return the calendar-safe settlement boundary for the reference month."""
        if not self.closing_day:
            return 0
        return min(self.closing_day, monthrange(self.reference_date.year, self.reference_date.month)[1])


def horizon_dates(conditions: OrderConditions, business_dates: Sequence[date]) -> tuple[date, ...]:
    future = sorted(set(d for d in business_dates if d > conditions.reference_date))
    before_close = closing_day_relation(conditions) == "BEFORE"
    if before_close:
        future = [d for d in future if (d.year, d.month) ==
                  (conditions.reference_date.year, conditions.reference_date.month)]
    return tuple(future[:conditions.target_days])


def closing_day_relation(conditions: OrderConditions) -> str:
    """Classify the calendar-day payment boundary without shifting non-business days."""
    if not conditions.closing_day:
        return "CASH"
    effective_day = conditions.effective_closing_day
    if conditions.reference_date.day < effective_day:
        return "BEFORE"
    if conditions.reference_date.day == effective_day:
        return "ON"
    return "AFTER"


def demand_for_dates(
    dates: Sequence[date], *, reference_date: date,
    business_dates: Sequence[date], monthly_forecast: Mapping[str, Decimal],
    month_day_counts: Mapping[str, int] | None = None,
    date_month_counts: Mapping[str, int] | None = None,
) -> tuple[Decimal | None, tuple[str, ...]]:
    """Allocate the unchanged monthly forecast over that month's full calendar."""
    counts = date_month_counts if date_month_counts is not None else Counter(day.strftime("%Y%m") for day in dates)
    denominators = month_day_counts if month_day_counts is not None else Counter(
        day.strftime("%Y%m") for day in set(business_dates))
    return demand_for_month_counts(counts, denominators, monthly_forecast)


def demand_for_month_counts(counts, denominators, monthly_forecast):
    total = Decimal(0)
    missing = set()
    for month, count in sorted(counts.items()):
        plan = monthly_forecast.get(month)
        denominator = denominators.get(month, 0)
        if plan is None or denominator <= 0:
            missing.add(month)
        else:
            # Avoid rounding a recurring daily fraction before multiplication.
            total += max(Decimal(0), plan) * count / Decimal(denominator)
    return (None if missing else total), tuple(sorted(missing))


def quantity_adjustment(raw: Decimal, unit: Decimal | None, *, increasing: bool,
                        price: Decimal | None = None,
                        default_unit_allowed: bool = True,
                        safety_stock_covered: bool = False) -> dict:
    """Choose one applied adjustment policy after the final unit price is known."""
    unused = {"추천 발주수량": Decimal(0), "수량조정정책": "미적용",
              "수량조정단위": None, "최소수량 적용": False,
              "기본 조정단위 적용": False, "고가 조정단위 적용": False,
              "수량정수화": "미적용"}
    if raw <= 0:
        return unused
    if unit is not None and (not unit.is_finite() or unit <= 0 or unit != unit.to_integral_value()):
        raise ValueError("발주단위는 양의 정수여야 합니다.")
    if unit is None and raw <= Decimal(5):
        return {**unused, "수량조정정책": "미확정 소량 발주 보류"}
    high_price = (default_unit_allowed and price is not None and price.is_finite()
                  and price >= Decimal(1000000))
    if high_price:
        adjustment_unit, policy = Decimal(1), "고가 조정단위1"
    elif unit is not None:
        adjustment_unit, policy = unit, "확정 이력단위"
    elif default_unit_allowed:
        adjustment_unit, policy = Decimal(10), "기본 조정단위10"
    else:
        adjustment_unit, policy = Decimal(1), "이력 완전성 확인"
    defer_subunit = safety_stock_covered and raw < adjustment_unit
    rounded = (raw / adjustment_unit).to_integral_value(
        rounding=ROUND_CEILING if increasing else ROUND_FLOOR
    ) * adjustment_unit
    minimum_applied = not defer_subunit and not increasing and rounded == 0 and policy != "이력 완전성 확인"
    recommended = Decimal(0) if defer_subunit else adjustment_unit if minimum_applied else rounded
    return {"추천 발주수량": recommended, "수량조정정책": policy,
            "수량조정단위": adjustment_unit if policy != "이력 완전성 확인" else None,
            "최소수량 적용": minimum_applied,
            "기본 조정단위 적용": policy == "기본 조정단위10",
            "고가 조정단위 적용": policy == "고가 조정단위1",
            "수량정수화": "단위 미만 보류" if defer_subunit else "올림" if increasing else "내림"}


def recommend_quantity(raw: Decimal, unit: Decimal | None, *, increasing: bool,
                       default_unit_allowed: bool = True,
                       price: Decimal | None = None) -> Decimal:
    return quantity_adjustment(raw, unit, increasing=increasing, price=price,
                               default_unit_allowed=default_unit_allowed)["추천 발주수량"]


def order_unit_observations(history: Sequence[Mapping], *, complete_history: Sequence[Mapping] = ()) -> list[Mapping]:
    """Combine detail allocations at the supplier order/product grain, not by day."""
    def document(row):
        keys = tuple(row.get(k) for k in ('발주일자', '발주거래처코드', '발주순번', '제품코드'))
        return keys if all(value is not None and value != '' for value in keys) else None

    groups = {}
    for row in complete_history:
        key = document(row)
        if key is not None:
            groups.setdefault(key, []).append(row)
    scoped = {}
    output = []
    for row in history:
        key = document(row)
        if key is None or row.get('상세순번') is None:
            output.append(row)
        else:
            scoped.setdefault(key, []).append(row)
    for key, rows in scoped.items():
        complete = groups.get(key, ())
        scope_ids = {r['상세순번'] for r in rows}
        full_ids = {r.get('상세순번') for r in complete}
        if (complete and None not in full_ids and len(scope_ids) == len(rows)
                and len(full_ids) == len(complete) and scope_ids <= full_ids):
            rows = complete
        if len(rows) == 1:
            output.append(rows[0])
            continue
        try:
            quantities = [Decimal(str(row['발주수량'])) for row in rows]
            if (len({row['상세순번'] for row in rows}) != len(rows)
                    or any(not q.is_finite() or q <= 0 or q != q.to_integral_value() for q in quantities)):
                raise ValueError
            output.append({**rows[0], '발주수량': sum(quantities, Decimal(0))})
        except (InvalidOperation, ValueError, KeyError):
            output.append({**rows[0], '발주수량': None})
    return output


def infer_order_unit(history: Sequence[Mapping], *, period_label: str = "최근1개월") -> tuple[Decimal | None, str]:
    """Require observed repetition, not a synthetic greatest common divisor."""
    if not history:
        return None, "단위 산정기간 내 발주이력 없음"
    try:
        quantities = [Decimal(str(row['발주수량'])) for row in history]
    except (InvalidOperation, ValueError, KeyError):
        return None, "발주수량 자료부족 사용자확인"
    if any(not q.is_finite() or q <= 0 or q != q.to_integral_value() for q in quantities):
        return None, "비정상/소수 발주수량 사용자확인"
    if len({row['발주일자'] for row in history}) < 3:
        return None, "반복 발주일 부족"
    candidate = min(quantities)
    if len({row['발주일자'] for row, q in zip(history, quantities) if q == candidate}) < 2:
        return None, "최소 발주수량 반복 부족"
    if any(q % candidate for q in quantities):
        return None, "불규칙 발주수량 사용자확인"
    return candidate, f"{period_label} 3개 이상 발주일/최소수량 반복/정수배 일관"


def order_stock_risk(row: Mapping, quantity) -> tuple[bool, str]:
    """Display-only risk at the product order grain."""
    def number(key):
        try:
            value = Decimal(str(row.get(key)))
            return value if value.is_finite() else None
        except (InvalidOperation, ValueError):
            return None

    raw = number('계산 발주수량')
    adjustment = number('수량조정단위')
    try:
        actual = Decimal(str(quantity))
    except (InvalidOperation, ValueError):
        return False, ''
    if raw is None or raw <= 0 or adjustment is None or adjustment <= 0 or not actual.is_finite() or actual <= raw:
        return False, ''
    monthly = number('월 기준 예상수량')
    if monthly is None or monthly < 0:
        return False, '월소요량 미확정: 단위 조정 후 재고위험 확인 필요'
    if monthly == 0:
        return False, '월소요량 0: 단위 조정 후 재고위험 별도 확인'
    if actual > monthly:
        return True, '수량 증가: 발주수량이 월소요량 초과'
    stock, pending = number('재고수량'), number('입고예정수량')
    if stock is None or pending is None:
        return False, '재고 또는 입고예정 미확정: 발주 후 예상재고 확인 필요'
    if stock + pending + actual > monthly:
        return True, '수량 증가: 발주 후 예상재고가 월소요량 초과'
    return False, ''


def amounts(actual: Decimal, unit_price: Decimal | None, *, price_basis='exclusive',
            tax_mode='taxable', settlement='exact') -> dict:
    if not actual.is_finite() or actual < 0 or actual != actual.to_integral_value():
        raise ValueError("실제 발주수량은 유한한 0 이상의 정수여야 합니다.")
    if unit_price is None or price_basis == 'unknown' or tax_mode == 'unknown':
        return {"발주공급가액": None, "발주세액": None, "발주금액(부가세포함)": None}
    if not unit_price.is_finite() or unit_price < 0:
        raise ValueError("발주단가를 확인하세요.")
    if price_basis not in ('inclusive', 'exclusive') or tax_mode not in ('taxable', 'exempt', 'zero') or settlement not in ('exact', 'won'):
        raise ValueError('단가의 세금 및 금액 정산 기준을 확인하세요.')
    with localcontext() as context:
        context.prec = 50
        value = actual * unit_price
        if price_basis == 'inclusive':
            total = value.quantize(Decimal(1), rounding=ROUND_HALF_UP) if settlement == 'won' else value
            supply = total / Decimal('1.1') if tax_mode == 'taxable' else total
            if settlement == 'won':
                supply = supply.quantize(Decimal(1), rounding=ROUND_HALF_UP)
            tax = total - supply
        else:
            supply = value
            tax = supply * Decimal('0.10') if tax_mode == 'taxable' else Decimal(0)
            total = supply + tax
    return {"발주공급가액": supply, "발주세액": tax, "발주금액(부가세포함)": total}


def amounts_for_row(actual: Decimal, row: Mapping) -> dict:
    value = row.get('발주단가')
    price = None if value is None else Decimal(str(value))
    if price is not None and price.is_nan():
        price = None
    basis = {'포함':'inclusive', '별도':'exclusive', '미확정':'unknown'}.get(row.get('단가금액계약'), 'exclusive')
    mode = {'과세':'taxable', '면세':'exempt', '영세':'zero', '미확정':'unknown'}.get(row.get('과세구분'), 'taxable')
    if row.get('단가출처') == '정상입고 확정단가':
        basis = 'inclusive'
        if not row.get('과세구분'):
            mode = 'unknown'
    return amounts(actual, price, price_basis=basis, tax_mode=mode,
                   settlement='won' if basis == 'inclusive' else 'exact')


def high_price_value(price: Decimal | None, evidence: Mapping) -> Decimal | None:
    if price is None:
        return None
    if evidence.get('단가금액계약') == '포함' and evidence.get('과세구분') == '과세':
        with localcontext() as context:
            context.prec = 50
            return price / Decimal('1.1')
    return price


def net_requirement(horizon_demand, available):
    return None if horizon_demand is None or available is None else horizon_demand - available


def period_forecasts(plan_month, monthly_plan, next_month, needs_next, model_backed):
    """기초 월예측은 당월·바로 다음 결제 주기에만 사용한다. 일수요는 월별로 따로 계산한다."""
    if monthly_plan is None:
        return {}
    plans = {plan_month: monthly_plan}
    if needs_next and model_backed:
        plans[next_month] = monthly_plan
    return plans


def missing_grade_review(*, base_plan, basis, completed_months, recent, previous,
                         available, plan_month, month_days, horizon_counts, safety_counts, next_month=None):
    """승인 등급이 없는 취급 제품의 검토 자료. 정식 발주 판단·수량 필드는 반환하지 않는다."""
    if (completed_months < 6 or recent is None or previous is None or max(recent, previous) <= 0
            or basis not in {"최근3개월평균수요수량", "최근6개월평균수요수량"}
            or base_plan is None or base_plan <= 0 or available is None
            or not month_days.get(plan_month) or not horizon_counts):
        return {}
    plans = period_forecasts(plan_month, base_plan, next_month,
                             next_month in safety_counts or next_month in horizon_counts, True)
    target, missing = demand_for_month_counts(horizon_counts, month_days, plans)
    safety, safety_missing = demand_for_month_counts(safety_counts, month_days, plans)
    if missing or safety_missing:
        return {}
    return {"검토용 월 예상수요": base_plan, "검토용 일평균 예상수요": base_plan / month_days[plan_month],
            "검토용 안전재고수량": safety, "검토용 목표재고수량": target,
            "검토용 필요 발주수량": net_requirement(target, available)}


def calculate_quantities(*, stock: Decimal | None, pending: Decimal | None,
                         safety_demand: Decimal | None, horizon_demand: Decimal | None,
                         unit: Decimal | None = None, increasing: bool = False,
                         default_unit_allowed: bool = True,
                         price: Decimal | None = None) -> dict:
    available = None if stock is None or pending is None else stock + pending
    trigger = None if safety_demand is None or available is None else available <= safety_demand
    raw = net_requirement(horizon_demand, available)
    if trigger is None or raw is None:
        return {"발주trigger": trigger, "가용예정재고": available, "계산 발주수량": raw,
                "추천 발주수량": None, "실제 발주수량": None,
                "수량조정정책": "미적용", "수량조정단위": None,
                "최소수량 적용": False, "기본 조정단위 적용": False,
                "고가 조정단위 적용": False, "수량정수화": "미적용"}
    adjustment = quantity_adjustment(raw if trigger else Decimal(0), unit,
                                     increasing=increasing, price=price,
                                     default_unit_allowed=default_unit_allowed,
                                     safety_stock_covered=available >= safety_demand)
    return {"발주trigger": trigger, "가용예정재고": available, "계산 발주수량": raw,
            **adjustment, "실제 발주수량": adjustment["추천 발주수량"]}


def demand_trend_adjustment(
    *, recent_3m_avg: Decimal | None, previous_3m_avg: Decimal | None,
    completed_months: int, frequency_grade: str,
) -> tuple[Decimal | None, Decimal, str]:
    """Apply the approved deadband/half-rate/cap policy to demand only."""
    grade = str(frequency_grade or "").strip().upper()
    if grade == "F":
        return None, Decimal(0), "frequency_F_new_product_excluded"
    if grade == "X":
        return None, Decimal(0), "frequency_X_no_recent_outbound_excluded"
    if completed_months < 6 or recent_3m_avg is None or previous_3m_avg is None:
        return None, Decimal(0), "insufficient_six_completed_months"
    if previous_3m_avg <= 0:
        return None, Decimal(0), "previous_3m_non_positive"
    rate = recent_3m_avg / previous_3m_avg - Decimal(1)
    # Compare the source quantities directly so a repeating monthly average
    # cannot push an exact 10% boundary outside the deadband after division.
    if abs(recent_3m_avg - previous_3m_avg) <= previous_3m_avg * Decimal("0.10"):
        return rate, Decimal(0), "deadband"
    adjustment = max(Decimal("-0.30"), min(Decimal("0.30"), rate * Decimal("0.50")))
    return rate, adjustment, "trend_half_capped"
