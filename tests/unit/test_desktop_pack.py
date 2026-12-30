"""桌面打包脚本的静态约束：参数必须带上图标、前端、非 py 资源与入口。"""

from __future__ import annotations

from universal_agent.interfaces.desktop import _entry, pack


def test_pack_assets_exist_and_icon_is_valid_ico() -> None:
    assert pack.ENTRY.is_file()
    assert pack.ICON.is_file()
    # ICO 文件头：保留位 0 + 类型 1（图标）+ 图像数 >= 1。
    header = pack.ICON.read_bytes()[:6]
    assert header[:4] == b"\x00\x00\x01\x00"
    assert int.from_bytes(header[4:6], "little") >= 1
    assert pack.SENSITIVE_JSON.is_file()


def test_pyinstaller_args_include_frontend_resources_and_hidden_imports() -> None:
    args = pack.pyinstaller_args()
    assert args[:2] == ["-m", "PyInstaller"]
    assert args[-1] == str(pack.ENTRY)
    assert "--windowed" in args
    assert args[args.index("--icon") + 1] == str(pack.ICON)
    add_datas = [args[i + 1] for i, item in enumerate(args) if item == "--add-data"]
    assert any(item.endswith(("frontend/dist", "frontend\\dist")) for item in add_datas)
    assert any("sensitive_features.json" in item for item in add_datas)
    hidden = {args[i + 1] for i, item in enumerate(args) if item == "--hidden-import"}
    assert "uvicorn.logging" in hidden
    assert "psutil" in hidden
    assert "uvicorn.lifespan.on" in hidden


def test_entry_point_exposes_main() -> None:
    assert callable(_entry.main)


def test_project_version_is_non_empty() -> None:
    assert pack.project_version().startswith("0.1.0")
