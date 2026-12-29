"""Secret-safe, fixed catalog provider connection failure categories."""

import socket
import ssl

import requests
from urllib3.exceptions import (ConnectTimeoutError, NameResolutionError,
                                NewConnectionError, SSLError as Urllib3SSLError)


def provider_connection_reason(error):
    """Classify request connection failures without reading exception text.

    Requests and urllib3 wrap their socket errors in different ways. Only
    exception types and nested exception objects are inspected; messages can
    contain URLs or credentials and must never become diagnostic labels.
    """
    if isinstance(error, requests.ConnectTimeout):
        return 'provider_connect_timeout'
    if isinstance(error, requests.exceptions.SSLError):
        return 'provider_tls_error'
    if not isinstance(error, requests.ConnectionError):
        return None

    pending = [error]
    seen = set()
    for _ in range(16):
        if not pending:
            break
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, (NameResolutionError, socket.gaierror)):
            return 'provider_dns_error'
        if isinstance(current, (ssl.SSLError, Urllib3SSLError)):
            return 'provider_tls_error'
        # NewConnectionError also inherits ConnectTimeoutError in urllib3,
        # including for refused connections that did not time out.
        if isinstance(current, TimeoutError) or (isinstance(current, ConnectTimeoutError)
                                                 and not isinstance(current, NewConnectionError)):
            return 'provider_connect_timeout'
        for nested in (getattr(current, '__cause__', None),
                       getattr(current, '__context__', None),
                       getattr(current, 'reason', None),
                       getattr(current, 'original_error', None),
                       *getattr(current, 'args', ())):
            if isinstance(nested, BaseException):
                pending.append(nested)
    return 'provider_connection_error'
