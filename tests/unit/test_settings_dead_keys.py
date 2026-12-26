"""K-09（F-12）：无消费者环境键清理后的 Settings 解析契约。

- `Settings.dev_test_mode` 字段零读取，已删除；`UA_DEV_TEST_MODE` 本身仍有真实消费者
  （`bootstrap/application.py` 与 `world/web/providers/search.py` 直接按环境读取），
  所以这里只验证字段消失、遗留环境键仍被容忍，不验证该开关的行为。
- `UA_TOOL_DESCRIPTIONS_FILE` 仓内零引用（仅用户 `.env` 可能残留），Settings 不消费它。
- `UA_LLM_USAGE_SCHEMA` 有真实运行时消费者（registry / catalog / bootstrap / API），
  保留；Settings 仍把它收进 `llm` 透传字典。
"""

from __future__ import annotations

from pathlib import Path

from universal_agent.config.settings import Settings


def test_dev_test_mode_field_is_removed() -> None:
    assert "dev_test_mode" not in Settings.model_fields


def test_legacy_dead_env_keys_do_not_break_settings_load(tmp_path: Path) -> None:
    settings = Settings.load(
        workspace=tmp_path,
        env={
            "UA_DEV_TEST_MODE": "1",
            "UA_TOOL_DESCRIPTIONS_FILE": "tool_descriptions.json",
            "UA_LLM_USAGE_SCHEMA": "anthropic",
        },
        dotenv=False,
    )
    assert not hasattr(settings, "dev_test_mode")
    # `UA_LLM_*` 仍整体透传给模型层；UA_LLM_USAGE_SCHEMA 是活跃键，不能被清理误删。
    assert settings.llm["UA_LLM_USAGE_SCHEMA"] == "anthropic"


def test_invalid_dev_test_mode_is_ignored_by_settings_load(tmp_path: Path) -> None:
    """字段删除后 Settings 不再校验该键；直接读者按白名单判定（非真值 = 关闭，fail-closed）。"""
    settings = Settings.load(
        workspace=tmp_path,
        env={"UA_DEV_TEST_MODE": "not-a-bool"},
        dotenv=False,
    )
    assert not hasattr(settings, "dev_test_mode")
