# Codex GPT-6 templates adapted for Siada

These files are modified versions of OpenAI Codex's Apache-2.0 model templates
from `codex-rs/models-manager/models.json`, field
`model_messages.instructions_template`. Source checkout commit:
`2fdf047c9631c9ed01a31b62efb7891718a931a8` (2026-10-08); models catalog commit:
`d63a9b8344cfe58bc78bbe319b560378fc8756ef` (2026-10-06).

GPT-6.1 Terra comes from models catalog commit
`126a0ee92ed2c5e73cd8a8f7e37563e8527552d7` (2026-10-26). Its main
`instructions_template` is byte-identical to Astra. Its additional execution
preference comes from `model_messages.collaboration_modes.default`.
Terra selection accepts provider-qualified names, case differences, and dotted
or underscore minor versions, including `azure-gpt-6_1-terra`.

GPT-6.2 Astra and Sol come from models catalog commit
`6c0cee502d215e5df2dd9a303cf2e252229c9e12` (2026-11-17). Their upstream
instruction templates are identical. Both use the shared `gpt62` group while
the five earlier profiles retain their reviewed instruction bytes. Selection
accepts provider-qualified names, case differences, dotted or underscore minor
versions, and preview/date suffixes. Similar names such as `gpt-6.20-astra`
and `gpt-6.2-solar` do not select the 6.2 templates.

GPT-6.3 Astra uses `model_messages.instructions_template` from upstream checkout
`f97d449bb661d270561823fe276e7682b2496064` (catalog change `219674a394`).
It reuses the `gpt62` group for common literal text and Siada-specific wording,
with its own section order and overrides for the changed instructions.
All numbered GPT models from 6.3 onward use this template, including
`gpt-6.3`, `gpt-6.10-sol`, and `gpt-7`. Selection compares the numeric
major and minor versions; a provider prefix, variant or date suffix does
not change the selection. The bare `astra` alias still selects GPT-6 Astra.

OpenAI Codex, Copyright 2025 OpenAI. The Apache-2.0 license and attribution
are reproduced in the repository's `docs/CREDITS.md` and packaged with Siada.

Each model renders its own complete template from a common composition, shared
literal sections, and explicit model differences. Preserve section order, paragraphs,
PR-description guidance where present, and per-model differences when syncing.
GPT-6.1 Sol's apology guidance and Luna's permission/test defaults are not
collapsed into Astra's template. Siada runtime instructions separately clarify
actual capabilities and explicit user/repository verification requirements.

## Composition and model differences

`composition.toml` replaces the four former `gpt-*.md` skeletons. Its
`composition.sections` list defines the default section order. A group or model
may provide its own `sections` list; the model takes precedence over its group.
Settings are merged in this order: `defaults`, the model's optional `group`,
then the model itself.
There are no recursive profile inheritance chains. All parsing and expansion use
Python's standard library; no template engine or new dependency is used.

| Profile | Differences from the common defaults |
| --- | --- |
| GPT-6 Astra | None; uses the common defaults directly. |
| GPT-6 Sol | Uses the `scannable` group, its own testing/completion rule and correction guidance, and its original extra blank line before skills. |
| GPT-6 Luna | Uses the `scannable` group, the shorter initial permission paragraph, and testing only on user request. |
| GPT-6.1 Sol | Adds its contrastive-writing wording and apology paragraph. |
| GPT-6.1 Terra | Uses the Astra defaults and adds the Default-mode preference for making reasonable assumptions and executing the user's request. |
| GPT-6.2 Astra / Sol | Share the newer personality, communication, task-ownership and authorization rules, frontend design, coding style, and revised section order. |
| GPT-6.3 Astra | Adds writing for others, independent judgment and task completion, with revised progress, recovery, permissions and visualization guidance. |

The `scannable` group moves personality before permissions, changes writing
style, omits technical/PR communication, and selects its distinct authorization,
progress-update and skill-pause wording. The older prose profiles retain
personality after autonomy and keep the technical/PR guidance.

