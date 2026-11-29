"""读取视觉策划所需的 MaiBot 聊天和工具结果。"""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from time import monotonic
from typing import Any
from xml.etree import ElementTree


_MAX_CONTEXT_IMAGE_BYTES = 16 * 1024 * 1024
_TOOL_MEDIA = re.compile(r"<tool_result_media_list>.*?</tool_result_media_list>\s*\Z", re.DOTALL)


@dataclass(frozen=True, slots=True)
class ToolResult:
    name: str
    timestamp: str
    text: str
    image_ids: tuple[str, ...]
    success: bool


class PlannerToolResults:
    """按真实聊天流保存 Planner 请求中可归属的工具结果。"""

    def __init__(self, *, ttl_seconds: float = 300, max_streams: int = 48) -> None:
        self.ttl_seconds = ttl_seconds
        self.max_streams = max_streams
        self._streams: OrderedDict[str, tuple[float, tuple[ToolResult, ...]]] = OrderedDict()

    def capture(self, payload: dict[str, Any]) -> None:
        scope = payload.get("session_id")
        if payload.get("item_schema_version") != 1 or not scope:
            return
        focus = scope.startswith("focus:")
        targets = {scope}
        if focus:
            targets = {
                stream_id for definition in payload["tool_definitions"]
                for stream_id in definition.get("function", {}).get("parameters", {})
                .get("properties", {}).get("session_id", {}).get("enum", [])
            }
        calls = {}
        results: dict[str, list[ToolResult]] = {stream_id: [] for stream_id in targets}
        for item in payload["items"]:
            if item["item_type"] == "FunctionCallItem":
                call = item["tool_call"]
                target = call["args"].get("session_id") if focus else scope
                if isinstance(target, str) and target in targets:
                    calls[call["call_id"]] = (target, call["func_name"])
            elif item["item_type"] == "FunctionCallOutputItem" and item["call_id"] in calls:
                target, name = calls.pop(item["call_id"])
                text, image_ids = _tool_output(item["call_id"], item["output"])
                results[target].append(ToolResult(
                    name, item.get("meta", {}).get("timestamp", ""), text, image_ids, item["success"],
                ))
        now = monotonic()
        for stream_id, values in results.items():
            self._streams.pop(stream_id, None)
            self._streams[stream_id] = (now, tuple(values))
        while len(self._streams) > self.max_streams:
            self._streams.popitem(last=False)

    def for_stream(self, stream_id: str) -> tuple[ToolResult, ...]:
        record = self._streams.get(stream_id)
        if record and monotonic() - record[0] <= self.ttl_seconds:
            return record[1]
        self._streams.pop(stream_id, None)
        return ()


def _tool_output(call_id: str, output: str) -> tuple[str, tuple[str, ...]]:
    match = _TOOL_MEDIA.search(output)
    if match is None:
        return output, ()
    try:
        media = ElementTree.fromstring(match[0])
    except ElementTree.ParseError:
        return output, ()
    prefix = f"tool_result:{call_id}:"
    image_ids = []
    for item in media.findall("media"):
        source_id = item.get("msg_id", "")
        if not source_id.startswith(prefix) or not re.fullmatch(r"[0-9]+", source_id[len(prefix):]):
            continue
        if item.get("type") == "image" or item.get("mime", "").startswith("image/"):
            image_ids.append(source_id)
    return output[:match.start()].rstrip(), tuple(dict.fromkeys(image_ids))


@dataclass(frozen=True, slots=True)
class _ImageLocation:
    source: str
    source_id: str
    index: int
    label: str


def _message_entry(message: dict[str, Any], *, observation: bool) -> tuple[dict[str, Any], list[_ImageLocation]]:
    message_id = message["message_id"]
    user = message.get("message_info", {}).get("user_info", {})
    speaker = user.get("user_cardname") or user.get("user_nickname") or "聊天参与者"
    parts = []
    locations = []
    image_index = 0
    timestamp = _local_time(message.get("timestamp"))
    for segment in message.get("raw_message", []):
        kind, data = segment.get("type"), segment.get("data")
        if kind == "text" and data:
            parts.append({"text": data})
        elif kind == "at" and isinstance(data, dict):
            name = data.get("target_user_cardname") or data.get("target_user_nickname") or "聊天参与者"
            parts.append({"text": f"@{name}"})
        elif kind == "image":
            if not observation:
                locations.append(_ImageLocation(
                    "chat", message_id, image_index, f"聊天图片 · {timestamp[:19]} · 第 {image_index + 1} 张",
                ))
                parts.append({"image_index": image_index})
            image_index += 1
    if not parts and not image_index and message.get("processed_plain_text"):
        parts.append({"text": message["processed_plain_text"]})
    return {"source": "chat", "speaker": speaker, "time": timestamp, "parts": parts}, locations


