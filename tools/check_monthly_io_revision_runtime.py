"""DB-free official CLI/capture/approval/Reader integration contracts."""

from __future__ import annotations

import copy
import io
import json
import sys
import tempfile
import unittest
from contextlib import ExitStack, contextmanager, redirect_stdout
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services import monthly_io_revision_runtime as runtime  # noqa: E402
from app.services import dashboard_inventory_frequency_snapshot_service as service  # noqa: E402
from app.services.dashboard_inventory_frequency_snapshot import SnapshotContractError  # noqa: E402
from app.services.monthly_io_components import r110_facts  # noqa: E402
from app.services.monthly_io_revision import apply_revision  # noqa: E402
from app.services.monthly_io_revision_migration import MONTHLY_IO_REVISION_MIGRATIONS  # noqa: E402
from app.services.sql_server_monthly_io_repository import MonthlyIoMaterialization  # noqa: E402
from app.services.sql_server_snapshot_repository import SqlServerSnapshotRepository  # noqa: E402
from app.services.sql_server_monthly_io_revision_repository import (  # noqa: E402
    SqlServerMonthlyIoRevisionRepository,
    header,
    record_snapshot_approval,
    verify_snapshot_dependency,
)
from app.services.ssai_analytics_snapshot_migration import (  # noqa: E402
    apply_snapshot_migrations,
    snapshot_migrations,
    SnapshotMigrationError,
)
from tools import build_monthly_io_company as build_cli  # noqa: E402
from tools import approve_monthly_io_company as monthly_cli  # noqa: E402
from tools import generate_dashboard_inventory_frequency_snapshot as snapshot_cli  # noqa: E402
from tools import inspect_approve_dashboard_inventory_frequency_snapshot as approval_cli  # noqa: E402
from tools.check_snapshot_draft_visibility_contract import _PublishedPlusDraftRepository  # noqa: E402
from tools.check_saved_io_contract_profit_20261018 import _authority  # noqa: E402

CAPTURE_STATE = runtime.capture_state


class MemoryRevisions(SqlServerMonthlyIoRevisionRepository):
    def __init__(self):
        self.rows = {}
        self.parents = []

    def require_schema(self):
        return None

    def latest_checksum(self, **_kwargs):
        return self.parents[-1] if self.parents else None

    def read(self, checksum, *, company_id):
        row = self.rows[checksum]
        if row.scope.company_id != company_id:
            raise SnapshotContractError("fixture company mismatch")
        return row

    def save(self, revision, *, before, created_by):
        assert created_by
        if revision.checksum in self.rows:
            return revision.checksum
        if revision.parent_checksum != self.latest_checksum():
            raise SnapshotContractError("fixture stale parent")
        apply_revision(before, revision, expected_parent=revision.parent_checksum)
        if (
            revision.parent_checksum
            and revision.before_checksum == revision.effective_checksum
        ):
            return revision.parent_checksum
        self.rows[revision.checksum] = revision
        self.parents.append(revision.checksum)
        return revision.checksum


class MonthlyRepository:
    def __init__(self, fixture, *, complete):
        self.fixture = fixture
        self.approved = {}
        self.pending = None
        self.saved_months = []
        for index, month in enumerate(
            f"2026{n:02}" for n in range(3, 12 if complete else 11)
        ):
            facts = tuple(f for f in fixture.r110 if f.basis_month == month)
            if complete and month == "202611":
                facts += fixture.r120_current()
            item = MonthlyIoMaterialization(
                fixture.plan.company_id,
                month,
                fixture.plan.profile_fingerprint,
                fixture.io.fingerprint(fixture.plan.profile_fingerprint),
                ("00001",),
                ("00001",),
                facts,
            )
            self.approved[month] = SimpleNamespace(
                manifest_id=index + 1,
                generation_no=1,
                status="published",
                approval_status="approved",
                materialization=item,
            )

    def list_approved_months_before(self, **kwargs):
        return tuple(month for month in self.approved if month < kwargs["before_month"])

    def read_current_for_scope(self, **kwargs):
        if kwargs["basis_month"] not in self.approved:
            raise LookupError
        return self.approved[kwargs["basis_month"]]

    def read_approved_manifest_for_scope(self, **kwargs):
        row = self.read_current_for_scope(**kwargs)
        return dict(
            manifest_id=row.manifest_id,
            generation_no=row.generation_no,
            checksum=row.materialization.checksum,
            product_universe_fingerprint=row.materialization.product_universe_fingerprint,
            product_count=len(row.materialization.product_codes),
            source_verified_at="2026-11-01",
        )

    def read_generation(self, reference, generation_no):
        row = self.approved.get(reference.basis_month, self.pending)
        if row is None or row.generation_no != generation_no:
            raise LookupError
        return row

    def read_pending_exact(self, item):
        return (
            self.pending
            if self.pending and self.pending.materialization.checksum == item.checksum
            else None
        )

    def save_draft(self, item, *, created_by):
        assert created_by
        self.saved_months.append(item.basis_month)
        self.pending = SimpleNamespace(
            manifest_id=99,
            generation_no=1,
            status="draft",
            approval_status="pending",
            materialization=item,
        )
        return self.pending

    def approve_checked(self, item, generation_no, **kwargs):
        assert (
            kwargs["exact_confirmed"] and kwargs["expected_checksum"] == item.checksum
        )
        assert kwargs["approval_event"].details["revision_checksum"]
        row = self.pending
        row.status, row.approval_status = "published", "approved"
        self.approved[item.basis_month] = row
        return row

    def read_current(self, item):
        return self.approved[item.basis_month]


