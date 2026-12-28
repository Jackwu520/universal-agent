// live2d_helper.exe — offscreen Live2D renderer for the desktop pet.
//
// Why a C++ helper: the pet overlay is a Python layered window that needs a
// transparent 420x460 frame every ~16 ms. WebView/Chromium offscreen capture in
// this repo measured 33.5 ms/frame and did not preserve alpha (see
// interfaces/desktop/pet/__init__.py), so the Live2D model is rendered by the
// official Cubism SDK for Native (Cubism 5) on a D3D11 offscreen target instead.
//
// Process contract (see src/ipc.h for the byte layout):
//   * creates named shared mappings "UAPetLive2dControl" and "UAPetLive2dFrames";
//   * renders width x height @ fps (default 420x460 @ 60) into a D3D11 R8G8B8A8
//     render target, copies the pixels back and publishes B,G,R,A premultiplied
//     frames (DIB-ready) into a double buffer;
//   * polls the control block every frame for the host's additive parameter
//     values (face / props / sticker / gaze / lip) and motion start/stop;
//   * exits on ctrl.stop, when the --parent-pid process dies, or on a console
//     interrupt.
//
// This file intentionally has no dependency on the SDK samples (no DirectXTK):
// PNG textures are decoded with WIC, files are read with plain Win32 calls and
// the Cubism Framework is compiled straight from the SDK tree.

#include "ipc.h"

#define NOMINMAX
#define WIN32_LEAN_AND_MEAN

#include <windows.h>
#include <wincodec.h>
#include <wrl/client.h>

#include <d3d11.h>
#include <dxgi.h>

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cmath>
#include <cstdarg>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <map>
#include <string>
#include <thread>
#include <vector>

#include <CubismFramework.hpp>
#include <CubismModelSettingJson.hpp>
#include <ICubismModelSetting.hpp>
#include <Id/CubismIdManager.hpp>
#include <Math/CubismMatrix44.hpp>
#include <Math/CubismModelMatrix.hpp>
#include <Model/CubismModel.hpp>
#include <Model/CubismUserModel.hpp>
#include <Motion/CubismBreathUpdater.hpp>
#include <Motion/CubismEyeBlinkUpdater.hpp>
#include <Motion/CubismMotion.hpp>
#include <Motion/CubismMotionManager.hpp>
#include <Motion/CubismPhysicsUpdater.hpp>
#include <Motion/CubismPoseUpdater.hpp>
#include <Effect/CubismBreath.hpp>
#include <Effect/CubismEyeBlink.hpp>
#include <Effect/CubismPose.hpp>
#include <Physics/CubismPhysics.hpp>
#include <Rendering/D3D11/CubismRenderer_D3D11.hpp>
#include <Type/csmString.hpp>

using Microsoft::WRL::ComPtr;
namespace Csm = Live2D::Cubism::Framework;

namespace {

// ---------------------------------------------------------------------------
// Logging
// ---------------------------------------------------------------------------

FILE* g_log = nullptr;

void LogLine(const char* fmt, ...) {
    char buf[1024];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(buf, sizeof(buf), fmt, ap);
    va_end(ap);
    if (g_log) {
        fprintf(g_log, "%s\n", buf);
        fflush(g_log);
    }
    fprintf(stderr, "%s\n", buf);
}

// Startup timing checkpoints (enabled from wmain).
ULONGLONG g_tBoot = 0;
void BootLog(const char* what) {
    if (!g_tBoot) return;
    LogLine("boot: %s (+%llu ms)", what, (unsigned long long)(GetTickCount64() - g_tBoot));
}

// ---------------------------------------------------------------------------
// UTF-8 <-> UTF-16 and file helpers
// ---------------------------------------------------------------------------

std::wstring Utf8ToWide(const std::string& s) {
    if (s.empty()) return std::wstring();
    const int n = MultiByteToWideChar(CP_UTF8, 0, s.data(), (int)s.size(), nullptr, 0);
    std::wstring w(n, L'\0');
    MultiByteToWideChar(CP_UTF8, 0, s.data(), (int)s.size(), &w[0], n);
    return w;
}

std::string WideToUtf8(const std::wstring& w) {
    if (w.empty()) return std::string();
    const int n = WideCharToMultiByte(CP_UTF8, 0, w.data(), (int)w.size(), nullptr, 0, nullptr, nullptr);
    std::string s(n, '\0');
    WideCharToMultiByte(CP_UTF8, 0, w.data(), (int)w.size(), &s[0], n, nullptr, nullptr);
    return s;
}

std::string g_exeDir;  // UTF-8, with a trailing backslash

void InitExeDir() {
    wchar_t buf[MAX_PATH];
    const DWORD n = GetModuleFileNameW(nullptr, buf, MAX_PATH);
    std::wstring w(buf, n);
    const size_t slash = w.find_last_of(L"\\/");
    w = (slash == std::wstring::npos) ? std::wstring() : w.substr(0, slash + 1);
    g_exeDir = WideToUtf8(w);
}

bool ReadAllBytes(const std::string& utf8Path, std::vector<uint8_t>& out) {
    const std::wstring wpath = Utf8ToWide(utf8Path);
    HANDLE h = CreateFileW(wpath.c_str(), GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE, nullptr,
                           OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr);
    if (h == INVALID_HANDLE_VALUE) {
        LogLine("open failed (%lu): %s", GetLastError(), utf8Path.c_str());
        return false;
    }
    LARGE_INTEGER size{};
    if (!GetFileSizeEx(h, &size) || size.QuadPart < 0) {
        CloseHandle(h);
        return false;
    }
    out.resize((size_t)size.QuadPart);
    size_t got = 0;
    while (got < out.size()) {
        const DWORD want = (DWORD)std::min<size_t>(out.size() - got, 1u << 20);
        DWORD n = 0;
        if (!ReadFile(h, out.data() + got, want, &n, nullptr) || n == 0) break;
        got += n;
    }
    CloseHandle(h);
    out.resize(got);
    return got == (size_t)size.QuadPart;
}

bool WriteAllText(const std::string& utf8Path, const std::string& text) {
    const std::wstring wpath = Utf8ToWide(utf8Path);
    HANDLE h = CreateFileW(wpath.c_str(), GENERIC_WRITE, 0, nullptr, CREATE_ALWAYS, FILE_ATTRIBUTE_NORMAL,
                           nullptr);
    if (h == INVALID_HANDLE_VALUE) {
        LogLine("write failed (%lu): %s", GetLastError(), utf8Path.c_str());
        return false;
    }
    DWORD written = 0;
    const BOOL ok = WriteFile(h, text.data(), (DWORD)text.size(), &written, nullptr);
    CloseHandle(h);
    return ok && written == text.size();
}

// ---------------------------------------------------------------------------
// Cubism framework callbacks
// ---------------------------------------------------------------------------

void CubismLog(const Csm::csmChar* message) { LogLine("[cubism] %s", message); }

Csm::csmByte* CubismLoadFile(const std::string filePath, Csm::csmSizeInt* outSize) {
    std::string full = filePath;
    // The D3D11 shader code loads "FrameworkShaders/*.fx" relative to the exe.
    if (full.find("FrameworkShaders/") == 0) full = g_exeDir + full;
    std::vector<uint8_t> data;
    if (!ReadAllBytes(full, data)) {
        if (outSize) *outSize = 0;
        return nullptr;
    }
    Csm::csmByte* buf = new Csm::csmByte[data.empty() ? 1 : data.size()];
    if (!data.empty()) memcpy(buf, data.data(), data.size());
    if (outSize) *outSize = (Csm::csmSizeInt)data.size();
    return buf;
}

void CubismReleaseBytes(Csm::csmByte* data) { delete[] data; }

class HelperAllocator : public Csm::ICubismAllocator {
public:
    void* Allocate(const Csm::csmSizeType size) override { return malloc(size); }
    void Deallocate(void* memory) override { free(memory); }
    void* AllocateAligned(const Csm::csmSizeType size, const Csm::csmUint32 alignment) override {
        return _aligned_malloc(size, alignment);
    }
    void DeallocateAligned(void* alignedMemory) override { _aligned_free(alignedMemory); }
};

// ---------------------------------------------------------------------------
// Shared memory mapping
// ---------------------------------------------------------------------------

class SharedMapping {
public:
    SharedMapping() = default;
    SharedMapping(const SharedMapping&) = delete;
    SharedMapping& operator=(const SharedMapping&) = delete;

