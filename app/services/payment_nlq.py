"""Grammar adapter for registered scope-bound ERP detail queries. No source I/O."""

from __future__ import annotations

import re
from decimal import Decimal
from functools import lru_cache

from app.services.erp_table_query_service import (
    calendar_month_period,
    normalize_detail_params,
)
from app.sims.meta.rddbc_payment_meta import ACTION_TITLES, NOTE_BUSINESS_CODES, REPORT_TITLES, TITLES
from app.services.io_nlq import NLQ_PERIOD_CLAUSE, match_nlq_period_prefix, resolve_nlq_period_clause

_DOMAIN = {"입출금": "310", "입금": "310", "출금": "310", "어음": "320", "담보": "330"}
_ACTION_END = r"(?=(?:조회|검색|내역|상세|목록)(?=\s|$|[?!.])|\s|$|[?!.])"
_ANCHOR = re.compile(
    r"(?<![가-힣A-Za-z0-9_])(입출금|입금|출금|어음|담보)(?:만)?" + _ACTION_END
)
_QUOTE = re.compile(r"""'[^']*'|"[^"]*" """.strip())
_GENERAL = re.compile(
    r"설명|차이|장단점|무엇|뭐야|무슨|어떻게|뜻|방법|이란|번역|사용법|정의|알고\s*싶|인가요|할까요"
)
_LABEL_ALIASES = {
    "vendor_name": ("주거래처명",),
    "vendor_cd": ("주거래처코드",),
    "reference_vendor_name": ("매출참조처명",),
    "transfer_vendor_name": ("외상매출대체처명",),
    "note_seq": ("어음번호 순번",),
    "slip_seq": ("전표번호 순번",),
    "permit_seq": ("허가번호 순번",),
    "amount_from": ("금액 하한",),
    "amount_to": ("금액 상한",),
    "flow_name": ("입출금 세부구분명",),
    "remark": ("비고내용",),
}
_ROLE_LABELS = {
    "Receive_YyMmDd": ("입출금일자", "입출금일"),
    "Slip_YyMmDd": ("전표일자", "전표일"),
    "Add_Date": ("등록일자", "등록일"),
    "Mod_Date": ("수정일자", "수정일"),
    "Draft_YyMmDd": ("발행년월일", "발행일"),
    "Maturit_YyMmDd": ("만기년월일", "만기일", "만기"),
}
_NUMBER = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_MONEY = rf"-?{_NUMBER}(?:\s*(?:천만|억|만|천)(?:\s*{_NUMBER})?)*\s*원?"
_DAY = r"(?:\d{4}-\d{2}-\d{2}|\d{8})"
_END = r"(?=\s|$)"
_BAD = "업무·조회조건 또는 집계 기준을 확인해 주세요. 조회하지 않았습니다."
_REPORT_ANCHOR = re.compile(r"(?<![가-힣\w])(?:(입출금|어음|담보)\s*(만기\s*(?:현황|조회)|연계\s*(?:조회|현황)|이력(?:\s*조회)?)"
                            r"|(?:연결된|연계된)\s*(입출금|어음|담보)|거래\s*연계\s*조회"
                            r"|(입출금|어음|담보)의\s*(?:연결|관련)\s*(입출금|어음|담보)\s*건수)(?:을|를)?(?=\s|$|[?!.])")


def _report_id(match):
    table = _DOMAIN.get(match[1] or match[3] or match[4], "320")
    return ("due" if (match[2] or "").startswith("만기") else "link")+table


def _alternatives(words):
    return _label_pattern(tuple(sorted({w.replace(" ", "") for w in words}, key=lambda w: (-len(w), w))))


@lru_cache(maxsize=32)
def _label_pattern(words):
    return "|".join(r"\s*".join(map(re.escape, w)) for w in words)


class ConditionHint(ValueError):
    """User-facing hint constructed only from registered labels and fixed instructions."""


def _field_hint(spec, key):
    kind = spec["filters"][key][1]
    form = {"name": "명칭을 입력해 주세요. 공백이 있는 값은 따옴표로 묶어 주세요.",
            "text": "검색할 문자열을 입력해 주세요.", "code": "문자코드를 입력해 주세요. 선행 0은 유지합니다.",
            "money": "정수 금액 또는 금액 범위를 입력해 주세요.", "integer": "정수 또는 정수 범위를 입력해 주세요.",
            "date": "YYYY-MM-DD 또는 YYYYMMDD 날짜를 입력해 주세요."}
    return ConditionHint(f'{spec["filter_labels"][key]} 조건: {form[kind]}')


