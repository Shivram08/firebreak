"""Drain3 log templating with stable ids.

A template id is a hash of the final template text, so the same line shape gets
the same id across calls and windows. If `pipelines/log_templates` has saved a
miner for the service, it seeds every call, so templates match the historical
ones. Otherwise each call mines from scratch.
"""

from __future__ import annotations

import copy
import hashlib
import pickle
from collections.abc import Iterable
from pathlib import Path

from drain3 import TemplateMiner
from drain3.masking import MaskingInstruction
from drain3.template_miner_config import TemplateMinerConfig

STATE_DIR = Path(__file__).resolve().parents[4] / ".firebreak" / "drain3"

MASKS = [
    (r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", "UUID"),
    (r"\b[0-9a-fA-F]{16,64}\b", "HEX"),
    (r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b", "IP"),
    (r"\b\d+(?:\.\d+)?(?:ms|s|us|µs|ns)\b", "DURATION"),
]


def new_miner() -> TemplateMiner:
    cfg = TemplateMinerConfig()
    cfg.drain_sim_th = 0.4
    cfg.drain_depth = 4
    cfg.masking_instructions = [MaskingInstruction(p, m) for p, m in MASKS]
    return TemplateMiner(config=cfg)


def template_id(template: str) -> str:
    return hashlib.sha1(template.encode("utf-8"), usedforsecurity=False).hexdigest()[:10]


def seeded_miner(service: str) -> TemplateMiner:
    """A miner for `service`, seeded from saved pipeline state when it exists."""
    path = STATE_DIR / f"{service}.pkl"
    if path.is_file():
        # Our own pipeline's output, written to a git-ignored local dir.
        base: TemplateMiner = pickle.loads(path.read_bytes())  # noqa: S301
        return copy.deepcopy(base)
    return new_miner()


def mine(miner: TemplateMiner, bodies: Iterable[str]) -> list[int]:
    """Add lines; return each line's cluster id (resolve to text via `templates_by_cluster`)."""
    return [miner.add_log_message(body)["cluster_id"] for body in bodies]


def templates_by_cluster(miner: TemplateMiner) -> dict[int, str]:
    return {c.cluster_id: c.get_template() for c in miner.drain.clusters}
