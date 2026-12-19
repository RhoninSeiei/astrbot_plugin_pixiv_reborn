import peewee as pw
from functools import wraps
from datetime import datetime, timedelta
from typing import NamedTuple
from astrbot.api import logger
from astrbot.api.star import StarTools
from .history import sent_times

# 使用 StarTools 获取标准数据目录
data_dir = StarTools.get_data_dir("pixiv_search")
data_dir.mkdir(parents=True, exist_ok=True)

# 数据库文件路径
db_path = data_dir / "subscriptions.db"
db = pw.SqliteDatabase(
    str(db_path),
    pragmas={
        "journal_mode": "wal",
        "cache_size": -2048,
        "foreign_keys": 1,
    },
)


def _db_operation(function):
    """Peewee stores connections per thread. Close only ones opened by this operation."""
    @wraps(function)
    def scoped(*args, **kwargs):
        owned = db.is_closed()
        try:
            return function(*args, **kwargs)
        finally:
            if owned and not db.is_closed():
                db.close()
    return scoped


class BaseModel(pw.Model):
    class Meta:
        database = db


class Subscription(BaseModel):
    """订阅模型"""

    chat_id = pw.CharField()  # 订阅来源的聊天ID (群号或用户QQ号)
    session_id = pw.TextField()  # 用于发送通知的完整会话ID (JSON字符串)
    sub_type = pw.CharField()  # 订阅类型: 'artist'
    target_id = pw.CharField()  # 订阅目标 ID (画师ID)
    target_name = pw.CharField(null=True)  # 订阅目标的名称（画师名）
    last_notified_illust_id = pw.BigIntegerField(default=0)  # 最后通知的作品 ID

    class Meta:
        primary_key = pw.CompositeKey("chat_id", "sub_type", "target_id")


class RandomSearchTag(BaseModel):
    """随机搜索标签模型"""

    chat_id = pw.CharField()  # 群号
    session_id = pw.TextField()  # 用于发送消息
    tag = pw.CharField()  # 搜索标签
    is_suspended = pw.BooleanField(default=False)  # 是否暂停随机搜索

    class Meta:
        primary_key = pw.CompositeKey("chat_id", "tag")


class SentIllust(BaseModel):
    """已发送的作品记录模型，用于去重"""

    illust_id = pw.BigIntegerField()  # 作品ID
    chat_id = pw.CharField()  # 群聊ID
    sent_at = pw.DateTimeField()  # 发送时间

    class Meta:
        primary_key = pw.CompositeKey("illust_id", "chat_id")


class RandomRankingConfig(BaseModel):
    """随机排行榜配置模型"""

    chat_id = pw.CharField()  # 群号
    session_id = pw.TextField()  # 用于发送消息
    mode = pw.CharField()  # 排行榜模式
    date = pw.CharField(null=True)  # 可选的日期参数
    is_suspended = pw.BooleanField(default=False)  # 是否暂停

    class Meta:
        primary_key = pw.CompositeKey("chat_id", "mode")


class RandomSearchSchedule(BaseModel):
    """随机搜索调度时间模型"""

    chat_id = pw.CharField()  # 群聊ID
    next_execution_time = pw.DateTimeField()  # 下次执行时间

    class Meta:
        primary_key = pw.CompositeKey("chat_id")


class RandomSearchGroupConfig(BaseModel):
    """随机搜索按群覆盖配置"""

    chat_id = pw.CharField(primary_key=True)
    return_count = pw.IntegerField(null=True)
    min_likes = pw.IntegerField(null=True)
    min_interval_minutes = pw.IntegerField(null=True)
    max_interval_minutes = pw.IntegerField(null=True)


class RandomSearchSendAttempt(BaseModel):
    """随机搜索发送尝试记录。"""

    id = pw.AutoField()
    chat_id = pw.CharField()
    session_id = pw.TextField()
    source_type = pw.CharField()
    source_name = pw.CharField(null=True)
    illust_id = pw.BigIntegerField(null=True)
    success = pw.BooleanField(default=False)
    error_message = pw.TextField(null=True)
    created_at = pw.DateTimeField(default=datetime.now)


