import asyncio
import sys
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import Mock, patch

import aiohttp

from utils.proxy_observation import observed_get


def proxy_error():
    key = SimpleNamespace(host="proxy.invalid", port=7890, ssl=False)
    return aiohttp.ClientProxyConnectionError(key, ConnectionRefusedError(111, "fixture"))


class FixtureSession:
    def __init__(self, error=None):
        self.error = error
        self.response = object()
        self.calls = []

    @asynccontextmanager
    async def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.error is not None:
            raise self.error
        yield self.response


class ProxyObservationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(sys.modules, aiohttp=aiohttp))
        self.attempt = Mock()
        self.reporter = SimpleNamespace(
            begin_proxy_attempt=Mock(return_value=self.attempt),
            report_proxy_failure=Mock(),
        )
        self.private = SimpleNamespace(name="astrbot_plugin_jetlink", activated=True, star_cls=self.reporter)
        self.context = SimpleNamespace(get_registered_star=Mock(return_value=self.private))

    async def send(self, session, *, context=None, proxy="http://proxy.invalid:7890"):
        async with observed_get(session, "https://source.invalid/fixture", context=context, proxy=proxy, timeout=15) as response:
            return response

    async def test_success_preserves_request_and_does_not_report(self):
        session = FixtureSession()
        self.assertIs(await self.send(session, context=self.context), session.response)
        self.assertEqual(session.calls, [("https://source.invalid/fixture", {"proxy": "http://proxy.invalid:7890", "timeout": 15})])
        self.reporter.begin_proxy_attempt.assert_called_once_with(component="plugin", target="pixiv")
        self.reporter.report_proxy_failure.assert_not_called()
        self.attempt.observe_aiohttp_error.assert_not_called()

    async def test_proxy_failure_preserves_exception_and_reports_only_opaque_attempt(self):
        error = proxy_error()
        with self.assertRaises(aiohttp.ClientProxyConnectionError) as caught:
            await self.send(FixtureSession(error), context=self.context)
        self.assertIs(caught.exception, error)
        self.attempt.observe_aiohttp_error.assert_called_once_with(error)
        self.reporter.report_proxy_failure.assert_called_once_with(self.attempt)

    async def test_non_proxy_errors_and_cancellation_never_report(self):
        for error in (
            TimeoutError("fixture"), OSError("fixture"), asyncio.CancelledError(),
            aiohttp.ClientResponseError(None, (), status=429),
            aiohttp.ClientResponseError(None, (), status=401),
            aiohttp.ClientHttpProxyError(None, (), status=407),
        ):
            with self.subTest(error=type(error).__name__):
                with self.assertRaises(type(error)) as caught:
                    await self.send(FixtureSession(error), context=self.context)
                self.assertIs(caught.exception, error)
        self.attempt.observe_aiohttp_error.assert_not_called()
        self.reporter.report_proxy_failure.assert_not_called()

    async def test_no_integration_on_old_core_disabled_plugin_or_direct_request(self):
        error = proxy_error()
        with self.assertRaises(aiohttp.ClientProxyConnectionError):
            await self.send(FixtureSession(error), context=object())
        with self.assertRaises(aiohttp.ClientProxyConnectionError):
            await self.send(FixtureSession(error), context=self.context, proxy=None)
        self.private.activated = False
        with self.assertRaises(aiohttp.ClientProxyConnectionError):
            await self.send(FixtureSession(error), context=self.context)
        self.reporter.begin_proxy_attempt.assert_not_called()
        self.reporter.report_proxy_failure.assert_not_called()

    async def test_reporter_error_cannot_replace_transport_error(self):
        error = proxy_error()
        self.reporter.report_proxy_failure.side_effect = RuntimeError("observer fixture")
        with self.assertRaises(aiohttp.ClientProxyConnectionError) as caught:
            await self.send(FixtureSession(error), context=self.context)
        self.assertIs(caught.exception, error)

    async def test_response_body_error_does_not_get_attributed_to_get(self):
        error = proxy_error()
        with self.assertRaises(aiohttp.ClientProxyConnectionError) as caught:
            async with observed_get(FixtureSession(), "https://source.invalid/fixture", context=self.context, proxy="http://proxy.invalid:7890"):
                raise error
        self.assertIs(caught.exception, error)
        self.reporter.report_proxy_failure.assert_not_called()
