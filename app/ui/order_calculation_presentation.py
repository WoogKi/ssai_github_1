"""Ordering-only labels, numeric presentation and field documentation."""
import re

LABELS = {'적용 필요예정수량': '적정재고 수량', '월 기준 예상수량': '월 매출예상수량',
          '발주처': '실제 발주처', '발주처코드': '실제 발주처코드',
          'base_demand_qty': '기준수요수량', 'recent_3m_avg': '추세계산 최근3개월평균',
          'previous_3m_avg': '추세계산 이전3개월평균', 'trend_rate': '추세계산 증감률',
          'trend_adjustment': '추세계산 수요조정률', 'adjusted_demand_qty': '추세조정 수요수량',
          'raw_order_qty': '단위조정 전 발주수량', 'final_recommended_qty': '최종 추천수량(근거)',
          'fallback_reason': '대체 근거', '발주trigger': '발주 판단 충족',
          '적용 horizon 영업일수': '적용 구간 영업일수', 'horizon 예정수량': '구간 예정수량',
          'horizon 필요예정수량': '구간 필요예정수량', '수요 authority 월': '수요 기준월'}
INTERNAL_NUMERIC_COLUMNS = frozenset(('base_demand_qty', 'recent_3m_avg', 'previous_3m_avg',
    'trend_rate', 'trend_adjustment', 'adjusted_demand_qty', 'raw_order_qty', 'final_recommended_qty'))
RATIO_COLUMNS = frozenset(('추정손익률', 'trend_rate', 'trend_adjustment'))
PERCENT_COLUMNS = RATIO_COLUMNS | {'추세증감률', '수요조정률'}
INTEGER_COLUMNS = frozenset(('발주공급가액', '발주세액', '발주금액(부가세포함)',
                             '추천 발주수량', '실제 발주수량', '발주단위'))
GENERAL_FIELDS = ('제품코드', '제품명', '규격', '발주처', '출고빈도등급', '추세판정',
    '재고수량', '입고예정수량', '계산 발주수량', '발주단위', '추천 발주수량', '실제 발주수량',
    '발주단가', '발주금액(부가세포함)', '계산상태', '조달주의', '월 기준 예상수량',
    '가용예정재고', '안전재고 기준수량', '적용 필요예정수량', '당월 정상출고수량',
    '최근3개월평균', '이전3개월평균', '추세증감률', '수요조정률', '제품등록 발주처',
    '대표매입처', '발주단위 근거', '단가출처', '단가판정', '발주담당자', '발주사유/계산근거')
GENERAL_FIELDS += ('발주대상', '대상선정근거', '제외사유', '단가근거일자', '단가근거거래처코드', '단가근거적용처코드', '단가근거전표')
GENERAL_FIELDS += ('단가세금기준', '단가금액계약', '과세구분', '단가원천필드', '고가판정단가')
REVIEW_HELP = {
    '검토용 필요 발주수량': '검토용 목표재고에서 가용예정재고를 차감한 단위 조정 전 수량. 양수여도 자동추천·병원 배분·등록에는 포함하지 않습니다.',
    '검토용 월 예상수요': '승인 등급이 없어 추세를 적용하지 않은 기초 월수요입니다. 승인된 발주계획이 아닙니다.',
    '검토용 일평균 예상수요': '검토용 월수요를 해당 월 전체 영업일수로 나눈 값입니다.',
    '검토용 안전재고수량': '검토용 일수요를 안전재고 영업일 구간에 적용한 값입니다.',
    '검토용 목표재고수량': '결제일과 영업일 달력에 따른 적용 구간의 검토용 수요 합계입니다.',
}
GENERAL_FIELDS += tuple(REVIEW_HELP)
HOSPITAL_FIELDS = ('제품코드', '제품명', '규격', '발주처', '배분 재고적용처',
    '출고빈도등급', '추세판정', '재고수량', '입고예정수량', '계산 발주수량', '발주단위',
    '추천 발주수량', '실제 발주수량', '발주단가', '발주금액(부가세포함)',
    '지난달매출수량', '이번달발주수량', '현재발주수량', '계산상태')
HOSPITAL_DETAIL = ('잔여배정수량', '선택외 잔여배정', '배분정책', '미배분수량')
LABELS.update({'추세판정': '추세', '최근3개월평균': '최근3개월 월평균 출고수량',
               '이전3개월평균': '이전3개월 월평균 출고수량', '발주금액(부가세포함)': '발주금액'})


