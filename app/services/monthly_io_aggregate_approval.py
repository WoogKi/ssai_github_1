"""Replay a pinned aggregate evaluation and its independently observed R120 evidence.

The two expected hashes must come from the close operator's verified handoff,
not from the JSON being inspected. No ERP access, publication or implicit "latest".
"""
from __future__ import annotations

import gzip
import hashlib
import json
import re
from collections import Counter
from dataclasses import replace
from datetime import datetime
from decimal import Decimal

from app.services import dashboard_inventory_frequency_snapshot as contract
from app.services import dashboard_inventory_frequency_snapshot_service as service
from app.services.monthly_io_effective import preview_effective
from app.services.monthly_io_revision import ApprovedMonthReplay, BasePin, digest
from app.services.monthly_io_revision_runtime import repositories
from app.services.monthly_io_universe_supplement import is_supplement
from app.services.saved_io_scope import resolve_saved_io_scope

ERROR = contract.SnapshotContractError
FORMAT = "aggregate_revision_approval_v1"
_INPUTS = frozenset("""
company_id evaluation_month monthly_rows product_codes product_day_counts product_customer_counts
first_normal_inbound_months outbound_paid_quantities return_statistics purchase_prices sales_prices
stock_codes profile_fingerprint algorithm_version adjustment_only_products profitability_unavailable_products
source_watermark source_watermark_status
""".split())


