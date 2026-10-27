---
title: Slow or lossy network between two services
fault_class: network_degradation
---

## Symptoms
- Latency rises on calls from one service to a specific downstream, while that downstream's own server-side latency stays normal.
- Timeouts and deadline-exceeded errors in the caller, sometimes retries, with no error burst inside the callee.
- No rollout, config change, or resource pressure explains it.

## How to confirm
- Compare the caller's client-side latency for that dependency with the callee's server-side p95. A large gap between the two means time is lost on the network path, not in the callee.
- Topology: is the slowdown confined to one edge? Other callers of the same callee are unaffected.
- Workload status and rollout history: no restarts, no new revisions, CPU and memory normal on both sides.
- Logs: the caller logs timeouts or slow responses; the callee logs nothing unusual.

## Safe actions
- No catalog action fixes the network itself. Scaling, restarting, or rolling back either side doesn't remove the latency and adds churn.
- Prefer `escalate`, with the affected edge, the client-versus-server latency gap, and the onset time.

## Escalate when
- Always, once the edge and onset are identified. Include what was ruled out (deploys, resources, the callee itself).
