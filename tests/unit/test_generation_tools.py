"""P2-3 生成工具与 GenerationService：generate_image / generate_video / check_gen。

用 `httpx.MockTransport` 模拟外部 provider：验证同步 URL / base64 结果、异步任务轮询、
失败状态与 HTTP 错误、超时、持久化与重启恢复、关闭取消、产物落盘与凭据不落盘。
"""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from universal_agent.config.settings import Settings
from universal_agent.kernel.errors import ErrorCode
from universal_agent.tool.execution.local import LocalExecution, Workspace
from universal_agent.tool.types import ToolContext
from universal_agent.world.generation.service import (
    GENERATED_DIR_REL,
    JOBS_FILE_NAME,
    GenerationError,
    GenerationJob,
    GenerationKind,
    GenerationNotConfigured,
    GenerationProvider,
    GenerationService,
    not_configured_message,
)
from universal_agent.world.generation.tools import (
    CheckGenArgs,
    GenerateImageArgs,
    GenerateVideoArgs,
    build_generation_tools,
)

PNG_DATA = b"\x89PNG\r\n\x1a\n" + b"generated-image-bytes"
MP4_DATA = b"\x00\x00\x00\x18ftypmp42" + b"generated-video-bytes"
BASE = "https://gen.example.test/v1"
SECRET = "sk-test-secret-do-not-leak"


def _provider(kind: GenerationKind = GenerationKind.IMAGE, **overrides: Any) -> GenerationProvider:
    kwargs: dict[str, Any] = {
        "kind": kind,
        "base_url": BASE,
        "model": "img-model" if kind is GenerationKind.IMAGE else "vid-model",
        "api_key": SECRET,
        "poll_interval_s": 0.01,
        "timeout_s": 5.0,
        "max_wait_s": 5.0,
    }
    kwargs.update(overrides)
    return GenerationProvider(**kwargs)


