"""Period comparison of independent ERP order and receipt events."""
from collections import defaultdict
from datetime import date
from decimal import Decimal, localcontext
from functools import lru_cache
import re

import pandas as pd

from app.services import erp_table_query_service as query
from app.services.exact_product_selection import requested_codes
from app.services.rddbc_io_common import like_value
from app.services.utils import trim_result_text
from app.sims.meta.erp_table_feature_registry import ORDER_INBOUND_COMPARISON as FEATURE

ACTION = FEATURE.actions[0].action
CLASSIFICATIONS = {
    "groups": ("제품그룹", "0013", "Group"),
    "divisions": ("제품구분", "0004", "Di"),
    "classes": ("제품분류", "0028", "Gu"),
}
LABELS = {f.key: f.label for f in FEATURE.filters}
KEY = ["제품코드", "제품명", "규격", "매입처(발주처)코드", "매입처(발주처)명", "재고적용처코드", "재고적용처명"]
INFO = ["제약사코드", "제약사", "기본 발주처코드", "기본 발주처", "제품그룹", "제품구분", "제품분류"]
REFERENCE_CODES = ["매입처(발주처)코드", "재고적용처코드", "제약사코드", "기본 발주처코드"]
SIDES = ("발주", "입고")
COUNTS = ["발주횟수", "입고횟수"]
SEQUENCES = ("순번(원천)", "상세순번", "원발주순번", "원발주상세순번")
DIFF = ["수량 차이", "단가 차이", "금액 차이", "DC율 차이(%p)"]
DC_PRIORITY = ["발주 DC율(%)", "입고 DC율(%)", DIFF[-1], "기준단가", "DC율(%)"]


def _text(value):
    return "" if value is None or pd.isna(value) else str(value).strip()


@lru_cache(maxsize=4096)
def _day(value):
    if not re.fullmatch("[0-9]{8}", value):
        return ""
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        return ""


def normalize(params):
    p = dict(params or {})
    out = {"mode": p.get("mode", "집계"), "_display_context": "panel"}
    if out["mode"] not in ("집계", "상세"):
        raise ValueError("조회구분을 확인하세요.")
    for key in ("date_from", "date_to"):
        out[key] = _text(p.get(key)).replace("-", "")
        if not _day(out[key]):
            raise ValueError("조회기간을 확인하세요.")
    if out["date_from"] > out["date_to"]:
        raise ValueError("시작일이 종료일보다 늦습니다.")
    if codes := requested_codes(p):
        out["exact_product_codes"] = list(codes)
    names = p.get("physic_nm")
    if isinstance(names, (tuple, list)):
        if not names or any(not isinstance(v, str) or not v.strip() for v in names):
            raise ValueError("제품명 목록을 확인하세요.")
        out["physic_nm"] = list(dict.fromkeys(v.strip() for v in names))
    elif name := _text(names):
        out["physic_nm"] = name
    for key in ("manufacturer_codes", "order_vendor_codes", *CLASSIFICATIONS):
        if key not in p:
            continue
        values = p[key]
        if not isinstance(values, (list, tuple)) or not values or any(
                not isinstance(v, str) or not v.strip() for v in values):
            raise ValueError(f"{LABELS[key]} 선택값을 확인하세요.")
        out[key] = list(dict.fromkeys(v.strip() for v in values))
    return out


def classification_options(scope):
    groups = {group: {} for _, group, _ in CLASSIFICATIONS.values()}
    query.query_scope(FEATURE.required_permission, expected=scope)
    frame = query.execute_bound_select("""
        SELECT Rd01_Gcode, Rd01_Tcode, Rd01_Hnm FROM dbo.Rddbc010
        WHERE Rd01_Gcode IN (?,?,?) AND ISNULL(Rd01_Del_Flag, '') <> 'Y'
        ORDER BY Rd01_Gcode, Rd01_Tcode
    """, tuple(groups), company_id=scope["company_id"])
    query.query_scope(FEATURE.required_permission, expected=scope)
    for group, code, label in frame.itertuples(index=False, name=None):
        if _text(code):
            groups[_text(group)][_text(code)] = _text(label)
    return groups