class RandomSearchExecutionClaim(BaseModel):
    """随机搜索执行领取记录，用于跨服务实例防重。"""

    chat_id = pw.CharField(primary_key=True)
    owner_token = pw.TextField(null=True)
    claimed_at = pw.DateTimeField(default=datetime.now)
    expires_at = pw.DateTimeField()


def list_unresolved_deliveries(session_id: str) -> list[dict]:
    """List only this exact unified session's pending/unknown sends; errors propagate."""
    from .delivery_guard import get_delivery_ledger

    return get_delivery_ledger().unresolved(session_id)


def resolve_delivery(session_id: str, illust_id: int, delivered: bool) -> bool:
    """Explicit admin reconciliation, never an automatic retry/retention operation.

    Unknown is resolvable immediately; pending requires 24h and an operator-enforced
    interval without active sends. Sent preserves confirmed cursor recovery; failed
    permits retry. The CAS token prevents stale callbacks from changing this result.
    """
    from .delivery_guard import get_delivery_ledger

    if not isinstance(delivered, bool):
        return False
    ledger = get_delivery_ledger()
    rows = ledger.status(session_id, [illust_id])
    row = rows.get(illust_id)
    if row is None:
        return False
    try:
        ledger.reconcile(
            session_id, [illust_id], row["attempt_token"],
            "sent" if delivered else "failed",
            "Admin confirmed delivery" if delivered else "Admin authorized resend after verification",
        )
    except ValueError:
        return False
    return True


def _coerce_schedule_time(value, chat_id: str = ""):
    """将数据库中的调度时间统一转换为 datetime。"""
    if value is None:
        return None

    if isinstance(value, datetime):
        return value

    prefix = f"群组 {chat_id} " if chat_id else ""

    # 兼容历史版本可能存储的 Unix 时间戳
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(value)
        except (ValueError, OSError, OverflowError):
            logger.warning(f"{prefix}调度时间时间戳无效: {value!r}")
            return None

    # 兼容字符串格式（包括 datetime 字符串和时间戳字符串）
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None

        for fmt in (
            "%Y-%m-%d %H:%M:%S.%f",
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%dT%H:%M:%S.%f",
            "%Y-%m-%dT%H:%M:%S",
        ):
            try:
                return datetime.strptime(raw, fmt)
            except ValueError:
                continue

        try:
            return datetime.fromtimestamp(float(raw))
        except (ValueError, OSError, OverflowError):
            logger.warning(f"{prefix}调度时间字符串格式无法解析: {value!r}")
            return None

    logger.warning(f"{prefix}调度时间类型异常: {type(value).__name__}, 值: {value!r}")
    return None


