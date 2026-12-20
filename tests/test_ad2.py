"""AD2 request kinds and prompt delivery, with no provider calls."""
import json

import pytest
from fastapi.testclient import TestClient

from cbs import clock
from cbs.daily_life import run_life_activity
from cbs.import_profiles import PastedFacts, review_about, save_about
from cbs.llm import FakeLLMClient
from cbs.llm.openai_client import response_schema
from cbs.note import fill_diaries
from cbs.pipeline import Extract
from cbs.requests import base_state
from cbs.web import create_app
from test_ad1 import apply
from test_diary import memory


BOUNDARY = 'ホラーの話はしないで（本当に苦手なので）'


def request(text, *, quote=None, operation='add', **kwargs):
    return {'quote': quote or text, 'request': {'operation': operation, 'text': text, **kwargs}}


def review(p, facts=(), requests=(), text=None):
    p.client = FakeLLMClient(json_responses=[{'facts': list(facts), 'requests': list(requests)}])
    return review_about(p, text or '。'.join([f['quote'] for f in facts] + [r['quote'] for r in requests]))


def save(p, lines, **fields):
    state = p.store.current_requests(p.character)
    return p.store.save_requests(p.character, {**state['fields'], **fields}, lines,
                                 p.config.requests, state['version'])


def test_legacy_snapshot_noop_and_undo(pipeline):
    p = pipeline
    base = base_state(p.character)
    del base['fields']['user_name']
    legacy_line = {'id': 'old', 'text': '先に結論から', 'source': 'conversation', 'source_turn': 17}
    old = {**base, 'lines': [legacy_line]}
    with p.store.connect() as db:
        version = p.store._request_version(db, p.character, base, old, 'conversation')
        db_version = db.execute('PRAGMA user_version').fetchone()[0]

    expected = {**legacy_line, 'kind': 'prefer'}
    assert p.store.current_requests(p.character)['lines'] == [expected]
    assert save(p, [{'id': 'old', 'text': legacy_line['text']}])['version'] == version
    assert apply(p, [dict(operation='replace', id='old', text=legacy_line['text'],
                         explicit_conflict=True, reason='本人の明言')])[0] == {'applied': [], 'rejected': []}
    # Historical rows stay in their original form.
    with p.store.connect() as db:
        row = db.execute('SELECT state_json, before_json FROM request_versions WHERE id=?', (version,)).fetchone()
        assert json.loads(row['state_json']) == old and json.loads(row['before_json']) == base
    # Restore an actual legacy before_json, with the distinct answer it held.
    changed = {**old, 'lines': [{**legacy_line, 'text': 'まず前置きから'}]}
    with p.store.connect() as db:
        version = p.store._request_version(db, p.character, old, changed, 'settings')
    restored = p.store.save_requests(p.character, {}, [], p.config.requests, version, undo=True)
    assert restored['lines'] == [expected] and restored['fields']['user_name'] == ''
    with p.store.connect() as db:
        undo = db.execute('SELECT state_json FROM request_versions WHERE id=?', (restored['version'],)).fetchone()
        assert json.loads(undo['state_json'])['lines'] == [expected]
        assert db.execute('PRAGMA user_version').fetchone()[0] == db_version


def test_api_legacy_default_limit_kind_and_undo(pipeline, tmp_path):
    p = pipeline
    p.config.requests.max_lines = 2
    app = create_app(p, characters_root=p.characters_root, settings_dir=tmp_path / 'settings', work_root=tmp_path / 'work')
    route = '/api/partner/requests'
    with TestClient(app) as client:
        state = client.get(route).json()
        body = {'version': state['version'], 'fields': state['fields'],
                'lines': [{'text': '結論から'}, {'text': BOUNDARY, 'kind': 'avoid'}]}
        future_kind = {**body, 'lines': [{'text': BOUNDARY, 'kind': 'unknown'}]}
        assert client.put(route, json=future_kind).status_code == 422
        assert client.put(route, json={**body, 'lines': [*body['lines'], {'text': '短く'}]}).status_code == 422
        assert client.get(route).json()['version'] == state['version']
        with pytest.raises(ValueError, match='お願いの種類を確認してください。'):
            save(p, future_kind['lines'])
        response = client.put(route, json=body)
        assert response.status_code == 200
        saved = response.json()
        assert [(line['text'], line['kind']) for line in saved['lines']] == [('結論から', 'prefer'), (BOUNDARY, 'avoid')]
        prefer, avoid = saved['lines']
        # Moving a line with an explicit ID changes its kind, while keeping that ID.
        moved = client.put(route, json={**body, 'version': saved['version'], 'lines': [
            {k: prefer[k] for k in ('id', 'text')}, {'id': avoid['id'], 'text': BOUNDARY}]}).json()
        assert moved['lines'][1]['id'] == avoid['id'] and moved['lines'][1]['kind'] == 'prefer'
        restored = client.post(route + '/undo', json={'version': moved['version']}).json()
        assert restored['lines'] == saved['lines']


