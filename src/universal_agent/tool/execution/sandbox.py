"""进程级命令沙箱（Windows 受限令牌 + Low 完整性 + 工作区 ACL，fail-closed）。

## 它解决什么

子代理派生的命令只应该能写自己的工作区。审批解决"要不要跑"，这里解决"跑起来
之后能改什么"：子进程拿到的是调用者令牌的一份**受限副本**（`CreateRestrictedToken`：
`DISABLE_MAX_PRIVILEGE`，restricting SIDs = `Everyone` + `BUILTIN\\Users` + 工作区
伪 SID），完整性级别降到 **Low**（`S-1-16-4096`）；工作区目录本身被改成受保护
DACL（SYSTEM / Administrators / 当前用户 full，工作区 SID Modify）并打 Low 标签。
于是子进程在工作区外的写入会被 OS 拒绝，在工作区内又不能改 ACL 或换标签
（没有 WRITE_DAC / WRITE_OWNER）。

## 结构：runner 子进程

`spawn_sandboxed()` 启动的不是目标命令，而是**本文件自己**：

    python -I sandbox.py --workspace <ws> -- <cmdline>

runner 负责准备目录 ACL/标签、构造受限令牌与 Job Object，再用
`CreateProcessAsUserW` 拉起真正的命令并把它的标准输入/输出/错误接回 runner 继承的
管道（`stdin=DEVNULL`，`stdout/stderr=PIPE` 由父进程持有）。父进程看到的就是目标
命令的 stdout/stderr 与退出码；runner 自己不往这两条流里写任何东西（除失败诊断）。

## fail-closed

- 非 Windows（`is_supported()` 为假）直接抛 `SandboxSetupError`，**不创建任何进程**。
- 工作区是盘符根、`%SystemRoot%` / Program Files / `%USERPROFILE%` 或其祖先目录时
  拒绝（`workspace_root_error()`），同样在启动前抛错——不会往系统目录写 ACE。
- runner 侧任何准备/创建失败（目录、DACL、标签、令牌、Job、`CreateProcessAsUserW`、
  `AssignProcessToJobObject`、`ResumeThread`）都在**目标命令启动前**落盘为 stderr 一行
  `SANDBOX_SETUP_FAILED stage=<stage> winerror=<n> msg=<detail>` 并以固定退出码 `126`
  结束；未预期异常同样走 `stage=unexpected` + 126。绝不静默降级为裸跑。

## 超时 / 取消收尸链路

父进程（`tool/execution/process.py::terminate`）超时或取消时对 runner 执行
`taskkill /F /T /PID <runner pid>`：runner 与其子孙先被整树杀掉；随后 runner 进程
退出、OS 关闭它持有的 Job Object 句柄，`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` 保证
沙箱内任何残存的孙进程也随之终止（即使 taskkill 的遍历漏掉了刚 fork 出来的进程）。
runner 正常结束时同样在 `finally` 里关闭 Job 句柄，清理命令留下的后台子孙。

## 仅标准库

只依赖 stdlib（`ctypes` / `asyncio` / `subprocess`），模块顶层**不** import
`universal_agent`，因此既能被 `process.py` 当模块调用，也能当独立脚本运行。
"""

from __future__ import annotations

import asyncio
import ctypes
import hashlib
import os
import re
import struct
import subprocess
import sys
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any

# Windows 专属 ctypes 成员：非 Windows 的 typeshed 没有这几个名字（WinDLL /
# get_last_error / FormatError），而本模块在非 Windows 上根本不会走到这些实现
# （入口要么 fail-closed，要么只用 pandas-free 的子集）。从 getattr 取成 Any，
# 让类型检查在 Linux/Windows 上都能过而不必把整文件包进平台分支。
_WinDLL: Any = getattr(ctypes, "WinDLL", None)
_get_last_error: Any = getattr(ctypes, "get_last_error", None)
_FormatError: Any = getattr(ctypes, "FormatError", None)

SETUP_FAILED_EXIT_CODE = 126
SETUP_FAILED_MARKER = "SANDBOX_SETUP_FAILED"

#: 本模块的绝对路径：作为 runner 子进程的脚本入口。
RUNNER = os.path.abspath(__file__)
#: 当前平台是否可能支持进程级沙箱（仅 Windows）。
SUPPORTED = os.name == "nt"

# 受限令牌的 restricting SIDs。
# Everyone 负责"能读到世界可读的东西"；BUILTIN\Users 让子进程能加载 System32 的
# DLL/MUI 与用户可读的工具链（缺了它 cmd 内建命令都会失败）；工作区伪 SID 授予工作区
# Modify。刻意**不**加 Authenticated Users：那样任何 Low 标签、AU 可写的目录都会变成
# 可写，越界就被绕过。
SID_EVERYONE = "S-1-1-0"
SID_USERS = "S-1-5-32-545"
SID_LOW_INTEGRITY = "S-1-16-4096"
LOW_LABEL_SDDL = "S:(ML;OICI;NW;;;LW)"  # Low 强制标签：对象+容器继承，no-write-up

