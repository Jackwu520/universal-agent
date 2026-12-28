@echo off
rem One-click build for live2d_helper.exe (MSVC x64 + CMake + Ninja).
rem
rem   build.bat                 uses %CUBISM_SDK_DIR% or %USERPROFILE%\Desktop\CubismSdkForNative-5-r.6
rem   set CUBISM_SDK_DIR=...    to point at your Cubism SDK for Native 5 folder
rem
rem Output: ..\bin\live2d_helper.exe and ..\bin\FrameworkShaders\*.fx
setlocal

set "HERE=%~dp0"
if not defined CUBISM_SDK_DIR set "CUBISM_SDK_DIR=%USERPROFILE%\Desktop\CubismSdkForNative-5-r.6"
if not exist "%CUBISM_SDK_DIR%\Framework\src\CubismFramework.hpp" (
  echo [live2d_helper] Cubism SDK for Native 5 not found: %CUBISM_SDK_DIR%
  echo   Set CUBISM_SDK_DIR to the CubismSdkForNative-5-r.6 folder and run again.
  exit /b 1
)

rem --- locate vcvars64.bat ------------------------------------------------------
set "VCVARS="
set "VSWHERE=%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe"
if exist "%VSWHERE%" (
  for /f "usebackq tokens=*" %%i in (`"%VSWHERE%" -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath`) do (
    if exist "%%i\VC\Auxiliary\Build\vcvars64.bat" set "VCVARS=%%i\VC\Auxiliary\Build\vcvars64.bat"
  )
)
if not defined VCVARS (
  for %%e in (BuildTools Community Professional Enterprise) do (
    if exist "%ProgramFiles%\Microsoft Visual Studio\2022\%%e\VC\Auxiliary\Build\vcvars64.bat" set "VCVARS=%ProgramFiles%\Microsoft Visual Studio\2022\%%e\VC\Auxiliary\Build\vcvars64.bat"
    if exist "%ProgramFiles(x86)%\Microsoft Visual Studio\2022\%%e\VC\Auxiliary\Build\vcvars64.bat" set "VCVARS=%ProgramFiles(x86)%\Microsoft Visual Studio\2022\%%e\VC\Auxiliary\Build\vcvars64.bat"
  )
)
if not defined VCVARS (
  echo [live2d_helper] vcvars64.bat not found. Install Visual Studio 2022 Build Tools with the C++ workload.
  exit /b 1
)
call "%VCVARS%" >nul
if errorlevel 1 (
  echo [live2d_helper] failed to initialise the MSVC environment
  exit /b 1
)

rem vcvars64 relies on reg.exe to discover the Windows SDK; if that lookup did
rem not happen (restricted shells / sandboxes), add the newest installed SDK by
rem hand so rc.exe/mt.exe and the um/ucrt headers and libs are found.
if defined WindowsSdkDir goto :sdk_ok
set "PF86=%ProgramFiles(x86)%"
set "KITS=%PF86%\Windows Kits\10"
set "SDK_VER="
for /f "delims=" %%v in ('dir /b /ad /on "%KITS%\Include" 2^>nul') do set "SDK_VER=%%v"
if not defined SDK_VER goto :sdk_missing
if not exist "%KITS%\bin\%SDK_VER%\x64\rc.exe" goto :sdk_missing
set "WindowsSdkDir=%KITS%\"
set "WindowsSdkVersion=%SDK_VER%"
set "PATH=%KITS%\bin\%SDK_VER%\x64;%PATH%"
set "INCLUDE=%KITS%\Include\%SDK_VER%\ucrt;%KITS%\Include\%SDK_VER%\shared;%KITS%\Include\%SDK_VER%\um;%KITS%\Include\%SDK_VER%\winrt;%INCLUDE%"
set "LIB=%KITS%\Lib\%SDK_VER%\ucrt\x64;%KITS%\Lib\%SDK_VER%\um\x64;%LIB%"
echo [live2d_helper] Windows SDK set manually: %SDK_VER%
goto :sdk_ok
:sdk_missing
echo [live2d_helper] no usable Windows SDK 10 found under %KITS%
exit /b 1
:sdk_ok

rem Prefer the ninja that ships with Visual Studio over any other on PATH.
for %%I in ("%VCVARS%") do set "VS_ROOT=%%~dpI..\..\.."
if exist "%VS_ROOT%\Common7\IDE\CommonExtensions\Microsoft\CMake\Ninja\ninja.exe" set "PATH=%VS_ROOT%\Common7\IDE\CommonExtensions\Microsoft\CMake\Ninja;%PATH%"

rem --- locate cmake / ninja (VS ships both) --------------------------------------
set "CMAKE_EXE="
for /f "delims=" %%i in ('where cmake 2^>nul') do if not defined CMAKE_EXE set "CMAKE_EXE=%%i"
if not defined CMAKE_EXE (
  for %%e in (BuildTools Community Professional Enterprise) do (
    if exist "%ProgramFiles(x86)%\Microsoft Visual Studio\2022\%%e\Common7\IDE\CommonExtensions\Microsoft\CMake\CMake\bin\cmake.exe" set "CMAKE_EXE=%ProgramFiles(x86)%\Microsoft Visual Studio\2022\%%e\Common7\IDE\CommonExtensions\Microsoft\CMake\CMake\bin\cmake.exe"
    if exist "%ProgramFiles%\Microsoft Visual Studio\2022\%%e\Common7\IDE\CommonExtensions\Microsoft\CMake\CMake\bin\cmake.exe" set "CMAKE_EXE=%ProgramFiles%\Microsoft Visual Studio\2022\%%e\Common7\IDE\CommonExtensions\Microsoft\CMake\CMake\bin\cmake.exe"
  )
)
if not defined CMAKE_EXE (
  echo [live2d_helper] cmake.exe not found. Install the CMake component of Visual Studio.
  exit /b 1
)

set "GEN=Ninja"
set "NINJA_EXE="
for /f "delims=" %%i in ('where ninja 2^>nul') do if not defined NINJA_EXE set "NINJA_EXE=%%i"
if not defined NINJA_EXE set "GEN=Visual Studio 17 2022"

for %%I in ("%HERE%..\..\..\..\..\..") do set "REPO_ROOT=%%~fI"
if not defined LIVE2D_HELPER_BUILD_DIR set "LIVE2D_HELPER_BUILD_DIR=%REPO_ROOT%\build\live2d_helper"

echo [live2d_helper] SDK   : %CUBISM_SDK_DIR%
echo [live2d_helper] build : %LIVE2D_HELPER_BUILD_DIR%
echo [live2d_helper] cmake : %CMAKE_EXE% (generator: %GEN%)

if /i "%GEN%"=="Ninja" (
  "%CMAKE_EXE%" -S "%HERE%." -B "%LIVE2D_HELPER_BUILD_DIR%" -G Ninja -DCMAKE_BUILD_TYPE=Release -DCUBISM_SDK_DIR="%CUBISM_SDK_DIR%"
) else (
  "%CMAKE_EXE%" -S "%HERE%." -B "%LIVE2D_HELPER_BUILD_DIR%" -G "Visual Studio 17 2022" -A x64 -DCUBISM_SDK_DIR="%CUBISM_SDK_DIR%"
)
if errorlevel 1 exit /b 1
"%CMAKE_EXE%" --build "%LIVE2D_HELPER_BUILD_DIR%" --config Release
if errorlevel 1 exit /b 1

echo [live2d_helper] built: %HERE%..\bin\live2d_helper.exe
exit /b 0
