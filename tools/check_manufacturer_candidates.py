"""DB-free checks for product-linked manufacturer pickers and supplier scopes."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import mssql_client as db
from app.services import product_supplier_scope_service as scope
from app.services.rddbc030_service import _scope_clause
from app.sims.views.rddbc_io_shared import _lookup_vendor_candidates


class ManufacturerCandidates(unittest.TestCase):
    def setUp(self):
        reader = patch.object(db, "read_df")
        self.read = reader.start()
        self.addCleanup(reader.stop)
        self.addCleanup(db.set_current_company_id, None)
        db.set_current_company_id(901)

    def check_membership(self, sql):
        self.assertIn("FROM dbo.Rddbc030 AS V", sql)
        self.assertIn("EXISTS (SELECT 1 FROM dbo.Rddbc040 AS P WHERE P.Rd04_Ven_Cd = V.Rd03_Ven_Cd)", sql)
        for field in ("Cd", "Nm"):
            self.assertIn(f"LTRIM(RTRIM(V.Rd03_Ven_{field})) <> ''", sql)
        self.assertNotIn("18999", sql)

    def test_same_keyword_different_companies(self):
        vendors = {"10101": "제약", "10102": "미등록제약", "00990": "제약", "20100": "별도제약", "": "제약", "10103": " "}
        products = {901: ["10101", "00990", "00990", "", "10103", "99999"], 902: ["20100"]}

        def fixture(sql, params):
            self.check_membership(sql)
            links = products.get(db.get_current_company_id())
            if links is None:
                raise PermissionError
            rows = [(c, n) for c, n in vendors.items() if c and n.strip() and c in links]
            return pd.DataFrame(sorted(rows), columns=["ven_cd", "ven_nm"])

        self.read.side_effect = fixture
        self.assertEqual(_lookup_vendor_candidates("  ", "maker"), [])
        self.read.assert_not_called()
        self.assertEqual(_lookup_vendor_candidates("제약", "maker"), [("00990", "제약"), ("10101", "제약")])
        self.assertEqual(self.read.call_args.args[1], (30, "%제약%", "제약"))
        db.set_current_company_id(902)
        self.assertEqual(scope.lookup_manufacturer_candidates("제약", limit=100), [("20100", "별도제약")])
        self.assertEqual(self.read.call_args.args[1], (100, "%제약%"))
        db.set_current_company_id(903)
        with self.assertRaises(PermissionError):
            _lookup_vendor_candidates("제약", "maker")
        self.assertEqual(self.read.call_count, 3)

    def test_code_name_partial_and_multi_select(self):
        match = pd.DataFrame([{"vendor_code": "00990", "vendor_name": "제약"}])
        for term in ("00990", "제약", "제"):
            self.read.reset_mock()
            self.read.side_effect = [match]
            self.assertEqual(scope.resolve_supplier_vendor_codes(term, mode="manufacturer"),
                             [{"code": "00990", "name": "제약"}])
            self.assertEqual(self.read.call_count, 1)
            for call in self.read.call_args_list:
                self.check_membership(call.args[0])
            self.assertEqual(self.read.call_args.args[1], (term if term.isdigit() else f"%{term}%",))
            self.assertEqual("LIKE ?" in self.read.call_args.args[0], not term.isdigit())
        binds = {}
        sql = scope.build_product_supplier_scope_sql(
            {"product_supplier_scope_mode": "manufacturer", "manufacturer_codes": ["00990", "20100", "00990", ""]},
            binds, product_code_sql="X.product_code", bind_prefix="test",
        )
        self.assertIn("Rd04_Ven_Cd IN", sql)
        self.assertCountEqual(binds.values(), ["00990", "20100"])

    def test_nlq_role_is_not_vendor_directory_scope(self):
        self.read.return_value = pd.DataFrame([
            ("20100", "제약", 1), ("10101", "제약", 0),
        ], columns=["Rd03_Ven_Cd", "Rd03_Ven_Nm", "is_manufacturer"])
        matches = scope.resolve_common_vendor_candidates("제약")
        self.assertEqual([row["entity_role"] for row in matches], ["manufacturer", "purchase_vendor"])
        self.check_membership(self.read.call_args.args[0])
        self.assertIn("18999", _scope_clause("maker"))
        self.read.side_effect = [pd.DataFrame([{"vendor_code": "20100", "vendor_name": "발주처"}])]
        scope.resolve_supplier_vendor_codes("20100", mode="order_vendor")
        self.assertIn("Rd04_Orven_Cd", self.read.call_args.args[0])
        self.assertNotIn("Rd04_Ven_Cd", self.read.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
