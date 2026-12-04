"""One as-of turnover source for forms, NLQ, Current Table and full exports."""
from copy import deepcopy
from dataclasses import replace
from datetime import date
from itertools import batched
import logging
from time import perf_counter
from uuid import uuid4

import pandas as pd

from app.services import vendor_turnover as engine

balance = engine.balance
common = balance.common
TITLES = {"sales_turnover": "매출처 회전일보고서", "purchase_turnover": "매입처 회전일보고서"}
DIMENSIONS = ("거래처별", "담당자별", "거래처종류별", "거래처그룹별", "전체")
MONTH_PREFIX = "월발생:"
log = logging.getLogger("ssai")


def normalize(side, raw=None, *, today=None):
    raw = dict(raw or {})
    allowed = {"as_of", "filters", "basis", "dimension", "amount_mode", "include_notes",
               "note_date_basis", "include_third_party", "exclude_negative", "exclude_zero", "exclude_deleted", "exclude_stopped"}
    if raw.keys() - allowed or side not in balance.SIDES:
        raise ValueError("지원하지 않는 회전일 조회조건입니다.")
    today = today or date.today()
    day = common._day(raw.get("as_of", today))
    if day > common._day(today):
        raise ValueError("미래 기준일의 회전일은 조회하지 않습니다.")
    filters = balance.normalize(side, dict(date_from=day[:6]+"01", date_to=day,
                                         filters=raw.get("filters", {})), today=today)["filters"]
    result = dict(as_of=day, filters=filters, basis=raw.get("basis", "book"),
                  dimension=raw.get("dimension", "거래처별"), amount_mode=raw.get("amount_mode", "재계산"),
                  note_date_basis=raw.get("note_date_basis", "voucher"))
    if (result["basis"] not in {"book", "actual"} or result["dimension"] not in DIMENSIONS
            or result["amount_mode"] not in {"재계산", "합산"}
            or result["note_date_basis"] not in {"voucher", "registration"}):
        raise ValueError("회전일 잔고·집계·어음 기준을 확인해 주세요.")
    for key, default in (("include_notes", True), ("include_third_party", True),
                         ("exclude_negative", False), ("exclude_zero", True), ("exclude_deleted", True),
                         ("exclude_stopped", True)):
        value = raw.get(key, default)
        if type(value) is not bool:
            raise ValueError("회전일 제외 및 어음 선택은 참/거짓 값이어야 합니다.")
        result[key] = value
    return result


def _read(inputs, sql, args, audit, purpose, *, prepare=None):
    inputs._authorize()
    started = perf_counter()
    with common.ascii_text_bindings(), common.query_source(purpose):
        frame = common.execute_bound_select(sql, args, company_id=inputs._scope["company_id"],
                                            **({"prepare": prepare} if prepare else {}))
    inputs._authorize()
    limit = common.registered_query_limits({"_display_context": "panel"}).source_top
    if len(frame) > limit:
        raise ValueError("회전일 원천 상한을 초과했습니다. 조회조건을 좁혀 주세요.")
    audit.append(dict(source=purpose, rows=len(frame), elapsed_ms=round((perf_counter()-started)*1000, 3)))
    return frame


class _MasterProjection:
    def __init__(self, sql):
        self.sql = sql

    def __call__(self, cursor):
        cursor.execute("SELECT name FROM sys.columns WHERE object_id=OBJECT_ID('dbo.Rddbc030') AND name IN (?,?)",
                       "Rd03_Ven_Cd", "Rd03_Set_Rotation")
        present = {str(row[0]).casefold() for row in cursor.fetchall()}
        if "rd03_ven_cd" not in present:
            raise ValueError("거래처 마스터 구조를 확인할 수 없습니다.")
        missing = () if "rd03_set_rotation" in present else ("Rd03_Set_Rotation",)
        return (self.sql.replace("V.Rd03_Set_Rotation promised", "CAST(NULL AS smallint) promised")
                if missing else self.sql), missing


