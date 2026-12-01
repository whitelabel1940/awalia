import json
from threading import Barrier, Event

import pytest

from cbs.autonomy import Proactive
from cbs.llm import FakeLLMClient, LLMError
from cbs.reveal import inspector_trace
from cbs.runtime import read_prompt
from test_reveal import REQUEST, TRUTH, disclosure, extraction, saved


PASS = {'problems': []}
ASKS = {'past_reference': {'asks_about_past': True}}
DRAFT = '今は連絡を取っていないよ。少し寂しかった。'
SAFE_REPLY = '今でも、思い出すと少し寂しいな。'


def finding(text='今は連絡を取っていないよ。', reason='許可範囲を超えている。'):
    return {'problems': [{'text': text, 'verdict': 'forbidden', 'reason': reason}]}


def step_input(trace, step):
    messages = trace[step]['request']['messages']
    assert len(messages) == 1 and messages[0]['role'] == 'user'
    return json.loads(messages[0]['content'])


@pytest.mark.parametrize('case', ['ordinary', 'no_definitions', 'all_l3'])
def test_only_eligible_turns_get_reveal_check(pipeline, case):
    judge = {}
    if case == 'no_definitions':
        pipeline.character.reveal.secrets.clear()
        judge = ASKS
    elif case == 'all_l3':
        saved(pipeline.store)
        pipeline.character.reveal.gates['L3'] = pipeline.character.reveal.gates['L1']
        judge = REQUEST
    pipeline.client = FakeLLMClient(json_responses=[judge, PASS])
    session = pipeline.store.create_session('fixture')['id']
    result = pipeline.run(session, '聞いてもいい？')
    pipeline.wait_for_steward()
    trace = pipeline.store.get_trace(result['turn_id'])
    secrets = trace['Packet']['output']['secrets']
    assert [secret['allowed_level'] for secret in secrets] == ([3] if case == 'all_l3' else [])
    assert 'Check-Reveal' not in trace
    assert not any(call.get('schema', {}).get('title') == 'RevealCheck' for call in pipeline.client.calls)


def test_reveal_check_runs_in_parallel_and_can_trigger_rewrite(pipeline):
    barrier = Barrier(2)

    class ParallelChecks(FakeLLMClient):
        def generate_json(self, model, system, messages, schema):
            if schema.__name__ in ('Check', 'RevealCheck'):
                barrier.wait(timeout=5)
            return super().generate_json(model, system, messages, schema)

    saved(pipeline.store)
    pipeline.client = ParallelChecks(text_responses=[DRAFT, SAFE_REPLY], json_responses=[REQUEST, PASS, PASS],
                                     reveal_check_responses=[finding(), PASS])
    session = pipeline.store.create_session('fixture')['id']
    result = pipeline.run(session, 'その人と今も話すの？')
    pipeline.wait_for_steward()
    trace = pipeline.store.get_trace(result['turn_id'])
    assert result['assistant_text'] == SAFE_REPLY
    assert trace['Safety']['accepted_check'] == 'Check-2'
    assert trace['Check']['response']['parsed'] == PASS
    assert trace['Check-Reveal']['response']['parsed'] == finding()
    assert trace['Check-2-Reveal']['response']['parsed'] == PASS
    assert trace['Check-Reveal']['state'] == 'completed'
    assert isinstance(trace['Check-Reveal']['latency_ms'], (int, float))
    assert [s['secret_id'] for s in step_input(trace, 'Check-Reveal')['secrets']] == ['secret_lottery']
    assert {'Check-Reveal.llm', 'Check-2-Reveal.llm'} <= {event['name'] for event in trace['Timeline']['events']}


def test_ask_without_selected_secret_rewrites_without_leaking_truth(pipeline):
    saved(pipeline.store)
    reason = f'未開示の理由は {TRUTH["L3"]} にある。'
    pipeline.client = FakeLLMClient(text_responses=[DRAFT, SAFE_REPLY], json_responses=[ASKS, PASS, PASS],
                                     reveal_check_responses=[finding(reason=reason), PASS])
    session = pipeline.store.create_session('fixture')['id']
    result = pipeline.run(session, '昔のことをもう少し聞いてもいい？')
    pipeline.wait_for_steward()
    trace = pipeline.store.get_trace(result['turn_id'])
    assert result['assistant_text'] == SAFE_REPLY
    assert trace['Packet']['input']['reveal_request'] is None
    assert trace['Packet']['output']['secrets'] == step_input(trace, 'Check')['secrets'] == []
    reveal_input = step_input(trace, 'Check-Reveal')
    assert [s['secret_id'] for s in reveal_input['secrets']] == ['secret_lottery', 'secret_delivery']
    assert [s['truth'] for s in reveal_input['secrets']] == [TRUTH, None]
    rewrite = trace['Rewrite']['request']
    feedback = json.loads(rewrite['messages'][-1]['content'].rsplit('\n\n', 1)[-1])
    assert feedback == [{'verdict': 'forbidden', 'reason': read_prompt('rewrite_reveal')}]
    rewrite_json = json.dumps(rewrite, ensure_ascii=False)
    assert reason not in rewrite_json and all(truth not in rewrite_json for truth in TRUTH.values())

    hidden = inspector_trace(trace, spoilers=False)
    response = hidden['Check-Reveal']['response']
    assert all('truth' not in secret for secret in step_input(hidden, 'Check-Reveal')['secrets'])
    assert response['parsed']['problems'][0]['reason'] != reason
    assert response['text'] != trace['Check-Reveal']['response']['text']
    assert TRUTH['L3'] not in json.dumps(hidden, ensure_ascii=False)

    visible = inspector_trace(trace, spoilers=True)
    assert step_input(visible, 'Check-Reveal')['secrets'][0]['truth'] == TRUTH
    assert visible['Check-Reveal']['response']['parsed']['problems'][0]['reason'] == reason
    assert reason in visible['Check-Reveal']['response']['text']


