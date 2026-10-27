import pytest
from pydantic import ValidationError

from faults.catalog import Catalog, Fault, FaultClass, load_catalog

pytestmark = pytest.mark.unit


def test_catalog_loads_and_covers_six_classes() -> None:
    catalog = load_catalog()
    non_warmup = {f.fault_class for f in catalog.faults if "warmup" not in f.slices}
    assert len(non_warmup) >= 6


def test_every_class_in_design_is_covered() -> None:
    assert load_catalog().classes() == set(FaultClass)


def test_get_by_id() -> None:
    fault = load_catalog().get("dependency_failure-quote")
    assert fault.target == "quote"
    assert fault.mechanism == "scale_to_zero"


def _fault(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "id": "transient_crash-cart",
        "fault_class": "transient_crash",
        "target": "cart",
        "params": {"mechanism": "pod_kill"},
        "expected_actions": ["no_action"],
        "remediable": False,
        "description": "x",
    }
    return base | overrides


def test_id_must_match_class() -> None:
    with pytest.raises(ValidationError, match="must start with"):
        Fault.model_validate(_fault(id="config_error-cart"))


def test_remediable_must_match_actions() -> None:
    with pytest.raises(ValidationError, match="contradicts"):
        Fault.model_validate(_fault(remediable=True))


def test_unknown_param_rejected() -> None:
    with pytest.raises(ValidationError):
        Fault.model_validate(_fault(params={"mechanism": "pod_kill", "grace": 0}))


def test_params_validated_per_mechanism() -> None:
    with pytest.raises(ValidationError):
        Fault.model_validate(
            _fault(
                id="network_degradation-cart",
                fault_class="network_degradation",
                params={"mechanism": "network_delay", "peer": "x", "latency_ms": 0},
                expected_actions=["escalate"],
            )
        )


def test_duplicate_ids_rejected() -> None:
    with pytest.raises(ValidationError, match="duplicate"):
        Catalog.model_validate({"faults": [_fault(), _fault()]})
