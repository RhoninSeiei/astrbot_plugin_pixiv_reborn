"""Join the actual SDK and JetLink reporter in a network-disabled QA container."""

import asyncio
import errno
import logging
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


def deny_network(*args, **kwargs):
    raise AssertionError("unexpected fixture connection")


socket.socket.connect = deny_network
socket.create_connection = deny_network

from astrbot_plugin_jetlink.main import JetLinkPlugin
from astrbot_plugin_jetlink.proxy_transport import ProxyReporter, REPORT_METHOD
from astrbot_plugin_pixiv_reborn.core.client import PixivClientWrapper
from astrbot_plugin_pixiv_reborn.utils.config import PixivConfig
from astrbot_plugin_pixiv_reborn.utils.requests_observation import observe_requests_session
from pixivpy3 import PixivError
from requests.exceptions import ProxyError
from tests.test_requests_observation import ADDRESS, PROXY, PROXY_OPTIONS, FixtureSocket


async def main():
    received = []
    completed = asyncio.Event()

    async def receive(method, payload, allowed):
        assert method == REPORT_METHOD and await allowed()
        assert set(payload) == {"event_id", "observed_at", "component", "target", "error", "source"}
        assert (payload["component"], payload["target"], payload["source"]) == ("plugin", "pixiv", "active")
        received.append(payload)
        completed.set()
        return "succeeded", {"accepted": True, "duplicate": False}

    reporter = ProxyReporter(SimpleNamespace(invoke=receive, close=AsyncMock()), frozenset({ADDRESS[0]}), lambda: True)
    jetlink = object.__new__(JetLinkPlugin)
    jetlink.proxy_reporter = reporter
    context = SimpleNamespace(get_registered_star=lambda _: SimpleNamespace(activated=True, star_cls=jetlink))
    config = PixivConfig({"proxy": PROXY, "refresh_token": "fixture-refresh", "pixiv_api_retry_count": 0})
    wrapper = PixivClientWrapper(config)
    api = wrapper.client_api
    api.requests.trust_env = False
    observe_requests_session(api.requests, context=context)

    async def fail(call, error, code):
        initial = len(received)
        completed.clear()
        caught = None
        with patch("urllib3.util.connection.create_connection", side_effect=error) as dial:
            try:
                assert await call() is False
            except PixivError as exc:
                caught = exc
        assert dial.call_count == 1 and dial.call_args.args[0] == ADDRESS
        await asyncio.wait_for(completed.wait(), 2)
        assert len(received) == initial + 1 and received[-1]["error"] == code
        return caught

    try:
        await fail(wrapper.authenticate, ConnectionRefusedError(errno.ECONNREFUSED, "fixture"), "proxy_connect")
        wrapped = await fail(lambda: wrapper._authenticate_with_retry("fixture-refresh"), TimeoutError("fixture"), "proxy_timeout")
        assert isinstance(wrapped, PixivError)
        api.set_auth("fixture-access", "fixture-refresh")
        await fail(lambda: wrapper.call_pixiv_api(api.illust_detail, 123), ConnectionResetError(errno.ECONNRESET, "fixture"), "reset")
        reporter.handle(logging.makeLogRecord({
            "levelno": logging.WARNING, "msg": "fixture", "exc_info": (type(wrapped), wrapped, None),
        }))

        with patch("urllib3.util.connection.create_connection", return_value=FixtureSocket(407)):
            try:
                await asyncio.to_thread(api.requests.get, "https://origin.invalid/", proxies=PROXY_OPTIONS)
            except ProxyError:
                pass
            else:
                raise AssertionError("fixture expected CONNECT 407")

        foreign = dict(PROXY_OPTIONS, **{"https://origin.invalid": "http://other-proxy.invalid:7890"})
        with patch("urllib3.util.connection.create_connection", side_effect=ConnectionRefusedError(errno.ECONNREFUSED, "fixture")) as dial:
            try:
                await asyncio.to_thread(api.requests.get, "https://origin.invalid/", proxies=foreign)
            except ProxyError:
                pass
            else:
                raise AssertionError("fixture expected typed proxy failure")
        assert dial.call_args.args[0] == ("other-proxy.invalid", 7890)
        await asyncio.sleep(0)
        assert len(received) == 3 and len({item["event_id"] for item in received}) == 3
    finally:
        api.requests.close()
        await reporter.stop()
    print("PIXIV_REQUESTS_INTEGRATION=login/refresh/API observed once; 407/foreign route/log replay not reported")


if __name__ == "__main__":
    asyncio.run(main())
