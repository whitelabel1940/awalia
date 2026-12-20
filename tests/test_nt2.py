import json
from datetime import date, datetime, timedelta, timezone
from shutil import copytree

from fastapi.testclient import TestClient

from cbs.note import timeline_entries, timeline_weeks
from cbs.web import create_app


def activity(db, cid, at, *, kind='daily_life', status='completed', note=None, sources=(), summary='活動のまとめ'):
    run = db.execute("INSERT INTO inner_life_runs (character_id,created_at,action,reason,status,trace_json) "
                     "VALUES (?,?,'test','','completed','{}')", (cid, at)).lastrowid
    aid = db.execute('INSERT INTO activities (character_id,run_id,kind,topic,summary,sources_json,created_at,status) '
                     'VALUES (?,?,?,?,?,?,?,?)',
                     (cid, run, kind, '活動の題', summary, json.dumps(sources), at, status)).lastrowid
    if note is not None:
        db.execute("INSERT INTO note_entries (character_id,kind,source_id,text,created_at) VALUES (?,'activity',?,?,?)",
                   (cid, aid, json.dumps(note), at))
    return aid


def monologue(db, cid, at, ref, text):
    return db.execute('INSERT INTO monologues (character_id,created_at,trigger_ref,text) VALUES (?,?,?,?)',
                      (cid, at, ref, text)).lastrowid


def expression(db, cid, at, ref, value):
    db.execute("INSERT INTO inner_states (character_id,created_at,trigger_ref,current_expression,sentence,levels_json) "
               "VALUES (?,?,?,?,'','{}')", (cid, at, ref, value))


def test_timeline_merges_events_in_local_time_without_duplicates(store):
    cid = 'fixture'
    sunday = '2026-11-22T23:59:59.999999'
    monday = '2026-11-23T00:00:00'
    monday_utc = datetime.fromisoformat(monday).astimezone(timezone.utc).isoformat()
    with store.connect() as db:
        legacy = activity(db, cid, sunday, summary='朝の一人称まとめ', note={'impression': 'パートナーは苦笑いしたようだ。'})
        first = activity(db, cid, monday_utc, note={'impression': '活動の感想'})
        old_note = activity(db, cid, monday, kind='self_reflection', summary='', note={'summary': '古い要約'})
        monologue(db, cid, monday, f'activity:{first}', '前の独り言')
        monologue(db, cid, '2026-11-23T00:00:00.000002', f'activity:{first}', '同刻の前の独り言')
        monologue(db, cid, '2026-11-23T00:00:00.000002', f'activity:{first}', '新しい独り言')
        monologue(db, cid, '2026-11-23T00:00:00.000001', f'activity:{first}', '後から保存した前の独り言')
        expression(db, cid, monday, f'activity:{first}', 'sad')
        expression(db, cid, '2026-11-23T00:00:00.000002', f'activity:{first}', 'smile')
        expression(db, cid, '2026-11-23T00:00:00.000001', f'activity:{first}', 'pout')
        expression(db, 'other', '2026-11-23T03:00:00', f'activity:{first}', 'shy')
        expression(db, 'other', monday, f'activity:{old_note}', 'shy')
        monologue(db, cid, sunday, 'memory_job:1', '古い会話の余韻')
        conversation = monologue(db, cid, monday, 'memory_job:1', '会話の余韻')
        gap = monologue(db, cid, monday, 'gap:1', '考えが浮かんだ')
        expression(db, cid, monday, 'gap:1', 'thinking')
        expression(db, cid, monday, 'gap:1', 'invalid')
        future = monologue(db, cid, monday, 'another:1', 'また思い出した')
        running = activity(db, cid, monday, status='running', note={'title': 'まだ途中'})
        monologue(db, cid, monday, f'activity:{running}', '途中の活動の独り言')
        monologue(db, cid, monday, 'activity:99999', '活動なし')
        activity(db, cid, monday)
        activity(db, 'other', monday, note={'impression': '別の人物'})
        monologue(db, 'other', monday, 'gap:1', '別の人物の独り言')

    assert timeline_weeks(store, cid) == [
        {'week_start': '2026-11-23', 'count': 5, 'loaded': True},
        {'week_start': '2026-11-16', 'count': 1, 'loaded': True},
    ]
    entries = timeline_entries(store, cid, since='2026-11-23', until='2026-11-30')
    assert [(e['id'], e['source'], e['kind'], e['expression'], e['text']) for e in entries] == [
        (f'monologue:{future}', 'monologue', None, 'neutral', 'また思い出した'),
        (f'monologue:{gap}', 'gap', None, 'neutral', '考えが浮かんだ'),
        (f'monologue:{conversation}', 'conversation', None, 'neutral', '会話の余韻'),
        (f'activity:{old_note}', 'activity', 'self_reflection', 'neutral', '古い要約'),
        (f'activity:{first}', 'activity', 'daily_life', 'smile', '新しい独り言'),
    ]
    assert [(e['date'], e['time'], e['card']) for e in entries] == [('2026-11-23', '00:00', None)] * 5
    assert entries[2]['created_at'] == monday  # No matching memory_jobs row.
    assert entries[-1]['created_at'] == monday_utc
    assert [(e['id'], e['text']) for e in timeline_entries(store, cid, until='2026-11-23')] == [
        (f'activity:{legacy}', '朝の一人称まとめ'),
    ]


