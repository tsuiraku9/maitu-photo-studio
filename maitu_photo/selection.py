"""文本检索与多图视觉策划。"""

from __future__ import annotations

from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from typing import Any, Callable, Mapping

import base64
import hashlib
import json
import math
import re

from PIL import Image, ImageOps

from .config import PhotoPluginConfig
from .gallery import ReferenceGallery
from .llm_adapter import LLMAdapterError, MaiBotLLMAdapter, parse_json_response
from .models import BACKFILL_CATEGORIES, ReferenceAsset, ReferenceCategory
from .prompts import PromptTemplateError, render_photo_prompt, render_prompt
from .task_trace import chat_prompt_outline, task_step


CATEGORY_NAMES = {
    ReferenceCategory.PERSON: "人物",
    ReferenceCategory.OUTFIT: "服装",
    ReferenceCategory.SCENE: "场景",
    ReferenceCategory.OTHER: "其他物品",
}
_ROOM_ALIASES = {
    "bedroom": ("卧室", "睡房", "寝室", "bedroom", "bed room"),
    "bathroom": ("浴室", "卫生间", "洗手间", "淋浴间", "bathroom", "bath room", "restroom", "washroom"),
    "livingroom": ("客厅", "起居室", "living room", "livingroom", "lounge"),
    "kitchen": ("厨房", "kitchen"),
    "diningroom": ("餐厅", "饭厅", "dining room", "diningroom"),
    "study": ("书房", "study room", "home office", "study"),
    "balcony": ("阳台", "balcony"),
}
_ROOM_PATTERNS = {
    room: re.compile("|".join(
        rf"(?<![a-z]){re.escape(alias)}(?![a-z])" if alias.isascii() else re.escape(alias)
        for alias in sorted(aliases, key=len, reverse=True)
    ))
    for room, aliases in _ROOM_ALIASES.items()
}
_QUERY_STOP_WORDS = frozenset(
    "a an the at by in on of to for from with and or near beside photo scene reference board sheet room indoor private"
    .split()
)


def _terms(value: str, *, scene: bool) -> set[str]:
    normalized = re.sub(r"[_-]+", " ", value.casefold())
    if scene:
        for room, pattern in _ROOM_PATTERNS.items():
            normalized = pattern.sub(f" {room} ", normalized)
    return {term for term in re.findall(r"[a-z0-9]+|[\u3400-\u9fff]+", normalized) if term not in _QUERY_STOP_WORDS}


def _term_matches(query: str, label: str) -> bool:
    return query == label or (
        not query.isascii() and not label.isascii() and min(len(query), len(label)) > 1
        and (query in label or label in query)
    )


def _tag_score(asset: ReferenceAsset, query: str) -> int | None:
    scene = asset.category == ReferenceCategory.SCENE
    required = _terms(query, scene=scene)
    tags = asset.effective_tags
    labels = [asset.name]
    for value in tags.values():
        if isinstance(value, str):
            labels.append(value)
        elif isinstance(value, list):
            labels.extend(value)
    searchable = _terms(" ".join(labels), scene=scene)
    if scene:
        required_rooms = required & _ROOM_ALIASES.keys()
        actual_rooms = _terms(str(tags.get("room_type", "")), scene=True) & _ROOM_ALIASES.keys()
        if not actual_rooms:
            actual_rooms = searchable & _ROOM_ALIASES.keys()
        if required_rooms and actual_rooms and required_rooms.isdisjoint(actual_rooms):
            return None
    return sum(any(_term_matches(term, label) for label in searchable) for term in required)


def _unit_vector(vector: list[float]) -> list[float]:
    norm = math.hypot(*vector)
    if not norm or not math.isfinite(norm):
        raise LLMAdapterError("MaiBot 嵌入模型返回了无效向量。")
    return [value / norm for value in vector]


def asset_document(asset: ReferenceAsset) -> str:
    tags = {
        key: value for key, value in asset.effective_tags.items() if key not in {"confidence", "privacy_eligible"}
    }
    return json.dumps(
        {"类别": CATEGORY_NAMES[asset.category], "名称": asset.name, "描述": tags},
        ensure_ascii=False,
        sort_keys=True,
    )


