"""测试包的公共入口：把 `tests/` 放到 `sys.path`，让各桶都能 import 共享夹具。

测试按**验证强度**分 5 桶（`unit` / `integration` / `plugins` / `e2e` /
`architecture`），分桶之后 `tests/fakes/` 与 `tests/fixtures/` 不再是"测试文件的
兄弟目录"，而成了要从任何一桶按顶层包 import 的共享件——所以需要这个文件。

不加 `tests/__init__.py`：那会让 `tests` 变成一个包，进而要求每个子目录也都是包，
而 `unit/` 下 35 个平铺的测试文件本来不需要包语义。
"""

from __future__ import annotations

import sys
from pathlib import Path

_TESTS = Path(__file__).resolve().parent
if str(_TESTS) not in sys.path:
    sys.path.insert(0, str(_TESTS))
