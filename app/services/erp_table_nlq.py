"""Deterministic NLQ parsing for registry-backed ERP table features."""

from __future__ import annotations

from datetime import date, datetime
import re
from typing import Any, Mapping, Optional

from app.sims.meta.erp_table_feature_registry import filter_labels, match_action_in_text
from app.services.business_calendar_service import kst_today
from app.services.io_nlq import (
    extract_labeled_product_code,
    extract_nlq_natural_period,
    iter_nlq_period_clauses,
    normalize_order_calculation_intent,
    nlq_period_to_date_range,
    resolve_nlq_period_clause,
    strip_nlq_period_tokens_for_entity_residual,
)
from app.services.product_master_filter_contract import (
    MANUFACTURER_CODE, extract_manufacturer_code,
    extract_product_di_semantic_group,
    extract_product_prescription_semantic,
    has_product_prescription_semantic_conflict,
    strip_product_di_semantic_terms,
    strip_product_prescription_semantic_terms,
)


_ACTION_WORDS = (
    "발주 내역 보여줘", "발주 보여줘", "발주내역", "발주 내역", "발주현황", "발주 현황",
    "최근 발주내역 조회", "최근 발주 조회", "발주내역 조회", "발주 내역 조회", "오늘 발주 조회", "이번주 발주 조회",
    "입고중 발주 조회", "미입고 발주 조회", "미입고조회", "미입고 조회", "미입고현황", "미입고 현황", "발주조회", "발주 조회",
    "발주상태", "발주",
    "입고예정 제품 조회", "오늘 입고예정 조회", "미입고 예정 조회", "입고중 제품 조회",
    "입고예정 자료 조회", "입고 예정 자료 조회", "입고예정 자료", "입고 예정 자료",
    "입고예정자료 조회", "입고예정자료조회",
    "입고예정조회", "입고예정 조회", "입고예정", "입고 예정",
    "제품별 최종 매입단가 조회", "최종 매입단가 조회", "최종매입단가조회",
    "최종 매입가 조회", "최종매입가조회", "최종 매입가", "최종매입가",
    "실입고단가 조회", "실입고단가조회", "장부입고단가 조회", "장부입고단가조회",
    "기준일 최종 계약단가 조회", "기준일 현재 계약단가 조회",
    "계약단가 이력 조회", "계약단가이력조회", "계약 변경내역", "계약변경내역",
    "최종 계약단가 조회", "최종계약단가조회", "현재 계약단가 조회", "현재계약단가조회",
    "단가적용 계약단가 조회", "계약단가 조회", "계약 단가 조회", "단가계약 조회",
    "단가 계약 조회", "과거 계약단가", "과거계약단가", "계약단가", "계약 단가", "단가계약",
)
_VALUE_BOUNDARY = (
    r"(?=\s+(?:발주처(?:코드|명)?|발주거래처(?:코드|명)?|예상매출처(?:코드|명)?|실납처(?:코드|명)?|"
    r"대표매입처(?:코드|명)?|매입처(?:코드|명)?|재고위치(?:코드|명)?|재고적용처(?:코드|명)?|재고적용코드|"
    r"단가적용거래처(?:코드|명)?|단가적용처(?:코드|명)?|단가적용코드|거래처(?:코드|명)?|"
    r"제품(?:코드|명|키워드|그룹명?|구분명?|분류명?|단가|등록자|수정자)?|"
    r"품목(?:코드|명|키워드)?|보험코드|바코드|제약사(?:코드|명)?|제조사(?:코드|명)?|키워드|발주담당자|발주담당|제약담당자|제약담당|담당자|"
    r"출고빈도등급|물류등급|품목손익등급|손익등급|품목기여등급|기여등급|"
    r"실입고단가|장부입고단가|입고수량|출고수량|최종단가변경일자|"
    r"제품등록일|제품수정일|발주일자?|납기일자?|계약시작일(?:자)?|기준일|조회(?:구분|조건)|조회건수|TOP)\b|$)"
)
_HISTORY_WORDS = ("이력", "과거", "변경내역")


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _yyyymmdd(value: str) -> str:
    digits = re.sub(r"[^0-9]", "", _clean(value))
    if len(digits) != 8:
        return ""
    try:
        datetime.strptime(digits, "%Y%m%d")
    except ValueError:
        return ""
    return digits


def _extract_code(text: str, labels: tuple[str, ...], *, whole_labels: bool = False) -> str:
    label_pattern = "|".join(re.escape(label) for label in labels)
    prefix = r'(?<![가-힣A-Za-z0-9])' if whole_labels else ''
    match = re.search(rf"{prefix}(?:{label_pattern})\s*[:=]?\s*([A-Za-z0-9]{{1,15}})", text)
    return _clean(match.group(1)) if match else ""


def _manufacturer_filter(text, feature):
    code = extract_manufacturer_code(text)
    name = _extract_name(MANUFACTURER_CODE.sub(" ", text), filter_labels(feature, "maker_nm"))
    return {k: v for k, v in (("maker_cd", code), ("maker_nm", name)) if v}


def _extract_name(
    text: str, labels: tuple[str, ...], *, preserve_period_tokens: bool = False,
    stop_at_action: bool = False,
) -> str:
    generic_labels = {
        "거래처", "매입처", "발주처", "재고적용처", "단가적용처", "단가적용거래처",
        "제품", "품목", "제약사", "제조사",
    }
    label_pattern = "|".join(
        rf"(?<![0-9A-Za-z가-힣]){re.escape(label)}(?!코드|명|키워드|그룹|구분|분류|단가|등록|수정|별)"
        if label in generic_labels else re.escape(label)
        for label in sorted(set(labels), key=len, reverse=True)
    )
    match = re.search(rf"(?:{label_pattern})\s*[:=]?\s*(.+?){_VALUE_BOUNDARY}", text)
    if not match:
        return ""
    value = _clean(match.group(1))
    if stop_at_action:
        action_starts = (
            found.start() for word in _ACTION_WORDS
            if (found := re.search(
                rf"(?<![0-9A-Za-z가-힣]){re.escape(word)}(?=\s|$)", value
            )) is not None
        )
        value = value[:min(action_starts, default=len(value))]
    for action_word in _ACTION_WORDS:
        if action_word == "발주":
            value = re.sub(r"(?<![0-9A-Za-z가-힣])발주(?=\s|$)", " ", value)
        else:
            value = value.replace(action_word, " ")
    value = re.sub(r"\s+(?:조회|검색|확인|보여줘|알려줘)\s*$", "", value)
    # The shared period authority removes standalone dates while protecting
    # date-shaped substrings embedded in a registered business name.
    if not preserve_period_tokens:
        value = strip_nlq_period_tokens_for_entity_residual(value)
    return re.sub(r"\s+", " ", value).strip(" ,:/-~")


