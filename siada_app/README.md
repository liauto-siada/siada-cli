# Siada desktop for macOS

## Install from source

On an Apple Silicon or Intel Mac, install Xcode with Swift 6 or newer. Save any work in Siada before running the installer. From the checkout root, run the following command.

```sh
bash scripts/local_install.sh
```

The installer uses Git and curl. It downloads missing uv, Python 3.12 and Node.js 24 tooling, and checks the downloaded Electron archive before building. No previous Siada installation is required. Set `SIADA_APP_RUNTIME` to reuse a compatible local `.app` instead. The first build needs network access for the desktop helpers, Python dependencies and npm packages.

The default command replaces `~/.local/bin/siada-cli`, `siada-acp`, `siada-browser` and `~/Applications/Siada.app`. It enables `client.enabled` in `~/.siada-cli/conf.yaml`, restarts the service for that data directory, checks the new process and page address, and opens the app. It preserves previous files under `~/.local/share/siada-source/release-*/previous` and restores them if activation fails. Keep the active release directory in place.

To verify the installation, run `~/.local/bin/siada-cli --version` and `~/.local/bin/siada-cli --web-url`. The address must match the installer's output. The port can change when 4173 is occupied.

- `bash scripts/local_install.sh --only-cli` installs only the commands and leaves the app and running service unchanged.
- `bash scripts/local_install.sh --only-app` builds and opens the app with the existing `~/.local/bin/siada-cli`. It leaves the service configuration unchanged.

## Local development

From the repository root, install the Poetry development dependencies and start
the desktop app. The first launch needs the macOS Swift toolchain, Node.js
22.12 or newer for the ASAR CLI, and an installed `Siada.app` as the runtime
source. The build checks `~/Applications/Siada.app` before
`/Applications/Siada.app`. Set `SIADA_APP_RUNTIME` to use a different runtime
path, or `SIADA_APP_ASAR` to use an existing ASAR executable.

```sh
poetry install --with dev
npm --prefix siada_app run dev
```

The command builds `siada_app/build/Siada Dev.app` the first time and opens the
same bundle on subsequent runs. The dev app keeps its own settings in
`~/Library/Application Support/Siada Dev`.
Inspect reload and startup events with `tail -f siada_app/build/siada-dev.log`.

| Save changes to | Behavior |
| --- | --- |
| `siada_ui/public/` | Reload the browser and use **⌘R** in the desktop main window to pick up assets served from the checkout. |
| `siada_app/renderer/` | Close and reopen the settings or task progress window. |
| `siada_app/*.cjs` or desktop Python scripts | Restarts the app with the existing bundle. |
| `siada/**/*.py` | Restart the local Siada service to load updated server code. |
| The dev bootstrap or bundled runtime | Quit Siada Dev and run `npm --prefix siada_app run dev -- --rebuild`. macOS may require authorization again after an ad hoc rebuild. |

### Siada voice assistant

The third voice-dock button controls the bundled `Siada Voice.app` helper built
from `siada_voice/`.

- **Packaged builds** (`siada_app/build-macos.sh` and
  `scripts/local_install.sh`) embed a self-contained `Siada Voice.app`
  (Swift app + relocatable Python 3.12 + `skydive_agent` + Silero VAD) under
  `Siada.app/Contents/Helpers/Siada Voice.app`. Set
  `SIADA_VOICE_BUNDLE_SENSEVOICE=1` to also bundle offline SenseVoice weights,
  or `SIADA_SKIP_VOICE_APP=true` to omit the helper.
- **Development builds** (`npm --prefix siada_app run dev -- --rebuild`) embed
  a fast Swift-only `Siada Voice.app` pointing at `siada_voice/.venv`.

The voice assistant supports two model sources (custom API or Follow Siada CLI)
and three ASR engines (Built-in Local, Follow Siada CLI streaming ASR, or
Custom API). Click the waveform button to start listening, click again or press
Control+Space to pause, and right-click for settings or quit. **⌘, → 语音助手**
opens the same settings page as the voice dock and the Voice menu bar. Use
this page to configure models, API keys, speech recognition, permissions,
and device controls. Existing Voice settings and stored keys are reused.
Replies appear in screen captions.

## Packaged app

Build from the repository root using an installed Siada app, the macOS Swift
toolchain, Node.js, and an `@electron/asar` CLI on `PATH`.

The desktop build uses npm's configured registry to fetch `agent-desktop`.
Check it with `npm --prefix siada_app config get registry`. To select a
registry for a single build, set `npm_config_registry` when running the build
command. The registry must serve the original tarball for the pinned version
so it passes the build's SHA-512 check.