@lru_cache(maxsize=8)
def contract(table):
    from importlib import import_module
    from app.ui.current_table_followups.generic import _group_aliases

    if table in REPORT_TITLES or table=="link310":
        from app.services.transaction_reports import report_spec
        spec = report_spec(table)
    else:
        spec = import_module(f"app.services.rddbc{table}_service").SPEC
    labels, groups, roles = {}, {}, {}
    for k, (_, kind, _) in spec["filters"].items():
        label = spec["filter_labels"][k].replace("거레처", "거래처")
        if k in {
            "flow_code",
            "note_type",
            "note_class",
            "collateral_kind",
        } and not label.endswith("코드"):
            label += "코드"
        for term in (label, *_LABEL_ALIASES.get(k, ()), *spec.get("filter_aliases", {}).get(k, ())):
            labels[term.replace(" ", "")] = k
        if kind == "name":
            for term in _group_aliases(label):
                groups[term] = label
    # Grouping roles must refer to actual output columns, not service filter ids.
    for term, col in spec.get("group_aliases", {}).items():
        if col in groups.values():
            groups[term] = col
    groups.update({"업무구분": spec["category_label"], "거래처": "거래처명"})
    groups.update({dim: dim for dim in spec.get("dimensions", ())})
    groups["담당자"] = spec["filter_labels"]["vendor_staff_name"]
    if table.startswith("due"):
        groups.update({"월": "만기월","만기상태":"만기 상태"})
    if table in REPORT_TITLES or table=="link310":
        labels["순번"] = "note_seq"
    if table == "link330":
        labels.update({"담보번호":"note_no","담보번호순번":"note_seq","담보순번":"note_seq"})
    if table.endswith("310"):
        groups.update(
            {
                "담당자": "거래처 담당자명",
                "입출금구분": "입출금구분명",
                "입출금": "입금/출금 구분",
                "입금/출금": "입금/출금 구분",
            }
        )
    if table.endswith("330"):
        groups["여수신구분"] = "여수신구분"
    for r in spec["dates"]:
        roles.update(dict.fromkeys(_ROLE_LABELS[r], r))
    for term in ("일자", "월", "연도", "요일"):
        groups.setdefault(term, term)
    if table.endswith("310"):
        labels["구분코드"] = "flow_code"
    return spec, labels, {k.replace(" ", ""): v for k, v in groups.items()}, roles


@lru_cache(maxsize=1)
def _joined_date_clause():
    words = {term for roles in _ROLE_LABELS.values() for term in roles}
    return re.compile(r"(?<!\S)(?:" + _alternatives(words) + "|" + NLQ_PERIOD_CLAUSE
                      + r")(?=(?:" + "|".join(_DOMAIN) + ")" + _ACTION_END + ")", re.I)


def _separate_role(text):
    # Protect quoted/labeled values before separating date expressions from an action.
    pattern = _joined_date_clause()
    if not pattern.search(text):
        return text
    protected = [m.span() for p in (_QUOTE, _ownership_slots()) for m in p.finditer(text)]
    return pattern.sub(lambda m: m[0] if any(a <= m.start() < b for a, b in protected) else m[0] + " ", text)


_NOTE_KIND = _alternatives(NOTE_BUSINESS_CODES)
_PLEDGE_KIND = r"부동산|보증보험|지불보증|유가증권|채권|현금"
_BUSINESS_NOUN = re.compile(
    rf"(?<![가-힣\w])(?P<qual>미도래|만기)?\s*(?:(?P<note>{_NOTE_KIND})|"
    rf"(?P<kind>{_PLEDGE_KIND}|어음(?=\s*담보))(?:\s*(?P<pledge>담보))?|(?P<side>제공|수취)\s*담보|"
    r"(?P<base>어음|담보))(?:(?P<due_tail>\s+만기\s*(?:현황|조회))|(?P<status>\s*현황))?(?=조회|\s|$|[?!.])"
)


