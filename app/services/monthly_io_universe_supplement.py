"""Add-only legacy Universe evidence without changing approved monthly Facts.

Only proven new members are read from ERP. Two finite observations detect drift;
this does not claim SNAPSHOT isolation or recover earlier transaction history.
"""
from __future__ import annotations

import calendar
import hashlib
import json
from dataclasses import replace

import pandas as pd

from app.services.dashboard_inventory_frequency_snapshot import SnapshotContractError
from app.services.monthly_io_components import (
    monthly_product_universe_sql, r110_facts, r110_historical_tail_sql,
    r110_monthly_base_sql, r110_monthly_price_sql, r120_facts_from_raw_chunks,
)
from app.services.monthly_io_revision import (
    RevisionScope, SnapshotRevisionContext, bootstrap_legacy, canonical,
    capture_stable, make_revision,
)

CONTRACT = "add_only_universe_supplement_v1"
MAX_MEMBERSHIP_CANDIDATES = 60000
MAX_MEMBERSHIP_PAYLOAD_BYTES = 1000000


def _pin_membership_sets(proof, excluded, current, existing, stored):
    """Persist proven zero-activity membership once per frozen hash in revision JSON."""
    sets = {}
    for month, row in existing.items():
        codes = tuple(sorted(current - excluded.get(month, set())))
        reference = next(s.materialization for s in stored if s.materialization.basis_month == month)
        checked = replace(reference, product_codes=codes)
        active = {f.product_code for f in reference.facts}
        if (len(codes) != row["product_count"]
                or checked.product_universe_fingerprint != row["product_universe_fingerprint"]
                or not active.issubset(codes)):
            raise SnapshotContractError("frozen membership archive differs from approved monthly identity")
        sets[checked.product_universe_fingerprint] = codes
    proof["membership_sets"] = sets
    return proof, excluded


def _single_extra_member(codes, expected_fingerprint, known_members):
    """Recover one unexplained added member only by the exact approved SHA256.

    This is a finite local proof, not a source query or a relaxed hash check.
    Anything beyond one extra member remains unresolved.
    """
    ordered = tuple(sorted(codes))
    # Work scales with unknown omission candidates, not already proven members.
    if sum(code not in known_members for code in ordered) > MAX_MEMBERSHIP_CANDIDATES:
        raise SnapshotContractError("membership recovery exceeds finite candidate budget")
    tokens, size = [], 2
    for code in ordered:
        token = json.dumps(code, ensure_ascii=True, separators=(",", ":")).encode()
        size += len(token) + bool(tokens)
        if size > MAX_MEMBERSHIP_PAYLOAD_BYTES:
            raise SnapshotContractError("membership recovery exceeds finite payload budget")
        tokens.append(token)
    body = b"[" + b",".join(tokens) + b"]"
    if len(body) > MAX_MEMBERSHIP_PAYLOAD_BYTES:
        raise SnapshotContractError("membership recovery exceeds finite payload budget")
    prefix = hashlib.sha256(b"[")
    offset = 1
    matches = []
    for index, (code, token) in enumerate(zip(ordered, tokens)):
        if code not in known_members:
            if index < len(ordered) - 1:
                candidate = prefix.copy()
                candidate.update(body[offset + len(token) + 1:])
            else:
                candidate = hashlib.sha256(body[:offset - 1] + b"]")
            if candidate.hexdigest() == expected_fingerprint:
                matches.append(code)
        prefix.update(token)
        if index < len(ordered) - 1:
            prefix.update(b",")
        offset += len(token) + 1
    if len(matches) != 1:
        raise SnapshotContractError("one-member recovery did not reproduce the approved Universe")
    return matches[0]


def is_supplement(state):
    value = json.loads(dict(state.inputs).get("source_contract", '{}'))
    return isinstance(value, dict) and value.get("kind") == CONTRACT


