"""DB-free pinned approved/preview paths and aggregate evidence boundaries."""
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services import dashboard_inventory_frequency_snapshot_service as service
from app.services import monthly_io_revision as rev
from app.services import monthly_io_universe_supplement as supplement
from app.services.dashboard_inventory_frequency_snapshot import SnapshotContractError
from app.services.monthly_io_effective import CORRECTION, preview_effective, read_approved_effective
from app.services.saved_io_scope import resolve_saved_io_scope
from app.services.sql_server_monthly_io_repository import MonthlyIoMaterialization, MonthlyIoStored
from app.services.sql_server_monthly_io_revision_repository import SqlServerMonthlyIoRevisionRepository
from tools.check_monthly_io_revision import bucket


class EffectiveTests(unittest.TestCase):
    def setUp(self):
        self.plan = service.build_frequency_snapshot_plan(
            company_id=4, evaluation_month="202612", stock_codes=("00001",), product_group_codes=(),
            product_di_codes=(), product_class_codes=(), stock_mode="real",
            io_gu_codes=("001", "008", "090", "580", "590", "690"))
        io = resolve_saved_io_scope(self.plan.io_gu_codes, confirmed_trade_roles=True)
        self.scope = scope = rev.RevisionScope(4, "202612", self.plan.profile_fingerprint,
            io.fingerprint(self.plan.profile_fingerprint), ("00001",), tuple(f"2026{m:02}" for m in range(3, 11)))
        self.rows = {}
        for i, month in enumerate((*scope.months, "202611"), 1):
            item = MonthlyIoMaterialization(4, month, scope.profile_fingerprint, scope.scope_fingerprint,
                ("00001", "00002"), scope.stock_codes, (bucket(),) if month == "202610" else ())
            self.rows[month] = MonthlyIoStored(i, 1, "published", "approved", None, item)
        self.base = rev.bootstrap_legacy(scope, list(self.rows.values())[:-1],
                                         current_products=(("00001", "{}"), ("00002", "{}")))
        initial = replace(self.base, facts=self.base.facts + (bucket("00002"),),
                          inputs=(("source_contract", rev.canonical({"kind": supplement.CONTRACT})),))
        parent = rev.make_revision(self.base, initial)
        contract = rev.canonical(dict(kind=CORRECTION, month="202610", coverage="aggregate_only",
                                      base_checksum=self.base.base_pins[-1].checksum))
        revised = replace(initial, facts=(bucket("00002"),), inputs=(("source_contract", contract),))
        head = rev.make_revision(initial, revised, parent_checksum=parent.checksum)
        self.chain = {r.checksum: r for r in (head, parent)}
        self.monthly = Mock()
        self.monthly.read_generation.side_effect = lambda ref, gen: self.rows[ref.basis_month]
        self.conn = Mock()
        self.repo = SqlServerMonthlyIoRevisionRepository(lambda: self.conn, None)
        self.repo.read = lambda h, company_id: self.chain[h]
        self.pins = self.base.base_pins + (rev.BasePin("202611", 9, 1, self.rows["202611"].materialization.checksum),)
        self.pin = head.checksum, revised.checksum

    def read(self, plan=None, **kwargs):
        return preview_effective(plan or self.plan, self.monthly, self.repo,
                                 pin=kwargs.get("pin", self.pin), approved_months=kwargs.get("pins", self.pins))

    def test_parent_supplement_tombstone_and_price(self):
        view = self.read()
        self.assertIsNone(view.publication)
        self.assertEqual(view.month("202610"), (bucket("00002"),))
        self.assertEqual(view.month("202611"), ())
        self.assertEqual(len(view.products), 2)
        self.assertEqual(set(view.purchase_prices(self.plan)), {"00002"})
        self.assertEqual(self.rows["202610"].materialization.facts, (bucket(),))
        self.assertNotEqual(view.input_checksum, self.read(pins=self.pins[:-1]).input_checksum)
        with self.assertRaises(SnapshotContractError):
            self.read(pins=self.pins[:-1]).purchase_prices(self.plan)

    def test_approval_requires_matching_published_exact(self):
        cursor = self.conn.cursor.return_value
        fetch = cursor.execute.return_value.fetchone
        def approved():
            return read_approved_effective(self.plan, self.monthly, self.repo,
                pin=self.pin, approved_months=self.pins, publication=(12, 1, "b"*64))
        fetch.return_value = None
        with self.assertRaises(SnapshotContractError):
            approved()
        wm = "monthly-revision-v1:" + ":".join(self.pin)
        fetch.side_effect = [(wm,), None]
        with self.assertRaises(SnapshotContractError):
            approved()
        fetch.side_effect = [(wm,), (self.pin[1],)]
        self.assertEqual(approved().publication, (12, 1, "b"*64))

    def test_reject_drift(self):
        for values in (dict(company_id=9), dict(profile_fingerprint="0"*64), dict(stock_codes=("00002",)),
                       dict(basis_from="20261001"), dict(evaluation_month="202611")):
            with self.assertRaises(SnapshotContractError):
                self.read(replace(self.plan, **values))
        for last in (dict(month="202612"), dict(manifest_id=3), dict(generation_no=2), dict(checksum="a"*64)):
            with self.assertRaises(SnapshotContractError):
                self.read(pins=self.pins[:-1]+(replace(self.pins[-1], **last),))
        with self.assertRaises(SnapshotContractError):
            self.read(pin=(self.pin[0], "0"*64))
        old = self.rows["202611"]
        self.rows["202611"] = replace(old, status="draft")
        with self.assertRaises(SnapshotContractError):
            self.read()
        self.rows["202611"] = replace(old, materialization=replace(old.materialization, product_codes=("00001",)))
        with self.assertRaises(SnapshotContractError):
            self.read()

    def test_new_member_must_not_resurrect_deletion(self):
        before = replace(self.base, base_pins=self.pins,
                         scope=replace(self.scope, months=tuple(pin.month for pin in self.pins)))
        observed = replace(before, products=before.products+(("00003", "{}"),),
            facts=before.facts+(bucket("00003"),),
            inputs=(("source_contract", rev.canonical({"kind":supplement.CONTRACT})),))
        ctx = supplement.UniverseSupplementContext(rev.make_revision(before, observed), observed, lambda: observed)
        view = self.read()
        added = view.with_new_members(self.plan, ctx)
        self.assertEqual(added.facts, (bucket("00002"), bucket("00003")))
        self.assertNotEqual(added.input_checksum, view.input_checksum)
        with self.assertRaises(SnapshotContractError):
            self.read(pins=self.base.base_pins).with_new_members(self.plan, ctx)

    def test_exact_rejects_wrong_price_or_projection(self):
        view = self.read()
        life = pd.DataFrame([dict(product_code=p, avg_purchase_unit_cost=None,
                                  current_stock_present=int(p == "00001"), basis_inbound_present=0)
                             for p, _ in view.products])
        projection = ([], {}, {}, {}, {}, {}, {})
        with self.assertRaisesRegex(SnapshotContractError, "active product selection"):
            view.evaluation_lifecycle(self.plan, life, projection, ["00002"])
        with self.assertRaisesRegex(SnapshotContractError, "price differs"):
            view.evaluation_lifecycle(self.plan, life, projection, ["00001"])
        projection[5]["00001"] = dict(event_count=1, quantity=2, supply_amount=20)
        with self.assertRaisesRegex(SnapshotContractError, "R120"):
            view.evaluation_lifecycle(self.plan, life, projection, ["00001"])
        projection[5].clear()
        direct = service._overlay_monthly_purchase_prices(life, view.purchase_prices(self.plan))
        verified = view.evaluation_lifecycle(self.plan, direct, projection, ["00001"])
        self.assertEqual(verified.at[1, "avg_purchase_unit_cost"], 100)


if __name__ == "__main__":
    unittest.main()
