"""Run with AstrBot and JetLink source in an offline integration environment."""

import asyncio
import logging
import socket
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiohttp


def deny_network(*args, **kwargs):
    raise AssertionError("fixture must not connect to a real endpoint")


socket.socket.connect = deny_network
socket.create_connection = deny_network

from astrbot_plugin_jetlink.main import JetLinkPlugin
from astrbot_plugin_jetlink.proxy_transport import ProxyReporter, REPORT_METHOD
from astrbot_plugin_pixiv_reborn.handlers.fanbox import FanboxHandler
from astrbot_plugin_pixiv_reborn.utils import pixiv_utils
from astrbot_plugin_pixiv_reborn.utils.config import PixivConfig, PixivConfigManager
from astrbot_plugin_pixiv_reborn.utils.proxy_observation import REQUEST_FAILED


def make_error(host="proxy.invalid"):
    key = SimpleNamespace(host=host, port=7890, ssl=False)
    return aiohttp.ClientProxyConnectionError(key, ConnectionRefusedError(111, "fixture-opaque"))


class FailingSession:
    def __init__(self, errors):
        self.errors = iter(errors)
        self.exceptions = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    @asynccontextmanager
    async def get(self, *args, **kwargs):
        error = next(self.errors)
        self.exceptions.append(error)
        raise error
        yield  # pragma: no cover


async def call_one(call, received, completed):
    error = make_error()
    session = FailingSession([error])
    initial = len(received)
    completed.clear()
    with patch.object(aiohttp, "ClientSession", return_value=session):
        try:
            await call(session)
        except aiohttp.ClientProxyConnectionError as caught:
            assert caught is error
    await asyncio.wait_for(completed.wait(), 2)
    assert session.exceptions == [error]
    assert len(received) == initial + 1
    return error


async def main():
    received = []
    completed = asyncio.Event()

    async def receive(method, payload, allowed):
        assert method == REPORT_METHOD and await allowed()
        assert set(payload) == {"event_id", "observed_at", "component", "target", "error", "source"}
        assert {k: payload[k] for k in ("component", "target", "error", "source")} == {
            "component": "plugin", "target": "pixiv", "error": "proxy_connect", "source": "active",
        }
        received.append(payload)
        completed.set()
        return "succeeded", {"accepted": True, "duplicate": False}

    reporter = ProxyReporter(SimpleNamespace(invoke=receive, close=AsyncMock()), frozenset({"proxy.invalid"}), lambda: True)
    jetlink = object.__new__(JetLinkPlugin)
    jetlink.proxy_reporter = reporter
    context = SimpleNamespace(get_registered_star=lambda name: SimpleNamespace(activated=True, star_cls=jetlink))
    config = PixivConfig({"proxy": "http://proxy.invalid:7890", "fanbox_cookie": "fixture-opaque", "fanbox_data_source": "official"})
    fanbox = FanboxHandler(config, context=context)
    try:
        with patch.object(pixiv_utils, "_config", config), patch.object(pixiv_utils, "_context", context):
            error = await call_one(lambda session: pixiv_utils.download_image(session, "https://i.pximg.net/opaque.jpg"), received, completed)

        record = logging.makeLogRecord({"levelno": logging.ERROR, "msg": "fixture-opaque", "exc_info": (type(error), error, None)})
        reporter.handle(record)
        await asyncio.sleep(0)
        assert len(received) == 1

        for fetch, args in (
            (fanbox._fetch_text_url, ("https://fixture.fanbox.cc/opaque",)),
            (fanbox._fetch_nekohouse_json, ("/fixtures",)),
            (fanbox._fetch_json, ("creator.listRecommended",)),
            (fanbox._resolve_creator_id_from_user_id, ("123",)),
        ):
            await call_one(lambda _, fetch=fetch, args=args: fetch(*args), received, completed)

        for is_group in (True, False):
            target = SimpleNamespace(plain_result=lambda text: text, get_group_id=lambda: "group" if is_group else None)
            completed.clear()
            with patch.object(aiohttp, "ClientSession", return_value=FailingSession([make_error()])):
                assert [value async for value in fanbox.pixiv_fanbox_recommended(target, "1")] == [REQUEST_FAILED]
            await asyncio.wait_for(completed.wait(), 2)
            manager = PixivConfigManager(config)
            assert await manager.handle_config_command(target, "proxy") == REQUEST_FAILED
            assert config.get_auth_error_message() == REQUEST_FAILED

        foreign = make_error("other-proxy.invalid")
        with patch.object(aiohttp, "ClientSession", return_value=FailingSession([foreign])):
            try:
                await fanbox._fetch_text_url("https://fixture.invalid/")
            except aiohttp.ClientProxyConnectionError as caught:
                assert caught is foreign
        await asyncio.sleep(0)
        assert len(received) == 7 and len({item["event_id"] for item in received}) == 7
    finally:
        await reporter.stop()
    print("PIXIV_PROXY_INTEGRATION=7 exact-once signals; 5 independent paths; group and private generic; foreign proxy blocked")


if __name__ == "__main__":
    asyncio.run(main())
