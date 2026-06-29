import asyncio
import io
import re
import uuid
from pathlib import Path

from PIL import Image, UnidentifiedImageError

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools, register
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)

MAX_PIXELS = 8_000_000
MAX_SIDE = 4000
JPEG_QUALITY = 95

DECRYPT_SEND_DIRECT = "direct"
DECRYPT_SEND_DISABLED = "disabled"
DECRYPT_SEND_PRIVATE = "private"
DECRYPT_SEND_MODES = {
    DECRYPT_SEND_DIRECT,
    DECRYPT_SEND_DISABLED,
    DECRYPT_SEND_PRIVATE,
}


def gilbert_curve(width: int, height: int) -> list[tuple[int, int]]:
    result: list[tuple[int, int]] = []
    if width >= height:
        _gilbert(0, 0, width, 0, 0, height, result)
    else:
        _gilbert(0, 0, 0, height, width, 0, result)
    return result


def _gilbert(
    x: int,
    y: int,
    ax: int,
    ay: int,
    bx: int,
    by: int,
    result: list[tuple[int, int]],
) -> None:
    w = abs(ax + ay)
    h = abs(bx + by)

    dax = 0 if ax == 0 else (1 if ax > 0 else -1)
    day = 0 if ay == 0 else (1 if ay > 0 else -1)
    dbx = 0 if bx == 0 else (1 if bx > 0 else -1)
    dby = 0 if by == 0 else (1 if by > 0 else -1)

    if h == 1:
        for _ in range(w):
            result.append((x, y))
            x += dax
            y += day
        return

    if w == 1:
        for _ in range(h):
            result.append((x, y))
            x += dbx
            y += dby
        return

    ax2, ay2 = ax // 2, ay // 2
    bx2, by2 = bx // 2, by // 2
    w2 = abs(ax2 + ay2)
    h2 = abs(bx2 + by2)

    if 2 * w > 3 * h:
        if w2 % 2 and w > 2:
            ax2 += dax
            ay2 += day
        _gilbert(x, y, ax2, ay2, bx, by, result)
        _gilbert(x + ax2, y + ay2, ax - ax2, ay - ay2, bx, by, result)
    else:
        if h2 % 2 and h > 2:
            bx2 += dbx
            by2 += dby
        _gilbert(x, y, bx2, by2, ax2, ay2, result)
        _gilbert(x + bx2, y + by2, ax, ay, bx - bx2, by - by2, result)
        _gilbert(
            x + (ax - dax) + (bx2 - dbx),
            y + (ay - day) + (by2 - dby),
            -bx2,
            -by2,
            -(ax - ax2),
            -(ay - ay2),
            result,
        )


def process_image(image_bytes: bytes, *, encrypt: bool) -> bytes:
    image = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    width, height = image.size

    if width * height > MAX_PIXELS or width > MAX_SIDE or height > MAX_SIDE:
        scale = min(
            (MAX_PIXELS / (width * height)) ** 0.5,
            MAX_SIDE / width,
            MAX_SIDE / height,
            1,
        )
        width = max(1, round(width * scale))
        height = max(1, round(height * scale))
        image = image.resize((width, height), Image.LANCZOS)

    curve = gilbert_curve(width, height)
    total = width * height
    offset = round(((5**0.5 - 1) / 2) * total)

    src_pixels = list(image.getdata())
    dst_pixels: list[tuple[int, int, int] | None] = [None] * total

    for i in range(total):
        sx, sy = curve[i]
        dx, dy = curve[(i + offset) % total]
        src_idx = sy * width + sx
        dst_idx = dy * width + dx
        if encrypt:
            dst_pixels[dst_idx] = src_pixels[src_idx]
        else:
            dst_pixels[src_idx] = src_pixels[dst_idx]

    output_image = Image.new("RGB", (width, height))
    output_image.putdata(dst_pixels)
    output = io.BytesIO()
    output_image.save(output, format="JPEG", quality=JPEG_QUALITY)
    return output.getvalue()


