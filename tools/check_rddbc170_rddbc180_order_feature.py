from __future__ import annotations

from datetime import date
import logging
from pathlib import Path
import sys
from unittest.mock import patch

import pandas as pd


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services import order_calculation_service


def _fixture() -> pd.DataFrame:
    base = {
        "발주일자": "20260907", "발주거래처코드": "00007", "발주거래처명": "삼진",
        "발주순번": 1, "상세순번": 1, "납기일자": "20260910", "제품코드": "00001",
        "제품명": "테스트", "단가적용처코드": "00008", "단가적용처명": "단가처",
        "재고적용처코드": "00009", "재고적용처명": "재고처", "재고위치코드": "00001",
        "재고위치명": "본사", "단가": 100.0, "발주수량": 10.0, "할증수량": 1.0,
        "입고수량": 0.0, "미입고수량": 11.0, "발주상태코드": "1", "발주상태명": "발주",
        "발주담당자코드": "00010", "발주담당자명": "담당", "예상매출처코드": "00011",
        "예상매출처명": "예상", "실납처코드": "00012", "실납처명": "실납",
    }
    invalid = dict(base)
    invalid.update({"발주일자": "30140905", "상세순번": 2, "발주상태코드": "9", "미입고수량": None})
    zero = dict(base)
    zero.update({"상세순번": 3, "발주수량": 0.0, "할증수량": 0.0, "미입고수량": 0.0})
    negative = dict(base)
    negative.update({"상세순번": 4, "발주수량": -2.0, "할증수량": 0.0, "미입고수량": -2.0})
    return pd.DataFrame([base, invalid, zero, negative])


