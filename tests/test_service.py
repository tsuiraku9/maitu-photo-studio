from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import asyncio
import base64
import io
import json
import logging
from datetime import timedelta

import httpx
import pytest
from PIL import Image

from maitu_photo.config import PhotoPluginConfig
from maitu_photo.models import AssetStatus, ImageTask, ReferenceCategory, TaskReference, TaskStatus, utc_now
from maitu_photo.provider import GeneratedImage, OpenAICompatibleProvider
from maitu_photo.runtime import InvocationContext
from maitu_photo.service import PhotoStudioError, PhotoStudioService, TaskAccessError
from maitu_photo.webui_api import PhotoWebUI


def _png(colour: str) -> bytes:
    output = io.BytesIO()
    Image.new("RGB", (16, 12), colour).save(output, "PNG")
    return output.getvalue()


class _Provider:
    def __init__(self, outputs: list[bytes]) -> None:
        self.outputs = outputs
        self.calls: list[tuple[str, dict]] = []

    async def generate(self, prompt: str, **kwargs) -> GeneratedImage:
        self.calls.append((prompt, kwargs))
        output = self.outputs[min(len(self.calls) - 1, len(self.outputs) - 1)]
        return GeneratedImage(output, media_type="image/png")

    async def aclose(self) -> None:
        return None


class _BlockingProvider(_Provider):
    def __init__(self, output: bytes) -> None:
        super().__init__([output])
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def generate(self, prompt: str, **kwargs) -> GeneratedImage:
        self.started.set()
        await self.release.wait()
        return await super().generate(prompt, **kwargs)


class _Send:
    def __init__(self, image_success: bool = True) -> None:
        self.image_success = image_success
        self.images: list[tuple[str, str]] = []
        self.texts: list[tuple[str, str]] = []
        self.messages: list[tuple[list[dict], str, dict]] = []
        self.image_options: list[dict] = []

    async def image(self, data: str, stream_id: str, **kwargs):
        self.image_options.append(kwargs)
        self.images.append((data, stream_id))
        return {"sent": self.image_success, "message_id": "platform-message"}

    async def hybrid(self, segments: list[dict], stream_id: str, **kwargs):
        self.messages.append((segments, stream_id, kwargs))
        for segment in segments:
            if segment["type"] == "image":
                return await self.image(segment["content"], stream_id, **kwargs)
            if segment["type"] == "text":
                self.texts.append((segment["content"], stream_id))
        return {"sent": True, "message_id": "text-message"}

    async def text(self, text: str, stream_id: str, **kwargs):
        self.texts.append((text, stream_id))
        return True


class _LLM:
    def __init__(self, replies: list[dict] | None = None) -> None:
        self.replies = list(replies or [])
        self.calls: list[object] = []

    async def generate(self, prompt, **kwargs):
        del kwargs
        self.calls.append(prompt)
        reply = self.replies.pop(0)
        return {"success": True, "response": json.dumps(reply, ensure_ascii=False)}

    async def embed(self, *, texts, **kwargs):
        return {"success": True, "results": [{"model_name": "test-embedding", "embedding": [1, 0]} for _ in texts]}


class _ContextLog:
    def __init__(self, *, success: bool = True) -> None:
        self.success = success
        self.append_calls: list[dict] = []
        self.trigger_calls: list[dict] = []

    async def append(self, **kwargs):
        self.append_calls.append(kwargs)
        return {"success": self.success}

    async def trigger(self, **kwargs):
        self.trigger_calls.append(kwargs)
        return {"success": self.success}


class _Context:
    def __init__(
        self,
        llm_replies: list[dict] | None = None,
        *,
        image_success: bool = True,
    ) -> None:
        self.logger = logging.getLogger("test.maitu")
        self.send = _Send(image_success=image_success)
        self.llm = _LLM(llm_replies)
        context = _ContextLog()
        proactive = _ContextLog()
        self.maisaka = SimpleNamespace(context=context, proactive=proactive)
        self.message = _Messages()


class _Messages:
    def __init__(self):
        self.rows = []
        self.recent_calls = []
        self.detail_calls = []

    async def get_recent(self, stream_id, *, limit):
        self.recent_calls.append((stream_id, limit))
        return [
            {**row, "raw_message": [
                {key: value for key, value in part.items() if key != "binary_data_base64"}
                for part in row["raw_message"]
            ]}
            for row in self.rows
        ]

    async def get_by_id(self, message_id, *, stream_id, include_binary_data):
        self.detail_calls.append((message_id, stream_id, include_binary_data))
        return next((row for row in self.rows if row["message_id"] == message_id), None)


def _config() -> PhotoPluginConfig:
    config = PhotoPluginConfig()
    config.openai.base_url = "https://provider.example"
    config.openai.api_key = "test-secret"
    config.openai.generation_model = "image-model"
    config.tasks.poll_interval_seconds = 0.01
    return config


def _invocation(*, stream_id: str = "stream-1", group_id: str = "group-1") -> InvocationContext:
    return InvocationContext(
        stream_id=stream_id,
        scope_key=f"stream:{stream_id}",
        user_id="user-1",
        group_id=group_id,
        message_id="message-1",
        message={},
    )


def _photo_llm_replies(prompt: str = "一张生活照", *, backfill_allowed: tuple[str, ...] = ()) -> list[dict]:
    return [{"prompt": prompt, "references": [], "source_use": "", "backfill_allowed": list(backfill_allowed)}]


async def _submit_photo(service, invocation, *, description):
    return await service.submit_photo(invocation, description=description)


def test_task_lookup_rejects_same_group_on_another_canonical_stream(tmp_path: Path) -> None:
    service = PhotoStudioService(_Context([]), _config(), tmp_path)
    first = _invocation(stream_id="qq-stream", group_id="same-group")
    second = _invocation(stream_id="discord-stream", group_id="same-group")
    task = service.storage.create_task(ImageTask(kind="scene_photo", scope_key=first.scope_key))

    assert service.get_task_for(first, task.id) == task
    with pytest.raises(TaskAccessError, match="其他聊天"):
        service.get_task_for(second, task.id)

    asyncio.run(service.close())


