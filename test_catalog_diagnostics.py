"""No-network catalog failure classification and logging regressions."""

import socket
import ssl
import unittest
from unittest.mock import patch

import requests
from urllib3.exceptions import MaxRetryError, NameResolutionError, NewConnectionError

from app import app, catalog_failure_reason, products_for_page


class CatalogConnectionDiagnosticsTests(unittest.TestCase):
    def test_fixed_connection_categories_for_wrapped_provider_errors(self):
        private = 'https://synthetic-token@private.invalid/catalog'
        dns = NameResolutionError(None, private, socket.gaierror(-2, private))
        cases = (
            (requests.ConnectionError(MaxRetryError(None, private, dns)), 'provider_dns_error'),
            (requests.ConnectionError(ssl.SSLError(private)), 'provider_tls_error'),
            (requests.exceptions.SSLError(private), 'provider_tls_error'),
            (requests.ConnectTimeout(private), 'provider_connect_timeout'),
            (requests.ConnectionError(TimeoutError(private)), 'provider_connect_timeout'),
            (requests.ReadTimeout(private), 'provider_timeout'),
            (requests.ConnectionError(NewConnectionError(None, private)), 'provider_connection_error'),
            (requests.ConnectionError(private), 'provider_connection_error'),
        )
        for failure, expected in cases:
            with self.subTest(expected=expected, error_type=type(failure).__name__):
                self.assertEqual(catalog_failure_reason(failure), expected)
                self.assertNotIn(private, catalog_failure_reason(failure))

    def test_catalog_page_logs_only_fixed_reason_and_valid_stage(self):
        private = 'https://synthetic-token@private.invalid/catalog'
        failure = requests.ConnectionError(socket.gaierror(-2, private))
        failure.catalog_stage = 'catalog_fetch'
        with patch('app.public_catalog', side_effect=failure), self.assertLogs(app.logger, level='ERROR') as logs:
            products, notice, has_next = products_for_page()
        self.assertEqual(products, [])
        self.assertFalse(has_next)
        self.assertIn('상품 정보를 불러오지 못했습니다.', notice)
        self.assertEqual([record.getMessage() for record in logs.records],
                         ['Catalog request failed: reason=provider_dns_error stage=catalog_fetch'])
        self.assertTrue(all(record.exc_info is None for record in logs.records))


if __name__ == '__main__':
    unittest.main()
