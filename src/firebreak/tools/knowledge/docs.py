"""Runbook parsing and the embedding model, shared by the knowledge server and its indexer."""

from __future__ import annotations

import asyncio
import re
import uuid
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[4]
RUNBOOK_DIR = ROOT / "knowledge" / "runbooks"
MODEL_NAME = "BAAI/bge-small-en-v1.5"
MODEL_CACHE = ROOT / ".firebreak" / "fastembed"
VECTOR_SIZE = 384
RUNBOOKS = "runbooks"
POSTMORTEMS = "postmortems"
ID_NAMESPACE = uuid.UUID("7d5a0d36-5b8e-4f5e-9f3a-3c0f0f6a1b11")


@dataclass(frozen=True)
class Chunk:
    point_id: str
    title: str
    fault_class: str
    section: str
    text: str
    source: str


def parse_runbook(path: Path) -> list[Chunk]:
    """Split a runbook into one chunk per `## ` section, each carrying its title."""
    raw = path.read_text(encoding="utf-8")
    match = re.match(r"^---\n(.*?)\n---\n(.*)$", raw, re.DOTALL)
    if not match:
        raise ValueError(f"{path.name}: missing front matter")
    meta: dict[str, Any] = yaml.safe_load(match.group(1))
    chunks = []
    for block in re.split(r"^## ", match.group(2), flags=re.MULTILINE)[1:]:
        section, _, body = block.partition("\n")
        text = f"{meta['title']}. {section.strip()}: {' '.join(body.split())}"
        chunks.append(
            Chunk(
                point_id=str(uuid.uuid5(ID_NAMESPACE, f"{path.name}#{section.strip()}")),
                title=meta["title"],
                fault_class=meta["fault_class"],
                section=section.strip(),
                text=text,
                source=path.name,
            )
        )
    return chunks


def all_runbook_chunks(directory: Path = RUNBOOK_DIR) -> list[Chunk]:
    return [c for p in sorted(directory.glob("*.md")) for c in parse_runbook(p)]


@cache
def _model() -> Any:
    from fastembed import TextEmbedding

    return TextEmbedding(MODEL_NAME, cache_dir=str(MODEL_CACHE))


def embed_passages(texts: list[str]) -> list[list[float]]:
    return [v.tolist() for v in _model().passage_embed(texts)]


def embed_query(text: str) -> list[float]:
    vector: list[float] = next(iter(_model().query_embed([text]))).tolist()
    return vector


async def aembed_query(text: str) -> list[float]:
    return await asyncio.to_thread(embed_query, text)
