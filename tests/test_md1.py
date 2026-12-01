"""MD1 model health and settings use scripted calls only."""
import json
import tomllib

import pytest
from fastapi.testclient import TestClient

from cbs.config import AdvancedPreset, ModelCandidate, load_config
from cbs.costs import bind
from cbs.llm import FakeLLMClient, LLMError
from cbs.llm.errors import failure_notice, provider_error
from cbs.llm.failures import FailureState
from cbs.store import Store
from cbs.web import create_app


def model_error(provider=None, model=None):
    return LLMError('safe', kind='model', provider=provider, status_code=404, model=model)


def test_error_model_metadata_and_notice():
    expected = {'error_kind': 'model', 'status_code': 404, 'provider': 'openrouter'}
    for value in (None, '', 123):
        error = model_error('openrouter', value)
        assert error.model is None and error.metadata() == expected and error.trace == expected
        assert '設定しているモデルは、' in failure_notice(error)['message']
    raw = 'openrouter/vendor/Mixed-Case:free'
    error = provider_error(model_error(model=raw), 'openrouter', trace={'attempt': 2})
    assert error.metadata() == {**expected, 'error_model': raw}
    assert error.trace == {'attempt': 2, **error.metadata()}
    notice = failure_notice(error, 'ソラ', banner=True)
    assert notice['model'] == raw
    assert notice['message'].startswith('ソラが話せない状態です: 設定しているモデル（vendor/Mixed-Case:free）')
    assert '提供が終わったか、このキーでは使えない状態です' in notice['message']
    assert notice['link'] == {'url': '#settings/ai', 'label': '設定の「AI と費用」を開く'}
    assert '（vendor/Mixed-Case:free）' in failure_notice(model_error(model=raw))['message']


def test_raw_models_survive_reopen_and_only_the_same_model_clears_them(store, tmp_path):
    cfg = load_config(data_dir=tmp_path)
    cfg.llm.provider = 'openrouter'
    actor, judge = 'vendor/Retired:free', 'openrouter/vendor/judge'
    cfg.models.actor, cfg.models.judge = actor, judge
    alias = 'openrouter/' + actor
    cfg.simple.actor_candidates = []
    cfg.advanced.presets = [AdvancedPreset(id='alias', label='同じ行き先', models=cfg.models.model_copy(update={'actor': alias}))]
    client = bind(FakeLLMClient(error_responses=[model_error()],
        text_responses=['fail', 'judge succeeds', 'alias succeeds', 'actor succeeds']), store, cfg)
    with pytest.raises(LLMError) as caught:
        client.generate_text(actor, '', [])
    assert caught.value.trace == {
        'error_kind': 'model', 'status_code': 404, 'provider': 'openrouter', 'error_model': actor}
    with store.connect() as db:
        assert db.execute('SELECT * FROM llm_failures').fetchall() == []
    reopened = FailureState(Store(store.path))
    assert reopened.models == {actor}
    client.generate_text(judge, '', [])
    client.generate_text(model=alias, system='', messages=[])
    [failure] = reopened.unavailable_models(cfg)
    assert failure['model'] == actor and failure['suggestions'] == []
    replacement = cfg.model_copy(deep=True)
    replacement.models.actor = alias
    assert reopened.unavailable_models(replacement) == []
    assert reopened.notices('ソラ', replacement) == []
    client.generate_text(actor, '', [])
    assert client.failures.models == set()
    assert reopened.unavailable_models(cfg) == []


def test_default_embedding_and_provider_key_change(store, tmp_path):
    cfg = load_config(data_dir=tmp_path)
    cfg.models.embedding = 'Embedding-Raw'
    client = bind(FakeLLMClient(error_responses=[model_error()]), store, cfg)
    with pytest.raises(LLMError) as caught:
        client.embed(['sample'])
    assert caught.value.model == cfg.models.embedding
    state = client.failures
    raw = 'openrouter/vendor/retired'
    state.record('openrouter', model_error('openrouter', raw), model='openrouter/vendor/other')
    state.record('openrouter', LLMError('safe', kind='balance', status_code=402))
    assert [item['kind'] for item in state.notices('ソラ')] == ['balance', 'model', 'model']
    assert state.models == {cfg.models.embedding, raw}
    state.forget('openrouter')
    assert state.models == FailureState(store).models == {cfg.models.embedding}
    assert [item['model'] for item in state.notices('ソラ')] == [cfg.models.embedding]
    client.embed(['sample'])
    assert state.notices('ソラ') == []


