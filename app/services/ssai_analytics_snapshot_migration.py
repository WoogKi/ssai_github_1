from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any


MIGRATION_SESSION_OPTIONS = (
    ("ANSI_NULLS", 1),
    ("ANSI_PADDING", 1),
    ("ANSI_WARNINGS", 1),
    ("ARITHABORT", 1),
    ("CONCAT_NULL_YIELDS_NULL", 1),
    ("QUOTED_IDENTIFIER", 1),
    ("NUMERIC_ROUNDABORT", 0),
)
MIGRATION_SESSION_SET_SQL = """
SET ANSI_NULLS ON;
SET ANSI_PADDING ON;
SET ANSI_WARNINGS ON;
SET ARITHABORT ON;
SET CONCAT_NULL_YIELDS_NULL ON;
SET QUOTED_IDENTIFIER ON;
SET NUMERIC_ROUNDABORT OFF;
"""
MIGRATION_SESSION_PROPERTIES_SQL = """
SELECT
    CAST(SESSIONPROPERTY('ANSI_NULLS') AS int),
    CAST(SESSIONPROPERTY('ANSI_PADDING') AS int),
    CAST(SESSIONPROPERTY('ANSI_WARNINGS') AS int),
    CAST(SESSIONPROPERTY('ARITHABORT') AS int),
    CAST(SESSIONPROPERTY('CONCAT_NULL_YIELDS_NULL') AS int),
    CAST(SESSIONPROPERTY('QUOTED_IDENTIFIER') AS int),
    CAST(SESSIONPROPERTY('NUMERIC_ROUNDABORT') AS int)
"""


class SnapshotMigrationError(RuntimeError):
    """Migration failure with its exact transactional stage preserved."""

    def __init__(self, migration_id: str, cause: Exception) -> None:
        self.migration_id = str(migration_id)
        self.cause = cause
        super().__init__(f"snapshot migration failed at {self.migration_id}: {type(cause).__name__}")

@dataclass(frozen=True)
class SnapshotMigration:
    migration_id: str
    sql: str

    @property
    def checksum(self) -> str:
        return hashlib.sha256(self.sql.encode("utf-8")).hexdigest()


ENSURE_LEDGER_SQL = """
IF SCHEMA_ID(N'snapshot') IS NULL EXEC(N'CREATE SCHEMA snapshot');
IF OBJECT_ID(N'snapshot.schema_migrations', N'U') IS NULL
BEGIN
    CREATE TABLE snapshot.schema_migrations (
        migration_id NVARCHAR(100) NOT NULL PRIMARY KEY,
        migration_checksum CHAR(64) NOT NULL,
        applied_at DATETIME2(3) NOT NULL CONSTRAINT DF_snapshot_migrations_applied_at DEFAULT SYSUTCDATETIME(),
        applied_by NVARCHAR(128) NOT NULL
    );
END;
"""


MIGRATION_001_SQL = """
CREATE TABLE snapshot.manifest (
    manifest_id BIGINT IDENTITY(1,1) NOT NULL CONSTRAINT PK_snapshot_manifest PRIMARY KEY,
    company_id NVARCHAR(128) NOT NULL,
    snapshot_type NVARCHAR(100) NOT NULL,
    evaluation_month CHAR(6) NOT NULL,
    basis_from CHAR(8) NOT NULL,
    basis_to CHAR(8) NOT NULL,
    scope_fingerprint CHAR(64) NOT NULL,
    schema_version NVARCHAR(32) NOT NULL,
    algorithm_version NVARCHAR(64) NOT NULL,
    generation_no INT NOT NULL,
    status VARCHAR(20) NOT NULL,
    approval_status VARCHAR(20) NOT NULL,
    source_watermark NVARCHAR(256) NULL,
    source_watermark_status VARCHAR(24) NOT NULL,
    source_fingerprint CHAR(64) NOT NULL,
    item_count BIGINT NOT NULL,
    payload_size BIGINT NOT NULL,
    checksum CHAR(64) NOT NULL,
    created_at DATETIME2(3) NOT NULL CONSTRAINT DF_snapshot_manifest_created_at DEFAULT SYSUTCDATETIME(),
    created_by NVARCHAR(128) NOT NULL,
    approved_at DATETIME2(3) NULL,
    approved_by NVARCHAR(128) NULL,
    approval_reason NVARCHAR(500) NULL,
    published_at DATETIME2(3) NULL,
    superseded_at DATETIME2(3) NULL,
    invalidated_at DATETIME2(3) NULL,
    invalidated_by NVARCHAR(128) NULL,
    failure_reason NVARCHAR(1000) NULL,
    CONSTRAINT UQ_snapshot_manifest_generation UNIQUE (
        company_id, snapshot_type, evaluation_month, scope_fingerprint,
        schema_version, algorithm_version, generation_no
    ),
    CONSTRAINT CK_snapshot_manifest_status CHECK (
        status IN ('draft','published','superseded','invalidated','failed')
    ),
    CONSTRAINT CK_snapshot_manifest_approval CHECK (
        approval_status IN ('pending','approved','rejected')
    ),
    CONSTRAINT CK_snapshot_manifest_counts CHECK (
        generation_no > 0 AND item_count >= 0 AND payload_size > 0
    )
);

CREATE UNIQUE INDEX UX_snapshot_manifest_one_published
ON snapshot.manifest (
    company_id, snapshot_type, evaluation_month, scope_fingerprint,
    schema_version, algorithm_version
)
WHERE status = 'published';

CREATE INDEX IX_snapshot_manifest_lookup
ON snapshot.manifest (
    company_id, snapshot_type, evaluation_month, scope_fingerprint,
    schema_version, algorithm_version, status, generation_no DESC
)
INCLUDE (manifest_id, approval_status, checksum, payload_size, approved_at, approved_by);

CREATE INDEX IX_snapshot_manifest_operations
ON snapshot.manifest (status, created_at, company_id, evaluation_month);

CREATE TABLE snapshot.payload (
    manifest_id BIGINT NOT NULL CONSTRAINT PK_snapshot_payload PRIMARY KEY,
    payload_json NVARCHAR(MAX) NOT NULL,
    storage_checksum CHAR(64) NOT NULL,
    payload_size BIGINT NOT NULL,
    created_at DATETIME2(3) NOT NULL CONSTRAINT DF_snapshot_payload_created_at DEFAULT SYSUTCDATETIME(),
    CONSTRAINT FK_snapshot_payload_manifest FOREIGN KEY (manifest_id)
        REFERENCES snapshot.manifest(manifest_id),
    CONSTRAINT CK_snapshot_payload_size CHECK (payload_size > 0)
);

IF DATABASE_PRINCIPAL_ID(N'ssai_snapshot_reader') IS NULL
    CREATE ROLE [ssai_snapshot_reader] AUTHORIZATION [dbo];
IF DATABASE_PRINCIPAL_ID(N'ssai_snapshot_writer') IS NULL
    CREATE ROLE [ssai_snapshot_writer] AUTHORIZATION [dbo];

GRANT SELECT ON SCHEMA::snapshot TO [ssai_snapshot_reader];
GRANT SELECT ON SCHEMA::snapshot TO [ssai_snapshot_writer];
GRANT INSERT, UPDATE ON OBJECT::snapshot.manifest TO [ssai_snapshot_writer];
GRANT INSERT ON OBJECT::snapshot.payload TO [ssai_snapshot_writer];
"""


