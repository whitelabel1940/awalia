import json

import pytest

from cbs import clock
from cbs.autonomy import extract_activity, inner_life_context, proactive
from cbs.autonomy_store import bounded_threads, thread_prompt_view
from cbs.inner import update_inner
from cbs.interests import bounded_interests, interest_prompt_view
from cbs.memory import daily_maintenance, episodize
from cbs.pipeline import Check, Extract, PreJudge, assemble_packet
from cbs.requests import prompt_context
from cbs.reveal import generate_truth
from cbs.runtime import character_prefix, read_prompt
from cbs.storage import pack_vector
from cbs.voice_text import Monologue, voice_call


OLD = '2026-11-10T12:00:00+09:00'
RECENT = '2026-11-29T12:00:00+09:00'
LONG = '文' * 650
INTERNAL_INTEREST = {'evidence', 'embedding', 'character_id', 'revision', 'migrated_canon', 'author_key', 'progress'}


def call_context(pipeline, title):
    call = next(c for c in reversed(pipeline.client.calls) if c.get('schema', {}).get('title') == title)
    return json.loads(call['messages'][0]['content'])


def assert_light_interests(items, count, *, time=False, history=False):
    assert len(items) == count
    for item in items:
        assert INTERNAL_INTEREST.isdisjoint(item)
        assert ('history' in item) is history
        assert ('time' in item and 'last_seen_time' in item) is time
        assert len(item['topic']) <= 120 and len(item['detail']) <= 300


def test_interest_view_and_selection():
    item = {'id': 1, 'topic': LONG, 'detail': LONG, 'kind': 'like', 'origin': 'author',
            'status': 'established', 'elaborate': 'keep', 'mention_count': 8, 'salience': .321789,
            'first_seen': OLD, 'last_seen': RECENT,
            'history': [{'operation': operation, 'before': {'topic': LONG, 'status': 'tentative'},
                         'after': {'detail': LONG, 'embedding': 'internal'}}
                        for operation in ('old', 'change', 'weaken')],
            **dict.fromkeys(INTERNAL_INTEREST, 'internal')}
    with clock.at('2026-12-02T12:00:00+09:00'):
        view = interest_prompt_view(item, include_history=True, include_time=True,
                                    extra={'handled_last_7_days': 2, 'days_since_last_handled': None, 'evidence': 'internal'})
        assert_light_interests([view], 1, time=True, history=True)
        assert view['last_seen_time']['iso'] == clock.parse(RECENT).isoformat()
        assert view['salience'] == .322 and view['elaborate'] == 'keep' and view['mention_count'] == 8
        assert view['handled_last_7_days'] == 2 and view['days_since_last_handled'] is None
        assert view['history'] == [{'operation': operation, 'before': {'topic': LONG[:120]}, 'after': {'detail': LONG[:120]}}
                                   for operation in ('change', 'weaken')]
        assert_light_interests([interest_prompt_view(item)], 1)
        base = {'last_seen': OLD, 'status': 'tentative', 'origin': 'conversation', 'salience': 0}
        candidates = [base | {'id': 1, 'status': 'established'}, base | {'id': 2, 'origin': 'author'},
                      base | {'id': 3, 'last_seen': '2026-11-18T12:00:00+09:00'},
                      base | {'id': 4, 'salience': 2, 'embedding': pack_vector([0, 1])},
                      base | {'id': 5, 'embedding': '[1, 0]'}, base | {'id': 6, 'status': 'fading', 'salience': 3}]
        assert [i['id'] for i in bounded_interests(candidates, limit=4)] == [1, 3, 2, 4]
        assert [i['id'] for i in bounded_interests(candidates, limit=4, query_vector=[1, 0])] == [1, 3, 2, 5]
        assert [i['id'] for i in bounded_interests(candidates, limit=4, include_fading=True)] == [1, 3, 2, 6]
        assert [i['id'] for i in bounded_interests(candidates, limit=1)] == [1]
        assert [i['id'] for i in bounded_interests(candidates, limit=2)] == [1, 3]
    assert item['evidence'] == 'internal' and len(item['history']) == 3