def _extract_unlabeled_product_prefix(text: str, *, explicit_labels: tuple[str, ...]) -> str:
    """Read only the unlabeled subject before an R070 action as a product name."""
    action_starts = [text.find(word) for word in _ACTION_WORDS if text.find(word) >= 0]
    if not action_starts:
        return ""
    prefix = _clean(text[: min(action_starts)])
    if not prefix:
        return ""
    for word in _HISTORY_WORDS:
        prefix = prefix.replace(word, " ")
    prefix = re.sub(r"\b(?:조회|검색|확인|보여줘|알려줘)\b", " ", prefix)
    prefix = re.sub(r"\s+", " ", prefix).strip()
    if any(label and prefix.startswith(label) for label in explicit_labels):
        return ""
    if not prefix or re.search(r"(?:19|20)\d{2}|\b(?:TOP|조회건수)\b", prefix, re.IGNORECASE):
        return ""
    return prefix


def _match_date_range(text: str, labels: tuple[str, ...]) -> re.Match[str] | None:
    if not labels:
        return None
    pattern = "|".join(re.escape(label) for label in sorted(labels, key=len, reverse=True))
    return re.search(
        rf"(?:{pattern})\s*[:=]?\s*((?:19|20)\d{{2}}[-./]?\d{{2}}[-./]?\d{{2}})"
        rf"(?:\s*(?:~|부터|-)\s*((?:19|20)\d{{2}}[-./]?\d{{2}}[-./]?\d{{2}}))?",
        text,
    )


def _extract_date_range(text: str, labels: tuple[str, ...]) -> tuple[str, str]:
    match = _match_date_range(text, labels)
    if not match:
        return "", ""
    first = _yyyymmdd(match.group(1))
    second = _yyyymmdd(match.group(2) or match.group(1))
    return first, second


def _extract_explicit_contract_period(
    text: str,
    *,
    infer_calendar_period: bool,
) -> tuple[str, str]:
    """Return only a user-written contract-start period; never invent a range."""
    labeled = re.search(
        r"계약시작일(?:자)?\s*[:=]?\s*((?:19|20)\d{2}[-./]?\d{2}[-./]?\d{2})"
        r"\s*(?:~|부터|-)\s*((?:19|20)\d{2}[-./]?\d{2}[-./]?\d{2})",
        text,
    )
    if labeled:
        return _yyyymmdd(labeled.group(1)), _yyyymmdd(labeled.group(2))

    if not infer_calendar_period or "기준일" in text:
        return "", ""

    year_month = re.search(r"((?:19|20)\d{2})\s*년\s*(1[0-2]|0?[1-9])\s*월", text)
    if year_month:
        year, month = int(year_month.group(1)), int(year_month.group(2))
        if month == 12:
            next_year, next_month = year + 1, 1
        else:
            next_year, next_month = year, month + 1
        from datetime import timedelta

        month_end = date(next_year, next_month, 1) - timedelta(days=1)
        return f"{year:04d}{month:02d}01", month_end.strftime("%Y%m%d")

    year_only = re.search(r"((?:19|20)\d{2})\s*년", text)
    if year_only:
        year = year_only.group(1)
        return f"{year}0101", f"{year}1231"
    return "", ""


def _price_period_params(text, feature, mode, today):
    """Consume periods only for registered price roles; stock-by-cost has none."""
    fields = {item.key: item for item in feature.filters}
    bound = {}
    slots = []
    for span in iter_nlq_period_clauses(text):
        before = text[:span.start()]
        owner, label_start = next(((item, label_match.start()) for item in fields.values()
                                  for label in (item.label, *item.aliases)
                                  if (label_match := re.search(rf"(?<!\w){re.escape(label)}\s*[:=]?\s*$", before))),
                                 (None, span.start()))
        key = owner.key if owner else ""
        if owner and owner.kind not in ("date", "date_range", "as_of"):
            continue
        if contract := re.search(r"(?<!\w)계약시작일(?:자)?\s*[:=]?\s*$", before):
            key, label_start = "date_from", contract.start()
        if not span["relative"] and not key:
            continue  # Unqualified codes and legacy absolute-year history keep their grammar.
        if not key and mode == "history":
            key = "date_from"
        if key not in fields:
            return text, {"_unsupported_period_role": True}
        try:
            start, end = resolve_nlq_period_clause(span, today=today)
        except ValueError:
            return text, {"_unsupported_period_role": True}
        if key == "as_of":
            values = {key: start} if start == end else {}
        elif key == "product_final_price_date":
            values = {key: start if start == end else f"{start}~{end}"}
        elif owner and key.endswith(("_from", "_to")):
            values = {key: start if key.endswith("_from") else end}
        elif key.endswith(("_from", "_to")):
            prefix = key.rsplit("_", 1)[0]
            values = {prefix+"_from": start, prefix+"_to": end}
        else:
            values = {}
        if not values or bound.keys() & values.keys():
            return text, {"_unsupported_period_role": True}
        bound.update(values)
        slots.append((label_start, span.end()))
    for start, end in reversed(slots):
        text = text[:start] + " " + text[end:]
    return text, bound


def _extract_numeric_filter(text: str, labels: tuple[str, ...]) -> str:
    if not labels:
        return ""
    pattern = "|".join(re.escape(label) for label in labels)
    match = re.search(
        rf"(?:{pattern})\s*[:=]?\s*(-?[0-9,]+(?:\.[0-9]+)?(?:\s*(?:~|-)\s*-?[0-9,]+(?:\.[0-9]+)?)?)",
        text,
    )
    return _clean(match.group(1)) if match else ""


