"""Balance query grammar. Source conditions and operations on a verified result are separate."""
import re

from app.services import vendor_balance as balance
from app.services.datetime_tool import month_range
from app.services.erp_table_query_service import split_filter_values
from app.services.io_nlq import iter_nlq_period_clauses, resolve_nlq_period_clause
from app.services.payment_nlq import _money


TITLES = {"sales_balance": "매출처 잔고내역서", "purchase_balance": "매입처 잔고내역서"}
_SIDE = {"매출": "sales_balance", "매입": "purchase_balance"}
_SKIP = r"재고(?!적용처)|원장|현재\s*표|분석|비교해|설명|뉴스|인터넷|예측|방법|회전일|무엇|무슨\s*뜻|주의할|비중|구성비"
_METRIC = r"(?:기말\s*)?(?:장부|실|에누리)?\s*잔고"


def match_balance(text):
    if re.search(_SKIP, text) or text.startswith("/") or "잔고" not in text:
        return None
    sides = set(re.findall(r"매출|매입", text))
    if len(sides) == 1:
        return _SIDE[next(iter(sides))]
    return "balance_unspecified" if re.search(r"잔고내역서|거래처.*잔고|[가-힣]+(?:병원|제약)\s*잔고", text) else None


def analysis_request(text):
    return (not re.search(r"뉴스|인터넷|회전일|연체일수|예측|재고|원장", text)
            and bool(re.search(r"잔고|입출금|입금금액|거래처|매출금액", text))
            and bool(re.search(r"분석|주의할|비교해|비중|구성|많이\s*증가|비해\s*입금금액이\s*적", text)))


def _field(label):
    period = "이월" if label.startswith("이월") else "기말"
    return period + next((s for s in ("에누리", "실") if s in label), "장부") + "잔고"


def normalize_result_request(text):
    """Normalize terminal commands only inside a verified balance-table context."""
    raw = re.sub(r"^현재\s*표\s*", "", text.strip()).rstrip("?.")
    return re.sub(r"(?:다시\s*)?(?:보여\s*줘|알려\s*줘|조회(?:해\s*줘)?|집계해\s*줘)$", "", raw).strip()


def _validate_action_syntax(text, action):
    from app.services.io_nlq import _action_consumed_aliases, _single_edit_distance_at_most_one

    # Explicit names are values, even when they resemble a registered action.
    syntax = re.sub(r"거래처명(?:에)?\s+\S+", " ", text)
    aliases = {re.sub(r"\s+", "", a) for a in _action_consumed_aliases(action)}
    aliases |= {re.sub(r"^매[출입]처", "", a) for a in aliases}
    for token in syntax.split():
        if re.fullmatch(r"(?:매[출입](?:처)?)?(?:기말)?(?:장부|실|에누리)?잔고(?:내역서|현황|내역)", token):
            continue
        if "잔고" in token and token not in aliases and any(
            _single_edit_distance_at_most_one(token, a) for a in aliases if len(a) >= 5
        ):
            raise ValueError(f"업무명을 확인해 주세요. '{action}'로 요청해 주세요. ERP 조회는 실행하지 않았습니다.")