def _business_terms(text):
    if not _BUSINESS_NOUN.search(text) and not re.match(r"어음\s*번호",text):
        return text
    protected = [m.span() for p in (_QUOTE, _ownership_slots()) for m in p.finditer(text)]

    def expand(m):
        if any(a < m.end() and m.start() < b for a,b in protected):
            return m[0]
        qual,kind,side = m["qual"],m["kind"],m["side"]
        if kind and not (qual or m["pledge"]):
            return m[0]
        domain = m["base"] or ("어음" if m["note"] else "담보")
        if not (qual or kind or side or m["note"] or m["status"]):
            return m[0]
        # Keep explicit ordinary date-role lookup ("다음달 만기 어음 조회").
        basic_date = qual=="만기" and m["base"] and re.match(r"\s*조회",text[m.end():])
        if basic_date:
            return "만기 "+domain+" "
        action = domain+" 만기현황" if qual or m["due_tail"] else domain
        terms = (("기간 내 " if qual=="미도래" else "")+action)
        if m["note"]:
            terms+=" 입출금구분코드 "+NOTE_BUSINESS_CODES[re.sub(r"\s+","",m["note"])]
        if kind:
            terms+=" 담보종류명 "+kind
        if side:
            terms+=" 여수신구분 "+{"제공":"1","수취":"2"}[side]
        return terms+" "

    # Already canonical report names must not consume the next business noun.
    text = _BUSINESS_NOUN.sub(expand,text)
    if re.fullmatch(r"어음\s*번호\s+[^\s]+\s+(?:조회|검색)",text.strip()):
        text="어음 "+text
    return text.strip()


def match_payment(text):
    raw = _separate_role(_business_terms(str(text or "").strip()))
    if not _ANCHOR.search(raw) and not _REPORT_ANCHOR.search(raw) and not re.search(
        r"(?:담보종류|어음번호분류|어음구분)(?:명)?별\s+집계", raw
    ):
        return None
    scrub = _QUOTE.sub(" QUOTED_VALUE ", raw)
    # Compound condition labels are not business anchors. Mask labels and
    # literal text slots for ownership only; validation consumes the original.
    scrub = _ownership_slots().sub(" ", scrub)
    if (
        "\n" in raw
        or scrub.startswith(("/", "현재표", "현재 표"))
        or _GENERAL.search(scrub)
        or re.search(r"(?:뉴스|기사|소식|보도|인터넷\s*검색|웹\s*검색)", scrub)
        or re.search(r"(?:추천|조언|알려줄|괜찮|해야\s*할|가능한가|궁금|좋을까)", scrub)
        or re.search(r"(?i)(?<![A-Za-z0-9_])KPIS(?![A-Za-z0-9_])", raw)
    ):
        return None
    report = _REPORT_ANCHOR.search(scrub)
    if report:
        key = _report_id(report)
        return key if key in REPORT_TITLES else None
    found = []
    for m in _ANCHOR.finditer(scrub):
        before = scrub[: m.start()].rstrip(" :=")
        if re.search(r"(?:명|코드|번호|비고|발행처|키워드|주소|사용자ID)$", before):
            continue
        if before.endswith("현재표"):
            return None
        found.append(_DOMAIN[m[1]])
    if found:
        return found[0]
    # A unique, explicitly grouped business role may own a source request.
    m = re.fullmatch(r"(?:거래처(?:명)?별\s+)?(담보종류|어음번호분류)(?:명)?별\s+집계[?]?", scrub)
    return {"담보종류": "330", "어음번호분류": "320"}[m[1]] if m else None


@lru_cache(maxsize=1)
def _ownership_slots():
    terms = set()
    for table in TITLES:
        spec, labels, _, _ = contract(table)
        for label, key in labels.items():
            if spec["filters"][key][1] in ("name", "text", "code"):
                terms.add(label)
                terms.add(spec["filter_labels"][key])
                terms.update(_LABEL_ALIASES.get(key, ()))
    return re.compile(
        r"(?<![가-힣\w])(?:" + _alternatives(terms) + r")(?:\s*[:=]\s*|\s+)\S+"
    )


def revision(text):
    raw = str(text or "").strip()
    if raw.startswith(("현재표", "현재 표")) or _GENERAL.search(raw):
        return None
    raw = re.sub(r"^(?:(?:입출금|입금|출금|어음|담보)\s+)?같은\s*조건으로\s*", "", raw)
    if raw == "다시 조회":
        return ""
    m = re.fullmatch(r"(.+?)만\s*다시\s*조회", raw)
    if m:
        return m[1]
    m = re.fullmatch(r"(입금|출금)만\s*보여\s*줘", raw)
    if m:
        return m[1]
    m = re.fullmatch(
        r"(.+?)(?:으로|로)\s*(?:변경(?:해서)?(?:\s*다시\s*조회)?|다시\s*조회)", raw
    )
    if m:
        return re.sub(r"^거래처\s+", "거래처명 ", m[1])
    return None


