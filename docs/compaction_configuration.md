# Conversation Compaction Configuration

Siada automatically compacts older messages while preserving recent conversations. The trigger depends on the model's effective context window.

- **Up to and including 500,000 tokens:** reserve 60,000 tokens; trigger at `used_tokens >= max(0, context_window - 60_000)`.
- **Above 500,000 tokens:** reserve 25% of the window; trigger when usage reaches 75%. Fractional thresholds are rounded up to the next whole token.

| Effective context window | Trigger at used tokens |
|---:|---:|
| 200,000 | 140,000 |
| 500,000 | 440,000 |
| 600,000 | 450,000 |
| 1,000,000 | 750,000 |

Windows of 60,000 tokens or less reach the trigger immediately. Reaching the trigger does not guarantee compression: summary-based compaction still needs compressible history and a nonempty summary.

## Request Budget and Diagnostics

For requests using the **Responses protocol**, local counting estimates encrypted reasoning and compaction items separately. It does not multiply ordinary messages, instructions, or tools by 1.5. The existing tokenizer safety margin and fallback still apply. This remains an estimate, not exact provider-side counting. A valid server-usage baseline, including cached input and response usage, still takes precedence for the history it covers.

MCP server schemas are currently excluded from local estimation and request signatures. Configuring MCP servers no longer forces a full recount, but their schema changes cannot be detected by the signature. This accepted estimation limitation is logged as `mcp_schema_counting_deferred`; other signature safety checks still apply.

Structured diagnostics report the protocol, full/incremental counting mode, estimated opaque tokens, reasoning-item counts and encrypted-carrier lengths, effective window and threshold rule, and compaction outcome. Request/response comparisons use cache-inclusive server input usage without adding cache twice. If compaction or subsequent hooks change the counted input, the comparison is marked unavailable rather than comparing different requests. These diagnostics record counts, lengths, and reasons, not conversation content, reasoning text, tool arguments, or credentials.

## Configuration

Edit `~/.siada-cli/conf.yaml`:

```yaml
# Compaction strategy (optional, auto-detected if not set)
compaction_strategy: null
```

## Available Strategies

| Strategy | Description | Default For |
|---|---|---|
| `header_summary` | Rolling checkpoint plus token-budgeted recent interactions; no fixed opening-message header | CLI / TUI mode |
| `turn_prune_summary` | Same shared retention and rolling checkpoint contract; preserves its historical strategy name | IM mode (Feishu) |

When not configured, the system auto-selects based on session mode: CLI/TUI uses `header_summary`, IM uses `turn_prune_summary`.

`header_summary` retains its historical configuration name for compatibility.
It no longer separately preserves the first request or assistant response. All
messages outside the final retained tail, including earlier checkpoints, are
eligible for replacement by the new summary. The first message survives only
if it naturally belongs to the selected recent interactions or is still the
latest explicit request. This also applies to sub-agents.

## Recent History Budget

TUI, IM, and sub-agents share a soft target of **15% of the effective context
window, capped at 16,384 tokens**. This target is managed automatically.

The latest explicit request is retained independently of intervening long tool
history. Recent response groups include their reasoning/text, parallel calls,
and matching results. Parallel results are paired by call identity, not their
return order; partial results and intervening corrections do not close the group.
The latest tool group and unfinished groups are protected as whole groups.
The assembled request targets **75%** of the effective window across all model protocols,
including instructions and tools. A candidate above that target can still
replace the old context if it reduces the estimated request size and fits the **90%** request
budget. Siada counts the assembled context before replacing it, leaving **10%** headroom for
later hook additions, continuation, and estimation error.

Oversized required tool output first uses the existing output limiter on copies.
If an assembled candidate exceeds the request budget, Siada retries compaction
at most once with no optional history retained verbatim. The latest request and
required tool groups remain protected. If automatic summarization fails or cannot
produce a replacement for an oversized request, Siada tries basic trimming without
calling a summary model. It drops older groups first and keeps only the latest
previous summary if it fits alongside the required context. Consecutive trims
replace the earlier trim notice in the working context. Required tool results in
plain string form can be shortened without separating calls from results. Basic
trimming does not shorten individual blocks in multipart results. The working
context is replaced only if the result is smaller and fits; the full conversation history is unchanged.
If there is no fitting replacement, Siada reuses the original only if it fits;
otherwise it stops before inference. Manual `/compact` still uses summarization.

These retention and rolling-checkpoint rules apply to the main SDK session and
its sub-agents. The independent ADK/A2A compaction plugin is unchanged and outside
this change's scope.

## Checkpoint Prompts

Siada automatically selects `gpt` for GPT-family models (including the Astra alias),
ChatGPT, and Codex, and `generic` for other model families. This rule applies to
CLI/TUI, IM, and sub-agents, using the active agent model selected for that run.

| Prompt | Description |
|---|---|
| `generic` | General task checkpoint, covering current scope, accepted corrections, decisions, progress, evidence, unknowns, and next-step dependencies |
| `gpt` | Codex-style handoff organization with the same fidelity and verification requirements; selected automatically for GPT-family models |

No user configuration is needed. `SIADA_COMPACT_MODEL` only selects the
summarizer model; it does not change the prompt selection for the active agent.

Actual IM sessions add latest-request, accepted-correction, and topic-switch
continuity rules on top of either style, even with an explicit strategy override.
Selecting `turn_prune_summary` in TUI does not enable IM semantics. Independent
sub-agents use the same automatic token target and select their own model-family
prompt style, without the parent's IM layer.