def build_select(p, limit):
    # One union, no order-to-receipt join. Master attributes are optional
    # unless the corresponding filter was requested.
    binds, clauses = [], []
    branches = []
    for day, product in (("D.Rd18_Or_YyMmDd", "D.Rd18_Physic_Cd"), ("I.Rd11_In_YyMmDd", "I.Rd11_Physic_Cd")):
        where = day + " BETWEEN ? AND ?"
        binds.extend([p["date_from"], p["date_to"]])
        if codes := p.get("exact_product_codes"):
            where += f" AND {product} IN ({','.join('?' for _ in codes)})"
            binds.extend(codes)
        branches.append(where)
    if p.get("physic_nm"):
        names = p["physic_nm"] if isinstance(p["physic_nm"], list) else [p["physic_nm"]]
        clauses.append("(" + " OR ".join("P.Rd04_Physic_Nm LIKE ?" for _ in names) + ")")
        binds.extend(like_value(name) for name in names)
    filters = {"manufacturer_codes": "Ven_Cd", "order_vendor_codes": "Orven_Cd"}
    for key, (_, group, field) in CLASSIFICATIONS.items():
        if p.get(key):
            clauses.append(f"P.Rd04_Physic_{field}_Gcode = ?")
            binds.append(group)
            filters[key] = "Physic_" + field
    for key, field in filters.items():
        if values := p.get(key):
            clauses.append(f"P.Rd04_{field} IN ({','.join('?' for _ in values)})")
            binds.extend(values)
    if len(binds) > 2090:
        raise ValueError("선택한 코드 수를 줄여 주세요.")
    joins = " ".join(
        f"LEFT JOIN dbo.Rddbc010 C{i} ON C{i}.Rd01_Gcode=P.Rd04_Physic_{field}_Gcode "
        f"AND C{i}.Rd01_Tcode=P.Rd04_Physic_{field}"
        for i, (_, _, field) in enumerate(CLASSIFICATIONS.values())
    )
    sql = f"""
WITH events AS (
 SELECT 'O' src, D.Rd18_Or_YyMmDd txn, D.Rd18_OrVen_Cd vendor, D.Rd18_Physic_Cd product,
        D.Rd18_Stock_Apply_Cd site, D.Rd18_Or_Seq seq, D.Rd18_Orsub_Seq sub,
        D.Rd18_Or_Di status_cd, D.Rd18_Quantity qty, D.Rd18_Oquantity bonus,
        D.Rd18_Unit_Cost price, D.Rd18_In_Quantity received,
        NULL supply, NULL vat, NULL ref_day, NULL ref_seq, NULL ref_sub
 FROM dbo.Rddbc180 D JOIN dbo.Rddbc170 H ON H.Rd17_Or_YyMmDd=D.Rd18_Or_YyMmDd
   AND H.Rd17_Orven_Cd=D.Rd18_OrVen_Cd AND H.Rd17_Or_Seq=D.Rd18_Or_Seq
 WHERE {branches[0]}
 UNION ALL
 SELECT 'I', I.Rd11_In_YyMmDd, I.Rd11_Ven_Cd, I.Rd11_Physic_Cd, I.Rd11_Stock_Apply_Cd,
        I.Rd11_In_Seq, NULL, I.Rd11_Io_Gu, I.Rd11_Quantity, I.Rd11_Oquantity,
        I.Rd11_Fin_Unit_Cost, NULL, I.Rd11_Fin_Supply_Price, I.Rd11_Fin_Tax_Price,
        I.Rd11_Or_YyMmDd, I.Rd11_Or_Seq, I.Rd11_Orsub_Seq
 FROM dbo.Rddbc110 I WHERE {branches[1]}
)
SELECT TOP ({int(limit)+1}) E.*, P.Rd04_Physic_Nm product_name, P.Rd04_Standard spec,
 V.Rd03_Ven_Nm vendor_name, S.Rd03_Ven_Nm site_name,
 P.Rd04_Ven_Cd maker, M.Rd03_Ven_Nm maker_name, P.Rd04_Orven_Cd supplier, B.Rd03_Ven_Nm supplier_name,
 C0.Rd01_Hnm group_name, C1.Rd01_Hnm division_name, C2.Rd01_Hnm class_name,
 P.Rd04_Insu_Date d1, P.Rd04_Insu_Price p1, P.Rd04_Before_Insu_Date d2,
 P.Rd04_Before_Insu_Price p2, P.Rd04_Acc_Unit factor, P.Rd04_Unit unit_name, P.Rd04_Pack_Unit pack
FROM events E LEFT JOIN dbo.Rddbc040 P ON E.product=P.Rd04_Physic_Cd
LEFT JOIN dbo.Rddbc030 V ON E.vendor=V.Rd03_Ven_Cd
LEFT JOIN dbo.Rddbc030 S ON E.site=S.Rd03_Ven_Cd
LEFT JOIN dbo.Rddbc030 M ON P.Rd04_Ven_Cd=M.Rd03_Ven_Cd
LEFT JOIN dbo.Rddbc030 B ON P.Rd04_Orven_Cd=B.Rd03_Ven_Cd
{joins}
{"WHERE " + " AND ".join(clauses) if clauses else ""}
ORDER BY E.product,E.vendor,E.site,E.txn,E.src,E.seq,E.sub
"""
    return sql, binds


