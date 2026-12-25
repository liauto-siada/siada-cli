<div align="center">
  <a href="https://miniskydive.github.io"><img src="assets/banner.png" width="100%" alt="MiniSkydive — An Open-Source Exploration of OpenAI's Skydive" /></a>
  <p><strong>You Speak, I Act</strong> — An open-source Skydive style desktop agent</p>
  <p><strong>macOS · Windows · Linux · Android Phone · MCP/Skill</strong></p>
  <p>
    <a href="https://github.com/MiG-NJU/MiniSkydive/releases/latest"><img src="https://img.shields.io/badge/macOS-14%2B%20(.dmg)-0ea5e9?style=flat-square&logo=apple&logoColor=white" alt="macOS App (.dmg)" /></a>
    <a href="docs/windows.md"><img src="https://img.shields.io/badge/Windows-10%2F11%20x64%20(.exe)-0078d4?style=flat-square&logo=windows11&logoColor=white" alt="Windows App (.exe)" /></a>
    <a href="docs/linux.md"><img src="https://img.shields.io/badge/Linux-x86__64%20(.run)-f59e0b?style=flat-square&logo=linux&logoColor=white" alt="Linux App (.run)" /></a>
    <a href="https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Android.apk"><img src="https://img.shields.io/badge/Phone-Android%20(.apk%20%2F%20ADB)-65a30d?style=flat-square&logo=android&logoColor=white" alt="Android Phone" /></a>
    <br />
    <a href="plugin/skydive-computer-use"><img src="https://img.shields.io/badge/Plugin%20%26%20Skill-MCP%20%2F%20SKILL.md-7c3aed?style=flat-square" alt="MCP Plugin & Skill" /></a>
    <a href="#open-api-configuration-url-model--token"><img src="https://img.shields.io/badge/API-OpenAI--Compatible-334155?style=flat-square" alt="OpenAI-Compatible API" /></a>
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-Apache%202.0-475569?style=flat-square" alt="Apache-2.0 License" /></a>
    <a href="#community"><img src="https://img.shields.io/badge/WeChat-Group-07c160?style=flat-square&logo=wechat&logoColor=white" alt="Join the MiniSkydive WeChat group" /></a>
  </p>

  <p>
    <strong>English</strong> &nbsp;|&nbsp; <a href="README.zh-CN.md">简体中文</a>
  </p>
</div>

<p align="center">
  [<a href="https://miniskydive.github.io">🌐 Project Homepage</a>] &nbsp;|&nbsp; [<a href="https://youtu.be/8TUHeB0NAtU">📽️ Demo Video (English)</a>] &nbsp;|&nbsp; [<a href="https://youtu.be/d3icdHYXgNI">📽️ 演示视频（中文）</a>]
</p>
<p align="center">

https://github.com/user-attachments/assets/1f8a1316-9ca6-4552-9b19-08eb231611d2

</p>

<p align="center">
  <b>🔊 Sound ON for the full experience!</b>
</p>

<br />

<p align="center">
  <img src="assets/framework.svg" alt="MiniSkydive Core Capabilities" width="100%" />
</p>

<br />

## Method

<p align="center">
  <img src="assets/method.svg" alt="MiniSkydive Method Overview" width="100%" />
</p>

- **Real-Time Streaming (Act Before You Finish)**: Listens to your voice and watches screen changes continuously — starting actions before you finish speaking, reacting automatically when the screen updates, and stopping immediately whenever you interrupt.
- **Fast Action &amp; Deep Planning**: Fast mode executes GUI actions and voice replies immediately without thinking delay; planning mode checks whether the task actually succeeded, recalls past screens, and runs shell tools while new frames keep recording in the background.
- **Computer Memory**: *The boundary of memory is the boundary of your computer* — breaking app silos so anything accessible on your Mac (browsers, local files, docs, chats, terminals, and IDEs) can be remembered and recalled by time range.

<br />

## Open API Configuration (URL, Model &amp; Token)

On macOS, Voice defaults to **Follow Siada CLI** with `tencent-deepseek-v4.1-flash-1214` as its vision model. In **Siada → Settings → Voice Assistant**, clear the vision model to use the CLI’s current model, or choose a model from the catalogue. The next Voice request uses the selection you save. For a standalone Voice installation, open settings from the Voice menu bar.

Bring **any OpenAI-compatible Vision LLM and ASR endpoint**. Configure your **API Base URL**, **Model**, and **API Token** in whichever way fits your workflow:

| Method | How to Configure |
| :--- | :--- |
| **macOS App UI** | Open **Siada → Settings → Voice Assistant**, choose **Custom API**, then enter the API base URL, model, and API key and save. For a standalone Voice installation, use **Settings → Models & API**. |
| **Local `.env.local`** | `cp .env.example .env.local` and set `SKYDIVE_API_BASE_URL`, `SKYDIVE_MODEL`, `SKYDIVE_API_TOKEN` *(git-ignored)* |
| **Project [`config.toml`](config.toml)** | Edit `base_url`, `model`, and `api_key_env` under `[llm]` and `[asr]` |
| **Runtime HTTP API** | Live-switch without restarting via `GET` / `POST http://127.0.0.1:8790/v1/config` |

```bash
# Example: live-update Vision LLM (and optional remote ASR) at runtime
curl -X POST http://127.0.0.1:8790/v1/config \
  -H "Content-Type: application/json" \
  -d '{
    "url": "https://api.example.com/v1",
    "model": "your-vision-model",
    "token": "sk-your-vision-llm-api-key",
    "asr": {
      "mode": "local"
    }
  }'
```

> **Model Requirements:**
> - **Vision Reasoning LLM**: Must support **vision / image input** (`image_url` via OpenAI-compatible `/v1/chat/completions`).
> - **Speech Recognition (ASR)**: Ships with **built-in on-device streaming ASR (`SenseVoice-Small int8`)** enabled by default (~20 ms partial latency, zero ASR API key required, auto-cached on first run). You can also switch to **Remote API** anytime in the App UI with an **independent ASR API key** (e.g. `FunAudioLLM/SenseVoiceSmall` on [SiliconFlow](https://cloud.siliconflow.cn)).

<br />

## Reducing interruptions in shared offices

To try experimental voice intent routing, set `intent_enabled = true` under `[agent]` in `config.toml`, restart the voice service and open a new session. While a task runs, a separate request to the same Fast model classifies new speech. Background conversation is ignored, compatible requests are added to the task and corrections replace the current plan. Say “stop” or press Esc to stop immediately. Already dispatched actions cannot be undone. Repeat the request if classification fails. Set the option back to `false` and restart to restore the default behavior.

The floating toolbar’s **Stop** button cancels the current task and starts the next request with a fresh model context. The next request uses a short text summary of recent activity when memory restoration is enabled, plus the latest available screenshot. You can still recall older records and screenshots from local history.

During a task, a screen watch, or a pending desktop transcription, new speech must reach −36 dBFS for about 90 ms by default. Idle listening and the rest of an accepted utterance retain their usual sensitivity. This filter cannot distinguish people speaking at similar levels.

If distant conversations still interrupt tasks, try setting `interrupt_dbfs` to `-32` under `[vad]` in [`config.toml`](config.toml). If soft interruptions are missed, try `-40`. Set it to the same value as `speech_dbfs` to restore the original sensitivity.

### Prefer the current speaker (experimental)

From `siada_voice`, run `bash scripts/prepare-speaker.sh` to download and verify ERes2NetV2 and its license before a standalone build. Use 16 kHz Silero and set `intent_enabled = true` under `[agent]` or launch with `SKYDIVE_INTENT_ENABLED=1`. Intent and speaker filtering both default to off.

Enable **优先听本次说话人** under Siada’s **Settings → Voice Assistant → Behavior** and save. For a standalone Voice installation, use **Settings → General**. Give a clear, complete instruction. A successful first action establishes a temporary voice profile. A second strong match can confirm it. Anyone can speak first. Use **重新识别** to reset the profile or pause listening to clear it. Profiles stay in session memory. Initial thresholds use synthetic speech only. Short commands and overlapping voices may be misclassified. Use Esc or the stop button for immediate control. Turn filtering off to restore normal listening if the model is unavailable.

For the standalone macOS build, set `SKYDIVE_INTERRUPT_DBFS=-32` in `~/Library/Application Support/Skydive-Agent/.env.local`. Restart the voice backend after making changes.

## Quick Start

<div align="center">
<table>
  <tr>
    <td align="center" width="20%">
      <img src="assets/platforms/macos.svg" width="38" height="38" alt="macOS" /><br />
      <strong>macOS</strong><br />
      <sub>✓ Available</sub><br />
      <a href="https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-macOS-arm64.dmg">Apple Silicon (.dmg)</a>
    </td>
    <td align="center" width="20%">
      <img src="assets/platforms/windows.svg" width="38" height="38" alt="Windows" /><br />
      <strong>Windows</strong><br />
      <sub>✓ Preview available</sub><br />
      <a href="https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Windows-x64-Setup.exe">Windows 10/11 (.exe)</a> · <a href="docs/windows.md">Guide</a>
    </td>
    <td align="center" width="20%">
      <img src="assets/platforms/linux.svg" width="38" height="38" alt="Linux" /><br />
      <strong>Linux</strong><br />
      <sub>✓ Preview available</sub><br />
      <a href="https://github.com/MiG-NJU/MiniSkydive/releases/download/v0.1.1-preview/MiniSkydive-Linux-x86_64.run">Linux x86_64 (.run)</a> · <a href="docs/linux.md">Guide</a>
    </td>
    <td align="center" width="20%">
      <img src="assets/platforms/android.svg" width="38" height="38" alt="Phone" /><br />
      <strong>Phone</strong><br />
      <sub>✓ Android App &amp; ADB</sub><br />
      <a href="https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Android.apk">Android (.apk)</a> · <a href="docs/phone.md">Guide</a>
    </td>
    <td align="center" width="20%">
      <img src="assets/platforms/plugin.svg" width="38" height="38" alt="Skill & Plugin" /><br />
      <strong>Skill / Plugin</strong><br />
      <sub>✓ MCP &amp; Universal Skill</sub><br />
      <a href="plugin/skydive-computer-use">MCP Server</a> · <a href="plugin/skydive-computer-use/skills/skydive-computer-use/SKILL.md">SKILL.md</a>
    </td>
  </tr>
</table>
</div>

**Option 1 · Native App Installers (macOS `.dmg`, Windows `.exe`, Linux `.run`)**

Download [**`MiniSkydive-macOS-arm64.dmg`**](https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-macOS-arm64.dmg) from [GitHub Releases](https://github.com/MiG-NJU/MiniSkydive/releases/latest) (or [**`MiniSkydive-Linux-x86_64.run`**](https://github.com/MiG-NJU/MiniSkydive/releases/download/v0.1.1-preview/MiniSkydive-Linux-x86_64.run) for Linux x86_64 — see [Linux Guide](docs/linux.md)), drag `MiniSkydive.app` into **Applications**, launch it, and enter your OpenAI-compatible **Vision LLM** URL, Model, and API Key in the menu bar UI (speech recognition runs locally out of the box via built-in `SenseVoice-Small int8`).

**Option 2 · Build &amp; Run from Source**

**Requirements:** macOS 14+ (Apple Silicon recommended), Xcode Command Line Tools (`xcode-select --install`), Python 3.11+ (or `uv`), and any OpenAI-compatible **vision-capable** LLM API.

```bash
git clone https://github.com/MiG-NJU/MiniSkydive.git
cd MiniSkydive

# 1. Install dependencies & build the native macOS app
./install.sh

# 2. Configure your API Base URL, Model & Token (or enter them directly in the App UI)
cp .env.example .env.local

# 3. Launch MiniSkydive
./start_app.sh
```

> On first launch, grant `MiniSkydive` **Microphone**, **Accessibility**, and **Screen Recording** permissions in *System Settings → Privacy &amp; Security*. (For ad-hoc signed `.dmg` builds, drag `MiniSkydive.app` to **Applications** first; if macOS Gatekeeper blocks first launch, click **Open Anyway** in *System Settings → Privacy &amp; Security* or run `xattr -cr /Applications/MiniSkydive.app`.)

<br />

## Shortcuts &amp; Commands

| Shortcut | Action | Command | Purpose |
| :--- | :--- | :--- | :--- |
| `Esc` | Clear screen ink and exit Draw mode, or stop the current task | `./start_app.sh` | Launch agent &amp; menu bar app |
| `Esc × 2` | Pause 7×24 listening | `./start_app.sh doctor` | Check endpoints &amp; permissions |
| `⌃Space` | Mute / unmute mic | `./start_app.sh stop` | Stop app &amp; local runtime |
| `⌥Space` | Toggle control panel | `.venv/bin/pytest -v` | Run test suite |
| `⌥D` | Toggle drawing on screen | `./app/scripts/bundle.sh` | Rebuild the macOS app |

Click the paintbrush on the floating bar (or press `⌥D`) to draw on screen with a Metal pen or marker, change colors, clear ink, or optionally route replies to the bottom caption bar. Explicit `caption` overlays always display in the bottom bar (Liquid Glass on macOS 26, blurred backdrop on macOS 14–15), while standard voice/reply cards keep the default floating bar UX.

Try “Circle this button on screen” for a temporary overlay, or “Draw a circle in Freeform” to draw inside the app. Say “clear ink” to remove the overlay.

<br />

## Community

Scan the group QR code with WeChat to join the MiniSkydive Discussion Group (valid until December 25, 2026). If that doesn't work, add **MiniSkydive群助手** (group assistant) as a friend, and it will invite you in.

<p>
  <a href="assets/wechat-group.jpg"><img src="assets/wechat-group.jpg" width="320" alt="WeChat QR code for the MiniSkydive Discussion Group" /></a>
  <a href="assets/wechat-assistant.png"><img src="assets/wechat-assistant.png" width="320" alt="WeChat QR code for the MiniSkydive group assistant" /></a>
</p>

<br />

## Acknowledgments

We gratefully acknowledge **SkyDive** for its pioneering work and inspiration in macOS computer-use interaction, native overlay design, and desktop agent architecture.

## License

This project is released under the [Apache-2.0 License](LICENSE).
