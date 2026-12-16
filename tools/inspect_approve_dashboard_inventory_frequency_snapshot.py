from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Mapping


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services.dashboard_inventory_frequency_snapshot import (  # noqa: E402
    ALGORITHM_VERSION,
    EXTENDED_ALGORITHM_VERSION,
    EXTENDED_SCHEMA_VERSION,
    PRODUCT_STATISTICS_ALGORITHM_VERSION,
    SAVED_IO_AVG_PURCHASE_ALGORITHM_VERSION,
    PRODUCT_STATISTICS_SCHEMA_VERSION,
    SCHEMA_VERSION,
    SNAPSHOT_TYPE,
    scope_fingerprint,
)
from app.services.sql_server_snapshot_repository import SqlServerSnapshotRepository  # noqa: E402
from app.services.ssai_analytics_target_resolver import connect_company_analytics_db  # noqa: E402
from app.services.ssai_snapshot_repository import SnapshotKey  # noqa: E402
from app.services.dashboard_inventory_frequency_snapshot_service import (  # noqa: E402
    build_frequency_snapshot_plan, require_unified_snapshot_algorithm,
    resolve_dashboard_profile_stock_scope, selected_io_snapshot_key,
)
from app.services.saved_io_scope import resolve_saved_io_scope  # noqa: E402


_GRADE_KEYS = ("A", "B", "C", "D", "E", "X")
_PARTITION_KEYS = (
    "normal_positive_accepted_row_count",
    "normal_positive_duplicate_row_count",
    "normal_positive_conflicting_row_count",
    "normal_positive_missing_key_row_count",
    "normal_positive_nonintegral_row_count",
    "normal_nonpositive_row_count",
    "return_positive_row_count",
    "return_nonpositive_row_count",
    "other_tcode_row_count",
)


def _parse_grade_counts(value: str, *, extended: bool) -> dict[str, int]:
    grade_keys = ("F", *_GRADE_KEYS) if extended else _GRADE_KEYS
    result: dict[str, int] = {}
    for item in str(value or "").split(","):
        key, separator, raw = item.strip().partition("=")
        if not separator or key not in grade_keys:
            raise ValueError("expected grade counts do not match the selected contract version")
        result[key] = int(raw)
    if tuple(sorted(result)) != tuple(sorted(grade_keys)) or any(value < 0 for value in result.values()):
        raise ValueError("expected grade counts must contain every grade for the selected contract version")
    return result


def _key(args: argparse.Namespace) -> SnapshotKey:
    scope_codes = tuple(sorted({str(code).strip() for code in args.stock_code if str(code).strip()}))
    contract_version = str(getattr(args, "contract_version", "1"))
    profile_fingerprint = str(getattr(args, "expected_profile_fingerprint", "") or "").strip().lower()
    if contract_version in {"2", "2.1"}:
        if len(profile_fingerprint) != 64 or any(char not in "0123456789abcdef" for char in profile_fingerprint):
            raise ValueError("--expected-profile-fingerprint must be a SHA-256 hex digest for contract v2/v2.1")
    elif profile_fingerprint:
        raise ValueError("--expected-profile-fingerprint is only valid for contract v2/v2.1")
    return SnapshotKey(
        company_id=str(args.company_id),
        snapshot_type=SNAPSHOT_TYPE,
        evaluation_month=str(args.evaluation_month),
        scope_fingerprint=scope_fingerprint(scope_codes),
        schema_version=(PRODUCT_STATISTICS_SCHEMA_VERSION if contract_version == "2.1" else EXTENDED_SCHEMA_VERSION if contract_version == "2" else SCHEMA_VERSION),
        algorithm_version=(SAVED_IO_AVG_PURCHASE_ALGORITHM_VERSION if getattr(args, "saved_io_full", False) else PRODUCT_STATISTICS_ALGORITHM_VERSION if contract_version == "2.1" else EXTENDED_ALGORITHM_VERSION if contract_version == "2" else ALGORITHM_VERSION),
        profile_fingerprint=profile_fingerprint,
    )


