# MiniSkydive for Linux (x86_64) — `v0.1.1-preview`

MiniSkydive runs natively on Linux (`x86_64` — Ubuntu, Debian, Fedora, Arch, X11 / Wayland / Xvfb) with a lightweight native floating companion bar, compositor-independent click-through HUD captions & **Virtual AI Cursor**, full-duplex **OpenAI Realtime** & **Google Gemini Live** WebSocket streaming, and pre-bundled offline `SenseVoice-Small int8` + `silero_vad.onnx`.

## Option 1 · Standalone Self-Extracting Installer (`.run`)

1. Download [**`MiniSkydive-Linux-x86_64.run`**](https://github.com/MiG-NJU/MiniSkydive/releases/download/v0.1.1-preview/MiniSkydive-Linux-x86_64.run) (or portable [**`MiniSkydive-Linux-x86_64.tar.gz`**](https://github.com/MiG-NJU/MiniSkydive/releases/download/v0.1.1-preview/MiniSkydive-Linux-x86_64.tar.gz)) from [`v0.1.1-preview`](https://github.com/MiG-NJU/MiniSkydive/releases/tag/v0.1.1-preview).
2. Run the installer in a terminal:
   ```bash
   chmod +x MiniSkydive-Linux-x86_64.run
   ./MiniSkydive-Linux-x86_64.run
   ```
   - Verifies SHA-256 payload integrity and installs into `~/.local/share/MiniSkydive`.
   - Creates `~/.local/bin/miniskydive` CLI launcher and an Application Menu shortcut (`~/.local/share/applications/miniskydive.desktop`).
   - Bundles standalone `uv` + offline `silero_vad.onnx` & `SenseVoice-Small int8` (bootstraps an isolated Python 3.12 runtime automatically on first run).
3. *(Recommended desktop input packages)* For native GUI clicking & CJK clipboard paste:
   - **Ubuntu / Debian (X11)**: `sudo apt install -y python3-tk xdotool xclip libportaudio2`
   - **Wayland**: `sudo apt install -y python3-tk ydotool wtype wl-clipboard grim libportaudio2`
4. Click **`⚙`** on the bottom Floating Bar to choose **HTTP VLM**, **OpenAI Realtime**, or **Gemini Live**, enter your API Key, and toggle **`↖ Virtual AI Cursor ON / OFF`**.

## Option 2 · Run from Source on Linux

```bash
git clone -b feat/linux-realtime-cursor https://github.com/MiG-NJU/MiniSkydive.git
cd MiniSkydive
./linux/install_linux.sh
./linux/start_linux.sh
```
