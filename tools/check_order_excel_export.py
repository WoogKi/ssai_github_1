"""DB-free ERP upload schema, edited quantities, allocation ownership and downloads."""
from datetime import datetime
from collections import Counter
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from unittest import TestCase
from unittest.mock import MagicMock, patch
from zipfile import ZipFile
from types import SimpleNamespace

import pandas as pd
from openpyxl import load_workbook

from app.services import order_excel_export as export, order_calculation_service as base
from app.ui import order_excel_export as ui, order_calculation_editor as editor, ssai_login as login
from tools import check_hospital_order_calculation as hospital


def target():
    return export.general_target({'50001':'재고적용거래처'}, 3)


def orders():
    return pd.DataFrame([dict(회사=3, 발주일자='2026-12-04', 제품코드=f'{i:05d}', 제품명='검증제품',
        규격='10정', 발주처코드='00101', 발주처='검증발주처', 실제발주=Decimal(q),
        **{'실제 발주수량':Decimal(q), '추천 발주수량':Decimal(10), '발주단가':Decimal(100),
           '발주단위':10, '표준코드':'0123456789012', '재고적용처코드':'50001',
           '계산상태':'발주해당', '안전재고 기준수량':Decimal(3), '적용 필요예정수량':Decimal(20),
           '재고수량':Decimal(0), '입고예정수량':Decimal(0)})
        for i,q in ((1,10),(2,0),(3,-1))], dtype=object)


def workbook(data):
    with ZipFile(BytesIO(data)) as archive:
        totals=[name for name in archive.namelist() if name.startswith(('발주계산_전체_', '병원발주계산_전체_')) and name.endswith('.xlsx')]
        if totals:
            assert len(totals)==1
            data=archive.read(totals[0])
    book=load_workbook(BytesIO(data),data_only=False)
    return book, list(book['Sheet1'].values)