def load_master(inputs, audit):
    """The L4 query taxonomy owns the complete, authorized subtotal universe."""
    from app.services.rddbc030_service import _active_clause
    frames, after = [], None
    while True:
        sql, args = balance.vendor_select(inputs.side, inputs._params, 1000, after_vendor=after)
        # The existing keyset SELECT keeps all name/staff/group/kind predicates.
        sql = ("SELECT Q.*, V.Rd03_Set_Rotation promised, V.Rd03_Del_Flag deleted, "
               "CASE WHEN V.Rd03_Sale_Gu='1' THEN 1 ELSE 0 END stopped, "
               f"CASE WHEN {_active_clause('V')} THEN 1 ELSE 0 END active "
               f"FROM ({sql}) Q JOIN dbo.Rddbc030 V ON V.Rd03_Ven_Cd=Q.vendor ORDER BY Q.vendor")
        page = _read(inputs, sql, args, audit, "turnover_master", prepare=_MasterProjection(sql))
        extra = len(page) > 1000
        page = page.head(1000)
        if page.empty:
            break
        for column in ("vendor", "vendor_name", "staff", "staff_name", "group_code", "group_name", "kind_code", "kind_name"):
            page[column] = page[column].map(lambda value: "" if pd.isna(value) else str(value).strip())
        if page.vendor.duplicated().any() or (after is not None and page.vendor.le(after).any()):
            raise ValueError("회전일 거래처 마스터 키가 중복되거나 순서가 다릅니다.")
        frames.append(page)
        after = page.vendor.iloc[-1]
        if not extra:
            break
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=[
        "vendor", "vendor_name", "staff", "staff_name", "group_code", "group_name", "kind_code", "kind_name", "promised", "active", "stopped"])


