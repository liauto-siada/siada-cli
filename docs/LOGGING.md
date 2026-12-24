# Log correlation and rotation

Log records include `pid`, `sessionId`, `requestId`, `agent`, and `agentRunId`.
UI and proxy logs also include a process `instanceId`. `sessionId` is the
conversation's real identifier; `requestId` identifies a user turn and is
forwarded through ACP metadata. `agentRunId` identifies one SDK agent invocation,
so parallel runs of the same agent can be distinguished. Nested and background
agents retain their source request and use their own names and run identifiers.
Startup events and work without an associated conversation use `-`.

Filter by `requestId` to follow a turn through the UI, transport, main agent,
memory agents, verifier, and sub-agents. Filter by `agentRunId` to isolate an
individual agent execution. These identifiers are diagnostic metadata and do
not change JSON-RPC request IDs or model inputs.

| Log | Default location | Rotation |
| --- | --- | --- |
| CLI | `~/.siada-cli/logs/siada_cli.log` | macOS/Linux: midnight or 10 MiB, 30 backups; Windows: 10 MiB, 30 backups |
| UI | `~/.siada-cli/logs/ui/siada-ui.log` | 10 MiB, at most 30 backups, backups older than 7 days removed |
| Chrome ACP proxy, INFO and DEBUG | `~/.siada-cli/logs/proxy/acp-proxy-<time>-<pid>-<uuid>.log` | 10 MiB, 30 backups per process; files older than 7 days removed, live process logs protected |
| Proxy bootstrap diagnostics | `~/.siada-cli/logs/proxy/acp-proxy-launch.log` | Checked on each launch: 10 MiB, 3 backups |

CLI rotation uses process-shared locks and reopens the current file after another
writer rotates it. UI writers open the current path for each append and give
backups unique names. UI cleanup preserves the active log. Proxy processes have
separate file paths. Size limits are rollover thresholds: a single record can
make a file exceed the threshold.
UI rotation does not use a cross-process lock, so multiple UI writers can exceed
the size threshold or create extra backups around a simultaneous rollover.
Unique backup paths prevent processes from overwriting each other's archives.

`SIADA_CLI_LOG_DIR` relocates the shared root, including its `ui/` and `proxy/`
subdirectories. `SIADA_UI_LOG_DIR` and `SIADA_PROXY_LOG_DIR` override individual
component directories. Launchers pass the resolved root to child processes,
including when the CLI falls back to another writable directory.

Normal mode writes INFO and higher levels. The proxy's `--debug` option adds
DEBUG records. `SIADA_DEBUG=true`, `1`, or `yes` enables CLI and UI DEBUG logs;
`false`, `0`, and `no` do not enable DEBUG. UI `--log-level debug` also works.
When managed by Siada, proxy stdout/stderr after logger initialization use the
rotating runtime log. Connection banners and QR codes are shown on foreground
launches. The bootstrap file captures failures before initialization.
Existing processes retain their old paths until restarted; existing archives
are preserved.

## PTY command diagnostics

On macOS and Linux, search the CLI log for `[run_cmd][pty-spawn]` when a
terminal-backed command fails to start. Records identify the startup attempt
with `id` and report `waiting`, `starting`, `started`, `aborted`, or `failed`.
They include queue time (`wait_ms`), startup time (`spawn_ms`), the child `pid`,
platform, and installed filelock, pexpect, and ptyprocess versions. Failures
include an exception traceback; an aborted attempt reports `cancelled` or
`timeout`. These records are available without enabling DEBUG.

Only PTY startup is serialized; commands can still run concurrently. Queue time
counts toward the command timeout. `[run_cmd][pty]` completion records include
the command's exit code; a started process does not imply a successful command.
Windows uses the existing subprocess/PowerShell paths and has no PTY startup
records. Restart the backend from the updated installation to use the fix.
Startup metadata does not include command arguments or environment values;
review exception details before sharing logs.

## Responses prompt-cache diagnostics

To compare a real main request and `/goal` verification, restart the CLI from
the updated checkout with `SIADA_RESPONSES_CACHE_DIAGNOSTICS=1`. This opt-in mode
writes `[RESPONSES-CACHE]` records at INFO to the CLI log file only; DEBUG is not
required. Unset the variable and restart to stop collecting these records.
Each request includes one digest per input prefix, so long histories increase
log size. Preserve the relevant rotated files after reproducing the issue.

`[request]` fingerprints the actual HTTP body after OpenAI SDK serialization,
model-name conversion and `extra_body` merging. Compare adjacent main/verifier
records from the same conversation. The verifier's `sessionId` and task ID may
carry a `-goalverify-<sequence>` suffix; include those records when filtering by
the parent session identifier:

- `instructions_sha256`: the complete instructions.
- `tools_sha256`: complete ordered tool schemas; array order is significant.
- `params_sha256`: all body parameters except `input` and `stream`, including
  cache-routing fields. A mismatch here still needs investigation even if the
  instructions and tools match.
