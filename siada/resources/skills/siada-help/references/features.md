# Siada Feature Reference

Per-model overrides are stored in `~/.siada-cli/models.json`. Displayed costs
are local estimates; USD list prices use a fixed 7.0 CNY per USD conversion.

## Running siada

- `siada-cli` — start the interactive terminal UI, which connects to the Python agent over ACP
- `siada-cli "message"` — start the UI and submit `message` as the first turn once startup/login
  finishes; slash commands work too (`siada-cli "/goal Fix the failing tests"`). Quote messages
  containing spaces and use `-- "MESSAGE"` when the message starts with `-`
- `siada-cli -p "task"` / `--prompt` — non-interactive: run one task and exit. Keeps session
  history and supports `--resume`, prints progress, checkpoints stay disabled, and the exit code
  is non-zero on failure (`130` when interrupted)
- `siada-cli -w [DIR]` / `--workspace` — select the working directory. It defaults to the launch
  directory, not the Git root; omit `DIR` to pin the current directory. `SIADA_WORKSPACE` sets the
  same value and the CLI flag wins
- `siada-cli --resume <session_id> ["message"]` — resume a saved session, optionally with an
  initial message
- `siada-cli --no-alt-screen` — append output to native terminal scrollback. To enable it by
  default, set `ui.no_alt_screen: true` in `~/.siada-cli/conf.yaml` and relaunch the CLI
- A positional message cannot be combined with `-p`/`--prompt`

## Terminal UI

- **Conversation history** opens in the alternate screen by default. Use `Ctrl+G` to browse user
  messages, `Alt+Up`/`Alt+Down` to jump between turns, and `Ctrl+End` to follow the latest reply.
  In native scrollback mode, use the terminal's own scrollback and mouse selection. `Ctrl+G` and
  `Page Up`/`Page Down` open a keyboard-driven reader, and `Ctrl+End` returns to live output.
- **Queued prompts** can be recalled with `Up` from the first visual line of the input box. Siada
  puts the queued text before the current draft and removes it from the queue while work continues.
- **Clipboard** support includes selecting conversation text, draft text and dialog text to copy.
  Local `Ctrl+V` reads clipboard text and images. Over SSH, use the terminal's Paste action for
  text. Terminal clipboard writes over SSH require OSC 52 support.
- **Export** saves the full conversation with the current terminal layout and expansion state.
  Run `/export [filename]` to write a `.txt` file in the workspace.
- **Status bar** fields include cost, average output speed, first-output latency (`ttft(p90)`),
  and session-wide cache hit rate (`hit:`) for the agent you're viewing. Use `/statusbar` to
  select fields. Cache rates are weighted by input tokens across recorded runs.
- **Terminal status** updates compatible terminal titles with the session name and current state.
  Terminals that answer the OSC 7501 capability probe also receive program status for the main
  agent and its sub-agents. Set `SIADA_PROGRAM_STATUS=0` to disable those reports while keeping
  title updates, or `SIADA_PROGRAM_STATUS=1` to force reporting.

## Conversation & Coding

- **Write and edit code**: describe what you need — siada writes code, makes edits, and fixes bugs
- **Read and explain code**: ask siada to explain the logic or meaning of any code snippet
- **Run terminal commands**: siada can execute shell commands and return the output
- **File operations**: create, edit, view, and search files
- **Side questions**: use `/btw <question>` to ask a quick question without polluting the main conversation history
- **Autonomous execution**: tools run directly within the scope of the task you give — there is no
  interactive approval or follow-up-question panel. You can keep typing while the agent works: new
  messages are queued for the next turn, while `/effort`, `/status`, `/help` and `/diff` act immediately
- **Diagrams in answers**: a closed `mermaid` or `mmd` code block renders as a Unicode diagram
  (flowchart, state, sequence, class, entity-relationship); wide diagrams pan with the `◀`/`▶`
  arrows shown below them

## @ File References

Use `@filename` in conversation to bring file content into context:

```
@main.py what's wrong with this function?
@src/ give me an overview of this directory
```

Supports files and directories. Escape spaces in a path, for example `@docs/release\ notes.md`.
Email addresses and package references in npm deprecation warnings stay as text when pasted.