def initialize_database():
    """初始化数据库，创建表"""
    try:
        db.connect(reuse_if_open=True)
        if not Subscription.table_exists():
            db.create_tables([Subscription])
            logger.info("数据库初始化成功，数据表 subscription 已创建。")

        if not RandomSearchTag.table_exists():
            db.create_tables([RandomSearchTag])
            logger.info("数据库初始化成功，数据表 random_search_tag 已创建。")
        else:
            # 检查字段是否完整，如果不完整（比如开发过程中的残留），则重建表
            try:
                columns = [c.name for c in db.get_columns("randomsearchtag")]
                if "tag" not in columns:
                    logger.warning("检测到 random_search_tag 表结构不完整，正在重建...")
                    db.drop_tables([RandomSearchTag])
                    db.create_tables([RandomSearchTag])
                    logger.info("random_search_tag 表重建完成。")
                elif "is_suspended" not in columns:
                    # 添加新的 is_suspended 字段
                    logger.info(
                        "正在更新 random_search_tag 表结构，添加 is_suspended 字段..."
                    )
                    db.execute_sql(
                        "ALTER TABLE randomsearchtag ADD COLUMN is_suspended BOOLEAN DEFAULT FALSE"
                    )
                    logger.info("random_search_tag 表结构更新完成。")
            except Exception as e:
                logger.warning(
                    f"检查 random_search_tag 表结构时出错 (可能表名不匹配): {e}"
                )

        if not SentIllust.table_exists():
            db.create_tables([SentIllust])
            logger.info("数据库初始化成功，数据表 sent_illust 已创建。")
        _ensure_database_indexes()

        if not RandomSearchSchedule.table_exists():
            db.create_tables([RandomSearchSchedule])
            logger.info("数据库初始化成功，数据表 random_search_schedule 已创建。")

        if not RandomSearchGroupConfig.table_exists():
            db.create_tables([RandomSearchGroupConfig])
            logger.info(
                "数据库初始化成功，数据表 random_search_group_config 已创建。"
            )

        if not RandomSearchSendAttempt.table_exists():
            db.create_tables([RandomSearchSendAttempt])
            logger.info(
                "数据库初始化成功，数据表 random_search_send_attempt 已创建。"
            )

        if not RandomSearchExecutionClaim.table_exists():
            db.create_tables([RandomSearchExecutionClaim])
            logger.info(
                "数据库初始化成功，数据表 random_search_execution_claim 已创建。"
            )

        if not RandomRankingConfig.table_exists():
            db.create_tables([RandomRankingConfig])
            logger.info("数据库初始化成功，数据表 random_ranking_config 已创建。")

        # 兼容旧版，检查并添加 chat_id 列
        if Subscription.table_exists():
            columns = [c.name for c in db.get_columns("subscription")]
            if "chat_id" not in columns:
                logger.info("正在更新数据库表结构，添加 chat_id 列...")
                db.evolve(
                    pw.SQL(
                        'ALTER TABLE subscription ADD COLUMN chat_id VARCHAR(255) DEFAULT ""'
                    )
                )
                logger.info("数据库表结构更新完成。")

    except Exception as e:
        logger.error(f"数据库初始化或迁移失败: {e}")
    finally:
        if not db.is_closed():
            db.close()


def _ensure_database_indexes():
    """补齐旧库不会自动获得的性能索引。"""
    try:
        db.execute_sql(
            "CREATE INDEX IF NOT EXISTS idx_sentillust_chat_illust "
            "ON sentillust (chat_id, illust_id)"
        )
        db.execute_sql(
            "CREATE INDEX IF NOT EXISTS idx_sentillust_chat_sent_at "
            "ON sentillust (chat_id, sent_at)"
        )
    except Exception as e:
        logger.error(f"创建数据库索引失败: {e}")


@_db_operation
def add_subscription(
    chat_id: str,
    session_id_json: str,
    sub_type: str,
    target_id: str,
    target_name: str = None,
    initial_illust_id: int = 0,
) -> (bool, str):
    """
    添加订阅

    :param chat_id: 订阅来源的聊天ID
    :param session_id_json: 订阅者的会话ID (JSON字符串)
    :param sub_type: 订阅类型 (当前仅支持 'artist')
    :param target_id: 目标 ID
    :param target_name: 目标名称
    :param initial_illust_id: 初始的最后通知作品ID
    :return: (是否成功, 消息)
    """
    try:
        with db.atomic():
            Subscription.create(
                chat_id=chat_id,
                session_id=session_id_json,
                sub_type=sub_type,
                target_id=target_id,
                target_name=target_name or target_id,
                last_notified_illust_id=initial_illust_id,
            )
        logger.info(
            f"聊天 {chat_id} 成功添加对 artist: {target_id} 的订阅，初始作品ID: {initial_illust_id}。"
        )
        return True, f"成功订阅画师: {target_name or target_id}！"
    except pw.IntegrityError:
        logger.warning(f"聊天 {chat_id} 尝试重复订阅 artist: {target_id}。")
        return False, f"您已经订阅过画师: {target_name or target_id}。"
    except Exception as e:
        logger.error(f"添加订阅时发生错误: {e}")
        return False, f"添加订阅时发生未知错误: {e}"