def parse_display(raw, previous=None):
    view = dict(previous or {})
    raw = re.sub(r"(거래처종류|거래처그룹|거래처구분|담당자|거래처)(?:명)?(?:별)?(?:로)?(?=\s*(?:집계|합계))",
                 lambda m: m[1] + "별", raw)
    raw = re.sub(r"이월잔고\s*대비\s*잔고\s*증가액", "기간장부변동", raw)
    dimension_requested = False
    for dimension in balance.DIMENSIONS[:-1]:
        if dimension in raw:
            view["dimension"] = dimension
            raw = raw.replace(dimension, " ")
            dimension_requested = True
    raw, n = re.subn(r"전체\s*(?:잔고\s*)?(?:합계|집계)(?:표)?", " ", raw)
    if n:
        view["dimension"] = "전체"
    detail = r"(?:상세(?:히)?|자세히)(?:로)?"
    for mode, pattern in zip(balance.VIEW_MODES, (r"기본\s*잔고(?:로)?",
                            rf"(?:발생|매출(?:금액|내역)?|매입(?:금액|내역)?)\s*{detail}",
                            rf"(?:입출금|입금|출금)\s*(?:내역(?:\s*{detail})?|{detail})",
                            rf"(?:전체\s*{detail}|모든\s*(?:컬럼|열))")):
        raw, n = re.subn(pattern, " ", raw)
        if n:
            view["view_mode"] = mode
    if dimension_requested:
        raw = re.sub(rf"{detail}\s*$", " ", raw)
    where = []
    if re.search(r"이월잔고는?\s*있는데\s*기간\s*(매출|매입)이?\s*없는", raw):
        raw = re.sub(r"이월잔고는?\s*있는데\s*기간\s*(매출|매입)이?\s*없는", " ", raw)
        where.extend([("이월장부잔고", "비영", 0), ("합계금액", "인", 0)])
    raw = re.sub(r"(양수|음수)\s*잔고", r"잔고가 \1", raw)
    metric = "기말장부잔고"
    def comparison(m):
        nonlocal metric
        if m[1]:
            metric = _field(m[1])
        where.append((metric, m[3], _money(m[2])))
        return " "
    raw = re.sub(rf"(?:({_METRIC})(?:가|는)?\s*)?(-?[\d,.]+(?:\s*(?:천만|억|만|천)[\d,.]*)*\s*원?)\s*(이상|미만|이하|초과|인)(?:인)?", comparison, raw)
    def predicate(m):
        op = {"있는": "비영", "없는": "인", "마이너스": "미만", "음수": "미만", "양수": "초과"}[m[2]]
        where.append((_field(m[1]), op, 0))
        return " "
    raw = re.sub(rf"({_METRIC})(?:가|는)?\s*(있는|없는|마이너스|음수|양수)(?:인)?", predicate, raw)
    if re.search(r"장부잔고와\s*실잔고가?\s*다른", raw):
        where.append(("기말에누리잔고", "비영", 0))
        raw = re.sub(r"장부잔고와\s*실잔고가?\s*다른", " ", raw)
    if where:
        view["where"] = where
    order = re.search(rf"({_METRIC}|기간\s*(?:매출|매입)금액|입금금액|출금금액|기간장부변동)(?:가|이)?\s*(?:많은|큰|상위)(?:\s*순서)?(?:\s*(?:(?:매출처|매입처|거래처)\s*)?(?:상위\s*)?(\d+)개?)?", raw)
    if order:
        name = order[1].replace(" ", "")
        view["sort"] = (_field(name) if "잔고" in name else {
            "기간매출금액": "매출금액", "기간매입금액": "매입금액",
            "입금금액": "입금합계", "출금금액": "출금합계",
        }.get(name, name))
        view["limit"] = int(order[2]) if order[2] else None
        raw = raw[:order.start()] + " " + raw[order.end():]
    return raw.strip(), view


def display_request(text):
    if not text.strip().startswith(("현재표", "현재 표")) and re.search(r"(?:매출|매입)처|잔고내역서", text):
        return None
    raw = normalize_result_request(text)
    # Rank only verified result rows; a follow-up must not start an ERP query.
    rank = re.fullmatch(
        r"((?:이월|기말)?\s*(?:장부|실|에누리)?\s*잔고|기간\s*(?:장부|실)변동)"
        r"(?:을|를)?\s*(?:(top|상위|하위)\s*(\d+)\s*(?:건|개|행)?(?:만)?|(오름차순|내림차순)(?:으로)?(?:\s*정렬)?)",
        raw, re.I,
    )
    if rank:
        from app.ui.current_table_followups.generic import parse_current_table_rank_request

        field = re.sub(r"\s+", "", rank[1])
        if field.endswith("잔고"):
            field = _field(field)
        if field not in balance.BALANCE_COLUMNS:
            return None
        ascending, limit = rank[4] == "오름차순", None
        if rank[2]:
            direction, limit = parse_current_table_rank_request(f"{rank[2]} {rank[3]}")
            if not direction or str(limit) != rank[3]:
                return None
            ascending = direction == "asc"
        return dict(sort=field, limit=limit, ascending=ascending)
    try:
        residual, view = parse_display(raw)
    except ValueError:
        return None
    return view if view and not re.sub(r"거래처|합계|집계|다시|으로|로|만|\s+", "", residual) else None


