import asyncio
import functools
import importlib.util
import sys
import tempfile
import types
import unittest
import weakref
from pathlib import Path
from unittest.mock import AsyncMock, patch


class FakeLogger:
    def debug(self, *args, **kwargs):
        pass

    def info(self, *args, **kwargs):
        pass

    def warning(self, *args, **kwargs):
        pass

    def error(self, *args, **kwargs):
        pass


class FakeScheduler:
    running = False

    def add_job(self, *args, **kwargs):
        return object()

    def start(self):
        self.running = True

    def shutdown(self, wait=True):
        self.running = False


class FakeIllust:
    def __init__(self, illust_id):
        self.id = illust_id


class FakeClient:
    def user_illusts(self, target_id):
        return types.SimpleNamespace(illusts=[FakeIllust(2)])


class DirectClientWrapper:
    def __init__(self, client):
        self.client_api = client

    async def call_pixiv_api(self, func, *args, **kwargs):
        return await asyncio.to_thread(func, *args, **kwargs)


class FakeMessageChain:
    def __init__(self):
        self.chain = []

    def message(self, text):
        self.chain.append(FakePlain(text))


class FakePlain:
    def __init__(self, text):
        self.text = text


class FakeImage:
    def __init__(self, path=None):
        self.path = path


class FakeNode:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


class FakeNodes:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


def load_subscription_module():
    astrbot = types.ModuleType("astrbot")
    astrbot_api = types.ModuleType("astrbot.api")
    astrbot_api.logger = FakeLogger()
    astrbot_core = types.ModuleType("astrbot.core")
    astrbot_core_message = types.ModuleType("astrbot.core.message")
    message_event_result = types.ModuleType(
        "astrbot.core.message.message_event_result"
    )
    message_event_result.MessageChain = FakeMessageChain
    message_components = types.ModuleType("astrbot.api.message_components")
    message_components.Image = FakeImage
    message_components.Node = FakeNode
    message_components.Nodes = FakeNodes
    message_components.Plain = FakePlain

    apscheduler = types.ModuleType("apscheduler")
    apscheduler_schedulers = types.ModuleType("apscheduler.schedulers")
    apscheduler_asyncio = types.ModuleType("apscheduler.schedulers.asyncio")
    apscheduler_asyncio.AsyncIOScheduler = lambda *args, **kwargs: FakeScheduler()

    pixivpy3 = types.ModuleType("pixivpy3")
    pixivpy3.AppPixivAPI = object
    pixivpy3.ByPassSniApi = object
    pixivpy3.PixivError = type("FakePixivError", (Exception,), {})

    module_name = "task_two_subscription.utils.subscription"
    package = types.ModuleType("task_two_subscription")
    package.__path__ = [str(Path(__file__).resolve().parents[1])]
    utils_package = types.ModuleType("task_two_subscription.utils")
    utils_package.__path__ = [str(Path(__file__).resolve().parents[1] / "utils")]

    pixiv_utils = types.ModuleType("task_two_subscription.utils.pixiv_utils")
    pixiv_utils.filter_items = lambda items, tag_label, excluded_tags=None: (items, [])
    pixiv_utils.send_pixiv_image = None

    async def noop_cleanup(message_content):
        return 0

    pixiv_utils.cleanup_pixiv_temp_files = noop_cleanup

    database = types.ModuleType("task_two_subscription.utils.database")
    database.get_all_subscriptions = lambda: []
    database.update_last_notified_id = lambda *args, **kwargs: None

    tag = types.ModuleType("task_two_subscription.utils.tag")
    tag.build_detail_message = lambda illust, is_novel=False: ""

    sys.modules.setdefault("astrbot", astrbot)
    sys.modules["astrbot.api"] = astrbot_api
    sys.modules["astrbot.core"] = astrbot_core
    sys.modules["astrbot.core.message"] = astrbot_core_message
    sys.modules["astrbot.core.message.message_event_result"] = message_event_result
    sys.modules["astrbot.api.message_components"] = message_components
    sys.modules["apscheduler"] = apscheduler
    sys.modules["apscheduler.schedulers"] = apscheduler_schedulers
    sys.modules["apscheduler.schedulers.asyncio"] = apscheduler_asyncio
    sys.modules["pixivpy3"] = pixivpy3
    sys.modules["task_two_subscription"] = package
    sys.modules["task_two_subscription.utils"] = utils_package
    sys.modules["task_two_subscription.utils.pixiv_utils"] = pixiv_utils
    sys.modules["task_two_subscription.utils.database"] = database
    sys.modules["task_two_subscription.utils.tag"] = tag
    sys.modules.pop(module_name, None)

    module_path = Path(__file__).resolve().parents[1] / "utils" / "subscription.py"
    spec = importlib.util.spec_from_file_location(module_name, module_path)
    subscription = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = subscription
    spec.loader.exec_module(subscription)
    # Real durable state must be isolated even though these fixtures reuse IDs.
    from utils.delivery_guard import DeliveryLedger, guarded_send, delivery_status

    subscription._test_delivery_temp = tempfile.TemporaryDirectory()
    weakref.finalize(subscription, subscription._test_delivery_temp.cleanup)
    ledger = DeliveryLedger(Path(subscription._test_delivery_temp.name) / "delivery.db")
    subscription.guarded_send = functools.partial(guarded_send, ledger=ledger)
    subscription.delivery_status = functools.partial(delivery_status, ledger=ledger)
    return subscription


