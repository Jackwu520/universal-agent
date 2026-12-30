"""TASK-01/02/03 扩展能力兼容性：Skill 完整包、渐进式发现加载、统一状态与启停。

只覆盖任务书的最小验收点，用本地轻量夹具；不依赖网络与真实模型。
"""

from __future__ import annotations

import asyncio
import io
import json
import stat
import sys
import zipfile
from pathlib import Path

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.mcp.client import McpError
from universal_agent.model.registry import LlmRegistry, ModelSelection
from universal_agent.security.permission import PermissionMode
from universal_agent.skill.access import (
    LoadSkillArgs,
    ReadSkillResourceArgs,
    SearchSkillsArgs,
    build_skill_access_tools,
)
from universal_agent.skill.install import (
    install_from_directory,
    install_from_url,
    install_from_zip_bytes,
    uninstall_skill,
)
from universal_agent.skill.skill import (
    CATALOG_MAX_SKILLS,
    SkillError,
    SkillRegistry,
    SkillSource,
    parse_skill_markdown,
)
from universal_agent.tool.types import ToolContext

_SELECTION = ModelSelection(provider="fake", model="m")


def _ctx(session_id: str = "s_test") -> ToolContext:
    return ToolContext(session_id=session_id, turn=1, step=1)


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    data = tmp_path / ".ua"
    base = Settings(
        workspace=tmp_path,
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
        home_world="mock",
        mobile_world="off",
        task_driver=False,
    )
    return base.model_copy(update=overrides)


def _registry() -> LlmRegistry:
    registry = LlmRegistry()
    registry.register(FakeLlm([text_stream("ok")]), name="fake", make_default=_SELECTION)
    return registry


def _write_skill(root: Path, name: str, body: str, *, extra: str = "") -> Path:
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {name} 的说明\n{extra}---\n{body}\n",
        encoding="utf-8",
    )
    return folder


