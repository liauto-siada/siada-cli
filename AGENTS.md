# AGENTS.md

## Scope

This file guides coding agents working on Siada CLI. It applies throughout this
repository. Follow any more specific `AGENTS.md` in the directory being changed,
subject to higher-priority instructions and the user's requested scope.


## Project overview

Siada CLI is a command-line AI assistant for software development, debugging,
and automation. The project has two main parts:

- A Python backend for agent orchestration, tools, model providers, and services.
- A TypeScript terminal UI built with React and `@jrichman/ink`, with Agent Client
  Protocol (ACP) support for communication with the backend.

Treat the dependency manifests, executable entry points, and nearby tests as the
source of truth when older documentation differs from the implementation.

## Repository layout

In the paths and shell commands below, `REPO_ROOT` is the absolute path to this
checkout. Set it from any directory inside the repository:

```bash
export REPO_ROOT="$(git rev-parse --show-toplevel)"
```

| Path | Responsibility |
| --- | --- |
| `${REPO_ROOT}/siada/entrypoint/` | CLI arguments, startup, and UI launcher |
| `${REPO_ROOT}/siada/acp_server/` | Standalone ACP agent and protocol handling |
| `${REPO_ROOT}/siada/agent_hub/` | Agents, prompts, hooks, and context handling |
| `${REPO_ROOT}/siada/tools/` | Tools exposed to agents |
| `${REPO_ROOT}/siada/services/` | Application services and shared workflows |
| `${REPO_ROOT}/siada/provider/` | Model-provider integrations |
| `${REPO_ROOT}/siada/config/` | Configuration handling |
| `${REPO_ROOT}/siada/models/` | Shared data models |
| `${REPO_ROOT}/siada/foundation/` | Shared runtime utilities and logging |
| `${REPO_ROOT}/siada/resources/skills/` | Bundled skill resources |
| `${REPO_ROOT}/siada_cli_ui/src/` | Terminal UI, hooks, and ACP client code |
| `${REPO_ROOT}/tests/` | Python tests, generally mirroring backend modules |
| `${REPO_ROOT}/docs/` | Public user and contributor documentation |

Read `${REPO_ROOT}/README.md` and `${REPO_ROOT}/docs/CONTRIBUTING.md` for project
and contribution guidance. Dependency and command definitions live in
`${REPO_ROOT}/pyproject.toml` and `${REPO_ROOT}/siada_cli_ui/package.json`.

## Environment and setup

- Use Python `>=3.12,<3.14`, as required by the Python manifest.
- Use Poetry to install dependencies and run Python commands. Do not rely on a
  globally installed Python package or CLI to validate checkout changes.
- For UI development, use npm and a maintained Node.js LTS release satisfying the
  locked dependencies. Some current UI dependencies require Node.js `>=20`, even
  though the UI package itself declares `>=18`.
- Keep `${REPO_ROOT}/poetry.lock` and
  `${REPO_ROOT}/siada_cli_ui/package-lock.json` consistent with intentional
  dependency changes. Avoid unrelated upgrades or switching package managers.

### Tool discovery in non-interactive shells

Automated shells may have a minimal `PATH`. A `command not found` error does not
prove that Node.js, npm, or Poetry is uninstalled. Before reporting a blocked
check:

1. Inspect `PATH` and run `command -v node`, `command -v npm`, and
   `command -v poetry`. Check standard installation locations such as the
   selected nvm Node.js version's `bin` directory, `/opt/homebrew/bin`,
   `/usr/local/bin`, and `$HOME/.local/bin`. Use a compatible Node.js LTS release.
2. If a binary exists outside `PATH`, prepend its verified directory for the
   current command or shell session. Do not change global shell configuration
   or install another toolchain merely because the initial lookup failed.
3. For Python, check `poetry -C "$REPO_ROOT" env list --full-path` and
   `poetry -C "$REPO_ROOT" run python -V`. Poetry may select an existing but
   incomplete virtual environment. If pytest is missing, use a supported
   environment with development dependencies or install them as shown below
   before concluding that tests cannot run.
4. If UI `node_modules` is absent, run the lockfile-based `npm ci` command below
   before checking for Vitest or TypeScript. Use the project's npm scripts,
   not globally installed test or compiler binaries.

Install Python dependencies, including the development group:

```bash
poetry -C "$REPO_ROOT" install --with dev
```

Install UI dependencies when working on the terminal UI:

```bash
npm --prefix "$REPO_ROOT/siada_cli_ui" ci
```