def test_thread_view_and_selection():
    base = {'topic': LONG, 'detail': LONG, 'direction': '伝えたい', 'motive': LONG, 'weight': .5,
            'status': 'open', 'kind': 'share', 'updated_at': OLD, 'due_at': None, 'told_at': None,
            'told_detail': LONG, 'private': True, 'allow_mention': False, 'may_initiate': False,
            'source_ref': 'activity:1', 'trigger_ref': 'activity:1', 'history': ['internal'],
            'character_id': 'fixture', 'embedding': b'internal'}
    threads = [base | {'id': 1, 'ref': 'thread:1', 'weight': .9},
               base | {'id': 2, 'ref': 'thread:2', 'updated_at': RECENT, 'weight': .9},
               base | {'id': 3, 'ref': 'thread:3'}]
    view = thread_prompt_view(threads[0], detail_limit=200)
    assert {'history', 'embedding', 'character_id', 'updated_at', 'due_at'}.isdisjoint(view)
    assert view['topic'] == LONG[:120] and view['detail'] == LONG[:200] and view['motive'] == LONG[:250]
    assert view['told_at'] is None and view['told_detail'] == LONG[:200]
    assert view['private'] and view['allow_mention'] is False and view['may_initiate'] is False
    assert view['source_ref'] == view['trigger_ref'] == 'activity:1'
    assert [t['id'] for t in bounded_threads(threads, limit=2, keep_refs={'thread:3'})] == [3, 2]
    assert {t['id'] for t in bounded_threads(threads, limit=1, keep_refs={'thread:1', 'thread:3'})} == {1, 3}


@pytest.fixture
def interest_ids(pipeline):
    ids = {}
    with clock.at('2026-12-02T12:00:00+09:00'), pipeline.store.connect() as db:
        for idx in range(48):
            status = {0: 'established', 47: 'fading'}.get(idx, 'tentative')
            last_seen = RECENT if idx == 1 else OLD
            vector = [0, 1] if idx == 2 else [1, 0]
            row = db.execute('INSERT INTO interests '
                '(character_id,topic,detail,kind,origin,status,salience,first_seen,last_seen,embedding,elaborate) '
                "VALUES ('fixture',?,?,'like','conversation',?,?,?,?,?,'keep')",
                (f'関心{idx}', LONG, status, idx / 50, OLD, last_seen, pack_vector(vector)))
            ids[idx] = row.lastrowid
            db.execute('INSERT INTO interest_evidence (interest_id,local_day,revision) VALUES (?,?,0)',
                       (row.lastrowid, '2026-11-10'))
            pipeline.store._interest_change(db, row.lastrowid, 'change', {'topic': LONG, 'detail': LONG})
    with clock.at('2026-12-02T12:00:00+09:00'):
        yield ids


@pytest.mark.parametrize('embed_ok', [True, False])
def test_inner_life_and_activity_inputs(pipeline, interest_ids, monkeypatch, embed_ok):
    store = pipeline.store
    for idx in range(35):
        store.add_thread('fixture', 'curiosity', f'スレッド{idx}', LONG, f'test:{idx}')
    context, raw = inner_life_context(pipeline)
    assert len(raw) > 40 and raw[-1]['evidence'] and raw[-1]['history']
    assert_light_interests(context['interests'], 40)
    assert all(i['handled_last_7_days'] == 0 and i['days_since_last_handled'] is None for i in context['interests'])
    assert len(context['threads']) == 30 and all(t['detail'] == LONG[:300] for t in context['threads'])

    if embed_ok:
        pipeline.client.embedding_responses = [[[0, 1]]]
    else:
        def fail(*args, **kwargs):
            raise RuntimeError('Fake embedding failure')
        monkeypatch.setattr(pipeline.client, 'embed', fail)
    trace = {}
    extract_activity(pipeline, 1, 'research', '活動', '要約', trace)
    assert 'warnings' not in trace or not trace['warnings']
    interests = call_context(pipeline, 'ActivityUpdate')['interests']
    assert_light_interests(interests, 40, time=True)
    sent = {i['id'] for i in interests}
    assert {interest_ids[0], interest_ids[1]} <= sent and interest_ids[47] not in sent
    assert (interest_ids[2] in sent) is embed_ok
    if embed_ok:
        assert pipeline.client.embedding_calls[-1]['texts'] == ['活動\n要約']
        assert pipeline.client.embedding_calls[-1]['role'] == 'query'