def is_detail_edit(table, phrase):
    """Only an explicit edit to a registered role can inherit an active request."""
    if not phrase or phrase in ("입금", "출금") or match_nlq_period_prefix(phrase):
        return True
    _, fields, _, dates = contract(table)
    if table.startswith("due") and re.match(r"(?:전체|만기|기준일|미도래|경과|당일|수취|지급|제공)", phrase):
        return True
    if table in {"link320","link330"} and re.fullmatch(r"수취|제공|지급",phrase):
        return True
    return bool(
        re.match(
            r"(" + _alternatives(set(fields) | set(dates)) + r")(?=\s|[:=]|$)", phrase
        )
        or any(
            phrase.startswith(label + " ")
            for label in contract(table)[0]["filter_labels"].values()
        )
    )


def _money(raw):
    s = re.sub(r"\s+", "", raw).removesuffix("원")
    sign = -1 if s.startswith("-") else 1
    if sign < 0:
        s = s[1:]
    total, last = Decimal(0), 10**18
    while s:
        m = re.match(rf"({_NUMBER})(천만|억|만|천)?", s)
        if not m or len(m[1]) > 25:
            raise ValueError(_BAD)
        scale = {"억": 10**8, "천만": 10**7, "만": 10**4, "천": 1000, None: 1}[m[2]]
        if scale >= last:
            raise ValueError(_BAD)
        total += Decimal(m[1].replace(",", "")) * scale
        last, s = scale, s[m.end() :]
    if total != int(total) or total >= 10**18:
        raise ValueError(_BAD)
    return int(total) * sign


