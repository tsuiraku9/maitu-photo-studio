"""写真 1.0 的关键链路使用合成图片和模型回执。"""

from __future__ import annotations

from datetime import timedelta
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase

import base64
import hashlib
import json
import logging
import tomllib

from PIL import Image
import httpx

from maitu_photo.config import PhotoPluginConfig
from maitu_photo.models import ImageTask, ReferenceAsset, TaskReference, TaskStatus, utc_now
from maitu_photo.planner import PlannerToolResults
from maitu_photo.provider import GeneratedImage, OpenAICompatibleProvider
from maitu_photo.runtime import InvocationContext
from maitu_photo.service import PhotoStudioService
from maitu_photo.storage import RecordNotFoundError
from maitu_photo.task_trace import record_task, task_step
from maitu_photo.webui_api import PhotoWebUI


def jpeg(colour):
    buffer = BytesIO()
    Image.new("RGB", (32, 24), colour).save(buffer, "JPEG")
    return buffer.getvalue()


def tool_call(call_id, *, target="chat", name="search"):
    return {"item_type": "FunctionCallItem", "tool_call": {
        "call_id": call_id, "func_name": name, "args": {"session_id": target},
    }}


def tool_output(call_id, text, *, media=""):
    if media:
        text += f'\n<tool_result_media_list><media msg_id="{media}" type="image" /></tool_result_media_list>'
    return {"item_type": "FunctionCallOutputItem", "call_id": call_id, "output": text, "success": True,
            "meta": {"timestamp": utc_now().isoformat()}}


def capture(store, items, *, scope="chat", routes=()):
    props = {"session_id": {"type": "string", "enum": list(routes)}} if routes else {}
    store.capture({
        "item_schema_version": 1, "session_id": scope, "items": items,
        "tool_definitions": [{"function": {"name": "generate_photo", "parameters": {"properties": props}}}],
    })


class PlannerTest(TestCase):
    def test_results_are_available_after_they_enter_a_planner_request(self):
        store = PlannerToolResults()
        call = tool_call("search-1")
        capture(store, [call])
        self.assertEqual(store.for_stream("chat"), ())
        capture(store, [call, tool_output("search-1", "搜索图", media="tool_result:search-1:0")])
        result, = store.for_stream("chat")
        self.assertEqual((result.name, result.text, result.image_ids), ("search", "搜索图", ("tool_result:search-1:0",)))
        self.assertEqual(store.for_stream("another-chat"), ())

    def test_focus_pairs_tools_by_call_and_keeps_streams_separate(self):
        store = PlannerToolResults()
        capture(store, [
            tool_call("one"), tool_call("two", target="another-chat"), tool_call("three", target="outside"),
            tool_output("two", "乙", media="tool_result:one:0"), tool_output("three", "丙"),
            tool_output("one", "甲"), tool_output("missing", "丁"),
        ], scope="focus:group", routes=("chat", "another-chat"))
        self.assertEqual([result.text for result in store.for_stream("chat")], ["甲"])
        self.assertEqual([(result.text, result.image_ids) for result in store.for_stream("another-chat")], [("乙", ())])
        self.assertEqual(store.for_stream("outside"), ())
        self.assertEqual(store.for_stream("focus:group"), ())

    def test_default_toml_matches_config_model(self):
        with Path("config.default.toml").open("rb") as config:
            self.assertEqual(PhotoPluginConfig.model_validate(tomllib.load(config)), PhotoPluginConfig())