def test_proactive_sends_disjoint_bounded_threads(pipeline):
    store = pipeline.store
    want_ids, thread_ids = set(), set()
    for idx in range(25):
        want_ids.add(store.add_thread('fixture', 'want', f'想い{idx}', LONG, f'want:{idx}'))
        thread_ids.add(store.add_thread('fixture', 'curiosity', f'話題{idx}', LONG, f'curiosity:{idx}'))
    with store.connect() as db:
        db.execute("UPDATE threads SET direction='伝えたい',motive=? WHERE kind='want'", (LONG,))
    session_id = store.create_session('fixture')['id']
    assert proactive(pipeline, session_id)['speak'] is False
    context = call_context(pipeline, 'Proactive')
    wants, threads = context['wants'], context['threads']
    assert len(wants) == len(threads) == 20
    assert {t['id'] for t in wants} <= want_ids and {t['id'] for t in threads} <= thread_ids
    assert all(t['motive'] == LONG[:250] for t in wants)
    assert all(t['detail'] == LONG[:300] and 'character_id' not in t for t in wants + threads)


def test_inner_update_keeps_shares_and_full_validation_candidates(pipeline, monkeypatch):
    store = pipeline.store
    hidden_id = store.add_thread('fixture', 'follow_up', '候補外', LONG, 'test:unseen', weight=0)
    share_id = store.add_thread('fixture', 'share', '関連する共有候補', LONG, 'test:share', weight=.1)
    for idx in range(33):
        store.add_thread('fixture', 'curiosity', f'話題{idx}', LONG, f'test:{idx}')
    share = next(t for t in store.list_threads('fixture') if t['id'] == share_id)
    monkeypatch.setattr('cbs.sharing.share_candidates', lambda *args, **kwargs: [share])
    pipeline.client.inner_update_responses = [{
        'feeling': {'sentence': '落ち着いている。', 'levels': {'energy': 'ふつう', 'social': 'ふつう', 'concern': 'なし'}},
        'wants': [{'thread_ref': f'thread:{hidden_id}', 'direction': '気にかける', 'motive': '結果が気になる。',
                   'topic': '候補外', 'detail': '結果を待つ', 'weight': .4, 'trigger_ref': 'test:unseen'}],
    }]
    update_inner(pipeline, 'test:event', {'kind': 'test'})
    context = call_context(pipeline, 'InnerUpdate')
    ids = {t['id'] for t in context['wants']}
    assert len(ids) == 30 and share_id in ids and hidden_id not in ids
    assert all(t['detail'] == LONG[:300] and 'character_id' not in t for t in context['wants'])
    saved = next(t for t in store.list_threads('fixture', with_history=True) if t['id'] == hidden_id)
    assert saved['trigger_ref'] == 'test:unseen' and saved['motive'] == '結果が気になる。' and saved['history']


