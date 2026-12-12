"""SQL Server CT capture, append-only checkpoints and scoped local recomputation.

No DB setup on import. Bootstrap is explicit; an expired/reset cursor never
falls back to reading the transaction tables. All live reads share SNAPSHOT.
"""

from __future__ import annotations

import calendar
import json
import inspect
import time
from collections import defaultdict
from dataclasses import asdict, replace
from datetime import date
from decimal import Decimal

import pandas as pd

from app.sims.meta.rddbc_io_meta import IO_PK
from app.services.dashboard_inventory_frequency_snapshot import SnapshotContractError
from app.services.monthly_io_components import (
    QUALIFYING_DATE_CONTRACT,
    has_qualifying_dates,
    monthly_product_universe_sql,
    r110_facts_from_raw,
    r120_facts_from_raw_chunks,
    reconstruct_purchase_prices,
)
from app.services.monthly_io_revision import (
    BasePin,
    Evidence,
    RevisionScope,
    RevisionState,
    canonical,
    digest,
    fact_from_payload,
    fact_payload,
)
from app.services.monthly_frequency_aggregate import product_lifecycle_sql
from app.services.saved_io_scope import resolve_saved_io_scope

CONTRACT = "sqlserver_ct_capture_v1"
TABLES = {"R110": "Rddbc110", "R120": "Rddbc120"}


def runtime():
    from app.services import monthly_io_revision_runtime

    return monthly_io_revision_runtime


def checkpoint(state):
    value = dict(state.inputs).get("ct_checkpoint") if state else None
    return json.loads(value) if value else None


def metadata(session):
    row = session.query(
        "ct_database",
        """SELECT CHANGE_TRACKING_CURRENT_VERSION() version,
        CONVERT(varchar(36),database_guid) database_guid,
        CONVERT(varchar(36),recovery_fork_guid) recovery_fork
        FROM sys.database_recovery_status WHERE database_id=DB_ID()""",
        {},
    ).to_dict("records")
    if len(row) != 1 or row[0]["version"] is None:
        raise SnapshotContractError(
            "CT_NOT_ENABLED: database tracking/identity unavailable"
        )
    table = session.query(
        "ct_tables",
        """SELECT T.name table_name,CT.begin_version,
        CHANGE_TRACKING_MIN_VALID_VERSION(T.object_id) min_version,C.name pk_column,IC.key_ordinal
        FROM sys.tables T JOIN sys.change_tracking_tables CT ON CT.object_id=T.object_id
        JOIN sys.key_constraints K ON K.parent_object_id=T.object_id AND K.type='PK'
        JOIN sys.index_columns IC ON IC.object_id=T.object_id AND IC.index_id=K.unique_index_id AND IC.key_ordinal>0
        JOIN sys.columns C ON C.object_id=T.object_id AND C.column_id=IC.column_id
        WHERE T.schema_id=SCHEMA_ID('dbo') AND T.name IN ('Rddbc110','Rddbc120')
        ORDER BY T.name,IC.key_ordinal""",
        {},
    ).to_dict("records")
    result = {
        "version": int(row[0]["version"]),
        "incarnation": digest([row[0]["database_guid"], row[0]["recovery_fork"]]),
        "tables": {},
    }
    if not row[0]["database_guid"] or not row[0]["recovery_fork"]:
        raise SnapshotContractError("CT_IDENTITY_UNAVAILABLE")
    for name in TABLES.values():
        selected = [r for r in table if r["table_name"].lower() == name.lower()]
        if tuple(r["pk_column"] for r in selected) != tuple(IO_PK[name.lower()]):
            raise SnapshotContractError("CT_PK_MISMATCH_OR_TABLE_NOT_ENABLED")
        if any(
            r["min_version"] is None or r["begin_version"] is None for r in selected
        ):
            raise SnapshotContractError("CT_VERSION_UNAVAILABLE")
        result["tables"][name] = {
            "begin": int(selected[0]["begin_version"]),
            "minimum": int(selected[0]["min_version"]),
        }
    return result


def validate_cursor(old, current, target):
    if (
        old["contract"] != CONTRACT
        or old["target"] != target
        or old["incarnation"] != current["incarnation"]
    ):
        raise SnapshotContractError(
            "CT_SOURCE_RESET: explicit reinitialization review required"
        )
    if old.get("calculation") != current.get("calculation"):
        raise SnapshotContractError(
            "CT_CALCULATION_CONTRACT_CHANGED: cached-evidence migration required, no source rescan"
        )
    version = old["version"]
    if type(version) is not int or version < 0 or version > current["version"]:
        raise SnapshotContractError("CT_VERSION_RESET")
    for name in TABLES.values():
        if old["tables"][name]["begin"] != current["tables"][name]["begin"]:
            raise SnapshotContractError("CT_TABLE_REINITIALIZED")
        if version < current["tables"][name]["minimum"]:
            raise SnapshotContractError("CT_VERSION_EXPIRED: no automatic full scan")


