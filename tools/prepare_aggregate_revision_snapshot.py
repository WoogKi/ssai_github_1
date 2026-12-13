"""Prepare a verified Saved IO aggregate revision draft. Never approve or publish."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services import dashboard_inventory_frequency_snapshot_service as snapshots
from app.services.monthly_io_aggregate_approval import prepare_candidate
from app.services.monthly_io_revision_runtime import company_plan
from app.services.saved_io_scope import resolve_saved_io_scope
from app.services.sql_server_snapshot_repository import SqlServerSnapshotRepository
from app.services.ssai_analytics_target_resolver import connect_company_analytics_db


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--company-id", type=int, required=True)
    parser.add_argument("--evaluation-month", required=True)
    parser.add_argument("--aggregate-evidence", type=Path, required=True)
    parser.add_argument("--expected-evidence-sha256", required=True)
    parser.add_argument("--expected-fixed-evaluation", required=True)
    parser.add_argument("--revision-checksum", required=True)
    parser.add_argument("--effective-checksum", required=True)
    parser.add_argument("--expected-checksum")
    parser.add_argument("--store-draft", action="store_true")
    parser.add_argument("--created-by")
    parser.add_argument("--timeout-seconds", type=int, default=120)
    args = parser.parse_args()
    if args.company_id < 1 or not 1 <= args.timeout_seconds <= 120:
        parser.error("positive company id and a 1..120s timeout required")
    if args.store_draft and not (args.expected_checksum and (args.created_by or "").strip()):
        parser.error("storing a draft requires --expected-checksum and --created-by")
    plan = company_plan(args.company_id, args.evaluation_month)
    io = resolve_saved_io_scope(plan.io_gu_codes, confirmed_trade_roles=True)
    key = snapshots.selected_io_snapshot_key(plan, io)
    with snapshots.frequency_snapshot_generation_guard(plan, key=key):
        native, dependency = prepare_candidate(plan, (args.revision_checksum, args.effective_checksum),
            path=args.aggregate_evidence, evidence_sha=args.expected_evidence_sha256,
            fixed_checksum=args.expected_fixed_evaluation, timeout=args.timeout_seconds)
        if native.key != key or (args.expected_checksum and native.checksum != args.expected_checksum):
            raise ValueError("prepared candidate identity differs")
        output = dict(checksum=native.checksum, input_checksum=dependency, items=native.item_count,
                      source_rows=native.source_diagnostics["source_row_count"], mode="inspect")
        if args.store_draft:
            def connect(role):
                return connect_company_analytics_db(args.company_id, role, timeout=args.timeout_seconds)
            repo = SqlServerSnapshotRepository(reader_connection_factory=lambda: connect("reader"),
                                               writer_connection_factory=lambda: connect("writer"))
            result = repo.publish_relational(native, created_by=args.created_by, saved_io_verified=True)
            read = repo.inspect_generation(key, result.generation_no)
            if (read.checksum != native.checksum or read.relational_snapshot is None
                    or read.status not in {"unapproved", "ready"}):
                raise ValueError("persisted generation could not be verified; do not approve")
            output.update(mode="store", manifest_id=read.manifest_id, generation_no=read.generation_no,
                          approval_status=read.approval_status)
    print(json.dumps(output))


if __name__ == "__main__":
    main()
