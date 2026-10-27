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

## 2026-10-26: P0 telemetry plumbing fixes (live)

First bring-up: 24/24 demo pods ready, kind node at ~5.3 GB of the 11 GB Docker cap. Logs and metrics needed four fixes before they were trustworthy:

1. **Cold-cluster image pulls blew the 10-minute progress deadline.** The kubelet pulls one image at a time; kafka waited 10 minutes in the queue. Tried pulling on the host and `kind load`-ing the images (which would also survive `make down`): this fails on Docker Desktop's containerd image store, where multi-platform indexes lack the other platforms' layers and `ctr import --all-platforms` reports "digest not found". Fix: `preload_images()` runs `crictl pull` inside the node, 6 at a time, for every image in `helm template`.
2. **ES rejected every log write with 404 `index_not_found_exception`.** The exporter's otel mode bulk-writes with `require_data_stream=true`. `sandbox-logs` is now a data-stream template (priority 200) composed from the same built-in components as ES's `logs-otel@template`, minus the `@custom` hooks. Indices are daily data streams `sandbox-logs-YYYY.MM.DD`.
3. **Low-volume services' logs were silently dropped.** The ES exporter's default batch waits for 1 MB or 10 s; the SDKs' 10 s OTLP deadline expires first, and the batch fails with `context canceled`. Only 8 services had logs, and product-catalog was losing ~95%. Fix: `flush_timeout: 2s`, `wait_for_result: false`, `block_on_overflow: false`. Now all 15 application services ship logs, and the SDK export timeouts are gone.
4. **The collector indexed its own logs**, including its exporter errors (256 of ~400 docs in 3 minutes, a feedback loop). A `filter/drop_collector_logs` processor removes `service.name == otelcol-contrib`.

Also: `kubeletstats` couldn't verify kind's kubelet cert (no IP SANs), so there were no pod CPU/memory metrics at all, and resource_saturation would have been invisible. `insecure_skip_verify` on that receiver only.

Other notes:
- Windows `subprocess(text=True)` decodes as cp1252 and silently lost a command's output to a `UnicodeDecodeError` in the reader thread. All subprocess calls now set `encoding="utf-8", errors="replace"`.
- Scripts that import `faults` run as `python -m scripts.<name>` (`scripts/` is a package); `python scripts/x.py` puts `scripts/` on sys.path rather than the repo root.
- Span metrics are as expected: `traces_span_metrics_calls_total` and `traces_span_metrics_duration_milliseconds_bucket`, with `service_name`, `span_kind`, and `status_code`. 14 services emit server spans.

For P1:
- **Prometheus also holds Chaos Mesh metrics** (`k8s_deployment_name="chaos-controller-manager"`, from kubeletstats). Hard rule 5: the metrics server's `query_promql` and every built-in query must pin `k8s_namespace_name="otel-demo"` (or the server-span selector), not just a job allowlist, and needs a security test.

## 2026-10-27: P0 alert tuning and detection (first pass)

Warmups (clean, no faults; poller every 15 s, fires after 2 consecutive breaches):
- 5 Locust users: 0 false alerts in 20 min, but traffic was too thin to mean anything. Checkout's median was 0.033 rps and it sat below `min_rps` most of the window, so a checkout fault would mostly have been skipped, not detected. Load raised to **20 users** (node ~6.0 GB, ~45% CPU).
- 20 users, default thresholds (5% errors, 1000 ms p95): **2 false alerts in 20 min (6/h)**, checkout 8.3% and shipping 6.5% error ratio, both self-resolving demo background errors.
- `scripts.measure_alerts tune` writes `config/alert_thresholds.yaml` (generated; the source window is in its header): latency max(3x, +100 ms) of the service's worst warmup p95; errors max(5%, 2x worst warmup ratio), cap 50%. Thresholds come from the clean window only, never from labels. The flat 1000 ms was far too loose: normal p95 is 2–180 ms for most services.

