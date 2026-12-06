"""Current situation through the normal turn, autonomy and backup paths."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
import shutil
from threading import Event

import pytest
from fastapi.testclient import TestClient

from cbs import backup, clock, restore
from cbs.autonomy import catch_up, inner_life
from cbs.daily_life import catch_up_daily_life
from cbs.existence import ExistenceEdit, ExistenceVersion, current_existence, save_existence
from cbs.import_jobs import ImportJobs
from cbs.inner import update_inner
from cbs.llm import LLMError
from cbs.pipeline import PACKET_STABLE_KEYS
from cbs.situation import SituationUpdate, save_situation
from cbs.store import Store
from shared_helpers import payload, preview, run
from test_b2 import _edit, _stamp
from test_ph1 import picture
from test_web_bootstrap import app_for


CID = 'fixture'
PASS = {'problems': []}
TOGETHER = {'op': 'set', 'co_presence': 'together', 'frame': '二人で外出中'}
EXTRACT = {'ledger_updates': [], 'new_canon': [], 'disclosures': [], 'used_memories': []}


def scripted_reply(pipeline, sid, text='今日の会話', *, extraction=None, photos=None):
    pipeline.client.json_responses = [{}, PASS]
    pipeline.client.text_responses = ['うん、ここから眺めよう。']
    if extraction is not None:
        pipeline.client.extract_responses = [extraction]
    reply = pipeline.run(sid, text, photos=photos)
    pipeline._post_future.result(timeout=20)
    return reply


def set_situation(pipeline, sid, at, update=TOGETHER, text='いま一緒に出かけているよ'):
    with clock.at(at):
        return scripted_reply(pipeline, sid, text, extraction={**EXTRACT, 'situation_update': update})


def current(pipeline):
    return pipeline.store.current_situation(CID, pipeline.config.situation)


def context_calls(pipeline, schema):
    return [json.loads(c['messages'][0]['content']) for c in pipeline.client.calls
            if c.get('schema', {}).get('title') == schema]


def rows(store, sql, params=()):
    with store.connect() as db:
        return [tuple(row) for row in db.execute(sql, params)]


def activity_state(pipeline):
    with pipeline.store.autonomy_transaction() as db:
        return pipeline.store.activity_state(db, CID, pipeline.config.situation)


def enable_daily(pipeline, hours, *, reflection=False):
    config = pipeline.config.autonomy.daily_life
    config.enabled, config.hours, config.reflection = True, hours, reflection


def test_long_conversation_photo_keeps_company_after_the_history_window(pipeline, monkeypatch):
    monkeypatch.setattr('cbs.memory.retrieve', lambda *args: [])
    with clock.at('2026-11-28 12:00'):
        sid = pipeline.store.create_session(CID)['id']
        start = '改札で会えた。一緒に駅を出よう。'
        set_situation(pipeline, sid, clock.now(), text=start)
        for n in range(1, 34):
            pipeline.store.add_turn(sid, f'道中の話 {n}', f'相づち {n}', {})
        pipeline.client.calls.clear()
        reply = scripted_reply(pipeline, sid, 'この景色、見て。', photos=[picture()])
    assert len(pipeline.store.history(sid)) == 35
    assert reply['assistant_text'] == 'うん、ここから眺めよう。'
    actor = next(c for c in pipeline.client.calls if c['messages'] and 'cache_parts' in c['messages'][0])
    stable, turn = actor['messages'][0]['cache_parts']
    assert 'current_situation' not in PACKET_STABLE_KEYS and 'current_situation' not in stable
    situation = json.loads(turn)['packet_turn']['current_situation']
    assert situation['co_presence'] == 'together' and situation['freshness'] == 'fresh'
    assert start not in json.dumps(actor['messages'], ensure_ascii=False)
    assert '白い皿' in turn
    assert context_calls(pipeline, 'Check')[-1]['packet']['current_situation'] == situation
    assert context_calls(pipeline, 'Extract')[-1]['packet']['current_situation'] == situation
    assert len(context_calls(pipeline, 'Extract')) == 1


def test_conversation_overtakes_running_daily_life(pipeline, monkeypatch):
    now = [clock.parse('2026-11-28 17:57')]
    monkeypatch.setattr('cbs.clock.now', lambda: now[0])
    enable_daily(pipeline, [17])
    store, client = pipeline.store, pipeline.client
    sid = store.create_session(CID)['id']
    started, release = Event(), Event()
    generate = client.generate_json

    def pause_daily(model, system, messages, schema):
        if schema.__name__ == 'DailyLifeEvent':
            started.set()
            assert release.wait(20)
        return generate(model, system, messages, schema)

    monkeypatch.setattr(client, 'generate_json', pause_daily)
    client.daily_life_responses = [{'topic': '帰宅', 'summary': '帰宅してコートを掛けた。',
                                    'details': [{'content': '玄関に青いコート掛けがある。'}]}]
    with ThreadPoolExecutor() as pool:
        work = pool.submit(catch_up_daily_life, pipeline)
        try:
            assert started.wait(20)
            now[0] += timedelta(minutes=1)
            scripted_reply(pipeline, sid, '一緒に出かけよう。', extraction={**EXTRACT, 'situation_update': TOGETHER})
            now[0] += timedelta(minutes=1)
        finally:
            release.set()
        work.result(timeout=20)
    assert activity_state(pipeline).conversation_active
    assert not store.life_events(CID) and not store.life_details(CID)
    assert store.current_feeling(CID) is None and store.current_status_line(CID) is None
    assert not rows(store, 'SELECT hour,activity_id FROM daily_life_slots')
    catch_up_daily_life(pipeline)
    assert not context_calls(pipeline, 'InnerUpdate')
    assert len(context_calls(pipeline, 'DailyLifeEvent')) == 1


def test_vision_in_flight_and_check_completion_start_the_sixty_minute_clock(pipeline, monkeypatch):
    now = [clock.parse('2026-11-28 17:57')]
    monkeypatch.setattr('cbs.clock.now', lambda: now[0])
    enable_daily(pipeline, [17])
    started, release = Event(), Event()
    generate = pipeline.client.generate_json

    def pause_vision(model, system, messages, schema):
        if schema.__name__ == 'PhotoDescriptions':
            started.set()
            assert release.wait(20)
        if schema.__name__ == 'Check':
            now[0] = clock.parse('2026-11-28 18:05')
        return generate(model, system, messages, schema)

    monkeypatch.setattr(pipeline.client, 'generate_json', pause_vision)
    sid = pipeline.store.create_session(CID)['id']
    with ThreadPoolExecutor() as pool:
        reply = pool.submit(scripted_reply, pipeline, sid, 'この写真を見て', photos=[picture()])
        try:
            assert started.wait(20)
            assert activity_state(pipeline).conversation_active
            assert not context_calls(pipeline, 'InnerLife')
            catch_up_daily_life(pipeline)
            assert inner_life(pipeline) is False
        finally:
            release.set()
        result = reply.result(timeout=20)
    assert result['assistant_at'] == now[0].isoformat()
    now[0] += timedelta(minutes=59, seconds=59)
    assert activity_state(pipeline).conversation_active
    now[0] += timedelta(seconds=1)
    assert not activity_state(pipeline).conversation_active
    catch_up_daily_life(pipeline)
    assert len(context_calls(pipeline, 'DailyLifeEvent')) == 1


def test_memory_job_and_conversation_inner_update_finish_during_guard(pipeline):
    with clock.at('2026-11-28 18:00'):
        sid = pipeline.store.create_session(CID)['id']
        set_situation(pipeline, sid, clock.now())
        pipeline.close_conversation(sid)
        pipeline.wait_for_steward()
        assert activity_state(pipeline).conversation_active
        assert rows(pipeline.store, 'SELECT status FROM memory_jobs') == [('completed',)]
        assert rows(pipeline.store, 'SELECT status FROM inner_update_runs WHERE trigger_ref LIKE ?', ('memory_job:%',)) == [('completed',)]
        assert context_calls(pipeline, 'EpisodizerOutput') and context_calls(pipeline, 'InnerUpdate')


def test_daily_deferral_passes_previous_slot_and_guard_boundaries_and_allows_reflection(pipeline):
    day = '2026-11-28'
    enable_daily(pipeline, [9, 12, 15, 18, 22], reflection=True)
    store = pipeline.store
    with clock.at(f'{day} 12:30'):
        sid = store.create_session(CID)['id']
        catch_up_daily_life(pipeline)  # Ordinary bundled catch-up has already been used.
    set_situation(pipeline, sid, f'{day} 14:00')
    with clock.at(f'{day} 16:00'):
        before = rows(store, 'SELECT hour,activity_id FROM daily_life_slots ORDER BY hour')
        catch_up_daily_life(pipeline)
        assert rows(store, 'SELECT hour,activity_id FROM daily_life_slots ORDER BY hour') == before
    with clock.at(f'{day} 18:30'):
        catch_up_daily_life(pipeline)
        released = context_calls(pipeline, 'DailyLifeEvent')[-1]
        assert [c['slot_hour'] for c in context_calls(pipeline, 'DailyLifeEvent')] == [12, 18]
        assert released['period_start']['iso'] == clock.parse(f'{day} 18:00').isoformat()
        assert released['current_situation']['elapsed'] == '4時間前'
        assert rows(store, 'SELECT catchup_day FROM daily_life_state') == [(day,)]
    set_situation(pipeline, sid, f'{day} 20:00', {**TOGETHER, 'ends': 'unknown'})
    with clock.at(f'{day} 23:59'):
        catch_up_daily_life(pipeline)
        assert activity_state(pipeline).together
        assert not rows(store, "SELECT hour FROM daily_life_slots WHERE hour=22")
        assert len(context_calls(pipeline, 'SelfReflection')) == 1
        assert [slot['slot_hour'] for slot in context_calls(pipeline, 'DailyLifeEvent')] == [12, 18]


def test_deferred_slots_do_not_spend_daily_catchup_and_clip_to_normal_conversation(pipeline):
    day = '2026-11-28'
    enable_daily(pipeline, [9, 12, 15, 18])
    with clock.at(f'{day} 12:20'):
        sid = pipeline.store.create_session(CID)['id']
        scripted_reply(pipeline, sid)
        catch_up_daily_life(pipeline)
        assert rows(pipeline.store, 'SELECT catchup_day FROM daily_life_state') == [(None,)]
        assert not rows(pipeline.store, 'SELECT hour FROM daily_life_slots')
    with clock.at(f'{day} 13:20'):
        catch_up_daily_life(pipeline)
        event, = context_calls(pipeline, 'DailyLifeEvent')
        assert event['slot_hour'] == 12
        assert event['period_start']['iso'] == clock.parse(f'{day} 12:20').isoformat()
    assert rows(pipeline.store, 'SELECT catchup_day FROM daily_life_state') == [(None,)]


def test_daily_skips_a_zero_length_period_after_release(pipeline):
    day = '2026-11-28'
    enable_daily(pipeline, [12], reflection=True)
    pipeline.config.situation.conversation_active_minutes = 0
    with clock.at(f'{day} 14:00'):
        sid = pipeline.store.create_session(CID)['id']
        scripted_reply(pipeline, sid)
        catch_up_daily_life(pipeline)
        assert not context_calls(pipeline, 'DailyLifeEvent')
        assert context_calls(pipeline, 'SelfReflection')
    assert rows(pipeline.store, "SELECT hour, activity_id FROM daily_life_slots WHERE kind='daily_life'") == [(12, None)]


def test_previous_living_day_deferred_slots_are_not_replayed(pipeline):
    enable_daily(pipeline, [8, 1])
    with clock.at('2026-11-29 01:30'):
        sid = pipeline.store.create_session(CID)['id']
        set_situation(pipeline, sid, clock.now())
        catch_up_daily_life(pipeline)
        assert not rows(pipeline.store, 'SELECT hour FROM daily_life_slots')
    with clock.at('2026-11-29 08:30'):
        catch_up_daily_life(pipeline)
        event, = context_calls(pipeline, 'DailyLifeEvent')
        assert event['slot_hour'] == 8
        assert event['period_start']['iso'] == clock.parse('2026-11-29 04:00').isoformat()
    assert rows(pipeline.store, 'SELECT day,hour FROM daily_life_slots') == [('2026-11-29', 8)]


def test_inner_backlog_is_at_most_one_after_suppression(pipeline, monkeypatch):
    cfg = pipeline.config.autonomy
    cfg.inner_life_interval_hours = 1
    with clock.at('2026-11-28 08:00'):
        sid = pipeline.store.create_session(CID)['id']
        with pipeline.store.connect() as db:
            db.execute('UPDATE autonomy_schedule SET last_at=?,deferred=0 WHERE character_id=?', (clock.iso(), CID))
    set_situation(pipeline, sid, '2026-11-28 13:00', {**TOGETHER, 'ends': 'unknown'})
    with clock.at('2026-11-28 17:00'):
        def unexpected(*args, **kwargs):
            pytest.fail('Guard must run before long gap updates or source refreshes')

        with monkeypatch.context() as scoped:
            scoped.setattr('cbs.inner.update_long_gap', unexpected)
            scoped.setattr('cbs.autonomy.available_tools', unexpected)
            catch_up(pipeline)
            assert inner_life(pipeline) is False
        assert rows(pipeline.store, 'SELECT last_at, deferred FROM autonomy_schedule') == [
            (clock.parse('2026-11-28 16:00').isoformat(), 1)]
    set_situation(pipeline, sid, '2026-11-28 17:30', {'op': 'clear'})
    with clock.at('2026-11-28 23:00'):
        catch_up(pipeline)
        catch_up(pipeline)
    assert len(context_calls(pipeline, 'InnerLife')) == 1


def test_running_autonomous_inner_update_cannot_overwrite_feeling(pipeline, monkeypatch):
    started, release = Event(), Event()
    client = pipeline.client
    generate = client.generate_json
    sid = pipeline.store.create_session(CID)['id']
    next_mood = {'feeling': {'sentence': '読書の余韻。', 'levels': {'energy': 'ふつう', 'social': 'ふつう', 'concern': 'なし'}},
                 'status_line': 'ひとりで読書中'}
    client.inner_life_responses = [{'action': 'reflect', 'reason': '考えをまとめる', 'topic': '本'}]
    client.text_responses = ['本のことを考えた。']
    client.inner_update_responses = [next_mood]

    def pause_inner(model, system, messages, schema):
        if schema.__name__ == 'InnerUpdate':
            started.set()
            assert release.wait(20)
        return generate(model, system, messages, schema)

    monkeypatch.setattr(client, 'generate_json', pause_inner)
    with ThreadPoolExecutor() as pool:
        work = pool.submit(lambda: clocked_inner_life(pipeline))
        try:
            assert started.wait(20)
            set_situation(pipeline, sid, '2026-11-28 18:00')
        finally:
            release.set()
        work.result(timeout=20)
    assert pipeline.store.current_feeling(CID) is None and pipeline.store.current_status_line(CID) is None


def clocked_inner_life(pipeline):
    with clock.at('2026-11-28 17:57'):
        return inner_life(pipeline)


def test_only_completed_normal_turns_anchor_the_guard(pipeline):
    with clock.at('2026-11-28 11:00'):
        store = pipeline.store
        sid = store.create_session(CID)['id']
        normal = scripted_reply(pipeline, sid)['turn_id']
    with clock.at('2026-11-28 11:45'):
        pipeline.client.json_responses = [{}]
        pipeline.client.text_responses = ['']
        with pytest.raises(LLMError):
            pipeline.run(sid, '送信中の失敗')
        store.add_turn(sid, '', '自分からの一言', {}, kind='proactive')
        store.add_turn(sid, '', '片側のみ', {})
        assert activity_state(pipeline).turn_id == normal
        assert activity_state(pipeline).conversation_active
    with clock.at('2026-11-28 12:00'):
        assert not activity_state(pipeline).conversation_active


def test_today_freshness_boundaries_and_clock_rollback(pipeline):
    with clock.at('2026-11-28 20:00'):
        sid = pipeline.store.create_session(CID)['id']
        set_situation(pipeline, sid, clock.now())
    for time, expected, together in [
        ('2026-11-28 19:59', 'stale', False), ('2026-11-28 23:59:59', 'fresh', True),
        ('2026-11-29 00:00', 'stale', False), ('2026-11-29 03:59', 'stale', False),
        ('2026-11-29 04:00', None, False),
    ]:
        with clock.at(time):
            view = current(pipeline)
            assert (view['freshness'] if view else None) == expected
            assert activity_state(pipeline).together is together
            if time == '2026-11-29 00:00':
                assert view['elapsed'] == '4時間前'


@pytest.mark.parametrize(('ends', 'until', 'expires'), [
    ('date', '2026-11-29', '2026-11-30 04:00'), ('unknown', None, '2026-12-01 04:00'),
])
def test_multiday_frame_rollover_independent_presence_and_natural_expiry(pipeline, ends, until, expires):
    with clock.at('2026-11-28 19:00'):
        sid = pipeline.store.create_session(CID)['id']
        update = {**TOGETHER, 'frame': '二人で旅行中', 'ends': ends, 'until_date': until,
                  'partner_state': '旅館で夕食中', 'user_state': 'お茶を飲んでいる'}
        set_situation(pipeline, sid, clock.now(), update)
    with clock.at('2026-11-29 03:59'):
        assert current(pipeline)['partner_state'] == '旅館で夕食中'
    with clock.at('2026-11-29 04:00'):
        view = current(pipeline)
        assert (view['frame'], view['co_presence'], view['freshness']) == ('二人で旅行中', 'together', 'fresh')
        assert view['partner_state'] is None and view['user_state'] is None
    set_situation(pipeline, sid, '2026-11-29 12:00', {'op': 'set', 'co_presence': 'apart', 'ends': ends,
                                                     'until_date': until}, text='今日は別行動にしよう')
    with clock.at(clock.parse(expires) - timedelta(seconds=1)):
        assert current(pipeline)['frame'] == '二人で旅行中' and current(pipeline)['co_presence'] == 'apart'
    with clock.at(expires):
        assert current(pipeline) is None
    assert rows(pipeline.store, 'SELECT COUNT(DISTINCT frame_confirmed_at) FROM situations') == [(1,)]


def test_b2_home_does_not_block_then_setting_and_undo_clear_situation(pipeline):
    with clock.at('2026-11-28 12:00'):
        state = current_existence(pipeline)
        save_existence(pipeline, ExistenceEdit.model_validate(_edit(state, being='人間', contact='B2')))
        sid = pipeline.store.create_session(CID)['id']
        set_situation(pipeline, sid, clock.now(), {'op': 'set', 'frame': '家でそれぞれ過ごしている'},
                      text='お互い家で好きなことをしよう。')
    with clock.at('2026-11-28 13:00'):
        assert current(pipeline)['co_presence'] == 'unknown'
        assert not activity_state(pipeline).blocks('daily_life')
        set_situation(pipeline, sid, clock.now())
        save_existence(pipeline, ExistenceEdit.model_validate(_edit(current_existence(pipeline))))
        assert current(pipeline) is None
        set_situation(pipeline, sid, clock.now(), {**TOGETHER, 'frame': '画面越しに一緒に話している'})
        save_existence(pipeline, ExistenceVersion.model_validate(_stamp(current_existence(pipeline))), undo=True)
        assert pipeline.character.world['contact'] == 'B2'
        assert current(pipeline) is None
    assert rows(pipeline.store, 'SELECT op FROM situations ORDER BY id') == [
        ('clear',), ('set',), ('set',), ('clear',), ('set',), ('clear',)]


def test_confirmation_clocks_advance_independently(pipeline):
    with clock.at('2026-11-28 12:00'):
        sid = pipeline.store.create_session(CID)['id']
        first = clock.iso()
        set_situation(pipeline, sid, clock.now())
    set_situation(pipeline, sid, '2026-11-28 13:00', {**TOGETHER, 'partner_state': '休憩中'})
    set_situation(pipeline, sid, '2026-11-28 14:00', {**TOGETHER, 'confirmed_co_presence': True})
    set_situation(pipeline, sid, '2026-11-28 15:00', {**TOGETHER, 'confirmed_frame': True})
    presence = clock.parse('2026-11-28 14:00').isoformat()
    frame = clock.parse('2026-11-28 15:00').isoformat()
    assert rows(pipeline.store, 'SELECT frame_confirmed_at,co_presence_confirmed_at FROM situations ORDER BY id') == [
        (first, first), (first, first), (first, presence), (frame, presence)]


@pytest.mark.parametrize('private', [True, False])
def test_background_inputs_filter_situation_and_user_state(pipeline, private):
    enable_daily(pipeline, [13])
    partner = '今のパートナー本文'
    user = '今のユーザー本文'
    frame = '場所と状況の本文'
    with clock.at('2026-11-28 12:00'):
        sid = pipeline.store.create_session(CID)['id']
        set_situation(pipeline, sid, clock.now(), {
            'op': 'set', 'co_presence': 'apart', 'frame': frame, 'partner_state': partner,
            'user_state': user, 'private': private}, text=frame if private else '今は別行動だね')
        conversational = scripted_reply(pipeline, sid)
        assert pipeline.store.get_trace(conversational['turn_id'])['Packet']['output']['current_situation']['user_state'] == user
    with clock.at('2026-11-28 13:20'):
        catch_up_daily_life(pipeline)
        inner_life(pipeline)
        pipeline.store.add_thread(CID, 'share', '知らせたい話題', '話すことがある', 'test:proactive')
        pipeline.client.proactive_responses = [{'speak': True, 'reason': '軽い挨拶'}]
        pipeline.client.text_responses = ['こんにちは。']
        pipeline.client.json_responses = [PASS]
        result = pipeline.proactive(sid)
        pipeline._post_future.result(timeout=20)
        assert result['speak']
    for schema in ('DailyLifeEvent', 'InnerLife', 'InnerUpdate', 'Proactive'):
        calls = context_calls(pipeline, schema)
        assert calls and user not in json.dumps(calls, ensure_ascii=False)
        if private:
            assert frame not in json.dumps(calls, ensure_ascii=False) and partner not in json.dumps(calls, ensure_ascii=False)
    daily, = context_calls(pipeline, 'DailyLifeEvent')
    assert daily['today_situations'] == ([{'co_presence': 'apart'}] if private else [{'frame': frame, 'time': '12:00'}])
    proactive, = context_calls(pipeline, 'Proactive')
    assert all('trace_json' not in row for row in proactive['recent_turns'])
    public = None if private else {'co_presence': 'apart', 'frame': frame, 'partner_state': partner}
    for schema in ('Proactive', 'InnerLife', 'InnerUpdate'):
        assert context_calls(pipeline, schema)[-1]['current_situation'] == public
    actor = [c for c in pipeline.client.calls if c['messages'] and 'cache_parts' in c['messages'][0]][-1]
    assert user not in json.dumps(actor['messages'], ensure_ascii=False)
    if private:
        assert frame not in json.dumps(actor['messages'], ensure_ascii=False)


def test_degraded_judgment_keeps_company_without_private_text(pipeline):
    with clock.at('2026-11-28 13:00'):
        sid = pipeline.store.create_session(CID)['id']
        set_situation(pipeline, sid, clock.now(), {**TOGETHER, 'frame': '私的な場面', 'private': True})
        pipeline.client.json_responses = ['invalid', 'invalid', PASS]
        pipeline.client.text_responses = ['うん。']
        reply = pipeline.run(sid, 'ここで少し休もう。')
        pipeline._post_future.result(timeout=20)
    packet = pipeline.store.get_trace(reply['turn_id'])['Packet']['output']
    assert packet['judgment_degraded']
    assert packet['current_situation']['co_presence'] == 'together'
    assert packet['current_situation']['freshness'] == 'fresh'
    assert '私的な場面' not in json.dumps(packet['current_situation'], ensure_ascii=False)


def test_proactive_extract_cannot_write_current_situation(pipeline):
    with clock.at('2026-11-28 12:00'):
        sid = pipeline.store.create_session(CID)['id']
        pipeline.client.proactive_responses = [{'speak': True, 'reason': '最初の挨拶'}]
        pipeline.client.extract_responses = [{**EXTRACT, 'situation_update': TOGETHER}]
        pipeline.client.json_responses = [PASS]
        reply = pipeline.proactive(sid)
        pipeline._post_future.result(timeout=20)
        assert reply['speak']
        turn_id = rows(pipeline.store, 'SELECT id FROM turns WHERE kind=?', ('proactive',))[0][0]
        trace = pipeline.store.get_trace(turn_id)
        assert trace['Extract']['response']['parsed']['situation_update']['co_presence'] == 'together'
        assert current(pipeline) is None and not rows(pipeline.store, 'SELECT id FROM situations')
        assert not activity_state(pipeline).conversation_active


def test_status_line_invalidated_by_frame_replacement_and_clear(pipeline):
    response = {'feeling': {'sentence': '散歩が楽しい。', 'levels': {'energy': 'ふつう', 'social': 'ふつう', 'concern': 'なし'}},
                'status_line': '一緒に散歩中'}
    with clock.at('2026-11-28 12:00'):
        sid = pipeline.store.create_session(CID)['id']
        set_situation(pipeline, sid, clock.now())
    with clock.at('2026-11-28 12:01'):
        pipeline.client.inner_update_responses = [response]
        update_inner(pipeline, 'memory_job:1', {'kind': 'conversation'})
        assert pipeline.store.current_status_line(CID) == '一緒に散歩中'
    same_frame = {**TOGETHER, 'partner_state': '休憩している'}
    set_situation(pipeline, sid, '2026-11-28 12:02', same_frame)
    with clock.at('2026-11-28 12:02'):
        assert pipeline.store.current_status_line(CID) == '一緒に散歩中'
    set_situation(pipeline, sid, '2026-11-28 12:03', {**TOGETHER, 'frame': '二人で帰宅中'})
    with clock.at('2026-11-28 12:04'):
        assert pipeline.store.current_status_line(CID) is None
        pipeline.client.inner_update_responses = [response | {'status_line': '帰り道でひと息'}]
        update_inner(pipeline, 'memory_job:2', {'kind': 'conversation'})
        assert pipeline.store.current_status_line(CID) == '帰り道でひと息'
    set_situation(pipeline, sid, '2026-11-28 12:05', {'op': 'clear'})
    with clock.at('2026-11-28 12:06'):
        assert pipeline.store.current_status_line(CID) is None
        assert len(pipeline.store.list_inner_states(CID)) == 2


def test_dev_inspects_and_clears_current_situation(pipeline, tmp_path):
    app, _ = app_for(pipeline, tmp_path)
    store, config = pipeline.store, pipeline.config.situation
    update = SituationUpdate(**TOGETHER, partner_state='休憩中', user_state='歩いている', private=True).model_dump()
    with TestClient(app) as web:
        assert '現在状態をクリア' in web.get('/dev').text
        assert '現在状態をクリア' not in web.get('/').text
        assert web.get('/api/activity').json()['current_situation'] is None
        with clock.at('2026-11-28 12:00'):
            sid = store.create_session(CID)['id']
            for _ in range(6):
                turn_id = store.add_turn(sid, 'お出かけ', 'うん。', {})
                turn = {'id': turn_id, 'character_id': CID, 'assistant_at': clock.iso()}
                with store.connect() as db:
                    assert save_situation(db, turn, update, config)
            delayed = {**turn, 'id': store.add_turn(sid, '休憩しよう', 'いいね。', {})}
            data = web.get('/api/activity', params={'character_id': CID}).json()
            assert data['current_situation'] == {
                'co_presence': 'together', 'frame': '二人で外出中', 'partner_state': '休憩中',
                'user_state': '歩いている', 'ends': 'today', 'until_date': None, 'private': True,
                'freshness': 'fresh', 'elapsed': None,
            }
            assert [row['id'] for row in data['situations']] == [6, 5, 4, 3, 2]
            assert 'current_situation' not in web.get('/api/note').json()
        with clock.at('2026-11-28 17:00'):
            assert web.get('/api/activity').json()['current_situation']['elapsed'] == '5時間前'
            path = '/api/dev/situation/clear'
            assert web.post(path, params={'character_id': 'missing'}).status_code == 404
            assert web.post(path, headers={'Origin': 'https://example.invalid'}).status_code == 403
            response = web.post(path, params={'character_id': CID}, headers={'Origin': 'http://testserver'})
            assert response.status_code == 200 and response.json()['current_situation'] is None
            assert [row['op'] for row in response.json()['situations']] == ['clear', 'set', 'set', 'set', 'set']
            with store.connect() as db:
                assert save_situation(db, delayed, update, config) is None
            assert web.get('/api/activity').json()['current_situation'] is None
            assert len(rows(store, 'SELECT id FROM situations')) == 7


def test_extract_failure_isolated_next_turn_recovers_and_older_extract_is_ignored(pipeline):
    with clock.at('2026-11-28 12:00'):
        sid = pipeline.store.create_session(CID)['id']
        first = scripted_reply(pipeline, sid, '一緒に行こう。', extraction='invalid')
        assert first['assistant_text'] and current(pipeline) is None
        assert pipeline.store.get_trace(first['turn_id'])['Extract']['state'] == 'failed'
    with clock.at('2026-11-28 12:01'):
        final = set_situation(pipeline, sid, clock.now(), text='さっき一緒に出たところだね。')
        turned = context_calls(pipeline, 'Extract')[-1]['packet']['current_situation']
        assert turned is None and current(pipeline)['co_presence'] == 'together'
        assert pipeline.store.get_trace(final['turn_id'])['Extract']['state'] == 'completed'
        pipeline.store.finish_post_check(first['turn_id'], {}, {**EXTRACT, 'situation_update': {'op': 'clear'}},
                                         [], situation_config=pipeline.config.situation)
        assert rows(pipeline.store, 'SELECT turn_id,op FROM situations') == [(final['turn_id'], 'set')]


def test_malformed_situation_does_not_drop_other_extract_results(pipeline):
    with clock.at('2026-11-28 12:00'):
        sid = pipeline.store.create_session(CID)['id']
        response = set_situation(pipeline, sid, clock.now(), {
            **TOGETHER, 'ends': 'date', 'until_date': '2026-02-31',
            'frame': '長' * 90, 'partner_state': '別' * 70, 'user_state': '相' * 70})
        view = current(pipeline)
        assert (view['ends'], view['until_date']) == ('unknown', None)
        assert [len(view[key]) for key in ('frame', 'partner_state', 'user_state')] == [80, 60, 60]
        malformed = scripted_reply(pipeline, sid, extraction={**EXTRACT,
            'situation_update': {'op': 'wrong'},
            'new_canon': [{'kind': 'daily_life', 'content': '青い傘を持っている。', 'life_ref': None}]})
        trace = pipeline.store.get_trace(malformed['turn_id'])
        assert trace['Extract']['state'] == 'completed' and trace['Extract']['response']['parsed']['situation_update'] is None
        assert rows(pipeline.store, 'SELECT turn_id FROM situations') == [(response['turn_id'],)]
        assert pipeline.store.list_canon(CID)[-1]['content'] == '青い傘を持っている。'


def test_situation_is_partner_scoped_shared_between_sessions_and_ignores_import(pipeline, monkeypatch):
    with clock.at('2026-11-28 12:00'):
        sid = pipeline.store.create_session(CID)['id']
        set_situation(pipeline, sid, clock.now(), {**TOGETHER, 'ends': 'unknown'})
        other = pipeline.store.create_session('other')['id']
        assert other != sid
        assert pipeline.store.current_situation('other', pipeline.config.situation) is None
    with clock.at('2026-11-28 13:05'):
        second = pipeline.store.create_session(CID)['id']
        reply = scripted_reply(pipeline, second)
        assert pipeline.store.get_trace(reply['turn_id'])['Packet']['output']['current_situation']['co_presence'] == 'together'
        normal = reply['turn_id']
    generate = pipeline.client.generate_json

    def scripted_import(model, system, messages, schema):
        if schema.__name__ == 'ImportReflection':
            pipeline.client.import_responses = [{'turns': [
                {'turn_id': turn['id'], 'extract': {**EXTRACT, 'situation_update': {'op': 'clear'}},
                 'emotional_weight': 'low', 'user_disclosure': 'no'}
                for turn in json.loads(messages[0]['content'])['turns']]}]
        return generate(model, system, messages, schema)

    monkeypatch.setattr(pipeline.client, 'generate_json', scripted_import)
    with clock.at('2026-11-28 14:30'):
        jobs = ImportJobs(lambda _: pipeline)
        _, quote = preview(jobs, pipeline, [payload('同行の過去ログ', '2026-11-28T14:15:00+09:00')])
        assert run(jobs, pipeline, quote)['status'] == 'completed'
        assert current(pipeline)['co_presence'] == 'together'
        assert rows(pipeline.store, 'SELECT op FROM situations') == [('set',)]
        assert activity_state(pipeline).turn_id == normal
        assert not activity_state(pipeline).conversation_active


@pytest.mark.parametrize('legacy', [False, True])
def test_backup_restore_with_original_clock_and_legacy_empty_state(pipeline, tmp_path, legacy):
    with clock.at('2026-11-28 12:00'):
        sid = pipeline.store.create_session(CID)['id']
        set_situation(pipeline, sid, clock.now())
    pipeline.wait_for_steward()
    pipeline._embedding_warmer.wait()
    original = rows(pipeline.store, 'SELECT created_at,frame_confirmed_at,co_presence_confirmed_at FROM situations')
    config = tmp_path / 'restore_config.toml'
    from cbs.config import ROOT
    shutil.copyfile(ROOT / 'config.toml', config)
    source = pipeline.store.path
    if legacy:
        import sqlite3
        from contextlib import closing
        source = tmp_path / 'legacy.sqlite3'
        backup.snapshot_db(pipeline.store.path, source)
        with closing(sqlite3.connect(source)) as db, db:
            db.execute('DROP TABLE situations')
            db.execute('ALTER TABLE daily_life_state DROP COLUMN deferred_day')
            db.execute('ALTER TABLE autonomy_schedule DROP COLUMN deferred')
            db.execute('PRAGMA user_version=10')
    target = tmp_path / 'restored_data'
    chars = tmp_path / 'restored_characters'
    work = target / 'restore/previews/fixture'
    work.mkdir(parents=True)
    upload = work / 'upload'
    with clock.at('2026-11-28 12:15'):
        backup.build_export(source, pipeline.characters_root, source.parent, CID, upload, config_path=config)
    with clock.at('2026-11-28 16:30'):
        restore.preview(upload, work, '', pipeline.config.backup)
        restore.stage(work, target)
        path = target / 'cbs.sqlite3'
        restore.apply_staged(target, chars, path, config_path=config)
        restored = Store(path, characters_root=chars, config_path=config)
        stored = rows(restored, 'SELECT created_at,frame_confirmed_at,co_presence_confirmed_at FROM situations')
        assert stored == ([] if legacy else original)
        situation = restored.current_situation(CID, pipeline.config.situation)
        if legacy:
            assert situation is None
        else:
            assert situation['freshness'] == 'stale' and situation['elapsed'] == '4時間前'
