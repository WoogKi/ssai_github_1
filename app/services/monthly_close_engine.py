"""One close pipeline for initial, second and subsequent closes; immutable inputs."""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, replace
from functools import cached_property
from types import SimpleNamespace

import pandas as pd

from app.services import dashboard_inventory_frequency_snapshot_service as snapshots
from app.services.dashboard_inventory_frequency_snapshot import SnapshotContractError
from app.services.monthly_close_source import CONTRACT, capture_inputs
from app.services.monthly_io_components import (
    has_qualifying_dates,
    verify_r120_qualifying_dates,
    r110_facts,
    r110_facts_from_raw,
    r120_facts_from_raw_chunks,
    whole_checksum,
)
from app.services.monthly_io_revision import (
    canonical,
    digest,
    fact_from_payload,
    fact_payload,
)
from app.services.monthly_io_revision_runtime import (
    _freeze,
    authority_unpack,
    frame_unpack,
    pack,
    query_signature,
    unpack,
)
from app.services.saved_io_scope import resolve_saved_io_scope
from app.services.sql_server_monthly_io_repository import MonthlyIoMaterialization

CONTRACT_VERSION = "monthly_close_v1"


@dataclass(frozen=True)
class MonthState:
    company_id: int
    source_epoch: str
    month: str
    profile_fingerprint: str
    scope_fingerprint: str
    stock_codes: tuple[str, ...]
    products: tuple[tuple[str, str], ...]
    facts: tuple
    coverage: str = "complete_month"

    def validate(self):
        return self._validated

    @cached_property
    def _validated(self):
        if (
            not isinstance(self.products, tuple)
            or not isinstance(self.facts, tuple)
            or not isinstance(self.stock_codes, tuple)
        ):
            raise SnapshotContractError("monthly evidence must be immutable")
        if (
            self.coverage != "complete_month"
            or len(self.source_epoch) != 64
            or any(c not in "0123456789abcdef" for c in self.source_epoch)
        ):
            raise SnapshotContractError("MONTH_COVERAGE_UNCONFIRMED")
        if len(dict(self.products)) != len(self.products):
            raise SnapshotContractError("duplicate monthly product membership")
        for code, attributes in self.products:
            if (
                not code
                or code != code.strip()
                or canonical(json.loads(attributes)) != attributes
            ):
                raise SnapshotContractError("invalid monthly product attributes")
        self.item.validate()
        return True

    @property
    def item(self):
        return MonthlyIoMaterialization(
            self.company_id,
            self.month,
            self.profile_fingerprint,
            self.scope_fingerprint,
            tuple(code for code, _ in self.products),
            self.stock_codes,
            self.facts,
        )

    @cached_property
    def checksum(self):
        self.validate()
        return digest(
            {
                "company": self.company_id,
                "epoch": self.source_epoch,
                "month": self.month,
                "profile": self.profile_fingerprint,
                "scope": self.scope_fingerprint,
                "stocks": self.stock_codes,
                "products": self.products,
                "facts": whole_checksum(self.facts),
                "coverage": self.coverage,
            }
        )

    def payload(self):
        return {**asdict(self), "facts": [fact_payload(f) for f in self.facts]}

    @classmethod
    def restore(cls, payload):
        value = dict(payload)
        value.update(
            stock_codes=tuple(value["stock_codes"]),
            products=tuple(tuple(v) for v in value["products"]),
            facts=tuple(fact_from_payload(f) for f in value["facts"]),
        )
        result = cls(**value)
        result.validate()
        return result


def reconcile_month(previous, current, *, legacy=False):
    """Replacement partitions, never arithmetic deltas or inferred legacy membership."""
    current.validate()
    if previous is not None:
        previous.validate()
        if (
            previous.company_id,
            previous.month,
            previous.profile_fingerprint,
            previous.scope_fingerprint,
            previous.stock_codes,
        ) != (
            current.company_id,
            current.month,
            current.profile_fingerprint,
            current.scope_fingerprint,
            current.stock_codes,
        ):
            raise SnapshotContractError("monthly close authority differs")
    transition = previous is not None and previous.source_epoch != current.source_epoch
    if previous is None or transition:
        status = "source_transition" if legacy or transition else "new"
        changed = {code for code, _ in current.products}
        new_count = None if status == "source_transition" else len(changed)
        reused = 0
    elif previous.checksum == current.checksum:
        return {
            "month": current.month,
            "status": "reused",
            "new_products": 0,
            "changed_products": 0,
            "reused_products": len(current.products),
            "removed_products": 0,
            "replacement_partitions": [],
            "checksum": current.checksum,
        }
    else:
        status = "replaced"
        old_attrs, attrs = dict(previous.products), dict(current.products)
        changed = {
            c
            for c in old_attrs.keys() | attrs.keys()
            if old_attrs.get(c) != attrs.get(c)
        }
        a, b = {f.key(): f for f in previous.facts}, {f.key(): f for f in current.facts}
        changed.update(
            (a.get(k) or b[k]).product_code
            for k in a.keys() | b.keys()
            if a.get(k) != b.get(k)
        )
        new_count = len(attrs.keys() - old_attrs.keys())
        reused = len(attrs.keys() - changed)
    previous_facts = previous.facts if previous is not None else ()
    partitions = sorted(
        {
            (f.source_kind, f.basis_month, f.product_code)
            for f in (*previous_facts, *current.facts)
            if f.product_code in changed
        }
    )
    return {
        "month": current.month,
        "status": status,
        "new_products": new_count,
        "changed_products": len(changed),
        "reused_products": reused,
        "removed_products": len(
            set(dict(previous.products)) - set(dict(current.products))
        )
        if previous
        else 0,
        "replacement_partitions": partitions,
        "checksum": current.checksum,
    }


