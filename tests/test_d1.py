import json

import pytest

from cbs.config import load_config
from cbs.decision import prejudge, questions_for, skip_reason
from cbs.llm import FakeLLMClient, RoutingLLMClient
from cbs.llm.decision import DecisionError, decode


def answers(questions, selected=None, **usage):
    selected = selected or {}
    out = {}
    for name, q in questions.items():
        if q['type'] == 'noul':
            out[name] = {'type': 'noul', 'noul': int(selected.get(name, False))}
        else:
            labels = list(q['criteria']) if q['type'] == 'choice' else list(map(str, range(len(q['criteria']))))
            value = selected.get(name, 'none' if 'none' in labels else 'no' if 'no' in labels else labels[0])
            out[name] = {'type': q['type'], 'probabilities': {k: int(k == value) for k in labels}}
            if q['type'] == 'choice':
                out[name]['choice'] = value
    return {'answers': out, 'usage': usage}


def context():
    return {'domains': [{'id': 'd', 'status': 'open'}], 'signatures': [{'id': 's', 'when': 'test'}],
            'secrets': [{'id': 'secret', 'about': 'test'}], 'life_history_elements': [{'id': 'life'}],
            'candidate_memories': [{'ref': 'fact:1', 'private': True}, {'ref': 'memory:2'}]}


@pytest.mark.parametrize('past', [False, True])
def test_assembly_and_conditional_past(pipeline, past):
    ctx = context()
    ctx['life_history_elements'] = [{'id': ref} for ref in (
        'unknown-important', 'unselected', 'known-detail', 'known-important', 'unknown-detail')]
    q = questions_for(ctx)
    assert q['domain_0']['instructions'] == 'domains_touched: d '
    assert 'memory_0_private_topic_current' in q and 'memory_1_private_topic_current' not in q
    client = FakeLLMClient(decision_responses=[answers(q, {
        'emotional_weight': '2', 'user_disclosure': True, 'asks_about_past': past,
        'domain_0': 'direct', 'signature_0': True, 'reveal_secret': 'secret', 'reveal_manner': 'sincere',
        'past_0': 'unknown_major', 'past_1': 'none', 'past_2': 'known_minor',
        'past_3': 'known_major', 'past_4': 'unknown_minor',
        'memory_0_relevant_now': 'yes', 'memory_0_private_topic_current': 'yes'})])
    metadata = {}
    result = prejudge(client, pipeline.config, 'system', [{'role': 'user', 'content': json.dumps(ctx)}], metadata)
    j = result.parsed
    assert j.emotional_weight == 'high' and j.user_disclosure == 'yes'
    assert j.domains_touched[0].id == 'd' and j.signatures_relevant == ['s']
    assert j.reveal_request.secret_id == 'secret' and j.reveal_request.manner == 'sincere'
    assert j.memory_use[0].private_topic_current == 'yes' and j.memory_use[1].private_topic_current == 'no'
    assert not any(c.get('schema', {}).get('title') == 'PastReference' for c in client.calls)
    assert 'past_reference' not in metadata
    assert j.past_reference.asks_about_past is past
    if past:
        assert [t.model_dump() for t in j.past_reference.targets] == [
            {'life_ref': 'unknown-important', 'aspect': '', 'known': False, 'major': True},
            {'life_ref': 'known-detail', 'aspect': '', 'known': True, 'major': False},
            {'life_ref': 'known-important', 'aspect': '', 'known': True, 'major': True},
            {'life_ref': 'unknown-detail', 'aspect': '', 'known': False, 'major': False}]
    else:
        assert j.past_reference.targets == []
    assert 'original_messages' not in json.dumps(metadata) and 'request' not in metadata


@pytest.mark.parametrize('elements', [[{'id': 'life'}], []])
def test_past_question_without_selected_targets(pipeline, elements):
    ctx = context()
    ctx['life_history_elements'] = elements
    q = questions_for(ctx)
    client = FakeLLMClient(decision_responses=[answers(q, {'asks_about_past': True})])
    result = prejudge(client, pipeline.config, 'system', [{'role': 'user', 'content': json.dumps(ctx)}],
                      {}, past_text='legacy D2 prompt')
    assert result.parsed.past_reference.model_dump() == {'asks_about_past': True, 'targets': []}


