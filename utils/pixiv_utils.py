import asyncio
import aiohttp
import aiofiles
from contextlib import AsyncExitStack, suppress
import io
import shutil
import uuid
import zipfile
import tempfile
from pathlib import Path
from typing import Any, Optional
from astrbot.api import logger
from astrbot.api.message_components import Image, Plain, Node, Nodes
from pixivpy3 import AppPixivAPI

from .config import PixivConfig
from .tag import filter_illusts_with_reason, FilterConfig
from .config import smart_clean_temp_dir, clean_temp_dir
from .proxy_observation import REQUEST_FAILED, observed_get

try:
    from PIL import Image as PILImage
except Exception:
    PILImage = None


# 全局变量，需要在模块初始化时设置
_config = None
_temp_dir = None
_context = None
PIXIV_IMAGE_PROXY = "i.pixiv.re"
MULTI_PAGE_FULL_LIMIT = 9
MULTI_PAGE_OVERFLOW_COUNT = 3
MAX_MEDIA_BYTES = 64 * 1024 * 1024
MAX_CHAIN_BYTES = 96 * 1024 * 1024
CHUNK_BYTES = 128 * 1024
MAX_ZIP_BYTES = 384 * 1024 * 1024
MAX_FRAMES = 1200
_download_slots = asyncio.Semaphore(2)
_animation_slot = asyncio.Semaphore(1)


def init_pixiv_utils(client: AppPixivAPI, config: PixivConfig, temp_dir: Path, *, context=None):
    """初始化 PixivUtils 模块的全局变量"""
    global _config, _temp_dir, _context
    _config = config
    _temp_dir = temp_dir
    _context = context


def get_proxied_image_url(original_url: str, use_proxy: bool = True) -> str:
    """
    将原始 Pixiv 图片 URL 转换为反代 URL

    Args:
        original_url: 原始的 i.pximg.net URL
        use_proxy: 是否使用图片反代

    Returns:
        转换后的 URL
    """
    if not use_proxy or not original_url:
        return original_url

    proxy_host = PIXIV_IMAGE_PROXY
    if _config:
        configured_host = str(getattr(_config, "image_proxy_host", "") or "").strip()
        if configured_host:
            proxy_host = configured_host

    if "i.pximg.net" in original_url:
        return original_url.replace("i.pximg.net", proxy_host)

    return original_url


def filter_items(items, tag_label, excluded_tags=None):
    """
    统一过滤插画/小说的辅助方法，只需传入待过滤对象和标签描述。
    其他参数自动使用插件全局配置。
    """
    if isinstance(tag_label, FilterConfig):
        return filter_illusts_with_reason(items, tag_label)

    config = FilterConfig(
        r18_mode=_config.r18_mode,
        filter_r18g_only=_config.filter_r18g_only,
        ai_filter_mode=_config.ai_filter_mode,
        ai_detection_mode=_config.ai_detection_mode,
        display_tag_str=tag_label,
        return_count=_config.return_count,
        logger=logger,
        show_filter_result=_config.show_filter_result,
        single_response_mode=_config.single_response_mode,
        excluded_tags=excluded_tags or [],
    )

    return filter_illusts_with_reason(items, config)


def generate_safe_filename(title: str, default_name: str = "pixiv") -> str:
    """
    生成安全的文件名，移除特殊字符

    Args:
        title: 原始标题
        default_name: 默认名称，当标题为空或无效时使用

    Returns:
        安全的文件名
    """
    safe_title = "".join(
        c for c in title if c.isalnum() or c in (" ", "_", "-")
    ).rstrip()
    return safe_title if safe_title else default_name


def build_ugoira_info_message(
    illust, metadata, gif_info, detail_message: str = None
) -> str:
    """
    构建动图信息消息

    Args:
        illust: 插画对象
        metadata: 动图元数据
        gif_info: GIF信息字典
        detail_message: 详细消息，用于提取标签信息

    Returns:
        构建好的动图信息消息
    """
    ugoira_info = "🎬 动图作品\n"
    ugoira_info += f"标题: {illust.title}\n"
    ugoira_info += f"作者: {illust.user.name}\n"
    ugoira_info += f"帧数: {len(metadata.frames)}\n"
    ugoira_info += f"GIF大小: {gif_info.get('size', 0) / 1024 / 1024:.2f} MB\n"

    # 添加标签信息（如果有detail_message，从中提取标签信息）
    if detail_message:
        # 从detail_message中提取标签信息
        lines = detail_message.split("\n")
        for line in lines:
            if line.startswith("标签:"):
                ugoira_info += f"{line}\n"
                break

    ugoira_info += f"作品链接: https://www.pixiv.net/artworks/{illust.id}\n\n"

    return ugoira_info