def _number(v):
    if v is None or pd.isna(v):
        return None
    value = Decimal(str(v))
    if not value.is_finite():
        raise ValueError("거래 숫자를 확인하세요.")
    return value


def _basis(r):
    slots = {}
    for stamp, price in ((r.d1, r.p1), (r.d2, r.p2)):
        day, value = _day(_text(stamp)), _number(price)
        if not day:
            if value:
                return "", None, "가격 적용일 미확정"
        elif day <= _day(r.txn):
            slots.setdefault(day, set()).add(value)
    if not slots:
        return "", None, "거래일 유효 기준가 없음"
    day = max(slots)
    if len(slots[day]) != 1:
        return day, None, "동일 적용일 가격 충돌"
    value = next(iter(slots[day]))
    if value is None or value <= 0:
        return day, None, "기준가 누락 또는 비양수"
    if r.factor is None or r.factor <= 0:
        return day, None, "계산단위 미확정"
    return day, value * r.factor, ""


def _dc(amount, basis):
    if amount is not None and basis:
        return (basis - amount) * 100 / basis


def _measure(r):
    day, base, reason = _basis(r)
    order = r.src == "O"
    if order and r.status_cd not in ("1", "2", "3"):
        excluded = "비교 제외 발주상태"
    elif not order and not re.fullmatch("0[0-9]{2}", r.status_cd):
        excluded = "정상입고 외"
    elif r.qty is None or r.qty < 0 or (order and r.qty + (r.bonus or 0) < 0):
        excluded = "수량 확인 필요"
    else:
        excluded = ""
    amount = r.price * r.qty if r.price is not None and r.qty is not None else None
    if r.qty == 0:
        amount = Decimal(0)
    if r.price is None:
        reason = "발주단가 누락" if order else "장부단가 누락"
    if not r.qty:
        reason = "유상수량 없음"
    return day, base, amount, reason, excluded

def _pk(r):
    return (r.src, r.txn, r.vendor, r.seq, r.sub)


def _key(r):
    # Unknown sites on opposite sides are not evidence of a common site.
    return (r.product, r.vendor, r.site, "" if r.site else r.src)


def _identity(r):
    return [r.product, r.product_name, r.spec, r.vendor, r.vendor_name, r.site, r.site_name]


def _attributes(r):
    return [r.maker, r.maker_name, r.supplier, r.supplier_name, r.group_name, r.division_name, r.class_name]


def _prepare(frame):
    events = {}
    for raw in frame.itertuples(index=False):
        r = raw._replace(**{k: _text(getattr(raw, k)) for k in (
            "src", "txn", "vendor", "product", "site", "seq", "sub", "status_cd",
            "ref_day", "ref_seq", "ref_sub", "maker", "supplier")},
            **{k: _number(getattr(raw, k)) for k in ("qty", "bonus", "price", "factor", "supply", "vat", "received")})
        key = _pk(r)
        if not (_day(r.txn) and r.vendor and r.product and r.seq and (r.src == "I" or r.sub)):
            raise ValueError("원천 전표 식별값이 불완전합니다.")
        if key in events:
            raise ValueError("발주·입고 원천 키 중복을 확인하세요. 중복 집계하지 않았습니다.")
        events[key] = (r, _measure(r))
    return events