def _resolve_rddbc230_nlq(
    raw: str,
    feature: Any,
    action_spec: Any,
) -> dict[str, Any]:
    params: dict[str, Any] = {"mode": action_spec.mode, "_display_context": "chat"}
    labels = lambda key: filter_labels(feature, key)

    entity_raw = strip_product_di_semantic_terms(strip_product_prescription_semantic_terms(raw))
    params.update(_extract_registered_roles(entity_raw, feature, (
        ("buy_cd", "buy_nm"),
        ("stock_cd", "stock_nm"),
        ("stock_apply_cd", "stock_apply_nm"),
        ("cost_apply_cd", "cost_apply_nm"),
    )))
    for key in ("physic_cd",):
        value = _extract_code(raw, labels(key))
        if value:
            params[key] = value
    for key in ("physic_nm",):
        value = _extract_name(entity_raw, labels(key))
        if value:
            params[key] = value

    product_di_nm = _extract_name(raw, labels("product_di_nm"))
    product_prescription_semantic = (
        "" if product_di_nm else extract_product_prescription_semantic(raw)
    )
    product_di_semantic_group = (
        "" if product_di_nm else extract_product_di_semantic_group(raw)
    )
    if product_di_nm:
        params["product_di_nm"] = product_di_nm
    if product_prescription_semantic:
        params["product_prescription_semantic"] = product_prescription_semantic
    if product_di_semantic_group:
        params["product_di_semantic_group"] = product_di_semantic_group

    if (
        not params.get("physic_cd")
        and not params.get("physic_nm")
        and not product_prescription_semantic
        and not product_di_semantic_group
    ):
        explicit_labels = tuple(
            dict.fromkeys(
                label
                for filter_spec in feature.filters
                for label in (filter_spec.label, *filter_spec.aliases)
            )
        )
        physic_nm = _extract_unlabeled_product_prefix(raw, explicit_labels=explicit_labels)
        if physic_nm:
            params["physic_nm"] = physic_nm

    for key in ("insu_cd", "barcode"):
        value = _extract_code(raw, labels(key))
        if value:
            params[key] = value
    params.update(_manufacturer_filter(entity_raw, feature))
    for key in (
        "product_keyword", "product_group_nm",
        "product_class_nm",
    ):
        value = _extract_name(entity_raw, labels(key))
        if value:
            params[key] = value
    for key in ("unit_cost", "fin_unit_cost", "in_quantity", "out_quantity"):
        value = _extract_numeric_filter(raw, labels(key))
        if value:
            params[key] = value

    top_match = re.search(r"(?:TOP|조회건수)\s*(\d{1,6})", raw, flags=re.IGNORECASE)
    if top_match:
        params["display_top"] = int(top_match.group(1))
    return {"action": action_spec.action, "params": params}


def _extract_registered_roles(
    raw: str,
    feature: Any,
    roles: tuple[tuple[str, str], ...],
) -> dict[str, str]:
    """Extract role-specific codes/names from registry labels without collapsing roles."""
    params: dict[str, str] = {}
    for code_key, name_key in roles:
        code = _extract_code(raw, filter_labels(feature, code_key), whole_labels=feature.table_key == 'order_calculation')
        name = _extract_name(raw, filter_labels(feature, name_key))
        if not code and re.fullmatch(r"[A-Za-z0-9]{1,15}", name):
            code, name = name, ""
        if code:
            params[code_key] = code
        if name and name != code:
            params[name_key] = name
    return params


def _extract_name_before_label(raw: str, labels: tuple[str, ...]) -> str:
    """Extract the subject in ``value + label + action`` wording."""
    if not labels:
        return ""
    label_pattern = "|".join(re.escape(label) for label in labels)
    match = re.search(rf"(?:^|\s)([^\s]+)\s+(?:{label_pattern})(?=\s|$)", raw)
    return _clean(match.group(1)) if match else ""


def _strip_labeled_values_for_period(raw: str, labels: tuple[str, ...]) -> str:
    """Keep explicitly labelled numeric staff values out of common date parsing."""
    if not labels:
        return raw
    label_pattern = "|".join(re.escape(label) for label in labels)
    return re.sub(rf"(?:{label_pattern})\s*[:=]?\s*\S+", " ", raw)


def _extract_unlabeled_order_vendor(
    raw: str,
    *,
    feature: Any,
    action_spec: Any,
) -> str:
    """Return only a residual business entity after registry syntax is consumed."""
    candidate = strip_nlq_period_tokens_for_entity_residual(raw)
    action_words = (*_ACTION_WORDS, action_spec.action, *action_spec.aliases)
    for word in sorted(dict.fromkeys(action_words), key=len, reverse=True):
        if word == "발주":
            candidate = re.sub(r"(?<![0-9A-Za-z가-힣])발주(?=\s|$)", " ", candidate)
        else:
            candidate = candidate.replace(word, " ")
    for spec in feature.filters:
        for label in sorted((spec.label, *spec.aliases), key=len, reverse=True):
            candidate = candidate.replace(label, " ")
    candidate = re.sub(r"\b(?:입고중|입고완료|미입고|발주|조회|검색|확인|보여줘|알려줘)\b", " ", candidate)
    candidate = re.sub(r"\s+", " ", candidate).strip(" ,:/-~")
    return candidate if re.fullmatch(r"[0-9A-Za-z가-힣().&·_-]+", candidate) else ""


def _has_explicit_order_residual_owner(params: Mapping[str, Any]) -> bool:
    """Whether an explicit entity already owns the remaining NLQ value."""
    return any(
        _clean(params.get(key))
        for key in (
            "physic_cd", "physic_nm", "product_keyword", "insu_cd", "barcode",
            "maker_cd", "maker_nm", "product_group_nm", "product_class_nm", "product_di_nm",
            "order_vendor_cd", "cost_apply_cd", "cost_apply_nm",
            "order_staff_nm", "pharma_staff_nm", "_ambiguous_staff_role",
            "stock_apply_cd", "stock_apply_nm", "stock_cd", "stock_nm",
            "stock_cd_list", "stock_nm_list",
            "expected_vendor_cd", "expected_vendor_nm", "real_vendor_cd", "real_vendor_nm",
        )
    )


def _extract_order_status_codes(raw: str) -> tuple[str, ...]:
    """Read order-status terms without treating ordinary '발주자료' text as status 1."""
    labeled = re.search(
        r"발주상태(?:코드)?\s*[:=]?\s*([^\n]*?)(?=\s*(?:조회|검색|확인|보여줘|알려줘|인건|$))",
        raw,
    )
    source = labeled.group(1) if labeled else raw
    mapping = (("발주", "1"), ("입고중", "2"), ("입고완료", "3"))
    if labeled:
        return tuple(code for label, code in mapping if label in source)
    if "입고완료" in source:
        return ("3",)
    if "입고중" in source:
        return ("2",)
    return ()