class SnapshotRepository(_PublishedPlusDraftRepository):
    def __init__(self):
        super().__init__()
        self.proof = None

    def publish_relational(self, snapshot, **kwargs):
        kwargs.pop("saved_io_verified", None)
        return super().publish_relational(snapshot, **kwargs)

    def approve_checked(self, key, generation_no, **kwargs):
        assert key == self.key and generation_no == 2
        proof = kwargs["revision_proof"]
        assert proof["exact_checksum"] == self.relational_snapshot.checksum
        self.proof = proof
        self.no_op = True


class Fixture:
    def __init__(self, company=4, complete=True):
        self.settings = SimpleNamespace(
            stock_codes=("00001",),
            product_group_codes=(),
            product_di_codes=(),
            product_class_codes=(),
            io_gu_codes=("001", "008", "090", "580", "590", "690"),
            stock_mode="real",
            scope_source="stored",
        )
        self.plan = service.build_frequency_snapshot_plan(
            company_id=company,
            evaluation_month="202612",
            **{
                key: value
                for key, value in vars(self.settings).items()
                if key != "scope_source"
            },
        )
        self.settings.company_id = company
        self.io = runtime.resolve_saved_io_scope(
            self.plan.io_gu_codes, confirmed_trade_roles=True
        )
        self.lifecycle = pd.DataFrame(
            [
                dict(
                    product_code="00001",
                    first_normal_inbound_month="202601",
                    current_stock_present=1,
                    basis_inbound_present=1,
                    avg_purchase_unit_cost=Decimal("100.0000000000"),
                    purchase_price_basis_month="202611",
                    purchase_price_basis_kind="three_month",
                    excluded_purchase_trade_count=0,
                    excluded_purchase_quantity=Decimal(0),
                    excluded_purchase_amount=Decimal(0),
                    original_purchase_quantity=Decimal(2),
                    original_purchase_amount=Decimal(200),
                    purchase_center_price=Decimal(100),
                    representative_vendor_code="00100",
                    purchase_cost_apply_code="50002",
                )
            ],
            dtype=object,
        )
        self.master = pd.DataFrame(
            [
                dict(
                    product_code="00001",
                    product_group_key="0013:A",
                    product_di_key="0004:A",
                    product_class_key="0031:A",
                )
            ],
            dtype=object,
        )
        self.base = pd.DataFrame(
            [
                dict(
                    basis_month=month,
                    product_code="00001",
                    stock_code="00001",
                    io_code="001",
                    source_row_count=1,
                    source_paid_quantity=Decimal(1),
                    source_bonus_quantity=Decimal(0),
                    source_original_supply_amount=Decimal(100),
                    source_final_supply_amount=Decimal(100),
                )
                for month in ("202610", "202611")
            ],
            dtype=object,
        )
        self.prices = pd.DataFrame(
            [
                dict(
                    row_kind="PRICE_BUCKET",
                    basis_month=month,
                    product_code="00001",
                    raw_product_code="",
                    unit_price=Decimal("100.000000"),
                    trade_count=1,
                    paid_quantity=Decimal(1),
                    supply_amount=Decimal(100),
                    purchase_date=None,
                    purchase_seq=None,
                    vendor_code=None,
                    tie_count=None,
                    tie_conflict=False,
                )
                for month in ("202610", "202611")
            ],
            dtype=object,
        )
        self.r110 = r110_facts(self.base, self.prices)
        self.history = self.prices.iloc[:0].copy()
        self.inbound = pd.DataFrame(
            [
                dict(
                    purchase_date=month + "01",
                    vendor_code="00100",
                    purchase_seq="00001",
                    product_code="00001",
                    stock_code="00001",
                    io_code="001",
                    paid_quantity=Decimal(1),
                    bonus_quantity=Decimal(0),
                    original_supply_amount=Decimal(100),
                    final_supply_amount=Decimal(100),
                )
                for month in ("202610", "202611")
            ],
            dtype=object,
        )
        self.raw = pd.DataFrame(
            [
                dict(
                    outbound_date="20261101",
                    vendor_code="00020",
                    outbound_seq="00001",
                    product_code="00001",
                    stock_code="00001",
                    io_gcode="0012",
                    io_tcode="580",
                    cost_apply_code="50002",
                    outbound_quantity=Decimal(2),
                    paid_quantity=Decimal(2),
                    supply_amount=Decimal(300),
                    original_supply_amount=Decimal(300),
                )
            ],
            dtype=object,
        )
        self.monthly = MonthlyRepository(self, complete=complete)
        self.revisions = MemoryRevisions()
        self.snapshot = SnapshotRepository()
        self.calls = []

    def r120_current(self):
        return runtime.r120_facts_from_raw_chunks(
            (self.raw,), plan=self.plan, io_scope=self.io, product_codes={"00001"}
        )

    @contextmanager
    def session(self, company, timeout, progress):
        assert company == self.plan.company_id and timeout == 120
        fixture = self

        class Session:
            metrics = {}
            target_fingerprint = "f" * 64
            metadata_select_count = 2

            def query(self, stage, sql, binds):
                assert "SELECT" in sql and "INSERT" not in sql and "UPDATE" not in sql
                fixture.calls.append((stage, sql, binds))
                self.metrics[stage] = {
                    "rows": 0,
                    "execute_ms": 0,
                    "fetch_ms": 0,
                    "fingerprint": "fixture",
                }
                if progress:
                    progress(f"stage={stage} phase=fixture")
                if stage == "r110_base" and "AS first_qualifying_date" in sql:
                    keys = ["basis_month", "product_code", "stock_code", "io_code"]
                    bounds = (fixture.inbound.assign(basis_month=lambda r: r.purchase_date.str[:6])
                              .groupby(keys).purchase_date.agg(first_qualifying_date="min", last_qualifying_date="max")
                              .reset_index())
                    return fixture.base.merge(bounds, on=keys, how="left", validate="one_to_one")
                return {
                    "product_membership": fixture.master,
                    "source1": fixture.lifecycle,
                    "r110_base": fixture.base,
                    "r110_prices": fixture.prices,
                    "r110_history": fixture.history,
                    "r110_trade_evidence": fixture.inbound,
                    "r120_trade_evidence": fixture.raw,
                }[stage].copy()

        yield Session()

    def capture(self, *args, **kwargs):
        return CAPTURE_STATE(
            *args,
            **kwargs,
            session_factory=self.session,
            authority_loader=_authority,
            scope_loader=lambda **_args: self.settings,
        )

    @contextmanager
    def patched(self):
        with tempfile.TemporaryDirectory() as root, ExitStack() as stack:
            stack.enter_context(
                patch.object(service.tempfile, "gettempdir", return_value=root)
            )
            stack.enter_context(
                patch.object(
                    runtime, "repositories", return_value=(self.monthly, self.revisions)
                )
            )
            stack.enter_context(
                patch.object(runtime, "capture_state", side_effect=self.capture)
            )
            stack.enter_context(
                patch.object(
                    service,
                    "resolve_dashboard_profile_stock_scope",
                    return_value=self.settings,
                )
            )
            stack.enter_context(
                patch.object(
                    build_cli,
                    "resolve_dashboard_profile_stock_scope",
                    return_value=self.settings,
                )
            )
            stack.enter_context(
                patch.object(
                    monthly_cli,
                    "resolve_dashboard_profile_stock_scope",
                    return_value=self.settings,
                )
            )
            stack.enter_context(
                patch.object(
                    snapshot_cli,
                    "resolve_dashboard_profile_stock_scope",
                    return_value=self.settings,
                )
            )
            stack.enter_context(
                patch.object(
                    approval_cli,
                    "resolve_dashboard_profile_stock_scope",
                    return_value=self.settings,
                )
            )
            stack.enter_context(
                patch.object(
                    build_cli, "SqlServerMonthlyIoRepository", return_value=self.monthly
                )
            )
            stack.enter_context(
                patch.object(
                    monthly_cli,
                    "SqlServerMonthlyIoRepository",
                    return_value=self.monthly,
                )
            )
            stack.enter_context(
                patch.object(
                    service, "_company_snapshot_repository", return_value=self.snapshot
                )
            )
            stack.enter_context(
                patch.object(
                    approval_cli,
                    "SqlServerSnapshotRepository",
                    return_value=self.snapshot,
                )
            )
            stack.enter_context(
                patch(
                    "app.services.snapshot_operation_history.record_event",
                    return_value=None,
                )
            )
            yield root


