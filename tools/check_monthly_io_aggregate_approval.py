"""DB-free aggregate approval evidence and negative gates."""
import gzip
import hashlib
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services import monthly_io_aggregate_approval as approval
from tools import check_monthly_io_effective as fixture
from tools import inspect_approve_dashboard_inventory_frequency_snapshot as workflow


class ApprovalTests(unittest.TestCase):
    def setUp(self):
        f = fixture.EffectiveTests()
        f.setUp()
        self.plan, self.v = f.plan, f.read()
        key = approval.service.selected_io_snapshot_key(f.plan, approval.resolve_saved_io_scope(
            f.plan.io_gu_codes, confirmed_trade_roles=True))
        self.kw = dict(company_id=4, evaluation_month="202612", monthly_rows=[], product_codes=["00001"],
            product_day_counts={}, product_customer_counts={}, first_normal_inbound_months={},
            outbound_paid_quantities={}, return_statistics={}, purchase_prices={"00001": dict(
            unit_price=None, basis_month=None, status="unavailable")}, sales_prices={}, stock_codes=["00001"],
            profile_fingerprint=key.profile_fingerprint, algorithm_version=key.algorithm_version,
            adjustment_only_products=[], profitability_unavailable_products=[],
            source_watermark="monthly-revision-v1:" + ":".join(f.pin), source_watermark_status="unverified")
        self.fixed = approval.contract.build_product_statistics_relational_snapshot_from_aggregates(**self.kw)
        self.leaf = ["202611", "00003", "00001", "590", 3, 1, 7, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0]
        self.ev = dict(format=approval.FORMAT, company=4, input_checksum=self.v.input_checksum,
            fixed_source_sha256="c"*64, fixed_source_utc="2026-12-13 01:00:00", observed_r120_utc="2026-12-13 01:15:00",
            approved_months=[vars(p) for p in self.v.pins], evaluation_inputs=self.kw, leaves=[self.leaf])

    def replay(self):
        return approval.replay(self.plan, self.v, self.ev, self.fixed.checksum, "a"*64)

    def test_positive_and_ignored(self):
        candidate = self.replay()
        self.assertNotEqual(candidate.checksum, self.fixed.checksum)
        self.assertEqual(candidate.frequency_products, self.fixed.frequency_products)
        self.assertEqual(candidate.source_diagnostics["normal_positive_duplicate_row_count"], 1)
        self.assertEqual(candidate.source_diagnostics["ignored_product_event_count"], 1)
        self.assertNotEqual(candidate.checksum, approval.replay(
            self.plan, self.v, self.ev, self.fixed.checksum, "b"*64).checksum)

    def test_wrong_company_pins_and_business(self):
        for field, value in [("company", 3), ("input_checksum", "f"*64), ("approved_months", [])]:
            with self.subTest(field=field), patch.dict(self.ev, {field:value}), self.assertRaises(approval.ERROR):
                self.replay()
        with patch.dict(self.kw, {"source_diagnostics": {}}), self.assertRaises(approval.ERROR):
            self.replay()
        with self.assertRaises(approval.ERROR):
            approval.replay(self.plan, self.v, self.ev, "1"*64, "a"*64)

    def test_missing_fractional_duplicate_and_conflicting_evidence(self):
        for idx, v in [(0, "202608"), (1, "00001"), (2, "00099"), (3, "690"),
                       (4, 2), (5, -1), (5, True), (5, None)]:
            leaf = list(self.leaf)
            leaf[idx] = v
            with self.subTest(idx=idx), patch.dict(self.ev, leaves=[leaf]), self.assertRaises(approval.ERROR):
                self.replay()
        for col in (11, 12, 13):
            leaf = list(self.leaf)
            leaf[10], leaf[col] = 0, 1
            with patch.dict(self.ev, leaves=[leaf]), self.assertRaises(approval.ERROR):
                self.replay()
        with patch.dict(self.ev, leaves=[self.leaf]*2), self.assertRaises(approval.ERROR):
            self.replay()

    def test_external_digest(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/"e.gz"
            blob = gzip.compress(b'{"company":4}')
            path.write_bytes(blob)
            self.assertEqual(approval.read_evidence(path, hashlib.sha256(blob).hexdigest()), {"company":4})
            with self.assertRaises(approval.ERROR):
                approval.read_evidence(path, "0"*64)

    def test_unbound_months_and_stale_revision(self):
        base = Mock()
        base.load_state.return_value = (Mock(), Mock(base_pins=()))
        with self.assertRaises(approval.ERROR):
            approval._BoundReplay(base, Mock(), self.v.pins).load_state("a"*64, company_id=4, load_bases=Mock())
        with patch.object(approval, "read_evidence", return_value=self.ev), patch.object(
                approval, "repositories", return_value=(Mock(), base)), self.assertRaisesRegex(approval.ERROR, "stale"):
            approval.prepare_candidate(self.plan, ("a"*64, "b"*64), path=None, evidence_sha="c"*64,
                                       fixed_checksum=self.fixed.checksum, timeout=120)

    def test_formal_workflow_and_postcheck(self):
        native = self.replay()
        key = native.key
        def inspection(approved):
            return SimpleNamespace(payload=None, relational_snapshot=native, reason="", payload_size=0,
                manifest_id=10, generation_no=2, checksum=native.checksum,
                status="ready" if approved else "unapproved",
                manifest_status="published" if approved else "draft",
                approval_status="approved" if approved else "pending")
        draft, published = inspection(False), inspection(True)
        stats = workflow._inspection_authority(draft)["summary"]
        args = SimpleNamespace(approve=True, company_id=4, evaluation_month="202612", stock_code=["00001"],
            contract_version="2.1", saved_io_full=True, expected_profile_fingerprint=key.profile_fingerprint,
            expected_checksum=native.checksum, aggregate_evidence="e.gz", expected_evidence_sha256="a"*64,
            expected_fixed_evaluation=self.fixed.checksum, timeout_seconds=120, generation=2,
            expected_grade_counts=stats["grade_counts"], expected_product_count=1, expected_normal_event_count=0,
            expected_source_row_count=3, preserve_generation=0, approved_by="test", approval_reason="fixture")
        repo = Mock()
        repo.inspect_generation.side_effect = [draft, draft, published]
        with patch.object(workflow, "resolve_dashboard_profile_stock_scope", return_value=self.plan), patch.object(
                approval, "prepare_candidate", side_effect=[approval.ERROR("stale"), (native, self.v.input_checksum)]):
            with self.assertRaises(approval.ERROR):
                workflow.run_approval_workflow(args, repo)
            repo.approve_checked.assert_not_called()
            result = workflow.run_approval_workflow(args, repo)
        repo.approve_checked.assert_called_once()
        self.assertEqual(result["approval_status"], "approved")
        self.assertEqual(repo.approve_checked.call_args.kwargs["revision_proof"]["exact_checksum"], native.checksum)

if __name__ == "__main__":
    unittest.main()
