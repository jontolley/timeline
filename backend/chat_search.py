"""Retrieval for chat: the search tools Claude calls while answering, plus the
ranking pipeline behind them.

`search_events` gathers candidates three ways — whole-event vectors, passage
vectors (CHUNK_COLLECTION_NAME, so a passing sentence in a long entry can
match) and Mongo's $text index — fuses them with reciprocal rank fusion, then
asks a small Claude model to rerank the pool against the question. The other
tools are literal: `find_exact` (case-insensitive substring), `list_events`
(a date range) and `get_event` (one memory in full).

Every query here is restricted to the caller's visible threads (owned +
subscribed-visible); a tool must never take ids or filters that bypass it.
"""

import asyncio
import json
import os
import re
from datetime import datetime, timedelta, timezone

from anthropic import AsyncAnthropic
from bson import ObjectId

from database import events_collection, people_collection
from embeddings import EmbeddingService

embedding_service = EmbeddingService()
async_anthropic = AsyncAnthropic()

# Small, fast model for reranking search candidates. Override with
# ANTHROPIC_RERANK_MODEL; an empty value (compose passes "") falls back.
RERANK_MODEL = os.getenv("ANTHROPIC_RERANK_MODEL") or "claude-haiku-5-5"

_POOL_SIZE = 20          # per retriever
_RERANK_POOL = 30        # fused candidates handed to the reranker
# Tool-result excerpt sizes. Generous: a few thousand extra tokens per
# question buys answers that don't need a get_event round trip.
_SEARCH_EXCERPT_CHARS = 1500
_EXACT_EXCERPT_CHARS = 800
_LIST_EXCERPT_CHARS = 300
_RRF_K = 60
# get_event cap: imported documents can run to hundreds of KB, far more
# than an answer needs and enough to swamp the model's context.
_GET_EVENT_MAX_CHARS = 20000


# ---------------------------------------------------------------------------
# Serialization + formatting
# ---------------------------------------------------------------------------

def serialize_doc(doc: dict) -> dict:
    doc = dict(doc)
    doc["_id"] = str(doc["_id"])
    # Stringified: the result is sent as JSON (SSE) and stored as the Qdrant
    # payload, whose thread_id filter matches strings.
    for field in ("thread_id", "owner_id"):
        if doc.get(field) is not None:
            doc[field] = str(doc[field])
    for field in ("date", "end_date", "created_at", "updated_at"):
        val = doc.get(field)
        if isinstance(val, datetime):
            if val.tzinfo is None:
                val = val.replace(tzinfo=timezone.utc)
            doc[field] = val.isoformat()
    return doc


async def people_names_for_events(events: list[dict]) -> dict:
    """{person_id_str: name} for every person referenced by the events."""
    ids: set = set()
    for e in events:
        for pid in (e.get("people") or []):
            if pid:
                ids.add(str(pid))
    if not ids:
        return {}
    object_ids = []
    for pid in ids:
        try:
            object_ids.append(ObjectId(pid))
        except Exception:
            continue
    cursor = people_collection.find({"_id": {"$in": object_ids}}, {"_id": 1, "name": 1})
    return {str(doc["_id"]): doc["name"] async for doc in cursor if doc.get("name")}


def _location_text(loc) -> str:
    if isinstance(loc, dict):
        return loc.get("name") or loc.get("address") or ""
    return loc or ""


def _visible_tags(e: dict) -> list[str]:
    # Importer bookkeeping tags (dayone:<uuid>) are noise to the model.
    return [t for t in (e.get("tags") or []) if t and not str(t).startswith("dayone:")]


def format_event(
    e: dict,
    people_names: dict,
    max_chars: int | None = 700,
    passage: str | None = None,
) -> str:
    """One memory as tool-result text: header line + description. When the
    description is cut and the matched passage fell past the cut, the passage
    is appended so the model sees why it matched."""
    date = str(e.get("date") or "")[:10]
    end = str(e.get("end_date") or "")[:10]
    head = [f"id={e.get('_id')}", date + (f" to {end}" if end else ""), e.get("title") or "(untitled)"]
    loc = _location_text(e.get("location"))
    if loc:
        head.append(f"at {loc}")
    names = [people_names.get(str(pid)) for pid in (e.get("people") or [])]
    names = [n for n in names if n]
    if names:
        head.append("with " + ", ".join(names))
    tags = _visible_tags(e)
    if tags:
        head.append(" ".join(f"#{t}" for t in tags))
    lines = [" | ".join(head)]
    description = " ".join((e.get("description") or "").split())
    if description:
        if max_chars is not None and len(description) > max_chars:
            more = "use get_event for the rest" if max_chars < _GET_EVENT_MAX_CHARS else "the rest is not shown"
            shown = description[:max_chars].rstrip() + f"… [truncated — {more}]"
            lines.append("  " + shown)
            if passage and " ".join(passage.split()) not in description[:max_chars]:
                lines.append("  Matching passage: " + " ".join(passage.split()))
        else:
            lines.append("  " + description)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Date ranges