@pytest.mark.asyncio
async def test_status_tool_defaults_to_latest_photo_when_a_backfill_job_is_newer(tmp_path: Path) -> None:
    service = PhotoStudioService(_Context(), _config(), tmp_path)
    invocation = _invocation()
    try:
        photo = service.storage.create_task(ImageTask(kind="photo", scope_key=invocation.scope_key))
        backfill = service.storage.create_task(ImageTask(
            kind="reference_extract", scope_key=invocation.scope_key, parent_task_id=photo.id,
        ))

        assert service.task_result(invocation)["task_id"] == photo.id
        assert service.task_result(invocation, backfill.id)["task_id"] == backfill.id
        assert service.task_result(invocation, is_admin=True)["task_id"] == backfill.id
    finally:
        await service.close()


def test_group_photo_is_sent_without_a_quote_and_hands_chat_to_planner(tmp_path: Path) -> None:
    async def scenario() -> None:
        ctx = _Context([{**_photo_llm_replies("desk")[0], "caption": "刚冲好的。"}])
        service = PhotoStudioService(ctx, _config(), tmp_path)
        provider = _Provider([_png("red")])
        service._provider = provider  # type: ignore[assignment]
        await service.start()
        task = await _submit_photo(service, _invocation(), description="桌上的咖啡特写")
        assert await service.tasks.drain(timeout=3)

        saved = service.storage.get_task(task.id)
        assert saved is not None
        assert saved.kind == "photo"
        assert saved.status == TaskStatus.SENT
        assert saved.result_path is not None and saved.result_path.is_file()
        assert saved.planner_notified_at is not None
        assert saved.result_metadata["planning_completed"] is True
        assert "caption" not in saved.result_metadata
        assert not (service.payloads.root / f"{task.id}.json").exists()
        assert len(ctx.send.images) == 1
        appended, = ctx.maisaka.context.append_calls
        triggered, = ctx.maisaka.proactive.trigger_calls
        assert appended["stream_id"] == triggered["stream_id"] == "stream-1"
        assert appended["message_id"] == f"maitu:{task.id}:sent"
        assert "成片已发送" in appended["visible_text"]
        assert triggered["reason"] == "maitu_image_sent"
        assert ctx.send.images[0][1] == "stream-1"
        assert ctx.send.image_options == [{"sync_to_maisaka_history": True, "return_details": True}]
        assert not ctx.send.messages and not ctx.send.texts
        steps = service.storage.task_step_headers(task.id)
        assert steps[0]["title"] == "接收拍摄意图"
        assert [step["title"] for step in steps[-3:]] == [
            "发送聊天照片", "追加 Planner 上下文", "请求 Planner 继续对话",
        ]
        body, _ = service.storage.task_step_content(task.id, steps[-1]["id"], "input", 0)
        assert json.loads(body)["提示词"] == triggered["intent"]
        generation = next(step for step in steps if step["title"] == "生成照片")
        body, _ = service.storage.task_step_content(task.id, generation["id"], "input", 0)
        assert json.loads(body)["提示词"] == "desk"
        assert provider.calls[0][1].get("images") in (None, [])
        assert "test-secret" not in json.dumps(saved.result_metadata)
        await service.close()

    asyncio.run(scenario())


def test_generation_defaults_are_forwarded(tmp_path: Path) -> None:
    async def scenario() -> None:
        config = _config()
        config.openai.generation_size = "1536x1024"
        config.openai.generation_quality = "xhigh"
        config.openai.generation_output_format = "jpeg"
        config.openai.generation_moderation = "auto"
        config.openai.generation_extra_params = {"background": "opaque", "metadata": {"source": "test"}}
        ctx = _Context(_photo_llm_replies("first") + _photo_llm_replies("second"))
        service = PhotoStudioService(ctx, config, tmp_path)
        provider = _Provider([_png("red"), _png("blue")])
        service._provider = provider  # type: ignore[assignment]
        await service.start()

        await _submit_photo(service, _invocation(), description="default size")
        assert await service.tasks.drain(timeout=3)

        assert provider.calls[0][1]["size"] == "1536x1024"
        for _, kwargs in provider.calls:
            assert kwargs["quality"] == "xhigh"
            assert kwargs["output_format"] == "jpeg"
            assert kwargs["moderation"] == "auto"
            assert kwargs["extra"] == {"background": "opaque", "metadata": {"source": "test"}}
        await service.close()

    asyncio.run(scenario())


def test_prepared_reference_import_does_not_require_openai_provider(tmp_path: Path) -> None:
    async def scenario() -> None:
        config = PhotoPluginConfig()
        ctx = _Context(
            [
                {
                    "type": "dress",
                    "wearing_scenes": ["home"],
                    "seasons": ["summer"],
                    "styles": ["casual"],
                    "confidence": 1.0,
                }
            ]
        )
        service = PhotoStudioService(ctx, config, tmp_path)

        reference_service = service._reference_service(require_provider=False)
        asset = await reference_service.import_reference(
            ReferenceCategory.OUTFIT,
            _png("green"),
            name="prepared outfit",
        )

        assert service._provider is None
        assert asset.status.value == "active"
        assert asset.reference_path.stat().st_size <= config.references.max_kb * 1024
        await service.close()

    asyncio.run(scenario())