def _fold(items):
    if not items:
        return [None] * 6, ""
    qty = sum(r.qty for r, _ in items)
    count = len({(r.txn, r.vendor, r.seq) for r, _ in items})
    bonus = sum(r.bonus for r, _ in items) if all(r.bonus is not None for r, _ in items) else None
    paid = [(r, m) for r, m in items if r.qty]
    reasons = list(dict.fromkeys(m[3] for _, m in paid if m[3]))
    amount = sum(m[2] for _, m in paid) if all(m[2] is not None for _, m in paid) else None
    avg = amount / qty if qty and amount is not None else None
    basis = sum(r.qty * m[1] for r, m in paid) if not reasons else None
    dc = _dc(amount, basis)
    return [count, qty, avg, amount, dc, bonus], ", ".join(reasons) if qty else "유상수량 없음"


def _ledger(items):
    if not items:
        return [None, None, ""]
    if any(r.supply is None or r.vat is None for r, _ in items):
        return [None, None, "확정 공급가액·세액 누락"]
    total = sum(r.supply + r.vat for r, _ in items)
    if any(m[2] is None for _, m in items):
        return [total, None, "입고금액 미확정"]
    gaps = [r.supply + r.vat - m[2] for r, m in items]
    count = sum(gap != 0 for gap in gaps)
    return [total, sum(gaps), f"차이 {count}건" if count else "일치"]


def _summary(events):
    # Separate reductions first; combine only the two unique key maps.
    sides = {"O": defaultdict(list), "I": defaultdict(list)}
    masters = {}
    for r, m in events.values():
        if not m[4]:
            key = _key(r)
            sides[r.src][key].append((r, m))
            masters[key] = r
    columns = KEY + [label.format(s) for s in SIDES
                     for label in ("{}횟수", "{}수량", "평균 {}단가", "{}금액", "{} DC율(%)", "{}할증수량")]
    columns += DIFF + ["비교 상태", "발주 DC 사유", "입고 DC 사유", "장부총액", "장부총액-입고금액", "장부 대사"] + INFO
    rows = []
    for key, r in masters.items():
        a, reason_a = _fold(sides["O"].get(key))
        b, reason_b = _fold(sides["I"].get(key))
        diff = [y - x if x is not None and y is not None else None for x, y in zip(a[1:5], b[1:5])]
        state = ("적용처 미확정" if not r.site else "입고만" if not a[0] else
                 "발주만" if not b[0] else "기간 비교")
        rows.append(_identity(r) + a + b + diff + [state, reason_a, reason_b]
                    + _ledger(sides["I"].get(key)) + _attributes(r))
    return pd.DataFrame(rows, columns=columns, dtype=object)


def _sequence_values(values):
    """Project normalized voucher strings only after matching the original keys."""
    numbers = []
    for value in values:
        if value == "":
            numbers.append(None)
        elif re.fullmatch(r"[0-9]+(?:\.0+)?", value):
            numbers.append(int(value.partition(".")[0]))
        else:
            raise ValueError(f"{values.name}에 정수가 아닌 전표 순번이 있습니다.")
    return pd.array(numbers, dtype="Int64")


