"""Download the exact selected editorial style pair, without provider access."""
import re
import unittest
from html import unescape
from unittest.mock import patch

from app import TASTE_STYLES, app, taste_style_labels


class TasteStyleDownloadTests(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()
        self.query = {'style_a': 'whisky-bourbon', 'style_b': 'beer-helles'}

    def test_selected_pair_download_matches_visible_comparison(self):
        with patch('app.products_for_page', side_effect=AssertionError('provider called')):
            library = self.client.get('/taste-styles').get_data(as_text=True)
            self.assertIn('formaction="/taste-styles/compare.txt"', library)
            compared = self.client.get('/taste-styles/compare', query_string=self.query)
            self.assertEqual(compared.status_code, 200)
            link = re.search(r'href="([^"]+)"[^>]*>이 두 스타일 비교 텍스트 저장하기',
                             compared.get_data(as_text=True))
            self.assertIsNotNone(link)
            saved = self.client.get(unescape(link.group(1)))
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(saved.mimetype, 'text/plain')
        self.assertEqual(saved.headers['Content-Type'], 'text/plain; charset=utf-8')
        self.assertEqual(saved.headers['Content-Disposition'],
                         'attachment; filename="ourisul-style-comparison.txt"')
        self.assertEqual(saved.headers['Cache-Control'], 'no-store')
        body = saved.get_data(as_text=True)
        first, second = (next(s for s in TASTE_STYLES if s['key'] == key)
                         for key in self.query.values())
        for style in (first, second):
            for detail in (style['name'], style['character'], style['explore'], style['compare']):
                self.assertIn(detail, body)
        for (axis, left), (_, right) in zip(taste_style_labels(first), taste_style_labels(second)):
            self.assertIn(f'- {axis}: {first["name"]} {left} / {second["name"]} {right}', body)
        self.assertIn('측정된 적합도를 뜻하지 않습니다.', body)
        self.assertNotIn('상품 소개:', body)

    def test_invalid_pairs_offer_recovery_without_attachment(self):
        for query in ({}, {'style_a': 'whisky-bourbon'},
                      {'style_a': 'whisky-bourbon', 'style_b': 'whisky-bourbon'},
                      {'style_a': 'missing', 'style_b': 'beer-helles'},
                      {**self.query, 'next': 'https://example.com'},
                      [('style_a', 'whisky-bourbon'), ('style_a', 'beer-ipa'),
                       ('style_b', 'beer-helles')]):
            with self.subTest(query=query):
                response = self.client.get('/taste-styles/compare.txt', query_string=query)
                self.assertEqual(response.status_code, 400)
                self.assertIn('href="/taste-styles"', response.get_data(as_text=True))
                self.assertNotIn('attachment', response.headers.get('Content-Disposition', ''))
                self.assertEqual(response.headers['Cache-Control'], 'no-store')


if __name__ == '__main__':
    unittest.main()