def boolean_column(series):
    from pandas.api.types import is_bool
    values = series.dropna()
    return not values.empty and values.map(is_bool).all()


def boolean_text(value):
    import pandas as pd
    return '' if pd.isna(value) else '예' if value else '아니오'
HELP = {
    '수량조정단위': '이번 계산에서 추천수량을 조정한 단위입니다. 기본값 10은 공급업체의 확정 발주단위가 아닙니다.',
    '수량조정정책': '확정 이력단위, 기본 단위, 고가 또는 소량 보류 중 실제 적용된 정책입니다.',
    '회사': '조회 회사 식별자. 다른 회사의 원본·단가·재고·발주행과 혼합하지 않습니다.',
    '발주일자': '공식 영업일 보정이 반영된 실제 계산 기준일. 입력 발주일자와 구분합니다.',
    '제품코드': 'ERP 제품 문자 식별자. 선행0을 유지하며 배분행의 제품은 부모 제품과 같습니다.',
    '제품명': '조회 회사 제품정보의 제품명입니다.',
    '규격': '제품정보의 규격. 발주수량의 배수인 발주단위와는 다릅니다.',
    '제품등록 발주처': 'R040 Orven_Cd에 등록된 발주처. 제품 선정 및 발주담당자 기준입니다.',
    '제품등록 발주처코드': '제품정보의 발주처 문자 코드. 선행 0을 유지합니다.',
    '대표매입처': '회사 설정 기간(기본 최근90일, 종료일 포함)의 정상 입고실적에서 수량→공급가액→최근일→코드 순으로 선정. 실적이 없으면 기존 제품등록 발주처 대체 정책 적용.',
    '대표매입처코드': '대표매입처 선정 결과의 문자 코드. 조회 매입처와 다를 수 있습니다.',
    '발주처': '이번 단위 검증·계산 및 ERP 등록에 사용하는 실제 발주처. 기본은 대표매입처입니다.',
    '발주처코드': '실제 ERP 발주행에 저장할 발주처 코드. 제품등록 발주처와 구분합니다.',
    '발주처 차이': '제품등록 발주처와 대표매입처의 코드가 서로 다른지 표시합니다. 실제 발주처 적용기준은 별도로 확인합니다.',
    '발주담당자': '제품등록 발주처 R030 Sales_Man → R060 사용자명. 대표매입처 담당자 및 전표 등록자가 아닙니다.',
    '월 기준 예상수량': '기존 수요예측과 추세조정을 적용한 기준월 전체 예상수량. 결제일 정책에 따라 다음달 예측을 사용할 수 있습니다.',
    '안전재고 기준수량': '기준일 이후 안전재고 영업일 구간의 예상수요 합계. 발주 여부는 가용예정재고, 긴급재고 위험은 실재고와 비교합니다.',
    '적용 필요예정수량': '기존 적정재고·결제일 정책으로 정한 영업일 구간의 예상수요 합계입니다. 단순 달력일 곱이 아닙니다.',
    '재고수량': '현재 회사와 저장 재고위치 범위의 실재고. 적용처와 회사 경계를 유지합니다.',
    '입고예정수량': '최근4영업일 정상 발주잔량. 부분입고는 기입고 차감. 병원 부모는 해당 제품의 전체 적용처를 포함하며 전표 등록자로 제한하지 않습니다.',
    '가용예정재고': '현재고 + 입고예정. 예: 4 + 610 = 614개.',
    '계산 발주수량': '적정재고 수량 - 가용예정재고. 예: 620.83 - 614 ≈ 6.83개. 수요·재고 미검증은 공란.',
    '추천 발주수량': '계산수량에 단위·추세·최소수량 정책을 적용합니다. 가용예정재고가 안전재고를 충족하면 조정단위 미만의 잔량을 한 단위로 올리지 않습니다.',
    '실제 발주수량': '사용자가 최종 확인/수정한 발주수량. ERP Excel은 양수 실제 발주행만 사용합니다.',
    '발주단위': '기존 적용처의 제품·실제 발주처 최근 1개월, 3개월 반복 발주 이력을 우선합니다. 부족하면 다른 적용처까지 같은 기준으로 확인합니다. 미확정일 때 기본 조정단위 10은 공급업체의 확정 발주단위가 아닙니다. 실제 적용 근거는 발주단위 근거에서 확인하세요.',
    '발주단위 근거': '확정 이력·반복횟수·자료 완전성에 따른 검증 설명. 미확정값을 확정 단위로 대체하지 않습니다.',
    '배분 재고적용처': '실제 병원 배분 행의 재고적용처. 부모행은 참고용이며 ERP 발주행에 중복 포함하지 않습니다.',
    '배분 재고적용처코드': '실제 배분 행의 재고적용처 문자 코드. 병원 ERP Excel의 예상매출처코드로 사용합니다.',
    '단가적용처코드': '계약단가를 확인할 적용처 코드. 실제 발주처 코드와 자동으로 바꾸지 않습니다.',
    '선택외 잔여배정': '전체 배분 정책에서 기본 잔여처에 배정했는지 표시합니다. 선택 범위만 배분하는 정책과 구분합니다.',
    '병원별 배분수량': '실제배분 표의 실제 발주수량. 병원 필요량 우선 배정 후 잔여처에 배정하며 합계는 부모 발주예산과 일치해야 합니다. 선택 범위에서는 배분+미배분=부모수량입니다.',
    '지난달매출수량': '해당 제품·배분 재고적용처의 전월 정상출고수량(할증 별도).',
    '이번달발주수량': '해당 제품·재고적용처의 당월 정상 기발주수량. 부모 입고예정과 역할이 달라 다시 이중 차감하지 않습니다.',
    '현재발주수량': '지난달 매출수량 - 이번달 기발주수량. 양수 필요량을 우선순위에 따라 부모 발주예산 안에서 배정합니다.',
    '잔여배정수량': '병원 필요량 배정 후 기본 잔여 재고적용처에 배정한 부분. 선택 범위 정책에서는 미배분으로 남을 수 있습니다.',
    '발주단가': '현재 단가적용처 계약단가 우선, 미확정 시 기존 최근3개월/1년 발주단가. 실제 발주처 단위와 계약 적용처의 역할은 별개입니다.',
    '배분 단가': '병원 재고적용처의 연결 단가적용처 계약단가 우선. 없으면 부모 발주단가. 배분 단가출처에서 확인합니다.',
    '단가출처': '계약단가·최근 발주단가·부모 계산단가·과거 기발주 참고 등 실제로 사용한 근거입니다.',
    '단가판정': '확정·미확정·해당없음을 구분합니다. 미확정을0원 단가로 해석하지 않습니다.',
    '배분정책': '전체 또는 선택 재고적용처 배분 계약 식별자. 부모행과 배분행 중복 합산을 방지합니다.',
    '발주공급가액': '부가세 별도 단가는 수량×단가, 포함 단가는 합계÷1.1(과세)입니다. 포함 단가의 원 단위 정산과 화면 정수 표시는 구분합니다. 면세·영세는 공급가액=합계입니다.',
    '발주세액': '과세 별도 단가는 공급가액×10%, 포함 단가는 합계-공급가액입니다. 면세·영세는0입니다. 세금 근거 미확정 금액은 공란입니다.',
    '발주금액(부가세포함)': '실제 발주수량 × 검증된 발주단가를 기존 금액·부가세 계산 정책으로 처리합니다. 미검증 단가는 공란입니다.',
}
HELP.update({
    '발주대상': '선택 재고위치의 최근1년 정상 수불, 현재고(음수 포함), 정상 미입고·취급 예정 또는 제품 직접 지정 근거로 선정합니다. 원천 미확정은 제외하지 않고 확인 대상으로 유지합니다.',
    '대상선정근거': '현재 회사·선택 창고의 확인된 수불/재고/미입고/예정 또는 직접 지정 근거입니다. 회사 전체 제품 신규등록만으로 다른 창고의 취급을 추정하지 않습니다.',
    '제외사유': '해당 창고의 근거가 없는 기본 제외 제품. 전체자료에서 확인 가능하며 주문하려면 제품을 직접 지정하여 다시 조회하세요.',
    '단가근거일자': '계약 시작일 또는 실제로 선택한 발주/정상입고 거래일. 발주일 이후 자료는 사용하지 않습니다.',
    '단가근거거래처코드': '단가 근거 전표의 실제 거래처. R070 계약에는 매입처가 없으므로 공란이며 적용처와 혼동하지 않습니다.',
    '단가근거적용처코드': '선정된 가격의 실제 단가적용처. 병원별 매핑 적용처가 일반 부모보다 우선합니다.',
    '단가근거전표': '선택한 R070/R170·180/R110 근거와 전표 식별자. 확정단가는 R110 확정 필드이며 일반 입고단가와 다릅니다.',
    '단가세금기준': '확정입고단가는 부가세 포함입니다. 발주이력은 해당 전표의 수량·단가·공급가액·세액으로 포함/별도를 확인합니다. 근거가 불일치하면 금액은 미확정이며 원본 단가는 보존합니다.',
    '단가금액계약': '선정한 단가의 부가세 포함/별도/미확정 구분. 포함 단가에 부가세를 다시 더하지 않습니다.',
    '과세구분': '제품 마스터 세금분류 코드마스터의 과세/면세/영세 구분. 미확정 분류를 임의 과세 처리하지 않습니다.',
    '단가원천필드': '선정된 원본 가격 필드. 정상입고 확정단가와 일반 입고단가를 구분합니다.',
    '고가판정단가': '기존 고가 기준과 비교할 공급가 기준 단가. 과세 포함 단가는 원값÷1.1이며 발주단가 원값은 변경하지 않습니다.',
    '출고빈도등급': '승인 Snapshot의 제품별 출고빈도등급. F 신규품목·X 최근출고없음은 기존 정책으로 추세 반영을 제외합니다.',
    '추세판정': '최근 완료6개월의 앞/뒤 3개월 평균에 기존 10% 무반영·변화율 절반·최대 ±30% 제한을 적용한 판정입니다.',
    '최근3개월평균': '최근 완료3개월 정상출고 수요의 월평균(3개월 확보 시 합계÷3). 저장 IO의5계열만 사용하고6계열 출고반품은 제외합니다. 원천 월열 결측은 기존 예측 서비스의0 처리이며, 기간 자체 부족을 임의 보충하지 않습니다. 완료6개월 미확보는 추세 반영 제외입니다.',
    '이전3개월평균': '최근3개월 직전 완료3개월 정상출고 수요의 월평균(합계÷3). 저장 IO 정상출고만 사용하며 출고반품은 제외합니다. 이전 평균≤0 또는 완료6개월 부족이면 추세 조정을 적용하지 않습니다.',
    '추세증감률': '(최근3개월 평균 ÷ 이전3개월 평균 - 1) × 100. 예:120/100이면20%. 이 컬럼은 이미 100배 된 값입니다.',
    '수요조정률': '평균 차이가 이전 평균의 10% 이하면0%. 그 밖에는 증감률의 절반, 최대 ±30%. F/X·완료6개월 부족·이전평균≤0은0%이며 상태를 함께 확인합니다.',
    '당월 정상출고수량': '현재 회사·제품·적용처·저장 Scope의 당월 정상출고 수량. 수요예측 및 반품 처리와 역할을 구분합니다.',
    '계산상태': '발주해당 / 수요·재고 사용자확인 / 발주 필요 없음. 사용자확인은 근거 미확정이며0원·0수요 확정이 아닙니다.',
    '조달주의': '수요·재고·발주단위·단가의 미확정 사유 및 확인할 경고. 정상 발주 가능 여부와 함께 판단합니다.',
    '발주사유/계산근거': '기존 수요→영업일 구간→현재고/미입고 차감→단위/최소수량 정책의 실제 계산 설명입니다.',
    '미배분수량': '선택 범위 배분에서 부모 발주예산 중 배분되지 않은 수량. 배분 합계+미배분=부모 발주예산입니다.',
})
HELP.update(REVIEW_HELP)
HELP['발주단가'] = '지정 적용처 계약 → 지정 적용처 최근3개월/1년 발주 → 동일 실제발주처 최근3개월/1년 발주 → 정상입고 확정단가 순서. 미확정은0원이 아닙니다.'


