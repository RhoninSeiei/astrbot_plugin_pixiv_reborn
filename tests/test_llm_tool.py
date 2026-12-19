import asyncio
import sys
import types
import unittest
import tempfile
import os
from pathlib import Path


WORKTREE_ROOT = Path(__file__).resolve().parents[1]
PROJECT_ROOT = (
    WORKTREE_ROOT.parent.parent.parent
    if WORKTREE_ROOT.parent.name == ".worktrees"
    else WORKTREE_ROOT.parent
)
CONTAINER_ASTRBOT_ROOT = Path("/AstrBot")
ASTRBOT_ROOT = (
    CONTAINER_ASTRBOT_ROOT
    if (CONTAINER_ASTRBOT_ROOT / "astrbot").is_dir()
    else PROJECT_ROOT / "AstrBot"
)
ASTRBOT_ROOT = Path(os.environ.get("ASTRBOT_TEST_ROOT", str(ASTRBOT_ROOT)))
if str(ASTRBOT_ROOT) not in sys.path:
    sys.path.insert(0, str(ASTRBOT_ROOT))


fpdf_module = types.ModuleType("fpdf")
fpdf_module.FPDF = object
sys.modules.setdefault("fpdf", fpdf_module)


UTILS_MODULES_TO_RELOAD = (
    "utils.llm_tool",
    "utils.tag",
    "utils.pixiv_utils",
    "utils.random_empty_retry",
)
ASTRBOT_TEST_STUB_MODULES = (
    "deprecated",
    "jsonschema",
    "mcp",
    "mcp.types",
)


def clear_module_attrs(module_names):
    utils_module = sys.modules.get("utils")
    if utils_module is None:
        return
    for module_name in module_names:
        _, _, attr_name = module_name.partition(".")
        if attr_name and hasattr(utils_module, attr_name):
            delattr(utils_module, attr_name)


def restore_utils_attrs(module_names):
    utils_module = sys.modules.get("utils")
    if utils_module is None:
        return
    for module_name in module_names:
        _, _, attr_name = module_name.partition(".")
        if not attr_name:
            continue
        if module_name in sys.modules:
            setattr(utils_module, attr_name, sys.modules[module_name])
        elif hasattr(utils_module, attr_name):
            delattr(utils_module, attr_name)


def install_astrbot_import_stubs():
    astrbot_module = types.ModuleType("astrbot")
    astrbot_module.__path__ = [str(ASTRBOT_ROOT / "astrbot")]
    core_module = types.ModuleType("astrbot.core")
    core_module.__path__ = [str(ASTRBOT_ROOT / "astrbot" / "core")]
    agent_module = types.ModuleType("astrbot.core.agent")
    agent_module.__path__ = [str(ASTRBOT_ROOT / "astrbot" / "core" / "agent")]
    message_module = types.ModuleType("astrbot.core.message")
    message_module.__path__ = [str(ASTRBOT_ROOT / "astrbot" / "core" / "message")]
    api_module = types.ModuleType("astrbot.api")
    api_module.logger = types.SimpleNamespace()
    agent_context_module = types.ModuleType("astrbot.core.astr_agent_context")
    agent_context_module.AstrAgentContext = object
    message_result_module = types.ModuleType(
        "astrbot.core.message.message_event_result"
    )
    message_result_module.MessageEventResult = type("MessageEventResult", (), {})
    jsonschema_module = types.ModuleType("jsonschema")
    jsonschema_module.validate = lambda *args, **kwargs: None
    jsonschema_module.Draft202012Validator = types.SimpleNamespace(META_SCHEMA={})
    deprecated_module = types.ModuleType("deprecated")
    deprecated_module.deprecated = lambda **kwargs: lambda func: func
    mcp_module = types.ModuleType("mcp")
    mcp_types_module = types.ModuleType("mcp.types")
    mcp_types_module.CallToolResult = type("CallToolResult", (), {})
    mcp_module.types = mcp_types_module

    sys.modules.update(
        {
            "astrbot": astrbot_module,
            "astrbot.core": core_module,
            "astrbot.core.agent": agent_module,
            "astrbot.core.message": message_module,
            "astrbot.api": api_module,
            "astrbot.core.astr_agent_context": agent_context_module,
            "astrbot.core.message.message_event_result": message_result_module,
            "deprecated": deprecated_module,
            "jsonschema": jsonschema_module,
            "mcp": mcp_module,
            "mcp.types": mcp_types_module,
        }
    )


def install_pixiv_utils_stub():
    from unittest.mock import AsyncMock

    pixiv_utils_module = types.ModuleType("utils.pixiv_utils")
    pixiv_utils_module.cleanup_pixiv_temp_files = AsyncMock()

    async def send_pixiv_image(*args, **kwargs):
        return None

    pixiv_utils_module.send_pixiv_image = send_pixiv_image
    pixiv_utils_module.generate_safe_filename = lambda title, default_name: title
    sys.modules["utils.pixiv_utils"] = pixiv_utils_module


def load_v4273_runtime():
    from astrbot.core.agent.run_context import ContextWrapper
    try:
        from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor
    except ModuleNotFoundError as error:
        if error.name != "astrbot.core.astr_agent_tool_exec":
            raise
        from astrbot.core.astr_agent_runtime.tool_executor import FunctionToolExecutor
    from astrbot.core.provider.func_tool_manager import (
        FunctionToolManager,
        _PermissionGuardedTool,
    )

    return types.SimpleNamespace(
        ContextWrapper=ContextWrapper,
        FunctionToolExecutor=FunctionToolExecutor,
        FunctionToolManager=FunctionToolManager,
        PermissionGuardedTool=_PermissionGuardedTool,
    )


def is_astrbot_module(name):
    return name == "astrbot" or name.startswith("astrbot.")