def _env(
    tmp_path: Path,
    *,
    providers: dict[GenerationKind, GenerationProvider] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[Path, LocalExecution, dict[str, Any], ToolContext]:
    root = tmp_path / "ws"
    root.mkdir(exist_ok=True)
    execution = LocalExecution(Workspace(root))
    service = GenerationService(tmp_path / "data", providers=providers or {}, transport=transport)
    tools = {tool.name: tool for tool in build_generation_tools()}
    ctx = ToolContext(
        session_id="s_gen",
        turn=0,
        step=0,
        services={"generation": service, "execution": execution},
    )
    return root, execution, tools, ctx


def _tools() -> dict[str, Any]:
    return {tool.name: tool for tool in build_generation_tools()}


# ---------------------------------------------------------------- 元数据与配置


def test_generation_tool_metadata() -> None:
    tools = _tools()
    assert set(tools) == {"generate_image", "generate_video", "check_gen"}
    assert tools["generate_image"].danger.value == "write"
    assert tools["generate_video"].danger.value == "write"
    assert tools["check_gen"].danger.value == "read"
    assert tools["check_gen"].concurrency_safe is True
    assert all(tool.category == "media" for tool in tools.values())
    assert "UA_IMAGE_GEN_" in tools["generate_image"].description
    assert "UA_VIDEO_GEN_" in tools["generate_video"].description


def test_settings_reads_generation_env(tmp_path: Path) -> None:
    settings = Settings.load(
        workspace=tmp_path,
        env={
            "UA_IMAGE_GEN_BASE_URL": " https://img.example.test/v1 ",
            "UA_IMAGE_GEN_API_KEY": "key-img",
            "UA_IMAGE_GEN_MODEL": "img-m",
            "UA_VIDEO_GEN_BASE_URL": "https://vid.example.test/v1",
            "UA_VIDEO_GEN_API_KEY": "key-vid",
            "UA_VIDEO_GEN_MODEL": "vid-m",
        },
        dotenv=False,
    )
    assert settings.image_gen_base_url == "https://img.example.test/v1"
    assert settings.image_gen_api_key == "key-img"
    assert settings.image_gen_model == "img-m"
    assert settings.video_gen_base_url == "https://vid.example.test/v1"
    assert settings.video_gen_api_key == "key-vid"
    assert settings.video_gen_model == "vid-m"

    empty = Settings.load(workspace=tmp_path, env={}, dotenv=False)
    assert empty.image_gen_base_url == ""
    assert empty.image_gen_api_key == ""
    assert empty.image_gen_model == ""
    assert empty.video_gen_base_url == ""
    assert empty.video_gen_api_key == ""
    assert empty.video_gen_model == ""


def test_provider_validation_and_urls() -> None:
    provider = _provider()
    assert provider.submit_url == f"{BASE}/images/generations"
    assert provider.poll_url("task/42") == f"{BASE}/images/generations/task%2F42"
    video = _provider(GenerationKind.VIDEO)
    assert video.submit_url == f"{BASE}/videos/generations"
    assert video.poll_url("abc") == f"{BASE}/videos/generations/abc"
    assert SECRET not in repr(provider)

    with pytest.raises(ValueError):
        _provider(base_url="  ")
    with pytest.raises(ValueError):
        _provider(model="")
    with pytest.raises(ValueError):
        _provider(api_key=" ")
    with pytest.raises(ValueError):
        _provider(poll_interval_s=0)
    with pytest.raises(ValueError):
        _provider(max_wait_s=0)
    with pytest.raises(ValueError):
        _provider(max_result_bytes=0)


def test_not_configured_message_names_all_env() -> None:
    image_msg = not_configured_message(GenerationKind.IMAGE)
    assert "未配置图像生成" in image_msg
    for env_name in ("UA_IMAGE_GEN_BASE_URL", "UA_IMAGE_GEN_API_KEY", "UA_IMAGE_GEN_MODEL"):
        assert env_name in image_msg
    video_msg = not_configured_message(GenerationKind.VIDEO)
    assert "未配置视频生成" in video_msg
    for env_name in ("UA_VIDEO_GEN_BASE_URL", "UA_VIDEO_GEN_API_KEY", "UA_VIDEO_GEN_MODEL"):
        assert env_name in video_msg


# ---------------------------------------------------------------- 未配置 / 未装配


@pytest.mark.asyncio
async def test_generation_unconfigured_and_unmounted(tmp_path: Path) -> None:
    _root, _execution, tools, ctx = _env(tmp_path)

    image = await tools["generate_image"].handler(ctx, GenerateImageArgs(prompt="一只橘猫"))
    assert image.is_error is True
    assert image.code == str(ErrorCode.CONFIG_INVALID)
    assert "未配置图像生成" in image.content
    assert image.value == {"kind": "image", "configured": False}

    video = await tools["generate_video"].handler(ctx, GenerateVideoArgs(prompt="海边日落"))
    assert video.is_error is True
    assert video.code == str(ErrorCode.CONFIG_INVALID)
    assert "未配置视频生成" in video.content

    missing = await tools["check_gen"].handler(ctx, CheckGenArgs(job_id="gen_nope"))
    assert missing.is_error is True
    assert missing.code == str(ErrorCode.TOOL_NOT_FOUND)
    assert "gen_nope" in missing.content

    empty = ToolContext(session_id="s", turn=0, step=0, services={})
    unmounted = await tools["generate_image"].handler(empty, GenerateImageArgs(prompt="x"))
    assert unmounted.is_error is True
    assert unmounted.code == str(ErrorCode.CONFIG_INVALID)
    assert "生成服务不可用" in unmounted.content
    unmounted_check = await tools["check_gen"].handler(empty, CheckGenArgs(job_id="x"))
    assert unmounted_check.is_error is True
    assert unmounted_check.code == str(ErrorCode.CONFIG_INVALID)


@pytest.mark.asyncio
async def test_generate_image_without_execution(tmp_path: Path) -> None:
    service = GenerationService(tmp_path / "data", providers={GenerationKind.IMAGE: _provider()})
    ctx = ToolContext(session_id="s", turn=0, step=0, services={"generation": service})
    tools = _tools()
    outcome = await tools["generate_image"].handler(ctx, GenerateImageArgs(prompt="x"))
    assert outcome.is_error is True
    assert outcome.code == str(ErrorCode.CONFIG_INVALID)
    assert "执行环境不可用" in outcome.content


@pytest.mark.asyncio
async def test_generate_blank_prompt_rejected_by_service(tmp_path: Path) -> None:
    _root, _execution, tools, ctx = _env(tmp_path, providers={GenerationKind.IMAGE: _provider()})
    outcome = await tools["generate_image"].handler(ctx, GenerateImageArgs(prompt="   "))
    assert outcome.is_error is True
    assert outcome.code == str(ErrorCode.TOOL_FAILED)
    assert "prompt 不能为空" in outcome.content


# ---------------------------------------------------------------- 成功路径


@pytest.mark.asyncio
async def test_generate_image_sync_url_result_and_check_gen(tmp_path: Path) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.method == "POST":
            assert str(request.url) == f"{BASE}/images/generations"
            assert request.headers.get("authorization") == f"Bearer {SECRET}"
            assert json.loads(request.content) == {
                "model": "img-model",
                "prompt": "一只橘猫",
                "size": "1024x1024",
            }
            return httpx.Response(
                200, json={"data": [{"url": "https://cdn.example.test/out/cat.png"}]}
            )
        assert str(request.url) == "https://cdn.example.test/out/cat.png"
        # 第三方 CDN 不带 provider 凭据
        assert "authorization" not in {key.lower() for key in request.headers}
        return httpx.Response(200, content=PNG_DATA, headers={"content-type": "image/png"})

    root, _execution, tools, ctx = _env(
        tmp_path,
        providers={GenerationKind.IMAGE: _provider()},
        transport=httpx.MockTransport(handler),
    )
    service: GenerationService = ctx.services["generation"]  # type: ignore[assignment]
    submitted = await tools["generate_image"].handler(
        ctx, GenerateImageArgs(prompt="一只橘猫", size="1024x1024")
    )
    assert submitted.is_error is not True
    job_id = str(submitted.value["job_id"])
    assert job_id.startswith("gen_")
    assert submitted.value["kind"] == "image"
    assert submitted.value["status"] == "pending"
    assert job_id in submitted.content
    assert "check_gen" in submitted.content

    finished = await service.wait(job_id, timeout_s=5.0)
    assert finished is not None
    assert finished.status == "succeeded"
    rel = finished.path
    assert rel == f"{GENERATED_DIR_REL}/{job_id}.png"
    assert (root / rel).read_bytes() == PNG_DATA
    assert len(calls) == 2

    checked = await tools["check_gen"].handler(ctx, CheckGenArgs(job_id=job_id))
    assert checked.is_error is not True
    assert checked.value["status"] == "succeeded"
    assert checked.value["path"] == rel
    assert checked.value["bytes"] == len(PNG_DATA)
    assert rel in checked.content
    assert finished.model_dump(mode="json").get("path") == rel

    persisted = service.jobs_path.read_text(encoding="utf-8")
    assert job_id in persisted
    assert SECRET not in persisted
    assert "api_key" not in persisted


@pytest.mark.asyncio
async def test_generate_video_b64_result_and_params(tmp_path: Path) -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            assert str(request.url) == f"{BASE}/videos/generations"
            bodies.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={"data": [{"b64_json": base64.b64encode(MP4_DATA).decode("ascii")}]},
            )
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    root, _execution, tools, ctx = _env(
        tmp_path,
        providers={GenerationKind.VIDEO: _provider(GenerationKind.VIDEO)},
        transport=httpx.MockTransport(handler),
    )
    service: GenerationService = ctx.services["generation"]  # type: ignore[assignment]
    submitted = await tools["generate_video"].handler(
        ctx, GenerateVideoArgs(prompt="海边日落", size="1280x720", seconds=5)
    )
    assert submitted.is_error is not True
    assert submitted.value["kind"] == "video"
    job_id = str(submitted.value["job_id"])
    finished = await service.wait(job_id, timeout_s=5.0)
    assert finished is not None and finished.status == "succeeded"
    assert finished.path == f"{GENERATED_DIR_REL}/{job_id}.mp4"
    assert (root / finished.path).read_bytes() == MP4_DATA
    assert bodies == [
        {"model": "vid-model", "prompt": "海边日落", "size": "1280x720", "seconds": 5}
    ]

    checked = await tools["check_gen"].handler(ctx, CheckGenArgs(job_id=job_id))
    assert checked.is_error is not True
    assert "视频生成任务" in checked.content
    assert checked.value["bytes"] == len(MP4_DATA)