def snapshot_request(text, frame, params, *, dimension="거래처별", staff_catalog=None):
    view = display_request(text)
    if view:
        return {"dimension": dimension, **view}
    from datetime import datetime
    phrase = normalize_result_request(text)
    # The effective frame already embodies the previous filters. Only compile new predicates.
    plan = parse_balance(phrase, "sales_balance", today=datetime.strptime(params["date_to"], "%Y%m%d").date(),
                         previous={**params, "filters": {}})
    if any(plan["params"].get(key) != params.get(key) for key in ("date_from", "date_to")):
        raise ValueError("현재표에서는 조회기간을 변경할 수 없습니다.")
    conditions = []
    columns = {"vendor_kind": "거래처종류명", "vendor_group": "거래처그룹명", "staff": "담당자명"}
    for key, names in plan["lookups"].items():
        if key == "entity":
            matches = [c for c in ("거래처종류명", "거래처그룹명", "거래처명", "담당자명")
                       if c in frame and set(names).issubset(set(frame[c].dropna()))]
            if not matches and len(names) > 1 and "담당자명" in frame and any(
                part in str(name) for part in names for name in frame["담당자명"].dropna()
            ):
                matches = ["담당자명"]
            if len(matches) != 1:
                raise ValueError("현재표의 거래처종류·그룹·거래처명을 명확하게 지정해 주세요.")
            column = matches[0]
        else:
            column = columns.get(key)
        if column not in frame:
            raise ValueError("현재표에서 지원하지 않는 조회조건입니다.")
        if column == "담당자명":
            catalog = dict(staff_catalog or {})
            available = set(frame[column].dropna())
            known = {str(name) for name in set(catalog.values()) | available if name}
            matches = [name for name in known if any(part in str(name) for part in names)]
            unmatched = [part for part in names if not any(part in name for name in known)]
            if unmatched:
                from difflib import get_close_matches
                nearby = list(dict.fromkeys(n for part in unmatched for n in get_close_matches(part, sorted(known), n=3, cutoff=0.5)))
                raise ValueError("현재 원본의 담당자명과 일치하지 않습니다. 자동 선택하지 않았습니다."
                                 + (" 확인할 명칭: " + ", ".join(nearby) if nearby else ""))
            if not available.intersection(matches):
                raise ValueError("해당 담당자는 최초 조회 원본에 있지만 현재 유효 거래처 범위에는 없습니다.")
            conditions.append((column, matches))
        else:
            conditions.append((column, _matching_names(frame[column].dropna(), names)))
    for key, value in plan["params"]["filters"].items():
        column = {"staff_codes": "담당자코드", "vendor_cd": "거래처코드", "vendor_codes": "거래처코드",
                  "vendor_name": "거래처명", "vendor_names": "거래처명",
                  "vendor_kind": "거래처종류코드", "vendor_group": "거래처그룹코드"}.get(key)
        if column not in frame:
            raise ValueError("현재표에 해당 조건의 원본 열이 없습니다.")
        values = [value] if isinstance(value, str) else value
        if column == "거래처명":
            values = _matching_names(frame[column].dropna(), values)
        conditions.append((column, values))
    if not conditions:
        raise ValueError("현재표의 집계 또는 필터 조건을 확인해 주세요.")
    return dict({"dimension": dimension}, **plan["display"], source_filters=conditions)