Set `RUSTUP_DIST_SERVER` to use a mirror for the Rust archive that supplies
the bundled license notices. The build defaults to `https://static.rust-lang.org`
and checks the archive against the same pinned SHA-256 for every mirror. Builds
reuse the archive from `~/Library/Caches/Siada/rust/` after verifying its checksum.
A missing or invalid cache entry triggers a download.

```sh
poetry install --with dev
mkdir -p siada_app/build
bash siada_app/build-macos.sh "" "$(command -v asar)" \
  Siada "" "$PWD/siada_app/build"
open -n --env "SIADA_APP_ACP_COMMAND=$(poetry env info --path)/bin/siada-cli" \
  "$PWD/siada_app/build/Siada.app"
```

The empty fourth argument uses the default bundle ID `ai.siada.desktop`.
`SIADA_APP_ACP_COMMAND` selects the Siada CLI used to locate the
[local Siada page service](../docs/PROACTIVE_WEB.md). It defaults to
`~/.local/bin/siada-cli`. The development launcher selects the checkout's Poetry
executable by default. Use a matching Siada service version with `--web-url`
support and enable `client.enabled`.

## Main window

The main window offers **随手记**, **对话**, **目标**, **回顾**, and **笔记本**.
The main window and browser load the same navigation, notebook, and conversation
UI from the local Siada page service. Reload either view to pick up updated assets.

The workspace and floating quick notes open without a Siada account. Journal
data is stored in the current user's local SQLite database. The desktop app
remembers the first-run tour on this device. To replay it without changing
your saved progress, choose **更多 → 新手引导**.

开发时先退出 Siada Dev，再运行 `SIADA_FORCE_ONBOARDING=1 npm --prefix siada_app run dev`。本次引导进度仅保存在内存中，工作区仍使用真实数据。要在空白模拟页面体验引导，可运行 `npm --prefix siada_ui start`，打开终端显示的地址并在末尾加上 `/tour-preview`。

Open **设置** from **更多** at the bottom left or press **⌘,**
to edit Siada's shared desktop and CLI settings. Choose a category, change
the fields you need, then select **保存设置**. Unset fields display their defaults
when available. Clearing a field or selecting the option marked **默认** removes
its override when you save. To remove a stored key, select
**清除已保存值** and save. Some settings take effect after restarting the
Siada service or reopening the CLI.
The settings form requires a matching Siada CLI version. Update the CLI
alongside the desktop app if an older CLI cannot open the form.

For AI features, configure your model endpoint and credentials under
**主模型 → 自定义 API**. Enter the
API base URL to see matching models from Siada's local provider catalog. If the
address has no matching catalog, you can use entries from `models.json` or
enter the model ID directly. **推理强度** displays the configuration values
`low`, `medium`, `high`, `xhigh`, and `max`.

Leave **子代理模型** unset to inherit the parent agent's model.

In **回顾**, select **今日规划** before **日报** to view today's scheduled tasks.
Expand **笔记本** to browse topics by tag.
Select **实现** on a pending item under **目标** to send its title and description
in a new conversation.

Drop text, links or files onto the **随手记** editor to add them to its draft.
Files and folders from Finder insert their local paths, one per line. The editor
collapses as you scroll through older notes. Select the draft preview or scroll
back to the top to reopen it. Select the microphone to start recording, then
select it again to add the transcription to the draft. When the draft contains
text or an image, select **保存** or press **⌘ Enter** or **Ctrl Enter**.

Paste a copied image or files copied in Finder into the conversation input with
**⌘V** to add them to the draft. The conversation accepts PNG, JPEG, WebP, GIF,
UTF-8 TXT, Markdown, CSV, JSON, PDF, DOCX, XLSX, and PPTX. The limit is 10
attachments per message, with a
12 MiB total limit and a 256 KiB total limit for inline text attachments. Attachments
require an ACP server that advertises image or embedded context support. For
binary documents, the ACP server makes a temporary local copy available to the
agent's file tool for that turn.
Hover over an attachment in the composer to preview it before sending. Click
it to enlarge the preview in Siada or open PDF and Office files in macOS Quick
Look.

Use the sidebar button to expand or collapse the conversation list. Use the
arrows in the conversation header to move through conversations you have opened.
Drag the window from the **随手记**, **目标**, or conversation header, or the top
of either sidebar.
In the sidebar, select **新会话** to start a conversation. The **最近** toolbar
lets you search by title or path and refresh the list. Under **会话视图**, choose
**按工作区** or **单列表**, sort by last update with **按时间（倒序）** or
**按时间（正序）**, and filter by **全部来源**, **Desktop 来源**, or **CLI 来源**.
The default puts recent messages first and moves the conversation as soon as a
message is sent. Older sessions use their saved update time. The desktop sidebar
automatically shows whether a terminal turn is running, completed, failed, or cancelled.
The sidebar saves your choices.
Use the folder button above the message composer to search recent workspaces or
choose a folder on your Mac. Selecting a different workspace opens a new
conversation there. The picker remains available while you draft the first
message and closes once that message appears in the conversation. The footer under
the composer shows the workspace, context tokens, output speed,
p90 time to first token, and cache hit rate when available. **新会话** uses the
current conversation's working directory.
Reopening a chat reconnects to its running Agent and restores live output and
pending permissions.