def _build_image_from_url(url: str) -> Optional[Image]:
    """
        根据 URL 构建 Image 组件（不下载图片，直接通过 URL 发送）。
    仅当 image_send_method="url" 时可用，将反代后的 URL 直接传给 Image.fromURL()。


        Args:
            url: 原始图片 URL

        Returns:
            Image 组件，如果 URL 无效则返回 None
    """
    if not url:
        return None
    # URL 发送由平台侧拉取图片，不会复用插件下载代理；这里按配置独立控制反代
    use_image_proxy = bool(getattr(_config, "use_image_proxy", True)) if _config else True
    actual_url = get_proxied_image_url(url, use_proxy=use_image_proxy)
    if actual_url and (
        actual_url.startswith("http://") or actual_url.startswith("https://")
    ):
        return Image.fromURL(actual_url)
    return None


class _SinglePageUrls:
    def __init__(self, illust):
        self.original = getattr(
            getattr(illust, "meta_single_page", None), "original_image_url", None
        )
        self.large = getattr(getattr(illust, "image_urls", None), "large", None)
        self.medium = getattr(getattr(illust, "image_urls", None), "medium", None)


def _get_illust_url_sources(illust):
    page_count = max(1, int(getattr(illust, "page_count", 1) or 1))
    if page_count > 1:
        return [
            page.image_urls
            for page in list(getattr(illust, "meta_pages", []) or [])[:page_count]
            if getattr(page, "image_urls", None) is not None
        ]
    return [_SinglePageUrls(illust)]


def get_illust_delivery_image_count(illust, send_all_pages: bool) -> int:
    if getattr(illust, "type", None) == "ugoira":
        return 1

    if not send_all_pages:
        return 1

    page_count = max(1, int(getattr(illust, "page_count", 1) or 1))
    return (
        page_count if page_count <= MULTI_PAGE_FULL_LIMIT else MULTI_PAGE_OVERFLOW_COUNT
    )


def _select_illust_url_sources(illust, selected_count: int):
    return _get_illust_url_sources(illust)[:selected_count]


async def _prepare_image_component(session: aiohttp.ClientSession, url_obj):
    quality_preference = ["original", "large", "medium"]
    start_index = (
        quality_preference.index(_config.image_quality)
        if _config.image_quality in quality_preference
        else 0
    )

    for quality in quality_preference[start_index:]:
        image_url = getattr(url_obj, quality, None)
        if not image_url:
            continue

        logger.info(f"Pixiv 插件：尝试发送图片，质量: {quality}, URL: {image_url}")
        try:
            if _config.image_send_method == "url":
                image_component = _build_image_from_url(image_url)
                if image_component:
                    return image_component

            if session is None:
                continue
            image = await _download_component(session, image_url)
            if image:
                return image
            logger.warning(
                f"Pixiv 插件：图片下载失败(质量: {quality})。尝试下一个质量..."
            )
        except Exception as e:
            logger.error(
                f"Pixiv 插件：图片下载异常(质量: {quality}) - {e}。尝试下一个质量..."
            )
    return None


def _normalize_pil_quality(raw_quality: Any) -> int:
    """将配置中的压缩质量标准化到 1-100。"""
    try:
        q = int(raw_quality)
    except Exception:
        q = 100
    return max(1, min(100, q))


def _normalize_target_kb(raw_target_kb: Any) -> int:
    """将配置中的目标大小标准化为非负整数（KB）。"""
    try:
        kb = int(raw_target_kb)
    except Exception:
        kb = 0
    return max(0, kb)