def _details(events, p):
    links, states, receipts = {}, {}, defaultdict(list)
    for key, (r, m) in events.items():
        if r.src != "I":
            continue
        ref = ("O", r.ref_day, r.vendor, r.ref_seq, r.ref_sub)
        if not any(v.strip("0") for v in (r.ref_day, r.ref_seq, r.ref_sub)):
            states[key] = "발주 참조 없음"
        elif not _day(r.ref_day) or not all(v.strip("0") for v in (r.ref_seq, r.ref_sub)):
            states[key] = "참조 불완전"
        elif not p["date_from"] <= r.ref_day <= p["date_to"]:
            states[key] = "기간 외 참조"
        elif ref not in events or not r.site or _key(events[ref][0]) != _key(r):
            states[key] = "연결 미확정"
        else:
            links[key] = ref
            if not m[4]:
                receipts[ref].append(r)
            else:
                states[key] = "참조 일치 · 비교 제외"
    columns = KEY + [
        "원천", "발주일자", "입고일자", "순번(원천)", "상세순번", "발주상태", "입고수불",
        "집계구분", "발주수량", "발주할증수량", "발주단가", "발주금액", "입고수량", "입고할증수량",
        "입고 장부단가", "입고금액", "기준단가 적용일자", "기준단가", "DC율(%)", "DC 사유",
        "계산단위", "단위", "포장단위", "장부공급가액", "장부세액", "장부총액", "장부총액-입고금액",
        "장부 대사", "발주상 기입고수량", "연결 상태", "연결입고건수", "원발주일자", "원발주순번", "원발주상세순번",
    ] + INFO
    rows = []
    for key, (r, measurement) in events.items():
        day, base, amount, reason, excluded = measurement
        order = r.src == "O"
        ref = links.get(key)
        parent = key if order else ref
        matches = receipts.get(parent, ())
        state = states.get(key, "기간 내 연결입고 없음")
        if matches and key not in states:
            target = events[parent][0].qty
            total = sum(x.qty for x in matches)
            state = "복수입고" if len(matches) > 1 else "연결입고"
            if target is not None and total != target:
                state += " · 기간 내 부분" if total < target else " · 수량 초과"
        ledger = _ledger([] if order else [(r, measurement)])
        measures = [r.qty, r.bonus, r.price, amount]
        empty = [None] * 4
        rows.append(_identity(r) + [
            "발주" if order else "입고", _day(r.txn) if order else "", "" if order else _day(r.txn),
            r.seq, r.sub, r.status_cd if order else "", "" if order else r.status_cd,
            "제외: " + excluded if excluded else "포함",
        ] + (measures + empty if order else empty + measures) + [
            day, base, None if reason else _dc(r.price, base), reason, r.factor, r.unit_name, r.pack,
            r.supply, r.vat, *ledger, r.received, state, len(matches) if order else None,
            _day(ref[1]) if ref else "", ref[3] if ref else "", ref[4] if ref else "",
        ] + _attributes(r))
    result = pd.DataFrame(rows, columns=columns, dtype=object)
    for col in SEQUENCES:
        result[col] = _sequence_values(result[col])
    return result


DC_DISPLAY_THRESHOLD = Decimal("0.005")


def comparison_metrics(summary):
    """Count comparison keys, never receipt lines or the visible page."""
    orders = summary["발주횟수"].notna()
    receipts = summary["입고횟수"].notna()
    both = orders & receipts
    changes = summary.loc[both, DIFF[-1]].dropna().map(lambda value: round(value, 6))
    threshold = DC_DISPLAY_THRESHOLD
    higher, lower = int((changes >= threshold).sum()), int((changes <= -threshold).sum())
    metrics = dict(products=summary["제품코드"].nunique(), rows=len(summary),
                   both=int(both.sum()), orders_only=int((orders & ~receipts).sum()),
                   receipts_only=int((receipts & ~orders).sum()), changed=higher + lower,
                   higher=higher, lower=lower, same=len(changes) - higher - lower)
    for side in SIDES:
        for suffix in ("수량", "금액"):
            name = side + suffix
            amounts = summary.loc[orders if side == "발주" else receipts, name]
            metrics[name] = str(sum(amounts)) if len(amounts) and amounts.notna().all() else None
    return metrics


