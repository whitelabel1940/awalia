"""ST1 settings candidate checks and SQLite storage regressions."""
from contextlib import closing
from datetime import timedelta
from hashlib import sha256
import json
import sqlite3

import pytest

from cbs import backup, clock, restore, storage
from cbs.candidates import source_documents
from cbs.llm import FakeLLMClient
from cbs.memory import daily_maintenance, prune_reply_embeddings, timed_memory
from cbs.photos import delete_photo
from cbs.reading import book_candidates
from cbs.shutdown import UpkeepStopped, run_upkeep
from cbs.steward import StewardOutput, apply_output
from cbs.store import Store
from shared_helpers import api


LONG_TEXT = '二人で見た景色、声や色も覚えている。' * 100
HISTORY_COLUMNS = {
    'thread_history': 'before_json, after_json',
    'steward_runs': 'output_json, application_json',
    'model_versions': 'diff_json',
}


def test_candidate_connection_uses_draft_without_changing_live_settings(pipeline, tmp_path):
    web = api(pipeline, tmp_path)
    before = pipeline.config.model_dump()
    candidate = {'llm': {'mode': 'advanced'}, 'models': {'actor': 'gemini/draft-actor'}}
    result = web.post('/api/settings/connection', json={'settings': candidate, 'keys': {'gemini': 'synthetic-draft-key'}})
    assert result.status_code == 200
    assert pipeline.config.model_dump() == before
    assert not (tmp_path / 'settings/settings.toml').exists()
    assert not (tmp_path / 'settings/secrets.env').exists()
    assert any(call['model'] == 'gemini/draft-actor' for call in pipeline.client.calls)
    assert 'synthetic-draft-key' not in (tmp_path / 'settings/connection.json').read_text()


def test_candidate_connection_failure_keeps_previous_settings_and_check(pipeline, tmp_path):
    web = api(pipeline, tmp_path)
    class Broken(FakeLLMClient):
        def generate_text(self, *args):
            raise RuntimeError('private-upstream-error')
    pipeline.client = Broken()
    before = pipeline.config.model_dump()
    path = tmp_path / 'settings/connection.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"previous": true}', encoding='utf-8')
    result = web.post('/api/settings/connection', json={'settings': {'models': {'actor': 'gemini/draft'}}})
    assert result.status_code == 422
    assert 'private-upstream-error' not in result.text
    assert pipeline.config.model_dump() == before
    assert path.read_text() == '{"previous": true}'
    assert not (tmp_path / 'settings/secrets.env').exists()


def test_candidate_routing_credentials_stay_in_memory(tmp_path, monkeypatch):
    import os
    from cbs.config import load_config
    from cbs.llm import RoutingLLMClient
    import cbs.llm.gemini
    seen = []
    def fake_client(config, *, api_key=None):
        seen.append(api_key)
        return FakeLLMClient()
    monkeypatch.setattr(cbs.llm.gemini, 'GeminiLLMClient', fake_client)
    cfg = load_config(data_dir=tmp_path)
    cfg.llm.providers.pop('gemini', None)
    before = dict(os.environ)
    router = RoutingLLMClient(cfg, credentials={'gemini': 'synthetic-memory-key'})
    assert isinstance(router._client('gemini'), FakeLLMClient)
    assert seen == ['synthetic-memory-key']
    assert router.sanitize_text('synthetic-memory-key') == '[REDACTED]'
    assert dict(os.environ) == before
    assert not (tmp_path / 'secrets.env').exists()


