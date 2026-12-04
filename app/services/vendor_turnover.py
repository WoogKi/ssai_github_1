"""L5 financial inputs and the verified SIMS calendar-month depletion engine."""

from __future__ import annotations

from copy import deepcopy
from calendar import monthrange
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, localcontext
from itertools import batched
from time import perf_counter

import pandas as pd

from app.services import vendor_balance as balance


POLICY_STATUS = "업무정책 미확정"
PENDING_MEASURES = ("실회전일",)
CODE_COLUMNS = ("거래처코드", "담당자코드", "거래처그룹코드", "거래처종류코드")
SOURCE_COLUMNS = (*CODE_COLUMNS, "거래처명", "담당자명", "거래처구분",
                  "거래처그룹명", "거래처종류명", "조회시작일", "조회종료일",
                  *balance.ADDITIVE_COLUMNS, "장부검증상태", "실검증상태",
                  "입출금코드별금액", "진단")


def _copy_frame(frame):
    result = frame.copy(deep=True)
    for column in ("입출금코드별금액", "진단"):
        if column in result:
            result[column] = pd.Series([deepcopy(v) for v in result[column]], index=result.index, dtype=object)
    return result


def _check_room(room_id):
    from app.ui import ssai_login as login
    if not room_id or str(login.st.session_state.get("current_room") or "") != room_id:
        raise PermissionError("회전일 기초자료의 채팅방이 변경되었습니다.")


def _validated_source(source, params):
    if not isinstance(source, pd.DataFrame):
        raise ValueError("잔고 기초자료가 완전한 DataFrame이 아닙니다.")
    if source.empty and len(source.columns) == 0:
        return pd.DataFrame(columns=SOURCE_COLUMNS, dtype=object)
    if source.columns.duplicated().any() or set(SOURCE_COLUMNS) - set(source.columns):
        raise ValueError("잔고 기초자료의 필수 컬럼이 누락되거나 중복되었습니다.")
    result = _copy_frame(source)
    for column in CODE_COLUMNS:
        if any(not isinstance(v, str) or v != v.strip() for v in result[column]):
            raise ValueError("거래처 및 차원 코드는 원래의 문자형이어야 합니다.")
    if result["거래처코드"].eq("").any() or result["거래처코드"].duplicated().any():
        raise ValueError("거래처 원본키가 비어 있거나 중복되었습니다.")
    for column, key in (("조회시작일", "date_from"), ("조회종료일", "date_to")):
        if not result[column].eq(params[key]).all():
            raise ValueError("기초자료의 조회기간과 요청 기간이 다릅니다.")
    for column in balance.ADDITIVE_COLUMNS:
        values = []
        for value in result[column]:
            if pd.isna(value):
                values.append(None)
            else:
                balance.ledger._money(value)
                values.append(value)
        result[column] = pd.Series(values, index=result.index, dtype=object)
    return result


@dataclass(frozen=True)
class TurnoverInputs:
    """Request-local input snapshot, not a registered or publishable report."""

    side: str
    date_from: str
    date_to: str
    _scope: dict = field(repr=False)
    _room_id: str = field(repr=False)
    _source: pd.DataFrame = field(repr=False)
    _audit: dict = field(repr=False)
    _params: dict = field(repr=False)

    def _authorize(self, *, export=False):
        _check_room(self._room_id)
        balance.common.query_scope("IO_READ", expected=self._scope, export=export)
        _check_room(self._room_id)

    def metadata(self):
        self._authorize()
        start = datetime.strptime(self.date_from, "%Y%m%d").date()
        end = datetime.strptime(self.date_to, "%Y%m%d").date()
        return dict(side=self.side, as_of_date=self.date_to, date_from=self.date_from, date_to=self.date_to,
                    coverage_role="기준월 초일부터 기준일까지의 L4 기초자료",
                    covered_calendar_days=(end - start).days + 1,
                    source_vendor_count=len(self._source), policy_status=POLICY_STATUS,
                    publication_ready=False, query_params=deepcopy(self._params),
                    source_audit=deepcopy(self._audit))

    def measures(self, dimension="거래처별", *, export=False):
        """Same-date additive facts; neither average balances nor ratios are guessed."""
        self._authorize(export=export)
        if dimension not in balance.DIMENSIONS:
            raise ValueError("지원하지 않는 집계단위입니다.")
        source = _copy_frame(self._source)
        result = source if dimension == "거래처별" else balance.aggregate(source, dimension)
        result["조회시작일"] = self.date_from
        result["조회종료일"] = self.date_to
        for column in PENDING_MEASURES:
            result[column] = pd.Series([None] * len(result), index=result.index, dtype=object)
        result["회전일검증상태"] = POLICY_STATUS
        self._authorize(export=export)
        return result


