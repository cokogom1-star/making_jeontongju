"""Public editorial comparison; no catalog or database access."""
import unittest
from unittest.mock import patch

from app import TASTE_QUESTIONS, TASTE_STYLES, app, compare_taste_styles


class TasteComparisonTests(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()
        self.answers = dict(zip((q[0] for q in TASTE_QUESTIONS),
                                ('fruit', 'round', 'full', 'soft', 'low', 'clear', 'long')))

    def get(self, extra=None):
        return self.client.get('/taste-explorer', query_string={**self.answers, **(extra or {})})

    def test_question_first_then_explicit_comparison(self):
        with patch('app.products_for_page', side_effect=AssertionError('catalog called')):
            landing = self.client.get('/taste-explorer').get_data(as_text=True)
            self.assertNotIn('id="taste-compare-title"', landing)
            answered = self.get().get_data(as_text=True)
            self.assertIn('id="taste-compare-title"', answered)
            self.assertNotIn('id="taste-compare-result-title"', answered)
            self.assertEqual(answered.count('<option value="'), 2 * len(TASTE_STYLES))
            compared = self.get({'style_a': 'whisky-sherry',
                                 'style_b': 'traditional-makgeolli'})
            self.assertEqual(compared.status_code, 200)
            text = compared.get_data(as_text=True)
            self.assertIn('셰리 캐스크 위스키와 달콤한 막걸리 비교', text)
            self.assertEqual(text.count('<tr>'), 8)
            self.assertIn('role="region" aria-label="두 스타일 감각 비교 표, 가로로 스크롤 가능" tabindex="0"', text)
            self.assertIn('name="aroma" value="fruit"', text)
            self.assertIn('name="style_a" required', text)
            self.assertIn('name="style_b" required', text)
            self.assertEqual(compared.headers['Cache-Control'], 'no-store')

    def test_all_axes_map_exact_editorial_labels_and_matches(self):
        first = next(s for s in TASTE_STYLES if s['key'] == 'whisky-sherry')
        second = next(s for s in TASTE_STYLES if s['key'] == 'traditional-makgeolli')
        rows = compare_taste_styles(tuple(self.answers.values()), first, second)
        self.assertEqual(len(rows), 7)
        self.assertEqual(rows[0], {'axis': '향', 'answer': '과일', 'first': '과일',
                                   'second': '곡물·빵', 'first_matches': True,
                                   'second_matches': False})
        self.assertEqual(rows[1]['first_matches'], True)
        self.assertEqual(rows[1]['second_matches'], False)
        self.assertEqual(rows[2]['first_matches'], True)
        self.assertEqual(rows[2]['second_matches'], False)
        self.assertEqual(rows[-1]['first_matches'], True)
        self.assertEqual(rows[-1]['second_matches'], True)

    def test_rejects_unanswered_duplicate_unknown_or_identical_styles(self):
        for extra in ({'style_a': 'whisky-sherry'},
                      {'style_a': 'whisky-sherry', 'style_b': 'whisky-sherry'},
                      {'style_a': 'missing', 'style_b': 'whisky-sherry'},
                      {'style_a': 'whisky-sherry', 'style_b': 'missing'},
                      {'style_a': 'whisky-sherry', 'style_b': 'beer-ipa', 'unexpected': 'x'}):
            with self.subTest(extra=extra):
                self.assertEqual(self.get(extra).status_code, 400)
        recovery = self.get({'style_a': 'whisky-sherry',
                             'style_b': 'whisky-sherry'}).get_data(as_text=True)
        self.assertIn('내 답으로 돌아가 비교 다시 하기', recovery)
        self.assertIn('aroma=fruit', recovery)
        self.assertIn('finish=long', recovery)
        self.assertIn('#taste-compare-title', recovery)
        self.assertEqual(self.client.get('/taste-explorer?style_a=beer-ipa&style_b=beer-porter').status_code, 400)
        duplicate = self.client.get('/taste-explorer', query_string=[*self.answers.items(),
            ('style_a', 'beer-ipa'), ('style_a', 'beer-ipa'), ('style_b', 'beer-porter')])
        self.assertEqual(duplicate.status_code, 400)
        self.assertIn('내 답으로 돌아가 비교 다시 하기', duplicate.get_data(as_text=True))


if __name__ == '__main__':
    unittest.main()
