---
title: A pod crashed and restarted on its own
fault_class: transient_crash
---

## Symptoms
- A short burst of errors or failed requests from one service, often lasting under a minute.
- One pod shows a recent restart or was replaced; the deployment is back at its desired replica count.
- Callers may log a few connection-refused or "unavailable" errors at the same moment, then recover.

## How to confirm
- Workload status: replicas ready again, restart count up by one, or a new pod with a recent start time and no crash loop.
- Rollout history: no new revision around the error burst. A restart without a rollout points to a pod-level event.
- Metrics: the error ratio spikes and returns to its baseline within a few minutes. Latency is unchanged afterwards.
- Events: Killing, Started, or Scheduled events, with no repeating BackOff.

## Safe actions
- Usually none. The orchestrator already recovered the service. Prefer `no_action`, with a note on what self-healed.
- Do not restart, scale, or roll back a service that has already recovered; that adds risk for no benefit.

## Escalate when
- Restarts keep happening (a crash loop), the error ratio stays elevated, or several services restart together.
