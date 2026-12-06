"""Real-core offline probes. Run separately so unit-test import stubs cannot leak."""
import asyncio
import base64
import importlib
import json
import os
from pathlib import Path
import socket
import sys
import types
from unittest.mock import AsyncMock, patch
from contextlib import ExitStack
from datetime import datetime, timezone
import tempfile


def deny_network(*args, **kwargs):
    raise AssertionError("network is forbidden in compatibility probes")


socket.socket.connect = deny_network
socket.create_connection = deny_network
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, os.environ["ASTRBOT_TEST_ROOT"])
package = types.ModuleType("pixiv_compat_probe")
package.__path__ = [str(ROOT)]
sys.modules[package.__name__] = package
plugin = importlib.import_module(package.__name__ + ".main")
import astrbot
assert Path(astrbot.__file__).resolve().is_relative_to(Path(os.environ["ASTRBOT_TEST_ROOT"]).resolve())
from astrbot.api.message_components import Image, Node, Nodes, Plain
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.message_session import MessageSesion
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform import Platform
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import AiocqhttpMessageEvent
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import AiocqhttpAdapter
from astrbot.core.platform.sources.qqofficial.qqofficial_platform_adapter import QQOfficialPlatformAdapter
from astrbot.core.platform.sources.qqofficial.qqofficial_message_event import QQOfficialMessageEvent
from astrbot.core.platform.sources.qqofficial_webhook.qo_webhook_adapter import QQOfficialWebhookPlatformAdapter
from astrbot.core.star.context import Context
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.provider.func_tool_manager import FunctionToolManager
from astrbot.core.star.star_handler import star_handlers_registry


report = {"core_root": os.environ["ASTRBOT_TEST_ROOT"], "core_file": astrbot.__file__, "core_version": astrbot.__version__, "checks": {}, "core_gaps": {}}
png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a3S8AAAAASUVORK5CYII=")


def qq_adapter(cls, cached=True):
    adapter = object.__new__(cls)
    adapter._session_last_message_id = {}
    adapter._session_scene = {"syntheticgroup": "group"} if cached else {}
    adapter._allow_group_proactive_send = True
    adapter.use_markdown_default = True
    name = "qq_official_webhook" if cls is QQOfficialWebhookPlatformAdapter else "qq_official"
    adapter.meta = lambda: types.SimpleNamespace(id="syntheticqq", name=name)
    adapter.client = types.SimpleNamespace(api=types.SimpleNamespace(
        post_group_message=AsyncMock(return_value={"id": "synthetic-receipt"}),
        post_message=AsyncMock(return_value={"id": "synthetic-receipt"}),
    ))
    return adapter


async def probe_subscription_cursor(cls, label):
    import peewee

    sub_module = importlib.import_module(package.__name__ + ".utils.subscription")
    database = importlib.import_module(package.__name__ + ".utils.database")
    guard = importlib.import_module(package.__name__ + ".utils.delivery_guard")
    artist = "synthetic-artist"
    session = "syntheticqq:GroupMessage:syntheticgroup"
    adapter = qq_adapter(cls, cached=False)
    context = object.__new__(Context)
    context.platform_manager = types.SimpleNamespace(platform_insts=[adapter])
    context.get_config = lambda **kwargs: {}
    config = types.SimpleNamespace(
        subscription_force_forward=False, show_details=False, automatic_push_excluded_tags=[],
    )
    client = types.SimpleNamespace(client_api=object(), authenticate=AsyncMock(return_value=True))
    service = sub_module.SubscriptionService(client, config, context)
    work = types.SimpleNamespace(id=2)

    async def prepare(client_api, event, *args, **kwargs):
        yield event.chain_result([Image.fromBytes(png)])

    with tempfile.TemporaryDirectory() as directory:
        ledger = guard.DeliveryLedger(Path(directory) / "ledger.db")
        db = peewee.SqliteDatabase(str(Path(directory) / "subscription.db"))
        with db.bind_ctx([database.Subscription]), db.connection_context(), ExitStack() as stack:
            db.create_tables([database.Subscription])
            stack.enter_context(patch.object(guard, "get_delivery_ledger", return_value=ledger))
            stack.enter_context(patch.object(sub_module, "send_pixiv_image", prepare))
            stack.enter_context(patch.object(sub_module, "filter_items", return_value=([work], [])))
            stack.enter_context(patch.object(sub_module, "build_detail_message", return_value="synthetic"))
            stack.enter_context(patch.object(Platform, "send_by_session", AsyncMock()))
            stack.enter_context(patch.object(QQOfficialMessageEvent, "upload_group_and_c2c_image", AsyncMock(return_value={"file_info": "synthetic"})))
            sub = database.Subscription.create(chat_id="syntheticgroup", session_id=session,
                sub_type="artist", target_id=artist, target_name=artist, last_notified_illust_id=1)
            for case in ("cold", "nodes"):
                if case == "nodes":
                    adapter._session_scene["syntheticgroup"] = "group"
                    config.subscription_force_forward = True
                await service.check_artist_updates(sub, [work])
                assert adapter.client.api.post_group_message.await_count == 0
                assert adapter.client.api.post_message.await_count == 0
                assert database.Subscription.get().last_notified_illust_id == 1, f"{label} {case}: cursor advanced without SDK acceptance"
                row = ledger.status(session, [work.id]).get(work.id)
                assert not row or row["state"] != "sent"
                report["checks"][label + "_" + case + "_subscription_cursor_unchanged"] = True


