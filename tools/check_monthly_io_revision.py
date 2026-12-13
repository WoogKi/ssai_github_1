"""DB-free regression for immutable revisions; no connection service is called."""

from __future__ import annotations

import copy
import json
import random
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services import dashboard_inventory_frequency_snapshot_service as service  # noqa: E402
from app.services.dashboard_inventory_frequency_snapshot import SnapshotContractError  # noqa: E402
from app.services.monthly_io_components import (  # noqa: E402
    MonthlyIoFact, reconstruct_purchase_prices, whole_checksum,
)
from app.services.monthly_io_revision import (  # noqa: E402
    BasePin, Evidence, RevisionScope, RevisionState, SnapshotRevisionContext,
    apply_revision, bootstrap_legacy, canonical, capture_stable, compare_exact,
    digest, make_approved_month_delta, make_revision, reconcile_partitions, verify_base_pins,
)
from app.services.monthly_io_revision_migration import MONTHLY_IO_REVISION_MIGRATIONS  # noqa: E402
from app.services.saved_io_scope import resolve_saved_io_scope  # noqa: E402
from app.services.sql_server_monthly_io_revision_repository import (  # noqa: E402
    SqlServerMonthlyIoRevisionRepository, decode_revision, header,
)
from app.services.sql_server_monthly_io_repository import MonthlyIoMaterialization  # noqa: E402
from tools.check_saved_io_contract_profit_20261018 import _authority  # noqa: E402
from tools.check_snapshot_draft_visibility_contract import _PublishedPlusDraftRepository  # noqa: E402
from tools.inspect_approve_dashboard_inventory_frequency_snapshot import run_approval_workflow  # noqa: E402


def bucket(code="00001", amount="100", qty="1", month="202610"):
    with localcontext() as ctx:
        ctx.prec = 96
        price = (Decimal(amount) / Decimal(qty)).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    return MonthlyIoFact(month, "R110", "PRICE_BUCKET", code, "", "000", price, "",
                         eligible_price_row_count=1, eligible_paid_quantity=Decimal(qty),
                         eligible_supply_amount=Decimal(amount))


def state(*, company=4, facts=(), products=("00001",), attributes=None):
    scope = RevisionScope(company, "202612", "a" * 64, "b" * 64, ("00001",),
                          tuple(f"2026{m:02}" for m in range(3, 12)))
    pins = tuple(BasePin(month, index + 1, 1, digest([month])) for index, month in enumerate(scope.months))
    return RevisionState(scope, pins, tuple((code, canonical((attributes or {}).get(code, {})))
                                           for code in products), tuple(facts))


def old_decimal(value, *, field, nullable=False):
    if value is None or pd.isna(value):
        if nullable:
            return None
        value = 0
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise SnapshotContractError(f"raw outbound stream {field} must be numeric") from exc
    if not number.is_finite():
        raise SnapshotContractError(f"raw outbound stream {field} must be finite")
    quantum = Decimal("0.000001")
    try:
        with localcontext() as context:
            context.prec = 96
            context.rounding = ROUND_HALF_UP
            value = number.quantize(quantum)
    except InvalidOperation as exc:
        raise SnapshotContractError(f"raw outbound stream {field} exceeds decimal(38,6)") from exc
    if value.is_zero():
        value = Decimal(0).quantize(quantum)
    if value and value.adjusted() >= 32:
        raise SnapshotContractError(f"raw outbound stream {field} exceeds decimal(38,6)")
    return value


