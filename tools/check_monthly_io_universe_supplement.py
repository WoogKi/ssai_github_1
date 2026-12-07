"""DB-free add-only supplementation contracts; no live DB connection."""
from __future__ import annotations
import sys
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from datetime import datetime, timezone
from dataclasses import replace
from decimal import Decimal
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.services import monthly_io_universe_supplement as u  # noqa: E402
from app.services.dashboard_inventory_frequency_snapshot_service import build_frequency_snapshot_plan, product_statistics_raw_event_stream_sql  # noqa: E402
from app.services.monthly_io_components import r110_monthly_base_sql, r110_monthly_price_sql, r110_historical_tail_sql, MonthlyIoFact  # noqa: E402
from app.services.monthly_io_revision import capture_stable, make_revision, apply_revision  # noqa: E402
from app.services.saved_io_scope import resolve_saved_io_scope  # noqa: E402
from app.services.sql_server_monthly_io_repository import MonthlyIoMaterialization  # noqa: E402
from app.services.snapshot_operation_history import OperationEvent, _validated_values  # noqa: E402
from tools import build_monthly_io_company as b  # noqa: E402


def reject(fn):
    try:
        fn()
    except (ValueError, RuntimeError):
        return
    raise AssertionError("unsafe evidence accepted")


def main():
    plan = build_frequency_snapshot_plan(company_id=4, evaluation_month="202612",
        stock_codes=("00001",), io_gu_codes=("001", "501", "601"))
    io = resolve_saved_io_scope(plan.io_gu_codes, confirmed_trade_roles=True)
    old = MonthlyIoMaterialization(4,"202603",plan.profile_fingerprint,
        io.fingerprint(plan.profile_fingerprint),("00001",),plan.stock_codes,())
    stored = (SimpleNamespace(materialization=old,manifest_id=1,generation_no=1,
        status="published",approval_status="approved",
        source_verified_at=datetime(2026,10,25,tzinfo=timezone.utc)),)
    master = pd.DataFrame([("00001","20200101"),("00002","20261030")],
                          columns=["product_code","product_add_date"])
    proof, excluded = u.membership(plan,io,stored,master)
    assert proof["new_product_count"] == 1 and excluded == {"202603":{"00002"}}
    reject(lambda:u.membership(plan,io,stored,master.iloc[1:]))
    kwargs=dict(company_id=4,current_rows=master,existing={"202603":{
        "product_count":1,"product_universe_fingerprint":old.product_universe_fingerprint,
        "source_verified_at":stored[0].source_verified_at}},profile_fingerprint=plan.profile_fingerprint,
        scope_fingerprint=io.fingerprint(plan.profile_fingerprint),stock_codes=plan.stock_codes)
    reject(lambda:b._prove_approved_universe_membership(**{
        **kwargs,"current_rows":master.assign(product_add_date="20200101")}))
    reject(lambda:b._verify_approved_universe_reuse(**kwargs,source_first_dates=lambda *a:{
        "R110":{("00002","202603"):"20260301"},"R120":{}}))
    for query, args in ((r110_monthly_base_sql, {"first_month":"202604"}),
                        (r110_monthly_price_sql,{"first_month":"202604"}),
                        (r110_historical_tail_sql,{"historical_month":"202603"})):
        sql, binds=query(plan,io,product_codes=("00002",),**args)
        assert ":product_subset_0" in sql and binds["product_subset_0"]=="00002"
        assert "00002" not in sql and "Rd11_Stock_Cd" in sql
        reject(lambda:query(plan,io,product_codes=(),**args))
    sql, binds=product_statistics_raw_event_stream_sql(plan,io_scope=io,product_codes=("00002",))
    assert binds["product_subset_0"]=="00002" and ":product_subset_0" in sql
    fact=MonthlyIoFact("202603","R120","BASE","00002","00001","601",Decimal(-1),"")
    def query(*a):
        return master if "Rddbc040" in a[1] else pd.DataFrame()
    with patch.object(u,"approved_metadata",return_value=None), \
         patch.object(b,"_query_decimal",side_effect=query),patch.object(u,"r110_facts",return_value=()), \
         patch.object(u,"r120_facts_from_raw_chunks",side_effect=lambda *a,**k:(k["projection_result"].update(result=()) or (fact,))), \
         patch.object(b,"_assert_exact_r120",return_value={"normal_monthly_mismatch_count":0,"return_product_mismatch_count":0}), \
         patch("app.services.dashboard_inventory_frequency_snapshot_service._query_company_chunks",return_value=()):
        before,state,metrics=u.observe(plan,io,stored)
    assert metrics["supplement_fact_count"]==1 and before.facts==() and state.facts==(fact,)
    assert u.is_supplement(state) and old.facts==()
    assert all(isinstance(json.loads(value),(dict,list)) for _,value in state.inputs)
    revision=make_revision(before,state,legacy_membership_unknown=True)
    assert apply_revision(before,revision).checksum==state.checksum
    assert capture_stable(lambda:state).checksum==state.checksum
    it=iter((state,replace(state,inputs=())))
    reject(lambda:capture_stable(lambda:next(it)))
    event=OperationEvent(4,"monthly_build","month_approved","succeeded",
                         details={"revision_checksum":revision.checksum})
    assert json.loads(_validated_values(event,"a"*64)[-1])["revision_checksum"]==revision.checksum
    reject(lambda:_validated_values(replace(event,details={"revision_checksum":"not-a-sha256"}),"a"*64))
    reject(lambda:_validated_values(replace(event,details={"unapproved_key":"x"}),"a"*64))
    # A pre-existing registration can enter the current Scope; the old full hash is still mandatory.
    old_date_master=master.assign(product_add_date="20200101")
    recovered,missing=u.membership(plan,io,stored,old_date_master)
    assert missing=={"202603":{"00002"}} and recovered["new_product_count"]==1
    assert recovered["month_proofs"]["202603"]["stored_fingerprint"]==old.product_universe_fingerprint
    reject(lambda:u._single_extra_member(("00001","00002"),"0"*64,set()))
    reject(lambda:u._single_extra_member(("00001","00002"),old.product_universe_fingerprint,{"00002"}))
    reject(lambda:u.membership(plan,io,stored,pd.DataFrame(
        [("00001","20200101"),("00002","20200101"),("00003","20200101")],columns=master.columns)))
    print("UNIVERSE_SUPPLEMENT_CONTRACTS_PASS=17")


if __name__ == "__main__":
    main()
