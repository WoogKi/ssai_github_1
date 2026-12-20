"""Shared read-only query/result helpers for registered ERP table features."""

from __future__ import annotations

from calendar import monthrange
from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import re
import os
import logging
import hashlib
from time import perf_counter
from dataclasses import dataclass
from typing import Any, Iterable
from uuid import uuid4

import pandas as pd

from app.services.rddbc_io_common import build_result_payload, like_value, normalize_top


_detail_stage = ContextVar("detail_query_stage", default=None)
_ascii_text_binding = ContextVar("ascii_text_binding", default=False)
_query_request_id = ContextVar("erp_query_request_id", default="")
_query_source = ContextVar("erp_query_source", default="bound_select")
SLOW_OPERATION_SECONDS = 1.0


@contextmanager
def query_source(name):
    """Attach a static source role, never a search value, to SQL diagnostics."""
    if not re.fullmatch(r"[a-z_]+(?:\.[a-z_]+)*", name):
        raise ValueError("SQL 원천 진단 이름을 확인해 주세요.")
    token = _query_source.set(name)
    try:
        yield
    finally:
        _query_source.reset(token)


@contextmanager
def ascii_text_bindings():
    """Keep ASCII ERP keys seekable against char/varchar; Unicode names stay Unicode."""
    token = _ascii_text_binding.set(True)
    try:
        yield
    finally:
        _ascii_text_binding.reset(token)


def prepare_ascii_text_bindings(cursor, params):
    """Reuse the char/varchar key contract without coercing Unicode search values."""
    import pyodbc

    cursor.setinputsizes([
        (pyodbc.SQL_VARCHAR, max(1, len(value)), 0)
        if isinstance(value, str) and value.isascii() else None
        for value in params
    ])


@contextmanager
def observe_detail_query(observer, *, request_id=None):
    token = _detail_stage.set(observer)
    request_token = _query_request_id.set(request_id) if request_id is not None else None
    try:
        yield
    finally:
        _detail_stage.reset(token)
        if request_token is not None:
            _query_request_id.reset(request_token)


def _stage(name):
    if callback := _detail_stage.get():
        callback(name)


class BoundSelectError(RuntimeError):
    """Public message and allowlisted driver diagnostics; never retain SQL or bindings in logs."""

    def __init__(self, exc):
        super().__init__("ERP 조회 연결 또는 응답을 확인해 주세요.")
        self.error_class = type(exc).__name__
        args = getattr(exc, "args", ())
        self.sqlstate = str(args[0]) if args and re.fullmatch(r"[A-Z0-9]{5}", str(args[0])) else ""
        number = re.search(r"\((-?\d{1,10})\)\s*(?=\(SQL|;|$)", str(args[1])) if self.sqlstate and len(args) > 1 else None
        self.sql_error_number = number[1] if number else ""


def execute_bound_select(sql: str, params: Iterable[Any], *, company_id=None, prepare=None) -> pd.DataFrame:
    """Execute a SELECT with driver-bound values.

    SQL identifiers are owned by feature code. Only values are accepted here.
    """
    if company_id is not None:
        from app.services.ssai_auth_service import connect_company_db
        started = checkpoint = perf_counter()
        phase, phases, rows = "source_connect", {}, None
        query_id = fingerprint = None
        template_sql = sql
        logger = logging.getLogger("ssai")

        def diagnostic(event, error=None):
            nonlocal query_id, fingerprint
            elapsed = perf_counter()-started
            level = (logging.ERROR if error is not None else logging.WARNING
                     if event == "finish" and elapsed >= SLOW_OPERATION_SECONDS else logging.DEBUG)
            if not logger.isEnabledFor(level):
                return
            if fingerprint is None:
                query_id = uuid4().hex
                fingerprint = hashlib.sha256(re.sub(r"\s+", " ", str(template_sql)).strip().encode()).hexdigest()
            logger.log(level, "[erp.sql] request_id=%s query_id=%s company_id=%s source=%s "
                        "fingerprint=%s event=%s stage=%s elapsed_ms=%.3f stages_ms=%s "
                        "rows=%s sql_timeout_s=10 error_class=%s sqlstate=%s",
                        _query_request_id.get(), query_id, company_id, _query_source.get(), fingerprint,
                        "slow" if level == logging.WARNING else event, phase, elapsed*1000, phases, rows,
                        getattr(error, "error_class", ""), getattr(error, "sqlstate", ""))

        def stage(name):
            nonlocal phase, checkpoint
            now = perf_counter()
            phases[phase] = round((now-checkpoint)*1000, 3)
            phase, checkpoint = name, now
            _stage(name)

        diagnostic("start")
        try:
            _stage("source_connect")
            with closing(connect_company_db(company_id)) as db:
                db.timeout = 10
                with closing(db.cursor()) as cursor:
                    missing = ()
                    if prepare is not None:
                        stage("source_schema")
                        sql, missing = prepare(cursor)
                    params = tuple(params)
                    if _ascii_text_binding.get():
                        prepare_ascii_text_bindings(cursor, params)
                    stage("execute")
                    diagnostic("execute")
                    cursor.execute(sql, *params)
                    stage("fetch")
                    frame = pd.DataFrame([tuple(row) for row in cursor.fetchall()],
                                         columns=[c[0] for c in cursor.description], dtype=object)
                    if missing:
                        frame.attrs["unavailable_columns"] = missing
                    rows = len(frame)
                    phases[phase] = round((perf_counter()-checkpoint)*1000, 3)
                    diagnostic("finish")
                    return frame
        except Exception as exc:
            error = BoundSelectError(exc)
            phases[phase] = round((perf_counter()-checkpoint)*1000, 3)
            diagnostic("error", error)
            raise error from None
    from app.db.mssql_client import query_to_df

    return query_to_df(str(sql), tuple(params))


