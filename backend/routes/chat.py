import asyncio
import os
import json
import re
import httpx
from datetime import datetime, timezone
from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from bson import ObjectId
from anthropic import AsyncAnthropic

import storage
from auth import require_auth
from chat_search import (
    AGENT_TOOLS,
    CitationFilter,
    SourceTracker,
    describe_tool_call,
    embedding_service,
    ranked_search,
    run_tool,
    serialize_doc as _serialize_doc,
)
from database import (
    events_collection,
    people_collection,
    thread_subscriptions_collection,
    threads_collection,
)

router = APIRouter(prefix="/api/chat", dependencies=[Depends(require_auth)])

ANTHROPIC_MODEL = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-4-6")
# Effort for the question-answering agent: how hard it thinks between
# searches. "medium" keeps answers quick; raise it if recall still lags.
CHAT_EFFORT = os.getenv("ANTHROPIC_CHAT_EFFORT") or "medium"
# Search rounds before the agent must answer with what it has.
_MAX_TOOL_ROUNDS = 6
# "Search more broadly" (the client re-asks with broad=true after an answer
# ended in [[search_more]]): think harder, search longer.
_BROAD_EFFORT = "high"
_BROAD_MAX_TOOL_ROUNDS = 12
# Text held per round before streaming starts — see _answer_question.
_PREAMBLE_HOLD_CHARS = 200
async_anthropic = AsyncAnthropic()

# ---------------------------------------------------------------------------
# System prompts
# ---------------------------------------------------------------------------

AGENT_SYSTEM = """You are the assistant in Hindsite, the user's personal timeline and journal app. You answer questions about their life from their timeline memories, which you can only see through the search tools.

Finding the answer:
- Search before answering any question about their life. Many memories are long journal entries, so the fact you need may be one passing sentence inside an entry about something else.
- If the first search doesn't turn it up, keep looking before you conclude it isn't there: rephrase, use find_exact on the distinctive names or words in the question (a person, shop or place), or narrow by date. Two or three more attempts is normal.
- When a result looks relevant but its description is truncated, read it in full with get_event.
- Search for each subject separately when a question compares or connects several things.

Answering:
- Answer from what the memories say, plus facts already established in the conversation. Never invent details; if the memories only partly answer, say what they do show.
- Give the date of the memory you're drawing on when it helps.
- Be warm, personal and concise. Don't describe your searching; just answer. If you genuinely can't find it, say so plainly and suggest what detail might help.

Citing memories:
- Right after each statement that comes from a memory, cite it with the memory's id in double square brackets, e.g. "You swam at Tubbs Hill [[6a19d547bc034ee5eed66157]]." Use only ids that appeared in tool results, cite each memory you rely on, and don't cite memories you didn't use. The app turns these into numbered references linked to the memory, so never write the id any other way.
- If you couldn't find what they asked about, or found only part of it, end your reply with [[search_more]] — the app then offers them a deeper search. Don't add it when you answered fully, or to small talk."""

BROAD_ADDENDUM = """

This is a deeper search: the user asked you to look harder after a first answer came up short. Be thorough before concluding — search synonyms and related wording, the people, places and events connected to the question, sweep likely date ranges with list_events, and read promising memories in full with get_event. Don't end with [[search_more]]; if it still isn't there, say so plainly."""