class OrderExcel(TestCase):
    def test_template_headers_and_explicit_fields(self):
        path=Path(__file__).resolve().parents[1]/'tablelayout/발주등록(Excel).xlsx'
        book=load_workbook(path,read_only=True)
        self.assertEqual(tuple(next(book['Sheet1'].values)),export.COLUMNS)
        book.close()
        rows=export.project_orders(orders(),company_id=3,target=target())
        artifact=export.build_download(rows,now=datetime(2026,12,4,23,10,11,123456))
        book,values=workbook(artifact.data)
        self.assertEqual(book.sheetnames,['Sheet1'])
        self.assertEqual(tuple(values[0]),export.COLUMNS)
        self.assertIsNone(values[1][3])
        self.assertEqual(values[1][6],'ssai')
        self.assertEqual(values[1][2],'50001')
        self.assertEqual(values[1][4],10)
        self.assertEqual(artifact.filename,'발주계산_전체및발주처별_20261204_231011_123.zip')
        self.assertEqual(artifact.members[0],'발주계산_전체_20261204_231011_123.xlsx')
        self.assertEqual(len(artifact.members),2)
        book.close()

    def test_fixed_customer_is_independent_of_query_settings_and_legacy_like_metadata(self):
        frame=orders()
        frame['재고적용처코드']='88888'
        for metadata in (None, {}, {'status':'not_found'}, {'status':'ambiguous'},
                         {'code':'00991','company_id':3,'name':'이전 LIKE 거래처'},
                         {'code':'50001','company_id':3,'name':'이전 LIKE 명칭','pattern':'&재고적용&'}):
            selected=export.project_orders(frame,company_id=3,target=metadata)
            self.assertEqual(selected['예상매출처코드'].tolist(),['50001'])
            self.assertEqual(selected['예상매출처명'].tolist(),['재고적용거래처'])
        self.assertEqual(export.general_target({'50001':'기존 명칭 매핑'},3)['name'],'기존 명칭 매핑')
        with self.assertRaises(ValueError):
            export.project_orders(orders(),company_id=3,target={**target(),'company_id':4})

    def test_application_lookup_unchanged_no_export_like_or_extra_query(self):
        with patch.object(base,'query_to_df',return_value=pd.DataFrame(columns=['code','name'])) as read:
            base.load_application_names(['50001'])
            sql,args=read.call_args.args
            self.assertNotIn('LIKE',sql)
            self.assertEqual(args,('50001',))
            base.load_application_names(['50001','50002'])
            sql,args=read.call_args.args
            self.assertNotIn('LIKE',sql)
            self.assertEqual(args,('50001','50002'))
            base.load_application_names([])
            self.assertEqual(read.call_count,2)

    def test_payload_metadata_does_not_change_calculation(self):
        from tools.check_order_calculation_contract import fixture
        params,sources=fixture()
        before=base.assemble_result(params,sources)
        sources['erp_order_export_target']={**target(),'company_id':7}
        pd.testing.assert_frame_equal(before,base.assemble_result(params,sources))
        with patch.object(base,'get_current_company_id',return_value=7):
            result=base.get_order_calculation_result(params,source_loader=lambda q:sources)
        self.assertEqual(result['meta']['erp_order_export_target']['code'],'50001')

    def test_latest_edits_and_no_unit_reconversion(self):
        frame=orders().iloc[:1].copy()
        updated=editor.apply_actual_edits(frame,frame, {0:{'실제 발주수량':'17'}})
        selected=export.project_orders(updated,company_id=3,target=target())
        self.assertEqual(selected.iloc[0]['수량'],17)
        self.assertEqual(updated.iloc[0]['발주단위'],10)
        self.assertEqual(frame.iloc[0]['실제 발주수량'],10)

    def test_full_source_not_preview_and_unconfirmed_final_is_not_ordered(self):
        frame=pd.concat([orders().iloc[:1]]*351,ignore_index=True)
        frame['제품코드']=[f'{i:05d}' for i in range(351)]
        projected=export.project_orders(frame,company_id=3,target=target())
        self.assertEqual(len(projected),351)
        self.assertIn('00350',set(projected['제품코드']))
        frame.at[0,'실제 발주수량']=0
        frame.at[1,'실제 발주수량']=-1
        frame.at[350,'실제 발주수량']=None
        self.assertEqual(len(export.project_orders(frame,company_id=3,target=target())),348)

    def test_invalid_quantity_and_text_codes_fail_closed(self):
        for value in ('bad',Decimal('1.5'),Decimal('Infinity'),Decimal(10**15)):
            frame=orders().iloc[:1].copy()
            frame.at[0,'실제 발주수량']=value
            with self.assertRaises(ValueError):
                export.project_orders(frame,company_id=3,target=target())
        for column,value in (('제품코드',123),('발주처코드',''),('표준코드',123)):
            frame=orders().iloc[:1].copy()
            frame.at[0,column]=value
            with self.assertRaises(ValueError):
                export.project_orders(frame,company_id=3,target=target())

    def test_text_and_numeric_types_leading_zero_and_formula_literal(self):
        frame=orders().iloc[:1].copy()
        frame.at[0,'제품명']='=SUM(1,2)'
        result=export.build_download(export.project_orders(frame,company_id=3,target=target()))
        book,values=workbook(result.data)
        sheet=book['Sheet1']
        for col in ('A','B','C','F','G','H','I','J','K'):
            self.assertEqual(sheet[f'{col}2'].data_type,'s')
        self.assertEqual(sheet['E2'].data_type,'n')
        self.assertEqual(values[1][1],'00001')
        self.assertEqual(values[1][5],'0123456789012')
        self.assertEqual(values[1][9],'=SUM(1,2)')
        book.close()

    def test_vendor_split_sanitized_names_and_casefold_collision_serial(self):
        frame=orders().iloc[:1].copy()
        second=frame.copy()
        frame['발주처코드']='A/B'
        second['발주처코드']='A\\B'
        frame['발주처']=second['발주처']='검증:상호*'
        result=export.build_download(export.project_orders(pd.concat([frame,second]),company_id=3,target=target()))
        self.assertEqual(result.mime,'application/zip')
        self.assertEqual(result.vendor_count,2)
        with ZipFile(BytesIO(result.data)) as archive:
            self.assertEqual(len(set(n.casefold() for n in archive.namelist())),3)
            self.assertTrue(any(n.endswith('_2.xlsx') for n in archive.namelist()))
            for name in archive.namelist():
                self.assertNotRegex(name,r'[<>:"/\\|?*]')
                book,values=workbook(archive.read(name))
                self.assertEqual(len(values),3 if name.startswith('발주계산_전체_') else 2)
                book.close()

    def test_hospital_only_allocations_and_parent_standard_code(self):
        parents=hospital.parents()
        parents['표준코드']='0012345678901'
        frame=hospital.h.allocate(parents,company=3,**hospital.sources())
        frame.attrs[hospital.h.REFERENCE_ATTR]=parents.to_dict('records')
        original=frame.copy(deep=True)
        selected=export.project_orders(frame,company_id=3,hospital=True)
        self.assertEqual(len(selected),int(frame['실제 발주수량'].gt(0).sum()))
        self.assertEqual(selected['수량'].sum(),sum(frame['실제 발주수량']))
        self.assertEqual(set(selected['예상매출처코드']),set(frame.loc[frame['실제 발주수량'].gt(0),'배분 재고적용처코드']))
        self.assertEqual(set(selected['표준코드']),{'0012345678901'})
        self.assertTrue(selected['병원코드'].isna().all())
        self.assertEqual(set(selected['상세비고']),{'ssai'})
        pd.testing.assert_frame_equal(frame,original)
        with self.assertRaises(ValueError):
            export.project_orders(parents,company_id=3,hospital=True)
        with self.assertRaises(ValueError):
            export.project_orders(pd.concat([frame,frame.iloc[[0]]]),company_id=3,hospital=True)

    def test_hospital_projection_reads_bound_parents_without_copying_attrs(self):
        class NoCopy(list):
            def __deepcopy__(self, memo):
                raise AssertionError('projection copied the parent ledger')

        parents = hospital.parents()
        frame = hospital.h.allocate(parents, company=3, **hospital.sources())
        ledger = NoCopy(parents.to_dict('records'))
        frame.attrs[hospital.h.REFERENCE_ATTR] = ledger
        self.assertFalse(export.project_orders(frame, company_id=3, hospital=True).empty)
        ledger.append(ledger[0])
        with self.assertRaises(ValueError):
            export.project_orders(frame, company_id=3, hospital=True)
        ledger[-1] = {**ledger[0], '회사': 4}
        with self.assertRaises(ValueError):
            export.project_orders(frame, company_id=3, hospital=True)

    def assert_bundle(self,projected,artifact,vendors):
        self.assertEqual(artifact.mime,'application/zip')
        self.assertEqual(artifact.vendor_count,vendors)
        self.assertEqual(artifact.row_count,len(projected))
        self.assertEqual(len(artifact.members),vendors+1)
        split_rows=[]
        with ZipFile(BytesIO(artifact.data)) as archive:
            self.assertEqual(tuple(archive.namelist()),artifact.members)
            total,all_values=workbook(archive.read(artifact.members[0]))
            self.assertEqual(Counter(all_values[1:]),Counter(projected.itertuples(index=False,name=None)))
            widths=[total['Sheet1'].column_dimensions[c].width for c in 'ABCDEFGHIJK']
            for name in artifact.members[1:]:
                book,values=workbook(archive.read(name))
                self.assertEqual(tuple(values[0]),export.COLUMNS)
                self.assertEqual(len({r[0] for r in values[1:]}),1)
                self.assertEqual([book['Sheet1'].column_dimensions[c].width for c in 'ABCDEFGHIJK'],widths)
                for row in book['Sheet1'].iter_rows(min_row=2):
                    self.assertEqual(row[4].data_type,'n')
                    self.assertEqual(row[4].number_format,'0')
                    self.assertIsNone(row[3].value)
                    self.assertEqual(row[6].value,'ssai')
                    for i in (0,1,2,5):
                        if row[i].value is not None:
                            self.assertEqual((row[i].data_type,row[i].number_format),('s','@'))
                    self.assertTrue(all((c.font.name,c.font.sz)==('굴림',11) for c in row))
                split_rows.extend(values[1:])
                book.close()
            self.assertEqual(len(all_values)-1,len(split_rows))
            self.assertEqual(Counter(all_values[1:]),Counter(split_rows))
            total.close()

    def test_general_total_and_vendor_workbooks_match_for_one_and_three_vendors(self):
        for vendors in (1,3):
            with self.subTest(vendors=vendors):
                frame=pd.concat([orders().iloc[:1]]*6,ignore_index=True)
                frame['제품코드']=[f'{i:05d}' for i in range(6)]
                frame['발주처코드']=[f'{i%vendors+1:05d}' for i in range(6)]
                frame['실제 발주수량']=[17,10,30,0,-1,None]
                projected=export.project_orders(frame,company_id=3,target=target())
                self.assertEqual(len(projected),3)
                self.assertEqual(projected.iloc[0]['수량'],17)
                self.assert_bundle(projected,export.build_download(projected),vendors)

    def test_hospital_total_and_vendor_workbooks_match_for_one_and_three_vendors(self):
        for vendors in (1,3):
            with self.subTest(vendors=vendors):
                frame=hospital.h.allocate(hospital.parents(),company=3,**hospital.sources())
                frame['발주처코드']=[f'{i%vendors+1:05d}' for i in range(len(frame))]
                frame['표준코드']='0012345678901'
                frame.at[0,'실제 발주수량']=17
                projected=export.project_orders(frame,company_id=3,hospital=True)
                self.assert_bundle(projected,export.build_download(projected),vendors)

    def test_total_preserves_each_projected_row_once_without_deduplication(self):
        row=export.project_orders(orders(),company_id=3,target=target())
        projected=pd.concat([row,row],ignore_index=True)
        self.assert_bundle(projected,export.build_download(projected),1)

    def render(self, frame, *, state=None, meta=None, company=3,user=42,action='발주 계산',scope=None,source_status='full'):
        state=state if state is not None else {}
        state.setdefault('current_room','room')
        state['sims_export_tables']={'table':frame}
        state.setdefault('__sims_export_table_provenance_by_key',{'table':dict(user_id='42',company_id='3',
            room_id='room',action=action,table_key='table',rows=len(frame),columns=list(frame))})
        st=MagicMock()
        st.session_state=state
        st.button.return_value=True
        meta={**(meta or dict(row_count_total=len(frame),erp_order_export_target=target())),
              'order_query_scope':dict(company_id=3,user_id='42',epoch=7)}
        with patch.object(ui,'st',st),patch.object(login,'get_current_user',return_value=SimpleNamespace(user_id=user)), \
                patch.object(login,'get_selected_company',return_value={'company_id':company}), \
                patch.object(ui,'erp_export_source'),patch.object(ui,'verify_erp_open_orders'), \
                patch.object(ui,'_delivery_state',return_value=lambda: dict(state)), \
                patch.object(ui,'query_scope',side_effect=scope) if callable(scope) else \
                patch.object(ui,'query_scope',return_value=scope or dict(company_id=3,user_id='42',epoch=7)):
            ui.render_order_erp_export(frame,meta,action=action,table_key='table',key_suffix='qa',source_status=source_status)
        return st,state

    def prepared_bytes(self, st, state):
        options = st.download_button.call_args.kwargs
        self.assertTrue(callable(options['data']))
        self.assertEqual(options['on_click'], 'ignore')
        return state['__sims_download_bytes::order_erp::qa']['artifact'].data

    def test_ui_checked_download_and_quantity_change_invalidates_bytes(self):
        frame=orders().iloc[:1].copy()
        st,state=self.render(frame)
        st.download_button.assert_called_once()
        st.button.assert_called_once()
        self.assertEqual(st.download_button.call_args.args[0],'ERP 발주등록 Excel 다운로드')
        book,values=workbook(self.prepared_bytes(st, state))
        self.assertEqual(values[1][4],10)
        book.close()
        frame.at[0,'실제 발주수량']=Decimal(17)
        st,state=self.render(frame,state=state)
        book,values=workbook(self.prepared_bytes(st, state))
        self.assertEqual(values[1][4],17)
        book.close()

    def test_ui_owner_permission_epoch_and_room_change_block(self):
        frame=orders().iloc[:1].copy()
        for changes in ({'company':4},{'user':99},{'state':{'current_room':'other'}}):
            st,_=self.render(frame,**changes)
            st.download_button.assert_not_called()
        st,_=self.render(frame,scope=lambda *a,**k: (_ for _ in ()).throw(PermissionError()))
        st.download_button.assert_not_called()
        st,state=self.render(frame)
        def changed_epoch(*args,**kwargs):
            self.assertEqual(kwargs['expected']['epoch'],7)
            raise PermissionError
        st,_=self.render(frame,state=state,scope=changed_epoch)
        st.download_button.assert_not_called()

    def test_hospital_ui_uses_same_download_service(self):
        frame=hospital.h.allocate(hospital.parents(),company=3,**hospital.sources())
        st,state=self.render(frame,action='병원발주계산')
        st.download_button.assert_called_once()
        book,values=workbook(self.prepared_bytes(st, state))
        self.assertEqual(sum(r[4] for r in values[1:]),sum(frame['실제 발주수량']))
        self.assertTrue(all(r[3] is None and r[6]=='ssai' for r in values[1:]))
        book.close()

    def test_complete_display_general_288_rows(self):
        frame=pd.concat([orders().iloc[:1]]*288,ignore_index=True)
        frame['제품코드']=[f'{i:05d}' for i in range(288)]
        st,state=self.render(frame,source_status='complete_display',meta={'row_count_total':288})
        st.download_button.assert_called_once()
        book,values=workbook(self.prepared_bytes(st, state))
        self.assertEqual(len(values)-1,288)
        self.assertEqual({r[2] for r in values[1:]},{'50001'})
        book.close()

    def test_complete_display_hospital_275_rows(self):
        source=hospital.h.allocate(hospital.parents(),company=3,**hospital.sources())
        frame=pd.concat([source.iloc[:1]]*275,ignore_index=True)
        frame['제품코드']=[f'{i:05d}' for i in range(275)]
        frame.attrs={}
        st,state=self.render(frame,source_status='complete_display',action='병원발주계산')
        st.download_button.assert_called_once()
        book,values=workbook(self.prepared_bytes(st, state))
        self.assertEqual(len(values)-1,275)
        self.assertEqual({r[2] for r in values[1:]},set(frame['배분 재고적용처코드']))
        book.close()

    def test_partial_or_expired_sources_block_even_with_matching_owner(self):
        frame=orders().iloc[:1].copy()
        for status in ('partial_limit','partial_unverified','display_only_partial',
                       'column_projection_unavailable','not_found',''):
            st,state=self.render(frame,source_status=status)
            st.download_button.assert_not_called()
            self.assertNotIn('__sims_download_bytes::order_erp::qa',state)
        for status in ('full','complete_display'):
            st,_=self.render(frame,source_status=status,meta={'row_count_total':2})
            st.download_button.assert_not_called()

    def test_complete_status_is_not_proof_without_exact_provenance(self):
        frame=orders().iloc[:1].copy()
        owner=dict(user_id='42',company_id='3',room_id='room',action='발주 계산',table_key='table',
                   rows=1,columns=list(frame))
        for change in ({'rows':None},{'rows':2},{'columns':[]},{'columns':list(frame)[:-1]},
                       {'table_key':'other'},{'company_id':'4'},{'user_id':'99'},{'room_id':'other'}):
            state={'current_room':'room','__sims_export_table_provenance_by_key':{'table':{**owner,**change}}}
            st,_=self.render(frame,state=state,source_status='complete_display')
            st.download_button.assert_not_called()

    def test_company_clear_removes_only_new_export_cache_and_existing_sources(self):
        import ast
        key='__sims_download_bytes::order_erp::qa'
        state={key:{'artifact':'private-fixture'},'unrelated':'keep','sims_export_tables':{'table':orders()}}
        with patch.object(login.st,'session_state',state),patch.object(login.st.cache_data,'clear'):
            login._clear_company_dependent_state()
        self.assertNotIn(key,state)
        self.assertEqual(state['unrelated'],'keep')
        state[key]={'artifact':'private-fixture'}
        path=Path(__file__).resolve().parents[1]/'app/Lmstudio_SSAI_chat_main.py'
        tree=ast.parse(path.read_text(encoding='utf-8-sig'))
        function=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='_clear_sims_runtime_for_company_change')
        namespace={'st':SimpleNamespace(session_state=state),'log':MagicMock()}
        exec(compile(ast.Module(body=[function],type_ignores=[]),str(path),'exec'),namespace)
        namespace[function.name]()
        self.assertNotIn(key,state)
        self.assertEqual(state['unrelated'],'keep')


if __name__ == '__main__':
    import unittest
    unittest.main()