TOKEN_ALL_ACCESS = 0xF01FF
TOKEN_QUERY = 0x0008
DISABLE_MAX_PRIVILEGE = 0x0001
WRITE_RESTRICTED = 0x0008
TOKEN_USER_CLASS = 1
TOKEN_INTEGRITY_LEVEL_CLASS = 25
SE_GROUP_INTEGRITY = 0x0020

SE_FILE_OBJECT = 1
DACL_SECURITY_INFORMATION = 0x0004
LABEL_SECURITY_INFORMATION = 0x0010

CREATE_SUSPENDED = 0x00000004
CREATE_DETACHED = 0x00000008  # 不建控制台窗口；CREATE_NO_WINDOW 会让 Low 子进程 0xC0000142
CREATE_NO_WINDOW = 0x08000000  # 仅给父侧启动 runner 用；不要加给 Low 子进程（会 0xC0000142）
CREATE_UNICODE_ENVIRONMENT = 0x00000400
STARTF_USESTDHANDLES = 0x0100
DUPLICATE_SAME_ACCESS = 0x00000002

JOB_OBJECT_EXTENDED_LIMIT_INFO = 9
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION = 0x00000400

STD_INPUT_HANDLE = 0xFFFFFFF6  # -10 as DWORD
STD_OUTPUT_HANDLE = 0xFFFFFFF5  # -11
STD_ERROR_HANDLE = 0xFFFFFFF4  # -12

_DRIVE_ROOT_RE = re.compile(r"^[A-Za-z]:[\\/]*$")
_PROTECTED_ENV_VARS = (
    "SystemRoot",
    "ProgramFiles",
    "ProgramFiles(x86)",
    "ProgramData",
    "USERPROFILE",
)


class SandboxSetupError(RuntimeError):
    """沙箱准备或启动失败。目标命令**没有**被执行（或从未恢复运行）。"""

    def __init__(self, stage: str, message: str, winerror: int = 0) -> None:
        super().__init__(f"{SETUP_FAILED_MARKER} stage={stage} winerror={winerror} msg={message}")
        self.stage = stage
        self.winerror = winerror
        self.message = message


def is_supported() -> bool:
    """当前平台是否支持进程级沙箱：只有 Windows 有受限令牌 / Job Object 实现。"""
    return os.name == "nt"


# --------------------------------------------------------------------------- 纯函数 / 启动前校验
def workspace_root_error(workspace: str | Path) -> str | None:
    """工作区根目录保护：返回拒绝原因，允许则返回 `None`。

    往工作区写的是显式 DACL 与 Low 标签——一旦把盘符根、`%SystemRoot%` / Program Files /
    `%USERPROFILE%` 或它们的**祖先目录**当成工作区，就等于在系统/用户目录树上改安全
    描述符。纯字符串/环境判断，不碰盘，便于跨平台单测。
    """
    raw = str(workspace).strip()
    if not raw:
        return "工作区路径为空，不能作为沙箱工作区"
    if _DRIVE_ROOT_RE.fullmatch(raw):
        return f"拒绝把盘符根目录 {raw!r} 作为沙箱工作区（会改写系统卷 ACL）"
    if os.name == "nt":
        resolved = os.path.normcase(os.path.normpath(os.path.abspath(raw)))
        _drive, tail = os.path.splitdrive(resolved)
        if not tail.strip("\\/"):
            return f"拒绝把盘符根目录 {raw!r} 作为沙箱工作区（会改写系统卷 ACL）"
    else:  # pragma: no cover - 非 Windows 不支持沙箱，仅保持纯函数可调用
        resolved = os.path.normcase(os.path.abspath(raw))
    prefix = resolved.rstrip("\\/") + os.sep
    candidates: list[tuple[str, str]] = []
    for name in _PROTECTED_ENV_VARS:
        value = os.environ.get(name)
        if value and value.strip():
            candidates.append((name, value))
    home_drive = os.environ.get("HOMEDRIVE")
    home_path = os.environ.get("HOMEPATH")
    if home_drive and home_path:
        candidates.append(("HOMEDRIVE+HOMEPATH", home_drive + home_path))
    for name, value in candidates:
        protected = os.path.normcase(os.path.normpath(os.path.abspath(value)))
        if resolved == protected or protected.startswith(prefix):
            return (
                f"拒绝把受保护目录 {name}={value!r} 或其祖先 {raw!r} "
                "作为沙箱工作区（会改写系统/用户目录 ACL）"
            )
    return None