def test_candidate_preview_with_audio_off_does_not_enable_live_audio(pipeline, tmp_path):
    from fastapi.testclient import TestClient
    from test_m10_tts import FakeServer, FakeSpeech
    from test_web_bootstrap import app_for
    app, _ = app_for(pipeline, tmp_path)
    app.state.tts.transport, app.state.tts.server = FakeSpeech(), FakeServer()
    pipeline.config.tts.enabled = False
    with TestClient(app) as web:
        voice = web.get('/api/voice').json()['voice']
        tts = pipeline.config.tts.model_dump()
        candidate = web.post('/api/voice/candidate', json={'voice': {**voice, 'mode': 'design', 'description': '落ち着いた声'}, 'tts': tts})
        assert candidate.status_code == 200
        result = web.post('/api/voice/preview', json={'text': '声を確かめます。', 'candidate_id': candidate.json()['candidate_id']})
        assert result.status_code == 200
        assert pipeline.config.tts.enabled is False
        assert web.get('/api/voice').json()['voice'] == voice


def history_columns(db):
    return {table: [tuple(row) for row in db.execute(f'SELECT {cols} FROM {table} ORDER BY id')]
            for table, cols in HISTORY_COLUMNS.items()}


@pytest.fixture
def history(pipeline):
    store, cid = pipeline.store, pipeline.config.character.id
    sid = store.create_session(cid)['id']
    turn_id = store.add_turn(sid, '合図', '返事', {})
    thread_id = store.add_thread(cid, 'share', '今日のこと', LONG_TEXT, 'st1:history')
    with store.connect() as db:
        thread = db.execute('SELECT * FROM threads WHERE id=?', (thread_id,)).fetchone()
        store._thread_status(db, thread, 'used')
    output = StewardOutput.model_validate({
        'episodes': [{'domain': 'CBS10', 'mode': 'enacted', 'situation': LONG_TEXT,
                      'reaction': '話を聞いた', 'salient_conditions': ['親しい相手']}],
        'updates': [{'target': 'CBS10', 'interpretation': 'first_observation', 'proposed_status': 'tentative',
                     'proposed_known': LONG_TEXT, 'episode_refs': ['new:0'], 'rationale': '会話中の反応'}],
    })
    application = apply_output(store, pipeline.character, turn_id, output, notify=False)
    assert application['applied']
    return thread_id, turn_id, output.model_dump(mode='json'), application


def assert_history_reads(store, history):
    thread_id, turn_id, output, application = history
    thread = next(t for t in store.list_threads('fixture', with_history=True) if t['id'] == thread_id)
    created, used = thread['history']
    assert created['before'] is None
    assert created['after'] == used['before']
    assert used['after']['detail'] == LONG_TEXT and used['after']['status'] == 'used'
    assert thread['told_at']['iso'] == clock.parse(used['created_at']).isoformat()
    run, = store.list_steward_runs('fixture')
    assert run['source_turn'] == turn_id and run['output'] == output and run['application'] == application
    version, = store.list_model_versions('fixture')
    change = {k: v for k, v in application['applied'][0].items() if k not in ('version', 'proposal')}
    assert version['diff']['changes'] == [change]


def test_new_history_writes_are_lossless(pipeline, history):
    with closing(sqlite3.connect(pipeline.store.path)) as db:
        raw = history_columns(db)
    assert raw['thread_history'][0][0] is None
    assert all(value.startswith(storage.TRACE_MAGIC) for rows in raw.values() for row in rows
               for value in row if value is not None)
    assert_history_reads(pipeline.store, history)


