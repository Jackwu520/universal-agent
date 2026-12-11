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

## PNG 签名不一定在第 0 个字节

`screencap -p` 在多显示器设备上会在 PNG **前面**打一行警告文本再输出图像
（adbutils 的 `__trim_png` 存在的唯一理由，见 `adbutils/screenshot.py:120`）。
所以这里不能用 `data.startswith(PNG)` 判定"这是不是截图"：那会把一张**合法**的
截图判成失败，而且是"设备端截屏失败"这种最容易误导人的说法。

正确的做法是定位签名、把前缀裁掉，再校验裁剪后的数据。裁剪只丢诊断文本，
不动 PNG 本身；裁剪之后仍然要求 IHDR 与尺寸合法，所以"伪造成功"的路没有被打开——
没有签名就直接失败，有签名但结构坏了同样失败。
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from universal_agent.extensions.capabilities.contracts.types import ActionStatus
from universal_agent.extensions.worlds.mobile.resources.model import MobileError, ScreenshotRef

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
        # 先裁掉 PNG 签名之前的字节：多显示器设备的 `screencap -p` 会先打印
        # 一行警告。哈希、长度、落盘全部基于**裁剪后**的数据，
        # 否则 sha256 会把诊断文本也算进去，同一张图在不同设备上哈希不同。
        data = trim_to_png(data)
        width, height = png_size(data)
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

    def absolute(self, ref: ScreenshotRef) -> Path:
        """引用的**绝对路径**。

        落盘名字是内容哈希、且只允许落在 `root` 的直接子级（见 `save_png` 的断言），
        所以 `ref.path` 的文件名就是磁盘上的名字——即使 `_display_path` 把它改写成了
        相对工作区的形式。附图（`ToolImage.path`）需要绝对路径，因为下游是 LLM 适配器，
        它不知道工作区在哪。
        """
        return (self._root / Path(ref.path).name).resolve()

    def save_model_jpeg(self, data: bytes) -> ScreenshotRef:
        """把截图压成给模型看的 `.jpg` 并落盘，返回引用（供 `ToolImage.path` 用）。

        与 `save_png` 分开而不是加参数：两者的用途不同——PNG 是**存档**（人要复核、
        要能看清每一个像素），JPEG 是**给模型看的一眼**（100~220KB，长边
        `MODEL_IMAGE_MAX_SIDE`）。
        合成一个函数，签名里就会出现 `compress=...` 这种"两个都要照顾"的分支。
        """
        return self._store_jpeg(to_model_jpeg(data))

    def save_image(self, data: bytes, media_type: str) -> ScreenshotRef:
        """外部来源（MCP server / 第三方工具）给的图片字节 → 落盘并返回引用。

        与 `save_model_jpeg` 的差别只有一处：那个的输入永远是 `screencap` 的 PNG，
        这个的格式由对方决定（JPEG / PNG / WebP 都见过）。所以这里不假设格式，
        交给 Pillow 判定；格式不合法的字节流会在**压缩时**失败，而不是存成
        `.jpg` 之后由人发现打不开。

        `media_type` 目前只用于错误信息：网关给的 `mimeType` 不一定准（见过标
        `image/png` 实际是 JPEG 的），真正的判据必须是字节本身。
        """
        return self._store_jpeg(compress_for_model(data, media_type=media_type))

    def _store_jpeg(self, jpeg: bytes) -> ScreenshotRef:
        width, height = _jpeg_size(jpeg)
        digest = hashlib.sha256(jpeg).hexdigest()
        name = f"view-{digest[:16]}.jpg"
        self._root.mkdir(parents=True, exist_ok=True)
        target = (self._root / name).resolve()
        if target.parent != self._root:
            raise MobileError(ActionStatus.FAILED, f"拒绝写入越界路径：{target}")
        if not target.exists():
            tmp = target.with_name(f".{name}.tmp")
            tmp.write_bytes(jpeg)
            os.replace(tmp, target)
        return ScreenshotRef(
            path=_display_path(target, self._workspace),
            width=width,
            height=height,
            bytes=len(jpeg),
            sha256=digest,
        )


def trim_to_png(data: bytes) -> bytes:
    """定位 PNG 签名并返回从签名开始的数据；找不到就明确失败。

    用 `find` 而不是 `startswith`：签名之前可能有 `screencap` 的警告行。
    裁剪掉的是设备端的诊断文本，不是图像内容——PNG 的完整性由紧随其后的
    `png_size`（IHDR + 尺寸）继续把关，所以这一层只负责"找到起点"，
    **不负责"证明这一定是好图"**。
    """
    index = data.find(_PNG_SIGNATURE)
    if index < 0:
        if not data:
            raise MobileError(
                ActionStatus.FAILED,
                "screencap 返回了空数据（0 字节），设备端截屏没有产出任何内容",
            )
        head = data[:16].hex()
        raise MobileError(
            ActionStatus.FAILED,
            f"screencap 返回的不是 PNG（{len(data)} 字节，前 16 字节：{head}），"
            "可能设备端截屏失败",
        )
    return data[index:]