def _should_local_pil_compress(ext: str = ".jpg") -> bool:
    """
    是否需要在本地进行 PIL 压缩。
    仅在 file/byte 发送方式下生效，且不处理 GIF。
    """
    if not _config:
        return False
    if _config.image_send_method not in ("file", "byte"):
        return False
    if str(ext).lower() == ".gif":
        return False

    quality = _normalize_pil_quality(getattr(_config, "pil_compress_quality", 100))
    target_kb = _normalize_target_kb(getattr(_config, "pil_compress_target_kb", 0))
    return quality < 100 or target_kb > 0


def _jpeg_ready_image(img):
    """将图片转换为适合 JPEG 保存的模式。"""
    if img.mode in ("RGBA", "LA"):
        background = PILImage.new("RGB", img.size, (255, 255, 255))
        alpha = img.split()[-1]
        background.paste(img.convert("RGBA"), mask=alpha)
        return background
    if img.mode == "P":
        return img.convert("RGB")
    if img.mode != "RGB":
        return img.convert("RGB")
    return img


def _save_with_quality(img, fmt: str, quality: int) -> bytes:
    """
    按指定质量保存图片到内存字节。
    - JPEG/WEBP 使用 quality
    - PNG 用调色板量化近似“质量”控制
    """
    quality = max(1, min(100, int(quality)))
    fmt = (fmt or "").upper()

    with io.BytesIO() as buf:
        if fmt in ("JPEG", "JPG"):
            jpeg_img = _jpeg_ready_image(img)
            jpeg_img.save(
                buf, format="JPEG", quality=quality, optimize=True, progressive=True
            )
        elif fmt == "WEBP":
            img.save(buf, format="WEBP", quality=quality, method=6)
        elif fmt == "PNG":
            if quality < 100:
                colors = max(16, int(256 * quality / 100))
                png_img = img
                if png_img.mode not in ("RGB", "RGBA", "P", "L"):
                    png_img = png_img.convert("RGBA")
                png_img = png_img.convert("RGBA").quantize(colors=colors)
                png_img.save(buf, format="PNG", optimize=True)
            else:
                img.save(buf, format="PNG", optimize=True, compress_level=9)
        else:
            # 未知格式回退到 JPEG
            jpeg_img = _jpeg_ready_image(img)
            jpeg_img.save(
                buf, format="JPEG", quality=quality, optimize=True, progressive=True
            )
        return buf.getvalue()


