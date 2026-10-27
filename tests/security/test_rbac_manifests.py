"""Static checks on infra/rbac: the grants are exactly what design §5 allows."""

from pathlib import Path
from typing import Any

import pytest
import yaml

pytestmark = pytest.mark.unit

RBAC_DIR = Path(__file__).resolve().parents[2] / "infra" / "rbac"

READ_VERBS = {"get", "list", "watch"}
# service account -> {(apiGroup, resource): allowed verbs}
ALLOWED: dict[str, dict[tuple[str, str], set[str]]] = {
    "firebreak-reader": {
        ("apps", "deployments"): READ_VERBS,
        ("apps", "replicasets"): READ_VERBS,
        ("apps", "statefulsets"): READ_VERBS,
        ("apps", "daemonsets"): READ_VERBS,
        ("", "pods"): READ_VERBS,
        ("", "events"): READ_VERBS,
        ("events.k8s.io", "events"): READ_VERBS,
    },
    "firebreak-remediator": {
        ("apps", "deployments"): {"get", "patch"},
        ("apps", "deployments/scale"): {"get", "patch"},
    },
}


def _docs() -> list[dict[str, Any]]:
    docs: list[dict[str, Any]] = []
    for path in sorted(RBAC_DIR.glob("*.yaml")):
        docs.extend(d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d)
    return docs


def _roles_for(sa: str) -> list[dict[str, Any]]:
    docs = _docs()
    bound = {
        (d["metadata"]["namespace"], d["roleRef"]["name"])
        for d in docs
        if d["kind"] == "RoleBinding"
        and any(s["kind"] == "ServiceAccount" and s["name"] == sa for s in d["subjects"])
    }
    return [
        d
        for d in docs
        if d["kind"] == "Role" and (d["metadata"]["namespace"], d["metadata"]["name"]) in bound
    ]


def test_no_cluster_scoped_rbac() -> None:
    kinds = {d["kind"] for d in _docs()}
    assert not kinds & {"ClusterRole", "ClusterRoleBinding"}


def test_bindings_only_in_otel_demo() -> None:
    for d in _docs():
        if d["kind"] in {"Role", "RoleBinding"}:
            assert d["metadata"]["namespace"] == "otel-demo", d["metadata"]["name"]


def test_service_accounts_do_not_automount_tokens() -> None:
    sas = [d for d in _docs() if d["kind"] == "ServiceAccount"]
    assert {s["metadata"]["name"] for s in sas} == set(ALLOWED)
    assert all(s.get("automountServiceAccountToken") is False for s in sas)


@pytest.mark.parametrize("sa", sorted(ALLOWED))
def test_grants_are_a_subset_of_design(sa: str) -> None:
    roles = _roles_for(sa)
    assert roles, f"{sa} is not bound to any role"
    for role in roles:
        for rule in role["rules"]:
            assert "resourceNames" not in rule or rule["resourceNames"]
            for group in rule["apiGroups"]:
                for resource in rule["resources"]:
                    assert "*" not in (group, resource), f"{sa}: wildcard in {rule}"
                    allowed = ALLOWED[sa].get((group, resource))
                    assert allowed is not None, f"{sa}: unexpected {group}/{resource}"
                    assert set(rule["verbs"]) <= allowed, (
                        f"{sa}: {group}/{resource} {rule['verbs']}"
                    )


def test_reader_has_no_write_verbs() -> None:
    for role in _roles_for("firebreak-reader"):
        for rule in role["rules"]:
            assert set(rule["verbs"]) <= READ_VERBS


def test_remediator_cannot_delete_or_create() -> None:
    for role in _roles_for("firebreak-remediator"):
        for rule in role["rules"]:
            assert not set(rule["verbs"]) & {"delete", "deletecollection", "create", "update", "*"}