    bool Create(const wchar_t* name, size_t bytes) {
        Close();
        _handle = CreateFileMappingW(INVALID_HANDLE_VALUE, nullptr, PAGE_READWRITE,
                                     (DWORD)(bytes >> 32), (DWORD)(bytes & 0xFFFFFFFFu), name);
        if (!_handle) {
            LogLine("CreateFileMapping failed (%lu)", GetLastError());
            return false;
        }
        _ptr = MapViewOfFile(_handle, FILE_MAP_ALL_ACCESS, 0, 0, bytes);
        if (!_ptr) {
            LogLine("MapViewOfFile failed (%lu)", GetLastError());
            Close();
            return false;
        }
        _bytes = bytes;
        memset(_ptr, 0, bytes);
        return true;
    }

    void Close() {
        if (_ptr) {
            UnmapViewOfFile(_ptr);
            _ptr = nullptr;
        }
        if (_handle) {
            CloseHandle(_handle);
            _handle = nullptr;
        }
        _bytes = 0;
    }

    ~SharedMapping() { Close(); }

    void* ptr() const { return _ptr; }
    size_t bytes() const { return _bytes; }

private:
    HANDLE _handle = nullptr;
    void* _ptr = nullptr;
    size_t _bytes = 0;
};

// ---------------------------------------------------------------------------
// WIC PNG decoding -> D3D11 texture
// ---------------------------------------------------------------------------

bool LoadPngTexture(ID3D11Device* device, const std::string& utf8Path, ID3D11ShaderResourceView** outSrv) {
    ComPtr<IWICImagingFactory> factory;
    HRESULT hr = CoCreateInstance(CLSID_WICImagingFactory, nullptr, CLSCTX_INPROC_SERVER,
                                  IID_PPV_ARGS(&factory));
    if (FAILED(hr)) {
        LogLine("WIC factory failed 0x%08lX", hr);
        return false;
    }

    ComPtr<IWICBitmapDecoder> decoder;
    hr = factory->CreateDecoderFromFilename(Utf8ToWide(utf8Path).c_str(), nullptr, GENERIC_READ,
                                            WICDecodeMetadataCacheOnLoad, &decoder);
    if (FAILED(hr)) {
        LogLine("WIC decoder failed 0x%08lX: %s", hr, utf8Path.c_str());
        return false;
    }

    ComPtr<IWICBitmapFrameDecode> frame;
    hr = decoder->GetFrame(0, &frame);
    if (FAILED(hr)) return false;

    ComPtr<IWICFormatConverter> conv;
    hr = factory->CreateFormatConverter(&conv);
    if (FAILED(hr)) return false;
    hr = conv->Initialize(frame.Get(), GUID_WICPixelFormat32bppBGRA, WICBitmapDitherTypeNone, nullptr, 0.0,
                          WICBitmapPaletteTypeCustom);
    if (FAILED(hr)) {
        LogLine("WIC format convert failed 0x%08lX: %s", hr, utf8Path.c_str());
        return false;
    }

    UINT w = 0, h = 0;
    conv->GetSize(&w, &h);
    if (w == 0 || h == 0) return false;
    std::vector<uint8_t> pixels((size_t)w * h * 4);
    hr = conv->CopyPixels(nullptr, w * 4, (UINT)pixels.size(), pixels.data());
    if (FAILED(hr)) return false;

    D3D11_TEXTURE2D_DESC desc{};
    desc.Width = w;
    desc.Height = h;
    desc.MipLevels = 1;
    desc.ArraySize = 1;
    desc.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
    desc.SampleDesc.Count = 1;
    desc.Usage = D3D11_USAGE_IMMUTABLE;
    desc.BindFlags = D3D11_BIND_SHADER_RESOURCE;

    D3D11_SUBRESOURCE_DATA init{};
    init.pSysMem = pixels.data();
    init.SysMemPitch = w * 4;

    ComPtr<ID3D11Texture2D> tex;
    hr = device->CreateTexture2D(&desc, &init, &tex);
    if (FAILED(hr)) {
        LogLine("CreateTexture2D failed 0x%08lX: %s", hr, utf8Path.c_str());
        return false;
    }
    hr = device->CreateShaderResourceView(tex.Get(), nullptr, outSrv);
    if (FAILED(hr)) {
        LogLine("CreateShaderResourceView failed 0x%08lX", hr);
        return false;
    }
    LogLine("texture loaded: %ux%u %s", w, h, utf8Path.c_str());
    return true;
}

// ---------------------------------------------------------------------------
// Live2D model (CubismUserModel subclass, mirrors the SDK sample's
// CubismUserModelExtend but without samples/ and without expressions, since
// this model has none in model3.json; the 44 "expressions" are additive
// parameter switches applied by the host through the additive layer).
// ---------------------------------------------------------------------------

class PetModel : public Csm::CubismUserModel {
public:
    PetModel() = default;
    ~PetModel() override { Release(); }

