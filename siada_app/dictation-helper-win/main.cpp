#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <fcntl.h>
#include <io.h>

#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <cwchar>
#include <iostream>
#include <iterator>
#include <optional>
#include <string>
#include <thread>
#include <vector>

namespace {

void emitLine(const char* line) {
    std::printf("%s\n", line);
    std::fflush(stdout);
}

std::wstring utf8ToWide(const std::string& utf8) {
    if (utf8.empty()) return {};
    int needed = MultiByteToWideChar(CP_UTF8, 0, utf8.data(), static_cast<int>(utf8.size()), nullptr, 0);
    if (needed <= 0) return {};
    std::wstring wide(static_cast<size_t>(needed), L'\0');
    MultiByteToWideChar(CP_UTF8, 0, utf8.data(), static_cast<int>(utf8.size()), wide.data(), needed);
    return wide;
}

class MessageWindow {
public:
    MessageWindow() {
        hwnd_ = CreateWindowExW(0, L"STATIC", L"", 0, 0, 0, 0, 0, HWND_MESSAGE, nullptr, nullptr, nullptr);
    }
    ~MessageWindow() {
        if (hwnd_) DestroyWindow(hwnd_);
    }
    MessageWindow(const MessageWindow&) = delete;
    MessageWindow& operator=(const MessageWindow&) = delete;
    HWND handle() const { return hwnd_; }
private:
    HWND hwnd_ = nullptr;
};

class ClipboardGuard {
public:
    explicit ClipboardGuard(HWND owner, int attempts = 15, int sleepMs = 15) {
        for (int i = 0; i < attempts; ++i) {
            if (OpenClipboard(owner)) {
                open_ = true;
                return;
            }
            std::this_thread::sleep_for(std::chrono::milliseconds(sleepMs));
        }
    }
    ~ClipboardGuard() {
        if (open_) CloseClipboard();
    }
    ClipboardGuard(const ClipboardGuard&) = delete;
    ClipboardGuard& operator=(const ClipboardGuard&) = delete;
    bool isOpen() const { return open_; }
private:
    bool open_ = false;
};

class GlobalLockGuard {
public:
    explicit GlobalLockGuard(HGLOBAL mem) : mem_(mem), ptr_(mem ? GlobalLock(mem) : nullptr) {}
    ~GlobalLockGuard() {
        if (ptr_) GlobalUnlock(mem_);
    }
    GlobalLockGuard(const GlobalLockGuard&) = delete;
    GlobalLockGuard& operator=(const GlobalLockGuard&) = delete;
    void* get() const { return ptr_; }
private:
    HGLOBAL mem_;
    void* ptr_;
};

struct ClipboardFormatBlob {
    UINT format = 0;
    std::vector<uint8_t> bytes;
};

bool isTransientFormat(UINT fmt) {
    static const UINT excludeMonitor = RegisterClipboardFormatW(L"ExcludeClipboardContentFromMonitorProcessing");
    static const UINT canIncludeHistory = RegisterClipboardFormatW(L"CanIncludeInClipboardHistory");
    static const UINT canUploadCloud = RegisterClipboardFormatW(L"CanUploadToCloudClipboard");
    return fmt == excludeMonitor || fmt == canIncludeHistory || fmt == canUploadCloud;
}

std::vector<ClipboardFormatBlob> snapshotClipboard() {
    constexpr size_t kMaxFormatBytes = 32 * 1024 * 1024;
    std::vector<ClipboardFormatBlob> saved;
    UINT fmt = 0;
    while ((fmt = EnumClipboardFormats(fmt)) != 0) {
        if (isTransientFormat(fmt)) continue;
        // Skip non-HGLOBAL clipboard formats (GDI objects, display/private formats).
        if (fmt == CF_BITMAP || fmt == CF_PALETTE || fmt == CF_METAFILEPICT || fmt == CF_ENHMETAFILE ||
            fmt == CF_OWNERDISPLAY || fmt == CF_DSPBITMAP || fmt == CF_DSPMETAFILEPICT || fmt == CF_DSPENHMETAFILE ||
            (fmt >= CF_GDIOBJFIRST && fmt <= CF_GDIOBJLAST) ||
            (fmt >= CF_PRIVATEFIRST && fmt <= CF_PRIVATELAST)) {
            continue;
        }
        HANDLE handle = GetClipboardData(fmt);
        if (!handle) continue;
        SIZE_T size = GlobalSize(handle);
        if (size == 0 || size > kMaxFormatBytes) continue;
        GlobalLockGuard lock(static_cast<HGLOBAL>(handle));
        if (!lock.get()) continue;
        ClipboardFormatBlob blob;
        blob.format = fmt;
        blob.bytes.resize(size);
        std::memcpy(blob.bytes.data(), lock.get(), size);
        saved.push_back(std::move(blob));
    }
    return saved;
}

bool setClipboardBlob(UINT format, const void* data, size_t size) {
    HGLOBAL mem = GlobalAlloc(GMEM_MOVEABLE, size);
    if (!mem) return false;
    {
        GlobalLockGuard lock(mem);
        if (!lock.get()) {
            GlobalFree(mem);
            return false;
        }
        if (size > 0) std::memcpy(lock.get(), data, size);
    }
    if (!SetClipboardData(format, mem)) {
        GlobalFree(mem);
        return false;
    }
    return true;
}

void restoreClipboard(const std::vector<ClipboardFormatBlob>& snapshot) {
    if (!EmptyClipboard()) return;
    for (const auto& blob : snapshot) {
        (void)setClipboardBlob(blob.format, blob.bytes.data(), blob.bytes.size());
    }
}

bool writeTransientClipboardText(const std::wstring& text) {
    if (!EmptyClipboard()) return false;
    const size_t bytes = (text.size() + 1) * sizeof(wchar_t);
    if (!setClipboardBlob(CF_UNICODETEXT, text.c_str(), bytes)) return false;

    static const UINT excludeMonitor = RegisterClipboardFormatW(L"ExcludeClipboardContentFromMonitorProcessing");
    static const UINT canIncludeHistory = RegisterClipboardFormatW(L"CanIncludeInClipboardHistory");
    static const UINT canUploadCloud = RegisterClipboardFormatW(L"CanUploadToCloudClipboard");
    const DWORD zero = 0;
    if (excludeMonitor) (void)setClipboardBlob(excludeMonitor, &zero, sizeof(zero));
    if (canIncludeHistory) (void)setClipboardBlob(canIncludeHistory, &zero, sizeof(zero));
    if (canUploadCloud) (void)setClipboardBlob(canUploadCloud, &zero, sizeof(zero));
    return true;
}

struct TargetFocus {
    HWND foreground = nullptr;
    HWND focus = nullptr;
    DWORD threadId = 0;
    DWORD processId = 0;
};

bool isShellDesktopClass(HWND hwnd) {
    if (!hwnd) return true;
    wchar_t cls[64] = {};
    if (GetClassNameW(hwnd, cls, 64) <= 0) return false;
    return wcscmp(cls, L"Progman") == 0 ||
           wcscmp(cls, L"WorkerW") == 0 ||
           wcscmp(cls, L"Shell_TrayWnd") == 0 ||
           wcscmp(cls, L"Shell_SecondaryTrayWnd") == 0;
}

std::optional<TargetFocus> detectTargetFocus(DWORD ownerPid) {
    HWND fg = GetForegroundWindow();
    if (!fg || !IsWindowVisible(fg) || isShellDesktopClass(fg)) return std::nullopt;
    DWORD pid = 0;
    DWORD tid = GetWindowThreadProcessId(fg, &pid);
    if (!tid || pid == GetCurrentProcessId() || (ownerPid != 0 && pid == ownerPid)) return std::nullopt;

    GUITHREADINFO gti = {};
    gti.cbSize = sizeof(GUITHREADINFO);
    if (!GetGUIThreadInfo(tid, &gti)) return std::nullopt;
    if (!gti.hwndFocus && !gti.hwndCaret) return std::nullopt;
    if (gti.hwndFocus && isShellDesktopClass(gti.hwndFocus)) return std::nullopt;
    return TargetFocus{fg, gti.hwndFocus ? gti.hwndFocus : gti.hwndCaret, tid, pid};
}

bool isSameTargetFocus(const TargetFocus& expected) {
    HWND fg = GetForegroundWindow();
    if (!fg || fg != expected.foreground) return false;
    DWORD pid = 0;
    DWORD tid = GetWindowThreadProcessId(fg, &pid);
    if (tid != expected.threadId || pid != expected.processId) return false;
    GUITHREADINFO gti = {};
    gti.cbSize = sizeof(GUITHREADINFO);
    if (!GetGUIThreadInfo(tid, &gti)) return false;
    HWND currentFocus = gti.hwndFocus ? gti.hwndFocus : gti.hwndCaret;
    return currentFocus != nullptr && currentFocus == expected.focus;
}

void waitModifiersReleased(int maxWaitMs = 150) {
    const int kMods[] = {VK_CONTROL, VK_MENU, VK_SHIFT, VK_LWIN, VK_RWIN};
    int waited = 0;
    while (waited < maxWaitMs) {
        bool anyHeld = false;
        for (int vk : kMods) {
            if ((GetAsyncKeyState(vk) & 0x8000) != 0) {
                anyHeld = true;
                break;
            }
        }
        if (!anyHeld) return;
        std::this_thread::sleep_for(std::chrono::milliseconds(10));
        waited += 10;
    }
}

bool sendInputsBatched(const std::vector<INPUT>& inputs, size_t maxBatch = 48, int pauseMs = 2) {
    size_t offset = 0;
    while (offset < inputs.size()) {
        size_t count = inputs.size() - offset;
        if (count > maxBatch) count = maxBatch;
        UINT sent = SendInput(static_cast<UINT>(count), const_cast<INPUT*>(inputs.data() + offset), sizeof(INPUT));
        if (sent != static_cast<UINT>(count)) return false;
        offset += count;
        if (offset < inputs.size() && pauseMs > 0) {
            std::this_thread::sleep_for(std::chrono::milliseconds(pauseMs));
        }
    }
    return true;
}

bool sendCtrlV() {
    waitModifiersReleased(150);
    INPUT inputs[4] = {};
    inputs[0].type = INPUT_KEYBOARD;
    inputs[0].ki.wVk = VK_CONTROL;

    inputs[1].type = INPUT_KEYBOARD;
    inputs[1].ki.wVk = 'V';

    inputs[2].type = INPUT_KEYBOARD;
    inputs[2].ki.wVk = 'V';
    inputs[2].ki.dwFlags = KEYEVENTF_KEYUP;

    inputs[3].type = INPUT_KEYBOARD;
    inputs[3].ki.wVk = VK_CONTROL;
    inputs[3].ki.dwFlags = KEYEVENTF_KEYUP;

    return SendInput(4, inputs, sizeof(INPUT)) == 4;
}

bool sendBackspaces(int count) {
    if (count <= 0) return true;
    std::vector<INPUT> inputs;
    inputs.reserve(static_cast<size_t>(count) * 2);
    for (int i = 0; i < count; ++i) {
        INPUT down = {};
        down.type = INPUT_KEYBOARD;
        down.ki.wVk = VK_BACK;
        inputs.push_back(down);

        INPUT up = {};
        up.type = INPUT_KEYBOARD;
        up.ki.wVk = VK_BACK;
        up.ki.dwFlags = KEYEVENTF_KEYUP;
        inputs.push_back(up);
    }
    return sendInputsBatched(inputs);
}

bool sendUnicodeText(const std::wstring& wide) {
    if (wide.empty()) return true;
    std::vector<INPUT> inputs;
    inputs.reserve(wide.size() * 2);
    for (wchar_t ch : wide) {
        if (ch == L'\r') continue;
        if (ch == L'\n') {
            INPUT down = {};
            down.type = INPUT_KEYBOARD;
            down.ki.wVk = VK_RETURN;
            inputs.push_back(down);
            INPUT up = {};
            up.type = INPUT_KEYBOARD;
            up.ki.wVk = VK_RETURN;
            up.ki.dwFlags = KEYEVENTF_KEYUP;
            inputs.push_back(up);
            continue;
        }
        INPUT down = {};
        down.type = INPUT_KEYBOARD;
        down.ki.wScan = static_cast<WORD>(ch);
        down.ki.dwFlags = KEYEVENTF_UNICODE;
        inputs.push_back(down);

        INPUT up = {};
        up.type = INPUT_KEYBOARD;
        up.ki.wScan = static_cast<WORD>(ch);
        up.ki.dwFlags = KEYEVENTF_UNICODE | KEYEVENTF_KEYUP;
        inputs.push_back(up);
    }
    if (inputs.empty()) return true;
    return sendInputsBatched(inputs);
}

struct JsonParser {
    const std::string& src;
    size_t pos = 0;

