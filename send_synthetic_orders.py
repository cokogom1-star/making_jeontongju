"""Inspect or deliver synthetic order notices from the configured database.

Read-only --check-webhook-config needs no database. Other actions require
VERIFY_DATABASE_URL to name an explicit disposable database. Sending also
requires SYNTHETIC_ORDER_NOTIFICATIONS_ENABLED=true and a separate
SLACK_TEST_ORDER_WEBHOOK_URL. This command never polls real order channels.
"""

import argparse
import os

import psycopg
from psycopg.conninfo import conninfo_to_dict

import order_notifications as notices


def _verify_database():
    dsn = os.environ.get('VERIFY_DATABASE_URL')
    if not dsn:
        raise ValueError('VERIFY_DATABASE_URL is required; no DATABASE_URL fallback')
    info = conninfo_to_dict(dsn)
    # libpq can use hostaddr instead of host, an inherited service or port,
    # or fall back across a host list. Reject ambiguous effective targets.
    if (info.get('hostaddr') or ',' in info.get('host', '')
            or os.environ.get('PGHOSTADDR') or os.environ.get('PGSERVICE')
            or (not info.get('port') and os.environ.get('PGPORT'))):
        raise ValueError('Verification database requires one explicit host without target overrides')
    if (not any(part in info.get('dbname', '').lower() for part in ('verify', 'test'))
            or not info.get('host') or not info.get('user') or info.get('service')):
        raise ValueError('Explicit disposable test/verify database host and user required')
    production_dsn = os.environ.get('DATABASE_URL')
    if production_dsn:
        production = conninfo_to_dict(production_dsn)
        if (production.get('hostaddr') or ',' in production.get('host', '')
                or production.get('service')):
            raise ValueError('DATABASE_URL target is ambiguous for verification')
        identity = lambda item: (item.get('host'), item.get('port') or os.environ.get('PGPORT') or '5432',
                                 item.get('dbname'))
        if identity(info) == identity(production):
            raise ValueError('Verification database must differ from DATABASE_URL')
    return lambda: psycopg.connect(dsn, connect_timeout=10)


def run(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--pending', action='store_true', help='show ready, deferred and leased synthetic notices')
    action.add_argument('--inspect', metavar='TEST-ID', help='read the state of one exact synthetic notice')
    action.add_argument('--send', metavar='TEST-ID', help='attempt one exact synthetic notice')
    action.add_argument('--check-webhook-config', action='store_true',
                        help='validate test webhook settings without DB or HTTP access')
    args = parser.parse_args(argv)
    selected_id = args.send if args.send is not None else args.inspect
    if selected_id is not None:
        notices._valid_synthetic_id(selected_id)
    if args.check_webhook_config:
        notices.synthetic_webhook_config()
        return {'webhook_config': 'valid', 'database': 'not checked',
                'delivery': 'not attempted'}
    connect = _verify_database()
    if args.pending:
        return notices.synthetic_pending_counts(connect)
    if args.inspect is not None:
        return notices.synthetic_notice_status(connect, args.inspect)
    return notices.deliver_synthetic_pending(connect, args.send)


if __name__ == '__main__':
    print(run())
