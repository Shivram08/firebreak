"""Runbook corpus checks: coverage, structure, and no answer leakage (hard rule 5)."""

import re

import pytest

from faults.catalog import FaultClass, load_catalog
from firebreak.tools.knowledge.docs import RUNBOOK_DIR, all_runbook_chunks, parse_runbook
from firebreak.tools.knowledge.schemas import FAULT_CLASSES

pytestmark = pytest.mark.unit

SECTIONS = {"Symptoms", "How to confirm", "Safe actions", "Escalate when"}


def test_one_runbook_per_fault_class() -> None:
    covered = {c.fault_class for c in all_runbook_chunks()}
    assert covered == {fc.value for fc in FaultClass}


def test_fault_class_vocabulary_matches_catalog() -> None:
    assert {fc.value for fc in FaultClass} <= set(FAULT_CLASSES)


@pytest.mark.parametrize("path", sorted(RUNBOOK_DIR.glob("*.md")), ids=lambda p: p.stem)
def test_runbook_has_the_four_sections(path: object) -> None:
    chunks = parse_runbook(path)  # type: ignore[arg-type]
    assert {c.section for c in chunks} == SECTIONS


def test_point_ids_are_deterministic_and_unique() -> None:
    first, second = all_runbook_chunks(), all_runbook_chunks()
    assert [c.point_id for c in first] == [c.point_id for c in second]
    assert len({c.point_id for c in first}) == len(first)


def _leak_terms() -> set[str]:
    """Mechanism words plus every concrete value the fault catalog injects."""
    terms = {
        "chaos",
        "flagd",
        "inject",
        "stresschaos",
        "networkchaos",
        "podchaos",
        "ground truth",
        "harness",
    }
    for fault in load_catalog().faults:
        params = fault.params.model_dump()
        for key in ("image", "env_value", "flag", "change_cause"):
            if params.get(key):
                terms.add(str(params[key]).lower())
        if params.get("latency_ms"):
            terms.add(f"{params['latency_ms']}ms")
    return terms


def test_runbooks_do_not_leak_fault_mechanisms_or_values() -> None:
    corpus = " ".join(p.read_text(encoding="utf-8").lower() for p in RUNBOOK_DIR.glob("*.md"))
    leaks = sorted(t for t in _leak_terms() if re.search(rf"\b{re.escape(t)}", corpus))
    assert leaks == []
