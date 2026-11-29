from __future__ import annotations

import re

import pytest
from maibot_sdk.config import generate_plugin_config_schema

from maitu_photo.config import (
    LoggingSection,
    ModelTaskSection,
    OpenAISection,
    OutputSection,
    PhotoPluginConfig,
    PluginSection,
    PromptSection,
    ReferenceSection,
    TaskSection,
)

_CHINESE_TEXT = re.compile(r"[\u4e00-\u9fff]")


@pytest.mark.parametrize("capacity,candidates,timeout,expected", [
    (17, 5, 45.0, (17, 5, 45.0)),
    (3000, 12, 600.0, (50, 3, 60.0)),
])
def test_upgrade_from_041_uses_new_defaults_when_old_settings_do_not_fit(
    capacity: int, candidates: int, timeout: float, expected: tuple[int, int, float],
) -> None:
    from plugin import create_plugin

    plugin = create_plugin()
    old_config = {
        "plugin": {"config_version": "1.9.2", "enabled": False},
        "openai": {
            "api_key": "synthetic-key", "generation_model": "photo-model",
            "reference_extra_params": {"input_fidelity": "high"},
        },
        "model_tasks": {"selection_candidate_limit_per_category": candidates, "rpc_timeout_seconds": timeout},
        "references": {"max_outfit_references": capacity, "max_scene_references": 24, "auto_backfill": True},
        "prompts": {"planner_success": "旧版接话提示", "tag_outfit": "自定义服装标签指令"},
    }
    normalized, changed = plugin.normalize_plugin_config(old_config)
    assert changed
    migrated = PhotoPluginConfig.model_validate(normalized)
    assert migrated.plugin.config_version == "2.7.0" and not migrated.plugin.enabled
    assert migrated.openai.api_key == "synthetic-key"
    assert migrated.openai.generation_model == "photo-model"
    assert migrated.openai.reference_extra_params == {}
    assert migrated.studio.max_scene_references == 24
    assert (
        migrated.studio.max_outfit_references,
        migrated.studio.candidates_per_category,
        migrated.model_tasks.rpc_timeout_seconds,
    ) == expected
    assert not migrated.studio.auto_backfill_outfit and not migrated.studio.auto_backfill_scene
    assert migrated.prompts.planner_success == PromptSection().planner_success
    assert migrated.prompts.tag_outfit == "自定义服装标签指令"
    normalized_again, changed = plugin.normalize_plugin_config(normalized)
    assert normalized_again == normalized and not changed