def text_part(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def image_part(image: Image.Image, *, max_edge: int = 768) -> dict[str, Any]:
    image = ImageOps.exif_transpose(image)
    image.thumbnail((max_edge, max_edge))
    with BytesIO() as buffer:
        image.convert("RGB").save(buffer, "JPEG", quality=82)
        encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{encoded}"}}


def path_image(path: Path) -> dict[str, Any]:
    with Image.open(path) as image:
        return image_part(image)


@dataclass(frozen=True, slots=True)
class PhotoReferenceInputs:
    """当天用图和队列中保存的参考约束。"""

    historical: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    fixed: Mapping[str, str] = field(default_factory=dict)
    omitted: tuple[str, ...] = ()
    excluded_ids: frozenset[str] = frozenset()
    search: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> PhotoReferenceInputs:
        historical: dict[str, list[str]] = {}
        for capture in payload.get("history", []):
            for reference in capture["uses"]:
                if asset_id := reference.get("asset_id"):
                    historical.setdefault(reference["role"], []).append(asset_id)
        for role, asset_id in payload.get("previous_references", {}).items():
            historical.setdefault(role, []).append(asset_id)
        return cls(
            historical={role: tuple(dict.fromkeys(ids)) for role, ids in historical.items()},
            fixed=payload.get("fixed", {}),
            omitted=tuple(payload.get("omit", ())),
            excluded_ids=frozenset(payload.get("excluded", ())),
            search=payload.get("search", {}),
        )


@dataclass(frozen=True, slots=True)
class PhotoMaterial:
    source: str
    label: str
    sha256: str
    asset: ReferenceAsset | None = None
    photo_id: str = ""
    data_base64: str = ""


def _image_from_base64(encoded: str) -> dict[str, Any]:
    with Image.open(BytesIO(base64.b64decode(encoded))) as image:
        return image_part(image)


class ReferenceSelector:
    def __init__(self, gallery: ReferenceGallery, llm: MaiBotLLMAdapter, config: PhotoPluginConfig) -> None:
        self.gallery = gallery
        self.llm = llm
        self.config = config

    async def candidates(
        self,
        *,
        description: str,
        inputs: PhotoReferenceInputs,
        limit: int,
        style: str,
    ) -> list[ReferenceAsset]:
        retained = []
        pools = {}
        history_counts = {}
        for category in ReferenceCategory:
            if category in inputs.omitted:
                continue
            if asset_id := inputs.fixed.get(category):
                asset = self.gallery.require(asset_id)
                if asset.category != category or not asset.is_selectable or not asset.reference_path.is_file():
                    raise ValueError(f"本次指定的{CATEGORY_NAMES[category]}参考图已不可用。")
                retained.append(asset)
                continue
            assets = {
                asset.id: asset
                for asset in self.gallery.list_candidates(category, exclude_ids=inputs.excluded_ids, limit=10_000)
                if asset.reference_path.is_file()
            }
            recent = [assets[asset_id] for asset_id in inputs.historical.get(category, ()) if asset_id in assets]
            if limit > 1 and recent:
                fresh = [asset for asset_id, asset in assets.items() if asset_id not in inputs.historical[category]]
                chosen = recent[:limit - bool(fresh)]
                retained.extend(chosen)
                history_counts[category] = len(chosen)
                if len(chosen) < limit and fresh:
                    pools[category] = fresh
            elif assets:
                pools[category] = list(assets.values())

        with task_step(
            "检查图库候选范围", 当天用图名额=history_counts, 每类上限=limit,
            待检索图库={role: len(assets) for role, assets in pools.items()},
        ):
            pass
        if pools:
            queries = {category: inputs.search.get(category, "").strip() or description for category in pools}
            explicit_search = {category for category in pools if inputs.search.get(category, "").strip()}
            retained.extend(await self.rank_candidates(
                pools, queries, limit=limit, style=style, explicit_search=explicit_search,
                limits={category: limit - count for category, count in history_counts.items()},
            ))
        return retained

    async def rank_candidates(
        self,
        pools: Mapping[ReferenceCategory, list[ReferenceAsset]],
        queries: Mapping[ReferenceCategory, str],
        *,
        limit: int,
        style: str = "",
        explicit_search: set[ReferenceCategory] | None = None,
        limits: Mapping[ReferenceCategory, int] | None = None,
    ) -> list[ReferenceAsset]:
        """用当前图库检索方式为每个类别筛选候选。"""
        if self.config.studio.reference_search_mode == "tags":
            candidates = []
            for category, pool in pools.items():
                category_limit = (limits or {}).get(category, limit)
                with task_step("匹配参考图标签", 类别=category, 检索词=queries[category], 每类上限=category_limit) as step:
                    minimum = 1 if explicit_search and category in explicit_search else 0
                    scores = [(asset, _tag_score(asset, queries[category])) for asset in pool]
                    matches = [(asset, score) for asset, score in scores if score is not None and score >= minimum]
                    ranked = sorted(matches, key=lambda row: (-row[1], row[0].id))
                    shortlist = ranked[:category_limit]
                    step["候选参考图"] = [{"ID": asset.id, "名称": asset.name, "命中数": score} for asset, score in shortlist]
                    candidates.extend(asset for asset, _ in shortlist)
            return candidates

        embedding_queries = [
            "。".join(value for value in (f"{CATEGORY_NAMES[category]}：{queries[category]}", style) if value)
            for category in pools
        ]
        candidates = []
        queries_embedded = await self.llm.embed_texts(embedding_queries)
        caches = {}
        for category, (model_name, query_vector) in zip(pools, queries_embedded, strict=True):
            query_vector = _unit_vector(query_vector)
            if model_name not in caches:
                caches[model_name] = self.gallery.storage.reference_vectors(model_name)
            cache = caches[model_name]
            missing = []
            scores = []
            for asset in pools[category]:
                document = asset_document(asset)
                digest = hashlib.sha256(document.encode("utf-8")).hexdigest()
                cached = cache.get(asset.id)
                if cached and cached[0] == digest and len(cached[1]) == len(query_vector):
                    scores.append((asset, _similarity(query_vector, cached[1])))
                else:
                    missing.append((asset, document, digest))
            for start in range(0, len(missing), 24):
                batch = missing[start:start + 24]
                vectors = await self.llm.embed_texts([document for _, document, _ in batch])
                records = []
                for (asset, _, digest), (actual_model, vector) in zip(batch, vectors, strict=True):
                    unit = _unit_vector(vector)
                    if actual_model == model_name and len(unit) == len(query_vector):
                        scores.append((asset, _similarity(query_vector, unit)))
                        records.append((asset.id, model_name, digest, unit))
                self.gallery.storage.put_reference_vectors(records)
            if not scores:
                raise LLMAdapterError("嵌入任务需要使用同一个模型比较需求与图库描述。")
            ranked = sorted(scores, key=lambda scored: (-scored[1], scored[0].id))
            category_limit = (limits or {}).get(category, limit)
            shortlist = ranked[:category_limit]
            with task_step("排列参考图", 类别=category, 模型=model_name, 每类上限=category_limit) as step:
                step.update({
                    "已比较": len(ranked), "需计算向量": len(missing),
                    "候选参考图": [{"ID": asset.id, "名称": asset.name, "相似度": round(score, 6)}
                                 for asset, score in shortlist],
                })
            candidates.extend(asset for asset, _ in shortlist)
        return candidates

    async def plan(
        self,
        *,
        description: str,
        items: list[dict[str, Any]],
        context_images: Mapping[str, dict[str, str]],
        history: list[dict[str, Any]],
        history_paths: Mapping[str, Path],
        personality: str,
        candidates: list[ReferenceAsset],
        inputs: PhotoReferenceInputs,
        style: str,
        image_work: Callable[..., Any],
    ) -> tuple[dict[str, Any], dict[str, str]]:
        prompts = self.config.prompts
        materials: dict[str, PhotoMaterial] = {}

        def add(material: PhotoMaterial) -> str:
            marker = f"r{len(materials) + 1}"
            materials[marker] = material
            return marker

        def prepare_input() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
            gallery_sections = []
            gallery_ids = {}
            for asset in candidates:
                marker = add(PhotoMaterial("gallery", asset.name, asset.sha256, asset=asset))
                gallery_ids[asset.id] = marker
                label = render_prompt(
                    prompts.planning_candidate, {"category", "id", "description"},
                    category=CATEGORY_NAMES[asset.category], id=marker, description=asset_document(asset),
                )
                gallery_sections.extend([text_part(label), path_image(asset.reference_path)])

            history_sections = []
            history_outline = []
            if history:
                history_sections.append(text_part(prompts.planning_source))
                history_outline.append(text_part(prompts.planning_source))
            for capture in history:
                label = f"当天成片 · {capture['time']}"
                uses = []
                for reference in capture["uses"]:
                    used = {key: reference[key] for key in ("role", "label", "usage")}
                    if marker := gallery_ids.get(reference.get("asset_id")):
                        used["candidate"] = marker
                    uses.append(used)
                note = {"时间": capture["time"], "拍摄摘要": capture["summary"], "当时用图": uses}
                photo_parts = [text_part(json.dumps(note, ensure_ascii=False))]
                history_outline.append(text_part(f"[{label}，当时用图 {len(uses)} 张]"))
                path = history_paths.get(capture["task_id"])
                if path:
                    try:
                        data = path.read_bytes()
                        encoded = base64.b64encode(data).decode("ascii")
                        preview = _image_from_base64(encoded)
                    except (OSError, ValueError, Image.DecompressionBombError):
                        pass
                    else:
                        marker = add(PhotoMaterial(
                            "history", label, hashlib.sha256(data).hexdigest(),
                            photo_id=capture["task_id"], data_base64=encoded,
                        ))
                        photo_parts.extend([text_part(f"当天成片 {marker}"), preview])
                        history_outline.extend([text_part(f"当天成片 {marker}"), preview])
                history_sections.extend(photo_parts)

            context_sections = []
            context_outline = []
            posted: dict[str, str] = {}
            if items:
                context_sections.append(text_part(prompts.planning_context_heading))
                context_outline.append(text_part(prompts.planning_context_heading))
            for item in items:
                header = {key: value for key, value in item.items() if key != "parts"}
                context_sections.append(text_part(json.dumps(header, ensure_ascii=False)))
                context_outline.append(text_part("[工具结果]" if item["source"] == "tool" else "[聊天消息]"))
                for part in item["parts"]:
                    if "text" in part:
                        context_sections.append(text_part(part["text"]))
                        continue
                    digest = part.get("image", "")
                    if marker := posted.get(digest):
                        context_sections.append(text_part(f"同一图片 {marker}"))
                    elif original := context_images.get(digest):
                        try:
                            preview = _image_from_base64(original["data"])
                        except (OSError, ValueError, Image.DecompressionBombError):
                            context_sections.append(text_part("[图片不可读取]"))
                            continue
                        marker = add(PhotoMaterial(
                            original["source"], original["label"], digest, data_base64=original["data"],
                        ))
                        posted[digest] = marker
                        title = text_part(f"{original['label']} {marker}")
                        context_sections.extend([title, preview])
                        context_outline.extend([title, preview])
                    elif "image" in part:
                        context_sections.append(text_part("[图片]"))

            brief = {
                "当天拍摄用过的图库候选": {
                    role: [gallery_ids[asset_id] for asset_id in asset_ids if asset_id in gallery_ids]
                    for role, asset_ids in inputs.historical.items()
                },
                "必须使用": {role: gallery_ids[asset_id] for role, asset_id in inputs.fixed.items()},
                "排除类别": list(inputs.omitted),
            }
            heading = [text_part(render_prompt(
                prompts.planning_input, {"description", "style", "reference_brief"}, description=description,
                style=style, reference_brief=json.dumps(brief, ensure_ascii=False),
            ))]
            personality_parts = (
                [text_part(prompts.planning_personality_heading), text_part(personality)] if personality else []
            )
            personality_outline = (
                [text_part(prompts.planning_personality_heading), text_part("[MaiBot 人格设定]")] if personality else []
            )
            return (
                heading + personality_parts + context_sections + history_sections + gallery_sections,
                heading + personality_outline + context_outline + history_outline + gallery_sections,
            )

        contract = (
            "只选对本次画面有帮助的候选图。为每张选中的图填写候选编号、所控制的类别和具体可见特征。"
            "类别使用 person（人物身份）、outfit（服装）、scene（场景）、other（物品）。每类由一张图控制。"
            "图库图使用其标明的类别。当天成片、聊天图片和工具图片可承担多个类别；只控制视角、构图或光线时，类别留空。"
            "在 prompt 正文中按候选编号用 [[r1]] 这样的标记引用每张所选图片，并写明它要还原的可见特征。"
            "图号由程序根据附件顺序填写。"
            "将本次画面中可见、允许使用该类参考图但最终未选图的类别写入 backfill_allowed。"
            "服装填 outfit，场景填 scene，其余情况填空列表。"
            "返回以下 JSON 对象。\n"
            '{"prompt":"带图片引用标记的完整画面描述",'
            '"references":[{"id":"r1","roles":["outfit"],"usage":"参考用途"}],"backfill_allowed":[]}'
        )
        instructions = "\n\n".join((
            prompts.planning_system, prompts.planning_instructions,
            "\n".join(prompts.reference_usage[role] for role in ReferenceCategory if role in prompts.reference_usage),
            contract,
        ))
        with task_step("准备视觉策划输入", 上下文项数=len(items), 图库候选数=len(candidates), 当天成片数=len(history)):
            parts, outline = await image_work(prepare_input)
        messages = [{"role": "system", "content": instructions}, {"role": "user", "content": parts}]
        response = await self.llm.generate_text(
            messages, task_name=self.config.model_tasks.planning_task_name,
            max_tokens=self.config.model_tasks.max_tokens, temperature=self.config.model_tasks.temperature,
            trace_prompt=chat_prompt_outline([messages[0], {"role": "user", "content": outline}]),
        )
        with task_step("校验视觉策划") as step:
            plan = self._validate_plan(response, materials, inputs)
            step.update({"参考图": plan["attachments"], "补库类别": plan["backfill_allowed"]})
            originals = {
                pick["sha256"]: materials[pick["marker"]].data_base64
                for pick in plan["attachments"] if pick["source"] != "gallery"
            }
            return plan, originals

    @staticmethod
    def _validate_plan(
        response: dict[str, Any], materials: Mapping[str, PhotoMaterial], inputs: PhotoReferenceInputs,
    ) -> dict[str, Any]:
        plan = parse_json_response(response)
        prompt = plan.get("prompt")
        references = plan.get("references")
        backfill_allowed = plan.get("backfill_allowed")
        if not isinstance(prompt, str) or not prompt.strip() or not isinstance(references, list):
            raise LLMAdapterError("视觉策划需要返回完整提示词与参考图列表。")
        if any(material.asset and material.asset.id in prompt for material in materials.values()):
            raise LLMAdapterError("请在提示词中用候选编号标记引用图片。")
        if not isinstance(backfill_allowed, list) or any(role not in BACKFILL_CATEGORIES for role in backfill_allowed):
            raise LLMAdapterError("视觉策划需在 backfill_allowed 填写 outfit、scene 或空列表。")

        selected: dict[str, dict[str, Any]] = {}
        roles_used: set[str] = set()
        category_order = tuple(role.value for role in ReferenceCategory)
        for item in references:
            marker = item.get("id") if isinstance(item, dict) else None
            if not isinstance(marker, str) or marker not in materials or marker in selected:
                raise LLMAdapterError("每项参考图须使用一个实际候选的编号。")
            material = materials[marker]
            roles, usage = item.get("roles"), item.get("usage")
            if not isinstance(roles, list) or any(role not in category_order or role in inputs.omitted for role in roles):
                raise LLMAdapterError("参考图用途须使用本次可用的类别。")
            if material.asset and roles != [material.asset.category.value]:
                raise LLMAdapterError("图库参考图的类别须与候选说明一致。")
            if roles_used.intersection(roles) or len(set(roles)) != len(roles):
                raise LLMAdapterError("每个参考类别只能使用一张图片。")
            if not isinstance(usage, str) or not usage.strip():
                raise LLMAdapterError("参考图用途须写明需要还原的可见特征。")
            roles_used.update(roles)
            selected[marker] = {
                "marker": marker, "source": material.source, "label": material.label,
                "roles": roles, "usage": usage.strip(), "sha256": material.sha256,
                "asset_id": material.asset.id if material.asset else "", "photo_id": material.photo_id,
            }
        for role, asset_id in inputs.fixed.items():
            if not any(role in pick["roles"] and pick["asset_id"] == asset_id for pick in selected.values()):
                raise LLMAdapterError("策划须使用指定的图库参考图。")
        try:
            render_photo_prompt(prompt, dict.fromkeys(selected, 1))
        except PromptTemplateError as exc:
            raise LLMAdapterError(str(exc)) from exc
        order = {marker: index for index, marker in enumerate(materials)}
        attachments = sorted(selected.values(), key=lambda pick: (
            min((category_order.index(role) for role in pick["roles"]), default=len(category_order)),
            order[pick["marker"]],
        ))
        return {
            "prompt_template": prompt.strip(), "attachments": attachments,
            "backfill_allowed": [
                role for role in BACKFILL_CATEGORIES
                if role in backfill_allowed and role not in roles_used and role not in inputs.omitted
            ],
        }


def _similarity(left: list[float], right: list[float]) -> float:
    return math.fsum(a * b for a, b in zip(left, right, strict=True))
