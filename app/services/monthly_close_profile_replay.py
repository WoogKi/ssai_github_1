"""Authorize a profile projection of an existing, approved close capture."""

from dataclasses import asdict
from hashlib import sha256
import json
from types import SimpleNamespace

from app.services import dashboard_inventory_frequency_snapshot_service as snapshots
from app.services.dashboard_inventory_frequency_snapshot import SnapshotContractError
from app.services.monthly_io_revision_runtime import lifecycle_query, query_signature, unpack
from app.services.saved_io_scope import resolve_saved_io_scope


PREFIX = "profile-replay-v1:"
_DIMENSIONS = {
    "product_group_codes": "product_group_key",
    "product_di_codes": "product_di_key",
    "product_class_codes": "product_class_key",
}


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")).hexdigest()


def is_profile_replay(watermark):
    return str(watermark or "").startswith(PREFIX)


def _validate_pin(key, watermark, pinned):
    if (not isinstance(pinned, dict) or pinned.get("kind") != "frozen_profile_projection_v1"
            or str(pinned.get("company_id")) != key.company_id
            or pinned.get("key") != asdict(key) or not key.profile_fingerprint
            or PREFIX + _digest(pinned) != watermark):
        raise SnapshotContractError("profile replay target or evidence digest differs")
    parent = pinned.get("source_manifest")
    if not isinstance(parent, list) or len(parent) != 3 or any(type(v) is not int or v <= 0 for v in parent[:2]):
        raise SnapshotContractError("profile replay approval parent is missing")
    return parent


class _Projection:
    def __init__(self, context, plan, pinned, watermark):
        self.original = context
        self.plan = plan
        self.io = resolve_saved_io_scope(plan.io_gu_codes, confirmed_trade_roles=True)
        key = snapshots.selected_io_snapshot_key(plan, self.io)
        _validate_pin(key, watermark, pinned)
        values = unpack(context.captured["plan"])
        for name, value in asdict(plan).items():
            if isinstance(value, tuple):
                values[name] = tuple(values[name])
        self.original_plan = snapshots.FrequencySnapshotPlan(**values)
        self.original_io = resolve_saved_io_scope(self.original_plan.io_gu_codes, confirmed_trade_roles=True)
        context.require_plan(self.original_plan, self.original_io)
        if (self.io.unclassified_codes or self.original_plan.profile_fingerprint == plan.profile_fingerprint
                or any(getattr(self.original_plan, name) != value for name, value in asdict(plan).items()
                       if name not in (*_DIMENSIONS, "profile_fingerprint"))):
            raise SnapshotContractError("profile replay cannot change company, I/O, stock or evaluation period")
        self.lifecycle_cutoff = context.lifecycle_cutoff
        self.watermark = watermark
        self.revision_checksum = context.checksum  # Internal calculator interface; this is not a Revision.
        products = tuple((code, data) for code, data in context.state.products if self._matches(json.loads(data)))
        self.codes = {code for code, _ in products}
        derived = {
            "kind": "frozen_profile_projection_v1", "company_id": plan.company_id,
            "source_cutoff": self.lifecycle_cutoff, "source_manifest": pinned["source_manifest"],
            "source_input_checksum": context.checksum,
            "frozen_months": {m.month: [m.checksum, m.item.checksum] for m in context._months},
            "key": asdict(key), "frozen_filtered_master_checksum": _digest(sorted(self.codes)),
        }
        if not self.codes or derived != pinned:
            raise SnapshotContractError("profile replay fixed source or filtered membership differs")
        self.state = SimpleNamespace(products=products, checksum=watermark.removeprefix(PREFIX),
            facts=tuple(f for f in context.state.facts if f.product_code in self.codes))

    def _matches(self, attributes):
        return all(not getattr(self.plan, field) or str(attributes.get(column) or "").strip() in getattr(self.plan, field)
                   for field, column in _DIMENSIONS.items())

    def require_plan(self, plan, io):
        if self.plan != plan or self.io != io:
            raise SnapshotContractError("profile replay plan changed")

    def verify_source(self):
        self.original.verify_source()

    def _frame(self, company, sql, binds, timeout, build):
        if company != self.plan.company_id or query_signature(sql, binds) != query_signature(*build(self.plan, self.io)):
            raise SnapshotContractError("profile replay query falls outside the frozen source")
        old_sql, old_binds = build(self.original_plan, self.original_io)
        return self.original.query(company, old_sql, old_binds, timeout)

    def query(self, company, sql, binds, timeout):
        frame = self._frame(company, sql, binds, timeout, lambda p, i: lifecycle_query(p, i, self.lifecycle_cutoff))
        selected = frame[frame.product_code.isin(self.codes)]
        if len(selected) != len(self.codes) or set(selected.product_code) != self.codes:
            raise SnapshotContractError("profile replay lifecycle membership differs")
        return selected

    def source2_chunks(self, company, sql, binds, timeout):
        frame = self._frame(company, sql, binds, timeout,
            lambda p, i: snapshots.product_statistics_raw_event_stream_sql(p, io_scope=i))
        for start in range(0, len(frame), 50000):
            chunk = frame.iloc[start:start + 50000]
            yield chunk[chunk.product_code.isin(self.codes)]