def test_legacy_history_migrates_once_and_bk1_round_trips(pipeline, history, tmp_path):
    store = pipeline.store
    with store.connect() as db:
        schema = backup.SCHEMA_VERSION
        assert db.execute('PRAGMA user_version').fetchone()[0] == schema == 12
        db.execute("INSERT INTO storage_migrations VALUES ('trace-zlib-v1')")
        for table, columns in HISTORY_COLUMNS.items():
            for col in columns.split(', '):
                for ident, value in db.execute(f'SELECT id,{col} FROM {table}').fetchall():
                    if value is not None:
                        plain = json.dumps(json.loads(value), ensure_ascii=False, indent=2) + '\n'
                        db.execute(f'UPDATE {table} SET {col}=? WHERE id=?', (plain, ident))
        expected = history_columns(db)
    assert_history_reads(store, history)

    assert run_upkeep(store, store.shrink_once) is True
    with closing(sqlite3.connect(store.path)) as db:
        raw = history_columns(db)
        for table, rows in expected.items():
            for original, encoded in zip(rows, raw[table], strict=True):
                for text, value in zip(original, encoded, strict=True):
                    if text is not None:
                        assert value.startswith(storage.TRACE_MAGIC)
                    assert storage.trace_text(value) == text
        assert db.execute("SELECT 1 FROM storage_migrations WHERE name='storage-zlib-v2'").fetchone()
        assert db.execute('PRAGMA user_version').fetchone()[0] == schema
    assert run_upkeep(store, store.shrink_once) is None
    assert store.trim_traces(vacuum=False)['bytes_removed'] == 0

    snapshot = tmp_path / 'snapshot.sqlite3'
    backup.snapshot_db(store.path, snapshot)
    with closing(sqlite3.connect(snapshot)) as db:
        assert history_columns(db) == expected

    archive = tmp_path / 'st1.zip'
    manifest = backup.build_export(store.path, pipeline.characters_root, store.path.parent, 'fixture', archive)
    assert manifest['format_version'] == 1
    unpacked = tmp_path / 'restored'
    restore.inspect_zip(archive, unpacked, pipeline.config.backup.restore_max_expanded_bytes)
    restored = Store(unpacked / 'data/cbs.sqlite3', characters_root=unpacked / 'characters')
    assert_history_reads(restored, history)
    with closing(sqlite3.connect(store.path)) as db:
        assert history_columns(db) == raw

    relocated = tmp_path / 'relocated.sqlite3'
    with closing(backup.readonly(store.path)) as src, closing(sqlite3.connect(relocated)) as dst:
        src.backup(dst)
    restore.compact_relocated_database({'moves': [(str(store.path.absolute()), str(relocated))]}, store.path)
    with closing(sqlite3.connect(relocated)) as db:
        assert history_columns(db) == expected


@pytest.mark.parametrize('ref_format', ['int', 'episode'])
def test_delete_photo_rewrites_compressed_model_diff(pipeline, history, ref_format):
    store = pipeline.store
    _, turn_id, _, application = history
    version_id = application['applied'][0]['version']
    photo_id = 'a' * 32
    version, = store.list_model_versions('fixture')
    diff = version['diff']
    retained = {'collection': 'domains', 'target': 'CBS11', 'before': None,
                'after': {'known': LONG_TEXT, 'status': 'tentative'}}
    with store.connect() as db:
        episode_id = db.execute('SELECT id FROM episodes WHERE source_turn=?', (turn_id,)).fetchone()[0]
        episode_ref = f'episode:{episode_id}' if ref_format == 'episode' else episode_id
        db.execute("INSERT INTO photos VALUES (?, 'fixture', ?, '写真', 1, 1)", (photo_id, turn_id))
        db.execute('UPDATE model_versions SET episode_refs_json=? WHERE id=?', (json.dumps([episode_ref]), version_id))
        db.execute("INSERT INTO model_versions(character_id,base_version,diff_json,rationale,episode_refs_json,created_at) "
                   "VALUES ('fixture',1,?,'','[]',?)",
                   (storage.dump_trace({**diff, 'changes': [*diff['changes'], retained]}), clock.iso()))
    delete_photo(pipeline, photo_id)
    with closing(sqlite3.connect(store.path)) as db:
        assert db.execute('SELECT diff_json FROM model_versions ORDER BY id DESC').fetchone()[0].startswith(storage.TRACE_MAGIC)
    affected, later = store.list_model_versions('fixture')
    assert affected['diff']['changes'] == []
    assert later['diff'] == {**diff, 'changes': [retained]}


