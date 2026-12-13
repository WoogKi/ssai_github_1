"""Company-resolved source capture and official month-close revision integration.

ERP inputs are captured in one SNAPSHOT transaction. Classification/Profile
inputs are content-pinned separately. Nothing in this module runs on import.
"""

from __future__ import annotations

import calendar
import getpass
import json
import inspect
import logging
import time
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import date, datetime
from decimal import Decimal
from functools import cached_property
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, Callable

import pandas as pd
from sqlalchemy import text

from app.db.mssql_client import (
    get_current_company_id,
    get_engine,
    set_current_company_id,
)
from app.sims.meta.rddbc_io_meta import IO_PK
from app.services import dashboard_inventory_frequency_snapshot_service as snapshots
from app.services.dashboard_inventory_frequency_snapshot import SnapshotContractError
from app.services.monthly_frequency_aggregate import product_lifecycle_sql
from app.services.monthly_io_components import (
    QUALIFYING_DATE_CONTRACT,
    has_qualifying_dates,
    verify_base_qualifying_dates,
    verify_r120_qualifying_dates,
    _r110_scope,
    monthly_product_universe_sql,
    r110_facts,
    r110_historical_tail_sql,
    r110_monthly_base_sql,
    r110_monthly_price_sql,
    r120_facts_from_raw_chunks,
)
from app.services.monthly_io_revision import (
    BasePin,
    Evidence,
    RevisionScope,
    RevisionState,
    SnapshotRevisionContext,
    bootstrap_legacy,
    canonical,
    digest,
    fact_from_payload,
    fact_payload,
    make_revision,
)
from app.services.product_classification_contract import (
    ClassificationAuthorityType,
    ClassificationStatus,
    ProductClassification,
    ProductClassificationRule,
)
from app.services.saved_io_scope import resolve_saved_io_scope
from app.services.sql_server_monthly_io_repository import (
    MonthlyIoMaterialization,
    SqlServerMonthlyIoRepository,
)
from app.services.sql_server_monthly_io_revision_repository import (
    SqlServerMonthlyIoRevisionRepository,
)
from app.services.ssai_analytics_target_resolver import connect_company_analytics_db
from app.services.ssai_product_classification_repository import (
    ProductClassificationAuthorityRead,
    ProductClassificationMapping,
    load_effective_company_classification_authority,
)


log = logging.getLogger("ssai.sims.dashboard_snapshot")
CAPTURE_CONTRACT = "erp_snapshot_capture_v1"