def transaction_sql(source, *, changes):
    """Fixed tables/columns only. Outer join preserves DELETE and PK changes."""
    if source not in TABLES:
        raise ValueError("unknown CT source")
    inbound = source == "R110"
    prefix = "Rd11" if inbound else "Rd12"
    day, sequence = IO_PK[TABLES[source].lower()][::2]
    vendor = IO_PK[TABLES[source].lower()][1]
    alias = "CT" if changes else "S"
    columns = [
        f"RTRIM({alias}.{day}) AS {'purchase_date' if inbound else 'outbound_date'}",
        f"RTRIM({alias}.{vendor}) AS vendor_code",
        f"CONVERT(varchar(100),{alias}.{sequence}) AS {'purchase_seq' if inbound else 'outbound_seq'}",
        f"LTRIM(RTRIM(S.{prefix}_Physic_Cd)) AS product_code",
        f"RTRIM(S.{prefix}_Physic_Cd) AS raw_product_code",
        f"LTRIM(RTRIM(S.{prefix}_Stock_Cd)) AS stock_code",
        f"RTRIM(S.{prefix}_Stock_Cd_Gcode) AS stock_gcode",
        f"RTRIM(S.{prefix}_Io_Gu_Gcode) AS io_gcode",
        f"RTRIM(S.{prefix}_Io_Gu) AS {'io_code' if inbound else 'io_tcode'}",
        f"CAST(COALESCE(S.{prefix}_Quantity,0) AS decimal(38,6)) AS paid_quantity",
        f"CAST(COALESCE(S.{prefix}_Oquantity,0) AS decimal(38,6)) AS bonus_quantity",
        f"CAST(COALESCE(S.{prefix}_Supply_Price,0) AS decimal(38,6)) AS original_supply_amount",
        f"CAST(COALESCE(S.{prefix}_Fin_Supply_Price,S.{prefix}_Supply_Price,0) AS decimal(38,6)) AS {'final_supply_amount' if inbound else 'supply_amount'}",
        f"RTRIM(S.{prefix}_Trans_YyMmDd) AS trans_date",
    ]
    if not inbound:
        columns.extend(
            [
                f"CAST(COALESCE(S.{prefix}_Quantity,0)+COALESCE(S.{prefix}_Oquantity,0) AS decimal(38,6)) outbound_quantity",
                "RTRIM(S.Rd12_Cost_Apply_Cd) AS cost_apply_code",
            ]
        )
    if changes:
        columns.extend(
            [
                "CT.SYS_CHANGE_OPERATION AS ct_operation",
                "CT.SYS_CHANGE_VERSION AS ct_version",
                "CT.SYS_CHANGE_CREATION_VERSION AS ct_creation_version",
            ]
        )
        joins = " AND ".join(
            f"S.{key}=CT.{key}" for key in IO_PK[TABLES[source].lower()]
        )
        table = f"CHANGETABLE(CHANGES dbo.{TABLES[source]}, :ct_after) AS CT LEFT JOIN dbo.{TABLES[source]} S ON {joins}"
        where = " WHERE CT.SYS_CHANGE_VERSION <= :ct_upper"
    else:
        table, where = f"dbo.{TABLES[source]} S", ""
    return "SELECT " + ",\n".join(columns) + " FROM " + table + where


def identity(source, row):
    names = (
        ("purchase_date", "vendor_code", "purchase_seq")
        if source == "R110"
        else ("outbound_date", "vendor_code", "outbound_seq")
    )
    key = tuple("" if row.get(k) is None else str(row[k]).rstrip() for k in names)
    if not all(key) or len(key[0]) != 8:
        raise SnapshotContractError("CT_PK_INVALID")
    try:
        date(int(key[0][:4]), int(key[0][4:6]), int(key[0][6:]))
    except ValueError as exc:
        raise SnapshotContractError("CT_PK_DATE_INVALID") from exc
    return canonical(key)


