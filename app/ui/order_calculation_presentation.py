"""Ordering-only labels, numeric presentation and field documentation."""
import re

LABELS = {'적용 필요예정수량': '적정재고 수량', '월 기준 예상수량': '월 매출예상수량',
          '발주처': '실제 발주처', '발주처코드': '실제 발주처코드'}
HELP = {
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
    '안전재고 기준수량': '기준일 이후 안전재고 영업일 구간의 예상수요 합계. 발주 필요 판단 기준입니다.',
    '적용 필요예정수량': '기존 적정재고·결제일 정책으로 정한 영업일 구간의 예상수요 합계입니다. 단순 달력일 곱이 아닙니다.',
    '재고수량': '현재 회사와 저장 재고위치 범위의 실재고. 적용처와 회사 경계를 유지합니다.',
    '입고예정수량': '최근4영업일 정상 발주잔량. 부분입고는 기입고 차감. 병원 부모는 해당 제품의 전체 적용처를 포함하며 전표 등록자로 제한하지 않습니다.',
    '가용예정재고': '현재고 + 입고예정. 예: 4 + 610 = 614개.',
    '계산 발주수량': '적정재고 수량 - 가용예정재고. 예: 620.83 - 614 ≈ 6.83개. 수요·재고 미검증은 공란.',
    '추천 발주수량': '계산수량에 기존 단위·증감추세·최소수량 정책을 적용. 예: 원필요6.83개, 기본조정단위10이면10개. 무조건 올림은 아닙니다.',
    '실제 발주수량': '사용자가 최종 확인/수정한 발주수량. ERP Excel은 양수 실제 발주행만 사용합니다.',
    '발주단위': '현재 실제 발주처의 최근1개월 이력 우선, 부족하면 최근3개월 반복이력으로 검증. 공란은 미확정이며 기본 조정단위와 구분합니다.',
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
    '발주공급가액': '실제 발주수량 × 발주단가. 예:50개 × 100원 = 5,000원. 원본 소수 금액을 보존합니다.',
    '발주세액': '기존 정책의 공급가액 × 10%. 예:5,000원 × 10% = 500원. 별도 정산 반올림을 추가하지 않습니다.',
    '발주금액(부가세포함)': '실제 발주수량 × 검증된 발주단가를 기존 금액·부가세 계산 정책으로 처리합니다. 미검증 단가는 공란입니다.',
}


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
    out = frame.rename(columns=LABELS).copy()
    for column in ('발주사유/계산근거', '조달주의', '발주단위 근거'):
        if column in out:
            out[column] = out[column].map(explanation)
    return out


def render_help(meta=None):
    import streamlit as st
    with st.popover('ⓘ 필드 도움말'):
        period = (meta or {}).get('representative_vendor_period')
        if period:
            st.caption('현재 대표매입처 선정 기간: ' + ' ~ '.join(period) + ' (종료일 포함)')
        for key, description in HELP.items():
            st.markdown('**' + LABELS.get(key, key) + '**  \n' + description)


def render_vendor_controls(item, meta, frame):
    import streamlit as st
    from app.services.order_vendor_recalculation import TOKEN, recalculate
    render_help(meta)
    key = str(meta.get('table_key') or item.get('table_key') or '')
    if not meta.get(TOKEN) or st.session_state.get('__sims_current_table_source_key') != key:
        return
    with st.popover('실제 발주처 적용기준'):
        options = ['대표매입처', '제품등록 발주처']
        basis = st.radio('실제 발주처', options, index=options.index(meta.get('actual_vendor_basis', options[0])), key='order_vendor_basis::' + key)
        accepted = st.checkbox('편집 수량 초기화 및 발주단위·추천수량 재계산 확인', key='order_vendor_confirm::' + key)
        if st.button('발주처 변경 적용', key='order_vendor_apply::' + key):
            try:
                from app.ui.chat_middleware import _download_source_provenance_matches, push_sims_result_to_chat
                from app.ui.ssai_login import get_current_user, get_selected_company
                user, company = get_current_user(), get_selected_company()
                context = dict(user_id=str(getattr(user, 'user_id', '') or ''),
                               company_id=str((company or {}).get('company_id') or ''),
                               room_id=str(st.session_state.get('current_room') or ''), action=item.get('action'), table_key=key)
                provenance = st.session_state.get('__sims_export_table_provenance_by_key', {}).get(key)
                if (not isinstance(provenance, dict) or not all(context.values()) or
                        len(frame) != meta.get('row_count_total') or
                        any(str(provenance.get(k) or '') != str(v) for k, v in context.items()) or
                        not _download_source_provenance_matches(provenance, context, candidate_rows=len(frame),
                            candidate_columns=tuple(str(c) for c in frame))[0]):
                    raise ValueError('현재 회사·사용자·대화방의 전체 원본을 확인하세요.')
                payload = recalculate(frame, meta, basis, confirmed_edits=accepted)
                if push_sims_result_to_chat(payload, payload['action']) is None:
                    raise PermissionError('결과 게시 권한을 확인하세요.')
                st.success('발주처 변경 결과를 새 결과표로 게시했습니다.')
            except (ValueError, PermissionError) as exc:
                st.warning(str(exc))
            except Exception as exc:
                import logging
                logging.getLogger('ssai').error('[order.vendor_change] failed error_type=%s', type(exc).__name__)
                st.error('발주처 변경에 실패했습니다. 이전 원본은 유지했습니다. 권한과 원천을 확인하세요.')
