"""DB-free regression for lock ownership, archived membership and inventory scope."""
from __future__ import annotations

import hashlib
import json
import socket
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.services import dashboard_inventory_frequency_snapshot_service as s  # noqa: E402
from app.services import monthly_io_universe_supplement as u  # noqa: E402
from app.services import product_inventory_service as inventory  # noqa: E402
from app.services.monthly_io_revision import (  # noqa: E402
    BasePin, RevisionScope, RevisionState, apply_revision, canonical, make_revision,
)
from app.services.saved_io_scope import resolve_saved_io_scope  # noqa: E402
from app.services.sql_server_monthly_io_repository import MonthlyIoMaterialization  # noqa: E402
from app.services.sql_server_monthly_io_revision_repository import (  # noqa: E402
    SqlServerMonthlyIoRevisionRepository, decode_revision, header,
)
from tools.check_current_stock_group_snapshot_performance import _source_frame, _assert_prepare_equal  # noqa: E402


def fingerprint(codes):
    return hashlib.sha256(json.dumps(sorted(codes), ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()


def state(codes):
    scope = RevisionScope(3, "202612", "a" * 64, "b" * 64, ("00001",), ("202610",))
    return RevisionState(scope, (BasePin("202610", 1, 1, "c" * 64),),
                         tuple((code, canonical({})) for code in codes), ())


class MemoryRevisions(SqlServerMonthlyIoRevisionRepository):
    def __init__(self, revisions):
        self.values = {r.checksum: r for r in revisions}

    def read(self, checksum, *, company_id):
        revision = self.values[checksum]
        return decode_revision(canonical(header(revision)),
            [(c.kind, c.key, c.before_checksum, c.after_json) for c in revision.changes], checksum)


class LockTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.plan = s.build_frequency_snapshot_plan(company_id=3, evaluation_month="202612", stock_codes=("00001",))
        self.key = s.frequency_snapshot_key(self.plan, product_statistics=True)
        self.path = s._generation_lock_path(self.plan, self.key, self.root)

    def inspect(self):
        return s.inspect_frequency_generation_lock(self.plan, key=self.key, lock_root=self.root)

    def write(self, value):
        self.path.write_text("ssai snapshot generation lock\n" + json.dumps(value) + "\n", encoding="utf-8")

    def test_normal_lifecycle_and_duplicate(self):
        with s.frequency_snapshot_generation_guard(self.plan, key=self.key, lock_root=self.root):
            first = self.inspect()
            self.assertEqual(first["owner"]["lock_version"], 2)
            self.assertFalse(first["recovery_candidate"])
            with self.assertRaises(s.SnapshotGenerationInProgressError):
                with s.frequency_snapshot_generation_guard(self.plan, key=self.key, lock_root=self.root):
                    pass
            s.update_generation_progress("source1_complete")
            self.assertEqual(self.inspect()["owner"]["stage"], "source1_complete")
            with s.frequency_snapshot_generation_guard(self.plan, key=self.key, lock_root=self.root, allow_owned_reentry=True):
                self.assertTrue(self.path.exists())
        self.assertFalse(self.path.exists())

    def test_exception_releases_only_owned_lock(self):
        with self.assertRaisesRegex(RuntimeError, "stop"):
            with s.frequency_snapshot_generation_guard(self.plan, key=self.key, lock_root=self.root):
                raise RuntimeError("stop")
        self.assertFalse(self.path.exists())

    def test_replaced_owner_is_not_removed(self):
        with s.frequency_snapshot_generation_guard(self.plan, key=self.key, lock_root=self.root):
            self.write({"token": "different-owner"})
        self.assertEqual(s._lock_metadata(self.path)["token"], "different-owner")

    def test_legacy_and_malformed_never_recoverable(self):
        for value in (b"ssai snapshot generation lock\n", b"ssai snapshot generation lock\n[]\n",
                      b"ssai snapshot generation lock\nnull\n", b"partial", b"\xff\x00"):
            with self.subTest(value=value):
                self.path.write_bytes(value)
                before = self.path.read_bytes()
                self.assertFalse(self.inspect()["recovery_candidate"])
                self.assertEqual(self.path.read_bytes(), before)

    def test_dead_owner_candidate_requires_host_and_identity(self):
        metadata = dict(lock_version=2, host=socket.gethostname(), pid=12345, process_start="123", token="t")
        self.write(metadata)
        with patch.object(s, "_generation_owner_status", return_value="not_running"):
            result = self.inspect()
            self.assertTrue(result["recovery_candidate"])
            self.assertTrue(self.path.exists())
            self.write({**metadata, "host": "other-host"})
            self.assertFalse(self.inspect()["recovery_candidate"])
        with patch.object(s, "_process_start_identity", return_value=None):
            self.assertEqual(s._generation_owner_status(True, "x"), "unknown")
            self.assertEqual(s._generation_owner_status(12345, None), "unknown")

    def test_unknown_owner_not_assumed_dead(self):
        self.write(dict(lock_version=2, host=socket.gethostname(), pid=12345, process_start="123", token="t"))
        with patch.object(s, "_generation_owner_status", return_value="unknown"):
            self.assertFalse(self.inspect()["recovery_candidate"])

    def test_pid_reuse_and_other_company(self):
        with patch.object(s, "_process_start_identity", return_value="new-start"):
            self.assertEqual(s._generation_owner_status(12345, "old-start"), "pid_reused")
        other = replace(self.plan, company_id=4)
        self.assertNotEqual(s._generation_lock_path(other, replace(self.key, company_id="4"), self.root), self.path)

    def test_abnormal_process_exit_preserves_evidence(self):
        code = """import os,sys,pyodbc
def blocked(*a,**k):raise RuntimeError('DB forbidden')
pyodbc.connect=blocked
from pathlib import Path
from app.services import dashboard_inventory_frequency_snapshot_service as s
p=s.build_frequency_snapshot_plan(company_id=3,evaluation_month='202612',stock_codes=('00001',))
with s.frequency_snapshot_generation_guard(p,key=s.frequency_snapshot_key(p,product_statistics=True),lock_root=Path(sys.argv[1])):
 s.update_generation_progress('interrupted-test')
 os._exit(23)
"""
        child = subprocess.run([sys.executable, "-c", code, str(self.root)], cwd=ROOT, capture_output=True, timeout=30)
        self.assertEqual(child.returncode, 23, child.stderr)
        first = self.path.read_bytes()
        result = self.inspect()
        self.assertEqual(result["owner"]["stage"], "interrupted-test")
        self.assertIn(result["owner_process_status"], ("not_running", "unknown"))
        self.assertEqual(first, self.path.read_bytes())

    def test_lock_status_official_cli_is_read_only(self):
        import contextlib
        import io
        from tools import generate_dashboard_inventory_frequency_snapshot as cli
        self.path.write_text("ssai snapshot generation lock\n", encoding="utf-8")
        resolved = SimpleNamespace(stock_codes=("00001",), product_group_codes=(), product_di_codes=(),
                                   product_class_codes=(), io_gu_codes=("001", "501"), stock_mode="real", scope_source="test")
        output = io.StringIO()
        with patch.object(sys, "argv", ["generator", "--company-id", "3", "--evaluation-month", "202612",
                                       "--dashboard-profile", "--saved-io-full", "--lock-status"]), \
             patch.object(cli, "resolve_dashboard_profile_stock_scope", return_value=resolved), \
             patch.object(s, "inspect_frequency_generation_lock", return_value=self.inspect()), \
             contextlib.redirect_stdout(output):
            self.assertEqual(cli.main(), 0)
        self.assertFalse(json.loads(output.getvalue())["generation_lock"]["recovery_candidate"])
        self.assertTrue(self.path.exists())


class MembershipTests(unittest.TestCase):
    def setUp(self):
        self.plan = s.build_frequency_snapshot_plan(company_id=3, evaluation_month="202612", stock_codes=("00001",), io_gu_codes=("001", "501"))
        self.io = resolve_saved_io_scope(self.plan.io_gu_codes, confirmed_trade_roles=True)
        old = MonthlyIoMaterialization(3, "202610", self.plan.profile_fingerprint,
            self.io.fingerprint(self.plan.profile_fingerprint), ("00001", "00002"), ("00001",), ())
        self.old = old
        self.stored = (SimpleNamespace(materialization=old, manifest_id=1, generation_no=1,
            status="published", approval_status="approved",
            source_verified_at=datetime(2026, 11, 1, tzinfo=timezone.utc)),)

    def master(self, codes):
        return pd.DataFrame([(code, "20200101") for code in codes], columns=["product_code", "product_add_date"])

    def test_revision_full_sets_survive_add_delete_classification(self):
        before = state(("00001", "00002"))
        first = replace(before, inputs=(("source_contract", canonical({"kind": u.CONTRACT})),))
        root = make_revision(before, first)
        added = replace(first, products=(*first.products, ("00003", canonical({"class": "A"}))))
        add = make_revision(first, added, parent_checksum=root.checksum)
        removed = replace(added, products=(("00001", canonical({"class": "B"})), ("00003", canonical({"class": "A"}))))
        last = make_revision(added, removed, parent_checksum=add.checksum)
        repo = MemoryRevisions((root, add, last))
        found = repo.product_memberships(last.checksum, company_id=3)
        for codes in (("00001", "00002"), ("00001", "00002", "00003"), ("00001", "00003")):
            self.assertEqual(found[fingerprint(codes)], codes)
        self.assertEqual(before.products, state(("00001", "00002")).products)
        with self.assertRaises(ValueError):
            repo.product_memberships(last.checksum, company_id=4)
        with self.assertRaises(ValueError):
            repo.product_memberships(last.checksum, company_id=3, max_depth=1)

    def test_verified_state_reuses_membership_without_second_chain_read(self):
        before = state(("00001",))
        root = make_revision(before, before)
        after = replace(before, products=(*before.products, ("00002", canonical({}))))
        child = make_revision(before, after, parent_checksum=root.checksum)
        repo = MemoryRevisions((root, child))
        with patch.object(repo, "read", wraps=repo.read) as reads:
            _, loaded = repo.load_state(child.checksum, company_id=3, load_bases=lambda *a: before)
            self.assertEqual(loaded.checksum, after.checksum)
            initial = reads.call_count
            memberships = repo.product_memberships(child.checksum, company_id=3)
            self.assertEqual(reads.call_count, initial)
            self.assertEqual(initial, 2)
            self.assertEqual(memberships[fingerprint(("00001", "00002"))], ("00001", "00002"))
            memberships.clear()
            self.assertTrue(repo.product_memberships(child.checksum, company_id=3))
            with self.assertRaises(ValueError):
                repo.product_memberships(child.checksum, company_id=3, max_depth=1)

    def test_archived_full_set_handles_multiple_old_date_additions(self):
        master = self.master(("00001", "00002", "00003", "00004"))
        with self.assertRaises(ValueError):
            u.membership(self.plan, self.io, self.stored, master)
        proof, missing = u.membership(self.plan, self.io, self.stored, master,
            authorities={self.old.product_universe_fingerprint: self.old.product_codes})
        self.assertEqual(missing, {"202610": {"00003", "00004"}})
        self.assertEqual(proof["month_proofs"]["202610"]["verification_method"], "captured_revision_exact_sha256")

    def test_frozen_zero_activity_sets_persist_once_and_reject_tampering(self):
        current_codes = ("00001", "00002", "00003", "00004")
        older = SimpleNamespace(**{**vars(self.stored[0]),
            "materialization": replace(self.old, basis_month="202609"), "manifest_id": 2})
        proof, _ = u.membership(self.plan, self.io, (*self.stored, older), self.master(current_codes),
            authorities={self.old.product_universe_fingerprint: self.old.product_codes})
        self.assertEqual(len(proof["membership_sets"]), 1)
        base = state(current_codes)
        after = replace(base, inputs=(("membership_proof", canonical(proof)),))
        revision = make_revision(base, after)
        repo = MemoryRevisions((revision,))
        self.assertEqual(repo.product_memberships(revision.checksum, company_id=3)[self.old.product_universe_fingerprint], self.old.product_codes)
        _, loaded = repo.load_state(revision.checksum, company_id=3, load_bases=lambda *a: base)
        self.assertEqual(loaded.checksum, after.checksum)
        self.assertIn(self.old.product_universe_fingerprint, repo.product_memberships(revision.checksum, company_id=3))
        bad_proof = {"membership_sets": {self.old.product_universe_fingerprint: ["00001", "00003"]}}
        bad = make_revision(base, replace(base, inputs=(("membership_proof", canonical(bad_proof)),)))
        with self.assertRaisesRegex(ValueError, "fingerprint"):
            MemoryRevisions((bad,)).product_memberships(bad.checksum, company_id=3)

    def test_legacy_revision_keeps_format_but_real_source_change_still_fails(self):
        from tools import build_monthly_io_company as builder
        master = self.master(("00001", "00002", "00003"))
        def query(*args):
            return master if "Rddbc040" in args[1] else pd.DataFrame()
        def stream(*args, **kwargs):
            kwargs["projection_result"]["result"] = ()
            return ()
        with patch.object(u, "approved_metadata", return_value=None), \
             patch.object(builder, "_query_decimal", side_effect=query), \
             patch.object(u, "r110_facts", return_value=()), \
             patch.object(u, "r120_facts_from_raw_chunks", side_effect=stream), \
             patch.object(builder, "_assert_exact_r120", return_value={"normal_monthly_mismatch_count": 0, "return_product_mismatch_count": 0}), \
             patch.object(s, "_query_company_chunks", return_value=()), \
             patch("app.services.monthly_io_revision_runtime.base_loader", return_value=SimpleNamespace(verify=lambda *a: self.stored)):
            before, legacy, _ = u.observe(self.plan, self.io, self.stored, archive_membership=False)
            proof = json.loads(dict(legacy.inputs)["membership_proof"])
            self.assertNotIn("membership_sets", proof)
            revision = make_revision(before, legacy)
            ctx = u.context_from_state(self.plan, revision, legacy, monthly=object(), timeout=120, revisions=object())
            ctx.verify_source()
            master.loc[master.product_code.eq("00003"), "product_add_date"] = "20200102"
            with self.assertRaises(ValueError):
                ctx.verify_source()

    def test_pinned_archive_revalidation_retains_provenance_method(self):
        proof, _ = u.membership(self.plan, self.io, self.stored, self.master(("00001", "00002", "00003", "00004")),
            authorities={self.old.product_universe_fingerprint: self.old.product_codes})
        current = replace(state(("00001", "00002", "00003", "00004")), inputs=(
            ("source_contract", canonical({"kind": u.CONTRACT})), ("membership_proof", canonical(proof))))
        revision = make_revision(replace(current, inputs=()), current)
        repo = SimpleNamespace(product_memberships=lambda *a, **k: {
            self.old.product_universe_fingerprint: self.old.product_codes, "0" * 64: ("extra",)})
        with patch("app.services.monthly_io_revision_runtime.base_loader", return_value=SimpleNamespace(verify=lambda *a: self.stored)), \
             patch.object(u, "observe", return_value=(current, current, {})) as observation:
            u.context_from_state(self.plan, revision, current, monthly=object(), timeout=120, revisions=repo)
            self.assertEqual(observation.call_args.kwargs["membership_authorities"], {
                self.old.product_universe_fingerprint: self.old.product_codes})
            self.assertTrue(observation.call_args.kwargs["archive_membership"])
        with self.assertRaisesRegex(ValueError, "unavailable"):
            u.context_from_state(self.plan, revision, current, monthly=object(), timeout=120,
                revisions=SimpleNamespace(product_memberships=lambda *a, **k: {}))

    def test_same_count_is_not_identity_and_removal_requires_full_revision(self):
        master = self.master(("00001", "00003"))
        with self.assertRaises(ValueError):
            u.membership(self.plan, self.io, self.stored, master)
        with self.assertRaisesRegex(ValueError, "UNIVERSE_REMOVALS_REQUIRE_SOURCE_REVISION"):
            u.membership(self.plan, self.io, self.stored, master,
                authorities={self.old.product_universe_fingerprint: self.old.product_codes})

    def test_corrupt_or_duplicate_archive_rejected(self):
        master = self.master(("00001", "00002", "00003", "00004"))
        for codes in (("00001", "00003"), ("00001", "00001")):
            with self.assertRaises(ValueError):
                u.membership(self.plan, self.io, self.stored, master,
                    authorities={self.old.product_universe_fingerprint: codes})

    def test_candidate_budget_not_total_universe_size(self):
        codes = tuple(f"{i:05d}" for i in range(60001))
        removed = codes[-1]
        self.assertEqual(u._single_extra_member(codes, fingerprint(codes[:-1]), set(codes[:-1])), removed)
        with self.assertRaisesRegex(ValueError, "candidate budget"):
            u._single_extra_member(codes, "a" * 64, set())
        with self.assertRaisesRegex(ValueError, "payload budget"):
            u._single_extra_member(("x" * 1000001,), "a" * 64, {"x" * 1000001})

    def test_product_before_image_not_bypassed(self):
        base = state(("00001",))
        root = make_revision(base, base)
        current = replace(base, products=(("00001", canonical({"changed": True})),))
        child = make_revision(base, current, parent_checksum=root.checksum)
        bad = replace(child, changes=(replace(child.changes[0], before_checksum="f" * 64),))
        with self.assertRaisesRegex(ValueError, "before-image"):
            MemoryRevisions((root, bad)).product_memberships(bad.checksum, company_id=3)

    def test_supplement_chain_continuation_without_rebuilding_old_fact(self):
        previous = replace(state(("00001",)), inputs=(("source_contract", canonical({"kind": u.CONTRACT})),))
        root_before = replace(previous, inputs=())
        root = make_revision(root_before, previous)
        scope = replace(previous.scope, evaluation_month="202701", months=("202610", "202611"))
        pins = (*previous.base_pins, BasePin("202611", 2, 1, "d" * 64))
        current = replace(previous, scope=scope, base_pins=pins)
        records = []
        repo = MemoryRevisions((root,))
        repo.require_schema = lambda: None
        repo.latest_checksum = lambda **k: root.checksum
        repo.load_state = lambda checksum, **k: (repo.values[checksum], previous if checksum == root.checksum else current)
        def save(revision, *, before, created_by):
            self.assertEqual(before.checksum, previous.checksum)
            self.assertEqual(revision.parent_checksum, root.checksum)
            self.assertEqual(apply_revision(before, revision, expected_parent=root.checksum).checksum, current.checksum)
            records.append(revision)
            repo.values[revision.checksum] = revision
            return revision.checksum
        repo.save = save
        plan = replace(self.plan, evaluation_month="202701", basis_to="20261231")
        def builder(*a, **k):
            ctx = k["monthly_revision"]
            self.assertEqual(ctx.state.base_pins, pins)
            ctx.verify_source()
            return {"ok": True}
        stored = (SimpleNamespace(materialization=SimpleNamespace(basis_month="202611")),)
        with patch("app.services.monthly_io_revision_runtime.repositories", return_value=(object(), repo)), \
             patch("app.services.monthly_io_revision_runtime._read_bases", return_value=stored), \
             patch("app.services.monthly_io_revision_runtime.base_loader", return_value=object()), \
             patch.object(u, "observe", return_value=(current, current, {})), \
             patch.object(s, "frequency_snapshot_generation_guard"):
            result = u.execute(plan, builder=builder, apply=True, actor="test")
        self.assertTrue(result["ok"])
        self.assertEqual(len(records), 1)


class InventoryScopeTests(unittest.TestCase):
    def test_daily_counts_zero_stock_when_in_its_source_universe(self):
        from app.services.dashboard_lite_facts import _attach_inventory_status_and_frequency
        from app.services.ssai_snapshot_repository import SnapshotReadResult
        rows = [{"product_code": "00001", "current_stock_qty": 0, "inventory_current_stock_present": True,
                 "evaluation_expected_demand_qty": 0, "evaluation_expected_demand_present": True}]
        result = _attach_inventory_status_and_frequency(rows,
            frequency_snapshot=SnapshotReadResult(status="ready", approval_status="approved"),
            frequency_rows=({"product_code": "00001", "frequency_grade": "A"},))
        self.assertEqual(result["summary"]["frequency_counts"]["A"], 1)
        self.assertEqual(len(rows), 1)

    def test_existing_zero_quantity_and_amount_policies(self):
        frame = pd.DataFrame({"physic_cd": ["00001", "00002", "00003"],
            "carry_qty": [0, 1, 0], "now_in_qty": [0, 0, 0], "now_out_qty": [0, 0, 0], "stock_qty": [0, 1, 0],
            "carry_amt": [0, 0, 5], "in_amt": [0, 0, 0], "out_amt": [0, 0, 0], "stock_amt": [0, 0, 5]})
        before = frame.copy(deep=True)
        current, ledger = {}, {}
        self.assertEqual(inventory._inventory_activity_mask(frame, include_amounts=False, perf=current).tolist(), [False, True, False])
        self.assertEqual(inventory._inventory_activity_mask(frame, include_amounts=True, perf=ledger).tolist(), [False, True, True])
        self.assertEqual(current["row_scope"]["zero_activity_products_excluded"], 2)
        self.assertEqual(ledger["row_scope"]["zero_activity_products_excluded"], 1)
        pd.testing.assert_frame_equal(frame, before)

    def test_real_grouping_matches_existing_oracle(self):
        source = _source_frame(12, 3)
        for current in (True, False):
            params = dict(date_from="20261201", date_to="20261206", stock_mode="real", group_basis="stock", current_stock_query=current)
            cfg = inventory._settings(params)
            _assert_prepare_equal(source, cfg, params)

    def test_34_32_and_191_190_are_possible_scope_differences_not_proof_of_live_cause(self):
        for snapshot_count, excluded in ((34, 2), (191, 1)):
            codes = [f"P{i:05d}" for i in range(snapshot_count)]
            frame = pd.DataFrame({"physic_cd": codes})
            for col in ("carry_qty", "now_in_qty", "now_out_qty", "stock_qty"):
                frame[col] = [0] * excluded + [1] * (snapshot_count - excluded)
            perf = {}
            mask = inventory._inventory_activity_mask(frame, include_amounts=False, perf=perf)
            self.assertEqual(int(mask.sum()), snapshot_count - excluded)
            self.assertEqual(perf["row_scope"]["zero_activity_products_excluded"], excluded)


if __name__ == "__main__":
    unittest.main()