# ---------------------------------------------------------------------------

_DATE_RE = re.compile(r"^\s*(\d{4})(?:-(\d{1,2}))?(?:-(\d{1,2}))?\s*$")


def _parse_bound(value: str | None, end: bool) -> datetime | None:
    """'YYYY', 'YYYY-MM' or 'YYYY-MM-DD'. An end bound is exclusive and rounds
    up to the end of the period it names ('2011' → 2012-01-01)."""
    if not value:
        return None
    m = _DATE_RE.match(str(value))
    if not m:
        raise ValueError(f"Dates must look like YYYY, YYYY-MM or YYYY-MM-DD (got {value!r})")
    year, month, day = int(m.group(1)), m.group(2), m.group(3)
    if day:
        d = datetime(year, int(month), int(day), tzinfo=timezone.utc)
        if end:
            d = d + timedelta(days=1)
        return d
    if month:
        mo = int(month)
        if end:
            return datetime(year + (mo == 12), 1 if mo == 12 else mo + 1, 1, tzinfo=timezone.utc)
        return datetime(year, mo, 1, tzinfo=timezone.utc)
    return datetime(year + 1 if end else year, 1, 1, tzinfo=timezone.utc)


def date_filter(start: str | None, end: str | None) -> dict:
    """Mongo filter for events overlapping [start, end]. Empty when neither
    bound is given."""
    lo, hi = _parse_bound(start, False), _parse_bound(end, True)
    clauses: list[dict] = []
    if hi is not None:
        clauses.append({"date": {"$lt": hi}})
    if lo is not None:
        clauses.append({"$or": [{"date": {"$gte": lo}}, {"end_date": {"$gte": lo}}]})
    if not clauses:
        return {}
    return clauses[0] if len(clauses) == 1 else {"$and": clauses}


def _scoped(visible_thread_ids: list, *filters: dict) -> dict:
    """AND the visibility scope with any extra filters."""
    clauses = [{"thread_id": {"$in": visible_thread_ids}}] + [f for f in filters if f]
    return clauses[0] if len(clauses) == 1 else {"$and": clauses}


# ---------------------------------------------------------------------------
# Candidate retrieval + rerank
# ---------------------------------------------------------------------------

async def _keyword_search(query: str, limit: int, visible_thread_ids: list, extra: dict) -> list[dict]:
    """Mongo $text (BM25-style, title-weighted) over the visible threads."""
    if not query.strip():
        return []
    cursor = (
        events_collection
        .find(_scoped(visible_thread_ids, {"$text": {"$search": query}}, extra),
              {"score": {"$meta": "textScore"}})
        .sort([("score", {"$meta": "textScore"})])
        .limit(limit)
    )
    return [doc async for doc in cursor]


async def _candidates(query: str, visible_thread_ids: list, extra: dict, broad: bool = False) -> tuple[list[dict], dict]:
    """Fused candidate pool (Mongo docs, best first) and {event_id: passage}
    for events that matched through the passage index."""
    # A date-restricted search drops most vector hits after the fact, so cast
    # a wider net first.
    pool = _POOL_SIZE * 3 if extra else _POOL_SIZE
    if broad:
        pool *= 2
    vector = await embedding_service.embed(query)
    whole, passages, text_hits = await asyncio.gather(
        embedding_service.search(query, top_k=pool, visible_thread_ids=visible_thread_ids, vector=vector),
        embedding_service.search_passages(query, top_k=pool, visible_thread_ids=visible_thread_ids, vector=vector),
        _keyword_search(query, pool, visible_thread_ids, extra),
    )
    scores: dict[str, float] = {}

    def add(ids):
        for rank, eid in enumerate(ids):
            scores[eid] = scores.get(eid, 0.0) + 1.0 / (_RRF_K + rank + 1)

    add([str(h.get("_id")) for h in whole])
    add([eid for eid, _ in passages])
    add([str(d["_id"]) for d in text_hits])
    ranked = [eid for eid, _ in sorted(scores.items(), key=lambda kv: kv[1], reverse=True)]

    object_ids = []
    for eid in ranked[: _RERANK_POOL * 4]:
        try:
            object_ids.append(ObjectId(eid))
        except Exception:
            continue
    # Re-read from Mongo: fresher than the Qdrant payloads, and it re-applies
    # the visibility scope + date filter in one place.
    docs = {
        str(d["_id"]): d
        async for d in events_collection.find(_scoped(visible_thread_ids, {"_id": {"$in": object_ids}}, extra))
    }
    ordered = [docs[eid] for eid in ranked if eid in docs][: _RERANK_POOL * (2 if broad else 1)]
    return ordered, dict(passages)


