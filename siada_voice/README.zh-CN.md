<div align="center">
  <a href="https://miniskydive.github.io"><img src="assets/banner.png" width="100%" alt="MiniSkydive — 对 OpenAI Skydive 的开源探索" /></a>
  <p><strong>You Speak, I Act</strong> — 开源的 Skydive 风格桌面 Agent</p>
  <p><strong>macOS · Windows · Linux · Android Phone · MCP/Skill</strong></p>
  <p>
    <a href="https://github.com/MiG-NJU/MiniSkydive/releases/latest"><img src="https://img.shields.io/badge/macOS-14%2B%20(.dmg)-0ea5e9?style=flat-square&logo=apple&logoColor=white" alt="macOS App (.dmg)" /></a>
    <a href="docs/windows.zh-CN.md"><img src="https://img.shields.io/badge/Windows-10%2F11%20x64%20(.exe)-0078d4?style=flat-square&logo=windows11&logoColor=white" alt="Windows App (.exe)" /></a>
    <a href="docs/linux.zh-CN.md"><img src="https://img.shields.io/badge/Linux-x86__64%20(.run)-f59e0b?style=flat-square&logo=linux&logoColor=white" alt="Linux App (.run)" /></a>
    <a href="https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Android.apk"><img src="https://img.shields.io/badge/Phone-Android%20(.apk%20%2F%20ADB)-65a30d?style=flat-square&logo=android&logoColor=white" alt="Android Phone" /></a>
    <br />
    <a href="plugin/skydive-computer-use"><img src="https://img.shields.io/badge/Plugin%20%26%20Skill-MCP%20%2F%20SKILL.md-7c3aed?style=flat-square" alt="MCP Plugin & Skill" /></a>
    <a href="#开放模型配置url--model--token"><img src="https://img.shields.io/badge/API-OpenAI--Compatible-334155?style=flat-square" alt="OpenAI-Compatible API" /></a>
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-Apache%202.0-475569?style=flat-square" alt="Apache-2.0 License" /></a>
    <a href="#交流群"><img src="https://img.shields.io/badge/WeChat-%E4%BA%A4%E6%B5%81%E7%BE%A4-07c160?style=flat-square&logo=wechat&logoColor=white" alt="加入 MiniSkydive 微信交流群" /></a>
  </p>

  <p>
    <a href="README.md">English</a> &nbsp;|&nbsp; <strong>简体中文</strong>
  </p>
</div>

<p align="center">
  [<a href="https://miniskydive.github.io">🌐 项目主页</a>] &nbsp;|&nbsp; [<a href="https://youtu.be/d3icdHYXgNI">📽️ 演示视频（中文）</a>] &nbsp;|&nbsp; [<a href="https://youtu.be/8TUHeB0NAtU">📽️ Demo Video (English)</a>]
</p>
<p align="center">

https://github.com/user-attachments/assets/1f8a1316-9ca6-4552-9b19-08eb231611d2

</p>

<p align="center">
  <b>🔊 请开启声音，以享受完整体验!</b>
</p>

<br />

<p align="center">
  <img src="assets/framework.zh-CN.svg" alt="MiniSkydive 核心能力" width="100%" />
</p>

<br />

## 方法架构

<p align="center">
  <img src="assets/method.zh-CN.svg" alt="MiniSkydive 方法架构图" width="100%" />
</p>

- **实时流式交互（话未说完先动手）**：持续监听语音与屏幕变化——话没说完即可提前开始动作，屏幕出现新状态自动触发响应，随时开口就能打断。
- **快执行 + 慢思考**：快模式跳过思维链，直接执行桌面操作与实时回复；慢思考模式负责检查任务是否真正完成、回溯历史画面与调用命令行工具，且思考期间后台持续记录屏幕变化，不漏掉动态画面。
- **Computer Memory（跨软件长程记忆）**：**记忆的边界，在于电脑的边界**——打破软件壁垒，电脑上访问过的网页、本地文件、文档、聊天、终端与 IDE 内容都能按时间段随时回溯。

<br />

## 开放模型配置（URL / Model / Token）

macOS 上的 Voice 默认选择「跟随 Siada CLI」，视觉模型为 `tencent-deepseek-v4.1-flash-1214`。在 **Siada → 设置 → 语音助手** 中，清空视觉模型即可沿用 CLI 当前模型，也可从目录为 Voice 选择其他模型。保存后，下一次 Voice 请求使用所选模型。单独安装 Voice 时，从 Voice 菜单栏进入设置。

全面兼容**任意 OpenAI 格式的视觉大模型与语音识别（ASR）接口**，支持多种方式自由配置 **API Base URL**、**Model** 与 **API Token**：

