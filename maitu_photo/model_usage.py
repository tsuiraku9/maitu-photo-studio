"""模型接口返回的用量数据和任务内汇总。"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any


def host_tokens(result: Mapping[str, Any]) -> dict[str, int]:
    # MaiBot 能力层用 0 填充缺失字段，只采用有明确计数的字段。
    return _counts(result, {
        "input_tokens": "prompt_tokens",
        "output_tokens": "completion_tokens",
        "total_tokens": "total_tokens",
        "cached_input_tokens": "prompt_cache_hit_tokens",
        "uncached_input_tokens": "prompt_cache_miss_tokens",
    }, minimum=1)


def image_provider_tokens(result: Mapping[str, Any]) -> dict[str, int]:
    usage = result.get("usage")
    if not isinstance(usage, Mapping):
        return {}

    # Images API 与 Chat Completions 对同一指标使用不同的字段名。
    tokens = _counts(usage, {"input_tokens": "prompt_tokens", "output_tokens": "completion_tokens"})
    tokens.update(_counts(usage, {key: key for key in ("input_tokens", "output_tokens", "total_tokens")}))
    for name, detail in (("prompt_tokens_details", "input"), ("input_tokens_details", "input"),
                         ("output_tokens_details", "output")):
        fields = usage.get(name)
        if isinstance(fields, Mapping):
            tokens.update(_counts(fields, {f"{detail}_{part}": part for part in ("text_tokens", "image_tokens")}))
            if detail == "input":
                tokens.update(_counts(fields, {"cached_input_tokens": "cached_tokens"}))
    return tokens


def summarize_usage(calls: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """保留整项任务的调用总数，按模型汇总可归属的输入与 Token。"""
    total = _empty_summary()
    by_model = {}
    for call in calls:
        tokens = call["tokens"]
        input_texts = call.get("input_texts", 0)
        _add_call(total, tokens, input_texts)
        models = tuple(sorted(set(call["models"])))
        embedding_inputs = call.get("embedding_inputs_by_model")
        # 有整批 Token 或历史记录只有批次总量时，按该批次的模型组合记账。
        if embedding_inputs and not tokens:
            for entry in embedding_inputs:
                key = (entry["model"],) if entry["model"] else ()
                _add_call(by_model.setdefault(key, _empty_summary()), {}, entry["input_texts"])
        else:
            _add_call(by_model.setdefault(models, _empty_summary()), tokens, input_texts)
    return {**total, "by_model": [{"models": list(models), **usage} for models, usage in by_model.items()]}


def _empty_summary() -> dict[str, Any]:
    return {"calls": 0, "calls_with_tokens": 0, "embedding_texts": 0, "tokens": {}}


def _add_call(summary: dict[str, Any], tokens: Mapping[str, int], input_texts: int) -> None:
    summary["calls"] += 1
    summary["calls_with_tokens"] += bool(tokens)
    summary["embedding_texts"] += input_texts
    for field, count in tokens.items():
        aggregate = summary["tokens"].setdefault(field, {"count": 0, "calls": 0})
        aggregate["count"] += count
        aggregate["calls"] += 1


def _counts(source: Mapping[str, Any], fields: Mapping[str, str], *, minimum: int = 0) -> dict[str, int]:
    counts = {}
    for field, source_field in fields.items():
        value = source.get(source_field)
        if type(value) is int and value >= minimum:
            counts[field] = value
    return counts
