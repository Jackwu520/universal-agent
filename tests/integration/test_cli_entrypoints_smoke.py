"""CLI / 入口 smoke 测试（13-09）。

入口核查：
- `pyproject.toml` `[project.scripts]` 声明 `ua = universal_agent.interfaces.cli.cli:main`；
  实际可运行模块入口为 `python -m universal_agent`（`src/universal_agent/__main__.py`），
  Typer 应用为 `universal_agent.interfaces.cli.cli:app`。
- `applications/{headless,local,personal}/main.py` 是把 profile 铺进环境变量后
  `insert` 子命令再调同一份 Typer `app`，`--help` 不会进入交互或模型调用。
- `applications/runtime_profile.py <name>` 只读打印生效配置。

覆盖边界：只跑 `--help` 与 `skills` / `status` / `tools` 三个只读安全子命令；
不触发模型请求、不写用户目录（全部状态钉在 `tmp_path`）、不启动常驻服务。
`python -m universal_agent.bootstrap.mcp_serve` 没有 `__main__`，记 NOT_RUN。
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from universal_agent.interfaces.cli.cli import app

_TIMEOUT = 30.0
_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _restore_logging_state() -> None:
    """CLI 进入时可能把 root logger 调到 UA_LOG_LEVEL；退出后恢复，避免污染后续用例。"""
    root_level = logging.root.level
    disable = logging.root.manager.disable
    yield
    logging.root.setLevel(root_level)
    logging.root.manager.disable = disable


def _isolated_env(tmp_path: Path) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("UA_") and key != "PYTHONPATH"
    }
    data = tmp_path / "data"
    env.update(
        {
            "PYTHONPATH": str(_ROOT / "src"),
            "UA_DATA_DIR": str(data),
            "UA_SKILLS_DIR": str(data / "skills"),
            "UA_MEMORY_FILE": str(data / "memory.jsonl"),
            "UA_MCP_SERVERS_FILE": str(data / "mcp.json"),
            "UA_LLM_BASE_URL": "http://127.0.0.1:1/v1",
            "UA_LLM_API_KEY": "cli-smoke-test-only",
            "UA_LLM_MODEL": "cli-smoke-test-only",
            "UA_LOG_LEVEL": "ERROR",
            "PYTHONDONTWRITEBYTECODE": "1",
            # 固定 rich/typer 帮助的渲染宽度与样式：否则不同 CI runner 的终端宽度
            # 会把选项名截断成 `--permi…`，断言结果随环境漂移。
            "COLUMNS": "200",
            "LINES": "50",
            "NO_COLOR": "1",
        }
    )
    return env


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _cli_env_override(tmp_path: Path) -> dict[str, str | None]:
    """给 CliRunner 的 env：先清掉继承的 UA_*，再钉住隔离值。"""
    override: dict[str, str | None] = {key: None for key in os.environ if key.startswith("UA_")}
    override.update(_isolated_env(tmp_path))
    return override


def _run_cli(
    args: list[str], tmp_path: Path, *, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, *args],
        cwd=cwd or tmp_path,
        env=_isolated_env(tmp_path),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=_TIMEOUT,
        check=False,
    )


@pytest.mark.parametrize(
    "subcommand",
    ["chat", "run", "mcp-serve", "sessions", "show", "export", "tools", "status", "stop", "skills"],
)
def test_cli_runner_subcommand_help(tmp_path: Path, subcommand: str) -> None:
    result = CliRunner().invoke(app, [subcommand, "--help"], env=_cli_env_override(tmp_path))
    assert result.exit_code == 0, f"{subcommand} --help 失败: {result.output}"
    assert "Usage:" in result.output
    assert subcommand in result.output


def test_cli_runner_root_help(tmp_path: Path) -> None:
    result = CliRunner().invoke(app, ["--help"], env=_cli_env_override(tmp_path))
    assert result.exit_code == 0
    assert "Universal Agent 命令行" in result.output
    for name in ("chat", "run", "mcp-serve", "tools", "status", "skills", "orchestration"):
        assert name in result.output


def test_cli_runner_orchestration_report_help(tmp_path: Path) -> None:
    runner = CliRunner()
    env = _cli_env_override(tmp_path)
    group_help = runner.invoke(app, ["orchestration", "--help"], env=env)
    assert group_help.exit_code == 0, group_help.output
    for name in (
        "report",
        "ask",
        "check",
        "send",
        "status",
        "questions",
        "answer",
        "task",
        "gate",
        "message",
    ):
        assert name in group_help.output
    report_help = runner.invoke(app, ["orchestration", "report", "--help"], env=env)
    assert report_help.exit_code == 0, report_help.output
    for option in ("--dispatch", "--outcome", "--summary", "--files"):
        assert option in report_help.output
    ask_help = runner.invoke(app, ["orchestration", "ask", "--help"], env=env)
    assert ask_help.exit_code == 0, ask_help.output
    for option in ("--dispatch", "--question", "--options", "--timeout", "--no-wait"):
        assert option in ask_help.output
    answer_help = runner.invoke(app, ["orchestration", "answer", "--help"], env=env)
    assert answer_help.exit_code == 0, answer_help.output
    for option in ("--answer", "--by"):
        assert option in answer_help.output
    check_help = runner.invoke(app, ["orchestration", "check", "--help"], env=env)
    assert check_help.exit_code == 0, check_help.output
    for option in ("--dispatch", "--reader", "--peek", "--ack", "--limit", "--json"):
        assert option in check_help.output
    send_help = runner.invoke(app, ["orchestration", "send", "--help"], env=env)
    assert send_help.exit_code == 0, send_help.output
    for option in ("--dispatch", "--subject", "--body", "--type", "--to", "--reply-to"):
        assert option in send_help.output


def test_cli_runner_orchestration_control_help(tmp_path: Path) -> None:
    runner = CliRunner()
    env = _cli_env_override(tmp_path)
    expectations = {
        ("task", "create"): ("--spec", "--deps", "--assignee"),
        ("task", "dispatch"): ("--participant", "--prompt", "--timeout"),
        ("task", "output"): (),
        ("gate", "create"): ("--question", "--options"),
        ("gate", "resolve"): ("--resolution",),
        ("message", "send"): ("--subject", "--body", "--to", "--type", "--reply-to"),
        ("message", "ack"): ("--reader", "--json"),
    }
    for (group, command), options in expectations.items():
        result = runner.invoke(app, ["orchestration", group, command, "--help"], env=env)
        assert result.exit_code == 0, f"{group} {command} --help 失败: {result.output}"
        for option in options:
            assert option in result.output


def test_cli_runner_readonly_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    env = _cli_env_override(tmp_path)

    skills = runner.invoke(app, ["skills"], env=env)
    assert skills.exit_code == 0, skills.output
    assert "没有技能" in skills.output

    status = runner.invoke(app, ["status"], env=env)
    # 独立后端未启动时 status_backend 返回 1，这是只读探测的预期契约。
    assert status.exit_code == 1, status.output
    assert "未运行" in status.output

    tools = runner.invoke(app, ["tools"], env=env)
    assert tools.exit_code == 0, tools.output
    assert "read_file" in tools.output
    assert "list_dir" in tools.output


def test_module_entrypoint_help_and_readonly(tmp_path: Path) -> None:
    help_run = _run_cli(["-m", "universal_agent", "--help"], tmp_path)
    assert help_run.returncode == 0, help_run.stderr
    assert "Universal Agent 命令行" in help_run.stdout

    mcp_help = _run_cli(["-m", "universal_agent", "mcp-serve", "--help"], tmp_path)
    assert mcp_help.returncode == 0, mcp_help.stderr
    mcp_help_text = _plain(mcp_help.stdout)
    assert "--permission" in mcp_help_text
    assert "stdio" in mcp_help_text

    tools_run = _run_cli(["-m", "universal_agent", "tools"], tmp_path)
    assert tools_run.returncode == 0, tools_run.stderr
    assert "read_file" in tools_run.stdout

    status_run = _run_cli(["-m", "universal_agent", "status"], tmp_path)
    assert status_run.returncode == 1, status_run.stderr
    assert "未运行" in status_run.stdout


@pytest.mark.parametrize(
    "script",
    ["headless/main.py", "local/main.py", "personal/main.py"],
)
def test_application_entrypoint_help(tmp_path: Path, script: str) -> None:
    result = _run_cli([str(_ROOT / "applications" / script), "--help"], tmp_path)
    assert result.returncode == 0, f"{script} --help 失败: {result.stderr}"
    assert "Usage:" in result.stdout


def test_runtime_profile_entrypoint_readonly(tmp_path: Path) -> None:
    result = _run_cli([str(_ROOT / "applications" / "runtime_profile.py"), "personal"], tmp_path)
    assert result.returncode == 0, result.stderr
    assert "UA_PERMISSION=allow" in result.stdout
