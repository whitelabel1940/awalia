"""Partner tendencies, stored separately from the experiences that support them."""
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from cbs import clock
from cbs.llm.cost import for_step

AspectKind = Literal['belief', 'communication']
ASPECT_LIMITS = {'belief': 4, 'communication': 3}
ASPECT_FIELDS = {'belief': 'beliefs', 'communication': 'communication'}
CONTENT_LIMIT = 200
DRAFT_LIMIT = 140
DELETED_LIMIT = 10

ASPECTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS partner_aspects (
 id INTEGER PRIMARY KEY, character_id TEXT NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN ('belief','communication')),
 content TEXT NOT NULL, origin TEXT NOT NULL CHECK(origin IN ('author','conversation','draft','user')),
 status TEXT NOT NULL CHECK(status IN ('active','deleted')),
 evidence_json TEXT NOT NULL, source_turn INTEGER REFERENCES turns(id) ON DELETE SET NULL,
 author_key TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 UNIQUE(character_id, kind, author_key)
);
"""


class AspectDraftItem(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    content: str = Field(min_length=1, max_length=DRAFT_LIMIT)
    based_on: str = Field(min_length=1, max_length=DRAFT_LIMIT)


class AspectDraft(BaseModel):
    model_config = ConfigDict(extra='forbid')
    beliefs: list[AspectDraftItem] = Field(max_length=ASPECT_LIMITS['belief'])
    communication: list[AspectDraftItem] = Field(max_length=ASPECT_LIMITS['communication'])


def aspect_texts(aspects):
    return {field: [a['content'][:CONTENT_LIMIT] for a in aspects
                    if a['kind'] == kind and a.get('status', 'active') == 'active'][:ASPECT_LIMITS[kind]]
            for kind, field in ASPECT_FIELDS.items()}


class AspectStore:
    def initialize_aspects(self, character):
        seeds = {'belief': character.model.beliefs, 'communication': character.expression.communication}
        if not any(seeds.values()):
            return
        cid = character.model.character_id
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            for kind, contents in seeds.items():
                for content in dict.fromkeys(text.strip() for text in contents if text.strip()):
                    try:
                        self._add_aspect(db, cid, kind, content, origin='author', author_key=content)
                    except ValueError:
                        # Already imported (including edited/deleted seeds), or the section is full.
                        continue

    def list_aspects(self, character_id, *, include_deleted=False):
        with self.connect() as db:
            rows = db.execute('SELECT * FROM partner_aspects WHERE character_id=?' +
                              ('' if include_deleted else " AND status='active'") + ' ORDER BY id', (character_id,))
            return [{**dict(row), 'evidence': json.loads(row['evidence_json'])} for row in rows]

    def aspect_context(self, character_id):
        """Read active entries and the recent deletions together for LLM inputs."""
        with self.connect() as db:
            db.execute('BEGIN')
            active = [dict(row) for kind, limit in ASPECT_LIMITS.items() for row in db.execute(
                "SELECT kind, substr(content, 1, ?) AS content FROM partner_aspects "
                "WHERE character_id=? AND kind=? AND status='active' ORDER BY id LIMIT ?",
                (CONTENT_LIMIT, character_id, kind, limit))]
            deleted = [dict(row) for row in db.execute(
                "SELECT kind, substr(content, 1, ?) AS content FROM partner_aspects "
                "WHERE character_id=? AND status='deleted' ORDER BY julianday(updated_at) DESC, id DESC LIMIT ?",
                (CONTENT_LIMIT, character_id, DELETED_LIMIT))]
            deleted_count = db.execute("SELECT count(*) FROM partner_aspects WHERE character_id=? AND status='deleted'",
                                       (character_id,)).fetchone()[0]
        return active, deleted, deleted_count

    def _add_aspect(self, db, character_id, kind, content, *, origin, evidence=(), source_turn=None, author_key=None):
        content = content.strip()
        if kind not in ASPECT_LIMITS or not content:
            raise ValueError('項目の種類と内容を確認してください。')
        # Automatic additions also respect deletions and the original text of edited author seeds.
        matching = ('(content=? OR author_key=?)' if origin != 'user' else "content=? AND status='active'")
        values = (character_id, kind, content, content) if origin != 'user' else (character_id, kind, content)
        if db.execute('SELECT 1 FROM partner_aspects WHERE character_id=? AND kind=? AND ' + matching, values).fetchone():
            raise ValueError('同じ内容の項目がすでにあります。')
        count = db.execute("SELECT count(*) FROM partner_aspects WHERE character_id=? AND kind=? AND status='active'",
                           (character_id, kind)).fetchone()[0]
        if count >= ASPECT_LIMITS[kind]:
            raise ValueError(f'この欄に書けるのは {ASPECT_LIMITS[kind]} 件までです。')
        at = clock.iso()
        row = db.execute("INSERT INTO partner_aspects (character_id,kind,content,origin,status,evidence_json,"
                         "source_turn,author_key,created_at,updated_at) VALUES (?,?,?,?,'active',?,?,?,?,?)",
                         (character_id, kind, content, origin, json.dumps(list(evidence), ensure_ascii=False),
                          source_turn, author_key, at, at))
        return row.lastrowid

    def add_aspect(self, character_id, kind, content, *, origin='user', evidence=(), source_turn=None):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            return self._add_aspect(db, character_id, kind, content, origin=origin, evidence=evidence, source_turn=source_turn)

    def edit_aspect(self, character_id, aspect_id, content):
        content = content.strip()
        if not content:
            raise ValueError('項目の内容を入力してください。')
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("SELECT kind FROM partner_aspects WHERE character_id=? AND id=? AND status='active'",
                             (character_id, aspect_id)).fetchone()
            if row is None:
                return False
            if db.execute("SELECT 1 FROM partner_aspects WHERE character_id=? AND kind=? AND status='active' "
                          "AND id<>? AND content=?", (character_id, row['kind'], aspect_id, content)).fetchone():
                raise ValueError('同じ内容の項目がすでにあります。')
            db.execute('UPDATE partner_aspects SET content=?,updated_at=? WHERE id=?', (content, clock.iso(), aspect_id))
            return True

    def delete_aspect(self, character_id, aspect_id):
        with self.connect() as db:
            return bool(db.execute("UPDATE partner_aspects SET status='deleted',updated_at=? "
                                   "WHERE character_id=? AND id=? AND status='active'",
                                   (clock.iso(), character_id, aspect_id)).rowcount)

    def apply_draft_aspects(self, character_id, items):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            return [self._add_aspect(db, character_id, item['kind'], item['content'], origin='draft',
                                     evidence=[item['based_on']]) for item in items]


def _confirmed_domains(model):
    result = []
    for domain in model.domains:
        if domain.status not in ('supported', 'well_supported'):
            continue
        known = (domain.known or '')[:200]
        learned = [item['text'][:200] for item in reversed(getattr(domain, 'learned', None) or [])
                   if isinstance(item, dict) and item.get('text')][:3]
        if known or learned:
            result.append({'id': domain.id[:80], 'label': domain.label[:80], 'known': known, 'learned': learned})
    return result


def _draft_context(pipeline):
    store, character = pipeline.store, pipeline.character
    cid = character.model.character_id
    model = store.current_model(character)
    expression = character.expression
    active, deleted, _ = store.aspect_context(cid)
    with store.connect() as db:
        db.execute('BEGIN')
        episodes = [dict(row) for row in db.execute(
            "SELECT mode,substr(situation,1,150) AS situation,substr(reaction,1,150) AS reaction FROM episodes "
            "WHERE character_id=? ORDER BY (mode='enacted') DESC,julianday(created_at) DESC,id DESC LIMIT 20", (cid,))]
        interests = [dict(row) for row in db.execute(
            "SELECT substr(topic,1,150) AS topic,substr(detail,1,max(0,150-length(topic))) AS detail FROM interests "
            "WHERE character_id=? AND status='established' ORDER BY julianday(last_seen) DESC,id DESC LIMIT 15", (cid,))]
        reflections = [row[0] for row in db.execute(
            "SELECT substr(summary,1,200) FROM activities WHERE character_id=? AND status='completed' "
            "AND kind IN ('self_reflection','reflect') AND summary<>'' ORDER BY julianday(created_at) DESC,id DESC LIMIT 10", (cid,))]
    return {
        'summary': [text[:200] for text in model.summary[:10]],
        'signatures': [{'when': signature.when[:200], 'tends_to': signature.tends_to[:200]}
                       for signature in model.signatures[:12]],
        'domains': _confirmed_domains(model),
        'voice': {'register': expression.voice.speech_register[:200],
                  'habits': [text[:200] for text in expression.voice.habits[:5]],
                  'sample_lines': [text[:200] for text in expression.voice.sample_lines[:5]]},
        'demeanor': [text[:200] for text in expression.demeanor[:10]],
        'items': [item['content'][:200] for item in expression.items[:20] if isinstance(item.get('content'), str)],
        'episodes': episodes, 'interests': interests, 'reflections': reflections,
        'existing_active': active, 'deleted_contents': [item['content'] for item in deleted],
    }


def draft_aspects(pipeline):
    """Generate a preview. Only ordinary LLM usage accounting is persisted."""
    from cbs.runtime import read_prompt

    messages = [{'role': 'user', 'content': json.dumps(_draft_context(pipeline), ensure_ascii=False)}]
    result = for_step(pipeline.client, 'steward', 'other').generate_json(
        pipeline.config.models.steward, read_prompt('aspect_draft'), messages, AspectDraft)
    preview = {}
    for field, candidates in result.parsed.model_dump().items():
        safe = [{key: pipeline.client.sanitize_text(value).strip()[:DRAFT_LIMIT] for key, value in item.items()}
                for item in candidates]
        preview[field] = [item for item in safe if all(item.values())]
    return preview