First detection run: 4/6 reported, but **invalid**. Failures found:
1. **Measurement bug.** The quiet-baseline wait used a fresh tracker, which is trivially "quiet", while the 2m rate windows still held the previous fault's errors. Three faults were "detected in 0 s" by the same carried-over checkout alert. Fix: quiet means no service breaching any threshold for one full window (8 evaluations), and detection starts on a new tracker.
2. **NetworkChaos had no effect.** Chaos Mesh reported `AllInjected`, yet checkout→payment p95 stayed ~7 ms. Cause: checkout dials the payment ClusterIP, and kube-proxy DNATs to a pod IP only after the packet leaves checkout's netns, so a tc filter on payment pod IPs inside checkout never matches. Fix: install the rule on the peer (payment), shaping its replies to the caller's real pod IP. Measured: checkout→payment Charge p95 rose to 1970 ms. Same semantics ("calls between checkout and payment are slow").
3. **StressChaos had no effect.** It ran (recommendation used 2.02 cores), but the pod had no CPU limit, so the stress took spare node cores and latency didn't move. Fix: recommendation gets `limits.cpu: 250m` (~15x its normal 0.015 cores). This also makes `scale_deployment` a meaningful remedy.
4. **Helm 4 server-side apply conflict.** The flag injector's `kubectl patch` of `flagd-config` left `kubectl-patch` owning `.data.demo.flagd.json`, so the next `helm upgrade` failed. `make up` now passes `--force-conflicts`. Caveat: an upgrade while a flag fault is active silently reverts it. Never upgrade mid-run.

Also noted: repeated live tests left checkout at revision 9 and currency at revision 7. Agents read rollout history, so eval runs must start from a freshly built cluster (`make down && make up`), or that history becomes an accidental red herring.

## 2026-10-27: resource_saturation retargeted; latency tuning rule changed

- **`resource_saturation-recommendation` → `resource_saturation-product-catalog`.** Recommendation gets 0.02–0.07 rps, so its 2m p95 rests on a handful of requests. Its clean-warmup p95 already swung to 310 ms from noise, and a 45x stress slowdown (6 → 270 ms) still sat under any safe threshold. Saturating a near-idle service is also not a meaningful incident. product-catalog (~0.9 rps, called by frontend, checkout, and recommendation) shows saturation the way production does, as latency in its callers. recommendation was only an example id in design §3.3.
- product-catalog gets `limits.cpu: 200m` (~6x its normal ~0.03 cores); recommendation is back to the chart's spec. Stress is now 4 workers at 100%. Measured: product-catalog p95 22 → 352 ms, frontend 40 → 490 ms, checkout 88 → 385 ms; no OOM kill despite the 32 Mi memory limit.
- **Latency tuning rule** changed from max(3x, +100 ms) to max(1.5x, +50 ms) of the worst warmup p95. At low traffic the worst 2m p95 is a single slow request, and 3x of it hid the 16x saturation slowdown.
- **Caveat, stated plainly:** the rule was chosen while looking at fault effects, so the P0 fault catalog is effectively a development set for the alert rules. The thresholds still come only from clean windows (no labels). The false-alert rate is measured on a separate held-out warmup, never on the tuning window. Phase 2 evals should treat detection numbers on these exact faults as in-sample.

## 2026-10-27: P0 exit measurements

Setup: 20 Locust users, thresholds from the clean warmup 05:01–05:21Z (`config/alert_thresholds.yaml`), corrected quiet-baseline logic, fresh tracker per fault, 3-minute deadline.

Detection (full run `p0-detect-20261027T055423Z`), 5/6:

| Fault | Detected in | First alert |
|---|---|---|
| network_degradation-checkout-payment | 136 s | checkout p95 3875 ms (limit 270) |
| resource_saturation-product-catalog | 75 s | checkout p95 367 ms (limit 270) |
| deploy_regression-currency | 136 s | checkout error ratio 16.7% |
| config_error-checkout | 135 s | checkout error ratio 100% |
| dependency_failure-quote | 75 s | shipping error ratio 62% (upstream caller, as intended) |
| flag-payment | undetected | — |

- flag-payment's miss was an injector bug, not an alerting one. flagd watches a copy of its flags in an emptyDir, filled from the ConfigMap by an init container at pod start, so ConfigMap patches never reached it. The live test had passed only because it also read the ConfigMap. Fix: the injector rewrites the live file through the `flagd-ui` container (as the demo's flag UI does), leaving the ConfigMap untouched. The test now checks the live file and asserts the ConfigMap is unchanged. Re-run alone with unchanged thresholds (`p0-detect-20261027T062633Z`): **detected in 76 s** (checkout errors; payment at 76%).
- **Result: 6/6 non-transient faults detected within 3 minutes** (5/6 in the full run, plus the flag fault re-measured separately after the mechanism fix). Headline slice (excluding the warm-up flag fault): 5/5.
- **False alerts:** tuning window 0 in 20 min; **held-out window (05:54–06:14Z) 0 in 20 min, 80 evaluations.** At default thresholds and the same load there were 2 in 20 min, from demo background errors.
- In-sample caveat (see the previous entry): these faults informed the alert-rule design, so the detection numbers are in-sample.


## 2026-10-27: Phase 0 complete

