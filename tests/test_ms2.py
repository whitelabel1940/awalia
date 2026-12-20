import json
import math
from threading import Event

import pytest

from cbs import clock
from cbs.autonomy import Proactive
from cbs.candidates import cap_candidates
from cbs.daily_life import run_life_activity
from cbs.decision import prejudge, questions_for
from cbs.llm import FakeLLMClient
from cbs.memory import MonthlyDigest, Retrieved, attach_episode_excerpts, related_past_memories, retrieve
from cbs.pipeline import PACKET_STABLE_KEYS, PreJudge, split_actor_packet
from cbs.storage import pack_vector
from test_d1 import answers
from test_dl3 import add_activity


CID = 'fixture'
NOW = '2026-12-13 22:00'
PAST = '2026-09-10 14:00'


def conversation(store):
    session = store.create_session(CID)['id']
    return session, store.prepare_conversation(session)


def episode(store, cv, at=PAST, *, end=None, summary='茶葉を選んだ', importance=.5, pinned=False,
            recall_count=0, status='active', vector=(1, 0), job=None, impression=None):
    with store.connect() as db:
        return db.execute(
            'INSERT INTO memory_episodes (character_id,conversation_id,job_id,started_at,ended_at,created_at,'
            'summary,details,importance,pinned,recall_count,status,embedding,impression) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (CID, cv, job, clock.parse(at).isoformat(), clock.parse(end or at).isoformat(), clock.iso(),
             summary, summary * 2, importance, pinned, recall_count, status,
             pack_vector(vector) if vector is not None else None, impression),
        ).lastrowid


def turn(store, sid, cv, at, user, assistant, **kwargs):
    with clock.at(at):
        return store.add_turn(sid, user, assistant, {}, conversation_id=cv, **kwargs)


def memory_job(store, cv, first, last):
    with store.connect() as db:
        return db.execute('INSERT INTO memory_jobs (conversation_id,first_turn,last_turn,status) VALUES (?,?,?,?)',
                          (cv, first, last, 'completed')).lastrowid


def mark_private_turn(store, turn_id):
    with store.connect() as db:
        db.execute("INSERT INTO situations (character_id,created_at,turn_id,op,co_presence,ends,private) "
                   "VALUES (?,?,?,'set','apart','today',1)", (CID, clock.iso(), turn_id))


def private_fact(store, source_episode):
    with store.connect() as db:
        return db.execute(
            'INSERT INTO user_facts (character_id,content,source_episode,learned_at,last_confirmed_at,'
            "importance,pinned,private,private_category,mention_override) VALUES (?,?,?,?,?,.5,0,1,'other',0)",
            (CID, '触れない事情', source_episode, clock.iso(), clock.iso()),
        ).lastrowid


def digest(store, month, source, *, vector=(1, 0), pinned=False, importance=.5):
    store.save_monthly_digest(CID, month, MonthlyDigest(summary='月の会話', details='茶葉について話した'),
                              vector, source)
    with store.connect() as db:
        return db.execute('UPDATE monthly_digests SET pinned=?,importance=? WHERE month=? RETURNING id',
                          (pinned, importance, month)).fetchone()[0]


def memory_use(ref, private_topic_current='no'):
    return {'ref': ref, 'relevant_now': 'yes', 'counterevidence': 'no', 'continuation': 'no',
            'private_topic_current': private_topic_current}


def vector(score):
    return [score, math.sqrt(1 - score ** 2)]


