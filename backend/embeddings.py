import os
import re
import uuid
from bson import ObjectId
from openai import AsyncOpenAI
from qdrant_client import AsyncQdrantClient
from qdrant_client.models import (
    Distance,
    VectorParams,
    PointStruct,
    Filter,
    FieldCondition,
    MatchAny,
    MatchValue,
    PointIdsList,
    FilterSelector,
    PayloadSchemaType,
)
from database import people_collection

QDRANT_URL = os.getenv("QDRANT_URL", "http://localhost:6333")
OPENAI_EMBED_MODEL = os.getenv("OPENAI_EMBED_MODEL", "text-embedding-3-small")
COLLECTION_NAME = "timeline_events"
# Passage-level index: each event's description split into short overlapping
# windows, one point per window. Whole-event vectors blur a passing mention
# ("Carrie is working on a sign for Monica's store") inside a long journal
# entry about something else; a window that holds just that sentence matches.
CHUNK_COLLECTION_NAME = "timeline_event_chunks"
# Bump when the chunking recipe changes — the catch-up in main.py re-chunks
# any event whose points carry an older version.
CHUNK_VERSION = 1
_CHUNK_TARGET_CHARS = 200
# Very long notes (imported documents run to hundreds of KB) would otherwise
# yield thousands of windows; one embeddings call for all of them blew past
# OpenAI's 2048-input cap and, just under it, parsed hundreds of MB of floats
# and OOM-killed the 512 MB Fly machine. Long text gets wider windows so an
# event never exceeds _MAX_PASSAGES, and embedding runs in small batches.
_MAX_PASSAGES = 200
_MAX_PASSAGE_CHARS = 4000
_EMBED_BATCH = 64
# text-embedding-3-small takes ≤8191 tokens per input; ~4 chars per token.
_MAX_EMBED_CHARS = 24000
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")
VECTOR_SIZE = 1536  # text-embedding-3-small native dimension

openai_client = AsyncOpenAI()


def _point_id(event_id: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, event_id))


def _chunk_point_id(event_id: str, index: int) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, f"{event_id}#chunk{index}"))


def split_passages(description: str) -> list[str]:
    """Split a description into overlapping sentence windows of roughly
    _CHUNK_TARGET_CHARS. Consecutive windows share one sentence so a fact
    that straddles a boundary still lands whole in one of them."""
    text = description or ""
    sentences = [s.strip() for s in _SENTENCE_SPLIT.split(text) if s and s.strip()]
    if not sentences:
        return []
    total = sum(len(x) + 1 for x in sentences)
    target = max(_CHUNK_TARGET_CHARS, int(total / (_MAX_PASSAGES / 2)) + 1)
    windows: list[str] = []
    start = 0
    while start < len(sentences):
        end = start
        length = len(sentences[start])
        while end + 1 < len(sentences) and length + len(sentences[end + 1]) + 1 <= target:
            end += 1
            length += len(sentences[end]) + 1
        windows.append(" ".join(sentences[start:end + 1])[:_MAX_PASSAGE_CHARS])
        if end + 1 >= len(sentences):
            break
        # Overlap by one sentence, but always move forward.
        start = end if end > start else end + 1
    return windows[:_MAX_PASSAGES]


