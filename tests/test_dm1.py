import json

import pytest

from cbs import clock
from cbs.candidates import cap_candidates, source_documents
from cbs.config import MemoryConfig
from cbs.import_jobs import ImportJobs
from cbs.llm import FakeLLMClient
from cbs.memory import retrieve
from cbs.pipeline import PACKET_STABLE_KEYS, PreJudge, assemble_packet, split_actor_packet
from cbs.storage import pack_vector
from shared_helpers import payload, preview, run


def add_episode(store, conversation_id, summary, started, ended, vector=None, *, status='active', created=None):
    with store.connect() as db:
        row = db.execute(
            'INSERT INTO memory_episodes (character_id,conversation_id,summary,details,started_at,ended_at,'
            'embedding,importance,pinned,status,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
            ('fixture', conversation_id, summary, summary, started, ended,
             pack_vector(vector) if vector is not None else None, .5, True, status, created or ended))
        return f'memory:{row.lastrowid}'


def memory_use(ref):
    return {'ref': ref, 'relevant_now': 'yes', 'counterevidence': 'no', 'continuation': 'no'}


def test_topic_change_uses_one_batch_and_both_vectors_for_retrieval_and_cap(pipeline):
    store = pipeline.store
    past = '2026-10-11 12:00'
    with clock.at('2026-10-12 20:00'):
        cv = store.prepare_conversation(store.create_session('fixture')['id'])
        for i in range(9):
            add_episode(store, cv, f'長い別の話題 {i}', past, past, [.8, .6])
        tea = add_episode(store, cv, '茶葉を買った', past, past, [0, 1])
        text = '茶葉を使おうかな'
        recent = [{'user_text': '前々回の話題', 'assistant_text': '前々回の返事'}] + [
            {'user_text': '別の長い話題' * 40, 'assistant_text': '別の長い返事' * 40} for _ in range(2)]
        context_query = '\n'.join([*[f"ユーザー: {t['user_text']}\nパートナー: {t['assistant_text']}"
                                     for t in recent[-2:]], text])
        pipeline.client = FakeLLMClient(embedding_responses=[[[1, 0], [0, 1]]])
        retrieved = retrieve(pipeline, text, recent)
        assert pipeline.client.embedding_calls == [
            {'texts': [context_query, text], 'role': 'query', 'model': pipeline.config.models.embedding}]
        assert retrieved.query_vector == [1, 0]
        assert retrieved.query_vectors == ([1, 0], [0, 1])
        assert retrieved[0]['ref'] == tea and retrieved[0]['similarity'] == 1

        pipeline.config.memory = MemoryConfig(candidate_max=1, candidate_min_per_kind={})
        canon = [{'ref': 'canon:1', 'content': '直前の話題'}, {'ref': 'canon:2', 'content': '茶葉の話'}]
        documents = source_documents(pipeline, canon)
        with store.connect() as db:
            db.executemany('INSERT INTO reply_embeddings VALUES (?, ?)',
                           [(doc[3], pack_vector(v)) for doc, v in zip(documents, ([.8, .6], [0, 1]))])
        assert cap_candidates(pipeline, canon, text, recent, retrieved) == [canon[1]]
        assert len(pipeline.client.embedding_calls) == 1

        single = retrieve(pipeline, text, [])
        assert single.query_vectors == (single.query_vector,)
        assert pipeline.client.embedding_calls[-1]['texts'] == [text]
        assert len(retrieve(pipeline, '  ', recent).query_vectors) == 1