def test_landmarks_span_months_rescue_archives_and_exclude_private_sources(pipeline):
    store = pipeline.store
    with clock.at(NOW):
        sid, cv = conversation(store)
        private_turn = turn(store, sid, cv, PAST, '非公開の会話', '返事')
        mark_private_turn(store, private_turn)
        job = memory_job(store, cv, private_turn, private_turn)
        job_private = episode(store, cv, importance=1, pinned=True, job=job, vector=None)
        fact_private = episode(store, cv, importance=1, pinned=True, vector=None)
        private_fact(store, fact_private)
        archive = episode(store, cv, '2026-06-01 12:00', importance=.9, recall_count=1,
                          status='archived', vector=(0, 1))
        same_month = episode(store, cv, '2026-06-02 12:00', importance=.9, vector=None)
        ranked = episode(store, cv, '2026-07-01 12:00', importance=.4)
        today = episode(store, cv, '2026-12-13 12:00', importance=.1, pinned=True)
        low = episode(store, cv, '2026-08-01 12:00', importance=.39)
        newest = digest(store, '2026-08', [low])
        older_pinned = digest(store, '2026-06', [archive], pinned=True, importance=.1)
        older = digest(store, '2026-07', [ranked])
        blocked = [digest(store, '2026-09', [ranked, job_private], pinned=True),
                   digest(store, '2026-10', [fact_private], pinned=True)]
        items = retrieve(pipeline, 'これまでで心に残った思い出は？', [])

    by_ref = {m['ref']: m for m in items}
    assert len(by_ref) == len(items)
    assert {m['id'] for m in items if m.get('landmark') and m['ref'].startswith('memory:')} == {archive, ranked, today}
    assert {m['id'] for m in items if m.get('landmark') and m['ref'].startswith('digest:')} == {newest, older_pinned}
    assert f'memory:{same_month}' not in by_ref and not by_ref[f'memory:{low}'].get('landmark')
    assert all(f'memory:{i}' not in by_ref for i in (job_private, fact_private))
    assert all(f'digest:{i}' not in by_ref for i in blocked) and not by_ref[f'digest:{older}'].get('landmark')
    assert by_ref[f'memory:{archive}']['retrieval_reason'] == 'landmark'
    assert by_ref[f'memory:{archive}']['similarity'] == 0
    assert by_ref[f'memory:{today}']['retrieval_reason'] == 'today'
    assert by_ref[f'memory:{ranked}']['similarity'] == 1 and 'rank' in by_ref[f'memory:{ranked}']
    assert 'retrieval_reason' not in by_ref[f'memory:{ranked}']
    assert len(pipeline.client.embedding_calls) == 1


def test_landmark_fills_spare_month_slots_and_preserves_fact_source(pipeline):
    store = pipeline.store
    with clock.at(NOW):
        _, cv = conversation(store)
        anchor = episode(store, cv, pinned=True)
        other = episode(store, cv, importance=.45, vector=None)
        original = episode(store, cv, importance=.7, status='archived', vector=(0, 1))
        with store.connect() as db:
            db.execute('INSERT INTO user_facts (character_id,content,source_episode,learned_at,last_confirmed_at,'
                       'importance,pinned,embedding) VALUES (?,?,?,?,?,.5,0,?)',
                       (CID, '茶葉の思い出', original, clock.iso(), clock.iso(), pack_vector([1, 0])))
        by_ref = {m['ref']: m for m in retrieve(pipeline, '思い出', [])}
    assert all(by_ref[f'memory:{i}']['landmark'] for i in (anchor, other, original))
    assert 'similarity' not in by_ref[f'memory:{other}']
    assert by_ref[f'memory:{original}']['retrieval_reason'] == 'fact_source'
    assert 'rank' in by_ref[f'memory:{original}']


def test_cap_protects_two_landmarks_after_minima_and_today(pipeline):
    memories = [{'ref': f'memory:{i}', 'similarity': .95} for i in range(4)]
    today = [{'ref': f'memory:{10+i}', 'id': 10+i, 'similarity': .1, 'created_at': PAST,
              'retrieval_reason': 'today'} for i in range(6)]
    anchors = [{'ref': 'memory:20', 'status': 'archived', 'landmark': True, 'similarity': 0,
                'retrieval_reason': 'landmark'},
               {'ref': 'digest:3', 'landmark': True, 'similarity': 0},
               {'ref': 'memory:21', 'retrieval_reason': 'landmark', 'similarity': 0}]
    digests = [{'ref': f'digest:{i}', 'similarity': .9} for i in (1, 2)]
    other = [{'ref': f'canon:{i}', 'similarity': .8} for i in range(40)]
    pool = Retrieved([*memories, *today, *digests, *other, *anchors], query_vector=[1, 0])
    selected = cap_candidates(pipeline, pool, '思い出', [], pool)
    assert len(selected) == pipeline.config.memory.candidate_max == 32
    assert selected[:4] == memories
    assert all(m in selected for m in [*today, *digests])
    assert [m for m in selected if m in anchors] == anchors[:2]
    assert pipeline.client.embedding_calls == []