@pytest.mark.asyncio
async def test_generate_async_poll_until_success(tmp_path: Path) -> None:
    poll_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_count
        url = str(request.url)
        if request.method == "POST":
            return httpx.Response(200, json={"task_id": "task/42", "status": "queued"})
        if url == f"{BASE}/images/generations/task%2F42":
            poll_count += 1
            assert request.headers.get("authorization") == f"Bearer {SECRET}"
            if poll_count == 1:
                return httpx.Response(200, json={"status": "running"})
            return httpx.Response(
                200,
                json={
                    "status": "succeeded",
                    "data": [{"url": f"{BASE}/files/result.png"}],
                },
            )
        if url == f"{BASE}/files/result.png":
            # 与 provider 同源：下载结果带凭据
            assert request.headers.get("authorization") == f"Bearer {SECRET}"
            return httpx.Response(200, content=PNG_DATA, headers={"content-type": "image/png"})
        raise AssertionError(f"unexpected request: {request.method} {url}")

    root, _execution, tools, ctx = _env(
        tmp_path,
        providers={GenerationKind.IMAGE: _provider()},
        transport=httpx.MockTransport(handler),
    )
    service: GenerationService = ctx.services["generation"]  # type: ignore[assignment]
    submitted = await tools["generate_image"].handler(ctx, GenerateImageArgs(prompt="山间小屋"))
    job_id = str(submitted.value["job_id"])
    finished = await service.wait(job_id, timeout_s=5.0)
    assert finished is not None and finished.status == "succeeded"
    assert poll_count == 2
    assert (root / finished.path).read_bytes() == PNG_DATA