class RevisionTests(unittest.TestCase):
    def test_approved_month_delta_keeps_prior_chain_and_unchanged_rows(self):
        codes = ("00001", "00002", "00003")
        original = bucket()
        first = bucket(month="202611")
        second = bucket("00002", month="202611")
        full = state(products=codes, facts=(original, first, second))
        scope = full.scope
        item = MonthlyIoMaterialization(scope.company_id, "202611", scope.profile_fingerprint,
                                        scope.scope_fingerprint, codes, scope.stock_codes, (first, second))
        stored = SimpleNamespace(materialization=item, generation_no=1, manifest_id=9,
                                 approval_status="approved", status="published")
        reader = SimpleNamespace(read_generation=lambda ref, generation: stored)
        prior = replace(full, scope=replace(scope, months=scope.months[:-1]),
                        base_pins=full.base_pins[:-1], facts=(original,), approved_month_reader=reader)
        corrected = replace(first, eligible_price_row_count=2, eligible_paid_quantity=Decimal(2),
                            eligible_supply_amount=Decimal(200))
        wanted = replace(full, base_pins=(*prior.base_pins, BasePin("202611", 9, 1, item.checksum)),
                         facts=(original, corrected, second))
        parent = digest("parent")
        delta = make_approved_month_delta(prior, wanted, parent_checksum=parent)
        self.assertEqual(delta.affected_partitions, (("202611", "R110", "00001"),))
        self.assertEqual(len(delta.changes), 2)  # one before-image + one approved pin
        result = apply_revision(prior, delta, expected_parent=parent)
        self.assertEqual(set(result.facts), set(wanted.facts))
        self.assertEqual(result.base_pins, wanted.base_pins)
        with self.assertRaises(SnapshotContractError):
            apply_revision(replace(prior, approved_month_reader=None), delta, expected_parent=parent)
        stored.manifest_id += 1
        with self.assertRaises(SnapshotContractError):
            apply_revision(prior, delta, expected_parent=parent)

    def test_existing_incremental_builder_uses_pinned_history_only_new_month(self):
        from tools import build_monthly_io_company as builder

        settings = SimpleNamespace(stock_codes=("00001",), product_group_codes=(), product_di_codes=(),
                                   product_class_codes=(), io_gu_codes=("001", "008", "090", "580", "590", "690"),
                                   stock_mode="real")
        plan = service.build_frequency_snapshot_plan(company_id=4, evaluation_month="202612", **vars(settings))
        io = resolve_saved_io_scope(plan.io_gu_codes, confirmed_trade_roles=True)
        baseline = state(products=("00001", "00002"), facts=(bucket("00002", "200", "2"),))
        scope = replace(baseline.scope, evaluation_month="202611", months=baseline.scope.months[:-1],
                        profile_fingerprint=plan.profile_fingerprint,
                        scope_fingerprint=io.fingerprint(plan.profile_fingerprint))
        baseline = replace(baseline, scope=scope, base_pins=baseline.base_pins[:-1])
        revision = make_revision(baseline, baseline)
        context = SnapshotRevisionContext(revision, baseline, lambda: baseline)
        metadata = {pin.month: dict(manifest_id=pin.manifest_id, generation_no=pin.generation_no,
                                    checksum=pin.checksum, product_count=1,
                                    product_universe_fingerprint="old-membership")
                    for pin in baseline.base_pins}
        class Repo:
            def list_approved_months_before(self, **kwargs):
                return tuple(month for month in metadata if month < kwargs["before_month"])
            def read_approved_manifest_for_scope(self, **kwargs):
                if kwargs["basis_month"] not in metadata:
                    raise LookupError
                return {**metadata[kwargs["basis_month"]], "source_verified_at": "2026-11-01"}
        observed = []
        def query(_company, sql, _binds, _timeout):
            return pd.DataFrame({"product_code": ["00001", "00002"]}) if "SELECT DISTINCT" in sql else pd.DataFrame()
        with patch.object(builder, "resolve_dashboard_profile_stock_scope", return_value=settings), \
             patch.object(builder, "SqlServerMonthlyIoRepository", return_value=Repo()), \
             patch.object(builder, "_query_decimal", side_effect=query), \
             patch.object(builder, "_query_company_chunks", return_value=()), \
             patch.object(builder, "_verify_approved_universe_reuse", side_effect=AssertionError("legacy proof called")):
            result = builder.run_incremental(4, "202612", apply=False, plan_only=False, timeout=120,
                                             created_by="fixture", evidence_callback=observed.append,
                                             monthly_revision=context)
        self.assertEqual(result["reuse_status"], "revision_pinned_source_verified")
        self.assertEqual(tuple(result["new_months"]), ("202611",))
        self.assertEqual(tuple(item.basis_month for item in observed), ("202611",))
        self.assertEqual(result["monthly_revision_checksum"], revision.checksum)
        changed = copy.deepcopy(metadata)
        changed["202610"]["checksum"] = "f"*64
        with self.assertRaises(SnapshotContractError):
            context.verify_monthly_reuse(plan, io, changed)

    def test_repository_atomic_append_idempotent_readback_and_rollback(self):
        database = {}
        connections = []
        class Connection:
            def __init__(self):
                self.before = copy.deepcopy(database)
                self.response = []
                self.interrupt = False
                self.closed = False
            def cursor(self):
                return self
            def execute(self, sql, *args):
                text = " ".join(sql.lower().split())
                self.response = []
                if "sp_getapplock" in text:
                    self.response = [(0,)]
                elif text.startswith("select top 1 checksum"):
                    values = [(key, row) for key, row in database.items() if row["chain"] == args[0]]
                    self.response = [(key, row["effective"]) for key, row in values[-1:]]
                elif text.startswith("select header_json"):
                    row = database.get(args[0])
                    self.response = [(row["header"],)] if row and row["company"] == args[1] else []
                elif text.startswith("select record_kind"):
                    self.response = database[args[0]]["changes"]
                elif text.startswith("insert into snapshot.monthly_io_revision "):
                    key, chain, company, _month, _parent, effective, metadata, _actor = args
                    database[key] = dict(chain=chain, company=company, effective=effective,
                                         header=metadata, changes=[])
                else:
                    raise AssertionError("unexpected SQL in revision fixture")
                return self
            def executemany(self, _sql, rows):
                if self.interrupt:
                    raise KeyboardInterrupt
                for checksum, _ordinal, *values in rows:
                    database[checksum]["changes"].append(tuple(values))
            def fetchone(self):
                return self.response[0] if self.response else None
            def fetchall(self):
                return self.response
            def commit(self):
                self.before = copy.deepcopy(database)
            def rollback(self):
                database.clear()
                database.update(copy.deepcopy(self.before))
            def close(self):
                self.closed = True
        def connection():
            result = Connection()
            connections.append(result)
            return result
        repo = SqlServerMonthlyIoRevisionRepository(connection, connection)
        old = state(facts=(bucket(),))
        current = replace(old, facts=(bucket(amount="200"),))
        revision = make_revision(old, current)
        self.assertEqual(repo.save(revision, before=old, created_by="fixture"), revision.checksum)
        self.assertEqual(repo.save(revision, before=old, created_by="fixture"), revision.checksum)
        self.assertEqual(len(database), 1)
        loaded, materialized = repo.load_state(revision.checksum, company_id=4,
                                               load_bases=lambda *_args: old)
        self.assertEqual(loaded, revision)
        self.assertEqual(materialized.checksum, current.checksum)
        with self.assertRaises(LookupError):
            repo.read(revision.checksum, company_id=7)
        noop = make_revision(current, current, parent_checksum=revision.checksum)
        self.assertEqual(repo.save(noop, before=current, created_by="fixture"), revision.checksum)
        self.assertEqual(len(database), 1)
        fork = make_revision(old, replace(old, facts=(bucket(amount="300"),)))
        with self.assertRaisesRegex(SnapshotContractError, "parent changed"):
            repo.save(fork, before=old, created_by="fixture")
        self.assertEqual(len(database), 1)
        next_revision = make_revision(current, replace(current, facts=(bucket(amount="400"),)),
                                      parent_checksum=revision.checksum)
        def interrupted():
            result = connection()
            result.interrupt = True
            return result
        cancelled = SqlServerMonthlyIoRevisionRepository(connection, interrupted)
        with self.assertRaises(KeyboardInterrupt):
            cancelled.save(next_revision, before=current, created_by="fixture")
        self.assertEqual(len(database), 1)
        self.assertTrue(all(conn.closed for conn in connections))

    def test_universe_failures_reproduced_as_additions_not_rebuilds(self):
        for company in (4, 7, 9, 10, 11, 40):
            with self.subTest(company=company):
                old = state(company=company, facts=(bucket(),))
                current = replace(old, products=(*old.products, ("00002", canonical({"group": "changed"}))),
                                  facts=(*old.facts, bucket("00002", "600", "6", "202609")))
                checksum = whole_checksum(old.facts)
                revision = make_revision(old, current, legacy_membership_unknown=True)
                actual = apply_revision(old, revision)
                self.assertEqual(actual.checksum, current.checksum)
                self.assertEqual(len(revision.changes), 2)
                self.assertEqual(whole_checksum(old.facts), checksum)
                self.assertTrue(revision.legacy_membership_unknown)

    def test_zero_activity_delete_and_reclassification(self):
        old = state(products=("00001", "00002", "00003"), facts=(bucket(),))
        new = replace(old, products=(("00001", canonical({"class": "B"})), ("00003", "{}")))
        revision = make_revision(old, new)
        self.assertEqual(len(revision.changes), 2)
        self.assertTrue(any(c.key == "00002" and c.after_json is None for c in revision.changes))
        self.assertEqual(apply_revision(old, revision).checksum, new.checksum)

    def test_company6_price_change_replaces_bucket_without_double_count(self):
        september = bucket("10504", "8515100", "10", "202609")
        old = state(company=6, facts=(september, bucket("10504", "8517827", "10")), products=("10504",))
        current = replace(old, facts=(september, bucket("10504", "8515100", "10")))
        revision = make_revision(old, current)
        self.assertEqual(len(revision.changes), 2)  # old bucket tombstone + new bucket
        effective = apply_revision(old, revision)
        price = reconstruct_purchase_prices(effective.facts, three_month_from="202609", six_month_from="202606",
                                            basis_month="202611", product_codes=("10504",))
        self.assertEqual(price["10504"]["unit_price"], Decimal("851510.0000000000"))
        self.assertEqual(sum(f.eligible_supply_amount for f in effective.facts), Decimal("17030200"))
        self.assertEqual(sum(f.eligible_supply_amount for f in old.facts), Decimal("17032927"))
        old_price = reconstruct_purchase_prices(old.facts, three_month_from="202609", six_month_from="202606",
                                                basis_month="202611", product_codes=("10504",))
        self.assertEqual(old_price["10504"]["unit_price"], Decimal("851646.3500000000"))

    def test_company6_missing_october_price_product03992(self):
        old = state(company=6, facts=(bucket("03992", "739287", "96", "202611"),), products=("03992",))
        current = replace(old, facts=(*old.facts, bucket("03992", "46205", "6")))
        actual = apply_revision(old, make_revision(old, current))
        price = reconstruct_purchase_prices(actual.facts, three_month_from="202609", six_month_from="202606",
                                            basis_month="202611", product_codes=("03992",))
        self.assertEqual(price["03992"]["unit_price"], Decimal("7700.9019600000"))

    def test_company13_observed_samples_only(self):
        # Source sample facts, not a claim that all 121 changed products were verified.
        old = state(company=13, facts=(bucket("04398", "1257060", "42"),
                                        bucket("04414", "2334240", "240")),
                    products=("00025", "04398", "04414"))
        current = replace(old, facts=(bucket("00025", "2363900", "220"),
                                      bucket("04398", "1283997", "43"),
                                      bucket("04414", "3235799", "343")))
        effective = apply_revision(old, make_revision(old, current))
        self.assertEqual(effective.checksum, current.checksum)
        self.assertEqual(whole_checksum(effective.facts), whole_checksum(current.facts))

    def test_transaction_edit_delete_insert_and_coverage(self):
        old = state(facts=(bucket(),))
        trade = Evidence("R110", "verified-erp-primary-key", "00001", "202610", canonical({"amount": "100"}))
        baseline = replace(old, trades=(trade,), trade_coverage="complete")
        first = make_revision(old, baseline)
        self.assertEqual(apply_revision(old, first).checksum, baseline.checksum)
        current = replace(baseline, trades=(replace(trade, identity="new-key", payload_json='{"amount":"200"}'),))
        revision = make_revision(baseline, current, parent_checksum=first.checksum)
        self.assertEqual(len(revision.changes), 2)
        self.assertEqual(apply_revision(baseline, revision, expected_parent=first.checksum).checksum, current.checksum)
        with self.assertRaises(SnapshotContractError):
            make_revision(baseline, old)

    def test_next_month_retains_prior_correction(self):
        original = state(facts=(bucket(),))
        corrected = replace(original, facts=(bucket(amount="200"),))
        revision = make_revision(original, corrected)
        scope = replace(corrected.scope, evaluation_month="202701", months=(*corrected.scope.months, "202612"))
        current = replace(corrected, scope=scope,
                          base_pins=(*corrected.base_pins, BasePin("202612", 99, 1, "c" * 64)),
                          facts=(*corrected.facts, bucket(amount="300", month="202612")))
        advanced = make_revision(corrected, current, parent_checksum=revision.checksum)
        self.assertEqual(len(advanced.changes), 1)
        actual = apply_revision(corrected, advanced, expected_parent=revision.checksum)
        self.assertEqual(actual.checksum, current.checksum)
        with self.assertRaises(SnapshotContractError):
            make_revision(corrected, replace(current, base_pins=(replace(current.base_pins[0], checksum="d"*64), *current.base_pins[1:])))

    def test_replay_wrong_parent_cross_company_and_tamper_blocked(self):
        old = state(facts=(bucket(),))
        current = replace(old, facts=(bucket(amount="200"),))
        revision = make_revision(old, current)
        for before, change, parent in (
            (current, revision, None), (old, revision, "x" * 64),
            (replace(old, scope=replace(old.scope, company_id=7)), revision, None),
            (old, replace(revision, effective_checksum="f" * 64), None),
            (old, replace(revision, changes=(*revision.changes, revision.changes[0])), None),
        ):
            with self.assertRaises(SnapshotContractError):
                apply_revision(before, change, expected_parent=parent)

    def test_lossless_codec_detects_corruption(self):
        old = state(facts=(bucket(),))
        revision = make_revision(old, replace(old, facts=(bucket(amount="200"),)))
        rows = [(c.kind, c.key, c.before_checksum, c.after_json) for c in revision.changes]
        decoded = decode_revision(canonical(header(revision)), rows, revision.checksum)
        self.assertEqual(decoded, revision)
        with self.assertRaises(SnapshotContractError):
            decode_revision(canonical(header(revision)), rows[:-1], revision.checksum)

    def test_partition_batch_reads_only_changed_and_deleted(self):
        old = state(facts=(bucket(), bucket("00002", "50", "1")), products=("00001", "00002"))
        previous = {("R110", "202610", "00001"): "1" * 64,
                    ("R110", "202610", "00002"): "2" * 64}
        current = {("R110", "202610", "00001"): "3" * 64}
        calls = []
        def read(keys):
            calls.append(keys)
            return (bucket(amount="200"),)
        actual, changed = reconcile_partitions(old, current_products=old.products,
                                               previous_digests=previous, current_digests=current,
                                               load_changed=read)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(changed), 2)
        self.assertEqual(len(actual.facts), 1)
        same, changed = reconcile_partitions(actual, current_products=actual.products,
                                             previous_digests=current, current_digests=current,
                                             load_changed=lambda _keys: self.fail("unchanged detail reread"))
        self.assertEqual(changed, ())
        self.assertEqual(same.checksum, actual.checksum)

    def test_bootstrap_pins_and_unknown_legacy_membership(self):
        old = state(facts=(bucket("00002"),), products=("00002",))
        stored = []
        for pin in old.base_pins:
            item = MonthlyIoMaterialization(4, pin.month, "a" * 64, "b" * 64,
                                             ("00002",), ("00001",),
                                             tuple(f for f in old.facts if f.basis_month == pin.month))
            stored.append(SimpleNamespace(manifest_id=pin.manifest_id, generation_no=1,
                                           status="published", approval_status="approved", materialization=item))
        baseline = bootstrap_legacy(old.scope, stored, current_products=(("00001", "{}"),))
        self.assertIn(("00002", '{"legacy_fact_only":true}'), baseline.products)
        verify_base_pins(baseline, stored)
        stored[0].status = "draft"
        with self.assertRaises(SnapshotContractError):
            verify_base_pins(baseline, stored)

    def test_source_drift_separate_from_algorithm_error(self):
        old = state(facts=(bucket(),))
        current = replace(old, facts=(bucket(amount="200"),))
        self.assertEqual(compare_exact(pinned=old, fresh=current, expected_result_checksum="a",
                                       actual_result_checksum="b")["status"], "SOURCE_CHANGED")
        self.assertEqual(compare_exact(pinned=old, fresh=old, expected_result_checksum="a",
                                       actual_result_checksum="b")["status"], "CALCULATION_MISMATCH")
        self.assertEqual(compare_exact(pinned=old, fresh=old, expected_result_checksum="a",
                                       actual_result_checksum="a")["status"], "PASS")

    def test_capture_is_bounded_and_cancelled_without_retry(self):
        old = state()
        calls = []
        self.assertEqual(capture_stable(lambda: calls.append(1) or old), old)
        self.assertEqual(len(calls), 2)
        with self.assertRaises(InterruptedError):
            capture_stable(lambda: self.fail("read on cancelled run"), cancelled=lambda: True)
        observations = iter((old, replace(old, products=(*old.products, ("00002", "{}")))))
        with self.assertRaises(SnapshotContractError):
            capture_stable(lambda: next(observations))

    def test_migration_additive_opt_in_not_default(self):
        from app.services.ssai_analytics_snapshot_migration import MIGRATIONS
        self.assertEqual(len(MIGRATIONS), 11)
        sql = MONTHLY_IO_REVISION_MIGRATIONS[0].sql
        self.assertNotIn("ALTER TABLE snapshot.monthly_io_fact", sql)
        self.assertIn("DENY UPDATE, DELETE", sql)
        self.assertIn("parent_checksum", sql)

    def test_lock_released_on_python_cancellation_but_existing_not_deleted(self):
        plan = service.build_frequency_snapshot_plan(company_id=4, evaluation_month="202612", stock_codes=("00001",))
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)
            with self.assertRaises(KeyboardInterrupt):
                with service.frequency_snapshot_generation_guard(plan, lock_root=path):
                    raise KeyboardInterrupt
            self.assertEqual(list(path.iterdir()), [])
            with service.frequency_snapshot_generation_guard(plan, lock_root=path):
                with self.assertRaises(service.SnapshotGenerationInProgressError):
                    with service.frequency_snapshot_generation_guard(plan, lock_root=path):
                        self.fail("overlapping generation allowed")
                self.assertEqual(len(list(path.iterdir())), 1)

    def test_snapshot_and_shadow_pin_same_revision_and_keep_reader(self):
        plan = service.build_frequency_snapshot_plan(company_id=4, evaluation_month="202612", stock_codes=("00001",),
                                                     io_gu_codes=("001", "008", "090", "580", "590", "690"))
        io = resolve_saved_io_scope(plan.io_gu_codes, confirmed_trade_roles=True)
        old = state(facts=(bucket(amount="100", month="202611"),))
        old = replace(old, scope=replace(old.scope, profile_fingerprint=plan.profile_fingerprint,
                                         scope_fingerprint=io.fingerprint(plan.profile_fingerprint)))
        outbound = MonthlyIoFact("202611", "R120", "BASE", "00001", "00001", "580", Decimal(-1), "",
                                  source_row_count=1, normal_event_count=1, normal_event_quantity=Decimal("1"))
        old = replace(old, facts=(*old.facts, outbound))
        revision = make_revision(old, old)
        calls = []
        context = SnapshotRevisionContext(revision, old, lambda: calls.append("capture") or old)
        lifecycle = pd.DataFrame([dict(product_code="00001", first_normal_inbound_month="202601",
                                       current_stock_present=1, basis_inbound_present=1,
                                       avg_purchase_unit_cost=Decimal("100"), purchase_price_basis_month="202611",
                                       representative_vendor_code="V", purchase_cost_apply_code="C",
                                       purchase_price_basis_kind="three_month", excluded_purchase_trade_count=0)])
        raw = pd.DataFrame([dict(outbound_date="20261101", vendor_code="V", outbound_seq="1",
                                product_code="00001", stock_code="00001", io_gcode="0012", io_tcode="580",
                                paid_quantity=Decimal("1"), outbound_quantity=Decimal("1"), supply_amount=Decimal("150"))])
        def query(_company, sql, _binds, _timeout):
            return lifecycle.copy() if "FirstInbound" in sql else raw.copy()
        class Repo(_PublishedPlusDraftRepository):
            def publish_relational(self, snapshot, **kwargs):
                self.saved = snapshot
                kwargs.pop("saved_io_verified", None)
                return super().publish_relational(snapshot, **kwargs)
        repo = Repo()
        result = service.generate_frequency_snapshot_draft(plan=plan, created_by="fixture", saved_io_full=True,
                                                            query_executor=query, repository=repo, monthly_revision=context,
                                                            classification_authority_loader=_authority)
        shadow = service.calculate_saved_io_three_grades_shadow(plan=plan, created_by="fixture",
                                                               query_executor=query, monthly_revision=context,
                                                               classification_authority_loader=_authority)
        self.assertEqual(result["relational_snapshot"].checksum, shadow["relational_snapshot"].checksum)
        self.assertTrue(repo.saved.source_watermark.startswith("monthly-revision-v1:"))
        self.assertEqual(result["read_status"], "ready")
        self.assertEqual(repo.read(repo.key).generation_no, 1)
        self.assertEqual(len(calls), 4)
        context = replace(context, capture_source=lambda: replace(old, facts=(bucket(amount="101", month="202611"),)))
        with self.assertRaisesRegex(SnapshotContractError, "SOURCE_CHANGED"):
            service.calculate_saved_io_three_grades_shadow(plan=plan, created_by="fixture", query_executor=query,
                                                           monthly_revision=context, classification_authority_loader=_authority)

    def test_revision_legacy_approval_blocked(self):
        native = SimpleNamespace(source_watermark="monthly-revision-v1:" + "a" * 64,
                                 key=SimpleNamespace(schema_version="2.1"), frequency_products=(),
                                 item_count=0, monthly_activity=(), source_diagnostics={})
        inspection = SimpleNamespace(relational_snapshot=native)
        args = SimpleNamespace(approve=True, saved_io_full=False, contract_version="1",
                               company_id=4, evaluation_month="202610", stock_code=["00001"],
                               expected_checksum="b"*64, generation=1)
        repo = SimpleNamespace(inspect_generation=lambda *_args: inspection)
        with self.assertRaisesRegex(ValueError, "dependency-aware"):
            run_approval_workflow(args, repo)

    def test_decimal_fast_path_equivalent_at_boundaries(self):
        rng = random.Random(42)
        values = [None, pd.NA, float("nan"), Decimal("NaN"), "NaN", "Infinity", "abc", True,
                  Decimal("-0.000000"), Decimal("1.2345675"), " -2.0000015 ",
                  Decimal("9"*32 + ".999999"), Decimal("1E32"), Decimal("1E100"), 123]
        values += [Decimal(rng.randint(-10**14, 10**14)).scaleb(-6) for _ in range(500)]
        def outcome(fn, value, nullable):
            try:
                result = fn(value, field="test", nullable=nullable)
                return ("ok", str(result), result.as_tuple() if isinstance(result, Decimal) else None)
            except Exception as exc:
                return type(exc).__name__, str(exc)
        for precision in (6, 28, 96):
            with localcontext() as ctx:
                ctx.prec = precision
                for value in values:
                    for nullable in (False, True):
                        self.assertEqual(outcome(service._stream_decimal, value, nullable),
                                         outcome(old_decimal, value, nullable), repr(value))

    def test_complete_projection_unchanged_by_scalar_optimization(self):
        from tools.check_snapshot_product_statistics_extension import test_python_source2_projection_fixture
        test_python_source2_projection_fixture()
        with patch.object(service, "_stream_decimal", old_decimal):
            test_python_source2_projection_fixture()