@pytest.mark.parametrize('asks_to_reflect', [True, False])
def test_archived_landmark_reaches_packet_when_judge_selects_it(pipeline, asks_to_reflect):
    store = pipeline.store
    with clock.at(NOW):
        _, cv = conversation(store)
        archive = episode(store, cv, status='archived', vector=(0, 1))
        ref = f'memory:{archive}'
        verdict = {'memory_use': [memory_use(ref)] if asks_to_reflect else []}
        pipeline.client = FakeLLMClient(json_responses=[verdict, {'problems': []}])
        sid, _ = conversation(store)
        message = 'これまでで一番大切な思い出は？' if asks_to_reflect else 'おはよう'
        result = pipeline.run(sid, message)
        pipeline.wait_for_steward()
    trace = store.get_trace(result['turn_id'])
    candidate = next(m for m in trace['Load']['output']['candidate_memories'] if m['ref'] == ref)
    assert candidate['landmark'] and candidate['retrieval_reason'] == 'landmark'
    assert [m['ref'] for m in trace['Packet']['output']['memory_episodes']] == ([ref] if asks_to_reflect else [])


@pytest.mark.parametrize('mode', ['ordinary', 'verbatim', 'degraded', 'proactive'])
def test_excerpts_only_reach_actor_and_check_when_requested(pipeline, monkeypatch, mode):
    store = pipeline.store
    picked = []
    for i in range(3):
        sid, cv = conversation(store)
        turn(store, sid, cv, PAST, f'当時の言葉{i}', f'当時の返事{i}')
        picked.append(episode(store, cv))
    verdict = {'memory_use': [memory_use(f'memory:{i}') for i in picked]}
    if mode == 'verbatim':
        verdict['need_verbatim'] = True
    responses = ['invalid', 'invalid'] if mode == 'degraded' else ([] if mode == 'proactive' else [verdict])
    client = pipeline.client = FakeLLMClient(json_responses=[*responses, {'problems': []}])
    if mode != 'verbatim':
        # No excerpt query may run, even when normal retrieval has selected memories.
        def unexpected(*args, **kwargs):
            pytest.fail('unexpected excerpt lookup')
        monkeypatch.setattr('cbs.pipeline.attach_episode_excerpts', unexpected)
    with clock.at(NOW):
        sid, _ = conversation(store)
        if mode == 'proactive':
            result = pipeline.proactive_reply(sid, Proactive(speak=True, reason='test'), Event())
        else:
            result = pipeline.run(sid, 'あの時は何て言ったっけ？' if mode == 'verbatim' else 'あの時を思い出すね')
        pipeline.wait_for_steward()
    trace = store.get_trace(result['turn_id'])
    packet = trace['Packet']['output']
    episodes = packet['memory_episodes']
    assert len(episodes) == (0 if mode in ('degraded', 'proactive') else 3)
    if mode == 'verbatim':
        assert [e.get('excerpts') for e in episodes] == [
            [{'user': '当時の言葉0', 'assistant': '当時の返事0'}],
            [{'user': '当時の言葉1', 'assistant': '当時の返事1'}], None]
    else:
        assert all('excerpts' not in m for m in episodes)
    actor = next(c['messages'][0] for c in client.calls if c.get('messages') and 'cache_parts' in c['messages'][0])
    check = json.loads(trace['Check']['request']['messages'][0]['content'])['packet']
    assert json.loads(actor['content'])['packet']['memory_episodes'] == check['memory_episodes'] == episodes
    without = {**packet, 'memory_episodes': [{k: v for k, v in m.items() if k != 'excerpts'} for m in episodes]}
    assert 'memory_episodes' not in PACKET_STABLE_KEYS
    stable, _ = split_actor_packet(without)
    assert actor['cache_parts'][0] == json.dumps({'packet_stable': stable}, ensure_ascii=False)