@pytest.mark.asyncio
async def test_generate_async_poll_transient_error_tolerated(tmp_path: Path) -> None:
    poll_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_count
        url = str(request.url)
        if request.method == "POST":
            return httpx.Response(200, json={"id": "t1"})
        if url == f"{BASE}/images/generations/t1":
            poll_count += 1
            if poll_count == 1:
                return httpx.Response(503, text="busy")
            return httpx.Response(
                200, json={"status": "succeeded", "data": [{"url": f"{BASE}/f.png"}]}
            )
        if url == f"{BASE}/f.png":
            return httpx.Response(200, content=PNG_DATA, headers={"content-type": "image/png"})
        raise AssertionError(f"unexpected request: {request.method} {url}")

    _root, _execution, tools, ctx = _env(
        tmp_path,
        providers={GenerationKind.IMAGE: _provider()},
        transport=httpx.MockTransport(handler),
    )
    service: GenerationService = ctx.services["generation"]  # type: ignore[assignment]
    submitted = await tools["generate_image"].handler(ctx, GenerateImageArgs(prompt="x"))
    finished = await service.wait(str(submitted.value["job_id"]), timeout_s=5.0)
    assert finished is not None and finished.status == "succeeded"
    assert poll_count == 2


# ---------------------------------------------------------------- 失败路径


