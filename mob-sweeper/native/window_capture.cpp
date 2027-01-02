#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include <windows.h>
#include <d3d11.h>
#include <d3d11_4.h>
#include <dwmapi.h>
#include <windows.graphics.capture.interop.h>
#include <windows.graphics.directx.direct3d11.interop.h>
#include <winrt/Windows.Foundation.h>
#include <winrt/Windows.Graphics.Capture.h>
#include <winrt/Windows.Graphics.DirectX.Direct3D11.h>
#include <algorithm>
#include <atomic>
#include <cstdint>
#include <cstring>
#include <fcntl.h>
#include <iostream>
#include <io.h>
#include <memory>
#include <stdexcept>
#include <string>
#include <vector>

using namespace winrt;
using namespace winrt::Windows::Graphics::Capture;
using namespace winrt::Windows::Graphics::DirectX;
using namespace winrt::Windows::Graphics::DirectX::Direct3D11;

namespace {
constexpr int max_samples = 20;
constexpr int timeout_ms = 10000;
constexpr int64_t max_frame_age = 2500000;  // 250 ms in QPC-aligned 100 ns units.

int64_t qpc_100ns() {
    static const auto frequency = [] {
        LARGE_INTEGER value{};
        QueryPerformanceFrequency(&value);
        return value.QuadPart;
    }();
    LARGE_INTEGER now{};
    QueryPerformanceCounter(&now);
    return (now.QuadPart / frequency) * 10000000 + (now.QuadPart % frequency) * 10000000 / frequency;
}

uint64_t number(const wchar_t* value, uint64_t maximum) {
    std::wstring text(value);
    if (text.empty() || text.find_first_not_of(L"0123456789") != std::wstring::npos) {
        throw std::runtime_error("expected an unsigned decimal argument");
    }
    auto parsed = std::stoull(text);
    if (parsed > maximum) {
        throw std::runtime_error("capture argument out of range");
    }
    return parsed;
}

bool cloaked(HWND window) {
    DWORD state = 0;
    return SUCCEEDED(DwmGetWindowAttribute(window, DWMWA_CLOAKED, &state, sizeof(state))) && state != 0;
}

struct WindowState {
    bool background;
    bool possible_occlusion;
};

struct WindowPin {
    HWND window;
    DWORD process_id;
    handle process;

    WindowPin(HWND hwnd, DWORD pid, const wchar_t* expected_image)
        : window(hwnd), process_id(pid),
          process(OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, FALSE, pid)) {
        if (!process) {
            throw std::runtime_error("could not open the pinned process for identity checks");
        }
        std::wstring path(32768, L'\0');
        DWORD chars = static_cast<DWORD>(path.size());
        if (!QueryFullProcessImageNameW(process.get(), 0, path.data(), &chars)
                || CompareStringOrdinal(path.data(), chars, expected_image, -1, TRUE) != CSTR_EQUAL) {
            throw std::runtime_error("pinned process executable does not match");
        }
        state();
    }

    WindowState state() const {
        DWORD actual_pid = 0;
        if (WaitForSingleObject(process.get(), 0) != WAIT_TIMEOUT
                || !IsWindow(window) || GetAncestor(window, GA_ROOT) != window
                || !GetWindowThreadProcessId(window, &actual_pid) || actual_pid != process_id) {
            throw std::runtime_error("pinned window was closed or no longer belongs to the pinned process");
        }
        if (IsIconic(window)) {
            throw std::runtime_error("pinned window is minimized");
        }
        if (!IsWindowVisible(window) || cloaked(window)) {
            throw std::runtime_error("pinned window is hidden or cloaked");
        }
        const bool background = GetAncestor(GetForegroundWindow(), GA_ROOT) != window;
        RECT target{};
        if (!GetWindowRect(window, &target)) {
            throw std::runtime_error("pinned window bounds could not be read");
        }
        int checked = 0;
        for (HWND above = GetWindow(window, GW_HWNDPREV); above && checked < 512;
             above = GetWindow(above, GW_HWNDPREV), ++checked) {
            RECT bounds{}, intersection{};
            if (IsWindowVisible(above) && !IsIconic(above) && !cloaked(above)
                    && GetWindowRect(above, &bounds) && IntersectRect(&intersection, &target, &bounds)) {
                return {background, true};  // Z-order and rectangles cannot prove pixel occlusion.
            }
        }
        return {background, checked == 512};
    }
};

struct Sample {
    int64_t rendered;
    int64_t acquired;
    int64_t copied;
    int64_t verified;
    WindowState state;
};

