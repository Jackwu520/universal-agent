"""截图的落盘与引用：T-35（附件存储）的最小可用版。

这一版只做**一件事**：把一张 PNG 字节安全地变成"一个可以引用的文件名 + 元数据"。
不做索引、不做过期清理、不做缩略图——那些等真的需要浏览历史截图时再说，
提前造一个"附件系统"只会多一堆没人调用的接口。

三条安全约束不是形式主义：

1. **文件名由内容哈希生成，绝不由调用方提供。** 只要文件名里有一个可以被外部影响的字符，
   就存在 `../../` 穿越与覆盖任意文件的风险。哈希是十六进制，天然安全。
2. **落盘后校验父目录仍然等于目标目录。** 生成规则已经保证了这一点，
   但"生成规则没被后人改坏"不能靠记忆，要靠断言。
3. **先写临时文件再原子替换。** 中途失败不会留下半张图——半张 PNG 比没有更难查。
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from universal_agent.tools.types import ActionStatus
from universal_agent.worlds.mobile.model import MobileError, ScreenshotRef

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# 8 MiB：1080p 的 PNG 截图通常 1-3 MB，超长截图也很少超过 8 MB。
# 上限存在的意义是拦住"设备返回了一整块原始 framebuffer"这类异常。
_DEFAULT_MAX_BYTES = 8 * 1024 * 1024


class AttachmentStore:
    """把截图存进工作区内的一个目录，并返回相对路径引用。"""

    def __init__(
        self,
        root: Path,
        *,
        workspace_root: Path | None = None,
        max_bytes: int = _DEFAULT_MAX_BYTES,
    ) -> None:
        self._root = root.expanduser().resolve()
        self._workspace = workspace_root.expanduser().resolve() if workspace_root else None
        self._max_bytes = max_bytes

    @property
    def root(self) -> Path:
        return self._root

    def save_png(self, data: bytes) -> ScreenshotRef:
        width, height = _png_size(data)
        if len(data) > self._max_bytes:
            raise MobileError(
                ActionStatus.FAILED,
                f"截图 {len(data) / (1024 * 1024):.1f} MB 超过上限 "
                f"{self._max_bytes / (1024 * 1024):.1f} MB，未保存",
            )

        digest = hashlib.sha256(data).hexdigest()
        name = f"shot-{digest[:16]}.png"
        self._root.mkdir(parents=True, exist_ok=True)
        target = (self._root / name).resolve()

        # 防御性断言：哈希命名的产物必须落在目标目录的**直接**子级。
        # 这不是在怀疑上面的代码，而是在拦住将来某次"顺手支持自定义文件名"的改动。
        if target.parent != self._root:
            raise MobileError(ActionStatus.FAILED, f"拒绝写入越界路径：{target}")

        if not (target.exists() and target.stat().st_size == len(data)):
            tmp = target.with_name(f".{name}.tmp")
            tmp.write_bytes(data)
            os.replace(tmp, target)

        return ScreenshotRef(
            path=_display_path(target, self._workspace),
            width=width,
            height=height,
            bytes=len(data),
            sha256=digest,
        )


def _png_size(data: bytes) -> tuple[int, int]:
    """从 PNG 头部读出宽高。

    只为读两个整数而引入 Pillow 不值得：这两个数在 IHDR 里是固定偏移的大端 uint32，
    而且顺手能验证"这确实是 PNG"——`screencap` 失败时可能返回一段错误文本，
    那种字节流必须在这里被拦住，而不是存成 `.png` 之后再由人发现打不开。
    """
    if len(data) < 24 or not data.startswith(_PNG_SIGNATURE):
        head = data[:16].hex()
        raise MobileError(
            ActionStatus.FAILED,
            f"screencap 返回的不是 PNG（前 16 字节：{head}），可能设备端截屏失败",
        )
    if data[12:16] != b"IHDR":
        raise MobileError(ActionStatus.FAILED, "PNG 缺少 IHDR 块，文件已损坏")
    width = int.from_bytes(data[16:20], "big")
    height = int.from_bytes(data[20:24], "big")
    if width <= 0 or height <= 0:
        raise MobileError(ActionStatus.FAILED, f"PNG 尺寸异常：{width}x{height}")
    return width, height


def _display_path(target: Path, workspace: Path | None) -> str:
    if workspace is not None:
        try:
            return target.relative_to(workspace).as_posix()
        except ValueError:
            pass
    return target.as_posix()


__all__ = ["AttachmentStore"]