def main() -> int:
    failures: list[str] = []
    from app.services import rddbc170_rddbc180_order_service as service
    from app.services.business_calendar_service import RecentBusinessDaysResult
    from app.services.erp_table_nlq import resolve_registered_erp_table_nlq
    from app.services.io_nlq import (
        apply_nlq_default_period_policy,
        resolve_io_nlq,
        resolve_unlabeled_io_entity_condition,
    )
    from app.services.ssai_permission_policy import get_required_permission
    from app.sims.meta.erp_table_feature_registry import (
        get_action_spec, menu_actions, registry_completeness_errors, resolve_dotted_callable,
    )
    from app.sims.nlq.nlq_router import _ensure_io_summary_meta, _try_handle_io_nlq
    from app.sims.views.rddbc_io_order_views import _merge_filter_params
    from app.sims.views.rddbc_io_shared import _maybe_to_numeric
    from app.ui.sims_table_display import _numeric_display_kind
    from app.ui.current_table_followups.action_dispatcher import handle_current_table_followup_by_action

    if registry_completeness_errors():
        failures.append(f"registry incomplete: {registry_completeness_errors()}")
    for action_name in ("발주조회", "입고예정조회"):
        registered = get_action_spec(action_name)
        if not registered or registered[0].table_key != "rddbc170_rddbc180":
            failures.append(f"action registration missing: {action_name}")
            continue
        feature, action = registered
        if feature.primary_key != ("Rd18_Or_YyMmDd", "Rd18_OrVen_Cd", "Rd18_Or_Seq", "Rd18_Orsub_Seq"):
            failures.append(f"detail grain changed: {feature.primary_key}")
        if feature.required_permission != "IO_READ" or get_required_permission(action=action_name) != "IO_READ":
            failures.append(f"permission mismatch: {action_name}")
        for target in (action.service_function, action.export_function, action.view_function):
            try:
                resolve_dotted_callable(target)
            except Exception as exc:
                failures.append(f"callable failed: {target}: {type(exc).__name__}")
    menu = menu_actions(business_group="재고관리", target="발주")
    if menu != ("발주조회", "입고예정조회", "발주·입고 비교"):
        failures.append(f"menu mismatch: {menu}")

    monday = date(2026, 9, 7)
    business_dates = ("20260907", "20260904", "20260903", "20260902")

    merged_filters = _merge_filter_params(
        {"maker_nm": "삼진"},
        {"order_vendor_nm": "종근당주식회사"},
    )
    normalized_filters = service.normalize_order_params(
        {
            **merged_filters,
            "date_from": "20260808",
            "date_to": "20260907",
        },
        mode="order",
    )
    filter_clauses, filter_values = service._filters(normalized_filters, mode="order")
    filter_sql = " ".join(filter_clauses)
    if "PMV.Rd03_Ven_Nm LIKE ?" not in filter_sql or "%삼진%" not in filter_values:
        failures.append("Panel maker_nm did not bind to the product-maker PMV alias")
    if "OV.Rd03_Ven_Nm LIKE ?" not in filter_sql or "%종근당주식회사%" not in filter_values:
        failures.append("Panel order_vendor_nm did not bind independently to the OV alias")
    staff_filters = service.normalize_order_params(
        {"date_from": "20260901", "date_to": "20260930", "order_staff_nm": "김", "pharma_staff_nm": "이"},
        mode="order",
    )
    staff_sql = " ".join(service._filters(staff_filters, mode="order")[0])
    if "H.Rd17_DamDang" not in staff_sql or "StaffProduct.Rd04_Ven_Cd" not in staff_sql:
        failures.append("order/pharma staff authorities are not independently bound")

    price_history_filters = service.normalize_order_params(
        {
            "date_from": "20250925", "date_to": "20260925",
            "cost_apply_cd": "00007", "_order_price_history": True,
            "status_codes": ("1", "2", "3"),
        },
        mode="order",
    )
    price_history_sql, price_history_values = service._filters(price_history_filters, mode="order")
    if "D.Rd18_Or_Di IN (?,?,?)" not in " ".join(price_history_sql) or not all(
        status in price_history_values for status in ("1", "2", "3")
    ):
        failures.append("order-calculation price history did not retain normal-order status filtering")
    ordinary_order_sql = " ".join(service._filters(normalized_filters, mode="order")[0])
    if "D.Rd18_Or_Di IN" in ordinary_order_sql:
        failures.append("price-history status filtering leaked into ordinary order lookup")
    if price_history_filters.get("date_from") != "20250925":
        failures.append("one-year price-history window contract is not bound")
    minimal_price_history = service.normalize_order_params(
        {
            "date_from": "20260625", "date_to": "20260925", "cost_apply_cd": "00007",
            "_order_price_history": True, "_order_price_history_minimal": True,
            "order_price_product_code_list": tuple(f"{index:05d}" for index in range(1621)),
        },
        mode="order",
    )
    minimal_price_sql, minimal_price_values = service._filters(minimal_price_history, mode="order")
    minimal_query = service.get_order_df
    if (
        "D.Rd18_Physic_Cd IN" in " ".join(minimal_price_sql)
        or len(minimal_price_values) != 6
        or not all(value in minimal_price_values for value in ("20260625", "20260925", "00007"))
    ):
        failures.append("minimal order-price history leaked a product-code payload")
    with patch.object(service, "execute_bound_select", return_value=pd.DataFrame()) as minimal_select:
        minimal_query(minimal_price_history, mode="order")
    minimal_sql = minimal_select.call_args.args[0]
    forbidden_joins = ("Rddbc040", "Rddbc030", "Rddbc010", "Rddbc060")
    required_columns = ("[발주일자]", "[제품코드]", "[단가적용처코드]", "[단가]", "[발주상태코드]", "[발주거래처코드]", "[발주순번]", "[상세순번]")
    if (
        any(token in minimal_sql for token in forbidden_joins)
        or not all(token in minimal_sql for token in required_columns)
        or "ROW_NUMBER() OVER" not in minimal_sql
        or "D.Rd18_Unit_Cost > 0" not in minimal_sql
    ):
        failures.append("minimal order-price history projection/join contract changed")

    bounded_price_history = service.normalize_order_params(
        {
            "date_from": "20260625", "date_to": "20260925", "cost_apply_cd": "00007",
            "_order_price_history": True, "_order_price_history_minimal": True,
            "order_price_product_code_list": ("00001", "00002", "00003"),
        },
        mode="order",
    )
    bounded_clauses, bounded_values = service._filters(bounded_price_history, mode="order")
    if (
        "D.Rd18_Physic_Cd IN (?,?,?)" not in " ".join(bounded_clauses)
        or bounded_values[-3:] != ["00001", "00002", "00003"]
    ):
        failures.append("bounded order-price fallback scope was not pushed to R180")

    unit_history = service.normalize_order_params(
        {
            "date_from": "20260825", "date_to": "20260925",
            "cost_apply_cd": "50002", "stock_apply_cd": "50001",
            "stock_cd_list": ("00001", "00008", "00013"),
            "include_blank_stock_cd": True,
            "_order_unit_history_minimal": True,
        },
        mode="order",
    )
    scoped_unit_params = order_calculation_service.build_order_unit_history_params(
        {
            "policy_date": "20260927", "order_staff_nm": "윤상민", "pharma_staff_nm": "한승현",
            "cost_apply_cd": "50002", "stock_apply_cd": "50001",
        },
        reference=date(2026, 9, 27),
    )
    if scoped_unit_params.get("order_staff_nm") or scoped_unit_params.get("pharma_staff_nm"):
        failures.append("order-unit authority retained requesting staff scope")
    with patch.object(service, "execute_bound_select", return_value=pd.DataFrame()) as unit_select:
        service.get_order_df(unit_history, mode="order")
    unit_sql, unit_values = unit_select.call_args.args
    unit_required_columns = (
        "AS [발주일자]", "AS [발주거래처코드]", "AS [제품코드]", "AS [발주수량]",
        "AS [발주순번]", "AS [상세순번]",
    )
    if (
        any(token in unit_sql for token in ("Rddbc040", "Rddbc030", "Rddbc060"))
        or "Rddbc010" not in unit_sql
        or not all(token in unit_sql for token in unit_required_columns)
        or "D.Rd18_Cost_Apply_Cd = ?" not in unit_sql
        or "D.Rd18_Stock_Apply_Cd = ?" not in unit_sql
        or "NULLIF(LTRIM(RTRIM(D.Rd18_Stock_Cd)), '') IS NULL" not in unit_sql
        or unit_values[:3] != ["00001", "00008", "00013"]
        or unit_values[3:5] != ["20260825", "20260925"]
        or unit_values[5:8] != ["1", "2", "3"]
        or unit_values[8:10] != ["50002", "50001"]
    ):
        failures.append("order-unit minimal R170/R180 projection/filter contract changed")

    from app.services.order_calculation_contract import infer_order_unit
    from app.services.order_calculation_service import _history_index, _latest_order_prices_by_windows

    captured_unit = pd.DataFrame(
        [
            {"제품코드": "P1", "발주거래처코드": "V1", "발주일자": day, "발주수량": quantity,
             "발주순번": index, "상세순번": 1, "제품명": "표시용", "발주거래처명": "표시용"}
            for index, (day, quantity) in enumerate(
                (("20260920", 10), ("20260918", 20), ("20260916", 10), ("20260914", 30)), start=1
            )
        ]
    )
    captured_unit_minimal = captured_unit[
        ["제품코드", "발주거래처코드", "발주일자", "발주수량", "발주순번", "상세순번"]
    ].copy()
    old_unit = infer_order_unit(_history_index(captured_unit)[("P1", "V1")])
    candidate_unit = infer_order_unit(_history_index(captured_unit_minimal)[("P1", "V1")])
    if old_unit != candidate_unit:
        failures.append(f"captured-source order-unit equality changed: old={old_unit} candidate={candidate_unit}")

    captured_prices = pd.DataFrame(
        [
            {"제품코드": "P1", "단가적용처코드": "50002", "발주일자": "20260920", "발주거래처코드": "V1", "발주순번": 1, "상세순번": 1, "단가": 100, "발주상태코드": "1"},
            {"제품코드": "P1", "단가적용처코드": "50002", "발주일자": "20260910", "발주거래처코드": "V1", "발주순번": 2, "상세순번": 1, "단가": 90, "발주상태코드": "2"},
            {"제품코드": "P2", "단가적용처코드": "50002", "발주일자": "20260921", "발주거래처코드": "V2", "발주순번": 3, "상세순번": 1, "단가": 0, "발주상태코드": "1"},
            {"제품코드": "P2", "단가적용처코드": "50002", "발주일자": "20260201", "발주거래처코드": "V2", "발주순번": 4, "상세순번": 1, "단가": 80, "발주상태코드": "3"},
            {"제품코드": "OTHER", "단가적용처코드": "50002", "발주일자": "20260922", "발주거래처코드": "V3", "발주순번": 5, "상세순번": 1, "단가": 999, "발주상태코드": "1"},
        ]
    )
    target_codes = {"P1", "P2"}
    old_price_maps = _latest_order_prices_by_windows(
        captured_prices, reference=date(2026, 9, 25), months=(3, 12),
    )
    candidate_price_maps = _latest_order_prices_by_windows(
        captured_prices.loc[captured_prices["제품코드"].isin(target_codes)].copy(),
        reference=date(2026, 9, 25), months=(3, 12),
    )
    for months in (3, 12):
        expected = {key: value for key, value in old_price_maps[months].items() if key[0] in target_codes}
        if expected != candidate_price_maps[months]:
            failures.append(
                f"captured-source order-price {months}m equality changed: "
                f"old={expected} candidate={candidate_price_maps[months]}"
            )

    for column, value in (("발주순번", 16.0), ("상세순번", 1.0)):
        normalized_identifier = _maybe_to_numeric(pd.Series([value]), column).iloc[0]
        if int(normalized_identifier) != int(value) or _numeric_display_kind(column) != "int":
            failures.append(f"integer identifier display contract failed: {column}")

    nlq_cases = (
        ("최근 발주내역 조회", "발주조회", {}),
        ("최근 발주 조회", "발주조회", {}),
        ("오늘 발주 조회", "발주조회", {"date_from": "20260907", "date_to": "20260907"}),
        ("이번주 발주 조회", "발주조회", {"date_from": "20260907", "date_to": "20260907"}),
        ("삼진 발주내역 조회", "발주조회", {"order_vendor_nm": "삼진"}),
        ("제품 아모틴 발주 조회", "발주조회", {"physic_nm": "아모틴"}),
        ("아라바정 제품 발주 조회", "발주조회", {"physic_nm": "아라바정"}),
        ("어제 발주 조회", "발주조회", {"date_from": "20260906", "date_to": "20260906"}),
        ("입고중 발주 조회", "발주조회", {"status_code": "2"}),
        ("입고중 발주조회", "발주조회", {"status_code": "2"}),
        ("발주상태 입고중 조회", "발주조회", {"status_code": "2"}),
        ("미입고 발주 조회", "발주조회", {"has_outstanding": True}),
        ("단가적용처 50002 발주 조회", "발주조회", {"cost_apply_cd": "50002"}),
        ("재고적용처 50001 발주 조회", "발주조회", {"stock_apply_cd": "50001"}),
        ("9월 동구바이오 발주 조회", "발주조회", {"date_from": "20260901", "date_to": "20260930", "order_vendor_nm": "동구바이오"}),
        ("발주조회 202609", "발주조회", {"date_from": "20260901", "date_to": "20260930"}),
        ("발주조회 2026년 9월", "발주조회", {"date_from": "20260901", "date_to": "20260930"}),
        ("발주조회 오늘", "발주조회", {"date_from": "20260907", "date_to": "20260907"}),
        ("발주담당자 김 발주조회", "발주조회", {"order_staff_nm": "김"}),
        ("제약담당자 김 발주조회", "발주조회", {"pharma_staff_nm": "김"}),
        ("발주담당자 202609 발주조회", "발주조회", {"order_staff_nm": "202609"}),
        ("종근당 전문약 발주 조회", "발주조회", {"order_vendor_nm": "종근당", "product_prescription_semantic": "prescription"}),
        ("9월 종근당 전문약 발주 조회", "발주조회", {"date_from": "20260901", "date_to": "20260930", "order_vendor_nm": "종근당", "product_prescription_semantic": "prescription"}),
        ("단가적용처 한미 발주 조회", "발주조회", {"cost_apply_nm": "한미"}),
        ("재고적용처 한미 입고예정 조회", "입고예정조회", {"stock_apply_nm": "한미"}),
        ("입고예정", "입고예정조회", {}),
        ("입고 예정", "입고예정조회", {}),
        ("입고예정 조회", "입고예정조회", {}),
        ("입고 예정 조회", "입고예정조회", {}),
        ("입고예정자료 조회", "입고예정조회", {}),
        ("입고예정자료조회", "입고예정조회", {}),
        ("입고예정 자료 조회", "입고예정조회", {}),
        ("전문약 입고예정", "입고예정조회", {"product_prescription_semantic": "prescription"}),
        ("일반약 입고예정", "입고예정조회", {"product_prescription_semantic": "otc"}),
        ("ETC 입고예정", "입고예정조회", {"product_prescription_semantic": "prescription"}),
        ("OTC 입고예정", "입고예정조회", {"product_prescription_semantic": "otc"}),
        ("전문의약품 입고예정", "입고예정조회", {"product_prescription_semantic": "prescription"}),
        ("일반의약품 입고예정", "입고예정조회", {"product_prescription_semantic": "otc"}),
        ("삼진 입고예정 조회", "입고예정조회", {}),
        ("입고중 제품 조회", "입고예정조회", {"status_code": "2"}),
    )
    for text, expected_action, expected_params in nlq_cases:
        parsed = resolve_registered_erp_table_nlq(text, today=monday)
        if not parsed or parsed.get("action") != expected_action:
            failures.append(f"NLQ action mismatch: {text!r} -> {parsed}")
            continue
        for key, value in expected_params.items():
            resolved_value = parsed.get("params", {}).get(key)
            if key == "order_vendor_nm" and not resolved_value:
                resolved_value = parsed.get("params", {}).get("_registered_unlabeled_entity")
            if resolved_value != value:
                failures.append(f"NLQ filter mismatch: {text!r}/{key} -> {parsed}")
        if text == "발주조회 202609" and any(
            parsed.get("params", {}).get(key) for key in ("order_staff_nm", "pharma_staff_nm", "_registered_unlabeled_entity")
        ):
            failures.append(f"YYYYMM leaked into a non-period filter: {parsed}")
        if text in {
            "어제 발주 조회", "입고중 발주조회", "발주상태 입고중 조회",
            "단가적용처 50002 발주 조회", "재고적용처 50001 발주 조회",
            "입고예정", "입고 예정", "입고예정 조회", "입고 예정 조회",
            "입고예정자료 조회", "입고예정자료조회", "입고예정 자료 조회",
        } and parsed.get("params", {}).get("order_vendor_nm"):
            failures.append(f"consumed syntax leaked into order vendor: {text!r} -> {parsed}")

    explicit_order_period_cases = (
        ("제품코드 38941 2026 발주조회", "20260101", "20261231", "202601", "202612", "38941"),
        ("제품코드 38941 2026년 발주조회", "20260101", "20261231", "202601", "202612", "38941"),
        ("2026년 제품코드 38941 발주조회", "20260101", "20261231", "202601", "202612", "38941"),
        ("제품코드 38941 2026년 1월 발주조회", "20260101", "20260131", "202601", "202601", "38941"),
        ("제품코드 38941 2026-01-01부터 2026-06-30까지 발주조회", "20260101", "20260630", None, None, "38941"),
    )
    for text, date_from, date_to, month_from, month_to, product_code in explicit_order_period_cases:
        parsed = resolve_registered_erp_table_nlq(text, today=date(2026, 9, 23)) or {}
        parsed_params = dict(parsed.get("params") or {})
        policy_params, policy = apply_nlq_default_period_policy(
            parsed_params, "발주조회", today=date(2026, 9, 23),
        )
        if (
            parsed.get("action") != "발주조회"
            or policy_params.get("physic_cd") != product_code
            or policy_params.get("date_from") != date_from
            or policy_params.get("date_to") != date_to
            or (month_from is not None and policy_params.get("month_from") != month_from)
            or (month_to is not None and policy_params.get("month_to") != month_to)
            or not policy.get("explicit_period_present")
            or policy.get("default_policy") != "explicit_period"
            or policy.get("auto_applied")
        ):
            failures.append(f"explicit product/order period mismatch: {text!r}/{policy_params}/{policy}")

    product_name_period = resolve_registered_erp_table_nlq(
        "타이레놀 2026년 발주조회", today=date(2026, 9, 23),
    ) or {}
    product_name_params, product_name_policy = apply_nlq_default_period_policy(
        dict(product_name_period.get("params") or {}), "발주조회", today=date(2026, 9, 23),
    )
    if (
        product_name_period.get("action") != "발주조회"
        or product_name_params.get("_registered_unlabeled_entity") != "타이레놀"
        or product_name_params.get("date_from") != "20260101"
        or product_name_params.get("date_to") != "20261231"
        or not product_name_policy.get("explicit_period_present")
        or product_name_policy.get("default_policy") != "explicit_period"
    ):
        failures.append(f"product-name explicit order period mismatch: {product_name_params}/{product_name_policy}")

    no_period_order = resolve_registered_erp_table_nlq(
        "제품코드 38941 발주조회", today=date(2026, 9, 23),
    ) or {}
    no_period_params, no_period_policy = apply_nlq_default_period_policy(
        dict(no_period_order.get("params") or {}), "발주조회", today=date(2026, 9, 23),
    )
    if (
        no_period_params.get("physic_cd") != "38941"
        or no_period_params.get("date_from") != "20260824"
        or no_period_params.get("date_to") != "20260923"
        or no_period_policy.get("explicit_period_present")
        or no_period_policy.get("default_policy") != "rolling_1month"
        or not no_period_policy.get("auto_applied")
    ):
        failures.append(f"no-period order rolling-month regression: {no_period_params}/{no_period_policy}")

    expected_period_cases = (
        (
            "발주자료에서 미입고 수량을 기준으로 20260101이후 발주처별 입고예정자료 조회가 가능할까?",
            {"date_from": "20260101", "date_to": "20260907", "has_outstanding": True},
        ),
        (
            "입고예정 조회시 조회조건을 발주기간 : 2026-01-01~2026-09-09 발주상태 발주, 입고중 인건 조회해줘",
            {"date_from": "20260101", "date_to": "20260909", "status_codes": ("1", "2")},
        ),
        ("발주상태 발주 입고예정 조회", {"status_codes": ("1",), "status_code": "1"}),
        ("입고중 입고예정 조회", {"status_codes": ("2",), "status_code": "2"}),
    )
    for text, expected_params in expected_period_cases:
        parsed = resolve_registered_erp_table_nlq(text, today=monday) or {}
        resolved_params = dict(parsed.get("params") or {})
        if parsed.get("action") != "입고예정조회":
            failures.append(f"expected-inbound action mismatch: {text!r} -> {parsed}")
        for key, value in expected_params.items():
            if resolved_params.get(key) != value:
                failures.append(f"expected-inbound period/status mismatch: {text!r}/{key} -> {parsed}")
        if resolved_params.get("order_vendor_nm") or resolved_params.get("_registered_unlabeled_entity"):
            failures.append(f"expected-inbound structural residual became a vendor: {text!r} -> {parsed}")

    vendor_candidate = [{"match_type": "transaction_vendor", "match_code": "00001", "match_value": "하나제약"}]
    product_candidate = [{"match_type": "product", "match_code": "07886", "match_value": "아리바정"}]
    with patch("app.services.io_nlq._lookup_unlabeled_io_entity_candidates", return_value=vendor_candidate):
        vendor_resolution = resolve_unlabeled_io_entity_condition(
            "하나제약 입고예정 조회",
            action="입고예정조회",
            params={"mode": "expected"},
            residual_phrase="하나제약",
        )
    with patch("app.services.io_nlq._lookup_unlabeled_io_entity_candidates", return_value=product_candidate):
        product_resolution = resolve_unlabeled_io_entity_condition(
            "아리바정 입고예정 조회",
            action="입고예정조회",
            params={"mode": "expected"},
            residual_phrase="아리바정",
        )
    with patch("app.services.io_nlq._lookup_unlabeled_io_entity_candidates", return_value=[]):
        partial_resolution = resolve_unlabeled_io_entity_condition(
            "아리바 입고예정 조회", action="입고예정조회",
            params={"mode": "expected"}, residual_phrase="아리바",
        )
    if (
        vendor_resolution.get("params", {}).get("order_vendor_cd") != "00001"
        or vendor_resolution.get("params", {}).get("order_vendor_nm") != "하나제약"
    ):
        failures.append(f"unlabelled expected-inbound vendor role changed: {vendor_resolution}")
    if product_resolution.get("params", {}).get("physic_nm") != "아리바정" or product_resolution.get("params", {}).get("order_vendor_nm"):
        failures.append(f"unlabelled expected-inbound product became a vendor: {product_resolution}")
    if partial_resolution.get("resolved_kind") != "product_name_like" or partial_resolution.get("params", {}).get("physic_nm") != "아리바":
        failures.append(f"unlabelled partial product fallback changed: {partial_resolution}")

    for text in ("입고예정", "입고예정 조회", "입고예정자료 조회", "입고예정자료조회", "입고예정 자료 조회"):
        parsed = resolve_registered_erp_table_nlq(text, today=monday) or {}
        clean_params = {
            key: value
            for key, value in dict(parsed.get("params") or {}).items()
            if key != "_registered_unlabeled_entity"
        }
        period_params, period_policy = apply_nlq_default_period_policy(
            clean_params,
            "입고예정조회",
            today=monday,
        )
        if (
            period_policy.get("default_policy") != "today"
            or period_params.get("date_from") != "20260907"
            or period_params.get("date_to") != "20260907"
        ):
            failures.append(f"expected-inbound no-condition period changed: {text!r}/{period_params}/{period_policy}")

    with patch.object(service, "recent_business_days", return_value=RecentBusinessDaysResult(status="ready", dates=business_dates)):
        auto_expected = service.normalize_order_params(
            {
                "date_from": "20260907",
                "date_to": "20260907",
                "_expected_inbound_auto_period": True,
            },
            mode="expected",
        )
        explicit_expected = service.normalize_order_params(
            {"date_from": "20260101", "date_to": "20260907"},
            mode="expected",
        )
    if auto_expected.get("_expected_inbound_explicit_period") or tuple(auto_expected.get("_business_dates") or ()) != business_dates:
        failures.append(f"auto-applied expected-inbound period became explicit: {auto_expected}")
    if not explicit_expected.get("_expected_inbound_explicit_period") or explicit_expected.get("date_from") != "20260101":
        failures.append(f"explicit expected-inbound period regressed: {explicit_expected}")

    for text in ("입고명세 조회", "오늘 입고명세 조회"):
        parsed = resolve_io_nlq(text, today=monday)
        if not parsed or parsed.get("action") != "입고명세 조회":
            failures.append(f"R110 inbound-detail routing regressed: {text!r} -> {parsed}")

    from app.services.web_search_service import parse_web_search_request

    if parse_web_search_request("최근 발주내역 조회") is not None:
        failures.append("registered order action was intercepted by web-search routing")
    if parse_web_search_request("최근 제약업계 소식") is None:
        failures.append("external freshness request no longer reaches web-search routing")

    yesterday = resolve_registered_erp_table_nlq("어제 발주 조회", today=monday) or {}
    yesterday_params, yesterday_policy = apply_nlq_default_period_policy(
        yesterday.get("params", {}), "발주조회", today=monday,
    )
    if (
        yesterday_params.get("date_from") != "20260906"
        or yesterday_params.get("date_to") != "20260906"
        or yesterday_policy.get("auto_applied")
    ):
        failures.append(f"explicit yesterday period policy failed: {yesterday_params}/{yesterday_policy}")

    vendor_params, vendor_policy = apply_nlq_default_period_policy(
        {"order_vendor_nm": "동구바이오"}, "발주조회", today=monday,
    )
    if (
        vendor_params.get("date_from") != "20260808"
        or vendor_params.get("date_to") != "20260907"
        or vendor_policy.get("policy_reason") != "explicit_condition"
    ):
        failures.append(f"explicit order-vendor period policy failed: {vendor_params}/{vendor_policy}")

    captured: list[tuple[str, list[object]]] = []
    def fake_select(sql: str, params) -> pd.DataFrame:
        captured.append((sql, list(params)))
        source = _fixture()
        if "(D.Rd18_Quantity + D.Rd18_Oquantity) >= 0" in sql:
            source = source[(source["발주수량"] + source["할증수량"]) >= 0]
        return source.reset_index(drop=True)

    ready_calendar = RecentBusinessDaysResult(status="ready", dates=business_dates)
    with patch.dict("os.environ", {"SIMS_CHAT_DISPLAY_MAX_ROWS": "300", "SIMS_IO_QUERY_MAX_ROWS": "100000"}), patch.object(service, "recent_business_days", return_value=ready_calendar), patch.object(service, "execute_bound_select", side_effect=fake_select):
        order = service.get_order_result({"date_from": "20260901", "date_to": "20260907", "stock_cd_list": ["00001"], "_order_stock_scope_resolved": True, "_order_stock_scope_policy": "saved", "_order_saved_stock_cd_list": ["00001"], "_display_context": "chat"})
        expected = service.get_expected_inbound_result({"_today": "20260907", "stock_cd_list": ["00001"], "_order_stock_scope_resolved": True, "_order_stock_scope_policy": "saved", "_order_saved_stock_cd_list": ["00001"], "_display_context": "chat"})
    if len(captured) != 2:
        failures.append(f"one source call per request failed: {len(captured)}")
    for payload in (order, expected):
        meta = payload.get("meta", {})
        if meta.get("source_call_count") != 1 or meta.get("display_top") != 300:
            failures.append(f"source/display provenance mismatch: {meta}")
        df = payload.get("df")
        if not isinstance(df, pd.DataFrame) or df.loc[0, "발주거래처코드"] != "00007":
            failures.append("code leading-zero/full source contract failed")
        if not isinstance(df, pd.DataFrame) or df.loc[1, "발주일자 품질상태"] != "비정상":
            failures.append("invalid date was not fail-closed")
        if not isinstance(df, pd.DataFrame) or (df["발주수량"] + df["할증수량"] < 0).any():
            failures.append("negative return-request row reappeared in full/current-table source")
        if not isinstance(df, pd.DataFrame) or not (df["발주수량"] + df["할증수량"] == 0).any():
            failures.append("zero-quantity order was incorrectly excluded")
        expected_prefix = (
            "조회순번", "발주일자", "발주거래처코드", "발주거래처명",
            "발주순번", "상세순번", "납기일자", "제품코드", "제품명",
        )
        if not isinstance(df, pd.DataFrame) or tuple(df.columns[:len(expected_prefix)]) != expected_prefix:
            failures.append(f"order result column contract changed: {tuple(df.columns[:len(expected_prefix)]) if isinstance(df, pd.DataFrame) else ()}")
    if expected.get("meta", {}).get("business_day_count") != 4:
        failures.append("expected-inbound business-day provenance is not four dates")
    if expected.get("meta", {}).get("business_calendar_authority") != "ssai_common_calendar":
        failures.append("expected-inbound does not identify the SSAI Calendar authority")
    expected_scope = "기준일 2026-09-07 / 최근 4영업일: 2026-09-02, 2026-09-03, 2026-09-04, 2026-09-07 / 발주기간 2026-09-02 ~ 2026-09-07"
    expected_meta = expected.get("meta", {})
    if expected_meta.get("business_dates") != business_dates:
        failures.append(f"expected-inbound business-date provenance changed: {expected_meta}")
    if expected_scope not in str(expected_meta.get("query_summary") or ""):
        failures.append("expected-inbound query summary does not use the authoritative four-date scope")
    if "기준월" in str(expected_meta.get("query_summary") or ""):
        failures.append("expected-inbound query summary leaked a generic basis month")

    with patch.object(service, "recent_business_days", return_value=ready_calendar), patch.object(service, "execute_bound_select", return_value=_fixture().iloc[:1].copy()):
        expected_with_conditions = service._result(
            {
                "_today": "20260907",
                "_business_dates": business_dates,
                "order_vendor_nm": "삼진",
                "physic_nm": "테스트",
                "stock_cd_list": ["00001"], "_order_stock_scope_resolved": True,
                "_order_stock_scope_policy": "saved", "_order_saved_stock_cd_list": ["00001"],
            },
            mode="expected",
            title="입고예정조회",
        )
    expected_with_conditions = _ensure_io_summary_meta(
        expected_with_conditions,
        "입고예정조회",
        {
            "date_from": "20260907",
            "date_to": "20260907",
            "month_from": "202609",
            "month_to": "202609",
            "order_vendor_nm": "삼진",
            "physic_nm": "테스트",
        },
        {"default_policy": "today", "auto_applied": True},
    )
    condition_summary = str(expected_with_conditions.get("meta", {}).get("query_summary") or "")
    if expected_scope not in condition_summary or "발주처 삼진" not in condition_summary or "제품 테스트" not in condition_summary:
        failures.append(f"expected-inbound condition summary lost Calendar/vendor/product scope: {condition_summary}")
    if "기간 2026-09-07" in condition_summary or "기준월 2026-09" in condition_summary or "오늘 자동적용" in condition_summary:
        failures.append(f"expected-inbound condition summary leaked generic period metadata: {condition_summary}")

    with patch.object(service, "recent_business_days", return_value=ready_calendar), patch.object(service, "execute_bound_select", return_value=pd.DataFrame()):
        expected_empty = service.get_expected_inbound_result(
            {"_today": "20260907", "order_vendor_nm": "삼진", "physic_nm": "테스트", "stock_cd_list": ["00001"], "_order_stock_scope_resolved": True, "_order_stock_scope_policy": "saved", "_order_saved_stock_cd_list": ["00001"]}
        )
    empty_summary = str(expected_empty.get("meta", {}).get("query_summary") or "")
    if (
        expected_empty.get("meta", {}).get("result_status") != "no_data"
        or expected_scope not in empty_summary
        or "발주처 삼진" not in empty_summary
        or "제품 테스트" not in empty_summary
    ):
        failures.append(f"expected-inbound empty result lost Calendar query summary: {expected_empty.get('meta')}")

    pushed: list[dict] = []
    notices: list[dict] = []
    calls_before_followup = len(captured)
    order_source = order.get("df")
    numeric_named = order_source.iloc[[0]].copy()
    numeric_named["발주거래처명"] = "123상사"
    mixed_order_source = pd.concat([numeric_named, order_source], ignore_index=True)
    handled = handle_current_table_followup_by_action(
        df=mixed_order_source,
        query="현재표 발주거래처명 삼진 보여줘 TOP 1",
        top_n=1,
        table_key="sims_order_gate",
        source_action="발주조회",
        helpers={
            "find_col": lambda df, exact=(), include_any=(), exclude_any=(): next(
                (column for column in df.columns if column in exact or (any(token in str(column) for token in include_any) and not any(token in str(column) for token in exclude_any))),
                "",
            ),
            "push_table": lambda **kwargs: pushed.append(kwargs) or True,
            "push_notice": lambda **kwargs: notices.append(kwargs) or True,
        },
        log=logging.getLogger("order.gate"),
        source_meta=order.get("meta"),
    )
    if not handled or not pushed or len(pushed[-1].get("df", [])) != 1:
        failures.append(f"current-table literal/TOP source reuse failed: handled={handled}, pushes={len(pushed)}, rows={len(pushed[-1].get('df', [])) if pushed else 0}, notices={notices}")
    elif (
        "삼진" not in str(pushed[-1]["df"].iloc[0]["발주거래처명"])
        or not pd.api.types.is_object_dtype(pushed[-1]["df"]["발주거래처명"])
        or pushed[-1].get("extra_meta", {}).get("filter_column") != "발주거래처명"
    ):
        failures.append("current-table text filter/TOP lost literal supplier name or string dtype")
    if len(captured) != calls_before_followup:
        failures.append("current-table follow-up re-queried the DB source")

    group_pushed: list[dict] = []
    group_calls_before_followup = len(captured)
    for group_query, expected_title, expected_columns in (
        (
            "현재표 발주담당자별 집계",
            "현재표 발주담당자별 집계",
            ("순번", "발주담당자", "제품수", "행수", "전체 제품 대비 포함 비율", "발주수량", "할증수량", "입고수량", "미입고수량"),
        ),
        (
            "현재표 재고적용처별 집계",
            "현재표 재고적용처별 집계",
            ("순번", "재고적용처코드", "재고적용처", "제품수", "행수", "전체 제품 대비 포함 비율", "발주수량", "할증수량", "입고수량", "미입고수량"),
        ),
    ):
        group_handled = handle_current_table_followup_by_action(
            df=order.get("df"),
            query=group_query,
            top_n=20,
            table_key="sims_order_group_gate",
            source_action="발주조회",
            helpers={
                "find_col": lambda df, exact=(), include_any=(), exclude_any=(): next(
                    (column for column in df.columns if column in exact or (any(token in str(column) for token in include_any) and not any(token in str(column) for token in exclude_any))),
                    "",
                ),
                "push_table": lambda **kwargs: group_pushed.append(kwargs) or True,
                "push_notice": lambda **_kwargs: False,
            },
            log=logging.getLogger("order.group.gate"),
            source_meta=order.get("meta"),
        )
        payload = group_pushed[-1] if group_pushed else {}
        result_df = payload.get("df")
        if (
            not group_handled
            or payload.get("title") != expected_title
            or not isinstance(result_df, pd.DataFrame)
            or tuple(result_df.columns) != expected_columns
            or any("코드" in column or column.endswith("명") for column in result_df.columns if column not in {"재고적용처코드", "재고적용처"})
        ):
            failures.append(f"current-table group contract failed: {group_query!r} -> {payload!r}")
    if len(captured) != group_calls_before_followup:
        failures.append("current-table group follow-up re-queried the DB source")

    generic_group_df = pd.DataFrame([
        {"제품코드": "00001", "영업사원명": "김영업", "품목기여등급": "A", "제조사명": "한미", "매출금액": 100},
        {"제품코드": "00002", "영업사원명": "김영업", "품목기여등급": "B", "제조사명": "한미", "매출금액": 200},
        {"제품코드": "00003", "영업사원명": "이영업", "품목기여등급": "A", "제조사명": "유한", "매출금액": 50},
    ])
    for group_query in ("현재표 영업사원명별 집계", "현재표 품목기여등급별 집계", "현재표 제조사명별 집계"):
        generic_pushed: list[dict] = []
        generic_handled = handle_current_table_followup_by_action(
            df=generic_group_df,
            query=group_query,
            top_n=20,
            table_key="sims_generic_group_gate",
            source_action="테스트 현재표",
            helpers={
                "find_col": lambda df, exact=(), include_any=(), exclude_any=(): next(
                    (column for column in df.columns if column in exact or (any(token in str(column) for token in include_any) and not any(token in str(column) for token in exclude_any))),
                    "",
                ),
                "push_table": lambda **kwargs: generic_pushed.append(kwargs) or True,
                "push_notice": lambda **_kwargs: False,
            },
            log=logging.getLogger("generic.group.gate"),
            source_meta={"result_status": "success"},
        )
        generic_result = generic_pushed[-1].get("df") if generic_pushed else None
        if (
            not generic_handled
            or not isinstance(generic_result, pd.DataFrame)
            or "매출금액" not in generic_result.columns
            or "제품코드" in generic_result.columns
        ):
            failures.append(f"common generic group metric contract failed: {group_query!r} -> {generic_pushed!r}")

    expected_pushed: list[dict] = []
    expected_calls_before_followup = len(captured)
    expected_handled = handle_current_table_followup_by_action(
        df=expected.get("df"),
        query="현재표 발주일자별 보여줘 TOP 1",
        top_n=1,
        table_key="sims_expected_inbound_gate",
        source_action="입고예정조회",
        helpers={
            "find_col": lambda df, exact=(), include_any=(), exclude_any=(): next(
                (column for column in df.columns if column in exact or (any(token in str(column) for token in include_any) and not any(token in str(column) for token in exclude_any))),
                "",
            ),
            "push_table": lambda **kwargs: expected_pushed.append(kwargs) or True,
            "push_notice": lambda **_kwargs: True,
        },
        log=logging.getLogger("expected-inbound.gate"),
        source_meta=expected.get("meta"),
    )
    if not expected_handled or not expected_pushed or len(expected_pushed[-1].get("df", [])) != 1:
        failures.append("expected-inbound current-table source reuse failed")
    if len(captured) != expected_calls_before_followup:
        failures.append("expected-inbound current-table follow-up re-queried the DB source")
    restored_meta = dict(expected.get("meta") or {})
    if expected_scope not in str(restored_meta.get("query_summary") or ""):
        failures.append("expected-inbound restored metadata lost the Calendar query summary")

    order_sql = " ".join(captured[0][0].split()) if captured else ""
    expected_sql = " ".join(captured[1][0].split()) if len(captured) > 1 else ""
    required = (
        "H.Rd17_Or_YyMmDd = D.Rd18_Or_YyMmDd",
        "H.Rd17_Orven_Cd = D.Rd18_OrVen_Cd",
        "H.Rd17_Or_Seq = D.Rd18_Or_Seq",
        "WHEN '1' THEN D.Rd18_Quantity + D.Rd18_Oquantity",
        "WHEN '2' THEN D.Rd18_Quantity + D.Rd18_Oquantity - D.Rd18_In_Quantity",
        "WHEN '3' THEN 0",
    )
    if any(token not in order_sql for token in required):
        failures.append("join/status formula contract missing")
    normal_order_predicate = "(D.Rd18_Quantity + D.Rd18_Oquantity) >= 0"
    if order_sql.count(normal_order_predicate) != 1 or expected_sql.count(normal_order_predicate) != 1:
        failures.append("shared normal-order source predicate missing or duplicated")
    if order_sql.count(" AS PV ") != 1 or order_sql.count(" AS PMV ") != 1:
        failures.append("vendor/product enrichment aliases are not unique")
    forbidden = ("DISTINCT", "GROUP BY", "ROW_NUMBER(", "RD17_IO_GU <> '190'", "GREATEST(", "ABS(")
    if any(token in order_sql.upper() for token in forbidden):
        failures.append("grain/filter/clamp contract violated")
    if any(fragment not in expected_sql for fragment in ("D.Rd18_Or_Di IN ('1', '2')", "H.Rd17_Or_YyMmDd >= ?", "H.Rd17_Or_YyMmDd <= ?")):
        failures.append("expected-inbound status/business-day filter missing")
    if captured and list(captured[1][1][1:3]) != [min(business_dates), "20260907"]:
        failures.append("expected-inbound SQL did not bind the SSAI Calendar date bounds")
    expected_where = expected_sql.rsplit("WHERE", 1)[-1]
    if "Rd17_Put_YyMmDd" in expected_where:
        failures.append("due date controls expected-inbound membership")
    if "dbo.WB_Holiday" in expected_sql:
        failures.append("ERP expected-inbound SQL still references dbo.WB_Holiday")

    explicit_calls: list[tuple[str, list[object]]] = []
    with patch.object(service, "execute_bound_select", side_effect=lambda sql, params: explicit_calls.append((sql, list(params))) or _fixture().iloc[:1].copy()):
        explicit_expected = service.get_expected_inbound_result({
            "date_from": "20260101", "date_to": "20260909", "status_codes": ("1", "2"),
            "stock_cd_list": ["00001"], "_order_stock_scope_resolved": True,
        })
    explicit_meta = explicit_expected.get("meta", {})
    explicit_sql = " ".join(explicit_calls[0][0].split()) if explicit_calls else ""
    explicit_params = explicit_calls[0][1] if explicit_calls else []
    if (
        explicit_meta.get("expected_inbound_period_kind") != "explicit_order_period"
        or explicit_meta.get("business_day_count") != 0
        or "발주기간 2026-01-01 ~ 2026-09-09" not in str(explicit_meta.get("query_summary") or "")
        or "H.Rd17_Or_YyMmDd >= ?" not in explicit_sql
        or "H.Rd17_Or_YyMmDd <= ?" not in explicit_sql
        or "H.Rd17_Or_YyMmDd IN (?,?,?,?)" in explicit_sql
        or explicit_params[1:5] != ["1", "2", "20260101", "20260909"]
    ):
        failures.append(f"explicit expected-inbound period/status SQL contract failed: {explicit_meta}/{explicit_sql}/{explicit_params}")

    error_pushes: list[dict] = []
    with patch.object(service, "get_expected_inbound_result", side_effect=RuntimeError("fixture database failure")), patch("app.ui.chat_middleware.push_sims_result_to_chat", side_effect=lambda payload, _action: error_pushes.append(payload) or (payload.get("meta") or {})), patch("app.services.order_stock_location_scope.prepare_order_stock_scope", side_effect=lambda params, **kwargs: ({**params, "stock_cd_list": ["00001"], "_order_stock_scope_resolved": True}, "", [])):
        error_handled = _try_handle_io_nlq(
            "입고예정자료 조회",
            room={}, session_state={}, make_ts=lambda: "2026-09-07T00:00:00+09:00", next_seq=lambda: 1,
            logger=logging.getLogger("expected-inbound.error.gate"),
        )
    error_payload = error_pushes[-1] if error_pushes else {}
    error_meta = dict(error_payload.get("meta") or {})
    error_text = str(error_payload.get("message") or error_payload.get("data") or "")
    if (
        not error_handled
        or error_meta.get("result_status") != "query_error"
        or "자료가 없습니다" in error_text
        or any(token in error_text.lower() for token in ("sql", "traceback", "fixture database failure"))
    ):
        failures.append(f"expected-inbound query-error boundary failed: {error_payload}")

    calendar_cases = {
        "weekday": ("20260907", ("20260907", "20260904", "20260903", "20260902")),
        "holiday": ("20260914", ("20260911", "20260910", "20260909", "20260908")),
        "substitute_holiday": ("20261001", ("20260930", "20260929", "20260928", "20260925")),
        "weekend": ("20260913", ("20260911", "20260910", "20260909", "20260908")),
    }
    for label, (anchor, dates) in calendar_cases.items():
        local_calls: list[tuple[str, list[object]]] = []
        def local_select(sql: str, params) -> pd.DataFrame:
            local_calls.append((sql, list(params)))
            return _fixture().iloc[:1].copy()
        with patch.object(service, "recent_business_days", return_value=RecentBusinessDaysResult(status="ready", dates=dates)), patch.object(service, "execute_bound_select", side_effect=local_select):
            service.get_order_df({"_today": anchor}, mode="expected")
        if len(local_calls) != 1 or list(local_calls[0][1][:2]) != [min(dates), anchor] or "dbo.WB_Holiday" in local_calls[0][0]:
            failures.append(f"{label} calendar bounds were not bound once into ERP SQL")

    unavailable_calls: list[tuple[str, list[object]]] = []
    with patch.object(service, "recent_business_days", return_value=RecentBusinessDaysResult(status="unavailable", reason_code="calendar_year_not_loaded")), patch.object(service, "execute_bound_select", side_effect=lambda sql, params: unavailable_calls.append((sql, list(params)))):
        try:
            service.get_order_df({"_today": "20260907"}, mode="expected")
        except service.BusinessCalendarUnavailableError:
            pass
        else:
            failures.append("unavailable Calendar did not fail closed")
    if unavailable_calls:
        failures.append("unavailable Calendar executed an ERP source query")

    if failures:
        print("R170/R180 focused gate: FAIL")
        for failure in failures:
            print(f"- {failure}")
        return 1
    print("R170/R180 focused gate: PASS")
    print("- registry/menu/permission/grain/raw joins: PASS")
    print("- status/outstanding/no-clamp/four-date business calendar: PASS")
    print("- Panel maker/order-vendor roles and integer identifiers: PASS")
    print("- result order/NLQ/source display/provenance: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