class CloseContext:
    """Replay only this immutable, hash-pinned capture through the existing calculator."""

    def __init__(self, body, months):
        self._json = canonical(body)
        self._months = tuple(months)
        self._checksum = digest(
            {"input": digest(self._json), "months": [m.checksum for m in months]}
        )
        facts = tuple(f for month in months for f in month.facts)
        facts += tuple(fact_from_payload(v) for v in body["price_seed_facts"])
        self.state = SimpleNamespace(
            products=months[-1].products, facts=facts, checksum=self._checksum
        )

    @cached_property
    def captured(self):
        return _freeze(json.loads(self._json))

    @property
    def checksum(self):
        return self._checksum

    @property
    def revision_checksum(self):
        return self.checksum

    @property
    def lifecycle_cutoff(self):
        return self.captured["cutoff"]

    @property
    def watermark(self):
        return "monthly-close-v1:" + self.checksum

    def require_plan(self, plan, io):
        wanted = pack(asdict(plan))
        if wanted != unpack(self.captured["plan"]) or io.unclassified_codes:
            raise SnapshotContractError(
                "close input company/profile/evaluation mismatch"
            )
        self.verify_source()

    def verify_source(self):
        plan = self.captured["plan"]
        io = resolve_saved_io_scope(plan["io_gu_codes"], confirmed_trade_roles=True)
        expected_scope = io.fingerprint(plan["profile_fingerprint"])
        first, last = self.captured["first_month"], plan["basis_to"][:6]
        start, end = (
            int(first[:4]) * 12 + int(first[4:]) - 1,
            int(last[:4]) * 12 + int(last[4:]) - 1,
        )
        expected = tuple(
            f"{i // 12:04d}{i % 12 + 1:02d}" for i in range(start, end + 1)
        )
        if tuple(m.month for m in self._months) != expected or len(expected) != 6:
            raise SnapshotContractError(
                "MONTH_COVERAGE_UNCONFIRMED: complete six-month inputs required"
            )
        for month in self._months:
            if (
                month.company_id != self.captured["company_id"]
                or month.source_epoch != self.captured["source_epoch"]
                or month.profile_fingerprint != plan["profile_fingerprint"]
                or month.scope_fingerprint != expected_scope
                or month.stock_codes != tuple(plan["stock_codes"])
            ):
                raise SnapshotContractError(
                    "monthly close source/company/profile differs"
                )
        if (
            self.captured["contract"] != CONTRACT
            or not self.captured["isolation_verified"]
            or self.captured["mode"] not in {"snapshot", "serializable"}
            or self.state.checksum != self.checksum
            or tuple(self.state.products) != self._months[-1].products
            or self.state.facts
            != tuple(f for m in self._months for f in m.facts)
            + tuple(fact_from_payload(v) for v in self.captured["price_seed_facts"])
        ):
            raise SnapshotContractError("fixed close evidence is corrupt")
        for month in self._months:
            month.validate()

    def query(self, company_id, sql, binds, _timeout):
        if company_id != self.captured["company_id"]:
            raise SnapshotContractError("close input belongs to a different company")
        signature = query_signature(sql, binds)
        if signature == self.captured["signatures"]["source1"]:
            return frame_unpack(self.captured["frames"]["source1"])
        if signature == self.captured["source2_replay_signature"]:
            return frame_unpack(self.captured["frames"]["source2"])
        raise SnapshotContractError("fixed close query contract mismatch")

    def source2_chunks(self, company_id, sql, binds, timeout):
        frame = self.query(company_id, sql, binds, timeout)
        if frame.empty:
            yield frame
        for start in range(0, len(frame), 50000):
            yield frame.iloc[start : start + 50000]

    def classification(self, *, company_id, as_of):
        if (
            company_id != self.captured["company_id"]
            or as_of.strftime("%Y%m%d") != self.lifecycle_cutoff
        ):
            raise SnapshotContractError("classification scope mismatch")
        return authority_unpack(self.captured["classification"])

    def monthly_item(self, month):
        return next(m.item for m in self._months if m.month == month)

    def payload(self):
        return {
            "body": json.loads(self._json),
            "months": [m.payload() for m in self._months],
        }

    @classmethod
    def restore(cls, payload, expected):
        result = cls(
            payload["body"], tuple(MonthState.restore(v) for v in payload["months"])
        )
        if result.checksum != expected:
            raise SnapshotContractError("close stored input checksum mismatch")
        result.verify_source()
        return result


