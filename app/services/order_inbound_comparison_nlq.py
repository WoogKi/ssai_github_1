"""발주·입고 비교: 구문 판정과 권한 확인 후 코드 확정을 분리한다."""
from datetime import timedelta
from decimal import Decimal, localcontext
import re

import pandas as pd

from app.services import order_inbound_comparison as comparison
from app.services import product_supplier_scope_service as suppliers


_INTENT = re.compile(r"발주\s*(?:[·/ㆍ]|대비|와)?\s*입고\s*(?:DC\s*율\s*)?비교", re.I)
_PARTIES = {"manufacturer_codes": suppliers.SCOPE_MANUFACTURER,
            "order_vendor_codes": suppliers.SCOPE_ORDER_VENDOR}
_FIELDS = {
    "제약사": "manufacturer_codes", "제조사": "manufacturer_codes",
    "기본발주처": "order_vendor_codes", "제품코드": "exact_product_codes", "제품명": "physic_nm",
    **{label: key for key, (label, _, _) in comparison.CLASSIFICATIONS.items()},
}
_LABEL = re.compile(r"(?<!\S)(기본\s*발주처|제약사|제조사|제품\s*(?:코드|명|그룹|구분|분류))"
                    r"(\s*코드|명)?\s*[:=]?\s*")
_MODE = re.compile(r"(?<!\S)(?:조회\s*구분\s*[:=]?\s*)?(집계|상세)(?:로)?(?!\S)")


def _parts(value, key, code_label, literals):
    # A literal plus (C++, A+B) is not a separator inside a name.
    codes = key == "exact_product_codes" or code_label or (
        key in _PARTIES and re.fullmatch(r"[\d\s,+]+", value))
    parts = comparison.query.split_filter_values(value, codes=codes, literals=literals)
    if codes and key in _PARTIES and any(not re.fullmatch(r"[A-Za-z0-9]{5}", p) for p in parts):
        raise ValueError("거래처 코드는 선행 0을 포함해 5자리로 지정해 주세요.")
    return parts


def match_comparison(text):
    return bool(_INTENT.search(text) and not re.search(r"현재\s*표|이전\s*표|이\s*표(?:에서|의)", text))


def parse_comparison(text, *, today):
    from app.services.io_nlq import _QUOTED_VALUE, iter_nlq_period_clauses, resolve_nlq_period_clause

    plan = dict(action=comparison.ACTION, scope_bound=True, operation=None)
    try:
        # Protect literal names from period, mode and field-token parsing.
        literals = {}

        def literal(match):
            token = f"\x00{match.start()}\x00"
            literals[token] = match[0][1:-1].strip()
            return token

        raw, count = _INTENT.subn(" ", _QUOTED_VALUE.sub(literal, text))
        if count != 1:
            raise ValueError("발주·입고 비교 요청 하나만 지정해 주세요.")
        raw = re.sub(r"(?:조회|보여\s*줘|해\s*줘|해\s*주세요|[?.!])+\s*$", "", raw.strip()).strip()
        periods = list(iter_nlq_period_clauses(raw))
        if len(periods) > 1:
            raise ValueError("비교할 조회기간 하나만 지정해 주세요.")
        if periods:
            span = periods[0]
            start, end = resolve_nlq_period_clause(span, today=today)
            raw = raw[:span.start()] + " " + raw[span.end():]
            plan["period_policy"] = "explicit_period"
        else:
            start, end = (today - timedelta(days=30)).strftime("%Y%m%d"), today.strftime("%Y%m%d")
            plan["period_policy"] = "panel_default"
        modes = set(_MODE.findall(raw))
        if len(modes) > 1:
            raise ValueError("집계 또는 상세 중 하나만 지정해 주세요.")
        raw = _MODE.sub(" ", raw).strip()
        labels = list(_LABEL.finditer(raw))
        if raw[:labels[0].start() if labels else None].strip():
            raise ValueError("기간·조회구분과 제약사, 기본 발주처, 제품 조건을 명시해 주세요.")
        values, party_codes, classification_codes = {}, {}, {}
        for i, label in enumerate(labels):
            key = _FIELDS[re.sub(r"\s", "", label[1])]
            value = raw[label.end():labels[i+1].start() if i+1 < len(labels) else None].strip()
            explicit_code = (label[2] or "").strip() == "코드"
            parts = _parts(value, key, explicit_code, literals)
            if not label[2] and len(parts) > 1 and (key in _PARTIES or key in comparison.CLASSIFICATIONS):
                code_like = [p.isdigit() or (key in _PARTIES and bool(re.fullmatch(r"(?=.*\d)[A-Za-z0-9]{5}", p)))
                             for p in parts]
                if any(code_like) and not all(p.isdigit() for p in parts):
                    raise ValueError("명칭과 코드는 각각 별도 라벨로 지정해 주세요.")
            for part in parts:
                if key in comparison.CLASSIFICATIONS and (explicit_code or part.isdigit()):
                    classification_codes.setdefault(key, []).append(part)
                elif key in _PARTIES and (explicit_code or part.isdigit()):
                    if not re.fullmatch(r"[A-Za-z0-9]{5}", part):
                        raise ValueError("거래처 코드를 확인해 주세요.")
                    party_codes.setdefault(key, []).append(part.upper())
                else:
                    values.setdefault(key, []).append(part)
        params = dict(date_from=start, date_to=end, mode=next(iter(modes), "집계"))
        if "exact_product_codes" in values:
            params["exact_product_codes"] = values.pop("exact_product_codes")
        if "physic_nm" in values:
            names = list(dict.fromkeys(values.pop("physic_nm")))
            params["physic_nm"] = names[0] if len(names) == 1 else names
        plan.update(params=comparison.normalize(params), comparison_terms=values, party_codes=party_codes,
                    classification_codes=classification_codes,
                    dc_first=bool(re.search(r"DC\s*율\s*비교", text, re.I)))
    except ValueError as exc:
        plan.update(result_status="input_required", condition_hint=str(exc))
    return plan