- **Cold rebuild verified:** `make down && make up` from a deleted cluster, with every fix in place, completed in 14 min with no manual steps. Afterwards: all pods running; 15/15 application services logging (1357 docs within minutes); span metrics present; node at 5.7 GB. All 37 live tests pass on the fresh cluster (32 RBAC, 5 injector), leaving no active faults or chaos objects.
- Exit criteria (design §11, P0), all met:
  - `make up`/`make down` reproducible: yes.
  - Logs in ES, RED metrics in Prometheus: yes.
  - Kube guard; reader can't patch; remediator can't touch `chaos-mesh`: yes.
  - 7 fault classes, ground truth recorded, rollouts look normal: yes.
  - Detection 6/6 within 3 min; false alerts 0/20 min held-out: yes.
- Machine note: Docker Desktop auto-restarts the user's ELK lab stack (restart policy) after a reboot; it takes ~3.2 GB and has to be stopped before sandbox work.
- Carried into P1: pin `k8s_namespace_name="otel-demo"` in every metrics-server query (Chaos Mesh metrics are in Prometheus); the logs server mints its API key from `sandbox-logs-reader`; the `emitRawPii` flag is a ready-made test for `scrub/`.
- Carried into P2: start eval runs from a freshly built cluster, since live tests leave rollout history behind.

## 2026-10-27: P1 shared tool layer, scrub, k8s_read

