import json
from types import SimpleNamespace

import pytest

from cbs.llm import FakeLLMClient, cached_content
from cbs.llm.anthropic import AnthropicLLMClient
from cbs.llm.gemini import GeminiLLMClient
from cbs.pipeline import PACKET_STABLE_KEYS, PreJudge, assemble_packet, order_packet, split_actor_packet
from shared_helpers import adapter


SECRET = 'synthetic-secret'
CACHE_CONTROL = {'type': 'ephemeral'}


@pytest.fixture
def packet_message():
    stable = {'summary': f'人物像 {SECRET}'}
    turn = {'current_utterance': f'最新の発話 {SECRET}'}
    return {'role': 'user', 'content': json.dumps({'packet': stable | turn}, ensure_ascii=False),
            'cache_parts': (json.dumps({'packet_stable': stable}, ensure_ascii=False),
                            json.dumps({'packet_turn': turn}, ensure_ascii=False))}


def redacted_message(message):
    return {'role': message['role'], 'content': message['content'].replace(SECRET, '[REDACTED]')}


def expected_blocks(message):
    stable, turn = (part.replace(SECRET, '[REDACTED]') for part in message['cache_parts'])
    return [{'type': 'text', 'text': stable, 'cache_control': CACHE_CONTROL},
            {'type': 'text', 'text': turn}]


def test_packet_order_and_disjoint_split(character):
    packet = {'model_version': 1, 'feeling': None, 'interests': ['話題'], 'summary': '人物像',
              'shared_diary': '日記', 'current_utterance': 'こんにちは', 'unrecognized_key': {}}
    original_keys = list(packet)
    stable, turn = split_actor_packet(packet)
    assert list(stable) == ['summary', 'shared_diary', 'feeling']
    assert list(turn) == ['model_version', 'interests', 'current_utterance', 'unrecognized_key']
    assert stable.keys().isdisjoint(turn) and stable | turn == packet
    ordered = order_packet(packet)
    assert ordered == packet and list(ordered) == [*stable, *turn]
    assert list(packet) == original_keys

    assembled = assemble_packet(character, PreJudge())
    assembled_stable, assembled_turn = split_actor_packet(assembled)
    assert list(assembled) == [*assembled_stable, *assembled_turn]


def test_actor_retry_and_recovery_reuse_packet_without_tracing_cache_parts(pipeline):
    pipeline.character.reveal.secrets.clear()
    draft = '実際は終わっていないことを、もう終わったと答えた。'
    passed = {'problems': []}
    rejected = {'problems': [{'text': draft, 'verdict': 'forbidden', 'reason': '未実行'}]}
    accepted = 'その話はいったん置いておこう。'
    pipeline.client = FakeLLMClient(
        text_responses=['内部の Packet', draft, draft, draft, accepted],
        json_responses=[{}, rejected, rejected, rejected, passed],
    )
    session = pipeline.store.create_session('fixture')['id']
    result = pipeline.run(session, 'もう終わった？')
    trace = pipeline.store.get_trace(result['turn_id'])
    assert result['assistant_text'] == accepted
    assert trace['Actor']['leak_retry'] and trace['Safety']['accepted_check'] == 'Check-Deflection'

    packet = trace['Packet']['output']
    stable_keys = [key for key in PACKET_STABLE_KEYS if key in packet]
    assert list(packet)[:len(stable_keys)] == stable_keys
    assert {'author_look', 'partner_requests', 'important_days', 'feeling'} <= set(stable_keys)
    calls = [c['messages'] for c in pipeline.client.calls if c.get('messages') and 'cache_parts' in c['messages'][0]]
    original = calls[0][0]
    stable, turn = original['cache_parts']
    stable = json.loads(stable)['packet_stable']
    turn = json.loads(turn)['packet_turn']
    assert list(stable) == stable_keys and 'interests' in turn and 'current_utterance' in turn
    assert stable.keys().isdisjoint(turn) and stable | turn == packet
    assert len(calls) == 5 and all(c[0] == original for c in calls)
    assert original['content'] == json.dumps({'packet': packet}, ensure_ascii=False)
    for step, messages in zip(('Actor', 'Rewrite', 'Rewrite-2', 'Deflection'), calls[1:]):
        assert trace[step]['request']['messages'] == [{'role': m['role'], 'content': m['content']} for m in messages]