RERANK_SYSTEM = (
    "You rank search results from a person's private journal/timeline. Given a "
    "question and numbered candidate memories, return the numbers of the memories "
    "that help answer it, most useful first. A memory counts if any part of it is "
    "relevant — the answer is often one passing sentence in an entry about "
    "something else. Leave out memories that only share a name or a word with the "
    "question without bearing on it. Return an empty list if none help."
)

_RERANK_SCHEMA = {
    "type": "object",
    "properties": {"relevant": {"type": "array", "items": {"type": "integer"}}},
    "required": ["relevant"],
    "additionalProperties": False,
}


async def _rerank(query: str, docs: list[dict], passages: dict, people_names: dict) -> list[int] | None:
    """Indices of `docs` judged relevant, best first. None when the rerank
    call fails — callers fall back to fused order."""
    blocks = []
    for i, d in enumerate(docs):
        blocks.append(f"[{i}] " + format_event(d, people_names, max_chars=900, passage=passages.get(str(d["_id"]))))
    try:
        response = await async_anthropic.messages.create(
            model=RERANK_MODEL,
            max_tokens=4000,
            system=RERANK_SYSTEM,
            messages=[{
                "role": "user",
                "content": f"Question: {query}\n\nCandidates:\n\n" + "\n\n".join(blocks),
            }],
            output_config={
                "effort": "low",
                "format": {"type": "json_schema", "schema": _RERANK_SCHEMA},
            },
        )
        if response.stop_reason in ("refusal", "max_tokens"):
            print(f"[chat] rerank stopped: {response.stop_reason}", flush=True)
            return None
        text = next((b.text for b in response.content if b.type == "text"), "")
        picked = json.loads(text).get("relevant") or []
    except Exception as exc:
        print(f"[chat] rerank failed, using fused order: {exc}", flush=True)
        return None
    seen: set[int] = set()
    out = []
    for i in picked:
        if isinstance(i, int) and 0 <= i < len(docs) and i not in seen:
            seen.add(i)
            out.append(i)
    return out


async def ranked_search(
    query: str,
    visible_thread_ids: list,
    start: str | None = None,
    end: str | None = None,
    limit: int = 10,
    broad: bool = False,
) -> tuple[list[dict], list[dict], dict]:
    """(relevant, weaker, passages): reranked hits best first, the rest of the
    candidate pool in fused order, and matched passages by event id."""
    if not visible_thread_ids:
        return [], [], {}
    docs, passages = await _candidates(query, visible_thread_ids, date_filter(start, end), broad)
    if not docs:
        return [], [], passages
    people_names = await people_names_for_events(docs)
    order = await _rerank(query, docs, passages, people_names)
    if order is None:
        return docs[:limit], docs[limit:], passages
    relevant = [docs[i] for i in order][:limit]
    chosen = {id(d) for d in relevant}
    weaker = [d for d in docs if id(d) not in chosen]
    return relevant, weaker, passages


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