def _matching_names(catalog, terms):
    known = set(catalog) - {"", "명칭 미확인", None}
    return sorted(name for name in known if any(term and term.casefold() in name.casefold() for term in terms))


_CODE_LIST = r"[A-Za-z0-9]+(?:(?:\s*[,+]\s*|\s+)[A-Za-z0-9]+)*"
_NAME_LIST = r"[^\s,]+?(?:(?:\s*,\s*|\s+\+\s+)[^\s,]+?)*"


def parse_balance(text, table, *, today, previous=None):
    side = table.split("_")[0]
    label = "매출" if side == "sales" else "매입"
    raw = text.strip().rstrip("?! .")
    raw = re.sub(r"^다시\s+", "", raw)
    raw = re.sub(r"까지\s*로", "까지", raw)
    raw = re.sub(r"\s+까지", "까지", raw)
    raw = re.sub(r"(\d{1,2})월\s*(\d{1,2})일부터\s*(\d{1,2})일",
                 r"\1월 \2일부터 \1월 \3일", raw)
    base = dict(previous or {})
    filters = dict(base.get("filters") or {})
    raw = re.sub(r"(?:다시\s*)?(?:조회|검색)?(?:해\s*줘|해\s*주세요|보여\s*줘|알려\s*줘|바꿔\s*줘)|얼마나\s*돼|(?<!\S)조회$", " ", raw)
    raw = re.sub(r"(?<!\w)매[입출]\s*(?:거래)?처\s*(코드|명)(?=\s|[:=]|$)", r"거래처\1", raw)
    raw = re.sub(rf"(?<!\w){label}\s*거래처(?=\s|잔고|$)", label + "처", raw)
    literals = {}

    def protect_name(match):
        token = f"\x00{match.start()}\x00"
        literals[token] = match[1].strip()
        return "거래처명 " + token

    raw = re.sub(r'거래처명\s*[:=]?\s*"([^"]+)"', protect_name, raw)
    # Consume command tails next to the action, not inside an entity value.
    raw = re.sub(r"(잔고(?:\s*내역서|\s*내역|\s*현황)?)(?:\s*(?:조회|현황|보고서))+(?=\s|$)", r"\1 ", raw)
    _validate_action_syntax(raw, TITLES[table])
    raw, view = parse_display(raw, base.pop("display", None))
    # Consume monetary predicates first: a five-digit threshold is not a vendor.
    raw = re.sub(r"(?<!\w)(?:매[입출]처|거래처)\s+(?=[A-Za-z0-9]*\d[A-Za-z0-9]*(?:\s|[,+]|$))"
                 r"(?=[A-Za-z0-9]{5}(?:\s|[,+]|$))", "거래처코드 ", raw)
    for key, value in balance.CLASS_LABELS.items():
        if value in ("매출", "매입", "기타"):
            continue
        if value in raw:
            raw = raw.replace(value + "처" if value + "처" in raw else value, " ")
            filters["vendor_scope"] = key
    raw = re.sub(label + r"(?:처)?\s*(?=(?:기말|장부|실|에누리)?잔고)|" + label + r"처", " ", raw)
    raw = re.sub(r"(?:기말)?(?:장부|실|에누리)?잔고(?:\s*(?:내역서|현황|내역))?(?:가)?", " ", raw)
    raw = re.sub(r"전월", "지난달", raw)
    raw = re.sub(r"(달|월|일)(?:로|으로)(?=\s|$)", r"\1", raw)
    raw = re.sub(r"올해", str(today.year) + "년", raw)
    raw = re.sub(r"(?:(\d{4})년\s*)?(\d{1,2})월\s*(\d{1,2})일", lambda m:
                 f"{m[1] or today.year}년 {m[2]}월 {m[3]}일", raw)
    raw = re.sub(r"(\d월|\d일)(부터|까지)", r"\1\2 ", raw)
    raw = re.sub(r"(\d월)\s*말\s*기준", r"\1 기준", raw)
    asof = bool(re.search(r"(?:일|월)\s*(?:현재|기준)", raw))
    raw = re.sub(r"(?<=[일월])\s*(?:현재|기준)", " ", raw)
    rolling = re.search(r"최근\s*(\d{1,2})개월", raw)
    if rolling:
        if int(rolling[1]) < 1:
            raise ValueError("기간을 확인해 주세요.")
        base.update(date_from=month_range(today, offset_months=1-int(rolling[1])).start.strftime("%Y%m%d"),
                    date_to=today.strftime("%Y%m%d"))
        raw = raw[:rolling.start()] + " " + raw[rolling.end():]
    spans = list(iter_nlq_period_clauses(raw.strip()))
    raw = raw.strip()
    if len(spans) > 1 or (rolling and spans):
        raise ValueError("기간을 하나만 지정해 주세요.")
    if spans:
        span = spans[0]
        lo, hi = resolve_nlq_period_clause(span, today=today)
        hi = min(hi, today.strftime("%Y%m%d"))
        if lo > hi:
            raise ValueError("미래 잔고는 조회하지 않습니다.")
        base.update(date_from=hi if asof else lo, date_to=hi)
        raw = raw[:span.start()] + " " + raw[span.end():]
    raw = re.sub(r"((?:[가-힣]+(?:과|와)\s+)+[가-힣]+)의\s*거래처", r"\1 담당", raw)
    raw = re.sub(r"(?:^|\s)(?:로|으로|만|합계|집계|거래처)(?=\s|$)", " ", raw).strip()
    lookups = {}
    explicit_codes = set()
    for label_text, field in (("거래처그룹", "vendor_group"), ("거래처종류", "vendor_kind")):
        match = re.search(rf"{label_text}\s*코드\s*[:=]?\s*({_CODE_LIST})(?=\s|$)", raw)
        if match:
            filters[field] = split_filter_values(match[1], codes=True)
            explicit_codes.add(field)
            raw = (raw[:match.start()] + " " + raw[match.end():]).strip()
    for key, pattern in (
        ("clear_staff", r"(?:모든\s*담당자|담당자\s*조건(?:은)?\s*없애줘)"),
        ("clear_kind", r"(?:전체\s*거래처종류|거래처종류도?\s*전체)(?:로)?"),
        ("clear_vendor_name", r"거래처명\s*조건(?:은)?\s*없애줘"),
        ("append_staff", r"(\S+)도\s*포함(?:해줘)?"),
        ("unassigned", r"담당자(?:가)?\s*(?:등록되지\s*않은|미등록)"),
        ("staff_codes", rf"담당자(?:\s*코드\s*|\s+(?=\d))({_CODE_LIST})(?=\s|$)"),
        ("staff", r"([가-힣]+(?:과|와)\s+[가-힣]+)(?:의\s*거래처|\s*담당)"),
        ("staff", r"(?:현재\s*)?담당자(?:는|명)?\s+([가-힣A-Za-z]+?(?:(?:\s*,\s*|\s+\+\s+)[가-힣A-Za-z]+)*)(?:으로|로)?(?=\s|$)"),
        ("staff", r"([가-힣A-Za-z]+)\s+담당(?=\s|$)"),
        ("vendor_cd", rf"거래처\s*코드\s*[:=]?\s*({_CODE_LIST})(?=\s|$)"),
        ("vendor_name", r"거래처명에\s+(\S+?)(?:이|가)?\s*들어가는"),
        ("vendor_name", rf"거래처명(?:\s*[:=]\s*|\s+)({_NAME_LIST})(?=\s|$)"),
        ("vendor_group", rf"거래처그룹명?(?:이|은)?\s+((?:\S+?(?:과|와)\s+)*{_NAME_LIST})(?:인)?(?=\s|$)"),
        ("vendor_kind", rf"거래처종류명?(?:가|는)?\s+((?:\S+?(?:과|와)\s+)*{_NAME_LIST})(?:인)?(?=\s|$)"),
    ):
        m = re.search(pattern, raw)
        if not m:
            continue
        raw = (raw[:m.start()] + " " + raw[m.end():]).strip()
        if key in ("clear_staff", "staff", "staff_codes", "unassigned"):
            if key == "unassigned" and "staff_codes" in explicit_codes:
                raise ValueError("담당자 미등록과 코드를 동시에 지정할 수 없습니다.")
            for old in ("staff_name", "staff_codes", "unassigned"):
                if key == "staff" and old in explicit_codes:
                    continue
                filters.pop(old, None)
            if key == "staff_codes":
                explicit_codes.add(key)
        if key == "clear_kind":
            filters.pop("vendor_kind", None)
        elif key == "clear_vendor_name":
            filters.pop("vendor_name", None)
            filters.pop("vendor_names", None)
        elif key in ("staff", "append_staff", "vendor_group", "vendor_kind"):
            if key in ("vendor_group", "vendor_kind") and key not in explicit_codes:
                filters.pop(key, None)
            lookups.setdefault(key, []).extend(v for term in re.split(r"(?:과|와)\s+", m[1].removesuffix("만"))
                                              for v in split_filter_values(term))
        elif key == "unassigned":
            filters[key] = True
        elif not key.startswith("clear_"):
            if key in ("vendor_name", "vendor_cd", "staff_codes"):
                plural = {"vendor_name": "vendor_names", "vendor_cd": "vendor_codes", "staff_codes": "staff_codes"}[key]
                for old in (key, plural):
                    filters.pop(old, None)
                parts = split_filter_values(m[1], codes=key != "vendor_name", literals=literals)
                if key == "vendor_cd" and any(not re.fullmatch(r"[A-Za-z0-9]{5}", part) for part in parts):
                    raise ValueError("거래처코드는 선행 0을 포함한 5자리로 지정해 주세요.")
                filters[key if len(parts) == 1 else plural] = parts[0] if len(parts) == 1 else parts
    raw = raw.strip()
    if raw and raw not in ("로", "으로", "만"):
        names = [v for term in re.split(r"(?:과|와)\s+", raw.removesuffix("만").strip())
                 for v in split_filter_values(term)]
        if re.search(r"거래처(?:그룹|종류)?\s*코드|담당자\s*코드", raw) or any(n.isdigit() for n in names):
            raise ValueError("거래처·담당자 코드를 확인해 주세요.")
        if any(not re.fullmatch(r"[가-힣A-Za-z0-9·()]+", n) for n in names) or re.search(r"기간|개월|조건|이상|이하|제외|부터|잔액|전체|합계|미만|초과", raw):
            raise ValueError("해석하지 못한 잔고 조회조건이 있습니다.")
        if "vendor_name" in filters or "vendor_names" in filters:
            if not previous:
                raise ValueError("거래처명을 하나의 명칭 조건으로 지정해 주세요.")
        lookups["entity"] = names
    base.setdefault("date_from", today.replace(day=1).strftime("%Y%m%d"))
    base.setdefault("date_to", today.strftime("%Y%m%d"))
    base.update(filters=filters, period_mode="day", balance_basis="장부")
    return dict(action=TITLES[table], table=table, params=base, display=view, lookups=lookups,
                operation=None, period_policy="month_to_date", scope_bound=True)


