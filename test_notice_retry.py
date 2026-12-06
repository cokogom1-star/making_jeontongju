"""Mock-only checks for Slack retry scheduling; no database or HTTP calls."""

import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

import order_notifications as notices


class UpdateConnection:
    def __init__(self):
        self.parameters = None

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, query, parameters):
        if 'next_attempt_at = now()' not in query:
            raise AssertionError('Unexpected database operation')
        self.parameters = parameters
        return SimpleNamespace(rowcount=1)


class NoticeRetryTests(unittest.TestCase):
    def send_failed_notice(self, status, header, *, synthetic=False, attempts=1):
        order_id = 'TEST-' + 'a' * 32 if synthetic else 'CHANNEL-1'
        claimed = ('synthetic' if synthetic else 'cafe24', order_id,
                   'TEST_CREATED', '2026-12-05T00:00:00Z', 1, attempts)
        connection = UpdateConnection()
        response = SimpleNamespace(status_code=status, text='rate limited',
                                   headers={} if header is None else {'Retry-After': header})
        post = Mock(return_value=response)
        with patch.object(notices, '_claim', return_value=claimed) as claim:
            if synthetic:
                with patch.dict(os.environ, {
                        'SYNTHETIC_ORDER_NOTIFICATIONS_ENABLED': 'true',
                        'SLACK_TEST_ORDER_WEBHOOK_URL':
                        'https://hooks.slack.com/services/TEST/TEST/SYNTHETIC',
                        'SLACK_ORDER_WEBHOOK_URL':
                        'https://hooks.slack.com/services/TEST/TEST/REAL'}):
                    result = notices.deliver_synthetic_pending(lambda: connection, order_id, post=post)
            else:
                result = notices.deliver_pending(
                    lambda: connection, 'https://hooks.slack.com/services/TEST/TEST/REAL',
                    post=post, limit=1)
        self.assertEqual(result, {'delivered': 0, 'failed': 1})
        self.assertEqual(claim.call_count, 1)
        self.assertEqual(post.call_count, 1)
        self.assertEqual(connection.parameters[1:], claimed[:2] + (attempts,))
        return connection.parameters[0]

    def test_long_429_retry_after_is_not_capped_at_one_hour(self):
        for synthetic in (False, True):
            with self.subTest(synthetic=synthetic):
                self.assertEqual(self.send_failed_notice(429, '7200', synthetic=synthetic), 7200)

    def test_short_or_zero_retry_after_keeps_exponential_backoff(self):
        self.assertEqual(self.send_failed_notice(429, '0'), 30)
        self.assertEqual(self.send_failed_notice(429, '15'), 30)
        self.assertEqual(self.send_failed_notice(429, '60', attempts=3), 120)
        self.assertEqual(self.send_failed_notice(429, '15', attempts=9), 3600)

    def test_invalid_retry_after_uses_exponential_backoff(self):
        for value in (None, '-1', 'NaN', 'Infinity', '2.5',
                      '2147483648', '99999999999', ''):
            with self.subTest(value=value):
                self.assertEqual(self.send_failed_notice(429, value), 30)

    def test_non_429_ignores_retry_after(self):
        self.assertEqual(self.send_failed_notice(503, '7200'), 30)

    def test_429_stops_the_batch_without_claiming_another_notice(self):
        connection = UpdateConnection()
        first = ('cafe24', 'CHANNEL-1', 'N10', '', 1, 1)
        response = SimpleNamespace(status_code=429, text='rate limited',
                                   headers={'Retry-After': '7200'})
        post = Mock(return_value=response)
        with patch.object(notices, '_claim', side_effect=[first, AssertionError('Second claim')]) as claim:
            result = notices.deliver_pending(
                lambda: connection, 'https://hooks.slack.com/services/TEST/TEST/REAL',
                post=post, limit=2)
        self.assertEqual(result, {'delivered': 0, 'failed': 1})
        self.assertEqual(claim.call_count, 1)
        self.assertEqual(post.call_count, 1)

    def test_timeout_uses_exponential_backoff(self):
        connection = UpdateConnection()
        claimed = ('synthetic', 'TEST-' + 'a' * 32, 'TEST_CREATED', '', 0, 1)
        with patch.object(notices, '_claim', return_value=claimed):
            with patch.dict(os.environ, {
                    'SYNTHETIC_ORDER_NOTIFICATIONS_ENABLED': 'true',
                    'SLACK_TEST_ORDER_WEBHOOK_URL':
                    'https://hooks.slack.com/services/TEST/TEST/SYNTHETIC'}, clear=True):
                result = notices.deliver_synthetic_pending(
                    lambda: connection, claimed[1], post=Mock(side_effect=requests.Timeout))
        self.assertEqual(result, {'delivered': 0, 'failed': 1})
        self.assertEqual(connection.parameters[0], 30)


if __name__ == '__main__':
    unittest.main()
