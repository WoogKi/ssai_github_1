"""Explicit, read-only composition. Neither a capture nor a publishable generation."""
from __future__ import annotations

import json
from dataclasses import dataclass, replace

from app.services.dashboard_inventory_frequency_snapshot import SnapshotContractError, completed_month_basis
from app.services.monthly_io_components import (
    MonthlyIoFact, compare_monthly_r120_projection, reconstruct_purchase_prices,
)
from app.services.monthly_io_revision import BasePin, RevisionScope, digest, require_transition
from app.services.monthly_io_revision_runtime import base_loader
from app.services.monthly_io_universe_supplement import is_supplement
from app.services.saved_io_scope import resolve_saved_io_scope
from app.services.sql_server_monthly_io_repository import MonthlyIoMaterialization

CORRECTION = "selective_monthly_fact_correction_v1"


@dataclass(frozen=True)
class EffectiveFacts:
    scope: RevisionScope
    pins: tuple[BasePin, ...]
    revision_checksum: str
    effective_checksum: str
    products: tuple[tuple[str, str], ...]
    facts: tuple[MonthlyIoFact, ...]
    publication: tuple[int, int, str] | None
    supplement_checksum: str | None = None

    @property
    def input_checksum(self):
        # The stored effective checksum alone does not bind an appended month.
        return digest([self.revision_checksum, self.effective_checksum, [vars(p) for p in self.pins],
                       self.supplement_checksum])

    def month(self, month):
        if month not in self.scope.months:
            raise SnapshotContractError("month outside effective pins")
        return tuple(f for f in self.facts if f.basis_month == month)

    def purchase_prices(self, plan):
        from app.services.dashboard_inventory_frequency_snapshot_service import _month_start_months_before
        io = resolve_saved_io_scope(plan.io_gu_codes, confirmed_trade_roles=True)
        _require_scope(plan, io, self.scope)
        start = _month_start_months_before(plan.basis_from, 3)[:6]
        if self.scope.months[0] >= start or self.scope.months[-1] != plan.basis_to[:6]:
            raise SnapshotContractError("effective price history incomplete")
        return reconstruct_purchase_prices(
            self.facts, three_month_from=plan.basis_from[:6], six_month_from=start,
            basis_month=plan.basis_to[:6], product_codes=tuple(p for p, _ in self.products),
        )

    def with_new_members(self, plan, supplement):
        """Preserve all historical members, including tombstones, when re-observing additions."""
        io = resolve_saved_io_scope(plan.io_gu_codes, confirmed_trade_roles=True)
        _require_scope(plan, io, self.scope)
        observed = supplement.state
        if (self.supplement_checksum or observed.trade_coverage != "aggregate_only"
                or not is_supplement(observed) or observed.scope != self.scope
                or observed.base_pins != self.pins):
            raise SnapshotContractError("supplement requires identical approved bases")
        supplement.require_plan(plan, io)
        supplement.verify_source()
        old = dict(self.products)
        current = dict(observed.products)
        if not old.keys() <= current.keys():
            raise SnapshotContractError("supplement cannot discard prior members")
        added = current.keys() - old.keys()
        if not added:
            return self
        # Never take the supplement's uncorrected copy of existing products.
        return replace(self, products=tuple(sorted({**current, **old}.items())),
                       facts=self.facts + tuple(f for f in observed.facts if f.product_code in added),
                       publication=None, supplement_checksum=observed.checksum)

    def check_projection(self, plan, projection, product_codes):
        io = resolve_saved_io_scope(plan.io_gu_codes, confirmed_trade_roles=True)
        _require_scope(plan, io, self.scope)
        codes = set(product_codes)
        if (not codes or not codes <= dict(self.products).keys()
                or plan.basis_from[:6] not in self.scope.months or plan.basis_to[:6] != self.scope.months[-1]):
            raise SnapshotContractError("evaluation outside effective universe or period")
        facts = tuple(f for f in self.facts if f.source_kind == "R120"
                      and f.product_code in codes and plan.basis_from[:6] <= f.basis_month <= plan.basis_to[:6])
        return compare_monthly_r120_projection(facts, projection, product_codes=codes)

    def evaluation_lifecycle(self, plan, lifecycle_df, projection, product_codes):
        """Join only after the independent active projection and full lifecycle agree.

        Keep distinct customers, days, paid quantities and sales prices in the
        original projection. They cannot be inferred from monthly BASE totals.
        """
        from app.services import dashboard_inventory_frequency_snapshot_service as service

        codes = tuple(str(code).strip() for code in lifecycle_df.product_code)
        if len(codes) != len(self.products) or set(codes) != dict(self.products).keys():
            raise SnapshotContractError("effective lifecycle membership mismatch")
        for field in ("current_stock_present", "basis_inbound_present"):
            if field not in lifecycle_df or not lifecycle_df[field].isin([0, 1]).all():
                raise SnapshotContractError("active product evidence incomplete")
        active, _ = service._select_snapshot_product_universe(lifecycle_df, projection[0])
        if sorted(product_codes) != active:
            raise SnapshotContractError("active product selection differs from independent source")
        report = self.check_projection(plan, projection, active)
        if report["normal_monthly_mismatch_count"] or report["return_product_mismatch_count"]:
            raise SnapshotContractError("effective R120 differs from independent source")
        prices = service._verify_revision_purchase_prices(self.purchase_prices(plan), lifecycle_df)
        result = lifecycle_df.copy()
        result["avg_purchase_unit_cost"] = None
        return service._overlay_monthly_purchase_prices(result, prices)


