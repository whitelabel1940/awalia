"""B2 bootstrap, base settings and HTTP contracts with FakeLLMClient."""
from copy import deepcopy
import json
from pathlib import Path

from fastapi.testclient import TestClient
import pytest
import yaml

from cbs import backup, clock, existence
from cbs.bootstrap import ReaderCache, checked_reader, load_questionnaire, validate_package
from cbs.bootstrap_schema import BootstrapPersona, CharacterPackage, ReaderOutput
from cbs.character import load_character
from cbs.llm import FakeLLMClient
from cbs.store import Store
from cbs.web import create_app
from test_ad1 import save as save_requests
from test_bootstrap import answered_package, bootstrap, minimal_input

AI_QUOTE = 'あなたは会話用に開発された AI パートナーです'
TEA_QUOTE = '落ち着いてお茶を飲むのが好きです'
DEFINITION = {'value': '会話用の AI パートナー', 'quote': AI_QUOTE}
URL = '/api/partner/existence'


def test_reader_cache_review_definition_and_quote_validation(tmp_path):
    data = minimal_input().model_copy(update={'text': AI_QUOTE + '。' + TEA_QUOTE})
    client = FakeLLMClient(json_responses=[{}], reader_review_responses=[{'ai_prompt_definition': DEFINITION}])
    engine = bootstrap(tmp_path, client)
    engine.reader_cache = ReaderCache()
    reader = engine.read(data.model_copy(update={'being_mode': 'ai'}))
    assert reader.profile.ai_prompt_definition.quote == AI_QUOTE
    assert reader.profile.world.being is None
    assert engine.read(data.model_copy(update={'being_mode': 'world_being'})) == reader
    assert len(client.calls) == 2
    assert all('being_mode' not in json.loads(call['messages'][0]['content']) for call in client.calls)
    unquoted = ReaderOutput.model_validate({'profile': {'ai_prompt_definition': {**DEFINITION, 'quote': '原文にない'}}})
    filtered, problems = checked_reader(unquoted, data.text, load_questionnaire())
    assert filtered.profile.ai_prompt_definition is None
    assert problems == ['profile.ai_prompt_definition: quote must occur in original text']

    client.json_responses = [{'profile': {'ai_prompt_definition': DEFINITION}}]
    # An invalid independent quote is retried and discarded, preserving the valid Reader quote.
    client.reader_review_responses = [{'ai_prompt_definition': {**DEFINITION, 'quote': '原文にない'}}] * 2
    recovered = engine.read_text(data.text)
    assert recovered.profile.ai_prompt_definition.quote == AI_QUOTE
    assert engine.warnings == problems


def test_world_being_repairs_keep_and_only_resolves_duplicate_quotes(tmp_path):
    data = minimal_input().model_copy(update={
        'text': AI_QUOTE + '。' + TEA_QUOTE, 'being_mode': 'world_being',
        'answers': {'R1': ['A']}, 'elaborate': {'default': 'keep'},
    })
    conflict = {'topic': '存在', 'quote': AI_QUOTE, 'question_ref': 'author:R1', 'answer_keys': ['A']}
    setting = {'setting': 'world', 'topic': '存在', 'quote': AI_QUOTE, 'detail': '存在の確認'}
    reader_data = {
        'profile': {'ai_prompt_definition': DEFINITION},
        'items': [
            {'id': 'text:1', 'category': 'world', 'content': 'AI パートナーで、お茶が好き', 'quote': data.text},
            {'id': 'text:2', 'category': 'now', 'content': TEA_QUOTE, 'quote': TEA_QUOTE},
        ],
        'conflicts': [conflict],
        'setting_conflicts': [setting, {**setting, 'setting': 'persona.ai_question'}, {**setting, 'quote': TEA_QUOTE}],
    }
    good = answered_package(data)
    good['expression'].update(elaborate_default='keep', items=[
        {'ref': 'text:1', 'content': '人間で、お茶が好き', 'elaborate': 'keep'},
        {'ref': 'text:2', 'content': TEA_QUOTE, 'elaborate': 'keep'},
    ])
    client = FakeLLMClient(json_responses=[reader_data])
    engine = bootstrap(tmp_path, client)
    engine.reader_cache = ReaderCache()
    assert len(engine.plan(data.model_copy(update={'being_mode': None}))['confirmation_required']) == 1
    plan = engine.plan(data)
    assert not plan['confirmation_required']
    assert [c['quote'] for c in plan['reader']['setting_conflicts']] == [TEA_QUOTE]
    client.json_responses.insert(0, reader_data)
    honest = engine.plan(data.model_copy(update={'persona': BootstrapPersona(ai_question='honest')}))
    assert [c['setting'] for c in honest['reader']['setting_conflicts']] == ['persona.ai_question', 'world']
    client.json_responses = [good, {'problems': []}, {'introduction': '紹介', 'open_now': []}]
    path = engine.create(data)
    assert load_character(data.id, root=path.parent).expression.items[0]['content'] == '人間で、お茶が好き'
    builder, validate, summary = [json.loads(call['messages'][0]['content']) for call in client.calls[-3:]]
    assert builder['input']['being_mode'] == validate['input']['being_mode'] == 'world_being'
    assert builder['overridden_text_refs'] == ['text:1']
    assert 'being_mode' not in summary['input']
    wrong = deepcopy(good)
    wrong['expression']['items'][1]['content'] = '別の好み'
    assert 'text:2: keep must preserve the original setting content' in validate_package(
        CharacterPackage.model_validate(wrong), data, ReaderOutput.model_validate(reader_data),
        load_questionnaire(), clock.now().date())