def _local_time(value: Any) -> str:
    if not value:
        return ""
    try:
        try:
            timestamp = datetime.fromtimestamp(float(value), timezone.utc)
        except ValueError:
            timestamp = datetime.fromisoformat(value)
        return timestamp.astimezone().isoformat(timespec="microseconds")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


async def _load_images_for_message(ctx: Any, stream_id: str, message_id: str) -> list[dict[str, Any]]:
    message = await ctx.message.get_by_id(message_id, stream_id=stream_id, include_binary_data=True)
    if (
        not isinstance(message, dict)
        or message.get("session_id") != stream_id
        or message.get("message_id") != message_id
    ):
        return []
    return [segment for segment in message.get("raw_message", []) if segment.get("type") == "image"]


async def collect_context(
    ctx: Any,
    stream_id: str,
    *,
    before: datetime,
    include_chat: bool,
    tool_results: tuple[ToolResult, ...],
    photo_message_ids: set[str],
    photo_hashes: set[str],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, str]], str]:
    """保留文字顺序和原图索引，返回策划资料、原图和消息接口状态。"""
    entries = []
    chat_status = "关闭"
    if include_chat:
        try:
            messages = await ctx.message.get_recent(stream_id, limit=100)
            if not isinstance(messages, list):
                raise RuntimeError("message.get_recent")
            chat_status = "已读取"
            for message in messages:
                if message.get("session_id") != stream_id or not message.get("message_id"):
                    continue
                # 接口以查询时刻为上界，拍摄资料以工具发起时刻为上界。
                timestamp = _local_time(message.get("timestamp"))
                if timestamp and datetime.fromisoformat(timestamp) > before:
                    continue
                entry, locations = _message_entry(message, observation=message["message_id"] in photo_message_ids)
                if entry["parts"]:
                    entries.append((entry, locations))
        except (AttributeError, RuntimeError, OSError, ValueError, TimeoutError):
            chat_status = "读取失败"
    for result in tool_results:
        entry = {"source": "tool", "tool": result.name, "time": _local_time(result.timestamp), "success": result.success}
        entry["parts"] = [{"text": result.text}]
        locations = [_ImageLocation("tool", image_id, 0, f"工具图片 · {result.name}") for image_id in result.image_ids]
        entry["parts"].extend({"image_index": index} for index in range(len(locations)))
        entries.append((entry, locations))
    entries.sort(key=lambda pair: datetime.fromisoformat(pair[0]["time"]).timestamp() if pair[0]["time"] else 0)

    originals: dict[str, dict[str, str]] = {}
    bytes_left = _MAX_CONTEXT_IMAGE_BYTES
    for entry, locations in reversed(entries):
        if not locations:
            continue
        by_index = {part["image_index"]: part for part in entry["parts"] if "image_index" in part}
        message_images = None
        for ordinal, location in enumerate(locations):
            part = by_index[location.index if location.source == "chat" else ordinal]
            part.pop("image_index")
            part["image"] = ""
            if not bytes_left:
                continue
            try:
                if location.source == "chat":
                    if message_images is None:
                        message_images = await _load_images_for_message(ctx, stream_id, location.source_id)
                    image = message_images[location.index] if location.index < len(message_images) else {}
                else:
                    response = await ctx.maisaka.context.resolve_image(stream_id, location.source_id, location.index)
                    image = response.get("image") or {}
                encoded = image.get("binary_data_base64", "")
                data = base64.b64decode(encoded, validate=True) if encoded else b""
            except (AttributeError, RuntimeError, OSError, ValueError, TimeoutError, binascii.Error):
                continue
            if not data:
                continue
            digest = hashlib.sha256(data).hexdigest()
            if digest in photo_hashes:
                part.pop("image")
                continue
            if digest not in originals:
                if len(data) > bytes_left:
                    continue
                originals[digest] = {"data": encoded, "source": location.source, "label": location.label}
                bytes_left -= len(data)
            part["image"] = digest
    return [entry for entry, _ in entries if any(entry["parts"])], originals, chat_status