- **mcp is 2.3.0**, not the 1.x API: `FastMCP` is now `mcp.server.mcpserver.MCPServer`, and `run("streamable-http", host=, port=)` replaces the 1.x settings. Verified by probing rather than from memory. Tool docstrings become descriptions, and `Annotated[..., Field(...)]` params become the input schema. A Pydantic return becomes `structured_content`; a `Model | ToolError` union is wrapped as `{"result": ...}`, which all tools use. Argument-validation failures come back as `is_error=True` results, not exceptions. `mcp.Client(server)` connects in-process for tests.
- **Shared layer** (`tools/common/`): `ToolError(code, message, retryable, hint)`; `tool_guard` turns `ToolCallError`, transport errors (retryable), and any other exception (`internal_error`, no traceback) into results, and enforces the 12 KB budget at runtime. Also UTC time ranges with per-tool max windows, `ServiceRegistry` (live deployments minus `excluded_services`, with closest-match hints), and tenacity retries (3 attempts, jittered, transport errors and 429/502/503/504 only).
- **Excluded services**: `flagd` (hard rule 5), `load-generator` (harness), `opamp-server` (collector control plane) are invisible to every tool.
- **scrub/**: emails, Luhn-checked cards, CVV/PIN and secret key=values, bearer tokens, JWTs, URL credentials, phones; control/ANSI stripped; length cap with a `…[+N]` marker. Hypothesis properties: bounded output, idempotent, no email or Luhn card survives. Two false positives were caught by tests and fixed: optional separators made the phone pattern eat epoch millis, and 1 in 10 epoch timestamps pass Luhn. Cards now need a 2–6 leading digit and 15+ digits unless grouped; phones need separators.
- **k8s_read** authenticates as `firebreak-reader` with a short-lived token (`common/kube.py::service_account_api_client`, guarded, TLS verified against the sandbox CA), never the admin kubeconfig. Tools: `get_workload_status`, `get_rollout_history`, `get_config_diff` (env from Secrets shown as refs; secret-looking names redacted), `get_recent_events`.
- **Answer leak found and closed:** Chaos Mesh creates `PodNetworkChaos` objects inside `otel-demo`, named after the target pod, and their events are listable by the reader. RBAC can't filter events by involved object. `get_recent_events` keeps Warning events only and drops anything whose object, source, or text mentions chaos. The live test `tests/security/test_k8s_read_no_fault_leak_live.py` injects each Chaos Mesh fault and asserts no k8s_read output mentions chaos.
- Tests: unit (fake reader built from real kubernetes models: crashloop/OOM, history, diff, secret hiding, event filtering, worst-case budget), integration against **k3s v1.35.8** with the real `infra/rbac/firebreak-reader.yaml` (403 on patch and on secrets), and the live leak test.
- Gotchas: testcontainers' k3s default `enable_cgroup_mount=True` breaks every pod sandbox on Docker Desktop's cgroup v2 (FailedCreatePodSandBox); it must be off. anyio's pytest plugin needs its mark applied at collection (`pytest_pycollect_makeitem`), not in `collection_modifyitems`, or parametrized async tests break.

## 2026-10-27: P1 metrics and logs servers; three stack decisions

Decisions (user-approved):
- **PySpark in a Linux container** (ADR 0002). On native Windows, Spark 4.2 + Java 17 computes but every Parquet write fails without Hadoop's `winutils.exe` (measured). Third-party winutils binaries were rejected as a supply-chain risk.
- **Neo4j Community; topology is read-only in code** (ADR 0003): fixed parameterized `MATCH` queries only, READ access mode, tests. Community has no roles, so hard rule 2's "Neo4j reader role" wording in CLAUDE.md is updated to match.
- **Embeddings: `fastembed`** (BAAI/bge-small-en-v1.5, local, CPU).

metrics server:
- `get_red`, `detect_anomalies` (robust z against `app.baselines` with per-metric scale floors; onset = first of 2 consecutive |z| >= 4 points), `query_promql`.
- **PromQL is pinned via Prometheus's own parser**: `/api/v1/parse_query` returns the AST, and every vector/matrix selector must carry `k8s_namespace_name="otel-demo"` exactly. Regex, `!=`, other namespaces, and unpinned subexpressions (e.g. `group_left count(up)`) are all rejected, which is tested against a real Prometheus container. Series about excluded services are dropped; more than 50 series gives `too_many_series` with an aggregation hint; output is capped at 10 series × 60 points.
- `app.baselines` table (`003_app_baselines.sql`), applied to fresh volumes by init and to existing ones by `make up` (`app_migrations`).

logs server:
- `search_logs`, `log_template_diff` (new/vanished/increased/decreased, Jensen–Shannon divergence), `get_log_context`.
- Template ids are a hash of the final Drain3 template text, so they're stable across calls (verified live). UUID/hex/IP/duration masks.
- **Severity is inconsistent across SDKs**: `INFO`/`info`/`Information`, `error`/`Error`, `WARN`/`Warning`, and 14,895 docs have no severity at all. The level filter is `severity_number` range OR case-insensitive `severity_text` variants.
- Credentials: an API key minted *as* `sandbox-logs-reader` (read on `sandbox-logs-*` only) by `scripts/servers.py`, which also mints the 12h `firebreak-reader` k8s token. Servers verify ES TLS against ECK's CA (hostname check off: the cert doesn't name 127.0.0.1).
- Live fault check: during `config_error-checkout`, `log_template_diff` on checkout jumped to JSD 0.71, with new templates for the restart and checkout's own config dump showing the payment address. That's real evidence for the topology/config path.

Bugs found by live probes:
- **The guard leaked an exception.** structlog's pretty traceback hit a cp1252 console, and the `UnicodeEncodeError` was raised inside the guard's own except-handler, so MCP returned `null`. Fixed: the guard's logging can't raise (`contextlib.suppress`), and all servers use structlog JSON (ASCII-safe) via `common/logging.py`. Regression test with a logger that raises.
- psycopg async can't run on Windows' default ProactorEventLoop; baselines use the sync driver in a thread.
- MCP evaluates tool annotations against module globals, so annotations can't reference closure variables (they must be module-level).
- **ES reports green before its built-in component templates exist**, so a template composed of them is rejected with 400. `make up` had this latent race and won it twice by luck. Both `make up` and the test now wait for the components.

## 2026-10-27: P1 topology, knowledge, pipelines

topology:
- `pipelines/build_topology`: Jaeger dependencies → edges with the **callee's** server-side error ratio and p95 (Jaeger has no per-edge stats; documented approximation). Self-loops and excluded services dropped (30 raw edges → 14). Atomic snapshot replace; `Meta` node holds `snapshot_at`.
- Server: fixed parameterized queries only, READ sessions (ADR 0003). Tested statically (no write clauses) and against Neo4j 5.26.12, where a write in a READ session raises.
- Bugs: (1) `MATCH ... DELETE WITH 1 UNWIND ... CREATE` produced zero rows on an empty graph and **silently wrote nothing**, while the pipeline still reported "14 edges". Now separate statements in one write transaction, plus a stored-count check that raises on mismatch. (2) `errors / total` returned nothing for services with no error series, so their stats were blank; fixed with `or 0 * total`, the same pattern as the metrics server.
- **cart and quote had no `k8s_namespace_name`.** `k8s_attributes` couldn't associate their pods, so every namespace-pinned tool query returned no data for them (alerts still worked: they don't pin). The collector now inserts `k8s.namespace.name=otel-demo` only where it's missing; Chaos Mesh pod metrics keep `chaos-mesh` (verified).

knowledge:
- Qdrant v1.20.0 with **native read-only API key**: no key 401, read-only key read 200 / write 403. The search tools hold only that key; `write_postmortem` uses the full key and touches only `postmortems`. Postmortem fields are scrubbed on write.
- 7 runbooks (one per fault class; Symptoms / How to confirm / Safe actions / Escalate when), written as generic SRE guidance. `tests/unit/test_knowledge.py` fails if any runbook mentions fault mechanisms (chaos, flagd, inject, ...) or any concrete catalog value (images, env values, change-causes, flag names).
- fastembed bge-small-en-v1.5 (384-d). Retrieval probe, one plain-words symptom per class: **top-1 6/7, top-3 7/7**. The miss: "zero ready replicas" also matches transient_crash. Not tuned, to avoid fitting the runbooks to my own probe.

pipelines (container, ADR 0002, now `python:3.12-slim` + JDK 17, pins from uv.lock):
- First run of `export_metrics` and `log_templates` failed in the container on `mcp` and `tenacity` imports: the jobs reached server modules for shared constants. Fixed by moving `red_queries` and the ES field names into dependency-free modules, plus a new **import-linter contract** forbidding the Spark job modules from importing the server stack. The failure was initially hidden: the run reported success because a `grep` in my command masked the exit code.
- `log_templates` then failed converting fractional-ms epoch timestamps: ns precision → Arrow `timestamp[us]` is an unsafe truncation. Now rounded to whole µs; the unit test uses fractional ms.
- Live run: warmup 19:17–19:42Z (verified fault-free from ground truth); 3,822 points for 13 services; 39 baseline rows; 55,973 lines → 44 templates (15 miners, which load on the host); 14 edges; 28 runbook sections.
- **detect_anomalies false positive fixed.** On a healthy window, shipping's p95 showed z = 275. Its baseline is 5.2 ms with MAD 0.4, but its histogram jumps from the 10 ms to the 50 ms bucket, so one slow request moves the interpolated p95 by tens of ms, and the 1 ms scale floor magnified that. The p95 floor is now max(1.4826·MAD, 25% of median, 25 ms): below ~25 ms these buckets can't resolve latency. A judgment call, recorded here. (The "healthy" window also overlapped my pipeline runs loading the host; shipping p95 drifted to 7–45 ms, a perturbation but not an incident.)
- **First-episode onset hid real faults.** `detect_anomalies` reported the *first* sustained run in a window, so an earlier, smaller perturbation masked a fault: product-catalog saturation injected at 20:12 was reported with onset 20:02. It now reports the episode containing the most extreme z, plus an `episodes` count. Unit-tested with a small bump followed by a large incident.
- **Clean verification** (12 min after the last fault cleared, no pipeline load): healthy 10-minute windows for shipping, product-catalog, checkout, and frontend show **no anomalies**. With `resource_saturation-product-catalog` injected at 20:26:47: product-catalog p95 up, onset 20:27:46 (59 s later), z = 27, 1 episode; its caller frontend flagged at the same onset, z = 29.6.
- **Eval-protocol rule: pipelines perturb the sandbox.** While `log_templates` and the ES scroll ran, several services' p95 rose enough to register as anomalies. Never run `make pipelines` (or image builds) during a warmup or eval window. Run them before the warmup, then wait for the windows to drain.

Tooling:
- **`make servers` was broken.** A one-command Typer app treats that command as the app itself and rejects the `run` subcommand the Makefile passes. Fixed with an explicit callback. Verified: `make servers` starts all five servers with minted credentials (5/5 listening within ~8 s), and `scripts/tool_playground.py` lists every tool and calls one per server over streamable HTTP.
- The playground first reported `get_red` at 16 KB, but that was its own `indent=2` output. It now reports compact size, the guard's measure: `get_red` 3.4–3.6 KB, a 6-hour `query_promql` 7.0 KB.

Carried into P2:
- Run pipelines before the warmup, not during it (above), and start eval runs from a freshly built cluster.
- Seed baselines and log miners from that run's own clean warmup window.

## 2026-10-27: Phase 1 complete

Exit criteria (design §11, P1), all met:
- **Five read servers** with their required tests (16 tools in all): unit tests over fakes, integration tests against real Elasticsearch 9.5.5, Prometheus 3.14, Neo4j 5.26.12, Qdrant 1.20, and k3s 1.35.8, and a shared convention test (every tool guarded, cost documented, returns `Model | ToolError`). Live security tests: k8s_read leaks nothing during Chaos Mesh faults; RBAC.
- **Pipelines run** (`make pipelines`): export_metrics, baselines, log_templates (PySpark in the container), build_topology, index_runbooks. Their outputs are consumed by the tools: baselines by detect_anomalies, miners by the logs server.
- **A runbook per fault class**, indexed (7 runbooks, 28 sections).
- **`scripts/tool_playground.py`** calls any tool by hand over HTTP against `make servers`.

Test totals: 205 default (unit + integration) and 40 live, all passing; `make lint` clean, with two import-linter contracts.