INTENT_SYSTEM = """You are an intent classifier for a personal timeline assistant.
Read the full conversation and output ONLY valid JSON — no markdown, no explanation.

Schema:
{
  "intent": "create" | "edit" | "query",
  "fields": {
    "title": string or null,
    "date": "YYYY-MM-DD" or "YYYY-MM-DDTHH:MM" (if time mentioned) or null,
    "end_date": "YYYY-MM-DD" or "YYYY-MM-DDTHH:MM" or null,
    "description": string or null,
    "location": { "name": string or null, "address": string or null } or null,
    "tags": [string] or null,
    "people": [string] or null
  },
  "missing_required": ["title", "date", "location", "description", "people"],
  "event_search": string or null
}

Rules:
- intent=create  → user wants to add / log / record a new event
- intent=edit    → user wants to update / change / modify an existing event
- intent=query   → everything else (questions, search, general chat)
- missing_required: list fields that should still be collected before creating the event:
  * Always include "title", "date" if not yet provided by the user
  * Include "location" ONLY IF: location has not been provided AND the assistant has not already asked for location in this conversation
  * Include "description" ONLY IF: description has not been provided AND the assistant has not already asked for description in this conversation
  * Include "people" ONLY IF: people has not been provided AND the assistant has not already asked for people in this conversation
  * Do NOT re-add "location", "description", or "people" if the assistant already asked and the user skipped or ignored them
- Convert relative dates ("last June", "two years ago", "in 2019") to YYYY-MM-DD
- event_search: short phrase describing which event to find, for edit intent
- tags: split any comma- or space-separated tags into an array
- location: extract place name and/or address if mentioned; lat/lng are always null (set via map in UI)
- people: array of personal names mentioned in connection with this event (e.g. "with Sarah and Bob" → ["Sarah", "Bob"]). Use first names or full names exactly as the user typed them. Empty array or null if no people mentioned.
- end_date: populate when user mentions a duration, end date, or range (e.g. "from June 1 to June 10", "two-week trip ending March 5")"""

CLARIFY_SYSTEM = (
    "You help users log personal life events on their timeline. "
    "Some information is still missing or would enrich the event. "
    "Ask for it naturally and conversationally — ask for the most important missing piece first, "
    "then mention optional ones (location, description, people) briefly on the same turn if relevant. "
    "Make clear that location, description, and people are optional — the user can say 'skip' or 'none'. "
    "Be warm, brief, and encouraging. Don't repeat what's already been provided."
)