def export_top() -> int:
    try:
        return max(1, int(os.getenv("SIMS_EXPORT_MAX_ROWS", "100000") or 100000))
    except Exception:
        return 100000


def _positive_env(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, str(default)) or default))
    except Exception:
        return int(default)


@dataclass(frozen=True)
class RegisteredQueryLimits:
    display_top: int
    display_limit_rows: int
    display_limit_source: str
    requested_display_top: int | None
    source_top: int
    export_limit_rows: int
    source_safety_limit_rows: int
    source_limit_source: str


def registered_query_limits(
    params: dict[str, Any],
    *,
    display_context: str = "chat",
    source_limit_env: str = "SIMS_IO_QUERY_MAX_ROWS",
) -> RegisteredQueryLimits:
    """Resolve display and source limits without letting UI TOP widen source reads."""
    context = str(params.get("_display_context") or display_context).strip().lower()
    if context == "panel":
        display_env = "SIMS_PANEL_DISPLAY_MAX_ROWS"
        display_default = 2000
    else:
        display_env = "SIMS_CHAT_DISPLAY_MAX_ROWS"
        display_default = 2000
    display_limit = _positive_env(display_env, display_default)
    requested_raw = params.get("display_top", params.get("top"))
    requested: int | None = None
    if requested_raw not in (None, ""):
        requested = normalize_top(requested_raw, default=display_limit, max_value=display_limit)
    display_top = requested if requested is not None else display_limit

    export_limit = export_top()
    source_env = str(source_limit_env or "SIMS_IO_QUERY_MAX_ROWS").strip()
    if source_env not in {"SIMS_IO_QUERY_MAX_ROWS", "SIMS_EXPORT_MAX_ROWS"}:
        raise ValueError(f"지원하지 않는 source limit 환경계약입니다: {source_env}")
    if source_env == "SIMS_EXPORT_MAX_ROWS":
        source_safety_limit = export_limit
        source_top = export_limit
        source_limit_source = "SIMS_EXPORT_MAX_ROWS"
    else:
        source_safety_limit = _positive_env("SIMS_IO_QUERY_MAX_ROWS", 30000)
        source_top = source_safety_limit
        source_limit_source = "SIMS_IO_QUERY_MAX_ROWS"
    return RegisteredQueryLimits(
        display_top=display_top,
        display_limit_rows=display_limit,
        display_limit_source=display_env,
        requested_display_top=requested,
        source_top=source_top,
        export_limit_rows=export_limit,
        source_safety_limit_rows=source_safety_limit,
        source_limit_source=source_limit_source,
    )