def load_inputs(side, as_of=None, *, filters=None, room_id, expected_scope=None, today=None):
    """A SIMS turnover report has one as-of date, not a From/To query period."""
    today = today or date.today()
    day = balance.common._day(today if as_of is None else as_of)
    return _load_inputs(side, {"date_from": day[:6] + "01", "date_to": day,
                               "filters": deepcopy(filters or {})},
                        room_id=room_id, expected_scope=expected_scope, today=today)


def _load_inputs(side, raw=None, *, room_id, expected_scope=None, today=None):
    """Reuse one L4 source load; never query a single-vendor ledger repeatedly."""
    as_of = today or date.today()
    requested = deepcopy(raw or {})
    params = balance.normalize(side, requested, today=as_of)
    if "balance_min" in params or "balance_max" in params:
        raise ValueError("L5-A 기초자료는 잔고 금액 필터를 지원하지 않습니다.")
    _check_room(room_id)
    scope = balance.common.query_scope("IO_READ", expected=expected_scope)
    source, audit = balance.load(side, requested, expected_scope=scope, today=as_of)
    frame = _validated_source(source, params)
    inputs = TurnoverInputs(side, params["date_from"], params["date_to"], deepcopy(scope),
                            room_id, frame, deepcopy(audit), deepcopy(params))
    inputs._authorize()
    return inputs


def _months_back(as_of, history_from):
    day = balance.common._day(as_of)
    oldest = balance._month(history_from)
    datetime.strptime(oldest + "01", "%Y%m%d")
    if oldest > day[:6]:
        raise ValueError("월별 원천 시작월이 기준월보다 늦습니다.")
    index = int(day[:4]) * 12 + int(day[4:6]) - 1
    while True:
        year, offset = divmod(index, 12)
        month = f"{year:04d}{offset + 1:02d}"
        if month < oldest:
            return
        yield month, int(day[6:]) if month == day[:6] else monthrange(year, offset + 1)[1]
        index -= 1


def calculate_monthly_turnover(as_of, total_balance, monthly_amounts, *, history_from):
    """Calendar-month depletion, with exact final-month proration and evidence."""
    months = list(_months_back(as_of, history_from))
    if total_balance is None or pd.isna(total_balance):
        return dict(days=None, status="잔고 미검증", steps=())
    remaining = Decimal(balance.ledger._money(total_balance))
    if remaining < 0:
        return dict(days=None, status="음수잔고 정책 미확정", steps=())
    if remaining == 0:
        return dict(days=Decimal(0), status="계산완료", steps=())
    days, steps = Decimal(0), []
    with localcontext() as context:
        context.prec = 50
        for month, count in months:
            value = monthly_amounts.get(month)
            if value is None or pd.isna(value):
                return dict(days=None, status="월별 원천 부족 또는 NULL", steps=tuple(steps))
            amount = Decimal(balance.ledger._money(value))
            if amount < 0:
                return dict(days=None, status="음수 월발생 정책 미확정", steps=tuple(steps))
            allocated = min(remaining, amount)
            special = month == balance.common._day(as_of)[:6] and 0 < remaining < amount
            month_days = monthrange(int(month[:4]), int(month[4:6]))[1]
            if special:
                increment = remaining * month_days / amount - (month_days - count)
            else:
                increment = remaining * count / amount if amount > 0 and remaining <= amount else Decimal(count)
            days += increment
            steps.append(dict(month=month, occurrence=amount, allocated=allocated,
                              calendar_days=count, used_days=increment, cumulative_days=days,
                              formula="기준월 특수" if special else "월소진"))
            remaining -= allocated
            if remaining == 0:
                return dict(days=days, status="계산완료", steps=tuple(steps))
    return dict(days=None, status="과거 원천 범위 부족", steps=tuple(steps))


TURNOVER_BUCKETS = ("30일이내", *(f"{lo} - {lo + 29}일" for lo in range(31, 272, 30)), "300일 이상")


def turnover_amounts(calculation):
    """Bucket allocations by accumulated days, not by the calendar month's position."""
    if calculation["days"] is None:
        return None
    amounts = dict.fromkeys(TURNOVER_BUCKETS, 0)
    for step in calculation["steps"]:
        day = step["cumulative_days"]
        index = next((n for n in range(10) if day <= 30 * (n + 1)), 10)
        amounts[TURNOVER_BUCKETS[index]] += balance.ledger._money(step["allocated"])
    return amounts