def test_voice_reveal_and_now_summary_inputs(pipeline, interest_ids):
    trace = {}
    voice_call(pipeline, 'note_monologue', Monologue, {'event': {}}, lambda e: [e.text], purpose='autonomy', trace=trace)
    voice_interests = call_context(pipeline, 'VoiceCheck')['packet']['interests']
    assert_light_interests(voice_interests, 30, time=True)

    pipeline.client.json_responses = [{'L1': 'ひとこと', 'L2': '手がかり', 'L3': '出来事の全体'}]
    result = generate_truth(pipeline.character, pipeline.store, pipeline.client, pipeline.config, 'secret_lottery')
    assert result['generated']
    reveal_interests = call_context(pipeline, 'RevealTruth')['interests']
    assert_light_interests(reveal_interests, 30)

    daily_maintenance(pipeline)
    current = call_context(pipeline, 'NowSummary')['interests']
    assert_light_interests(current, 40, time=True)
    for items in (voice_interests, reveal_interests, current):
        ids = {i['id'] for i in items}
        assert {interest_ids[0], interest_ids[1]} <= ids and interest_ids[47] not in ids


@pytest.mark.parametrize(('followups', 'embed_ok'), [(True, True), (True, False), (False, True)])
def test_episodizer_selects_threads_facts_and_interests(pipeline, interest_ids, monkeypatch, followups, embed_ok):
    store = pipeline.store
    follow = store.add_thread('fixture', 'follow_up', LONG, LONG, 'test:used', due_at=RECENT)
    expired = store.add_thread('fixture', 'follow_up', LONG, LONG, 'test:expired')
    dropped = store.add_thread('fixture', 'follow_up', LONG, LONG, 'test:dropped')
    newest = [store.add_thread('fixture', 'curiosity', LONG, LONG, f'test:{idx}') for idx in range(45)][-1]
    public_ids = []
    with store.connect() as db:
        for id_, status in ((follow, 'used'), (expired, 'expired'), (dropped, 'dropped')):
            db.execute('UPDATE threads SET status=?,updated_at=? WHERE id=?', (status, OLD, id_))
        for idx in range(70):
            at = RECENT if idx == 1 else OLD
            vector = [0, 1] if idx == 0 else [1, 0]
            fact = db.execute("INSERT INTO user_facts (character_id,content,learned_at,last_confirmed_at,importance,pinned,embedding) "
                "VALUES ('fixture',?,?,?,?,0,?)", (f'事実{idx}', at, at, idx / 100, pack_vector(vector)))
            public_ids.append(fact.lastrowid)
        private = db.execute("INSERT INTO user_facts (character_id,content,learned_at,last_confirmed_at,importance,pinned,private,"
            "private_category) VALUES ('fixture','私的な話題',?,?,0,0,1,'temporary_health')", (OLD, OLD)).lastrowid
    session_id = store.create_session('fixture')['id']
    store.add_turn(session_id, '話題を覚えて', 'うん', {})
    store.sweep_conversations(session_id=session_id, force=True)
    [job] = store.memory_jobs(character_id='fixture')
    fake_embed = pipeline.client.embed

    def embed(texts, model=None, *, role='document'):
        if role == 'query':
            assert texts == ['話題を覚えて\nうん']
            if not embed_ok:
                raise RuntimeError('Fake embedding failure')
            return [[0, 1]]
        return fake_embed(texts, model, role=role)

    monkeypatch.setattr(pipeline.client, 'embed', embed)
    episodize(pipeline, job, followups=followups)
    context = call_context(pipeline, 'EpisodizerOutput')
    assert context['existing_context_is_subset'] and ('import_context' in context) is (not followups)
    threads = context['current_threads']
    assert len(threads) == 40 and threads[0]['id'] == follow and threads[0]['status'] == 'used'
    assert threads[1]['id'] == newest and {expired, dropped}.isdisjoint(t['id'] for t in threads)
    assert all(set(t) <= {'id', 'ref', 'kind', 'status', 'topic', 'detail', 'due_at', 'source_ref'} for t in threads)
    assert all(t['topic'] == LONG[:120] and t['detail'] == LONG[:200] for t in threads)
    facts = context['current_user_facts']
    assert len(facts) == 64 and all('embedding' not in f for f in facts)
    fact_ids = {f['id'] for f in facts}
    assert public_ids[1] in fact_ids and (public_ids[0] in fact_ids) is embed_ok
    assert context['private_facts_policy'][0]['id'] == private
    interests = context['current_interests']
    assert_light_interests(interests, 40, time=True)
    sent = {i['id'] for i in interests}
    assert {interest_ids[0], interest_ids[1]} <= sent and (interest_ids[2] in sent) is embed_ok
    assert store.list_memory_episodes('fixture')