def _verify_expected(payload: Mapping[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    summary = dict(payload.get("summary") or {})
    diagnostics = dict(payload.get("source_diagnostics") or {})
    grade_counts = dict(summary.get("grade_counts") or {})
    grade_keys = ("F", *_GRADE_KEYS) if str(getattr(args, "contract_version", "1")) in {"2", "2.1"} else _GRADE_KEYS
    actual_grades = {key: int(grade_counts.get(key) or 0) for key in grade_keys}
    partition_total = sum(int(diagnostics.get(key) or 0) for key in _PARTITION_KEYS)
    checks = {
        "product_count": int(summary.get("product_count") or 0) == args.expected_product_count,
        "normal_event_count": int(summary.get("normal_event_count") or 0) == args.expected_normal_event_count,
        "grade_counts": actual_grades == args.expected_grade_counts,
        "grade_count_total": sum(actual_grades.values()) == int(summary.get("product_count") or 0),
        "source_partition_total": partition_total == args.expected_source_row_count,
        "source_row_count": int(diagnostics.get("source_row_count") or 0) == args.expected_source_row_count,
        "accepted_normal": (
            0 <= int(diagnostics.get("ignored_product_event_count") or 0)
            <= int(diagnostics.get("normal_positive_accepted_row_count") or 0)
            and int(diagnostics.get("normal_positive_accepted_row_count") or 0)
            - int(diagnostics.get("ignored_product_event_count") or 0)
            == int(summary.get("normal_event_count") or 0)
        ),
    }
    if not all(checks.values()):
        failed = ", ".join(key for key, value in checks.items() if not value)
        raise ValueError(f"approval expectation mismatch: {failed}")
    return {
        "product_count": summary.get("product_count"),
        "normal_event_count": summary.get("normal_event_count"),
        "grade_counts": actual_grades,
        "source_diagnostics": diagnostics,
        "checks": checks,
    }


def _inspection_authority(inspection: Any) -> Mapping[str, Any] | None:
    if isinstance(getattr(inspection, "payload", None), Mapping):
        return inspection.payload
    native = getattr(inspection, "relational_snapshot", None)
    if native is None:
        return None
    grade_keys = ("F", *_GRADE_KEYS) if getattr(native.key, "schema_version", "") in {EXTENDED_SCHEMA_VERSION, PRODUCT_STATISTICS_SCHEMA_VERSION} else _GRADE_KEYS
    grade_counts = {key: 0 for key in grade_keys}
    for row in native.frequency_products:
        grade = str(row.get("frequency_grade") or "")
        if grade in grade_counts:
            grade_counts[grade] += 1
    return {
        "summary": {
            "product_count": native.item_count,
            "normal_event_count": sum(int(row.get("occurrence_count") or 0) for row in native.monthly_activity),
            "grade_counts": grade_counts,
        },
        "source_diagnostics": native.source_diagnostics,
    }


def _output(inspection: Any, verification: Mapping[str, Any] | None) -> dict[str, Any]:
    return {
        "integrity_status": inspection.status,
        "manifest_status": inspection.manifest_status,
        "approval_status": inspection.approval_status,
        "manifest_id": inspection.manifest_id,
        "generation_no": inspection.generation_no,
        "checksum": inspection.checksum,
        "storage_checksum_verified": bool(inspection.payload),
        "contract_checksum_verified": bool(_inspection_authority(inspection)),
        "payload_size": inspection.payload_size,
        "representation": getattr(inspection, "representation", "legacy_json_v1"),
        "verification": verification or {},
        "reason": inspection.reason,
    }


def _stage(
    timings: dict[str, int],
    name: str,
    *,
    generation_no: int,
    checksum: str,
    action: Any,
) -> Any:
    print(
        f"[snapshot.approval] stage={name} phase=start generation_no={generation_no} checksum={checksum[:12]}",
        flush=True,
    )
    started = time.perf_counter()
    try:
        result = action()
    except Exception:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        timings[name] = elapsed_ms
        print(
            f"[snapshot.approval] stage={name} phase=error generation_no={generation_no} "
            f"checksum={checksum[:12]} elapsed_ms={elapsed_ms}",
            flush=True,
        )
        raise
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    timings[name] = elapsed_ms
    print(
        f"[snapshot.approval] stage={name} phase=complete generation_no={generation_no} "
        f"checksum={checksum[:12]} elapsed_ms={elapsed_ms}",
        flush=True,
    )
    return result


def run_approval_workflow(args: argparse.Namespace, repository: Any,
                          approval_committed: Any | None = None) -> dict[str, Any]:
    """Run the inspect/approve contract once; every external stage is timed and has no retry."""
    if args.approve:
        require_unified_snapshot_algorithm(args.evaluation_month, saved_io_full=bool(getattr(args, "saved_io_full", False)))
    key = _key(args)
    if getattr(args, "saved_io_full", False):
        if args.contract_version != "2.1":
            raise ValueError("verified Saved I/O approval requires contract 2.1")
        stored = resolve_dashboard_profile_stock_scope(company_id=args.company_id, manual_stock_codes=args.stock_code)
        plan = build_frequency_snapshot_plan(
            company_id=args.company_id, evaluation_month=args.evaluation_month,
            stock_codes=stored.stock_codes, product_group_codes=stored.product_group_codes,
            product_di_codes=stored.product_di_codes, product_class_codes=stored.product_class_codes,
            io_gu_codes=stored.io_gu_codes, stock_mode=stored.stock_mode,
        )
        io_scope = resolve_saved_io_scope(plan.io_gu_codes, confirmed_trade_roles=True)
        if io_scope.unclassified_codes:
            raise ValueError("saved I/O roles are unconfirmed: " + ", ".join(io_scope.unclassified_codes))
        if key != selected_io_snapshot_key(plan, io_scope):
            raise ValueError("Saved I/O approval key differs from the current company profile")
    expected_checksum = str(args.expected_checksum).strip().lower()
    timings: dict[str, int] = {}
    inspection = _stage(
        timings,
        "pre_approval_inspect_generation",
        generation_no=args.generation,
        checksum=expected_checksum,
        action=lambda: repository.inspect_generation(key, args.generation),
    )
    authority = _inspection_authority(inspection)
    native = getattr(inspection, "relational_snapshot", None)
    watermark = (getattr(native, "source_watermark", None)
                 or (authority or {}).get("source_watermark") or "")
    revision_proof = None
    aggregate_path = getattr(args, "aggregate_evidence", None)
    if any((aggregate_path, getattr(args, "expected_evidence_sha256", None),
            getattr(args, "expected_fixed_evaluation", None))) and not all((
            aggregate_path, getattr(args, "expected_evidence_sha256", None),
            getattr(args, "expected_fixed_evaluation", None), getattr(args, "saved_io_full", False),
            str(watermark).startswith("monthly-revision-v1:"))):
        raise ValueError("aggregate evidence requires both independent pins and a Saved IO revision generation")
    if str(watermark).startswith('monthly-close-v1:'):
        if not getattr(args,'saved_io_full',False):
            raise ValueError('common close Snapshot requires Saved IO dependency verification')
        from app.services.monthly_close_engine import inspect_close_snapshot
        revision_proof = _stage(timings,'common_close_fixed_source_exact',generation_no=args.generation,
            checksum=expected_checksum,action=lambda: inspect_close_snapshot(plan,watermark,expected_checksum,
                timeout=getattr(args,'timeout_seconds',120)))
    if str(watermark).startswith("monthly-revision-v1:") and not getattr(args,"saved_io_full",False):
        raise ValueError("revision-pinned Snapshot requires dependency-aware fresh Exact approval; legacy approval is blocked")
    if inspection.status == "corrupt" or authority is None:
        raise ValueError(f"snapshot inspection failed: {inspection.status}: {inspection.reason}")
    if inspection.checksum.lower() != expected_checksum:
        raise ValueError("expected checksum does not match inspected generation")
    replay_path = getattr(args, "profile_replay_evidence", None)
    if str(watermark).startswith("profile-replay-v1:") or replay_path:
        if not (str(watermark).startswith("profile-replay-v1:") and replay_path
                and native is not None and getattr(args, "saved_io_full", False)):
            raise ValueError("profile replay requires its pinned evidence and the Saved I/O approval contract")
        from app.services.monthly_close_profile_replay import inspect_profile_replay

        evidence = json.loads(replay_path.read_text(encoding="utf-8"))
        revision_proof = _stage(
            timings, "profile_replay_fixed_source_exact", generation_no=args.generation,
            checksum=expected_checksum, action=lambda: inspect_profile_replay(
                plan, native, evidence["pinned"], timeout=getattr(args, "timeout_seconds", 120)))
    if aggregate_path:
        from app.services.monthly_io_aggregate_approval import inspect_aggregate
        from app.services.sql_server_monthly_io_revision_repository import revision_pin

        revision_proof = _stage(timings, "aggregate_revision_fixed_source_exact",
            generation_no=args.generation, checksum=expected_checksum,
            action=lambda: inspect_aggregate(plan, revision_pin(watermark), expected_checksum,
                path=aggregate_path, evidence_sha=args.expected_evidence_sha256,
                fixed_checksum=args.expected_fixed_evaluation, timeout=args.timeout_seconds))
    elif str(watermark).startswith("monthly-revision-v1:"):
        from app.services.monthly_io_revision_runtime import fresh_exact, load_context
        from app.services.sql_server_monthly_io_revision_repository import revision_pin

        pin = revision_pin(watermark)
        context = load_context(plan,pin[0],timeout=getattr(args,"timeout_seconds",120))
        if context.state.checksum != pin[1]:
            raise ValueError("revision effective checksum differs from the Snapshot pin")
        revision_proof = _stage(timings,"revision_fresh_source_exact",generation_no=args.generation,
            checksum=expected_checksum,action=lambda: fresh_exact(plan,context,expected_checksum,
                timeout=getattr(args,"timeout_seconds",120),progress=lambda message: print("[snapshot.exact] "+message,flush=True)))
    verification = _stage(
        timings,
        "pre_approval_verification",
        generation_no=args.generation,
        checksum=inspection.checksum,
        action=lambda: _verify_expected(authority, args),
    )
    output = _output(inspection, verification)
    proof_output_key = "profile_replay_exact" if replay_path else "revision_exact"
    if revision_proof is not None:
        output[proof_output_key] = revision_proof
    preserved = None
    if args.preserve_generation:
        preserved = _stage(
            timings,
            "preserve_generation_inspect",
            generation_no=args.preserve_generation,
            checksum=expected_checksum,
            action=lambda: repository.inspect_generation(key, args.preserve_generation),
        )
        output["preserved_generation"] = {
            "generation_no": preserved.generation_no,
            "integrity_status": preserved.status,
            "manifest_status": preserved.manifest_status,
            "approval_status": preserved.approval_status,
            "checksum": preserved.checksum,
        }
    if not args.approve:
        output.update({"mode": "inspect", "approval": "not executed", "stage_elapsed_ms": timings})
        return output
    if inspection.status != "unapproved" or inspection.manifest_status != "draft" or inspection.approval_status != "pending":
        raise ValueError("only a draft/pending generation can be approved")
    if preserved is not None and (
        preserved.status != "unapproved"
        or preserved.manifest_status != "draft"
        or preserved.approval_status != "pending"
    ):
        raise ValueError("preserved generation must remain draft/pending before approval")
    _stage(
        timings,
        "approve_checked",
        generation_no=args.generation,
        checksum=expected_checksum,
        action=lambda: repository.approve_checked(
            key,
            args.generation,
            expected_checksum=args.expected_checksum,
            approved_by=args.approved_by,
            approval_reason=args.approval_reason,
            **({"saved_io_verified": True} if getattr(args, "saved_io_full", False) else {}),
            **({"revision_proof":revision_proof} if revision_proof is not None else {}),
        ),
    )
    if approval_committed is not None:
        approval_committed(inspection.manifest_id, inspection.checksum, dict(timings))
    post = _stage(
        timings,
        "post_approval_inspect_generation",
        generation_no=args.generation,
        checksum=expected_checksum,
        action=lambda: repository.inspect_generation(key, args.generation),
    )
    if (
        post.status != "ready"
        or post.manifest_status != "published"
        or post.approval_status != "approved"
        or post.generation_no != args.generation
        or post.checksum.lower() != expected_checksum
        or _inspection_authority(post) is None
    ):
        raise ValueError("post-approval inspection did not confirm the published generation")
    post_verification = _stage(
        timings,
        "post_approval_verification",
        generation_no=args.generation,
        checksum=post.checksum,
        action=lambda: _verify_expected(_inspection_authority(post) or {}, args),
    )
    preserved_after = None
    if args.preserve_generation:
        preserved_after = _stage(
            timings,
            "preserved_after_inspect_generation",
            generation_no=args.preserve_generation,
            checksum=expected_checksum,
            action=lambda: repository.inspect_generation(key, args.preserve_generation),
        )
        if (
            preserved_after.status != "unapproved"
            or preserved_after.manifest_status != "draft"
            or preserved_after.approval_status != "pending"
        ):
            raise ValueError("preserved generation changed during approval")
    final_output = _output(post, post_verification)
    if revision_proof is not None:
        final_output[proof_output_key] = revision_proof
    if preserved_after is not None:
        final_output["preserved_generation"] = {
            "generation_no": preserved_after.generation_no,
            "integrity_status": preserved_after.status,
            "manifest_status": preserved_after.manifest_status,
            "approval_status": preserved_after.approval_status,
            "checksum": preserved_after.checksum,
        }
    final_output.update(
        {
            "mode": "approve",
            "approval": "ready",
            "approved_generation": args.generation,
            "stage_elapsed_ms": timings,
        }
    )
    return final_output


def main() -> int:
    parser = argparse.ArgumentParser(description="Inspect and explicitly approve one Dashboard frequency snapshot generation")
    parser.add_argument("--company-id", required=True, type=int)
    parser.add_argument("--evaluation-month", required=True)
    parser.add_argument("--stock-code", action="append", required=True)
    parser.add_argument("--generation", required=True, type=int)
    parser.add_argument("--preserve-generation", type=int, default=0)
    parser.add_argument("--expected-checksum", required=True)
    parser.add_argument("--expected-product-count", required=True, type=int)
    parser.add_argument("--expected-normal-event-count", required=True, type=int)
    parser.add_argument("--expected-source-row-count", required=True, type=int)
    parser.add_argument("--expected-grade-counts", required=True)
    parser.add_argument("--contract-version", choices=("1", "2", "2.1"), required=True)
    parser.add_argument("--expected-profile-fingerprint", default="")
    parser.add_argument("--saved-io-full", action="store_true")
    parser.add_argument("--approve", action="store_true")
    parser.add_argument("--approved-by", default="")
    parser.add_argument("--approval-reason", default="")
    parser.add_argument("--timeout-seconds",type=int,default=120)
    parser.add_argument("--aggregate-evidence", type=Path, help="Verified aggregate close evidence (gzip JSON)")
    parser.add_argument("--profile-replay-evidence", type=Path, help="Pinned evidence JSON for a replay of an approved close")
    parser.add_argument("--expected-evidence-sha256", help="Evidence SHA-256 from the verified close handoff")
    parser.add_argument("--expected-fixed-evaluation", help="Independent business Exact checksum before diagnostic enrichment")
    args = parser.parse_args()
    from app.services.snapshot_operation_history import OperationEvent, record_event, utc_now
    from uuid import uuid4

    run_id = str(uuid4())
    started_at = utc_now()
    started = time.perf_counter()

    def committed_event(manifest_id: int, checksum: str, timings: dict[str, int]) -> None:
        record_event(OperationEvent(
            args.company_id, "approve_publish", "approval_committed", "stage_complete",
            run_id=run_id, started_at=started_at, finished_at=utc_now(),
            evaluation_month=args.evaluation_month, manifest_id=manifest_id,
            generation_no=args.generation, whole_checksum=checksum,
            approved_by=str(args.approved_by).strip(), approval_status="approved",
            details={"stage_timings_ms": timings},
        ))

    try:
        if args.company_id <= 0 or args.generation <= 0 or args.preserve_generation < 0:
            raise ValueError("company_id/generation must be positive and preserve_generation cannot be negative")
        args.expected_grade_counts = _parse_grade_counts(
            args.expected_grade_counts, extended=args.contract_version in {"2", "2.1"}
        )
        if args.approve and (not str(args.approved_by).strip() or not str(args.approval_reason).strip()):
            raise ValueError("--approved-by and --approval-reason are required with --approve")
        output = run_approval_workflow(
            args,
            SqlServerSnapshotRepository(
                reader_connection_factory=lambda: connect_company_analytics_db(args.company_id, "reader"),
                writer_connection_factory=lambda: connect_company_analytics_db(args.company_id, "writer"),
            ),
            approval_committed=committed_event if args.approve else None,
        )
        if output.get("integrity_status") == "ready" or (
                not args.approve and output.get("integrity_status") == "unapproved"):
            record_event(OperationEvent(
                args.company_id, "approve_publish" if args.approve else "inspect",
                "post_publish_verified" if args.approve else "exact_inspected", "succeeded",
                run_id=run_id, started_at=started_at, finished_at=utc_now(),
                evaluation_month=args.evaluation_month,
                manifest_id=output.get("manifest_id"), generation_no=args.generation,
                whole_checksum=output.get("checksum"),
                exact_status="pass", approval_status=output.get("approval_status"),
                approved_by=str(args.approved_by).strip() or None if args.approve else None,
                total_ms=round((time.perf_counter() - started) * 1000, 3),
                details={"stage_timings_ms": output.get("stage_elapsed_ms", {})},
            ))
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        record_event(OperationEvent(
            args.company_id, "approve_publish" if args.approve else "inspect",
            "workflow_failed", "failed", run_id=run_id, started_at=started_at,
            finished_at=utc_now(), evaluation_month=args.evaluation_month,
            generation_no=args.generation, error_code=type(exc).__name__,
            total_ms=round((time.perf_counter() - started) * 1000, 3),
        ))
        print(json.dumps({"ok": False, "error_type": type(exc).__name__, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