MIGRATION_002_SQL = """
CREATE TABLE snapshot.frequency_product (
    manifest_id BIGINT NOT NULL,
    product_code NVARCHAR(128) NOT NULL,
    occurrence_count_3m BIGINT NOT NULL,
    frequency_grade CHAR(1) NOT NULL,
    data_status VARCHAR(20) NOT NULL,
    row_checksum CHAR(64) NOT NULL,
    CONSTRAINT PK_snapshot_frequency_product PRIMARY KEY (manifest_id, product_code),
    CONSTRAINT FK_snapshot_frequency_product_manifest FOREIGN KEY (manifest_id)
        REFERENCES snapshot.manifest(manifest_id),
    CONSTRAINT CK_snapshot_frequency_product_count CHECK (occurrence_count_3m >= 0),
    CONSTRAINT CK_snapshot_frequency_product_grade CHECK (frequency_grade IN ('A','B','C','D','E','X')),
    CONSTRAINT CK_snapshot_frequency_product_status CHECK (data_status = 'ready')
);

CREATE INDEX IX_snapshot_frequency_product_grade
ON snapshot.frequency_product (manifest_id, frequency_grade, product_code)
INCLUDE (occurrence_count_3m, data_status, row_checksum);

CREATE TABLE snapshot.frequency_projection (
    manifest_id BIGINT NOT NULL,
    frequency_grade CHAR(1) NOT NULL,
    expected_product_count BIGINT NOT NULL,
    projection_checksum CHAR(64) NOT NULL,
    CONSTRAINT PK_snapshot_frequency_projection PRIMARY KEY (manifest_id, frequency_grade),
    CONSTRAINT FK_snapshot_frequency_projection_manifest FOREIGN KEY (manifest_id)
        REFERENCES snapshot.manifest(manifest_id),
    CONSTRAINT CK_snapshot_frequency_projection_grade CHECK (frequency_grade IN ('A','B','C','D','E','X')),
    CONSTRAINT CK_snapshot_frequency_projection_count CHECK (expected_product_count >= 0)
);

GRANT SELECT ON OBJECT::snapshot.frequency_product TO [ssai_snapshot_reader];
GRANT SELECT ON OBJECT::snapshot.frequency_projection TO [ssai_snapshot_reader];
GRANT SELECT ON OBJECT::snapshot.frequency_product TO [ssai_snapshot_writer];
GRANT SELECT ON OBJECT::snapshot.frequency_projection TO [ssai_snapshot_writer];
GRANT INSERT ON OBJECT::snapshot.frequency_product TO [ssai_snapshot_writer];
GRANT INSERT ON OBJECT::snapshot.frequency_projection TO [ssai_snapshot_writer];
"""


MIGRATION_003_SQL = """
ALTER TABLE snapshot.manifest ADD storage_representation VARCHAR(32) NOT NULL
    CONSTRAINT DF_snapshot_manifest_representation DEFAULT 'legacy_json_v1';
ALTER TABLE snapshot.manifest ADD scope_mode VARCHAR(12) NULL;
ALTER TABLE snapshot.manifest ADD fingerprint_contract_version INT NULL;
ALTER TABLE snapshot.manifest ADD fingerprint_mode VARCHAR(32) NULL;

-- SQL Server compiles a batch against its pre-ALTER schema.  Keep these
-- constraints in a separately compiled statement because they use the new
-- storage_representation column added above.
EXEC(N'
ALTER TABLE snapshot.manifest DROP CONSTRAINT CK_snapshot_manifest_counts;
ALTER TABLE snapshot.manifest ADD CONSTRAINT CK_snapshot_manifest_counts CHECK (
    generation_no > 0 AND item_count >= 0 AND payload_size >= 0
    AND ((storage_representation = ''legacy_json_v1'' AND payload_size > 0)
      OR (storage_representation = ''relational_frequency_v1'' AND payload_size = 0))
);
ALTER TABLE snapshot.manifest ADD CONSTRAINT CK_snapshot_manifest_representation CHECK (
    storage_representation IN (''legacy_json_v1'', ''relational_frequency_v1'')
);
');

CREATE TABLE snapshot.frequency_monthly_activity (
    manifest_id BIGINT NOT NULL,
    month CHAR(6) NOT NULL,
    product_code NVARCHAR(128) NOT NULL,
    stock_code NVARCHAR(128) NOT NULL,
    occurrence_count BIGINT NOT NULL,
    outbound_quantity BIGINT NOT NULL,
    outbound_day_count BIGINT NOT NULL,
    row_checksum CHAR(64) NOT NULL,
    CONSTRAINT PK_snapshot_frequency_monthly_activity PRIMARY KEY (manifest_id, month, product_code, stock_code),
    CONSTRAINT FK_snapshot_frequency_monthly_activity_manifest FOREIGN KEY (manifest_id)
        REFERENCES snapshot.manifest(manifest_id),
    CONSTRAINT CK_snapshot_frequency_monthly_activity_values CHECK (
        occurrence_count > 0 AND outbound_quantity > 0 AND outbound_day_count > 0 AND outbound_day_count <= occurrence_count
    )
);

CREATE TABLE snapshot.frequency_scope_stock (
    manifest_id BIGINT NOT NULL,
    stock_code NVARCHAR(128) NOT NULL,
    CONSTRAINT PK_snapshot_frequency_scope_stock PRIMARY KEY (manifest_id, stock_code),
    CONSTRAINT FK_snapshot_frequency_scope_stock_manifest FOREIGN KEY (manifest_id)
        REFERENCES snapshot.manifest(manifest_id)
);

CREATE TABLE snapshot.frequency_source_contract (
    manifest_id BIGINT NOT NULL CONSTRAINT PK_snapshot_frequency_source_contract PRIMARY KEY,
    source_table NVARCHAR(128) NOT NULL,
    io_gu_gcode CHAR(4) NOT NULL,
    normal_tcode_from CHAR(3) NOT NULL,
    normal_tcode_to CHAR(3) NOT NULL,
    event_key_fields NVARCHAR(256) NOT NULL,
    positive_quantity_expression NVARCHAR(256) NOT NULL,
    return_tcode_from CHAR(3) NOT NULL,
    return_tcode_to CHAR(3) NOT NULL,
    returns_are_netted BIT NOT NULL,
    flag_exclusion_fields NVARCHAR(256) NOT NULL,
    non_exclusion_flag_fields NVARCHAR(512) NOT NULL,
    universe_mode NVARCHAR(128) NOT NULL,
    dashboard_product_filters NVARCHAR(128) NOT NULL,
    include_rd04_del_flag_e BIT NOT NULL,
    fingerprint_contract_version INT NOT NULL,
    fingerprint_mode NVARCHAR(64) NOT NULL,
    contract_checksum CHAR(64) NOT NULL,
    CONSTRAINT FK_snapshot_frequency_source_contract_manifest FOREIGN KEY (manifest_id)
        REFERENCES snapshot.manifest(manifest_id)
);

CREATE TABLE snapshot.frequency_source_diagnostics (
    manifest_id BIGINT NOT NULL CONSTRAINT PK_snapshot_frequency_source_diagnostics PRIMARY KEY,
    diagnostic_contract_version INT NOT NULL,
    source_row_count BIGINT NOT NULL,
    normal_positive_accepted_row_count BIGINT NOT NULL,
    normal_positive_duplicate_row_count BIGINT NOT NULL,
    normal_positive_conflicting_row_count BIGINT NOT NULL,
    normal_positive_missing_key_row_count BIGINT NOT NULL,
    normal_positive_nonintegral_row_count BIGINT NOT NULL,
    normal_nonpositive_row_count BIGINT NOT NULL,
    return_positive_row_count BIGINT NOT NULL,
    return_nonpositive_row_count BIGINT NOT NULL,
    other_tcode_row_count BIGINT NOT NULL,
    normal_positive_row_count BIGINT NOT NULL,
    distinct_normal_event_count BIGINT NOT NULL,
    conflicting_event_count BIGINT NOT NULL,
    ignored_product_event_count BIGINT NOT NULL,
    row_checksum CHAR(64) NOT NULL,
    CONSTRAINT FK_snapshot_frequency_source_diagnostics_manifest FOREIGN KEY (manifest_id)
        REFERENCES snapshot.manifest(manifest_id)
);

CREATE INDEX IX_snapshot_frequency_monthly_activity_product
ON snapshot.frequency_monthly_activity (manifest_id, product_code, month, stock_code);

GRANT SELECT ON OBJECT::snapshot.frequency_monthly_activity TO [ssai_snapshot_reader];
GRANT SELECT ON OBJECT::snapshot.frequency_scope_stock TO [ssai_snapshot_reader];
GRANT SELECT ON OBJECT::snapshot.frequency_source_contract TO [ssai_snapshot_reader];
GRANT SELECT ON OBJECT::snapshot.frequency_source_diagnostics TO [ssai_snapshot_reader];
GRANT SELECT, INSERT ON OBJECT::snapshot.frequency_monthly_activity TO [ssai_snapshot_writer];
GRANT SELECT, INSERT ON OBJECT::snapshot.frequency_scope_stock TO [ssai_snapshot_writer];
GRANT SELECT, INSERT ON OBJECT::snapshot.frequency_source_contract TO [ssai_snapshot_writer];
GRANT SELECT, INSERT ON OBJECT::snapshot.frequency_source_diagnostics TO [ssai_snapshot_writer];
"""