def _comparison_facts(events, summary, *, filtered=False, metrics=None):
    """Bind a compact period comparison to this result, not to the newest chat."""
    def label(value):
        return re.sub(r"[\r\n|`*<>\[\]]", " ", _text(value))[:48]

    def fmt(value, suffix=""):
        return "비교 불가" if value is None else f"{value:,.2f}{suffix}"

    def ratio(order, receipt):
        return fmt(receipt * 100 / order if order and receipt is not None else None, "%")

    # A blank application site on the two sides must never link unrelated events.
    selected = None
    if filtered:
        selected = {(_text(p), _text(v), _text(site), "" if _text(site) else "I" if pd.isna(count) else "O")
                    for p, v, site, count in summary[[KEY[0], KEY[3], KEY[5], COUNTS[0]]].itertuples(index=False, name=None)}
    sides = {"O": [], "I": []}
    by_party = {"제약사": defaultdict(list), "실제 매입처": defaultdict(list)}
    for r, m in events.values():
        if m[4] or (selected is not None and _key(r) not in selected):
            continue
        item = (r, m)
        sides[r.src].append(item)
        by_party["제약사"][(r.maker, r.maker_name)].append(item)
        by_party["실제 매입처"][(r.vendor, r.vendor_name)].append(item)
    if not any(sides.values()):
        return [("집계 범위", "집계 포함 거래가 없어 기간 실적을 계산할 수 없습니다.")]

    a, b = (_fold(items)[0] for items in sides.values())
    gap = b[4] - a[4] if a[4] is not None and b[4] is not None else None
    rows = []
    for side, values in zip(SIDES, (a, b)):
        count, qty, _, amount, dc, _ = values
        rows.append((side, f"{side} {count:,}건 · 수량 {fmt(qty)} · 금액 {fmt(amount,'원')} · 가중 DC율 {fmt(dc,'%')}"
                     if count else f"{side} 실적 없음"))
    rows.append(("기간 실적", f"발주 대비 입고수량 {ratio(a[1], b[1])} · 입고금액 {ratio(a[3], b[3])} · DC율 차이 {fmt(gap,'%p')}"))
    metrics = metrics or comparison_metrics(summary)
    rows.append(("비교 범위", "제품 {products:,}개 · 기간 비교키 {rows:,}행 · 양쪽 {both:,} · 발주만 {orders_only:,} · 입고만 {receipts_only:,}".format(**metrics)))
    rows.append(("기간 비교키별 DC율", "입고 DC율 상승 {higher:,} · 하락 {lower:,} · 동일 {same:,}".format(**metrics)
                 + f" · 비교 불가 {len(summary)-metrics['same']-metrics['changed']:,}"))
    for group, buckets in by_party.items():
        for (code, name), items in sorted(buckets.items(), key=lambda entry: -len(entry[1]))[:2]:
            values = [_fold([item for item in items if item[0].src == side])[0] for side in ("O", "I")]
            pairs = [f"{side} {fmt(v[3],'원')} / 가중 DC {fmt(v[4],'%')}" if v[0] else f"{side} 없음"
                     for side, v in zip(SIDES, values)]
            rows.append((group, f"{group} 포함 거래행 상위 · {label(name)}({label(code)}) · " + " · ".join(pairs)))
    changes = summary.loc[summary[DIFF[-1]].notna(), [KEY[0], KEY[1], KEY[3], KEY[5], DIFF[-1]]]
    for direction, sign in (("상승", 1), ("하락", -1)):
        top = max(changes.itertuples(index=False, name=None), key=lambda row: sign * row[-1], default=None)
        if top and sign * round(top[-1], 6) >= DC_DISPLAY_THRESHOLD:
            rows.append((direction, f"기간 비교키 최대 {direction} · {label(top[1])}({label(top[0])}) · "
                         f"매입처 {label(top[2])} / 적용처 {label(top[3])} · {fmt(top[-1],'%p')}"))
    return rows


def project(frame, p, *, include_metrics=False):
    with localcontext() as ctx:
        ctx.prec = 50
        events = _prepare(frame)
        detail = p["mode"] == "상세"
        result = _details(events, p) if detail else _summary(events)
        if include_metrics:
            # Match the six-place comparison projection before display rounding.
            summary = _summary(events) if detail else result
            result.attrs["comparison_metrics"] = comparison_metrics(summary)
            result.attrs["comparison_facts"] = _comparison_facts(
                events, summary, metrics=result.attrs["comparison_metrics"])
        # Round derived ratios only after subtraction and aggregation.
        for col in ("평균 발주단가", "평균 입고단가", "발주 DC율(%)", "입고 DC율(%)",
                    "DC율(%)", "단가 차이", "DC율 차이(%p)"):
            if col in result:
                result[col] = result[col].map(lambda v: round(v, 6) if v is not None else None)
        # Project after aggregation: actual vendor and site remain separate grouping keys.
        result = result[[col for col in result if col not in REFERENCE_CODES] + REFERENCE_CODES]
        result.attrs["excluded"] = sum(bool(m[4]) for _, m in events.values())
        return trim_result_text(result)