- `input_count` and `input_prefix_sha256`: if the main request has `N > 0` items,
  compare its prefix array entry `N - 1` with the verifier's entry `N - 1`.
  Matching entries mean the first `N` serialized items match, including IDs
  and encrypted reasoning. The verifier's full `input_sha256` normally differs
  because verification appends input. Prefix digests use the versioned chain
  identified by `hash_version`; they are not plain SHA-256 of an input slice.

`body_sha256` fingerprints the exact HTTP bytes. Other digests use canonical
JSON with sorted object keys, preserving array order. They are not comparable
with older request-assembly MD5 fingerprints. No instructions, tool schemas,
conversation bodies, credentials or cache-key values are recorded by this mode.

`diagnostic_id` joins `[request]`, `[http]` and `[response]` records. `attempt`
distinguishes HTTP retries; `wire_uuid` joins gateway traces when supplied, and
`upstream_request_id` records the HTTP `x-request-id` when available. Task ID,
event type and a hashed sticky key help identify routing differences without
changing them. `prompt_cache_key_sha256`, `user_sha256` and `gateway_user_sha256`
compare the cache key, body user and gateway user without logging their values.
Existing session, turn and agent identifiers remain in the log
prefix. `[response]` records raw `reported_input_tokens`, `cached_tokens`, output,
reasoning and total tokens before usage normalization. `input_tokens_total`
is total minus output; missing counts remain `null`, not a claimed zero.

These records prove client-to-gateway request equality, not gateway-to-provider
equality or cache recovery. Confirm cache reads on the real response and, if
necessary, compare gateway upstream payloads, deployments and cache-routing keys.

Per-key input diagnostics, per-chunk ACP parsing, session updates, lifecycle deltas, token/cache status,
sub-agent content, stdin writes, partial JSON buffering, screen-clear traces,
cache status, and trajectory forwarding are DEBUG events.
Start, completion, state changes, warnings, and errors remain visible at INFO
or above. DEBUG mode still produces many records during streaming.
Persistent high-memory warnings are limited to one every five minutes per UI
instance; memory checks still run every 30 seconds. Repeated missing-message
content diagnostics are limited to one per minute.
Backend stderr is recorded by the adapter; UI event listeners do not duplicate it.
Rotation failures are reported to stderr at most once per minute per handler,
so retries do not flood diagnostics or corrupt ACP stdout.

Periodic memory analysis reads the source session identifier from the exported
Markdown header and gives the analysis a new request identifier. When an old
export lacks that header, its session identifier is `-`. Custom integrations
that invoke the agents SDK directly without Siada's logging runner need to
provide their own log scope.

Each `run_subtask` execution writes its transcript and accounting to
`~/.siada-cli/data/tmp/<project-hash>/sessions/<root-session-id>/subagents/<agent-id>.log`.
This includes normal, named, forked, background and recursive sub-agents with
an active root session, even when SDK tracing or recursion is disabled.
Each completed model request records its sequence number, effective model,
input/output/cache-read/cache-write/total tokens, estimated cost in CNY, and
`Duration` in seconds. Token counts follow Siada's normalized provider usage.
`Input` counts uncached input; cache reads and writes are separate.
`Usage Details` preserves the SDK's `input_tokens`, `input_tokens_details`,
`output_tokens`, `output_tokens_details`, and `total_tokens` as formatted JSON,
along with `requests` and any per-attempt `request_usage_entries` from SDK retries.
`Reasoning Tokens` records the reported reasoning subset of output tokens;
it is not added again to output, total tokens, or cost. Missing reasoning
details are marked unavailable when observable. The SDK defaults omitted
reasoning details to zero, so a logged zero does not prove the provider reported
zero reasoning tokens. The summary accumulates the SDK reasoning values.
An empty SDK `Usage()` is treated as missing usage; a reported request with
zero tokens remains a valid zero. JSON serialization failure marks only
`Usage Details` unavailable and preserves request token and cost accounting.
Request duration covers the model call, including transport retries and backoff;
tool execution between requests is excluded. Continuation requests after an
empty reasoning-only response are recorded separately.
`SDK Reported Requests` preserves the request count returned by the SDK, which
can include multiple retry attempts in one model call. Explicit cache-write
tokens take precedence when positive; otherwise the existing inference applies.

The final `SUB-AGENT USAGE SUMMARY` includes cumulative tokens, known cost,
summed model request duration, and elapsed sub-agent duration (including tools).
Missing usage, unconfigured pricing and interrupted requests report unavailable
cost, with a count in the summary. Costs use the existing model pricing settings
and are estimates, not provider invoices. Failed transport attempts without
returned usage cannot be included in the estimated cost.
Files retain full dates in timestamps and stay at the same path across midnight.
The shared daily subtask trace remains
available; existing log files are not backfilled.
