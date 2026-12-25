"""生成类工具：`generate_image` / `generate_video` / `check_gen`。

工具只做参数校验、服务取用与结果呈现：
- 提交类工具立即返回 `job_id`（provider 调用与轮询在后台进行），不阻塞当前回合；
- `check_gen` 查询任务状态，成功后给出工作区内的产物路径（可用 read_image 等读取）；
- 未配置 provider 时提交前就明确报错，不发起任何请求、不假装排队。
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from universal_agent.kernel.errors import ErrorCode
from universal_agent.model.types import JsonValue
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.execution.local import LocalExecution
from universal_agent.tool.types import ToolContext, ToolDefinition, ToolOutcome
from universal_agent.world.generation.service import (
    GENERATED_DIR_REL,
    GenerationError,
    GenerationKind,
    GenerationService,
    not_configured_message,
)

MAX_PROMPT_CHARS = 2_000


class GenerateImageArgs(BaseModel):
    prompt: str = Field(
        min_length=1, max_length=MAX_PROMPT_CHARS, description="画面描述（越具体越好）"
    )
    size: str = Field(
        default="",
        max_length=32,
        description="可选尺寸，如 1024x1024；留空用服务端默认",
    )


class GenerateVideoArgs(BaseModel):
    prompt: str = Field(
        min_length=1, max_length=MAX_PROMPT_CHARS, description="视频内容描述（越具体越好）"
    )
    size: str = Field(
        default="",
        max_length=32,
        description="可选分辨率，如 1280x720；留空用服务端默认",
    )
    seconds: int | None = Field(
        default=None,
        ge=1,
        le=300,
        description="可选时长（秒）；留空用服务端默认",
    )


class CheckGenArgs(BaseModel):
    job_id: str = Field(
        min_length=1,
        max_length=80,
        description="generate_image / generate_video 返回的 job_id",
    )


def _preflight(ctx: ToolContext) -> GenerationService | ToolOutcome:
    service = ctx.optional("generation", GenerationService)
    if service is None:
        return ToolOutcome(
            content="生成服务不可用（当前运行时未装配生成能力）。",
            is_error=True,
            code=str(ErrorCode.CONFIG_INVALID),
            value={"configured": False},
        )
    return service


def _not_configured(kind: GenerationKind) -> ToolOutcome:
    return ToolOutcome(
        content=not_configured_message(kind),
        is_error=True,
        code=str(ErrorCode.CONFIG_INVALID),
        value={"kind": kind.value, "configured": False},
    )


async def _submit(
    ctx: ToolContext,
    *,
    kind: GenerationKind,
    prompt: str,
    params: dict[str, JsonValue],
) -> ToolOutcome:
    service = _preflight(ctx)
    if isinstance(service, ToolOutcome):
        return service
    if not service.configured(kind):
        return _not_configured(kind)
    execution = ctx.optional("execution", LocalExecution)
    if execution is None:
        return ToolOutcome(
            content="执行环境不可用，无法确定生成产物的保存位置。",
            is_error=True,
            code=str(ErrorCode.CONFIG_INVALID),
        )
    try:
        job = service.submit(
            kind,
            prompt,
            workspace_root=execution.workspace.root,
            params=params,
        )
    except GenerationError as exc:
        return ToolOutcome(
            content=f"提交生成任务失败：{exc}",
            is_error=True,
            code=str(ErrorCode.TOOL_FAILED),
            value={"kind": kind.value},
        )
    label = "图像" if kind is GenerationKind.IMAGE else "视频"
    value: dict[str, JsonValue] = {
        "job_id": job.id,
        "kind": job.kind.value,
        "status": job.status,
    }
    return ToolOutcome(
        content=(
            f"已提交{label}生成任务：job_id={job.id}（状态：{job.status}）。"
            f"生成在后台进行，完成后产物保存在工作区 {GENERATED_DIR_REL}/ 下；"
            f'用 check_gen(job_id="{job.id}") 查询进度与结果路径。'
        ),
        value=value,
    )


async def generate_image(ctx: ToolContext, args: GenerateImageArgs) -> ToolOutcome:
    params: dict[str, JsonValue] = {}
    size = args.size.strip()
    if size:
        params["size"] = size
    return await _submit(ctx, kind=GenerationKind.IMAGE, prompt=args.prompt, params=params)


async def generate_video(ctx: ToolContext, args: GenerateVideoArgs) -> ToolOutcome:
    params: dict[str, JsonValue] = {}
    size = args.size.strip()
    if size:
        params["size"] = size
    if args.seconds is not None:
        params["seconds"] = args.seconds
    return await _submit(ctx, kind=GenerationKind.VIDEO, prompt=args.prompt, params=params)


async def check_gen(ctx: ToolContext, args: CheckGenArgs) -> ToolOutcome:
    service = _preflight(ctx)
    if isinstance(service, ToolOutcome):
        return service
    job = service.get(args.job_id.strip())
    if job is None:
        return ToolOutcome(
            content=(f"没有 id 为 {args.job_id!r} 的生成任务（可能 id 拼错，或记录已被清理）。"),
            is_error=True,
            code=str(ErrorCode.TOOL_NOT_FOUND),
            value={"job_id": args.job_id},
        )
    label = "图像" if job.kind is GenerationKind.IMAGE else "视频"
    value: dict[str, JsonValue] = {
        "job_id": job.id,
        "kind": job.kind.value,
        "status": job.status,
        "path": job.path,
        "bytes": job.bytes,
        "error": job.error,
        "workspace_root": job.workspace_root,
    }
    if job.status == "succeeded":
        return ToolOutcome(
            content=(
                f"{label}生成任务 {job.id} 已完成：文件保存在工作区 {job.path}"
                f"（{job.bytes} 字节），可用 read_image 等工具读取。"
            ),
            value=value,
        )
    if job.status == "failed":
        return ToolOutcome(
            content=(
                f"{label}生成任务 {job.id} 失败：{job.error or '未给出原因'}。"
                "修正后可用 generate_image / generate_video 重新提交。"
            ),
            is_error=True,
            code=str(ErrorCode.TOOL_FAILED),
            value=value,
        )
    return ToolOutcome(
        content=(
            f"{label}生成任务 {job.id} 仍在处理中（状态：{job.status}）。"
            "请稍后再用 check_gen 查询，不要重复提交同一任务。"
        ),
        value=value,
    )


def build_generation_tools() -> list[ToolDefinition]:
    """生成工具；服务经 `ctx.services["generation"]` 注入（缺失/未配置明确报错）。"""
    return [
        ToolDefinition(
            name="generate_image",
            description=(
                "提交图像生成任务（外部可配置 provider），立即返回 job_id；"
                f"后台生成并落盘到工作区 {GENERATED_DIR_REL}/，用 check_gen 查询结果。"
                "需配置 UA_IMAGE_GEN_*（base_url/api_key/model），未配置时明确报错。"
            ),
            args_model=GenerateImageArgs,
            handler=generate_image,
            danger=DangerLevel.WRITE,
            concurrency_safe=False,
            category="media",
            timeout_s=30.0,
        ),
        ToolDefinition(
            name="generate_video",
            description=(
                "提交视频生成任务（外部可配置 provider），立即返回 job_id；"
                f"后台生成并落盘到工作区 {GENERATED_DIR_REL}/，用 check_gen 查询结果。"
                "需配置 UA_VIDEO_GEN_*（base_url/api_key/model），未配置时明确报错。"
            ),
            args_model=GenerateVideoArgs,
            handler=generate_video,
            danger=DangerLevel.WRITE,
            concurrency_safe=False,
            category="media",
            timeout_s=30.0,
        ),
        ToolDefinition(
            name="check_gen",
            description=(
                "查询 generate_image / generate_video 的生成任务状态；"
                "成功后返回工作区内的产物路径与字节数。"
            ),
            args_model=CheckGenArgs,
            handler=check_gen,
            danger=DangerLevel.READ,
            concurrency_safe=True,
            category="media",
            timeout_s=15.0,
        ),
    ]


__all__ = [
    "CheckGenArgs",
    "GenerateImageArgs",
    "GenerateVideoArgs",
    "build_generation_tools",
    "check_gen",
    "generate_image",
    "generate_video",
]
