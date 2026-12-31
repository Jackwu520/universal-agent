"""工作区目录树、文件及工具附图的只读接口。工作区预览和媒体预览共用大小限制。"""

from __future__ import annotations

import asyncio
import base64
import mimetypes
import os
import stat
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from urllib.request import url2pathname

from fastapi import FastAPI, HTTPException, Request

from universal_agent.interfaces.api.product_support import ApiDeps
from universal_agent.interfaces.api.routes_attachments import bound_attachment, has_tool_image
from universal_agent.interfaces.api.support import (
    _private_paths,
    _resolve_in_workspace,
    _view_workspace,
    bound_workspace_root,
)
from universal_agent.tool.execution.local import ExecError, LocalExecution, Workspace

_TEXT_SUFFIXES = {
    ".py",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".json",
    ".md",
    ".txt",
    ".toml",
    ".yaml",
    ".yml",
    ".css",
    ".html",
    ".sh",
    ".bat",
    ".ps1",
    ".sql",
    ".go",
    ".rs",
    ".java",
    ".c",
    ".h",
    ".cpp",
    ".ini",
    ".cfg",
    ".env",
    ".gitignore",
    ".log",
}
_MAX_PREVIEW_BYTES = 2_000_000


def _media_ref_path(raw: str, *, base: Path | None = None) -> Path:
    """把工具附图引用解析成绝对路径：接受裸路径与 `file://` URI。

    两个来源：流式帧里的 `ToolImage.path`（绝对路径）与会话事件里的
    `ImageBlock.url`（`file://` URI，见 `agent/loop.py::_image_blocks`）。
    浏览器读不了本地文件，所以由 `/media/file` 统一读成 data URL。相对路径
    按工作区根解析（与其它工作区接口一致），随后仍要过根目录白名单。
    """
    value = raw.strip()
    if not value:
        raise HTTPException(status_code=400, detail="missing path")
    try:
        return _local_media_path(value, base)
    except (OSError, RuntimeError, ValueError):
        raise HTTPException(status_code=400, detail="invalid path") from None


def _local_media_path(value: str, base: Path | None) -> Path:
    if value.startswith("file://"):
        parsed = urlparse(value)
        if parsed.netloc not in ("", "localhost"):
            raise HTTPException(status_code=400, detail="unsupported file url")
        local = url2pathname(parsed.path)
        # Windows 上 url2pathname 可能留下前导斜杠；去掉才是真实盘符路径。
        if os.name == "nt" and local.startswith("/"):
            local = local[1:]
        candidate = Path(local)
    else:
        candidate = Path(value).expanduser()
    if not candidate.is_absolute() and base is not None:
        candidate = base / candidate
    return candidate.resolve()


# 文件树里折叠这些目录：不是"看不见"，而是展开一次就能让面板卡死。
_HIDDEN_DIRS = {
    ".git",
    "node_modules",
    ".venv",
    "__pycache__",
    ".mypy_cache",
    ".ruff_cache",
    ".pytest_cache",
    "dist",
    ".idea",
    ".DS_Store",
    # 运行数据（会话 / 记忆 / spill）。文件面板是给人看项目内容的，不是浏览器的 F12。
    ".ua",
}


def _image_data(raw: bytes, mime: str) -> dict[str, Any]:
    if len(raw) > _MAX_PREVIEW_BYTES:
        return {"kind": "too-large", "size": len(raw), "mime": mime}
    encoded = base64.b64encode(raw).decode("ascii")
    return {
        "kind": "image",
        "mime": mime,
        "dataUrl": f"data:{mime};base64,{encoded}",
        "size": len(raw),
    }


async def _preview_image(target: Path, mime: str, size: int) -> dict[str, Any]:
    if size > _MAX_PREVIEW_BYTES:
        return {"kind": "too-large", "size": size, "mime": mime}

    def read() -> bytes:
        with target.open("rb") as stream:
            return stream.read(_MAX_PREVIEW_BYTES + 1)

    return _image_data(await asyncio.to_thread(read), mime)


