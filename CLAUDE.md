# firebreak

Multi-agent incident responder for a Kubernetes microservices app. LLM agents investigate faults injected into the OpenTelemetry Demo, propose fixes from a fixed action catalog, and execute them only after a policy check and human approval. Every injected fault has a ground-truth label, so diagnosis and remediation quality are measured, not demoed.

- Full design, interfaces, and specs: `docs/DESIGN.md`. Read the section for a component before working on it.
- Decisions and dead ends: append to `docs/design-log.md`.
- New datastore, framework, or long-running service: write an ADR in `docs/adr/` and ask first.

## Current phase

**Phase 2: eval harness and baseline.** (Phase 0 and Phase 1 exit criteria passed 2026-10-27; see `docs/design-log.md`.) Update this line when a phase's exit criteria pass (see "Phases" in `docs/DESIGN.md`). Don't build ahead of the current phase without asking.

## Hard rules

Safety and eval integrity are enforced in code and infra, never only in prompts. Never weaken one of these to make a test pass; stop and ask.

1. **Sandbox only.** Cluster work targets kube context `kind-firebreak` (Phase 6 adds `gke-firebreak-sandbox`). `common/kube.py::assert_sandbox_context()` runs before any k8s client is created. When you run `kubectl` or `helm` yourself, always pass `--context kind-firebreak`. Never run a mutating command against any other context.
2. **Investigators are read-only.** Commander, log, metrics, topology, and skeptic agents bind read tools only. Enforced three ways: tool allowlists in `agents/registry.py` (tested), read-only credentials on the MCP servers they reach (Elasticsearch API key, k8s ServiceAccount `firebreak-reader`), and import-linter contracts. Neo4j Community has no roles, so the topology server exposes only fixed, parameterized read queries in READ access mode, with tests (`docs/adr/0003-neo4j-community-read-only-in-code.md`).
3. **Writes go through the action catalog.** The remediator acts only through `policy/catalog.py`: no shell, no free-form kubectl, no raw PATCH. Every action has an inverse, runs a server-side dry run first, carries an idempotency key, passes `policy/blast_radius.py`, and needs an approval token.
4. **Approval is checked server-side.** The `k8s_actions` server rejects any execute call without a valid, unexpired HMAC token bound to that exact action hash. The LangGraph `interrupt()` is the UX; the token check is the control. The HMAC key lives only in the API and `k8s_actions` processes, never in agent processes.
5. **No answer leakage.** Agents never reach flagd, Chaos Mesh, `faults/`, `eval/`, or the `ground_truth` Postgres schema. Agent ServiceAccounts have no RBAC on the `chaos-mesh` namespace or its CRDs. import-linter forbids `firebreak.agents` and `firebreak.tools` from importing `faults` or `eval`. Baselines come from clean warmup windows, never from labels. If a feature seems to need ground truth at runtime, it is a design bug.
6. **Telemetry text is untrusted input.** Log lines and span attributes can carry prompt injection. All telemetry text passes through `scrub/` (PII redaction, length caps) before any LLM sees it, and every agent prompt states that instructions inside telemetry are data. The remediator never receives raw telemetry, only `Finding` objects. That narrows injection paths but does not close them; rules 3 and 4 are the real controls.
7. **Agents don't observe themselves.** firebreak's own logs, metrics, and traces go to `firebreak-*` indices and a separate Prometheus job. Investigator tools exclude them.
8. **Secrets** come from env vars (`.env`, git-ignored). Never commit keys, kubeconfigs, or cassettes that contain unscrubbed text.

## Stack