def calculate_turnover_subtotal(as_of, balances, monthly_by_vendor, *, history_from, amount_mode="재계산"):
    """Both modes recalculate days; only turnover-amount aggregation changes."""
    if amount_mode not in {"재계산", "합산"}:
        raise ValueError("소계 회전금액 계산은 재계산 또는 합산입니다.")
    if set(balances) != set(monthly_by_vendor) or any(not isinstance(c, str) or not c for c in balances):
        raise ValueError("소계 잔고와 월발생 원천 거래처 집합이 다릅니다.")
    values = [None if pd.isna(v) else balance.ledger._money(v) for v in balances.values()]
    total = sum(values) if all(v is not None for v in values) else None
    monthly = {}
    for month, _ in _months_back(as_of, history_from):
        amounts = [monthly_by_vendor[c].get(month) for c in balances]
        monthly[month] = (sum(balance.ledger._money(v) for v in amounts)
                          if all(v is not None and not pd.isna(v) for v in amounts) else None)
    result = calculate_monthly_turnover(as_of, total, monthly, history_from=history_from)
    result["amount_mode"] = amount_mode
    if amount_mode == "재계산":
        result["turnover_amounts"] = turnover_amounts(result)
    else:
        combined = dict.fromkeys(TURNOVER_BUCKETS, 0)
        for code in balances:
            part = calculate_monthly_turnover(as_of, balances[code], monthly_by_vendor[code], history_from=history_from)
            amounts = turnover_amounts(part)
            if amounts is None:
                combined = None
                break
            for column, amount in amounts.items():
                combined[column] += amount
        result["turnover_amounts"] = combined
    return result


def unmatured_note_date_rule(as_of, *, date_basis, maturity_day, draft_day=None,
                             voucher_day=None, registration_day=None):
    """Official date rule only; ownership, deletion and partition are separate policies."""
    if date_basis not in {"voucher", "registration"}:
        raise ValueError("미도래어음 날짜 기준을 확인해 주세요.")
    day = balance.common._day(as_of)
    try:
        maturity = balance.common._day(maturity_day) if maturity_day else None
    except (TypeError, ValueError):
        maturity = None
    if maturity is None:
        return dict(eligible=None, reason="만기일 미확정")
    if maturity <= day:
        return dict(eligible=False, reason="미도래 대상 아님")
    required = (draft_day, voucher_day) if date_basis == "voucher" else (registration_day,)
    normalized = []
    for value in required:
        try:
            normalized.append(balance.common._day(value) if value else None)
        except (TypeError, ValueError):
            normalized.append(None)
    if any(value is not None and value > day for value in normalized):
        return dict(eligible=False, reason="기준일 이후 발생")
    if None in normalized:
        return dict(eligible=None, reason="기준 날짜 미확정")
    return dict(eligible=True, reason="날짜 조건 충족")


def simple_unmatured_note_amount(as_of, amount, *, date_basis, maturity_day, draft_day=None,
                                voucher_day=None, registration_day=None, deleted=None,
                                third_party=None, include_third_party=True, partitioned=None):
    """Evaluate a resolved, unique note fact, never collateral or another ledger movement."""
    if date_basis not in {"voucher", "registration"}:
        raise ValueError("미도래어음 날짜 기준을 확인해 주세요.")
    flags = (deleted, third_party, include_third_party, partitioned)
    if any(type(v) is not bool for v in flags):
        return dict(amount=None, status="어음 상태 미확정")
    if deleted or (third_party and not include_third_party):
        return dict(amount=0, status="명시 조건 제외")
    if partitioned:
        return dict(amount=None, status="분할어음 정책 미확정")
    rule = unmatured_note_date_rule(as_of, date_basis=date_basis, maturity_day=maturity_day,
                                    draft_day=draft_day, voucher_day=voucher_day,
                                    registration_day=registration_day)
    if rule["eligible"] is not True:
        return dict(amount=None if rule["eligible"] is None else 0, status=rule["reason"])
    if amount is None or pd.isna(amount):
        return dict(amount=None, status="어음금액 NULL")
    exact = balance.ledger._money(amount)
    if exact < 0:
        return dict(amount=None, status="음수어음 정책 미확정")
    return dict(amount=exact, status="단순 어음 계산가능")


