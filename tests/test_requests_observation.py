import io
import socket
import ssl
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from pixivpy3 import AppPixivAPI, PixivError
from requests import Response
from requests.exceptions import HTTPError, ProxyError, SSLError
from urllib3.connection import HTTPConnection

from utils.requests_observation import observe_requests_session


PROXY = "http://proxy.invalid:7890"
PROXY_OPTIONS = {"http": PROXY, "https": PROXY}
ADDRESS = ("proxy.invalid", 7890)


class FixtureSocket:
    def __init__(self, status):
        self.response = (
            f"HTTP/1.1 {status} Fixture\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        ).encode()

    def settimeout(self, value):
        pass

    def gettimeout(self):
        return 1

    def sendall(self, data):
        pass

    def makefile(self, *args, **kwargs):
        return io.BytesIO(self.response)

    def close(self):
        pass


class RequestsObservationTests(unittest.TestCase):
    def setUp(self):
        self.api = AppPixivAPI(proxies=PROXY_OPTIONS)
        self.session = self.api.requests
        self.session.trust_env = False
        self.addCleanup(self.session.close)
        self.attempt = SimpleNamespace(observe_sync_proxy_dial=Mock(return_value=True))
        self.reporter = SimpleNamespace(
            begin_proxy_attempt=Mock(return_value=self.attempt),
            report_proxy_failure=Mock(),
        )
        self.metadata = SimpleNamespace(activated=True, star_cls=self.reporter)
        self.context = SimpleNamespace(get_registered_star=Mock(return_value=self.metadata))

    def install(self):
        originals = dict(self.session.adapters)
        retries = {prefix: adapter.max_retries for prefix, adapter in originals.items()}
        observe_requests_session(self.session, context=self.context)
        observe_requests_session(self.session, context=self.context)
        self.assertIs(self.api.requests, self.session)
        for prefix, adapter in self.session.adapters.items():
            self.assertIs(adapter, originals[prefix])
            self.assertIs(adapter.max_retries, retries[prefix])

    def test_login_refresh_and_api_each_observe_real_proxy_connection_and_cause(self):
        self.install()
        self.api.set_auth("fixture-access", "fixture-refresh")
        for method in (
            lambda: self.api.auth(refresh_token="fixture-refresh"),
            lambda: self.api.auth(refresh_token="fixture-refresh"),
            lambda: self.api.illust_detail(123),
        ):
            cause = ConnectionRefusedError(111, "fixture")
            with patch("urllib3.util.connection.create_connection", side_effect=cause) as dial:
                with self.assertRaises(PixivError):
                    method()
            self.assertEqual(dial.call_args.args[0], ADDRESS)
            tcp, observed_error = self.attempt.observe_sync_proxy_dial.call_args.args
            self.assertIsInstance(tcp, HTTPConnection)
            self.assertEqual((tcp.host, tcp.port), ADDRESS)
            self.assertIs(observed_error.__cause__, cause)
        self.assertEqual(self.attempt.observe_sync_proxy_dial.call_count, 3)
        self.assertEqual(self.reporter.report_proxy_failure.call_count, 3)
        self.reporter.begin_proxy_attempt.assert_called_with(component="plugin", target="pixiv")

    def test_actual_proxy_connect_timeout_reports_and_dns_does_not(self):
        self.install()
        for error, expected in ((TimeoutError("fixture"), 1), (socket.gaierror(-2, "fixture"), 1)):
            with patch("urllib3.util.connection.create_connection", side_effect=error) as dial:
                with self.assertRaises(Exception) as result:
                    self.session.get("https://origin.invalid/", proxies=PROXY_OPTIONS, timeout=1)
            self.assertRegex(type(result.exception).__name__, "ProxyError|ConnectTimeout")
            self.assertEqual(dial.call_args.args[0], ADDRESS)
            self.assertEqual(self.reporter.report_proxy_failure.call_count, expected)

    def test_connect_407_is_proxy_error_but_does_not_report(self):
        self.install()
        with patch("urllib3.util.connection.create_connection", return_value=FixtureSocket(407)) as dial:
            with self.assertRaises(ProxyError):
                self.session.get("https://origin.invalid/", proxies=PROXY_OPTIONS)
        self.assertEqual(dial.call_args.args[0], ADDRESS)
        self.attempt.observe_sync_proxy_dial.assert_not_called()
        self.reporter.report_proxy_failure.assert_not_called()

    def test_target_tls_failure_after_connect_does_not_report(self):
        self.install()
        with (
            patch("urllib3.util.connection.create_connection", return_value=FixtureSocket(200)),
            patch("urllib3.connection._ssl_wrap_socket_and_match_hostname", side_effect=ssl.SSLError("fixture")),
        ):
            with self.assertRaises(SSLError):
                self.session.get("https://origin.invalid/", proxies=PROXY_OPTIONS)
        self.reporter.report_proxy_failure.assert_not_called()

    def test_success_rate_limit_and_origin_auth_do_not_report(self):
        self.install()
        for status in (200, 401, 429):
            with patch("urllib3.util.connection.create_connection", return_value=FixtureSocket(status)) as dial:
                response = self.session.get("http://origin.invalid/", proxies=PROXY_OPTIONS)
            self.assertIsInstance(response, Response)
            self.assertEqual(response.status_code, status)
            self.assertEqual(dial.call_args.args[0], ADDRESS)
            if status != 200:
                with self.assertRaises(HTTPError):
                    response.raise_for_status()
        self.reporter.report_proxy_failure.assert_not_called()

    def test_direct_and_missing_interface_do_not_report(self):
        self.install()
        self.reporter.begin_proxy_attempt.return_value = SimpleNamespace()
        for proxies, endpoint in ((None, ("origin.invalid", 443)), (PROXY_OPTIONS, ADDRESS)):
            with patch("urllib3.util.connection.create_connection", side_effect=ConnectionRefusedError(111, "fixture")) as dial:
                with self.assertRaises(OSError):
                    self.session.get("https://origin.invalid/", proxies=proxies)
            self.assertEqual(dial.call_args.args[0], endpoint)
        self.reporter.begin_proxy_attempt.assert_called_once()
        self.reporter.report_proxy_failure.assert_not_called()
