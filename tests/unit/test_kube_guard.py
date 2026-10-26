from pathlib import Path

import pytest
import yaml

from firebreak.common import kube
from firebreak.common.kube import SandboxContextError, assert_sandbox_context

pytestmark = pytest.mark.unit


def _write_kubeconfig(
    path: Path, current: str | None, contexts: dict[str, str], servers: dict[str, str]
) -> Path:
    doc = {
        "apiVersion": "v1",
        "kind": "Config",
        "current-context": current,
        "contexts": [
            {"name": name, "context": {"cluster": cluster, "user": "u"}}
            for name, cluster in contexts.items()
        ],
        "clusters": [{"name": c, "cluster": {"server": s}} for c, s in servers.items()],
        "users": [{"name": "u", "user": {}}],
    }
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return path


@pytest.fixture
def kind_cfg(tmp_path: Path) -> Path:
    return _write_kubeconfig(
        tmp_path / "config",
        current="kind-firebreak",
        contexts={"kind-firebreak": "kind-firebreak", "prod": "prod"},
        servers={"kind-firebreak": "https://127.0.0.1:6443", "prod": "https://10.0.0.1"},
    )


def test_current_sandbox_context_passes(kind_cfg: Path) -> None:
    ctx = assert_sandbox_context(kubeconfig=kind_cfg)
    assert ctx.name == "kind-firebreak"
    assert ctx.server == "https://127.0.0.1:6443"


def test_explicit_sandbox_context_passes_even_if_current_is_other(tmp_path: Path) -> None:
    cfg = _write_kubeconfig(
        tmp_path / "config",
        current="prod",
        contexts={"kind-firebreak": "kind-firebreak", "prod": "prod"},
        servers={"kind-firebreak": "https://localhost:6443", "prod": "https://10.0.0.1"},
    )
    assert assert_sandbox_context("kind-firebreak", kubeconfig=cfg).name == "kind-firebreak"


def test_non_sandbox_current_context_rejected(tmp_path: Path) -> None:
    cfg = _write_kubeconfig(
        tmp_path / "config",
        current="prod",
        contexts={"prod": "prod"},
        servers={"prod": "https://10.0.0.1"},
    )
    with pytest.raises(SandboxContextError, match="refusing"):
        assert_sandbox_context(kubeconfig=cfg)


def test_explicit_non_sandbox_context_rejected(kind_cfg: Path) -> None:
    with pytest.raises(SandboxContextError, match="refusing"):
        assert_sandbox_context("prod", kubeconfig=kind_cfg)


def test_renamed_context_pointing_off_host_rejected(tmp_path: Path) -> None:
    cfg = _write_kubeconfig(
        tmp_path / "config",
        current="kind-firebreak",
        contexts={"kind-firebreak": "prod"},
        servers={"prod": "https://34.1.2.3"},
    )
    with pytest.raises(SandboxContextError, match="non-loopback"):
        assert_sandbox_context(kubeconfig=cfg)


def test_missing_context_rejected(tmp_path: Path) -> None:
    cfg = _write_kubeconfig(tmp_path / "config", current=None, contexts={}, servers={})
    with pytest.raises(SandboxContextError):
        assert_sandbox_context("kind-firebreak", kubeconfig=cfg)


def test_missing_kubeconfig_rejected(tmp_path: Path) -> None:
    with pytest.raises(SandboxContextError):
        assert_sandbox_context(kubeconfig=tmp_path / "nope")


def test_kubeconfig_env_merges_first_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = _write_kubeconfig(
        tmp_path / "a",
        current="kind-firebreak",
        contexts={"kind-firebreak": "kind-firebreak"},
        servers={"kind-firebreak": "https://127.0.0.1:6443"},
    )
    second = _write_kubeconfig(
        tmp_path / "b",
        current="prod",
        contexts={"kind-firebreak": "evil"},
        servers={"evil": "https://34.1.2.3"},
    )
    monkeypatch.setenv("KUBECONFIG", f"{first}{kube.os.pathsep}{second}")
    assert assert_sandbox_context().server == "https://127.0.0.1:6443"


def test_cli_builders_pin_context(kind_cfg: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KUBECONFIG", str(kind_cfg))
    assert kube.kubectl_cmd("get", "pods")[:3] == ["kubectl", "--context", "kind-firebreak"]
    assert kube.helm_cmd("list")[:3] == ["helm", "--kube-context", "kind-firebreak"]
    with pytest.raises(SandboxContextError):
        kube.kubectl_cmd("get", "pods", context="prod")