Do not publish packages, run deployment scripts, or change global tooling as part
of ordinary development or validation.

## Running and building

Launch the application from the Poetry environment:

```bash
poetry -C "$REPO_ROOT" run siada-cli
```

The standalone ACP entry point is available for client integration work:

```bash
poetry -C "$REPO_ROOT" run siada-acp
```

These commands start application processes; they are not automated smoke tests.
Model-backed operations need user-provided configuration and may access external
services. Never assume credentials are available.

After UI source changes, compile TypeScript and regenerate the UI bundle before
checking the application through the standard launcher:

```bash
npm --prefix "$REPO_ROOT/siada_cli_ui" run build:all
```

The normal launcher prefers `${REPO_ROOT}/siada_cli_ui/bundle/siada-ui.js` over
compiled or source entry points. A stale bundle can therefore hide UI changes.
Edit source files, not generated JavaScript. Review generated changes separately
and include them only when required by the task or packaging workflow.

### Siada desktop on macOS

Use the development launcher for day-to-day work and desktop verification.

```bash
npm --prefix "$REPO_ROOT/siada_app" run dev
```

The launcher builds `siada_app/build/Siada Dev.app` on first use and reuses the
same bundle on later runs. Its bundle ID is `ai.siada.desktop.dev`, and its
settings live in `~/Library/Application Support/Siada Dev`. Keep the development
bundle at its fixed path so macOS can reuse its existing permissions.

- The main window uses the local page service. Reload the browser and press
  `⌘R` in Siada Dev after editing `siada_ui/public/`. Reopen the task progress
  window to reload its files under `siada_app/renderer/`.
- Saves to desktop main-process and preload code restart the same bundle
  automatically. Restart the local Siada service after editing its Python
  code under `siada/`.
- For changes to the packaged bootstrap, the Electron runtime,
  or bundle configuration, quit Siada Dev with `⌘Q` and run
  `npm --prefix "$REPO_ROOT/siada_app" run dev -- --rebuild`. An ad hoc
  rebuild can require fresh macOS permission grants.
- Grant screen access to this exact development app in **System Settings →
  Privacy & Security → Screen & System Audio Recording**, then quit and
  reopen it. Choose **Always Allow** if macOS prompts for its Safe Storage
  keychain item. Use the real keychain for development credentials and the
  mock keychain for offline fixtures.

Check `siada_app/build/siada-dev.log` for reloads, restarts, and startup errors.
Use the packaged workflow when validating a distributable artifact. See the
[desktop README](siada_app/README.md) for setup and offline checks.

## Desktop App UI design

- Before designing, editing, or reviewing desktop UI, read [DESIGN.md](DESIGN.md).
  This includes small style changes in `siada_ui/public/`, `siada_app/renderer/`,
  and other desktop surfaces. The terminal UI is outside this scope.
- Follow the applicable rules and reuse existing components and styles.
  Keep pending decisions open until the user confirms them.
- Check the rendered result against the checklist in `DESIGN.md` and report
  any states or platforms you could not verify.
- Update `DESIGN.md` when the user approves a reusable design convention.
  Keep design details in that file only.

## Implementation conventions

- Inspect the relevant module, its callers, and nearby tests before editing.
  Make a short plan for nontrivial work and keep changes focused on the request.
- Preserve existing user changes. Do not revert unrelated work, perform broad
  refactors, or reformat whole files merely to adjust a small behavior.
- Follow surrounding naming, imports, error handling, and module organization.
  Prefer existing helpers and dependencies over parallel abstractions.
- Python: use four-space indentation, descriptive `snake_case` functions and
  variables, `PascalCase` classes, and type annotations for new interfaces.
- TypeScript/React: follow nearby components and hooks. Preserve ESM conventions,
  including `.js` extensions in relative imports where already used. Use
  `@jrichman/ink` rather than introducing a different Ink package.
- Write new comments and docstrings in English. Explain intent and non-obvious
  constraints instead of narrating the code.
- Format generated system-prompt section titles as Markdown headings (`#` for
  top-level sections, `##`/`###` for nested sections) throughout the assembled prompt.
- Keep all notebook/journal task prompt text in
  `siada/services/proactive/journal_prompts.py`, with one named
  Python function per prompt. Compose shared fragments through functions and
  keep the fixed prefix `# Journal task\n` in `JOURNAL_TASK_PREFIX`. Do not add
  demo prompts or sample content, store prompts in JSON, or define task text
  in service code.