@pytest.mark.asyncio
async def test_generation_failed_status_reported_by_check_gen(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, json={"id": "t-fail"})
        return httpx.Response(200, json={"status": "failed", "error": {"message": "内容不合规"}})

    _root, _execution, tools, ctx = _env(
        tmp_path,
        providers={GenerationKind.IMAGE: _provider()},
        transport=httpx.MockTransport(handler),
    )
    service: GenerationService = ctx.services["generation"]  # type: ignore[assignment]
    submitted = await tools["generate_image"].handler(ctx, GenerateImageArgs(prompt="x"))
    job_id = str(submitted.value["job_id"])
    finished = await service.wait(job_id, timeout_s=5.0)
    assert finished is not None and finished.status == "failed"
    assert "provider 任务失败（failed）：内容不合规" in finished.error

    checked = await tools["check_gen"].handler(ctx, CheckGenArgs(job_id=job_id))
    assert checked.is_error is True
    assert checked.code == str(ErrorCode.TOOL_FAILED)
    assert "内容不合规" in checked.content
    assert checked.value["error"] == finished.error


@pytest.mark.asyncio
async def test_generation_http_error_and_unknown_response(tmp_path: Path) -> None:
    def http_error(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="upstream down")

    _root, _execution, tools, ctx = _env(
        tmp_path,
        providers={GenerationKind.IMAGE: _provider()},
        transport=httpx.MockTransport(http_error),
    )
    service: GenerationService = ctx.services["generation"]  # type: ignore[assignment]
    first = await tools["generate_image"].handler(ctx, GenerateImageArgs(prompt="x"))
    failed = await service.wait(str(first.value["job_id"]), timeout_s=5.0)
    assert failed is not None and failed.status == "failed"
    assert "provider 返回 HTTP 500" in failed.error
    assert "upstream down" in failed.error

    def weird(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"foo": "bar"})

    service2 = GenerationService(
        tmp_path / "data2",
        providers={GenerationKind.IMAGE: _provider()},
        transport=httpx.MockTransport(weird),
    )
    ctx2 = ToolContext(
        session_id="s_gen",
        turn=0,
        step=0,
        services={"generation": service2, "execution": ctx.services["execution"]},
    )
    second = await tools["generate_image"].handler(ctx2, GenerateImageArgs(prompt="x"))
    weird_job = await service2.wait(str(second.value["job_id"]), timeout_s=5.0)
    assert weird_job is not None and weird_job.status == "failed"
    assert "provider 响应无法识别" in weird_job.error


@pytest.mark.asyncio
async def test_generation_timeout_marks_failed(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, json={"id": "slow"})
        return httpx.Response(200, json={"status": "running"})

    _root, _execution, tools, ctx = _env(
        tmp_path,
        providers={GenerationKind.IMAGE: _provider(max_wait_s=0.05, poll_interval_s=0.01)},
        transport=httpx.MockTransport(handler),
    )
    service: GenerationService = ctx.services["generation"]  # type: ignore[assignment]
    submitted = await tools["generate_image"].handler(ctx, GenerateImageArgs(prompt="x"))
    failed = await service.wait(str(submitted.value["job_id"]), timeout_s=3.0)
    assert failed is not None and failed.status == "failed"
    assert "0.05s 内未完成生成" in failed.error


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "needle"),
    [
        (
            {"data": [{"b64_json": base64.b64encode(b"123456").decode("ascii")}]},
            "超过单文件上限",
        ),
        ({"data": [{"url": "https://"}]}, "结果地址不可用"),
        ({"data": [{"url": f"{BASE}/empty.png"}]}, "空文件"),
    ],
    ids=["oversize", "bad-url", "empty-download"],
)
async def test_generation_bad_results_rejected(
    tmp_path: Path, payload: dict[str, Any], needle: str
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, json=payload)
        return httpx.Response(200, content=b"", headers={"content-type": "image/png"})

    _root, _execution, tools, ctx = _env(
        tmp_path,
        providers={GenerationKind.IMAGE: _provider(max_result_bytes=4)},
        transport=httpx.MockTransport(handler),
    )
    service: GenerationService = ctx.services["generation"]  # type: ignore[assignment]
    submitted = await tools["generate_image"].handler(ctx, GenerateImageArgs(prompt="x"))
    failed = await service.wait(str(submitted.value["job_id"]), timeout_s=5.0)
    assert failed is not None and failed.status == "failed"
    assert needle in failed.error


# ---------------------------------------------------------------- 持久化 / 关闭 / 越界


