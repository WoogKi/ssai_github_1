"""DB-free contracts for independent memberships and replacement close evidence."""

from __future__ import annotations

import copy
import socket
import sys
import tempfile
import unittest
from dataclasses import asdict, replace
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.services import monthly_close_engine as e  # noqa:E402
from app.services.monthly_close_source import CONTRACT, consistent_sql  # noqa:E402
from app.services import monthly_close_source as source  # noqa:E402
from app.services.monthly_io_components import MonthlyIoFact  # noqa:E402
from app.services.monthly_io_revision import canonical  # noqa:E402
from app.services.monthly_io_revision_runtime import (  # noqa:E402
    frame_pack,
    frame_unpack,
    pack,
    query_signature,
)
from app.services.monthly_close_migration import MONTHLY_CLOSE_MIGRATIONS  # noqa:E402
from app.services.monthly_io_revision_migration import MONTHLY_IO_REVISION_MIGRATIONS  # noqa:E402
from app.services.sql_server_monthly_close_repository import (  # noqa:E402
    SqlServerMonthlyCloseRepository,
    close_pin,
)
from app.services.ssai_analytics_snapshot_migration import snapshot_migrations  # noqa:E402
from tools.check_monthly_io_revision_runtime import Fixture  # noqa:E402
from tools.check_saved_io_contract_profit_20261018 import _authority  # noqa:E402


def state(month="202611", codes=("00001",), quantity=2, epoch="e" * 64):
    facts = tuple(
        MonthlyIoFact(
            month,
            "R120",
            "BASE",
            c,
            "00001",
            "580",
            Decimal(-1),
            "",
            source_paid_quantity=Decimal(quantity),
            source_row_count=1,
            normal_event_count=1,
            normal_event_quantity=Decimal(quantity),
        )
        for c in codes
    )
    return e.MonthState(
        3,
        epoch,
        month,
        "a" * 64,
        "b" * 64,
        ("00001",),
        tuple((c, canonical({"class": "A"})) for c in codes),
        facts,
    )


