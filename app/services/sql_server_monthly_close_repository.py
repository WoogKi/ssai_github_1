"""Company-bound immutable close inputs, monthly memberships and Snapshot dependencies."""

from __future__ import annotations

import json
import hashlib
from contextlib import contextmanager
from contextvars import ContextVar
from functools import cached_property
from types import SimpleNamespace

from app.services.dashboard_inventory_frequency_snapshot import SnapshotContractError
from app.services.monthly_close_engine import CloseContext
from app.services.monthly_close_migration import MONTHLY_CLOSE_MIGRATIONS
from app.services.monthly_io_revision import canonical
from app.services.saved_io_scope import resolve_saved_io_scope
from app.services.ssai_analytics_target_resolver import connect_company_analytics_db

_archived_inputs = ContextVar("monthly_close_archived_inputs", default=None)


class _ArchivedInput:
    def __init__(self, context):
        context.verify_source()
        self.context = context

    @cached_property
    def sql_proof(self):
        payload = canonical(self.context.payload())
        hasher = hashlib.sha256()
        size = 0
        for start in range(0, len(payload), 1048576):
            encoded = payload[start : start + 1048576].encode("utf-16-le")
            hasher.update(encoded)
            size += len(encoded)
        return size, hasher.hexdigest()


@contextmanager
def archived_close_inputs(contexts):
    """Reuse fixed evidence only after comparing all stored SQL UTF-16 bytes by SHA256."""
    entries = dict(_archived_inputs.get() or {})
    for context in contexts:
        key = (context.captured["company_id"], context.checksum)
        entries.setdefault(key, _ArchivedInput(context))
    token = _archived_inputs.set(entries)
    try:
        yield
    finally:
        _archived_inputs.reset(token)


def _archive(company_id, checksum):
    return (_archived_inputs.get() or {}).get((int(company_id), checksum))


def _verify_archive(entry, row):
    expected_bytes, expected_hash = entry.sql_proof
    if not row or int(row[0]) != expected_bytes or str(row[1]).lower() != expected_hash:
        raise SnapshotContractError(
            "stored fixed input byte checksum differs from archive"
        )
    entry.context.verify_source()
    return entry.context


def _sql_byte_proof(alias=""):
    column = (alias + "." if alias else "") + "payload_json"
    return f"DATALENGTH({column}),CONVERT(varchar(64),HASHBYTES('SHA2_256',CONVERT(varbinary(max),{column})),2)"


