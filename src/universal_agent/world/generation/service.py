"""图像 / 视频生成服务：异步任务登记、provider 调用与产物落盘。

provider 约定（OpenAI 风格的最小契约，只描述本服务实际会用到的字段）：

- 提交：`POST {base_url}/images/generations`（视频为 `/videos/generations`），
  `Authorization: Bearer <api_key>`，JSON 体 `{model, prompt}`（可选 `size` / `seconds` /
  `negative_prompt`）。
- 同步结果：响应含 `data[0].url` 或 `data[0].b64_json`（或顶层 `url` / `b64_json` 等
  常见别名），直接下载/解码落盘。
- 异步任务：响应含 `id` / `task_id` / `request_id` / `job_id`，随后
  `GET {base_url}/{images|videos}/generations/{id}` 轮询；直到状态为
  succeeded/success/completed/done 并带结果，或 failed/error/cancelled 等。
- 未配置（base_url / api_key / model 缺任一项）：不发起任何请求，提交前直接报错。

任务记录在 `<data_dir>/generated_jobs.json`（只记元数据与工作区相对产物路径，**不记 api_key**）；
产物写到提交时工作区的 `.ua/generated/<job_id>.<ext>`，大二进制不进 JSON / 模型上下文。
进程重启后此前未完成的任务无法继续轮询 → 加载记录时标为 failed（如实报告中断）。
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import json
import logging
import os
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, urlparse

import httpx
from pydantic import Field

from universal_agent.kernel.clock import Clock, SystemClock
from universal_agent.model.types import JsonValue, StrictModel

_log = logging.getLogger(__name__)

# 产物相对提交时工作区根目录的落点（`.ua/` 下的运行期数据，与 audio / logs 同级）。
GENERATED_DIR_REL = ".ua/generated"
JOBS_FILE_NAME = "generated_jobs.json"
MAX_JOBS = 200
_DEFAULT_TIMEOUT_S = 60.0
_DEFAULT_POLL_INTERVAL_S = 2.0
_DEFAULT_MAX_WAIT_S = 600.0
_DEFAULT_MAX_RESULT_BYTES = 200 * 1024 * 1024

_FAILED_STATUSES = frozenset(
    {"failed", "failure", "error", "cancelled", "canceled", "rejected", "expired"}
)
_SUCCESS_STATUSES = frozenset({"succeeded", "success", "completed", "complete", "done", "finished"})
_RESULT_URL_KEYS = ("url", "image_url", "video_url", "output_url", "result_url", "download_url")
_RESULT_B64_KEYS = ("b64_json", "image_base64", "video_base64", "base64")
_RESULT_NESTED_KEYS = ("data", "result", "output", "results", "outputs", "images", "videos")
_TASK_ID_KEYS = ("id", "task_id", "request_id", "job_id")
_STATUS_KEYS = ("status", "state", "task_status")
_DETAIL_KEYS = ("error", "message", "fail_reason", "reason", "detail")
_TRANSIENT_STATUS = frozenset({429, 500, 502, 503, 504})

_IMAGE_CONTENT_TYPES = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
}
_VIDEO_CONTENT_TYPES = {
    "video/mp4": "mp4",
    "video/webm": "webm",
    "video/quicktime": "mov",
    "video/x-matroska": "mkv",
}
_IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})
_VIDEO_SUFFIXES = frozenset({".mp4", ".webm", ".mov", ".mkv"})


class GenerationKind(StrEnum):
    IMAGE = "image"
    VIDEO = "video"


class GenerationError(Exception):
    """可预期的生成失败（消息直接给模型/用户看，不含 api_key）。"""


class GenerationNotConfigured(GenerationError):
    """该类生成未配置 provider（base_url / api_key / model 三项不齐）。"""


def not_configured_message(kind: GenerationKind) -> str:
    """未配置时的统一提示：指明缺哪些环境变量，不暴露任何值。"""
    prefix = "UA_IMAGE_GEN_" if kind is GenerationKind.IMAGE else "UA_VIDEO_GEN_"
    label = "图像" if kind is GenerationKind.IMAGE else "视频"
    return (
        f"未配置{label}生成：需要同时设置 {prefix}BASE_URL、{prefix}API_KEY、"
        f"{prefix}MODEL 三项（见 .env 或环境变量）后重启；未配置时不发起任何请求。"
    )


@dataclass(frozen=True, slots=True)
class GenerationProvider:
    kind: GenerationKind
    base_url: str
    model: str
    api_key: str = field(repr=False)
    timeout_s: float = _DEFAULT_TIMEOUT_S
    poll_interval_s: float = _DEFAULT_POLL_INTERVAL_S
    max_wait_s: float = _DEFAULT_MAX_WAIT_S
    max_result_bytes: int = _DEFAULT_MAX_RESULT_BYTES

    def __post_init__(self) -> None:
        if not self.base_url.strip():
            raise ValueError("generation provider base_url 不能为空")
        if not self.model.strip():
            raise ValueError("generation provider model 不能为空")
        if not self.api_key.strip():
            raise ValueError("generation provider api_key 不能为空")
        if self.poll_interval_s <= 0:
            raise ValueError("poll_interval_s 必须大于 0")
        if self.max_wait_s <= 0:
            raise ValueError("max_wait_s 必须大于 0")
        if self.max_result_bytes <= 0:
            raise ValueError("max_result_bytes 必须大于 0")

    @property
    def submit_url(self) -> str:
        plural = "images" if self.kind is GenerationKind.IMAGE else "videos"
        return f"{self.base_url.rstrip('/')}/{plural}/generations"

    def poll_url(self, task_id: str) -> str:
        plural = "images" if self.kind is GenerationKind.IMAGE else "videos"
        return f"{self.base_url.rstrip('/')}/{plural}/generations/{quote(task_id, safe='')}"


JobStatus = Literal["pending", "running", "succeeded", "failed"]


class GenerationJob(StrictModel):
    """一条生成任务的持久化记录（不含任何凭据）。"""

    id: str
    kind: GenerationKind
    prompt: str
    status: JobStatus = "pending"
    model: str = ""
    workspace_root: str = ""
    params: dict[str, JsonValue] = Field(default_factory=dict)
    path: str = ""
    bytes: int = 0
    error: str = ""
    created_at: str = ""
    updated_at: str = ""


def _now_iso(clock: Clock) -> str:
    return clock.now().isoformat(timespec="seconds")


def _clip(text: str, limit: int = 300) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[:limit] + "…"


def _snippet(payload: object) -> str:
    if isinstance(payload, str):
        return _clip(payload)
    try:
        raw = json.dumps(payload, ensure_ascii=False)
    except (TypeError, ValueError):
        raw = repr(payload)
    return _clip(raw)


def _extract_result(payload: object, depth: int = 0) -> tuple[str, str] | None:
    """从响应里找结果：返回 ("b64", data) 或 ("url", url)；找不到返回 None。"""
    if depth > 3:
        return None
    if isinstance(payload, list):
        for item in payload:
            found = _extract_result(item, depth + 1)
            if found is not None:
                return found
        return None
    if not isinstance(payload, dict):
        return None
    for key in _RESULT_B64_KEYS:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return ("b64", value.strip())
    for key in _RESULT_URL_KEYS:
        value = payload.get(key)
        if isinstance(value, str):
            stripped = value.strip()
            if stripped.startswith(("http://", "https://")):
                return ("url", stripped)
    for key in _RESULT_NESTED_KEYS:
        if key in payload:
            found = _extract_result(payload[key], depth + 1)
            if found is not None:
                return found
    return None


def _extract_task_id(payload: object) -> str | None:
    if not isinstance(payload, dict):
        return None
    for key in _TASK_ID_KEYS:
        value = payload.get(key)
        if isinstance(value, (str, int)) and not isinstance(value, bool):
            text = str(value).strip()
            if text:
                return text
    return None


def _extract_status(payload: object) -> str:
    if not isinstance(payload, dict):
        return ""
    for key in _STATUS_KEYS:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    return ""


def _error_detail(payload: object) -> str:
    if not isinstance(payload, dict):
        return ""
    for key in _DETAIL_KEYS:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return _clip(value)
        if isinstance(value, dict):
            nested = _error_detail(value)
            if nested:
                return nested
    return ""


def _same_origin(url: str, base_url: str) -> bool:
    target = urlparse(url)
    base = urlparse(base_url)
    return (
        target.scheme == base.scheme
        and target.netloc.lower() == base.netloc.lower()
        and bool(base.netloc)
    )


def _guess_extension(kind: GenerationKind, content_type: str, url: str) -> str:
    table = _IMAGE_CONTENT_TYPES if kind is GenerationKind.IMAGE else _VIDEO_CONTENT_TYPES
    if content_type in table:
        return table[content_type]
    allowed = _IMAGE_SUFFIXES if kind is GenerationKind.IMAGE else _VIDEO_SUFFIXES
    suffix = Path(urlparse(url).path).suffix.lower()
    if suffix in allowed:
        return suffix.lstrip(".")
    return "png" if kind is GenerationKind.IMAGE else "mp4"


class GenerationService:
    """生成任务的登记处与后台执行器；一个 Runtime 只建一个实例。"""

    def __init__(
        self,
        data_dir: str | Path,
        *,
        providers: Mapping[GenerationKind, GenerationProvider] | None = None,
        clock: Clock | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._data_dir = Path(data_dir)
        self._jobs_path = self._data_dir / JOBS_FILE_NAME
        self._providers: dict[GenerationKind, GenerationProvider] = dict(providers or {})
        self._clock: Clock = clock or SystemClock()
        self._transport = transport
        self._jobs: dict[str, GenerationJob] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._closed = False
        self._load()

    # —— 查询 ——

    @property
    def jobs_path(self) -> Path:
        return self._jobs_path

    def configured(self, kind: GenerationKind) -> bool:
        return kind in self._providers

    def provider(self, kind: GenerationKind) -> GenerationProvider | None:
        return self._providers.get(kind)

    def get(self, job_id: str) -> GenerationJob | None:
        job = self._jobs.get(job_id)
        return job.model_copy() if job is not None else None

    def list_jobs(self) -> list[GenerationJob]:
        ordered = sorted(self._jobs.values(), key=lambda item: item.created_at)
        return [job.model_copy() for job in ordered]

    # —— 提交 ——

    def submit(
        self,
        kind: GenerationKind,
        prompt: str,
        *,
        workspace_root: str | Path,
        params: Mapping[str, JsonValue] | None = None,
    ) -> GenerationJob:
        """登记一条生成任务并启动后台执行，立即返回 job（不等待 provider）。"""
        provider = self._providers.get(kind)
        if provider is None:
            raise GenerationNotConfigured(not_configured_message(kind))
        if self._closed:
            raise GenerationError("生成服务已关闭，无法提交新任务")
        cleaned = prompt.strip()
        if not cleaned:
            raise GenerationError("prompt 不能为空")
        root = Path(workspace_root).expanduser().resolve()
        now = _now_iso(self._clock)
        job = GenerationJob(
            id=f"gen_{uuid.uuid4().hex[:10]}",
            kind=kind,
            prompt=cleaned,
            status="pending",
            model=provider.model,
            workspace_root=str(root),
            params={key: value for key, value in (params or {}).items()},
            created_at=now,
            updated_at=now,
        )
        self._jobs[job.id] = job
        self._trim()
        self._save()
        task = asyncio.create_task(self._run(job.id), name=f"generation-{job.id}")
        self._tasks[job.id] = task
        task.add_done_callback(self._make_done_callback(job.id))
        return job.model_copy()

    def _make_done_callback(self, job_id: str) -> Any:
        # 具名回调而不是 lambda：mypy 对 add_done_callback(lambda) 的参数推断不稳定。
        def _done(task: asyncio.Task[None]) -> None:
            if self._tasks.get(job_id) is task:
                self._tasks.pop(job_id, None)
            if not task.cancelled():
                exc = task.exception()
                if exc is not None:  # pragma: no cover - _run 已自行落 failed
                    _log.warning("generation job %s task crashed: %r", job_id, exc)

        return _done

    async def wait(self, job_id: str, *, timeout_s: float = 5.0) -> GenerationJob | None:
        """等待后台任务结束（测试/调用方便利方法）；超时不会取消任务。"""
        task = self._tasks.get(job_id)
        if task is not None:
            with contextlib.suppress(asyncio.CancelledError, TimeoutError):
                await asyncio.wait_for(asyncio.shield(task), timeout_s)
        return self.get(job_id)

    # —— 后台执行 ——

    async def _run(self, job_id: str) -> None:
        job = self._jobs.get(job_id)
        if job is None:
            return
        provider = self._providers.get(job.kind)
        if provider is None:
            self._update(job_id, status="failed", error=not_configured_message(job.kind))
            return
        self._update(job_id, status="running")
        try:
            async with httpx.AsyncClient(
                transport=self._transport,
                timeout=httpx.Timeout(provider.timeout_s),
            ) as client:
                try:
                    data, ext = await asyncio.wait_for(
                        self._run_provider(client, provider, job),
                        timeout=provider.max_wait_s,
                    )
                except TimeoutError:
                    raise GenerationError(
                        f"provider 在 {provider.max_wait_s:g}s 内未完成生成"
                    ) from None
            rel = await asyncio.to_thread(self._write_result, job, data, ext)
        except asyncio.CancelledError:
            self._update(job_id, status="failed", error="任务已取消（服务关闭或调用方取消）")
            raise
        except GenerationError as exc:
            self._update(job_id, status="failed", error=str(exc))
        except Exception as exc:
            self._update(job_id, status="failed", error=f"{type(exc).__name__}: {exc}")
        else:
            self._update(job_id, status="succeeded", path=rel, bytes=len(data), error="")

    async def _run_provider(
        self,
        client: httpx.AsyncClient,
        provider: GenerationProvider,
        job: GenerationJob,
    ) -> tuple[bytes, str]:
        payload: dict[str, Any] = {"model": provider.model, "prompt": job.prompt}
        for key in ("size", "seconds", "negative_prompt"):
            value = job.params.get(key)
            if value not in (None, ""):
                payload[key] = value
        headers = {
            "Authorization": f"Bearer {provider.api_key}",
            "Accept": "application/json",
        }
        created = await self._send_json(
            client, "POST", provider.submit_url, headers=headers, json_body=payload
        )
        ref = _extract_result(created)
        if ref is None:
            task_id = _extract_task_id(created)
            if task_id is None:
                raise GenerationError(
                    f"provider 响应无法识别（既没有生成结果也没有任务 id）：{_snippet(created)}"
                )
            ref = await self._poll(client, provider, task_id, headers)
        return await self._fetch_result(client, provider, ref)

    async def _send_json(
        self,
        client: httpx.AsyncClient,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        json_body: dict[str, Any] | None = None,
        tolerate: frozenset[int] = frozenset(),
    ) -> Any:
        try:
            if json_body is None:
                resp = await client.request(method, url, headers=headers)
            else:
                resp = await client.request(method, url, headers=headers, json=json_body)
        except httpx.TimeoutException as exc:
            raise GenerationError(f"请求 provider 超时（{type(exc).__name__}）") from exc
        except httpx.HTTPError as exc:
            raise GenerationError(f"请求 provider 失败：{type(exc).__name__}: {exc}") from exc
        if resp.status_code >= 400:
            if resp.status_code in tolerate:
                return None
            raise GenerationError(
                f"provider 返回 HTTP {resp.status_code}：{_clip(resp.text) or '（无响应体）'}"
            )
        try:
            return resp.json()
        except ValueError as exc:
            raise GenerationError("provider 返回了非 JSON 响应") from exc

    async def _poll(
        self,
        client: httpx.AsyncClient,
        provider: GenerationProvider,
        task_id: str,
        headers: dict[str, str],
    ) -> tuple[str, str]:
        poll_url = provider.poll_url(task_id)
        while True:
            await asyncio.sleep(provider.poll_interval_s)
            data = await self._send_json(
                client, "GET", poll_url, headers=headers, tolerate=_TRANSIENT_STATUS
            )
            if data is None:
                continue
            status = _extract_status(data)
            if status in _FAILED_STATUSES:
                detail = _error_detail(data) or "未给出原因"
                raise GenerationError(f"provider 任务失败（{status}）：{detail}")
            ref = _extract_result(data)
            if ref is not None:
                return ref
            if status in _SUCCESS_STATUSES:
                raise GenerationError(f"provider 任务状态为 {status}，但没有返回可下载的结果")

    async def _fetch_result(
        self,
        client: httpx.AsyncClient,
        provider: GenerationProvider,
        ref: tuple[str, str],
    ) -> tuple[bytes, str]:
        tag, value = ref
        if tag == "b64":
            try:
                raw = base64.b64decode(value, validate=False)
            except (binascii.Error, ValueError) as exc:
                raise GenerationError(f"provider 返回的 base64 结果无法解码：{exc}") from exc
            if not raw:
                raise GenerationError("provider 返回了空的生成结果")
            if len(raw) > provider.max_result_bytes:
                raise GenerationError(
                    f"生成结果 {len(raw)} 字节，超过单文件上限 {provider.max_result_bytes} 字节"
                )
            return raw, _guess_extension(provider.kind, "", "")
        parsed = urlparse(value)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise GenerationError(f"provider 返回的结果地址不可用：{_clip(value, 120)}")
        headers: dict[str, str] = {}
        # 只对与 provider 同源的地址带凭据：结果 URL 常指向第三方 CDN，不能把 key 发过去。
        if _same_origin(value, provider.base_url):
            headers["Authorization"] = f"Bearer {provider.api_key}"
        try:
            resp = await client.get(value, headers=headers)
        except httpx.HTTPError as exc:
            raise GenerationError(f"下载生成结果失败：{type(exc).__name__}: {exc}") from exc
        if resp.status_code >= 400:
            raise GenerationError(f"下载生成结果失败：HTTP {resp.status_code}")
        raw = resp.content
        if not raw:
            raise GenerationError("下载到的生成结果是空文件")
        if len(raw) > provider.max_result_bytes:
            raise GenerationError(
                f"生成结果 {len(raw)} 字节，超过单文件上限 {provider.max_result_bytes} 字节"
            )
        content_type = resp.headers.get("content-type", "").split(";")[0].strip().lower()
        return raw, _guess_extension(provider.kind, content_type, value)

    def _write_result(self, job: GenerationJob, data: bytes, ext: str) -> str:
        root = Path(job.workspace_root).resolve()
        target = (root / GENERATED_DIR_REL / f"{job.id}.{ext}").resolve()
        if not target.is_relative_to(root):
            raise GenerationError("生成产物路径越界（不在提交时的工作区内）")
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            tmp.write_bytes(data)
            os.replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)
        return target.relative_to(root).as_posix()

    # —— 状态与持久化 ——

    def _update(self, job_id: str, **changes: Any) -> None:
        job = self._jobs.get(job_id)
        if job is None:
            return
        changes["updated_at"] = _now_iso(self._clock)
        self._jobs[job_id] = job.model_copy(update=changes)
        self._save()

    def _trim(self) -> None:
        if len(self._jobs) <= MAX_JOBS:
            return
        ordered = sorted(self._jobs.values(), key=lambda item: item.created_at)
        for stale in ordered[: len(ordered) - MAX_JOBS]:
            self._jobs.pop(stale.id, None)

    def _save(self) -> None:
        payload = {
            "version": 1,
            "jobs": [
                job.model_dump(mode="json")
                for job in sorted(self._jobs.values(), key=lambda item: item.created_at)
            ],
        }
        tmp: Path | None = None
        try:
            self._jobs_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._jobs_path.with_name(f".{self._jobs_path.name}.{uuid.uuid4().hex[:8]}.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self._jobs_path)
        except OSError as exc:
            _log.warning("无法写入生成任务记录 %s：%s", self._jobs_path, exc)
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)

    def _load(self) -> None:
        try:
            raw = json.loads(self._jobs_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            _log.warning("生成任务记录 %s 无法读取（已忽略）：%s", self._jobs_path, exc)
            return
        items = raw.get("jobs") if isinstance(raw, dict) else None
        if not isinstance(items, list):
            return
        interrupted = False
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                job = GenerationJob.model_validate(item)
            except Exception:
                continue
            if job.status in ("pending", "running"):
                job = job.model_copy(
                    update={
                        "status": "failed",
                        "error": "进程重启，后台生成任务中断，请重新提交",
                        "updated_at": _now_iso(self._clock),
                    }
                )
                interrupted = True
            self._jobs[job.id] = job
        if interrupted:
            self._save()

    # —— 关闭 ——

    async def aclose(self) -> None:
        """取消所有在飞任务并落 failed；幂等。"""
        self._closed = True
        tasks = [task for task in self._tasks.values() if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()


__all__ = [
    "GENERATED_DIR_REL",
    "JOBS_FILE_NAME",
    "GenerationError",
    "GenerationJob",
    "GenerationKind",
    "GenerationNotConfigured",
    "GenerationProvider",
    "GenerationService",
    "not_configured_message",
]
