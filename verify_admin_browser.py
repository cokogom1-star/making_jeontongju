#!/usr/bin/env python3
"""Chromium rehearsal against a local Flask server and disposable PostgreSQL schema.

Run only with VERIFY_DATABASE_URL pointing at a dedicated verify/test database.
No production credentials, provider calls, or real Slack requests are used.
The synthetic sender runs only with an injected mock HTTP transport.
"""
import json
import os
import secrets
import sys
import traceback
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse


def check(page, heading):
    assert page.locator('h1').inner_text() == heading, page.url
    assert page.locator('html').get_attribute('lang') == 'ko', page.url
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), page.url
    assert page.locator('main').count() == 1, page.url


def private_ok(response):
    assert response.status == 200, response.url
    assert response.headers.get('cache-control') == 'no-store', response.url
    assert response.headers.get('referrer-policy') == 'no-referrer', response.url


def saved_rows(database):
    """Capture all five synthetic ledgers, including rows from earlier browser steps."""
    tables = ('ourisul_test_orders', 'ourisul_test_order_item',
              'ourisul_test_order_state', 'ourisul_test_order_event',
              'ourisul_order_notice')
    with database() as conn:
        return {table: conn.execute(f'SELECT * FROM {table} ORDER BY 1, 2').fetchall()
                for table in tables}


