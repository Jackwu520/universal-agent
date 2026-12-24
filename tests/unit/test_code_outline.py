"""`code_outline`：跨语言解析、大纲渲染、分节维护与工具契约测试。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from universal_agent.bootstrap.default_tools import build_default_tools
from universal_agent.kernel.errors import ErrorCode
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.definitions.code_outline import (
    MAX_OUTLINE_BYTES,
    MAX_OUTLINE_LIMIT,
    MAX_OUTLINE_SECTIONS,
    CodeOutlineArgs,
    SectionEdit,
    SectionPlan,
    apply_section_edits,
    build_code_outline_tools,
    detect_language,
    format_outline_text,
    outline_for_language,
    plan_section_comments,
)
from universal_agent.tool.execution.local import (
    ExecError,
    LocalExecution,
    Workspace,
)
from universal_agent.tool.types import ResultPolicy, ToolContext, ToolDefinition, ToolOutcome

SAMPLE_PY = "\n".join(
    [
        "# ===== 配置 =====",  # 1
        "class Config:",  # 2
        "    async def load(self):",  # 3
        "        pass",  # 4
        "",  # 5
        "# ----- 入口 -----",  # 6
        "def main():",  # 7
        "    pass",  # 8
    ]
)

MAINTAIN_PY = "\n".join(
    [
        '"""模块说明。"""',  # 1
        "",  # 2
        "# 加载配置",  # 3
        "def load_config():",  # 4
        "    pass",  # 5
        "",  # 6
        "# ===== 已有分节 =====",  # 7
        "def existing():",  # 8
        "    pass",  # 9
        "",  # 10
        "def save_config():",  # 11
        "    pass",  # 12
    ]
)


def _tools(root: Path) -> dict[str, ToolDefinition]:
    execution = LocalExecution(Workspace(root))
    return {tool.name: tool for tool in build_code_outline_tools(execution)}


def _call(tool: ToolDefinition, args: CodeOutlineArgs) -> ToolOutcome:
    ctx = ToolContext(session_id="s_outline", turn=1, step=1)
    return asyncio.run(tool.handler(ctx, args))


# ————————————————————————— 语言识别与解析 —————————————————————————


def test_detect_language_by_extension_and_unknown_fallback() -> None:
    assert detect_language("src/app.py") == ("python", "Python")
    assert detect_language(r"C:\proj\App.TSX") == ("typescript", "TypeScript")
    assert detect_language("main.rs") == ("rust", "Rust")
    assert detect_language("web/index.html") == ("html", "HTML")
    assert detect_language("notes.md") == ("markdown", "Markdown")
    assert detect_language("README") == ("plaintext", "纯文本")
    assert detect_language("data.bin") == ("plaintext", "纯文本")


def test_python_outline_sections_and_symbols() -> None:
    outline = outline_for_language(SAMPLE_PY, "python")

    assert outline.language == "python"
    assert outline.lines == 8
    assert [(s.n, s.title) for s in outline.sections] == [(1, "配置"), (6, "入口")]
    assert [(s.n, s.type, s.name) for s in outline.symbols] == [
        (2, "class", "Config"),
        (3, "function", "load"),
        (7, "function", "main"),
    ]


def test_javascript_outline_functions_arrows_cases_and_sections() -> None:
    source = "\n".join(
        [
            "// ==== 初始化 ====",  # 1
            "export async function initApp() {",  # 2
            "  return 1",  # 3
            "}",  # 4
            "const fetchData = async (url) => {",  # 5
            "  return url",  # 6
            "}",  # 7
            "const detail = (err && x) || String(err);",  # 8 普通表达式，不是箭头函数
            "const multi = (a = {x: 1},",  # 9 跨行箭头函数
            "  b) => a",  # 10
            "function plain() {",  # 11
            "  switch (x) {",  # 12
            "    case 'open':",  # 13
            '    case "close":',  # 14
            "  }",  # 15
            "}",  # 16
        ]
    )
    outline = outline_for_language(source, "javascript")

    assert [(s.n, s.title) for s in outline.sections] == [(1, "初始化")]
    assert [(s.n, s.type, s.name) for s in outline.symbols] == [
        (2, "function", "initApp"),
        (5, "arrow", "fetchData"),
        (9, "arrow", "multi"),
        (11, "function", "plain"),
        (13, "case", "open"),
        (14, "case", "close"),
    ]


@pytest.mark.parametrize(
    ("lang", "source", "expected"),
    [
        ("go", "func (s *Server) Handle(w http.ResponseWriter) {", [(1, "function", "Handle")]),
        ("go", "type Server struct {", [(1, "class", "Server")]),
        ("rust", "pub async fn run(args: Args) -> Result<()> {", [(1, "function", "run")]),
        ("rust", "pub struct State {", [(1, "class", "State")]),
        ("java", "public static void main(String[] args) {", [(1, "function", "main")]),
        ("java", "public class Main {", [(1, "class", "Main")]),
        ("c", "static int add(int a, int b) {", [(1, "function", "add")]),
        ("cpp", "class Engine {", [(1, "class", "Engine")]),
        ("csharp", "public void Update(int dt) {", [(1, "function", "Update")]),
        ("swift", "func greet(name: String) {", [(1, "function", "greet")]),
        ("kotlin", "fun solve(x: Int) {", [(1, "function", "solve")]),
        ("shell", "deploy() {", [(1, "function", "deploy")]),
        ("shell", "function cleanup {", [(1, "function", "cleanup")]),
        ("sql", "CREATE OR REPLACE FUNCTION calc_total()", [(1, "function", "calc_total")]),
        ("ruby", "def process!(x)", [(1, "function", "process!")]),
        ("ruby", "class Worker", [(1, "class", "Worker")]),
        ("php", "public function handle($req) {", [(1, "function", "handle")]),
        ("php", "abstract class Base {", [(1, "class", "Base")]),
    ],
)
def test_language_rules_extract_symbols(
    lang: str, source: str, expected: list[tuple[int, str, str]]
) -> None:
    outline = outline_for_language(source, lang)
    assert [(s.n, s.type, s.name) for s in outline.symbols] == expected


def test_markdown_headings_and_comment_sections_are_sections() -> None:
    markdown = "\n".join(["# 总览", "", "## 细节", "", "<!-- ===== 备注 ===== -->", "正文"])
    outline = outline_for_language(markdown, "markdown")
    assert [(s.n, s.title) for s in outline.sections] == [(1, "总览"), (3, "细节"), (5, "备注")]


def test_generic_section_and_plaintext_fallback() -> None:
    outline = outline_for_language("# ==== 数据加载 ====\nload_data()\n", "plaintext")
    assert [(s.n, s.title) for s in outline.sections] == [(1, "数据加载")]
    assert outline.symbols == []
    # 未知语言 id 回退 plaintext，不抛错
    assert outline_for_language("# ==== A ====\n", "brainfuck").language == "plaintext"


# ————————————————————————— 大纲渲染 —————————————————————————


def test_format_outline_text_navigation_and_symbol_index() -> None:
    outline = outline_for_language(SAMPLE_PY, "python")
    text = format_outline_text("src/app.py", outline)

    assert text.startswith("# src/app.py · 大纲")
    assert "共 8 行；分节 2 个，符号 3 个。" in text
    assert "## 分节导航（序号 · 起始行-结束行 · 标题）" in text
    assert "1. 1-5  配置" in text
    assert "2. 6-8  入口" in text
    assert "## 符号索引（行号 · 类型 · 名称）" in text
    assert "2  class  Config" in text
    assert "3  function  load" in text
    assert "7  function  main" in text
    assert "本次返回 3 条 / 共 3 条 / offset=0 / limit=200。" in text
    assert "未取完" not in text


def test_format_outline_text_pagination_filter_and_sections_only() -> None:
    outline = outline_for_language(SAMPLE_PY, "python")

    paged = format_outline_text("app.py", outline, offset=1, limit=1)
    assert "本次返回 1 条 / 共 3 条 / offset=1 / limit=1。" in paged
    assert "未取完：用 offset=2 续取。" in paged

    tail = format_outline_text("app.py", outline, offset=2, limit=1)
    assert "7  function  main" in tail
    assert "未取完" not in tail

    filtered = format_outline_text("app.py", outline, section="入口")
    assert "（已按分节「入口」过滤）" in filtered
    assert "本次返回 1 条 / 共 1 条（分节「入口」内） / offset=0 / limit=200。" in filtered
    assert "7  function  main" in filtered
    assert "2  class  Config" not in filtered

    missing = format_outline_text("app.py", outline, section="不存在")
    assert "没有标题包含「不存在」的分节。" in missing
    assert "## 符号索引（行号 · 类型 · 名称）" not in missing

    only = format_outline_text("app.py", outline, sections_only=True)
    assert "## 分节导航" in only
    assert "（sectionsOnly：本次不列符号索引）" in only
    assert "## 符号索引" not in only

    # limit 越界被夹到 1..500（0 视作 1，超过 500 视作 500）
    assert "limit=500" in format_outline_text("app.py", outline, limit=9999)
    assert "limit=1" in format_outline_text("app.py", outline, limit=0)


# ————————————————————————— 分节维护（纯计算） —————————————————————————


def test_plan_section_comments_doc_block_priority_and_skip() -> None:
    plans = [
        SectionPlan(title="配置加载", start_name="load_config"),
        SectionPlan(title="已有", symbol_names=["existing"]),
        SectionPlan(title="保存", symbol_names=["save_config"]),
        SectionPlan(title="缺失", symbol_names=["missing"]),
    ]
    edits = plan_section_comments(MAINTAIN_PY, "python", plans)

    assert [(e.line, e.text) for e in edits] == [
        (3, "# ===== 配置加载 ====="),
        (11, "# ===== 保存 ====="),
    ]
    updated = apply_section_edits(MAINTAIN_PY, edits)
    lines = updated.split("\n")
    # 插在该符号紧邻的注释块之前（第 3 行的「# 加载配置」随函数一起下移）
    assert lines[2] == "# ===== 配置加载 ====="
    assert lines[3] == "# 加载配置"
    assert lines[4] == "def load_config():"
    assert lines[11] == "# ===== 保存 ====="
    assert lines[12] == "def save_config():"
    # 幂等：再算一次不会重复插入（已有分节注释的符号跳过）
    assert plan_section_comments(updated, "python", plans) == []


def test_plan_section_comments_picks_earliest_symbol_and_dedupes() -> None:
    plans = [
        SectionPlan(title="先到先得", symbol_names=["save_config", "load_config"]),
        SectionPlan(title="同一行不重复", start_name="load_config"),
        SectionPlan(title="   ", start_name="save_config"),
    ]
    edits = plan_section_comments(MAINTAIN_PY, "python", plans)
    assert [(e.line, e.text) for e in edits] == [(3, "# ===== 先到先得 =====")]


def test_plan_section_comments_sanitizes_title_single_line() -> None:
    title = "  Bad\nTitle   with  spaces " + "x" * 200 + "\nimport os"
    edits = plan_section_comments(
        MAINTAIN_PY, "python", [SectionPlan(title=title, start_name="save_config")]
    )
    assert len(edits) == 1
    text = edits[0].text
    assert "\n" not in text and "\r" not in text
    assert text.startswith("# ===== Bad Title with spaces ")
    assert text.endswith(" =====")
    # 标题截断到 120 字符 + 前后装饰
    assert len(text) == len("# ===== ") + 120 + len(" =====")


def test_plan_section_comments_js_inserts_before_jsdoc_block() -> None:
    source = "\n".join(
        [
            "const x = 1",  # 1
            "",  # 2
            "/** 文档注释",  # 3
            " * 多行",  # 4
            " */",  # 5
            "export async function run() {}",  # 6
            "",  # 7
            "const helper = async () => 1",  # 8
        ]
    )
    edits = plan_section_comments(
        source,
        "javascript",
        [
            SectionPlan(title="入口", start_name="run"),
            SectionPlan(title="辅助", start_name="helper"),
        ],
    )
    assert [(e.line, e.text) for e in edits] == [
        (3, "// ===== 入口 ====="),
        (8, "// ===== 辅助 ====="),
    ]


def test_apply_section_edits_rejects_out_of_range_line() -> None:
    with pytest.raises(ValueError, match="插入行号越界"):
        apply_section_edits("a\nb", [SectionEdit(line=5, text="# x")])


# ————————————————————————— 工具 handler：read —————————————————————————


def test_tool_read_outline_value_and_guidance(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text(SAMPLE_PY, encoding="utf-8")
    tool = _tools(tmp_path)["code_outline"]

    outcome = _call(tool, CodeOutlineArgs(path="src/app.py"))

    assert outcome.is_error is False
    assert outcome.content.startswith("# src/app.py · 大纲")
    assert "共 8 行；分节 2 个，符号 3 个。" in outcome.content
    assert "（语言：Python。大纲仅供定位；要某段正文请用 read_file " in outcome.content
    assert "offset（起始行）/limit（行数）" in outcome.content
    value = outcome.value
    assert isinstance(value, dict)
    assert value["path"] == "src/app.py"
    assert value["action"] == "read"
    assert value["language"] == "python"
    assert value["language_label"] == "Python"
    assert value["lines"] == 8
    assert value["sections_count"] == 2
    assert value["symbols_count"] == 3
    assert value["returned"] == 3
    assert value["scoped_count"] == 3
    assert value["offset"] == 0
    assert value["limit"] == 200
    assert value["truncated"] is False


def test_tool_read_section_filter_sections_only_and_paging(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text(SAMPLE_PY, encoding="utf-8")
    tool = _tools(tmp_path)["code_outline"]

    only = _call(tool, CodeOutlineArgs(path="app.py", sections_only=True))
    assert only.is_error is False
    assert "（sectionsOnly：本次不列符号索引）" in only.content
    assert "## 符号索引" not in only.content

    filtered = _call(tool, CodeOutlineArgs(path="app.py", section="入口"))
    assert "2. 6-8  入口" in filtered.content
    assert "已按分节「入口」过滤" in filtered.content
    assert "（分节「入口」内）" in filtered.content
    assert filtered.value["returned"] == 1  # type: ignore[index]

    paged = _call(tool, CodeOutlineArgs(path="app.py", offset=1, limit=1))
    assert "本次返回 1 条 / 共 3 条 / offset=1 / limit=1。" in paged.content
    assert "未取完：用 offset=2 续取。" in paged.content
    assert paged.value["returned"] == 1  # type: ignore[index]


def test_tool_explicit_language_override_and_unknown(tmp_path: Path) -> None:
    (tmp_path / "script.txt").write_text(
        "# ===== 节 =====\ndef foo():\n    pass\n", encoding="utf-8"
    )
    tool = _tools(tmp_path)["code_outline"]

    detected = _call(tool, CodeOutlineArgs(path="script.txt"))
    assert detected.is_error is False
    assert detected.value["language"] == "plaintext"  # type: ignore[index]
    assert detected.value["symbols_count"] == 0  # type: ignore[index]

    forced = _call(tool, CodeOutlineArgs(path="script.txt", language="py"))
    assert forced.is_error is False
    assert forced.value["language"] == "python"  # type: ignore[index]
    assert forced.value["symbols_count"] == 1  # type: ignore[index]
    assert "语言：Python" in forced.content

    bad = _call(tool, CodeOutlineArgs(path="script.txt", language="brainfuck"))
    assert bad.is_error is True
    assert bad.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)
    assert "未知语言：brainfuck" in bad.content


def test_tool_rejects_binary_with_guidance(tmp_path: Path) -> None:
    (tmp_path / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    tool = _tools(tmp_path)["code_outline"]

    outcome = _call(tool, CodeOutlineArgs(path="pic.png"))

    assert outcome.is_error is True
    assert outcome.code == str(ErrorCode.TOOL_FAILED)
    assert "不是文本源码" in outcome.content
    assert "read_image" in outcome.content
    assert "read_video" in outcome.content


def test_tool_missing_directory_and_escape_errors(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (tmp_path / "outside.py").write_text("def nope():\n    pass\n", encoding="utf-8")
    (workspace / "sub").mkdir()
    tool = _tools(workspace)["code_outline"]

    with pytest.raises(ExecError) as missing:
        _call(tool, CodeOutlineArgs(path="nope.py"))
    assert missing.value.code is ErrorCode.EXEC_FAILED
    assert "file not found" in missing.value.message

    with pytest.raises(ExecError) as directory:
        _call(tool, CodeOutlineArgs(path="sub"))
    assert directory.value.code is ErrorCode.EXEC_FAILED
    assert "is a directory" in directory.value.message

    with pytest.raises(ExecError) as escape:
        _call(tool, CodeOutlineArgs(path="../outside.py"))
    assert escape.value.code is ErrorCode.EXEC_PATH_ESCAPE


def test_large_file_is_capped_marked_truncated_and_refuses_maintain(tmp_path: Path) -> None:
    big = "def first():\n    pass\n" + ("# padding\n" * 220_000)
    assert len(big.encode("utf-8")) > MAX_OUTLINE_BYTES
    target = tmp_path / "big.py"
    target.write_text(big, encoding="utf-8")
    tool = _tools(tmp_path)["code_outline"]

    outcome = _call(tool, CodeOutlineArgs(path="big.py", limit=5))

    assert outcome.is_error is False
    assert outcome.value["truncated"] is True  # type: ignore[index]
    assert "文件超过 2 MB，只解析了开头部分" in outcome.content
    assert outcome.content.startswith("# big.py · 大纲")

    before = target.read_bytes()
    refused = _call(
        tool,
        CodeOutlineArgs(
            path="big.py",
            action="maintain",
            sections=[SectionPlan(title="入口", start_name="first")],
        ),
    )
    assert refused.is_error is True
    assert refused.code == str(ErrorCode.TOOL_FAILED)
    assert "maintain 不改写" in refused.content
    assert target.read_bytes() == before


# ————————————————————————— 工具 handler：maintain —————————————————————————


def test_tool_maintain_inserts_sections_and_is_idempotent(tmp_path: Path) -> None:
    target = tmp_path / "app.py"
    target.write_text(
        "def alpha():\n    return 1\n\n\ndef beta():\n    return 2\n", encoding="utf-8"
    )
    tool = _tools(tmp_path)["code_outline"]
    args = CodeOutlineArgs(
        path="app.py",
        action="maintain",
        sections=[SectionPlan(title="入口", start_name="beta")],
        limit=10,
    )

    first = _call(tool, args)

    assert first.is_error is False
    assert "已在 app.py 插入 1 处分节注释" in first.content
    assert "# ===== 入口 =====" in target.read_text(encoding="utf-8")
    value = first.value
    assert isinstance(value, dict)
    assert value["action"] == "maintain"
    assert value["inserted"] == 1
    assert value["inserted_lines"] == [5]
    assert value["lines_before"] == 7
    assert value["lines_after"] == 8
    assert value["sections_count"] == 1
    assert value["truncated"] is False
    assert "1. 5-8  入口" in first.content

    # 幂等：同一分区再维护一次不会叠注释，且明确报「没有可写入的分节」
    updated = target.read_text(encoding="utf-8")
    second = _call(tool, args)
    assert second.is_error is True
    assert second.code == str(ErrorCode.TOOL_FAILED)
    assert "没有可写入的分节" in second.content
    assert target.read_text(encoding="utf-8") == updated


def test_tool_maintain_requires_sections_and_rejects_too_many(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("def alpha():\n    pass\n", encoding="utf-8")
    tool = _tools(tmp_path)["code_outline"]

    missing = _call(tool, CodeOutlineArgs(path="app.py", action="maintain"))
    assert missing.is_error is True
    assert missing.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)
    assert "maintain 需要提供 sections" in missing.content

    too_many = _call(
        tool,
        CodeOutlineArgs(
            path="app.py",
            action="maintain",
            sections=[
                SectionPlan(title=f"节 {i}", start_name="alpha")
                for i in range(MAX_OUTLINE_SECTIONS + 1)
            ],
        ),
    )
    assert too_many.is_error is True
    assert too_many.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)
    assert f"sections 过多（上限 {MAX_OUTLINE_SECTIONS} 个分区）" in too_many.content


def test_tool_maintain_refuses_non_utf8_without_touching_file(tmp_path: Path) -> None:
    target = tmp_path / "gbk.py"
    raw = "def alpha():\n    # 中文注释\n".encode("gbk")
    target.write_bytes(raw)
    tool = _tools(tmp_path)["code_outline"]

    outcome = _call(
        tool,
        CodeOutlineArgs(
            path="gbk.py",
            action="maintain",
            sections=[SectionPlan(title="入口", start_name="alpha")],
        ),
    )

    assert outcome.is_error is True
    assert outcome.code == str(ErrorCode.TOOL_FAILED)
    assert "不是合法 UTF-8 文本" in outcome.content
    assert target.read_bytes() == raw
    # 只读大纲仍可用（非法字节按替换字符解码，并提示编码问题）
    read = _call(tool, CodeOutlineArgs(path="gbk.py"))
    assert read.is_error is False
    assert "不是合法 UTF-8 文本" in read.content
    assert "alpha" in read.content


def test_tool_maintain_preserves_crlf_and_bom(tmp_path: Path) -> None:
    target = tmp_path / "app.py"
    source = "\ufeffdef alpha():\r\n    pass\r\n\r\ndef beta():\r\n    pass\r\n"
    target.write_bytes(source.encode("utf-8"))
    tool = _tools(tmp_path)["code_outline"]

    outcome = _call(
        tool,
        CodeOutlineArgs(
            path="app.py",
            action="maintain",
            sections=[SectionPlan(title="入口", start_name="beta")],
        ),
    )

    assert outcome.is_error is False
    raw = target.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig")
    assert "# ===== 入口 =====\r\n" in text
    assert text.endswith("def beta():\r\n    pass\r\n")
    assert "\n" not in text.replace("\r\n", "")


# ————————————————————————— 契约、装配与登记 —————————————————————————


def test_definition_metadata_danger_parallel_and_schema(tmp_path: Path) -> None:
    tool = _tools(tmp_path)["code_outline"]

    assert tool.name == "code_outline"
    assert tool.danger is DangerLevel.READ
    assert tool.always_visible is False
    assert tool.category == "search_files"
    assert tool.priority == 8
    assert tool.target_args == ("path",)
    assert tool.concurrency_safe is False
    assert tool.spillable is False
    assert tool.result_policy is ResultPolicy.TEXT
    assert tool.danger_when is not None and tool.parallel_when is not None
    assert tool.danger_when({"action": "maintain"}) is DangerLevel.WRITE
    assert tool.danger_when({"action": "read"}) is DangerLevel.READ
    assert tool.danger_when({}) is DangerLevel.READ
    assert tool.parallel_when({"action": "read"}) is True
    assert tool.parallel_when({"action": "maintain"}) is False
    assert tool.parallel_when({}) is True

    schema = tool.schema()
    assert schema.name == "code_outline"
    assert "源码大纲" in schema.description
    props = schema.parameters["properties"]
    assert set(props) == {
        "path",
        "action",
        "language",
        "sections_only",
        "offset",
        "limit",
        "section",
        "sections",
    }
    assert schema.parameters["required"] == ["path"]
    assert props["action"]["enum"] == ["read", "maintain"]
    assert props["limit"]["maximum"] == MAX_OUTLINE_LIMIT
    assert props["offset"]["minimum"] == 0


def test_default_assembly_and_read_only_registries(tmp_path: Path) -> None:
    names = [tool.name for tool in build_default_tools(LocalExecution(Workspace(tmp_path)))]
    assert names.count("code_outline") == 1
    assert names.count("delete_path") == 1
    assert names.index("read_file") < names.index("code_outline") < names.index("shell")

    from universal_agent.agent.drift import _READ_TOOLS as drift_read_tools
    from universal_agent.security.service import _READ_TOOLS as security_read_tools

    assert "code_outline" in security_read_tools
    assert "code_outline" in drift_read_tools