def test_probe_describes_past_targets_with_and_without_aspect(character):
    from cbs.probe import describe

    trace = {'Packet': {'input': {'past_reference': {'targets': [
        {'life_ref': 'life1', 'aspect': '', 'known': False, 'major': True},
        {'life_ref': 'life2', 'aspect': '口癖', 'known': False, 'major': False},
    ]}}}}
    assert describe(trace, character.model)['past'] == 'life1［未知・重要］<br>life2／口癖［未知］'


@pytest.mark.parametrize('failure', [TimeoutError(), ConnectionError(), DecisionError('http', status=503), {'answers': {}}])
def test_pipeline_fallback(pipeline, failure):
    pipeline.config.models.decision = 'openrouter/google/gemini-decision-2'
    pipeline.client = FakeLLMClient(decision_responses=[failure], json_responses=[{'user_disclosure': 'yes'}, {'problems': []}])
    result = pipeline.run(pipeline.store.create_session('fixture')['id'], 'hello')
    pipeline.wait_for_steward()
    trace = pipeline.store.get_trace(result['turn_id'])
    assert trace['Pre-Judge']['used'] == 'judge'
    assert trace['Pre-Judge']['decision']['failure_kind'] in ('timeout', 'transport', 'http', 'answer_names')
    assert trace['Packet']['input']['user_disclosure'] == 'yes'
    assert trace['Pre-Judge']['decision']['request_count'] >= 1
    assert all('latency_ms' in b for b in trace['Pre-Judge']['decision']['batches'])


def test_zdr_skips_decision(pipeline):
    pipeline.config.models.decision = 'openrouter/google/gemini-decision-1'
    pipeline.config.llm.zdr_only = True
    pipeline.client = FakeLLMClient(decision_responses=[AssertionError('must not call')])
    result = pipeline.run(pipeline.store.create_session('fixture')['id'], 'hello')
    pipeline.wait_for_steward()
    trace = pipeline.store.get_trace(result['turn_id'])['Pre-Judge']
    assert trace['used'] == 'judge' and 'zdr_only' in trace['decision']['skip_reason']
    assert len(pipeline.client.decision_responses) == 1
    assert 'zdr_only' in skip_reason(pipeline.config)
    route = RoutingLLMClient(pipeline.config)
    with pytest.raises(DecisionError) as exc:
        route.decide(pipeline.config.models.decision, '{}', {'q': {'type': 'noul'}})
    assert exc.value.trace['failure_kind'] == 'zdr_only'


@pytest.mark.parametrize('model,count,expected', [
    ('openrouter/google/gemini-decision-2', 153, [153]),
    ('openrouter/google/gemini-decision-2', 1001, [1000, 1]),
    ('gemini/gemini-decision-2', 1001, [1000, 1]),
])
def test_batches_and_accounting(pipeline, model, count, expected):
    from cbs.costs import bind
    from cbs.llm.cost import for_step
    q = {f'q{i}': {'type': 'noul'} for i in range(count)}
    items = list(q.items())
    responses = []
    index = 0
    for size in expected:
        responses.append(answers(dict(items[index:index+size]), input_tokens=100, total_input_tokens=100, cost=.02))
        index += size
    client = bind(FakeLLMClient(decision_responses=responses), pipeline.store, pipeline.config)
    result = for_step(client, 'pre_judge', 'chat').decide(model, '{}', q)
    assert result.trace()['request_count'] == len(expected)
    assert [len(b['questions']) for b in result.batches] == expected
    assert len(result.values) == count
    client.costs.flush()
    with pipeline.store.connect() as db:
        row = db.execute('SELECT role,purpose,usd,input_tokens FROM cost_calls WHERE model=?', (model,)).fetchone()
    assert row['role'] == 'pre_judge' and row['purpose'] == 'chat'
    assert row['input_tokens'] == len(expected)*100
    assert row['usd'] == pytest.approx(.02*len(expected) if model.startswith('openrouter') else len(expected)*100*.1/1e6)


def test_gemini_decision_2_cost(pipeline):
    from cbs.costs import estimate

    counts, usd = estimate('gemini', 'gemini/gemini-decision-2',
                           {'input_tokens': 1_000_000, 'output_tokens': 500}, pipeline.config.costs)
    assert counts == (1_000_000, 500, 0, 0)
    assert usd == pytest.approx(0.10)