## Todo List Tracking

While working on multi-step tasks, siada can maintain a visible todo list showing what it's planning to do, what's in progress, and what's done. This is model-driven (siada decides when to create/update it) and is displayed live in the UI as work progresses.

- `/todo-task` — re-display the most recent todo list (useful if the todo panel was closed and you want to bring it back)
- The list is saved with the session, so `/resume` restores the current todo state together with the conversation

## Standing Goal (/goal)

`/goal <objective>` sets a standing goal for the session and immediately hands the objective
to the agent as the first real turn — it's not a silent background flag flip, it actually
starts work. An independent verifier checks after each conversation turn whether the goal has
been met. If it has not, the agent can continue automatically using the verifier's feedback.

- `/goal <objective>` — set a new goal, overwriting the current one regardless of its status
  (no need to `/goal clear` first)
- `/goal clear` — remove the current goal entirely
  (if the hidden reminder cannot be saved to session history, the goal is still
  removed and a warning is shown)
- Automatic continuation stops if the verifier has no actionable `nextAction` or
  reaches the limit for consecutive not-yet-achieved verdicts. Set
  `goal.max_turns` in `~/.siada-cli/conf.yaml` (default: `6`) and relaunch the
  CLI to apply it. Two consecutive verifier system errors block the goal
  independently of this limit.
- There is no `/goal complete`, pause, resume, or status subcommand by design: completion is
  judged only by the verifier, never self-declared. A completed goal keeps its frozen status bar
  until your next conversation archives it, and a blocked goal (auto-tripped after repeated
  verifier failures) is automatically reactivated as soon as you send your next conversational
  message, not by internal retry or background-task feedback turns.
- Every time a goal is set or cleared, whatever goal it replaces is archived to
  `<session_dir>/goal_history.jsonl` first, so nothing is silently lost.
- The status bar shows the objective plus state (`active`/`blocked`/`paused`/`complete`), elapsed
  active time and verification rounds, and switches to `Verifying…` while the verifier runs.
  Time is frozen once the goal is blocked, paused or complete.
- Expand a verification record or open the Goal panel to read the verifier's reason and next action.
- Interrupting a turn or quitting the CLI pauses an active goal so the idle time is not counted;
  your next message resumes it with the accumulated time and failure count intact.
- Verification records stay in the conversation and survive `/resume`, including for archived goals.
- `/resume <id>` (and `siada-cli --resume <id>`) restore goal state and the current todo list.
  Resuming alone does not restart a blocked goal — your next message does.
- Use `siada-cli -p "/goal Fix the failing tests"` to start a goal non-interactively.
  The CLI prints progress, verification rounds, verdicts, and elapsed time. A resumed goal
  that ends blocked exits with code `1`.

## Built-in Slash Commands

Type `/` in the input box to trigger — no configuration required:

| Command | Description |
|---------|-------------|
| `/model` | Open model selector (UI picker in UI mode, text list in terminal mode) |
| `/model <name>` | Switch to the specified model and persist to `conf.yaml` |
| `/effort [level]` | Show the current model's supported reasoning levels or set one in `conf.yaml`. The selector opens during a running turn and changes apply on the next turn |
| `/thinking [on\|off]` | Show, enable, or disable thinking/reasoning for the current model, persisted to `conf.yaml` (`llm_config.enable_thinking`). `off` is an absolute switch: it wins over any effort level or thinking-token budget |
| `/theme [dark\|light]` | Show or switch the UI color theme, persisted to `conf.yaml` (`ui.theme`). Defaults to `dark`; legacy `auto` uses `dark` without detection |
| `/status` | Show current status (model, agent, session ID, workspace, project hash) in a bottom panel; Esc closes it. Also available while the agent is responding |
| `/clear` | Clear conversation history and start a new task |
| `/compact` | Reduce the context footprint of the conversation. Also works immediately after `/resume` |
| `/btw <question>` | Ask a quick side question without polluting the main conversation |
| `/export [<filename>]` | Export the full conversation with its current terminal layout to a `.txt` file |
| `/share` | Share the current session as a web link served by the browser-addon proxy (see Browser Add-on & Session Sharing) |
| `/editor` | Open an external editor to compose a prompt |
| `/memory [enable\|disable]` | Show or toggle the memory subsystem for the current workspace |
| `/web [enable\|disable]` | Show or toggle the web search tools (`web_search`/`web_fetch`) |
| `/lang en` / `/lang zh-CN` | Switch the language of AI responses (`preferred_language`) |
| `/language [en\|zh-CN]` | Switch the terminal UI language (English/中文) and save it to `~/.siada-cli/ui-config.json`. Separate from `/lang`, which controls AI response language |
| `/goal <objective>` | Set a standing goal; the agent starts working immediately and a verifier checks completion after each turn |
| `/goal clear` | Remove the current standing goal |
| `/init` | Analyze the project and generate a tailored `SIADA.md` context file |
| `/rule-list` | List all loaded hierarchical context rule files |
| `/rule-init` | Create an empty `siada_rule.md` file |
| `/rule-show` | Display the combined hierarchical context content |
| `/rule-refresh` | Refresh hierarchical context content |
| `/rule-status` | Show hierarchical-context status (config, discovered rule files, content size) |
| `/rule-global-add` | Append a memory entry to the global rule file |
| `/context-file-refresh` | Refresh `SIADA.md`/`AGENTS.md` context files and show a content overview |
| `/task-list` | View pending tasks discovered by the proactive agent |
| `/todo-task` | Re-display the most recent todo list in the UI |
| `/skill-list` | List all available skills |
| `/skill-reload` | Reload skills (clear cache and rediscover) |
| `/plugin` | Manage skills/plugins: discover, install, disable, remove, browse marketplace, validate |
| `/mcp-server` | List MCP servers and their connection status |
| `/mcp-list` | List all MCP servers and the tools they expose |
| `/lark-auth` | Authenticate with the Lark MCP server via OAuth 2.0 |
| `/lark-status` | Show Lark MCP authentication status |
| `/lark-refresh` | Manually refresh the Lark MCP access token |
| `/migrate-detect` | Detect migratable config/skills/context from Claude Code or Codex |
| `/migrate-import` | Import config/skills/context from Claude Code or Codex into siada |
| `/agents` | Open the agent hierarchy browser (terminal UI) |
| `/agent parent` | Return from a sub-agent conversation to its parent (terminal UI) |
| `/fork [<session_id> / <index> / latest]` | Fork the current conversation (or a saved session in this workspace) into a new session |
| `/resume` | Resume a previous session |
| `/undo` | Roll back to a checkpoint |
| `/restore` | Restore files from a checkpoint |
| `/compare` | Compare files between the working directory and a checkpoint |
| `/diff` | Browse working-tree Git changes and commit history independently of checkpoints. Also available while the agent is responding |
| `/statusbar` | Toggle status bar item visibility (UI mode) |
| `/configure` | Reconfigure the provider API key or switch login method without restarting |
| `/logout` | Remove the stored provider API key configuration |
| `/exit` | Exit siada |
| `/help` | Show help for all commands (also available while the agent is responding) |

Note: `/shell` (persistent shell mode via slash command) is currently disabled in this build; use the `!<command>` prefix to run a one-off shell command directly from the prompt instead.

Note: on Lark/Feishu (IM) clients a subset of commands is intentionally unavailable — `/goal`, `/init`, `/task-list`, `/resume`, `/fork`, `/undo`, `/restore`, `/compare`, `/diff`, `/migrate-detect`, `/migrate-import`, `/lark-auth`, `/configure`, `/logout`, `/editor`, and `/exit`. Use the terminal UI for `/language`, `/agents`, and `/agent parent`.

## Git Changes and History (/diff)

Run `/diff` in a Git workspace with no arguments. The working-tree view includes unstaged tracked
changes relative to the index and non-ignored untracked files. It refreshes as the workspace and
Git index change, and works with checkpoint tracking disabled.

- Use `Enter` or click a file to expand its patch. Press `a` to expand all, `z` to collapse all,
  and `Left`/`Right` to scroll a wide patch. Press `Esc` to return focus to the conversation
  or `q` to close the pane.
- Use `Tab` to move to the history of up to 100 commits. Select a commit and press `Enter` to
  inspect its changes. Press `w` to return to the live working tree, or `h` to toggle history.
