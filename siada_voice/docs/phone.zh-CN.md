# MiniSkydive 手机端使用指南（独立 `.apk` 安装包 & ADB 控屏）

MiniSkydive 提供两种安卓手机实时语音控屏方式，均支持**离线语音识别、屏幕画笔圈选与随时开口打断**：

## 方式一 · 手机直接安装独立 App（`.apk`，无需电脑与 ADB）

1. 在安卓手机（Android 11+，`arm64-v8a`）上直接下载并安装 [**`MiniSkydive-Android.apk`**](https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Android.apk)。
2. 打开 **MiniSkydive**，按界面引导开启 3 项权限：
   - **无障碍控屏服务**（*MiniSkydive 实时语音控屏*）—— Android 13+ 若无障碍开关置灰，点击界面上的快捷按钮进入 **应用信息 → 右上角 `⋮` → 允许受限设置** 即可开启；
   - **悬浮窗权限**（用于展示底部悬浮语音胶囊与屏幕画笔标注）；
   - **麦克风权限**（APK 已内置离线 `SenseVoice-Small int8` + `Silero VAD` 语音引擎，**免配 ASR Key、零联网下载、华为/小米/OPPO/vivo 等机型开箱即用**）。
3. 填入任意 OpenAI 兼容**视觉大模型**的 Base URL、Model ID 与 API Key（每个输入框旁均配有一键 **粘贴** 按钮），点击 **保存配置并启动悬浮胶囊**，回到桌面直接说话即可操作手机。

---

## 方式二 · 电脑通过 USB / 无线 ADB 实时控屏

1. 在安卓手机上开启 **开发者选项 → USB 调试**（小米/澎湃 OS 请同时勾选「**USB 调试（安全设置）**」以允许模拟点击）。
2. 用数据线将手机连上电脑（或无线执行 `adb connect <手机IP>:5555`），在手机弹窗点 **允许 USB 调试**。
3. 任选一种方式切换到 **Android 手机模式**：
   - **macOS 客户端（`.dmg`）**：打开 **Settings → General → Control Target** → 选择 **`Android Phone (ADB)`** → 点击 **`Open Live Phone Mirror`** 打开实时投屏；
   - **Windows 客户端（`.exe`）**：点击底部悬浮栏 **`⚙`** → 勾选 **`📱 Android Phone (ADB)`** → **Save & Apply**；
   - **命令行一键启动**：运行 `./start_phone.sh`（或 `skydive-agent serve --target phone --live`），浏览器访问 `http://127.0.0.1:8790/phone`。

## 核心支持能力

- **全内置离线语音识别**：安装包自带 `SenseVoice-Small int8` 与 `Silero VAD`，无需 Google 服务，杜绝首次启动下载模型卡顿；
- **横竖屏自动对齐**：竖屏与横屏切换时自动同步物理分辨率，触控坐标零偏移；
- **完整触屏手势与屏幕画笔**：点击、双击、长按、拖拽、避开边缘返回区的自然上下滑动、悬浮屏幕画笔圈选与渐隐；
- **中文/Emoji 输入与常用应用直启**：原生无障碍文本注入 + 内置微信、支付宝、美团、淘宝、京东、小红书、抖音、B 站、高德、设置、Chrome 等 30+ 常用应用直启。