@pytest.mark.parametrize('answer', [None, {'type': 'noul', 'noul': True}, {'type': 'noul', 'noul': float('nan')},
                                   {'type': 'noul', 'noul': 1.01}, {'type': 'choice', 'probabilities': {}}])
def test_invalid_noul(answer):
    with pytest.raises(DecisionError):
        decode({'type': 'noul'}, answer)


@pytest.mark.parametrize('prob,choice', [({'a': .2}, 'a'), ({'a': .2,'b': .2}, 'a'),
                                      ({'a': True,'b': 0}, 'a'), ({'a': .2,'b': .8}, 'a'),
                                      ({'a': float('inf'),'b': 0}, 'a')])
def test_invalid_probabilities(prob, choice):
    with pytest.raises(DecisionError):
        decode({'type': 'choice', 'criteria': {'a': '', 'b': ''}},
               {'type': 'choice', 'choice': choice, 'probabilities': prob})


def test_tied_choice():
    assert decode({'type': 'choice', 'criteria': {'a': '', 'b': ''}},
                  {'type': 'choice', 'choice': 'b', 'probabilities': {'a': .5, 'b': .5}}) == 'b'


@pytest.mark.parametrize('preset', ['mixed', 'gemini', 'recommended_direct', 'claude', 'openai'])
def test_legacy_settings(tmp_path, preset):
    from cbs.web.settings_api import toml_text
    cfg = load_config(data_dir=tmp_path)
    models = next(p.models.model_dump(exclude={'decision'}) for p in cfg.advanced.presets if p.id == preset)
    (tmp_path/'settings.toml').write_text(toml_text({'models': models}), encoding='utf-8')
    reread = load_config(data_dir=tmp_path)
    expected = next(p.models.decision for p in cfg.advanced.presets if p.id == preset)
    assert reread.models.decision == expected
    models['actor'] += '-custom'
    (tmp_path/'settings.toml').write_text(toml_text({'models': models}), encoding='utf-8')
    assert load_config(data_dir=tmp_path).models.decision == ''
    models['decision'] = ''
    (tmp_path/'settings.toml').write_text(toml_text({'models': models}), encoding='utf-8')
    assert load_config(data_dir=tmp_path).models.decision == ''


@pytest.mark.parametrize('mode', ['simple', 'advanced'])
def test_load_config_migrates_decision_1(tmp_path, mode):
    from cbs.web.settings_api import toml_text

    old_openrouter = 'openrouter/google/gemini-decision-1'
    old_gemini = 'gemini/gemini-decision-1'
    settings = tmp_path / 'settings.toml'
    contents = toml_text({
        'llm': {'mode': mode, 'zdr_only': True, 'advanced_models': {'decision': old_openrouter}},
        'models': {'decision': old_gemini},
        'simple': {'decision': old_openrouter, 'models': {'decision': old_openrouter}},
    })
    settings.write_text(contents, encoding='utf-8')

    config = load_config(data_dir=tmp_path)
    assert config.models.decision == ('openrouter/google/gemini-decision-2' if mode == 'simple' else 'gemini/gemini-decision-2')
    assert config.llm.advanced_models['decision'] == 'openrouter/google/gemini-decision-2'
    assert config.simple.decision == config.simple.models['decision'] == 'openrouter/google/gemini-decision-2'
    assert config.llm.zdr_only
    assert settings.read_text(encoding='utf-8') == contents


@pytest.mark.parametrize('value', ['openai/gemini-decision-2','local/model','gemini/wrong','openrouter/gemini-decision-2'])
def test_invalid_config(pipeline, tmp_path, value):
    from cbs.web.settings_api import settings_candidate
    with pytest.raises(ValueError):
        settings_candidate(pipeline.config, {'models': {'decision': value}}, tmp_path)


