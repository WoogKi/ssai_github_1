"""Offline source-boundary and warehouse eligibility regression checks."""
from datetime import date
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from xml.etree import ElementTree

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import order_procurement_policy as policy


class HandlingScopeTests(unittest.TestCase):
    def test_scope_projects_only_evidence_without_changing_unknown_or_zero(self):
        codes = ['001', '002', '003', '004', '005']
        master = pd.DataFrame({'제품코드': codes, '출고자료상태': [
            '', '승인자료에 제품 없음', '', '', ''], '비고': 'unused'})
        demand = pd.DataFrame({'제품코드': codes[:-1], '실재고수량': [0, -1, 0, 0]})
        pending = pd.DataFrame({'제품코드': ['003'], '입고예정수량': [1]})
        evidence = {'complete': True, 'by_product': {'004': ('출고',)}}
        result = policy.source_product_scope({}, master, demand, pending, evidence)
        self.assertEqual(result, {'history': {'003', '004', '005'},
                                  'review': {'002'}, 'reference': {'001'}})
        with self.assertRaisesRegex(ValueError, 'grain'):
            policy.source_product_scope({}, master, pd.concat([demand, demand]), None, evidence)
        with self.assertRaises(KeyError):
            policy.source_product_scope({}, master[['비고']], demand, None, evidence)

    def read(self, products, ambiguous=0):
        statements = []
        def query(params, sql, values, columns):
            self.assertEqual(sql.count('?'), len(values))
            statements.append((sql, values))
            rows = [('001', '예정', 2, '20261209', ambiguous)] if 'PolicyPending' in sql else []
            return pd.DataFrame(rows, columns=columns)
        params = {'stock_cd_list': ['A'], '_order_saved_stock_cd_list': ['A', 'B'],
                  'io_gu_list': ['001', '501']}
        with patch.object(policy, '_query', side_effect=query):
            result = policy.load_handling(params, products, date(2026, 12, 10))
        return statements[1], result['records']

    def test_point_and_bulk_preserve_same_evidence(self):
        limit = policy._HANDLING_DIRECT_PRODUCT_LIMIT
        codes = [f'{i:03}' for i in range(limit + 1)]
        (point, small_args), selected = self.read(codes[:limit])
        (bulk, wide_args), all_rows = self.read(codes)
        where = point.split('GROUP BY', 1)[0]
        self.assertIn('D.Rd18_Physic_Cd IN (' + ','.join('?' for _ in range(limit)) + ')', where)
        self.assertNotIn('D.Rd18_Physic_Cd IN (', bulk)
        self.assertEqual(small_args, [wide_args[0], *codes[:limit], *wide_args[1:]])
        pd.testing.assert_frame_equal(selected, all_rows)
        self.assertEqual(point.split('GROUP BY', 1)[1], bulk.split('GROUP BY', 1)[1])

    def test_ambiguous_location_is_not_no_history(self):
        with self.assertRaisesRegex(ValueError, '모호'):
            self.read(['001'], ambiguous=2)

    def test_large_scope_round_trip_and_parameter_budget(self):
        codes = [f'{i:05}' for i in range(65003)] + ['A&B', "P'X"]
        sql, docs = policy._xml_scope(codes + codes[:3], policy.product_xml)
        self.assertEqual(sql.count('?'), len(docs))
        self.assertLessEqual(len(docs), 1000)
        unpacked = [c.text for doc in docs for c in ElementTree.fromstring(doc)]
        self.assertEqual(unpacked, sorted(codes))

    def test_latest_receipt_scope_and_tie_break(self):
        pairs = {(f'{i:05}', 'V&1') for i in range(130)}
        with patch.object(policy, '_query', return_value=pd.DataFrame(columns=['product','vendor'])) as q:
            policy.load_inbound_prices({'io_gu_list':['001','501']}, sorted(p for p,v in pairs),
                                       date(2026,12,10), supplier_pairs=pairs)
        _, sql, binds, _ = q.call_args.args
        self.assertEqual(len(binds), sql.count('?'))
        self.assertEqual({(n.get('c'), n.get('v')) for doc in binds if doc.startswith('<')
                          for n in ElementTree.fromstring(doc)}, pairs)
        for word in ('SELECT TOP (1)', 'PairScope.vendor=I.Rd11_Ven_Cd',
                     'PairScope.product=I.Rd11_Physic_Cd', 'I.Rd11_Quantity>0',
                     'I.Rd11_Fin_Unit_Cost>0', 'I.Rd11_In_YyMmDd DESC,I.Rd11_In_Seq DESC'):
            self.assertIn(word, sql)


if __name__ == '__main__':
    unittest.main()
