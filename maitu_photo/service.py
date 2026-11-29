"""Application service for generation jobs, delivery, and reference jobs."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import os
import re
import tempfile
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from .backfill import BackfillObservation, BackfillReviewer, BackfillTarget, enabled_backfill_categories
from .compression import HARD_MAX_TARGET_BYTES, CompressionConfig, CompressionResult
from .config import PhotoPluginConfig, StudioSection
from .delivery import DeliveryImage, delivery_policy, prepare_delivery_image
from .gallery import (
    DuplicateReferenceError,
    ReferenceCapacityError,
    ReferenceGallery,
    ReferenceVersionConflictError,
    file_sha256,
)
from .llm_adapter import MaiBotLLMAdapter
from .logging_utils import PluginEventLogger, diagnostic_error, redact_text
from .models import (
    BACKFILL_CATEGORIES,
    ImageTask,
    ReferenceAsset,
    ReferenceCategory,
    TaskReference,
    TaskStatus,
    utc_now,
)
from .photo_history import shooting_day_start
from .planner import ToolResult, collect_context
from .prompts import PromptService, PromptTemplateError, render_photo_prompt
from .provider import GeneratedImage, OpenAICompatibleProvider, ProviderError
from .reference_service import (
    ReferencePrompts,
    ReferenceService,
    ReferenceServiceConfig,
)
from .runtime import InvocationContext, ReferenceJobContext
from .selection import PhotoReferenceInputs, ReferenceSelector
from .sizes import kb_to_bytes
from .storage import RecordNotFoundError, SQLiteStorage, StorageError
from .task_manager import TaskManager
from .task_trace import record_task, task_step


class PhotoStudioError(RuntimeError):
    pass


class PermissionDeniedError(PhotoStudioError):
    pass


class TaskAccessError(PhotoStudioError):
    pass


_PENDING_REFERENCE_FIELDS = ("continuity_reference_ids", "candidate_reference_ids")


class TaskPayloadStore:
    """Persist active queue payloads separately from retained task metadata."""

    def __init__(self, data_dir: Path | str) -> None:
        self.root = (Path(data_dir) / "queue").resolve()
        self.upload_root = (Path(data_dir) / "uploads").resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.upload_root.mkdir(parents=True, exist_ok=True)

    def put(self, task_id: str, payload: Mapping[str, Any]) -> Path:
        path = self._path(self.root, task_id, ".json")
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._atomic_write(path, data)
        return path

    def get(self, task_id: str) -> dict[str, Any]:
        path = self._path(self.root, task_id, ".json")
        if not path.is_file():
            raise PhotoStudioError(f"任务载荷不存在，无法继续: {task_id}")
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise PhotoStudioError(f"任务载荷损坏: {task_id}") from exc
        if not isinstance(value, dict):
            raise PhotoStudioError(f"任务载荷格式无效: {task_id}")
        return value

    def delete(self, task_id: str) -> None:
        self._path(self.root, task_id, ".json").unlink(missing_ok=True)

    def put_upload(self, task_id: str, data: bytes) -> Path:
        if not data:
            raise ValueError("上传图片为空")
        path = self._path(self.upload_root, task_id, ".bin")
        self._atomic_write(path, data)
        return path

    def get_upload(self, task_id: str) -> bytes:
        path = self._path(self.upload_root, task_id, ".bin")
        if not path.is_file():
            raise PhotoStudioError(f"任务上传图片不存在: {task_id}")
        return path.read_bytes()

    def delete_upload(self, task_id: str) -> None:
        self._path(self.upload_root, task_id, ".bin").unlink(missing_ok=True)

    @staticmethod
    def _path(root: Path, task_id: str, suffix: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{32}", task_id):
            raise ValueError("invalid task id")
        path = (root / f"{task_id}{suffix}").resolve()
        path.relative_to(root)
        return path

    @staticmethod
    def _atomic_write(path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", prefix=f".{path.name}.", suffix=".tmp", dir=path.parent, delete=False
            ) as handle:
                temporary = Path(handle.name)
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
            temporary = None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


class PhotoStudioService:
    """Coordinates persistent tasks without importing MaiBot host internals."""

    def __init__(self, ctx: Any, config: PhotoPluginConfig, data_dir: Path | str) -> None:
        self.ctx = ctx
        self.config = config
        self.data_dir = Path(data_dir).resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.results_dir = (self.data_dir / "results").resolve()
        self.results_dir.mkdir(parents=True, exist_ok=True)
        self.storage = SQLiteStorage(self.data_dir / "maitu.sqlite3")
        self.gallery = ReferenceGallery(self.storage)
        self.prompts = PromptService(config.prompts)
        self.llm = MaiBotLLMAdapter(
            ctx,
            rpc_timeout_seconds=config.model_tasks.rpc_timeout_seconds,
        )
        self.log = PluginEventLogger(
            getattr(ctx, "logger", None),
            enabled=config.logging.enabled,
            minimum_level=config.logging.minimum_level,
        )
        self.selector = ReferenceSelector(self.gallery, self.llm, config)
        self.backfill = BackfillReviewer(self.selector, self.run_image_work)
        self.payloads = TaskPayloadStore(self.data_dir)
        self._provider: OpenAICompatibleProvider | None = None
        self._image_workers: set[asyncio.Task[Any]] = set()
        self._closing = False
        # Gallery mutations share one lock across short-lived ReferenceService
        # instances. A separate job lock serializes reference operations (and
        # startup ingestion) without locking ordinary photo generation.
        self.reference_mutation_lock = asyncio.Lock()
        self._reference_job_lock = asyncio.Lock()
        self._reference_scan_task: asyncio.Task[dict[str, int]] | None = None
        self.tasks = TaskManager(
            self.storage,
            self._handle_task,
            worker_count=config.tasks.worker_count,
            poll_interval=config.tasks.poll_interval_seconds,
            max_queue_size=config.tasks.max_queue_size,
            logger=ctx.logger,
            event_logger=self.log,
        )

    async def start(self) -> None:
        cleanup = self.cleanup_expired()
        await self.tasks.start()
        self._reconcile_reference_receipts()
        self.log.info(
            "后台任务服务已启动",
            worker_count=self.config.tasks.worker_count,
            cleaned_results=cleanup["cleaned_results"],
            deleted_tasks=cleanup["deleted_tasks"],
        )
        if self._reference_scan_task is None:
            self._reference_scan_task = asyncio.create_task(
                self._run_startup_reference_scan(),
                name="maitu-reference-startup-scan",
            )

    async def close(self) -> None:
        self.log.info("后台任务服务开始关闭")
        self._closing = True
        scan_task = self._reference_scan_task
        self._reference_scan_task = None
        if scan_task is not None:
            if not scan_task.done():
                scan_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await scan_task
        await self.tasks.stop()
        if self._image_workers:
            await asyncio.gather(*self._image_workers, return_exceptions=True)
        if self._provider is not None:
            await self._provider.aclose()
            self._provider = None
        self.storage.close()
        self.log.info("后台任务服务已关闭")

    async def run_image_work(self, function: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """跟踪图片工作线程，取消或配置热更新必须等其退出后再关闭 SQLite。"""

        if self._closing:
            raise PhotoStudioError("插件正在更新，请稍后重试")
        work = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
        self._image_workers.add(work)
        try:
            return await asyncio.shield(work)
        except asyncio.CancelledError:
            await asyncio.gather(work, return_exceptions=True)
            raise
        finally:
            self._image_workers.discard(work)

    async def wait_for_startup_reference_scan(self) -> dict[str, int]:
        """Wait for the one-shot startup gallery scan, primarily for diagnostics."""

        task = self._reference_scan_task
        if task is None:
            return self._empty_reference_scan_result()
        return await asyncio.shield(task)

    async def scan_reference_folders(self) -> dict[str, int]:
        """Import unregistered files dropped directly into gallery folders.

        The managed UUID-named artifacts already recorded in SQLite are left
        untouched. Successful imports are copied through the normal compressed
        ingestion path and the original drop file is then removed.
        """

        async with self._reference_job_lock:
            return await self._scan_reference_folders_locked()

    async def _scan_reference_folders_locked(self) -> dict[str, int]:
        result = self._empty_reference_scan_result()
        registered_paths = self._registered_reference_paths()
        attempted_drops = self._startup_reference_attempts()

        for category in ReferenceCategory:
            directory = (self.data_dir / "references" / category.value).resolve()
            directory.mkdir(parents=True, exist_ok=True)
            try:
                candidates = sorted(directory.iterdir(), key=lambda path: path.name.casefold())
            except OSError as exc:
                result["errors"] += 1
                self.log.warning(
                    "启动扫描无法列出参考图目录",
                    category=category.value,
                    error_kind=_diagnostic_error(exc),
                )
                continue

            for candidate in candidates:
                if self._skip_reference_scan_candidate(candidate, registered_paths):
                    result["skipped"] += 1
                    continue
                result["scanned"] += 1

                if category == ReferenceCategory.PERSON:
                    current = self.gallery.get_person()
                    if current is not None:
                        result["person_conflicts"] += 1
                        self.log.warning(
                            "启动扫描保留人物参考图",
                            file_name=candidate.name,
                            existing_asset_id=current.id,
                        )
                        continue

                scan_task: ImageTask | None = None
                try:
                    raw_digest = await asyncio.to_thread(file_sha256, candidate)
                    existing = self.storage.find_reference_by_hash(category, raw_digest)
                    if existing is not None:
                        candidate.unlink(missing_ok=True)
                        result["duplicates"] += 1
                        self.log.info(
                            "启动扫描删除重复参考图",
                            file_name=candidate.name,
                            asset_id=existing.id,
                        )
                        continue

                    drop_key = (category.value, candidate.name, raw_digest)
                    if drop_key in attempted_drops:
                        # A previous crash may have happened after the tagging
                        # call was sent. Keep the drop for explicit admin retry;
                        # startup must not issue another paid call automatically.
                        result["skipped"] += 1
                        self.log.warning(
                            "启动扫描保留已尝试的参考图",
                            category=category.value,
                            file_name=candidate.name,
                        )
                        continue
                    scan_task = self._new_task(
                        kind="reference_import",
                        invocation=ReferenceJobContext(),
                        prompt_text=candidate.stem,
                        request={
                            "operation": "import",
                            "category": category.value,
                            "origin": "startup",
                            "delivery": "none",
                            "automatic": True,
                            "drop_name": candidate.name,
                            "drop_sha256": raw_digest,
                        },
                    )
                    # Run the original direct import, not a worker-wait loop:
                    # photo workers can already be awaiting this startup scan.
                    scan_task.status = TaskStatus.RUNNING
                    self.storage.create_task(scan_task)
                    reference_service = self._reference_service(
                        require_provider=False,
                        before_tag_request=lambda task=scan_task: self.storage.mark_task_request_started(task.id),
                        check_mutation=lambda task=scan_task: self._check_reference_mutation(task, {}),
                        after_persist=lambda asset, task=scan_task: self._record_reference_completion(task.id, asset),
                    )
                    with record_task(self.storage, scan_task.id, self.config.openai.api_key):
                        with task_step("启动时导入图库", 类别=category, 名称=candidate.stem):
                            asset = await reference_service.import_reference(
                                category,
                                candidate,
                                name=candidate.stem.strip() or f"startup-{category.value}",
                                source_task_id=scan_task.id,
                            )
                    attempted_drops.add(drop_key)
                    if candidate.resolve() != asset.reference_path.resolve():
                        candidate.unlink(missing_ok=True)
                    registered_paths.add(asset.reference_path.resolve())
                    result["imported"] += 1
                    self.log.info(
                        "启动扫描导入参考图",
                        file_name=candidate.name,
                        category=category.value,
                        asset_id=asset.id,
                        asset_status=asset.status.value,
                    )
                except DuplicateReferenceError as exc:
                    if scan_task is not None:
                        self.storage.set_task_status(
                            scan_task.id,
                            TaskStatus.FAILED,
                            error_message="startup reference conflict",
                        )
                    if category == ReferenceCategory.PERSON:
                        result["person_conflicts"] += 1
                        self.log.warning(
                            "启动扫描保留冲突的人物参考图",
                            file_name=candidate.name,
                        )
                    else:
                        try:
                            candidate.unlink(missing_ok=True)
                        except OSError as unlink_exc:
                            result["errors"] += 1
                            self.log.warning(
                                "启动扫描无法删除重复参考图",
                                file_name=candidate.name,
                                error_kind=_diagnostic_error(unlink_exc),
                            )
                            continue
                        result["duplicates"] += 1
                        self.log.info(
                            "启动扫描删除重复参考图",
                            file_name=candidate.name,
                            asset_id=exc.existing_id or "unknown",
                        )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - one bad drop must not stop startup
                    if scan_task is not None:
                        latest = self.storage.get_task(scan_task.id)
                        if latest is not None and latest.status not in {TaskStatus.SENT, TaskStatus.CANCELLED}:
                            self.storage.set_task_status(
                                scan_task.id,
                                TaskStatus.FAILED,
                                error_message=_safe_error(exc),
                            )
                    result["errors"] += 1
                    self.log.warning(
                        "启动扫描无法导入参考图",
                        category=category.value,
                        file_name=candidate.name,
                        error_kind=_diagnostic_error(exc),
                    )

        return result

    def _startup_reference_attempts(self) -> set[tuple[str, str, str]]:
        attempts: set[tuple[str, str, str]] = set()
        offset = 0
        while True:
            tasks = self.storage.list_tasks(limit=10_000, offset=offset)
            for task in tasks:
                if task.request.get("origin") == "startup" and (
                    task.paid_request_started or task.status == TaskStatus.SENT
                ):
                    attempts.add(
                        (
                            str(task.request.get("category") or ""),
                            str(task.request.get("drop_name") or ""),
                            str(task.request.get("drop_sha256") or ""),
                        )
                    )
            if len(tasks) < 10_000:
                return attempts
            offset += len(tasks)

    async def _run_startup_reference_scan(self) -> dict[str, int]:
        try:
            result = await self.scan_reference_folders()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - startup must survive scanner failure
            self.log.error("启动参考图扫描失败", error_kind=_diagnostic_error(exc))
            result = self._empty_reference_scan_result()
            result["errors"] = 1
        self.log.info("启动参考图扫描完成", **result)
        return result

    def _registered_reference_paths(self) -> set[Path]:
        paths: set[Path] = set()
        offset = 0
        while True:
            assets = self.storage.list_reference_assets(
                include_deleted=True,
                limit=10_000,
                offset=offset,
            )
            for asset in assets:
                reference_path = Path(asset.reference_path)
                if not reference_path.is_absolute():
                    reference_path = self.data_dir / reference_path
                paths.add(reference_path.resolve())
            if len(assets) < 10_000:
                break
            offset += len(assets)
        return paths

    @staticmethod
    def _skip_reference_scan_candidate(candidate: Path, registered_paths: set[Path]) -> bool:
        try:
            name = candidate.name.casefold()
            if name.startswith(".") or name.endswith((".tmp", ".part", ".crdownload")):
                return True
            if candidate.is_symlink() or not candidate.is_file():
                return True
            return candidate.resolve() in registered_paths
        except OSError:
            return True

    @staticmethod
    def _empty_reference_scan_result() -> dict[str, int]:
        return {
            "scanned": 0,
            "imported": 0,
            "duplicates": 0,
            "person_conflicts": 0,
            "skipped": 0,
            "errors": 0,
        }

    async def submit_photo(
        self,
        invocation: InvocationContext,
        *,
        description: str,
        tool_results: tuple[ToolResult, ...] = (),
    ) -> ImageTask:
        description = description.strip()
        settings = self.config.studio
        if not description or len(description) > 4000:
            raise ValueError("请用 1 至 4000 字描述本次拍摄意图。")
        requested_at = utc_now()
        day_start = shooting_day_start(requested_at, time.fromisoformat(settings.daily_start_time))
        sent_photos = self.storage.sent_photos(
            invocation.stream_id, min(day_start, requested_at - timedelta(days=1)), requested_at,
        )
        daily_photos = [photo for photo in sent_photos if photo.sent_at and photo.sent_at >= day_start]
        history = [self._capture_summary(photo) for photo in daily_photos[:settings.max_daily_photos]]
        items, images, chat_status = await collect_context(
            self.ctx, invocation.stream_id, before=requested_at, include_chat=settings.include_planner_context,
            tool_results=tool_results if settings.include_tool_results else (),
            photo_message_ids={
                photo.result_metadata["platform_message_id"] for photo in sent_photos
                if photo.result_metadata.get("platform_message_id")
            },
            photo_hashes={
                photo.result_metadata["delivery_sha256"] for photo in sent_photos
                if photo.result_metadata.get("delivery_sha256")
            },
        )
        personality = ""
        if settings.include_personality:
            _, personality = await self.load_host_identity()
        payload = {
            "description": description, "settings": settings.model_dump(), "history": history,
            "items": items, "images": images, "personality": personality,
        }
        return self._submit_generation(invocation, payload, day_start=day_start, chat_status=chat_status)

    def _capture_summary(self, photo: ImageTask) -> dict[str, Any]:
        uses = []
        attachments = photo.result_metadata.get("image_attachments")
        if attachments is not None:
            for pick in attachments:
                for role in pick["roles"] or ["构图与视角"]:
                    uses.append({
                        "role": role, "label": pick["label"], "usage": pick["usage"], "asset_id": pick["asset_id"],
                    })
        else:
            for ref in self.storage.list_task_references(photo.id):
                asset = self.storage.get_reference_asset(ref.asset_id) if ref.asset_id else None
                uses.append({
                    "role": ref.role, "label": asset.name if asset else ref.role,
                    "usage": ref.selection_metadata.get("usage", ""), "asset_id": ref.asset_id,
                })
        return {
            "task_id": photo.id, "time": photo.sent_at.astimezone().isoformat(timespec="seconds"),
            "summary": photo.prompt_summary, "uses": uses,
        }

    def submit_reference_job(
        self,
        invocation: InvocationContext,
        *,
        operation: str,
        category: ReferenceCategory | str | None = None,
        name: str = "",
        image: bytes | None = None,
        asset_id: str = "",
        manual_tags: Mapping[str, Any] | None = None,
        parent_task_id: str | None = None,
        automatic: bool = False,
        backfill_target: BackfillTarget | None = None,
        personality: str = "",
        nickname: str = "",
        appearance_hint: str = "",
        size: str = "",
    ) -> ImageTask:
        automatic_backfill = bool(automatic and parent_task_id)
        return self._queue_reference_job(
            invocation,
            payload={
                "operation": operation,
                "category": ReferenceCategory(category).value if category is not None else "",
                "name": name.strip(),
                "asset_id": asset_id.strip(),
                "manual_tags": dict(manual_tags or {}),
                "automatic": bool(automatic),
                "automatic_backfill": automatic_backfill,
                "backfill_target": backfill_target.model_dump() if backfill_target is not None else None,
                "origin": "automatic" if automatic else "qq",
                "delivery": "none" if automatic_backfill else "qq",
                "personality": personality.strip(),
                "nickname": nickname.strip(),
                "appearance_hint": appearance_hint.strip(),
                "size": size.strip(),
            },
            image=image,
            parent_task_id=parent_task_id,
        )

    def submit_webui_reference_job(
        self,
        *,
        operation: str,
        category: ReferenceCategory | str = "",
        name: str = "",
        image: bytes | None = None,
        asset_id: str = "",
        batch_id: str = "",
        request_id: str = "",
        expected_version: str = "",
        person_version: str = "",
        appearance_hint: str = "",
        source_metadata: Mapping[str, Any] | None = None,
        personality: str = "",
        nickname: str = "",
    ) -> ImageTask:
        """Queue an authenticated server-side gallery job with no chat delivery.

        The API owns authorization, confirmation and upload normalization. This
        synchronous method can participate in its request-receipt transaction.
        Versions are checked again by the worker before paid calls and commit.
        """

        operation = operation.strip().casefold()
        category_value = ReferenceCategory(category).value if category else ""
        asset_id = asset_id.strip()
        if operation in {"retag", "regenerate", "replace"}:
            if not asset_id or not expected_version.strip():
                raise ValueError("现有参考图任务必须提供 asset_id 和 expected_version")
            target = self.gallery.require(asset_id)
            if category_value and target.category.value != category_value:
                raise ValueError("参考图任务分类与目标不一致")
            category_value = target.category.value
        if operation == "generate_person":
            category_value = ReferenceCategory.PERSON.value
            if self.gallery.get_person() is not None:
                raise PhotoStudioError("已有人物参考图，不能再次从人格生成人物")
            if not personality.strip():
                raise PhotoStudioError("未能读取 MaiBot 人格设定，无法生成人物参考图")
        if not category_value:
            raise ValueError("参考图任务缺少 category")
        if category_value == ReferenceCategory.PERSON.value and not person_version.strip():
            raise ValueError("人物参考图任务必须提供 person_version")
        if operation in {"import", "extract", "replace"} and not image:
            raise ValueError("参考图任务缺少上传图片")
        return self._queue_reference_job(
            ReferenceJobContext(),
            payload={
                "operation": operation,
                "category": category_value,
                "name": name.strip(),
                "asset_id": asset_id,
                "batch_id": batch_id.strip(),
                "request_id": request_id.strip(),
                "expected_version": expected_version.strip(),
                "person_version": person_version.strip(),
                "automatic": False,
                "origin": "webui",
                "delivery": "none",
                "appearance_hint": appearance_hint.strip(),
                "personality": personality.strip(),
                "nickname": nickname.strip(),
                "source_compression": dict(source_metadata or {}),
            },
            image=image,
        )

    def _queue_reference_job(
        self,
        invocation: InvocationContext | ReferenceJobContext,
        *,
        payload: Mapping[str, Any],
        image: bytes | None = None,
        parent_task_id: str | None = None,
    ) -> ImageTask:
        payload = dict(payload)
        operation = str(payload["operation"]).strip().casefold()
        if operation not in {"extract", "import", "retag", "regenerate", "replace", "generate_person"}:
            raise ValueError(f"不支持的参考图任务: {operation}")
        payload["operation"] = operation
        request = {
            key: payload[key]
            for key in (
                "operation",
                "category",
                "automatic",
                "origin",
                "delivery",
                "asset_id",
                "batch_id",
                "request_id",
                "expected_version",
                "person_version",
            )
            if key in payload
        }
        task = self._new_task(
            kind=f"reference_{operation}",
            invocation=invocation,
            prompt_text=str(payload.get("name") or payload.get("asset_id") or operation),
            request=request,
            parent_task_id=parent_task_id,
        )
        payload["name"] = payload.get("name") or f"{payload['category']}-{task.id[:8]}"
        try:
            if image is not None:
                self.payloads.put_upload(task.id, image)
                payload["has_upload"] = True
            self.payloads.put(task.id, payload)
            with self.storage.transaction():
                queued = self.tasks.submit(task)
                with record_task(self.storage, task.id, self.config.openai.api_key), task_step(
                    "接收图库任务", 操作=operation, 类别=payload["category"], 来源任务=parent_task_id,
                ):
                    pass
            self.log.info(
                "参考图任务已入队",
                task_id=queued.id,
                kind=queued.kind,
                operation=operation,
                category=payload["category"],
                stream_id=queued.stream_id,
                automatic=bool(payload.get("automatic")),
                origin=payload["origin"],
                parent_task_id=parent_task_id,
            )
            return queued
        except Exception:
            self.payloads.delete(task.id)
            self.payloads.delete_upload(task.id)
            raise

    def ensure_reference_idle(self, asset_id: str) -> None:
        """保护正在执行的引用和管理作业。"""
        asset = self.gallery.require(asset_id)
        offset = 0
        while True:
            tasks = self.storage.list_tasks(
                statuses=(TaskStatus.QUEUED, TaskStatus.RUNNING, TaskStatus.GENERATED),
                limit=10_000, offset=offset,
            )
            for task in tasks:
                if task.kind == "photo":
                    if any(
                        asset_id in task.request.get(key, ())
                        for key in ("fixed_reference_ids", *_PENDING_REFERENCE_FIELDS)
                    ):
                        raise ValueError("参考图正在被生图任务使用。")
                    if any(item.asset_id == asset_id for item in self.storage.list_task_references(task.id)):
                        raise ValueError("参考图正在被生图任务使用。")
                elif task.kind.startswith("reference_"):
                    self._guard_reference_target(task, asset)
            if len(tasks) < 10_000:
                return
            offset += len(tasks)

    def _reference_guard_payload(self, task: ImageTask) -> dict[str, Any]:
        try:
            return self.payloads.get(task.id)
        except PhotoStudioError as exc:
            raise ValueError("请先处理该分类未完成的作业。") from exc

    def _guard_reference_target(self, task: ImageTask, asset: ReferenceAsset) -> None:
        operation = str(task.request.get("operation") or task.kind.removeprefix("reference_"))
        target = task.request.get("asset_id") or ""
        category = task.request.get("category") or ("person" if operation == "generate_person" else "")
        person_version = task.request.get("person_version") or ""
        if (
            (operation in {"replace", "retag", "regenerate"} and not target)
            or (operation in {"import", "extract"} and not category)
            or (category == "person" and task.request.get("origin") == "webui" and not person_version)
        ):
            payload = self._reference_guard_payload(task)
            target = target or payload.get("asset_id") or ""
            category = category or payload.get("category") or ""
            person_version = person_version or payload.get("person_version") or ""
        if not isinstance(target, str) or not isinstance(person_version, str):
            raise ValueError("参考图有未完成的作业，载荷无效，请先处理后再修改")
        if target.strip() == asset.id or person_version.partition(":")[0] == asset.id:
            raise ValueError("参考图有未完成的作业，请完成后再修改")
        if category == "person" and asset.category == ReferenceCategory.PERSON:
            # Legacy QQ/startup imports replace the singleton without storing
            # its ID. WebUI jobs bind it through person_version instead.
            if task.request.get("origin") != "webui":
                raise ValueError("参考图有未完成的作业，请完成后再修改")
            if person_version != "none" and not re.fullmatch(r"[0-9a-f]{32}:.+", person_version):
                raise ValueError("参考图有未完成的作业，人物版本无法确认，请先处理后再修改")
        if operation in {"replace", "retag", "regenerate"} and not target:
            raise ValueError("参考图有未完成的作业，目标无法确认，请先处理后再修改")
        if operation not in {"replace", "retag", "regenerate", "import", "extract", "generate_person"} or (
            operation in {"import", "extract"} and category not in {item.value for item in ReferenceCategory}
        ):
            raise ValueError("参考图有未完成的作业，目标无法确认，请先处理后再修改")

    def get_task_for(
        self,
        invocation: InvocationContext,
        task_id: str = "",
        *,
        is_admin: bool = False,
    ) -> ImageTask | None:
        if task_id.strip():
            task = self.storage.get_task(task_id.strip())
        elif is_admin:
            task = self.storage.latest_task(invocation.scope_key)
        else:
            task = self.storage.latest_photo(invocation.scope_key)
        if task is not None and task.scope_key != invocation.scope_key and not is_admin:
            raise TaskAccessError("不能查看其他聊天的任务")
        return task

    def task_result(
        self,
        invocation: InvocationContext,
        task_id: str = "",
        *,
        include_image: bool = False,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        task = self.get_task_for(invocation, task_id, is_admin=is_admin)
        if task is None:
            return {"success": False, "content": "当前聊天没有图片任务"}
        references = self.storage.list_task_references(task.id)
        result: dict[str, Any] = {
            "success": True,
            "task_id": task.id,
            "kind": task.kind,
            "status": task.status.value,
            "created_at": task.created_at.isoformat(),
            "updated_at": task.updated_at.isoformat(),
            "error": task.error_message,
            "references": [
                {
                    "role": item.role,
                    "asset_id": item.asset_id,
                    "source": item.selection_source,
                    "fallback_reason": item.fallback_reason,
                }
                for item in references
            ],
        }
        if message := self.config.prompts.status_messages.get(task.status.value):
            result["content"] = message
        if include_image:
            if not self.config.output.include_image_in_status:
                raise TaskAccessError("配置已禁止状态工具返回图片")
            if task.result_path and task.result_path.is_file():
                image = self.prepare_task_image(task)
                result["content_items"] = [
                    {
                        "type": "image",
                        "data": base64.b64encode(image.data).decode("ascii"),
                        "mime_type": image.media_type,
                        "name": f"{task.id}.jpg" if image.media_type == "image/jpeg" else task.result_path.name,
                        "description": f"任务 {task.id} 的生成结果",
                    }
                ]
        return result

    def retry_task(self, task_id: str) -> ImageTask:
        task = self.storage.get_task(task_id)
        if task is None:
            raise RecordNotFoundError(f"task not found: {task_id}")
        if task.status not in {TaskStatus.FAILED, TaskStatus.CANCELLED}:
            raise StorageError("请选择失败或已取消的任务")
        if task.result_metadata.get("delivery_state") == "awaiting_receipt":
            raise StorageError("投递回执待确认，请在聊天中查看成片")
        if task.kind.startswith("reference_"):
            if task.status == TaskStatus.SENT or task.result_metadata.get("completed"):
                raise StorageError("参考图任务已经完成，不能作为通知任务重试")
            payload = self.payloads.get(task.id)
            if payload.get("has_upload") and not (self.payloads.upload_root / f"{task.id}.bin").is_file():
                raise StorageError("任务上传图片已清理，无法重试")
            task.result_metadata.pop("notification_retry", None)
        elif task.result_path is None or not task.result_path.is_file():
            if task.kind in {"image", "scene_photo"}:
                raise StorageError("请在聊天中重新发起拍摄，获取当前拍摄资料。")
            if not (self.payloads.root / f"{task.id}.json").is_file():
                raise StorageError("请重新发起拍摄，原任务的策划资料已清理。")
        task.status = TaskStatus.QUEUED
        task.error_message = None
        task.paid_request_started = False
        with self.storage.transaction():
            self.storage.update_task(task)
            with record_task(self.storage, task.id, self.config.openai.api_key), task_step("重新入队"):
                pass
        self.tasks.wake()
        self.log.info(
            "任务已重新入队",
            task_id=task.id,
            kind=task.kind,
            stream_id=task.stream_id,
        )
        return task

    def cancel_task(self, task_id: str) -> ImageTask:
        task = self.storage.get_task(task_id)
        if task is None:
            raise RecordNotFoundError(f"task not found: {task_id}")
        if task.terminal:
            raise StorageError("任务已经结束")
        task.status = TaskStatus.CANCELLED
        task.error_message = "cancelled by administrator"
        with self.storage.transaction():
            self.storage.update_task(task)
            with record_task(self.storage, task.id, self.config.openai.api_key), task_step("取消任务"):
                pass
            if task.kind.startswith("reference_"):
                self._complete_reference_receipts(task)
        self.payloads.delete(task.id)
        self.payloads.delete_upload(task.id)
        self.log.info("任务已取消", task_id=task.id, kind=task.kind, stream_id=task.stream_id)
        return task

    def cleanup_expired(self, *, now: datetime | None = None) -> dict[str, int]:
        """Apply result and metadata retention without touching gallery files."""

        current = now or utc_now()
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        result_before = current - timedelta(hours=self.config.tasks.result_retention_hours)
        metadata_before = current - timedelta(days=self.config.tasks.metadata_retention_days)
        cleaned_results = 0
        deleted_tasks = 0
        tasks = self.storage.list_tasks(limit=10_000)
        for task in tasks:
            children = self.storage.list_tasks(parent_task_id=task.id, limit=10_000)
            children_finished = all(child.terminal for child in children)
            if task.terminal and task.updated_at <= metadata_before and children_finished:
                self.payloads.delete(task.id)
                self.payloads.delete_upload(task.id)
                if task.result_path is not None:
                    task.result_path.unlink(missing_ok=True)
                self._delivery_path(task.id).unlink(missing_ok=True)
                if self.storage.delete_task(task.id):
                    deleted_tasks += 1
                continue
            if (
                task.status == TaskStatus.SENT
                and task.result_path is not None
                and task.updated_at <= result_before
                and children_finished
            ):
                task.result_path.unlink(missing_ok=True)
                self._delivery_path(task.id).unlink(missing_ok=True)
                task.result_path = None
                task.result_metadata["result_cleaned_at"] = current.isoformat()
                self.storage.update_task(task)
                cleaned_results += 1
        result = {"cleaned_results": cleaned_results, "deleted_tasks": deleted_tasks}
        if cleaned_results or deleted_tasks:
            self.log.info("过期任务已清理", **result)
        return result

    def _submit_generation(
        self,
        invocation: InvocationContext,
        payload: Mapping[str, Any],
        *,
        day_start: datetime,
        chat_status: str,
    ) -> ImageTask:
        task = self._new_task(
            kind="photo", invocation=invocation, prompt_text=payload["description"],
            request={"origin": "qq"},
        )
        try:
            self.payloads.put(task.id, payload)
            with self.storage.transaction():
                queued = self.tasks.submit(task)
                with record_task(self.storage, task.id, self.config.openai.api_key), task_step(
                    "接收拍摄意图", 拍摄意图=payload["description"],
                    拍摄日起点=day_start.astimezone().isoformat(timespec="minutes"),
                    当天成片数=len(payload["history"]), 聊天消息接口=chat_status,
                    聊天消息数=sum(item["source"] == "chat" for item in payload["items"]),
                    工具结果数=sum(item["source"] == "tool" for item in payload["items"]),
                    上下文图片数=len(payload["images"]), 人格设定=bool(payload["personality"]),
                ):
                    pass
            self.log.info(
                "生图任务已入队",
                task_id=queued.id,
                kind=queued.kind,
                stream_id=queued.stream_id,
                scope_key=queued.scope_key,
                prompt_hash=queued.prompt_hash[:12],
            )
            return queued
        except Exception:
            self.payloads.delete(task.id)
            raise

    def _new_task(
        self,
        *,
        kind: str,
        invocation: InvocationContext | ReferenceJobContext,
        prompt_text: str,
        request: Mapping[str, Any] | None = None,
        parent_task_id: str | None = None,
    ) -> ImageTask:
        prompt = str(prompt_text or "").strip()
        task_request = dict(request or {})
        if kind in {"photo", "scene_photo", "image"}:
            task_request["output_compression"] = delivery_policy(self.config.output)
        return ImageTask(
            kind=kind,
            scope_key=invocation.scope_key,
            user_id=invocation.user_id or None,
            stream_id=invocation.stream_id,
            group_id=invocation.group_id,
            prompt_summary=_prompt_summary(prompt),
            prompt_hash=hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
            prompt_version=self._prompt_version(kind),
            request=task_request,
            parent_task_id=parent_task_id,
        )

    async def _handle_task(self, claimed: ImageTask) -> None:
        task = self.storage.get_task(claimed.id)
        if task is None or task.status == TaskStatus.CANCELLED:
            self.log.debug("跳过已取消或不存在的任务", task_id=claimed.id)
            return
        self.log.info(
            "任务开始处理",
            task_id=task.id,
            kind=task.kind,
            stream_id=task.stream_id,
            status=task.status.value,
        )
        with record_task(self.storage, task.id, self.config.openai.api_key):
            await self._run_recorded_task(task)

    async def _run_recorded_task(self, task: ImageTask) -> None:
        try:
            with task_step("开始处理", 任务类型=task.kind, 复用已有成片=bool(task.result_path)):
                pass
            if task.kind.startswith("reference_"):
                if task.status == TaskStatus.SENT or task.result_metadata.get("completed"):
                    task.result_metadata.pop("notification_retry", None)
                    with self.storage.transaction():
                        task = self.storage.set_task_status(
                            task.id,
                            TaskStatus.SENT,
                            result_metadata=task.result_metadata,
                        )
                        self._complete_reference_receipts(task)
                    self._cleanup_reference_payload(task.id)
                    return
            if task.kind == "notification_retry" or task.result_metadata.get("notification_retry"):
                with task_step("归档旧版投递通知"):
                    task.result_metadata.pop("notification_retry", None)
                    self.storage.set_task_status(task.id, TaskStatus.SENT, result_metadata=task.result_metadata)
                return
            if task.kind in {"image", "scene_photo", "photo"}:
                if not (task.result_metadata.get("image_sent") or (task.result_path and task.result_path.is_file())):
                    await self._generate_photo(task)
                latest = self.storage.get_task(task.id)
                if latest is not None:
                    await self._deliver(latest)
                    await self._backfill_after_delivery(latest.id)
                return
            if task.kind.startswith("reference_"):
                await self._process_reference_task(task)
                return
            raise PhotoStudioError(f"未知任务类型: {task.kind}")
        except Exception as exc:
            latest = self.storage.get_task(task.id)
            if latest is not None and latest.status != TaskStatus.CANCELLED:
                error = _safe_error(exc)
                with self.storage.transaction():
                    latest = self.storage.set_task_status(task.id, TaskStatus.FAILED, error_message=error)
                    if task.kind.startswith("reference_"):
                        self._complete_reference_receipts(latest)
                    with task_step("记录任务结果", 任务状态="失败") as step:
                        step["错误类别"] = _diagnostic_error(exc)
                        if isinstance(exc, (PhotoStudioError, ProviderError)):
                            step["详情"] = error
                self.log.error(
                    "任务处理失败",
                    task_id=task.id,
                    kind=task.kind,
                    stream_id=task.stream_id,
                    error_kind=_diagnostic_error(exc),
                )
                if task.kind in {"image", "scene_photo", "photo"}:
                    await self._notify_planner(latest)

    async def _generate_photo(self, task: ImageTask) -> None:
        with task_step("读取拍摄资料") as step:
            payload = self.payloads.get(task.id)
            settings = StudioSection.model_validate(payload["settings"])
            inputs = PhotoReferenceInputs.from_payload(payload)
            plan = payload.get("plan")
            history = payload.get("history", [])
            images = payload.get("images", {})
            provider = self._provider_instance()
            await self.wait_for_startup_reference_scan()
            step.update({"拍摄设置": settings.model_dump(), "已有策划": plan is not None})
        if plan is None:
            include = {
                "chat": settings.include_planner_context and self.config.studio.include_planner_context,
                "tool": settings.include_tool_results and self.config.studio.include_tool_results,
            }
            items = [item for item in payload.get("items", []) if include[item["source"]]]
            if "items" not in payload and include["chat"] and task.stream_id:
                items, images, _ = await collect_context(
                    self.ctx, task.stream_id, before=task.created_at, include_chat=True, tool_results=(),
                    photo_message_ids=set(), photo_hashes=set(),
                )
            candidates = await self.selector.candidates(
                description=payload["description"], inputs=inputs,
                limit=settings.candidates_per_category, style=settings.style,
            )
            current = self.storage.get_task(task.id)
            if current is None or current.status == TaskStatus.CANCELLED:
                return
            current.request["candidate_reference_ids"] = [asset.id for asset in candidates]
            self.storage.update_task(current)
            history_paths = {}
            for capture in history:
                photo = self.storage.get_task(capture["task_id"])
                if photo and photo.stream_id == task.stream_id and photo.result_path:
                    history_paths[photo.id] = photo.result_path
            person_allowed = settings.include_personality and self.config.studio.include_personality
            plan, originals = await self.selector.plan(
                description=payload["description"], items=items, context_images=images,
                history=history, history_paths=history_paths,
                personality=payload.get("personality", "") if person_allowed else "",
                candidates=candidates, inputs=inputs, style=settings.style, image_work=self.run_image_work,
            )
            if self._task_cancelled(task.id):
                return
            for key in ("items", "context_items", "images", "personality"):
                payload.pop(key, None)
            payload.update(plan=plan, selected_originals=originals)
            self.payloads.put(task.id, payload)
        elif "attachments" not in plan:
            plan = self._queued_photo_plan(task, plan, inputs)

        if self._task_cancelled(task.id):
            return
        picks = plan["attachments"]
        paths = {}
        for pick in picks:
            if pick["source"] == "gallery":
                asset = self.gallery.require(pick["asset_id"])
                if asset.category not in pick["roles"] or not asset.is_selectable or asset.sha256 != pick["sha256"]:
                    raise PhotoStudioError(f"参考图 {asset.id} 已变更，请重新发起拍摄。")
                paths[pick["marker"]] = asset.reference_path
            elif pick["source"] == "queued_source":
                source = self.storage.get_task(pick["photo_id"])
                if source is None or source.stream_id != task.stream_id or source.result_path is None:
                    raise PhotoStudioError("任务记录中的来源成片已过期。")
                paths[pick["marker"]] = source.result_path
        with task_step("读取生图参考图") as step:
            reference_images, numbers = await self.run_image_work(
                self._read_photo_attachments, picks, paths, payload.get("selected_originals", {}),
            )
            attachment_log = [
                {key: pick[key] for key in ("source", "label", "roles", "usage", "asset_id", "photo_id")}
                | {"number": numbers[pick["marker"]]} for pick in picks
            ]
            step["用图"] = attachment_log
            step["图片字节数"] = [len(image) for image in reference_images]
        try:
            prompt = render_photo_prompt(plan["prompt_template"], numbers) if "prompt_template" in plan else plan["prompt"]
        except PromptTemplateError as exc:
            raise PhotoStudioError(str(exc)) from exc
        references = {
            role: {"id": pick["asset_id"], "usage": pick["usage"], "source": pick["source"]}
            for pick in attachment_log for role in pick["roles"]
        }
        metadata = {
            "generation": "photo", "references": references, "image_attachments": attachment_log,
            "planning_completed": True, "backfill_allowed": plan["backfill_allowed"],
        }
        with self.storage.transaction():
            for role, choice in references.items():
                self.storage.record_task_reference(TaskReference(
                    task_id=task.id, role=role, asset_id=choice["id"] or None,
                    selection_source=choice["source"], selection_metadata={"usage": choice["usage"]},
                ))
            current = self._merge_task_metadata(task.id, **metadata)
            for field in _PENDING_REFERENCE_FIELDS:
                current.request.pop(field, None)
            self.storage.update_task(current)
        if self._task_cancelled(task.id):
            return
        self.storage.mark_task_request_started(task.id)
        with task_step("生成照片", 模型=self.config.openai.generation_model, 提示词=prompt) as step:
            generated = await provider.generate(
                prompt, images=reference_images or None,
                model=self.config.openai.generation_model or None,
                size=payload.get("size") or self.config.openai.generation_size or None,
                negative_prompt=self.config.prompts.negative_prompt or None,
                quality=self.config.openai.generation_quality or None,
                output_format=self.config.openai.generation_output_format or None,
                moderation=self.config.openai.generation_moderation or None,
                extra=self.config.openai.generation_extra_params or None,
                mode=self.config.openai.generation_mode,
            )
            step.update({"格式": generated.media_type, "字节数": len(generated.data)})
        if self._task_cancelled(task.id):
            self.payloads.delete(task.id)
            return
        with task_step("保存成片"):
            result_path = self._save_result(task.id, generated)
            self.storage.set_task_status(
                task.id, TaskStatus.GENERATED, result_path=result_path,
                result_metadata={**metadata, "media_type": generated.media_type},
            )
            self.gallery.record_usage({pick["asset_id"] for pick in picks if pick["asset_id"]})
            self.payloads.delete(task.id)

    def _queued_photo_plan(
        self, task: ImageTask, plan: dict[str, Any], inputs: PhotoReferenceInputs,
    ) -> dict[str, Any]:
        """按已入队计划保存的类别标记恢复附件顺序。"""
        references = plan["references"]
        picks = []
        for role in ReferenceCategory:
            if choice := references.get(role):
                asset = self.gallery.require(choice["id"])
                picks.append({
                    "marker": role.value, "source": "gallery", "label": asset.name, "roles": [role.value],
                    "usage": choice["usage"], "sha256": choice["sha256"], "asset_id": asset.id, "photo_id": "",
                })
        if usage := plan.get("source_use"):
            picks.append({
                "marker": "source", "source": "queued_source", "label": "来源成片", "roles": [],
                "usage": usage, "sha256": "", "asset_id": "", "photo_id": task.parent_task_id or "",
            })
        return dict(plan, attachments=picks, backfill_allowed=plan.get("backfill_allowed", [
            role for role in BACKFILL_CATEGORIES if role not in inputs.omitted and role not in references
        ]))

    @staticmethod
    def _read_photo_attachments(
        picks: list[dict[str, Any]], paths: Mapping[str, Path], originals: Mapping[str, str],
    ) -> tuple[list[bytes], dict[str, int]]:
        images = []
        numbers = {}
        digests: dict[str, int] = {}
        for pick in picks:
            marker = pick["marker"]
            expected = pick["sha256"]
            if path := paths.get(marker):
                data = path.read_bytes()
            else:
                data = base64.b64decode(originals[expected], validate=True)
            digest = hashlib.sha256(data).hexdigest()
            if expected and digest != expected:
                raise PhotoStudioError(f"参考图 {marker} 已变更，请重新发起拍摄。")
            if digest not in digests:
                images.append(data)
                digests[digest] = len(images)
            numbers[marker] = digests[digest]
        return images, numbers

    @staticmethod
    def _delivery_allowed(task: ImageTask) -> bool:
        return bool(task.stream_id) and not (
            task.request.get("delivery") == "none"
            or task.request.get("origin") in {"webui", "startup"}
            or task.scope_key == "webui:gallery"
        )

    async def _deliver(self, task: ImageTask) -> None:
        latest = self.storage.get_task(task.id)
        if latest is None or latest.status == TaskStatus.CANCELLED or not self._delivery_allowed(latest):
            return
        if latest.result_metadata.get("image_sent"):
            await self._notify_planner(self.storage.set_task_status(task.id, TaskStatus.SENT))
            return
        with task_step("准备发送图片") as step:
            if latest.result_metadata.get("delivery_state") == "awaiting_receipt":
                raise PhotoStudioError("投递回执待确认，请在聊天中查看成片")
            if latest.result_path is None or not latest.result_path.is_file():
                raise PhotoStudioError("成片文件已过期")
            image = await self.run_image_work(self.prepare_task_image, latest)
            step.update({"格式": image.media_type, "字节数": len(image.data)})
        if self._task_cancelled(task.id):
            return
        image_base64 = base64.b64encode(image.data).decode("ascii")
        with task_step("发送聊天照片") as step:
            self._merge_task_metadata(task.id, delivery_state="awaiting_receipt")
            receipt = await self.ctx.send.image(
                image_base64, latest.stream_id, return_details=True, sync_to_maisaka_history=True,
            )
            sent = bool(receipt.get("sent")) if isinstance(receipt, Mapping) else bool(receipt)
            if not sent:
                self._merge_task_metadata(task.id, delivery_state="failed", image_sent=False, delivery_failed=True)
                raise PhotoStudioError("聊天照片发送失败")
            message_id = str(receipt.get("message_id") or "") if isinstance(receipt, Mapping) else ""
            with self.storage.transaction():
                latest = self._merge_task_metadata(
                    task.id, delivery_state="sent", image_sent=True, delivery_failed=False,
                    platform_message_id=message_id or None, delivery_sha256=hashlib.sha256(image.data).hexdigest(),
                )
                if latest.status != TaskStatus.CANCELLED:
                    latest = self.storage.set_task_status(task.id, TaskStatus.SENT)
            step["投递回执"] = "已发送"
        self.log.info("聊天照片已发送", task_id=task.id, stream_id=latest.stream_id)
        await self._notify_planner(latest)

    async def _notify_planner(self, task: ImageTask) -> None:
        if (
            not self.config.output.notify_planner or not self._delivery_allowed(task)
            or task.kind not in {"photo", "image", "scene_photo"}
            or task.status not in {TaskStatus.SENT, TaskStatus.FAILED}
        ):
            return
        metadata = task.result_metadata
        sent = task.status == TaskStatus.SENT
        if sent:
            if not metadata.get("image_sent") or task.planner_notified_at is not None:
                return
            fact = "成片已发送到当前聊天"
            context_key = "planner_context_appended"
        else:
            if metadata.get("delivery_state") == "awaiting_receipt":
                return
            if metadata.get("failure_planner_notified_at") or metadata.get("failure_notice_sent"):
                return
            fact = "成片未能发送到当前聊天" if task.result_path else "这次拍摄未能生成成片"
            context_key = "failure_context_appended"
        outcome = task.status.value
        visible = f"写真任务 {task.id} 已结束。{fact}。"
        try:
            if not metadata.get(context_key):
                with task_step("追加 Planner 上下文", 内容=visible):
                    result = await self.ctx.maisaka.context.append(
                        stream_id=task.stream_id,
                        segments=[{"type": "text", "content": visible}],
                        visible_text=visible,
                        source_kind="plugin:maitu.photo-studio",
                        message_id=f"maitu:{task.id}:{outcome}",
                    )
                    if not result.get("success"):
                        raise PhotoStudioError("MaiBot 未接收写真任务上下文")
                    self._merge_task_metadata(task.id, **{context_key: True})
            prompt_name = "planner_success" if sent else "planner_failure"
            reason = f"maitu_image_{outcome}"
            intent = self.prompts.render(prompt_name, task_id=task.id, error=fact)
            with task_step("请求 Planner 继续对话", 触发原因=reason, 提示词=intent):
                result = await self.ctx.maisaka.proactive.trigger(
                    stream_id=task.stream_id,
                    intent=intent,
                    reason=reason,
                    priority=self.config.output.notification_priority,
                    metadata={"plugin_id": "maitu.photo-studio", "task_id": task.id, "kind": task.kind},
                )
                if not result.get("success"):
                    raise PhotoStudioError("MaiBot 未接收写真任务的对话请求")
                with self.storage.transaction():
                    current = self.storage.get_task(task.id)
                    if current is None:
                        return
                    if sent:
                        current.planner_notified_at = utc_now()
                    else:
                        current.result_metadata["failure_planner_notified_at"] = utc_now().isoformat()
                    current.result_metadata.pop("notification_error", None)
                    self.storage.update_task(current)
        except Exception as exc:
            self._merge_task_metadata(task.id, notification_error=_safe_error(exc))
            self.log.warning("写真任务未能通知 Planner", task_id=task.id, error_kind=_diagnostic_error(exc))

    async def _process_reference_task(self, task: ImageTask) -> None:
        async with self._reference_job_lock:
            await self._execute_reference_task(task)

    async def _execute_reference_task(self, task: ImageTask) -> None:
        payload = self.payloads.get(task.id)
        operation = str(payload.get("operation") or "")
        category_text = str(payload.get("category") or "")
        category = ReferenceCategory(category_text) if category_text else None
        self._check_reference_mutation(task, payload)
        automatic_backfill = bool(payload.get("automatic_backfill"))
        if automatic_backfill and category not in enabled_backfill_categories(self.config.studio):
            self._skip_backfill(task, "此类别的自动补库已关闭。")
            return
        self.log.info(
            "开始处理参考图任务",
            task_id=task.id,
            stream_id=task.stream_id,
            operation=operation,
            category=category_text or None,
            automatic=bool(payload.get("automatic")),
        )

        def check_mutation() -> None:
            self._check_reference_mutation(task, payload)

        def mark_reference_request_started() -> None:
            check_mutation()
            self.storage.mark_task_request_started(task.id)

        # Import and retag only need the MaiBot tagging model. Both paid model
        # boundaries are persisted, including uploads with tagging but no image
        # provider, so restart never blindly repeats a billable request.
        service = self._reference_service(
            require_provider=operation in {"extract", "regenerate", "generate_person"},
            before_provider_request=mark_reference_request_started,
            before_tag_request=mark_reference_request_started,
            check_mutation=check_mutation,
            after_persist=lambda asset: self._record_reference_completion(task.id, asset),
        )
        asset: ReferenceAsset
        if operation == "generate_person":
            personality = str(payload.get("personality") or "").strip()
            if not personality and task.request.get("origin") != "webui":
                personality = await self._host_personality_text()
            if not personality:
                raise PhotoStudioError("未能读取 MaiBot 人格设定，无法生成人物参考图")
            asset = await service.generate_person_from_personality(
                name=str(payload.get("name") or "人物参考"),
                personality=personality,
                nickname=str(payload.get("nickname") or "").strip(),
                appearance_hint=str(payload.get("appearance_hint") or "").strip(),
                replace_person=False,
                source_task_id=task.id,
                generation_prompt=self.config.prompts.generate_person_from_personality,
                size=str(payload.get("size") or ""),
            )
        elif operation in {"extract", "import", "replace"}:
            if category is None:
                raise ValueError("参考图任务缺少 category")
            source = self.payloads.get_upload(task.id)
            prepared_source = self._prepared_reference_source(task, payload, source)
            old_id = str(payload.get("asset_id") or "")
            if operation == "replace" and old_id:
                if self.gallery.require(old_id).category != category:
                    raise ValueError("替换参考图分类不一致")
            common = {
                "name": str(payload.get("name") or ""),
                "replace_person": category == ReferenceCategory.PERSON,
                "manual_tags": _mapping(payload.get("manual_tags")),
                "source_task_id": task.id,
                "prepared_source": prepared_source,
                "replaces_asset_id": old_id if operation == "replace" and old_id else None,
            }
            if operation == "extract":
                extraction_prompt = ""
                verify_extraction = None
                if automatic_backfill:
                    target = await self._prepare_backfill(
                        task, payload, category, source, service, mark_reference_request_started,
                    )
                    if target is None:
                        return
                    common["name"] = target.name
                    extraction_prompt = self.backfill.extraction_prompt(
                        target, service.config.prompts.extraction_for(category),
                    )

                    async def verify_extraction(source_image: bytes, reference_image: bytes) -> None:
                        check_mutation()
                        await self.backfill.verify(category, target, source_image, reference_image)

                asset = await service.extract_reference(
                    category,
                    source,
                    size=str(payload.get("size") or ""),
                    automatic_backfill=automatic_backfill,
                    extraction_prompt=extraction_prompt,
                    verify_extraction=verify_extraction,
                    **common,
                )
            else:
                asset = await service.import_reference(category, source, **common)
        elif operation == "retag":
            asset = await service.retag_reference(str(payload.get("asset_id") or ""))
        elif operation == "regenerate":
            asset = await service.regenerate_reference(
                str(payload.get("asset_id") or ""),
                source_task_id=task.id,
                size=str(payload.get("size") or ""),
            )
        else:
            raise ValueError(f"未知参考图任务操作: {operation}")
        self._cleanup_reference_payload(task.id)
        self.log.info(
            "参考图任务完成",
            task_id=task.id,
            stream_id=task.stream_id,
            asset_id=asset.id,
            category=asset.category.value,
            asset_status=asset.status.value,
        )
        latest = self.storage.get_task(task.id) or task
        if not bool(payload.get("automatic")) and self._delivery_allowed(latest):
            try:
                sent = await self.ctx.send.text(
                    f"参考图任务 {task.id} 已完成：{asset.category.value}/{asset.id}，状态 {asset.status.value}",
                    task.stream_id,
                )
                self._merge_task_metadata(task.id, admin_notification_sent=bool(sent))
            except Exception as exc:
                self._merge_task_metadata(task.id, admin_notification_error=_safe_error(exc))
                self.log.warning(
                    "参考图任务管理员通知失败",
                    task_id=task.id,
                    error_kind=_diagnostic_error(exc),
                )

    async def _prepare_backfill(
        self,
        task: ImageTask,
        payload: Mapping[str, Any],
        category: ReferenceCategory,
        source: bytes,
        service: ReferenceService,
        before_request: Callable[[], None],
    ) -> BackfillTarget | None:
        try:
            with task_step("检查自动补库容量", 类别=category) as step:
                evictions = self.gallery.capacity_evictions(
                    category, limit=service.config.max_references[category],
                    policy=service.config.capacity_policy, automatic_backfill=True,
                )
                step["可腾出容量的素材"] = [asset.id for asset in evictions]
        except ReferenceCapacityError:
            self._skip_backfill(task, "此类别的图库容量已用完。")
            return None

        if payload.get("backfill_target") is None:
            before_request()
            observation = (await self.backfill.inspect(source, [category]))[category]
            target = observation.target
            if target is None:
                self._skip_backfill(task, observation.reason)
                return None
        else:
            target = BackfillTarget.model_validate(payload["backfill_target"])

        comparison = await self.backfill.compare(
            category, target, source, used_reference_id=str(payload.get("backfill_reference_id", "")),
            before_request=before_request,
        )
        if comparison.outcome == "new":
            return target
        if comparison.outcome == "duplicate":
            with self.storage.transaction():
                self._record_reference_completion(task.id, self.gallery.require(comparison.reference_id))
            self._cleanup_reference_payload(task.id)
        else:
            self._skip_backfill(task, comparison.reason)
        return None

    def _skip_backfill(self, task: ImageTask, reason: str) -> None:
        self.storage.set_task_status(
            task.id, TaskStatus.SENT,
            result_metadata={**task.result_metadata, "completed": True, "backfill_skipped": True},
        )
        with task_step("跳过自动补库", 原因=reason):
            pass
        self._cleanup_reference_payload(task.id)

    def _check_reference_mutation(self, task: ImageTask, payload: Mapping[str, Any]) -> None:
        latest = self.storage.get_task(task.id)
        if latest is None or latest.status == TaskStatus.CANCELLED:
            raise PhotoStudioError("参考图任务已取消或不存在")
        if latest.request.get("origin") != "webui":
            return
        operation = str(payload.get("operation") or "")
        category = str(payload.get("category") or "")
        if operation in {"replace", "retag", "regenerate"}:
            expected = str(latest.request.get("expected_version") or "")
            target = self.gallery.require(str(latest.request.get("asset_id") or ""))
            if not expected or target.updated_at.isoformat() != expected:
                raise ReferenceVersionConflictError("参考图已变更，请刷新后重新确认")
            if target.category.value != category:
                raise ReferenceVersionConflictError("参考图分类已变更，请刷新后重新确认")
        if category == ReferenceCategory.PERSON.value:
            current = self.gallery.get_person()
            version = f"{current.id}:{current.updated_at.isoformat()}" if current is not None else "none"
            if not latest.request.get("person_version") or latest.request["person_version"] != version:
                raise ReferenceVersionConflictError("人物参考图已变更，请刷新后重新确认")
            if operation == "generate_person" and current is not None:
                raise PhotoStudioError("已有人物参考图，不能再次从人格生成人物")

    @staticmethod
    def _prepared_reference_source(
        task: ImageTask,
        payload: Mapping[str, Any],
        data: bytes,
    ) -> CompressionResult | None:
        metadata = _mapping(payload.get("source_compression"))
        if task.request.get("origin") != "webui" or not metadata:
            return None
        if metadata.get("sha256") != hashlib.sha256(data).hexdigest() or len(data) > HARD_MAX_TARGET_BYTES:
            raise PhotoStudioError("任务上传图片校验失败")
        fields = (
            "sha256",
            "width",
            "height",
            "format",
            "content_type",
            "quality",
            "original_width",
            "original_height",
            "original_size",
            "iterations",
        )
        return CompressionResult(data=data, **{key: metadata[key] for key in fields if key in metadata})

    def _record_reference_completion(self, task_id: str, asset: ReferenceAsset) -> None:
        """Called by ReferenceService inside the gallery's commit transaction."""

        task = self.storage.get_task(task_id)
        if task is None or task.status == TaskStatus.CANCELLED:
            raise PhotoStudioError("参考图任务已取消或不存在")
        task = self.storage.set_task_status(
            task_id,
            TaskStatus.SENT,
            result_metadata={
                **task.result_metadata,
                "completed": True,
                "asset_id": asset.id,
                "asset_category": asset.category.value,
                "asset_status": asset.status.value,
                "duplicate": task.kind != "reference_retag" and asset.source_task_id != task_id,
                "delivery_required": False,
            },
        )
        self._complete_reference_receipts(task)
        with task_step("登记图库素材", 素材=asset.id, 类别=asset.category, 图库状态=asset.status,
                       复用已有素材=task.result_metadata["duplicate"]):
            pass

    def _complete_reference_receipts(self, task: ImageTask) -> None:
        if task.status == TaskStatus.SENT:
            response = {
                "success": True,
                "task_id": task.id,
                "status": "sent",
                "asset_id": task.result_metadata.get("asset_id", ""),
                "asset_status": task.result_metadata.get("asset_status", ""),
                "duplicate": bool(task.result_metadata.get("duplicate")),
            }
        elif task.status in {TaskStatus.FAILED, TaskStatus.CANCELLED}:
            response = {
                "success": False,
                "task_id": task.id,
                "status": task.status.value,
                "error": (
                    "任务已取消"
                    if task.status == TaskStatus.CANCELLED
                    else "参考图任务失败，请检查日志并重新确认后重试"
                ),
            }
        else:
            return
        self.storage.complete_requests_for_task(task.id, response)

    def _reconcile_reference_receipts(self) -> None:
        offset = 0
        while True:
            tasks = self.storage.list_tasks(
                statuses=(TaskStatus.SENT, TaskStatus.FAILED, TaskStatus.CANCELLED),
                limit=10_000,
                offset=offset,
            )
            for task in tasks:
                if task.kind.startswith("reference_"):
                    with self.storage.transaction():
                        self._complete_reference_receipts(task)
                    if task.status == TaskStatus.SENT:
                        self._cleanup_reference_payload(task.id)
            if len(tasks) < 10_000:
                return
            offset += len(tasks)

    def _cleanup_reference_payload(self, task_id: str) -> None:
        for delete in (self.payloads.delete, self.payloads.delete_upload):
            try:
                delete(task_id)
            except OSError as exc:
                # A successful DB commit must not become a failed/retryable
                # generation because best-effort queue-file cleanup failed.
                self.log.warning("参考图任务载荷清理失败", task_id=task_id, error_kind=_diagnostic_error(exc))

    def _reference_service(
        self,
        *,
        require_provider: bool = True,
        before_provider_request: Callable[[], None] | None = None,
        before_tag_request: Callable[[], None] | None = None,
        after_persist: Callable[[ReferenceAsset], None] | None = None,
        check_mutation: Callable[[], None] | None = None,
    ) -> ReferenceService:
        compression = CompressionConfig(
            target_bytes=kb_to_bytes(self.config.references.max_kb),
            max_edge=int(self.config.references.max_edge),
            max_pixels=int(self.config.references.max_pixels),
        )
        prompts = ReferencePrompts(
            extract_person=self.config.prompts.extract_person,
            generate_person_from_personality=self.config.prompts.generate_person_from_personality,
            extract_outfit=self.config.prompts.extract_outfit,
            extract_scene=self.config.prompts.extract_scene,
            extract_other=self.config.prompts.extract_other,
            tag_person=self.prompts.render("tag_person"),
            tag_outfit=self.prompts.render("tag_outfit"),
            tag_scene=self.prompts.render("tag_scene"),
            tag_other=self.prompts.render("tag_other"),
        )
        return ReferenceService(
            gallery=self.gallery,
            provider=self._provider_instance() if require_provider else self._provider,
            llm=self.llm,
            data_dir=self.data_dir,
            mutation_lock=self.reference_mutation_lock,
            before_provider_request=before_provider_request,
            before_tag_request=before_tag_request,
            after_persist=after_persist,
            check_mutation=check_mutation,
            config=ReferenceServiceConfig(
                compression=compression,
                prompts=prompts,
                auto_enable_generated_references=self.config.references.auto_enable_generated_references,
                auto_review_generated_references=self.config.references.auto_review_generated_references,
                review_min_confidence=self.config.references.review_min_confidence,
                max_references={
                    "person": 1,
                    "outfit": self.config.studio.max_outfit_references,
                    "scene": self.config.studio.max_scene_references,
                    "other": self.config.studio.max_other_references,
                },
                capacity_policy=self.config.references.capacity_policy,
                tagging_task_name=self.config.model_tasks.tagging_task_name,
                tagging_temperature=self.config.model_tasks.temperature,
                tagging_max_tokens=self.config.model_tasks.max_tokens,
                reference_model=self.config.openai.reference_model,
                reference_mode=self.config.openai.reference_mode,
                extraction_size=self.config.openai.reference_size,
                extraction_quality=self.config.openai.reference_quality,
                extraction_output_format=self.config.openai.reference_output_format,
                extraction_moderation=self.config.openai.reference_moderation,
                extraction_extra_params=self.config.openai.reference_extra_params,
                prompt_version=self.config.plugin.config_version,
            ),
        )

    def _provider_instance(self) -> OpenAICompatibleProvider:
        if self._provider is None:
            if not self.config.openai.base_url.strip():
                raise PhotoStudioError("尚未配置 OpenAI 兼容 Base URL")
            if not self.config.openai.api_key.strip():
                raise PhotoStudioError("尚未配置 OpenAI 兼容 API Key")
            self._provider = OpenAICompatibleProvider(
                self.config.openai.base_url,
                self.config.openai.api_key,
                mode=self.config.openai.generation_mode,
                generation_model=self.config.openai.generation_model,
                extraction_model=self.config.openai.reference_model,
                timeout=self.config.openai.request_timeout_seconds,
                connect_timeout=self.config.openai.connect_timeout_seconds,
                max_response_bytes=kb_to_bytes(self.config.openai.max_response_kb),
                max_retries=self.config.openai.generation_max_retries,
                retry_backoff_seconds=self.config.openai.generation_retry_backoff_seconds,
                logger=self.log,
            )
        return self._provider

    async def _backfill_after_delivery(self, task_id: str) -> None:
        parent = self.storage.get_task(task_id)
        if parent is None or parent.status != TaskStatus.SENT or parent.result_path is None:
            return
        metadata = parent.result_metadata
        if not metadata.get("image_sent") or metadata.get("backfill_started"):
            return
        if "backfill_allowed" in metadata:
            allowed = metadata["backfill_allowed"]
        elif "backfill_omit" in metadata:
            allowed = set(BACKFILL_CATEGORIES).difference(metadata["backfill_omit"])
        else:
            return
        selected_categories = metadata["references"].keys()
        categories = sorted(
            role for role in enabled_backfill_categories(self.config.studio)
            if role in allowed and role not in selected_categories
        )
        if not categories:
            return

        try:
            with task_step("安排自动补库", 类别=categories) as step:
                self._merge_task_metadata(parent.id, backfill_started=True, backfill_task_ids=[])
                result = await self.run_image_work(parent.result_path.read_bytes)
                observations = await self.backfill.inspect(result, categories)
                task_ids = self._schedule_backfill_tasks(parent, result, observations)
                step["补库任务"] = task_ids
        except Exception as exc:
            self.log.warning("自动补库检查失败", task_id=task_id, error_kind=_diagnostic_error(exc))

    def _schedule_backfill_tasks(
        self, parent: ImageTask, result: bytes, observations: Mapping[ReferenceCategory, BackfillObservation],
    ) -> list[str]:
        invocation = InvocationContext(
            stream_id=parent.stream_id or "",
            scope_key=parent.scope_key,
            user_id=parent.user_id or "",
            group_id=parent.group_id,
            message_id="",
            message={},
        )
        task_ids = []
        for category, observation in observations.items():
            if observation.target is None:
                continue
            try:
                with task_step("创建补库任务", 类别=category, 目标=observation.target.model_dump()) as step:
                    queued = self.submit_reference_job(
                        invocation,
                        operation="extract",
                        category=category,
                        name=observation.target.name,
                        image=result,
                        parent_task_id=parent.id,
                        automatic=True,
                        backfill_target=observation.target,
                    )
                    task_ids.append(queued.id)
                    step["任务 ID"] = queued.id
                    self._merge_task_metadata(parent.id, backfill_task_ids=task_ids)
            except Exception as exc:
                self.log.error(
                    "自动补充参考图任务创建失败",
                    task_id=parent.id,
                    category=category.value,
                    error_kind=_diagnostic_error(exc),
                )
        return task_ids

    def _delivery_path(self, task_id: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{32}", task_id):
            raise PhotoStudioError("任务 ID 无效")
        return self.results_dir / f"{task_id}.delivery.jpg"

    def prepare_image(self, path: Path, media_type: str = "image/jpeg") -> DeliveryImage:
        """管理员参考图使用当前设置，调用方需在工作线程执行。"""

        return prepare_delivery_image(path.read_bytes(), media_type, delivery_policy(self.config.output))

    def prepare_task_image(self, task: ImageTask) -> DeliveryImage:
        """按入队快照准备投递图；仅操作已生成结果，绝不调用模型。"""

        if task.result_path is None or not task.result_path.is_file():
            raise PhotoStudioError("生成结果文件不存在")
        policy = task.request.get("output_compression", {"enabled": False})
        data = task.result_path.read_bytes()
        media_type = str(task.result_metadata.get("media_type") or "image/jpeg")
        source_hash = hashlib.sha256(data).hexdigest()
        cached = task.result_metadata.get("output_image", {})
        output_path = self._delivery_path(task.id)
        if cached.get("source_sha256") == source_hash and cached.get("policy") == policy:
            if not cached.get("compressed"):
                return DeliveryImage(data, str(cached.get("media_type") or media_type), cached)
            if cached.get("compressed") and output_path.is_file():
                encoded = output_path.read_bytes()
                if hashlib.sha256(encoded).hexdigest() == cached.get("sha256"):
                    return DeliveryImage(encoded, "image/jpeg", cached)
        try:
            image = prepare_delivery_image(data, media_type, policy)
        except ValueError:
            self._merge_task_metadata(task.id, compression_failed=True)
            raise
        metadata = {
            **image.metadata,
            "policy": dict(policy),
            "source_sha256": source_hash,
            "sha256": hashlib.sha256(image.data).hexdigest(),
            "media_type": image.media_type,
        }
        if image.metadata["compressed"]:
            TaskPayloadStore._atomic_write(output_path, image.data)
        self._merge_task_metadata(task.id, output_image=metadata, compression_failed=False)
        return DeliveryImage(image.data, image.media_type, metadata)

    def _save_result(self, task_id: str, generated: GeneratedImage) -> Path:
        suffix = {
            "image/png": ".png",
            "image/webp": ".webp",
            "image/gif": ".gif",
        }.get(generated.media_type.casefold(), ".jpg")
        path = (self.results_dir / f"{task_id}{suffix}").resolve()
        path.relative_to(self.results_dir)
        TaskPayloadStore._atomic_write(path, generated.data)
        return path

    def _merge_task_metadata(self, task_id: str, **values: Any) -> ImageTask:
        with self.storage.transaction():
            task = self.storage.get_task(task_id)
            if task is None:
                raise RecordNotFoundError(f"task not found: {task_id}")
            task.result_metadata.update(values)
            return self.storage.update_task(task)

    def _task_cancelled(self, task_id: str) -> bool:
        current = self.storage.get_task(task_id)
        return current is None or current.status == TaskStatus.CANCELLED

    def _prompt_version(self, kind: str) -> str:
        text = self.config.prompts.planning_instructions if kind == "photo" else kind
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
        return f"{self.config.plugin.config_version}:{kind}:{digest}"

    async def load_host_identity(self) -> tuple[str, str]:
        """Read MaiBot nickname and personality from host config."""

        getter = getattr(getattr(self.ctx, "config", None), "get", None)
        if getter is None:
            return "", ""
        nickname = str(await getter("bot.nickname", "") or "").strip()
        personality = str(await getter("personality.personality", "") or "").strip()
        return nickname, personality

    async def _host_personality_text(self) -> str:
        nickname, personality = await self.load_host_identity()
        return "\n".join(part for part in (nickname, personality) if part)


def _prompt_summary(value: str, limit: int = 120) -> str:
    normalized = " ".join(value.split())
    return normalized if len(normalized) <= limit else normalized[: limit - 1] + "…"


def _mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _safe_error(error: BaseException) -> str:
    if isinstance(error, ProviderError):
        return str(error)[:1000]
    return redact_text(error, limit=1000) or type(error).__name__


def _diagnostic_error(error: BaseException) -> str:
    """Return a stable error category suitable for logs without response text."""

    return diagnostic_error(error)


__all__ = [
    "PermissionDeniedError",
    "PhotoStudioError",
    "PhotoStudioService",
    "TaskAccessError",
    "TaskPayloadStore",
]
