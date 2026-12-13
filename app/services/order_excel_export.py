"""ERP upload projection from confirmed full order facts; never queries or calculates orders."""
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
import re
from zipfile import ZipFile, ZIP_DEFLATED

import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter

from app.services.order_calculation_contract import amounts
from app.services.order_calculation_service import ROW_KEY, decimal_or_none

COLUMNS = ('발주처코드', '제품코드', '예상매출처코드', '병원코드', '수량', '표준코드',
           '상세비고', '발주처명', '예상매출처명', '제품명', '제품규격')
GENERAL_CUSTOMER_CODE = '50001'
GENERAL_CUSTOMER_NAME = '재고적용거래처'
EXPORT_FORMAT = 'all_and_vendor_zip_v1'


def general_target(names, company_id):
    """Reuse the existing code/name map; the export code is independent of query settings."""
    return dict(company_id=company_id, code=GENERAL_CUSTOMER_CODE,
                name=names.get(GENERAL_CUSTOMER_CODE) or GENERAL_CUSTOMER_NAME)


def _text(value, *, required=False):
    if value is None or pd.isna(value):
        value = ''
    if not isinstance(value, str):
        raise ValueError('ERP 코드·명칭은 문자열 원본이어야 합니다. 임의 변환하지 않았습니다.')
    value = value.strip()
    if required and not value:
        raise ValueError('ERP 발주 대상의 필수 코드가 없습니다.')
    return value or None


def project_orders(frame, *, company_id, hospital=False, target=None):
    from app.services import hospital_order_calculation_service as allocation
    if not isinstance(frame, pd.DataFrame) or not {'실제 발주수량', *ROW_KEY}.issubset(frame):
        raise ValueError('ERP 발주 전체 원본을 확인할 수 없습니다.')
    reference = frame.attrs.get(allocation.REFERENCE_ATTR) if hospital else None
    # Column selection on the decorated allocation frame deep-copies its parent ledger.
    frame = pd.DataFrame(frame, copy=False)
    if frame.columns.duplicated().any() or not frame['회사'].eq(company_id).all():
        raise ValueError('ERP 발주 원본의 회사·컬럼을 확인하세요.')
    identity = allocation.ALLOCATION_KEY if hospital else ROW_KEY
    if hospital and (not set(identity).issubset(frame) or '배분정책' not in frame or
            not frame['배분정책'].isin((allocation.POLICY, allocation.SCOPED_POLICY)).all()):
        raise ValueError('병원 ERP 발주는 실제 배분행만 사용할 수 있습니다. 부모 참고행은 제외하세요.')
    if frame.duplicated(list(identity)).any():
        raise ValueError('ERP 발주 원본 식별자가 중복됩니다. 중복 발주하지 않았습니다.')
    parents = {}
    if reference:
        for parent in reference:
            if not set(ROW_KEY).issubset(parent) or parent['회사'] != company_id:
                raise ValueError('병원 참고 원본의 회사·제품 식별자가 일치하지 않습니다.')
            key = tuple(parent[k] for k in ROW_KEY)
            if key in parents:
                raise ValueError('병원 참고 원본의 회사·제품 식별자가 일치하지 않습니다.')
            parents[key] = parent
    output = []
    fields = dict.fromkeys((*identity, '실제 발주수량', '계산상태', '추천 발주수량', '발주대상',
                            '배분 재고적용처코드', '배분 재고적용처', '표준코드', '발주처코드',
                            '제품코드', '발주처', '제품명', '규격'))
    for row in frame.filter(items=list(fields)).to_dict('records'):
        raw = row['실제 발주수량']
        if raw is None or pd.isna(raw):
            continue
        quantity = decimal_or_none(raw)
        if quantity is None:
            raise ValueError('최종 발주수량을 확인하세요.')
        if quantity <= 0:
            continue
        if row.get('계산상태') == '수요/재고 사용자확인' and decimal_or_none(row.get('추천 발주수량')) is None:
            raise ValueError('수요·재고 미확정 제품은 등록할 수 없습니다.')
        if row.get('발주대상') is False or row.get('계산상태') == '발주대상 제외':
            raise ValueError('발주대상 제외 제품의 양수 수량을 ERP에 내보내지 않았습니다.')
        amounts(quantity, None)
        if quantity >= 10**15:
            raise ValueError('수량이 Excel의 정확한 숫자 범위를 초과합니다.')
        if hospital:
            expected = _text(row.get('배분 재고적용처코드'), required=True)
            expected_name = _text(row.get('배분 재고적용처'))
        else:
            expected, expected_name = GENERAL_CUSTOMER_CODE, GENERAL_CUSTOMER_NAME
            if isinstance(target, dict) and target.get('code') == expected and not target.get('pattern'):
                if target.get('company_id') != company_id:
                    raise ValueError('일반 발주 명칭 원본의 회사를 확인하세요.')
                expected_name = _text(target.get('name')) or expected_name
        parent = parents.get(tuple(row[k] for k in ROW_KEY), {})
        standard = row.get('표준코드', parent.get('표준코드'))
        output.append(dict(zip(COLUMNS, (
            _text(row['발주처코드'], required=True), _text(row['제품코드'], required=True), expected,
            None, int(quantity), _text(standard), 'ssai', _text(row.get('발주처')), expected_name,
            _text(row.get('제품명')), _text(row.get('규격'))))))
    return pd.DataFrame(output, columns=COLUMNS)