class TradeIndex:
    """Index one immutable before-image set; only affected partitions are reduced."""

    def __init__(self, state):
        self.rows = {}
        self.partitions = defaultdict(dict)
        self.by_product = defaultdict(set)
        if state:
            for evidence in state.trades:
                row = runtime().unpack(json.loads(evidence.payload_json)["row"])
                self.put(evidence.source, evidence.identity, row, evidence)

    def put(self, source, key, row, evidence=None):
        self.remove(source, key)
        month = str(row["purchase_date" if source == "R110" else "outbound_date"])[:6]
        partition = source, month, str(row["product_code"])
        self.rows[source, key] = (row, evidence)
        self.partitions[partition][key] = row
        self.by_product[source, row["product_code"]].add(partition)

    def remove(self, source, key):
        old = self.rows.pop((source, key), None)
        if old:
            row = old[0]
            day = row["purchase_date" if source == "R110" else "outbound_date"]
            self.partitions[source, str(day)[:6], row["product_code"]].pop(key)
        return old[0] if old else None

    def product_rows(self, source, code):
        for partition in sorted(self.by_product[source, code]):
            yield from self.partitions[partition].values()

    def evidence(self, codes):
        for (source, key), (row, old) in sorted(self.rows.items()):
            day = row["purchase_date" if source == "R110" else "outbound_date"]
            payload = canonical(
                {
                    "row": runtime().pack(row),
                    "context_only": row["product_code"] not in codes,
                }
            )
            item = Evidence(source, key, row["product_code"], day[:6], payload)
            yield old if old == item else item


def product_authority(products):
    return {
        code: json.loads(value).get("master_raw_product_code", code)
        for code, value in products
    }


def inbound_selected(row, plan, io, codes):
    return (
        row["product_code"] in codes
        and row.get("raw_product_code", row["product_code"])
        == codes[row["product_code"]]
        and row["stock_code"] in plan.stock_codes
        and row["stock_gcode"] == "0018"
        and row["io_gcode"] == "0012"
        and row["io_code"] in (*io.normal_inbound_codes, *io.inbound_return_codes)
    )


def outbound_selected(row, plan, codes, io):
    dimensions = (
        plan.product_group_codes or plan.product_di_codes or plan.product_class_codes
    )
    return (
        row["stock_code"] in plan.stock_codes
        and row["stock_gcode"] == "0018"
        and row["io_gcode"] == "0012"
        and row["io_tcode"] in (*io.outbound_codes, *io.outbound_return_codes)
        and (
            not dimensions
            or (
                row["product_code"] in codes
                and row.get("raw_product_code", row["product_code"])
                == codes[row["product_code"]]
            )
        )
    )


def outbound_frame(rows):
    # PK order, not CT commit order, is required by the shared slip classifier.
    columns = [
        "outbound_date",
        "vendor_code",
        "outbound_seq",
        "product_code",
        "stock_code",
        "io_gcode",
        "io_tcode",
        "outbound_quantity",
        "paid_quantity",
        "supply_amount",
        "cost_apply_code",
        "original_supply_amount",
    ]
    ordered = sorted(
        rows,
        key=lambda r: (r["outbound_date"], r["vendor_code"], int(r["outbound_seq"])),
    )
    return pd.DataFrame(ordered, columns=columns, dtype=object)


def product_summary(index, code, plan, io):
    """Cache window-independent lifecycle totals, not a new price/grade formula."""
    first, months, vendors, detail = set(), set(), {}, defaultdict(lambda: Decimal(0))
    for source in TABLES:
        for row in index.product_rows(source, code):
            if (
                row["stock_gcode"] != "0018"
                or row["stock_code"] not in plan.stock_codes
                or row["io_gcode"] != "0012"
            ):
                continue
            paid, bonus = row["paid_quantity"], row["bonus_quantity"]
            day = row["purchase_date" if source == "R110" else "outbound_date"]
            stock_day = day if plan.stock_mode == "real" else row["trans_date"]
            if stock_day:
                detail[stock_day] += (
                    paid + (bonus if plan.stock_mode == "real" else 0)
                ) * (1 if source == "R110" else -1)
            if source != "R110":
                continue
            if row["io_code"] in io.normal_inbound_codes and paid + bonus > 0:
                first.add(day)
                months.add(day[:6])
            amount = row["final_supply_amount"]
            if (
                row["io_code"] in io.price_codes
                and paid > 0
                and amount > 0
                and row["vendor_code"]
            ):
                key = canonical([day[:6], row["vendor_code"]])
                old = vendors.setdefault(key, [Decimal(0), Decimal(0), ""])
                old[0] += paid
                old[1] += amount
                old[2] = max(old[2], day)
    return {
        "first_dates": sorted(first),
        "inbound_months": sorted(months),
        "vendors": vendors,
        "detail": dict(detail),
    }