def test_every_webui_field_has_chinese_label_description_and_hint() -> None:
    config = PhotoPluginConfig()
    assert config.plugin.config_version == "2.7.0"
    assert config.model_tasks.rpc_timeout_seconds == 60.0
    assert config.model_tasks.planning_task_name == "vlm"
    assert not hasattr(config.model_tasks, "embedding_task_name")
    assert not hasattr(config.output, "quote_group_request")
    assert not hasattr(config.prompts, "queued")
    assert not hasattr(config.references, "planner_gallery_management_enabled")
    schema = generate_plugin_config_schema(PhotoPluginConfig)
    fields = [field for section in schema["sections"].values() for field in section["fields"].values()]

    for field in fields:
        assert _CHINESE_TEXT.search(field["label"]), field["name"]
        assert _CHINESE_TEXT.search(field["description"]), field["name"]
        assert _CHINESE_TEXT.search(field["hint"]), field["name"]
        assert "没有运行时占位符" not in field["hint"], field["name"]
        assert "3×2" not in field["hint"] and "3x2" not in field["hint"].casefold(), field["name"]
        assert "2×2" not in field["hint"] and "2x2" not in field["hint"].casefold(), field["name"]
    prompt_fields = schema["sections"]["prompts"]["fields"]
    assert prompt_fields["planning_instructions"]["ui_type"] == "textarea"
    assert prompt_fields["backfill_extraction"]["ui_type"] == "textarea"
    studio_fields = schema["sections"]["studio"]["fields"]
    assert config.studio.include_planner_context is True
    assert config.studio.include_tool_results is False
    assert config.studio.include_personality is False
    assert config.studio.daily_start_time == "04:00"
    assert config.studio.max_daily_photos == 1
    assert config.studio.reference_search_mode == "embedding"
    assert set(PhotoPluginConfig.model_json_schema()["$defs"]["StudioSection"]["properties"]["reference_search_mode"]["enum"]) == {
        "embedding", "tags",
    }
    assert {name for name in studio_fields if name.startswith("auto_backfill")} == {
        "auto_backfill_outfit", "auto_backfill_scene",
    }
    assert not config.studio.auto_backfill_outfit and not config.studio.auto_backfill_scene
    openai_fields = schema["sections"]["openai"]["fields"]
    assert "images_json" in openai_fields["generation_mode"]["hint"]
    assert "chat_completions" in openai_fields["generation_mode"]["hint"]
    assert "不会改用其他方式" in openai_fields["generation_mode"]["hint"]
    assert openai_fields["generation_extra_params"]["ui_type"] == "json"

    expected_choices = {
        "generation_quality": ["auto", "low", "medium", "high", "xhigh", "max", "standard", "hd"],
        "generation_output_format": ["png", "jpeg", "webp"],
        "generation_moderation": ["auto", "low"],
        "reference_quality": ["auto", "low", "medium", "high", "xhigh", "max", "standard", "hd"],
        "reference_output_format": ["png", "jpeg", "webp"],
        "reference_moderation": ["auto", "low"],
    }
    for field_name, choices in expected_choices.items():
        field = openai_fields[field_name]
        assert field["ui_type"] == "select"
        assert field["default"] == ""
        assert field["choices"] == choices
        assert "" not in field["choices"]


def test_image_request_options_have_compatible_defaults_and_separate_values() -> None:
    config = PhotoPluginConfig()

    assert config.openai.generation_size == ""
    assert config.openai.generation_quality == ""
    assert config.openai.generation_output_format == ""
    assert config.openai.generation_moderation == ""
    assert config.openai.generation_extra_params == {}
    assert config.openai.reference_size == ""
    assert config.openai.reference_quality == ""
    assert config.openai.reference_output_format == ""
    assert config.openai.reference_moderation == ""
    assert config.openai.reference_extra_params == {}

    configured = PhotoPluginConfig.model_validate(
        {
            "openai": {
                "generation_size": " 1536x1024 ",
                "generation_quality": "max",
                "generation_output_format": "jpeg",
                "generation_moderation": "auto",
                "generation_extra_params": {"background": "opaque", "partial_images": 0},
                "reference_size": "AUTO",
                "reference_quality": "low",
                "reference_output_format": "webp",
                "reference_moderation": "low",
                "reference_extra_params": {"background": "transparent"},
            }
        }
    )

    assert configured.openai.generation_size == "1536x1024"
    assert configured.openai.generation_extra_params["partial_images"] == 0
    assert configured.openai.reference_size == "auto"
    assert configured.openai.reference_extra_params == {"background": "transparent"}


@pytest.mark.parametrize("field_name", ["generation_extra_params", "reference_extra_params"])
@pytest.mark.parametrize(
    "reserved_key",
    [
        "model",
        "prompt",
        "n",
        "size",
        "quality",
        "output_format",
        "moderation",
        "response_format",
        "negative_prompt",
        "image",
        "images",
        "messages",
        " Output_Format ",
    ],
)
def test_image_extra_params_reject_plugin_managed_fields(field_name: str, reserved_key: str) -> None:
    with pytest.raises(ValueError, match="不能覆盖插件管理字段"):
        PhotoPluginConfig.model_validate({"openai": {field_name: {reserved_key: "override"}}})


def test_image_extra_params_reject_non_json_values() -> None:
    with pytest.raises(ValueError, match="可序列化的 JSON"):
        PhotoPluginConfig.model_validate({"openai": {"generation_extra_params": {"invalid": float("nan")}}})


@pytest.mark.parametrize("value", ["1024*1024", "1024x", "0x1024", "square"])
def test_image_size_rejects_invalid_syntax(value: str) -> None:
    with pytest.raises(ValueError, match="图片分辨率"):
        PhotoPluginConfig.model_validate({"openai": {"generation_size": value}})