def display_columns(columns, *, hospital=False):
    order = HOSPITAL_FIELDS + GENERAL_FIELDS + HOSPITAL_DETAIL if hospital else GENERAL_FIELDS
    return [key for key in dict.fromkeys(order) if key in columns]


def field_help(key, meta=None, reference=None):
    from datetime import date
    text = HELP.get(key, LABELS.get(key, key) + ': 계산 원본의 진단 값입니다. 업무 확정값과 구분합니다.')
    if key == '발주단가' and (meta or {}).get('hospital_order_calculation'):
        text = '부모는 참고용입니다. 실제 배분행은 병원별 연결 적용처의 계약·최근3개월/1년 발주 우선, 다음은 동일 실제발주처의 발주·정상입고 확정단가입니다. 부모/다른 병원 단가로 임의 대체하지 않습니다.'
    if key == '실제 발주수량' and (meta or {}).get('hospital_order_calculation'):
        text = '부모 참고행은 수정할 수 없습니다. 전체 배분의 일반 잔여처는 자동 조정되며, 배분행이 없는 수동입력 대상은 기본 적용처에 직접 입력합니다. 선택 범위에서는 필요수량을 초과할 수 없으며 배분+미배분=부모 발주예산입니다. ERP는 양수 실제 배분행만 사용합니다.'
    reference = reference or (meta or {}).get('order_header_metrics', {}).get('effective_business_date')
    if key in ('최근3개월평균', '이전3개월평균', '추세증감률', '수요조정률') and reference:
        d = date.fromisoformat(str(reference)[:10])
        months = []
        for offset in range(6, 0, -1):
            y, m = divmod(d.year * 12 + d.month - 1 - offset, 12)
            months.append(f'{y:04d}-{m + 1:02d}')
        text += f' 현재 기간: 최근 {months[3]}~{months[5]}, 이전 {months[0]}~{months[2]}.'
    return text


