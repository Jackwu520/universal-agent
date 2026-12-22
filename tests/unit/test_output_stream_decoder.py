"""StreamDecoder 编码探测回归：cmd 管道的 GBK 输出不得再被解成替换符乱码。

真实故障（2026-12-21）：中文 Windows 上 `dir`/`copy` 等命令往管道里写 GBK，
旧的固定 UTF-8 解码把每段中文都变成 `�`，模型读到乱码就判失败、换命令重试。

探测契约：UTF-8 非法 → 整段缓冲切兜底编码重解，绝不动已交付文本；UTF-8 合法的
非 ASCII 还要过**碰撞裁决**（`系统` 的 GBK 字节恰好是希腊字母 `ϵͳ` 的合法
UTF-8，按可信字符占比择优）；纯 ASCII 前缀两种编码等价，攒到探测上限按 UTF-8
提交；`encoding=` / `UA_SHELL_ENCODING` 强制指定时跳过探测、非法字节 replace 容错。

GBK 探测用例统一 monkeypatch `fallback_encoding` 返回 `gbk`：兜底编码是平台
相关的（中文 Windows = cp936，Linux = utf-8），固定它才能在 CI 上确定性断言。
"""

from __future__ import annotations

import codecs

import pytest

from universal_agent.tool.execution import output as output_module
from universal_agent.tool.execution.output import StreamDecoder, fallback_encoding

GBK_LINE = "系统找不到指定的文件。"
UTF8_LINE = "fatal: 不是 git 仓库（或它的父目录）"


def _decode(chunks: list[bytes], *, encoding: str | None = None) -> str:
    parts: list[str] = []
    decoder = StreamDecoder(parts.append, encoding=encoding)
    for chunk in chunks:
        decoder.feed(chunk)
    decoder.close()
    return "".join(parts)


def _patch_fallback_gbk(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(output_module, "fallback_encoding", lambda: "gbk")


def test_gbk_output_decodes_as_chinese(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_fallback_gbk(monkeypatch)
    assert _decode([GBK_LINE.encode("gbk")]) == GBK_LINE


def test_gbk_split_mid_character_still_decodes(monkeypatch: pytest.MonkeyPatch) -> None:
    # GBK 双字节的"头"悬在 chunk 边界上：UTF-8 严格解码器报非法 → 立即切兜底。
    _patch_fallback_gbk(monkeypatch)
    raw = GBK_LINE.encode("gbk")
    assert _decode([raw[:5], raw[5:]]) == GBK_LINE


def test_gbk_after_ascii_prefix_decodes_fully(monkeypatch: pytest.MonkeyPatch) -> None:
    # ASCII 前缀（两种编码等价）+ GBK 正文：兜底重解必须把前缀也原样带回来。
    _patch_fallback_gbk(monkeypatch)
    raw = b"C:\\> " + GBK_LINE.encode("gbk")
    assert _decode([raw]) == f"C:\\> {GBK_LINE}"


def test_gbk_chunked_into_many_pieces_is_stable(monkeypatch: pytest.MonkeyPatch) -> None:
    # 任意切分（含单字节粒度）都要与一次性喂入结果一致：增量探测器持有半截序列。
    _patch_fallback_gbk(monkeypatch)
    raw = GBK_LINE.encode("gbk")
    assert _decode([raw[i : i + 3] for i in range(0, len(raw), 3)]) == GBK_LINE


def test_gbk_that_is_valid_utf8_resolves_via_plausibility(monkeypatch: pytest.MonkeyPatch) -> None:
    # 碰撞裁决：`系统` 的 GBK 字节（cfb5 cdb3）是希腊字母 ϵͳ 的合法 UTF-8，
    # 严格校验探不出非法——必须按可信字符占比把提交编码裁回 GBK。
    _patch_fallback_gbk(monkeypatch)
    assert _decode(["系统".encode("gbk")]) == "系统"


def test_gbk_collision_arriving_byte_by_byte(monkeypatch: pytest.MonkeyPatch) -> None:
    # 碰撞字节逐字节到达：首个非 ASCII 增量就触发裁决，不得先按 UTF-8 提交。
    _patch_fallback_gbk(monkeypatch)
    raw = "系统".encode("gbk")
    assert _decode([raw[i : i + 1] for i in range(len(raw))]) == "系统"


def test_utf8_output_decodes_as_chinese() -> None:
    assert _decode([UTF8_LINE.encode("utf-8")]) == UTF8_LINE


def test_utf8_multibyte_split_across_chunks_is_safe() -> None:
    # UTF-8 汉字跨 chunk：严格增量解码器必须等齐序列后按 UTF-8 提交，不得出替换符。
    raw = UTF8_LINE.encode("utf-8")
    assert _decode([raw[:9], raw[9:]]) == UTF8_LINE


def test_ascii_only_passthrough_holds_until_close() -> None:
    # 探测期不向 sink 交付文本（提交后才一次性给），close 时按 UTF-8 收尾。
    parts: list[str] = []
    decoder = StreamDecoder(parts.append)
    decoder.feed(b"hello world 123\n")
    assert parts == []
    decoder.close()
    assert "".join(parts) == "hello world 123\n"


def test_ascii_cap_commits_utf8_and_late_gbk_degrades(monkeypatch: pytest.MonkeyPatch) -> None:
    # 探测上限触发提交后，晚到的 GBK 按 UTF-8 replace 降级——这是文档写明的已知边界。
    _patch_fallback_gbk(monkeypatch)
    monkeypatch.setattr(output_module, "_PROBE_COMMIT_BYTES", 4)
    parts: list[str] = []
    decoder = StreamDecoder(parts.append)
    decoder.feed(b"abcd")
    decoder.feed("目录".encode("gbk"))
    decoder.close()
    text = "".join(parts)
    assert text.startswith("abcd")
    assert "目录" not in text


def test_forced_gbk_by_argument_decodes_gbk_bytes() -> None:
    assert _decode([GBK_LINE.encode("gbk")], encoding="gbk") == GBK_LINE


def test_forced_encoding_replaces_invalid_bytes() -> None:
    # 强制模式跳过探测，非法字节与旧行为一致按 replace 容错。
    assert _decode([b"\xff\xfe ok"], encoding="utf-8") == "\ufffd\ufffd ok"


def test_env_override_forces_encoding(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UA_SHELL_ENCODING", "gbk")
    assert _decode([GBK_LINE.encode("gbk")]) == GBK_LINE


def test_fallback_encoding_is_a_usable_codec() -> None:
    name = fallback_encoding()
    assert codecs.lookup(name) is not None
    assert name