def test_excerpt_ranges_recent_private_turns_and_character_budget(pipeline):
    store = pipeline.store
    sid, cv = conversation(store)
    turns = [turn(store, sid, cv, f'2026-09-10 14:{i:02}', f'{i}: ' + 'あ' * 300, 'い' * 300)
             for i in range(13)]
    job = memory_job(store, cv, turns[1], turns[11])
    # Independent defensive exclusion for an episode with no job membership.
    separate = episode(store, cv, end='2026-09-10 14:12')
    limited = episode(store, cv, end='2026-09-10 14:12', job=job)
    absent = episode(store, cv, '2026-09-11 15:00')
    with store.connect() as db:
        db.execute("UPDATE turns SET status='failed' WHERE id=?", (turns[3],))
        db.execute('INSERT INTO photo_redacted_turns VALUES (?)', (turns[9],))
        db.execute('UPDATE turns SET assistant_at=? WHERE id=?', ('2026-09-10 14:13', turns[12]))
    records = {m['id']: m for m in store.list_memory_episodes(CID)}
    attach_episode_excerpts(store, CID, [records[limited], records[absent]], recent=[{'id': turns[11]}])
    excerpts = records[limited]['excerpts']
    assert [e['user'].split(':', 1)[0] for e in excerpts] == ['1', '5', '6', '7', '8', '10']
    assert len(excerpts) == 6 and sum(len(text) for e in excerpts for text in e.values()) <= 1800
    assert all(len(text) <= 220 for e in excerpts for text in e.values())
    assert 'excerpts' not in records[absent]

    mark_private_turn(store, turns[0])
    attach_episode_excerpts(store, CID, [records[separate]], recent=[{'id': turns[11]}])
    assert all(not e['user'].startswith(('0:', '3:', '9:', '11:', '12:')) for e in records[separate]['excerpts'])


@pytest.mark.parametrize('current', ['no', 'unclear', 'yes'])
def test_excerpt_private_fact_gate_and_private_job_veto(pipeline, current):
    store = pipeline.store
    sid, cv = conversation(store)
    public_turn = turn(store, sid, cv, PAST, '明示された事情', '元の返事')
    private_turn = turn(store, sid, cv, '2026-09-10 14:01', '非公開の事情', '別の返事')
    mark_private_turn(store, private_turn)
    job = memory_job(store, cv, public_turn, private_turn)
    blocked_job = episode(store, cv, end='2026-09-10 14:01', job=job)
    blocked_fact = episode(store, cv)
    for id_ in (blocked_job, blocked_fact):
        private_fact(store, id_)
    facts = [{**f, 'ref': f"fact:{f['id']}"} for f in store.list_user_facts(CID)]
    judge = PreJudge(need_verbatim=True, memory_use=[memory_use(f['ref'], current) for f in facts])
    job_record, fact_record = store.list_memory_episodes(CID)
    attach_episode_excerpts(store, CID, [job_record, fact_record], judge=judge, candidate_memories=facts)
    assert 'excerpts' not in job_record
    if current == 'yes':
        assert fact_record['excerpts'] == [{'user': '明示された事情', 'assistant': '元の返事'}]
    else:
        assert 'excerpts' not in fact_record


@pytest.mark.parametrize('recorded', [None, False, True], ids=['legacy', 'ordinary', 'verbatim'])
def test_decision_excerpts_question_and_old_replay(pipeline, recorded):
    ctx = {key: [] for key in ('domains', 'signatures', 'life_history_elements', 'candidate_memories', 'secrets')}
    questions = questions_for(ctx)
    assert questions['need_verbatim']['type'] == 'noul'
    if recorded is None:
        questions.pop('need_verbatim')
    client = FakeLLMClient(decision_responses=[answers(questions, {'need_verbatim': recorded or False})])
    result = prejudge(client, pipeline.config, 'system', [{'role': 'user', 'content': json.dumps(ctx)}], {},
                      questions=questions if recorded is None else None)
    assert result.parsed.need_verbatim is bool(recorded)
    assert PreJudge.model_validate({}).need_verbatim is False