def reduce_inputs(body, plan):
    io = resolve_saved_io_scope(plan.io_gu_codes, confirmed_trade_roles=True)
    qualifying_dates = has_qualifying_dates(body)
    frames = {key: frame_unpack(value) for key, value in body["frames"].items()}
    products = tuple(
        sorted(
            (str(row["product_code"]).strip(), canonical(pack(row)))
            for row in frames["master"].to_dict("records")
        )
    )
    direct = r110_facts(frames["r110_base"], frames["r110_prices"], qualifying_dates=qualifying_dates)
    first, last = body["first_month"], plan.basis_to[:6]
    a = int(first[:4]) * 12 + int(first[4:]) - 1
    b = int(last[:4]) * 12 + int(last[4:]) - 1
    months = tuple(f"{i // 12:04d}{i % 12 + 1:02d}" for i in range(a, b + 1))
    independent = r110_facts_from_raw(
        frames["r110_raw"].to_dict("records"),
        months=set(months),
        price_codes=set(io.price_codes),
        qualifying_dates=qualifying_dates,
    )
    if {f.key(): f for f in direct} != {f.key(): f for f in independent}:
        raise SnapshotContractError("R110 independent raw/SQL monthly Exact mismatch")
    projection = {}
    monthly_plan = replace(plan, basis_from=first + "01")
    outbound = r120_facts_from_raw_chunks(
        (frames["source2"],),
        plan=monthly_plan,
        io_scope=io,
        product_codes={c for c, _ in products},
        projection_result=projection,
        qualifying_dates=qualifying_dates,
    )
    if qualifying_dates:
        verify_r120_qualifying_dates(frames["source2"], outbound, plan=monthly_plan,
                                     io_scope=io, product_codes={c for c, _ in products})
    from tools.build_monthly_io_company import _assert_exact_r120

    exact = _assert_exact_r120(
        outbound, projection["result"], product_codes={c for c, _ in products}
    )
    if exact["normal_monthly_mismatch_count"] or exact["return_product_mismatch_count"]:
        raise SnapshotContractError("R120 independent monthly projection mismatch")
    facts = (*direct, *outbound)
    states = tuple(
        MonthState(
            plan.company_id,
            body["source_epoch"],
            month,
            plan.profile_fingerprint,
            io.fingerprint(plan.profile_fingerprint),
            tuple(plan.stock_codes),
            products,
            tuple(f for f in facts if f.basis_month == month),
        )
        for month in months
    )
    for state in states:
        state.validate()
    body = dict(body)
    body["price_seed_facts"] = [
        fact_payload(f) for f in r110_facts(pd.DataFrame(), frames["r110_seed"])
    ]
    body["source2_replay_signature"] = query_signature(
        *snapshots.product_statistics_raw_event_stream_sql(plan, io_scope=io)
    )
    return CloseContext(body, states), {"r110_exact": "PASS", "r120_exact": exact}


def calculate(context, plan, *, actor, timeout=120, independent=False, progress=None):
    context.verify_source()
    if independent:
        rebuilt, _ = reduce_inputs(json.loads(context._json), plan)
        if rebuilt.checksum != context.checksum:
            raise SnapshotContractError(
                "independent fixed-input monthly components differ"
            )
        context = rebuilt
    result = snapshots.calculate_saved_io_three_grades_shadow(
        plan=plan,
        created_by=actor,
        timeout_seconds=timeout,
        query_executor=context.query,
        monthly_revision=context,
        classification_authority_loader=context.classification,
        progress_reporter=progress,
    )
    # Shadow mode recomputes from the frozen raw stream; no stored Projection is supplied.
    native = result["relational_snapshot"]
    return native, result["source_metrics"]