void emit(const std::vector<Sample>& samples, const std::vector<uint8_t>& first,
          const std::vector<uint8_t>& last, WindowState initial, WindowState final, int stale) {
    _setmode(_fileno(stdout), _O_BINARY);
    std::cout << "{\"protocol\":1,\"frame_bytes\":" << first.size()
              << ",\"initial_background\":" << (initial.background ? "true" : "false")
              << ",\"final_background\":" << (final.background ? "true" : "false")
              << ",\"stale_rejections\":" << stale << ",\"samples\":[";
    for (size_t index = 0; index < samples.size(); ++index) {
        const auto& sample = samples[index];
        std::cout << (index ? "," : "") << "[" << sample.rendered << "," << sample.acquired << ","
                  << sample.copied << "," << sample.verified << "," << (sample.state.background ? "true" : "false")
                  << "," << (sample.state.possible_occlusion ? "true" : "false") << "]";
    }
    std::cout << "]}\n";
    std::cout.write(reinterpret_cast<const char*>(first.data()), first.size());
    std::cout.write(reinterpret_cast<const char*>(last.data()), last.size());
    if (!std::cout) {
        throw std::runtime_error("could not return the captured viewport");
    }
}

void capture(const WindowPin& pin, int expected_width, int expected_height, D3D11_BOX viewport,
             int64_t minimum_render, int limit) {
    if (!GraphicsCaptureSession::IsSupported()) {
        throw std::runtime_error("Windows Graphics Capture is unavailable");
    }
    const auto initial = pin.state();
    auto interop = get_activation_factory<GraphicsCaptureItem, IGraphicsCaptureItemInterop>();
    GraphicsCaptureItem item{nullptr};
    check_hresult(interop->CreateForWindow(pin.window, guid_of<GraphicsCaptureItem>(), put_abi(item)));
    auto content = item.Size();
    if (content.Width != expected_width || content.Height != expected_height) {
        throw std::runtime_error("capture item size " + std::to_string(content.Width) + "x"
                                 + std::to_string(content.Height) + " differs from the pinned window size");
    }
    auto closed = std::make_shared<std::atomic<bool>>(false);
    auto closed_event = item.Closed(auto_revoke, [closed](auto&&, auto&&) { *closed = true; });

    com_ptr<ID3D11Device> device;
    com_ptr<ID3D11DeviceContext> context;
    check_hresult(D3D11CreateDevice(nullptr, D3D_DRIVER_TYPE_HARDWARE, nullptr,
                                  D3D11_CREATE_DEVICE_BGRA_SUPPORT, nullptr, 0, D3D11_SDK_VERSION,
                                  device.put(), nullptr, context.put()));
    device.as<ID3D11Multithread>()->SetMultithreadProtected(TRUE);
    com_ptr<IInspectable> graphics;
    check_hresult(CreateDirect3D11DeviceFromDXGIDevice(device.as<IDXGIDevice>().get(), graphics.put()));
    auto pool = Direct3D11CaptureFramePool::CreateFreeThreaded(graphics.as<IDirect3DDevice>(),
                    DirectXPixelFormat::B8G8R8A8UIntNormalized, 2, content);
    auto session = pool.CreateCaptureSession(item);
    session.IsCursorCaptureEnabled(false);
    // Retain the system capture indicator and capture only the pinned window.
    auto event = std::make_shared<handle>(CreateEventW(nullptr, FALSE, FALSE, nullptr));
    if (!*event) {
        throw_last_error();
    }
    auto arrived = pool.FrameArrived(auto_revoke, [event](auto&&, auto&&) { SetEvent(event->get()); });

    D3D11_TEXTURE2D_DESC description{};
    description.Width = viewport.right - viewport.left;
    description.Height = viewport.bottom - viewport.top;
    description.MipLevels = description.ArraySize = description.SampleDesc.Count = 1;
    description.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
    description.Usage = D3D11_USAGE_STAGING;
    description.CPUAccessFlags = D3D11_CPU_ACCESS_READ;
    com_ptr<ID3D11Texture2D> staging;
    check_hresult(device->CreateTexture2D(&description, nullptr, staging.put()));
    const size_t row_bytes = static_cast<size_t>(description.Width) * 4;
    std::vector<uint8_t> first, latest(row_bytes * description.Height);
    std::vector<Sample> samples;
    int stale = 0;
    int64_t previous = std::max(minimum_render, qpc_100ns());
    int64_t deadline = previous + timeout_ms * 10000LL;
    session.StartCapture();
    while (samples.size() < static_cast<size_t>(limit) && qpc_100ns() < deadline) {
        const auto state = pin.state();
        if (*closed) {
            throw std::runtime_error("pinned capture item closed");
        }
        auto wait = WaitForSingleObject(event->get(), 100);
        if (wait == WAIT_TIMEOUT) {
            continue;
        }
        if (wait != WAIT_OBJECT_0) {
            throw_last_error();
        }
        auto frame = pool.TryGetNextFrame();
        if (auto newer = pool.TryGetNextFrame()) {
            frame = newer;
        }
        if (!frame) {
            continue;
        }
        if (auto size = frame.ContentSize(); size.Width != expected_width || size.Height != expected_height) {
            throw std::runtime_error("window resized during capture");
        }
        const int64_t acquired = qpc_100ns();
        const int64_t rendered = frame.SystemRelativeTime().count();
        if (rendered <= previous || rendered > acquired || acquired - rendered > max_frame_age) {
            ++stale;
            continue;
        }
        auto access = frame.Surface().as<::Windows::Graphics::DirectX::Direct3D11::IDirect3DDxgiInterfaceAccess>();
        com_ptr<ID3D11Texture2D> texture;
        check_hresult(access->GetInterface(__uuidof(ID3D11Texture2D), texture.put_void()));
        D3D11_TEXTURE2D_DESC source{};
        texture->GetDesc(&source);
        if (source.Width != static_cast<UINT>(expected_width)
                || source.Height != static_cast<UINT>(expected_height)
                || source.Format != description.Format) {
            throw std::runtime_error("captured GPU texture does not match the pinned geometry");
        }
        context->CopySubresourceRegion(staging.get(), 0, 0, 0, 0, texture.get(), 0, &viewport);
        D3D11_MAPPED_SUBRESOURCE mapped{};
        check_hresult(context->Map(staging.get(), 0, D3D11_MAP_READ, 0, &mapped));
        if (mapped.RowPitch < row_bytes) {
            context->Unmap(staging.get(), 0);
            throw std::runtime_error("capture row pitch is smaller than the pinned viewport");
        }
        const auto* pixels = static_cast<const uint8_t*>(mapped.pData);
        for (size_t row = 0; row < description.Height; ++row) {
            std::memcpy(latest.data() + row * row_bytes, pixels + row * mapped.RowPitch, row_bytes);
        }
        context->Unmap(staging.get(), 0);
        const auto copied = qpc_100ns();
        const auto after = pin.state();
        const auto verified = qpc_100ns();
        if (verified - rendered > max_frame_age) {
            ++stale;
            continue;
        }
        samples.push_back({rendered, acquired, copied, verified,
                           {state.background && after.background, state.possible_occlusion || after.possible_occlusion}});
        previous = rendered;
        if (first.empty()) {
            first = latest;
        }
    }
    const auto final = pin.state();
    arrived.revoke();
    session.Close();
    pool.Close();
    if (samples.size() < 2 || *closed) {
        throw std::runtime_error("capture did not supply two fresh frames within the read-only budget");
    }
    emit(samples, first, latest, initial, final, stale);
}
}  // namespace