@pytest.mark.parametrize('after_backup', [False, True])
def test_import_journals_and_undo_compressed_thread_snapshots(pipeline, history, tmp_path, after_backup):
    store = pipeline.store
    with store.connect() as db:
        ident, before, after = db.execute("SELECT id,before_json,after_json FROM thread_history WHERE operation='used'").fetchone()
        changed = storage.dump_trace({'detail': '輸入 ' * 200})
        db.execute("INSERT INTO import_batches VALUES ('st1','fixture','completed','{}',?,?,NULL,0)", (clock.iso(), clock.iso()))
        with store.import_journal(db, 'st1'):
            db.execute('UPDATE thread_history SET before_json=NULL,after_json=? WHERE id=?', (changed, ident))
            added = store._thread(db, 'fixture', 'share', '取り込み', LONG_TEXT, 'st1:import')
        entry = db.execute("SELECT before_json, after_json FROM import_changes WHERE before_json IS NOT NULL").fetchone()
        assert json.loads(entry['before_json'])['before_json'] == before
        assert json.loads(entry['before_json'])['after_json'] == after
        assert json.loads(entry['after_json'])['after_json'] == storage.trace_text(changed)
    if after_backup:
        target = tmp_path / 'journal.sqlite3'
        backup.snapshot_db(store.path, target)
        store = Store(target, characters_root=pipeline.characters_root)
    store.undo_import('fixture', 'st1')
    with closing(sqlite3.connect(store.path)) as db:
        restored = db.execute('SELECT before_json,after_json FROM thread_history WHERE id=?', (ident,)).fetchone()
        assert all(value.startswith(storage.TRACE_MAGIC) for value in restored)
        assert tuple(map(storage.trace_text, restored)) == (before, after)
        assert not db.execute('SELECT 1 FROM threads WHERE id=?', (added,)).fetchone()
        assert not db.execute('SELECT 1 FROM import_changes').fetchone()


MODELS = ('gemini-embedding-2', 'gemini/gemini-embedding-2', 'openrouter/google/gemini-embedding-2')


def seed_cache_sources(pipeline, cid):
    store = pipeline.store
    at = clock.iso()
    old = (clock.now() - timedelta(days=8)).isoformat()
    sid = store.create_session(cid)['id']
    tid = store.add_turn(sid, '読書', 'また明日', {})
    store.create_plan(sid, '読書を続ける')
    store.add_canon(cid, 'past_detail', '初めて買った本')
    store.add_thread(cid, 'share', '話題', '話題の続き', 'st1:open')
    used = store.add_thread(cid, 'share', '最近話したこと', '詳しく', 'st1:used')
    with clock.at(old):
        expired = store.add_thread(cid, 'share', '以前話したこと', '詳しく', 'st1:old')
        with store.connect() as db:
            store._thread_status(db, db.execute('SELECT * FROM threads WHERE id=?', (expired,)).fetchone(), 'used')
    with store.connect() as db:
        store._thread_status(db, db.execute('SELECT * FROM threads WHERE id=?', (used,)).fetchone(), 'used')
        conversation_id = db.execute('SELECT conversation_id FROM turns WHERE id=?', (tid,)).fetchone()[0]
        db.execute("INSERT INTO episodes(character_id,domain,situation,reaction,salient_conditions_json,source_turn,created_at) "
                   "VALUES (?,'CBS10','読書','話を聞く','[]',?,?)", (cid, tid, at))
        db.execute("INSERT INTO books(character_id,work_id,title,author,url,chunk_count,started_at) "
                   "VALUES (?,'st1','架空の本','架空の著者','',3,?)", (cid, at))
        db.execute("INSERT INTO user_facts(character_id,content,learned_at,last_confirmed_at,importance,pinned) "
                   "VALUES (?,?,?,?,.5,0)", (cid, f'{cid} の読書メモ', at, at))
        db.execute("INSERT INTO interests(character_id,topic,kind,detail,origin,status,first_seen,last_seen) "
                   "VALUES (?,'読書','opinion','短編集','conversation','tentative',?,?)", (cid, at, at))
        oid = db.execute("INSERT INTO user_observations(character_id,kind,summary,response,source_turns_json,observed_at,created_at) "
                         "VALUES (?,'interest','読書','納得',?,?,?)", (cid, json.dumps([tid]), at, at)).lastrowid
        db.execute("INSERT INTO user_understandings(character_id,kind,text,condition,support_json,counter_json,relation,"
                   "first_observed_at,last_observed_at,updated_at) VALUES (?,'interest','短編','休日',?,'[]','new',?,?,?)",
                   (cid, json.dumps([oid]), at, at, at))
        for stamp in (at, old):
            db.execute("INSERT INTO memory_episodes(character_id,conversation_id,started_at,ended_at,summary,details,importance,"
                       "pinned,created_at,impression) VALUES (?,?,?,?,'会話','短編のこと',.5,0,?,' 感想 ')",
                       (cid, conversation_id, stamp, stamp, stamp))
    return expired