def resolve_conditions(plan, scope):
    """Resolve the complete selection or none. Never broaden a failed lookup."""
    terms = plan["comparison_terms"]
    selected = {}
    catalog = None
    permission = comparison.FEATURE.required_permission
    for key, codes in plan.get("classification_codes", {}).items():
        if catalog is None:
            catalog = comparison.classification_options(scope)
        options = catalog[comparison.CLASSIFICATIONS[key][1]]
        if not set(codes).issubset(options):
            return f"{comparison.LABELS[key]} 코드 중 일치하지 않는 값이 있습니다."
        selected[key] = list(dict.fromkeys(codes))
    for key, codes in plan["party_codes"].items():
        codes = list(dict.fromkeys(codes))
        comparison.query.query_scope(permission, expected=scope)
        rows = suppliers.resolve_supplier_vendor_codes(codes, mode=_PARTIES[key])
        comparison.query.query_scope(permission, expected=scope)
        if set(codes) != {r["code"] for r in rows}:
            return f"{comparison.LABELS[key]} 코드 중 일치하지 않는 값이 있습니다."
        selected[key] = codes
    for key, values in terms.items():
        codes = []
        for term in dict.fromkeys(values):
            if key in _PARTIES:
                comparison.query.query_scope(permission, expected=scope)
                rows = suppliers.resolve_supplier_vendor_codes(
                    term, mode=_PARTIES[key], all_name_matches=True)
                comparison.query.query_scope(permission, expected=scope)
                candidates = {r["code"]: r["name"] for r in rows}
            else:
                if catalog is None:
                    catalog = comparison.classification_options(scope)
                options = catalog[comparison.CLASSIFICATIONS[key][1]]
                candidates = {k: v for k, v in options.items() if term.casefold() in v.casefold()}
            if not candidates:
                return f"{comparison.LABELS[key]}에 일치하는 후보가 없습니다. 명칭 또는 코드를 확인해 주세요."
            codes.extend(candidates)
        if key in selected:
            allowed = set(selected[key])
            codes = [code for code in codes if code in allowed]
            if not codes:
                return f"{comparison.LABELS[key]} 명칭과 코드에 동시에 일치하는 후보가 없습니다."
        selected[key] = list(dict.fromkeys(codes))
    plan["params"].update(selected)
    return ""


_DIMENSIONS = {
    "기본발주처": ["기본 발주처코드", "기본 발주처"],
    "제품": ["제품코드", "제품명"],
    "제품그룹": ["제품그룹"],
    "제품구분": ["제품구분"],
    "제품분류": ["제품분류"],
    "제약사": ["제약사코드", "제약사"],
    "매입처": ["매입처(발주처)코드", "매입처(발주처)명"],
    "재고적용처": ["재고적용처코드", "재고적용처명"],
    "제품코드": ["제품코드", "제품명"],
}