def lifecycle_summary(code, summary, master, price, plan, cutoff):
    vendors = {}
    for key, value in summary["vendors"].items():
        month, vendor = json.loads(key)
        if plan.basis_from[:6] <= month <= plan.basis_to[:6]:
            target = vendors.setdefault(vendor, [Decimal(0), Decimal(0), ""])
            target[0] += value[0]
            target[1] += value[1]
            target[2] = max(target[2], value[2])
    # Original SQL tie-break: quantity DESC, amount DESC, date DESC, vendor ASC.
    winner = master.get("master_order_vendor_code")
    if vendors:
        top = max(tuple(v) for v in vendors.values())
        winner = min(k for k, v in vendors.items() if tuple(v) == top)
    first = next((d for d in summary["first_dates"] if d <= cutoff), None)
    detail = sum(
        (q for d, q in summary["detail"].items() if cutoff[:6] + "01" <= d <= cutoff),
        Decimal(0),
    )
    if int(cutoff[6:]) == calendar.monthrange(int(cutoff[:4]), int(cutoff[4:6]))[1]:
        detail = Decimal(0)
    values = dict(
        product_code=code,
        first_normal_inbound_month=first[:6] if first else None,
        basis_inbound_present=int(
            any(
                plan.basis_from[:6] <= m <= plan.basis_to[:6]
                for m in summary["inbound_months"]
            )
        ),
        current_detail_quantity=detail,
        representative_vendor_code=winner,
        avg_purchase_unit_cost=None,
        purchase_price_basis_month=None,
        purchase_price_basis_kind=None,
        excluded_purchase_trade_count=0,
        excluded_purchase_quantity=None,
        excluded_purchase_amount=None,
        original_purchase_quantity=None,
        original_purchase_amount=None,
        purchase_center_price=None,
    )
    if price:
        for target, field in (
            ("avg_purchase_unit_cost", "unit_price"),
            ("purchase_price_basis_month", "basis_month"),
            ("purchase_price_basis_kind", "basis_kind"),
            ("excluded_purchase_trade_count", "excluded_trade_count"),
            ("excluded_purchase_quantity", "excluded_quantity"),
            ("excluded_purchase_amount", "excluded_amount"),
            ("original_purchase_quantity", "original_quantity"),
            ("original_purchase_amount", "original_amount"),
            ("purchase_center_price", "center_price"),
        ):
            values[target] = price[field]
    return values


def inventory_query(plan, io, cutoff, summaries):
    return product_lifecycle_sql(
        stock_codes=plan.stock_codes,
        cutoff_date=cutoff,
        basis_from=plan.basis_from,
        basis_to=plan.basis_to,
        stock_mode=plan.stock_mode,
        product_group_codes=plan.product_group_codes,
        product_di_codes=plan.product_di_codes,
        product_class_codes=plan.product_class_codes,
        include_first_outbound=False,
        snapshot_projection_only=True,
        exclude_management_only=True,
        io_scope=io,
        average_purchase_price=True,
        transaction_summary_json=json.dumps(summaries, default=str),
    )


def merge_projections(inputs, plan):
    r = runtime()
    latest_prices, returns, paid = {}, {}, defaultdict(int)
    monthly, diagnostics = [], defaultdict(int)
    days, customers = defaultdict(set), defaultdict(set)
    lower = r.snapshots._month_start_months_before(plan.basis_from, 9)[:6]
    for key, value in inputs.items():
        if not key.startswith("ct_projection:"):
            continue
        month = key.split(":", 2)[1]
        if not lower <= month <= plan.basis_to[:6]:
            continue
        cache = r.unpack(json.loads(value))
        part = cache["projection"]
        for code, price in part[6].items():
            if code not in latest_prices or month > latest_prices[code][0]:
                latest_prices[code] = month, price
        if month >= plan.basis_from[:6]:
            monthly.extend(part[0])
            for name, count in part[1].items():
                # Contract version is an identifier, not an additive count.
                if name == "diagnostic_contract_version":
                    diagnostics[name] = count
                else:
                    diagnostics[name] += count
            for code, dates in cache["days"].items():
                days[code].update(dates)
            for code, values in cache["customers"].items():
                customers[code].update(values)
            for code, quantity in part[4].items():
                paid[code] += quantity
            for code, values in part[5].items():
                target = returns.setdefault(
                    code, {"event_count": 0, "quantity": 0, "supply_amount": Decimal(0)}
                )
                for name, number in values.items():
                    target[name] += number
    if not diagnostics:
        empty = {}
        r120_facts_from_raw_chunks(
            (outbound_frame([]),),
            plan=plan,
            io_scope=resolve_saved_io_scope(
                plan.io_gu_codes, confirmed_trade_roles=True
            ),
            product_codes=set(),
            projection_result=empty,
        )
        diagnostics.update(empty["result"][1])
    monthly = sorted(
        (dict(row, **dict(diagnostics)) for row in monthly),
        key=lambda v: (v["month"], v["product_code"], v["stock_code"]),
    )
    return (
        monthly,
        dict(diagnostics),
        {k: len(v) for k, v in days.items()},
        {k: len(v) for k, v in customers.items()},
        dict(paid),
        returns,
        {k: v[1] for k, v in latest_prices.items()},
    )