class FakeLogger:
    def __init__(self):
        self.info_messages = []

    def debug(self, *args, **kwargs):
        pass

    def info(self, *args, **kwargs):
        self.info_messages.append(" ".join(str(arg) for arg in args))

    def warning(self, *args, **kwargs):
        pass

    def error(self, *args, **kwargs):
        pass


class FakePixivConfig:
    r18_mode = "过滤 R18"
    filter_r18g_only = False
    ai_filter_mode = "显示 AI 作品"
    ai_detection_mode = "field_or_tag"
    single_response_mode = False
    forward_threshold = False
    show_details = False


class FakeClientWrapper:
    def __init__(self):
        self.calls = []

    async def authenticate(self):
        return True

    async def call_pixiv_api(self, func, *args, **kwargs):
        self.calls.append((getattr(func, "__name__", repr(func)), args, kwargs))
        return func(*args, **kwargs)


class FakeUser:
    name = "artist"


class FakeIllust:
    def __init__(self, illust_id):
        self.id = illust_id
        self.title = f"title-{illust_id}"
        self.user = FakeUser()
        self.tags = []
        self.type = "illust"
        self.x_restrict = 0
        self.illust_ai_type = 0
        self.total_bookmarks = 1000 - illust_id
        self.total_view = 10000 + illust_id
        self.total_like = 500 + illust_id


class FakeSearchResult:
    def __init__(self, illusts, next_url=None):
        self.illusts = illusts
        self.next_url = next_url


class FakePixivClient:
    def __init__(self):
        self.calls = []

    def search_illust(self, word, **kwargs):
        self.calls.append((word, kwargs))
        if word == "Atlanta(艦隊これくしょん)":
            return FakeSearchResult([FakeIllust(1), FakeIllust(2), FakeIllust(3)])
        return FakeSearchResult([])

    def parse_qs(self, next_url):
        return {}


class AcceptedSendTimeout(Exception):
    retcode = 1200
    message = (
        'Timeout: NTEvent serviceAndMethod:NodeIKernelMsgService/sendMsg '
        'EventRet:\n{"result": 0, "errMsg": ""}'
    )
    wording = message
    status = "failed"


class FakeEvent:
    def __init__(
        self,
        group_id=None,
        fail_send=False,
        fail_send_for=None,
        accept_timeout_for=None,
    ):
        self.sent = []
        self.group_id = group_id
        self.unified_msg_origin = f"test:GroupMessage:{group_id}" if group_id else "test:FriendMessage:user"
        self.fail_send = fail_send
        self.fail_send_for = set(fail_send_for or [])
        self.accept_timeout_for = set(accept_timeout_for or [])

    def get_group_id(self):
        return self.group_id

    async def send(self, result):
        if self.fail_send or getattr(result, "illust_id", None) in self.fail_send_for:
            raise RuntimeError("rich media transfer failed")
        self.sent.append(result)
        if getattr(result, "illust_id", None) in self.accept_timeout_for:
            raise AcceptedSendTimeout(self.message if hasattr(self, "message") else "")


class FakeAgentContext:
    def __init__(self, event):
        self.event = event


class PixivIllustSearchToolTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        module_names = list(sys.modules)
        cls.saved_modules = {
            name: sys.modules[name]
            for name in module_names
            if name == "astrbot"
            or name.startswith("astrbot.")
            or name in UTILS_MODULES_TO_RELOAD
            or name in ASTRBOT_TEST_STUB_MODULES
        }
        for name in module_names:
            if (
                name == "astrbot"
                or name.startswith("astrbot.")
                or name in UTILS_MODULES_TO_RELOAD
                or name in ASTRBOT_TEST_STUB_MODULES
            ):
                sys.modules.pop(name, None)
        clear_module_attrs(UTILS_MODULES_TO_RELOAD)
        install_astrbot_import_stubs()
        install_pixiv_utils_stub()

        from utils import llm_tool

        cls.llm_tool_module = llm_tool

    @classmethod
    def tearDownClass(cls):
        for name in list(sys.modules):
            if (
                name == "astrbot"
                or name.startswith("astrbot.")
                or name in UTILS_MODULES_TO_RELOAD
                or name in ASTRBOT_TEST_STUB_MODULES
            ):
                sys.modules.pop(name, None)
        sys.modules.update(cls.saved_modules)
        restore_utils_attrs(UTILS_MODULES_TO_RELOAD)

    def setUp(self):
        self.llm_tool = self.__class__.llm_tool_module
        self.original_logger = self.llm_tool.logger
        self.fake_logger = FakeLogger()
        self.llm_tool.logger = self.fake_logger
        from utils import delivery_guard
        self.delivery_guard = delivery_guard
        self.delivery_temp = tempfile.TemporaryDirectory()
        self.ledger = delivery_guard.DeliveryLedger(Path(self.delivery_temp.name) / "delivery.db")
        self.original_ledger_getter = delivery_guard.get_delivery_ledger
        delivery_guard.get_delivery_ledger = lambda: self.ledger
        self.original_cached_times = self.llm_tool.PixivIllustSearchTool._cached_sent_times

        async def empty_times(tool, ids, chat_id):
            return {}

        self.llm_tool.PixivIllustSearchTool._cached_sent_times = empty_times

    def tearDown(self):
        self.llm_tool.logger = self.original_logger
        self.delivery_guard.get_delivery_ledger = self.original_ledger_getter
        self.llm_tool.PixivIllustSearchTool._cached_sent_times = self.original_cached_times
        self.delivery_temp.cleanup()

    def test_illust_tool_schema_accepts_agent_arguments(self):
        tool = self.llm_tool.PixivIllustSearchTool()

        props = tool.parameters["properties"]

        self.assertEqual(tool.name, "pixiv_search_illust")
        self.assertIn("query", props)
        self.assertIn("count", props)
        self.assertIn("filters", props)
        self.assertIn("tags", props)
        self.assertIn("source_text", props)
        self.assertEqual(props["count"]["maximum"], 5)
        self.assertEqual(props["filters"]["default"], "safe")
        self.assertIn("主 Pixiv tag", props["query"]["description"])
        self.assertIn("仅用于诊断", props["source_text"]["description"])

    async def test_agent_output_disabled_never_authenticates_or_sends(self):
        from unittest.mock import AsyncMock
        from astrbot.core.agent.run_context import ContextWrapper

        for tool_type in (self.llm_tool.PixivIllustSearchTool, self.llm_tool.PixivNovelSearchTool):
            for wrapped in (True, False):
                event = FakeEvent(group_id="group-1")
                context = types.SimpleNamespace(event=event, context=object(), send_to_user=False)
                wrapper = types.SimpleNamespace(authenticate=AsyncMock(return_value=True))
                client = FakePixivClient()
                tool = tool_type(pixiv_client=client, pixiv_config=FakePixivConfig(), pixiv_client_wrapper=wrapper)
                result = await tool.call(ContextWrapper(context) if wrapped else context, query="Atlanta(艦隊これくしょん)")
                self.assertIn("不允许", result)
                wrapper.authenticate.assert_not_awaited()
                self.assertEqual(client.calls, [])
                self.assertEqual(event.sent, [])

    def test_llm_content_policy_cannot_override_config(self):
        tool = self.llm_tool.PixivIllustSearchTool(pixiv_config=FakePixivConfig())
        with self.assertRaises(ValueError):
            tool._build_filter_config("tag", 1, "r18")
        self.assertEqual(tool._build_filter_config("tag", 1, "safe").r18_mode, "过滤 R18")
        novel = self.llm_tool.PixivNovelSearchTool(pixiv_config=FakePixivConfig())
        safe = types.SimpleNamespace(x_restrict=0, tags=[])
        adult = types.SimpleNamespace(x_restrict=1, tags=[])
        self.assertEqual(novel._filter_novel_policy([adult, safe]), [safe])
        with self.assertRaises(ValueError):
            novel._filter_novel_policy([adult], "r18")

    def test_factory_returns_native_tools_without_handlers(self):
        tools = self.llm_tool.create_pixiv_llm_tools()
        self.assertIsInstance(tools[0], self.llm_tool.PixivIllustSearchTool)
        self.assertIsInstance(tools[1], self.llm_tool.PixivNovelSearchTool)
        self.assertTrue(all(tool.handler is None for tool in tools))

    async def test_novel_call_enforces_policy_before_delivery_or_metadata(self):
        from unittest.mock import AsyncMock, patch
        for query in ("123", "tag"):
            for has_event in (True, False):
                config = FakePixivConfig()
                item = types.SimpleNamespace(id=123, title="restricted-title", x_restrict=1, tags=[])
                api = types.SimpleNamespace(
                    novel_detail=lambda *a, **k: types.SimpleNamespace(novel=item),
                    search_novel=lambda *a, **k: types.SimpleNamespace(novels=[item]),
                )
                tool = self.llm_tool.PixivNovelSearchTool(pixiv_client=api, pixiv_config=config)
                context = types.SimpleNamespace(event=object() if has_event else None)
                with patch.object(type(tool), "_send_novel_result", new_callable=AsyncMock) as send:
                    result = await tool.call(context, query=query, filters="safe")
                    send.assert_not_awaited()
                    self.assertNotIn("restricted-title", result)
                    config.r18_mode = "允许 R18"
                    config.filter_r18g_only = True
                    item.x_restrict = 2
                    result = await tool.call(context, query=query, filters="r18")
                    send.assert_not_awaited()
                    self.assertNotIn("restricted-title", result)
                    item.x_restrict = 1
                    send.return_value = "delivered"
                    result = await tool.call(context, query=query, filters="r18")
                    if has_event:
                        send.assert_awaited_once()
                        self.assertEqual(result, "delivered")

    def test_llm_search_uses_shared_group_send_lock(self):
        from utils.group_send_lock import get_group_send_lock

        tool = self.llm_tool.PixivIllustSearchTool()
        self.assertIs(
            tool._get_group_lock("shared-group"),
            get_group_send_lock("shared-group"),
        )

    def test_registered_tools_are_bound_to_plugin_main_module(self):
        tools = self.llm_tool.create_pixiv_llm_tools(
            pixiv_client=FakePixivClient(),
            pixiv_config=FakePixivConfig(),
            pixiv_client_wrapper=FakeClientWrapper(),
        )
        module_path = "data.plugins.astrbot_plugin_pixiv_reborn.main"

        self.llm_tool.bind_tools_to_plugin_module(tools, module_path)

        for tool in tools:
            self.assertEqual(tool.__module__, module_path)
            self.assertEqual(tool.handler_module_path, module_path)
            self.assertIsNone(tool.handler)

    def test_query_builds_arbitrary_exact_tags_without_alias(self):
        tool = self.llm_tool.PixivIllustSearchTool()

        self.assertEqual(tool._extract_alias_tags("神崎蘭子"), [])

        candidates = tool._build_search_candidates(
            query="神崎蘭子 偶像大师灰姑娘女孩",
            tags=[],
            source_text="机器人发点神崎蘭子的图",
        )

        candidate_pairs = [
            (item["word"], item["search_target"]) for item in candidates
        ]
        self.assertIn(
            ("神崎蘭子", "exact_match_for_tags"), candidate_pairs
        )
        self.assertNotIn(
            "神崎蘭子 偶像大师灰姑娘女孩 机器人 神崎蘭子",
            [item["word"] for item in candidates],
        )

    def test_structured_query_is_never_modified_as_request_text(self):
        tool = self.llm_tool.PixivIllustSearchTool()

        candidates = tool._build_search_candidates(
            query="机器人少女",
            tags=[],
            source_text="任意自然语言请求",
        )

        self.assertEqual(
            (candidates[0]["word"], candidates[0]["search_target"]),
            ("机器人少女", "exact_match_for_tags"),
        )

    def test_source_text_does_not_change_structured_query_candidates(self):
        tool = self.llm_tool.PixivIllustSearchTool()

        candidates = tool._build_search_candidates(
            query="未知角色 未知作品",
            tags=[],
            source_text="机器人发点未知角色的图",
        )

        without_source = tool._build_search_candidates(
            query="未知角色 未知作品",
            tags=[],
            source_text="完全不同的自然语言句式",
        )

        self.assertEqual(candidates, without_source)

    async def test_source_text_is_recorded_for_diagnostics(self):
        from astrbot.core.agent.run_context import ContextWrapper

        tool = self.llm_tool.PixivIllustSearchTool()
        source_text = "群聊中的原始请求"

        result = await tool.call(
            ContextWrapper(FakeAgentContext(FakeEvent())),
            query="结构化tag",
            source_text=source_text,
        )

        self.assertEqual(result, "错误: Pixiv客户端未初始化")
        self.assertTrue(
            any(source_text in message for message in self.fake_logger.info_messages)
        )

    async def test_call_uses_candidate_tags_and_sends_images_in_event_context(self):
        from astrbot.core.agent.run_context import ContextWrapper

        client = FakePixivClient()
        wrapper = FakeClientWrapper()
        event = FakeEvent()
        tool = self.llm_tool.PixivIllustSearchTool(
            pixiv_client=client,
            pixiv_config=FakePixivConfig(),
            pixiv_client_wrapper=wrapper,
        )

        async def fake_send_pixiv_image(client, event, illust, detail, show_details):
            yield types.SimpleNamespace(illust_id=illust.id)

        original_send = self.llm_tool.send_pixiv_image
        self.llm_tool.send_pixiv_image = fake_send_pixiv_image
        try:
            result = await tool.call(
                ContextWrapper(FakeAgentContext(event)),
                query="舰队收藏 亚特兰大",
                count=2,
                filters="safe",
                tags=["艦隊これくしょん", "Atlanta(艦隊これくしょん)"],
                source_text="来点舰队收藏亚特兰大图片",
            )
        finally:
            self.llm_tool.send_pixiv_image = original_send

        self.assertEqual(result, "已发送 2 张图片")
        self.assertEqual(client.calls[0][0], "Atlanta(艦隊これくしょん)")
        self.assertEqual(client.calls[0][1]["sort"], "popular_desc")
        self.assertEqual([call[0] for call in wrapper.calls], ["search_illust"])
        self.assertEqual([item.illust_id for item in event.sent], [1, 2])

    async def test_ranko_natural_request_searches_exact_character_tag(self):
        from astrbot.core.agent.run_context import ContextWrapper

        class RankoPixivClient(FakePixivClient):
            def search_illust(self, word, **kwargs):
                self.calls.append((word, kwargs))
                if word == "神崎蘭子":
                    return FakeSearchResult([FakeIllust(71)])
                return FakeSearchResult([])

        client = RankoPixivClient()
        event = FakeEvent()
        tool = self.llm_tool.PixivIllustSearchTool(
            pixiv_client=client,
            pixiv_config=FakePixivConfig(),
            pixiv_client_wrapper=FakeClientWrapper(),
        )

        async def fake_send_pixiv_image(client, event, illust, detail, show_details):
            yield types.SimpleNamespace(illust_id=illust.id)

        original_send = self.llm_tool.send_pixiv_image
        self.llm_tool.send_pixiv_image = fake_send_pixiv_image
        try:
            result = await tool.call(
                ContextWrapper(FakeAgentContext(event)),
                query="神崎蘭子 偶像大师灰姑娘女孩",
                count=1,
                filters="safe",
                tags=[],
                source_text="机器人发点神崎蘭子的图",
            )
        finally:
            self.llm_tool.send_pixiv_image = original_send

        self.assertEqual(result, "已发送 1 张图片")
        self.assertEqual(
            [word for word, _ in client.calls],
            ["神崎蘭子 偶像大师灰姑娘女孩", "神崎蘭子"],
        )
        self.assertEqual([item.illust_id for item in event.sent], [71])

    async def test_search_expands_past_three_cached_pages(self):
        from astrbot.core.agent.run_context import ContextWrapper

        class PagedPixivClient:
            def __init__(self):
                self.calls = []

            def search_illust(self, word=None, page=1, **kwargs):
                self.calls.append((word, page, kwargs))
                next_url = f"page={page + 1}" if page < 4 else None
                return FakeSearchResult([FakeIllust(page)], next_url=next_url)

            def parse_qs(self, next_url):
                return {"word": "神崎蘭子", "page": int(next_url.split("=")[1])}

        client = PagedPixivClient()
        event = FakeEvent(group_id="group-1")
        tool = self.llm_tool.PixivIllustSearchTool(
            pixiv_client=client,
            pixiv_config=FakePixivConfig(),
            pixiv_client_wrapper=FakeClientWrapper(),
        )
        recorded = []
        partitioned_ids = []

        async def partition(items, chat_id, retention_days):
            partitioned_ids.append([item.id for item in items])
            unsent = [item for item in items if item.id == 4]
            recent = [item for item in items if item.id != 4]
            return unsent, recent

        async def record(illust_id, chat_id):
            recorded.append((illust_id, chat_id))

        async def fake_send_pixiv_image(client, event, illust, detail, show_details):
            yield types.SimpleNamespace(illust_id=illust.id)

        tool._partition_cached_illusts = partition
        tool._record_sent_illust = record
        original_send = self.llm_tool.send_pixiv_image
        self.llm_tool.send_pixiv_image = fake_send_pixiv_image
        try:
            result = await tool.call(
                ContextWrapper(FakeAgentContext(event)),
                query="神崎蘭子",
                count=1,
            )
        finally:
            self.llm_tool.send_pixiv_image = original_send

        self.assertEqual(result, "已发送 1 张图片")
        self.assertEqual(len(client.calls), 4)
        self.assertEqual(partitioned_ids, [[1, 2, 3], [1, 2, 3, 4]])
        self.assertEqual([item.illust_id for item in event.sent], [4])
        self.assertEqual(recorded, [(4, "group-1")])

    async def test_all_cached_results_fall_back_to_oldest_sent_item(self):
        from astrbot.core.agent.run_context import ContextWrapper

        client = FakePixivClient()
        client.search_illust = lambda word, **kwargs: FakeSearchResult(
            [FakeIllust(1), FakeIllust(2)]
        )
        event = FakeEvent(group_id="group-1")
        tool = self.llm_tool.PixivIllustSearchTool(
            pixiv_client=client,
            pixiv_config=FakePixivConfig(),
            pixiv_client_wrapper=FakeClientWrapper(),
        )
        recorded = []

        async def partition(items, chat_id, retention_days):
            return [], [items[1], items[0]]

        async def record(illust_id, chat_id):
            recorded.append((illust_id, chat_id))

        async def fake_send_pixiv_image(client, event, illust, detail, show_details):
            yield types.SimpleNamespace(illust_id=illust.id)

        tool._partition_cached_illusts = partition
        tool._record_sent_illust = record
        original_send = self.llm_tool.send_pixiv_image
        self.llm_tool.send_pixiv_image = fake_send_pixiv_image
        try:
            result = await tool.call(
                ContextWrapper(FakeAgentContext(event)),
                query="神崎蘭子",
                count=1,
            )
        finally:
            self.llm_tool.send_pixiv_image = original_send

        self.assertEqual(result, "已发送 1 张图片")
        self.assertEqual([item.illust_id for item in event.sent], [2])
        self.assertEqual(recorded, [(2, "group-1")])

    async def test_failed_send_does_not_record_illust(self):
        event = FakeEvent(group_id="group-1", fail_send_for={71})
        tool = self.llm_tool.PixivIllustSearchTool(
            pixiv_client=FakePixivClient(),
            pixiv_config=FakePixivConfig(),
        )
        recorded = []

        async def record(illust_id, chat_id):
            recorded.append((illust_id, chat_id))

        async def fake_send_pixiv_image(client, event, illust, detail, show_details):
            yield types.SimpleNamespace(illust_id=illust.id)

        tool._record_sent_illust = record
        original_send = self.llm_tool.send_pixiv_image
        self.llm_tool.send_pixiv_image = fake_send_pixiv_image
        try:
            result = await tool._send_pixiv_result(
                event,
                [FakeIllust(71), FakeIllust(72)],
                "神崎蘭子",
                "神崎蘭子",
                count=2,
                chat_id="group-1",
            )
        finally:
            self.llm_tool.send_pixiv_image = original_send

        self.assertEqual(result, "已发送 1 张图片")
        self.assertEqual([item.illust_id for item in event.sent], [72])
        self.assertEqual(recorded, [(72, "group-1")])

    async def test_accepted_send_timeout_is_recorded_without_sending_next_item(self):
        event = FakeEvent(group_id="group-1", accept_timeout_for={71})
        tool = self.llm_tool.PixivIllustSearchTool(
            pixiv_client=FakePixivClient(),
            pixiv_config=FakePixivConfig(),
        )
        recorded = []

        async def record(illust_id, chat_id):
            recorded.append((illust_id, chat_id))

        async def fake_send_pixiv_image(client, event, illust, detail, show_details):
            yield types.SimpleNamespace(illust_id=illust.id)

        tool._record_sent_illust = record
        original_send = self.llm_tool.send_pixiv_image
        self.llm_tool.send_pixiv_image = fake_send_pixiv_image
        try:
            result = await tool._send_pixiv_result(
                event,
                [FakeIllust(71), FakeIllust(72)],
                "神崎蘭子",
                "神崎蘭子",
                count=1,
                chat_id="group-1",
            )
        finally:
            self.llm_tool.send_pixiv_image = original_send

        self.assertEqual(result, "已发送 1 张图片")
        self.assertEqual([item.illust_id for item in event.sent], [71])
        self.assertEqual(recorded, [(71, "group-1")])

    async def test_unknown_timeout_stops_fallback_and_blocks_later_invocation(self):
        from unittest.mock import patch

        event = FakeEvent(group_id="group-1")
        calls = []

        async def timeout_send(result):
            calls.append(result.illust_id)
            raise TimeoutError("WebSocket API call timeout")

        event.send = timeout_send
        tool = self.llm_tool.PixivIllustSearchTool(
            pixiv_client=FakePixivClient(), pixiv_config=FakePixivConfig(),
        )
        recorded = []

        async def record(illust_id, chat_id):
            recorded.append(illust_id)

        async def images(*args, **kwargs):
            yield types.SimpleNamespace(illust_id=args[2].id)

        tool._record_sent_illust = record
        with patch.object(self.llm_tool, "send_pixiv_image", images):
            for _ in range(2):
                result = await tool._send_pixiv_result(
                    event, [FakeIllust(71), FakeIllust(72)], "query", "query", count=2,
                    chat_id="group-1",
                )
                self.assertIn("待核实", result)
        self.assertEqual(calls, [71])
        self.assertEqual(recorded, [])
        self.assertEqual(self.ledger.status(event.unified_msg_origin, [71])[71]["state"], "unknown")

    async def test_admin_confirmed_delivery_prefers_other_unsent_candidate(self):
        from astrbot.core.agent.run_context import ContextWrapper
        from unittest.mock import patch

        event = FakeEvent(group_id="group-1")
        token, _ = self.ledger.begin(event.unified_msg_origin, [1])
        self.ledger.finish(event.unified_msg_origin, [1], token, "unknown")
        self.ledger.reconcile(event.unified_msg_origin, [1], token, "sent", "confirmed in chat")
        tool = self.llm_tool.PixivIllustSearchTool(
            pixiv_client=FakePixivClient(), pixiv_config=FakePixivConfig(),
        )

        async def empty_cache(items, chat_id, days):
            return list(items), []

        async def record(*args):
            pass

        async def images(*args, **kwargs):
            yield types.SimpleNamespace(illust_id=args[2].id)

        tool._partition_cached_illusts = empty_cache
        tool._record_sent_illust = record
        with patch.object(self.llm_tool, "send_pixiv_image", images):
            result = await tool.call(ContextWrapper(FakeAgentContext(event)), query="Atlanta(艦隊これくしょん)", count=1)
        self.assertEqual(result, "已发送 1 张图片")
        self.assertEqual([item.illust_id for item in event.sent], [2])

    async def test_storage_block_reports_no_transport_not_unknown_delivery(self):
        from unittest.mock import patch

        event = FakeEvent(group_id="group-1")
        tool = self.llm_tool.PixivIllustSearchTool(
            pixiv_client=FakePixivClient(), pixiv_config=FakePixivConfig(),
        )

        async def images(*args, **kwargs):
            yield types.SimpleNamespace(illust_id=args[2].id)

        with patch.object(self.ledger, "begin", side_effect=OSError("disk")), \
             patch.object(self.llm_tool, "send_pixiv_image", images):
            result = await tool._send_pixiv_result(event, [FakeIllust(1)], "query", "query")
        self.assertIn("未开始发送", result)
        self.assertNotIn("待核实", result)
        self.assertEqual(event.sent, [])

    async def test_mixed_confirmed_and_cached_history_uses_oldest_effective_send_time(self):
        import sqlite3
        from contextlib import closing
        from datetime import datetime, timedelta, timezone

        event = FakeEvent(group_id="group-1")
        tool = self.llm_tool.PixivIllustSearchTool()
        older = datetime.now(timezone.utc) - timedelta(days=2)
        newer = datetime.now(timezone.utc) - timedelta(days=1)
        token, _ = self.ledger.begin(event.unified_msg_origin, [1])
        self.ledger.finish(event.unified_msg_origin, [1], token, "sent")
        with closing(sqlite3.connect(self.ledger.path)) as db, db:
            db.execute("UPDATE delivery_uncertainty SET updated_at=?", (older.isoformat(),))

        async def partition(items, chat_id, days):
            return [items[0]], [items[1]]

        async def times(ids, chat_id):
            return {2: newer}

        tool._partition_cached_illusts = partition
        tool._cached_sent_times = times
        unsent, recent = await tool._partition_delivery_history(
            event, [FakeIllust(1), FakeIllust(2)], "group-1", 45,
        )
        self.assertEqual(unsent, [])
        self.assertEqual([item.id for item in recent], [1, 2])

    async def test_cached_send_times_read_real_database_with_chat_and_id_scope(self):
        from datetime import datetime, timezone
        from unittest.mock import patch
        import peewee as pw

        database = pw.SqliteDatabase(str(Path(self.delivery_temp.name) / "cache.db"))

        class SentIllust(pw.Model):
            illust_id = pw.BigIntegerField()
            chat_id = pw.TextField()
            sent_at = pw.DateTimeField()

            class Meta:
                pass

        SentIllust.bind(database)
        database.create_tables([SentIllust])
        timestamp = datetime(2026, 11, 6, 12, 0)
        SentIllust.insert_many([
            {"illust_id": 1, "chat_id": "group-1", "sent_at": timestamp},
            {"illust_id": 2, "chat_id": "other", "sent_at": timestamp},
            {"illust_id": 3, "chat_id": "group-1", "sent_at": timestamp},
        ]).execute()
        stub = types.ModuleType("utils.database")
        stub.SentIllust = SentIllust
        try:
            with patch.dict(sys.modules, {"utils.database": stub}):
                result = await self.original_cached_times(
                    self.llm_tool.PixivIllustSearchTool(), [1, 2], "group-1"
                )
            self.assertEqual(result, {1: timestamp.astimezone(timezone.utc)})
        finally:
            database.close()

    async def test_duplicate_ids_are_sent_and_recorded_once(self):
        event = FakeEvent(group_id="group-1")
        tool = self.llm_tool.PixivIllustSearchTool(
            pixiv_client=FakePixivClient(),
            pixiv_config=FakePixivConfig(),
        )
        recorded = []

        async def record(illust_id, chat_id):
            recorded.append((illust_id, chat_id))

        async def fake_send_pixiv_image(client, event, illust, detail, show_details):
            yield types.SimpleNamespace(illust_id=illust.id)

        tool._record_sent_illust = record
        original_send = self.llm_tool.send_pixiv_image
        self.llm_tool.send_pixiv_image = fake_send_pixiv_image
        try:
            result = await tool._send_pixiv_result(
                event,
                [FakeIllust(71), FakeIllust(71), FakeIllust(72)],
                "神崎蘭子",
                "神崎蘭子",
                count=2,
                chat_id="group-1",
            )
        finally:
            self.llm_tool.send_pixiv_image = original_send

        self.assertEqual(result, "已发送 2 张图片")
        self.assertEqual([item.illust_id for item in event.sent], [71, 72])
        self.assertEqual(recorded, [(71, "group-1"), (72, "group-1")])

    async def test_content_filtering_expands_search_past_three_pages(self):
        from astrbot.core.agent.run_context import ContextWrapper

        class PagedPixivClient:
            def __init__(self):
                self.calls = []

            def search_illust(self, word=None, page=1, **kwargs):
                self.calls.append(page)
                illust = FakeIllust(page)
                illust.x_restrict = 1 if page < 4 else 0
                next_url = f"page={page + 1}" if page < 4 else None
                return FakeSearchResult([illust], next_url=next_url)

            def parse_qs(self, next_url):
                return {"word": "神崎蘭子", "page": int(next_url.split("=")[1])}

        client = PagedPixivClient()
        event = FakeEvent(group_id="group-1")
        tool = self.llm_tool.PixivIllustSearchTool(
            pixiv_client=client,
            pixiv_config=FakePixivConfig(),
            pixiv_client_wrapper=FakeClientWrapper(),
        )

        async def partition(items, chat_id, retention_days):
            return list(items), []

        async def record(illust_id, chat_id):
            pass

        async def fake_send_pixiv_image(client, event, illust, detail, show_details):
            yield types.SimpleNamespace(illust_id=illust.id)

        tool._partition_cached_illusts = partition
        tool._record_sent_illust = record
        original_send = self.llm_tool.send_pixiv_image
        self.llm_tool.send_pixiv_image = fake_send_pixiv_image
        try:
            result = await tool.call(
                ContextWrapper(FakeAgentContext(event)),
                query="神崎蘭子",
                count=1,
                filters="safe",
            )
        finally:
            self.llm_tool.send_pixiv_image = original_send

        self.assertEqual(result, "已发送 1 张图片")
        self.assertEqual(client.calls, [1, 2, 3, 4])
        self.assertEqual([item.illust_id for item in event.sent], [4])

    async def test_same_group_concurrent_searches_select_different_works(self):
        from astrbot.core.agent.run_context import ContextWrapper

        class ConcurrentPixivClient:
            def search_illust(self, word, **kwargs):
                return FakeSearchResult([FakeIllust(1), FakeIllust(2)])

        tool = self.llm_tool.PixivIllustSearchTool(
            pixiv_client=ConcurrentPixivClient(),
            pixiv_config=FakePixivConfig(),
            pixiv_client_wrapper=FakeClientWrapper(),
        )
        recorded = set()

        async def partition(items, chat_id, retention_days):
            await asyncio.sleep(0)
            return [item for item in items if item.id not in recorded], []

        async def record(illust_id, chat_id):
            recorded.add(illust_id)

        async def fake_send_pixiv_image(client, event, illust, detail, show_details):
            yield types.SimpleNamespace(illust_id=illust.id)

        tool._partition_cached_illusts = partition
        tool._record_sent_illust = record
        events = [FakeEvent(group_id="group-1"), FakeEvent(group_id="group-1")]
        original_send = self.llm_tool.send_pixiv_image
        self.llm_tool.send_pixiv_image = fake_send_pixiv_image
        try:
            results = await asyncio.gather(
                *[
                    tool.call(
                        ContextWrapper(FakeAgentContext(event)),
                        query="神崎蘭子",
                        count=1,
                    )
                    for event in events
                ]
            )
        finally:
            self.llm_tool.send_pixiv_image = original_send

        self.assertEqual(results, ["已发送 1 张图片", "已发送 1 张图片"])
        self.assertEqual(
            [[item.illust_id for item in event.sent] for event in events],
            [[1], [2]],
        )

    async def test_all_cached_search_stops_after_ten_pages(self):
        from astrbot.core.agent.run_context import ContextWrapper

        class TenPagePixivClient:
            def __init__(self):
                self.calls = []

            def search_illust(self, word=None, page=1, **kwargs):
                self.calls.append(page)
                return FakeSearchResult([FakeIllust(page)], next_url=f"page={page + 1}")

            def parse_qs(self, next_url):
                return {"word": "神崎蘭子", "page": int(next_url.split("=")[1])}

        client = TenPagePixivClient()
        event = FakeEvent(group_id="group-1")
        tool = self.llm_tool.PixivIllustSearchTool(
            pixiv_client=client,
            pixiv_config=FakePixivConfig(),
            pixiv_client_wrapper=FakeClientWrapper(),
        )

        async def partition(items, chat_id, retention_days):
            return [], list(items)

        async def record(illust_id, chat_id):
            pass

        async def fake_send_pixiv_image(client, event, illust, detail, show_details):
            yield types.SimpleNamespace(illust_id=illust.id)

        tool._partition_cached_illusts = partition
        tool._record_sent_illust = record
        original_send = self.llm_tool.send_pixiv_image
        self.llm_tool.send_pixiv_image = fake_send_pixiv_image
        try:
            result = await tool.call(
                ContextWrapper(FakeAgentContext(event)),
                query="神崎蘭子",
                count=1,
            )
        finally:
            self.llm_tool.send_pixiv_image = original_send

        self.assertEqual(result, "已发送 1 张图片")
        self.assertEqual(client.calls, list(range(1, 11)))
        self.assertEqual([item.illust_id for item in event.sent], [1])


