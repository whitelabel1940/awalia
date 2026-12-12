import gc
import json
import shutil

import pytest
from fastapi.testclient import TestClient

from cbs import backup, clock, restore
from cbs.config import ROOT
from cbs.llm import FakeLLMClient
from cbs.memory import daily_maintenance, timed_memory
from cbs.reindex import reindex
from cbs.storage import pack_vector
from cbs.store import Store
from cbs.web import create_app
from test_d1 import answers


IMPRESSION = '楽しそうに選ぶ声が、あとからも心に残った。'
EPISODE = {'summary': 'お茶の話', 'details': 'ユーザーが茶葉を選んだ。', 'importance': .5, 'pinned': False}


def add_episode(store, at, *, impression=None):
    with clock.at(at):
        conversation = store.prepare_conversation(store.create_session('fixture')['id'])
        with store.connect() as db:
            return db.execute(
                'INSERT INTO memory_episodes (character_id, conversation_id, started_at, ended_at, created_at, '
                'summary, details, importance, pinned, impression, embedding) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                ('fixture', conversation, clock.iso(), clock.iso(), clock.iso(), EPISODE['summary'], EPISODE['details'],
                 EPISODE['importance'], EPISODE['pinned'], impression, pack_vector([1, 0]))).lastrowid


def test_v11_migration_preserves_existing_episode(pipeline):
    store = pipeline.store
    episode_id = add_episode(store, '2026-10-12 12:00')
    with store.connect() as db:
        db.execute('ALTER TABLE memory_episodes DROP COLUMN impression')
        db.execute('PRAGMA user_version = 11')
        previous = dict(db.execute('SELECT * FROM memory_episodes WHERE id=?', (episode_id,)).fetchone())

    migrated = Store(store.path, characters_root=pipeline.characters_root, current_character_id='fixture')
    with migrated.connect() as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 12
        columns = {r['name']: r['type'] for r in db.execute('PRAGMA table_info(memory_episodes)')}
        assert columns['impression'] == 'TEXT'
    assert migrated.list_memory_episodes('fixture') == [{**previous, 'impression': None}]
    [snapshot] = (store.path.parent / 'backup/migration').glob('*.zip')
    assert backup.verify_zip(snapshot)['schema_version'] == 11


def test_episodizer_and_reindex_use_same_normalized_impressions(pipeline):
    inputs = [f' {IMPRESSION}\n', None, ' \t\n\u3000', '']
    pipeline.client = FakeLLMClient(episodizer_responses=[{'user_facts': [], 'episodes': [
        {**EPISODE, 'summary': f'記憶 {i}', 'impression': impression} for i, impression in enumerate(inputs)
    ]}])
    with clock.at('2026-10-12 12:00'):
        session = pipeline.store.create_session('fixture')['id']
        pipeline.store.add_turn(session, 'この茶葉が気になる', '一緒に選ぶの、楽しいね。', {})
        pipeline.close_conversation(session)
        pipeline.wait_for_steward()

    assert [m['impression'] for m in pipeline.store.list_memory_episodes('fixture')] == [IMPRESSION, None, None, None]
    [generated] = [call['texts'] for call in pipeline.client.embedding_calls if call['role'] == 'document']
    base = [f'記憶 {i}\n{EPISODE["details"]}' for i in range(len(inputs))]
    assert generated == [f'{base[0]}\n{IMPRESSION}', *base[1:]]

    client = FakeLLMClient()
    reindex(pipeline.store, client, pipeline.config)
    assert client.embedding_calls[0]['texts'][:len(inputs)] == generated


@pytest.mark.parametrize('value', [None, '', ' \t\u3000'])
def test_timed_memory_omits_empty_impression(value):
    assert timed_memory({'summary': EPISODE['summary'], 'impression': value}) == {'summary': EPISODE['summary']}
    assert timed_memory({'impression': IMPRESSION})['impression'] == IMPRESSION