def _require_scope(plan, io, scope):
    basis = completed_month_basis(plan.evaluation_month)
    if ((plan.basis_from, plan.basis_to) != (basis.basis_from, basis.basis_to)
            or io.unclassified_codes or scope.company_id != plan.company_id
            or scope.evaluation_month != plan.evaluation_month
            or scope.profile_fingerprint != plan.profile_fingerprint
            or scope.scope_fingerprint != io.fingerprint(plan.profile_fingerprint)
            or scope.stock_codes != tuple(sorted(plan.stock_codes))):
        raise SnapshotContractError("effective revision company/period/profile/stock mismatch")


def _compose(plan, monthly, revisions, pin, approved_months, publication):
    from app.services.dashboard_inventory_frequency_snapshot_service import selected_io_snapshot_key
    io = resolve_saved_io_scope(plan.io_gu_codes, confirmed_trade_roles=True)
    if io.unclassified_codes or not pin or len(pin) != 2 or not all(pin):
        raise SnapshotContractError("explicit revision identity and classified IO required")
    if publication is not None:
        revisions.require_published_revision(selected_io_snapshot_key(plan, io), *publication, pin)
    pins = tuple(approved_months)
    loader = base_loader(monthly)
    revision, state = revisions.load_state(pin[0], company_id=plan.company_id, load_bases=loader)
    _require_scope(plan, io, state.scope)
    if (revision.checksum, state.checksum) != pin or revision.effective_checksum != state.checksum:
        raise SnapshotContractError("effective revision pin mismatch")
    contract = json.loads(dict(state.inputs).get("source_contract", "{}"))
    if state.trade_coverage != "aggregate_only" or not (is_supplement(state) or (
            contract.get("kind") == CORRECTION and contract.get("coverage") == state.trade_coverage
            and any((p.month, p.checksum) == (contract.get("month"), contract.get("base_checksum"))
                    for p in state.base_pins))):
        raise SnapshotContractError("unsupported aggregate revision contract")
    scope = replace(state.scope, months=tuple(p.month for p in pins))
    scope.validate()
    require_transition(state, scope, pins)
    facts = state.facts
    if pins != state.base_pins:
        # Empty-activity products cannot be reconstructed from BASE rows. Supplying
        # the entire proven membership forces SQL Reader count + SHA verification.
        last = pins[-1]
        codes = tuple(code for code, _ in state.products)
        ref = MonthlyIoMaterialization(scope.company_id, last.month, scope.profile_fingerprint,
                                       scope.scope_fingerprint, codes, scope.stock_codes, ())
        stored = monthly.read_generation(ref, last.generation_no)
        item = stored.materialization
        if (replace(item, facts=()) != ref or item.checksum != last.checksum
                or (stored.manifest_id, stored.generation_no) != (last.manifest_id, last.generation_no)
                or (stored.status, stored.approval_status) != ("published", "approved")):
            raise SnapshotContractError("adjacent approved month or membership mismatch")
        item.validate()
        facts += item.facts
    return EffectiveFacts(scope, pins, *pin, state.products, facts, publication)


def read_approved_effective(plan, monthly, revisions, *, pin, approved_months, publication):
    """Require an explicit (manifest, generation, checksum) with Exact approval."""
    if not publication or len(publication) != 3 or not all(publication):
        raise SnapshotContractError("published revision approval required")
    return _compose(plan, monthly, revisions, pin, approved_months, tuple(publication))


def preview_effective(plan, monthly, revisions, *, pin, approved_months):
    """Unapproved input for reconciliation only. No writer, watermark or runtime fallback."""
    return _compose(plan, monthly, revisions, pin, approved_months, None)