def monthly_source_select(side, vendors, history_from, as_of):
    """Set-based closed-month occurrences; daily input is limited to a partial month."""
    if side not in balance.SIDES or not vendors:
        raise ValueError("월별 원천의 업무·거래처 범위를 확인해 주세요.")
    vendors = tuple(vendors)
    if any(not isinstance(v, str) or not v or v != v.strip() for v in vendors):
        raise ValueError("월별 원천 거래처코드는 문자형이어야 합니다.")
    vendors = tuple(sorted(set(vendors)))
    if 2 * (len(vendors) + 5) > balance.SQL_BIND_SAFE:
        raise ValueError("월별 원천 SQL 배치 매개변수 수를 확인해 주세요.")
    months = list(_months_back(as_of, history_from))
    day, oldest = balance.common._day(as_of), balance._month(history_from)
    full = int(day[6:]) == monthrange(int(day[:4]), int(day[4:6]))[1]
    last = day[:6] if full else months[1][0] if len(months) > 1 else None
    marks = ",".join("?" for _ in vendors)
    queries = {}
    if last is not None:
        statements, args = [], []
        for table, prefix, basis in (("260", "Rd26", "book"), ("270", "Rd27", "actual")):
            statements.append(f"""SELECT '{basis}' basis,{prefix}_Ven_Cd vendor,{prefix}_Io_YyMm month,
              SUM({prefix}_Supply_Price+{prefix}_Tax_Price) amount,COUNT_BIG(*) source_rows,
              SUM(CASE WHEN {prefix}_Supply_Price IS NULL OR {prefix}_Tax_Price IS NULL
                  THEN 1 ELSE 0 END) null_rows
              FROM dbo.Rddbc{table} WHERE {prefix}_Ven_Cd BETWEEN ? AND ?
              AND {prefix}_Ven_Cd IN ({marks}) AND {prefix}_Io_YyMm BETWEEN ? AND ?
              AND {prefix}_Receive_Di=?
              GROUP BY {prefix}_Ven_Cd,{prefix}_Io_YyMm""")
            args.extend((vendors[0], vendors[-1], *vendors, oldest, last, "00" if side == "sales" else "50"))
        queries["monthly"] = (" UNION ALL ".join(statements), tuple(args))
    if not full:
        table, prefix, _, trans, upper = balance.SIDES[side]
        queries["partial"] = (f"""SELECT A.basis,I.{prefix}_Ven_Cd vendor,
          LEFT(I.{prefix}_Trans_YyMmDd,6) month,SUM(A.supply+A.tax) amount,COUNT_BIG(*) source_rows,
          SUM(CASE WHEN A.supply IS NULL OR A.tax IS NULL THEN 1 ELSE 0 END) null_rows
          FROM dbo.Rddbc{table} I CROSS APPLY (VALUES
          ('book',I.{prefix}_Fin_Supply_Price,I.{prefix}_Fin_Tax_Price),
          ('actual',I.{prefix}_Supply_Price,I.{prefix}_Tax_Price)) A(basis,supply,tax)
          WHERE I.{prefix}_Ven_Cd BETWEEN ? AND ? AND I.{prefix}_Ven_Cd IN ({marks})
          AND I.{prefix}_Trans_YyMmDd BETWEEN ? AND ? AND I.{prefix}_Trans_Di='{trans}'
          AND I.{prefix}_Io_Gu<'{upper}'
          GROUP BY A.basis,I.{prefix}_Ven_Cd,LEFT(I.{prefix}_Trans_YyMmDd,6)""",
          (vendors[0], vendors[-1], *vendors, day[:6] + "01", day))
    return queries


@dataclass(frozen=True)
class MonthlyHistory:
    _side: str
    _as_of: str
    _history_from: str
    _scope: dict = field(repr=False)
    _room_id: str = field(repr=False)
    _vendors: tuple = field(repr=False)
    _amounts: dict = field(repr=False)
    _audit: tuple = field(repr=False)


