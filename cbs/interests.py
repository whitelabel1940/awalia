"""Current-self persistence and time rules. Topic identity is decided by the LLM."""
from cbs.storage import pack_vector, unpack_vector
import json
import math
from datetime import date, timedelta
from itertools import pairwise

from cbs import clock

SCHEMA = """
CREATE TABLE IF NOT EXISTS reply_embeddings (cache_key TEXT PRIMARY KEY, embedding BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS interests (
 id INTEGER PRIMARY KEY, character_id TEXT NOT NULL, topic TEXT NOT NULL,
 kind TEXT NOT NULL, detail TEXT NOT NULL, origin TEXT NOT NULL,
 status TEXT NOT NULL, salience REAL NOT NULL DEFAULT 0.5,
 importance REAL NOT NULL DEFAULT 0.5, mention_count INTEGER NOT NULL DEFAULT 0,
 first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, embedding BLOB,
 revision INTEGER NOT NULL DEFAULT 0, author_key TEXT, migrated_canon INTEGER,
 UNIQUE(character_id, author_key), UNIQUE(migrated_canon)
);
CREATE TABLE IF NOT EXISTS interest_evidence (
 id INTEGER PRIMARY KEY, interest_id INTEGER NOT NULL REFERENCES interests(id),
 conversation_id INTEGER REFERENCES conversations(id), source_episode INTEGER REFERENCES memory_episodes(id),
 source_turn INTEGER REFERENCES turns(id), local_day TEXT NOT NULL, revision INTEGER NOT NULL,
 UNIQUE(interest_id, source_turn, revision)
);
CREATE TABLE IF NOT EXISTS interest_changes (
 id INTEGER PRIMARY KEY, interest_id INTEGER NOT NULL REFERENCES interests(id),
 operation TEXT NOT NULL, before_json TEXT, after_json TEXT NOT NULL,
 source_turn INTEGER REFERENCES turns(id), created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS now_summaries (
 character_id TEXT PRIMARY KEY, summary TEXT NOT NULL, local_day TEXT NOT NULL,
 source_change INTEGER NOT NULL DEFAULT 0
);
"""


def count_interest_waves(days, gap_days):
    dates = [date.fromisoformat(day) for day in sorted(set(days))]
    if not dates:
        return 0
    return 1 + sum((current - previous).days >= gap_days for previous, current in pairwise(dates))


def salience(item, current=None):
    base = item['importance'] + 0.3 * math.log1p(item['mention_count'])
    days = max(0, ((clock.parse(current) if current else clock.now()) - clock.parse(item['last_seen'])).total_seconds() / 86400)
    return base if item['origin'] == 'author' else base * 0.5 ** (days / 30)


def timed_interest(item, current=None):
    history = [{'operation': h['operation'], 'before': {k: v for k, v in (h['before'] or {}).items()
                if k in ('topic', 'kind', 'detail', 'status')},
                'after': {k: v for k, v in h['after'].items() if k in ('topic', 'kind', 'detail', 'status')},
                'created_at': h['created_at'], 'time': clock.stamp(h['created_at'], current)} for h in item.get('history', [])]
    return {**{k: v for k, v in item.items() if k in
               ('id', 'topic', 'kind', 'detail', 'origin', 'status', 'first_seen', 'last_seen', 'elaborate')},
            'ref': f"interest:{item['id']}", 'salience': salience(item, current),
            'history': history,
            'time': clock.stamp(item['first_seen'], current),
            'last_seen_time': clock.stamp(item['last_seen'], current)}


def interest_prompt_view(item, *, include_history=False, include_time=False, extra=None):
    view = {key: item[key] for key in ('id', 'kind', 'origin', 'status', 'elaborate', 'mention_count') if key in item}
    for key, limit in (('topic', 120), ('detail', 300)):
        if item.get(key) is not None:
            view[key] = item[key][:limit]
    if item.get('salience') is not None:
        view['salience'] = round(item['salience'], 3)
    if include_time:
        for key, source in (('time', 'first_seen'), ('last_seen_time', 'last_seen')):
            if item.get(key):
                view[key] = item[key]
            elif item.get(source):
                view[key] = clock.stamp(item[source])
    if include_history:
        history = []
        for entry in (item.get('history') or [])[-2:]:
            change = {'operation': entry['operation']}
            for side in ('before', 'after'):
                snapshot = entry.get(side) or {}
                change[side] = {key: snapshot[key][:120] for key in ('topic', 'detail') if snapshot.get(key) is not None}
            history.append(change)
        view['history'] = history
    if extra:
        # Only the activity coverage counters are supplemental prompt fields.
        view.update((key, extra[key]) for key in ('handled_last_7_days', 'days_since_last_handled') if key in extra)
    return view


