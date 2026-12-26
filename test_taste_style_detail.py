import unittest
from unittest.mock import patch

from app import TASTE_QUESTIONS, TASTE_STYLES, app, taste_style_labels


class TasteStyleDetailTests(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()
        self.answers = {key: options[0][0] for key, _, options in TASTE_QUESTIONS}

    def test_each_existing_style_has_all_seven_editorial_labels(self):
        self.assertEqual(len(TASTE_STYLES), 28)
        for style in TASTE_STYLES:
            with self.subTest(style=style['key']):
                response = self.client.get('/taste-styles/' + style['key'])
                text = response.get_data(as_text=True)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers['Cache-Control'], 'no-store')
                self.assertIn('<h1>' + style['name'] + '</h1>', text)
                self.assertEqual(text.count('<dt>'), 7)
                for axis, label in taste_style_labels(style):
                    self.assertIn(f'<dt>{axis}</dt><dd>{label}</dd>', text)
                self.assertIn(style['explore'], text)
                self.assertIn(style['compare'], text)
                self.assertIn('실제 상품의 맛이나 내 취향과의 적합도를', text)
                self.assertIn('href="/taste-explorer"', text)
        self.assertEqual(self.client.get('/taste-styles/not-a-style').status_code, 404)

    @patch('app.taste_product_matches', return_value=([], 'ready'))
    def test_result_links_preserve_all_answers_without_provider_access(self, mock_products):
        result = self.client.get('/taste-explorer', query_string=self.answers)
        self.assertEqual(result.status_code, 200)
        text = result.get_data(as_text=True)
        self.assertIn('대표 감각 자세히 보기', text)
        self.assertIn('/taste-styles/', text)
        style = TASTE_STYLES[0]
        detail = self.client.get('/taste-styles/' + style['key'], query_string=self.answers)
        self.assertEqual(detail.status_code, 200)
        detail_text = detail.get_data(as_text=True)
        self.assertIn('내 답과 결과로 돌아가기', detail_text)
        for key, value in self.answers.items():
            self.assertIn(f'{key}={value}', detail_text)
        self.assertIn('#taste-result', detail_text)
        mock_products.assert_called_once()

    @patch('app.taste_product_matches', return_value=([], 'ready'))
    def test_comparison_choice_is_kept_when_visiting_a_detail(self, mock_products):
        args = {**self.answers, 'style_a': 'beer-ipa', 'style_b': 'traditional-takju'}
        result = self.client.get('/taste-explorer', query_string=args)
        self.assertEqual(result.status_code, 200)
        self.assertIn('style_a=beer-ipa&amp;style_b=traditional-takju',
                      result.get_data(as_text=True))
        detail = self.client.get('/taste-styles/beer-ipa', query_string=args)
        self.assertEqual(detail.status_code, 200)
        text = detail.get_data(as_text=True)
        self.assertIn('style_a=beer-ipa', text)
        self.assertIn('style_b=traditional-takju', text)
        mock_products.assert_called_once()

    def test_bad_return_context_is_rejected(self):
        path = '/taste-styles/beer-ipa'
        for args in ({'aroma': 'fruit'}, {**self.answers, 'aroma': 'bogus'},
                     {**self.answers, 'extra': 'x'},
                     {**self.answers, 'style_a': 'beer-ipa'},
                     {**self.answers, 'style_a': 'beer-ipa', 'style_b': 'beer-ipa'},
                     list(self.answers.items()) + [('aroma', self.answers['aroma'])]):
            with self.subTest(args=args):
                self.assertEqual(self.client.get(path, query_string=args).status_code, 400)

    @patch('app.products_for_page', side_effect=AssertionError('provider access'))
    def test_detail_can_compare_with_another_existing_style(self, _provider):
        first, second = TASTE_STYLES[:2]
        detail = self.client.get('/taste-styles/' + first['key'])
        text = detail.get_data(as_text=True)
        self.assertEqual(detail.status_code, 200)
        self.assertIn('action="/taste-styles/compare"', text)
        self.assertIn(f'name="style_a" value="{first["key"]}"', text)
        self.assertIn('<label for="detail-style-b">비교할 스타일</label>', text)
        self.assertIn('<select id="detail-style-b" name="style_b" required>', text)
        self.assertEqual(text.count('<option value='), len(TASTE_STYLES) - 1)
        self.assertNotIn(f'<option value="{first["key"]}"', text)
        self.assertIn(f'<option value="{second["key"]}">', text)
        comparison = self.client.get('/taste-styles/compare', query_string={
            'style_a': first['key'], 'style_b': second['key']})
        self.assertEqual(comparison.status_code, 200)
        self.assertIn('<caption>두 편집형 스타일의 대표 감각</caption>',
                      comparison.get_data(as_text=True))
        same = self.client.get('/taste-styles/compare', query_string={
            'style_a': first['key'], 'style_b': first['key']})
        self.assertEqual(same.status_code, 400)
        self.assertIn('스타일 목록으로 돌아가기', same.get_data(as_text=True))


if __name__ == '__main__':
    unittest.main()