def load_client_module():
    module_name = "task_two_subscription.core.client"
    core_package = types.ModuleType("task_two_subscription.core")
    core_package.__path__ = [str(Path(__file__).resolve().parents[1] / "core")]
    sys.modules["task_two_subscription.core"] = core_package
    sys.modules.pop(module_name, None)
    module_path = Path(__file__).resolve().parents[1] / "core" / "client.py"
    spec = importlib.util.spec_from_file_location(module_name, module_path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


class SubscriptionDeliveryTest(unittest.IsolatedAsyncioTestCase):
    async def test_shared_artist_fetch_preserves_independent_group_cursors(self):
        subscription = load_subscription_module()
        calls, attempts, updates = [], [], []
        cursors = {"failed": 1, "healthy": 2}
        fail_delivery = True

        class Client:
            def user_illusts(self, target_id):
                calls.append(target_id)
                return types.SimpleNamespace(
                    illusts=[FakeIllust(4), FakeIllust(3), FakeIllust(2)]
                )

        def subscriptions():
            return [types.SimpleNamespace(
                sub_type="artist", target_id="123", target_name="artist",
                chat_id=chat_id, last_notified_illust_id=cursor,
            ) for chat_id, cursor in cursors.items()]

        def save_cursor(chat_id, sub_type, target_id, illust_id):
            cursors[chat_id] = illust_id
            updates.append((chat_id, illust_id))

        async def send(sub, illust):
            attempts.append((sub.chat_id, illust.id))
            return not (sub.chat_id == "failed" and fail_delivery)

        service = object.__new__(subscription.SubscriptionService)
        service.client = Client()
        service.client_wrapper = DirectClientWrapper(service.client)
        service.client_wrapper.authenticate = AsyncMock(return_value=True)
        service.pixiv_config = types.SimpleNamespace(automatic_push_excluded_tags=[])
        service.send_update = send
        with patch.object(subscription, "get_all_subscriptions", subscriptions), \
             patch.object(subscription, "update_last_notified_id", save_cursor), \
             patch.object(subscription.asyncio, "sleep", new=AsyncMock()):
            await service.check_subscriptions()
            self.assertEqual(calls, ["123"])
            self.assertEqual(attempts, [("failed", 2), ("healthy", 3), ("healthy", 4)])
            self.assertEqual(updates, [("healthy", 3), ("healthy", 4)])
            self.assertEqual(cursors, {"failed": 1, "healthy": 4})
            fail_delivery = False
            await service.check_subscriptions()
        self.assertEqual(calls, ["123", "123"])
        self.assertEqual(attempts[3:], [("failed", 2), ("failed", 3), ("failed", 4)])
        self.assertEqual(cursors, {"failed": 4, "healthy": 4})

    async def test_group_exception_does_not_block_other_groups_or_artists(self):
        subscription = load_subscription_module()
        calls, attempts, updates = [], [], []

        class Client:
            def user_illusts(self, target_id):
                calls.append(target_id)
                if target_id == "unavailable":
                    raise RuntimeError("lookup failed")
                return types.SimpleNamespace(illusts=[FakeIllust(2)])

        subs = [types.SimpleNamespace(
            sub_type=sub_type, target_id=artist, target_name=artist,
            chat_id=chat_id, last_notified_illust_id=1,
        ) for chat_id, sub_type, artist in (
            ("a", "artist", "unavailable"),
            ("b", "artist", "unavailable"),
            ("broken", "artist", "123"),
            ("healthy", "artist", "123"),
            ("other", "artist", "456"),
            ("unsupported", "other", "123"),
        )]

        async def send(sub, illust):
            attempts.append(sub.chat_id)
            if sub.chat_id == "broken":
                raise RuntimeError("group failure")
            return True

        service = object.__new__(subscription.SubscriptionService)
        service.client = Client()
        service.client_wrapper = DirectClientWrapper(service.client)
        service.client_wrapper.authenticate = AsyncMock(return_value=True)
        service.pixiv_config = types.SimpleNamespace(automatic_push_excluded_tags=[])
        service.send_update = send
        with patch.object(subscription, "get_all_subscriptions", return_value=subs), \
             patch.object(subscription, "update_last_notified_id",
                          side_effect=lambda *args: updates.append((args[0], args[-1]))), \
             patch.object(subscription.asyncio, "sleep", new=AsyncMock()):
            await service.check_subscriptions()
        self.assertEqual(calls, ["unavailable", "123", "456"])
        self.assertEqual(attempts, ["broken", "healthy", "other"])
        self.assertEqual(updates, [("healthy", 2), ("other", 2)])

    async def test_artist_lookup_retries_ssl_eof_before_advancing_cursor(self):
        subscription = load_subscription_module()
        client_module = load_client_module()
        calls = []
        updated_illust_ids = []

        class FlakyClient:
            def user_illusts(self, target_id):
                calls.append(target_id)
                if len(calls) == 1:
                    raise client_module.PixivError(
                        "SSLEOFError: UNEXPECTED_EOF_WHILE_READING"
                    )
                return types.SimpleNamespace(illusts=[FakeIllust(2)])

        client = FlakyClient()
        wrapper = object.__new__(client_module.PixivClientWrapper)
        wrapper.client_api = client
        wrapper.pixiv_config = types.SimpleNamespace(
            pixiv_api_max_concurrent_requests=1,
            pixiv_api_retry_count=2,
            pixiv_api_retry_base_delay=0,
        )
        service = object.__new__(subscription.SubscriptionService)
        service.client = client
        service.client_wrapper = wrapper
        service.pixiv_config = types.SimpleNamespace(automatic_push_excluded_tags=[])
        sub = types.SimpleNamespace(
            target_id="123",
            target_name="artist",
            last_notified_illust_id=1,
            chat_id="456",
            sub_type="artist",
        )

        original_filter_items = subscription.filter_items
        original_update_last_notified_id = subscription.update_last_notified_id
        try:
            subscription.filter_items = lambda *args, **kwargs: ([], [])
            subscription.update_last_notified_id = (
                lambda chat_id, sub_type, target_id, illust_id: updated_illust_ids.append(
                    illust_id
                )
            )
            await service.check_artist_updates(sub)
        finally:
            subscription.filter_items = original_filter_items
            subscription.update_last_notified_id = original_update_last_notified_id

        self.assertEqual(calls, ["123", "123"])
        self.assertEqual(updated_illust_ids, [2])

    async def test_artist_lookup_exhausts_retries_without_advancing_cursor(self):
        subscription = load_subscription_module()
        client_module = load_client_module()
        calls = []
        updated_illust_ids = []

        class FailingClient:
            def user_illusts(self, target_id):
                calls.append(target_id)
                raise client_module.PixivError(
                    "SSLEOFError: UNEXPECTED_EOF_WHILE_READING"
                )

        client = FailingClient()
        wrapper = object.__new__(client_module.PixivClientWrapper)
        wrapper.client_api = client
        wrapper.pixiv_config = types.SimpleNamespace(
            pixiv_api_max_concurrent_requests=1,
            pixiv_api_retry_count=2,
            pixiv_api_retry_base_delay=0,
        )
        service = object.__new__(subscription.SubscriptionService)
        service.client = client
        service.client_wrapper = wrapper
        service.pixiv_config = types.SimpleNamespace(automatic_push_excluded_tags=[])
        sub = types.SimpleNamespace(
            target_id="123",
            target_name="artist",
            last_notified_illust_id=1,
            chat_id="456",
            sub_type="artist",
        )

        original_update_last_notified_id = subscription.update_last_notified_id
        try:
            subscription.update_last_notified_id = (
                lambda *args: updated_illust_ids.append(args[-1])
            )
            with self.assertRaises(client_module.PixivError):
                await service.check_artist_updates(sub)
        finally:
            subscription.update_last_notified_id = original_update_last_notified_id

        self.assertEqual(calls, ["123", "123", "123"])
        self.assertEqual(updated_illust_ids, [])

    async def test_send_update_requests_atomic_multi_page_delivery(self):
        subscription = load_subscription_module()
        captured_kwargs = {}

        async def fake_send_pixiv_image(*args, **kwargs):
            captured_kwargs.update(kwargs)
            yield FakeMessageChain()

        class FakeContext:
            async def send_message(self, session_id, message):
                pass

        original_send_pixiv_image = subscription.send_pixiv_image
        subscription.send_pixiv_image = fake_send_pixiv_image
        try:
            service = object.__new__(subscription.SubscriptionService)
            service.client = object()
            service.context = FakeContext()
            service.pixiv_config = types.SimpleNamespace(
                show_details=True, subscription_force_forward=False
            )
            sub = types.SimpleNamespace(
                session_id="session", sub_type="artist", target_name="artist"
            )

            await service.send_update(sub, FakeIllust(2))
        finally:
            subscription.send_pixiv_image = original_send_pixiv_image

        self.assertTrue(captured_kwargs["send_all_pages"])

    async def test_artist_updates_pass_automatic_exclusions_to_filtering(self):
        subscription = load_subscription_module()

        captured_excluded_tags = None
        updated_illust_ids = []

        def fake_filter_items(items, tag_label, excluded_tags=None):
            nonlocal captured_excluded_tags
            captured_excluded_tags = excluded_tags
            return [], []

        original_filter_items = subscription.filter_items
        original_update_last_notified_id = subscription.update_last_notified_id
        subscription.filter_items = fake_filter_items
        subscription.update_last_notified_id = (
            lambda chat_id, sub_type, target_id, illust_id: updated_illust_ids.append(
                illust_id
            )
        )

        try:
            service = object.__new__(subscription.SubscriptionService)
            service.client = FakeClient()
            service.client_wrapper = DirectClientWrapper(service.client)
            service.pixiv_config = types.SimpleNamespace(
                automatic_push_excluded_tags=["ntr", "悪堕ち"]
            )
            sub = types.SimpleNamespace(
                target_id="123",
                target_name="artist",
                last_notified_illust_id=1,
                chat_id="456",
                sub_type="artist",
            )

            await service.check_artist_updates(sub)
        finally:
            subscription.filter_items = original_filter_items
            subscription.update_last_notified_id = original_update_last_notified_id

        self.assertEqual(captured_excluded_tags, ["ntr", "悪堕ち"])
        self.assertEqual(updated_illust_ids, [2])

    async def test_artist_update_send_failure_keeps_notification_cursor(self):
        subscription = load_subscription_module()
        updated_illust_ids = []

        async def failed_send_update(sub, illust):
            return False

        original_filter_items = subscription.filter_items
        original_update_last_notified_id = subscription.update_last_notified_id
        try:
            subscription.filter_items = lambda *args, **kwargs: ([FakeIllust(2)], [])
            subscription.update_last_notified_id = (
                lambda chat_id, sub_type, target_id, illust_id: updated_illust_ids.append(
                    illust_id
                )
            )

            service = object.__new__(subscription.SubscriptionService)
            service.client = FakeClient()
            service.client_wrapper = DirectClientWrapper(service.client)
            service.send_update = failed_send_update
            service.pixiv_config = types.SimpleNamespace(automatic_push_excluded_tags=[])
            sub = types.SimpleNamespace(
                target_id="123",
                target_name="artist",
                last_notified_illust_id=1,
                chat_id="456",
                sub_type="artist",
            )

            await service.check_artist_updates(sub)
        finally:
            subscription.filter_items = original_filter_items
            subscription.update_last_notified_id = original_update_last_notified_id

        self.assertEqual(updated_illust_ids, [])

    async def test_artist_update_plain_atomic_failure_is_silent_and_retried(self):
        subscription = load_subscription_module()
        sent_messages = []
        send_attempts = []
        updated_illust_ids = []

        async def second_page_failure_chain(*args, **kwargs):
            send_attempts.append(args[2].id)
            failure = FakeMessageChain()
            failure.chain = [FakePlain("page 2 delivery failed")]
            yield failure

        class FakeContext:
            async def send_message(self, session_id, message):
                sent_messages.append((session_id, message))

        original_filter_items = subscription.filter_items
        original_send_pixiv_image = subscription.send_pixiv_image
        original_update_last_notified_id = subscription.update_last_notified_id
        try:
            subscription.filter_items = lambda *args, **kwargs: ([FakeIllust(2)], [])
            subscription.send_pixiv_image = second_page_failure_chain
            subscription.update_last_notified_id = (
                lambda chat_id, sub_type, target_id, illust_id: updated_illust_ids.append(
                    illust_id
                )
            )

            service = object.__new__(subscription.SubscriptionService)
            service.client = FakeClient()
            service.client_wrapper = DirectClientWrapper(service.client)
            service.context = FakeContext()
            service.pixiv_config = types.SimpleNamespace(
                automatic_push_excluded_tags=[],
                show_details=True,
                subscription_force_forward=False,
            )
            sub = types.SimpleNamespace(
                target_id="123",
                target_name="artist",
                last_notified_illust_id=1,
                chat_id="456",
                session_id="session",
                sub_type="artist",
            )

            await service.check_artist_updates(sub)
            await service.check_artist_updates(sub)
        finally:
            subscription.filter_items = original_filter_items
            subscription.send_pixiv_image = original_send_pixiv_image
            subscription.update_last_notified_id = original_update_last_notified_id

        self.assertEqual(updated_illust_ids, [])
        self.assertEqual(send_attempts, [2, 2])
        self.assertEqual(sent_messages, [])

    async def _run_subscription_cleanup_case(self, *, force_forward, send_raises):
        subscription = load_subscription_module()
        temporary = tempfile.TemporaryDirectory(prefix="pixiv-subscription-test-")
        self.addCleanup(temporary.cleanup)
        temp_dir = Path(temporary.name)
        paths = [
            temp_dir / f"pixiv_subscription_{force_forward}_{send_raises}_{index}.jpg"
            for index in range(2)
        ]
        for index, path in enumerate(paths):
            path.write_bytes(f"image-{index}".encode())

        atomic_chain = FakeMessageChain()
        atomic_chain.chain = [
            FakeImage(path=str(paths[0])),
            FakeImage(path=str(paths[1])),
            FakePlain("details"),
        ]

        async def atomic_multi_page_delivery(*args, **kwargs):
            yield atomic_chain

        async def cleanup_message_files(message_content):
            removed = 0
            for component in message_content.chain:
                path = getattr(component, "path", None)
                if path and Path(path).exists():
                    Path(path).unlink()
                    removed += 1
            return removed

        class FakeContext:
            def get_platform_inst(self, platform_id):
                return types.SimpleNamespace(meta=lambda: types.SimpleNamespace(name="aiocqhttp"))

            async def send_message(self, session_id, message):
                if send_raises:
                    raise RuntimeError("send failed")

        original_send_pixiv_image = subscription.send_pixiv_image
        had_cleanup = hasattr(subscription, "cleanup_pixiv_temp_files")
        original_cleanup = getattr(subscription, "cleanup_pixiv_temp_files", None)
        subscription.send_pixiv_image = atomic_multi_page_delivery
        subscription.cleanup_pixiv_temp_files = cleanup_message_files
        try:
            service = object.__new__(subscription.SubscriptionService)
            service.client = object()
            service.context = FakeContext()
            service.pixiv_config = types.SimpleNamespace(
                show_details=True,
                subscription_force_forward=force_forward,
            )
            sub = types.SimpleNamespace(
                session_id="session", sub_type="artist", target_name="artist"
            )

            image_sent = await service.send_update(sub, FakeIllust(2))
            self.assertEqual(image_sent, not send_raises)
            self.assertTrue(all(not path.exists() for path in paths))
        finally:
            subscription.send_pixiv_image = original_send_pixiv_image
            if had_cleanup:
                subscription.cleanup_pixiv_temp_files = original_cleanup
            else:
                del subscription.cleanup_pixiv_temp_files
            for path in paths:
                path.unlink(missing_ok=True)

    async def test_subscription_normal_send_cleans_atomic_chain_files(self):
        await self._run_subscription_cleanup_case(
            force_forward=False,
            send_raises=False,
        )

    async def test_subscription_force_forward_cleans_original_atomic_chain_files(self):
        await self._run_subscription_cleanup_case(
            force_forward=True,
            send_raises=False,
        )

    async def test_subscription_send_exception_cleans_atomic_chain_files(self):
        await self._run_subscription_cleanup_case(
            force_forward=False,
            send_raises=True,
        )

    async def test_subscription_force_forward_wraps_atomic_chain_in_one_node(self):
        subscription = load_subscription_module()
        sent_messages = []
        atomic_chain = FakeMessageChain()
        atomic_chain.chain = [FakeImage(), FakeImage(), FakePlain("details")]

        async def atomic_multi_page_delivery(*args, **kwargs):
            yield atomic_chain

        class FakeContext:
            def get_platform_inst(self, platform_id):
                return types.SimpleNamespace(meta=lambda: types.SimpleNamespace(name="aiocqhttp"))

            async def send_message(self, session_id, message):
                sent_messages.append((session_id, message))

        original_send_pixiv_image = subscription.send_pixiv_image
        subscription.send_pixiv_image = atomic_multi_page_delivery
        try:
            service = object.__new__(subscription.SubscriptionService)
            service.client = object()
            service.context = FakeContext()
            service.pixiv_config = types.SimpleNamespace(
                show_details=True, subscription_force_forward=True
            )
            sub = types.SimpleNamespace(
                session_id="session", sub_type="artist", target_name="artist"
            )

            image_sent = await service.send_update(sub, FakeIllust(2))
        finally:
            subscription.send_pixiv_image = original_send_pixiv_image

        self.assertTrue(image_sent)
        self.assertEqual(len(sent_messages), 1)
        self.assertEqual(sent_messages[0][0], "session")
        forwarded_chain = sent_messages[0][1]
        self.assertIsInstance(forwarded_chain, FakeMessageChain)
        self.assertEqual(len(forwarded_chain.chain), 1)
        self.assertIsInstance(forwarded_chain.chain[0], FakeNodes)
        nodes = forwarded_chain.chain[0].kwargs["nodes"]
        self.assertEqual(len(nodes), 1)
        self.assertIsInstance(nodes[0], FakeNode)
        self.assertEqual(nodes[0].kwargs["content"], atomic_chain.chain)


if __name__ == "__main__":
    unittest.main()