    void skipWs() {
        while (pos < src.size() && (src[pos] == ' ' || src[pos] == '\t' || src[pos] == '\r' || src[pos] == '\n')) {
            ++pos;
        }
    }

    static void appendUtf8(std::string& out, uint32_t cp) {
        if (cp <= 0x7F) {
            out.push_back(static_cast<char>(cp));
        } else if (cp <= 0x7FF) {
            out.push_back(static_cast<char>(0xC0 | ((cp >> 6) & 0x1F)));
            out.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
        } else if (cp <= 0xFFFF) {
            out.push_back(static_cast<char>(0xE0 | ((cp >> 12) & 0x0F)));
            out.push_back(static_cast<char>(0x80 | ((cp >> 6) & 0x3F)));
            out.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
        } else if (cp <= 0x10FFFF) {
            out.push_back(static_cast<char>(0xF0 | ((cp >> 18) & 0x07)));
            out.push_back(static_cast<char>(0x80 | ((cp >> 12) & 0x3F)));
            out.push_back(static_cast<char>(0x80 | ((cp >> 6) & 0x3F)));
            out.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
        }
    }

    std::optional<uint32_t> parseHex4() {
        if (pos + 4 > src.size()) return std::nullopt;
        uint32_t val = 0;
        for (int i = 0; i < 4; ++i) {
            char c = src[pos++];
            val <<= 4;
            if (c >= '0' && c <= '9') val |= static_cast<uint32_t>(c - '0');
            else if (c >= 'a' && c <= 'f') val |= static_cast<uint32_t>(c - 'a' + 10);
            else if (c >= 'A' && c <= 'F') val |= static_cast<uint32_t>(c - 'A' + 10);
            else return std::nullopt;
        }
        return val;
    }

