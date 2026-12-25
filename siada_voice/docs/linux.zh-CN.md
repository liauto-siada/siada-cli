# MiniSkydive Linux (x86_64) 使用指南 — `v0.1.1-preview`

MiniSkydive 原生支持 Linux 桌面（`x86_64` — Ubuntu / Debian / Fedora / Arch，兼容 X11 / Wayland / Xvfb），提供轻量原生底部悬浮条、鼠标穿透的屏幕字幕与**虚拟 AI 鼠标光标（Virtual AI Cursor）**、原生全双工 **OpenAI Realtime** 与 **Google Gemini Live** 实时音视频流接口，并内置离线 `SenseVoice-Small int8` 与 `silero_vad.onnx` 语音模型。

## 方式一 · 单文件自解压安装包（`.run`）

1. 前往独立预览版 [`v0.1.1-preview`](https://github.com/MiG-NJU/MiniSkydive/releases/tag/v0.1.1-preview) 下载 [**`MiniSkydive-Linux-x86_64.run`**](https://github.com/MiG-NJU/MiniSkydive/releases/download/v0.1.1-preview/MiniSkydive-Linux-x86_64.run)（或便携压缩包 [**`MiniSkydive-Linux-x86_64.tar.gz`**](https://github.com/MiG-NJU/MiniSkydive/releases/download/v0.1.1-preview/MiniSkydive-Linux-x86_64.tar.gz)）。
2. 在终端执行一键安装：
   ```bash
   chmod +x MiniSkydive-Linux-x86_64.run
   ./MiniSkydive-Linux-x86_64.run
   ```
   - 自动完成 SHA-256 完整性校验并解压安装至 `~/.local/share/MiniSkydive`；
   - 自动注册 `~/.local/bin/miniskydive` 启动命令与系统应用菜单图标（`miniskydive.desktop`）；
   - 内置独立 `uv` 以及离线 `silero_vad.onnx` 和 `SenseVoice-Small int8`，首次启动自动准备隔离的 Python 3.12 运行环境。
3. *（推荐系统桌面依赖）* 为获得完整的窗口点击与中文剪贴板输入体验：
   - **Ubuntu / Debian (X11)**：`sudo apt install -y python3-tk xdotool xclip libportaudio2`
   - **Wayland**：`sudo apt install -y python3-tk ydotool wtype wl-clipboard grim libportaudio2`
4. 点击悬浮栏右侧 **`⚙`** 设置按钮，即可一键切换 **HTTP VLM / OpenAI Realtime / Gemini Live** 协议、填写 API Key，以及开关 **`↖ Virtual AI Cursor`** 虚拟鼠标光标。

## 方式二 · 从源码在 Linux 上运行

```bash
git clone -b feat/linux-realtime-cursor https://github.com/MiG-NJU/MiniSkydive.git
cd MiniSkydive
./linux/install_linux.sh
./linux/start_linux.sh
```
