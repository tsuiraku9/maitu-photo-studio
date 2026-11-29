"""从已投递的成片识别、比对和核验图库素材。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from io import BytesIO
from pathlib import Path
from typing import Annotated, Any, Literal

import json

from PIL import Image
from pydantic import BaseModel, ConfigDict, Field

from .config import StudioSection
from .llm_adapter import LLMAdapterError, parse_json_response
from .models import ReferenceAsset, ReferenceCategory
from .prompts import render_prompt
from .selection import CATEGORY_NAMES, ReferenceSelector, asset_document, image_part, path_image, text_part
from .task_trace import task_step


def enabled_backfill_categories(settings: StudioSection) -> set[ReferenceCategory]:
    switches = {
        ReferenceCategory.OUTFIT: settings.auto_backfill_outfit,
        ReferenceCategory.SCENE: settings.auto_backfill_scene,
    }
    return {category for category, enabled in switches.items() if enabled}


Detail = Annotated[str, Field(min_length=1, max_length=500)]


class BackfillTarget(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    name: Annotated[str, Field(min_length=1, max_length=80)]
    location: Detail
    appearance: Detail


class BackfillObservation(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    reason: Detail
    target: BackfillTarget | None


class BackfillComparison(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    outcome: Literal["new", "duplicate", "unclear"]
    reason: Detail
    reference_id: str | None = None


class BackfillVerification(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    outcome: Literal["match", "mismatch", "unclear"]
    reason: Detail


def _photo_part(data: bytes) -> dict[str, Any]:
    with Image.open(BytesIO(data)) as image:
        return image_part(image, max_edge=1536)


def _target_label(category: ReferenceCategory, target: BackfillTarget) -> str:
    return f"{CATEGORY_NAMES[category]}目标 {target.name}，位于{target.location}，可见特征为{target.appearance}。"


class BackfillReviewer:
    def __init__(self, selector: ReferenceSelector, image_work: Callable[..., Any]) -> None:
        self.selector = selector
        self.image_work = image_work

    async def inspect(
        self, source: bytes, categories: Sequence[ReferenceCategory],
    ) -> dict[ReferenceCategory, BackfillObservation]:
        prompts = self.selector.config.prompts
        schema = {
            category.value: {
                "reason": f"{CATEGORY_NAMES[category]}的入选或跳过依据",
                "target": {"name": "素材名", "location": "在成片中的位置", "appearance": "可见特征"},
            }
            for category in categories
        }
        instructions = (
            f"{prompts.backfill_inspection}\n"
            "仅返回所列类别的 JSON 对象，每类给出 reason。该类缺少合格的可见素材时，将 target 写为 null。\n"
            f"{json.dumps(schema, ensure_ascii=False)}"
        )
        with task_step("识别成片中的补库素材", 类别=list(categories)) as step:
            result = await self._judge(instructions, [await self.image_work(_photo_part, source)])
            if result.keys() != schema.keys():
                raise LLMAdapterError("补库识别结果的类别须与请求一致。")
            observations = {category: BackfillObservation.model_validate(result[category]) for category in categories}
            step["素材判定"] = {category: observation.model_dump() for category, observation in observations.items()}
            return observations

    async def compare(
        self,
        category: ReferenceCategory,
        target: BackfillTarget,
        source: bytes,
        *,
        used_reference_id: str,
        before_request: Callable[[], None],
    ) -> BackfillComparison:
        config = self.selector.config
        with task_step("比对图库中的同类素材", 类别=category, 目标=target.model_dump()) as step:
            pool = [
                asset for asset in self.selector.gallery.list_assets(category=category, limit=10_000)
                if asset.reference_path.is_file()
            ]
            step["同类素材数量"] = len(pool)
            if not pool:
                comparison = BackfillComparison(outcome="new", reason="图库没有可比对的同类图片。")
            else:
                before_request()
                used = next((asset for asset in pool if asset.id == used_reference_id), None)
                candidates = [asset for asset in pool if asset.id != used_reference_id]
                limit = config.studio.candidates_per_category
                if len(candidates) > limit:
                    candidates = await self.selector.rank_candidates(
                        {category: candidates}, {category: f"{target.name}。{target.appearance}"}, limit=limit,
                    )
                if used is not None:
                    candidates.insert(0, used)
                step["比对参考图"] = [asset.id for asset in candidates]
                content = await self.image_work(self._comparison_content, category, target, source, candidates)
                instructions = (
                    f"{config.prompts.backfill_comparison}\n"
                    "仅返回 JSON。outcome 填写 new、duplicate 或 unclear，reason 写可见证据。"
                    "判为 duplicate 时，reference_id 填对应的候选 ID，其余情况填 null。\n"
                    '{"outcome":"","reason":"","reference_id":null}'
                )
                comparison = BackfillComparison.model_validate(await self._judge(instructions, content))
                if comparison.outcome == "duplicate" and comparison.reference_id not in {
                    asset.id for asset in candidates
                }:
                    raise LLMAdapterError("同一素材需要对应图库候选 ID。")
            step["比对结论"] = comparison.model_dump()
            return comparison

    @staticmethod
    def _comparison_content(
        category: ReferenceCategory, target: BackfillTarget, source: bytes, candidates: list[ReferenceAsset],
    ) -> list[dict[str, Any]]:
        parts = [text_part(_target_label(category, target)), text_part("成片"), _photo_part(source)]
        for asset in candidates:
            parts.extend([text_part(f"图库素材 {asset.id}\n{asset_document(asset)}"), path_image(asset.reference_path)])
        return parts

    def extraction_prompt(self, target: BackfillTarget, layout_prompt: str) -> str:
        values = {**target.model_dump(), "layout_prompt": layout_prompt}
        return render_prompt(self.selector.config.prompts.backfill_extraction, values.keys(), **values)

    async def verify(
        self, category: ReferenceCategory, target: BackfillTarget, source: bytes, reference: bytes,
    ) -> None:
        config = self.selector.config
        instructions = (
            f"{config.prompts.backfill_verification}\n"
            "仅返回 JSON。outcome 填写 match、mismatch 或 unclear，reason 写可见证据。\n"
            '{"outcome":"","reason":""}'
        )
        with task_step("核验参考图与成片一致性", 类别=category, 目标=target.model_dump()) as step:
            source_part, reference_part = await self.image_work(lambda: (_photo_part(source), _photo_part(reference)))
            content = [
                text_part(_target_label(category, target)), text_part("成片"), source_part,
                text_part("提取结果"), reference_part,
            ]
            verification = BackfillVerification.model_validate(await self._judge(instructions, content))
            step["核验结论"] = verification.model_dump()
            if verification.outcome != "match":
                raise LLMAdapterError(f"提取结果未通过一致性核验。{verification.reason}")

    async def _judge(self, instructions: str, content: list[dict[str, Any]]) -> dict[str, Any]:
        settings = self.selector.config.model_tasks
        response = await self.selector.llm.generate_text(
            [{"role": "system", "content": instructions}, {"role": "user", "content": content}],
            task_name=settings.tagging_task_name, temperature=settings.temperature, max_tokens=settings.max_tokens,
        )
        return parse_json_response(response)
