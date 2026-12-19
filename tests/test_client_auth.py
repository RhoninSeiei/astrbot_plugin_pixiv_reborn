import asyncio
import sys
import types
import unittest


class FakeLogger:
    def debug(self, *args, **kwargs):
        pass

    def info(self, *args, **kwargs):
        pass

    def warning(self, *args, **kwargs):
        pass

    def error(self, *args, **kwargs):
        pass


def install_import_stubs():
    astrbot = types.ModuleType("astrbot")
    astrbot_api = types.ModuleType("astrbot.api")
    astrbot_api.logger = FakeLogger()

    pixivpy3 = types.ModuleType("pixivpy3")

    class FakePixivError(Exception):
        pass

    class FakeApi:
        def __init__(self, *args, **kwargs):
            pass

    pixivpy3.PixivError = FakePixivError
    pixivpy3.AppPixivAPI = FakeApi
    pixivpy3.ByPassSniApi = FakeApi

    sys.modules.setdefault("astrbot", astrbot)
    sys.modules["astrbot.api"] = astrbot_api
    sys.modules["pixivpy3"] = pixivpy3


def import_client_module():
    sys.modules.pop("core.client", None)
    install_import_stubs()
    from core import client

    return client


class FakeAuthClient:
    def __init__(self):
        self.calls = 0

    def auth(self, refresh_token):
        self.calls += 1


class SequencedAuthClient(FakeAuthClient):
    def __init__(self, failures):
        super().__init__()
        self.failures = list(failures)

    def auth(self, refresh_token):
        self.calls += 1
        if self.failures:
            raise self.failures.pop(0)


class FakeConfig:
    refresh_token = "refresh-token"
    refresh_interval = 1
    pixiv_api_max_concurrent_requests = 1
    pixiv_api_retry_count = 2
    pixiv_api_retry_base_delay = 0.01