@_db_operation
def remove_subscription(chat_id: str, sub_type: str, target_id: str) -> (bool, str):
    """
    移除订阅

    :param chat_id: 订阅来源的聊天ID
    :param sub_type: 订阅类型 (当前仅支持 'artist')
    :param target_id: 目标 ID
    :return: (是否成功, 消息)
    """
    try:
        query = Subscription.delete().where(
            (Subscription.chat_id == chat_id)
            & (Subscription.sub_type == sub_type)
            & (Subscription.target_id == target_id)
        )
        deleted_rows = query.execute()
        if deleted_rows > 0:
            logger.info(f"聊天 {chat_id} 成功移除了对 artist: {target_id} 的订阅。")
            return True, f"成功取消对画师: {target_id} 的订阅。"
        else:
            logger.warning(f"聊天 {chat_id} 尝试移除不存在的订阅 artist: {target_id}。")
            return False, f"您没有订阅画师: {target_id}。"
    except Exception as e:
        logger.error(f"移除订阅时发生错误: {e}")
        return False, f"移除订阅时发生未知错误: {e}"


@_db_operation
def list_subscriptions(chat_id: str) -> list:
    """
    列出指定聊天的订阅

    :param chat_id: 订阅来源的聊天ID
    :return: 订阅列表
    """
    try:
        subscriptions = Subscription.select().where(Subscription.chat_id == chat_id)
        return list(subscriptions)
    except Exception as e:
        logger.error(f"列出订阅时发生错误: {e}")
        return []


@_db_operation
def get_all_subscriptions() -> list:
    """
    获取所有订阅
    """
    try:
        return list(Subscription.select())
    except Exception as e:
        logger.error(f"获取所有订阅时发生错误: {e}")
        return []


@_db_operation
def update_last_notified_id(chat_id: str, sub_type: str, target_id: str, new_id: int):
    """
    更新最后通知的作品ID
    """
    try:
        query = Subscription.update(last_notified_illust_id=new_id).where(
            (Subscription.chat_id == chat_id)
            & (Subscription.sub_type == sub_type)
            & (Subscription.target_id == target_id)
            & (Subscription.last_notified_illust_id < new_id)
        )
        query.execute()
    except Exception as e:
        logger.error(f"更新 last_notified_illust_id 时出错: {e}")


@_db_operation
def add_random_tag(chat_id: str, session_id: str, tag: str) -> (bool, str):
    """添加随机搜索标签"""
    try:
        with db.atomic():
            RandomSearchTag.create(chat_id=chat_id, session_id=session_id, tag=tag)
        return True, f"成功添加随机搜索标签: {tag}"
    except pw.IntegrityError:
        return False, f"该标签已存在: {tag}"
    except Exception as e:
        logger.error(f"添加随机标签失败: {e}")
        return False, f"添加失败: {e}"


@_db_operation
def list_session_tags(chat_id: str, session_id: str) -> list:
    """List and delete by the same stable index, even while paused."""
    return list(
        RandomSearchTag.select()
        .where(
            (RandomSearchTag.chat_id == chat_id)
            & (RandomSearchTag.session_id == session_id)
        )
        .order_by(RandomSearchTag.tag)
    )


@_db_operation
def remove_random_tag(chat_id: str, tag_index: int, *, session_id: str) -> tuple[bool, str]:
    """删除随机搜索标签 (按索引)"""
    try:
        with db.atomic():
            tags = list_session_tags(chat_id, session_id)
            if not 0 <= tag_index < len(tags):
                return False, "无效的标签序号。"
            tag_entry = tags[tag_index]
            tag_entry.delete_instance()
            return True, f"成功删除标签: {tag_entry.tag}"
    except Exception as e:
        logger.error(f"删除随机标签失败: {e}")
        return False, "删除标签失败，请稍后再试。"


@_db_operation
def get_random_tags(chat_id: str) -> list:
    """获取指定群聊的随机标签列表（只返回未暂停的标签）"""
    try:
        return list(
            RandomSearchTag.select().where(
                (RandomSearchTag.chat_id == chat_id) & (~RandomSearchTag.is_suspended)
            )
        )
    except Exception as e:
        logger.error(f"获取随机标签失败: {e}")
        return []