def build_feature_result(
    *,
    table: str,
    title: str,
    params: dict[str, Any],
    df: pd.DataFrame,
    summary_md: str,
) -> dict[str, Any]:
    row_count = int(len(df)) if isinstance(df, pd.DataFrame) else 0
    if row_count == 0:
        return {
            "table": table,
            "title": title,
            "action": title,
            "params": dict(params),
            "data": "해당 자료가 없습니다.",
            "message": "해당 자료가 없습니다.",
            "final": True,
            "meta": {
                "row_count": 0,
                "row_count_total": 0,
                "result_status": "no_data",
                "source_call_count": 1,
                "summary_md": summary_md,
                "registered_erp_table": True,
                "semantic_styled_max_rows": 300,
            },
        }
    payload = build_result_payload(
        table=table,
        title=title,
        action=title,
        params=params,
        df=df,
        message=f"{title} {row_count:,}건",
    )
    meta = dict(payload.get("meta") or {})
    meta.update(
        {
            "row_count": row_count,
            "row_count_total": row_count,
            "result_status": "success",
            "source_call_count": 1,
            "summary_md": summary_md,
            "registered_erp_table": True,
            "semantic_styled_max_rows": 300,
        }
    )
    payload["meta"] = meta
    return payload




def calendar_month_period(today=None, *, forward=False):
    today = today or date.today()
    year, index = divmod(today.year * 12 + today.month - 1 + (1 if forward else -1), 12)
    month = index + 1
    edge = date(year, month, min(today.day, monthrange(year, month)[1]))
    return (today, edge) if forward else (edge, today)


def query_scope(permission, *, expected=None, export=False, fresh=True):
    from app.ui import ssai_login as login
    from app.services.external_api_session import marker
    from streamlit.runtime.scriptrunner_utils.exceptions import ScriptControlException

    needed = {permission, "EXPORT_EXCEL"} if export else {permission}
    denied = "조회 권한 또는 회사·사용자 세션이 변경되었습니다."
    started = perf_counter()
    details, stage, reason, outcome = {}, "local_session", "", "error"

    def reject(code):
        nonlocal reason
        reason = code
        exc = PermissionError(denied)
        exc.authorization_stage = stage
        exc.authorization_reason = code
        raise exc

    try:
        user, company = login.get_current_user(), login.get_selected_company()
        if not user or not company or login.st.session_state.get(login.SESSION_COMPANY_PICK_MODE):
            reject("login_or_company_missing")
        if not needed.issubset(login.get_current_permissions()):
            reject("local_permission_missing")
        scope = {"company_id": int(company["company_id"]), "user_id": str(user.user_id),
                 "epoch": marker(login.st.session_state)}
        stage = "expected_scope"
        if expected is not None and expected != scope:
            reject("scope_changed")
        if fresh:
            from app.services.external_api_management import load_current_api_session
            stage = "central_verification"
            session = load_current_api_session(diagnostics=details, raise_on_verification_error=True)
            if not session:
                reject(details.get("reason") or "session_unavailable")
            if not needed.issubset(session.permissions):
                reject("fresh_permission_missing")
            if (session.company_id, str(session.user_id), session.epoch) != tuple(scope.values()):
                reject("binding_changed")
        outcome, reason = "allowed", "verified"
        return scope
    except ScriptControlException as exc:
        # A new widget event can interrupt a Streamlit state access after the DB reads.
        outcome, reason = "interrupted", "streamlit_script_control"
        details["error_class"] = type(exc).__name__
        raise
    except PermissionError as exc:
        outcome = "denied"
        details.setdefault("error_class", type(exc).__name__)
        raise
    except Exception as exc:
        details.setdefault("stage", str(getattr(exc, "authorization_stage", "") or ""))
        details.setdefault("error_class", str(getattr(exc, "error_class", "") or type(exc).__name__))
        raise
    finally:
        logger = logging.getLogger("ssai")
        elapsed = perf_counter() - started
        level = (logging.ERROR if outcome == "error" else logging.INFO if outcome == "interrupted"
                 else logging.WARNING if outcome == "denied" or elapsed >= SLOW_OPERATION_SECONDS else logging.DEBUG)
        if logger.isEnabledFor(level):
            logger.log(level,
                "[erp.authorization] request_id=%s stage=%s reason=%s outcome=%s fresh=%s export=%s "
                "elapsed_ms=%.1f central_stage=%s central_error_class=%s central_stages_ms=%s",
                _query_request_id.get(), stage, reason or details.get("reason") or "verification_error", outcome, fresh, export,
                elapsed * 1000, details.get("stage") or stage, details.get("error_class", ""), details.get("stages_ms", {}))