def cache_keys(contents):
    return {sha256((model + content).encode()).hexdigest() for model in MODELS for content in contents}


def test_prune_preserves_all_characters_sources_and_equivalent_model_keys(pipeline):
    store = pipeline.store
    # Even when only the Gemini spelling is configured and indexed, the other
    # equivalent provider spelling has usable cached documents.
    pipeline.config.llm.provider = 'gemini'
    pipeline.config.models.embedding = MODELS[0]
    expected, orphaned = set(), set()
    with clock.at('2026-12-12T14:00:00'):
        for cid in ('fixture', 'other'):
            expired = seed_cache_sources(pipeline, cid)
            canon, = store.list_canon(cid)
            plan, = store.list_plans(cid)
            episode, = store.list_episodes(cid)
            fact, = store.list_user_facts(cid, current_only=True)
            interest = next(i for i in store.list_interests(cid) if i['topic'] == '読書')
            understanding, = store.list_understandings(cid, pipeline.config.knowing)
            recent_memory, old_memory = store.list_memory_episodes(cid)
            threads = store.list_threads(cid)
            candidate_items = [{**item, 'ref': f'{kind}:{item[field]}'} for item, kind, field in (
                (canon, 'canon', 'id'), (plan, 'plan', 'plan_id'), (episode, 'episode', 'id'), (fact, 'fact', 'id'),
                (interest, 'interest', 'id'), (understanding, 'understanding', 'id'))]
            candidate_items += [t for t in threads if t['id'] != expired] + book_candidates(store.list_books(cid))
            candidate_items += [timed_memory({**recent_memory, 'ref': f"memory:{recent_memory['id']}"})]
            contents = [doc[2] for doc in source_documents(pipeline, candidate_items)]
            contents += [json.dumps(item, ensure_ascii=False, sort_keys=True) for item in (canon, plan)]
            expected |= cache_keys(contents)
            obsolete_items = [t for t in threads if t['id'] == expired]
            obsolete_items += [timed_memory({**old_memory, 'ref': f"memory:{old_memory['id']}"}),
                               {**canon, 'ref': f"canon:{canon['id']}", 'content': '編集前の本文'}]
            orphaned |= cache_keys([doc[2] for doc in source_documents(pipeline, obsolete_items)])
        orphaned |= cache_keys(['削除済みの資料'])
        vector = storage.pack_vector([.12345678, -.98765432, .33333334])
        with store.connect() as db:
            db.execute('UPDATE embedding_index SET model=?', (MODELS[1],))
            db.executemany('INSERT INTO reply_embeddings VALUES (?,?)', [(key, vector) for key in expected | orphaned])
        assert prune_reply_embeddings(pipeline) == {'pruned': len(orphaned), 'bytes_removed': len(orphaned) * len(vector)}
        assert prune_reply_embeddings(pipeline) == {'pruned': 0, 'bytes_removed': 0}
    with store.connect() as db:
        assert dict(db.execute('SELECT * FROM reply_embeddings')) == dict.fromkeys(expected, vector)
    assert not pipeline.client.embedding_calls


