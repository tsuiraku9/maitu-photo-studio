"""麦麦写真 config.toml 的配置模型。"""

from __future__ import annotations

import json
import math
import re
from typing import Any, Literal

from .sizes import MAX_REFERENCE_KB, kb_to_bytes

try:  # pragma: no cover - exercised in the real MaiBot runner
    from maibot_sdk import Field, PluginConfigBase
    from pydantic import ValidationError, field_validator, model_validator
except ImportError:  # lightweight fallback used by local unit tests
    from pydantic import BaseModel, ValidationError, field_validator, model_validator
    from pydantic import Field as _PydanticField

    class PluginConfigBase(BaseModel):
        """Small compatibility base matching the SDK model surface."""

        model_config = {"extra": "ignore"}

    def Field(default: Any = ..., **kwargs: Any) -> Any:
        return _PydanticField(default, **kwargs)


def _ui(label: str, hint: str, **extra: Any) -> dict[str, Any]:
    """Build the WebUI metadata shared by every user-editable field."""

    return {"label": label, "hint": hint, **extra}


def _prompt_ui(label: str, purpose: str, placeholders: str = "", **extra: Any) -> dict[str, Any]:
    """Build textarea metadata that names the runtime placeholders for this field."""

    parts = [purpose.strip()]
    if placeholders.strip():
        parts.append(f"占位符：{placeholders.strip()}")
    rows = extra.pop("rows", 6)
    extra.setdefault("x-widget", "textarea")
    return _ui(label, " ".join(parts), rows=rows, **extra)


def _tool_text_ui(label: str, purpose: str, *, rows: int = 4) -> dict[str, Any]:
    """Build textarea metadata for Planner-facing tool text."""

    return _ui(label, purpose.strip(), **{"x-widget": "textarea", "rows": rows})


RequestMode = Literal["images_api", "images_json", "chat_completions"]
ImageQuality = Literal["auto", "low", "medium", "high", "xhigh", "max", "standard", "hd"]
ImageOutputFormat = Literal["png", "jpeg", "webp"]
ImageModeration = Literal["auto", "low"]
_REQUEST_MODE_HINT = (
    "按服务商选择，失败后不会改用其他方式。"
    "images_api 使用 multipart 传参考图。"
    "images_json 使用 JSON 传参考图。"
    "chat_completions 使用多模态聊天接口。"
)

_IMAGE_SIZE_RE = re.compile(r"^[1-9]\d*x[1-9]\d*$")
_RESERVED_IMAGE_EXTRA_PARAMS = frozenset(
    {
        "image",
        "images",
        "messages",
        "model",
        "moderation",
        "n",
        "negative_prompt",
        "output_format",
        "prompt",
        "quality",
        "response_format",
        "size",
    }
)


_DEFAULT_TAG_SCENE_PROMPT = (
    "请分析场景参考板并只输出符合 Schema 的 JSON："
    '{{"room_type":"","appearance_summary":"","privacy_eligible":false,"scene_signature":"","confidence":0}}。'
    "描述空间布局、主要陈设和材质。卧室、浴室、客厅等室内私密空间的 privacy_eligible 为 true。"
    "confidence 填写 0 到 1 之间的小数。"
)


class PluginSection(PluginConfigBase):
    """插件开关、管理员命令与权限配置。"""

    __ui_label__ = "插件与权限"
    __ui_icon__ = "photo_camera"
    config_version: str = Field(
        default="2.7.0",
        description="插件配置版本",
        json_schema_extra=_ui("配置版本", "用于配置迁移，请勿手动修改。"),
    )
    enabled: bool = Field(
        default=True,
        description="是否启用插件",
        json_schema_extra=_ui("启用插件", "关闭后不再接受新的生图或图库任务。"),
    )
    command_prefix: str = Field(
        default="/maitu",
        description="管理员命令前缀",
        json_schema_extra=_ui("管理员命令前缀", "必须以 / 开头；修改后需要重载插件。", placeholder="/maitu"),
    )
    admin_user_ids: list[str] = Field(
        default_factory=list,
        description="允许管理图库的用户 ID",
        json_schema_extra=_ui(
            "管理员用户 ID",
            "每项填写 platform:user_id，例如 qq:123456。",
        ),
    )

    def model_post_init(self, __context: Any) -> None:
        if not self.command_prefix.strip().startswith("/"):
            raise ValueError("管理员命令前缀必须以 / 开头")


