"""Safe rendering and validation of all configurable LLM prompts."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping

import re
import string

from .config import PromptSection


class PromptTemplateError(ValueError):
    """提示词中的占位符与传入资料不匹配。"""


class _StrictMapping(dict[str, Any]):
    def __missing__(self, key: str) -> Any:
        raise PromptTemplateError(f"提示词缺少参数: {key}")


def template_fields(template: str) -> set[str]:
    fields: set[str] = set()
    for _, field_name, _, _ in string.Formatter().parse(template or ""):
        if field_name:
            fields.add(field_name.split(".", 1)[0].split("[", 1)[0])
    return fields


def validate_template(template: str, allowed: Iterable[str]) -> None:
    unknown = template_fields(template) - set(allowed)
    if unknown:
        raise PromptTemplateError(f"提示词包含未允许的占位符: {', '.join(sorted(unknown))}")


def render_prompt(template: str, allowed: Iterable[str], **values: Any) -> str:
    validate_template(template, allowed)
    return template.format_map(_StrictMapping(values)).strip()


_IMAGE_REFERENCE = re.compile(r"\[\[([^\[\]]+)\]\]")


def render_photo_prompt(template: str, image_numbers: Mapping[str, int]) -> str:
    """按附件序号渲染视觉策划中的图片引用。"""
    used: set[str] = set()

    def replace(match: re.Match[str]) -> str:
        role = match[1]
        if role not in image_numbers:
            raise PromptTemplateError(f"图片引用 {match[0]} 需要对应的参考图。")
        used.add(role)
        return f"图 {image_numbers[role]}"

    prompt = _IMAGE_REFERENCE.sub(replace, template)
    if "[[" in prompt or "]]" in prompt:
        raise PromptTemplateError("提示词中的图片引用须使用完整的 [[候选编号]] 标记。")
    if missing := image_numbers.keys() - used:
        marks = "、".join(f"[[{role}]]" for role in image_numbers if role in missing)
        raise PromptTemplateError(f"请在提示词中用 {marks} 引用对应图片并说明用途。")
    return prompt


@dataclass
class PromptService:
    """Central prompt renderer; swapping a config is atomic at the caller."""

    config: PromptSection

    def render(self, name: str, **values: Any) -> str:
        template = getattr(self.config, name)
        allowed = {
            "user_prompt",
            "negative_instruction",
            "description",
            "person_prompt",
            "outfit_prompt",
            "scene_prompt",
            "negative_prompt",
            "person_style",
            "scene_hint",
            "candidate_json",
            "task_id",
            "error",
            "scene_signature",
            "selected_tags",
            "source_summary",
            "nickname",
            "personality",
            "appearance_hint",
        }
        return render_prompt(template, allowed, **values)

    def render_tool(self, name: str, fallback_brief: str, fallback_detailed: str) -> tuple[str, str]:
        section = getattr(self.config, name)
        brief = section.brief.strip() or fallback_brief
        detailed = section.detailed.strip() or fallback_detailed
        return brief, detailed