def bounded_interests(interests, *, limit=40, recent_days=14, query_vector=None, include_fading=False):
    """Always retain established interests; fill the remaining budget by recency, authorship, and relevance."""
    current = clock.now()
    since = current - timedelta(days=recent_days)
    established, recent, author, remaining = [], [], [], []
    for item in interests:
        if not include_fading and item.get('status') == 'fading':
            continue
        last_seen = item.get('last_seen') or (item.get('last_seen_time') or {}).get('iso')
        if item.get('status') == 'established':
            established.append(item)
        elif last_seen and since <= clock.parse(last_seen) <= current:
            recent.append(item)
        elif item.get('origin') == 'author':
            author.append(item)
        else:
            remaining.append(item)

    def by_salience(item):
        return (-item.get('salience', 0), item['id'])

    if query_vector is not None:
        from cbs.memory import cosine

        def rank_key(item):
            vector = item.get('embedding')
            score = cosine(query_vector, unpack_vector(vector)) if vector else 0
            return (-score, *by_salience(item))
    else:
        rank_key = by_salience

    selected = sorted(established, key=by_salience)
    for bucket in (recent, author, remaining):
        slots = limit - len(selected)
        if slots <= 0:
            break
        selected.extend(sorted(bucket, key=rank_key)[:slots])
    return selected


