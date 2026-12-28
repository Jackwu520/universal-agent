"""本机文件夹选择器：让桌面用户像选项目一样挑会话工作区。

浏览器出于安全限制拿不到 `<input type="file" webkitdirectory>` 的绝对路径，
所以桌面客户端需要让**本机后端**调起系统原生目录对话框，再把选中的绝对路径
返回给前端登记（见 `Runtime.add_workspace`）。

只由带管理鉴权 + Trusted Origin 的 API 调用，避免任意网页驱动本机对话框。
"""

from __future__ import annotations

import os
import subprocess

_PS_SCRIPT = r"""
Add-Type -AssemblyName System.Windows.Forms
$d = New-Object System.Windows.Forms.FolderBrowserDialog
$d.Description = '请选择项目文件夹作为会话工作区'
$d.ShowNewFolderButton = $true
$r = $d.ShowDialog()
if ($r -eq [System.Windows.Forms.DialogResult]::OK) {
  [Console]::Out.Write($d.SelectedPath)
}
"""


def pick_folder() -> str | None:
    """阻塞式打开系统文件夹选择框；返回绝对路径，用户取消时返回 None。"""
    if os.name != "nt":
        raise RuntimeError("本机文件夹选择器目前仅支持 Windows")
    try:
        proc = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-STA",
                "-WindowStyle",
                "Minimized",
                "-Command",
                _PS_SCRIPT,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"无法打开文件夹选择框：{exc}") from exc
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip()[-500:] or "文件夹选择框异常退出")
    return proc.stdout.strip() or None


__all__ = ["pick_folder"]