def child_cwd(workspace: str | Path, current: str | Path | None = None) -> str:
    """沙箱内子进程的工作目录：保留调用方指定的工作区子目录（如 shell 的 `cwd`）。

    `LocalExecution` 把 runner 的 cwd 设为解析后的 workdir，但 `CreateProcessAsUserW`
    的 `lpCurrentDirectory` 若写死为工作区根，就会把 `shell(cwd="sub")` 静默跑在根目录。
    这里取 runner 当前目录（`current`），仅当它确实落在工作区内才沿用，否则回落到
    工作区根（手工 CLI 从任意目录启动时）。纯字符串判断，便于跨平台单测。
    """
    base = os.path.abspath(str(workspace))
    candidate = os.path.abspath(str(current)) if current is not None else base
    try:
        inside = os.path.commonpath(
            [os.path.normcase(candidate), os.path.normcase(base)]
        ) == os.path.normcase(base)
    except ValueError:  # 不同盘符 / 混合绝对路径
        inside = False
    return candidate if inside else base


def shell_cmdline(command: str) -> str:
    """把一条 command 包成 cmd.exe 命令行，口径对齐 CPython `subprocess(shell=True)`。

    取 `%COMSPEC%`，缺失时回落到 `%SystemRoot%\\System32\\cmd.exe`；两者都没有就抛
    `SandboxSetupError`——不能猜一个可能不存在的路径去执行。
    """
    comspec = (os.environ.get("ComSpec") or "").strip()
    if not comspec:
        system_root = (os.environ.get("SystemRoot") or "").strip()
        if system_root:
            comspec = os.path.join(system_root, "System32", "cmd.exe")
    if not comspec:
        raise SandboxSetupError(
            "shell_cmdline", "无法确定 cmd.exe 路径（ComSpec 与 SystemRoot 都未设置）"
        )
    return f'{comspec} /c "{command}"'


def argv_cmdline(argv: list[str]) -> str:
    """argv 数组转成一条 Windows 命令行字符串（`subprocess.list2cmdline` 口径）。"""
    return subprocess.list2cmdline(argv)


# --------------------------------------------------------------------------- 父进程侧异步 API
def _abs_path(path: str | Path) -> str:
    return os.path.abspath(str(path))


def preflight_sandbox(workspace: str | Path) -> None:
    """沙箱启动前 fail-closed 校验（平台 / 打包运行时 / 工作区保护）。

    调用方必须在构造命令行（`shell_cmdline` 依赖 `%ComSpec%` / `%SystemRoot%`，
    非 Windows 通常不存在）**之前**调用：否则非 Windows 上会先报 `shell_cmdline`
    而不是 `unsupported_platform`。
    """
    if not is_supported():
        raise SandboxSetupError(
            "unsupported_platform",
            "进程级沙箱仅支持 Windows；当前平台不支持，命令未执行",
        )
    if getattr(sys, "frozen", False):
        # PyInstaller 等打包运行时 sys.executable 是应用 exe，不是可执行脚本的
        # Python 解释器；无法安全启动 runner 时明确 fail-closed，绝不裸跑。
        raise SandboxSetupError(
            "frozen_runtime",
            "打包运行时不支持进程沙箱 runner（需要独立 Python 解释器），命令未执行",
        )
    root_error = workspace_root_error(workspace)
    if root_error is not None:
        raise SandboxSetupError("unsafe_workspace", root_error)


def _runner_argv(cmdline: str, workspace: Path) -> list[str]:
    """启动前置校验 + runner 命令行（异步/同步入口共用，失败抛 `SandboxSetupError`）。"""
    preflight_sandbox(workspace)
    # `-I`（隔离模式）启动 runner：忽略 `PYTHON*` 环境变量与用户 site-packages，
    # 避免外部环境往这个可信引导进程里注入代码。
    return [
        sys.executable,
        "-I",
        RUNNER,
        "--workspace",
        _abs_path(workspace),
        "--",
        cmdline,
    ]


async def spawn_sandboxed(
    cmdline: str, workdir: Path, workspace: Path
) -> asyncio.subprocess.Process:
    """在沙箱里启动 `cmdline`，返回代表 **runner** 子进程的 asyncio Process。

    返回的进程就是目标命令的代理：它的 stdout/stderr 是目标命令的管道，`returncode`
    是目标命令的退出码（沙箱初始化失败时为 126 + stderr 带 `SANDBOX_SETUP_FAILED`）。
    非 Windows / 打包运行时 / 工作区保护命中时在创建任何进程之前抛
    `SandboxSetupError`（fail-closed）。
    """
    # _runner_argv 只在 Windows 上返回 argv（其它平台先抛 SandboxSetupError），
    # 所以这里给 runner 加 CREATE_NO_WINDOW 隐藏它自己的控制台窗口是安全的：
    # 它只是普通完整性的 Python 引导进程；Low 子进程由 runner 内部用
    # CREATE_DETACHED 创建（见 run_in_sandbox），两者互不影响。
    return await asyncio.create_subprocess_exec(
        *_runner_argv(cmdline, workspace),
        cwd=str(workdir),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        creationflags=CREATE_NO_WINDOW,
    )