def membership(plan, io, stored, master, metadata=None, authorities=None):
    from tools.build_monthly_io_company import (
        _prove_approved_universe_membership, _verified_kst_day, _valid_yyyymmdd,
    )
    existing = {
        row.materialization.basis_month: {
            "product_count": len(row.materialization.product_codes),
            "product_universe_fingerprint": row.materialization.product_universe_fingerprint,
            "source_verified_at": row.source_verified_at,
        } for row in stored
    }
    if metadata is not None:
        for row in stored:
            pin = metadata[row.materialization.basis_month]
            if (pin["manifest_id"], pin["generation_no"], pin["checksum"]) != (
                row.manifest_id, row.generation_no, row.materialization.checksum):
                raise SnapshotContractError("approved Universe manifest changed")
        existing = metadata
    args = dict(company_id=plan.company_id, current_rows=master,
        profile_fingerprint=plan.profile_fingerprint,
        scope_fingerprint=io.fingerprint(plan.profile_fingerprint), stock_codes=plan.stock_codes,
    )
    gap = "product universe changed beyond proven new registrations; explicit rebuild required"
    try:
        proof, excluded = _prove_approved_universe_membership(**args, existing=existing)
    except ValueError as exc:
        if str(exc) != gap:
            raise
    else:
        current = {str(row.product_code).strip() for row in master.itertuples(index=False)}
        return _pin_membership_sets(proof, excluded, current, existing, stored)
    registration = {str(row.product_code).strip():str(row.product_add_date).strip()
                    for row in master.itertuples(index=False)}
    current = set(registration)
    proof = dict(changed_months=[], new_product_count=0, historical_source_select_count=0, month_proofs={})
    excluded = {}
    recovered = {}
    for month, row in sorted(existing.items()):
        archived = (authorities or {}).get(row["product_universe_fingerprint"])
        if archived is not None:
            from app.services.sql_server_monthly_io_repository import MonthlyIoMaterialization
            old = set(archived)
            checked = MonthlyIoMaterialization(plan.company_id, month, plan.profile_fingerprint,
                io.fingerprint(plan.profile_fingerprint), tuple(sorted(old)), plan.stock_codes, ())
            active = {f.product_code for s in stored if s.materialization.basis_month == month for f in s.materialization.facts}
            if (len(old) != len(archived) or len(old) != row["product_count"]
                    or checked.product_universe_fingerprint != row["product_universe_fingerprint"]
                    or not active.issubset(old)):
                raise SnapshotContractError("archived membership does not match approved monthly identity")
            if old - current:
                raise SnapshotContractError("UNIVERSE_REMOVALS_REQUIRE_SOURCE_REVISION: add-only supplement cannot discard prior members")
            added = current - old
            if added:
                excluded[month] = added
                proof["changed_months"].append(month)
            proof["month_proofs"][month] = dict(stored_product_count=len(old),
                reconstructed_product_count=len(old), stored_fingerprint=row["product_universe_fingerprint"],
                reconstructed_fingerprint=checked.product_universe_fingerprint, fingerprint_match=True,
                post_verification_candidate_count=len(added), verification_method="captured_revision_exact_sha256")
            continue
        try:
            part, missing = _prove_approved_universe_membership(**args, existing={month:row})
            proof["changed_months"].extend(part["changed_months"])
            proof["month_proofs"].update(part["month_proofs"])
            excluded.update(missing)
            continue
        except ValueError as exc:
            if str(exc) != gap:
                raise
        day = _verified_kst_day(row["source_verified_at"])
        late = {code for code, added in registration.items()
                if len(added)==8 and added.isdigit() and _valid_yyyymmdd(added) and added>day}
        candidate = tuple(sorted(current-late))
        if len(candidate) != row["product_count"] + 1:
            raise SnapshotContractError("membership difference is not one provable extra member")
        active = {f.product_code for s in stored if s.materialization.basis_month==month for f in s.materialization.facts}
        key = candidate, row["product_universe_fingerprint"]
        if key not in recovered:
            recovered[key] = _single_extra_member(candidate, key[1], active)
        code = recovered[key]
        old = set(candidate)-{code}
        if not active.issubset(old):
            raise SnapshotContractError("recovered Universe omits an approved active Fact product")
        from app.services.sql_server_monthly_io_repository import MonthlyIoMaterialization
        checked = MonthlyIoMaterialization(plan.company_id,month,plan.profile_fingerprint,
            io.fingerprint(plan.profile_fingerprint),tuple(sorted(old)),plan.stock_codes,())
        if (len(old)!=row["product_count"] or checked.product_universe_fingerprint!=key[1]):
            raise SnapshotContractError("recovered Universe identity differs")
        excluded[month] = late|{code}
        proof["changed_months"].append(month)
        proof["month_proofs"][month] = dict(stored_product_count=row["product_count"],
            reconstructed_product_count=len(old),stored_fingerprint=key[1],
            reconstructed_fingerprint=checked.product_universe_fingerprint,fingerprint_match=True,
            post_verification_candidate_count=len(excluded[month]),registration_late_count=len(late),
            preexisting_date_added_product=code,verification_method="single_extra_member_exact_sha256")
    proof["new_product_count"] = len(set().union(*excluded.values())) if excluded else 0
    return _pin_membership_sets(proof, excluded, current, existing, stored)