def numeric_text(key, value):
    from decimal import Decimal
    from app.ui.sims_table_display import _format_numeric_display_value
    if key in PERCENT_COLUMNS:
        from app.services.order_calculation_service import decimal_or_none
        number = decimal_or_none(value)
        if number is not None and key in RATIO_COLUMNS:
            number *= Decimal(100)
        return _format_numeric_display_value(number, 'percent2')
    return _format_numeric_display_value(value, 'int') if key in INTEGER_COLUMNS else quantity_text(value)


def write_order_excel_if_any(writer, frame, *, sanitize, format_sheet):
    if not frame.attrs.get('order_calculation_presentation'):
        return False
    business = frame.loc[:, display_columns(frame.columns)].copy()
    for name, source in (('SIMS', business), ('상세원본', frame)):
        source = source.copy()
        source.attrs['order_calculation_internal_sheet'] = name == '상세원본'
        exported = sanitize(source)
        exported.to_excel(writer, index=False, sheet_name=name)
        format_sheet(writer, exported, name)
    write_query_conditions(writer, frame)
    return True


def write_query_conditions(writer, frame=None, *, conditions=None):
    import pandas as pd
    conditions = conditions or (frame.attrs.get('order_query_conditions') if frame is not None else None)
    if conditions:
        pd.DataFrame(list(conditions.items()), columns=['조회조건', '적용값']).to_excel(writer, index=False, sheet_name='조회조건')


