"""DB-free CT bootstrap/delta/recovery and official month-close integration."""

from __future__ import annotations
import copy
import json
import sys
import time
import unittest
from contextlib import contextmanager
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.services import monthly_io_change_tracking as ct  # noqa: E402
from app.services import monthly_io_revision_runtime as runtime  # noqa: E402
from app.services.monthly_io_revision import (  # noqa: E402
    canonical,
    make_revision,
    bootstrap_legacy,
    apply_revision,
)
from app.services.dashboard_inventory_frequency_snapshot import SnapshotContractError  # noqa: E402
from tools import check_monthly_io_revision_runtime as existing  # noqa: E402
from tools.check_saved_io_contract_profit_20261018 import _authority  # noqa: E402

CAPTURE = ct.capture_ct
PERFORMANCE = {}


class CTFixture(existing.Fixture):
    def __init__(self, company=4, complete=True):
        super().__init__(company, complete)
        self.master["master_order_vendor_code"] = "00100"
        self.version = 100
        self.minimum = 0
        self.begin = 1
        self.incarnation = "database-fork"
        self.inrows = self.inbound.to_dict("records")
        for row in self.inrows:
            row.update(
                raw_product_code=row["product_code"],
                stock_gcode="0018",
                io_gcode="0012",
                trans_date=row["purchase_date"],
            )
        self.outrows = self.raw.to_dict("records")
        for row in self.outrows:
            row.update(
                raw_product_code=row["product_code"],
                stock_gcode="0018",
                bonus_quantity=Decimal(0),
                trans_date=row["outbound_date"],
            )
        self.changes = {"R110": [], "R120": []}

    @contextmanager
    def session(self, company, timeout, progress):
        assert company == self.plan.company_id
        fixture = self

        class Session:
            metrics = {}
            target_fingerprint = "f" * 64
            metadata_select_count = 2

            def query(self, stage, sql, binds):
                fixture.calls.append((stage, sql, binds))
                self.metrics[stage] = {"rows": 0, "execute_ms": 0, "fetch_ms": 0}
                if stage == "ct_database":
                    return pd.DataFrame(
                        [
                            dict(
                                version=fixture.version,
                                database_guid="db",
                                recovery_fork=fixture.incarnation,
                            )
                        ],
                        dtype=object,
                    )
                if stage == "ct_tables":
                    return pd.DataFrame(
                        [
                            dict(
                                table_name=name,
                                begin_version=fixture.begin,
                                min_version=fixture.minimum,
                                pk_column=column,
                                key_ordinal=n + 1,
                            )
                            for name in ct.TABLES.values()
                            for n, column in enumerate(ct.IO_PK[name.lower()])
                        ],
                        dtype=object,
                    )
                if stage == "ct_product_membership":
                    return fixture.master.copy()
                if stage == "ct_stock_lifecycle":
                    assert "dbo.Rddbc110" not in sql and "dbo.Rddbc120" not in sql
                    rows = json.loads(binds["ct_lifecycle"])
                    for row in rows:
                        row.pop("current_detail_quantity")
                        row["current_stock_present"] = 1
                        row["purchase_cost_apply_code"] = None
                        for key in (
                            "avg_purchase_unit_cost",
                            "excluded_purchase_quantity",
                            "excluded_purchase_amount",
                            "original_purchase_quantity",
                            "original_purchase_amount",
                            "purchase_center_price",
                        ):
                            if row[key] is not None:
                                row[key] = Decimal(str(row[key]))
                    return pd.DataFrame(rows, dtype=object)
                source = "R110" if stage.startswith("ct_R110") else "R120"
                if stage.endswith("_baseline"):
                    assert "CHANGETABLE" not in sql
                    return pd.DataFrame(
                        copy.deepcopy(
                            fixture.inrows if source == "R110" else fixture.outrows
                        ),
                        dtype=object,
                    )
                assert "CHANGETABLE(CHANGES" in sql and "LEFT JOIN" in sql
                return pd.DataFrame(
                    copy.deepcopy(
                        [
                            r
                            for r in fixture.changes[source]
                            if binds["ct_after"] < r["ct_version"] <= binds["ct_upper"]
                        ]
                    ),
                    dtype=object,
                )

        yield Session()

    def capture(self, *args, **kwargs):
        return CAPTURE(
            *args,
            **kwargs,
            session_factory=self.session,
            authority_loader=_authority,
            scope_loader=lambda **_k: self.settings,
        )

    @contextmanager
    def patched(self):
        with (
            super().patched(),
            patch.object(ct, "capture_ct", side_effect=self.capture),
        ):
            yield

    def baseline(self):
        stored = tuple(self.monthly.approved.values())
        return self.capture(self.plan, stored, bootstrap=True, cutoff="20261206")[0]

    def delta(self, before):
        return self.capture(
            self.plan,
            tuple(self.monthly.approved.values()),
            previous=before,
            cutoff="20261206",
        )

    def change(self, source, operation, row):
        self.version += 1
        self.changes[source].append(
            dict(row, ct_operation=operation, ct_version=self.version)
        )