def _totals(source, keys):
    detail = "원천" in source
    if detail:
        source = source.loc[source["집계구분"].eq("포함")]
    fields = [s + k for s in comparison.SIDES for k in ("수량", "금액")]
    if not set(keys + fields) <= set(source):
        raise ValueError("발주·입고 비교 원본이 필요합니다.")
    # A missing side is blank. An unknown amount on a present row must not
    # silently disappear into a partial sum.
    values = source[keys + fields].copy()
    for side in comparison.SIDES:
        present = source["원천"].eq(side) if detail else source[side + "횟수"].notna()
        for suffix in ("수량", "금액"):
            col = side + suffix
            values[col] = values[col].where(present)
            values[col + "_missing"] = present & values[col].isna()
    with localcontext() as ctx:
        ctx.prec = 50
        grouped = values.groupby(keys or [lambda _: 0], sort=False, dropna=False)
        result = grouped[fields].sum(min_count=1)
        result["대상행수"] = grouped.size()
        for col in fields:
            result.loc[grouped[col + "_missing"].any(), col] = None
    return result.reset_index(drop=not keys)


_TIME = {"일자": "day", "요일": "weekday", "주": "week", "월": "month"}


def _period(values, name):
    from app.services.datetime_tool import week_range
    from app.ui.current_table_followups.time_grouping import derive_current_table_time_grouping
    dates = derive_current_table_time_grouping(values, "day" if name == "주" else _TIME[name])
    if dates.eq("").any():
        raise ValueError("거래일이 누락된 원본으로는 기간별 집계를 만들 수 없습니다.")
    if name == "주":
        from datetime import date
        starts = {day: week_range(date.fromisoformat(day)).start.isoformat() for day in dates.unique()}
        return dates.map(starts)
    return dates


def _analysis(evidence, name, detail, period_facts):
    """Reduce vouchers, not the rounded ratios or summed per-product counts."""
    raw, params, criteria = evidence
    keys = _DIMENSIONS.get(name, [name])
    time = name in _TIME
    with localcontext() as ctx:
        ctx.prec = 50
        events = comparison._prepare(raw)
        if not period_facts:
            period_facts = comparison._comparison_facts(events, comparison._summary(events))
        if time:
            days = pd.Series([r.txn for r, _ in events.values()]).drop_duplicates()
            buckets = dict(zip(days, _period(days, name)))
        groups = {}
        for r, m in events.values():
            if m[4]:
                continue
            if time:
                key = (buckets[r.txn],)
            else:
                fields = dict(zip(comparison.KEY + comparison.INFO, comparison._identity(r) + comparison._attributes(r)))
                key = tuple(comparison._text(fields[k]) for k in keys)
            orders, receipts, products, pairs = groups.setdefault(key, ([], [], set(), set()))
            (orders if r.src == "O" else receipts).append((r, m))
            products.add(r.product)
            pairs.add(comparison._key(r))

        def diff(a, b):
            return b - a if a is not None and b is not None else None

        def ratio(a, b):
            return b * 100 / a if a and b is not None else None

        rows = []
        for key, (orders, receipts, products, pairs) in groups.items():
            a, _ = comparison._fold(orders)
            b, _ = comparison._fold(receipts)
            rows.append([*key, len(products), a[0], b[0], a[1], b[1], diff(a[1], b[1]), ratio(a[1], b[1]),
                         a[3], b[3], diff(a[3], b[3]), ratio(a[3], b[3]), a[4], b[4], diff(a[4], b[4]),
                         len(orders) + len(receipts) if detail or time else len(pairs)])
    integers = ["제품수", *comparison.COUNTS, "대상행수"]
    numbers = ["발주수량", "입고수량", "수량 차이", "발주 대비 입고수량 비율(%)",
               "발주금액", "입고금액", "금액 차이", "발주 대비 입고금액 비율(%)",
               "평균 발주 DC율(%)", "평균 입고 DC율(%)", comparison.DIFF[-1]]
    frame = pd.DataFrame(rows, columns=keys + integers[:3] + numbers + integers[-1:], dtype=object)
    for field in (numbers[3], *numbers[7:]):
        frame[field] = frame[field].map(lambda x: round(x, 6) if x is not None else None)
    grain = "포함 거래행" if detail or time else "비교 키"
    facts = list(period_facts)
    gaps = frame[comparison.DIFF[-1]].dropna()
    if not gaps.empty:
        idx = max(gaps.index, key=lambda i: abs(gaps[i]))
        value = re.sub(r"[\r\n|`*<>\[\]]", " ", str(frame.at[idx, keys[-1]]))[:48]
        facts.append((name + "별 차이", f"{name}별 {len(frame):,}행 중 DC 비교 가능 {len(gaps):,}행 · "
                      f"절대 차이 최대 {value} · 입고−발주 {gaps[idx]:,.2f}%p"))
    else:
        facts.append((name + "별 차이", f"{name}별 {len(frame):,}행의 DC율은 양쪽 비교 불가"))
    return frame, f"{criteria} · {name}별 / 대상행수: {grain} · 기간 실적 비율(납품 이행률 아님)", dict(
        pinned_columns=keys, decimal_columns=numbers, exact_columns=integers, comparison_facts=facts,
        highlight_difference_columns=[comparison.DIFF[-1]])


