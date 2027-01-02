"""Focused, provider-free checks for the editorial sense browser."""

import unittest
from html import unescape
import re
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from app import TASTE_QUESTIONS, TASTE_STYLES, app


class TasteLibraryTest(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()

    def test_all_styles_and_every_sense_use_existing_profiles_without_providers(self):
        with patch('app.products_for_page', side_effect=AssertionError('provider access')):
            page = self.client.get('/taste-styles')
            html = page.get_data(as_text=True)
            self.assertEqual(page.status_code, 200)
            self.assertEqual(html.count('class="taste-style"'), len(TASTE_STYLES))
            self.assertIn('href="/taste-styles/whisky-bourbon?sense=&amp;sense2=&amp;category=&amp;q="', html)
            self.assertIn('value="" selected', html)
            self.assertNotIn('상품 상세', html)
            self.assertIn('href="/taste-styles"', self.client.get('/taste-explorer').get_data(as_text=True))
            for index, (axis, _, options) in enumerate(TASTE_QUESTIONS):
                for value, _, _ in options:
                    token = f'{axis}:{value}'
                    filtered = self.client.get('/taste-styles', query_string={'sense': token})
                    rendered = filtered.get_data(as_text=True)
                    expected = [style for style in TASTE_STYLES if style['profile'][index] == value]
                    self.assertEqual(filtered.status_code, 200, token)
                    self.assertEqual(rendered.count('class="taste-style"'), len(expected), token)
                    for style in expected:
                        self.assertIn(f'href="/taste-styles/{style["key"]}?sense=', rendered, token)

    def test_invalid_or_duplicate_filters_rejected(self):
        for query in ({'sense': 'unknown:fruit'}, {'category': 'wine'},
                      {'sense2': 'unknown:fruit'},
                      {'sense': 'aroma:fruit', 'sense2': 'aroma:floral'},
                      {'sense': 'aroma:fruit', 'sense2': 'aroma:fruit'},
                      {'category': '전통주', 'extra': 'x'},
                      [('sense', 'aroma:fruit'), ('sense', 'aroma:fruit')],
                      [('sense2', 'body:full'), ('sense2', 'body:full')],
                      [('category', '맥주'), ('category', '와인')],
                      [('q', '탁주'), ('q', '버번')], {'q': '가' * 81}):
            page = self.client.get('/taste-styles', query_string=query)
            self.assertEqual(page.status_code, 400)
            self.assertIn('href="/taste-styles#style-list"', page.get_data(as_text=True))

    def test_filtered_style_detail_returns_to_same_validated_list(self):
        queries = (
            {'sense': 'aroma:fruit', 'sense2': 'body:full', 'category': '위스키'},
            {'sense': '', 'sense2': 'finish:clean', 'category': '맥주'},
            {'sense': '', 'sense2': '', 'category': ''},
        )
        with patch('app.products_for_page', side_effect=AssertionError('provider access')):
            for query in queries:
                listing = self.client.get('/taste-styles', query_string=query)
                self.assertEqual(listing.status_code, 200)
                link = re.search(r'href="([^"]*?/taste-styles/[a-z-]+\?[^"]+)"',
                                 listing.get_data(as_text=True))
                self.assertIsNotNone(link)
                detail_url = unescape(link.group(1))
                self.assertEqual(parse_qs(urlsplit(detail_url).query, keep_blank_values=True),
                                 {**{key: [value] for key, value in query.items()}, 'q': ['']})
                detail = self.client.get(detail_url)
                self.assertEqual(detail.status_code, 200)
                return_link = re.search(r'href="([^"]+)"[^>]*>스타일 목록으로 돌아가기',
                                        detail.get_data(as_text=True))
                self.assertIsNotNone(return_link)
                return_url = unescape(return_link.group(1))
                self.assertEqual(urlsplit(return_url).path, '/taste-styles')
                self.assertEqual(urlsplit(return_url).fragment, 'style-list')
                self.assertEqual(parse_qs(urlsplit(return_url).query, keep_blank_values=True),
                                 {**{key: [value] for key, value in query.items()}, 'q': ['']})
                self.assertEqual(self.client.get(return_url).status_code, 200)

    def test_detail_rejects_tampered_filter_context_with_recovery(self):
        valid = [('sense', 'aroma:fruit'), ('sense2', 'body:full'), ('category', '위스키')]
        invalid = (
            valid + [('next', 'https://example.com/')],
            valid + [('sense', 'aroma:fruit')],
            [('sense', 'aroma:fruit'), ('sense2', 'aroma:floral'), ('category', '위스키')],
            [('sense', 'not-a-sense'), ('sense2', ''), ('category', '')],
            [('sense', 'aroma:fruit'), ('category', '위스키')],
            [('sense', 'aroma:fruit'), ('sense2', ''), ('category', 'unknown')],
            valid + [(TASTE_QUESTIONS[0][0], 'fruit')],
            valid + [('q', '막걸리'), ('q', '탁주')],
            valid + [('q', '가' * 81)],
            [('q', '탁주')],
        )
        for query in invalid:
            page = self.client.get('/taste-styles/whisky-bourbon', query_string=query)
            self.assertEqual(page.status_code, 400)
            self.assertEqual(page.headers['Cache-Control'], 'no-store')
            self.assertIn('href="/taste-styles#style-list"', page.get_data(as_text=True))
            self.assertNotIn('https://example.com/', page.get_data(as_text=True))

    def test_two_distinct_senses_intersect_with_category_and_recover_from_empty(self):
        with patch('app.products_for_page', side_effect=AssertionError('provider access')):
            for query in ({'sense': 'aroma:fruit', 'sense2': 'body:full'},
                          {'sense2': 'body:full'},
                          {'sense': 'aroma:fruit', 'sense2': 'body:full', 'category': '위스키'},
                          {'sense': 'aroma:fruit', 'sense2': 'bitterness:pronounced',
                           'category': '위스키'}):
                page = self.client.get('/taste-styles', query_string=query)
                html = page.get_data(as_text=True)
                expected = [style for style in TASTE_STYLES
                            if (not query.get('category') or style['category'] == query['category'])
                            and all(style['profile'][next(i for i, (key, _, _) in
                                                          enumerate(TASTE_QUESTIONS) if key == axis)] == value
                                    for token in (query.get('sense'), query.get('sense2')) if token
                                    for axis, value in [token.split(':')])]
                self.assertEqual(page.status_code, 200)
                self.assertEqual(html.count('class="taste-style"'), len(expected))
                for key in ('sense', 'sense2', 'category'):
                    if query.get(key):
                        self.assertIn(f'value="{query[key]}" selected', html)
                for style in expected:
                    self.assertIn(f'href="/taste-styles/{style["key"]}?sense=', html)
                if not expected:
                    self.assertIn('선택한 조건에 맞는 스타일이 없습니다', html)
                    self.assertIn('href="/taste-styles#style-list">전체 보기</a>', html)

    def test_name_search_combines_with_filters_and_preserves_detail_return(self):
        with patch('app.products_for_page', side_effect=AssertionError('provider access')):
            for query, expected in (({'q': '막걸리'}, ('traditional-makgeolli',)),
                                    ({'q': 'ipa'}, ('beer-ipa',)),
                                    ({'q': '  IPA  ', 'category': '맥주'}, ('beer-ipa',)),
                                    ({'q': '위스키', 'sense': 'aroma:fruit',
                                      'category': '위스키'}, ('whisky-sherry', 'whisky-fruity-malt')),
                                    ({'q': '  '}, tuple(style['key'] for style in TASTE_STYLES))):
                page = self.client.get('/taste-styles', query_string=query)
                html = page.get_data(as_text=True)
                self.assertEqual(page.status_code, 200)
                self.assertEqual(html.count('class="taste-style"'), len(expected))
                self.assertIn(f'value="{query["q"].strip()}"', html)
                for key in expected:
                    self.assertIn(f'href="/taste-styles/{key}?sense=', html)
                if len(expected) == 1:
                    link = re.search(r'href="([^" ]*?/taste-styles/[a-z-]+\?[^" ]+)"', html)
                    detail_url = unescape(link.group(1))
                    detail = self.client.get(detail_url)
                    self.assertEqual(detail.status_code, 200)
                    return_url = unescape(re.search(
                        r'href="([^"]+)"[^>]*>스타일 목록으로 돌아가기',
                        detail.get_data(as_text=True)).group(1))
                    self.assertEqual(parse_qs(urlsplit(return_url).query, keep_blank_values=True),
                                     parse_qs(urlsplit(detail_url).query, keep_blank_values=True))
                    self.assertEqual(self.client.get(return_url).status_code, 200)
            empty = self.client.get('/taste-styles', query_string={'q': '없는 스타일',
                                                                  'category': '전통주'})
            rendered = empty.get_data(as_text=True)
            self.assertEqual(empty.status_code, 200)
            self.assertIn('검색어나 선택한 조건에 맞는 스타일이 없습니다', rendered)
            self.assertIn('href="/taste-styles#style-list">전체 보기</a>', rendered)
            self.assertEqual(rendered.count('class="taste-style"'), 0)
            escaped = self.client.get('/taste-styles', query_string={'q': '<script>'})
            self.assertNotIn('<script>', escaped.get_data(as_text=True))
            longest = self.client.get('/taste-styles', query_string={'q': 'x' * 80})
            self.assertEqual(longest.status_code, 200)
            self.assertIn('x' * 80, longest.get_data(as_text=True))

    def test_category_and_sense_filters_compose_without_changing_diagnosis(self):
        with patch('app.products_for_page', side_effect=AssertionError('provider access')):
            default = self.client.get('/taste-styles').get_data(as_text=True)
            self.assertIn('value="" selected>모든 술 종류', default)
            self.assertEqual(default.count('class="taste-style"'), len(TASTE_STYLES))
            for category in dict.fromkeys(style['category'] for style in TASTE_STYLES):
                for sense in ('', 'aroma:fruit', 'body:full'):
                    page = self.client.get('/taste-styles', query_string={
                        'category': category, 'sense': sense})
                    html = page.get_data(as_text=True)
                    axis, value = sense.split(':') if sense else (None, None)
                    index = next((i for i, (key, _, _) in enumerate(TASTE_QUESTIONS)
                                  if key == axis), None)
                    expected = [style for style in TASTE_STYLES
                                if style['category'] == category and
                                (not sense or style['profile'][index] == value)]
                    self.assertEqual(page.status_code, 200)
                    self.assertEqual(html.count('class="taste-style"'), len(expected))
                    self.assertIn(f'value="{category}" selected', html)
                    for style in expected:
                        self.assertIn(f'href="/taste-styles/{style["key"]}?sense=', html)
                    if not expected:
                        self.assertIn('선택한 조건에 맞는 스타일이 없습니다', html)
            explorer = self.client.get('/taste-explorer').get_data(as_text=True)
            self.assertIn('끌리는 맛과 향을 골라 주세요', explorer)
            self.assertNotIn('category-filter', explorer)

    def test_answerless_comparison_uses_only_editorial_profiles(self):
        first, second = TASTE_STYLES[0], TASTE_STYLES[8]
        with patch('app.products_for_page', side_effect=AssertionError('provider access')):
            library = self.client.get('/taste-styles').get_data(as_text=True)
            self.assertIn('action="/taste-styles/compare"', library)
            page = self.client.get('/taste-styles/compare', query_string={
                'style_a': first['key'], 'style_b': second['key']})
        html = page.get_data(as_text=True)
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.headers['Cache-Control'], 'no-store')
        self.assertIn(f'{first["name"]} · {second["name"]}', html)
        self.assertEqual(html.count('<th scope="row">'), len(TASTE_QUESTIONS))
        self.assertIn('가로로 스크롤 가능', html)
        self.assertNotIn('내 답과 같음', html)
        self.assertNotIn('적합도 판정', html)
        for index, (_, _, options) in enumerate(TASTE_QUESTIONS):
            labels = {value: label for value, label, _ in options}
            self.assertIn(f'<td>{labels[first["profile"][index]]}</td>', html)
            self.assertIn(f'<td>{labels[second["profile"][index]]}</td>', html)

    def test_comparison_rejects_missing_unknown_duplicate_and_same_styles(self):
        first, second = TASTE_STYLES[0]['key'], TASTE_STYLES[1]['key']
        for query in ({}, {'style_a': first},
                      {'style_a': first, 'style_b': first},
                      {'style_a': first, 'style_b': 'unknown'},
                      {'style_a': first, 'style_b': second, 'sense': 'aroma:fruit'},
                      [('style_a', first), ('style_a', second), ('style_b', second)]):
            page = self.client.get('/taste-styles/compare', query_string=query)
            self.assertEqual(page.status_code, 400)
            self.assertIn('서로 다른 두 스타일을 골라 주세요', page.get_data(as_text=True))
            self.assertIn('href="/taste-styles"', page.get_data(as_text=True))


if __name__ == '__main__':
    unittest.main()