def test_disabled_config_and_connection(pipeline, tmp_path):
    from cbs.web.settings_api import settings_candidate
    from shared_helpers import api
    for value in ('', None, 'gemini/gemini-decision-2', 'openrouter/google/gemini-decision-2',
                  'gemini/gemini-decision-1', 'openrouter/google/gemini-decision-1'):
        new = settings_candidate(pipeline.config, {'llm': {'mode':'advanced'}, 'models': {'decision':value}}, tmp_path)
        assert new.models.decision == ('' if value is None else value)
    web = api(pipeline, tmp_path)
    disabled = web.put('/api/settings', json={'llm': {'mode':'advanced'}, 'models': {'decision':None}})
    assert disabled.status_code == 200
    assert load_config(data_dir=tmp_path/'settings').models.decision == ''
    result = web.post('/api/settings/connection', json={'settings': {'llm': {'mode':'advanced'}, 'models': {'decision':'gemini/gemini-decision-2'}}})
    assert result.status_code == 200
    assert len([c for c in pipeline.client.calls if c.get('role') == 'decision']) == 1
    pipeline.client.decision_responses = [TimeoutError('sensitive exception must not escape')]
    result = web.post('/api/settings/connection', json={'settings': {'models': {'decision':'gemini/gemini-decision-2'}}})
    assert result.status_code == 422 and 'sensitive' not in result.text


def test_legacy_custom_simple(tmp_path):
    # Simple mode always has the OpenRouter key, so a different conversation model still gets the Decision route.
    (tmp_path/'settings.toml').write_text('[llm]\nmode="simple"\n[simple]\nactor="openrouter/custom/model"\n', encoding='utf-8')
    assert load_config(data_dir=tmp_path).models.decision == 'openrouter/google/gemini-decision-2'


@pytest.mark.parametrize('value', ['', None, 'openrouter/google/gemini-decision-2'])
def test_simple_decision_save_and_reload(pipeline, tmp_path, value):
    import tomllib
    from cbs.config import apply_llm_mode
    from shared_helpers import api

    advanced = pipeline.config.llm.advanced_models['decision']
    web = api(pipeline, tmp_path)
    response = web.put('/api/settings', json={'llm': {'mode': 'simple'}, 'simple': {'decision': value}})
    assert response.status_code == 200
    expected = value or ''
    assert response.json()['simple']['decision'] == expected
    assert web.get('/api/settings').json()['simple']['decision'] == expected
    assert pipeline.config.models.decision == expected
    settings = tmp_path / 'settings'
    assert tomllib.loads((settings / 'settings.toml').read_text(encoding='utf-8'))['simple']['decision'] == expected
    reloaded = load_config(data_dir=settings)
    assert reloaded.simple.decision == expected
    assert apply_llm_mode(reloaded).models.decision == expected
    assert reloaded.llm.advanced_models['decision'] == advanced


@pytest.mark.parametrize('zdr', [False, True])
@pytest.mark.parametrize('decision', ['', 'openrouter/google/gemini-decision-2'])
def test_simple_decision_connection_and_reply(pipeline, tmp_path, decision, zdr):
    from shared_helpers import api

    web = api(pipeline, tmp_path)
    settings = {'llm': {'mode': 'simple', 'zdr_only': zdr}, 'simple': {'decision': decision}}
    assert web.post('/api/settings/connection', json={'settings': settings}).status_code == 200
    assert sum(c.get('role') == 'decision' for c in pipeline.client.calls) == int(bool(decision))
    assert web.put('/api/settings', json=settings).status_code == 200
    assert pipeline.config.models.decision == decision
    pipeline.client = AnsweringFake(json_responses=[{'problems': []}]) if decision else FakeLLMClient()
    result = pipeline.run(pipeline.store.create_session('fixture')['id'], 'hello')
    pipeline.wait_for_steward()
    assert pipeline.store.get_trace(result['turn_id'])['Pre-Judge']['used'] == ('decision' if decision else 'judge')
    assert any(c.get('role') == 'decision' for c in pipeline.client.calls) == bool(decision)


def test_simple_decision_rejects_other_models(pipeline, tmp_path):
    from cbs.config import SimpleConfig
    from shared_helpers import api

    web = api(pipeline, tmp_path)
    for model in ('gemini/gemini-decision-2', 'openrouter/google/gemini-decision-1', 'openrouter/google/another-model', ' '):
        with pytest.raises(ValueError):
            SimpleConfig(decision=model)
        settings = {'llm': {'mode': 'simple'}, 'simple': {'decision': model}}
        assert web.put('/api/settings', json=settings).status_code == 422
        assert web.post('/api/settings/connection', json={'settings': settings}).status_code == 422


class AnsweringFake(FakeLLMClient):
    def decide(self, model, input_text, questions):
        # Generate finite scripted answers from the actual candidate names, not semantics.
        self.decision_responses = [answers(questions, user_disclosure=True)]
        return super().decide(model, input_text, questions)