| 配置方式 | 使用方法 |
| :--- | :--- |
| **macOS App 界面** | 在 **Siada → 设置 → 语音助手** 选择「自定义 API」，填写 API 地址、模型名称和 Key 后保存。单独安装 Voice 时，在 **设置 → 模型与 API** 配置。 |
| **本地 `.env.local`** | `cp .env.example .env.local` 并配置 `SKYDIVE_API_BASE_URL`、`SKYDIVE_MODEL`、`SKYDIVE_API_TOKEN`（已被 Git 忽略） |
| **项目 [`config.toml`](config.toml)** | 直接编辑 `[llm]` 与 `[asr]` 段落中的 `base_url`、`model`、`api_key_env` |
| **运行时 HTTP 接口** | 无需重启，通过 `GET` / `POST http://127.0.0.1:8790/v1/config` 动态热切换 |

```bash
# 示例：运行时动态修改视觉推理模型（及可选远程 ASR）配置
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

> **模型配置说明：**
> - **视觉推理大模型**：所选模型**必须支持视觉/图像输入**（兼容 OpenAI `/v1/chat/completions` 的 `image_url` 多模态格式）。
> - **语音识别模型（ASR）**：**默认内置本地 `SenseVoice-Small int8` 流式语音模型**（本机 CPU 约 `20 ms` 实时切片、零 API Key 开箱即用、首次运行自动缓存）；同时支持在 App 界面随时切换为 **Remote API** 并单独配置独立 ASR Key（如在 [硅基流动 SiliconFlow](https://cloud.siliconflow.cn) 获取 `FunAudioLLM/SenseVoiceSmall` 的 API Key）。

<br />

## 减少办公室里的误打断

可在 `config.toml` 的 `[agent]` 下设置 `intent_enabled = true`，重启语音服务并新建会话。该实验功能默认关闭。任务执行期间，新语音由同一 Fast 模型的独立请求判断。背景谈话会被忽略，兼容的要求会追加到当前任务，修改指令会中断旧计划。说“停止”或按 Esc 可直接停止。已经发出的操作无法撤回。判断失败时请重说。设回 `false` 并重启服务即可恢复原行为。

点击悬浮工具栏的**停止**按钮会取消当前任务，让下一条指令使用新的模型上下文。下一次请求会附上最新可用的截图。启用记忆恢复时，也会附上近期活动的简短文字摘要。更早的记录和截图仍可从本地历史回查。

执行任务、观察屏幕或等待上一句转写时，新的插话默认需要连续约 90 毫秒达到 −36 dBFS。空闲时和插话确认后仍使用原来的听音灵敏度。音量筛选无法区分音量接近的说话人。

如果远处交谈仍会打断任务，可将 [`config.toml`](config.toml) 的 `[vad]` 下的 `interrupt_dbfs` 调到 `-32`。如果自己轻声说话很难打断，可试 `-40`。将它设为与 `speech_dbfs` 相同可恢复原有灵敏度。

### 优先听本次说话人（实验功能）

在 `siada_voice` 目录运行 `bash scripts/prepare-speaker.sh` 下载并校验 ERes2NetV2 和许可文件。独立构建会包含准备好的模型。后端需启用 16 kHz Silero 和 `[agent]` 下的 `intent_enabled = true`，也可在启动时设置 `SKYDIVE_INTENT_ENABLED=1`。两项功能默认均关闭。

在 Siada 的「设置 → 语音助手 → 使用方式」开启「优先听本次说话人」并保存。单独安装 Voice 时，从 Voice 的「设置 → 通用」开启。说一条清晰、完整的指令。首次成功执行后建立临时声纹，第二条高匹配指令可确认说话人。首次发言者可能是旁人，可用「重新识别」清除。暂停监听也会清除。声纹只保留在本次会话内存中。阈值仅用合成语音做过初步校准，短句或多人同时说话时可能误判。需要立即停止时请用 Esc 或停止按钮。若模型不可用，关闭过滤可恢复普通监听。

使用 macOS 独立打包版时，可在 `~/Library/Application Support/Skydive-Agent/.env.local` 中设置 `SKYDIVE_INTERRUPT_DBFS=-32`。修改后重启语音后端。

## 快速开始

<div align="center">
<table>
  <tr>
    <td align="center" width="20%">
      <img src="assets/platforms/macos.svg" width="38" height="38" alt="macOS" /><br />
      <strong>macOS</strong><br />
      <sub>✓ 已发布</sub><br />
      <a href="https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-macOS-arm64.dmg">Apple 芯片 (.dmg)</a>
    </td>
    <td align="center" width="20%">
      <img src="assets/platforms/windows.svg" width="38" height="38" alt="Windows" /><br />
      <strong>Windows</strong><br />
      <sub>✓ 预览版可用</sub><br />
      <a href="https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Windows-x64-Setup.exe">Windows 10/11 (.exe)</a> · <a href="docs/windows.zh-CN.md">指南</a>
    </td>
    <td align="center" width="20%">
      <img src="assets/platforms/linux.svg" width="38" height="38" alt="Linux" /><br />
      <strong>Linux</strong><br />
      <sub>✓ 预览版可用</sub><br />
      <a href="https://github.com/MiG-NJU/MiniSkydive/releases/download/v0.1.1-preview/MiniSkydive-Linux-x86_64.run">Linux x86_64 (.run)</a> · <a href="docs/linux.zh-CN.md">指南</a>
    </td>
    <td align="center" width="20%">
      <img src="assets/platforms/android.svg" width="38" height="38" alt="Phone" /><br />
      <strong>Phone</strong><br />
      <sub>✓ 手机安装包与 ADB</sub><br />
      <a href="https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Android.apk">Android (.apk)</a> · <a href="docs/phone.zh-CN.md">指南</a>
    </td>
    <td align="center" width="20%">
      <img src="assets/platforms/plugin.svg" width="38" height="38" alt="Skill & Plugin" /><br />
      <strong>Skill / Plugin</strong><br />
      <sub>✓ MCP 与通用 Skill</sub><br />
      <a href="plugin/skydive-computer-use">MCP 插件</a> · <a href="plugin/skydive-computer-use/skills/skydive-computer-use/SKILL.md">SKILL.md</a>
    </td>
  </tr>
</table>
</div>

**方式一 · 直接下载桌面端安装包（macOS `.dmg` / Windows `.exe` / Linux `.run`）**

前往 [GitHub Releases](https://github.com/MiG-NJU/MiniSkydive/releases/latest) 直接下载 [**`MiniSkydive-macOS-arm64.dmg`**](https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-macOS-arm64.dmg)（Linux x86_64 可下载预览版 [**`MiniSkydive-Linux-x86_64.run`**](https://github.com/MiG-NJU/MiniSkydive/releases/download/v0.1.1-preview/MiniSkydive-Linux-x86_64.run)，详见 [Linux 指南](docs/linux.zh-CN.md)），将 `MiniSkydive.app` 拖入 **应用程序（Applications）** 打开，在菜单栏界面填入任意 OpenAI 兼容**视觉大模型**的 URL / Model / API Key 即可使用（语音识别默认内置本地 `SenseVoice-Small int8`，免配 ASR Key）。

**方式二 · 从源码编译运行**

**环境要求：** macOS 14+（推荐 Apple Silicon）、Xcode Command Line Tools（`xcode-select --install`）、Python 3.11+（或 `uv`），以及任意**支持视觉输入**的 OpenAI 兼容大模型 API。

```bash
git clone https://github.com/MiG-NJU/MiniSkydive.git
cd MiniSkydive

