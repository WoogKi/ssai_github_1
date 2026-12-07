"""Opt-in additive migration; never applied by importing or ordinary month-close."""

from app.services.ssai_analytics_snapshot_migration import SnapshotMigration


MONTHLY_IO_REVISION_MIGRATIONS = (SnapshotMigration("012_monthly_io_revision_v1", """
CREATE TABLE snapshot.monthly_io_revision (
    revision_id BIGINT IDENTITY(1,1) NOT NULL PRIMARY KEY,
    checksum CHAR(64) NOT NULL UNIQUE,
    chain_fingerprint CHAR(64) NOT NULL,
    company_id NVARCHAR(128) NOT NULL,
    evaluation_month CHAR(6) NOT NULL,
    parent_checksum CHAR(64) NULL REFERENCES snapshot.monthly_io_revision(checksum),
    effective_checksum CHAR(64) NOT NULL,
    header_json NVARCHAR(MAX) NOT NULL CHECK (ISJSON(header_json)=1),
    created_by NVARCHAR(128) NOT NULL,
    created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME()
);
CREATE INDEX IX_monthly_io_revision_chain
    ON snapshot.monthly_io_revision(chain_fingerprint,revision_id DESC);
CREATE TABLE snapshot.monthly_io_revision_change (
    revision_checksum CHAR(64) NOT NULL REFERENCES snapshot.monthly_io_revision(checksum),
    ordinal_no INT NOT NULL,
    record_kind VARCHAR(8) NOT NULL CHECK (record_kind IN ('product','fact','trade','input')),
    record_key NVARCHAR(1024) NOT NULL,
    before_checksum CHAR(64) NULL,
    after_json NVARCHAR(MAX) NULL CHECK (after_json IS NULL OR ISJSON(after_json)=1),
    PRIMARY KEY (revision_checksum,ordinal_no)
);
CREATE TABLE snapshot.monthly_io_revision_approval (
    manifest_id BIGINT NOT NULL PRIMARY KEY REFERENCES snapshot.manifest(manifest_id),
    revision_checksum CHAR(64) NOT NULL REFERENCES snapshot.monthly_io_revision(checksum),
    company_id NVARCHAR(128) NOT NULL,
    generation_no INT NOT NULL,
    snapshot_checksum CHAR(64) NOT NULL,
    effective_checksum CHAR(64) NOT NULL,
    exact_checksum CHAR(64) NOT NULL,
    approved_by NVARCHAR(128) NOT NULL,
    approval_reason NVARCHAR(128) NOT NULL,
    approved_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME(),
    CHECK (snapshot_checksum=exact_checksum)
);
GRANT SELECT ON snapshot.monthly_io_revision TO ssai_snapshot_reader;
GRANT SELECT ON snapshot.monthly_io_revision_change TO ssai_snapshot_reader;
GRANT SELECT ON snapshot.monthly_io_revision_approval TO ssai_snapshot_reader;
GRANT SELECT, INSERT ON snapshot.monthly_io_revision TO ssai_snapshot_writer;
GRANT SELECT, INSERT ON snapshot.monthly_io_revision_change TO ssai_snapshot_writer;
GRANT SELECT, INSERT ON snapshot.monthly_io_revision_approval TO ssai_snapshot_writer;
DENY UPDATE, DELETE ON snapshot.monthly_io_revision TO ssai_snapshot_writer;
DENY UPDATE, DELETE ON snapshot.monthly_io_revision_change TO ssai_snapshot_writer;
DENY UPDATE, DELETE ON snapshot.monthly_io_revision_approval TO ssai_snapshot_writer;
"""),)