class PixivClientAuthTest(unittest.IsolatedAsyncioTestCase):
    def tearDown(self):
        sys.modules.pop("core.client", None)

    def make_wrapper(self, client_module, client_api=None):
        wrapper = object.__new__(client_module.PixivClientWrapper)
        wrapper.pixiv_config = FakeConfig()
        wrapper.client_api = client_api or FakeAuthClient()
        wrapper._refresh_task = None
        wrapper._auth_lock = asyncio.Lock()
        wrapper._last_auth_success_at = None
        wrapper._last_auth_failure_at = None
        wrapper._auth_ttl_seconds = 30 * 60
        wrapper._auth_failure_cooldown_seconds = 30
        return wrapper

    async def test_concurrent_authenticate_uses_single_auth_call(self):
        client_module = import_client_module()
        fake_client = FakeAuthClient()
        wrapper = self.make_wrapper(client_module, fake_client)

        results = await asyncio.gather(
            *(wrapper.authenticate() for _ in range(5))
        )

        self.assertEqual(results, [True, True, True, True, True])
        self.assertEqual(fake_client.calls, 1)

    async def test_cached_authenticate_skips_repeated_auth_call(self):
        client_module = import_client_module()
        fake_client = FakeAuthClient()
        wrapper = self.make_wrapper(client_module, fake_client)

        self.assertTrue(await wrapper.authenticate())
        self.assertTrue(await wrapper.authenticate())

        self.assertEqual(fake_client.calls, 1)

    async def test_short_server_expiry_caps_cache_without_extending_default(self):
        wrapper = self.make_wrapper(import_client_module())
        for ttl, expected in [(120, 90), ("3600", 1800), (None, 1800), ("bad", 1800)]:
            wrapper._last_auth_success_at = None
            wrapper.client_api.auth = lambda **kwargs: types.SimpleNamespace(
                response=types.SimpleNamespace(expires_in=ttl)
            )
            self.assertTrue(await wrapper.authenticate())
            self.assertEqual(wrapper._auth_ttl_seconds, expected)

    async def test_authenticate_recovers_from_transient_ssl_eof(self):
        client_module = import_client_module()
        fake_client = SequencedAuthClient(
            [client_module.PixivError("SSLEOFError: UNEXPECTED_EOF_WHILE_READING")]
        )
        wrapper = self.make_wrapper(client_module, fake_client)
        delays = []
        original_sleep = client_module.asyncio.sleep

        async def fake_sleep(delay):
            delays.append(delay)

        client_module.asyncio.sleep = fake_sleep
        try:
            self.assertTrue(await wrapper.authenticate())
        finally:
            client_module.asyncio.sleep = original_sleep

        self.assertEqual(fake_client.calls, 2)
        self.assertEqual(delays, [0.01])
        self.assertIsNone(wrapper._last_auth_failure_at)

    async def test_authenticate_does_not_retry_invalid_grant(self):
        client_module = import_client_module()
        fake_client = SequencedAuthClient(
            [client_module.PixivError("invalid_grant: refresh token expired")]
        )
        wrapper = self.make_wrapper(client_module, fake_client)

        self.assertFalse(await wrapper.authenticate())
        self.assertEqual(fake_client.calls, 1)
        self.assertIsNotNone(wrapper._last_auth_failure_at)

    async def test_authenticate_stops_after_configured_transient_retries(self):
        client_module = import_client_module()
        error = client_module.PixivError("SSLEOFError: UNEXPECTED_EOF_WHILE_READING")
        fake_client = SequencedAuthClient([error, error, error])
        wrapper = self.make_wrapper(client_module, fake_client)
        delays = []
        original_sleep = client_module.asyncio.sleep

        async def fake_sleep(delay):
            delays.append(delay)

        client_module.asyncio.sleep = fake_sleep
        try:
            self.assertFalse(await wrapper.authenticate())
        finally:
            client_module.asyncio.sleep = original_sleep

        self.assertEqual(fake_client.calls, 3)
        self.assertEqual(delays, [0.01, 0.02])
        self.assertIsNotNone(wrapper._last_auth_failure_at)

    async def test_periodic_token_refresh_uses_threaded_auth(self):
        client_module = import_client_module()
        wrapper = self.make_wrapper(client_module)
        calls = []
        sleep_calls = 0
        original_sleep = client_module.asyncio.sleep
        original_to_thread = client_module.asyncio.to_thread

        async def fake_sleep(delay):
            nonlocal sleep_calls
            sleep_calls += 1
            if sleep_calls > 1:
                raise asyncio.CancelledError

        async def fake_to_thread(func, *args, **kwargs):
            calls.append((func, args, kwargs))
            return func(*args, **kwargs)

        client_module.asyncio.sleep = fake_sleep
        client_module.asyncio.to_thread = fake_to_thread
        try:
            await wrapper.periodic_token_refresh()
        finally:
            client_module.asyncio.sleep = original_sleep
            client_module.asyncio.to_thread = original_to_thread

        self.assertEqual(len(calls), 1)
        self.assertEqual(wrapper.client_api.calls, 1)

    async def test_periodic_refresh_recovers_from_transient_ssl_eof(self):
        client_module = import_client_module()
        fake_client = SequencedAuthClient(
            [client_module.PixivError("SSLEOFError: UNEXPECTED_EOF_WHILE_READING")]
        )
        wrapper = self.make_wrapper(client_module, fake_client)
        delays = []
        original_sleep = client_module.asyncio.sleep

        async def fake_sleep(delay):
            delays.append(delay)
            if len(delays) > 2:
                raise asyncio.CancelledError

        client_module.asyncio.sleep = fake_sleep
        try:
            await wrapper.periodic_token_refresh()
        finally:
            client_module.asyncio.sleep = original_sleep

        self.assertEqual(fake_client.calls, 2)
        self.assertEqual(delays[:2], [60, 0.01])
        self.assertIsNone(wrapper._last_auth_failure_at)

    async def test_call_pixiv_api_retries_retryable_errors_with_backoff(self):
        client_module = import_client_module()
        wrapper = self.make_wrapper(client_module)
        attempts = 0
        sleep_delays = []
        original_sleep = client_module.asyncio.sleep
        original_to_thread = client_module.asyncio.to_thread

        def flaky_call():
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                raise client_module.PixivError("429 Too Many Requests")
            return "ok"

        async def fake_sleep(delay):
            sleep_delays.append(delay)

        async def fake_to_thread(func, *args, **kwargs):
            return func(*args, **kwargs)

        client_module.asyncio.sleep = fake_sleep
        client_module.asyncio.to_thread = fake_to_thread
        try:
            result = await wrapper.call_pixiv_api(flaky_call)
        finally:
            client_module.asyncio.sleep = original_sleep
            client_module.asyncio.to_thread = original_to_thread

        self.assertEqual(result, "ok")
        self.assertEqual(attempts, 3)
        self.assertEqual(sleep_delays, [0.01, 0.02])

    async def test_call_pixiv_api_limits_concurrent_calls(self):
        client_module = import_client_module()
        wrapper = self.make_wrapper(client_module)
        active = 0
        max_active = 0
        entered = asyncio.Event()
        release = asyncio.Event()
        original_to_thread = client_module.asyncio.to_thread

        async def fake_to_thread(func, *args, **kwargs):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            entered.set()
            await release.wait()
            result = func(*args, **kwargs)
            active -= 1
            return result

        client_module.asyncio.to_thread = fake_to_thread
        try:
            first = asyncio.create_task(wrapper.call_pixiv_api(lambda: "first"))
            second = asyncio.create_task(wrapper.call_pixiv_api(lambda: "second"))
            await asyncio.wait_for(entered.wait(), timeout=1)
            await asyncio.sleep(0)
            self.assertEqual(max_active, 1)
            release.set()
            results = await asyncio.gather(first, second)
        finally:
            client_module.asyncio.to_thread = original_to_thread

        self.assertEqual(sorted(results), ["first", "second"])


if __name__ == "__main__":
    unittest.main()