def test_current_situation_changes_only_the_unstable_actor_block(character):
    assert 'current_situation' not in PACKET_STABLE_KEYS
    packet = assemble_packet(character, PreJudge())
    client = adapter()
    for situation in ({'co_presence': 'together', 'frame': '一緒に旅行中'},
                      {'co_presence': 'apart', 'frame': '一緒に旅行中'}):
        ordered = order_packet({**packet, 'current_situation': situation})
        stable, turn = split_actor_packet(ordered)
        message = {'role': 'user', 'content': json.dumps({'packet': ordered}, ensure_ascii=False),
                   'cache_parts': (json.dumps({'packet_stable': stable}, ensure_ascii=False),
                                   json.dumps({'packet_turn': turn}, ensure_ascii=False))}
        assert turn['current_situation'] == situation
        client.generate_text('google/fixture', '指示', [message])
    first, second = [options['messages'][-1]['content'] for options in client._client.options]
    assert first[0] == second[0] and first[0]['cache_control'] == CACHE_CONTROL
    assert first[0]['text'].encode('utf-8') == second[0]['text'].encode('utf-8')
    assert first[1] != second[1] and 'cache_control' not in first[1] and 'cache_control' not in second[1]


@pytest.mark.parametrize('stream', [False, True])
@pytest.mark.parametrize(('provider', 'model', 'enabled'), [
    ('openrouter', 'google/fixture', True),
    ('openrouter', 'anthropic/fixture', True),
    ('openrouter', 'openai/fixture', False),
    ('openrouter', 'mistralai/fixture', False),
    ('openai', 'google/fixture', False),
    ('ollama', 'anthropic/fixture', False),
])
def test_chat_provider_cache_control(packet_message, stream, provider, model, enabled):
    client = adapter()
    client.name = provider
    messages = [packet_message, {'role': 'user', 'content': '最新の発話'}]
    deltas = []
    if stream:
        result = client.generate_text_stream(model, '指示', messages, deltas.append)
        assert deltas == ['hello']
    else:
        result = client.generate_text(model, '指示', messages)
    plain = redacted_message(packet_message)
    sent = client._client.options[-1]['messages']
    assert sent == [{'role': 'system', 'content': '指示'},
                    plain | {'content': expected_blocks(packet_message)} if enabled else plain, messages[1]]
    request = result.trace()['request']
    assert request['messages'] == [plain, messages[1]]
    assert request.get('prompt_cache', False) is enabled


def test_responses_api_keeps_plain_content(packet_message):
    client = adapter()
    client._api = 'responses'
    requests = []

    def create(**options):
        requests.append(options)
        return SimpleNamespace(output_text='返答', usage=None)

    client._client.responses = SimpleNamespace(create=create)
    result = client.generate_text('google/fixture', '指示', [packet_message])
    assert requests[0]['input'] == result.trace()['request']['messages'] == [redacted_message(packet_message)]
    assert 'prompt_cache' not in result.trace()['request']


def test_stream_fallback_preserves_cache_parts(packet_message, monkeypatch):
    client = adapter()
    create = client._client.create

    def no_stream(**options):
        if options.get('stream'):
            raise NotImplementedError
        return create(**options)

    monkeypatch.setattr(client._client, 'create', no_stream)
    result = client.generate_text_stream('google/fixture', '指示', [packet_message], lambda _: None)
    assert client._client.options[-1]['messages'][1]['content'] == expected_blocks(packet_message)
    assert result.trace()['request']['prompt_cache'] is True


@pytest.mark.parametrize('parts', [None, ('a',), ('a', 'b', 'c'), ('a', ''), (1, 'b'), ['a', 'b']])
def test_invalid_cache_parts_fall_back_to_sanitized_content(packet_message, parts):
    client = adapter()
    message = packet_message | {'cache_parts': parts}
    result = client.generate_text('google/fixture', SECRET, [message])
    assert client._client.options[-1]['messages'][1] == redacted_message(packet_message)
    assert 'prompt_cache' not in result.trace()['request']
    assert cached_content(client, packet_message, enable_cache=False) == redacted_message(packet_message)['content']


def test_anthropic_sanitizes_both_cache_blocks_and_traces_full_packet(packet_message):
    client = AnthropicLLMClient.__new__(AnthropicLLMClient)
    client._key = SECRET
    body, request = client._request('fixture', SECRET, [packet_message])
    assert body['messages'] == [{'role': 'user', 'content': expected_blocks(packet_message)}]
    assert request['messages'] == [redacted_message(packet_message)]
    assert body['system'] == request['system'] == '[REDACTED]'


def test_gemini_uses_full_packet_content(packet_message):
    client = GeminiLLMClient.__new__(GeminiLLMClient)
    client._key, client._thinking = SECRET, {}

    def generate_content(*, model, contents, config):
        [part] = contents[0].parts
        assert part.text == redacted_message(packet_message)['content']
        return SimpleNamespace(text='返答', usage_metadata=None)

    client._client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
    result = client.generate_text('fixture', '指示', [packet_message])
    assert result.text == '返答'
    assert result.trace()['request']['messages'] == [redacted_message(packet_message)]
