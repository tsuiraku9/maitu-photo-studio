"""Small adapter around MaiBot's LLM capability for JSON metadata tasks."""

from __future__ import annotations

from collections import Counter
from typing import Any, Awaitable, Callable

import base64
import json
import re

from .model_usage import host_tokens
from .task_trace import chat_prompt_outline, task_step


class LLMAdapterError(RuntimeError):
    """Raised when an auxiliary LLM call cannot produce valid structured data."""


def _strip_json_fence(text: str) -> str:
    value = (text or "").strip()
    if value.startswith("```"):
        value = re.sub(r"^```(?:json)?\s*", "", value, flags=re.I)
        value = re.sub(r"\s*```$", "", value)
    return value.strip()


def parse_json_response(result: Any) -> dict[str, Any]:
    if not isinstance(result, dict) or not result.get("success", True):
        reason = result.get("reason") if isinstance(result, dict) else "无返回结果"
        raise LLMAdapterError(str(reason or "辅助模型调用失败"))
    text = str(result.get("response") or result.get("content") or "").strip()
    if not text:
        raise LLMAdapterError("辅助模型没有返回文本")
    try:
        value = json.loads(_strip_json_fence(text))
    except json.JSONDecodeError as exc:
        raise LLMAdapterError(f"辅助模型返回不是合法 JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise LLMAdapterError("辅助模型 JSON 顶层必须是对象")
    return value


class MaiBotLLMAdapter:
    """Adapter that works with the SDK proxy and a test-friendly callable."""

    def __init__(
        self,
        ctx: Any = None,
        generate: Callable[..., Awaitable[Any]] | None = None,
        *,
        rpc_timeout_seconds: float = 30.0,
    ) -> None:
        if isinstance(rpc_timeout_seconds, bool) or rpc_timeout_seconds <= 0:
            raise ValueError("rpc_timeout_seconds must be positive")
        self.ctx = ctx
        self._generate = generate
        self._rpc_timeout_ms = max(1, round(rpc_timeout_seconds * 1000))

    async def generate_text(
        self,
        prompt: str | list[dict[str, Any]],
        *,
        task_name: str = "",
        temperature: float | None = None,
        max_tokens: int | None = None,
        trace_prompt: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        # Host 1.2.5 treats model= as [[models]].name once task_name is present.
        # Omit empty task_name so SDK keeps its default (utils); do not send model=.
        generate_kwargs: dict[str, Any] = {
            "prompt": prompt,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "timeout_ms": self._rpc_timeout_ms,
        }
        normalized_task_name = task_name.strip()
        if normalized_task_name:
            generate_kwargs["task_name"] = normalized_task_name
        prompt_view = trace_prompt if trace_prompt is not None else (
            prompt if isinstance(prompt, str) else chat_prompt_outline(prompt)
        )
        with task_step("调用辅助模型", 模型任务=normalized_task_name or "utils", 提示词=prompt_view,
                       温度=temperature, 输出上限=max_tokens) as step:
            usage = step["model_usage"] = {"kind": "auxiliary", "models": [], "tokens": {}}
            if self._generate is not None:
                result = await self._generate(**generate_kwargs)
            else:
                if self.ctx is None:
                    raise LLMAdapterError("MaiBot LLM 上下文尚未注入")
                result = await self.ctx.llm.generate(**generate_kwargs)
            if isinstance(result, dict):
                model = result.get("model_name") or result.get("model")
                if isinstance(model, str) and model:
                    usage["models"] = [model[:256]]
                usage["tokens"] = host_tokens(result)
                step["返回文本"] = result.get("response") or result.get("content")
                if not result.get("success", True):
                    raise LLMAdapterError("辅助模型返回调用失败")
            return result

    async def embed_texts(self, texts: list[str]) -> list[tuple[str, list[float]]]:
        with task_step("计算文本嵌入", 模型任务="embedding", 输入文本=texts) as step:
            usage = step["model_usage"] = {"kind": "embedding", "models": [], "tokens": {}, "input_texts": len(texts)}
            result = await self.ctx.llm.embed(
                texts=texts, max_concurrent=4, timeout_ms=self._rpc_timeout_ms,
            )
            if not result.get("success") or len(result.get("results", [])) != len(texts):
                reason = result.get("error") or "返回向量数与输入数不一致"
                raise LLMAdapterError(f"MaiBot 文本嵌入失败：{reason}")
            vectors = [(row["model_name"], row["embedding"]) for row in result["results"]]
            inputs_by_model = Counter(name[:256] for name, _ in vectors)
            usage["models"] = [name for name in inputs_by_model if name]
            usage["embedding_inputs_by_model"] = [
                {"model": name, "input_texts": count} for name, count in inputs_by_model.items()
            ]
            step["模型与维度"] = [{"模型": name, "维度": len(vector)} for name, vector in vectors]
            return vectors

    async def generate_json(
        self,
        prompt: str,
        *,
        task_name: str = "",
        image_bytes: bytes | None = None,
        mime_type: str = "image/jpeg",
        temperature: float | None = 0.1,
        max_tokens: int | None = 2048,
    ) -> dict[str, Any]:
        if image_bytes:
            data_url = f"data:{mime_type};base64,{base64.b64encode(image_bytes).decode('ascii')}"
            messages: list[dict[str, Any]] = [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": data_url}},
                    ],
                }
            ]
            result = await self.generate_text(
                messages,
                task_name=task_name,
                temperature=temperature,
                max_tokens=max_tokens,
            )
        else:
            result = await self.generate_text(
                prompt,
                task_name=task_name,
                temperature=temperature,
                max_tokens=max_tokens,
            )
        return parse_json_response(result)