async def probe_napcat_subscription_recovery():
    import peewee

    sub_module = importlib.import_module(package.__name__ + ".utils.subscription")
    database = importlib.import_module(package.__name__ + ".utils.database")
    guard = importlib.import_module(package.__name__ + ".utils.delivery_guard")
    context = object.__new__(Context)
    context.platform_manager = types.SimpleNamespace(platform_insts=[])
    context.get_config = lambda **kwargs: {}
    adapter = object.__new__(AiocqhttpAdapter)
    adapter.meta = lambda: types.SimpleNamespace(id="syntheticnapcat", name="aiocqhttp")
    adapter.bot = types.SimpleNamespace(
        send_group_msg=AsyncMock(return_value={"message_id": 10}),
        call_action=AsyncMock(return_value={"message_id": 11}),
    )
    config = types.SimpleNamespace(
        subscription_force_forward=False, show_details=False, automatic_push_excluded_tags=[],
    )
    client = types.SimpleNamespace(client_api=object(), authenticate=AsyncMock(return_value=True))
    session = "syntheticnapcat:GroupMessage:123456"
    prepared, accepted_parts = [], []
    first_part = asyncio.Event()

    async def prepare(client_api, event, work, *args, **kwargs):
        prepared.append(work.id)
        yield event.chain_result([Image.fromBytes(png), Image.fromBytes(png)])

    async def timeout_after_partial_acceptance(**payload):
        images = payload["message"]
        assert [part["type"] for part in images] == ["image", "image"]
        accepted_parts.append(images[0]["type"])
        raise TimeoutError("synthetic SDK timeout after accepting first image")

    async def interrupted(**payload):
        first_part.set()
        await asyncio.Event().wait()

    def works(*ids):
        return [types.SimpleNamespace(id=work_id) for work_id in ids]

    with tempfile.TemporaryDirectory() as directory:
        ledger = guard.DeliveryLedger(Path(directory) / "ledger.db")
        db = peewee.SqliteDatabase(str(Path(directory) / "subscription.db"))
        with db.bind_ctx([database.Subscription]), db.connection_context(), ExitStack() as stack:
            db.create_tables([database.Subscription])
            stack.enter_context(patch.object(guard, "get_delivery_ledger", return_value=ledger))
            stack.enter_context(patch.object(sub_module, "send_pixiv_image", prepare))
            stack.enter_context(patch.object(sub_module, "filter_items", side_effect=lambda items, *args, **kwargs: (items, [])))
            stack.enter_context(patch.object(sub_module, "build_detail_message", return_value="synthetic"))
            stack.enter_context(patch.object(Platform, "send_by_session", AsyncMock()))
            stack.enter_context(patch.object(sub_module.asyncio, "sleep", AsyncMock()))
            sub = database.Subscription.create(chat_id="123456", session_id=session, sub_type="artist",
                target_id="1", target_name="synthetic", last_notified_illust_id=1)
            service = sub_module.SubscriptionService(client, config, context)

            await service.check_artist_updates(sub, works(2))
            assert adapter.bot.send_group_msg.await_count == adapter.bot.call_action.await_count == 0
            assert ledger.status(session, [2])[2]["state"] == "failed"
            assert database.Subscription.get().last_notified_illust_id == 1
            report["checks"]["napcat_no_route_no_sdk_and_no_cursor"] = True

            context.platform_manager.platform_insts = [adapter]
            adapter.bot.send_group_msg.side_effect = timeout_after_partial_acceptance
            await service.check_artist_updates(sub, works(3, 2))
            unknown = ledger.status(session, [2])[2]
            assert unknown["state"] == "unknown" and accepted_parts == ["image"]
            assert database.Subscription.get().last_notified_illust_id == 1 and 3 not in prepared
            report["checks"]["napcat_partial_unknown_stops_current_batch"] = True

            adapter.bot.send_group_msg.side_effect = interrupted
            in_flight = asyncio.create_task(service.check_artist_updates(sub, works(3, 2)))
            try:
                await asyncio.wait_for(first_part.wait(), 5)
                peer = sub_module.SubscriptionService(client, config, context)
                await peer.check_artist_updates(sub, works(3, 2))
                assert adapter.bot.send_group_msg.await_count == 2 and prepared == [2, 2, 3]
                assert database.Subscription.get().last_notified_illust_id == 1
            finally:
                in_flight.cancel()
                await asyncio.gather(in_flight, return_exceptions=True)
            pending = ledger.status(session, [3])[3]
            assert pending["state"] == "pending"
            report["checks"]["napcat_concurrent_attempt_and_interruption_do_not_duplicate"] = True

            config.subscription_force_forward = True
            reloaded = sub_module.SubscriptionService(client, config, context)
            await reloaded.check_artist_updates(sub, works(4, 3, 2))
            assert adapter.bot.send_group_msg.await_count == 2 and prepared == [2, 2, 3, 4]
            assert adapter.bot.call_action.await_count == 1
            forward = adapter.bot.call_action.await_args
            assert forward.args == ("send_group_forward_msg",)
            assert forward.kwargs["group_id"] == "123456"
            assert ledger.status(session, [2, 3]) == {2: unknown, 3: pending}
            assert ledger.status(session, [4])[4]["state"] == "sent"
            assert database.Subscription.get().last_notified_illust_id == 4
            database.update_last_notified_id("123456", "artist", "1", 2)
            assert database.Subscription.get().last_notified_illust_id == 4
            report["checks"]["napcat_reload_preserves_pending_and_unknown_and_forwards_new_work"] = True
            report["checks"]["napcat_subscription_cursor_is_monotonic"] = True