CONFIRM_EDIT_SYSTEM = (
    "You help users edit personal life events on their timeline. "
    "You found the event they mean but they haven't said what to change. "
    "Show them the current event details and ask warmly what they'd like to update. Be brief."
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _source_item(e: dict) -> dict:
    """A tappable source card for the app: id, title, dates, what the moment
    leads with, and a signed thumbnail. The web still reads the plain `events`
    titles alongside it."""
    media = e.get("media") or e.get("photos") or []
    visual = [m for m in media if (m.get("kind") or "photo") in ("photo", "video")]
    loc = e.get("location")
    if visual:
        kind = visual[0].get("kind") or "photo"
    elif any(m.get("kind") == "audio" for m in media):
        kind = "audio"
    elif isinstance(loc, dict) and loc.get("lat") is not None and loc.get("lng") is not None:
        kind = "place"
    elif any(m.get("kind") == "pdf" for m in media):
        kind = "pdf"
    else:
        kind = "note"
    thumb_url = None
    if visual and storage.is_configured():
        first = visual[0]
        key = first.get("thumb_key") or (first.get("key") if kind == "photo" else None)
        if key:
            try:
                thumb_url = await storage.presign_get(key)
            except Exception:
                thumb_url = None
    return {
        "_id": str(e.get("_id")),
        "title": e.get("title", ""),
        "date": str(e.get("date") or ""),
        "end_date": str(e["end_date"]) if e.get("end_date") else None,
        "kind": kind,
        "media_count": len(visual),
        "thumb_url": thumb_url,
        "focus": visual[0].get("focus") if visual else None,
    }


_DESCRIPTION_MAX_CHARS = 280


def _format_event_line(e: dict, people_names: dict | None = None) -> str:
    date = str(e.get("date", ""))[:10]
    title = e.get("title", "")
    location = e.get("location", "")
    if isinstance(location, dict):
        location = location.get("name") or location.get("address") or ""
    tags = " ".join(f"#{t}" for t in (e.get("tags") or []))
    parts = [f"[{date}] {title}"]
    if location:
        parts.append(f"({location})")
    if people_names:
        names = [people_names.get(str(pid)) for pid in (e.get("people") or [])]
        names = [n for n in names if n]
        if names:
            parts.append(f"with {', '.join(names)}")
    if tags:
        parts.append(tags)
    description = (e.get("description") or "").strip()
    if description:
        # Collapse whitespace so multi-line descriptions stay on one row, and
        # cap length so RAG context for ~12 events stays bounded.
        description = " ".join(description.split())
        if len(description) > _DESCRIPTION_MAX_CHARS:
            description = description[:_DESCRIPTION_MAX_CHARS].rstrip() + "…"
        parts.append(f"— {description}")
    return " ".join(parts)


def _json_default(value):
    # Nested Mongo values `_serialize_doc` doesn't reach, e.g. media[].uploaded_at.
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat()
    if isinstance(value, ObjectId):
        return str(value)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _sse(payload: dict) -> str:
    return f"data: {json.dumps(payload, default=_json_default)}\n\n"


def _parse_date(date_str: str) -> datetime:
    """Parse YYYY-MM-DD or YYYY-MM-DDTHH:MM from the LLM, always returning a UTC datetime."""
    try:
        if "T" in date_str:
            return datetime.fromisoformat(date_str).replace(tzinfo=timezone.utc)
        return datetime.fromisoformat(date_str + "T00:00:00").replace(tzinfo=timezone.utc)
    except Exception:
        return datetime.now(timezone.utc)


def _system_blocks(static_system: str) -> list[dict]:
    """Build a system-prompt list with a dynamic date preamble followed by
    the cached static prompt. The preamble must NOT be cached — it changes
    daily — but the bulk of the prompt still hits the cache."""
    today = datetime.now(timezone.utc)
    preamble = f"Today is {today.strftime('%A, %Y-%m-%d')} (UTC)."
    return [
        {"type": "text", "text": preamble},
        {"type": "text", "text": static_system, "cache_control": {"type": "ephemeral"}},
    ]


async def _anthropic_json(system: str, user_content: str) -> dict:
    """Non-streaming Anthropic call that returns parsed JSON. The static
    system block is cached via cache_control; a small dynamic preamble with
    today's date sits in front so the model can resolve relative dates."""
    response = await async_anthropic.messages.create(
        model=ANTHROPIC_MODEL,
        max_tokens=2048,
        system=_system_blocks(system),
        messages=[{"role": "user", "content": user_content}],
    )
    text = next((b.text for b in response.content if b.type == "text"), "")
    # Defensive: tolerate the model adding preamble around the JSON.
    match = re.search(r"\{.*\}", text, re.DOTALL)
    return json.loads(match.group() if match else text)


async def _visible_thread_ids(viewer_id) -> list:
    """All thread IDs this user can see — their own + subscribed-and-visible.
    Returned as ObjectIds (Mongo wants ObjectId; the Qdrant filter
    stringifies them)."""
    own = [
        t["_id"] async for t in threads_collection.find(
            {"owner_id": viewer_id}, {"_id": 1}
        )
    ]
    sub = [
        s["thread_id"] async for s in thread_subscriptions_collection.find(
            {"subscriber_user_id": viewer_id, "visible": True}, {"thread_id": 1}
        )
    ]
    return own + sub


NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"


async def _geocode_location(loc):
    """Look up lat/lng for a location dict via Nominatim. Returns the loc unchanged
    if coords are already present, the input isn't a dict with a name/address, or
    the lookup fails."""
    if not isinstance(loc, dict):
        return loc
    if loc.get("lat") is not None and loc.get("lng") is not None:
        return loc
    query = loc.get("address") or loc.get("name")
    if not query:
        return loc
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                NOMINATIM_URL,
                params={"q": query, "format": "json", "limit": 1},
                headers={"User-Agent": "personal-timeline/1.0", "Accept-Language": "en"},
            )
            resp.raise_for_status()
            data = resp.json()
            if data:
                return {
                    **loc,
                    "lat": float(data[0]["lat"]),
                    "lng": float(data[0]["lon"]),
                }
    except Exception:
        pass
    return loc