def safe_filename_part(value):
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', str(value or '')).strip(' .')[:70] or '명칭없음'


@dataclass(frozen=True)
class OrderExport:
    data: bytes
    filename: str
    mime: str
    row_count: int
    vendor_count: int
    members: tuple[str, ...]


def _excel_bytes(frame):
    book = Workbook()
    sheet = book.active
    sheet.title = 'Sheet1'
    sheet.append(COLUMNS)
    for index, width in enumerate((16,14,20,12,12,20,16,24,24,36,20), 1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    font = Font(name='굴림', size=11)
    for cell in sheet[1]:
        cell.font = font
    for values in frame.itertuples(index=False, name=None):
        sheet.append(values)
    for row in sheet.iter_rows(min_row=2, max_row=1 + len(frame), max_col=len(COLUMNS)):
        for cell in row:
            cell.font = font
            if cell.column == 5:
                cell.number_format = '0'
            elif cell.value is not None:
                cell.data_type = 's'
                cell.number_format = '@'
    content = BytesIO()
    book.save(content)
    book.close()
    return content.getvalue()


def build_download(projected, *, hospital=False, now=None):
    if projected.empty or tuple(projected.columns) != COLUMNS:
        raise ValueError('확정 발주수량이 0보다 큰 대상이 없습니다.')
    if now is None:
        from app.services.datetime_tool import operating_now
        now = operating_now()
    if not isinstance(now, datetime):
        raise ValueError('파일 생성 시각을 확인하세요.')
    stamp = now.strftime('%Y%m%d_%H%M%S_') + f'{now.microsecond//1000:03d}'
    prefix = '병원발주계산' if hospital else '발주계산'
    total_filename = f'{prefix}_전체_{stamp}.xlsx'
    files = [(total_filename, _excel_bytes(projected))]
    used = {total_filename.casefold()}
    for code, group in projected.groupby('발주처코드', sort=True, dropna=False):
        names = set(group['발주처명'].dropna())
        if len(names) > 1:
            raise ValueError('동일 발주처코드의 명칭이 일치하지 않습니다.')
        name = next(iter(names), '')
        stem = f'{prefix}_{safe_filename_part(name)}_{safe_filename_part(code)}_{stamp}'
        filename, serial = stem+'.xlsx', 1
        while filename.casefold() in used:
            serial += 1
            filename = f'{stem}_{serial}.xlsx'
        used.add(filename.casefold())
        files.append((filename, _excel_bytes(group)))
    content = BytesIO()
    with ZipFile(content, 'w', compression=ZIP_DEFLATED) as archive:
        for filename, data in files:
            archive.writestr(filename, data)
    return OrderExport(content.getvalue(), f'{prefix}_전체및발주처별_{stamp}.zip', 'application/zip',
                       len(projected), len(files) - 1, tuple(n for n, _ in files))