- On alternate-screen terminals at least 56 columns wide, the pane docks on the right. Click
  the terminal's right edge to open it, drag the docked pane's left border to resize it, and click
  the chevron on that border to collapse it. Narrow terminals and native scrollback use a
  full-height panel.

## Models & Providers

- `/model` opens the model selector. The catalog comes from the active provider: it is fetched at
  startup and cached on disk for seven days, and a failed refresh falls back to the cached copy or
  the built-in defaults
- Selecting a model in the main terminal conversation or Chrome ACP side panel saves
  `llm_config.model` to `conf.yaml` for new sessions and restarts. A failed save leaves the current
  model active. `/model` in a sub-agent conversation saves the choice for that sub-agent.
- `/effort` and `/thinking` tune reasoning. Supported levels depend on the current model and can
  be set per custom model through `effort_choices` in `~/.siada-cli/models.json`.
- Server-managed models with pricing data display an estimated busy-hour cost multiplier in
  `/model`. Pricing loads in the background. Reopen the selector to see it after it loads.
- `llm_config.vision_model` adds an image-capable bridge model for text-only main models.
- `fast_llm_config` in `conf.yaml` routes lightweight tasks such as session titles and memory
  analysis to a separate model. See `references/configuration.md`.

## Custom Commands (/command)

Create reusable prompt shortcuts using TOML files, triggered with `/command-name` in conversation.

**Locations:**
- Global commands: `~/.siada-cli/commands/`
- Project commands: `<project>/.siada-cli/commands/`

**TOML example (`~/.siada-cli/commands/git/commit.toml`):**
```toml
description = "Generate a commit message from staged changes"
prompt = """
Generate a commit message for the following git diff:
!{git diff --staged}
"""
```

Trigger: `/git:commit`

Commands support: `{{args}}` argument injection, `@{filepath}` file embedding, `!{shell command}` output injection.

## Hierarchical Project Context

siada can build and maintain a layered understanding of a project:

- `/init` analyzes the project and writes a tailored `SIADA.md` (and honors an existing `AGENTS.md`)
- `siada_rule.md` files (global and per-directory) let you pin persistent instructions/conventions that get combined into the agent's context
- `/rule-list`, `/rule-show`, `/rule-refresh`, `/rule-init`, `/rule-status`, `/rule-global-add`, `/context-file-refresh` manage and inspect this layered context

## Remote Control via Lark/Feishu

Beyond the local CLI, siada can be controlled remotely through a **Lark (Feishu) bot** — this is a separate feature from the generic MCP tool integration below: it turns Lark into another *entry point* for siada, not just a tool the agent calls.

- Message the bot directly (DM) or `@mention` it in a group chat; the message is forwarded to your local siada-cli and results stream back in real time
- Direct mode uses your own `lark.direct.app_id` and `lark.direct.app_secret` with the Lark WebSocket SDK. Legacy relay mode is not supported in this distribution.
- Configured under the `lark:` section of `conf.yaml`; see `docs/remote_control_lark.md` for the full setup guide
- `/lark-auth`, `/lark-status`, `/lark-refresh` manage the Lark **MCP** OAuth connection (a related but distinct piece — see MCP Tool Integration below)

## Browser execution trace

The browser Trace view is an execution inspector. It does not learn from runs,
keeps no trained or persisted model, and exposes no `browser_replay` control.
Its frames and timing help inspect the current run.

## Migrating from Claude Code / Codex

If you're switching from Claude Code or Codex, siada can detect and import your existing setup:

- `/migrate-detect` scans for migratable configuration, skills, and context files
- `/migrate-import` imports the detected items into siada's own config/skills/context locations

## Siada Journal (记事本)

Siada Journal is a personal notebook for work and life. Save experiences,
ideas and decisions; Siada helps organize them into topics, goals and reviews.

- **随手记**: capture notes, clarify missing information and revisit original sources.
- **笔记本**: collect related records into topics, grouped by tags.
- **目标**: develop plans and todos, track progress, and click **实现** to start
  a todo in **与 Siada 对话**.
- **回顾**: revisit experiences and progress by day, week or month.
- **Conversation**: ask Siada to retrieve saved context or revise topics and goals.