def test_timeline_dates_conversation_monologues_by_chunk_end(store):
    cid = 'fixture'
    first_reply = '2026-11-22T22:55:00'
    second_turn = '2026-11-22T23:50:00'
    last_activity = '2026-11-23T08:50:00'
    processed = '2026-11-23T09:13:00'
    sid = store.create_session(cid)['id']
    conversation = store.prepare_conversation(sid, '2026-11-22T22:50:00')
    first = store.add_turn(sid, '会話のはじめ', '返事', {}, conversation_id=conversation,
                           created_at='2026-11-22T22:50:00', assistant_at=first_reply)
    second = store.add_turn(sid, '会話の続き', '返事', {}, conversation_id=conversation,
                            created_at=second_turn, assistant_at=second_turn)
    with store.connect() as db:
        db.execute('UPDATE turns SET assistant_at=NULL WHERE id=?', (second,))
        db.execute('UPDATE conversations SET last_activity_at=? WHERE id=?', (last_activity, conversation))
        db.executemany('INSERT INTO memory_jobs (id,conversation_id,first_turn,last_turn) VALUES (?,?,?,?)',
                       [(1, conversation, first, first), (2, conversation, second, second),
                        (3, conversation, first, 99999)])
        newest = monologue(db, cid, processed, 'memory_job:1', '最初の区切りの最新の余韻')
        monologue(db, cid, '2026-11-23T09:00:00', 'memory_job:1', '最初の区切りの古い余韻')
        second_mono = monologue(db, cid, processed, 'memory_job:2', '次の区切りの余韻')
        fallback = monologue(db, cid, processed, 'memory_job:3', '最終ターンがない余韻')
        gap = monologue(db, cid, '2026-11-22T23:45:00', 'gap:1', 'ふとした気持ち')

    assert timeline_weeks(store, cid) == [
        {'week_start': '2026-11-23', 'count': 1, 'loaded': True},
        {'week_start': '2026-11-16', 'count': 3, 'loaded': True},
    ]
    old_week = timeline_entries(store, cid, since='2026-11-16', until='2026-11-23')
    assert [(e['id'], e['created_at'], e['date'], e['time']) for e in old_week] == [
        (f'monologue:{second_mono}', second_turn, '2026-11-22', '23:50'),
        (f'monologue:{gap}', '2026-11-22T23:45:00', '2026-11-22', '23:45'),
        (f'monologue:{newest}', first_reply, '2026-11-22', '22:55'),
    ]
    new_week = timeline_entries(store, cid, since='2026-11-23', until='2026-11-30')
    assert [(e['id'], e['created_at'], e['date'], e['time']) for e in new_week] == [
        (f'monologue:{fallback}', last_activity, '2026-11-23', '08:50'),
    ]


