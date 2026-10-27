"""knowledge MCP server: runbook and postmortem search; postmortem writes (design §5, §9).

Searches go through a Qdrant client holding the *read-only* API key, so they
can't write even if the code had a bug. Only `write_postmortem` uses the full
key, and only on the `postmortems` collection; the agent registry gives that
tool to the scribe alone.
"""

from __future__ import annotations

import os
import uuid
import warnings
from datetime import UTC, datetime
from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from pydantic import Field
from qdrant_client import AsyncQdrantClient, models

from firebreak.common.config import servers_config
from firebreak.common.logging import configure_logging
from firebreak.scrub import scrub
from firebreak.tools.common.errors import ErrorCode, ToolError, fail
from firebreak.tools.common.guard import tool_guard
from firebreak.tools.knowledge.docs import (
    ID_NAMESPACE,
    POSTMORTEMS,
    RUNBOOKS,
    VECTOR_SIZE,
    aembed_query,
    embed_passages,
)
from firebreak.tools.knowledge.schemas import (
    FAULT_CLASSES,
    Postmortem,
    PostmortemHit,
    PostmortemResult,
    RunbookHit,
    RunbookResult,
    WriteResult,
)

READ_KEY_ENV = "QDRANT_READ_ONLY_API_KEY"
WRITE_KEY_ENV = "QDRANT_API_KEY"

Query = Annotated[str, Field(min_length=3, max_length=500, description="symptoms in plain words")]
K = Annotated[int, Field(ge=1, le=5)]

INSTRUCTIONS = (
    "Team knowledge: runbooks per fault class, and postmortems of past incidents. "
    "Postmortem diagnoses are past opinions, not ground truth; confirm with live signals."
)


async def _ensure_collection(client: AsyncQdrantClient, name: str) -> None:
    if not await client.collection_exists(name):
        await client.create_collection(
            name,
            vectors_config=models.VectorParams(size=VECTOR_SIZE, distance=models.Distance.COSINE),
        )


def build_server(reader: AsyncQdrantClient, writer: AsyncQdrantClient | None) -> MCPServer:
    server = MCPServer("knowledge", instructions=INSTRUCTIONS)

    async def search(
        collection: str, query: str, k: int, flt: models.Filter | None = None
    ) -> list[Any]:
        if not await reader.collection_exists(collection):
            raise fail(ErrorCode.not_found, f"no {collection} indexed yet", "rely on live signals")
        vector = await aembed_query(query)
        result = await reader.query_points(
            collection, query=vector, limit=k, query_filter=flt, with_payload=True
        )
        return list(result.points)

    @server.tool()
    @tool_guard
    async def search_runbooks(query: Query, k: K = 3) -> RunbookResult | ToolError:
        """Runbook sections matching symptoms: how to confirm a fault class and what action is safe.

        Use early, with the symptoms you see, to know which signals separate the candidate
        fault classes. Guidance, not evidence. Cost: one local embedding and one vector search.
        """
        points = await search(RUNBOOKS, query, k)
        return RunbookResult(
            query=query,
            hits=[
                RunbookHit(
                    title=p.payload["title"],
                    fault_class=p.payload["fault_class"],
                    section=p.payload["section"],
                    text=p.payload["text"][:1200],
                    score=round(p.score, 3),
                )
                for p in points
            ],
        )

    @server.tool()
    @tool_guard
    async def search_postmortems(
        query: Query,
        k: K = 3,
        fault_class: Annotated[
            str | None, Field(description=f"one of {', '.join(FAULT_CLASSES)}")
        ] = None,
    ) -> PostmortemResult | ToolError:
        """Past incidents with similar symptoms: what was diagnosed, done, and whether it worked.

        Use at triage to form hypotheses. A past diagnosis is an opinion that may have been
        wrong; look-alike incidents can have different causes. Cost: one embedding and search.
        """
        if fault_class is not None and fault_class not in FAULT_CLASSES:
            raise fail(
                ErrorCode.invalid_args,
                f"unknown fault_class {fault_class!r}",
                f"use one of {FAULT_CLASSES}",
            )
        flt = None
        if fault_class:
            flt = models.Filter(
                must=[
                    models.FieldCondition(
                        key="fault_class", match=models.MatchValue(value=fault_class)
                    )
                ]
            )
        points = await search(POSTMORTEMS, query, k, flt)
        return PostmortemResult(
            query=query,
            hits=[
                PostmortemHit(
                    **{
                        k: p.payload[k]
                        for k in (
                            "incident_id",
                            "fault_class",
                            "service",
                            "summary",
                            "root_cause",
                            "action",
                            "verification",
                        )
                    },
                    created_at=datetime.fromisoformat(p.payload["created_at"]),
                    score=round(p.score, 3),
                )
                for p in points
            ],
        )

    @server.tool()
    @tool_guard
    async def write_postmortem(postmortem: Postmortem) -> WriteResult | ToolError:
        """Store a postmortem (scribe only). Writes only to the postmortems collection.

        Write from the incident record: hypotheses, evidence, decision, verification.
        Rewriting an incident_id replaces its postmortem. Cost: one embedding and one upsert.
        """
        if writer is None:
            raise fail(
                ErrorCode.backend_error,
                "this server has no write credentials",
                "only the scribe writes",
            )
        if postmortem.fault_class not in FAULT_CLASSES:
            raise fail(
                ErrorCode.invalid_args,
                f"unknown fault_class {postmortem.fault_class!r}",
                f"use one of {FAULT_CLASSES}",
            )
        fields = {
            k: scrub(v, 1000) if isinstance(v, str) else v
            for k, v in postmortem.model_dump().items()
        }
        payload = {**fields, "created_at": datetime.now(UTC).isoformat()}
        text = f"{fields['symptoms']} {fields['root_cause']} {fields['summary']}"
        (vector,) = embed_passages([text])
        await _ensure_collection(writer, POSTMORTEMS)
        point_id = str(uuid.uuid5(ID_NAMESPACE, f"postmortem#{postmortem.incident_id}"))
        await writer.upsert(
            POSTMORTEMS, points=[models.PointStruct(id=point_id, vector=vector, payload=payload)]
        )
        return WriteResult(
            incident_id=postmortem.incident_id, collection=POSTMORTEMS, point_id=point_id
        )

    return server


def _key(name: str) -> str:
    from pydantic_settings import BaseSettings, SettingsConfigDict

    class _Keys(BaseSettings):
        model_config = SettingsConfigDict(env_file=".env", extra="ignore")
        qdrant_api_key: str = ""
        qdrant_read_only_api_key: str = ""

    return os.environ.get(name) or getattr(_Keys(), name.lower())


def main() -> None:
    configure_logging()
    # Qdrant is on 127.0.0.1 only (compose binds localhost); http is expected.
    warnings.filterwarnings("ignore", message="Api key is used with an insecure connection")
    cfg = servers_config()
    url = cfg.backends.qdrant_url
    reader = AsyncQdrantClient(url=url, api_key=_key(READ_KEY_ENV), timeout=10)
    writer = AsyncQdrantClient(url=url, api_key=_key(WRITE_KEY_ENV), timeout=10)
    build_server(reader, writer).run(
        "streamable-http", host="127.0.0.1", port=cfg.servers["knowledge"].port
    )


if __name__ == "__main__":
    main()