def _approved_parent(cursor, key, pinned, *, lock=False):
    manifest, generation, checksum = pinned["source_manifest"]
    input_checksum = pinned["source_input_checksum"]
    hold = " WITH (HOLDLOCK)" if lock else ""
    row = cursor.execute(
        f"""/* snapshot.profile_replay.parent */
        SELECT P.profile_fingerprint, A.fact_manifest_id, A.fact_generation_no, A.fact_checksum
        FROM snapshot.manifest P{hold}
        JOIN snapshot.monthly_close_approval A{hold} ON A.manifest_id=P.manifest_id AND A.company_id=P.company_id
        JOIN snapshot.monthly_close_input I{hold} ON I.checksum=A.input_checksum AND I.company_id=P.company_id
        JOIN snapshot.frequency_month_manifest F{hold} ON F.manifest_id=A.fact_manifest_id AND F.company_id=P.company_id
        WHERE P.manifest_id=? AND P.generation_no=? AND P.checksum=?
          AND P.company_id=? AND P.snapshot_type=? AND P.evaluation_month=?
          AND P.scope_fingerprint=? AND P.schema_version=? AND P.algorithm_version=?
          AND P.profile_fingerprint<>? AND P.approval_status='approved'
          AND P.status IN ('published','superseded') AND P.source_watermark=?
          AND A.generation_no=P.generation_no AND A.snapshot_checksum=P.checksum
          AND A.exact_checksum=P.checksum AND A.input_checksum=?
          AND I.scope_fingerprint=P.profile_fingerprint AND I.evaluation_month=P.evaluation_month
          AND F.generation_no=A.fact_generation_no AND F.checksum=A.fact_checksum
          AND F.scope_fingerprint=P.profile_fingerprint AND F.basis_month=LEFT(P.basis_to,6)
          AND F.approval_status='approved' AND F.status IN ('published','superseded')""",
        manifest, generation, checksum, key.company_id, key.snapshot_type, key.evaluation_month,
        key.scope_fingerprint, key.schema_version, key.algorithm_version, key.profile_fingerprint,
        "monthly-close-v1:" + input_checksum, input_checksum,
    ).fetchone()
    if not row:
        raise SnapshotContractError("profile replay parent or approved Fact pin is missing")
    return tuple(row)


def inspect_profile_replay(plan, snapshot, pinned, *, timeout=120, repository=None):
    """Run Exact from the existing close input only; no ERP capture or writes."""
    from app.services.sql_server_monthly_close_repository import company_repository

    key = snapshot.key
    _validate_pin(key, snapshot.source_watermark, pinned)
    repo = repository or company_repository(plan.company_id, timeout)
    with repo.read() as conn:
        parent = _approved_parent(conn.cursor(), key, pinned)
    context = repo.load(pinned["source_input_checksum"])
    projection = _Projection(context, plan, pinned, snapshot.source_watermark)
    if snapshots.selected_io_snapshot_key(projection.original_plan, projection.original_io).profile_fingerprint != parent[0]:
        raise SnapshotContractError("profile replay capture and parent profile differ")
    item = context.monthly_item(plan.basis_to[:6])
    if str(parent[3]) != item.checksum:
        raise SnapshotContractError("profile replay capture and approved Fact differ")
    rebuilt = snapshots.calculate_saved_io_three_grades_shadow(
        plan=plan, created_by="profile_replay_exact", timeout_seconds=timeout,
        query_executor=projection.query, classification_authority_loader=context.classification,
        monthly_revision=projection,
    )["relational_snapshot"]
    if rebuilt.key != key or rebuilt.checksum != snapshot.checksum:
        raise SnapshotContractError("profile replay independent Snapshot checksum differs")
    return {"profile_replay": pinned, "exact_checksum": rebuilt.checksum, "parent_fact": list(parent[1:])}


def record_approval(cursor, key, manifest, generation, checksum, watermark, proof):
    from app.services.monthly_close_migration import PROFILE_REPLAY_MIGRATION

    pinned = proof.get("profile_replay") if proof else None
    parent = _validate_pin(key, watermark, pinned)
    if proof.get("exact_checksum") != checksum:
        raise SnapshotContractError("profile replay Exact proof is required")
    row = cursor.execute("SELECT migration_checksum FROM snapshot.schema_migrations WHERE migration_id=?",
                         PROFILE_REPLAY_MIGRATION.migration_id).fetchone()
    if not row or str(row[0]) != PROFILE_REPLAY_MIGRATION.checksum:
        raise SnapshotContractError("MIGRATION_014_REQUIRED: profile-safe publication schema is not installed")
    if list(_approved_parent(cursor, key, pinned, lock=True)[1:]) != proof.get("parent_fact"):
        raise SnapshotContractError("profile replay approved Fact pin changed")
    cursor.execute(
        """INSERT INTO snapshot.profile_replay_approval
        (manifest_id,parent_manifest_id,company_id,generation_no,snapshot_checksum,evidence_json)
        VALUES (?,?,?,?,?,?)""",
        manifest, parent[0], key.company_id, generation, checksum,
        json.dumps(pinned, sort_keys=True, separators=(",", ":")),
    )


def verify_dependency(cursor, key, manifest, generation, checksum, watermark):
    row = cursor.execute(
        """SELECT parent_manifest_id,evidence_json FROM snapshot.profile_replay_approval
        WHERE manifest_id=? AND company_id=? AND generation_no=? AND snapshot_checksum=?""",
        manifest, key.company_id, generation, checksum,
    ).fetchone()
    if not row:
        raise SnapshotContractError("approved profile replay dependency is missing")
    pinned = json.loads(str(row[1]))
    parent = _validate_pin(key, watermark, pinned)
    if parent[0] != int(row[0]):
        raise SnapshotContractError("approved profile replay parent differs")
    _approved_parent(cursor, key, pinned)