def test_reflection_connects_only_related_old_public_memories(pipeline):
    store = pipeline.store
    with clock.at(NOW):
        sid, cv = conversation(store)
        old_turn = turn(store, sid, cv, PAST, '昔の会話', '昔の返事')
        mark_private_turn(store, old_turn)
        job = memory_job(store, cv, old_turn, old_turn)
        job_private = episode(store, cv, job=job)
        fact_private = episode(store, cv, summary='触れない事実の出典')
        private_fact(store, fact_private)
        old = episode(store, cv, '2026-11-29 03:59', vector=vector(.90), summary='茶葉' * 130, impression='懐' * 230)
        episode(store, cv, '2026-11-29 04:00')  # exactly 14 living days ago
        episode(store, cv, '2026-12-12 12:00', summary='きのうの会話', impression='最近の余韻')
        low = episode(store, cv, vector=vector(.35))
        episode(store, cv, vector=vector(0))
        prior = digest(store, '2026-11', [old], vector=vector(.8))
        digest(store, '2026-09', [low, job_private])
        digest(store, '2026-10', [low, fact_private])
        digest(store, '2026-12', [old])
        with store.connect() as db:
            add_activity(db, '2026-12-13 16:00', '茶葉の香り')
        turn(store, sid, cv, '2026-12-13 19:00', '茶葉を選んだ', 'いい香りがしそう')
        assert run_life_activity(pipeline, 'self_reflection', clock.today().isoformat(), -1, clock.day_start(NOW))

    call = next(c for c in pipeline.client.calls if c.get('schema', {}).get('title') == 'SelfReflection')
    context = json.loads(call['messages'][0]['content'])
    assert context['recent_impressions'][0]['summary'] == 'きのうの会話'
    memory, monthly = context['related_past_memories']
    assert memory['ref'] == f'memory:{old}' and monthly['ref'] == f'digest:{prior}'
    assert set(memory) == {'ref', 'time', 'summary', 'details', 'impression'}
    assert set(monthly) == {'ref', 'time', 'summary', 'details'}
    assert (len(memory['summary']), len(memory['details']), len(memory['impression'])) == (180, 240, 200)
    assert monthly['time']['month'] == '2026-11'
    [query] = [c['texts'][0] for c in pipeline.client.embedding_calls if c['role'] == 'query']
    assert all(line in query for line in ('茶葉の香り', '最近の余韻', '茶葉を選んだ', 'いい香りがしそう'))
    assert any(c.get('schema', {}).get('title') == 'InnerUpdate' for c in pipeline.client.calls)


def test_reflection_skips_embedding_without_query_or_candidates_and_drops_low_scores(pipeline):
    store = pipeline.store
    with clock.at(NOW):
        _, cv = conversation(store)
        assert related_past_memories(pipeline, {'feeling': {'sentence': '静かな気持ち'}}) == []
        episode(store, cv, vector=vector(.49))
        assert related_past_memories(pipeline, {}) == []
        assert pipeline.client.embedding_calls == []
        context = {'feeling': {'sentence': '気' * 140},
                   'life_events': [{'topic': '暮' * 300, 'summary': '日' * 300}] * 4 + [{'topic': '外す出来事'}],
                   'recent_impressions': [{'impression': '余' * 300}] * 3 + [{'impression': '外す余韻'}],
                   'today_turns': [{'user_text': '外す会話'}] + [{'user_text': '言' * 300, 'assistant_text': '返' * 300}] * 4,
                   'trace': '入力しないログ'}
        assert related_past_memories(pipeline, context) == []
    [query] = pipeline.client.embedding_calls[0]['texts']
    assert len(query) == 1200 and '言' * 121 not in query
    assert all(text not in query for text in ('外す出来事', '外す余韻', '外す会話', '入力しないログ'))


def test_reflection_threshold_rises_with_four_similar_candidates(pipeline):
    store = pipeline.store
    with clock.at(NOW):
        _, cv = conversation(store)
        episode(store, cv, vector=vector(.8))
        best = episode(store, cv, vector=vector(1))
        episode(store, cv, vector=vector(.73))
        episode(store, cv, vector=vector(.7))
        related = related_past_memories(pipeline, {'feeling': {'sentence': '静かな気持ち'}})
    assert [m['ref'] for m in related] == [f'memory:{best}']


@pytest.mark.parametrize('failure', ['network', 'model'])
def test_reflection_finishes_when_embedding_is_unavailable(pipeline, monkeypatch, failure):
    store = pipeline.store
    with clock.at(NOW):
        _, cv = conversation(store)
        episode(store, cv)
        with store.connect() as db:
            add_activity(db, '2026-12-13 16:00', '茶葉の香り')
            if failure == 'model':
                db.execute("UPDATE embedding_index SET model='other-model' WHERE id=1")
        if failure == 'network':
            def offline(*args, **kwargs):
                raise OSError('offline test')
            monkeypatch.setattr(pipeline.client, 'embed', offline)
        assert run_life_activity(pipeline, 'self_reflection', clock.today().isoformat(), -1, clock.day_start(NOW))
    [call] = [c for c in pipeline.client.calls if c.get('schema', {}).get('title') == 'SelfReflection']
    assert json.loads(call['messages'][0]['content'])['related_past_memories'] == []
