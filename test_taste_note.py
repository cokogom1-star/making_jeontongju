"""Customer taste-note download from validated editorial answers."""
import re
import unittest
from html import unescape
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from app import TASTE_QUESTIONS, app


class TasteNoteTests(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()
        self.answers = dict(zip((question[0] for question in TASTE_QUESTIONS),
                                ('fruit', 'round', 'full', 'soft', 'low', 'clear', 'long')))

    def test_result_download_is_canonical_and_matches_visible_choices(self):
        with patch('app.products_for_page', side_effect=AssertionError('catalog called')):
            self.assertNotIn('내 취향 기록 텍스트로 저장하기',
                             self.client.get('/taste-explorer').get_data(as_text=True))
            result = self.client.get('/taste-explorer', query_string=self.answers)
            html = result.get_data(as_text=True)
            link = re.search(r'href="([^"]+)"[^>]*>내 취향 기록 텍스트로 저장하기', html)
            self.assertIsNotNone(link)
            url = unescape(link.group(1))
            self.assertEqual(urlsplit(url).path, '/taste-explorer/note.txt')
            self.assertEqual(parse_qs(urlsplit(url).query),
                             {key: [value] for key, value in self.answers.items()})
            note = self.client.get(url)
            self.assertEqual(note.status_code, 200)
            self.assertEqual(note.mimetype, 'text/plain')
            self.assertEqual(note.headers['Content-Disposition'],
                             'attachment; filename="ourisul-taste-note.txt"')
            self.assertEqual(note.headers['Cache-Control'], 'no-store')
            body = note.get_data(as_text=True)
            code = re.search(r'나의 취향 코드: <span class="taste-code">([^<]+)', html).group(1)
            self.assertIn(f'나의 취향 코드: {code}', body)
            for axis, (_, _, options), answer in zip(
                    ('향', '단맛', '무게감', '산미', '쌉쌀함', '질감', '마무리'),
                    TASTE_QUESTIONS, self.answers.values()):
                label = next(label for value, label, _ in options if value == answer)
                self.assertIn(f'- {axis}: {label}', body)
            self.assertIn('특정 상품, 구매 가능 여부나 측정된 적합도를 뜻하지 않습니다.', body)
            self.assertNotIn('상품 소개:', body)

            compared = self.client.get('/taste-explorer', query_string={
                **self.answers, 'style_a': 'whisky-sherry', 'style_b': 'beer-ipa'})
            compared_link = re.search(r'href="([^"]+)"[^>]*>내 취향 기록 텍스트로 저장하기',
                                      compared.get_data(as_text=True))
            self.assertEqual(unescape(compared_link.group(1)), url)

    def test_all_leading_ties_are_included_without_claiming_order(self):
        answers = dict(zip(self.answers, ('fruit', 'dry', 'medium', 'soft',
                                          'low', 'clear', 'long')))
        note = self.client.get('/taste-explorer/note.txt', query_string=answers)
        self.assertEqual(note.status_code, 200)
        text = note.get_data(as_text=True)
        self.assertIn('함께 살펴볼 스타일', text)
        self.assertEqual(text.count('(공동 선두)'), 4)
        for name in ('복분자주', '셰리 캐스크 위스키', '카베르네 소비뇽', '피노 누아'):
            self.assertIn(name, text)
        self.assertIn('동점 후보의 표시 순서는 우열을 뜻하지 않습니다.', text)

    def test_bad_or_incomplete_answers_show_recovery_without_download(self):
        valid = list(self.answers.items())
        for query in ([], valid[:-1], valid + [('aroma', 'fruit')],
                      valid + [('style_a', 'beer-ipa')],
                      [('aroma', 'unknown') if key == 'aroma' else (key, value)
                       for key, value in valid]):
            with self.subTest(query=query):
                response = self.client.get('/taste-explorer/note.txt', query_string=query)
                self.assertEqual(response.status_code, 400)
                self.assertIn('href="/taste-explorer"', response.get_data(as_text=True))
                self.assertNotIn('attachment', response.headers.get('Content-Disposition', ''))
                self.assertEqual(response.headers['Cache-Control'], 'no-store')


if __name__ == '__main__':
    unittest.main()