def popen_sandboxed(
    cmdline: str,
    workdir: Path,
    workspace: Path,
    *,
    stdout: IO[bytes] | int | None = None,
    stderr: IO[bytes] | int | None = None,
) -> subprocess.Popen[bytes]:
    """同步版沙箱启动：同一个 runner 与前置校验，给同步调用方（如验收核验器）复用。

    与 `spawn_sandboxed` 的差别只是启动方式：这里用 `subprocess.Popen` 并允许调用方
    直接把 stdout/stderr 指向临时文件（输出不经过管道，内存有界），由调用方
    `wait(timeout=...)` 并整树终止。runner 失败（退出码 126 + stderr 带
    `SANDBOX_SETUP_FAILED`）或这里的 `SandboxSetupError` 都表示目标命令**未执行**。
    """
    return subprocess.Popen(
        _runner_argv(cmdline, workspace),
        cwd=str(workdir),
        stdin=subprocess.DEVNULL,
        stdout=stdout,
        stderr=stderr,
        creationflags=CREATE_NO_WINDOW,  # 同 spawn_sandboxed：只隐藏 runner 自己的窗口
    )


# --------------------------------------------------------------------------- Windows 绑定
if TYPE_CHECKING or os.name == "nt":

    class SID_AND_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", ctypes.c_uint32)]

    class TOKEN_MANDATORY_LABEL(ctypes.Structure):
        _fields_ = [("Label", SID_AND_ATTRIBUTES)]

    class STARTUPINFOW(ctypes.Structure):
        _fields_ = [
            ("cb", ctypes.c_uint32),
            ("lpReserved", ctypes.c_wchar_p),
            ("lpDesktop", ctypes.c_wchar_p),
            ("lpTitle", ctypes.c_wchar_p),
            ("dwX", ctypes.c_uint32),
            ("dwY", ctypes.c_uint32),
            ("dwXSize", ctypes.c_uint32),
            ("dwYSize", ctypes.c_uint32),
            ("dwXCountChars", ctypes.c_uint32),
            ("dwYCountChars", ctypes.c_uint32),
            ("dwFillAttribute", ctypes.c_uint32),
            ("dwFlags", ctypes.c_uint32),
            ("wShowWindow", ctypes.c_uint16),
            ("cbReserved2", ctypes.c_uint16),
            ("lpReserved2", ctypes.c_void_p),
            ("hStdInput", ctypes.c_void_p),
            ("hStdOutput", ctypes.c_void_p),
            ("hStdError", ctypes.c_void_p),
        ]

    class PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("hProcess", ctypes.c_void_p),
            ("hThread", ctypes.c_void_p),
            ("dwProcessId", ctypes.c_uint32),
            ("dwThreadId", ctypes.c_uint32),
        ]

    class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", ctypes.c_uint32),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", ctypes.c_uint32),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", ctypes.c_uint32),
            ("SchedulingClass", ctypes.c_uint32),
        ]

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    k32: Any = _WinDLL("kernel32", use_last_error=True)
    adv: Any = _WinDLL("advapi32", use_last_error=True)

    k32.OpenProcessToken.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p]
    k32.OpenProcessToken.restype = ctypes.c_int
    k32.GetCurrentProcess.restype = ctypes.c_void_p
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = ctypes.c_int
    k32.LocalFree.argtypes = [ctypes.c_void_p]
    k32.LocalFree.restype = ctypes.c_void_p
    k32.GetStdHandle.argtypes = [ctypes.c_uint32]
    k32.GetStdHandle.restype = ctypes.c_void_p
    k32.DuplicateHandle.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_int,
        ctypes.c_uint32,
    ]
    k32.DuplicateHandle.restype = ctypes.c_int
    k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    k32.CreateJobObjectW.restype = ctypes.c_void_p
    k32.SetInformationJobObject.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_uint32,
    ]
    k32.SetInformationJobObject.restype = ctypes.c_int
    k32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k32.AssignProcessToJobObject.restype = ctypes.c_int
    k32.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    k32.TerminateProcess.restype = ctypes.c_int
    k32.ResumeThread.argtypes = [ctypes.c_void_p]
    k32.ResumeThread.restype = ctypes.c_uint32
    k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    k32.WaitForSingleObject.restype = ctypes.c_uint32
    k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k32.GetExitCodeProcess.restype = ctypes.c_int

    adv.OpenProcessToken.argtypes = k32.OpenProcessToken.argtypes
    adv.OpenProcessToken.restype = ctypes.c_int
    adv.GetTokenInformation.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    adv.GetTokenInformation.restype = ctypes.c_int
    adv.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    adv.ConvertSidToStringSidW.restype = ctypes.c_int
    adv.ConvertStringSidToSidW.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p]
    adv.ConvertStringSidToSidW.restype = ctypes.c_int
    adv.GetLengthSid.argtypes = [ctypes.c_void_p]
    adv.GetLengthSid.restype = ctypes.c_uint32
    adv.CreateRestrictedToken.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    adv.CreateRestrictedToken.restype = ctypes.c_int
    adv.SetTokenInformation.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_uint32,
    ]
    adv.SetTokenInformation.restype = ctypes.c_int
    adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = ctypes.c_int
    adv.GetSecurityDescriptorSacl.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    adv.GetSecurityDescriptorSacl.restype = ctypes.c_int
    adv.SetFileSecurityW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_void_p]
    adv.SetFileSecurityW.restype = ctypes.c_int
    adv.SetNamedSecurityInfoW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_int,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    adv.SetNamedSecurityInfoW.restype = ctypes.c_uint32
    adv.CreateProcessAsUserW.argtypes = [
        ctypes.c_void_p,
        ctypes.c_wchar_p,
        ctypes.c_wchar_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_wchar_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    adv.CreateProcessAsUserW.restype = ctypes.c_int


def _winerr(prefix: str) -> str:
    err = int(_get_last_error())
    return f"{prefix}: winerror={err} ({_FormatError(err).strip()})"


def workspace_restrict_sid(workspace: str) -> str:
    """工作区的确定性伪 SID：`S-1-5-21-a-b-c-d`，由路径 sha256 派生。

    不注册真实账户/组，避免给机器留下垃圾 SID；同一路径每次得到同一 SID，重复准备
    工作区是幂等的。
    """
    normalized = os.path.normcase(os.path.abspath(workspace)).encode("utf-8")
    digest = hashlib.sha256(b"ua-sandbox-workspace-v1:" + normalized).digest()
    parts = [p or 1 for p in struct.unpack("<4I", digest[:16])]
    return "S-1-5-21-" + "-".join(str(p) for p in parts)


def current_user_sid() -> str:
    """当前进程令牌里的用户 SID 字符串。"""
    token = ctypes.c_void_p()
    if not adv.OpenProcessToken(k32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)):
        raise SandboxSetupError("open_token_query", _winerr("OpenProcessToken(TOKEN_QUERY)"))
    try:
        size = ctypes.c_uint32()
        adv.GetTokenInformation(token, TOKEN_USER_CLASS, None, 0, ctypes.byref(size))
        buf = ctypes.create_string_buffer(max(int(size.value), 64))
        if not adv.GetTokenInformation(token, TOKEN_USER_CLASS, buf, len(buf), ctypes.byref(size)):
            raise SandboxSetupError("token_user", _winerr("GetTokenInformation(TokenUser)"))
        sid = SID_AND_ATTRIBUTES.from_buffer(buf).Sid
        text = ctypes.c_wchar_p()
        if not adv.ConvertSidToStringSidW(sid, ctypes.byref(text)):
            raise SandboxSetupError("sid_to_string", _winerr("ConvertSidToStringSidW"))
        out = str(text.value)
        k32.LocalFree(text)
        return out
    finally:
        k32.CloseHandle(token)