def test_legacy_openai_config_without_image_options_keeps_empty_defaults() -> None:
    config = PhotoPluginConfig.model_validate(
        {"openai": {"base_url": "https://provider.example", "generation_model": "legacy-image-model"}}
    )

    assert config.openai.generation_model == "legacy-image-model"
    assert config.openai.generation_size == ""
    assert config.openai.reference_extra_params == {}

    persisted_empty = PhotoPluginConfig.model_validate(
        {
            "openai": {
                "generation_quality": "",
                "generation_output_format": "",
                "generation_moderation": "",
                "reference_quality": "",
                "reference_output_format": "",
                "reference_moderation": "",
            }
        }
    )
    assert persisted_empty.openai.generation_quality == ""
    assert persisted_empty.openai.generation_output_format == ""
    assert persisted_empty.openai.generation_moderation == ""
    assert persisted_empty.openai.reference_quality == ""
    assert persisted_empty.openai.reference_output_format == ""
    assert persisted_empty.openai.reference_moderation == ""

    # Plugin config models validate assignments. Updating an unrelated field
    # must not drop the optional Select-backed defaults from the model.
    persisted_empty.openai.base_url = "https://provider.example"
    assert persisted_empty.openai.generation_quality == ""
    assert persisted_empty.openai.reference_moderation == ""
    assert "generation_quality" in persisted_empty.openai.model_dump()
    assert "reference_moderation" in persisted_empty.openai.model_dump()


def test_legacy_planner_gallery_flag_is_dropped() -> None:
    config = PhotoPluginConfig.model_validate({"references": {"planner_gallery_management_enabled": True}})

    assert not hasattr(config.references, "planner_gallery_management_enabled")


def test_default_scene_tag_prompt_requests_privacy_eligibility() -> None:
    assert '"privacy_eligible":false' in PhotoPluginConfig().prompts.tag_scene


def test_generation_retry_settings_have_safe_defaults_and_bounds() -> None:
    config = PhotoPluginConfig()

    assert config.openai.generation_max_retries == 0
    assert config.openai.generation_retry_backoff_seconds == 1.0

    with pytest.raises(ValueError, match="generation_max_retries"):
        PhotoPluginConfig.model_validate({"openai": {"generation_max_retries": 6}})
    with pytest.raises(ValueError, match="generation_retry_backoff_seconds"):
        PhotoPluginConfig.model_validate({"openai": {"generation_retry_backoff_seconds": -0.1}})
    with pytest.raises(ValueError, match="不能使用布尔值"):
        PhotoPluginConfig.model_validate({"openai": {"generation_max_retries": True}})
    with pytest.raises(ValueError, match="不能使用布尔值"):
        PhotoPluginConfig.model_validate({"openai": {"generation_retry_backoff_seconds": False}})


@pytest.mark.parametrize(
    ("field_name", "value", "message"),
    [
        ("rpc_timeout_seconds", 0, "rpc_timeout_seconds"),
        ("rpc_timeout_seconds", -1, "rpc_timeout_seconds"),
        ("rpc_timeout_seconds", float("inf"), "rpc_timeout_seconds"),
        ("rpc_timeout_seconds", float("nan"), "rpc_timeout_seconds"),
        ("rpc_timeout_seconds", True, "模型超时请填写秒数"),
    ],
)
def test_model_task_rpc_timeout_validation(field_name: str, value: object, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        PhotoPluginConfig.model_validate({"model_tasks": {field_name: value}})


def test_every_config_section_has_chinese_title_and_description() -> None:
    schema = generate_plugin_config_schema(PhotoPluginConfig)

    assert set(schema["sections"]) == {
        "plugin",
        "openai",
        "model_tasks",
        "references",
        "studio",
        "tasks",
        "output",
        "logging",
        "prompts",
    }
    for section in schema["sections"].values():
        assert _CHINESE_TEXT.search(section["title"]), section["name"]
        assert _CHINESE_TEXT.search(section["description"]), section["name"]
