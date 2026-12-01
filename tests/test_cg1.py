import json
import subprocess
import sys

import pytest
from pydantic import ValidationError

from cbs.candidates import cap_candidates
from cbs.config import MemoryConfig, PacketConfig, StewardConfig, ROOT
from cbs.llm import FakeLLMClient
from cbs.pipeline import PreJudge, assemble_packet
from cbs.reading import book_candidates, reading_progress
from cbs.steward import episode_counts, run_steward, steward_input
from test_steward import apply, episode, update


def judgment(*domains, selected=()):
    return PreJudge(domains_touched=[{'id': d, 'strength': 'direct'} for d in domains],
                    memory_use=[{'ref': r, 'relevant_now': 'yes', 'counterevidence': 'no',
                                 'continuation': 'no'} for r in selected])


def test_steward_recent_counts_and_old_refs(pipeline):
    p = pipeline
    p.config.steward.episodes_per_domain = 2
    for domain in ('CBS10', 'CBS15'):
        for i in range(5):
            apply(p.store, p.character, [episode('hypothetical' if i == 1 else 'enacted', domain)])
    apply(p.store, p.character, [episode(domain='CBS01')])
    episodes = p.store.list_episodes('fixture')
    old = next(e for e in episodes if e['domain'] == 'CBS10')
    # The oldest reference is outside the input window, but remains valid on save.
    p.client = FakeLLMClient(json_responses=[{'episodes': [], 'updates': [update(
        refs=[f"episode:{old['id']}"], interpretation='first_observation')]}])
    tid = p.store.add_turn(p.store.create_session('fixture')['id'], '話', '返事', {})
    run_steward(p, tid, judgment('CBS10', 'CBS15'))
    call = next(c for c in p.client.calls if c.get('schema', {}).get('title') == 'StewardOutput')
    context = json.loads(call['messages'][0]['content'])
    assert {e['domain'] for e in context['episodes']} == {'CBS10', 'CBS15'}
    for domain in ('CBS10', 'CBS15'):
        assert [e['id'] for e in context['episodes'] if e['domain'] == domain] == [
            e['id'] for e in reversed(episodes) if e['domain'] == domain][:p.config.steward.episodes_per_domain]
        assert context['episode_counts'][domain] == episode_counts(episodes, domain)
        assert context['episode_counts'][domain]['enacted'] == 4
        assert context['episode_counts'][domain]['hypothetical'] == 1
        assert context['episode_counts'][domain]['enacted_conversations'] == 4
    with p.store.connect() as db:
        result = json.loads(db.execute('SELECT application_json FROM steward_runs WHERE source_turn=?', (tid,)).fetchone()[0])
    assert result['applied'] and not result['rejected']
    p.config.steward.episodes_per_domain = 0
    empty = steward_input(p.store, p.character, tid, judgment('CBS10'), p.config.steward)
    assert empty['episodes'] == []
    assert empty['episode_counts']['CBS10'] == episode_counts(episodes, 'CBS10')
    p.client = FakeLLMClient()
    run_steward(p, tid, PreJudge(emotional_weight='high'))
    context = json.loads(p.client.calls[0]['messages'][0]['content'])
    assert context['episodes'] == [] and context['episode_counts'] == {}


def books_in(store):
    with store.connect() as db:
        run_id = db.execute("INSERT INTO inner_life_runs (character_id,created_at,action,reason,status,trace_json) "
                            "VALUES ('fixture','2026-11-01','read_book','読書','completed','{}')").lastrowid
        for i, (read, count, finished) in enumerate(((2, 2, '2026-11-01'), (3, 3, '2026-11-20'),
                                                   (1, 3, None), (1, 1, '2026-11-10'), (0, 2, None)), 1):
            db.execute('INSERT INTO books (id,character_id,work_id,title,author,url,chunk_count,read_count,started_at,finished_at) '
                       'VALUES (?,?,?,?,?,?,?,?,?,?)',
                       (i, 'fixture', str(i), f'本{i}', '著者', 'https://example.org', count, read, '2026-10-01', finished))
            for n in range(1, count + 1):
                aid = db.execute("INSERT INTO activities (character_id,run_id,kind,topic,summary,status,created_at) VALUES (?,?,?,?,?,?,?)",
                                 ('fixture', run_id, 'read_book', f'本{i}', f'{i}:{n} 感想' + 'あ' * 300, 'completed', '2026-11-01')).lastrowid
                db.execute('INSERT INTO reading_receipts (activity_id,book_id,chunk_number) VALUES (?,?,?)', (aid, i, n))


def test_reading_projection_and_candidates(pipeline):
    books_in(pipeline.store)
    books = pipeline.store.list_books('fixture')
    candidates = book_candidates(books)
    assert {b['ref'] for b in candidates} == {f'book:{i}' for i in range(1, 6)}
    assert all(len(b['last_impression']) <= 240 and 'url' not in b for b in candidates)
    assert next(b for b in candidates if b['id'] == 3)['last_impression'].startswith('3:1')
    assert next(b for b in candidates if b['id'] == 5)['last_impression'] == ''
    progress = reading_progress(books, judgment(selected=('book:1',)))
    assert len(progress) == len(books)
    assert {b['title'] for b in progress if 'read_impressions' in b} == {'本1', '本2', '本3', '本5'}
    assert {b['title'] for b in reading_progress(books, PreJudge()) if 'read_impressions' in b} == {'本2', '本3', '本5'}
    assert all(set(b) <= {'title', 'author', 'read_count', 'chunk_count', 'started_at',
                           'finished_at', 'read_impressions'} for b in progress)
    # Books compete under the unchanged total cap, with no reserved allotment.
    pipeline.config.memory = MemoryConfig(candidate_max=2, candidate_min_per_kind={'fact': 1, 'book': 0})
    pool = [{'ref': 'fact:1', 'similarity': .9}, *[{**b, 'similarity': .1} for b in candidates]]
    pool[-1]['similarity'] = .95
    from cbs.memory import Retrieved
    retrieved = Retrieved([])
    retrieved.query_vector = [1., 0.]
    capped = cap_candidates(pipeline, pool, '話', [], retrieved)
    assert {m['ref'] for m in capped} == {'fact:1', pool[-1]['ref']}