MIGRATION_004_SQL = """
CREATE TABLE snapshot.frequency_month_manifest (
    manifest_id BIGINT IDENTITY(1,1) NOT NULL CONSTRAINT PK_snapshot_frequency_month_manifest PRIMARY KEY,
    company_id NVARCHAR(128) NOT NULL,
    basis_month CHAR(6) NOT NULL,
    basis_from CHAR(8) NOT NULL,
    basis_to CHAR(8) NOT NULL,
    scope_fingerprint CHAR(64) NOT NULL,
    product_universe_fingerprint CHAR(64) NOT NULL,
    product_count BIGINT NOT NULL,
    schema_version NVARCHAR(32) NOT NULL,
    algorithm_version NVARCHAR(64) NOT NULL,
    generation_no INT NOT NULL,
    status VARCHAR(20) NOT NULL,
    approval_status VARCHAR(20) NOT NULL,
    source_watermark NVARCHAR(256) NULL,
    source_watermark_status VARCHAR(24) NOT NULL,
    source_fingerprint CHAR(64) NOT NULL,
    source_row_count BIGINT NOT NULL,
    event_count BIGINT NOT NULL,
    fact_count BIGINT NOT NULL,
    lifecycle_count BIGINT NOT NULL,
    checksum CHAR(64) NOT NULL,
    created_at DATETIME2(3) NOT NULL CONSTRAINT DF_snapshot_frequency_month_manifest_created_at DEFAULT SYSUTCDATETIME(),
    created_by NVARCHAR(128) NOT NULL,
    approved_at DATETIME2(3) NULL,
    approved_by NVARCHAR(128) NULL,
    approval_reason NVARCHAR(500) NULL,
    published_at DATETIME2(3) NULL,
    superseded_at DATETIME2(3) NULL,
    CONSTRAINT UQ_snapshot_frequency_month_manifest_generation UNIQUE (
        company_id, basis_month, scope_fingerprint, schema_version, algorithm_version, generation_no
    ),
    CONSTRAINT CK_snapshot_frequency_month_manifest_status CHECK (
        status IN ('draft','published','superseded','invalidated','failed')
    ),
    CONSTRAINT CK_snapshot_frequency_month_manifest_approval CHECK (
        approval_status IN ('pending','approved','rejected')
    ),
    CONSTRAINT CK_snapshot_frequency_month_manifest_counts CHECK (
        generation_no > 0 AND product_count >= 0 AND source_row_count >= 0
        AND event_count >= 0 AND fact_count >= 0 AND lifecycle_count >= 0
    )
);

CREATE UNIQUE INDEX UX_snapshot_frequency_month_one_published
ON snapshot.frequency_month_manifest (
    company_id, basis_month, scope_fingerprint, schema_version, algorithm_version
)
WHERE status = 'published';

CREATE INDEX IX_snapshot_frequency_month_manifest_lookup
ON snapshot.frequency_month_manifest (
    company_id, basis_month, scope_fingerprint, schema_version, algorithm_version,
    status, generation_no DESC
)
INCLUDE (manifest_id, approval_status, checksum, approved_at, source_fingerprint);

CREATE TABLE snapshot.frequency_month_scope_stock (
    manifest_id BIGINT NOT NULL,
    stock_code NVARCHAR(128) NOT NULL,
    CONSTRAINT PK_snapshot_frequency_month_scope_stock PRIMARY KEY (manifest_id, stock_code),
    CONSTRAINT FK_snapshot_frequency_month_scope_stock_manifest FOREIGN KEY (manifest_id)
        REFERENCES snapshot.frequency_month_manifest(manifest_id)
);

CREATE TABLE snapshot.frequency_month_fact (
    manifest_id BIGINT NOT NULL,
    product_code NVARCHAR(128) NOT NULL,
    stock_code NVARCHAR(128) NOT NULL,
    occurrence_count BIGINT NOT NULL,
    outbound_quantity BIGINT NOT NULL,
    outbound_day_count BIGINT NOT NULL,
    row_checksum CHAR(64) NOT NULL,
    CONSTRAINT PK_snapshot_frequency_month_fact PRIMARY KEY (manifest_id, product_code, stock_code),
    CONSTRAINT FK_snapshot_frequency_month_fact_manifest FOREIGN KEY (manifest_id)
        REFERENCES snapshot.frequency_month_manifest(manifest_id),
    CONSTRAINT CK_snapshot_frequency_month_fact_values CHECK (
        occurrence_count > 0 AND outbound_quantity > 0
        AND outbound_day_count > 0 AND outbound_day_count <= occurrence_count
    )
);

CREATE TABLE snapshot.frequency_month_source_diagnostics (
    manifest_id BIGINT NOT NULL CONSTRAINT PK_snapshot_frequency_month_source_diagnostics PRIMARY KEY,
    diagnostic_contract_version INT NOT NULL,
    source_row_count BIGINT NOT NULL,
    normal_positive_accepted_row_count BIGINT NOT NULL,
    normal_positive_duplicate_row_count BIGINT NOT NULL,
    normal_positive_conflicting_row_count BIGINT NOT NULL,
    normal_positive_missing_key_row_count BIGINT NOT NULL,
    normal_positive_nonintegral_row_count BIGINT NOT NULL,
    normal_nonpositive_row_count BIGINT NOT NULL,
    return_positive_row_count BIGINT NOT NULL,
    return_nonpositive_row_count BIGINT NOT NULL,
    other_tcode_row_count BIGINT NOT NULL,
    normal_positive_row_count BIGINT NOT NULL,
    distinct_normal_event_count BIGINT NOT NULL,
    conflicting_event_count BIGINT NOT NULL,
    ignored_product_event_count BIGINT NOT NULL,
    row_checksum CHAR(64) NOT NULL,
    CONSTRAINT FK_snapshot_frequency_month_diagnostics_manifest FOREIGN KEY (manifest_id)
        REFERENCES snapshot.frequency_month_manifest(manifest_id)
);

CREATE TABLE snapshot.frequency_month_lifecycle (
    manifest_id BIGINT NOT NULL,
    product_code NVARCHAR(128) NOT NULL,
    product_registered_date CHAR(8) NULL,
    first_normal_inbound_date CHAR(8) NULL,
    first_normal_inbound_month CHAR(6) NULL,
    first_outbound_date CHAR(8) NULL,
    lifecycle_status VARCHAR(24) NOT NULL,
    row_checksum CHAR(64) NOT NULL,
    CONSTRAINT PK_snapshot_frequency_month_lifecycle PRIMARY KEY (manifest_id, product_code),
    CONSTRAINT FK_snapshot_frequency_month_lifecycle_manifest FOREIGN KEY (manifest_id)
        REFERENCES snapshot.frequency_month_manifest(manifest_id),
    CONSTRAINT CK_snapshot_frequency_month_lifecycle_status CHECK (
        lifecycle_status IN ('verified','insufficient','invalid')
    )
);

CREATE INDEX IX_snapshot_frequency_month_fact_product
ON snapshot.frequency_month_fact (manifest_id, product_code, stock_code);
CREATE INDEX IX_snapshot_frequency_month_lifecycle_inbound
ON snapshot.frequency_month_lifecycle (manifest_id, first_normal_inbound_month, product_code);

GRANT SELECT ON OBJECT::snapshot.frequency_month_manifest TO [ssai_snapshot_reader];
GRANT SELECT ON OBJECT::snapshot.frequency_month_scope_stock TO [ssai_snapshot_reader];
GRANT SELECT ON OBJECT::snapshot.frequency_month_fact TO [ssai_snapshot_reader];
GRANT SELECT ON OBJECT::snapshot.frequency_month_source_diagnostics TO [ssai_snapshot_reader];
GRANT SELECT ON OBJECT::snapshot.frequency_month_lifecycle TO [ssai_snapshot_reader];
GRANT SELECT, INSERT, UPDATE ON OBJECT::snapshot.frequency_month_manifest TO [ssai_snapshot_writer];
GRANT SELECT, INSERT ON OBJECT::snapshot.frequency_month_scope_stock TO [ssai_snapshot_writer];
GRANT SELECT, INSERT ON OBJECT::snapshot.frequency_month_fact TO [ssai_snapshot_writer];
GRANT SELECT, INSERT ON OBJECT::snapshot.frequency_month_source_diagnostics TO [ssai_snapshot_writer];
GRANT SELECT, INSERT ON OBJECT::snapshot.frequency_month_lifecycle TO [ssai_snapshot_writer];
"""