Generation depends on the notes; recording an intention or plan does not mean
the work is complete.

**Start:** enable the local page service (off by default) in `~/.siada-cli/conf.yaml`:

```yaml
client:
  enabled: true
  port: 4173
```

`client.port` sets the preferred local page port (default `4173`, range
`0–65535`); `0` selects an available port automatically. If the preferred port
is occupied, Siada also selects an available port.

Run `siada-cli --restart-daemon`, then `siada-cli --daemon-status`. Once services
are ready, open the displayed **URL** (the actual port may differ) and save your
first note in **随手记**.

**Skills:** siada-help provides the introduction; **siada-journal** handles
retrieval, supported topic/goal updates and tag relationship changes.
Create records and manage todos through the Journal page.

## Proactive Features

siada monitors your work in the background and can:

- **Daily task summary**: generate a task-progress report starting at a scheduled time (default `06:00`, staggered), optionally pushed to configured IM controllers (e.g. Lark) starting at `daily_im_send_time` (default `08:30`)
- **Proactive suggestions**: periodically analyze work status during work hours and offer suggestions
- **Toggle**: set `proactive.enabled: false` in `conf.yaml` to disable all proactive features
- **Dedicated model**: `proactive.llm_config` can override the model used specifically for proactive/cron tasks

## Cron Tasks

Create periodically auto-executed tasks, such as:

- Generate a daily work plan every morning
- Generate a weekly report every Friday afternoon
- Regularly check code quality

Managed via the **manage-cron-task** skill; tasks are stored in `~/.siada-cli/workspace/cron_tasks.json`.

## Parallel Sub-agent Dispatch

For tasks that decompose into independent pieces of work, siada can dispatch multiple **sub-agents** to work on them in parallel (rather than doing everything sequentially in a single agent). Sub-agents can use their own model override via `sub_agent.llm_config` in `conf.yaml`.

Every `run_subtask` launch runs in the background. Once the first turn is accepted, the JSON receipt provides the `agent_id` for `manage_agent(action="wait")` and the `task_id` for its completion notification. The parent can continue independent work. On completion, Siada queues the summary for the next model call and wakes an idle parent session. The parent can also sleep briefly in the main session and read any queued notifications after the sleep. The sub-agent view shows tool calls, files touched and progress.

Set `sub_agent.enabled: false` in `conf.yaml` to disable delegation, including `run_subtask`,
`manage_agent`, and recursive nesting. The main agent works through tasks in its own context.

- Every `run_subtask` mode (normal, forked, recursive) is unattended: a sub-agent cannot
  ask you questions and reports unresolved blockers back to the calling agent
- With GPT-6 and later models (including the `astra` alias), delegation must be requested explicitly
  — in your message, `SIADA.md`/`AGENTS.md`, or skill instructions. A matching agent description
  alone does not trigger a sub-agent

### Sub-agent Conversations

- `/agents` or **Browse** below the input opens the agent tree. Select an agent and press `Enter`
  or **Switch to** to read its conversation and send it text directly. Each sub-agent has its own
  history and a stable role label, such as `1 Backend`. `/agent parent` returns to the parent.
- Text sent to a busy sub-agent is queued for its next model request or a follow-up turn.
  With an empty input, `Ctrl+C` interrupts the selected sub-agent's current turn while the other
  agents continue. Use `/model` in that conversation to choose its model for future turns.
- `/resume` restores the main session and its saved sub-agent conversations. Select a saved
  sub-agent and send a new message to continue its work. Exiting ends active work for that process.
- The calling agent can use `manage_agent` to list its descendants, send follow-ups, queue context,
  wait, interrupt, or close them. The stable agent ID identifies the conversation. A background
  task ID identifies its completion notification. `wait` targets one `agent_id` and accepts
  a timeout in seconds (default 30, maximum 300). On timeout it returns the current status.

## Custom Agents

You can define your own named sub-agents as Markdown files under `.agents/agents/` (repository) or `~/.siada-cli/agents/` (user level). Discovery is recursive and also reads the project's `.siada/agents/`, `.siada-cli/agents/` and `.claude/agents/`, plus `~/.agents/agents/` and `~/.claude/agents/` at user level. The main agent sees each agent's name and description in its prompt and delegates to it through `run_subtask`.