async def probe_qq(cls, label):
    session = MessageSesion("syntheticqq", MessageType.GROUP_MESSAGE, "syntheticgroup")
    adapter = qq_adapter(cls)
    with patch.object(Platform, "send_by_session", AsyncMock()), patch.object(
        QQOfficialMessageEvent, "upload_group_and_c2c_image", AsyncMock(return_value={"file_info": "synthetic"})
    ):
        for kind, chain in (
            ("markdown", MessageChain([Plain("**synthetic**")])),
            ("image", MessageChain([Image.fromBytes(png)])),
            ("two_images", MessageChain([Image.fromBytes(png), Image.fromBytes(png)])),
        ):
            adapter.client.api.post_group_message.reset_mock()
            adapter.client.api.post_message.reset_mock()
            try:
                await adapter.send_by_session(session, chain)
                calls = adapter.client.api.post_group_message.await_args_list
                assert adapter.client.api.post_message.await_count == 0, "group payload sent to guild API"
                assert all(call.kwargs["group_openid"] == session.session_id for call in calls)
                expected = 2 if kind == "two_images" else 1
                if len(calls) != expected:
                    report["core_gaps"][label + "_" + kind] = {"expected_sdk_calls": expected, "actual": len(calls)}
                else:
                    if kind == "markdown":
                        assert calls[0].kwargs["msg_type"] == 2
                        assert calls[0].kwargs["markdown"]["content"] == "**synthetic**"
                    else:
                        assert all(call.kwargs["msg_type"] == 7 for call in calls)
                    report["checks"][label + "_" + kind] = len(calls)
            except (AttributeError, NotImplementedError) as error:
                if isinstance(error, AttributeError) and error.name != "_send_by_session_common":
                    raise
                report["core_gaps"][label + "_" + kind] = type(error).__name__ + ": " + str(error)

        for kind, outgoing in (
            ("missing_scene", MessageChain([Plain("synthetic")])),
            ("nodes", MessageChain([Nodes(nodes=[Node(name="synthetic", content=[Image.fromBytes(png)])])])),
        ):
            adapter = qq_adapter(cls, cached=kind != "missing_scene")
            context = object.__new__(Context)
            context.platform_manager = types.SimpleNamespace(platform_insts=[adapter])
            context.get_config = lambda **kwargs: {}
            try:
                accepted = await context.send_message(str(session), outgoing)
                count = adapter.client.api.post_group_message.await_count
                guild_count = adapter.client.api.post_message.await_count
                assert guild_count == 0, "group payload sent to guild API"
                if accepted is True and count == 0:
                    report["core_gaps"][label + "_" + kind + "_false_success"] = True
                else:
                    report["checks"][label + "_" + kind] = {"context_result": accepted, "sdk_calls": count}
            except NotImplementedError:
                report["core_gaps"][label + "_" + kind] = "proactive sending not implemented"


