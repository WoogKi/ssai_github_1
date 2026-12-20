"""Order NLQ and Panel request parity, using only scoped local fixtures."""
import logging
from contextlib import ExitStack
from datetime import date
from types import SimpleNamespace
from unittest import TestCase, main
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from app.services.io_nlq import resolve_io_nlq
from app.services.order_stock_location_scope import resolve_order_stock_scope


TODAY = date(2026, 12, 13)
NAMES = {'00001': '본사창고', '00247': '별관창고', '00901': '분소창고', '99999': '저장범위밖'}
SAVED = ['00001', '00247', '00901']


def stock_authority_fixture():
    stack = ExitStack()
    stack.enter_context(patch('app.services.ssai_analysis_profile_service.load_dashboard_profile_checked',
                              return_value=SimpleNamespace(status='ready', profile={'stock_cd_list': SAVED})))
    stack.enter_context(patch('app.services.io_nlq.get_current_stock_location_name_map', return_value=NAMES))
    return stack


class OrderPanelMenu(TestCase):
    script = 'from app.ui.sims_entry import _panel_sidebar\n_panel_sidebar()'
    orders = (
        ('발주 계산', '발주 계산', 'view_order_calculation'),
        ('병원발주계산', '병원발주계산', 'view_hospital_order_calculation'),
        ('발주', '발주조회', 'view_order_query'),
        ('발주', '입고예정조회', 'view_expected_inbound_query'),
        ('발주', '발주·입고 비교', 'view_order_inbound_comparison'),
    )

    def assert_order(self, app, category, action, view):
        from app.services.ssai_permission_policy import get_required_permission
        from app.ui.sims_panel import _CATEGORIES

        self.assertFalse(list(app.exception))
        self.assertEqual(app.selectbox[1].value, '발주관리')
        selected = app.session_state['__sims_selected']
        self.assertEqual(selected, {'category': category, 'action': action})
        self.assertEqual(get_required_permission(**selected), 'IO_READ')
        self.assertEqual(_CATEGORIES[category]['actions'][action].__name__, view)

    def test_order_display_and_routes(self):
        app = AppTest.from_string(self.script, default_timeout=20).run()
        app.selectbox[0].select('재고관리').run()
        self.assertEqual(app.selectbox[1].options, ['재고', '발주관리'])
        self.assertEqual(app.selectbox[2].options, ['최종 매입단가 조회', '제품정보 조회'])
        app.selectbox[1].select('발주관리').run()
        self.assertEqual(app.selectbox[2].options, ['일반발주계산', '병원발주계산', '발주조회', '입고예정조회', '발주·입고 비교'])
        for index in (0, 1, 2, 3, 4, 0):
            app.selectbox[2].select_index(index).run()
            self.assert_order(app, *self.orders[index])
        app.selectbox[1].select('재고').run()
        app.selectbox[2].select('제품정보 조회').run()
        self.assertEqual(app.session_state['__sims_selected'], {'category': '재고', 'action': '제품정보 조회'})

    def test_order_legacy_widget_and_selection_restore(self):
        for category, action, view in self.orders:
            for widgets in (True, False):
                with self.subTest(action=action, widgets=widgets):
                    app = AppTest.from_string(self.script, default_timeout=20)
                    if widgets:
                        app.session_state['__sims_business_group'] = '재고관리'
                        app.session_state['__sims_inventory_target'] = category
                        app.session_state['__sims_action_inventory_registered'] = action
                    else:
                        app.session_state['__sims_selected'] = {'category': category, 'action': action}
                    self.assert_order(app.run(), category, action, view)
                    self.assert_order(app.run(), category, action, view)