def _hash(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
        raise ERROR("expected independently pinned SHA-256")
    return value


def read_evidence(path, expected_sha256):
    _hash(expected_sha256)
    with open(path, "rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected_sha256:
            raise ERROR("aggregate evidence file differs from the verified handoff")
        stream.seek(0)
        with gzip.GzipFile(fileobj=stream) as archive:
            raw = archive.read(128 * 1024 * 1024 + 1)
    if len(raw) > 128 * 1024 * 1024:
        raise ERROR("aggregate evidence exceeds supported size")
    return json.loads(raw)


def _count(value):
    if type(value) is not int or value < 0:
        raise ERROR("missing or invalid measured source count")
    return value


def measured_diagnostics(plan, view, leaves, active):
    # One leaf per month/product/warehouse/role. Duplicate counts are SQL
    # exact-key duplicates, not the difference between source and accepted.
    fields = contract.RELATIONAL_PARTITION_FIELDS
    members = dict(view.products)
    facts = {(f.basis_month, f.product_code, f.stock_code, f.io_code): f for f in view.facts
             if f.source_kind == "R120" and f.row_kind == "BASE"
             and plan.basis_from[:6] <= f.basis_month <= plan.basis_to[:6]}
    seen = set()
    totals = Counter()
    ignored = 0
    io = resolve_saved_io_scope(plan.io_gu_codes, confirmed_trade_roles=True)
    for month, code, stock, role, n, accepted, qty, returns, rq, ra, *residual in leaves:
        key = month, code, stock, role
        if (key in seen or not plan.basis_from[:6] <= month <= plan.basis_to[:6]
                or (plan.stock_codes and stock not in plan.stock_codes)):
            raise ERROR("duplicate or out-of-scope diagnostic leaf")
        seen.add(key)
        counts = tuple(map(_count, (accepted, *residual)))
        if len(counts) != len(fields) or sum(counts) != _count(n) or not n:
            raise ERROR("source partition does not reconcile")
        if any(counts[2:5]):
            raise ERROR("conflicting, incomplete or fractional positive source events")
        if role in io.outbound_codes:
            if any(counts[6:]) or returns or Decimal(rq) or Decimal(ra):
                raise ERROR("return or unclassified evidence on a normal movement")
        elif role in io.outbound_return_codes:
            if any(counts[:6]) or counts[8] or returns > counts[7]:
                raise ERROR("normal movement or invalid return evidence on a return role")
        else:
            raise ERROR("unconfirmed movement role in Saved IO evidence")
        if code in members:
            fact = facts.pop(key, None)
            if fact is None or (n, accepted, Decimal(qty), _count(returns), Decimal(rq), Decimal(ra)) != (
                    fact.source_row_count, fact.normal_event_count, fact.normal_event_quantity,
                    fact.return_event_count, fact.return_quantity, fact.return_supply_amount):
                raise ERROR("measured source and pinned effective Fact differ")
        if code not in active:
            ignored += accepted
        totals.update(dict(zip(fields, counts)))
    if facts:
        raise ERROR("source evidence missing effective Fact leaves")
    # The common gate above rejects every conflicting mapping. Only then
    # is a zero conflicting event count entailed by the observed rows.
    return {**{f: totals[f] for f in fields}, "source_row_count": sum(totals.values()),
            "normal_positive_row_count": sum(totals[f] for f in fields[:5]),
            "distinct_normal_event_count": totals[fields[0]], "conflicting_event_count": totals[fields[2]],
            "ignored_product_event_count": ignored, "diagnostic_contract_version": 2}


def replay(plan, view, evidence, fixed_checksum, evidence_sha):
    _hash(fixed_checksum)
    _hash(evidence_sha)
    _hash(evidence.get("fixed_source_sha256"))
    try:
        fixed_at = datetime.fromisoformat(evidence["fixed_source_utc"])
        observed_at = datetime.fromisoformat(evidence["observed_r120_utc"])
        if observed_at < fixed_at:
            raise ValueError
    except (KeyError, TypeError, ValueError) as exc:
        raise ERROR("fixed and supplemental SQL evidence require ordered UTC observation times") from exc
    io = resolve_saved_io_scope(plan.io_gu_codes, confirmed_trade_roles=True)
    kw = evidence["evaluation_inputs"]
    if (evidence["format"] != FORMAT or evidence["company"] != plan.company_id
            or evidence["input_checksum"] != view.input_checksum
            or evidence["approved_months"] != [vars(p) for p in view.pins]
            or set(kw) != _INPUTS or view.supplement_checksum
            or kw["source_watermark"] != f"monthly-revision-v1:{view.revision_checksum}:{view.effective_checksum}"):
        raise ERROR("aggregate approval evidence identity mismatch")
    fixed = contract.build_product_statistics_relational_snapshot_from_aggregates(**kw)
    if fixed.key != service.selected_io_snapshot_key(plan, io) or fixed.checksum != fixed_checksum:
        raise ERROR("independent fixed evaluation Exact differs")
    active = set(kw["product_codes"])
    projection = (kw["monthly_rows"], None, kw["product_day_counts"], kw["product_customer_counts"],
                  kw["outbound_paid_quantities"], kw["return_statistics"], kw["sales_prices"])
    check = view.check_projection(plan, projection, active)
    if check["normal_monthly_mismatch_count"] or check["return_product_mismatch_count"]:
        raise ERROR("aggregate approval R120 projection differs")
    prices = view.purchase_prices(plan)
    for code in active:
        observed = kw["purchase_prices"][code]
        pinned = prices.get(code, {})
        left, right = observed["unit_price"], pinned.get("unit_price")
        if ((left is None) != (right is None) or (left is not None and Decimal(str(left)) != right)
                or observed["basis_month"] != pinned.get("basis_month")):
            raise ERROR("independent evaluation purchase price differs from effective Fact")
    diagnostics = measured_diagnostics(plan, view, evidence["leaves"], active)
    if (sum(row["occurrence_count"] for row in fixed.monthly_activity)
            != diagnostics["normal_positive_accepted_row_count"] - diagnostics["ignored_product_event_count"]):
        raise ERROR("aggregate approval accepted event total differs")
    candidate = contract.build_product_statistics_relational_snapshot_from_aggregates(**kw, source_diagnostics=diagnostics)
    if candidate.frequency_products != fixed.frequency_products or candidate.monthly_activity != fixed.monthly_activity:
        raise ERROR("aggregate approval changed independently verified business results")
    # Bind the evidence itself (including the acquisition epoch), all approved
    # month pins and the independent evaluation to the normal relational checksum.
    fingerprint = digest([FORMAT, candidate.source_fingerprint, view.input_checksum, fixed_checksum, evidence_sha])
    values = {k: v for k, v in vars(candidate).items() if k != "checksum"}
    values["source_fingerprint"] = fingerprint
    candidate = replace(candidate, source_fingerprint=fingerprint,
                        checksum=contract.calculate_relational_frequency_checksum(**values))
    contract.validate_relational_frequency_snapshot(candidate)
    return candidate


class _BoundReplay(ApprovedMonthReplay):
    def __init__(self, revisions, monthly, pins):
        super().__init__(revisions, monthly)
        self.pins = pins

    def load_state(self, *args, **kwargs):
        node, state = super().load_state(*args, **kwargs)
        if state.base_pins != self.pins or is_supplement(state):
            raise ERROR("aggregate correction and complete ledger-bound approved months required")
        return node, state


def prepare_candidate(plan, pin, *, path, evidence_sha, fixed_checksum, timeout):
    evidence = read_evidence(path, evidence_sha)
    pins = tuple(BasePin(**row) for row in evidence["approved_months"])
    monthly, revisions = repositories(plan.company_id, timeout)
    revisions.require_schema()
    io = resolve_saved_io_scope(plan.io_gu_codes, confirmed_trade_roles=True)
    if revisions.latest_checksum(company_id=plan.company_id, profile_fingerprint=plan.profile_fingerprint,
            scope_fingerprint=io.fingerprint(plan.profile_fingerprint), stock_codes=tuple(sorted(plan.stock_codes))) != pin[0]:
        raise ERROR("stale aggregate revision; no automatic rebase")
    view = preview_effective(plan, monthly, _BoundReplay(revisions, monthly, pins), pin=pin, approved_months=pins)
    return replay(plan, view, evidence, fixed_checksum, evidence_sha), view.input_checksum


def inspect_aggregate(plan, pin, expected_checksum, *, path, evidence_sha, fixed_checksum, timeout):
    candidate, input_checksum = prepare_candidate(plan, pin, path=path, evidence_sha=evidence_sha,
        fixed_checksum=fixed_checksum, timeout=timeout)
    if candidate.checksum != expected_checksum:
        raise ERROR("aggregate replay differs from stored generation")
    return dict(revision_checksum=pin[0], effective_checksum=pin[1], exact_checksum=candidate.checksum,
                input_checksum=input_checksum, source_version_exact="PASS", evidence_sha256=evidence_sha,
                independent_fixed_checksum=fixed_checksum)