class OpenAISection(PluginConfigBase):
    """OpenAI 兼容生图服务的连接与模型配置。"""

    __ui_label__ = "OpenAI 兼容接口"
    __ui_icon__ = "cloud"
    base_url: str = Field(
        default="",
        description="接口 Base URL，可带或不带 /v1",
        json_schema_extra=_ui(
            "接口地址", "OpenAI 兼容服务的 Base URL，可带或不带 /v1。", placeholder="https://api.example.com/v1"
        ),
    )
    api_key: str = Field(
        default="",
        description="API Key（诊断与日志不会输出）",
        json_schema_extra=_ui(
            "API 密钥", "调用生图服务；日志不会输出此值。", **{"x-widget": "password"}, placeholder="sk-..."
        ),
    )
    generation_model: str = Field(
        default="gpt-image-2",
        description="默认生图模型",
        json_schema_extra=_ui("生图模型", "写真和环境照使用的模型 ID。", placeholder="gpt-image-2"),
    )
    reference_model: str = Field(
        default="gpt-image-2",
        description="参考图提取模型",
        json_schema_extra=_ui("参考图模型", "提取人物、服装、场景参考板使用的模型 ID。", placeholder="gpt-image-2"),
    )
    generation_mode: RequestMode = Field(
        default="images_api",
        description="照片生图请求方式",
        json_schema_extra=_ui("生图请求方式", _REQUEST_MODE_HINT),
    )
    reference_mode: RequestMode = Field(
        default="images_api",
        description="参考图提取请求方式",
        json_schema_extra=_ui("参考图请求方式", _REQUEST_MODE_HINT),
    )
    generation_size: str = Field(
        default="",
        description="写真和环境照的默认输出分辨率",
        json_schema_extra=_ui(
            "生图默认分辨率",
            "写真和环境照使用；留空由服务商决定，工具 size 参数优先。支持 auto 或 WIDTHxHEIGHT。",
            placeholder="1024x1024",
        ),
    )
    generation_quality: ImageQuality = Field(
        default="",
        description="写真和环境照的默认生成质量",
        json_schema_extra=_ui("生图默认质量", "留空由服务商决定；不同模型支持的质量档位可能不同。"),
    )
    generation_output_format: ImageOutputFormat = Field(
        default="",
        description="写真和环境照的默认输出格式",
        json_schema_extra=_ui("生图默认输出格式", "留空由服务商决定；OpenAI Images 支持 png、jpeg 和 webp。"),
    )
    generation_moderation: ImageModeration = Field(
        default="",
        description="写真和环境照的内容审核强度",
        json_schema_extra=_ui("生图审核强度", "留空由服务商决定；auto 为标准过滤，low 为较宽松过滤。"),
    )
    generation_extra_params: dict[str, Any] = Field(
        default_factory=dict,
        description="写真和环境照请求的额外 JSON 参数",
        json_schema_extra=_ui(
            "生图额外参数",
            "仅补充请求体字段，不能覆盖模型、提示词、分辨率、质量、输出格式等插件管理字段。",
            example={"background": "opaque"},
        ),
    )
    reference_size: str = Field(
        default="",
        description="人物、服装和场景参考板的默认输出分辨率",
        json_schema_extra=_ui(
            "参考板默认分辨率",
            "参考板生图使用；留空由服务商决定，管理员命令 size 参数优先。支持 auto 或 WIDTHxHEIGHT。",
            placeholder="1024x1024",
        ),
    )
    reference_quality: ImageQuality = Field(
        default="",
        description="人物、服装和场景参考板的默认生成质量",
        json_schema_extra=_ui("参考板默认质量", "留空由服务商决定；不同模型支持的质量档位可能不同。"),
    )
    reference_output_format: ImageOutputFormat = Field(
        default="",
        description="人物、服装和场景参考板的默认输出格式",
        json_schema_extra=_ui("参考板默认输出格式", "留空由服务商决定；OpenAI Images 支持 png、jpeg 和 webp。"),
    )
    reference_moderation: ImageModeration = Field(
        default="",
        description="人物、服装和场景参考板的内容审核强度",
        json_schema_extra=_ui("参考板审核强度", "留空由服务商决定；auto 为标准过滤，low 为较宽松过滤。"),
    )
    reference_extra_params: dict[str, Any] = Field(
        default_factory=dict,
        description="人物、服装和场景参考板请求的额外 JSON 参数",
        json_schema_extra=_ui(
            "参考板额外参数",
            "仅补充请求体字段，不能覆盖模型、提示词、分辨率、质量、输出格式等插件管理字段。",
            example={"background": "opaque"},
        ),
    )
    request_timeout_seconds: float = Field(
        default=180.0,
        description="单次 HTTP 请求超时（秒）",
        json_schema_extra=_ui("请求超时（秒）", "等待单次模型请求完成的最长时间。"),
    )
    connect_timeout_seconds: float = Field(
        default=15.0,
        description="HTTP 建连超时（秒）",
        json_schema_extra=_ui("连接超时（秒）", "连接生图服务的最长等待时间。"),
    )
    max_response_kb: float = Field(
        default=32768.0,
        description="允许下载的单张结果上限（KB）",
        json_schema_extra=_ui("响应图片上限（KB）", "1 KB = 1024 B；超过此大小的单张结果会被拒绝下载。", step=0.01),
    )

    @field_validator("max_response_kb", mode="before")
    @classmethod
    def _validate_response_size(cls, value: Any) -> Any:
        kb_to_bytes(value)
        return value

    generation_max_retries: int = Field(
        default=0,
        description="生图失败后的最大重试次数",
        json_schema_extra=_ui("生图重试次数", "仅网络错误、429、5xx 会重试；默认 0，避免重复计费。"),
    )
    generation_retry_backoff_seconds: float = Field(
        default=1.0,
        description="生图重试之间的基础等待时间（秒）",
        json_schema_extra=_ui("重试等待（秒）", "指数退避的基础等待时间，上限 60 秒。"),
    )

    @field_validator(
        "generation_quality",
        "generation_output_format",
        "generation_moderation",
        "reference_quality",
        "reference_output_format",
        "reference_moderation",
        mode="wrap",
    )
    @classmethod
    def _preserve_empty_optional_image_options(cls, value: Any, handler: Any) -> Any:
        """Accept the persisted empty sentinel without exposing it as a Select choice."""

        return "" if value == "" else handler(value)

    @model_validator(mode="after")
    def _validate_generation_retry_settings(self) -> "OpenAISection":
        if not 0 <= self.generation_max_retries <= 5:
            raise ValueError("generation_max_retries 必须介于 0 和 5 之间")
        if not 0 <= self.generation_retry_backoff_seconds <= 60:
            raise ValueError("generation_retry_backoff_seconds 必须介于 0 和 60 秒之间")
        return self

    @field_validator("generation_size", "reference_size")
    @classmethod
    def _validate_image_size(cls, value: str) -> str:
        normalized = value.strip().lower()
        if normalized and normalized != "auto" and not _IMAGE_SIZE_RE.fullmatch(normalized):
            raise ValueError("图片分辨率必须留空、使用 auto 或填写 WIDTHxHEIGHT")
        return normalized

    @field_validator("generation_extra_params", "reference_extra_params")
    @classmethod
    def _validate_image_extra_params(cls, value: dict[str, Any]) -> dict[str, Any]:
        conflicts = sorted(key for key in value if key.strip().casefold() in _RESERVED_IMAGE_EXTRA_PARAMS)
        if conflicts:
            raise ValueError(f"额外参数不能覆盖插件管理字段：{', '.join(conflicts)}")
        try:
            json.dumps(value, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError("额外参数必须是可序列化的 JSON 对象") from exc
        return dict(value)

    @field_validator("generation_max_retries", "generation_retry_backoff_seconds", mode="before")
    @classmethod
    def _reject_boolean_retry_settings(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("生图重试设置不能使用布尔值")
        return value


class ModelTaskSection(PluginConfigBase):
    """MaiBot 辅助模型任务与请求参数。"""

    __ui_label__ = "MaiBot 辅助模型"
    __ui_icon__ = "psychology"
    tagging_task_name: str = Field(
        default="vlm", min_length=1, description="图库标签模型任务",
        json_schema_extra=_ui("图库标签", "填写 MaiBot 的视觉任务名。模型读取参考图并生成描述。"),
    )
    planning_task_name: str = Field(
        default="vlm", min_length=1, description="写真视觉策划模型任务",
        json_schema_extra=_ui("写真视觉策划", "填写 MaiBot 的多图视觉任务名。模型查看聊天与候选图并撰写提示词。"),
    )
    max_tokens: int = Field(
        default=4000, ge=256, le=16384, description="辅助模型输出长度上限",
        json_schema_extra=_ui("输出上限", "一次视觉策划或图库标签生成可输出的最大 token 数。"),
    )
    temperature: float = Field(
        default=0.1, ge=0, le=2, description="策划与标签生成温度",
        json_schema_extra=_ui("生成温度", "较低值让视觉策划和标签的结构更稳定。"),
    )
    rpc_timeout_seconds: float = Field(
        default=60.0, gt=0, le=300, description="单次辅助模型调用超时（秒）",
        json_schema_extra=_ui("模型超时（秒）", "适用于单次文本嵌入、视觉策划和图库标签请求。"),
    )

    @field_validator("rpc_timeout_seconds", mode="before")
    @classmethod
    def _reject_boolean_timeout(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("模型超时请填写秒数")
        return value


class ReferenceSection(PluginConfigBase):
    """参考图库的审核与入库配置。"""

    __ui_label__ = "参考图库"
    __ui_icon__ = "collections"
    auto_enable_generated_references: bool = Field(
        default=True,
        description="生成成功后是否立即启用新参考图",
        json_schema_extra=_ui("自动启用新参考图", "提取成功且标签有效时，立即允许新条目参与选择。"),
    )
    auto_review_generated_references: bool = Field(
        default=True,
        description="参考板生成后是否自动审核标签和可用资格",
        json_schema_extra=_ui(
            "自动审核参考图",
            "参考板生成或导入后由辅助视觉模型检查类别、标签完整性、置信度和场景私密资格；审核不通过的条目保留为待审核，不参与生图。",
        ),
    )
    review_min_confidence: float = Field(
        default=0.65,
        description="参考图自动审核最低置信度",
        json_schema_extra=_ui("自动审核最低置信度", "低于此值的自动标签会进入待审核状态。范围 0 到 1。"),
    )
    capacity_policy: Literal["reject", "evict_automatic"] = Field(
        default="reject",
        description="参考图库达到上限时的处理方式",
        json_schema_extra=_ui(
            "图库容量策略",
            "reject 保持现有图库容量。evict_automatic 腾出最早入库且空闲的自动素材。",
        ),
    )
    max_kb: float = Field(
        default=468.75,
        le=MAX_REFERENCE_KB,
        description="每张参考图压缩后的最大文件大小（KB）",
        json_schema_extra=_ui(
            "参考图大小上限（KB）",
            "入库时自动压缩到此大小以内，最大 500 KB。数值越小，文件越小，细节可能减少；1 KB = 1024 B。",
            step=0.01,
        ),
    )

    @field_validator("max_kb", mode="before")
    @classmethod
    def _validate_reference_size(cls, value: Any) -> Any:
        kb_to_bytes(value)
        if value > MAX_REFERENCE_KB:
            raise ValueError("参考图大小上限不能超过 500 KB")
        return value

    max_edge: int = Field(
        default=2048,
        description="参考图最长边上限",
        json_schema_extra=_ui("参考图最长边（像素）", "入库图片较长一边的最大像素数。"),
    )
    max_pixels: int = Field(
        default=40_000_000,
        description="解码时允许的最大像素数",
        json_schema_extra=_ui("解码像素上限", "超过此总像素的上传图会拒绝解码。"),
    )

    @model_validator(mode="before")
    @classmethod
    def _drop_legacy_planner_gallery_flag(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        migrated = dict(data)
        migrated.pop("planner_gallery_management_enabled", None)
        return migrated

    @field_validator("review_min_confidence")
    @classmethod
    def _validate_review_confidence(cls, value: float) -> float:
        if not math.isfinite(value) or not 0 <= value <= 1:
            raise ValueError("自动审核最低置信度必须位于 0 和 1 之间")
        return value


class TaskSection(PluginConfigBase):
    """持久化后台任务队列与结果清理配置。"""

    __ui_label__ = "任务队列"
    __ui_icon__ = "queue"
    worker_count: int = Field(
        default=1,
        description="后台任务 worker 数量",
        json_schema_extra=_ui("后台工作进程数", "并行处理生图和图库任务的数量；提高可能增加并发计费。"),
    )
    poll_interval_seconds: float = Field(
        default=0.5,
        description="队列轮询间隔",
        json_schema_extra=_ui("队列轮询间隔（秒）", "后台检查待处理任务的间隔。"),
    )
    result_retention_hours: int = Field(
        default=24,
        description="生图结果文件保留时长",
        json_schema_extra=_ui("结果保留（小时）", "投递完成后，非图库结果文件的保留时间。"),
    )
    metadata_retention_days: int = Field(
        default=30,
        description="任务元数据保留时长",
        json_schema_extra=_ui("任务记录保留（天）", "已结束任务元数据在数据库中的保留天数。"),
    )
    max_queue_size: int = Field(
        default=100,
        description="最大排队任务数",
        json_schema_extra=_ui("最大排队数", "待处理任务达到此数量后拒绝新提交。"),
    )


class StudioSection(PluginConfigBase):
    """拍摄资料、候选范围与图库容量。"""

    __ui_label__ = "拍摄与图库"
    __ui_icon__ = "camera"
    style: str = Field(
        default="自然光、生活化构图和写实质感", max_length=2000, description="默认拍摄风格",
        json_schema_extra=_ui("拍摄风格", "视觉策划优先采用本次拍摄指定的风格，其次采用这里的取向。"),
    )
    include_planner_context: bool = Field(
        default=True, description="将 MaiBot 记录的当前聊天交给视觉策划",
        json_schema_extra=_ui("传入聊天消息", "开启后使用最近的聊天文字，并允许视觉策划选用其中的图片。"),
    )
    include_tool_results: bool = Field(
        default=False, description="将当前聊天的 Planner 工具结果交给视觉策划",
        json_schema_extra=_ui("传入工具结果", "开启后使用当前聊天已进入 Planner 上下文的工具结果及可用图片。"),
    )
    include_personality: bool = Field(
        default=False, description="将 MaiBot 的人格设定交给视觉策划",
        json_schema_extra=_ui("传入人格设定", "开启后将人格设定用于取景、构图和表达。"),
    )
    reference_search_mode: Literal["embedding", "tags"] = Field(
        default="embedding", description="图库候选图的文本检索方式",
        json_schema_extra=_ui("图库文本检索", "embedding 使用 MaiBot 的默认嵌入任务，tags 按素材名称和有效标签匹配。"),
    )
    candidates_per_category: int = Field(
        default=3, ge=1, le=5, description="每类图库候选图的总上限",
        json_schema_extra=_ui("每类图库候选数量", "当天成片用过的图库图和本次检索结果共用每类名额。"),
    )
    daily_start_time: str = Field(
        default="04:00", pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$", description="拍摄日开始时刻（HH:MM）",
        json_schema_extra=_ui("每日开始时间", "按 MaiBot 运行时区划分拍摄日。"),
    )
    max_daily_photos: int = Field(
        default=1, ge=0, le=10, description="传入视觉策划的同一聊天当天成片数量",
        json_schema_extra=_ui("当天成片数量", "按发送时间取最近的照片。填 0 关闭当天成片资料。"),
    )
    max_outfit_references: int = Field(
        default=50, ge=1, le=2000, description="服装图库容量",
        json_schema_extra=_ui("服装容量", "服装图库允许保存的条目数。"),
    )
    max_scene_references: int = Field(
        default=50, ge=1, le=2000, description="场景图库容量",
        json_schema_extra=_ui("场景容量", "场景图库允许保存的条目数。"),
    )
    max_other_references: int = Field(
        default=50, ge=1, le=2000, description="其他图库容量",
        json_schema_extra=_ui("其他容量", "其他图库允许保存的条目数。"),
    )
    auto_backfill_outfit: bool = Field(
        default=False, description="从已发出的照片补充服装",
        json_schema_extra=_ui("服装自动补库", "本次允许使用服装参考图且最终未选中时，从已发出的成片中识别可复用的新服装。"),
    )
    auto_backfill_scene: bool = Field(
        default=False, description="从已发出的照片补充场景",
        json_schema_extra=_ui("场景自动补库", "本次允许使用场景参考图且最终未选中时，从已发出的成片中识别可复用的私密室内场景。"),
    )


class OutputSection(PluginConfigBase):
    """照片投递、Planner 通知与异常查询。"""

    __ui_label__ = "聊天投递"
    __ui_icon__ = "send"
    image_max_kb: float = Field(
        default=1024.0,
        description="发送图片的大小上限（KB），超过时自动压缩",
        json_schema_extra=_ui(
            "发送图片大小上限（KB）",
            "1 KB = 1024 B；不超过上限时原样发送，超过时自动降低 JPEG 质量并按需缩小尺寸，保留生成原图。",
            step=0.01,
        ),
    )

    @field_validator("image_max_kb", mode="before")
    @classmethod
    def _validate_delivery_size(cls, value: Any) -> Any:
        if kb_to_bytes(value) > 100 * 1024 * 1024:
            raise ValueError("发送图片大小上限不能超过 102400 KB")
        return value

    notify_planner: bool = Field(
        default=True,
        description="将拍摄结果交给 MaiBot Planner 处理",
        json_schema_extra=_ui("通知 Planner", "成片发送后，或明确的拍摄请求失败后，交由 MaiBot 接续对话。"),
    )
    notification_priority: str = Field(
        default="normal", description="Planner 对话请求的优先级",
        json_schema_extra=_ui("通知优先级", "填写传给 MaiBot 的对话请求优先级。", placeholder="normal"),
    )
    include_image_in_status: bool = Field(
        default=True,
        description="状态工具是否允许返回图片内容",
        json_schema_extra=_ui("状态可返回图片", "允许状态查询附带已生成图片供 Planner 观察。"),
    )


class LoggingSection(PluginConfigBase):
    """叠加在 MaiBot 宿主日志上的插件生命周期日志控制。"""

    __ui_label__ = "日志与诊断"
    __ui_icon__ = "receipt_long"
    enabled: bool = Field(
        default=True,
        description="是否输出插件生命周期日志",
        json_schema_extra=_ui("启用插件日志", "输出入队、生成、投递和失败等事件；不含密钥、完整提示词或图片。"),
    )
    minimum_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = Field(
        default="INFO",
        description="插件日志最低输出级别",
        json_schema_extra=_ui("日志最低级别", "日常用 INFO；DEBUG 更细，WARNING/ERROR 只留异常。"),
    )


class ToolTextSection(PluginConfigBase):
    brief: str = Field(description="工具简介", json_schema_extra=_tool_text_ui("简介", "显示在 Planner 的工具列表。"))
    detailed: str = Field(description="工具使用说明", json_schema_extra=_tool_text_ui("说明", "说明何时以及怎样调用工具。"))
    parameters: dict[str, str] = Field(
        default_factory=dict, description="工具参数的说明文字",
        json_schema_extra=_ui("参数说明", "用参数名指定显示给 Planner 的说明。"),
    )


class PromptSection(PluginConfigBase):
    """生图、参考图处理、辅助模型和 Planner 使用的全部提示词。"""

    __ui_label__ = "LLM 提示词"
    __ui_icon__ = "edit_note"

    generate_photo_tool: ToolTextSection = Field(default_factory=lambda: ToolTextSection(
        brief="拍一张照片发到当前聊天",
        detailed=(
            "当一张照片能自然接上话题时，主动拍一张。你可以分享眼前的见闻、此刻的生活，或把聊到的画面拍给对方看。"
            "照片拍好后会发到当前聊天。交谈按话题自然进行。"
        ),
        parameters={
            "description": (
                "写这次想拍什么，按需要交代地点、动作、视角、要让对方看到的细节和本次的变化。"
                "提到熟悉的人、衣物、物件或地点时沿用聊天里的称呼。外貌、穿搭和物件外观只写本次特意指定或要改变的特征。"
            ),
        },
    ), description="写真工具的简介、说明和参数文案",
        json_schema_extra=_ui("写真工具", "引导 Planner 在聊天中发起拍摄。"))
    task_status_tool: ToolTextSection = Field(default_factory=lambda: ToolTextSection(
        brief="排查照片拍摄或发送异常",
        detailed="当前聊天里的拍摄或发送出现异常，需要查明原因时调用。同一次异常只查询一次。",
        parameters={
            "task_id": "已知要排查的任务 ID 时填写。留空时查询当前聊天最近一次拍摄。",
            "include_image": "排查需要查看成片时填 true。",
        },
    ), description="状态工具的简介、说明和参数文案",
        json_schema_extra=_ui("状态工具", "说明何时查询照片任务以排查异常。"))
    status_messages: dict[str, str] = Field(
        default_factory=lambda: {
            "running": "正在准备照片。",
            "generated": "成片已生成，等待发送。",
            "sent": "成片已发到当前聊天。",
            "failed": "拍摄失败。",
            "cancelled": "这次拍摄已取消。",
        },
        description="Planner 查询时收到的任务状态说明",
        json_schema_extra=_ui("状态说明", "按任务状态填写查询结果。"),
    )
    planner_success: str = Field(
        default="写真任务 {task_id} 的成片已发到当前聊天。结合照片和刚才的话题决定是否接话。",
        description="成片发送后交给 Planner 的意图",
        json_schema_extra=_prompt_ui("成功通知", "引导 MaiBot 根据已发出的照片接续聊天。", "{task_id}"),
    )
    planner_failure: str = Field(
        default="写真任务 {task_id} 的拍摄结果为「{error}」。结合当时的拍摄意图和当前话题决定是否接话。",
        description="明确的拍摄请求失败后交给 Planner 的意图",
        json_schema_extra=_prompt_ui("失败通知", "引导 MaiBot 根据拍摄结果回应对方。", "{task_id}、{error}"),
    )
    planning_system: str = Field(
        default=(
            "你负责把拍摄意图转成一张照片。先根据本次要求和聊天资料确定主体、视角、构图和各元素的可见范围。"
            "当天成片用来了解你已经分享过什么。根据拍摄意图判断哪些特征自然延续、哪些需要变化。"
            "从有候选编号的图片中选择能呈现本次可见特征的素材，写明每张图控制的细节。"
            "人格设定供你理解拍摄者的视角和表达偏好。人物的具体外观由本次拍摄意图和所选参考图确定。"
        ),
        description="视觉策划的角色和任务",
        json_schema_extra=_prompt_ui("策划角色", "设定视觉策划如何利用拍摄意图和聊天资料。"),
    )
    planning_input: str = Field(
        default="本次拍摄意图\n{description}\n\n默认风格\n{style}\n\n选图资料\n{reference_brief}",
        description="视觉策划输入模板",
        json_schema_extra=_prompt_ui("策划输入", "编排拍摄意图、风格与选图资料。", "{description}、{style}、{reference_brief}"),
    )
    planning_context_heading: str = Field(
        default="当前聊天的消息和可用工具结果", description="聊天素材标题",
        json_schema_extra=_ui("上下文标题", "标明随本次请求送入视觉策划的聊天素材。"),
    )
    planning_personality_heading: str = Field(
        default="拍摄者的人格设定", description="人格设定标题",
        json_schema_extra=_ui("人格标题", "标明 MaiBot 的人格设定。"),
    )
    planning_candidate: str = Field(
        default="{category}参考图 {id}\n{description}",
        description="候选图说明模板",
        json_schema_extra=_prompt_ui("候选图说明", "编排每张候选图的标签。", "{category}、{id}、{description}"),
    )
    planning_source: str = Field(
        default="当天已经分享的照片，供观察已拍过的场景、穿搭和画面。需要延续可见特征时，可从这些照片中选图。",
        description="当天成片的说明",
        json_schema_extra=_prompt_ui("当天成片说明", "说明当天成片在视觉策划中的用途。"),
    )
    reference_usage: dict[str, str] = Field(
        default_factory=lambda: {
            "person": "人物参考还原取景中可辨认的身份特征。",
            "outfit": "服装参考还原可见的版型、颜色、材质与穿搭细节。",
            "scene": "场景参考还原取景中可见的空间布局、陈设与材质。光线按本次拍摄要求呈现。",
            "other": "物品参考还原可见的形状、材质与识别细节。",
        },
        description="按类别指导视觉策划使用参考图",
        json_schema_extra=_ui("参考图用途", "按类别说明参考图承载哪些细节。"),
    )
    planning_instructions: str = Field(
        default=(
            "写成一段生图模型可直接执行的画面描述。交代主体与动作、镜头、空间、光线和氛围。"
            "写明元素之间的关系和本次变化，把每处用图的引用标记与它要还原的可见特征写在一起。"
        ),
        min_length=1,
        description="视觉策划的写作要求",
        json_schema_extra=_tool_text_ui("视觉策划", "说明生成提示词应体现的画面特征。"),
    )
    negative_prompt: str = Field(
        default="", description="供应商支持时传送的统一负面提示词",
        json_schema_extra=_prompt_ui("负面提示词", "填写照片需要避开的画面特征。"),
    )

    backfill_inspection: str = Field(
        default=(
            "从已发出的这张照片找出细节清楚、能独立复用的素材。"
            "服装应能辨认整体版型、颜色和面料。场景应能辨认布局和固定陈设，适合收录卧室、浴室、客厅等私密室内空间。"
            "每类选出最适合复用的一个目标，并根据实际可见特征说明取舍。"
        ),
        min_length=1, description="从成片识别自动补库目标的视觉提示词",
        json_schema_extra=_prompt_ui("补库目标识别", "定义各类素材入选所需要的可见证据。"),
    )
    backfill_comparison: str = Field(
        default=(
            "判断目标与图库图片是否是同一素材。"
            "服装比对版型、配色、图案和可辨认的面料。场景比对空间布局、固定陈设和材质。"
            "将拍摄角度、光照和摆放变化视为同一素材的呈现差异。"
            "有对应的同一素材时判为 duplicate，有足够可见差异才判为 new，证据不足时判为 unclear。"
        ),
        min_length=1, description="判断成片目标与现有参考图是否为同一素材的视觉提示词",
        json_schema_extra=_prompt_ui("补库素材比对", "定义图库素材身份的比对依据。"),
    )
    backfill_extraction: str = Field(
        default=(
            "提取目标为{name}。原照片位置为{location}，可见特征为{appearance}。"
            "以该目标为主体，保留可见的结构、比例、颜色、纹理与关键细节。"
            "按以下说明整理目标的参考图。\n{layout_prompt}"
        ),
        min_length=1, description="自动补库时将视觉目标写入该类别提取指令的模板",
        json_schema_extra=_prompt_ui(
            "补库提取提示词", "结合目标及现有分类提取模板，设定参考图的内容与构图。",
            "{name}、{location}、{appearance}、{layout_prompt}",
        ),
    )
    backfill_verification: str = Field(
        default=(
            "对照成片素材和提取结果，确认提取结果的主体是指定目标。"
            "检查可见的结构、比例、配色、材质和识别特征。"
            "同一目标且可见特征一致时判为 match，主体或可见特征有实质差异时判为 mismatch，"
            "任一图的可见证据不足时判为 unclear。"
        ),
        min_length=1, description="对照成片与提取结果核验目标一致性的视觉提示词",
        json_schema_extra=_prompt_ui("补库结果核验", "定义提取结果与成片的对照准则。"),
    )

    extract_person: str = Field(
        default=(
            "将同一人物整理为 3×2 身份参考板。左列两格合为一张正面全身照。"
            "右侧四格展示正面、侧面、背面和面部特写。"
            "准确还原五官、发型、肤色、年龄感与面部轮廓。服装采用素灰色分体基础款，背景用纯色。"
        ),
        description="人物参考提取提示词",
        json_schema_extra=_prompt_ui(
            "人物参考提取提示词",
            "把上传的人物图整理成身份参考板。",
        ),
    )
    generate_person_from_personality: str = Field(
        default=(
            "根据以下人格和外貌设定绘制同一人物的 3×2 身份参考板。"
            "左列两格合为一张正面全身照。右侧四格展示正面、侧面、背面和面部特写。"
            "关注五官、发型、肤色、年龄感与面部轮廓。服装采用素灰色分体基础款，背景用纯色。\n"
            "昵称：{nickname}\n人格设定：{personality}\n外貌补充：{appearance_hint}"
        ),
        description="按人格设定生成人物参考板提示词",
        json_schema_extra=_prompt_ui(
            "按人格生成人物参考",
            "没有人物图时，按 MaiBot 人格生成身份参考板。",
            "{nickname}、{personality}、{appearance_hint}",
        ),
    )
    extract_outfit: str = Field(
        default=(
            "从输入照片中提取同一套服装参考图，生成 2×2 参考板：正面、侧面、背面和服装细节。"
            "准确呈现同一件服装的颜色、材质、版型与配件，以服装本身为主体，放在干净的中性色背景中。"
        ),
        description="服装参考提取提示词",
        json_schema_extra=_prompt_ui(
            "服装参考提取提示词",
            "从原图提取同一套服装，生成多角度参考板。",
        ),
    )
    extract_scene: str = Field(
        default="从输入照片中提取空场景参考图，生成 2×2 参考板：广角、多视角和平面图。",
        description="场景参考提取提示词",
        json_schema_extra=_prompt_ui(
            "场景参考提取提示词",
            "按原图的空间布局生成室内场景参考板。",
        ),
    )
    tag_person: str = Field(
        default="".join(
            (
                "请分析人物参考板并只输出符合 Schema 的 JSON：",
                '{{"appearance_summary":"","confidence":0}}。',
                "appearance_summary 描写五官、发型、肤色、年龄感和面部轮廓。"
                "confidence 填写 0 到 1 之间的小数。",
            )
        ),
        description="人物标签提示词",
        json_schema_extra=_prompt_ui(
            "人物自动标签",
            "分析人物参考板；只描述面部与身份，仅返回约定 JSON。",
        ),
    )
    tag_outfit: str = Field(
        default=(
            "请分析服装参考板并只输出符合 Schema 的 JSON："
            '{{"type":"","appearance_summary":"","wearing_scenes":[],"seasons":[],"styles":[],"confidence":0}}。'
            "从颜色、材质和版型描述服装。confidence 填写 0 到 1 之间的小数。"
        ),
        description="服装标签提示词",
        json_schema_extra=_prompt_ui(
            "服装自动标签",
            "从服装参考板提取类型、场景、季节和风格。",
        ),
    )
    tag_scene: str = Field(
        default=_DEFAULT_TAG_SCENE_PROMPT,
        description="场景标签提示词",
        json_schema_extra=_prompt_ui(
            "场景自动标签",
            "提取房间类型、私密资格和场景指纹；时间与光线由每次生图自行判断。",
        ),
    )
    extract_other: str = Field(
        default="提取主体物品，保留外形、颜色与材质，置于干净的中性色背景中。",
        description="独立物品参考图提取指令",
        json_schema_extra=_prompt_ui("物品参考图", "从来源图提取独立物品，保留外形、颜色与材质。"),
    )
    tag_other: str = Field(
        default=(
            '观察参考物品，输出 JSON：{{"type":"","appearance_summary":"",'
            '"uses":[],"styles":[],"confidence":0.0}}。描述颜色、造型、材质和预期用途。'
        ),
        description="其他参考图的视觉标签指令",
        json_schema_extra=_prompt_ui("物品自动标签", "描述物品外形、材质和用途，供图库检索。"),
    )



class PhotoPluginConfig(PluginConfigBase):
    """麦麦写真插件的完整配置。"""

    __ui_label__ = "麦麦写真配置"
    plugin: PluginSection = Field(default_factory=PluginSection, description="插件开关、命令与管理员权限")
    openai: OpenAISection = Field(default_factory=OpenAISection, description="OpenAI 兼容生图服务")
    model_tasks: ModelTaskSection = Field(default_factory=ModelTaskSection, description="MaiBot 辅助模型任务")
    references: ReferenceSection = Field(default_factory=ReferenceSection, description="参考图库与图片压缩")
    studio: StudioSection = Field(default_factory=StudioSection, description="拍摄资料、检索和图库容量")
    tasks: TaskSection = Field(default_factory=TaskSection, description="后台任务队列与清理策略")
    output: OutputSection = Field(default_factory=OutputSection, description="聊天投递和状态查询")
    logging: LoggingSection = Field(default_factory=LoggingSection, description="插件安全日志与诊断级别")
    prompts: PromptSection = Field(default_factory=PromptSection, description="写真策划、图库提取和标签指令")

    @model_validator(mode="before")
    @classmethod
    def _migrate_release_041(cls, value: Any) -> Any:
        """把 0.4.1 中可直接沿用的拍摄设置迁入新版配置。"""
        if not isinstance(value, dict):
            return value
        plugin = value.get("plugin", {})
        if not isinstance(plugin, dict) or plugin.get("config_version") != "1.9.2":
            return value

        migrated = dict(value)
        references = value.get("references", {})
        model_tasks = dict(value.get("model_tasks", {}))
        studio = dict(value.get("studio", {}))
        candidates = {
            "max_outfit_references": references.get("max_outfit_references"),
            "max_scene_references": references.get("max_scene_references"),
            "candidates_per_category": model_tasks.get("selection_candidate_limit_per_category"),
        }
        for name, setting in candidates.items():
            if type(setting) is not int:
                continue
            try:
                StudioSection.model_validate({name: setting})
            except ValidationError:
                continue
            studio[name] = setting

        # 保留符合新版取值范围的模型设置。
        for name in ("tagging_task_name", "max_tokens", "temperature", "rpc_timeout_seconds"):
            if name in model_tasks:
                try:
                    ModelTaskSection.model_validate({name: model_tasks[name]})
                except ValidationError:
                    model_tasks.pop(name)

        # 旧版对话意图和新版拍摄流程分别使用自己的提示词。
        prompts = dict(value.get("prompts", {}))
        prompts.pop("planner_success", None)
        prompts.pop("planner_failure", None)
        openai = dict(value.get("openai", {}))
        openai.pop("generation_extra_params", None)
        openai.pop("reference_extra_params", None)
        migrated.update(
            studio=studio, model_tasks=model_tasks, prompts=prompts, openai=openai,
            plugin={**plugin, "config_version": PluginSection.model_fields["config_version"].default},
        )
        return migrated


def config_to_dict(config: Any) -> dict[str, Any]:
    """Return a plain dictionary for SDK and test fallback instances."""

    if hasattr(config, "model_dump"):
        return config.model_dump(mode="python")
    if isinstance(config, dict):
        return dict(config)
    return {}
