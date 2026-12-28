"""`python -m universal_agent.interfaces.desktop.pet` 入口。"""

from __future__ import annotations

import sys

from universal_agent.interfaces.desktop.pet.app import main

if __name__ == "__main__":
    sys.exit(main())