# Keywords the CLARIFY_SYSTEM prompt would naturally use when asking about
# each optional field. Used to detect what's already been asked so we never
# pester the user twice for the same thing.
_OPTIONAL_FIELD_KEYWORDS = {
    "people": ("people", "person", "anyone", "who was", "who else", "with you"),
    "location": ("location", "where", "place", "address"),
    "description": ("description", "describe", "few words", "tell me more", "anything else about"),
}


def _assistant_asked_about(messages: list[dict], keywords: tuple) -> bool:
    """Heuristic: did any prior assistant turn already ask the user about a
    field matched by these keywords?"""
    for m in messages:
        if m.get("role") != "assistant":
            continue
        lower = (m.get("content") or "").lower()
        if any(k in lower for k in keywords):
            return True
    return False


async def _resolve_people(names: list, owner_id=None) -> tuple[list, list]:
    """Map a list of person name strings to (matching_ids, unknown_names).
    Matching is case-insensitive and exact on the name field; the order of
    resulting ids preserves the user's mention order with duplicates removed.
    Restricted to people owned by `owner_id` when provided."""
    if not names:
        return [], []
    cleaned = [n.strip() for n in names if isinstance(n, str) and n.strip()]
    if not cleaned:
        return [], []
    lowered = list({n.lower() for n in cleaned})
    query: dict = {"$expr": {"$in": [{"$toLower": "$name"}, lowered]}}
    if owner_id is not None:
        query = {"$and": [query, {"owner_id": owner_id}]}
    cursor = people_collection.find(query, {"_id": 1, "name": 1})
    by_lower: dict[str, str] = {}
    async for doc in cursor:
        by_lower[doc["name"].lower()] = str(doc["_id"])

    ids: list = []
    seen: set = set()
    unknown: list = []
    for n in cleaned:
        pid = by_lower.get(n.lower())
        if pid:
            if pid not in seen:
                seen.add(pid)
                ids.append(pid)
        else:
            if n not in unknown:
                unknown.append(n)
    return ids, unknown


async def _apply_edit(event_id: str, changes: dict, owner_id):
    """Apply changes to an event and stream a confirmation. Yields SSE strings."""
    changes = dict(changes)
    if "date" in changes and isinstance(changes["date"], str):
        changes["date"] = _parse_date(changes["date"])
    if "end_date" in changes and isinstance(changes["end_date"], str):
        changes["end_date"] = _parse_date(changes["end_date"])
    if changes.get("location"):
        changes["location"] = await _geocode_location(changes["location"])
    changes["updated_at"] = datetime.now(timezone.utc)

    await events_collection.update_one(
        {"_id": ObjectId(event_id), "owner_id": owner_id},
        {"$set": changes},
    )
    updated = await events_collection.find_one({"_id": ObjectId(event_id)})
    serialized = _serialize_doc(updated)
    await embedding_service.upsert_event(serialized, owner_id=str(owner_id))

    changed_keys = [k for k in changes if k != "updated_at"]
    confirm_prompt = (
        f"Just updated the event \"{updated.get('title')}\"."
        f" Changed: {', '.join(changed_keys)}."
        " Write a brief, warm one-sentence confirmation."
    )
    async for token in _stream_tokens(
        "You confirm timeline event updates. Be brief and warm.",
        [{"role": "user", "content": confirm_prompt}],
    ):
        yield _sse({"type": "token", "content": token})

    yield _sse({"type": "event_updated", "event": serialized})


async def _stream_tokens(system: str, messages: list[dict]):
    """Async generator yielding text deltas from a streaming Anthropic call.
    Static system block is cached; a dynamic date preamble sits in front so
    the model can answer questions like 'what did I do last week'."""
    async with async_anthropic.messages.stream(
        model=ANTHROPIC_MODEL,
        max_tokens=2048,
        system=_system_blocks(system),
        messages=messages,
    ) as stream:
        async for text in stream.text_stream:
            yield text


