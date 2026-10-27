"""Contracts for the k8s_read server: workload state, rollouts, config diffs, events.

All text that comes from the cluster (messages, change-causes, env values) is
scrubbed and length-capped before it is put in these models.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Condition(_Out):
    type: str
    status: str
    reason: str | None = None
    message: str | None = Field(default=None, max_length=200)


class PodState(_Out):
    name: str
    phase: str
    ready: bool
    restarts: int
    waiting_reason: str | None = Field(
        default=None, description="e.g. CrashLoopBackOff, ImagePullBackOff"
    )
    last_termination_reason: str | None = Field(default=None, description="e.g. OOMKilled, Error")
    last_termination_exit_code: int | None = None
    last_termination_at: datetime | None = None


class WorkloadStatus(_Out):
    """Current state of one deployment and its pods.

    Answers: is it up, is a rollout in progress or stuck, are pods restarting or
    OOM-killed, what image is running. Cheap: three API reads. Use it first when
    a service alerts; follow with `get_rollout_history` if a recent rollout shows.
    """

    service: str
    desired_replicas: int
    ready_replicas: int
    updated_replicas: int
    available_replicas: int
    current_revision: int
    images: list[str]
    last_rollout_at: datetime | None
    conditions: list[Condition]
    total_restarts: int
    oom_killed_pods: int = Field(description="pods whose last termination was OOMKilled")
    pods: list[PodState] = Field(description="at most 10 pods")
    pods_truncated: bool = False


class Revision(_Out):
    revision: int
    created_at: datetime | None
    change_cause: str | None = Field(default=None, max_length=200)
    images: list[str]
    pod_template_hash: str | None
    replicas: int = Field(description="replicas currently owned by this revision")


class RolloutHistory(_Out):
    """Recent revisions of a deployment, newest first, with their change-cause.

    Answers: what changed and when. Compare revision times with the alert onset.
    A new revision near the onset is a suspect, not proof: confirm with
    `get_config_diff` and the metrics before blaming it.
    """

    service: str
    current_revision: int
    revisions: list[Revision]


class FieldChange(_Out):
    field: str
    change: Literal["added", "removed", "changed"]
    before: str | None = Field(default=None, max_length=200)
    after: str | None = Field(default=None, max_length=200)


class ConfigDiff(_Out):
    """Differences between two revisions' pod templates: image, env, resources, command.

    Secret values are never shown: env vars from Secrets appear as references,
    and values of secret-looking names are redacted.
    """

    service: str
    from_revision: int
    to_revision: int
    changes: list[FieldChange]
    identical: bool


class EventSummary(_Out):
    reason: str
    object_kind: str
    object_name: str
    count: int
    first_seen: datetime | None
    last_seen: datetime | None
    message: str = Field(max_length=300)


class RecentEvents(_Out):
    """Deduplicated Warning events in the sandbox namespace, most recent first.

    Answers: is Kubernetes itself unhappy (BackOff, Unhealthy, FailedScheduling,
    OOM, failed pulls). Kubernetes keeps events for about an hour.
    """

    service: str | None
    since: datetime
    total_events: int
    events: list[EventSummary] = Field(description="at most 20 groups")
    truncated: bool = False