def capture_ct(
    plan,
    stored,
    *,
    previous=None,
    bootstrap=False,
    timeout=120,
    cutoff=None,
    session_factory=None,
    authority_loader=None,
    scope_loader=None,
    progress=None,
):
    r = runtime()
    session_factory = session_factory or r.erp_snapshot_session
    authority_loader = (
        authority_loader or r.load_effective_company_classification_authority
    )
    scope_loader = scope_loader or r.snapshots.resolve_dashboard_profile_stock_scope
    old = checkpoint(previous)
    old_capture = json.loads(dict(previous.inputs)["capture"]) if old else {}
    qualifying_dates = not old or has_qualifying_dates(old_capture)
    if previous is not None and (
        previous.scope.company_id != plan.company_id
        or previous.scope.profile_fingerprint != plan.profile_fingerprint
        or previous.scope.stock_codes != plan.stock_codes
    ):
        raise SnapshotContractError(
            "CT_SCOPE_MISMATCH: previous company/Profile/stock differs"
        )
    if not old and not bootstrap:
        raise SnapshotContractError(
            "CT_BASELINE_REQUIRED: explicit --ct-bootstrap, never implicit full scan"
        )
    if old and bootstrap:
        raise SnapshotContractError("CT_BASELINE_EXISTS: bootstrap cannot be repeated")
    io = resolve_saved_io_scope(plan.io_gu_codes, confirmed_trade_roles=True)
    if io.unclassified_codes:
        raise SnapshotContractError("CT Saved I/O roles unconfirmed")
    before_settings = scope_loader(company_id=plan.company_id)
    expected = r.snapshots.build_frequency_snapshot_plan(
        company_id=plan.company_id,
        evaluation_month=plan.evaluation_month,
        **{
            k: getattr(before_settings, k)
            for k in (
                "stock_codes",
                "product_group_codes",
                "product_di_codes",
                "product_class_codes",
                "io_gu_codes",
                "stock_mode",
            )
        },
    )
    if expected != plan:
        raise SnapshotContractError(
            "CT_PROFILE_CHANGED: explicit scope migration required"
        )
    last = date(
        int(plan.evaluation_month[:4]),
        int(plan.evaluation_month[4:]),
        calendar.monthrange(
            int(plan.evaluation_month[:4]), int(plan.evaluation_month[4:])
        )[1],
    )
    cutoff = cutoff or min(last, r.snapshots.kst_today()).strftime("%Y%m%d")
    as_of = date(int(cutoff[:4]), int(cutoff[4:6]), int(cutoff[6:]))
    authority = authority_loader(company_id=plan.company_id, as_of=as_of)
    if authority.status not in {
        r.ClassificationStatus.READY,
        r.ClassificationStatus.UNMAPPED,
    }:
        raise SnapshotContractError("CT_CLASSIFICATION_UNAVAILABLE")
    if progress:
        progress("stage=ct_cached_index phase=start")
    index_started = time.perf_counter()
    index = TradeIndex(previous if old else None)
    index_ms = round((time.perf_counter() - index_started) * 1000, 3)
    affected = set()
    changed_products = set()
    changes_count = defaultdict(int)
    inputs = dict(previous.inputs) if old else {}
    months = tuple(s.materialization.basis_month for s in stored)
    if not months:
        raise SnapshotContractError("CT approved baseline missing")
    with session_factory(plan.company_id, timeout, progress) as session:
        meta = metadata(session)
        meta["calculation"] = digest(
            "".join(
                inspect.getsource(function)
                for function in (
                    r110_facts_from_raw,
                    r120_facts_from_raw_chunks,
                    reconstruct_purchase_prices,
                    transaction_sql,
                    inbound_selected,
                    outbound_selected,
                    product_summary,
                    lifecycle_summary,
                    inventory_query,
                    product_lifecycle_sql,
                    merge_projections,
                    r.snapshots._python_product_statistics_projection_chunks,
                    r.snapshots._aggregate_product_statistics_event_chunks,
                    r.snapshots._stream_decimal,
                )
            )
        )
        if old:
            validate_cursor(old, meta, session.target_fingerprint)
        master = session.query(
            "ct_product_membership",
            *monthly_product_universe_sql(
                plan, include_attributes=True, include_ct_attributes=True
            ),
        )
        products = tuple(
            sorted(
                (str(row["product_code"]), canonical(r.pack(row)))
                for row in master.to_dict("records")
            )
        )
        codes = product_authority(products)
        previous_products = dict(previous.products) if old else {}
        changed_products.update(
            c for c, value in products if previous_products.get(c) != value
        )
        membership_changes = set(previous_products) ^ set(codes)
        old_raw = product_authority(previous.products) if old else {}
        membership_changes.update(
            code for code in set(old_raw) & set(codes) if old_raw[code] != codes[code]
        )
        changed_products.update(membership_changes)
        for source in TABLES:
            frame = session.query(
                "ct_" + source + ("_changes" if old else "_baseline"),
                transaction_sql(source, changes=bool(old)),
                {"ct_after": old["version"], "ct_upper": meta["version"]}
                if old
                else {},
            )
            seen = set()
            for values in frame.itertuples(index=False, name=None):
                row = dict(zip(frame.columns, values))
                key = identity(source, row)
                if key in seen:
                    raise SnapshotContractError("CT_DUPLICATE_KEY")
                seen.add(key)
                operation = row.pop("ct_operation", "I")
                version = row.pop("ct_version", None)
                created = row.pop("ct_creation_version", None)
                if old and (
                    operation not in {"I", "U", "D"}
                    or type(version) is not int
                    or not old["version"] < version <= meta["version"]
                ):
                    raise SnapshotContractError("CT_INVALID_CHANGE_VERSION")
                prior = index.remove(source, key)
                new_since_cursor = (
                    old
                    and type(created) is int
                    and old["version"] < created <= meta["version"]
                )
                if operation == "U" and prior is None and not new_since_cursor:
                    raise SnapshotContractError(
                        "CT_UPDATE_WITHOUT_BASELINE: old product/month cannot be inferred"
                    )
                for item in (prior, row if operation != "D" else None):
                    if item:
                        code = item["product_code"]
                        if not code:
                            raise SnapshotContractError(
                                "CT_MISSING_PRODUCT_BEFORE_IMAGE"
                            )
                        day = item[
                            "purchase_date" if source == "R110" else "outbound_date"
                        ]
                        affected.add((source, str(day)[:6], code))
                        changed_products.add(code)
                if operation == "D" and prior is None and not new_since_cursor:
                    raise SnapshotContractError(
                        "CT_DELETE_WITHOUT_BASELINE: no silent inference"
                    )
                if operation != "D":
                    # Validate all payload numeric values before checkpoint advancement.
                    r.pack(row)
                    index.put(source, key, row)
                changes_count[source + "_" + operation] += 1
        newly_included = set(codes) - set(previous_products)
        new_months = (set(months) | {plan.basis_to[:6]}) - (
            set(previous.scope.months) if old else set()
        )
        if old:
            # An already evaluated empty month is complete evidence too.
            old_computed = old_capture["plan"]["basis_to"][:6]
            new_months = {month for month in new_months if month > old_computed}
        affected.update(
            p
            for p in index.partitions
            if p[2] in (newly_included | membership_changes) or p[1] in new_months
        )
        prior_facts = list(previous.facts) if old else []
        if old:
            prior_facts += [
                fact_from_payload(f)
                for f in old_capture["pending_facts"]
            ]
        valid_months = set(months) | {plan.basis_to[:6]}
        facts = [
            f
            for f in prior_facts
            if f.product_code in codes
            and f.basis_month in valid_months
            and (f.source_kind, f.basis_month, f.product_code) not in affected
        ]
        if progress:
            progress("stage=ct_partition_reduce phase=start")
        started = time.perf_counter()
        recomputed = []
        for source, month, code in sorted(affected):
            rows = list(index.partitions.get((source, month, code), {}).values())
            if source == "R110" and code in codes and month in valid_months:
                facts.extend(
                    r110_facts_from_raw(
                        (v for v in rows if inbound_selected(v, plan, io, codes)),
                        months={month},
                        price_codes=set(io.price_codes),
                        qualifying_dates=qualifying_dates,
                    )
                )
                recomputed.append((source, month, code))
            elif source == "R120":
                frame = outbound_frame(
                    v for v in rows if outbound_selected(v, plan, codes, io)
                )
                month_plan = replace(
                    plan,
                    basis_from=month + "01",
                    basis_to=month
                    + f"{calendar.monthrange(int(month[:4]), int(month[4:]))[1]:02}",
                )
                projected = {}
                new_facts = r120_facts_from_raw_chunks(
                    (frame,),
                    plan=month_plan,
                    io_scope=io,
                    product_codes=codes,
                    projection_result=projected,
                    qualifying_dates=qualifying_dates,
                )
                if month in valid_months:
                    facts.extend(new_facts)
                    recomputed.append((source, month, code))
                frames = projected.get("frames", [])
                days, customers = defaultdict(set), defaultdict(set)
                for frame in frames:
                    for row in frame.loc[frame.row_kind.eq("event")].to_dict("records"):
                        if row["mapping_count"] == 1:
                            days[row["product_code"]].add(row["outbound_date"])
                            customers[row["product_code"]].add(row["vendor_code"])
                inputs[f"ct_projection:{month}:{code}"] = canonical(
                    r.pack(
                        {
                            "projection": projected["result"],
                            "days": {k: sorted(v) for k, v in days.items()},
                            "customers": {k: sorted(v) for k, v in customers.items()},
                        }
                    )
                )
        seed = r.snapshots._month_start_months_before(plan.basis_from, 4)[:6]
        old_seed = (
            json.loads(dict(previous.inputs)["capture"]).get("r110_seed_month")
            if old
            else None
        )
        tail_products = codes if seed != old_seed else set(codes) & changed_products
        if old_seed and old_seed != seed:
            facts = [
                f
                for f in facts
                if not (
                    f.source_kind == "R110"
                    and f.row_kind == "PRICE_TAIL"
                    and f.basis_month == old_seed
                    and str(f.last_purchase_date or "")[:6] != old_seed
                )
            ]
        # A historical deletion can change the fallback; query no live old rows.
        facts = [
            f
            for f in facts
            if not (
                f.source_kind == "R110"
                and f.row_kind == "PRICE_TAIL"
                and f.basis_month == seed
                and f.product_code in tail_products
            )
        ]
        for code in sorted(tail_products):
            facts.extend(
                r110_facts_from_raw(
                    (
                        v
                        for v in index.product_rows("R110", code)
                        if inbound_selected(v, plan, io, codes)
                    ),
                    months=set(),
                    price_codes=set(io.price_codes),
                    seed_month=seed,
                )
            )
        for code in changed_products & set(codes):
            inputs["ct_lifecycle:" + code] = canonical(
                r.pack(product_summary(index, code, plan, io))
            )
        for key in list(inputs):
            if key.startswith("ct_lifecycle:") and key.split(":", 1)[1] not in codes:
                del inputs[key]
        prices = reconstruct_purchase_prices(
            tuple(facts),
            three_month_from=plan.basis_from[:6],
            six_month_from=r.snapshots._month_start_months_before(plan.basis_from, 3)[
                :6
            ],
            basis_month=plan.basis_to[:6],
            product_codes=sorted(codes),
        )
        summaries = [
            lifecycle_summary(
                code,
                r.unpack(json.loads(inputs["ct_lifecycle:" + code])),
                json.loads(value),
                prices.get(code),
                plan,
                cutoff,
            )
            for code, value in products
        ]
        reduce_ms = round((time.perf_counter() - started) * 1000, 3)
        lifecycle = session.query(
            "ct_stock_lifecycle", *inventory_query(plan, io, cutoff, summaries)
        )
        target = session.target_fingerprint
        metrics = dict(session.metrics)
        metrics.update(
            erp_source_select_count=len(session.metrics)
            + session.metadata_select_count,
            changed_keys=dict(changes_count),
            recomputed_partitions=recomputed,
            changed_partition_count=len(recomputed),
            python_index_ms=index_ms,
            python_reduce_ms=reduce_ms,
            bootstrap=not bool(old),
            source_full_scan_count=2 if not old else 0,
        )
    if (
        authority_loader(company_id=plan.company_id, as_of=as_of) != authority
        or scope_loader(company_id=plan.company_id) != before_settings
    ):
        raise SnapshotContractError("SOURCE_CHANGED: central CT inputs changed")
    if progress:
        progress("stage=ct_capture_integrity phase=start")
    finalize_started = time.perf_counter()
    inputs["ct_checkpoint"] = canonical(
        {"contract": CONTRACT, **meta, "target": target}
    )
    inputs["capture"] = canonical(
        {
            "contract": r.CAPTURE_CONTRACT,
            **({"qualifying_dates": QUALIFYING_DATE_CONTRACT} if qualifying_dates else {}),
            "isolation": "SNAPSHOT",
            "cutoff": cutoff,
            "plan": r.pack(asdict(plan)),
            "target_fingerprint": target,
            "r110_seed_month": seed,
            "source1": r.frame_pack(lifecycle),
            "source1_signature": r.query_signature(
                *r.lifecycle_query(plan, io, cutoff)
            ),
            "source2_signature": r.query_signature(
                *r.snapshots.product_statistics_raw_event_stream_sql(plan, io_scope=io)
            ),
            "source2_columns": list(outbound_frame([]).columns),
            "classification": r.pack(asdict(authority)),
            "projection": r.pack(merge_projections(inputs, plan)),
            "pending_facts": [
                fact_payload(f) for f in facts if f.basis_month not in months
            ],
            "legacy_history_audit": "Before CT baseline, transaction history is unknown",
        }
    )
    state = RevisionState(
        RevisionScope(
            plan.company_id,
            plan.evaluation_month,
            plan.profile_fingerprint,
            io.fingerprint(plan.profile_fingerprint),
            plan.stock_codes,
            months,
        ),
        tuple(
            BasePin(
                s.materialization.basis_month,
                s.manifest_id,
                s.generation_no,
                s.materialization.checksum,
            )
            for s in stored
        ),
        products,
        tuple(f for f in facts if f.basis_month in months),
        tuple(index.evidence(codes)),
        "change_tracking",
        tuple(sorted(inputs.items())),
    )
    state.validate()
    metrics["python_capture_integrity_ms"] = round(
        (time.perf_counter() - finalize_started) * 1000, 3
    )
    return state, metrics