def run_close(
    plan,
    *,
    as_of,
    actor,
    phase="initial",
    mode="snapshot",
    timeout=120,
    apply=False,
    previous=None,
    legacy_months=(),
    repository=None,
    capture=capture_inputs,
    progress=None,
):
    if phase not in {"initial", "second", "adjustment"} or not actor.strip():
        raise ValueError("invalid close phase or actor")
    if apply:
        if repository is None:
            from app.services.sql_server_monthly_close_repository import (
                company_repository,
            )

            repository = company_repository(plan.company_id, timeout)
        repository.require_schema()
    io = resolve_saved_io_scope(plan.io_gu_codes, confirmed_trade_roles=True)
    key = snapshots.selected_io_snapshot_key(plan, io)
    started = time.perf_counter()
    with snapshots.frequency_snapshot_generation_guard(plan, key=key):
        body, capture_metrics = capture(
            plan, as_of=as_of, mode=mode, timeout=timeout, progress=progress
        )
        phase_started = time.perf_counter()
        context, exact = reduce_inputs(body, plan)
        reduce_ms = round((time.perf_counter() - phase_started) * 1000, 3)
        if previous is None and repository is not None:
            previous, found_legacy = repository.history(
                plan, tuple(m.month for m in context._months)
            )
            legacy_months = tuple(set(legacy_months) | set(found_legacy))
        previous = previous or {}
        decisions = [
            reconcile_month(previous.get(m.month), m, legacy=m.month in legacy_months)
            for m in context._months
        ]
        phase_started = time.perf_counter()
        generated, generation_metrics = calculate(
            context, plan, actor=actor, timeout=timeout, progress=progress
        )
        calculate_ms = round((time.perf_counter() - phase_started) * 1000, 3)
        phase_started = time.perf_counter()
        checked, exact_metrics = calculate(
            context,
            plan,
            actor=actor,
            timeout=timeout,
            independent=True,
            progress=progress,
        )
        if generated.checksum != checked.checksum:
            raise SnapshotContractError(
                "common close fixed-source Snapshot Exact failed"
            )
        exact_ms = round((time.perf_counter() - phase_started) * 1000, 3)
        result = {
            "company_id": plan.company_id,
            "basis_month": plan.basis_to[:6],
            "evaluation_month": plan.evaluation_month,
            "as_of": as_of,
            "phase": phase,
            "source_epoch": body["source_epoch"],
            "input_checksum": context.checksum,
            "monthly": decisions,
            "exact": {**exact, "snapshot": "PASS"},
            "capture": capture_metrics,
            "timings_ms": {
                "component_reduce": reduce_ms,
                "snapshot_calculate": calculate_ms,
                "snapshot_exact": exact_ms,
            },
            "generation_metrics": generation_metrics,
            "exact_metrics": exact_metrics,
            "snapshot_checksum": generated.checksum,
            "snapshot_product_count": generated.item_count,
            "status": "verified_read_only",
            "saved": False,
            "approval": "not_executed",
        }
        if apply:
            result.update(repository.save(context, generated, plan=plan, actor=actor))
        result["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 3)
        return result, context, generated


def inspect_close_snapshot(plan, watermark, expected, *, timeout=120):
    from app.services.sql_server_monthly_close_repository import (
        close_pin,
        company_repository,
    )

    repository = company_repository(plan.company_id, timeout)
    context = repository.load(close_pin(watermark))
    io = resolve_saved_io_scope(plan.io_gu_codes, confirmed_trade_roles=True)
    context.require_plan(plan, io)
    independent, _ = reduce_inputs(json.loads(context._json), plan)
    if independent.checksum != context.checksum:
        raise SnapshotContractError("fixed source component Exact differs")
    native, _ = calculate(independent, plan, actor="independent_exact", timeout=timeout)
    if native.checksum != expected:
        raise SnapshotContractError(
            "fixed source independent Snapshot checksum differs"
        )
    # Approval cannot publish a Snapshot whose new final monthly Fact is still pending.
    from app.services.sql_server_monthly_io_repository import (
        SqlServerMonthlyIoRepository,
    )

    monthly = SqlServerMonthlyIoRepository(repository.read, repository.write)
    item = context.monthly_item(plan.basis_to[:6])
    approved = monthly.read_approved_manifest_for_scope(
        company_id=plan.company_id,
        basis_month=item.basis_month,
        profile_fingerprint=item.profile_fingerprint,
        scope_fingerprint=item.scope_fingerprint,
        stock_codes=item.stock_codes,
    )
    return {
        "close_input_checksum": context.checksum,
        "exact_checksum": expected,
        "source_version_exact": "PASS",
        "fact_exact": "PASS",
        "approved_fact_manifest": approved["manifest_id"],
        "approved_fact_generation": approved["generation_no"],
        "approved_fact_checksum": approved["checksum"],
    }