async def _answer_question(messages: list[dict], visible_thread_ids: list, broad: bool = False):
    """Question answering as a tool loop: Claude searches the timeline with
    the chat_search tools (as many rounds as it needs, up to
    _MAX_TOOL_ROUNDS), then streams its answer. Yields SSE strings: `status`
    while a tool runs (clients that don't know it ignore it), `token`s, and
    `sources` once the answer is done (the memories the answer cited, in
    citation order), then `broaden` if Claude flagged it couldn't find the
    answer. Model markers ([[id]], [[search_more]]) are rewritten by
    CitationFilter before any text reaches the client."""
    max_rounds = _BROAD_MAX_TOOL_ROUNDS if broad else _MAX_TOOL_ROUNDS
    system = _system_blocks(AGENT_SYSTEM + (BROAD_ADDENDUM if broad else ""))
    effort = _BROAD_EFFORT if broad else CHAT_EFFORT
    # Prior turns are plain text; drop empty ones (the API rejects them).
    convo: list[dict] = [
        {"role": m["role"], "content": m["content"]}
        for m in messages
        if m.get("role") in ("user", "assistant") and (m.get("content") or "").strip()
    ]
    sources = SourceTracker()
    cites = CitationFilter(sources)

    def emit(text: str) -> str:
        return _sse({"type": "token", "content": text})

    for round_no in range(max_rounds + 1):
        final_round = round_no == max_rounds
        wrote = False
        # Hold a round's text back until it's clearly the answer: a short
        # preamble before a tool call ("Let me look that up!") is dropped
        # instead of being glued onto the real answer.
        held = ""
        async with async_anthropic.messages.stream(
            model=ANTHROPIC_MODEL,
            max_tokens=16000,
            system=system,
            tools=AGENT_TOOLS,
            # Out of rounds: answer with what's been found.
            tool_choice={"type": "none"} if final_round else {"type": "auto"},
            thinking={"type": "adaptive"},
            output_config={"effort": effort},
            messages=convo,
        ) as stream:
            async for text in stream.text_stream:
                if not wrote:
                    held += text
                    if len(held) < _PREAMBLE_HOLD_CHARS:
                        continue
                    wrote, text = True, held
                out = cites.feed(text)
                if out:
                    yield emit(out)
            response = await stream.get_final_message()

        if held and not wrote and response.stop_reason != "tool_use":
            wrote = True
            out = cites.feed(held)
            if out:
                yield emit(out)
        if wrote:
            tail = cites.flush()
            if tail:
                yield emit(tail)
        if response.stop_reason == "refusal" and not wrote:
            yield _sse({"type": "token", "content": "Sorry — I can't help with that one."})
        if response.stop_reason != "tool_use":
            break

        # Keep the whole turn (thinking + tool_use blocks) so the next round
        # continues it, then run every tool call in parallel and return all
        # results in one user message.
        convo.append({"role": "assistant", "content": response.content})
        calls = [b for b in response.content if b.type == "tool_use"]
        if wrote:
            yield _sse({"type": "token", "content": "\n\n"})
        for call in calls:
            yield _sse({"type": "status", "content": describe_tool_call(call.name, call.input or {})})

        async def _run(call):
            try:
                text = await run_tool(call.name, call.input or {}, visible_thread_ids, sources, broad=broad)
                return {"type": "tool_result", "tool_use_id": call.id, "content": text}
            except Exception as exc:
                return {
                    "type": "tool_result",
                    "tool_use_id": call.id,
                    "content": f"Error: {exc}",
                    "is_error": True,
                }

        results = await asyncio.gather(*(_run(c) for c in calls))
        convo.append({"role": "user", "content": list(results)})

    # Source cards are exactly what the answer cited, numbered to match its
    # [n] references. No citations (nothing found, small talk) → no cards.
    cited = [sources.docs[eid] for eid in cites.cited][:10]
    items = []
    for n, d in enumerate(cited, start=1):
        items.append({**await _source_item(_serialize_doc(d)), "cite": n})
    yield _sse({"type": "sources", "events": [d.get("title", "") for d in cited], "items": items})
    if cites.search_more and not broad:
        yield _sse({"type": "broaden"})


# ---------------------------------------------------------------------------
# Request model
# ---------------------------------------------------------------------------

class Message(BaseModel):
    role: str
    content: str


class PendingAction(BaseModel):
    type: str
    event_id: str
    changes: dict


