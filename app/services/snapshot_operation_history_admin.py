"""Authorized, server-deduplicated read model for Snapshot operation history."""

from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass, field
from datetime import date, datetime, time as clock_time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from app.services.ssai_analytics_target_resolver import (
    connect_company_analytics_db,
    normalize_sql_server_identity,
)
from app.services.ssai_analytics_snapshot_migration import snapshot_migrations
from app.services.ssai_company_admin_service import list_companies


KST = ZoneInfo("Asia/Seoul")
MAX_SERVER_ROWS = 100
MAX_REGISTRY_ROWS = 2000
MIGRATIONS = snapshot_migrations(include_common_close=True)
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class HistoryServer:
    key: str
    label: str
    anchor_company_id: int | None
    company_ids: tuple[int, ...]


@dataclass(frozen=True)
class HistoryCatalog:
    servers: tuple[HistoryServer, ...]
    company_names: dict[int, str]
    company_servers: dict[int, str]
    warnings: tuple[str, ...]
    company_statuses: dict[int, str] = field(default_factory=dict)


def _registration_status(value: Any) -> str:
    if value is True or value == 1 or value == "1":
        return "활성"
    if value is False or value == 0 or value == "0":
        return "비활성"
    return "확인 불가"


def require_history_admin(actor: Any) -> None:
    if not (actor and str(getattr(actor, "user_type", "")).strip().upper() == "SSART_ADMIN"
            and str(getattr(actor, "user_grade", "")).strip().upper() == "SUPER"):
        raise PermissionError("Snapshot operation history requires a super administrator")


def build_history_catalog(actor: Any) -> HistoryCatalog:
    require_history_admin(actor)
    registered = list_companies(include_inactive=True, top=MAX_REGISTRY_ROWS)
    if len(registered) >= MAX_REGISTRY_ROWS:
        raise RuntimeError("company registry exceeds the bounded admin catalog")
    groups: dict[str, list[dict[str, Any]]] = {}
    company_names: dict[int, str] = {}
    company_servers: dict[int, str] = {}
    company_statuses: dict[int, str] = {}
    warnings: list[str] = []
    for row in registered:
        company_id = int(row["company_id"])
        name = str(row.get("company_name") or "").strip()
        if not name:
            warnings.append(f"회사 {company_id}: 등록된 회사명이 없습니다.")
            name = f"회사 {company_id}"
        company_names[company_id] = name
        company_statuses[company_id] = _registration_status(row.get("is_active"))
        try:
            identity = normalize_sql_server_identity(row.get("db_server"), row.get("db_port"))
        except Exception:
            warnings.append(f"회사 {company_id}: ERP 서버 연결 대상이 없습니다.")
            company_servers[company_id] = "unmapped"
            groups.setdefault("unmapped", []).append(row)
            continue
        key = hashlib.sha256(f"company-db-server:{identity}".encode("utf-8")).hexdigest()
        if company_id in company_servers:
            raise RuntimeError("duplicate company ID in registry")
        company_servers[company_id] = key
        groups.setdefault(key, []).append(row)
    servers: list[HistoryServer] = []
    for ordinal, key in enumerate(sorted(groups), start=1):
        rows = groups[key]
        active = tuple(sorted(int(row["company_id"]) for row in rows
                              if company_statuses[int(row["company_id"])] == "활성"))
        all_ids = tuple(sorted(int(row["company_id"]) for row in rows))
        preview = ", ".join(company_names[company_id] for company_id in all_ids[:2])
        extra = f" 외 {len(all_ids) - 2}곳" if len(all_ids) > 2 else ""
        label = f"ERP 서버 {ordinal} · {preview}{extra}"
        servers.append(HistoryServer(key, "서버 미등록" if key == "unmapped" else label,
                                     active[0] if active and key != "unmapped" else None, all_ids))
    return HistoryCatalog(tuple(servers), company_names, company_servers, tuple(warnings),
                          company_statuses)


def kst_day_bounds(from_date: date, to_date: date) -> tuple[datetime, datetime]:
    if from_date > to_date or (to_date - from_date).days > 366:
        raise ValueError("history date range must be within 366 days")
    start = datetime.combine(from_date, clock_time.min, tzinfo=KST)
    end = datetime.combine(to_date + timedelta(days=1), clock_time.min, tzinfo=KST)
    return (start.astimezone(timezone.utc).replace(tzinfo=None),
            end.astimezone(timezone.utc).replace(tzinfo=None))


def to_kst(value: datetime | None) -> str:
    if value is None:
        return "기록 없음"
    return value.replace(tzinfo=timezone.utc).astimezone(KST).strftime("%Y-%m-%d %H:%M:%S KST")


def _rows(cursor: Any, sql: str, *parameters: Any) -> list[dict[str, Any]]:
    records = cursor.execute(sql, *parameters).fetchall()
    names = [item[0] for item in cursor.description]
    return [dict(zip(names, record)) for record in records]