MIGRATION_005_SQL = """
CREATE TABLE snapshot.frequency_lifecycle_manifest (
    manifest_id BIGINT IDENTITY(1,1) NOT NULL CONSTRAINT PK_snapshot_frequency_lifecycle_manifest PRIMARY KEY,
    company_id NVARCHAR(128) NOT NULL,
    scope_fingerprint CHAR(64) NOT NULL,
    product_universe_fingerprint CHAR(64) NOT NULL,
    product_count BIGINT NOT NULL,
    schema_version NVARCHAR(32) NOT NULL,
    algorithm_version NVARCHAR(64) NOT NULL,
    generation_no INT NOT NULL,
    status VARCHAR(20) NOT NULL,
    approval_status VARCHAR(20) NOT NULL,
    source_watermark NVARCHAR(256) NULL,
    source_watermark_status VARCHAR(24) NOT NULL,
    source_fingerprint CHAR(64) NOT NULL,
    review_required_count BIGINT NOT NULL,
    insufficient_count BIGINT NOT NULL,
    checksum CHAR(64) NOT NULL,
    created_at DATETIME2(3) NOT NULL CONSTRAINT DF_snapshot_frequency_lifecycle_manifest_created_at DEFAULT SYSUTCDATETIME(),
    created_by NVARCHAR(128) NOT NULL,
    approved_at DATETIME2(3) NULL,
    approved_by NVARCHAR(128) NULL,
    approval_reason NVARCHAR(500) NULL,
    published_at DATETIME2(3) NULL,
    superseded_at DATETIME2(3) NULL,
    CONSTRAINT UQ_snapshot_frequency_lifecycle_generation UNIQUE (
        company_id, scope_fingerprint, schema_version, algorithm_version, generation_no
    ),
    CONSTRAINT CK_snapshot_frequency_lifecycle_status CHECK (
        status IN ('draft','published','superseded','invalidated','failed')
    ),
    CONSTRAINT CK_snapshot_frequency_lifecycle_approval CHECK (
        approval_status IN ('pending','approved','rejected')
    ),
    CONSTRAINT CK_snapshot_frequency_lifecycle_counts CHECK (
        generation_no > 0 AND product_count >= 0 AND review_required_count >= 0 AND insufficient_count >= 0
    )
);

CREATE UNIQUE INDEX UX_snapshot_frequency_lifecycle_one_published
ON snapshot.frequency_lifecycle_manifest (company_id, scope_fingerprint, schema_version, algorithm_version)
WHERE status='published';

CREATE TABLE snapshot.frequency_lifecycle_scope_stock (
    manifest_id BIGINT NOT NULL,
    stock_code NVARCHAR(128) NOT NULL,
    CONSTRAINT PK_snapshot_frequency_lifecycle_scope_stock PRIMARY KEY (manifest_id, stock_code),
    CONSTRAINT FK_snapshot_frequency_lifecycle_scope_manifest FOREIGN KEY (manifest_id)
        REFERENCES snapshot.frequency_lifecycle_manifest(manifest_id)
);

CREATE TABLE snapshot.frequency_lifecycle_product (
    manifest_id BIGINT NOT NULL,
    product_code NVARCHAR(128) NOT NULL,
    product_registered_date CHAR(8) NULL,
    first_normal_inbound_date CHAR(8) NULL,
    first_normal_inbound_month CHAR(6) NULL,
    first_outbound_date CHAR(8) NULL,
    registered_after_inbound BIT NOT NULL,
    outbound_before_inbound BIT NOT NULL,
    long_registration_to_inbound_gap BIT NOT NULL,
    registration_to_inbound_days INT NULL,
    review_required BIT NOT NULL,
    quality_status VARCHAR(24) NOT NULL,
    row_checksum CHAR(64) NOT NULL,
    CONSTRAINT PK_snapshot_frequency_lifecycle_product PRIMARY KEY (manifest_id, product_code),
    CONSTRAINT FK_snapshot_frequency_lifecycle_product_manifest FOREIGN KEY (manifest_id)
        REFERENCES snapshot.frequency_lifecycle_manifest(manifest_id),
    CONSTRAINT CK_snapshot_frequency_lifecycle_quality CHECK (
        quality_status IN ('ready','review_required','insufficient','invalid')
    )
);

CREATE INDEX IX_snapshot_frequency_lifecycle_product_review
ON snapshot.frequency_lifecycle_product (manifest_id, review_required, quality_status, product_code)
INCLUDE (first_normal_inbound_month, registration_to_inbound_days);

ALTER TABLE snapshot.frequency_month_manifest ADD lifecycle_manifest_id BIGINT NULL;
ALTER TABLE snapshot.frequency_month_manifest ADD lifecycle_authority_checksum CHAR(64) NULL;
ALTER TABLE snapshot.frequency_month_manifest ADD CONSTRAINT FK_snapshot_frequency_month_lifecycle_authority
    FOREIGN KEY (lifecycle_manifest_id) REFERENCES snapshot.frequency_lifecycle_manifest(manifest_id);

GRANT SELECT ON OBJECT::snapshot.frequency_lifecycle_manifest TO [ssai_snapshot_reader];
GRANT SELECT ON OBJECT::snapshot.frequency_lifecycle_scope_stock TO [ssai_snapshot_reader];
GRANT SELECT ON OBJECT::snapshot.frequency_lifecycle_product TO [ssai_snapshot_reader];
GRANT SELECT, INSERT, UPDATE ON OBJECT::snapshot.frequency_lifecycle_manifest TO [ssai_snapshot_writer];
GRANT SELECT, INSERT ON OBJECT::snapshot.frequency_lifecycle_scope_stock TO [ssai_snapshot_writer];
GRANT SELECT, INSERT ON OBJECT::snapshot.frequency_lifecycle_product TO [ssai_snapshot_writer];
"""


