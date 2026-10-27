---
title: A new release broke a service
fault_class: deploy_regression
---

## Symptoms
- Errors or crashes start shortly after a rollout of one service; callers see failures for calls to it.
- Pods of the new revision restart repeatedly (crash loop, non-zero exit codes) or fail requests the old revision served.

## How to confirm
- Rollout history: a new revision whose time is just before the error onset, usually with a changed image.
- Config diff between the previous and current revision: the image tag changed. If only the image changed, the regression is in the code.
- Workload status: restarts climbing, CrashLoopBackOff, exit codes such as 1 or 139.
- Metrics and logs: callers' error ratio rises at the rollout time; the service's own logs show startup followed by a crash, or new error templates.
- Be skeptical of a deploy that merely happened recently: confirm the timing matches and the failures belong to the new revision.

## Safe actions
- `rollback_deployment` to the revision that was live before the regression (the last known-good one).
- Don't restart or scale a crash-looping new revision; that multiplies the broken pods.

## Escalate when
- Rolling back doesn't restore service, the previous revision is unknown, or several services regressed at once.