def _resolve_order_nlq(
    raw: str,
    feature: Any,
    action_spec: Any,
    *,
    today: date,
) -> dict[str, Any]:
    params: dict[str, Any] = {"mode": action_spec.mode, "_display_context": "chat"}
    if action_spec.mode == "order":
        unsupported = []
        for labels in (("등록자명", "등록자"), ("수정자명", "수정자")):
            label = next((item for item in labels if re.search(
                rf"(?<![0-9A-Za-z가-힣]){re.escape(item)}(?=\s|[:=]|$)", raw
            )), "")
            if label:
                value = _extract_name(raw, labels, preserve_period_tokens=True, stop_at_action=True)
                unsupported.append(f"{label} {value}".strip())
        if unsupported:
            params["_unsupported_order_conditions"] = unsupported
    vendor_roles = (
        ("order_vendor_cd", "order_vendor_nm"),
        ("cost_apply_cd", "cost_apply_nm"),
        ("stock_apply_cd", "stock_apply_nm"),
        ("stock_cd", "stock_nm"),
        ("expected_vendor_cd", "expected_vendor_nm"),
        ("real_vendor_cd", "real_vendor_nm"),
    )
    if action_spec.mode == 'calculation':
        vendor_roles += (('purchase_vendor_cd', 'purchase_vendor_nm'), ('major_vendor_cd', 'major_vendor_nm'))
    params.update(_extract_registered_roles(raw, feature, vendor_roles))
    params.update(_manufacturer_filter(raw, feature))
    if action_spec.mode == 'order':
        generic_code = _extract_code(raw, ('거래처코드',))
        generic_vendor = _extract_name(raw, ('거래처명', '거래처'), stop_at_action=True)
        if (generic_code or generic_vendor) and (params.get('order_vendor_cd') or params.get('order_vendor_nm')):
            params.setdefault('_unsupported_order_conditions', []).append('발주처와 거래처의 중복 조건')
        elif generic_code:
            params['order_vendor_cd'] = generic_code
        elif generic_vendor:
            params['order_vendor_nm'] = generic_vendor
    from app.services.order_stock_location_scope import extract_order_stock_terms

    stock_terms = extract_order_stock_terms(raw)
    if stock_terms is not None:
        codes, names = stock_terms
        params.pop("stock_cd", None)
        params.pop("stock_nm", None)
        params["stock_cd_list"] = codes
        params["stock_nm_list"] = names
        params["_order_stock_terms_invalid"] = not bool(codes or names)

    for key in ("physic_cd", "insu_cd", "barcode"):
        value = _extract_code(raw, filter_labels(feature, key))
        if value:
            params[key] = value
    for key in ("physic_nm", "product_keyword", "product_group_nm", "product_class_nm"):
        value = params.get(key) or _extract_name(raw, filter_labels(feature, key))
        if value:
            params[key] = value
    labeled_code = extract_labeled_product_code(raw)
    if labeled_code:
        params.setdefault("physic_cd", labeled_code)
        generic_code = extract_labeled_product_code(raw, generic_only=True)
        if generic_code and params.get("physic_nm") == generic_code:
            params.pop("physic_nm")
    staff_labels: list[tuple[str, ...]] = []
    for key in ("order_staff_nm", "pharma_staff_nm"):
        labels = filter_labels(feature, key)
        staff_labels.append(labels)
        staff_name = _extract_name(raw, labels, preserve_period_tokens=True, stop_at_action=True) if labels else ""
        if staff_name:
            if action_spec.mode == "calculation":
                name_parts = staff_name.split(maxsplit=1)
                params[key] = name_parts[0]
                if len(name_parts) > 1:
                    params["_unconsumed_order_condition"] = name_parts[1]
            else:
                params[key] = staff_name
        elif action_spec.mode == "calculation" and any(
            re.search(rf"(?<![0-9A-Za-z가-힣]){re.escape(label)}(?=\s|[:=]|$)", raw)
            for label in labels
        ):
            params.setdefault("_unconsumed_order_condition", labels[0])
    if re.search(r"(?<!발주)(?<!제약)(?<!영업)담당자(?:명)?\s*[:=]?\s*\S+", raw):
        params["_ambiguous_staff_role"] = True
    if not params.get("physic_cd") and not params.get("physic_nm"):
        physic_nm = _extract_name_before_label(raw, filter_labels(feature, "physic_nm"))
        if physic_nm:
            params["physic_nm"] = physic_nm

    product_di_nm = _extract_name(raw, filter_labels(feature, "product_di_nm"))
    semantic_group = "" if product_di_nm else extract_product_prescription_semantic(raw)
    if product_di_nm:
        params["product_di_nm"] = product_di_nm
    if semantic_group:
        params["product_prescription_semantic"] = semantic_group
    if not product_di_nm and (insurance_group := extract_product_di_semantic_group(raw)):
        params['product_di_semantic_group'] = insurance_group

    status_codes = _extract_order_status_codes(raw)
    if status_codes:
        params["status_codes"] = status_codes
        if len(status_codes) == 1:
            params["status_code"] = status_codes[0]
    if "미입고" in raw:
        params["has_outstanding"] = True

    period_text = raw
    if action_spec.mode in ('order', 'expected') and (due := _match_date_range(raw, ('납기일자', '납기일'))):
        lower, upper = _yyyymmdd(due[1]), _yyyymmdd(due[2] or due[1])
        if not lower or not upper or lower > upper:
            params['_unsupported_period_role'] = True
        else:
            params.update(due_date_from=lower, due_date_to=upper)
        period_text = raw[:due.start()] + ' ' + raw[due.end():]
    if action_spec.mode == "order":
        explicit_from, explicit_to = _extract_date_range(period_text, filter_labels(feature, "date_from"))
        if explicit_from:
            params["date_from"], params["date_to"] = explicit_from, explicit_to
        else:
            period_raw = period_text
            for labels in staff_labels:
                period_raw = _strip_labeled_values_for_period(period_raw, labels)
            period = nlq_period_to_date_range(extract_nlq_natural_period(period_raw, today=today))
            # Current-week order lookups historically expose just the two bounds.
            if period.get("_nlq_period_kind") == "current_week_to_date":
                period.pop("_nlq_period_kind")
            params.update(period)
        if _OUTSTANDING_INQUIRY.search(raw) and not (params.get('date_from') and params.get('date_to')):
            params['_outstanding_period_required'] = True
    else:
        # Expected inbound keeps the Business Calendar default for ordinary
        # questions. A user-written calendar month or absolute range replaces it.
        period = extract_nlq_natural_period(period_text, today=today)
        if str(period.get("_nlq_period_kind") or "") in {"calendar_month", "explicit_period"}:
            params.update(nlq_period_to_date_range(period))

    if (
        not params.get("order_vendor_nm")
        and not any(params.get(k) for k in ('purchase_vendor_cd', 'purchase_vendor_nm', 'major_vendor_cd', 'major_vendor_nm'))
        and not _has_explicit_order_residual_owner(params)
    ):
        residual_entity = _extract_unlabeled_order_vendor(
            raw,
            feature=feature,
            action_spec=action_spec,
        )
        if residual_entity:
            # Registered actions defer unlabelled role selection to the common
            # entity resolver. A residual token is not automatically a vendor.
            params["_registered_unlabeled_entity"] = residual_entity

    top_match = re.search(r"(?:TOP|조회건수)\s*(\d{1,6})", raw, flags=re.IGNORECASE)
    if top_match:
        params["display_top"] = int(top_match.group(1))
    return {"action": action_spec.action, "params": params}