def _write(path, data):
    path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding='utf-8')


def _raw(directory):
    return {p.name: p.read_bytes() for p in directory.glob('*.yaml')}


def _yaml(directory):
    return {name: yaml.safe_load(raw) for name, raw in _raw(directory).items()}


def _stamp(state):
    return {key: state[key] for key in ('version', 'fingerprint')}


@pytest.fixture
def partner(pipeline, tmp_path):
    directory = pipeline.characters_root / 'fixture'
    app = create_app(pipeline, characters_root=pipeline.characters_root,
                     settings_dir=tmp_path / 'settings', work_root=tmp_path / 'work')
    # Avoid lifespan background maintenance racing with preview's fake LLM queue and cost_calls.
    return TestClient(app, raise_server_exceptions=False), directory


def _edit(state, **overrides):
    return {**_stamp(state), 'being': 'AI', 'contact': 'C', 'ai_question': 'honest',
            'contact_note': '画面越し', 'existence': {'form': '情報の中の住人', 'daily_life': '手紙を整理する'},
            'summary': ['新しい要約'], 'revised_items': [], 'revised_current_life': [],
            'deactivate_canon_ids': [], **overrides}


def test_preview_bounded_read_only_and_filters_references(pipeline, partner):
    client, directory = partner
    doc = _yaml(directory)
    expression = doc['expression.yaml']
    expression['items'] = [{'ref': f'text:{n}', 'content': '文' * 350, 'elaborate': 'keep'} for n in range(45)]
    expression['current_life'] = [{'ref': f'now:{n}', 'content': '暮' * 350, 'elaborate': 'keep'} for n in range(25)]
    expression['existence'] = {'form': '体' * 1100, 'daily_life': '生' * 1200, 'open': ['詳' * 600, '細' * 700]}
    expression['trace'] = '入れてはいけない内容'
    _write(directory / 'expression.yaml', expression)
    _write(directory / 'model.yaml', {**doc['model.yaml'], 'summary': ['要' * 500] * 11})
    _write(directory / 'world.yaml', {**pipeline.character.world, 'contact_note': '距' * 1100})
    store = pipeline.store
    with store.connect() as db:
        foundation = store._canon(db, 'fixture', 'daily_life', '土' * 220, None, None,
                                  provenance='daily_life_foundation')['id']
        regular = [store._canon(db, 'fixture', 'daily_life', f'{n}:' + '事' * 220, None, None)['id'] for n in range(85)]
        deleted = regular[-1]
        db.execute("UPDATE canon_facts SET status='deleted' WHERE id=?", (deleted,))
    before = _raw(directory)
    facts = store.list_canon('fixture')
    pipeline.client.json_responses = [{
        'contact_note': '画面で話す', 'existence_form': 'AI', 'existence_daily_life': '散歩の計画をする',
        'summary': ['見本'],
        'revised_items': [{'ref': ref, 'content': '修正版'} for ref in ('text:0', 'text:41', 'text:fake')],
        'revised_current_life': [{'ref': ref, 'content': '修正版'} for ref in ('now:0', 'now:22', 'now:fake')],
        'conflicting_canon': [{'id': i, 'reason': '同居と食い違う'} for i in [foundation, regular[0], deleted, 9999]],
    }]
    response = client.post(URL + '/preview', json={'being': 'AI', 'ai_question': 'honest', 'contact': 'C'})
    assert response.status_code == 200, response.text
    preview = response.json()
    assert [row['ref'] for row in preview['revised_items']] == ['text:0']
    assert [row['ref'] for row in preview['revised_current_life']] == ['now:0']
    assert [row['id'] for row in preview['conflicting_canon']] == [foundation]
    assert preview['real_world_before'] and not preview['real_world_after']
    call = pipeline.client.calls[-1]
    assert call['model'] == pipeline.config.models.steward
    context = json.loads(call['messages'][0]['content'])
    assert set(context) == {'target', 'world', 'existence', 'summary', 'items', 'current_life', 'canon_facts'}
    for key, count, limit in [('items', 40, 300), ('current_life', 20, 300), ('canon_facts', 80, 200)]:
        assert len(context[key]) == count
        assert all(len(row['content']) == limit for row in context[key])
        assert set(context[key][0]) == ({'id', 'kind', 'provenance', 'content'} if key == 'canon_facts'
                                        else {'ref', 'content', 'elaborate'})
    assert [row['id'] for row in context['canon_facts'][:2]] == [foundation, regular[-2]]
    assert len(context['summary']) == 10 and all(len(line) == 400 for line in context['summary'])
    assert sum(map(len, context['existence']['open'])) == len(context['world']['contact_note']) == 1000
    assert _raw(directory) == before and store.list_canon('fixture') == facts
    store.costs.flush()
    with store.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM existence_versions').fetchone()[0] == 0
        assert tuple(db.execute('SELECT role,purpose FROM cost_calls ORDER BY id DESC LIMIT 1').fetchone()) == ('steward', 'other')