@_db_operation
def get_all_random_search_groups() -> list:
    """获取所有启用了随机搜索的群聊ID"""
    try:
        query = (
            RandomSearchTag.select(RandomSearchTag.chat_id)
            .where(~RandomSearchTag.is_suspended)
            .distinct()
        )
        return [row.chat_id for row in query]
    except Exception as e:
        logger.error(f"获取随机搜索群聊列表失败: {e}")
        return []


@_db_operation
def suspend_random_search(chat_id: str) -> (bool, str):
    """暂停指定群聊的随机搜索"""
    try:
        query = RandomSearchTag.update(is_suspended=True).where(
            RandomSearchTag.chat_id == chat_id
        )
        updated_rows = query.execute()
        if updated_rows > 0:
            logger.info(f"群聊 {chat_id} 的随机搜索已暂停。")
            return True, "已暂停当前群聊的随机搜索功能。"
        else:
            return False, "当前群聊没有配置随机搜索标签。"
    except Exception as e:
        logger.error(f"暂停随机搜索失败: {e}")
        return False, f"暂停失败: {e}"


@_db_operation
def resume_random_search(chat_id: str) -> (bool, str):
    """恢复指定群聊的随机搜索"""
    try:
        query = RandomSearchTag.update(is_suspended=False).where(
            RandomSearchTag.chat_id == chat_id
        )
        updated_rows = query.execute()
        if updated_rows > 0:
            logger.info(f"群聊 {chat_id} 的随机搜索已恢复。")
            return True, "已恢复当前群聊的随机搜索功能。"
        else:
            return False, "当前群聊没有配置随机搜索标签。"
    except Exception as e:
        logger.error(f"恢复随机搜索失败: {e}")
        return False, f"恢复失败: {e}"


class SessionPushStatus(NamedTuple):
    active_tags: int
    tags: int
    active_rankings: int
    rankings: int
    artists: int


@_db_operation
def get_session_push_status(session_id: str) -> SessionPushStatus:
    """Read only this session's configured sources, not the global worker queue."""
    if not session_id:
        raise ValueError("Missing session")

    def counts(model):
        flags = list(
            model.select(model.is_suspended)
            .where(model.session_id == session_id)
            .scalars()
        )
        return flags.count(False), len(flags)

    with db.atomic():
        artists = Subscription.select().where(
            (Subscription.session_id == session_id) & (Subscription.sub_type == "artist")
        ).count()
        return SessionPushStatus(*counts(RandomSearchTag), *counts(RandomRankingConfig), artists)


@_db_operation
def get_random_search_status(chat_id: str) -> (bool, bool):
    """
    获取指定群聊的随机搜索状态
    :return: (是否有配置, 是否暂停)
    """
    try:
        tags = list(RandomSearchTag.select().where(RandomSearchTag.chat_id == chat_id))
        if not tags:
            return False, False

        # 如果所有标签都被暂停，则认为群组被暂停
        is_suspended = all(tag.is_suspended for tag in tags)
        return True, is_suspended
    except Exception as e:
        logger.error(f"获取随机搜索状态失败: {e}")
        return False, False


@_db_operation
def get_random_search_group_config(chat_id: str):
    """获取指定群聊的随机搜索覆盖配置。"""
    try:
        return RandomSearchGroupConfig.get_or_none(
            RandomSearchGroupConfig.chat_id == chat_id
        )
    except Exception as e:
        logger.error(f"获取随机搜索群配置失败: {e}")
        return None


@_db_operation
def upsert_random_search_group_config(
    chat_id: str,
    *,
    return_count=None,
    min_likes=None,
    min_interval_minutes=None,
    max_interval_minutes=None,
):
    """新增或更新指定群聊的随机搜索覆盖配置。"""
    values = {
        "return_count": return_count,
        "min_likes": min_likes,
        "min_interval_minutes": min_interval_minutes,
        "max_interval_minutes": max_interval_minutes,
    }
    try:
        with db.atomic():
            config, created = RandomSearchGroupConfig.get_or_create(
                chat_id=chat_id,
                defaults=values,
            )
            if not created:
                (
                    RandomSearchGroupConfig.update(**values)
                    .where(RandomSearchGroupConfig.chat_id == chat_id)
                    .execute()
                )
                config = RandomSearchGroupConfig.get(
                    RandomSearchGroupConfig.chat_id == chat_id
                )
            return config
    except Exception as e:
        logger.error(f"保存随机搜索群配置失败: {e}")
        return None