_ORDER_CALCULATION_INTENT = re.compile(
    r"발주\s*(?:수량\s*계산(?!식)|계산(?!식)|추천|예상\s*품목)|"
    r"(?:권장|추천)\s*발주(?:량|수량)?|"
    r"발주할\s*(?:수량|것만\s*계산)|"
    r"발주\s*수량(?:\s*(?:조회\s*조건|전체|발주\s*해당\s*자료(?:만)?|확인\s*필요))*\s*(?:뽑아|산출|알려)\s*줘"
)
_OUTSTANDING_INQUIRY = re.compile(r"(?<![가-힣A-Za-z0-9])미입고\s*(?:조회|현황)")
_ORDER_SINGLE_DATE = re.compile(r"(?<!\w)발주\s*일자?\s*[:=]?\s*(\d{4}[-./]?\d{2}[-./]?\d{2})(?!\d|\s*(?:~|-|부터|까지))")

_ORDER_CALCULATION_QUERY_MODE = re.compile(
    r"(?<![가-힣A-Za-z0-9])(?:"
    r"(?:조회\s*(?:구분|조건)\s*[:=]?\s*)?"
    r"(?P<value>발주\s*해당\s*자료(?:만)?|발주\s*해당|해당|"
    r"발주할\s*것만|발주\s*대상만|확인\s*필요|전체)"
    r"|조회\s*(?:구분|조건)\s*[:=]?\s*(?P<short_value>확인))"
    r"(?![가-힣A-Za-z0-9])"
)

_ORDER_CALCULATION_DAY_FILTERS = (
    ("safety_days", r"안전\s*재고(?:일수)?"),
    ("target_days", r"적정\s*재고(?:일수)?"),
    ("closing_day", r"(?:결제|결재|마감)\s*일(?:자)?"),
)


def is_order_calculation_request(text: str) -> bool:
    """Explicit calculation intent must never execute the existing order inquiry."""
    if re.search(r"병원(?:별)?\s*발주\s*계산", _clean(text)):
        return False
    return bool(_ORDER_CALCULATION_INTENT.search(_clean(text)))


def _unconsumed_calculation_action_tail(text: str) -> str:
    """Fail closed when a free condition follows the calculation action."""
    from app.sims.meta.erp_table_feature_registry import ORDER_CALCULATION

    match = _ORDER_CALCULATION_INTENT.search(text)
    if not match:
        return ""
    tail = text[match.end():].strip(" ,:/-~")
    while tail:
        command = re.match(r"^(?:로\s*)?(?:해\s*줘(?:요)?|해\s*주세요|조회|검색)(?:\s|$)", tail)
        if command:
            tail = tail[command.end():].strip(" ,:/-~")
            continue
        mode = _ORDER_CALCULATION_QUERY_MODE.match(tail)
        if mode:
            tail = tail[mode.end():].strip(" ,:/-~")
            continue
        day = next((match for _, label in _ORDER_CALCULATION_DAY_FILTERS
                    if (match := re.match(rf"^(?:{label})\s*[:=]?\s*\d+\s*(?:영업일|일)?", tail))), None)
        if day:
            tail = tail[day.end():].strip(" ,:/-~")
            continue
        break
    if not tail:
        return ""
    labels = sorted(
        {label for spec in ORDER_CALCULATION.filters for label in (spec.label, *spec.aliases)},
        key=len, reverse=True,
    )
    if any(tail.startswith(label) for label in labels):
        return ""
    if re.match(r"^(?:안전\s*재고|적정\s*재고|결제\s*일|마감\s*일|조회\s*(?:구분|조건))", tail):
        return ""
    return tail