def test_save_uses_base_and_undo_missing_files_preserves_other_changes(pipeline, partner):
    client, directory = partner
    p, cid = pipeline, 'fixture'
    expression = _yaml(directory)['expression.yaml']
    expression.update(
        items=[{'ref': 'text:1', 'content': '工房で暮らす', 'elaborate': 'keep'}],
        current_life=[{'ref': 'now:1', 'content': '近くの家に暮らす', 'elaborate': 'may_elaborate'}],
    )
    _write(directory / 'expression.yaml', expression)
    originals = _yaml(directory)
    raw_source = {f.name: f.read_bytes() for f in (directory / 'source').iterdir()}
    assert 'world.yaml' not in originals and 'persona.yaml' not in originals
    requests = save_requests(p, ['絵文字なし'], {'first_person': 'ぼく'})
    domain = p.character.model.domains[0]
    with p.store.connect() as db:
        db.execute("INSERT INTO model_versions (character_id,base_version,diff_json,rationale,episode_refs_json,created_at) "
                   "VALUES (?,1,?,'経験','[]',?)", (cid, json.dumps({'changes': [
                       {'collection': 'domains', 'target': domain.id, 'after': {'known': '会話から分かったこと'}}]}), clock.iso()))
        db.execute('INSERT INTO daily_life_state(character_id,foundation_done) VALUES (?,1)', (cid,))
    derived = p.store.current_model(p.character)
    selected = [p.store.add_canon(cid, 'daily_life', line)['id'] for line in ['一人で暮らす', '朝は身体を動かす']]
    unselected = p.store.add_canon(cid, 'daily_life', 'お茶が好き')['id']
    assert client.get('/api/settings').json()['partner_existence_available'] is True
    initial = client.get(URL).json()
    assert initial['version'] == 0 and initial['real_world'] and not initial['can_undo']
    assert client.post(URL + '/undo', json=_stamp(initial)).status_code == 409
    body = _edit(initial, deactivate_canon_ids=selected,
                 revised_items=[{'ref': 'text:1', 'content': '画面の中で暮らす'}],
                 revised_current_life=[{'ref': 'now:1', 'content': '別世界で暮らす'}])
    result = client.put(URL, json=body)
    assert result.status_code == 200, result.text
    saved = result.json()
    assert saved['can_undo'] and not saved['real_world'] and saved['source'] == 'settings'
    assert p.character.world['contact'] == 'C' and p.character.persona.ai_question == 'honest'
    assert client.put(URL, json=body).status_code == 409
    assert client.put(URL, json=_edit(saved, fingerprint=initial['fingerprint'])).status_code == 409
    raw = _yaml(directory)
    assert raw['model.yaml'] == {**originals['model.yaml'], 'summary': body['summary']}
    assert raw['expression.yaml']['voice'] == originals['expression.yaml']['voice']
    assert raw['expression.yaml']['existence']['open'] == originals['expression.yaml']['existence']['open']
    for key in ('items', 'current_life'):
        assert raw['expression.yaml'][key] == [{**expression[key][0], 'content': body[f'revised_{key}'][0]['content']}]
    assert p.store.current_model(p.character).version == derived.version
    assert p.store.current_model(p.character).domains == derived.domains
    assert p.store.current_requests(p.character) == requests
    assert p.store.current_character(p.character).expression.voice.first_person == 'ぼく'
    assert [r['id'] for r in p.store.list_canon(cid)] == [unselected]
    new = p.store.add_canon(cid, 'daily_life', '新しい記録')['id']
    with p.store.connect() as db:
        db.execute("UPDATE canon_facts SET status='deleted' WHERE id=?", (selected[-1],))
        row = db.execute('SELECT * FROM existence_versions').fetchone()
        for name in ('world.yaml', 'persona.yaml'):
            assert json.loads(row['before_json'])[name] == {'existed': False, 'data': None}
            assert json.loads(row['after_json'])[name]['existed']
    response = client.post(URL + '/undo', json=_stamp(saved))
    assert response.status_code == 200, response.text
    restored = response.json()
    assert restored['version'] > saved['version'] and restored['source'] == 'undo'
    assert restored['real_world'] and not restored['can_undo']
    assert _yaml(directory) == originals and p.character.persona is None
    assert p.store.current_model(p.character) == derived and p.store.current_requests(p.character) == requests
    assert [r['id'] for r in p.store.list_canon(cid)] == [selected[0], unselected, new]
    with p.store.connect() as db:
        assert db.execute('SELECT foundation_done FROM daily_life_state').fetchone()[0] == 1
    assert raw_source == {f.name: f.read_bytes() for f in (directory / 'source').iterdir()}