async def _preview_file(
    workspace: Workspace, target: Path, *, image_only: bool = False
) -> dict[str, Any]:
    """目录与媒体入口先分别完成授权，再使用同一份读取和异常映射。"""
    try:
        info = await asyncio.to_thread(target.stat)
        if not stat.S_ISREG(info.st_mode):
            raise HTTPException(status_code=404, detail="file not found")

        size = info.st_size
        mime, _ = mimetypes.guess_type(target.name)
        if mime and mime.startswith("image/"):
            return await _preview_image(target, mime, size)

        if image_only:
            raise HTTPException(400, detail="not an image")

        if target.suffix.lower() in _TEXT_SUFFIXES or (mime and mime.startswith("text/")):
            text, truncated = await LocalExecution(workspace).read_text(str(target), limit=200_000)
            # 用 splitlines() 而不是 count("\n")+1：后者对"以换行结尾"的文件会多算一行。
            return {
                "kind": "text",
                "content": text,
                "size": size,
                "truncated": truncated,
                "lines": len(text.splitlines()),
                "mime": mime,
            }
        return {"kind": "binary", "size": size, "mime": mime}
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError, ExecError):
        raise HTTPException(404, detail="file not found") from None
    except OSError:
        raise HTTPException(503, detail="暂时无法读取预览，请检查存储状态后重试") from None


def register_file_routes(api: FastAPI, deps: ApiDeps) -> None:
    @api.get("/workspace/tree")
    async def workspace_tree(path: str = ".", root: str | None = None) -> dict[str, Any]:
        rt = deps.get_runtime()
        workspace = _view_workspace(rt, root)
        private = _private_paths(rt, workspace)
        target = _resolve_in_workspace(workspace, path, private)
        if not target.is_dir():
            raise HTTPException(status_code=400, detail="not a directory")
        entries: list[dict[str, Any]] = []
        for child in target.iterdir():
            try:
                resolved = _resolve_in_workspace(workspace, str(child), private)
                if resolved != child:
                    continue
                is_dir = child.is_dir()
                if is_dir and child.name in _HIDDEN_DIRS:
                    continue
                size = child.stat().st_size if child.is_file() else None
            except (HTTPException, OSError):
                continue
            entries.append(
                {
                    "name": child.name,
                    "path": workspace.display(child),
                    "isDir": is_dir,
                    "size": size,
                }
            )
        entries.sort(key=lambda item: (not item["isDir"], item["name"].lower()))
        return {"path": workspace.display(target), "entries": entries}

    @api.get("/workspace/file")
    async def workspace_file(path: str, root: str | None = None) -> dict[str, Any]:
        rt = deps.get_runtime()
        workspace = _view_workspace(rt, root)
        target = _resolve_in_workspace(workspace, path, _private_paths(rt, workspace))
        return await _preview_file(workspace, target)

    @api.get("/media/file")
    async def media_file(
        request: Request, path: str, session_id: str | None = None
    ) -> dict[str, Any]:
        """工具附图（`read_image` / `read_video` 抽帧）的只读预览。

        会话事件只落 `file://` 路径、不落 base64（一张 1080p 截图进 JSONL 会让
        日志按 GB 增长）；前端要展示缩略图时才按需读成 data URL。只允许工作区与
        `media_frames_dir` 所在的媒体目录（`data_dir/media`，同时覆盖抽帧与
        `read_image` 的降采样副本）内的**图片**——否则这里就是任意文件读取。
        """
        rt = deps.get_runtime()
        log = await deps.open_session(rt, session_id) if session_id else None
        workspace = Workspace(bound_workspace_root(rt, log)) if log else _view_workspace(rt, None)
        target = _media_ref_path(path, base=workspace.root)
        if target.parent == rt.tool_attachment_root and target.name.startswith("view-"):
            if log is None:
                raise HTTPException(403, detail="工具附图需要所属会话")
            image = await asyncio.to_thread(bound_attachment, rt, log, target.stem)
            if image.primary != target:
                raise HTTPException(404, detail="工具附图不存在")
            return _image_data(image.raw, image.media_type)
        if target.is_relative_to(rt.settings.media_frames_dir.parent.resolve()):
            # 视频抽帧和降采样副本是共享数据，不属于当前全局工作区。
            if not getattr(request.state, "ua_control", False) and (
                log is None or not has_tool_image(log, target)
            ):
                raise HTTPException(404, detail="工具附图不存在")
        else:
            target = _resolve_in_workspace(workspace, str(target), _private_paths(rt, workspace))
        return await _preview_file(workspace, target, image_only=True)
