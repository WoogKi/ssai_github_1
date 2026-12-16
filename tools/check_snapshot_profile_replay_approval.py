"""DB-free regression for the profile-scoped approval and frozen lineage checks."""
from dataclasses import asdict, replace
import re
import sqlite3
import sys
from pathlib import Path
from unittest import TestCase, main
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.services import monthly_close_profile_replay as replay  # noqa: E402
from app.services.dashboard_inventory_frequency_snapshot import SnapshotContractError  # noqa: E402
from app.services.monthly_close_migration import PROFILE_REPLAY_MIGRATION  # noqa: E402
from app.services.sql_server_monthly_io_revision_repository import (  # noqa: E402
    record_snapshot_approval, verify_snapshot_dependency,
)
from app.services.sql_server_snapshot_repository import SqlServerSnapshotRepository  # noqa: E402
from app.services.ssai_analytics_snapshot_migration import snapshot_migrations  # noqa: E402
from tools.check_snapshot_relational_authority import _snapshot  # noqa: E402


class Fixture:
    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.db.execute("ATTACH DATABASE ':memory:' AS snapshot")
        self.db.executescript("""
            CREATE TABLE snapshot.manifest(manifest_id INTEGER PRIMARY KEY, company_id TEXT,snapshot_type TEXT,
                evaluation_month TEXT,basis_to TEXT,scope_fingerprint TEXT,schema_version TEXT,algorithm_version TEXT,
                generation_no INTEGER,profile_fingerprint TEXT,status TEXT,approval_status TEXT,checksum TEXT,
                source_watermark TEXT,storage_representation TEXT,superseded_at TEXT,approved_at TEXT,
                published_at TEXT,approved_by TEXT,approval_reason TEXT);
            CREATE TABLE snapshot.payload(manifest_id INTEGER,payload_json TEXT,storage_checksum TEXT,payload_size INTEGER);
            CREATE TABLE snapshot.schema_migrations(migration_id TEXT,migration_checksum TEXT);
            CREATE TABLE snapshot.monthly_close_input(checksum TEXT,company_id TEXT,scope_fingerprint TEXT,evaluation_month TEXT);
            CREATE TABLE snapshot.monthly_close_approval(manifest_id INTEGER,company_id TEXT,generation_no INTEGER,
                snapshot_checksum TEXT,exact_checksum TEXT,input_checksum TEXT,fact_manifest_id INTEGER,
                fact_generation_no INTEGER,fact_checksum TEXT);
            CREATE TABLE snapshot.frequency_month_manifest(manifest_id INTEGER,company_id TEXT,generation_no INTEGER,
                checksum TEXT,scope_fingerprint TEXT,basis_month TEXT,status TEXT,approval_status TEXT);
            CREATE TABLE snapshot.profile_replay_approval(manifest_id INTEGER PRIMARY KEY,parent_manifest_id INTEGER,
                company_id TEXT,generation_no INTEGER,snapshot_checksum TEXT,evidence_json TEXT);
        """)
        self.commit = self.db.commit
        self.rollback = self.db.rollback

    def cursor(self):
        return self

    def execute(self, sql, *params):
        cleaned = re.sub(r" WITH \((?:UPDLOCK,\s*)?HOLDLOCK\)", "", sql)
        cleaned = cleaned.replace("SYSUTCDATETIME()", "CURRENT_TIMESTAMP").replace("LEFT(P.basis_to,6)", "SUBSTR(P.basis_to,1,6)")
        if "COL_LENGTH" in cleaned:
            cleaned = "SELECT 64"
        return self.db.execute(cleaned, params)

    def close(self):
        pass


