import json

import pytest
import yaml
from pydantic import ValidationError

from cbs.bootstrap_schema import Gates, SeedSecret
from cbs.character import RevealDefinition, RevealGate, SecretDefinition, load_character
from cbs.llm import FakeLLMClient
from cbs.reveal import allowed_level, secret_states
from test_bootstrap import bootstrap, minimal_input, package_data
from test_reveal import EMPTY, REQUEST, TRUTH, disclosure, extraction, saved


THRESHOLDS = {
    'light': ((1, 1, 0), (3, 2, 1)),
    'normal': ((3, 2, 1), (6, 4, 2)),
    'deep': ((4, 3, 1), (7, 5, 2)),
}
METRICS = ('days', 'deep_moments', 'user_disclosures')
SECRET = {'status': 'hidden', 'truth': TRUTH, 'disclosed_level': 0}


@pytest.fixture
def reveal():
    return RevealDefinition(gates=Gates().model_dump())


def secret_definition(weight):
    return SecretDefinition(id='secret_lottery', life_ref='transition_archive', about='図柄', weight=weight)


def test_legacy_yaml_defaults_to_normal_and_preserves_custom_gates(character, store):
    secret = saved(store)
    assert character.reveal.secrets[0].weight == 'normal'
    metrics = {'days': 2, 'deep_moments': 3, 'user_disclosures': 2}
    assert allowed_level(character.reveal, metrics, secret=secret) == 2
    assert allowed_level(character.reveal, metrics, secret=secret, secret_def=character.reveal.secrets[0]) == 2


@pytest.mark.parametrize('weight', THRESHOLDS)
def test_gate_boundaries(reveal, weight):
    secret_def = secret_definition(weight)
    assert allowed_level(reveal, {}, secret=SECRET, secret_def=secret_def) == 0
    assert allowed_level(reveal, {}, manner='sincere', secret=SECRET, secret_def=secret_def) == 1
    for level, threshold in enumerate(THRESHOLDS[weight], start=2):
        metrics = dict(zip(METRICS, threshold))
        assert allowed_level(reveal, metrics, manner='sincere', secret=SECRET, secret_def=secret_def) == level
        for key, count in metrics.items():
            if count:
                below = {**metrics, key: count - 1}
                assert allowed_level(reveal, below, manner='sincere', secret=SECRET, secret_def=secret_def) == level - 1


@pytest.mark.parametrize('weight', ['light', 'deep'])
def test_missing_gates_and_legacy_sessions(reveal, weight):
    secret_def = secret_definition(weight)
    del reveal.gates['L3']
    reveal.gates['L2'] = RevealGate(sessions=2)
    rich_metrics = {'days': 20, 'deep_moments': 20, 'user_disclosures': 20, 'sessions': 1}
    flow = dict(manner='sincere', secret=SECRET, secret_def=secret_def, emotional_weight='high')
    assert allowed_level(reveal, rich_metrics, **flow) == 1
    assert allowed_level(reveal, {'sessions': 2}, **flow) == 2
    assert allowed_level(reveal, {**rich_metrics, 'sessions': 2}, **flow) == 2
    del reveal.gates['L2']
    assert allowed_level(reveal, {**rich_metrics, 'sessions': 2}, **flow) == 1


@pytest.mark.parametrize('weight,base_level', [
    ('light', 1), ('light', 2), ('normal', 1), ('normal', 2), ('deep', 1),
])
def test_flow_opens_one_level_at_non_day_thresholds(reveal, weight, base_level):
    days = 0 if base_level == 1 else THRESHOLDS[weight][0][0]
    _, deep, disclosures = THRESHOLDS[weight][base_level - 1]
    metrics = {'days': days, 'deep_moments': deep - 1, 'user_disclosures': max(0, disclosures - 1)}
    assert allowed_level(reveal, metrics, manner='sincere', secret=SECRET, secret_def=secret_definition(weight),
                         emotional_weight='high', user_disclosure='yes' if disclosures else 'no') == base_level + 1


@pytest.mark.parametrize('changes,expected', [
    ({'manner': 'pushy', 'secret': {**SECRET, 'disclosed_level': 1}}, 1),
    ({'emotional_weight': 'medium'}, 1),
    ({'emotional_weight': None}, 1),
    ({'secret': {**SECRET, 'status': 'pending'}}, 0),
    ({'secret': {**SECRET, 'truth': None}}, 0),
    ({'secret': None}, 0),
    ({'manner': 'casual'}, 0),
    ({'metrics': {}}, 1),
])
def test_flow_requires_eligible_turn_and_secret(reveal, changes, expected):
    arguments = dict(metrics={'deep_moments': 1}, manner='sincere', secret=SECRET,
                     emotional_weight='high', user_disclosure='yes')
    assert allowed_level(reveal, **{**arguments, **changes}) == expected


@pytest.mark.parametrize('weight', ['normal', 'deep'])
def test_flow_requires_reciprocal_disclosure_even_with_custom_zero_threshold(reveal, weight):
    reveal.gates['L2'].user_disclosures = 0
    assert allowed_level(reveal, {'deep_moments': 2}, manner='sincere', secret=SECRET,
                         secret_def=secret_definition(weight), emotional_weight='high', user_disclosure='no') == 1


def test_flow_does_not_chain_or_unlock_deep_l3(reveal):
    metrics = {'deep_moments': 5, 'user_disclosures': 2}
    flow = dict(manner='sincere', secret=SECRET, emotional_weight='high', user_disclosure='no')
    assert allowed_level(reveal, metrics, secret_def=secret_definition('light'), **flow) == 2
    assert allowed_level(reveal, {**metrics, 'days': 4}, secret_def=secret_definition('deep'), **flow) == 2


