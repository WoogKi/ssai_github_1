"""Append-only corrections to immutable monthly evidence (no DB side effects)."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, fields, replace
from decimal import Decimal
from functools import cached_property
from typing import Any, Callable, Iterable, Mapping

from app.services.dashboard_inventory_frequency_snapshot import SnapshotContractError
from app.services.monthly_io_components import (
    QUALIFYING_DATE_COLUMNS, MonthlyIoFact, fact_payload as _fact_payload, whole_checksum,
)


CONTRACT = "monthly_io_revision_v1"
DECIMAL_FIELDS = frozenset(
    field.name for field in fields(MonthlyIoFact)
    if isinstance(field.default, Decimal) or field.name == "bucket_unit_price"
)


def canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"),
                      allow_nan=False)


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def fact_payload(fact: MonthlyIoFact) -> dict[str, Any]:
    return _fact_payload(fact)


def fact_from_payload(payload: Mapping[str, Any]) -> MonthlyIoFact:
    full = {field.name for field in fields(MonthlyIoFact)}
    keys = set(payload)
    if keys != full - set(QUALIFYING_DATE_COLUMNS) and (
            keys != full or any(payload[key] is None for key in QUALIFYING_DATE_COLUMNS)):
        raise SnapshotContractError("revision fact fields mismatch")
    values = dict(payload)
    for key in DECIMAL_FIELDS:
        value = values[key]
        if not isinstance(value, str):
            raise SnapshotContractError("revision decimals must be lossless strings")
        number = Decimal(value)
        if not number.is_finite():
            raise SnapshotContractError("revision decimal must be finite")
        values[key] = number
    return MonthlyIoFact(**values)


def fact_key(fact: MonthlyIoFact) -> str:
    # Decimal-equivalent bucket keys must not become two logical rows.
    parts = list(fact.key())
    parts[6] = format(fact.bucket_unit_price, "f").rstrip("0").rstrip(".") if \
        "." in format(fact.bucket_unit_price, "f") else format(fact.bucket_unit_price, "f")
    if parts[6] in {"-0", ""}:
        parts[6] = "0"
    return canonical(parts)


@dataclass(frozen=True)
class RevisionScope:
    company_id: int
    evaluation_month: str
    profile_fingerprint: str
    scope_fingerprint: str
    stock_codes: tuple[str, ...]
    months: tuple[str, ...]

    def validate(self) -> None:
        from datetime import date
        if not isinstance(self.months, tuple) or not isinstance(self.stock_codes, tuple):
            raise SnapshotContractError("revision scope must be immutable")
        if (type(self.company_id) is not int or self.company_id <= 0 or not self.stock_codes
                or tuple(sorted(set(self.stock_codes))) != self.stock_codes):
            raise SnapshotContractError("revision company/stock scope invalid")
        for value in (self.profile_fingerprint, self.scope_fingerprint):
            if len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
                raise SnapshotContractError("revision scope fingerprint invalid")
        for month in (*self.months, self.evaluation_month):
            try:
                if len(month) != 6 or not month.isascii() or not month.isdigit():
                    raise ValueError
                date(int(month[:4]), int(month[4:]), 1)
            except (ValueError, TypeError) as exc:
                raise SnapshotContractError("revision month invalid") from exc
        if not self.months or tuple(sorted(set(self.months))) != self.months:
            raise SnapshotContractError("revision months must be ordered and unique")
        indices = tuple(int(month[:4]) * 12 + int(month[4:]) for month in self.months)
        if indices != tuple(range(indices[0], indices[0] + len(indices))):
            raise SnapshotContractError("revision approved months are not continuous")
        if self.months[-1] >= self.evaluation_month:
            raise SnapshotContractError("revision includes an open evaluation month")


@dataclass(frozen=True)
class BasePin:
    month: str
    manifest_id: int
    generation_no: int
    checksum: str


@dataclass(frozen=True)
class Evidence:
    """Stable ERP primary-key identity + semantic payload, not an invented row number."""

    source: str
    identity: str
    product_code: str
    month: str
    payload_json: str

    def validate(self, scope: RevisionScope, *, tracked: bool = False) -> None:
        if (self.source not in {"R110", "R120"} or not self.identity
                or not self.product_code or len(self.month) != 6 or not self.month.isdigit()
                or not tracked and self.month >= scope.evaluation_month):
            raise SnapshotContractError("revision trade identity/scope invalid")
        if canonical(json.loads(self.payload_json)) != self.payload_json:
            raise SnapshotContractError("revision trade payload is not canonical")


@dataclass(frozen=True)
class RevisionState:
    scope: RevisionScope
    base_pins: tuple[BasePin, ...]
    # Product membership contains all profile products, including zero-activity rows.
    products: tuple[tuple[str, str], ...]
    facts: tuple[MonthlyIoFact, ...]
    trades: tuple[Evidence, ...] = ()
    trade_coverage: str = "aggregate_only"
    inputs: tuple[tuple[str, str], ...] = ()
    # Transient resolver, never evidence: the extension's approved pin and
    # resulting full state are both covered by the revision checksum.
    approved_month_reader: Any = field(default=None, repr=False, compare=False)

    def records(self) -> dict[tuple[str, str], str]:
        result: dict[tuple[str, str], str] = {}

        def put(kind: str, key: str, value: str) -> None:
            if (kind, key) in result:
                raise SnapshotContractError("revision contains duplicate logical keys")
            result[kind, key] = value

        for code, attributes in self.products:
            if not code or code != code.strip() or canonical(json.loads(attributes)) != attributes:
                raise SnapshotContractError("revision product authority invalid")
            put("product", code, attributes)
        codes = {code for code, _ in self.products}
        for fact in self.facts:
            if (fact.product_code not in codes or fact.basis_month not in self.scope.months
                    or fact.source_kind not in {"R110", "R120"}
                    or fact.row_kind not in ({"BASE", "PRICE_BUCKET", "PRICE_TAIL"}
                                           if fact.source_kind == "R110" else {"BASE"})
                    or fact.row_kind == "BASE" and fact.stock_code not in self.scope.stock_codes):
                raise SnapshotContractError("revision fact escapes authority")
            fact_from_payload(fact_payload(fact))
            for field in ("source_row_count", "normal_event_count", "return_event_count",
                          "eligible_price_row_count"):
                value = getattr(fact, field)
                if type(value) is not int or value < 0:
                    raise SnapshotContractError("revision fact count invalid")
            put("fact", fact_key(fact), canonical(fact_payload(fact)))
        for trade in self.trades:
            trade.validate(self.scope, tracked=self.trade_coverage == "change_tracking")
            context_only = json.loads(trade.payload_json).get("context_only", False)
            if trade.product_code not in codes and not (context_only and (
                    trade.source == "R120" or self.trade_coverage == "change_tracking")):
                raise SnapshotContractError("revision trade escapes product authority")
            put("trade", canonical([trade.source, trade.identity]), canonical(vars(trade)))
        for key, value in self.inputs:
            if not key or canonical(json.loads(value)) != value:
                raise SnapshotContractError("revision input is not canonical")
            put("input", key, value)
        return result

    def validate(self) -> None:
        self.scope.validate()
        if (any(not isinstance(value, tuple) for value in (
                self.products, self.facts, self.trades, self.base_pins, self.inputs))
                or any(not isinstance(row, tuple) or len(row) != 2
                       or any(not isinstance(value, str) for value in row) for row in self.products)):
            raise SnapshotContractError("revision state must be immutable")
        if (tuple(pin.month for pin in self.base_pins) != self.scope.months
                or any(pin.manifest_id <= 0 or pin.generation_no <= 0 or len(pin.checksum) != 64
                       or any(char not in "0123456789abcdef" for char in pin.checksum)
                       for pin in self.base_pins)):
            raise SnapshotContractError("revision approved base pins are incomplete")
        if self.trade_coverage not in {"aggregate_only", "complete", "snapshot_window", "change_tracking"}:
            raise SnapshotContractError("revision trade coverage invalid")
        if self.trade_coverage == "aggregate_only" and self.trades:
            raise SnapshotContractError("partial trade evidence cannot be labelled complete")
        self.records()
        whole_checksum(self.facts)

    @cached_property
    def checksum(self) -> str:
        self.validate()
        return digest({"contract": CONTRACT, "scope": vars(self.scope),
                       "bases": [vars(pin) for pin in self.base_pins],
                       "trade_coverage": self.trade_coverage,
                       "records": [(kind, key, value) for (kind, key), value in sorted(self.records().items())]})


@dataclass(frozen=True)
class Change:
    kind: str
    key: str
    before_checksum: str | None
    after_json: str | None


@dataclass(frozen=True)
class Revision:
    scope: RevisionScope
    base_pins: tuple[BasePin, ...]
    parent_checksum: str | None
    before_checksum: str
    effective_checksum: str
    trade_coverage: str
    changes: tuple[Change, ...]
    legacy_membership_unknown: bool = False
    bootstrap_products: tuple[tuple[str, str], ...] = ()

    @cached_property
    def checksum(self) -> str:
        return digest({"contract": CONTRACT, "scope": vars(self.scope),
                       "bases": [vars(pin) for pin in self.base_pins],
                       "parent": self.parent_checksum, "before": self.before_checksum,
                       "effective": self.effective_checksum, "coverage": self.trade_coverage,
                       "legacy_membership_unknown": self.legacy_membership_unknown,
                       "bootstrap_products": self.bootstrap_products,
                       "changes": [vars(change) for change in self.changes]})

    @property
    def affected_partitions(self) -> tuple[tuple[str, str, str], ...]:
        partitions = set()
        for change in self.changes:
            if change.kind == "fact":
                key = json.loads(change.key)
                partitions.add((key[0], key[1], key[3]))
        return tuple(sorted(partitions))


class ApprovedMonthReplay:
    """Opt-in repository adapter for preview_effective / read_approved_effective."""

    def __init__(self, revisions, monthly):
        self.revisions = revisions
        self.monthly = monthly

    def require_published_revision(self, *args):
        return self.revisions.require_published_revision(*args)

    def load_state(self, checksum, *, company_id, load_bases):
        def load(scope, pins, products):
            state = load_bases(scope, pins, products)
            return replace(state, approved_month_reader=self.monthly)

        if hasattr(load_bases, "verify"):
            load.verify = load_bases.verify
        return self.revisions.load_state(checksum, company_id=company_id, load_bases=load)


def _delta_base(before, scope, pins, selected):
    if not selected:
        return before
    if (before.approved_month_reader is None or before.trade_coverage != "aggregate_only"
            or len(pins) != len(before.base_pins) + 1):
        raise SnapshotContractError("adjacent correction requires an approved month reader")
    from app.services.sql_server_monthly_io_repository import MonthlyIoMaterialization
    pin = pins[-1]
    ref = MonthlyIoMaterialization(scope.company_id, pin.month, scope.profile_fingerprint,
                                   scope.scope_fingerprint, tuple(k for k, _ in before.products),
                                   scope.stock_codes, ())
    stored = before.approved_month_reader.read_generation(ref, pin.generation_no)
    item = stored.materialization
    if (replace(item, facts=()) != ref or item.checksum != pin.checksum
            or (stored.manifest_id, stored.generation_no) != (pin.manifest_id, pin.generation_no)
            or (stored.status, stored.approval_status) != ("published", "approved")):
        raise SnapshotContractError("adjacent correction base mismatch")
    item.validate()
    return replace(before, scope=scope, base_pins=pins, facts=before.facts + item.facts)


def _extension_marker(pin):
    return "approved_month_delta:" + pin.month, canonical(vars(pin))


def make_approved_month_delta(before, current, *, parent_checksum):
    """Compare against the approved extension, not against an empty month."""
    if not parent_checksum or before.products != current.products or before.inputs != current.inputs:
        raise SnapshotContractError("adjacent correction cannot replace membership or evidence")
    marker = _extension_marker(current.base_pins[-1])
    target = replace(current, inputs=tuple(sorted((*current.inputs, marker))))
    return make_revision(before, target, parent_checksum=parent_checksum)


def make_revision(before: RevisionState, current: RevisionState, *,
                  parent_checksum: str | None = None,
                  legacy_membership_unknown: bool = False) -> Revision:
    before_checksum, current_checksum = before.checksum, current.checksum
    if parent_checksum is None and before.trade_coverage != "aggregate_only":
        raise SnapshotContractError("first revision requires an aggregate-only approved baseline")
    require_transition(before, current.scope, current.base_pins)
    if (before.trade_coverage in {"complete", "snapshot_window", "change_tracking"}
            and current.trade_coverage != before.trade_coverage
            and not (before.trade_coverage != "change_tracking" and current.trade_coverage == "change_tracking")):
        raise SnapshotContractError("revision cannot discard transaction audit coverage")
    marker = _extension_marker(current.base_pins[-1])
    base = _delta_base(before, current.scope, current.base_pins,
                       marker in current.inputs and marker not in before.inputs)
    old, new = base.records(), current.records()
    changes = tuple(Change(kind, key, digest(old[kind, key]) if (kind, key) in old else None,
                           new.get((kind, key)))
                    for kind, key in sorted(old.keys() | new.keys())
                    if old.get((kind, key)) != new.get((kind, key)))
    return Revision(current.scope, current.base_pins, parent_checksum, before_checksum,
                    current_checksum, current.trade_coverage, changes, legacy_membership_unknown,
                    before.products if parent_checksum is None else ())


def apply_revision(before: RevisionState, revision: Revision, *,
                   expected_parent: str | None = None) -> RevisionState:
    require_transition(before, revision.scope, revision.base_pins)
    if expected_parent != revision.parent_checksum:
        raise SnapshotContractError("revision owner/base/parent mismatch")
    if revision.parent_checksum is None and before.products != revision.bootstrap_products:
        raise SnapshotContractError("revision bootstrap membership mismatch")
    if before.checksum != revision.before_checksum:
        raise SnapshotContractError("revision before state changed or already applied")
    marker = _extension_marker(revision.base_pins[-1])
    extending = any(c.kind == "input" and (c.key, c.after_json) == marker
                    for c in revision.changes)
    if extending:
        if (not expected_parent or revision.trade_coverage != "aggregate_only"
                or any(c.kind != "fact" or json.loads(c.key)[0] != revision.base_pins[-1].month
                       for c in revision.changes if (c.key, c.after_json) != marker)):
            raise SnapshotContractError("adjacent correction crosses approved month")
    records = _delta_base(before, revision.scope, revision.base_pins, extending).records()
    seen = set()
    for change in revision.changes:
        key = (change.kind, change.key)
        if change.kind not in {"product", "fact", "trade", "input"} or key in seen:
            raise SnapshotContractError("revision duplicate or invalid change kind")
        seen.add(key)
        actual = digest(records[key]) if key in records else None
        if actual != change.before_checksum:
            raise SnapshotContractError("revision change before checksum mismatch")
        if change.after_json is None:
            if key not in records:
                raise SnapshotContractError("revision tombstone has no predecessor")
            del records[key]
        else:
            if canonical(json.loads(change.after_json)) != change.after_json:
                raise SnapshotContractError("revision change payload is not canonical")
            records[key] = change.after_json
    products, facts, trades, inputs = [], [], [], []
    for (kind, key), value in sorted(records.items()):
        if kind == "product":
            products.append((key, value))
        elif kind == "fact":
            fact = fact_from_payload(json.loads(value))
            if fact_key(fact) != key:
                raise SnapshotContractError("revision fact logical key mismatch")
            facts.append(fact)
        elif kind == "trade":
            trade = Evidence(**json.loads(value))
            if canonical([trade.source, trade.identity]) != key:
                raise SnapshotContractError("revision trade logical key mismatch")
            trades.append(trade)
        else:
            inputs.append((key, value))
    result = RevisionState(revision.scope, revision.base_pins, tuple(products), tuple(facts),
                           tuple(trades), revision.trade_coverage, tuple(inputs),
                           before.approved_month_reader)
    if result.checksum != revision.effective_checksum:
        raise SnapshotContractError("revision effective checksum mismatch")
    return result


def require_transition(before: RevisionState, scope: RevisionScope, pins: tuple[BasePin, ...]) -> None:
    """Permit one new approved month, never replace an existing approved identity."""
    old = before.scope
    if (old.company_id, old.profile_fingerprint, old.scope_fingerprint, old.stock_codes) != (
            scope.company_id, scope.profile_fingerprint, scope.scope_fingerprint, scope.stock_codes):
        raise SnapshotContractError("revision cannot change company/profile/stock authority")
    if old == scope and before.base_pins == pins:
        return
    next_index = int(old.evaluation_month[:4]) * 12 + int(old.evaluation_month[4:])
    next_month = f"{next_index // 12:04d}{next_index % 12 + 1:02d}"
    same_bases = scope.months == old.months and pins == before.base_pins
    last_index = int(old.months[-1][:4]) * 12 + int(old.months[-1][4:])
    appended_month = f"{last_index // 12:04d}{last_index % 12 + 1:02d}"
    appended = (scope.months == (*old.months, appended_month)
                and len(pins) == len(before.base_pins) + 1
                and pins[:-1] == before.base_pins and pins[-1].month == appended_month)
    if (scope.evaluation_month not in {old.evaluation_month, next_month}
            or not (same_bases or appended)):
        raise SnapshotContractError("revision may only append one approved month")


def bootstrap_legacy(scope: RevisionScope, stored_months: Iterable[Any], *,
                     current_products: tuple[tuple[str, str], ...]) -> RevisionState:
    """First transition cannot reconstruct old zero-activity membership from a hash."""
    stored = tuple(sorted(stored_months, key=lambda row: row.materialization.basis_month))
    facts = tuple(fact for row in stored for fact in row.materialization.facts)
    products = dict(current_products)
    if len(products) != len(current_products):
        raise SnapshotContractError("duplicate bootstrap product authority")
    for fact in facts:
        products.setdefault(fact.product_code, canonical({"legacy_fact_only": True}))
    pins = tuple(BasePin(row.materialization.basis_month, row.manifest_id, row.generation_no,
                         row.materialization.checksum) for row in stored)
    state = RevisionState(scope, pins, tuple(sorted(products.items())), facts)
    state.validate()
    verify_base_pins(state, stored)
    return state


def reconcile_partitions(
    before: RevisionState, *, current_products: tuple[tuple[str, str], ...],
    previous_digests: Mapping[tuple[str, str, str], str],
    current_digests: Mapping[tuple[str, str, str], str],
    load_changed: Callable[[tuple[tuple[str, str, str], ...]], Iterable[MonthlyIoFact]],
) -> tuple[RevisionState, tuple[tuple[str, str, str], ...]]:
    """Read detail once for changed (source,month,product) keys, including deletions.

    Digests must come from the complete scoped source, not Mod_Date or totals
    alone (offsetting edits and deletes must change the partition hash).
    """
    before.validate()
    for fingerprints in (previous_digests, current_digests):
        for key, value in fingerprints.items():
            if (len(key) != 3 or key[0] not in {"R110", "R120"} or key[1] not in before.scope.months
                    or not key[2] or len(value) != 64):
                raise SnapshotContractError("revision partition digest invalid")
    changed = tuple(sorted(key for key in previous_digests.keys() | current_digests.keys()
                           if previous_digests.get(key) != current_digests.get(key)))
    changed_set = set(changed)
    replacement = tuple(load_changed(changed)) if changed else ()
    if any((fact.source_kind, fact.basis_month, fact.product_code) not in changed_set
           for fact in replacement):
        raise SnapshotContractError("revision detail loader escaped changed partitions")
    # A confirmed empty source partition is represented by absence, not a 0-value row.
    if any((fact.source_kind, fact.basis_month, fact.product_code) not in current_digests
           for fact in replacement):
        raise SnapshotContractError("deleted source partition still has detail rows")
    products = {code for code, _ in current_products}
    retained = tuple(fact for fact in before.facts
                     if (fact.source_kind, fact.basis_month, fact.product_code) not in changed_set
                     and fact.product_code in products)
    state = RevisionState(before.scope, before.base_pins, current_products, retained + replacement)
    # Complete transaction audit must be updated by the transaction-aware capture adapter.
    if before.trade_coverage == "complete":
        raise SnapshotContractError("complete transaction capture requires transaction-aware reconciliation")
    state.validate()
    return state, changed


def verify_base_pins(state: RevisionState, stored_months: Iterable[Any]) -> None:
    """Revalidate exact approved generations, not the latest generation by month."""
    found = {}
    for stored in stored_months:
        item = stored.materialization
        if (stored.status != "published" or stored.approval_status != "approved"
                or item.company_id != state.scope.company_id
                or item.profile_fingerprint != state.scope.profile_fingerprint
                or item.scope_fingerprint != state.scope.scope_fingerprint
                or tuple(sorted(item.stock_codes)) != tuple(sorted(state.scope.stock_codes))):
            raise SnapshotContractError("revision base is not approved for this scope")
        pin = BasePin(item.basis_month, stored.manifest_id, stored.generation_no, item.checksum)
        if pin.month in found:
            raise SnapshotContractError("revision duplicate approved month")
        found[pin.month] = pin
    if tuple(found[month] for month in sorted(found)) != state.base_pins:
        raise SnapshotContractError("revision approved base identity changed")


def compare_exact(*, pinned: RevisionState, fresh: RevisionState,
                  expected_result_checksum: str, actual_result_checksum: str) -> dict[str, Any]:
    """Source drift is not an algorithm mismatch; neither outcome can be approved."""
    if pinned.scope != fresh.scope or pinned.base_pins != fresh.base_pins:
        raise SnapshotContractError("Exact company/scope/base mismatch")
    if pinned.checksum != fresh.checksum:
        return {"status": "SOURCE_CHANGED", "exact_pass": False,
                "pinned_source_checksum": pinned.checksum, "fresh_source_checksum": fresh.checksum}
    matched = expected_result_checksum == actual_result_checksum
    return {"status": "PASS" if matched else "CALCULATION_MISMATCH", "exact_pass": matched,
            "source_checksum": pinned.checksum}


@dataclass(frozen=True)
class SnapshotRevisionContext:
    """Opt-in dependency supplied by the orchestrator; never used by default Reader."""

    revision: Revision
    state: RevisionState
    # Must capture source at this company's actual scope; no cached callback.
    capture_source: Callable[[], RevisionState]

    def require_plan(self, plan: Any, io_scope: Any) -> None:
        self.state.validate()
        scope = self.state.scope
        if (scope.company_id != plan.company_id or scope.evaluation_month != plan.evaluation_month
                or scope.profile_fingerprint != plan.profile_fingerprint
                or scope.scope_fingerprint != io_scope.fingerprint(plan.profile_fingerprint)
                or tuple(sorted(scope.stock_codes)) != tuple(sorted(plan.stock_codes))):
            raise SnapshotContractError("Snapshot revision scope mismatch")
        if (self.revision.scope != scope or self.revision.base_pins != self.state.base_pins
                or self.revision.effective_checksum != self.state.checksum):
            raise SnapshotContractError("Snapshot revision pin invalid")
        first_index = int(plan.basis_from[:4]) * 12 + int(plan.basis_from[4:6]) - 4
        price_months = {f"{index // 12:04d}{index % 12 + 1:02d}"
                        for index in range(first_index, first_index + 6)}
        if not price_months.issubset(scope.months) or scope.months[0] >= min(price_months):
            raise SnapshotContractError("Snapshot revision price history is incomplete")

    def verify_source(self) -> None:
        fresh = self.capture_source()
        if fresh.scope != self.state.scope or fresh.base_pins != self.state.base_pins:
            raise SnapshotContractError("Snapshot revision source scope mismatch")
        if fresh.checksum != self.state.checksum:
            raise SnapshotContractError("SOURCE_CHANGED: Snapshot revision requires a new capture")

    def verify_monthly_reuse(self, plan: Any, io_scope: Any,
                             existing: Mapping[str, Mapping[str, Any]]) -> None:
        """Bridge a verified revision into the existing one-new-month builder."""
        scope = self.state.scope
        if (scope.company_id != plan.company_id or scope.profile_fingerprint != plan.profile_fingerprint
                or scope.scope_fingerprint != io_scope.fingerprint(plan.profile_fingerprint)
                or tuple(sorted(scope.stock_codes)) != tuple(sorted(plan.stock_codes))
                or scope.evaluation_month > plan.evaluation_month
                or self.revision.effective_checksum != self.state.checksum):
            raise SnapshotContractError("monthly revision scope/pin mismatch")
        next_index = int(scope.evaluation_month[:4]) * 12 + int(scope.evaluation_month[4:])
        next_month = f"{next_index // 12:04d}{next_index % 12 + 1:02d}"
        if (plan.evaluation_month not in {scope.evaluation_month, next_month}
                or self.revision.scope != scope or self.revision.base_pins != self.state.base_pins):
            raise SnapshotContractError("monthly revision requires sequential month advancement")
        pins = tuple(BasePin(month, int(row["manifest_id"]), int(row["generation_no"]), str(row["checksum"]))
                     for month, row in sorted(existing.items()))
        if pins != self.state.base_pins:
            raise SnapshotContractError("monthly approved identities differ from revision")
        self.verify_source()

    @property
    def revision_checksum(self) -> str:
        return self.revision.checksum

    @property
    def watermark(self) -> str:
        return f"monthly-revision-v1:{self.revision_checksum}:{self.state.checksum}"


def capture_stable(read: Callable[[], RevisionState], *,
                   cancelled: Callable[[], bool] = lambda: False) -> RevisionState:
    """Two finite observations, never an automatic retry or a claim of DB isolation."""
    if cancelled():
        raise InterruptedError("revision capture cancelled")
    first = read()
    first.validate()
    if cancelled():
        raise InterruptedError("revision capture cancelled")
    second = read()
    if second.checksum != first.checksum:
        raise SnapshotContractError("SOURCE_CHANGED: capture was not stable")
    return first
