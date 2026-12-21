"""Opt-in, in-memory analysis of one verified result. No routing or model execution."""
from __future__ import annotations

from copy import deepcopy
from datetime import date
from decimal import Decimal, ROUND_HALF_UP, localcontext
import hashlib
import json
import logging
import re
from numbers import Integral
from secrets import token_hex
from time import perf_counter

import pandas as pd

from app.services import erp_table_query_service as query
from app.services.order_inbound_comparison_nlq import _period
from app.sims.meta.erp_table_feature_registry import get_action_spec
from app.ui import chat_middleware as chat, sims_analysis_profiles as profiles
from .analysis_facts import build_whole_table_facts, fit_analysis_context
from .generic import _apply_numeric_mask, _text_predicate
from .time_grouping import derive_current_table_time_grouping, sort_time_groups

_LOG = logging.getLogger("ssai")
_COMPARE = ("==", "!=", ">", ">=", "<", "<=")
_PERIODS = ("일자", "요일", "주", "월")
_LIMIT = 12000


def _require(ok):
    if not ok:
        raise ValueError("Unsupported or invalid analysis request")


def _object(required, **fields):
    return dict(type="object", properties=fields, required=required, additionalProperties=False)


def _tool(name, description, params):
    return dict(type="function", function=dict(name=name, description=description, parameters=params))


_STRING = {"type": "string"}
_SCOPE = dict(type="string", description="selected or a previous filter evidence id")
_LIST = dict(type="array", items=_STRING, minItems=1, maxItems=6)
_PREDICATE = _object(
    ["column", "op", "values"], column=_STRING,
    op=dict(type="string", enum=["contains", "in", *_COMPARE]), values={**_LIST, "maxItems": 20},
)
TOOLS = (
    _tool("filter", "Same name column: contains OR; same code column: in. Other predicates: AND.",
          _object(["scope", "conditions"], scope=_SCOPE,
                  conditions=dict(type="array", items=_PREDICATE, minItems=1, maxItems=8))),
    _tool("aggregate", "Full scope totals or grouped metrics. Optional rank_by must be one requested metric.",
          _object(["scope", "metrics"], scope=_SCOPE, metrics=_LIST,
                  group_by={**_LIST, "maxItems": 3}, period=dict(type="string", enum=list(_PERIODS)),
                  rank_by=_STRING, order=dict(type="string", enum=["asc", "desc"]),
                  top=dict(type="integer", minimum=1, maximum=20))),
    _tool("leader_share", "Only AFTER seeing descending rank results. Share of each leader in the full ranked scope.",
          _object(["rank_id", "metric"], rank_id=_STRING, metric=_STRING)),
)


def _version(frame):
    # A stash key alone cannot detect replacement or an in-place change.
    digest = hashlib.sha256(str(tuple(frame.dtypes)).encode())
    # .loc aligns saved masks by label. Bind the ordered index once per frame.
    index = frame.index
    dtypes = tuple(index.dtypes) if isinstance(index, pd.MultiIndex) else (index.dtype,)
    digest.update(repr((type(index), tuple(index.names), dtypes)).encode())
    # pandas may hash mixed object labels such as 1 and "1" identically.
    labels = index.map(repr) if index.inferred_type.startswith("mixed") else index
    digest.update(pd.util.hash_pandas_object(labels, index=False).values.tobytes())
    for col in frame:
        digest.update(pd.util.hash_pandas_object(frame[col], index=False).values.tobytes())
    return digest.hexdigest()


def _stats(series, action):
    return build_whole_table_facts(
        series.to_frame(), action=action, query="", exact_roles={"amount": series.name, "date": None},
    )["numeric_metrics"][series.name]


