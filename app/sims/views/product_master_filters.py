"""Shared Streamlit controls for the R040 product-master filter contract."""

from __future__ import annotations

import logging
from typing import Any, Mapping

import streamlit as st

from app.db.mssql_client import get_current_company_id, read_df
from app.sims.views.master_advanced_filters import render_master_audit_filter


log = logging.getLogger("ssai")


@st.cache_data(ttl=600, show_spinner=False)
def _company_product_code_name_options(gcode: str, company_id: int | None) -> list[str]:
    if company_id is None or get_current_company_id() != company_id:
        return ['전체']
    sql = """
SELECT DISTINCT LTRIM(RTRIM(Rd01_Hnm)) AS code_name
FROM dbo.Rddbc010 WITH (NOLOCK)
WHERE Rd01_Gcode = ?
  AND ISNULL(Rd01_Hnm, '') <> ''
ORDER BY LTRIM(RTRIM(Rd01_Hnm))
""".strip()
    try:
        df = read_df(sql, (str(gcode),))
    except Exception:
        log.exception("[product.master.filters] code option load failed gcode=%s", gcode)
        return ["전체"]
    if df is None or df.empty or "code_name" not in df.columns:
        return ["전체"]
    values = list(dict.fromkeys(str(value or "").strip() for value in df["code_name"].tolist()))
    return ["전체", *(value for value in values if value)]


def product_code_name_options(gcode: str) -> list[str]:
    return _company_product_code_name_options(gcode, get_current_company_id())