def _sddl_to_sd(sddl: str, stage: str) -> ctypes.c_void_p:
    sd = ctypes.c_void_p()
    if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, 1, ctypes.byref(sd), None
    ):
        err = int(_get_last_error())
        raise SandboxSetupError(
            stage, f"bad SDDL {sddl!r}: winerror={err} ({_FormatError(err).strip()})", err
        )
    return sd


def prepare_workspace(workspace: str, restrict_sid: str | None = None) -> str:
    """准备工作区目录的 DACL 与 Low 标签，返回工作区伪 SID。

    幂等：重复调用重写同一份 DACL/标签。要求调用者拥有该目录（有 WRITE_DAC /
    WRITE_OWNER）。任何失败抛 `SandboxSetupError`（调用方 fail-closed）。
    """
    root_error = workspace_root_error(workspace)
    if root_error is not None:
        raise SandboxSetupError("unsafe_workspace", root_error)
    ws = os.path.abspath(workspace)
    if restrict_sid is None:
        restrict_sid = workspace_restrict_sid(ws)
    try:
        os.makedirs(ws, exist_ok=True)
    except OSError as exc:
        raise SandboxSetupError(
            "mkdir_workspace", f"{ws}: {exc}", int(getattr(exc, "winerror", 0) or 0)
        ) from exc
    if not os.path.isdir(ws):
        raise SandboxSetupError("workspace_not_dir", f"{ws} 不是目录")

    user_sid = current_user_sid()
    # 受保护 DACL：不继承（丢掉 Authenticated Users / Users 的继承写权限）。
    # 当前用户 full、SYSTEM/Administrators full、工作区伪 SID 只有 Modify（0x1301BF），
    # 不含 WRITE_DAC / WRITE_OWNER。
    dacl_sddl = (
        f"D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;{user_sid})"
        f"(A;OICI;0x1301BF;;;{restrict_sid})"
    )
    sd = _sddl_to_sd(dacl_sddl, "dacl_sddl")
    try:
        if not adv.SetFileSecurityW(ws, DACL_SECURITY_INFORMATION, sd):
            raise SandboxSetupError(
                "workspace_dacl",
                _winerr(f"SetFileSecurityW(DACL) on {ws} (need WRITE_DAC/ownership) "),
            )
    finally:
        k32.LocalFree(sd)

    label_sd = _sddl_to_sd(LOW_LABEL_SDDL, "label_sddl")
    try:
        present = ctypes.c_int()
        defaulted = ctypes.c_int()
        sacl = ctypes.c_void_p()
        adv.GetSecurityDescriptorSacl(
            label_sd, ctypes.byref(present), ctypes.byref(sacl), ctypes.byref(defaulted)
        )
        rc = int(
            adv.SetNamedSecurityInfoW(
                ws, SE_FILE_OBJECT, LABEL_SECURITY_INFORMATION, None, None, None, sacl
            )
        )
        if rc != 0:
            raise SandboxSetupError(
                "workspace_label",
                f"SetNamedSecurityInfoW(LABEL, Low) failed on {ws}: winerror={rc} "
                f"({_FormatError(rc).strip()}); needs WRITE_OWNER on the directory",
                rc,
            )
    finally:
        k32.LocalFree(label_sd)

    # 临时目录在打标签之后再建：它会继承 Low 标签与工作区 ACE。
    try:
        os.makedirs(os.path.join(ws, ".ua", "sandbox-tmp"), exist_ok=True)
    except OSError as exc:  # pragma: no cover - 仅目录异常，失败在子进程里会自然暴露
        raise SandboxSetupError("mkdir_sandbox_tmp", f"{ws}: {exc}") from exc
    return restrict_sid


