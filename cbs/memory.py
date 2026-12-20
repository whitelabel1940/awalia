"""Episodizer queue, embeddings retrieval and strength calculations."""
from cbs.storage import dump_trace
from cbs.llm.cost import for_step
from cbs.timing import embed as timed_embed, span
from datetime import date, timedelta
from hashlib import sha256
from cbs.storage import pack_vector, unpack_vector, EmbeddingModelMismatch
import json
import math
from array import array
from collections import defaultdict
import sys
from time import perf_counter
from typing import ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field

from cbs import clock
from cbs.autonomy_store import thread_prompt_view
from cbs.interests import bounded_interests, interest_prompt_view
from cbs.runtime import read_prompt, character_prefix
from cbs.steward import submit
from cbs.knowing import Observation


class MemoryField(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ConversationEpisode(MemoryField):
    summary: str = Field(min_length=1)
    details: str = Field(min_length=1)
    impression: str | None = Field(default=None, max_length=200)
    importance: float = Field(ge=0, le=1)
    pinned: bool
    first_turn: int | None = None
    last_turn: int | None = None


class UserFact(MemoryField):
    private: bool = False
    private_category: str | None = None
    operation: Literal["new", "confirm", "update"]
    fact_id: int | None = None
    content: str = Field(min_length=1)
    source_episode: int = Field(default=0, ge=0)
    importance: float = Field(ge=0, le=1)
    pinned: bool
    event_date: date | None = None
    learned_turn: int | None = None
    follow_up: bool = True
    follow_up_thread: int | None = None


class EpisodizerOutput(MemoryField):
    llm_role: ClassVar[str] = "steward"
    episodes: list[ConversationEpisode] = Field(min_length=1, max_length=5)
    user_facts: list[UserFact]
    observations: list[Observation] = Field(default_factory=list, max_length=12)
    haru_expressed: list["HaruExpressed"] = Field(default_factory=list)


class ImportFactsCheck(MemoryField):
    llm_role: ClassVar[str] = 'steward'
    user_facts: list[UserFact]


class HaruExpressed(MemoryField):
    operation: Literal["new", "reinforce", "change", "weaken"]
    interest_id: int | None = None
    topic: str = Field(min_length=1)
    kind: Literal["like", "dislike", "curiosity", "into", "opinion"]
    detail: str = Field(min_length=1)
    importance: float = Field(default=0.5, ge=0, le=1)
    evidence_turns: list[int] = Field(min_length=1)
    source_episode: int = Field(default=0, ge=0)


class NowSummary(MemoryField):
    llm_role: ClassVar[str] = "steward"
    summary: str = Field(min_length=1)


class EpisodeLink(MemoryField):
    target_episode: int
    relation: Literal["continues", "updates", "contradicts", "same_topic", "none"]
    reason: str


class EpisodeLinks(MemoryField):
    links: list[EpisodeLink]


class MonthlyDigest(MemoryField):
    llm_role: ClassVar[str] = "steward"
    summary: str = Field(min_length=1)
    details: str = Field(min_length=1)


def strength(memory, current=None):
    base = memory["importance"] + 0.3 * math.log1p(memory.get("recall_count", 0))
    elapsed = max(0, ((clock.parse(current) if current else clock.now()) -
                     clock.parse(memory.get("last_recalled_at") or memory.get("created_at") or memory["learned_at"])).total_seconds() / 86400)
    return base if memory["pinned"] else base * 0.5 ** (elapsed / 30)


def cosine(a, b):
    if len(a) != len(b) or not a:
        return 0.0
    # Python 3.14's C loop avoids several Python passes and temporary lists for
    # every record. Invalid/zero vectors still cannot enter the ranking.
    dot = math.sumprod(a,b)
    denominator = math.sqrt(math.sumprod(a,a) * math.sumprod(b,b))
    return dot / denominator if denominator and math.isfinite(denominator) and math.isfinite(dot) else 0.0


def optional_query_vector(pipeline, text, *, role, purpose):
    """Context ranking can fall back to saved metadata if retrieval is unavailable."""
    try:
        pipeline.store.require_embedding_model()
        vectors = for_step(pipeline.client, role, purpose).embed([text], pipeline.config.models.embedding, role='query')
        if len(vectors) == 1 and any(vectors[0]) and all(math.isfinite(n) for n in vectors[0]):
            return vectors[0]
    except Exception:
        return None
    return None


def vector_scores(pipeline, query, values):
    """Reuse decoded float32 documents and norms; content keys invalidate edits/reindex.

    Only this pipeline's current corpus is retained. No persistent index or new
    dependency; sumprod and the float32 source values preserve cosine ordering.
    """
    cache = getattr(pipeline, '_memory_vectors', {})
    current = {}
    qnorm = math.sumprod(query, query)
    scores = []
    for value in values:
        entry = cache.get(value) or current.get(value)
        if entry is None:
            if isinstance(value, bytes):
                vector = array('f')
                vector.frombytes(value)
                if sys.byteorder != 'little': vector.byteswap()
            else:
                vector = unpack_vector(value)
            entry = (vector, math.sumprod(vector, vector))
        current[value] = entry
        vector, norm = entry
        denominator = math.sqrt(qnorm * norm)
        dot = math.sumprod(query, vector) if len(query) == len(vector) else 0.0
        scores.append(dot / denominator if denominator and math.isfinite(denominator) and math.isfinite(dot) else 0.0)
    pipeline._memory_vectors = current
    return scores


class Retrieved(list):
    def __init__(self, items=(), query_vector=None, *, query_vectors=()):
        super().__init__(items)
        self.query_vectors = tuple(query_vectors) or ((query_vector,) if query_vector is not None else ())
        self.query_vector = self.query_vectors[0] if self.query_vectors else None


def retrieval_queries(text, recent):
    # Keep the newest text when unusually long messages exceed the embedding budget.
    utterance = text[-8000:]
    context_turns = [f"ユーザー: {t['user_text']}\nパートナー: {t['assistant_text']}" for t in recent[-2:]]
    context = "\n".join([*context_turns, utterance])[-8000:]
    return [context, utterance] if utterance.strip() and context != utterance else [context]


def episode_timestamp(memory):
    return memory.get('ended_at') or memory.get('started_at') or memory['created_at']


def episode_recency(memory):
    return clock.parse(episode_timestamp(memory)), memory['id']


def today_episodes(memories, recent, limit):
    if not limit:
        return []
    first = recent[0] if recent else {}
    oldest = (first.get('user_time') or {}).get('iso') or first.get('created_at')
    oldest = clock.parse(oldest) if oldest else None
    today = clock.today()
    eligible = (m for m in memories if m.get('status') != 'archived'
                and clock.local_date(episode_timestamp(m)) == today
                and (oldest is None or not m.get('started_at') or clock.parse(m['started_at']) < oldest))
    return sorted(eligible, key=episode_recency, reverse=True)[:limit]


def private_memory_exclusions(store, character_id):
    """Return episode and job IDs barred from memory context by D3."""
    with store.connect() as db:
        private_sources = db.execute(
            "SELECT character_id,source_episode,private,private_category,mention_override,status FROM user_facts "
            "WHERE character_id=? AND private=1 AND source_episode IS NOT NULL", (character_id,))
        blocked_episodes = {r['source_episode'] for r in private_sources if not store.fact_policy(r, db)['allow_mention']}
        blocked_jobs = {r[0] for r in db.execute(
            "SELECT DISTINCT j.id FROM memory_jobs j "
            "JOIN situations p ON p.character_id=? AND p.private=1 AND p.turn_id IS NOT NULL "
            "WHERE p.turn_id BETWEEN j.first_turn AND j.last_turn", (character_id,))}
    return blocked_episodes, blocked_jobs


def _blocked_memory_ids(episodes, blocked_episodes, blocked_jobs):
    return blocked_episodes | {m['id'] for m in episodes if m.get('job_id') in blocked_jobs}


def landmark_memories(episodes, digests, blocked_ids):
    """Pick important episodes across months, then the highest-ranked digests."""
    def priority(m):
        return bool(m.get('pinned')), float(m.get('importance') or 0), int(m.get('recall_count') or 0), m['id']

    ranked = sorted((m for m in episodes if m['id'] not in blocked_ids
                     and (m.get('pinned') or (m.get('importance') or 0) >= .4)),
                    key=priority, reverse=True)
    by_month, remainder = {}, []
    for m in ranked:
        month = clock.parse(m.get('started_at') or m['created_at']).strftime('%Y-%m')
        if month in by_month:
            remainder.append(m)
        else:
            by_month[month] = m
    picked = (list(by_month.values()) + remainder)[:3]
    digests = sorted((d for d in digests if blocked_ids.isdisjoint(d.get('episode_ids') or ())),
                     key=lambda d: (bool(d.get('pinned')), float(d.get('importance') or 0),
                                    d.get('month') or '', d['id']), reverse=True)[:2]
    return [('memory', m) for m in picked] + [('digest', d) for d in digests]


def today_packet_memories(store, character_id, memories, recent, *, limit, exclude_ids=(), current=None):
    """Non-private same-living-day episodes outside recent, bounded for Actor/Check."""
    picked = today_episodes(memories, recent, limit)
    if not picked:
        return []
    blocked_episodes, blocked_jobs = private_memory_exclusions(store, character_id)
    excluded = set(exclude_ids) | blocked_episodes
    items = [m for m in picked if m['id'] not in excluded and m.get('job_id') not in blocked_jobs]
    items.sort(key=episode_recency)
    result = []
    for m in items:
        stamp_at = m.get('started_at') or m.get('created_at')
        entry = {'ref': f"memory:{m['id']}", 'id': m['id'],
                 'summary': (m.get('summary') or '')[:220], 'details': (m.get('details') or '')[:500]}
        if impression := (m.get('impression') or '').strip():
            entry['impression'] = impression[:200]
        if stamp_at:
            entry['time'] = clock.stamp(stamp_at, current)
        result.append(entry)
    return result


def recent_impressions(store, character_id):
    """Sample the newest, middle and oldest eligible impressions for self-reflection."""
    first = (clock.today() - timedelta(days=13)).isoformat()
    stamp_at = "COALESCE(NULLIF(started_at, ''), created_at)"
    with store.connect() as db:
        rows = db.execute(
            f"SELECT id, job_id, {stamp_at} AS stamp_at, summary, impression FROM memory_episodes "
            f"WHERE character_id=? AND impression IS NOT NULL AND {clock.sql_day(stamp_at)}>=? "
            f"AND julianday({stamp_at})<=julianday(?) ORDER BY julianday(stamp_at) DESC, id DESC",
            (character_id, first, clock.iso()),
        ).fetchall()
    if not rows:
        return []
    blocked_episodes, blocked_jobs = private_memory_exclusions(store, character_id)
    candidates = [row for row in rows if row['id'] not in blocked_episodes and row['job_id'] not in blocked_jobs
                  and row['impression'].strip()]
    if len(candidates) > 3:
        candidates = [candidates[0], candidates[len(candidates) // 2], candidates[-1]]
    return [{'time': clock.stamp(row['stamp_at']), 'summary': (row['summary'] or '')[:180],
             'impression': row['impression'][:200]} for row in candidates]


def timed_memory(memory, current=None, *, include_impression=True):
    result = {k: v for k, v in memory.items() if k not in ("embedding", "impression")}
    if include_impression and (impression := (memory.get("impression") or "").strip()):
        result["impression"] = impression
    value = memory.get("started_at") or memory.get("learned_at") or memory.get("created_at")
    if value:
        result["time"] = clock.stamp(value, current)
    if memory.get("month"):
        result["time"] = {"month": memory["month"], "absolute": memory["month"].replace("-", "年") + "月",
                          "relative": clock.relative(memory["month"] + "-01", current)}
    if memory.get("event_date"):
        result["event_time"] = clock.stamp(memory["event_date"], current)
    if memory.get("scheduled_date"):
        result["scheduled_time"] = clock.stamp(memory["scheduled_date"], current)
    if memory.get("due_at"):
        result["due_time"] = clock.stamp(memory["due_at"], current)
    return result


def timed_turn(turn):
    return {**turn, "user_time": clock.stamp(turn["created_at"]),
            "assistant_time": clock.stamp(turn.get("assistant_at") or turn["created_at"]),
            "utterances": [{'speaker': role, 'at': turn.get(at) or turn['created_at'], 'text': turn.get(text) or ''}
                           for role, at, text in (('user', 'created_at', 'user_text'), ('assistant', 'assistant_at', 'assistant_text'))],
            "date_lookup": clock.calendar(turn["created_at"])}


def attach_episode_excerpts(store, character_id, memory_episodes, *, recent=(), judge=None,
                            candidate_memories=(), max_episodes=2, max_turns=6,
                            max_utterance_chars=220, max_episode_chars=1800):
    if not memory_episodes or min(max_episodes, max_turns, max_utterance_chars, max_episode_chars) <= 0:
        return
    blocked_episodes, blocked_jobs = private_memory_exclusions(store, character_id)
    allowed_refs = {u.ref for u in judge.memory_use
                    if u.relevant_now == 'yes' and u.private_topic_current == 'yes'} if judge else set()
    allowed_episodes = {m.get('source_episode') for m in candidate_memories
                        if m['ref'].startswith('fact:') and m['ref'] in allowed_refs}
    shown_turns = {t['id'] for t in recent if t.get('id') is not None}
    exclude_shown = f"AND t.id NOT IN ({','.join('?' for _ in shown_turns)})" if shown_turns else ''
    eligible = [m for m in memory_episodes if m.get('job_id') not in blocked_jobs
                and (m['id'] not in blocked_episodes or m['id'] in allowed_episodes)]
    with store.connect() as db:
        for m in eligible[:max_episodes]:
            if not (m.get('conversation_id') and m.get('started_at') and m.get('ended_at')):
                continue
            # Bound the rows and text read from SQLite, keeping the first and most recent turns.
            rows = db.execute(f"""
                WITH eligible AS (
                    SELECT t.id FROM turns t LEFT JOIN memory_jobs j ON j.id=?
                    WHERE t.conversation_id=? AND t.status='completed'
                      AND julianday(t.created_at)>=julianday(?)
                      AND julianday(COALESCE(t.assistant_at,t.created_at))<=julianday(?)
                      AND (j.id IS NULL OR t.id BETWEEN j.first_turn AND j.last_turn)
                      AND NOT EXISTS (SELECT 1 FROM situations p WHERE p.character_id=? AND p.turn_id=t.id AND p.private=1)
                      AND NOT EXISTS (SELECT 1 FROM photo_redacted_turns p WHERE p.id=t.id)
                      {exclude_shown}
                ), picked AS (
                    SELECT MIN(id) AS id FROM eligible
                    UNION SELECT id FROM (SELECT id FROM eligible ORDER BY id DESC LIMIT ?)
                )
                SELECT substr(t.user_text,1,?) AS user, substr(t.assistant_text,1,?) AS assistant
                FROM picked JOIN turns t ON t.id=picked.id ORDER BY t.id ASC
                """, (m.get('job_id'), m['conversation_id'], m['started_at'], m['ended_at'],
                      character_id, *shown_turns, max_turns - 1, max_utterance_chars, max_utterance_chars)).fetchall()
            excerpts = []
            remaining = max_episode_chars
            for i, row in enumerate(rows):
                budget = remaining // (len(rows) - i)
                user, assistant = row['user'] or '', row['assistant'] or ''
                user = user[:max(budget // 2, budget - len(assistant))]
                assistant = assistant[:budget - len(user)]
                remaining -= len(user) + len(assistant)
                excerpts.append({'user': user, 'assistant': assistant})
            if excerpts:
                m['excerpts'] = excerpts


def related_past_memories(pipeline, context, *, limit=2, min_days=14):
    feeling = ((context.get('feeling') or {}).get('sentence') or '')[:120]
    events = [' '.join((e.get(k) or '')[:60] for k in ('topic', 'summary'))
              for e in context.get('life_events', [])[:4]]
    impressions = [' '.join((e.get(k) or '')[:60] for k in ('summary', 'impression'))
                   for e in context.get('recent_impressions', [])[:3]]
    turns = [' '.join((t.get(k) or '')[:120] for k in ('user_text', 'assistant_text'))
             for t in reversed(context.get('today_turns', [])[-4:])]
    query = '\n'.join(part.strip() for part in [feeling, *events, *impressions, *turns] if part.strip())[:1200]
    if not query or limit <= 0:
        return []

    store, cid = pipeline.store, pipeline.config.character.id
    episodes = store.list_memory_episodes(cid)
    blocked_ids = _blocked_memory_ids(episodes, *private_memory_exclusions(store, cid))
    today = clock.today()
    cutoff, month = today - timedelta(days=min_days), today.strftime('%Y-%m')
    candidates = [('memory', m) for m in episodes if m['embedding'] is not None and m['id'] not in blocked_ids
                  and clock.local_date(episode_timestamp(m)) < cutoff]
    candidates += [('digest', d) for d in store.list_monthly_digests(cid) if d['embedding'] is not None
                   and d['month'] < month and blocked_ids.isdisjoint(d['episode_ids'])]
    if not candidates:
        return []
    vector = optional_query_vector(pipeline, query, role='query', purpose='self_reflection')
    if vector is None:
        return []
    scored = [(cosine(vector, unpack_vector(m['embedding'])), kind, m) for kind, m in candidates]
    threshold = max(.45, sum(s for s, _, _ in scored) / len(scored) + .05) if len(scored) >= 4 else .50
    result = []
    for score, kind, m in sorted(scored, key=lambda row: row[0], reverse=True)[:limit]:
        if score < threshold:
            break
        entry = {'ref': f"{kind}:{m['id']}", 'time': timed_memory(m)['time'],
                 'summary': m['summary'][:180], 'details': m['details'][:240]}
        if kind == 'memory' and (impression := (m.get('impression') or '').strip()):
            entry['impression'] = impression[:200]
        result.append(entry)
    return result


@span('user_retrieval')
def retrieve(pipeline, text, recent):
    from cbs.config import archived_margin
    pipeline.store.require_embedding_model()
    from cbs.interests import salience, timed_interest
    interests = pipeline.store.list_interests(pipeline.config.character.id)
    foreground = {i['id'] for i in sorted((i for i in interests if i['status'] != 'fading'),
                                        key=lambda i: (-salience(i), i['id']))[:6]}
    cid = pipeline.config.character.id
    episodes = pipeline.store.list_memory_episodes(cid)
    digests = pipeline.store.list_monthly_digests(cid)
    blocked_ids = _blocked_memory_ids(episodes, *private_memory_exclusions(pipeline.store, cid)) if episodes or digests else set()
    # A digest cannot be used once one of its sources is barred from memory context.
    digests = [d for d in digests if blocked_ids.isdisjoint(d['episode_ids'])]
    groups = (("memory", episodes),
              ("fact", pipeline.store.list_user_facts(cid, current_only=True)),
              ("digest", digests),
              ("interest", [i for i in interests if i['id'] not in foreground]))
    from cbs.knowing import candidates as understanding_candidates
    if not any(items for _, items in groups):
        pipeline._memory_vectors = {}
        return Retrieved(understanding_candidates(pipeline))
    queries = retrieval_queries(text, recent)
    query_vectors = tuple(timed_embed(pipeline, queries, role="query", purpose="user_retrieval"))
    vector = query_vectors[0]
    documents = [(prefix, memory) for prefix, memories in groups for memory in memories if memory.get('embedding')]
    values = [m['embedding'] for _, m in documents]
    scores = [vector_scores(pipeline, query, values) for query in query_vectors]
    scored = [(prefix, memory, max(similarities))
              for (prefix, memory), similarities in zip(documents, zip(*scores))]
    non_interest = [(prefix, memory, similarity) for prefix, memory, similarity in scored if prefix != "interest"]
    total_score = sum(s for _, _, s in non_interest)
    total_count = len(non_interest)
    derived_by_episode = defaultdict(list)
    for prefix, memory, similarity in non_interest:
        if prefix == "memory":
            derived_by_episode[memory["id"]].append(similarity)
        elif prefix == "fact" and memory.get("source_episode") is not None:
            derived_by_episode[memory["source_episode"]].append(similarity)
        elif prefix == "digest":
            for episode_id in set(memory.get("episode_ids") or ()):
                derived_by_episode[episode_id].append(similarity)

    def background_for(episode_id):
        # Compare against other documents so an episode and its derivatives do not raise its own threshold.
        excluded = derived_by_episode.get(episode_id, ())
        remaining = total_count - len(excluded)
        if remaining > 0:
            return (total_score - sum(excluded)) / remaining
        return total_score / total_count if total_count else 0.0

    margin = archived_margin(pipeline.config)
    today = {m['id']: m for m in today_episodes(episodes, recent, pipeline.config.memory.today_episode_max)}
    candidates = []
    for prefix, memories in groups:
        ranked = []
        for _, memory, similarity in (item for item in scored if item[0] == prefix):
            if memory.get("status") == "archived" and similarity < background_for(memory["id"]) + margin:
                continue
            power = salience(memory) if prefix == "interest" else strength(memory)
            ranked.append({**memory, "ref": f"{prefix}:{memory['id']}",
                           "strength": power, "similarity": similarity, "rank": similarity * (0.5 + power)})
        selected = sorted(ranked, key=lambda m: (-m["rank"], m["id"]))[:8]
        if prefix == 'memory':
            today.update((m['id'], m) for m in ranked if m['id'] in today)
            # A clear semantic cue already passed the archived gate above.
            # Do not let age decay and many recent records crowd it out again.
            cue = sorted((m for m in ranked if m.get('status')=='archived'),key=lambda m:(-m['similarity'],m['id']))[:2]
            selected = cue + [m for m in selected if m['id'] not in {c['id'] for c in cue}][:8-len(cue)]
        candidates.extend({**timed_interest(m), **{k:m[k] for k in ('strength','similarity','rank')}}
                          if prefix == 'interest' else timed_memory(m) for m in selected)
        # Manual corrections have no vector yet. Keep a bounded set immediately usable.
        if prefix == 'fact':
            candidates.extend({**timed_memory(m), 'ref': f"fact:{m['id']}"} for m in memories[-8:] if not m.get('embedding'))
    # A relevant non-private fact can reconnect its exact source episode even
    # when the original did not pass the archive gate.
    source_ids = [m.get('source_episode') for m in sorted((m for m in candidates if m['ref'].startswith('fact:') and not m.get('private')),
        key=lambda m:-m.get('similarity',0))[:2]]
    existing_refs = {m['ref'] for m in candidates}
    originals = []
    for prefix,memory,similarity in scored:
        if prefix=='memory' and memory['id'] in source_ids and memory.get('status')=='archived' and f"memory:{memory['id']}" not in existing_refs:
            power = strength(memory)
            originals.append({**timed_memory(memory),'ref':f"memory:{memory['id']}",'strength':power,'similarity':similarity,'rank':similarity*(.5+power),'retrieval_reason':'fact_source'})
    if originals:
        keep = [m for m in candidates if m['ref'].startswith('memory:')][:8-len(originals)]
        candidates = [m for m in candidates if not m['ref'].startswith('memory:')] + originals + keep
    if today:
        candidates_by_ref = {m['ref']: m for m in candidates}
        for episode_id, memory in today.items():
            ref = f'memory:{episode_id}'
            candidates_by_ref[ref] = {**timed_memory(memory), 'ref': ref, 'retrieval_reason': 'today'}
        candidates = list(candidates_by_ref.values())
    landmarks = landmark_memories(episodes, digests, blocked_ids)
    if landmarks:
        candidates_by_ref = {m['ref']: m for m in candidates}
        similarities = {f"{kind}:{m['id']}": score for kind, m, score in scored if kind in ('memory', 'digest')}
        for kind, m in landmarks:
            ref = f"{kind}:{m['id']}"
            if ref in candidates_by_ref:
                candidates_by_ref[ref]['landmark'] = True
            else:
                entry = {**timed_memory(m), 'ref': ref, 'retrieval_reason': 'landmark', 'landmark': True}
                if ref in similarities:
                    entry['similarity'] = similarities[ref]
                candidates.append(entry)
    pipeline.store.require_embedding_model()
    candidates.extend(understanding_candidates(pipeline, vector))
    return Retrieved(candidates, query_vectors=query_vectors)


def enqueue_pending(pipeline, retry=False):
    for job in pipeline.store.memory_jobs(retry=retry, character_id=pipeline.config.character.id):
        submit(pipeline.store, episodize, pipeline, job)
    # Memories may already be committed when shutdown stops their followups.
    # Replay those stages without generating/inserting the memories a second time.
    with pipeline.store.connect() as db:
        jobs = [dict(row) for row in db.execute(
            "SELECT j.* FROM memory_jobs j JOIN conversations c ON c.id=j.conversation_id "
            "JOIN sessions s ON s.id=c.session_id WHERE s.character_id=? AND j.status='completed' "
            "AND json_extract(trace_text(j.trace_json),'$.followups_pending')=1", (pipeline.config.character.id,))]
    for job in jobs:
        submit(pipeline.store, finish_memory_followups, pipeline, job)


def _reply_sources(pipeline, cid=None):
    store = pipeline.store
    if cid is None:
        cid = pipeline.config.character.id
    groups = [('canon', store.list_canon(cid)), ('plan', store.list_plans(cid))]
    keyed = []
    for prefix, items in groups:
        for item in items:
            text = json.dumps(item, ensure_ascii=False, sort_keys=True)
            key = sha256((pipeline.config.models.embedding + text).encode()).hexdigest()
            keyed.append((prefix, item, text, key))
    return groups, keyed


def warm_reply_embeddings(pipeline):
    """Optional document indexing after persistence; retrieval retains lazy fallback."""
    pipeline.store.require_embedding_model()
    _, keyed = _reply_sources(pipeline)
    _source_vectors(pipeline, keyed)


def warm_user_fact_embeddings(pipeline):
    """Index notebook corrections after the response, never in the edit/reply path."""
    store, cid = pipeline.store, pipeline.config.character.id
    from cbs.config import embedding_model
    wanted = embedding_model(pipeline.config)
    missing = [f for f in store.list_user_facts(cid,current_only=True) if not f['embedding']][:64]
    if not missing:
        return
    store.require_embedding_model()
    from cbs.candidates import source_documents
    documents = source_documents(pipeline,[{**f,'ref':f"fact:{f['id']}"} for f in missing])
    vectors = _source_vectors(pipeline,documents)
    with store.connect() as db:
        store.check_embedding_model(db,wanted,writing=True)
        for fact,document in zip(missing,documents):
            vector = vectors[document[3]]
            db.execute("UPDATE user_facts SET embedding=? WHERE id=? AND character_id=? AND status='current' AND content=? AND embedding IS NULL", (pack_vector(vector),fact['id'],cid,fact['content']))


def cached_source_vectors(pipeline, keyed):
    """Read only the requested source vectors; never generate missing documents."""
    keys = list(dict.fromkeys(k[3] for k in keyed))
    cached = {}
    with pipeline.store.connect() as db:
        for offset in range(0, len(keys), 500):
            batch = keys[offset:offset+500]
            rows = db.execute('SELECT * FROM reply_embeddings WHERE cache_key IN (' +
                              ','.join('?' for _ in batch) + ')', batch)
            cached.update((r['cache_key'], unpack_vector(r['embedding'])) for r in rows)
        # A fact's cap document is exactly the text used by its retrieval index.
        # Reuse any already indexed copy, without calling the provider again.
        for kind,item,content,key in keyed:
            if kind == 'fact' and key not in cached:
                row = db.execute('SELECT embedding FROM user_facts WHERE character_id=? AND content=? '
                                 'AND embedding IS NOT NULL LIMIT 1',
                                 (pipeline.config.character.id,content)).fetchone()
                if row:
                    cached[key] = unpack_vector(row['embedding'])
    return cached


def _source_vectors(pipeline, keyed):
    store = pipeline.store
    model = pipeline.config.models.embedding
    wanted = model if '/' in model else pipeline.config.llm.provider + '/' + model
    if any(key != sha256((model + content).encode()).hexdigest() for _,_,content,key in keyed):
        raise EmbeddingModelMismatch('queued source embedding model changed')
    cached = cached_source_vectors(pipeline, keyed)
    missing = list({k[3]:k for k in keyed if k[3] not in cached}.values())
    if missing:
        vectors = timed_embed(pipeline, [k[2] for k in missing], role="document", purpose="reply_sources", model=model)
        if len(vectors) != len(missing) or any(not v or not all(math.isfinite(n) for n in v) for v in vectors):
            raise ValueError('invalid source embeddings')
        with store.connect() as db:
            store.check_embedding_model(db, wanted, writing=True)
            for entry, vector in zip(missing, vectors):
                cached[entry[3]] = vector
                db.execute('INSERT OR IGNORE INTO reply_embeddings VALUES (?, ?)', (entry[3], pack_vector(vector)))
    return cached


def _candidate_cache_items(store, cid, reply_groups, knowing, current):
    from cbs.reading import book_candidates

    items = [{**item, 'ref': f"{kind}:{item['plan_id' if kind == 'plan' else 'id']}"}
             for kind, group in reply_groups for item in group]
    items.extend({**e, 'ref': f"episode:{e['id']}"} for e in store.list_episodes(cid))
    used_cutoff = current - timedelta(days=7)
    items.extend(t for t in store.list_threads(cid, eligible_only=False)
                 if t['status'] == 'open' or (t['status'] == 'used' and
                     clock.parse((t['told_at'] or {}).get('iso') or t['updated_at']) >= used_cutoff))
    items.extend(book_candidates(store.list_books(cid)))
    items.extend({**f, 'ref': f"fact:{f['id']}"} for f in store.list_user_facts(cid, current_only=True))
    items.extend({**i, 'ref': f"interest:{i['id']}"} for i in store.list_interests(cid))
    if knowing is not None:
        items.extend({**i, 'ref': f"understanding:{i['id']}"} for i in store.list_understandings(cid, knowing)
                     if not i['expired'])
    memory_cutoff = current - timedelta(days=2)
    for memory in store.list_memory_episodes(cid):
        if clock.parse(episode_timestamp(memory)) >= memory_cutoff:
            item = {**memory, 'ref': f"memory:{memory['id']}"}
            # Retrieval strips whitespace from impressions before building candidates.
            items.extend((item, timed_memory(item, current)))
    return items


def prune_reply_embeddings(pipeline):
    """Remove only cache entries that no character can currently reference."""
    from cbs.candidates import source_documents
    from cbs.config import embedding_model, equivalent_embedding_model
    from cbs.shutdown import checkpoint

    store, config = pipeline.store, pipeline.config
    with store.connect() as db:
        # The source readers open their own SQLite connections. A reserved write
        # lock lets them read while keeping the model and source records consistent.
        db.execute('BEGIN IMMEDIATE')
        cached = db.execute('SELECT cache_key, length(embedding) FROM reply_embeddings').fetchall()
        if not cached:
            return {'pruned': 0, 'bytes_removed': 0}
        index = db.execute('SELECT model FROM embedding_index WHERE id=1').fetchone()
        recorded = index['model'] if index else None
        wanted = embedding_model(config)
        canonical = equivalent_embedding_model(wanted)
        leaf = canonical.rsplit('/', 1)[-1]
        if (not config.models.embedding or not recorded or recorded == 'mixed:reindex-required' or
                (recorded != leaf and equivalent_embedding_model(recorded) != canonical)):
            return {'pruned': 0, 'skipped': True}
        models = {config.models.embedding, recorded, wanted, canonical, leaf}
        models.update(name for name in (f'gemini/{leaf}', f'openrouter/google/{leaf}')
                      if equivalent_embedding_model(name) == canonical)

        # Ledger events identify their character through sessions. The other
        # source tables can have records for characters without a session.
        character_tables = ('sessions', 'canon_facts', 'episodes', 'threads', 'books',
                            'user_facts', 'interests', 'memory_episodes')
        has_understandings = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='user_understandings'").fetchone()
        if has_understandings:
            character_tables += ('user_understandings',)
        characters = db.execute(' UNION '.join(f'SELECT character_id FROM {table}' for table in character_tables))
        keep_keys = set()
        with clock.at(clock.now()) as current:
            for cid, in characters:
                checkpoint()
                groups, reply_docs = _reply_sources(pipeline, cid)
                items = _candidate_cache_items(store, cid, groups, config.knowing if has_understandings else None, current)
                documents = reply_docs + source_documents(pipeline, items)
                keep_keys.update(sha256((model + content).encode()).hexdigest()
                                 for _, _, content, _ in documents for model in models)

        orphaned = [(key, size) for key, size in cached if key not in keep_keys]
        for offset in range(0, len(orphaned), 500):
            checkpoint()
            keys = [key for key, _ in orphaned[offset:offset + 500]]
            db.execute('DELETE FROM reply_embeddings WHERE cache_key IN (' + ','.join('?' for _ in keys) + ')', keys)
        return {'pruned': len(orphaned), 'bytes_removed': sum(size for _, size in orphaned)}


def reply_candidates(pipeline, reply, packet):
    """Nearest canon/plans plus every Packet source and active plan; cache source vectors."""
    pipeline.store.require_embedding_model()
    groups, keyed = _reply_sources(pipeline)
    # Counts only: no semantic filtering, and every small-group record survives.
    large = {prefix for prefix, items in groups if len(items) > 6}
    if large:
        cached = _source_vectors(pipeline, [k for k in keyed if k[0] in large])
        vectors = timed_embed(pipeline, [reply], role="query", purpose="reply_retrieval")
        if len(vectors) != 1 or not vectors[0] or not all(math.isfinite(n) for n in vectors[0]):
            raise ValueError('invalid query embedding')
        query = vectors[0]
    selected = []
    for prefix, _ in groups:
        entries_for_group = [k for k in keyed if k[0] == prefix]
        nearest = (sorted(entries_for_group, key=lambda k: -cosine(query, cached[k[3]]))[:6]
                   if prefix in large else entries_for_group)
        entries = {k[1]['id' if prefix == 'canon' else 'plan_id']: timed_memory(k[1]) for k in nearest}
        keys = ('canon_facts', 'counterevidence_memories') if prefix == 'canon' else ('unfinished_ledger', 'counterevidence_memories')
        for key in keys:
            for item in packet.get(key, []):
                if key == 'counterevidence_memories' and not item['ref'].startswith(prefix + ':'):
                    continue
                entries[item['id' if prefix == 'canon' else 'plan_id']] = item
        selected.append(list(entries.values()))
    pipeline.store.require_embedding_model()
    return selected


def _episodizer_threads(threads):
    # A paused follow-up can still be closed if the user reports its outcome.
    candidates = [t for t in threads if t['status'] == 'open' or
                  (t['kind'] == 'follow_up' and t['status'] in ('used', 'blocked'))]
    candidates.sort(key=lambda t: (t['status'] != 'blocked', t['kind'] == 'follow_up',
                                    clock.parse(t['updated_at'] or t['created_at']), t['id']), reverse=True)
    keys = {'id', 'ref', 'kind', 'status', 'topic', 'detail', 'due_at', 'source_ref'}
    return [{k: v for k, v in thread_prompt_view(t, detail_limit=200).items() if k in keys} for t in candidates[:40]]


def _episodizer_facts(facts, query, *, limit=64):
    if len(facts) <= limit:
        return facts
    current = clock.now()
    since = current - timedelta(days=14)

    def priority(fact):
        at = clock.parse(fact.get('last_confirmed_at') or fact['learned_at'])
        recent = since <= at <= current
        vector = fact.get('embedding')
        similarity = cosine(query, unpack_vector(vector)) if query is not None and vector and not recent else 0
        return (recent, similarity, at, fact['importance'], fact['id'])

    return sorted(facts, key=priority, reverse=True)[:limit]


def episodize(pipeline, job, *, followups=True):
    store, cid = pipeline.store, pipeline.config.character.id
    with store.connect() as connection:
        if not connection.execute("UPDATE memory_jobs SET status='running' WHERE id=? AND status='pending' AND conversation_id IN "
                "(SELECT c.id FROM conversations c JOIN sessions s ON s.id=c.session_id WHERE s.character_id=?)", (job["id"],pipeline.config.character.id)).rowcount:
            return
        turns = [dict(r) for r in connection.execute("SELECT * FROM turns WHERE conversation_id=? AND status='completed' AND id BETWEEN ? AND ? ORDER BY id",
                 (job["conversation_id"], job["first_turn"], job["last_turn"]))]
    from cbs.photos import model_turns
    turns = model_turns(store, turns)
    trace, started = {}, perf_counter()
    try:
        facts = store.list_user_facts(cid, current_only=True)
        interests = store.list_interests(cid)
        query = None
        if len(facts) > 64 or len(interests) > 40:
            text = '\n'.join((t['user_text'] or '') + '\n' + (t['assistant_text'] or '') for t in turns)
            query = optional_query_vector(pipeline, text[-8000:], role='memory', purpose='memory')
        selected_facts = _episodizer_facts(facts, query)
        # A prior fading interest can still match a new mention and be reinforced.
        selected_interests = bounded_interests(interests, query_vector=query, include_fading=True)
        context = {"conversation_id": job["conversation_id"], "turns": [timed_turn({k: v for k, v in t.items() if k != "trace_json"}) for t in turns],
                   "current_threads": _episodizer_threads(store.list_threads(cid)),
                   "private_categories": store.private_settings(cid),
                   "private_facts_policy": store.private_context(cid),
                   "current_user_facts": [timed_memory(f) for f in selected_facts],
                   "current_interests": [interest_prompt_view(i, include_time=True) for i in selected_interests]}
        if len(selected_facts) < len(facts) or len(selected_interests) < len(interests):
            context['existing_context_is_subset'] = True
        if not followups:
            context['import_context'] = read_prompt('import_context')
        knowing_setting = store.knowing_setting(cid)
        context['inference_stopped'] = bool(knowing_setting['stopped'])
        messages = [{"role": "user", "content": json.dumps(context, ensure_ascii=False)}]
        trace = {"request": {"model": pipeline.config.models.steward, "system": (read_prompt("episodizer") + character_prefix(pipeline.character, actor=True, store=pipeline.store)), "messages": messages,
                             "schema": EpisodizerOutput.model_json_schema()}}
        result = for_step(pipeline.client, 'memory', 'memory').generate_json(pipeline.config.models.steward, (read_prompt("episodizer") + character_prefix(pipeline.character, actor=True, store=pipeline.store)), messages, EpisodizerOutput)
        trace = pipeline._safe_trace(result.trace())
        output = EpisodizerOutput.model_validate_json(pipeline.client.sanitize_text(result.parsed.model_dump_json()))
        if not followups and output.user_facts:
            # Import runs newest first. A dedicated semantic check must not
            # combine an older report with a later existing event or swap the
            # speaker and addressee. Code provides chronology, not meaning.
            review_context = {**context, 'episodes': [e.model_dump(mode='json', exclude={'impression'}) for e in output.episodes],
                'proposed_facts': [f.model_dump(mode='json') for f in output.user_facts]}
            review = for_step(pipeline.client, 'memory', 'memory').generate_json(pipeline.config.models.steward, read_prompt('import_facts_check'),
                [{'role': 'user', 'content': json.dumps(review_context, ensure_ascii=False)}], ImportFactsCheck)
            checked = ImportFactsCheck.model_validate_json(pipeline.client.sanitize_text(review.parsed.model_dump_json()))
            output = output.model_copy(update={'user_facts': checked.user_facts})
            trace['facts_check'] = pipeline._safe_trace(review.trace())
        texts = (["\n".join(part for part in (e.summary, e.details, (e.impression or "").strip()) if part)
                  for e in output.episodes] + [f.content for f in output.user_facts]
                 + [i.topic + "\n" + i.detail for i in output.haru_expressed])
        embedding_started = perf_counter()
        store.require_embedding_model()
        vectors = for_step(pipeline.client, 'memory', 'memory').embed(texts, pipeline.config.models.embedding, role="document")
        if len(vectors) != len(texts) or any(not v or not all(math.isfinite(n) for n in v) for v in vectors):
            raise ValueError("invalid embeddings")
        trace["embedding"] = {"model": pipeline.config.models.embedding, "count": len(texts),
                              "latency_ms": round((perf_counter() - embedding_started) * 1000, 2)}
        trace['knowing_revision'] = knowing_setting['revision']
        if followups:
            trace['followups_pending'] = True
        ids = store.save_memories(job, pipeline.config.character.id, output, vectors, turns, trace)
    except Exception as error:
        trace = pipeline._safe_trace(getattr(error, "trace", None) or trace)
        trace["error"] = "Episodizer に失敗しました。会話を保持し、次回 maintenance で再試行します。"
        trace.setdefault("latency_ms", round((perf_counter() - started) * 1000, 2))
        with store.connect() as connection:
            connection.execute("UPDATE memory_jobs SET status='failed', trace_json=? WHERE id=?", (dump_trace(trace), job["id"]))
        return
    if not followups:
        return ids
    finish_memory_followups(pipeline, job)


def finish_memory_followups(pipeline, job):
    store, cid = pipeline.store, pipeline.config.character.id
    trigger_ref = f"memory_job:{job['id']}"
    retroactive = False
    with store.connect() as db:
        trace = json.loads(db.execute('SELECT trace_json FROM memory_jobs WHERE id=?', (job['id'],)).fetchone()[0])
        if not trace.get('followups_pending'):
            return
        span = db.execute('SELECT COALESCE(t.assistant_at,t.created_at,c.last_activity_at) AS ended_at '
            'FROM conversations c LEFT JOIN turns t ON t.id=? WHERE c.id=?',
            (job['last_turn'], job['conversation_id'])).fetchone()
        ended_at = span['ended_at'] if span else None
        if ended_at:
            delay_limit = max(timedelta(hours=2), timedelta(minutes=store.memory_settings.gap_minutes * 3))
            retroactive = clock.now() - clock.parse(ended_at) >= delay_limit or bool(db.execute("""
                SELECT EXISTS (
                    SELECT 1 FROM turns t JOIN sessions s ON s.id=t.session_id
                    WHERE s.character_id=:cid AND t.conversation_id!=:conversation_id AND t.status='completed'
                      AND julianday(COALESCE(t.assistant_at,t.created_at))>julianday(:ended_at)
                ) OR EXISTS (
                    SELECT 1 FROM inner_states
                    WHERE character_id=:cid AND origin='llm' AND trigger_ref!=:trigger_ref
                      AND julianday(created_at)>julianday(:ended_at)
                )
            """, {'cid': cid, 'conversation_id': job['conversation_id'], 'ended_at': ended_at,
                  'trigger_ref': trigger_ref}).fetchone()[0])
        ids = [row[0] for row in db.execute('SELECT e.id FROM memory_episodes e WHERE e.job_id=? '
            "AND NOT EXISTS (SELECT 1 FROM episode_link_runs r WHERE r.source_episode=e.id AND r.status='completed')",
            (job['id'],))]
    output = EpisodizerOutput.model_validate(trace['response']['parsed'])
    from cbs.inner import update_inner
    event = {'kind': 'conversation', 'conversation_id': job['conversation_id'],
             'summary': output.model_dump(mode='json', exclude={'episodes': {'__all__': {'impression'}}})}
    if ended_at:
        event['ended_at'] = clock.stamp(ended_at)
    update_inner(pipeline, trigger_ref, event, retroactive=retroactive)
    for episode_id in ids or []:
        link_episode(pipeline, episode_id)
    catch_up_diaries(pipeline, job)
    with store.connect() as db:
        db.execute("UPDATE memory_jobs SET trace_json=trace_pack(json_set(trace_text(trace_json),'$.followups_pending',0)) WHERE id=?", (job['id'],))


def catch_up_diaries(pipeline, job):
    """Today's pass skips a day whose conversation was still open; write it once that conversation is saved."""
    store, cid = pipeline.store, pipeline.config.character.id
    today = clock.today().isoformat()
    with store.connect() as db:
        # Before today's pass the pass itself will write the day; never race it.
        if not db.execute("SELECT 1 FROM memory_maintenance WHERE character_id=? AND local_day=? AND status IN ('completed','failed')",
                          (cid, today)).fetchone():
            return None
        span = db.execute('SELECT started_at,last_activity_at FROM conversations WHERE id=?', (job['conversation_id'],)).fetchone()
    if not span:
        return None
    first, last = clock.parse(span['started_at']).date(), clock.parse(span['last_activity_at']).date()
    days = {(first + timedelta(days=i)).isoformat() for i in range((last - first).days + 1)}
    days = {d for d in days if d < today}
    if not days:
        return None
    from cbs.note import fill_diaries
    return fill_diaries(pipeline, only_days=days)


def link_episode(pipeline, episode_id):
    store, trace = pipeline.store, {}
    try:
        episodes = store.list_memory_episodes(pipeline.config.character.id)
        new = next(e for e in episodes if e["id"] == episode_id)
        store.require_embedding_model()
        older = [e for e in episodes if e["id"] < episode_id and e.get("embedding")]
        if not older:
            store.save_episode_links(episode_id, [], "completed", {})
            return
        # The new episode searches older documents. Keep its saved document
        # vector unchanged; asymmetric local models need a query encoding here.
        vector = for_step(pipeline.client, 'memory', 'memory').embed([new["summary"] + "\n" + new["details"]],
                                       pipeline.config.models.embedding, role="query")[0]
        neighbours = sorted(older,
                            key=lambda e: (-cosine(vector, unpack_vector(e["embedding"])), e["id"]))[:5]
        context = {"new_episode": timed_memory(new, include_impression=False),
                   "neighbours": [timed_memory(e, include_impression=False) for e in neighbours]}
        messages = [{"role": "user", "content": json.dumps(context, ensure_ascii=False)}]
        trace = {"request": {"model": pipeline.config.models.judge, "messages": messages,
                             "system": (read_prompt("episode_linker") + character_prefix(pipeline.character, actor=True, store=pipeline.store)), "schema": EpisodeLinks.model_json_schema()}}
        result = for_step(pipeline.client, 'memory', 'memory').generate_json(pipeline.config.models.judge, (read_prompt("episode_linker") + character_prefix(pipeline.character, actor=True, store=pipeline.store)), messages, EpisodeLinks)
        trace = pipeline._safe_trace(result.trace())
        output = EpisodeLinks.model_validate_json(pipeline.client.sanitize_text(result.parsed.model_dump_json()))
        allowed = {e["id"] for e in neighbours}
        links = {link.target_episode: link for link in output.links if link.target_episode in allowed}
        trace["warnings"] = ["unknown neighbour dropped"] if any(l.target_episode not in allowed for l in output.links) else []
        store.save_episode_links(episode_id, links.values(), "completed", trace)
    except Exception as error:
        trace = pipeline._safe_trace(getattr(error, "trace", None) or trace)
        trace["error"] = "リンク判定に失敗しました。エピソードと会話は保持します。"
        store.save_episode_links(episode_id, [], "failed", trace)


def digest_candidates(episodes, settings):
    return [e for e in episodes if e["status"] == "active" and not e["pinned"]
            and (clock.now() - clock.parse(e["created_at"])).total_seconds() >= settings.digest_age_days * 86400
            and strength(e) < settings.digest_strength_threshold]


def daily_maintenance(pipeline):
    try:
        return _daily_maintenance(pipeline)
    finally:
        # Scheduling only: never add disk/crypto work to the serialized DB queue.
        worker = getattr(pipeline.store, 'backup_worker', None)
        if worker is not None and not worker.closed and not pipeline.store.upkeep_stop.is_set():
            worker.request_due()


def _daily_maintenance(pipeline):
    """Serialized after pending Episodizers. One attempt per local calendar day."""
    store, character_id = pipeline.store, pipeline.config.character.id
    from cbs.days import initialize_birthday
    initialize_birthday(pipeline)
    today = clock.today().isoformat()
    legacy_trace, legacy_status = None, None
    with store.connect() as connection:
        if not connection.execute("INSERT OR IGNORE INTO memory_maintenance (character_id, local_day, status) VALUES (?, ?, 'running')",
                                  (character_id, today)).rowcount:
            previous = connection.execute('SELECT * FROM memory_maintenance WHERE character_id=? AND local_day=?',
                                          (character_id, today)).fetchone()
            # A shutdown may have left the daily pass running. Replay unfinished
            # work (the individual notes/digests have durable idempotency keys).
            legacy_trace = json.loads(previous['trace_json']) if previous['status'] != 'running' else None
            if legacy_trace is not None and all(key in legacy_trace for key in ('now_summary', 'storage', 'knowing', 'diaries', 'forming_notes', 'ex2', 'rp1_shares')):
                return
            # M5 may already have maintained this day. Add the new M6 work once,
            # without repeating its monthly digest attempt.
            legacy_status = previous['status']
            connection.execute("UPDATE memory_maintenance SET status='running' WHERE character_id=? AND local_day=?", (character_id, today))
    trace, failed = legacy_trace if legacy_trace is not None else {"months": []}, legacy_status == 'failed'
    if 'rp1_shares' not in trace:
        try:
            from cbs.sharing import consolidate_shares
            with store.connect() as connection:
                done = connection.execute("SELECT 1 FROM memory_maintenance WHERE character_id=? AND local_day<=? "
                    "AND json_extract(trace_text(trace_json),'$.rp1_shares.completed')=1 LIMIT 1", (character_id, today)).fetchone()
            trace['rp1_shares'] = {'completed': True, 'already_completed': bool(done),
                                   'reviews': [] if done else consolidate_shares(pipeline)}
        except Exception:
            failed = True
            trace['rp1_shares'] = {'error': '話したいことの整理に失敗しました。翌日の手入れで再試行します。'}
    from cbs.note import fill_past_notes, fill_activity_notes, fill_diaries, fill_forming_notes
    fill_past_notes(pipeline)
    fill_activity_notes(pipeline)
    trace['diaries'] = fill_diaries(pipeline)
    failed |= any(d['status']=='failed' for d in trace['diaries'])
    trace['forming_notes'] = fill_forming_notes(pipeline)
    trace['ex2'] = True
    failed |= any(n['status']=='failed' for n in trace['forming_notes'])
    pruned = prune_reply_embeddings(pipeline)
    trace['storage'] = store.trim_traces(pipeline.config.storage.full_trace_days, vacuum=False)
    trace['storage']['reply_embeddings_pruned'] = pruned
    needs_vacuum = trace['storage']['bytes_removed'] or pruned['pruned']
    if not needs_vacuum and legacy_status == 'running':
        # A prior pass can stop after committing deletions and before VACUUM.
        with store.connect() as db:
            needs_vacuum = db.execute('PRAGMA freelist_count').fetchone()[0]
    if needs_vacuum:
        store.vacuum_storage()
    from cbs.knowing import rebuild
    trace['knowing'] = rebuild(pipeline)
    try:
        store.fade_interests(character_id, pipeline.config.memory.interest_fade_days)
        interests = store.list_interests(character_id)
        missing = [i for i in interests if not i['embedding']]
        if missing:
            store.require_embedding_model()
            vectors = for_step(pipeline.client, 'memory', 'memory').embed([i['topic'] + '\n' + i['detail'] for i in missing], pipeline.config.models.embedding, role="document")
            if len(vectors) != len(missing) or any(not v or not all(math.isfinite(n) for n in v) for v in vectors):
                raise ValueError('invalid interest embeddings')
            with store.connect() as connection:
                store.check_embedding_model(connection, writing=True)
                for item, vector in zip(missing, vectors):
                    connection.execute('UPDATE interests SET embedding=? WHERE id=?', (pack_vector(vector), item['id']))
        # Fading interests must not return to the foreground through the summary.
        current = [interest_prompt_view(i, include_time=True) for i in bounded_interests(interests)]
        messages = [{'role': 'user', 'content': json.dumps({'interests': current}, ensure_ascii=False)}]
        from cbs.display_text import display_call
        result = display_call(lambda: for_step(pipeline.client, 'memory', 'memory').generate_json(pipeline.config.models.steward, (read_prompt('now_summary') + character_prefix(pipeline.character, actor=True, store=pipeline.store)), messages, NowSummary), lambda r: [r.parsed.summary])
        trace['now_summary'] = pipeline._safe_trace(result.trace())
        summary = pipeline.client.sanitize_text(result.parsed.summary)
        with store.connect() as connection:
            last_change = connection.execute('SELECT MAX(c.id) FROM interest_changes c JOIN interests i ON i.id=c.interest_id WHERE i.character_id=?', (character_id,)).fetchone()[0] or 0
            connection.execute('INSERT INTO now_summaries VALUES (?, ?, ?, ?) ON CONFLICT(character_id) DO UPDATE SET summary=excluded.summary, local_day=excluded.local_day, source_change=excluded.source_change',
                               (character_id, summary, today, last_change))
    except Exception as error:
        failed = True
        trace['now_summary'] = {**(error.metadata() if hasattr(error, 'metadata') else {}), 'error': '今の要約に失敗しました。前の要約を保持し、翌日の手入れで再試行します。'}
    episodes = store.list_memory_episodes(character_id)
    candidates = digest_candidates(episodes, pipeline.config.memory)
    months = [] if legacy_trace is not None else sorted({clock.parse(e["started_at"]).strftime("%Y-%m") for e in candidates})
    existing = {d["month"]: d for d in store.list_monthly_digests(character_id)}
    for month in months:
        item = {"month": month}
        try:
            ids = {e["id"] for e in candidates if clock.parse(e["started_at"]).strftime("%Y-%m") == month}
            ids.update(existing.get(month, {}).get("episode_ids", []))
            originals = [e for e in episodes if e["id"] in ids]
            context = {"month": month, "episodes": [timed_memory(e) for e in originals],
                       "user_facts": [timed_memory(f) for f in store.list_user_facts(character_id) if f["source_episode"] in ids]}
            messages = [{"role": "user", "content": json.dumps(context, ensure_ascii=False)}]
            item["request"] = {"model": pipeline.config.models.steward, "system": (read_prompt("monthly_digest") + character_prefix(pipeline.character, actor=True, store=pipeline.store)),
                               "messages": messages, "schema": MonthlyDigest.model_json_schema()}
            result = for_step(pipeline.client, 'memory', 'memory').generate_json(pipeline.config.models.steward, (read_prompt("monthly_digest") + character_prefix(pipeline.character, actor=True, store=pipeline.store)), messages, MonthlyDigest)
            item.update(pipeline._safe_trace(result.trace()))
            output = MonthlyDigest.model_validate_json(pipeline.client.sanitize_text(result.parsed.model_dump_json()))
            store.require_embedding_model()
            vectors = for_step(pipeline.client, 'memory', 'memory').embed([output.summary + "\n" + output.details], pipeline.config.models.embedding, role="document")
            if len(vectors) != 1 or not vectors[0] or not all(math.isfinite(v) for v in vectors[0]):
                raise ValueError("invalid digest embedding")
            store.save_monthly_digest(character_id, month, output, vectors[0], sorted(ids))
            item["archived_episode_ids"] = sorted(ids)
        except Exception as error:
            failed = True
            item.update(pipeline._safe_trace(getattr(error, "trace", None) or {}))
            item["error"] = "月の要約に失敗しました。元のエピソードは保持し、次の日の手入れで再試行します。"
        trace["months"].append(item)
    with store.connect() as connection:
        connection.execute("UPDATE memory_maintenance SET status=?, trace_json=? WHERE character_id=? AND local_day=?",
                           ("failed" if failed else "completed", dump_trace(pipeline._safe_trace(trace)), character_id, today))


def inspector_memory(store, character_id):
    return {"episodes": [{**timed_memory(m), "strength": strength(m)} for m in store.list_memory_episodes(character_id)],
            "user_facts": [{**timed_memory(m), "strength": strength(m)} for m in store.list_user_facts(character_id)],
            "links": store.list_episode_links(character_id),
            "digests": [{**timed_memory(m), "strength": strength(m)} for m in store.list_monthly_digests(character_id)],
            "conversations": store.list_conversations()}