def _compress_image_with_pil_sync(
    img_data: bytes, quality: int = 100, target_kb: int = 0
) -> bytes:
    """
    同步压缩图片字节：
    - target_kb > 0 时优先按目标大小压缩
    - 否则按 quality 百分比压缩
    """
    if not PILImage:
        return img_data

    try:
        with io.BytesIO(img_data) as input_buf:
            with PILImage.open(input_buf) as img:
                src_fmt = (img.format or "").upper()
                if src_fmt == "GIF":
                    return img_data

                quality = max(1, min(100, int(quality)))
                target_kb = max(0, int(target_kb))

                # 按目标大小压缩（优先）
                if target_kb > 0:
                    target_bytes = target_kb * 1024
                    if len(img_data) <= target_bytes and quality >= 100:
                        return img_data

                    if src_fmt in ("JPEG", "JPG", "WEBP", ""):
                        # 二分搜索质量，尽量接近 target 且保持较高质量
                        low, high = 10, quality
                        best = None
                        while low <= high:
                            mid = (low + high) // 2
                            candidate = _save_with_quality(img, src_fmt, mid)
                            if len(candidate) <= target_bytes:
                                best = candidate
                                low = mid + 1
                            else:
                                high = mid - 1
                        if best:
                            return best
                        fallback = _save_with_quality(img, src_fmt, 10)
                        return fallback if len(fallback) < len(img_data) else img_data

                    # PNG 等格式：逐步降低“质量”近似值
                    best = None
                    for q in [100, 90, 80, 70, 60, 50, 40, 30, 20]:
                        q = min(q, quality)
                        candidate = _save_with_quality(img, src_fmt, q)
                        if len(candidate) <= target_bytes:
                            best = candidate
                            break
                    if best:
                        return best
                    fallback = _save_with_quality(img, src_fmt, max(20, quality // 2))
                    return fallback if len(fallback) < len(img_data) else img_data

                # 按质量压缩
                if quality >= 100:
                    return img_data
                candidate = _save_with_quality(img, src_fmt, quality)
                return candidate if len(candidate) < len(img_data) else img_data
    except Exception:
        return img_data


async def _maybe_compress_image_with_pil(img_data: bytes, ext: str = ".jpg") -> bytes:
    """
    根据配置尝试使用本地 PIL 压缩图片字节，失败时自动回退原图。
    """
    if not _should_local_pil_compress(ext):
        return img_data

    if not PILImage:
        logger.warning("Pixiv 插件：未安装 Pillow，跳过本地 PIL 压缩。")
        return img_data

    quality = _normalize_pil_quality(getattr(_config, "pil_compress_quality", 100))
    target_kb = _normalize_target_kb(getattr(_config, "pil_compress_target_kb", 0))

    try:
        compressed = await asyncio.to_thread(
            _compress_image_with_pil_sync, img_data, quality, target_kb
        )
        if len(compressed) < len(img_data):
            logger.info(
                f"Pixiv 插件：本地PIL压缩生效，{len(img_data) // 1024}KB -> {len(compressed) // 1024}KB"
            )
        return compressed
    except Exception as e:
        logger.warning(f"Pixiv 插件：本地PIL压缩失败，使用原图 - {e}")
        return img_data


async def _build_image_from_bytes(img_data: bytes, ext: str = ".jpg") -> Image:
    """
    根据 image_send_method 配置，从字节数据构建 Image 组件。

    - image_send_method="file": 将图片字节写入临时文件，使用 Image.fromFileSystem() 发送（file:/// 协议）
    - image_send_method="byte": 使用 Image.fromBytes() 发送（base64:// 协议）

    Args:
        img_data: 图片字节数据
        ext: 文件扩展名，默认 ".jpg"

    Returns:
        构建好的 Image 组件
    """
    # 仅在 file/byte 路径中按配置启用本地 PIL 压缩
    if _config and _config.image_send_method in ("file", "byte"):
        img_data = await _maybe_compress_image_with_pil(img_data, ext=ext)

    if _config and _config.image_send_method == "file" and _temp_dir:
        # 写入临时文件，通过文件路径发送
        file_name = f"pixiv_{uuid.uuid4().hex}{ext}"
        file_path = Path(_temp_dir) / file_name
        try:
            async with aiofiles.open(file_path, "wb") as f:
                await f.write(img_data)
            logger.debug(f"Pixiv 插件：使用文件路径发送图片 - {file_path}")
            return Image.fromFileSystem(str(file_path))
        except (Exception, asyncio.CancelledError):
            try:
                await asyncio.to_thread(file_path.unlink)
            except FileNotFoundError:
                pass
            except Exception as cleanup_error:
                logger.warning(
                    f"Pixiv 插件：清理失败图片临时文件失败 - {file_path}: {cleanup_error}"
                )
            raise
    else:
        # 直接使用 base64 发送
        return Image.fromBytes(img_data)


def _extract_pixiv_temp_paths(message_content) -> list[Path]:
    """从消息链中提取本插件生成的临时图片路径。"""
    if not _temp_dir or not message_content:
        return []

    temp_root = Path(_temp_dir).resolve()
    chain = getattr(message_content, "chain", None)
    if chain is None:
        chain = message_content if isinstance(message_content, list) else []

    paths = []
    pending = list(chain)
    while pending:
        component = pending.pop()
        if isinstance(component, (Nodes, Node)):
            for key in ("nodes", "content"):
                children = getattr(component, key, None)
                if isinstance(children, list):
                    pending.extend(children)
        raw_path = getattr(component, "path", None)
        if not raw_path:
            continue
        try:
            candidate = Path(raw_path).resolve()
            candidate.relative_to(temp_root)
        except Exception:
            continue
        if candidate.is_file() and candidate.name.startswith("pixiv_"):
            paths.append(candidate)
    return paths


async def cleanup_pixiv_temp_files(message_content) -> int:
    """删除 file 模式为单条消息生成的临时图片文件。"""
    removed = 0
    for path in dict.fromkeys(_extract_pixiv_temp_paths(message_content)):
        try:
            await asyncio.to_thread(path.unlink)
            removed += 1
            logger.debug(f"Pixiv 插件：已清理临时图片文件 - {path}")
        except FileNotFoundError:
            pass
        except Exception as e:
            logger.warning(f"Pixiv 插件：清理临时图片文件失败 - {path}: {e}")
    return removed


def _file_image(path):
    try:
        return Image.fromFileSystem(str(path))
    except Exception:
        path.unlink(missing_ok=True)
        raise


async def _download_component(session, image_url, headers=None):
    file_mode = bool(
        _temp_dir and _config.image_send_method == "file" and not _should_local_pil_compress()
    )
    data = await download_image(session, image_url, headers, file_mode=file_mode)
    if isinstance(data, Path):
        return _file_image(data)
    if data:
        return await _build_image_from_bytes(data)
    return None


async def _receive_media(response, file_mode):
    if response.content_length is not None and response.content_length > MAX_MEDIA_BYTES:
        raise ValueError("media exceeds byte limit")
    path = Path(_temp_dir) / f"pixiv_{uuid.uuid4().hex}.jpg" if file_mode else None
    complete = False
    try:
        async with AsyncExitStack() as stack:
            if path:
                output = await stack.enter_async_context(aiofiles.open(path, "wb"))
            else:
                output = stack.enter_context(io.BytesIO())
            size = 0
            async for chunk in response.content.iter_chunked(CHUNK_BYTES):
                size += len(chunk)
                if size > MAX_MEDIA_BYTES:
                    raise ValueError("media exceeds byte limit")
                if path:
                    await output.write(chunk)
                else:
                    output.write(chunk)
            if not size:
                return None
            result = path or output.getvalue()
        complete = True
        return result
    finally:
        if path and not complete:
            path.unlink(missing_ok=True)


async def download_image(
    session: aiohttp.ClientSession, url: str, headers: dict = None, *, file_mode=False
) -> bytes | Path | None:
    """Keep the original proxy observation and quality fallback for both sinks."""
    result = None
    try:
        default_headers = {"Referer": "https://app-api.pixiv.net/"}
        if headers:
            default_headers.update(headers)
        use_image_proxy = bool(getattr(_config, "use_image_proxy", True)) and not _config.proxy
        actual_url = get_proxied_image_url(url, use_proxy=use_image_proxy)
        timeout = aiohttp.ClientTimeout(total=45, connect=10, sock_read=30)
        async with _download_slots, observed_get(
            session, actual_url, context=_context, headers=default_headers,
            proxy=_config.proxy or None, timeout=timeout,
        ) as response:
            if response.status != 200:
                logger.warning(f"Pixiv 插件：图片下载失败，状态码: {response.status}")
                return None
            result = await _receive_media(response, file_mode)
        return result
    except (Exception, asyncio.CancelledError) as error:
        if isinstance(result, Path):
            result.unlink(missing_ok=True)
        if isinstance(error, asyncio.CancelledError):
            raise
        logger.warning(f"Pixiv 插件：图片下载未完成: {type(error).__name__}")
        return None


async def process_ugoira_for_content(
    client: AppPixivAPI,
    session: aiohttp.ClientSession,
    illust,
    detail_message: str = None,
) -> Optional[dict]:
    """
    处理动图并返回内容字典，包含GIF数据和信息文本

    Args:
        client: Pixiv API客户端
        session: aiohttp会话
        illust: 插画对象
        detail_message: 详细消息

    Returns:
        包含gif_data和ugoira_info的字典，失败时返回None
    """
    try:
        # 获取动图元数据
        ugoira_metadata = await asyncio.to_thread(client.ugoira_metadata, illust.id)
        if not ugoira_metadata or not hasattr(ugoira_metadata, "ugoira_metadata"):
            return None

        metadata = ugoira_metadata.ugoira_metadata
        if not hasattr(metadata, "zip_urls") or not metadata.zip_urls.medium:
            return None

        zip_url = metadata.zip_urls.medium

        async with _animation_slot:
            archive = await download_image(session, zip_url, file_mode=True)
            if not archive:
                return None
            try:
                gif_result = await _convert_ugoira_to_gif(archive, metadata)
            finally:
                archive.unlink(missing_ok=True)

        if gif_result:
            # GIF转换成功
            gif_data, gif_info = gif_result
            try:
                # 构建GIF信息消息
                ugoira_info = build_ugoira_info_message(
                    illust, metadata, gif_info, detail_message
                )

                # 返回包含GIF数据和信息的字典
                return {"gif_data": gif_data, "ugoira_info": ugoira_info}

            except Exception as e:
                if isinstance(gif_data, Path):
                    gif_data.unlink(missing_ok=True)
                logger.error(f"Pixiv 插件：处理动图GIF时发生错误 - {e}")
                return None
        else:
            # GIF转换失败
            return None

    except Exception as e:
        logger.error(f"Pixiv 插件：处理动图时发生错误 - {e}")
        return None


async def authenticate(client: AppPixivAPI) -> bool:
    """尝试使用配置的凭据进行 Pixiv API 认证"""
    # 每次调用都尝试认证，让 pixivpy3 处理 token 状态
    try:
        if _config.refresh_token:
            # 调用 auth()，pixivpy3 会在需要时刷新 token
            await asyncio.to_thread(client.auth, refresh_token=_config.refresh_token)
            return True
        else:
            logger.error("Pixiv 插件：未提供有效的 Refresh Token，无法进行认证。")
            return False

    except Exception as e:
        logger.error(
            f"Pixiv 插件：认证/刷新时发生错误 - 异常类型: {type(e)}, 错误信息: {e}"
        )
        return False


def _local_size(component):
    path = getattr(component, "path", None)
    if path:
        return Path(path).stat().st_size
    source = getattr(component, "file", None)
    if isinstance(source, str) and source.startswith("base64://"):
        return (len(source) - 9) * 3 // 4
    return 0


async def send_pixiv_image(
    client: AppPixivAPI,
    event: Any,
    illust,
    detail_message: str = None,
    show_details: bool = True,
    send_all_pages: bool = False,
):
    """
    通用Pixiv图片下载与发送函数。
    根据`send_all_pages`参数决定是发送多页作品的所有页面还是仅发送第一页。
    自动选择最佳图片链接（original>large>medium），采用本地文件缓存，自动清理缓存目录，发送后删除临时文件。
    """
    # 检查是否为动图
    if hasattr(illust, "type") and illust.type == "ugoira":
        logger.info(f"Pixiv 插件：检测到动图作品 - ID: {illust.id}")
        async for result in send_ugoira(
            client, event, illust, detail_message, show_details=show_details
        ):
            yield result
        return

    await smart_clean_temp_dir(_temp_dir, probability=0.1, max_files=20)

    selected_count = get_illust_delivery_image_count(illust, send_all_pages)
    selected_sources = _select_illust_url_sources(illust, selected_count)
    failure = "图片下载失败"
    if show_details and detail_message:
        failure += "，仅发送信息：\n" + detail_message
    if len(selected_sources) != selected_count:
        yield event.plain_result(failure)
        return

    components = []
    total_bytes = 0
    try:
        async with AsyncExitStack() as exit_stack:
            session = None
            for url_obj in selected_sources:
                component = await _prepare_image_component(None, url_obj)
                if component is None:
                    if session is None:
                        session = await exit_stack.enter_async_context(
                            aiohttp.ClientSession()
                        )
                    component = await _prepare_image_component(session, url_obj)
                if component is not None:
                    components.append(component)
                    total_bytes += _local_size(component)
                if component is None or total_bytes > MAX_CHAIN_BYTES:
                    await cleanup_pixiv_temp_files(components)
                    yield event.plain_result(failure)
                    return
    except (Exception, asyncio.CancelledError):
        await cleanup_pixiv_temp_files(components)
        raise

    details = detail_message or ""
    if send_all_pages and int(getattr(illust, "page_count", 1) or 1) > MULTI_PAGE_FULL_LIMIT:
        work_id_line = f"作品ID: {illust.id}"
        detail_lines = [
            line for line in details.splitlines() if line.strip() != work_id_line
        ]
        details = "\n".join(detail_lines)
        details = f"{details}\n{work_id_line}".strip()
    if show_details and details:
        components.append(Plain(details))
    yield event.chain_result(components)


async def send_ugoira(
    client: AppPixivAPI,
    event: Any,
    illust,
    detail_message: str = None,
    show_details: bool = True,
):
    """
    处理动图（ugoira）的下载和发送，优先转换为GIF格式
    """

    # 在处理新的动图之前，先清理可能存在的旧文件
    await smart_clean_temp_dir(_temp_dir, probability=0.1, max_files=20)

    try:
        async with aiohttp.ClientSession() as session:
            # 使用通用函数处理动图
            content = await process_ugoira_for_content(
                client, session, illust, detail_message
            )

            if content:
                # 成功获取到GIF内容
                gif_data = content["gif_data"]
                ugoira_info = content["ugoira_info"]

                # 1. 先尝试使用标准Image组件发送GIF
                logger.info(f"Pixiv 插件：使用标准Image组件发送GIF - ID: {illust.id}")

                gif_comp = await _gif_component(gif_data)
                chain_content = [gif_comp]
                if show_details and ugoira_info:
                    chain_content.append(Plain(ugoira_info))
                yield event.chain_result(chain_content)

                logger.info(f"Pixiv 插件：动图GIF发送完成 - ID: {illust.id}")
            else:
                # 处理失败，发送错误信息
                yield event.plain_result("动图处理失败")

    except Exception as e:
        logger.error(f"Pixiv 插件：处理动图时发生错误 - {e}")
        yield event.plain_result(REQUEST_FAILED)


async def _gif_component(data):
    return _file_image(data) if isinstance(data, Path) else await _build_image_from_bytes(data, ext=".gif")


def _extract_frames(archive, directory, frames):
    if not 0 < len(frames) <= MAX_FRAMES:
        raise ValueError("invalid frame count")
    with zipfile.ZipFile(archive) as source:
        members = source.infolist()
        if len(members) > MAX_FRAMES or sum(m.file_size for m in members) > MAX_ZIP_BYTES:
            raise ValueError("animation exceeds extraction budget")
        lines = []
        for index, frame in enumerate(frames):
            names = [f"{stem}.{ext}" for stem in (
                f"frame_{index:06d}", f"{index:06d}", f"frame_{index}"
            ) for ext in ("jpg", "png")]
            name = next((s for s in names if s in source.NameToInfo), None)
            if not name:
                raise ValueError("missing animation frame")
            with source.open(name) as src, (directory / name).open("xb") as dst:
                shutil.copyfileobj(src, dst, CHUNK_BYTES)
            duration = int(getattr(frame, "delay", 100)) / 1000
            lines.append(f"file '{name}'\nduration {duration}")
        (directory / "frames.txt").write_text("\n".join(lines), encoding="utf-8")


async def _run_ffmpeg(directory):
    process = await asyncio.create_subprocess_exec(
        "ffmpeg", "-nostdin", "-loglevel", "error", "-threads", "1",
        "-filter_threads", "1", "-f", "concat", "-safe", "1", "-i", "frames.txt",
        "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2", "-gifflags", "+transdiff",
        "-fs", str(MAX_MEDIA_BYTES), "output.gif", cwd=str(directory),
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        return await asyncio.wait_for(process.wait(), timeout=60)
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()


async def _convert_ugoira_to_gif(archive, metadata):
    if not shutil.which("ffmpeg"):
        logger.warning("Pixiv 插件：ffmpeg 不可用。")
        return None
    directory = Path(tempfile.mkdtemp(prefix="pixiv_ugoira_", dir=_temp_dir))
    try:
        frames = metadata.frames
        # Drain the worker before reclaiming its directory on cancellation.
        task = asyncio.create_task(asyncio.to_thread(_extract_frames, archive, directory, frames))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.gather(task, return_exceptions=True)
            raise
        if await _run_ffmpeg(directory):
            return None
        output = directory / "output.gif"
        size = output.stat().st_size
        if not 0 < size < MAX_MEDIA_BYTES:
            return None
        info = {"frames": len(frames), "size": size}
        if _config.image_send_method == "file":
            return output.replace(directory.parent / f"pixiv_{uuid.uuid4().hex}.gif"), info
        return await asyncio.to_thread(output.read_bytes), info
    finally:
        await asyncio.to_thread(shutil.rmtree, directory, True)


async def send_forward_message(
    client: AppPixivAPI,
    event,
    images,
    build_detail_message_func,
    send_all_pages: bool = False,
    summary_text: Optional[str] = None,
    single_batch: bool = False,
):
    """
    直接下载图片并组装 nodes，避免不兼容消息类型。
    自动检测动图并使用相应的处理方式。
    """
    batch_size = len(images) if single_batch and images else 10
    nickname = "PixivBot"
    # 在处理转发消息之前，先清理可能存在的旧文件
    await clean_temp_dir(_temp_dir, max_files=20)
    class SinglePageUrls:
        def __init__(self, illust):
            self.original = getattr(illust.meta_single_page, "original_image_url", None)
            self.large = getattr(illust.image_urls, "large", None)
            self.medium = getattr(illust.image_urls, "medium", None)

    image_items = []
    for img in images:
        if hasattr(img, "type") and img.type == "ugoira":
            detail_message = (
                build_detail_message_func(img) if _config.show_details else None
            )
            image_items.append(("ugoira", img, None, detail_message))
            continue

        detail_message = build_detail_message_func(img)
        if send_all_pages and img.page_count > 1:
            for page_index, page in enumerate(img.meta_pages):
                page_detail = (
                    f"第 {page_index + 1}/{img.page_count} 页\n{detail_message or ''}"
                )
                image_items.append(("image", img, page.image_urls, page_detail))
        else:
            if img.page_count > 1:
                url_obj = img.meta_pages[0].image_urls
            else:
                url_obj = SinglePageUrls(img)
            image_items.append(("image", img, url_obj, detail_message))

    for i in range(0, len(image_items), batch_size):
        batch_items = image_items[i : i + batch_size]
        nodes_list = []
        if summary_text and i == 0:
            nodes_list.append(Node(name=nickname, content=[Plain(summary_text)]))
        total_bytes = 0
        async with AsyncExitStack() as preparing, aiohttp.ClientSession() as session:
            preparing.push_async_callback(cleanup_pixiv_temp_files, nodes_list)
            for item_type, img, url_obj, detail_message in batch_items:
                if item_type == "ugoira":
                    # 使用通用函数处理动图
                    content = await process_ugoira_for_content(
                        client, session, img, detail_message
                    )
                    if content:
                        # 成功获取到GIF内容
                        gif_data = content["gif_data"]
                        ugoira_info = content["ugoira_info"]
                        gif_comp = await _gif_component(gif_data)
                        node_content = [gif_comp]
                        if _config.show_details and ugoira_info:
                            node_content.append(Plain(ugoira_info))
                    else:
                        node_content = [Plain("动图处理失败")]
                else:
                    # 处理普通图片
                    # 使用与普通消息相同的质量降级逻辑
                    quality_preference = ["original", "large", "medium"]
                    start_index = (
                        quality_preference.index(_config.image_quality)
                        if _config.image_quality in quality_preference
                        else 0
                    )
                    qualities_to_try = quality_preference[start_index:]

                    headers = {
                        "Referer": "https://www.pixiv.net/",
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36",
                    }
                    node_content = []
                    image_sent = False

                    # 按质量优先级尝试下载图片，与普通消息保持一致
                    for quality in qualities_to_try:
                        image_url = getattr(url_obj, quality, None)
                        if not image_url:
                            continue

                        logger.info(
                            f"Pixiv 插件：转发消息尝试发送图片，质量: {quality}, URL: {image_url}"
                        )
                        img_comp = await _download_component(session, image_url, headers)
                        if img_comp:
                            node_content.append(img_comp)
                            image_sent = True
                            break  # 成功下载，跳出质量循环
                        else:
                            logger.warning(
                                f"Pixiv 插件：转发消息图片下载失败 (质量: {quality})。尝试下一质量..."
                            )

                    if not image_sent:
                        node_content.append(Plain("图片下载失败，仅发送信息"))

                    if _config.show_details:
                        node_content.append(Plain(detail_message))

                node = Node(name=nickname, content=node_content)
                nodes_list.append(node)
                total_bytes += sum(_local_size(part) for part in node_content if isinstance(part, Image))
                if total_bytes > MAX_CHAIN_BYTES:
                    yield event.plain_result("图片下载失败：本批图片总体积超出限制。")
                    return
            preparing.pop_all()
        if nodes_list:
            nodes_obj = Nodes(nodes=nodes_list)
            yield event.chain_result([nodes_obj])