def approved_metadata(plan, io, stored, timeout):
    from app.services.monthly_io_revision_runtime import repositories
    monthly, _ = repositories(plan.company_id, timeout)
    return {row.materialization.basis_month: monthly.read_approved_manifest_for_scope(
        company_id=plan.company_id, basis_month=row.materialization.basis_month,
        profile_fingerprint=plan.profile_fingerprint,
        scope_fingerprint=io.fingerprint(plan.profile_fingerprint), stock_codes=plan.stock_codes,
    ) for row in stored}


def observe(plan, io, stored, *, timeout=120, membership_authorities=None, archive_membership=True):
    from tools.build_monthly_io_company import _query_decimal, _assert_exact_r120
    from app.services import dashboard_inventory_frequency_snapshot_service as s
    sql, binds = monthly_product_universe_sql(plan, include_add_date=True, include_attributes=True)
    master = _query_decimal(plan.company_id, sql, binds, timeout)
    # A loaded legacy Fact only infers active codes; zero-activity membership lives in the manifest hash.
    metadata = approved_metadata(plan, io, stored, timeout)
    proof, excluded = membership(plan, io, stored, master, metadata, membership_authorities)
    if not archive_membership:
        # Revalidate old revisions without retroactively changing their recorded format.
        proof.pop("membership_sets", None)
    products = tuple(sorted(
        (str(row.product_code).strip(), canonical({
            name: str(getattr(row, name)) for name in master.columns if name != "product_code"
        })) for row in master.itertuples(index=False)
    ))
    if len(dict(products)) != len(products):
        raise SnapshotContractError("duplicate current product authority")
    months = tuple(row.materialization.basis_month for row in stored)
    scope = RevisionScope(plan.company_id, plan.evaluation_month, plan.profile_fingerprint,
                          io.fingerprint(plan.profile_fingerprint), tuple(sorted(plan.stock_codes)), months)
    before = bootstrap_legacy(scope, stored, current_products=products)
    codes = tuple(sorted(set().union(*excluded.values()))) if excluded else ()
    supplement = []
    selects = 1
    if codes:
        last = months[-1]
        end = f"{last}{calendar.monthrange(int(last[:4]), int(last[4:]))[1]:02d}"
        historical = months[0]
        source_plan = replace(plan, basis_from=f"{historical}01", basis_to=end)
        # Bound batches avoid SQL Server's parameter ceiling; never one query per product/month.
        for start in range(0, len(codes), 400):
            batch = codes[start:start + 400]
            tail_sql, tail_binds = r110_historical_tail_sql(
                source_plan, io, historical_month=historical, product_codes=batch)
            tail = _query_decimal(plan.company_id, tail_sql, tail_binds, timeout)
            supplement.extend(r110_facts(pd.DataFrame(), tail))
            selects += 1
            if len(months) > 1:
                base_sql, base_binds = r110_monthly_base_sql(
                    source_plan, io, first_month=months[1], last_month=last, product_codes=batch)
                price_sql, price_binds = r110_monthly_price_sql(
                    source_plan, io, first_month=months[1], last_month=last, product_codes=batch)
                base = _query_decimal(plan.company_id, base_sql, base_binds, timeout)
                prices = _query_decimal(plan.company_id, price_sql, price_binds, timeout)
                supplement.extend(r110_facts(base, prices))
                selects += 2
            stream_sql, stream_binds = s.product_statistics_raw_event_stream_sql(
                source_plan, io_scope=io, include_original_supply=True,
                stream_from=source_plan.basis_from, product_codes=batch)
            projection = {}
            facts = r120_facts_from_raw_chunks(
                s._query_company_chunks(plan.company_id, stream_sql, stream_binds, timeout),
                plan=source_plan, io_scope=io, product_codes=set(batch), projection_result=projection)
            exact = _assert_exact_r120(facts, projection["result"], product_codes=set(batch))
            if exact["normal_monthly_mismatch_count"] or exact["return_product_mismatch_count"]:
                raise SnapshotContractError("supplement R120 projection mismatch")
            supplement.extend(facts)
            selects += 1
    # A product may have been absent only in some approved monthly Universes.
    selected = tuple(f for f in supplement if f.product_code in excluded.get(f.basis_month, set()))
    old_keys = {old.key() for old in before.facts}
    if any(f.key() in old_keys for f in selected):
        raise SnapshotContractError("supplement overlaps an approved Fact key")
    state = replace(before, facts=before.facts + selected, inputs=(
        ("source_contract", canonical({"kind": CONTRACT})),
        ("membership_proof", canonical(proof)),
        ("observation_policy", canonical({"policy": "two_finite_reads_not_snapshot_isolation"})),
    ))
    state.validate()
    return before, state, {"erp_source_select_count": selects, "new_product_count": len(codes),
                           "supplement_fact_count": len(selected),
                           "affected_months": sorted({f.basis_month for f in selected})}


