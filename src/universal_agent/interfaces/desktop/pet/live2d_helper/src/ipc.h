// Shared-memory layout between live2d_helper.exe (C++/Cubism) and the Python pet
// overlay (interfaces/desktop/pet/live2d_ipc.py).
//
// Two pagefile-backed mappings, both created by the helper with
// CreateFileMappingW(INVALID_HANDLE_VALUE, ...) under the *plain* names below
// (no "Local\" prefix, so Python's mmap(..., tagname=name) opens the same object):
//
//   UAPetLive2dControl  -> struct L2dControlBlock   (Python writes, helper polls)
//   UAPetLive2dFrames   -> struct L2dFrameHeader + 2 x width*height*4 pixels
//
// Pixel format: BGRA byte order (= DIB 32bpp layout), *straight* (non-premultiplied)
// alpha. D3D renders premultiplied; the helper un-premultiplies during readback so
// Python (PIL alpha_composite) can composite straight-alpha layers directly.
//
// Keep this file byte-for-byte in sync with the struct definitions in
// live2d_ipc.py (all fields are fixed-width little-endian, no padding).

#pragma once

#include <cstdint>

namespace l2d {

constexpr uint32_t kCtrlMagic = 0x4332444Cu;   // 'L2DC'
constexpr uint32_t kFrameMagic = 0x4632444Cu;  // 'L2DF'
constexpr uint32_t kIpcVersion = 1u;

constexpr const wchar_t* kControlName = L"UAPetLive2dControl";
constexpr const wchar_t* kFramesName = L"UAPetLive2dFrames";
constexpr const wchar_t* kInstanceMutex = L"UAPetLive2dHelperInstance";

// L2dControlBlock::flags
constexpr uint32_t kFlagStopFirst = 1u << 0;  // StopAllMotions() before applying `motion`.

// L2dFrameHeader::state
constexpr uint32_t kStateLoading = 0u;
constexpr uint32_t kStateRunning = 1u;
constexpr uint32_t kStateError = 2u;

constexpr uint32_t kMaxParams = 256;  // additive parameter entries per frame
constexpr uint32_t kMaxResets = 64;   // reset-on-motion-change entries
constexpr uint32_t kMotionNameMax = 32;

#pragma pack(push, 1)

struct L2dParamEntry {
    uint16_t index;  // model parameter index (order of the helper's meta JSON)
    uint16_t pad;
    float value;  // additive value (AddParameterValue semantics)
};

struct L2dControlBlock {
    uint32_t magic;       // kCtrlMagic
    uint32_t version;     // kIpcVersion
    uint32_t seq;         // host bumps by 2 (odd while writing, even when stable)
    uint32_t stop;        // != 0 -> helper exits cleanly
    uint32_t motionGen;   // changed -> apply motion change below
    uint32_t flags;       // kFlagStopFirst
    char motion[kMotionNameMax];  // motion group name; empty = none
    uint32_t paramCount;  // valid entries in params[] (<= kMaxParams)
    uint32_t resetCount;  // valid entries in resetIndices[] (<= kMaxResets)
    uint16_t resetIndices[kMaxResets];  // params to reset to default when motionGen changes
    L2dParamEntry params[kMaxParams];
};

struct L2dFrameHeader {
    uint32_t magic;     // kFrameMagic
    uint32_t version;   // kIpcVersion
    uint32_t headerSize;  // byte offset of pixel data from mapping start (64B aligned)
    uint32_t width;
    uint32_t height;
    uint32_t bufferIndex;  // 0/1: buffer holding the newest complete frame
    uint32_t frameSeq;     // incremented on every published frame
    uint32_t state;        // kState*
    uint32_t fpsX10;       // actual publish rate * 10
    uint32_t heartbeatMs;  // GetTickCount() low bits at publish time
    uint32_t bufferSeq[2];  // frameSeq last written into each buffer
    uint32_t reserved[8];
};

#pragma pack(pop)

}  // namespace l2d
