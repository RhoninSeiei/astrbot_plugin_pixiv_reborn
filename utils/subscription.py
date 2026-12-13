import asyncio
from datetime import datetime, timedelta
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from astrbot.api import logger
from pixivpy3 import AppPixivAPI
from ..utils.pixiv_utils import (
    cleanup_pixiv_temp_files,
    filter_items,
    send_pixiv_image,
)

from .database import get_all_subscriptions, update_last_notified_id
from .tag import build_detail_message
from .delivery_guard import UNRESOLVED, delivery_status, guarded_send
from .image_receipts import send_proactive_image
from .proactive_delivery import QQ_OFFICIAL, proactive_platform_name


class SubscriptionService:
    def __init__(self, client_wrapper, pixiv_config, context):
        self.client_wrapper = client_wrapper
        self.client = client_wrapper.client_api
        self.pixiv_config = pixiv_config
        self.context = context
        self.scheduler = AsyncIOScheduler(timezone="Asia/Shanghai")
        self.job = None
        self._stopping = False
        self._active_tasks = set()

    def start(self):
        """启动后台任务"""
        self._stopping = False
        if not self.scheduler.running:
            self.job = self.scheduler.add_job(
                self.check_subscriptions,
                "interval",
                minutes=self.pixiv_config.subscription_check_interval_minutes,
                next_run_time=datetime.now()
                + timedelta(seconds=10),  # 10秒后第一次运行
            )
            self.scheduler.start()

    async def stop(self):
        """停止后台任务"""
        self._stopping = True
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)
            # AsyncIOScheduler dispatches shutdown through the event loop.
            await asyncio.sleep(0)
            logger.info("订阅检查服务已停止。")
        tasks = tuple(task for task in self._active_tasks if task is not asyncio.current_task())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def check_subscriptions(self):
        """检查所有订阅并推送更新"""
        if getattr(self, "_stopping", False):
            return
        if not hasattr(self, "_active_tasks"):
            self._active_tasks = set()
        task = asyncio.current_task()
        self._active_tasks.add(task)
        try:
            await self._check_subscriptions()
        finally:
            self._active_tasks.discard(task)

    async def _check_subscriptions(self):
        if not await self.client_wrapper.authenticate():
            logger.error("订阅检查失败：Pixiv API 认证失败。")
            return

        subscriptions = get_all_subscriptions()
        if not subscriptions:
            return

        grouped_subscriptions = {}
        for sub in subscriptions:
            grouped_subscriptions.setdefault((sub.sub_type, sub.target_id), []).append(sub)

        for (sub_type, target_id), subscribers in grouped_subscriptions.items():
            if sub_type != "artist":
                continue
            try:
                illusts = await self.fetch_artist_illusts(target_id)
            except Exception as e:
                logger.error(
                    f"检查订阅 {sub_type}: {target_id} 时发生错误: {e}"
                )
            else:
                # Share the lookup, not delivery state: each chat keeps its own cursor.
                for sub in subscribers:
                    try:
                        await self.check_artist_updates(sub, illusts)
                    except Exception as e:
                        logger.error(
                            f"推送订阅 {sub_type}: {target_id} 到 {sub.chat_id} "
                            f"时发生错误: {e}"
                        )
            await asyncio.sleep(5)

    async def fetch_artist_illusts(self, target_id):
        """通过现有重试包装器获取画师作品，供各订阅共享。"""
        api: AppPixivAPI = self.client
        json_result = await self.client_wrapper.call_pixiv_api(
            api.user_illusts, target_id
        )
        if (
            json_result is None
            or getattr(json_result, "error", None)
            or not isinstance(getattr(json_result, "illusts", None), list)
        ):
            raise ValueError(f"画师 {target_id} 的作品查询未成功")
        return json_result.illusts

    async def check_artist_updates(self, sub, illusts=None):
        """按当前订阅的游标处理作品；直接调用时仍独立查询。"""
        if illusts is None:
            illusts = await self.fetch_artist_illusts(sub.target_id)

        new_illusts = []
        for illust in illusts:
            if illust.id > sub.last_notified_illust_id:
                new_illusts.append(illust)
            else:
                break

        if new_illusts:
            new_illusts.reverse()
            for illust in new_illusts:
                # The durable work-level block survives advancing the artist cursor.
                if getattr(sub, "session_id", None):
                    try:
                        rows = await delivery_status(sub.session_id, [illust.id])
                    except Exception as error:
                        logger.error(f"订阅投递账本读取失败，保留游标: {error}")
                        break
                    row = rows.get(illust.id)
                    if row and row["state"] in UNRESOLVED:
                        logger.debug(f"跳过待核实的订阅作品 {illust.id}，保留其投递记录")
                        continue
                    if row and row["state"] == "sent":
                        update_last_notified_id(
                            sub.chat_id, sub.sub_type, sub.target_id, illust.id
                        )
                        continue
                filtered_illusts, _ = filter_items(
                    [illust],
                    f"画师订阅: {sub.target_name}",
                    excluded_tags=self.pixiv_config.automatic_push_excluded_tags,
                )
                if filtered_illusts:
                    sent_ok = await self.send_update(sub, filtered_illusts[0])
                    if sent_ok:
                        update_last_notified_id(
                            sub.chat_id, sub.sub_type, sub.target_id, illust.id
                        )
                    else:
                        logger.warning(
                            f"订阅发送失败，保留 last_notified_illust_id 不变，"
                            f"明确失败下次重试，未决投递需核实。artist={sub.target_id}, illust={illust.id}"
                        )
                        break
                else:
                    update_last_notified_id(
                        sub.chat_id, sub.sub_type, sub.target_id, illust.id
                    )
                await asyncio.sleep(2)

    async def send_update(self, sub, illust):
        """发送更新通知，返回图片是否发送成功。"""
        image_sent = False
        try:
            platform_name = proactive_platform_name(self.context, sub.session_id)
            if self.pixiv_config.subscription_force_forward and platform_name != "aiocqhttp":
                logger.warning("当前平台不支持 Pixiv 强制合并转发，未发送且保留订阅游标。")
                return False
            if platform_name in QQ_OFFICIAL:
                logger.warning("当前 QQ 官方适配器缺少可核实的主动投递回执，暂不发送 Pixiv 订阅，保留游标。")
                return False
            rows = await delivery_status(sub.session_id, [illust.id])
            row = rows.get(illust.id)
            if row and row["state"] == "sent":
                return True
            if row and row["state"] in UNRESOLVED:
                return False
            # 导入 MessageChain 类
            from astrbot.core.message.message_event_result import MessageChain
            from astrbot.api.message_components import Image, Node, Nodes

            # 创建模拟事件对象（用于捕获消息链）
            class MockEvent:
                def chain_result(self, chain):
                    message_chain = MessageChain()
                    message_chain.chain = chain
                    return message_chain

                def plain_result(self, text):
                    message_chain = MessageChain()
                    message_chain.message(text)
                    return message_chain

            mock_event = MockEvent()

            session_id_str = sub.session_id
            detail_message = (
                f"您订阅的 {sub.sub_type} [{sub.target_name}] 有新作品啦！\n"
            )
            detail_message += build_detail_message(illust, is_novel=False)

            # 使用 async for 循环来驱动 send_pixiv_image 生成器
            # 并通过 mock_event 捕获其 yield 的结果
            async for message_content in send_pixiv_image(
                self.client,
                mock_event,
                illust,
                detail_message,
                self.pixiv_config.show_details,
                send_all_pages=True,
            ):
                if message_content:
                    try:
                        if not hasattr(message_content, "chain"):
                            continue

                        node_content = list(message_content.chain or [])
                        if not any(
                            isinstance(component, Image) for component in node_content
                        ):
                            continue

                        if self.pixiv_config.subscription_force_forward:
                            # 订阅消息统一以合并转发发送（即便只有一条），避免图片直接出现在群聊中
                            forward_chain = mock_event.chain_result(
                                [Nodes(nodes=[Node(name="Pixiv订阅", content=node_content)])]
                            )
                            outgoing = forward_chain
                        else:
                            outgoing = message_content
                        outcome = await guarded_send(
                            session_id_str, [illust.id],
                            lambda: send_proactive_image(self.context, session_id_str, outgoing, illust.id),
                            reject_sent=True,
                        )
                        if outcome.status != "sent":
                            logger.warning(f"订阅作品 {illust.id} 发送结果为 {outcome.status}，保留游标")
                            return False
                        image_sent = True
                    finally:
                        try:
                            await cleanup_pixiv_temp_files(message_content)
                        except Exception as error:
                            logger.warning(f"订阅临时文件清理失败: {error}")
            return image_sent

        except Exception as e:
            logger.error(f"发送订阅更新时出错: {e}")
            import traceback

            logger.error(traceback.format_exc())
            return False