int wmain(int argc, wchar_t** argv) {
    if (argc == 2 && std::wstring(argv[1]) == L"--self-test") {
        const auto now = qpc_100ns();
        emit({{now - 50, now - 35, now - 27, now - 26, {true, false}},
              {now - 25, now - 10, now - 1, now, {true, true}}},
             {7, 17, 27, 255, 38, 48, 58, 255}, {9, 19, 29, 255, 39, 49, 59, 255},
             {true, false}, {true, true}, 1);
        return 0;
    }
    if (argc == 2 && std::wstring(argv[1]) == L"--capabilities") {
        try {
            init_apartment(apartment_type::multi_threaded);
            const bool supported = GraphicsCaptureSession::IsSupported();
            const auto interop = get_activation_factory<GraphicsCaptureItem, IGraphicsCaptureItemInterop>();
            std::cout << "{\"graphics_capture_supported\":" << (supported ? "true" : "false")
                      << ",\"hwnd_interop_available\":" << (interop ? "true" : "false") << "}\n";
            return supported && interop ? 0 : 1;
        } catch (const hresult_error& error) {
            std::cerr << to_string(error.message()) << '\n';
            return 1;
        }
    }
    if (argc != 12) {
        std::cerr << "expected HWND PID image window-width window-height x y width height min-QPC samples\n";
        return 2;
    }
    try {
        init_apartment(apartment_type::multi_threaded);
        SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
        const auto hwnd = reinterpret_cast<HWND>(number(argv[1], UINTPTR_MAX));
        const auto pid = static_cast<DWORD>(number(argv[2], UINT32_MAX));
        const auto width = static_cast<int>(number(argv[4], 8192));
        const auto height = static_cast<int>(number(argv[5], 8192));
        const auto x = static_cast<UINT>(number(argv[6], width));
        const auto y = static_cast<UINT>(number(argv[7], height));
        const auto crop_width = static_cast<UINT>(number(argv[8], 3840));
        const auto crop_height = static_cast<UINT>(number(argv[9], 2160));
        const auto lower_bound = static_cast<int64_t>(number(argv[10], INT64_MAX));
        const auto samples = static_cast<int>(number(argv[11], max_samples));
        if (!hwnd || !pid || !crop_width || !crop_height || samples < 2
                || x + crop_width > static_cast<UINT>(width) || y + crop_height > static_cast<UINT>(height)
                || lower_bound <= 0 || lower_bound > qpc_100ns()) {
            throw std::runtime_error("invalid window, viewport, sample count or clock boundary");
        }
        capture(WindowPin(hwnd, pid, argv[3]), width, height, {x, y, 0, x + crop_width, y + crop_height, 1},
                lower_bound, samples);
        return 0;
    } catch (const hresult_error& error) {
        std::cerr << to_string(error.message()) << '\n';
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
    }
    return 1;
}