def scoped_vendor_options(text, scope, *, code="", vendor_scope="", staff_cd="", staff_name="", unassigned=False,
                          include_details=False):
    name, code = text.strip(), code.strip()
    if not (name or code or staff_cd or staff_name or unassigned):
        return []
    from app.services.rddbc030_service import search_vendor_candidates
    query_scope("IO_READ", expected=scope)
    try:
        options = {"ven_nm_kw": name, "include_details": include_details}
        if code:
            options.update(ven_cd=code, allow_combined=bool(name))
        if vendor_scope:
            options["scope"] = vendor_scope
            options.update(staff_cd=staff_cd, staff_nm_kw=staff_name, unassigned=unassigned)
        frame = search_vendor_candidates(scope["company_id"], **options)
    except Exception:
        raise RuntimeError("거래처 후보를 조회할 수 없습니다. 입력과 연결 상태를 확인해 주세요.") from None
    query_scope("IO_READ", expected=scope)
    if include_details:
        columns = ["ERP 거래처코드", "ERP 거래처명", "거래처종류", "거래처그룹", "담당자명"]
        frame = frame.drop_duplicates(subset=["ERP 거래처코드"], keep="first")
        return [dict(zip(("거래처코드", "거래처명", "거래처종류", "거래처그룹", "담당자명"),
                         ("" if pd.isna(value) else str(value).strip() for value in row)))
                for row in frame[columns].itertuples(index=False, name=None)]
    return [(str(c).strip(), str(n).strip()) for c, n in
            frame[["ERP 거래처코드", "ERP 거래처명"]].itertuples(index=False, name=None)]


def scoped_action(action):
    from app.sims.meta.erp_table_feature_registry import get_action_spec
    spec = get_action_spec(action)
    return spec[0].required_permission if spec and spec[0].scope_bound else None


def allow_result(action, meta, *, export=False, raise_on_verification_error=False):
    from app.sims.meta.erp_table_feature_registry import get_action_spec
    registered = get_action_spec(action)
    scope_key = registered[0].result_scope_key if registered else ''
    permission = scoped_action(action)
    if scope_key:
        permission = registered[0].required_permission
    if not permission:
        return not (meta or {}).get("query_scope")
    scope = (meta or {}).get(scope_key or "query_scope")
    if not scope:
        return False
    if meta.get("source_room_id"):
        from app.ui import ssai_login as login
        if str(login.st.session_state.get("current_room") or "") != meta["source_room_id"]:
            return False
    try:
        query_scope(permission, expected=scope, export=export)
    except RuntimeError as exc:
        from app.services.external_api_management import SessionVerificationError
        if raise_on_verification_error and isinstance(exc, SessionVerificationError):
            raise
        return False
    except Exception:
        # A failed authority lookup never grants access to a cached result.
        return False
    return True


def _day(value):
    text = value.isoformat() if isinstance(value, date) else str(value)
    pattern = "%Y%m%d" if re.fullmatch(r"[0-9]{8}", text) else "%Y-%m-%d"
    return datetime.strptime(text, pattern).strftime("%Y%m%d")