@pytest.mark.parametrize('schema', [Extract, PastedFacts])
def test_request_kind_in_strict_schema(schema):
    operation = response_schema('openai', '', schema)['$defs']['RequestOperation']
    kind = operation['properties']['kind']
    assert kind['type'] == 'string' and kind['enum'] == ['prefer', 'avoid']
    assert 'kind' in operation['required']


def test_conversation_add_replace_release_and_notices(pipeline):
    p = pipeline
    add = {'operation': 'add', 'text': BOUNDARY, 'kind': 'avoid'}
    p.client = FakeLLMClient(extract_responses=[{'ledger_updates': [], 'new_canon': [], 'disclosures': [],
                                              'used_memories': [], 'request_operations': [add]}])
    result = p.run(p.store.create_session('fixture')['id'], BOUNDARY)
    p.wait_for_steward()
    added = p.store.current_requests(p.character)
    [line] = added['lines']
    assert (line['text'], line['kind'], line['source_turn']) == (BOUNDARY, 'avoid', result['turn_id'])
    assert p.store.request_notices('fixture')[result['turn_id']] == ['やめてほしいこととして覚えました']

    replace = {'operation': 'replace', 'id': line['id'], 'kind': 'avoid', 'text': '怪談の話も避けて',
               'explicit_conflict': True, 'reason': '本人が避ける範囲を変更した'}
    rejected, _ = apply(p, [{**replace, 'explicit_conflict': False}, {**replace, 'reason': ''},
                            {**add, 'kind': 'unknown'}])
    assert len(rejected['rejected']) == 3 and not rejected['applied']
    changed, turn = apply(p, [replace])
    assert changed['applied'] == [0]
    [changed_line] = p.store.current_requests(p.character)['lines']
    assert changed_line == {**line, 'text': replace['text'], 'source_turn': turn}
    assert p.store.request_notices('fixture')[turn] == ['やめてほしいことを書き換えました']
    assert apply(p, [replace])[0] == {'applied': [], 'rejected': []}
    assert save(p, [{k: changed_line[k] for k in ('id', 'text', 'kind')}])['version'] == changed['version']

    released, turn = apply(p, [{**replace, 'kind': 'prefer', 'text': '怪談の話をしてもよい',
                                'reason': '本人がNG指定を解除した'}])
    [released_line] = p.store.current_requests(p.character)['lines']
    assert (released_line['id'], released_line['kind']) == (line['id'], 'prefer')
    assert p.store.request_notices('fixture')[turn] == ['お願いを書き換えました']
    restored = p.store.save_requests(p.character, {}, [], p.config.requests, released['version'], undo=True)
    assert restored['lines'] == [changed_line]


def test_import_destination_deduplication_and_undo(pipeline):
    p = pipeline
    initial = save(p, [{'text': BOUNDARY}])
    reviewed = review(p, requests=[request(BOUNDARY, kind='avoid'), request(BOUNDARY),
                                  request('ぼく', operation='set_field', field='first_person')])
    assert [item['destination_label'] for item in reviewed['candidates']] == ['やめてほしいこと', 'お願い', '一人称']
    assert p.store.current_requests(p.character) == initial
    save_about(p, reviewed['token'], ['0', '1'])
    state = p.store.current_requests(p.character)
    old, boundary = state['lines']
    assert old == initial['lines'][0] and boundary['kind'] == 'avoid' and boundary['source'] == 'import'
    duplicate = review(p, requests=[request(BOUNDARY, kind='avoid')])
    save_about(p, duplicate['token'], ['0'])
    assert p.store.current_requests(p.character) == state
    p.store.undo_import('fixture', reviewed['token'])
    assert p.store.current_requests(p.character)['lines'] == initial['lines']