class ChatRequest(BaseModel):
    messages: list[Message]
    action: PendingAction | None = None
    # "Search more broadly": answer the last question with the deeper search
    # (skips intent detection — it's always a question).
    broad: bool = False


# ---------------------------------------------------------------------------
# Route
# ---------------------------------------------------------------------------

@router.post("")
async def chat(req: ChatRequest, user: dict = Depends(require_auth)):
    messages = [m.model_dump() for m in req.messages]
    owner_id = user["_id"]
    # Computed once per request and passed into every search call so we
    # don't hit thread_subscriptions per sub-query.
    visible_thread_ids = await _visible_thread_ids(owner_id)

    async def generate():
        try:
            # Direct action dispatch — bypass intent detection for confirmed edits
            if req.action and req.action.type == "confirm_edit":
                async for chunk in _apply_edit(req.action.event_id, req.action.changes, owner_id):
                    yield chunk
                yield _sse({"type": "done"})
                return

            if req.broad:
                async for chunk in _answer_question(messages, visible_thread_ids, broad=True):
                    yield chunk
                yield _sse({"type": "done"})
                return

            # Build a plain-text conversation transcript for intent detection
            transcript = "\n".join(
                f"{m['role'].upper()}: {m['content']}" for m in messages
            )

            # ── Step 1: intent detection (fast, non-streaming JSON call) ──
            try:
                intent_data = await _anthropic_json(INTENT_SYSTEM, transcript)
            except Exception as exc:
                intent_data = {"intent": "query", "fields": {}, "missing_required": []}

            intent = intent_data.get("intent", "query")
            fields = intent_data.get("fields") or {}
            missing = intent_data.get("missing_required") or []
            event_search = intent_data.get("event_search")

            # ── CREATE flow ───────────────────────────────────────────────
            if intent == "create":
                # The LLM's missing_required is unreliable for optional fields —
                # it sometimes re-adds them after we've already asked. Filter
                # out anything the assistant has already asked about so we
                # never pester the user twice.
                asked_about = {
                    field: _assistant_asked_about(messages, kws)
                    for field, kws in _OPTIONAL_FIELD_KEYWORDS.items()
                }
                missing = [m for m in missing if not asked_about.get(m, False)]

                # Force "people" into missing if the user hasn't named anyone
                # and the assistant hasn't asked yet — otherwise the LLM may
                # skip prompting entirely for events with no obvious people.
                if (
                    not (fields.get("people") or [])
                    and "people" not in missing
                    and not asked_about["people"]
                ):
                    missing = [*missing, "people"]

                if missing:
                    # Ask for missing info conversationally
                    collected_parts = [
                        f"{k}: {v}" for k, v in fields.items() if v is not None
                    ]
                    collected_text = ", ".join(collected_parts) or "nothing yet"
                    clarify_prompt = (
                        f"Collected so far: {collected_text}.\n"
                        f"Still need: {', '.join(missing)}.\n"
                        "Ask the user for the missing information."
                    )
                    async for token in _stream_tokens(
                        CLARIFY_SYSTEM,
                        [{"role": "user", "content": clarify_prompt}],
                    ):
                        yield _sse({"type": "token", "content": token})

                else:
                    # All required fields present — create the event
                    date_val = _parse_date(fields["date"])
                    end_date_val = _parse_date(fields["end_date"]) if fields.get("end_date") else None
                    location_val = await _geocode_location(fields.get("location"))
                    people_ids, unknown_people = await _resolve_people(fields.get("people") or [], owner_id)

                    # Chat-created events land in the user's oldest thread.
                    # Users can move them later via the EventForm.
                    default_thread = await threads_collection.find_one(
                        {"owner_id": owner_id}, sort=[("created_at", 1)]
                    )
                    now = datetime.now(timezone.utc)
                    doc = {
                        "title": fields["title"],
                        "description": fields.get("description"),
                        "date": date_val,
                        "end_date": end_date_val,
                        "location": location_val,
                        "tags": fields.get("tags") or [],
                        "people": people_ids,
                        "owner_id": owner_id,
                        "thread_id": default_thread["_id"] if default_thread else None,
                        "created_at": now,
                        "updated_at": now,
                    }
                    result = await events_collection.insert_one(doc)
                    created = await events_collection.find_one({"_id": result.inserted_id})
                    serialized = _serialize_doc(created)
                    await embedding_service.upsert_event(serialized, owner_id=str(owner_id))

                    saved_people_names = [n for n in (fields.get("people") or []) if n not in unknown_people]
                    confirm_prompt = (
                        f"Just created an event: \"{fields['title']}\" "
                        f"on {fields['date']}."
                        + (f" Location: {fields.get('location')}." if fields.get("location") else "")
                        + (f" People: {', '.join(saved_people_names)}." if saved_people_names else "")
                        + (
                            f" Note: I couldn't find anyone named {', '.join(unknown_people)} — mention they can add them on the People page."
                            if unknown_people else ""
                        )
                        + " Write a brief, warm one-sentence confirmation."
                    )
                    async for token in _stream_tokens(
                        "You confirm that a timeline event was saved. Be brief and warm.",
                        [{"role": "user", "content": confirm_prompt}],
                    ):
                        yield _sse({"type": "token", "content": token})

                    yield _sse({"type": "event_created", "event": serialized})

            # ── EDIT flow ─────────────────────────────────────────────────
            elif intent == "edit":
                query = event_search or messages[-1]["content"]
                # Edit is owner-only — restrict the search to threads the
                # caller owns so they can't edit a shared-only event.
                own_thread_ids = [
                    t["_id"] async for t in threads_collection.find(
                        {"owner_id": owner_id}, {"_id": 1}
                    )
                ]
                relevant, weaker, _ = await ranked_search(
                    query, own_thread_ids, limit=3,
                )
                found = [_serialize_doc(d) for d in (relevant or weaker)[:3]]

                if not found:
                    async for token in _stream_tokens(
                        "You help manage a personal timeline.",
                        [{"role": "user", "content": (
                            f"The user wanted to edit an event matching '{query}' "
                            "but nothing was found. Apologise briefly and suggest "
                            "they check the timeline view to find the right event."
                        )}],
                    ):
                        yield _sse({"type": "token", "content": token})

                else:
                    target = found[0]
                    alternatives = found[1:]
                    changes = {k: v for k, v in fields.items() if v is not None}

                    if not changes:
                        # Found the event but don't know what to change — ask
                        event_summary = _format_event_line(target)
                        async for token in _stream_tokens(
                            CONFIRM_EDIT_SYSTEM,
                            [{"role": "user", "content": f"Found event: {event_summary}. What would the user like to change?"}],
                        ):
                            yield _sse({"type": "token", "content": token})

                    else:
                        # Defer the write — ask the user to confirm the match first
                        if changes.get("location"):
                            changes["location"] = await _geocode_location(changes["location"])

                        unknown_people: list = []
                        if changes.get("people"):
                            incoming_ids, unknown_people = await _resolve_people(changes["people"], owner_id)
                            existing_ids = list(target.get("people") or [])
                            merged = existing_ids + [pid for pid in incoming_ids if pid not in existing_ids]
                            if merged:
                                changes["people"] = merged
                            else:
                                # All names were unknown — don't overwrite existing list with empty
                                changes.pop("people", None)

                        intro = "I think you mean this event — does that look right?"
                        if unknown_people:
                            intro += f" (Couldn't find anyone named {', '.join(unknown_people)}.)"
                        yield _sse({"type": "token", "content": intro})
                        yield _sse({
                            "type": "pending_edit",
                            "target": target,
                            "alternatives": alternatives,
                            "changes": changes,
                        })

            # ── QUERY flow ────────────────────────────────────────────────
            else:
                async for chunk in _answer_question(messages, visible_thread_ids):
                    yield chunk

        except Exception as exc:
            yield _sse({"type": "token", "content": f"[Error: {exc}]"})

        yield _sse({"type": "done"})

    return StreamingResponse(generate(), media_type="text/event-stream")