def _sid_bytes(sid_str: str) -> ctypes.c_void_p:
    out = ctypes.c_void_p()
    if not adv.ConvertStringSidToSidW(sid_str, ctypes.byref(out)):
        raise SandboxSetupError("convert_sid", _winerr(f"ConvertStringSidToSidW({sid_str})"))
    return out


def make_sandbox_token(
    restrict_sids: list[str], *, low: bool = True, write_restricted: bool = False
) -> int:
    """从当前进程令牌复制出受限令牌，并把完整性级别降到 Low。返回令牌句柄（int）。"""
    src = ctypes.c_void_p()
    if not adv.OpenProcessToken(k32.GetCurrentProcess(), TOKEN_ALL_ACCESS, ctypes.byref(src)):
        raise SandboxSetupError("open_own_token", _winerr("OpenProcessToken(TOKEN_ALL_ACCESS)"))
    count = len(restrict_sids)
    buf = ctypes.create_string_buffer(ctypes.sizeof(SID_AND_ATTRIBUTES) * max(count, 1))
    arr = (SID_AND_ATTRIBUTES * count).from_buffer(buf) if count else None
    sid_ptrs: list[ctypes.c_void_p] = []
    token = ctypes.c_void_p()
    try:
        if arr is not None:
            for index, sid_text in enumerate(restrict_sids):
                ptr = _sid_bytes(sid_text)
                sid_ptrs.append(ptr)
                arr[index].Sid = ptr
                arr[index].Attributes = 0
        flags = DISABLE_MAX_PRIVILEGE | (WRITE_RESTRICTED if write_restricted else 0)
        # CreateRestrictedToken(ExistingToken, Flags, DisableSidCount, SidsToDisable,
        #   DeletePrivilegeCount, PrivilegesToDelete, RestrictedSidCount, SidsToRestrict,
        #   NewToken) —— restricting SIDs 在最后。
        ok = adv.CreateRestrictedToken(
            src,
            flags,
            0,
            None,
            0,
            None,
            count,
            ctypes.cast(arr, ctypes.c_void_p) if arr is not None else None,
            ctypes.byref(token),
        )
        if not ok:
            raise SandboxSetupError(
                "create_restricted_token",
                _winerr(f"CreateRestrictedToken(flags={flags:#x}, sids={restrict_sids})"),
            )
    finally:
        k32.CloseHandle(src)
        for ptr in sid_ptrs:
            k32.LocalFree(ptr)

    if low:
        low_sid = _sid_bytes(SID_LOW_INTEGRITY)
        try:
            label = TOKEN_MANDATORY_LABEL()
            label.Label.Sid = low_sid
            label.Label.Attributes = SE_GROUP_INTEGRITY
            size = ctypes.sizeof(label) + int(adv.GetLengthSid(low_sid))
            if not adv.SetTokenInformation(
                token, TOKEN_INTEGRITY_LEVEL_CLASS, ctypes.byref(label), size
            ):
                err = int(_get_last_error())
                k32.CloseHandle(token)
                raise SandboxSetupError(
                    "set_token_integrity_low",
                    f"SetTokenInformation(TokenIntegrityLevel=Low): winerror={err} "
                    f"({_FormatError(err).strip()})",
                )
        finally:
            k32.LocalFree(low_sid)
    return int(token.value or 0)


