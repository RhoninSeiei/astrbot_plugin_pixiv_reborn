import asyncio
import random
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import uuid4
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from astrbot.api import logger
from astrbot.core.message.message_event_result import MessageChain

from .database import (
    get_all_random_search_groups,
    get_random_tags,
    filter_sent_illusts,
    add_sent_illust,
    cleanup_old_sent_illusts,
    get_schedule_time,
    set_schedule_time,
    remove_schedule_time,
    get_all_schedule_times,
    get_all_random_ranking_groups,
    get_random_rankings,
    get_random_search_group_config,
    add_random_search_send_attempt,
    try_claim_random_search_execution,
    release_random_search_execution,
)
from .tag import (
    build_detail_message,
    FilterConfig,
    validate_and_process_tags,
    filter_illusts_with_reason,
    merge_excluded_tags,
)
from .pixiv_utils import (
    send_pixiv_image,
    cleanup_pixiv_temp_files,
    get_illust_delivery_image_count,
)
from .random_empty_retry import (
    build_retry_source_sequence,
    enforce_random_push_delivery_policy,
    is_random_push_image_failure_notice,
    is_send_timeout_after_accept,
    resolve_retry_depth,
)
from .group_send_lock import get_group_send_lock, get_group_send_lock_registry
from .random_schedule import normalize_schedule_time
from .random_group_config import resolve_random_search_runtime_config
from .delivery_guard import guarded_send, recent_sent_illust_ids
from .proactive_delivery import QQ_OFFICIAL, proactive_platform_name


@dataclass
class RandomSearchExecutionResult:
    completed: bool = True
    had_sendable_candidates: bool = False
    sent_count: int = 0
    sent_image_count: int = 0


@dataclass(frozen=True)
class RandomIllustDeliveryResult:
    illust_ids: frozenset[int] = frozenset()
    image_count: int = 0
    stop_delivery: bool = False


class _RandomDeliveryUnresolved(Exception):
    """Stop retry and candidate/source fallback after a delivery-policy block."""


