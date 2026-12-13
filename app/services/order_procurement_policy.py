"""Approved warehouse eligibility and shared procurement price evidence."""

from xml.etree import ElementTree
import time

import pandas as pd

from app.db.mssql_client import get_current_company_id, query_to_df, read_only_request
from app.services.erp_table_query_service import registered_query_limits

VERSION = "order_procurement_20261208_v2"
_HANDLING_DIRECT_PRODUCT_LIMIT = 64
PRICE_FIELDS = (
    "단가근거일자",
    "단가근거거래처코드",
    "단가근거적용처코드",
    "단가근거전표",
    "단가세금기준",
    "단가금액계약",
    "과세구분",
    "단가원천필드",
    "고가판정단가",
)


def _code(value):
    return "" if value is None or pd.isna(value) else str(value).strip()


def _decimal(value):
    from app.services.order_calculation_service import decimal_or_none

    return decimal_or_none(value)


def product_xml(products):
    root = ElementTree.Element("codes")
    for code in sorted(set(products)):
        if not isinstance(code, str) or not code.strip():
            raise ValueError("제품 코드 범위를 확인하세요.")
        ElementTree.SubElement(root, "c").text = code
    return ElementTree.tostring(root, encoding="unicode")


def product_filter(column):
    return (
        column + " IN (SELECT X.C.value('(text())[1]', 'varchar(50)') "
        "FROM (SELECT CAST(? AS xml) payload) S CROSS APPLY S.payload.nodes('/codes/c') X(C))"
    )


def _supplier_pairs_xml(pairs):
    root = ElementTree.Element('pairs')
    for product, vendor in sorted(pairs):
        ElementTree.SubElement(root, 'p', c=product, v=vendor)
    return ElementTree.tostring(root, encoding='unicode')


