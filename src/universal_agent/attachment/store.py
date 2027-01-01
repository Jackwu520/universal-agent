"""聊天附件：格式白名单、安全落盘、文本抽取。

设计要点（与既有 `AttachmentStore` 一脉相承，见 mobile/resources/attachments.py）：

1. **文件名由内容哈希生成，绝不用调用方给的名字拼路径**。调用方的文件名只作为
   展示元数据；磁盘名是 `att-<sha16>.<ext>`，天然挡住 `../../` 穿越与覆盖。
2. **落盘后断言父目录仍等于目标目录**——"生成规则没被后人改坏"不能靠记忆。
3. **先写临时文件再原子替换**，中途失败不留半截文件。
4. **目录必须在工作区内**：这样 agent 现成的 `read_file` 工具（它只认工作区
   相对路径、带越界检查）就能直接读取落盘的原文与文本旁路，不必另造读取通道。

文本抽取（"按需读取分析"的关键）：
- 可直接读的文本类（txt/md/csv/json/源码…）：原样落盘，无需旁路。
- 二进制文档（pdf/docx/xlsx）：落原文 + 抽取一份 `.txt` 旁路，agent 用
  `read_file` 读旁路即可分析，不必让模型碰二进制。
- 图片：原样落盘，走既有的 `ToolImage` → `ImageBlock` 多模态链路给模型看。
  抽取库是可选依赖，缺失时**明确报错**，不静默降级成"读不了也没说"。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

from universal_agent.kernel.fs import (
    atomic_write_bytes,
    content_addressed_path,
    store_content_addressed,
)
from universal_agent.tool.types import ActionStatus


class AttachmentError(Exception):
    """能力层附件失败：保留 status/message，避免 capabilities 反向依赖 worlds。"""

    def __init__(self, status: ActionStatus, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def _path_error(path: Path) -> AttachmentError:
    return AttachmentError(ActionStatus.FAILED, f"拒绝写入越界路径：{path}")


# 扩展名 → 规范 mime。白名单之外一律拒绝——"不支持的格式明确提示"。
_TEXT_EXTENSIONS: dict[str, str] = {
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".csv": "text/csv",
    ".json": "application/json",
    ".jsonl": "application/x-ndjson",
    ".log": "text/plain",
    ".py": "text/x-python",
    ".js": "text/javascript",
    ".jsx": "text/javascript",
    ".ts": "text/typescript",
    ".tsx": "text/typescript",
    ".java": "text/x-java-source",
    ".c": "text/x-c",
    ".cpp": "text/x-c++",
    ".h": "text/x-c",
    ".hpp": "text/x-c++",
    ".go": "text/x-go",
    ".rs": "text/x-rust",
    ".rb": "text/x-ruby",
    ".php": "text/x-php",
    ".sh": "text/x-shellscript",
    ".sql": "application/sql",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
    ".toml": "application/toml",
    ".ini": "text/plain",
    ".xml": "application/xml",
    ".html": "text/html",
    ".css": "text/css",
}

_DOCUMENT_EXTENSIONS: dict[str, str] = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xls": "application/vnd.ms-excel",
}

_IMAGE_EXTENSIONS: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
}

_ALL_EXTENSIONS: dict[str, str] = {
    **_TEXT_EXTENSIONS,
    **_DOCUMENT_EXTENSIONS,
    **_IMAGE_EXTENSIONS,
}

SUPPORTED_FORMATS_HINT = (
    "TXT/MD/CSV/JSON/JSONL/日志、常见源码（py/js/ts/java/c/go/rust 等）、"
    "PDF/Word(docx)/Excel(xlsx/xls)、图片（png/jpg/jpeg/webp/gif/bmp）"
)

DEFAULT_MAX_BYTES = 20 * 1024 * 1024  # 20 MiB：单文件上限，防止 base64 撑爆请求。

# 抽取文本旁路的上限：模型上下文有限，超长 cuttings 只留前段并标注截断。
MAX_EXTRACTED_CHARS = 200_000


@dataclass(frozen=True, slots=True)
class AttachmentKind:
    """一种被识别的附件类型。``category`` 决定落盘与抽取策略。"""

    category: str  # text | document | image
    mime: str
    ext: str


@dataclass(frozen=True, slots=True)
class StoredAttachment:
    """落盘后的附件引用。``workspace_path`` 是给 agent `read_file` 用的相对路径。"""

    attachment_id: str
    name: str
    mime: str
    category: str
    size: int
    sha256: str
    workspace_path: str
    text_path: str | None
    extracted: bool
    preview: str | None
    text_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class VerifiedAttachment:
    primary: Path
    raw: bytes
    kind: AttachmentKind
    media_type: str
    inline: bool
    workspace_path: str
    text_path: str | None


def classify(name: str, mime: str | None) -> AttachmentKind | None:
    """按扩展名分类；扩展名是白名单的唯一判据（mime 只做展示，不参与判定）。

    不信任调用方给的 mime：浏览器对 `.csv` 可能报 `application/octet-stream`，
    但扩展名明确。反之，一个 `.exe` 冒充 `image/png` 也过不了白名单。
    """
    ext = Path(name).suffix.lower()
    canonical = _ALL_EXTENSIONS.get(ext)
    if canonical is None:
        return None
    if ext in _TEXT_EXTENSIONS:
        return AttachmentKind("text", canonical, ext)
    if ext in _DOCUMENT_EXTENSIONS:
        return AttachmentKind("document", canonical, ext)
    return AttachmentKind("image", canonical, ext)


def _extract_text(path: Path, ext: str) -> str:
    """从二进制文档抽取纯文本。缺依赖时明确报错，不静默降级。"""
    if ext == ".pdf":
        try:
            from pypdf import PdfReader
        except ImportError as exc:  # pragma: no cover - 依赖缺失路径
            raise AttachmentError(
                ActionStatus.FAILED,
                "PDF 解析缺少可选依赖 pypdf：请安装 "
                'pip install "universal-agent[documents]"（或单独 pip install "pypdf>=4.2"）；'
                "未安装时不会静默返回空正文",
            ) from exc
        reader = PdfReader(str(path))
        parts = [page.extract_text() or "" for page in reader.pages]
        return "\n\n".join(parts)

    if ext == ".docx":
        try:
            from docx import Document
        except ImportError as exc:  # pragma: no cover - 依赖缺失路径
            raise AttachmentError(
                ActionStatus.FAILED,
                "Word 解析缺少可选依赖 python-docx：请安装 "
                'pip install "universal-agent[documents]"（或单独 pip install "python-docx>=1.1"）；'
                "未安装时不会静默返回空正文",
            ) from exc
        doc = Document(str(path))
        parts = [p.text for p in doc.paragraphs]
        for table in doc.tables:
            for row in table.rows:
                parts.append("\t".join(cell.text for cell in row.cells))
        return "\n".join(parts)

    if ext in (".xlsx", ".xls"):
        try:
            from openpyxl import load_workbook  # type: ignore[import-untyped]
        except ImportError as exc:  # pragma: no cover - 依赖缺失路径
            raise AttachmentError(
                ActionStatus.FAILED,
                "Excel 解析缺少可选依赖 openpyxl：请安装 "
                'pip install "universal-agent[documents]"（或单独 pip install "openpyxl>=3.1"）；'
                "未安装时不会静默返回空正文",
            ) from exc
        wb = load_workbook(str(path), read_only=True, data_only=True)
        rows: list[str] = []
        for ws in wb.worksheets:
            rows.append(f"[工作表] {ws.title}")
            for row in ws.iter_rows(values_only=True):
                rows.append("\t".join("" if v is None else str(v) for v in row))
        wb.close()
        return "\n".join(rows)

    raise AttachmentError(ActionStatus.FAILED, f"不支持抽取文本的格式：{ext}")


class ChatAttachmentStore:
    """把聊天附件安全地落进工作区，并返回可被 agent 读取的引用。"""

    def __init__(self, root: Path, workspace: Path, *, max_bytes: int = DEFAULT_MAX_BYTES) -> None:
        self._root = root.expanduser().resolve()
        self._workspace = workspace.expanduser().resolve()
        self._max_bytes = max_bytes

    @property
    def root(self) -> Path:
        """落盘根目录的绝对路径（供 API 层按 id 重新定位文件）。"""
        return self._root

    def _read(self, file: Path) -> bytes:
        if file.parent != self.root or file.resolve(strict=True) != file or not file.is_file():
            raise ValueError("附件位置无效")
        with file.open("rb") as stream:
            raw = stream.read(self._max_bytes + 1)
        if len(raw) > self._max_bytes:
            raise ValueError("附件超过限制")
        return raw

    def verify(
        self,
        aid: str,
        *,
        suffixes: tuple[str, ...],
        digest: str | None,
        text_digest: str | None = None,
    ) -> VerifiedAttachment:
        """以会话获准的扩展名为准，不扫描同名旁路或别的会话所用类型。"""
        original: tuple[Path, bytes, AttachmentKind] | None = None
        types: set[str] = set()
        inline = True
        for suffix in suffixes:
            file = self.root / f"{aid}{suffix}"
            kind = classify(file.name, None)
            if kind is None or kind.ext != suffix:
                raise ValueError("附件类型无效")
            try:
                raw = self._read(file)
            except FileNotFoundError:
                continue
            actual = hashlib.sha256(raw).hexdigest()
            if actual[:16] != aid.partition("-")[2] or (digest is not None and digest != actual):
                raise ValueError("附件内容已变化")
            if original is None:
                original = file, raw, kind
            types.add(kind.mime)
            inline = inline and kind.category == "image"
        if not original:
            raise ValueError("缺少附件原件")
        primary, data, first = original
        text_path = None
        if text_digest is not None and first.category == "document":
            sidecar = self.root / f"{aid}.txt"
            if hashlib.sha256(self._read(sidecar)).hexdigest() != text_digest:
                raise ValueError("附件提取文本已变化")
            text_path = self._relative(sidecar)
        return VerifiedAttachment(
            primary,
            data,
            first,
            first.mime if len(types) == 1 else "application/octet-stream",
            inline,
            self._relative(primary),
            text_path,
        )

    def save(self, raw: bytes, name: str, mime: str | None = None) -> StoredAttachment:
        kind = classify(name, mime)
        if kind is None:
            raise AttachmentError(
                ActionStatus.FAILED,
                f"不支持的附件格式：{name or '(无文件名)'}。支持：{SUPPORTED_FORMATS_HINT}",
            )
        if not raw:
            raise AttachmentError(ActionStatus.FAILED, "附件内容为空")
        if len(raw) > self._max_bytes:
            raise AttachmentError(
                ActionStatus.FAILED,
                f"附件 {len(raw) / (1024 * 1024):.1f} MB 超过上限 "
                f"{self._max_bytes / (1024 * 1024):.1f} MB",
            )

        # 主文件：哈希命名 + 白名单扩展名。父目录断言挡住穿越。
        expected = f"att-{hashlib.sha256(raw).hexdigest()[:16]}"
        for suffix in (kind.ext, ".txt"):
            path = self.root / (expected + suffix)
            if path.resolve() != path:
                raise _path_error(path)
        primary, digest = store_content_addressed(
            self._root, raw, prefix="att", suffix=kind.ext, boundary_error=_path_error
        )
        if self._read(primary) != raw:
            raise AttachmentError(ActionStatus.FAILED, "原件校验失败，请检查附件存储后重试")

        # 文本旁路：文本类读自己，文档类抽一份 .txt，图片无旁路。
        text_path: str | None = None
        text_sha256: str | None = None
        extracted = False
        preview: str | None = None
        if kind.category == "text":
            text_path = self._relative(primary)
            preview = raw.decode("utf-8", errors="replace")[:400]
        elif kind.category == "document":
            text = _extract_text(primary, kind.ext)
            if len(text) > MAX_EXTRACTED_CHARS:
                text = text[:MAX_EXTRACTED_CHARS] + "\n\n[文本已截断，原文更大]"
            sidecar = content_addressed_path(
                self._root, digest, prefix="att", suffix=".txt", boundary_error=_path_error
            )
            atomic_write_bytes(sidecar, text.encode("utf-8"))
            text_sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
            text_path = self._relative(sidecar)
            extracted = True
            preview = text[:400]

        return StoredAttachment(
            attachment_id=f"att-{digest[:16]}",
            name=name,
            mime=kind.mime,
            category=kind.category,
            size=len(raw),
            sha256=digest,
            workspace_path=self._relative(primary),
            text_path=text_path,
            extracted=extracted,
            preview=preview,
            text_sha256=text_sha256,
        )

    def _relative(self, path: Path) -> str:
        resolved = path.resolve()
        if not resolved.is_relative_to(self._workspace):
            raise AttachmentError(
                ActionStatus.FAILED,
                "附件目录不在工作区内，agent 的 read_file 无法读取；请检查 UA_DATA_DIR 配置",
            )
        return resolved.relative_to(self._workspace).as_posix()


__all__ = [
    "SUPPORTED_FORMATS_HINT",
    "ChatAttachmentStore",
    "StoredAttachment",
    "classify",
]
