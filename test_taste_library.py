"""Focused, provider-free checks for the editorial sense browser."""

import unittest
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
            self.assertIn('href="/taste-styles/whisky-bourbon"', html)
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
                        self.assertIn(f'href="/taste-styles/{style["key"]}"', rendered, token)

    def test_invalid_or_duplicate_filters_rejected(self):
        for query in ({'sense': 'unknown:fruit'}, {'category': 'wine'},
                      [('sense', 'aroma:fruit'), ('sense', 'aroma:fruit')]):
            self.assertEqual(self.client.get('/taste-styles', query_string=query).status_code, 400)


if __name__ == '__main__':
    unittest.main()