@register(
    "bubble_image_obfuscation",
    "泡泡",
    "泡泡图片混淆：基于 Gilbert 曲线的图片混淆与解混淆",
    "0.1.0",
)
class BubbleImageObfuscation(Star):
    def __init__(
        self,
        context: Context,
        config: AstrBotConfig | None = None,
    ):
        super().__init__(context)
        self.config = config if config is not None else {}
        self.decrypt_send_mode = self._normalize_decrypt_send_mode(
            self.config.get("decrypt_send_mode", DECRYPT_SEND_DIRECT)
        )
        self.user_whitelist = self._normalize_user_id_set(
            self.config.get("user_whitelist", [])
        )
        self.user_blacklist = self._normalize_user_id_set(
            self.config.get("user_blacklist", [])
        )
        self.temp_dir = StarTools.get_data_dir(
            "astrbot_plugin_bubble_image_obfuscation"
        )
        self.temp_dir.mkdir(parents=True, exist_ok=True)

    @filter.command("混淆")
    async def cmd_encrypt(self, event: AstrMessageEvent):
        allowed, response = self._check_user_access(event)
        if not allowed:
            if response is not None:
                yield response
            return

        async for result in self._handle(event, encrypt=True):
            yield result

    @filter.command("解混淆")
    async def cmd_decrypt(self, event: AstrMessageEvent):
        allowed, response = self._check_user_access(event)
        if not allowed:
            if response is not None:
                yield response
            return

        if self.decrypt_send_mode == DECRYPT_SEND_DISABLED:
            yield event.plain_result("解混淆功能已关闭：当前配置为不发送。")
            return
        async for result in self._handle(event, encrypt=False):
            yield result

    async def _handle(self, event: AstrMessageEvent, *, encrypt: bool):
        image_segment = self._find_first_image(event)
        action = "混淆" if encrypt else "解混淆"

        if image_segment is None:
            yield event.plain_result(f"请把图片和 /{action} 发在同一条消息里。")
            return

        output_path: Path | None = None
        try:
            image_path = Path(await image_segment.convert_to_file_path())
            image_bytes = image_path.read_bytes()
            result = await asyncio.to_thread(
                process_image, image_bytes, encrypt=encrypt
            )

            output_path = self.temp_dir / f"bubble_{uuid.uuid4().hex}.jpg"
            output_path.write_bytes(result)

            async for send_result in self._send_result(
                event,
                output_path,
                encrypt=encrypt,
            ):
                yield send_result
        except UnidentifiedImageError:
            yield event.plain_result("处理失败：无法识别这张图片的格式。")
        except Exception as exc:
            logger.error(f"泡泡图片{action}失败: {exc}", exc_info=True)
            yield event.plain_result(f"处理失败：{exc}")
        finally:
            if output_path and output_path.exists():
                try:
                    output_path.unlink()
                except OSError as exc:
                    logger.warning(f"清理泡泡图片临时文件失败: {output_path} ({exc})")

    async def _send_result(
        self,
        event: AstrMessageEvent,
        output_path: Path,
        *,
        encrypt: bool,
    ):
        if encrypt or self.decrypt_send_mode == DECRYPT_SEND_DIRECT:
            yield event.image_result(str(output_path))
            return

        if self.decrypt_send_mode != DECRYPT_SEND_PRIVATE:
            yield event.image_result(str(output_path))
            return

        if not event.get_group_id():
            yield event.image_result(str(output_path))
            return

        async for result in self._send_private_decrypt_result(event, output_path):
            yield result

    async def _send_private_decrypt_result(
        self,
        event: AstrMessageEvent,
        output_path: Path,
    ):
        sender_id = event.get_sender_id()
        if not sender_id:
            yield event.plain_result("私聊发送失败：无法识别命令发送者。")
            return

        private_session = MessageSession(
            platform_name=event.get_platform_id(),
            message_type=MessageType.FRIEND_MESSAGE,
            session_id=sender_id,
        )
        message_chain = MessageChain().file_image(str(output_path))

        if await self._try_send_onebot_temp_private(
            event,
            sender_id,
            event.get_group_id(),
            message_chain,
        ):
            yield event.plain_result("已私聊发送解混淆图片。")
            return

        try:
            sent = await self.context.send_message(private_session, message_chain)
        except Exception as exc:
            logger.error(f"泡泡图片解混淆私聊发送失败: {exc}", exc_info=True)
            yield event.plain_result(f"私聊发送失败：{self._format_send_error(exc)}")
            return

        if sent:
            yield event.plain_result("已私聊发送解混淆图片。")
            return

        yield event.plain_result("私聊发送失败：未找到当前平台实例。")

    async def _try_send_onebot_temp_private(
        self,
        event: AstrMessageEvent,
        sender_id: str,
        group_id: str,
        message_chain: MessageChain,
    ) -> bool:
        if event.get_platform_name() != "aiocqhttp":
            return False
        if not sender_id.isdigit() or not group_id.isdigit():
            return False

        bot = getattr(event, "bot", None)
        if bot is None:
            return False

        try:
            messages = await AiocqhttpMessageEvent._parse_onebot_json(message_chain)
            if not messages:
                return False
            await bot.call_action(
                "send_private_msg",
                user_id=int(sender_id),
                group_id=int(group_id),
                message=messages,
            )
        except Exception as exc:
            logger.warning(
                f"泡泡图片解混淆 OneBot 临时会话发送失败: {exc}",
                exc_info=True,
            )
            return False

        return True

    @staticmethod
    def _format_send_error(exc: Exception) -> str:
        for candidate in (
            getattr(exc, "message", None),
            getattr(exc, "wording", None),
            str(exc),
        ):
            if not candidate:
                continue
            match = re.search(r'"errMsg"\s*:\s*"([^"]+)"', str(candidate))
            if match and match.group(1).strip():
                return match.group(1).strip()
        return "发送失败，请控制台查看报错"

    def _check_user_access(self, event: AstrMessageEvent):
        sender_id = event.get_sender_id().strip()
        if self.user_whitelist:
            if sender_id in self.user_whitelist:
                return True, None
            return False, event.plain_result("抱歉，你不在白名单无法使用")

        if sender_id in self.user_blacklist:
            return False, None

        return True, None

    @staticmethod
    def _normalize_user_id_set(value: object) -> set[str]:
        if not isinstance(value, list):
            return set()

        user_ids: set[str] = set()
        for item in value:
            text = str(item).strip()
            if text:
                user_ids.add(text)
        return user_ids

    @staticmethod
    def _normalize_decrypt_send_mode(value: object) -> str:
        if isinstance(value, str) and value in DECRYPT_SEND_MODES:
            return value
        return DECRYPT_SEND_DIRECT

    @staticmethod
    def _find_first_image(event: AstrMessageEvent) -> Comp.Image | None:
        reply_segments: list[object] = []
        for segment in event.get_messages():
            if isinstance(segment, Comp.Image):
                return segment
            if isinstance(segment, Comp.Reply) and segment.chain:
                reply_segments.extend(segment.chain)

        for segment in reply_segments:
            if isinstance(segment, Comp.Image):
                return segment
        return None