def test_today_survives_cap_and_reaches_pre_judge(pipeline):
    store = pipeline.store
    pipeline.config.memory = store.memory_config = MemoryConfig(
        candidate_max=5, candidate_min_per_kind={'memory': 2, 'canon': 1},
        today_episode_max=2, live_chunk_exchanges=40)
    with clock.at('2026-10-12 20:00'):
        sid = store.create_session('fixture')['id']
        cv = store.prepare_conversation(sid)
        for i in range(10):
            add_episode(store, cv, str(i), '2026-10-11 12:00', '2026-10-11 12:00', [1, 0])
        older = add_episode(store, cv, '朝の話', '2026-10-12 08:00', '2026-10-12 08:10', [0, 1])
        tea = add_episode(store, cv, '茶葉', '2026-10-12 14:00', '2026-10-12 14:10', [0, 1])
        scone = add_episode(store, cv, '焼き菓子', '2026-10-12 14:05', '2026-10-12 14:10')
        for _ in range(12):
            store.add_turn(sid, '別の話題', 'そうだったんだ', {}, conversation_id=cv)
        store.add_canon('fixture', 'daily_life', 'いつもの暮らし')

        pipeline.client = FakeLLMClient(json_responses=[{'memory_use': [memory_use(tea)]}, {'problems': []}])
        result = pipeline.run(sid, '昼の茶葉を使おうかな')
        pipeline.wait_for_steward()
        pipeline._embedding_warmer.wait()

    call = next(c for c in pipeline.client.calls if c.get('schema', {}).get('title') == 'PreJudge')
    candidates = json.loads(call['messages'][0]['content'])['candidate_memories']
    assert len(candidates) == 5
    assert [m['ref'] for m in candidates if m.get('retrieval_reason') == 'today'] == [scone, tea]
    assert all(m['ref'] != older for m in candidates)
    assert next(m for m in candidates if m['ref'] == tea)['similarity'] == 0
    assert len([c for c in pipeline.client.embedding_calls if c['role'] == 'query']) == 1
    assert all('焼き菓子' not in text for c in pipeline.client.embedding_calls for text in c['texts'])
    packet = store.get_trace(result['turn_id'])['Packet']['output']
    assert [m['ref'] for m in packet['memory_episodes']] == [tea]


@pytest.mark.parametrize('recent_timestamp', [{'user_time': {'iso': '2026-10-12 09:00'}},
                                              {'created_at': '2026-10-12 09:00'}])
def test_today_uses_four_am_and_excludes_episodes_fully_in_recent(pipeline, recent_timestamp):
    store = pipeline.store
    with clock.at('2026-10-12 20:00'):
        cv = store.prepare_conversation(store.create_session('fixture')['id'])
        prior = add_episode(store, cv, '前日', '2026-10-12 03:00', '2026-10-12 03:59',
                            created='2026-10-12 04:30')
        at_four = add_episode(store, cv, '朝四時', '2026-10-12 03:50', '2026-10-12 04:00')
        overlap = add_episode(store, cv, '一部重複', '2026-10-12 08:59', '2026-10-12 10:00', [1, 0])
        full = add_episode(store, cv, '全て重複', '2026-10-12 09:00', '2026-10-12 10:00', [1, 0])
        archived = add_episode(store, cv, 'アーカイブ', '2026-10-12 07:00', '2026-10-12 07:30',
                                status='archived')
        recent = [{'user_text': '最近', 'assistant_text': '返事', **recent_timestamp}]
        retrieved = retrieve(pipeline, '話題', recent)

    assert {m['ref'] for m in retrieved if m.get('retrieval_reason') == 'today'} == {at_four, overlap}
    assert all(m['ref'] not in {prior, archived} or m.get('retrieval_reason') == 'landmark' for m in retrieved)
    assert any(m['ref'] == full and 'retrieval_reason' not in m for m in retrieved)
    [tagged_overlap] = [m for m in retrieved if m['ref'] == overlap]
    assert (tagged_overlap['similarity'], tagged_overlap['strength'], tagged_overlap['rank']) == (1, .5, 1)


@pytest.mark.parametrize('cap', [3, 4])
def test_today_uses_only_spare_slots_after_minima_and_archive_rescue(pipeline, cap):
    store = pipeline.store
    pipeline.config.memory = MemoryConfig(candidate_max=cap, candidate_min_per_kind={'memory': 2, 'fact': 1})
    past = '2026-10-11 12:00'
    with clock.at('2026-10-12 20:00'):
        cv = store.prepare_conversation(store.create_session('fixture')['id'])
        strong = add_episode(store, cv, '強い手がかり', past, past, [1, 0], status='archived')
        source = add_episode(store, cv, '事実の出典', past, past, [0, 1], status='archived')
        older = add_episode(store, cv, '朝', '2026-10-12 08:00', '2026-10-12 08:00', [0, 1])
        newer = add_episode(store, cv, '昼', '2026-10-12 12:00', '2026-10-12 12:00', [0, 1])
        with store.connect() as db:
            fact_id = db.execute(
                'INSERT INTO user_facts (character_id,content,learned_at,last_confirmed_at,'
                'source_episode,importance,pinned,embedding) VALUES (?,?,?,?,?,?,?,?)',
                ('fixture', '関連する事実', past, past, int(source.split(':')[1]), .5, True,
                 pack_vector([1, 0]))).lastrowid
        retrieved = retrieve(pipeline, '話題', [])
        selected = cap_candidates(pipeline, retrieved, '話題', [], retrieved)

    assert len(selected) == cap
    assert {m['ref'] for m in selected[:3]} == {strong, source, f'fact:{fact_id}'}
    assert next(m for m in selected if m['ref'] == source)['retrieval_reason'] == 'fact_source'
    assert [m['ref'] for m in selected[3:]] == ([newer] if cap == 4 else [])
    assert all(m['ref'] != older for m in selected)


