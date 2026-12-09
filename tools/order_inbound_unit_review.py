"""검토용 정상 매입 추정단위. 데이터베이스 연결 및 운영 추천수량 변경 없음."""
import argparse
import csv
import sys
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services.order_calculation_service import _infer_unit_from_windows


def review(rows, *, start, end, recent_start, stocks):
    """입력은 한 회사의 완전한 기간 자료. 유상수량만 사용하며 할증은 더하지 않는다."""
    groups = defaultdict(list)
    for row in rows:
        if (row['입출고구분'] == '매입' and row['재고위치코드'] in stocks
                and start <= row['입고일자'] <= end and Decimal(str(row['유상수량'])) > 0):
            groups[row['제품코드'], row['거래처코드']].append(
                {'발주일자': row['입고일자'], '발주수량': row['유상수량']})
    for (product, vendor), history in sorted(groups.items()):
        unit, reason, _ = _infer_unit_from_windows(
            history, recent_start=recent_start, period=[start, end])
        yield product, vendor, unit, len(history), reason


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path, help='단일 회사의 중복 없는 정상 유상매입 상세 자료')
    parser.add_argument('--date', required=True, help='발주 기준일: 연월일 여덟 자리')
    parser.add_argument('--stock', required=True, action='append', help='선택 창고 코드. 복수 지정 가능')
    parser.add_argument('--complete', required=True, action='store_true', help='기간·창고 원천 완전성 확인')
    args = parser.parse_args()
    end = datetime.strptime(args.date, '%Y%m%d')
    with args.input.open(encoding='utf-8-sig', newline='') as source:
        rows = csv.DictReader(source)
        writer = csv.writer(sys.stdout)
        writer.writerow(('제품코드', '거래처코드', '매입 추정단위', '기간 매입 상세건수', '근거'))
        writer.writerows(review(rows, start=(end-pd.DateOffset(months=3)).strftime('%Y%m%d'),
                                end=args.date, recent_start=(end-pd.DateOffset(months=1)).strftime('%Y%m%d'),
                                stocks=set(args.stock)))


if __name__ == '__main__':
    main()