def create_kill_on_close_job() -> int:
    """建一个 Job Object：句柄关闭即杀掉成员进程，未处理异常直接终止。"""
    job = k32.CreateJobObjectW(None, None)
    if not job:
        raise SandboxSetupError("create_job", _winerr("CreateJobObjectW"))
    info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = (
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION
    )
    if not k32.SetInformationJobObject(
        job, JOB_OBJECT_EXTENDED_LIMIT_INFO, ctypes.byref(info), ctypes.sizeof(info)
    ):
        err = int(_get_last_error())
        k32.CloseHandle(job)
        raise SandboxSetupError("set_job_info", f"SetInformationJobObject: winerror={err}", err)
    return int(job)


def _dup_inheritable(handle: int | None) -> int | None:
    if not handle:
        return None
    current = k32.GetCurrentProcess()
    out = ctypes.c_void_p()
    if not k32.DuplicateHandle(
        current, ctypes.c_void_p(handle), current, ctypes.byref(out), 0, 1, DUPLICATE_SAME_ACCESS
    ):
        raise SandboxSetupError("dup_std_handle", _winerr("DuplicateHandle"))
    return int(out.value or 0)


def _build_env_block(env: dict[str, str]) -> ctypes.Array[ctypes.c_wchar]:
    items = [f"{key}={value}" for key, value in env.items() if key and "=" not in key]
    return ctypes.create_unicode_buffer("\0".join(items) + "\0\0")


def run_in_sandbox(cmdline: str, workspace: str, *, low: bool = True) -> int:
    """在沙箱里运行 `cmdline` 并等待结束，返回子进程退出码。

    顺序：准备工作区（ACL+Low 标签）→ 受限令牌（[Everyone, Users, 工作区 SID]）→
    Job Object → `CreateProcessAsUserW`（挂起）→ 入 Job → 恢复线程 → 等待。
    任何一步失败都抛 `SandboxSetupError`，并且**不会**恢复目标进程（它至多被创建后
    立即终止）；`finally` 关闭 Job 句柄会清掉任何残留子孙。
    """
    ws = os.path.abspath(workspace)
    restrict_sid = prepare_workspace(ws)
    restrict_sids = [SID_EVERYONE, SID_USERS, restrict_sid]
    token = make_sandbox_token(restrict_sids, low=low)
    job = create_kill_on_close_job()
    in_h: int | None = None
    out_h: int | None = None
    err_h: int | None = None
    pi = PROCESS_INFORMATION()
    try:
        child_env = dict(os.environ)
        tmp = os.path.join(ws, ".ua", "sandbox-tmp")
        child_env["TEMP"] = tmp
        child_env["TMP"] = tmp
        child_env["TMPDIR"] = tmp
        child_env.setdefault("PYTHONIOENCODING", "utf-8")

        in_h = _dup_inheritable(k32.GetStdHandle(STD_INPUT_HANDLE))
        out_h = _dup_inheritable(k32.GetStdHandle(STD_OUTPUT_HANDLE))
        err_h = _dup_inheritable(k32.GetStdHandle(STD_ERROR_HANDLE))

        si = STARTUPINFOW()
        si.cb = ctypes.sizeof(STARTUPINFOW)
        si.dwFlags = STARTF_USESTDHANDLES
        si.hStdInput = in_h
        si.hStdOutput = out_h
        si.hStdError = err_h

        cmd_buf = ctypes.create_unicode_buffer(cmdline)
        env_block = _build_env_block(child_env)
        ok = adv.CreateProcessAsUserW(
            ctypes.c_void_p(token),
            None,
            cmd_buf,
            None,
            None,
            1,
            CREATE_SUSPENDED | CREATE_UNICODE_ENVIRONMENT | CREATE_DETACHED,
            ctypes.cast(env_block, ctypes.c_void_p),
            # runner 的 cwd 是 LocalExecution 解析后的 workdir（可能在工作区子目录）；
            # 在工作区内就沿用，否则回落到工作区根，避免 shell(cwd=...) 被静默跑偏。
            child_cwd(ws, os.getcwd()),
            ctypes.byref(si),
            ctypes.byref(pi),
        )
        if not ok:
            raise SandboxSetupError(
                "create_process",
                _winerr(f"CreateProcessAsUserW({cmdline!r})"),
            )

        # 子进程已拿到自己的标准句柄副本，父侧重复句柄可以关掉。
        for dup in (in_h, out_h, err_h):
            if dup:
                k32.CloseHandle(ctypes.c_void_p(dup))
        in_h = out_h = err_h = None

        if not k32.AssignProcessToJobObject(job, pi.hProcess):
            err = int(_get_last_error())
            k32.TerminateProcess(pi.hProcess, 1)
            raise SandboxSetupError(
                "assign_job",
                f"AssignProcessToJobObject: winerror={err} ({_FormatError(err).strip()})",
                err,
            )
        if int(k32.ResumeThread(pi.hThread)) == 0xFFFFFFFF:
            err = int(_get_last_error())
            k32.TerminateProcess(pi.hProcess, 1)
            raise SandboxSetupError("resume_thread", f"ResumeThread: winerror={err}", err)
        k32.CloseHandle(pi.hThread)
        pi.hThread = ctypes.c_void_p()

        k32.WaitForSingleObject(pi.hProcess, 0xFFFFFFFF)
        code = ctypes.c_uint32()
        if not k32.GetExitCodeProcess(pi.hProcess, ctypes.byref(code)):
            raise SandboxSetupError("get_exit_code", _winerr("GetExitCodeProcess"))
        return int(code.value)
    finally:
        for dup in (in_h, out_h, err_h):
            if dup:
                k32.CloseHandle(ctypes.c_void_p(dup))
        if pi.hThread:
            k32.CloseHandle(pi.hThread)
        if pi.hProcess:
            k32.CloseHandle(pi.hProcess)
        if token:
            k32.CloseHandle(ctypes.c_void_p(token))
        if job:
            # KILL_ON_JOB_CLOSE：关闭 Job 句柄会终止命令留下的任何后台子孙。
            k32.CloseHandle(ctypes.c_void_p(job))