def png_size(data: bytes) -> tuple[int, int]:
    """从 PNG 头部读出宽高。

    只为读两个整数而引入 Pillow 不值得：这两个数在 IHDR 里是固定偏移的大端 uint32，
    而且顺手能验证"这确实是 PNG"——`screencap` 失败时可能返回一段错误文本，
    那种字节流必须在这里被拦住，而不是存成 `.png` 之后再由人发现打不开。

    入参必须是 `trim_to_png` 的产物。`startswith` 在这里是**内部不变式**的断言，
    不是对外部数据的判据：外部数据里签名之前有没有垃圾，由 `trim_to_png` 决定。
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


# 给模型看的图要**压过**再发。1080x2400 的 PNG 是 2~3MB，base64 之后 3~4MB，
# 一次 observe 就能把一个 9B 本地模型的上下文塞满，首 token 要等几十秒。
# 压成 JPEG 之后通常只剩 100~220KB，而"按钮在哪、写着什么"这种判断完全够用——
# 这张图是给眼睛用的，不是给存档用的。
#
# 长边取 1600，是实测出来的下限，不是估的（小米平板 5 的桌面截图，问主模型
# qwen3.5:9b 五个能核对的问题：状态栏时间、电量数字、带角标的应用、某应用出现几次、
# 第一行第三个应用）：
#
# | 长边 | 体积 | 答对（5 题 × 3 轮） | 总耗时 |
# |---|---|---|---|
# | 不带图 | — | 0/15（每次都**编**一个时间和电量） | 0.7s |
# | 1280 | 75KB | 12/15（状态栏里的电量数字三次全错） | 1.4s |
# | 1600 | 110KB | 15/15 | 1.1s |
# | 1920 / 2560 | 144KB / 217KB | 15/15 | 1.4s / 2.6s |
#
# 1280 丢的是屏幕上最小的那档字（状态栏）；再大没有多答对一题，只多花 token。
MODEL_IMAGE_MAX_SIDE = 1600
_MODEL_IMAGE_QUALITY = 70


def to_model_jpeg(data: bytes, *, max_side: int = MODEL_IMAGE_MAX_SIDE) -> bytes:
    """把截图压成一份"看得清又不贵"的 JPEG。

    这一层只做两件事里的一件：**先把 `screencap` 的前缀垃圾裁掉**，然后交给
    `compress_for_model` 压。两者的分工是：这里知道"输入来自 adb"，
    那里只知道"输入的是一张图"。

    压缩本身见 `compress_for_model` 的说明。
    """
    return compress_for_model(trim_to_png(data), max_side=max_side)


def compress_for_model(
    data: bytes, *, media_type: str = "", max_side: int = MODEL_IMAGE_MAX_SIDE
) -> bytes:
    """任意来源的图片字节 → 一份"看得清又不贵"的 JPEG。

    `to_model_jpeg` 与 `save_image` 都走这里：前者先把 PNG 签名前的 adb 警告裁掉，
    后者直接喂外部字节。所以这个函数**不假设格式**——文件头由 Pillow 判定，
    但会拒绝空输入，并在解析失败时把前 16 字节带进错误里：
    "对方返回了一段错误文本而不是图"是这类通道最常见的故障，只说"打不开"
    等于把唯一有用的证据扔掉。

    Pillow 是可选依赖：没装就明确失败。静默退回原图会把 3MB 塞进请求，
    静默退回"不附图"会让模型以为自己看过画面——两种都比报错糟。
    """
    try:
        from PIL import Image  # 可选依赖：只有真的要附图时才需要它
    except ImportError as exc:  # pragma: no cover - 依赖缺失是环境问题
        raise MobileError(
            ActionStatus.FAILED,
            "无法压缩图片：未安装 Pillow。装一下 `pip install Pillow` 再试；"
            "这一版不会退回发送原始字节（一张 1080p PNG 编码后有 3~4MB）",
        ) from exc

    import io

    if not data:
        raise MobileError(ActionStatus.FAILED, "图片数据为空（0 字节），没有任何内容可发")
    try:
        # 两个变量而不是复用 `image`：`Image.open()` 的静态类型是 `ImageFile`，
        # 复用它会让 `convert()` 的返回值被 mypy 判成类型不兼容——而这是真的，
        # 只是原代码靠 mypy 没跑到那一行才没暴露。
        with Image.open(io.BytesIO(data)) as source:
            rgb = source.convert("RGB")
            width, height = rgb.size
            scale = min(1.0, max_side / max(width, height))
            if scale < 1.0:
                rgb = rgb.resize(
                    (max(1, round(width * scale)), max(1, round(height * scale))),
                    Image.Resampling.LANCZOS,
                )
            buffer = io.BytesIO()
            rgb.save(buffer, format="JPEG", quality=_MODEL_IMAGE_QUALITY, optimize=True)
            return buffer.getvalue()
    except Exception as exc:
        head = data[:16].hex()
        raise MobileError(
            ActionStatus.FAILED,
            f"无法解码图片（声明类型 {media_type or '未提供'}，{len(data)} 字节，"
            f"前 16 字节：{head}）：{type(exc).__name__}",
        ) from exc


def _jpeg_size(data: bytes) -> tuple[int, int]:
    """从 JPEG 的 SOF 段读出宽高；读不到就返回 (0, 0)。

    只为填 `ScreenshotRef` 的两个展示字段，值不值得解析：不值得（这只是给人看的），
    但"返回一个错的数字"更糟，所以读不到就说不知道。
    """
    index = 2
    while index + 9 < len(data):
        if data[index] != 0xFF:
            index += 1
            continue
        marker = data[index + 1]
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB):
            height = int.from_bytes(data[index + 5 : index + 7], "big")
            width = int.from_bytes(data[index + 7 : index + 9], "big")
            return width, height
        length = int.from_bytes(data[index + 2 : index + 4], "big")
        index += 2 + max(length, 2)
    return 0, 0




__all__ = [
    "MODEL_IMAGE_MAX_SIDE",
    "AttachmentStore",
    "png_size",
    "to_model_jpeg",
    "trim_to_png",
]
