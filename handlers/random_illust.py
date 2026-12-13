import asyncio

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent

from ..utils.tag import validate_and_process_tags

from ..utils.random_search import RandomSearchService
from ..utils.proactive_delivery import QQ_OFFICIAL, proactive_platform_name
from ..utils.proxy_observation import REQUEST_FAILED

from ..utils.database import (
    add_random_tag,
    remove_random_tag,
    get_session_push_status,
    list_session_tags,
    suspend_random_search,
    resume_random_search,
    get_random_search_status,
    add_random_ranking,
    remove_random_ranking,
    list_random_rankings,
)


class RandomIllustHandler:
    def __init__(self, client_wrapper, pixiv_config, context):
        self.client_wrapper = client_wrapper
        self.client = client_wrapper.client_api
        self.pixiv_config = pixiv_config

        self.random_search_service = RandomSearchService(
            client_wrapper, pixiv_config, context
        )

    async def pixiv_random_add(self, event: AstrMessageEvent, tags: str = ""):
        """添加随机搜索标签"""
        cleaned_tags = tags.strip()
        if not cleaned_tags:
            yield event.plain_result(
                "请输入要添加的随机搜索标签。\n"
                "支持多标签和多个负面标签，例如：\n"
                "/pixiv_random_add 露露卡,光之美少女,-ntr,-futa"
            )
            return

        # 验证标签格式 (借用 validate_and_process_tags 进行基本检查)
        tag_result = validate_and_process_tags(cleaned_tags)
        if not tag_result["success"]:
            yield event.plain_result(tag_result["error_message"])
            return

        chat_id = event.get_group_id() or event.get_sender_id()
        # 构造用于发送消息的 session_id
        session_id = event.unified_msg_origin

        success, message = add_random_tag(chat_id, session_id, cleaned_tags)
        yield event.plain_result(message)

    async def pixiv_random_del(self, event: AstrMessageEvent, index: str = ""):
        """删除随机搜索标签"""
        if not index.isdigit():
            yield event.plain_result(
                "请输入要删除的标签序号 (数字)。可通过 /pixiv_random_list 查看。"
            )
            return

        idx = int(index) - 1  # 转换为 0-indexed
        chat_id = event.get_group_id() or event.get_sender_id()

        success, message = await asyncio.to_thread(
            remove_random_tag, chat_id, idx, session_id=event.unified_msg_origin
        )
        yield event.plain_result(message)

    async def pixiv_random_list(self, event: AstrMessageEvent, args: str = ""):
        """列出当前群聊/用户的随机搜索标签"""
        chat_id = event.get_group_id() or event.get_sender_id()
        try:
            tags = await asyncio.to_thread(
                list_session_tags, chat_id, event.unified_msg_origin
            )
        except Exception:
            logger.exception("读取本会话随机标签失败。")
            yield event.plain_result(REQUEST_FAILED)
            return

        if not tags:
            yield event.plain_result("当前没有任何随机搜索标签。")
            return

        msg = "当前随机搜索标签列表：\n"
        for i, tag_entry in enumerate(tags):
            suffix = "（已暂停）" if tag_entry.is_suspended else ""
            msg += f"{i + 1}. {tag_entry.tag}{suffix}\n"

        yield event.plain_result(msg)

    async def pixiv_random_suspend(self, event: AstrMessageEvent):
        """暂停当前群聊的随机搜索功能"""
        chat_id = event.get_group_id() or event.get_sender_id()

        # 检查是否有配置随机搜索
        has_config, is_suspended = get_random_search_status(chat_id)
        if not has_config:
            yield event.plain_result("当前群聊没有配置随机搜索标签。")
            return

        if is_suspended:
            yield event.plain_result("当前群聊的随机搜索已经处于暂停状态。")
            return

        success, message = suspend_random_search(chat_id)
        if success:
            # 同时暂停随机搜索服务中的调度
            self.random_search_service.suspend_group_search(chat_id)
        yield event.plain_result(message)

    async def pixiv_random_resume(self, event: AstrMessageEvent):
        """恢复当前群聊的随机搜索功能"""
        chat_id = event.get_group_id() or event.get_sender_id()

        # 检查是否有配置随机搜索
        has_config, is_suspended = get_random_search_status(chat_id)
        if not has_config:
            yield event.plain_result("当前群聊没有配置随机搜索标签。")
            return

        if not is_suspended:
            yield event.plain_result("当前群聊的随机搜索已经处于运行状态。")
            return

        success, message = resume_random_search(chat_id)
        if success:
            # 同时恢复随机搜索服务中的调度
            self.random_search_service.resume_group_search(chat_id)
        yield event.plain_result(message)

    async def pixiv_random_status(self, event: AstrMessageEvent):
        """查看当前会话的推送配置。"""
        try:
            session = event.unified_msg_origin
            status = await asyncio.to_thread(get_session_push_status, session)
            platform = proactive_platform_name(
                self.random_search_service.context, session
            )
        except Exception:
            logger.exception("读取本会话推送状态失败。")
            yield event.plain_result(REQUEST_FAILED)
            return

        lines = ["本会话推送配置"]
        if platform in QQ_OFFICIAL:
            lines.append("当前平台的定时推送已停用。")
        lines.append(f"随机标签：启用 {status.active_tags} 项，共 {status.tags} 项")
        if status.rankings:
            lines.append(
                f"随机榜单：启用 {status.active_rankings} 项，共 {status.rankings} 项"
            )
        suffix = "" if self.pixiv_config.subscription_enabled else "（已停用）"
        lines.append(f"画师订阅：{status.artists} 位{suffix}")
        yield event.plain_result("\n".join(lines))

    async def pixiv_random_force(self, event: AstrMessageEvent):
        """强制执行当前群聊的随机搜索（调试用）"""
        chat_id = event.get_group_id() or event.get_sender_id()

        # 检查是否有配置随机搜索
        has_config, is_suspended = get_random_search_status(chat_id)
        if not has_config:
            yield event.plain_result("当前群聊没有配置随机搜索标签。")
            return

        success = await self.random_search_service.force_execute_group(chat_id)
        if success:
            yield event.plain_result("已强制将当前群聊加入执行队列，请稍等...")
        else:
            yield event.plain_result("强制执行失败，群组可能正在执行中。")

    async def pixiv_random_ranking_add(self, event: AstrMessageEvent, args: str = ""):
        """添加随机排行榜配置"""
        valid_modes = [
            "day",
            "week",
            "month",
            "day_male",
            "day_female",
            "week_original",
            "week_rookie",
            "day_manga",
            "day_r18",
            "day_male_r18",
            "day_female_r18",
            "week_r18",
            "week_r18g",
        ]

        args_list = args.strip().split() if args.strip() else []

        if not args_list or args_list[0].lower() == "help":
            yield event.plain_result(
                "用法: /pixiv_random_ranking_add <模式> [日期]\n"
                f"模式: {', '.join(valid_modes)}\n"
                "日期: 可选，格式 YYYY-MM-DD"
            )
            return

        mode = args_list[0]
        date = args_list[1] if len(args_list) > 1 else None

        if mode not in valid_modes:
            yield event.plain_result(
                f"无效的排行榜模式: {mode}\n可用模式: {', '.join(valid_modes)}"
            )
            return

        if date:
            try:
                year, month, day = date.split("-")
                if len(year) != 4 or len(month) != 2 or len(day) != 2:
                    raise ValueError()
            except Exception:
                yield event.plain_result(
                    f"无效的日期格式: {date}\n日期应为 YYYY-MM-DD 格式"
                )
                return

        chat_id = event.get_group_id() or event.get_sender_id()
        session_id = event.unified_msg_origin

        success, message = add_random_ranking(chat_id, session_id, mode, date)
        yield event.plain_result(message)

    async def pixiv_random_ranking_del(self, event: AstrMessageEvent, index: str = ""):
        """删除随机排行榜配置"""
        if not index.isdigit():
            yield event.plain_result(
                "请输入要删除的序号 (数字)。可通过 /pixiv_random_ranking_list 查看。"
            )
            return

        idx = int(index) - 1
        chat_id = event.get_group_id() or event.get_sender_id()

        success, message = remove_random_ranking(chat_id, idx)
        yield event.plain_result(message)

    async def pixiv_random_ranking_list(self, event: AstrMessageEvent, args: str = ""):
        """列出当前群聊的随机排行榜配置"""
        chat_id = event.get_group_id() or event.get_sender_id()
        configs = list_random_rankings(chat_id)

        if not configs:
            yield event.plain_result("当前没有任何随机排行榜配置。")
            return

        msg = "当前随机排行榜配置列表：\n"
        for i, config in enumerate(configs):
            status = "（暂停）" if config.is_suspended else ""
            date_info = f" ({config.date})" if config.date else ""
            msg += f"{i + 1}. {config.mode}{date_info}{status}\n"

        yield event.plain_result(msg)