- Keep agent behavior, tool execution, service logic, and UI presentation in their
  existing layers. Do not put backend business logic into UI components.
- Preserve async cancellation, subprocess cleanup, and resource ownership. Avoid
  blocking work in async paths and do not silently swallow errors.
- When changing ACP messages or shared configuration, check both Python and
  TypeScript consumers and add coverage for compatibility and error cases.
- When changing model session code, model API access, or shared context, history,
  and compaction logic, assess every supported model protocol: Chat Completions,
  OpenAI Responses, native Gemini, Anthropic Messages API, and any other active
  adapters. This requirement applies even when a bug only appears on one model
  family or protocol. Trace affected serialization, reasoning replay, tool calls,
  persistence, and token accounting across protocols; add deterministic regression
  coverage for relevant streamed and non-streamed paths, and explicitly report
  any protocol that could not be validated.
- Keep ACP stdout reserved for protocol traffic. Use the existing logging
  facilities for diagnostics instead of adding arbitrary prints to transports.
- Do not add a formatter, linter, framework, or dependency unless the task needs
  it. Report unavailable or misconfigured checks rather than silently skipping
  them or inventing a new project-wide toolchain.

### Third-party SDK boundaries

- Do not perform invasive development on dependency SDKs, especially the OpenAI
  Agents SDK (`openai-agents`, imported as `agents`). Treat their implementations
  as upstream-owned boundaries, not application code to customize.
- Do not modify installed SDK source (including through install-time patches),
  vendor copied or rewritten SDK internals, or introduce production runtime
  monkey patches. Do not override undocumented private methods or rely on private
  attributes and internal modules as integration contracts.
- Implement Siada behavior in its own agent, provider, service, or adapter layers
  using documented public APIs, hooks, and supported extension points. Extending
  a public SDK abstraction is allowed; replacing its private machinery is not.
- If public interfaces cannot meet a requirement, report the limitation and
  propose an upstream issue, upstream fix, or supported SDK upgrade rather than
  silently introducing an invasive workaround. Dependency upgrades still require
  consistent manifests/lockfiles and the existing SDK regression gates.
- Test-only mocks at public or external boundaries remain allowed. Do not replace
  SDK orchestration or serialization in regression tests that must exercise the
  real SDK path, including the goal verifier request-prefix gate below.

### Cached model state and lifecycle

`ModelProviderWrapper` delegates every resolution without caching model instances.
Effective context counts from immutable provider route information and verifies
the actual model before request admission. Provider-owned HTTP clients remain
shared; explicit models or custom providers may still reuse model instances.
A new `ModelWrapper` does not imply a new underlying model instance.

The effective-context run uses a fixed model route, with handoff out of scope.
Before adding handoff, reevaluate per-agent model binding, counting metadata,
and whether model-instance caching is needed across SDK resolutions.

- Before adding or changing mutable state on a model, explicitly evaluate its
  lifetime and ownership under cached reuse. Do not assume `get_model()` creates
  a fresh model or that a model instance is scoped to one request, run, or session.
- Prefer request-local variables for request bodies, diagnostics, response/stream
  intermediates, and per-call accounting. Reserve instance fields for stable
  configuration or intentionally shared resources with a defined lifecycle.
- If mutable instance state is necessary, document why it must be shared and
  assess sequential requests, concurrent calls, retries, failures, cancellation,
  and stream cleanup, including stale data, cross-request contamination,
  credential retention, and resource leaks. Define reset/cleanup and concurrency
  guarantees; resetting a field at request start alone is not concurrency-safe.
- Add deterministic regression coverage for repeated cached resolution and
  sequential/concurrent streamed and non-streamed calls, including failure and
  cancellation paths relevant to the state. Start with
  `${REPO_ROOT}/tests/session/baseline/test_model_request_boundary.py`.

### Goal verifier request-prefix regression gate

The `goal_request_fixture` in
`${REPO_ROOT}/tests/services/goal/conftest.py` and its tests in
`${REPO_ROOT}/tests/services/goal/test_request_cache_prefix.py` are a critical
regression gate for same-model main runs and normal goal verification.

- Run this gate when changing goal forks, prompt-shaping context fields, prompt
  assembly, tool schemas/order, model settings, history admission/replay,
  Responses request construction, or the OpenAI/agents SDK dependencies.
- Compare the final serialized HTTP request bodies, not just system-prompt
  strings or pre-SDK parameters. Keep real agent execution, both RunConfig
  builders, the persistence bridge, ResponsesModel, and SDK serialization;
  mock only external boundaries with synthetic configuration and responses.
