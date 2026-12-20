# -*- coding: utf-8 -*-
"""Focused in-memory regression for canonical SIMS table history retention."""

from __future__ import annotations

import importlib
import ast
import sys
from pathlib import Path
from unittest.mock import patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def _table(message_id: str, table_key: str, action: str) -> dict:
    return {
        "id": message_id,
        "type": "table",
        "role": "assistant",
        "action": action,
        "title": action,
        "meta": {"kind": "table", "table_key": table_key, "action": action},
    }


def main() -> int:
    chat = importlib.import_module("app.ui.chat_middleware")
    first = _table("message-stock", "sims_stock_a", "현재고 조회")
    second = _table("message-codes", "sims_codes_b", "코드명 검색")
    room = {"history": [first], "messages": [first]}
    state = {
        "__chat_history": [first],
        "sims_tables": {"sims_stock_a": object(), "sims_codes_b": object()},
        "current_room": room,
        "__sims_current_table_source_key": "sims_codes_b",
        "__sims_current_table_source_action": "코드명 검색",
    }

    with patch.object(chat.st, "session_state", state):
        chat._prune_old_sims_table_history(new_table_key="sims_codes_b", new_item=second)

    failures: list[str] = []
    for channel, items in (
        ("session", state["__chat_history"]),
        ("room.history", room["history"]),
        ("room.messages", room["messages"]),
    ):
        keys = [str((item.get("meta") or {}).get("table_key") or "") for item in items if isinstance(item, dict)]
        if "sims_stock_a" not in keys:
            failures.append(f"{channel} lost sims_stock_a: {keys!r}")

    if "sims_stock_a" not in state.get("sims_tables", {}):
        failures.append("display payload for sims_stock_a was pruned")
    if state.get("__sims_current_table_source_key") != "sims_codes_b":
        failures.append("current-table pointer changed")

    download_state = {
        "__ui_rerun_reason_current": "download_prepare",
        "__sims_table_render_path": "history",
        "__sims_download_prepare_table_key": "sims_stock_a",
        "__sims_current_table_source_key": "sims_codes_b",
    }
    with patch.object(chat.st, "session_state", download_state):
        if not chat._should_full_render_sims_table(first, first["meta"]):
            failures.append("download_prepare did not reuse the canonical history table")

    main_source = (PROJECT_ROOT / "app" / "Lmstudio_SSAI_chat_main.py").read_text(encoding="utf-8-sig")
    tree = ast.parse(main_source)
    # Execute the actual panel gate, not one historical spelling of its condition.
    block = next(node.body for node in ast.walk(tree) if isinstance(node, ast.If)
                 and ast.unparse(node.test) == "str(mode).startswith('Panel')")
    start = next(i for i, node in enumerate(block) if isinstance(node, ast.Assign)
                 and any(isinstance(t, ast.Name) and t.id == "should_render" for t in node.targets))
    gate = compile(ast.Module(body=block[start:start + 3], type_ignores=[]), "panel-gate", "exec")
    for action in ("매출처 잔고내역서", "매입처 잔고내역서", "현재고 조회", "입출금 조회"):
        for reason in ("chat_room_change", "download_prepare", "current_table_followup", ""):
            panel_state = {"__ui_rerun_reason_current": reason}
            scope = dict(st=type("UI", (), {"session_state": panel_state})(),
                         selected_now={"action": action}, has_selection=True, panel_active=True,
                         run_flag=False, inner_submit=False, already_rendered_this_run=True)
            exec(gate, scope)
            expected = reason != "chat_room_change"
            if scope["should_render"] != expected:
                failures.append(f"panel gate mismatch: {action}/{reason}")
            scope["panel_active"] = False
            exec(gate, scope)
            if scope["should_render"]:
                failures.append(f"closed panel reopened: {action}/{reason}")

    if failures:
        print("RESULT: FAIL")
        for failure in failures:
            print(f"- {failure}")
        return 1

    print("RESULT: OK")
    print("history retains prior assistant table; current-table remains latest only")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