def test_banner_and_settings_show_current_roles(store, tmp_path):
    cfg = load_config(data_dir=tmp_path)
    cfg.llm.mode = 'advanced'
    roles = {'actor': '会話', 'judge': '返事の確認', 'steward': '記憶の整理', 'embedding': '記憶の検索',
             'research': '調べ物', 'vision': '写真を見る', 'stt': '声で入力'}
    state = FailureState(store)
    configured = {role: f'openrouter/vendor/{role}' for role in roles}
    cfg.models = cfg.models.model_copy(update=configured)
    for model in [*configured.values(), 'openrouter/vendor/unused']:
        state.record('openrouter', model_error('openrouter', model))
    state.record('openrouter', LLMError('safe', kind='balance', status_code=402))
    notices = state.notices('ソラ', cfg)
    assert [item['kind'] for item in notices] == ['balance', 'model', 'model']
    assert [item['model'] for item in notices[1:]] == [configured['actor'], configured['judge']]
    settings = {item['model']: item for item in state.unavailable_models(cfg)}
    assert set(settings) == set(configured.values())
    for role, model in configured.items():
        item = settings[model]
        assert item['roles'] == [role] and item['role_labels'] == [roles[role]]
        assert item['provider'] == 'openrouter' and item['status_code'] == 404
        assert item['embedding_reindex_note'] == (role == 'embedding')
        assert item['action_kind'] == 'wizard'
        if role in ('embedding', 'research', 'vision', 'stt'):
            assert item['suggestions'] == []
    cfg.models.vision = cfg.models.actor
    settings = {item['model']: item for item in state.unavailable_models(cfg)}
    assert configured['vision'] not in settings
    assert settings[cfg.models.actor]['role_labels'] == ['会話', '写真を見る']


def test_candidates_prioritize_provider_and_keep_passed_config_order(store, tmp_path):
    cfg = load_config(data_dir=tmp_path)
    cfg.llm.mode = 'simple'
    retired = 'openrouter/vendor/retired'
    cfg.models.actor = retired
    options = [('anthropic/claude-first', 'passed'), (retired, 'passed'),
               ('openrouter/vendor/failed', 'failed'), ('openrouter/vendor/pending', 'pending'),
               ('openrouter/vendor/first', 'passed'), ('openai/gpt-first', 'passed')]
    cfg.simple.actor_candidates = [ModelCandidate(model=model, label=model.rsplit('/', 1)[-1],
        description='', input_usd=0, output_usd=0, status=status) for model, status in options]
    cfg.advanced.presets = [AdvancedPreset(id=id_, label=id_, models=cfg.models.model_copy(update={
        'actor': f'openrouter/vendor/{id_}'})) for id_ in ('pending', 'failed', 'second', 'third')]
    state = FailureState(store)
    state.record('openrouter', model_error('openrouter', retired))
    [item] = state.unavailable_models(cfg)
    assert item['action_kind'] == 'switch_simple_actor'
    assert item['suggestions'] == [
        {'model': 'openrouter/vendor/first', 'label': 'first'},
        {'model': 'openrouter/vendor/second', 'label': 'vendor/second'},
    ]
    assert '近い候補: first、vendor/second' in state.notices('ソラ', cfg)[0]['message']