AGENT_TOOLS = [
    {
        "name": "search_events",
        "description": (
            "Search the user's timeline memories by meaning and keywords. Matches "
            "anywhere in a memory, including a single sentence inside a long journal "
            "entry. Results come back ranked by relevance with their descriptions "
            "(long ones truncated). Phrase the query as short keywords or a phrase, "
            "e.g. 'Carrie sign for Monica's store'. Optionally restrict to a date range."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "What to look for."},
                "start_date": {"type": "string", "description": "Optional earliest date: YYYY, YYYY-MM or YYYY-MM-DD."},
                "end_date": {"type": "string", "description": "Optional latest date (inclusive): YYYY, YYYY-MM or YYYY-MM-DD."},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "find_exact",
        "description": (
            "Find every memory containing an exact word or phrase (case-insensitive) in "
            "its title, description, place or tags, or linked to a person with that name. "
            "Best for names and distinctive words — e.g. 'Monica', 'Coeur d'Alene'. "
            "Returns matches in date order with a total count."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Word or phrase to match literally."},
                "start_date": {"type": "string", "description": "Optional earliest date: YYYY, YYYY-MM or YYYY-MM-DD."},
                "end_date": {"type": "string", "description": "Optional latest date (inclusive): YYYY, YYYY-MM or YYYY-MM-DD."},
            },
            "required": ["text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_events",
        "description": (
            "List the memories in a date range in chronological order (up to 60), "
            "with short descriptions. Use for 'what happened in June 2011' style questions."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "start_date": {"type": "string", "description": "Earliest date: YYYY, YYYY-MM or YYYY-MM-DD."},
                "end_date": {"type": "string", "description": "Latest date (inclusive): YYYY, YYYY-MM or YYYY-MM-DD."},
            },
            "required": ["start_date", "end_date"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_event",
        "description": "Read one memory in full by its id (from a previous result).",
        "input_schema": {
            "type": "object",
            "properties": {"event_id": {"type": "string"}},
            "required": ["event_id"],
            "additionalProperties": False,
        },
    },
]


def describe_tool_call(name: str, args: dict) -> str:
    """Short progress line for the client while a tool runs."""
    if name == "search_events":
        return f"Searching for “{args.get('query', '')}”"
    if name == "find_exact":
        return f"Looking for “{args.get('text', '')}”"
    if name == "list_events":
        return f"Reading {args.get('start_date', '')} to {args.get('end_date', '')}"
    return "Reading a memory"


class SourceTracker:
    """Scores the memories surfaced during a chat turn so the answer's source
    cards show the ones that mattered: full reads beat top search hits beat
    the handful a literal match found."""

    def __init__(self):
        self.scores: dict[str, float] = {}
        self.docs: dict[str, dict] = {}

    def add(self, doc: dict, weight: float):
        eid = str(doc["_id"])
        self.docs.setdefault(eid, doc)
        self.scores[eid] = self.scores.get(eid, 0.0) + weight

    def seen(self, docs: list[dict]):
        """Remember memories shown to the model without scoring them, so a
        citation of any of them can be resolved."""
        for d in docs:
            self.docs.setdefault(str(d["_id"]), d)

    def top(self, n: int) -> list[dict]:
        ranked = sorted(self.scores.items(), key=lambda kv: kv[1], reverse=True)
        return [self.docs[eid] for eid, _ in ranked[:n]]


async def run_tool(
    name: str,
    args: dict,
    visible_thread_ids: list,
    sources: SourceTracker,
    broad: bool = False,
) -> str:
    """Execute one agent tool call and return its text result. Raises
    ValueError for bad input (reported back to the model as an error)."""
    if not isinstance(args, dict):
        raise ValueError("Tool input must be an object.")

    if name == "search_events":
        query = str(args.get("query") or "").strip()
        if not query:
            raise ValueError("query is required.")
        relevant, weaker, passages = await ranked_search(
            query, visible_thread_ids, args.get("start_date"), args.get("end_date"),
            limit=15 if broad else 10, broad=broad,
        )
        for rank, d in enumerate(relevant):
            sources.add(d, 2.0 / (rank + 1))
        sources.seen(weaker[:15])
        names = await people_names_for_events(relevant + weaker[:15])
        if not relevant:
            out = ["No memories matched strongly."]
        else:
            out = [f"{len(relevant)} relevant memories, best first:\n"]
            out += [
                format_event(d, names, max_chars=_SEARCH_EXCERPT_CHARS, passage=passages.get(str(d["_id"])))
                for d in relevant
            ]
        if weaker:
            out.append("\nWeaker candidates (titles only):")
            out += [
                f"id={d['_id']} | {str(d.get('date') or '')[:10]} | {d.get('title') or '(untitled)'}"
                for d in weaker[:15]
            ]
        return "\n".join(out)

    if name == "find_exact":
        text = str(args.get("text") or "").strip()
        if len(text) < 2:
            raise ValueError("text must be at least 2 characters.")
        pattern = {"$regex": re.escape(text), "$options": "i"}
        person_ids = [
            str(p["_id"]) async for p in people_collection.find({"name": pattern}, {"_id": 1})
        ]
        match = {"$or": [
            {"title": pattern},
            {"description": pattern},
            {"location.name": pattern},
            {"location.address": pattern},
            {"location": pattern},  # legacy string locations
            {"tags": pattern},
            *([{"people": {"$in": person_ids}}] if person_ids else []),
        ]}
        query = _scoped(visible_thread_ids, match, date_filter(args.get("start_date"), args.get("end_date")))
        total = await events_collection.count_documents(query)
        docs = [d async for d in events_collection.find(query).sort([("date", 1), ("_id", 1)]).limit(30)]
        if not docs:
            return f"No memories contain “{text}”."
        sources.seen(docs)
        if total <= 5:
            for d in docs:
                sources.add(d, 1.0)
        names = await people_names_for_events(docs)
        header = f"{total} memories contain “{text}”" + (" (showing the first 30)" if total > 30 else "") + ":\n"
        return header + "\n".join(format_event(d, names, max_chars=_EXACT_EXCERPT_CHARS) for d in docs)

    if name == "list_events":
        flt = date_filter(args.get("start_date"), args.get("end_date"))
        if not flt:
            raise ValueError("start_date and end_date are required.")
        query = _scoped(visible_thread_ids, flt)
        total = await events_collection.count_documents(query)
        docs = [d async for d in events_collection.find(query).sort([("date", 1), ("_id", 1)]).limit(60)]
        if not docs:
            return "No memories in that range."
        sources.seen(docs)
        names = await people_names_for_events(docs)
        header = f"{total} memories in range" + (" (showing the first 60)" if total > 60 else "") + ":\n"
        return header + "\n".join(format_event(d, names, max_chars=_LIST_EXCERPT_CHARS) for d in docs)

    if name == "get_event":
        try:
            oid = ObjectId(str(args.get("event_id") or ""))
        except Exception:
            raise ValueError("event_id is not a valid id.")
        doc = await events_collection.find_one(_scoped(visible_thread_ids, {"_id": oid}))
        if not doc:
            return "No memory with that id."
        sources.add(doc, 3.0)
        names = await people_names_for_events([doc])
        return format_event(doc, names, max_chars=_GET_EVENT_MAX_CHARS)

    raise ValueError(f"Unknown tool {name!r}.")


# ---------------------------------------------------------------------------
# Citations
# ---------------------------------------------------------------------------

_MARKER = re.compile(r"\[\[([A-Za-z0-9_]{1,40})\]\]")
SEARCH_MORE_MARKER = "search_more"


class CitationFilter:
    """Rewrites the model's markers as its answer streams.

    `[[<event id>]]` becomes a numbered reference `[n]` (numbered in order of
    first use; ids the model never saw are dropped), and `[[search_more]]` is
    removed and recorded. Text that could still turn into a marker is held
    back until it resolves, so a marker split across stream chunks is never
    half-emitted. One instance spans the whole answer so numbering is shared.
    """

    def __init__(self, sources: SourceTracker):
        self.sources = sources
        self.cited: list[str] = []      # event ids in citation-number order
        self.search_more = False
        self._buf = ""

    def _replace(self, m: re.Match) -> str:
        token = m.group(1)
        if token == SEARCH_MORE_MARKER:
            self.search_more = True
            return ""
        if token not in self.sources.docs:
            return ""
        if token not in self.cited:
            self.cited.append(token)
        return f"[{self.cited.index(token) + 1}]"

    def feed(self, text: str) -> str:
        buf = _MARKER.sub(self._replace, self._buf + text)
        # Hold back an unclosed "[[..." (or a lone trailing "[") — it may
        # become a marker once the next chunk arrives.
        cut = buf.rfind("[[")
        if cut == -1 or "]]" in buf[cut:] or len(buf) - cut > 46:
            cut = len(buf) - 1 if buf.endswith("[") else -1
        if cut == -1:
            self._buf = ""
            return buf
        self._buf = buf[cut:]
        return buf[:cut]

    def flush(self) -> str:
        out = _MARKER.sub(self._replace, self._buf)
        self._buf = ""
        # A dangling "[[..." that never closed is a broken marker; drop it.
        return re.sub(r"\s*\[\[[A-Za-z0-9_]*$", "", out)
