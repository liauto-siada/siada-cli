# Proactive service tests

## Offline journal regression

Storage regressions use real temporary SQLite databases and files:

```bash
poetry run python -m pytest tests/services/proactive/test_storage.py -q
```

They cover schema upgrades with rollback and unchanged business/file references,
fixed-directory publication recovery, rejection of outside recovery targets,
and consistent backups preserving absolute paths.

Run deterministic storage, request and provider checks:

Request receipts and recording runs are process-local. Regression coverage includes
same-process retries, cancellation and rollback, lost receipts after restart,
persisted conversation/source files, and starting organization again from a saved record.

```bash
poetry run python -m pytest \
  tests/services/proactive/test_journal.py \
  tests/services/proactive/test_journal_model_requests.py \
  tests/provider/test_decision_model.py -q
```

## Offline production regression

Interactive pages use real temporary SQLite/files and the shipped browser host.
The offline tests replace model decisions and generated code at their boundary;
they also inspect the real SDK decision and `CodeGenAgent` setup and system prefix.

```bash
poetry run python -m pytest tests/services/proactive/test_interactive_pages.py \
  tests/agent_hub/proactive/test_interactive_browser.py -q
npm --prefix siada_ui test
```

The opt-in real-model case uses configured `llm_config`, synthetic records in a
temporary data root, the existing CodeGenAgent, real HTTP and Chrome. It retains
code and desktop/mobile screenshots under the printed temporary directory.
It may take several minutes and is excluded from the default test filename pattern:

```bash
poetry run python -m tests.services.proactive.interactive_page_e2e
# Or explicitly collect the e2e-marked case:
poetry run python -m pytest tests/services/proactive/interactive_page_e2e.py -m e2e -q
```

Offline assertions cover rejected updates, failure preservation, stale-build
fencing, restart cache reuse, source/path validation, migration rollback, real
page interaction, source navigation, text routes, mobile sizing and sandbox/CSP.
The real-model runner checks page readiness, source controls, one real control
click and absence of runtime errors. Arbitrary generated interaction semantics
and factual correctness still require case-specific assertions or review.

Production engine regressions run the real loop queues, SQLite migrations,
HTTP services and native file editing with deterministic agent actions:

```bash
poetry run python -m pytest tests/services/proactive/test_production.py -q
```

They assert empty-tag readiness, unfinished input rejection, strategy matching,
direct record JSON dispatch without database task transport, sequential records
and strategies, occurrence-day creation/update, unknown-date skips, retry identity,
source invalidation, obsolete-table migration and business preservation,
topic choices/merge, rejection of retired observation tables and routes,
generated goal plans, migration rollback and preservation of remaining columns.
Live model content quality and external command effects are not covered.

Direct production database and SDK regressions use real temporary SQLite and
the native file-tool implementation, with model responses replaced:

```bash
poetry run python -m pytest tests/services/proactive/test_application_database.py \
  tests/services/proactive/test_production_agent.py \
  tests/services/proactive/test_production_agent_requests.py -q
```

They cover read-only entries, scoped business edits, parameterized SQL queries,
progress status propagation, names in file paths, ID-directory migration,
rename rollback/crash recovery, independent native file edits and database writes,
partial-write receipts, cancellation and protection against cleanup during production.
The SDK loop creates a topic, writes its Markdown through native apply-patch,
and immediately records its path through the database tool. HTTP request checks
assert that the system prompt includes actual schema/paths and that retired
proposal and application-reader tools are absent.

## Offline work logs

Production work-log regressions exercise SDK model/tool callbacks, failures and
cancellation, per-run state under concurrency, daily rollover and thirty-day
calendar retention. All logs are written to temporary directories:

```bash
poetry run python -m pytest tests/services/proactive/test_work_logging.py \
  tests/services/proactive/test_production_agent.py -q
```

## Shared production memory

```bash
poetry run python -m pytest tests/services/proactive/test_production_memory.py \
  tests/services/proactive/test_production_agent_requests.py -q
```

These checks use the real production queue and SDK, temporary SQLite/FTS databases,
file reads and tool dispatch. Deterministic model responses replace the retrieval
agent and history summarizer's model calls. They cover multiple searches with
overlapping results, caching the agent's final summary, shared context across
strategies and review dates, retries, cancellation, failure/timeout fallback,
disabled memory and cache eviction. Serialized HTTP checks verify the fixed system
prefix, the retrieval agent's sole search_memory tool and summary injection into
production system instructions. Live summarization quality and latency are not covered.

## Offline review regression

```bash
poetry run python -m pytest tests/services/proactive/test_reviews.py \
  tests/agent_hub/proactive/test_reviews_browser.py -q
```

These exercise the real SQLite, runtime, HTTP and Chrome pages with only model
responses replaced. Assertions cover calendar boundaries, daily generation
regardless of importance, late notes, organization ancestry and original quotes, single
review ownership under competing writes, stateless edit conflicts, atomic
movement and rollback, reclassification after unlink, source removal, removed
note/confirmation routes and schema migration with unchanged remaining columns
and business rows. Live model content quality and external model access are not covered.

## Live topic separation regression

```bash
poetry run python -m pytest tests/services/proactive/topic_separation_e2e.py \
  -o 'markers=e2e: opt-in live model evaluation' -q -s
```

The zero-argument script entry runs the same case:

```bash
poetry run python -m tests.services.proactive.topic_separation_e2e
```

This opt-in `e2e` file reads existing journal entries 1–10 from the local
database in read-only mode. It stores no user text in repository fixtures.
Edit the `DEFAULT_*` constants for another local
dataset; missing records fail the run.

The saved text and tags are replayed as raw notes into a fresh temporary SQLite
database, one at a time. Each note triggers the real `ProductionEngine`,
configured production model, SDK tools, database writes and Markdown publication.
Later notes encounter topics produced by earlier notes. Each run reports the
current topic count and membership counts; failed runs are retained and the
remaining notes still run. The final case asserts 3–4 topics, at most one owner per
note, shared ownership for evaluation entries 8/9, and separate ownership for
notebook optimization, evaluation and project memory.
Other notes may remain unowned; their original IDs are reported. Topic bodies must
contain meaningful text beyond headings and source links.
It asserts readable Markdown and source links. Compare the saved bodies with their
source notes to check that the synthesis preserves the original meaning and adds
no new views, suggestions or directions.
Expected topic counts and ownership assertions are never sent to the model.
The 3–4 topic range and ownership labels apply to this selected dataset only.
This regression does not establish quality across other subjects or domains.

The case retains and prints its temporary data directory, generated bodies,
source/replay IDs, run IDs, statuses and elapsed seconds. Memory is disabled only
in the test process to isolate topic matching; goals, reviews, recording Q&A,
original conversations, existing incorrect ownership and HTTP/UI are not exercised.
No model responses are mocked. Under pytest, remote model-configuration fetching
remains disabled by the suite fixture. Live output is nondeterministic and calls
require the configured provider's existing authentication.

## Live topic generalization evaluation

```bash
poetry run python -m pytest tests/services/proactive/topic_generalization_e2e.py \
  -o 'markers=e2e: opt-in live model evaluation' -q -s
```

Or run the five cases with no arguments:

```bash
poetry run python -m tests.services.proactive.topic_generalization_e2e
```

`CASES` contains five synthetic datasets covering reading, health habits,
family communication, creative exploration and community work. Each has four
notes in varying orders: a strongly related pair, an independent subject worth
developing, and an ordinary completed event. Human expectations require two
topics and leave the ordinary event unowned; these labels are never sent to the
model. The cases are held out from prompt tuning.

Each dataset uses its own temporary database and the same real topic-production
helper as the ten-record regression, with opt-in batch submission. All four notes
are saved before one production task is triggered. This checks joint grouping;
the ten-record regression checks sequential updates. Both use the configured
live model, native tools and real storage without model mocks. Memory is disabled
in the test process. Topic IDs and names are chosen by the model.

Assertions check exact source groups, unowned notes, substantive saved text and
source links. Compare the saved bodies with their source notes for factual accuracy,
preservation of uncertainty and unsupported additions. The five cases cover the
selected subjects and record orders.

## Live journal threshold evaluation

The live evaluation contains thirty synthetic journal inputs with expectations
declared before calling the model. Edit `CASES` and `DEFAULT_THRESHOLDS` at the top
of `journal_threshold_e2e.py`. Expectations and explanations are not model input.
The original ten retain the user's labels; the additional twenty are
prelabelled synthetic work records covering bugs, documents, features,
performance, testing, investigation, review, builds, scripts and releases.

Run the complete batch with no arguments:

```bash
poetry run python -m tests.services.proactive.journal_threshold_e2e
```

This calls the configured decision provider using existing authentication.
Internal model access requires the journal prompt whitelist to be ready.
The evaluation uses the production `configured_model()` and
`decision_completion()` functions, including request construction, response
validation and fallback. It observes returned probabilities without mocking
model output. Inputs run sequentially, with one journal decision call per case.
Provider failures may invoke the production general-model fallback; those
boolean outputs are excluded from probability-based threshold metrics.

Each output line reports one case, followed by a batch summary with false
positives, false negatives, precision and recall at several thresholds.
`probability` is the probability that the log has enough key information
(`hasEnoughInformation`). A probability below the threshold maps to
`needsQuestion=true`; a probability at or above it maps to `needsQuestion=false`.
Thirty constructed cases can reveal obvious errors but cannot establish a
production threshold or probability calibration.

The optional pytest entry is marked `e2e` and excluded from automatic discovery
by its filename. Invoke it explicitly when live model calls are intended:

```bash
poetry run python -m pytest \
  tests/services/proactive/journal_threshold_e2e.py \
  -o 'markers=e2e: opt-in live model evaluation' -q -s
```

This test asserts that all thirty cases completed using the dedicated model.
It reports accuracy without asserting a nondeterministic quality target.
The batch does not exercise HTTP, SSE, question generation, journal persistence
or subsequent tag/summary generation. Under pytest, the suite's existing
remote-model-configuration suppression still applies.

For the optional internal model comparison, run both native models against the
same thirty records:

```bash
poetry run python -m tests.internal.provider.decision.journal_model_comparison_e2e
```

The runner fixes the input timestamp for both batches and overrides model
selection only within its process. It asserts that all sixty decisions came
from dedicated models and reports probabilities, predictions, disagreement IDs,
timing, threshold metrics and separate metrics for the original and added cases.
The two model names are defined in `DEFAULT_MODELS` in the internal runner.