def test_pipeline_uses_decision_and_omits_body(pipeline):
    pipeline.config.models.decision = 'openrouter/google/gemini-decision-2'
    pipeline.client = AnsweringFake(json_responses=[{'problems': []}])
    result = pipeline.run(pipeline.store.create_session('fixture')['id'], 'hello')
    pipeline.wait_for_steward()
    trace = pipeline.store.get_trace(result['turn_id'])['Pre-Judge']
    assert trace['used'] == 'decision' and trace['decision']['question_count'] > 5
    # The judge's own input stays (a later replay re-asks the judge); the Decision wrapper does not.
    assert trace['request']['system'] and trace['request']['messages']
    assert 'original_system' not in json.dumps(trace)
    assert not any(c.get('schema', {}).get('title') == 'PreJudge' for c in pipeline.client.calls)


def test_proactive_bypasses_decision(pipeline):
    from threading import Event
    from cbs.autonomy import Proactive
    pipeline.config.models.decision = 'openrouter/google/gemini-decision-2'
    pipeline.client = FakeLLMClient(decision_responses=[AssertionError('must not call')], json_responses=[{'problems': []}])
    result = pipeline.proactive_reply(pipeline.store.create_session('fixture')['id'],
                                      Proactive(speak=True, reason='test'), Event())
    pipeline.wait_for_steward()
    assert result and len(pipeline.client.decision_responses) == 1


@pytest.mark.parametrize('model,count,expected,zdr_modes', [
    ('openrouter/google/gemini-decision-2', 153, [153], [False, True, False]),
    ('openrouter/google/gemini-decision-2', 1001, [1000, 1], [True]),
    ('gemini/gemini-decision-2', 1, [1], [True]),
    ('openrouter/google/gemini-decision-1', 1, [1], [False]),
    ('gemini/gemini-decision-1', 1, [1], [True]),
])
def test_request_shapes_and_no_credentials_in_trace(pipeline, model, count, expected, zdr_modes, monkeypatch):
    import httpx
    import ssl

    class HTTPFake(FakeLLMClient):
        def post(self, endpoint, *, headers, json):
            self.calls.append({'endpoint': endpoint, 'headers': headers, 'json': json})
            return httpx.Response(200, json=answers(json['questions'], total_input_tokens=12, input_tokens=12, cost=.01))

    fake = HTTPFake()
    captured = {}
    def http_client(**options):
        captured.update(options)
        return fake
    monkeypatch.setattr(httpx, 'Client', http_client)
    config = pipeline.config
    config.models.decision = model
    config.llm.tls_strict = False
    provider, bare_model = model.split('/', 1)
    route = RoutingLLMClient(config, credentials={provider: 'synthetic-memory-only'})
    q = {f'q{i}': {'type': 'noul', 'instructions': 'test'} for i in range(count)}
    state = '{"original_messages": []}'
    for zdr in zdr_modes:
        config.llm.zdr_only = zdr
        assert skip_reason(config) is None
        fake.calls.clear()
        result = route.decide(model, state, q)
        assert captured['verify'].check_hostname
        assert not captured['verify'].verify_flags & ssl.VERIFY_X509_STRICT
        assert captured['follow_redirects'] is False
        assert result.trace()['request_count'] == len(expected)
        assert sorted(len(call['json']['questions']) for call in fake.calls) == sorted(expected)
        assert set(result.values) == set(q)
        for call in fake.calls:
            batch = {name: q[name] for name in call['json']['questions']}
            if provider == 'gemini':
                assert call['endpoint'] == 'https://generativelanguage.googleapis.com/v1beta/decisions'
                assert call['headers'] == {'x-goog-api-key': 'synthetic-memory-only'}
                assert call['json'] == {'model': bare_model, 'input': state, 'questions': batch}
            else:
                assert call['endpoint'] == 'https://openrouter.ai/api/v1/decisions'
                assert call['headers'] == {'Authorization': 'Bearer synthetic-memory-only'}
                payload = {'model': bare_model, 'state': json.loads(state), 'questions': batch}
                if zdr:
                    payload['provider'] = {'zdr': True}
                assert call['json'] == payload
        trace = json.dumps(result.trace())
        assert 'synthetic-memory-only' not in trace and 'original_messages' not in trace
