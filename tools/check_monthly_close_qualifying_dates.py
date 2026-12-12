"""DB-free tests for immutable monthly BASE qualifying-date evidence."""

from dataclasses import replace
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import unittest

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services import monthly_close_engine as engine, monthly_io_change_tracking as ct
from app.services import monthly_io_components as io
from app.services.dashboard_inventory_frequency_snapshot import SnapshotContractError
from app.services.monthly_io_revision import fact_from_payload, fact_payload
from app.services.monthly_io_revision_runtime import frame_pack, frame_unpack
from app.services.sql_server_monthly_io_repository import FACT_COLUMNS, SqlServerMonthlyIoRepository
from tools.approve_monthly_io_company import _match_pinned_date_contract
from tools.check_monthly_close_engine import captured_fixture
from tools.check_monthly_io_change_tracking import CTFixture


def date_oracle(db, source):
    return {
        (month, product, stock, kind): (first, last)
        for month, product, stock, kind, first, last in db.execute(
            "SELECT substr(day,1,6), product, stock, kind, min(day), max(day) "
            "FROM trades WHERE source=? GROUP BY 1,2,3,4", (source,)
        )
    }


class QualifyingDates(unittest.TestCase):
    def test_sql_reader_roundtrip_and_tamper_detection(self):
        fixture, body = captured_fixture()
        legacy = engine.reduce_inputs(body, fixture.plan)[0].monthly_item("202611")
        dates = {"first_qualifying_date": "20261102", "last_qualifying_date": "20261124"}
        current = replace(legacy, facts=tuple(replace(f, **dates) if f.row_kind == "BASE" else f
                                              for f in legacy.facts))

        class Cursor:
            def __init__(self, item, tamper=False):
                self.item = item
                self.tamper = tamper

            def execute(self, sql, *args):
                self.sql = sql
                return self

            def fetchone(self):
                item = self.item
                return (1, "published", "approved", item.profile_fingerprint, item.product_universe_fingerprint,
                        len(item.product_codes), sum(f.source_row_count for f in item.facts),
                        sum(f.normal_event_count + f.return_event_count for f in item.facts),
                        len(item.facts), item.checksum, None)

            def fetchall(self):
                if "frequency_month_scope_stock" in self.sql:
                    return [(code,) for code in sorted(self.item.stock_codes)]
                self_outer.assertIn(",".join(io.QUALIFYING_DATE_COLUMNS), self.sql)
                return [tuple("20261123" if self.tamper and col == "last_qualifying_date" and f.row_kind == "BASE"
                              else getattr(f, col) for col in FACT_COLUMNS) + (io.fact_checksum(f),)
                        for f in self.item.facts]

        self_outer = self
        repo = SqlServerMonthlyIoRepository(None, None)
        for item in (legacy, current):
            self.assertEqual(repo._load(Cursor(item), item, 1).materialization, item)
        with self.assertRaisesRegex(SnapshotContractError, "row checksum mismatch"):
            repo._load(Cursor(current, tamper=True), current, 1)

    def test_legacy_payload_hash_and_pin(self):
        fixture, body = captured_fixture()
        context, _ = engine.reduce_inputs(body, fixture.plan)
        legacy = context.monthly_item("202611")
        with_dates = []
        for fact in legacy.facts:
            payload = fact_payload(fact)
            self.assertNotIn("first_qualifying_date", payload)
            witness = json.dumps(payload, sort_keys=True, separators=(",", ":"))
            self.assertEqual(io.fact_checksum(fact_from_payload(payload)), hashlib.sha256(witness.encode()).hexdigest())
            with_dates.append(replace(fact, first_qualifying_date="20261101", last_qualifying_date="20261130")
                              if fact.row_kind == "BASE" else fact)
        current = replace(legacy, facts=tuple(with_dates))
        self.assertNotEqual(current.checksum, legacy.checksum)
        self.assertEqual(_match_pinned_date_contract(current, legacy.checksum), legacy)
        self.assertEqual(_match_pinned_date_contract(current, "f" * 64), current)
        self.assertEqual(engine.CloseContext.restore(context.payload(), context.checksum).checksum, context.checksum)

    def test_sql_and_two_raw_reducers_same_scope(self):
        fixture, body = captured_fixture()
        sql, _ = io.r110_monthly_base_sql(fixture.plan, fixture.io, first_month="202606", qualifying_dates=True)
        self.assertIn("MIN(I.Rd11_In_YyMmDd) AS first_qualifying_date", sql)
        r110 = frame_unpack(body["frames"]["r110_raw"])
        r120 = frame_unpack(body["frames"]["source2"])
        base = frame_unpack(body["frames"]["r110_base"])
        with sqlite3.connect(":memory:") as db:
            db.execute("CREATE TABLE trades (source TEXT, day TEXT, product TEXT, stock TEXT, kind TEXT)")
            for key, frame, date_col, role in (("R110", r110, "purchase_date", "io_code"),
                                               ("R120", r120, "outbound_date", "io_tcode")):
                db.executemany("INSERT INTO trades VALUES (?,?,?,?,?)", (
                    (key, str(row[date_col]), row["product_code"], row["stock_code"], row[role])
                    for row in frame.to_dict("records")
                ))
            in_dates, out_dates = date_oracle(db, "R110"), date_oracle(db, "R120")
        for idx, name in enumerate(io.QUALIFYING_DATE_COLUMNS):
            base[name] = [in_dates[(row.basis_month, row.product_code, row.stock_code, row.io_code)][idx]
                          for row in base.itertuples()]
        body["frames"]["r110_base"] = frame_pack(base)
        body["qualifying_dates"] = io.QUALIFYING_DATE_CONTRACT
        context, _ = engine.reduce_inputs(body, fixture.plan)
        self.assertEqual(context.checksum, engine.reduce_inputs(json.loads(context._json), fixture.plan)[0].checksum)
        for source, expected in (("R110", in_dates), ("R120", out_dates)):
            actual = {(f.basis_month, f.product_code, f.stock_code, f.io_code):
                      (f.first_qualifying_date, f.last_qualifying_date)
                      for m in context._months for f in m.facts if f.row_kind == "BASE" and f.source_kind == source}
            self.assertEqual(actual, expected)
        base.loc[base.index[0], "first_qualifying_date"] = str(base.iloc[0].basis_month) + "01"
        base.loc[base.index[0], "last_qualifying_date"] = str(base.iloc[0].basis_month) + "28"
        body["frames"]["r110_base"] = frame_pack(base)
        with self.assertRaisesRegex(SnapshotContractError, "Exact mismatch"):
            engine.reduce_inputs(body, fixture.plan)

    def test_zero_bonus_return_and_price_are_not_reclassified(self):
        def row(day, code, seq, bonus=0):
            return dict(purchase_date=day, product_code="00001", stock_code="00001", io_code=code,
                        purchase_seq=seq, vendor_code="V", paid_quantity=0, bonus_quantity=bonus,
                        original_supply_amount=0, final_supply_amount=0)
        facts = io.r110_facts_from_raw((row("20261101", "010", 1), row("20261124", "010", 2, 3),
                                      row("20261115", "090", 3)), months={"202611"},
                                     price_codes={"010"}, qualifying_dates=True)
        self.assertEqual([(f.io_code, f.first_qualifying_date, f.last_qualifying_date) for f in facts],
                         [("010", "20261101", "20261124"), ("090", "20261115", "20261115")])
        self.assertTrue(all(f.row_kind == "BASE" and f.eligible_price_row_count == 0 for f in facts))
        for change in ({"first_qualifying_date": "20261131"}, {"first_qualifying_date": None},
                       {"last_qualifying_date": "20261201"}, {"row_kind": "PRICE_TAIL"}):
            with self.assertRaises(SnapshotContractError):
                replace(facts[0], **change)
        self.assertEqual(io.r110_facts_from_raw([], months={"202611"}, price_codes=set(), qualifying_dates=True), ())

    def test_ct_deletion_late_insert_and_cross_month_move(self):
        f = CTFixture()
        before = f.baseline()
        old = f.outrows[0]
        f.change("R120", "D", old)
        moved = dict(old, outbound_date="20261002", trans_date="20261002", outbound_seq="992")
        late = dict(old, outbound_date="20261127", trans_date="20261127", outbound_seq="993")
        f.change("R120", "I", moved)
        f.change("R120", "I", late)
        after, metrics = f.delta(before)
        self.assertIn(("R120", "202610", old["product_code"]), metrics["recomputed_partitions"])
        self.assertIn(("R120", "202611", old["product_code"]), metrics["recomputed_partitions"])
        for month, day in (("202610", "20261002"), ("202611", "20261127")):
            facts = [v for v in after.facts if v.source_kind == "R120" and v.basis_month == month
                     and v.product_code == old["product_code"] and v.io_code == old["io_tcode"]]
            self.assertEqual(len(facts), 1)
            self.assertTrue(facts[0].first_qualifying_date <= day <= facts[0].last_qualifying_date)
        ct.verify_stored_facts(f.plan, after)
        self.assertEqual(f.delta(after)[0].checksum, after.checksum)


if __name__ == "__main__":
    unittest.main()