`shared/` owns the common section bodies: identity, personality structure,
permissions, autonomy, user collaboration and compaction, progress updates,
final-answer formatting/visualizations, tool rules, and skills. Alternative
writing styles, message authorization, test policies and skill-pause explanations
are shared named sections. Common complete sentences within differing paragraphs,
such as change reporting and precise wording, are also stored only once.

### Literal directives

- `{{include:section-name}}` inserts a shared section. A `fragments` setting can
  redirect a named slot to another section, or use `""` to omit it. Sections may
  include other sections inline or on a separate line; reference cycles fail
  with the complete reference chain.
- `{{value:setting_name}}` inserts a literal string from the merged `values`.
  These values hold actual wording/whitespace differences. They are not templates
  and are never expanded a second time.

Section names are lowercase letters/digits with hyphens, without paths or
extensions. Value names also allow underscores. Missing sections, groups or
values, malformed directives, and non-text values fail explicitly.

Parents own whitespace between included fragments. The loader removes exactly
one final newline from each shared file and otherwise preserves its bytes. The
composition joins nonempty top-level sections with two newlines and appends its
explicit suffix. Only the complete rendered template is stripped, matching the
original loader. Sol's extra blank line and all other original whitespace remain
intentional parts of the construction.

Edit common Markdown only when the change is intended for every profile that
uses it. Put genuine differences in `composition.toml` or a distinct shared
variant; do not copy whole model templates. Structural changes preserve the
rendered bytes; removing question-tool guidance is an intentional content change.

`tests/agent_hub/coder/test_gpt6_templates.py` freezes the adapted template hashes and
checks override precedence, directive failures, complete-prose duplication,
unused sections/settings and redundant overrides. The duplication boundary is
complete natural paragraphs, list rules and sentences, not arbitrary common
words or phrases. Further merging the genuinely different wording would alter
model policy or require fragmenting clauses. The full-system-prompt hash matrix
and readable snapshots track intentional content changes.

## Modifications to the upstream templates

- Identity: Codex becomes Siada.
- Communication: Codex's commentary/final channel wording becomes ordinary
  progress updates and a final response, matching Siada's message transport.
- Terra: place its additional execution preference in the autonomy section.
  Omit the "In Default mode" qualifier because Siada's coding prompt has no
  Codex collaboration-mode switch. Existing permission and runtime constraints
  still apply; connector-specific browser/wallet confirmation policies are
  outside this prompt adaptation.
- Tools: question-tool guidance and standalone async message-tool references
  are omitted because Siada does not expose those tools. Command
  guidance uses `run_cmd`; Promise-based `functions.exec` batching becomes
  parallel tool calls where available.
- Environment: `$CODEX_HOME` becomes `$SIADA_HOME`.
- Skills: retain filesystem paths and short aliases; remove references to
  orchestrator/environment-owned skill providers and unavailable
  `skills.list`/`skills.read` tools. Siada appends its existing skills catalog
  without its old duplicate how-to block.
- Capabilities: omit the complete Apps (Connectors) and Plugins sections,
  whose tool namespaces/catalog protocols are not implemented in Siada.
  Remove unavailable automatic approval-review rejection mechanics.
- Formatting: strip trailing whitespace; do not summarize or shorten other
  corresponding sections.
- GPT-6.2: adapt ImageGen/image-search wording to available image search or
  existing project assets. Keep coding and frontend guidance, task-completion
  rules, and final-answer disclosures. Siada's existing runtime permission,
  verification, file-tool, and explicit-request delegation rules remain active;
  this migration does not enable Codex code mode or Responses Lite.
- GPT-6.3 Astra: preserve the upstream base template's section order and prose.
  Reuse Siada's progress/final message transport, file-based skills and permission
  explanations. The shared skills section retains its existing punctuation and
  spelling. Connector confirmation policies are supplied by the Codex runtime.