@_db_operation
def add_sent_illust(illust_id: int, chat_id: str, sent_at: datetime = None):
    """记录已发送的作品"""
    try:
        timestamp = sent_at or datetime.now()
        with db.atomic():
            (
                SentIllust.insert(
                    illust_id=illust_id,
                    chat_id=chat_id,
                    sent_at=timestamp,
                )
                .on_conflict(
                    conflict_target=[SentIllust.illust_id, SentIllust.chat_id],
                    update={SentIllust.sent_at: timestamp},
                )
                .execute()
            )
    except Exception as e:
        logger.error(f"添加已发送作品记录失败: {e}")


@_db_operation
def add_random_search_send_attempt(
    chat_id: str,
    session_id: str,
    source_type: str,
    source_name: str = None,
    illust_id: int = None,
    success: bool = False,
    error_message: str = None,
):
    """记录随机搜索发送尝试。"""
    try:
        message = None
        if error_message:
            message = str(error_message)[:4000]
        with db.atomic():
            RandomSearchSendAttempt.create(
                chat_id=chat_id,
                session_id=session_id,
                source_type=source_type,
                source_name=source_name,
                illust_id=illust_id,
                success=success,
                error_message=message,
                created_at=datetime.now(),
            )
    except Exception as e:
        logger.error(f"添加随机搜索发送尝试记录失败: {e}")


@_db_operation
def try_claim_random_search_execution(
    chat_id: str,
    now: datetime = None,
    expires_at: datetime = None,
    owner_token: str = None,
) -> bool:
    """领取一个群聊的随机搜索执行权。未过期领取存在时返回 False。"""
    try:
        current_time = now or datetime.now()
        expire_time = expires_at or (current_time + timedelta(minutes=30))

        with db.atomic():
            claim = RandomSearchExecutionClaim.get_or_none(
                RandomSearchExecutionClaim.chat_id == chat_id
            )
            if claim:
                claim_expires_at = _coerce_schedule_time(claim.expires_at, chat_id)
                if claim_expires_at and claim_expires_at > current_time:
                    return False

                (
                    RandomSearchExecutionClaim.update(
                        owner_token=owner_token,
                        claimed_at=current_time,
                        expires_at=expire_time,
                    )
                    .where(RandomSearchExecutionClaim.chat_id == chat_id)
                    .execute()
                )
                return True

            RandomSearchExecutionClaim.create(
                chat_id=chat_id,
                owner_token=owner_token,
                claimed_at=current_time,
                expires_at=expire_time,
            )
            return True
    except Exception as e:
        logger.error(f"领取随机搜索执行权失败: {e}")
        return False


@_db_operation
def release_random_search_execution(chat_id: str, owner_token: str = None):
    """释放一个群聊的随机搜索执行领取记录。"""
    try:
        query = RandomSearchExecutionClaim.delete().where(
            RandomSearchExecutionClaim.chat_id == chat_id
        )
        if owner_token is not None:
            query = query.where(RandomSearchExecutionClaim.owner_token == owner_token)
        query.execute()
    except Exception as e:
        logger.error(f"释放随机搜索执行权失败: {e}")


@_db_operation
def is_illust_sent(illust_id: int, chat_id: str) -> bool:
    """检查作品是否已发送过"""
    try:
        return (
            SentIllust.select()
            .where(
                (SentIllust.illust_id == illust_id) & (SentIllust.chat_id == chat_id)
            )
            .exists()
        )
    except Exception as e:
        logger.error(f"检查作品发送状态失败: {e}")
        return False