class SqlServerMonthlyCloseRepository:
    def __init__(self, company_id, read, write):
        self.company_id, self.read, self.write = company_id, read, write
        self.parent = None

    def require_schema(self):
        with self.read() as conn:
            migration = MONTHLY_CLOSE_MIGRATIONS[0]
            row = (
                conn.cursor()
                .execute(
                    "SELECT migration_checksum FROM snapshot.schema_migrations WHERE migration_id=?",
                    migration.migration_id,
                )
                .fetchone()
            )
            if not row or str(row[0]) != migration.checksum:
                raise SnapshotContractError(
                    "MIGRATION_013_REQUIRED: explicit application approval required; no migration is executed"
                )

    def load(self, checksum):
        if len(checksum) != 64 or any(c not in "0123456789abcdef" for c in checksum):
            raise ValueError("invalid close input checksum")
        self.require_schema()
        archived = _archive(self.company_id, checksum)
        with self.read() as conn:
            row = (
                conn.cursor()
                .execute(
                    "SELECT "
                    + (_sql_byte_proof() if archived else "payload_json")
                    + " FROM snapshot.monthly_close_input WHERE checksum=? AND company_id=?",
                    checksum,
                    str(self.company_id),
                )
                .fetchone()
            )
        if not row:
            raise SnapshotContractError("close input is unavailable for this company")
        if archived:
            return _verify_archive(archived, row)
        context = CloseContext.restore(json.loads(str(row[0])), checksum)
        if context.captured["company_id"] != self.company_id:
            raise SnapshotContractError("close input company mismatch")
        return context

    def latest_months(self, company_id, scope, *, months=None):
        if company_id != self.company_id:
            raise SnapshotContractError("close repository company mismatch")
        self.require_schema()
        compact = bool(_archived_inputs.get()) and bool(months)
        with self.read() as conn:
            cursor = conn.cursor()
            head = cursor.execute(
                "SELECT TOP 1 checksum FROM snapshot.monthly_close_input WHERE company_id=? AND scope_fingerprint=? ORDER BY created_at DESC,checksum DESC",
                str(company_id),
                scope,
            ).fetchone()
            if months:
                projection = (
                    "SELECT R.basis_month,M.month_checksum,I.checksum"
                    if compact
                    else "SELECT DISTINCT I.checksum,I.payload_json,I.created_at"
                )
                rows = cursor.execute(
                    """WITH Ranked AS (
                    SELECT M.input_checksum,M.basis_month,ROW_NUMBER() OVER
                     (PARTITION BY M.basis_month ORDER BY I.created_at DESC,I.checksum DESC) rn
                    FROM snapshot.monthly_close_month M JOIN snapshot.monthly_close_input I
                     ON I.checksum=M.input_checksum AND I.company_id=M.company_id
                    WHERE M.company_id=? AND M.scope_fingerprint=? AND M.basis_month IN ("""
                    + ",".join("?" for _ in months)
                    + """))
                    """
                    + projection
                    + """ FROM Ranked R
                    JOIN snapshot.monthly_close_input I ON I.checksum=R.input_checksum
                    JOIN snapshot.monthly_close_month M ON M.input_checksum=R.input_checksum AND M.basis_month=R.basis_month
                    WHERE R.rn=1
                    ORDER BY I.created_at DESC,I.checksum DESC""",
                    str(company_id),
                    scope,
                    *months,
                ).fetchall()
            else:
                rows = cursor.execute(
                    "SELECT checksum,payload_json FROM snapshot.monthly_close_input WHERE company_id=? AND scope_fingerprint=? ORDER BY created_at DESC,checksum DESC",
                    str(company_id),
                    scope,
                ).fetchall()
        result = {}
        self.parent = str(head[0]) if head else None
        if compact:
            loaded = {}
            for basis, month_hash, input_hash in rows:
                context = loaded.get(str(input_hash))
                if context is None:
                    context = self.load(str(input_hash))
                    loaded[str(input_hash)] = context
                month = next(m for m in context._months if m.month == str(basis))
                if month.checksum != str(month_hash):
                    raise SnapshotContractError(
                        "stored monthly input dependency differs"
                    )
                result[month.month] = month
            return result
        for row in rows:
            context = CloseContext.restore(json.loads(str(row[1])), str(row[0]))
            for month in context._months:
                result.setdefault(month.month, month)
        return result

    def history(self, plan, months):
        """Read legacy presence without inventing its missing product membership."""
        io = resolve_saved_io_scope(plan.io_gu_codes, confirmed_trade_roles=True)
        scope = io.fingerprint(plan.profile_fingerprint)
        with self.read() as conn:
            cur = conn.cursor()
            applied = cur.execute(
                "SELECT migration_checksum FROM snapshot.schema_migrations WHERE migration_id=?",
                MONTHLY_CLOSE_MIGRATIONS[0].migration_id,
            ).fetchone()
            legacy = cur.execute(
                """SELECT DISTINCT basis_month FROM snapshot.frequency_month_manifest
                WHERE company_id=? AND profile_fingerprint=? AND scope_fingerprint=?
                AND status='published' AND approval_status='approved'""",
                str(self.company_id),
                plan.profile_fingerprint,
                scope,
            ).fetchall()
        if applied and str(applied[0]) != MONTHLY_CLOSE_MIGRATIONS[0].checksum:
            raise SnapshotContractError("common close migration checksum differs")
        previous = (
            self.latest_months(self.company_id, scope, months=months) if applied else {}
        )
        return previous, tuple(str(row[0]) for row in legacy)

    def save(self, context, snapshot, *, plan, actor):
        self.require_schema()
        if (
            context.captured["company_id"] != self.company_id
            or plan.company_id != self.company_id
        ):
            raise SnapshotContractError("close save company mismatch")
        scope = resolve_saved_io_scope(
            plan.io_gu_codes, confirmed_trade_roles=True
        ).fingerprint(plan.profile_fingerprint)
        from app.services import (
            dashboard_inventory_frequency_snapshot_service as service,
        )

        io = resolve_saved_io_scope(plan.io_gu_codes, confirmed_trade_roles=True)
        context.require_plan(plan, io)
        if (
            snapshot.key != service.selected_io_snapshot_key(plan, io)
            or snapshot.source_watermark != context.watermark
        ):
            raise SnapshotContractError("close Snapshot key/input mismatch")
        payload = canonical(context.payload())
        with self.write() as conn:
            cur = conn.cursor()
            existing = cur.execute(
                "SELECT checksum FROM snapshot.monthly_close_input WHERE checksum=? AND company_id=?",
                context.checksum,
                str(self.company_id),
            ).fetchone()
            if existing:
                self.load(context.checksum)
            else:
                head = cur.execute(
                    """SELECT TOP 1 checksum FROM snapshot.monthly_close_input WITH (UPDLOCK,HOLDLOCK)
                    WHERE company_id=? AND scope_fingerprint=? ORDER BY created_at DESC,checksum DESC""",
                    str(self.company_id),
                    scope,
                ).fetchone()
                if (str(head[0]) if head else None) != self.parent:
                    raise SnapshotContractError(
                        "CLOSE_PARENT_CHANGED: inspect concurrent work before another execution"
                    )
                cur.execute(
                    """INSERT INTO snapshot.monthly_close_input
                    (checksum,company_id,scope_fingerprint,source_epoch,evaluation_month,parent_checksum,payload_json,created_by)
                    VALUES (?,?,?,?,?,?,?,?)""",
                    context.checksum,
                    str(self.company_id),
                    scope,
                    str(context.captured["source_epoch"]),
                    plan.evaluation_month,
                    self.parent,
                    payload,
                    actor,
                )
                cur.executemany(
                    """INSERT INTO snapshot.monthly_close_month
                    (input_checksum,company_id,scope_fingerprint,basis_month,month_checksum,product_count,fact_checksum)
                    VALUES (?,?,?,?,?,?,?)""",
                    [
                        (
                            context.checksum,
                            str(self.company_id),
                            scope,
                            m.month,
                            m.checksum,
                            len(m.products),
                            m.item.checksum,
                        )
                        for m in context._months
                    ],
                )
                conn.commit()
        from app.services.sql_server_monthly_io_repository import (
            SqlServerMonthlyIoRepository,
        )
        from app.services.sql_server_snapshot_repository import (
            SqlServerSnapshotRepository,
        )
        from tools.build_monthly_io_company import _save_or_resume_monthly_draft

        monthly = SqlServerMonthlyIoRepository(self.read, self.write)
        item = context.monthly_item(plan.basis_to[:6])
        try:
            old = monthly.read_approved_manifest_for_scope(
                company_id=self.company_id,
                basis_month=item.basis_month,
                profile_fingerprint=item.profile_fingerprint,
                scope_fingerprint=item.scope_fingerprint,
                stock_codes=item.stock_codes,
            )
            fact = {
                "status": "approved_base_preserved_effective_input_pinned",
                "manifest_id": old["manifest_id"],
                "generation_no": old["generation_no"],
                "checksum": old["checksum"],
            }
        except LookupError:
            fact = _save_or_resume_monthly_draft(monthly, item, created_by=actor)
        snapshots = SqlServerSnapshotRepository(
            reader_connection_factory=self.read, writer_connection_factory=self.write
        )
        with self.read() as conn:
            prior = (
                conn.cursor()
                .execute(
                    """SELECT manifest_id,generation_no,checksum,status,approval_status
                FROM snapshot.manifest WHERE company_id=? AND evaluation_month=? AND source_watermark=?
                ORDER BY generation_no DESC""",
                    str(self.company_id),
                    plan.evaluation_month,
                    context.watermark,
                )
                .fetchone()
            )
        if prior:
            if str(prior[2]) != snapshot.checksum:
                raise SnapshotContractError(
                    "stored close Snapshot differs from the verified input"
                )
            manifest, generation = int(prior[0]), int(prior[1])
        else:
            saved = snapshots.publish_relational(
                snapshot, created_by=actor, force=False, saved_io_verified=True
            )
            generation = saved.generation_no
            inspected = snapshots.inspect_generation(snapshot.key, generation)
            if (
                inspected.checksum != snapshot.checksum
                or inspected.status != "unapproved"
            ):
                raise SnapshotContractError("stored close Snapshot Exact failed")
            manifest = inspected.manifest_id
        return {
            "saved": True,
            "status": "draft_saved",
            "fact": fact,
            "snapshot": {
                "manifest_id": manifest,
                "generation_no": generation,
                "checksum": snapshot.checksum,
            },
        }