The summary model receives the history being replaced, retained task messages
and the latest complete interaction, and current instructions when the request
boundary provides them.
Retained interactions and quoted instructions are labeled as context for
understanding the task. Prompts and this context count toward the summary input
budget. If older replacement history must be pruned, the summary request records
the omitted item count. Retained
items omitted from the summary input remain in the continuation. If the request
still cannot fit, compaction fails without replacing the current history.

Checkpoints must contain one nonempty `<context>...</context>` block. Empty,
incomplete, malformed, or unexpected non-summary output does not replace history.
When automatic compaction fails to obtain a usable summary, it tries basic
trimming even if the original request fits within the 90% limit. Having no
history to summarize does not trigger this fallback by itself.
These checks validate input delivery and output structure; model quality still
requires evaluation of task continuation.

Only one current, runtime-identified checkpoint is visible after a successful
compression. Confirmed prior checkpoints are update baselines, not recent raw
messages; their still-valid facts are merged into the new checkpoint. Arbitrary
user text containing `<context>` is never deleted just because it resembles a
summary. Old unmarked text is handled as ordinary history rather than guessed
provenance. Original archival history remains available. Cancellation or a failed
versioned replacement leaves the previous context in place. Invalid or oversized
summaries are never stored; automatic compaction may store a basic trim instead.

## Continuing After Compaction

Every new SDK checkpoint receives a program-generated continuation prefix,
shared by the generic and GPT prompts. It identifies the checkpoint as earlier
task state, not a new request or permission grant, and asks the agent to continue
from the stopping point without repeating completed work. It is stored once per
checkpoint, not appended on every request.

Automatic and manual compaction explicitly attach the current TODO list,
including an empty list, without waiting for the normal reminder interval. The
snapshot also identifies known Goal and sub-agent state when available. Reported
task status is not verification evidence or proof that a process is still alive.
Missing sources are marked unavailable; compaction does not recreate resources.
Sub-agents use their own state and do not inherit the parent's TODO list.

During summary compaction, the main agent reloads project rules and memory and
rebuilds instructions in their existing layer for the next request. A failed
rebuild keeps the prior instructions and marks the snapshot stale. Existing
conditional Git refresh and pending-notification delivery continue unchanged.
Basic trimming uses the original request's instructions and a current runtime snapshot.
The prefix, state snapshots, rebuilt instructions, and tool schemas are included
in the final budget check before replacing context. These recovery snapshots use
the existing versioned context commit, not an additional end-hook write.

This does not add automatic historical file locations, coverage ranges,
traceable references, reading instructions, or a JSONL storage migration.

Background sub-agent launches keep a program-owned task ID, launch message,
and result-notification association in structured session state. Compaction
rebuilds pending task information from that state instead of relying on the
summary to remember a tool result. Completed notification records are omitted
from subsequent recovery snapshots once request admission confirms delivery.

Resuming a session also sends a unique session-resume notice before the next
model request. Saved launch records do not mean old sub-agents are still
executing: resume does not recreate background tasks, processes, terminals, or
connections. The agent is told not to wait indefinitely for old notifications
or automatically restart work. The resume event remains in later compaction
snapshots. No background task is automatically restarted. Contexts without a
file-backed session keep launch records in memory only.

You can run `/compact` immediately after resuming a saved session, without
sending a new conversation message first. It initializes the agent context as
needed and includes restored TODO and Goal state in the compaction snapshot.
Sessions without conversation history report that there is nothing to compact.

The TUI displays automatic compaction progress and final message counts as soon
as the notices arrive, without waiting for the next model response or the turn
to finish. After a successful basic trim, a separate **Basic compaction applied
(no summary)** notice shows the before/after message and estimated token counts.
This notice is always shown in English, regardless of the TUI language.
Failure, interruption, and no-op notices also appear immediately.

### Troubleshooting Continuation

INFO entries in `siada_cli.log` with `[CTX-COMPACT][recovery]` trace instruction
refresh, state snapshots, budget checks, and context publication. Use `session`
and `request` to correlate entries; each manual `/compact` has a separate
`compact:` request ID. `path` distinguishes candidate preparation, automatic,
manual, legacy, and sub-agent recovery.

`snapshot_prepared` and `reconstruction_prepared` do not mean the context was
saved: look for `context_committed` and its context version where available.
`budget_checked status=rejected` reports the estimated request tokens, target,
limit, and remaining budget. `budget_retry` marks the stricter retry.
`basic_compaction_committed` identifies a saved trim that did not use a summary.
`instructions_complete status=stale` means prior
instructions were retained. Aborted stages record exception types without
exception text; an interrupted commit marked `publication=unconfirmed` requires
checking the stored context rather than assuming either success or rollback.
Recovery INFO entries contain counts, statuses, lengths, and timings, not TODO,
memory, prompt, summary, or notification bodies.

## Example

Force IM strategy in CLI mode:

```yaml
compaction_strategy: "turn_prune_summary"
```

## Compaction Model

Summaries use the main model by default. Set `SIADA_COMPACT_MODEL` to use a
different model available through the same provider and endpoint.

With the `default` provider, bare custom model IDs use the configured
OpenAI-compatible endpoint (`BASE_URL` and `API_KEY`). Provider-prefixed model
IDs retain their explicit routing; OpenRouter endpoints use OpenRouter routing.
