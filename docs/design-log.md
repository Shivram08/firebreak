# Design log

Append-only. Newest entries at the bottom. Each entry: what changed, what failed, why.

## 2026-10-26: Project setup

- Repo initialized; `DESIGN.md` moved to `docs/` to match the layout in CLAUDE.md.
- **Dev environment: native Windows**, not WSL2. Installed `kind`, `helm`, and GNU `make` (ezwinports) via winget. Make recipes stay single commands that delegate to `uv run` / Python so they work under cmd and sh alike.
- **Data stores in Docker**, outside kind (ADR 0001). Machine has 15.4 GB RAM, so the cluster will run a trimmed OTel Demo (design §3.1, first mitigation).
- Python 3.12 installed through `uv`; system Pythons (3.11, 3.13) are not used.
- Code is pushed to GitHub at the end of each phase.

## 2026-10-26: P0 sandbox config (pre bring-up)

What changed:
- `common/kube.py`: `assert_sandbox_context()` plus guarded `new_api_client`, `kubectl_cmd`, `helm_cmd`. Beyond the context name, the guard requires `kind-firebreak` to point at a loopback API server, so a renamed context can't redirect cluster work. Kubeconfig merge follows kubectl (first definition wins).
- Charts pinned: opentelemetry-demo 0.42.6 (app 3.1.0, collector 0.160.0), chaos-mesh 2.8.6, eck-operator 3.5.0 with Elasticsearch 9.5.5. kind 0.33 with node `v1.35.8` (pinned by digest; inside ECK's supported 1.31–1.36).
- Elasticsearch via ECK, not the `elastic/elasticsearch` chart (stuck at 8.5.1, deprecated). ECK handles TLS, which read-only API keys need. File-realm users: `sandbox-logs-writer` (collector; create-only on `sandbox-logs-*`) and `sandbox-logs-reader` (read on `sandbox-logs-*` only; the P1 logs server mints its API key from it). Index template sets 0 replicas so the single node stays green.
- Collector logs go to ES with `logs_index: sandbox-logs` plus `logstash_format` (dated indices). The exporter ignores `mapping.mode` from config as of 0.160; the default `otel` mode applies.
- Demo trimmed: the demo's own LLM `agent`/`chatbot`/`mcp` (needs an external key and puts a second LLM in the system under test), `telemetry-docs`, Grafana, and OpenSearch are disabled. Locust is HTTP-only, 5 users (browser users are memory-heavy and nondeterministic).
- Chaos Mesh: containerd runtime, no dashboard or DNS server, `enableFilterNamespace` on, and only `otel-demo` annotated, so faults can't land elsewhere even with a bad selector.
- Alerting will use `alerts/poller.py`: the chart ships Alertmanager disabled.
- Host access: kind `extraPortMappings` (127.0.0.1 only) to NodePort twins of chart services, created by copying each service's own selector rather than guessing labels.
- Postgres 18 in Docker (ADR 0001). Init SQL creates `gt_writer` (insert, plus update of `cleared_at` only), `gt_reader` (select), and `firebreak_app` (no grants on `ground_truth`). `tests/security/test_ground_truth_roles.py` checks all of it in a testcontainer.

Dead ends and gotchas:
- `opensearch: null` in values doesn't remove the collector exporter (the collector chart merges config in a template); it rendered a literal null. The unused exporter is left in place instead.
- Recent ruff also formats Python blocks inside Markdown and rewrote DESIGN.md; `*.md` is now excluded.
- Windows PowerShell 5.1 `Set-Content -Encoding utf8` writes a BOM, which breaks import-linter's TOML parsing. Edit config files with the editor tools or sed.

## 2026-10-26: P0 bring-up, RBAC, fault harness

What changed:
- Host ports moved to 1xxxx (Postgres 15432, Prometheus 19090, ES 19200, Jaeger 17686, frontend 18080, Locust 18089). Other local stacks already held 5432, 9090, 9200, and 16686 (a native Windows Postgres service and two unrelated compose projects). Those projects were stopped, with the user's OK, to free about 3.5 GB of Docker memory.
- RBAC in `infra/rbac/`, exactly as design §5 states. The SAs live in `firebreak`, the Roles in `otel-demo`, and no tokens are automounted. Tests: `tests/security/test_rbac_manifests.py` (static; no wildcards, no cluster roles, verbs a subset of the design) and `test_rbac_live.py` (`kubectl auth can-i --as`).
- Fault catalog (`faults/catalog.yaml`, schema in `faults/catalog.py`): 7 entries, one per class. Params are a discriminated union per mechanism, so a bad entry fails at load.
- Injector (`faults/injector.py`): Chaos Mesh objects go in `chaos-mesh` (no agent RBAC there), labelled with the run id. Rollout faults are one strategic-merge patch carrying `kubernetes.io/change-cause`, so the new ReplicaSet looks like a normal deploy. Image bumps also bump `app.kubernetes.io/version`. Undo info lives in `.firebreak/active-faults.json` (git-ignored). `clear` also deletes every harness-labelled chaos object, in case state was lost.
- deploy_regression image: `ghcr.io/open-telemetry/demo:3.1.1-currency`, built from the real 3.1.0 image with an entrypoint that SIGSEGVs the service ~40 s after start, giving a crash loop with exit 139. Built locally and `kind load`ed; never pushed. A tag that doesn't exist upstream was rejected as a mechanism: the pull would fail, the old pod would keep serving, and there would be no fault.

Open questions:
- **P4: rollback needs to read ReplicaSets.** `rollback_deployment(service, to_revision)` needs the target revision's pod template, which lives on a ReplicaSet. Design §5 grants the remediator only get/patch on deployments. Options: add get/list on `replicasets` to `firebreak-remediator` (read-only, same namespace), or have the API resolve the template with reader credentials and pass it in the action. Decide in P4, with the user's approval, since it touches RBAC.
- If upstream ever publishes `3.1.1-currency`, the local tag shadows it. Fine while the chart is pinned to 3.1.0.

Gotchas:
- A freshly created NodePort accepts TCP on the Docker Desktop port forward before kube-proxy forwards it; the first TLS handshake died with `UNEXPECTED_EOF`. `wait_for_host_port()` now polls until any HTTP reply arrives.