@pytest.mark.asyncio
async def test_generation_jobs_persist_across_restart(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(
                200, json={"data": [{"b64_json": base64.b64encode(PNG_DATA).decode("ascii")}]}
            )
        raise AssertionError("unexpected GET")

    root, _execution, tools, ctx = _env(
        tmp_path,
        providers={GenerationKind.IMAGE: _provider()},
        transport=httpx.MockTransport(handler),
    )
    service: GenerationService = ctx.services["generation"]  # type: ignore[assignment]
    submitted = await tools["generate_image"].handler(ctx, GenerateImageArgs(prompt="重启测试"))
    job_id = str(submitted.value["job_id"])
    finished = await service.wait(job_id, timeout_s=5.0)
    assert finished is not None and finished.status == "succeeded"

    data_dir = tmp_path / "data"
    assert (data_dir / JOBS_FILE_NAME).is_file()
    reloaded = GenerationService(data_dir)
    restored = reloaded.get(job_id)
    assert restored is not None
    assert restored.status == "succeeded"
    assert restored.path == finished.path
    assert restored.workspace_root == str(root.resolve())
    assert reloaded.configured(GenerationKind.IMAGE) is False
    with pytest.raises(GenerationNotConfigured):
        reloaded.submit(GenerationKind.IMAGE, "x", workspace_root=root)


def test_generation_interrupted_jobs_marked_failed_on_restart(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    (data_dir / JOBS_FILE_NAME).write_text(
        json.dumps(
            {
                "version": 1,
                "jobs": [
                    {
                        "id": "gen_running",
                        "kind": "image",
                        "prompt": "跑到一半",
                        "status": "running",
                    },
                    {"id": "gen_done", "kind": "image", "prompt": "完成了", "status": "succeeded"},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    service = GenerationService(data_dir)
    running = service.get("gen_running")
    assert running is not None
    assert running.status == "failed"
    assert "进程重启" in running.error
    done = service.get("gen_done")
    assert done is not None and done.status == "succeeded"
    persisted = json.loads((data_dir / JOBS_FILE_NAME).read_text(encoding="utf-8"))
    statuses = {item["id"]: item["status"] for item in persisted["jobs"]}
    assert statuses == {"gen_running": "failed", "gen_done": "succeeded"}


def test_generation_corrupt_jobs_file_ignored(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    (data_dir / JOBS_FILE_NAME).write_text("{not json", encoding="utf-8")
    service = GenerationService(data_dir)
    assert service.list_jobs() == []


@pytest.mark.asyncio
async def test_generation_aclose_cancels_inflight_and_rejects_new(tmp_path: Path) -> None:
    started = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        started.set()
        await asyncio.sleep(10)
        return httpx.Response(200, json={"data": [{"url": f"{BASE}/x.png"}]})

    root, _execution, tools, ctx = _env(
        tmp_path,
        providers={GenerationKind.IMAGE: _provider()},
        transport=httpx.MockTransport(handler),
    )
    service: GenerationService = ctx.services["generation"]  # type: ignore[assignment]
    submitted = await tools["generate_image"].handler(ctx, GenerateImageArgs(prompt="慢任务"))
    job_id = str(submitted.value["job_id"])
    await asyncio.wait_for(started.wait(), timeout=2.0)

    await service.aclose()
    cancelled = service.get(job_id)
    assert cancelled is not None
    assert cancelled.status == "failed"
    assert "任务已取消" in cancelled.error

    with pytest.raises(GenerationError):
        service.submit(GenerationKind.IMAGE, "新任务", workspace_root=root)


def test_generation_write_result_rejects_escape(tmp_path: Path) -> None:
    service = GenerationService(tmp_path / "data")
    job = GenerationJob(
        id="gen_x",
        kind=GenerationKind.IMAGE,
        prompt="p",
        workspace_root=str(tmp_path / "ws"),
    )
    with pytest.raises(GenerationError) as excinfo:
        service._write_result(job, b"x", "png/../../../../evil")
    assert "越界" in str(excinfo.value)
    assert not (tmp_path / "evil").exists()
    assert not (tmp_path / "ws" / "evil").exists()