def main():
    report = {'started_at': datetime.now(timezone.utc).isoformat(),
              'commit_sha': os.environ.get('GITHUB_SHA', 'unknown'),
              'verified_head_sha': os.environ.get('VERIFIED_HEAD_SHA', 'unknown'),
              'mode': 'chromium-320px-local-app-disposable-postgres',
              'isolated_schema_cleaned': False, 'passed': False}
    dsn = os.environ.get('VERIFY_DATABASE_URL')
    production_dsn = os.environ.get('DATABASE_URL')
    schema_name = 'verify_browser_' + secrets.token_hex(12)
    created = False
    server = None
    thread = None
    try:
        if not dsn:
            raise ValueError('VERIFY_DATABASE_URL is required; no DATABASE_URL fallback')
        import psycopg
        from psycopg import sql
        from psycopg.conninfo import conninfo_to_dict, make_conninfo
        from cryptography.fernet import Fernet
        from playwright.sync_api import sync_playwright
        from werkzeug.serving import make_server
        import requests
        from psycopg import OperationalError

        info = conninfo_to_dict(dsn)
        if not any(part in info.get('dbname', '').lower() for part in ('verify', 'test')):
            raise ValueError('Dedicated database name must contain verify or test')
        if info.get('service') or not info.get('host') or not info.get('user'):
            raise ValueError('Explicit database host and user are required')
        if production_dsn:
            prod = conninfo_to_dict(production_dsn)
            identity = lambda value: (value.get('host'), value.get('port', '5432'), value.get('dbname'))
            if identity(info) == identity(prod):
                raise ValueError('Verification database must differ from DATABASE_URL')
        isolated_dsn = make_conninfo(dsn, options='-c search_path=' + schema_name)
        with psycopg.connect(dsn, connect_timeout=10) as conn:
            conn.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema_name)))
        created = True
        env = {'DATABASE_URL': isolated_dsn, 'CAFE24_MALL_ID': 'ourisul-verify',
               'CAFE24_CLIENT_ID': 'synthetic-client', 'CAFE24_CLIENT_SECRET': 'synthetic-secret',
               'FLASK_SECRET_KEY': secrets.token_hex(32), 'ADMIN_PASSWORD': secrets.token_hex(20),
               'TOKEN_ENCRYPTION_KEY': Fernet.generate_key().decode(),
               'SYNTHETIC_ORDER_TEST_ENABLED': 'true', 'STORE_LIVE': 'false'}
        with patch.dict(os.environ, env, clear=True), patch.object(
                requests.sessions.Session, 'request',
                side_effect=AssertionError('External HTTP forbidden')) as outbound_request:
            import cafe24
            import order_notifications as notices
            import synthetic_order_history as fulfillment
            import test_orders
            import channel_inbox
            import customer_order
            from app import TASTE_AXIS_LABELS, TASTE_QUESTIONS, app

            # The loopback HTTP server has no TLS. Only this process relaxes the cookie flag.
            app.config.update(TESTING=True, SESSION_COOKIE_SECURE=False)
            with cafe24.database() as conn:
                test_orders.schema(conn)
                fulfillment.schema(conn)
                notices.schema(conn)
            server = make_server('127.0.0.1', 0, app, threaded=True)
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f'http://127.0.0.1:{server.server_port}'
            homepage_hero = ('https://images.unsplash.com/photo-1536935338788-846bb9981813'
                             '?auto=format&fit=crop&w=1800&q=80')

            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                report['browser_version'] = browser.version
                context = browser.new_context(viewport={'width': 320, 'height': 640},
                                              is_mobile=True, has_touch=True,
                                              http_credentials={'username': 'admin',
                                                                'password': env['ADMIN_PASSWORD']})
                page = context.new_page()
                blocked_urls = []

                def local_only(route):
                    target = urlparse(route.request.url)
                    if target.scheme == 'http' and target.netloc == urlparse(base).netloc:
                        route.continue_()
                    elif (route.request.url == homepage_hero
                          and route.request.resource_type == 'image'
                          and route.request.frame.url == base + '/'):
                        # Stub this exact homepage decoration without external HTTP.
                        route.fulfill(status=204, body=b'')
                    else:
                        blocked_urls.append(route.request.url)
                        route.abort()

                page.route('**/*', local_only)
                library = page.goto(base + '/taste-styles')
                assert library.status == 200
                check(page, '스타일 전체 살펴보기')
                assert page.locator('#style-list article').count() == 28
                name_query = page.get_by_label('스타일 이름 검색')
                name_query.fill('ipa')
                name_query.focus()
                assert name_query.evaluate(
                    '(el) => document.activeElement === el && el.matches(":focus-visible")')
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                assert navigation.value.status == 200
                check(page, '스타일 전체 살펴보기')
                assert page.get_by_label('스타일 이름 검색').input_value() == 'ipa'
                assert page.locator('#style-list article').count() == 1
                assert page.locator('#style-list article h3').inner_text() == 'IPA'
                searched_url = page.url
                with page.expect_navigation() as navigation:
                    page.locator('#style-list article h3 a').press('Enter')
                assert navigation.value.status == 200
                with page.expect_navigation() as navigation:
                    page.get_by_role('link', name='스타일 목록으로 돌아가기').press('Enter')
                assert navigation.value.status == 200
                assert parse_qs(urlparse(page.url).query, keep_blank_values=True) == parse_qs(
                    urlparse(searched_url).query, keep_blank_values=True)
                page.get_by_label('스타일 이름 검색').fill('없는 스타일')
                page.get_by_role('button', name='스타일 보기', exact=True).click()
                check(page, '스타일 전체 살펴보기')
                assert page.locator('#style-list article').count() == 0
                assert '검색어나 선택한 조건에 맞는 스타일이 없습니다' in page.locator('#style-list').inner_text()
                page.get_by_role('link', name='전체 보기', exact=True).click()
                check(page, '스타일 전체 살펴보기')
                assert page.locator('#style-list article').count() == 28
                assert page.goto(base + '/taste-styles?q=막걸리&q=탁주').status == 400
                assert page.get_by_role('link', name='스타일 전체 보기').count() == 1
                assert page.goto(base + '/taste-styles').status == 200
                page.get_by_label('스타일 이름 검색').fill('x' * 80)
                page.get_by_role('button', name='스타일 보기', exact=True).click()
                check(page, '스타일 전체 살펴보기')
                assert page.locator('#style-list article').count() == 0
                assert page.goto(base + '/taste-styles').status == 200
                # Optional category and sense are intersected, while the
                # unfiltered editorial library remains the default.
                page.get_by_label('술 종류 (선택)').select_option('위스키')
                page.get_by_label('살펴볼 감각').select_option('aroma:fruit')
                page.get_by_role('button', name='스타일 보기', exact=True).focus()
                assert page.get_by_role('button', name='스타일 보기', exact=True).evaluate(
                    '(el) => document.activeElement === el && el.matches(":focus-visible")')
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                assert navigation.value.status == 200
                check(page, '스타일 전체 살펴보기')
                assert page.get_by_label('술 종류 (선택)').input_value() == '위스키'
                assert page.get_by_label('살펴볼 감각').input_value() == 'aroma:fruit'
                assert 0 < page.locator('#style-list article').count() < 28
                assert all('위스키' in text for text in
                           page.locator('#style-list article .eyebrow').all_inner_texts())
                # A second, distinct sense can be chosen with the keyboard at 320px.
                second_sense = page.get_by_label('두 번째 감각 (선택)')
                second_sense.focus()
                assert second_sense.evaluate(
                    '(el) => document.activeElement === el && el.matches(":focus-visible")')
                page.keyboard.press('End')
                page.keyboard.press('ArrowUp')
                assert second_sense.input_value() == 'finish:clean'
                page.get_by_role('button', name='스타일 보기', exact=True).focus()
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                assert navigation.value.status == 200
                check(page, '스타일 전체 살펴보기')
                assert page.get_by_label('두 번째 감각 (선택)').input_value() == 'finish:clean'
                assert page.locator('#style-list article').count() == 1
                filtered_url = page.url
                style_link = page.locator('#style-list article h3 a').first
                style_link.focus()
                assert style_link.evaluate(
                    '(el) => document.activeElement === el && el.matches(":focus-visible")')
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                assert navigation.value.status == 200
                assert page.get_by_role('link', name='스타일 목록으로 돌아가기').count() == 1
                assert page.locator('body').evaluate('(body) => body.scrollWidth <= innerWidth')
                return_link = page.get_by_role('link', name='스타일 목록으로 돌아가기')
                return_link.focus()
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                assert navigation.value.status == 200
                returned = urlparse(page.url)
                filtered = urlparse(filtered_url)
                assert returned.path == filtered.path == '/taste-styles'
                assert returned.fragment == filtered.fragment == 'style-list'
                assert parse_qs(returned.query, keep_blank_values=True) == parse_qs(
                    filtered.query, keep_blank_values=True)
                assert page.get_by_label('살펴볼 감각').input_value() == 'aroma:fruit'
                assert page.get_by_label('두 번째 감각 (선택)').input_value() == 'finish:clean'
                assert page.get_by_label('술 종류 (선택)').input_value() == '위스키'
                assert page.locator('#style-list article').count() == 1
                assert page.goto(base + '/taste-styles/whisky-bourbon?sense=aroma:fruit&sense2=aroma:floral&category=위스키').status == 400
                assert page.get_by_role('link', name='스타일 전체 보기').count() == 1
                assert page.goto(filtered_url).status == 200
                page.get_by_label('살펴볼 감각').select_option('aroma:floral')
                page.get_by_role('button', name='스타일 보기', exact=True).focus()
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                assert navigation.value.status == 200
                check(page, '스타일 전체 살펴보기')
                assert page.locator('#style-list article').count() == 0
                assert '선택한 조건에 맞는 스타일이 없습니다' in page.locator('#style-list').inner_text()
                reset_link = page.get_by_role('link', name='전체 보기', exact=True)
                reset_link.focus()
                assert reset_link.evaluate(
                    '(el) => document.activeElement === el && el.matches(":focus-visible")')
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                assert navigation.value.status == 200
                check(page, '스타일 전체 살펴보기')
                assert page.locator('#style-list article').count() == 28
                assert page.goto(base + '/taste-styles?category=없는술').status == 400
                assert page.goto(base + '/taste-styles?category=위스키&category=맥주').status == 400
                assert page.goto(base + '/taste-styles?sense=aroma:fruit&sense2=aroma:floral').status == 400
                assert page.get_by_role('link', name='스타일 전체 보기').count() == 1
                assert page.goto(base + '/taste-styles').status == 200
                page.get_by_label('첫 번째 스타일').select_option('whisky-bourbon')
                page.get_by_label('두 번째 스타일').select_option('beer-helles')
                page.get_by_role('button', name='두 스타일 비교 텍스트 저장하기').focus()
                with page.expect_download() as pair_file:
                    page.keyboard.press('Enter')
                assert pair_file.value.suggested_filename == 'ourisul-style-comparison.txt'
                pair_text = Path(pair_file.value.path()).read_text(encoding='utf-8')
                assert '첫 번째 스타일: 위스키 · 버번' in pair_text
                assert '두 번째 스타일: 맥주 · 헬레스 라거' in pair_text
                assert '특정 상품, 구매 가능 여부나 측정된 적합도를 뜻하지 않습니다.' in pair_text
                assert page.locator('body').evaluate('(body) => body.scrollWidth <= innerWidth')
                page.get_by_role('button', name='대표 감각 비교하기').focus()
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                assert navigation.value.status == 200
                check(page, '버번 · 헬레스 라거')
                assert page.locator('.taste-compare-scroll th[scope="row"]').count() == 7
                assert page.locator('body').evaluate('(body) => body.scrollWidth <= innerWidth')
                page.get_by_role('link', name='이 두 스타일 비교 텍스트 저장하기').focus()
                with page.expect_download() as pair_from_result:
                    page.keyboard.press('Enter')
                assert Path(pair_from_result.value.path()).read_text(encoding='utf-8') == pair_text
                page.get_by_role('link', name='다른 스타일 비교하기').focus()
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                assert navigation.value.status == 200
                page.get_by_label('두 번째 스타일').select_option('whisky-bourbon')
                page.get_by_role('button', name='대표 감각 비교하기').focus()
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                assert navigation.value.status == 400
                check(page, '비교할 스타일을 확인해 주세요')
                page.get_by_role('link', name='스타일 목록으로 돌아가기').focus()
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                assert navigation.value.status == 200
                page.get_by_label('살펴볼 감각').select_option('aroma:fruit')
                page.get_by_role('button', name='스타일 보기', exact=True).focus()
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                assert navigation.value.status == 200
                check(page, '스타일 전체 살펴보기')
                assert page.locator('#style-list article').count() > 0
                assert page.locator('#style-list article').count() < 28
                detail = page.locator('#style-list article h3 a').first
                detail.focus()
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                assert navigation.value.status == 200
                detail_name = page.locator('h1').inner_text()
                check(page, detail_name)
                assert page.locator('.taste-style-detail dt').count() == 7
                first_style = page.locator('input[name="style_a"]').input_value()
                assert first_style != 'beer-helles'
                other_style = page.get_by_label('비교할 스타일')
                assert other_style.locator('option').count() == 27
                assert other_style.locator('option[value="' + first_style + '"]').count() == 0
                for _ in range(30):
                    page.keyboard.press('Tab')
                    if other_style.evaluate('(el) => document.activeElement === el'):
                        break
                assert other_style.evaluate(
                    '(el) => document.activeElement === el && el.matches(":focus-visible")')
                target_index = other_style.locator('option').evaluate_all(
                    '(options) => options.findIndex((option) => option.value === "beer-helles")')
                assert target_index >= 0
                page.keyboard.press('Home')
                for _ in range(target_index):
                    page.keyboard.press('ArrowDown')
                assert other_style.input_value() == 'beer-helles'
                page.keyboard.press('Tab')
                assert page.get_by_role('button', name='대표 감각 비교하기').evaluate(
                    '(el) => document.activeElement === el && el.matches(":focus-visible")')
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                assert navigation.value.status == 200
                check(page, detail_name + ' · 헬레스 라거')
                assert page.locator('.taste-compare-scroll tbody tr').count() == 7
                page.go_back()
                assert page.locator('h1').inner_text() == detail_name
                page.go_back()
                assert page.get_by_label('살펴볼 감각').input_value() == 'aroma:fruit'
                page.get_by_role('link', name='전체 보기', exact=True).focus()
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                assert navigation.value.status == 200
                assert page.locator('#style-list article').count() == 28
                assert page.goto(base + '/taste-styles?sense=invalid').status == 400
                taste = page.goto(base + '/taste-explorer')
                assert taste.status == 200
                check(page, '나의 술 취향 살펴보기')
                assert page.locator('#taste-compare-title').count() == 0
                guide_link = page.get_by_role('link', name='일곱 감각의 표현 알아보기')
                guide_link.focus()
                assert guide_link.evaluate(
                    '(el) => document.activeElement === el && el.matches(":focus-visible")')
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                assert navigation.value.status == 200
                check(page, '일곱 감각 알아보기')
                assert page.locator('.taste-results article').count() == 7
                assert page.locator('.taste-results dt').count() == 21
                assert '실제 상품의 맛이나 내 취향과의 적합도를 뜻하지 않습니다' in page.locator('main').inner_text()
                for axis, (key, _, options) in zip(TASTE_AXIS_LABELS, TASTE_QUESTIONS):
                    link = page.get_by_role('link', name=f'{axis} 질문에 답하기')
                    link.focus()
                    assert link.evaluate(
                        '(el) => document.activeElement === el && el.matches(":focus-visible")')
                    with page.expect_navigation() as navigation:
                        page.keyboard.press('Enter')
                    assert navigation.value.status == 200
                    check(page, '나의 술 취향 살펴보기')
                    assert urlparse(page.url).fragment == f'taste-question-{key}'
                    assert page.locator(f'#taste-question-{key} input').count() == len(options)
                    assert page.locator('.taste-form input:checked').count() == 0
                    private_guide = page.goto(base + '/taste-senses')
                    assert private_guide.status == 200
                    check(page, '일곱 감각 알아보기')
                first_question = page.get_by_role('link', name='첫 질문부터 시작하기')
                first_question.focus()
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                assert navigation.value.status == 200
                check(page, '나의 술 취향 살펴보기')
                for key, value in (('aroma', 'fruit'), ('sweetness', 'round'),
                                   ('body', 'full'), ('acidity', 'soft'),
                                   ('bitterness', 'low'), ('texture', 'clear'),
                                   ('finish', 'long')):
                    page.locator(f'input[name="{key}"][value="{value}"]').check()
                page.get_by_role('button', name='내 취향 코드와 스타일 보기').focus()
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                assert navigation.value.status == 200
                check(page, '나의 술 취향 살펴보기')
                assert page.locator('#taste-compare-title').count() == 1
                assert page.locator('#taste-compare-result-title').count() == 0
                result_url = page.url
                note_link = page.get_by_role('link', name='내 취향 기록 텍스트로 저장하기')
                assert urlparse(note_link.get_attribute('href')).path == '/taste-explorer/note.txt'
                note_link.focus()
                assert note_link.evaluate(
                    '(el) => document.activeElement === el && el.matches(":focus-visible")')
                with page.expect_download() as saved_note:
                    page.keyboard.press('Enter')
                download = saved_note.value
                assert download.suggested_filename == 'ourisul-taste-note.txt'
                note_text = Path(download.path()).read_text(encoding='utf-8')
                assert '나의 취향 코드:' in note_text
                assert '- 향: 과일' in note_text and '- 마무리: 천천히 남음' in note_text
                assert '측정된 적합도를 뜻하지 않습니다.' in note_text
                assert page.url == result_url
                bad_note = page.goto(base + '/taste-explorer/note.txt?aroma=fruit')
                assert bad_note.status == 400
                check(page, '선택을 확인해 주세요')
                assert page.get_by_role('link', name='취향 탐색 다시 시작하기').count() == 1
                assert page.goto(result_url).status == 200
                check(page, '나의 술 취향 살펴보기')
                assert page.locator('.taste-refine select').count() == 7
                assert page.locator('#refine-aroma').input_value() == 'fruit'
                assert page.locator('#refine-finish').input_value() == 'long'
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                refine_aroma = page.locator('#refine-aroma')
                refine_aroma.focus()
                assert refine_aroma.evaluate('(el) => document.activeElement === el && el.matches(":focus-visible")')
                page.keyboard.press('ArrowDown')
                assert refine_aroma.input_value() == 'floral'
                page.get_by_role('button', name='바꾼 감각으로 다시 보기').focus()
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                assert navigation.value.status == 200
                assert page.locator('#refine-aroma').input_value() == 'floral'
                assert page.locator('#refine-finish').input_value() == 'long'
                assert page.locator('.taste-form input[name="aroma"][value="floral"]').is_checked()
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                page.locator('#refine-aroma').select_option('fruit')
                page.get_by_role('button', name='바꾼 감각으로 다시 보기').click()
                assert page.locator('#refine-aroma').input_value() == 'fruit'
                detail_link = page.get_by_role('link', name='대표 감각 자세히 보기').first
                detail_link.focus()
                assert detail_link.evaluate('(el) => document.activeElement === el && el.matches(":focus-visible")')
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                assert navigation.value.status == 200
                assert page.locator('.taste-style-detail dt').count() == 7
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                return_link = page.get_by_role('link', name='내 답과 결과로 돌아가기')
                return_link.focus()
                assert return_link.evaluate('(el) => document.activeElement === el && el.matches(":focus-visible")')
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                assert navigation.value.status == 200
                assert page.locator('.taste-form input[name="aroma"][value="fruit"]').is_checked()
                assert page.locator('.taste-form input[name="finish"][value="long"]').is_checked()
                page.locator('#style-a').select_option('whisky-sherry')
                page.locator('#style-b').select_option('traditional-makgeolli')
                page.get_by_role('button', name='선택한 두 스타일 비교하기').focus()
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                assert navigation.value.status == 200
                check(page, '나의 술 취향 살펴보기')
                assert '셰리 캐스크 위스키와 달콤한 막걸리 비교' in page.locator(
                    '#taste-compare-result-title').inner_text()
                page.get_by_role('link', name='대표 감각 자세히 보기').first.focus()
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                assert navigation.value.status == 200
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                page.get_by_role('link', name='내 답과 결과로 돌아가기').focus()
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                assert navigation.value.status == 200
                assert '셰리 캐스크 위스키와 달콤한 막걸리 비교' in page.locator(
                    '#taste-compare-result-title').inner_text()
                assert page.locator('.taste-compare-scroll tbody tr').count() == 7
                page.locator('.taste-compare-scroll').focus()
                assert page.locator('.taste-compare-scroll').evaluate(
                    '(el) => document.activeElement === el && el.scrollWidth > el.clientWidth')
                page.keyboard.press('ArrowRight')
                # Native keyboard scrolling can animate after keydown; wait for
                # the real scroll instead of setting scrollLeft through script.
                page.wait_for_function(
                    "() => document.querySelector('.taste-compare-scroll').scrollLeft > 0",
                    timeout=5000)
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')

                swap_link = page.get_by_role('link', name='두 스타일 순서 바꾸기')
                swap_link.focus()
                assert swap_link.evaluate('(el) => document.activeElement === el && el.matches(":focus-visible")')
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                assert navigation.value.status == 200
                assert page.locator('#style-a').input_value() == 'traditional-makgeolli'
                assert page.locator('#style-b').input_value() == 'whisky-sherry'
                assert '달콤한 막걸리와 셰리 캐스크 위스키 비교' in page.locator(
                    '#taste-compare-result-title').inner_text()
                assert page.locator('.taste-form input[name="aroma"][value="fruit"]').is_checked()
                assert page.locator('.taste-compare-scroll tbody tr').count() == 7
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                with page.expect_navigation() as navigation:
                    page.get_by_role('link', name='두 스타일 순서 바꾸기').click()
                assert navigation.value.status == 200
                assert page.locator('#style-a').input_value() == 'whisky-sherry'
                assert page.locator('#style-b').input_value() == 'traditional-makgeolli'

                page.locator('#style-b').select_option('whisky-sherry')
                page.get_by_role('button', name='선택한 두 스타일 비교하기').focus()
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                assert navigation.value.status == 400
                check(page, '선택을 확인해 주세요')
                assert '서로 다른 두 스타일' in page.locator('main').inner_text()
                with page.expect_navigation() as navigation:
                    page.get_by_role('link', name='내 답으로 돌아가 비교 다시 하기').click()
                assert navigation.value.status == 200
                check(page, '나의 술 취향 살펴보기')
                assert page.locator('.taste-form input[type="radio"][name="aroma"][value="fruit"]').is_checked()
                assert page.locator('.taste-form input[type="radio"][name="finish"][value="long"]').is_checked()
                page.locator('#style-a').select_option('whisky-sherry')
                page.locator('#style-b').select_option('traditional-makgeolli')
                page.get_by_role('button', name='선택한 두 스타일 비교하기').focus()
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                assert navigation.value.status == 200
                check(page, '나의 술 취향 살펴보기')
                assert '셰리 캐스크 위스키와 달콤한 막걸리 비교' in page.locator(
                    '#taste-compare-result-title').inner_text()

                recent_url = base + '/admin/orders/test/recent'
                private_ok(page.goto(recent_url))
                check(page, '최근 합성 주문')
                assert '표시할 합성 주문이 없습니다' in page.locator('main').inner_text()
                result = page.goto(base + '/admin/orders/test/rehearsal')
                private_ok(result)
                check(page, '가상 주문 연습')
                order_id = page.locator('input[name="order_id"]').input_value()
                page.locator('input[name="SYNTHETIC-CHEONGJU"]').focus()
                page.keyboard.press('ControlOrMeta+A')
                page.keyboard.type('2')
                page.keyboard.press('Tab')
                assert page.locator('input[name="SYNTHETIC-TAKJU"]').evaluate(
                    '(el) => document.activeElement === el')
                page.keyboard.press('ControlOrMeta+A')
                page.keyboard.type('1')
                page.keyboard.press('Tab')
                assert page.get_by_role('button', name='선택한 수량 확인').evaluate(
                    '(el) => document.activeElement === el')
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                private_ok(navigation.value)
                check(page, '가상 수량 확인')
                assert '가상 청주 · 2개' in page.locator('main').inner_text()
                assert '가상 탁주 · 1개' in page.locator('main').inner_text()
                with cafe24.database() as conn:
                    assert conn.execute('SELECT count(*) FROM ourisul_test_orders').fetchone()[0] == 0
                page.keyboard.press('Tab')
                assert page.get_by_role('button', name='이 가상 수량 기록').evaluate(
                    '(el) => document.activeElement === el')
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                private_ok(navigation.value)
                check(page, '가상 기록 확인')
                assert order_id in page.locator('main').inner_text()
                assert page.url.endswith('/receipt')
                receipt_url = page.url
                assert '실제 Slack 수신이나 배송을 뜻하지 않습니다' in page.locator('main').inner_text()
                with cafe24.database() as conn:
                    assert conn.execute('SELECT order_id FROM ourisul_test_orders').fetchall() == [(order_id,)]
                    assert conn.execute('SELECT item_id, quantity FROM ourisul_test_order_item '
                                        'ORDER BY item_id').fetchall() == [
                                            ('SYNTHETIC-CHEONGJU', 2), ('SYNTHETIC-TAKJU', 1)]
                    assert conn.execute('SELECT status, version FROM ourisul_test_order_state').fetchall() == [
                        ('TEST_CREATED', 0)]
                    assert conn.execute('SELECT to_status FROM ourisul_test_order_event').fetchall() == [
                        ('TEST_CREATED',)]
                    assert conn.execute('SELECT source, status, delivered_at, attempts '
                                        'FROM ourisul_order_notice WHERE order_id = %s',
                                        (order_id,)).fetchall() == [('synthetic', 'TEST_CREATED', None, 0)]
                before_recent = saved_rows(cafe24.database)
                private_ok(page.goto(base + '/admin/orders/test?view=html'))
                recent_link = page.get_by_role('link', name='최근 합성 주문 20건 보기')
                recent_link.focus()
                assert recent_link.evaluate(
                    '(el) => document.activeElement === el && el.matches(":focus-visible")')
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                private_ok(navigation.value)
                check(page, '최근 합성 주문')
                assert page.get_by_role('link', name=f'{order_id} 기록 보기').count() == 1
                assert 'TEST_CREATED' in page.locator('main').inner_text()
                status_filter = page.get_by_label('현재 가상 상태', exact=True)
                status_filter.focus()
                assert status_filter.evaluate(
                    '(el) => document.activeElement === el && el.matches(":focus-visible")')
                status_filter.select_option('TEST_PREPARED')
                filter_button = page.get_by_role('button', name='상태로 조회')
                filter_button.focus()
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                private_ok(navigation.value)
                check(page, '최근 합성 주문')
                assert status_filter.input_value() == 'TEST_PREPARED'
                assert '선택한 상태의 합성 주문이 없습니다' in page.locator('main').inner_text()
                assert page.get_by_role('link', name=f'{order_id} 기록 보기').count() == 0
                assert saved_rows(cafe24.database) == before_recent
                all_link = page.get_by_role('link', name='모든 상태 보기')
                all_link.focus()
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                private_ok(navigation.value)
                check(page, '최근 합성 주문')
                assert status_filter.input_value() == ''
                assert page.get_by_role('link', name=f'{order_id} 기록 보기').count() == 1
                status_filter.select_option('TEST_CREATED')
                page.get_by_role('button', name='상태로 조회').click()
                check(page, '최근 합성 주문')
                page.get_by_role('link', name=f'{order_id} 기록 보기').click()
                check(page, '합성 주문 배송 상태')
                return_link = page.get_by_role('link', name='선택한 상태의 최근 목록으로 돌아가기')
                return_link.focus()
                assert return_link.evaluate(
                    '(el) => document.activeElement === el && el.matches(":focus-visible")')
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                private_ok(navigation.value)
                check(page, '최근 합성 주문')
                assert status_filter.input_value() == 'TEST_CREATED'
                assert page.get_by_role('link', name=f'{order_id} 기록 보기').count() == 1
                assert saved_rows(cafe24.database) == before_recent
                assert page.goto(base + '/admin/orders/test/recent?status=NOT_REAL').status == 400
                check(page, '합성 주문 상태 선택 확인')
                assert page.get_by_role('link', name='모든 상태 보기').count() == 1
                private_ok(page.goto(base + '/admin/orders/test/recent'))
                assert saved_rows(cafe24.database) == before_recent
                history_link = page.get_by_role('link', name=f'{order_id} 기록 보기')
                history_link.focus()
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                private_ok(navigation.value)
                check(page, '합성 주문 배송 상태')
                assert page.locator('body').evaluate('(body) => body.scrollWidth <= innerWidth')
                # The browser reads the same exact outbox row that the real synthetic
                # sender claims. Only its HTTP transport is replaced with a fake.
                timeline_url = base + f'/admin/orders/test/{order_id}/history?view=html'
                snapshot_url = base + f'/admin/orders/test/{order_id}/history?view=snapshot'
                webhook = 'https://hooks.slack.com/services/VERIFY/VERIFY/SYNTHETIC'
                posts = []

                def fake_post(url, **kwargs):
                    posts.append((url, kwargs))
                    if len(posts) == 1:
                        raise requests.Timeout('synthetic verifier timeout')
                    return SimpleNamespace(status_code=200, text='ok')

                notice_labels = {'ready': '발송 대기', 'deferred': '재시도 대기',
                                 'delivered': '전송 기록 완료'}

                def notice_view(state, attempts, time_key=None, time_label=None):
                    private_ok(page.goto(timeline_url))
                    check(page, '합성 주문 배송 상태')
                    assert f'{state} ({notice_labels[state]})' in page.locator('dl').inner_text()
                    assert f'{attempts}회' in page.locator('dl').inner_text()
                    assert '실제 Slack 수신을 보장하지 않습니다' in page.locator('main').inner_text()
                    snapshot_response = page.goto(snapshot_url)
                    private_ok(snapshot_response)
                    notice = snapshot_response.json()['notice']
                    assert (notice['state'], notice['attempts']) == (state, attempts)
                    private_ok(page.goto(timeline_url))
                    if time_key:
                        rendered_time = page.locator('dt', has_text=time_label).locator(
                            'xpath=following-sibling::dd[1]/time')
                        assert rendered_time.count() == 1
                        assert rendered_time.get_attribute('datetime') == notice[time_key]
                    return notice

                ready_rows = saved_rows(cafe24.database)
                notice_view('ready', 0)
                assert saved_rows(cafe24.database) == ready_rows
                with patch.dict(os.environ, {
                        'SYNTHETIC_ORDER_NOTIFICATIONS_ENABLED': 'true',
                        'SLACK_TEST_ORDER_WEBHOOK_URL': webhook,
                        'SLACK_ORDER_WEBHOOK_URL':
                            'https://hooks.slack.com/services/VERIFY/VERIFY/REAL'}):
                    assert notices.deliver_synthetic_pending(cafe24.database, order_id,
                                                             post=fake_post) == {
                                                                 'delivered': 0, 'failed': 1}
                    deferred = notice_view('deferred', 1, 'retry_at', '재시도 예정 시각')
                    assert deferred['retry_at']
                    deferred_rows = saved_rows(cafe24.database)
                    assert notices.deliver_synthetic_pending(cafe24.database, order_id,
                                                             post=fake_post) == {
                                                                 'delivered': 0, 'failed': 0}
                    assert len(posts) == 1
                    assert saved_rows(cafe24.database) == deferred_rows
                    with cafe24.database() as conn:
                        conn.execute('''UPDATE ourisul_order_notice
                            SET next_attempt_at = now() - interval '1 second'
                            WHERE source = 'synthetic' AND order_id = %s''', (order_id,))
                    assert notices.deliver_synthetic_pending(cafe24.database, order_id,
                                                             post=fake_post) == {
                                                                 'delivered': 1, 'failed': 0}
                    delivered = notice_view('delivered', 2, 'delivered_at', '전송 기록 시각')
                    assert delivered['delivered_at']
                    delivered_rows = saved_rows(cafe24.database)
                    for table in ready_rows:
                        if table != 'ourisul_order_notice':
                            assert delivered_rows[table] == ready_rows[table], table
                    assert notices.deliver_synthetic_pending(cafe24.database, order_id,
                                                             post=fake_post) == {
                                                                 'delivered': 0, 'failed': 0}
                    assert len(posts) == 2
                    assert saved_rows(cafe24.database) == delivered_rows
                for url, kwargs in posts:
                    assert url == webhook
                    assert kwargs == {'json': {'text': f'[테스트·미운영] {order_id}'},
                                      'timeout': (5, 15), 'allow_redirects': False}
                private_ok(page.goto(receipt_url))
                check(page, '가상 기록 확인')
                assert 'delivered (전송 기록 완료)' in page.locator('main').inner_text()
                assert '실제 Slack 수신이나 배송을 뜻하지 않습니다' in page.locator('main').inner_text()
                assert saved_rows(cafe24.database) == delivered_rows
                page.keyboard.press('Tab')
                assert page.get_by_role('link', name='합성 배송 상태 보기').evaluate(
                    '(el) => document.activeElement === el')
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                private_ok(navigation.value)
                for version, status, button in (
                        (0, 'TEST_CREATED', '합성 준비 완료'),
                        (1, 'TEST_PREPARED', '합성 발송 처리'),
                        (2, 'TEST_SHIPPED', '합성 배송 완료')):
                    check(page, '합성 주문 배송 상태')
                    assert page.locator('main p').filter(has_text='현재 상태:').locator('strong').inner_text() == status
                    page.keyboard.press('Tab')
                    assert page.get_by_role('button', name=button).evaluate(
                        '(el) => document.activeElement === el')
                    with page.expect_navigation() as navigation:
                        page.keyboard.press('Enter')
                    private_ok(navigation.value)
                    with cafe24.database() as conn:
                        assert conn.execute('SELECT status, version FROM ourisul_test_order_state '
                                            'WHERE order_id = %s', (order_id,)).fetchone() == (
                                                ('TEST_PREPARED', 'TEST_SHIPPED', 'TEST_DELIVERED')[version], version + 1)
                check(page, '합성 주문 배송 상태')
                assert page.locator('main p').filter(has_text='현재 상태:').locator('strong').inner_text() == 'TEST_DELIVERED'
                assert page.get_by_role('button').count() == 0
                with cafe24.database() as conn:
                    assert conn.execute('SELECT version, to_status FROM ourisul_test_order_event '
                                        'WHERE order_id = %s ORDER BY version', (order_id,)).fetchall() == [
                                            (0, 'TEST_CREATED'), (1, 'TEST_PREPARED'),
                                            (2, 'TEST_SHIPPED'), (3, 'TEST_DELIVERED')]

                # Exercise both connection-loss timings through the real browser POST.
                # After-commit mode writes only to this disposable schema.
                for failure in ('before_write', 'after_commit'):
                    response = page.goto(base + '/admin/orders/test/rehearsal')
                    private_ok(response)
                    check(page, '가상 주문 연습')
                    retry_id = page.locator('input[name="order_id"]').input_value()
                    page.locator('input[name="SYNTHETIC-CHEONGJU"]').fill('2')
                    page.locator('input[name="SYNTHETIC-TAKJU"]').fill('1')
                    with page.expect_navigation() as navigation:
                        page.get_by_role('button', name='선택한 수량 확인').click()
                    private_ok(navigation.value)
                    check(page, '가상 수량 확인')
                    assert retry_id == page.locator('input[name="order_id"]').input_value()
                    review_csrf = page.locator('input[name="csrf"]').input_value()
                    assert '가상 청주 · 2개' in page.locator('main').inner_text()
                    assert '가상 탁주 · 1개' in page.locator('main').inner_text()
                    before = saved_rows(cafe24.database)
                    original_record = test_orders.record_test_order

                    def disconnected(*args, **kwargs):
                        if failure == 'after_commit':
                            original_record(*args, **kwargs)
                        raise OperationalError('injected browser rehearsal failure')

                    with patch.object(test_orders, 'record_test_order', side_effect=disconnected):
                        with page.expect_navigation() as navigation:
                            page.get_by_role('button', name='이 가상 수량 기록').click()
                        failed = navigation.value
                    assert failed.status == 503, failed.url
                    assert failed.headers.get('cache-control') == 'no-store'
                    assert failed.headers.get('referrer-policy') == 'no-referrer'
                    check(page, '가상 기록을 지금 확인할 수 없습니다')
                    assert retry_id in page.locator('main').inner_text()
                    assert page.get_by_role('link', name='이 ID의 저장 기록 확인하기').get_attribute(
                        'href') == f'/admin/orders/test/{retry_id}/history?view=html'
                    after_failure = saved_rows(cafe24.database)
                    if failure == 'before_write':
                        assert after_failure == before, 'Failed pre-write request changed a ledger'
                    else:
                        assert after_failure != before, 'Ambiguous post-commit request did not persist'

                    # The recovery form replays the original reviewed request exactly.
                    assert retry_id == page.locator('form input[name="order_id"]').input_value()
                    assert review_csrf == page.locator('form input[name="csrf"]').input_value()
                    page.get_by_role('link', name='이 ID의 저장 기록 확인하기').focus()
                    page.keyboard.press('Tab')
                    assert page.get_by_role('button', name='같은 가상 기록 요청 다시 시도').evaluate(
                        '(el) => document.activeElement === el')
                    with page.expect_navigation() as navigation:
                        page.keyboard.press('Enter')
                    private_ok(navigation.value)
                    check(page, '가상 기록 확인')
                    assert retry_id in page.locator('main').inner_text()
                    assert '가상 청주 · 2개' in page.locator('main').inner_text()
                    assert '가상 탁주 · 1개' in page.locator('main').inner_text()
                    after_retry = saved_rows(cafe24.database)
                    if failure == 'after_commit':
                        assert after_retry == after_failure, 'Exact-ID retry duplicated a ledger row'
                    with cafe24.database() as conn:
                        assert conn.execute('SELECT count(*) FROM ourisul_test_orders WHERE order_id = %s',
                                            (retry_id,)).fetchone()[0] == 1
                        assert conn.execute('SELECT item_id, quantity FROM ourisul_test_order_item '
                                            'WHERE order_id = %s ORDER BY item_id', (retry_id,)).fetchall() == [
                                                ('SYNTHETIC-CHEONGJU', 2), ('SYNTHETIC-TAKJU', 1)]
                        assert conn.execute('SELECT status, version FROM ourisul_test_order_state '
                                            'WHERE order_id = %s', (retry_id,)).fetchall() == [
                                                ('TEST_CREATED', 0)]
                        assert conn.execute('SELECT to_status FROM ourisul_test_order_event '
                                            'WHERE order_id = %s', (retry_id,)).fetchall() == [
                                                ('TEST_CREATED',)]
                        assert conn.execute('SELECT source, status, delivered_at, attempts '
                                            'FROM ourisul_order_notice WHERE order_id = %s',
                                            (retry_id,)).fetchall() == [
                                                ('synthetic', 'TEST_CREATED', None, 0)]

                # Browser-rendered recovery pages, including a long ID and lookup retry.
                response = page.goto(base + '/admin/orders/test/lookup?order_id=invalid')
                assert response.status == 404
                check(page, '합성 주문을 찾을 수 없습니다')
                page.keyboard.press('Tab')
                assert page.get_by_role('link', name='합성 주문 다시 조회하기').evaluate(
                    '(el) => document.activeElement === el')
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                private_ok(navigation.value)
                check(page, '합성 주문 배송 조회')
                response = page.goto(base + '/admin/orders/test/rehearsal/' + 'TEST-' + 'f' * 32 + '/receipt')
                assert response.status == 404
                check(page, '가상 기록을 확인할 수 없습니다')

                # Saved channel records are fictional and live only in this
                # disposable schema. Browser reads must never change them.
                inbox_path = '/admin/orders/channels'
                with cafe24.database() as conn:
                    notices.channel_schema(conn)
                    for i in range(27):
                        conn.execute('''INSERT INTO ourisul_order_notice
                            (source, order_id, status, ordered_at, item_count, created_at)
                            VALUES (%s, %s, 'FIRST', '2026-10-01T00:00:00Z', 0, %s)''',
                            ('cafe24' if i % 2 else 'coupang', f'BROWSER-{i:02}',
                             datetime(2026, 10, 1, tzinfo=timezone.utc) + timedelta(seconds=i)))
                    conn.execute('''INSERT INTO ourisul_order_notice
                        (source, order_id, status, ordered_at, item_count)
                        VALUES ('synthetic', 'TEST-browser-inbox', 'TEST', '2026-10-01', 0)''')
                notices.record_orders('cafe24', [{'order_id': 'BROWSER-25', 'status': 'PACKED',
                    'ordered_at': '2026-10-01T00:00:00Z', 'item_count': 0}], cafe24.database)
                with cafe24.database() as conn:
                    for n in range(1, 31):
                        conn.execute('''INSERT INTO ourisul_channel_order_event
                            (source, order_id, status, observed_at)
                            VALUES ('cafe24', 'BROWSER-25', %s, %s)''',
                            (f'HISTORY-{n:02}', datetime(2026, 10, 1, tzinfo=timezone.utc)))

                def channel_rows():
                    with cafe24.database() as conn:
                        return tuple(conn.execute('SELECT * FROM ' + table + ' ORDER BY ' + order).fetchall()
                                     for table, order in (
                                         ('ourisul_order_notice', 'source, order_id'),
                                         ('ourisul_channel_order_state', 'source, order_id'),
                                         ('ourisul_channel_order_event', 'id')))

                inbox_before = channel_rows()
                private_ok(page.goto(base + inbox_path))
                for source, label, expected in (('cafe24', '카페24', 13),
                                                 ('coupang', '쿠팡', 14)):
                    filter_nav = page.get_by_role('navigation', name='저장 기록 채널 필터')
                    filter_link = filter_nav.get_by_role('link', name=label, exact=True)
                    filter_link.focus()
                    assert filter_link.evaluate('(el) => document.activeElement === el && el.matches(":focus-visible")')
                    with page.expect_navigation() as navigation:
                        page.keyboard.press('Enter')
                    private_ok(navigation.value)
                    check(page, '채널 주문 기록')
                    assert page.locator('tbody tr').count() == expected
                    assert set(page.locator('tbody tr td:first-child').all_inner_texts()) == {source}
                    assert page.get_by_role('link', name='이전 기록 보기 →').count() == 0
                    assert channel_rows() == inbox_before
                page.get_by_role('navigation', name='저장 기록 채널 필터').get_by_role(
                    'link', name='전체', exact=True).focus()
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                private_ok(navigation.value)
                check(page, '채널 주문 기록')
                assert page.locator('tbody tr').count() == 25
                assert 'PACKED' in page.locator('main').inner_text()
                assert 'TEST-browser-inbox' not in page.locator('main').inner_text()
                first_ids = page.locator('tbody tr td:nth-child(2)').all_inner_texts()
                next_link = page.get_by_role('link', name='이전 기록 보기 →')
                next_href = next_link.get_attribute('href')
                assert next_href.startswith(inbox_path + '?cursor=')
                scroll_region = page.get_by_role('region', name='저장된 주문 요약')
                assert scroll_region.evaluate('(el) => el.scrollWidth > el.clientWidth')
                scroll_region.focus()
                assert scroll_region.evaluate('(el) => document.activeElement === el')
                page.keyboard.press('Tab')
                empty_history_link = page.get_by_role(
                    'link', name='coupang 주문 BROWSER-26 수집 기록 보기')
                assert empty_history_link.evaluate(
                    '(el) => document.activeElement === el && el.matches(":focus-visible")')
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                private_ok(navigation.value)
                check(page, '주문 수집 기록')
                assert '이 주문의 저장된 상태 변화 기록이 없습니다' in page.locator('main').inner_text()
                private_ok(page.goto(base + inbox_path))
                row_link = page.get_by_role('link', name='cafe24 주문 BROWSER-25 수집 기록 보기')
                row_link.focus()
                assert row_link.evaluate('(el) => document.activeElement === el && el.matches(":focus-visible")')
                assert row_link.get_attribute('href') == (
                    inbox_path + '/history?source=cafe24&order_id=BROWSER-25')
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                private_ok(navigation.value)
                check(page, '주문 수집 기록')
                assert 'HISTORY-30' in page.locator('main').inner_text()
                assert channel_rows() == inbox_before
                private_ok(page.goto(base + inbox_path))
                next_link = page.get_by_role('link', name='이전 기록 보기 →')
                next_link.focus()
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                private_ok(navigation.value)
                check(page, '채널 주문 기록')
                assert page.locator('tbody tr').count() == 2
                second_ids = page.locator('tbody tr td:nth-child(2)').all_inner_texts()
                assert len(set(first_ids + second_ids)) == 27
                assert set(first_ids + second_ids) == {f'BROWSER-{i:02}' for i in range(27)}
                assert page.get_by_role('link', name='이전 기록 보기 →').count() == 0
                first_link = page.get_by_role('link', name='처음 기록으로 돌아가기')
                assert first_link.get_attribute('href') == inbox_path
                scroll_region = page.get_by_role('region', name='저장된 주문 요약')
                assert scroll_region.evaluate('(el) => el.scrollWidth > el.clientWidth')
                scroll_region.focus()
                assert scroll_region.evaluate('(el) => document.activeElement === el')
                first_link.focus()
                assert first_link.evaluate('(el) => document.activeElement === el')
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                private_ok(navigation.value)
                check(page, '채널 주문 기록')
                assert page.locator('tbody tr td:nth-child(2)').all_inner_texts() == first_ids
                assert channel_rows() == inbox_before

                @contextmanager
                def failing_connect():
                    raise OperationalError('private browser database diagnostic')
                    yield

                @contextmanager
                def failing_read():
                    with cafe24.database() as conn:
                        class ConnectionProxy:
                            def execute(self, query, params=None):
                                if 'WITH page AS' in query:
                                    raise OperationalError('private browser database diagnostic')
                                return conn.execute(query, params)
                        yield ConnectionProxy()

                original_saved_orders = channel_inbox.saved_orders
                for path in (inbox_path, next_href):
                    for failed_connect in (failing_connect, failing_read):
                        with patch.object(channel_inbox, 'saved_orders',
                                          side_effect=lambda selected, **kwargs: original_saved_orders(
                                              selected, connect=failed_connect, **kwargs)):
                            failed = page.goto(base + path)
                        assert failed.status == 503, failed.url
                        assert failed.headers.get('cache-control') == 'no-store'
                        assert failed.headers.get('referrer-policy') == 'no-referrer'
                        check(page, '채널 주문 기록을 불러올 수 없습니다')
                        content = page.locator('main').inner_text()
                        assert '주문 기록이 없다는 뜻은 아닙니다' in content
                        assert 'private browser database diagnostic' not in page.content()
                        assert '저장된 채널 주문 기록이 없습니다' not in content
                        retry = page.get_by_role('link', name='이 페이지 다시 시도')
                        assert retry.get_attribute('href') == path
                        page.keyboard.press('Tab')
                        assert retry.evaluate('(el) => document.activeElement === el')
                        with page.expect_navigation() as navigation:
                            page.keyboard.press('Enter')
                        private_ok(navigation.value)
                        check(page, '채널 주문 기록')
                        assert page.locator('tbody tr').count() == (25 if path == inbox_path else 2)
                        assert channel_rows() == inbox_before

                # Search an older saved order through the rendered form. A
                # second channel has the same ID, so the selected source must
                # remain part of the identity throughout the browser flow.
                with cafe24.database() as conn:
                    conn.execute('''INSERT INTO ourisul_order_notice
                        (source, order_id, status, ordered_at, item_count, created_at)
                        VALUES ('coupang', 'BROWSER-01', 'OTHER-FIRST',
                                '2026-10-01T00:00:00Z', 0, '2026-10-01T00:00:00Z')''')
                for status in ('CAFE-OBSERVED', 'CAFE-CHANGED'):
                    notices.record_orders('cafe24', [{
                        'order_id': 'BROWSER-01', 'status': status,
                        'ordered_at': '2026-10-01T00:00:00Z', 'item_count': 0,
                    }], cafe24.database)
                lookup_before = channel_rows()
                private_ok(page.goto(base + inbox_path))
                assert page.get_by_label('채널', exact=True).count() == 1
                assert page.get_by_label('저장된 주문 ID').count() == 1
                assert page.get_by_label('채널', exact=True).locator('option').count() == 2
                page.get_by_label('채널', exact=True).select_option('cafe24')
                page.get_by_label('저장된 주문 ID').focus()
                page.keyboard.type('BROWSER-01')
                page.keyboard.press('Tab')
                assert page.get_by_role('button', name='저장 기록 찾기').evaluate(
                    '(el) => document.activeElement === el')
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                private_ok(navigation.value)
                check(page, '채널 주문 기록')
                assert page.locator('tbody tr').count() == 1
                result_row = page.locator('tbody tr')
                assert result_row.locator('td').nth(0).inner_text() == 'cafe24'
                assert result_row.locator('td').nth(1).inner_text() == 'BROWSER-01'
                assert result_row.locator('td').nth(2).inner_text() == 'FIRST'
                assert 'CAFE-CHANGED' in result_row.locator('td').nth(3).inner_text()
                assert 'CAFE-OBSERVED' in result_row.locator('td').nth(4).inner_text()
                assert 'OTHER-FIRST' not in page.locator('main').inner_text()
                assert page.get_by_label('채널', exact=True).input_value() == 'cafe24'
                assert page.get_by_label('저장된 주문 ID').input_value() == 'BROWSER-01'
                scroll_region = page.get_by_role('region', name='저장된 주문 요약')
                assert scroll_region.evaluate('(el) => el.scrollWidth > el.clientWidth')
                assert channel_rows() == lookup_before

                # Exact lookup exposes older saved observations through a
                # keyboard-operable, bounded history page at mobile width.
                private_ok(page.goto(base + inbox_path + '?source=cafe24&order_id=BROWSER-25'))
                history_link = page.get_by_role('link', name='이 주문의 이전 수집 기록 보기')
                history_link.focus()
                assert history_link.evaluate('(el) => document.activeElement === el')
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                private_ok(navigation.value)
                check(page, '주문 수집 기록')
                assert page.locator('main li').count() == 25
                assert 'HISTORY-30' in page.locator('main').inner_text()
                assert 'HISTORY-06' in page.locator('main').inner_text()
                assert 'HISTORY-05' not in page.locator('main').inner_text()
                older_link = page.get_by_role('link', name='이전 수집 기록 보기 →')
                older_link.focus()
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                private_ok(navigation.value)
                check(page, '주문 수집 기록')
                assert [entry.split(' · ')[0] for entry in page.locator('main li').all_inner_texts()] == [
                    'HISTORY-05', 'HISTORY-04', 'HISTORY-03', 'HISTORY-02',
                    'HISTORY-01', 'PACKED', 'FIRST']
                assert page.get_by_role('link', name='이전 수집 기록 보기 →').count() == 0
                assert channel_rows() == lookup_before

                private_ok(page.goto(base + inbox_path + '?source=cafe24&order_id=BROWSER-01'))
                page.get_by_label('채널', exact=True).select_option('coupang')
                page.get_by_label('저장된 주문 ID').focus()
                page.keyboard.press('ControlOrMeta+A')
                page.keyboard.type('BROWSER-01')
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                private_ok(navigation.value)
                check(page, '채널 주문 기록')
                assert page.locator('tbody tr').count() == 1
                assert 'OTHER-FIRST' in page.locator('tbody tr').inner_text()
                assert 'CAFE-CHANGED' not in page.locator('main').inner_text()

                page.get_by_label('저장된 주문 ID').focus()
                page.keyboard.press('ControlOrMeta+A')
                page.keyboard.type('BROWSER-MISSING')
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                private_ok(navigation.value)
                check(page, '채널 주문 기록')
                assert page.locator('tbody tr').count() == 0
                assert '일치하는 저장 기록이 없습니다' in page.locator('main').inner_text()
                assert '채널의 주문 존재 여부를 뜻하지 않습니다' in page.locator('main').inner_text()
                assert channel_rows() == lookup_before

                lookup_path = inbox_path + '?source=cafe24&order_id=BROWSER-01'
                with patch.object(channel_inbox, 'saved_orders',
                                  side_effect=lambda *args, **kwargs: original_saved_orders(
                                      *args, connect=failing_read, **kwargs)):
                    failed = page.goto(base + lookup_path)
                assert failed.status == 503
                check(page, '채널 주문 기록을 불러올 수 없습니다')
                assert 'private browser database diagnostic' not in page.content()
                retry = page.get_by_role('link', name='이 페이지 다시 시도')
                assert retry.get_attribute('href') == lookup_path
                retry.focus()
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                private_ok(navigation.value)
                check(page, '채널 주문 기록')
                assert page.locator('tbody tr td').nth(1).inner_text() == 'BROWSER-01'
                assert channel_rows() == lookup_before

                # The status-change view uses saved observations only. Its
                # links remain operable by keyboard at the 320px viewport.
                private_ok(page.goto(base + inbox_path))
                changed_link = page.get_by_role(
                    'navigation', name='저장된 상태 변화 필터').get_by_role(
                    'link', name='저장된 상태가 바뀐 주문만')
                changed_link.focus()
                assert changed_link.evaluate(
                    '(el) => document.activeElement === el && el.matches(":focus-visible")')
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                private_ok(navigation.value)
                check(page, '채널 주문 기록')
                assert page.locator('tbody tr').count() == 2
                assert set(page.locator('tbody tr td:nth-child(2)').all_inner_texts()) == {
                    'BROWSER-01', 'BROWSER-25'}
                assert 'changed=1' in page.url
                assert 'TEST-browser-inbox' not in page.locator('main').inner_text()
                assert channel_rows() == lookup_before
                source_link = page.get_by_role(
                    'navigation', name='저장 기록 채널 필터').get_by_role(
                    'link', name='쿠팡', exact=True)
                source_link.focus()
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                private_ok(navigation.value)
                check(page, '채널 주문 기록')
                assert 'changed=1' in page.url and 'source=coupang' in page.url
                assert page.locator('tbody tr').count() == 0
                assert '이 조건에 맞는 저장된 상태 변화 주문이 없습니다' in page.locator('main').inner_text()
                assert channel_rows() == lookup_before
                assert page.goto(base + inbox_path + '?changed=0').status == 400
                assert page.goto(base + inbox_path + '?changed=1&source=cafe24&order_id=BROWSER-01').status == 400

                changed_path = inbox_path + '?changed=1&source=cafe24'
                with patch.object(channel_inbox, 'saved_orders',
                                  side_effect=lambda *args, **kwargs: original_saved_orders(
                                      *args, connect=failing_read, **kwargs)):
                    failed = page.goto(base + changed_path)
                assert failed.status == 503
                check(page, '채널 주문 기록을 불러올 수 없습니다')
                retry = page.get_by_role('link', name='이 페이지 다시 시도')
                retry_url = urlparse(retry.get_attribute('href'))
                expected_url = urlparse(changed_path)
                assert retry_url.path == expected_url.path
                assert parse_qs(retry_url.query) == parse_qs(expected_url.query)
                retry.focus()
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                private_ok(navigation.value)
                check(page, '채널 주문 기록')
                assert page.locator('tbody tr').count() == 2
                assert channel_rows() == lookup_before

                # A missing saved success timestamp is an internal notice
                # state, not proof that an external recipient did not receive it.
                with cafe24.database() as conn:
                    conn.execute('''UPDATE ourisul_order_notice SET delivered_at = %s
                        WHERE (source, order_id) IN (('cafe24', 'BROWSER-25'),
                                                    ('coupang', 'BROWSER-26'))''',
                                 (datetime(2026, 10, 2, tzinfo=timezone.utc),))
                pending_before = channel_rows()
                private_ok(page.goto(base + inbox_path))
                pending_link = page.get_by_role(
                    'navigation', name='저장된 알림 전달 필터').get_by_role(
                    'link', name='전달 성공 기록 없음')
                pending_link.focus()
                assert pending_link.evaluate(
                    '(el) => document.activeElement === el && el.matches(":focus-visible")')
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                private_ok(navigation.value)
                check(page, '채널 주문 기록')
                assert page.locator('tbody tr').count() == 25
                assert '실제 알림 미수신 여부' in page.locator('main').inner_text()
                pending_next = page.get_by_role('link', name='이전 기록 보기 →')
                pending_next_href = pending_next.get_attribute('href')
                assert parse_qs(urlparse(pending_next_href).query)['pending'] == ['1']
                pending_next.focus()
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                private_ok(navigation.value)
                check(page, '채널 주문 기록')
                assert page.locator('tbody tr').count() == 1
                assert parse_qs(urlparse(page.url).query)['pending'] == ['1']
                assert channel_rows() == pending_before

                # Review worker-eligible saved notices by keyboard. The view
                # excludes future retries and active leases without sending.
                with cafe24.database() as conn:
                    conn.execute('''UPDATE ourisul_order_notice
                        SET next_attempt_at = now() + interval '1 day'
                        WHERE source = 'cafe24' AND order_id = 'BROWSER-03' ''')
                    conn.execute('''UPDATE ourisul_order_notice
                        SET lease_until = now() + interval '1 day'
                        WHERE source = 'cafe24' AND order_id = 'BROWSER-05' ''')
                pending_before = channel_rows()
                private_ok(page.goto(base + inbox_path))
                ready_link = page.get_by_role(
                    'navigation', name='내부 재시도 준비 필터').get_by_role(
                    'link', name='현재 재시도 대상')
                ready_link.focus()
                assert ready_link.evaluate(
                    '(el) => document.activeElement === el && el.matches(":focus-visible")')
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                private_ok(navigation.value)
                check(page, '채널 주문 기록')
                ready_ids = page.locator('tbody tr td:nth-child(2)').all_inner_texts()
                assert 'BROWSER-03' not in ready_ids and 'BROWSER-05' not in ready_ids
                assert 'BROWSER-01' in ready_ids
                assert '이 화면은 재시도를 실행하지 않습니다' in page.locator('main').inner_text()
                assert channel_rows() == pending_before
                empty_ready_path = inbox_path + '?source=coupang&changed=1&ready=1'
                private_ok(page.goto(base + empty_ready_path))
                check(page, '채널 주문 기록')
                assert '현재 재시도 조건에 맞는 저장된 알림 기록이 없습니다' in page.locator('main').inner_text()
                assert page.get_by_role('link', name='재시도 조건을 빼고 다시 보기').count() == 1
                with patch.object(channel_inbox, 'saved_orders',
                                  side_effect=lambda *args, **kwargs: original_saved_orders(
                                      *args, connect=failing_read, **kwargs)):
                    failed = page.goto(base + empty_ready_path)
                assert failed.status == 503
                check(page, '채널 주문 기록을 불러올 수 없습니다')
                assert parse_qs(urlparse(page.get_by_role(
                    'link', name='이 페이지 다시 시도').get_attribute('href')).query) == {
                    'source': ['coupang'], 'changed': ['1'], 'ready': ['1']}
                assert channel_rows() == pending_before

                # The per-order notice page remains private and keyboard
                # reachable on the narrow admin viewport.
                private_ok(page.goto(base + inbox_path + '?source=cafe24&order_id=BROWSER-01'))
                detail_link = page.get_by_role('link', name='이 주문의 알림 기록 보기')
                detail_link.focus()
                assert detail_link.evaluate(
                    '(el) => document.activeElement === el && el.matches(":focus-visible")')
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                private_ok(navigation.value)
                check(page, '저장된 알림 기록')
                assert '실제 Slack 미수신을 증명하지 않으며' in page.locator('main').inner_text()
                assert 'BROWSER-01' in page.locator('main').inner_text()
                assert channel_rows() == pending_before

                combined_path = inbox_path + '?source=cafe24&changed=1&pending=1'
                private_ok(page.goto(base + combined_path))
                check(page, '채널 주문 기록')
                assert page.locator('tbody tr td:nth-child(2)').all_inner_texts() == ['BROWSER-01']
                assert page.get_by_role('link', name='이전 기록 보기 →').count() == 0
                source_link = page.get_by_role(
                    'navigation', name='저장 기록 채널 필터').get_by_role(
                    'link', name='쿠팡', exact=True)
                source_link.focus()
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                private_ok(navigation.value)
                check(page, '채널 주문 기록')
                assert page.locator('tbody tr').count() == 0
                assert '이 조건에 맞는 저장된 주문 기록이 없습니다' in page.locator('main').inner_text()
                assert parse_qs(urlparse(page.url).query) == {
                    'source': ['coupang'], 'changed': ['1'], 'pending': ['1']}
                assert page.goto(base + inbox_path + '?pending=0').status == 400
                assert page.goto(base + inbox_path + '?pending=1&pending=1').status == 400
                assert page.goto(base + inbox_path + '?source=cafe24&order_id=BROWSER-01&pending=1').status == 400
                with patch.object(channel_inbox, 'saved_orders',
                                  side_effect=lambda *args, **kwargs: original_saved_orders(
                                      *args, connect=failing_read, **kwargs)):
                    failed = page.goto(base + combined_path)
                assert failed.status == 503
                check(page, '채널 주문 기록을 불러올 수 없습니다')
                retry = page.get_by_role('link', name='이 페이지 다시 시도')
                assert parse_qs(urlparse(retry.get_attribute('href')).query) == {
                    'source': ['cafe24'], 'changed': ['1'], 'pending': ['1']}
                retry.focus()
                with page.expect_navigation() as navigation:
                    page.keyboard.press('Enter')
                private_ok(navigation.value)
                check(page, '채널 주문 기록')
                assert page.locator('tbody tr td:nth-child(2)').all_inner_texts() == ['BROWSER-01']
                assert channel_rows() == pending_before

                from psycopg.conninfo import make_conninfo
                sandbox_env = {'CUSTOMER_ORDER_REHEARSAL_ENABLED': 'true',
                               'CUSTOMER_REHEARSAL_DATABASE_URL': isolated_dsn,
                               'DATABASE_URL': make_conninfo(dsn, dbname='ourisul_production_not_connected')}
                customer_database = lambda: psycopg.connect(isolated_dsn, connect_timeout=10)
                with patch.dict(os.environ, sandbox_env), patch('app.products_for_page',
                                                               return_value=([], None, False)):
                    before_landing = saved_rows(customer_database)
                    landing = page.goto(base + '/')
                    assert landing.status == 200
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                    preview = page.locator('#rehearsal-preview')
                    assert preview.get_by_role('heading', name='가상 주문과 배송 상태 연습').count() == 1
                    assert preview.locator('ol li').count() == 4
                    assert '실제 주문·결제·상품 준비·택배 발송·배송과 연결되지 않습니다.' in preview.inner_text()
                    assert page.get_by_role('link', name='가상 주문 흐름 연습').count() == 1
                    assert saved_rows(customer_database) == before_landing
                    link = preview.get_by_role('link', name='가상 주문·배송 단계 연습하기')
                    assert link.count() == 1
                    link.focus()
                    with page.expect_navigation() as navigation:
                        page.keyboard.press('Enter')
                    private_ok(navigation.value)
                    check(page, '가상 주문 연습')
                    fictional_id = page.locator('input[name="order_id"][type="hidden"]').input_value()
                    page.locator('input[name="SYNTHETIC-CHEONGJU"]').fill('2')
                    page.locator('input[name="SYNTHETIC-TAKJU"]').fill('1')
                    before_invalid = saved_rows(customer_database)
                    page.locator('input[name="SYNTHETIC-CHEONGJU"]').fill('11')
                    with page.expect_navigation() as navigation:
                        page.locator('form[action="/order-rehearsal/review"]').evaluate('(form) => form.submit()')
                    assert navigation.value.status == 400
                    check(page, '가상 수량을 확인해 주세요')
                    assert page.get_by_role('alert').count() == 1
                    assert page.locator('input[name="SYNTHETIC-CHEONGJU"]').input_value() == ''
                    assert page.locator('input[name="SYNTHETIC-TAKJU"]').input_value() == '1'
                    assert page.locator('input[name="order_id"][type="hidden"]').input_value() == fictional_id
                    assert saved_rows(customer_database) == before_invalid
                    page.locator('input[name="SYNTHETIC-CHEONGJU"]').fill('2')
                    page.get_by_role('button', name='선택한 가상 수량 확인').focus()
                    with page.expect_navigation() as navigation:
                        page.keyboard.press('Enter')
                    private_ok(navigation.value)
                    check(page, '가상 수량 확인')
                    assert '가상 청주 · 2개' in page.locator('main').inner_text()
                    assert '직접 입력하거나 기록 주소를 열어도 조회할 수 없습니다' in page.locator('main').inner_text()
                    assert page.get_by_role('alert').count() == 0
                    before_second_tab = saved_rows(customer_database)
                    second_tab = context.new_page()
                    second_tab.route('**/*', local_only)
                    private_ok(second_tab.goto(base + '/order-rehearsal'))
                    check(second_tab, '가상 수량 확인')
                    assert second_tab.locator('input[name="order_id"][type="hidden"]').input_value() == fictional_id
                    assert '가상 청주 · 2개' in second_tab.locator('main').inner_text()
                    assert saved_rows(customer_database) == before_second_tab
                    second_tab.close()
                    before_missing = saved_rows(customer_database)
                    missing = page.goto(base + f'/order-rehearsal/{fictional_id}/receipt')
                    assert missing.status == 404
                    check(page, '가상 주문을 확인해 주세요')
                    assert '기록이 확인되지 않습니다' in page.locator('main').inner_text()
                    assert page.get_by_role('link', name='이 ID의 기록 다시 확인').count() == 1
                    retry = page.get_by_role('button', name='같은 가상 기록 요청 다시 시도')
                    assert retry.count() == 1
                    assert page.locator('form[action="/order-rehearsal/confirm"] input[name="order_id"]').input_value() == fictional_id
                    assert saved_rows(customer_database) == before_missing
                    retry.focus()
                    with page.expect_navigation() as navigation:
                        page.keyboard.press('Enter')
                    private_ok(navigation.value)
                    check(page, '가상 주문 기록')
                    receipt_url = page.url
                    assert fictional_id in page.locator('main').inner_text()
                    assert 'Slack' not in page.locator('main').inner_text()
                    customer_created = saved_rows(customer_database)
                    assert page.locator('main strong').last.inner_text() == 'TEST_CREATED'
                    assert '가상 주문이 기록되었습니다.' in page.locator('main').inner_text()
                    assert '이 화면은 자동으로 갱신되지 않습니다.' in page.locator('main').inner_text()
                    receipt_time = page.locator('main p').filter(has_text='상태 조회 시각:').locator('time[datetime]')
                    assert receipt_time.count() == 1
                    assert 'KST (한국 표준시)' in receipt_time.inner_text()
                    initial_read_at = datetime.fromisoformat(receipt_time.get_attribute('datetime'))
                    assert initial_read_at.utcoffset() == timedelta(hours=9)
                    assert page.locator('ol li').count() == 1

                    # Drive this same customer-owned ID through the exact-ID sender.
                    # Its transport is injected, while the customer UI remains read-only.
                    customer_posts = []

                    def customer_post(url, **kwargs):
                        customer_posts.append((url, kwargs))
                        if len(customer_posts) == 1:
                            raise requests.Timeout('customer rehearsal timeout')
                        return SimpleNamespace(status_code=200, text='ok')

                    with patch.dict(os.environ, {
                            'DATABASE_URL': isolated_dsn,
                            'SYNTHETIC_ORDER_NOTIFICATIONS_ENABLED': 'true',
                            'SLACK_TEST_ORDER_WEBHOOK_URL': webhook,
                            'SLACK_ORDER_WEBHOOK_URL':
                                'https://hooks.slack.com/services/VERIFY/VERIFY/REAL'}):
                        assert notices.deliver_synthetic_pending(cafe24.database, fictional_id,
                                                                 post=customer_post) == {
                                                                     'delivered': 0, 'failed': 1}
                        deferred_customer = saved_rows(customer_database)
                        assert notices.deliver_synthetic_pending(cafe24.database, fictional_id,
                                                                 post=customer_post) == {
                                                                     'delivered': 0, 'failed': 0}
                        assert len(customer_posts) == 1
                        assert saved_rows(customer_database) == deferred_customer
                        with cafe24.database() as conn:
                            conn.execute('''UPDATE ourisul_order_notice
                                SET next_attempt_at = now() - interval '1 second'
                                WHERE source = 'synthetic' AND order_id = %s''', (fictional_id,))
                        assert notices.deliver_synthetic_pending(cafe24.database, fictional_id,
                                                                 post=customer_post) == {
                                                                     'delivered': 1, 'failed': 0}
                        delivered_customer = saved_rows(customer_database)
                        assert notices.deliver_synthetic_pending(cafe24.database, fictional_id,
                                                                 post=customer_post) == {
                                                                     'delivered': 0, 'failed': 0}
                        assert len(customer_posts) == 2
                        assert saved_rows(customer_database) == delivered_customer
                        for table in customer_created:
                            if table != 'ourisul_order_notice':
                                assert delivered_customer[table] == customer_created[table], table
                        for version, button in enumerate(('합성 준비 완료', '합성 발송 처리',
                                                          '합성 배송 완료')):
                            private_ok(page.goto(base + f'/admin/orders/test/{fictional_id}/history?view=html'))
                            check(page, '합성 주문 배송 상태')
                            page.get_by_role('button', name=button).focus()
                            with page.expect_navigation() as transition:
                                page.keyboard.press('Enter')
                            private_ok(transition.value)
                            with cafe24.database() as conn:
                                assert conn.execute('SELECT version FROM ourisul_test_order_state '
                                                    'WHERE order_id = %s', (fictional_id,)).fetchone() == (
                                                        version + 1,)
                    assert customer_posts == [(webhook, {'json': {'text':
                        f'[테스트·미운영] {fictional_id}'}, 'timeout': (5, 15),
                        'allow_redirects': False})] * 2
                    customer_final = saved_rows(customer_database)
                    with customer_database() as conn:
                        assert conn.execute('SELECT count(*) FROM ourisul_test_orders '
                                            'WHERE order_id = %s', (fictional_id,)).fetchone() == (1,)
                        assert conn.execute('SELECT item_id, quantity FROM ourisul_test_order_item '
                                            'WHERE order_id = %s ORDER BY item_id',
                                            (fictional_id,)).fetchall() == [
                                                ('SYNTHETIC-CHEONGJU', 2), ('SYNTHETIC-TAKJU', 1)]
                        assert conn.execute('SELECT status, version FROM ourisul_test_order_state '
                                            'WHERE order_id = %s', (fictional_id,)).fetchone() == (
                                                'TEST_DELIVERED', 3)
                        assert conn.execute('SELECT version, to_status FROM ourisul_test_order_event '
                                            'WHERE order_id = %s ORDER BY version',
                                            (fictional_id,)).fetchall() == [
                                                (0, 'TEST_CREATED'), (1, 'TEST_PREPARED'),
                                                (2, 'TEST_SHIPPED'), (3, 'TEST_DELIVERED')]
                        assert conn.execute('SELECT status, attempts, delivered_at IS NOT NULL '
                                            'FROM ourisul_order_notice WHERE source = %s AND order_id = %s',
                                            ('synthetic', fictional_id)).fetchone() == (
                                                'TEST_CREATED', 2, True)
                    private_ok(page.goto(receipt_url))
                    check(page, '가상 주문 기록')
                    assert page.locator('main strong').last.inner_text() == 'TEST_DELIVERED'
                    assert '실제 수령 확인은 아닙니다.' in page.locator('main').inner_text()
                    assert '이 화면은 자동으로 갱신되지 않습니다.' in page.locator('main').inner_text()
                    receipt_time = page.locator('main p').filter(has_text='상태 조회 시각:').locator('time[datetime]')
                    assert receipt_time.count() == 1
                    assert 'KST (한국 표준시)' in receipt_time.inner_text()
                    final_read_at = datetime.fromisoformat(receipt_time.get_attribute('datetime'))
                    assert final_read_at.utcoffset() == timedelta(hours=9)
                    assert final_read_at >= initial_read_at
                    assert [entry.inner_text().split('버전')[0].strip()
                            for entry in page.locator('ol li').all()] == [
                                'TEST_CREATED', 'TEST_PREPARED', 'TEST_SHIPPED', 'TEST_DELIVERED']
                    history = page.locator('main ol li')
                    assert history.count() == 4
                    assert history.filter(has_text='가상 주문을 기록했습니다.').count() == 1
                    assert history.filter(has_text='가상 준비 완료를 기록했습니다.').count() == 1
                    assert history.filter(has_text='가상 발송 처리를 기록했습니다.').count() == 1
                    assert history.filter(has_text='가상 배송 완료를 기록했습니다.').count() == 1
                    event_times = history.locator('time[datetime]')
                    assert event_times.count() == 4
                    assert all(datetime.fromisoformat(entry.get_attribute('datetime')).utcoffset()
                               == timedelta(hours=9) for entry in event_times.all())
                    assert all('기록 시각:' in entry.inner_text() and 'KST (한국 표준시)' in entry.inner_text()
                               for entry in history.all())
                    assert 'Slack' not in page.locator('main').inner_text()
                    assert saved_rows(customer_database) == customer_final
                    refresh = page.get_by_role('link', name='이 ID의 최신 가상 상태 다시 확인')
                    assert refresh.get_attribute('href') == f'/order-rehearsal/{fictional_id}/receipt'
                    refresh.focus()
                    assert refresh.evaluate('(el) => document.activeElement === el')
                    with page.expect_navigation() as navigation:
                        page.keyboard.press('Enter')
                    private_ok(navigation.value)
                    check(page, '가상 주문 기록')
                    assert page.url == receipt_url
                    assert page.locator('main strong').last.inner_text() == 'TEST_DELIVERED'
                    assert saved_rows(customer_database) == customer_final
                    outsider = browser.new_context(viewport={'width': 320, 'height': 640},
                                                  is_mobile=True, has_touch=True)
                    outsider_page = outsider.new_page()
                    outsider_page.route('**/*', local_only)
                    denied = outsider_page.goto(receipt_url)
                    assert denied.status == 404
                    assert '가상 청주 · 2개' not in outsider_page.locator('main').inner_text()
                    private_ok(outsider_page.goto(base + '/order-rehearsal'))
                    assert outsider_page.get_by_role('heading', name='이 브라우저의 최근 가상 주문').count() == 0
                    private_ok(outsider_page.goto(base + '/order-rehearsal/recent'))
                    assert '조회할 최근 가상 주문이 없습니다' in outsider_page.locator('main').inner_text()
                    assert fictional_id not in outsider_page.locator('main').inner_text()
                    outsider.close()
                    private_ok(page.goto(base + '/order-rehearsal'))
                    check(page, '가상 수량 확인')
                    assert '이 ID의 가상 주문이 기록되었습니다.' in page.locator('main').inner_text()
                    assert '최근 기록한 가상 주문 ID 8개만 이 브라우저에서 계속 조회할 수 있습니다' in page.locator('main').inner_text()
                    overview = page.get_by_role('link', name='최근 가상 주문 상태 한눈에 보기')
                    overview.focus()
                    assert overview.evaluate('(el) => document.activeElement === el')
                    with page.expect_navigation() as navigation:
                        page.keyboard.press('Enter')
                    private_ok(navigation.value)
                    check(page, '최근 가상 주문 상태')
                    assert fictional_id in page.locator('main').inner_text()
                    assert 'TEST_DELIVERED' in page.locator('main').inner_text()
                    assert page.get_by_role('link', name=f'{fictional_id} 기록 보기').count() == 1
                    assert saved_rows(customer_database) == customer_final
                    with patch.object(customer_order, 'recent_order_statuses',
                                      side_effect=OperationalError('private')):
                        unavailable = page.goto(base + '/order-rehearsal/recent')
                    assert unavailable.status == 503
                    check(page, '최근 가상 주문 상태 조회 오류')
                    assert 'private' not in page.locator('main').inner_text()
                    retry = page.get_by_role('link', name='최근 가상 상태 다시 확인')
                    retry.focus()
                    assert retry.evaluate('(el) => document.activeElement === el')
                    with page.expect_navigation() as navigation:
                        page.keyboard.press('Enter')
                    private_ok(navigation.value)
                    check(page, '최근 가상 주문 상태')
                    assert 'TEST_DELIVERED' in page.locator('main').inner_text()
                    assert saved_rows(customer_database) == customer_final
                    private_ok(page.goto(base + '/order-rehearsal'))
                    recent = page.get_by_role('link', name=fictional_id)
                    assert recent.count() == 1
                    assert recent.get_attribute('href') == f'/order-rehearsal/{fictional_id}/receipt'
                    recent.focus()
                    assert recent.evaluate('(el) => document.activeElement === el')
                    with page.expect_navigation() as navigation:
                        page.keyboard.press('Enter')
                    private_ok(navigation.value)
                    check(page, '가상 주문 기록')
                    assert page.url == receipt_url
                    assert page.locator('main strong').last.inner_text() == 'TEST_DELIVERED'
                    assert saved_rows(customer_database) == customer_final
                    private_ok(page.goto(base + '/order-rehearsal'))
                    lookup = page.locator('input[name="order_id"][type="text"]')
                    # Browser chooses the first text-compatible ID input.
                    if lookup.count() == 0:
                        lookup = page.locator('input#order_id')
                    lookup.fill(fictional_id)
                    page.get_by_role('button', name='기록 조회').focus()
                    with page.expect_navigation() as navigation:
                        page.keyboard.press('Enter')
                    private_ok(navigation.value)
                    check(page, '가상 주문 기록')
                    assert page.url == receipt_url
                    assert page.locator('main strong').last.inner_text() == 'TEST_DELIVERED'
                    assert page.locator('ol li').count() == 4
                    assert saved_rows(customer_database) == customer_final
                    new_order = page.get_by_role('button', name='새 가상 주문 연습 시작')
                    new_order.focus()
                    with page.expect_navigation() as navigation:
                        page.keyboard.press('Enter')
                    private_ok(navigation.value)
                    check(page, '가상 주문 연습')
                    assert page.locator('input[name="order_id"][type="hidden"]').input_value() != fictional_id
                    assert saved_rows(customer_database) == customer_final
                    with patch.object(customer_order, 'order_snapshot', return_value=None):
                        old_missing = page.goto(receipt_url)
                    assert old_missing.status == 404
                    assert page.get_by_role('button', name='같은 가상 기록 요청 다시 시도').count() == 0
                    assert saved_rows(customer_database) == customer_final
                    private_ok(page.goto(receipt_url))
                    check(page, '가상 주문 기록')
                    assert saved_rows(customer_database) == customer_final

                assert not blocked_urls, 'Browser requested an external URL: ' + repr(blocked_urls)
                assert outbound_request.call_count == 0, 'Application attempted external HTTP'
                context.close()
                browser.close()
            report['passed'] = True
            report['customer_synthetic_order_id'] = fictional_id
            report['checks'] = ['320px detail comparison keyboard flow, seven rows and page width',
                                'keyboard rehearsal and three transitions',
                                'customer 320px inline quantity recovery with retained valid choice and no ledger writes',
                                'customer same-ID mock timeout, defer, retry, delivered and admin transitions',
                                'customer final receipt, keyboard recent-stage overview and recent-ID link, read-only lookup and cross-session denial',
                                '320px document width on each page', 'lookup and receipt recovery',
                                'receipt-to-mock-sender failure, defer, retry and recorded delivery',
                                'pre-write and post-commit failure retry with five-ledger idempotency',
                                'channel inbox keyboard pagination and database recovery',
                                '320px ready-notice keyboard filter, empty state and recovery',
                                '320px exact saved channel lookup, missing result and recovery']
    except Exception as exc:
        report['error'] = type(exc).__name__ + ': ' + str(exc)
        traceback.print_exc()
    finally:
        if server is not None:
            server.shutdown()
        if thread is not None:
            thread.join(timeout=5)
        if created:
            try:
                import psycopg
                from psycopg import sql
                with psycopg.connect(dsn, connect_timeout=10) as conn:
                    conn.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(schema_name)))
                report['isolated_schema_cleaned'] = True
            except Exception as exc:
                report['passed'] = False
                report['cleanup_error'] = type(exc).__name__
        Path('browser-verification-result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
        print(json.dumps(report, ensure_ascii=False))
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    sys.exit(main())