def _xml_scope(items, encode):
    # Shred small XML documents in one statement. Leave room under SQL
    # Server's 2100-parameter limit for dates, IO codes and other predicates.
    ordered = sorted(set(items))
    chunk = max(_HANDLING_DIRECT_PRODUCT_LIMIT, (len(ordered) + 999) // 1000)
    documents = [encode(ordered[i:i + chunk]) for i in range(0, len(ordered), chunk)]
    if len(documents) == 1:
        return '(SELECT CAST(? AS xml) payload) S', documents
    bindings = ','.join('(CAST(? AS nvarchar(max)))' for _ in documents)
    return f'(VALUES {bindings}) V(txt) CROSS APPLY (SELECT CAST(V.txt AS xml) payload) S', documents


def _query(params, sql, values, columns):
    company = params.get("company_id")
    if company is None or int(company) != get_current_company_id():
        raise PermissionError("현재 회사의 발주 원천을 확인하세요.")
    from app.services.order_calculation_service import _source_measurement

    outer = _source_measurement.get()
    started = time.perf_counter()
    with read_only_request(timeout_seconds=120) as measurement:
        frame = query_to_df(sql, tuple(values))
    if outer is not None and outer is not measurement:
        outer["queries"].extend(measurement["queries"])
    if not isinstance(frame, pd.DataFrame) or not set(columns).issubset(frame):
        raise ValueError(
            "발주 정책 원천 조회가 불완전합니다. 무거래로 처리하지 않았습니다."
        )
    frame.attrs["procurement_query_ms"] = (time.perf_counter() - started) * 1000
    if len(frame) > registered_query_limits(params).source_top:
        raise ValueError(
            "발주 정책 원천 안전 한도를 초과했습니다. 부분 계산하지 않았습니다."
        )
    if int(company) != get_current_company_id():
        raise PermissionError("조회 중 회사가 변경되었습니다.")
    return frame


def load_handling(params, products, reference):
    from app.services.saved_io_scope import resolve_saved_io_scope
    from app.services import rddbc170_rddbc180_order_service as order

    stocks = list(params.get("stock_cd_list") or [])
    ios = resolve_saved_io_scope(
        params.get("io_gu_list") or [], confirmed_trade_roles=True
    )
    if (
        not products
        or not stocks
        or not ios.normal_inbound_codes
        or not ios.outbound_codes
    ):
        raise ValueError("취급 근거의 제품·재고위치·정상 수불 범위가 없습니다.")
    start = (pd.Timestamp(reference) - pd.DateOffset(years=1)).strftime("%Y%m%d")
    end = reference.strftime("%Y%m%d")
    # Hundreds of bound products can drive repeated date-range seeks. Keep
    # point queries narrow; otherwise aggregate the authorized warehouse once.
    bounded = len(products) <= _HANDLING_DIRECT_PRODUCT_LIMIT
    parts = []
    values = []
    for table, prefix, day, codes, kind in (
        ("Rddbc110", "Rd11", "In", ios.normal_inbound_codes, "입고"),
        ("Rddbc120", "Rd12", "Out", ios.outbound_codes, "출고"),
    ):
        parts.append(f"""SELECT RTRIM({prefix}_Physic_Cd) product, N'{kind}' kind,
          COUNT_BIG(*) source_rows, MAX({prefix}_{day}_YyMmDd) last_date, CONVERT(bigint,0) ambiguous
          FROM dbo.{table} WHERE {prefix}_{day}_YyMmDd>=? AND {prefix}_{day}_YyMmDd<=?
           AND {prefix}_Io_Gu_Gcode='0012' AND {prefix}_Io_Gu IN ({",".join("?" for _ in codes)})
           AND {prefix}_Stock_Cd_Gcode='0018' AND {prefix}_Stock_Cd IN ({",".join("?" for _ in stocks)})
           {"AND " + prefix + "_Physic_Cd IN (" + ",".join("?" for _ in products) + ")" if bounded else ""}
          GROUP BY {prefix}_Physic_Cd""")
        values.extend([start, end, *codes, *stocks, *(products if bounded else [])])
    clauses = [
        order._NORMAL_ORDER_PREDICATE,
        "D.Rd18_Or_Di IN ('1','2')",
        "H.Rd17_Or_YyMmDd<=?",
        "D.Rd18_Quantity+D.Rd18_Oquantity-CASE WHEN D.Rd18_Or_Di='2' THEN D.Rd18_In_Quantity ELSE 0 END>0",
    ]
    planned_values = [end]
    # Resolve remarks only for pending details in the point-query scope.
    # Broad requests retain the warehouse aggregate to avoid repeated range seeks.
    if bounded:
        clauses.append("D.Rd18_Physic_Cd IN (" + ",".join("?" for _ in products) + ")")
        planned_values.extend(products)
    mapping = f"""SELECT D.Rd18_Stock_Cd,D.remark,
        {order._ORDER_STOCK_CD_SQL} resolved_stock,OrderLocation.match_count ambiguous
        FROM LocationKeys D CROSS APPLY(SELECT D.remark Rd17_Other1) H
        {order._ORDER_STOCK_APPLIES}"""
    if not params.get('_order_saved_stock_cd_list'):
        raise ValueError('전체 저장 재고위치가 없어 공란 발주의 위치를 확인할 수 없습니다.')
    mapping, mapping_values = order._bind_saved_order_locations(mapping, [], params)
    # When a detail has a location code the common resolver never reads its remark.
    # Keep the entire original remark for blank locations (including ambiguous matches).
    remark_key = ("CASE WHEN NULLIF(LTRIM(RTRIM(D.Rd18_Stock_Cd)), '') IS NULL "
                  "THEN COALESCE(CONVERT(nvarchar(max),H.Rd17_Other1),N'') ELSE N'' END")
    planned_sql = f"""WITH PolicyPending AS (
       SELECT RTRIM(D.Rd18_Physic_Cd) product,
         COALESCE(NULLIF(LTRIM(RTRIM(D.Rd18_Stock_Cd)),''),'') raw_stock,
         {remark_key} remark,
         COUNT_BIG(*) source_rows,MAX(H.Rd17_Or_YyMmDd) last_date
       {order._ORDER_PRICE_HISTORY_MINIMAL_JOINS}
       WHERE {" AND ".join(clauses)}
       GROUP BY D.Rd18_Physic_Cd,COALESCE(NULLIF(LTRIM(RTRIM(D.Rd18_Stock_Cd)),''),''),
         {remark_key}
    ),LocationKeys AS (
       SELECT DISTINCT raw_stock Rd18_Stock_Cd,remark FROM PolicyPending
    ),LocationMap AS ({mapping})
    SELECT P.product,N'예정' kind,SUM(P.source_rows) source_rows,MAX(P.last_date) last_date,
       SUM(CASE WHEN L.ambiguous>1 THEN P.source_rows ELSE CONVERT(bigint,0) END) ambiguous
    FROM PolicyPending P JOIN LocationMap L ON P.raw_stock=L.Rd18_Stock_Cd AND P.remark=L.remark
    WHERE L.resolved_stock IN ({",".join("?" for _ in stocks)}) GROUP BY P.product"""
    planned_values.extend([*mapping_values, *stocks])
    sql = " UNION ALL ".join(parts)
    frame = _query(
        params,
        sql,
        values,
        ("product", "kind", "source_rows", "last_date", "ambiguous"),
    )
    planned = _query(
        params,
        planned_sql,
        planned_values,
        ("product", "kind", "source_rows", "last_date", "ambiguous"),
    )
    frame = pd.concat([frame, planned], ignore_index=True)
    if len(frame) > registered_query_limits(params).source_top:
        raise ValueError(
            "취급 근거의 전체 집계 한도를 초과했습니다. 부분 계산하지 않았습니다."
        )
    frame = frame.loc[frame["product"].map(_code).isin(products)].copy()
    if (
        frame["ambiguous"].fillna(0).gt(0).any()
        or frame.duplicated(["product", "kind"]).any()
    ):
        raise ValueError("취급 예정의 재고위치 또는 제품 집계가 모호합니다.")
    if frame["source_rows"].isna().any() or frame["source_rows"].le(0).any():
        raise ValueError("취급 근거의 원천 행수를 확인하세요.")
    return {
        "complete": True,
        "period": (start, end),
        "records": frame,
        "version": VERSION,
    }


def eligibility(product, params, handling, stock, pending):
    if not handling or not handling.get("complete"):
        raise ValueError("취급 근거를 확보하지 못해 발주대상을 제외하지 않았습니다.")
    reasons = []
    if product in (params.get("exact_product_codes") or ()) or any(
        params.get(k)
        for k in ("physic_cd", "physic_nm", "product_keyword", "insu_cd", "barcode")
    ):
        reasons.append("사용자 제품 직접 지정")
    if "by_product" not in handling:
        handling["by_product"] = {
            _code(p): tuple(part["kind"])
            for p, part in handling["records"].groupby("product", sort=False)
        }
    reasons.extend(
        "최근1년 정상" + k if k != "예정" else "정상 미입고 발주에 의한 취급 예정"
        for k in handling["by_product"].get(product, ())
    )
    if stock is not None and stock != 0:
        reasons.append("현재고 있음(음수 포함)")
    if pending is not None and pending > 0:
        reasons.append("정상 미입고 있음")
    if stock is None:
        reasons.append("현재고 원천 미확정: 제외 보류")
    if pending is None:
        reasons.append("미입고 원천 미확정: 제외 보류")
    return (
        bool(reasons),
        " / ".join(dict.fromkeys(reasons)),
        "" if reasons else "선택 재고위치의 취급 근거 없음",
    )


def source_product_scope(params, master, demand, pending, handling):
    """Keep display/selection separate from unit and unit-price source work."""
    from app.services import order_calculation_service as base

    demand_rows = base._index(pd.DataFrame(demand, copy=False).filter(
        items=['제품코드', '현재재고수량', '실재고수량']))
    pending_rows = base._index(pd.DataFrame(pending, copy=False).filter(
        items=['제품코드', '입고예정수량']))
    scope = {key: set() for key in ('history', 'review', 'reference')}
    if master.empty:
        return scope
    columns = ['제품코드', '출고자료상태'] if '출고자료상태' in master else ['제품코드']
    for row in pd.DataFrame(master, copy=False)[columns].to_dict('records'):
        code = _code(row['제품코드'])
        d = demand_rows.get(code, {})
        stock = _decimal(d.get('현재재고수량'))
        if stock is None:
            stock = _decimal(d.get('실재고수량'))
        if params.get('stock_apply_nm') and not params.get('stock_apply_cd'):
            stock = None
        outstanding = _decimal(pending_rows.get(code, {}).get('입고예정수량', 0))
        included, _, _ = eligibility(code, params, handling, stock, outstanding)
        key = ('reference' if not included else 'review'
               if row.get('출고자료상태') == '승인자료에 제품 없음' else 'history')
        scope[key].add(code)
    return scope


def load_order_rows(params, products, start, end):
    from app.services import rddbc170_rddbc180_order_service as order

    if not products:
        return pd.DataFrame()
    limit = registered_query_limits(params).source_top
    small = len(products) <= _HANDLING_DIRECT_PRODUCT_LIMIT
    if small:
        product_clause = "D.Rd18_Physic_Cd IN (" + ",".join("?" for _ in products) + ")"
        binds = list(products)
    else:
        scope, binds = _xml_scope(products, product_xml)
        product_clause = ("D.Rd18_Physic_Cd IN (SELECT X.C.value('(text())[1]', 'varchar(50)') "
                          f"FROM {scope} CROSS APPLY S.payload.nodes('/codes/c') X(C))")
    sql = f"""SELECT TOP {limit + 1} RTRIM(D.Rd18_Physic_Cd) [제품코드],
      RTRIM(D.Rd18_OrVen_Cd) [발주거래처코드],RTRIM(H.Rd17_Or_YyMmDd) [발주일자],
      D.Rd18_Or_Seq [발주순번],D.Rd18_Orsub_Seq [상세순번],
      RTRIM(D.Rd18_Cost_Apply_Cd) [단가적용처코드],D.Rd18_Unit_Cost [단가],
      D.Rd18_Quantity [발주수량],D.Rd18_Supply_Price [단가근거공급가액],D.Rd18_Tax_Price [단가근거세액],RTRIM(D.Rd18_Or_Di) [발주상태코드]
      {order._ORDER_PRICE_HISTORY_MINIMAL_JOINS}
      WHERE H.Rd17_Or_YyMmDd>=? AND H.Rd17_Or_YyMmDd<=?
       AND {product_clause}
       AND D.Rd18_Or_Di IN ('1','2','3') AND {order._NORMAL_ORDER_PREDICATE}
      ORDER BY H.Rd17_Or_YyMmDd DESC,D.Rd18_OrVen_Cd,D.Rd18_Or_Seq,D.Rd18_Orsub_Seq"""
    frame = _query(
        params,
        sql,
        [start, end, *binds],
        (
            "제품코드",
            "발주거래처코드",
            "발주일자",
            "단가",
            "발주수량",
            "단가적용처코드",
            "발주순번",
            "상세순번",
            "발주상태코드",
        ),
    )
    if frame.duplicated(["발주일자", "발주거래처코드", "발주순번", "상세순번"]).any():
        raise ValueError("발주이력 원천 식별키가 중복됩니다.")
    return frame


def history_prices(frame, key):
    if frame is None or frame.empty:
        return {}
    frame = frame.copy()
    frame = frame.loc[
        frame["단가"].map(_decimal).map(lambda v: v is not None and v > 0)
    ]
    frame = frame.sort_values(
        ["발주일자", "발주거래처코드", "발주순번", "상세순번"],
        ascending=[False, True, True, True],
        kind="stable",
    )
    return {
        (_code(r["제품코드"]), _code(r[key])): r
        for r in frame.drop_duplicates(["제품코드", key]).to_dict("records")
    }


def load_inbound_prices(params, products, reference, *, supplier_pairs=None):
    from app.services.saved_io_scope import resolve_saved_io_scope

    if not products:
        return {}
    codes = resolve_saved_io_scope(
        params["io_gu_list"], confirmed_trade_roles=True
    ).normal_inbound_codes
    limit = registered_query_limits(params).source_top
    fields = """RTRIM(I.Rd11_Physic_Cd) product,RTRIM(I.Rd11_Ven_Cd) vendor,
      I.Rd11_Fin_Unit_Cost price,RTRIM(I.Rd11_In_YyMmDd) day,I.Rd11_In_Seq seq,
      RTRIM(I.Rd11_Cost_Apply_Cd) application,I.Rd11_Fixed_Flag closing_flag"""
    filters = f"""I.Rd11_In_YyMmDd<=? AND I.Rd11_Io_Gu_Gcode='0012'
      AND I.Rd11_Io_Gu IN ({",".join("?" for _ in codes)})
      AND I.Rd11_Quantity>0 AND I.Rd11_Fin_Unit_Cost>0"""
    latest = 'I.Rd11_In_YyMmDd DESC,I.Rd11_In_Seq DESC'
    date_io = [reference.strftime("%Y%m%d"), *codes]
    if supplier_pairs is not None:
        pairs = set(supplier_pairs)
        product_scope = set(products)
        if not pairs or any(p not in product_scope or not isinstance(v, str) for p, v in pairs):
            raise ValueError('입고 확정단가의 제품·발주처 범위가 올바르지 않습니다.')
        scope, binds = _xml_scope(pairs, _supplier_pairs_xml)
        sql = f"""SELECT TOP {limit + 1} R.*,CONVERT(bigint,1) rn FROM (
          SELECT DISTINCT X.P.value('@c', 'varchar(50)') product,
                          X.P.value('@v', 'varchar(50)') vendor
          FROM {scope} CROSS APPLY S.payload.nodes('/pairs/p') X(P)
        ) PairScope CROSS APPLY (SELECT TOP (1) {fields} FROM dbo.Rddbc110 I
          WHERE PairScope.product=I.Rd11_Physic_Cd AND PairScope.vendor=I.Rd11_Ven_Cd
          AND {filters} ORDER BY {latest}) R ORDER BY R.product,R.vendor"""
        values = [*binds, *date_io]
    else:
        sql = f"""WITH R AS (SELECT {fields},
          ROW_NUMBER() OVER(PARTITION BY I.Rd11_Physic_Cd,I.Rd11_Ven_Cd ORDER BY {latest}) rn
          FROM dbo.Rddbc110 I WHERE {filters} AND {product_filter('I.Rd11_Physic_Cd')})
          SELECT TOP {limit + 1} * FROM R WHERE rn=1 ORDER BY product,vendor"""
        values = [*date_io, product_xml(products)]
    frame = _query(
        params,
        sql,
        values,
        ("product", "vendor", "price", "day", "seq", "application"),
    )
    if frame.duplicated(["product", "vendor"]).any():
        raise ValueError("입고 확정단가 식별키가 중복됩니다.")
    return {
        (_code(r["product"]), _code(r["vendor"])): r for r in frame.to_dict("records")
    }


def empty_book(reference):
    return {
        "version": VERSION,
        "reference": reference.isoformat(),
        "contracts": {},
        "contract_records": {},
        "app_recent": {},
        "app_year": {},
        "vendor_recent": {},
        "vendor_year": {},
        "inbound": {},
        "application_coverage": set(),
        "vendor_coverage": set(),
        "unit_history": pd.DataFrame(),
        "query_count": 0,
        "tax_modes": {},
        "tax_contract_verified": False,
    }


def contract_records(frame):
    from app.services.order_calculation_service import _contract_purchase_price_map

    prices = _contract_purchase_price_map(frame)
    rows = (
        {
            (_code(r["제품코드"]), _code(r["단가적용거래처"])): r
            for r in frame.to_dict("records")
        }
        if not frame.empty
        else {}
    )
    return prices, rows


def select_price(book, product, vendor, application):
    if (
        book.get("company_id") is not None
        and int(book["company_id"]) != get_current_company_id()
    ):
        raise PermissionError("다른 회사의 가격 근거를 재사용하지 않았습니다.")
    if (
        book.get("version") != VERSION
        or (product, application) not in book["application_coverage"]
    ):
        raise ValueError(
            "해당 단가적용처의 가격 원천을 확인하지 못했습니다. 부모/다른 병원 가격으로 대체하지 않았습니다."
        )
    app = (product, application)
    supplier = (product, vendor)
    price = book["contracts"].get(app)
    source = "계약단가"
    row = book["contract_records"].get(app, {})
    evidence = {
        "단가근거일자": _code(row.get("계약시작일자")),
        "단가근거거래처코드": "",
        "단가근거적용처코드": application,
        "단가근거전표": "R070",
        "단가세금기준": "기존 공급가 산식 적용·ERP 정산 별도 확인",
    }
    if price is None:
        for key, name, pair in (
            ("app_recent", "최근3개월발주단가", app),
            ("app_year", "최근1년발주단가", app),
            ("vendor_recent", "실제발주처 최근3개월발주단가", supplier),
            ("vendor_year", "실제발주처 최근1년발주단가", supplier),
        ):
            row = book[key].get(pair)
            if row:
                price = _decimal(row["단가"])
                source = name
                evidence = {
                    "단가근거일자": _code(row["발주일자"]),
                    "단가근거거래처코드": _code(row["발주거래처코드"]),
                    "단가근거적용처코드": _code(row["단가적용처코드"]),
                    "단가근거전표": f"R170/R180:{row['발주순번']}:{row['상세순번']}",
                    "단가세금기준": "기존 공급가 산식 적용·ERP 정산 별도 확인",
                }
                break
    if price is None:
        if supplier not in book["vendor_coverage"]:
            raise ValueError("실제 발주처의 대체 가격 원천이 미조회 상태입니다.")
        row = book["inbound"].get(supplier)
        if row:
            price = _decimal(row["price"])
            source = "정상입고 확정단가"
            evidence = {
                "단가근거일자": _code(row["day"]),
                "단가근거거래처코드": _code(row["vendor"]),
                "단가근거적용처코드": _code(row["application"]),
                "단가근거전표": f"R110:{row['seq']}",
                "단가세금기준": "확인 필요: 확정단가 원값 사용·공급가/세금포함 변환 미승인·금액 참고",
            }
    tax_mode = book.get("tax_modes", {}).get(
        product, "과세" if not book.get("tax_contract_verified") else "미확정"
    )
    if price is None:
        return (
            None,
            "미확정",
            {
                **{k: "" for k in PRICE_FIELDS},
                "과세구분": tax_mode,
                "단가금액계약": "미확정",
            },
        )
    if price <= 0:
        raise ValueError("발주단가가 유효한 양수가 아닙니다.")
    field = "Rd11_Fin_Unit_Cost" if source == "정상입고 확정단가" else "Rd18_Unit_Cost"
    basis = "포함" if source == "정상입고 확정단가" else "별도"
    if source == "계약단가":
        field = next(
            (
                name
                for name in ("실입고단가", "장부입고단가", "otc 입고단가")
                if _decimal(row.get(name)) is not None and _decimal(row[name]) > 0
            ),
            "계약단가",
        )
        if book.get("tax_contract_verified") and field != "실입고단가":
            basis = "미확정"
    elif source != "정상입고 확정단가" and book.get("tax_contract_verified"):
        basis = order_price_basis(row, tax_mode=tax_mode)
    evidence.update(
        {
            "단가금액계약": basis,
            "과세구분": tax_mode,
            "단가원천필드": field,
            "단가세금기준": ("부가세 " + basis + " · " + tax_mode)
            if basis != "미확정"
            else "발주전표 금액과 단가의 세금 기준 확인 필요",
        }
    )
    from app.services.order_calculation_contract import high_price_value

    evidence["고가판정단가"] = high_price_value(price, evidence)
    return price, source, evidence


def order_price_basis(row, *, tax_mode=None):
    from decimal import Decimal, ROUND_HALF_UP

    quantity = _decimal(row.get("발주수량"))
    supply = _decimal(row.get("단가근거공급가액"))
    tax = _decimal(row.get("단가근거세액"))
    price = _decimal(row.get("단가"))
    if (
        quantity is None
        or quantity <= 0
        or supply is None
        or tax is None
        or price is None
    ):
        return "미확정"
    gross = (quantity * price).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    if tax == 0:
        return "별도" if tax_mode in ("면세", "영세") and gross == supply else "미확정"
    if tax > 0 and gross == supply:
        return "별도"
    if gross == supply + tax and supply > 0:
        return "포함"
    return "미확정"


def product_tax_mode(name):
    label = _code(name).replace(" ", "")
    if label in ("면세", "면세품", "면세제품", "면세상품"):
        return "면세"
    if label in ("영세", "영세율", "영세율품"):
        return "영세"
    if label in (
        "일반",
        "일반품",
        "과세",
        "과세품",
    ):
        return "과세"
    return "미확정"


def enrich_vendor_sources(
    book, params, products, vendors, reference, *, unit_products=()
):
    start3 = (pd.Timestamp(reference) - pd.DateOffset(months=3)).strftime("%Y%m%d")
    end = reference.strftime("%Y%m%d")
    needed = set(products) | set(unit_products)
    recent = (
        load_order_rows(params, sorted(needed), start3, end)
        if needed
        else pd.DataFrame()
    )
    book["query_count"] += bool(needed)
    book["unit_history"] = recent
    book["recent_products"] = needed
    book["year_products"] = set()
    book["year_history"] = pd.DataFrame()
    book["inbound_products"] = set()
    book['inbound_pairs'] = set()
    book["vendor_recent"].update(history_prices(recent, "발주거래처코드"))
    missing = {
        p for p, v in vendors if p in products and (p, v) not in book["vendor_recent"]
    }
    if missing:
        start1 = (pd.Timestamp(reference) - pd.DateOffset(years=1)).strftime("%Y%m%d")
        year = load_order_rows(
            params,
            sorted(missing),
            start1,
            (
                pd.Timestamp(reference) - pd.DateOffset(months=3) - pd.Timedelta(days=1)
            ).strftime("%Y%m%d"),
        )
        book["query_count"] += 1
        book["year_products"] = set(missing)
        book["year_history"] = year
        book["vendor_year"].update(history_prices(year, "발주거래처코드"))
    missing_pairs = {
        (p, v)
        for p, v in vendors
        if p in products
        and (p, v) not in book["vendor_recent"]
        and (p, v) not in book["vendor_year"]
    }
    if missing_pairs:
        missing = sorted({p for p, _ in missing_pairs})
        book['inbound'].update(load_inbound_prices(params, missing, reference, supplier_pairs=missing_pairs))
        book['inbound_pairs'] = missing_pairs
        book["query_count"] += 1
    book["vendor_coverage"].update((p, v) for p, v in vendors if p in products)
    return book


def load_contract_pairs(params, pairs, reference):
    from app.services.rddbc070_service import get_rddbc070_current_df

    if not pairs:
        return pd.DataFrame()
    frame = get_rddbc070_current_df(
        {
            "company_id": params["company_id"],
            "as_of": reference.strftime("%Y%m%d"),
            "_order_contract_projection_only": True,
            "_order_contract_pairs": sorted(pairs),
        }
    )
    if frame.attrs.get("full_source_limit_hit"):
        raise ValueError("병원 계약단가 원천이 부분 자료입니다.")
    return frame


def general_sources(params, sources, reference):
    from app.services import order_calculation_service as base

    if not params.get("_order_saved_stock_cd_list"):
        from app.services.order_stock_location_scope import prepare_order_stock_scope

        params, error, _ = prepare_order_stock_scope(params, saved_only=True)
        if error or not params.get("_order_saved_stock_cd_list"):
            raise ValueError(
                "회사의 전체 저장 재고위치를 확인하지 못해 공란 발주 위치를 임의 배정하지 않았습니다."
            )
        sources["source_params"] = params

    handling = sources.get('handling')
    if handling is None:
        handling = load_handling(params, base._normalized_product_codes(sources['base']), reference)
    scope = sources.get('procurement_source_scope')
    if scope is None:
        scope = source_product_scope(params, sources['base'], sources['demand'], sources['pending'], handling)
    products = scope['history']
    suppliers = base._index(sources["suppliers"], "product_code")
    vendors = set()
    units = set()
    prices = set()
    book = empty_book(reference)
    book["company_id"] = params["company_id"]
    book["tax_contract_verified"] = True
    book["tax_modes"] = {
        _code(r["제품코드"]): product_tax_mode(r.get("제품세금분류"))
        for r in sources["base"].to_dict("records")
    }
    book["contracts"], book["contract_records"] = contract_records(
        sources["contracts"].get("df", pd.DataFrame())
    )
    book["app_recent"] = history_prices(sources["order_history_3m"], "단가적용처코드")
    book["app_year"] = history_prices(sources["order_history_1y"], "단가적용처코드")
    application = _code(params.get("cost_apply_cd"))
    if not application:
        raise ValueError("지정 단가적용처의 정확한 코드를 먼저 확인하세요.")
    book["application_coverage"] = {(p, application) for p in products}
    groups = base._history_index(sources["order_history_unit"])
    start = (pd.Timestamp(reference) - pd.DateOffset(months=1)).strftime("%Y%m%d")
    period = sources["order_history_unit_period"]
    if (
        not sources["order_history_complete"]
        or not sources["order_history_price_complete"]
    ):
        raise ValueError(
            "발주 단위/가격 이력이 불완전하여 추가 근거로 우회하지 않았습니다."
        )
    for row in sources["base"].to_dict("records"):
        product = _code(row["제품코드"])
        if product not in products:
            continue
        if (
            (product, application) not in book["contracts"]
            and (product, application) not in book["app_recent"]
            and (product, application) not in book["app_year"]
        ):
            prices.add(product)
        for vendor in dict.fromkeys(base.vendor_identity(
                row, suppliers.get(product, {}), registered=registered
        )[0] for registered in (False, True)):
            vendors.add((product, vendor))
            unit, _, _ = base._infer_unit_from_windows(
                groups.get((product, vendor), []), recent_start=start, period=period
            )
            if unit is None:
                units.add(product)
    enrich_vendor_sources(book, params, prices, vendors, reference, unit_products=units)
    book['eligible_products'] = products | scope['review']
    return {
        "procurement_policy_version": VERSION,
        "handling": handling,
        "price_book": book,
    }


def hospital_book(
    params, required, parents, reference, *, contract_frame=None, seed=None
):
    book = empty_book(reference)
    book["company_id"] = params["company_id"]
    book["tax_contract_verified"] = True
    book["tax_modes"] = {
        _code(r["제품코드"]): r.get("과세구분", "미확정")
        for r in parents.to_dict("records")
    }
    seed = seed or {}
    if seed and (
        seed.get("company_id") != params["company_id"]
        or seed.get("reference") != reference.isoformat()
        or seed.get("version") != VERSION
    ):
        raise ValueError("가격 원천의 회사·기준일·계약 버전이 다릅니다.")
    if contract_frame is None:
        covered = seed.get("application_coverage", set()) & set(required)
        known = pd.DataFrame(
            [
                row
                for pair, row in seed.get("contract_records", {}).items()
                if pair in covered
            ]
        )
        fresh = load_contract_pairs(params, set(required) - covered, reference)
        contract_frame = pd.concat([known, fresh], ignore_index=True)
    book["contracts"], book["contract_records"] = contract_records(contract_frame)
    book["application_coverage"] = set(required)
    missing = {p for p, a in required if (p, a) not in book["contracts"]}
    start3 = (pd.Timestamp(reference) - pd.DateOffset(months=3)).strftime("%Y%m%d")
    end = reference.strftime("%Y%m%d")
    recent_needed = set(missing)
    fresh_products = missing - seed.get("recent_products", set())
    old = seed.get("unit_history", pd.DataFrame())
    old = (
        old.loc[old["제품코드"].map(_code).isin(missing)].copy()
        if not old.empty
        else old
    )
    fresh = (
        load_order_rows(params, sorted(fresh_products), start3, end)
        if fresh_products
        else pd.DataFrame()
    )
    recent = pd.concat([old, fresh], ignore_index=True)
    book["query_count"] += bool(fresh_products)
    book["recent_products"] = recent_needed
    book["unit_history"] = recent
    book["app_recent"] = history_prices(recent, "단가적용처코드")
    book["vendor_recent"] = history_prices(recent, "발주거래처코드")
    missing = {
        p
        for p, a in required
        if (p, a) not in book["contracts"] and (p, a) not in book["app_recent"]
    }
    if missing:
        fresh_products = missing - seed.get("year_products", set())
        old = seed.get("year_history", pd.DataFrame())
        old = (
            old.loc[old["제품코드"].map(_code).isin(missing)].copy()
            if not old.empty
            else old
        )
        fresh = (
            load_order_rows(
                params,
                sorted(fresh_products),
                (pd.Timestamp(reference) - pd.DateOffset(years=1)).strftime("%Y%m%d"),
                (
                    pd.Timestamp(reference)
                    - pd.DateOffset(months=3)
                    - pd.Timedelta(days=1)
                ).strftime("%Y%m%d"),
            )
            if fresh_products
            else pd.DataFrame()
        )
        year = pd.concat([old, fresh], ignore_index=True)
        book["query_count"] += bool(fresh_products)
        book["year_products"] = set(missing)
        book["year_history"] = year
        book["app_year"] = history_prices(year, "단가적용처코드")
        book["vendor_year"] = history_prices(year, "발주거래처코드")
    vendors = {
        (str(r["제품코드"]).strip(), str(r["발주처코드"]).strip())
        for r in parents.to_dict("records")
    }
    vendor_map = dict(vendors)
    missing = {
        p
        for p, a in required
        if (p, a) not in book["contracts"]
        and (p, a) not in book["app_recent"]
        and (p, a) not in book["app_year"]
        and (p, vendor_map[p]) not in book["vendor_recent"]
        and (p, vendor_map[p]) not in book["vendor_year"]
    }
    if missing:
        pairs = {(p, vendor_map[p]) for p in missing}
        covered = (pairs & seed.get('inbound_pairs', set())) | {
            pair for pair in pairs if pair[0] in seed.get('inbound_products', set())
        }
        fresh = pairs - covered
        book["inbound"] = {
            pair: row
            for pair, row in seed.get("inbound", {}).items()
            if pair in covered
        }
        if fresh:
            book["inbound"].update(
                load_inbound_prices(params, sorted({p for p, _ in fresh}), reference, supplier_pairs=fresh)
            )
        book['inbound_pairs'] = pairs
        book["query_count"] += bool(fresh)
    book["vendor_coverage"] = vendors
    return book