    std::optional<std::string> parseString() {
        skipWs();
        if (pos >= src.size() || src[pos] != '"') return std::nullopt;
        ++pos;
        std::string out;
        while (pos < src.size()) {
            char c = src[pos++];
            if (c == '"') return out;
            if (c != '\\') {
                out.push_back(c);
                continue;
            }
            if (pos >= src.size()) return std::nullopt;
            char esc = src[pos++];
            switch (esc) {
                case '"': out.push_back('"'); break;
                case '\\': out.push_back('\\'); break;
                case '/': out.push_back('/'); break;
                case 'b': out.push_back('\b'); break;
                case 'f': out.push_back('\f'); break;
                case 'n': out.push_back('\n'); break;
                case 'r': out.push_back('\r'); break;
                case 't': out.push_back('\t'); break;
                case 'u': {
                    auto u1 = parseHex4();
                    if (!u1) return std::nullopt;
                    uint32_t cp = *u1;
                    if (cp >= 0xD800 && cp <= 0xDBFF && pos + 6 <= src.size() && src[pos] == '\\' && src[pos + 1] == 'u') {
                        pos += 2;
                        auto u2 = parseHex4();
                        if (!u2 || *u2 < 0xDC00 || *u2 > 0xDFFF) return std::nullopt;
                        cp = 0x10000 + (((cp - 0xD800) << 10) | (*u2 - 0xDC00));
                    }
                    appendUtf8(out, cp);
                    break;
                }
                default: return std::nullopt;
            }
        }
        return std::nullopt;
    }