def quantity_text(value):
    from app.ui.sims_table_display import _format_numeric_display_value
    text = _format_numeric_display_value(value, 'fixed2')
    return text.rstrip('0').rstrip('.') if text else ''


def explanation(text):
    if not isinstance(text, str):
        return text
    return re.sub(r'(?<![A-Za-z0-9])[-+]?\d[\d,]*\.\d{3,}(?!\d)',
                  lambda m: quantity_text(m.group().replace(',', '')), text)


def excel_projection(frame):
    if not frame.attrs.get('order_calculation_presentation'):
        return frame
    if frame.attrs.get('order_calculation_internal_sheet'):
        return frame.copy()
    labels = {key: value for key, value in LABELS.items() if value not in frame or value == key}
    out = frame.rename(columns=labels).copy()
    for column in out:
        if boolean_column(out[column]):
            out[column] = out[column].map(boolean_text)
    for column in ('발주사유/계산근거', '조달주의', '발주단위 근거'):
        if column in out:
            out[column] = out[column].map(explanation)
    return out


def render_help(meta=None, columns=None, *, hospital=False):
    import streamlit as st
    with st.popover('ⓘ 필드 도움말'):
        period = (meta or {}).get('representative_vendor_period')
        if period:
            st.caption('현재 대표매입처 선정 기간: ' + ' ~ '.join(period) + ' (종료일 포함)')
        for key in display_columns(columns or GENERAL_FIELDS, hospital=hospital):
            st.markdown('**' + LABELS.get(key, key) + '**  \n' + field_help(key, meta))