class ReplacementTests(unittest.TestCase):
    def test_new_independent_month(self):
        self.assertEqual(e.reconcile_month(None, state())["status"], "new")

    def test_legacy_membership_not_fabricated(self):
        result = e.reconcile_month(None, state(), legacy=True)
        self.assertEqual(result["status"], "source_transition")
        self.assertIsNone(result["new_products"])

    def test_identical_reuses(self):
        self.assertEqual(e.reconcile_month(state(), state())["reused_products"], 1)

    def test_quantity_is_replaced_not_added(self):
        before = state()
        after = state(quantity=3)
        self.assertEqual(e.reconcile_month(before, after)["changed_products"], 1)
        self.assertEqual(after.facts[0].source_paid_quantity, 3)
        self.assertEqual(before.facts[0].source_paid_quantity, 2)

    def test_insert(self):
        self.assertEqual(
            e.reconcile_month(state(), state(codes=("00001", "00002")))["new_products"],
            1,
        )

    def test_delete(self):
        before = state(codes=("00001", "00002"))
        result = e.reconcile_month(before, state())
        self.assertEqual(result["removed_products"], 1)
        self.assertIn(("R120", "202611", "00002"), result["replacement_partitions"])

    def test_classification_with_no_fact_changes(self):
        after = replace(state(), products=(("00001", canonical({"class": "B"})),))
        self.assertEqual(e.reconcile_month(state(), after)["changed_products"], 1)

    def test_same_count_different_codes(self):
        self.assertEqual(
            e.reconcile_month(state(), state(codes=("00002",)))["removed_products"], 1
        )

    def test_zero_activity_is_preserved(self):
        zero = replace(state(), facts=())
        self.assertEqual(e.reconcile_month(zero, zero)["reused_products"], 1)

    def test_unconfirmed_coverage_rejected(self):
        with self.assertRaises(e.SnapshotContractError):
            replace(state(), coverage="partial").validate()

    def test_source_restore_separate(self):
        self.assertEqual(
            e.reconcile_month(state(), state(epoch="f" * 64))["status"],
            "source_transition",
        )

    def test_company_scope_rejected(self):
        with self.assertRaises(e.SnapshotContractError):
            e.reconcile_month(state(), replace(state(), company_id=4))

    def test_month_movement_both_partitions(self):
        self.assertEqual(
            e.reconcile_month(state(), replace(state(), facts=()))["changed_products"],
            1,
        )
        self.assertEqual(
            e.reconcile_month(None, state(month="202610"))["status"], "new"
        )

    def test_roundtrip(self):
        self.assertEqual(
            e.MonthState.restore(state().payload()).checksum, state().checksum
        )

    def test_duplicate_products_rejected(self):
        with self.assertRaises(e.SnapshotContractError):
            replace(state(), products=state().products * 2).validate()

    def test_hints_removed_only_here(self):
        self.assertEqual(
            consistent_sql("SELECT * FROM T WITH (NOLOCK) WHERE x=:x"),
            "SELECT * FROM T  WHERE x=:x",
        )
        for hint in ("READPAST", "READUNCOMMITTED", "WITH(NOLOCK,INDEX(X))"):
            with self.assertRaises(e.SnapshotContractError):
                consistent_sql("SELECT * FROM T " + hint)

    def test_migration_opt_in_preserves_012(self):
        old = MONTHLY_IO_REVISION_MIGRATIONS[0]
        self.assertNotIn(
            MONTHLY_CLOSE_MIGRATIONS[0],
            snapshot_migrations(include_monthly_revisions=True),
        )
        self.assertEqual(snapshot_migrations(include_common_close=True)[-2], old)
        self.assertIn("DENY UPDATE,DELETE", MONTHLY_CLOSE_MIGRATIONS[0].sql)

    def test_missing_schema_never_writes(self):
        read = MagicMock()
        read.return_value.__enter__.return_value.cursor.return_value.execute.return_value.fetchone.return_value = None
        write = MagicMock()
        repo = SqlServerMonthlyCloseRepository(3, read, write)
        with self.assertRaises(e.SnapshotContractError):
            repo.require_schema()
        write.assert_not_called()

    def test_bad_watermark(self):
        self.assertIsNone(close_pin("legacy"))
        with self.assertRaises(e.SnapshotContractError):
            close_pin("monthly-close-v1:bad")


def captured_fixture():
    f = Fixture(company=3)
    tails = []
    for raw in f.inbound.to_dict("records"):
        tails.append(
            dict(
                row_kind="PRICE_TAIL",
                basis_month=raw["purchase_date"][:6],
                product_code="00001",
                raw_product_code="00001",
                unit_price=Decimal(-1),
                trade_count=1,
                paid_quantity=Decimal(1),
                supply_amount=Decimal(100),
                purchase_date=raw["purchase_date"],
                purchase_seq="00001",
                vendor_code="00100",
                tie_count=1,
                tie_conflict=False,
            )
        )
    prices = pd.concat((f.prices, pd.DataFrame(tails, dtype=object)), ignore_index=True)
    frames = {
        "master": f.master,
        "source1": f.lifecycle,
        "r110_base": f.base,
        "r110_prices": prices,
        "r110_seed": f.history,
        "r110_raw": f.inbound,
        "source2": f.raw,
    }
    body = {
        "contract": CONTRACT,
        "company_id": 3,
        "source_epoch": "e" * 64,
        "mode": "serializable",
        "isolation_verified": True,
        "cutoff": "20261207",
        "plan": pack(asdict(f.plan)),
        "first_month": "202606",
        "seed_month": "202605",
        "classification": pack(asdict(_authority())),
        "signatures": {
            "source1": query_signature(
                *__import__(
                    "app.services.monthly_io_revision_runtime",
                    fromlist=["lifecycle_query"],
                ).lifecycle_query(f.plan, f.io, "20261207")
            )
        },
        "frames": {k: frame_pack(v) for k, v in frames.items()},
    }
    return f, body


