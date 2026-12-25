# MiniSkydive for Windows 10/11 (x64)

MiniSkydive runs natively on Windows 10 & Windows 11 (x64) with a lightweight native floating companion bar, a click-through full-screen ink & caption overlay (`WS_EX_LAYERED | WS_EX_TRANSPARENT`), Per-Monitor DPI Awareness v2, Win32 `SendInput` Unicode/CJK injection, and built-in local `SenseVoice-Small int8` streaming speech recognition.

## Option 1 · Standalone Installer (`.exe`)

1. Download **`MiniSkydive-Windows-x64-Setup.exe`** (or portable **`MiniSkydive-Windows-x64.zip`**) from GitHub Releases.
2. Double-click **`MiniSkydive-Windows-x64-Setup.exe`**:
   - Extracts to `%LOCALAPPDATA%\Programs\MiniSkydive` and creates a **MiniSkydive** shortcut on your Desktop & Start Menu.
   - Automatically bootstraps an isolated Python 3.12 runtime on first launch (even if Python is not installed) and pre-bundles `silero_vad.onnx`.
   - Launches the windowless native `MiniSkydive.exe` GUI floating bar.
3. Click **`⚙`** on the bottom Floating Bar to configure your OpenAI-compatible **Vision LLM Base URL, Model, and API Key** (speech recognition runs locally out of the box via `SenseVoice-Small int8`).
4. Speak or type commands — press **`Esc`** anytime to interrupt, or **`Esc × 2`** to pause 7×24 listening.

## Option 2 · Run from Source on Windows

```bat
git clone https://github.com/MiG-NJU/MiniSkydive.git
cd MiniSkydive
windows\install_windows.bat
windows\start_windows.bat
```
