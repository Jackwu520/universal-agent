"""设备仿真夹具的定位（e2e 专用）。

2026-12-11 的目录收敛（`DEC-005`）把 `scripts/` 与 `iot/` 移出了仓库，落在同级的
`ua-extras/` 目录。这些 e2e 用例的价值在于"对着真实 MQTT broker 跑一次闭环"，
脚本不在就等于**夹具缺失**。

缺夹具要报 `skip`，不要报失败：把"没装仿真器"显示成红色，下一个人会去查设备，
而设备根本没问题——错误的红比没有红更浪费时间。
"""

from __future__ import annotations

from pathlib import Path

import pytest

# `tests/e2e/_harness.py` → parents[2] 是仓库根。
ROOT = Path(__file__).resolve().parents[2]
EXTRAS = ROOT.parent / "ua-extras"


def harness_path(*parts: str) -> Path:
    """在仓库内与同级 `ua-extras` 里找仿真脚本；两处都没有就跳过本模块。"""
    for base in (ROOT, EXTRAS):
        candidate = base.joinpath(*parts)
        if candidate.is_file():
            return candidate
    pytest.skip(
        f"设备仿真夹具缺失：{'/'.join(parts)}（找过 {ROOT} 与 {EXTRAS}）",
        allow_module_level=True,
    )