async def main():
    handlers = [h for h in star_handlers_registry.star_handlers_map.values() if h.handler_module_path == plugin.__name__]
    assert len([h for h in handlers if h.handler_name == "pixiv_quote_phrase"]) == 1
    report["checks"]["plugin_import_handlers"] = len(handlers)
    subscription = importlib.import_module(package.__name__ + ".utils.subscription")
    service = subscription.SubscriptionService(
        types.SimpleNamespace(client_api=object(), authenticate=AsyncMock(return_value=False)),
        types.SimpleNamespace(subscription_check_interval_minutes=10), object(),
    )
    for _ in range(2):
        service.start()
        assert len(service.scheduler.get_jobs()) == 1
        await service.stop()
        assert not service.scheduler.running
    report["checks"]["real_scheduler_start_stop_twice"] = True
    guard = importlib.import_module(package.__name__ + ".utils.delivery_guard")
    with tempfile.TemporaryDirectory() as directory:
        ledger = guard.DeliveryLedger(Path(directory) / "ledger.db")
        started, cancelled = asyncio.Event(), asyncio.Event()

        async def blocked_transport():
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        async def scheduled_check():
            await guard.guarded_send("synthetic:GroupMessage:123", [1], blocked_transport, ledger=ledger)

        service._check_subscriptions = scheduled_check
        service.start()
        service.job.modify(next_run_time=datetime.now(timezone.utc))
        await asyncio.wait_for(started.wait(), 5)
        await service.stop()
        assert cancelled.is_set()
        retry = AsyncMock()
        result = await guard.guarded_send("synthetic:GroupMessage:123", [1], retry, ledger=ledger)
        assert result.status == "blocked" and retry.await_count == 0
    report["checks"]["real_dispatched_job_cancel_preserves_pending"] = True
    llm = importlib.import_module(package.__name__ + ".utils.llm_tool")
    tools = llm.create_pixiv_llm_tools()
    manager = FunctionToolManager()
    manager.func_list.extend(tools)
    calls = []

    async def allowed(name, context, *args, **kwargs):
        calls.append(name)
        return None

    manager._check_tool_permission = allowed
    for native in tools:
        proxy = manager.get_full_tool_set().get_tool(native.name)
        event = types.SimpleNamespace()
        ctx = ContextWrapper(types.SimpleNamespace(event=event, send_to_user=False))
        result = await proxy.call(ctx, query="synthetic")
        assert "不允许" in result, result
        manager._check_tool_permission = AsyncMock(return_value="denied")
        assert await proxy.call(ctx, query="synthetic") == "denied"
        manager._check_tool_permission = allowed
    assert len(calls) == 2
    report["checks"]["two_tools_permission_and_output_guard"] = True
    policy_module = importlib.import_module("astrbot.core.provider.func_tool_manager")
    real_manager = FunctionToolManager()
    policy_event = types.SimpleNamespace(role="admin", is_admin=lambda: False, get_sender_id=lambda: "synthetic", get_extra=lambda key: False)
    policy_owner = types.SimpleNamespace(event=policy_event)
    try:
        from astrbot.core.agent.runtime import AgentPermissions
        policy_owner.permissions = AgentPermissions()
    except ImportError:
        pass
    with ExitStack() as stack:
        if hasattr(policy_module, "legacy_setting"):
            stack.enter_context(patch.object(policy_module, "legacy_setting", AsyncMock(return_value={"_default": {"pixiv_search_illust": "admin"}})))
        else:
            stack.enter_context(patch.object(policy_module.sp, "global_get", AsyncMock(return_value={"_default": {"pixiv_search_illust": "admin"}})))
        denial = await real_manager._check_tool_permission("pixiv_search_illust", ContextWrapper(policy_owner))
        assert denial and "denied" in denial.lower(), denial
    report["checks"]["core_permission_denies_nonadmin_input"] = True

    bot = types.SimpleNamespace(send_group_msg=AsyncMock(return_value={"message_id": 1}), call_action=AsyncMock(return_value={"message_id": 2}))
    for chain in (MessageChain([Plain("synthetic")]), MessageChain([Image.fromBytes(png)])):
        await AiocqhttpMessageEvent.send_message(bot, chain, is_group=True, session_id="123456")
    assert bot.send_group_msg.await_count == 2
    assert bot.send_group_msg.await_args_list[0].kwargs["message"][0]["type"] == "text"
    assert bot.send_group_msg.await_args_list[1].kwargs["message"][0]["type"] == "image"
    report["checks"]["napcat_plain_image"] = 2
    await probe_qq(QQOfficialPlatformAdapter, "qqofficial")
    await probe_qq(QQOfficialWebhookPlatformAdapter, "qqwebhook")
    await probe_subscription_cursor(QQOfficialPlatformAdapter, "qqofficial")
    await probe_subscription_cursor(QQOfficialWebhookPlatformAdapter, "qqwebhook")
    await probe_napcat_subscription_recovery()
    print("PIXIV_CORE_PROBE=" + json.dumps(report, ensure_ascii=True, sort_keys=True))


asyncio.run(main())
