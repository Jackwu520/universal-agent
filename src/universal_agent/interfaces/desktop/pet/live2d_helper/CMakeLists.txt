cmake_minimum_required(VERSION 3.16)
project(live2d_helper LANGUAGES CXX)

# Root of "CubismSdkForNative-5-r.6" (the folder that contains Core/ and Framework/).
# Can be passed as -DCUBISM_SDK_DIR=... or via the CUBISM_SDK_DIR environment variable.
set(CUBISM_SDK_DIR "" CACHE PATH "Cubism SDK for Native root (contains Core/ and Framework/)")
if(NOT CUBISM_SDK_DIR AND DEFINED ENV{CUBISM_SDK_DIR})
  set(CUBISM_SDK_DIR "$ENV{CUBISM_SDK_DIR}")
endif()
if(NOT CUBISM_SDK_DIR OR NOT EXISTS "${CUBISM_SDK_DIR}/Framework/src/CubismFramework.hpp")
  message(FATAL_ERROR
    "CUBISM_SDK_DIR must point to the Cubism SDK for Native 5 root (CubismSdkForNative-5-r.6). "
    "Pass -DCUBISM_SDK_DIR=<path> or set the CUBISM_SDK_DIR environment variable.")
endif()

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
if(NOT CMAKE_BUILD_TYPE AND NOT CMAKE_CONFIGURATION_TYPES)
  set(CMAKE_BUILD_TYPE Release CACHE STRING "" FORCE)
endif()

# The exe and its FrameworkShaders/ folder live next to the Python pet package
# (interfaces/desktop/pet/bin) so the app can find them without extra lookups.
if(NOT CMAKE_RUNTIME_OUTPUT_DIRECTORY)
  set(CMAKE_RUNTIME_OUTPUT_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}/../bin")
endif()

# Cubism Core is shipped as a static library in two CRT flavours; keep /MT to
# match Live2DCubismCore_MT.lib (one self-contained exe, no extra DLL to ship).
set(CMAKE_MSVC_RUNTIME_LIBRARY "MultiThreaded$<$<CONFIG:Debug>:Debug>")

if(MSVC)
  add_compile_options(/utf-8 /EHsc /MP /W3 /wd4100 /wd4244 /wd4267 /wd4456 /wd4457 /wd4458)
endif()

# --- Cubism Core (static) -----------------------------------------------------
if(MSVC_VERSION GREATER_EQUAL 1950)
  set(CUBISM_TOOLSET 145)  # VS 2026
else()
  set(CUBISM_TOOLSET 143)  # VS 2022
endif()
set(CUBISM_CORE_LIB_DIR "${CUBISM_SDK_DIR}/Core/lib/windows/x86_64/${CUBISM_TOOLSET}")
if(NOT EXISTS "${CUBISM_CORE_LIB_DIR}/Live2DCubismCore_MT.lib")
  # Fall back to any toolset folder that has the static lib (141/142/143/145).
  file(GLOB _core_dirs "${CUBISM_SDK_DIR}/Core/lib/windows/x86_64/*")
  list(SORT _core_dirs)
  foreach(_dir IN LISTS _core_dirs)
    if(EXISTS "${_dir}/Live2DCubismCore_MT.lib")
      set(CUBISM_CORE_LIB_DIR "${_dir}")
    endif()
  endforeach()
endif()
if(NOT EXISTS "${CUBISM_CORE_LIB_DIR}/Live2DCubismCore_MT.lib")
  message(FATAL_ERROR "Live2DCubismCore_MT.lib not found under ${CUBISM_SDK_DIR}/Core/lib/windows/x86_64")
endif()

# --- Cubism Framework (D3D11 backend only, compiled straight from the SDK) ---
file(GLOB_RECURSE CUBISM_FRAMEWORK_SOURCES CONFIGURE_DEPENDS "${CUBISM_SDK_DIR}/Framework/src/*.cpp")
foreach(_src IN LISTS CUBISM_FRAMEWORK_SOURCES)
  if(_src MATCHES "/Rendering/(D3D9|Metal|OpenGL|Vulkan)/")
    list(REMOVE_ITEM CUBISM_FRAMEWORK_SOURCES "${_src}")
  endif()
endforeach()

add_library(cubism_framework STATIC ${CUBISM_FRAMEWORK_SOURCES})
target_include_directories(cubism_framework PUBLIC
  "${CUBISM_SDK_DIR}/Framework/src"
  "${CUBISM_SDK_DIR}/Core/include"
)
target_link_libraries(cubism_framework PUBLIC d3d11 d3dcompiler dxgi)

# --- Helper executable ---------------------------------------------------------
add_executable(live2d_helper src/main.cpp src/ipc.h)
target_include_directories(live2d_helper PRIVATE src)
target_link_libraries(live2d_helper PRIVATE
  cubism_framework
  debug "${CUBISM_CORE_LIB_DIR}/Live2DCubismCore_MTd.lib"
  optimized "${CUBISM_CORE_LIB_DIR}/Live2DCubismCore_MT.lib"
  windowscodecs
  ole32
  user32
)

# CubismShader_D3D11 loads "FrameworkShaders/CubismEffect.fx" and
# "FrameworkShaders/CubismBlendMode.fx" relative to the executable directory.
add_custom_command(TARGET live2d_helper POST_BUILD
  COMMAND "${CMAKE_COMMAND}" -E rm -rf "$<TARGET_FILE_DIR:live2d_helper>/FrameworkShaders"
  COMMAND "${CMAKE_COMMAND}" -E make_directory "$<TARGET_FILE_DIR:live2d_helper>/FrameworkShaders"
  COMMAND "${CMAKE_COMMAND}" -E copy_if_different
    "${CUBISM_SDK_DIR}/Framework/src/Rendering/D3D11/Shaders/CubismEffect.fx"
    "${CUBISM_SDK_DIR}/Framework/src/Rendering/D3D11/Shaders/CubismBlendMode.fx"
    "$<TARGET_FILE_DIR:live2d_helper>/FrameworkShaders"
)