def _resolve_hospital_calculation_nlq(text: str, *, today: date | None) -> dict[str, Any]:
    """Split allocation selectors before delegating all parent conditions."""
    from app.services.exact_product_selection import consume_list
    from app.sims.meta.erp_table_feature_registry import ORDER_CALCULATION, HOSPITAL_ORDER_CALCULATION

    raw = _clean(text)
    # This is syntactic location labelling only; the saved-location resolver owns identity.
    raw = re.sub(r"(?<!\S)([^\s,]+창고)\s+기준(?=\s|$)", r"재고위치 \1", raw)
    # A parent selector is explicit; an unqualified stock application is allocation-only.
    raw = re.sub(r"부모\s*(?:발주\s*계산\s*)?재고적용처", "PARENT_STOCK_APPLY", raw)
    labels = {label for spec in ORDER_CALCULATION.filters for label in (spec.label, *spec.aliases)}
    values = []
    action_match = re.search(r"병원(?:별)?\s*발주\s*계산", raw)
    prefix = raw[:action_match.start()].strip()
    if prefix and strip_nlq_period_tokens_for_entity_residual(prefix).strip() and not any(label in prefix for label in labels) and not re.search(
        r"PARENT_STOCK_APPLY|안전재고|적정재고|결제|결재|마감|조회|\d", prefix
    ):
        values.append(prefix)
        raw = raw[action_match.start():]
    stops = "|".join(re.escape(label) for label in sorted(labels, key=len, reverse=True))
    boundary = (rf"(?:^|\s+)(?=(?:{stops}|PARENT_STOCK_APPLY(?:코드|명)?|병원(?:별)?\s*발주\s*계산|"
                r"부모|배분|병원별|조회구분|조회조건|안전재고|적정재고|결제일|결재일|마감일|"
                r"해\s*줘|해\s*주세요|조회|검색)(?:\s|[:=]|$))")
    selector = re.compile(r"(?<![가-힣A-Za-z])(?:(?:병원별\s*)?배분\s*)?재고적용처(?:코드|명)?\s*[:=]?\s*")
    while (match := selector.search(raw)) is not None:
        tail = raw[match.end():]
        end = re.search(boundary, tail)
        value = tail[:end.start()] if end else tail
        value = re.sub(r"\s+(?:해\s*줘(?:요)?|해\s*주세요|조회|검색)\s*$", "", value).strip()
        values.append(value)
        raw = raw[:match.start()] + " " + (tail[end.start():] if end else "")
    raw = raw.replace("PARENT_STOCK_APPLY", "재고적용처")
    raw = re.sub(r"병원(?:별)?\s*발주\s*계산", "발주 계산", raw)
    resolved = resolve_registered_erp_table_nlq(raw, today=today)
    params = dict(resolved["params"])
    residual = params.pop("_registered_unlabeled_entity", "")
    if residual:
        values.append(residual)
    codes, names = [], []
    error = ""
    for value in values:
        parts = [part.strip() for part in re.split(r"\s*[,/+]\s*", value)]
        if not all(parts):
            error = "배분 재고적용처 코드 또는 정확한 명칭을 지정하세요."
        for part in parts:
            if part == "전체":
                if len(values) != 1 or len(parts) != 1:
                    error = "전체와 개별 배분 재고적용처를 함께 지정할 수 없습니다."
                continue
            (codes if re.fullmatch(r"\d{1,6}", part) else names).append(part)
    # Prove consumption against the parent's parsed values, not just a recognized first label.
    remaining = consume_list(raw, params.get("exact_product_codes", ()))
    remaining = _ORDER_CALCULATION_INTENT.sub(" ", remaining)
    remaining = _ORDER_CALCULATION_QUERY_MODE.sub(" ", remaining)
    for _, label in _ORDER_CALCULATION_DAY_FILTERS:
        remaining = re.sub(label + r"\s*[:=]?\s*\d+\s*(?:영업일|일)?", " ", remaining)
    date_match = _ORDER_SINGLE_DATE.search(remaining)
    if date_match and _yyyymmdd(date_match[1]) == params.get('order_date', '').replace('-', ''):
        remaining = remaining[:date_match.start()] + ' ' + remaining[date_match.end():]
    remaining = strip_product_di_semantic_terms(strip_product_prescription_semantic_terms(remaining))
    for spec in ORDER_CALCULATION.filters:
        value = params.get(spec.key)
        if not isinstance(value, (str, int)) or value == "":
            continue
        value_labels = (spec.label, *spec.aliases)
        if spec.key == 'physic_cd':
            value_labels += ('제품', '품목')
        if spec.key in {'order_vendor_cd', 'purchase_vendor_cd', 'major_vendor_cd', 'cost_apply_cd', 'stock_apply_cd', 'maker_cd'}:
            value_labels += filter_labels(ORDER_CALCULATION, spec.key[:-3] + '_nm')
        for label in sorted(value_labels, key=len, reverse=True):
            remaining = re.sub(
                rf"(?<![가-힣A-Za-z0-9]){re.escape(label)}\s*[:=]?\s*{re.escape(str(value))}(?=\s|$)",
                " ", remaining,
            )
    from app.services.order_stock_location_scope import consume_order_stock_terms

    remaining = consume_order_stock_terms(remaining, params)
    if params.get('purchase_date_from') and params.get('purchase_date_to'):
        remaining = strip_nlq_period_tokens_for_entity_residual(remaining)
    remaining = re.sub(r"(?:^|\s)(?:로|해\s*줘(?:요)?|해\s*주세요|조회|검색)(?=\s|$)", " ", remaining)
    if remaining.strip(" ,?!.:"):
        error = "지원되지 않거나 해석되지 않은 조건이 있습니다. 조건명을 명시하거나 병원발주계산 조건 화면을 사용하세요."
    if params.get('_unconsumed_order_condition') or params.get('_ambiguous_staff_role'):
        error = "해석되지 않은 조건이 있습니다. 조건명을 명시하고 담당자는 발주담당자·제약담당자로 구분하세요."
    if params.get('date_from') or params.get('date_to'):
        error = "병원발주계산의 기간 조건은 조건 화면의 발주일자로 지정하세요. 기간을 무시하고 실행하지 않았습니다."
    params.update(allocation_stock_apply_codes=list(dict.fromkeys(codes)),
                  _allocation_stock_apply_names=list(dict.fromkeys(names)),
                  _hospital_nlq_error=error)
    action = HOSPITAL_ORDER_CALCULATION.actions[0].action
    return {"action": action, "table": HOSPITAL_ORDER_CALCULATION.table_key, "params": params}


_LEDGER_ACTIONS = {"sales_ledger": "매출원장", "purchase_ledger": "매입원장"}
_LEDGER_MODE_LABELS = (
    (r"품목\s*별", "품목별"),
    (r"(?:거래명세서|명세서|명세)\s*별", "거래명세서별"),
)


def ledger_mode_edit(text: str) -> str | None:
    """Resolve an explicit ledger view-mode follow-up without taking other intents."""
    raw = str(text or "").strip()
    for label, mode in _LEDGER_MODE_LABELS:
        if re.fullmatch(label + r"(?:로)?\s*(?:보여\s*줘|조회(?:해\s*줘)?)", raw):
            return mode
    return None


def match_ledger_nlq(text: str) -> str | None:
    from app.services.io_nlq import _period_search_text
    raw = str(text or "").strip()
    if raw.startswith(("현재표", "현재 표", "/")) or re.search(r"무엇|어떻게|설명|방법|인터넷|뉴스|이란", raw):
        return None
    raw = _period_search_text(raw)
    found = [key for key, title in _LEDGER_ACTIONS.items()
             if re.search(title.replace("원장", r"\s*원장"), raw)]
    return found[0] if len(found) == 1 else None


def parse_ledger_nlq(text: str, table: str, *, today: date, previous=None) -> dict[str, Any]:
    from app.services.io_nlq import iter_nlq_period_clauses, resolve_nlq_period_clause
    from app.services.erp_table_query_service import calendar_month_period
    from app.services import transaction_ledger as ledger
    raw = str(text or "").strip().rstrip("?!")
    raw = re.sub(_LEDGER_ACTIONS[table].replace("원장", r"\s*원장"), " ", raw, count=1)
    base = dict(previous or {})
    filters = dict(base.get("filters") or {})
    candidate = {}
    mode = base.get("mode", ledger.MODES[0])
    raw = re.sub(r"(?:조회|검색|보여줘|보여주세요)\s*$", "", raw).strip()
    for label, selected in _LEDGER_MODE_LABELS:
        raw, n = re.subn(label + r"(?:로)?", " ", raw)
        if n:
            mode = selected
    raw = raw.strip()
    period = None
    spans = list(iter_nlq_period_clauses(raw))
    if len(spans) > 1:
        raise ValueError("조회기간은 하나만 지정해 주세요.")
    if spans:
        span = spans[0]
        period = resolve_nlq_period_clause(span, today=today,
                    rolling_month_start=calendar_month_period(today)[0])
        raw = (raw[:span.start()] + " " + raw[span.end():]).strip()
    for label, field in ((r"(?:현재\s*)?담당자코드", "staff_cd"),
                         (r"(?:현재\s*)?담당자(?:명)?", "staff_name")):
        match = re.search(label + r"\s*[:=]?\s*([^\s]+)", raw)
        if match:
            candidate[field] = match[1]
            raw = (raw[:match.start()] + " " + raw[match.end():]).strip()
    match = re.search(r"거래처(?!코드)(?:명)?\s*[:=]?\s*([^\s]+)", raw)
    if match:
        filters["vendor_name"] = match[1]
        raw = (raw[:match.start()] + raw[match.end():]).strip()
    match = re.search(r"(?<!\w)(?:거래처코드\s*[:=]?\s*)?([0-9A-Za-z]{5})(?!\w)", raw)
    if match:
        filters["vendor_cd"] = match[1]
        raw = (raw[:match.start()] + raw[match.end():]).strip()
    if raw:
        if not re.fullmatch(r"[가-힣A-Za-z0-9()·.]+", raw):
            raise ValueError("원장 거래처·기간·조회단위를 확인해 주세요.")
        filters["vendor_name"] = raw
    if not filters and not candidate:
        raise ValueError("원장은 거래처 한 곳을 지정해 주세요.")
    params = dict(base, filters=filters, mode=mode)
    if period:
        params.update(date_from=period[0], date_to=period[1])
    return {"action": _LEDGER_ACTIONS[table], "table": table, "params": params,
            "period_policy": "calendar_month", "operation": None,
            "candidate_filters": candidate}