@pytest.mark.parametrize(('max_exchanges', 'size'), [(40, 12), (2, 2)])
def test_live_chunks_are_queued_and_processed_after_extract(pipeline, max_exchanges, size):
    store = pipeline.store
    pipeline.config.memory.max_exchanges = max_exchanges
    with clock.at('2026-10-12 12:00'):
        sid = store.create_session('fixture')['id']
        turns = [store.add_turn(sid, '会話', '返事', {}) for _ in range(size - 1)]
        assert not store.memory_jobs()
        turns.append(store.add_turn(sid, '会話', '返事', {}))
        [job] = store.memory_jobs()
        assert (job['first_turn'], job['last_turn']) == (turns[0], turns[-1])
        assert store.list_conversations()[0]['status'] == 'open'

        pipeline._after_extract(turns[-1], PreJudge(), False)
        pipeline.wait_for_steward()
        [episode] = store.list_memory_episodes('fixture')
        assert episode['job_id'] == job['id']
        assert not store.memory_jobs()


def test_import_keeps_forty_exchange_chunks_and_unsplit_tails(pipeline):
    with clock.at('2026-10-12 12:00'):
        entry = payload(at=clock.iso())
        pair = entry['messages']
        with clock.at('2026-10-12 13:00'):
            later_pair = payload(at=clock.iso())['messages']
        entry['messages'] = pair * 53 + later_pair * 14
        jobs = ImportJobs(lambda _: pipeline)
        _, quote = preview(jobs, pipeline, [entry])
        assert quote['chunks'] == 3
        assert run(jobs, pipeline, quote)['status'] == 'completed'

    with pipeline.store.connect() as db:
        chunks = db.execute('SELECT first_turn,last_turn FROM memory_jobs ORDER BY first_turn').fetchall()
    assert [row['last_turn'] - row['first_turn'] + 1 for row in chunks] == [40, 13, 14]


def test_today_memory_only_changes_turn_packet(pipeline):
    assert PACKET_STABLE_KEYS == (
        'character_id', 'display_name', 'summary', 'world', 'expression', 'beliefs', 'communication',
        'signatures', 'tensions', 'past_guidance', 'author_look', 'partner_requests', 'private_facts_policy',
        'world_facts', 'shared_diary', 'now_summary', 'important_days', 'reading_progress', 'activities',
        'life_events', 'unfinished_ledger', 'feeling',
    )
    store = pipeline.store
    with clock.at('2026-10-12 20:00'):
        cv = store.prepare_conversation(store.create_session('fixture')['id'])
        ref = add_episode(store, cv, 'お茶の話', '2026-10-12 14:00', '2026-10-12 14:05')
        judge = PreJudge(memory_use=[memory_use(ref)])
        empty = assemble_packet(pipeline.character, judge)
        with_today = assemble_packet(pipeline.character, judge, candidate_memories=retrieve(pipeline, 'お茶', []))
    empty_stable, empty_turn = split_actor_packet(empty)
    today_stable, today_turn = split_actor_packet(with_today)
    assert json.dumps(empty_stable, ensure_ascii=False) == json.dumps(today_stable, ensure_ascii=False)
    assert not empty_turn['memory_episodes']
    assert [m['ref'] for m in today_turn['memory_episodes']] == [ref]