class UniverseSupplementContext(SnapshotRevisionContext):
    """Fact reuse proof only; not a substitute for Snapshot's independent raw Exact."""

    def verified_metrics(self):
        self.verify_source()
        return dict(self.capture_source.metrics)


def context_from_state(plan, revision, state, *, monthly, timeout, revisions=None):
    from app.services.monthly_io_revision_runtime import base_loader, repositories
    from app.services.saved_io_scope import resolve_saved_io_scope
    io = resolve_saved_io_scope(plan.io_gu_codes, confirmed_trade_roles=True)
    pinned_proof = json.loads(dict(state.inputs)["membership_proof"])
    archived_fingerprints = {row["stored_fingerprint"] for row in pinned_proof["month_proofs"].values()
                             if row.get("verification_method") == "captured_revision_exact_sha256"}
    authorities = {}
    if archived_fingerprints:
        if revisions is None:
            _, revisions = repositories(plan.company_id, timeout)
        authorities = {key: codes for key, codes in revisions.product_memberships(
            revision.checksum, company_id=plan.company_id).items() if key in archived_fingerprints}
        if set(authorities) != archived_fingerprints:
            raise SnapshotContractError("pinned archived membership is unavailable")
    def fresh():
        stored = base_loader(monthly).verify(state.scope, state.base_pins)
        _, current, metrics = observe(plan, io, stored, timeout=timeout, membership_authorities=authorities,
                                      archive_membership="membership_sets" in pinned_proof)
        fresh.metrics = metrics
        return current
    ctx = UniverseSupplementContext(revision, state, fresh)
    ctx.verify_source()
    return ctx


def execute(plan, *, builder, apply, actor, timeout=120, event_callback=None):
    from app.services import dashboard_inventory_frequency_snapshot_service as s
    from app.services.monthly_io_revision_runtime import _read_bases, repositories, base_loader
    from app.services.saved_io_scope import resolve_saved_io_scope
    io = resolve_saved_io_scope(plan.io_gu_codes, confirmed_trade_roles=True)
    if io.unclassified_codes:
        raise SnapshotContractError("unclassified Saved IO")
    with s.frequency_snapshot_generation_guard(plan, key=s.selected_io_snapshot_key(plan, io)):
        monthly, revisions = repositories(plan.company_id, timeout)
        revisions.require_schema()
        stored = _read_bases(plan, io, monthly)
        if not stored or stored[-1].materialization.basis_month >= plan.basis_to[:6]:
            raise SnapshotContractError("supplement requires exactly one new final month")
        parent = revisions.latest_checksum(company_id=plan.company_id,
            profile_fingerprint=plan.profile_fingerprint, scope_fingerprint=io.fingerprint(plan.profile_fingerprint),
            stock_codes=plan.stock_codes)
        previous, authorities = None, None
        if parent:
            _, previous = revisions.load_state(parent, company_id=plan.company_id, load_bases=base_loader(monthly, stored))
            if not is_supplement(previous) or previous.trade_coverage != "aggregate_only":
                raise SnapshotContractError("supplement cannot replace a different revision capture policy")
            authorities = revisions.product_memberships(parent, company_id=plan.company_id)
        observations = []
        def read():
            before, state, metrics = observe(plan, io, stored, timeout=timeout, membership_authorities=authorities)
            observations.append((before, metrics))
            read.metrics = metrics
            return state
        state = capture_stable(read)
        before = previous or observations[0][0]
        revision = make_revision(before, state, parent_checksum=parent, legacy_membership_unknown=previous is None)
        if apply:
            revisions.save(revision, before=before, created_by=actor)
            revision, loaded = revisions.load_state(
                revision.checksum, company_id=plan.company_id,
                load_bases=base_loader(monthly, stored))
            if loaded.checksum != state.checksum:
                raise SnapshotContractError("stored supplement readback differs")
        ctx = UniverseSupplementContext(revision, state, read)
        result = builder(plan.company_id, plan.evaluation_month, apply=apply, plan_only=False,
                         timeout=timeout, created_by=actor, monthly_revision=ctx,
                         event_callback=event_callback)
        result["universe_supplement"] = {"checksum": revision.checksum,
            "effective_checksum": state.checksum, "observations": [m for _, m in observations],
            "old_approved_facts_changed": False, "historical_transaction_history_recovered": False}
        return result