# 1. 一键安装依赖并编译原生 macOS 应用
./install.sh

# 2. 配置 API Base URL、Model 与 Token（也可启动后直接在 App 界面填写）
cp .env.example .env.local

# 3. 启动 MiniSkydive
./start_app.sh
```

> 首次启动请在 **系统设置 → 隐私与安全性** 中授予 `MiniSkydive` 的 **麦克风**、**辅助功能** 和 **屏幕录制** 权限。（通过 `.dmg` 安装请先拖入 **应用程序**；如首次打开遇到 macOS 未公证安全提示，前往 **系统设置 → 隐私与安全性** 底部点击 **「仍要打开」**，或终端执行 `xattr -cr /Applications/MiniSkydive.app` 即可。）

<br />

## 快捷键与常用命令

| 快捷键 | 功能 | 命令 | 说明 |
| :--- | :--- | :--- | :--- |
| `Esc` | 清除屏幕标注并退出绘画模式，或中止当前任务 | `./start_app.sh` | 启动桌面助手与本地服务 |
| `Esc × 2` | 暂停 7×24 监听 | `./start_app.sh doctor` | 检查接口连通性与系统权限 |
| `⌃Space` | 静音 / 恢复麦克风 | `./start_app.sh stop` | 停止应用与本地服务 |
| `⌥Space` | 显示 / 隐藏控制面板 | `.venv/bin/pytest -v` | 运行测试套件 |
| `⌥D` | 开启 / 退出屏幕绘画模式 | `./app/scripts/bundle.sh` | 重新构建 macOS 应用 |

点击悬浮栏上的画笔图标（或按 `⌥D`），即可开启 Metal 屏幕绘画、切换画笔与荧光笔、更改颜色、清除墨迹，或按需开启将回复同步到底部字幕条。显式 `caption` 指令始终通过底部字幕条呈现（macOS 26 使用液态玻璃效果，macOS 14–15 使用模糊背景），默认保留原有悬浮栏回复卡片交互。

试试说「在屏幕上圈出这个按钮」来标注屏幕，或者说「在 Freeform 里画一个圆」来操作画板。说「清除画笔」即可清除屏幕标注。

<br />

## 交流群

微信扫描群二维码即可加入 MiniSkydive 交流群（2026 年 12 月 25 日前有效）。如果无法进群，请添加「MiniSkydive群助手」为好友，小助手会拉你进群。

<p>
  <a href="assets/wechat-group.jpg"><img src="assets/wechat-group.jpg" width="320" alt="MiniSkydive 交流群微信二维码" /></a>
  <a href="assets/wechat-assistant.png"><img src="assets/wechat-assistant.png" width="320" alt="MiniSkydive 群助手微信二维码" /></a>
</p>

<br />

## 致谢

衷心感谢 **SkyDive** 在 macOS 桌面操控、原生悬浮交互设计与桌面智能体架构方面提供的优秀工作与启发。

## 开源协议

本项目基于 [Apache-2.0 License](LICENSE) 开源。
