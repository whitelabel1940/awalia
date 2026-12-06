"""HM1 uses fixture characters, isolated SQLite files and FakeLLMClient."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json

from fastapi.testclient import TestClient
from pydantic import ValidationError
import pytest
import yaml

from cbs import backup, clock
from cbs.aspects import ASPECT_LIMITS, AspectDraft, draft_aspects
from cbs.bootstrap_schema import CharacterPackage
from cbs.llm.openai_client import response_schema
from cbs.pipeline import PreJudge, assemble_packet
from cbs.runtime import character_prefix
from cbs.steward import StewardOutput, apply_output, steward_input
from cbs.store import Store
from cbs.web import create_app
from test_bootstrap import package_data
from test_steward import episode

CID = 'fixture'
ROUTE = '/api/note/aspects'


def test_seed_schema_compatibility_and_limits():
    raw = package_data()
    package = CharacterPackage.model_validate(raw)
    assert package.model.beliefs == package.expression.communication == []
    assert StewardOutput.model_validate({'episodes': [], 'updates': []}).aspect_proposals == []
    for schema in (CharacterPackage.model_json_schema(), response_schema('openai', 'gpt-test', CharacterPackage)):
        for name, field, limit in (('SeedModel', 'beliefs', 4), ('SeedExpression', 'communication', 3)):
            definition = schema['$defs'][name]
            assert field in definition['required']
            assert definition['properties'][field]['maxItems'] == limit
            assert 'default' not in definition['properties'][field]
    draft_item = AspectDraft.model_json_schema()['$defs']['AspectDraftItem']
    assert draft_item['required'] == ['content', 'based_on'] and not draft_item['additionalProperties']
    for section, field, limit in (('model', 'beliefs', 4), ('expression', 'communication', 3)):
        raw[section][field] = ['考え方'] * (limit + 1)
        with pytest.raises(ValidationError):
            CharacterPackage.model_validate(raw)
        del raw[section][field]


def test_v9_migration_imports_author_values_once_and_keeps_edits(store, character, tmp_path):
    character.model.beliefs = ['まず事情を知りたい', 'まず事情を知りたい', '  ']
    character.expression.communication = ['相手の迷いを言葉にして返す']
    directory = tmp_path / 'characters' / CID
    directory.mkdir(parents=True)
    for name, data in [('model', character.model), ('expression', character.expression)]:
        (directory / f'{name}.yaml').write_text(yaml.safe_dump(data.model_dump(mode='json', by_alias=True)), encoding='utf-8')
    files = {path: path.read_bytes() for path in directory.iterdir()}
    sid = store.create_session(CID)['id']
    turn = store.add_turn(sid, '残る会話', 'うん。', {})
    with store.connect() as db:
        db.execute('DROP TABLE partner_aspects')
        db.execute('PRAGMA user_version=9')
    migrated = Store(store.path)
    with migrated.connect() as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == backup.SCHEMA_VERSION
    assert migrated.history(sid)[0]['id'] == turn
    belief, communication = migrated.list_aspects(CID)
    assert [(a['kind'], a['content'], a['origin']) for a in (belief, communication)] == [
        ('belief', 'まず事情を知りたい', 'author'), ('communication', '相手の迷いを言葉にして返す', 'author')]
    assert migrated.edit_aspect(CID, belief['id'], '事情と気持ちの両方を知りたい')
    assert migrated.delete_aspect(CID, communication['id'])
    reloaded = Store(store.path)
    reloaded.initialize_aspects(character)
    listed = reloaded.list_aspects(CID, include_deleted=True)
    assert [(a['id'], a['status'], a['content']) for a in listed] == [
        (belief['id'], 'active', '事情と気持ちの両方を知りたい'),
        (communication['id'], 'deleted', '相手の迷いを言葉にして返す')]
    assert {path: path.read_bytes() for path in files} == files


def test_caps_race_and_draft_apply_is_atomic(store):
    def add(index):
        try:
            return store.add_aspect(CID, 'belief', f'考え方 {index}')
        except ValueError:
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(i is not None for i in pool.map(add, range(8))) == ASPECT_LIMITS['belief']
    first = store.list_aspects(CID)[0]
    candidate = {'kind': 'communication', 'content': '相手の話を先に聞く', 'based_on': '会話で確認'}
    for items in ([candidate, candidate], [candidate, {**candidate, 'kind': 'belief'}]):
        with pytest.raises(ValueError):
            store.apply_draft_aspects(CID, items)
        assert all(item['kind'] == 'belief' for item in store.list_aspects(CID))
    assert not store.edit_aspect('another', first['id'], '更新')
    assert not store.delete_aspect('another', first['id'])
    assert store.delete_aspect(CID, first['id'])
    with pytest.raises(ValueError):
        store.apply_draft_aspects(CID, [candidate, {**candidate, 'kind': 'belief', 'content': first['content']}])
    assert len(store.list_aspects(CID)) == 3
    ids = store.apply_draft_aspects(CID, [candidate, {**candidate, 'kind': 'belief'}])
    saved = [a for a in store.list_aspects(CID) if a['id'] in ids]
    assert [(a['origin'], a['evidence']) for a in saved] == [('draft', ['会話で確認'])] * 2


def test_steward_requires_two_conversations_and_preserves_prior_records(pipeline):
    store, character = pipeline.store, pipeline.character
    character.model.beliefs = ['作者の考え']
    store.initialize_aspects(character)
    store.add_aspect(CID, 'belief', '手で書いた考え')
    deleted = store.add_aspect(CID, 'belief', '過去に消した考え')
    store.delete_aspect(CID, deleted)
    a = store.create_session(CID)['id']

    def apply(sid, episodes=(), refs=(), content='新しく見えた考え', kind='belief'):
        turn = store.add_turn(sid, '手がかり', '考えながら答えた。', {})
        proposals = [{'kind': kind, 'content': content, 'episode_refs': list(refs), 'rationale': '両方で同じ判断'}] if refs else []
        out = StewardOutput(episodes=list(episodes), updates=[], aspect_proposals=proposals)
        return apply_output(store, character, turn, out), turn

    apply(a, [episode()])
    result, _ = apply(a, [episode()], ['episode:1', 'new:0'])
    assert result['rejected'] and not result['applied']
    b = store.create_session(CID)['id']
    result, _ = apply(b, [episode()], ['episode:1', 'new:0', 'episode:999'])
    assert result['rejected'] and not result['applied']
    refs = ['episode:1', 'episode:3']
    for content in ['作者の考え', '手で書いた考え', '過去に消した考え']:
        result, _ = apply(b, refs=refs, content=content)
        assert result['rejected'] and not result['applied']
    result, turn = apply(b, [episode()], ['episode:1', 'new:0'])
    assert result['applied']
    item = store.list_aspects(CID)[-1]
    assert (item['origin'], item['source_turn'], item['evidence']) == ('conversation', turn, ['episode:1', 'episode:4'])
    store.add_aspect(CID, 'belief', '最後の枠')
    assert apply(b, refs=refs, content='上限を超える考え')[0]['rejected']
    assert apply(b, refs=refs, content='言葉を選ぶ順番', kind='communication')[0]['applied']
    assert store.edit_aspect(CID, item['id'], '手で直した考え')
    assert next(a for a in store.list_aspects(CID) if a['id'] == item['id'])['origin'] == 'conversation'
    with store.connect() as db:
        at, conversation = db.execute('SELECT created_at,conversation_id FROM turns WHERE id=?', (turn,)).fetchone()
        db.execute("INSERT INTO monologues(character_id,created_at,text,trigger_ref) VALUES (?,?,'余韻',?)", (CID, at, f'turn:{turn}'))
        db.execute("INSERT INTO memory_episodes(character_id,conversation_id,started_at,ended_at,summary,details,"
                   "importance,pinned,created_at) VALUES (?,?,?,?,'記憶','詳細',0.5,0,?)", (CID, conversation, at, at, at))
        db.execute("INSERT INTO inner_life_runs VALUES (1,?,?,'daily_life','','completed','{}')", (CID, at))
        db.execute("INSERT INTO activities(character_id,run_id,kind,topic,summary,created_at,status) "
                   "VALUES (?,1,'daily_life','散歩','歩いた。',?,'completed')", (CID, at))
    tables = ('turns', 'episodes', 'steward_runs', 'memory_episodes', 'monologues', 'activities')
    with store.connect() as db:
        before = {t: db.execute(f'SELECT * FROM {t} ORDER BY id').fetchall() for t in tables}
    assert store.delete_aspect(CID, item['id'])
    with store.connect() as db:
        assert {t: db.execute(f'SELECT * FROM {t} ORDER BY id').fetchall() for t in tables} == before
    ctx = steward_input(store, character, turn, PreJudge(), pipeline.config.steward)
    assert ctx['beliefs'] == ['作者の考え', '手で書いた考え', '最後の枠']
    assert ctx['communication'] == ['言葉を選ぶ順番']
    assert ctx['aspect_counts'] == {'belief': 3, 'communication': 1, 'deleted': 2}
    assert {a['content'] for a in ctx['deleted_aspects']} == {'過去に消した考え', '手で直した考え'}


def test_packet_reads_current_values_and_respects_text_caps(pipeline):
    store, character = pipeline.store, pipeline.character
    character.expression.communication = ['古い表現の種']
    store.initialize_aspects(character)
    seed = store.list_aspects(CID)[0]
    store.delete_aspect(CID, seed['id'])
    text = 'あ' * 205
    store.add_aspect(CID, 'belief', text)
    store.add_aspect(CID, 'communication', '登録した話し方')
    aspects = store.list_aspects(CID, include_deleted=True)
    packet = assemble_packet(character, PreJudge(), aspects=aspects + [aspects[1]] * 5 + [aspects[2]] * 5)
    assert packet['beliefs'] == ['あ' * 200] * 4 and packet['communication'] == ['登録した話し方'] * 3
    assert 'communication' not in packet['expression'] and '古い表現の種' not in character_prefix(character)
    pipeline.client.text_responses[:] = ['そう思うよ。']
    pipeline.client.json_responses[:] = [{}, {'problems': []}]
    result = pipeline.run(store.create_session(CID)['id'], 'どう思う？')
    pipeline.wait_for_steward()
    assert result['assistant_text'] == 'そう思うよ。'
    trace = store.get_trace(result['turn_id'])
    assert trace['Packet']['output']['beliefs'] == ['あ' * 200]
    assert trace['Packet']['output']['communication'] == ['登録した話し方']
    actor = next(call for call in pipeline.client.calls if 'schema' not in call)
    assert '古い表現の種' not in actor['system']
    assert json.loads(actor['messages'][0]['content'])['packet']['communication'] == ['登録した話し方']


def test_draft_bounds_filters_safe_output_and_leaves_records_untouched(pipeline, monkeypatch):
    store, character = pipeline.store, pipeline.character
    long = '文' * 250
    character.model.summary = [long] * 13
    sig = character.model.signatures[0].model_copy(update={'when': long, 'tends_to': long, 'learned': [{'text': 'SIGNATURE_RAW'}]})
    character.model.signatures = [sig] * 15
    domain = character.model.domains[0]
    domain.status, domain.known = 'supported', long
    domain.learned = [{'text': f'{n}{long}', 'conditions': 'UNSENT_DOMAIN_DATA'} for n in range(7)]
    character.model.domains[1].status, character.model.domains[1].known = 'tentative', 'UNCONFIRMED'
    for other in character.model.domains[2:6]:
        other.status, other.known = 'supported', long
    revised_domain = character.model.domains[5].id
    voice = character.expression.voice
    voice.speech_register, voice.habits, voice.sample_lines = long, [long] * 7, [long] * 7
    voice.sentence_endings = ['UNSENT_VOICE_DATA']
    character.expression.demeanor = [long] * 12
    character.expression.items = [{'content': long, 'trace': 'UNSENT_ITEM_TRACE'}] * 23
    start = clock.parse('2026-11-26T12:00:00+09:00')
    sid = store.create_session(CID)['id']
    store.add_turn(sid, 'RAW_USER_TURN', 'RAW_ASSISTANT_TURN', {'trace': 'RAW_TURN_TRACE'})
    with clock.at(start):
        for n in range(12):
            ident = store.add_aspect(CID, 'communication', f'消した内容{n}{long}')
            store.delete_aspect(CID, ident)
        store.add_aspect(CID, 'belief', long)
    with store.connect() as db:
        db.execute("UPDATE interests SET last_seen='2020-01-01T00:00:00+09:00' WHERE character_id=?", (CID,))
        learned = {'text': '最新の学び' + long}
        changes = [{'collection': 'domains', 'target': revised_domain,
                    'before': {}, 'after': {'learned': [learned]}}]
        db.execute("INSERT INTO model_versions(character_id,base_version,diff_json,rationale,episode_refs_json,created_at) "
                   "VALUES (?,1,?,'','[]',?)", (CID, json.dumps({'changes': changes}), start.isoformat()))
        run = db.execute("INSERT INTO inner_life_runs(character_id,created_at,action,reason,status,trace_json) "
                         "VALUES (?,?,'reflect','','completed','RAW_ACTIVITY_TRACE')", (CID, start.isoformat())).lastrowid
        for n in range(24):
            at = (start + timedelta(minutes=n)).isoformat()
            mode = 'enacted' if n < 21 else 'hypothetical'
            db.execute("INSERT INTO episodes(character_id,domain,mode,situation,reaction,salient_conditions_json,created_at) "
                       "VALUES (?,'CBS01',?,?,?,'[\"RAW_EPISODE_DATA\"]',?)", (CID, mode, f'{n}:{long}', long, at))
            db.execute("INSERT INTO interests(character_id,topic,kind,detail,origin,status,first_seen,last_seen) "
                       "VALUES (?,?,'like',?,'conversation',?,?,?)", (CID, f'関心{n}', long, 'established' if n < 19 else 'tentative', at, at))
            kind = 'self_reflection' if n % 2 else 'reflect'
            db.execute("INSERT INTO activities(character_id,run_id,kind,topic,summary,created_at,status,sources_json) "
                       "VALUES (?,?,?,'RAW_ACTIVITY_TOPIC',?,?,?,'RAW_ACTIVITY_SOURCE')",
                       (CID, run, kind if n < 20 else 'research', f'{n}:{long}', at, 'completed' if n != 19 else 'failed'))
    monkeypatch.setattr(pipeline.client, 'sanitize_text', lambda text: text.replace('SAMPLE_PRIVATE_MARKER', '[消去]'))
    pipeline.client.json_responses[:] = [{'beliefs': [{'content': '文 SAMPLE_PRIVATE_MARKER', 'based_on': '根拠 SAMPLE_PRIVATE_MARKER'}],
                                          'communication': []}]

    def snapshot():
        tables = ('partner_aspects', 'turns', 'episodes', 'interests', 'activities', 'model_versions')
        with store.connect() as db:
            return [db.execute(f'SELECT * FROM {table} ORDER BY id').fetchall() for table in tables]

    before = snapshot()
    files = {path: path.read_bytes() for path in (pipeline.characters_root / CID).glob('*.yaml')}
    preview = draft_aspects(pipeline)
    assert preview == {'beliefs': [{'content': '文 [消去]', 'based_on': '根拠 [消去]'}], 'communication': []}
    assert snapshot() == before
    assert {path: path.read_bytes() for path in files} == files
    call = pipeline.client.calls[-1]
    assert call['model'] == pipeline.config.models.steward and call['schema']['title'] == 'AspectDraft'
    payload = call['messages'][0]['content']
    for excluded in ('RAW_', 'UNSENT_', 'SIGNATURE_RAW', 'UNCONFIRMED', 'trace', 'user_text'):
        assert excluded not in payload
    data = json.loads(payload)
    assert data['summary'] == [long[:200]] * 10
    assert data['signatures'] == [{'when': long[:200], 'tends_to': long[:200]}] * 12
    assert next(d for d in data['domains'] if d['id'] == domain.id) == {
        'id': domain.id, 'label': domain.label[:80], 'known': long[:200], 'learned': [f'{n}{long}'[:200] for n in (6, 5, 4)]}
    assert next(d for d in data['domains'] if d['id'] == revised_domain) == {
        'id': revised_domain, 'label': character.model.domains[5].label[:80], 'known': long[:200], 'learned': [learned['text'][:200]]}
    assert all(len(d['learned']) <= 3 for d in data['domains'])
    assert len(data['domains']) >= 5
    assert data['voice'] == {'register': long[:200], 'habits': [long[:200]] * 5, 'sample_lines': [long[:200]] * 5}
    assert data['demeanor'] == [long[:200]] * 10 and data['items'] == [long[:200]] * 20
    assert data['episodes'] == [{'mode': 'enacted', 'situation': f'{n}:{long}'[:150], 'reaction': long[:150]} for n in range(20, 0, -1)]
    assert data['interests'] == [{'topic': topic, 'detail': long[:150 - len(topic)]}
                                 for topic in (f'関心{n}' for n in range(18, 3, -1))]
    assert data['reflections'] == [f'{n}:{long}'[:200] for n in range(18, 8, -1)]
    assert data['existing_active'] == [{'kind': 'belief', 'content': long[:200]}]
    assert data['deleted_contents'] == [f'消した内容{n}{long}'[:200] for n in range(11, 1, -1)]


def test_note_api_crud_preview_adoption_and_accounting(pipeline, tmp_path):
    store = pipeline.store
    client = TestClient(create_app(pipeline, settings_dir=tmp_path / 'settings'))
    assert client.get('/api/note').json()['aspects'] == {'beliefs': [], 'communication': [], 'limits': ASPECT_LIMITS}
    assert client.post(ROUTE, json={'kind': 'other', 'content': '内容'}).status_code == 422
    assert client.post(ROUTE, json={'kind': 'belief', 'content': '  '}).status_code == 422
    assert client.post(ROUTE, json={'kind': 'belief', 'content': 'あ' * 201}).status_code == 422
    assert client.post(ROUTE, json={'kind': 'belief', 'content': '  考え方  '}).json() == {'saved': True}
    item = client.get('/api/note').json()['aspects']['beliefs'][0]
    assert item == {'id': item['id'], 'kind': 'belief', 'content': '考え方', 'origin': 'user'}
    url = f"{ROUTE}/{item['id']}"
    assert client.put(url, json={'content': '直した考え方'}).status_code == 200
    assert client.delete(url).status_code == 200
    assert client.delete(url).status_code == 404
    assert client.put(url, json={'content': '復活させない'}).status_code == 404
    assert client.get('/api/note').json()['aspects']['beliefs'] == []
    draft = {'beliefs': [{'content': '会話で見つけた考え', 'based_on': '相談での反応'}], 'communication': []}
    pipeline.client.json_responses[:] = [draft, {'beliefs': [], 'communication': [{'content': 'x' * 141, 'based_on': '根拠'}]}]
    assert client.post(f'{ROUTE}/draft', json={}).json() == draft
    pipeline.wait_for_steward()
    with store.connect() as db:
        assert tuple(db.execute('SELECT role,purpose FROM cost_calls ORDER BY id DESC LIMIT 1').fetchone()) == ('steward', 'other')
    assert not store.list_aspects(CID)
    assert client.post(f'{ROUTE}/draft', json={}).status_code == 502
    chosen = {'kind': 'belief', 'content': '手直しして採用', 'based_on': draft['beliefs'][0]['based_on']}
    assert client.post(f'{ROUTE}/draft/apply', json={'items': []}).status_code == 422
    assert client.post(f'{ROUTE}/draft/apply', json={'items': [chosen, chosen]}).status_code == 409
    assert not store.list_aspects(CID)
    assert client.post(f'{ROUTE}/draft/apply', json={'items': [chosen]}).json() == {'saved': True}
    saved, = client.get('/api/note').json()['aspects']['beliefs']
    assert (saved['content'], saved['origin']) == ('手直しして採用', 'draft')