def parse_payment(text, table, *, today, previous=None):
    """Consume every token. Only normalized service input and a bounded operation leave here."""
    raw = _separate_role(_business_terms(text.strip().rstrip("?!"))).strip()
    base = dict(previous or {})
    detail = base.get("detail_source")
    if table in ("link320","link330"):
        part = re.search(r"(?<!\S)관련\s+(입출금|어음|담보)\s+상세$", raw)
        if part and not any(m.start() <= part.start() < m.end() for m in _QUOTE.finditer(raw)):
            detail = _DOMAIN[part[1]]
            raw = raw[:part.start()].rstrip()
    physical = "link"+detail if detail else table
    spec, labels, groups, roles = contract(physical)
    if detail and table=="link330":
        labels = {**labels,"담보번호":"note_no","담보번호순번":"note_seq"}
    terms = labels
    report = table in REPORT_TITLES
    due = table.startswith("due")
    as_of = None
    related = dict(base.get("related", {}))
    related_patch = {}
    needs_exact_key = False
    filters, patch, groups_used = dict(base.get("filters", {})), {}, []
    role = period = direction = rank = metric = None
    aggregate = False
    has_domain = False

    def set_filter(k, v):
        if k in patch and patch[k] != v:
            if k == "amount_from":
                v = max(v, patch[k])
            elif k == "amount_to":
                v = min(v, patch[k])
            else:
                raise ConditionHint(f'{spec["filter_labels"][k]} 조건이 서로 다릅니다. 하나로 지정해 주세요.')
        patch[k] = v

    def pop(pattern):
        nonlocal raw
        m = re.match(pattern, raw, re.I)
        if m:
            raw = raw[m.end() :].lstrip()
        return m

    while raw:
        if due and pop(r"전체(?:\s*만기기간)?" + _END):
            base["maturity_window"] = "all"
            base.pop("date_from",None)
            base.pop("date_to",None)
            for k in ("maturity_from","maturity_to","maturity_status","maturity_month"):
                if k not in patch:
                    filters.pop(k,None)
            continue
        if report:
            action = pop(_REPORT_ANCHOR.pattern)
            if action:
                if _report_id(action) != table:
                    raise ValueError(_BAD)
                has_domain = True
                if action[3]:
                    set_filter("link_status","연결")
                    needs_exact_key = True
                if action[4] and action[4]==action[5]:
                    raise ValueError(_BAD)
                if action[5]:
                    metric = "고유 관련 "+action[5]+" 건수"
                continue
            if re.match(r"등록\s+",raw) and period and not due:
                pop(r"등록\s+")
                role = "Add_Date"
                continue
            if not due:
                m = pop(r"""관련\s*(원본|거래처코드|담당자코드|거래처명|담당자명|시작일|종료일)\s+("[^"]+"|'[^']+'|[^\s]+)""" + _END)
                if m:
                    k={"원본":"table","거래처코드":"vendor","담당자코드":"staff","거래처명":"vendor_name",
                       "담당자명":"staff_name","시작일":"from","종료일":"to"}[m[1]]
                    value=m[2].strip("'\u0022")
                    value = _DOMAIN.get(value, value) if k=="table" else value
                    if k in related_patch and related_patch[k] != value:
                        raise ValueError(_BAD)
                    related_patch[k] = value
                    continue
            if due:
                if pop(r"(?:만기\s*)?기간\s*내(?:만)?" + _END):
                    set_filter("maturity_status", "기간 내")
                    continue
                m = pop(r"(?:만기\s*)?(미도래|당일|경과|만기일\s*미등록|미등록|날짜\s*확인\s*필요)(?:만)?" + _END)
                if m:
                    v=m[1].replace(" ","")
                    set_filter("maturity_status", ("만기일 미등록" if "미등록" in v else "날짜 확인 필요"
                               if v=="날짜확인필요" else "만기 "+v))
                    continue
                m = pop(r"기준일(?:을)?\s+")
                if m:
                    span=match_nlq_period_prefix(raw)
                    if not span:
                        raise ValueError(_BAD)
                    lo,hi=resolve_nlq_period_clause(span,today=today)
                    if lo!=hi or (as_of and as_of!=lo):
                        raise ValueError(_BAD)
                    as_of=lo
                    raw=raw[span.end():].lstrip()
                    continue
            if "side" in spec["filters"] and (m := pop(r"(수취|지급|제공)(?:만)?" + _END)):
                set_filter("side",m[1])
                continue
            if pop(r"담당자\s+미등록"+_END):
                set_filter("staff_registration","미등록")
                continue
        if physical.endswith("330"):
            if m := pop(r"(제공|수취)(?:만)?" + _END):
                set_filter("offer_kind", {"제공":"1", "수취":"2"}[m[1]])
                continue
            if m := pop(r"(" + _PLEDGE_KIND + r")(?:만)?" + _END):
                set_filter("collateral_kind_name", m[1])
                continue
        if "amount_from" in patch or "amount_to" in patch:
            bound = pop(r"(" + _MONEY + r")\s*(이상|이하|초과|미만)" + _END)
            if bound:
                n = _money(bound[1])
                set_filter(
                    "amount_from" if bound[2] in ("이상", "초과") else "amount_to",
                    n + int(bound[2] == "초과") - int(bound[2] == "미만"),
                )
                continue
        m = pop(r"(" + _alternatives(groups) + r")\s*별" + (r"(?:로)?" if report else "") + _END)
        if m:
            col = groups[re.sub(r"\s+", "", m[1])]
            if not col or col in groups_used:
                raise ValueError(_BAD)
            groups_used.append(col)
            aggregate = True
            continue
        m = pop(r"(입금금액|출금금액|건수|총액)" + _END)
        if m:
            if metric and metric != m[1]:
                raise ValueError(_BAD)
            metric = m[1]
            continue
        m = pop(r"(TOP|상위|하위|LOW)\s*(\d+)(?:건|개)?" + _END)
        if m:
            if rank not in (None, "순위") or not 1 <= int(m[2]) <= 500:
                raise ValueError(_BAD)
            rank = ("상위" if m[1].upper() in ("TOP", "상위") else "하위") + m[2]
            continue
        if pop("순위" + _END):
            rank = rank or "순위"
            continue
        if pop(r"(?:집계|합계)" + _END):
            aggregate = True
            continue
        if (
            re.match(r"금액\s+(?:TOP|상위|LOW|하위|합계|집계|순위)", raw, re.I)
            or raw == "금액"
            and aggregate
        ):
            pop("금액")
            metric = "금액"
            continue
        m = re.match(r"(" + _alternatives(roles) + r")(?:\s*(기준))?" + _END, raw)
        if m and (m[2] or match_nlq_period_prefix(raw[m.end():].lstrip())
                  or (period and not re.match(r"(?:" + _alternatives(terms) + r")(?=\s|[:=]|$)", raw))):
            raw = raw[m.end():].lstrip()
            resolved_role = roles[re.sub(r"\s+", "", m[1])]
            if role and role != resolved_role:
                raise ValueError(_BAD)
            role = resolved_role
            continue
        if due:
            raw = re.sub(r"^(\d{1,2})월\s*(\d{1,2})일(?=\s|$)",
                         lambda x: f"{today.year:04}-{int(x[1]):02}-{int(x[2]):02}", raw)
        m = match_nlq_period_prefix(raw)
        if m:
            raw = raw[m.end():].lstrip()
            try:
                if due and m["open"]:
                    lo,_ = resolve_nlq_period_clause(match_nlq_period_prefix(m["first"]),today=today)
                    set_filter("maturity_from",lo)
                    pop(r"만기(?:인)?"+_END)
                    continue
                p = resolve_nlq_period_clause(m, today=today, rolling_month_start=calendar_month_period(today)[0])
            except ValueError:
                raise ConditionHint("조회기간을 확인해 주세요. 예: 최근 한 달, 지난달, YYYY-MM-DD.") from None
            if due and pop(r"기준"+_END):
                if p[0]!=p[1] or (as_of and as_of!=p[0]):
                    raise ValueError(_BAD)
                as_of=p[0]
                continue
            if due and pop(r"이후(?:\s+만기(?:인)?)?"+_END):
                if p[0]!=p[1]:
                    raise ValueError(_BAD)
                set_filter("maturity_from",p[0])
                continue
            if due and pop(r"초과(?:\s+만기(?:인)?)?"+_END):
                from datetime import date, timedelta
                if p[0]!=p[1]:
                    raise ValueError(_BAD)
                set_filter("maturity_from",(date.fromisoformat(p[0])+timedelta(days=1)).strftime("%Y%m%d"))
                continue
            if period and p != period:
                raise ValueError(_BAD)
            period = p
            continue
        m = pop(r"(" + _alternatives(terms) + r")(?=\s|[:=]|$)\s*[:=]?\s*")
        if m:
            key = terms[re.sub(r"\s+", "", m[1])]
            kind = spec["filters"][key][1]
            if kind == "money":
                v = pop(r"(" + _MONEY + r")(?=\s|~|부터|까지|이상|이하|초과|미만|$)")
                if not v:
                    raise _field_hint(spec, key)
                n = _money(v[1])
                if pop(r"(?:~|부터)\s*"):
                    v = pop(r"(" + _MONEY + r")(?:까지)?" + _END)
                    if not v or key != "amount":
                        raise ValueError(_BAD)
                    set_filter("amount_from", n)
                    set_filter("amount_to", _money(v[1]))
                else:
                    op = pop(r"(이상|이하|초과|미만)" + _END)
                    if op:
                        if key != "amount":
                            raise ValueError(_BAD)
                        key = (
                            "amount_from" if op[1] in ("이상", "초과") else "amount_to"
                        )
                        n += int(op[1] == "초과") - int(op[1] == "미만")
                    set_filter(key, n)
                continue
            pattern = {
                "integer": r"(-?\d+(?:\s*~\s*-?\d+)?)",
                "date": r"(" + _DAY + r")",
            }.get(kind, r"""('[^']+'|"[^"]+"|[^\s'":=]+)""")
            v = pop(pattern + (r"(?:에)?" if report and key=="note_seq" else "") + _END)
            if not v:
                raise _field_hint(spec, key)
            value = v[1]
            if value[0] in "'\"":
                value = value[1:-1]
                if not value.strip():
                    raise ValueError(_BAD)
            elif value in terms or value in (
                "조회",
                "집계",
                "검색",
                "변경",
                "및",
                "그리고",
                "또는",
            ):
                raise _field_hint(spec, key)
            if kind == "integer" and "~" in value:
                value = tuple(map(int, value.split("~")))
            set_filter(key, value)
            continue
        m = pop(r"(입출금|입금|출금|담보|어음)(?:만)?" + _ACTION_END)
        if m:
            if _DOMAIN[m[1]] != table[-3:]:
                raise ValueError(_BAD)
            d = {"입금": "receipt", "출금": "payment"}.get(m[1])
            if d and direction and direction != d:
                raise ValueError(_BAD)
            direction = d or direction
            has_domain = True
            continue
        if pop(r"거래처(?=\s+입출금" + _ACTION_END + r")"):
            continue
        if pop(r"(?:조회|검색|내역|상세|목록|보여줘|다시|그리고|및)" + _END):
            continue
        raise ConditionHint("미등록 조건 또는 남은 표현이 있습니다. 조건명 뒤에 값을 입력해 주세요. 예: 거래처명 '검색할 이름', 금액 1만원 이상.")

    if not has_domain and not previous and not groups_used:
        raise ValueError(_BAD)
    if rank and metric == "건수" and not groups_used:
        raise ValueError("건수 순위의 집계 기준을 지정해 주세요.")
    if rank and not metric:
        raise ValueError("금액 또는 건수 중 순위 기준을 지정해 주세요.")
    for pair in (("vendor_cd", "vendor_name"), ("vendor_staff_cd", "vendor_staff_name"),
                 ("sales_user_cd", "sales_user_name")):
        if patch.keys() & set(pair):
            for key in pair:
                filters.pop(key, None)
    if patch.keys() & {"amount", "amount_from", "amount_to"}:
        filters.pop("amount", None)
        if "amount" in patch:
            filters.pop("amount_from", None)
            filters.pop("amount_to", None)
    filters.update(patch)
    if needs_exact_key and (not filters.get("note_no") or filters.get("note_seq") is None or
                            isinstance(filters.get("note_seq"), (tuple, list))):
        raise ConditionHint("연결 상세는 어음번호와 순번을 함께 지정해 주세요.")
    if related_patch.get("table", related.get("table")) != related.get("table"):
        related.clear()
    related.update(related_patch)
    if "amount" in filters and not filters.get("amount_from", -(10**18)) <= filters[
        "amount"
    ] <= filters.get("amount_to", 10**18):
        raise ValueError(_BAD)
    args = {
        **base,
        "filters": filters,
        "direction": direction or base.get("direction", "all"),
        "_display_context": "chat",
    }
    if role:
        args["date_role"] = role
    if due and (period or {"maturity_from","maturity_to"} & patch.keys()):
        args.pop("date_from",None)
        args.pop("date_to",None)
        for bound in ("maturity_from","maturity_to"):
            if bound not in patch:
                filters.pop(bound,None)
    if period:
        args.pop("maturity_window",None)
        args["date_from"], args["date_to"] = period
    try:
        if report:
            from app.services.transaction_reports import normalize_report
            if detail:
                args["detail_source"] = detail
            if related:
                args["related"]=related
            if as_of:
                args["as_of"]=as_of
            _, args = normalize_report(table,args,today=today)
        else:
            args = normalize_detail_params(spec, args, today=today)
    except ValueError:
        if len(patch) == 1 and not direction:
            raise _field_hint(spec, next(iter(patch))) from None
        fields = "·".join(spec["filter_labels"][k] for k in patch)
        raise ConditionHint((fields or "조회기간") + " 조건의 형식, 범위와 조건 간 일치 여부를 확인해 주세요.") from None
    if metric in ("입금금액", "출금금액") and (
        not physical.endswith("310")
        or args["direction"] == {"출금금액": "receipt", "입금금액": "payment"}[metric]
    ):
        raise ValueError(_BAD)
    if (
        physical.endswith("310")
        and rank
        and groups_used
        and metric not in ("입금금액", "출금금액", "건수")
        and args["direction"] == "all"
    ):
        raise ValueError("입금금액 또는 출금금액 중 한 가지 순위 기준을 지정해 주세요.")
    operation = " ".join(
        filter(
            None,
            [
                *(c + "별" for c in groups_used),
                metric,
                "집계" if aggregate else "",
                rank,
            ],
        )
    )
    default_period = "future_calendar_month" if due else "calendar_month"
    automatic = (args.get("maturity_window")=="default" if due else
                 bool(args.get("date_from") and args.get("date_to"))) and not period and not previous
    return {
        "action": ACTION_TITLES[table],
        "params": args,
        "operation": operation,
        "period_policy": {
            "action_class": "list_detail",
            "default_policy": default_period,
            "explicit_period_present": bool(period or {"maturity_from","maturity_to"} & patch.keys()),
            "auto_applied": automatic,
            "policy_reason": "explicit"
            if period
            else "retained"
            if previous
            else default_period if automatic else "filter_scope",
        },
    }
