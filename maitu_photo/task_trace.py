"""写真任务的持久过程记录，正文经私有 WebUI 按步骤读取。"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Iterator

import asyncio
import re

from .logging_utils import diagnostic_error, redact_secrets

if TYPE_CHECKING:
    from .storage import SQLiteStorage


_recording: ContextVar[tuple[SQLiteStorage, str, str] | None] = ContextVar("photo_task_trace", default=None)
_DATA_URL = re.compile(r"data:[\w.+/-]+;base64,[A-Za-z0-9+/=]+", re.IGNORECASE)
_CREDENTIAL_FIELDS = {"apikey", "xapikey", "authorization", "cookie", "password", "secret", "token"}


@contextmanager
def record_task(storage: SQLiteStorage, task_id: str, provider_key: str) -> Iterator[None]:
    token = _recording.set((storage, task_id, provider_key))
    try:
        yield
    finally:
        _recording.reset(token)


def _trace_value(value: Any, provider_key: str) -> Any:
    if isinstance(value, str):
        if provider_key:
            value = value.replace(provider_key, "[凭据]")
        return redact_secrets(_DATA_URL.sub("[图片数据]", value))
    if isinstance(value, dict):
        return {
            key: "[凭据]" if key.casefold().replace("-", "").replace("_", "") in _CREDENTIAL_FIELDS
            else _trace_value(entry, provider_key)
            for key, entry in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_trace_value(entry, provider_key) for entry in value]
    return value


@contextmanager
def task_step(title: str, **inputs: Any) -> Iterator[dict[str, Any]]:
    """进入步骤时即落库，结束时登记输出和状态。"""
    result: dict[str, Any] = {}
    recording = _recording.get()
    if recording is None:
        yield result
        return
    storage, task_id, provider_key = recording
    step_id = storage.start_task_step(task_id, title, _trace_value(inputs, provider_key))
    try:
        yield result
    except asyncio.CancelledError:
        storage.finish_task_step(step_id, "interrupted", _trace_value(result, provider_key))
        raise
    except Exception as exc:
        result["错误类别"] = diagnostic_error(exc)
        storage.finish_task_step(step_id, "failed", _trace_value(result, provider_key))
        raise
    else:
        storage.finish_task_step(step_id, "completed", _trace_value(result, provider_key))


def chat_prompt_outline(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """保留消息顺序与可读提示词，用素材标记表示图片和原始聊天内容。"""
    projection = []
    for message in messages:
        content = message["content"]
        if isinstance(content, list):
            content = [
                part["text"] if part["type"] == "text" else "[图片]"
                for part in content
            ]
        projection.append({"role": message["role"], "content": content})
    return projection
