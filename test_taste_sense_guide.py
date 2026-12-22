"""The vocabulary guide stays in sync with the question-first explorer."""

import unittest
from unittest.mock import patch

from app import TASTE_AXIS_LABELS, TASTE_QUESTIONS, app


class TasteSenseGuideTests(unittest.TestCase):
    def test_guide_uses_question_vocabulary_and_returns_to_each_question(self):
        with patch('app.products_for_page', side_effect=AssertionError('provider access')):
            guide = app.test_client().get('/taste-senses')
            explorer = app.test_client().get('/taste-explorer')
        html = guide.get_data(as_text=True)
        form = explorer.get_data(as_text=True)
        self.assertEqual(guide.status_code, 200)
        self.assertEqual(guide.headers['Cache-Control'], 'no-store')
        self.assertEqual(html.count('class="taste-style"'), len(TASTE_QUESTIONS))
        self.assertEqual(html.count('<dt>'), sum(len(options) for _, _, options in TASTE_QUESTIONS))
        self.assertIn('href="/taste-senses"', form)
        self.assertIn('끌리는 맛과 향을 골라 주세요', form)
        self.assertIn('실제 상품의 맛이나 내 취향과의 적합도를 뜻하지 않습니다', html)
        for axis, (key, prompt, options) in zip(TASTE_AXIS_LABELS, TASTE_QUESTIONS):
            with self.subTest(axis=axis):
                self.assertIn(f'<h3>{prompt}</h3>', html)
                self.assertIn(f'href="/taste-explorer#taste-question-{key}"', html)
                self.assertIn(f'<fieldset id="taste-question-{key}">', form)
                for _, label, note in options:
                    self.assertIn(f'<dt><strong>{label}</strong></dt><dd>{note}</dd>', html)


if __name__ == '__main__':
    unittest.main()