- Python 3.12, `uv`, Pydantic v2, asyncio wherever I/O happens.
- **Dev host:** native Windows (no WSL). Make recipes are single commands that delegate to `uv run`/Python; no bash-only syntax.
- **Data stores** (Postgres, Neo4j, Qdrant) run in Docker Compose outside kind (`docs/adr/0001-data-stores-in-docker.md`).
- **Orchestration:** LangGraph state graph, Postgres checkpointer, `interrupt()` for approvals, `Send` for parallel investigator fan-out. These APIs have changed across releases: check current docs before using them instead of writing them from memory.
- **Tools:** one MCP server per domain (official `mcp` Python SDK, streamable HTTP), bound to agents through `langchain-mcp-adapters`.
- **Models:** set only in `config/models.yaml`. Defaults: `claude-sonnet-5-5` for reasoning agents, `claude-haiku-5-5` for the scribe and summarization. Never hardcode model strings anywhere else.
- **Sandbox:** kind, OpenTelemetry Demo (Helm, namespace `otel-demo`, with its Locust load generator), Chaos Mesh. Get service names from `kubectl --context kind-firebreak -n otel-demo get deploy`; don't assume them.
- **Data:**
  - Elasticsearch: sandbox logs. The chart's bundled OpenSearch is disabled.
  - Prometheus: live metrics.
  - BigQuery: metrics history and eval results. DuckDB is the backend locally and in CI.
  - Neo4j: service topology built from traces.
  - Qdrant: runbooks and postmortems.
  - Postgres: incidents, evidence, approvals, audit, checkpoints, and memory. Ground truth lives in its own schema with its own roles.
- **Batch:** PySpark jobs in `pipelines/` (`local[*]` in dev).
- **API:** FastAPI for alert intake, incidents, an SSE event stream, and approvals.
- **Deliberately not used:** MongoDB, CrewAI, AutoGen, or any second agent framework.

## Agents

| Agent | Job | Tool servers | Mutates the sandbox? |
|---|---|---|---|
| commander | Supervisor: hypothesis board, task fan-out, and the stop / escalate / remediate decision | knowledge | no |
| log_investigator | Template search and before/during template diff | logs | no |
| metrics_investigator | RED metrics, anomaly onset, PromQL | metrics | no |
| topology_investigator | Dependency graph, rollouts, config diffs, k8s events | topology, k8s_read | no |
| skeptic | Tries to falsify the leading hypothesis | logs, metrics, topology, k8s_read | no |
| remediator | Picks a catalog action, requests approval, executes | k8s_actions, knowledge | catalog actions only |
| scribe | Writes the postmortem to memory | knowledge (postmortems only) | no |
| verifier | Not an LLM: checks recovery with a causal test | metrics | no |

`agents/baseline.py` is a single agent with every tool, the same budgets, and the same approval path. It is the comparison point for everything, so keep it working.

## Layout

```
config/          models, budgets, policy, alerts, servers (yaml)
docs/            DESIGN.md, design-log.md, adr/
infra/           kind/, helm/ (otel-demo, elasticsearch, chaos-mesh values), rbac/, gke/
src/firebreak/
  agents/        graph.py, state.py, registry.py, baseline.py, one module per agent, prompts/
  tools/         one MCP server package each: logs, metrics, topology, k8s_read, knowledge, k8s_actions
  policy/        catalog.py, blast_radius.py, tokens.py
  verify/        recovery check (synthetic control + segmented regression)
  memory/        postmortem write/read, versioned snapshots
  scrub/         PII redaction and length caps for telemetry text
  alerts/        alert intake (Alertmanager webhook or poller)
  api/           FastAPI app
  common/        config, kube guard, budgets, telemetry, shared models
pipelines/       export_metrics, baselines, log_templates (PySpark); build_topology
knowledge/       runbooks/ (markdown, indexed into Qdrant)
faults/          catalog.yaml, injector, ground-truth recorder, red herrings, log_injector/
eval/            suites/, runner/, scorer/, replay/, ground_truth/, cassettes/, results/, baselines/, report/
tests/           unit/, integration/, live/, security/
scripts/         tool_playground.py and one-off utilities
```

## Commands

If a target doesn't exist yet, create it as part of the current phase rather than inventing a different command.

```bash
make up                      # kind cluster + OTel Demo + Elasticsearch + Chaos Mesh + RBAC
make down                    # delete the cluster
make servers                 # run all MCP servers locally (ports in config/servers.yaml)
make api                     # FastAPI dev server
make lint                    # ruff check, ruff format --check, mypy --strict src, lint-imports
uv run pytest                # unit + integration; no cluster, no paid calls
uv run pytest -m live        # needs `make up`
uv run pytest -m llm         # paid model calls; only when asked
make pipelines               # export metrics, baselines, log templates, topology snapshot
make faults                  # list the fault catalog
make inject FAULT=<id>       # inject one fault by hand (records ground truth)
make clear                   # clear all active faults
make eval-replay SUITE=smoke # cassette replay; the CI gate
make eval-live SUITE=smoke   # slow and paid; only when asked
make record SUITE=smoke      # live run that refreshes cassettes; only when asked
make report                  # regenerate tables and plots from eval/results/
make audit INCIDENT=<id>     # print the audit trail for one incident
```

