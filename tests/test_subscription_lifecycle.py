import asyncio
import types
import unittest
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

from tests.test_subscription_delivery import load_subscription_module


class SubscriptionLifecycleTest(unittest.IsolatedAsyncioTestCase):
    async def test_stop_during_send_leaves_durable_pending_and_blocks_replay(self):
        from utils.delivery_guard import DeliveryLedger, guarded_send

        module = load_subscription_module()
        started = asyncio.Event()
        transport = AsyncMock()

        async def sending():
            started.set()
            await asyncio.Event().wait()

        with tempfile.TemporaryDirectory() as directory:
            ledger = DeliveryLedger(Path(directory) / "ledger.db")
            service = module.SubscriptionService(types.SimpleNamespace(client_api=object()), types.SimpleNamespace(subscription_check_interval_minutes=10), object())

            async def check():
                await guarded_send("qq:GroupMessage:synthetic", [1], sending, ledger=ledger)

            service._check_subscriptions = check
            service.start()
            task = asyncio.create_task(service.check_subscriptions())
            await asyncio.wait_for(started.wait(), 2)
            await service.stop()
            self.assertTrue(task.done())
            self.assertEqual(ledger.status("qq:GroupMessage:synthetic", [1])[1]["state"], "pending")
            result = await guarded_send("qq:GroupMessage:synthetic", [1], transport, ledger=DeliveryLedger(ledger.path))
            self.assertEqual(result.status, "blocked")
            transport.assert_not_awaited()

    async def test_unsupported_forward_preserves_privacy_and_cursor(self):
        module = load_subscription_module()
        for name in ("qq_official", "qq_official_webhook", "unknown"):
            context = types.SimpleNamespace(
                get_platform_inst=lambda _: types.SimpleNamespace(meta=lambda: types.SimpleNamespace(name=name)),
                send_message=AsyncMock(),
            )
            service = module.SubscriptionService(types.SimpleNamespace(client_api=object()), types.SimpleNamespace(subscription_force_forward=True), context)
            with patch.object(module, "guarded_send", AsyncMock()) as send:
                self.assertFalse(await service.send_update(types.SimpleNamespace(session_id="qq:GroupMessage:g"), types.SimpleNamespace(id=1)))
                send.assert_not_awaited()
                context.send_message.assert_not_awaited()

    async def test_stop_cancels_and_waits_for_inflight_authentication(self):
        module = load_subscription_module()
        started, cancelled = asyncio.Event(), asyncio.Event()

        async def authenticate():
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                cancelled.set()

        wrapper = types.SimpleNamespace(client_api=object(), authenticate=authenticate)
        service = module.SubscriptionService(wrapper, types.SimpleNamespace(subscription_check_interval_minutes=10), object())
        service.start()
        task = asyncio.create_task(service.check_subscriptions())
        await asyncio.wait_for(started.wait(), 2)
        await service.stop()
        self.assertTrue(task.done())
        self.assertTrue(cancelled.is_set())
        self.assertFalse(service.scheduler.running)
        await service.stop()
        wrapper.authenticate = AsyncMock(return_value=True)
        await service.check_subscriptions()
        wrapper.authenticate.assert_not_awaited()

    async def test_start_after_stop_reenables_scheduling(self):
        module = load_subscription_module()
        wrapper = types.SimpleNamespace(client_api=object(), authenticate=AsyncMock(return_value=False))
        service = module.SubscriptionService(wrapper, types.SimpleNamespace(subscription_check_interval_minutes=10), object())
        service.start()
        await service.stop()
        service.start()
        await service.check_subscriptions()
        wrapper.authenticate.assert_awaited_once()
        await service.stop()
