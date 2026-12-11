import socket
from contextlib import suppress
from functools import wraps

from .proxy_observation import _active_reporter


def _selected_proxy(request, proxies):
    from requests.utils import prepend_scheme_if_needed, select_proxy
    from urllib3.util import parse_url

    selected = select_proxy(request.url, proxies)
    if selected:
        route = parse_url(prepend_scheme_if_needed(selected, "http"))
        if route.scheme in ("http", "https") and route.host and route.port:
            return route.host.lower(), route.port
    return None


def _proxy_dial_failure(error, endpoint):
    from requests.exceptions import ConnectionError as RequestsConnectionError
    from urllib3.connection import HTTPConnection
    from urllib3.exceptions import (
        ConnectTimeoutError,
        MaxRetryError,
        NameResolutionError,
        NewConnectionError,
        ProxyError,
    )

    if not isinstance(error, RequestsConnectionError) or not error.args:
        return None
    transport_error = error.args[0]
    if isinstance(transport_error, MaxRetryError):
        transport_error = transport_error.reason
    if isinstance(transport_error, ProxyError):
        transport_error = transport_error.original_error

    if isinstance(transport_error, NewConnectionError) and not isinstance(
        transport_error, NameResolutionError
    ):
        connection = transport_error.conn
    elif type(transport_error) is ConnectTimeoutError and transport_error.args:
        connection = transport_error.args[0]
    else:
        return None

    cause = transport_error.__cause__
    if not (
        isinstance(connection, HTTPConnection)
        and isinstance(cause, OSError)
        and not isinstance(cause, socket.gaierror)
        and not connection.has_connected_to_proxy
    ):
        return None

    # The connection must be dialing the effective proxy, not the origin.
    route = connection.proxy
    if route and (route.host.lower(), route.port) == endpoint and (
        connection.host.lower(), connection.port
    ) == endpoint:
        return connection, transport_error
    return None


def _observe_send(send, context):
    @wraps(send)
    def observed(request, *args, **kwargs):
        reporter = attempt = endpoint = None
        with suppress(Exception):
            reporter = _active_reporter(context)
            if callable(getattr(reporter, "report_proxy_failure", None)):
                endpoint = _selected_proxy(request, kwargs.get("proxies"))
                if endpoint:
                    attempt = reporter.begin_proxy_attempt(component="plugin", target="pixiv")

        try:
            return send(request, *args, **kwargs)
        except Exception as error:
            with suppress(Exception):
                observe = getattr(attempt, "observe_sync_proxy_dial", None)
                if callable(observe) and _active_reporter(context) is reporter:
                    evidence = _proxy_dial_failure(error, endpoint)
                    if evidence and observe(*evidence):
                        reporter.report_proxy_failure(attempt)
            raise

    observed._pixiv_proxy_observed = True
    return observed


def observe_requests_session(session, *, context):
    """Keep the SDK's session, cipher adapters, pools and retry policy in place."""
    if session is None:
        return
    from requests.adapters import HTTPAdapter
    from requests.sessions import Session

    if not isinstance(session, Session):
        return
    for adapter in session.adapters.values():
        if isinstance(adapter, HTTPAdapter):
            send = adapter.send
            if not getattr(send, "_pixiv_proxy_observed", False):
                adapter.send = _observe_send(send, context)