    bool Setup(const std::string& model3Path, ID3D11Device* device, ID3D11DeviceContext* context,
               uint32_t width, uint32_t height);
    void UpdateParameters(float dt, const l2d::L2dParamEntry* params, uint32_t count);
    void Draw(uint32_t width, uint32_t height, float zoom, float offX, float offY);
    bool StartMotion(const char* group);
    void StopMotions();
    void ResetParams(const uint16_t* indices, uint32_t count);
    int ParamIndex(const char* name);
    std::string MetaJson(const std::string& modelPath, uint32_t width, uint32_t height) const;
    void Shutdown() { Release(); }

private:
    template <typename Fn>
    bool LoadAsset(const char* assetName, Fn&& fn) {
        if (!assetName || !*assetName) return false;
        std::vector<uint8_t> bytes;
        if (!ReadAllBytes(_baseDir + assetName, bytes)) return false;
        fn(bytes.data(), (Csm::csmSizeInt)bytes.size());
        return true;
    }
    void PreloadMotionGroup(const char* group);
    bool SetupTextures();
    void Release();
    static std::string JsonEscape(const std::string& s);

    ID3D11Device* _device = nullptr;
    ID3D11DeviceContext* _context = nullptr;
    Csm::CubismModelSettingJson* _modelJson = nullptr;
    std::string _baseDir;  // directory of the model3.json, with trailing slash
    std::map<std::string, Csm::ACubismMotion*> _motionByGroup;  // owns the first motion of each group
    std::vector<std::string> _motionGroups;
    std::vector<ID3D11ShaderResourceView*> _textures;
    bool _motionUpdated = false;
    bool _ready = false;
};

bool PetModel::Setup(const std::string& model3Path, ID3D11Device* device, ID3D11DeviceContext* context,
                     uint32_t width, uint32_t height) {
    _device = device;
    _context = context;
    _updating = true;
    _initialized = false;

    const size_t slash = model3Path.find_last_of("/\\");
    _baseDir = (slash == std::string::npos) ? std::string() : model3Path.substr(0, slash + 1);

    std::vector<uint8_t> bytes;
    if (!ReadAllBytes(model3Path, bytes)) return false;
    _modelJson = new Csm::CubismModelSettingJson(bytes.data(), (Csm::csmSizeInt)bytes.size());
    if (!_modelJson) return false;

    // Moc.
    if (!LoadAsset(_modelJson->GetModelFileName(),
                   [this](Csm::csmByte* b, Csm::csmSizeInt s) { LoadModel(b, s, false); }) ||
        !_model) {
        LogLine("failed to load moc: %s", _modelJson->GetModelFileName());
        return false;
    }
    BootLog("moc loaded");

    // Pose (optional; this model has none).
    if (LoadAsset(_modelJson->GetPoseFileName(),
                  [this](Csm::csmByte* b, Csm::csmSizeInt s) { LoadPose(b, s); })) {
        if (_pose) _updateScheduler.AddUpdatableList(CSM_NEW Csm::CubismPoseUpdater(*_pose));
    }

    // Physics.
    if (LoadAsset(_modelJson->GetPhysicsFileName(),
                  [this](Csm::csmByte* b, Csm::csmSizeInt s) { LoadPhysics(b, s); })) {
        if (_physics) _updateScheduler.AddUpdatableList(CSM_NEW Csm::CubismPhysicsUpdater(*_physics));
    }

    // Eye blink.
    _eyeBlink = Csm::CubismEyeBlink::Create(_modelJson);
    if (_eyeBlink) {
        _updateScheduler.AddUpdatableList(CSM_NEW Csm::CubismEyeBlinkUpdater(_motionUpdated, *_eyeBlink));
    }

    // Breath.
    _breath = Csm::CubismBreath::Create();
    if (_breath) {
        auto id = [](const char* name) { return Csm::CubismFramework::GetIdManager()->GetId(name); };
        Csm::csmVector<Csm::CubismBreath::BreathParameterData> bp;
        bp.PushBack(Csm::CubismBreath::BreathParameterData(id("ParamAngleX"), 0.0f, 15.0f, 6.5345f, 0.5f));
        bp.PushBack(Csm::CubismBreath::BreathParameterData(id("ParamAngleY"), 0.0f, 8.0f, 3.5345f, 0.5f));
        bp.PushBack(Csm::CubismBreath::BreathParameterData(id("ParamAngleZ"), 0.0f, 10.0f, 5.5345f, 0.5f));
        bp.PushBack(Csm::CubismBreath::BreathParameterData(id("ParamBodyAngleX"), 0.0f, 4.0f, 15.5345f, 0.5f));
        bp.PushBack(Csm::CubismBreath::BreathParameterData(id("ParamBreath"), 0.5f, 0.5f, 3.2345f, 0.5f));
        _breath->SetParameters(bp);
        _updateScheduler.AddUpdatableList(CSM_NEW Csm::CubismBreathUpdater(*_breath));
    }

    _updateScheduler.SortUpdatableList();

    // Layout + initial base state.
    Csm::csmMap<Csm::csmString, Csm::csmFloat32> layout;
    _modelJson->GetLayoutMap(layout);
    _modelMatrix->SetupFromLayout(layout);
    _model->SaveParameters();

    // Motions (first motion of every group in model3.json).
    const Csm::csmInt32 groupCount = _modelJson->GetMotionGroupCount();
    for (Csm::csmInt32 i = 0; i < groupCount; ++i) {
        const Csm::csmChar* group = _modelJson->GetMotionGroupName(i);
        PreloadMotionGroup(group);
    }
    _motionManager->StopAllMotions();
    BootLog("motions + physics");

    // Renderer + textures.
    CreateRenderer(width, height);
    if (!GetRenderer<Csm::Rendering::CubismRenderer_D3D11>()) return false;
    BootLog("model renderer");
    if (!SetupTextures()) return false;
    BootLog("textures");

    _updating = false;
    _initialized = true;
    _ready = true;
    LogLine("model ready: canvas %.1fx%.1f, params %d, motions %zu", _model->GetCanvasWidth(),
            _model->GetCanvasHeight(), (int)_model->GetParameterCount(), _motionGroups.size());
    return true;
}

void PetModel::PreloadMotionGroup(const char* group) {
    if (!_modelJson->GetMotionCount(group)) return;
    const char* fileName = _modelJson->GetMotionFileName(group, 0);
    if (!fileName || !*fileName) return;
    std::vector<uint8_t> bytes;
    if (!ReadAllBytes(_baseDir + fileName, bytes)) return;
    const std::string key = std::string(group) + "_0";
    Csm::ACubismMotion* motion = LoadMotion(bytes.data(), (Csm::csmSizeInt)bytes.size(), key.c_str(), nullptr,
                                            nullptr, _modelJson, group, 0);
    if (!motion) {
        LogLine("motion load failed: %s", group);
        return;
    }
    _motionByGroup[group] = motion;
    _motionGroups.push_back(group);
}

bool PetModel::SetupTextures() {
    auto* renderer = GetRenderer<Csm::Rendering::CubismRenderer_D3D11>();
    if (!renderer) return false;
    const Csm::csmInt32 count = _modelJson->GetTextureCount();
    for (Csm::csmInt32 i = 0; i < count; ++i) {
        const char* name = _modelJson->GetTextureFileName(i);
        if (!name || !*name) continue;
        ID3D11ShaderResourceView* srv = nullptr;
        if (!LoadPngTexture(_device, _baseDir + name, &srv)) return false;
        _textures.push_back(srv);
        renderer->BindTexture((Csm::csmUint32)i, srv);
    }
    // isPreMult = false: PNG textures are straight alpha, shader premultiplies on output.
    renderer->IsPremultipliedAlpha(false);
    return !_textures.empty();
}

void PetModel::Release() {
    if (!_device) return;
    DeleteRenderer();  // drop renderer before releasing the textures it references
    for (auto& kv : _motionByGroup) Csm::ACubismMotion::Delete(kv.second);
    _motionByGroup.clear();
    _motionGroups.clear();
    for (auto* srv : _textures) {
        if (srv) srv->Release();
    }
    _textures.clear();
    if (_modelJson) {
        delete _modelJson;
        _modelJson = nullptr;
    }
    _device = nullptr;
    _context = nullptr;
    _ready = false;
}

void PetModel::UpdateParameters(float dt, const l2d::L2dParamEntry* params, uint32_t count) {
    if (!_ready) return;

    _model->LoadParameters();
    _motionUpdated = false;
    if (!_motionManager->IsFinished()) {
        _motionUpdated = _motionManager->UpdateMotion(_model, dt);
    }
    // The saved state after UpdateMotion becomes next frame's base (standard SDK
    // flow); effects and the host's additive layer are applied after this point so
    // they never accumulate into the base.
    _model->SaveParameters();
    _updateScheduler.OnLateUpdate(_model, dt);

    const Csm::csmInt32 paramCount = _model->GetParameterCount();
    for (uint32_t i = 0; i < count; ++i) {
        const l2d::L2dParamEntry& p = params[i];
        if ((Csm::csmInt32)p.index < paramCount && p.value != 0.0f) {
            _model->AddParameterValue((Csm::csmInt32)p.index, p.value);
        }
    }
    _model->Update();
}

void PetModel::Draw(uint32_t width, uint32_t height, float zoom, float offX, float offY) {
    if (!_ready) return;
    auto* renderer = GetRenderer<Csm::Rendering::CubismRenderer_D3D11>();
    if (!renderer) return;

    renderer->StartFrame(_context);

    Csm::CubismMatrix44 projection;
    projection.LoadIdentity();
    if (_model->GetCanvasWidth() > 1.0f && width < height) {
        // Tall target for a wide canvas (same rule as the SDK sample).
        GetModelMatrix()->SetWidth(2.0f);
        projection.Scale(1.0f, (float)width / (float)height);
    } else {
        projection.Scale((float)height / (float)width, 1.0f);
    }
    if (zoom != 1.0f) projection.ScaleRelative(zoom, zoom);
    if (offX != 0.0f || offY != 0.0f) projection.Translate(offX, offY);

    projection.MultiplyByMatrix(_modelMatrix);
    renderer->SetMvpMatrix(&projection);
    renderer->DrawModel();

    renderer->EndFrame();
}

bool PetModel::StartMotion(const char* group) {
    auto it = _motionByGroup.find(group);
    if (it == _motionByGroup.end()) return false;
    // Single controller: the host already arbitrates; always pre-empt.
    _motionManager->StartMotionPriority(it->second, false, 3);
    return true;
}

void PetModel::StopMotions() {
    if (_motionManager) _motionManager->StopAllMotions();
}

void PetModel::ResetParams(const uint16_t* indices, uint32_t count) {
    if (!_ready) return;
    const Csm::csmInt32 paramCount = _model->GetParameterCount();
    for (uint32_t i = 0; i < count; ++i) {
        if ((Csm::csmInt32)indices[i] < paramCount) {
            _model->SetParameterValue((Csm::csmInt32)indices[i],
                                      _model->GetParameterDefaultValue((Csm::csmUint32)indices[i]));
        }
    }
    _model->SaveParameters();
}

int PetModel::ParamIndex(const char* name) {
    if (!_model || !name || !*name) return -1;
    const Csm::CubismIdHandle id = Csm::CubismFramework::GetIdManager()->GetId(name);
    return _model->GetParameterIndex(id);
}

std::string PetModel::JsonEscape(const std::string& s) {
    std::string out;
    out.reserve(s.size() + 8);
    for (const char c : s) {
        switch (c) {
            case '"': out += "\\\""; break;
            case '\\': out += "\\\\"; break;
            case '\n': out += "\\n"; break;
            case '\r': out += "\\r"; break;
            case '\t': out += "\\t"; break;
            default:
                if ((unsigned char)c < 0x20) {
                    char buf[8];
                    snprintf(buf, sizeof(buf), "\\u%04x", (unsigned)c);
                    out += buf;
                } else {
                    out += c;
                }
        }
    }
    return out;
}

std::string PetModel::MetaJson(const std::string& modelPath, uint32_t width, uint32_t height) const {
    std::string s;
    s += "{\n";
    s += "  \"version\": " + std::to_string(l2d::kIpcVersion) + ",\n";
    s += "  \"model\": \"" + JsonEscape(modelPath) + "\",\n";
    s += "  \"width\": " + std::to_string(width) + ",\n";
    s += "  \"height\": " + std::to_string(height) + ",\n";
    s += "  \"canvasWidth\": " + std::to_string(_model->GetCanvasWidth()) + ",\n";
    s += "  \"canvasHeight\": " + std::to_string(_model->GetCanvasHeight()) + ",\n";
    s += "  \"paramCount\": " + std::to_string(_model->GetParameterCount()) + ",\n";
    s += "  \"params\": [";
    const Csm::csmInt32 n = _model->GetParameterCount();
    for (Csm::csmInt32 i = 0; i < n; ++i) {
        const Csm::CubismIdHandle id = _model->GetParameterId((Csm::csmUint32)i);
        s += (i ? ", \"" : "\"") + JsonEscape(id->GetString().GetRawString()) + "\"";
    }
    s += "],\n";
    s += "  \"motions\": [";
    for (size_t i = 0; i < _motionGroups.size(); ++i) {
        s += (i ? ", \"" : "\"") + JsonEscape(_motionGroups[i]) + "\"";
    }
    s += "]\n}\n";
    return s;
}

// ---------------------------------------------------------------------------
// Argument parsing
// ---------------------------------------------------------------------------

struct Args {
    std::string model;
    uint32_t width = 420;
    uint32_t height = 460;
    int fps = 60;
    float zoom = 1.0f;
    float offX = 0.0f;
    float offY = 0.0f;
    std::string metaOut;
    std::string snapshotPath;
    int snapshotFrames = 45;
    std::string snapshotMotion;
    std::string snapshotAdd;
    DWORD parentPid = 0;
    std::string logPath;
};

bool ParseArgs(int argc, wchar_t** argv, Args& a) {
    auto value = [&](int& i) -> std::string {
        if (i + 1 >= argc) return std::string();
        return WideToUtf8(argv[++i]);
    };
    for (int i = 1; i < argc; ++i) {
        const std::string key = WideToUtf8(argv[i]);
        if (key == "--model") {
            a.model = value(i);
        } else if (key == "--width") {
            a.width = (uint32_t)std::max(32, atoi(value(i).c_str()));
        } else if (key == "--height") {
            a.height = (uint32_t)std::max(32, atoi(value(i).c_str()));
        } else if (key == "--fps") {
            a.fps = std::clamp(atoi(value(i).c_str()), 1, 144);
        } else if (key == "--zoom") {
            a.zoom = (float)atof(value(i).c_str());
        } else if (key == "--offset-x") {
            a.offX = (float)atof(value(i).c_str());
        } else if (key == "--offset-y") {
            a.offY = (float)atof(value(i).c_str());
        } else if (key == "--meta-out") {
            a.metaOut = value(i);
        } else if (key == "--snapshot") {
            a.snapshotPath = value(i);
        } else if (key == "--snapshot-frames") {
            a.snapshotFrames = std::clamp(atoi(value(i).c_str()), 1, 6000);
        } else if (key == "--snapshot-motion") {
            a.snapshotMotion = value(i);
        } else if (key == "--snapshot-add") {
            a.snapshotAdd = value(i);
        } else if (key == "--parent-pid") {
            a.parentPid = (DWORD)strtoul(value(i).c_str(), nullptr, 10);
        } else if (key == "--log") {
            a.logPath = value(i);
        } else {
            LogLine("unknown argument: %s", key.c_str());
            return false;
        }
    }
    if (a.model.empty()) {
        LogLine("--model <c_0120.model3.json> is required");
        return false;
    }
    return true;
}

// ---------------------------------------------------------------------------
// Snapshot helpers (smoke test): write a 24-bit BMP composited over white
// ---------------------------------------------------------------------------

void WriteLe16(std::vector<uint8_t>& out, uint16_t v) {
    out.push_back((uint8_t)(v & 0xFF));
    out.push_back((uint8_t)(v >> 8));
}

void WriteLe32(std::vector<uint8_t>& out, uint32_t v) {
    out.push_back((uint8_t)(v & 0xFF));
    out.push_back((uint8_t)((v >> 8) & 0xFF));
    out.push_back((uint8_t)((v >> 16) & 0xFF));
    out.push_back((uint8_t)((v >> 24) & 0xFF));
}

bool WriteFileBytes(const std::string& utf8Path, const std::vector<uint8_t>& data) {
    const std::wstring wpath = Utf8ToWide(utf8Path);
    HANDLE h = CreateFileW(wpath.c_str(), GENERIC_WRITE, 0, nullptr, CREATE_ALWAYS, FILE_ATTRIBUTE_NORMAL,
                           nullptr);
    if (h == INVALID_HANDLE_VALUE) {
        LogLine("write failed (%lu): %s", GetLastError(), utf8Path.c_str());
        return false;
    }
    DWORD written = 0;
    const BOOL ok = WriteFile(h, data.data(), (DWORD)data.size(), &written, nullptr);
    CloseHandle(h);
    return ok && written == data.size();
}

bool SaveBmpOverWhite(const std::string& utf8Path, const uint8_t* bgraStraight, uint32_t w, uint32_t h) {
    const uint32_t rowSize = (w * 3 + 3) & ~3u;
    std::vector<uint8_t> out;
    out.reserve(54 + (size_t)rowSize * h);
    out.push_back('B');
    out.push_back('M');
    WriteLe32(out, (uint32_t)(54 + (size_t)rowSize * h));
    WriteLe32(out, 0);
    WriteLe32(out, 54);
    WriteLe32(out, 40);
    WriteLe32(out, w);
    WriteLe32(out, h);
    WriteLe16(out, 1);
    WriteLe16(out, 24);
    WriteLe32(out, 0);
    WriteLe32(out, rowSize * h);
    WriteLe32(out, 2835);
    WriteLe32(out, 2835);
    WriteLe32(out, 0);
    WriteLe32(out, 0);
    std::vector<uint8_t> row(rowSize, 0);
    for (uint32_t y = 0; y < h; ++y) {
        const uint8_t* src = bgraStraight + (size_t)(h - 1 - y) * w * 4;
        for (uint32_t x = 0; x < w; ++x) {
            const uint32_t a = src[x * 4 + 3];
            const uint32_t inv = 255 - a;
            // straight source over white: c_out = (c * a + 255 * (1 - a)) / 255
            row[x * 3 + 0] = (uint8_t)((src[x * 4 + 0] * a + 255 * inv + 127) / 255);
            row[x * 3 + 1] = (uint8_t)((src[x * 4 + 1] * a + 255 * inv + 127) / 255);
            row[x * 3 + 2] = (uint8_t)((src[x * 4 + 2] * a + 255 * inv + 127) / 255);
        }
        out.insert(out.end(), row.begin(), row.end());
    }
    return WriteFileBytes(utf8Path, out);
}

// ---------------------------------------------------------------------------
// Renderer + shared frame publishing
// ---------------------------------------------------------------------------

class Renderer {
public:
    bool Init(uint32_t w, uint32_t h) {
        _w = w;
        _h = h;
        // Prefer the hardware device; fall back to WARP (VMs / remote sessions).
        HRESULT hr = D3D11CreateDevice(nullptr, D3D_DRIVER_TYPE_HARDWARE, nullptr, 0, nullptr, 0,
                                       D3D11_SDK_VERSION, &_device, &_featureLevel, &_context);
        if (FAILED(hr)) {
            LogLine("hardware D3D11 device failed 0x%08lX, trying WARP", hr);
            hr = D3D11CreateDevice(nullptr, D3D_DRIVER_TYPE_WARP, nullptr, 0, nullptr, 0, D3D11_SDK_VERSION,
                                   &_device, &_featureLevel, &_context);
        }
        if (FAILED(hr)) {
            LogLine("D3D11CreateDevice failed 0x%08lX", hr);
            return false;
        }

        D3D11_TEXTURE2D_DESC desc{};
        desc.Width = w;
        desc.Height = h;
        desc.MipLevels = 1;
        desc.ArraySize = 1;
        desc.Format = DXGI_FORMAT_R8G8B8A8_UNORM;
        desc.SampleDesc.Count = 1;
        desc.Usage = D3D11_USAGE_DEFAULT;
        desc.BindFlags = D3D11_BIND_RENDER_TARGET;
        if (FAILED(_device->CreateTexture2D(&desc, nullptr, &_rt))) return false;
        if (FAILED(_device->CreateRenderTargetView(_rt.Get(), nullptr, &_rtv))) return false;

        D3D11_TEXTURE2D_DESC sd = desc;
        sd.Usage = D3D11_USAGE_STAGING;
        sd.BindFlags = 0;
        sd.CPUAccessFlags = D3D11_CPU_ACCESS_READ;
        if (FAILED(_device->CreateTexture2D(&sd, nullptr, &_staging))) return false;
        return true;
    }