def resolve_entities(plan, side, scope):
    from app.services.vendor_balance import balance_code_options
    filters = plan["params"]["filters"]
    for key, names in plan.get("lookups", {}).items():
        options = (balance.current_vendor_staff_options(side, expected_scope=scope) if key in ("staff","append_staff") else
                   balance_code_options("0019" if key == "vendor_group" else "0009", scope))
        if key in ("staff", "append_staff", "vendor_group", "vendor_kind"):
            # A report can include all matching codes, even for homonyms.
            known = set(options.values())
            selected = set()
            for part in names:
                found = _matching_names(known, [part])
                if not found:
                    if key in ("vendor_group", "vendor_kind"):
                        raise ValueError("거래처그룹·종류 명칭을 확인해 주세요.")
                    raise ValueError("담당자명과 일치하는 후보가 없습니다. 담당자코드를 확인해 주세요.")
                selected.update(found)
            names = sorted(selected)
        matches = [code for code, name in options.items() if name in names]
        if key == "entity" and not matches:
            for old in ("vendor_name", "vendor_names"):
                filters.pop(old, None)
            if len(names) == 1:
                filters["vendor_name"] = names[0]
            else:
                filters["vendor_names"] = names
        elif key == "entity" and any(list(options.values()).count(n) != 1 for n in names):
            raise ValueError("명칭이 없거나 중복됩니다. 코드를 지정해 주세요.")
        elif key == "append_staff":
            filters.pop("unassigned", None)
            existing = filters.get("staff_codes", ())
            filters["staff_codes"] = list(dict.fromkeys([*([existing] if isinstance(existing, str) else existing), *matches]))
        else:
            field = {"staff": "staff_codes", "entity": "vendor_kind"}.get(key, key)
            existing = filters.get(field)
            if existing:
                allowed = {existing} if isinstance(existing, str) else set(existing)
                matches = [code for code in matches if code in allowed]
                if not matches:
                    raise ValueError("명칭과 코드에 동시에 일치하는 후보가 없습니다.")
            filters[field] = matches


