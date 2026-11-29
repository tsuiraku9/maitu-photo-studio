from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from maitu_photo.config import PhotoPluginConfig
from maitu_photo.models import ReferenceAsset, ReferenceCategory
from maitu_photo.runtime import invocation_context
from plugin import MaiTuPhotoPlugin


def _inject_config(plugin: MaiTuPhotoPlugin, config: PhotoPluginConfig) -> None:
    if hasattr(plugin, "set_plugin_config"):
        plugin.set_plugin_config(config.model_dump(mode="python"))  # type: ignore[attr-defined]
    else:
        plugin._config = config  # type: ignore[attr-defined]


def test_manifest_declares_host_config_capability() -> None:
    manifest = json.loads((Path(__file__).parents[1] / "_manifest.json").read_text(encoding="utf-8"))

    assert "config.get" in manifest["capabilities"]
    assert manifest["host_application"]["min_version"] == "1.4.0"
    assert manifest["sdk"]["min_version"] == "2.23.0"
    assert "webui.claim_upload" in manifest["capabilities"]
    assert {"maisaka.context.append", "maisaka.proactive.trigger"} <= set(manifest["capabilities"])


def test_component_metadata_binds_tools_and_uses_configured_prefix() -> None:
    config = PhotoPluginConfig()
    config.plugin.command_prefix = "/photo"
    config.prompts.generate_photo_tool.brief = "拍一帧日常"
    config.prompts.generate_photo_tool.parameters["description"] = "这次拍的主题"
    plugin = MaiTuPhotoPlugin()
    _inject_config(plugin, config)
    components = {item["name"]: item for item in plugin.get_components()}
    metadata = components["generate_photo"]["metadata"]
    assert metadata["invoke_method"] == "plugin.invoke_action"
    assert metadata["brief_description"] == "拍一帧日常"
    assert metadata["description"] == f"拍一帧日常\n{config.prompts.generate_photo_tool.detailed}"
    status = components["get_image_task_status"]["metadata"]
    assert "拍摄或发送出现异常" in status["detailed_description"]
    assert "同一次异常只查询一次" in status["detailed_description"]
    schema = metadata["parameters_raw"]
    assert schema["additionalProperties"] is False
    assert set(schema["properties"]) == {"description"}
    assert schema["properties"]["description"]["description"] == "这次拍的主题"
    assert components["maitu_admin"]["metadata"]["command_pattern"] == r"^/photo(?:\s+.*)?$"


def test_components_can_be_discovered_before_config_injection() -> None:
    plugin = MaiTuPhotoPlugin()

    components = plugin.get_components()

    assert {item["name"] for item in components} == {
        "maitu_admin",
        "photo_tool_results",
        "generate_photo",
        "get_image_task_status",
        "webui_gallery_query",
        "webui_task_query",
        "webui_gallery_action",
        "webui_stage_upload",
    }


def test_webui_apis_are_static_private_components() -> None:
    plugin = MaiTuPhotoPlugin()
    components = {item["name"]: item for item in plugin.get_components()}
    assert len([name for name in components if name.startswith("webui_")]) == 4
    for name in (name for name in components if name.startswith("webui_")):
        declaration = components[name]
        assert str(declaration["type"]).casefold() == "api"
        assert declaration["metadata"]["public"] is False
        assert declaration["metadata"]["version"] == "1"
        assert declaration["metadata"]["handler_name"] == name
        assert declaration["metadata"].get("dynamic", False) is False


def test_qq_gallery_guard_uses_the_shared_service_reference_protection() -> None:
    calls: list[str] = []

    def reject_busy_reference(asset_id: str) -> None:
        calls.append(asset_id)
        raise ValueError("参考图正在被生图任务使用，请稍后再修改")

    plugin = MaiTuPhotoPlugin()
    plugin._service = SimpleNamespace(ensure_reference_idle=reject_busy_reference)  # type: ignore[assignment]
    with pytest.raises(ValueError, match="生图任务使用"):
        plugin._ensure_asset_idle("a" * 32)
    assert calls == ["a" * 32]


def test_gallery_tool_is_never_registered_for_planner() -> None:
    plugin = MaiTuPhotoPlugin()
    _inject_config(plugin, PhotoPluginConfig())

    assert "manage_reference_gallery" not in {item["name"] for item in plugin.get_components()}