@pytest.mark.parametrize('stream', [False, True])
def test_chat_failure_keeps_settings_until_user_switches(pipeline, tmp_path, stream):
    settings_dir = tmp_path / 'settings'
    app = create_app(pipeline, settings_dir=settings_dir, work_root=tmp_path / 'work')
    sid = pipeline.store.create_session('fixture')['id']
    web = TestClient(app)
    retired = 'openrouter/vendor/retired'
    assert web.put('/api/settings', json={'llm': {'mode': 'simple'}, 'simple': {'actor': retired}}).status_code == 200
    path = settings_dir / 'settings.toml'
    saved = path.read_bytes()
    config = pipeline.config.models.model_dump()
    pipeline.client = bind(FakeLLMClient(error_responses=[None, model_error()]), pipeline.store, pipeline.config)
    result = web.post(f'/api/sessions/{sid}/messages' + ('/stream' if stream else ''),
                      json={'content': '失敗してもモデルは同じ'})
    if stream:
        events = {frame.splitlines()[0]: json.loads(frame.split('data: ', 1)[1])
                  for frame in result.text.strip().split('\n\n') if frame.startswith('event: ')}
        notice = events['event: error']
        assert events['event: llm_failures']['notices'][0]['model'] == retired
    else:
        assert result.status_code == 502
        notice = result.json()
    assert notice['kind'] == 'model' and notice['link']['url'] == '#settings/ai'
    assert path.read_bytes() == saved and pipeline.config.models.model_dump() == config
    [banner] = web.get('/api/llm/failures').json()['notices']
    assert banner['model'] == retired and '近い候補' in banner['message']
    [item] = web.get('/api/settings').json()['unavailable_models']
    assert item['model'] == retired and item['action_kind'] == 'switch_simple_actor'
    chosen = item['suggestions'][0]['model']
    response = web.put('/api/settings', json={'simple': {'actor': chosen}})
    assert response.status_code == 200 and response.json()['unavailable_models'] == []
    assert web.get('/api/llm/failures').json()['notices'] == []
    assert pipeline.config.models.actor == chosen and pipeline.store.llm_failures.models == {retired}


def test_simple_default_reset_and_key_change(pipeline, tmp_path):
    settings_dir = tmp_path / 'settings'
    web = TestClient(create_app(pipeline, settings_dir=settings_dir, work_root=tmp_path / 'work'))
    actor, judge = 'openrouter/vendor/custom-actor', 'openrouter/vendor/custom-judge'
    assert web.put('/api/settings', json={'llm': {'mode': 'simple'}, 'simple': {'actor': actor, 'judge': judge}}).status_code == 200
    state = pipeline.store.llm_failures
    state.record('openrouter', model_error('openrouter', judge))
    [item] = web.get('/api/settings').json()['unavailable_models']
    assert item['action_kind'] == 'reset_simple_defaults'
    default = pipeline.config.simple.models['judge']
    assert any(option['model'] == default for option in item['suggestions'])
    response = web.put('/api/settings', json={'simple': {'judge': None}})
    assert response.status_code == 200 and response.json()['unavailable_models'] == []
    assert pipeline.config.models.actor == actor and pipeline.config.models.judge == default
    assert 'judge' not in tomllib.loads((settings_dir / 'settings.toml').read_text(encoding='utf-8'))['simple']
    state.record('openrouter', model_error('openrouter', default))
    [item] = web.get('/api/settings').json()['unavailable_models']
    assert item['roles'] == ['judge', 'steward'] and item['action_kind'] == 'update_or_wizard'
    assert web.put('/api/settings/keys', json={'provider': 'openrouter', 'key': ''}).status_code == 200
    assert state.models == set()
    assert web.get('/api/settings').json()['unavailable_models'] == []


def test_setup_failure_uses_candidate_config_for_notice(pipeline, tmp_path):
    pipeline.client = bind(FakeLLMClient(error_responses=[model_error('openrouter')]),
                           pipeline.store, pipeline.config)
    web = TestClient(create_app(pipeline, settings_dir=tmp_path / 'settings', work_root=tmp_path / 'work'))
    retired = 'openrouter/vendor/retired'
    response = web.post('/api/settings/connection',
                        json={'settings': {'llm': {'mode': 'simple'}, 'simple': {'actor': retired}}})
    assert response.status_code == 422
    notice = response.json()
    assert notice['model'] == retired and notice['link']['url'] == '#settings/ai'
    assert '近い候補' in notice['message']