def project(side, frame, params, view, scope, room):
    """Re-project the complete effective vendor export, not the 300 visible rows."""
    if not frame.empty and "거래처코드" not in frame:
        raise ValueError("거래처별 전체 원본이 필요합니다.")
    raw = frame.rename(columns={"매출금액": "합계금액", "매입금액": "합계금액",
                                "입금합계": "입출금합계", "출금합계": "입출금합계"}).copy()
    if "거래처구분코드" in raw:
        raw["거래처구분"] = raw.pop("거래처구분코드")
    for column, values in view.get("source_filters", ()):
        raw = raw.loc[raw[column].isin(values)]
    for field, op, bound in view.get("where", ()):
        if raw.empty:
            break
        series = raw[field].dropna()
        mask = {"비영": series.ne, "인": series.eq, "이상": series.ge, "이하": series.le,
                "초과": series.gt, "미만": series.lt}[op](bound)
        raw = raw.loc[series.index[mask]]
    result = balance.build_view_result(side, raw, params, dimension=view.get("dimension", "거래처별"),
        view_mode=view.get("view_mode", "기본 잔고"), expected_scope=scope, room_id=room, effective_source=True)
    if view.get("sort") and not result["df"].empty:
        col = view["sort"]
        if col not in result["df"]:
            raise ValueError("정렬할 금액을 확인해 주세요.")
        full = result["df"].dropna(subset=[col]).sort_values(
            col, ascending=view.get("ascending", False), kind="stable")
        if view.get("limit") is not None:
            full = full.head(view["limit"])
        dim = view.get("dimension", "거래처별")
        key = {"거래처별": "거래처코드", "담당자별": "담당자코드", "거래처구분별": "거래처구분",
               "거래처그룹별": "거래처그룹코드", "거래처종류별": "거래처종류코드"}.get(dim)
        if key:
            selected_keys = full["거래처코드" if dim == "거래처별" else "집계값"]
            raw = raw.loc[raw[key].fillna("").replace("", "미등록").isin(selected_keys)]
        elif full.empty:
            raw = raw.iloc[:0]
        result = balance.build_view_result(side, raw, params, dimension=dim, view_mode=view.get("view_mode", "기본 잔고"),
                                           expected_scope=scope, room_id=room, effective_source=True)
        ranked = full.loc[:, result["df_display"].columns].head(300)
        result.update(df=full, df_display=ranked, records=ranked.to_dict("records"))
        result["meta"].update(row_count_total=len(full), row_count=len(full), export_row_count=len(full),
                              row_count_display=len(ranked), displayed_rows=len(ranked))
    ops = {"비영": "!=", "인": "=", "이상": ">=", "초과": ">", "이하": "<=", "미만": "<"}
    conditions = [f"{field} {ops[op]} {bound:,}원" for field, op, bound in view.get("where", ())]
    conditions.extend(f"{column}: {', '.join(values)}" for column, values in view.get("source_filters", ()))
    if view.get("sort"):
        direction, rank = ("오름차순", "하위") if view.get("ascending") else ("내림차순", "상위")
        conditions.append(f"{view['sort']} {direction}" + (f" {rank} {view['limit']}개" if view.get("limit") else ""))
    if conditions:
        summary = result["meta"]["query_summary"] + " · " + ", ".join(conditions)
        result["meta"].update(query_summary=summary, summary_md=summary)
    result["_balance_effective_source"] = raw
    return result