@pytest.mark.parametrize('mode', ['exception', 'invalid_json'])
def test_failed_reveal_check_never_publishes_even_when_main_check_passes(pipeline, mode):
    class FailingRevealCheck(FakeLLMClient):
        def generate_json(self, model, system, messages, schema):
            if schema.__name__ == 'RevealCheck' and mode == 'exception':
                raise LLMError('provider failed', kind='busy', provider='openrouter', status_code=429)
            return super().generate_json(model, system, messages, schema)

    pipeline.client = FailingRevealCheck(text_responses=[DRAFT] * 4, json_responses=[ASKS, *([PASS] * 4)],
                                         reveal_check_responses=[TRUTH['L3']] * 4)
    session = pipeline.store.create_session('fixture')['id']
    events = []
    with pytest.raises(LLMError) as error:
        pipeline.run(session, '昔の話を聞きたい。', event_sink=lambda kind, value: events.append(kind))
    turn, = pipeline.store.history(session)
    trace = pipeline.store.get_trace(turn['id'])
    assert turn['status'] == 'failed' and turn['assistant_text'] is None
    assert 'reply' not in events and 'delta' not in events and 'Extract' not in trace
    assert trace['Safety']['blocked']
    for step in ('Check', 'Check-2', 'Check-3', 'Check-Deflection'):
        assert trace[step]['response']['parsed'] == PASS
        failure = trace[f'{step}-Reveal']
        assert failure['state'] == 'failed' and failure['error'] and failure['warnings']
        assert {'request', 'response', 'latency_ms'} <= failure.keys()
    if mode == 'exception':
        assert error.value.metadata() == {'error_kind': 'busy', 'provider': 'openrouter', 'status_code': 429}
    else:
        assert TRUTH['L3'] not in json.dumps(inspector_trace(trace), ensure_ascii=False)


def test_reveal_input_contains_only_five_fields_and_no_secret_history(pipeline):
    saved(pipeline.store)
    old_truth = '更新前の真相'
    pipeline.store.save_secret('fixture', 'secret_delivery', {**TRUTH, 'L3': old_truth})
    pipeline.store.save_secret('fixture', 'secret_delivery', TRUTH, replace=True, action='set')
    judge = {'past_reference': {'asks_about_past': True, 'targets': [
        {'life_ref': ref, 'aspect': '', 'known': True, 'major': False}
        for ref in ('rel_binder', 'event_exhibit')]}}
    pipeline.client = FakeLLMClient(text_responses=[SAFE_REPLY], json_responses=[judge, PASS])
    session = pipeline.store.create_session('fixture')['id']
    for i in range(5):
        user_text = '超過部分' * 200 + f'質問{i}' if i == 4 else f'質問{i}'
        pipeline.store.add_turn(session, user_text, f'返事{i}', {})
    user_text = '昔はどんな感じだった？'
    result = pipeline.run(session, user_text)
    pipeline.wait_for_steward()
    trace = pipeline.store.get_trace(result['turn_id'])
    payload = step_input(trace, 'Check-Reveal')
    assert set(payload) == {'user_text', 'recent_turns', 'assistant_text', 'secrets', 'life_history'}
    assert payload['user_text'] == user_text and payload['assistant_text'] == SAFE_REPLY
    assert payload['recent_turns'][:2] == [{'user_text': f'質問{i}', 'assistant_text': f'返事{i}'} for i in (2, 3)]
    last_turn = payload['recent_turns'][2]
    assert set(last_turn) == {'user_text', 'assistant_text'} and len(payload['recent_turns']) == 3
    assert last_turn['user_text'].endswith('質問4') and len(last_turn['user_text']) == 500
    assert last_turn['assistant_text'] == '返事4'
    assert len(payload['secrets']) == 2
    assert all(set(s) == {'secret_id', 'life_ref', 'about', 'constraints', 'status', 'allowed_level',
                          'disclosed_level', 'truth'} for s in payload['secrets'])
    assert old_truth not in json.dumps(payload, ensure_ascii=False)
    assert sorted(item['id'] for item in payload['life_history']) == ['event_exhibit', 'rel_binder', 'transition_archive']
    for step in ('Check', 'Extract'):
        assert not any(key.startswith('_') for key in step_input(trace, step))