- Preserve all request parameters, including model, instructions, ordered tool
  definitions, reasoning, output format, output limits, and cache-routing fields.
  Only the explicitly checked `stream` mode and appended `input` tail may differ:
  the main input prefix and persisted history must remain identical, followed
  by exactly the expected verification request. Unexpected parameter keys fail.
- Preserve streamed/non-streamed coverage, sub-agent on/off and hidden-skill
  activation cases, local/native/MCP tools, and encrypted reasoning replay.
  Keep mutation tests that reintroduce omitted `subagent_enabled` and
  `activated_skill_names` fields and detect parameter/schema/history drift.
- Do not weaken comparisons, broaden ignored fields, or mock request builders
  to hide a failure. Diagnose the request difference and fix its owner; any
  intentional contract change requires corresponding assertions and coverage.
- Keep this gate offline and isolated from user state and credentials. It
  proves client-side request compatibility, not actual provider cache hits.

```bash
poetry -C "$REPO_ROOT" run python -m pytest \
  "$REPO_ROOT/tests/services/goal/test_request_cache_prefix.py" -q
```

### Accepted request-budget estimation limitation

- For the current `ModelWrapper.input_processor` behavior, assume it does not
  add substantial content. The difference between the filter's request budget
  and the downstream processed input is accepted as negligible for now.
  Request/response diagnostics compare the filter budget with server usage;
  `input_matches` checks admitted input, not the processor's final output. Do
  not flag this missing downstream tracking alone as a review issue while the
  small-change assumption holds.
- This acceptance is limited to estimation/diagnostics. Preserve existing
  opaque-processor guards against unsafe token-baseline reuse, and continue
  checking compaction and post-filter hook changes separately.
- Reevaluate this limitation if a processor starts materially expanding or
  rewriting input, or if precise wire-input comparisons become necessary.
  Then track the processed input or mark the comparison unavailable.

### Reminder persistence ownership

When changing reminder processors or effective-context admission, inspect
`${REPO_ROOT}/siada/services/effective_context_session.py`,
`${REPO_ROOT}/siada/services/session_runtime_state.py`, and
`${REPO_ROOT}/siada/agent_hub/hooks/processors/reminder_persistence_utils.py` together.

- The current bridge persists post-filter hook additions in
  `EffectiveContextSession.finalize_request_input()` before calling the model,
  then clears the committed reminder queues. Processors still retain their
  legacy `on_llm_end()` persistence; normally it sees an empty queue. This is
  implicit coordination, not an explicit ownership guard.
- A new queue omitted from `_REMINDER_QUEUES` can survive bridge admission and
  be saved again by `on_llm_end()`. `FileSession.add_items()` allocates fresh
  message identities, so identical content does not prevent duplicate writes.
  Keep queue registration, structured-state fields/schema, replay, and
  committed-queue cleanup consistent when adding or renaming a reminder.
- Prefer explicit per-run ownership: an active effective-context bridge owns
  request-time persistence; only non-bridge runs use legacy end-hook writes.
  `has_prepared_context` detects a storage format, not the current run's owner.
  Check both persistence and queue cleanup when introducing an ownership guard:
  skipping a write inside an unconditional `finally` that clears the queue can
  silently discard an uncommitted reminder.
- Clear only reminders confirmed committed by the owning admission path.
  Preserve uncommitted items for explicit retry and do not hide admission
  failures behind best-effort legacy writes. Keep legacy behavior supported
  for callers without the bridge, and distinguish request admission from a
  successful model response in comments and documentation.
- Validate streamed and non-streamed runs: one durable copy per reminder,
  storage failure retains queues and prevents model calls, model failure after
  admission does not duplicate reminders on retry, and legacy end-hook
  persistence still works. Start with
  `${REPO_ROOT}/tests/session/baseline/test_effective_context_session.py` and
  the processor tests under `${REPO_ROOT}/tests/agent_hub/hooks/`.

## Commit message conventions

Every commit message must follow the Conventional Commits format:
`<type>(<scope>): <subject>`, one blank line, then the body.

- `type` is one of `feat`, `fix`, `docs`, `style`, `refactor`, `perf`, `test`,
  `build`, `ci`, `chore`, `revert`. Add `!` after the type or scope only for a
  breaking change.
- `scope` is optional: one lowercase word naming the touched area, for example
  `feat(tools):` or `fix(session):`.
