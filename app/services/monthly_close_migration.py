"""Additive common-close evidence; Migration 012 is deliberately untouched."""

from app.services.ssai_analytics_snapshot_migration import SnapshotMigration

MONTHLY_CLOSE_MIGRATIONS = (
    SnapshotMigration(
        "013_common_monthly_close_v1",
        """
CREATE TABLE snapshot.monthly_close_input (
 checksum CHAR(64) NOT NULL PRIMARY KEY,
 company_id NVARCHAR(128) NOT NULL,
 scope_fingerprint CHAR(64) NOT NULL,
 source_epoch CHAR(64) NOT NULL,
 evaluation_month CHAR(6) NOT NULL,
 parent_checksum CHAR(64) NULL REFERENCES snapshot.monthly_close_input(checksum),
 payload_json NVARCHAR(MAX) NOT NULL CHECK(ISJSON(payload_json)=1),
 created_by NVARCHAR(128) NOT NULL,
 created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME()
);
CREATE INDEX IX_monthly_close_chain ON snapshot.monthly_close_input
 (company_id,scope_fingerprint,source_epoch,created_at DESC,checksum);
CREATE TABLE snapshot.monthly_close_month (
 input_checksum CHAR(64) NOT NULL REFERENCES snapshot.monthly_close_input(checksum),
 company_id NVARCHAR(128) NOT NULL,
 scope_fingerprint CHAR(64) NOT NULL,
 basis_month CHAR(6) NOT NULL,
 month_checksum CHAR(64) NOT NULL,
 product_count INT NOT NULL CHECK(product_count>0),
 fact_checksum CHAR(64) NOT NULL,
 PRIMARY KEY(input_checksum,basis_month)
);
CREATE INDEX IX_monthly_close_month_scope ON snapshot.monthly_close_month
 (company_id,scope_fingerprint,basis_month);
CREATE TABLE snapshot.monthly_close_approval (
 manifest_id BIGINT NOT NULL PRIMARY KEY REFERENCES snapshot.manifest(manifest_id),
 input_checksum CHAR(64) NOT NULL REFERENCES snapshot.monthly_close_input(checksum),
 company_id NVARCHAR(128) NOT NULL,
 generation_no INT NOT NULL,
 snapshot_checksum CHAR(64) NOT NULL,
 exact_checksum CHAR(64) NOT NULL,
 fact_manifest_id BIGINT NOT NULL REFERENCES snapshot.frequency_month_manifest(manifest_id),
 fact_generation_no INT NOT NULL,
 fact_checksum CHAR(64) NOT NULL,
 approved_by NVARCHAR(128) NOT NULL,
 approval_reason NVARCHAR(128) NOT NULL,
 approved_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME(),
 CHECK(snapshot_checksum=exact_checksum)
);
GRANT SELECT ON snapshot.monthly_close_input TO ssai_snapshot_reader;
GRANT SELECT ON snapshot.monthly_close_month TO ssai_snapshot_reader;
GRANT SELECT ON snapshot.monthly_close_approval TO ssai_snapshot_reader;
GRANT SELECT,INSERT ON snapshot.monthly_close_input TO ssai_snapshot_writer;
GRANT SELECT,INSERT ON snapshot.monthly_close_month TO ssai_snapshot_writer;
GRANT SELECT,INSERT ON snapshot.monthly_close_approval TO ssai_snapshot_writer;
DENY UPDATE,DELETE ON snapshot.monthly_close_input TO ssai_snapshot_writer;
DENY UPDATE,DELETE ON snapshot.monthly_close_month TO ssai_snapshot_writer;
DENY UPDATE,DELETE ON snapshot.monthly_close_approval TO ssai_snapshot_writer;
""",
    ),
)

# Keep opt-in. Existing migration checksums and generation numbering stay unchanged.
PROFILE_REPLAY_MIGRATION = SnapshotMigration(
    "014_snapshot_profile_publication",
    """
CREATE UNIQUE NONCLUSTERED INDEX UX_snapshot_manifest_one_published
ON snapshot.manifest (
    company_id, snapshot_type, evaluation_month, scope_fingerprint,
    schema_version, algorithm_version, profile_fingerprint
)
WHERE status='published'
WITH (DROP_EXISTING=ON);

CREATE TABLE snapshot.profile_replay_approval (
 manifest_id BIGINT NOT NULL PRIMARY KEY REFERENCES snapshot.manifest(manifest_id),
 parent_manifest_id BIGINT NOT NULL REFERENCES snapshot.monthly_close_approval(manifest_id),
 company_id NVARCHAR(128) NOT NULL,
 generation_no INT NOT NULL,
 snapshot_checksum CHAR(64) NOT NULL,
 evidence_json NVARCHAR(4000) NOT NULL CHECK(ISJSON(evidence_json)=1),
 CHECK(manifest_id<>parent_manifest_id)
);
GRANT SELECT ON snapshot.profile_replay_approval TO ssai_snapshot_reader;
GRANT SELECT,INSERT ON snapshot.profile_replay_approval TO ssai_snapshot_writer;
DENY UPDATE,DELETE ON snapshot.profile_replay_approval TO ssai_snapshot_writer;
""",
)