def test_oversized_draft_is_rewritten_without_checking_a_truncated_version(pipeline):
    pipeline.client = FakeLLMClient(text_responses=['長' * 48_001, SAFE_REPLY], json_responses=[ASKS, PASS, PASS])
    session = pipeline.store.create_session('fixture')['id']
    result = pipeline.run(session, '昔はどんな感じだった？')
    trace = pipeline.store.get_trace(result['turn_id'])
    assert result['assistant_text'] == SAFE_REPLY
    assert trace['Check-Reveal']['state'] == 'failed'
    assert trace['Check-Reveal']['request']['messages'] == []
    assert step_input(trace, 'Check-2-Reveal')['assistant_text'] == SAFE_REPLY


def test_user_only_quote_is_ignored(pipeline):
    user_text = '今も連絡してる？'
    pipeline.client = FakeLLMClient(text_responses=[SAFE_REPLY], json_responses=[ASKS, PASS],
                                     reveal_check_responses=[finding(text=user_text)])
    session = pipeline.store.create_session('fixture')['id']
    result = pipeline.run(session, user_text)
    trace = pipeline.store.get_trace(result['turn_id'])
    assert result['assistant_text'] == SAFE_REPLY and 'Rewrite' not in trace
    assert trace['Check-Reveal']['ignored'] and trace['Check-Reveal']['response']['parsed'] == PASS


def test_recovery_checks_trim_and_deflection_and_deduplicates_findings(pipeline):
    bad = finding()
    pipeline.client = FakeLLMClient(text_responses=[DRAFT, DRAFT, DRAFT, SAFE_REPLY],
                                     json_responses=[ASKS, bad, PASS, PASS, PASS, PASS],
                                     reveal_check_responses=[finding(reason='同じ箇所の別の理由。'), bad, 'invalid', bad, PASS])
    session = pipeline.store.create_session('fixture')['id']
    result = pipeline.run(session, '昔の仲間のことを聞いてもいい？')
    trace = pipeline.store.get_trace(result['turn_id'])
    assert result['assistant_text'] == SAFE_REPLY and trace['Safety']['accepted_check'] == 'Check-Deflection'
    rewrite = trace['Rewrite']['request']['messages'][-1]['content']
    assert json.loads(rewrite.rsplit('\n\n', 1)[-1]) == bad['problems']
    assert step_input(trace, 'Check-Trimmed-Reveal')['assistant_text'] == '少し寂しかった。'
    assert trace['Check-Trimmed-Reveal']['state'] == 'failed'
    assert trace['Check-3-Reveal']['response']['parsed'] == bad
    assert trace['Check-Deflection-Reveal']['response']['parsed'] == PASS


def test_degraded_prejudge_uses_every_secret_at_l0(pipeline):
    saved(pipeline.store)
    pipeline.client = FakeLLMClient(json_responses=['invalid', 'invalid', PASS])
    session = pipeline.store.create_session('fixture')['id']
    result = pipeline.run(session, '教えて。')
    trace = pipeline.store.get_trace(result['turn_id'])
    assert trace['Packet']['output']['judgment_degraded'] and trace['Packet']['output']['secrets'] == []
    secrets = step_input(trace, 'Check-Reveal')['secrets']
    assert [(s['secret_id'], s['allowed_level']) for s in secrets] == [('secret_lottery', 0), ('secret_delivery', 0)]


@pytest.mark.parametrize('disclosed', [False, True])
def test_proactive_reply_checks_selected_secrets(pipeline, disclosed):
    saved(pipeline.store)
    session = pipeline.store.create_session('fixture')['id']
    if disclosed:
        pipeline.client = FakeLLMClient(json_responses=[REQUEST, PASS], extract_responses=[extraction(disclosure())])
        pipeline.run(session, '昔の話を聞かせて。')
        pipeline.wait_for_steward()
    pipeline.client = FakeLLMClient(json_responses=[PASS])
    result = pipeline.proactive_reply(session, Proactive(speak=True, reason='ひと声かける'), Event())
    trace = pipeline.store.get_trace(result['turn_id'])
    assert ('Check-Reveal' in trace) == disclosed
    if disclosed:
        assert step_input(trace, 'Check-Reveal')['user_text'] == ''