def test_photo_share_uses_only_the_photo_when_planner_notifications_disabled(tmp_path: Path) -> None:
    async def scenario() -> None:
        ctx = _Context(_photo_llm_replies("window"))
        config = _config()
        config.output.notify_planner = False
        service = PhotoStudioService(ctx, config, tmp_path)
        service._provider = _Provider([_png("red")])  # type: ignore[assignment]
        await service.start()
        invocation = InvocationContext("stream-1", "stream:stream-1", "", None, "", {})
        task = await _submit_photo(service, invocation, description="窗边空镜")
        assert await service.tasks.drain(timeout=3)
        assert service.storage.get_task(task.id).status == TaskStatus.SENT
        assert len(ctx.send.images) == 1
        assert ctx.send.image_options == [{"sync_to_maisaka_history": True, "return_details": True}]
        assert not ctx.send.messages and not ctx.send.texts
        assert ctx.maisaka.context.append_calls == ctx.maisaka.proactive.trigger_calls == []
        await service.close()

    asyncio.run(scenario())


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled_at_submission", [False, True])
async def test_photo_context_switch_excludes_chat_from_planning(tmp_path, enabled_at_submission):
    config = _config()
    config.studio.include_planner_context = enabled_at_submission
    ctx = _Context()
    service = PhotoStudioService(ctx, config, tmp_path)
    provider = _Provider([_png("red")])
    service._provider = provider
    invocation = _invocation()
    source_path = tmp_path / "source.png"
    source_path.write_bytes(_png("blue"))
    reference_path = tmp_path / "outfit.png"
    reference_path.write_bytes(_png("green"))
    try:
        source = service.storage.create_task(ImageTask(
            kind="photo", scope_key=invocation.scope_key, stream_id=invocation.stream_id,
            result_path=source_path, status=TaskStatus.SENT, sent_at=utc_now(),
            result_metadata={"platform_message_id": "source-photo"},
        ))
        outfit = service.gallery.add_reference(
            category="outfit", name="夹克", source_path=reference_path, reference_path=reference_path,
        )
        service.storage.record_task_reference(TaskReference(source.id, "outfit", outfit.id))
        ctx.llm.replies = [{
            "prompt": "穿着 [[r1]] 的夹克，保持 [[r2]] 的构图在窗边拍。",
            "references": [
                {"id": "r1", "roles": ["outfit"], "usage": "夹克版型"},
                {"id": "r2", "roles": [], "usage": "沿用构图"},
            ], "backfill_allowed": [],
        }]
        ctx.message.rows.append({
            "session_id": invocation.stream_id, "message_id": "incoming", "timestamp": utc_now().timestamp(),
            "raw_message": [{"type": "text", "data": "仅供聊天的正文"},
                            {"type": "image", "binary_data_base64": base64.b64encode(_png("yellow")).decode()}],
        })
        task = await service.submit_photo(invocation, description="窗边光影")
        assert bool(service.payloads.get(task.id)["items"]) == enabled_at_submission
        config.studio.include_planner_context = False
        await service._handle_task(service.storage.claim_next_task())

        complete = service.storage.get_task(task.id)
        assert complete.status == TaskStatus.SENT, complete.error_message
        prompt, = ctx.llm.calls
        assert "仅供聊天的正文" not in str(prompt)
        assert config.prompts.planning_context_heading not in str(prompt)
        assert sum(part["type"] == "image_url" for part in prompt[1]["content"]) == 2
        assert provider.calls[0][0] == "穿着 图 1 的夹克，保持 图 2 的构图在窗边拍。"
        assert provider.calls[0][1]["images"] == [reference_path.read_bytes(), source_path.read_bytes()]
        read_step = next(step for step in service.storage.task_step_headers(task.id) if step["title"] == "读取生图参考图")
        body, _ = service.storage.task_step_content(task.id, read_step["id"], "output", 0)
        gallery, history = json.loads(body)["用图"]
        assert gallery["number"] == 1 and gallery["asset_id"] == outfit.id
        assert history["number"] == 2 and history["photo_id"] == source.id
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_chat_message_and_image_reach_visual_planning(tmp_path: Path) -> None:
    ctx = _Context([{
        "prompt": "在窗边拍下 [[r1]] 中的摆件。",
        "references": [{"id": "r1", "roles": ["other"], "usage": "摆件外观"}],
        "backfill_allowed": [],
    }])
    service = PhotoStudioService(ctx, _config(), tmp_path)
    provider = _Provider([_png("red")])
    service._provider = provider
    invocation = _invocation()
    picture = _png("yellow")
    chat_text = "窗边有一件黄色摆件。"
    ctx.message.rows.append({
        "session_id": invocation.stream_id,
        "message_id": "incoming",
        "timestamp": utc_now().timestamp(),
        "raw_message": [
            {"type": "text", "data": chat_text},
            {"type": "image", "binary_data_base64": base64.b64encode(picture).decode("ascii")},
        ],
    })
    try:
        task = await service.submit_photo(invocation, description="拍一张窗边的照片")
        assert ctx.message.recent_calls == [(invocation.stream_id, 100)]
        assert ctx.message.detail_calls == [("incoming", invocation.stream_id, True)]
        step = next(s for s in service.storage.task_step_headers(task.id) if s["title"] == "接收拍摄意图")
        body, _ = service.storage.task_step_content(task.id, step["id"], "input", 0)
        received = json.loads(body)
        assert received["聊天消息接口"] == "已读取"
        assert received["聊天消息数"] == received["上下文图片数"] == 1

        await service._handle_task(service.storage.claim_next_task())

        complete = service.storage.get_task(task.id)
        assert complete.status == TaskStatus.SENT, complete.error_message
        prompt, = ctx.llm.calls
        parts = prompt[1]["content"]
        assert any(part.get("text") == chat_text for part in parts)
        assert sum(part["type"] == "image_url" for part in parts) == 1
        assert provider.calls[0][0] == "在窗边拍下 图 1 中的摆件。"
        assert provider.calls[0][1]["images"] == [picture]
    finally:
        await service.close()


