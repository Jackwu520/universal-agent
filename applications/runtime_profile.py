"""运行方案加载器：把 `profiles/<name>.yaml` 变成一组进程环境变量。

**为什么是"预设环境变量"而不是"第二套配置系统"**

项目里唯一的配置来源是 `Settings.load()`：它读 `.env`，再被真实环境变量盖住。
如果这里再造一套"YAML 优先于 env"的规则，就会出现「用户改了 .env 却没生效，
因为 profile 里写死了」这类最难查的 bug——配置系统的错误几乎都是这样产生的。

所以规则只有一条，而且是最不容易误解的那条：

    profile 里的值 → `os.environ.setdefault`（已经存在的环境变量永远赢）

于是优先级是 `命令行/已导出的环境变量 > .env > profile > 代码默认值`，
每一层都能被上一层按直觉覆盖。

**profile 文件只支持扁平的 `KEY: value`**

不引 YAML 库：`UA_*` 本来就是扁平的键值，嵌套结构只会让人以为
"profile 能表达条件逻辑"，而它不能。只解析 `KEY: value`、忽略空行与 `#` 注释，
解析不了的行直接报错（静默跳过等于让用户以为配置生效了）。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROFILES = ROOT / "profiles"


def parse_profile(path: Path) -> dict[str, str]:
    """解析扁平的 `KEY: value`。任何看不懂的行都报错，不静默跳过。"""
    values: dict[str, str] = {}
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            raise ValueError(f"{path.name}:{lineno} 不是 `KEY: value`：{raw!r}")
        key, value = line.split(":", 1)
        key = key.strip()
        value = value.split(" #", 1)[0].strip().strip('"').strip("'")
        if not key.startswith("UA_"):
            raise ValueError(f"{path.name}:{lineno} 的键 {key!r} 不是 UA_ 环境变量")
        values[key] = value
    return values


def apply_profile(name: str) -> dict[str, str]:
    """把 profile 铺进环境变量（不覆盖已存在的），返回真正生效的那些。"""
    path = PROFILES / f"{name}.yaml"
    if not path.is_file():
        raise FileNotFoundError(f"找不到运行方案：{path.relative_to(ROOT)}")
    applied: dict[str, str] = {}
    for key, value in parse_profile(path).items():
        if key in os.environ:
            continue  # 显式环境变量优先
        os.environ[key] = value
        applied[key] = value
    return applied


def main(argv: list[str] | None = None) -> int:
    """`python -m applications.runtime_profile <name>`：打印最终生效的配置来源。"""
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        print("用法：python applications/runtime_profile.py <personal|headless|local>")
        return 2
    applied = apply_profile(args[0])
    if not applied:
        print(f"profile `{args[0]}` 的每一项都已被环境变量覆盖，等于没生效。")
        return 0
    for key, value in sorted(applied.items()):
        print(f"{key}={value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