    ID3D11Device* device() const { return _device.Get(); }
    ID3D11DeviceContext* context() const { return _context.Get(); }

    // Clear, draw, copy the render target back to `bgraOut` (B,G,R,A premultiplied).
    bool DrawAndReadback(PetModel& model, float zoom, float offX, float offY, uint8_t* bgraOut) {
        const float clear[4] = {0.0f, 0.0f, 0.0f, 0.0f};
        _context->OMSetRenderTargets(1, _rtv.GetAddressOf(), nullptr);
        _context->ClearRenderTargetView(_rtv.Get(), clear);

        model.Draw(_w, _h, zoom, offX, offY);

        _context->CopyResource(_staging.Get(), _rt.Get());
        D3D11_MAPPED_SUBRESOURCE mapped{};
        if (FAILED(_context->Map(_staging.Get(), 0, D3D11_MAP_READ, 0, &mapped))) return false;
        const uint8_t* src = static_cast<const uint8_t*>(mapped.pData);
        for (uint32_t y = 0; y < _h; ++y) {
            const uint8_t* s = src + (size_t)y * mapped.RowPitch;
            uint8_t* d = bgraOut + (size_t)y * _w * 4;
            for (uint32_t x = 0; x < _w; ++x) {
                // D3D 输出是预乘颜色（Normal 混合在 shader 里乘过 alpha）；
                // 共享内存与 PIL 合成都用直 alpha，所以这里逐像素反预乘再换序成 BGRA。
                const uint32_t a = s[3];
                uint8_t r = 0, g = 0, b = 0;
                if (a != 0) {
                    if (a == 255) {
                        r = s[0];
                        g = s[1];
                        b = s[2];
                    } else {
                        const uint32_t half = a / 2;
                        r = (uint8_t)std::min<uint32_t>(255u, ((uint32_t)s[0] * 255u + half) / a);
                        g = (uint8_t)std::min<uint32_t>(255u, ((uint32_t)s[1] * 255u + half) / a);
                        b = (uint8_t)std::min<uint32_t>(255u, ((uint32_t)s[2] * 255u + half) / a);
                    }
                }
                d[0] = b;
                d[1] = g;
                d[2] = r;
                d[3] = (uint8_t)a;
                s += 4;
                d += 4;
            }
        }
        _context->Unmap(_staging.Get(), 0);
        return true;
    }

private:
    ComPtr<ID3D11Device> _device;
    ComPtr<ID3D11DeviceContext> _context;
    ComPtr<ID3D11Texture2D> _rt;
    ComPtr<ID3D11RenderTargetView> _rtv;
    ComPtr<ID3D11Texture2D> _staging;
    D3D_FEATURE_LEVEL _featureLevel = D3D_FEATURE_LEVEL_11_0;
    uint32_t _w = 0;
    uint32_t _h = 0;
};

struct ControlSnapshot {
    uint32_t seq = 0;
    uint32_t motionGen = 0;
    uint32_t flags = 0;
    uint32_t stop = 0;
    std::string motion;
    std::vector<l2d::L2dParamEntry> params;
    std::vector<uint16_t> resets;
};

// Torn-read tolerant snapshot of the host-written control block.
bool ReadControl(const l2d::L2dControlBlock* ctrl, ControlSnapshot& out) {
    const volatile uint32_t* seqp = &ctrl->seq;
    const uint32_t s1 = *seqp;
    if (s1 & 1u) return false;  // host is mid-write
    l2d::L2dControlBlock copy;
    memcpy(&copy, const_cast<const l2d::L2dControlBlock*>(ctrl), sizeof(copy));
    const uint32_t s2 = *seqp;
    if (s2 != s1 || (s2 & 1u)) return false;
    if (copy.magic != l2d::kCtrlMagic || copy.version != l2d::kIpcVersion) return false;

    out.seq = copy.seq;
    out.motionGen = copy.motionGen;
    out.flags = copy.flags;
    out.stop = copy.stop;
    {
        char name[l2d::kMotionNameMax];
        memcpy(name, copy.motion, sizeof(name));
        name[sizeof(name) - 1] = '\0';
        out.motion.assign(name);
    }
    const uint32_t pc = std::min(copy.paramCount, l2d::kMaxParams);
    out.params.assign(copy.params, copy.params + pc);
    const uint32_t rc = std::min(copy.resetCount, l2d::kMaxResets);
    out.resets.assign(copy.resetIndices, copy.resetIndices + rc);
    return true;
}

bool PublishFrame(l2d::L2dFrameHeader* hdr, uint8_t* buffers, uint32_t w, uint32_t h, const uint8_t* bgra,
                  uint32_t seq, uint32_t fpsX10) {
    const uint32_t bi = (hdr->bufferIndex == 0 ? 1u : 0u);
    uint8_t* dst = buffers + (size_t)bi * w * h * 4;
    memcpy(dst, bgra, (size_t)w * h * 4);
    hdr->bufferSeq[bi] = seq;
    hdr->bufferIndex = bi;
    std::atomic_thread_fence(std::memory_order_release);
    hdr->frameSeq = seq;
    hdr->fpsX10 = fpsX10;
    hdr->heartbeatMs = (uint32_t)(GetTickCount() & 0xFFFFFFFFu);
    return true;
}

bool ParentAlive(HANDLE parent) {
    if (!parent) return true;
    return WaitForSingleObject(parent, 0) != WAIT_OBJECT_0;
}

}  // namespace