def test_recovery_does_not_resend_already_delivered_result(tmp_path: Path) -> None:
    async def scenario() -> None:
        ctx = _Context()
        service = PhotoStudioService(ctx, _config(), tmp_path)
        result_path = tmp_path / "already-sent.png"
        result_path.write_bytes(_png("red"))
        task = ImageTask(
            kind="scene_photo",
            scope_key="group:group-1",
            stream_id="stream-1",
            group_id="group-1",
            status=TaskStatus.GENERATED,
            result_path=result_path,
            result_metadata={"image_sent": True, "media_type": "image/png"},
        )
        service.storage.create_task(task)

        await service.start()
        assert await service.tasks.drain(timeout=3)

        recovered = service.storage.get_task(task.id)
        assert recovered is not None
        assert recovered.status == TaskStatus.SENT
        assert recovered.planner_notified_at is not None
        assert ctx.send.images == []
        await service._deliver(recovered)
        assert len(ctx.maisaka.context.append_calls) == len(ctx.maisaka.proactive.trigger_calls) == 1
        await service.close()

    asyncio.run(scenario())


def _add_reference(
    service: PhotoStudioService,
    tmp_path: Path,
    category: ReferenceCategory,
    data: bytes,
    tags: dict,
) -> str:
    source = tmp_path / f"{category.value}-source.png"
    reference = tmp_path / f"{category.value}-reference.png"
    source.write_bytes(data)
    reference.write_bytes(data)
    asset = service.gallery.add_reference(
        category=category,
        name=category.value,
        source_path=source,
        reference_path=reference,
        tags=tags,
    )
    return asset.id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("description", "uses", "prompt", "expected_prompt"),
    [
        pytest.param(
            "拍窗景，保留上次外套的袖口，手在边缘推窗。",
            {"scene": "窗户和陈设", "outfit": "袖口的颜色、面料和形状"},
            "以 [[scene]] 的窗和陈设为主体，画面边缘露出手和 [[outfit]] 的袖口。",
            "以 图 2 的窗和陈设为主体，画面边缘露出手和 图 1 的袖口。",
            id="outfit-detail-at-frame-edge",
        ),
        pytest.param(
            "换个角度拍上次的窗景，取景只包含窗户和陈设。",
            {"scene": "窗户和陈设"},
            "以 [[scene]] 的窗和陈设为画面主体。",
            "以 图 1 的窗和陈设为画面主体。",
            id="scene-only",
        ),
        pytest.param(
            "把上次戴的手表拍得近一点，画面里只看到表和腕部。",
            {"other": "表盘刻度与表带纹理"},
            "贴近腕部拍摄 [[other]] 的表盘刻度与表带纹理。",
            "贴近腕部拍摄 图 1 的表盘刻度与表带纹理。",
            id="accessory-close-up",
        ),
        pytest.param(
            "接着拍一个眼神特写，取景只到眼睛和眉毛。",
            {"person": "眉眼轮廓和瞳色"},
            "用 [[person]] 还原眉眼轮廓和瞳色，近距离拍摄眼神。",
            "用 图 1 还原眉眼轮廓和瞳色，近距离拍摄眼神。",
            id="identity-detail",
        ),
    ],
)
async def test_visual_plan_selects_references_for_the_visible_elements(
    tmp_path: Path, description: str, uses: dict[str, str], prompt: str, expected_prompt: str,
) -> None:
    config = _config()
    config.studio.auto_backfill_outfit = True
    config.studio.auto_backfill_scene = True
    ctx = _Context()
    service = PhotoStudioService(ctx, config, tmp_path)
    provider = _Provider([_png("red")])
    service._provider = provider
    invocation = _invocation()
    try:
        images = {
            ReferenceCategory.PERSON: _png("yellow"),
            ReferenceCategory.OUTFIT: _png("blue"),
            ReferenceCategory.SCENE: _png("green"),
            ReferenceCategory.OTHER: _png("purple"),
        }
        asset_ids = {
            role: _add_reference(service, tmp_path, role, image, {"privacy_eligible": True} if role == "scene" else {})
            for role, image in images.items()
        }
        source_path = tmp_path / "source.png"
        source_path.write_bytes(_png("black"))
        source = service.storage.create_task(ImageTask(
            kind="photo", scope_key=invocation.scope_key, stream_id=invocation.stream_id,
            status=TaskStatus.SENT, sent_at=utc_now(), result_path=source_path,
            result_metadata={"platform_message_id": "previous-photo"},
        ))
        for role, asset_id in asset_ids.items():
            service.storage.record_task_reference(TaskReference(source.id, role, asset_id))

        markers = {role: f"r{idx}" for idx, role in enumerate(ReferenceCategory, 1)}
        references = [{"id": markers[role], "roles": [role], "usage": usage} for role, usage in uses.items()]
        for role, marker in markers.items():
            prompt = prompt.replace(f"[[{role}]]", f"[[{marker}]]")
        ctx.llm.replies = [{"prompt": prompt, "references": references, "backfill_allowed": []}]
        task = await service.submit_photo(invocation, description=description)
        await service._handle_task(service.storage.claim_next_task())

        complete = service.storage.get_task(task.id)
        assert complete.status == TaskStatus.SENT, complete.error_message
        planning, = ctx.llm.calls
        assert sum(part["type"] == "image_url" for part in planning[1]["content"]) == 5
        recorded = service.storage.list_task_references(task.id)
        assert {ref.role: (ref.asset_id, ref.selection_source, ref.selection_metadata["usage"]) for ref in recorded} == {
            role: (asset_ids[role], "gallery", usage) for role, usage in uses.items()
        }
        (sent_prompt, generation), = provider.calls
        assert generation["images"] == [image for role, image in images.items() if role in uses]
        assert sent_prompt == expected_prompt
        assert not service.storage.list_tasks(parent_task_id=task.id)
        assert not ctx.send.texts
    finally:
        await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["images_api", "images_json", "chat_completions"])
