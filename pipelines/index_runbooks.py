"""Index knowledge/runbooks/*.md into Qdrant's `runbooks` collection.

One point per `## ` section, with deterministic ids, so re-running is idempotent.
The collection is rebuilt each run so deleted sections disappear.

    uv run python -m pipelines.index_runbooks
"""

from __future__ import annotations

import typer
from pydantic_settings import BaseSettings, SettingsConfigDict
from qdrant_client import QdrantClient, models

from firebreak.common.config import servers_config
from firebreak.tools.knowledge.docs import RUNBOOKS, VECTOR_SIZE, all_runbook_chunks, embed_passages

app = typer.Typer()


class QdrantWriteSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    qdrant_api_key: str


def index(client: QdrantClient) -> int:
    chunks = all_runbook_chunks()
    vectors = embed_passages([c.text for c in chunks])
    if client.collection_exists(RUNBOOKS):
        client.delete_collection(RUNBOOKS)
    client.create_collection(
        RUNBOOKS,
        vectors_config=models.VectorParams(size=VECTOR_SIZE, distance=models.Distance.COSINE),
    )
    client.upsert(
        RUNBOOKS,
        points=[
            models.PointStruct(
                id=c.point_id,
                vector=v,
                payload={
                    "title": c.title,
                    "fault_class": c.fault_class,
                    "section": c.section,
                    "text": c.text,
                    "source": c.source,
                },
            )
            for c, v in zip(chunks, vectors, strict=True)
        ],
    )
    return len(chunks)


@app.command()
def main() -> None:
    key = QdrantWriteSettings().qdrant_api_key  # type: ignore[call-arg]
    client = QdrantClient(url=servers_config().backends.qdrant_url, api_key=key, timeout=30)
    typer.echo(f"indexed {index(client)} runbook sections")


if __name__ == "__main__":
    app()