@pytest.mark.parametrize('limit', [0, 2, 20])
def test_learned_limit_keeps_storage_order(character, limit):
    model = character.model.model_copy(deep=True)
    domain = model.domains[0]
    domain.__pydantic_extra__['learned'] = [{'text': str(i), 'conditions': '条件' if i == 0 else ''} for i in range(7)]
    original = model.model_dump(mode='json')
    packet = assemble_packet(character, judgment(domain.id), model=model, packet_config=PacketConfig(learned_per_domain=limit))
    touched = packet['touched_domains'][0]
    assert touched['learned_total'] == 7
    assert touched['learned'] == list(reversed(original['domains'][0]['learned']))[:limit]
    assert model.model_dump(mode='json') == original


@pytest.mark.parametrize('degraded', [False, True])
def test_book_selection_and_private_policy_pipeline(pipeline, degraded):
    p = pipeline
    books_in(p.store)
    with p.store.connect() as db:
        db.execute('INSERT INTO user_facts (character_id,content,learned_at,last_confirmed_at,importance,pinned,private) '
                   'VALUES (?,?,?,?,?,?,?)', ('fixture', '私的な事情', '2026-11-01', '2026-11-01', .5, 0, 1))
    p.client = FakeLLMClient(text_responses=['book:1 の話だね。', 'その本の話だね。'],
                             json_responses=[judgment(selected=('book:1',)).model_dump(), {'problems': []}])
    if degraded:
        # Invalid Pre-Judge JSON twice takes the conservative packet path.
        p.client.json_responses = [{'domains_touched': 'invalid'}, {'domains_touched': 'invalid'}, {'problems': []}]
    result = p.run(p.store.create_session('fixture')['id'], '前に読んだ本のこと')
    p.wait_for_steward()
    assert result['assistant_text'] == 'その本の話だね。'
    load = p.store.get_trace(result['turn_id'])['Load']['output']
    assert load['private_facts_policy']
    assert any(m['ref'] == 'book:1' for m in load['candidate_memories'])
    from cbs.decision import questions_for
    index = next(i for i, m in enumerate(load['candidate_memories']) if m['ref'] == 'book:1')
    assert 'book:1' in questions_for(load)[f'memory_{index}_relevant_now']['instructions']
    actor = next(c for c in p.client.calls if 'schema' not in c and c.get('messages'))
    actor_packet = json.loads(actor['messages'][0]['content'])['packet']
    assert 'private_facts_policy' in actor_packet
    if not degraded:
        assert next(b for b in actor_packet['reading_progress'] if b['title'] == '本1')['read_impressions']
        assert 'read_impressions' not in next(b for b in actor_packet['reading_progress'] if b['title'] == '本4')
    else:
        assert actor_packet['private_facts_policy'] == []
    for name in ('Check', 'Extract'):
        call = next(c for c in p.client.calls if c.get('schema', {}).get('title') == name)
        context = json.loads(call['messages'][0]['content'])
        assert 'private_facts_policy' not in context['packet']
        assert context['private_facts_policy'] == load['private_facts_policy']
        assert call['messages'][0]['content'].count('"private_facts_policy"') == 1


def test_cost_fields_cli_offline(pipeline):
    p = pipeline
    books_in(p.store)
    p.client = FakeLLMClient(json_responses=[judgment('CBS10', selected=('book:1',)).model_dump(), {'problems': []}])
    result = p.run(p.store.create_session('fixture')['id'], '本のこと')
    p.wait_for_steward()
    p._embedding_warmer.wait()
    before = p.store.path.read_bytes()
    completed = subprocess.run([sys.executable, '-m', 'bench.cost_fields', str(p.store.path),
                                '--characters-root', str(ROOT / 'tests/fixtures/characters')],
                               cwd=ROOT, capture_output=True, text=True, encoding='utf-8', timeout=30)
    assert completed.returncode == 0, completed.stderr
    assert f"turn\t{result['turn_id']}" in completed.stdout
    assert 'Packet.reading_progress\t' in completed.stdout
    assert 'Packet.touched_domains[CBS10].learned\t' in completed.stdout
    assert 'Steward.episode_counts\t' in completed.stdout
    assert 'Packet.TOTAL\t' in completed.stdout and 'Steward.TOTAL\t' in completed.stdout
    assert p.store.path.read_bytes() == before


def test_limit_config_validation():
    assert MemoryConfig().candidate_min_per_kind['book'] == 0
    for config, field in ((StewardConfig, 'episodes_per_domain'), (PacketConfig, 'learned_per_domain')):
        with pytest.raises(ValidationError):
            config(**{field: -1})