def _migration_status_rows(server: HistoryServer, selected_ids: tuple[int, ...],
                           stored: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    by_id = {str(row["migration_id"]): row for row in stored or ()}
    if stored is not None and len(by_id) != len(stored):
        raise RuntimeError("duplicate Migration ID in schema ledger")
    result = []
    for migration in MIGRATIONS:
        row = by_id.get(migration.migration_id)
        status = ("history_unavailable" if stored is None else
                  "not_recorded" if row is None else
                  "applied" if str(row["migration_checksum"]) == migration.checksum else
                  "checksum_mismatch")
        result.append({
            "server_key": server.key, "server_label": server.label,
            "selected_company_ids": selected_ids, "shared_company_ids": server.company_ids,
            "migration_id": migration.migration_id, "status": status,
            "applied_at": row["applied_at"] if row else None,
            "applied_by": row["applied_by"] if row else None,
            "stored_checksum": str(row["migration_checksum"]) if row else None,
            "code_checksum": migration.checksum,
        })
    return result


def query_admin_history(
    actor: Any, catalog: HistoryCatalog, *, server_keys: tuple[str, ...],
    company_ids: tuple[int, ...] | None, from_date: date, to_date: date,
    kind: str | None = None, status: str | None = None,
    evaluation_month: str | None = None, per_server_limit: int = 100,
) -> dict[str, Any]:
    require_history_admin(actor)
    valid_servers = {server.key: server for server in catalog.servers}
    if not server_keys or len(set(server_keys)) != len(server_keys) or set(server_keys) - valid_servers.keys():
        raise ValueError("invalid or duplicate history server selection")
    if company_ids is not None:
        if not company_ids or len(set(company_ids)) != len(company_ids):
            raise ValueError("invalid history company selection")
        if any(catalog.company_servers.get(int(company_id)) not in server_keys for company_id in company_ids):
            raise PermissionError("company does not belong to selected ERP server")
    if kind not in {None, "snapshot_generate", "monthly_build", "inspect", "approve_publish", "cleanup"}:
        raise ValueError("invalid operation type")
    if status not in {None, "started", "stage_complete", "succeeded", "failed", "skipped"}:
        raise ValueError("invalid operation status")
    if evaluation_month is not None and (len(evaluation_month) != 6 or not evaluation_month.isdigit()):
        raise ValueError("invalid evaluation month")
    start_utc, end_utc = kst_day_bounds(from_date, to_date)
    top = min(MAX_SERVER_ROWS, max(1, int(per_server_limit)))
    events: list[dict[str, Any]] = []
    snapshots: list[dict[str, Any]] = []
    monthly: list[dict[str, Any]] = []
    migrations: list[dict[str, Any]] = []
    server_results: list[dict[str, Any]] = []
    companies = {}
    for key in server_keys:
        server = valid_servers[key]
        selected_ids = tuple(cid for cid in server.company_ids if company_ids is None or cid in company_ids)
        if not selected_ids:
            continue
        ids = tuple(map(str, selected_ids))
        placeholders = ",".join("?" for _ in ids)
        started = time.perf_counter()
        server_status = {"server": server.label, "status": "ready", "event_count": None, "errors": {}}
        server_results.append(server_status)
        for cid in selected_ids:
            companies[cid] = {"registration": catalog.company_statuses.get(cid, "확인 불가"),
                              "server": server_status, "sources": {}, "drafts": {}, "activity": []}
        if server.anchor_company_id is None:
            server_status.update(status="unmapped" if key == "unmapped" else "no_active_anchor", elapsed_ms=0)
            if key != "unmapped":
                migrations.extend(_migration_status_rows(server, selected_ids, None))
            continue

        def record_failure(stage, exc):
            error = type(exc).__name__
            state = exc.args[0] if exc.args else None
            if isinstance(state, str) and state in {"HYT00", "HYT01", "08001", "08S01", "28000", "40001"}:
                error += f" ({state})"
            server_status["errors"][stage] = error
            log.warning("[snapshot.history.read] companies=%s stage=%s type=%s", selected_ids, stage, error)

        def read_stage(stage, fn):
            try:
                result = fn()
            except Exception as exc:
                record_failure(stage, exc)
                return None
            for cid in selected_ids:
                companies[cid]["sources"][stage] = True
            return result

        def scoped(rows, *, target=False):
            if any(int(r["company_id"]) not in selected_ids or
                   (target and r["analytics_target_hash"] != key) for r in rows):
                raise ValueError("history company/server boundary mismatch")
            return rows

        connection = None
        ledger_reported = False
        try:
            connection = connect_company_analytics_db(server.anchor_company_id, "reader", timeout=10,
                                                       autocommit=True)
            cursor = connection.cursor()

            def ledger():
                if cursor.execute("SELECT OBJECT_ID(N'snapshot.schema_migrations',N'U')").fetchval() is None:
                    return None
                marks = ",".join("?" for _ in MIGRATIONS)
                return _rows(cursor, f"SELECT migration_id,migration_checksum,applied_at,applied_by "
                             f"FROM snapshot.schema_migrations WHERE migration_id IN ({marks})",
                             *(m.migration_id for m in MIGRATIONS))

            records = read_stage("ledger", lambda: _migration_status_rows(server, selected_ids, ledger()))
            migrations.extend(records or _migration_status_rows(server, selected_ids, None))
            ledger_reported = True
            exists = read_stage("history_table", lambda: cursor.execute(
                "SELECT OBJECT_ID(N'snapshot.operation_event',N'U')").fetchval() is not None)
            if exists is False:
                server_status["status"] = "migration_011_missing"
            if exists:
                found = read_stage("events", lambda: scoped(_rows(cursor, f"""SELECT TOP (?) event_id,company_id,analytics_target_hash,run_id,
                       operation_kind,stage,result_status,origin,event_at,operation_date,
                       started_at,finished_at,evaluation_month,basis_month,manifest_id,
                       generation_no,profile_fingerprint,product_count,fact_count,
                       source_row_count,exact_status,whole_checksum,source_ms,calculation_ms,
                       storage_ms,total_ms,approved_by,approval_status,deleted_manifest_ids,
                       deleted_rows,reserved_delta_kib,error_code,source_report,details_json
                    FROM snapshot.operation_event
                    WHERE analytics_target_hash=? AND company_id IN ({placeholders})
                      AND event_at>=? AND event_at<?
                      AND (? IS NULL OR operation_kind=?)
                      AND (? IS NULL OR result_status=?)
                      AND (? IS NULL OR evaluation_month=?)
                    ORDER BY event_at DESC,event_id DESC""",
                          top, key, *ids, start_utc, end_utc, kind, kind, status, status,
                          evaluation_month, evaluation_month), target=True))
                if found is not None:
                    for row in found:
                        row["server_label"] = server.label
                    events.extend(found)
                    server_status["event_count"] = len(found)
                activity = read_stage("activity", lambda: scoped(_rows(cursor, f"""
                    WITH ranked AS (
                        SELECT company_id,analytics_target_hash,operation_kind,result_status,event_at,
                        ROW_NUMBER() OVER(PARTITION BY company_id,operation_kind
                            ORDER BY event_at DESC,event_id DESC) AS rn
                        FROM snapshot.operation_event WHERE company_id IN ({placeholders})
                        AND analytics_target_hash=? AND origin='runtime'
                        AND operation_kind IN ('monthly_build','snapshot_generate'))
                    SELECT company_id,analytics_target_hash,operation_kind,result_status,event_at
                    FROM ranked WHERE rn=1""", *ids, key), target=True))
                for row in activity or ():
                    companies[int(row["company_id"])]["activity"].append(row)

            for stage, table, month, count, order, published in (
                ("snapshot", "manifest", "evaluation_month", "item_count", "published_at DESC", snapshots),
                ("fact", "frequency_month_manifest", "basis_month", "fact_count", "basis_month DESC,published_at DESC", monthly),
            ):
                found = read_stage(stage, lambda: scoped(_rows(cursor, f"""WITH ranked AS (
                    SELECT company_id,manifest_id,generation_no,{month},{count},status,
                           ROW_NUMBER() OVER(PARTITION BY company_id,status ORDER BY {order},manifest_id DESC) AS rn
                    FROM snapshot.{table} WHERE company_id IN ({placeholders})
                      AND ((status='published' AND approval_status='approved') OR
                           (status='draft' AND approval_status='pending')))
                    SELECT company_id,manifest_id,generation_no,{month},{count},status FROM ranked WHERE rn=1""", *ids)))
                for row in found or ():
                    if row["status"] == "draft":
                        companies[int(row["company_id"])]["drafts"][stage] = row
                    else:
                        published.append(row)
            if server_status["errors"]:
                successful = companies[selected_ids[0]]["sources"]
                server_status["status"] = ("partial" if any(k in successful for k in (
                    "events", "activity", "snapshot", "fact")) else "connection_or_query_failed")
        except Exception as exc:
            record_failure("connection" if connection is None else "session", exc)
            server_status["status"] = "connection_or_query_failed"
            if not ledger_reported:
                migrations.extend(_migration_status_rows(server, selected_ids, None))
        finally:
            if connection is not None:
                try:
                    connection.close()
                except Exception as exc:
                    record_failure("close", exc)
                    server_status["status"] = "partial"
            server_status["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
    events.sort(key=lambda row: (row["event_at"], int(row["event_id"])), reverse=True)
    return {"events": events, "snapshots": snapshots, "monthly": monthly,
            "migrations": migrations, "servers": server_results, "companies": companies,
            "checked_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S KST"),
            "company_names": catalog.company_names}