def test_today_packet_memories_bounds_dedupes_and_hides_private(pipeline):
    from cbs.memory import today_packet_memories
    from cbs.situation import save_situation

    store = pipeline.store
    with clock.at('2026-10-12 20:00'):
        sid = store.create_session('fixture')['id']
        cv = store.prepare_conversation(sid)
        t1 = store.add_turn(sid, '昼の会話', '返事', {}, created_at='2026-10-12T13:00:00+09:00', assistant_at='2026-10-12T13:00:10+09:00')
        t2 = store.add_turn(sid, '病院の話', '返事', {}, created_at='2026-10-12T14:00:00+09:00', assistant_at='2026-10-12T14:00:10+09:00')
        with store.connect() as db:
            db.execute("INSERT OR IGNORE INTO memory_jobs(conversation_id,first_turn,last_turn,status) VALUES (?,?,?,'completed')", (cv, t1, t1))
            j1 = db.execute('SELECT id FROM memory_jobs WHERE first_turn=? AND last_turn=?', (t1, t1)).fetchone()[0]
            cv2 = db.execute('SELECT conversation_id FROM turns WHERE id=?', (t2,)).fetchone()[0]
            db.execute("INSERT OR IGNORE INTO memory_jobs(conversation_id,first_turn,last_turn,status) VALUES (?,?,?,'completed')", (cv2, t2, t2))
            j2 = db.execute('SELECT id FROM memory_jobs WHERE first_turn=? AND last_turn=?', (t2, t2)).fetchone()[0]
            ep_public = db.execute(
                "INSERT INTO memory_episodes(character_id,conversation_id,job_id,started_at,ended_at,summary,details,importance,pinned,status,created_at) VALUES (?,?,?,?,?,?,?,?,?,'active',?)",
                ('fixture', cv, j1, '2026-10-12T13:00:00+09:00', '2026-10-12T13:05:00+09:00', '茶葉を買った', 'メイドカフェで茶葉を買った' * 40, 0.5, 0, '2026-10-12T13:05:00+09:00'),
            ).lastrowid
            ep_private_fact = db.execute(
                "INSERT INTO memory_episodes(character_id,conversation_id,started_at,ended_at,summary,details,importance,pinned,status,created_at) VALUES (?,?,?,?,?,?,?,?,'active',?)",
                ('fixture', cv, '2026-10-12T13:30:00+09:00', '2026-10-12T13:35:00+09:00', '通院の話', '再検査の予定', 0.5, 0, '2026-10-12T13:35:00+09:00'),
            ).lastrowid
            ep_private_sit = db.execute(
                "INSERT INTO memory_episodes(character_id,conversation_id,job_id,started_at,ended_at,summary,details,importance,pinned,status,created_at) VALUES (?,?,?,?,?,?,?,?,?,'active',?)",
                ('fixture', cv2, j2, '2026-10-12T14:00:00+09:00', '2026-10-12T14:05:00+09:00', '待合室の話', '病院の待合室', 0.5, 0, '2026-10-12T14:05:00+09:00'),
            ).lastrowid
            ep_selected = db.execute(
                "INSERT INTO memory_episodes(character_id,conversation_id,started_at,ended_at,summary,details,importance,pinned,status,created_at) VALUES (?,?,?,?,?,?,?,?,'active',?)",
                ('fixture', cv, '2026-10-12T15:00:00+09:00', '2026-10-12T15:05:00+09:00', 'すでに選択済み', '重複除外対象', 0.5, 0, '2026-10-12T15:05:00+09:00'),
            ).lastrowid
            db.execute(
                "INSERT INTO user_facts(character_id,content,source_episode,importance,pinned,learned_at,last_confirmed_at,status,private,private_category) VALUES (?,?,?,?,?,?,?,'current',1,'temporary_health')",
                ('fixture', '再検査がある', ep_private_fact, 0.5, 0, '2026-10-12T13:35:00+09:00', '2026-10-12T13:35:00+09:00'),
            )
            save_situation(db, {'id': t2, 'character_id': 'fixture', 'created_at': '2026-10-12T14:00:00+09:00', 'assistant_at': '2026-10-12T14:00:10+09:00'},
                           {'op': 'set', 'co_presence': 'together', 'frame': '一緒に外出中', 'partner_state': None, 'user_state': None,
                            'ends': 'today', 'until_date': None, 'private': True, 'confirmed_frame': True, 'confirmed_co_presence': True},
                           pipeline.config.situation)
        items = today_packet_memories(
            store, 'fixture', store.list_memory_episodes('fixture'),
            [{'id': 999, 'user_time': {'iso': '2026-10-12T19:00:00+09:00'}}],
            limit=6, exclude_ids={ep_selected}, current='2026-10-12T20:00:00+09:00',
        )
    assert [m['id'] for m in items] == [ep_public]
    assert len(items[0]['details']) == 500
    assert 'today_memories' not in PACKET_STABLE_KEYS
    stable_a, turn_a = split_actor_packet({'character_id': 'fixture', 'today_memories': []})
    stable_b, turn_b = split_actor_packet({'character_id': 'fixture', 'today_memories': items})
    assert json.dumps(stable_a, ensure_ascii=False) == json.dumps(stable_b, ensure_ascii=False)
    assert [m['id'] for m in turn_b['today_memories']] == [ep_public]