class ProfileReplayTests(TestCase):
    def setUp(self):
        self.fixture = Fixture()
        self.db = self.fixture.db
        self.addCleanup(self.db.close)
        source = _snapshot()
        self.key = replace(source.key, profile_fingerprint="f"*64)
        self.pinned = {"kind": "frozen_profile_projection_v1", "company_id": int(self.key.company_id),
                       "key": asdict(self.key), "source_input_checksum": "a"*64,
                       "source_manifest": [1, 1, "b"*64]}
        self.watermark = replay.PREFIX + replay._digest(self.pinned)
        self.native = replace(source, key=self.key, checksum="d"*64, source_watermark=self.watermark)
        self.proof = {"profile_replay": self.pinned, "exact_checksum": self.native.checksum,
                      "parent_fact": [5, 1, "c"*64]}
        self.old_profile = "e"*64
        self.manifest(1, 1, self.old_profile, "published", "b"*64, "monthly-close-v1:"+"a"*64)
        self.manifest(2, 2, self.key.profile_fingerprint, "draft", self.native.checksum, self.watermark)
        self.db.execute("INSERT INTO snapshot.monthly_close_input VALUES (?,?,?,?)",
                        ("a"*64,self.key.company_id,self.old_profile,self.key.evaluation_month))
        self.db.execute("INSERT INTO snapshot.monthly_close_approval VALUES (?,?,?,?,?,?,?,?,?)",
                        (1,self.key.company_id,1,"b"*64,"b"*64,"a"*64,5,1,"c"*64))
        self.db.execute("INSERT INTO snapshot.frequency_month_manifest VALUES (?,?,?,?,?,?,?,?)",
                        (5,self.key.company_id,1,"c"*64,self.old_profile,self.native.basis_to[:6],"published","approved"))
        self.db.commit()

    def manifest(self, mid, gen, profile, status, checksum, watermark):
        k = self.key
        self.db.execute("""INSERT INTO snapshot.manifest
          (manifest_id,company_id,snapshot_type,evaluation_month,basis_to,scope_fingerprint,schema_version,algorithm_version,
           generation_no,profile_fingerprint,status,approval_status,checksum,source_watermark,storage_representation)
          VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (mid,k.company_id,k.snapshot_type,k.evaluation_month,self.native.basis_to,k.scope_fingerprint,k.schema_version,
             k.algorithm_version,gen,profile,status,"approved" if status=="published" else "pending",checksum,watermark,
             "relational_frequency_v1"))

    def install_schema(self):
        sql = PROFILE_REPLAY_MIGRATION.sql
        self.assertIn("algorithm_version, profile_fingerprint", sql)
        self.db.execute("""CREATE UNIQUE INDEX snapshot.one_published ON manifest
            (company_id,snapshot_type,evaluation_month,scope_fingerprint,schema_version,algorithm_version,profile_fingerprint)
            WHERE status='published'""")
        self.db.execute("INSERT INTO snapshot.schema_migrations VALUES (?,?)",
                        (PROFILE_REPLAY_MIGRATION.migration_id,PROFILE_REPLAY_MIGRATION.checksum))
        self.db.commit()

    def approve(self, proof):
        repository = SqlServerSnapshotRepository(reader_connection_factory=lambda: self.fixture,
                                                  writer_connection_factory=lambda: self.fixture)
        with patch.object(repository, "_load_relational_snapshot", return_value=(self.native, None)), \
             patch("app.services.sql_server_snapshot_repository.validate_relational_frequency_snapshot"):
            return repository.approve_checked(self.key,2,expected_checksum=self.native.checksum,approved_by="tester",
                                              approval_reason="fixture",revision_proof=proof)

    def test_dual_profile_publication(self):
        self.manifest(3,3,self.key.profile_fingerprint,"published","3"*64,None)
        self.install_schema()
        self.approve(self.proof)
        self.assertEqual(self.db.execute("SELECT manifest_id,status FROM snapshot.manifest ORDER BY manifest_id").fetchall(),
                         [(1,"published"),(2,"published"),(3,"superseded")])
        verify_snapshot_dependency(self.fixture,self.key,2,2,self.native.checksum,self.watermark)

    def test_migration_opt_in_and_gate(self):
        self.assertNotIn(PROFILE_REPLAY_MIGRATION,snapshot_migrations(include_common_close=True))
        self.assertIs(snapshot_migrations(include_profile_publication=True)[-1],PROFILE_REPLAY_MIGRATION)
        with self.assertRaisesRegex(SnapshotContractError,"MIGRATION_014_REQUIRED"):
            self.approve(self.proof)
        self.assertEqual(self.db.execute("SELECT status FROM snapshot.manifest WHERE manifest_id=2").fetchone(),("draft",))

    def test_missing_or_modified_evidence(self):
        self.install_schema()
        for proof in (None, {**self.proof,"exact_checksum":"0"*64},
                      {**self.proof,"profile_replay":{**self.pinned,"source_cutoff":"20300101"}},
                      {**self.proof,"parent_fact":[9,1,"c"*64]}):
            with self.subTest(proof=proof), self.assertRaises(SnapshotContractError):
                self.approve(proof)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM snapshot.profile_replay_approval").fetchone(),(0,))

    def test_wrong_company_and_invalid_parent(self):
        self.install_schema()
        with self.assertRaises(SnapshotContractError):
            record_snapshot_approval(self.fixture,replace(self.key,company_id="7"),2,2,
                                     self.native.checksum,self.watermark,self.proof,"tester","fixture")
        self.db.execute("UPDATE snapshot.manifest SET status='invalidated' WHERE manifest_id=1")
        self.db.commit()
        with self.assertRaisesRegex(SnapshotContractError,"parent or approved Fact"):
            self.approve(self.proof)

    def test_reader_rejects_missing_or_changed_approval_dependency(self):
        self.install_schema()
        with self.assertRaisesRegex(SnapshotContractError,"dependency is missing"):
            verify_snapshot_dependency(self.fixture,self.key,2,2,self.native.checksum,self.watermark)
        self.approve(self.proof)
        self.db.execute("UPDATE snapshot.frequency_month_manifest SET checksum=? WHERE manifest_id=5", ("1"*64,))
        with self.assertRaisesRegex(SnapshotContractError,"parent or approved Fact"):
            verify_snapshot_dependency(self.fixture,self.key,2,2,self.native.checksum,self.watermark)

    def test_legacy_approval_does_not_replace_a_profiled_generation(self):
        self.manifest(3,3,None,"published","3"*64,None)
        self.manifest(4,4,None,"draft","4"*64,None)
        self.install_schema()
        key = replace(self.key,profile_fingerprint="")
        native = replace(self.native,key=key,checksum="4"*64,source_watermark=None)
        repository = SqlServerSnapshotRepository(reader_connection_factory=lambda: self.fixture,
                                                  writer_connection_factory=lambda: self.fixture)
        with patch.object(repository,"_load_relational_snapshot",return_value=(native,None)), \
             patch("app.services.sql_server_snapshot_repository.validate_relational_frequency_snapshot"):
            repository.approve_checked(key,4,expected_checksum=native.checksum,approved_by="tester",approval_reason="fixture")
        self.assertEqual(self.db.execute("SELECT manifest_id,status FROM snapshot.manifest ORDER BY manifest_id").fetchall(),
                         [(1,"published"),(2,"draft"),(3,"superseded"),(4,"published")])


if __name__ == "__main__":
    main(verbosity=2)