def normalize_detail_params(spec, raw, *, today=None):
    raw = dict(raw or {})
    unknown = raw.keys() - {"date_role", "date_from", "date_to", "filters", "direction",
                            "_display_context", "display_top", "top"}
    if unknown:
        raise ValueError("지원하지 않는 조회조건입니다.")
    if bool(raw.get("date_from")) != bool(raw.get("date_to")):
        raise ValueError("시작일과 종료일을 함께 입력해 주세요.")
    start, end = calendar_month_period(today)
    role = raw.get("date_role", spec["dates"][0])
    requested = raw.get("filters", {})
    optional = spec.get("optional_period") or (isinstance(requested, dict) and
        str(requested.get(spec.get("number_period_key")) or "").strip())
    if optional and not raw.get("date_from") and not raw.get("date_to"):
        start = end = None
    else:
        start, end = _day(raw.get("date_from", start)), _day(raw.get("date_to", end))
    if role not in spec["dates"] or (start and start > end):
        raise ValueError("조회 기준일 또는 날짜 범위를 확인해 주세요.")
    values = {}
    filters = raw.get("filters", {})
    if not isinstance(filters, dict) or filters.keys() - spec["filters"].keys():
        raise ValueError("지원하지 않는 조회조건입니다.")
    for key, val in filters.items():
        if val is None or val == "":
            continue
        column, kind, size = spec["filters"][key]
        if kind in ("integer", "money"):
            def convert(v):
                try:
                    n = Decimal(str(v).strip())
                except InvalidOperation:
                    raise ValueError("숫자를 확인해 주세요.") from None
                lo, hi = (-32768, 32767) if kind == "integer" else (-(10**18-1), 10**18-1)
                if not n.is_finite() or n != n.to_integral_value() or not lo <= n <= hi:
                    raise ValueError("정수 범위를 확인해 주세요.")
                return int(n)
            if isinstance(val, (tuple, list)):
                if key.endswith(("_from", "_to")) or len(val) != 2 or convert(val[0]) > convert(val[1]):
                    raise ValueError("숫자 범위를 확인해 주세요.")
                val = tuple(convert(v) for v in val)
            else:
                val = convert(val)
        elif kind == "date":
            val = _day(val)
        else:
            if not isinstance(val, str) or len(val.strip()) > size:
                raise ValueError("조회조건 형식을 확인해 주세요.")
            val = val.strip()
        if val != "":
            values[key] = val
    for stem in ("amount", "add_date", "mod_date"):
        lo, hi = values.get(stem+"_from"), values.get(stem+"_to")
        if lo is not None and hi is not None and lo > hi:
            raise ValueError("시작값과 종료값의 순서를 확인해 주세요.")
    direction = raw.get("direction", "all")
    if direction != "all" and (direction not in ("receipt", "payment") or not spec.get("direction_sql")):
        raise ValueError("지원하지 않는 계열입니다.")
    if direction != "all" and "flow_code" in values:
        code = values["flow_code"]
        if not code.isascii() or not code.isalnum() or (code < spec["direction_boundary"]) != (direction == "receipt"):
            raise ValueError("입금/출금 구분과 구분코드가 일치하지 않습니다.")
    return {**raw, "date_from": start, "date_to": end, "date_role": role,
            "direction": direction, "filters": values}


class FilterInputError(ValueError):
    """An explicit list cannot be safely applied as submitted."""


_NAME_SEPARATOR = r"\s*,\s*|\s+\+\s+"
_CODE_SEPARATOR = r"\s*[,+]\s*|\s+"


def split_filter_values(value, *, codes=False, literals=None):
    """Split before expanding quoted literals. Spaces and A+B belong to names."""
    parts = re.split(_CODE_SEPARATOR if codes else _NAME_SEPARATOR, value.strip())
    if literals:
        parts = [literals.get(part, part) for part in parts]
    if not all(parts) or any("\x00" in part for part in parts):
        raise FilterInputError("검색값과 구분자를 확인해 주세요.")
    return list(dict.fromkeys(parts))


def bound_filter_pattern(parts, *, codes=False):
    """Locate candidate spans; the caller must compare the complete normalized list."""
    sep = _CODE_SEPARATOR if codes else _NAME_SEPARATOR
    term = "(?:" + "|".join(map(re.escape, sorted(parts, key=len, reverse=True))) + ")"
    return rf"{term}(?:(?:{sep}){term})*"


def labelled_name_list(text, labels):
    """Preserve explicit comma / spaced-plus lists before legacy single-token extraction."""
    token = r'[^\s,?!]+'
    match = re.search(rf"(?:{labels})\s*[:=：]?\s*({token}(?:(?:{_NAME_SEPARATOR}){token})+)", text)
    if not match:
        return ""
    return ",".join(split_filter_values(match[1]))


def literal_name_pattern(value):
    return like_value(value.replace("[", "[[]").replace("%", "[%]").replace("_", "[_]"))


def filter_predicate(expression, value, bindings, *, key=None, codes=False):
    """One field, one grouped predicate. Only trusted column expressions and bind keys enter SQL."""
    parts = split_filter_values(value, codes=codes)
    marks = []
    for i, part in enumerate(parts):
        bound = part if codes else literal_name_pattern(part)
        if key is None:
            bindings.append(bound)
            marks.append("?")
        else:
            name = key if not i and len(parts) == 1 else f"{key}_{i}"
            bindings[name] = bound
            marks.append(f"%({name})s")
    if codes:
        return (f"{expression} = {marks[0]}" if len(marks) == 1
                else f"{expression} IN ({', '.join(marks)})")
    likes = [f"{expression} LIKE {mark}" for mark in marks]
    return likes[0] if len(likes) == 1 else "(" + " OR ".join(likes) + ")"