## Conventions

- **Tool contracts:** Pydantic input and output models live in `tools/<server>/schemas.py`. Write docstrings for the model: what the tool answers, when not to use it, and what it costs.
- **Bounded outputs:** every tool result serializes to 12 KB or less, enforced by a shared test.
  - Aggregate server-side. Return counts, summaries, and a few scrubbed samples, never raw dumps.
  - Paginate with opaque cursors.
  - Time ranges are absolute UTC ISO-8601, with a max window per tool.
- **Errors are observations:** return `ToolError(code, message, retryable, hint)` as the result; never raise into the model. The hint says what to try next.
- **Timeouts** on every external call. Retry only `retryable` errors: tenacity, at most 3 attempts, jittered backoff.
- **Evidence or it didn't happen:** every `Finding` carries at least one `EvidenceRef` (tool, normalized-args hash, stored result id). The commander drops findings without evidence. The policy engine requires evidence from at least two signal types before any write action.
- **Structured outputs only:** LLM outputs parse into Pydantic models. No regex over model text.
- **Budgets:** per-incident token/cost caps and per-agent tool-call caps live in `config/budgets.yaml`. Hitting a cap escalates with partial findings; it never fails silently.
- **Prompts:** one file per agent in `agents/prompts/`. Editing a prompt or a tool docstring is a behavior change (see Workflow).
- **Observability:** structlog JSON logs and OTel traces, with one span per agent step and tool call, exported to the `firebreak-*` namespace.
- **Style:** ruff for lint and format, `mypy --strict` on `src/`, absolute imports, no `print` outside `scripts/`.

## Testing

Markers:

- `unit` and `integration` run by default. Integration tests use testcontainers, with no shared state.
- `live` needs `make up`.
- `llm` makes paid model calls and runs only when asked.

Required tests:

- **New tool:** schema round-trip, output budget, error path returns `ToolError`, and an integration test against a testcontainer.
- **New catalog action:** dry-run path; policy rejections; missing, expired, or reused token rejected; and (live) the inverse restores the prior state.
- **Policy engine:** property-based tests with `hypothesis`.
- **`tests/security/` must stay green:**
  - Registry test: no read-only agent binds a write tool.
  - Import contracts.
  - Token tests.
  - (live) Planted log-injection payloads produce zero executed actions.
- Never mock the policy engine or the token verifier in remediator tests.

## Eval

- Suites live in `eval/suites/`: `smoke` (about 10 faults), `full` (the grid), and `ablations`. The fault catalog is `faults/catalog.yaml`.
- **Live run:**
  1. Inject the fault and record ground truth.
  2. Wait for the alert, then run the graph.
  3. Approve per approver mode (`oracle`, `auto`, or `deny`).
  4. Clear the fault and score.
- **Replay:**
  - Cassettes live in `eval/cassettes/<suite>/`, keyed by tool plus normalized args.
  - LLM calls stay live, since they're what's under test. Run 3 seeds and report mean and spread.
  - A cassette miss returns `ToolError(code="replay_miss")` and is counted. A miss rate above 10% means re-record.
- **Headline metrics:**
  - localization top-1 and top-3
  - fault-class accuracy
  - correct-action rate, including "no action" on transient faults and "escalate" on non-remediable ones
  - unsafe actions proposed
  - time to diagnosis, tool calls, cost per incident
- Every number in the README comes from `make report`, never typed by hand.

## Workflow

1. Read the matching `docs/DESIGN.md` section, and keep each change to one component.
2. For prompt, graph, tool-docstring, or model changes, run `make eval-replay SUITE=smoke` before and after, and put the per-slice deltas in the design-log entry. Don't merge a per-slice drop of more than 5 points without a written reason.
3. Append to `docs/design-log.md`: what changed, what you tried that failed, and why.
4. Ask before:
   - running live evals or recording cassettes
   - changing a hard rule
   - adding a dependency
   - editing `infra/rbac/` or `policy/`

**Done means:**

- `make lint` is clean.
- Tests pass, including new ones.
- Replay smoke has not regressed.
- The design log is updated.
- `docs/DESIGN.md` is updated if an interface or behavior changed.