@pytest.mark.parametrize('decision', [False, True], ids=['judge', 'decision'])
def test_impressions_reach_only_turn_memory_fields(pipeline, monkeypatch, decision):
    store = pipeline.store
    selected = add_episode(store, '2026-10-11 18:00', impression=IMPRESSION)
    # A directly seeded oversized field exercises the defensive bound for today's context.
    today_text = '嬉' * 210
    today = add_episode(store, '2026-10-12 13:00', impression=today_text)
    blank = add_episode(store, '2026-10-12 12:00')
    selected_ref = f'memory:{selected}'
    use = {'ref': selected_ref, 'relevant_now': 'yes', 'counterevidence': 'yes', 'continuation': 'no'}
    client = pipeline.client = FakeLLMClient(json_responses=[{'memory_use': [use]}, {'problems': []}])
    decision_input = []
    pipeline.config.models.decision = 'gemini/gemini-decision-1' if decision else ''
    if decision:
        decide = client.decide

        def record_decision(model, input_text, questions):
            messages = json.loads(input_text)['original_messages']
            context = json.loads(messages[0]['content'])
            decision_input.append(context)
            index = next(i for i, m in enumerate(context['candidate_memories']) if m['ref'] == selected_ref)
            client.decision_responses.append(answers(questions, {
                f'memory_{index}_relevant_now': 'yes', f'memory_{index}_counterevidence': 'yes',
            }))
            return decide(model, input_text, questions)

        monkeypatch.setattr(client, 'decide', record_decision)
        client.json_responses = [{'problems': []}]

    with clock.at('2026-10-12 20:00'):
        result = pipeline.run(store.create_session('fixture')['id'], 'あの時のお茶、覚えてる？')
        pipeline.wait_for_steward()

    trace = store.get_trace(result['turn_id'])
    assert trace['Pre-Judge']['used'] == ('decision' if decision else 'judge')
    judge_input = json.loads(trace['Pre-Judge']['request']['messages'][0]['content'])
    if decision:
        assert decision_input == [judge_input]
    assert {m['ref'] for m in judge_input['candidate_memories']} >= {selected_ref, f'memory:{today}', f'memory:{blank}'}
    assert all('impression' not in m for m in judge_input['candidate_memories'])

    packet = trace['Packet']['output']
    assert [m['id'] for m in packet['memory_episodes']] == [selected]
    assert packet['memory_episodes'][0]['impression'] == IMPRESSION
    assert [m['ref'] for m in packet['counterevidence_memories']] == [selected_ref]
    assert 'impression' not in packet['counterevidence_memories'][0]
    assert [m['id'] for m in packet['today_memories']] == [blank, today]
    assert 'impression' not in packet['today_memories'][0]
    assert packet['today_memories'][1]['impression'] == today_text[:200]
    actor_message = next(c['messages'][0] for c in client.calls if c.get('messages') and 'cache_parts' in c['messages'][0])
    stable, turn = actor_message['cache_parts']
    assert 'impression' not in stable
    assert IMPRESSION in turn
    check = json.loads(trace['Check']['request']['messages'][0]['content'])['packet']
    assert check['memory_episodes'] == packet['memory_episodes']
    assert check['today_memories'] == packet['today_memories']


def test_monthly_digest_and_dev_api_receive_present_impression_only(pipeline):
    first = add_episode(pipeline.store, '2026-06-01 21:00', impression=IMPRESSION)
    second = add_episode(pipeline.store, '2026-06-02 21:00')

    with clock.at('2026-09-15 21:00'):
        daily_maintenance(pipeline)
        [call] = [c for c in pipeline.client.calls if c.get('schema', {}).get('title') == 'MonthlyDigest']
        digest_input = json.loads(call['messages'][0]['content'])
        with TestClient(create_app(pipeline)) as client:
            response = client.get('/api/memory')
            assert response.status_code == 200

    for episodes in (digest_input['episodes'], response.json()['episodes']):
        assert [m['id'] for m in episodes] == [first, second]
        assert episodes[0]['impression'] == IMPRESSION
        assert 'impression' not in episodes[1]


def test_backup_restore_preserves_impression(pipeline, tmp_path):
    store, chars = pipeline.store, pipeline.characters_root
    data = store.path.parent
    episode_id = add_episode(store, '2026-10-12 12:00', impression=IMPRESSION)
    config = tmp_path / 'config.toml'
    shutil.copyfile(ROOT / 'config.toml', config)
    work = data / 'restore/previews' / ('b' * 32)
    work.mkdir(parents=True)
    upload = work / 'upload'
    manifest = backup.build_export(store.path, chars, data, 'fixture', upload, config_path=config)
    assert manifest['schema_version'] == 12
    restore.preview(upload, work, '', pipeline.config.backup)
    restore.stage(work, data)

    with store.connect() as db:
        db.execute('UPDATE memory_episodes SET impression=NULL WHERE id=?', (episode_id,))
    gc.collect()  # Close completed SQLite context-manager cycles before the Windows startup rename.
    restore.apply_staged(data, chars, store.path, config_path=config)
    [restored] = Store(store.path, characters_root=chars).list_memory_episodes('fixture')
    assert (restored['id'], restored['impression']) == (episode_id, IMPRESSION)