class TableTools:
    """Server-owned selection and evidence. Never instantiate from model arguments."""

    def __init__(self, item, meta):
        self._key = meta["table_key"]
        self._action = chat._canonical_sims_action(item, meta)
        self._meta = deepcopy({k: meta.get(k) for k in (
            "query_scope", "source_room_id", "table_key", "row_count_total", "source_table_key",
            "full_source_verified", "current_table_followup", "analysis_roles", "query_summary",
        )})
        if not self._key or item.get("table_key", self._key) != self._key:
            raise PermissionError("Selection mismatch")
        self._frame, proof = self._resolve()
        self._proof = deepcopy(proof)
        self._version = _version(self._frame)
        self._profile = profiles.build_sims_analysis_profile(self._action, columns=list(self._frame))
        self._title = profiles.sanitize_llm_text(item.get("title") or self._action)
        self._columns = self._schema(proof["analysis_roles"])
        self._id = token_hex(6)
        self._facts = {}
        # Some ledgers also carry opening, subtotal and closing rows.
        mask = None
        if rule := proof["analysis_roles"].get("row_filter"):
            col, include = rule
            _require(col in self._columns and include)
            mask = self._frame[col].isin(include)
        self._masks = {"selected": mask}
        self._eligible = len(self._frame) if mask is None else int(mask.sum())
        _LOG.info("[analysis.tools] selection=%s rows=%d eligible=%d source_call_count=0",
                  self._id, len(self._frame), self._eligible)

    def _resolve(self):
        meta = self._meta
        state = chat.st.session_state
        proof = state.get("__sims_export_table_provenance_by_key", {}).get(self._key)
        scope = meta["query_scope"]
        spec = get_action_spec(self._action)
        if not (spec and spec[0].result_analysis_enabled and query.scoped_action(self._action)
                and scope and proof and meta["full_source_verified"] is True
                and self._key != meta["source_table_key"] and not proof.get("limit_hit")
                and meta["source_room_id"] and meta["source_room_id"] == state.get("current_room")
                and proof.get("room_id") == meta["source_room_id"]
                and proof.get("action") == self._action and proof.get("table_key") == self._key
                and all(proof.get(k) == meta[k] for k in (
                    "query_scope", "source_room_id", "row_count_total", "full_source_verified", "source_table_key"))
                and (meta["analysis_roles"] or {}) == proof.get("analysis_roles")
                and bool(meta["current_table_followup"]) == bool(meta["source_table_key"])
                and all(proof.get(k) == str(scope[k]) for k in ("user_id", "company_id"))
                and query.allow_result(self._action, meta)):
            raise PermissionError("Unverified selection or scope")
        source = chat._resolve_payload_full_download_source({"action": self._action}, meta)
        frame = source["df"]
        if not (isinstance(frame, pd.DataFrame) and source["provenance_status"] == "verified"
                and source["source_table_key"] == self._key
                and source["source_status"] == "full" and frame.columns.is_unique
                and len(frame) == proof.get("rows") == meta["row_count_total"]
                and list(frame) == proof.get("columns")):
            raise PermissionError("Incomplete result")
        return frame, proof

    def _check(self):
        frame, proof = self._resolve()
        if frame is not self._frame or proof != self._proof or _version(frame) != self._version:
            raise PermissionError("Expired result")

    def _schema(self, roles):
        # No inference of additivity from dtype or a substring of the label.
        schema = {}
        for name in self._frame:
            if profiles.is_sensitive_llm_column(name, profile_id=self._profile["profile_id"]):
                continue
            s = self._frame[name]
            if name in roles.get("codes", ()):
                role, unit = "code", ""
            elif name == roles.get("date"):
                role, unit = "date", "YYYY-MM-DD"
            elif name in roles.get("dimensions", ()):
                role, unit = "name", ""
            elif name in (roles.get("amounts") or [roles.get("amount")]):
                role, unit = "amount", "원"
            elif name in roles.get("quantities", ()):
                role, unit = "quantity", "개"
            else:
                continue
            if role in ("amount", "quantity"):
                if not pd.api.types.is_integer_dtype(s) and not all(
                    isinstance(v, (Integral, Decimal)) and not isinstance(v, bool)
                    and (not isinstance(v, Decimal) or v.is_finite()) and v == int(v)
                    for v in s.dropna()
                ):
                    continue
            elif role in ("code", "name") and not all(isinstance(v, str) for v in s.dropna().unique()):
                continue
            ops = {"name": ["contains"], "code": ["in"]}.get(role, list(_COMPARE))
            schema[name] = dict(role=role, unit=unit, dtype=str(s.dtype), operators=ops)
        return schema

    def describe(self, question):
        self._check()
        metrics = ["rows"]
        for col, info in self._columns.items():
            if info["role"] == "code":
                metrics.append("distinct:" + col)
            elif info["role"] in ("amount", "quantity"):
                metrics.extend(op + ":" + col for op in ("sum", "mean", "min", "max", "count"))
        context = dict(title=self._title, rows=len(self._frame), columns=deepcopy(self._columns),
                       eligible_rows=self._eligible, metrics=metrics, purpose=self._profile["screen_purpose"],
                       split_by=next((c for c in self._columns if c == self._proof["analysis_roles"].get("split")), None),
                       conditions=profiles.build_query_scope_summary(meta=self._meta, profile=self._profile),
                       question=profiles.sanitize_llm_text(question), tools=[t["function"]["name"] for t in TOOLS])
        _require(fit_analysis_context(context, _LIMIT) == context)
        return context

    def _filter(self, mask, conditions):
        _require(isinstance(conditions, list) and 1 <= len(conditions) <= 8)
        text_masks = {}
        for term in conditions:
            _require(isinstance(term, dict) and set(term) == {"column", "op", "values"})
            col, op, values = term["column"], term["op"], term["values"]
            _require(isinstance(col, str) and col in self._columns and isinstance(values, list)
                     and 1 <= len(values) <= 20 and all(isinstance(v, str) and v.strip() == v
                                                     and 0 < len(v) <= 100 for v in values))
            role = self._columns[col]["role"]
            _require(op in self._columns[col]["operators"])
            s = self._frame[col]
            if role in ("name", "code"):
                if col not in text_masks:
                    text_masks[col] = pd.Series(False, index=s.index)
                for value in dict.fromkeys(values):
                    text_masks[col] |= _text_predicate(s, value, code=role == "code", quoted=True)
                continue
            else:
                _require(len(values) == 1)
                if role == "date":
                    bound = date.fromisoformat(values[0]).isoformat()
                    s = derive_current_table_time_grouping(s, "day").replace("", pd.NA)
                else:
                    _require(re.fullmatch(r"-?\d{1,38}(\.\d{1,12})?", values[0]))
                    bound = Decimal(values[0])
                    s = s.astype(object)
                keep = pd.Series(False, index=s.index)
                valid = s.notna()
                keep.loc[valid] = _apply_numeric_mask(s[valid], op, bound)
            mask = keep if mask is None else mask & keep
        for keep in text_masks.values():
            mask = keep if mask is None else mask & keep
        return mask

    def _aggregate(self, mask, args):
        groups, metrics = args.get("group_by", []), args["metrics"]
        period, rank = args.get("period"), args.get("rank_by")
        order, top = args.get("order", "desc"), args.get("top", 20)
        _require(isinstance(groups, list) and len(groups) <= 3 and ("group_by" not in args or groups)
                 and all(isinstance(g, str) and g in self._columns
                         and self._columns[g]["role"] in ("code", "name") for g in groups)
                 and len(groups) == len(set(groups)) and isinstance(metrics, list) and 1 <= len(metrics) <= 6
                 and all(isinstance(m, str) for m in metrics) and len(metrics) == len(set(metrics))
                 and ("period" not in args or period in _PERIODS)
                 and ("rank_by" not in args or rank in metrics and (groups or period))
                 and (rank or not {"order", "top"}.intersection(args))
                 and order in ("asc", "desc") and type(top) is int and 1 <= top <= 20)
        columns = list(groups)
        units = {}
        for metric in metrics:
            if metric == "rows":
                units[metric] = "행"
                continue
            op, _, col = metric.partition(":")
            info = self._columns.get(col, {})
            _require((op == "distinct" and info.get("role") == "code")
                     or (op in ("sum", "mean", "min", "max", "count")
                         and info.get("role") in ("amount", "quantity")))
            units[metric] = {"count": "유효행", "distinct": "고유코드"}.get(op, info["unit"])
            columns.append(col)
        roles = self._proof["analysis_roles"]
        if period:
            day = roles.get("date")
            _require(self._columns.get(day, {}).get("role") == "date" and period not in groups)
            columns.append(day)
        split = roles.get("split")
        if split:
            _require(split in self._columns)
            columns.append(split)
        frame = self._frame if mask is None else self._frame.loc[mask, list(dict.fromkeys(columns))]
        if split and any(m.startswith(("sum:", "mean:")) for m in metrics):
            _require(split in groups or frame[split].nunique(dropna=False) <= 1)
            _require(not rank or not rank.startswith("sum:") or frame[split].nunique(dropna=False) <= 1)
        keys = [frame[g].astype("string").str.strip() for g in groups]
        labels = list(groups)
        if period:
            keys.append(_period(frame[day], period))
            labels.append(period)

        def reduce(part):
            cache, result = {}, {}
            for metric in metrics:
                op, _, col = metric.partition(":")
                if op == "rows":
                    value = len(part)
                elif op == "distinct":
                    value = int(part[col].astype("string").str.strip().replace("", pd.NA).nunique())
                else:
                    if col not in cache:
                        cache[col] = _stats(part[col], self._action)
                    facts = cache[col]
                    n = facts["valid_count"]
                    if op == "mean":
                        value = str(Decimal(facts["sum"]) / n) if n else None
                    else:
                        value = n if op == "count" else facts[op]
                result[metric] = value
            return result

        records = []
        if keys:
            if mask is None:
                frame = frame.loc[:, list(dict.fromkeys(columns))]
            grouped = frame.groupby(keys, dropna=False, sort=False, observed=True)
            _require(grouped.ngroups <= (1000 if rank else 20))
            for key, part in grouped:
                values = key if isinstance(key, tuple) else (key,)
                label = {k: None if pd.isna(v) else profiles.sanitize_llm_text(str(v), label=k)
                         for k, v in zip(labels, values)}
                records.append(dict(group=label, values=reduce(part)))
        else:
            records.append(dict(group={}, values=reduce(frame)))
        total = len(records)
        result = dict(rows=len(frame), units=units, groups=total, records=records)
        if rank:
            valid = [r for r in records if r["values"][rank] is not None]
            valid.sort(key=lambda r: Decimal(r["values"][rank]), reverse=order == "desc")
            if rank.startswith("sum:") or rank == "rows":
                result["denominator"] = sum(r["values"][rank] for r in valid) if valid else None
                result["complete"] = len(valid) == total and all(r["values"][rank] >= 0 for r in valid) and (
                    rank == "rows" or not frame[rank.partition(":")[2]].isna().any())
            previous = None
            result.update(rank_by=rank, order=order, excluded_nulls=total-len(valid), records=[])
            for i, row in enumerate(valid, 1):
                if row["values"][rank] != previous:
                    position, previous = i, row["values"][rank]
                if position > top:
                    break
                row["rank"] = position
                result["records"].append(row)
        elif period and records:
            positions = pd.DataFrame({period: [r["group"][period] for r in records], "_i": range(total)})
            result["records"] = [records[i] for i in sort_time_groups(positions, period)["_i"]]
        _require(len(result["records"]) <= 20)
        return result

    def call(self, name, args):
        """Execute one requested operation. Only a receipt from this selection can be referenced."""
        start = perf_counter()
        allowed = False
        tool = next((t["function"] for t in TOOLS if t["function"]["name"] == name), None)
        try:
            self._check()
            allowed = True
            _require(tool and isinstance(args, dict))
            schema = tool["parameters"]
            _require(set(schema["required"]) <= args.keys() <= schema["properties"].keys())
            _require(len(self._facts) < 32)
            with localcontext() as ctx:
                ctx.prec = 60
                if name == "leader_share":
                    parent = args["rank_id"]
                    _require(isinstance(parent, str) and parent in self._facts)
                    data = self._facts[parent]["result"]
                    metric = args["metric"]
                    _require(data.get("order") == "desc" and data["rank_by"] == metric
                             and data.get("complete") and data["denominator"] > 0)
                    den = data["denominator"]
                    result = dict(rows=data["rows"], denominator=den, unit=data["units"][metric],
                                  leaders=[dict(group=r["group"], numerator=r["values"][metric],
                                                percent=str((Decimal(r["values"][metric])*100/den)
                                                            .quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)))
                                           for r in data["records"] if r["rank"] == 1])
                else:
                    parent = args["scope"]
                    _require(isinstance(parent, str) and parent in self._masks)
                    mask = self._masks[parent]
                    if mask is not None and not mask.index.identical(self._frame.index):
                        raise PermissionError("Expired result")
                    if name == "filter":
                        mask = self._filter(mask, args["conditions"])
                        result = {"rows": int(mask.sum())}
                    else:
                        result = self._aggregate(mask, args)
            self._check()
            receipt = token_hex(6)
            _require(len(json.dumps(result, ensure_ascii=False, allow_nan=False)) <= _LIMIT)
            self._facts[receipt] = dict(tool=name, parent=parent, args=deepcopy(args), result=result,
                                        table=self._key, source=self._proof.get("source_table_key") or self._key,
                                        version=self._version, total=len(self._frame), eligible=self._eligible)
            if name == "filter":
                self._masks[receipt] = mask
            return dict(id=receipt, **deepcopy(result))
        finally:
            _LOG.info("[analysis.tools] selection=%s rows=%d tool=%s authorized=%s elapsed_ms=%.1f source_call_count=0",
                      self._id, len(self._frame), name if tool else "invalid", allowed, (perf_counter()-start)*1000)