def render_product_master_filters(
    *,
    prefix: str,
    ns: str,
    defaults: Mapping[str, Any] | None = None,
    only_use_default: bool,
    display_caption: str = "",
    include_price_filters: bool = True,
    include_audit_filters: bool = True,
    include_only_use: bool = True,
    compact: bool = False,
    separate_name: bool = False,
    include_semantics: bool = False,
) -> dict[str, Any]:
    values = dict(defaults or {})
    group_options = product_code_name_options("0013")
    di_options = product_code_name_options("0004")
    class_options = product_code_name_options("0028")

    def selected(options: list[str], value: Any) -> int:
        text = str(value or "").strip()
        return options.index(text) if text in options else 0

    leading = st.columns(([1, 1.4, 1, 1, 1.6] if compact else [1, 1.4, 1, 1.6]) if separate_name else (4 if compact else 3))
    c1, c2, c3 = leading[:3]
    with c1:
        physic_cd = st.text_input("제품코드(정확)", value=str(values.get("physic_cd") or ""), key=f"{prefix}_physic_cd_{ns}")
    with c2:
        keyword = st.text_input("키워드(제품명/제품코드/보험코드)", value=str(values.get("product_keyword") or (None if separate_name else values.get("physic_nm")) or ""), key=f"{prefix}_keyword_{ns}")
    with c3:
        insu_cd = st.text_input("보험코드(정확)", value=str(values.get("insu_cd") or ""), key=f"{prefix}_insu_cd_{ns}")

    if compact:
        maker_nm = str(values.get("maker_nm") or "")
        unit_price = ""
        with leading[3]:
            barcode = st.text_input("바코드(정확, 1~5)", value=str(values.get("barcode") or ""), key=f"{prefix}_barcode_{ns}")
    else:
        secondary = st.columns(3 if include_price_filters else 2)
        c4, c5 = secondary[:2]
        with c4:
            maker_nm = st.text_input("제약사명 포함", value=str(values.get("maker_nm") or ""), key=f"{prefix}_maker_nm_{ns}")
        with c5:
            barcode = st.text_input("바코드(정확, 1~5)", value=str(values.get("barcode") or ""), key=f"{prefix}_barcode_{ns}")
        if include_price_filters:
            with secondary[2]:
                unit_price = st.text_input("단가(정확 또는 범위)", value=str(values.get("product_unit_price") or ""), key=f"{prefix}_unit_price_{ns}")
        else:
            unit_price = ""
            if display_caption:
                st.caption(display_caption)

    divisions = st.columns(5 if include_semantics else 3)
    c7, c8, c9 = divisions[:3]
    with c7:
        group_nm = st.selectbox("제품그룹명", group_options, index=selected(group_options, values.get("product_group_nm")), key=f"{prefix}_group_nm_{ns}")
    with c8:
        di_nm = st.selectbox("구분명", di_options, index=selected(di_options, values.get("product_di_nm")), key=f"{prefix}_di_nm_{ns}")
    with c9:
        class_nm = st.selectbox("제품분류명", class_options, index=selected(class_options, values.get("product_class_nm")), key=f"{prefix}_class_nm_{ns}")

    final_price_date, only_use = '', False
    if include_price_filters or include_only_use:
        advanced = iter(st.columns(int(include_price_filters) + int(include_only_use)))
        if include_price_filters:
            with next(advanced):
                final_price_date = st.text_input("최종단가변경일자(YYYYMMDD 또는 범위)", value=str(values.get("product_final_price_date") or ""), key=f"{prefix}_final_price_date_{ns}")
        if include_only_use:
            with next(advanced):
                only_use = st.checkbox("사용(Use_Gu=0)만", value=bool(values.get("product_only_use", only_use_default)), key=f"{prefix}_only_use_{ns}")
    if display_caption and include_price_filters:
        st.caption(display_caption)

    audit = (
        render_master_audit_filter(prefix=prefix, ns=ns, expanded=False)
        if include_audit_filters
        else {
            "add_user_nm": "", "add_date_from": "", "add_date_to": "",
            "mod_user_nm": "", "mod_date_from": "", "mod_date_to": "",
        }
    )
    extra = {}
    if separate_name:
        extra['physic_nm'] = leading[-1].text_input('제품명 포함', value=str(values.get('physic_nm') or ''), key=f'{prefix}_name_{ns}').strip()
    if include_semantics:
        from app.services.product_master_filter_contract import extract_product_di_semantic_group, extract_product_prescription_semantic

        a, b = divisions[3:]
        for col, key, choices, parse in (
            (a, 'product_di_semantic_group', ('보험약', '보험제품', '비보험약', '비보험제품'), extract_product_di_semantic_group),
            (b, 'product_prescription_semantic', ('전문의약품', '일반의약품'), extract_product_prescription_semantic),
        ):
            options = {'전체': '', **{label: parse(label) for label in choices}}
            labels = list(options)
            current = next((i for i, label in enumerate(labels) if options[label] == values.get(key)), 0)
            choice = col.selectbox('보험 구분' if col is a else '전문/일반', labels, index=current, key=f'{prefix}_{key}_{ns}')
            extra[key] = options[choice]
    if not compact:
        from app.services.product_master_filter_contract import extract_manufacturer_code
        maker_cd = extract_manufacturer_code(maker_nm or "", value_only=True)
        if maker_cd:
            extra["maker_cd"] = maker_cd
            maker_nm = ""
    return {
        **extra,
        "physic_cd": str(physic_cd or "").strip(),
        "product_keyword": str(keyword or "").strip(),
        "insu_cd": str(insu_cd or "").strip(),
        "barcode": str(barcode or "").strip(),
        "maker_nm": str(maker_nm or "").strip(),
        "product_group_nm": "" if group_nm == "전체" else str(group_nm),
        "product_di_nm": "" if di_nm == "전체" else str(di_nm),
        "product_class_nm": "" if class_nm == "전체" else str(class_nm),
        "product_unit_price": str(unit_price or "").strip(),
        "product_final_price_date": str(final_price_date or "").strip(),
        "product_only_use": bool(only_use),
        "product_add_user_nm": audit["add_user_nm"],
        "product_add_date_from": audit["add_date_from"],
        "product_add_date_to": audit["add_date_to"],
        "product_mod_user_nm": audit["mod_user_nm"],
        "product_mod_date_from": audit["mod_date_from"],
        "product_mod_date_to": audit["mod_date_to"],
    }