# --------------------------------------------------------------------------- CLI（runner 入口）
_USAGE = "usage: sandbox.py --workspace DIR -- <command line>"


def _parse_cli(argv: list[str]) -> tuple[str, str]:
    workspace: str | None = None
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--":
            rest = argv[index + 1 :]
            if workspace is None:
                raise SandboxSetupError("usage", f"--workspace DIR is required; {_USAGE}")
            if not rest:
                raise SandboxSetupError("usage", f"no command given after '--'; {_USAGE}")
            cmdline = rest[0] if len(rest) == 1 else subprocess.list2cmdline(rest)
            return workspace, cmdline
        if token == "--workspace":
            if index + 1 >= len(argv) or workspace is not None:
                raise SandboxSetupError("usage", f"--workspace needs one DIR; {_USAGE}")
            workspace = argv[index + 1]
            if not workspace.strip():
                raise SandboxSetupError("usage", f"--workspace DIR must not be empty; {_USAGE}")
            index += 2
            continue
        raise SandboxSetupError("usage", f"unknown argument {token!r}; {_USAGE}")
    raise SandboxSetupError("usage", f"missing '--' and command line; {_USAGE}")


def main(argv: list[str]) -> int:
    """runner 入口：失败一律输出 `SANDBOX_SETUP_FAILED` 行并返回 126（fail-closed）。"""
    try:
        workspace, cmdline = _parse_cli(argv)
    except SandboxSetupError as exc:
        print(str(exc), file=sys.stderr, flush=True)
        return SETUP_FAILED_EXIT_CODE
    if not is_supported():
        print(
            f"{SETUP_FAILED_MARKER} stage=unsupported_platform winerror=0 "
            "msg=进程级沙箱仅支持 Windows，命令未执行",
            file=sys.stderr,
            flush=True,
        )
        return SETUP_FAILED_EXIT_CODE
    try:
        return run_in_sandbox(cmdline, workspace)
    except SandboxSetupError as exc:
        print(str(exc), file=sys.stderr, flush=True)
        return SETUP_FAILED_EXIT_CODE
    except Exception as exc:  # fail-closed：任何未预期异常都不能变成裸跑
        print(
            f"{SETUP_FAILED_MARKER} stage=unexpected winerror=0 msg={type(exc).__name__}: {exc}",
            file=sys.stderr,
            flush=True,
        )
        return SETUP_FAILED_EXIT_CODE


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
