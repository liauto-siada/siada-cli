# Siada CLI User Manual

**[简体中文](./zh-CN/USERMANUAL_zh.md) | English**

This user manual provides detailed usage instructions for Siada CLI, helping you make full use of this powerful AI workflow tool.

See the [latest CLI release](https://github.com/liauto-siada/siada-cli/releases/latest)
and the separate [browser installation guide](./browser-installation.md).

## Overview

Siada CLI is a professional command-line AI workflow tool designed specifically for code development, debugging, and automation tasks. It provides multiple intelligent agents, each optimized for specific development tasks.



## Configuration

### Status Bar Response Metrics

The default status bar shows turn cost (`cost:¥17.5`), latest response speed,
and TTFT p90. Total cost is rounded to one decimal without a trailing token
count; the underlying accounting retains its full precision.

Output speed (`40 tok/s`) divides the main agent's latest reported output tokens
(including reasoning) by the time from the first observable output to response
completion. It excludes the wait for that first output and local tool execution.
The status bar updates as each measured stream completes, without averaging
across requests. If there is no measurement or no measurable interval after the
first output, it shows `— tok/s`.

It also shows first-output latency as `ttft(p90):1.2s` (or milliseconds below
one second). TTFT runs from model request start, after admission and input
processing, to the first nonempty text, reasoning or tool output. Its p90 uses
the nearest-rank method: sort the current session's valid completed-response
measurements and take item `ceil(0.9 × count)`. It updates with speed. With no
samples, it shows `ttft(p90):—`.

Speed and TTFT samples are memory-only: they survive turns and compaction,
but reset on new sessions, session switches, or resume. Previously saved
display selections stay unchanged; enable TTFT p90 through `/statusbar`
if it is not already visible.

Non-streamed or incomplete responses do not contribute. This measures
client-observed output throughput, not hardware throughput.
Use `/statusbar` to change visible items or enable cost if it is
missing from a previously saved selection.
Previously saved item selections are preserved; cost accounting is unchanged.

After `/model` switches models, the context counter's limit updates immediately.
The used count stays at its last reported value until a new measurement arrives.

When terminal space is limited, the status bar drops cost details, elapsed time,
and total cost before the cache hit rate. Git/workspace labels are dropped last.
The row stays single-line; very narrow terminals may still omit the cache
metric. Use `/statusbar` to enable or disable each item.

`hit:` shows the input-token-weighted cache hit rate across all recorded runs
of the agent you're viewing in the current session. It updates after each
completed model call with input usage. Starting another run keeps the previous
totals, and each agent has separate totals. Resuming a session includes saved
usage where available; older sub-agent runs without structured counts are not included.

### Model Configuration

**Method 1: Default Configuration**
   - The system reads default configuration from `agent_config.yaml` file
   - Current defaults: model `claude-sonnet-5`, provider `default`
   - On first launch, choose a provider and enter your API key. The selected
     endpoint and model are saved in `~/.siada-cli/conf.yaml`.

   **Method 2: Customize via Configuration File**
   - Regular Users
      - Edit configuration file `~/.siada-cli/conf.yaml`
         ```yaml
         llm_config:
            provider: "default"
            provider_id: "openai"
            model: "gpt-4o-mini"  # Use a model available at your endpoint
            base_url: "https://api.openai.com/v1"
            api_key: "YOUR_API_KEY"
         ```
   - Developer Mode
      - Edit the `llm_config` section in `agent_config.yaml` file:
         ```yaml
         llm_config:
            provider: "default"
            model_name: "claude-sonnet-5"     # Change to your desired model
         ```

   **Method 3: Via Environment Variables**
   ```bash
   # Set model
   export SIADA_MODEL="gpt-4o-mini"
   
   # Set provider
   export SIADA_PROVIDER="default"

   # Provider credentials for this terminal session
   export BASE_URL="https://api.openai.com/v1"
   export API_KEY="YOUR_API_KEY"
   ```

   **Method 4: Via Command Line Parameters (Highest Priority)**
   ```bash
   # Only change model (keep provider unchanged)
   siada-cli --model gpt-4o-mini
   
   # Change both model and provider
   siada-cli --model gpt-4o-mini --provider default
   
   # Only change provider (keep model unchanged)
   siada-cli --provider default
   ```

   > **Important Notes:**
   > - Model/provider priority: command line parameters > `SIADA_MODEL` /
   >   `SIADA_PROVIDER` > `~/.siada-cli/conf.yaml` > bundled defaults.
   > - Non-empty `BASE_URL` and `API_KEY` override the corresponding stored
   >   credentials. Both are required to sign in without the configuration prompt.

When using Siada through chrome-acp, selecting a model saves it to
`llm_config.model` in `~/.siada-cli/conf.yaml`. New sessions and agent restarts
use the saved model. Other configuration fields and comments are preserved.
If saving fails, the model switch reports an error and the current model stays active.

### Automatic Recovery from Corrupt Text

For `lpai-glm-5.3`, Siada checks completed text responses with the configured
fast LLM. Reasoning-only responses are retried when the reasoning is judged
corrupt; responses containing both reasoning and an answer are retried only
when both are judged corrupt. A retry adds a fresh request marker after the
username in the system prompt's environment section and keeps the original
request and completed tool results.

Siada allows two corruption retries, then reports an error if the output is
still corrupt. Rejected completed items are not saved to conversation history.
Both reasoning and answer text are held until the check finishes. A rejected
response's reasoning and answer are discarded together before display.
Tool-call responses pass through without this check. The checker accepts a
complete JSON verdict or one wrapped in a Markdown code fence, with strictly
validated boolean fields. If checking fails, times out, or returns an invalid
verdict, Siada holds the original response and checks it once more without
regenerating the answer. If both checks fail, Siada reports an output validation
error and does not display or save the unvalidated response. Large responses
are sampled for checking; if buffering reaches its limit, streaming continues
without corruption recovery for that response.

To inspect rejected text, search `~/.siada-cli/logs/siada_cli.log` for
`[text-integrity] rejected output`. Each entry records reasoning and answer
samples as JSON, their original character counts, and whether sampling occurred.
These samples contain model output and match the text sent to the checker.
The accompanying `corrupt response` entry records the attempt and action:
`retry` uses a fresh environment marker and exponential backoff, waiting
5 seconds before the first retry and 10 seconds before the second.
`raise` means the corruption retry limit was reached.

### Forking a Conversation

Use `/fork` to create and switch to a new session inheriting the current
conversation, or `/fork <session_id>` to derive it from a saved session.
`/fork <index>` uses the current project's `/resume` list, and `/fork latest`
uses its latest nonempty saved session. The source must belong to the current
workspace.

The new session has its own ID and storage directory and retains conversation
history, compacted effective context, todos and goal state. Future turns write
to the new session; the source history stays available through `/resume`.
Forking captures saved conversation state and does not copy workspace files
or running sub-agent processes. This command is available in the terminal CLI.

### Goal Verification Limit

The `/goal` verifier stops automatic continuation when it has no actionable
`nextAction`, or when the maximum number of consecutive failed verifier turns
is reached. Configure the limit in `~/.siada-cli/conf.yaml`:

```yaml
goal:
  max_turns: 6
```

The default is `6`, and values below `1` are treated as `1`. Restart the CLI
after editing the file to apply the new limit.

A transient verifier system error automatically schedules
another goal turn. Two consecutive verifier system errors trigger a separate,
faster safety breaker. Internal follow-up turns, including background task
results, do not reactivate a blocked goal; a new user message does. When there
is a goal to clear, `/goal clear` persists a hidden reminder in the session
history so the model knows not to resume it. If the history write fails, the
goal is still cleared and a warning is shown; the model may not receive the
reminder on its next turn.

To test Goal retry transitions, start the CLI with forced verification errors:

```bash
SIADA_GOAL_VERIFIER_FORCE_ERROR=1 siada-cli
```

Start a fresh Goal with `/goal <objective>`. Every verification attempt raises
an injected exception: the first schedules another goal turn, and the second
consecutive error stops automatic continuation with `blocked`. An existing Goal
may already have errors counted. Unset the variable and restart the CLI to
restore normal verification.

`/resume <id>` and `siada-cli --resume <id>` restore the goal status and current
todo list immediately. Resuming alone does not restart a blocked goal; your
next conversational message reactivates it and resumes verification. Internal
verification reminders remain hidden in the TUI. Todo lists that have already
been cleared or completed are not revived from older history.

Both resume paths also refresh the TUI's context usage immediately, without
waiting for another model request. The initial value is a local estimate of the
restored effective messages, not the full display history. Dynamic instructions
and tool schemas are not included until the next request is assembled; the next
model response updates the display with reported usage.

### External Model Configuration

If you need to configure custom external models (such as privately deployed model services), please refer to the [External Model Configuration Guide](./external_model_configuration.md). This document provides detailed information on how to configure and use external models, including:
- Model naming conventions
- API connection configuration
- Protocol mapping explanation
- Configuration examples

### Sub-agent Model Configuration

Sub-agents use the parent session's model and provider by default. To select
a different model, add this section to `~/.siada-cli/conf.yaml`:

```yaml
sub_agent:
  enabled: true
  llm_config:
    model: "gpt-4o-mini"
```

When `provider` is omitted, the sub-agent inherits the parent's provider.
If a configured provider is unavailable in this distribution, it tries the
parent's active provider and then `default`, which uses your configured
`BASE_URL` and `API_KEY`. Available explicit providers retain priority.

### Standalone Model Requests

Session titles, memory slugs/summaries, browser-skill classification/matching,
context compression, and image transcription use one Agents SDK model call
through Siada's `ModelProviderWrapper`. These auxiliary requests do
not start an Agent/Runner tool loop or write their prompts into the main session.
Providers retain their model-specific Chat Completions/Responses/vendor routing.

To select a separate model for fast helper requests, configure
`~/.siada-cli/conf.yaml`:

```yaml
fast_llm_config:
  model: "gpt-4o-mini"
  provider: "default"
  base_url: "https://gateway.example/v1"
  api_key: "YOUR_API_KEY"
  extra_headers:
    X-Application: "siada-fast-helpers"
```

`model` is required for this override. `base_url`, `api_key`, and `extra_headers`
are optional; omitted default-provider credentials use the normal runtime
configuration. Independent endpoint overrides require the `default` provider;
other providers must explicitly support request-local endpoint configuration.
Credentials and headers remain local to each request and do not change the main
model's configuration. Connections are reused and closed by the owning runtime,
not after each helper call. Without this section, the existing fast-model
selection policy is unchanged. This override applies to `fast_completion`
helpers, not to the separate MemoryAgent Runner configuration.

For Python integrations, `fast_completion` and `simple_completion` now return
the SDK `ModelResponse`, not a LiteLLM `choices` response. Use
`siada.provider.one_shot.extract_response_text(response)` for assistant text;
reasoning, refusals, and tool-call items are excluded. `one_shot_completion`,
`fast_completion`, and `simple_completion` use streaming transport by default
while still returning only the final `ModelResponse`, not an iterator. Pass
`stream=False` to explicitly use non-streaming transport. Standalone consumers,
including automatic and explicit context compression, default to streaming to
reduce long idle waits for a non-streaming body.
Failure/incomplete SDK events or streams without a final SDK response raise an
error instead of returning accumulated deltas. An explicit `timeout` still
limits the entire request, including stream consumption; streaming does not
guarantee that every timeout is avoided. Transport retries remain provider-specific.

### Agent Configuration (Developer Mode)

Edit `agent_config.yaml` to customize agent behavior:

```yaml
agents:
  coder:
    class: "siada.agent_hub.coder.code_gen_agent.CodeGenAgent"
    description: "General-purpose code development agent"
    enabled: true

llm_config:
  provider: "default"
  model_name: "claude-sonnet-5"
  repo_map_tokens: 8192
  repo_map_mul_no_files: 16
  repo_verbose: true
```

### Environment Variables

Set environment variables to configure behavior:

```bash
# Siada-specific settings (use SIADA_ prefix)
export SIADA_AGENT="coder"
export SIADA_MODEL="gpt-4o-mini"
export SIADA_THEME="dark"

# Unset environment variables in current terminal session
unset SIADA_MODEL
```

### Terminal Status Reporting (OSC 7501)

The interactive UI updates its OSC 0 session title and reports its state with the
[Program Status Protocol](https://www.superlogical.com/rex/docs/build/program-status)
(`OSC 7501`). Both use the UI's terminal output path and the same agent state.
The title shows the session name followed by Ready, Working, Waiting, Done, or
Error. In iTerm2, select **Session Name** under **Settings > Profiles > General >
Title** and allow applications to change the title; selecting Job Name shows
the foreground process instead.

| State | When |
| --- | --- |
| `idle` | Siada was just started or the turn was interrupted |
| `working` | A turn is in flight |
| `blocked` | Waiting for you: a tool prompt, a question, or sign-in |
| `done` | The backend reported that the turn ended successfully |
| `error` | The turn or the backend failed |

In automatic mode, Siada queries OSC 7501 support after attaching the UI input
listener. It reports only after a support reply; a DA1 response or timeout
without that reply disables OSC 7501 for the run. OSC 0 titles continue to work
independently. Eligible Windows terminals use the same probe. Pipes stay silent
unless reporting is explicitly forced. Multiplexers must support or forward
both the query and reports to use automatic mode.

Sub-agents have separate `agents/<id>` records, up to 32 per snapshot. Updating
or completing a child never finishes the parent. Missing children are cleared,
and normal UI exit clears all records and the title. A stopped spinner alone
does not report completion, and a final input-ready event preserves errors and
interruptions.

```bash
export SIADA_PROGRAM_STATUS=0   # disable OSC 7501; keep OSC 0 titles
export SIADA_PROGRAM_STATUS=1   # force OSC 7501 without a support probe
```

When Siada runs inside Herdr, the pane state is additionally reported through
the Herdr CLI, which keeps Herdr's native agent lifecycle as the authority
there.

### Checkpoints Configuration

Siada CLI provides checkpoint tracking functionality to automatically save session states and enable recovery from previous points in your development workflow.

**What are Checkpoints?**
- Automatic snapshots of your session state after significant tool operations
- Includes conversation history, modified files, git state, API messages, and usage statistics
- Enables rollback to previous states and comparison between different points in time
- Automatic cleanup: keeps most recent checkpoints when limit is exceeded

**Enable Checkpoint Tracking:**

   **Method 1: Command Line Parameter**
   ```bash
   # Enable checkpoints when starting CLI
   siada-cli --checkpointing
   ```

   **Method 2: Environment Variable**
   ```bash
   # Enable checkpoints globally
   export SIADA_CHECKPOINTING=true
   siada-cli --agent coder
   ```

   **Method 3: Configuration File**
   
   edit `~/.siada-cli/conf.yaml`:
   ```yaml
   checkpoint_config:
     enable: true
   ```

**Checkpoint Usage:**
- Checkpoints are automatically created after tool operations like file edits and command executions
- Use `/restore <checkpoint_file>` to restore to a previous state
- Use `/undo <checkpoint_file>` to undo changes made by a checkpoint, restoring to the state before the checkpoint was created
- Use `/compare <checkpoint_file>` to see differences between current state and a checkpoint
  
**Storage Location:**
- Location: `~/.siada-cli/data/tmp/{project_hash}/checkpoints/{session_id}/`

**Maximum Checkpoint Files:**
- Default: 50 checkpoint files per session
- This limit ensures efficient disk space usage while maintaining sufficient history
- **Disable cleanup**: Set to 0 or negative value to disable automatic cleanup (keeps all checkpoints)

**Automatic Cleanup:**
- When checkpoint count exceeds max limit + 5, the system automatically deletes the 5 oldest checkpoints
- Example: With default limit of 50, cleanup triggers at 55 files and removes the oldest 5
- **Note**: Automatic cleanup is disabled when max_checkpoint_files is set to 0 or negative values
- This ensures disk space is managed efficiently while preserving recent work

### MCP Configuration

Siada CLI integrates MCP (Model Context Protocol) service to provide extended tools and resources for AI agents.

The MCP configuration loader reads JSON configuration sources only. MCP servers
provided by installed plugins are loaded separately by the plugin runtime.

**MCP Configuration File `~/.siada-cli/mcp_config.json`**

   Parameter descriptions:
   - `enabled`: Controls global/individual MCP server switches
   - `type`: Connection type (`stdio`/`http`/`sse`)

   Configuration file example:
   ```json
   {
      "enabled": true,
      "mcpServers": {
         "filesystem": {
            "enabled": true,
            "type": "stdio",
            "command": "npx",
            "args": ["-y", "@modelcontextprotocolserver-filesystem", "./"]
         }
      }
   }
   ```

**MCP Slash Commands**

   - `/mcp-server`: List all MCP servers
   - `/mcp-list`: List all MCP servers and their available tools

### .siadaignore Configuration

.siadaignore is a project-level configuration file used to inform Siada which files and directories should be ignored when analyzing the codebase. Similar to .gitignore, it uses pattern matching rules to specify files that should be excluded from Siada's context and operations.

**Note: This file needs to be created manually**

.siadaignore structure example
   ```bash
   # Dependencies
   node_modules/
   **/node_modules/
   .pnp
   .pnp.js

   # Build outputs
   /build/
   /dist/
   /.next/
   /out/

   # Testing
   /coverage/

   # Environment variables
   .env
   .env.local
   .env.development.local
   .env.test.local
   .env.production.local

   # Large data files
   *.csv
   *.xlsx
   ```

.siadaignore directory structure
   ```bash
   # .siadaignore file must be in the project root directory
   your-project/
   ├── .siadaignore
   ├── src/
   ├── docs/
   └── ...
   ```

## Usage Modes

Siada CLI supports two usage modes to meet different usage scenarios:

Interactive sessions use the Node.js terminal UI launched by `siada-cli`, with
an ACP-connected Python backend. The legacy Rich/prompt_toolkit interactive UI
is no longer supported. Non-interactive `--prompt` execution is unchanged.

To keep output in the terminal's native scrollback, launch:

```bash
siada-cli --no-alt-screen
```

Completed content is appended to terminal history. Long streaming replies also
append stable complete lines while the unfinished tail stays editable on screen.
Use the terminal's scrollbar or mouse wheel to read earlier output, select text,
and use its native copy/paste commands. Resizing, opening a picker, or switching
sessions does not erase or reprint already emitted history. The input, keyboard
pickers, and full conversation export remain available. Over SSH, use terminal
paste (often Ctrl+Shift+V or the Paste menu).
This mode disables alternate-screen rendering and mouse capture in nested views.
The UI-only `--no-alternate-buffer` option still uses the application message
viewport and permits mouse capture.

The default fullscreen interactive view keeps the composer at the bottom and scrolls conversation
history above it. The original Banner appears at the beginning of the history.
When a question scrolls above the viewport, it sticks to the first row while you
read its replies. The next question replaces it when that turn reaches the top;
scrolling upward restores the earlier question, then the Banner at the beginning.
Drafts and queued prompts do not become sticky questions.

With queued prompts, pressing Up on the first visual row of the composer recalls
all queued content in order before the current draft and cancels the backend's
pending queue while the current task continues. The input does not need to be empty.
On lower rows, Up moves the cursor; with no queued prompts, Up at the top navigates
input history.

Drag the thin scrollbar on the right to move through history, or click its track
to jump to a position. The drag continues when the pointer moves sideways and
ends when you release the mouse. Reaching the bottom resumes following new replies.
Use the mouse wheel or Ctrl+Up/Down to scroll three lines at a time, and
PageUp/PageDown to scroll one page (usually Fn+Up/Down on Mac keyboards).
Ctrl+Up/Down also works over SSH when the terminal forwards these keys, without
moving the draft cursor or navigating input history and completions.
Use Alt+Up/Down to jump between
user turns, Ctrl+G to open the user-message directory, and Ctrl+End or the bottom
hint to return to the latest reply. Reasoning labels preview the opening text,
and single-line commands display once without a disclosure control. Click reasoning,
file updates, or multi-line commands to expand their details. Reasoning opens on
the same background as user messages; collapsed titles have no permanent background.
Tool details use the same label without adding another action heading. Details expand into the conversation, and the
wheel continues to scroll conversation history. Click a pinned question to jump
to its full text in the history.
Consecutive tool calls appear as a summary with a tree of individual tools.
File updates and multi-line commands retain individual expand/collapse controls.
Drag across conversation text to select it; releasing the mouse copies the selected
text to the clipboard. A drag selects text without activating the tool under it.
You can start a drag in indentation, after a line, or on blank rows in the history;
the start snaps to a text boundary. Clicking blank space without dragging does not copy.
Single-clicking text establishes an empty anchor. Character dragging selects between
text boundaries, so moving to the next Chinese character selects only the preceding one.
Double-click message text to select a word, or triple-click to select its logical line.
Continue dragging to extend by words or lines, or Shift-click to extend the existing
selection. A vertical drag at the top or bottom edge scrolls the history; a horizontal
drag keeps it stationary. Wheel scrolling pauses automatic edge scrolling.
Selected text keeps its displayed version while new replies arrive and remains selected
when you scroll or resize. Esc clears it and returns to the current history.
Ctrl+C copies the selection if needed and clears it after confirmed clipboard delivery.
If copying fails or is only sent through OSC 52, the selection remains available.
The draft and the status, task, and sub-agent text below it support the same drag,
word, and line selection. Copy preserves the draft and insertion position; wrapped
drafts copy with their original logical newlines. Input borders, cursor, placeholder,
directory, and navigation controls are excluded. Empty selections are ignored.
Confirmation prompts use the same draft selection and copy behavior.
Dialogs such as `/status`, `/statusbar`, and `/editor`, along with bottom pickers,
also support drag selection and copying. Esc clears a selection
before closing the panel; dragging a picker row does not activate it.
While confirmation input or command suggestions are open, you can still use the
mouse to read, select, and scroll visible messages. Suggestions cover only their
displayed area; the keyboard continues to edit or confirm the input.
Clipboard writes time out and are cancelled when the view closes.
Local copies use the system clipboard, falling back to OSC 52 if it is unavailable.
SSH sessions attempt OSC 52 even when the terminal is identified as Unknown.
The status reports that text was sent, since terminal support and permission control acceptance.
Ctrl+Home returns to the Banner at the beginning.
Hover over a clickable heading, pinned question, directory entry, or return-to-latest
hint to emphasize it in the same neutral tones and see the click action in the bottom row. Moving away restores
its usual appearance. Hover feedback requires a terminal that reports mouse motion.
Reasoning and tool labels respond only within the displayed label's row and columns;
tree indentation and trailing blank space do not activate them.
With no selection or popup, Ctrl+C stops active work and discards queued prompts.
It shows a hint in the navigation row; press Ctrl+C again within one second to exit.
Other keys cancel this hint. With a draft, the first press clears the input instead;
Up restores its text and pasted attachments. Popups and task details consume Ctrl+C
to close before the stop/exit shortcut is used.

The UI uses the alternate screen buffer by default and restores the preceding
terminal screen on exit. Conversation history is browsed inside the app.
The UI executable's `--no-alternate-buffer` option redraws the same bounded
layout in the main terminal buffer. With an empty draft, Tab moves between Goal,
Todo, and Agents; Enter opens Goal or Agents and Esc returns to the input.
Todo gains focus through Tab. Up/Down browse its items; clicking the list or its
arrow indicators does not change focus or selection. Typing or pasting while
Todo is focused returns to the input and keeps the entered text.
Agents remain below the input. Todo is a read-only list; finished plans move into
collapsible `Plan completed` messages and disappear from the live list. The Goal
status bar stays visible after completion with frozen time and rounds until the
next user conversation. Its verification result remains in the conversation.
Goal appears above Todo with the objective and an English activity label, followed by
the current state (`active`, `blocked`, `paused`, or `complete`), elapsed active time
and verification rounds, for example `In progress (active · 1m 2s · 2 turns)`.
Narrow terminals shorten the objective first; the turn count can use `2t` for `2 turns`.
A round counts when verification starts, and verification time is included. Time
freezes when the goal is blocked, paused, or achieved; resuming a blocked goal
continues its accumulated time without counting the blocked wait. Interrupting a
turn — or quitting the CLI — pauses an active goal so the idle gap is not
counted; your next conversation message resumes it with its accumulated time and
failure count intact. Older saved goals initialize duration from their available
creation and last-update timestamps.
Verification updates that same row to `Verifying…` with the Thinking animation.
`Not achieved` records indicate whether work
continues automatically. Expand a record or open Goal to read the reason and next
action. New verification records survive session restoration, including archived
goals; older sessions without saved verification records retain their goal status.
`Automatic continuation stopped` means a new message is needed to retry.
`/goal clear` removes the live goal and displays `Goal cleared`.
Model, effort, theme, task, plugin, session, editor, and status-bar pickers keep
their existing controls inside the bottom pane, preserving the conversation and draft.
`/status` shows the model, agent, session ID, workspace, and project hash in a
compact bottom panel. Press Esc to close it.
`/effort` opens its settings immediately, including while the agent is running.
Effort commands bypass the message queue; selecting a level applies it to the next
turn. Effort still uses Left/Right to select a level. Tips sit immediately above the input:
shortcuts on the right and a separate centered return-to-bottom control.

### Mermaid Diagrams

Closed `mermaid` or `mmd` code blocks in terminal answers render as Unicode
diagrams, including Chinese labels. Supported types are flowcharts, state,
sequence, class, and entity relationship diagrams. Unclosed blocks, unsupported
syntax, and diagrams that exceed the available width or message height keep
their source text. Widen the terminal to display a diagram that did not fit.

Ask Siada to answer with a Mermaid code block, for example:

````markdown
```mermaid
flowchart LR
  A[Request] --> B[Validate] --> C[Result]
```
````

### Working Directory

By default, Siada CLI uses the directory where you run `siada-cli` as its
workspace in interactive and non-interactive modes. Launching from a Git
repository subdirectory keeps that subdirectory as the workspace.
Git-root discovery is still used by the existing `.env` loading logic.

To use another directory, pass `--workspace` or `-w`, or set `SIADA_WORKSPACE`.
Relative paths are resolved from the launch directory. The command-line option
takes precedence over the environment variable.

The directory argument is optional: `siada-cli -w` or `siada-cli --workspace`
explicitly selects the current directory, even when `SIADA_WORKSPACE` is set.

```bash
cd ./my-project/src
siada-cli
siada-cli -w
siada-cli -w --prompt "Inspect the current directory"
siada-cli --workspace ./another-project
siada-cli -w ./another-project --prompt "Inspect the project"
```

Sessions are associated with their workspace. To resume a session previously
created at a repository root, launch from that root or explicitly select it
with `--workspace`.

### Non-Interactive Mode

**Features:**
- One-time execution: Execute a single task and automatically exit
- Stateless: Does not retain session context
- Use cases: Automation scripts, CI/CD pipelines, single task execution

**Usage:**
```bash
# Use --prompt parameter to trigger non-interactive mode
siada-cli --agent coder --prompt "Fix login errors in auth.py"

# Combine with other parameters
siada-cli --agent coder --model claude-sonnet-4.5 --prompt "Create a REST API endpoint"
```

### Interactive Mode

**Features:**
- Continuous conversation: Maintains session state after startup, allows continuous dialogue
- Context memory: AI remembers previous conversation content
- Real-time interaction: Supports slash commands, editor mode, and other advanced features
- Use cases: Exploratory programming, complex tasks, development work requiring multiple rounds of dialogue

With saved API-key configuration, the input interface can become ready while
model libraries finish initializing in the background. A message sent immediately
after startup may briefly wait for that initialization.

Press **Ctrl+O** to switch between compact and expanded tool views. The compact
and expanded banners both show the agent and model without the provider.
Conversation exports use the same banner fields.

**Usage:**
```bash
# Start directly (defaults to interactive mode)
siada-cli --agent coder
```

**Interactive Process:**
```
> Create a user management API
[AI response...]
> Add data validation to this API
[AI response...]
> Write some unit tests
[AI response...]
```

### Task Execution and Blockers

The composer and keyboard shortcuts remain available. Page Up/Down, Ctrl+Up/Down,
Ctrl+Home, Alt+Up/Down and Ctrl+G open a conversation reader on the main screen.
Ctrl+O opens the reader with expanded or compact history. Press Ctrl+End to return
to live terminal output; Esc closes the directory first, then the reader. Returning
from the reader preserves the draft and does not interrupt a running reply.

The reader uses the current theme and reflows when the terminal is resized.
Previously printed terminal history keeps its original appearance. Switching
sessions opens the selected session in the reader; later terminal output includes
a session separator. Wide Mermaid diagrams support Ctrl+Alt+Left/Right in the
reader, and all horizontal pages are included in native terminal history.

To enable it by default, add this setting to `~/.siada-cli/conf.yaml`:

```yaml
ui:
  no_alt_screen: true
```

If a `ui` section already exists, add the key to that section. Use unquoted YAML
booleans. The default is `false`; `--no-alt-screen` always enables this mode.
Restart the CLI after changing the setting; no daemon restart is needed.

### Copy and Paste

Use the terminal's Paste command for text (commonly Ctrl+Shift+V on Linux/Windows
and Cmd+V on macOS). This also works over SSH because the terminal sends the text
to Siada. Large pastes appear as placeholders and expand when submitted.

Ctrl+V reads the clipboard on the machine running the UI, including images.
Text reads and copies use a bundled native backend on Linux, macOS and Windows;
Linux desktop users do not need to install `wl-paste` or `xclip` for text.
The desktop clipboard must be accessible: Wayland requires a supported
data-control protocol or XWayland. Image reads also prefer a bundled native
backend, which preserves dimensions and encodes PNG; Linux native image reads
support X11/XWayland. Existing platform tools are fallbacks. WSL uses the Windows clipboard
through PowerShell. Over SSH, Siada shows a hint to use terminal paste instead.
Clipboard failures appear below the input.

Ctrl+B copies the current input, expanding pasted-text placeholders. Local
desktop sessions use the system clipboard. SSH and tmux sessions request copying
through the terminal; native-copy failures also fall back to the terminal.
The terminal must allow OSC 52 clipboard writes, or tmux must support clipboard
forwarding. “Requested” means a request was sent, not that delivery was confirmed.

Press the middle mouse button to paste clipboard images or text into the active
input, using the same clipboard as Ctrl+V. Standalone single-line fields paste
text only. A selection is not required, and pasting does not submit the input.
The terminal must forward mouse events; modified middle clicks retain terminal
behavior. Mouse selection and Ctrl+C remain available for copying.

With selected text, right-click its message or input surface to copy. Confirmed
copies clear the selection; failed or unconfirmed terminal copies keep it available
for another right-click or Ctrl+C, without changing the reading position.
With no selection, an unmodified right-click pastes text into the active editable
input on local Linux, macOS and Windows sessions. SSH and recognized VS Code
terminals use the terminal's Paste command instead. If you type, paste from the
terminal, switch sessions or leave the input while a clipboard read is pending,
Siada discards that read. Modified right-clicks are ignored by Siada; use your
terminal's mouse override (often Shift+right-click) for its native menu.

### Exporting a Conversation

Use `/export [filename]` to save the full conversation as a `.txt` file in the
working directory. The export uses the current TUI layout, terminal width,
language, tool grouping, and compact/expanded state, including blocks expanded
individually. Markdown, code, tables, and file diffs use the same rendering as
the conversation view. Text files retain spacing and symbols; terminal colors
and interactive controls are not embedded.

### Autonomous Execution

Hook feedback appears in its own message block, for example
`Hook · PreToolUse · Notice`. Tool-call blocks and turn stops use the labels
`Blocked` and `Stopped`. Hook notices remain visible in compact mode, and
conversation exports retain their hook event and status.

See [Plugin hooks](HOOKS.md) for pre-turn context injection, UI-only notices,
timeouts, failure policies, and a current-time/session-duration example.

Siada executes tools directly within the requested task scope by default
(YOLO mode). The coding agent has no interactive question tools or question
panel. Progress and results use ordinary assistant messages; you can send
additional instructions while the agent works.

All `run_subtask` modes (normal, forked, background and recursive) are
unattended. Subtasks report unresolved blockers to the calling agent.

### Browser Context in ACP Conversations

When a browser client supplies a leading `<browser-context>` preamble, the ACP
runtime separates it from the user's literal input. A turn with both page context
and browser-skill experience suggestions reaches the agent as three independent
user-role input items: `<user_input>` containing the user's message, a
`<system-reminder>` containing page context, and another containing experience
suggestions. Missing context items are omitted; ordinary prompts retain their
existing input shape.

These reminder tags mark low-trust runtime context, not a system wire role or
additional authorization. The context items are saved with the turn but hidden
from history replay. `@file` expansion processes the user's message without
merging the context items back into it.

## Daemon and Scheduled Tasks

### Daemon Process

Siada CLI automatically starts a background daemon process when launched. The daemon handles proactive tasks such as code analysis and scheduled job execution.

**Stop and check daemon status in non-interactive mode:**
```bash
# Stop the daemon
siada-cli --stop-daemon

# Check daemon status
siada-cli --daemon-status
```

### Scheduled Tasks (Cron Jobs)

You can set up scheduled tasks by simply telling Siada in natural language. The daemon will automatically manage execution.

**Examples:**
```
> Every day at 9:30 AM, compile the code according to the xxx document
> Run the test suite every day at 2:00 AM
```

Siada will configure the appropriate cron job and confirm the schedule with you.

Each cron execution owns its model provider and releases its async clients before
the task's event loop closes. Native Chat clients are not reused between cron
executions, and providers used by interactive or IM sessions are left untouched.
Main agents, recursive sub-agents, model overrides, and built-in model helpers
share a provider pool on the same runtime event loop, not across loops. ACP,
each IM controller loop, legacy TUI, and temporary `/btw` or vision-bridge loops
use separate pools. This ownership applies to native Chat and default Responses
clients. Runtime shutdown stops new work, cancels and drains remaining tasks and
streams, then closes its providers on their owning loop before closing the loop.
Exiting an individual agent does not close a sibling's shared clients.
After upgrading, stop the existing daemon with `siada-cli --stop-daemon` and
launch Siada CLI again so scheduled tasks use the updated runtime.

## Command Line Options

```bash
# Use a specific agent
siada-cli --agent coder
# Supports abbreviations
siada-cli -a coder

# Non-interactive mode with a single prompt
siada-cli --prompt "Fix authentication errors in login.py"
# Supports abbreviations
siada-cli -p "Fix authentication errors in login.py"

# Use a different model
siada-cli --model claude-sonnet-4.5

# Set color theme (dark by default; legacy auto also uses dark)
siada-cli --theme dark

# Enable verbose output
siada-cli --verbose

# List all available models
siada-cli --list-models
siada-cli --models

# Enable checkpoint tracking (for session recovery)
siada-cli --checkpointing

# Daemon management (non-interactive)
siada-cli --stop-daemon     # Stop the background daemon
siada-cli --daemon-status   # Show daemon status

## Version Check and Update
siada-cli --just-check-update  # Check version only, without executing update
siada-cli --upgrade            # Upgrade to the latest version immediately
siada-cli --check-update       # Check and prompt for updates on startup (enabled by default)

```

## Slash Commands

In the CLI, you can use slash commands for additional functionality:

- `!<command>` - Execute a single shell command without switching modes
- `/model` - Show model selector or switch model (`/model <model_name>`)
- `/editor` or `/edit` - Open editor for multiline input
- `/init [--force]` - Analyze the project and create a tailored siada.md file
- `/diff` - View the project's Git changes, including untracked files, independently of checkpoint tracking
- `/compact` - Compact conversation context; the terminal UI displays message counts and the number removed as tree branches below the compaction status. The activity indicator shows compaction only while it runs and returns to model reasoning when it finishes.
- `/restore <checkpoint_file>` - Restore session state from a checkpoint file (requires checkpoint tracking enabled)
- `/undo <checkpoint_file>` - Undo changes made by a checkpoint, restoring to the state before the checkpoint was created (requires checkpoint tracking enabled)
- `/compare <checkpoint_file>` - Compare current state with a checkpoint file to see differences
- `/context-file-refresh` - Refresh `SIADA.md` and `AGENTS.md` context files and show a content overview
- `/rule-status` - Show the discovered `siada_rule.md` hierarchy and its configuration
- `/status` - Display current session status (model, agent, session ID, and workspace)
- `/lang` - View current language configuration
  - `/lang zh` - Switch to Chinese
  - `/lang en` - Switch to English
- `/exit` - Exit the application

In the terminal UI, `/status`, `/help`, and `/diff` can run while the agent is responding.
They do not interrupt the response or become model input. Commands that change
the session, such as `/clear` and `/model`, wait until the active turn finishes.

Use `/diff` without arguments to open the changed-file list for the current
project's real Git repository. On terminals at least 56 columns wide, the list
docks beside the conversation in a pane up to 80 columns wide and never wider
than half of the terminal (narrower when space is tight); on narrower
terminals or in native-scrollback mode it opens as a full-height panel. It shows
the same tracked changes as `git diff` (unstaged changes), plus non-ignored
untracked files. Staged-only changes are not included. The command also works
when checkpoint tracking is disabled or no checkpoints exist.

In alternate-screen mode the pane also has a pointer handle: hovering the
transparent strip along the terminal's right edge highlights it, and clicking
there opens the pane. Once the pane is docked, its left edge becomes a drag
handle. Drag it to resize the pane, which stays at least 60 columns wide and
never wider than half of the terminal, and click the chevron in the middle of
that edge to collapse the pane again.

While the working tree is shown, the pane watches the workspace and refreshes
automatically after file edits, new or deleted files, and `git add` / `git
commit` index changes. The file list, line counts, and any expanded patches are
updated in place. The watcher is active only in working-tree scope; a commit
snapshot stays static until you press `w` to return to the live tree. Run
`/diff` again if you need a manual refresh.

Each row shows its status (`M` modified, `A` added, `D` deleted, `R` renamed),
the path, and `+N`/`-N` counts. Click a row, or select it and press `Enter`, to
load and expand that file's patch. Click `Expand all (a)` in the pane header to
expand every file in the current working-tree or commit view; once all files
are expanded, the action changes to `Collapse all (z)`. These actions apply to
the current file list: new files discovered by working-tree refresh stay
collapsed, existing open patches stay open, and the header returns to
`Expand all (a)`. Click it again to include the new files. After collapsing and
refreshing, expanding again loads the latest content rather than stale patches.
The header action stays visible in narrow panes. Patch lines are not wrapped:
use `←`/`→` to scroll horizontally (`Shift` scrolls faster), or drag the horizontal scrollbar
that appears when a line is wider than the pane. Use the arrow keys or `j`/`k`
to select a file, `a`/`z` to expand or collapse all, and
`PgUp`/`PgDn`/`Home`/`End` to scroll vertically. Press `Esc` to return to the
conversation and `q` to close the pane. A file whose patch exceeds the per-file
display limit shows an error inside the pane without affecting the rest of the
list. Run `/diff` again to read the latest changes.

Below the file list, the pane shows the latest 100 commits in a history section,
separated from the diff body by a full-width horizontal rule. The left edge draws
a compact swimlane graph: linear history stays on one lane, while merge commits
open additional lanes and close them again at the common ancestor. A pinned
`Working tree` row sits at the top of that section. Select it and press `Enter`,
click it, or press `w` to return to the working-tree changes at any time. Use
`Tab` to switch between the file list and history. In history, `↑`/`↓` or `j`/`k`
choose the working tree or a commit, and `Enter` (or a click) shows that
selection's changed files above. `Esc` moves from history back to the file list
before it returns focus to the conversation.

Click the `▾ History` title or press `h` to collapse the history into a single
`▸ History` bar at the bottom; click that bar, press `h`, or press `Tab` to
expand it again. Collapsing returns the history height to the diff body, so more
files and patch lines stay visible.

For server-managed models with pricing data, `/model` appends an estimated
busy-hour cost multiplier such as `¥ 1.0x` or `¥ 0.15x` to the model's existing note.
Free models keep their existing notes. Missing or unavailable pricing leaves
the existing note unchanged. Models configured with your own API key are unaffected.
The model list becomes available first; pricing loads in the background without
delaying startup. Reopen `/model` after pricing loads to see the updated notes.

### Shell Mode Usage Guide

Siada CLI provides two ways to execute system commands:

#### Method 1: Use `/shell` to switch to shell mode
Switch to persistent shell mode where you can continuously execute multiple system commands:

```bash
> /shell
# After entering shell mode, you can execute multiple commands
ls -la
cd my-project
npm install
git status
# Use exit or quit to exit shell mode
exit
```

Use the `!` prefix to execute a single system command from the prompt:

```bash
> !ls -la
> !git status
> !npm run dev
```

After the command finishes, the prompt returns to the conversation. The `/shell` command for persistent shell mode is disabled in this build.

### Language Configuration

**coder agent** supports language switching in **interactive mode** using slash commands

```bash
# Default language is English
# Display current language
/lang

# Switch current session language to Chinese
/lang zh
/lang zh-CN

# Switch current session language to English
/lang en
```

## Agent Types

### Code Generation Agent (`--agent coder` / `-a coder` / `--coder`)
General-purpose code development agent for creating new features, fixing bugs, refactoring code, and implementing functionality (including frontend tasks) in various programming languages.

### Custom Agents (`.agents/agents/`)
In addition to the built-in agent types, you can define your own named sub-agents in Markdown files under `.agents/agents/` (or `~/.siada-cli/agents/`). Each definition carries its own system prompt plus `tools`, `skills`, `mcpServers`, `background` and `effort` settings, and the main agent delegates to it through `run_subtask`. See the [Custom Agents Guide](./USER_AGENTS.md) for the file format, field reference, priority rules and examples.

For a general-purpose sub-agent, use `"agent": null`. Stringified null or empty
placeholders also select the general-purpose agent unless an existing custom
agent has that exact name. Unknown nonempty names still return an error.
Tool calls also tolerate stringified nulls in nullable numeric and array
parameters, and in `run_cmd.cwd` and `fact_store.category`. Memory text, search
text and file contents retain literal strings such as `"null"`.

Each managed agent has a stable ID, parent ID, isolated model context and its own
model configuration. File-backed sessions persist these together with display
history and pending input. Context compaction preserves admission identities and
does not restore compacted input through later SDK saves.
Identical message content is not merged, including repeated messages in inherited
(`fork`) history.

The agent controls sit **below the input box**. Click an ancestor in the path or
a peer in the horizontal row to switch the conversation and input target.
**Browse** (the chevron on narrow terminals), or `/agents`, opens a bounded
hierarchy browser above the input. Clicking a node only browses; **Switch to**
or Enter confirms the target. Arrow keys browse levels and peers; Esc closes
the browser without stopping work. Switching preserves each agent's draft and reading
position. Text submitted to a busy child is queued for its next model request;
if the current turn finishes first, a follow-up turn consumes it. Only text input
and the model command are supported in a child conversation.

Selecting a child immediately opens any history already received while its live
connection is confirmed in the background. During connection checks, or after a
timeout or disconnection, history remains readable and controls are unavailable.
Use **Retry** (`↻` on narrow terminals) to reconnect. A child with no cached history
shows a loading or failure notice until history arrives. Connection and operation
notices use the shared tip row above the input, aligned right in presentation mode.
Switching never stops the child's work.

`/resume` also works while viewing a child: it opens or restores the main
session through the host. After restoration, **Browse** lists that session's
saved children so you can return to their histories and continue their work.

If a successful connection reply arrives after the timeout, the view reconnects
automatically while you remain on the same child and have not retried or changed
sessions. A reply from an earlier selection never changes your current target.
Reasoning updates are grouped into short intervals; completed text is shown
immediately.

Each child has a short role name and a stable hierarchy number, such as
`1 Backend` and `1.1 Runtime`. The parent can supply `display_name` to
`run_subtask`; task instructions remain in the conversation. Peers stay in
creation order across turns and resume, and closed numbers are not reused.
Older sessions receive fixed numbers when first loaded. Managed agents appear
only in the new navigation; older delegation records remain accessible separately.
The status bar uses one terminal row and omits secondary fields when space is limited.

**Browse**, or `/agents`, displays all registered agents in one vertical tree
with the main agent fixed at the top. Use the mouse wheel or PageUp/PageDown to
scroll; arrow-key navigation keeps the selected node visible.
A deeper conversation retains the root peer row below the input. Click a node to
browse it, then press Enter or click **Switch to** to change the input target.
The tree shows parent relationships and
live state; future agents appear after registration, and task dependencies require
explicit scheduling information rather than being inferred from nesting.

The navigation bar stays hidden while only the main agent exists. Registered
children, including restored history, make it visible. Give children a role name
such as `Alpha`, without a number; the runtime adds each stable hierarchy number
once and normalizes older names that already include it.

After switching to a child, type messages directly to give it additional
instructions. With an empty input, press **Ctrl+C** to stop only that agent's
current turn; its parent and other descendants continue independently.
If the input contains an unsent draft, Ctrl+C clears the draft first.
In the browser, Ctrl+C dismisses the browser. `/agent parent` returns to the parent.
A parent cannot implicitly restart an agent stopped by the user; direct user
input can continue it. Stopping the root turn preserves independent child work;
ending the process unloads the whole runtime.

In a child, `/model` opens the selector and `/model NAME` changes only that
agent's persisted selection. An active turn retains its original model; the
management bar shows the pending model for the next turn. The root `/model`
command keeps its existing default-setting behavior.

After `/resume` restores the root session, `/agents` lists its recorded children.
Selecting one restores its identity, parent relationship, model configuration
and context without starting work. Submit new text to continue. A turn interrupted
by process exit requires explicit continuation. Closed children cannot be restarted.
Only one process can activate the same persisted agent tree at a time.

Model-side `manage_agent` supports `list`, `send`, `message`, `wait`, `interrupt`
and `close`, with descendant-only authorization. A normal `send` rejects a busy
agent; `message` queues context without starting an idle agent. A wait timeout
leaves work running. Agent IDs identify conversations; background task IDs identify
notification receipts. Controls follow `sub_agent.enabled` and the existing
recursive-delegation policy. Nested-parent notifications are persisted and consumed
on the parent's next turn; an idle nested parent does not start automatically.

For GPT-6 and later models (including the `astra` alias), the system prompt
requires you or applicable `SIADA.md`/`AGENTS.md`/skill instructions to explicitly
request sub-agents, delegation or parallel agent work. For example: “Use the reviewer
agent to review this diff.” A matching agent description alone does not request
delegation.

## Examples

### Activate Virtual Environment (Developer Mode Only)
First, enter the siada-cli project directory and activate the virtual environment:

```bash
# Enter project directory
cd ~/path/to/siada-cli

# Activate virtual environment (recommended method)
source $(poetry env info --path)/bin/activate

# Or use Poetry run (no need to activate environment)
# poetry run siada-cli
```

### Usage Examples

After activating the environment, you can choose between interactive mode or non-interactive mode to interact with AI agents.

**Interactive Mode:**

```bash
# Enter project directory
cd my-project/

# Start interactive mode
siada-cli --agent coder

# Then you can input prompts in the interactive interface
> Create a REST API server with user authentication using FastAPI
# AI will respond and you can continue the conversation...
> Add logging functionality to this API
```

**Non-Interactive Mode (One-time execution):**

```bash
# Execute a single task and exit (uses coder agent by default)
siada-cli --prompt "Create a user registration API"

# Specify a specific agent to execute tasks
siada-cli --agent coder --prompt "Fix authentication errors in login.py"
siada-cli --agent coder --prompt "Create a responsive navigation bar component using React and Tailwind CSS"
```

**Exit Virtual Environment (Developer Mode Only):**

```bash
# Exit virtual environment after use
deactivate
```

## Common Tasks

### Debug and Fix Code Issues

```text
> Analyze this error message and suggest a fix: [paste error]
```

```text
> Help me reproduce this intermittent bug that occurs during high load
```

### Code Generation and Development

The `edit_file` tool preserves LF/CRLF line endings when replacing or inserting
text. Added text uses the file's first line ending, or LF when none exists.
Untouched lines keep their original endings. Insertions preserve the existing
file's permissions, and new files keep the line endings supplied to `create`.

```text
> Implement a caching layer for the database queries in this service
```

```text
> Refactor this monolithic function into smaller, more maintainable pieces
```

### Frontend Development

```text
> Create a responsive dashboard layout with sidebar navigation
```

```text
> Add form validation to the user registration form
```

## Troubleshooting

See [Log correlation and rotation](LOGGING.md) for log locations, identifiers,
DEBUG settings, and rotation policies when diagnosing concurrent requests.

### Common Issues

**Command not found:**
If running `siada-cli` directly shows command not found:
- This is normal behavior in developer mode as the command is installed in the virtual environment
- Refer to examples to activate the virtual environment

For installed commands, run `uv tool update-shell` if you installed with `uv tool`.
After running an installer, open a new terminal so its PATH changes take effect.
The legacy `siada-browser setup` and `siada-cli --browser-setup` commands
return HTTP 404 for CLI releases without browser assets. Follow the
[browser installation guide](./browser-installation.md). For a custom download source,
use `siada-browser setup --base-url <release-directory>`; the equivalent CLI option
is `siada-cli --browser-setup --browser-base-url <release-directory>`.

**Model API errors:**
- Check your internet connection

**Legacy session migration reports `snapshot has no trustworthy history boundary`:**

- This is a local session-storage error. Older `/model` and resume paths could reset the saved snapshot boundary before migration.
- Switching models and resuming now preserve that boundary. If it was already reset, migration accepts a unique saved signature or an exact, unique match for the snapshot's final item in native history, retaining the snapshot plus its pending tail.
- Summary-only snapshots without a saved signature, ambiguous matches, and damaged snapshots still require manual recovery. Back up the session directory before recovery; do not delete `api_messages.json` or guess `last_index`, as this can restore discarded context or omit recent messages.

**Model response stream ended without a final response:**

The stream ended without its terminal response event, even if some text was
already displayed. Siada retries up to twice when only lifecycle events have
arrived. Once text, reasoning, or tool events have been exposed, it reports the
failure without replaying the request. Check displayed content and tool results
before retrying. The error shows the actual log path (normally
`~/.siada-cli/logs/errors.log`; `SIADA_CLI_LOG_DIR` can override the directory).
Diagnostics include the model, response ID, last event, and output exposure.

**Installation issues:**
- Ensure you have Python 3.12+ installed
- Install Poetry using the official installation method
- Try removing `poetry.lock` and re-running `poetry install`

**Agent not working:**
- Check if the agent is enabled in `agent_config.yaml`
- Verify the agent class path is correct
- Use `--verbose` flag to see detailed output

**DOCX conversion fails with `FileConversionException` / `UnicodeDecodeError`:**

DOCX files containing links or images can fail when `openhands-aci 0.3.3` is
installed with `markdownify 1.x`. The final UTF-8 error can hide the earlier
conversion error. Siada constrains `markdownify` to a compatible version.
For a developer checkout, run `poetry install` with the committed lockfile,
then restart Siada and retry reading the document.

**Markdown file-edit display:**

Completed Markdown string replacements display as line diffs in both compact and expanded views, including resumed sessions. Embedded code blocks and blank lines are preserved. Incomplete edits remain in the tool text view until the stream finishes. Older unfenced display text with ambiguous `with:` separators falls back to the text view instead of showing a guessed diff.

**Patch context mismatch (`Invalid Context` / `Invalid EOF Context`):**

Native patch failures return recovery guidance:

- Old and context lines must match complete lines in the current file. The
  matcher does not interpret JSON fields or line fragments.
- Read the target region again and generate a patch from the current text.
  Exclude reader line numbers and truncation markers; do not repeat an unchanged
  failed patch.
- Matching tolerates leading/trailing whitespace and common Unicode punctuation
  or space differences while preserving untouched text. Different values and
  JSON formatting are not equivalent.
- Each native operation is validated before its writes. A batch is not a
  transaction: failed operations do not roll back successful ones, and the SDK
  may attempt later operations. Check each result and the current files before
  retrying.

For more detailed troubleshooting, check logs and use the `--verbose` flag for additional debug information.