Click a local file link in a desktop conversation to open it with the system's
default application. A file card in a reply opens the in-app preview when you
click its filename. Use the card's arrow to choose an app or reveal the file in
Finder. The preview supports plain text, common images, and self-contained HTML
within the conversation's workspace. Use **下载** to save the original file.
After the Agent exits, the app loads saved history when the Agent supports it.
Press **Enter** to send and **Shift Enter** for a new line. During a running turn,
**Enter** queues the draft and attachments. Queued messages appear above the
composer and are sent in order after the current turn ends or is stopped. You
can bring a queued message back into the composer or remove it. The queue lives
in the open app window. Press **⌘ Enter** or **Ctrl Enter** to steer a running
turn with a plain-text draft when the Agent supports it.

Click the microphone to record and click it again to transcribe into the draft.
The microphone follows the main model provider. If the installation
defaults to `li`, no provider entry is needed in `conf.yaml`. Selecting `default`
disables the composer microphone.
For the global Fn shortcut, accept the Accessibility setup prompt before pressing
Fn. Until access is granted, macOS handles Fn according to your Keyboard settings.
If you dismissed setup, open **View → 开启光标处自动输入权限** to try again.
Allow microphone access when macOS asks. If recording is denied, open **System
Settings → Privacy & Security → Microphone**, enable the copy you launched
(Siada or Siada Dev), then quit it with **⌘Q** and reopen it.

The first conversational message includes Journal lookup guidance and can
include the last Journal detail route.

### Computer use

Siada desktop bundles agent-desktop 1.3.1 and registers its `desktop_*` tools
with each ACP chat. The tools inspect app windows and accessibility trees, take
screenshots, and interact with accessible controls. Their licenses are included
under `Siada.app/Contents/Resources/licenses/agent-desktop/`.

Grant **Accessibility** access in **System Settings → Privacy & Security** for
accessibility-tree operations and **Screen & System Audio Recording** access for
screenshots. Reopen the app after granting access. Screenshots require a model
that accepts image tool results.

## Top-of-screen notes

Open the native note card from the floating toolbar, the menu bar item, or
**View → 打开悬浮便签** (**⌘S**). A click on the dock button sends a brief flash
toward the note, which opens on the same screen and docking edge. The card
renders Markdown as you type and
becomes more translucent when it loses focus. The **格式** menu shows an icon
beside each formatting command. Click the microphone on an empty note to start
dictation. With text entered, click the send icon or press **⌘ Enter**
or **Ctrl Enter** to save to Journal. After saving, the card is ready
for a new note. Click **×** in the upper-right corner to close the card and
keep the draft. Click the Siada icon in the upper-left corner to return to the
main window with the draft intact. Use **… → 新建便签** to start another local
draft, or select an earlier draft under **切换本地便签**. The drawer starts and
exits with Siada.

The desktop bundles the drawer under `Contents/Helpers/NotchNotes.app`. The first
build requires Swift 6 or later and fetches upstream revision `1dcda13`.
`npm --prefix siada_app run build:notchnotes` builds the native component on its own.

## Verification

Run the packaged desktop tests against the local page service and ACP fixture.

```sh
SIADA_DESKTOP_TEST_EXECUTABLE="$PWD/siada_app/build/Siada.app/Contents/MacOS/Siada" \
  poetry run python -m pytest tests/siada_app/test_journal_desktop.py -q
```

## Windows desktop

### Local development

From the repository root on Windows 10/11 (with Node.js 22.12+, Poetry, and Visual Studio C++ Build Tools or LLVM `clang++` for `siada-dictation-helper.exe`):

```powershell
poetry install --with dev
npm --prefix siada_app run dev:win
```

The first launch builds `siada_app\build\Siada Dev\` (caching an official Electron Windows runtime under `%LOCALAPPDATA%\Siada\electron-runtime` unless `SIADA_APP_WIN_RUNTIME` is set) and connects to the checkout's Poetry `siada-cli.exe`. Use `pwsh -File siada_app/dev-windows.ps1 -Rebuild` after changing native bundle inputs.

### Packaged app & verification

```powershell
pwsh -File siada_app/build-windows.ps1
$env:SIADA_DESKTOP_TEST_EXECUTABLE = "$PWD\siada_app\build\Siada\Siada.exe"
poetry run python -m pytest tests/siada_app/test_journal_desktop.py -q
```