    std::optional<int> parseInt() {
        skipWs();
        if (pos >= src.size()) return std::nullopt;
        int sign = 1;
        if (src[pos] == '-') { sign = -1; ++pos; }
        if (pos >= src.size() || src[pos] < '0' || src[pos] > '9') return std::nullopt;
        int val = 0;
        while (pos < src.size() && src[pos] >= '0' && src[pos] <= '9') {
            val = val * 10 + (src[pos++] - '0');
        }
        return sign * val;
    }

    void skipValue() {
        skipWs();
        if (pos >= src.size()) return;
        if (src[pos] == '"') { (void)parseString(); return; }
        if (src[pos] == '{' || src[pos] == '[') {
            char open = src[pos++], close = open == '{' ? '}' : ']';
            int depth = 1;
            while (pos < src.size() && depth > 0) {
                if (src[pos] == '"') { (void)parseString(); continue; }
                if (src[pos] == open) ++depth;
                else if (src[pos] == close) --depth;
                ++pos;
            }
            return;
        }
        while (pos < src.size() && src[pos] != ',' && src[pos] != '}' && src[pos] != ']') ++pos;
    }
};

struct TypeOp {
    int deleteCount = 0;
    std::string insertText;
};

std::optional<TypeOp> parseTypeStreamLine(const std::string& line) {
    JsonParser p{line, 0};
    p.skipWs();
    if (p.pos >= line.size()) return std::nullopt;
    if (line[p.pos] == '"') {
        auto s = p.parseString();
        if (!s) return std::nullopt;
        return TypeOp{0, std::move(*s)};
    }
    if (line[p.pos] != '{') return std::nullopt;
    ++p.pos;
    TypeOp op;
    while (p.pos < line.size()) {
        p.skipWs();
        if (p.pos < line.size() && line[p.pos] == '}') {
            ++p.pos;
            return op;
        }
        auto key = p.parseString();
        if (!key) return std::nullopt;
        p.skipWs();
        if (p.pos >= line.size() || line[p.pos] != ':') return std::nullopt;
        ++p.pos;
        if (*key == "delete") {
            auto n = p.parseInt();
            if (!n) return std::nullopt;
            op.deleteCount = *n > 0 ? *n : 0;
        } else if (*key == "insert") {
            auto s = p.parseString();
            if (!s) return std::nullopt;
            op.insertText = std::move(*s);
        } else {
            p.skipValue();
        }
        p.skipWs();
        if (p.pos < line.size() && line[p.pos] == ',') ++p.pos;
    }
    return std::nullopt;
}

int runPaste(DWORD ownerPid) {
    std::string utf8((std::istreambuf_iterator<char>(std::cin)), std::istreambuf_iterator<char>());
    if (utf8.empty()) {
        emitLine("unavailable");
        return 0;
    }
    auto target = detectTargetFocus(ownerPid);
    if (!target) {
        emitLine("no-cursor");
        return 0;
    }
    std::wstring wide = utf8ToWide(utf8);
    if (wide.empty()) {
        emitLine("unavailable");
        return 0;
    }

    MessageWindow owner;
    if (!owner.handle()) {
        emitLine("unavailable");
        return 0;
    }
    std::vector<ClipboardFormatBlob> previous;
    DWORD writtenSeq = 0;
    {
        ClipboardGuard clip(owner.handle());
        if (!clip.isOpen()) {
            emitLine("unavailable");
            return 0;
        }
        previous = snapshotClipboard();
        if (!writeTransientClipboardText(wide)) {
            restoreClipboard(previous);
            emitLine("unavailable");
            return 0;
        }
        writtenSeq = GetClipboardSequenceNumber();
    }

    emitLine("committing");
    bool pasted = sendCtrlV();
    std::this_thread::sleep_for(std::chrono::milliseconds(280));
    if (GetClipboardSequenceNumber() == writtenSeq) {
        ClipboardGuard clip(owner.handle());
        if (clip.isOpen()) {
            restoreClipboard(previous);
        }
    }
    emitLine(pasted ? "sent" : "unavailable");
    return 0;
}

int runTypeStream(DWORD ownerPid) {
    auto target = detectTargetFocus(ownerPid);
    if (!target) {
        emitLine("no-cursor");
        return 0;
    }
    waitModifiersReleased(150);
    emitLine("ready");
    std::string line;
    while (std::getline(std::cin, line)) {
        if (!line.empty() && line.back() == '\r') line.pop_back();
        if (line.empty()) continue;
        auto op = parseTypeStreamLine(line);
        if (!op) continue;
        if (!isSameTargetFocus(*target)) {
            emitLine("no-cursor");
            return 0;
        }
        if (op->deleteCount > 0 && !sendBackspaces(op->deleteCount)) {
            emitLine("unavailable");
            return 0;
        }
        if (!op->insertText.empty() && !sendUnicodeText(utf8ToWide(op->insertText))) {
            emitLine("unavailable");
            return 0;
        }
    }
    emitLine("done");
    return 0;
}

}  // namespace

int main(int argc, char** argv) {
    _setmode(_fileno(stdin), _O_BINARY);
    _setmode(_fileno(stdout), _O_BINARY);
    if (argc < 2) {
        emitLine("unavailable");
        return 1;
    }
    std::string cmd = argv[1];
    DWORD ownerPid = 0;
    for (int i = 2; i + 1 < argc; ++i) {
        if (std::strcmp(argv[i], "--owner-pid") == 0) {
            unsigned long parsed = std::strtoul(argv[i + 1], nullptr, 10);
            ownerPid = static_cast<DWORD>(parsed);
            ++i;
        }
    }
    if (cmd == "paste") return runPaste(ownerPid);
    if (cmd == "type-stream") return runTypeStream(ownerPid);
    emitLine("unavailable");
    return 1;
}
