# AGENTS.md

## Project

SSAI / SIMS AI project for pharmaceutical distribution ERP.

Main stack:

- Python
- Streamlit
- MSSQL
- LM Studio OpenAI-compatible API
- Company-specific ERP DB switching
- User-specific chat/storage separation

## Language

- Respond in Korean.
- Explain changes in this order:
  1. 수정 위치
  2. 수정 코드
  3. 테스트 방법
  4. 합격 기준

## Important files

- app/Lmstudio_SSAI_chat_main.py
- app/ui/sims_panel.py
- app/ui/chat_middleware.py
- app/ui/sims_entry.py
- app/ui/sims_hub.py
- app/ui/sims_table_display.py
- app/ui/current_table_followups/action_dispatcher.py
- app/db/mssql_client.py
- app/db/schema_map.py
- app/db/labels_map.py
- app/services/rddbc060_service.py
- app/services/ssai_auth_service.py
- app/services/ssai_storage_service.py
- app/services/ssai_permission_policy.py

## Safety rules

Never commit or expose:

- .env
- app/.env.sample
- logs/
- uploads/
- data/
- chat_rooms/
- database passwords
- real DB server IPs
- customer data
- exported Excel/CSV/ZIP files

Do not expose SIMS sensitive columns:

- Rd06_Password
- Rd06_Password_ENCrypt
- 비밀번호
- 주민번호
- Rd06_Jumin
- SMS/POL/Work password fields

Company isolation is mandatory:

- Current table context must belong to the selected company.
- Company change must clear previous current-table, context, export cache, and stale payload.
- Never reuse a previous company's table after company switch.

## ERP DB access policy (2026-12-03)

- DB3 is an independent test DB copied from DB4 on 2026-11-03. Use it for development, verification, and performance tests with read-only SELECTs, finite timeouts, and no automatic retries. Do not change data, schema, or indexes without separate approval.
- DB4 is the live operating DB. Every connection, including read-only SELECTs, requires separate explicit user approval for the current task. A previous task's approval is not continuing authorization.
- Without that approval, verify DB4 results only from user-provided Excel files, screenshots, and logs. Do not connect merely to check connectivity or metadata.
- Past transactions may have been added, changed, or deleted in DB4 after the DB3 copy. A difference between the two DBs is not by itself proof of a calculation defect; match company, period, filters, and data version first.
- L4-E1 performs no additional DB3 or DB4 connections. Preserve prior reconciliation evidence and distinguish SIMS AI output checks from independent ERP-output reconciliation.

## SIMS UX policy

- SIMS panel is for query condition input and execution only.
- Query results must appear once in the chat.
- Query condition, summary, table, and download should be included in the chat message.
- Current-table follow-up context should remain available only for the current company.
- Avoid duplicate rendering.

## Development rules

- Before adding or extending an ERP feature, follow the [ERP feature development standard](docs/02_design/SIMS_AI_ERP_FEATURE_DEVELOPMENT_STANDARD.md).
- For NLQ changes, follow [SIMS NLQ development policy](docs/02_design/SIMS_NLQ_DEVELOPMENT_POLICY.md).
- Prefer small, reviewable patches.
- Store external task reports in the sibling directory `..\_codex_diffs\LmStudion_project1\YYYYMMDD`, not in a directory named `Python_Project_codex_diffs`. Verify hashes before copying existing reports.
- Avoid broad common-module changes unless impact is clear.
- For stable screens, patch narrow service/view layer first.
- Keep existing Korean labels and ERP terminology consistent.
- Preserve left-pinned columns and current-table follow-up behavior.
- Do not change working UX unless explicitly requested.

## LM Studio rules

- Use LM Studio OpenAI-compatible endpoint from .env.
- Do not hardcode production secrets.
- Phase 3 operating assumptions:
  - Loaded model: google/gemma-3-27b
  - Parallel / Max Concurrent Predictions: 1
  - LLM_TIMEOUT_S=90
  - LLM_MAX_RETRY=1
  - SIMS_CODE_CACHE_TTL_S=300

## Required checks

Before reporting success for Python changes, run py_compile with:

.\venv\Scripts\python.exe -m py_compile app\Lmstudio_SSAI_chat_main.py app\ui\sims_panel.py app\ui\chat_middleware.py app\services\rddbc060_service.py app\services\ssai_auth_service.py app\services\ssai_storage_service.py app\db\mssql_client.py

For SIMS query changes, check logs for:

- WARNING
- ERROR
- Traceback
- company.change.clear_sims
- chat.sims.push
- stashed table
- llm.request

## Git rules

- Do not run git add .
- Add files selectively.
- Do not push to any remote unless explicitly approved.
- Phase 3 stable baseline:
  - commit: 33bc167
  - tag: phase3-stable-20260706

## Done means

A task is done only when:

- Changed files are listed.
- Syntax check passes.
- Relevant manual test passes.
- Logs contain no unexpected WARNING / ERROR / Traceback.
- Sensitive files are not staged.