class OrderQueryParity(TestCase):
    def test_hospital_consumes_only_parsed_product_scope(self):
        q = resolve_io_nlq('병원발주계산 제품 01047 조회구분 전체', today=TODAY)['params']
        self.assertEqual((q['physic_cd'], q['query_mode'], q['only_needed'], q['_hospital_nlq_error']),
                         ('01047', '전체', False, ''))
        q = resolve_io_nlq('병원발주계산 제품 01047, 04247 재고위치 00001, 별관창고 조회구분 전체', today=TODAY)['params']
        self.assertEqual(q['exact_product_codes'], ['01047', '04247'])
        self.assertEqual(q['_hospital_nlq_error'], '')
        scope, error, _ = resolve_order_stock_scope(q, default_codes=SAVED, registered_names=NAMES, saved_only=True)
        self.assertFalse(error)
        self.assertEqual(scope['stock_cd_list'], ['00001', '00247'])
        for invalid in ('병원발주계산 제품 01047 조회구분 전체 임의조건', '병원발주계산 지난달 제품 01047'):
            self.assertTrue(resolve_io_nlq(invalid, today=TODAY)['params']['_hospital_nlq_error'])

    def test_distinct_order_roles_and_explicit_work_date(self):
        q = resolve_io_nlq('병원발주계산 발주일자 2026-12-11 발주처코드 00100 매입처코드 00200 대표매입처코드 00300 '
                           '발주담당자 담당 제약담당자 제약 제약사코드 00400 출고빈도등급 A 조회구분 전체', today=TODAY)['params']
        self.assertFalse(q['_hospital_nlq_error'])
        keys = ('order_date', 'order_vendor_cd', 'purchase_vendor_cd', 'major_vendor_cd', 'order_staff_nm',
                'pharma_staff_nm', 'maker_cd', 'frequency_grade', 'query_mode')
        self.assertEqual([q[k] for k in keys], ['2026-12-11', '00100', '00200', '00300', '담당', '제약', '00400', 'A', '전체'])
        self.assertNotIn('maker_nm', q)
        q = resolve_io_nlq('지난달 병원발주계산 매입처코드 00200 조회구분 전체', today=TODAY)['params']
        self.assertFalse(q['_hospital_nlq_error'])
        self.assertEqual((q['purchase_date_from'], q['purchase_date_to']), ('20261101', '20261130'))

    def test_outstanding_query_has_no_new_default(self):
        for text in ('미입고조회', '미입고현황', '미입고 현황'):
            parsed = resolve_io_nlq(text, today=TODAY)
            self.assertEqual(parsed['action'], '발주조회')
            self.assertTrue(parsed['params']['has_outstanding'])
            self.assertTrue(parsed['params']['_outstanding_period_required'])
            self.assertNotIn('date_from', parsed['params'])
        received = resolve_io_nlq('입고현황', today=TODAY)
        self.assertEqual(received['action'], '입고명세 조회')
        self.assertEqual(resolve_io_nlq('입고예정자료 조회', today=TODAY)['action'], '입고예정조회')
        self.assertEqual(resolve_io_nlq('오늘 발주 조회', today=TODAY)['action'], '발주조회')
        for phrase, bounds in (('지난달 미입고현황', ('20261101', '20261130')), ('미입고조회 20261209', ('20261209', '20261209'))):
            q = resolve_io_nlq(phrase, today=TODAY)['params']
            self.assertEqual((q['date_from'], q['date_to']), bounds)
            self.assertTrue(q['has_outstanding'])
            self.assertNotIn('_outstanding_period_required', q)
        q = resolve_io_nlq('입고예정조회 납기일자 20261225', today=TODAY)['params']
        self.assertEqual((q['due_date_from'], q['due_date_to']), ('20261225', '20261225'))
        self.assertNotIn('date_from', q)
        q = resolve_io_nlq('미입고조회 납기일자 20261225', today=TODAY)['params']
        self.assertTrue(q['_outstanding_period_required'])

    def test_bare_outstanding_reaches_chat_without_source(self):
        from app.sims.nlq.nlq_router import _try_handle_io_nlq
        with patch('app.ui.chat_middleware.push_sims_result_to_chat') as push, \
             patch('app.services.rddbc170_rddbc180_order_service.get_order_result') as source:
            done = _try_handle_io_nlq('미입고현황', room={}, session_state={}, make_ts=lambda: 'fixture',
                                      next_seq=lambda: 1, logger=logging.getLogger(__name__))
        self.assertTrue(done)
        source.assert_not_called()
        payload = push.call_args.args[0]
        self.assertEqual(payload['action'], '발주조회')
        self.assertEqual(payload['meta']['result_status'], 'input_required')
        self.assertEqual(payload['meta']['source_call_count'], 0)

    def test_all_four_forms_limit_stock_and_send_selected_values(self):
        variants = (
            ('order_calculation_view', 'view_order_calculation', 'order_calculation_view.get_order_calculation_result'),
            ('order_calculation_view', 'view_hospital_order_calculation', ''),
            ('rddbc_io_order_views', 'view_order_query', 'rddbc_io_order_views.get_order_result'),
            ('rddbc_io_order_views', 'view_expected_inbound_query', 'rddbc_io_order_views.get_expected_inbound_result'),
        )
        for module, view, backend in variants:
            with self.subTest(view=view), ExitStack() as stack:
                for name, result in (
                    ('app.db.mssql_client.get_current_company_id', 3),
                    ('app.services.ssai_analysis_profile_service.load_dashboard_profile_checked', SimpleNamespace(status='ready', profile={'stock_cd_list': SAVED})),
                    ('app.services.io_nlq.get_current_stock_location_name_map', NAMES),
                    ('app.sims.views.product_master_filters.product_code_name_options', ['전체', 'fixture']),
                    ('app.services.hospital_order_calculation_service.group_options', {'70001': '병원A'}),
                ):
                    stack.enter_context(patch(name, return_value=result))
                calls = []
                target = f'app.sims.views.{backend}' if backend else 'app.services.hospital_order_calculation_service.get_hospital_order_calculation_result'
                stack.enter_context(patch(target, side_effect=lambda q, **kw: calls.append(q) or {'final': True}))
                script = f'from app.sims.views.{module} import {view}\n{view}()'
                app = AppTest.from_string(script, default_timeout=20).run()
                self.assertFalse(list(app.exception))
                stock = next(w for w in app.multiselect if w.label == '재고위치')
                self.assertNotIn('저장범위밖 (99999)', stock.options)
                app.button[0].click().run()
                self.assertEqual(calls[-1]['stock_cd_list'], SAVED)
                next(w for w in app.multiselect if w.label == '재고위치').set_value(['별관창고 (00247)'])
                app.button[0].click().run()
                self.assertEqual(calls[-1]['stock_cd_list'], ['00247'])
                next(w for w in app.multiselect if w.label == '재고위치').set_value(['본사창고 (00001)', '별관창고 (00247)'])
                next(w for w in app.text_input if w.label == '발주담당자').set_value('담당')
                if module == 'order_calculation_view':
                    next(w for w in app.selectbox if w.label == '조회구분').set_value('전체')
                    for label, value in (('발주처코드', '00100'), ('매입처코드', '00200'), ('대표매입처코드', '00300')):
                        next(w for w in app.text_input if w.label == label).set_value(value)
                    next(w for w in app.text_input if w.label == '제품코드(정확)').set_value('01047, 04247')
                    next(w for w in app.date_input if w.label == '매입 이력 시작일').set_value(date(2026, 11, 1))
                    next(w for w in app.date_input if w.label == '매입 이력 종료일').set_value(date(2026, 11, 30))
                if view == 'view_expected_inbound_query':
                    next(w for w in app.date_input if w.label == '발주일자 시작').set_value(date(2026, 12, 9))
                    next(w for w in app.date_input if w.label == '발주일자 종료').set_value(date(2026, 12, 13))
                app.button[0].click().run()
                self.assertEqual(calls[-1]['stock_cd_list'], ['00001', '00247'])
                self.assertEqual(calls[-1]['order_staff_nm'], '담당')
                if module == 'order_calculation_view':
                    self.assertEqual([calls[-1][k] for k in ('order_vendor_cd', 'purchase_vendor_cd', 'major_vendor_cd')],
                                     ['00100', '00200', '00300'])
                    self.assertEqual(calls[-1]['exact_product_codes'], ['01047', '04247'])
                    self.assertEqual(calls[-1]['query_mode'], '전체')
                    self.assertEqual((calls[-1]['purchase_date_from'], calls[-1]['purchase_date_to']), ('20261101', '20261130'))
                if view == 'view_expected_inbound_query':
                    self.assertEqual((calls[-1]['date_from'], calls[-1]['date_to']), ('20261209', '20261213'))
                next(w for w in app.multiselect if w.label == '재고위치').set_value(['전체'])
                app.button[0].click().run()
                self.assertEqual(calls[-1]['stock_cd_list'], SAVED)
                self.assertFalse(list(app.exception))


if __name__ == '__main__':
    main()