def followup(text, source, *, evidence=None):
    frame, summary, display = _followup(text, source, evidence=evidence)
    if evidence and not frame.empty:
        # Filtering changes the population. Never use inherited DataFrame.attrs
        # from the full query for a subset, even when it has the same columns.
        criteria = evidence[2]
        if criteria not in summary:
            summary = f"{criteria} → {summary}"
        if "comparison_facts" not in display:
            with localcontext() as ctx:
                ctx.prec = 50
                filtered = all(field in frame for field in comparison.COUNTS + comparison.KEY)
                if not filtered and source.attrs.get("comparison_facts"):
                    display["comparison_facts"] = source.attrs["comparison_facts"]
                else:
                    events = comparison._prepare(evidence[0])
                    keys = frame if filtered else comparison._summary(events)
                    display["comparison_facts"] = comparison._comparison_facts(events, keys, filtered=filtered)
        if frame is not source:
            frame.attrs["comparison_facts"] = display["comparison_facts"]
    return frame, summary, display


def _followup(text, source, *, evidence=None):
    """Only consume the verified full frame, never issue a source query."""
    query = re.sub(r"\s+|[?!]", "", text).rstrip(".").upper()
    query = re.sub(r"^(?:현재표|이표)(?:에서|의)?", "", query)
    query = re.sub(r"(?:보여줘|알려줘|해줘|해주세요)$", "", query)
    detail = "원천" in source
    switch = re.fullmatch(r"(집계|상세)(?:로)?", query)
    if switch:
        target = switch[1] == "상세"
        if target != detail:
            if not evidence:
                raise ValueError("거래 원본이 보존되지 않아 조회구분 전환은 불가합니다. 기존 표의 합계는 가능합니다.")
            raw, params, _ = evidence
            source = comparison.project(raw, dict(params, mode=switch[1]), include_metrics=True)
        display = comparison.display_meta(source, target)
        if source.attrs.get("comparison_metrics"):
            display["comparison_metrics"] = source.attrs["comparison_metrics"]
        if source.attrs.get("comparison_facts"):
            display["comparison_facts"] = source.attrs["comparison_facts"]
        return source, (evidence[2] if evidence else "현재표") + " → " + switch[1], display
    dimension = re.fullmatch(r"(.+?)별(집계|DC율비교)(?:(발주금액|입고금액|발주수량|입고수량|DC율차이)?(오름차순|내림차순))?", query)
    if dimension:
        name = dimension[1]
        if name not in _DIMENSIONS and name not in _TIME:
            raise ValueError("제품·제약사·매입처·기본 발주처·재고적용처 또는 거래기간 기준을 지정해 주세요.")
        if evidence:
            frame, summary, display = _analysis(evidence, name, detail, source.attrs.get("comparison_facts"))
            if dimension[2] == "DC율비교":
                display["display_priority"] = display["decimal_columns"][-3:]
            return _sort_dimension(frame, dimension), summary, display
        if dimension[2] == "DC율비교":
            raise ValueError("거래별 기준금액이 없어 가중 DC율을 계산할 수 없습니다.")
        if name in _TIME:
            if not detail:
                raise ValueError("이 집계표에는 거래일 근거가 없습니다. 상세 원본에서 기간별 집계를 요청해 주세요.")
            source = source.loc[source["집계구분"].eq("포함")].copy()
            source[name] = _period(source["발주일자"].where(source["원천"].eq("발주"), source["입고일자"]), name)
    total = re.fullmatch(r"발주금액(?:과|및|,|·)?입고금액합계", query)
    if dimension or total:
        keys = _DIMENSIONS.get(dimension[1], [dimension[1]]) if dimension else []
        frame = _totals(source, keys)
        if dimension:
            frame = _sort_dimension(frame, dimension)
        if total:
            frame = frame[["발주금액", "입고금액", "대상행수"]]
        return frame, "전체 원본 중 집계 포함 실적 합계" + (" · 거래 근거 부재로 횟수·가중 DC율 제외" if dimension else ""), dict(
            pinned_columns=keys, exact_columns=["대상행수"],
            decimal_columns=[k for k in frame if k in comparison.DECIMAL_COLUMNS])

    if detail and evidence:
        source = comparison.project(evidence[0], dict(evidence[1], mode="집계"))
    if "원천" in source or not set(comparison.COUNTS + comparison.DIFF) <= set(source):
        raise ValueError("거래별 상세로는 상대측을 판단할 수 없습니다. 발주·입고 비교 집계표에서 요청해 주세요.")
    both = source["발주횟수"].notna() & source["입고횟수"].notna()
    dc = source[comparison.DIFF[-1]]
    threshold = comparison.DC_DISPLAY_THRESHOLD
    summary = "현재표 전체 기준 · 차이 = 입고 - 발주"
    if bound := re.fullmatch(r"(?:입고)?DC율(?:이)?(\d+(?:\.\d+)?)%P이상(낮아진|높아진)(?:제품|행)?", query):
        cutoff = max(threshold, Decimal(bound[1]))
        mask = both & dc.notna() & (dc.le(-cutoff) if bound[2] == "낮아진" else dc.ge(cutoff))
    elif re.fullmatch(r"DC율차이(?:가)?있는(?:것|제품|행)?(?:만)?", query):
        mask = both & dc.notna() & (dc.ge(threshold) | dc.le(-threshold))
    elif direction := re.fullmatch(r"입고DC율(?:이)?(낮아진|높아진|하락|상승)(?:제품|것|행)?(?:만)?", query):
        up = direction[1] in ("높아진", "상승")
        mask = both & dc.notna() & (dc.ge(threshold) if up else dc.le(-threshold))
    elif side := re.fullmatch(r"(발주|입고)만(?:있는)?(?:것|제품|행)?(?:만)?", query):
        mask = source[side[1] + "횟수"].notna() & ~both
    elif re.fullmatch(r"수량차이(?:가)?있는(?:제품|것|행)?(?:만)?", query):
        mask = both & source["수량 차이"].notna() & source["수량 차이"].ne(0)
    elif rank := re.fullmatch(r"(금액|DC율)차이(?:가)?(?:큰순서로|큰순|내림차순)", query):
        field = "금액 차이" if rank[1] == "금액" else comparison.DIFF[-1]
        source = source.sort_values(field, ascending=False, na_position="last", kind="stable")
        mask = slice(None)
        summary += " · 부호 포함 내림차순, 공란 마지막"
    else:
        raise ValueError("지원하는 비교 조건은 DC율·수량 차이, 단독 거래, 금액·DC율 차이 정렬, 기준별 집계입니다.")
    frame = source.loc[mask].reset_index(drop=True)
    display = comparison.display_meta(frame, False)
    if "DC율" in query:
        display["display_priority"] = comparison.DC_PRIORITY
    return frame, summary, dict(display, comparison_metrics=comparison.comparison_metrics(frame))


def _sort_dimension(frame, dimension):
    from app.ui.current_table_followups.time_grouping import sort_time_groups
    name, _, field, direction = dimension.groups()
    ascending = direction != "내림차순"
    if not field and name in _TIME:
        return sort_time_groups(frame, name, ascending=ascending)
    if not direction:
        return frame
    column = comparison.DIFF[-1] if field == "DC율차이" else field or _DIMENSIONS[name][0]
    if column not in frame:
        raise ValueError("현재표의 거래 근거로 해당 지표를 정렬할 수 없습니다.")
    return frame.sort_values(column, ascending=ascending, kind="stable", ignore_index=True)
