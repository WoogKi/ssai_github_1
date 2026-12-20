"""Turnover intent adapters; business conditions reuse the balance grammar."""
import re
from datetime import date

from app.services import vendor_balance_nlq as grammar
from app.services import vendor_turnover_report as report


def match_turnover(text):
    if (not re.search(r"회전일(?:\s*보고서)?(?=\s|$|조회|현황|보여|알려|[?!.])", text) or re.search(r"현재\s*표|재고|제품|분석|계산식|공식|방법|설명", text)
            or text.startswith("/")):
        return None
    sides = set(re.findall(r"매출|매입", text))
    if len(sides) != 1:
        return "turnover_unspecified"
    return ("sales" if "매출" in sides else "purchase")+"_turnover"


def parse_turnover(text, table, *, today=None, previous=None):
    today = today or date.today()
    if table not in report.TITLES:
        raise ValueError("매출처 또는 매입처 회전일을 지정해 주세요.")
    if re.search(r"부터|~|∼|개월|기간", text):
        raise ValueError("회전일보고서는 기간이 아닌 기준일 한 날짜를 지정해 주세요.")
    explicit_basis = re.findall(r"(장부|실)(?:잔고)?\s*기준", text)
    if len(set(explicit_basis)) > 1:
        raise ValueError("장부와 실 중 하나의 잔고 기준을 선택해 주세요.")
    text = re.sub(r"(?:장부|실)(?:잔고)?\s*기준", " ", text)
    converted = re.sub(r"회전일(?:\s*보고서)?", "잔고내역서", text)
    side = table.split("_")[0]
    prior = None
    if previous:
        p = report.normalize(side, previous, today=today)
        prior = dict(date_from=p["as_of"][:6]+"01", date_to=p["as_of"], filters=p["filters"])
    plan = grammar.parse_balance(converted, side+"_balance", today=today, previous=prior)
    display = plan.pop("display", {})
    if display.keys() - {"dimension"}:
        raise ValueError("회전일 조회에서는 기준일·거래처·담당자·종류 및 집계단위를 지정해 주세요.")
    params = report.normalize(side, {**(previous or {}), "as_of": plan["params"]["date_to"],
                                    "filters": plan["params"]["filters"],
                                    "basis": ("actual" if explicit_basis[0] == "실" else "book") if explicit_basis else (previous or {}).get("basis", "book"),
                                    "dimension": display.get("dimension", (previous or {}).get("dimension", "거래처별"))}, today=today)
    return dict(action=report.TITLES[table], table=table, params=params, lookups=plan["lookups"],
                operation=None, period_policy="as_of", scope_bound=True)


def normalize_result_request(text):
    raw = grammar.normalize_result_request(text)
    return re.sub(r"(?<![가-힣])회전일(?:\s*보고서)?(?:으로|로)?\s*$", "", raw).strip()


def display_request(text):
    view = grammar.display_request(normalize_result_request(text))
    return view if view and not (view.keys() - {"dimension"}) else None


def followup(text, detail, meta):
    raw = normalize_result_request(text)
    params = meta.get("turnover_params")
    if not params or meta.get("turnover_detail") is not True:
        raise ValueError("회전일 계산 원본이 만료되었습니다. 다시 조회해 주세요.")
    side = "sales" if meta["action"].startswith("매출") else "purchase"
    prior = dict(date_from=params["as_of"][:6]+"01", date_to=params["as_of"],
                 filters=params["filters"], period_mode="day", balance_basis="장부")
    from app.ui.current_table_followups.generic import _apply_role_predicates

    dimension = meta.get("turnover_dimension", "거래처별")
    numeric_query = re.sub(r"(?<![가-힣])회전일(?=\s*-?[\d])", "실회전일", raw)
    filtered = False
    if "회전일" in raw:
        # Filter published vendor facts, never the hidden monthly denominator universe.
        published = report.build_result(side, detail, params, meta["query_scope"], meta["source_room_id"],
                                        dimension="거래처별", detail_only=True)["df"]
        for field in ("실회전일", "약정회전일"):
            published, numeric_query, applied = _apply_role_predicates(published, numeric_query,
                dict(amount=field, date=None, numeric_units=("일",)), {})
            filtered = filtered or applied
    view = ({"dimension": dimension} if filtered and not numeric_query.strip()
            else grammar.snapshot_request(numeric_query, detail, prior, dimension=dimension))
    if view.keys() - {"dimension", "source_filters"}:
        raise ValueError("회전일 현재표는 거래처·담당자·종류·그룹별 집계와 원본 조건 검색을 지원합니다.")
    effective = detail.copy(deep=True)
    if filtered:
        effective = effective.loc[effective["거래처코드"].isin(published["거래처코드"])]
    for column, values in view.get("source_filters", ()):
        effective = effective.loc[effective[column].isin(values)]
    result = report.build_result(side, effective, params, meta["query_scope"], meta["source_room_id"],
                                 dimension=view.get("dimension", "거래처별"))
    result["meta"].update(nlq=True, current_table_followup=True, source_aggregate=True,
                          source_table_key=meta.get("table_key"), source_call_count=0,
                          balance_reference_key=meta.get("balance_result_key"),
                          erp_physical_reads=0, _force_push=True)
    conditions = list(meta.get("turnover_result_conditions") or ())
    if filtered and raw not in conditions:
        conditions.append(raw)
    if conditions:
        result["meta"]["query_summary"] += " · 회전일 조건: " + " / ".join(conditions)
        result["meta"]["turnover_result_conditions"] = conditions
        result["_turnover_detail_source"]["meta"].update(
            query_summary=result["meta"]["query_summary"], turnover_result_conditions=conditions)
    return result