class IntegrationTests(unittest.TestCase):
    def test_real_reducers_snapshot_and_repeat(self):
        f, body = captured_fixture()
        with (
            tempfile.TemporaryDirectory() as root,
            patch.object(e.snapshots.tempfile, "gettempdir", return_value=root),
        ):
            context, checks = e.reduce_inputs(body, f.plan)
            first, _ = e.calculate(context, f.plan, actor="test")
            second, _ = e.calculate(context, f.plan, actor="test", independent=True)
            self.assertEqual(first.checksum, second.checksum)
            self.assertEqual(checks["r110_exact"], "PASS")
            restored = e.CloseContext.restore(context.payload(), context.checksum)
            self.assertEqual(
                restored.monthly_item("202611").checksum,
                context.monthly_item("202611").checksum,
            )
            previous = {m.month: m for m in context._months}
            result, _, _ = e.run_close(
                f.plan,
                as_of="20261207",
                actor="test",
                phase="second",
                mode="serializable",
                previous=previous,
                capture=lambda *a, **k: (body, {}),
            )
            self.assertTrue(all(m["status"] == "reused" for m in result["monthly"]))

    def test_corrupt_raw_fails_independent_exact(self):
        f, body = captured_fixture()
        body = copy.deepcopy(body)
        body["frames"]["r110_base"]["rows"][0][6] = {"$decimal": "999"}
        with self.assertRaises(e.SnapshotContractError):
            e.reduce_inputs(body, f.plan)

    def test_membership_tamper_and_missing_month(self):
        f, body = captured_fixture()
        context, _ = e.reduce_inputs(body, f.plan)
        context.state.products = ()
        with self.assertRaises(e.SnapshotContractError):
            context.verify_source()
        short = e.CloseContext(context.payload()["body"], context._months[:-1])
        with self.assertRaises(e.SnapshotContractError):
            short.verify_source()

    def test_restore_wrong_hash(self):
        f, body = captured_fixture()
        context, _ = e.reduce_inputs(body, f.plan)
        with self.assertRaises(e.SnapshotContractError):
            e.CloseContext.restore(context.payload(), "0" * 64)

    def test_monthly_stock_scope_cannot_be_mixed(self):
        f, body = captured_fixture()
        context, _ = e.reduce_inputs(body, f.plan)
        for key, value in [
            ("scope_fingerprint", "f" * 64),
            ("stock_codes", ("99999",)),
        ]:
            months = (replace(context._months[0], **{key: value}), *context._months[1:])
            with self.assertRaises(e.SnapshotContractError):
                e.CloseContext(context.payload()["body"], months).verify_source()

    def test_other_company_query_rejected(self):
        f, body = captured_fixture()
        context, _ = e.reduce_inputs(body, f.plan)
        with self.assertRaises(e.SnapshotContractError):
            context.query(4, "SELECT 1", {}, 120)

    def test_incomplete_mode_rejected(self):
        f, body = captured_fixture()
        context, _ = e.reduce_inputs(body, f.plan)
        payload = context.payload()
        payload["body"]["isolation_verified"] = False
        bad = e.CloseContext(payload["body"], context._months)
        with self.assertRaises(e.SnapshotContractError):
            bad.verify_source()


class CaptureSafetyTests(unittest.TestCase):
    def test_compact_decimal_lossless_and_codes(self):
        frame = pd.DataFrame(
            {
                "code": ["00001", "00002", "00003"],
                "amount": [Decimal("1.0000000001"), None, Decimal("-2.50")],
            },
            dtype=object,
        )
        restored = frame_unpack(frame_pack(frame, compact=True))
        self.assertEqual(restored.iloc[0]["code"], "00001")
        self.assertEqual(str(restored.iloc[0]["amount"]), "1.0000000001")
        self.assertIsNone(restored.iloc[1]["amount"])
        self.assertEqual(str(restored.iloc[2]["amount"]), "-2.50")

    def test_compact_rejects_float_and_nonfinite(self):
        for values in ([Decimal("1"), 1.2], [Decimal("Infinity")]):
            with self.assertRaises(e.SnapshotContractError):
                frame_pack(pd.DataFrame({"a": values}, dtype=object), compact=True)

    def session_case(self, *, fail=False, isolation=4, mode="serializable"):
        conn = MagicMock()
        conn.execution_options.return_value = conn
        conn.execute.side_effect = [
            SimpleScalar(-1),
            SimpleScalar(isolation),
            SimpleScalar(1),
        ]
        conn.in_transaction.return_value = False
        engine = MagicMock()
        engine.connect.return_value.__enter__.return_value = conn
        with (
            patch.object(source, "get_engine", return_value=engine),
            patch.object(source, "get_current_company_id", return_value=40),
            patch.object(source, "set_current_company_id") as company,
        ):
            try:
                with source.consistent_session(3, mode=mode) as session:
                    self.assertEqual(session.company_id, 3)
                    self.assertIsNotNone(session.prepare_bindings)
                    if fail:
                        raise RuntimeError("test failure")
            finally:
                self.assertEqual(company.call_args.args, (40,))
                conn.commit.assert_not_called()
                self.assertEqual(
                    conn.exec_driver_sql.call_args.args, ("SET LOCK_TIMEOUT -1",)
                )
        return conn

    def test_readonly_success_restores_session(self):
        conn = self.session_case()
        self.assertGreaterEqual(conn.rollback.call_count, 3)

    def test_failure_restores_session(self):
        with self.assertRaises(RuntimeError):
            self.session_case(fail=True)

    def test_wrong_isolation_rejected(self):
        with self.assertRaises(e.SnapshotContractError):
            self.session_case(isolation=2)