def company_repository(company_id, timeout=120):
    return SqlServerMonthlyCloseRepository(
        company_id,
        lambda: connect_company_analytics_db(company_id, "reader", timeout=timeout),
        lambda: connect_company_analytics_db(company_id, "writer", timeout=timeout),
    )


def close_pin(watermark):
    if not str(watermark or "").startswith("monthly-close-v1:"):
        return None
    pin = str(watermark).partition(":")[2]
    if len(pin) != 64 or any(c not in "0123456789abcdef" for c in pin):
        raise SnapshotContractError("invalid common close watermark")
    return pin


def record_input_byte_proof(
    cursor, context, *, actor, manifest=None, generation=None, snapshot_checksum=None
):
    """Append an exact-byte witness in existing audit history, in the caller transaction."""
    from app.services.snapshot_operation_history import (
        OperationEvent,
        analytics_target_hash,
        insert_event_on_cursor,
        utc_now,
    )

    company_id = context.captured["company_id"]
    entry = _archive(company_id, context.checksum) or _ArchivedInput(context)
    row = cursor.execute(
        "SELECT "
        + _sql_byte_proof()
        + " FROM snapshot.monthly_close_input WHERE checksum=? AND company_id=?",
        context.checksum,
        str(company_id),
    ).fetchone()
    _verify_archive(entry, row)
    size, checksum = entry.sql_proof
    plan = SimpleNamespace(**context.captured["plan"])
    scope = resolve_saved_io_scope(
        plan.io_gu_codes, confirmed_trade_roles=True
    ).fingerprint(plan.profile_fingerprint)
    event_key = hashlib.sha256(
        f"common-close-bytes-v1:{company_id}:{context.checksum}:{checksum}".encode(
            "ascii"
        )
    ).hexdigest()
    insert_event_on_cursor(
        cursor,
        OperationEvent(
            company_id,
            "inspect",
            "close_input_bytes_verified",
            "succeeded",
            event_key=event_key,
            finished_at=utc_now(),
            evaluation_month=plan.evaluation_month,
            basis_month=plan.basis_to[:6],
            manifest_id=manifest,
            generation_no=generation,
            profile_fingerprint=scope,
            whole_checksum=snapshot_checksum,
            approved_by=actor,
            exact_status="pass",
            details={
                "close_input_checksum": context.checksum,
                "close_payload_sha256": checksum,
                "close_payload_bytes": size,
                "close_source_epoch": context.captured["source_epoch"],
            },
        ),
        target_hash=analytics_target_hash(company_id),
    )
    return {"bytes": size, "sha256": checksum, "event_key": event_key}


