# Codex RTL Debug MCP

ZeroRepo can use Codex as the system-level RTL debugger while retaining the
existing planning/generation pipeline and objective verifier.

## Enable the backend

Configure the normal pipeline in `configs/zerorepo_config.yaml`:

```yaml
rtl_debug:
  backend: "codex"
  codex_use_llm_config: true
  diagnosis_policy: "kg_guided"
  max_trials: 30
  codex_multi_agent: false
  codex_timeout: 10800
```

With `codex_use_llm_config: true`, Codex uses the resolved pipeline `llm.model`,
`llm.base_url`, `llm.api_key` and `llm.reasoning_effort`. The endpoint must support
Responses API. DeepSeek supports this directly; the current configuration uses
`deepseek-flash` at `https://api.deepseek.com`. A private Codex profile and model
catalog are created for the run; credentials are passed through the child
environment, never through command arguments or the profile files. Global Codex
configuration is unchanged. Changing models/providers archives the previous
session and starts from current RTL instead of resuming a different provider.

Set `codex_use_llm_config: false` and `codex_profile: "<profile>"` to use a local
Codex CLI profile instead. `ZEROREPO_CODEX_BIN`, `ZEROREPO_CODEX_MODEL` and
`ZEROREPO_CODEX_USE_LLM_CONFIG` are optional overrides. In shared mode a model
override selects a model at the same endpoint. Only the run-scoped RTL Debug
MCP server is configured for shared mode.