def load_notes(inputs, vendors, params, audit):
    """Read note facts once; collateral and duplicate movements never multiply money."""
    amounts = dict.fromkeys(vendors, 0)
    statuses = dict.fromkeys(vendors, "미도래어음 없음")
    if not params["include_notes"]:
        return amounts, dict.fromkeys(vendors, "어음 포함 안 함")
    if not vendors:
        return amounts, statuses
    options = balance.balance_code_options("0016", inputs._scope)
    regular = {code for code, name in options.items() if str(name).strip() == "어음"}
    third = {code for code, name in options.items() if "타수" in str(name)}
    confirmed_codes = ("11", "12") if inputs.side == "sales" else ("61", "62", "63")
    # The supplied ERP sales SQL also reads 14; its accounting meaning is not verified.
    side_codes = (*confirmed_codes, "14") if inputs.side == "sales" else confirmed_codes
    note_codes = ",".join(f"'{code}'" for code in side_codes)
    day = params["as_of"]
    for group in batched(tuple(sorted(vendors)), 500):
        marks = ",".join("?" for _ in group)
        # Include missing dates/links for diagnosis rather than certifying them as zero.
        note_scope = f"N.Rd32_Ven_Cd IN ({marks}) AND N.Rd32_Receive_Di IN ({note_codes}) AND (N.Rd32_Maturit_YyMmDd>? OR TRY_CONVERT(date,NULLIF(N.Rd32_Maturit_YyMmDd,''),112) IS NULL)"
        sql = f"""SELECT N.Rd32_Note_No note_no,N.Rd32_Note_No_Seq note_seq,N.Rd32_Ven_Cd vendor,
          N.Rd32_Note_Di note_di,N.Rd32_Receive_Di code,N.Rd32_Note_Amt amount,
          N.Rd32_Draft_YyMmDd draft_day,N.Rd32_Slip_YyMmDd voucher_day,N.Rd32_Maturit_YyMmDd maturity_day,
          N.Rd32_Del_Flag deleted,N.Rd32_PartitionENDS_Degree partition_degree,
          N.Rd32_PartitionENDS_CumuAmt partition_paid,N.Rd32_PartitionENDS_DCAmt partition_discount,
          N.Rd32_PartitionENDS_Maturit_Flag partition_matured
          FROM dbo.Rddbc320 N WHERE {note_scope}"""
        notes = _read(inputs, sql, (*group, day), audit, "turnover_notes")
        movement_columns = """R.Rd31_Ven_Cd vendor,R.Rd31_Note_No note_no,
          R.Rd31_Note_No_Seq note_seq,R.Rd31_Receive_YyMmDd registration_day,
          R.Rd31_Receive_Di code,R.Rd31_Receive_Amt amount"""
        note_link = f"""SELECT 1 FROM dbo.Rddbc320 N WHERE N.Rd32_Note_No=R.Rd31_Note_No
              AND N.Rd32_Note_No_Seq=R.Rd31_Note_No_Seq AND {note_scope}"""
        # Disjoint branches preserve physical duplicate movements and foreign-owner links.
        payments = _read(inputs, f"""SELECT {movement_columns} FROM dbo.Rddbc310 R WHERE
          R.Rd31_Receive_YyMmDd<=? AND R.Rd31_Ven_Cd IN ({marks}) AND R.Rd31_Receive_Di IN ({','.join('?' for _ in side_codes)})
            AND NOT EXISTS (SELECT 1 FROM dbo.Rddbc320 M WHERE M.Rd32_Note_No=R.Rd31_Note_No
              AND M.Rd32_Note_No_Seq=R.Rd31_Note_No_Seq AND M.Rd32_Maturit_YyMmDd<=?
              AND TRY_CONVERT(date,NULLIF(M.Rd32_Maturit_YyMmDd,''),112) IS NOT NULL)
            AND NOT EXISTS ({note_link})
          UNION ALL
          SELECT {movement_columns} FROM dbo.Rddbc310 R WHERE EXISTS ({note_link})""",
          (day, *group, *side_codes, day, *group, day, *group, day), audit, "turnover_note_movements")
        collateral = _read(inputs, f"""SELECT C.Rd33_Note_No note_no,C.Rd33_Note_Seq note_seq
          FROM dbo.Rddbc330 C WHERE EXISTS (SELECT 1 FROM dbo.Rddbc320 N
          WHERE N.Rd32_Note_No=C.Rd33_Note_No AND N.Rd32_Note_No_Seq=C.Rd33_Note_Seq AND {note_scope})""",
          (*group, day), audit, "turnover_note_collateral")
        def key(row):
            return str(row["note_no"]).strip(), str(row["note_seq"]).strip()
        links = {}
        for row in payments.to_dict("records"):
            links.setdefault(key(row), []).append(row)
        collateral_keys = {key(row) for row in collateral.to_dict("records")}
        duplicate_keys = {key(row) for row in notes[notes.duplicated(["note_no", "note_seq"], keep=False)].to_dict("records")}
        seen = set()
        for row in notes.to_dict("records"):
            code, k = str(row["vendor"]).strip(), key(row)
            if code not in group:
                raise ValueError("어음의 거래처 범위가 다릅니다.")
            seen.add(k)
            linked = links.get(k, [])
            rule = engine.unmatured_note_date_rule(day, date_basis=params["note_date_basis"],
                maturity_day=row["maturity_day"], draft_day=row["draft_day"], voucher_day=row["voucher_day"],
                registration_day=linked[0]["registration_day"] if len(linked) == 1 else None)
            if rule["eligible"] is False:
                continue
            reason = None
            if k in duplicate_keys or len(linked) != 1:
                reason = "어음·입출금 연결 누락/중복"
            elif str(row["code"]).strip() not in confirmed_codes:
                reason = "어음 업무코드 정의 추가확인 필요"
            elif str(row["code"]).strip() != str(linked[0]["code"]).strip():
                reason = "어음·입출금 업무코드 불일치"
            elif k in collateral_keys:
                reason = "담보·양도 연계 별도검증 필요"
            elif str(linked[0]["vendor"]).strip() != code or str(linked[0]["code"]).strip() not in side_codes:
                reason = "어음 소유·양도 상태 별도검증 필요"
            elif pd.isna(linked[0]["amount"]) or linked[0]["amount"] != row["amount"]:
                reason = "어음·입출금 금액 불일치"
            deleted = str(row["deleted"]).strip() if not pd.isna(row["deleted"]) else None
            note_di = str(row["note_di"]).strip()
            simple = all(not pd.isna(row[c]) and row[c] == 0 for c in ("partition_degree", "partition_paid", "partition_discount"))
            calc = engine.simple_unmatured_note_amount(day, row["amount"], date_basis=params["note_date_basis"],
                maturity_day=row["maturity_day"], draft_day=row["draft_day"], voucher_day=row["voucher_day"],
                registration_day=linked[0]["registration_day"] if len(linked) == 1 else None,
                deleted=False if deleted == "" else None,
                third_party=False if note_di in regular else True if note_di in third else None,
                include_third_party=params["include_third_party"], partitioned=not simple)
            if reason or calc["amount"] is None:
                amounts[code], statuses[code] = None, reason or calc["status"]
            elif amounts[code] is not None:
                amounts[code] += calc["amount"]
                statuses[code] = calc["status"]
        for k, rows in links.items():
            if k not in seen:
                for row in rows:
                    code = str(row["vendor"]).strip()
                    if code in amounts and str(row["code"]).strip() in side_codes:
                        amounts[code], statuses[code] = None, "입출금 대응 어음 미확인"
    return amounts, statuses