def test_independent_persona_edit_conflicts_and_secrets_are_sanitized(pipeline, partner, monkeypatch):
    client, directory = partner
    private = 'fake-config-secret'
    monkeypatch.setattr(pipeline.client, 'sanitize_text', lambda value: value.replace(private, '[redacted]'))
    _write(directory / 'persona.yaml', {'ai_question': 'playful', 'open_style': 'free'})
    _write(directory / 'world.yaml', {**pipeline.character.world, 'contact_note': private})
    original = client.get(URL).json()
    assert original['contact_note'] == '[redacted]'
    for malformed in [{'being': '   '}, {'contact': 'D'}, {'summary': ['x' * 401]},
                      {'revised_items': [{'ref': 'text:absent', 'content': '修正'}]},
                      {'deactivate_canon_ids': [123456]}]:
        assert client.put(URL, json=_edit(original, **malformed)).status_code == 422
    assert client.post(URL + '/preview', json={'being': 'AI', 'contact': 'A', 'ai_question': 'bad'}).status_code == 422
    result = client.put(URL, json=_edit(original, contact='A', contact_note=private, summary=[private]))
    assert result.status_code == 200, result.text
    saved = result.json()
    assert saved['summary'] == ['[redacted]'] and saved['contact_note'] == '[redacted]'
    assert _yaml(directory)['persona.yaml'] == {'ai_question': 'honest', 'open_style': 'free'}
    with pipeline.store.connect() as db:
        history = db.execute('SELECT before_json,after_json FROM existence_versions').fetchone()
        assert all(private not in snapshot and '[redacted]' in snapshot for snapshot in history)
    assert client.put('/api/persona', json={'ai_question': 'immersive'}).status_code == 200
    assert not client.get(URL).json()['can_undo']
    assert client.post(URL + '/undo', json=_stamp(saved)).status_code == 409
    assert client.post(URL + '/undo', json=_stamp(client.get(URL).json())).status_code == 409


@pytest.mark.parametrize('failure', ['replace', 'load'])
def test_file_failure_rolls_back_sqlite_and_exact_file_bytes(pipeline, partner, monkeypatch, failure):
    client, directory = partner
    old_character = pipeline.character
    original = _raw(directory)
    fact = pipeline.store.add_canon('fixture', 'daily_life', '一人で暮らす')['id']
    state = client.get(URL).json()
    if failure == 'replace':
        real_replace = Path.replace

        def replace(staged, target):
            if staged.name == 'after-model.yaml.tmp':
                raise OSError('simulated replace failure')
            return real_replace(staged, target)

        monkeypatch.setattr(Path, 'replace', replace)
    else:
        def fail_load(*args, **kwargs):
            raise OSError('simulated reload failure')

        monkeypatch.setattr(existence, 'load_character', fail_load)
    result = client.put(URL, json=_edit(state, deactivate_canon_ids=[fact]))
    assert result.status_code == 500
    assert _raw(directory) == original and pipeline.character is old_character
    assert not list(directory.glob('.existence-*.tmp'))
    assert [row['id'] for row in pipeline.store.list_canon('fixture')] == [fact]
    with pipeline.store.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM existence_versions').fetchone()[0] == 0


def test_version_8_store_adds_existence_history_table(tmp_path):
    database = tmp_path / 'upgrade.sqlite3'
    store = Store(database)
    with store.connect() as db:
        db.execute('DROP TABLE existence_versions')
        db.execute('PRAGMA user_version = 8')
    upgraded = Store(database)
    with upgraded.connect() as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == backup.SCHEMA_VERSION
        assert db.execute('SELECT COUNT(*) FROM existence_versions').fetchone()[0] == 0
