"""Direct, bounded, transaction-consistent ERP inputs for the common close engine."""

from __future__ import annotations

import calendar
import re
import time
from contextlib import contextmanager
from dataclasses import asdict
from datetime import date

from sqlalchemy import text

from app.db.mssql_client import (
    get_current_company_id,
    get_engine,
    set_current_company_id,
)
from app.services import dashboard_inventory_frequency_snapshot_service as snapshots
from app.services.dashboard_inventory_frequency_snapshot import SnapshotContractError
from app.services.monthly_io_components import (
    QUALIFYING_DATE_CONTRACT,
    monthly_product_universe_sql,
    r110_historical_tail_sql,
    r110_monthly_base_sql,
    r110_monthly_price_sql,
)
from app.services.monthly_io_revision import digest
from app.services.monthly_io_revision_runtime import (
    CaptureSession,
    frame_pack,
    lifecycle_query,
    pack,
    raw_inbound_query,
)
from app.services.saved_io_scope import resolve_saved_io_scope
from app.services.ssai_product_classification_repository import (
    load_effective_company_classification_authority,
)

CONTRACT = "direct_monthly_close_capture_v1"


def consistent_sql(sql):
    """Strip the legacy single NOLOCK table hint only in the close capture path."""
    result = re.sub(r"\bWITH\s*\(\s*NOLOCK\s*\)", "", sql, flags=re.I)
    if any(
        token in result.upper() for token in ("NOLOCK", "READUNCOMMITTED", "READPAST")
    ):
        raise SnapshotContractError(
            "source consistency cannot use nonlocking read hints"
        )
    return result


@contextmanager
def consistent_session(company_id, *, mode, timeout=120, progress=None):
    """No database setting changes, fallback, commit or automatic retry."""
    if mode not in {"snapshot", "serializable"} or not 1 <= timeout <= 120:
        raise ValueError("invalid source consistency mode or timeout")
    previous = get_current_company_id()
    set_current_company_id(company_id)
    try:
        with get_engine().connect() as conn:
            raw = getattr(conn.connection, "driver_connection", conn.connection)
            old_driver_timeout = raw.timeout
            old_lock_timeout = None
            raw.timeout = timeout
            try:
                old_lock_timeout = int(
                    conn.execute(text("SELECT @@LOCK_TIMEOUT")).scalar_one()
                )
                conn.rollback()
                conn = conn.execution_options(isolation_level=mode.upper())
                with conn.begin():
                    conn.exec_driver_sql("SET LOCK_TIMEOUT 5000")
                    level = conn.execute(
                        text(
                            "SELECT transaction_isolation_level FROM sys.dm_exec_sessions WHERE session_id=@@SPID"
                        )
                    ).scalar_one()
                    if int(level) != (5 if mode == "snapshot" else 4):
                        raise SnapshotContractError("SOURCE_ISOLATION_NOT_CONFIRMED")
                    if mode == "snapshot":
                        enabled = conn.execute(
                            text(
                                "SELECT snapshot_isolation_state FROM sys.databases WHERE database_id=DB_ID()"
                            )
                        ).scalar_one()
                        if int(enabled) != 1:
                            raise SnapshotContractError("SOURCE_SNAPSHOT_NOT_ENABLED")
                    session = CaptureSession(conn, company_id, timeout, progress)
                    from app.services.erp_table_query_service import (
                        prepare_ascii_text_bindings,
                    )

                    session.prepare_bindings = prepare_ascii_text_bindings
                    yield session
                    # ERP is read-only even on the successful path.
                    conn.rollback()
            finally:
                try:
                    if conn.in_transaction():
                        conn.rollback()
                    # Session settings must not leak into a pooled connection.
                    if old_lock_timeout is not None:
                        conn.exec_driver_sql(f"SET LOCK_TIMEOUT {old_lock_timeout}")
                        conn.rollback()
                finally:
                    raw.timeout = old_driver_timeout
    finally:
        set_current_company_id(previous)