def resolve_registered_erp_table_nlq(
    text: str,
    *,
    today: date | None = None,
    detail_table: str | None = None,
    previous_params: dict[str, Any] | None = None,
) -> Optional[dict[str, Any]]:
    from app.services.order_inbound_comparison_nlq import match_comparison, parse_comparison
    if detail_table == "order_inbound_comparison" or (not detail_table and match_comparison(text)):
        return parse_comparison(text, today=today or kst_today())
    from app.services.vendor_turnover_nlq import match_turnover, parse_turnover
    text = normalize_order_calculation_intent(text)
    if (re.match(r"^\s*병(?!원)[가-힣]{1,2}\s*발주\s*계산", text) or
            re.search(r"일반\s*발주\s*계산", text) and re.search(r"병원(?:별)?\s*발주\s*계산", text)):
        return {"action": "발주 계산", "params": {"_ambiguous_order_type": True}, "result_status": "input_required",
                "condition_hint": "일반 발주계산 또는 병원발주계산 중 하나를 지정해 주세요."}
    from app.services.vendor_turnover_report import TITLES as TURNOVER_TITLES
    turnover_table = detail_table or match_turnover(text)
    if turnover_table == "turnover_unspecified":
        return {"action": "회전일보고서 조회 안내", "scope_bound": True, "result_status": "input_required"}
    if turnover_table in TURNOVER_TITLES:
        try:
            return parse_turnover(text, turnover_table, today=today or kst_today(), previous=previous_params)
        except ValueError as exc:
            return {"action": TURNOVER_TITLES[turnover_table], "scope_bound": True,
                    "result_status": "input_required", "condition_hint": str(exc)}
    from app.services.vendor_balance_nlq import TITLES, match_balance, parse_balance
    balance_table = detail_table or match_balance(text)
    if balance_table == "balance_unspecified":
        return {"action": "잔고내역서 조회 안내", "scope_bound": True, "result_status": "input_required"}
    if balance_table in TITLES:
        try:
            return parse_balance(text, balance_table, today=today or kst_today(), previous=previous_params)
        except ValueError as exc:
            return {"action": TITLES[balance_table], "result_status": "input_required",
                    "scope_bound": True, "condition_hint": str(exc)}
    if detail_table in {"sales_ledger", "purchase_ledger"}:
        return parse_ledger_nlq(text, detail_table, today=today or kst_today(),
                                previous=previous_params)
    from app.services.payment_nlq import match_payment, parse_payment
    table = detail_table or match_payment(text)
    if table:
        from app.sims.meta.rddbc_payment_meta import ACTION_TITLES as TITLES
        try:
            plan = parse_payment(text, table, today=today or kst_today(), previous=previous_params)
        except ValueError as exc:
            from app.services.payment_nlq import ConditionHint
            return {"action": TITLES[table], "scope_bound": True, "result_status": "input_required",
                    "condition_hint": str(exc) if isinstance(exc, ConditionHint) else
                    "조회기간·조건 범위 또는 집계 기준을 확인해 주세요. 예: 지난달, 거래처별 집계."}
        return {**plan, "scope_bound": True}
    registered_action = match_action_in_text(text)
    if registered_action and registered_action[0].table_key == "hospital_order_calculation":
        return _resolve_hospital_calculation_nlq(text, today=today)
    semantic_conflict = has_product_prescription_semantic_conflict(text)

    def finalize(result: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
        if semantic_conflict and isinstance(result, dict):
            params = dict(result.get("params") or {})
            params.pop("product_prescription_semantic", None)
            params["_product_prescription_semantic_conflict"] = True
            result["params"] = params
        return result

    if is_order_calculation_request(text):
        from app.services.exact_product_selection import extract_list
        text, exact_products = extract_list(text)
        from app.sims.meta.erp_table_feature_registry import ORDER_CALCULATION
        action_spec = ORDER_CALCULATION.actions[0]
        condition_text = _clean(text)
        explicit_order_date = _ORDER_SINGLE_DATE.search(condition_text)
        if explicit_order_date:
            date_key = _yyyymmdd(explicit_order_date[1])
            if date_key:
                condition_text = condition_text[:explicit_order_date.start()] + ' ' + condition_text[explicit_order_date.end():]
        else:
            date_key = ''
        calculation_params = {"safety_days": 3, "target_days": 15, "closing_day": 25}
        for key, labels in _ORDER_CALCULATION_DAY_FILTERS:
            pattern = re.compile(labels + r"\s*[:=]?\s*(\d+)\s*(?:영업일|일)?")
            matches = list(pattern.finditer(condition_text))
            if matches:
                calculation_params[key] = int(matches[-1].group(1))
                condition_text = pattern.sub(" ", condition_text)
        mode_matches = list(_ORDER_CALCULATION_QUERY_MODE.finditer(condition_text))
        value = re.sub(r"\s+", "", mode_matches[-1].group("value") or mode_matches[-1].group("short_value")) if mode_matches else "발주해당자료만"
        mode = "전체" if value == "전체" else "확인 필요" if value in ("확인필요", "확인") else "발주해당자료만"
        # Capture mode before replacing an intent that itself contains '것만'.
        condition_text = _ORDER_CALCULATION_INTENT.sub("발주 조회", condition_text)
        condition_text = _ORDER_CALCULATION_QUERY_MODE.sub(" ", condition_text)
        # The days-expression substitution leaves a natural command tail such
        # as "로 해줘" behind. The IO router may append "조회" after that
        # tail; neither token is part of an explicitly labelled staff name.
        condition_text = re.sub(
            r"(?:(?<=조회)|\s)(?:로\s*)?(?:해\s*줘|해\s*주세요|해\s*줘요)(?:\s*(?:조회|검색))?\s*$",
            " ",
            condition_text,
        )
        resolved = _resolve_order_nlq(condition_text, ORDER_CALCULATION, action_spec, today=today or kst_today())
        params = resolved["params"]
        if exact_products:
            params.pop("physic_cd", None)
            params["exact_product_codes"] = list(exact_products)
        if params.get('purchase_vendor_cd') or params.get('purchase_vendor_nm'):
            for field in ('date_from', 'date_to'):
                if params.get(field):
                    params['purchase_' + field] = params.pop(field)
        unconsumed_tail = _unconsumed_calculation_action_tail(_clean(text))
        if unconsumed_tail:
            params["_unconsumed_order_condition"] = unconsumed_tail
        if explicit_order_date and not date_key:
            params['_unconsumed_order_condition'] = '발주일자'
        params["order_date"] = datetime.strptime(date_key, '%Y%m%d').date().isoformat() if date_key else (today or kst_today()).isoformat()
        for key in ('frequency_grade', 'profit_grade', 'contribution_grade'):
            labels = '|'.join(re.escape(label) for label in filter_labels(ORDER_CALCULATION, key))
            if grade := re.search(rf'(?<!\w)(?:{labels})\s*[:=]?\s*(\S+)', condition_text):
                value = grade[1].upper()
                valid = 'ABCDEFX'
                if len(value) == 1 and value in valid:
                    params[key] = value
                else:
                    params['_unconsumed_order_condition'] = grade[0]
        params.update(calculation_params)
        params.update(query_mode=mode, only_needed=mode == "발주해당자료만")
        from app.services.order_calculation_service import apply_application_defaults
        resolved["params"] = apply_application_defaults(params)
        return finalize(resolved)

    matched = match_action_in_text(text)
    if matched is None:
        return None
    feature, action_spec = matched
    raw = re.sub(r"\s+", " ", _clean(text))
    bound_period = {}
    if feature.table_key in ("rddbc070", "rddbc230"):
        raw, bound_period = _price_period_params(raw, feature, action_spec.mode, today or kst_today())
        if bound_period.get("_unsupported_period_role"):
            return {"action": action_spec.action, "params": bound_period}
    if feature.table_key == "rddbc230":
        return finalize(_resolve_rddbc230_nlq(raw, feature, action_spec))
    if feature.table_key == "rddbc170_rddbc180":
        return finalize(_resolve_order_nlq(raw, feature, action_spec, today=today or kst_today()))
    if feature.table_key != "rddbc070":
        return None

    params: dict[str, Any] = {"mode": action_spec.mode, "_display_context": "chat"}

    labels = lambda key: filter_labels(feature, key)
    entity_raw = strip_product_di_semantic_terms(strip_product_prescription_semantic_terms(raw))
    params.update(_extract_registered_roles(entity_raw, feature, (("ven_cd", "ven_nm"),)))
    physic_cd = _extract_code(raw, labels("physic_cd"))
    physic_nm = _extract_name(entity_raw, labels("physic_nm"))
    product_di_nm = _extract_name(raw, labels("product_di_nm"))
    product_prescription_semantic = (
        "" if product_di_nm else extract_product_prescription_semantic(raw)
    )
    product_di_semantic_group = (
        "" if product_di_nm else extract_product_di_semantic_group(raw)
    )
    if (
        not physic_cd
        and not physic_nm
        and not product_prescription_semantic
        and not product_di_semantic_group
    ):
        explicit_labels = tuple(
            dict.fromkeys(
                label
                for filter_spec in feature.filters
                for label in (filter_spec.label, *filter_spec.aliases)
            )
        )
        physic_nm = _extract_unlabeled_product_prefix(
            entity_raw,
            explicit_labels=explicit_labels,
        )
        # Keep the legacy parser projection for compatibility, but mark the
        # value as tentative.  The production router must resolve an unlabeled
        # R070 subject against cost-application vendor, manufacturer, and
        # product authority instead of assuming that every name is a product.
        if physic_nm:
            params["_registered_unlabeled_entity"] = physic_nm

    if physic_cd:
        params["physic_cd"] = physic_cd
    if physic_nm and physic_nm != physic_cd:
        params["physic_nm"] = physic_nm
    if product_di_nm:
        params["product_di_nm"] = product_di_nm
    if product_prescription_semantic:
        params["product_prescription_semantic"] = product_prescription_semantic
    if product_di_semantic_group:
        params["product_di_semantic_group"] = product_di_semantic_group

    for key in ("insu_cd", "barcode"):
        value = _extract_code(raw, labels(key))
        if value:
            params[key] = value
    params.update(_manufacturer_filter(entity_raw, feature))
    for key in (
        "product_keyword", "product_group_nm",
        "product_class_nm", "product_add_user_nm", "product_mod_user_nm",
    ):
        value = _extract_name(entity_raw, labels(key))
        if value:
            params[key] = value
    price_match = re.search(
        r"(?:제품마스터\s*단가|제품단가)\s*[:=]?\s*([0-9,]+(?:\.\d+)?(?:\s*(?:~|-)\s*[0-9,]+(?:\.\d+)?)?)",
        raw,
    )
    if price_match:
        params["product_unit_price"] = _clean(price_match.group(1))
    if any(label in raw for label in labels("product_only_use")):
        params["product_only_use"] = True

    final_from, final_to = _extract_date_range(raw, labels("product_final_price_date"))
    if final_from:
        params["product_final_price_date"] = (
            final_from if final_from == final_to else f"{final_from}~{final_to}"
        )
    for prefix, from_key, to_key in (
        ("product_add_date", "product_add_date_from", "product_add_date_to"),
        ("product_mod_date", "product_mod_date_from", "product_mod_date_to"),
    ):
        date_labels = tuple(dict.fromkeys((*labels(from_key), *labels(to_key))))
        value_from, value_to = _extract_date_range(raw, date_labels)
        if value_from:
            params[from_key] = value_from
            params[to_key] = value_to

    period_from, period_to = _extract_explicit_contract_period(
        raw,
        infer_calendar_period=action_spec.mode == "history",
    )
    if period_from:
        params["date_from"] = period_from
        params["date_to"] = period_to

    as_of_match = re.search(
        r"기준일\s*[:=]?\s*((?:19|20)\d{2}[-./]?\d{2}[-./]?\d{2})",
        raw,
    )
    if as_of_match:
        params["as_of"] = _yyyymmdd(as_of_match.group(1))
    elif action_spec.mode == "current":
        params["as_of"] = (today or date.today()).strftime("%Y%m%d")

    top_match = re.search(r"(?:TOP|조회건수)\s*(\d{1,6})", raw, flags=re.IGNORECASE)
    if top_match:
        params["display_top"] = int(top_match.group(1))

    params.update(bound_period)
    return finalize({"action": action_spec.action, "params": params})