def test_flow_still_requires_next_gates_disclosure_count(reveal):
    metrics = {'days': 3, 'deep_moments': 3, 'user_disclosures': 1}
    assert allowed_level(reveal, metrics, secret=SECRET, emotional_weight='high', user_disclosure='no') == 2


def test_secret_states_uses_each_weight_and_blocks_flow_on_pushy_turn(character, store):
    saved(store)
    store.save_secret('fixture', 'secret_delivery', TRUTH)
    session = store.create_session('fixture')['id']
    trace = {'Packet': {'output': {'secrets': [{'secret_id': 'secret_lottery', 'allowed_level': 1}]}}}
    store.add_turn(session, '以前の会話', TRUTH['L1'], trace, post_check=disclosure())
    character.reveal.secrets[0].weight = 'light'
    flow = dict(emotional_weight='high', user_disclosure='no')
    states = secret_states(character, store, **flow)['secrets']
    assert [(state['weight'], state['allowed_level']) for state in states] == [('light', 2), ('normal', 0)]
    states = secret_states(character, store, manner='pushy', requested_id='secret_delivery', **flow)['secrets']
    assert [state['allowed_level'] for state in states] == [1, 0]
    states = secret_states(character, store, secret_def=secret_definition('deep'), **flow)['secrets']
    assert [(state['weight'], state['allowed_level']) for state in states] == [('deep', 1), ('normal', 0)]


@pytest.mark.parametrize('revealed', [False, True])
def test_pipeline_flow_and_disclosure_persistence(pipeline, reveal, revealed):
    pipeline.character.reveal.gates = reveal.gates
    saved(pipeline.store)
    session = pipeline.store.create_session('fixture')['id']
    pipeline.store.add_turn(session, '前の話', 'うん', {'Packet': {'input': {'emotional_weight': 'high'}}})
    pipeline.client = FakeLLMClient(
        text_responses=[TRUTH['L2'] if revealed else 'まだまとまらなくて。'],
        json_responses=[{**REQUEST, 'emotional_weight': 'high', 'user_disclosure': 'yes'}, {'problems': []}],
        extract_responses=[extraction(disclosure(2) if revealed else EMPTY)],
    )
    first = pipeline.run(session, 'わたしも似た経験がある。聞かせてくれる？')
    pipeline.wait_for_steward()
    trace = pipeline.store.get_trace(first['turn_id'])
    packet_secret, = trace['Packet']['output']['secrets']
    assert packet_secret['allowed_level'] == 2
    assert packet_secret['truth'] == {key: TRUTH[key] for key in ('L1', 'L2')}
    check_input = json.loads(trace['Check-Reveal']['request']['messages'][0]['content'])
    assert check_input['secrets'][0]['allowed_level'] == 2
    state = secret_states(pipeline.character, pipeline.store)['secrets'][0]
    assert state['allowed_level'] == state['disclosed_level'] == (2 if revealed else 0)

    pipeline.client = FakeLLMClient(json_responses=[{**REQUEST, 'emotional_weight': 'medium'}, {'problems': []}],
                                    extract_responses=[extraction(EMPTY)])
    second = pipeline.run(session, '改めて聞いてもいい？')
    pipeline.wait_for_steward()
    next_secret, = pipeline.store.get_trace(second['turn_id'])['Packet']['output']['secrets']
    assert next_secret['allowed_level'] == (2 if revealed else 1)
    assert next_secret['disclosed_level'] == (2 if revealed else 0)


@pytest.mark.parametrize('model', [SeedSecret, SecretDefinition])
def test_secret_models_reject_invalid_weight(model):
    fields = dict(id='secret_test', life_ref='event_test', about='きっかけ', constraints=[])
    if model is SeedSecret:
        fields['unknowns'] = ['きっかけ']
    with pytest.raises(ValidationError, match='weight'):
        model.model_validate({**fields, 'weight': 'heavy'})


def test_bootstrap_weight_round_trip(tmp_path):
    input_data = minimal_input()
    package = package_data(input_data)
    for index, weight in enumerate((None, 'light', 'deep')):
        life_ref = f'event_{index}'
        package['model']['life_history']['events'].append({
            'id': life_ref, 'kind': 'change', 'known': '転機があった', 'evidence': [],
            'open': ['きっかけ'], 'major_unknowns': ['きっかけ'],
        })
        secret = dict(id=f'secret_{index}', life_ref=life_ref, about='転機のきっかけ',
                      unknowns=['きっかけ'], constraints=[])
        if weight is not None:
            secret['weight'] = weight
        package['reveal']['secrets'].append(secret)

    client = FakeLLMClient(json_responses=[package, {'problems': []}, {'introduction': 'Test', 'open_now': []}])
    path = bootstrap(tmp_path, client).create(input_data)
    validation, = [call for call in client.calls if call['schema']['title'] == 'BootstrapJudgment']
    validated_secrets = json.loads(validation['messages'][0]['content'])['package']['reveal']['secrets']
    yaml_secrets = yaml.safe_load((path / 'reveal.yaml').read_text(encoding='utf-8'))['secrets']
    expected = ['normal', 'light', 'deep']
    assert [secret['weight'] for secret in validated_secrets] == expected
    assert [secret['weight'] for secret in yaml_secrets] == expected
    assert [secret.weight for secret in load_character(input_data.id, root=path.parent).reveal.secrets] == expected
