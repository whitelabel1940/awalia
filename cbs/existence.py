"""Versioned changes to the base character's existence and contact settings."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Literal

from pydantic import Field, TypeAdapter
import yaml

from cbs import clock
from cbs.bootstrap_schema import Strict
from cbs.character import Character, CharacterModel, Expression, load_character
from cbs.config import PersonaConfig
from cbs.llm.cost import for_step

EXISTENCE_SCHEMA = """
CREATE TABLE IF NOT EXISTS existence_versions (
 id INTEGER PRIMARY KEY, character_id TEXT NOT NULL,
 before_json TEXT NOT NULL, after_json TEXT NOT NULL, after_fingerprint TEXT NOT NULL,
 deactivated_canon_json TEXT NOT NULL DEFAULT '[]',
 source TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS existence_by_character ON existence_versions(character_id, id);
"""
FILES = ('world.yaml', 'expression.yaml', 'model.yaml', 'persona.yaml')
ITEM_LIMITS = {'items': 40, 'current_life': 20}
CONTACTS = Literal['A', 'B1', 'B2', 'C']
AI_QUESTIONS = Literal['immersive', 'playful', 'honest']
SummaryLine = Annotated[str, Field(max_length=400)]
CanonId = Annotated[int, Field(strict=True, gt=0, lt=2**63)]
YamlMapping = TypeAdapter(dict)


class ExistenceTarget(Strict):
    being: str = Field(min_length=1, max_length=200, pattern=r'\S')
    contact: CONTACTS
    ai_question: AI_QUESTIONS


class ExistenceText(Strict):
    form: str = Field(max_length=1000)
    daily_life: str = Field(max_length=1000)


class Revision(Strict):
    ref: str = Field(min_length=1, max_length=200)
    content: str = Field(min_length=1, max_length=1000, pattern=r'\S')


class CanonConflict(Strict):
    id: CanonId
    reason: str = Field(max_length=200)


class ExistenceProposal(Strict):
    contact_note: str = Field(max_length=1000)
    existence_form: str = Field(max_length=1000)
    existence_daily_life: str = Field(max_length=1000)
    summary: list[SummaryLine] = Field(max_length=10)
    revised_items: list[Revision] = Field(max_length=40)
    revised_current_life: list[Revision] = Field(max_length=20)
    conflicting_canon: list[CanonConflict] = Field(max_length=80)


class ExistenceVersion(Strict):
    version: int = Field(strict=True, ge=0)
    fingerprint: str = Field(pattern=r'^[0-9a-f]{64}$')


class ExistenceEdit(ExistenceTarget, ExistenceVersion):
    contact_note: str = Field(max_length=1000)
    existence: ExistenceText
    summary: list[SummaryLine] = Field(max_length=10)
    revised_items: list[Revision] = Field(default_factory=list, max_length=40)
    revised_current_life: list[Revision] = Field(default_factory=list, max_length=20)
    deactivate_canon_ids: list[CanonId] = Field(default_factory=list, max_length=80)


class ExistenceConflict(ValueError):
    pass


class ExistenceInputError(ValueError):
    pass


def _directory(pipeline):
    return Path(pipeline.characters_root) / pipeline.character.model.character_id


def _file_contents(directory):
    raw = {}
    for name in FILES:
        try:
            raw[name] = (directory / name).read_bytes()
        except FileNotFoundError:
            raw[name] = None
    return raw


def _fingerprint(raw):
    digest = sha256()
    for name in FILES:
        content = raw[name]
        digest.update(b'-' if content is None else b'+' + sha256(content).digest())
    return digest.hexdigest()


def _snapshot(raw):
    return {name: {'existed': content is not None,
                   'data': yaml.safe_load(content) if content is not None else None}
            for name, content in raw.items()}


def _sanitize(client, value):
    if isinstance(value, str):
        return client.sanitize_text(value)
    if isinstance(value, list):
        return [_sanitize(client, item) for item in value]
    if isinstance(value, dict):
        return {_sanitize(client, key): _sanitize(client, item) for key, item in value.items()}
    return value


def _snapshot_json(client, snapshot):
    return json.dumps(_sanitize(client, YamlMapping.dump_python(snapshot, mode='json')), ensure_ascii=False)


def _latest(db, cid):
    return db.execute('SELECT * FROM existence_versions WHERE character_id=? ORDER BY id DESC LIMIT 1',
                      (cid,)).fetchone()


def _world(snapshot):
    return (snapshot['world.yaml']['data'] if snapshot['world.yaml']['existed']
            else Character.model_fields['world'].get_default(call_default_factory=True))


def _persona(snapshot, config):
    return (snapshot['persona.yaml']['data'] if snapshot['persona.yaml']['existed']
            else config.persona.model_dump(exclude_none=True))


def _real_world(world):
    from cbs.autonomy import real_world_for
    return real_world_for(world)


def _view(pipeline):
    raw = _file_contents(_directory(pipeline))
    fingerprint = _fingerprint(raw)
    snapshot = _snapshot(raw)
    world = _world(snapshot)
    existence = snapshot['expression.yaml']['data']['existence']
    with pipeline.store.connect() as db:
        row = _latest(db, pipeline.character.model.character_id)
    return _sanitize(pipeline.client, {
        'being': world.get('being', ''),
        'contact': world.get('contact', 'B1'),
        'contact_note': world.get('contact_note', ''),
        'ai_question': _persona(snapshot, pipeline.config).get('ai_question', 'immersive'),
        'existence': {key: existence.get(key, '') for key in ('form', 'daily_life')},
        'summary': snapshot['model.yaml']['data']['summary'],
        'version': row['id'] if row else 0,
        'fingerprint': fingerprint,
        'updated_at': row['created_at'] if row else None,
        'source': row['source'] if row else None,
        'can_undo': bool(row and row['source'] == 'settings' and row['after_fingerprint'] == fingerprint),
        'real_world': _real_world(world),
    })


def current_existence(pipeline):
    with pipeline._lock:
        return _view(pipeline)


def _prompt_items(expression, key):
    return [{'ref': row['ref'], 'content': row['content'][:300],
             'elaborate': row.get('elaborate', expression.get('elaborate_default', 'may_elaborate'))}
            for row in expression.get(key, [])[:ITEM_LIMITS[key]]
            if isinstance(row.get('ref'), str) and 0 < len(row['ref']) <= 200
            and isinstance(row.get('content'), str)]


def _open_notes(values):
    remaining = 1000
    result = []
    for value in values[:20]:
        if not remaining:
            break
        result.append(value[:remaining])
        remaining -= len(result[-1])
    return result


def preview_existence_update(pipeline, target):
    from cbs.runtime import read_prompt

    target = ExistenceTarget.model_validate(_sanitize(pipeline.client, target.model_dump()))
    with pipeline._lock:
        snapshot = _snapshot(_file_contents(_directory(pipeline)))
        with pipeline.store.connect() as db:
            canon = db.execute(
                "SELECT id, kind, provenance, content FROM canon_facts WHERE character_id=? AND status='current' "
                "ORDER BY CASE WHEN provenance IN ('daily_life_foundation','daily_life') THEN 0 ELSE 1 END, "
                "julianday(created_at) DESC, id DESC LIMIT 80",
                (pipeline.character.model.character_id,)).fetchall()
    world = _world(snapshot)
    expression = snapshot['expression.yaml']['data']
    existence = expression['existence']
    notes = world.get('notes') or {}
    context = {
        'target': target.model_dump(),
        'world': {**{key: (world.get(key) or '')[:200] for key in ('era', 'region', 'reality', 'being', 'contact')},
                  'contact_note': (world.get('contact_note') or '')[:1000],
                  'notes': {key: notes[key][:1000] for key in ('naming', 'daily_life', 'money', 'calendar')
                            if isinstance(notes.get(key), str)}},
        'existence': {**{key: (existence.get(key) or '')[:1000] for key in ('form', 'daily_life')},
                      'open': _open_notes(existence.get('open') or [])},
        'summary': [line[:400] for line in snapshot['model.yaml']['data']['summary'][:10]],
        **{key: _prompt_items(expression, key) for key in ITEM_LIMITS},
        'canon_facts': [{**dict(row), 'kind': row['kind'][:200], 'provenance': row['provenance'][:200],
                         'content': row['content'][:200]} for row in canon],
    }
    context = _sanitize(pipeline.client, context)
    result = for_step(pipeline.client, 'steward', 'other').generate_json(
        pipeline.config.models.steward, read_prompt('existence_update'),
        [{'role': 'user', 'content': json.dumps(context, ensure_ascii=False)}], ExistenceProposal).parsed
    result = _sanitize(pipeline.client, result.model_dump())
    canon_by_id = {row['id']: dict(row) for row in canon}
    conflicts = {row['id']: row['reason'] for row in result['conflicting_canon'] if row['id'] in canon_by_id}
    preview = {
        'contact_note': result['contact_note'],
        'existence': {'form': result['existence_form'], 'daily_life': result['existence_daily_life']},
        'summary': result['summary'],
        'conflicting_canon': [{key: canon_by_id[cid][key] for key in ('id', 'content', 'provenance')}
                              | {'reason': reason} for cid, reason in conflicts.items()],
        'real_world_before': _real_world(world),
        'real_world_after': _real_world({**world, 'contact': target.contact}),
    }
    for key in ITEM_LIMITS:
        shown = {item['ref'] for item in context[key]}
        original = {item['ref']: item['content'] for item in expression.get(key, []) if item.get('ref') in shown}
        revisions = {item['ref']: item['content'] for item in result[f'revised_{key}'] if item['ref'] in original}
        preview[f'revised_{key}'] = [{'ref': ref, 'before': original[ref], 'after': content}
                                     for ref, content in revisions.items() if content != original[ref]]
    return _sanitize(pipeline.client, preview)


def _edited_snapshot(before, config, edit):
    after = deepcopy(before)
    world = {**_world(after), 'being': edit.being, 'contact': edit.contact, 'contact_note': edit.contact_note}
    after['world.yaml'] = {'existed': True, 'data': world}
    after['persona.yaml'] = {'existed': True, 'data': {**_persona(after, config), 'ai_question': edit.ai_question}}
    after['model.yaml']['data']['summary'] = edit.summary
    expression = after['expression.yaml']['data']
    expression['existence'].update(edit.existence.model_dump())
    for key in ITEM_LIMITS:
        revisions = getattr(edit, f'revised_{key}')
        items = {row.get('ref'): row for row in expression.get(key, [])}
        refs = {r.ref for r in revisions}
        if refs - items.keys() or len(refs) != len(revisions):
            raise ExistenceInputError('書き換える項目を確認してください。')
        for revision in revisions:
            items[revision.ref]['content'] = revision.content
    return after


def _new_file_contents(snapshot, cid):
    model = CharacterModel.model_validate(snapshot['model.yaml']['data'])
    if model.character_id != cid:
        raise ExistenceInputError('パートナーの設定ファイルを確認してください。')
    Expression.model_validate(snapshot['expression.yaml']['data'])
    if snapshot['persona.yaml']['existed']:
        PersonaConfig.model_validate(snapshot['persona.yaml']['data'])
    YamlMapping.validate_python(_world(snapshot), strict=True)
    return {name: yaml.safe_dump(part['data'], allow_unicode=True, sort_keys=False).encode('utf-8')
            if part['existed'] else None for name, part in snapshot.items()}


def _stage(directory, prefix, raw):
    paths = {name: directory / f'{prefix}-{name}.tmp' for name in FILES}
    for name, content in raw.items():
        if content is not None:
            paths[name].write_bytes(content)
    return paths


def _replace(path, staged, content):
    if content is None:
        path.unlink(missing_ok=True)
    else:
        staged.replace(path)


def _locked_version(row, expected, fingerprint, undo):
    if expected.version != (row['id'] if row else 0) or expected.fingerprint != fingerprint:
        raise ExistenceConflict('設定が更新されました。読み直してからやり直してください。')
    if undo and (not row or row['source'] != 'settings' or row['after_fingerprint'] != fingerprint):
        raise ExistenceConflict('今の設定から戻せる版がありません。')


def _change_canon(db, cid, ids, undo):
    old, new = ('superseded', 'current') if undo else ('current', 'superseded')
    changed = []
    for fact_id in dict.fromkeys(ids):
        result = db.execute('UPDATE canon_facts SET status=? WHERE id=? AND character_id=? AND status=?',
                            (new, fact_id, cid, old))
        if result.rowcount:
            changed.append(fact_id)
        elif not undo:
            raise ExistenceInputError('以後使わない記録を確認してください。')
    return [] if undo else changed


def save_existence(pipeline, expected, *, undo=False):
    if not undo:
        expected = ExistenceEdit.model_validate(_sanitize(pipeline.client, expected.model_dump()))
    with pipeline._lock:
        pipeline.wait_for_steward()
        directory = _directory(pipeline)
        cid = pipeline.character.model.character_id
        raw_before = _file_contents(directory)
        fingerprint = _fingerprint(raw_before)
        with pipeline.store.connect() as db:
            row = _latest(db, cid)
        _locked_version(row, expected, fingerprint, undo)
        before = _snapshot(raw_before)
        after = json.loads(row['before_json']) if undo else _edited_snapshot(before, pipeline.config, expected)
        touch_situation = (undo or any(_world(before).get(key) != _world(after).get(key)
                                       for key in ('being', 'contact', 'contact_note'))
                           or before['expression.yaml']['data']['existence'] != after['expression.yaml']['data']['existence'])
        raw_after = _new_file_contents(after, cid)
        for name in FILES:
            if before[name] == after[name]:
                raw_after[name] = raw_before[name]
        before_json, after_json = (_snapshot_json(pipeline.client, snap) for snap in (before, after))
        with TemporaryDirectory(prefix='.existence-', suffix='.tmp', dir=directory, ignore_cleanup_errors=True) as temporary:
            staged = _stage(Path(temporary), 'after', raw_after)
            rollback = _stage(Path(temporary), 'before', raw_before)
            with pipeline.store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                row = _latest(db, cid)
                _locked_version(row, expected, _fingerprint(_file_contents(directory)), undo)
                ids = json.loads(row['deactivated_canon_json']) if undo else expected.deactivate_canon_ids
                changed = []
                try:
                    deactivated = _change_canon(db, cid, ids, undo)
                    db.execute('INSERT INTO existence_versions '
                               '(character_id,before_json,after_json,after_fingerprint,deactivated_canon_json,source,created_at) '
                               'VALUES (?,?,?,?,?,?,?)',
                               (cid, before_json, after_json, _fingerprint(raw_after), json.dumps(deactivated),
                                'undo' if undo else 'settings', clock.iso()))
                    for name in FILES:
                        if raw_before[name] != raw_after[name]:
                            _replace(directory / name, staged[name], raw_after[name])
                            changed.append(name)
                    character = load_character(cid, root=pipeline.characters_root)
                    character = character.model_copy(update={'sources': pipeline.store.author_sources(character)})
                    if touch_situation:
                        from cbs.situation import clear_situation
                        clear_situation(db, cid)
                    db.commit()
                except BaseException:
                    restore_error = None
                    try:
                        for name in reversed(changed):
                            try:
                                _replace(directory / name, rollback[name], raw_before[name])
                            except OSError as error:
                                restore_error = error
                    finally:
                        db.rollback()
                    if restore_error:
                        raise restore_error
                    raise
                pipeline.character = character
        return _view(pipeline)