class EmbeddingService:
    def __init__(self):
        self.qdrant = AsyncQdrantClient(url=QDRANT_URL)

    async def ensure_collection(self):
        """Create the Qdrant collection if missing. If it already exists with a
        different vector dimension (e.g. after switching embedding providers),
        drop and recreate so subsequent upserts succeed."""
        collections = await self.qdrant.get_collections()
        names = [c.name for c in collections.collections]
        if COLLECTION_NAME in names:
            info = await self.qdrant.get_collection(COLLECTION_NAME)
            existing_size = info.config.params.vectors.size
            if existing_size == VECTOR_SIZE:
                return
            # Dimension mismatch — drop and recreate; events get re-embedded
            # by the startup sync loop in main.py.
            await self.qdrant.delete_collection(collection_name=COLLECTION_NAME)
        await self.qdrant.create_collection(
            collection_name=COLLECTION_NAME,
            vectors_config=VectorParams(size=VECTOR_SIZE, distance=Distance.COSINE),
        )

    async def ensure_chunk_collection(self):
        """Create the passage collection (and its payload indexes) if missing,
        recreating it on a dimension change like ensure_collection does."""
        collections = await self.qdrant.get_collections()
        names = [c.name for c in collections.collections]
        if CHUNK_COLLECTION_NAME in names:
            info = await self.qdrant.get_collection(CHUNK_COLLECTION_NAME)
            if info.config.params.vectors.size == VECTOR_SIZE:
                return
            await self.qdrant.delete_collection(collection_name=CHUNK_COLLECTION_NAME)
        await self.qdrant.create_collection(
            collection_name=CHUNK_COLLECTION_NAME,
            vectors_config=VectorParams(size=VECTOR_SIZE, distance=Distance.COSINE),
        )
        for field in ("event_id", "thread_id", "owner_id"):
            await self.qdrant.create_payload_index(
                collection_name=CHUNK_COLLECTION_NAME,
                field_name=field,
                field_schema=PayloadSchemaType.KEYWORD,
            )

    async def reset_collection(self):
        try:
            await self.qdrant.delete_collection(collection_name=COLLECTION_NAME)
        except Exception:
            pass
        await self.ensure_collection()

    async def embed(self, text: str) -> list[float]:
        response = await openai_client.embeddings.create(
            model=OPENAI_EMBED_MODEL,
            input=text[:_MAX_EMBED_CHARS],
        )
        return response.data[0].embedding

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        response = await openai_client.embeddings.create(
            model=OPENAI_EMBED_MODEL,
            input=[t[:_MAX_EMBED_CHARS] for t in texts],
        )
        return [d.embedding for d in sorted(response.data, key=lambda d: d.index)]

    async def upsert_event(self, event: dict, owner_id: str = None):
        # `owner_id` is also embedded in the payload so search can filter by user.
        date = event.get("date", "")
        if hasattr(date, "isoformat"):
            date = date.isoformat()
        tags = ", ".join(event.get("tags") or [])
        loc = event.get("location") or {}
        if isinstance(loc, str):
            loc_text = loc
        elif isinstance(loc, dict):
            parts = [loc.get("name"), loc.get("address")]
            loc_text = ", ".join(p for p in parts if p)
            if loc.get("lat") is not None and loc.get("lng") is not None:
                loc_text += f" ({loc['lat']:.5f}, {loc['lng']:.5f})"
        else:
            loc_text = ""
        end_date = event.get("end_date", "")
        if hasattr(end_date, "isoformat"):
            end_date = end_date.isoformat()
        date_range = f"{date} to {end_date}" if end_date else date
        people_text = await self._people_names_text(event.get("people") or [])
        text = (
            f"{date_range}: {event.get('title', '')}. "
            f"{event.get('description', '')}. "
            f"Location: {loc_text}. Tags: {tags}. People: {people_text}"
        )
        vector = await self.embed(text)
        point_id = _point_id(str(event["_id"]))
        payload = dict(event)
        if owner_id is not None:
            payload["owner_id"] = str(owner_id)
        await self.qdrant.upsert(
            collection_name=COLLECTION_NAME,
            points=[PointStruct(id=point_id, vector=vector, payload=payload)],
        )
        await self.upsert_chunks(event, owner_id=owner_id)

    async def upsert_chunks(self, event: dict, owner_id: str = None):
        """Replace an event's passage points. Every event gets at least one
        point (title + date alone when there's no description) so the
        catch-up in main.py can tell indexed events from missing ones."""
        event_id = str(event["_id"])
        date = event.get("date", "")
        if hasattr(date, "isoformat"):
            date = date.isoformat()
        header = f"{str(date)[:10]}: {event.get('title', '')}."
        passages = split_passages(event.get("description") or "") or [""]
        thread_id = event.get("thread_id")
        owner = owner_id if owner_id is not None else event.get("owner_id")
        # Drop the old passages first: a shorter description leaves fewer
        # windows, and stale tail points would otherwise keep matching.
        await self.delete_chunks(event_id)
        # Embed + upsert in small batches so memory stays flat however long
        # the note is.
        try:
            for base in range(0, len(passages), _EMBED_BATCH):
                batch = passages[base:base + _EMBED_BATCH]
                vectors = await self.embed_many([f"{header} {p}".strip() for p in batch])
                await self.qdrant.upsert(
                    collection_name=CHUNK_COLLECTION_NAME,
                    points=[
                        PointStruct(
                            id=_chunk_point_id(event_id, base + i),
                            vector=vec,
                            payload={
                                "event_id": event_id,
                                "thread_id": str(thread_id) if thread_id is not None else None,
                                "owner_id": str(owner) if owner is not None else None,
                                "chunk": base + i,
                                "text": batch[i],
                                "version": CHUNK_VERSION,
                            },
                        )
                        for i, vec in enumerate(vectors)
                    ],
                )
        except Exception:
            # A half-written set would look "done" to chunked_event_ids and
            # never be retried; clear it so the next backfill picks it up.
            try:
                await self.delete_chunks(event_id)
            except Exception:
                pass
            raise

    async def delete_chunks(self, event_id: str):
        await self.qdrant.delete(
            collection_name=CHUNK_COLLECTION_NAME,
            points_selector=FilterSelector(filter=Filter(must=[
                FieldCondition(key="event_id", match=MatchValue(value=str(event_id))),
            ])),
        )

    async def chunked_event_ids(self) -> set[str]:
        """Event ids that already have current-version passage points.
        Pages through the whole collection (it outgrows one scroll page)."""
        ids: set[str] = set()
        offset = None
        while True:
            points, offset = await self.qdrant.scroll(
                collection_name=CHUNK_COLLECTION_NAME,
                limit=2000,
                offset=offset,
                with_payload=["event_id", "version"],
                with_vectors=False,
            )
            for p in points:
                payload = p.payload or {}
                if payload.get("version") == CHUNK_VERSION and payload.get("event_id"):
                    ids.add(payload["event_id"])
            if offset is None:
                return ids

    async def _people_names_text(self, person_ids: list) -> str:
        if not person_ids:
            return ""
        try:
            object_ids = [ObjectId(pid) for pid in person_ids if pid]
        except Exception:
            return ""
        if not object_ids:
            return ""
        cursor = people_collection.find({"_id": {"$in": object_ids}}, {"name": 1})
        names = [doc["name"] async for doc in cursor if doc.get("name")]
        return ", ".join(names)

    async def delete_event(self, event_id: str):
        point_id = _point_id(event_id)
        await self.qdrant.delete(
            collection_name=COLLECTION_NAME,
            points_selector=PointIdsList(points=[point_id]),
        )
        await self.delete_chunks(event_id)

    @staticmethod
    def _thread_filter(visible_thread_ids):
        if visible_thread_ids is None:
            return None
        return Filter(must=[FieldCondition(
            key="thread_id",
            match=MatchAny(any=[str(t) for t in visible_thread_ids]),
        )])

    async def search(
        self,
        question: str,
        top_k: int = 5,
        visible_thread_ids: list[str] = None,
        vector: list[float] | None = None,
    ) -> list[dict]:
        """Semantic search restricted to a viewer's visible threads (their
        own + ones they're subscribed to with visible=true). Falls through
        to no filter when `visible_thread_ids` is None (used by background
        jobs that index everything). Pass `vector` to reuse an embedding."""
        if visible_thread_ids is not None and not visible_thread_ids:
            # User has no visible threads — return nothing.
            return []
        if vector is None:
            vector = await self.embed(question)
        result = await self.qdrant.query_points(
            collection_name=COLLECTION_NAME,
            query=vector,
            limit=top_k,
            query_filter=self._thread_filter(visible_thread_ids),
            with_payload=True,
        )
        return [r.payload for r in result.points]

    async def search_passages(
        self,
        question: str,
        top_k: int = 20,
        visible_thread_ids: list[str] = None,
        vector: list[float] | None = None,
    ) -> list[tuple[str, str]]:
        """Passage search: returns [(event_id, best_matching_passage)] for
        the top_k distinct events, best first."""
        if visible_thread_ids is not None and not visible_thread_ids:
            return []
        if vector is None:
            vector = await self.embed(question)
        result = await self.qdrant.query_points(
            collection_name=CHUNK_COLLECTION_NAME,
            query=vector,
            limit=top_k * 4,
            query_filter=self._thread_filter(visible_thread_ids),
            with_payload=True,
        )
        seen: dict[str, str] = {}
        for r in result.points:
            payload = r.payload or {}
            eid = payload.get("event_id")
            if eid and eid not in seen:
                seen[eid] = payload.get("text") or ""
                if len(seen) >= top_k:
                    break
        return list(seen.items())