class RandomSearchService:
    EXECUTION_LEASE_MINUTES = 30
    RANDOM_IMAGE_SEND_RETRIES = 3
    RANDOM_IMAGE_FAILURE_STREAK_LIMIT = 2

    def __init__(self, client_wrapper, pixiv_config, context):
        self.client_wrapper = client_wrapper
        self.client = client_wrapper.client_api
        self.pixiv_config = pixiv_config
        self.context = context

        self.scheduler = AsyncIOScheduler(timezone="Asia/Shanghai")
        self.job = None
        # 使用数据库存储调度时间，不再使用内存字典
        # 防止同一群聊并发执行的状态: {chat_id: bool}
        self.execution_locks = {}
        self.group_locks = get_group_send_lock_registry()

        max_concurrent_jobs = getattr(
            self.pixiv_config, "random_search_max_concurrent_jobs", 2
        )
        try:
            max_concurrent_jobs = int(max_concurrent_jobs)
        except (TypeError, ValueError):
            max_concurrent_jobs = 2
        self.max_concurrent_random_jobs = min(max(max_concurrent_jobs, 1), 8)
        self.global_execution_semaphore = asyncio.Semaphore(
            self.max_concurrent_random_jobs
        )
        self.task_queue = asyncio.Queue()  # 任务队列
        self.is_queue_processor_running = False  # 队列处理器运行状态
        self._queue_processor_task: asyncio.Task | None = None
        self._active_queue_tasks: set[asyncio.Task] = set()
        self._is_running = False

    def start(self):
        """启动后台任务"""
        if not self.scheduler.running:
            self._is_running = True
            self.job = self.scheduler.add_job(
                self._scheduler_tick,
                "interval",
                minutes=1,  # 心跳检查间隔：每分钟检查一次是否有群组达到随机推送时间
                next_run_time=datetime.now() + timedelta(seconds=10),
            )
            # 添加定期清理任务，每天清理一次过期记录
            self.scheduler.add_job(
                self._cleanup_task,
                "cron",
                hour=2,
                minute=0,  # 每天凌晨2点执行
            )

            self.scheduler.start()
            logger.info("Pixiv 随机搜索服务已启动。")

            # 服务启动时，从数据库加载所有调度时间
            self._load_existing_schedules()

    def _load_existing_schedules(self):
        """从数据库加载现有的调度时间"""
        try:
            schedules = get_all_schedule_times()
            logger.info(f"从数据库加载了 {len(schedules)} 个群组的调度时间")
        except Exception as e:
            logger.error(f"加载调度时间失败: {e}")

    async def stop(self):
        """停止后台任务"""
        self._is_running = False
        if self.scheduler.running:
            self.scheduler.shutdown()
            logger.info("Pixiv 随机搜索服务已停止。")

        if self._queue_processor_task and not self._queue_processor_task.done():
            self._queue_processor_task.cancel()
            try:
                await self._queue_processor_task
            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.error(f"等待随机搜索队列处理器停止时出错: {e}")
        self._queue_processor_task = None
        active_tasks = list(self._active_queue_tasks)
        for task in active_tasks:
            task.cancel()
        if active_tasks:
            await asyncio.gather(*active_tasks, return_exceptions=True)
        self._active_queue_tasks.clear()
        self.is_queue_processor_running = False

    def _normalize_schedule_time(self, candidate: datetime) -> datetime:
        return normalize_schedule_time(
            candidate,
            getattr(self.pixiv_config, "random_search_quiet_start", "00:00"),
            getattr(self.pixiv_config, "random_search_quiet_end", "08:00"),
            enabled=getattr(
                self.pixiv_config, "random_search_quiet_hours_enabled", False
            ),
        )

    def _set_schedule_time(self, chat_id: str, candidate: datetime, reason: str):
        normalized = self._normalize_schedule_time(candidate)
        set_schedule_time(chat_id, normalized)
        if normalized != candidate:
            logger.info(
                f"群组 {chat_id}: {reason}处于随机搜索静默时段，已调整到 {normalized}"
            )
        return normalized

    def _resolve_group_runtime_config(self, chat_id: str):
        return resolve_random_search_runtime_config(
            self.pixiv_config, get_random_search_group_config(chat_id)
        )

    def _get_group_interval_range(self, chat_id: str):
        group_config = self._resolve_group_runtime_config(chat_id)
        return group_config.min_interval_minutes, group_config.max_interval_minutes

    def _get_group_lock(self, chat_id: str) -> asyncio.Lock:
        return get_group_send_lock(chat_id)

    def _empty_retry_enabled(self) -> bool:
        return bool(
            getattr(self.pixiv_config, "random_search_empty_retry_enabled", True)
        )

    def _empty_retry_extra_depth(self) -> int:
        value = getattr(self.pixiv_config, "random_search_empty_retry_extra_depth", 3)
        if isinstance(value, bool):
            return 0
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            return 3

    def _empty_retry_sources(self) -> int:
        value = getattr(self.pixiv_config, "random_search_empty_retry_sources", 1)
        if isinstance(value, bool):
            return 0
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            return 1

    def _claim_execution(self, chat_id: str, now: datetime = None) -> str | None:
        current_time = now or datetime.now()
        owner_token = f"{id(self)}:{uuid4().hex}"
        expires_at = current_time + timedelta(minutes=self.EXECUTION_LEASE_MINUTES)
        claimed = try_claim_random_search_execution(
            chat_id,
            now=current_time,
            expires_at=expires_at,
            owner_token=owner_token,
        )
        if claimed:
            return owner_token
        return None

    def _schedule_next_run_from_now(self, chat_id: str, now: datetime, reason: str):
        min_interval, max_interval = self._get_group_interval_range(chat_id)
        next_interval = random.randint(min_interval, max_interval)
        new_execution_time = now + timedelta(minutes=next_interval)
        return self._set_schedule_time(chat_id, new_execution_time, reason)

    def _build_filter_config(self, display_tag_str: str, exclude_tags, chat_id: str):
        group_config = self._resolve_group_runtime_config(chat_id)
        excluded_tags = merge_excluded_tags(
            exclude_tags,
            self.pixiv_config.automatic_push_excluded_tags,
        )
        return FilterConfig(
            **enforce_random_push_delivery_policy(
                {
                    "r18_mode": self.pixiv_config.r18_mode,
                    "filter_r18g_only": self.pixiv_config.filter_r18g_only,
                    "ai_filter_mode": self.pixiv_config.ai_filter_mode,
                    "ai_detection_mode": self.pixiv_config.ai_detection_mode,
                    "display_tag_str": display_tag_str,
                    "return_count": group_config.return_count,
                    "logger": logger,
                    "show_filter_result": self.pixiv_config.show_filter_result,
                    "single_response_mode": self.pixiv_config.single_response_mode,
                    "excluded_tags": excluded_tags,
                    "forward_threshold": self.pixiv_config.forward_threshold,
                    "show_details": self.pixiv_config.show_details,
                    "min_likes": group_config.min_likes,
                }
            )
        )

    def _make_mock_event(self):
        class MockEvent:
            def __init__(self):
                self.bot = None

            def chain_result(self, chain):
                message_chain = MessageChain()
                message_chain.chain = chain
                return message_chain

            def plain_result(self, text):
                message_chain = MessageChain()
                message_chain.message(text)
                return message_chain

            def get_platform_name(self):
                return "unknown"

            def get_group_id(self):
                return None

        return MockEvent()

    def _is_send_timeout_after_accept(self, error) -> bool:
        """判断 QQ sendMsg 是否在受理后等待消息更新回执超时。"""
        return is_send_timeout_after_accept(error)

    def _sent_retention_days(self):
        return getattr(
            getattr(self, "pixiv_config", None), "random_sent_illust_retention_days", 7
        )

    async def _send_message_with_attempt_record(
        self,
        chat_id: str,
        session_id: str,
        source_type: str,
        source_name: str,
        message_content,
        related_illust_ids,
        success_log: str,
        failure_log: str,
    ) -> set[int]:
        """发送消息并记录本次随机搜索发送尝试。"""
        if not message_content:
            return set()

        illust_ids = list(related_illust_ids or [])
        attempt_illust_ids = illust_ids or [None]

        async def transport():
            if hasattr(message_content, "chain"):
                return await self.context.send_message(session_id, message_content)
            elif isinstance(message_content, MessageChain):
                return await self.context.send_message(session_id, message_content)
            elif isinstance(message_content, list):
                raise TypeError("random_search 收到 list 类型消息内容，无法发送")
            else:
                chain = MessageChain().message(str(message_content))
                return await self.context.send_message(session_id, chain)

        try:
            if proactive_platform_name(self.context, session_id) in QQ_OFFICIAL:
                logger.warning("当前 QQ 官方适配器缺少可核实的主动投递回执，暂不执行 Pixiv 随机推送。")
                raise _RandomDeliveryUnresolved("QQ Official receipt unavailable")
            outcome = await guarded_send(
                session_id, illust_ids, transport,
                sent_retention_days=self._sent_retention_days(),
            )
            success = outcome.status == "sent"
            # Attempt history is observability, not the durable delivery gate.
            try:
                for illust_id in attempt_illust_ids:
                    await self._record_random_search_send_attempt(
                        chat_id=chat_id,
                        session_id=session_id,
                        source_type=source_type,
                        source_name=source_name,
                        illust_id=illust_id,
                        success=success,
                        error_message=(
                            None if success
                            else f"{outcome.status}: {outcome.error or 'unresolved delivery'}"
                        ),
                    )
            except Exception as error:
                logger.error(f"随机推送尝试日志写入失败: {error}")
            if success:
                logger.info(success_log)
                return set(illust_ids)
            if outcome.status in ("unknown", "blocked"):
                logger.warning(f"{failure_log}: {outcome.status}，停止自动补发，需核实投递状态")
                raise _RandomDeliveryUnresolved(outcome.status)
            logger.error(f"{failure_log}: {outcome.error}")
            return set()
        finally:
            try:
                await cleanup_pixiv_temp_files(message_content)
            except Exception as error:
                logger.warning(f"随机推送临时文件清理失败: {error}")

    async def _record_random_search_send_attempt(self, **kwargs):
        await asyncio.to_thread(add_random_search_send_attempt, **kwargs)

    def _get_illust_id(self, item) -> int | None:
        try:
            item_id = getattr(item, "id", None)
            if item_id is not None:
                return int(item_id)
        except Exception:
            pass
        try:
            if isinstance(item, dict) and "id" in item:
                return int(item["id"])
        except Exception:
            pass
        return None

    async def _send_random_illust_with_retry(
        self,
        chat_id: str,
        session_id: str,
        source_type: str,
        source_name: str,
        illust,
        config: FilterConfig,
    ) -> RandomIllustDeliveryResult:
        illust_id = self._get_illust_id(illust)
        related_ids = [illust_id] if illust_id is not None else []
        detail_message = build_detail_message(illust, is_novel=False)

        for attempt in range(1, self.RANDOM_IMAGE_SEND_RETRIES + 1):
            yielded_message = False
            try:
                mock_event = self._make_mock_event()
                async for message_content in send_pixiv_image(
                    self.client,
                    mock_event,
                    illust,
                    detail_message,
                    show_details=config.show_details,
                    send_all_pages=True,
                ):
                    yielded_message = True
                    if is_random_push_image_failure_notice(message_content):
                        await cleanup_pixiv_temp_files(message_content)
                        logger.warning(
                            "随机推送图片下载失败，作品 %s 第 %s/%s 次尝试失败。"
                            % (
                                illust_id or "unknown",
                                attempt,
                                self.RANDOM_IMAGE_SEND_RETRIES,
                            )
                        )
                        continue

                    logger.info(f"准备向 session_id: {session_id} 发送消息")
                    if hasattr(message_content, "chain"):
                        logger.info(f"消息链长度: {len(message_content.chain)}")

                    sent_ids = await self._send_message_with_attempt_record(
                        chat_id=chat_id,
                        session_id=session_id,
                        source_type=source_type,
                        source_name=source_name,
                        message_content=message_content,
                        related_illust_ids=related_ids,
                        success_log=f"消息已发送至 {session_id}",
                        failure_log=f"向 {session_id} 发送消息失败",
                    )
                    if sent_ids:
                        return RandomIllustDeliveryResult(
                            illust_ids=frozenset(sent_ids),
                            image_count=get_illust_delivery_image_count(illust, True),
                        )

                    logger.warning(
                        "随机推送消息发送失败，作品 %s 第 %s/%s 次尝试失败。"
                        % (
                            illust_id or "unknown",
                            attempt,
                            self.RANDOM_IMAGE_SEND_RETRIES,
                        )
                    )

                if not yielded_message:
                    logger.warning(
                        "随机推送未生成可发送消息，作品 %s 第 %s/%s 次尝试失败。"
                        % (
                            illust_id or "unknown",
                            attempt,
                            self.RANDOM_IMAGE_SEND_RETRIES,
                        )
                    )
            except _RandomDeliveryUnresolved:
                return RandomIllustDeliveryResult(stop_delivery=True)
            except Exception as e:
                logger.warning(
                    "随机推送处理作品 %s 第 %s/%s 次尝试异常: %s"
                    % (
                        illust_id or "unknown",
                        attempt,
                        self.RANDOM_IMAGE_SEND_RETRIES,
                        e,
                    )
                )

            if attempt < self.RANDOM_IMAGE_SEND_RETRIES:
                await asyncio.sleep(1)

        await self._record_random_search_send_attempt(
            chat_id=chat_id,
            session_id=session_id,
            source_type=source_type,
            source_name=source_name,
            illust_id=illust_id,
            success=False,
            error_message="图片下载或消息发送连续失败，随机推送已静默回退",
        )
        logger.warning(
            "随机推送作品 %s 连续 %s 次下载或发送失败，准备尝试其他候选作品。"
            % (illust_id or "unknown", self.RANDOM_IMAGE_SEND_RETRIES)
        )
        return RandomIllustDeliveryResult()

    async def _send_random_illusts_with_fallback(
        self,
        chat_id: str,
        session_id: str,
        source_type: str,
        source_name: str,
        initial_illusts,
        config: FilterConfig,
    ) -> RandomSearchExecutionResult:
        filtered_illusts, filter_msgs = filter_illusts_with_reason(
            initial_illusts, config
        )
        logger.info(
            "随机搜索条件过滤统计: 群组 %s, 来源 %s:%s, 待过滤 %s 个，通过 %s 个，剔除 %s 个。"
            % (
                chat_id,
                source_type,
                source_name,
                len(initial_illusts),
                len(filtered_illusts),
                len(initial_illusts) - len(filtered_illusts),
            )
        )

        if not filtered_illusts:
            if filter_msgs:
                for msg in filter_msgs:
                    logger.info(f"随机搜索候选为空: {msg}")
            else:
                logger.info("随机搜索候选为空: 共享过滤后无可发送作品")
            return RandomSearchExecutionResult(had_sendable_candidates=False)

        candidates = list(filtered_illusts)
        candidate_ids = [self._get_illust_id(item) for item in candidates]
        candidate_ids = [value for value in candidate_ids if value is not None]
        if candidate_ids:
            try:
                recent_ids = await recent_sent_illust_ids(
                    session_id, candidate_ids, self._sent_retention_days()
                )
            except Exception as error:
                logger.error(f"随机推送投递账本读取失败，停止本次推送: {error}")
                return RandomSearchExecutionResult(completed=False)
            candidates = [
                item for item in candidates
                if self._get_illust_id(item) not in recent_ids
            ]
        if not candidates:
            return RandomSearchExecutionResult(had_sendable_candidates=False)
        random.shuffle(candidates)

        try:
            target_count = max(0, int(config.return_count))
        except (TypeError, ValueError):
            target_count = 1

        if target_count <= 0:
            logger.info("随机推送 return_count 小于等于 0，本次无作品发送。")
            return RandomSearchExecutionResult(had_sendable_candidates=True)

        sent_illust_ids = set()
        sent_image_count = 0
        consecutive_failures = 0
        stopped = False

        for illust in candidates:
            if sent_image_count >= target_count:
                break

            delivery = await self._send_random_illust_with_retry(
                chat_id=chat_id,
                session_id=session_id,
                source_type=source_type,
                source_name=source_name,
                illust=illust,
                config=config,
            )
            if delivery.stop_delivery:
                stopped = True
                break
            if delivery.illust_ids:
                new_sent_ids = set(delivery.illust_ids) - sent_illust_ids
                for illust_id in new_sent_ids:
                    await asyncio.to_thread(add_sent_illust, illust_id, chat_id)
                sent_illust_ids.update(delivery.illust_ids)
                sent_image_count += delivery.image_count
                consecutive_failures = 0
                continue

            consecutive_failures += 1
            if consecutive_failures >= self.RANDOM_IMAGE_FAILURE_STREAK_LIMIT:
                logger.warning(
                    "随机推送连续 %s 个候选作品失败，已静默停止本次推送: chat_id=%s, source=%s:%s"
                    % (
                        self.RANDOM_IMAGE_FAILURE_STREAK_LIMIT,
                        chat_id,
                        source_type,
                        source_name,
                    )
                )
                break

        if sent_illust_ids:
            logger.info(f"群组 {chat_id}: 已记录 {len(sent_illust_ids)} 个作品的发送记录")

        return RandomSearchExecutionResult(
            completed=not stopped,
            had_sendable_candidates=True,
            sent_count=len(sent_illust_ids),
            sent_image_count=sent_image_count,
        )

    async def _scheduler_tick(self):
        """
        检查是否有群组需要执行搜索，并将其加入队列。
        """
        if not self.client or not self._is_running:
            return

        try:
            # 启动队列处理器（如果尚未运行）
            if (
                not self._queue_processor_task
                or self._queue_processor_task.done()
                or not self.is_queue_processor_running
            ):
                self._queue_processor_task = asyncio.create_task(
                    self._task_queue_processor()
                )
                self.is_queue_processor_running = True
                logger.info("RandomSearchService 队列处理器已启动")

            # 获取所有配置了标签的群组
            # groups = get_all_random_search_groups()
            tag_groups, ranking_groups = await asyncio.gather(
                asyncio.to_thread(get_all_random_search_groups),
                asyncio.to_thread(get_all_random_ranking_groups),
            )
            groups = list(set(tag_groups + ranking_groups))

            now = datetime.now()

            pending_tasks = []

            for chat_id in groups:
                # 初始化执行锁
                if chat_id not in self.execution_locks:
                    self.execution_locks[chat_id] = False

                # 从数据库获取下次执行时间
                next_execution_time = await asyncio.to_thread(
                    get_schedule_time, chat_id
                )

                # 如果是第一次看到这个群组，立即或稍后调度
                if next_execution_time is None:
                    # 初始延迟，避免同时启动，使用用户配置的间隔范围
                    min_interval, max_interval = await asyncio.to_thread(
                        self._get_group_interval_range, chat_id
                    )

                    delay_minutes = random.randint(min_interval, max_interval)
                    next_execution_time = now + timedelta(minutes=delay_minutes)
                    scheduled_time = await asyncio.to_thread(
                        self._set_schedule_time,
                        chat_id,
                        next_execution_time,
                        "首次调度时间",
                    )
                    logger.info(
                        f"群组 {chat_id}: 首次调度随机搜索，将在 {scheduled_time} 执行"
                    )
                    continue

                # 检查是否到了运行时间且当前没有执行任务
                if now >= next_execution_time and not self.execution_locks[chat_id]:
                    next_allowed_time = self._normalize_schedule_time(now)
                    if next_allowed_time != now:
                        await asyncio.to_thread(
                            set_schedule_time, chat_id, next_allowed_time
                        )
                        logger.info(
                            f"群组 {chat_id}: 当前处于随机搜索静默时段，推迟到 {next_allowed_time}"
                        )
                        continue
                    claim_token = await asyncio.to_thread(
                        self._claim_execution, chat_id, now
                    )
                    if not claim_token:
                        logger.info(f"群组 {chat_id}: 已有随机搜索执行领取，跳过本次入队")
                        continue
                    logger.info(f"群组 {chat_id}: 已领取随机搜索执行权，准备加入队列")
                    pending_tasks.append((chat_id, claim_token))

            # 将所有待执行的群组加入队列
            for task_item in pending_tasks:
                chat_id, claim_token = task_item
                try:
                    await self.task_queue.put(task_item)
                    logger.info(f"群组 {chat_id}: 已加入随机搜索队列")
                except Exception as e:
                    await asyncio.to_thread(
                        release_random_search_execution, chat_id, claim_token
                    )
                    logger.error(f"将群组 {chat_id} 加入队列失败: {e}")

        except Exception as e:
            logger.error(f"RandomSearchService 调度器 tick 出错: {e}")

    async def _task_queue_processor(self):
        """
        任务队列处理器，按全局并发上限派发队列中的搜索任务。
        """
        logger.info("RandomSearchService 任务队列处理器开始运行")
        try:
            while self._is_running:
                try:
                    task_item = await self.task_queue.get()
                    if isinstance(task_item, tuple):
                        chat_id, claim_token = task_item
                    else:
                        chat_id = task_item
                        claim_token = None

                    task = asyncio.create_task(
                        self._process_queue_item(chat_id, claim_token)
                    )
                    self._active_queue_tasks.add(task)
                    task.add_done_callback(self._active_queue_tasks.discard)

                except asyncio.CancelledError:
                    logger.info("RandomSearchService 任务队列处理器被取消")
                    break
                except Exception as e:
                    logger.error(f"RandomSearchService 任务队列处理器出错: {e}")
                    # 短暂延迟后继续处理下一个任务
                    await asyncio.sleep(5)
        finally:
            self.is_queue_processor_running = False
            self._queue_processor_task = None

    async def _process_queue_item(self, chat_id: str, claim_token: str | None):
        async with self.global_execution_semaphore:
            group_lock = self._get_group_lock(chat_id)
            if group_lock.locked() or self.execution_locks.get(chat_id, False):
                logger.warning(f"群组 {chat_id} 已在执行状态，跳过本次任务")
                if claim_token:
                    await asyncio.to_thread(
                        release_random_search_execution, chat_id, claim_token
                    )
                self.task_queue.task_done()
                return

            async with group_lock:
                if claim_token is None:
                    claim_token = await asyncio.to_thread(
                        self._claim_execution, chat_id
                    )
                    if not claim_token:
                        logger.info(
                            f"群组 {chat_id}: 已有随机搜索执行领取，跳过本次任务"
                        )
                        self.task_queue.task_done()
                        return

                self.execution_locks[chat_id] = True

                try:
                    logger.info(f"开始执行群组 {chat_id} 的随机搜索")
                    await self.execute_search_for_group(chat_id)

                    now = datetime.now()
                    scheduled_time = await asyncio.to_thread(
                        self._schedule_next_run_from_now,
                        chat_id,
                        now,
                        "下次调度时间",
                    )
                    logger.info(
                        f"群组 {chat_id}: 随机搜索已执行。下次运行时间为 {scheduled_time}。"
                    )

                except Exception as e:
                    logger.error(f"执行群组 {chat_id} 的随机搜索时出错: {e}")
                    try:
                        now = datetime.now()
                        scheduled_time = await asyncio.to_thread(
                            self._schedule_next_run_from_now,
                            chat_id,
                            now,
                            "异常后的下次调度时间",
                        )
                        logger.info(
                            f"群组 {chat_id}: 随机搜索执行异常。下次运行时间为 {scheduled_time}。"
                        )
                    except Exception as schedule_error:
                        logger.error(
                            f"为群组 {chat_id} 写入异常后的下次调度时间失败: {schedule_error}"
                        )
                finally:
                    self.execution_locks[chat_id] = False
                    await asyncio.to_thread(
                        release_random_search_execution, chat_id, claim_token
                    )
                    self.task_queue.task_done()

    async def _cleanup_task(self):
        """定期清理过期记录的任务"""
        try:
            logger.info("开始清理过期的已发送作品记录...")
            # 获取配置
            days = max(
                self.pixiv_config.random_sent_illust_retention_days,
                getattr(
                    self.pixiv_config,
                    "llm_tool_sent_illust_retention_days",
                    45,
                ),
            )

            # 使用 to_thread 防止数据库操作阻塞异步循环
            await asyncio.to_thread(cleanup_old_sent_illusts, days=days)
            logger.info("清理过期记录任务完成。")
        except Exception as e:
            logger.error(f"清理过期记录任务出错: {e}")

    async def execute_search_for_group(self, chat_id: str) -> int:
        """为特定群组执行随机搜索（标签或排行榜）"""
        tags, rankings = await asyncio.gather(
            asyncio.to_thread(get_random_tags, chat_id),
            asyncio.to_thread(get_random_rankings, chat_id),
        )

        if not tags and not rankings:
            return 0

        # 随机选择执行标签搜索或排行榜搜索
        all_options = []
        for tag in tags:
            all_options.append(("tag", tag))
        for ranking in rankings:
            all_options.append(("ranking", ranking))

        selected = random.choice(all_options)
        if self._empty_retry_enabled():
            source_sequence = build_retry_source_sequence(
                all_options, selected, self._empty_retry_sources()
            )
        else:
            source_sequence = [selected]

        first_option = source_sequence[0]

        for index, option in enumerate(source_sequence):
            if index > 0:
                logger.info(
                    f"群组 {chat_id}: 前一个随机搜索来源无可发送作品，尝试补抽其他来源"
                )

            if option[0] == "tag":
                result = await self._execute_tag_search(chat_id, option[1])
            else:
                result = await self._execute_ranking_search(chat_id, option[1])

            if not result.completed:
                return result.sent_count
            if result.had_sendable_candidates:
                return result.sent_count

        logger.info(
            f"群组 {chat_id}: 随机搜索所有来源均无可发送作品，已静默结束本次任务"
        )
        return 0

    def _option_name(self, option) -> str:
        if option[0] == "tag":
            return option[1].tag
        return option[1].mode

    def _option_session_id(self, option) -> str:
        return option[1].session_id

    async def _send_no_result_notice(self, chat_id: str, option):
        source_type = option[0]
        source_name = self._option_name(option)
        session_id = self._option_session_id(option)
        message_content = MessageChain().message("没有找到符合条件的作品。")
        await self._send_message_with_attempt_record(
            chat_id=chat_id,
            session_id=session_id,
            source_type=source_type,
            source_name=source_name,
            message_content=message_content,
            related_illust_ids=[],
            success_log=f"随机搜索空结果提示已发送至 {session_id}",
            failure_log=f"向 {session_id} 发送随机搜索空结果提示失败",
        )

    async def _fetch_tag_illusts(
        self,
        chat_id: str,
        raw_tag: str,
        search_params: dict,
        page_limit: int,
        all_illusts=None,
        page_count: int = 0,
        next_params=None,
    ):
        all_illusts = list(all_illusts or [])
        next_params = next_params or search_params.copy()

        while next_params:
            if page_limit > 0 and page_count >= page_limit:
                break

            json_result = await self.client_wrapper.call_pixiv_api(
                self.client.search_illust, **next_params
            )

            if not json_result or not hasattr(json_result, "illusts"):
                break

            current_illusts = json_result.illusts
            if current_illusts:
                unsent_illusts = await asyncio.to_thread(
                    filter_sent_illusts,
                    current_illusts,
                    chat_id,
                    self.pixiv_config.random_sent_illust_retention_days,
                )
                all_illusts.extend(unsent_illusts)
                page_count += 1
                logger.info(
                    f"标签 {raw_tag} 的随机搜索：已获取第 {page_count} 页，"
                    f"找到 {len(current_illusts)} 个插画，发送缓存过滤后保留 {len(unsent_illusts)} 个候选"
                )

                if page_count % 3 == 0:
                    logger.info(
                        f"标签 {raw_tag} 搜索进行中：已获取 {page_count} 页，共 {len(all_illusts)} 个结果..."
                    )
            else:
                break

            next_url = json_result.next_url
            next_params = self.client.parse_qs(next_url) if next_url else None

            if next_params:
                await asyncio.sleep(0.5)

        return all_illusts, page_count, next_params

    async def _send_tag_search_results(
        self,
        chat_id: str,
        session_id: str,
        raw_tag: str,
        display_tags: str,
        exclude_tags,
        all_illusts,
    ) -> RandomSearchExecutionResult:
        initial_illusts = list(all_illusts)
        logger.info(
            "标签 %s 的随机搜索发送缓存过滤统计: 累计未发送候选 %s 个，开始条件过滤。"
            % (raw_tag, len(initial_illusts))
        )

        if not initial_illusts:
            logger.info(f"标签 {raw_tag} 的随机搜索过滤已发送记录后无可用作品。")
            return RandomSearchExecutionResult(had_sendable_candidates=False)

        config = self._build_filter_config(
            display_tag_str=f"随机:{display_tags}",
            exclude_tags=exclude_tags,
            chat_id=chat_id,
        )
        result = await self._send_random_illusts_with_fallback(
            chat_id=chat_id,
            session_id=session_id,
            source_type="tag",
            source_name=raw_tag,
            initial_illusts=initial_illusts,
            config=config,
        )
        if not result.had_sendable_candidates:
            logger.info(f"标签 {raw_tag} 的随机搜索共享过滤后无可用作品。")
        return result

    async def _execute_tag_search(
        self, chat_id: str, selected_tag_entry
    ) -> RandomSearchExecutionResult:
        """执行标签搜索"""
        raw_tag = selected_tag_entry.tag
        session_id = selected_tag_entry.session_id

        logger.info(f"正在为群组 {chat_id} 执行随机标签搜索，标签: {raw_tag}")

        # 如果需要则认证
        if not await self.client_wrapper.authenticate():
            logger.error(f"群组 {chat_id} 的随机搜索失败: 认证失败。")
            return RandomSearchExecutionResult(completed=False)

        # 处理标签
        tag_result = validate_and_process_tags(raw_tag)
        if not tag_result["success"]:
            logger.warning(
                f"标签 {raw_tag} 的随机搜索验证失败: {tag_result['error_message']}"
            )
            return RandomSearchExecutionResult(completed=False)

        search_tags = tag_result["search_tags"]
        exclude_tags = tag_result["exclude_tags"]
        display_tags = tag_result["display_tags"]

        try:
            # 准备搜索参数，参考 pixiv_deepsearch 的实现
            search_params = {
                "word": search_tags,
                "search_target": "partial_match_for_tags",
                "sort": "popular_desc",
                "filter": "for_ios",
                "req_auth": True,
            }

            deep_search_depth = self.pixiv_config.deep_search_depth
            all_illusts, page_count, next_params = await self._fetch_tag_illusts(
                chat_id, raw_tag, search_params, deep_search_depth
            )

            if not all_illusts and page_count == 0:
                logger.info(f"标签 {raw_tag} 的随机搜索未返回结果。")
                return RandomSearchExecutionResult(had_sendable_candidates=False)

            # 记录找到的总数量，与 pixiv_deepsearch 保持一致
            initial_count = len(all_illusts)
            logger.info(
                f"标签 {raw_tag} 的随机搜索完成，共获取 {page_count} 页，找到 {initial_count} 个插画，开始过滤处理..."
            )

            result = await self._send_tag_search_results(
                chat_id,
                session_id,
                raw_tag,
                display_tags,
                exclude_tags,
                all_illusts,
            )
            if result.had_sendable_candidates:
                return result

            current_depth = deep_search_depth
            while self._empty_retry_enabled() and next_params:
                retry_depth = resolve_retry_depth(
                    current_depth, self._empty_retry_extra_depth()
                )
                if retry_depth == current_depth:
                    break
                logger.info(
                    f"标签 {raw_tag} 在前 {page_count} 页无可发送作品，扩大搜索范围到 {retry_depth} 页"
                )
                all_illusts, page_count, next_params = await self._fetch_tag_illusts(
                    chat_id,
                    raw_tag,
                    search_params,
                    retry_depth,
                    all_illusts=all_illusts,
                    page_count=page_count,
                    next_params=next_params,
                )
                logger.info(
                    f"标签 {raw_tag} 的扩大搜索完成，共获取 {page_count} 页，找到 {len(all_illusts)} 个插画，重新过滤处理..."
                )
                result = await self._send_tag_search_results(
                    chat_id,
                    session_id,
                    raw_tag,
                    display_tags,
                    exclude_tags,
                    all_illusts,
                )
                if result.had_sendable_candidates:
                    return result
                current_depth = retry_depth

            return result

        except Exception as e:
            logger.error(f"为群组 {chat_id} 执行随机标签搜索时出错: {e}")
            return RandomSearchExecutionResult(completed=False)

    async def _execute_ranking_search(
        self, chat_id: str, ranking_config
    ) -> RandomSearchExecutionResult:
        """执行排行榜搜索"""
        mode = ranking_config.mode
        date = ranking_config.date
        session_id = ranking_config.session_id

        logger.info(
            f"正在为群组 {chat_id} 执行随机排行榜搜索，模式: {mode}, 日期: {date}"
        )

        if not await self.client_wrapper.authenticate():
            logger.error(f"群组 {chat_id} 的随机排行榜搜索失败: 认证失败。")
            return RandomSearchExecutionResult(completed=False)

        try:
            ranking_result = await self.client_wrapper.call_pixiv_api(
                self.client.illust_ranking, mode=mode, date=date
            )
            initial_illusts = ranking_result.illusts if ranking_result.illusts else []

            if not initial_illusts:
                logger.info(f"排行榜 {mode} 的随机搜索未返回结果。")
                return RandomSearchExecutionResult(had_sendable_candidates=False)

            # Pixiv 排行榜接口在非 manga 模式下也可能混入 type=manga 的作品，这里主动过滤掉
            if mode and "manga" not in str(mode).lower():
                before_count = len(initial_illusts)
                initial_illusts = [
                    i for i in initial_illusts if getattr(i, "type", None) != "manga"
                ]
                filtered_count = before_count - len(initial_illusts)
                if filtered_count:
                    logger.info(
                        f"排行榜 {mode}：已过滤 {filtered_count} 个漫画作品(manga)。"
                    )

            # 过滤已发送的作品
            before_sent_filter_count = len(initial_illusts)
            initial_illusts = await asyncio.to_thread(
                filter_sent_illusts,
                initial_illusts,
                chat_id,
                self.pixiv_config.random_sent_illust_retention_days,
            )
            logger.info(
                "排行榜 %s 的随机搜索发送缓存过滤统计: 累计结果 %s 个，已发送缓存过滤 %s 个，待条件过滤 %s 个。"
                % (
                    mode,
                    before_sent_filter_count,
                    before_sent_filter_count - len(initial_illusts),
                    len(initial_illusts),
                )
            )

            if not initial_illusts:
                logger.info(f"排行榜 {mode} 的随机搜索过滤后无可用作品。")
                return RandomSearchExecutionResult(had_sendable_candidates=False)

            config = self._build_filter_config(
                display_tag_str=f"随机排行榜:{mode}",
                exclude_tags=[],
                chat_id=chat_id,
            )
            result = await self._send_random_illusts_with_fallback(
                chat_id=chat_id,
                session_id=session_id,
                source_type="ranking",
                source_name=mode,
                initial_illusts=initial_illusts,
                config=config,
            )
            if not result.had_sendable_candidates:
                logger.info(f"排行榜 {mode} 的随机搜索共享过滤后无可用作品。")
            return result

        except Exception as e:
            logger.error(f"为群组 {chat_id} 执行随机排行榜搜索时出错: {e}")
            return RandomSearchExecutionResult(completed=False)

    def suspend_group_search(self, chat_id: str):
        """暂停指定群组的随机搜索"""
        try:
            # 移除该群组的调度时间
            remove_schedule_time(chat_id)
            logger.info(f"已移除群组 {chat_id} 的调度时间")
        except Exception as e:
            logger.error(f"移除群组 {chat_id} 调度时间失败: {e}")

    def resume_group_search(self, chat_id: str):
        """恢复指定群组的随机搜索"""
        try:
            # 重新设置调度时间，使用用户配置的间隔范围
            now = datetime.now()
            min_interval, max_interval = self._get_group_interval_range(chat_id)

            # 恢复时使用较短的延迟，但仍在用户配置范围内
            delay_minutes = random.randint(min_interval, max_interval)
            next_time = now + timedelta(minutes=delay_minutes)
            set_schedule_time(chat_id, next_time)
            logger.info(
                f"群组 {chat_id} 随机搜索已恢复，将在 {delay_minutes} 分钟后执行"
            )
        except Exception as e:
            logger.error(f"恢复群组 {chat_id} 调度时间失败: {e}")

    def get_queue_status(self) -> dict:
        """获取队列状态信息，用于调试和监控"""
        return {
            "queue_size": self.task_queue.qsize(),
            "is_queue_processor_running": self.is_queue_processor_running,
            "max_concurrent_random_jobs": self.max_concurrent_random_jobs,
            "active_queue_tasks": len(self._active_queue_tasks),
            "execution_locks": dict(self.execution_locks),
            "active_groups": [
                chat_id for chat_id, locked in self.execution_locks.items() if locked
            ],
        }

    async def force_execute_group(self, chat_id: str) -> bool:
        """强制执行指定群组的随机搜索（用于调试）"""
        if chat_id not in self.execution_locks:
            self.execution_locks[chat_id] = False

        if self.execution_locks[chat_id] or self._get_group_lock(chat_id).locked():
            logger.warning(f"群组 {chat_id} 已在执行状态，无法强制执行")
            return False

        try:
            await self.task_queue.put((chat_id, None))
            logger.info(f"群组 {chat_id} 已强制加入执行队列")
            return True
        except Exception as e:
            logger.error(f"强制执行群组 {chat_id} 失败: {e}")
            return False