def _read(params, *, export=False, expected_scope=None):
    p = normalize(params)
    scope = query.query_scope(FEATURE.required_permission, expected=expected_scope, export=export)
    limits = query.registered_query_limits(p, source_limit_env=FEATURE.source_limit_env)
    sql, args = build_select(p, limits.source_top)
    with query.ascii_text_bindings():
        frame = query.execute_bound_select(sql, args, company_id=scope["company_id"])
    if len(frame) > limits.source_top:
        raise ValueError(f"기간 원천이 {limits.source_top:,}건을 초과했습니다. 기간 또는 제품을 좁혀 주세요.")
    full = project(frame, p, include_metrics=not export)
    query.query_scope(FEATURE.required_permission, expected=scope, export=export)
    if export:
        return full
    shown = full.head(limits.display_top).copy()
    criteria = [f"{_day(p['date_from'])} ~ {_day(p['date_to'])}", p["mode"]]
    criteria.extend(f"{LABELS[k]}: {', '.join(v) if isinstance(v, list) else v}"
                    for k, v in p.items() if k in LABELS and k not in ("date_from", "date_to", "mode"))
    criteria.append(f"원천 {len(frame):,}건 중 집계 제외 {full.attrs['excluded']:,}건")
    summary = " | ".join(criteria)
    out = query.build_feature_result(table=FEATURE.table_key, title=ACTION, params=p, df=shown, summary_md="")
    if not full.empty:
        out.update(df=full, df_display=shown, columns=list(full), records=shown.to_dict("records"),
                   message=f"{ACTION} {len(full):,}건")
    detail = p["mode"] == "상세"
    if not full.empty:
        # Session only: the displayed projection lacks voucher identity and exact bases.
        out["_comparison_input"] = (frame, p, summary)
    out["meta"].update(query_scope=scope, query_summary=summary,
        **display_meta(full, detail),
        comparison_metrics=full.attrs["comparison_metrics"], comparison_facts=full.attrs["comparison_facts"],
        calculation_basis="발주 1·2·3 전표 / 입고 0xx 상세 · 유상 기준 · 할증 별도",
        row_count_total=len(full), row_count=len(full), row_count_display=len(shown), displayed_rows=len(shown),
        export_row_count=len(full), full_source_verified=True, source_table="Rddbc170/180 + Rddbc110")
    return out


def display_meta(full, detail):
    pins = KEY[:2] + (["규격", "매입처(발주처)명", "재고적용처명", "원천"] if detail else [])
    return dict(pinned_columns=pins,
        display_date_by_source={"발주":"발주일자", "입고":"입고일자"} if detail else {},
        hidden_display_columns=["발주 DC 사유", "입고 DC 사유", "DC 사유", "장부 대사"],
        highlight_difference_columns=[DIFF[-1]],
        exact_columns=["연결입고건수", *SEQUENCES] if detail else COUNTS,
        decimal_columns=[k for k in full if k in DECIMAL_COLUMNS])


DECIMAL_COLUMNS = set(DIFF + [
    "발주수량", "입고수량", "발주단가", "입고 장부단가", "평균 발주단가", "평균 입고단가", "발주금액", "입고금액",
    "발주할증수량", "입고할증수량", "발주 DC율(%)", "입고 DC율(%)", "기준단가", "DC율(%)", "계산단위",
    "장부공급가액", "장부세액", "장부총액", "장부총액-입고금액", "발주상 기입고수량",
])


def get_result(params, *, expected_scope=None):
    return _read(params, expected_scope=expected_scope)


def get_export_df(params, *, expected_scope):
    return _read(params, export=True, expected_scope=expected_scope)