- `subject` uses imperative mood, starts lowercase (keep real identifiers as-is),
  has no trailing period, and stays within 72 characters, targeting 50.
- The body is 1-3 concise sentences stating what changed and why. Do not narrate
  the process, list modified files, or paste command or test output.
- Reference issues only in an optional footer after a blank line, written as
  `Refs: #123`. Do not close issues unless the user asks.
- Do not add AI or tool attribution, emoji, or `Signed-off-by` lines unless the
  user explicitly requests them. Write messages in English unless the user asks
  for another language.

```text
fix(session): keep reminder queues after a failed write

Persist uncommitted reminders when storage fails so a retry does not drop
them. Queues are cleared only after the owning admission path commits.

Refs: #512
```

## Testing and validation

Start with the smallest relevant test selection. For example, the ACP stdio tests
can be run without launching the interactive application:

```bash
poetry -C "$REPO_ROOT" run python -m pytest "$REPO_ROOT/tests/acp_server/test_stdio.py" -q
```

For a broader Python selection, after reviewing the test prerequisites:

```bash
poetry -C "$REPO_ROOT" run python -m pytest "$REPO_ROOT/tests" -m "not integration" -q
```

The integration marker is a selection aid, not a guarantee of offline execution.
Inspect the selected tests before running them. Do not run live model calls,
external-service tests, or costly benchmarks without explicit authorization.

For UI changes, run tests in non-watch mode and check TypeScript without emitting
build artifacts:

```bash
npm --prefix "$REPO_ROOT/siada_cli_ui" test -- --run
npm --prefix "$REPO_ROOT/siada_cli_ui" run build -- --noEmit
```

- Put Python tests under `${REPO_ROOT}/tests/`, following the module layout where
  practical. Use `test_*.py` files and `test_*` function names. The project uses
  pytest and pytest-asyncio; follow nearby fixture and async-test patterns.
- Add UI tests alongside related tests under
  `${REPO_ROOT}/siada_cli_ui/src/` or `${REPO_ROOT}/siada_cli_ui/tests/`, using the
  existing Vitest conventions and `*.test.ts` or `*.test.tsx` naming.
- Add regression coverage for bug fixes. Test observable behavior, failure paths,
  and relevant boundary cases rather than only implementation details.
- Keep unit tests deterministic. Mock model APIs, network services, and subprocess
  boundaries; use temporary directories instead of real user state.
- Distinguish new failures from pre-existing failures. Report exact commands and
  results, including missing dependencies or environment limitations. Do not
  claim a check passed if it was not run.

## Security and open-source boundaries

- Public changes must not depend on private packages, unpublished services,
  company-specific deployment procedures, or access to private repositories.
- Keep public repository guidance and documentation free of internal-only
  release instructions and private deployment script references.
- Never commit credentials, tokens, cookies, private keys, proprietary hostnames,
  personal data, or machine-specific absolute paths.
- Use synthetic fixtures and sanitized examples. Do not copy real conversations,
  runtime logs, authentication state, or production data into tests or docs.
- Do not inspect or expose local secrets just to make tests pass. Use mocks or
  report the missing configuration instead.
- Preserve permission checks and user-consent boundaries around file writes,
  shell execution, browser automation, and external integrations.
- Respect `${REPO_ROOT}/.gitignore`. Do not include caches, dependency directories,
  local environment files, logs, or unrelated build output in a contribution.
- Preserve existing license and attribution notices. Follow the contribution
  requirements in `${REPO_ROOT}/docs/CONTRIBUTING.md`.

## Documentation scope

- Only add or update files under `${REPO_ROOT}/docs/` for usage-oriented content
  relevant to the task, such as installation, configuration, commands, workflows,
  and troubleshooting.
- Do not add implementation details, design analyses, investigation records, task
  plans, or change summaries to `docs/`, or update it merely because code changed,
  unless the user explicitly requests such documentation.

## Completion checklist

Before handing off a change:

1. Review the diff for correctness, scope, accidental data exposure, and generated
   files. Check whitespace with `git -C "$REPO_ROOT" diff --check`.
2. Run the relevant tests and build checks, or clearly document why they could
   not run. For documentation-only changes, verify paths, commands, and examples.
3. Update relevant usage documentation when changing how users install, configure,
   or use the product, subject to the documentation scope above. Keep existing
   English and Chinese documentation consistent where affected.
4. Check dependency manifests and lockfiles if dependencies changed. Do not
   modify versions or licensing as an unrelated cleanup.
5. Summarize the changes, validation performed, and any remaining limitations.