def capture_inputs(
    plan,
    *,
    as_of,
    mode="snapshot",
    timeout=120,
    progress=None,
    session_factory=consistent_session,
    max_capture_seconds=600,
):
    cutoff_date = date.fromisoformat(f"{as_of[:4]}-{as_of[4:6]}-{as_of[6:]}")
    if cutoff_date > snapshots.kst_today() or plan.basis_to >= as_of:
        raise SnapshotContractError(
            "close requires a completed source month and a nonfuture as-of date"
        )
    last_day = calendar.monthrange(
        int(plan.evaluation_month[:4]), int(plan.evaluation_month[4:])
    )[1]
    cutoff = min(as_of, plan.evaluation_month + str(last_day))
    io = resolve_saved_io_scope(plan.io_gu_codes, confirmed_trade_roles=True)
    if io.unclassified_codes:
        raise SnapshotContractError("common close requires classified Saved IO")
    authority = load_effective_company_classification_authority(
        company_id=plan.company_id,
        as_of=date.fromisoformat(f"{cutoff[:4]}-{cutoff[4:6]}-{cutoff[6:]}"),
    )
    if str(getattr(authority.status, "value", authority.status)) not in {
        "ready",
        "unmapped",
    }:
        raise SnapshotContractError("classification authority unavailable")
    settings = snapshots.resolve_dashboard_profile_stock_scope(
        company_id=plan.company_id
    )
    expected_plan = snapshots.build_frequency_snapshot_plan(
        company_id=plan.company_id,
        evaluation_month=plan.evaluation_month,
        **{
            key: getattr(settings, key)
            for key in (
                "stock_codes",
                "product_group_codes",
                "product_di_codes",
                "product_class_codes",
                "io_gu_codes",
                "stock_mode",
            )
        },
    )
    if expected_plan != plan:
        raise SnapshotContractError("SOURCE_PROFILE_DIFFERS_FROM_PLAN")
    first = snapshots._month_start_months_before(plan.basis_from, 3)[:6]
    seed = snapshots._month_start_months_before(plan.basis_from, 4)[:6]
    started = time.perf_counter()
    frames = {}
    signatures = {}
    with session_factory(
        plan.company_id, mode=mode, timeout=timeout, progress=progress
    ) as session:
        original_progress = session.progress

        def bounded_progress(message):
            if time.perf_counter() - started > max_capture_seconds:
                raise SnapshotContractError("SOURCE_CAPTURE_DEADLINE_EXCEEDED")
            original_progress(message)

        session.progress = bounded_progress

        def query(stage, sql, binds):
            remaining = max_capture_seconds - (time.perf_counter() - started)
            if remaining < 1:
                raise SnapshotContractError("SOURCE_CAPTURE_DEADLINE_EXCEEDED")
            session.timeout = min(timeout, max(1, int(remaining)))
            frame = session.query(stage, consistent_sql(sql), binds)
            signatures[stage] = digest({"sql": sql, "binds": pack(binds)})
            return frame

        identity = query(
            "source_epoch",
            """SELECT DB_NAME() database_name,
            CONVERT(nvarchar(128),SERVERPROPERTY('ServerName')) server_name,D.create_date,
            (SELECT MAX(R.restore_date) FROM msdb.dbo.restorehistory R
             WHERE R.destination_database_name=DB_NAME()) last_restore_date
            FROM sys.databases D WHERE D.database_id=DB_ID()""",
            {},
        )
        if (
            len(identity) != 1
            or identity.isna()
            .loc[:, ["database_name", "server_name", "create_date"]]
            .any()
            .any()
        ):
            raise SnapshotContractError("SOURCE_EPOCH_UNAVAILABLE")
        epoch = digest(pack(identity.iloc[0].to_dict()))
        frames["master"] = query(
            "master", *monthly_product_universe_sql(plan, include_attributes=True)
        )
        frames["source1"] = query("source1", *lifecycle_query(plan, io, cutoff))
        frames["r110_base"] = query(
            "r110_base", *r110_monthly_base_sql(plan, io, first_month=first, qualifying_dates=True)
        )
        frames["r110_prices"] = query(
            "r110_prices", *r110_monthly_price_sql(plan, io, first_month=first)
        )
        frames["r110_seed"] = query(
            "r110_seed", *r110_historical_tail_sql(plan, io, historical_month=seed)
        )
        frames["r110_raw"] = query(
            "r110_raw", *raw_inbound_query(plan, io, first, lossless=True)
        )
        frames["source2"] = query(
            "source2",
            *snapshots.product_statistics_compact_event_stream_sql(
                plan,
                io_scope=io,
                include_original_supply=True,
                recent_from=first + "01",
            ),
        )
        metrics = dict(session.metrics)
    if (
        snapshots.resolve_dashboard_profile_stock_scope(company_id=plan.company_id)
        != settings
    ):
        raise SnapshotContractError("SOURCE_PROFILE_CHANGED")
    current_authority = load_effective_company_classification_authority(
        company_id=plan.company_id,
        as_of=date.fromisoformat(f"{cutoff[:4]}-{cutoff[4:6]}-{cutoff[6:]}"),
    )
    if pack(asdict(current_authority)) != pack(asdict(authority)):
        raise SnapshotContractError("SOURCE_CLASSIFICATION_CHANGED")
    body = {
        "contract": CONTRACT,
        "qualifying_dates": QUALIFYING_DATE_CONTRACT,
        "company_id": plan.company_id,
        "source_epoch": epoch,
        "mode": mode,
        "isolation_verified": True,
        "cutoff": cutoff,
        "plan": pack(asdict(plan)),
        "first_month": first,
        "seed_month": seed,
        "signatures": signatures,
        "classification": pack(asdict(authority)),
        "frames": {
            name: frame_pack(frame, compact=True) for name, frame in frames.items()
        },
    }
    return body, {
        "queries": metrics,
        "capture_ms": round((time.perf_counter() - started) * 1000, 3),
        "retry": 0,
        "isolation": mode,
        "lock_timeout_ms": 5000,
    }