class OfficialConnectionTests(unittest.TestCase):
    def test_archived_load_checks_all_sql_utf16_bytes(self):
        from app.services.sql_server_monthly_close_repository import (
            archived_close_inputs,
            _ArchivedInput,
        )

        f, body = captured_fixture()
        context, _ = e.reduce_inputs(body, f.plan)
        proof = _ArchivedInput(context).sql_proof
        conn = MagicMock()
        read = MagicMock()
        read.return_value.__enter__.return_value = conn
        repository = SqlServerMonthlyCloseRepository(3, read, MagicMock())
        for row, valid in [
            (proof, True),
            ((proof[0], "0" * 64), False),
            ((proof[0] + 2, proof[1]), False),
            (None, False),
        ]:
            conn.cursor.return_value.execute.return_value.fetchone.return_value = row
            with (
                patch.object(repository, "require_schema"),
                archived_close_inputs((context,)),
            ):
                if valid:
                    self.assertEqual(
                        repository.load(context.checksum).checksum, context.checksum
                    )
                else:
                    with self.assertRaises(e.SnapshotContractError):
                        repository.load(context.checksum)
        self.assertIn("HASHBYTES", conn.cursor.return_value.execute.call_args.args[0])

    def test_archived_reader_keeps_fact_dependency_and_scope_checks(self):
        from app.services.sql_server_monthly_close_repository import (
            archived_close_inputs,
            _ArchivedInput,
            verify_dependency,
        )

        f, body = captured_fixture()
        context, _ = e.reduce_inputs(body, f.plan)
        cursor = MagicMock()
        cursor.execute.return_value.fetchone.return_value = _ArchivedInput(
            context
        ).sql_proof
        key = e.snapshots.selected_io_snapshot_key(f.plan, f.io)
        with archived_close_inputs((context,)):
            verify_dependency(cursor, key, 123, 1, "f" * 64, context.watermark)
            self.assertIn(
                "F.checksum=A.fact_checksum", cursor.execute.call_args.args[0]
            )
            with self.assertRaises(e.SnapshotContractError):
                verify_dependency(
                    cursor,
                    replace(key, profile_fingerprint="b" * 64),
                    123,
                    1,
                    "f" * 64,
                    context.watermark,
                )

    def test_archived_context_does_not_leak_after_scope(self):
        from app.services.sql_server_monthly_close_repository import (
            archived_close_inputs,
            _archive,
        )

        f, body = captured_fixture()
        context, _ = e.reduce_inputs(body, f.plan)
        with archived_close_inputs((context,)):
            self.assertIsNotNone(_archive(3, context.checksum))
            self.assertIsNone(_archive(4, context.checksum))
        self.assertIsNone(_archive(3, context.checksum))

    def test_official_cli_forwards_explicit_scope_without_apply(self):
        from tools import build_monthly_io_company as builder

        f, _ = captured_fixture()
        with (
            patch.object(
                sys,
                "argv",
                [
                    "build_monthly_io_company.py",
                    "--company-id",
                    "3",
                    "--evaluation-month",
                    "202612",
                    "--common-close",
                    "--close-phase",
                    "second",
                    "--as-of",
                    "20261207",
                    "--source-consistency",
                    "serializable",
                ],
            ),
            patch(
                "app.services.monthly_io_revision_runtime.company_plan",
                return_value=f.plan,
            ),
            patch(
                "app.services.sql_server_monthly_close_repository.company_repository"
            ),
            patch.object(
                e,
                "run_close",
                return_value=({"status": "verified_read_only"}, None, None),
            ) as run,
            patch("builtins.print"),
        ):
            self.assertEqual(builder.main(), 0)
        self.assertFalse(run.call_args.kwargs["apply"])
        self.assertEqual(run.call_args.kwargs["phase"], "second")
        self.assertEqual(run.call_args.kwargs["mode"], "serializable")

    def test_official_cli_rejects_legacy_capture_mix(self):
        from tools import build_monthly_io_company as builder

        with (
            patch.object(
                sys,
                "argv",
                [
                    "build_monthly_io_company.py",
                    "--company-id",
                    "3",
                    "--evaluation-month",
                    "202612",
                    "--common-close",
                    "--change-tracking",
                ],
            ),
            patch("app.services.monthly_io_revision_runtime.company_plan") as plan,
        ):
            with self.assertRaises(SystemExit):
                builder.main()
        plan.assert_not_called()

    def test_monthly_exact_uses_pinned_input_without_approval(self):
        from tools import approve_monthly_io_company as approve

        f, body = captured_fixture()
        context, _ = e.reduce_inputs(body, f.plan)
        item = context.monthly_item("202611")
        close = MagicMock()
        close.load.return_value = context
        repository = MagicMock()
        repository.read_generation.return_value = SimpleNamespace(
            manifest_id=123,
            materialization=item,
            status="draft",
            approval_status="pending",
        )
        with (
            patch(
                "app.services.monthly_io_revision_runtime.company_plan",
                return_value=f.plan,
            ),
            patch.object(approve, "_approve_verified_item") as publish,
        ):
            result = approve.inspect_common_month(
                company_id=3,
                evaluation_month="202612",
                basis_month="202611",
                manifest_id=123,
                generation_no=1,
                expected_checksum=item.checksum,
                input_checksum=context.checksum,
                approved_by="test",
                approval_reason="Exact only",
                close_repository=close,
                repository=repository,
            )
        self.assertEqual(result["status"], "inspected_draft")
        close.load.assert_called_once_with(context.checksum)
        publish.assert_not_called()

    def test_reader_scope_and_input_hash_enforced(self):
        from app.services.sql_server_monthly_close_repository import (
            verify_dependency,
            _ArchivedInput,
        )

        f, body = captured_fixture()
        context, _ = e.reduce_inputs(body, f.plan)
        cursor = MagicMock()
        key = e.snapshots.selected_io_snapshot_key(f.plan, f.io)
        size, sha = _ArchivedInput(context).sql_proof
        cursor.execute.return_value.fetchone.return_value = (
            key.profile_fingerprint,
            context.captured["source_epoch"],
            size,
            sha,
            sha,
            str(size),
            context.captured["source_epoch"],
        )
        verify_dependency(cursor, key, 123, 1, "f" * 64, context.watermark)
        with self.assertRaises(e.SnapshotContractError):
            verify_dependency(
                cursor,
                replace(key, profile_fingerprint="b" * 64),
                123,
                1,
                "f" * 64,
                context.watermark,
            )

    def test_normal_reader_rejects_missing_or_changed_full_byte_witness(self):
        from app.services.sql_server_monthly_close_repository import (
            verify_dependency,
            _ArchivedInput,
        )

        f, body = captured_fixture()
        context, _ = e.reduce_inputs(body, f.plan)
        key = e.snapshots.selected_io_snapshot_key(f.plan, f.io)
        size, sha = _ArchivedInput(context).sql_proof
        good = (
            key.profile_fingerprint,
            context.captured["source_epoch"],
            size,
            sha,
            sha,
            str(size),
            context.captured["source_epoch"],
        )
        for row in (
            None,
            (*good[:4], None, *good[5:]),
            (*good[:5], str(size + 1), good[6]),
            (*good[:3], "0" * 64, *good[4:]),
        ):
            cursor = MagicMock()
            cursor.execute.return_value.fetchone.return_value = row
            with self.assertRaises(e.SnapshotContractError):
                verify_dependency(cursor, key, 123, 1, "f" * 64, context.watermark)
            self.assertEqual(cursor.execute.call_count, 1)

    def test_byte_witness_uses_existing_transactional_audit(self):
        from app.services.sql_server_monthly_close_repository import (
            record_input_byte_proof,
            _ArchivedInput,
        )
        from app.services import snapshot_operation_history as history

        f, body = captured_fixture()
        context, _ = e.reduce_inputs(body, f.plan)
        cursor = MagicMock()
        cursor.execute.return_value.fetchone.return_value = _ArchivedInput(
            context
        ).sql_proof
        with (
            patch.object(history, "analytics_target_hash", return_value="a" * 64),
            patch.object(history, "insert_event_on_cursor") as insert,
        ):
            proof = record_input_byte_proof(
                cursor,
                context,
                actor="test",
                manifest=123,
                generation=1,
                snapshot_checksum="f" * 64,
            )
        event = insert.call_args.args[1]
        self.assertEqual(event.details["close_payload_sha256"], proof["sha256"])
        self.assertEqual(event.details["close_payload_bytes"], proof["bytes"])
        self.assertEqual(event.stage, "close_input_bytes_verified")
        history._validated_values(event, "a" * 64)

    def test_save_rejects_wrong_watermark_before_writer(self):
        f, body = captured_fixture()
        context, _ = e.reduce_inputs(body, f.plan)
        native, _ = e.calculate(context, f.plan, actor="test")
        write = MagicMock()
        repo = SqlServerMonthlyCloseRepository(3, MagicMock(), write)
        with patch.object(repo, "require_schema"):
            with self.assertRaises(e.SnapshotContractError):
                repo.save(
                    context,
                    replace(native, source_watermark="wrong"),
                    plan=f.plan,
                    actor="test",
                )
        write.assert_not_called()

    def test_approval_pins_fact_generation_and_checksum(self):
        from app.services.sql_server_monthly_close_repository import record_approval

        f, body = captured_fixture()
        context, _ = e.reduce_inputs(body, f.plan)
        key = e.snapshots.selected_io_snapshot_key(f.plan, f.io)
        proof = {
            "close_input_checksum": context.checksum,
            "exact_checksum": "f" * 64,
            "source_version_exact": "PASS",
            "fact_exact": "PASS",
            "approved_fact_manifest": 7,
            "approved_fact_generation": 1,
            "approved_fact_checksum": "a" * 64,
        }
        for supplied, allow in [("a" * 64, True), ("b" * 64, False)]:
            cursor = MagicMock()
            cursor.execute.return_value.fetchone.side_effect = [
                (canonical(context.payload()),),
                (7, 1, supplied),
            ]
            with (
                patch(
                    "app.services.monthly_io_revision_runtime.company_plan",
                    return_value=f.plan,
                ),
                patch(
                    "app.services.sql_server_monthly_close_repository.record_input_byte_proof"
                ) as byte_proof,
            ):
                if allow:
                    record_approval(
                        cursor,
                        key,
                        123,
                        1,
                        "f" * 64,
                        context.watermark,
                        proof,
                        "test",
                        "Exact",
                    )
                    args = cursor.execute.call_args.args
                    self.assertEqual(args[-5:-2], (7, 1, "a" * 64))
                    byte_proof.assert_called_once()
                else:
                    with self.assertRaises(e.SnapshotContractError):
                        record_approval(
                            cursor,
                            key,
                            123,
                            1,
                            "f" * 64,
                            context.watermark,
                            proof,
                            "test",
                            "Exact",
                        )
                    self.assertEqual(cursor.execute.call_count, 2)
                    byte_proof.assert_not_called()


class SimpleScalar:
    def __init__(self, value):
        self.value = value

    def scalar_one(self):
        return self.value


if __name__ == "__main__":
    socket.create_connection = lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("physical network forbidden")
    )
    unittest.main(verbosity=2)