def render_order_toolbar(item, meta, frame, rows, page_key, *, vendor_controls=True):
    import streamlit as st
    from app.ui.order_calculation_editor import _select_order_page
    from app.ui.chat_middleware import _build_sims_result_header_view
    columns = list(frame)
    parents = frame.attrs.get('hospital_reference_records') or []
    if parents:
        columns = list(dict.fromkeys(columns + list(parents[0])))
    with st.container(horizontal=True, gap='small', vertical_alignment='bottom'):
        with st.popover('상세 조회정보'):
            view = _build_sims_result_header_view(item, meta, frame, title=item.get('action', ''))
            st.markdown('\n'.join(view.get('details') or []))
        render_help(meta, columns, hospital=bool(meta.get('hospital_order_calculation')))
        with st.popover('설명'):
            st.markdown(str(meta.get('summary_md') or item.get('message') or ''))
        if vendor_controls:
            render_vendor_controls(item, meta, frame)
        return _select_order_page(rows, page_key)


def render_vendor_controls(item, meta, frame):
    import streamlit as st
    from app.services.order_vendor_recalculation import quantity_reset_required, recalculate, session_token
    applied = meta.get('actual_vendor_basis', '대표매입처')
    key = str(meta.get('table_key') or item.get('table_key') or '')
    with st.popover('실제 발주처 적용기준 · ' + applied):
        st.caption('현재 적용 완료: 실제 발주처 = ' + applied)
        if st.session_state.get('__sims_current_table_source_key') != key or not session_token(meta):
            st.caption('이전 결과이거나 변경 원본이 없습니다. 현재 결과에서 변경하거나 다시 조회하세요.')
            return
        options = ['대표매입처', '제품등록 발주처']
        edited = quantity_reset_required(frame, meta)
        def cancel():
            st.session_state.pop('order_vendor_basis::' + key, None)
            st.session_state.pop('order_vendor_confirm::' + key, None)
        with st.form('order_vendor_form::' + key, enter_to_submit=False):
            basis = st.radio('선택할 기준 (적용 전)', options, index=options.index(applied), key='order_vendor_basis::' + key)
            accepted = edited and st.checkbox('편집 수량을 새 추천수량으로 초기화하는 데 동의합니다.',
                                              key='order_vendor_confirm::' + key)
            apply = st.form_submit_button('발주처 변경 적용', key='order_vendor_apply::' + key)
            st.form_submit_button('선택 취소', key='order_vendor_cancel::' + key, on_click=cancel)
        if apply:
            if basis == applied:
                st.info('이미 적용된 발주처 기준입니다. 편집 수량을 유지했습니다.')
                return
            if edited and not accepted:
                st.warning('편집 수량 초기화에 동의해야 적용됩니다. 이전 결과는 유지했습니다.')
                return
            try:
                from app.ui.chat_middleware import _canonical_sims_action, _download_source_provenance_matches, push_sims_result_to_chat
                from app.ui.ssai_login import get_current_user, get_selected_company
                user, company = get_current_user(), get_selected_company()
                context = dict(user_id=str(getattr(user, 'user_id', '') or ''),
                               company_id=str((company or {}).get('company_id') or ''),
                               room_id=str(st.session_state.get('current_room') or ''), action=_canonical_sims_action(item, meta), table_key=key)
                provenance = st.session_state.get('__sims_export_table_provenance_by_key', {}).get(key)
                if (not isinstance(provenance, dict) or not all(context.values()) or
                        len(frame) != meta.get('row_count_total') or
                        any(str(provenance.get(k) or '') != str(v) for k, v in context.items()) or
                        not _download_source_provenance_matches(provenance, context, candidate_rows=len(frame),
                            candidate_columns=tuple(str(c) for c in frame))[0]):
                    raise ValueError('현재 회사·사용자·대화방의 전체 원본을 확인하세요.')
                payload = recalculate(frame, meta, basis, confirmed_edits=accepted)
                posted = push_sims_result_to_chat(payload, payload['action']) or {}
                current = st.session_state.get('__sims_current_table_source_key')
                if not current or current == key or posted.get('table_key') != current:
                    raise ValueError('새 현재표 게시를 확인하지 못했습니다. 변경 전 표를 다운로드하지 마세요.')
                st.rerun()
            except (ValueError, PermissionError) as exc:
                st.warning(str(exc))
            except Exception as exc:
                import logging
                logging.getLogger('ssai').error('[order.vendor_change] failed error_type=%s', type(exc).__name__)
                st.error('발주처 변경에 실패했습니다. 이전 원본은 유지했습니다. 권한과 원천을 확인하세요.')