class InterestStore:
    def _interest_change(self, db, item_id, operation, before, source_turn=None, when=None):
        after = dict(db.execute('SELECT * FROM interests WHERE id=?', (item_id,)).fetchone())
        # Vectors are storage, not change-log content.
        before = {k: v for k, v in before.items() if k != 'embedding'} if before else None
        after.pop('embedding', None)
        db.execute('INSERT INTO interest_changes (interest_id, operation, before_json, after_json, source_turn, created_at) VALUES (?, ?, ?, ?, ?, ?)',
                   (item_id, operation, json.dumps(before, ensure_ascii=False) if before else None,
                    json.dumps(after, ensure_ascii=False), source_turn, when or clock.iso()))

    def initialize_interests(self, character):
        cid = character.model.character_id
        items = character.interests or [{'topic': topic, 'detail': topic, 'kind': 'like',
                 'elaborate': character.expression.elaborate_default} for topic in character.expression.preferences]
        with self.connect() as db:
            for item in items:
                when = character.bootstrap_meta.get('created_at', clock.iso())
                row = db.execute("INSERT OR IGNORE INTO interests (character_id, topic, kind, detail, origin, status, first_seen, last_seen, author_key, elaborate) VALUES (?, ?, ?, ?, 'author', 'established', ?, ?, ?, ?)",
                                 (cid, item['topic'], item['kind'], item['detail'], when, when, item['topic'], item.get('elaborate', 'may_elaborate')))
                if row.rowcount:
                    self._interest_change(db, row.lastrowid, 'author', None)

    def migrate_preferences(self, db):
        for fact in db.execute("SELECT * FROM canon_facts WHERE kind='preference' ORDER BY id").fetchall():
            row = db.execute("INSERT OR IGNORE INTO interests (character_id, topic, kind, detail, origin, status, first_seen, last_seen, migrated_canon) VALUES (?, ?, 'opinion', ?, 'conversation', 'tentative', ?, ?, ?)",
                             (fact['character_id'], fact['content'], fact['content'], fact['created_at'], fact['created_at'], fact['id']))
            if row.rowcount:
                if fact['source_turn']:
                    turn = db.execute('SELECT * FROM turns WHERE id=?', (fact['source_turn'],)).fetchone()
                    db.execute('INSERT INTO interest_evidence (interest_id, conversation_id, source_turn, local_day, revision) VALUES (?, ?, ?, ?, 0)',
                               (row.lastrowid, turn['conversation_id'], turn['id'], clock.local_date(turn['assistant_at'] or turn['created_at']).isoformat()))
                    db.execute('UPDATE interests SET mention_count=1 WHERE id=?', (row.lastrowid,))
                self._interest_change(db, row.lastrowid, 'migration', None, fact['source_turn'], fact['created_at'])
            db.execute('DELETE FROM canon_facts WHERE id=?', (fact['id'],))

    def list_interests(self, character_id):
        gap_days = getattr(self, 'interest_rules', {}).get('wave_gap_days', 5)
        with self.connect() as db:
            result = [dict(r) for r in db.execute('SELECT * FROM interests WHERE character_id=? ORDER BY id', (character_id,))]
            for item in result:
                item['evidence'] = [dict(r) for r in db.execute('SELECT * FROM interest_evidence WHERE interest_id=? ORDER BY id', (item['id'],))]
                # Progress toward "established" for the current revision.
                days = sorted({e['local_day'] for e in item['evidence'] if e['revision'] == item['revision']})
                item['progress'] = {
                    'days': len(days),
                    'span_days': (date.fromisoformat(days[-1]) - date.fromisoformat(days[0])).days if days else 0,
                    'waves': count_interest_waves(days, gap_days),
                }
                item['history'] = [{'operation': r['operation'], 'before': json.loads(r['before_json']) if r['before_json'] else None,
                                    'after': json.loads(r['after_json']), 'created_at': r['created_at']}
                                   for r in db.execute("SELECT * FROM interest_changes WHERE interest_id=? AND operation IN ('change', 'weaken', 'fade') ORDER BY id", (item['id'],))]
            return result

    def list_interest_changes(self, character_id):
        with self.connect() as db:
            return [{**dict(r), 'before': json.loads(r['before_json']) if r['before_json'] else None,
                     'after': json.loads(r['after_json'])} for r in db.execute(
                         'SELECT c.* FROM interest_changes c JOIN interests i ON i.id=c.interest_id WHERE i.character_id=? ORDER BY c.id', (character_id,))]

    def now_summary(self, character_id):
        with self.connect() as db:
            row = db.execute('SELECT * FROM now_summaries WHERE character_id=?', (character_id,)).fetchone()
            # Shown until the next daily summary even if an interest changes meanwhile:
            # a person's interests do not shift so fast within a day (user decision 2026-11-05).
            return dict(row) if row else None

    def apply_interests(self, db, character_id, proposals, vectors, turns, episode_ids, conversation_id, warnings, activity_id=None):
        if proposals:
            self.check_embedding_model(db, writing=True)
        rules = getattr(self, 'interest_rules', {'wave_gap_days': 5, 'min_waves': 3, 'min_span_days': 14})
        by_id = {t['id']: t for t in turns}
        changed = []
        for proposal, vector in zip(proposals, vectors):
            evidence = [by_id[t] for t in dict.fromkeys(proposal.evidence_turns) if t in by_id and by_id[t]['assistant_text']]
            if not evidence or proposal.source_episode >= len(episode_ids):
                warnings.append('interest requires valid evidence turns/source episode')
                continue
            when = max(t.get('assistant_at') or t['created_at'] for t in evidence)
            old = db.execute('SELECT * FROM interests WHERE id=? AND character_id=?', (proposal.interest_id, character_id)).fetchone()
            if proposal.operation != 'new' and not old:
                warnings.append(f'unknown interest: {proposal.interest_id}')
                continue
            if proposal.operation == 'new':
                if proposal.interest_id is not None:
                    warnings.append('new interest must have null interest_id')
                    continue
                row = db.execute("INSERT INTO interests (character_id, topic, kind, detail, origin, status, importance, first_seen, last_seen, embedding) VALUES (?, ?, ?, ?, ?, 'tentative', ?, ?, ?, ?)",
                                 (character_id, proposal.topic, proposal.kind, proposal.detail, 'activity' if activity_id else 'conversation', proposal.importance,
                                  min(t.get('assistant_at') or t['created_at'] for t in evidence), when, pack_vector(vector)))
                item_id, revision = row.lastrowid, 0
            else:
                old = dict(old)
                item_id, revision = old['id'], old['revision']
                if clock.parse(when) < clock.parse(old['last_seen']) and proposal.operation in ('change', 'weaken'):
                    # A historical statement is retained in its episode; it
                    # cannot replace a more recent position.
                    warnings.append('historical interest change retained in episode')
                    continue
                if old['origin'] == 'author' and proposal.operation in ('change', 'weaken'):
                    warnings.append('author interest protected')
                    continue
                if proposal.operation == 'change':
                    revision += 1
                    db.execute("UPDATE interests SET topic=?, kind=?, detail=?, importance=?, embedding=?, revision=?, status='tentative' WHERE id=?",
                               (proposal.topic, proposal.kind, proposal.detail, proposal.importance, pack_vector(vector), revision, item_id))
                elif proposal.operation == 'weaken':
                    db.execute("UPDATE interests SET topic=?, kind=?, detail=?, embedding=?, importance=importance*0.5, status='fading' WHERE id=?",
                               (proposal.topic, proposal.kind, proposal.detail, pack_vector(vector), item_id))
            for turn in evidence:
                db.execute('INSERT OR IGNORE INTO interest_evidence (interest_id, conversation_id, source_episode, source_turn, local_day, revision, source_activity) VALUES (?, ?, ?, ?, ?, ?, ?)',
                           (item_id, conversation_id, episode_ids[proposal.source_episode], turn.get('source_turn', turn['id']), clock.local_date(turn.get('assistant_at') or turn['created_at']).isoformat(), revision, activity_id))
            local_days = [row[0] for row in db.execute(
                'SELECT DISTINCT local_day FROM interest_evidence WHERE interest_id=? AND revision=? ORDER BY local_day',
                (item_id, revision))]
            conversations = db.execute('SELECT COUNT(DISTINCT COALESCE(conversation_id, -source_activity)) FROM interest_evidence WHERE interest_id=? AND revision=?', (item_id, revision)).fetchone()[0]
            count = db.execute('SELECT COUNT(*) FROM (SELECT DISTINCT COALESCE(conversation_id, -source_activity), local_day FROM interest_evidence WHERE interest_id=?)', (item_id,)).fetchone()[0]
            span = (date.fromisoformat(local_days[-1]) - date.fromisoformat(local_days[0])).days if local_days else 0
            if 'min_waves' in rules or 'wave_gap_days' in rules:
                waves = count_interest_waves(local_days, rules.get('wave_gap_days', 5))
                meets_rule = waves >= rules.get('min_waves', 3) or (waves >= 2 and span >= rules.get('min_span_days', 14))
            else:
                # Compatibility for callers that pass the prior rule dictionary directly.
                meets_rule = len(local_days) >= rules['min_days'] and span >= rules.get('min_span_days', 7)
            status = 'established' if (old and old['origin'] == 'author') or (conversations >= 2 and meets_rule) else 'tentative'
            if proposal.operation == 'weaken':
                status = 'fading'
            first_seen = min(t.get('assistant_at') or t['created_at'] for t in evidence)
            db.execute('UPDATE interests SET first_seen=MIN(first_seen,?),last_seen=MAX(last_seen, ?), mention_count=?, status=? WHERE id=?', (first_seen,when,count,status,item_id))
            item = dict(db.execute('SELECT * FROM interests WHERE id=?', (item_id,)).fetchone())
            db.execute('UPDATE interests SET salience=? WHERE id=?', (salience(item, when), item_id))
            self._interest_change(db, item_id, proposal.operation, old, evidence[-1].get('source_turn', evidence[-1]['id']), when)
            changed.append(item_id)
        return changed

    def fade_interests(self, character_id, days):
        with self.connect() as db:
            for row in db.execute('SELECT * FROM interests WHERE character_id=?', (character_id,)).fetchall():
                item = dict(row)
                db.execute('UPDATE interests SET salience=? WHERE id=?', (salience(item), item['id']))
                if item['origin'] != 'author' and item['status'] != 'fading' and (clock.now() - clock.parse(item['last_seen'])).total_seconds() >= days * 86400:
                    db.execute("UPDATE interests SET status='fading' WHERE id=?", (item['id'],))
                    self._interest_change(db, item['id'], 'fade', item)
