"""Focused no-DB contract gate for real SIMS NLQ action-to-handler parameters."""

from __future__ import annotations

import logging
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pandas as pd


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
os.chdir(PROJECT_ROOT)

from contextlib import nullcontext
from tools.io_nlq_fixture import io_session

from app.services.erp_table_nlq import resolve_registered_erp_table_nlq
from app.services.io_nlq import (
    extract_nlq_natural_period,
    resolve_io_nlq,
    resolve_unlabeled_io_entity_condition as production_unlabeled_io_entity_condition,
)
from app.sims.nlq import nlq_router
from app.ui.knowledge_chat_adapter import parse_incomplete_sims_help_request, verified_sims_help_text


FIXED_NOW = datetime(2026, 9, 27, 12, 0, 0)
LOG = logging.getLogger("check_nlq_runtime_intent_contract")


def _payload(params: dict[str, Any]) -> dict[str, Any]:
    frame = pd.DataFrame([{"fixture": "ok"}])
    return {
        "final": True,
        "type": "table",
        "df": frame,
        "df_display": frame,
        "records": frame.to_dict(orient="records"),
        "params": dict(params),
        "meta": {"row_count": 1, "row_count_total": 1, "result_status": "success"},
    }


def _run_router(
    question: str,
    *,
    unresolved_status: str = "resolved",
) -> tuple[bool, list[dict[str, Any]], list[dict[str, Any]]]:
    calls: list[dict[str, Any]] = []
    sent: list[dict[str, Any]] = []

    def service(params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        received = dict(params or kwargs.get("params") or {})
        calls.append(received)
        return _payload(received)

    def push(payload: dict[str, Any], action: str) -> dict[str, Any]:
        sent.append({"action": action, "payload": payload})
        return dict(payload.get("meta") or {})

    def current_stock_entity(_text: str, *, params: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        resolved = dict(params or {})
        resolved.update({"physic_cd": "00301", "physic_nm": "이가탄"})
        return {"status": "resolved", "params": resolved, "resolved_kind": "product"}

    def unlabeled_io_entity(
        _text: str,
        *,
        params: dict[str, Any] | None = None,
        residual_phrase: str = "",
        **_kwargs: Any,
    ) -> dict[str, Any]:
        if str(_kwargs.get("action") or "") != "입고예정조회":
            return production_unlabeled_io_entity_condition(
                _text,
                params=params,
                residual_phrase=residual_phrase,
                **_kwargs,
            )
        resolved = dict(params or {})
        if not residual_phrase:
            return {"status": "resolved", "params": resolved, "resolved_kind": "unchanged"}
        if unresolved_status == "resolved":
            resolved.update({"physic_cd": "00301", "physic_nm": residual_phrase})
            return {"status": "resolved", "params": resolved, "resolved_kind": "product"}
        if unresolved_status == "candidate_required":
            return {
                "status": "candidate_required",
                "params": resolved,
                "resolved_kind": "product",
                "candidates": [{"제품코드": "00301", "제품명": residual_phrase}],
            }
        return {"status": unresolved_status, "params": resolved, "resolved_kind": "product"}

    detail = (resolve_io_nlq(question) or {}).get("action") in {"입고명세 조회", "출고명세 조회"}
    with (
        io_session() if detail else nullcontext(),
        patch.object(nlq_router, "_get_io_detail_full_summary", return_value={}),
        patch("app.services.ssai_analysis_profile_service.load_dashboard_profile", return_value={}),
        patch("app.services.datetime_tool.operating_now", return_value=FIXED_NOW),
        patch("app.services.rddbc110_service.get_rddbc110_result", service),
        patch("app.services.rddbc120_service.get_rddbc120_result", service),
        patch("app.services.product_inventory_service.get_product_inventory_result", service),
        patch("app.services.rddbc170_rddbc180_order_service.get_order_result", service),
        patch("app.services.rddbc170_rddbc180_order_service.get_expected_inbound_result", service),
        patch("app.services.order_stock_location_scope.prepare_order_stock_scope", side_effect=lambda params, **kwargs: ({**params, "stock_cd_list": ["00001"], "_order_stock_scope_resolved": True, "_order_stock_scope_policy": "saved" if kwargs.get("saved_only") else "registered"}, "", [])),
        patch("app.services.io_nlq.resolve_current_stock_entity_condition", current_stock_entity),
        patch("app.services.io_nlq.resolve_unlabeled_io_entity_condition", unlabeled_io_entity),
        patch("app.sims.views.rddbc_io_shared._load_stock_code_options", return_value=[]),
        patch("app.ui.chat_middleware.push_sims_result_to_chat", push),
    ):
        handled = nlq_router._try_handle_io_nlq(
            question,
            room={},
            session_state={},
            make_ts=lambda: "2026-09-27T12:00:00",
            next_seq=lambda: 1,
            logger=LOG,
        )
    return handled, calls, sent


def _assert(name: str, condition: bool, detail: object) -> bool:
    marker = "PASS" if condition else "FAIL"
    print(f"[{marker}] {name}: {detail}")
    return condition


def _handler_case(name: str, question: str, action: str, expected: dict[str, Any]) -> bool:
    parsed = resolve_io_nlq(question)
    handled, calls, sent = _run_router(question)
    received = calls[0] if len(calls) == 1 else {}
    matches = all(received.get(key) == value for key, value in expected.items())
    ok = (
        isinstance(parsed, dict)
        and parsed.get("action") == action
        and handled
        and len(calls) == 1
        and len(sent) == 1
        and sent[0].get("action") == action
        and matches
    )
    return _assert(name, ok, {"parsed": parsed, "handler": received, "sent": len(sent)})


def _resolver_notice_case(name: str, question: str, status: str) -> bool:
    handled, calls, sent = _run_router(question, unresolved_status=status)
    meta = dict(sent[0].get("payload", {}).get("meta") or {}) if len(sent) == 1 else {}
    ok = handled and not calls and len(sent) == 1 and meta.get("entity_resolution_status") == status
    return _assert(name, ok, {"calls": len(calls), "sent": len(sent), "meta": meta})


def main() -> int:
    checks: list[bool] = []
    for question in (
        "미출고현황", "현재 미출고현황", "제품별 미출고현황", "미출고 현황 제품별",
        "제품별 미출고 현황", "미출고현황조회", "미출고현황을 보여줘",
        "미출고현황이 궁금해요", "현재미출고현황",
    ):
        intent = parse_incomplete_sims_help_request(question)
        handled, calls, sent = _run_router(question)
        help_text = verified_sims_help_text(
            intent, allowed_actions={"출고명세 조회"},
        ) if intent else ""
        checks.append(_assert(
            f"unregistered IO status {question}",
            bool(intent and intent.reason == "unregistered_io_status"
                 and resolve_io_nlq(question) is None
                 and nlq_router.resolve_new_sims_nlq_candidate(question) is None
                 and not handled and not calls and not sent
                 and "미출고현황" in help_text and "이번 조회는 실행하지 않았습니다" in help_text
                 and "출고명세 조회" not in help_text
                 and "조건을 선택해 다시 입력" not in help_text),
            {"intent": intent, "calls": len(calls), "candidate": nlq_router.resolve_new_sims_nlq_candidate(question)},
        ))
    for question in ("출고명세", "출고명세 조회", "출고명세 제조사 동제"):
        parsed = resolve_io_nlq(question) or {}
        params = parsed.get("params") or {}
        checks.append(_assert(
            f"registered outbound detail {question}",
            parsed.get("action") == "출고명세 조회"
            and (question != "출고명세 제조사 동제" or params.get("maker_nm") == "동제"),
            parsed,
        ))
    for question in ("미결출고", "미결출고 조회", "미결출고 현황"):
        parsed = resolve_io_nlq(question) or {}
        checks.append(_assert(
            f"existing pending outbound {question}",
            parse_incomplete_sims_help_request(question) is None
            and parsed.get("action") == "출고명세 조회"
            and (parsed.get("params") or {}).get("io_gu_prefix") == "8",
            parsed,
        ))
    for question in ("IMS 일일점검", "IMS 일일점검 재고위치 00001", "SIMS 일일점검 재고위치 00001"):
        action = nlq_router._resolve_dashboard_nlq_action(question)
        candidate = nlq_router.resolve_new_sims_nlq_candidate(question)
        checks.append(_assert(
            f"dashboard invocation {question}",
            action == "SIMS 일일점검" and (candidate or {}).get("action") == "SIMS 일일점검",
            {"action": action, "candidate": candidate},
        ))
    checks.append(_handler_case("이가탄 재고", "이가탄 재고", "현재고 조회", {"physic_nm": "이가탄", "physic_cd": "00301"}))
    checks.append(_handler_case("이가탄 재고현황", "이가탄 재고현황", "현재고 조회", {"physic_nm": "이가탄", "physic_cd": "00301"}))
    checks.append(_handler_case("이가탄 재고수량", "이가탄 재고수량", "현재고 조회", {"physic_nm": "이가탄", "physic_cd": "00301"}))
    checks.append(_handler_case("이가탄 재고 현황 조회", "이가탄 재고 현황 조회", "현재고 조회", {"physic_nm": "이가탄", "physic_cd": "00301"}))
    checks.append(_handler_case("이가탄 재고장", "이가탄 재고장", "제품재고현황 조회", {"nlq_unlabeled_name": "이가탄"}))
    checks.append(_handler_case("이가탄 제품재고장", "이가탄 제품재고장", "제품재고현황 조회", {"nlq_unlabeled_name": "이가탄"}))
    checks.append(_handler_case("이가탄 제품재고현황", "이가탄 제품재고현황", "제품재고현황 조회", {"nlq_unlabeled_name": "이가탄"}))
    checks.append(_handler_case("이가탄 제품 재고 현황", "이가탄 제품 재고 현황", "제품재고현황 조회", {"nlq_unlabeled_name": "이가탄"}))
    checks.append(_handler_case("이가탄 매출", "이가탄 매출", "출고명세 조회", {"nlq_unlabeled_name": "이가탄"}))
    checks.append(_handler_case("이가탄 매출 202609", "이가탄 매출 202609", "출고명세 조회", {"nlq_unlabeled_name": "이가탄", "date_from": "20260901", "date_to": "20260930"}))
    checks.append(_handler_case("메트로 매출", "메트로 매출", "출고명세 조회", {"nlq_unlabeled_name": "메트로"}))
    checks.append(_handler_case("메트로 매출 202609", "메트로 매출 202609", "출고명세 조회", {"nlq_unlabeled_name": "메트로", "date_from": "20260901", "date_to": "20260930"}))
    checks.append(_handler_case("이가탄 입고예정조회", "이가탄 입고예정조회", "입고예정조회", {"physic_nm": "이가탄"}))
    checks.append(_handler_case("이가탄 입고예정 조회", "이가탄 입고예정 조회", "입고예정조회", {"physic_nm": "이가탄"}))
    checks.append(_handler_case("메트로 입고예정조회", "메트로 입고예정조회", "입고예정조회", {"physic_nm": "메트로"}))
    checks.append(_handler_case("바레탄 입고예정조회 202609", "바레탄 입고예정조회 202609", "입고예정조회", {"physic_nm": "바레탄", "date_from": "20260901", "date_to": "20260930", "_expected_inbound_auto_period": False}))
    checks.append(_resolver_notice_case("입고예정 후보 선택", "이가탄 입고예정조회", "candidate_required"))
    checks.append(_resolver_notice_case("입고예정 제품 없음", "이가탄 입고예정조회", "not_found"))
    checks.append(_resolver_notice_case("입고예정 resolver 불가", "이가탄 입고예정조회", "resolution_unavailable"))
    checks.append(_handler_case("제품명 바레탄 입고예정조회 202608~202609", "제품명 바레탄 입고예정조회 202608~202609", "입고예정조회", {"physic_nm": "바레탄", "date_from": "20260801", "date_to": "20260930", "_expected_inbound_auto_period": False}))
    checks.append(_handler_case("일반 입고예정조회", "입고예정조회", "입고예정조회", {"mode": "expected"}))
    checks.append(_handler_case("지난주 입고현황", "지난주 입고현황 조회", "입고명세 조회", {"date_from": "20260914", "date_to": "20260920"}))
    checks.append(_handler_case("발주담당자 김 발주 조회", "발주담당자 김 발주 조회", "발주조회", {"order_staff_nm": "김"}))
    checks.append(_handler_case("발주담당자 김 발주 조회 202609", "발주담당자 김 발주 조회 202609", "발주조회", {"order_staff_nm": "김", "month_from": "202609", "month_to": "202609"}))
    checks.append(_handler_case("제약담당자 이 발주 조회 202609", "제약담당자 이 발주 조회 202609", "발주조회", {"pharma_staff_nm": "이", "month_from": "202609", "month_to": "202609"}))

    last_week = extract_nlq_natural_period("지난주 입고현황 조회", today=FIXED_NOW.date())
    checks.append(_assert("지난주 공통 기간 authority", last_week == {"date_from": "20260914", "date_to": "20260920", "_nlq_period_kind": "previous_calendar_week"}, last_week))
    period_expectations = {
        "오늘": ("20260927", "20260927"),
        "어제": ("20260926", "20260926"),
        "이번주": ("20260921", "20260927"),
        "지난주": ("20260914", "20260920"),
        "이번달": ("202609", "202609"),
        "지난달": ("202608", "202608"),
        "202609": ("202609", "202609"),
    }
    for token, expected in period_expectations.items():
        period = extract_nlq_natural_period(token, today=FIXED_NOW.date())
        actual = (period.get("date_from") or period.get("month_from"), period.get("date_to") or period.get("month_to"))
        checks.append(_assert(f"공통 기간 {token}", actual == expected, period))
    inbound_handled, inbound_calls, _ = _run_router("지난주 입고현황 조회")
    inbound_params = inbound_calls[0] if inbound_handled and len(inbound_calls) == 1 else {}
    checks.append(_assert("지난주 entity 미소비", not inbound_params.get("nlq_unlabeled_name"), inbound_params))
    checks.append(_assert("재고 부족 설명 bypass", all(nlq_router.resolve_new_sims_nlq_candidate(question) is None for question in ("재고 부족 기준이 뭐야?", "재고 부족 산정 기준 알려줘")), "candidate=None"))

    registered = resolve_registered_erp_table_nlq("발주담당자 김 발주 조회 202609", today=FIXED_NOW.date()) or {}
    checks.append(_assert("labelled 기간 경계 parser", (registered.get("params") or {}).get("order_staff_nm") == "김", registered))
    print(f"RESULT: {'PASS' if all(checks) else 'FAIL'} ({sum(checks)}/{len(checks)})")
    return 0 if all(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
