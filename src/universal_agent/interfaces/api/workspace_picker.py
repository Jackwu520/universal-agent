"""本机文件夹选择器：让桌面用户像选项目一样挑会话工作区。

浏览器出于安全限制拿不到 `<input type="file" webkitdirectory>` 的绝对路径，
所以桌面客户端需要让**本机后端**调起系统原生目录对话框，再把选中的绝对路径
返回给前端登记（见 `Runtime.add_workspace`）。

只由带管理鉴权 + Trusted Origin 的 API 调用，避免任意网页驱动本机对话框。

实现用现代 Vista+ 风格目录选择框（`IFileOpenDialog`，即「选择文件夹」版
文件资源管理器）：左侧导航树里有「此电脑」和所有盘符，任意盘符、任意位置
都能选；同时把对话框挂到当前前台窗口（桌面端是 Edge 应用窗口）当 owner，
避免对话框弹在应用后面、界面一直停在「等待选择…」。
"""

from __future__ import annotations

import os
import subprocess

# Add-Type 的 C# 源码：IFileDialog + IShellItem 的最小声明（只调用 Show/SetOptions/
# SetFolder/GetResult/GetDisplayName）。刻意不吞异常：Pick 抛错时 PowerShell 非零
# 退出，Python 侧能把真实原因带出来，而不是被当成「用户取消」。
_PS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;

public static class UAFolderPicker
{
    [ComImport, Guid("DC1C5A9C-E88A-4dde-A5A1-60F82A20AEF7")]
    private class FileOpenDialog { }

    [ComImport, Guid("42f85136-db7e-439c-85f1-e4075d135fc8"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IFileDialog
    {
        [PreserveSig] int Show(IntPtr parent);
        void SetFileTypes(uint cFileTypes, IntPtr rgFilterSpec);
        void SetFileTypeIndex(uint iFileType);
        void GetFileTypeIndex(out uint piFileType);
        void Advise(IntPtr pfde, out uint pdwCookie);
        void Unadvise(uint dwCookie);
        void SetOptions(uint fos);
        void GetOptions(out uint pfos);
        void SetDefaultFolder(IShellItem psi);
        void SetFolder(IShellItem psi);
        void GetFolder(out IShellItem ppsi);
        void GetCurrentSelection(out IShellItem ppsi);
        void SetFileName([MarshalAs(UnmanagedType.LPWStr)] string pszName);
        void GetFileName([MarshalAs(UnmanagedType.LPWStr)] out string pszName);
        void SetTitle([MarshalAs(UnmanagedType.LPWStr)] string pszTitle);
        void SetOkButtonLabel([MarshalAs(UnmanagedType.LPWStr)] string pszText);
        void SetFileNameLabel([MarshalAs(UnmanagedType.LPWStr)] string pszLabel);
        void GetResult(out IShellItem ppsi);
    }

    [ComImport, Guid("43826D1E-E718-42EE-BC55-A1E261C37BFE"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IShellItem
    {
        void BindToHandler(IntPtr pbc, ref Guid bhid, ref Guid riid, out IntPtr ppv);
        void GetParent(out IShellItem ppsi);
        void GetDisplayName(uint sigdnName, out IntPtr ppszName);
        void GetAttributes(uint sfgaoMask, out uint psfgaoAttribs);
        void Compare(IShellItem psi, uint hint, out int piOrder);
    }

    [DllImport("shell32.dll", CharSet = CharSet.Unicode, PreserveSig = false)]
    private static extern void SHCreateItemFromParsingName(
        string pszPath, IntPtr pbc, ref Guid riid, out IShellItem ppv);

    public static string Pick(IntPtr owner, string initial, string title)
    {
        IFileDialog dlg = (IFileDialog)new FileOpenDialog();
        try
        {
            uint opts;
            dlg.GetOptions(out opts);
            // FOS_PICKFOLDERS(0x20) | FOS_FORCEFILESYSTEM(0x40) | FOS_NOCHANGEDIR(0x8)
            // | FOS_PATHMUSTEXIST(0x800)
            dlg.SetOptions(opts | 0x20u | 0x40u | 0x8u | 0x800u);
            if (!string.IsNullOrEmpty(title)) dlg.SetTitle(title);
            dlg.SetOkButtonLabel("选择此文件夹");
            if (!string.IsNullOrEmpty(initial) && System.IO.Directory.Exists(initial))
            {
                try
                {
                    Guid iid = new Guid("43826D1E-E718-42EE-BC55-A1E261C37BFE");
                    IShellItem start;
                    SHCreateItemFromParsingName(initial, IntPtr.Zero, ref iid, out start);
                    dlg.SetFolder(start);
                }
                catch
                {
                    // 初始目录无法定位时退回系统默认位置，不影响正常选择
                }
            }
            int hr = dlg.Show(owner);
            // ERROR_CANCELLED = 0x800704C7：用户点了取消或关闭
            if (hr == unchecked((int)0x800704C7)) return null;
            if (hr != 0) throw new Exception("IFileDialog.Show 失败 0x" + hr.ToString("X8"));
            IShellItem result;
            dlg.GetResult(out result);
            IntPtr psz;
            result.GetDisplayName(0x80058000u, out psz); // SIGDN_FILESYSPATH
            string path = Marshal.PtrToStringUni(psz);
            Marshal.FreeCoTaskMem(psz);
            return path;
        }
        finally
        {
            Marshal.ReleaseComObject(dlg);
        }
    }
}
'@

$initial = $env:UA_PICK_INITIAL
$ownerText = $env:UA_PICK_OWNER
$owner = [IntPtr]::Zero
if ($ownerText) { $owner = [IntPtr][Int64]$ownerText }
$picked = [UAFolderPicker]::Pick($owner, $initial, '选择项目文件夹作为会话工作区')
if ($picked) { [Console]::Out.Write($picked) }
"""


def _foreground_window() -> int:
    """当前前台窗口句柄，给对话框当 owner。拿不到（非交互会话等）返回 0。"""
    if os.name != "nt":
        return 0
    try:
        import ctypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetForegroundWindow.restype = ctypes.c_void_p
        hwnd = user32.GetForegroundWindow()
        return int(hwnd or 0)
    except Exception:
        return 0


def pick_folder(initial: str | None = None) -> str | None:
    """阻塞式打开系统文件夹选择框；返回绝对路径，用户取消时返回 None。

    `initial` 是对话框初始定位的目录（通常是用户主目录或上次选过的位置）；
    路径不存在就退回系统默认位置。任意盘符、任意目录都能选。
    """
    if os.name != "nt":
        raise RuntimeError("本机文件夹选择器目前仅支持 Windows")
    env = os.environ.copy()
    start = os.path.normpath(str(initial)) if initial else ""
    env["UA_PICK_INITIAL"] = start
    env["UA_PICK_OWNER"] = str(_foreground_window())
    try:
        proc = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-STA",
                "-WindowStyle",
                "Hidden",
                "-Command",
                _PS_SCRIPT,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=600,
            check=False,
            env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"无法打开文件夹选择框：{exc}") from exc
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip()[-500:] or "文件夹选择框异常退出")
    return proc.stdout.strip() or None


__all__ = ["pick_folder"]