MIGRATION_006_SQL = """
ALTER TABLE snapshot.manifest DROP CONSTRAINT CK_snapshot_manifest_counts;
ALTER TABLE snapshot.manifest DROP CONSTRAINT CK_snapshot_manifest_representation;
ALTER TABLE snapshot.manifest ADD CONSTRAINT CK_snapshot_manifest_counts CHECK (
    generation_no > 0 AND item_count >= 0 AND payload_size >= 0
    AND ((storage_representation = 'legacy_json_v1' AND payload_size > 0)
      OR (storage_representation IN ('relational_frequency_v1','relational_frequency_v2') AND payload_size = 0))
);
ALTER TABLE snapshot.manifest ADD CONSTRAINT CK_snapshot_manifest_representation CHECK (
    storage_representation IN ('legacy_json_v1','relational_frequency_v1','relational_frequency_v2')
);

ALTER TABLE snapshot.frequency_product ADD outbound_day_count_3m BIGINT NULL;
ALTER TABLE snapshot.frequency_product ADD outbound_customer_count_3m BIGINT NULL;
ALTER TABLE snapshot.frequency_product ADD legacy_frequency_grade CHAR(1) NULL;
ALTER TABLE snapshot.frequency_product ADD lifecycle_status VARCHAR(32) NULL;
ALTER TABLE snapshot.frequency_product ADD lifecycle_reason VARCHAR(64) NULL;
ALTER TABLE snapshot.frequency_product ADD first_normal_inbound_month CHAR(6) NULL;
ALTER TABLE snapshot.frequency_product ADD row_status VARCHAR(32) NULL;

-- SQL Server compiles a batch against its pre-ALTER schema. Compile the
-- constraints that reference the additive columns only after those columns
-- have been added, following the migration 003 boundary contract.
EXEC(N'
ALTER TABLE snapshot.frequency_product DROP CONSTRAINT CK_snapshot_frequency_product_grade;
ALTER TABLE snapshot.frequency_product ADD CONSTRAINT CK_snapshot_frequency_product_grade
    CHECK (frequency_grade IN (''F'',''A'',''B'',''C'',''D'',''E'',''X''));
ALTER TABLE snapshot.frequency_product ADD CONSTRAINT CK_snapshot_frequency_product_extended_counts
    CHECK ((outbound_day_count_3m IS NULL OR outbound_day_count_3m BETWEEN 0 AND occurrence_count_3m)
       AND (outbound_customer_count_3m IS NULL OR outbound_customer_count_3m BETWEEN 0 AND occurrence_count_3m));
ALTER TABLE snapshot.frequency_product ADD CONSTRAINT CK_snapshot_frequency_product_legacy_grade
    CHECK (legacy_frequency_grade IS NULL OR legacy_frequency_grade IN (''A'',''B'',''C'',''D'',''E'',''X''));
ALTER TABLE snapshot.frequency_product ADD CONSTRAINT CK_snapshot_frequency_product_lifecycle
    CHECK (lifecycle_status IS NULL OR lifecycle_status IN
        (''new_product'',''established_product'',''unknown_lifecycle'',''invalid_lifecycle''));
ALTER TABLE snapshot.frequency_product ADD CONSTRAINT CK_snapshot_frequency_product_row_status
    CHECK (row_status IS NULL OR row_status IN (''ready'',''no_normal_outbound''));
');

ALTER TABLE snapshot.frequency_projection DROP CONSTRAINT CK_snapshot_frequency_projection_grade;
ALTER TABLE snapshot.frequency_projection ADD CONSTRAINT CK_snapshot_frequency_projection_grade
    CHECK (frequency_grade IN ('F','A','B','C','D','E','X'));
"""


MIGRATION_007_SQL = """
ALTER TABLE snapshot.manifest ADD profile_fingerprint CHAR(64) NULL;

-- Keep the new-column constraint out of the pre-ALTER compile scope, matching
-- the additive-column boundary used by migration 006.
EXEC(N'
ALTER TABLE snapshot.manifest ADD CONSTRAINT CK_snapshot_manifest_profile_fingerprint
    CHECK (profile_fingerprint IS NULL OR LEN(profile_fingerprint) = 64);
');
"""


MIGRATION_008_SQL = """
ALTER TABLE snapshot.frequency_product ADD outbound_qty_3m BIGINT NULL;
ALTER TABLE snapshot.frequency_product ADD outbound_paid_qty_3m BIGINT NULL;
ALTER TABLE snapshot.frequency_product ADD return_event_count_3m BIGINT NULL;
ALTER TABLE snapshot.frequency_product ADD return_qty_3m BIGINT NULL;
ALTER TABLE snapshot.frequency_product ADD return_supply_amount_3m DECIMAL(38,6) NULL;
ALTER TABLE snapshot.frequency_product ADD avg_purchase_unit_cost DECIMAL(38,10) NULL;
ALTER TABLE snapshot.frequency_product ADD purchase_price_basis_month CHAR(6) NULL;
ALTER TABLE snapshot.frequency_product ADD purchase_price_status VARCHAR(24) NULL;
ALTER TABLE snapshot.frequency_product ADD avg_sales_unit_price DECIMAL(38,10) NULL;
ALTER TABLE snapshot.frequency_product ADD sales_price_basis_month CHAR(6) NULL;
ALTER TABLE snapshot.frequency_product ADD sales_price_status VARCHAR(24) NULL;
ALTER TABLE snapshot.frequency_product ADD estimated_unit_profit DECIMAL(38,10) NULL;
ALTER TABLE snapshot.frequency_product ADD estimated_profit_rate DECIMAL(38,12) NULL;
ALTER TABLE snapshot.frequency_product ADD profit_grade VARCHAR(16) NULL;
ALTER TABLE snapshot.frequency_product ADD estimated_contribution_amount DECIMAL(38,6) NULL;
ALTER TABLE snapshot.frequency_product ADD contribution_grade VARCHAR(16) NULL;
ALTER TABLE snapshot.frequency_product ADD profitability_status VARCHAR(32) NULL;

EXEC(N'
ALTER TABLE snapshot.frequency_product ADD CONSTRAINT CK_snapshot_frequency_product_statistics_counts
    CHECK ((outbound_qty_3m IS NULL OR outbound_qty_3m >= 0)
       AND (outbound_paid_qty_3m IS NULL OR outbound_paid_qty_3m >= 0)
       AND (return_event_count_3m IS NULL OR return_event_count_3m >= 0)
       AND (return_qty_3m IS NULL OR return_qty_3m >= 0)
       AND (return_supply_amount_3m IS NULL OR return_supply_amount_3m >= 0));
ALTER TABLE snapshot.frequency_product ADD CONSTRAINT CK_snapshot_frequency_product_price_status
    CHECK ((purchase_price_status IS NULL OR purchase_price_status IN (''ready'',''stale'',''unavailable''))
       AND (sales_price_status IS NULL OR sales_price_status IN (''ready'',''stale'',''unavailable'')));
ALTER TABLE snapshot.frequency_product ADD CONSTRAINT CK_snapshot_frequency_product_profit_grade
    CHECK ((profit_grade IS NULL OR profit_grade IN (''A'',''B'',''C'',''D'',''E'',''unavailable''))
       AND (contribution_grade IS NULL OR contribution_grade IN (''A'',''B'',''C'',''D'',''E'',''unavailable'')));
ALTER TABLE snapshot.frequency_product ADD CONSTRAINT CK_snapshot_frequency_product_profitability_status
    CHECK (profitability_status IS NULL OR profitability_status IN
      (''ready'',''stale'',''unavailable'',''excluded_adjustment_only''));
');
"""