def load_detail(side, raw=None, *, expected_scope=None, room_id=None, today=None):
    """Keep the query universe separate from the rows excluded only from display."""
    params = normalize(side, raw, today=today)
    if room_id is None:
        from app.ui import ssai_login as login
        room_id = str(login.st.session_state.get("current_room") or "")
    inputs = engine.load_inputs(side, params["as_of"], filters=params["filters"], room_id=room_id,
                                expected_scope=expected_scope, today=today)
    audit = []
    master = load_master(inputs, audit)
    if master.vendor.duplicated().any():
        raise ValueError("거래처 마스터가 중복되었습니다.")
    source = inputs._source.set_index("거래처코드").to_dict("index")
    if set(source) - set(master.vendor):
        raise ValueError("잔고 원천과 거래처 마스터의 조건이 다릅니다.")
    # ERP source exclusions apply before monthly aggregation, not only to visible balances.
    if params["exclude_deleted"]:
        master = master.loc[master["active"].eq(1)]
    if params["exclude_stopped"]:
        master = master.loc[master["stopped"].eq(0)]
    vendors = tuple(sorted(master.vendor))
    records = []
    for m in master.to_dict("records"):
        r = source.get(m["vendor"])
        if r is None:
            r = {c: 0 for c in balance.ADDITIVE_COLUMNS}
            r.update(거래처코드=m["vendor"], 조회시작일=inputs.date_from, 조회종료일=inputs.date_to,
                     장부검증상태="계산가능", 실검증상태="원천 추가대사 필요", 입출금코드별금액={}, 진단=())
        else:
            r = deepcopy(r)
        r["거래처코드"] = m["vendor"]
        for column, field in (("거래처명", "vendor_name"), ("담당자코드", "staff"), ("담당자명", "staff_name"),
                              ("거래처그룹코드", "group_code"), ("거래처그룹명", "group_name"),
                              ("거래처종류코드", "kind_code"), ("거래처종류명", "kind_name")):
            r[column] = m[field]
        r.setdefault("거래처구분", "")
        r.update(약정회전일=None if pd.isna(m["promised"]) else balance.ledger._money(m["promised"]),
                 _active=m["active"] == 1)
        records.append(r)
    detail = pd.DataFrame(records, columns=[*engine.SOURCE_COLUMNS, "약정회전일", "_active"], dtype=object)
    expanded = replace(inputs, _source=detail)
    oldest = None
    for group in batched(vendors, 1000):
        marks = ",".join("?" for _ in group)
        frame = _read(inputs, f"""SELECT MIN(month_key) oldest FROM (
          SELECT MIN(Rd26_Io_YyMm) month_key FROM dbo.Rddbc260 WHERE Rd26_Ven_Cd IN ({marks}) AND Rd26_Io_YyMm<=?
          UNION ALL SELECT MIN(Rd27_Io_YyMm) FROM dbo.Rddbc270 WHERE Rd27_Ven_Cd IN ({marks}) AND Rd27_Io_YyMm<=?) M""",
          (*group, params["as_of"][:6], *group, params["as_of"][:6]), audit, "turnover_history_start")
        value = frame.iloc[0]["oldest"]
        if value is not None and not pd.isna(value):
            value = balance._month(value)
            oldest = min(oldest, value) if oldest else value
    history = engine.load_monthly_history(expanded, history_from=oldest or params["as_of"][:6])
    notes, states = load_notes(inputs, vendors, params, audit)
    monthly_columns = {MONTH_PREFIX+month: [history._amounts[(params["basis"], c, month)] for c in detail["거래처코드"]]
                       for month, _ in engine._months_back(params["as_of"], history._history_from)}
    detail = pd.concat([detail, pd.DataFrame(monthly_columns, index=detail.index, dtype=object)], axis=1)
    detail["미도래어음"] = pd.Series([notes[c] for c in detail["거래처코드"]], dtype=object)
    detail["어음검증상태"] = [states[c] for c in detail["거래처코드"]]
    basis = "장부" if params["basis"] == "book" else "실"
    detail["총잔고"] = pd.Series([None if pd.isna(a) or pd.isna(b) else a+b
                                 for a, b in zip(detail["기말"+basis+"잔고"], detail["미도래어음"])], dtype=object)
    visible = pd.Series(True, index=detail.index)
    if params["exclude_deleted"]:
        visible &= detail["_active"].eq(True)
    if params["exclude_negative"]:
        visible &= detail["총잔고"].isna() | detail["총잔고"].ge(0)
    if params["exclude_zero"]:
        effective_codes = set(balance.select_effective_vendors(detail)["거래처코드"])
        visible &= (detail["거래처코드"].isin(effective_codes)
                    | detail["미도래어음"].isna() | detail["미도래어음"].ne(0))
    detail["_turnover_visible"] = visible
    inputs._authorize()
    return detail, params, inputs._scope, room_id, dict(balance=inputs._audit, monthly=list(history._audit), extra=audit)


