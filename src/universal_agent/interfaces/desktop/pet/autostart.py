"""开机自启：登录后只拉起桌宠，不弹工作台窗口；要点操作台时点一下桌宠。

写当前用户注册表 `HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run` 的
`UniversalAgentPet` 项，不需要管理员权限。入口只指向桌宠进程：

- 源码运行：`<venv>\\Scripts\\pythonw.exe -m universal_agent.interfaces.desktop.pet`；
- 打包运行：`<exe> --pet`（与 `desktop.spawn_pet` 同一入口，打包后没有 pythonw 可用）。

工作台窗口由桌宠单击时按需打开（见 `pet.app.PetApp.on_mouse` / `open_workbench`），
所以开机后桌面右下角只有动漫人物，不会先弹一个空窗口。
"""

from __future__ import annotations

import sys
from pathlib import Path

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "UniversalAgentPet"


def launch_command(home: Path | None = None) -> str:
    """登录自启要执行的命令行（只启动桌宠；`home` 用于多数据目录/便携版）。"""
    home_arg = f' --home "{home}"' if home is not None else ""
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" --pet{home_arg}'
    pythonw = Path(sys.executable)
    # 用 python.exe 调登记时也换成 pythonw.exe，登录时不闪黑框。
    if pythonw.name.lower() == "python.exe":
        candidate = pythonw.with_name("pythonw.exe")
        if candidate.is_file():
            pythonw = candidate
    return f'"{pythonw}" -m universal_agent.interfaces.desktop.pet{home_arg}'


def install(home: Path | None = None) -> tuple[bool, str]:
    """登记（覆盖）当前用户的开机自启项。返回 `(是否成功, 人话说明)`。"""
    if sys.platform == "win32":
        import winreg

        command = launch_command(home)
        try:
            with winreg.CreateKeyEx(
                winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE
            ) as key:
                winreg.SetValueEx(key, VALUE_NAME, 0, winreg.REG_SZ, command)
        except OSError as exc:
            return False, f"写入开机自启失败：{exc}"
        return True, f"已设置开机只启动桌宠（不弹工作台）：{command}\n点一下桌宠即可打开工作台。"
    else:
        return False, "开机自启目前只支持 Windows。"


def uninstall() -> tuple[bool, str]:
    """移除当前用户的开机自启项；本来没有也算成功。"""
    if sys.platform == "win32":
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, VALUE_NAME)
        except FileNotFoundError:
            return True, "本来就没有登记开机自启。"
        except OSError as exc:
            return False, f"移除开机自启失败：{exc}"
        return True, "已取消开机自启。"
    else:
        return False, "开机自启目前只支持 Windows。"


def status() -> tuple[bool, str]:
    """查看当前是否登记了桌宠开机自启。返回 `(是否已登记, 说明)`。"""
    if sys.platform == "win32":
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ) as key:
                value, _kind = winreg.QueryValueEx(key, VALUE_NAME)
        except FileNotFoundError:
            return False, "未登记开机自启（登录后不会自动启动桌宠）。"
        except OSError as exc:
            return False, f"读取开机自启失败：{exc}"
        return True, f"已登记开机自启：{value}"
    else:
        return False, "开机自启目前只支持 Windows。"