def test_packet_bounds_activities_interests_and_ledger(character):
    current = clock.stamp(RECENT)
    history = [{'operation': operation, 'before': {'topic': LONG}, 'after': {'detail': LONG}, 'created_at': OLD}
               for operation in ('old', 'change', 'weaken')]
    interest = {'id': 17, 'topic': LONG, 'detail': LONG, 'kind': 'like', 'status': 'established', 'origin': 'author',
                'elaborate': 'keep', 'importance': .7, 'mention_count': 2, 'first_seen': OLD, 'last_seen': RECENT,
                'history': history, 'evidence': ['internal'], 'embedding': b'internal'}
    candidate = {**interest, 'id': 18, 'ref': 'interest:18', 'status': 'fading', 'time': clock.stamp(OLD, RECENT)}
    activities = [{'id': i, 'ref': f'activity:{i}', 'kind': 'research', 'topic': LONG, 'summary': LONG,
                   'created_at': OLD, 'trace_json': 'internal', 'sources_json': 'internal',
                   'sources': [{'title': '出典', 'uri': f'https://example.org/{n}', 'observed_at': OLD,
                                'snippet': LONG, 'raw': 'internal'} for n in range(7)]} for i in (5, 4, 3, 2)]
    ledger = {'plan_id': 1, 'state': 'agreed', 'content': LONG, 'scheduled_date': '2026-12-10',
              'events': ['internal'], 'parent_event': 2, 'source_turn': 1}
    judge = PreJudge(memory_use=[{'ref': 'interest:18', 'relevant_now': 'yes', 'counterevidence': 'yes', 'continuation': 'no'}])
    packet = assemble_packet(character, judge, current_datetime=current, interests=[interest],
                             candidate_memories=[candidate], activities=activities, active_plans=[ledger])
    assert [a['id'] for a in packet['activities']] == [5, 4, 3]
    for activity in packet['activities']:
        assert len(activity['summary']) == 600 and len(activity['sources']) == 5
        assert activity['sources'][0] == {'title': '出典', 'url': 'https://example.org/0', 'observed_at': OLD, 'snippet': LONG[:150]}
        assert {'trace_json', 'sources_json'}.isdisjoint(activity)
    assert_light_interests(packet['interests'], 2, time=True, history=True)
    assert packet['counterevidence_memories'] == [packet['interests'][1]]
    for item in packet['interests']:
        assert item['elaborate'] == 'keep' and item['history'] == [
            {'operation': operation, 'before': {'topic': LONG[:120]}, 'after': {'detail': LONG[:120]}}
            for operation in ('change', 'weaken')]
    [plan] = packet['unfinished_ledger']
    assert plan['content'] == LONG[:200] and plan['state'] == 'agreed' and plan['plan_id'] == 1
    assert 'scheduled_time' in plan and {'events', 'parent_event', 'source_turn'}.isdisjoint(plan)


def test_check_and_extract_start_with_identical_static_context(pipeline):
    pipeline.client.json_responses = [{'problems': []}]
    requests = pipeline.store.current_requests(pipeline.character)
    packet = {'partner_requests': requests, 'canon_facts': [], 'unfinished_ledger': []}
    context = {'packet': packet, 'ai_question': 'immersive', 'user_text': 'こんにちは'}
    trace = {}
    for schema in (Check, Extract):
        assert pipeline._judge_reply(trace, schema.__name__, context, 'こんにちは。', schema) is not None
    prefix = character_prefix(pipeline.character) + prompt_context(requests) + '\n\n'
    assert trace['Check']['request']['system'] == prefix + read_prompt('check')
    assert trace['Extract']['request']['system'] == prefix + read_prompt('extract')