def pack(value: Any) -> Any:
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise SnapshotContractError("capture Decimal is not finite")
        return {"$decimal": str(value)}
    if isinstance(value, (datetime, date)):
        return {"$date": value.isoformat()}
    if isinstance(value, dict):
        return {str(key): pack(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [pack(item) for item in value]
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if pd.isna(value):
        return None
    if isinstance(value, float):
        raise SnapshotContractError("capture numeric input was coerced to float")
    raise SnapshotContractError("capture contains unsupported input type")


def unpack(value: Any) -> Any:
    if isinstance(value, (list, tuple)):
        return [unpack(item) for item in value]
    if isinstance(value, Mapping):
        if set(value) == {"$decimal"}:
            return Decimal(value["$decimal"])
        if set(value) == {"$date"}:
            return date.fromisoformat(value["$date"])
        return {key: unpack(item) for key, item in value.items()}
    return value


def _freeze(value):
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(item) for item in value)
    return value


def frame_pack(frame: pd.DataFrame, *, compact=False) -> dict[str, Any]:
    if compact:
        columns = list(frame.columns)
        decimal_columns = [
            i for i, col in enumerate(columns)
            if any(isinstance(v, Decimal) for v in frame[col])
        ]
        rows = []
        for values in frame.itertuples(index=False, name=None):
            row = []
            for i, value in enumerate(values):
                if i in decimal_columns and value is not None and not pd.isna(value):
                    if not isinstance(value, (Decimal, int)) or isinstance(value, bool):
                        raise SnapshotContractError("mixed numeric capture column")
                    if not Decimal(value).is_finite():
                        raise SnapshotContractError("capture Decimal is not finite")
                    row.append(str(value))
                else:
                    row.append(pack(value))
            rows.append(row)
        return {"columns": columns, "rows": rows, "decimal_columns": decimal_columns}
    return {
        "columns": list(frame.columns),
        "rows": pack(list(frame.itertuples(index=False, name=None))),
    }


def frame_unpack(value: dict[str, Any]) -> pd.DataFrame:
    rows = unpack(value["rows"])
    for row in rows:
        for index in value.get("decimal_columns", ()):
            if row[index] is not None:
                row[index] = Decimal(row[index])
    return pd.DataFrame(rows, columns=value["columns"], dtype=object)


def authority_unpack(value: dict[str, Any]) -> ProductClassificationAuthorityRead:
    values = unpack(value)
    values["status"] = ClassificationStatus(values["status"])
    mappings = []
    for row in values["mappings"]:
        row["classification"] = ProductClassification(row["classification"])
        mappings.append(ProductClassificationMapping(**row))
    rules = []
    for row in values["rules"]:
        row["classification"] = ProductClassification(row["classification"])
        row["authority_type"] = ClassificationAuthorityType(row["authority_type"])
        rules.append(ProductClassificationRule(**row))
    values.update(
        mappings=tuple(mappings),
        rules=tuple(rules),
        mapping_versions=tuple(values["mapping_versions"]),
    )
    return ProductClassificationAuthorityRead(**values)


def query_signature(sql: str, binds: dict[str, Any]) -> str:
    return digest({"sql": sql, "binds": pack(binds)})


def lifecycle_query(plan: Any, io: Any, cutoff: str) -> tuple[str, dict[str, Any]]:
    return product_lifecycle_sql(
        stock_codes=plan.stock_codes,
        cutoff_date=cutoff,
        basis_from=plan.basis_from,
        basis_to=plan.basis_to,
        stock_mode=plan.stock_mode,
        product_group_codes=plan.product_group_codes,
        product_di_codes=plan.product_di_codes,
        product_class_codes=plan.product_class_codes,
        price_lookback_from=snapshots._month_start_months_before(plan.basis_from, 9),
        include_first_outbound=False,
        force_hash_join=plan.company_id == 8,
        snapshot_projection_only=True,
        exclude_management_only=True,
        seek_char5_monthly_stock=plan.company_id in (12, 13)
        and plan.stock_mode == "real",
        io_scope=io,
        average_purchase_price=True,
        precomputed_purchase_prices=False,
    )


class CaptureSession:
    def __init__(
        self,
        connection: Any,
        company_id: int,
        timeout: int,
        progress: Callable[[str], None] | None = None,
    ):
        self.connection, self.company_id, self.timeout = connection, company_id, timeout
        self.progress = progress or (lambda _message: None)
        self.metrics: dict[str, Any] = {}
        self.prepare_bindings = None

    def query(self, stage: str, sql: str, binds: dict[str, Any]) -> pd.DataFrame:
        started = time.perf_counter()
        fingerprint = digest(sql)[:16]
        self.progress(f"stage={stage} phase=execute fingerprint={fingerprint}")
        cursor = None
        phase = "execute"
        try:
            compiled = text(sql).compile(dialect=self.connection.dialect)
            raw = getattr(
                self.connection.connection,
                "driver_connection",
                self.connection.connection,
            )
            raw.timeout = self.timeout
            cursor = raw.cursor()
            names = compiled.positiontup or ()
            params = tuple(binds[name] for name in names)
            if self.prepare_bindings is not None:
                self.prepare_bindings(cursor, params)
            cursor.execute(str(compiled), *params)
            executed = time.perf_counter()
            phase = "fetch"
            columns = [str(column[0]) for column in cursor.description]
            rows = []
            while True:
                self.progress(
                    f"stage={stage} phase=fetch rows={len(rows)} fingerprint={fingerprint}"
                )
                batch = cursor.fetchmany(10000)
                if not batch:
                    break
                rows.extend(tuple(row) for row in batch)
            finished = time.perf_counter()
            self.metrics[stage] = dict(
                execute_ms=round((executed - started) * 1000, 3),
                fetch_ms=round((finished - executed) * 1000, 3),
                rows=len(rows),
                fingerprint=fingerprint,
                retry=0,
            )
            return pd.DataFrame(rows, columns=columns, dtype=object)
        except BaseException as exc:
            self.metrics[stage] = dict(
                phase=phase,
                error_type=type(exc).__name__,
                elapsed_ms=round((time.perf_counter() - started) * 1000, 3),
                fingerprint=fingerprint,
                retry=0,
            )
            log.warning(
                "[snapshot.capture] company_id=%s stage=%s phase=%s error_type=%s elapsed_ms=%s fingerprint=%s retry=0",
                self.company_id,
                stage,
                phase,
                type(exc).__name__,
                round((time.perf_counter() - started) * 1000, 3),
                fingerprint,
            )
            if isinstance(exc, Exception):
                state = (
                    str(exc.args[0])
                    if exc.args
                    and len(str(exc.args[0])) == 5
                    and str(exc.args[0]).isalnum()
                    else "unknown"
                )
                raise SnapshotContractError(
                    f"SOURCE_CAPTURE_FAILED: stage={stage} phase={phase} sqlstate={state} fingerprint={fingerprint}"
                ) from exc
            raise
        finally:
            if cursor is not None:
                cursor.close()


@contextmanager
def erp_snapshot_session(company_id: int, timeout: int, progress: Any = None):
    if not 1 <= timeout <= 120:
        raise ValueError("capture timeout must be 1..120")
    previous = get_current_company_id()
    set_current_company_id(company_id)
    try:
        if progress is not None:
            progress(f"stage=erp_connection phase=start timeout_s={timeout}")
        with get_engine().connect() as base_connection:
            raw = getattr(
                base_connection.connection,
                "driver_connection",
                base_connection.connection,
            )
            raw.timeout = timeout
            connection = base_connection.execution_options(isolation_level="SNAPSHOT")
            with connection.begin():
                if progress is not None:
                    progress("stage=erp_snapshot_guard phase=execute")
                enabled = connection.execute(
                    text(
                        "SELECT snapshot_isolation_state FROM sys.databases WHERE database_id=DB_ID()"
                    )
                ).scalar_one()
                if int(enabled) != 1:
                    raise SnapshotContractError(
                        "SOURCE_VERSION_UNAVAILABLE: ERP SNAPSHOT isolation is not enabled; no fallback or ALTER is executed"
                    )
                if progress is not None:
                    progress("stage=erp_identity phase=execute")
                identity = connection.execute(
                    text(
                        "SELECT DB_NAME(),CONVERT(nvarchar(128),SERVERPROPERTY('ServerName'))"
                    )
                ).fetchone()
                if identity is None or any(
                    not str(value or "").strip() for value in identity
                ):
                    raise SnapshotContractError("SOURCE_IDENTITY_UNAVAILABLE")
                session = CaptureSession(connection, company_id, timeout, progress)
                session.metadata_select_count = 2
                session.target_fingerprint = digest(
                    [str(value).strip() for value in identity]
                )
                yield session
    except Exception as exc:
        if isinstance(exc, SnapshotContractError):
            raise
        raise SnapshotContractError(
            f"SOURCE_VERSION_UNAVAILABLE: {type(exc).__name__}; no fallback, retry or DB setting change"
        ) from exc
    finally:
        set_current_company_id(previous)


def raw_inbound_query(
    plan: Any, io: Any, first_month: str, *, lossless: bool = False
) -> tuple[str, dict[str, Any]]:
    binds = {"monthly_from": first_month + "01", "monthly_to": plan.basis_to}
    scope = _r110_scope(plan, io, binds)
    # PK roles come from IO_PK, not transaction-statement linkage columns.
    pk = IO_PK["rddbc110"]
    raw_code = ", RTRIM(I.Rd11_Physic_Cd) AS raw_product_code" if lossless else ""
    original = "COALESCE(I.Rd11_Supply_Price,0)" if lossless else "I.Rd11_Supply_Price"
    final = "COALESCE(I.Rd11_Fin_Supply_Price,I.Rd11_Supply_Price,0)" if lossless else "I.Rd11_Fin_Supply_Price"
    sql = f"""SELECT I.{pk[0]} AS purchase_date, I.{pk[1]} AS vendor_code,
        CONVERT(varchar(100),I.{pk[2]}) AS purchase_seq,
        LTRIM(RTRIM(I.Rd11_Physic_Cd)) AS product_code,
        LTRIM(RTRIM(I.Rd11_Stock_Cd)) AS stock_code,
        LTRIM(RTRIM(I.Rd11_Io_Gu)) AS io_code,
        I.Rd11_Quantity AS paid_quantity,I.Rd11_Oquantity AS bonus_quantity,
        {original} AS original_supply_amount,
        {final} AS final_supply_amount{raw_code}
        FROM dbo.Rddbc110 AS I {scope}
        ORDER BY I.{pk[0]},I.{pk[1]},I.{pk[2]}"""
    return sql, binds


def _trade_rows(
    source: str,
    frame: pd.DataFrame,
    products: set[str],
    *,
    historical: bool = False,
    known=None,
):
    seen = set()
    for values in frame.itertuples(index=False, name=None):
        row = dict(zip(frame.columns, values))
        day_key, sequence = (
            ("purchase_date", "purchase_seq")
            if source == "R110"
            else ("outbound_date", "outbound_seq")
        )
        pk = tuple(
            "" if row.get(key) is None else str(row[key]).strip()
            for key in (day_key, "vendor_code", sequence)
        )
        if any(not value for value in pk) or pk in seen:
            raise SnapshotContractError(f"{source} source PK is missing or duplicated")
        try:
            if len(pk[0]) != 8:
                raise ValueError
            date(int(pk[0][:4]), int(pk[0][4:6]), int(pk[0][6:]))
        except ValueError as exc:
            raise SnapshotContractError(f"{source} source PK date is invalid") from exc
        seen.add(pk)
        code = "" if row["product_code"] is None else str(row["product_code"]).strip()
        if not code:
            raise SnapshotContractError(f"{source} source product identity is missing")
        payload = canonical(
            {
                "row": pack(row),
                "historical_seed": historical,
                "context_only": code not in products,
            }
        )
        item = Evidence(source, canonical(pk), code, pk[0][:6], payload)
        old = (known or {}).get((source, item.identity))
        yield old if old == item else item


class CapturedContext(SnapshotRevisionContext):
    @cached_property
    def captured(self) -> Mapping[str, Any]:
        return _freeze(json.loads(dict(self.state.inputs)["capture"]))

    @property
    def lifecycle_cutoff(self) -> str:
        return self.captured["cutoff"]

    def verify_source(self) -> None:
        # Immutable replay, NOT a claim that live ERP still equals this capture.
        if (
            self.revision.effective_checksum != self.state.checksum
            or self.captured["contract"] != CAPTURE_CONTRACT
            or self.captured["isolation"] != "SNAPSHOT"
        ):
            raise SnapshotContractError("captured source version is corrupt")

    def query(
        self, company_id: int, sql: str, binds: dict[str, Any], _timeout: int
    ) -> pd.DataFrame:
        if company_id != self.state.scope.company_id:
            raise SnapshotContractError("capture replay company mismatch")
        signature = query_signature(sql, binds)
        if signature == self.captured["source1_signature"]:
            return frame_unpack(self.captured["source1"])
        if signature != self.captured["source2_signature"]:
            raise SnapshotContractError("capture replay query contract changed")
        return pd.concat(
            self.source2_chunks(company_id, sql, binds, _timeout), ignore_index=True
        )

    def source2_chunks(
        self, company_id: int, sql: str, binds: dict[str, Any], _timeout: int
    ):
        if (
            company_id != self.state.scope.company_id
            or query_signature(sql, binds) != self.captured["source2_signature"]
        ):
            raise SnapshotContractError("capture replay query/company contract changed")
        if self.state.trade_coverage == "change_tracking":
            from app.services.monthly_io_change_tracking import source_rows, outbound_frame
            plan = snapshots.build_frequency_snapshot_plan(**{
                key: unpack(self.captured["plan"])[key] for key in (
                    "company_id", "evaluation_month", "stock_codes", "product_group_codes",
                    "product_di_codes", "product_class_codes", "io_gu_codes", "stock_mode")})
            frame = outbound_frame(source_rows(self.state, "R120", plan))
            if frame.empty:
                yield frame
            for start in range(0, len(frame), 50000):
                yield frame.iloc[start:start+50000]
            return
        rows = []
        columns = self.captured["source2_columns"]
        for trade in self.state.trades:
            if trade.source != "R120":
                continue
            rows.append(unpack(json.loads(trade.payload_json)["row"]))
            if len(rows) == 50000:
                yield pd.DataFrame(rows, columns=columns, dtype=object)
                rows = []
        # Preserve the empty-stream column contract, too.
        yield pd.DataFrame(rows, columns=columns, dtype=object)

    def classification(self, *, company_id: int, as_of: date):
        if (
            company_id != self.state.scope.company_id
            or as_of.strftime("%Y%m%d") != self.lifecycle_cutoff
        ):
            raise SnapshotContractError("capture classification scope mismatch")
        return authority_unpack(self.captured["classification"])

    @property
    def projection(self):
        return tuple(unpack(self.captured["projection"]))

    def monthly_item(self, month: str) -> MonthlyIoMaterialization:
        facts = tuple(
            fact_from_payload(row)
            for row in self.captured["pending_facts"]
            if row["basis_month"] == month
        )
        if (
            month != self.captured["plan"]["basis_to"][:6]
            or month in self.state.scope.months
        ):
            raise SnapshotContractError(
                "capture cannot create an old or already approved month"
            )
        return MonthlyIoMaterialization(
            self.state.scope.company_id,
            month,
            self.state.scope.profile_fingerprint,
            self.state.scope.scope_fingerprint,
            tuple(code for code, _ in self.state.products),
            self.state.scope.stock_codes,
            facts,
        )


def repositories(company_id: int, timeout: int):
    def reader():
        return connect_company_analytics_db(company_id, "reader", timeout=timeout)

    def writer():
        return connect_company_analytics_db(company_id, "writer", timeout=timeout)

    return SqlServerMonthlyIoRepository(
        reader, writer
    ), SqlServerMonthlyIoRevisionRepository(reader, writer, timeout=timeout)


def _read_bases(plan: Any, io: Any, repo: Any):
    first_six = snapshots._month_start_months_before(plan.basis_from, 3)[:6]
    historical = repo.list_approved_months_before(
        company_id=plan.company_id,
        before_month=first_six,
        profile_fingerprint=plan.profile_fingerprint,
        scope_fingerprint=io.fingerprint(plan.profile_fingerprint),
    )
    if not historical:
        raise SnapshotContractError("approved historical seed is missing")
    first = int(historical[0][:4]) * 12 + int(historical[0][4:]) - 1
    last = int(plan.basis_to[:4]) * 12 + int(plan.basis_to[4:6]) - 1
    months = tuple(f"{i // 12:04d}{i % 12 + 1:02d}" for i in range(first, last + 1))
    stored = []
    for month in months:
        try:
            stored.append(
                repo.read_current_for_scope(
                    company_id=plan.company_id,
                    basis_month=month,
                    profile_fingerprint=plan.profile_fingerprint,
                    scope_fingerprint=io.fingerprint(plan.profile_fingerprint),
                    stock_codes=plan.stock_codes,
                )
            )
        except LookupError:
            if month != months[-1]:
                raise SnapshotContractError(
                    "approved historical month is missing; no backfill is performed"
                ) from None
    return tuple(stored)


def base_loader(monthly_repo: Any, cached=()):
    cache = {
        (
            row.materialization.company_id,
            BasePin(
                row.materialization.basis_month,
                row.manifest_id,
                row.generation_no,
                row.materialization.checksum,
            ),
        ): row
        for row in cached
    }

    def rows(scope, pins):
        stored = []
        for pin in pins:
            key = (scope.company_id, pin)
            if key not in cache:
                reference = MonthlyIoMaterialization(
                    scope.company_id,
                    pin.month,
                    scope.profile_fingerprint,
                    scope.scope_fingerprint,
                    (),
                    scope.stock_codes,
                    (),
                )
                cache[key] = monthly_repo.read_generation(reference, pin.generation_no)
            row = cache[key]
            if (
                (row.materialization.company_id, row.materialization.basis_month,
                 row.manifest_id, row.generation_no, row.materialization.checksum)
                != (
                    scope.company_id,
                    pin.month,
                    pin.manifest_id,
                    pin.generation_no,
                    pin.checksum,
                )
                or (row.status, row.approval_status) != ("published", "approved")
                or (
                    row.materialization.profile_fingerprint != scope.profile_fingerprint
                    or row.materialization.scope_fingerprint != scope.scope_fingerprint
                    or row.materialization.stock_codes != scope.stock_codes
                )
            ):
                raise SnapshotContractError("pinned approved monthly identity changed")
            stored.append(row)
        return stored

    def load(scope, pins, products):
        stored = rows(scope, pins)
        return bootstrap_legacy(scope, stored, current_products=products)

    load.verify = rows
    return load


def load_context(
    plan: Any, checksum: str, *, timeout: int = 120, repos=None, base_cache=()
) -> CapturedContext:
    monthly, revisions = repos or repositories(plan.company_id, timeout)
    revisions.require_schema()
    revision, state = revisions.load_state(
        checksum,
        company_id=plan.company_id,
        load_bases=base_loader(monthly, base_cache),
    )
    from app.services.monthly_io_universe_supplement import is_supplement, context_from_state
    if is_supplement(state):
        return context_from_state(plan, revision, state, monthly=monthly, timeout=timeout, revisions=revisions)
    if state.trade_coverage == "aggregate_only":
        raise SnapshotContractError("aggregate revision needs explicit effective month pins, not a capture")
    context = CapturedContext(revision, state, lambda: state)
    context.verify_source()
    return context


def capture_state(
    plan: Any,
    stored: tuple[Any, ...],
    *,
    previous: RevisionState | None = None,
    timeout: int = 120,
    cutoff: str | None = None,
    session_factory=erp_snapshot_session,
    authority_loader=load_effective_company_classification_authority,
    scope_loader=snapshots.resolve_dashboard_profile_stock_scope,
    progress=None,
):
    old_capture = json.loads(dict(previous.inputs).get("capture", "{}")) if previous else {}
    qualifying_dates = previous is None or has_qualifying_dates(old_capture)
    io = resolve_saved_io_scope(plan.io_gu_codes, confirmed_trade_roles=True)
    if io.unclassified_codes:
        raise SnapshotContractError("capture Saved I/O is unclassified")
    last_day = date(
        int(plan.evaluation_month[:4]),
        int(plan.evaluation_month[4:]),
        calendar.monthrange(
            int(plan.evaluation_month[:4]), int(plan.evaluation_month[4:])
        )[1],
    )
    cutoff = cutoff or min(last_day, snapshots.kst_today()).strftime("%Y%m%d")
    as_of = date.fromisoformat(f"{cutoff[:4]}-{cutoff[4:6]}-{cutoff[6:]}")
    if progress is not None:
        progress("stage=classification_profile_capture phase=start")
    authority = authority_loader(company_id=plan.company_id, as_of=as_of)
    if authority.status not in {
        ClassificationStatus.READY,
        ClassificationStatus.UNMAPPED,
    }:
        raise SnapshotContractError("capture classification authority unavailable")
    settings_before = scope_loader(company_id=plan.company_id)
    months = tuple(row.materialization.basis_month for row in stored)
    if not months:
        raise SnapshotContractError("capture requires approved monthly bases")
    scope = RevisionScope(
        plan.company_id,
        plan.evaluation_month,
        plan.profile_fingerprint,
        io.fingerprint(plan.profile_fingerprint),
        plan.stock_codes,
        months,
    )
    pins = tuple(
        BasePin(
            row.materialization.basis_month,
            row.manifest_id,
            row.generation_no,
            row.materialization.checksum,
        )
        for row in stored
    )
    # The operating price contract needs six completed months plus one latest
    # historical seed. Do not grow the raw R110 scan from the first-ever Fact.
    first = snapshots._month_start_months_before(plan.basis_from, 3)[:6]
    seed = snapshots._month_start_months_before(plan.basis_from, 4)[:6]
    r120_from = snapshots._month_start_months_before(plan.basis_from, 9)
    index = int(months[0][:4]) * 12 + int(months[0][4:])
    first_fact_month = f"{index // 12:04d}{index % 12 + 1:02d}"
    with session_factory(plan.company_id, timeout, progress) as session:
        master = session.query(
            "product_membership",
            *monthly_product_universe_sql(plan, include_attributes=True),
        )
        products = tuple(
            (str(row["product_code"]).strip(), canonical(pack(row)))
            for row in master.to_dict("records")
        )
        codes = {code for code, _ in products}
        lifecycle_sql, lifecycle_binds = lifecycle_query(plan, io, cutoff)
        lifecycle = session.query("source1", lifecycle_sql, lifecycle_binds)
        base = session.query(
            "r110_base", *r110_monthly_base_sql(plan, io, first_month=first,
                                                qualifying_dates=qualifying_dates)
        )
        prices = session.query(
            "r110_prices", *r110_monthly_price_sql(plan, io, first_month=first)
        )
        history = session.query(
            "r110_history", *r110_historical_tail_sql(plan, io, historical_month=seed)
        )
        inbound = session.query(
            "r110_trade_evidence", *raw_inbound_query(plan, io, first)
        )
        raw = session.query(
            "r120_trade_evidence",
            *snapshots.product_statistics_raw_event_stream_sql(
                plan, io_scope=io, include_original_supply=True
            ),
        )
        metrics = dict(session.metrics)
        target_fingerprint = session.target_fingerprint
        metrics["erp_source_select_count"] = (
            len(session.metrics) + session.metadata_select_count
        )
    if (
        pack(asdict(authority_loader(company_id=plan.company_id, as_of=as_of)))
        != pack(asdict(authority))
        or scope_loader(company_id=plan.company_id) != settings_before
    ):
        raise SnapshotContractError(
            "SOURCE_CHANGED: central Profile/classification changed during capture"
        )
    # Profile binding must also equal the plan used to compile every source query.
    check_plan = snapshots.build_frequency_snapshot_plan(
        company_id=plan.company_id,
        evaluation_month=plan.evaluation_month,
        **{
            key: getattr(settings_before, key)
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
    if check_plan != plan:
        raise SnapshotContractError(
            "SOURCE_CHANGED: capture Profile differs from requested plan"
        )
    python_start = time.perf_counter()
    if progress is not None:
        progress("stage=source_evidence_python phase=start")
    old_trades = (
        {(t.source, t.identity): t for t in previous.trades} if previous else {}
    )
    trades = tuple(_trade_rows("R110", inbound, codes, known=old_trades)) + tuple(
        _trade_rows("R110", history, codes, historical=True, known=old_trades)
    )
    trades += tuple(_trade_rows("R120", raw, codes, known=old_trades))
    if len({(trade.source, trade.identity) for trade in trades}) != len(trades):
        raise SnapshotContractError("source PK overlaps seed and current trade window")
    new_trades = {(t.source, t.identity): t for t in trades}
    affected = set()
    for key in old_trades.keys() | new_trades.keys():
        if old_trades.get(key) != new_trades.get(key):
            for row in (old_trades.get(key), new_trades.get(key)):
                if row is not None and row.source == "R120":
                    if row.month >= r120_from[:6]:
                        affected.add((row.month, row.product_code))
    if previous is None or previous.trade_coverage == "aggregate_only":
        affected.update(
            (fact.basis_month, fact.product_code)
            for row in stored
            for fact in row.materialization.facts
            if fact.source_kind == "R120" and fact.basis_month >= r120_from[:6]
        )
        affected.update(
            (str(row.outbound_date)[:6], str(row.product_code))
            for row in raw.itertuples(index=False)
        )
    if progress is not None:
        progress("stage=monthly_fact_python phase=start")
    monthly_plan = replace(plan, basis_from=max(first_fact_month + "01", r120_from))
    selected = raw.loc[
        [
            ((str(row.outbound_date)[:6], str(row.product_code)) in affected)
            for row in raw.itertuples(index=False)
        ]
    ]
    current_r120 = r120_facts_from_raw_chunks(
        (selected,), plan=monthly_plan, io_scope=io, product_codes=codes,
        qualifying_dates=qualifying_dates,
    )
    current_r110 = r110_facts(base, prices, qualifying_dates=qualifying_dates)
    if qualifying_dates:
        verify_base_qualifying_dates(inbound, current_r110, day="purchase_date", role="io_code",
                                     selected=pd.Series(True, index=inbound.index))
        verify_r120_qualifying_dates(selected, current_r120, plan=monthly_plan, io_scope=io, product_codes=codes)
    prior_facts = previous.facts if previous else ()
    if previous is None:
        prior_facts = tuple(
            fact for row in stored for fact in row.materialization.facts
        )
    if previous and "capture" in dict(previous.inputs):
        prior_facts += tuple(
            fact_from_payload(row)
            for row in json.loads(dict(previous.inputs)["capture"])["pending_facts"]
        )
    retained = tuple(
        fact
        for fact in prior_facts
        if fact.source_kind == "R120"
        and (fact.basis_month, fact.product_code) not in affected
        and fact.product_code in codes
    )
    retained_inbound = tuple(
        fact
        for fact in prior_facts
        if fact.source_kind == "R110"
        and fact.basis_month < first
        and fact.row_kind != "PRICE_TAIL"
        and fact.product_code in codes
    )
    all_facts = (
        current_r110
        + r110_facts(pd.DataFrame(), history)
        + retained_inbound
        + retained
        + current_r120
    )
    # Raw price-history rows outside monthly Fact scope remain immutable evidence.
    raw_signature = query_signature(
        *snapshots.product_statistics_raw_event_stream_sql(plan, io_scope=io)
    )
    raw_changed = previous is None or any(
        key[0] == "R120" and old_trades.get(key) != new_trades.get(key)
        for key in old_trades.keys() | new_trades.keys()
    )
    projection_contract = digest(
        "".join(
            inspect.getsource(function)
            for function in (
                snapshots._python_product_statistics_projection_chunks,
                snapshots._aggregate_product_statistics_event_chunks,
                snapshots._stream_decimal,
                snapshots._stream_text,
            )
        )
    )
    if progress is not None:
        progress("stage=snapshot_projection_python phase=start")
    if (
        not raw_changed
        and old_capture.get("source2_signature") == raw_signature
        and old_capture.get("projection_contract") == projection_contract
    ):
        projection = old_capture["projection"]
    else:
        projection = pack(
            snapshots._aggregate_product_statistics_event_chunks(
                snapshots._python_product_statistics_projection_chunks(
                    (raw,),
                    basis_from=plan.basis_from,
                    io_scope=io,
                    progress_reporter=progress,
                )
            )
        )
    inputs = {
        "contract": CAPTURE_CONTRACT,
        **({"qualifying_dates": QUALIFYING_DATE_CONTRACT} if qualifying_dates else {}),
        "isolation": "SNAPSHOT",
        "cutoff": cutoff,
        "r110_from": first + "01",
        "r110_seed_month": seed,
        "r120_from": r120_from,
        "plan": pack(asdict(plan)),
        "target_fingerprint": target_fingerprint,
        "legacy_history_audit": "pre-capture transaction edits/zero-activity membership cannot be reconstructed",
        "source1": frame_pack(lifecycle),
        "source1_signature": query_signature(lifecycle_sql, lifecycle_binds),
        "source2_signature": raw_signature,
        "source2_columns": list(raw.columns),
        "projection": projection,
        "projection_contract": projection_contract,
        "classification": pack(asdict(authority)),
        "pending_facts": [
            fact_payload(fact) for fact in all_facts if fact.basis_month not in months
        ],
    }
    state = RevisionState(
        scope,
        pins,
        tuple(sorted(products)),
        tuple(f for f in all_facts if f.basis_month in months),
        trades,
        "snapshot_window",
        (("capture", canonical(inputs)),),
    )
    if progress is not None:
        progress("stage=capture_integrity_python phase=start")
    state.validate()
    metrics["python"] = dict(
        elapsed_ms=round((time.perf_counter() - python_start) * 1000, 3),
        changed_r120_partitions=len(affected),
        trade_rows=len(trades),
    )
    observed = {}
    for key in old_trades.keys() | new_trades.keys():
        old, new = old_trades.get(key), new_trades.get(key)
        if old == new:
            continue
        if old is None:
            reason = "baseline_observed" if previous is None else "entered_capture"
        elif new is None:
            lower = first if old.source == "R110" else r120_from[:6]
            if old.month < lower:
                reason = "window_exit_not_proven_delete"
            elif json.loads(old.payload_json).get("historical_seed"):
                reason = "historical_seed_reselected"
            elif old.product_code not in codes:
                reason = "left_product_scope"
            else:
                reason = "missing_from_same_capture_scope"
        elif json.loads(old.payload_json)["row"] != json.loads(new.payload_json)["row"]:
            reason = "modified_observed_row"
        else:
            reason = "coverage_or_membership_changed"
        observed[reason] = observed.get(reason, 0) + 1
    metrics["observed_trade_changes"] = observed
    return state, metrics


def _prepare_context_locked(
    plan: Any,
    *,
    apply: bool,
    created_by: str,
    timeout: int = 120,
    repos=None,
    capture=None,
    progress=None,
    change_tracking=False,
    ct_bootstrap=False,
) -> tuple[CapturedContext, dict[str, Any]]:
    if plan.basis_to >= snapshots.kst_today().strftime("%Y%m01"):
        raise SnapshotContractError(
            "source revision requires a fully closed source month"
        )
    monthly, revisions = repos or repositories(plan.company_id, timeout)
    if progress is not None:
        progress("stage=revision_schema_check phase=start")
    revisions.require_schema()
    io = resolve_saved_io_scope(plan.io_gu_codes, confirmed_trade_roles=True)
    if progress is not None:
        progress("stage=approved_fact_load phase=start")
    stored = _read_bases(plan, io, monthly)
    if progress is not None:
        progress("stage=revision_parent_load phase=start")
    parent = revisions.latest_checksum(
        company_id=plan.company_id,
        profile_fingerprint=plan.profile_fingerprint,
        scope_fingerprint=io.fingerprint(plan.profile_fingerprint),
        stock_codes=plan.stock_codes,
    )
    previous = None
    if parent:
        _, previous = revisions.load_state(
            parent, company_id=plan.company_id, load_bases=base_loader(monthly, stored)
        )
    if capture is None:
        if change_tracking or ct_bootstrap or (previous is not None and previous.trade_coverage == "change_tracking"):
            from app.services.monthly_io_change_tracking import capture_ct
            def capture(*args, **kwargs):
                return capture_ct(*args, **kwargs, bootstrap=ct_bootstrap)
        else:
            capture = capture_state
    current, metrics = capture(
        plan, stored, previous=previous, timeout=timeout, progress=progress
    )
    before = previous or bootstrap_legacy(
        current.scope, stored, current_products=current.products
    )
    if progress is not None:
        progress("stage=revision_delta_python phase=start")
    revision = make_revision(
        before,
        current,
        parent_checksum=parent,
        legacy_membership_unknown=previous is None,
    )
    if apply:
        active = revisions.save(revision, before=before, created_by=created_by)
        context = load_context(
            plan, active, timeout=timeout, repos=(monthly, revisions), base_cache=stored
        )
    else:
        context = CapturedContext(revision, current, lambda: current)
    return context, {
        "revision_checksum": context.revision_checksum,
        "effective_checksum": current.checksum,
        "changed_records": len(revision.changes),
        "metrics": metrics,
        "saved": apply,
        "legacy_history_audit": "pre-capture history remains unknown",
        "trade_coverage": current.trade_coverage,
    }


def _progress(progress):
    def report(message):
        snapshots.update_generation_progress(message)
        if progress is not None:
            progress(message)

    return report


def prepare_context(plan: Any, **kwargs):
    key = snapshots.selected_io_snapshot_key(
        plan, resolve_saved_io_scope(plan.io_gu_codes, confirmed_trade_roles=True)
    )
    kwargs["progress"] = _progress(kwargs.get("progress"))
    with snapshots.frequency_snapshot_generation_guard(
        plan, key=key, allow_owned_reentry=True
    ):
        return _prepare_context_locked(plan, **kwargs)


def _fresh_exact_locked(
    plan: Any,
    context: CapturedContext,
    expected_checksum: str,
    *,
    timeout: int = 120,
    repos=None,
    capture=None,
    progress=None,
) -> dict[str, Any]:
    metrics = assert_current_capture(
        plan, context, timeout=timeout, repos=repos, capture=capture, progress=progress
    )
    independent = snapshots.calculate_saved_io_three_grades_shadow(
        plan=plan,
        created_by=getpass.getuser(),
        timeout_seconds=timeout,
        query_executor=context.query,
        classification_authority_loader=context.classification,
        monthly_revision=context,
        progress_reporter=progress,
    )
    actual = independent["relational_snapshot"].checksum
    if actual != expected_checksum:
        raise SnapshotContractError(
            "CALCULATION_MISMATCH: same-version independent Snapshot differs"
        )
    return {
        "revision_checksum": context.revision_checksum,
        "effective_checksum": context.state.checksum,
        "exact_checksum": actual,
        "source_version_exact": "PASS",
        "metrics": metrics,
    }


def fresh_exact(plan: Any, context: CapturedContext, expected_checksum: str, **kwargs):
    key = snapshots.selected_io_snapshot_key(
        plan, resolve_saved_io_scope(plan.io_gu_codes, confirmed_trade_roles=True)
    )
    kwargs["progress"] = _progress(kwargs.get("progress"))
    with snapshots.frequency_snapshot_generation_guard(
        plan, key=key, allow_owned_reentry=True
    ):
        return _fresh_exact_locked(plan, context, expected_checksum, **kwargs)


def assert_current_capture(
    plan: Any,
    context: CapturedContext,
    *,
    timeout=120,
    repos=None,
    capture=None,
    progress=None,
):
    from app.services.monthly_io_universe_supplement import UniverseSupplementContext
    if isinstance(context, UniverseSupplementContext):
        return context.verified_metrics()
    if capture is None:
        if context.state.trade_coverage == "change_tracking":
            from app.services.monthly_io_change_tracking import capture_ct
            capture = capture_ct
        else:
            capture = capture_state
    monthly, _ = repos or repositories(plan.company_id, timeout)
    stored = _read_bases(
        plan,
        resolve_saved_io_scope(plan.io_gu_codes, confirmed_trade_roles=True),
        monthly,
    )
    fresh, metrics = capture(
        plan,
        stored,
        previous=context.state,
        timeout=timeout,
        cutoff=context.lifecycle_cutoff,
        progress=progress,
    )
    same = fresh.checksum == context.state.checksum
    if context.state.trade_coverage == "change_tracking":
        from app.services.monthly_io_change_tracking import semantic_checksum
        same = semantic_checksum(fresh) == semantic_checksum(context.state)
    if not same:
        raise SnapshotContractError(
            "SOURCE_CHANGED: captured ERP/Profile/classification version is no longer current"
        )
    if context.state.trade_coverage == "change_tracking":
        from app.services.monthly_io_change_tracking import verify_stored_facts
        verify_stored_facts(plan, context.state)
    return metrics


def company_plan(company_id: int, evaluation_month: str):
    scope = snapshots.resolve_dashboard_profile_stock_scope(company_id=company_id)
    return snapshots.build_frequency_snapshot_plan(
        company_id=company_id,
        evaluation_month=evaluation_month,
        **{
            key: getattr(scope, key)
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


def execute_monthly(
    plan: Any,
    *,
    builder,
    apply: bool,
    actor: str,
    checksum=None,
    timeout=120,
    progress=None,
    event_callback=None,
    change_tracking=False,
    ct_bootstrap=False,
):
    io = resolve_saved_io_scope(plan.io_gu_codes, confirmed_trade_roles=True)
    with snapshots.frequency_snapshot_generation_guard(
        plan, key=snapshots.selected_io_snapshot_key(plan, io)
    ):
        if checksum:
            context, trace = (
                load_context(plan, checksum, timeout=timeout),
                {"revision_checksum": checksum, "loaded": True},
            )
            if change_tracking and context.state.trade_coverage != "change_tracking":
                raise SnapshotContractError("requested CT context is not CT-backed")
        else:
            context, trace = prepare_context(
                plan, apply=apply, created_by=actor, timeout=timeout, progress=progress,
                **({"change_tracking":True,"ct_bootstrap":ct_bootstrap} if change_tracking else {})
            )
        result = builder(
            plan.company_id,
            plan.evaluation_month,
            apply=apply,
            plan_only=False,
            timeout=timeout,
            created_by=actor,
            event_callback=event_callback,
            monthly_revision=context,
        )
        result["source_revision"] = trace
        return result


def execute_snapshot(
    plan: Any, *, actor: str, checksum=None, timeout=120, progress=None, repository=None,
    change_tracking=False, ct_bootstrap=False,
):
    io = resolve_saved_io_scope(plan.io_gu_codes, confirmed_trade_roles=True)
    with snapshots.frequency_snapshot_generation_guard(
        plan, key=snapshots.selected_io_snapshot_key(plan, io)
    ):
        if checksum:
            context, trace = (
                load_context(plan, checksum, timeout=timeout),
                {"revision_checksum": checksum, "loaded": True},
            )
            if change_tracking and context.state.trade_coverage != "change_tracking":
                raise SnapshotContractError("requested CT context is not CT-backed")
        else:
            context, trace = prepare_context(
                plan, apply=True, created_by=actor, timeout=timeout, progress=progress,
                **({"change_tracking":True,"ct_bootstrap":ct_bootstrap} if change_tracking else {})
            )
        result = snapshots.generate_frequency_snapshot_draft(
            plan=plan,
            created_by=actor,
            timeout_seconds=timeout,
            saved_io_full=True,
            monthly_revision=context,
            repository=repository,
            progress_reporter=progress,
        )
        return result, trace
