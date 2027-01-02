#!/usr/bin/env python3
"""Offline application integration verifier using a dedicated real PostgreSQL DB.

Run: VERIFY_DATABASE_URL=postgresql://.../ourisul_verify python verify_system.py
Uses the application modules, Flask routes, encryption, SQL and durable outbox.
Cafe24/Toss/Slack are synthetic adapters: this does NOT certify provider E2E.
No production DB fallback. Every run creates and drops its own random schema.
"""
import csv
import io
from html.parser import HTMLParser
from itertools import product
import json
import os
import platform
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier
from pathlib import Path
from importlib.metadata import version, PackageNotFoundError
import secrets
import sys
import traceback
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest.mock import Mock, patch
from werkzeug.datastructures import MultiDict


def main():
    report = {'started_at': datetime.now(timezone.utc).isoformat(),
              'python_version': platform.python_version(),
              'mode': 'real-app-real-postgres-fake-providers',
              'external_requests_permitted': False, 'tests': [], 'passed': False}
    report['commit_sha'] = os.environ.get('GITHUB_SHA', 'unknown')
    report['package_versions'] = {}
    for package in ('Flask', 'gunicorn', 'requests', 'cryptography', 'psycopg'):
        try:
            report['package_versions'][package] = version(package)
        except PackageNotFoundError:
            report['package_versions'][package] = 'not-installed'
    dsn = os.environ.get('VERIFY_DATABASE_URL')
    production_dsn = os.environ.get('DATABASE_URL')
    created = False
    schema_name = 'verify_' + secrets.token_hex(12)
    try:
        if not dsn:
            raise ValueError('VERIFY_DATABASE_URL is required; no DATABASE_URL fallback')
        import psycopg
        from psycopg import sql
        from psycopg.conninfo import conninfo_to_dict, make_conninfo
        from cryptography.fernet import Fernet, InvalidToken
        import requests
        info = conninfo_to_dict(dsn)
        dbname = info.get('dbname', '').lower()
        if not any(part in dbname for part in ('verify', 'test')):
            raise ValueError('Dedicated database name must contain verify or test')
        if info.get('service') or not info.get('host') or not info.get('user'):
            raise ValueError('Explicit database host and user are required; service DSNs are prohibited')
        if production_dsn:
            prod = conninfo_to_dict(production_dsn)
            identity = lambda d: (d.get('host'), d.get('port', '5432'), d.get('dbname'))
            if identity(info) == identity(prod):
                raise ValueError('Verification database must differ from DATABASE_URL')
        # Override options so all unqualified application SQL stays in this schema.
        # public is intentionally absent; a missing table must never fall through.
        isolated_dsn = make_conninfo(dsn, options='-c search_path=' + schema_name)
        with psycopg.connect(dsn, connect_timeout=10) as conn:
            report['postgres_version'] = conn.execute('SHOW server_version').fetchone()[0]
            conn.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema_name)))
        created = True
        env = {'DATABASE_URL': isolated_dsn, 'CAFE24_MALL_ID': 'ourisul-verify',
               'CAFE24_CLIENT_ID': 'synthetic-client', 'CAFE24_CLIENT_SECRET': 'synthetic-secret',
               'FLASK_SECRET_KEY': secrets.token_hex(32), 'ADMIN_PASSWORD': secrets.token_hex(20),
               'TOKEN_ENCRYPTION_KEY': Fernet.generate_key().decode(),
               'DIRECT_CHECKOUT_TEST_ENABLED': 'true',
               'SYNTHETIC_ORDER_TEST_ENABLED': 'true',
               'TOSS_TEST_CLIENT_KEY': 'test_gck_synthetic',
               'TOSS_TEST_SECRET_KEY': 'test_gsk_synthetic', 'STORE_LIVE': 'false'}
        with patch.dict(os.environ, env, clear=True), patch.object(
                requests.sessions.Session, 'request', side_effect=AssertionError('Unexpected external HTTP request')):
            # Import after clearing environment; no credentials inherited from the host.
            import cafe24
            import coupang
            import direct_checkout
            import order_notifications as notices
            import poll_orders
            import send_synthetic_orders
            import synthetic_order_history as fulfillment
            import test_orders
            from app import app
            app.config.update(TESTING=True)

            def response(payload=None, status=200, text='ok'):
                value = Mock(status_code=status, text=text)
                value.json.return_value = payload
                if status >= 400:
                    value.raise_for_status.side_effect = requests.HTTPError('Synthetic provider failure', response=value)
                else:
                    value.raise_for_status.return_value = None
                return value

            class IntegrationChecks(unittest.TestCase):
                def setUp(self):
                    self.client = app.test_client()
                    self.auth = ('admin', env['ADMIN_PASSWORD'])
                    with cafe24.database() as conn:
                        cafe24.schema(conn)
                        direct_checkout.schema(conn)
                        notices.schema(conn)
                        notices.channel_schema(conn)
                        test_orders.schema(conn)
                        fulfillment.schema(conn)
                        conn.execute('TRUNCATE ourisul_cafe24_token, ourisul_test_payments, '
                                     'ourisul_test_order_item, '
                                     'ourisul_test_order_event, ourisul_test_order_state, '
                                     'ourisul_test_orders, ourisul_order_notice, '
                                     'ourisul_channel_order_state, ourisul_channel_order_event')
                        cafe24.save_token(conn, {'access_token': 'synthetic-access',
                                               'refresh_token': 'synthetic-refresh'})

                def get(self, path, **kw):
                    return self.client.get(path, base_url='https://localhost', auth=self.auth, **kw)

                def post(self, path, **kw):
                    return self.client.post(path, base_url='https://localhost', auth=self.auth, **kw)

                def create_payment(self):
                    self.assertEqual(self.get('/admin/payments/test').status_code, 200)
                    with self.client.session_transaction() as sess:
                        csrf = sess['payment_csrf']
                    self.assertEqual(self.post('/admin/payments/test', data={'csrf': csrf}).status_code, 200)
                    with self.client.session_transaction() as sess:
                        return sess['payment_order_id']

                def test_catalog_real_encryption_and_routes(self):
                    items = [{'product_no': 1, 'display': 'T', 'product_name': 'Synthetic product', 'price': '1000'},
                             {'product_no': 2, 'display': 'F', 'product_name': 'Hidden'}]
                    with patch.object(cafe24.requests, 'get', return_value=response({'products': items})) as request:
                        self.assertEqual(cafe24.public_catalog(), [items[0]])
                        self.assertEqual(self.get('/products').status_code, 200)
                        self.assertIn(b'Synthetic product', self.get('/products').data)
                        self.assertEqual(request.call_args.kwargs['headers']['Authorization'], 'Bearer synthetic-access')
                    with patch.object(cafe24.requests, 'get', return_value=response({'product': items[0]})):
                        self.assertEqual(self.get('/products/1').status_code, 200)
                    with cafe24.database() as conn:
                        encrypted = conn.execute('SELECT encrypted_token FROM ourisul_cafe24_token').fetchone()[0]
                    self.assertNotIn('synthetic-access', encrypted)
                    self.assertEqual(cafe24.public_catalog(-1), [])

                def test_catalog_missing_hidden_and_disconnected(self):
                    with patch.object(cafe24.requests, 'get', return_value=response(status=404)):
                        self.assertEqual(self.get('/products/999').status_code, 404)
                    hidden = {'product_no': 999, 'display': 'F', 'product_name': 'Private catalog item'}
                    with patch.object(cafe24.requests, 'get', return_value=response({'product': hidden})):
                        page = self.get('/products/999')
                        self.assertEqual(page.status_code, 404)
                        self.assertNotIn(b'Private catalog item', page.data)
                    with patch.object(cafe24.requests, 'get', return_value=response({'products': []})):
                        page = self.get('/products')
                        self.assertEqual(page.status_code, 200)
                        self.assertIn('등록된 상품이 없습니다.', page.get_data(as_text=True))
                    with cafe24.database() as conn:
                        conn.execute('DELETE FROM ourisul_cafe24_token')
                    with patch.object(cafe24.requests, 'get') as fetch:
                        self.assertEqual(self.get('/products/1').status_code, 503)
                        self.assertIn('상품 준비 중입니다.', self.get('/products').get_data(as_text=True))
                        fetch.assert_not_called()

                def test_catalog_paginates_visible_products(self):
                    first = [{'product_no': number, 'display': 'T',
                              'product_name': f'Synthetic {number}', 'price': '1000'}
                             for number in range(1, 25)]
                    first[0].update(display='F', product_name='Hidden first product')
                    last = {'product_no': 25, 'display': 'T',
                            'product_name': 'Last visible product', 'price': '1000'}
                    pages = [response({'products': first + [last]}), response({'products': [last]})]
                    with patch.object(cafe24.requests, 'get', side_effect=pages) as fetch:
                        page = self.get('/products')
                        second = self.get('/products?page=2')
                    self.assertEqual(page.status_code, 200)
                    self.assertIn('다음 상품', page.get_data(as_text=True))
                    self.assertNotIn('Last visible product', page.get_data(as_text=True))
                    self.assertNotIn('Hidden first product', page.get_data(as_text=True))
                    self.assertIn('Last visible product', second.get_data(as_text=True))
                    self.assertIn('이전 상품', second.get_data(as_text=True))
                    self.assertNotIn('다음 상품', second.get_data(as_text=True))
                    self.assertEqual([call.kwargs['params']['offset'] for call in fetch.call_args_list], [0, 24])
                    self.assertTrue(all(call.kwargs['params']['display'] == 'T'
                                        for call in fetch.call_args_list))
                    self.assertEqual(self.get('/products?page=210').status_code, 404)
                    self.assertEqual(self.get('/products?page=garbage').status_code, 404)

                def test_catalog_second_page_refresh_and_malformed_page(self):
                    first = [{'product_no': number, 'display': 'T'} for number in range(1, 26)]
                    refreshed = {'access_token': 'refreshed-access', 'refresh_token': 'refreshed-refresh',
                                 'mall_id': env['CAFE24_MALL_ID']}
                    with patch.object(cafe24.requests, 'get', side_effect=[
                            response(status=401), response({'products': first})]) as fetch, patch.object(
                            cafe24.requests, 'post', return_value=response(refreshed)):
                        catalog, has_next = cafe24.public_catalog(with_next=True)
                        self.assertEqual(len(catalog), 24)
                        self.assertTrue(has_next)
                        self.assertEqual([call.kwargs['params']['offset'] for call in fetch.call_args_list],
                                         [0, 0])
                        self.assertEqual(fetch.call_args.kwargs['headers']['Authorization'],
                                         'Bearer refreshed-access')
                    with patch.object(cafe24.requests, 'get', return_value=response({'products': first})):
                        self.assertIsNone(cafe24.public_catalog(page=209, with_next=True)[1])
                        capped = self.get('/products?page=209').get_data(as_text=True)
                        self.assertIn('표시 한도에 도달했습니다.', capped)
                        self.assertNotIn('다음 상품', capped)
                    with patch.object(cafe24.requests, 'get', return_value=response({'products': None})):
                        self.assertIn('상품 정보를 불러오지 못했습니다.',
                                      self.get('/products').get_data(as_text=True))

                def test_catalog_provider_failure_has_safe_recovery_page(self):
                    # Public list preserves navigation; detail distinguishes an outage from 404.
                    failure = requests.Timeout('synthetic-private-diagnostic')
                    with patch.object(cafe24.requests, 'get', side_effect=failure):
                        listing = self.get('/products')
                        detail = self.get('/products/1')
                    self.assertEqual(listing.status_code, 200)
                    self.assertEqual(detail.status_code, 503)
                    for page in (listing, detail):
                        text = page.get_data(as_text=True)
                        self.assertIn('상품 정보를 불러오지 못했습니다.', text)
                        self.assertNotIn('synthetic-private-diagnostic', text)
                        self.assertNotIn('synthetic-access', text)
                    with patch.object(cafe24.requests, 'get', return_value=response(status=500)):
                        self.assertEqual(self.get('/products/1').status_code, 503)

                def test_catalog_failure_logs_only_fixed_reason_codes(self):
                    private = 'postgresql://user:synthetic-token@private.invalid/ourisul'
                    forged_stage = requests.HTTPError(private, response=Mock(status_code=418))
                    forged_stage.catalog_stage = private
                    cases = (
                        (psycopg.OperationalError(private), 'database_error'),
                        (InvalidToken(private), 'token_error'),
                        (KeyError(private), 'missing_data_or_config'),
                        (requests.Timeout(private), 'provider_timeout'),
                        (requests.HTTPError(private, response=Mock(status_code=401, url=private,
                                                                   text=private)), 'provider_http_401'),
                        (requests.HTTPError(private, response=Mock(status_code=503, url=private,
                                                                   text=private)), 'provider_http_5xx'),
                        (forged_stage, 'provider_http_4xx'),
                        (requests.HTTPError(private), 'provider_http_other'),
                        (requests.ConnectionError(private), 'provider_connection_error'),
                        (ValueError(private), 'invalid_data_or_config'),
                        (RuntimeError(private), 'unexpected_error'),
                    )
                    for failure, reason in cases:
                        with self.subTest(reason=reason), patch('app.public_catalog', side_effect=failure), \
                                self.assertLogs(app.logger, level='ERROR') as logged:
                            listing = self.get('/products')
                            detail = self.get('/products/1')
                        self.assertEqual(listing.status_code, 200)
                        self.assertEqual(detail.status_code, 503)
                        for page in (listing, detail):
                            self.assertIn('상품 정보를 불러오지 못했습니다.', page.get_data(as_text=True))
                            self.assertNotIn(private, page.get_data(as_text=True))
                        self.assertEqual(len(logged.records), 2)
                        self.assertEqual([record.getMessage() for record in logged.records],
                                         [f'Catalog request failed: reason={reason}'] * 2)
                        self.assertTrue(all(record.exc_info is None for record in logged.records))
                        self.assertNotIn(private, str(logged.records))
                    with patch('app.public_catalog', return_value=([], False)):
                        healthy = self.get('/products')
                    self.assertEqual(healthy.status_code, 200)
                    self.assertIn('등록된 상품이 없습니다.', healthy.get_data(as_text=True))

                def test_catalog_http_failure_identifies_safe_stage_and_status(self):
                    private = 'postgresql://user:synthetic-token@private.invalid/ourisul'
                    refreshed = {'access_token': 'synthetic-new-access',
                                 'refresh_token': 'synthetic-new-refresh',
                                 'mall_id': env['CAFE24_MALL_ID']}
                    cases = (
                        ('catalog 403', [response(status=403)] * 2, None,
                         'provider_http_403', 'catalog_fetch'),
                        ('catalog 400', [response(status=400)] * 2, None,
                         'provider_http_400', 'catalog_fetch'),
                        ('refresh 400', [response(status=401)] * 2, response(status=400),
                         'provider_http_400', 'oauth_refresh'),
                        ('retry 403', [response(status=401), response(status=403)] * 2,
                         response(refreshed), 'provider_http_403', 'catalog_fetch'),
                        ('catalog timeout', [requests.Timeout(private)] * 2, None,
                         'provider_timeout', 'catalog_fetch'),
                        ('refresh timeout', [response(status=401)] * 2, requests.Timeout(private),
                         'provider_timeout', 'oauth_refresh'),
                    )
                    for label, fetches, refresh, reason, stage in cases:
                        with self.subTest(label=label), patch.object(cafe24.requests, 'get', side_effect=fetches), \
                                patch.object(cafe24.requests, 'post', side_effect=refresh) if isinstance(
                                    refresh, Exception) else patch.object(cafe24.requests, 'post', return_value=refresh), \
                                self.assertLogs(app.logger, level='ERROR') as logged:
                            listing = self.get('/products')
                            detail = self.get('/products/1')
                        self.assertEqual(listing.status_code, 200)
                        self.assertEqual(detail.status_code, 503)
                        for page in (listing, detail):
                            self.assertIn('상품 정보를 불러오지 못했습니다.', page.get_data(as_text=True))
                            self.assertNotIn(private, page.get_data(as_text=True))
                        self.assertEqual([record.getMessage() for record in logged.records],
                                         [f'Catalog request failed: reason={reason} stage={stage}'] * 2)
                        self.assertTrue(all(record.exc_info is None for record in logged.records))
                        self.assertNotIn(private, str(logged.records))
                        self.assertNotIn('synthetic-new-access', str(logged.records))

                    with patch.object(cafe24.requests, 'get', side_effect=[
                            response(status=401), response({'products': []})]), patch.object(
                            cafe24.requests, 'post', return_value=response(refreshed)), patch.object(
                            app.logger, 'error') as log:
                        self.assertEqual(self.get('/products').status_code, 200)
                    log.assert_not_called()

                def test_catalog_invalid_rows_duplicate_and_unsafe_image(self):
                    valid = {'product_no': 7, 'display': 'T', 'product_name': 'Visible unique item',
                             'price': 'NaN', 'list_image': 'javascript:alert(1)', 'selling': 'T'}
                    items = [valid, dict(valid, product_name='Duplicate item'),
                             {'display': 'T', 'product_name': 'Missing number'},
                             {'product_no': 'invalid', 'display': 'T', 'product_name': 'Invalid number'},
                             {'product_no': 0, 'display': 'T', 'product_name': 'Zero number'}]
                    with patch.object(cafe24.requests, 'get', return_value=response({'products': items})):
                        page = self.get('/products')
                    self.assertEqual(page.status_code, 200)
                    text = page.get_data(as_text=True)
                    self.assertIn('Visible unique item', text)
                    self.assertIn('가격 문의', text)
                    for excluded in ('Duplicate item', 'Missing number', 'Invalid number', 'Zero number', 'javascript:alert(1)'):
                        self.assertNotIn(excluded, text)
                    with patch.object(cafe24.requests, 'get', return_value=response({'product': valid})):
                        detail = self.get('/products/7')
                        self.assertEqual(detail.status_code, 200)
                        self.assertNotIn('이동하여 주문하기', detail.get_data(as_text=True))
                        self.assertEqual(self.get('/products/8').status_code, 404)

                def test_catalog_token_refresh_and_failure(self):
                    refreshed = {'access_token': 'refreshed-access', 'refresh_token': 'refreshed-refresh',
                                 'mall_id': env['CAFE24_MALL_ID']}
                    with patch.object(cafe24.requests, 'get', side_effect=[response(status=401), response({'products': []})]) as fetch, patch.object(
                            cafe24.requests, 'post', return_value=response(refreshed)) as refresh:
                        self.assertEqual(cafe24.public_catalog(), [])
                        self.assertEqual(fetch.call_args.kwargs['headers']['Authorization'], 'Bearer refreshed-access')
                        self.assertEqual(refresh.call_args.kwargs['data']['refresh_token'], 'synthetic-refresh')
                    with cafe24.database() as conn:
                        encrypted = conn.execute('SELECT encrypted_token FROM ourisul_cafe24_token').fetchone()[0]
                        saved = json.loads(Fernet(env['TOKEN_ENCRYPTION_KEY']).decrypt(encrypted.encode()))
                        self.assertEqual(saved, refreshed)
                    with patch.object(cafe24.requests, 'get', return_value=response(status=401)), patch.object(
                            cafe24.requests, 'post', return_value=response(status=400)):
                        with self.assertRaises(requests.HTTPError):
                            cafe24.public_catalog()
                    with cafe24.database() as conn:
                        self.assertEqual(conn.execute('SELECT encrypted_token FROM ourisul_cafe24_token').fetchone()[0], encrypted)

                def test_cafe24_orders_pagination_filter_and_outbox(self):
                    paid = {'order_id': 'VERIFY-PAID', 'order_date': '2026-09-29T01:00:00Z',
                            'payment_status': 'T', 'order_status': 'N10', 'items': [{}],
                            'buyer_email': 'private@example.invalid'}
                    unpaid = dict(paid, order_id='VERIFY-UNPAID', payment_status='F')
                    cancelled = dict(paid, order_id='VERIFY-CANCELLED', order_status='C10')
                    with patch.object(cafe24.requests, 'get', side_effect=[response({'orders': [paid, unpaid]}), response({'orders': [cancelled]})]) as fetch:
                        rows = cafe24.order_summaries(date(2026, 9, 29), date(2026, 9, 29), limit=2)
                        self.assertEqual([c.kwargs['params']['offset'] for c in fetch.call_args_list], [0, 2])
                    self.assertEqual(rows, [{'order_id': 'VERIFY-PAID', 'ordered_at': paid['order_date'], 'status': 'N10', 'item_count': 1}])
                    self.assertEqual(notices.record_orders('cafe24', rows, cafe24.database), 1)
                    self.assertEqual(notices.record_orders('cafe24', rows, cafe24.database), 0)
                    with patch.object(cafe24.requests, 'get', return_value=response({'orders': 'malformed'})):
                        with self.assertRaises(ValueError):
                            cafe24.order_summaries(date(2026, 9, 29), date(2026, 9, 29))

                def test_coupang_signed_order_adapter_and_outbox(self):
                    start = datetime(2026, 9, 29, tzinfo=timezone.utc)
                    payload = {'code': 200, 'nextToken': None,
                               'data': [{'orderId': 123, 'status': 'ACCEPT',
                                        'orderedAt': '2026-09-29T09:00:00+09:00',
                                        'orderItems': [{}], 'receiver': {'name': 'PRIVATE'}}]}
                    fake_get = Mock(return_value=response(payload))
                    with patch.dict(os.environ, {'COUPANG_VENDOR_ID': 'VERIFY123', 'COUPANG_ACCESS_KEY': 'synthetic-access',
                                                 'COUPANG_SECRET_KEY': 'synthetic-secret'}):
                        rows = coupang.order_summaries(start, start + timedelta(hours=1), get=fake_get)
                        self.assertIn('signature=', fake_get.call_args.kwargs['headers']['Authorization'])
                        self.assertEqual(fake_get.call_args.kwargs['headers']['X-Requested-By'], 'VERIFY123')
                        self.assertEqual(rows, [{'order_id': 123, 'status': 'ACCEPT', 'ordered_at': '2026-09-29T09:00:00+09:00', 'item_count': 1}])
                        self.assertEqual(notices.record_orders('coupang', rows, cafe24.database), 1)
                        fake_get.return_value = response({'code': 200, 'data': [], 'nextToken': None})
                        self.assertEqual(coupang.order_summaries(start, start + timedelta(hours=1), get=fake_get), [])
                        pending_post = Mock(return_value=response(text='ok'))
                        for bad_payload in ({'code': 500, 'data': []},
                                            {'code': True, 'data': []},
                                            {'code': '200', 'data': []},
                                            {'data': []},
                                            {**payload, 'data': [{**payload['data'][0],
                                                                  'orderId': 456, 'status': 'DEPARTURE'}],
                                             'nextToken': 'another-page'},
                                            {**payload, 'nextToken': ''}):
                            fake_get.return_value = response(bad_payload)
                            with self.assertRaises(ValueError):
                                notices.poll_and_deliver(
                                    {'coupang': lambda a, b: coupang.order_summaries(a, b, get=fake_get)},
                                    start, start + timedelta(hours=1), cafe24.database,
                                    webhook_url='https://hooks.slack.com/services/A/B/C',
                                    post=pending_post)
                        # The previously saved notice can flush even though each
                        # malformed provider body still fails the poll.
                        self.assertEqual(pending_post.call_count, 1)
                        with cafe24.database() as conn:
                            self.assertEqual(conn.execute('''SELECT source, order_id, status
                                FROM ourisul_order_notice WHERE source = 'coupang' ''').fetchall(),
                                [('coupang', '123', 'ACCEPT')])
                            self.assertIsNotNone(conn.execute('''SELECT delivered_at
                                FROM ourisul_order_notice WHERE source = 'coupang' ''').fetchone()[0])
                            self.assertEqual(conn.execute('''SELECT status FROM ourisul_channel_order_event
                                WHERE source = 'coupang' ORDER BY id''').fetchall(), [('ACCEPT',)])
                            self.assertEqual(conn.execute('''SELECT order_id, status
                                FROM ourisul_channel_order_state WHERE source = 'coupang' ''').fetchall(),
                                [('123', 'ACCEPT')])
                        fake_get.return_value = response({'code': 200, 'data': [{}]})
                        with self.assertRaises(ValueError):
                            coupang.order_summaries(start, start + timedelta(hours=1), get=fake_get)
                        before = fake_get.call_count
                        with self.assertRaises(ValueError):
                            coupang.order_summaries(start, start + timedelta(hours=24), get=fake_get)
                        self.assertEqual(fake_get.call_count, before)

                def test_provider_failure_does_not_starve_other_channel_or_pending_notices(self):
                    start = datetime(2026, 10, 1, tzinfo=timezone.utc)
                    webhook = 'https://hooks.slack.com/services/A/B/C'

                    def row(order_id):
                        return {'order_id': order_id, 'status': 'PAID',
                                'ordered_at': start.isoformat(), 'item_count': 1,
                                'buyer_email': 'PRIVATE@example.invalid'}

                    for failed, healthy, error in (
                            ('cafe24', 'coupang', requests.HTTPError('synthetic fetch failure')),
                            ('coupang', 'cafe24', ValueError('synthetic provider body'))):
                        with self.subTest(failed=failed):
                            prior, current, recovered = (f'{failed}-{suffix}' for suffix in
                                                         ('PRIOR', 'CURRENT', 'RECOVERED'))
                            self.assertEqual(notices.record_orders(failed, [row(prior)], cafe24.database), 1)
                            failing_fetch = Mock(side_effect=error)
                            healthy_fetch = Mock(return_value=[row(current)])
                            sources = ({failed: failing_fetch, healthy: healthy_fetch}
                                       if failed == 'cafe24' else
                                       {healthy: healthy_fetch, failed: failing_fetch})
                            fake_post = Mock(return_value=response(text='ok'))
                            with self.assertRaises(type(error)) as raised:
                                notices.poll_and_deliver(sources, start, start + timedelta(hours=1),
                                                         cafe24.database, webhook_url=webhook,
                                                         post=fake_post)
                            self.assertIs(raised.exception, error)
                            self.assertEqual(failing_fetch.call_count, 1)
                            self.assertEqual(healthy_fetch.call_count, 1)
                            self.assertEqual(fake_post.call_count, 2)
                            sent_text = [call.kwargs['json']['text'] for call in
                                         fake_post.call_args_list]
                            self.assertTrue(any(prior in message for message in sent_text))
                            self.assertTrue(any(current in message for message in sent_text))
                            self.assertTrue(all('PRIVATE' not in message for message in sent_text))
                            with cafe24.database() as conn:
                                self.assertEqual(conn.execute('''SELECT source, order_id
                                    FROM ourisul_order_notice WHERE order_id IN (%s, %s, %s)
                                    ORDER BY order_id''', (prior, current, recovered)).fetchall(),
                                    sorted([(failed, prior), (healthy, current)], key=lambda x: x[1]))
                                self.assertEqual(conn.execute('''SELECT count(*)
                                    FROM ourisul_channel_order_event WHERE source = %s
                                    AND order_id = %s''', (failed, recovered)).fetchone()[0], 0)
                                self.assertEqual(conn.execute('''SELECT count(*)
                                    FROM ourisul_order_notice WHERE order_id IN (%s, %s)
                                    AND delivered_at IS NOT NULL''', (prior, current)).fetchone()[0], 2)
                            # The scheduler's same-window retry records the missing
                            # channel exactly once and leaves earlier notices intact.
                            retry_sources = {failed: lambda a, b: [row(recovered)],
                                             healthy: healthy_fetch}
                            result = notices.poll_and_deliver(retry_sources, start,
                                                              start + timedelta(hours=1),
                                                              cafe24.database, webhook_url=webhook,
                                                              post=fake_post)
                            self.assertEqual(result['new_orders'], {failed: 1, healthy: 0})
                            self.assertEqual(result['delivered'], 1)
                            self.assertEqual(fake_post.call_count, 3)
                            with cafe24.database() as conn:
                                self.assertEqual(conn.execute('''SELECT count(*) FROM ourisul_order_notice
                                    WHERE source = %s AND order_id = %s''',
                                    (failed, recovered)).fetchone()[0], 1)
                                self.assertEqual(conn.execute('''SELECT count(*) FROM ourisul_channel_order_event
                                    WHERE source = %s AND order_id = %s''',
                                    (healthy, current)).fetchone()[0], 1)

                def test_enabled_coupang_missing_keys_reports_failure_after_healthy_channel(self):
                    now = datetime(2026, 10, 29, 12, tzinfo=timezone.utc)
                    keys = ('COUPANG_VENDOR_ID', 'COUPANG_ACCESS_KEY', 'COUPANG_SECRET_KEY')
                    valid = dict(zip(keys, ('VERIFY123', 'synthetic-access', 'synthetic-secret')))
                    webhook = 'https://hooks.slack.com/services/A/B/C'
                    for missing in (keys, *[(key,) for key in keys]):
                        with self.subTest(missing=missing):
                            with cafe24.database() as conn:
                                conn.execute('TRUNCATE ourisul_order_notice, ourisul_channel_order_state, '
                                             'ourisul_channel_order_event')
                            config = {**valid, **{key: '' for key in missing},
                                      'CAFE24_ORDER_READ_ENABLED': 'true',
                                      'COUPANG_ORDER_READ_ENABLED': 'true',
                                      'SLACK_ORDER_WEBHOOK_URL': webhook}
                            row = {'order_id': 'CAFE-HEALTHY', 'status': 'N10',
                                   'ordered_at': now.isoformat(), 'item_count': 1}
                            prior = {**row, 'order_id': 'COUPANG-PRIOR', 'status': 'ACCEPT'}
                            self.assertEqual(notices.record_orders('coupang', [prior], cafe24.database), 1)
                            cafe_fetch = Mock(return_value=[row])
                            fake_post = Mock(return_value=response(text='ok'))
                            def poll(sources, start, end, connect):
                                return notices.poll_and_deliver(sources, start, end, connect,
                                                                webhook_url=webhook, post=fake_post)
                            with patch.dict(os.environ, config), patch.object(
                                    poll_orders, 'cafe24_orders', cafe_fetch), patch.object(
                                    poll_orders, 'poll_and_deliver', side_effect=poll):
                                with self.assertRaisesRegex(ValueError, 'Coupang Wing API is not connected'):
                                    poll_orders.run(now)
                            cafe_fetch.assert_called_once_with(now - timedelta(hours=1), now)
                            self.assertEqual(fake_post.call_count, 2)
                            sent_text = [call.kwargs['json']['text'] for call in fake_post.call_args_list]
                            self.assertTrue(any('CAFE-HEALTHY' in text for text in sent_text))
                            self.assertTrue(any('COUPANG-PRIOR' in text for text in sent_text))
                            with cafe24.database() as conn:
                                self.assertEqual(conn.execute('''SELECT source, order_id, delivered_at IS NOT NULL
                                    FROM ourisul_order_notice ORDER BY source''').fetchall(),
                                    [('cafe24', 'CAFE-HEALTHY', True),
                                     ('coupang', 'COUPANG-PRIOR', True)])
                                self.assertEqual(conn.execute('''SELECT source, order_id FROM
                                    ourisul_channel_order_state ORDER BY source''').fetchall(),
                                    [('cafe24', 'CAFE-HEALTHY'), ('coupang', 'COUPANG-PRIOR')])

                def test_enabled_cafe24_missing_token_does_not_starve_coupang_or_outbox(self):
                    now = datetime(2026, 10, 30, 12, tzinfo=timezone.utc)
                    webhook = 'https://hooks.slack.com/services/A/B/C'
                    prior = {'order_id': 'CAFE-PRIOR', 'status': 'N10',
                             'ordered_at': now.isoformat(), 'item_count': 1}
                    coupang_row = {'order_id': 'COUPANG-HEALTHY', 'status': 'ACCEPT',
                                   'ordered_at': now.isoformat(), 'item_count': 1}
                    self.assertEqual(notices.record_orders('cafe24', [prior], cafe24.database), 1)
                    with cafe24.database() as conn:
                        conn.execute('DELETE FROM ourisul_cafe24_token')
                    coupang_fetch = Mock(return_value=[coupang_row])
                    fake_post = Mock(return_value=response(text='ok'))

                    def poll(sources, start, end, connect):
                        return notices.poll_and_deliver(sources, start, end, connect,
                                                        webhook_url=webhook, post=fake_post)

                    with patch.dict(os.environ, {'CAFE24_ORDER_READ_ENABLED': 'true',
                                                  'COUPANG_ORDER_READ_ENABLED': 'true',
                                                  'SLACK_ORDER_WEBHOOK_URL': webhook}), patch.object(
                            poll_orders, 'coupang_orders', coupang_fetch), patch.object(
                            poll_orders, 'poll_and_deliver', side_effect=poll):
                        with self.assertRaisesRegex(ValueError, 'Order source is unavailable: cafe24'):
                            poll_orders.run(now)
                    coupang_fetch.assert_called_once_with(now - timedelta(hours=1), now)
                    self.assertEqual(fake_post.call_count, 2)
                    sent = [call.kwargs['json']['text'] for call in fake_post.call_args_list]
                    self.assertTrue(any('CAFE-PRIOR' in text for text in sent))
                    self.assertTrue(any('COUPANG-HEALTHY' in text for text in sent))
                    with cafe24.database() as conn:
                        self.assertEqual(conn.execute('''SELECT source, order_id, delivered_at IS NOT NULL
                            FROM ourisul_order_notice ORDER BY source''').fetchall(),
                            [('cafe24', 'CAFE-PRIOR', True),
                             ('coupang', 'COUPANG-HEALTHY', True)])
                        self.assertEqual(conn.execute('''SELECT source, order_id FROM
                            ourisul_channel_order_state ORDER BY source''').fetchall(),
                            [('cafe24', 'CAFE-PRIOR'), ('coupang', 'COUPANG-HEALTHY')])

                def test_coupang_poll_flag_controls_source_selection(self):
                    now = datetime(2026, 10, 29, 12, tzinfo=timezone.utc)
                    config = {'CAFE24_ORDER_READ_ENABLED': 'true',
                              'COUPANG_ORDER_READ_ENABLED': 'false'}
                    cafe_fetch = Mock(return_value=[])
                    coupang_fetch = Mock(side_effect=AssertionError('Disabled Coupang was fetched'))
                    capture = Mock(return_value={'new_orders': {'cafe24': 0}, 'delivered': 0, 'failed': 0})
                    with patch.dict(os.environ, config), patch.object(
                            poll_orders, 'cafe24_orders', cafe_fetch), patch.object(
                            poll_orders, 'coupang_orders', coupang_fetch), patch.object(
                            poll_orders, 'poll_and_deliver', capture):
                        self.assertEqual(poll_orders.run(now), capture.return_value)
                    self.assertEqual(list(capture.call_args.args[0]), ['cafe24'])
                    coupang_fetch.assert_not_called()
                    config['COUPANG_ORDER_READ_ENABLED'] = 'true'
                    config.update({'COUPANG_VENDOR_ID': 'VERIFY123',
                                   'COUPANG_ACCESS_KEY': 'synthetic-access',
                                   'COUPANG_SECRET_KEY': 'synthetic-secret'})
                    with patch.dict(os.environ, config), patch.object(
                            poll_orders, 'cafe24_orders', cafe_fetch), patch.object(
                            poll_orders, 'coupang_orders', coupang_fetch), patch.object(
                            poll_orders, 'poll_and_deliver', capture):
                        poll_orders.run(now)
                    self.assertEqual(list(capture.call_args.args[0]), ['cafe24', 'coupang'])

                    config.update({'CAFE24_ORDER_READ_ENABLED': 'false',
                                   'COUPANG_ACCESS_KEY': ''})
                    with patch.dict(os.environ, config), patch.object(
                            poll_orders, 'poll_and_deliver', side_effect=lambda sources, start, end, connect:
                                notices.poll_and_deliver(
                                    sources, start, end, connect,
                                    webhook_url='https://hooks.slack.com/services/A/B/C',
                                    post=Mock(return_value=response(text='ok')))):
                        with self.assertRaisesRegex(ValueError, 'Coupang Wing API is not connected'):
                            poll_orders.run(now)

                def test_record_failure_still_aborts_before_outbox_flush(self):
                    start = datetime(2026, 10, 1, tzinfo=timezone.utc)
                    row = {'order_id': 'WRITE-PRIOR', 'status': 'PAID',
                           'ordered_at': start.isoformat(), 'item_count': 1}
                    notices.record_orders('cafe24', [row], cafe24.database)
                    fake_post = Mock(side_effect=AssertionError('Unexpected Slack request'))
                    for record_error in (ValueError('synthetic invalid record'),
                                         psycopg.OperationalError('synthetic database failure')):
                        with self.subTest(error=type(record_error).__name__), patch.object(
                                notices, 'record_orders', side_effect=record_error), self.assertRaises(
                                    type(record_error)) as raised:
                            notices.poll_and_deliver({'coupang': lambda a, b: [row]},
                                                     start, start + timedelta(hours=1),
                                                     cafe24.database,
                                                     webhook_url='https://hooks.slack.com/services/A/B/C',
                                                     post=fake_post)
                        self.assertIs(raised.exception, record_error)
                    fake_post.assert_not_called()
                    with cafe24.database() as conn:
                        self.assertEqual(conn.execute('''SELECT attempts, delivered_at
                            FROM ourisul_order_notice WHERE source = 'cafe24'
                            AND order_id = 'WRITE-PRIOR' ''').fetchone(), (0, None))

                def test_channel_observations_preserve_first_notice_and_deduplicate(self):
                    def summary(status, order_id='OBS-1'):
                        return {'order_id': order_id, 'status': status,
                                'ordered_at': '2026-10-01T00:00:00Z', 'item_count': 1}
                    self.assertEqual(notices.record_orders('cafe24', [summary('PAID')], cafe24.database), 1)
                    with cafe24.database() as conn:
                        conn.execute('''UPDATE ourisul_order_notice SET attempts = 3,
                            delivered_at = now(), next_attempt_at = now() + interval '1 hour',
                            lease_until = now() + interval '2 hours'
                            WHERE source = 'cafe24' AND order_id = 'OBS-1' ''')
                        before = conn.execute('''SELECT * FROM ourisul_order_notice
                            WHERE source = 'cafe24' AND order_id = 'OBS-1' ''').fetchone()
                    self.assertEqual(notices.record_orders('cafe24', [summary('PAID')], cafe24.database), 0)
                    self.assertEqual(notices.record_orders('cafe24', [summary('SHIPPED')], cafe24.database), 0)
                    self.assertEqual(notices.record_orders('cafe24', [summary('SHIPPED')], cafe24.database), 0)
                    with cafe24.database() as conn:
                        self.assertEqual(conn.execute('''SELECT * FROM ourisul_order_notice
                            WHERE source = 'cafe24' AND order_id = 'OBS-1' ''').fetchone(), before)
                        self.assertEqual(conn.execute('''SELECT status FROM ourisul_channel_order_state
                            WHERE source = 'cafe24' AND order_id = 'OBS-1' ''').fetchone(), ('SHIPPED',))
                        events = conn.execute('''SELECT status, observed_at FROM ourisul_channel_order_event
                            WHERE source = 'cafe24' AND order_id = 'OBS-1' ORDER BY id''').fetchall()
                        self.assertEqual([event[0] for event in events], ['PAID', 'SHIPPED'])
                        self.assertEqual(events[0][1], before[5])
                    # A duplicate ID retains its first notice and last observed status.
                    self.assertEqual(notices.record_orders('cafe24',
                        [summary('PAID', 'OBS-2'), summary('SHIPPED', 'OBS-2')], cafe24.database), 1)
                    with cafe24.database() as conn:
                        self.assertEqual(conn.execute('''SELECT status FROM ourisul_channel_order_state
                            WHERE source = 'cafe24' AND order_id = 'OBS-2' ''').fetchone(), ('SHIPPED',))
                        self.assertEqual(conn.execute('''SELECT status FROM ourisul_order_notice
                            WHERE source = 'cafe24' AND order_id = 'OBS-2' ''').fetchone(), ('PAID',))
                        self.assertEqual(conn.execute('''SELECT status FROM ourisul_channel_order_event
                            WHERE source = 'cafe24' AND order_id = 'OBS-2' ORDER BY id''').fetchall(),
                            [('PAID',), ('SHIPPED',)])
                    # An older notice gets its original database save time as its first event.
                    with cafe24.database() as conn:
                        conn.execute('''INSERT INTO ourisul_order_notice
                            (source, order_id, status, ordered_at, item_count)
                            VALUES ('coupang', 'LEGACY', 'ACCEPT', '2026-10-01', 1)''')
                    self.assertEqual(notices.record_orders('coupang', [summary('SHIPPED', 'LEGACY')], cafe24.database), 0)
                    with cafe24.database() as conn:
                        self.assertEqual(conn.execute('''SELECT status FROM ourisul_channel_order_event
                            WHERE source = 'coupang' AND order_id = 'LEGACY' ORDER BY id''').fetchall(),
                            [('ACCEPT',), ('SHIPPED',)])
                        saved_at = conn.execute("SELECT created_at FROM ourisul_order_notice WHERE order_id = 'LEGACY'").fetchone()[0]
                        first_at = conn.execute("SELECT observed_at FROM ourisul_channel_order_event WHERE order_id = 'LEGACY' ORDER BY id LIMIT 1").fetchone()[0]
                        self.assertEqual(first_at, saved_at)
                    inbox = self.get('/admin/orders/channels').get_data(as_text=True)
                    self.assertIn('SHIPPED', inbox)
                    self.assertIn('PAID', inbox)
                    self.assertIn('ACCEPT', inbox)

                def test_channel_observation_batch_rollback_and_concurrent_replay(self):
                    row = lambda status, order_id: {'order_id': order_id, 'status': status,
                        'ordered_at': '2026-10-01T00:00:00Z', 'item_count': 1}
                    with self.assertRaises(ValueError):
                        notices.record_orders('cafe24', [row('PAID', 'VALID'),
                            row('INVALID STATUS', 'BAD')], cafe24.database)
                    with cafe24.database() as conn:
                        self.assertEqual(conn.execute("SELECT count(*) FROM ourisul_order_notice WHERE order_id = 'VALID'").fetchone()[0], 0)
                        conn.execute("ALTER TABLE ourisul_channel_order_event ADD CONSTRAINT reject_blocked CHECK (status <> 'BLOCKED')")
                    with self.assertRaises(psycopg.errors.CheckViolation):
                        notices.record_orders('cafe24', [row('PAID', 'A-ROLLBACK'),
                            row('BLOCKED', 'Z-FAIL')], cafe24.database)
                    with cafe24.database() as conn:
                        for table in ('ourisul_order_notice', 'ourisul_channel_order_state',
                                      'ourisul_channel_order_event'):
                            self.assertEqual(conn.execute(f"SELECT count(*) FROM {table} WHERE order_id IN ('A-ROLLBACK', 'Z-FAIL')").fetchone()[0], 0)
                        conn.execute('ALTER TABLE ourisul_channel_order_event DROP CONSTRAINT reject_blocked')
                    barrier = Barrier(2)
                    def record():
                        barrier.wait()
                        return notices.record_orders('cafe24', [row('PAID', 'RACE')], cafe24.database)
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        results = list(pool.map(lambda _: record(), range(2)))
                    self.assertEqual(sorted(results), [0, 1])
                    with cafe24.database() as conn:
                        self.assertEqual(conn.execute("SELECT count(*) FROM ourisul_channel_order_event WHERE order_id = 'RACE'").fetchone()[0], 1)
                    # Opposite batch order still takes row locks in the same order.
                    barrier = Barrier(2)
                    def record_pair(reverse):
                        barrier.wait()
                        ids = ('RACE-A', 'RACE-B')
                        if reverse:
                            ids = tuple(reversed(ids))
                        return notices.record_orders('coupang', [row('PAID', key) for key in ids], cafe24.database)
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        results = list(pool.map(record_pair, (False, True)))
                    self.assertEqual(sorted(results), [0, 2])
                    # Concurrent first initialization cannot put DDL locks in
                    # the same transaction as notice/event writes.
                    with cafe24.database() as conn:
                        conn.execute('DROP TABLE ourisul_channel_order_event, ourisul_channel_order_state')
                    barrier = Barrier(2)
                    def first_poll():
                        barrier.wait()
                        return notices.record_orders('coupang', [row('PAID', 'INIT')], cafe24.database)
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        self.assertEqual(sorted(pool.map(lambda _: first_poll(), range(2))), [0, 1])
                    with cafe24.database() as conn:
                        self.assertEqual(conn.execute("SELECT count(*) FROM ourisul_channel_order_event WHERE order_id = 'INIT'").fetchone()[0], 1)

                def test_payment_auth_csrf_and_disabled_gate(self):
                    self.assertEqual(self.client.get('/admin/payments/test').status_code, 401)
                    self.assertEqual(self.post('/admin/payments/test', data={'csrf': 'bad'}).status_code, 403)
                    with patch.dict(os.environ, {'DIRECT_CHECKOUT_TEST_ENABLED': 'false'}):
                        self.assertEqual(self.get('/admin/payments/test').status_code, 404)
                    with cafe24.database() as conn:
                        self.assertEqual(conn.execute('SELECT count(*) FROM ourisul_test_payments').fetchone()[0], 0)

                def test_synthetic_order_auth_csrf_gate_atomic_and_idempotent(self):
                    path = '/admin/orders/test'
                    self.assertEqual(self.client.get(path).status_code, 401)
                    self.assertEqual(self.post(path, data={'csrf': 'bad'}).status_code, 403)
                    with patch.dict(os.environ, {'SYNTHETIC_ORDER_TEST_ENABLED': 'false'}):
                        self.assertEqual(self.get(path).status_code, 404)
                    self.assertEqual(self.get(path).status_code, 200)
                    with self.client.session_transaction() as sess:
                        csrf = sess['test_order_csrf']
                        expected_id = sess['test_order_id']
                    self.assertEqual(self.post(path, data={'csrf': 'bad'}).status_code, 403)
                    first = self.post(path, data={'csrf': csrf})
                    self.assertEqual(first.status_code, 200)
                    self.assertEqual(first.json, {'order_id': expected_id, 'created': True,
                                                  'notice': 'queued_for_test_sender'})
                    self.assertEqual(self.post(path, data={'csrf': csrf}).json['created'], False)
                    with cafe24.database() as conn:
                        self.assertEqual(conn.execute('SELECT order_id, status, item_count '
                                                      'FROM ourisul_test_orders').fetchall(),
                                         [(expected_id, 'TEST_CREATED', 0)])
                        self.assertEqual(conn.execute('SELECT source, order_id, status, item_count, '
                                                      'attempts, delivered_at FROM ourisul_order_notice').fetchall(),
                                         [('synthetic', expected_id, 'TEST_CREATED', 0, 0, None)])
                        self.assertEqual(conn.execute('SELECT count(*) FROM ourisul_test_payments').fetchone()[0], 0)
                        self.assertEqual(conn.execute('''SELECT status, version FROM ourisul_test_order_state
                            WHERE order_id=%s''', (expected_id,)).fetchone(), ('TEST_CREATED', 0))
                        self.assertEqual(conn.execute('''SELECT version, from_status, to_status FROM
                            ourisul_test_order_event WHERE order_id=%s''', (expected_id,)).fetchall(),
                            [(0, None, 'TEST_CREATED')])
                    sender = Mock(return_value=response())
                    webhook = 'https://hooks.slack.com/services/TEST/TEST/TEST'
                    self.assertEqual(notices.deliver_pending(cafe24.database, webhook, post=sender),
                                     {'delivered': 0, 'failed': 0})
                    sender.assert_not_called()

                def test_synthetic_legacy_posts_reject_unicode_csrf_without_writes(self):
                    path = '/admin/orders/test'
                    self.assertEqual(self.get(path).status_code, 200)
                    with self.client.session_transaction() as sess:
                        csrf = sess['test_order_csrf']
                        order_id = sess['test_order_id']
                    tables = ('ourisul_test_orders', 'ourisul_test_order_item',
                              'ourisul_test_order_state', 'ourisul_test_order_event',
                              'ourisul_order_notice')

                    def saved():
                        with cafe24.database() as conn:
                            return {table: conn.execute(
                                f'SELECT * FROM {table} ORDER BY 1, 2').fetchall()
                                for table in tables}

                    empty = saved()
                    for url in (path, path + '?view=html'):
                        response = self.post(url, data={'csrf': '잘못된 값', 'order_id': order_id})
                        self.assertEqual(response.status_code, 403)
                        self.assertEqual(saved(), empty)

                    created = self.post(path, data={'csrf': csrf, 'order_id': order_id})
                    self.assertEqual(created.status_code, 200)
                    persisted = saved()
                    self.assertNotEqual(persisted, empty)
                    history = f'{path}/{order_id}/history'
                    transition = {'csrf': '잘못된 값', 'status': 'TEST_PREPARED',
                                  'expected_version': '0', 'request_key': 'unicode-csrf'}
                    for url in (history, history + '?view=html'):
                        self.assertEqual(self.post(url, data=transition).status_code, 403)
                        self.assertEqual(saved(), persisted)

                def test_synthetic_order_notice_failure_rolls_back_order(self):
                    with cafe24.database() as conn:
                        conn.execute("ALTER TABLE ourisul_order_notice ADD CONSTRAINT no_synthetic "
                                     "CHECK (source <> 'synthetic')")
                    order_id = 'TEST-' + secrets.token_hex(16)
                    try:
                        with self.assertRaises(psycopg.errors.CheckViolation):
                            test_orders.record_test_order(order_id, scenario={'SYNTHETIC-CHEONGJU': 1})
                        with cafe24.database() as conn:
                            self.assertEqual(conn.execute('SELECT count(*) FROM ourisul_test_orders '
                                                          'WHERE order_id=%s', (order_id,)).fetchone()[0], 0)
                            self.assertEqual(conn.execute('SELECT count(*) FROM ourisul_test_order_item '
                                                          'WHERE order_id=%s', (order_id,)).fetchone()[0], 0)
                            self.assertEqual(conn.execute('SELECT count(*) FROM ourisul_order_notice '
                                                          'WHERE order_id=%s', (order_id,)).fetchone()[0], 0)
                            self.assertEqual(conn.execute('SELECT count(*) FROM ourisul_test_order_state '
                                                          'WHERE order_id=%s', (order_id,)).fetchone()[0], 0)
                            self.assertEqual(conn.execute('SELECT count(*) FROM ourisul_test_order_event '
                                                          'WHERE order_id=%s', (order_id,)).fetchone()[0], 0)
                    finally:
                        with cafe24.database() as conn:
                            conn.execute('ALTER TABLE ourisul_order_notice DROP CONSTRAINT no_synthetic')

                def test_synthetic_exact_replay_repairs_only_missing_notice(self):
                    for scenario in (None, {'SYNTHETIC-CHEONGJU': 2}):
                        order_id = 'TEST-' + secrets.token_hex(16)
                        self.assertTrue(test_orders.record_test_order(order_id, scenario=scenario))
                        with cafe24.database() as conn:
                            original = conn.execute('''SELECT ordered_at FROM ourisul_order_notice
                                WHERE source='synthetic' AND order_id=%s''', (order_id,)).fetchone()[0]
                            conn.execute('''DELETE FROM ourisul_order_notice
                                WHERE source='synthetic' AND order_id=%s''', (order_id,))
                        # A different basket cannot turn a conflict into a repair.
                        different = {'SYNTHETIC-TAKJU': 1} if scenario else {'SYNTHETIC-CHEONGJU': 1}
                        with self.assertRaisesRegex(ValueError, 'scenario conflicts'):
                            test_orders.record_test_order(order_id, scenario=different)
                        with cafe24.database() as conn:
                            self.assertEqual(conn.execute('''SELECT count(*) FROM ourisul_order_notice
                                WHERE source='synthetic' AND order_id=%s''', (order_id,)).fetchone()[0], 0)
                        self.assertFalse(test_orders.record_test_order(order_id, scenario=scenario))
                        with cafe24.database() as conn:
                            self.assertEqual(conn.execute('''SELECT status, ordered_at, item_count, attempts,
                                delivered_at FROM ourisul_order_notice WHERE source='synthetic'
                                AND order_id=%s''', (order_id,)).fetchone(),
                                ('TEST_CREATED', original, 0, 0, None))
                            conn.execute('''UPDATE ourisul_order_notice SET attempts=3,
                                next_attempt_at=now()+interval '1 hour',
                                lease_until=now()+interval '2 hours', delivered_at=now()
                                WHERE source='synthetic' AND order_id=%s''', (order_id,))
                            before = conn.execute('''SELECT * FROM ourisul_order_notice
                                WHERE source='synthetic' AND order_id=%s''', (order_id,)).fetchone()
                        self.assertFalse(test_orders.record_test_order(order_id, scenario=scenario))
                        with cafe24.database() as conn:
                            self.assertEqual(conn.execute('''SELECT * FROM ourisul_order_notice
                                WHERE source='synthetic' AND order_id=%s''', (order_id,)).fetchone(), before)
                            self.assertEqual(conn.execute('''SELECT count(*) FROM ourisul_test_order_event
                                WHERE order_id=%s''', (order_id,)).fetchone()[0], 1)

                def test_synthetic_replay_notice_repair_failure_rolls_back(self):
                    order_id = 'TEST-' + secrets.token_hex(16)
                    self.assertTrue(test_orders.record_test_order(order_id))
                    with cafe24.database() as conn:
                        conn.execute('''DELETE FROM ourisul_order_notice
                            WHERE source='synthetic' AND order_id=%s''', (order_id,))
                        conn.execute("ALTER TABLE ourisul_order_notice ADD CONSTRAINT no_repaired_synthetic "
                                     "CHECK (source <> 'synthetic')")
                        tables = ('ourisul_test_orders', 'ourisul_test_order_item',
                                  'ourisul_order_notice', 'ourisul_test_order_state',
                                  'ourisul_test_order_event')
                        before = {table: conn.execute(f'SELECT * FROM {table} ORDER BY 1, 2').fetchall()
                                  for table in tables}
                    try:
                        with self.assertRaises(psycopg.errors.CheckViolation):
                            test_orders.record_test_order(order_id)
                        with cafe24.database() as conn:
                            after = {table: conn.execute(f'SELECT * FROM {table} ORDER BY 1, 2').fetchall()
                                     for table in tables}
                            self.assertEqual(after, before)
                    finally:
                        with cafe24.database() as conn:
                            conn.execute('ALTER TABLE ourisul_order_notice DROP CONSTRAINT no_repaired_synthetic')

                def test_synthetic_route_replay_repairs_only_after_authorized_post(self):
                    path = '/admin/orders/test'
                    for scenario in (False, True):
                        self.assertEqual(self.get(path + '?view=html').status_code, 200)
                        with self.client.session_transaction() as sess:
                            csrf = sess['test_order_csrf']
                            order_id = sess['test_scenario_order_id' if scenario else 'test_order_id']
                        data = {'csrf': csrf, 'order_id': order_id}
                        if scenario:
                            data.update({'scenario': 'fixed-v1',
                                         'SYNTHETIC-CHEONGJU': '1', 'SYNTHETIC-TAKJU': '0'})
                        self.assertEqual(self.post(path, data=data).status_code, 200)
                        with cafe24.database() as conn:
                            conn.execute('''DELETE FROM ourisul_order_notice
                                WHERE source='synthetic' AND order_id=%s''', (order_id,))

                        def missing():
                            with cafe24.database() as conn:
                                return conn.execute('''SELECT count(*) FROM ourisul_order_notice
                                    WHERE source='synthetic' AND order_id=%s''', (order_id,)).fetchone()[0] == 0

                        self.assertTrue(missing())
                        self.assertEqual(self.get(path + '?view=html').status_code, 200)
                        self.assertEqual(self.get(f'/admin/orders/test/{order_id}/history?view=html').status_code, 200)
                        self.assertTrue(missing())
                        self.assertEqual(self.post(path, data=dict(data, csrf='wrong')).status_code, 403)
                        self.assertEqual(self.client.post(path, data=data, base_url='https://localhost').status_code, 401)
                        with patch.dict(os.environ, {'SYNTHETIC_ORDER_TEST_ENABLED': 'false'}):
                            self.assertEqual(self.post(path, data=data).status_code, 404)
                        self.assertTrue(missing())
                        replay = self.post(path, data=data)
                        self.assertEqual((replay.status_code, replay.json['created']), (200, False))
                        self.assertFalse(missing())

                def test_synthetic_forms_keep_identity_across_tabs_and_reject_foreign_ids(self):
                    path = '/admin/orders/test?view=html'

                    def open_form():
                        page = self.get(path)
                        self.assertEqual(page.status_code, 200)
                        with self.client.session_transaction() as sess:
                            result = (sess['test_order_csrf'], sess['test_order_id'],
                                      sess['test_scenario_order_id'])
                        self.assertIn(f'name="order_id" value="{result[1]}"',
                                      page.get_data(as_text=True))
                        self.assertIn(f'name="order_id" value="{result[2]}"',
                                      page.get_data(as_text=True))
                        return result

                    first = open_form()
                    second = open_form()
                    self.assertEqual(first[0], second[0])
                    self.assertNotEqual(first[1:], second[1:])
                    empty = lambda form: {'csrf': form[0], 'order_id': form[1]}
                    basket = lambda form, qty: {'csrf': form[0], 'order_id': form[2],
                        'scenario': 'fixed-v1', 'SYNTHETIC-CHEONGJU': str(qty),
                        'SYNTHETIC-TAKJU': '0'}
                    self.assertEqual(self.post(path, data=empty(first)).status_code, 303)
                    self.assertEqual(self.post(path, data=empty(second)).status_code, 303)
                    self.assertEqual(self.post(path, data=basket(first, 1)).status_code, 303)
                    self.assertEqual(self.post(path, data=basket(second, 2)).status_code, 303)
                    self.assertEqual(self.post(path, data=empty(first)).status_code, 303)
                    self.assertEqual(self.post(path, data=basket(first, 1)).status_code, 303)
                    self.assertEqual(self.post(path, data=basket(first, 3)).status_code, 409)
                    foreign_client = app.test_client()
                    self.assertEqual(foreign_client.get(path, base_url='https://localhost',
                                                        auth=self.auth).status_code, 200)
                    with foreign_client.session_transaction() as sess:
                        foreign_id = sess['test_order_id']
                    tables = ('ourisul_test_orders', 'ourisul_test_order_item',
                              'ourisul_order_notice', 'ourisul_test_order_state',
                              'ourisul_test_order_event')
                    with cafe24.database() as conn:
                        saved = conn.execute('''SELECT order_id FROM ourisul_test_orders
                            ORDER BY order_id''').fetchall()
                        self.assertEqual(saved, [(value,) for value in sorted(
                            (first[1], first[2], second[1], second[2]))])
                        before = {table: conn.execute(f'SELECT * FROM {table} ORDER BY 1, 2').fetchall()
                                  for table in tables}
                    invalid = [empty(first) | {'order_id': foreign_id},
                               empty(first) | {'order_id': 'TEST-' + 'f' * 32},
                               empty(first) | {'order_id': first[2]},
                               basket(first, 1) | {'order_id': first[1]}]
                    for form in invalid:
                        self.assertEqual(self.post(path, data=form).status_code, 403)
                    self.assertEqual(self.post(path, data=MultiDict(list(empty(first).items()) +
                                    [('order_id', first[1])])).status_code, 400)
                    self.assertEqual(self.post(path, data={'csrf': first[0]}).status_code, 403)
                    self.assertEqual(self.post('/admin/orders/test', data={
                        key: value for key, value in basket(first, 1).items()
                        if key != 'order_id'}).status_code, 403)
                    for _ in range(test_orders.RECENT_FORM_LIMIT + 1):
                        open_form()
                    self.assertEqual(self.post(path, data=empty(first)).status_code, 403)
                    self.assertEqual(self.post(path, data=basket(first, 1)).status_code, 403)
                    with cafe24.database() as conn:
                        after = {table: conn.execute(f'SELECT * FROM {table} ORDER BY 1, 2').fetchall()
                                 for table in tables}
                    self.assertEqual(after, before)

                def test_admin_rehearsal_review_confirm_and_session_receipt(self):
                    base = '/admin/orders/test/rehearsal'
                    tables = ('ourisul_test_orders', 'ourisul_test_order_item',
                              'ourisul_order_notice', 'ourisul_test_order_state',
                              'ourisul_test_order_event')

                    def saved():
                        with cafe24.database() as conn:
                            return {table: conn.execute(f'SELECT * FROM {table} ORDER BY 1, 2').fetchall()
                                    for table in tables}

                    def recovery(response, status):
                        self.assertEqual(response.status_code, status)
                        body = response.get_data(as_text=True)
                        self.assertIn('새 가상 주문 연습 시작하기', body)
                        self.assertIn('합성 주문 ID 조회하기', body)
                        self.assertIn('저장 여부를 이 화면만으로 판단하지 마세요', body)
                        self.assertIn('href="/admin/orders/test/rehearsal"', body)
                        self.assertIn('href="/admin/orders/test?view=html"', body)
                        self.assertNotIn('같은 가상 기록 요청 다시 시도', body)
                        self.assertEqual(response.headers['Cache-Control'], 'no-store')
                        self.assertEqual(response.headers['Referrer-Policy'], 'no-referrer')
                        self.assertIn('text/html', response.content_type)
                        return body

                    self.assertEqual(self.client.get(base).status_code, 401)
                    with patch.dict(os.environ, {'SYNTHETIC_ORDER_TEST_ENABLED': 'false'}):
                        self.assertEqual(self.get(base).status_code, 404)
                    before = saved()
                    page = self.get(base)
                    self.assertEqual(page.status_code, 200)
                    self.assertIn('가상 주문 연습', page.get_data(as_text=True))
                    with self.client.session_transaction() as sess:
                        csrf = sess['test_order_csrf']
                        order_id = sess['test_rehearsal_ids'][-1]
                    self.assertEqual(saved(), before)
                    basket = {'csrf': csrf, 'order_id': order_id, 'scenario': 'fixed-v1',
                              'SYNTHETIC-CHEONGJU': '2', 'SYNTHETIC-TAKJU': '1'}
                    confirm = {'csrf': csrf, 'order_id': order_id}
                    recovery(self.post(base + '/confirm', data=confirm), 403)
                    self.assertEqual(self.client.post(base + '/review', data=basket,
                                                     base_url='https://localhost').status_code, 401)
                    self.assertEqual(self.client.post(base + '/confirm', data=confirm,
                                                     base_url='https://localhost').status_code, 401)
                    with patch.dict(os.environ, {'SYNTHETIC_ORDER_TEST_ENABLED': 'false'}):
                        self.assertEqual(self.post(base + '/review', data=basket).status_code, 404)
                        self.assertEqual(self.post(base + '/confirm', data=confirm).status_code, 404)
                    for invalid, status in (
                            ({**basket, 'csrf': 'wrong'}, 403),
                            ({**basket, 'csrf': '잘못된 값'}, 403),
                            ({**basket, 'order_id': 'TEST-' + 'f' * 32}, 403),
                            ({**basket, 'SYNTHETIC-CHEONGJU': '11'}, 400),
                            ({**basket, 'extra': 'x'}, 400),
                            (MultiDict(list(basket.items()) + [('SYNTHETIC-TAKJU', '1')]), 400)):
                        recovery(self.post(base + '/review', data=invalid), status)
                    self.assertEqual(saved(), before)
                    review = self.post(base + '/review', data=basket)
                    self.assertEqual(review.status_code, 200)
                    self.assertIn('가상 청주 · 2개', review.get_data(as_text=True))
                    same_review = self.post(base + '/review', data=basket)
                    self.assertEqual(same_review.status_code, 200)
                    self.assertIn('가상 청주 · 2개', same_review.get_data(as_text=True))
                    changed_review = self.post(base + '/review', data={**basket,
                                               'SYNTHETIC-CHEONGJU': '3'})
                    self.assertIn('앞서 확인한 수량과 다른 요청', recovery(changed_review, 409))
                    self.assertEqual(saved(), before)
                    receipt = f'{base}/{order_id}/receipt'
                    recovery(self.get(receipt), 404)
                    recovery(self.post(base + '/confirm', data={**confirm,
                             'SYNTHETIC-CHEONGJU': '9'}), 400)
                    recovery(self.post(base + '/confirm', data=MultiDict(list(confirm.items()) +
                             [('order_id', order_id)])), 400)
                    recovery(self.post(base + '/confirm', data={**confirm,
                             'csrf': 'wrong'}), 403)
                    recovery(self.post(base + '/confirm', data={**confirm,
                             'csrf': '잘못된 값'}), 403)
                    self.assertEqual(saved(), before)
                    result = self.post(base + '/confirm', data=confirm)
                    self.assertEqual((result.status_code, result.location), (303, receipt))
                    persisted = saved()
                    self.assertNotEqual(persisted, before)
                    reviewed_again = self.post(base + '/review', data=basket)
                    self.assertEqual(reviewed_again.status_code, 200)
                    self.assertIn('이 확인 단계에서는 기록하지 않습니다',
                                  reviewed_again.get_data(as_text=True))
                    self.assertNotIn('아직 저장되지 않았습니다',
                                     reviewed_again.get_data(as_text=True))
                    self.assertEqual(saved(), persisted)
                    self.assertEqual(self.post(base + '/confirm', data=confirm).status_code, 303)
                    self.assertEqual(saved(), persisted)
                    with self.client.session_transaction() as sess:
                        sess['test_rehearsal_drafts'] = {
                            **sess['test_rehearsal_drafts'], order_id: {'SYNTHETIC-CHEONGJU': 3}}
                    recovery(self.post(base + '/confirm', data=confirm), 409)
                    recovery(self.get(receipt), 409)
                    self.assertEqual(saved(), persisted)
                    with self.client.session_transaction() as sess:
                        sess['test_rehearsal_drafts'] = {
                            **sess['test_rehearsal_drafts'], order_id: {
                                'SYNTHETIC-CHEONGJU': 2, 'SYNTHETIC-TAKJU': 1}}
                    display = self.get(receipt)
                    self.assertEqual(display.status_code, 200)
                    with patch.object(test_orders, 'order_snapshot', side_effect=ValueError(
                            'Synthetic item table not initialized')):
                        recovery(self.get(receipt), 503)
                    self.assertEqual(saved(), persisted)
                    self.assertIn('가상 탁주 · 1개', display.get_data(as_text=True))
                    self.assertIn('실제 주문·결제·발송이 아닙니다', display.get_data(as_text=True))
                    self.assertIn(f'/admin/orders/test/{order_id}/history?view=html',
                                  display.get_data(as_text=True))
                    self.assertEqual(display.headers['Cache-Control'], 'no-store')
                    self.assertEqual(saved(), persisted)
                    self.assertEqual(self.client.get(receipt).status_code, 401)
                    foreign = app.test_client()
                    recovery(foreign.get(receipt, base_url='https://localhost',
                                         auth=self.auth), 404)
                    with patch.dict(os.environ, {'SYNTHETIC_ORDER_TEST_ENABLED': 'false'}):
                        self.assertEqual(self.get(receipt).status_code, 404)

                    ids = [order_id]
                    for _ in range(test_orders.REHEARSAL_LIMIT):
                        self.assertEqual(self.get(base).status_code, 200)
                        with self.client.session_transaction() as sess:
                            ids.append(sess['test_rehearsal_ids'][-1])
                    with self.client.session_transaction() as sess:
                        self.assertEqual(sess['test_rehearsal_ids'], ids[1:])
                        self.assertEqual(set(sess['test_rehearsal_drafts']), set(ids[1:]))
                    recovery(self.get(receipt), 404)
                    recovery(self.post(base + '/confirm', data=confirm), 403)
                    self.assertEqual(saved(), persisted)

                def test_rehearsal_confirmation_db_failure_preserves_exact_retry(self):
                    base = '/admin/orders/test/rehearsal'
                    tables = ('ourisul_test_orders', 'ourisul_test_order_item',
                              'ourisul_order_notice', 'ourisul_test_order_state',
                              'ourisul_test_order_event')

                    def saved():
                        with cafe24.database() as conn:
                            return {table: conn.execute(f'SELECT * FROM {table} ORDER BY 1, 2').fetchall()
                                    for table in tables}

                    self.assertEqual(self.get(base).status_code, 200)
                    with self.client.session_transaction() as sess:
                        csrf = sess['test_order_csrf']
                        order_id = sess['test_rehearsal_ids'][-1]
                    basket = {'csrf': csrf, 'order_id': order_id, 'scenario': 'fixed-v1',
                              'SYNTHETIC-CHEONGJU': '2', 'SYNTHETIC-TAKJU': '1'}
                    confirm = {'csrf': csrf, 'order_id': order_id}
                    self.assertEqual(self.post(base + '/review', data=basket).status_code, 200)
                    before = saved()
                    with patch.object(test_orders, 'record_test_order',
                                      side_effect=psycopg.OperationalError('database unavailable')):
                        unavailable = self.post(base + '/confirm', data=confirm)
                    self.assertEqual(unavailable.status_code, 503)
                    body = unavailable.get_data(as_text=True)
                    self.assertIn(order_id, body)
                    self.assertIn('저장 여부를 ID 조회로 확인', body)
                    self.assertIn(f'/admin/orders/test/{order_id}/history?view=html', body)
                    self.assertIn('같은 가상 기록 요청 다시 시도', body)
                    self.assertIn(f'name="order_id" value="{order_id}"', body)
                    self.assertIn(f'name="csrf" value="{csrf}"', body)
                    self.assertNotIn('가상 기록 확인</h1>', body)
                    self.assertEqual(unavailable.headers['Cache-Control'], 'no-store')
                    self.assertEqual(saved(), before)
                    self.assertEqual(self.post(base + '/confirm', data=confirm).status_code, 303)
                    persisted = saved()
                    self.assertNotEqual(persisted, before)

                    self.assertEqual(self.get(base).status_code, 200)
                    with self.client.session_transaction() as sess:
                        second_id = sess['test_rehearsal_ids'][-1]
                    second_basket = {**basket, 'order_id': second_id}
                    second_confirm = {**confirm, 'order_id': second_id}
                    self.assertEqual(self.post(base + '/review', data=second_basket).status_code, 200)

                    original_record = test_orders.record_test_order

                    def committed_then_disconnected(*args, **kwargs):
                        original_record(*args, **kwargs)
                        raise psycopg.OperationalError('connection lost after commit')

                    with patch.object(test_orders, 'record_test_order',
                                      side_effect=committed_then_disconnected):
                        uncertain = self.post(base + '/confirm', data=second_confirm)
                    self.assertEqual(uncertain.status_code, 503)
                    self.assertIn(second_id, uncertain.get_data(as_text=True))
                    self.assertIn('같은 가상 기록 요청 다시 시도', uncertain.get_data(as_text=True))
                    committed = saved()
                    self.assertNotEqual(committed, persisted)
                    replay = self.post(base + '/confirm', data=second_confirm)
                    self.assertEqual(replay.status_code, 303)
                    self.assertEqual(saved(), committed)
                    self.assertEqual(self.get(f'{base}/{second_id}/receipt').status_code, 200)

                def test_synthetic_scenario_persists_atomically_and_replays_exact_payload(self):
                    path = '/admin/orders/test?view=html'
                    self.assertEqual(self.client.get(path).status_code, 401)
                    with patch.dict(os.environ, {'SYNTHETIC_ORDER_TEST_ENABLED': 'false'}):
                        self.assertEqual(self.get(path).status_code, 404)
                    form = self.get(path)
                    self.assertIn('SYNTHETIC-CHEONGJU', form.get_data(as_text=True))
                    with self.client.session_transaction() as sess:
                        csrf = sess['test_order_csrf']
                        scenario_id = sess['test_scenario_order_id']
                        legacy_id = sess['test_order_id']
                    data = {'csrf': csrf, 'order_id': scenario_id, 'scenario': 'fixed-v1',
                            'SYNTHETIC-CHEONGJU': '2', 'SYNTHETIC-TAKJU': '1'}
                    self.assertEqual(self.post(path, data=dict(data, csrf='bad')).status_code, 403)
                    for bad in (dict(data, **{'SYNTHETIC-TAKJU': '11'}),
                                dict(data, **{'SYNTHETIC-TAKJU': '-1'}),
                                dict(data, **{'SYNTHETIC-TAKJU': '0', 'SYNTHETIC-CHEONGJU': '0'}),
                                dict(data, extra='bad'),
                                {key: value for key, value in data.items() if key != 'SYNTHETIC-TAKJU'}):
                        self.assertEqual(self.post(path, data=bad).status_code, 400)
                    duplicate = MultiDict(list(data.items()) + [('SYNTHETIC-CHEONGJU', '2')])
                    self.assertEqual(self.post(path, data=duplicate).status_code, 400)
                    self.assertEqual(self.post(path, data=MultiDict(list(data.items()) +
                                    [('csrf', csrf)])).status_code, 400)
                    with cafe24.database() as conn:
                        self.assertEqual(conn.execute('SELECT count(*) FROM ourisul_test_orders').fetchone()[0], 0)
                    created = self.post(path, data=data)
                    self.assertEqual((created.status_code, created.headers['Location']),
                                     (303, f'/admin/orders/test/{scenario_id}/history?view=html'))
                    self.assertEqual(self.post(path, data=data).status_code, 303)
                    tables = ('ourisul_test_orders', 'ourisul_test_order_item',
                              'ourisul_order_notice', 'ourisul_test_order_state',
                              'ourisul_test_order_event')
                    with cafe24.database() as conn:
                        before_conflict = {table: conn.execute(
                            f'SELECT * FROM {table} ORDER BY 1, 2').fetchall()
                            for table in tables}
                    changed = dict(data, **{'SYNTHETIC-CHEONGJU': '3'})
                    conflict = self.post(path, data=changed)
                    self.assertEqual((conflict.status_code, conflict.mimetype), (409, 'text/html'))
                    self.assertIn(f'/admin/orders/test/{scenario_id}/history?view=html',
                                  conflict.get_data(as_text=True))
                    self.assertIn('href="/admin/orders/test?view=html"',
                                  conflict.get_data(as_text=True))
                    self.assertIn('새 합성 주문 시작하기', conflict.get_data(as_text=True))
                    default_conflict = self.post('/admin/orders/test', data=changed)
                    self.assertEqual((default_conflict.status_code, default_conflict.mimetype),
                                     (409, 'text/html'))
                    self.assertNotIn('새 합성 주문 시작하기',
                                     default_conflict.get_data(as_text=True))
                    with cafe24.database() as conn:
                        after_conflict = {table: conn.execute(
                            f'SELECT * FROM {table} ORDER BY 1, 2').fetchall()
                            for table in tables}
                    self.assertEqual(after_conflict, before_conflict)
                    with cafe24.database() as conn:
                        self.assertEqual(conn.execute('SELECT order_id, status, item_count FROM ourisul_test_orders').fetchall(),
                                         [(scenario_id, 'TEST_CREATED', 0)])
                        self.assertEqual(conn.execute('SELECT item_id, item_label, quantity FROM ourisul_test_order_item '
                                                      'ORDER BY item_id').fetchall(),
                                         [('SYNTHETIC-CHEONGJU', '가상 청주', 2),
                                          ('SYNTHETIC-TAKJU', '가상 탁주', 1)])
                        self.assertEqual(conn.execute('SELECT order_id, item_count FROM ourisul_order_notice').fetchall(),
                                         [(scenario_id, 0)])
                        self.assertEqual(conn.execute('SELECT count(*) FROM ourisul_test_order_state').fetchone()[0], 1)
                        self.assertEqual(conn.execute('SELECT count(*) FROM ourisul_test_order_event').fetchone()[0], 1)
                    history = self.get(created.headers['Location'])
                    self.assertIn('가상 청주', history.get_data(as_text=True))
                    self.assertIn('가상 탁주', history.get_data(as_text=True))
                    self.assertNotIn('가상 청주', self.get('/').get_data(as_text=True))
                    with cafe24.database() as conn:
                        before = {table: conn.execute(f'SELECT * FROM {table} ORDER BY 1, 2').fetchall()
                                  for table in tables}
                    self.get(created.headers['Location'])
                    with cafe24.database() as conn:
                        after = {table: conn.execute(f'SELECT * FROM {table} ORDER BY 1, 2').fetchall()
                                 for table in tables}
                        self.assertEqual(after, before)
                        self.assertEqual(conn.execute('SELECT count(*) FROM ourisul_test_orders '
                                                      'WHERE order_id=%s', (legacy_id,)).fetchone()[0], 0)
                    history_path = f'/admin/orders/test/{scenario_id}/history'
                    for expected, version in (('TEST_PREPARED', 0), ('TEST_SHIPPED', 1),
                                              ('TEST_DELIVERED', 2)):
                        advanced = self.post(history_path, data={'csrf': csrf, 'status': expected,
                            'expected_version': str(version), 'request_key': f'scenario-{version}'})
                        self.assertEqual(advanced.status_code, 200)
                    self.assertIn('TEST_DELIVERED', self.get(created.headers['Location']).get_data(as_text=True))
                    with cafe24.database() as conn:
                        self.assertEqual(conn.execute('SELECT item_id, quantity FROM ourisul_test_order_item '
                                                      'ORDER BY item_id').fetchall(),
                                         [('SYNTHETIC-CHEONGJU', 2), ('SYNTHETIC-TAKJU', 1)])
                        self.assertEqual(conn.execute('SELECT count(*) FROM ourisul_test_order_event '
                                                      'WHERE order_id=%s', (scenario_id,)).fetchone()[0], 4)
                        self.assertEqual(conn.execute('SELECT item_count FROM ourisul_order_notice '
                                                      'WHERE order_id=%s', (scenario_id,)).fetchone()[0], 0)
                        conn.execute('DROP TABLE ourisul_test_order_item')
                    self.assertEqual(self.get(created.headers['Location']).status_code, 503)

                def test_synthetic_basket_rehearsal_from_form_through_retry_and_snapshot(self):
                    form_path = '/admin/orders/test?view=html'
                    self.assertEqual(self.get(form_path).status_code, 200)
                    with self.client.session_transaction() as sess:
                        csrf = sess['test_order_csrf']
                        order_id = sess['test_scenario_order_id']
                    basket = {'csrf': csrf, 'order_id': order_id, 'scenario': 'fixed-v1',
                              'SYNTHETIC-CHEONGJU': '2', 'SYNTHETIC-TAKJU': '1'}
                    created = self.post(form_path, data=basket)
                    self.assertEqual(created.status_code, 303)
                    snapshot_path = f'/admin/orders/test/{order_id}/history?view=snapshot'
                    initial = self.get(snapshot_path).json
                    self.assertEqual((initial['is_test'], initial['source'], initial['status'],
                                      initial['version']), (True, 'synthetic', 'TEST_CREATED', 0))
                    self.assertEqual(initial['items'], [
                        {'id': 'SYNTHETIC-CHEONGJU', 'name': '가상 청주', 'quantity': 2},
                        {'id': 'SYNTHETIC-TAKJU', 'name': '가상 탁주', 'quantity': 1}])
                    self.assertEqual((initial['notice']['state'], initial['notice']['attempts']),
                                     ('ready', 0))
                    real_id = 'VERIFY-OTHER-ORDER'
                    self.assertEqual(notices.record_orders('cafe24', [
                        {'order_id': real_id, 'status': 'N10',
                         'ordered_at': '2026-10-15T00:00:00Z', 'item_count': 1}],
                        cafe24.database), 1)
                    with cafe24.database() as conn:
                        real_before = conn.execute('''SELECT * FROM ourisul_order_notice
                            WHERE source='cafe24' AND order_id=%s''', (real_id,)).fetchone()
                    webhook = 'https://hooks.slack.com/services/TEST/TEST/SYNTHETIC'
                    fake_post = Mock(side_effect=[requests.Timeout(), response()])
                    actual_sender = notices.deliver_synthetic_pending

                    def fake_network_sender(connect, selected_id):
                        return actual_sender(connect, selected_id, post=fake_post)

                    def run_sender():
                        # CLI checks a distinct production identity; the Flask app
                        # keeps its isolated DATABASE_URL outside this narrow call.
                        with patch.dict(os.environ, {
                                'DATABASE_URL': 'postgresql://dummy@localhost/production'}):
                            return send_synthetic_orders.run(['--send', order_id])

                    with patch.dict(os.environ, {
                            'VERIFY_DATABASE_URL': isolated_dsn,
                            'SYNTHETIC_ORDER_NOTIFICATIONS_ENABLED': 'true',
                            'SLACK_TEST_ORDER_WEBHOOK_URL': webhook,
                            'SLACK_ORDER_WEBHOOK_URL':
                                'https://hooks.slack.com/services/TEST/TEST/REAL'}), \
                            patch.object(notices, 'deliver_synthetic_pending',
                                         side_effect=fake_network_sender):
                        self.assertEqual(run_sender(),
                                         {'delivered': 0, 'failed': 1})
                        deferred = self.get(snapshot_path).json
                        self.assertEqual((deferred['notice']['state'],
                                          deferred['notice']['attempts']), ('deferred', 1))
                        self.assertIn('retry_at', deferred['notice'])
                        self.assertEqual(run_sender(),
                                         {'delivered': 0, 'failed': 0})
                        self.assertEqual(fake_post.call_count, 1)
                        with cafe24.database() as conn:
                            conn.execute('''UPDATE ourisul_order_notice
                                SET next_attempt_at=now()-interval '1 second'
                                WHERE source='synthetic' AND order_id=%s''', (order_id,))
                        self.assertEqual(run_sender(),
                                         {'delivered': 1, 'failed': 0})
                        self.assertEqual(run_sender(),
                                         {'delivered': 0, 'failed': 0})
                    self.assertEqual(fake_post.call_count, 2)
                    for call in fake_post.call_args_list:
                        self.assertEqual(call.args, (webhook,))
                        self.assertEqual(call.kwargs['json'],
                                         {'text': f'[테스트·미운영] {order_id}'})
                    delivered = self.get(snapshot_path).json
                    self.assertEqual((delivered['notice']['state'],
                                      delivered['notice']['attempts']), ('delivered', 2))
                    self.assertIn('delivered_at', delivered['notice'])
                    tables = ('ourisul_test_orders', 'ourisul_test_order_item',
                              'ourisul_order_notice', 'ourisul_test_order_state',
                              'ourisul_test_order_event')
                    with cafe24.database() as conn:
                        before_replay = {table: conn.execute(
                            f'SELECT * FROM {table} ORDER BY 1, 2').fetchall()
                            for table in tables}
                    self.assertEqual(self.post(form_path, data=basket).status_code, 303)
                    self.assertEqual(self.get(snapshot_path).json['notice'], delivered['notice'])
                    with cafe24.database() as conn:
                        after_replay = {table: conn.execute(
                            f'SELECT * FROM {table} ORDER BY 1, 2').fetchall()
                            for table in tables}
                    self.assertEqual(after_replay, before_replay)
                    history_path = f'/admin/orders/test/{order_id}/history'
                    for version, status in enumerate(('TEST_PREPARED', 'TEST_SHIPPED',
                                                      'TEST_DELIVERED')):
                        payload = {'csrf': csrf, 'status': status,
                                   'expected_version': str(version),
                                   'request_key': f'e2e-{version}'}
                        advanced = self.post(history_path, data=payload)
                        self.assertEqual(advanced.json,
                                         {'status': status, 'version': version + 1,
                                          'created': True})
                        self.assertEqual(self.post(history_path, data=payload).json,
                                         {'status': status, 'version': version + 1,
                                          'created': False})
                    with cafe24.database() as conn:
                        real_after = conn.execute('''SELECT * FROM ourisul_order_notice
                            WHERE source='cafe24' AND order_id=%s''', (real_id,)).fetchone()
                        before_read = {table: conn.execute(
                            f'SELECT * FROM {table} ORDER BY 1, 2').fetchall()
                            for table in tables}
                    self.assertEqual(real_after, real_before)
                    final = self.get(snapshot_path).json
                    self.assertEqual((final['status'], final['version']), ('TEST_DELIVERED', 3))
                    self.assertEqual([event['to_status'] for event in final['events']],
                                     ['TEST_CREATED', 'TEST_PREPARED', 'TEST_SHIPPED',
                                      'TEST_DELIVERED'])
                    self.assertEqual(final['items'], initial['items'])
                    self.assertEqual(final['notice'], delivered['notice'])
                    with cafe24.database() as conn:
                        after_read = {table: conn.execute(
                            f'SELECT * FROM {table} ORDER BY 1, 2').fetchall()
                            for table in tables}
                    self.assertEqual(after_read, before_read)

                def test_synthetic_scenario_item_failure_rolls_back_everything(self):
                    self.assertEqual(self.get('/admin/orders/test?view=html').status_code, 200)
                    with self.client.session_transaction() as sess:
                        csrf, order_id = sess['test_order_csrf'], sess['test_scenario_order_id']
                    with cafe24.database() as conn:
                        conn.execute("ALTER TABLE ourisul_test_order_item ADD CONSTRAINT reject_scenario "
                                     "CHECK (item_id <> 'SYNTHETIC-CHEONGJU')")
                    try:
                        direct_id = 'TEST-' + secrets.token_hex(16)
                        with self.assertRaises(psycopg.errors.CheckViolation):
                            test_orders.record_test_order(
                                direct_id, scenario={'SYNTHETIC-CHEONGJU': 1})
                        failed = self.post('/admin/orders/test?view=html', data={
                            'csrf': csrf, 'order_id': order_id, 'scenario': 'fixed-v1',
                            'SYNTHETIC-CHEONGJU': '1', 'SYNTHETIC-TAKJU': '0'})
                        self.assertEqual(failed.status_code, 502)
                        with cafe24.database() as conn:
                            for table in ('ourisul_test_orders', 'ourisul_test_order_item',
                                          'ourisul_order_notice', 'ourisul_test_order_state',
                                          'ourisul_test_order_event'):
                                for checked_id in (direct_id, order_id):
                                    self.assertEqual(conn.execute(f'SELECT count(*) FROM {table} '
                                                                  'WHERE order_id=%s', (checked_id,)).fetchone()[0], 0)
                    finally:
                        with cafe24.database() as conn:
                            conn.execute('ALTER TABLE ourisul_test_order_item DROP CONSTRAINT reject_scenario')

                def test_synthetic_fulfillment_auth_gate_history_and_idempotency(self):
                    self.assertEqual(self.get('/admin/orders/test').status_code, 200)
                    with self.client.session_transaction() as sess:
                        order_id, csrf = sess['test_order_id'], sess['test_order_csrf']
                    self.assertTrue(test_orders.record_test_order(order_id))
                    path = f'/admin/orders/test/{order_id}/history'
                    self.assertEqual(self.client.get(path).status_code, 401)
                    self.assertEqual(self.client.post(path, data={}).status_code, 401)
                    with patch.dict(os.environ, {'SYNTHETIC_ORDER_TEST_ENABLED': 'false'}):
                        self.assertEqual(self.get(path).status_code, 404)
                        self.assertEqual(self.post(path, data={'csrf': csrf}).status_code, 404)
                    self.assertEqual(self.post(path, data={'csrf': 'bad'}).status_code, 403)
                    original = self.get(path)
                    self.assertEqual(original.status_code, 200)
                    self.assertEqual(original.json['status'], 'TEST_CREATED')
                    self.assertEqual(len(original.json['events']), 1)
                    with cafe24.database() as conn:
                        self.assertEqual(conn.execute('SELECT count(*) FROM ourisul_test_order_event').fetchone()[0], 1)
                    data = {'csrf': csrf, 'status': 'TEST_PREPARED',
                            'expected_version': '0', 'request_key': 'prepare-once'}
                    self.assertEqual(self.post(path, data=data).json,
                                     {'status': 'TEST_PREPARED', 'version': 1, 'created': True})
                    self.assertEqual(self.post(path, data=data).json,
                                     {'status': 'TEST_PREPARED', 'version': 1, 'created': False})
                    self.assertEqual(self.post(path, data=dict(data, status='TEST_SHIPPED')).status_code, 409)
                    self.assertEqual(self.post(path, data=dict(data, request_key='stale')).status_code, 409)
                    self.assertEqual(self.post(path, data=dict(data, status='TEST_DELIVERED',
                                                               expected_version='1', request_key='skip')).status_code, 409)
                    self.assertEqual(self.post(path, data=dict(data, status='TEST_SHIPPED',
                                                               expected_version='1', request_key='ship-once')).status_code, 200)
                    self.assertEqual(self.post(path, data=dict(data, status='TEST_DELIVERED',
                                                               expected_version='2', request_key='deliver-once')).status_code, 200)
                    self.assertEqual(self.post(path, data=data).json,
                                     {'status': 'TEST_PREPARED', 'version': 1, 'created': False})
                    final = self.get(path).json
                    self.assertEqual((final['status'], final['version']), ('TEST_DELIVERED', 3))
                    self.assertEqual([event['to_status'] for event in final['events']],
                                     ['TEST_CREATED', 'TEST_PREPARED', 'TEST_SHIPPED', 'TEST_DELIVERED'])
                    with cafe24.database() as conn:
                        self.assertEqual(conn.execute('SELECT count(*) FROM ourisul_test_order_event').fetchone()[0], 4)
                        self.assertEqual(conn.execute('''SELECT count(*) FROM ourisul_order_notice
                            WHERE source='synthetic' AND order_id=%s''', (order_id,)).fetchone()[0], 1)

                def test_admin_rehearsal_markup_has_lookup_help_and_narrow_text_wrap(self):
                    class Tags(HTMLParser):
                        def __init__(self):
                            super().__init__()
                            self.found = []
                            self.words = []

                        def handle_starttag(self, tag, attrs):
                            self.found.append((tag, dict(attrs)))

                        def handle_data(self, data):
                            self.words.append(data)

                    def inspect(page):
                        self.assertEqual(page.status_code, 200)
                        html = page.get_data(as_text=True)
                        parsed = Tags()
                        parsed.feed(html)
                        self.assertIn(('html', {'lang': 'ko'}), parsed.found)
                        self.assertTrue(any(tag == 'meta' and attrs.get('name') == 'viewport'
                                            for tag, attrs in parsed.found))
                        self.assertEqual(sum(tag == 'main' for tag, _ in parsed.found), 1)
                        self.assertEqual(sum(tag == 'h1' for tag, _ in parsed.found), 1)
                        # Long TEST IDs and fixture IDs are visible in paragraphs and list items.
                        self.assertIn('p,li{overflow-wrap:anywhere}', html)
                        self.assertEqual(page.headers['Cache-Control'], 'no-store')
                        self.assertEqual(page.headers['Referrer-Policy'], 'no-referrer')
                        return parsed

                    form = inspect(self.get('/admin/orders/test?view=html'))
                    elements = form.found
                    lookup = next(attrs for tag, attrs in elements
                                  if tag == 'input' and attrs.get('id') == 'order_id')
                    self.assertEqual(lookup['aria-describedby'], 'order-id-help')
                    self.assertTrue(any(tag == 'label' and attrs.get('for') == 'order_id'
                                        for tag, attrs in elements))
                    self.assertTrue(any(tag == 'p' and attrs.get('id') == lookup['aria-describedby']
                                        for tag, attrs in elements))
                    self.assertIn('37자 ID를 입력하세요', ''.join(form.words))
                    self.assertEqual(lookup['pattern'], 'TEST-[0-9a-f]{32}')

                    def quantity_help(parsed):
                        self.assertTrue(any(tag == 'p' and attrs.get('id') == 'quantity-help'
                                            for tag, attrs in parsed.found))
                        self.assertIn('적어도 한 품목은 1개 이상 선택하세요', ''.join(parsed.words))
                        inputs = [attrs for tag, attrs in parsed.found
                                  if tag == 'input' and attrs.get('type') == 'number']
                        self.assertEqual({attrs['name'] for attrs in inputs},
                                         {'SYNTHETIC-CHEONGJU', 'SYNTHETIC-TAKJU'})
                        for attrs in inputs:
                            self.assertEqual((attrs['min'], attrs['max'], attrs['step'],
                                              attrs['aria-describedby']), ('0', '10', '1', 'quantity-help'))

                    quantity_help(form)

                    with self.client.session_transaction() as sess:
                        order_id = sess['test_order_id']
                    self.assertTrue(test_orders.record_test_order(order_id))
                    inspect(self.get(f'/admin/orders/test/{order_id}/history?view=html'))
                    quantity_help(inspect(self.get('/admin/orders/test/rehearsal')))

                def test_recent_synthetic_orders_are_bounded_authorized_and_read_only(self):
                    from html import unescape
                    path = '/admin/orders/test/recent'
                    self.assertEqual(self.client.get(path).status_code, 401)
                    with patch.dict(os.environ, {'SYNTHETIC_ORDER_TEST_ENABLED': 'false'}):
                        self.assertEqual(self.get(path).status_code, 404)
                    empty = self.get(path)
                    self.assertEqual(empty.status_code, 200)
                    self.assertIn('표시할 합성 주문이 없습니다', empty.get_data(as_text=True))
                    ids = ['TEST-' + f'{index:032x}' for index in range(1, 23)]
                    for index, order_id in enumerate(ids):
                        self.assertTrue(test_orders.record_test_order(order_id))
                        with cafe24.database() as conn:
                            conn.execute('''UPDATE ourisul_test_orders SET created_at =
                                TIMESTAMPTZ '2026-01-01 00:00:00+00' + (%s * interval '1 minute')
                                WHERE order_id = %s''', (index, order_id))
                    fulfillment.transition(ids[-1], 'TEST_PREPARED', 0, 'recent-list-step')
                    excluded = ids[-2]
                    with cafe24.database() as conn:
                        conn.execute('DELETE FROM ourisul_order_notice WHERE source = %s AND order_id = %s',
                                     ('synthetic', excluded))
                        conn.execute('''INSERT INTO ourisul_order_notice
                            (source, order_id, status, ordered_at, item_count)
                            VALUES ('cafe24', %s, 'TEST_CREATED', '2026-01-01', 0)''', (excluded,))
                    tables = ('ourisul_test_orders', 'ourisul_test_order_state',
                              'ourisul_test_order_event', 'ourisul_order_notice')
                    with cafe24.database() as conn:
                        before = {table: conn.execute('SELECT * FROM ' + table + ' ORDER BY 1, 2').fetchall()
                                  for table in tables}
                    rows = test_orders.recent_synthetic_orders()
                    self.assertEqual(len(rows), 20)
                    self.assertEqual(rows[0]['order_id'], ids[-1])
                    self.assertEqual(rows[0]['status'], 'TEST_PREPARED')
                    self.assertNotIn(excluded, [row['order_id'] for row in rows])
                    self.assertNotIn(ids[0], [row['order_id'] for row in rows])
                    created_rows = test_orders.recent_synthetic_orders('TEST_CREATED')
                    self.assertEqual(len(created_rows), 20)
                    self.assertEqual(created_rows[0]['order_id'], ids[-3])
                    self.assertEqual(created_rows[-1]['order_id'], ids[0])
                    self.assertEqual([row['status'] for row in created_rows],
                                     ['TEST_CREATED'] * 20)
                    self.assertEqual([row['order_id'] for row in
                                      test_orders.recent_synthetic_orders('TEST_PREPARED')],
                                     [ids[-1]])
                    with self.assertRaises(ValueError):
                        test_orders.recent_synthetic_orders('TEST_CREATED\' OR true --')
                    page = self.get(path)
                    html = page.get_data(as_text=True)
                    self.assertEqual(page.status_code, 200)
                    self.assertEqual(page.headers['Cache-Control'], 'no-store')
                    self.assertEqual(page.headers['Referrer-Policy'], 'no-referrer')
                    self.assertIn('name="viewport"', html)
                    self.assertIn('noindex,nofollow', html)
                    self.assertEqual(html.count('기록 보기</a>'), 20)
                    self.assertIn(f'/admin/orders/test/{ids[-1]}/history?view=html', html)
                    self.assertNotIn(excluded, html)
                    self.assertIn('TEST_PREPARED', html)
                    self.assertIn('+09:00', html)
                    self.assertIn('<label for="recent-status">현재 가상 상태</label>', html)
                    self.assertIn('<select id="recent-status" name="status">', html)
                    filtered = self.get(path + '?status=TEST_CREATED')
                    filtered_html = filtered.get_data(as_text=True)
                    self.assertEqual(filtered.status_code, 200)
                    self.assertEqual(filtered_html.count('기록 보기</a>'), 20)
                    self.assertNotIn(ids[-1], filtered_html)
                    self.assertIn(ids[0], filtered_html)
                    self.assertIn('value="TEST_CREATED" selected', filtered_html)
                    self.assertIn('href="/admin/orders/test/recent?status=TEST_CREATED"',
                                  filtered_html)
                    filtered_history = re.search(
                        rf'href="([^"]+)"[^>]*>{ids[-3]} 기록 보기</a>', filtered_html)
                    self.assertIsNotNone(filtered_history)
                    filtered_history_url = unescape(filtered_history.group(1))
                    self.assertIn('recent_status=TEST_CREATED', filtered_history_url)
                    history = self.get(filtered_history_url)
                    self.assertEqual(history.status_code, 200)
                    self.assertIn('href="/admin/orders/test/recent?status=TEST_CREATED"',
                                  history.get_data(as_text=True))
                    self.assertIn('선택한 상태의 최근 목록으로 돌아가기',
                                  history.get_data(as_text=True))
                    self.assertIn('recent_status=TEST_CREATED',
                                  history.get_data(as_text=True))
                    self.assertEqual(self.get(path + '?status=TEST_CREATED').status_code, 200)
                    tampered = self.get(filtered_history_url.replace(
                        'recent_status=TEST_CREATED', 'recent_status=UNKNOWN'))
                    self.assertNotIn('recent?status=', tampered.get_data(as_text=True))
                    prepared = self.get(path + '?status=TEST_PREPARED')
                    self.assertEqual(prepared.get_data(as_text=True).count('기록 보기</a>'), 1)
                    self.assertIn(ids[-1], prepared.get_data(as_text=True))
                    empty_filter = self.get(path + '?status=TEST_DELIVERED')
                    self.assertIn('선택한 상태의 합성 주문이 없습니다',
                                  empty_filter.get_data(as_text=True))
                    for invalid in ('?status=UNKNOWN', '?status=TEST_CREATED&status=TEST_PREPARED'):
                        bad = self.get(path + invalid)
                        self.assertEqual(bad.status_code, 400)
                        self.assertIn('선택한 가상 상태를 사용할 수 없습니다',
                                      bad.get_data(as_text=True))
                    self.assertIn('최근 합성 주문 20건 보기',
                                  self.get('/admin/orders/test?view=html').get_data(as_text=True))
                    with cafe24.database() as conn:
                        after = {table: conn.execute('SELECT * FROM ' + table + ' ORDER BY 1, 2').fetchall()
                                 for table in tables}
                    self.assertEqual(after, before)
                    with patch.object(test_orders, 'recent_synthetic_orders',
                                      side_effect=psycopg.OperationalError('private DB detail')):
                        failure = self.get(path)
                    self.assertEqual(failure.status_code, 503)
                    self.assertNotIn('private DB detail', failure.get_data(as_text=True))
                    self.assertIn('href="/admin/orders/test/recent"', failure.get_data(as_text=True))
                    with patch.object(test_orders, 'recent_synthetic_orders',
                                      side_effect=psycopg.OperationalError('private DB detail')):
                        filtered_failure = self.get(path + '?status=TEST_PREPARED')
                    self.assertEqual(filtered_failure.status_code, 503)
                    self.assertIn('href="/admin/orders/test/recent?status=TEST_PREPARED"',
                                  filtered_failure.get_data(as_text=True))
                    self.assertNotIn('private DB detail', filtered_failure.get_data(as_text=True))
                    with self.client.session_transaction() as sess:
                        csrf = sess['test_order_csrf']
                    history_html = history.get_data(as_text=True)
                    request_key = re.search(r'name="request_key" value="([^"]+)"', history_html)
                    self.assertIsNotNone(request_key)
                    advanced = self.post(filtered_history_url, data={
                        'csrf': csrf, 'status': 'TEST_PREPARED', 'expected_version': '0',
                        'request_key': request_key.group(1)})
                    self.assertEqual(advanced.status_code, 303)
                    self.assertIn('recent_status=TEST_CREATED', advanced.location)
                    after_advance = self.get(advanced.location)
                    self.assertIn('href="/admin/orders/test/recent?status=TEST_CREATED"',
                                  after_advance.get_data(as_text=True))

                def test_synthetic_tracking_html_admin_flow_is_read_only(self):
                    form_path = '/admin/orders/test?view=html'
                    self.assertEqual(self.client.get(form_path).status_code, 401)
                    self.assertEqual(self.client.get('/admin/orders/test/lookup').status_code, 401)
                    with patch.dict(os.environ, {'SYNTHETIC_ORDER_TEST_ENABLED': 'false'}):
                        self.assertEqual(self.get(form_path).status_code, 404)
                        self.assertEqual(self.get('/admin/orders/test/lookup').status_code, 404)
                    form = self.get(form_path)
                    self.assertEqual(form.status_code, 200)
                    self.assertIn('합성 주문 배송 조회', form.get_data(as_text=True))
                    self.assertIn('name="viewport"', form.get_data(as_text=True))
                    self.assertIn('max-width:720px', form.get_data(as_text=True))
                    with self.client.session_transaction() as sess:
                        csrf, order_id = sess['test_order_csrf'], sess['test_order_id']
                    self.assertEqual(self.post(form_path, data={'csrf': 'bad'}).status_code, 403)
                    created = self.post(form_path, data={'csrf': csrf, 'order_id': order_id})
                    self.assertEqual(created.status_code, 303)
                    self.assertEqual(created.headers['Location'],
                                     f'/admin/orders/test/{order_id}/history?view=html')
                    path = created.headers['Location']
                    self.assertEqual(self.client.get(path).status_code, 401)
                    with patch.dict(os.environ, {'SYNTHETIC_ORDER_TEST_ENABLED': 'false'}):
                        self.assertEqual(self.get(path).status_code, 404)
                    with cafe24.database() as conn:
                        before = tuple(conn.execute('SELECT count(*) FROM ' + table).fetchone()[0]
                                       for table in ('ourisul_test_orders', 'ourisul_test_order_state',
                                                     'ourisul_test_order_event', 'ourisul_order_notice'))
                    page = self.get(path)
                    self.assertEqual(page.status_code, 200)
                    self.assertIn(order_id, page.get_data(as_text=True))
                    self.assertIn('TEST_CREATED', page.get_data(as_text=True))
                    self.assertIn('<dt>상태</dt><dd><strong>ready</strong> (발송 대기)</dd>',
                                  page.get_data(as_text=True))
                    self.assertIn('name="viewport"', page.get_data(as_text=True))
                    self.assertIn('noindex,nofollow', page.get_data(as_text=True))
                    self.assertEqual(page.headers['Cache-Control'], 'no-store')
                    self.assertEqual(page.headers['Referrer-Policy'], 'no-referrer')
                    lookup = self.get('/admin/orders/test/lookup', query_string={'order_id': order_id})
                    self.assertEqual(lookup.status_code, 303)
                    self.assertEqual(lookup.headers['Location'], path)
                    self.assertEqual(self.get(f'/admin/orders/test/{order_id}/history').json['status'],
                                     'TEST_CREATED')
                    with cafe24.database() as conn:
                        after = tuple(conn.execute('SELECT count(*) FROM ' + table).fetchone()[0]
                                      for table in ('ourisul_test_orders', 'ourisul_test_order_state',
                                                    'ourisul_test_order_event', 'ourisul_order_notice'))
                    self.assertEqual(after, before)
                    self.assertEqual(self.post(f'/admin/orders/test/{order_id}/history', data={
                        'csrf': csrf, 'status': 'TEST_PREPARED', 'expected_version': '0',
                        'request_key': 'tracking-timeline'}).status_code, 200)
                    timeline = self.get(path).get_data(as_text=True)
                    self.assertLess(timeline.index('<li>TEST_CREATED<small>'),
                                    timeline.index('<li>TEST_PREPARED<small>'))
                    self.assertIn('현재 상태: <strong>TEST_PREPARED</strong>', timeline)
                    with cafe24.database() as conn:
                        before_recovery = tuple(conn.execute('SELECT count(*) FROM ' + table).fetchone()[0]
                                                for table in ('ourisul_test_orders', 'ourisul_test_order_item',
                                                              'ourisul_test_order_state', 'ourisul_test_order_event',
                                                              'ourisul_order_notice'))
                    unknown_id = 'TEST-' + '0' * 32
                    for query in ({'order_id': 'invalid'}, {}):
                        recovery = self.get('/admin/orders/test/lookup', query_string=query)
                        self.assertEqual(recovery.status_code, 404)
                        self.assertIn('합성 주문을 찾을 수 없습니다', recovery.get_data(as_text=True))
                        self.assertIn('href="/admin/orders/test?view=html"', recovery.get_data(as_text=True))
                        self.assertIn('noindex,nofollow', recovery.get_data(as_text=True))
                        self.assertEqual(recovery.headers['Cache-Control'], 'no-store')
                        self.assertEqual(recovery.headers['Referrer-Policy'], 'no-referrer')
                    self.assertEqual(self.get('/admin/orders/test/lookup',
                                              query_string={'order_id': unknown_id}).status_code, 303)
                    recovery = self.get(f'/admin/orders/test/{unknown_id}/history?view=html')
                    self.assertEqual(recovery.status_code, 404)
                    self.assertIn('합성 주문을 찾을 수 없습니다', recovery.get_data(as_text=True))
                    self.assertIn('href="/admin/orders/test?view=html"', recovery.get_data(as_text=True))
                    self.assertEqual(self.get(f'/admin/orders/test/{unknown_id}/history').status_code, 404)
                    with cafe24.database() as conn:
                        after_recovery = tuple(conn.execute('SELECT count(*) FROM ' + table).fetchone()[0]
                                               for table in ('ourisul_test_orders', 'ourisul_test_order_item',
                                                             'ourisul_test_order_state', 'ourisul_test_order_event',
                                                             'ourisul_order_notice'))
                    self.assertEqual(after_recovery, before_recovery)
                    legacy_id = 'TEST-' + secrets.token_hex(16)
                    with cafe24.database() as conn:
                        conn.execute("INSERT INTO ourisul_test_orders (order_id, status, item_count) "
                                     "VALUES (%s, 'TEST_CREATED', 0)", (legacy_id,))
                    self.assertEqual(self.get(f'/admin/orders/test/{legacy_id}/history?view=html').status_code,
                                     404)
                    with cafe24.database() as conn:
                        self.assertEqual(conn.execute('SELECT count(*) FROM ourisul_test_order_state '
                                                      'WHERE order_id=%s', (legacy_id,)).fetchone()[0], 0)
                    with patch.object(fulfillment, 'history_in_connection', return_value={
                            'order_id': order_id, 'status': '<script>alert(1)</script>',
                            'version': 0, 'events': [{'version': 0, 'from_status': None,
                                                       'to_status': '<b>unsafe</b>',
                                                       'created_at': '<img src=x>'}]}):
                        escaped = self.get(path).get_data(as_text=True)
                    self.assertNotIn('<script>', escaped)
                    self.assertNotIn('<b>unsafe</b>', escaped)
                    self.assertNotIn('<img src=x>', escaped)
                    self.assertIn('&lt;b&gt;unsafe&lt;/b&gt;', escaped)
                    with patch.object(notices, 'synthetic_notice_status_in_connection', return_value={
                            'state': '<img src=x onerror=alert(1)>'}):
                        escaped_notice = self.get(path).get_data(as_text=True)
                    self.assertNotIn('<img src=x onerror=alert(1)>', escaped_notice)
                    self.assertIn('&lt;img src=x onerror=alert(1)&gt;', escaped_notice)
                    self.assertIn('알 수 없는 상태', escaped_notice)
                    self.assertNotIn('발송 작업 시도 횟수', escaped_notice)
                    with patch.object(notices, 'synthetic_notice_status_in_connection', return_value={
                            'state': 'deferred', 'attempts': '<b>2</b>',
                            'retry_at': '2026-10-12T01:00:00+00:00" onmouseover="alert(1)'}):
                        escaped_metadata = self.get(path).get_data(as_text=True)
                    self.assertNotIn('<b>2</b>', escaped_metadata)
                    self.assertIn('&lt;b&gt;2&lt;/b&gt;', escaped_metadata)
                    self.assertNotIn('onmouseover="alert(1)"', escaped_metadata)
                    self.assertIn('onmouseover=&#34;alert(1)', escaped_metadata)
                    with patch.object(notices, 'synthetic_notice_status_in_connection', return_value={
                            'state': 'deferred'}):
                        incomplete = self.get(path).get_data(as_text=True)
                    self.assertNotIn('재시도 예정 시각', incomplete)

                def test_synthetic_tracking_html_notice_states_are_read_only(self):
                    ids = {state: 'TEST-' + secrets.token_hex(16) for state in
                           ('ready', 'deferred', 'leased', 'delivered', 'missing')}
                    for order_id in ids.values():
                        self.assertTrue(test_orders.record_test_order(order_id))
                    with cafe24.database() as conn:
                        conn.execute('''UPDATE ourisul_order_notice SET
                            next_attempt_at = now() + interval '5 minutes', attempts = 2
                            WHERE source = 'synthetic' AND order_id = %s''', (ids['deferred'],))
                        conn.execute('''UPDATE ourisul_order_notice SET
                            lease_until = now() + interval '5 minutes', attempts = 3
                            WHERE source = 'synthetic' AND order_id = %s''', (ids['leased'],))
                        conn.execute('''UPDATE ourisul_order_notice SET delivered_at = now(), attempts = 4
                            WHERE source = 'synthetic' AND order_id = %s''', (ids['delivered'],))
                        conn.execute('''DELETE FROM ourisul_order_notice
                            WHERE source = 'synthetic' AND order_id = %s''', (ids['missing'],))
                        before = conn.execute('''SELECT source, order_id, attempts, delivered_at,
                            next_attempt_at, lease_until FROM ourisul_order_notice
                            ORDER BY source, order_id''').fetchall()
                    labels = {'ready': '발송 대기', 'deferred': '재시도 대기',
                              'leased': '발송 작업 점유 중', 'delivered': '전송 기록 완료',
                              'missing': '알림 기록 없음'}
                    times = {'deferred': ('재시도 예정 시각', 'retry_at'),
                             'leased': ('발송 점유 만료 시각', 'lease_until'),
                             'delivered': ('전송 기록 시각', 'delivered_at')}
                    with patch.object(requests.sessions.Session, 'request',
                                      side_effect=AssertionError('Timeline must not use HTTP')) as http_request:
                        for state, order_id in ids.items():
                            path = f'/admin/orders/test/{order_id}/history'
                            page = self.get(path + '?view=html')
                            self.assertEqual(page.status_code, 200)
                            html = page.get_data(as_text=True)
                            self.assertIn(f'<dt>상태</dt><dd><strong>{state}</strong> '
                                          f'({labels[state]})</dd>', html)
                            self.assertIn('name="viewport"', html)
                            self.assertIn('focus-visible', html)
                            if state == 'missing':
                                self.assertNotIn('발송 작업 시도 횟수', html)
                            else:
                                expected = {'ready': 0, 'deferred': 2, 'leased': 3,
                                            'delivered': 4}[state]
                                self.assertIn(f'<dt>발송 작업 시도 횟수</dt><dd>{expected}회 (작업 점유 포함)</dd>', html)
                            inspected = notices.synthetic_notice_status(cafe24.database, order_id)
                            for candidate, (label, key) in times.items():
                                if state == candidate:
                                    self.assertIn(f'<dt>{label}</dt><dd><time datetime="'
                                                  f'{inspected[key]}">{inspected[key]}</time></dd>', html)
                                else:
                                    self.assertNotIn(label, html)
                            self.assertNotIn('notice', self.get(path).json)
                        http_request.assert_not_called()
                    with cafe24.database() as conn:
                        after = conn.execute('''SELECT source, order_id, attempts, delivered_at,
                            next_attempt_at, lease_until FROM ourisul_order_notice
                            ORDER BY source, order_id''').fetchall()
                    self.assertEqual(after, before)

                def test_synthetic_tracking_html_uninitialized_notice_table_is_unavailable(self):
                    order_id = 'TEST-' + secrets.token_hex(16)
                    self.assertTrue(test_orders.record_test_order(order_id))
                    path = f'/admin/orders/test/{order_id}/history?view=html'
                    with patch.object(notices, 'synthetic_notice_status_in_connection', side_effect=ValueError(
                            'Synthetic order tables are not initialized')):
                        self.assertEqual(self.get(path).status_code, 503)
                    self.assertEqual(self.get(path).status_code, 200)

                def test_synthetic_tracking_html_transition_controls(self):
                    self.assertEqual(self.get('/admin/orders/test?view=html').status_code, 200)
                    with self.client.session_transaction() as sess:
                        order_id, csrf = sess['test_order_id'], sess['test_order_csrf']
                    self.assertTrue(test_orders.record_test_order(order_id))
                    path = f'/admin/orders/test/{order_id}/history?view=html'
                    page = self.get(path)
                    self.assertEqual(page.status_code, 200)

                    def form_data(response):
                        html = response.get_data(as_text=True)
                        values = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">',
                                                 html))
                        self.assertEqual(set(values), {'csrf', 'status', 'expected_version', 'request_key'})
                        return values

                    initial = form_data(page)
                    self.assertNotEqual(initial['request_key'], form_data(self.get(path))['request_key'])
                    self.assertEqual(initial['csrf'], csrf)
                    self.assertEqual((initial['status'], initial['expected_version']),
                                     ('TEST_PREPARED', '0'))
                    self.assertIn('합성 준비 완료', page.get_data(as_text=True))
                    self.assertEqual(self.post(path, data=dict(initial, csrf='bad')).status_code, 403)
                    invalid = self.post(path, data=dict(initial, status='TEST_DELIVERED'))
                    self.assertEqual(invalid.status_code, 409)
                    self.assertIn('최신 상태 보기', invalid.get_data(as_text=True))
                    self.assertEqual(fulfillment.history(order_id)['version'], 0)
                    prepared = self.post(path, data=initial)
                    self.assertEqual((prepared.status_code, prepared.headers['Location']), (303, path))
                    self.assertEqual(self.post(path, data=initial).status_code, 303)
                    stale_form = form_data(self.get(path))
                    self.assertEqual((stale_form['status'], stale_form['expected_version']),
                                     ('TEST_SHIPPED', '1'))
                    self.assertIn('합성 발송 처리', self.get(path).get_data(as_text=True))
                    stale = self.post(path, data=dict(initial, request_key='stale-form'))
                    self.assertEqual(stale.status_code, 409)
                    self.assertIn(path, stale.get_data(as_text=True))
                    self.assertEqual(self.post(path, data=stale_form).status_code, 303)
                    shipped_form = form_data(self.get(path))
                    self.assertEqual((shipped_form['status'], shipped_form['expected_version']),
                                     ('TEST_DELIVERED', '2'))
                    self.assertIn('합성 배송 완료', self.get(path).get_data(as_text=True))
                    self.assertEqual(self.post(path, data=shipped_form).status_code, 303)
                    final = self.get(path).get_data(as_text=True)
                    self.assertIn('현재 상태: <strong>TEST_DELIVERED</strong>', final)
                    self.assertNotIn('name="request_key"', final)
                    self.assertIn('합성 배송 시연이 완료되었습니다.', final)
                    self.assertEqual(self.get(path.split('?')[0]).json['version'], 3)
                    with cafe24.database() as conn:
                        self.assertEqual(conn.execute('SELECT count(*) FROM ourisul_test_order_event '
                                                      'WHERE order_id=%s', (order_id,)).fetchone()[0], 4)
                    with self.client.session_transaction() as sess:
                        sess.pop('test_order_csrf')
                    direct_id = 'TEST-' + secrets.token_hex(16)
                    self.assertTrue(test_orders.record_test_order(direct_id))
                    direct_path = f'/admin/orders/test/{direct_id}/history?view=html'
                    direct = self.get(direct_path)
                    self.assertEqual(direct.status_code, 200)
                    with self.client.session_transaction() as sess:
                        self.assertEqual(form_data(direct)['csrf'], sess['test_order_csrf'])
                    self.assertEqual(self.post(direct_path, data=form_data(direct)).status_code, 303)

                def test_synthetic_tracking_post_recovery_and_duplicate_fields_do_not_write(self):
                    self.assertEqual(self.get('/admin/orders/test?view=html').status_code, 200)
                    with self.client.session_transaction() as sess:
                        csrf = sess['test_order_csrf']
                    order_id = 'TEST-' + secrets.token_hex(16)
                    self.assertTrue(test_orders.record_test_order(order_id))
                    base = f'/admin/orders/test/{order_id}/history'
                    valid = {'csrf': csrf, 'status': 'TEST_PREPARED',
                             'expected_version': '0', 'request_key': 'recover-post'}

                    with cafe24.database() as conn:
                        before = (conn.execute('SELECT * FROM ourisul_test_order_state ORDER BY order_id').fetchall(),
                                  conn.execute('SELECT * FROM ourisul_test_order_event ORDER BY order_id, version').fetchall())
                    cases = (
                        (dict(valid, csrf='expired'), 403),
                        (MultiDict(list(valid.items()) + [('csrf', 'expired')]), 403),
                        (dict(valid, expected_version='invalid'), 400),
                        (MultiDict(list(valid.items()) + [('status', 'TEST_DELIVERED')]), 400),
                        (MultiDict(list(valid.items()) + [('expected_version', '1')]), 400),
                        (MultiDict(list(valid.items()) + [('request_key', 'another')]), 400),
                    )
                    for data, status in cases:
                        for suffix in ('?view=html', ''):
                            with self.subTest(status=status, suffix=suffix, data=data):
                                response = self.post(base + suffix, data=data)
                                self.assertEqual(response.status_code, status)
                                if suffix:
                                    html = response.get_data(as_text=True)
                                    self.assertIn('합성 주문 상태 다시 확인하기', html)
                                    self.assertIn('합성 주문 ID 조회하기', html)
                                    self.assertIn(base + suffix, html)
                                    self.assertIn('noindex,nofollow', html)
                                else:
                                    self.assertNotIn('합성 주문 상태 다시 확인하기',
                                                     response.get_data(as_text=True))
                    missing_id = 'TEST-' + secrets.token_hex(16)
                    missing = self.post(f'/admin/orders/test/{missing_id}/history?view=html', data=valid)
                    self.assertEqual(missing.status_code, 404)
                    self.assertIn('합성 주문 ID 조회하기', missing.get_data(as_text=True))
                    self.assertEqual(self.post(f'/admin/orders/test/{missing_id}/history',
                                               data=valid).status_code, 404)
                    with cafe24.database() as conn:
                        after = (conn.execute('SELECT * FROM ourisul_test_order_state ORDER BY order_id').fetchall(),
                                 conn.execute('SELECT * FROM ourisul_test_order_event ORDER BY order_id, version').fetchall())
                    self.assertEqual(after, before)
                    self.assertEqual(self.post(base + '?view=html', data=valid).status_code, 303)

                def test_synthetic_tracking_db_failure_preserves_exact_retry(self):
                    self.assertEqual(self.get('/admin/orders/test?view=html').status_code, 200)
                    with self.client.session_transaction() as sess:
                        csrf = sess['test_order_csrf']
                    tables = ('ourisul_test_orders', 'ourisul_test_order_item',
                              'ourisul_test_order_state', 'ourisul_test_order_event',
                              'ourisul_order_notice')

                    def saved():
                        with cafe24.database() as conn:
                            return {table: conn.execute(f'SELECT * FROM {table} ORDER BY 1, 2').fetchall()
                                    for table in tables}

                    original_transition = fulfillment.transition
                    for view in ('html', 'json'):
                        for failure in ('before_write', 'after_commit'):
                            with self.subTest(view=view, failure=failure):
                                order_id = 'TEST-' + secrets.token_hex(16)
                                self.assertTrue(test_orders.record_test_order(order_id))
                                path = f'/admin/orders/test/{order_id}/history'
                                if view == 'html':
                                    path += '?view=html'
                                payload = {'csrf': csrf, 'status': 'TEST_PREPARED',
                                           'expected_version': '00' if view == 'html' else '0',
                                           'request_key': f'db-retry-{view}-{failure}'}
                                before = saved()

                                def disconnected(*args, **kwargs):
                                    if failure == 'after_commit':
                                        original_transition(*args, **kwargs)
                                    raise psycopg.OperationalError('connection unavailable')

                                with patch.object(fulfillment, 'transition', side_effect=disconnected):
                                    unavailable = self.post(path, data=payload)
                                self.assertEqual(unavailable.status_code, 503)
                                self.assertEqual(unavailable.headers['Cache-Control'], 'no-store')
                                body = unavailable.get_data(as_text=True)
                                if view == 'html':
                                    self.assertIn(order_id, body)
                                    self.assertIn('저장 여부를 확인할 수 없습니다', body)
                                    self.assertIn(f'/admin/orders/test/{order_id}/history?view=html', body)
                                    fields = dict(re.findall(
                                        r'<input type="hidden" name="([^"]+)" value="([^"]*)">', body))
                                    self.assertEqual(fields, payload)
                                    self.assertIn('noindex,nofollow', body)
                                else:
                                    self.assertEqual(unavailable.mimetype, 'application/json')
                                    self.assertEqual(unavailable.json['order_id'], order_id)
                                    self.assertIn('same status, expected_version, and request_key',
                                                  unavailable.json['retry'])
                                    self.assertNotIn(csrf, body)
                                uncertain = saved()
                                if failure == 'before_write':
                                    self.assertEqual(uncertain, before)
                                else:
                                    self.assertNotEqual(uncertain, before)
                                    self.assertEqual(fulfillment.history(order_id)['version'], 1)
                                replay = self.post(path, data=payload)
                                self.assertEqual(replay.status_code, 303 if view == 'html' else 200)
                                if view == 'json':
                                    self.assertEqual(replay.json['created'], failure == 'before_write')
                                    self.assertEqual(replay.json['version'], 1)
                                after = saved()
                                if failure == 'after_commit':
                                    self.assertEqual(after, uncertain)
                                else:
                                    self.assertNotEqual(after, before)
                                self.assertEqual(fulfillment.history(order_id)['version'], 1)
                                self.assertEqual(self.post(path, data=payload).status_code,
                                                 303 if view == 'html' else 200)
                                self.assertEqual(saved(), after)

                def test_synthetic_fulfillment_rejects_unknown_and_bad_input_without_writes(self):
                    self.assertEqual(self.get('/admin/orders/test').status_code, 200)
                    with self.client.session_transaction() as sess:
                        csrf = sess['test_order_csrf']
                    order_id = 'TEST-' + secrets.token_hex(16)
                    path = f'/admin/orders/test/{order_id}/history'
                    self.assertEqual(self.get(path).status_code, 404)
                    self.assertEqual(self.post(path, data={'csrf': csrf, 'status': 'TEST_PREPARED',
                                                           'expected_version': '0', 'request_key': 'missing'}).status_code, 404)
                    self.assertTrue(test_orders.record_test_order(order_id))
                    for bad in ({'status': 'TEST_DELIVERED', 'expected_version': '0', 'request_key': 'skip'},
                                {'status': 'TEST_PREPARED', 'expected_version': '-1', 'request_key': 'bad-version'},
                                {'status': 'TEST_PREPARED', 'expected_version': '0', 'request_key': 'bad key'},
                                {'status': 'TEST_PREPARED', 'expected_version': 'garbage', 'request_key': 'bad-int'}):
                        self.assertIn(self.post(path, data={'csrf': csrf, **bad}).status_code, (400, 409))
                    self.assertEqual(fulfillment.history(order_id)['version'], 0)
                    with cafe24.database() as conn:
                        self.assertEqual(conn.execute('SELECT count(*) FROM ourisul_test_order_event').fetchone()[0], 1)
                        conn.execute('DROP TABLE ourisul_test_order_event, ourisul_test_order_state')
                    self.assertEqual(self.get(path).status_code, 404)

                def test_synthetic_history_read_db_failure_is_private_and_read_only(self):
                    order_id = 'TEST-' + secrets.token_hex(16)
                    self.assertTrue(test_orders.record_test_order(order_id, scenario={
                        'SYNTHETIC-CHEONGJU': 2, 'SYNTHETIC-TAKJU': 1}))
                    path = f'/admin/orders/test/{order_id}/history'
                    tables = ('ourisul_test_orders', 'ourisul_test_order_item',
                              'ourisul_test_order_state', 'ourisul_test_order_event',
                              'ourisul_order_notice')

                    def saved():
                        with cafe24.database() as conn:
                            return {table: conn.execute(f'SELECT * FROM {table} ORDER BY 1, 2').fetchall()
                                    for table in tables}

                    before = saved()
                    original_snapshot = test_orders.order_snapshot
                    original_history = fulfillment.history
                    for view in ('html', 'snapshot', 'default'):
                        url = path + (f'?view={view}' if view != 'default' else '')
                        target = test_orders if view != 'default' else fulfillment
                        method = 'order_snapshot' if view != 'default' else 'history'
                        original = original_snapshot if view != 'default' else original_history
                        for failure in ('before_read', 'after_read'):
                            with self.subTest(view=view, failure=failure):
                                def disconnected(*args, **kwargs):
                                    if failure == 'after_read':
                                        self.assertIsNotNone(original(*args, **kwargs))
                                    raise psycopg.OperationalError('connection unavailable')

                                with patch.object(target, method, side_effect=disconnected):
                                    unavailable = self.get(url)
                                self.assertEqual(unavailable.status_code, 503)
                                self.assertEqual(unavailable.headers['Cache-Control'], 'no-store')
                                self.assertEqual(unavailable.headers['Referrer-Policy'], 'no-referrer')
                                self.assertEqual(unavailable.headers['X-Content-Type-Options'], 'nosniff')
                                body = unavailable.get_data(as_text=True)
                                if view == 'html':
                                    self.assertEqual(unavailable.mimetype, 'text/html')
                                    self.assertIn(order_id, body)
                                    self.assertIn('현재 기록을 읽지 못했습니다', body)
                                    self.assertNotIn('합성 주문을 찾을 수 없습니다', body)
                                    self.assertIn(f'{path}?view=html', body)
                                    self.assertIn('noindex,nofollow', body)
                                    self.assertNotIn('<form method="post"', body)
                                else:
                                    self.assertEqual(unavailable.mimetype, 'application/json')
                                    self.assertEqual(unavailable.json['order_id'], order_id)
                                    self.assertIn('Retry reading this same order ID',
                                                  unavailable.json['retry'])
                                    self.assertNotIn('not found', body.lower())
                                self.assertEqual(saved(), before)
                        recovered = self.get(url)
                        self.assertEqual(recovered.status_code, 200)
                        if view == 'default':
                            self.assertEqual(set(recovered.json),
                                             {'order_id', 'status', 'version', 'events'})
                        elif view == 'snapshot':
                            self.assertEqual(set(recovered.json),
                                             {'order_id', 'status', 'version', 'events', 'items',
                                              'notice', 'is_test', 'source'})
                        self.assertEqual(saved(), before)
                    with patch.object(test_orders, 'order_snapshot',
                                      side_effect=psycopg.OperationalError('connection unavailable')):
                        escaped = self.get('/admin/orders/test/bad%3Cscript%3E/history?view=html')
                    self.assertEqual(escaped.status_code, 503)
                    self.assertIn('bad&lt;script&gt;', escaped.get_data(as_text=True))
                    self.assertNotIn('bad<script>', escaped.get_data(as_text=True))
                    missing = 'TEST-' + secrets.token_hex(16)
                    for suffix in ('?view=html', '?view=snapshot', ''):
                        self.assertEqual(self.get(f'/admin/orders/test/{missing}/history{suffix}').status_code,
                                         404)
                    self.assertEqual(saved(), before)

                def test_synthetic_fulfillment_history_uses_one_snapshot(self):
                    order_id = 'TEST-' + secrets.token_hex(16)
                    self.assertTrue(test_orders.record_test_order(order_id))
                    reads = []

                    @contextmanager
                    def interleaved_read():
                        with cafe24.database() as conn:
                            class ReadConnection:
                                def execute(self, query, params=None):
                                    cursor = conn.execute(query, params)
                                    reads.append(query)
                                    if len(reads) == 1:
                                        # Commit after the reader's first SELECT has captured
                                        # its snapshot, before it consumes the cursor.
                                        fulfillment.transition(order_id, 'TEST_PREPARED', 0,
                                                               'during-history')
                                    return cursor

                            yield ReadConnection()

                    snapshot = fulfillment.history(order_id, connect=interleaved_read)
                    self.assertEqual(len(reads), 1)
                    self.assertEqual((snapshot['status'], snapshot['version']),
                                     ('TEST_CREATED', 0))
                    self.assertEqual([(event['version'], event['to_status'])
                                      for event in snapshot['events']],
                                     [(0, 'TEST_CREATED')])
                    latest = fulfillment.history(order_id)
                    self.assertEqual((latest['status'], latest['version']),
                                     ('TEST_PREPARED', 1))
                    self.assertEqual([event['version'] for event in latest['events']], [0, 1])

                def test_synthetic_order_snapshot_is_backed_private_and_read_only(self):
                    order_id = 'TEST-' + secrets.token_hex(16)
                    path = f'/admin/orders/test/{order_id}/history'
                    self.assertEqual(self.client.get(path + '?view=snapshot').status_code, 401)
                    with patch.dict(os.environ, {'SYNTHETIC_ORDER_TEST_ENABLED': 'false'}):
                        self.assertEqual(self.get(path + '?view=snapshot').status_code, 404)
                    self.assertEqual(self.get(path + '?view=snapshot').status_code, 404)
                    self.assertEqual(self.get('/admin/orders/test/bad/history?view=snapshot').status_code, 404)
                    self.assertTrue(test_orders.record_test_order(order_id, scenario={
                        'SYNTHETIC-CHEONGJU': 2, 'SYNTHETIC-TAKJU': 1}))
                    tables = ('ourisul_test_orders', 'ourisul_test_order_item',
                              'ourisul_order_notice', 'ourisul_test_order_state',
                              'ourisul_test_order_event')
                    with cafe24.database() as conn:
                        before = {table: conn.execute(f'SELECT * FROM {table} ORDER BY 1, 2').fetchall()
                                  for table in tables}
                    snapshot = self.get(path + '?view=snapshot')
                    self.assertEqual(snapshot.status_code, 200)
                    self.assertEqual(snapshot.headers['Cache-Control'], 'no-store')
                    self.assertEqual(snapshot.headers['Referrer-Policy'], 'no-referrer')
                    data = snapshot.json
                    self.assertEqual((data['order_id'], data['status'], data['version']),
                                     (order_id, 'TEST_CREATED', 0))
                    self.assertEqual((data['is_test'], data['source']), (True, 'synthetic'))
                    self.assertEqual([event['to_status'] for event in data['events']], ['TEST_CREATED'])
                    self.assertEqual(data['items'], [
                        {'id': 'SYNTHETIC-CHEONGJU', 'name': '가상 청주', 'quantity': 2},
                        {'id': 'SYNTHETIC-TAKJU', 'name': '가상 탁주', 'quantity': 1}])
                    self.assertEqual(data['notice']['state'], 'ready')
                    self.assertEqual(data['notice']['attempts'], 0)
                    self.assertEqual(set(self.get(path).json), {'order_id', 'status', 'version', 'events'})
                    with cafe24.database() as conn:
                        after = {table: conn.execute(f'SELECT * FROM {table} ORDER BY 1, 2').fetchall()
                                 for table in tables}
                    self.assertEqual(after, before)
                    with cafe24.database() as conn:
                        conn.execute('DROP TABLE ourisul_test_order_item')
                    self.assertEqual(self.get(path + '?view=snapshot').status_code, 503)
                    with cafe24.database() as conn:
                        test_orders.schema(conn)
                        conn.execute('DROP TABLE ourisul_order_notice')
                    self.assertEqual(self.get(path + '?view=snapshot').status_code, 503)
                    with cafe24.database() as conn:
                        notices.schema(conn)
                        conn.execute('DROP TABLE ourisul_test_order_state')
                    self.assertEqual(self.get(path + '?view=snapshot').status_code, 503)

                def test_synthetic_order_snapshot_uses_one_database_snapshot(self):
                    order_id = 'TEST-' + secrets.token_hex(16)
                    self.assertTrue(test_orders.record_test_order(order_id, scenario={
                        'SYNTHETIC-CHEONGJU': 1}))
                    reads = []

                    @contextmanager
                    def interleaved_read():
                        with cafe24.database() as conn:
                            class ReadConnection:
                                def execute(self, query, params=None):
                                    cursor = conn.execute(query, params)
                                    reads.append(query)
                                    if len(reads) == 2:
                                        # First SELECT has taken the reader snapshot.
                                        fulfillment.transition(order_id, 'TEST_PREPARED', 0,
                                                               'during-snapshot')
                                        with cafe24.database() as writer:
                                            writer.execute('''UPDATE ourisul_order_notice
                                                SET delivered_at=now() WHERE source='synthetic'
                                                AND order_id=%s''', (order_id,))
                                            writer.execute('''UPDATE ourisul_test_order_item SET quantity=2
                                                WHERE order_id=%s AND item_id='SYNTHETIC-CHEONGJU' ''',
                                                (order_id,))
                                    return cursor

                            yield ReadConnection()

                    snapshot = test_orders.order_snapshot(order_id, connect=interleaved_read)
                    self.assertEqual((snapshot['status'], snapshot['version']), ('TEST_CREATED', 0))
                    self.assertEqual(snapshot['items'][0]['quantity'], 1)
                    self.assertEqual(snapshot['notice']['state'], 'ready')
                    self.assertEqual(test_orders.order_snapshot(order_id)['status'], 'TEST_PREPARED')
                    self.assertEqual(test_orders.order_snapshot(order_id)['notice']['state'], 'delivered')
                    self.assertEqual(test_orders.order_snapshot(order_id)['items'][0]['quantity'], 2)

                def test_synthetic_order_csv_exports_one_private_read_only_snapshot(self):
                    order_id = 'TEST-' + secrets.token_hex(16)
                    path = f'/admin/orders/test/{order_id}/export.csv'
                    self.assertEqual(self.client.get(path).status_code, 401)
                    with patch.dict(os.environ, {'SYNTHETIC_ORDER_TEST_ENABLED': 'false'}):
                        self.assertEqual(self.get(path).status_code, 404)
                    self.assertEqual(self.get(path).status_code, 404)
                    self.assertIn('합성 주문 다시 조회하기', self.get(path).get_data(as_text=True))
                    self.assertEqual(self.get('/admin/orders/test/bad/export.csv').status_code, 404)
                    self.assertTrue(test_orders.record_test_order(order_id, scenario={
                        'SYNTHETIC-CHEONGJU': 2, 'SYNTHETIC-TAKJU': 1}))
                    fulfillment.transition(order_id, 'TEST_PREPARED', 0, 'export-step')
                    tables = ('ourisul_test_orders', 'ourisul_test_order_item',
                              'ourisul_test_order_state', 'ourisul_test_order_event',
                              'ourisul_order_notice')

                    def saved():
                        with cafe24.database() as conn:
                            return {table: conn.execute(f'SELECT * FROM {table} ORDER BY 1, 2').fetchall()
                                    for table in tables}

                    before = saved()
                    original_snapshot = test_orders.order_snapshot
                    with patch.object(test_orders, 'order_snapshot', wraps=original_snapshot) as read:
                        exported = self.get(path)
                    self.assertEqual(read.call_count, 1)
                    self.assertEqual(exported.status_code, 200)
                    self.assertEqual(exported.mimetype, 'text/csv')
                    self.assertIn(f'filename="synthetic-order-{order_id}.csv"',
                                  exported.headers['Content-Disposition'])
                    self.assertEqual(exported.headers['Cache-Control'], 'no-store')
                    body = exported.get_data(as_text=True)
                    self.assertIn('\r\n', body)
                    rows = list(csv.reader(io.StringIO(body)))
                    self.assertEqual(rows[0], ['구분', 'ID', '이름/안내', '수량', '상태', '버전', '시각'])
                    self.assertIn('실제 주문·결제·배송', rows[1][2])
                    self.assertEqual(rows[2], ['주문', order_id, '', '', 'TEST_PREPARED', '1', ''])
                    self.assertEqual(rows[3][0:2], ['알림', order_id])
                    self.assertEqual(rows[3][4], 'ready')
                    self.assertEqual([(row[1], row[3]) for row in rows if row[0] == '가상 품목'],
                                     [('SYNTHETIC-CHEONGJU', '2'), ('SYNTHETIC-TAKJU', '1')])
                    self.assertEqual([(row[4], row[5]) for row in rows if row[0] == '상태 이력'],
                                     [('TEST_CREATED', '0'), ('TEST_PREPARED', '1')])
                    self.assertEqual(saved(), before)
                    html = self.get(f'/admin/orders/test/{order_id}/history?view=html')
                    self.assertIn(f'href="{path}"', html.get_data(as_text=True))
                    with patch.object(test_orders, 'order_snapshot',
                                      side_effect=psycopg.OperationalError('private DB detail')):
                        unavailable = self.get(path)
                    self.assertEqual(unavailable.status_code, 503)
                    self.assertIn('같은 ID 다시 조회하기', unavailable.get_data(as_text=True))
                    self.assertNotIn('private DB detail', unavailable.get_data(as_text=True))
                    self.assertEqual(saved(), before)

                    hostile = original_snapshot(order_id)
                    hostile['items'][0]['name'] = '=HYPERLINK("https://example.invalid")'
                    hostile['notice']['state'] = '  @cmd'
                    hostile['events'][0]['to_status'] = '\t+SUM(1,1)'
                    safe = list(csv.reader(io.StringIO(test_orders.synthetic_order_csv(hostile))))
                    self.assertTrue(next(row for row in safe if row[0] == '가상 품목')[2].startswith("'="))
                    self.assertTrue(next(row for row in safe if row[0] == '알림')[4].startswith("'  @"))
                    self.assertTrue(next(row for row in safe if row[0] == '상태 이력')[4].startswith("'\t+"))

                def test_synthetic_html_timeline_uses_one_database_snapshot(self):
                    order_id = 'TEST-' + secrets.token_hex(16)
                    self.assertTrue(test_orders.record_test_order(order_id, scenario={
                        'SYNTHETIC-CHEONGJU': 1}))
                    path = f'/admin/orders/test/{order_id}/history?view=html'
                    original_snapshot = test_orders.order_snapshot
                    reads = []

                    @contextmanager
                    def interleaved_read():
                        with cafe24.database() as conn:
                            class ReadConnection:
                                def execute(self, query, params=None):
                                    cursor = conn.execute(query, params)
                                    reads.append(query)
                                    if len(reads) == 2:
                                        # The history SELECT captured the read-only snapshot.
                                        fulfillment.transition(order_id, 'TEST_PREPARED', 0,
                                                               'during-html')
                                        with cafe24.database() as writer:
                                            writer.execute('''UPDATE ourisul_order_notice
                                                SET delivered_at=now() WHERE source='synthetic'
                                                AND order_id=%s''', (order_id,))
                                            writer.execute('''UPDATE ourisul_test_order_item
                                                SET quantity=2 WHERE order_id=%s
                                                AND item_id='SYNTHETIC-CHEONGJU' ''', (order_id,))
                                    return cursor

                            yield ReadConnection()

                    with patch.object(test_orders, 'order_snapshot',
                                      side_effect=lambda oid: original_snapshot(
                                          oid, connect=interleaved_read)):
                        page = self.get(path)
                    self.assertEqual(page.status_code, 200)
                    self.assertGreaterEqual(len(reads), 4)
                    html = page.get_data(as_text=True)
                    self.assertIn('현재 상태: <strong>TEST_CREATED</strong> (버전 0)', html)
                    self.assertIn('가상 청주 (SYNTHETIC-CHEONGJU) · 1개', html)
                    self.assertIn('<strong>ready</strong>', html)
                    self.assertIn('name="status" value="TEST_PREPARED"', html)
                    self.assertIn('name="expected_version" value="0"', html)
                    self.assertNotIn('<strong>delivered</strong>', html)
                    self.assertIn('같은 조회 시점의 기록', html)
                    latest = self.get(path).get_data(as_text=True)
                    self.assertIn('현재 상태: <strong>TEST_PREPARED</strong> (버전 1)', latest)
                    self.assertIn('가상 청주 (SYNTHETIC-CHEONGJU) · 2개', latest)
                    self.assertIn('<strong>delivered</strong>', latest)

                def test_synthetic_html_snapshot_errors_keep_recovery_and_gate(self):
                    order_id = 'TEST-' + secrets.token_hex(16)
                    path = f'/admin/orders/test/{order_id}/history?view=html'
                    self.assertEqual(self.client.get(path).status_code, 401)
                    with patch.dict(os.environ, {'SYNTHETIC_ORDER_TEST_ENABLED': 'false'}):
                        self.assertEqual(self.get(path).status_code, 404)
                    self.assertEqual(self.get(path).status_code, 404)
                    self.assertIn('합성 주문 다시 조회하기',
                                  self.get(path).get_data(as_text=True))
                    self.assertEqual(self.get('/admin/orders/test/bad/history?view=html').status_code, 404)
                    self.assertTrue(test_orders.record_test_order(order_id))
                    with cafe24.database() as conn:
                        conn.execute('DELETE FROM ourisul_test_order_event WHERE order_id=%s',
                                     (order_id,))
                        conn.execute('DELETE FROM ourisul_test_order_state WHERE order_id=%s',
                                     (order_id,))
                    self.assertEqual(self.get(path).status_code, 404)
                    with cafe24.database() as conn:
                        fulfillment.initialize(conn, order_id)
                        conn.execute('DROP TABLE ourisul_test_order_item')
                    self.assertEqual(self.get(path).status_code, 503)

                def test_synthetic_fulfillment_concurrent_version_conflict(self):
                    order_id = 'TEST-' + secrets.token_hex(16)
                    self.assertTrue(test_orders.record_test_order(order_id))
                    start = Barrier(2)

                    def advance(key):
                        start.wait(timeout=10)
                        try:
                            return fulfillment.transition(order_id, 'TEST_PREPARED', 0, key)
                        except ValueError as exc:
                            return str(exc)

                    with ThreadPoolExecutor(max_workers=2) as pool:
                        results = list(pool.map(advance, ('prepare-a', 'prepare-b')))
                    self.assertEqual(sum(isinstance(item, dict) for item in results), 1)
                    self.assertIn('Stale synthetic order version', results)
                    self.assertEqual(fulfillment.history(order_id)['version'], 1)
                    with cafe24.database() as conn:
                        self.assertEqual(conn.execute('SELECT count(*) FROM ourisul_test_order_event').fetchone()[0], 2)

                def test_synthetic_sender_gate_source_isolation_retry_and_idempotency(self):
                    order_id = 'TEST-' + secrets.token_hex(16)
                    self.assertTrue(test_orders.record_test_order(order_id))
                    self.assertFalse(test_orders.record_test_order(order_id))
                    real = [{'order_id': 'VERIFY-REAL', 'status': 'N10',
                             'ordered_at': '2026-09-29T00:00:00Z', 'item_count': 1}]
                    self.assertEqual(notices.record_orders('cafe24', real, cafe24.database), 1)
                    test_webhook = 'https://hooks.slack.com/services/TEST/TEST/SYNTHETIC'
                    real_webhook = 'https://hooks.slack.com/services/TEST/TEST/REAL'
                    sender = Mock(return_value=response())
                    with patch.dict(os.environ, {'SLACK_TEST_ORDER_WEBHOOK_URL': test_webhook,
                                                 'SLACK_ORDER_WEBHOOK_URL': real_webhook}):
                        with patch.object(send_synthetic_orders, '_verify_database',
                                          side_effect=AssertionError('Database accessed')), patch.object(
                                notices, '_deliver_pending', side_effect=AssertionError('HTTP delivery attempted')):
                            with patch.dict(os.environ, {'SYNTHETIC_ORDER_NOTIFICATIONS_ENABLED': 'true'}):
                                self.assertEqual(send_synthetic_orders.run(['--check-webhook-config']),
                                                 {'webhook_config': 'valid', 'database': 'not checked',
                                                  'delivery': 'not attempted'})
                                with patch.dict(os.environ, {'SLACK_TEST_ORDER_WEBHOOK_URL': ''}):
                                    with self.assertRaisesRegex(ValueError, 'not configured'):
                                        send_synthetic_orders.run(['--check-webhook-config'])
                                with patch.dict(os.environ, {'SLACK_TEST_ORDER_WEBHOOK_URL':
                                                             'http://hooks.slack.com/services/TEST/TEST/SYNTHETIC'}):
                                    with self.assertRaisesRegex(ValueError, 'not configured'):
                                        send_synthetic_orders.run(['--check-webhook-config'])
                                with patch.dict(os.environ, {'SLACK_TEST_ORDER_WEBHOOK_URL':
                                                             'https://hooks.slack.com:SECRET_TOKEN/services/TEST/TEST/SYNTHETIC'}):
                                    with self.assertRaisesRegex(ValueError, '^Slack webhook is not configured$'):
                                        send_synthetic_orders.run(['--check-webhook-config'])
                                with patch.dict(os.environ, {'SLACK_TEST_ORDER_WEBHOOK_URL': real_webhook}):
                                    with self.assertRaisesRegex(ValueError, 'must differ'):
                                        send_synthetic_orders.run(['--check-webhook-config'])
                                with patch.dict(os.environ, {'SLACK_ORDER_WEBHOOK_URL':
                                                             'https://hooks.slack.com:SECRET_TOKEN/services/TEST/TEST/REAL'}):
                                    with self.assertRaisesRegex(ValueError, '^Slack order webhook is invalid$'):
                                        send_synthetic_orders.run(['--check-webhook-config'])
                            with self.assertRaisesRegex(ValueError, 'disabled'):
                                send_synthetic_orders.run(['--check-webhook-config'])
                        sender.assert_not_called()
                        with self.assertRaisesRegex(ValueError, 'disabled'):
                            notices.deliver_synthetic_pending(cafe24.database, order_id, post=sender)
                        sender.assert_not_called()
                        with patch.dict(os.environ, {'SYNTHETIC_ORDER_NOTIFICATIONS_ENABLED': 'true',
                                                     'SLACK_TEST_ORDER_WEBHOOK_URL': ''}):
                            with self.assertRaisesRegex(ValueError, 'not configured'):
                                notices.deliver_synthetic_pending(cafe24.database, order_id, post=sender)
                        sender.assert_not_called()
                        with patch.dict(os.environ, {'SYNTHETIC_ORDER_NOTIFICATIONS_ENABLED': 'true',
                                                     'STORE_LIVE': 'false'}):
                            with patch.dict(os.environ, {'SLACK_TEST_ORDER_WEBHOOK_URL': real_webhook}):
                                with self.assertRaisesRegex(ValueError, 'must differ'):
                                    notices.deliver_synthetic_pending(cafe24.database, order_id, post=sender)
                            with patch.dict(os.environ, {'SLACK_TEST_ORDER_WEBHOOK_URL':
                                                         real_webhook.replace('hooks.slack.com', 'HOOKS.SLACK.COM')}):
                                with self.assertRaisesRegex(ValueError, 'must differ'):
                                    notices.deliver_synthetic_pending(cafe24.database, order_id, post=sender)
                            sender.assert_not_called()
                            with patch.dict(os.environ, {'VERIFY_DATABASE_URL': isolated_dsn,
                                                         'DATABASE_URL': 'postgresql://dummy@localhost/production'}):
                                self.assertEqual(send_synthetic_orders.run(['--pending']),
                                                 {'ready': 1, 'deferred': 0, 'leased': 0, 'total': 1})
                            failed = Mock(side_effect=requests.Timeout)
                            self.assertEqual(notices.deliver_synthetic_pending(cafe24.database, order_id, post=failed),
                                             {'delivered': 0, 'failed': 1})
                            self.assertEqual(failed.call_args.args[0], test_webhook)
                            self.assertEqual(failed.call_args.kwargs['json'],
                                             {'text': f'[테스트·미운영] {order_id}'})
                            with cafe24.database() as conn:
                                synthetic = conn.execute('''SELECT attempts, delivered_at, next_attempt_at > now(),
                                    lease_until FROM ourisul_order_notice WHERE source='synthetic' ''').fetchone()
                                real_attempts = conn.execute('''SELECT attempts FROM ourisul_order_notice
                                    WHERE source='cafe24' ''').fetchone()[0]
                                self.assertEqual(synthetic, (1, None, True, None))
                                self.assertEqual(real_attempts, 0)
                                conn.execute('''UPDATE ourisul_order_notice SET next_attempt_at=now()-interval '1 second'
                                    WHERE source='synthetic' ''')
                            rate_limited = response(status=429, text='rate limited')
                            rate_limited.headers = {'Retry-After': '7200'}
                            self.assertEqual(notices.deliver_synthetic_pending(
                                cafe24.database, order_id, post=Mock(return_value=rate_limited)),
                                {'delivered': 0, 'failed': 1})
                            with cafe24.database() as conn:
                                self.assertTrue(conn.execute('''SELECT next_attempt_at > now() + interval '7190 seconds'
                                    FROM ourisul_order_notice WHERE source='synthetic' AND order_id=%s''',
                                    (order_id,)).fetchone()[0])
                                conn.execute('''UPDATE ourisul_order_notice SET next_attempt_at=now()-interval '1 second'
                                    WHERE source='synthetic' AND order_id=%s''', (order_id,))
                            self.assertEqual(notices.deliver_synthetic_pending(cafe24.database, order_id, post=sender),
                                             {'delivered': 1, 'failed': 0})
                            self.assertEqual(sender.call_args.args[0], test_webhook)
                            self.assertEqual(sender.call_args.kwargs['json'],
                                             {'text': f'[테스트·미운영] {order_id}'})
                            self.assertEqual(notices.deliver_synthetic_pending(cafe24.database, order_id, post=sender),
                                             {'delivered': 0, 'failed': 0})
                            self.assertEqual(sender.call_count, 1)
                            with patch.dict(os.environ, {'VERIFY_DATABASE_URL': isolated_dsn,
                                                         'DATABASE_URL': 'postgresql://dummy@localhost/production'}):
                                self.assertEqual(send_synthetic_orders.run(['--pending']),
                                                 {'ready': 0, 'deferred': 0, 'leased': 0, 'total': 0})
                            with cafe24.database() as conn:
                                self.assertEqual(conn.execute('''SELECT attempts, delivered_at IS NOT NULL
                                    FROM ourisul_order_notice WHERE source='synthetic' ''').fetchone(), (3, True))
                                self.assertEqual(conn.execute('''SELECT attempts FROM ourisul_order_notice
                                    WHERE source='cafe24' ''').fetchone()[0], 0)
                            # Real channel sender remains independently scoped and configured.
                            self.assertEqual(notices.deliver_pending(cafe24.database, post=sender),
                                             {'delivered': 1, 'failed': 0})
                            self.assertEqual(sender.call_args.args[0], real_webhook)
                            self.assertEqual(sender.call_count, 2)

                def test_channel_sender_stops_batch_after_rate_limit(self):
                    for order_id in ('VERIFY-RATE-A', 'VERIFY-RATE-B'):
                        self.assertEqual(notices.record_orders('cafe24', [{
                            'order_id': order_id, 'status': 'N10',
                            'ordered_at': '2026-09-29T00:00:00Z', 'item_count': 1,
                        }], cafe24.database), 1)
                    rate_limited = response(status=429, text='rate limited')
                    rate_limited.headers = {'Retry-After': '7200'}
                    sender = Mock(side_effect=[rate_limited, response()])
                    self.assertEqual(notices.deliver_pending(
                        cafe24.database, 'https://hooks.slack.com/services/TEST/TEST/REAL',
                        post=sender, limit=2), {'delivered': 0, 'failed': 1})
                    self.assertEqual(sender.call_count, 1)
                    with cafe24.database() as conn:
                        rows = conn.execute('''SELECT attempts, delivered_at IS NOT NULL,
                            next_attempt_at > now() + interval '7190 seconds'
                            FROM ourisul_order_notice ORDER BY order_id''').fetchall()
                    self.assertEqual(rows, [(1, False, True), (0, False, False)])

                def test_synthetic_sender_stale_attempt_cannot_change_new_lease(self):
                    test_webhook = 'https://hooks.slack.com/services/TEST/TEST/SYNTHETIC'
                    with patch.dict(os.environ, {'SYNTHETIC_ORDER_NOTIFICATIONS_ENABLED': 'true',
                                                 'SLACK_TEST_ORDER_WEBHOOK_URL': test_webhook}):
                        for old_post_succeeds in (True, False):
                            with self.subTest(old_post_succeeds=old_post_succeeds):
                                with cafe24.database() as conn:
                                    conn.execute('TRUNCATE ourisul_test_order_item, ourisul_test_order_event, '
                                                 'ourisul_test_order_state, ourisul_test_orders, '
                                                 'ourisul_order_notice')
                                order_id = 'TEST-' + secrets.token_hex(16)
                                self.assertTrue(test_orders.record_test_order(order_id))

                                def reclaim(_url, **_kwargs):
                                    with cafe24.database() as conn:
                                        conn.execute('''UPDATE ourisul_order_notice
                                            SET lease_until = now() - interval '1 second'
                                            WHERE source = 'synthetic' AND order_id = %s''', (order_id,))
                                    newer = notices._claim(cafe24.database, synthetic=True, order_id=order_id)
                                    self.assertEqual(newer[1], order_id)
                                    self.assertEqual(newer[5], 2)
                                    if old_post_succeeds:
                                        return response()
                                    raise requests.Timeout('synthetic stale attempt')

                                result = notices.deliver_synthetic_pending(cafe24.database, order_id,
                                                                          post=reclaim)
                                self.assertEqual(result, {'delivered': 0, 'failed': 0})
                                with cafe24.database() as conn:
                                    row = conn.execute('''SELECT attempts, delivered_at,
                                        lease_until > now(), next_attempt_at <= now()
                                        FROM ourisul_order_notice WHERE source = 'synthetic'
                                        AND order_id = %s''', (order_id,)).fetchone()
                                self.assertEqual(row, (2, None, True, True))

                def test_synthetic_sender_requires_exact_ready_id(self):
                    older = 'TEST-' + secrets.token_hex(16)
                    selected = 'TEST-' + secrets.token_hex(16)
                    orphan = 'TEST-' + secrets.token_hex(16)
                    self.assertTrue(test_orders.record_test_order(older))
                    self.assertTrue(test_orders.record_test_order(selected))
                    for source in ('cafe24', 'coupang'):
                        self.assertEqual(notices.record_orders(source, [{
                            'order_id': 'VERIFY-' + source, 'status': 'N10',
                            'ordered_at': '2026-09-29T00:00:00Z', 'item_count': 1,
                        }], cafe24.database), 1)
                    with cafe24.database() as conn:
                        conn.execute('''INSERT INTO ourisul_order_notice
                            (source, order_id, status, ordered_at, item_count)
                            VALUES ('synthetic', %s, 'TEST_CREATED', '2026-09-29T00:00:00Z', 0)''',
                            (orphan,))
                    sender = Mock(return_value=response())
                    with patch.dict(os.environ, {
                        'SYNTHETIC_ORDER_NOTIFICATIONS_ENABLED': 'true',
                        'SLACK_TEST_ORDER_WEBHOOK_URL':
                            'https://hooks.slack.com/services/TEST/TEST/SYNTHETIC',
                        'SLACK_ORDER_WEBHOOK_URL':
                            'https://hooks.slack.com/services/TEST/TEST/REAL',
                    }):
                        with patch.dict(os.environ, {'VERIFY_DATABASE_URL': isolated_dsn,
                                                     'DATABASE_URL': 'postgresql://dummy@localhost/production'}):
                            with patch('sys.stderr', new_callable=io.StringIO):
                                with self.assertRaises(SystemExit):
                                    send_synthetic_orders.run([])
                                with self.assertRaises(SystemExit):
                                    send_synthetic_orders.run(['--limit', '20'])
                            self.assertEqual(send_synthetic_orders.run(['--pending']),
                                             {'ready': 2, 'deferred': 0, 'leased': 0, 'total': 2})
                            with self.assertRaisesRegex(ValueError, 'Invalid synthetic order ID'):
                                send_synthetic_orders.run(['--send', older.upper()])
                        sender.assert_not_called()
                        missing = 'TEST-' + secrets.token_hex(16)
                        original_send = notices.deliver_synthetic_pending
                        with patch.object(notices, 'deliver_synthetic_pending',
                                          side_effect=lambda connect, order_id: original_send(
                                              connect, order_id, post=sender)) as command_send:
                            with patch.dict(os.environ, {'VERIFY_DATABASE_URL': isolated_dsn,
                                                         'DATABASE_URL': 'postgresql://dummy@localhost/production'}):
                                for order_id in (missing, orphan):
                                    self.assertEqual(send_synthetic_orders.run(['--send', order_id]),
                                                     {'delivered': 0, 'failed': 0})
                                self.assertEqual(send_synthetic_orders.run(['--send', selected]),
                                                 {'delivered': 1, 'failed': 0})
                            self.assertEqual([call.args[1] for call in command_send.call_args_list],
                                             [missing, orphan, selected])
                        self.assertEqual(sender.call_count, 1)
                        self.assertEqual(sender.call_args.kwargs['json'],
                                         {'text': f'[테스트·미운영] {selected}'})
                        self.assertEqual(notices.deliver_synthetic_pending(
                            cafe24.database, selected, post=sender),
                            {'delivered': 0, 'failed': 0})
                        with cafe24.database() as conn:
                            conn.execute('''UPDATE ourisul_order_notice
                                SET lease_until = now() + interval '60 seconds'
                                WHERE source = 'synthetic' AND order_id = %s''', (older,))
                        self.assertEqual(notices.deliver_synthetic_pending(
                            cafe24.database, older, post=sender),
                            {'delivered': 0, 'failed': 0})
                        with cafe24.database() as conn:
                            conn.execute('''UPDATE ourisul_order_notice
                                SET lease_until = now() - interval '1 second',
                                    next_attempt_at = now() + interval '60 seconds'
                                WHERE source = 'synthetic' AND order_id = %s''', (older,))
                        self.assertEqual(notices.deliver_synthetic_pending(
                            cafe24.database, older, post=sender),
                            {'delivered': 0, 'failed': 0})
                        self.assertEqual(sender.call_count, 1)
                        with cafe24.database() as conn:
                            rows = conn.execute('''SELECT source, order_id, attempts,
                                delivered_at IS NOT NULL FROM ourisul_order_notice
                                ORDER BY source, order_id''').fetchall()
                        self.assertEqual(rows, sorted([
                            ('cafe24', 'VERIFY-cafe24', 0, False),
                            ('coupang', 'VERIFY-coupang', 0, False),
                            ('synthetic', older, 0, False),
                            ('synthetic', selected, 1, True),
                            ('synthetic', orphan, 0, False),
                        ]))

                def test_synthetic_pending_classifies_without_claiming(self):
                    ids = {name: 'TEST-' + secrets.token_hex(16) for name in
                           ('ready', 'expired', 'deferred', 'leased', 'leased_deferred', 'delivered')}
                    for order_id in ids.values():
                        self.assertTrue(test_orders.record_test_order(order_id))
                    self.assertEqual(notices.record_orders('cafe24', [{
                        'order_id': 'VERIFY-REAL', 'status': 'N10',
                        'ordered_at': '2026-09-29T00:00:00Z', 'item_count': 1,
                    }], cafe24.database), 1)
                    orphan = 'TEST-' + secrets.token_hex(16)
                    with cafe24.database() as conn:
                        for name in ('expired', 'deferred', 'leased', 'leased_deferred'):
                            conn.execute('''UPDATE ourisul_order_notice SET
                                next_attempt_at = now() + (%s * interval '1 minute'),
                                lease_until = now() + (%s * interval '1 minute')
                                WHERE source = 'synthetic' AND order_id = %s''',
                                (1 if name in ('deferred', 'leased_deferred') else -1,
                                 1 if name in ('leased', 'leased_deferred') else -1, ids[name]))
                        conn.execute('''UPDATE ourisul_order_notice SET delivered_at = now()
                            WHERE source = 'synthetic' AND order_id = %s''', (ids['delivered'],))
                        conn.execute('''INSERT INTO ourisul_order_notice
                            (source, order_id, status, ordered_at, item_count)
                            VALUES ('synthetic', %s, 'TEST_CREATED', '2026-09-29T00:00:00Z', 0),
                                   ('synthetic', 'TEST-NOT-LOWERCASE-HEX', 'TEST_CREATED',
                                    '2026-09-29T00:00:00Z', 0)''', (orphan,))
                        before = conn.execute('''SELECT source, order_id, attempts, delivered_at,
                            next_attempt_at, lease_until FROM ourisul_order_notice ORDER BY source, order_id''').fetchall()
                    with patch.dict(os.environ, {'VERIFY_DATABASE_URL': isolated_dsn,
                                                 'DATABASE_URL': 'postgresql://dummy@localhost/production'}):
                        self.assertEqual(send_synthetic_orders.run(['--pending']),
                                         {'ready': 2, 'deferred': 1, 'leased': 2, 'total': 5})
                    with cafe24.database() as conn:
                        after = conn.execute('''SELECT source, order_id, attempts, delivered_at,
                            next_attempt_at, lease_until FROM ourisul_order_notice ORDER BY source, order_id''').fetchall()
                    self.assertEqual(after, before)

                    # now() is stable within this transaction: equality is leased,
                    # while a retry exactly at now() is ready when its lease expired.
                    with cafe24.database() as conn:
                        conn.execute('''UPDATE ourisul_order_notice SET lease_until = now(),
                            next_attempt_at = now() + interval '1 minute'
                            WHERE source = 'synthetic' AND order_id = %s''', (ids['leased'],))
                        conn.execute('''UPDATE ourisul_order_notice SET lease_until = now() - interval '1 second',
                            next_attempt_at = now()
                            WHERE source = 'synthetic' AND order_id = %s''', (ids['ready'],))

                        @contextmanager
                        def same_connection():
                            yield conn

                        self.assertEqual(notices.synthetic_pending_counts(same_connection),
                                         {'ready': 2, 'deferred': 1, 'leased': 2, 'total': 5})

                def test_synthetic_pending_requires_initialized_tables(self):
                    connection = Mock()
                    connection.__enter__ = Mock(return_value=connection)
                    connection.__exit__ = Mock(return_value=False)
                    connection.execute.side_effect = notices.UndefinedTable()
                    with self.assertRaisesRegex(ValueError, 'not initialized'):
                        notices.synthetic_pending_counts(lambda: connection)

                def test_synthetic_pending_html_is_private_and_read_only(self):
                    path = '/admin/orders/test?view=html'
                    self.assertEqual(self.client.get(path).status_code, 401)
                    with patch.dict(os.environ, {'SYNTHETIC_ORDER_TEST_ENABLED': 'false'}):
                        self.assertEqual(self.get(path).status_code, 404)
                    ids = {state: 'TEST-' + secrets.token_hex(16) for state in
                           ('ready', 'expired', 'deferred', 'leased', 'leased_deferred',
                            'delivered')}
                    for order_id in ids.values():
                        self.assertTrue(test_orders.record_test_order(order_id))
                    orphan = 'TEST-' + secrets.token_hex(16)
                    with cafe24.database() as conn:
                        for state in ('expired', 'deferred', 'leased', 'leased_deferred'):
                            conn.execute('''UPDATE ourisul_order_notice SET
                                next_attempt_at = now() + (%s * interval '1 minute'),
                                lease_until = now() + (%s * interval '1 minute')
                                WHERE source = 'synthetic' AND order_id = %s''',
                                (1 if state in ('deferred', 'leased_deferred') else -1,
                                 1 if state in ('leased', 'leased_deferred') else -1,
                                 ids[state]))
                        conn.execute('''UPDATE ourisul_order_notice SET delivered_at = now()
                            WHERE source = 'synthetic' AND order_id = %s''',
                            (ids['delivered'],))
                        conn.execute('''INSERT INTO ourisul_order_notice
                            (source, order_id, status, ordered_at, item_count)
                            VALUES ('synthetic', %s, 'TEST_CREATED', '2026-10-13T00:00:00Z', 0),
                                   ('cafe24', 'VERIFY-REAL', 'N10', '2026-10-13T00:00:00Z', 1)''',
                            (orphan,))

                    tables = ('ourisul_test_orders', 'ourisul_test_order_state',
                              'ourisul_test_order_event', 'ourisul_order_notice')

                    def snapshot():
                        with cafe24.database() as conn:
                            return tuple(tuple(conn.execute('SELECT * FROM ' + table +
                                                            ' ORDER BY 1').fetchall())
                                         for table in tables)

                    before = snapshot()
                    with patch.object(requests.sessions.Session, 'request',
                                      side_effect=AssertionError('Pending page must not use HTTP')) as http:
                        page = self.get(path)
                        self.assertEqual(page.status_code, 200)
                        html = page.get_data(as_text=True)
                        self.assertIn('<section aria-labelledby="pending-heading">', html)
                        self.assertIn('name="viewport"', html)
                        self.assertIn('<dt>발송 대기 (ready)</dt><dd>2건</dd>', html)
                        self.assertIn('<dt>재시도 대기 (deferred)</dt><dd>1건</dd>', html)
                        self.assertIn('<dt>발송 작업 점유 중 (leased)</dt><dd>2건</dd>', html)
                        self.assertIn('<dt>미전송 합계 (total)</dt><dd>5건</dd>', html)
                        self.assertEqual(page.headers['Cache-Control'], 'no-store')
                        self.assertEqual(page.headers['Referrer-Policy'], 'no-referrer')
                        default = self.get('/admin/orders/test')
                        self.assertEqual(default.status_code, 200)
                        self.assertNotIn('pending-heading', default.get_data(as_text=True))
                        self.assertNotIn('미전송 합계', default.get_data(as_text=True))
                        history = self.get(f'/admin/orders/test/{ids["ready"]}/history')
                        self.assertEqual(history.status_code, 200)
                        self.assertEqual(set(history.json),
                                         {'order_id', 'status', 'version', 'events'})
                        http.assert_not_called()
                    self.assertEqual(snapshot(), before)

                    with cafe24.database() as conn:
                        conn.execute('DROP TABLE ourisul_order_notice')
                    unavailable = self.get(path)
                    self.assertEqual(unavailable.status_code, 503)
                    self.assertEqual(unavailable.headers['Cache-Control'], 'no-store')

                def test_synthetic_exact_inspection_is_read_only(self):
                    ids = {name: 'TEST-' + secrets.token_hex(16) for name in
                           ('ready', 'deferred', 'leased', 'both', 'delivered', 'delivered_both')}
                    for order_id in ids.values():
                        self.assertTrue(test_orders.record_test_order(order_id))
                    orphan = 'TEST-' + secrets.token_hex(16)
                    missing = 'TEST-' + secrets.token_hex(16)
                    with cafe24.database() as conn:
                        conn.execute('''UPDATE ourisul_order_notice SET
                            next_attempt_at = now() + interval '5 minutes'
                            WHERE source = 'synthetic' AND order_id = %s''', (ids['deferred'],))
                        conn.execute('''UPDATE ourisul_order_notice SET
                            lease_until = now() + interval '5 minutes'
                            WHERE source = 'synthetic' AND order_id = %s''', (ids['leased'],))
                        conn.execute('''UPDATE ourisul_order_notice SET
                            next_attempt_at = now() + interval '5 minutes',
                            lease_until = now() + interval '5 minutes'
                            WHERE source = 'synthetic' AND order_id = %s''', (ids['both'],))
                        conn.execute('''UPDATE ourisul_order_notice SET delivered_at = now()
                            WHERE source = 'synthetic' AND order_id = %s''', (ids['delivered'],))
                        conn.execute('''UPDATE ourisul_order_notice SET delivered_at = now(),
                            next_attempt_at = now() + interval '5 minutes',
                            lease_until = now() + interval '5 minutes'
                            WHERE source = 'synthetic' AND order_id = %s''', (ids['delivered_both'],))
                        conn.execute('''INSERT INTO ourisul_order_notice
                            (source, order_id, status, ordered_at, item_count)
                            VALUES ('synthetic', %s, 'TEST_CREATED', '2026-09-29T00:00:00Z', 0),
                                   ('cafe24', %s, 'N10', '2026-09-29T00:00:00Z', 1)''',
                            (orphan, missing))
                        before = conn.execute('''SELECT source, order_id, attempts, delivered_at,
                            next_attempt_at, lease_until FROM ourisul_order_notice
                            ORDER BY source, order_id''').fetchall()
                        before_states = conn.execute('''SELECT *
                            FROM ourisul_test_order_state ORDER BY order_id''').fetchall()
                        before_events = conn.execute('''SELECT *
                            FROM ourisul_test_order_event ORDER BY order_id, version''').fetchall()
                    with patch.dict(os.environ, {'VERIFY_DATABASE_URL': isolated_dsn,
                                                 'DATABASE_URL': 'postgresql://dummy@localhost/production'}), \
                            patch.object(requests.sessions.Session, 'request',
                                         side_effect=AssertionError('Inspection must not use HTTP')) as http_request:
                        for name in ('ready', 'deferred', 'leased', 'both', 'delivered', 'delivered_both'):
                            result = send_synthetic_orders.run(['--inspect', ids[name]])
                            self.assertEqual(result['order_id'], ids[name])
                            self.assertEqual(result['attempts'], 0)
                            expected_state = {'both': 'leased', 'delivered_both': 'delivered'}.get(name, name)
                            self.assertEqual(result['state'], expected_state)
                            if name == 'deferred':
                                self.assertIn('retry_at', result)
                            if name in ('leased', 'both'):
                                self.assertIn('lease_until', result)
                            if name in ('delivered', 'delivered_both'):
                                self.assertIn('delivered_at', result)
                                self.assertNotIn('lease_until', result)
                                self.assertNotIn('retry_at', result)
                        for order_id in (missing, orphan):
                            self.assertEqual(send_synthetic_orders.run(['--inspect', order_id]),
                                             {'order_id': order_id, 'state': 'missing'})
                        with self.assertRaisesRegex(ValueError, 'Invalid synthetic order ID'):
                            send_synthetic_orders.run(['--inspect', missing.upper()])
                        with self.assertRaisesRegex(ValueError, 'Invalid synthetic order ID'):
                            send_synthetic_orders.run(['--inspect', ''])
                        for actions in (['--pending', '--inspect', ids['ready']],
                                        ['--pending', '--send', ids['ready']],
                                        ['--inspect', ids['ready'], '--send', ids['ready']]):
                            with patch('sys.stderr', new_callable=io.StringIO):
                                with self.assertRaises(SystemExit) as rejected:
                                    send_synthetic_orders.run(actions)
                            self.assertEqual(rejected.exception.code, 2)
                        http_request.assert_not_called()
                    with cafe24.database() as conn:
                        after = conn.execute('''SELECT source, order_id, attempts, delivered_at,
                            next_attempt_at, lease_until FROM ourisul_order_notice
                            ORDER BY source, order_id''').fetchall()
                        after_states = conn.execute('''SELECT *
                            FROM ourisul_test_order_state ORDER BY order_id''').fetchall()
                        after_events = conn.execute('''SELECT *
                            FROM ourisul_test_order_event ORDER BY order_id, version''').fetchall()
                    self.assertEqual(after, before)
                    self.assertEqual(after_states, before_states)
                    self.assertEqual(after_events, before_events)

                def test_synthetic_inspection_lease_at_now_is_active(self):
                    order_id = 'TEST-' + secrets.token_hex(16)
                    self.assertTrue(test_orders.record_test_order(order_id))
                    # PostgreSQL now() is transaction-stable, so this checks equality
                    # instead of racing two wall-clock reads across transactions.
                    conn = cafe24.database()
                    try:
                        conn.execute('''UPDATE ourisul_order_notice SET lease_until = now(),
                            next_attempt_at = now() + interval '5 minutes'
                            WHERE source = 'synthetic' AND order_id = %s''', (order_id,))
                        with patch.object(requests.sessions.Session, 'request',
                                          side_effect=AssertionError('Inspection must not use HTTP')) as http_request:
                            result = notices.synthetic_notice_status(lambda: conn, order_id)
                            http_request.assert_not_called()
                        self.assertEqual(result['state'], 'leased')
                        self.assertIn('lease_until', result)
                        self.assertNotIn('retry_at', result)
                    finally:
                        conn.close()

                def test_synthetic_inspection_requires_initialized_tables(self):
                    connection = Mock()
                    connection.__enter__ = Mock(return_value=connection)
                    connection.__exit__ = Mock(return_value=False)
                    connection.execute.side_effect = notices.UndefinedTable()
                    with self.assertRaisesRegex(ValueError, 'not initialized'):
                        notices.synthetic_notice_status(
                            lambda: connection, 'TEST-' + secrets.token_hex(16))

                def test_synthetic_sender_cli_rejects_missing_or_unsafe_database(self):
                    with patch.dict(os.environ, {'VERIFY_DATABASE_URL': ''}):
                        with self.assertRaisesRegex(ValueError, 'VERIFY_DATABASE_URL is required'):
                            send_synthetic_orders.run(['--pending'])
                    with patch.dict(os.environ, {'VERIFY_DATABASE_URL':
                                                 'postgresql://verify@localhost/ourisul'}):
                        with self.assertRaisesRegex(ValueError, 'disposable test/verify'):
                            send_synthetic_orders.run(['--pending'])
                    with patch.dict(os.environ, {'VERIFY_DATABASE_URL': isolated_dsn}):
                        with self.assertRaisesRegex(ValueError, 'must differ'):
                            send_synthetic_orders.run(['--pending'])

                def test_synthetic_sender_rejects_ambiguous_database_hosts_before_connect(self):
                    production = 'postgresql://prod@localhost/ourisul_test'
                    verify = 'postgresql://verify@distinct.invalid/ourisul_test'
                    unsafe = (
                        (verify + '?hostaddr=127.0.0.1', {}),
                        ('postgresql://verify@distinct.invalid,localhost/ourisul_test', {}),
                        (verify, {'PGHOSTADDR': '127.0.0.1'}),
                        (verify, {'PGSERVICE': 'unexpected-service'}),
                        (verify, {'PGPORT': '5433'}),
                    )
                    with patch.object(send_synthetic_orders.psycopg, 'connect',
                                      side_effect=AssertionError('Database connection attempted')) as connect:
                        for dsn, defaults in unsafe:
                            with self.subTest(dsn=dsn, defaults=defaults), patch.dict(os.environ, {
                                'VERIFY_DATABASE_URL': dsn, 'DATABASE_URL': production, **defaults,
                            }, clear=True):
                                with self.assertRaisesRegex(ValueError, 'one explicit host without target overrides'):
                                    send_synthetic_orders.run(['--pending'])
                        with patch.dict(os.environ, {
                            'VERIFY_DATABASE_URL': 'postgresql://verify@distinct.invalid:5432/ourisul_test',
                            'DATABASE_URL': production, 'PGPORT': '5433',
                        }, clear=True):
                            self.assertTrue(callable(send_synthetic_orders._verify_database()))
                        for production_dsn in (
                            'postgresql://prod@distinct.invalid/ourisul_test?hostaddr=127.0.0.1',
                            'postgresql://prod@distinct.invalid,localhost/ourisul_test',
                            'postgresql://prod@distinct.invalid/ourisul_test?service=unexpected-service',
                        ):
                            with self.subTest(production_dsn=production_dsn), patch.dict(os.environ, {
                                'VERIFY_DATABASE_URL': 'postgresql://verify@localhost/ourisul_test',
                                'DATABASE_URL': production_dsn,
                            }, clear=True):
                                with self.assertRaisesRegex(ValueError, 'DATABASE_URL target is ambiguous'):
                                    send_synthetic_orders.run(['--pending'])
                        with patch.dict(os.environ, {
                            'VERIFY_DATABASE_URL': 'postgresql://verify@localhost:5433/ourisul_test',
                            'DATABASE_URL': production, 'PGPORT': '5433',
                        }, clear=True):
                            with self.assertRaisesRegex(ValueError, 'must differ'):
                                send_synthetic_orders.run(['--pending'])
                        connect.assert_not_called()

                def test_payment_amount_approval_and_duplicate(self):
                    order = self.create_payment()
                    args = {'orderId': order, 'paymentKey': 'synthetic-key', 'amount': '999'}
                    self.assertEqual(self.get('/admin/payments/test/success', query_string=args).status_code, 400)
                    args['amount'] = '1000'
                    payload = {'orderId': order, 'paymentKey': 'synthetic-key', 'totalAmount': 1000, 'status': 'DONE'}
                    with patch.object(direct_checkout.requests, 'post', return_value=response(payload)) as confirm:
                        self.assertEqual(self.get('/admin/payments/test/success', query_string=args).status_code, 200)
                        self.assertEqual(self.get('/admin/payments/test/success', query_string=args).status_code, 200)
                        self.assertEqual(confirm.call_count, 1)
                        self.assertEqual(confirm.call_args.kwargs['headers']['Idempotency-Key'], order)
                    with cafe24.database() as conn:
                        self.assertEqual(conn.execute('SELECT status, amount FROM ourisul_test_payments').fetchall(), [('DONE', 1000)])
                    args['paymentKey'] = 'different-key'
                    self.assertEqual(self.get('/admin/payments/test/success', query_string=args).status_code, 409)

                def test_payment_timeout_reconciliation(self):
                    order = self.create_payment()
                    args = {'orderId': order, 'paymentKey': 'timeout-key', 'amount': '1000'}
                    payload = {'orderId': order, 'paymentKey': 'timeout-key', 'totalAmount': 1000, 'status': 'DONE'}
                    with patch.object(direct_checkout.requests, 'post', side_effect=requests.Timeout), patch.object(
                            direct_checkout.requests, 'get', return_value=response(payload)) as lookup:
                        self.assertEqual(self.get('/admin/payments/test/success', query_string=args).status_code, 200)
                        self.assertEqual(lookup.call_count, 1)

                def test_outbox_real_sql_dedup_retry_and_delivery(self):
                    batch = [{'order_id': 'VERIFY-1', 'status': 'N10', 'ordered_at': '2026-09-29T00:00:00Z',
                              'item_count': 1, 'buyer_email': 'never-forward@example.invalid'}]
                    self.assertEqual(notices.record_orders('cafe24', batch, cafe24.database), 1)
                    self.assertEqual(notices.record_orders('cafe24', batch, cafe24.database), 0)
                    webhook = 'https://hooks.slack.com/services/TEST/TEST/TEST'
                    failed = Mock(side_effect=requests.Timeout)
                    self.assertEqual(notices.deliver_pending(cafe24.database, webhook, post=failed),
                                     {'delivered': 0, 'failed': 1})
                    with cafe24.database() as conn:
                        row = conn.execute('SELECT attempts, delivered_at, next_attempt_at > now(), lease_until FROM ourisul_order_notice').fetchone()
                        self.assertEqual(row, (1, None, True, None))
                        conn.execute("UPDATE ourisul_order_notice SET next_attempt_at=now()-interval '1 second'")
                    delivered = Mock(return_value=response())
                    self.assertEqual(notices.deliver_pending(cafe24.database, webhook, post=delivered),
                                     {'delivered': 1, 'failed': 0})
                    self.assertNotIn('buyer_email', str(delivered.call_args))
                    self.assertNotIn('never-forward', str(delivered.call_args))
                    self.assertEqual(notices.deliver_pending(cafe24.database, webhook, post=delivered),
                                     {'delivered': 0, 'failed': 0})
                    self.assertEqual(delivered.call_count, 1)
                    with cafe24.database() as conn:
                        self.assertEqual(conn.execute('SELECT attempts, delivered_at IS NOT NULL FROM ourisul_order_notice').fetchone(), (2, True))

                def test_channel_inbox_is_private_bounded_historical_and_read_only(self):
                    path = '/admin/orders/channels'
                    self.assertEqual(self.client.get(path).status_code, 401)
                    self.assertIn('저장된 채널 주문 기록이 없습니다.',
                                  self.get(path).get_data(as_text=True))
                    stamp = datetime(2026, 10, 1, tzinfo=timezone.utc)
                    with cafe24.database() as conn:
                        for i in range(27):
                            conn.execute('''INSERT INTO ourisul_order_notice
                                (source, order_id, status, ordered_at, item_count, created_at)
                                VALUES (%s, %s, %s, %s, 0, %s)''',
                                ('cafe24' if i % 2 else 'coupang', f'INBOX-{i:02}',
                                 '<script>alert(1)</script>' if i == 26 else 'FIRST',
                                 '2026-10-01T00:00:00Z', stamp))
                        conn.execute('''INSERT INTO ourisul_order_notice
                            (source, order_id, status, ordered_at, item_count, created_at)
                            VALUES ('synthetic', 'TEST-inbox', 'TEST', '2026-10-01', 0, %s)''', (stamp,))
                    self.assertEqual(notices.record_orders('cafe24', [{
                        'order_id': 'INBOX-25', 'status': 'CHANGED',
                        'ordered_at': '2026-10-02T00:00:00Z', 'item_count': 9,
                    }], cafe24.database), 0)
                    for status in ('PACKED', 'REVIEW', 'CHANGED_AGAIN'):
                        self.assertEqual(notices.record_orders('cafe24', [{
                            'order_id': 'INBOX-25', 'status': status,
                            'ordered_at': '2026-10-02T00:00:00Z', 'item_count': 9,
                        }], cafe24.database), 0)
                    with cafe24.database() as conn:
                        conn.execute('''INSERT INTO ourisul_channel_order_state
                            (source, order_id, status, observed_at) VALUES
                            ('coupang', 'INBOX-26', %s, %s)''',
                            ('<img src=x onerror=alert(2)>', stamp))
                        conn.execute('''INSERT INTO ourisul_channel_order_event
                            (source, order_id, status, observed_at) VALUES
                            ('coupang', 'INBOX-26', %s, %s)''',
                            ('<img src=x onerror=alert(2)>', stamp))
                        before = conn.execute('''SELECT source, order_id, status, ordered_at, item_count,
                            created_at, delivered_at, attempts, next_attempt_at, lease_until
                            FROM ourisul_order_notice ORDER BY source, order_id''').fetchall()
                        observations_before = [conn.execute('SELECT * FROM ' + table +
                            ' ORDER BY source, order_id' + (', id' if table.endswith('event') else '')).fetchall()
                            for table in ('ourisul_channel_order_state', 'ourisul_channel_order_event')]
                    first = self.get(path)
                    self.assertEqual(first.status_code, 200)
                    self.assertEqual(first.headers['Cache-Control'], 'no-store')
                    self.assertEqual(first.headers['Referrer-Policy'], 'no-referrer')
                    html = first.get_data(as_text=True)
                    self.assertIn('최초 수집 당시', html)
                    self.assertIn('지금 채널의 최신 상태를 보장하지 않습니다', html)
                    self.assertIn('결제·출고·배송의 실제 진행이나 완료를 증명하지 않습니다', html)
                    self.assertIn('CHANGED_AGAIN', html)
                    self.assertIn('REVIEW', html)
                    self.assertIn('PACKED', html)
                    self.assertNotIn('<li>CHANGED ', html)
                    self.assertEqual(html.count('<li>'), 4)
                    self.assertLess(html.index('CHANGED_AGAIN'), html.index('REVIEW'))
                    self.assertLess(html.index('REVIEW'), html.index('PACKED'))
                    self.assertIn('수집 이력 없음', html)
                    self.assertEqual(html.count('<tr><td>'), 25)
                    self.assertNotIn('TEST-inbox', html)
                    self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', html)
                    self.assertNotIn('<script>alert(1)</script>', html)
                    self.assertIn('&lt;img src=x onerror=alert(2)&gt;', html)
                    self.assertNotIn('<img src=x onerror=alert(2)>', html)
                    from html import unescape
                    link = re.search(r'<a href="([^"]+)">이전 기록 보기 →</a>', html)
                    self.assertIsNotNone(link)
                    second = self.get(unescape(link.group(1)))
                    self.assertEqual(second.status_code, 200)
                    self.assertEqual(second.get_data(as_text=True).count('<tr><td>'), 2)
                    self.assertNotIn('이전 기록 보기 →', second.get_data(as_text=True))
                    first_ids = re.findall(r'<td><a [^>]+>(INBOX-\d\d)</a></td>', html)
                    second_ids = re.findall(r'<td><a [^>]+>(INBOX-\d\d)</a></td>',
                                             second.get_data(as_text=True))
                    self.assertEqual(len(first_ids), 25)
                    self.assertEqual(len(second_ids), 2)
                    self.assertEqual(set(first_ids + second_ids), {f'INBOX-{i:02}' for i in range(27)})
                    self.assertEqual(len(set(first_ids + second_ids)), 27)
                    self.assertEqual(self.get(path, query_string={'cursor': 'bad'}).status_code, 400)
                    self.assertEqual(self.get(path + '?cursor=a&cursor=b').status_code, 400)
                    self.assertEqual(self.get(path + '?cursor=').status_code, 400)
                    self.assertEqual(self.get(path + '?limit=1000').status_code, 400)
                    with cafe24.database() as conn:
                        after = conn.execute('''SELECT source, order_id, status, ordered_at, item_count,
                            created_at, delivered_at, attempts, next_attempt_at, lease_until
                            FROM ourisul_order_notice ORDER BY source, order_id''').fetchall()
                        observations_after = [conn.execute('SELECT * FROM ' + table +
                            ' ORDER BY source, order_id' + (', id' if table.endswith('event') else '')).fetchall()
                            for table in ('ourisul_channel_order_state', 'ourisul_channel_order_event')]
                    self.assertEqual(before, after)
                    self.assertEqual(observations_before, observations_after)
                    with cafe24.database() as conn:
                        conn.execute('DROP TABLE ourisul_channel_order_event, ourisul_channel_order_state')
                    missing_ledger = self.get(path)
                    self.assertEqual(missing_ledger.status_code, 200)
                    self.assertIn('수집 기록 저장소를 확인할 수 없음', missing_ledger.get_data(as_text=True))
                    self.assertEqual(missing_ledger.headers['Cache-Control'], 'no-store')
                    with cafe24.database() as conn:
                        conn.execute('TRUNCATE ourisul_order_notice')
                    self.assertIn('저장된 채널 주문 기록이 없습니다.',
                                  self.get(path).get_data(as_text=True))
                    with cafe24.database() as conn:
                        conn.execute('DROP TABLE ourisul_order_notice')
                    self.assertEqual(self.get(path).status_code, 503)
                    with cafe24.database() as conn:
                        self.assertIsNone(conn.execute("SELECT to_regclass('ourisul_order_notice')").fetchone()[0])

                def test_channel_inbox_exact_saved_order_lookup(self):
                    path = '/admin/orders/channels'
                    stamp = datetime(2026, 10, 1, tzinfo=timezone.utc)
                    with cafe24.database() as conn:
                        for i in range(27):
                            conn.execute('''INSERT INTO ourisul_order_notice
                                (source, order_id, status, ordered_at, item_count, created_at)
                                VALUES ('cafe24', %s, 'FIRST', %s, 0, %s)''',
                                (f'LOOKUP-{i:02}', '2026-10-01T00:00:00Z', stamp))
                        for source, status in (('cafe24', 'CAFE-FIRST'),
                                               ('coupang', 'COUPANG-FIRST'),
                                               ('synthetic', 'TEST-FIRST')):
                            conn.execute('''INSERT INTO ourisul_order_notice
                                (source, order_id, status, ordered_at, item_count, created_at)
                                VALUES (%s, 'SHARED-ID', %s, %s, 0, %s)''',
                                (source, status, '2026-10-01T00:00:00Z', stamp))
                        before = conn.execute('''SELECT source, order_id, status, created_at
                            FROM ourisul_order_notice ORDER BY source, order_id''').fetchall()
                    for status in ('CAFE-OBSERVED', 'CAFE-CHANGED'):
                        self.assertEqual(notices.record_orders('cafe24', [{
                            'order_id': 'SHARED-ID', 'status': status,
                            'ordered_at': '2026-10-02T00:00:00Z', 'item_count': 1,
                        }], cafe24.database), 0)
                    query = {'source': 'cafe24', 'order_id': 'SHARED-ID'}
                    self.assertEqual(self.client.get(path, query_string=query).status_code, 401)
                    older = self.get(path, query_string={'source': 'cafe24', 'order_id': 'LOOKUP-00'})
                    self.assertEqual(older.status_code, 200)
                    self.assertEqual(older.get_data(as_text=True).count('<tr><td>'), 1)
                    self.assertIn('LOOKUP-00', older.get_data(as_text=True))
                    cafe = self.get(path, query_string=query)
                    html = cafe.get_data(as_text=True)
                    self.assertEqual(cafe.status_code, 200)
                    self.assertEqual(cafe.headers['Cache-Control'], 'no-store')
                    self.assertEqual(cafe.headers['Referrer-Policy'], 'no-referrer')
                    self.assertIn('CAFE-FIRST', html)
                    self.assertIn('CAFE-CHANGED', html)
                    self.assertIn('CAFE-OBSERVED', html)
                    self.assertEqual(html.count('<tr><td>'), 1)
                    self.assertNotIn('COUPANG-FIRST', html)
                    self.assertNotIn('TEST-FIRST', html)
                    other = self.get(path, query_string={'source': 'coupang', 'order_id': 'SHARED-ID'})
                    self.assertIn('COUPANG-FIRST', other.get_data(as_text=True))
                    self.assertNotIn('CAFE-CHANGED', other.get_data(as_text=True))
                    missing = self.get(path, query_string={'source': 'coupang', 'order_id': 'LOOKUP-00'})
                    self.assertEqual(missing.status_code, 200)
                    self.assertIn('일치하는 저장 기록이 없습니다', missing.get_data(as_text=True))
                    self.assertNotIn('LOOKUP-00</a>', missing.get_data(as_text=True))
                    import channel_inbox
                    with patch.object(channel_inbox, 'saved_orders',
                                      side_effect=psycopg.OperationalError('private database diagnostic')):
                        unavailable = self.get(path, query_string=query)
                    self.assertEqual(unavailable.status_code, 503)
                    self.assertIn('source=cafe24', unavailable.get_data(as_text=True))
                    self.assertIn('order_id=SHARED-ID', unavailable.get_data(as_text=True))
                    self.assertNotIn('private database diagnostic', unavailable.get_data(as_text=True))
                    for args in (
                        {'source': 'synthetic', 'order_id': 'SHARED-ID'},
                        {'source': 'cafe24', 'order_id': ''},
                        {'source': 'cafe24', 'order_id': "' OR 1=1 --"},
                        {'source': 'cafe24', 'order_id': 'X' * 81},
                        {'source': 'cafe24', 'order_id': 'SHARED-ID', 'cursor': 'a'},
                        {'order_id': 'SHARED-ID'},
                    ):
                        with self.subTest(args=args):
                            self.assertEqual(self.get(path, query_string=args).status_code, 400)
                    self.assertEqual(self.get(path + '?source=cafe24&source=coupang&order_id=SHARED-ID').status_code, 400)
                    self.assertEqual(self.get(path + '?source=cafe24&order_id=SHARED-ID&order_id=SHARED-ID').status_code, 400)
                    with cafe24.database() as conn:
                        after = conn.execute('''SELECT source, order_id, status, created_at
                            FROM ourisul_order_notice ORDER BY source, order_id''').fetchall()
                    self.assertEqual(before, after)

                def test_channel_inbox_source_filter_pages_and_recovers(self):
                    import channel_inbox
                    from html import unescape
                    path = '/admin/orders/channels'
                    stamp = datetime(2026, 10, 1, tzinfo=timezone.utc)
                    with cafe24.database() as conn:
                        for i in range(55):
                            conn.execute('''INSERT INTO ourisul_order_notice
                                (source, order_id, status, ordered_at, item_count, created_at)
                                VALUES (%s, %s, 'FIRST', '2026-10-01', 0, %s)''',
                                ('cafe24' if i % 2 else 'coupang', f'FILTER-{i:02}', stamp))
                    first = self.get(path, query_string={'source': 'cafe24'})
                    html = first.get_data(as_text=True)
                    self.assertEqual(first.status_code, 200)
                    self.assertEqual(html.count('<tr><td>'), 25)
                    self.assertNotIn('<tr><td>coupang</td>', html)
                    self.assertIn('aria-current="page">카페24', html)
                    link = re.search(r'<a href="([^"]+)">이전 기록 보기 →</a>', html)
                    self.assertIsNotNone(link)
                    second_path = unescape(link.group(1))
                    self.assertIn('source=cafe24', second_path)
                    second = self.get(second_path)
                    self.assertEqual(second.status_code, 200)
                    self.assertEqual(second.get_data(as_text=True).count('<tr><td>'), 2)
                    self.assertNotIn('<tr><td>coupang</td>', second.get_data(as_text=True))
                    self.assertEqual(len(set(re.findall(r'<td><a [^>]+>(FILTER-\d\d)</a></td>',
                                                        html + second.get_data(as_text=True)))), 27)
                    self.assertIn('source=cafe24', second.get_data(as_text=True))
                    cursor = re.search(r'cursor=([^&"]+)', second_path).group(1)
                    self.assertEqual(self.get(path, query_string={
                        'source': 'coupang', 'cursor': cursor}).status_code, 400)
                    for bad in ('', 'synthetic', 'cafe24%27'):
                        self.assertEqual(self.get(path, query_string={'source': bad}).status_code, 400)
                    self.assertEqual(self.get(path + '?source=cafe24&source=coupang').status_code, 400)
                    self.assertEqual(self.get(path, query_string={
                        'source': 'cafe24', 'order_id': 'FILTER-01', 'cursor': cursor}).status_code, 400)
                    with patch.object(channel_inbox, 'saved_orders',
                                      side_effect=psycopg.OperationalError('private database diagnostic')):
                        failed = self.get(second_path)
                    self.assertEqual(failed.status_code, 503)
                    self.assertIn(second_path.replace('&', '&amp;'), failed.get_data(as_text=True))
                    self.assertNotIn('private database diagnostic', failed.get_data(as_text=True))
                    self.assertEqual(self.get(path, query_string={'source': 'cafe24',
                                                                  'order_id': 'FILTER-01'}).status_code, 200)

                def test_channel_inbox_saved_status_changes_filter(self):
                    from html import unescape
                    path = '/admin/orders/channels'
                    stamp = datetime(2026, 10, 1, tzinfo=timezone.utc)
                    with cafe24.database() as conn:
                        for source in ('cafe24', 'coupang'):
                            for i in range(27):
                                order_id = f'CHANGE-{i:02}'
                                conn.execute('''INSERT INTO ourisul_order_notice
                                    (source, order_id, status, ordered_at, item_count, created_at)
                                    VALUES (%s, %s, 'FIRST', '2026-10-01', 0, %s)''',
                                    (source, order_id, stamp))
                                statuses = ('FIRST', 'SECOND', 'SECOND', 'SECOND', 'SECOND') if i < 26 else ('FIRST', 'FIRST')
                                for status in statuses:
                                    conn.execute('''INSERT INTO ourisul_channel_order_event
                                        (source, order_id, status, observed_at)
                                        VALUES (%s, %s, %s, %s)''',
                                        (source, order_id, status, stamp))
                    first = self.get(path, query_string={'source': 'cafe24', 'changed': '1'})
                    html = first.get_data(as_text=True)
                    self.assertEqual(first.status_code, 200)
                    self.assertEqual(html.count('<tr><td>'), 25)
                    self.assertIn('저장된 상태가 바뀐 주문만', html)
                    self.assertNotIn('<tr><td>coupang</td>', html)
                    self.assertNotIn('CHANGE-26</a>', html)
                    link = re.search(r'<a href="([^"]+)">이전 기록 보기 →</a>', html)
                    self.assertIsNotNone(link)
                    second_path = unescape(link.group(1))
                    self.assertIn('source=cafe24', second_path)
                    self.assertIn('changed=1', second_path)
                    second = self.get(second_path)
                    self.assertEqual(second.status_code, 200)
                    self.assertEqual(second.get_data(as_text=True).count('<tr><td>'), 1)
                    cursor = re.search(r'cursor=([^&]+)', second_path).group(1)
                    for args in ({'cursor': cursor, 'source': 'coupang', 'changed': '1'},
                                 {'cursor': cursor, 'source': 'cafe24'},
                                 {'cursor': cursor, 'changed': '1'},
                                 {'source': 'cafe24', 'order_id': 'CHANGE-00', 'changed': '1'},
                                 {'changed': '0'}, {'changed': '1', 'changed_duplicate': '1'}):
                        self.assertEqual(self.get(path, query_string=args).status_code, 400)
                    self.assertEqual(self.get(path + '?changed=1&changed=1').status_code, 400)
                    with cafe24.database() as conn:
                        conn.execute('DROP TABLE ourisul_channel_order_event, ourisul_channel_order_state')
                    unavailable = self.get(path, query_string={'source': 'cafe24', 'changed': '1'})
                    self.assertEqual(unavailable.status_code, 503)
                    self.assertEqual(unavailable.headers['Cache-Control'], 'no-store')

                def test_channel_inbox_pending_notice_filter(self):
                    from html import unescape
                    import channel_inbox
                    path = '/admin/orders/channels'
                    stamp = datetime(2026, 10, 1, tzinfo=timezone.utc)
                    with cafe24.database() as conn:
                        for source in ('cafe24', 'coupang'):
                            for i in range(28):
                                order_id = f'PENDING-{i:02}'
                                conn.execute('''INSERT INTO ourisul_order_notice
                                    (source, order_id, status, ordered_at, item_count,
                                     created_at, delivered_at)
                                    VALUES (%s, %s, 'FIRST', '2026-10-01', 0, %s, %s)''',
                                    (source, order_id, stamp, stamp if i == 26 else None))
                                for status in ('FIRST', 'SECOND') if i != 25 else ('FIRST',):
                                    conn.execute('''INSERT INTO ourisul_channel_order_event
                                        (source, order_id, status, observed_at)
                                        VALUES (%s, %s, %s, %s)''',
                                        (source, order_id, status, stamp))
                    filters = {'source': 'cafe24', 'changed': '1', 'pending': '1'}
                    first = self.get(path, query_string=filters)
                    html = first.get_data(as_text=True)
                    self.assertEqual(first.status_code, 200)
                    self.assertEqual(html.count('<tr><td>'), 25)
                    self.assertIn('실제 알림 미수신 여부', html)
                    self.assertNotIn('<tr><td>coupang</td>', html)
                    self.assertNotIn('PENDING-25</a>', html)
                    self.assertNotIn('PENDING-26</a>', html)
                    # The next-page cursor must retain the complete filter set.
                    link = re.search(r'<a href="([^"]+)">이전 기록 보기 →</a>', html)
                    self.assertIsNotNone(link)
                    combined_path = unescape(link.group(1))
                    self.assertIn('changed=1', combined_path)
                    self.assertIn('pending=1', combined_path)
                    self.assertEqual(self.get(combined_path).get_data(as_text=True).count('<tr><td>'), 1)
                    pending_only = self.get(path, query_string={'source': 'cafe24', 'pending': '1'})
                    page = pending_only.get_data(as_text=True)
                    self.assertEqual(page.count('<tr><td>'), 25)
                    link = re.search(r'<a href="([^"]+)">이전 기록 보기 →</a>', page)
                    self.assertIsNotNone(link)
                    second_path = unescape(link.group(1))
                    self.assertIn('pending=1', second_path)
                    self.assertIn('source=cafe24', second_path)
                    self.assertEqual(self.get(second_path).get_data(as_text=True).count('<tr><td>'), 2)
                    cursor = re.search(r'cursor=([^&]+)', second_path).group(1)
                    for args in ({'cursor': cursor, 'source': 'coupang', 'pending': '1'},
                                 {'cursor': cursor, 'source': 'cafe24'},
                                 {'cursor': cursor, 'source': 'cafe24', 'changed': '1', 'pending': '1'},
                                 {'source': 'cafe24', 'order_id': 'PENDING-00', 'pending': '1'},
                                 {'pending': '0'}):
                        self.assertEqual(self.get(path, query_string=args).status_code, 400)
                    self.assertEqual(self.get(path + '?pending=1&pending=1').status_code, 400)
                    with patch.object(channel_inbox, 'saved_orders',
                                      side_effect=psycopg.OperationalError('private diagnostic')):
                        failed = self.get(second_path)
                    self.assertEqual(failed.status_code, 503)
                    self.assertIn('pending=1', failed.get_data(as_text=True))
                    self.assertNotIn('private diagnostic', failed.get_data(as_text=True))
                    with cafe24.database() as conn:
                        conn.execute('UPDATE ourisul_order_notice SET delivered_at = %s', (stamp,))
                    empty = self.get(path, query_string=filters)
                    self.assertIn('이 조건에 맞는 저장된 주문 기록이 없습니다', empty.get_data(as_text=True))

                def test_channel_inbox_ready_retry_filter_is_read_only(self):
                    from html import unescape
                    import channel_inbox
                    path = '/admin/orders/channels'
                    with cafe24.database() as conn:
                        for i in range(29):
                            conn.execute('''INSERT INTO ourisul_order_notice
                                (source, order_id, status, ordered_at, item_count,
                                 next_attempt_at, lease_until, delivered_at)
                                VALUES ('cafe24', %s, 'FIRST', '2026-10-01', 0,
                                        now() - interval '1 hour', NULL, NULL)''',
                                (f'READY-{i:02}',))
                        conn.execute('''UPDATE ourisul_order_notice
                            SET next_attempt_at = now() + interval '1 day'
                            WHERE order_id = 'READY-00' ''')
                        conn.execute('''UPDATE ourisul_order_notice
                            SET lease_until = now() + interval '1 day'
                            WHERE order_id = 'READY-01' ''')
                        conn.execute('''UPDATE ourisul_order_notice
                            SET delivered_at = now()
                            WHERE order_id = 'READY-02' ''')
                        conn.execute('''UPDATE ourisul_order_notice
                            SET lease_until = now() - interval '1 hour'
                            WHERE order_id = 'READY-03' ''')
                        before = conn.execute('''SELECT order_id, delivered_at, attempts,
                            next_attempt_at, lease_until FROM ourisul_order_notice
                            WHERE order_id LIKE 'READY-%' ORDER BY order_id''').fetchall()
                    first = self.get(path, query_string={'source': 'cafe24', 'ready': '1'})
                    html = first.get_data(as_text=True)
                    self.assertEqual(first.status_code, 200)
                    self.assertEqual(html.count('<tr><td>'), 25)
                    self.assertIn('현재 재시도 대상', html)
                    self.assertIn('이 화면은 재시도를 실행하지 않습니다', html)
                    for absent in ('READY-00</a>', 'READY-01</a>', 'READY-02</a>'):
                        self.assertNotIn(absent, html)
                    link = re.search(r'<a href="([^"]+)">이전 기록 보기 →</a>', html)
                    self.assertIsNotNone(link)
                    second_path = unescape(link.group(1))
                    self.assertIn('ready=1', second_path)
                    second_html = self.get(second_path).get_data(as_text=True)
                    self.assertEqual(second_html.count('<tr><td>'), 1)
                    self.assertIn('READY-03</a>', second_html)
                    cursor = re.search(r'cursor=([^&]+)', second_path).group(1)
                    for args in ({'cursor': cursor, 'source': 'cafe24'},
                                 {'cursor': cursor, 'source': 'coupang', 'ready': '1'},
                                 {'source': 'cafe24', 'order_id': 'READY-03', 'ready': '1'},
                                 {'ready': '0'}):
                        self.assertEqual(self.get(path, query_string=args).status_code, 400)
                    self.assertEqual(self.get(path + '?ready=1&ready=1').status_code, 400)
                    with patch.object(channel_inbox, 'saved_orders',
                                      side_effect=psycopg.OperationalError('private diagnostic')):
                        failed = self.get(second_path)
                    self.assertEqual(failed.status_code, 503)
                    self.assertIn('ready=1', failed.get_data(as_text=True))
                    self.assertNotIn('private diagnostic', failed.get_data(as_text=True))
                    with patch.object(channel_inbox, 'saved_orders',
                                      side_effect=channel_inbox.ChannelInboxUnavailable):
                        missing_table = self.get(second_path)
                    self.assertEqual(missing_table.status_code, 503)
                    self.assertIn('ready=1', missing_table.get_data(as_text=True))
                    with cafe24.database() as conn:
                        after = conn.execute('''SELECT order_id, delivered_at, attempts,
                            next_attempt_at, lease_until FROM ourisul_order_notice
                            WHERE order_id LIKE 'READY-%' ORDER BY order_id''').fetchall()
                    self.assertEqual(before, after)
                    with cafe24.database() as conn:
                        conn.execute('''UPDATE ourisul_order_notice SET delivered_at = now()
                            WHERE order_id LIKE 'READY-%' ''')
                    empty = self.get(path, query_string={'ready': '1'})
                    self.assertEqual(empty.status_code, 200)
                    self.assertIn('현재 재시도 조건에 맞는 저장된 알림 기록이 없습니다',
                                  empty.get_data(as_text=True))
                    self.assertIn('재시도 조건을 빼고 다시 보기', empty.get_data(as_text=True))

                def test_channel_notice_detail_reads_one_saved_delivery_record(self):
                    import channel_inbox
                    from html import unescape
                    path = '/admin/orders/channels/notice'
                    stamp = datetime(2026, 10, 1, tzinfo=timezone.utc)
                    with cafe24.database() as conn:
                        for source, delivered, attempts in (
                                ('cafe24', None, 2), ('coupang', stamp, 3)):
                            conn.execute('''INSERT INTO ourisul_order_notice
                                (source, order_id, status, ordered_at, item_count,
                                 delivered_at, attempts, next_attempt_at, lease_until)
                                VALUES (%s, 'NOTICE-ONE', 'FIRST', '2026-10-01', 0,
                                        %s, %s, %s, %s)''',
                                (source, delivered, attempts, stamp,
                                 stamp if source == 'cafe24' else None))
                        before = conn.execute('''SELECT source, order_id, delivered_at,
                            attempts, next_attempt_at, lease_until FROM ourisul_order_notice
                            ORDER BY source''').fetchall()
                    query = {'source': 'cafe24', 'order_id': 'NOTICE-ONE'}
                    self.assertEqual(self.client.get(path, query_string=query).status_code, 401)
                    inbox = self.get('/admin/orders/channels').get_data(as_text=True)
                    link = re.search(r'<a href="([^"]+)" aria-label="cafe24 주문 NOTICE-ONE 알림 기록 보기">', inbox)
                    self.assertIsNotNone(link)
                    self.assertEqual(unescape(link.group(1)), path + '?source=cafe24&order_id=NOTICE-ONE')
                    response = self.get(path, query_string=query)
                    html = response.get_data(as_text=True)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.headers['Cache-Control'], 'no-store')
                    self.assertIn('2회', html)
                    self.assertIn('저장된 다음 시도 예정 시각', html)
                    self.assertIn('내부 작업 잠금 만료 시각', html)
                    self.assertIn('실제 Slack 미수신을 증명하지 않으며', html)
                    self.assertNotIn('coupang', html)
                    delivered_page = self.get(path, query_string={
                        'source': 'coupang', 'order_id': 'NOTICE-ONE'}).get_data(as_text=True)
                    self.assertIn('3회', delivered_page)
                    self.assertIn(stamp.isoformat(), delivered_page)
                    self.assertNotIn('저장된 다음 시도 예정 시각', delivered_page)
                    for bad in ({'source': 'synthetic', 'order_id': 'NOTICE-ONE'},
                                {'source': 'cafe24', 'order_id': ''},
                                {'source': 'cafe24', 'order_id': 'NOTICE-ONE', 'pending': '1'},
                                {'order_id': 'NOTICE-ONE'}):
                        self.assertEqual(self.get(path, query_string=bad).status_code, 400)
                    self.assertEqual(self.get(path + '?source=cafe24&source=coupang&order_id=NOTICE-ONE').status_code, 400)
                    missing = self.get(path, query_string={
                        'source': 'cafe24', 'order_id': 'MISSING'})
                    self.assertEqual(missing.status_code, 404)
                    with patch.object(channel_inbox, 'saved_notice',
                                      side_effect=psycopg.OperationalError('private database diagnostic')):
                        unavailable = self.get(path, query_string=query)
                    self.assertEqual(unavailable.status_code, 503)
                    self.assertIn('source=cafe24', unavailable.get_data(as_text=True))
                    self.assertNotIn('private database diagnostic', unavailable.get_data(as_text=True))
                    with cafe24.database() as conn:
                        after = conn.execute('''SELECT source, order_id, delivered_at,
                            attempts, next_attempt_at, lease_until FROM ourisul_order_notice
                            ORDER BY source''').fetchall()
                    self.assertEqual(before, after)

                def test_channel_inbox_history_is_bounded_and_snapshot_consistent(self):
                    import channel_inbox
                    from contextlib import contextmanager
                    item = {'order_id': 'SAME-ID', 'status': 'FIRST',
                            'ordered_at': '2026-10-01T00:00:00Z', 'item_count': 0}
                    notices.record_orders('cafe24', [item], cafe24.database)
                    notices.record_orders('coupang', [item], cafe24.database)
                    with cafe24.database() as conn:
                        conn.execute('''INSERT INTO ourisul_channel_order_event
                            (source, order_id, status, observed_at)
                            SELECT 'cafe24', 'SAME-ID', 'EVENT_' || n, now()
                            FROM generate_series(1, 30) AS n ORDER BY n''')
                        conn.execute('''UPDATE ourisul_channel_order_state SET status = 'EVENT_30'
                            WHERE source = 'cafe24' AND order_id = 'SAME-ID' ''')
                    rows, cursor = channel_inbox.saved_orders(connect=cafe24.database)
                    self.assertIsNone(cursor)
                    self.assertEqual(len(rows), 2)
                    by_source = {row['source']: row for row in rows}
                    self.assertEqual(by_source['coupang']['observed_status'], 'FIRST')
                    self.assertEqual([event['status'] for event in by_source['cafe24']['events']],
                                     ['EVENT_30', 'EVENT_29', 'EVENT_28'])

                    # Commit a concurrent collection after the first snapshot
                    # query, but before the page query on that same connection.
                    @contextmanager
                    def interleaved():
                        with cafe24.database() as conn:
                            class ConnectionProxy:
                                def execute(self, query, params=None):
                                    if 'WITH page AS' in query:
                                        notices.record_orders('cafe24', [{**item, 'status': 'NEW'}],
                                                              cafe24.database)
                                    return conn.execute(query, params)
                            yield ConnectionProxy()

                    old_rows, _ = channel_inbox.saved_orders(connect=interleaved)
                    old_cafe = next(row for row in old_rows if row['source'] == 'cafe24')
                    self.assertEqual(old_cafe['observed_status'], 'EVENT_30')
                    self.assertEqual(old_cafe['events'][0]['status'], 'EVENT_30')
                    new_rows, _ = channel_inbox.saved_orders(connect=cafe24.database)
                    new_cafe = next(row for row in new_rows if row['source'] == 'cafe24')
                    self.assertEqual(new_cafe['observed_status'], 'NEW')
                    self.assertEqual(new_cafe['events'][0]['status'], 'NEW')

                def test_channel_order_history_pages_one_exact_saved_order(self):
                    path = '/admin/orders/channels/history'
                    stamp = datetime(2026, 10, 1, tzinfo=timezone.utc)
                    with cafe24.database() as conn:
                        for source, order_id in (('cafe24', 'HISTORY'),
                                                 ('coupang', 'HISTORY'),
                                                 ('cafe24', 'OTHER')):
                            conn.execute('''INSERT INTO ourisul_order_notice
                                (source, order_id, status, ordered_at, item_count, created_at)
                                VALUES (%s, %s, 'FIRST', %s, 0, %s)''',
                                (source, order_id, '2026-10-01T00:00:00Z', stamp))
                        for n in range(1, 32):
                            conn.execute('''INSERT INTO ourisul_channel_order_event
                                (source, order_id, status, observed_at)
                                VALUES ('cafe24', 'HISTORY', %s, %s)''',
                                (f'CHANGE-{n:02}', stamp))
                        for source, order_id in (('coupang', 'HISTORY'), ('cafe24', 'OTHER')):
                            conn.execute('''INSERT INTO ourisul_channel_order_event
                                (source, order_id, status, observed_at)
                                VALUES (%s, %s, 'PRIVATE-OTHER', %s)''',
                                (source, order_id, stamp))
                    query = {'source': 'cafe24', 'order_id': 'HISTORY'}
                    self.assertEqual(self.client.get(path, query_string=query).status_code, 401)
                    from html import unescape
                    inbox_html = self.get('/admin/orders/channels').get_data(as_text=True)
                    for source in ('cafe24', 'coupang'):
                        row_link = re.search(
                            rf'<tr><td>{source}</td><td><a href="([^"]+)" '
                            rf'aria-label="{source} 주문 HISTORY 수집 기록 보기">HISTORY</a>',
                            inbox_html)
                        self.assertIsNotNone(row_link)
                        target = unescape(row_link.group(1))
                        self.assertIn('source=' + source, target)
                        self.assertIn('order_id=HISTORY', target)
                        self.assertEqual(self.client.get(target).status_code, 401)
                        linked = self.get(target)
                        self.assertEqual(linked.status_code, 200)
                        if source == 'cafe24':
                            self.assertIn('CHANGE-31', linked.get_data(as_text=True))
                        else:
                            self.assertIn('PRIVATE-OTHER', linked.get_data(as_text=True))
                            self.assertNotIn('CHANGE-31', linked.get_data(as_text=True))
                    first = self.get(path, query_string=query)
                    self.assertEqual(first.status_code, 200)
                    self.assertEqual(first.headers['Cache-Control'], 'no-store')
                    self.assertEqual(first.headers['Referrer-Policy'], 'no-referrer')
                    html = first.get_data(as_text=True)
                    self.assertEqual(html.count('<li>'), 25)
                    self.assertIn('CHANGE-31', html)
                    self.assertNotIn('CHANGE-06', html)
                    self.assertNotIn('PRIVATE-OTHER', html)
                    link = re.search(r'<a href="([^"]+)">이전 수집 기록 보기 →</a>', html)
                    self.assertIsNotNone(link)
                    second = self.get(unescape(link.group(1)))
                    older = second.get_data(as_text=True)
                    self.assertEqual(second.status_code, 200)
                    self.assertEqual(older.count('<li>'), 6)
                    self.assertIn('CHANGE-06', older)
                    self.assertIn('CHANGE-01', older)
                    self.assertNotIn('CHANGE-07', older)
                    self.assertNotIn('이전 수집 기록 보기 →', older)
                    cursor = re.search(r'before=([^&"]+)', unescape(link.group(1))).group(1)
                    self.assertEqual(self.get(path, query_string={
                        'source': 'coupang', 'order_id': 'HISTORY', 'before': cursor}).status_code, 400)
                    self.assertEqual(self.get(path, query_string={
                        'source': 'cafe24', 'order_id': 'OTHER', 'before': cursor}).status_code, 400)
                    self.assertEqual(self.get(path, query_string={
                        'source': 'cafe24', 'order_id': 'MISSING'}).status_code, 404)
                    import channel_inbox
                    with patch.object(channel_inbox, 'saved_history',
                                      side_effect=psycopg.OperationalError('private diagnostic')):
                        failed = self.get(unescape(link.group(1)))
                    self.assertEqual(failed.status_code, 503)
                    self.assertIn('before=' + cursor, failed.get_data(as_text=True))
                    self.assertNotIn('private diagnostic', failed.get_data(as_text=True))
                    for bad in ('?source=cafe24&order_id=HISTORY&before=0',
                                '?source=cafe24&order_id=HISTORY&before=-1',
                                '?source=cafe24&order_id=HISTORY&before=1&before=2',
                                '?source=cafe24&order_id=HISTORY&other=1',
                                '?source=synthetic&order_id=HISTORY'):
                        self.assertEqual(self.get(path + bad).status_code, 400)
                    self.assertEqual(self.get(path + '?source=cafe24&source=coupang&order_id=HISTORY').status_code, 400)
                    self.assertEqual(self.get(path + '?source=cafe24&order_id=HISTORY&order_id=HISTORY').status_code, 400)

                def test_channel_inbox_database_recovery_keeps_cursor_and_rows(self):
                    import channel_inbox
                    from contextlib import contextmanager
                    from html import unescape

                    stamp = datetime(2026, 10, 1, tzinfo=timezone.utc)
                    with cafe24.database() as conn:
                        for i in range(26):
                            conn.execute('''INSERT INTO ourisul_order_notice
                                (source, order_id, status, ordered_at, item_count, created_at)
                                VALUES ('cafe24', %s, 'FIRST', '2026-10-01', 0, %s)''',
                                (f'RECOVERY-{i:02}', stamp))

                    def saved_rows():
                        with cafe24.database() as conn:
                            return tuple(conn.execute('SELECT * FROM ' + table + ' ORDER BY ' + order).fetchall()
                                         for table, order in (
                                             ('ourisul_order_notice', 'source, order_id'),
                                             ('ourisul_channel_order_state', 'source, order_id'),
                                             ('ourisul_channel_order_event', 'id')))

                    before = saved_rows()
                    first = self.get('/admin/orders/channels').get_data(as_text=True)
                    cursor = unescape(re.search(r'href="[^"]*cursor=([^"]+)"', first).group(1))
                    original = channel_inbox.saved_orders

                    @contextmanager
                    def failing_connect():
                        raise psycopg.OperationalError('private database diagnostic')
                        yield

                    @contextmanager
                    def failing_read():
                        with cafe24.database() as conn:
                            class ConnectionProxy:
                                def execute(self, query, params=None):
                                    if 'WITH page AS' in query:
                                        raise psycopg.OperationalError('private database diagnostic')
                                    return conn.execute(query, params)
                            yield ConnectionProxy()

                    for page_cursor in (None, cursor):
                        path = '/admin/orders/channels'
                        if page_cursor:
                            path += '?cursor=' + page_cursor
                        for failure in (failing_connect, failing_read):
                            with patch.object(channel_inbox, 'saved_orders',
                                              side_effect=lambda selected, **kwargs: original(selected, connect=failure, **kwargs)):
                                result = self.get(path)
                            self.assertEqual(result.status_code, 503)
                            self.assertEqual(result.headers['Cache-Control'], 'no-store')
                            self.assertEqual(result.headers['Referrer-Policy'], 'no-referrer')
                            html = result.get_data(as_text=True)
                            self.assertIn('저장소 연결에 문제가 있어', html)
                            self.assertNotIn('private database diagnostic', html)
                            self.assertNotIn('저장된 채널 주문 기록이 없습니다', html)
                            retry = re.search(r'<a href="([^"]+)">이 페이지 다시 시도</a>', html)
                            self.assertIsNotNone(retry)
                            self.assertEqual(unescape(retry.group(1)), path)
                            self.assertIn('처음 기록으로 돌아가기', html)
                            self.assertEqual(self.get(unescape(retry.group(1))).status_code, 200)
                            self.assertEqual(saved_rows(), before)

                    self.assertEqual(self.get('/admin/orders/channels?cursor=bad').status_code, 400)

                def test_network_default_deny(self):
                    with self.assertRaisesRegex(AssertionError, 'Unexpected external HTTP'):
                        requests.get('https://example.invalid/')

                def test_taste_explorer_unified_editorial_ranking_without_provider_access(self):
                    from app import TASTE_QUESTIONS, TASTE_STYLES, TASTE_WEIGHTS, rank_taste_styles
                    keys = tuple(question[0] for question in TASTE_QUESTIONS)
                    with patch('app.products_for_page', side_effect=AssertionError('catalog accessed')), patch.object(
                            cafe24, 'database', side_effect=AssertionError('database accessed')):
                        landing = self.get('/taste-explorer')
                        self.assertEqual(landing.status_code, 200)
                        text = landing.get_data(as_text=True)
                        self.assertIn('위스키·맥주·와인·전통주', text)
                        self.assertNotIn('name="category"', text)
                        self.assertNotIn('taste-categories', text.split('<main id="main">', 1)[1])
                        self.assertIn('href="/taste-explorer"', self.get('/about').get_data(as_text=True))
                        self.assertEqual(text.count('<fieldset id="taste-question-'), 7)
                        self.assertEqual(text.count('type="radio"'), sum(len(q[2]) for q in TASTE_QUESTIONS))
                        self.assertEqual(text.count(' required '), sum(len(q[2]) for q in TASTE_QUESTIONS))
                        self.assertIn('action="/taste-explorer#taste-result"', text)
                        self.assertNotIn('name="style"', text)
                        self.assertEqual(len(TASTE_STYLES), 28)
                        self.assertEqual(len({style['key'] for style in TASTE_STYLES}), 28)
                        self.assertEqual({style['category'] for style in TASTE_STYLES},
                                         {'위스키', '맥주', '와인', '전통주'})
                        for style in TASTE_STYLES:
                            self.assertEqual(len(style['profile']), len(keys))
                            self.assertTrue(all(style[field] for field in ('character', 'explore', 'compare')))
                            self.assertTrue(all(feature in {option[0] for option in question[2]}
                                                for feature, question in zip(style['profile'], TASTE_QUESTIONS)))
                        first_place = set()
                        tied_top = 0
                        cutoff_ties = 0
                        for answers in product(*(tuple(option[0] for option in question[2])
                                                 for question in TASTE_QUESTIONS)):
                            # Independent reference computation, avoiding the ranking helper under test.
                            expected = sorted(TASTE_STYLES, key=lambda style: (
                                -sum(weight for selected, feature, weight in zip(
                                    answers, style['profile'], TASTE_WEIGHTS) if selected == feature), style['key']))
                            actual = [row[1] for row in rank_taste_styles(answers)]
                            self.assertEqual(actual, expected)
                            first_place.add(actual[0]['key'])
                            top_score = rank_taste_styles(answers)[0][0]
                            tied_top += sum(score == top_score for score, _ in rank_taste_styles(answers)) > 1
                            cutoff_ties += rank_taste_styles(answers)[2][0] == rank_taste_styles(answers)[3][0]
                        self.assertEqual(first_place, {style['key'] for style in TASTE_STYLES})
                        self.assertGreater(tied_top, 0)
                        self.assertGreater(cutoff_ties, 0)
                        # Golden examples selected by editorial expectation, rather than a computed result.
                        golden = (
                            (('smoke', 'dry', 'full', 'soft', 'pronounced', 'clear', 'long'), '피트 위스키'),
                            (('roast', 'dry', 'medium', 'soft', 'pronounced', 'creamy', 'long'), '드라이 스타우트'),
                            (('fruit', 'dry', 'light', 'bright', 'low', 'bubbly', 'clean'), '브뤼 스파클링 와인'),
                            (('grain', 'round', 'medium', 'bright', 'low', 'creamy', 'clean'), '탁주'),
                            (('spice', 'round', 'full', 'soft', 'low', 'clear', 'long'), '버번'),
                            (('fruit', 'dry', 'light', 'soft', 'low', 'clear', 'clean'), '과일 향 몰트 위스키'),
                        )
                        for answers, expected_name in golden:
                            page = self.get('/taste-explorer', query_string=dict(zip(keys, answers)))
                            self.assertEqual(page.status_code, 200)
                            self.assertEqual(page.headers['Cache-Control'], 'no-store')
                            result = page.get_data(as_text=True).split('id="taste-result"', 1)[1].split('</main>', 1)[0]
                            self.assertIn('role="region"', result)
                            self.assertIn('tabindex="-1"', result)
                            self.assertIn('먼저 살펴볼 스타일: ' + expected_name, result)
                            self.assertEqual(result.count('class="taste-style"'), 3)
                            self.assertIn('답과 겹친 감각:', result)
                            self.assertIn('비교해 볼 점', result)
                            self.assertIn('특정 상품, 구매 가능 여부나 측정된 적합도를 뜻하지 않습니다.', result)
                            self.assertIn('현재 소개 문구로 감각을 확인한 우리술 상품이 없어', result)
                            self.assertNotIn('href="/products', result)
                        # Top and cutoff ties are disclosed, including the omitted fourth profile.
                        tied = self.get('/taste-explorer', query_string=dict(zip(keys,
                            ('fruit', 'dry', 'light', 'soft', 'low', 'clear', 'clean')))).get_data(as_text=True)
                        self.assertIn('같은 점수의 다른 스타일도 있습니다.', tied)
                        top_tied = self.get('/taste-explorer', query_string=dict(zip(keys,
                            ('fruit', 'dry', 'medium', 'soft', 'low', 'clear', 'long')))).get_data(as_text=True)
                        self.assertIn('함께 살펴볼 스타일', top_tied)
                        self.assertIn('가장 앞선 4가지 스타일은 동점', top_tied)
                        self.assertEqual(top_tied.count('class="taste-style"'), 4)
                        for name in ('복분자주', '셰리 캐스크 위스키', '카베르네 소비뇽', '피노 누아'):
                            self.assertIn('<h3>' + name + '</h3>', top_tied)

                def test_taste_product_bridge_requires_current_visible_catalog_evidence(self):
                    from app import TASTE_QUESTIONS
                    keys = tuple(question[0] for question in TASTE_QUESTIONS)
                    params = dict(zip(keys, ('fruit', 'round', 'full', 'soft', 'low', 'clear', 'long')))
                    profile = {73: {'traits': {'aroma': ('fruit', '말린 과일 향'),
                                                 'body': ('full', '묵직한 질감')}}}
                    item = {'number': 73, 'name': '실제 상품 <A>',
                            'summary': '말린 과일 향과 묵직한 질감', 'selling': False,
                            'purchase_enabled': False}
                    with patch('app.PRODUCT_SENSORY_PROFILES', profile), patch(
                            'app.products_for_page', return_value=([item], None, False)) as catalog:
                        page = self.get('/taste-explorer', query_string=params)
                        result = page.get_data(as_text=True).split('id="taste-result"', 1)[1]
                        catalog.assert_called_once_with(product_no=73)
                        self.assertIn('href="/products/73"', result)
                        self.assertIn('말린 과일 향', result)
                        self.assertIn('묵직한 질감', result)
                        self.assertIn('실제 상품 &lt;A&gt;', result)
                        self.assertNotIn('실제 상품 <A>', result)
                        self.assertIn('같은 향이나 맛을 보장하지 않습니다.', result)
                    for products, notice, summary in (([], None, None),
                                                       ([dict(item, number=74)], None, None),
                                                       ([dict(item, summary='곡물 향')], None, None),
                                                       ([dict(item, name='샘플 술')], None, None),
                                                       ([], '상품 정보를 불러오지 못했습니다.', None)):
                        with patch('app.PRODUCT_SENSORY_PROFILES', profile), patch(
                                'app.products_for_page', return_value=(products, notice, False)):
                            result = self.get('/taste-explorer', query_string=params).get_data(as_text=True)
                            self.assertNotIn('href="/products/73"', result)
                            self.assertIn('상품 정보를 확인할 수 없어' if notice else
                                          '소개 문구로 감각을 확인한', result)
                    generic = {73: {'traits': {'body': ('full', '묵직한 질감'),
                                                 'acidity': ('soft', '부드러운 산미')}}}
                    with patch('app.PRODUCT_SENSORY_PROFILES', generic), patch(
                            'app.products_for_page', return_value=(
                                [dict(item, summary='묵직한 질감, 부드러운 산미')], None, False)):
                        self.assertNotIn('href="/products/73"', self.get(
                            '/taste-explorer', query_string=params).get_data(as_text=True))
                    blank = {73: {'traits': {'aroma': ('fruit', '   '),
                                               'body': ('full', '묵직한 질감')}}}
                    with patch('app.PRODUCT_SENSORY_PROFILES', blank), patch(
                            'app.products_for_page', side_effect=AssertionError('blank evidence fetched')):
                        self.assertNotIn('href="/products/73"', self.get(
                            '/taste-explorer', query_string=params).get_data(as_text=True))
                    from app import MAX_TASTE_PRODUCT_LOOKUPS, TASTE_STYLES, taste_product_matches
                    many = {number: {'traits': {'aroma': ('fruit', '말린 과일 향'),
                                                'body': ('full', '묵직한 질감')}}
                            for number in range(1, MAX_TASTE_PRODUCT_LOOKUPS + 6)}
                    with patch('app.PRODUCT_SENSORY_PROFILES', many), patch(
                            'app.products_for_page', return_value=([], None, False)) as catalog:
                        self.get('/taste-explorer', query_string=params)
                        self.assertEqual(catalog.call_count, MAX_TASTE_PRODUCT_LOOKUPS)
                    with patch('app.PRODUCT_SENSORY_PROFILES', many), patch(
                            'app.products_for_page', return_value=(
                                [], '상품 정보를 불러오지 못했습니다.', False)) as catalog:
                        result = self.get('/taste-explorer', query_string=params).get_data(as_text=True)
                        self.assertEqual(catalog.call_count, 1)
                        self.assertIn('상품 정보를 확인할 수 없어', result)
                    sherry = next(style for style in TASTE_STYLES if style['key'] == 'whisky-sherry')
                    unrelated = {72: {'traits': {'aroma': ('smoke', '연기 향'),
                                                  'texture': ('bubbly', '탄산 질감')}}, **profile}
                    with patch('app.PRODUCT_SENSORY_PROFILES', unrelated), patch(
                            'app.products_for_page', return_value=([item], None, False)) as catalog:
                        found, state = taste_product_matches([sherry])
                        self.assertEqual(state, 'ready')
                        self.assertEqual(len(found), 1)
                        catalog.assert_called_once_with(product_no=73)

                def test_taste_code_tracks_answers_and_preserves_style_detail(self):
                    from app import TASTE_QUESTIONS, rank_taste_styles, taste_code
                    keys = tuple(question[0] for question in TASTE_QUESTIONS)
                    # Independent reference: the four positions depend on aroma,
                    # sweetness, body, and finish, in that order.
                    aroma = {'fruit': 'F', 'floral': 'F', 'grain': 'G', 'roast': 'G',
                             'smoke': 'G', 'spice': 'G'}
                    sweetness = {'dry': 'D', 'round': 'R', 'sweet': 'S'}
                    body = {'light': 'L', 'medium': 'M', 'full': 'F'}
                    finish = {'clean': 'C', 'long': 'L'}
                    codes = set()
                    for answers in product(*(tuple(option[0] for option in q[2])
                                             for q in TASTE_QUESTIONS)):
                        expected = (aroma[answers[0]] + sweetness[answers[1]] +
                                    body[answers[2]] + finish[answers[6]])
                        actual = taste_code(answers)
                        self.assertEqual(actual['letters'], expected)
                        self.assertEqual([part['letter'] for part in actual['parts']], list(expected))
                        codes.add(expected)
                    self.assertEqual(len(codes), 36)

                    base = ('fruit', 'round', 'full', 'soft', 'low', 'clear', 'long')
                    cases = ((base, 'FRFL', '과일 향을 골랐습니다.'),
                             (('floral', *base[1:]), 'FRFL', '꽃·허브 향을 골랐습니다.'),
                             (('spice', *base[1:]), 'GRFL', '향신료·나무 향을 골랐습니다.'),
                             ((base[0], 'dry', *base[2:]), 'FDFL', '단맛이 적은 쪽'),
                             ((base[0], 'sweet', *base[2:]), 'FSFL', '선명한 단맛'),
                             ((*base[:2], 'light', *base[3:]), 'FRLL', '가벼운 무게감'),
                             ((*base[:2], 'medium', *base[3:]), 'FRML', '중간 무게감'),
                             ((*base[:6], 'clean'), 'FRFC', '깔끔하게 끝나는'))
                    with patch('app.products_for_page', side_effect=AssertionError('catalog accessed')), patch.object(
                            cafe24, 'database', side_effect=AssertionError('database accessed')):
                        self.assertNotIn('나의 취향 코드:', self.get('/taste-explorer').get_data(as_text=True))
                        for answers, expected, reason in cases:
                            page = self.get('/taste-explorer', query_string=dict(zip(keys, answers)))
                            self.assertEqual(page.status_code, 200)
                            result = page.get_data(as_text=True).split('id="taste-result"', 1)[1]
                            self.assertIn('나의 취향 코드: <span class="taste-code">' + expected, result)
                            self.assertIn(reason, result)
                            self.assertIn('산미·쌉쌀함·질감은 코드 네 글자에는 없지만', result)
                            self.assertIn('성격 유형이나 측정된 적합도가 아닙니다', result)
                            self.assertIn('답과 겹친 감각:', result)
                            self.assertIn('실제 우리술 상품과 비교하기', result)
                        changed = list(base)
                        changed[3:6] = ['bright', 'pronounced', 'bubbly']
                        self.assertEqual(taste_code(changed)['letters'], 'FRFL')
                        self.assertNotEqual(rank_taste_styles(base), rank_taste_styles(changed))

                def test_taste_explorer_rejects_ambiguous_or_invalid_answers(self):
                    from app import TASTE_QUESTIONS
                    valid = dict((q[0], q[2][0][0]) for q in TASTE_QUESTIONS)
                    from urllib.parse import urlencode
                    invalid = (
                        {'category': 'beer', **valid},
                        {**valid, 'style': 'ipa'},
                        {**valid, 'aroma': 'invalid'},
                        {key: value for key, value in valid.items() if key != 'finish'},
                    )
                    for params in invalid:
                        path = '/taste-explorer?' + urlencode(params)
                        page = self.get(path)
                        self.assertEqual(page.status_code, 400, path)
                        self.assertIn('취향 탐색 다시 시작하기', page.get_data(as_text=True))
                        self.assertEqual(page.headers['Cache-Control'], 'no-store')
                    for extra in ('aroma=fruit', 'finish=clean', 'category=beer', 'unexpected=1'):
                        path = '/taste-explorer?' + urlencode(valid) + '&' + extra
                        self.assertEqual(self.get(path).status_code, 400, path)
                    self.assertEqual(self.get('/taste-explorer?aroma=fruit').status_code, 400)
                    self.assertEqual(self.get('/taste-explorer?category=beer').status_code, 400)

                def test_homepage_fictional_delivery_preview_gate(self):
                    import customer_order
                    sandbox_env = {'CUSTOMER_ORDER_REHEARSAL_ENABLED': 'true',
                                   'CUSTOMER_REHEARSAL_DATABASE_URL': isolated_dsn,
                                   'DATABASE_URL': make_conninfo(dsn, dbname='ourisul_production_not_connected')}
                    with patch('app.products_for_page', return_value=([], '상품 정보를 불러오지 못했습니다.', False)), \
                            patch.object(customer_order.psycopg, 'connect', side_effect=AssertionError('DB accessed')):
                        self.assertNotIn('id="rehearsal-preview"', self.get('/').get_data(as_text=True))
                        with patch.dict(os.environ, sandbox_env):
                            page = self.get('/')
                            self.assertEqual(page.status_code, 200)
                            body = page.get_data(as_text=True)
                            self.assertIn('id="rehearsal-preview"', body)
                            self.assertLess(body.index('id="shop"'), body.index('id="rehearsal-preview"'))
                            self.assertEqual(body.count('class="rehearsal-stages"'), 1)
                            for label in ('가상 주문 기록', '가상 준비 완료', '가상 발송 처리', '가상 배송 완료'):
                                self.assertIn(label, body)
                            self.assertIn('실제 주문·결제·상품 준비·택배 발송·배송과 연결되지 않습니다.', body)
                            self.assertIn('href="/order-rehearsal">가상 주문·배송 단계 연습하기', body)
                            for off in ({'CUSTOMER_ORDER_REHEARSAL_ENABLED': 'false'},
                                        {'SYNTHETIC_ORDER_TEST_ENABLED': 'false'},
                                        {'STORE_LIVE': 'true'}):
                                with patch.dict(os.environ, off):
                                    self.assertNotIn('id="rehearsal-preview"', self.get('/').get_data(as_text=True))

                def test_customer_fictional_order_review_receipt_and_isolation(self):
                    import customer_order
                    # The public route must never use the application's primary DB.
                    sandbox_env = {'CUSTOMER_ORDER_REHEARSAL_ENABLED': 'true',
                                   'CUSTOMER_REHEARSAL_DATABASE_URL': isolated_dsn,
                                   'DATABASE_URL': make_conninfo(dsn, dbname='ourisul_production_not_connected')}
                    with patch.object(customer_order.psycopg, 'connect', side_effect=AssertionError('DB accessed')):
                        self.assertEqual(self.get('/order-rehearsal').status_code, 404)
                    with patch.dict(os.environ, sandbox_env):
                        self.assertEqual(self.get('/order-rehearsal').status_code, 200)
                        with patch('app.products_for_page', return_value=([], None, False)):
                            self.assertIn('/order-rehearsal', self.get('/').get_data(as_text=True))
                        with self.client.session_transaction() as sess:
                            draft = dict(sess['customer_draft'])
                        target = '/order-rehearsal/review'
                        basket = {'csrf': draft['csrf'], 'order_id': draft['id'],
                                  'SYNTHETIC-CHEONGJU': '2', 'SYNTHETIC-TAKJU': '1'}
                        for malformed in ({**basket, 'SYNTHETIC-CHEONGJU': '11'},
                                          {**basket, 'SYNTHETIC-CHEONGJU': '0', 'SYNTHETIC-TAKJU': '0'},
                                          {**basket, 'SYNTHETIC-CHEONGJU': '1.5'}):
                            with patch.object(customer_order, 'sandbox_database', side_effect=AssertionError('DB accessed')):
                                invalid = self.post(target, data=malformed)
                            self.assertEqual(invalid.status_code, 400)
                            body = invalid.get_data(as_text=True)
                            self.assertIn('id="quantity-error" role="alert"', body)
                            self.assertIn('quantity-help quantity-error', body)
                            self.assertIn('name="order_id" value="' + draft['id'] + '"', body)
                            self.assertIn('name="SYNTHETIC-TAKJU" min="0" max="10" step="1" value="' + malformed['SYNTHETIC-TAKJU'] + '"', body)
                            if malformed['SYNTHETIC-CHEONGJU'] not in ('0',):
                                self.assertIn('name="SYNTHETIC-CHEONGJU" min="0" max="10" step="1" value=""', body)
                        duplicate = [('csrf', draft['csrf']), ('order_id', draft['id']),
                                     ('SYNTHETIC-CHEONGJU', '1'), ('SYNTHETIC-CHEONGJU', '2'),
                                     ('SYNTHETIC-TAKJU', '1')]
                        from werkzeug.datastructures import MultiDict
                        duplicated = self.post(target, data=MultiDict(duplicate))
                        self.assertEqual(duplicated.status_code, 400)
                        self.assertIn('name="SYNTHETIC-CHEONGJU" min="0" max="10" step="1" value=""',
                                      duplicated.get_data(as_text=True))
                        self.assertIn('name="SYNTHETIC-TAKJU" min="0" max="10" step="1" value="1"',
                                      duplicated.get_data(as_text=True))
                        injected = self.post(target, data={**basket, 'unknown': '<script>alert(1)</script>'})
                        self.assertEqual(injected.status_code, 400)
                        self.assertNotIn('<script>', injected.get_data(as_text=True))
                        self.assertEqual(self.post(target, data={**basket, 'csrf': 'wrong'}).status_code, 403)
                        self.assertEqual(self.post(target, data=basket).status_code, 200)
                        with (patch.object(customer_order, 'sandbox_database', side_effect=AssertionError('DB accessed')),
                              patch.object(customer_order, 'order_snapshot', side_effect=AssertionError('DB read'))):
                            second_tab = self.get('/order-rehearsal')
                        self.assertEqual(second_tab.status_code, 200)
                        self.assertIn('가상 수량 확인', second_tab.get_data(as_text=True))
                        self.assertIn(f'name="order_id" value="{draft["id"]}"',
                                      second_tab.get_data(as_text=True))
                        with self.client.session_transaction() as sess:
                            self.assertEqual(sess['customer_draft'], {**draft, 'scenario': {
                                'SYNTHETIC-CHEONGJU': 2, 'SYNTHETIC-TAKJU': 1}})
                        self.assertEqual(self.post(target, data={**basket,
                            'SYNTHETIC-CHEONGJU': '3'}).status_code, 409)
                        locked_invalid = self.post(target, data={**basket, 'SYNTHETIC-CHEONGJU': '11'})
                        self.assertEqual(locked_invalid.status_code, 409)
                        self.assertNotIn('name="SYNTHETIC-CHEONGJU"', locked_invalid.get_data(as_text=True))
                        self.assertEqual(self.post('/order-rehearsal/confirm', data={
                            'csrf': 'wrong', 'order_id': draft['id']}).status_code, 403)
                        with psycopg.connect(isolated_dsn) as conn:
                            self.assertIsNone(conn.execute('SELECT order_id FROM ourisul_test_orders WHERE order_id=%s',
                                                           (draft['id'],)).fetchone())
                        with patch.object(customer_order, 'record_test_order',
                                          side_effect=psycopg.OperationalError('private')):
                            unavailable = self.post('/order-rehearsal/confirm', data={
                                'csrf': draft['csrf'], 'order_id': draft['id']})
                        self.assertEqual(unavailable.status_code, 503)
                        recovery = unavailable.get_data(as_text=True)
                        self.assertLess(recovery.index('이 ID의 기록 다시 확인'),
                                        recovery.index('같은 가상 기록 요청 다시 시도'))
                        self.assertIn(f'name="order_id" value="{draft["id"]}"', recovery)
                        self.assertIn(f'name="csrf" value="{draft["csrf"]}"', recovery)
                        self.assertNotIn('private', recovery)
                        recovered_tab = self.get('/order-rehearsal')
                        self.assertIn(f'name="order_id" value="{draft["id"]}"',
                                      recovered_tab.get_data(as_text=True))
                        self.assertIn('가상 수량 확인', recovered_tab.get_data(as_text=True))
                        with psycopg.connect(isolated_dsn) as conn:
                            self.assertIsNone(conn.execute('SELECT order_id FROM ourisul_test_orders WHERE order_id=%s',
                                                           (draft['id'],)).fetchone())
                        with patch.object(customer_order, 'record_test_order',
                                          side_effect=psycopg.ProgrammingError('private statement detail')):
                            unavailable = self.post('/order-rehearsal/confirm', data={
                                'csrf': draft['csrf'], 'order_id': draft['id']})
                        self.assertEqual(unavailable.status_code, 503)
                        self.assertNotIn('private statement detail', unavailable.get_data(as_text=True))
                        self.assertIn(f'name="order_id" value="{draft["id"]}"', unavailable.get_data(as_text=True))
                        self.assertIn('같은 가상 기록 요청 다시 시도', unavailable.get_data(as_text=True))
                        with self.client.session_transaction() as sess:
                            self.assertEqual(sess['customer_draft']['id'], draft['id'])
                        with patch.object(customer_order, 'order_snapshot', return_value=None):
                            missing_receipt = self.get('/order-rehearsal/' + draft['id'] + '/receipt')
                        self.assertEqual(missing_receipt.status_code, 404)
                        missing_body = missing_receipt.get_data(as_text=True)
                        self.assertNotIn('상태 조회 시각:', missing_body)
                        self.assertLess(missing_body.index('이 ID의 기록 다시 확인'),
                                        missing_body.index('같은 가상 기록 요청 다시 시도'))
                        self.assertIn(f'name="order_id" value="{draft["id"]}"', missing_body)
                        self.assertIn(f'name="csrf" value="{draft["csrf"]}"', missing_body)
                        with self.client.session_transaction() as sess:
                            valid_draft = dict(sess['customer_draft'])
                            sess['customer_draft'] = {**valid_draft, 'scenario': {'SYNTHETIC-CHEONGJU': 99}}
                        with patch.object(customer_order, 'order_snapshot', return_value=None):
                            invalid_draft_missing = self.get('/order-rehearsal/' + draft['id'] + '/receipt')
                        self.assertEqual(invalid_draft_missing.status_code, 404)
                        self.assertNotIn('같은 가상 기록 요청 다시 시도',
                                         invalid_draft_missing.get_data(as_text=True))
                        with self.client.session_transaction() as sess:
                            sess['customer_draft'] = valid_draft
                        with psycopg.connect(isolated_dsn) as conn:
                            self.assertIsNone(conn.execute('SELECT order_id FROM ourisul_test_orders WHERE order_id=%s',
                                                           (draft['id'],)).fetchone())
                        confirmed = self.post('/order-rehearsal/confirm', data={
                            'csrf': draft['csrf'], 'order_id': draft['id']})
                        self.assertEqual(confirmed.status_code, 303)
                        receipt = confirmed.headers['Location']
                        with patch.object(customer_order, 'datetime') as clock:
                            clock.now.return_value = datetime(2026, 12, 4, 15, 30, 4, tzinfo=timezone.utc)
                            clock.fromisoformat.side_effect = datetime.fromisoformat
                            shown = self.get(receipt)
                        self.assertEqual(shown.status_code, 200)
                        resumed = self.get('/order-rehearsal').get_data(as_text=True)
                        self.assertIn('이 ID의 가상 주문이 기록되었습니다.', resumed)
                        self.assertIn(f'href="{receipt}">이 ID의 기록 확인</a>', resumed)
                        self.assertIn('가상 주문 기록', shown.get_data(as_text=True))
                        self.assertIn('가상 주문이 기록되었습니다.', shown.get_data(as_text=True))
                        self.assertIn(f'href="/order-rehearsal/{draft["id"]}/receipt">이 ID의 최신 가상 상태 다시 확인</a>',
                                      shown.get_data(as_text=True))
                        self.assertIn('<time datetime="2026-12-05T00:30:04+09:00">2026-12-05 00:30:04 KST (한국 표준시)</time>',
                                      shown.get_data(as_text=True))
                        with psycopg.connect(isolated_dsn) as conn:
                            first_event_at = conn.execute(
                                'SELECT created_at FROM ourisul_test_order_event WHERE order_id=%s AND version=0',
                                (draft['id'],)).fetchone()[0].astimezone(customer_order.KST)
                        first_history_time = re.search(
                            r'버전 0 · 기록 시각: <time datetime="([^"]+)">',
                            shown.get_data(as_text=True))
                        self.assertIsNotNone(first_history_time)
                        self.assertEqual(datetime.fromisoformat(first_history_time.group(1)), first_event_at)
                        self.assertIn('KST (한국 표준시)</time></small><p>가상 주문을 기록했습니다. 실제 주문은 아닙니다.',
                                      shown.get_data(as_text=True))
                        self.assertIn('이 화면은 자동으로 갱신되지 않습니다.', shown.get_data(as_text=True))
                        self.assertNotIn('Slack', shown.get_data(as_text=True))
                        self.assertNotIn('request_key', shown.get_data(as_text=True))
                        self.assertEqual(shown.headers['Cache-Control'], 'no-store')
                        self.assertEqual(self.get('/order-rehearsal/lookup?order_id=' + draft['id']).status_code, 303)
                        self.assertEqual(self.post('/order-rehearsal/confirm', data={
                            'csrf': draft['csrf'], 'order_id': draft['id']}).status_code, 303)
                        with psycopg.connect(isolated_dsn) as conn:
                            for table in ('ourisul_test_orders', 'ourisul_test_order_item',
                                          'ourisul_test_order_state', 'ourisul_test_order_event',
                                          'ourisul_order_notice'):
                                expected = 2 if table == 'ourisul_test_order_item' else 1
                                self.assertEqual(conn.execute('SELECT count(*) FROM ' + table + ' WHERE order_id=%s',
                                                              (draft['id'],)).fetchone()[0], expected)
                        fulfillment.transition(draft['id'], 'TEST_PREPARED', 0,
                                               'customer-read-only-check', connect=lambda: psycopg.connect(isolated_dsn))
                        with psycopg.connect(isolated_dsn) as conn:
                            before_refresh = tuple(conn.execute('SELECT count(*) FROM ' + table + ' WHERE order_id=%s',
                                (draft['id'],)).fetchone()[0] for table in (
                                'ourisul_test_orders', 'ourisul_test_order_item', 'ourisul_test_order_state',
                                'ourisul_test_order_event', 'ourisul_order_notice'))
                        with patch.object(customer_order, 'datetime') as clock:
                            clock.now.return_value = datetime(2026, 12, 4, 15, 31, 8, tzinfo=timezone.utc)
                            clock.fromisoformat.side_effect = datetime.fromisoformat
                            updated = self.get(receipt).get_data(as_text=True)
                        self.assertIn('TEST_PREPARED', updated)
                        self.assertIn('가상 준비 완료를 기록했습니다.', updated)
                        self.assertNotIn('TEST_SHIPPED', updated)
                        self.assertEqual(updated.count('기록 시각: <time datetime='), 2)
                        self.assertIn('KST (한국 표준시)</time></small><p>가상 준비 완료를 기록했습니다.', updated)
                        self.assertIn('<time datetime="2026-12-05T00:31:08+09:00">2026-12-05 00:31:08 KST (한국 표준시)</time>',
                                      updated)
                        self.assertNotIn('2026-12-05 00:30:04 KST', updated)
                        with psycopg.connect(isolated_dsn) as conn:
                            after_refresh = tuple(conn.execute('SELECT count(*) FROM ' + table + ' WHERE order_id=%s',
                                (draft['id'],)).fetchone()[0] for table in (
                                'ourisul_test_orders', 'ourisul_test_order_item', 'ourisul_test_order_state',
                                'ourisul_test_order_event', 'ourisul_order_notice'))
                        self.assertEqual(after_refresh, before_refresh)
                        with patch.object(customer_order, 'order_snapshot',
                                          side_effect=psycopg.ProgrammingError('private statement detail')):
                            failed_read = self.get(receipt)
                        self.assertEqual(failed_read.status_code, 503)
                        self.assertNotIn('private statement detail', failed_read.get_data(as_text=True))
                        self.assertNotIn('상태 조회 시각:', failed_read.get_data(as_text=True))
                        self.assertIn(f'href="{receipt}">이 ID의 기록 다시 확인</a>',
                                      failed_read.get_data(as_text=True))
                        with psycopg.connect(isolated_dsn) as conn:
                            after_failed_read = tuple(conn.execute('SELECT count(*) FROM ' + table + ' WHERE order_id=%s',
                                (draft['id'],)).fetchone()[0] for table in (
                                'ourisul_test_orders', 'ourisul_test_order_item', 'ourisul_test_order_state',
                                'ourisul_test_order_event', 'ourisul_order_notice'))
                        self.assertEqual(after_failed_read, before_refresh)
                        second = app.test_client()
                        outsider = second.get(receipt, base_url='https://localhost')
                        self.assertEqual(outsider.status_code, 404)
                        self.assertNotIn('상태 조회 시각:', outsider.get_data(as_text=True))
                        self.assertEqual(second.get('/order-rehearsal/lookup?order_id=' + draft['id'],
                                                    base_url='https://localhost').status_code, 404)
                        self.assertEqual(second.post('/admin/orders/test/' + draft['id'] + '/history',
                                                     base_url='https://localhost').status_code, 401)
                        with patch.object(customer_order, 'order_snapshot', side_effect=psycopg.OperationalError('private')):
                            failed = self.get(receipt)
                            self.assertEqual(failed.status_code, 503)
                            self.assertNotIn('private', failed.get_data(as_text=True))
                        with patch.object(customer_order, 'record_test_order', side_effect=psycopg.OperationalError('private')):
                            failed = self.post('/order-rehearsal/confirm', data={
                                'csrf': draft['csrf'], 'order_id': draft['id']})
                            self.assertEqual(failed.status_code, 503)
                            self.assertNotIn('private', failed.get_data(as_text=True))
                            self.assertIn('같은 가상 기록 요청 다시 시도', failed.get_data(as_text=True))
                        self.assertEqual(self.post('/order-rehearsal/confirm', data={
                            'csrf': draft['csrf'], 'order_id': draft['id']}).status_code, 303)
                        with (patch.object(customer_order, 'sandbox_database', side_effect=AssertionError('DB accessed')),
                              patch.object(customer_order, 'order_snapshot', side_effect=AssertionError('DB read'))):
                            recent_page = self.get('/order-rehearsal').get_data(as_text=True)
                        self.assertIn('이 브라우저의 최근 가상 주문', recent_page)
                        self.assertIn(f'href="{receipt}">{draft["id"]}</a>', recent_page)
                        self.assertIn('name="order_id" pattern=', recent_page)
                        ids = [draft['id']] + [f'TEST-{i:032x}' for i in range(1, 10)]
                        with self.client.session_transaction() as sess:
                            sess['customer_order_ids'] = ids + [ids[5], 'invalid-id']
                        with patch.object(customer_order, 'sandbox_database', side_effect=AssertionError('DB accessed')):
                            bounded = self.get('/order-rehearsal').get_data(as_text=True)
                        expected_recent = [ids[5], ids[9], ids[8], ids[7], ids[6], ids[4], ids[3], ids[2]]
                        recent_links = re.findall(r'<li><a href="/order-rehearsal/(TEST-[0-9a-f]{32})/receipt">', bounded)
                        self.assertEqual(recent_links, expected_recent)
                        self.assertNotIn('invalid-id', bounded)
                        self.assertNotIn(ids[1], bounded)
                        self.assertNotIn(draft['id'], recent_links)
                        self.assertIn(f'href="{receipt}">이 ID의 기록 확인</a>', bounded)
                        self.assertNotIn('이 가상 주문 기록</button>', bounded)
                        other_start = app.test_client().get('/order-rehearsal', base_url='https://localhost')
                        self.assertNotIn('이 브라우저의 최근 가상 주문', other_start.get_data(as_text=True))
                        self.assertEqual(self.post('/order-rehearsal/new', data={'csrf': 'wrong'}).status_code, 403)
                        self.assertEqual(self.post('/order-rehearsal/new', data=MultiDict([
                            ('csrf', draft['csrf']), ('csrf', draft['csrf'])])).status_code, 403)
                        with self.client.session_transaction() as sess:
                            self.assertEqual(sess['customer_draft']['id'], draft['id'])
                        fresh = self.post('/order-rehearsal/new', data={'csrf': draft['csrf']})
                        self.assertEqual((fresh.status_code, fresh.location), (303, '/order-rehearsal'))
                        with self.client.session_transaction() as sess:
                            self.assertNotEqual(sess['customer_draft']['id'], draft['id'])
                            self.assertNotIn('scenario', sess['customer_draft'])
                        self.assertEqual(self.post('/order-rehearsal/confirm', data={
                            'csrf': draft['csrf'], 'order_id': draft['id']}).status_code, 403)
                        self.assertIn('각 가상 품목은 0~10개', self.get('/order-rehearsal').get_data(as_text=True))
                        self.assertEqual(self.get(receipt).status_code, 200)
                        with patch.object(customer_order, 'order_snapshot', return_value=None):
                            old_missing = self.get(receipt)
                        self.assertEqual(old_missing.status_code, 404)
                        self.assertNotIn('같은 가상 기록 요청 다시 시도', old_missing.get_data(as_text=True))
                    with patch.dict(os.environ, {**sandbox_env,
                                                  'DATABASE_URL': isolated_dsn}):
                        self.assertEqual(self.get('/order-rehearsal').status_code, 404)
                    with patch.dict(os.environ, {**sandbox_env, 'STORE_LIVE': 'true'}):
                        self.assertEqual(self.get('/order-rehearsal').status_code, 404)

                def test_customer_recent_stages_are_bounded_owned_and_read_only(self):
                    import customer_order
                    import synthetic_order_history
                    import test_orders
                    sandbox_env = {'CUSTOMER_ORDER_REHEARSAL_ENABLED': 'true',
                                   'CUSTOMER_REHEARSAL_DATABASE_URL': isolated_dsn,
                                   'DATABASE_URL': make_conninfo(dsn, dbname='ourisul_production_not_connected')}
                    first, second, missing, outsider = [f'TEST-{n:032x}' for n in range(710, 714)]
                    connect = lambda: psycopg.connect(isolated_dsn)
                    with patch.dict(os.environ, sandbox_env):
                        with patch.object(customer_order, 'sandbox_database', side_effect=AssertionError('DB accessed')):
                            with self.assertRaises(ValueError):
                                customer_order.recent_order_statuses([first] * 9)
                        with patch.object(customer_order, 'sandbox_database', side_effect=AssertionError('DB accessed')):
                            empty = self.get('/order-rehearsal/recent')
                        self.assertEqual(empty.status_code, 200)
                        self.assertIn('조회할 최근 가상 주문이 없습니다', empty.get_data(as_text=True))
                        for order_id in (first, second, outsider):
                            test_orders.record_test_order(order_id, connect=connect,
                                                          scenario={'SYNTHETIC-CHEONGJU': 1})
                        synthetic_order_history.transition(second, 'TEST_PREPARED', 0,
                                                           'recent-stage-test', connect=connect)
                        with self.client.session_transaction() as sess:
                            sess['customer_order_ids'] = [first, second, missing, first, 'invalid-id']
                        page = self.get('/order-rehearsal/recent')
                        body = page.get_data(as_text=True)
                        self.assertEqual(page.status_code, 200)
                        self.assertLess(body.index(missing), body.index(second))
                        self.assertLess(body.index(first), body.index(second))
                        self.assertEqual(body.count(first + ' 기록 보기'), 1)
                        self.assertIn('TEST_PREPARED', body)
                        self.assertIn('TEST_CREATED', body)
                        self.assertIn('저장된 상태를 찾을 수 없습니다', body)
                        self.assertNotIn(outsider, body)
                        self.assertNotIn('invalid-id', body)
                        self.assertEqual(page.headers['Cache-Control'], 'no-store')
                        with patch.object(customer_order, 'recent_order_statuses',
                                          side_effect=psycopg.OperationalError('private')):
                            failed = self.get('/order-rehearsal/recent')
                        self.assertEqual(failed.status_code, 503)
                        self.assertIn('href="/order-rehearsal/recent"', failed.get_data(as_text=True))
                        self.assertNotIn('private', failed.get_data(as_text=True))
                        self.assertEqual(self.get('/order-rehearsal/' + outsider + '/receipt').status_code, 404)
                        with psycopg.connect(isolated_dsn) as conn:
                            self.assertEqual(conn.execute('SELECT count(*) FROM ourisul_test_order_state '
                                                          'WHERE order_id = ANY(%s)',
                                                          ([first, second, outsider],)).fetchone()[0], 3)
                        other = app.test_client().get('/order-rehearsal/recent', base_url='https://localhost')
                        self.assertNotIn(first, other.get_data(as_text=True))
                        self.assertNotIn(second, other.get_data(as_text=True))
                    self.assertEqual(self.get('/order-rehearsal/recent').status_code, 404)

                def test_customer_confirmed_id_retention_is_disclosed_before_eviction(self):
                    import customer_order
                    sandbox_env = {'CUSTOMER_ORDER_REHEARSAL_ENABLED': 'true',
                                   'CUSTOMER_REHEARSAL_DATABASE_URL': isolated_dsn,
                                   'DATABASE_URL': make_conninfo(dsn, dbname='ourisul_production_not_connected')}
                    ids = []
                    with patch.dict(os.environ, sandbox_env):
                        for index in range(customer_order.MAX_OWNED + 1):
                            self.assertEqual(self.get('/order-rehearsal').status_code, 200)
                            with self.client.session_transaction() as sess:
                                draft = dict(sess['customer_draft'])
                            ids.append(draft['id'])
                            review = self.post('/order-rehearsal/review', data={
                                'csrf': draft['csrf'], 'order_id': draft['id'],
                                'SYNTHETIC-CHEONGJU': '1', 'SYNTHETIC-TAKJU': '0'})
                            self.assertEqual(review.status_code, 200)
                            body = review.get_data(as_text=True)
                            self.assertIn('직접 입력하거나 기록 주소를 열어도 조회할 수 없습니다', body)
                            if index == customer_order.MAX_OWNED:
                                self.assertIn('role="alert">이번 가상 주문을 기록하면', body)
                                with patch.object(customer_order, 'record_test_order',
                                                  side_effect=psycopg.ProgrammingError('private statement detail')):
                                    retry = self.post('/order-rehearsal/confirm', data={
                                        'csrf': draft['csrf'], 'order_id': draft['id']})
                                self.assertEqual(retry.status_code, 503)
                                self.assertIn('role="alert">재시도가 완료되어 이 ID를 조회할 수 있게 되면',
                                              retry.get_data(as_text=True))
                                self.assertNotIn('private statement detail', retry.get_data(as_text=True))
                            else:
                                self.assertNotIn('role="alert">이번 가상 주문을 기록하면', body)
                            confirmed = self.post('/order-rehearsal/confirm', data={
                                'csrf': draft['csrf'], 'order_id': draft['id']})
                            self.assertEqual(confirmed.status_code, 303)
                            if index < customer_order.MAX_OWNED:
                                self.assertIn('계속 조회할 수 있습니다', self.get('/order-rehearsal').get_data(as_text=True))
                                fresh = self.post('/order-rehearsal/new', data={'csrf': draft['csrf']})
                                self.assertEqual(fresh.status_code, 303)
                        with self.client.session_transaction() as sess:
                            self.assertEqual(sess['customer_order_ids'], ids[1:])
                        self.assertEqual(self.get('/order-rehearsal/lookup?order_id=' + ids[0]).status_code, 404)
                        self.assertEqual(self.get('/order-rehearsal/' + ids[0] + '/receipt').status_code, 404)
                        for order_id in ids[1:]:
                            self.assertEqual(self.get('/order-rehearsal/lookup?order_id=' + order_id).status_code, 303)
                            self.assertEqual(self.get('/order-rehearsal/' + order_id + '/receipt').status_code, 200)
                        self.assertEqual(self.post('/order-rehearsal/confirm', data={
                            'csrf': draft['csrf'], 'order_id': draft['id']}).status_code, 303)
                        with self.client.session_transaction() as sess:
                            self.assertEqual(sess['customer_order_ids'], ids[1:])
                        with psycopg.connect(isolated_dsn) as conn:
                            self.assertEqual(conn.execute('SELECT count(*) FROM ourisul_test_orders WHERE order_id=%s',
                                                          (ids[0],)).fetchone()[0], 1)
                        cookie = confirmed.headers.get('Set-Cookie', '')
                        self.assertTrue(cookie)
                        self.assertLess(len(cookie), 4096)

            class Results(unittest.TextTestResult):
                def addSuccess(self, test):
                    super().addSuccess(test)
                    report['tests'].append({'name': test._testMethodName, 'status': 'passed'})
                def addFailure(self, test, err):
                    super().addFailure(test, err)
                    report['tests'].append({'name': test._testMethodName, 'status': 'failed', 'error_type': err[0].__name__,
                                              'locations': [{'file': Path(frame.filename).name, 'line': frame.lineno,
                                                             'function': frame.name}
                                                            for frame in traceback.extract_tb(err[2])][-5:]})
                def addError(self, test, err):
                    super().addError(test, err)
                    report['tests'].append({'name': test._testMethodName, 'status': 'error', 'error_type': err[0].__name__,
                                              'locations': [{'file': Path(frame.filename).name, 'line': frame.lineno,
                                                             'function': frame.name}
                                                            for frame in traceback.extract_tb(err[2])][-5:]})

            result = unittest.TextTestRunner(stream=io.StringIO(), resultclass=Results).run(
                unittest.defaultTestLoader.loadTestsFromTestCase(IntegrationChecks))
            report['passed'] = result.wasSuccessful()
            report['tests_run'] = result.testsRun
            report['limitations'] = ['Provider APIs are fake; no real purchase or Slack delivery',
                                     'Flask test client does not execute browser JavaScript or Toss SDK']
    except Exception as exc:
        report['error_type'] = type(exc).__name__
        # Do not print connection errors, which can contain private DSN information.
        report['error'] = str(exc) if isinstance(exc, ValueError) and not created else 'Verifier setup or execution failed'
    finally:
        if created:
            try:
                with psycopg.connect(dsn, connect_timeout=10) as conn:
                    conn.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(schema_name)))
                report['isolated_schema_cleaned'] = True
            except Exception:
                report['isolated_schema_cleaned'] = False
                report['cleanup_required_schema'] = schema_name
                report['passed'] = False
        report['finished_at'] = datetime.now(timezone.utc).isoformat()
        rendered = json.dumps(report, ensure_ascii=False, indent=2)
        Path('verification-result.json').write_text(rendered + '\n', encoding='utf-8')
        print(rendered)
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    sys.exit(main())