// ---------------------------------------------------------------------------
// Entry point
// ---------------------------------------------------------------------------

int wmain(int argc, wchar_t** argv) {
    InitExeDir();
    g_tBoot = GetTickCount64();
    Args args;
    if (!ParseArgs(argc, argv, args)) return 2;
    BootLog("args parsed");
    if (!args.logPath.empty()) {
        const std::wstring wlog = Utf8ToWide(args.logPath);
        _wfopen_s(&g_log, wlog.c_str(), L"w");
    }

    CoInitializeEx(nullptr, COINIT_MULTITHREADED);

    const bool snapshotMode = !args.snapshotPath.empty();

    // Single instance (the host kills a stale helper before spawning a new one).
    HANDLE mutex = CreateMutexW(nullptr, TRUE, l2d::kInstanceMutex);
    if (mutex && GetLastError() == ERROR_ALREADY_EXISTS) {
        LogLine("another live2d_helper instance is already running");
        CloseHandle(mutex);
        return 3;
    }

    HANDLE parent = nullptr;
    if (args.parentPid) {
        parent = OpenProcess(SYNCHRONIZE, FALSE, args.parentPid);
    }

    BootLog("mutex + parent");
    Renderer renderer;
    if (!renderer.Init(args.width, args.height)) {
        LogLine("renderer init failed");
        return 1;
    }
    BootLog("renderer init");

    // Shared memory (created before the slow model load so the host can map it
    // immediately and watch `state`).
    SharedMapping frames;
    SharedMapping control;
    const uint32_t headerSize = (uint32_t)((sizeof(l2d::L2dFrameHeader) + 63) & ~63u);
    const size_t frameBytes = (size_t)headerSize + 2ull * args.width * args.height * 4;
    if (!snapshotMode) {
        if (!frames.Create(l2d::kFramesName, frameBytes) ||
            !control.Create(l2d::kControlName, sizeof(l2d::L2dControlBlock))) {
            LogLine("shared memory creation failed");
            return 1;
        }
        auto* hdr = static_cast<l2d::L2dFrameHeader*>(frames.ptr());
        hdr->magic = l2d::kFrameMagic;
        hdr->version = l2d::kIpcVersion;
        hdr->headerSize = headerSize;
        hdr->width = args.width;
        hdr->height = args.height;
        hdr->state = l2d::kStateLoading;
    }

    // Cubism framework.
    HelperAllocator allocator;
    Csm::CubismFramework::Option option;
    option.LogFunction = CubismLog;
    option.LoggingLevel = Csm::CubismFramework::Option::LogLevel_Warning;
    option.LoadFileFunction = CubismLoadFile;
    option.ReleaseBytesFunction = CubismReleaseBytes;
    BootLog("ipc maps");
    Csm::CubismFramework::StartUp(&allocator, &option);
    Csm::CubismFramework::Initialize();
    Csm::Rendering::CubismRenderer_D3D11::SetConstantSettings(1, renderer.device());
    BootLog("framework");

    PetModel model;
    const bool ok = model.Setup(args.model, renderer.device(), renderer.context(), args.width, args.height);
    BootLog("model setup");
    if (!ok) {
        LogLine("model setup failed");
        if (!snapshotMode) {
            static_cast<l2d::L2dFrameHeader*>(frames.ptr())->state = l2d::kStateError;
        }
        return 1;
    }

    if (!args.metaOut.empty()) {
        WriteAllText(args.metaOut, model.MetaJson(args.model, args.width, args.height));
    }

    if (!snapshotMode) {
        static_cast<l2d::L2dFrameHeader*>(frames.ptr())->state = l2d::kStateRunning;
    }

    // Snapshot (smoke test) parameters: "Name=Value,Name2=Value2".
    std::vector<l2d::L2dParamEntry> snapshotParams;
    if (!args.snapshotAdd.empty()) {
        size_t pos = 0;
        while (pos < args.snapshotAdd.size()) {
            size_t comma = args.snapshotAdd.find(',', pos);
            if (comma == std::string::npos) comma = args.snapshotAdd.size();
            const std::string item = args.snapshotAdd.substr(pos, comma - pos);
            const size_t eq = item.find('=');
            if (eq != std::string::npos) {
                const std::string name = item.substr(0, eq);
                const float v = (float)atof(item.substr(eq + 1).c_str());
                const int idx = model.ParamIndex(name.c_str());
                if (idx >= 0) {
                    l2d::L2dParamEntry e{};
                    e.index = (uint16_t)idx;
                    e.value = v;
                    snapshotParams.push_back(e);
                } else {
                    LogLine("snapshot param not found: %s", name.c_str());
                }
            }
            pos = comma + 1;
        }
    }
    bool snapshotMotionStarted = false;

    std::vector<uint8_t> pixels((size_t)args.width * args.height * 4);
    l2d::L2dFrameHeader* hdr = snapshotMode ? nullptr : static_cast<l2d::L2dFrameHeader*>(frames.ptr());
    uint8_t* frameBuffers =
        snapshotMode ? nullptr : static_cast<uint8_t*>(frames.ptr()) + headerSize;
    const auto* ctrl = snapshotMode ? nullptr : static_cast<const l2d::L2dControlBlock*>(control.ptr());

    ControlSnapshot snap;
    std::vector<l2d::L2dParamEntry> params;
    uint32_t lastSeq = 0;
    uint32_t lastMotionGen = 0;
    uint32_t frameSeq = 0;
    int snapshotDone = 0;

    using Clock = std::chrono::steady_clock;
    const auto period = std::chrono::nanoseconds(1000000000LL / std::max(1, args.fps));
    auto last = Clock::now();
    auto next = last;
    auto fpsWindow = last;
    int fpsCount = 0;
    uint32_t fpsX10 = 0;
    float fpsSmooth = 0.0f;
    double totalSec = 0.0;

    bool running = true;
    while (running) {
        // ---- pacing ----
        auto now = Clock::now();
        if (now < next) {
            const auto remain = next - now;
            if (remain > std::chrono::microseconds(1500)) {
                Sleep(1);
            } else {
                std::this_thread::yield();
            }
            continue;
        }
        float dt = std::chrono::duration<float>(now - last).count();
        last = now;
        dt = std::clamp(dt, 0.0005f, 0.1f);
        totalSec += dt;
        next += period;
        if (next < now - std::chrono::milliseconds(100)) next = now + period;  // resync after stalls

        // ---- host controls ----
        if (!snapshotMode) {
            if (ctrl->stop) {
                running = false;
                break;
            }
            ControlSnapshot fresh;
            if (ReadControl(ctrl, fresh) && fresh.seq != lastSeq) {
                lastSeq = fresh.seq;
                if (fresh.motionGen != lastMotionGen) {
                    lastMotionGen = fresh.motionGen;
                    if (!fresh.resets.empty()) model.ResetParams(fresh.resets.data(), (uint32_t)fresh.resets.size());
                    if (fresh.flags & l2d::kFlagStopFirst) model.StopMotions();
                    if (!fresh.motion.empty()) {
                        if (!model.StartMotion(fresh.motion.c_str())) {
                            LogLine("unknown motion group: %s", fresh.motion.c_str());
                        }
                    }
                }
                params = fresh.params;
            }
            if (!ParentAlive(parent)) running = false;
        } else {
            if (!snapshotMotionStarted && !args.snapshotMotion.empty()) {
                if (!model.StartMotion(args.snapshotMotion.c_str())) {
                    LogLine("unknown snapshot motion: %s", args.snapshotMotion.c_str());
                }
                snapshotMotionStarted = true;
            }
            if (++snapshotDone >= args.snapshotFrames) {
                running = false;
            }
        }
        if (!running) break;

        // ---- update + draw + publish ----
        model.UpdateParameters(dt, snapshotMode ? snapshotParams.data() : params.data(),
                               snapshotMode ? (uint32_t)snapshotParams.size() : (uint32_t)params.size());
        if (!renderer.DrawAndReadback(model, args.zoom, args.offX, args.offY, pixels.data())) {
            LogLine("draw/readback failed");
            break;
        }

        if (snapshotMode) {
            continue;
        }

        ++frameSeq;
        PublishFrame(hdr, frameBuffers, args.width, args.height, pixels.data(), frameSeq, fpsX10);
        ++fpsCount;
        const auto fpsNow = Clock::now();
        const float elapsed = std::chrono::duration<float>(fpsNow - fpsWindow).count();
        if (elapsed >= 1.0f) {
            fpsX10 = (uint32_t)(fpsCount * 10.0f / elapsed);
            fpsSmooth = fpsCount / elapsed;
            LogLine("frames %u fps %.1f", frameSeq, fpsSmooth);
            fpsWindow = fpsNow;
            fpsCount = 0;
        }
    }

    if (snapshotMode) {
        if (!args.snapshotPath.empty()) {
            if (SaveBmpOverWhite(args.snapshotPath, pixels.data(), args.width, args.height)) {
                LogLine("snapshot written: %s (%u frames, %.2fs)", args.snapshotPath.c_str(), snapshotDone,
                        totalSec);
            } else {
                LogLine("snapshot write failed: %s", args.snapshotPath.c_str());
            }
        }
    }

    model.Shutdown();
    Csm::CubismFramework::Dispose();
    if (parent) CloseHandle(parent);
    if (mutex) {
        ReleaseMutex(mutex);
        CloseHandle(mutex);
    }
    frames.Close();
    control.Close();
    if (g_log) fclose(g_log);
    return 0;
}