MIGRATION_009_SQL = """
ALTER TABLE snapshot.frequency_product DROP CONSTRAINT CK_snapshot_frequency_product_profit_grade;
ALTER TABLE snapshot.frequency_product WITH CHECK ADD CONSTRAINT CK_snapshot_frequency_product_profit_grade
    CHECK ((profit_grade IS NULL OR profit_grade IN ('A','B','C','D','E','X','unavailable'))
       AND (contribution_grade IS NULL OR contribution_grade IN ('A','B','C','D','E','X','unavailable')));
"""


MIGRATION_010_SQL = """
IF DB_NAME() <> N'SSAI_ANALYTICS'
    THROW 51010, 'Monthly IO draft targets SSAI_ANALYTICS only', 1;
IF OBJECT_ID(N'snapshot.frequency_month_manifest', N'U') IS NULL
    THROW 51011, 'Migrations 001-009 and month manifest are required', 1;
IF OBJECT_ID(N'snapshot.monthly_io_fact', N'U') IS NOT NULL
    THROW 51012, 'Monthly IO fact already exists; inspect migration ledger', 1;
IF COL_LENGTH(N'snapshot.frequency_month_manifest', N'profile_fingerprint') IS NOT NULL
   OR COL_LENGTH(N'snapshot.frequency_month_manifest', N'operating_schema_version') IS NOT NULL
   OR COL_LENGTH(N'snapshot.frequency_month_manifest', N'operating_algorithm_version') IS NOT NULL
    THROW 51013, 'Monthly IO manifest columns already exist; inspect migration ledger', 1;

ALTER TABLE snapshot.frequency_month_manifest ADD
    profile_fingerprint CHAR(64) NULL,
    operating_schema_version NVARCHAR(32) NULL,
    operating_algorithm_version NVARCHAR(64) NULL,
    source_verified_at DATETIME2(3) NULL;

-- SQL Server compiles a batch against the pre-ALTER table shape. Compile the
-- constraint that refers to additive columns in a new dynamic batch, as 006/007 do.
EXEC(N'
ALTER TABLE snapshot.frequency_month_manifest ADD
    CONSTRAINT CK_snapshot_frequency_month_io_contract CHECK (
        algorithm_version <> N''monthly_io_components_v2''
        OR (
            schema_version = N''1.2''
            AND profile_fingerprint IS NOT NULL AND LEN(profile_fingerprint) = 64
            AND operating_schema_version IS NOT NULL AND operating_schema_version = N''2.1''
            AND operating_algorithm_version IS NOT NULL
            AND operating_algorithm_version =
                N''outbound_frequency_product_v3+saved_io_avg_purchase_v1''
        )
    );
');

-- Existing unique CURRENT index still permits one published profile per
-- company/month/stock-scope/version; do not silently relax its approval rule.
CREATE UNIQUE INDEX UX_snapshot_frequency_month_manifest_owner
ON snapshot.frequency_month_manifest (manifest_id, company_id, basis_month);

CREATE TABLE snapshot.monthly_io_fact (
    manifest_id BIGINT NOT NULL,
    company_id NVARCHAR(128) NOT NULL,
    basis_month CHAR(6) NOT NULL,
    source_kind CHAR(4) NOT NULL,
    row_kind VARCHAR(16) NOT NULL,
    product_code NVARCHAR(128) NOT NULL,
    stock_code NVARCHAR(128) NOT NULL,
    io_gcode CHAR(4) NOT NULL,
    io_code CHAR(3) NOT NULL,
    bucket_unit_price DECIMAL(28,6) NOT NULL,
    raw_product_code NVARCHAR(128) NOT NULL,
    source_row_count BIGINT NOT NULL,
    normal_event_count BIGINT NOT NULL,
    return_event_count BIGINT NOT NULL,
    eligible_price_row_count BIGINT NOT NULL,
    source_paid_quantity DECIMAL(38,6) NOT NULL,
    source_bonus_quantity DECIMAL(38,6) NOT NULL,
    source_original_supply_amount DECIMAL(38,6) NOT NULL,
    source_final_supply_amount DECIMAL(38,6) NOT NULL,
    normal_event_quantity DECIMAL(38,6) NOT NULL,
    return_quantity DECIMAL(38,6) NOT NULL,
    return_supply_amount DECIMAL(38,6) NOT NULL,
    eligible_paid_quantity DECIMAL(38,6) NOT NULL,
    eligible_supply_amount DECIMAL(38,6) NOT NULL,
    first_qualifying_date CHAR(8) NULL,
    last_qualifying_date CHAR(8) NULL,
    last_purchase_date CHAR(8) NULL,
    last_purchase_seq INT NULL,
    last_vendor_code NVARCHAR(128) NULL,
    last_tie_count BIGINT NULL,
    last_tie_conflict BIT NOT NULL,
    row_checksum CHAR(64) NOT NULL,
    CONSTRAINT PK_snapshot_monthly_io_fact PRIMARY KEY (
        manifest_id, source_kind, row_kind, product_code, stock_code,
        io_gcode, io_code, bucket_unit_price, raw_product_code
    ),
    CONSTRAINT FK_snapshot_monthly_io_fact_owner FOREIGN KEY (
        manifest_id, company_id, basis_month
    ) REFERENCES snapshot.frequency_month_manifest (
        manifest_id, company_id, basis_month
    ),
    CONSTRAINT CK_snapshot_monthly_io_fact_source CHECK (
        source_kind IN ('R110','R120')
        AND io_gcode = '0012'
        AND io_code LIKE '[0-9][0-9][0-9]'
    ),
    CONSTRAINT CK_snapshot_monthly_io_fact_counts CHECK (
        source_row_count >= 0
        AND normal_event_count >= 0 AND return_event_count >= 0
        AND eligible_price_row_count >= 0
        AND (last_tie_count IS NULL OR last_tie_count >= 1)
    ),
    CONSTRAINT CK_snapshot_monthly_io_fact_eligible CHECK (
        normal_event_quantity >= 0 AND return_quantity >= 0
        AND return_supply_amount >= 0
        AND eligible_paid_quantity >= 0 AND eligible_supply_amount >= 0
    ),
    CONSTRAINT CK_snapshot_monthly_io_fact_dates CHECK (
        (first_qualifying_date IS NULL AND last_qualifying_date IS NULL)
        OR (first_qualifying_date IS NOT NULL AND last_qualifying_date IS NOT NULL
            AND first_qualifying_date <= last_qualifying_date)
    ),
    CONSTRAINT CK_snapshot_monthly_io_fact_kind CHECK (
        (row_kind = 'BASE' AND source_row_count > 0
         AND bucket_unit_price = -1 AND raw_product_code = N''
         AND last_purchase_date IS NULL AND last_purchase_seq IS NULL
         AND last_vendor_code IS NULL AND last_tie_count IS NULL
         AND last_tie_conflict = 0)
        OR
        (row_kind = 'PRICE_BUCKET' AND source_kind = 'R110'
         AND source_row_count = 0 AND eligible_price_row_count > 0
         AND eligible_paid_quantity > 0 AND eligible_supply_amount > 0
         AND bucket_unit_price >= 0 AND raw_product_code = N''
         AND stock_code = N'' AND io_gcode = '0012' AND io_code = '000'
         AND last_purchase_date IS NULL AND last_purchase_seq IS NULL
         AND last_vendor_code IS NULL AND last_tie_count IS NULL
         AND last_tie_conflict = 0)
        OR
        (row_kind = 'PRICE_TAIL' AND source_kind = 'R110'
         AND source_row_count = 0 AND eligible_price_row_count > 0
         AND bucket_unit_price = -1 AND raw_product_code <> N''
         AND stock_code = N'' AND io_gcode = '0012' AND io_code = '000'
         AND last_purchase_date IS NOT NULL
         AND last_tie_count IS NOT NULL AND last_tie_count >= 1
         AND ((last_tie_conflict = 0 AND eligible_paid_quantity > 0
               AND eligible_supply_amount > 0)
           OR (last_tie_conflict = 1 AND eligible_paid_quantity = 0
               AND eligible_supply_amount = 0)))
    )
);

GRANT SELECT ON OBJECT::snapshot.monthly_io_fact TO [ssai_snapshot_reader];
GRANT SELECT, INSERT ON OBJECT::snapshot.monthly_io_fact TO [ssai_snapshot_writer];
"""


