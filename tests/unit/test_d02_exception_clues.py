"""D02：exit_code 0 但中段有异常时，异常线索不能被治理裁掉。

场景（任务书 seq=37）：组合命令末尾成功 → exit_code=0、is_error=False，
但中段 ModuleNotFoundError 是真实失败。日志摘要既要保留原退出码，
也必须让异常线索在治理头与 $result_governance 里有一行可见证据。
"""

from __future__ import annotations

from universal_agent.tool.result_digest import (
    ResultPolicy,
    build_digest,
    render_header,
)


def _mixed_log() -> str:
    lines = [f"normal output line {i:03d}" for i in range(40)]
    lines.insert(20, "ModuleNotFoundError: No module named 'pytesseract'")
    lines.append("final step ok")
    return "\n".join(lines)


def test_error_clue_survives_budget_clip() -> None:
    digest = build_digest(
        _mixed_log(),
        policy=ResultPolicy.LOG,
        budget_chars=120,  # 远小于原文，强制裁剪
        tool="shell",
        arguments={"command": "echo a & python ocr.py & echo ok"},
        value={"exit_code": 0, "status": "exited"},
        is_error=False,
        code=None,
    )
    assert "exit_code=0" in digest.status
    assert digest.error_clues, "中段异常必须作为代表片段保留"
    assert any("ModuleNotFoundError" in clue for clue in digest.error_clues)
    # 正文里也要保住错误行（不被 _clip 从中间切掉）
    assert "ModuleNotFoundError" in digest.body


def test_error_clue_in_header_and_governance_value() -> None:
    digest = build_digest(
        _mixed_log(),
        policy=ResultPolicy.LOG,
        budget_chars=120,
        tool="shell",
        arguments={"command": "echo a & python ocr.py & echo ok"},
        value={"exit_code": 0},
        is_error=False,
        code=None,
    )
    header = render_header(digest, spill_path=None, spill_ok=True, repeat_count=1, budget_chars=400)
    assert "错误=1条" in header
    assert "异常=" in header
    assert "ModuleNotFoundError" in header
    assert "exit_code=0" in header  # 原退出码不变


def test_no_error_keeps_old_header_verbatim() -> None:
    digest = build_digest(
        "\n".join(f"line {i}" for i in range(5)),
        policy=ResultPolicy.LOG,
        budget_chars=200,
        tool="shell",
        arguments={"command": "echo ok"},
        value={"exit_code": 0},
        is_error=False,
        code=None,
    )
    header = render_header(digest, spill_path=None, spill_ok=True, repeat_count=1)
    assert "错误=" not in header
    assert "异常=" not in header
    assert digest.error_clues == ()
