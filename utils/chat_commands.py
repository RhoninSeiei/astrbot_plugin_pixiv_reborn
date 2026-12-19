"""Parse explicit short commands without changing legacy tag searches."""

import re
from dataclasses import dataclass
from .pixiv_ids import parse_pixiv_user_id


CHAT_HELP = """Pixiv 常用命令
/pixiv 搜图 <标签> [1-10张]，例如 /pixiv 搜图 星空 3张
/pixiv 搜图 星空 1张 可在群内获取可引用的单作品图
/pixiv <标签> 也可直接搜图
/pixiv 作品 <链接或编号> · /pixiv 画师 <主页或编号>
/pixiv 相关 <作品编号> · /pixiv 热门 <标签> · /pixiv 榜单
/pixiv 推荐 · /pixiv 小说 <标签>
/pixiv 订阅 <画师ID或主页链接>
/pixiv 取消订阅 <画师ID或主页链接>
/pixiv 订阅列表
/pixiv 添加标签 <标签> · /pixiv 删除标签 <序号>
/pixiv 标签列表 · /pixiv 推送状态
/pixiv 暂停推送 · /pixiv 恢复推送（仅随机标签）
引用本机器人新发的单作品图片：查询作者、订阅画师、再来几张（或再来2张）
核实投递：/pixiv 待核实 [页码]
/pixiv 帮助 · 完整命令：/pixiv_help"""

_ALIASES = {
    "搜图": "search",
    "作品": "specific",
    "画师": "user_illusts",
    "相关": "related",
    "热门": "hot",
    "榜单": "ranking",
    "推荐": "recommended",
    "小说": "novel",
    "添加标签": "random_add",
    "删除标签": "random_del",
    "订阅": "subscribe_add",
    "取消订阅": "subscribe_remove",
    "订阅列表": "subscribe_list",
    "暂停推送": "random_suspend",
    "恢复推送": "random_resume",
    "推送状态": "random_status",
    "标签列表": "random_list",
    "帮助": "help",
    "查询作者": "quote_author",
    "订阅画师": "quote_subscribe",
    "再来几张": "quote_more",
    "待核实": "delivery_status",
    "确认送达": "delivery_confirm",
    "允许重发": "delivery_retry",
}

QUOTE_BARE_PATTERN = r"^\s*(?:查询作者|订阅画师|再来几张(?:\s+[0-9]{1,2}张?)?|再来\s*[0-9]{1,2}张)\s*$"


@dataclass(frozen=True)
class ChatCommand:
    action: str
    argument: str = ""
    count: int | None = None


def extract_pixiv_tail(message: str, fallback: str = "") -> str:
    """Recover the full tail; AstrBot's ordinary str parameter keeps one token."""
    # WakingCheckStage strips the configured wake prefix before command dispatch.
    match = re.fullmatch(r"\s*/?pixiv(?:\s+(.*?))?\s*", message, re.DOTALL)
    return (match.group(1) or "").strip() if match else fallback


def _artist_id(value: str) -> str:
    artist_id = parse_pixiv_user_id(value)
    if artist_id:
        return artist_id
    raise ValueError("请输入有效的画师ID或 Pixiv 画师主页链接。")


def parse_chat_command(tail: str) -> ChatCommand:
    if number := re.fullmatch(r"再来\s*([0-9]{1,2})张", tail.strip()):
        tail = "再来几张 " + number[1]
    parts = tail.strip().split(maxsplit=1)
    if not parts:
        return ChatCommand("help")
    if parts[0] not in _ALIASES:
        return ChatCommand("legacy", tail)

    alias = parts[0]
    action = _ALIASES[alias]
    argument = parts[1].strip() if len(parts) == 2 else ""
    if action == "delivery_status":
        if argument and not re.fullmatch(r"[1-9][0-9]{0,7}", argument):
            raise ValueError("用法：/pixiv 待核实 [正整数页码]")
        return ChatCommand(action, argument)
    if action in {"delivery_confirm", "delivery_retry"}:
        if not re.fullmatch(r"[0-9]{1,19}", argument) or not 0 < int(argument) < 2**63:
            raise ValueError(f"请输入有效的作品ID。用法：/pixiv {alias} <作品ID>")
        return ChatCommand(action, str(int(argument)))
    if action == "quote_more":
        if not argument:
            return ChatCommand(action, count=3)
        match = re.fullmatch(r"([0-9]{1,2})张?", argument)
        if not match or not 1 <= int(match.group(1)) <= 10:
            raise ValueError("作品数量必须为 1-10 的整数。用法：/pixiv 再来几张 [N张]")
        return ChatCommand(action, count=int(match.group(1)))
    if action == "search":
        count = None
        last = argument.rsplit(maxsplit=1)
        # Only a numeric-looking suffix reserves the count syntax; 纸张 is a tag.
        if last and re.fullmatch(r"[+\-\d.]+张", last[-1]):
            number = last[-1][:-1]
            if not re.fullmatch(r"[0-9]{1,2}", number) or not 1 <= int(number) <= 10:
                raise ValueError("图片数量必须为 1-10 的整数。用法：/pixiv 搜图 <标签> [N张]")
            count = int(number)
            argument = last[0] if len(last) == 2 else ""
        if not argument:
            raise ValueError("请输入搜索标签。用法：/pixiv 搜图 <标签> [N张]")
        return ChatCommand(action, argument, count)

    if action in {"specific", "related"}:
        match = re.fullmatch(
            r"(?:(?:https?://)?(?:www\.|m\.)?pixiv\.net/(?:[a-z]{2}/)?artworks/)?"
            r"([0-9]{1,19})/?(?:[?#]\S*)?", argument,
        )
        if not match or not 0 < int(match[1]) < 2**63:
            raise ValueError(f"用法：/pixiv {alias} <作品编号或链接>")
        return ChatCommand(action, str(int(match[1])))
    if action == "random_del":
        if not re.fullmatch(r"[1-9][0-9]{0,8}", argument):
            raise ValueError("用法：/pixiv 删除标签 <标签列表中的序号>")
        return ChatCommand(action, argument)
    if action in {"random_add", "hot", "novel"}:
        if not argument:
            raise ValueError(f"用法：/pixiv {alias} <标签>")
        return ChatCommand(action, argument)
    if action == "ranking":
        modes = {"": "day", "日榜": "day", "周榜": "week", "月榜": "month"}
        return ChatCommand(action, modes.get(argument, argument))
    if action in {"subscribe_add", "subscribe_remove", "user_illusts"}:
        try:
            artist_id = _artist_id(argument)
        except ValueError as error:
            raise ValueError(
                f"{error} 用法：/pixiv {alias} <画师ID或主页链接>"
            ) from error
        return ChatCommand(action, artist_id)

    if argument:
        raise ValueError(f"此命令不接受额外参数。用法：/pixiv {alias}")
    return ChatCommand(action)