@_db_operation
def cleanup_old_sent_illusts(days: int = 1):
    """清理指定天数前的已发送作品记录"""
    try:
        cutoff_date = datetime.now() - timedelta(days=days)
        query = SentIllust.delete().where(SentIllust.sent_at < cutoff_date)
        deleted_count = query.execute()
        if deleted_count > 0:
            logger.info(f"清理了 {deleted_count} 条超过 {days} 天的已发送作品记录")
    except Exception as e:
        logger.error(f"清理过期已发送作品记录失败: {e}")


@_db_operation
def filter_sent_illusts(
    illusts, chat_id: str, retention_days: int | None = None
) -> list:
    """过滤掉已发送的作品"""
    try:
        candidate_ids = [
            getattr(illust, "id", None)
            for illust in illusts
            if getattr(illust, "id", None) is not None
        ]
        if not candidate_ids:
            return list(illusts)

        cutoff = None
        if retention_days is not None:
            cutoff = datetime.now() - timedelta(days=max(int(retention_days), 1))
        sent_ids = sent_times(chat_id, candidate_ids, cutoff)

        # 过滤掉已发送的作品
        filtered_illusts = []
        for illust in illusts:
            if getattr(illust, "id", None) not in sent_ids:
                filtered_illusts.append(illust)

        logger.info(
            f"群组 {chat_id}: 过滤前 {len(illusts)} 个作品，过滤后 {len(filtered_illusts)} 个作品"
        )
        return filtered_illusts
    except Exception as e:
        logger.error(f"过滤已发送作品失败: {e}")
        return illusts  # 出错时返回原列表


@_db_operation
def partition_sent_illusts(
    illusts,
    chat_id: str,
    retention_days: int = 45,
    now: datetime = None,
) -> tuple[list, list]:
    """按保留期拆分未发送作品和仍在缓存期内的作品。"""
    items = list(illusts)
    candidate_ids = [
        getattr(item, "id", None)
        for item in items
        if getattr(item, "id", None) is not None
    ]
    if not candidate_ids or not chat_id:
        return items, []

    try:
        current_time = now or datetime.now()
        days = max(int(retention_days), 1)
        cutoff = current_time - timedelta(days=days)
        records = sent_times(chat_id, candidate_ids, cutoff)

        unsent = []
        recent = []
        for item in items:
            sent_at = records.get(getattr(item, "id", None))
            if sent_at is None or sent_at < cutoff:
                unsent.append(item)
            else:
                recent.append((sent_at, item))

        recent.sort(key=lambda entry: entry[0])
        return unsent, [item for _, item in recent]
    except Exception as e:
        logger.error(f"按保留期拆分已发送作品失败: {e}")
        return items, []


@_db_operation
def get_schedule_time(chat_id: str) -> datetime:
    """获取指定群聊的下次执行时间"""
    try:
        schedule = RandomSearchSchedule.get_or_none(
            RandomSearchSchedule.chat_id == chat_id
        )
        if schedule:
            normalized_time = _coerce_schedule_time(
                schedule.next_execution_time, chat_id
            )
            if normalized_time is None:
                logger.warning(f"群组 {chat_id} 的调度时间无效，将重新调度。")
                return None

            # 读到历史格式时顺便回写为标准 datetime，避免后续重复转换
            if normalized_time != schedule.next_execution_time:
                (
                    RandomSearchSchedule.update(next_execution_time=normalized_time)
                    .where(RandomSearchSchedule.chat_id == chat_id)
                    .execute()
                )

            return normalized_time
        return None
    except Exception as e:
        logger.error(f"获取调度时间失败: {e}")
        return None


@_db_operation
def set_schedule_time(chat_id: str, next_time: datetime):
    """设置指定群聊的下次执行时间"""
    try:
        normalized_time = _coerce_schedule_time(next_time, chat_id)
        if normalized_time is None:
            logger.error(
                f"设置调度时间失败: 群组 {chat_id} 的 next_time 无法转换为 datetime ({next_time!r})"
            )
            return

        with db.atomic():
            # 先尝试更新现有记录
            updated = (
                RandomSearchSchedule.update(next_execution_time=normalized_time)
                .where(RandomSearchSchedule.chat_id == chat_id)
                .execute()
            )

            # 如果没有更新到记录，则插入新记录
            if updated == 0:
                RandomSearchSchedule.create(
                    chat_id=chat_id, next_execution_time=normalized_time
                )
        logger.debug(f"已设置群组 {chat_id} 的下次执行时间为 {normalized_time}")
    except Exception as e:
        logger.error(f"设置调度时间失败: {e}")