MIGRATION_011_SQL = """
CREATE TABLE snapshot.operation_event (
    event_id BIGINT IDENTITY(1,1) NOT NULL CONSTRAINT PK_snapshot_operation_event PRIMARY KEY,
    event_key CHAR(64) NOT NULL,
    company_id NVARCHAR(128) NOT NULL,
    analytics_target_hash CHAR(64) NOT NULL,
    run_id UNIQUEIDENTIFIER NOT NULL,
    operation_kind VARCHAR(32) NOT NULL,
    stage VARCHAR(48) NOT NULL,
    result_status VARCHAR(20) NOT NULL,
    origin VARCHAR(16) NOT NULL,
    event_at DATETIME2(3) NOT NULL CONSTRAINT DF_snapshot_operation_event_at DEFAULT SYSUTCDATETIME(),
    operation_date DATE NULL,
    started_at DATETIME2(3) NULL,
    finished_at DATETIME2(3) NULL,
    evaluation_month CHAR(6) NULL,
    basis_month CHAR(6) NULL,
    manifest_id BIGINT NULL,
    generation_no INT NULL,
    profile_fingerprint CHAR(64) NULL,
    product_count BIGINT NULL,
    fact_count BIGINT NULL,
    source_row_count BIGINT NULL,
    exact_status VARCHAR(20) NULL,
    whole_checksum CHAR(64) NULL,
    source_ms DECIMAL(18,3) NULL,
    calculation_ms DECIMAL(18,3) NULL,
    storage_ms DECIMAL(18,3) NULL,
    total_ms DECIMAL(18,3) NULL,
    approved_by NVARCHAR(128) NULL,
    approval_status VARCHAR(20) NULL,
    deleted_manifest_ids NVARCHAR(400) NULL,
    deleted_rows BIGINT NULL,
    reserved_delta_kib BIGINT NULL,
    error_code NVARCHAR(128) NULL,
    source_report NVARCHAR(128) NULL,
    details_json NVARCHAR(2000) NULL,
    CONSTRAINT UQ_snapshot_operation_event_key UNIQUE (event_key),
    CONSTRAINT CK_snapshot_operation_event_result CHECK (
        result_status IN ('started','stage_complete','succeeded','failed','skipped')
    ),
    CONSTRAINT CK_snapshot_operation_event_origin CHECK (origin IN ('runtime','backfill')),
    CONSTRAINT CK_snapshot_operation_event_counts CHECK (
        (product_count IS NULL OR product_count >= 0)
        AND (fact_count IS NULL OR fact_count >= 0)
        AND (source_row_count IS NULL OR source_row_count >= 0)
        AND (deleted_rows IS NULL OR deleted_rows >= 0)
        AND (reserved_delta_kib IS NULL OR reserved_delta_kib >= 0)
    )
);

CREATE INDEX IX_snapshot_operation_event_search
ON snapshot.operation_event (company_id,event_at DESC,event_id DESC)
INCLUDE (operation_kind,result_status,evaluation_month,manifest_id,generation_no,total_ms);
CREATE INDEX IX_snapshot_operation_event_run
ON snapshot.operation_event (run_id,event_id);

GRANT SELECT ON OBJECT::snapshot.operation_event TO [ssai_snapshot_reader];
GRANT SELECT, INSERT ON OBJECT::snapshot.operation_event TO [ssai_snapshot_writer];
"""


MIGRATIONS = (
    SnapshotMigration("001_snapshot_manifest_payload", MIGRATION_001_SQL),
    SnapshotMigration("002_snapshot_frequency_projection", MIGRATION_002_SQL),
    SnapshotMigration("003_snapshot_relational_frequency_authority", MIGRATION_003_SQL),
    SnapshotMigration("004_monthly_frequency_materialization", MIGRATION_004_SQL),
    SnapshotMigration("005_frequency_lifecycle_authority", MIGRATION_005_SQL),
    SnapshotMigration("006_frequency_product_lifecycle_extension", MIGRATION_006_SQL),
    SnapshotMigration("007_snapshot_profile_fingerprint", MIGRATION_007_SQL),
    SnapshotMigration("008_frequency_product_statistics_extension", MIGRATION_008_SQL),
    SnapshotMigration("009_frequency_product_x_grade", MIGRATION_009_SQL),
    SnapshotMigration("010_monthly_io_components", MIGRATION_010_SQL),
    SnapshotMigration("011_snapshot_operation_event", MIGRATION_011_SQL),
)


def snapshot_migrations(*, include_monthly_revisions: bool = False,
                        include_common_close: bool = False,
                        include_profile_publication: bool = False) -> tuple[SnapshotMigration, ...]:
    if include_profile_publication:
        from app.services.monthly_close_migration import PROFILE_REPLAY_MIGRATION
        return snapshot_migrations(include_common_close=True) + (PROFILE_REPLAY_MIGRATION,)
    if not include_monthly_revisions and not include_common_close:
        return MIGRATIONS
    from app.services.monthly_io_revision_migration import MONTHLY_IO_REVISION_MIGRATIONS
    if include_common_close:
        from app.services.monthly_close_migration import MONTHLY_CLOSE_MIGRATIONS
        return MIGRATIONS + MONTHLY_IO_REVISION_MIGRATIONS + MONTHLY_CLOSE_MIGRATIONS
    return MIGRATIONS + MONTHLY_IO_REVISION_MIGRATIONS