def _sum(values):
    return None if any(pd.isna(v) for v in values) else sum(values)


def analysis_facts(frame, params, *, vendors, universe, dimension):
    """Describe the published result; days are never added or averaged."""
    statements = []
    metrics = {}
    limits = ("원본 계산 검증과 독립 ERP 대사 완료는 다릅니다. REVIEW 소계·특수어음은 확정값이 아니며 "
              "NULL은 0이 아닙니다. 실회전일을 합산·단순평균하지 마세요. 연체·회수 가능성·미래 자금을 추정하지 마세요.")
    def add(topic, statement):
        statements.append(dict(topic=topic, statement=statement))
    add("조회 범위", f"기준일 {params['as_of']}, {dimension}, 조회 거래처 {vendors:,}곳, "
        f"결과 {len(frame):,}행, 소계 월발생 원천 {universe:,}곳입니다.")
    fields = [c for c in frame if c in {"전월말잔고", "미도래어음", "총잔고", "외상매출금", "외상매입금",
              "당월판매액", "당월매입액", "당월입금액", "당월출금액", "전월판매금액", "전월매입금액"}]
    for field in fields:
        values = frame[field].tolist()
        amount = _sum(values)
        missing = sum(pd.isna(v) for v in values)
        value = "미검증 포함" if amount is None else f"{amount:,}원"
        if missing:
            value += f" (미검증 {missing:,}행, 확인분 {sum(v for v in values if not pd.isna(v)):,}원; 전체 확정 합계 아님)"
        add(field, f"{field}: {value}.")
        metrics[field] = dict(aggregation="sum", sum=None if amount is None else balance.ledger._money(amount))
    days = [v for v in frame["실회전일"] if not pd.isna(v)]
    day_text = (f"{days[0]:,.2f}일" if len(frame) == 1 and days else
                f"최소 {min(days):,.2f}일, 최대 {max(days):,.2f}일" if days else "계산 근거 미확인")
    add("실회전일", f"실회전일: {day_text}. 계산값 {len(days):,}행, 미검증 {len(frame)-len(days):,}행. 합계·평균 아님.")
    statuses = frame["회전일검증상태"].value_counts().to_dict()
    add("검증상태", "; ".join(f"{status}: {count:,}행" for status, count in statuses.items()))
    ranked = [row for row in frame.to_dict("records") if not pd.isna(row["총잔고"])]
    ranked.sort(key=lambda row: row["총잔고"], reverse=True)
    for row in ranked[:5]:
        name = row.get("거래처명", row.get("집계명", ""))
        code = row.get("거래처코드", row.get("집계값", ""))
        days = "미검증" if pd.isna(row["실회전일"]) else f"{row['실회전일']:,.2f}일"
        add("총잔고 상위", f"{name}({code}): 총잔고 {row['총잔고']:,}원, 실회전일 {days}. {row['회전일검증상태']}.")
    return dict(turnover_facts=statements, numeric_metrics=metrics, row_count=len(frame),
                vendor_count=vendors, monthly_source_vendor_count=universe, dimension=dimension,
                interpretation_limits=limits, analysis_scope="full_source")


