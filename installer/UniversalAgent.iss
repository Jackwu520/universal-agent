; Universal Agent Windows 安装器脚本（Inno Setup 6）
; 用法：先运行 build_installer.bat，或手动：
;   1) .venv\Scripts\python.exe -m universal_agent.interfaces.desktop.pack
;   2) "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" installer\UniversalAgent.iss
;
; 数据目录固定在 %LOCALAPPDATA%\UniversalAgent，与安装路径解耦：
; 用户把程序装到任意盘符/目录都不会丢会话、记忆、.env 与模型配置。

#define AppName "Universal Agent"
#ifndef AppVersion
  #define AppVersion "0.1.0.dev1"
#endif
#define AppExeName "UniversalAgent.exe"
#define SourceDir "..\dist\UniversalAgent"
#define AppIcon "..\src\universal_agent\interfaces\desktop\assets\app.ico"

[Setup]
; 固定 AppId：同一台机器重复安装时识别为升级/覆盖，不会装出两份
AppId={{7C4E9A62-3B18-4D5F-9A21-8E0C6F2B41D0}
AppName={#AppName}
AppVersion={#AppVersion}
AppPublisher=Universal Agent
AppVerName={#AppName} {#AppVersion}
; {autopf} + lowest：普通用户装到 %LOCALAPPDATA%\Programs（无需管理员/UAC），
; 管理员运行时装到 C:\Program Files；两种情况下安装路径页都允许自由修改。
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
AllowNoIcons=yes
DisableProgramGroupPage=no
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=..\dist
OutputBaseFilename=UniversalAgent-{#AppVersion}-win64-Setup
SetupIconFile={#AppIcon}
UninstallDisplayIcon={app}\{#AppExeName}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
; 安装前提示关闭正在运行的程序，避免占用文件
CloseApplications=yes
RestartApplications=no

[Languages]
; 随项目自带简体中文语言包（MIT，来源见文件头），不依赖本机 Inno Setup 安装目录
Name: "chinesesimplified"; MessagesFile: ".\ChineseSimplified.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加图标:"

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExeName}"; IconFilename: "{app}\{#AppExeName}"
Name: "{group}\卸载 {#AppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExeName}"; Description: "立即启动 {#AppName}"; Flags: nowait postinstall skipifsilent

[UninstallRun]
; 卸载前先让常驻后端正常停止（窗口关闭不等于后端退出）
Filename: "{app}\{#AppExeName}"; Parameters: "--stop"; Flags: runhidden; RunOnceId: "StopBackend"

[UninstallDelete]
; 仅清理安装目录内的运行残留；用户数据保留在 %LOCALAPPDATA%\UniversalAgent
Type: filesandordirs; Name: "{app}\logs"