@pytest.mark.parametrize('model', ['', None, 'mixed:reindex-required', 'local/some-other-model'])
def test_prune_skips_unusable_embedding_index(pipeline, model):
    vector = storage.pack_vector([.123, .456])
    with pipeline.store.connect() as db:
        if model is None:
            db.execute('DELETE FROM embedding_index')
        else:
            db.execute('UPDATE embedding_index SET model=?', (model,))
    assert prune_reply_embeddings(pipeline) == {'pruned': 0, 'bytes_removed': 0}
    with pipeline.store.connect() as db:
        db.execute("INSERT INTO reply_embeddings VALUES ('orphan',?)", (vector,))
    assert prune_reply_embeddings(pipeline) == {'pruned': 0, 'skipped': True}
    with pipeline.store.connect() as db:
        assert db.execute('SELECT embedding FROM reply_embeddings').fetchone()[0] == vector


@pytest.mark.parametrize('trim_legacy_trace', [False, True])
def test_daily_maintenance_vacuums_once_and_records_pruning(pipeline, monkeypatch, trim_legacy_trace):
    store = pipeline.store
    calls = []
    vacuum = storage.vacuum_traces

    def observe_vacuum(db, stop):
        calls.append(db.execute('SELECT COUNT(*) FROM reply_embeddings').fetchone()[0])
        vacuum(db, stop)

    monkeypatch.setattr(storage, 'vacuum_traces', observe_vacuum)
    if trim_legacy_trace:
        with clock.at('2026-11-01T14:00:00'):
            sid = store.create_session('fixture')['id']
            tid = store.add_turn(sid, '合図', '返事', {})
            with store.connect() as db:
                db.execute('UPDATE turns SET trace_json=? WHERE id=?', (json.dumps({'request': LONG_TEXT}), tid))
    vector = storage.pack_vector([.2468] * 16_384)
    with store.connect() as db:
        db.execute("INSERT INTO reply_embeddings VALUES ('orphan',?)", (vector,))
        pages = db.execute('PRAGMA page_count').fetchone()[0]
    with clock.at('2026-12-12T14:00:00'):
        daily_maintenance(pipeline)
        daily_maintenance(pipeline)
        with store.connect() as db:
            assert not db.execute('SELECT 1 FROM reply_embeddings').fetchone()
            assert db.execute('PRAGMA page_count').fetchone()[0] < pages
            trace = json.loads(db.execute('SELECT trace_json FROM memory_maintenance WHERE local_day=?',
                                         (clock.today().isoformat(),)).fetchone()[0])
    assert calls == [0]
    assert bool(trace['storage']['bytes_removed']) == trim_legacy_trace
    assert trace['storage']['reply_embeddings_pruned'] == {'pruned': 1, 'bytes_removed': len(vector)}


def test_daily_maintenance_retries_vacuum_after_pruning(pipeline, monkeypatch):
    store = pipeline.store
    vacuum = storage.vacuum_traces
    vector = storage.pack_vector([.123] * 16_384)
    with store.connect() as db:
        db.execute("INSERT INTO reply_embeddings VALUES ('orphan',?)", (vector,))

    def interrupt(db, stop):
        raise UpkeepStopped()

    with clock.at('2026-12-12T14:00:00'):
        monkeypatch.setattr(storage, 'vacuum_traces', interrupt)
        run_upkeep(store, daily_maintenance, pipeline)
        with store.connect() as db:
            assert db.execute('PRAGMA freelist_count').fetchone()[0] > 0
            assert db.execute('SELECT status FROM memory_maintenance WHERE local_day=?',
                              (clock.today().isoformat(),)).fetchone()[0] == 'running'
        monkeypatch.setattr(storage, 'vacuum_traces', vacuum)
        run_upkeep(store, daily_maintenance, pipeline)
        with store.connect() as db:
            assert db.execute('PRAGMA freelist_count').fetchone()[0] == 0
            assert db.execute('SELECT status FROM memory_maintenance WHERE local_day=?',
                              (clock.today().isoformat(),)).fetchone()[0] == 'completed'