class PixivV4273NativeToolTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        module_names = list(sys.modules)
        cls.saved_astrbot_modules = {
            name: sys.modules[name] for name in module_names if is_astrbot_module(name)
        }
        for name in module_names:
            if is_astrbot_module(name):
                sys.modules.pop(name, None)

        try:
            v4273_runtime = load_v4273_runtime()
        except (ImportError, AttributeError) as exc:
            if os.environ.get("ASTRBOT_TEST_ROOT"):
                raise
            cls.runtime = None
            cls.skip_reason = f"AstrBot v4.27.3 runtime unavailable: {exc}"
            return

        module_names = list(sys.modules)
        cls.saved_utils_modules = {
            name: sys.modules[name]
            for name in module_names
            if name in UTILS_MODULES_TO_RELOAD
        }
        for name in module_names:
            if name in UTILS_MODULES_TO_RELOAD:
                sys.modules.pop(name, None)
        clear_module_attrs(UTILS_MODULES_TO_RELOAD)
        install_pixiv_utils_stub()

        from utils import llm_tool

        v4273_runtime.llm_tool = llm_tool
        cls.runtime = v4273_runtime

    @classmethod
    def tearDownClass(cls):
        if cls.runtime is None:
            sys.modules.update(cls.saved_astrbot_modules)
            return
        for name in list(sys.modules):
            if name in UTILS_MODULES_TO_RELOAD:
                sys.modules.pop(name, None)
        sys.modules.update(cls.saved_utils_modules)
        for name in list(sys.modules):
            if is_astrbot_module(name):
                sys.modules.pop(name, None)
        sys.modules.update(cls.saved_astrbot_modules)
        restore_utils_attrs(UTILS_MODULES_TO_RELOAD)

    def setUp(self):
        if self.runtime is None:
            self.skipTest(self.skip_reason)
        self.llm_tool = self.runtime.llm_tool
        self.original_logger = self.llm_tool.logger
        self.llm_tool.logger = FakeLogger()

    def tearDown(self):
        if self.runtime is not None:
            self.llm_tool.logger = self.original_logger

    async def _execute(self, tool, context, **tool_args):
        return [
            result
            async for result in self.runtime.FunctionToolExecutor._execute_local(
                tool,
                context,
                **tool_args,
            )
        ]

    def _install_permission_check(self, manager):
        state = types.SimpleNamespace(error=None, calls=[])

        async def check_permission(name, context, *args, **kwargs):
            state.calls.append((name, context))
            return state.error

        manager._check_tool_permission = check_permission
        return state

    async def test_illust_proxy_executes_native_call_with_context_and_permission(self):
        tools = self.llm_tool.create_pixiv_llm_tools()
        native_tool = next(tool for tool in tools if tool.name == "pixiv_search_illust")
        manager = self.runtime.FunctionToolManager()
        permission = self._install_permission_check(manager)
        manager.func_list.extend(tools)
        proxy = manager.get_full_tool_set().get_tool(native_tool.name)
        context = self.runtime.ContextWrapper(FakeAgentContext(FakeEvent()))
        original_call = native_tool.call
        received_contexts = []

        async def record_call(call_context, **kwargs):
            received_contexts.append((call_context, kwargs))
            return await original_call(call_context, **kwargs)

        object.__setattr__(native_tool, "call", record_call)
        results = await self._execute(proxy, context, query="test")

        self.assertIs(manager.func_list[0], native_tool)
        self.assertIsInstance(proxy, self.runtime.PermissionGuardedTool)
        self.assertIs(proxy._wrapped, native_tool)
        self.assertIsNone(native_tool.handler)
        self.assertIsNone(proxy.handler)
        self.assertEqual(results[0].content[0].text, "错误: Pixiv客户端未初始化")
        self.assertEqual(received_contexts, [(context, {"query": "test"})])
        self.assertEqual(permission.calls, [(native_tool.name, context)])

        permission.error = "permission denied"
        denied_results = await self._execute(proxy, context, query="test")

        self.assertEqual(denied_results[0].content[0].text, "permission denied")
        self.assertEqual(len(received_contexts), 1)

    async def test_novel_proxy_forwards_keyword_and_id_with_event_and_missing_event(self):
        class NovelClient:
            def __init__(self):
                self.calls = []
                self.novel = types.SimpleNamespace(
                    id=42,
                    title="novel-title",
                    user=FakeUser(),
                )

            def search_novel(self, query, **kwargs):
                self.calls.append(("search_novel", query, kwargs))
                return types.SimpleNamespace(novels=[self.novel])

            def novel_detail(self, novel_id):
                self.calls.append(("novel_detail", novel_id, {}))
                return types.SimpleNamespace(novel=self.novel)

        client = NovelClient()
        tools = self.llm_tool.create_pixiv_llm_tools(pixiv_client=client)
        native_tool = next(tool for tool in tools if tool.name == "pixiv_search_novel")
        manager = self.runtime.FunctionToolManager()
        self._install_permission_check(manager)
        manager.func_list.extend(tools)
        proxy = manager.get_full_tool_set().get_tool(native_tool.name)
        event = FakeEvent()
        context = self.runtime.ContextWrapper(FakeAgentContext(event))
        received_contexts = []
        original_call = native_tool.call

        async def record_call(call_context, **kwargs):
            received_contexts.append((call_context, kwargs))
            return await original_call(call_context, **kwargs)

        async def send_novel_result(received_event, items, query, tags):
            self.assertIs(received_event, event)
            self.assertEqual(items, [client.novel])
            return f"event result for {query}"

        object.__setattr__(native_tool, "call", record_call)
        native_tool._send_novel_result = send_novel_result
        keyword_results = await self._execute(proxy, context, query="keyword")
        missing_event_context = self.runtime.ContextWrapper(FakeAgentContext(None))
        missing_event_result = await proxy.call(missing_event_context, query="42")

        self.assertEqual(keyword_results[0].content[0].text, "event result for keyword")
        self.assertEqual(
            missing_event_result,
            "找到小说: novel-title (ID: 42)，但无法发送文件(无事件上下文)。",
        )
        self.assertEqual(
            received_contexts,
            [(context, {"query": "keyword"}), (missing_event_context, {"query": "42"})],
        )
        self.assertEqual(
            client.calls,
            [
                ("search_novel", "keyword", {"search_target": "partial_match_for_tags"}),
                ("novel_detail", 42, {}),
            ],
        )


if __name__ == "__main__":
    unittest.main()