A definition is a Markdown file with YAML frontmatter (`name` and `description` are required) whose body becomes the agent's system prompt. Optional fields:

| Field | Meaning |
|-------|---------|
| `tools` | Restrict the sub-agent's tools (`['*']` = all default tools) |
| `skills` | Skill names whose `SKILL.md` content is preloaded into the agent's prompt |
| `mcpServers` | MCP servers (by name, or inline `{name: {command/url: ...}}`) attached for the agent's run |
| `background` | Compatibility field. All sub-agent launches run in the background. |
| `effort` | Reasoning effort (`low`/`medium`/`high`/`xhigh`/`max`), mapped to what the model accepts |
| `model` | Run this agent on a specific model (e.g. `gpt-6-luna`); wins over the `sub_agent.llm_config` model in `conf.yaml`, `inherit` keeps the default resolution |

Definitions are reloaded per turn, so edits apply without restarting. Full guide: `docs/USER_AGENTS.md`.

## Plugins & Marketplace

siada supports installable plugins that can bundle skills, MCP servers, and lifecycle hooks. Manage them with `/plugin`:

- Discover and browse the plugin marketplace
- Install / disable / remove plugins
- Validate a plugin's manifest

### Plugin Hooks

Define lifecycle commands in a plugin's `hooks/hooks.json`, install it with `/plugin install`,
and restart the CLI. Synchronous `PreTurn` hooks run in the session workspace before each turn.
Return JSON with `additionalContext` to supply context to the next model request and `message` for
a UI notice. A successful plain-text `PreTurn` response does both.

Hooks support per-command timeouts and `on_error: "stop"` for failure handling. A synchronous
`PreTurn` hook can stop the upcoming run. Use `PostTurn` for cleanup and `"async": true` for
background actions such as logging. See `docs/HOOKS.md` for events and a plugin example.

## Skills

siada has built-in specialized capabilities that activate automatically for matching tasks:

| Skill | Capability |
|-------|------------|
| `design-doc-writer` | Write detailed, unambiguous design documents that an AI can implement directly |
| `writing-docs` | Write, edit, review, or trim READMEs, guides, reference docs, and other documentation while preserving complete facts |
| `long-horizon` | Force a research → plan → execute pipeline for complex, long-horizon tasks |
| `skill-creator` | Create new skills (SKILL.md scaffolding and frontmatter) |
| `manage-cron-task` | Manage scheduled cron tasks |
| `siada-help` | Answer siada usage questions, modify siada configuration |
| `siada-journal` | Retrieve saved Journal records, topics and goals; update topics/goals and their tag relationships |

Beyond this curated list, siada also ships a number of workflow/process skills that activate for more specialized development work — e.g. `brainstorming`, `writing-plans`, `executing-plans`, `subagent-driven-development`, `systematic-debugging`, `test-driven-development`, `requesting-code-review`, `receiving-code-review`, `dispatching-parallel-agents`, `using-git-worktrees`, `finishing-a-development-branch`, `verification-before-completion`, and `writing-skills`. Use `/skill-list` to see everything currently available (any skill can also be invoked directly as `/<skill-name>`), and `/plugin` to browse/install additional skills from the marketplace.

## Memory

siada remembers across sessions:

- Personal work style and preferences (`USER.md`)
- Past work events and experience (`MEMORY.md`)
- Project-specific context
- Optionally, structured "holographic" fact memory with per-fact trust scoring, for more precise long-term recall

Memory files are stored in `~/.siada-cli/workspace/memory/`. Use `/memory` to check or toggle the whole subsystem on/off for the current workspace; see the `memory` section in `conf.yaml` for fine-grained tuning.

## Web Tools

siada can search the web and fetch page content (`web_search` / `web_fetch`) when useful for a task. Web tools are on by default; use `/web` to check the current status or force them on/off, or set `web.enabled: false` in `conf.yaml` to turn them off.

## Browser Add-on & Session Sharing

The `chrome-acp` browser add-on connects siada to your own Chrome through a local proxy, so the agent can see and drive pages using your real browser session. It is managed from the CLI:

- `siada-cli --browser-setup` — install the proxy + Chrome extension and start the proxy (optional value: path to an already-built `chrome-acp` repo; omit it to download prebuilt artifacts)
- `siada-cli --browser-start` / `--browser-stop` / `--browser-restart` / `--browser-status` — manage or inspect the running proxy
- `siada-cli --browser-port <port>`, `--browser-host <host>`, `--browser-base-url <url>` — tune the setup; `--browser-host 0.0.0.0` allows connections from other devices on your LAN (wss/https with a self-signed certificate)
- `siada-browser setup|start|stop|restart|status` — the same operations without going through `siada-cli`; `siada-browser setup --base-url <release-directory>` selects a custom download source

Use `/share` to expose the current session as a web link served by that proxy — the recipient opens it in a browser and sees the conversation update as you keep working. The link embeds a token that grants full control over the agent, so only send it to people you trust; sharing requires the proxy to be reachable from the recipient (e.g. bound to `0.0.0.0`).

The side panel guides you through Chrome login on first use and can be reconfigured from the panel later. Closing the panel keeps its agent and session for five minutes — reopening it in the same browser window reuses the agent and restores the conversation. **Disconnect** releases the agent immediately, and closing the panel cancels active requests and pending permissions.

### Interactive Pages

- In the Chrome ACP side panel or web chat, ask for an interactive page such as a dashboard with
  date filters. Controls update the page in place, and explicit assistant actions send the page
  state to the current conversation. The add-on includes the teardown toolkit for interactive
  mechanical demonstrations.
- Click **Share** on the page card to publish its current state as a standalone LAN webpage.
  Each recipient interacts with their own copy of the snapshot. The link works while the proxy is
  running. Use `SIADA_UI_SHARE_PORT` to set the listener port before starting the proxy.
- **Display** in the top bar controls interface scale (80–120%) and the input box height (one to six
  lines). The defaults are 90% and one line. The side panel and web chat save preferences separately.
  See `docs/INTERACTIVE_UI.md`.

## MCP Tool Integration

Connect external tools (e.g. databases, browsers, or the Lark MCP server) via the MCP protocol.
Siada merges `~/.siada-cli/mcp_config.json` with `siada_mcp_config.json` in the working directory.
A project entry takes priority over a user entry with the same server name. Use `/mcp-server` to
check connection status and `/mcp-list` to see available tools per server.

## Context Compaction (/compact)

Siada automatically summarizes older context into one rolling checkpoint near the model's context
limit. It keeps the latest explicit request and a token-budgeted tail of recent interactions, plus
available Todo, Goal, and sub-agent state. The saved conversation remains readable.

Use `/compact` to trigger this yourself, including right after `/resume` and before sending
a new message. The terminal shows progress and the before and after message counts.
See `references/configuration.md` for strategy and summarizer settings.

## Session Forking (/fork)

`/fork` creates and switches to a new session that inherits a conversation, leaving the source
session intact:

- `/fork` — fork the current session
- `/fork <session_id>` — fork a saved session (it must belong to the current workspace)
- `/fork <index>` — fork by its `/resume` list index
- `/fork latest` — fork the latest nonempty saved session

The forked session has its own ID and storage directory and keeps conversation history, compacted
effective context, todos and goal state; later turns write to the new session only. Forking copies
saved conversation state — workspace files and running sub-agents are not copied. The command is
terminal-only and not available over Lark/Feishu.

## Session Checkpoints

siada automatically saves session state so you can resume from where you left off, or manually roll back to a previous state. Config key: `checkpoint_config.enable`. Related commands: `/resume`, `/undo`, `/restore`, `/compare`.

## Background Auto-Update

siada can silently check for and install new versions in the background via the proactive daemon. Controlled by the `auto_update` section in `conf.yaml` (`enabled`, `check_interval_minutes`, `channel`). Use `siada-cli --just-check-update` to check the version once without installing.

## Theme

Switch the UI color theme with `/theme` — `dark` (the default) or `light`. The choice is persisted to `conf.yaml` as `ui.theme`. Legacy `auto` configuration values use `dark` without system or terminal detection; `/theme auto` saves `dark`.