def test_timeline_reuses_public_cards_and_respects_monologue_setting(store):
    cid, at = 'fixture', '2026-11-23T16:15:00'
    book = {'title': '本', 'chunk_number': 2, 'chunk_count': 7}
    observed = {'title': '探した品', 'observed_at': at, 'uri': 'https://example.invalid/item'}
    private = {'title': '内部資料', 'internal': True, 'observed_at': at}
    research = [{'title': '参照1'}, {'title': '参照1'}, private] + [{'title': f'参照{i}'} for i in range(2, 7)]
    sources = {'read_book': [book], 'browse_shopping': [private, observed], 'research': research,
               'world_activity': [{'title': '世界内の本'}, private]}
    card_kinds = ('research', 'read_source', 'read_book', 'watch_video', 'read_wikipedia', 'browse_shopping', 'world_activity')
    with store.connect() as db:
        for kind in (*card_kinds, 'daily_life', 'self_reflection', 'reflect', 'prepare_share'):
            aid = activity(db, cid, at, kind=kind, sources=sources.get(kind, []),
                           note={'title': '手帖の題', 'summary': '手帖のまとめ', 'impression': '手帖の感想'})
            monologue(db, cid, at, f'activity:{aid}', 'その時の独り言')
        mono_only = activity(db, cid, at, kind='daily_life')
        monologue(db, cid, at, f'activity:{mono_only}', 'まとめ作成前の独り言')
        monologue(db, cid, at, 'memory_job:1', '会話の余韻')
        monologue(db, cid, at, 'gap:1', 'ふとした気持ち')

    rows = timeline_entries(store, cid)
    cards = {e['kind']: e['card'] for e in rows if e['card']}
    assert set(cards) == set(card_kinds)
    assert cards['research'] == {'title': '手帖の題', 'summary': '手帖のまとめ', 'in_world': False,
                                 'sources': [{'title': f'参照{i}'} for i in range(1, 6)]}
    assert cards['read_book']['title'] == '本（2 / 7）'
    assert cards['browse_shopping']['sources'] == [observed]
    assert cards['world_activity']['in_world'] and cards['world_activity']['sources'] == [{'title': '世界内の本'}]
    assert next(e['text'] for e in rows if e['id'] == f'activity:{mono_only}') == 'まとめ作成前の独り言'
    hidden = timeline_entries(store, cid, include_monologues=False)
    assert {e['source'] for e in hidden} == {'activity'}
    assert [(e['id'], e['text']) for e in hidden] == [
        (e['id'], None if e['kind'] in card_kinds else '活動のまとめ')
        for e in rows if e['source'] == 'activity']
    assert timeline_weeks(store, cid, include_monologues=False)[0]['count'] == len(hidden)


def test_timeline_excludes_prepare_share_with_saved_note_and_monologue(store):
    cid, at = 'fixture', '2026-11-23T16:15:00'
    with store.connect() as db:
        aid = activity(db, cid, at, kind='prepare_share', note={'impression': '会話の準備'})
        monologue(db, cid, at, f'activity:{aid}', '話す内容を整えた')

    for show in (True, False):
        assert timeline_entries(store, cid, include_monologues=show) == []
        assert timeline_weeks(store, cid, include_monologues=show) == []


def test_note_timeline_api_archive_validation_and_character_scope(pipeline):
    p, cid = pipeline, pipeline.config.character.id
    start = date(2026, 11, 23)
    other = p.characters_root / 'other'
    copytree(p.characters_root / cid, other)
    model = other / 'model.yaml'
    model.write_text(model.read_text(encoding='utf-8').replace('character_id: fixture', 'character_id: other'), encoding='utf-8')
    with p.store.connect() as db:
        for offset in (0, 1, 3, 4, 7):
            at = f'{start - timedelta(weeks=offset)}T12:00:00'
            activity(db, cid, at, note={'title': f'週{offset}', 'summary': '要約', 'impression': '感想'})
            monologue(db, cid, at, f'gap:{offset}', f'週{offset}の独り言')
        activity(db, 'other', f'{start}T13:00:00', note={'title': '別の手帖', 'impression': '別の感想'})
        monologue(db, 'other', f'{start}T14:00:00', 'gap:0', '別の独り言')

    client = TestClient(create_app(p, characters_root=p.characters_root))
    note = client.get('/api/note').json()
    assert [w['loaded'] for w in note['timeline_weeks']] == [True, True, True, True, False]
    assert [w['count'] for w in note['timeline_weeks']] == [2] * 5
    assert len(note['timeline']) == 8 and len(note['activities']) == 4
    assert note['today_haru'] == '週7の独り言' and len(note['activity_weeks']) == 5
    endpoint = '/api/note/timeline'
    old = client.get(endpoint, params={'week': (start - timedelta(weeks=7)).isoformat()}).json()['timeline']
    assert {e['text'] for e in old} == {'週7の独り言', '活動のまとめ'}
    assert client.get(endpoint, params={'week': '2020-01-06'}).json() == {'timeline': []}
    assert client.get(endpoint).status_code == 422
    for week in ('2026-11-24', '2026-02-30', '20261123', '9999-12-27'):
        response = client.get(endpoint, params={'week': week})
        assert response.status_code == 422
        assert response.json()['detail'] == '週の開始日（月曜日）を確認してください。'
    other_rows = client.get(endpoint, params={'week': start.isoformat(), 'character_id': 'other'}).json()['timeline']
    assert [e['text'] for e in other_rows] == ['別の独り言', '活動のまとめ']
    assert client.get(endpoint, params={'week': start.isoformat(), 'character_id': 'missing'}).status_code == 404

    p.config.inner.show_monologue = False
    assert [e['text'] for e in client.get(endpoint, params={'week': start.isoformat()}).json()['timeline']] == ['活動のまとめ']
    hidden = client.get('/api/note').json()
    assert hidden['today_haru'] is None and len(hidden['timeline']) == 4
    assert [w['count'] for w in hidden['timeline_weeks']] == [1] * 5
    assert not p.client.calls