def test_gallery_command_requires_admin() -> None:
    config = PhotoPluginConfig()
    config.plugin.admin_user_ids = ["qq:admin"]
    plugin = MaiTuPhotoPlugin()
    _inject_config(plugin, config)
    message = {
        "message_id": "m1",
        "session_id": "s1",
        "platform": "qq",
        "message_info": {"user_info": {"user_id": "ordinary"}},
    }

    async def send_text(text, stream_id):
        assert stream_id == "s1"

    plugin._ctx = SimpleNamespace(send=SimpleNamespace(text=send_text), logger=logging.getLogger(__name__))
    ok, error, _ = asyncio.run(plugin.handle_admin_command(stream_id="s1", message=message, text="/maitu 帮助"))
    assert not ok and "管理员" in error


def test_gallery_command_allows_admin_invocation() -> None:
    config = PhotoPluginConfig()
    config.plugin.admin_user_ids = ["qq:admin"]
    plugin = MaiTuPhotoPlugin()
    _inject_config(plugin, config)
    message = {"message_id": "m1", "session_id": "s1", "platform": "qq", "message_info": {"user_info": {"user_id": "admin"}}}
    messages = []

    async def send_text(text, stream_id):
        messages.append((text, stream_id))

    plugin._ctx = SimpleNamespace(send=SimpleNamespace(text=send_text), logger=logging.getLogger(__name__))
    ok, text, _ = asyncio.run(plugin.handle_admin_command(stream_id="s1", message=message, text="/maitu 帮助"))
    assert ok and "/maitu 参考" in text
    assert messages == [(text, "s1")]


def test_invocation_falls_back_to_private_stream_scope() -> None:
    invocation = invocation_context(
        {
            "stream_id": "private-stream",
            "message": {
                "message_info": {"user_info": {"user_id": "u1"}},
            },
        }
    )
    assert invocation.scope_key == "stream:private-stream"


def test_reference_asset_formatter_uses_chinese_labels_and_readable_tag_values() -> None:
    asset = ReferenceAsset(
        category=ReferenceCategory.OUTFIT,
        name="自动补库-服装-12345678",
        source_path=Path("source.jpg"),
        reference_path=Path("reference.jpg"),
        sha256="a" * 64,
        tags={
            "type": "cozy knit set",
            "wearing_scenes": ["home", "loungewear"],
            "seasons": ["spring", "summer"],
            "styles": ["cute", "minimalist"],
            "confidence": 0.85,
        },
    )

    text = MaiTuPhotoPlugin._format_asset(asset, compact=True)

    assert "服装参考图" in text
    assert "状态：已启用，可用于生图" in text
    assert "ID：" + asset.id in text
    assert "服装类型：舒适针织套装" in text
    assert "适用场景：居家、家居休闲" in text
    assert "适用季节：春季、夏季" in text
    assert "风格：甜美、极简" in text
    assert "标签置信度：85%" in text
    assert "tags=" not in text


def test_reference_asset_formatter_makes_scene_signature_readable() -> None:
    asset = ReferenceAsset(
        category=ReferenceCategory.SCENE,
        name="卧室窗边",
        source_path=Path("scene-source.jpg"),
        reference_path=Path("scene-reference.jpg"),
        sha256="b" * 64,
        tags={
            "room_type": "bedroom",
            "privacy_eligible": True,
            "scene_signature": "minimalist_bedroom_window",
            "confidence": 0.92,
        },
    )

    text = MaiTuPhotoPlugin._format_asset(asset, compact=True)

    assert "房间类型：卧室" in text
    assert "私密空间资格：是" in text
    assert "场景指纹：minimalist bedroom window" in text

    legacy = ReferenceAsset(
        category=ReferenceCategory.SCENE,
        name="旧场景",
        source_path=Path("legacy-source.jpg"),
        reference_path=Path("legacy-reference.jpg"),
        sha256="c" * 64,
        tags={"room_type": "bedroom", "scene_signature": "legacy-bedroom", "confidence": 0.8},
    )

    assert legacy.is_selectable is False
    assert "状态：待审核，尚未确认私密空间资格" in MaiTuPhotoPlugin._format_asset(legacy)
