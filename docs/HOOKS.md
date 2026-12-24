# Plugin hooks

Siada runs plugin shell commands at nine lifecycle events. Put hook definitions
in a plugin's `hooks/hooks.json`, install the plugin, and restart the CLI.
Commands run in the session workspace with JSON on stdin.
`CLAUDE_PLUGIN_ROOT` points to the installed plugin directory.

| Event | Timing | Model context |
| --- | --- | --- |
| `SessionStart` | Session initialization | First model request |
| `PreTurn` | Before each turn | First model request of the turn |
| `UserPromptSubmit` | Before processing string input | First model request of the turn |
| `PreToolUse` | Before a FunctionTool invocation | Next model request |
| `PostToolUse` | After a FunctionTool invocation | Next model request |
| `Stop` | After the agent run returns | Display only |
| `PostTurn` | After turn completion and follow-up policies | Display only |
| `OnError` | A turn raises an exception | Display only |
| `SessionEnd` | Session shutdown | Display only |

`PreTurn` runs once per turn, including automatic continuation turns, rather
than before every model request. List-shaped inputs skip `UserPromptSubmit`.
Tool hooks apply to FunctionTool instances; MCP and provider-native tools are
not covered by this mechanism. `Stop` cannot retract an already streamed reply
or ask the model to continue. Its output is a notice, not a completion gate.

## Command output

A synchronous command can return a JSON object:

```json
{
  "message": "Checking the current time",
  "additionalContext": "Current time: 2026-01-01T10:00:00+08:00"
}
```

- `message` is UI-only text.
- `additionalContext` is model context at the events listed above.
- If `message` is omitted, `additionalContext` is also displayed for backward
  compatibility. Set `"message": ""` to inject without displaying.
- The legacy `systemMessage` field remains an alias for `additionalContext`.
  Nested `hookSpecificOutput.additionalContext` is also accepted.

Successful plain-text stdout from `SessionStart`, `PreTurn`, or
`UserPromptSubmit` is displayed and injected. For other events it is displayed
only. A valid JSON value must be an object; arrays and scalars are invalid hook
responses. Failed commands never inject stdout.

Context is staged durably before the model request. Admission writes one copy
to history and clears committed output; model failure does not put it back in
the pending queue. A storage failure prevents the model call and retains the
uncommitted output for retry. Hook instructions admitted to history remain
available to later requests until normal context compaction.

## Timeout and failure policy

```json
{
  "PreTurn": [
    {
      "command": "date -Iseconds",
      "timeout": 5,
      "on_error": "continue"
    }
  ]
}
```

`timeout` is a positive, finite number of seconds (default: 5).
`on_error` is `continue` (default) or `stop`. Nonzero exit, timeout, and invalid
structured output produce a hook notice. With `stop`, subsequent commands for
that event are skipped.

Before processing (`PreTurn` and `UserPromptSubmit`), `stop` prevents the agent
run. Tool hooks stop the current run. A stopped `SessionStart` prevents runs
in that CLI instance; fix the hook and restart. At end-of-turn and shutdown
events, it cannot undo completed work. An explicit JSON response containing
`"continue": false` and `"stopReason": "..."` has the same stop behavior at
the supported events.

`"async": true` starts the command in the background and discards stdout. It
cannot guarantee execution finishes before a model request and cannot use
`on_error: "stop"`. Use synchronous hooks for context and validation, and
background hooks for independent logging or notifications.

## Example: current time and session duration

Copy the [timing plugin](examples/hook-timing/) to a local directory, then run:

```text
/plugin install /absolute/path/to/hook-timing
```

Restart the CLI. At session start, it records a monotonic timestamp and shows
the current local time. Before each turn, `date` is displayed and injected.
At session end, it records and displays elapsed seconds. The plugin keeps
timing records in its installed `.timing/` directory.

To check model visibility, send: “What current time did the hook provide?”
The answer should use the injected timestamp. To check UI-only output, change
a command to return `{"message":"UI_ONLY_MARKER"}`; that marker should appear
as a hook notice without being added to the model input.

Use `PreTurn` for per-turn preparation, `PostTurn` for per-turn cleanup, and
`SessionEnd` for session cleanup. A forced process kill cannot guarantee
`SessionEnd` execution.