async def test_numbered_photo_prompt_matches_uploaded_images(tmp_path: Path, mode: str) -> None:
    config = _config()
    config.openai.generation_mode = mode
    ctx = _Context()
    service = PhotoStudioService(ctx, config, tmp_path)
    person_image, outfit_image, result = _png("blue"), _png("green"), _png("red")
    expected_prompt = "让图 1中的人穿上图 2的衣服，在公园长椅上自拍。"
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        encoded = base64.b64encode(result).decode()
        if mode == "chat_completions":
            data_url = f"data:image/png;base64,{encoded}"
            return httpx.Response(200, json={"choices": [{"message": {"content": f"![成片]({data_url})"}}]})
        return httpx.Response(200, json={"data": [{"b64_json": encoded}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        service._provider = OpenAICompatibleProvider(
            config.openai.base_url, config.openai.api_key,
            generation_model=config.openai.generation_model, client=client,
        )
        try:
            person = _add_reference(service, tmp_path, ReferenceCategory.PERSON, person_image, {})
            outfit = _add_reference(service, tmp_path, ReferenceCategory.OUTFIT, outfit_image, {})
            ctx.llm.replies.append({
                "prompt": "让[[r1]]中的人穿上[[r2]]的衣服，在公园长椅上自拍。",
                "references": [{"id": "r2", "roles": ["outfit"], "usage": "穿搭"},
                               {"id": "r1", "roles": ["person"], "usage": "人物"}],
                "backfill_allowed": [],
            })
            task = await _submit_photo(service, _invocation(), description="在公园自拍")
            await service._handle_task(service.storage.claim_next_task())

            saved = service.storage.get_task(task.id)
            assert saved.status == TaskStatus.SENT, saved.error_message
            assert len(ctx.llm.calls) == 1
            request, = requests
            if mode == "images_api":
                body = request.content
                assert request.url.path.endswith("/images/edits")
                assert expected_prompt.encode() in body
                assert body.index(b"reference-1.png") < body.index(person_image)
                assert body.index(person_image) < body.index(b"reference-2.png") < body.index(outfit_image)
            else:
                payload = json.loads(request.content)
                if mode == "images_json":
                    assert request.url.path.endswith("/images/edits")
                    assert payload["prompt"] == expected_prompt
                    urls = [image["url"] for image in payload["images"]]
                else:
                    assert request.url.path.endswith("/chat/completions")
                    text, *images = payload["messages"][0]["content"]
                    assert text["text"] == expected_prompt
                    urls = [image["image_url"]["url"] for image in images]
                assert [base64.b64decode(url.split(",", 1)[1]) for url in urls] == [person_image, outfit_image]
            assert person.encode() not in request.content and outfit.encode() not in request.content
        finally:
            await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("prompt", "error"), [
    ("穿 [[r1]] 的衣服，走进 [[r2]] 的房间。", "图片引用 [[r2]] 需要对应的参考图"),
    ("穿 [[r1] 的衣服。", "须使用完整的 [[候选编号]] 标记"),
    ("穿着那件外套。", "用 [[r1]] 引用对应图片"),
    ("穿 [[r1]] 的衣服，沿用图<候选ID>的细节。", "在提示词中用候选编号标记引用图片"),
])
async def test_invalid_photo_image_reference_stops_before_generation(tmp_path: Path, prompt: str, error: str) -> None:
    ctx = _Context()
    service = PhotoStudioService(ctx, _config(), tmp_path)
    provider = _Provider([_png("blue")])
    service._provider = provider  # type: ignore[assignment]
    try:
        outfit = _add_reference(service, tmp_path, ReferenceCategory.OUTFIT, _png("green"), {})
        ctx.llm.replies.append({
            "prompt": prompt.replace("<候选ID>", outfit),
            "references": [{"id": "r1", "roles": ["outfit"], "usage": "穿搭"}],
            "backfill_allowed": [],
        })
        task = await _submit_photo(service, _invocation(), description="试拍")
        await service._handle_task(service.storage.claim_next_task())

        saved = service.storage.get_task(task.id)
        assert saved.status == TaskStatus.FAILED
        assert error in saved.error_message
        assert not saved.paid_request_started and provider.calls == []
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_resumed_numbered_plan_uses_first_slot_for_scene(tmp_path: Path) -> None:
    ctx = _Context()
    service = PhotoStudioService(ctx, _config(), tmp_path)
    provider = _Provider([_png("blue")])
    service._provider = provider  # type: ignore[assignment]
    try:
        scene_image = _png("brown")
        scene_id = _add_reference(service, tmp_path, ReferenceCategory.SCENE, scene_image, {"privacy_eligible": True})
        scene = service.gallery.require(scene_id)
        task = await _submit_photo(service, _invocation(), description="拍一张客厅空镜")
        payload = service.payloads.get(task.id)
        del payload["items"]
        payload["plan"] = {
            "prompt_template": "沿用 [[scene]] 的客厅陈设，改用晨间光线。",
            "references": {"scene": {"id": scene.id, "sha256": scene.sha256, "usage": "客厅陈设"}},
            "source_use": "",
            "backfill_allowed": [],
        }
        service.payloads.put(task.id, payload)
        await service._handle_task(service.storage.claim_next_task())

        saved = service.storage.get_task(task.id)
        assert saved.status == TaskStatus.SENT, saved.error_message
        assert ctx.llm.calls == []
        prompt, options = provider.calls[0]
        assert prompt == "沿用 图 1 的客厅陈设，改用晨间光线。"
        assert options["images"] == [scene_image]
    finally:
        await service.close()


def test_cancelling_running_generation_prevents_delivery(tmp_path: Path) -> None:
    async def scenario() -> None:
        ctx = _Context(_photo_llm_replies("empty-room"))
        service = PhotoStudioService(ctx, _config(), tmp_path)
        provider = _BlockingProvider(_png("red"))
        service._provider = provider  # type: ignore[assignment]
        await service.start()
        task = await _submit_photo(service, _invocation(), description="portrait empty room")
        await asyncio.wait_for(provider.started.wait(), timeout=3)

        service.cancel_task(task.id)
        provider.release.set()
        assert await service.tasks.drain(timeout=3)

        saved = service.storage.get_task(task.id)
        assert saved is not None
        assert saved.status == TaskStatus.CANCELLED
        assert saved.result_path is None
        assert ctx.send.images == []
        await service.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("explicit_request", [True, False])
def test_delivery_failure_keeps_result_and_notifies_planner(
    tmp_path: Path, explicit_request: bool,
) -> None:
    async def scenario() -> None:
        ctx = _Context(_photo_llm_replies("empty-room"), image_success=False)
        service = PhotoStudioService(ctx, _config(), tmp_path)
        service._provider = _Provider([_png("red")])  # type: ignore[assignment]
        await service.start()
        invocation = _invocation() if explicit_request else InvocationContext(
            "stream-1", "stream:stream-1", "", "group-1", "", {},
        )
        task = await _submit_photo(service, invocation, description="portrait empty room")
        assert await service.tasks.drain(timeout=3)
        failed = service.storage.get_task(task.id)
        assert failed is not None
        assert failed.status == TaskStatus.FAILED
        assert failed.result_path is not None and failed.result_path.is_file()
        assert ctx.send.texts == []
        triggered, = ctx.maisaka.proactive.trigger_calls
        assert len(ctx.maisaka.context.append_calls) == 1
        assert triggered["reason"] == "maitu_image_failed"
        assert "成片未能发送" in triggered["intent"]
        assert failed.result_metadata["failure_planner_notified_at"]
        steps = service.storage.task_step_headers(task.id)
        assert next(step for step in steps if step["title"] == "发送聊天照片")["status"] == "failed"
        await service.close()

    asyncio.run(scenario())


@pytest.mark.asyncio
async def test_planner_rejection_preserves_sent_photo_and_records_the_failed_step(tmp_path: Path) -> None:
    ctx = _Context(_photo_llm_replies())
    ctx.maisaka.proactive.success = False
    service = PhotoStudioService(ctx, _config(), tmp_path)
    service._provider = _Provider([_png("red")])  # type: ignore[assignment]
    try:
        task = await _submit_photo(service, _invocation(), description="桌上的咖啡")
        await service._handle_task(service.storage.claim_next_task())
        saved = service.storage.get_task(task.id)
        assert saved.status == TaskStatus.SENT
        assert saved.result_metadata["platform_message_id"] == "platform-message"
        assert saved.planner_notified_at is None and saved.result_metadata["notification_error"]
        step = service.storage.task_step_headers(task.id)[-1]
        assert step["title"] == "请求 Planner 继续对话" and step["status"] == "failed"
        assert len(ctx.send.images) == 1 and ctx.send.texts == []
    finally:
        await service.close()


def test_delivery_failure_does_not_enqueue_automatic_backfill(tmp_path: Path) -> None:
    async def scenario() -> None:
        config = _config()
        config.studio.auto_backfill_outfit = True
        ctx = _Context(_photo_llm_replies("在街边的生活照", backfill_allowed=("outfit",)), image_success=False)
        service = PhotoStudioService(ctx, config, tmp_path)
        provider = _Provider([_png("red"), _png("green")])
        service._provider = provider  # type: ignore[assignment]
        await service.start()

        task = await _submit_photo(service, _invocation(), description="在街边拍一张自然照片")
        assert await service.tasks.drain(timeout=3)

        saved = service.storage.get_task(task.id)
        assert saved is not None and saved.status == TaskStatus.FAILED
        assert service.storage.list_tasks(parent_task_id=task.id) == []
        assert len(provider.calls) == 1
        assert len(ctx.llm.calls) == 1
        await service.close()

    asyncio.run(scenario())


_BACKFILL_OUTFIT = {"name": "蓝色针织开衫", "location": "人物上身", "appearance": "蓝色针织、V 领与四粒白扣"}
_BACKFILL_SCENE = {"name": "临窗客厅", "location": "画面背景", "appearance": "左侧窗、浅灰沙发与木质地板"}
_BACKFILL_OUTFIT_TAGS = {
    "type": "开衫", "wearing_scenes": ["室内"], "seasons": ["春季"], "styles": ["日常"], "confidence": 0.95,
}
_BACKFILL_SCENE_TAGS = {
    "room_type": "客厅", "privacy_eligible": True, "scene_signature": "窗在沙发左侧", "confidence": 0.95,
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("selected", "allowed", "eligible"),
    [
        (["outfit"], ["scene"], "scene"),
        (["scene"], ["outfit"], "outfit"),
        (["outfit", "scene"], ["outfit", "scene"], None),
        (["outfit"], [], None),
    ],
    ids=["unused-scene", "unused-outfit", "both-selected", "scene-ineligible"],
)
async def test_backfill_only_inspects_allowed_unselected_categories(
    tmp_path: Path, selected: list[str], allowed: list[str], eligible: str | None,
) -> None:
    config = _config()
    config.studio.auto_backfill_outfit = True
    config.studio.auto_backfill_scene = True
    config.studio.reference_search_mode = "tags"
    ctx = _Context()
    service = PhotoStudioService(ctx, config, tmp_path)
    provider = _Provider([_png("blue")])
    service._provider = provider  # type: ignore[assignment]
    try:
        candidates = {
            "outfit": _add_reference(service, tmp_path, ReferenceCategory.OUTFIT, _png("green"), _BACKFILL_OUTFIT_TAGS),
            "scene": _add_reference(service, tmp_path, ReferenceCategory.SCENE, _png("brown"), _BACKFILL_SCENE_TAGS),
        }
        identifiers = {"outfit": "r1", "scene": "r2"}
        markers = "、".join(f"[[{identifiers[category]}]]" for category in selected)
        ctx.llm.replies.append({
            "prompt": f"沿用 {markers} 拍一张家里的生活照。",
            "references": [{"id": identifiers[category], "roles": [category], "usage": "沿用素材"} for category in selected],
            "source_use": "", "backfill_allowed": allowed,
        })
        if eligible is not None:
            targets = {"outfit": _BACKFILL_OUTFIT, "scene": _BACKFILL_SCENE}
            ctx.llm.replies.append({eligible: {"reason": "特征清楚。", "target": targets[eligible]}})

        task = await _submit_photo(service, _invocation(), description="穿着开衫在客厅拍照")
        await service._handle_task(service.storage.claim_next_task())

        saved = service.storage.get_task(task.id)
        assert saved.status == TaskStatus.SENT, saved.error_message
        assert set(saved.result_metadata["references"]) == set(selected)
        image_mentions = "、".join(f"图 {number}" for number in range(1, len(selected) + 1))
        assert provider.calls[0][0] == f"沿用 {image_mentions} 拍一张家里的生活照。"
        planning, *inspections = ctx.llm.calls
        assert saved.result_metadata["backfill_allowed"] == ([eligible] if eligible else [])
        assert sum(part["type"] == "image_url" for part in planning[1]["content"]) == len(candidates)
        children = service.storage.list_tasks(parent_task_id=task.id)
        if eligible is None:
            assert inspections == children == []
        else:
            inspection, = inspections
            assert set(json.loads(inspection[0]["content"].splitlines()[-1])) == {eligible}
            child, = children
            assert child.status == TaskStatus.QUEUED
            assert child.request["category"] == eligible
    finally:
        await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("category", "target", "tags"), [
    ("outfit", _BACKFILL_OUTFIT, _BACKFILL_OUTFIT_TAGS),
    ("scene", _BACKFILL_SCENE, _BACKFILL_SCENE_TAGS),
])
async def test_backfill_reads_the_delivered_photo_and_preserves_target_in_extraction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, category: str, target: dict, tags: dict,
) -> None:
    config = _config()
    setattr(config.studio, f"auto_backfill_{category}", True)
    ctx = _Context([
        *_photo_llm_replies(backfill_allowed=(category,)), {category: {"reason": "轮廓和材质可辨认。", "target": target}},
        {"outcome": "match", "reason": "特征一致。"}, tags,
    ])
    ctx.paths = SimpleNamespace(runtime_dir=tmp_path / "runtime")
    original_generate = ctx.llm.generate

    async def check_delivery_order(prompt, **kwargs):
        if ctx.llm.calls:
            assert len(ctx.send.images) == 1
        return await original_generate(prompt, **kwargs)

    monkeypatch.setattr(ctx.llm, "generate", check_delivery_order)
    service = PhotoStudioService(ctx, config, tmp_path)
    provider = _Provider([_png("blue"), _png("green")])
    service._provider = provider  # type: ignore[assignment]
    try:
        task = await _submit_photo(service, _invocation(), description="家里的生活照")
        await service._handle_task(service.storage.claim_next_task())
        child, = service.storage.list_tasks(parent_task_id=task.id)
        inspection = ctx.llm.calls[1]
        assert set(json.loads(inspection[0]["content"].splitlines()[-1])) == {category}
        assert inspection[1]["content"][0]["type"] == "image_url"
        parent_details = await PhotoWebUI(service, ctx).task_query("detail", {"task_id": task.id})
        assert parent_details["task"]["backfill_task_ids"] == [child.id]
        await service._handle_task(service.storage.claim_next_task())
        saved = service.storage.get_task(child.id)
        assert saved.status == TaskStatus.SENT and saved.request["delivery"] == "none"
        asset, = service.gallery.list_assets()
        assert asset.name == target["name"] and asset.category == category
        assert all(value in provider.calls[1][0] for value in target.values())
        assert len(provider.calls) == 2 and provider.calls[1][1]["extraction"] is True
        step_titles = {step["title"] for step in service.storage.task_step_headers(child.id)}
        assert {"比对图库中的同类素材", "生成参考板", "核验参考图与成片一致性", "登记图库素材"} <= step_titles
        assert len(ctx.send.images) == 1 and ctx.send.texts == []
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_backfill_matches_visual_duplicate_among_disabled_assets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config()
    config.studio.auto_backfill_outfit = True
    config.studio.candidates_per_category = 1
    ctx = _Context([
        *_photo_llm_replies(backfill_allowed=("outfit",)),
        {"outfit": {"reason": "颜色与结构清楚。", "target": _BACKFILL_OUTFIT}},
    ])
    service = PhotoStudioService(ctx, config, tmp_path)
    provider = _Provider([_png("blue")])
    service._provider = provider  # type: ignore[assignment]
    try:
        existing_id = _add_reference(service, tmp_path, ReferenceCategory.OUTFIT, _png("black"), _BACKFILL_OUTFIT_TAGS)
        alternative_path = tmp_path / "other-outfit.png"
        alternative_path.write_bytes(_png("yellow"))
        alternative = service.gallery.add_reference(
            category=ReferenceCategory.OUTFIT, name="黄色风衣", source_path=alternative_path,
            reference_path=alternative_path, tags={**_BACKFILL_OUTFIT_TAGS, "type": "风衣"},
        )
        service.gallery.disable(existing_id)
        service.gallery.disable(alternative.id)

        async def embed(*, texts, **_kwargs):
            return {"success": True, "results": [
                {"embedding": [0, 1] if "风衣" in text else [1, 0], "model_name": "test-embedding"}
                for text in texts
            ]}

        monkeypatch.setattr(ctx.llm, "embed", embed, raising=False)
        ctx.llm.replies.append({"outcome": "duplicate", "reason": "同一款白扣开衫。", "reference_id": existing_id})
        task = await _submit_photo(service, _invocation(), description="穿着开衫")
        await service._handle_task(service.storage.claim_next_task())
        await service._handle_task(service.storage.claim_next_task())
        child, = service.storage.list_tasks(parent_task_id=task.id)
        assert child.status == TaskStatus.SENT and child.result_metadata["duplicate"] is True
        assert child.result_metadata["asset_id"] == existing_id
        assert len(provider.calls) == 1
        assert sum(part["type"] == "image_url" for part in ctx.llm.calls[2][1]["content"]) == 2
        assert len(service.storage.reference_vectors("test-embedding")) == 2
        assert service.gallery.require(existing_id).status == AssetStatus.DISABLED
    finally:
        await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["mismatch", "unclear"])