def condition_edit(text):
    """Only a complete condition-only grammar can own an implicit source revision."""
    if re.search(r"현재\s*표|원장|분석|어음|담보|재고(?!적용처)", text) or match_balance(text):
        return False
    if not re.search(r"해줘|보여줘|바꿔줘|없애줘|다시\s*조회", text):
        return False
    from app.services.datetime_tool import operating_now
    try:
        parsed = parse_balance(text, "sales_balance", today=operating_now().date())
    except ValueError:
        return False
    return bool(parsed["lookups"] or parsed["params"]["filters"]
                or re.search(r"\d\s*월|지난달|이번\s*달|담당자|거래처명|거래처종류|거래처그룹", text))


def effective_detail(result, source, side, scope, room):
    """A derived card owns a vendor-grain snapshot of its effective membership."""
    from uuid import uuid4
    raw = result.pop("_balance_effective_source")
    detail = balance.build_view_result(side, raw, source["params"], expected_scope=scope,
                                      room_id=room, effective_source=True)
    detail["meta"].update(table_key="sims_" + uuid4().hex,
                          balance_initial_source_key=source["meta"].get("balance_initial_source_key")
                          or source["meta"]["table_key"])
    detail["meta"]["balance_dimension"] = result["meta"].get("balance_dimension", "거래처별")
    detail["meta"]["balance_staff_catalog"] = source["meta"].get("balance_staff_catalog") or detail["meta"]["balance_staff_catalog"]
    return detail


def narrow_snapshot(frame, old, new):
    """Return a safe subset, or None when a source revision must read ERP again."""
    if not isinstance(frame, balance.pd.DataFrame) or "거래처코드" not in frame:
        return None
    if any(old.get(k) != new.get(k) for k in ("date_from", "date_to", "balance_basis")):
        return None
    before, after = old.get("filters", {}), new.get("filters", {})
    columns = {"vendor_kind": "거래처종류코드", "vendor_group": "거래처그룹코드",
               "staff_codes": "담당자코드", "vendor_cd": "거래처코드", "vendor_codes": "거래처코드"}
    def values(v):
        return {v} if isinstance(v, str) else set(v)
    for key, value in before.items():
        if key not in after or (key in columns and not values(after[key]).issubset(values(value))):
            return None
        if key not in columns and value != after[key]:
            return None
    selected = frame
    for key, value in after.items():
        if before.get(key) == value:
            continue
        if key not in columns or columns[key] not in selected:
            return None
        selected = selected.loc[selected[columns[key]].isin(values(value))]
    selected = selected.copy()
    if "거래처구분코드" in selected:
        selected["거래처구분"] = selected["거래처구분코드"]
    return selected