def build_detail_select(spec, params, *, missing=()):
    from app.db.schema_map import SCHEMA
    limits = registered_query_limits(params)
    limit = min(limits.source_top, limits.export_limit_rows)
    day = spec["date_columns"][params["date_role"]]
    clauses, args = [], list(spec.get("join_args", ()))
    if params.get("date_from") and params.get("date_to"):
        clauses.append(spec.get("period_expr", f"S.[{day}]") + " BETWEEN ? AND ?")
        args.extend((params["date_from"], params["date_to"]))
    elif not (spec.get("optional_period") or params["filters"].get(spec.get("number_period_key"))):
        raise ValueError("조회기간을 확인해 주세요.")
    clauses.extend(spec.get("required_clauses", ()))
    for key, value in sorted(params["filters"].items()):
        expr, kind, _ = spec["filters"][key]
        if isinstance(value, tuple):
            clauses.append(expr + " BETWEEN ? AND ?")
            args.extend(value)
        elif kind == "name":
            clauses.append(filter_predicate(expr, value, args))
        elif key in spec.get("literal_contains", ()):
            # MSSQL LIKE metacharacters in a name are data, not search operators.
            clauses.append(expr + " LIKE ?")
            args.append(literal_name_pattern(value))
        else:
            operator = " >= ?" if key.endswith("_from") else " <= ?" if key.endswith("_to") else " LIKE ?" if kind == "text" else " = ?"
            clauses.append(expr + operator)
            args.append(like_value(value) if kind == "text" else value)
    if params["direction"] != "all":
        clauses.append(spec["direction_sql"] + (" < ?" if params["direction"] == "receipt" else " >= ?"))
        args.append(spec["direction_boundary"])
    columns = [f"CAST(NULL AS {f.kind}) AS [{f.column}]" if f.column in missing
               else f"S.[{f.column}]" for f in spec["fields"]] + list(spec["extra_select"])
    order = ", ".join(f"S.[{k}]" for k in spec["pk"])
    sql = (f"SELECT TOP ({limit+1}) " + ", ".join(columns) + " FROM " + SCHEMA["tables"][spec["table"]]
           + " S " + " ".join(spec["joins"]) + (" WHERE " + " AND ".join(clauses) if clauses else "") + " ORDER BY " + order)
    return sql, tuple(args), limit, limits.display_top


@dataclass(frozen=True)
class _DetailProjection:
    spec: dict
    params: dict
    sql: str

    def __call__(self, cursor):
        from app.db.schema_map import SCHEMA

        required = self.spec["pk"][0]
        optional = self.spec["optional_output"]
        names = (required, *optional)
        cursor.execute("SELECT name FROM sys.columns WHERE object_id=OBJECT_ID(?) AND name IN ("
                       + ",".join("?" for _ in names) + ")", SCHEMA["tables"][self.spec["table"]], *names)
        present = {str(row[0]).casefold() for row in cursor.fetchall()}
        if required.casefold() not in present:
            raise ValueError("원본 테이블 구조를 확인할 수 없습니다.")
        missing = tuple(name for name in optional if name.casefold() not in present)
        sql = build_detail_select(self.spec, self.params, missing=missing)[0] if missing else self.sql
        return sql, missing