def record_approval(
    cursor, key, manifest, generation, checksum, watermark, proof, actor, reason
):
    pin = close_pin(watermark)
    if (
        not proof
        or proof.get("close_input_checksum") != pin
        or proof.get("exact_checksum") != checksum
        or proof.get("source_version_exact") != "PASS"
    ):
        raise SnapshotContractError("same-version common close Exact proof required")
    archived = _archive(key.company_id, pin)
    row = cursor.execute(
        "SELECT "
        + (_sql_byte_proof() if archived else "payload_json")
        + " FROM snapshot.monthly_close_input WHERE checksum=? AND company_id=?",
        pin,
        key.company_id,
    ).fetchone()
    if not row:
        raise SnapshotContractError("close approval input missing")
    context = (
        _verify_archive(archived, row)
        if archived
        else CloseContext.restore(json.loads(str(row[0])), pin)
    )
    from app.services.monthly_io_revision_runtime import company_plan

    plan = company_plan(int(key.company_id), key.evaluation_month)
    context.require_plan(
        plan, resolve_saved_io_scope(plan.io_gu_codes, confirmed_trade_roles=True)
    )
    if proof.get("fact_exact") != "PASS":
        raise SnapshotContractError("common close Fact approval dependency missing")
    item = context.monthly_item(plan.basis_to[:6])
    approved = cursor.execute(
        """SELECT TOP 1 manifest_id,generation_no,checksum FROM snapshot.frequency_month_manifest
        WHERE company_id=? AND basis_month=? AND profile_fingerprint=? AND scope_fingerprint=?
        AND status='published' AND approval_status='approved' ORDER BY generation_no DESC""",
        key.company_id,
        item.basis_month,
        item.profile_fingerprint,
        item.scope_fingerprint,
    ).fetchone()
    if not approved or (int(approved[0]), int(approved[1]), str(approved[2])) != (
        proof.get("approved_fact_manifest"),
        proof.get("approved_fact_generation"),
        proof.get("approved_fact_checksum"),
    ):
        raise SnapshotContractError("common close approved Fact pin changed")
    cursor.execute(
        """INSERT INTO snapshot.monthly_close_approval
        (manifest_id,input_checksum,company_id,generation_no,snapshot_checksum,exact_checksum,
         fact_manifest_id,fact_generation_no,fact_checksum,approved_by,approval_reason)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        manifest,
        pin,
        key.company_id,
        generation,
        checksum,
        checksum,
        int(approved[0]),
        int(approved[1]),
        str(approved[2]),
        actor,
        reason,
    )
    record_input_byte_proof(
        cursor,
        context,
        actor=actor,
        manifest=manifest,
        generation=generation,
        snapshot_checksum=checksum,
    )


def verify_dependency(cursor, key, manifest, generation, checksum, watermark):
    pin = close_pin(watermark)
    archived = _archive(key.company_id, pin)
    if not archived:
        row = cursor.execute(
            "SELECT I.scope_fingerprint,I.source_epoch,"
            + _sql_byte_proof("I")
            + """,
            JSON_VALUE(E.details_json,'$.close_payload_sha256'),JSON_VALUE(E.details_json,'$.close_payload_bytes'),
            JSON_VALUE(E.details_json,'$.close_source_epoch')
            FROM snapshot.monthly_close_approval A
            JOIN snapshot.monthly_close_input I ON I.checksum=A.input_checksum AND I.company_id=A.company_id
            JOIN snapshot.frequency_month_manifest F ON F.manifest_id=A.fact_manifest_id AND F.company_id=A.company_id
            OUTER APPLY (SELECT TOP 1 H.details_json FROM snapshot.operation_event H
              WHERE H.company_id=A.company_id AND H.evaluation_month=I.evaluation_month
              AND H.profile_fingerprint=I.scope_fingerprint AND H.operation_kind='inspect'
              AND H.stage='close_input_bytes_verified' AND H.result_status='succeeded'
              AND JSON_VALUE(H.details_json,'$.close_input_checksum')=I.checksum ORDER BY H.event_id DESC) E
            WHERE A.manifest_id=? AND A.company_id=? AND A.generation_no=? AND A.snapshot_checksum=?
            AND A.exact_checksum=A.snapshot_checksum AND A.input_checksum=? AND I.evaluation_month=?
            AND F.generation_no=A.fact_generation_no AND F.checksum=A.fact_checksum
            AND F.approval_status='approved' AND F.status IN ('published','superseded')""",
            manifest,
            key.company_id,
            generation,
            checksum,
            pin,
            key.evaluation_month,
        ).fetchone()
        try:
            valid = bool(
                row
                and row[0] == key.profile_fingerprint
                and row[1] == row[6]
                and len(str(row[1])) == 64
                and int(row[2]) == int(row[5])
                and int(row[2]) > 0
                and len(str(row[4])) == 64
                and str(row[3]).lower() == str(row[4]).lower()
            )
        except (TypeError, ValueError, IndexError):
            valid = False
        if not valid:
            raise SnapshotContractError(
                "common close Reader full-byte proof or Fact dependency differs"
            )
        return
    row = cursor.execute(
        "SELECT "
        + (_sql_byte_proof("I") if archived else "I.payload_json")
        + """ FROM snapshot.monthly_close_approval A
        JOIN snapshot.monthly_close_input I ON I.checksum=A.input_checksum AND I.company_id=A.company_id
        JOIN snapshot.frequency_month_manifest F ON F.manifest_id=A.fact_manifest_id AND F.company_id=A.company_id
        WHERE A.manifest_id=? AND A.company_id=? AND A.generation_no=? AND A.snapshot_checksum=?
        AND A.exact_checksum=A.snapshot_checksum AND A.input_checksum=? AND I.evaluation_month=?
        AND F.generation_no=A.fact_generation_no AND F.checksum=A.fact_checksum
        AND F.approval_status='approved' AND F.status IN ('published','superseded')""",
        manifest,
        key.company_id,
        generation,
        checksum,
        pin,
        key.evaluation_month,
    ).fetchone()
    if not row:
        raise SnapshotContractError("common close Reader dependency is missing")
    context = (
        _verify_archive(archived, row)
        if archived
        else CloseContext.restore(json.loads(str(row[0])), pin)
    )
    if str(context.captured["company_id"]) != str(key.company_id):
        raise SnapshotContractError("common close Reader company mismatch")
    from app.services import dashboard_inventory_frequency_snapshot_service as service
    from app.services.monthly_io_revision_runtime import unpack

    plan = SimpleNamespace(**unpack(context.captured["plan"]))
    io = resolve_saved_io_scope(plan.io_gu_codes, confirmed_trade_roles=True)
    if key != service.selected_io_snapshot_key(plan, io):
        raise SnapshotContractError("common close Reader scope mismatch")