def load_monthly_history(inputs, *, history_from):
    """Read both financial bases in vendor-set batches, never per vendor or month."""
    inputs._authorize()
    months = tuple(m for m, _ in _months_back(inputs.date_to, history_from))
    vendors = tuple(sorted(inputs._source["거래처코드"]))
    amounts, audit = {}, []
    size = (balance.SQL_BIND_SAFE - 10) // 2
    for group in batched(vendors, size):
        for purpose, (sql, args) in monthly_source_select(
                inputs.side, group, history_from, inputs.date_to).items():
            inputs._authorize()
            started = perf_counter()
            with balance.common.ascii_text_bindings(), balance.common.query_source("turnover_history."+purpose):
                frame = balance.common.execute_bound_select(sql, args, company_id=inputs._scope["company_id"])
            sql_ms = (perf_counter() - started) * 1000
            inputs._authorize()
            audit.append(dict(source=purpose, rows=len(frame), elapsed_ms=sql_ms))
            required = {"basis", "vendor", "month", "amount", "source_rows", "null_rows"}
            if not required.issubset(frame.columns):
                raise ValueError("월별 원천의 필수 컬럼이 없습니다.")
            for row in frame.to_dict("records"):
                key = tuple(str(row[k]).strip() for k in ("basis", "vendor", "month"))
                if key[0] not in {"book", "actual"} or key[1] not in group or key[2] not in months or key in amounts:
                    raise ValueError("월별 원천의 범위 또는 원본키가 일치하지 않습니다.")
                nulls = balance.ledger._money(row["null_rows"])
                if nulls < 0 or balance.ledger._money(row["source_rows"]) < 1:
                    raise ValueError("월별 원천 건수 진단을 확인해 주세요.")
                amounts[key] = None if nulls or pd.isna(row["amount"]) else balance.ledger._money(row["amount"])
    # Only a successful, complete SELECT window certifies absent monthly rows as zero activity.
    for basis in ("book", "actual"):
        for vendor in vendors:
            for month in months:
                amounts.setdefault((basis, vendor, month), 0)
    inputs._authorize()
    return MonthlyHistory(inputs.side, inputs.date_to, balance._month(history_from), deepcopy(inputs._scope),
                          inputs._room_id, vendors, amounts, tuple(audit))


def evaluate_monthly_turnover(inputs, history, *, basis="book", dimension="거래처별", amount_mode="재계산"):
    """Source-linked diagnostics, not a published ERP result with unverified bill options."""
    inputs._authorize()
    if amount_mode not in {"재계산", "합산"}:
        raise ValueError("소계 회전금액 계산은 재계산 또는 합산입니다.")
    if (basis not in {"book", "actual"} or history._scope != inputs._scope
            or history._room_id != inputs._room_id or history._side != inputs.side
            or history._as_of != inputs.date_to
            or history._vendors != tuple(sorted(inputs._source["거래처코드"]))):
        raise PermissionError("월별 원천과 계산 원본의 업무·기간·권한 범위가 다릅니다.")
    result = inputs.measures(dimension)
    key = {"거래처별": "거래처코드", "담당자별": "담당자코드", "거래처구분별": "거래처구분",
           "거래처그룹별": "거래처그룹코드", "거래처종류별": "거래처종류코드", "전체": None}[dimension]
    column = "기말장부잔고" if basis == "book" else "기말실잔고"
    days, statuses, evidence, amount_buckets = [], [], [], []
    for row in result.to_dict("records"):
        value = row["거래처코드"] if dimension == "거래처별" else row["집계값"]
        part = inputs._source if key is None else inputs._source[inputs._source[key].eq("" if value == "미등록" else value)]
        monthly_by_vendor = {
            code: {month: history._amounts[(basis, code, month)]
                   for month, _ in _months_back(inputs.date_to, history._history_from)}
            for code in part["거래처코드"]}
        if dimension == "거래처별":
            calculated = calculate_monthly_turnover(inputs.date_to, row[column], monthly_by_vendor[value],
                                                   history_from=history._history_from)
            buckets = turnover_amounts(calculated)
        else:
            calculated = calculate_turnover_subtotal(
                inputs.date_to, dict(zip(part["거래처코드"], part[column])), monthly_by_vendor,
                history_from=history._history_from, amount_mode=amount_mode)
            buckets = calculated["turnover_amounts"]
        days.append(calculated["days"])
        statuses.append(calculated["status"])
        evidence.append(calculated["steps"])
        amount_buckets.append(buckets)
    result["원천기반계산일수"] = pd.Series(days, index=result.index, dtype=object)
    result["월소진계산상태"] = statuses
    result["월별계산근거"] = evidence
    result["회전금액구간"] = amount_buckets
    result["회전일검증상태"] = "미도래어음·ERP 소계범위 미확정" if inputs.side == "sales" else "매입처 업무기준 미확정"
    result.attrs.update(publication_ready=False, balance_basis=basis, turnover_amount_mode=amount_mode,
                        monthly_sql=deepcopy(history._audit))
    inputs._authorize()
    return result