def _zip_bytes(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def test_package_install_preserves_resources_and_manifest(tmp_path: Path) -> None:
    """完整技能包：SKILL.md + 附表资源全部保留，清单记录来源/版本/指纹。"""
    src = tmp_path / "pkg"
    (src / "scripts").mkdir(parents=True)
    (src / "references").mkdir()
    (src / "SKILL.md").write_text(
        "---\n"
        "name: pkg-demo\n"
        "description: |\n"
        "  多行描述第一行\n"
        "  第二行\n"
        "version: 1.2.3\n"
        "when:\n"
        "  - 打包\n"
        "  - 演示\n"
        "---\n"
        "# 流程\n正文步骤。\n",
        encoding="utf-8",
    )
    (src / "scripts" / "run.py").write_text("print('hi')\n", encoding="utf-8")
    (src / "references" / "guide.md").write_text("参考资料\n", encoding="utf-8")

    root = tmp_path / "skills"
    registry = SkillRegistry.load_dir(root)
    skill = install_from_directory(registry, src)

    assert skill.name == "pkg-demo"
    assert skill.version == "1.2.3"
    assert skill.when == ("打包", "演示")
    assert "第二行" in skill.description
    installed = root / "pkg-demo"
    assert (installed / "scripts" / "run.py").read_text(encoding="utf-8") == "print('hi')\n"
    assert (installed / "references" / "guide.md").read_text(encoding="utf-8") == "参考资料\n"
    assert set(skill.resources) >= {"scripts/run.py", "references/guide.md"}
    manifest = json.loads((installed / ".ua-skill.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "pkg-demo"
    assert manifest["version"] == "1.2.3"
    assert manifest["fingerprint"] == skill.fingerprint
    assert "scripts/run.py" in manifest["files"]
    assert registry.get("pkg-demo") is not None

    # 更新（overwrite）：替换内容并刷新指纹。
    (src / "scripts" / "run.py").write_text("print('v2')\n", encoding="utf-8")
    updated = install_from_directory(registry, src, overwrite=True)
    assert updated.fingerprint != skill.fingerprint
    assert "v2" in (installed / "scripts" / "run.py").read_text(encoding="utf-8")
    assert not list(root.glob(".pkg-demo.old-*"))


def test_yaml_standard_frontmatter_fields(tmp_path: Path) -> None:
    """标准 YAML：块/折叠多行、列表、嵌套 metadata、allowed-tools 与自定义字段。"""
    from universal_agent.skill.frontmatter import FrontmatterError, parse_yaml_frontmatter

    skill = parse_skill_markdown(
        "---\n"
        "name: pdf-tools\n"
        "description: >\n"
        "  折叠 描述\n"
        "  第二行\n"
        "license: MIT\n"
        "allowed-tools: Read Bash(git:*)\n"
        "when: [文档, 'PDF 文件']\n"
        "metadata:\n"
        "  version: 9.9.9\n"
        "  tags:\n"
        "    - 排版\n"
        "    - 提取\n"
        "---\n正文。\n",
        origin=tmp_path / "SKILL.md",
    )
    assert skill.version == "9.9.9"
    assert skill.license == "MIT"
    assert skill.tools == ("Read", "Bash(git:*)")
    assert skill.when == ("文档", "PDF 文件")
    assert skill.metadata["tags"] == ["排版", "提取"]
    assert "折叠 描述" in skill.description
    try:
        parse_yaml_frontmatter("items: [a, b")
    except FrontmatterError:
        pass
    else:  # pragma: no cover
        raise AssertionError("unclosed flow collection was accepted")


def test_zip_path_traversal_and_symlink_rejected(tmp_path: Path) -> None:
    """恶意包：路径穿越、绝对路径、符号链接、超量条目都被拒且不留半安装文件。"""
    root = tmp_path / "skills"
    registry = SkillRegistry.load_dir(root)
    valid = "---\nname: evil\ndescription: 正常描述\n---\n正文。\n".encode()

    for bad_name in ("../evil.txt", "/abs.txt", "C:/win.txt", "pkg/../../evil.txt"):
        data = _zip_bytes({bad_name: b"x", "SKILL.md": valid})
        try:
            install_from_zip_bytes(registry, data, source="test")
        except SkillError:
            pass
        else:  # pragma: no cover
            raise AssertionError(f"malicious zip entry accepted: {bad_name}")
        assert not (tmp_path / "evil.txt").exists()
        assert not (root / "evil").exists()

    symlink = io.BytesIO()
    with zipfile.ZipFile(symlink, "w") as archive:
        info = zipfile.ZipInfo("link")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(info, "/etc/passwd")
        archive.writestr("SKILL.md", valid)
    try:
        install_from_zip_bytes(registry, symlink.getvalue(), source="test")
    except SkillError:
        pass
    else:  # pragma: no cover
        raise AssertionError("symlink zip entry accepted")
    assert registry.names == ()
    assert not (root / "evil").exists()

    many = {f"f{i}.txt": b"x" for i in range(201)}
    many["SKILL.md"] = valid
    try:
        install_from_zip_bytes(registry, _zip_bytes(many), source="test")
    except SkillError:
        pass
    else:  # pragma: no cover
        raise AssertionError("oversized file-count zip accepted")
    assert registry.names == ()


async def test_single_file_install_and_uninstall(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    registry = SkillRegistry.load_dir(root)
    text = "---\nname: single\ndescription: 单文件技能\n---\n只读不改。\n"

    async def fake_fetch(url: str) -> str:
        return text

    skill = await install_from_url(registry, "https://example.com/SKILL.md", fetch_text=fake_fetch)
    assert skill.name == "single"
    assert (root / "single" / "SKILL.md").read_text(encoding="utf-8") == text
    assert registry.names == ("single",)

    removed = uninstall_skill(registry, "single")
    assert "single" in removed
    assert registry.names == ()
    assert not (root / "single").exists()


def test_l0_catalog_is_bounded_and_hides_body(tmp_path: Path) -> None:
    skills = [
        parse_skill_markdown(
            f"---\nname: skill-{i:02d}\ndescription: {'很长的说明' * 30}\n---\n正文{i}。\n"
        )
        for i in range(CATALOG_MAX_SKILLS + 5)
    ]
    registry = SkillRegistry(skills)
    source = SkillSource(registry)
    catalog = source.catalog_text()
    listed = [line for line in catalog.splitlines() if line.startswith("- ")]
    assert 0 < len(listed) <= CATALOG_MAX_SKILLS
    assert len(catalog) < 2200
    assert "search_skills" in catalog
    assert all("正文" not in line for line in listed)
    block = source.contribute()
    assert block is not None
    assert "正文0" not in block.body


def test_skill_activation_parallel_dedup_and_disable(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    _write_skill(root, "alpha", "ALPHA_BODY_MARKER 第一步。")
    _write_skill(root, "beta", "BETA_BODY_MARKER 第二步。")
    registry = SkillRegistry.load_dir(root)
    source = SkillSource(registry, session_id="s1")

    source.observe("/alpha /beta 处理任务")
    assert source.active_names == ("alpha", "beta")
    block = source.contribute()
    assert block is not None
    assert "ALPHA_BODY_MARKER" in block.body and "BETA_BODY_MARKER" in block.body

    # 重复激活不重复注入。
    source.observe("/alpha 再来一次")
    again = source.contribute()
    assert again is not None
    assert again.body.count("ALPHA_BODY_MARKER") == 1

    # 禁用后立即退出发现/目录/注入范围，且已有激活被撤销。
    registry.set_enabled("beta", False)
    assert "beta" not in source.catalog_text()
    after = source.contribute()
    assert after is not None
    assert "BETA_BODY_MARKER" not in after.body
    assert source.active_names == ("alpha",)


def test_search_and_resource_tools_boundaries(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    folder = root / "nowhen"
    folder.mkdir(parents=True)
    # 标准 Skill：没有 `when` 字段，仍可被 search_skills 发现并加载。
    (folder / "SKILL.md").write_text(
        "---\nname: nowhen\ndescription: 部署检查流程\n---\n做部署检查。\n",
        encoding="utf-8",
    )
    (folder / "references").mkdir()
    (folder / "references" / "checklist.md").write_text("STEP_ONE 检查端口\n", encoding="utf-8")
    (folder / "secret.txt").write_text("OUTSIDE_SECRET", encoding="utf-8")
    registry = SkillRegistry.load_dir(root)
    tools = {tool.name: tool.handler for tool in build_skill_access_tools(registry)}

    async def run() -> None:
        searched = await tools["search_skills"](_ctx(), SearchSkillsArgs(query="部署"))
        assert not searched.is_error
        assert "nowhen" in searched.value["results"]

        loaded = await tools["load_skill"](_ctx(), LoadSkillArgs(name="nowhen"))
        assert not loaded.is_error
        assert "做部署检查" in loaded.content
        assert loaded.value["activated"] is True
        assert "references/checklist.md" in loaded.content

        text = await tools["read_skill_resource"](
            _ctx(), ReadSkillResourceArgs(name="nowhen", path="references/checklist.md")
        )
        assert not text.is_error
        assert "STEP_ONE" in text.content

        for bad in (
            "../secret.txt",
            "references/../../x",
            "/etc/passwd",
            "C:/Windows/win.ini",
            ".ua-skill.json",
        ):
            denied = await tools["read_skill_resource"](
                _ctx(), ReadSkillResourceArgs(name="nowhen", path=bad)
            )
            assert denied.is_error, bad
            assert "OUTSIDE_SECRET" not in denied.content

        registry.set_enabled("nowhen", False)
        blocked = await tools["load_skill"](_ctx(), LoadSkillArgs(name="nowhen"))
        assert blocked.is_error
        no_resource = await tools["read_skill_resource"](
            _ctx(), ReadSkillResourceArgs(name="nowhen", path="references/checklist.md")
        )
        assert no_resource.is_error
        hidden = await tools["search_skills"](_ctx(), SearchSkillsArgs(query="部署"))
        assert hidden.value["results"] == []

    asyncio.run(run())


def test_runtime_skill_toggle_persists_across_restart(tmp_path: Path) -> None:
    data = tmp_path / ".ua"
    _write_skill(data / "skills", "coding", "先读再改。")

    async def run() -> None:
        runtime = await Runtime.create(_settings(tmp_path), llm=_registry())
        try:
            status = runtime.skill_status("coding")
            assert status["state"] == "enabled_available"
            assert runtime.skill_status("ghost")["state"] == "not_installed"
            disabled = runtime.set_skill_enabled("coding", False)
            assert disabled["ok"] is True and disabled["changed"] is True
            assert disabled["state"] == "installed_disabled"
            assert runtime.skill_statuses()[0]["enabled"] is False
            worlds = json.loads((data / "worlds.json").read_text(encoding="utf-8"))
            assert worlds["skill:coding"] is False
        finally:
            await runtime.close()

        again = await Runtime.create(_settings(tmp_path), llm=_registry())
        try:
            assert again.skill_status("coding")["state"] == "installed_disabled"
            restored = again.set_skill_enabled("coding", True)
            assert restored["ok"] is True and restored["state"] == "enabled_available"
            # `orchestration` 是随运行时内置的技能（path=None，随仓库分发），与磁盘技能
            # 并列出现在目录里；磁盘装回来的 `coding` 恢复启用。
            assert again.skills.discoverable_names == ("coding", "orchestration")
            views = again.extensions_status()
            assert set(views["state_labels"]) == {
                "not_installed",
                "installed_disabled",
                "enabled_available",
                "missing_dependency",
                "config_error",
                "runtime_error",
            }
            assert any(item["name"] == "coding" for item in views["skills"])
        finally:
            await again.close()

    asyncio.run(run())


def test_runtime_mcp_bad_config_and_missing_dependency_isolated(tmp_path: Path) -> None:
    servers = [
        {"name": "nodep", "command": ["no-such-exe-xyz-12345"], "enabled": True},
        {
            "name": "badcfg",
            "command": "not-a-list",
            "enabled": True,
            "env": {"SECRET_TOKEN": "sk-super-secret-value"},
        },
    ]
    (tmp_path / "mcp.json").write_text(json.dumps({"servers": servers}), encoding="utf-8")

    async def run() -> None:
        settings = _settings(
            tmp_path,
            mcp_servers_file=tmp_path / "mcp.json",
            allow_external_tools=True,
        )
        runtime = await Runtime.create(settings, llm=_registry())
        try:
            missing = runtime.mcp_server_status("nodep")
            assert missing["state"] == "missing_dependency"
            assert missing["state_label"] == "缺少依赖"
            assert missing["missing_dependencies"]
            broken = runtime.mcp_server_status("badcfg")
            assert broken["state"] == "config_error"
            assert broken["state_label"] == "配置错误"
            dumped = json.dumps(runtime.extensions_status(), ensure_ascii=False)
            assert "sk-super-secret-value" not in dumped
            assert not {"t_echo"} & set(runtime.tools.names)
            assert runtime.external_tools_enabled is True
        finally:
            await runtime.close()

    asyncio.run(run())


def test_runtime_mcp_disable_persists_and_reenable(tmp_path: Path) -> None:
    server = Path(__file__).parents[1] / "fixtures" / "mcp_echo_server.py"
    (tmp_path / "mcp.json").write_text(
        json.dumps(
            {
                "servers": [
                    {
                        "name": "echo",
                        "command": [sys.executable, str(server)],
                        "enabled": True,
                        "prefix": "t",
                        "timeout_s": 20,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    async def run() -> None:
        settings = _settings(
            tmp_path,
            mcp_servers_file=tmp_path / "mcp.json",
            allow_external_tools=True,
        )
        runtime = await Runtime.create(settings, llm=_registry())
        try:
            assert "t_echo" in runtime.tools.names
            assert runtime.mcp_server_status("echo")["state"] == "enabled_available"
            stale = runtime.tools.require("t_echo")

            off = await runtime.set_mcp_server_enabled("echo", False)
            assert off["ok"] is True and off["changed"] is True
            assert "t_echo" not in runtime.tools.names
            assert runtime.mcp_server_status("echo")["state"] == "installed_disabled"
            # 已加载过的工具定义即使被旧一轮带到提示词里，禁用后调用也必须被拒。
            denied = await stale.handler(_ctx(), stale.args_model.model_validate({"text": "hi"}))
            assert denied.is_error and "已禁用" in denied.content
            worlds = json.loads((tmp_path / ".ua" / "worlds.json").read_text(encoding="utf-8"))
            assert worlds["mcp:echo"] is False
        finally:
            await runtime.close()

        again = await Runtime.create(settings, llm=_registry())
        try:
            assert "t_echo" not in again.tools.names
            assert again.mcp_server_status("echo")["state"] == "installed_disabled"
            on = await again.set_mcp_server_enabled("echo", True)
            assert on["ok"] is True
            assert on["state"] == "enabled_available"
            assert "t_echo" in again.tools.names
        finally:
            await again.close()

    asyncio.run(run())


def test_model_discovers_and_loads_skill_in_one_turn(tmp_path: Path) -> None:
    """脚本化模型自主完成 search → load → read_resource（不依赖 when 预先激活）。"""
    data = tmp_path / ".ua"
    folder = data / "skills" / "deploy"
    (folder / "references").mkdir(parents=True)
    (folder / "SKILL.md").write_text(
        "---\nname: deploy\ndescription: 部署发布流程\n---\nDEPLOY_BODY_MARKER 按步骤发布。\n",
        encoding="utf-8",
    )
    (folder / "references" / "checklist.md").write_text(
        "CHECKLIST_SENTINEL 先检查端口\n", encoding="utf-8"
    )
    script = [
        tool_stream([("c1", "search_skills", {"query": "部署"})]),
        tool_stream([("c2", "load_skill", {"name": "deploy"})]),
        tool_stream(
            [
                (
                    "c3",
                    "read_skill_resource",
                    {"name": "deploy", "path": "references/checklist.md"},
                )
            ]
        ),
        text_stream("完成"),
    ]
    fake = FakeLlm(script)
    registry = LlmRegistry()
    registry.register(fake, name="fake", make_default=_SELECTION)

    async def run() -> None:
        runtime = await Runtime.create(_settings(tmp_path), llm=registry)
        try:
            log = await runtime.new_session(title="deploy")
            agent = runtime.agent(log)
            agent.send("帮我部署这个项目")
            result = await agent.run_turn()
            assert result is not None
            assert fake.calls == 4
            first_request = repr(fake.requests[0])
            # L0 目录里只有名字，未使用的技能正文不进上下文。
            assert "deploy" in first_request
            assert "DEPLOY_BODY_MARKER" not in first_request
            # 后续按需读取到了资源内容，且技能已登记为该会话激活。
            assert any("CHECKLIST_SENTINEL" in repr(req) for req in fake.requests)
            assert "deploy" in runtime.skills.active.active_for(str(log.session_id))
        finally:
            await runtime.close()

    asyncio.run(run())


# 保持导入被使用：McpError 在 MCP 装配异常路径中是预期异常类型。
assert issubclass(McpError, Exception)
