"""DB-free SQL range and monthly-boundary contracts for L4-B3."""

import csv
import sys
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import vendor_balance as balance
from tools.check_vendor_balance_l4_b import BalanceContracts, RecordingResult, master, monthly, item
from tools.check_vendor_balance_l4_b2 import Batches


TODAY = date(2026, 11, 30)


class RangePlans(unittest.TestCase):
    def test_bounded_queries_keep_exact_vendor_membership_and_dates(self):
        p = balance.normalize('sales', {'period_mode': 'month', 'month_from': '202610',
                                        'month_to': '202610'}, today=TODAY)
        vendors = ('V001', 'V004', 'V009')
        queries = balance.source_select('sales', p, vendors, 1000, today=TODAY,
                                        vendor_bounds=(vendors[0], vendors[-1]))
        for name in ('monthly', 'items', 'payments', 'headers'):
            sql, binds = queries[name]
            self.assertIn('BETWEEN ? AND ? AND ', sql)
            self.assertIn(' IN (?,?,?)', sql)
            self.assertEqual(binds[:2], ('V001', 'V009'))
            self.assertEqual(binds[2:5], vendors)
            self.assertEqual(sql.count('?'), len(binds))
        self.assertEqual(queries['monthly'][1][8:13], ('V001', 'V009', *vendors))
        self.assertEqual(queries['items'][1][-3:], ('20261001', '20261031', '20261001'))
        self.assertEqual(queries['payments'][1][-3:], ('20261001', '20261031', '20261001'))
        self.assertEqual(queries['headers'][1][-2:], ('20261001', '20261031'))

    def test_purchase_sources_use_same_page_bounds_and_direction(self):
        p = balance.normalize('purchase', {'date_from': '20261015',
                                            'date_to': '20261105'}, today=TODAY)
        queries = balance.source_select('purchase', p, ('001', '5C'), 1000,
                                        today=TODAY, vendor_bounds=('001', '5C'))
        self.assertIn("M.Rd26_Receive_Di >= '50'", queries['monthly'][0])
        self.assertIn('I.Rd11_Ven_Cd BETWEEN ? AND ? AND ', queries['items'][0])
        self.assertIn('R.Rd31_Ven_Cd BETWEEN ? AND ? AND ', queries['payments'][0])
        self.assertIn('H.Rd13_Ven_Cd BETWEEN ? AND ? AND ', queries['headers'][0])
        self.assertEqual(queries['monthly'][0].count('?'), len(queries['monthly'][1]))

    def test_wrong_page_bounds_are_rejected_before_select(self):
        p = balance.normalize('sales', {'date_from': '20261001',
                                        'date_to': '20261031'}, today=TODAY)
        with self.assertRaisesRegex(ValueError, '페이지 범위'):
            balance.source_select('sales', p, ('V001', 'V002'), 100,
                                  today=TODAY, vendor_bounds=('V001', 'V003'))

    def test_month_rollup_and_partial_day_do_not_double_count(self):
        p = balance.normalize('sales', {'date_from': '20261015',
                                        'date_to': '20261105'}, today=TODAY)
        self.assertEqual(balance._completed_months(p, today=TODAY), ())
        src = {'monthly': [monthly(month='202609', supply=100)],
               'items': [item(day='20261010', amount=10),
                         item(day='20261020', amount=20),
                         item(day='20261101', amount=30)],
               'payments': [], 'headers': []}
        result, audit = balance.calculate('sales', p, [master()], src, today=TODAY)
        self.assertEqual(result.iloc[0]['이월장부잔고'], 110)
        self.assertEqual(result.iloc[0]['기간장부변동'], 50)
        self.assertEqual(result.iloc[0]['기말장부잔고'], 160)
        self.assertEqual(audit['source_rows']['items'], 3)


if __name__ == '__main__':
    suite = unittest.TestSuite((
        unittest.defaultTestLoader.loadTestsFromTestCase(BalanceContracts),
        unittest.defaultTestLoader.loadTestsFromTestCase(Batches),
        unittest.defaultTestLoader.loadTestsFromTestCase(RangePlans),
    ))
    result = unittest.TextTestRunner(verbosity=1, resultclass=RecordingResult).run(suite)
    out = Path(__file__).resolve().parents[1] / '.codex_task_output' / 'vendor_balance_performance_L4_B3_20261130_regression.csv'
    with out.open('w', newline='', encoding='utf-8-sig') as handle:
        writer = csv.writer(handle)
        writer.writerow(('test', 'status', 'detail'))
        writer.writerows(result.records)
    raise SystemExit(0 if result.wasSuccessful() else 1)