Provider setup follows [DeepSeek's Codex integration](https://api-docs.deepseek.com/quick_start/agent_integrations/codex/)
and [Codex custom provider configuration](https://developers.openai.com/codex/config-advanced).

Readonly MCP calls are counted for experiment analysis but are not capped.
For trusted-case system debug, `max_trials` is a fixed cumulative candidate
budget for the run, capped at 30. Each edited candidate submitted to `evaluate`
consumes one trial, including lint failures, timeouts and verifier errors.
Repeating evaluation of the unchanged current candidate reuses its cached
result. No-change calls, reads, accept and rollback consume no trials. Resume,
MCP restart and another invocation of the same run do not add budget. The last
evaluated candidate can still be accepted or rolled back when the limit is
reached. Old limits above 30 are capped without discarding historical counters.
`ZEROREPO_CODEX_MULTI_AGENT` can enable Codex subagents for an explicit
experiment group; single-agent operation remains the default. The existing
`ZEROREPO_RTL_DEBUG_*` and `ZEROREPO_CODEX_*` environment variables remain
optional, higher-priority overrides for one-off experiments.

## Run layout and trust boundary

For each failing system simulation, `SystemDebugRunner` creates:

```text
debug_system/<top>/
├── codex_task/
│   ├── spec/       # initial specs, monitored as immutable
│   └── merged/     # the only accepted edit target (.v/.sv only)
└── codex_private/  # descriptor, baselines, candidates, KG config, logs
```

Codex starts with `codex_task/` as its workspace root under the Codex
`workspace-write` sandbox. The MCP server rejects symlinks, non-RTL files,
changed specs, stale candidates, and validation feedback that bypasses the
trial counter. The launcher also snapshots both visible trees before startup,
checks for out-of-scope files on exit, and restores a trusted baseline if the
MCP process exits dirty or cannot be reached.

The MCP server exposes exactly:

- `read_module_semantics`
- `query_rtl_kg`
- `trace_signal_cause`
- `get_signal_investigation`
- `record_debug_hypothesis`
- `list_vcd_signals`
- `probe_vcd`
- `run_check`
- `validate_rtl_changes`
- `get_debug_status`

Codex chooses the order in which it inspects the spec, RTL, KG, and waveform
evidence. The initial divergence is an advisory hint, not a required gate.
Codex edits RTL with its native file tools. A non-empty edit must go through
`validate_rtl_changes(action="evaluate")`. Codex may continue editing, explicitly
`accept`, or `rollback`. In trusted-case runs, acceptance chooses a working
baseline even if lint failed, functionality regressed, simulation timed out or
the verifier was unavailable. No mismatch threshold, neutral-patch limit or
secondary acceptance judge controls this choice. Results expose
`verification_status` (`pass`, `fail`, `unavailable`) and `metrics_available`.
Without reliable functional evidence, `mismatch_count` is null and old waveform
values are unavailable; static tracing remains usable. Only the final parent
verifier establishes PASS. Custom HDL acceptance and budgets remain unchanged.
Dynamic evidence is revision-tagged, and evidence becomes stale as
soon as the working RTL changes again.

Signal tracing defaults to `mode="step"`. Use `mode="cone"` for a bounded
upstream subgraph (`max_depth=3`, `max_nodes=100`; hard limits 12 and 1000).
`max_candidates` limits the displayed candidates, not dependency discovery.
Pass `hierarchy_path` relative to the DUT root (the root is `""`) when a module
has multiple instances, and `bit_range=[high, low]` to focus constant lanes.
Omitting an ambiguous instance returns the possible paths instead of selecting
a same-named waveform signal.

Every successful trace returns an `investigation_id`. Pass it to subsequent
traces to accumulate paths, observations and unresolved frontier; inspect it
with `get_signal_investigation(investigation_id, offset=0, limit=100)`.
Records bind to source, waveform and simulation revisions. Older records remain
readable as history and report `stale=true` after a revision change. Rollback
restores the baseline investigation; process restart preserves its identity.

Accepted graph wiring is used only when its source hash and connection facts
match the current RTL. Validated candidates use a private source-derived graph
overlay. Unsupported elaboration, expression or scheduling semantics remain
explicitly unresolved. Planning semantics expose the existing spec, skeleton
and plan together with candidate implementation associations; generation
contracts are not required, and the original skeleton does not constrain edits.

The visible task contains only deduplicated original specifications and editable
RTL. Skeletons, plans, contracts, generation logs and KG exports are not copied
into the task or injected wholesale into prompts. `read_module_semantics` reads
private planning material on demand: explicit focus wins, otherwise trusted-case
calls use matching signals in the current revision's investigation. When no such
focus exists, the tool returns a compact module summary. Missing associations
fall back to module context with their provenance stated. Planning and memory
reads are optional. Investigation summaries include a short dependency path,
up to three code candidates, evidence gaps and suggested calls.

## Graph-guided investigations

`rtl_debug.diagnosis_policy` selects `free` or `kg_guided`. The main configuration
enables `kg_guided`; callers omitting the field retain `free`. The environment
override is `ZEROREPO_DIAGNOSIS_POLICY`.

In guided mode, initial failures, failed candidate evaluations and failed
baseline reruns automatically seed a bounded upstream trace of the earliest
logged failing output. Other failing outputs remain available as alternative
starts. Initial context, status, checks and validation results include the same
persisted investigation ID, instance-aware frontier and suggested next calls.
Repeated status reads reuse it. Unmapped failing signals retain their names and
times; missing or unaligned waveforms leave static paths available with explicit
diagnostics. Sampling uncertainty never becomes an invented expected value.

Follow the frontier to locate assignments, then use waveform observations to
distinguish concrete hypotheses. An optional hypothesis workflow is:

```python
record_debug_hypothesis(
    investigation_id, statement="The enable branch fails to update this register",
    target_node_ids=[node_id], predicted_observation="enable=1 before the active edge")
probe_vcd(
    ["tb.dut.u_core.en", "tb.dut.u_core.q"], time_range=[100, 130],
    investigation_id=investigation_id, hypothesis_id=hypothesis_id,
    purpose="Distinguish a missing enable from a delayed update")
record_debug_hypothesis(
    investigation_id, hypothesis_id=hypothesis_id,
    assessment="supported", observation_ids=[observation_id])
```

Assessments (`proposed`, `supported`, `refuted`, `inconclusive`) are Agent
interpretations stored separately from measured observations. Retrieve both
with paginated `get_signal_investigation`. Every probe returns an observation
ID, evidence revision, requested signals and time range. Identical requests
reuse their cache and observation ID within that revision. Missing associations
are allowed; invalid or stale IDs produce warnings while waveform access remains
available. Three consecutive probes without new observations, hypothesis
changes or path expansion add an evidence-reuse/frontier reminder without
blocking the query.

`probe_vcd(detail="auto")` keeps the original response in free mode and displays
at most 12 representative rows in guided mode. `detail="summary"` explicitly
selects this view in either mode. Per-signal change statistics describe the
original returned rows, with source truncation stated separately.
`detail="full"` retrieves the original rows up to `max_rows`; DUT/reference
values remain accessible. Neither hypothesis recording nor a particular trace
call is a prerequisite for evaluating or accepting a patch. A lower mismatch
count alone does not establish a root cause.

Paths, hypotheses, observations and progress use a private versioned sidecar,
separate from artifact snapshots and original planning materials. Candidate
investigations refer to their parent as history; acceptance creates the new
baseline identity and rollback restores the prior baseline. Old sessions migrate
without resetting validation counters. Missing fresh simulation evidence,
including timeout results, disables dynamic diagnosis for that version while
retaining static tracing. Guided and free policies share the same working-baseline
acceptance rules and candidate budget; neither requires a particular tool call.

## Replay and comparison

Analyze an existing run and optionally replay its accepted RTL/waveform in a
temporary directory (no model calls and no writes to that run):

```bash
python scripts/analyze_rtl_investigation.py \
  --private-root <codex_private> --replay --output /tmp/diagnosis_replay.json
```

Prepare a `free`/`kg_guided` comparison using a recorded trusted-case descriptor:

```bash
python scripts/compare_rtl_diagnosis.py \
  --descriptor <codex_private>/run_descriptor.json \
  --output-root /tmp/rtl_diagnosis_comparison --trials 30
```

The default only prints a plan. Add `--run` to execute real verifier/model calls
in two new isolated runs with identical frozen RTL/specs, model configuration,
validation budgets and verifier (trusted-case budgets are capped at 30).
`--baseline initial` is the default;
`--baseline accepted` selects the recorded accepted baseline. Existing output
directories are rejected. Statistics distinguish automatic traces, Agent traces,
frontier continuations, waveform requests/cache reuse/characters, hypothesis
links, degradation reasons, validation counts, recorded tokens and wall time.
Analysis reads per-episode event files first and falls back to one aggregate log
when episodes are absent, avoiding double counting. Candidate evaluations,
accept/rollback decisions and native file-change/command events are reported
separately; a native file change is not a candidate trial.
Localization correctness requires fixture ground truth or manual analysis;
`--fault-location leaf.sv:12` optionally reports whether recorded candidates
include an externally labeled fault, with the matching revisions and instances.
This measures candidate inclusion, not confirmed root-cause selection. Tool
counts alone do not establish effectiveness. No patch-audit or additional
acceptance rule is enabled by either policy.

The read-only replay of the recorded `aes_inv_cipher_system_hard` accepted
baseline identifies `done` and `text_out` as outputs and creates an investigation
with 3 expanded nodes, 18 dependency edges, 2 code candidates and 16 frontier
states. Its waveform query returns 80 original rows or 12 summary rows under the
same observation ID. File sizes and modification timestamps of the source run
remain unchanged. This offline replay explicitly reports local AST fallback
without a KG service, incomplete AST/initialization semantics and unavailable
branch/edge evidence. It validates investigation availability and compression;
it does not demonstrate a repair-rate improvement. Real-model comparisons use
the separate `--run` entry above.

## Completion semantics

The Codex final message never determines pass/fail. A normal turn that leaves a
failing accepted baseline is automatically resumed in the same persisted Codex
session until it passes, consumes the validation-trial budget, hits the global
timeout, or encounters a process/security failure. Each MCP stdio process
restores the accepted baseline, evidence, and cumulative counters from private
state. On process exit, unresolved dirty or pending changes are rolled back.
The parent process then runs the system verifier again against the accepted
`merged/` tree and only copies that tree back into the normal ZeroRepo workspace
when the transaction is clean.

The private directory records `debug_status.json`, validation journals, Codex
JSONL events, stderr, accepted/candidate snapshots, and the final verifier
output for experiment analysis.