def build_result(side, detail, params, scope, room_id, *, dimension=None, audit=None, detail_only=False):
    engine._check_room(room_id)
    common.query_scope("IO_READ", expected=scope)
    dimension = dimension or params["dimension"]
    if side not in balance.SIDES or not isinstance(detail, pd.DataFrame):
        raise ValueError("회전일 계산 원본이 없습니다.")
    engine._validated_source(detail, dict(date_from=params["as_of"][:6]+"01", date_to=params["as_of"]))
    if ("_turnover_visible" not in detail or any(type(v) is not bool for v in detail["_turnover_visible"])):
        raise ValueError("회전일 유효 거래처 범위를 확인할 수 없습니다.")
    if dimension not in DIMENSIONS or detail["거래처코드"].duplicated().any():
        raise ValueError("회전일 집계단위 또는 원본키를 확인해 주세요.")
    months = sorted(c[len(MONTH_PREFIX):] for c in detail if c.startswith(MONTH_PREFIX))
    oldest = months[0] if months else params["as_of"][:6]
    visible = detail.loc[detail["_turnover_visible"].eq(True)]
    groups = [("", "", detail)] if dimension == "전체" else (
        [(r["거래처코드"], r["거래처명"], detail.loc[detail["거래처코드"].eq(r["거래처코드"])]) for r in visible.to_dict("records")]
        if dimension == "거래처별" else [(str(k), str(g.iloc[0][name]), g) for k, g in detail.groupby(
            {"담당자별": "담당자코드", "거래처종류별": "거래처종류코드", "거래처그룹별": "거래처그룹코드"}[dimension], sort=True, dropna=False)
            for name in [{"담당자별": "담당자명", "거래처종류별": "거래처종류명", "거래처그룹별": "거래처그룹명"}[dimension]]])
    label, paid = ("판매", "입금") if side == "sales" else ("매입", "출금")
    basis = "장부" if params["basis"] == "book" else "실"
    rows = []
    for code, name, universe in groups:
        part = universe.loc[universe["_turnover_visible"].eq(True)]
        if part.empty:
            continue
        monthly = {month: _sum(universe[MONTH_PREFIX+month].tolist()) for month in months}
        total = _sum(part["총잔고"].tolist())
        calc = engine.calculate_monthly_turnover(params["as_of"], total, monthly, history_from=oldest)
        bins = engine.turnover_amounts(calc)
        if dimension != "거래처별" and params["amount_mode"] == "합산":
            bins = dict.fromkeys(engine.TURNOVER_BUCKETS, 0)
            for r in part.to_dict("records"):
                own = engine.turnover_amounts(engine.calculate_monthly_turnover(params["as_of"], r["총잔고"],
                    {m: r[MONTH_PREFIX+m] for m in months}, history_from=oldest))
                if own is None:
                    bins = None
                    break
                for k in bins:
                    bins[k] += own[k]
        status = calc["status"]
        if total is None:
            status += " · " + "/".join(sorted(set(part["어음검증상태"])))
        elif status == "계산완료":
            status = "공식 산식 계산완료 · 독립 ERP 대사 미완료"
            if calc["days"] < 0:
                status += " · 기준월 특수식 음수일수 표시정책 추가확인"
            if calc["days"] == 300:
                status += " · 300일 구간경계 추가확인"
        if dimension != "거래처별":
            status += " · ERP 소계 포함범위 추가대사 필요"
        row = dict(집계기준=dimension, 집계값=code, 집계명=name or ("전체" if dimension == "전체" else "미등록"), 거래처수=len(part),
                   전월말잔고=_sum(part["이월"+basis+"잔고"].tolist()),
                   미도래어음=_sum(part["미도래어음"].tolist()), 총잔고=total,
                   약정회전일=part.iloc[0]["약정회전일"] if dimension == "거래처별" else None,
                   약정검증상태=("R030 설정값 · ERP 약정항목 독립대사 필요" if dimension == "거래처별"
                               and not pd.isna(part.iloc[0]["약정회전일"]) else "원천 미등록/미확인" if dimension == "거래처별" else "거래처별 설정값 참조"),
                   실회전일=calc["days"], 회전일검증상태=status,
                   어음검증상태=" / ".join(sorted(set(part["어음검증상태"]))),
                   소계월발생거래처수=len(universe), 기준일=params["as_of"])
        row["당월"+label+"액"] = _sum(part["합계금액"].tolist())
        row["당월"+paid+"액"] = _sum(part["입출금합계"].tolist())
        row["외상매출금" if side == "sales" else "외상매입금"] = _sum(part["기말"+basis+"잔고"].tolist())
        previous = date(int(params["as_of"][:4]), int(params["as_of"][4:6]), 1).toordinal()-1
        previous = date.fromordinal(previous).strftime("%Y%m")
        row["전월"+label+"금액"] = monthly.get(previous)
        row.update({k: bins[k] if bins is not None else None for k in engine.TURNOVER_BUCKETS})
        if dimension == "거래처별":
            for k in ("거래처코드", "거래처명", "담당자코드", "담당자명", "거래처종류코드", "거래처종류명", "거래처그룹코드", "거래처그룹명"):
                row[k] = part.iloc[0][k]
        row["실회전일(정밀값)"] = str(calc["days"]) if calc["days"] is not None else ""
        rows.append(row)
    identity = ["거래처코드", "거래처명", "담당자코드", "담당자명", "거래처종류명"] if dimension == "거래처별" else ["집계기준", "집계값", "집계명", "거래처수"]
    ordered = [*identity, "전월말잔고", "당월"+label+"액", "당월"+paid+"액",
               "외상매출금" if side == "sales" else "외상매입금", "미도래어음", "총잔고", "약정회전일", "실회전일",
               *engine.TURNOVER_BUCKETS, "전월"+label+"금액", "회전일검증상태", "어음검증상태", "약정검증상태", "소계월발생거래처수", "기준일", "실회전일(정밀값)"]
    full = pd.DataFrame(rows, dtype=object).reindex(columns=list(dict.fromkeys([*ordered, *(k for r in rows for k in r)])))
    shown = full.loc[:, [c for c in ordered if c != "실회전일(정밀값)"]].head(300).copy()
    conditions = ", ".join(f"{k}={v}" for k, v in params["filters"].items()) or "전체 거래처"
    stopped_policy = {True: "제외", False: "포함"}.get(params.get("exclude_stopped"), "조건 미기록(기존 원본)")
    summary = (f"회사 {scope['company_id']} · 기준일 {params['as_of']} · {conditions} · {basis} 기준 · {dimension} · "
               f"거래처 {len(visible):,}개 / 결과 {len(full):,}행 · 소계 월발생범위 {len(detail):,}개 · "
               f"소계 {params['amount_mode']} · 어음 {'포함' if params['include_notes'] else '제외'} · "
               f"중지 {stopped_policy} · "
               f"삭제 {'제외' if params['exclude_deleted'] else '포함'}")
    table = side+"_turnover"
    result = common.build_feature_result(table=table, title=TITLES[table], params=params, df=shown, summary_md=summary)
    result.update(df=full, df_display=shown, columns=list(shown), records=shown.to_dict("records"))
    exact = [c for c in full if c in {*engine.TURNOVER_BUCKETS, "전월말잔고", "미도래어음", "총잔고",
               "외상매출금", "외상매입금", "당월"+label+"액", "당월"+paid+"액", "전월"+label+"금액"}]
    meta = result["meta"]
    meta.update(query_scope=deepcopy(scope), room_id=room_id, source_room_id=room_id, full_source_verified=True,
                table_key="sims_"+uuid4().hex, source_table=table, query_summary=summary,
                row_count=len(full), row_count_total=len(full), export_row_count=len(full), row_count_display=len(shown),
                displayed_rows=len(shown), exact_columns=exact, integer_columns=["거래처수", "소계월발생거래처수", "약정회전일"],
                pinned_columns=[c for c in identity if c in full][:2], date_columns=["기준일"],
                turnover_params=deepcopy(params), turnover_dimension=dimension, turnover_audit=audit or {},
                turnover_result_rows=len(full), turnover_vendor_count=len(visible),
                result_status="success" if len(full) else "no_data")
    meta["turnover_facts"] = analysis_facts(full, params, vendors=len(visible), universe=len(detail), dimension=dimension)
    if not detail_only:
        source_meta = {**deepcopy(meta), "table_key": "sims_"+uuid4().hex, "row_count_total": len(detail),
                       "row_count": len(detail), "export_row_count": len(detail), "turnover_detail": True,
                       "turnover_dimension": dimension}
        result["_turnover_detail_source"] = dict(action=TITLES[table], params=params, df=detail.copy(deep=True), meta=source_meta)
    common.query_scope("IO_READ", expected=scope)
    engine._check_room(room_id)
    return result


def _result(side, params=None, *, expected_scope=None, room_id=None, today=None):
    started = perf_counter()
    detail, p, scope, room, audit = load_detail(side, params, expected_scope=expected_scope, room_id=room_id, today=today)
    result = build_result(side, detail, p, scope, room, audit=audit)
    result["meta"]["service_elapsed_ms"] = round((perf_counter()-started)*1000)
    log.info("[vendor_turnover.query] side=%s company_id=%s as_of=%s filter_keys=%s universe=%s visible=%s result=%s calculated=%s service_ms=%s",
             side, scope["company_id"], p["as_of"], ",".join(sorted(p["filters"])), len(detail),
             int(detail["_turnover_visible"].sum()), len(result["df"]),
             int(result["df"]["실회전일"].notna().sum()), result["meta"]["service_elapsed_ms"])
    return result


def get_sales_result(params=None, **kwargs):
    return _result("sales", params, **kwargs)


def get_purchase_result(params=None, **kwargs):
    return _result("purchase", params, **kwargs)


def get_export_df(params=None, *, source=None, expected_scope=None, **kwargs):
    return balance._export_df(source, expected_scope=expected_scope)