def configure_migration_session(cursor: Any) -> dict[str, int]:
    """Set and prove the session options required by filtered-index DDL."""
    cursor.execute(MIGRATION_SESSION_SET_SQL)
    row = cursor.execute(MIGRATION_SESSION_PROPERTIES_SQL).fetchone()
    if not row or len(row) != len(MIGRATION_SESSION_OPTIONS):
        raise RuntimeError("migration session options could not be verified")
    actual = {
        name: int(value)
        for (name, _expected), value in zip(MIGRATION_SESSION_OPTIONS, row)
    }
    expected = dict(MIGRATION_SESSION_OPTIONS)
    if actual != expected:
        raise RuntimeError(
            "migration session options mismatch: "
            + ", ".join(f"{name}={actual.get(name)!r}" for name in expected)
        )
    return actual


def apply_snapshot_migrations(
    conn: Any,
    *,
    applied_by: str,
    migrations: tuple[SnapshotMigration, ...] = MIGRATIONS,
) -> dict[str, Any]:
    actor = str(applied_by or "").strip()
    if not actor:
        raise ValueError("applied_by is required")
    if hasattr(conn, "autocommit"):
        conn.autocommit = False
    applied: list[str] = []
    skipped: list[str] = []
    cursor = None
    current_migration_id = "__session_options__"
    try:
        cursor = conn.cursor()
        session_options = configure_migration_session(cursor)
        current_migration_id = "__ensure_ledger__"
        cursor.execute(ENSURE_LEDGER_SQL)
        for migration in migrations:
            current_migration_id = migration.migration_id
            row = cursor.execute(
                "SELECT migration_checksum FROM snapshot.schema_migrations WITH (UPDLOCK, HOLDLOCK) WHERE migration_id = ?",
                migration.migration_id,
            ).fetchone()
            if row:
                if str(row[0]) != migration.checksum:
                    raise RuntimeError(f"migration checksum mismatch: {migration.migration_id}")
                skipped.append(migration.migration_id)
                continue
            cursor.execute(migration.sql)
            cursor.execute(
                "INSERT INTO snapshot.schema_migrations (migration_id, migration_checksum, applied_by) VALUES (?, ?, ?)",
                migration.migration_id,
                migration.checksum,
                actor,
            )
            applied.append(migration.migration_id)
        current_migration_id = "__commit__"
        conn.commit()
    except Exception as exc:
        try:
            conn.rollback()
        except Exception:
            pass
        if isinstance(exc, SnapshotMigrationError):
            raise
        raise SnapshotMigrationError(current_migration_id, exc) from exc
    finally:
        if cursor is not None:
            try:
                cursor.close()
            except Exception:
                pass
    return {"applied": applied, "skipped": skipped, "session_options": session_options}


def inspect_snapshot_schema(conn: Any) -> dict[str, Any]:
    cursor = conn.cursor()
    database_row = cursor.execute(
        "SELECT DB_NAME(), "
        "CAST(SERVERPROPERTY('MachineName') AS nvarchar(128)), "
        "CAST(SERVERPROPERTY('ServerName') AS nvarchar(128))"
    ).fetchone()
    actual_database = str(database_row[0] or "") if database_row else ""
    if actual_database != "SSAI_ANALYTICS":
        raise RuntimeError("analytics connection target mismatch")
    tables = [
        str(row[0])
        for row in cursor.execute(
            """
            SELECT t.name
            FROM sys.tables t
            INNER JOIN sys.schemas s ON s.schema_id=t.schema_id
            WHERE s.name=N'snapshot'
            ORDER BY t.name
            """
        ).fetchall()
    ]
    indexes = [
        str(row[0])
        for row in cursor.execute(
            """
            SELECT i.name
            FROM sys.indexes i
            INNER JOIN sys.tables t ON t.object_id=i.object_id
            INNER JOIN sys.schemas s ON s.schema_id=t.schema_id
            WHERE s.name=N'snapshot' AND i.name IS NOT NULL
              AND i.is_primary_key=0 AND i.is_unique_constraint=0
            ORDER BY i.name
            """
        ).fetchall()
    ]
    roles = [
        str(row[0])
        for row in cursor.execute(
            """
            SELECT name FROM sys.database_principals
            WHERE type='R' AND name IN (N'ssai_snapshot_reader', N'ssai_snapshot_writer')
            ORDER BY name
            """
        ).fetchall()
    ]
    permission_row = cursor.execute(
        "SELECT "
        "HAS_PERMS_BY_NAME(DB_NAME(), 'DATABASE', 'CREATE SCHEMA'), "
        "HAS_PERMS_BY_NAME(DB_NAME(), 'DATABASE', 'CREATE TABLE'), "
        "HAS_PERMS_BY_NAME(DB_NAME(), 'DATABASE', 'ALTER ANY ROLE'), "
        "HAS_PERMS_BY_NAME(DB_NAME(), 'DATABASE', 'CONTROL')"
    ).fetchone()
    result = {
        "database": actual_database,
        "server": {
            "machine_name": str(database_row[1] or "") if database_row else "",
            "server_name": str(database_row[2] or "") if database_row else "",
        },
        "schema": "snapshot",
        "tables": tables,
        "indexes": indexes,
        "roles": roles,
        "migration_permissions": {
            "create_schema": bool(permission_row[0]) if permission_row else False,
            "create_table": bool(permission_row[1]) if permission_row else False,
            "alter_any_role": bool(permission_row[2]) if permission_row else False,
            "control_database": bool(permission_row[3]) if permission_row else False,
        },
    }
    if "schema_migrations" not in tables:
        return {
            **result,
            "migration_count": 0,
            "snapshot_schema_ready": False,
            "smoke": None,
        }
    migration_row = cursor.execute(
        "SELECT COUNT_BIG(*) FROM snapshot.schema_migrations"
    ).fetchone()
    smoke_row = cursor.execute(
        """
        SELECT COUNT_BIG(*),
               SUM(CASE WHEN status='draft' THEN 1 ELSE 0 END),
               SUM(CASE WHEN status='published' THEN 1 ELSE 0 END),
               SUM(CASE WHEN status='superseded' THEN 1 ELSE 0 END),
               SUM(CASE WHEN status='invalidated' THEN 1 ELSE 0 END),
               SUM(CASE WHEN approval_status='approved' THEN 1 ELSE 0 END),
               MIN(generation_no), MAX(generation_no)
        FROM snapshot.manifest
        WHERE company_id=N'__SSAI_SNAPSHOT_SMOKE__'
        """
    ).fetchone()
    payload_row = cursor.execute(
        """
        SELECT COUNT_BIG(*)
        FROM snapshot.payload p
        INNER JOIN snapshot.manifest m ON m.manifest_id=p.manifest_id
        WHERE m.company_id=N'__SSAI_SNAPSHOT_SMOKE__'
        """
    ).fetchone()
    return {
        **result,
        "migration_count": int(migration_row[0] or 0) if migration_row else 0,
        "snapshot_schema_ready": True,
        "smoke": {
            "manifest_count": int(smoke_row[0] or 0) if smoke_row else 0,
            "draft_count": int(smoke_row[1] or 0) if smoke_row else 0,
            "published_count": int(smoke_row[2] or 0) if smoke_row else 0,
            "superseded_count": int(smoke_row[3] or 0) if smoke_row else 0,
            "invalidated_count": int(smoke_row[4] or 0) if smoke_row else 0,
            "approved_count": int(smoke_row[5] or 0) if smoke_row else 0,
            "min_generation": int(smoke_row[6] or 0) if smoke_row else 0,
            "max_generation": int(smoke_row[7] or 0) if smoke_row else 0,
            "payload_count": int(payload_row[0] or 0) if payload_row else 0,
        },
    }