def benchmark():
    values = [Decimal("123456.789012"), Decimal("10.000000"), Decimal("-1.000000")] * 100000
    result = {}
    for name, fn in (("legacy_ms", old_decimal), ("optimized_ms", service._stream_decimal)):
        started = time.perf_counter()
        for value in values:
            fn(value, field="benchmark")
        result[name] = round((time.perf_counter() - started) * 1000, 3)
    result["values"] = len(values)
    result["speedup"] = round(result["legacy_ms"] / result["optimized_ms"], 3)
    rows = 30000
    raw = pd.DataFrame({
        "outbound_date": ["20261101"] * rows, "vendor_code": ["V"] * rows,
        "outbound_seq": [str(i) for i in range(rows)], "product_code": ["00001"] * rows,
        "stock_code": ["00001"] * rows, "io_gcode": ["0012"] * rows, "io_tcode": ["500"] * rows,
        "outbound_quantity": [Decimal("1.000000")] * rows,
        "paid_quantity": [Decimal("1.000000")] * rows,
        "supply_amount": [Decimal("150.000000")] * rows,
    })
    def old_text(value):
        return "" if value is None or pd.isna(value) else str(value).strip()
    outputs = []
    for name in ("projection_legacy_ms", "projection_optimized_ms"):
        started = time.perf_counter()
        if name == "projection_legacy_ms":
            with patch.object(service, "_stream_decimal", old_decimal), patch.object(service, "_stream_text", old_text):
                projection = service._aggregate_product_statistics_event_chunks(
                    service._python_product_statistics_projection_chunks((raw,), basis_from="20260901"))
        else:
            projection = service._aggregate_product_statistics_event_chunks(
                service._python_product_statistics_projection_chunks((raw,), basis_from="20260901"))
        outputs.append(projection)
        result[name] = round((time.perf_counter() - started) * 1000, 3)
    assert outputs[0] == outputs[1], "full projection benchmark outputs differ"
    result["projection_rows"] = rows
    result["projection_result_exact"] = True
    result["projection_speedup"] = round(result["projection_legacy_ms"] / result["projection_optimized_ms"], 3)
    return result


if __name__ == "__main__":
    result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(RevisionTests))
    if result.wasSuccessful():
        print(json.dumps({"db_connections": 0, "benchmark": benchmark()}, sort_keys=True))
    sys.exit(0 if result.wasSuccessful() else 1)