async def test_backfill_rejects_extractions_without_a_visual_match(tmp_path: Path, outcome: str) -> None:
    config = _config()
    config.studio.auto_backfill_outfit = True
    ctx = _Context([
        *_photo_llm_replies(backfill_allowed=("outfit",)), {"outfit": {"reason": "衣着清楚。", "target": _BACKFILL_OUTFIT}},
        {"outcome": outcome, "reason": "参考板采用了不同的纽扣。"},
    ])
    service = PhotoStudioService(ctx, config, tmp_path)
    service._provider = _Provider([_png("blue"), _png("green")])  # type: ignore[assignment]
    try:
        task = await _submit_photo(service, _invocation(), description="穿针织外套")
        await service._handle_task(service.storage.claim_next_task())
        await service._handle_task(service.storage.claim_next_task())
        child, = service.storage.list_tasks(parent_task_id=task.id)
        assert child.status == TaskStatus.FAILED and "一致性核验" in child.error_message
        assert service.storage.get_task(task.id).status == TaskStatus.SENT
        assert service.gallery.list_assets() == []
        assert ctx.send.texts == []
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_backfill_skips_a_category_with_no_visible_target(tmp_path: Path) -> None:
    config = _config()
    config.studio.auto_backfill_scene = True
    ctx = _Context([
        *_photo_llm_replies(backfill_allowed=("scene",)), {"scene": {"reason": "背景虚化。", "target": None}},
    ])
    service = PhotoStudioService(ctx, config, tmp_path)
    service._provider = _Provider([_png("blue")])  # type: ignore[assignment]
    try:
        task = await _submit_photo(service, _invocation(), description="海边的照片")
        await service._handle_task(service.storage.claim_next_task())
        assert service.storage.list_tasks(parent_task_id=task.id) == []
        assert service.storage.get_task(task.id).status == TaskStatus.SENT
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_resumed_photo_respects_omitted_category_with_legacy_plan(tmp_path: Path) -> None:
    config = _config()
    config.studio.auto_backfill_outfit = True
    ctx = _Context([])
    service = PhotoStudioService(ctx, config, tmp_path)
    provider = _Provider([_png("blue")])
    service._provider = provider  # type: ignore[assignment]
    try:
        task = await _submit_photo(service, _invocation(), description="房间空镜")
        payload = service.payloads.get(task.id)
        payload["omit"] = ["outfit"]
        payload["settings"]["auto_backfill"] = True
        payload["plan"] = {"prompt": "房间空镜", "references": {}, "source_use": "", "backfill": ["outfit"]}
        del payload["items"]
        service.payloads.put(task.id, payload)
        await service._handle_task(service.storage.claim_next_task())
        assert ctx.llm.calls == []
        assert provider.calls[0][0] == "房间空镜"
        assert service.storage.get_task(task.id).status == TaskStatus.SENT
        assert service.storage.list_tasks(parent_task_id=task.id) == []
    finally:
        await service.close()