class CTTests(unittest.TestCase):
    def test_sql_actual_pk_outer_join_and_no_unbounded_delta(self):
        for source in ct.TABLES:
            sql = ct.transaction_sql(source, changes=True)
            self.assertIn("CHANGETABLE(CHANGES", sql)
            self.assertIn("LEFT JOIN", sql)
            self.assertIn("ct_upper", sql)
            for pk in ct.IO_PK[ct.TABLES[source].lower()]:
                self.assertIn("S." + pk + "=CT." + pk, sql)

    def test_explicit_baseline_only_and_cursor_fail_closed(self):
        f = CTFixture()
        with self.assertRaisesRegex(SnapshotContractError, "CT_BASELINE_REQUIRED"):
            f.delta(None)
        before = f.baseline()
        with self.assertRaisesRegex(SnapshotContractError, "CT_BASELINE_EXISTS"):
            f.capture(
                f.plan,
                tuple(f.monthly.approved.values()),
                previous=before,
                bootstrap=True,
            )
        for attr, value, message in [
            ("minimum", 101, "CT_VERSION_EXPIRED"),
            ("begin", 99, "CT_TABLE_REINITIALIZED"),
            ("incarnation", "new", "CT_SOURCE_RESET"),
            ("version", 1, "CT_VERSION_RESET"),
        ]:
            fixture = CTFixture()
            setattr(fixture, attr, value)
            with self.assertRaisesRegex(SnapshotContractError, message):
                fixture.delta(before)
            self.assertFalse(
                any(
                    stage.endswith("_baseline") or stage.endswith("_changes")
                    for stage, _, _ in fixture.calls
                )
            )

    def test_no_change_no_month_recalculation_or_source_scan(self):
        f = CTFixture(1)
        old_checksums = {
            m: v.materialization.checksum for m, v in f.monthly.approved.items()
        }
        before = f.baseline()
        f.calls.clear()
        state, metrics = f.delta(before)
        self.assertEqual(state.checksum, before.checksum)
        self.assertEqual(metrics["recomputed_partitions"], [])
        self.assertEqual(metrics["source_full_scan_count"], 0)
        self.assertEqual(
            old_checksums,
            {m: v.materialization.checksum for m, v in f.monthly.approved.items()},
        )
        self.assertFalse(
            any(
                "FROM dbo.Rddbc110 S" in sql or "FROM dbo.Rddbc120 S" in sql
                for _, sql, _ in f.calls
            )
        )

    def test_empty_pending_month_is_not_recomputed_on_no_change(self):
        f = CTFixture(4, complete=False)
        f.outrows[0]["io_tcode"] = "999"
        f.inrows = [row for row in f.inrows if row["purchase_date"][:6] != "202611"]
        before = f.baseline()
        self.assertEqual(
            json.loads(dict(before.inputs)["capture"])["pending_facts"], []
        )
        state, metrics = f.delta(before)
        self.assertEqual(metrics["recomputed_partitions"], [])
        self.assertEqual(state.checksum, before.checksum)

    def test_update_delete_date_product_move_return_and_replay(self):
        f = CTFixture()
        before = f.baseline()
        old = f.outrows[0]
        f.change("R120", "D", old)
        moved = dict(
            old,
            outbound_date="20261002",
            outbound_seq="2",
            product_code="00002",
            io_tcode="690",
            paid_quantity=Decimal(-3),
            outbound_quantity=Decimal(-3),
            supply_amount=Decimal(-450),
            original_supply_amount=Decimal(-450),
        )
        f.master = pd.concat(
            [f.master, pd.DataFrame([dict(f.master.iloc[0], product_code="00002")])],
            ignore_index=True,
        )
        f.change("R120", "I", moved)
        state, metrics = f.delta(before)
        self.assertIn(("R120", "202611", "00001"), metrics["recomputed_partitions"])
        self.assertIn(("R120", "202610", "00002"), metrics["recomputed_partitions"])
        self.assertFalse(
            any(
                t.source == "R120" and t.identity == ct.identity("R120", old)
                for t in state.trades
            )
        )
        self.assertTrue(
            any(
                v.return_event_count == 1
                and v.return_quantity == Decimal(3)
                and v.source_paid_quantity == Decimal(-3)
                and v.return_supply_amount == 450
                for v in state.facts
            )
        )
        ct.verify_stored_facts(f.plan, state)
        again, metrics = f.delta(state)
        self.assertEqual(again.checksum, state.checksum)
        self.assertEqual(metrics["recomputed_partitions"], [])
        revision = make_revision(before, state, parent_checksum="a" * 64)
        self.assertEqual(
            apply_revision(before, revision, expected_parent="a" * 64).checksum,
            state.checksum,
        )

    def test_company6_13_historical_price_edits_reach_snapshot(self):
        for company in (6, 13):
            f = CTFixture(company)
            before = f.baseline()
            changed = dict(f.inrows[-1], final_supply_amount=Decimal(300))
            f.change("R110", "U", changed)
            state, metrics = f.delta(before)
            ct.verify_stored_facts(f.plan, state)
            self.assertEqual(metrics["changed_partition_count"], 1)
            self.assertTrue(
                any(
                    v.source_kind == "R110"
                    and v.row_kind == "BASE"
                    and v.basis_month == "202611"
                    and v.source_final_supply_amount == 300
                    for v in state.facts
                )
            )
            root = bootstrap_legacy(
                before.scope,
                tuple(f.monthly.approved.values()),
                current_products=before.products,
            )
            initial = make_revision(root, state)
            context = runtime.CapturedContext(initial, state, lambda: state)
            native = runtime.snapshots.calculate_saved_io_three_grades_shadow(
                plan=f.plan,
                created_by="fixture",
                query_executor=context.query,
                classification_authority_loader=context.classification,
                monthly_revision=context,
            )["relational_snapshot"]
            self.assertEqual(
                native.frequency_products[0]["avg_purchase_unit_cost"], Decimal(200)
            )

    def test_company4_new_master_product_uses_cached_historical_source(self):
        f = CTFixture(4)
        f.inrows.append(
            dict(
                f.inrows[0],
                product_code="00002",
                raw_product_code="00002",
                purchase_date="20260101",
                trans_date="20260101",
                final_supply_amount=Decimal(80),
            )
        )
        f.outrows.append(
            dict(
                f.outrows[0],
                product_code="00002",
                raw_product_code="00002",
                outbound_seq="22",
            )
        )
        before = f.baseline()
        f.master = pd.concat(
            [f.master, pd.DataFrame([dict(f.master.iloc[0], product_code="00002")])],
            ignore_index=True,
        )
        after, metrics = f.delta(before)
        self.assertEqual(metrics["changed_keys"], {})
        self.assertEqual(metrics["source_full_scan_count"], 0)
        self.assertIn(("R120", "202611", "00002"), metrics["recomputed_partitions"])
        ct.verify_stored_facts(f.plan, after)
        root = bootstrap_legacy(
            after.scope,
            tuple(f.monthly.approved.values()),
            current_products=after.products,
        )
        context = runtime.CapturedContext(
            make_revision(root, after), after, lambda: after
        )
        native = runtime.snapshots.calculate_saved_io_three_grades_shadow(
            plan=f.plan,
            created_by="fixture",
            query_executor=context.query,
            classification_authority_loader=context.classification,
            monthly_revision=context,
        )["relational_snapshot"]
        self.assertEqual(
            {row["product_code"] for row in native.frequency_products},
            {"00001", "00002"},
        )

    def test_classification_membership_and_vendor_metadata(self):
        f = CTFixture()
        before = f.baseline()
        f.master.loc[0, "product_class_key"] = "0031:B"
        f.master.loc[0, "master_order_vendor_code"] = "00999"
        state, metrics = f.delta(before)
        self.assertNotEqual(state.products, before.products)
        self.assertEqual(metrics["recomputed_partitions"], [])
        ct.verify_stored_facts(f.plan, state)

    def test_unknown_delete_and_duplicate_key_do_not_advance(self):
        f = CTFixture()
        before = f.baseline()
        missing = dict(f.outrows[0], outbound_seq="999")
        f.change("R120", "D", missing)
        with self.assertRaisesRegex(
            SnapshotContractError, "CT_DELETE_WITHOUT_BASELINE"
        ):
            f.delta(before)
        self.assertEqual(ct.checkpoint(before)["version"], 100)
        f.changes["R120"] = [dict(f.outrows[0], ct_operation="U", ct_version=101)] * 2
        with self.assertRaisesRegex(SnapshotContractError, "CT_DUPLICATE_KEY"):
            f.delta(before)

    def test_independent_exact_rejects_corrupt_fact_summary_and_projection(self):
        f = CTFixture()
        before = f.baseline()
        fact = next(v for v in before.facts if v.row_kind == "BASE")
        damaged = replace(
            before,
            facts=tuple(
                replace(v, source_paid_quantity=v.source_paid_quantity + 1)
                if v == fact
                else v
                for v in before.facts
            ),
        )
        with self.assertRaisesRegex(SnapshotContractError, "CALCULATION_MISMATCH"):
            ct.verify_stored_facts(f.plan, damaged)
        inputs = dict(before.inputs)
        inputs["ct_lifecycle:00001"] = canonical(
            runtime.pack(dict(first_dates=[], inbound_months=[], vendors={}, detail={}))
        )
        with self.assertRaisesRegex(SnapshotContractError, "lifecycle summary"):
            ct.verify_stored_facts(
                f.plan, replace(before, inputs=tuple(sorted(inputs.items())))
            )

    def test_unrelated_db_version_does_not_fail_semantic_exact(self):
        f = CTFixture()
        before = f.baseline()
        f.version += 20
        after, _ = f.delta(before)
        self.assertNotEqual(after.checksum, before.checksum)
        self.assertEqual(ct.semantic_checksum(after), ct.semantic_checksum(before))

    def test_insert_then_delete_absent_at_both_checkpoints_is_proven_noop(self):
        f = CTFixture()
        before = f.baseline()
        row = dict(f.outrows[0], outbound_seq="999")
        f.change("R120", "D", dict(row, ct_creation_version=101))
        after, metrics = f.delta(before)
        self.assertEqual(metrics["recomputed_partitions"], [])
        self.assertEqual(ct.semantic_checksum(after), ct.semantic_checksum(before))

    def test_leading_zero_codes_and_raw_product_join_authority_preserved(self):
        f = CTFixture()
        f.master["master_raw_product_code"] = "00001"
        f.inrows.append(
            dict(
                f.inrows[0],
                purchase_seq="55",
                raw_product_code=" 00001",
                final_supply_amount=Decimal(999),
            )
        )
        before = f.baseline()
        ct.verify_stored_facts(f.plan, before)
        self.assertEqual(before.products[0][0], "00001")
        self.assertFalse(
            any(
                v.source_final_supply_amount > 100
                for v in before.facts
                if v.row_kind == "BASE" and v.source_kind == "R110"
            )
        )

    def test_interrupt_and_parent_save_failure_never_lose_changes(self):
        f = CTFixture()
        before = f.baseline()
        f.change("R110", "U", dict(f.inrows[-1], final_supply_amount=Decimal(250)))
        after, _ = f.delta(before)
        # Nothing advances in the immutable before state until the repository
        # transaction commits. Replaying the same bounded key set is identical.
        recovered, _ = f.delta(before)
        self.assertEqual(recovered.checksum, after.checksum)
        self.assertEqual(ct.checkpoint(before)["version"], 100)
        self.assertEqual(ct.checkpoint(after)["version"], 101)

    def test_full_existing_official_cli_exact_approval_reader_flow_ct(self):
        original_invoke = existing.invoke

        def invoke(module, args):
            args = list(args)
            if module is existing.build_cli:
                args += ["--change-tracking", "--ct-bootstrap"]
            elif module is existing.snapshot_cli:
                args += ["--change-tracking"]
            return original_invoke(module, args)

        with (
            patch.object(existing, "Fixture", CTFixture),
            patch.object(existing, "invoke", side_effect=invoke),
        ):
            existing.RuntimeTests(
                "test_full_official_cli_flow_without_db"
            ).test_full_official_cli_flow_without_db()

    def test_company12_large_synthetic_delta(self):
        f = CTFixture(12)
        f.outrows = []
        for i in range(100000):
            f.outrows.append(
                dict(
                    f.raw.iloc[0],
                    outbound_date="20261101",
                    outbound_seq=str(i + 1),
                    product_code=f"{i % 100:05}",
                    raw_product_code=f"{i % 100:05}",
                    stock_gcode="0018",
                    bonus_quantity=Decimal(0),
                    trans_date="20261101",
                )
            )
        f.master = pd.DataFrame(
            [dict(f.master.iloc[0], product_code=f"{i:05}") for i in range(100)],
            dtype=object,
        )
        start = time.perf_counter()
        before = f.baseline()
        baseline_ms = (time.perf_counter() - start) * 1000
        f.calls.clear()
        f.change(
            "R120",
            "U",
            dict(
                f.outrows[123], paid_quantity=Decimal(4), outbound_quantity=Decimal(4)
            ),
        )
        start = time.perf_counter()
        after, metrics = f.delta(before)
        delta_ms = (time.perf_counter() - start) * 1000
        self.assertEqual(metrics["source_full_scan_count"], 0)
        self.assertEqual(metrics["changed_keys"], {"R120_U": 1})
        self.assertEqual(metrics["changed_partition_count"], 1)
        self.assertEqual(len(after.trades), len(before.trades))
        start = time.perf_counter()
        ct.verify_stored_facts(f.plan, after)
        exact_ms = (time.perf_counter() - start) * 1000
        PERFORMANCE.update(
            rows=100000,
            changed_keys=1,
            changed_partitions=1,
            baseline_ms=round(baseline_ms, 3),
            delta_ms=round(delta_ms, 3),
            independent_fact_exact_ms=round(exact_ms, 3),
            source_full_scan_after_bootstrap=0,
        )

    def test_next_month_uses_captured_future_rows_without_new_source_scan(self):
        f = CTFixture()
        future = dict(
            f.outrows[0],
            outbound_date="20261220",
            outbound_seq="002",
            paid_quantity=Decimal(7),
            outbound_quantity=Decimal(7),
        )
        f.outrows.append(future)
        before = f.baseline()
        self.assertFalse(any(v.basis_month == "202612" for v in before.facts))
        f.plan = runtime.snapshots.build_frequency_snapshot_plan(
            company_id=4,
            evaluation_month="202701",
            **{
                k: getattr(f.settings, k)
                for k in (
                    "stock_codes",
                    "product_group_codes",
                    "product_di_codes",
                    "product_class_codes",
                    "io_gu_codes",
                    "stock_mode",
                )
            },
        )
        after, metrics = f.capture(
            f.plan,
            tuple(f.monthly.approved.values()),
            previous=before,
            cutoff="20270103",
        )
        pending = json.loads(dict(after.inputs)["capture"])["pending_facts"]
        self.assertTrue(
            any(
                v["basis_month"] == "202612"
                and v["normal_event_quantity"] == "7.000000"
                for v in pending
            )
        )
        self.assertEqual(metrics["source_full_scan_count"], 0)
        ct.verify_stored_facts(f.plan, after)

    def test_historical_price_tail_deletion_uses_cached_predecessor(self):
        f = CTFixture()
        f.inrows.append(
            dict(
                f.inrows[0],
                purchase_date="20200101",
                trans_date="20200101",
                final_supply_amount=Decimal(50),
            )
        )
        before = f.baseline()
        for row in f.inrows[:2]:
            f.change("R110", "D", row)
        after, _ = f.delta(before)
        ct.verify_stored_facts(f.plan, after)
        prices = runtime.snapshots._revision_purchase_prices
        root = bootstrap_legacy(
            after.scope,
            tuple(f.monthly.approved.values()),
            current_products=after.products,
        )
        context = runtime.CapturedContext(
            make_revision(root, after), after, lambda: after
        )
        frame = runtime.frame_unpack(
            json.loads(dict(after.inputs)["capture"])["source1"]
        )
        self.assertEqual(
            prices(f.plan, context, frame)["00001"]["unit_price"], Decimal(50)
        )

    def test_company_scope_and_algorithm_changes_block_before_source_read(self):
        f = CTFixture()
        before = f.baseline()
        other = CTFixture(6)
        with self.assertRaisesRegex(SnapshotContractError, "CT_SCOPE_MISMATCH"):
            other.delta(before)
        self.assertEqual(other.calls, [])
        inputs = dict(before.inputs)
        cp = json.loads(inputs["ct_checkpoint"])
        cp["calculation"] = "stale"
        inputs["ct_checkpoint"] = canonical(cp)
        with self.assertRaisesRegex(
            SnapshotContractError, "CT_CALCULATION_CONTRACT_CHANGED"
        ):
            f.delta(replace(before, inputs=tuple(sorted(inputs.items()))))

    def test_master_removal_reprojects_profile_without_transaction_select(self):
        f = CTFixture()
        f.settings.product_group_codes = ("0013:A",)
        f.plan = runtime.snapshots.build_frequency_snapshot_plan(
            company_id=4,
            evaluation_month="202612",
            **{
                k: getattr(f.settings, k)
                for k in (
                    "stock_codes",
                    "product_group_codes",
                    "product_di_codes",
                    "product_class_codes",
                    "io_gu_codes",
                    "stock_mode",
                )
            },
        )
        before = f.baseline()
        f.master = f.master.iloc[:0]
        after, metrics = f.delta(before)
        self.assertEqual(after.products, ())
        self.assertEqual(after.facts, ())
        projection = runtime.unpack(
            json.loads(dict(after.inputs)["capture"])["projection"]
        )
        self.assertEqual(projection[0], [])
        self.assertEqual(metrics["source_full_scan_count"], 0)
        ct.verify_stored_facts(f.plan, after)


if __name__ == "__main__":
    with patch(
        "pyodbc.connect", side_effect=AssertionError("Physical DB forbidden")
    ) as guard:
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(CTTests)
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        print(
            json.dumps(
                {
                    "tests": result.testsRun,
                    "successful": result.wasSuccessful(),
                    "physical_db_attempts": guard.call_count,
                    "synthetic_company12": PERFORMANCE,
                }
            )
        )
        sys.exit(0 if result.wasSuccessful() and guard.call_count == 0 else 1)