@_db_operation
def remove_schedule_time(chat_id: str):
    """移除指定群聊的调度时间"""
    try:
        query = RandomSearchSchedule.delete().where(
            RandomSearchSchedule.chat_id == chat_id
        )
        deleted_count = query.execute()
        if deleted_count > 0:
            logger.debug(f"已移除群组 {chat_id} 的调度时间")
    except Exception as e:
        logger.error(f"移除调度时间失败: {e}")


@_db_operation
def get_all_schedule_times() -> dict:
    """获取所有群聊的调度时间"""
    try:
        schedules = RandomSearchSchedule.select()
        schedule_map = {}
        for schedule in schedules:
            chat_id = schedule.chat_id
            normalized_time = _coerce_schedule_time(
                schedule.next_execution_time, chat_id
            )
            if normalized_time is None:
                logger.warning(f"群组 {chat_id} 的调度时间无效，已跳过该记录。")
                continue

            if normalized_time != schedule.next_execution_time:
                (
                    RandomSearchSchedule.update(next_execution_time=normalized_time)
                    .where(RandomSearchSchedule.chat_id == chat_id)
                    .execute()
                )

            schedule_map[chat_id] = normalized_time
        return schedule_map
    except Exception as e:
        logger.error(f"获取所有调度时间失败: {e}")
        return {}


# 随机排行榜相关函数
@_db_operation
def add_random_ranking(
    chat_id: str, session_id: str, mode: str, date: str = None
) -> (bool, str):
    """添加随机排行榜配置"""
    try:
        with db.atomic():
            RandomRankingConfig.create(
                chat_id=chat_id, session_id=session_id, mode=mode, date=date
            )
        return True, f"成功添加随机排行榜: {mode}" + (f" ({date})" if date else "")
    except pw.IntegrityError:
        return False, f"该排行榜模式已存在: {mode}"
    except Exception as e:
        logger.error(f"添加随机排行榜失败: {e}")
        return False, f"添加失败: {e}"


@_db_operation
def remove_random_ranking(chat_id: str, index: int) -> (bool, str):
    """删除随机排行榜配置 (按索引)"""
    try:
        configs = list(
            RandomRankingConfig.select().where(RandomRankingConfig.chat_id == chat_id)
        )
        if 0 <= index < len(configs):
            config = configs[index]
            mode = config.mode
            config.delete_instance()
            return True, f"成功删除排行榜: {mode}"
        else:
            return False, "无效的序号。"
    except Exception as e:
        logger.error(f"删除随机排行榜失败: {e}")
        return False, f"删除失败: {e}"


@_db_operation
def get_random_rankings(chat_id: str) -> list:
    """获取指定群聊的随机排行榜配置列表（只返回未暂停的）"""
    try:
        return list(
            RandomRankingConfig.select().where(
                (RandomRankingConfig.chat_id == chat_id)
                & (~RandomRankingConfig.is_suspended)
            )
        )
    except Exception as e:
        logger.error(f"获取随机排行榜配置失败: {e}")
        return []


@_db_operation
def get_all_random_ranking_groups() -> list:
    """获取所有启用了随机排行榜的群聊ID"""
    try:
        query = (
            RandomRankingConfig.select(RandomRankingConfig.chat_id)
            .where(~RandomRankingConfig.is_suspended)
            .distinct()
        )
        return [row.chat_id for row in query]
    except Exception as e:
        logger.error(f"获取随机排行榜群聊列表失败: {e}")
        return []


@_db_operation
def list_random_rankings(chat_id: str) -> list:
    """列出指定群聊的所有随机排行榜配置"""
    try:
        return list(
            RandomRankingConfig.select().where(RandomRankingConfig.chat_id == chat_id)
        )
    except Exception as e:
        logger.error(f"列出随机排行榜配置失败: {e}")
        return []