def invoke(module, args):
    output = io.StringIO()
    with patch.object(sys, "argv", [module.__file__, *args]), redirect_stdout(output):
        code = module.main()
    if code:
        raise AssertionError(output.getvalue())
    return output.getvalue()


class RuntimeTests(unittest.TestCase):
    def test_migration_precheck_rejects_missing_or_different_012_before_capture(self):
        migration = MONTHLY_IO_REVISION_MIGRATIONS[0]
        for row, expected in (
            (None, "MIGRATION_012_REQUIRED"),
            (("0" * 64, 1, 2, 3), "CHECKSUM_MISMATCH"),
            ((migration.checksum, 1, 2, 3), None),
        ):
            connection = MagicMock()
            connection.cursor.return_value.execute.return_value.fetchone.return_value = row
            repo = SqlServerMonthlyIoRevisionRepository(
                lambda: connection, lambda: self.fail("precheck used writer")
            )
            if expected:
                with self.assertRaisesRegex(SnapshotContractError, expected):
                    repo.require_schema()
            else:
                repo.require_schema()
            connection.close.assert_called_once()

    def test_window_exit_is_not_reported_as_a_deleted_transaction(self):
        f = Fixture()
        historical = f.raw.iloc[0].copy()
        historical["outbound_date"] = "20251201"
        f.raw = pd.concat(
            (pd.DataFrame([historical], dtype=object), f.raw), ignore_index=True
        )
        before, _ = f.capture(f.plan, tuple(f.monthly.approved.values()))
        f.raw = f.raw.loc[f.raw.outbound_date != "20251201"].copy()
        next_plan = service.build_frequency_snapshot_plan(
            company_id=4,
            evaluation_month="202701",
            stock_codes=f.plan.stock_codes,
            io_gu_codes=f.plan.io_gu_codes,
        )
        after, metrics = f.capture(
            next_plan, tuple(f.monthly.approved.values()), previous=before
        )
        self.assertEqual(
            metrics["observed_trade_changes"]["window_exit_not_proven_delete"], 1
        )
        self.assertNotIn(
            "missing_from_same_capture_scope", metrics["observed_trade_changes"]
        )
        self.assertEqual(
            json.loads(dict(after.inputs)["capture"])["r110_from"], "20260701"
        )

    def test_sql_snapshot_publication_dependency_is_atomic_and_reader_fails_closed(
        self,
    ):
        f = Fixture()
        with f.patched():
            context, _ = runtime.prepare_context(
                f.plan, apply=True, created_by="fixture"
            )
            built = runtime.execute_snapshot(
                f.plan, actor="fixture", checksum=context.revision_checksum
            )[0]
            native = built["relational_snapshot"]
            proof = runtime.fresh_exact(f.plan, context, native.checksum)
            state = {"published": False, "proof": None, "fail_publish": False}

            class Connection:
                def __init__(self):
                    self.before = copy.deepcopy(state)
                    self.response = None
                    self.closed = False

                def cursor(self):
                    return self

                def execute(self, sql, *args):
                    self.response = None
                    if "snapshot.approve.load" in sql:
                        self.response = (
                            22,
                            "draft",
                            "pending",
                            native.checksum,
                            "relational_frequency_v2",
                            None,
                            None,
                            None,
                        )
                        # Reuse the actual representation constant from the built native fixture.
                        self.response = (
                            *self.response[:4],
                            f.snapshot.last_inspection.representation,
                            *self.response[5:],
                        )
                    elif "SELECT header_json,effective_checksum" in sql:
                        self.response = (
                            runtime.canonical(header(context.revision)),
                            context.state.checksum,
                            "chain",
                        )
                    elif (
                        "SELECT TOP 1 checksum FROM snapshot.monthly_io_revision" in sql
                    ):
                        self.response = (context.revision_checksum,)
                    elif "INSERT INTO snapshot.monthly_io_revision_approval" in sql:
                        state["proof"] = args
                    elif "snapshot.approve.supersede" in sql:
                        pass
                    elif "snapshot.approve.publish" in sql:
                        if state["fail_publish"]:
                            raise RuntimeError("synthetic publication failure")
                        state["published"] = True
                    elif "SELECT TOP 1 manifest_id, generation_no, checksum" in sql:
                        self.response = (
                            22,
                            2,
                            native.checksum,
                            "approved",
                            "now",
                            "fixture",
                            "test",
                            f.snapshot.last_inspection.representation,
                            native.source_watermark,
                        )
                    elif "snapshot.projection.manifest" in sql:
                        self.response = (
                            22,
                            2,
                            native.checksum,
                            native.item_count,
                            f.snapshot.last_inspection.representation,
                            False,
                            native.source_watermark,
                        )
                    elif "SELECT R.effective_checksum" in sql:
                        if state["proof"]:
                            self.response = (context.state.checksum,)
                    else:
                        raise AssertionError(
                            "unexpected SQL in atomic Snapshot fixture"
                        )
                    return self

                def fetchone(self):
                    return self.response

                def commit(self):
                    self.before = copy.deepcopy(state)

                def rollback(self):
                    state.clear()
                    state.update(copy.deepcopy(self.before))

                def close(self):
                    self.closed = True

            repo = SqlServerSnapshotRepository(
                reader_connection_factory=Connection,
                writer_connection_factory=Connection,
            )
            state["fail_publish"] = True
            with patch.object(
                repo, "_load_relational_snapshot", return_value=(native, None)
            ):
                with self.assertRaisesRegex(RuntimeError, "synthetic publication"):
                    repo.approve_checked(
                        native.key,
                        2,
                        expected_checksum=native.checksum,
                        approved_by="fixture",
                        approval_reason="test",
                        saved_io_verified=True,
                        revision_proof=proof,
                    )
                self.assertFalse(state["proof"])
                self.assertFalse(state["published"])
                state["fail_publish"] = False
                repo.approve_checked(
                    native.key,
                    2,
                    expected_checksum=native.checksum,
                    approved_by="fixture",
                    approval_reason="test",
                    saved_io_verified=True,
                    revision_proof=proof,
                )
            self.assertEqual(repo.read(native.key).generation_no, 2)
            self.assertTrue(state["proof"])
            state["proof"] = (
                None  # Simulate dependency corruption, never a real DELETE.
            )
            with self.assertRaisesRegex(SnapshotContractError, "dependency"):
                repo.read(native.key)
            self.assertEqual(
                repo.read_frequency_projection(native.key).status, "corrupt"
            )

    def test_capture_diagnostics_separate_execute_fetch_and_redact_failure(self):
        from sqlalchemy.dialects.mssql.pyodbc import MSDialect_pyodbc

        cursor = MagicMock()
        cursor.description = [("amount",)]
        cursor.fetchmany.side_effect = [[(Decimal("100.000001"),)], []]
        driver = SimpleNamespace(cursor=lambda: cursor, timeout=0)
        connection = SimpleNamespace(
            dialect=MSDialect_pyodbc(paramstyle="qmark"),
            connection=SimpleNamespace(driver_connection=driver),
        )
        messages = []
        session = runtime.CaptureSession(connection, 12, 120, messages.append)
        frame = session.query(
            "sample", "SELECT :amount AS amount", {"amount": Decimal("100.000001")}
        )
        self.assertEqual(frame.iloc[0, 0], Decimal("100.000001"))
        self.assertIn("execute_ms", session.metrics["sample"])
        self.assertIn("fetch_ms", session.metrics["sample"])
        cursor.fetchmany.side_effect = RuntimeError(
            "private server credentials must never be printed"
        )
        with self.assertLogs("ssai.sims.dashboard_snapshot", level="WARNING") as logged:
            with self.assertRaises(SnapshotContractError) as caught:
                session.query(
                    "sample",
                    "SELECT :amount AS amount",
                    {"amount": Decimal("100.000001")},
                )
        self.assertNotIn("private", str(caught.exception))
        self.assertNotIn("private", "".join(logged.output))
        self.assertEqual(session.metrics["sample"]["phase"], "fetch")
        self.assertTrue(any("phase=execute" in row for row in messages))
        self.assertTrue(any("phase=fetch" in row for row in messages))

    def test_cli_lock_status_and_invalid_flags_have_no_source_execution(self):
        f = Fixture(12)
        with (
            f.patched(),
            patch.object(
                runtime,
                "capture_state",
                side_effect=AssertionError("source query on lock status"),
            ),
        ):
            text = invoke(
                snapshot_cli,
                [
                    "--company-id",
                    "12",
                    "--evaluation-month",
                    "202612",
                    "--dashboard-profile",
                    "--saved-io-full",
                    "--lock-status",
                ],
            )
        self.assertFalse(json.loads(text)["generation_lock"]["exists"])

    def test_capture_real_pk_metadata_and_query_boundaries(self):
        f = Fixture()
        current, metrics = f.capture(f.plan, tuple(f.monthly.approved.values()))
        self.assertEqual(
            runtime.IO_PK["rddbc110"], ("Rd11_In_YyMmDd", "Rd11_Ven_Cd", "Rd11_In_Seq")
        )
        self.assertEqual(len(f.calls), 7)
        self.assertEqual(len(current.trades), 3)
        self.assertTrue(any('"00001"' in trade.identity for trade in current.trades))
        self.assertEqual(current.trade_coverage, "snapshot_window")
        self.assertIn("changed_r120_partitions", metrics["python"])
        self.assertEqual(
            json.loads(dict(current.inputs)["capture"])["isolation"], "SNAPSHOT"
        )
        self.assertTrue(
            all(
                "BETWEEN" in sql or ":basis_to" in sql or "Rddbc040" in sql
                for _stage, sql, _binds in f.calls
            )
        )

    def test_universe_addition_with_historical_source_reaches_snapshot_for_six_companies(
        self,
    ):
        for company in (4, 7, 9, 10, 11, 40):
            with self.subTest(company=company):
                f = Fixture(company)
                originals = {
                    month: row.materialization.checksum
                    for month, row in f.monthly.approved.items()
                }
                master = dict(f.master.iloc[0])
                master["product_code"] = "00002"
                f.master = pd.concat(
                    (f.master, pd.DataFrame([master], dtype=object)), ignore_index=True
                )
                lifecycle = dict(f.lifecycle.iloc[0])
                lifecycle.update(
                    product_code="00002",
                    first_normal_inbound_month="202609",
                    purchase_price_basis_month="202609",
                )
                f.lifecycle = pd.concat(
                    (f.lifecycle, pd.DataFrame([lifecycle], dtype=object)),
                    ignore_index=True,
                )
                for name in ("base", "prices"):
                    frame = getattr(f, name)
                    row = dict(frame.iloc[0])
                    row.update(product_code="00002", basis_month="202609")
                    setattr(
                        f,
                        name,
                        pd.concat(
                            (frame, pd.DataFrame([row], dtype=object)),
                            ignore_index=True,
                        ),
                    )
                inbound = dict(f.inbound.iloc[0])
                inbound.update(product_code="00002", purchase_date="20260901")
                f.inbound = pd.concat(
                    (f.inbound, pd.DataFrame([inbound], dtype=object)),
                    ignore_index=True,
                )
                with f.patched():
                    result, trace = runtime.execute_snapshot(f.plan, actor="fixture")
                    native = result["relational_snapshot"]
                    self.assertEqual(
                        {row["product_code"] for row in native.frequency_products},
                        {"00001", "00002"},
                    )
                    context = runtime.load_context(f.plan, trace["revision_checksum"])
                    self.assertEqual(
                        runtime.fresh_exact(f.plan, context, native.checksum)[
                            "source_version_exact"
                        ],
                        "PASS",
                    )
                self.assertEqual(
                    originals,
                    {
                        month: row.materialization.checksum
                        for month, row in f.monthly.approved.items()
                    },
                )

    def test_duplicate_or_missing_pk_and_float_coercion_blocked(self):
        f = Fixture()
        f.raw = pd.concat([f.raw, f.raw], ignore_index=True)
        with self.assertRaisesRegex(SnapshotContractError, "PK"):
            f.capture(f.plan, tuple(f.monthly.approved.values()))
        with self.assertRaisesRegex(SnapshotContractError, "float"):
            runtime.pack(9007199254740992.0)

    def test_snapshot_isolation_unavailable_has_no_fallback(self):
        connection = MagicMock()
        connection.__enter__.return_value = connection
        connection.execution_options.return_value = connection
        connection.execute.return_value.scalar_one.return_value = 0
        engine = SimpleNamespace(connect=lambda: connection)
        with (
            patch.object(runtime, "get_current_company_id", return_value=1),
            patch.object(runtime, "set_current_company_id") as select_company,
            patch.object(runtime, "get_engine", return_value=engine),
        ):
            with self.assertRaisesRegex(
                SnapshotContractError, "SOURCE_VERSION_UNAVAILABLE"
            ):
                with runtime.erp_snapshot_session(4, 120):
                    self.fail("disabled isolation yielded a capture")
        connection.execution_options.assert_called_once_with(isolation_level="SNAPSHOT")
        self.assertEqual(select_company.call_args_list[-1].args, (1,))
        self.assertNotIn("ALTER", str(connection.execute.call_args))

    def test_capture_deletion_reclassification_and_price_changes(self):
        for company in (4, 7, 9, 10, 11, 40, 6, 13):
            with self.subTest(company=company):
                f = Fixture(company)
                before, _ = f.capture(f.plan, tuple(f.monthly.approved.values()))
                f.master.loc[0, "product_group_key"] = "0013:B"
                f.inbound.loc[0, "final_supply_amount"] = Decimal(90)
                f.raw = f.raw.iloc[:0].copy()
                after, _ = f.capture(
                    f.plan, tuple(f.monthly.approved.values()), previous=before
                )
                self.assertNotEqual(after.checksum, before.checksum)
                self.assertFalse(any(t.source == "R120" for t in after.trades))
                self.assertFalse(
                    any(
                        fact.source_kind == "R120" and fact.normal_event_count
                        for fact in after.facts
                    )
                )
                self.assertNotEqual(before.products, after.products)

    def test_central_profile_change_and_wrong_company_are_blocked(self):
        f = Fixture()
        current, _ = f.capture(f.plan, tuple(f.monthly.approved.values()))
        from app.services.monthly_io_revision import bootstrap_legacy, make_revision

        old = bootstrap_legacy(
            current.scope,
            tuple(f.monthly.approved.values()),
            current_products=current.products,
        )
        context = runtime.CapturedContext(
            make_revision(old, current), current, lambda: current
        )
        with self.assertRaisesRegex(SnapshotContractError, "company"):
            context.query(7, "SELECT", {}, 120)
        original = runtime.snapshots.build_frequency_snapshot_plan
        with patch.object(
            runtime.snapshots,
            "build_frequency_snapshot_plan",
            side_effect=lambda **kwargs: replace(
                original(**kwargs), stock_codes=("00002",)
            ),
        ):
            with self.assertRaisesRegex(SnapshotContractError, "Profile"):
                f.capture(f.plan, tuple(f.monthly.approved.values()))

    def test_unchanged_company1_noop_preserves_approved_facts(self):
        f = Fixture(1)
        before = {
            month: row.materialization.checksum
            for month, row in f.monthly.approved.items()
        }
        with f.patched():
            a, trace = runtime.prepare_context(f.plan, apply=True, created_by="fixture")
            b, again = runtime.prepare_context(f.plan, apply=True, created_by="fixture")
        self.assertEqual(a.revision_checksum, b.revision_checksum)
        self.assertEqual(len(f.revisions.rows), 1)
        self.assertEqual(again["changed_records"], 0)
        dated = tuple(row for row in a.state.facts if row.first_qualifying_date is not None)
        self.assertTrue(dated)
        self.assertTrue(all(row.row_kind == "BASE" for row in dated))
        # Only the new evidence can differ on the first capture. The replay
        # still has no changes, and the authoritative approved pins stay intact.
        effective_without_dates = {row.key(): replace(row, first_qualifying_date=None,
                                                       last_qualifying_date=None)
                                   for row in a.state.facts}
        self.assertEqual(effective_without_dates,
                         {row.key(): row for month in f.monthly.approved.values()
                          for row in month.materialization.facts})
        self.assertEqual(
            before,
            {
                month: row.materialization.checksum
                for month, row in f.monthly.approved.items()
            },
        )
        self.assertTrue(trace["saved"])

    def test_source2_projection_reused_but_independent_exact_recomputes(self):
        f = Fixture()
        with f.patched():
            context, _ = runtime.prepare_context(
                f.plan, apply=True, created_by="fixture"
            )
            expected = runtime.execute_snapshot(
                f.plan, actor="fixture", checksum=context.revision_checksum
            )[0]["relational_snapshot"]
            exact = runtime.fresh_exact(f.plan, context, expected.checksum)
            self.assertEqual(exact["source_version_exact"], "PASS")
            with self.assertRaisesRegex(SnapshotContractError, "CALCULATION_MISMATCH"):
                runtime.fresh_exact(f.plan, context, "f" * 64)
            with self.assertRaises(TypeError):
                context.captured["cutoff"] = "20261201"
            f.lifecycle.loc[0, "current_stock_present"] = 0
            with self.assertRaisesRegex(SnapshotContractError, "SOURCE_CHANGED"):
                runtime.fresh_exact(f.plan, context, expected.checksum)

    def test_corrected_prices_reach_generated_snapshot_and_exact_without_fact_rewrite(
        self,
    ):
        for company in (6, 13):
            with self.subTest(company=company):
                f = Fixture(company)
                old = {
                    month: row.materialization.checksum
                    for month, row in f.monthly.approved.items()
                }
                f.base["source_original_supply_amount"] = Decimal(200)
                f.base["source_final_supply_amount"] = Decimal(200)
                f.prices["supply_amount"] = Decimal(200)
                f.prices["unit_price"] = Decimal("200.000000")
                f.inbound["original_supply_amount"] = Decimal(200)
                f.inbound["final_supply_amount"] = Decimal(200)
                f.lifecycle["avg_purchase_unit_cost"] = Decimal("200.0000000000")
                with f.patched():
                    built, trace = runtime.execute_snapshot(f.plan, actor="fixture")
                    native = built["relational_snapshot"]
                    self.assertEqual(
                        native.frequency_products[0]["avg_purchase_unit_cost"],
                        Decimal(200),
                    )
                    context = runtime.load_context(f.plan, trace["revision_checksum"])
                    self.assertEqual(
                        runtime.fresh_exact(f.plan, context, native.checksum)[
                            "source_version_exact"
                        ],
                        "PASS",
                    )
                self.assertEqual(
                    old,
                    {
                        month: row.materialization.checksum
                        for month, row in f.monthly.approved.items()
                    },
                )

    def test_future_source_month_rejected_before_any_repository_or_capture(self):
        f = Fixture()
        future = service.build_frequency_snapshot_plan(
            company_id=4,
            evaluation_month="202701",
            stock_codes=f.plan.stock_codes,
            io_gu_codes=f.plan.io_gu_codes,
        )
        with (
            f.patched(),
            patch.object(service, "kst_today", return_value=runtime.date(2026, 12, 6)),
            patch.object(
                runtime,
                "repositories",
                side_effect=AssertionError("repository on unclosed month"),
            ),
        ):
            with self.assertRaisesRegex(SnapshotContractError, "closed"):
                runtime.prepare_context(future, apply=True, created_by="fixture")

    def test_replay_rejects_unrecognized_query(self):
        f = Fixture()
        with f.patched():
            context, _ = runtime.prepare_context(
                f.plan, apply=True, created_by="fixture"
            )
            with self.assertRaisesRegex(SnapshotContractError, "contract"):
                context.query(4, "SELECT aDifferentSource", {}, 120)

    def test_full_official_cli_flow_without_db(self):
        f = Fixture(4, complete=False)
        old_checksums = {
            month: row.materialization.checksum
            for month, row in f.monthly.approved.items()
        }
        with f.patched():
            invoke(
                build_cli,
                [
                    "--company-id",
                    "4",
                    "--evaluation-month",
                    "202612",
                    "--incremental",
                    "--with-source-revision",
                    "--apply",
                ],
            )
            self.assertEqual(f.monthly.saved_months, ["202611"])
            pin = f.revisions.latest_checksum()
            draft = f.monthly.pending
            original = monthly_cli.inspect_or_approve_month

            def month_handler(**kwargs):
                return original(
                    **kwargs,
                    target_hasher=lambda _company: "fixture-target",
                    scope_loader=lambda **_args: f.settings,
                )

            args = [
                "--company-id",
                "4",
                "--evaluation-month",
                "202612",
                "--basis-month",
                "202611",
                "--manifest-id",
                "99",
                "--generation",
                "1",
                "--expected-checksum",
                draft.materialization.checksum,
                "--approved-by",
                "fixture",
                "--approval-reason",
                "synthetic test",
                "--revision-checksum",
                pin,
            ]
            with patch.object(
                monthly_cli, "inspect_or_approve_month", side_effect=month_handler
            ):
                invoke(monthly_cli, args)
                self.assertEqual(draft.status, "draft")
                invoke(monthly_cli, [*args, "--approve"])
            invoke(
                snapshot_cli,
                [
                    "--company-id",
                    "4",
                    "--evaluation-month",
                    "202612",
                    "--dashboard-profile",
                    "--saved-io-full",
                    "--with-source-revision",
                    "--apply",
                ],
            )
            snapshot = f.snapshot.relational_snapshot
            self.assertEqual(f.snapshot.read(snapshot.key).generation_no, 1)
            self.assertEqual(
                snapshot.source_watermark.split(":")[1], f.revisions.latest_checksum()
            )
            grades = {grade: 0 for grade in ("F", "A", "B", "C", "D", "E", "X")}
            for row in snapshot.frequency_products:
                grades[row["frequency_grade"]] += 1
            expected = [
                "--company-id",
                "4",
                "--evaluation-month",
                "202612",
                "--stock-code",
                "00001",
                "--generation",
                "2",
                "--expected-checksum",
                snapshot.checksum,
                "--expected-product-count",
                str(snapshot.item_count),
                "--expected-normal-event-count",
                str(sum(row["occurrence_count"] for row in snapshot.monthly_activity)),
                "--expected-source-row-count",
                str(snapshot.source_diagnostics["source_row_count"]),
                "--expected-grade-counts",
                ",".join(f"{key}={value}" for key, value in grades.items()),
                "--contract-version",
                "2.1",
                "--expected-profile-fingerprint",
                snapshot.key.profile_fingerprint,
                "--saved-io-full",
            ]
            invoke(approval_cli, expected)
            self.assertIsNone(f.snapshot.proof)
            invoke(
                approval_cli,
                [
                    *expected,
                    "--approve",
                    "--approved-by",
                    "fixture",
                    "--approval-reason",
                    "synthetic test",
                ],
            )
            self.assertEqual(f.snapshot.read(snapshot.key).generation_no, 2)
            self.assertEqual(f.snapshot.proof["source_version_exact"], "PASS")
        self.assertEqual(
            old_checksums,
            {
                month: row.materialization.checksum
                for month, row in f.monthly.approved.items()
                if month != "202611"
            },
        )

    def test_reader_dependency_rejects_missing_or_wrong_generation(self):
        f = Fixture()
        with f.patched():
            context, _ = runtime.prepare_context(
                f.plan, apply=True, created_by="fixture"
            )
        key = service.selected_io_snapshot_key(f.plan, f.io)

        class Cursor:
            rows = []

            def execute(self, *args):
                return self

            def fetchone(self):
                return self.rows[0] if self.rows else None

        cursor = Cursor()
        with self.assertRaisesRegex(SnapshotContractError, "dependency"):
            verify_snapshot_dependency(cursor, key, 22, 2, "a" * 64, context.watermark)
        cursor.rows = [(context.state.checksum,)]
        verify_snapshot_dependency(cursor, key, 22, 2, "a" * 64, context.watermark)
        with self.assertRaisesRegex(SnapshotContractError, "Exact"):
            record_snapshot_approval(
                cursor, key, 22, 2, "a" * 64, context.watermark, None, "fixture", "test"
            )

    def test_lock_owned_progress_and_legacy_lock_never_removed(self):
        f = Fixture(12)
        key = service.selected_io_snapshot_key(f.plan, f.io)
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)
            with service.frequency_snapshot_generation_guard(
                f.plan, key=key, lock_root=path
            ):
                service.update_generation_progress("stage=source2_python rows=50000")
                state = service.inspect_frequency_generation_lock(
                    f.plan, key=key, lock_root=path
                )
                self.assertTrue(state["exists"])
                self.assertIn("source2_python", state["owner"]["stage"])
                with service.frequency_snapshot_generation_guard(
                    f.plan, key=key, lock_root=path, allow_owned_reentry=True
                ):
                    self.assertEqual(len(list(path.iterdir())), 1)
            self.assertFalse(list(path.iterdir()))
            lock = service._generation_lock_path(f.plan, key, path)
            lock.write_text("ssai snapshot generation lock\n", encoding="utf-8")
            before = lock.read_bytes()
            inspected = service.inspect_frequency_generation_lock(
                f.plan, key=key, lock_root=path
            )
            self.assertIsNone(inspected["owner_process_matches"])
            with self.assertRaises(service.SnapshotGenerationInProgressError):
                with service.frequency_snapshot_generation_guard(
                    f.plan, key=key, lock_root=path
                ):
                    self.fail("legacy lock was bypassed")
            self.assertEqual(lock.read_bytes(), before)

    def test_migration012_selected_officially_idempotent_and_rollback(self):
        self.assertEqual(len(snapshot_migrations()), 11)
        self.assertEqual(len(snapshot_migrations(include_monthly_revisions=True)), 12)
        migration = MONTHLY_IO_REVISION_MIGRATIONS[0]

        class Connection:
            def __init__(self):
                self.ledger = {}
                self.tables = []
                self.fail = False
                self.applied = 0
                self.rollbacks = 0

            def cursor(self):
                return self

            def execute(self, sql, *args):
                self.response = None
                if "SESSIONPROPERTY" in sql:
                    self.response = (1, 1, 1, 1, 1, 1, 0)
                elif "SELECT migration_checksum" in sql:
                    checksum = self.ledger.get(args[0])
                    self.response = (checksum,) if checksum else None
                elif "CREATE TABLE snapshot.monthly_io_revision (" in sql:
                    self.applied += 1
                    self.tables = ["draft-tables"]
                    if self.fail:
                        raise RuntimeError("synthetic grant/DDL failure")
                elif "INSERT INTO snapshot.schema_migrations" in sql:
                    self.ledger[args[0]] = args[1]
                return self

            def fetchone(self):
                return self.response

            def commit(self):
                pass

            def rollback(self):
                self.rollbacks += 1
                self.tables = []

            def close(self):
                pass

        connection = Connection()
        first = apply_snapshot_migrations(
            connection, applied_by="fixture", migrations=(migration,)
        )
        second = apply_snapshot_migrations(
            connection, applied_by="fixture", migrations=(migration,)
        )
        self.assertEqual(first["applied"], [migration.migration_id])
        self.assertEqual(second["skipped"], [migration.migration_id])
        self.assertEqual(connection.applied, 1)
        failing = Connection()
        failing.fail = True
        with self.assertRaises(SnapshotMigrationError):
            apply_snapshot_migrations(
                failing, applied_by="fixture", migrations=(migration,)
            )
        self.assertEqual(failing.rollbacks, 1)
        self.assertFalse(failing.ledger)
        self.assertFalse(failing.tables)
        self.assertIn(
            "DENY UPDATE, DELETE ON snapshot.monthly_io_revision_approval",
            migration.sql,
        )


if __name__ == "__main__":
    with patch(
        "pyodbc.connect",
        side_effect=AssertionError("physical DB connection forbidden in DB-free tests"),
    ) as network:
        result = unittest.TextTestRunner(verbosity=2).run(
            unittest.defaultTestLoader.loadTestsFromTestCase(RuntimeTests)
        )
    passed = result.wasSuccessful() and network.call_count == 0
    print(
        json.dumps(
            {
                "physical_db_attempts": network.call_count,
                "tests": result.testsRun,
                "successful": passed,
            }
        )
    )
    sys.exit(0 if passed else 1)