def test_legacy_import_undo_survives_later_save_with_kind(pipeline):
    p = pipeline
    reviewed = review(p, requests=[request('先に結論から')])
    save_about(p, reviewed['token'], ['0'])
    state = p.store.current_requests(p.character)
    [imported] = state['lines']
    with p.store.connect() as db:
        db.execute("UPDATE request_versions SET state_json=json_remove(state_json, '$.lines[0].kind') WHERE id=?",
                   (state['version'],))
    updated = save(p, [{'id': imported['id'], 'text': imported['text']}, {'text': BOUNDARY, 'kind': 'avoid'}])
    assert updated['lines'][0] == imported
    p.store.undo_import('fixture', reviewed['token'])
    assert p.store.current_requests(p.character)['lines'] == [updated['lines'][1]]


def test_boundary_reaches_chat_and_check_rewrite(pipeline):
    p = pipeline
    saved = save(p, [{'text': BOUNDARY, 'kind': 'avoid'}])
    p.client = FakeLLMClient(text_responses=['怪談があるよ。', '別の話をしよう。'], json_responses=[{},
        {'problems': [{'text': '怪談があるよ。', 'verdict': 'forbidden', 'reason': 'NG境界の関連話題'}]},
        {'problems': []}])
    result = p.run(p.store.create_session('fixture')['id'], '何か話そう。')
    p.wait_for_steward()
    assert result['assistant_text'] == '別の話をしよう。'
    trace = p.store.get_trace(result['turn_id'])
    for step in ('Actor', 'Check', 'Rewrite', 'Extract'):
        assert_request_context(trace[step]['request']['system'], saved['lines'])
    check = trace['Check']['request']
    assert json.loads(check['messages'][0]['content'])['packet']['partner_requests']['lines'] == saved['lines']
    assert '些細な揺らぎだけで書き直さない' in check['system']


def assert_request_context(system, lines):
    marker = '{"partner_requests":'
    assert system.count(marker) == 1
    context, _ = json.JSONDecoder().raw_decode(system[system.index(marker):])
    assert context['partner_requests']['lines'] == lines
    assert '言い換えや関連話題の持ち出しを避ける' in system


def test_boundary_reaches_autonomy_and_note_voice_calls(pipeline):
    p = pipeline
    saved = save(p, [{'text': BOUNDARY, 'kind': 'avoid'}])
    p.config.autonomy.opening = 'normal'
    p.client = FakeLLMClient(proactive_responses=[{'speak': True, 'reason': '挨拶'}],
                             text_responses=['おはよう。'], json_responses=[{'problems': []}])
    memory(p.store, '2026-12-12')
    with clock.at('2026-12-13 23:00'):
        assert p.proactive(p.store.create_session('fixture')['id'])['speak']
        p.wait_for_steward()
        day = clock.day(clock.now())
        assert run_life_activity(p, 'daily_life', day, 22, clock.parse('2026-12-13 19:00'))
        assert run_life_activity(p, 'self_reflection', day, -1, clock.day_start(clock.now()))
        fill_diaries(p)
    calls = p.client.calls
    for title in ('Proactive', 'DailyLifeFoundation', 'DailyLifeEvent', 'SelfReflection', 'InnerUpdate',
                  'DiaryEntry', 'Monologue', 'VoiceCheck'):
        matching = [call for call in calls if call.get('schema', {}).get('title') == title]
        assert matching, title
        for call in matching:
            assert_request_context(call['system'], saved['lines'])
            if title == 'VoiceCheck':
                assert json.loads(call['messages'][0]['content'])['packet']['partner_requests']['lines'] == saved['lines']
