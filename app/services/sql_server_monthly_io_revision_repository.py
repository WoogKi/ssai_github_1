"""Insert-only revision repository. Applying its migration is a separate operation."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Callable

from app.services.dashboard_inventory_frequency_snapshot import SnapshotContractError
from app.services.monthly_io_revision import (
    CONTRACT, BasePin, Change, Revision, RevisionScope, RevisionState, apply_revision, canonical, digest,
)


def header(revision: Revision) -> dict[str, Any]:
    return {
        "contract": CONTRACT, "scope": vars(revision.scope),
        "base_pins": [vars(pin) for pin in revision.base_pins],
        "parent_checksum": revision.parent_checksum, "before_checksum": revision.before_checksum,
        "effective_checksum": revision.effective_checksum, "trade_coverage": revision.trade_coverage,
        "legacy_membership_unknown": revision.legacy_membership_unknown,
        "bootstrap_products": revision.bootstrap_products,
    }


def decode_revision(metadata: str, rows: list[Any], expected_checksum: str) -> Revision:
    value = json.loads(metadata)
    if value.pop("contract") != CONTRACT:
        raise SnapshotContractError("revision contract mismatch")
    scope = value.pop("scope")
    scope["stock_codes"] = tuple(scope["stock_codes"])
    scope["months"] = tuple(scope["months"])
    value["bootstrap_products"] = tuple(tuple(row) for row in value["bootstrap_products"])
    revision = Revision(
        scope=RevisionScope(**scope),
        base_pins=tuple(BasePin(**pin) for pin in value.pop("base_pins")),
        changes=tuple(Change(*row) for row in rows), **value,
    )
    revision.scope.validate()
    if revision.checksum != expected_checksum:
        raise SnapshotContractError("revision stored checksum mismatch")
    return revision


def _remember_membership(products, result):
    codes = tuple(sorted(code for code, _ in products))
    fingerprint = hashlib.sha256(json.dumps(codes, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()
    result[fingerprint] = codes


def _remember_frozen_memberships(value, result):
    proof = json.loads(value)
    if not isinstance(proof, dict) or not isinstance(proof.get("membership_sets", {}), dict):
        raise SnapshotContractError("frozen membership archive invalid")
    for expected, codes in proof.get("membership_sets", {}).items():
        if (not isinstance(codes, list) or any(not isinstance(code, str) or not code or code != code.strip() for code in codes)
                or len(set(codes)) != len(codes)):
            raise SnapshotContractError("frozen membership archive products invalid")
        checked = {}
        _remember_membership(((code, "") for code in codes), checked)
        if expected not in checked:
            raise SnapshotContractError("frozen membership archive fingerprint differs")
        result.update(checked)


class SqlServerMonthlyIoRevisionRepository:
    def __init__(self, reader: Callable[[], Any], writer: Callable[[], Any], *, timeout: int = 120):
        if not 1 <= timeout <= 120:
            raise ValueError("revision SQL timeout must be 1..120")
        self._reader, self._writer, self.timeout = reader, writer, timeout

    def require_schema(self) -> None:
        from app.services.monthly_io_revision_migration import MONTHLY_IO_REVISION_MIGRATIONS
        migration = MONTHLY_IO_REVISION_MIGRATIONS[0]
        conn = None
        try:
            conn = self._reader()
            conn.timeout = self.timeout
            row = conn.cursor().execute(
                """SELECT migration_checksum,OBJECT_ID(N'snapshot.monthly_io_revision',N'U'),
                   OBJECT_ID(N'snapshot.monthly_io_revision_change',N'U'),
                   OBJECT_ID(N'snapshot.monthly_io_revision_approval',N'U')
                   FROM snapshot.schema_migrations WHERE migration_id=?""",migration.migration_id).fetchone()
            if row is None or any(value is None for value in row[1:]):
                raise SnapshotContractError("MIGRATION_012_REQUIRED: use the official opt-in migration command")
            if str(row[0]) != migration.checksum:
                raise SnapshotContractError("MIGRATION_012_CHECKSUM_MISMATCH: stop and review previously applied schema; no force or ALTER is performed")
        except SnapshotContractError:
            raise
        except Exception as exc:
            raise SnapshotContractError("MIGRATION_012_UNAVAILABLE: verify Analytics schema and reader permissions") from exc
        finally:
            if conn is not None:
                conn.close()

    def latest_checksum(self, *, company_id: int, profile_fingerprint: str,
                        scope_fingerprint: str, stock_codes: tuple[str, ...]) -> str | None:
        chain = digest(dict(company_id=company_id,profile_fingerprint=profile_fingerprint,
                            scope_fingerprint=scope_fingerprint,stock_codes=stock_codes))
        conn = self._reader()
        try:
            conn.timeout = self.timeout
            row = conn.cursor().execute(
                "SELECT TOP 1 checksum FROM snapshot.monthly_io_revision WHERE chain_fingerprint=? AND company_id=? ORDER BY revision_id DESC",
                chain,str(company_id)).fetchone()
            return str(row[0]) if row else None
        finally:
            conn.close()

    def read(self, checksum: str, *, company_id: int) -> Revision:
        if company_id <= 0 or len(checksum) != 64 or any(c not in "0123456789abcdef" for c in checksum):
            raise SnapshotContractError("revision read identity invalid")
        conn = self._reader()
        try:
            conn.timeout = self.timeout
            cursor = conn.cursor()
            row = cursor.execute(
                "SELECT header_json FROM snapshot.monthly_io_revision WHERE checksum=? AND company_id=?",
                checksum, str(company_id),
            ).fetchone()
            if row is None:
                raise LookupError("revision does not exist for this company")
            changes = cursor.execute(
                """SELECT record_kind,record_key,before_checksum,after_json
                   FROM snapshot.monthly_io_revision_change WHERE revision_checksum=? ORDER BY ordinal_no""",
                checksum,
            ).fetchall()
            return decode_revision(str(row[0]), changes, checksum)
        finally:
            conn.close()

    def save(self, revision: Revision, *, before: RevisionState, created_by: str) -> str:
        """Atomic append with optimistic single-parent serialization; never retries."""
        revision.scope.validate()
        actor = str(created_by or "").strip()
        if not actor or len(actor) > 128:
            raise SnapshotContractError("revision actor invalid")
        checksum = revision.checksum
        apply_revision(before, revision, expected_parent=revision.parent_checksum)
        metadata = canonical(header(revision))
        # Validate serialization before opening a write connection.
        rows = [(change.kind, change.key, change.before_checksum, change.after_json)
                for change in revision.changes]
        decode_revision(metadata, rows, checksum)
        chain = digest({"company_id": revision.scope.company_id,
                        "profile_fingerprint": revision.scope.profile_fingerprint,
                        "scope_fingerprint": revision.scope.scope_fingerprint,
                        "stock_codes": revision.scope.stock_codes})
        conn = self._writer()
        try:
            conn.autocommit = False
            conn.timeout = self.timeout
            cursor = conn.cursor()
            lock = cursor.execute(
                """DECLARE @r int; EXEC @r=sys.sp_getapplock @Resource=?, @LockMode='Exclusive',
                   @LockOwner='Transaction', @LockTimeout=0; SELECT @r""",
                f"monthly-io-revision:{chain}",
            ).fetchone()
            if lock is None or int(lock[0]) < 0:
                raise SnapshotContractError("revision generation already running")
            existing = cursor.execute(
                "SELECT header_json FROM snapshot.monthly_io_revision WHERE checksum=? AND company_id=?",
                checksum, str(revision.scope.company_id),
            ).fetchone()
            if existing is not None:
                if str(existing[0]) != metadata:
                    raise SnapshotContractError("revision identity collision")
                stored_rows = cursor.execute(
                    """SELECT record_kind,record_key,before_checksum,after_json
                       FROM snapshot.monthly_io_revision_change WHERE revision_checksum=? ORDER BY ordinal_no""",
                    checksum,
                ).fetchall()
                decode_revision(str(existing[0]), stored_rows, checksum)
                conn.rollback()
                return checksum
            latest = cursor.execute(
                """SELECT TOP 1 checksum,effective_checksum FROM snapshot.monthly_io_revision
                   WITH (UPDLOCK,HOLDLOCK) WHERE chain_fingerprint=? ORDER BY revision_id DESC""", chain,
            ).fetchone()
            if (str(latest[0]) if latest else None) != revision.parent_checksum:
                raise SnapshotContractError("revision parent changed; recapture required")
            if latest and str(latest[1]) != revision.before_checksum:
                raise SnapshotContractError("revision parent effective checksum mismatch")
            if latest and revision.before_checksum == revision.effective_checksum:
                conn.rollback()
                return str(latest[0])
            cursor.execute(
                """INSERT INTO snapshot.monthly_io_revision
                   (checksum,chain_fingerprint,company_id,evaluation_month,parent_checksum,
                    effective_checksum,header_json,created_by) VALUES (?,?,?,?,?,?,?,?)""",
                checksum, chain, str(revision.scope.company_id), revision.scope.evaluation_month,
                revision.parent_checksum, revision.effective_checksum, metadata, actor,
            )
            # Only changed keys are written; no approved month is UPDATEd or copied.
            for start in range(0, len(rows), 1000):
                cursor.executemany(
                    """INSERT INTO snapshot.monthly_io_revision_change
                       (revision_checksum,ordinal_no,record_kind,record_key,before_checksum,after_json)
                       VALUES (?,?,?,?,?,?)""",
                    [(checksum, ordinal, *rows[ordinal])
                     for ordinal in range(start, min(start + 1000, len(rows)))],
                )
            conn.commit()
            return checksum
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def require_published_revision(self, key, manifest_id, generation, checksum, pin):
        """Require both the named published evaluation and its Exact approval ledger."""
        conn = self._reader()
        try:
            conn.timeout = self.timeout
            cursor = conn.cursor()
            row = cursor.execute(
                """SELECT source_watermark FROM snapshot.manifest
                   WHERE company_id=? AND evaluation_month=? AND manifest_id=? AND generation_no=?
                     AND checksum=? AND scope_fingerprint=? AND profile_fingerprint=?
                     AND algorithm_version=? AND schema_version=? AND snapshot_type=?
                     AND status='published' AND approval_status='approved'""",
                str(key.company_id), key.evaluation_month, manifest_id, generation, checksum,
                key.scope_fingerprint, key.profile_fingerprint, key.algorithm_version,
                key.schema_version, key.snapshot_type,
            ).fetchone()
            if not row or not pin or revision_pin(row[0]) != pin:
                raise SnapshotContractError("published revision pin mismatch")
            verify_snapshot_dependency(cursor, key, manifest_id, generation, checksum, row[0])
        finally:
            conn.close()

    def load_state(self, checksum: str, *, company_id: int,
                   load_bases: Callable[[Any, Any, Any], RevisionState],
                   max_depth: int = 1200) -> tuple[Revision, RevisionState]:
        """Replay a pinned chain from original approved facts; never selects 'latest'."""
        chain = []
        if max_depth <= 0:
            raise SnapshotContractError("revision dependency depth limit invalid")
        seen = set()
        current = checksum
        while current:
            if current in seen or len(chain) >= max_depth:
                raise SnapshotContractError("revision dependency cycle or depth limit")
            seen.add(current)
            revision = self.read(current, company_id=company_id)
            chain.append(revision)
            current = revision.parent_checksum
        if not chain:
            raise SnapshotContractError("revision checksum is required")
        root = chain[-1]
        state = load_bases(root.scope, root.base_pins, root.bootstrap_products)
        parent = None
        verified_bases = {(root.scope, root.base_pins)}
        memberships = {}
        _remember_membership(state.products, memberships)
        for revision in reversed(chain):
            identity = (revision.scope, revision.base_pins)
            if identity not in verified_bases:
                # This revalidates old identities and the newly appended approved month.
                verify = getattr(load_bases,"verify",None)
                if verify is None:
                    load_bases(revision.scope, revision.base_pins, state.products)
                else:
                    verify(revision.scope,revision.base_pins)
                verified_bases.add(identity)
            state = apply_revision(state, revision, expected_parent=parent)
            _remember_membership(state.products, memberships)
            for name, value in state.inputs:
                if name == "membership_proof":
                    _remember_frozen_memberships(value, memberships)
            parent = revision.checksum
        if state.scope.company_id != company_id:
            raise SnapshotContractError("membership company differs from loaded state")
        # Code tuples only, not duplicate trade/Fact payloads; scoped to this repository instance.
        self._membership_cache = ((company_id, checksum, len(chain)), memberships)
        return chain[0], state

    def product_memberships(self, checksum: str, *, company_id: int,
                            max_depth: int = 1200) -> dict[str, tuple[str, ...]]:
        """Recover complete captured sets, not legacy membership from active Facts.

        Every revision checksum and product before-image is checked. A caller must
        still match the returned set to the frozen monthly manifest fingerprint.
        """
        if max_depth <= 0:
            raise SnapshotContractError("membership dependency depth limit invalid")
        cached = getattr(self, "_membership_cache", None)
        if cached and cached[0][:2] == (company_id, checksum):
            if cached[0][2] > max_depth:
                raise SnapshotContractError("membership dependency depth limit")
            return dict(cached[1])
        chain, seen = [], set()
        current = checksum
        identity = None
        while current:
            if current in seen or len(chain) >= max_depth:
                raise SnapshotContractError("membership dependency cycle or depth limit")
            seen.add(current)
            revision = self.read(current, company_id=company_id)
            scope = revision.scope
            key = (scope.company_id, scope.profile_fingerprint, scope.scope_fingerprint, scope.stock_codes)
            if scope.company_id != company_id or identity is not None and key != identity:
                raise SnapshotContractError("membership company/profile scope differs")
            identity = key
            chain.append(revision)
            current = revision.parent_checksum
        if not chain:
            raise SnapshotContractError("membership revision is required")
        products = dict(chain[-1].bootstrap_products)
        if len(products) != len(chain[-1].bootstrap_products):
            raise SnapshotContractError("duplicate membership bootstrap product")
        if any(not isinstance(code, str) or not code or code != code.strip()
               or not isinstance(value, str) or canonical(json.loads(value)) != value
               for code, value in products.items()):
            raise SnapshotContractError("membership bootstrap product invalid")
        result = {}
        def remember():
            _remember_membership(products.items(), result)
        remember()
        for revision in reversed(chain):
            changed = set()
            for change in revision.changes:
                if change.kind == "input" and change.key == "membership_proof" and change.after_json is not None:
                    _remember_frozen_memberships(change.after_json, result)
                if change.kind != "product":
                    continue
                if change.key in changed:
                    raise SnapshotContractError("duplicate membership product change")
                changed.add(change.key)
                prior = digest(products[change.key]) if change.key in products else None
                if prior != change.before_checksum:
                    raise SnapshotContractError("membership product before-image differs")
                if change.after_json is None:
                    if change.key not in products:
                        raise SnapshotContractError("membership deletion has no predecessor")
                    del products[change.key]
                else:
                    if not change.key or change.key != change.key.strip() or canonical(json.loads(change.after_json)) != change.after_json:
                        raise SnapshotContractError("membership product payload invalid")
                    products[change.key] = change.after_json
            remember()
        return result


def revision_pin(watermark: str | None) -> tuple[str, str] | None:
    if not str(watermark or "").startswith("monthly-revision-v1:"):
        return None
    parts = str(watermark).split(":")
    if len(parts) != 3 or any(len(value) != 64 or any(c not in "0123456789abcdef" for c in value)
                              for value in parts[1:]):
        raise SnapshotContractError("revision watermark invalid")
    return parts[1],parts[2]


def record_snapshot_approval(cursor, key, manifest_id, generation, checksum, watermark,
                             proof, actor, reason):
    if str(watermark or "").startswith("profile-replay-v1:"):
        from app.services.monthly_close_profile_replay import record_approval
        return record_approval(cursor, key, manifest_id, generation, checksum, watermark, proof)
    if str(watermark or '').startswith('monthly-close-v1:'):
        from app.services.sql_server_monthly_close_repository import record_approval
        return record_approval(cursor,key,manifest_id,generation,checksum,watermark,proof,actor,reason)
    pin = revision_pin(watermark)
    if pin is None:
        if proof is not None:
            raise SnapshotContractError("revision proof on an unversioned Snapshot")
        return
    if (not proof or proof.get("revision_checksum") != pin[0] or proof.get("effective_checksum") != pin[1]
            or proof.get("exact_checksum") != checksum or proof.get("source_version_exact") != "PASS"):
        raise SnapshotContractError("revision fresh independent Exact is required")
    row = cursor.execute(
        """SELECT header_json,effective_checksum,chain_fingerprint FROM snapshot.monthly_io_revision WITH (HOLDLOCK)
           WHERE checksum=? AND company_id=? AND evaluation_month=?""",
        pin[0],str(key.company_id),key.evaluation_month).fetchone()
    if not row or str(row[1]) != pin[1]:
        raise SnapshotContractError("revision approval dependency missing")
    latest = cursor.execute(
        """SELECT TOP 1 checksum FROM snapshot.monthly_io_revision WITH (UPDLOCK,HOLDLOCK)
           WHERE chain_fingerprint=? ORDER BY revision_id DESC""",str(row[2])).fetchone()
    if not latest or str(latest[0]) != pin[0]:
        raise SnapshotContractError("revision approval dependency is stale")
    scope = json.loads(str(row[0]))["scope"]
    from app.services.dashboard_inventory_frequency_snapshot import scope_fingerprint
    if (scope["scope_fingerprint"] != key.profile_fingerprint
            or scope_fingerprint(scope["stock_codes"]) != key.scope_fingerprint):
        raise SnapshotContractError("revision approval company/Profile/stock mismatch")
    cursor.execute(
        """INSERT INTO snapshot.monthly_io_revision_approval
           (manifest_id,revision_checksum,company_id,generation_no,snapshot_checksum,
            effective_checksum,exact_checksum,approved_by,approval_reason) VALUES (?,?,?,?,?,?,?,?,?)""",
        manifest_id,pin[0],str(key.company_id),generation,checksum,pin[1],proof["exact_checksum"],actor,reason)


def verify_snapshot_dependency(cursor, key, manifest_id, generation, checksum, watermark):
    if str(watermark or "").startswith("profile-replay-v1:"):
        from app.services.monthly_close_profile_replay import verify_dependency
        return verify_dependency(cursor, key, manifest_id, generation, checksum, watermark)
    if str(watermark or '').startswith('monthly-close-v1:'):
        from app.services.sql_server_monthly_close_repository import verify_dependency
        return verify_dependency(cursor,key,manifest_id,generation,checksum,watermark)
    pin = revision_pin(watermark)
    if pin is None:
        return
    row = cursor.execute(
        """SELECT R.effective_checksum FROM snapshot.monthly_io_revision_approval AS A
           INNER JOIN snapshot.monthly_io_revision AS R ON R.checksum=A.revision_checksum
           WHERE A.manifest_id=? AND A.company_id=? AND R.company_id=A.company_id
             AND A.generation_no=? AND A.snapshot_checksum=? AND A.exact_checksum=A.snapshot_checksum
             AND A.revision_checksum=? AND A.effective_checksum=? AND R.effective_checksum=A.effective_checksum
             AND R.evaluation_month=?""",
        manifest_id,str(key.company_id),generation,checksum,pin[0],pin[1],key.evaluation_month).fetchone()
    if not row or str(row[0]) != pin[1]:
        raise SnapshotContractError("approved Snapshot revision dependency is missing or corrupt")
