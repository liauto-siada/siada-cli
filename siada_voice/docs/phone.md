# MiniSkydive Phone Control (Android Standalone `.apk` & ADB)

MiniSkydive supports two ways to control an Android phone with real-time voice, screen annotations, and instant barge-in:

## Option 1 · Standalone Android App (`.apk`, No Computer or ADB Needed)

1. Download [**`MiniSkydive-Android.apk`**](https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Android.apk) directly onto your Android 11+ (`arm64-v8a`) phone and install it.
2. Open **MiniSkydive** and grant the 3 required permissions:
   - **Accessibility Service** (*MiniSkydive 实时语音控屏*) — on Android 13+, if the switch is grayed out, tap **Allow Restricted Settings** in *App Info → ⋮* first;
   - **Display Over Other Apps** (Floating Capsule & Screen Ink);
   - **Microphone** (built-in offline `SenseVoice-Small int8` + `Silero VAD` are pre-bundled inside the APK — **zero ASR key or model download required**).
3. Paste your OpenAI-compatible **Vision LLM** Base URL, Model ID, and API Key (one-tap **Paste** button next to every field), then tap **Save & Launch Floating Capsule**.

---

## Option 2 · Control from Desktop via USB or Wireless ADB

1. On your Android phone, enable **Developer Options → USB Debugging** (and *USB Debugging (Security Settings)* on Xiaomi/HyperOS so touch injection is permitted).
2. Connect the phone via USB cable (or wirelessly via `adb connect <phone-ip>:5555`) and tap **Allow USB debugging** on the phone screen.
3. Switch MiniSkydive's **Control Target** to **Android Phone (ADB)** in any of three ways:
   - **macOS App (`.dmg`)**: Open **Settings → General → Control Target** → select **`Android Phone (ADB)`** → click **`Open Live Phone Mirror`**.
   - **Windows App (`.exe`)**: Click **`⚙`** on the Floating Bar → select **`📱 Android Phone (ADB)`** → **Save & Apply**.
   - **CLI / Source**: Run `./start_phone.sh` (or `skydive-agent serve --target phone --live`) and open `http://127.0.0.1:8790/phone`.

## Features

- **100% Bundled Offline Speech Engine**: Pre-packaged `SenseVoice-Small int8` + `Silero VAD` inside the `.apk` — works offline on all Android ROMs without Google Play Services or first-launch HuggingFace downloads.
- **Automatic Orientation Sync**: Tracks portrait (`1080×2400`) and landscape (`2400×1080`) rotation automatically with subpixel touch mapping.
- **Natural Touch Gestures & Screen Ink**: Tap, double-tap, long-press, drag, natural edge-safe touch scrolling, and floating screen annotations (`pen`, `marker`, `circle`, `ellipse`, `label`, `caption`).
- **Chinese / Unicode Input & Direct App Launch**: Native Accessibility `ACTION_SET_TEXT` / clipboard input plus built-in package aliases for 30+ popular apps (`WeChat`, `Alipay`, `Meituan`, `Taobao`, `JD`, `Xiaohongshu`, `Douyin`, `Bilibili`, `Chrome`, `Settings`, etc.).
