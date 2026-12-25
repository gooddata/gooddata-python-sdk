# gooddata-eval

`gd-eval` — a CLI and library that drives the GoodData AI agent (a separate service, in
`gdc-nas`) through a dataset of natural-language questions and scores what comes back,
including side-by-side comparison across models. Each dataset item is a JSON envelope
loaded from a local folder or pulled from a Langfuse dataset. Results are aggregated into
pass@K / pass^K reports and optionally pushed to Langfuse as scored traces tied to an
experiment. The newest and most actively developed package in the repo.

## Owns

- The `gd-eval` CLI (`generate`, `validate`, `run`, `report`, `models`)
- Dataset loading and the evaluation run loop
- Per-capability evaluators and their scoring
- Result reporting, and pushing experiments, scores and trace links to Langfuse

## Does NOT Own

- The agent under evaluation — that lives in `gdc-nas` (gen-ai)
- Platform access → `gooddata-sdk`

## Architecture

| Path | Role |
|---|---|
| `cli/` | argument parsing, and `agentic_runner` — the agentic dispatch and concurrency phases |
| `core/agentic/` | multi-turn agentic evaluation per capability, **plus** all Langfuse trace polling and linking (`_langfuse.py`, `_trace_linker.py`) |
| `core/chat/` | SSE client for the agent's streaming chat endpoint |
| `core/summary/` | HTTP client for the dedicated dashboard-summary endpoint — a single-shot chat backend, not reporting — plus `evaluate_dashboard_summary`, the K-run, gate and Langfuse entry point the Tavern shim calls |
| `core/takeaway/` | HTTP client for the AI Publisher takeaway endpoint — a single-shot backend like `core/summary/`, keeping the whole response on `ChatResult.raw_response` — plus `evaluate_document_takeaway`, the K-run, gate and Langfuse entry point the Tavern shim calls. Also used by the agentic document skill to write the takeaways the copilot leaves to the editor, before the narrative is graded |
| `core/catalog/` | HTTP client for the Analytics Catalog `generateTitle` / `generateDescription` endpoints — single-shot like `core/takeaway/`, asking again once on a 200 answer without usable text — plus `evaluate_catalog_metadata`, the K-run, gate and Langfuse entry point the Tavern shim calls |
| `core/semantic_search/` | HTTP client for the catalog search endpoint (`ai/search`) — single-shot like `core/catalog/`, retrying an answer whose index is still syncing — plus `evaluate_semantic_search`, the K-run, gate and Langfuse entry point the Tavern shim calls |
| `core/dataset/` | dataset format, loading, and `from_insights.py` — dataset generation from a workspace's real insights |
| `core/evaluators/` | single-shot evaluators and their registry |
| `core/langfuse/` | the whole Langfuse v4 client: `_env` (base URL + credentials), `otlp` (OTLP/JSON encoding), `experiment` (root-span construction, score targets), `item_scope` (an item's experiment scope sent to gen-ai as baggage, and which conversations joined), `observations` (trace reads), `client` (httpx calls), `sink` (single-shot results as experiments) |
| `core/reporting/` | console and JSON output rendering |
| `core/scoring.py`, `core/runner.py` | scoring and orchestration |
| `core/validation.py` | `validate_item(item)`: the offline check of any item, for `gd-eval validate` and library callers |
| `core/models.py` | `DatasetItem`, `ChatResult`, `ItemReport` and friends |
| `core/outcome.py` | `Outcome` (PASS / FAIL / ERROR): the one fail-closed rule that labels a failing run ERROR when the harness failed (simulated user, judge), plus the item label and the recorded-only shadow verdict. Labels decide no verdict; the agentic kinds reach it through `core/agentic/_outcome.py`'s `label_runs` |

**Depends on**: `gooddata-sdk`, `gooddata-code-convertors`, `httpx`, `pydantic`, `orjson`, `rich`.
`gooddata-code-convertors` is pinned to one minor release by hand, not by `tbump`: bump it with the
one gen-ai executes charts with, since `core/agentic/_chart_values.py` converts a chart to its
execution with it to show the judge the values the user sees. The LLM-judge
evaluator is an optional extra (`llm-judge`, pulling `openai>=1.45,<4.0`); every `openai`
import site is guarded or deferred so the base install stays usable without it — keep it
that way.

### Two evaluation paths that share almost nothing

- **Single-shot** kinds send one chat turn and are scored by an `Evaluator` (a Protocol:
  a `test_kind` attribute plus `evaluate(item, chat_result) -> ItemEvaluation`) looked up
  from a registry in `core/evaluators/__init__.py`.
- **Agentic** kinds (`agentic_*`, `vis_agentic`) drive a full multi-turn conversation over
  the SSE endpoint and are dispatched by an explicit `if`/`elif` chain in
  `cli/agentic_runner.py`.

Many capabilities exist in **both** forms — visualization, metric skill, alert skill,
search, general question and guardrail each have a single-turn and a multi-turn
implementation, sometimes under different `test_kind` strings (`search_tool` vs
`agentic_search`). These are parallel implementations, not layers.

### Dataset items

`DatasetItem` is the envelope: `id`, `dataset_name`, `test_kind`, `question`, and
`expected_output: Any`. `expected_output` is deliberately untyped — each evaluator parses
its own shape. `test_kind` on the item is what labels the result, not the evaluator class,
which is why `knowledge_question` can reuse `GeneralQuestionEvaluator` verbatim.
`dashboard_summary` items additionally need `summary_input`, `document_takeaway` items
`takeaway_input`, `catalog_metadata` items `catalog_input`, `semantic_search` items
`semantic_search_input`, `agentic_agent_switcher` items
`agent_switcher_input`, `agentic_memory` items `memory_input`. `agentic_knowledge` items keep earlier user turns in
`expected_output.setup_turns` (`question` is the graded turn); their evaluator lives in
`core/evaluators/knowledge.py` but is agentic-only, so it is not in the single-shot registry.
`agentic_summary` is not `agentic_dashboard_summary`: that kind builds the context itself from a
dashboard id and grades a rubric; this one sends the context the UI sent (any widget, tab and filter
state), re-executes the stored widget executions, asks follow-ups and checks the figures.
`agentic_summary` items need `agentic_summary_input` (scope, one stored execution per widget,
follow-ups) plus `user_context`: the UI's context without result ids, which expire, so the kind
re-executes the stored executions on every run. Their `question` is a readable scenario line the
judge reads; the text sent to the agent is `agentic_summary_input.question` or the UI's own.
An execution may carry a `baseline` (has data, rows, value sum): data that differs stops the item
before the chat as an ERROR (`data_baseline_changed`), because the run would say nothing about the
agent (`SETUP_ERRORS` in `core/outcome.py`). An execution that fails or whose result cannot be read
stops it as a FAIL: `afm/execute` is on the product path, so a customer would hit that too. An unknown key in an `expected_output` or its
`format` is rejected before any execution. Every turn's figures are checked against the tables the agent read in the conversation
(`core/evaluators/chat_summary_figures.py`); an invented or miscomputed figure fails the run. Years may also
come from the filters on screen and from the absolute period a summarized widget's stored execution saves itself; that
execution's ranking filter value named with its direction ("top 10", "bottom 5") is grounded and no figure of the data.

## Running the pipeline

Five subcommands, in the order you use them. Everything runs through `uv`; never a bare
`python`. There is no build step -- `uv run` syncs the environment from `uv.lock` on first
use, so a fresh clone needs nothing but:

```bash
uv run --package gooddata-eval gd-eval <subcommand> --help
```

`openai` is an optional extra (`llm-judge`) so the published package stays installable
without it, but the `dev` dependency group pulls it in, which is why a plain `uv run` here
has the phrasing step and the LLM judge. Installing `gooddata-eval` from PyPI does not --
there the extra is explicit, and every `openai` import site is guarded or deferred.

Connection is the same for every subcommand that talks to the platform: `--host` +
`--token`, or `GOODDATA_TOKEN` in the environment, or `--profile <name>` reading
`~/.gooddata/profiles.yaml`. Precedence is flags > env > profile.

### 1. `generate` — build a dataset from a workspace

Reverse-engineers `visualization` items out of the charts a workspace already has, so the
expected output is copied from a live object rather than invented. Needs `OPENAI_API_KEY`
for the phrasing step, or `--no-phrase` to emit mechanical `Show <title>` questions.

```bash
uv run --package gooddata-eval gd-eval generate \
  --host "$GOODDATA_HOST" --workspace "$WORKSPACE_ID" \
  --dataset-name ecommerce --out ./datasets/ecommerce \
  --snapshot-out /tmp/ws.json \
  --phrase-model gpt-4o --skip-ambiguous
```

Iterate offline instead of re-fetching: `--snapshot-out` writes everything the generator
read as one JSON file, and `--snapshot-in` replays it with no host, token or network. Add
`--dry-run` to print the shape counts and each spec's brief without writing anything —
the fastest way to see what a workspace yields.

Quality gates fail the command (exit 1) below `--min-questions` (15) or `--min-filtered` (1). Lower them for a smoke test; do not lower them to ship a dataset.
`--langfuse-out` additionally writes a Langfuse-importable file, and `--id-prefix` rewrites
ids on that export only, because Langfuse item ids are unique per project.

Insights the AAC spec cannot express without guessing are skipped with a printed reason
(`SKIP <id>: derived measure (previousPeriodMeasure)`). Read those — they are the
generator telling you what it refused to invent, not noise.

### 2. `validate` — check the items offline

```bash
uv run --package gooddata-eval gd-eval validate ./datasets/ecommerce
```

One line per item; exit 1 when any is invalid, 2 when the dataset cannot be read. `--langfuse-dataset`
reads one by name instead, `--json` prints the results as JSON. No host, token or judge key is needed.

### 3. `run` — evaluate

```bash
uv run --package gooddata-eval gd-eval run \
  --host "$GOODDATA_HOST" --workspace "$WORKSPACE_ID" \
  --dataset ./datasets/ecommerce --kind visualization \
  --model gpt-5.2 --model ProviderName/gpt-4o \
  --runs 3 --gate power --concurrency 4 \
  --json ./results/run.json --html ./results/run.html
```

`--dataset` reads a local folder; `--langfuse-dataset` pulls one by name instead. `--kind`
only supplies a default for items that do not carry their own `test_kind`. Repeat
`--model` to compare models in one run. `--runs` with `--gate power` measures stability
(every run must pass) rather than pass@K. `--langfuse` pushes the run as a scored
experiment, needing `LANGFUSE_HOST`, `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY`.

`--concurrency` is capped for you where it matters: kinds that create workspace objects
run one at a time regardless, see the parallel-safety gotcha below.

### 4. `report` — compare runs

```bash
uv run --package gooddata-eval gd-eval report \
  ./results/*.json -o ./results/comparison.html --title "luna vs 4o" --redact
```

Several JSON reports become side-by-side columns keyed by file name. `--redact` is the
customer-safe form: conversation ids, response ids and raw reasoning dropped, model names
replaced with "Model A", "Model B".

### 5. `models` — what the org has configured

```bash
uv run --package gooddata-eval gd-eval models --host "$GOODDATA_HOST"
```

Run this before guessing a `--model` string.

### Environment

| Variable | Used by |
|---|---|
| `GOODDATA_TOKEN` | every platform-facing subcommand |
| `OPENAI_API_KEY` | `generate` phrasing, and the LLM-as-judge evaluators |
| `GD_EVAL_JUDGE_MODEL` | judge model, same as `--judge-model` |
| `GD_EVAL_AGENT_ID` | which agent to drive, same as `--agent-id` |
| `LANGFUSE_HOST`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` | `--langfuse`, `--langfuse-dataset` |
| `GOODDATA_EVAL_CHAT_*` | retry and backoff knobs shared by the chat, takeaway, catalog, summary and search clients (`core/_retry.py`), and the SSE turn and item timeouts |
| `GOODDATA_EVAL_TRACE_LABELS` | `key=value,...` labels stamped on every observation of a chat conversation via W3C baggage; `model_version` also sets the observation `version`, so set it only for a one-model run: every `--model` in one process gets the same labels. Keys must match `[A-Za-z0-9_-]+`; others are skipped with a warning. Dashboard-summary, document-takeaway and catalog-metadata runs are not labelled |
| `GOODDATA_EVAL_JOIN_GENAI_TRACE` | on unless set to `0`, `false`, `no`, `off` or empty. An agentic item's chat turns ask gen-ai to open them under gd-eval's experiment root, so each item is one Langfuse trace with its scores written once. A gen-ai that drops caller baggage keeps today's separate traces; see the gotcha below |
| `GD_EVAL_TIMERS` | same as `--timers` |
| `GOODDATA_EVAL_KEEP_CONVERSATIONS` | off when unset; any value other than `0`, `false`, `no`, `off` or empty turns it on: no conversation is deleted, as with `--keep-conversations`, but for every run in the process |

A gitignored `.env` at the repo root is the normal place for these; load it with
`set -a && . ./.env && set +a` before the command.

## Gotchas

**Adding an evaluator is a registry change, not a naming convention.** Single-shot kinds go
into `_EAGER_EVALUATORS`, or `_LAZY_EVALUATOR_MODULES` plus `_LAZY_EVALUATOR_CLASSES`, in
`core/evaluators/__init__.py`. Agentic kinds need an entry (kind and module) in
`AGENTIC_KIND_MODULES`, `core/agentic/_kinds.py`, and a new branch in `_dispatch_agentic`, and must
also be classified in `core/interaction.py`:
add it to `SINGLE_TURN_AGENTIC_KINDS` (one chat message per run) or `MULTI_TURN_KINDS` (a
simulated user or several turns). That decides which latency section its items land in;
`test_every_agentic_kind_is_classified_on_purpose` fails until it is done. Test file naming
follows the capability, but naming a test file correctly registers nothing.

**Every kind's module has a `validate_item(item)`.** `core/validation.py` finds it by name, and
`tests/test_validate.py` fails until a new kind has one and a valid and an invalid item there. It
calls the checks the run makes before its first request; add a rule there and both see it. A rule the run
must not enforce goes into `validate_item` only, never into an evaluator's `validate` method, which
`core/runner.py` calls during a run.

**Parallel-safety is a reviewed allowlist, and getting it wrong corrupts results.**
`WORKSPACE_MUTATING_TEST_KINDS` is computed as `AGENTIC_TEST_KINDS - PARALLEL_SAFE_TEST_KINDS`,
so a newly added kind defaults to workspace-mutating and runs serially in its own phase.
That default is correct: agent tool calls create real server-side objects (metrics, alerts).
Adding a kind to `PARALLEL_SAFE_TEST_KINDS` is a deliberate assertion that it is read-only,
which nothing in the package can prove for you. An item can still be held back:
`item_runs_in_parallel` runs an `agentic_search` item with `setup_turns` serially, because
the clearance covers the search and not free-text turns sent before it. An `agentic_summary`
item with a `question` of its own or with `follow_ups` runs serially for the same reason.

**The SSE client's retry predicate is load-bearing.** The backoff loop and the retryable
status set (429/500/502/503/504) live in `core/_retry.py`, shared by the chat, takeaway,
catalog, summary and search clients and tuned by the same `GOODDATA_EVAL_CHAT_*` knobs. `core/chat/sse_client.py`
retries that status set and `httpx.RemoteProtocolError` (a mid-stream disconnect), and
treats a `METADATA_SYNC_IN_PROGRESS` payload as transient. The `RemoteProtocolError` case
was added after it was confirmed live to contaminate a small percentage of visualization
runs with a hard fail and no retry. Narrowing that predicate reintroduces the problem. The
takeaway, catalog, summary and search clients retry the same status set plus connection failures, but not a
read timeout: a slow page would spend the whole timeout again on every attempt. The search client
also retries a 200 whose body carries a `METADATA_SYNC_IN_PROGRESS` error, and no other body
error: a failed sync (`METADATA_SYNC_REQUEST_ERROR`) does not heal by waiting. For the same reason
as the read timeout, the summary client does not retry a 504, the gateway's 180 s first-byte limit (the dashboard route
of gen-ai has no deadline of its own); `evaluate_dashboard_summary` leaves that run ungraded. Nor does it retry `EMPTY_ANSWER`,
the model writing no text: that is the product's answer, graded as a failed run. Nor a 429 `LIMIT_EXCEEDED`, a used-up
AI quota counted over hours that no backoff clears; that run is left ungraded too.

**Langfuse trace linking is deliberately off the item critical path.** Polling for trace
ingestion has no pass/fail signal and inflates or misattributes per-item latency, so
`BackgroundTraceLinker` defers it and is drained before the report renders
(`run_trace_link_inline` is the synchronous alternative). Do not "fix" a slow item by
making trace scoring synchronous again.

**Turn `GOODDATA_EVAL_JOIN_GENAI_TRACE` off against a gen-ai that accepts caller baggage
but cannot join.** The trace and root ids are derived from the conversation id, and a conversation
counts as joined only when gen-ai reports that trace id on `response_started`. A gen-ai that
reads the baggage without that support tags its own traces with experiment ids under a root
gd-eval never exports. The same orphan is left when an item raises before its deferred
scoring runs: its turns sit in environment `sdk-experiment` without a root or scores.

**A generated item's `expected_output` is copied, never invented — keep it that way.**
`core/dataset/from_insights.py` converts each insight with the platform's own
`declarative_visualization_to_aac()` (from `gooddata-code-convertors`, via `gooddata-sdk`),
so the mapping is not ours to get wrong. What is ours is deciding what the evaluator cannot
yet score — derived measures and measure-level filters convert fine and then compare wrong,
so they are skipped with a printed reason — and stripping the no-op filters AD saves for an
"All" selection, which would otherwise let a question claim a filter its chart lacks. Teach
the comparator about a construct and the matching skip can go; do not make one convert by
hand. Chart type names are the convertor's, which are also the agent's — do not rename them. One
granularity is patched in `CONVERTOR_GRANULARITY_FIXES` (`core/granularity.py`, shared with the
chart execution): `week_us` → `WEEK_US` is a convertor
bug, the platform enum is `WEEK`.

**The snapshot is a plain-JSON contract.** `--snapshot-in`/`--snapshot-out` is what makes
the generator testable offline and iterable without re-fetching, and it is why the
generator reads the declarative analytics model rather than `sdk.visualizations`. Anything
that changes the fetch shape invalidates every saved snapshot.

**Scoring weights do not sum to 1.** `quality_score` is the fraction of boolean-valued keys
in `best_detail` that are true, falling back to `pass_at_k` when there are none (text
evaluators). `value_score` is `0.6 * quality + 0.2 * speed` — the 0.8 total is what the
code does; treat it as intentional unless you have checked with the owner.

### Fixture shapes

Group-by / attribute expectations in the alert-skill fixtures are written in AAC shape,
while the tool arguments the agent emits are AFM-shaped. Never deep-compare those two
directly — convert, or compare field by field. This applies specifically to the
attribute/group-by fields: `Filters` in the same fixtures is AFM-shaped on both sides and
is correctly deep-compared as-is. The attribute comparison itself lands with the
alert group-by work currently on `jt/gdai-2175-eval-alert-attributes`, so on `master` this
is guidance for the incoming code rather than a description of what is already there.

## Testing

Plain pytest under `tests/`, no cassettes — the agent is stubbed with
`unittest.mock`. Tests are named per capability (`test_agentic_*.py`), which is the
convention to follow when adding one.

`ty` is configured here with `allowed-unresolved-imports` for `openai.**` and
`gooddata_api_client.**`; do not widen that list to paper over a real typing problem.