def source_rows(state, source, plan):
    codes = product_authority(state.products)
    io = resolve_saved_io_scope(plan.io_gu_codes, confirmed_trade_roles=True)
    lower = runtime().snapshots._month_start_months_before(plan.basis_from, 9)
    for trade in state.trades:
        if trade.source == source:
            row = runtime().unpack(json.loads(trade.payload_json)["row"])
            if (
                source == "R120"
                and lower <= row["outbound_date"] <= plan.basis_to
                and outbound_selected(row, plan, codes, io)
            ):
                yield row


def semantic_checksum(state):
    # Global CT versions can advance because unrelated tables commit. They are
    # checkpoint evidence, not a change to the fixed Snapshot inputs.
    return replace(
        state, inputs=tuple((k, v) for k, v in state.inputs if k != "ct_checkpoint")
    ).checksum


def verify_stored_facts(plan, state):
    """Independent re-reduction of immutable raw evidence, not another ERP scan."""
    r = runtime()
    io = resolve_saved_io_scope(plan.io_gu_codes, confirmed_trade_roles=True)
    codes = product_authority(state.products)
    inputs = dict(state.inputs)
    capture = json.loads(inputs["capture"])
    qualifying_dates = has_qualifying_dates(capture)
    index = TradeIndex(state)
    valid = set(state.scope.months) | {plan.basis_to[:6]}
    expected = []
    for code in sorted(codes):
        if (
            canonical(r.pack(product_summary(index, code, plan, io)))
            != inputs["ct_lifecycle:" + code]
        ):
            raise SnapshotContractError(
                "CALCULATION_MISMATCH: CT lifecycle summary differs from raw evidence"
            )
        expected.extend(
            r110_facts_from_raw(
                (
                    v
                    for v in index.product_rows("R110", code)
                    if inbound_selected(v, plan, io, codes)
                ),
                months=valid,
                price_codes=set(io.price_codes),
                seed_month=capture["r110_seed_month"],
                qualifying_dates=qualifying_dates,
            )
        )
    for (source, month, _code), rows in sorted(index.partitions.items()):
        if source != "R120" or month not in valid:
            continue
        frame = outbound_frame(
            v for v in rows.values() if outbound_selected(v, plan, codes, io)
        )
        p = replace(
            plan,
            basis_from=month + "01",
            basis_to=month
            + f"{calendar.monthrange(int(month[:4]), int(month[4:]))[1]:02}",
        )
        expected.extend(
            r120_facts_from_raw_chunks(
                (frame,), plan=p, io_scope=io, product_codes=codes,
                qualifying_dates=qualifying_dates,
            )
        )
    from app.services.monthly_io_components import whole_checksum

    actual = (*state.facts, *(fact_from_payload(v) for v in capture["pending_facts"]))
    if whole_checksum(expected) != whole_checksum(actual):
        raise SnapshotContractError(
            "CALCULATION_MISMATCH: CT Fact differs from independent raw reduction"
        )
