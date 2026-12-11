"""`AttachmentStore.save_png` 的契约测试：PNG 签名不一定在第 0 个字节。

这一组守的是一条**已经在 adbutils 里被踩过、而我们此前恰好没踩到**的坑：
多显示器设备执行 `screencap -p` 时会先打一行警告文本，再输出图像。
以前用 `data.startswith(PNG)` 判定，遇到这种输出会把**合法截图**判成"设备端截屏失败"。

单屏设备（如 SEA-AL10）复现不了这条分支，所以只能用构造数据覆盖。
这组用例是纯离线的，不证明真机行为，只证明"给定这种字节流，我们的分类是对的"。
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

import pytest

from universal_agent.extensions.capabilities.contracts.types import ActionStatus
from universal_agent.extensions.worlds.mobile.resources.attachments import AttachmentStore
from universal_agent.extensions.worlds.mobile.resources.model import MobileError

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _png(width: int = 4, height: int = 3) -> bytes:
    """造一张结构完整的最小 PNG：签名 + IHDR + IDAT + IEND。"""
    row = b"\x00" + bytes((10, 20, 30)) * width
    raw = row * height

    def chunk(kind: bytes, payload: bytes) -> bytes:
        return (
            struct.pack(">I", len(payload))
            + kind
            + payload
            + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)
        )

    return (
        _PNG_SIGNATURE
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def _store(tmp_path: Path) -> AttachmentStore:
    return AttachmentStore(tmp_path / "attachments", workspace_root=tmp_path)


def test_plain_png_is_saved_with_real_size(tmp_path: Path) -> None:
    ref = _store(tmp_path).save_png(_png(4, 3))
    assert (ref.width, ref.height) == (4, 3)
    assert ref.bytes == len(_png(4, 3))
    assert Path(tmp_path / "attachments" / Path(ref.path).name).is_file()


def test_warning_before_signature_is_trimmed_not_rejected(tmp_path: Path) -> None:
    """多显示器：警告文本在签名之前。必须裁掉前缀并正常出图。"""
    body = _png(4, 3)
    noisy = b"WARNING: could not read display 4619827259835644672\n" + body

    ref = _store(tmp_path).save_png(noisy)

    assert (ref.width, ref.height) == (4, 3)
    # 哈希与长度必须基于裁剪后的数据：把诊断文本算进去会让同一张图哈希不同。
    assert ref.bytes == len(body)
    saved = Path(tmp_path / "attachments" / Path(ref.path).name)
    assert saved.read_bytes() == body


def test_no_png_signature_fails_instead_of_faking_success(tmp_path: Path) -> None:
    with pytest.raises(MobileError) as exc:
        _store(tmp_path).save_png(b"error: cannot take screenshot\n")

    assert exc.value.status is ActionStatus.FAILED
    assert "不是 PNG" in exc.value.message
    # 失败时不应落盘任何文件。
    assert not (tmp_path / "attachments").exists() or not any(
        (tmp_path / "attachments").iterdir()
    )


def test_empty_data_fails_with_its_own_message(tmp_path: Path) -> None:
    with pytest.raises(MobileError) as exc:
        _store(tmp_path).save_png(b"")

    assert exc.value.status is ActionStatus.FAILED
    assert "空数据" in exc.value.message


def test_truncated_png_fails_on_structure_not_on_signature(tmp_path: Path) -> None:
    """签名对、结构坏：必须报"损坏"，不能因为签名在就放过。"""
    truncated = _png(4, 3)[:20]  # 只剩签名 + 半个 IHDR

    with pytest.raises(MobileError) as exc:
        _store(tmp_path).save_png(truncated)

    assert exc.value.status is ActionStatus.FAILED
    assert "IHDR" in exc.value.message or "不是 PNG" in exc.value.message


def test_zero_dimension_png_is_rejected(tmp_path: Path) -> None:
    """IHDR 里宽高为 0：结构上能读出数来，但图是废的。"""
    bad = (
        _PNG_SIGNATURE
        + b"\x00\x00\x00\r"
        + b"IHDR"
        + struct.pack(">IIBBBBB", 0, 0, 8, 2, 0, 0, 0)
        + b"\x00\x00\x00\x00"
    )
    with pytest.raises(MobileError) as exc:
        _store(tmp_path).save_png(bad)

    assert exc.value.status is ActionStatus.FAILED
    assert "尺寸异常" in exc.value.message