def read_detail_result(spec, params, *, export=False, expected_scope=None):
    from app.services.utils import apply_labels
    from app.db.labels_map import LABELS

    sql, args, limit, display = build_detail_select(spec, params)
    permission = scoped_action(spec["title"])
    if not permission:
        raise PermissionError("등록된 조회 권한이 없습니다.")
    scope = query_scope(permission, expected=expected_scope, export=export)
    options = {}
    if spec.get("optional_output"):
        options["prepare"] = _DetailProjection(spec, params, sql)
    _stage("connect")
    frame = execute_bound_select(sql, args, company_id=scope["company_id"], **options)
    _stage("post_read_scope")
    query_scope(permission, expected=scope, export=export)
    _stage("row_limit")
    if len(frame) > limit:
        raise ValueError(f"조회 상한 {limit:,}건을 초과했습니다. 조회조건을 좁혀 주세요.")
    _stage("source_keys")
    for check in spec.get("cardinality_checks", ()):
        if check not in frame or frame[check].gt(1).any():
            raise ValueError("대응 원본의 연결키가 유일하지 않아 결과를 게시하지 않습니다.")
        frame = frame.drop(columns=[check])
    if (not set(f.column for f in spec["fields"]).issubset(frame.columns)
            or not frame.columns.is_unique or frame[list(spec["pk"])].isna().any().any()
            or frame.duplicated(list(spec["pk"])).any()):
        raise ValueError("원본 필드 또는 원본 키를 확인해 주세요.")
    _stage("exact_amounts")
    for f in spec["fields"]:
        if f.kind == "decimal":
            for v in frame[f.column]:
                if v is not None and (type(v) not in (Decimal, int) or not Decimal(v).is_finite()
                                      or v != int(v) or abs(v) >= 10**18):
                    raise ValueError("금액 정밀도를 확인할 수 없습니다.")
    _stage("payload")
    labels = LABELS[spec["table"]]
    full = apply_labels(frame, spec["table"])
    if full.empty:
        full = full.rename(columns=labels)
    full = full.loc[:, list(dict.fromkeys([c for c in spec["leading"] if c in full] + list(full.columns)))]
    if export:
        return full
    business_day = labels[spec["date_columns"][params["date_role"]]]
    criteria = list(spec.get("criteria", ()))
    if spec["table"]=="rddbc330":
        criteria.append("어음번호 열: 담보 관리번호 (어음 담보에서만 어음번호)")
    if params.get("date_from") and params.get("date_to"):
        criteria.append(f'{business_day}: {params["date_from"]} ~ {params["date_to"]}')
    if params["direction"] != "all":
        criteria.append("입금" if params["direction"] == "receipt" else "출금")
    criteria.extend(f"{spec['filter_labels'][k]}: {v}" for k, v in params["filters"].items())
    if missing := frame.attrs.get("unavailable_columns"):
        criteria.append("회사 ERP 미제공 열: " + ", ".join(labels[k] for k in missing))
    summary = " / ".join(criteria)
    shown = full.head(display).copy()
    out = build_feature_result(table=spec["table"], title=spec["title"], params=params, df=shown, summary_md=summary)
    out.update(df=full, df_display=shown, columns=list(full.columns), records=shown.to_dict("records"))
    meta = out["meta"]
    meta.update(query_scope=scope, exact_columns=[f.label for f in spec["fields"] if f.kind == "decimal"],
                integer_columns=[f.label for f in spec["fields"] if f.kind == "smallint"],
                date_columns=[f.label for f in spec["fields"] if f.size == 8 and f.kind == "char"] + list(spec.get("extra_date_labels", ())),
                analysis_roles={"date": business_day, "amount": spec["amount_label"], "vendor": "거래처명",
                                "related_counts": spec.get("related_counts", {}),
                                "relation_keys": spec.get("relation_keys", ()),
                                "time_dimensions": {"month": "만기월"} if "만기월" in spec.get("dimensions", ()) else {},
                                "category": spec["category_label"],
                                "staff": spec["filter_labels"].get("vendor_staff_name", ""),
                                "aliases": spec.get("group_aliases", {}),
                                "literal_codes": spec.get("literal_codes", {}),
                                "code_aliases": spec.get("code_aliases", {}),
                                "staff_keys": spec.get("staff_keys", {}),
                                "codes": [spec["filter_labels"][key] for key, (_, kind, _) in spec["filters"].items()
                                          if kind == "code" and spec["filter_labels"][key] in full],
                                "distinct_terms": spec.get("distinct_terms", {}),
                                "dimensions": [spec["filter_labels"][key] for key, (_, kind, _) in spec["filters"].items()
                                               if kind == "name" and spec["filter_labels"][key] in full]
                                              + [col for col in ("여수신구분", "입금/출금 구분", *spec.get("dimensions", ())) if col in full],
                                "split": "입금/출금 구분" if spec["direction_sql"] else "",
                                "split_values": ["입금", "출금"] if spec["direction_sql"] else []},
                pinned_columns=list(spec["leading"][:2]), query_summary=summary,
                row_count_total=len(full), row_count=len(full), displayed_rows=len(shown), row_count_display=len(shown),
                export_row_count=len(full), full_source_verified=True, source_table=spec["table"])
    if "related_counts" in spec:
        meta["unrestricted_link_counts"] = not (params.get("related") or params.get("detail_source"))
    return out