class PhotoTest(IsolatedAsyncioTestCase):
    async def test_task_trace_reads_the_full_provider_prompt_and_persists_after_restart(self):
        with TemporaryDirectory() as directory:
            data = Path(directory)
            ctx = SimpleNamespace(logger=logging.getLogger("photo-test"), paths=SimpleNamespace(runtime_dir=data / "runtime"))
            config = PhotoPluginConfig()
            config.openai.api_key = "synthetic-provider-secret"
            service = PhotoStudioService(ctx, config, data)
            photo = service.storage.create_task(ImageTask(kind="photo", scope_key="stream:example"))
            prompt = "室内自然光\n" + "一束窗光照在外套上。😀\n" * 3000
            requests = []

            def handle(request):
                requests.append(json.loads(request.content))
                return httpx.Response(200, json={
                    "model": "actual-model",
                    "data": [{"b64_json": base64.b64encode(jpeg("green")).decode()}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 40, "total_tokens": 140,
                              "prompt_tokens_details": {"cached_tokens": 0}},
                })

            try:
                async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
                    provider = OpenAICompatibleProvider("https://example.test/v1", config.openai.api_key,
                                                         generation_model="test-model", client=client)
                    with record_task(service.storage, photo.id, config.openai.api_key):
                        await provider.generate(prompt, negative_prompt="生硬的光线", mode="chat_completions")
                        with task_step("筛选示例", 键=config.openai.api_key):
                            pass
                assert len(requests) == 1
                stored = service.storage.task_step_headers(photo.id)
                assert [step["title"] for step in stored] == ["请求生图接口", "解析生图结果", "筛选示例"]
            finally:
                await service.close()

            service = PhotoStudioService(ctx, config, data)
            try:
                webui = PhotoWebUI(service, ctx)
                detail = await webui.task_query("detail", {"task_id": photo.id})
                assert detail["steps"] == stored
                usage = detail["model_usage"]
                assert usage["calls"] == usage["calls_with_tokens"] == 1
                assert usage["tokens"]["total_tokens"] == {"count": 140, "calls": 1}
                assert usage["tokens"]["cached_input_tokens"] == {"count": 0, "calls": 1}
                assert [group["models"] for group in usage["by_model"]] == [["actual-model"]]
                assert stored[0]["model_usage"]["models"] == ["actual-model"]
                assert "model_usage" not in stored[1]
                args = {"task_id": photo.id, "step_id": stored[0]["id"], "section": "input", "offset": 0}
                chunks = []
                while args["offset"] is not None:
                    page = await webui.task_query("step", args)
                    chunks.append(page["content"])
                    args["offset"] = page["next_offset"]
                assert len(chunks) > 1
                request = json.loads("".join(chunks))["请求参数"]
                assert request["messages"][0]["content"][0] == requests[0]["messages"][0]["content"][0]["text"]
                secret = await webui.task_query("step", {**args, "step_id": stored[-1]["id"], "offset": 0})
                assert json.loads(secret["content"])["键"] == "[凭据]"
                with self.assertRaises(RecordNotFoundError):
                    await webui.task_query("step", {**args, "task_id": "1" * 32, "offset": 0})
                assert service.storage.delete_task(photo.id)
                assert not service.storage.task_step_headers(photo.id)
            finally:
                await service.close()

    async def test_model_usage_tracks_attempts_and_missing_values(self):
        with TemporaryDirectory() as directory:
            data = Path(directory)
            ctx = SimpleNamespace(logger=logging.getLogger("photo-test"), paths=SimpleNamespace(runtime_dir=data))
            service = PhotoStudioService(ctx, PhotoPluginConfig(), data)
            task = service.storage.create_task(ImageTask(kind="photo", scope_key="stream:example"))
            previous = service.storage.create_task(ImageTask(kind="photo", scope_key="stream:example"))
            requests = iter([
                httpx.Response(429, json={"error": "test retry"}),
                httpx.Response(200, json={
                    "usage": {"input_tokens": 23, "output_tokens": 0, "total_tokens": 23,
                              "input_tokens_details": {"text_tokens": 12, "image_tokens": 11}},
                    "data": [{"b64_json": "invalid_b64"}],
                }),
                httpx.Response(200, content=jpeg("blue"), headers={"Content-Type": "image/jpeg"}),
            ])

            async def generate(**kwargs):
                return {"success": True, "model_name": "fake-vlm", "response": "test",
                        "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

            service.llm.ctx = SimpleNamespace(llm=SimpleNamespace(generate=generate))
            try:
                with record_task(service.storage, previous.id, ""), task_step("历史生图请求"):
                    pass
                async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: next(requests))) as client:
                    provider = OpenAICompatibleProvider(
                        "https://example.test/v1", "synthetic", generation_model="fake-image", client=client,
                        max_retries=1, retry_backoff_seconds=0,
                    )
                    with record_task(service.storage, task.id, ""):
                        await service.llm.generate_text("test")
                        with self.assertRaisesRegex(RuntimeError, "invalid base64"):
                            await provider.generate("test")
                        await provider.generate("retry")

                webui = PhotoWebUI(service, ctx)
                detail = await webui.task_query("detail", {"task_id": task.id})
                summary = detail["model_usage"]
                groups = {group["models"][0]: group for group in summary.pop("by_model")}
                assert summary == {
                    "calls": 4, "calls_with_tokens": 1, "embedding_texts": 0, "tokens": {
                        "input_tokens": {"count": 23, "calls": 1}, "output_tokens": {"count": 0, "calls": 1},
                        "total_tokens": {"count": 23, "calls": 1}, "input_text_tokens": {"count": 12, "calls": 1},
                        "input_image_tokens": {"count": 11, "calls": 1},
                    },
                }
                assert groups["fake-image"]["calls"] == 3
                assert groups["fake-image"]["tokens"] == summary["tokens"]
                assert groups["fake-vlm"]["calls"] == 1
                assert groups["fake-vlm"]["tokens"] == {}
                calls = [step for step in detail["steps"] if "model_usage" in step]
                assert [step["status"] for step in calls] == ["completed", "failed", "completed", "completed"]
                past = await webui.task_query("detail", {"task_id": previous.id})
                assert past["model_usage"]["calls"] == 0
                assert past["model_usage"]["by_model"] == []
            finally:
                await service.close()

    async def test_mixed_embedding_batch_attributes_inputs_and_preserves_historical_totals(self):
        with TemporaryDirectory() as directory:
            async def embed(*, texts, max_concurrent, timeout_ms):
                assert len(texts) == 4
                return {"success": True, "results": [
                    {"model_name": model, "embedding": [1.0]} for model in ("embed-b", "embed-a", "embed-a", "")
                ]}

            ctx = SimpleNamespace(
                logger=logging.getLogger("photo-test"), llm=SimpleNamespace(embed=embed),
                paths=SimpleNamespace(runtime_dir=Path(directory) / "runtime"),
            )
            service = PhotoStudioService(ctx, PhotoPluginConfig(), Path(directory))
            task = service.storage.create_task(ImageTask(kind="photo", scope_key="stream:example"))
            try:
                with record_task(service.storage, task.id, ""):
                    await service.llm.embed_texts(["一", "二", "三", "四"])
                    with task_step("历史嵌入批次") as step:
                        step["model_usage"] = {
                            "kind": "embedding", "models": ["embed-b", "embed-a"], "tokens": {}, "input_texts": 7,
                        }

                detail = await PhotoWebUI(service, ctx).task_query("detail", {"task_id": task.id})
                usage = detail["model_usage"]
                assert usage["calls"] == 2 and usage["embedding_texts"] == 11
                groups = {tuple(group["models"]): group for group in usage["by_model"]}
                assert {models: group["embedding_texts"] for models, group in groups.items()} == {
                    ("embed-a",): 2, ("embed-b",): 1, (): 1, ("embed-a", "embed-b"): 7,
                }
                assert all(group["calls"] == 1 and group["tokens"] == {} for group in groups.values())
            finally:
                await service.close()

    async def test_photo_materials_use_scoped_host_messages_and_originals(self):
        with TemporaryDirectory() as directory:
            data = Path(directory)
            outfit_image, living_image, other_image, history_image, chat_image, tool_image = map(
                jpeg, ("blue", "green", "red", "yellow", "cyan", "purple"),
            )
            seen = {"queries": [], "tool": [], "files": [], "config": []}
            now = utc_now()

            def image(raw):
                return {"type": "image", "binary_data_base64": base64.b64encode(raw).decode()}

            rows = [
                {"message_id": "old-photo", "session_id": "chat", "timestamp": now.timestamp(),
                 "raw_message": [image(history_image)]},
                {"message_id": "incoming", "session_id": "chat", "timestamp": now.timestamp(),
                 "raw_message": [{"type": "text", "data": "聊天里说到外套和耳环"}, image(chat_image)]},
                {"message_id": "duplicate", "session_id": "chat", "timestamp": now.timestamp(),
                 "raw_message": [image(chat_image)]},
                {"message_id": "foreign", "session_id": "other-chat", "timestamp": now.timestamp(),
                 "raw_message": [{"type": "text", "data": "另一群的内容"}, image(jpeg("black"))]},
            ]

            async def recent(stream_id, *, limit):
                self.assertEqual(stream_id, "chat")
                self.assertEqual(limit, 100)
                return rows

            async def get_message(message_id, *, stream_id, include_binary_data):
                self.assertEqual(stream_id, "chat")
                self.assertTrue(include_binary_data)
                seen["files"].append(message_id)
                return next(row for row in rows if row["message_id"] == message_id)

            async def resolve_image(stream_id, source_id, index):
                seen["tool"].append((stream_id, source_id, index))
                return {"success": True, "image": image(tool_image)}

            async def get_host(key, default=""):
                seen["config"].append(key)
                return {"bot.nickname": "麦麦", "personality.personality": "偏爱光影变化"}.get(key, default)

            async def embed(*, texts, **kwargs):
                self.assertNotIn("task_name", kwargs)
                seen["queries"].extend(texts)
                return {"success": True, "results": [
                    {"model_name": "fake-text", "embedding": [1.0, 0.0] if "客厅" in text else [0.0, 1.0]}
                    for text in texts
                ]}

            async def plan(*, prompt, **kwargs):
                self.assertEqual(kwargs["task_name"], "vlm")
                self.assertEqual(sum(part["type"] == "image_url" for part in prompt[1]["content"]), 6)
                text = str(prompt[1]["content"])
                for substring in ("偏爱光影变化", "聊天里说到外套和耳环", "工具结果原文", "当天成片 r4", "当天拍摄摘要"):
                    self.assertIn(substring, text)
                self.assertNotIn("另一群的内容", text)
                self.assertNotIn("更早的拍摄摘要", text)
                return {"model_name": "fake-vlm", "prompt_tokens": 230, "completion_tokens": 60, "total_tokens": 290,
                        "prompt_cache_hit_tokens": 110, "response": json.dumps({
                            "prompt": "沿用 [[r4]] 的取景和 [[r6]] 的光线，穿 [[r5]] 的外套并戴 [[r3]] 的耳环。",
                            "references": [
                                {"id": "r3", "roles": ["other"], "usage": "银色耳环"},
                                {"id": "r4", "roles": [], "usage": "构图"},
                                {"id": "r5", "roles": ["person", "outfit"], "usage": "面部与衣服"},
                                {"id": "r6", "roles": ["scene"], "usage": "窗边光线"},
                            ],
                            "backfill_allowed": ["outfit", "scene"],
                        })}

            async def generate(prompt, **kwargs):
                self.assertEqual(prompt, "沿用 图 4 的取景和 图 2 的光线，穿 图 1 的外套并戴 图 3 的耳环。")
                self.assertEqual(kwargs["images"], [chat_image, tool_image, other_image, history_image])
                seen["generated"] = True
                return GeneratedImage(data=outfit_image, media_type="image/jpeg")

            async def send_image(data, stream_id, **kwargs):
                self.assertEqual(stream_id, "chat")
                return {"sent": True, "message_id": "finished"}

            async def close():
                pass

            ctx = SimpleNamespace(
                logger=logging.getLogger("photo-test"), send=SimpleNamespace(image=send_image),
                paths=SimpleNamespace(runtime_dir=data / "runtime"), config=SimpleNamespace(get=get_host),
                llm=SimpleNamespace(embed=embed, generate=plan),
                message=SimpleNamespace(get_recent=recent, get_by_id=get_message),
                maisaka=SimpleNamespace(context=SimpleNamespace(resolve_image=resolve_image)),
            )
            config = PhotoPluginConfig()
            config.studio.candidates_per_category = 1
            config.studio.include_tool_results = config.studio.include_personality = True
            config.studio.auto_backfill_outfit = config.studio.auto_backfill_scene = True
            config.output.notify_planner = False
            studio = PhotoStudioService(ctx, config, data)
            studio._provider = SimpleNamespace(generate=generate, aclose=close)
            try:
                def asset(category, name, raw, tags):
                    path = data / f"{name}.jpg"
                    path.write_bytes(raw)
                    return studio.storage.create_reference_asset(ReferenceAsset(
                        category=category, name=name, source_path=path, reference_path=path,
                        sha256=hashlib.sha256(raw).hexdigest(), tags=tags,
                    ))
                outfit = asset("outfit", "外套", outfit_image, {})
                living = asset("scene", "客厅", living_image, {"privacy_eligible": True})
                bedroom = asset("scene", "卧室", jpeg("black"), {"privacy_eligible": True})
                asset("other", "耳环", other_image, {"type": "饰品"})
                path = data / "history.jpg"
                path.write_bytes(history_image)
                ancestor = studio.storage.create_task(ImageTask(
                    kind="photo", scope_key="stream:chat", stream_id="chat", status=TaskStatus.SENT,
                    sent_at=now, result_path=path, prompt_summary="当天拍摄摘要",
                    result_metadata={"platform_message_id": "old-photo"},
                ))
                studio.storage.create_task(ImageTask(
                    kind="photo", scope_key="stream:chat", stream_id="chat", status=TaskStatus.SENT,
                    sent_at=now - timedelta(minutes=1), result_path=path, prompt_summary="更早的拍摄摘要",
                ))
                for reference in (outfit, bedroom):
                    studio.storage.record_task_reference(TaskReference(ancestor.id, reference.category.value, reference.id))
                invocation = InvocationContext("chat", "stream:chat", "", None, "", {})
                store = PlannerToolResults()
                capture(store, [tool_call("search-1"), tool_output("search-1", "工具结果原文", media="tool_result:search-1:0")])
                task = await studio.submit_photo(invocation, description="在客厅拍照", tool_results=store.for_stream("chat"))
                self.assertEqual(len(studio.payloads.get(task.id)["history"]), 1)
                await studio._handle_task(studio.storage.claim_next_task())
                saved = studio.storage.get_task(task.id)
                self.assertEqual(saved.status, TaskStatus.SENT, saved.error_message)
                self.assertNotIn("old-photo", seen["files"])
                self.assertEqual(seen["tool"], [("chat", "tool_result:search-1:0", 0)])
                self.assertEqual(seen["config"], ["bot.nickname", "personality.personality"])
                self.assertEqual(saved.result_metadata["backfill_allowed"], [])
                self.assertFalse(studio.storage.list_tasks(parent_task_id=task.id))
                self.assertTrue(seen.get("generated"))
                self.assertEqual(studio.storage.photo_for_message("stream:chat", "finished").id, task.id)
                steps = studio.storage.task_step_headers(task.id)
                for step in steps:
                    text, _ = studio.storage.task_step_content(task.id, step["id"], "input", 0)
                    for secret in ("偏爱光影变化", "聊天里说到外套和耳环", "工具结果原文"):
                        self.assertNotIn(secret, text)
                matches = [record for record in studio.storage.reference_vectors("fake-text") if record == living.id]
                self.assertEqual(matches, [living.id])
            finally:
                await studio.close()
