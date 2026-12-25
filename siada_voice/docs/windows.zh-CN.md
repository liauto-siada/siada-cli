# MiniSkydive Windows 10/11 (x64) 使用指南

MiniSkydive 原生支持 Windows 10 / 11（x64），无 Electron 臃肿依赖，提供底部悬浮条、全屏鼠标穿透透明墨迹与字幕画布（`WS_EX_LAYERED | WS_EX_TRANSPARENT`）、高分屏 Per-Monitor DPI v2 零偏移坐标映射、Win32 `SendInput` 中文/Emoji 直接输入，以及内置离线 `SenseVoice-Small int8` 本地流式语音识别。

## 方式一 · 单文件安装包（`.exe`）

1. 在 GitHub Releases 下载 **`MiniSkydive-Windows-x64-Setup.exe`**（或免安装绿色包 **`MiniSkydive-Windows-x64.zip`**）。
2. 双击运行 **`MiniSkydive-Windows-x64-Setup.exe`**：
   - 自动解压安装至 `%LOCALAPPDATA%\Programs\MiniSkydive` 并创建桌面与开始菜单快捷方式；
   - 首次启动自动准备独立 Python 3.12 运行环境（无需提前安装 Python），并内置离线 `silero_vad.onnx`；
   - 自动拉起无黑框原生 `MiniSkydive.exe` 悬浮栏。
3. 点击底部悬浮栏右侧 **`⚙`** 按钮，填写任意 OpenAI 兼容**视觉大模型**的 Base URL、Model 与 API Key（语音识别默认走内置本地 `SenseVoice-Small int8`，免配 ASR Key）。
4. 直接开口或输入指令控制电脑；随时开口或按 **`Esc`** 打断，连按两次 **`Esc × 2`** 暂停监听。

## 方式二 · 从源码在 Windows 上运行

```bat
git clone https://github.com/MiG-NJU/MiniSkydive.git
cd MiniSkydive
windows\install_windows.bat
windows\start_windows.bat
```