def test_reference_extraction_marks_paid_request_before_provider_call(tmp_path: Path) -> None:
    async def scenario() -> None:
        ctx = _Context(
            [
                {
                    "type": "dress",
                    "wearing_scenes": ["home"],
                    "seasons": ["summer"],
                    "styles": ["casual"],
                    "confidence": 1.0,
                }
            ]
        )
        config = _config()
        config.openai.reference_size = "1536x1024"
        config.openai.reference_quality = "high"
        config.openai.reference_output_format = "webp"
        config.openai.reference_moderation = "low"
        config.openai.reference_extra_params = {"background": "opaque"}
        service = PhotoStudioService(ctx, config, tmp_path)

        class InspectingProvider(_Provider):
            def __init__(self) -> None:
                super().__init__([_png("green")])
                self.task_id = ""
                self.saw_paid_request = False

            async def generate(self, prompt: str, **kwargs) -> GeneratedImage:
                task = service.storage.get_task(self.task_id)
                self.saw_paid_request = task is not None and task.paid_request_started
                return await super().generate(prompt, **kwargs)

        provider = InspectingProvider()
        service._provider = provider  # type: ignore[assignment]
        await service.start()
        task = service.submit_reference_job(
            _invocation(),
            operation="extract",
            category=ReferenceCategory.OUTFIT,
            name="summer dress",
            image=_png("blue"),
            size="1024x1024",
        )
        provider.task_id = task.id
        assert await service.tasks.drain(timeout=3)

        saved = service.storage.get_task(task.id)
        assert saved is not None and saved.status == TaskStatus.SENT
        assert saved.paid_request_started is True
        assert provider.saw_paid_request is True
        assert provider.calls[0][1]["size"] == "1024x1024"
        assert provider.calls[0][1]["quality"] == "high"
        assert provider.calls[0][1]["output_format"] == "webp"
        assert provider.calls[0][1]["moderation"] == "low"
        assert provider.calls[0][1]["extra"] == {"background": "opaque"}
        await service.close()

    asyncio.run(scenario())
