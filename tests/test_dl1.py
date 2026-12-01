import json
import tomllib
from datetime import timedelta

from fastapi.testclient import TestClient

from cbs import clock
from cbs.autonomy import catch_up
from cbs.config import load_config
from cbs.daily_life import ensure_foundation, life_context, reflection_time, slot_time
from cbs.pipeline import PreJudge, assemble_packet
from cbs.steward import submit
from cbs.web import create_app


def review(pipeline, at):
    pipeline.config.autonomy.daily_life.enabled = True
    with clock.at(at):
        submit(pipeline.store, catch_up, pipeline, 0).result(timeout=10)


def review_slot(pipeline, day, hour):
    review(pipeline, slot_time(day, hour, cid=pipeline.config.character.id))


def calls(pipeline, name):
    return [c for c in pipeline.client.calls if c.get('schema', {}).get('title') == name]


def context(call):
    return json.loads(call['messages'][0]['content'])


def test_foundation_once_prior_canon_and_source_context(pipeline):
    store = pipeline.store
    existing = store.add_canon('fixture', 'daily_life', '仕事は図書館の受付。')
    pipeline.client.daily_life_foundation_responses = [{'details': [{'content': '住宅街の集合住宅に住んでいる。'}]}]
    review_slot(pipeline, '2026-11-24', 12)
    review_slot(pipeline, '2026-11-24', 18)
    assert len(calls(pipeline, 'DailyLifeFoundation')) == 1
    foundation_context = context(calls(pipeline, 'DailyLifeFoundation')[0])
    assert existing['content'] in [c['content'] for c in foundation_context['canon_facts']]
    assert foundation_context['author_sources'] == pipeline.character.sources
    assert foundation_context['current_life'] == pipeline.character.expression.current_life
    assert foundation_context['world'] == pipeline.character.world
    assert 'major_unknowns' not in str(foundation_context['life_history_known'])
    assert store.list_canon('fixture')[0]['content'] == existing['content']
    assert store.life_details('fixture')[0]['provenance'] == 'daily_life_foundation'
    event_context = context(calls(pipeline, 'DailyLifeEvent')[1])
    assert event_context['life_details'][0]['content'] == '住宅街の集合住宅に住んでいる。'
    # A completed empty foundation must not be regenerated either.
    with clock.at('2026-11-25 12:00'):
        ensure_foundation(pipeline)
    assert len(calls(pipeline, 'DailyLifeFoundation')) == 1


def test_each_slot_once_with_quiet_hours_and_separate_budgets(pipeline):
    cfg = pipeline.config.autonomy
    cfg.activities_daily_max = 0
    cfg.quiet_start_hour, cfg.quiet_end_hour = 0, 23
    pipeline.client.daily_life_responses = [{'topic': '散歩', 'summary': '近くを散歩した。ほっとした。',
                                            'details': [{'content': '散歩には青い鞄を持っていく。'}]}]
    day = '2026-11-24'
    first = slot_time(day, 12, cid=pipeline.config.character.id)
    review(pipeline, first - timedelta(minutes=1))
    assert not calls(pipeline, 'DailyLifeEvent')
    for hour in cfg.daily_life.hours:
        review_slot(pipeline, day, hour)
        review_slot(pipeline, day, hour)
    review(pipeline, '2026-11-24 23:59')
    activities = pipeline.store.list_activities('fixture')
    assert [a['kind'] for a in activities] == ['self_reflection', 'daily_life', 'daily_life', 'daily_life']
    assert all(a['status'] == 'completed' and a['sources'] == [] and a['queries'] == [] for a in activities)
    assert len(calls(pipeline, 'ActivityUpdate')) == 3
    assert len(calls(pipeline, 'InnerUpdate')) == 4
    assert pipeline.store.life_details('fixture')[0]['provenance'] == 'daily_life'
    with clock.at('2026-11-24 23:59'):
        assert pipeline.store.autonomy_budget('fixture')['activities_remaining'] == 0
    assert not any(c.get('grounded') or c.get('video') for c in pipeline.client.calls)
    assert not calls(pipeline, 'Proactive')


def test_missed_slots_one_catchup_current_day_only_and_restart(pipeline):
    review(pipeline, '2026-11-24 23:30')
    review(pipeline, '2026-11-24 23:50')
    assert len(calls(pipeline, 'DailyLifeEvent')) == 1
    assert len(calls(pipeline, 'SelfReflection')) == 1
    # Reopen persisted state; it must not replay consumed slots or the foundation.
    from cbs.store import Store
    reopened = Store(pipeline.store.path)
    pipeline.store = reopened
    reopened.autonomy_config = pipeline.config.autonomy
    review(pipeline, '2026-11-27 11:00')
    assert len(calls(pipeline, 'DailyLifeEvent')) == 1
    review_slot(pipeline, '2026-11-27', 18)
    review_slot(pipeline, '2026-11-27', 22)
    assert len(calls(pipeline, 'SelfReflection')) == 1
    review(pipeline, '2026-11-27 23:20')
    assert len(calls(pipeline, 'DailyLifeEvent')) == 3
    assert len(calls(pipeline, 'SelfReflection')) == 2
    assert len(calls(pipeline, 'DailyLifeFoundation')) == 1
    with reopened.connect() as db:
        assert {r[0] for r in db.execute('SELECT DISTINCT day FROM daily_life_slots')} == {'2026-11-24', '2026-11-27'}


def test_context_turns_plans_recent_events_and_detail_cap(pipeline):
    store = pipeline.store
    turn_at = '2026-11-24 10:00'
    user_text = '今日は夕方に話そう。'
    with clock.at(turn_at):
        sid = store.create_session('fixture')['id']
        result = pipeline.run(sid, user_text)
        pipeline.wait_for_steward()
        store.create_plan(sid, '散歩の話をする', scheduled_date='2026-11-24')
        with store.connect() as db:
            # The generation input includes only agreed plans.
            db.execute("UPDATE ledger_events SET kind='agreed'")
            for n in range(5):
                store._canon(db, 'fixture', 'daily_life', f'持ち物{n}', None, None, provenance='daily_life')
    pipeline.config.autonomy.daily_life.details_max = 2
    day = '2026-11-24'
    cid = pipeline.config.character.id
    review_slot(pipeline, day, 12)
    c = context(calls(pipeline, 'DailyLifeEvent')[0])
    assert [d['content'] for d in c['life_details']] == ['持ち物4', '持ち物3']
    with clock.at(slot_time(day, 12, cid=cid)):
        expected_turn = {'time': clock.stamp(turn_at), 'user_text': user_text,
                         'assistant_text': result['assistant_text']}
    assert 'today_turns' not in c
    foundation = context(calls(pipeline, 'DailyLifeFoundation')[0])
    assert foundation['today_turns'] == [expected_turn]
    assert c['agreed_plans'][0]['content'] == '散歩の話をする'
    assert c['season'] == '秋' and c['period_start']['iso'] == slot_time('2026-11-23', 22, cid=cid).isoformat()
    assert c['period_end']['iso'] == slot_time(day, 12, cid=cid).isoformat()
    review_slot(pipeline, day, 18)
    c = context(calls(pipeline, 'DailyLifeEvent')[-1])
    assert c['period_start']['iso'] == slot_time(day, 12, cid=cid).isoformat()
    review_slot(pipeline, '2026-11-25', 12)
    c = context(calls(pipeline, 'DailyLifeEvent')[-1])
    assert len(c['life_events']) == 2
    assert 'today_turns' not in c
    with clock.at(slot_time('2026-11-25', 12, cid=cid)):
        assert life_context(pipeline)['today_turns'] == []


def test_reflection_context_includes_both_sides_of_today_turns(pipeline):
    turn_at = '2026-11-24 10:00'
    user_text = '今日は夕方に話そう。'
    with clock.at(turn_at):
        sid = pipeline.store.create_session('fixture')['id']
        result = pipeline.run(sid, user_text)
        pipeline.wait_for_steward()

    reflection_at = '2026-11-24 23:59'
    review(pipeline, reflection_at)
    with clock.at(reflection_at):
        expected_turn = {'time': clock.stamp(turn_at), 'user_text': user_text,
                         'assistant_text': result['assistant_text']}
    assert context(calls(pipeline, 'SelfReflection')[0])['today_turns'] == [expected_turn]


def test_packet_separates_life_events_information_and_check(pipeline):
    store = pipeline.store
    from cbs.autonomy import inner_life
    with clock.at('2026-11-24 10:00'):
        for _ in range(3):
            pipeline.client.inner_life_responses.append({'action': 'research', 'reason': '気になる', 'topic': '香り', 'task': '香り'})
            submit(store, inner_life, pipeline).result(timeout=10)
    for hour in (12, 18, 22):
        review_slot(pipeline, '2026-11-24', hour)
    review(pipeline, '2026-11-24 23:20')
    with clock.at('2026-11-24 23:25'):
        sid = store.create_session('fixture')['id']
        result = pipeline.run(sid, '今日どうだった？')
        pipeline.wait_for_steward()
        trace = store.get_trace(result['turn_id'])
        packet = trace['Packet']['output']
        assert len(packet['activities']) == 3
        assert {a['kind'] for a in packet['activities']} == {'research'}
        assert [a['kind'] for a in packet['life_events']] == ['self_reflection', 'daily_life', 'daily_life']
        check = context(calls(pipeline, 'Check')[-1])
        assert check['packet']['life_events'] == packet['life_events']
    with clock.at('2026-11-26 12:00'):
        assert store.life_events('fixture') == []


def test_edit_delete_through_the_note_affects_only_the_detail(pipeline, tmp_path):
    pipeline.client.daily_life_foundation_responses = [{'details': [{'content': '職場は静かな図書館。'}]}]
    pipeline.client.daily_life_responses = [{'topic': '昼休み', 'summary': '職場の図書館でひと息ついた。',
                                            'details': [{'content': '青い水筒を使っている。'}]}]
    pipeline.client.activity_responses = [{'interests': [{'operation': 'new', 'topic': '水筒', 'kind': 'curiosity', 'detail': '青い水筒を使っていて、保温の仕組みが気になる。'}]}]
    review_slot(pipeline, '2026-11-24', 12)
    first = pipeline.store.life_details('fixture')[-1]
    app = create_app(pipeline, settings_dir=tmp_path / 'settings')
    with clock.at('2026-11-24 13:00'), TestClient(app) as client:
        assert client.put(f"/api/note/life-details/{first['id']}", json={'content': '職場はにぎやかな図書館。'}).status_code == 200
        assert client.put(f"/api/note/life-details/{first['id']}", json={'content': '古いID'}).status_code == 404
        note = client.get('/api/note').json()
        assert {(d['content'], d['provenance']) for d in note['life_details']} == {
            ('職場はにぎやかな図書館。', 'daily_life_foundation'), ('青い水筒を使っている。', 'daily_life')}
        assert len(note['activities']) == 1  # Historical notebook entries remain readable.
        # Editing one detail leaves recorded events, feelings and other details alone.
        assert len(pipeline.store.life_events('fixture')) == 1
        new_id = next(d['id'] for d in note['life_details'] if d['content'] == '職場はにぎやかな図書館。')
        assert client.put(f'/api/note/life-details/{new_id}', json={'content': '  '}).status_code == 422
        assert client.delete(f'/api/note/life-details/{new_id}').status_code == 200
        assert [d['content'] for d in client.get('/api/note').json()['life_details']] == ['青い水筒を使っている。']
        c = life_context(pipeline)
        assert [d['content'] for d in c['life_details']] == ['青い水筒を使っている。']
        assert all('図書館' not in f['content'] for f in c['canon_facts'] + c['life_details'])
        review_slot(pipeline, '2026-11-24', 18)
        c = context(calls(pipeline, 'DailyLifeEvent')[-1])
        assert all('図書館' not in d['content'] for d in c['life_details'])
        assert len(calls(pipeline, 'DailyLifeFoundation')) == 1
        sid = pipeline.store.create_session('fixture')['id']
        result = pipeline.run(sid, 'どんな毎日を過ごしている？')
        pipeline.wait_for_steward()
        trace = pipeline.store.get_trace(result['turn_id'])
        assert not any(m.get('content') == first['content'] for m in trace['Load']['output']['candidate_memories'])
        assert first['content'] not in json.dumps(context(calls(pipeline, 'Check')[-1]), ensure_ascii=False)


def test_settings_defaults_validation_persistence_and_switches(pipeline, tmp_path):
    defaults = load_config(data_dir=tmp_path / 'empty').autonomy.daily_life
    assert defaults.enabled and defaults.reflection and defaults.hours == [12, 18, 22] and defaults.details_max == 40
    app = create_app(pipeline, settings_dir=tmp_path / 'settings')
    with clock.at('2026-11-24 08:00'), TestClient(app) as client:
        for hours in ([], [12, 12], [24], [1, 2, 3, 4, 5, 6], [True]):
            assert client.put('/api/settings', json={'autonomy': {'daily_life': {'hours': hours}}}).status_code == 422
        cfg = {'enabled': True, 'hours': [9, 12, 15, 18, 22], 'reflection': False}
        assert client.put('/api/settings', json={'autonomy': {'daily_life': cfg}}).status_code == 200
        saved = tomllib.loads((tmp_path / 'settings/settings.toml').read_text(encoding='utf-8'))
        assert saved['autonomy']['daily_life'] == cfg
        for hour in cfg['hours']:
            review_slot(pipeline, '2026-11-24', hour)
        assert len(calls(pipeline, 'DailyLifeEvent')) == 5 and not calls(pipeline, 'SelfReflection')
        assert client.put('/api/settings', json={'autonomy': {'daily_life': {'enabled': False}}}).status_code == 200
        with clock.at('2026-11-25 23:00'):
            submit(pipeline.store, catch_up, pipeline, 0).result(timeout=10)
        assert len(calls(pipeline, 'DailyLifeEvent')) == 5


def test_single_slot_morning_midnight_and_independent_reflection(pipeline):
    pipeline.config.autonomy.daily_life.hours = [1]
    day = '2026-11-24'
    cid = pipeline.config.character.id
    review(pipeline, slot_time(day, 1, cid=cid) - timedelta(minutes=1))
    assert not calls(pipeline, 'DailyLifeEvent')
    review_slot(pipeline, day, 1)
    assert not calls(pipeline, 'SelfReflection')
    review(pipeline, reflection_time(day, [1], cid=cid))
    assert len(calls(pipeline, 'DailyLifeEvent')) == len(calls(pipeline, 'SelfReflection')) == 1
    pipeline.config.autonomy.inner_life = False
    review_slot(pipeline, '2026-11-25', 1)
    assert len(calls(pipeline, 'DailyLifeEvent')) == 1


def test_only_one_bundled_catchup_per_day_and_no_repeat_after_failure(pipeline):
    pipeline.config.autonomy.daily_life.hours = [9, 12, 15, 18, 22]
    review_slot(pipeline, '2026-11-24', 9)
    review_slot(pipeline, '2026-11-24', 15)
    review(pipeline, '2026-11-24 23:20')
    assert len(calls(pipeline, 'DailyLifeEvent')) == 2
    assert not calls(pipeline, 'SelfReflection')
    # No activity is invented after a schema failure; the failed slot is consumed.
    pipeline.client.daily_life_responses = [{'summary': '題がない'}]
    review_slot(pipeline, '2026-11-25', 9)
    review_slot(pipeline, '2026-11-25', 9)
    assert len(calls(pipeline, 'DailyLifeEvent')) == 3
    assert len(pipeline.store.list_activities('fixture')) == 2
    assert pipeline.store.list_inner_life('fixture')[0]['status'] == 'failed'
    review_slot(pipeline, '2026-11-25', 12)
    assert len(pipeline.store.list_activities('fixture')) == 3


def test_cost_pause_does_not_consume_slots(pipeline, monkeypatch):
    monkeypatch.setattr(pipeline.store.costs, 'paused', lambda: True)
    review_slot(pipeline, '2026-11-24', 12)
    assert not calls(pipeline, 'DailyLifeFoundation')
    with pipeline.store.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM daily_life_slots').fetchone()[0] == 0
    monkeypatch.setattr(pipeline.store.costs, 'paused', lambda: False)
    review_slot(pipeline, '2026-11-24', 12)
    assert len(calls(pipeline, 'DailyLifeEvent')) == 1


def test_deleting_a_detail_removes_only_that_detail(pipeline):
    pipeline.config.autonomy.daily_life.details_max = 1
    pipeline.client.daily_life_foundation_responses = [{'details': [{'content': '静かな職場。'}]}]
    pipeline.client.daily_life_responses = [{'topic': '昼', 'summary': '職場で水を飲んだ。', 'details': [{'content': '青い水筒。'}]},
                                          {'topic': '夕方', 'summary': '水筒を洗った。', 'details': []}]
    review_slot(pipeline, '2026-11-24', 12)
    foundation = pipeline.store.life_details('fixture')[-1]
    review_slot(pipeline, '2026-11-24', 18)
    c = context(calls(pipeline, 'DailyLifeEvent')[-1])
    assert [d['content'] for d in c['life_details']] == ['青い水筒。']
    assert len(c['life_events']) == 1
    with clock.at('2026-11-24 19:00'):
        pipeline.store.change_life_detail('fixture', foundation['id'])
        # Only the deleted detail stops being used; recorded events stay.
        assert [d['content'] for d in pipeline.store.life_details('fixture')] == ['青い水筒。']
        assert len(pipeline.store.life_events('fixture')) == 2
        pipeline.store.change_life_detail('fixture', pipeline.store.life_details('fixture')[0]['id'], '赤い水筒。')
        assert [d['content'] for d in pipeline.store.life_details('fixture')] == ['赤い水筒。']


def test_edited_canon_selected_only_by_prejudge_and_unknown_id_dropped(pipeline):
    pipeline.client.daily_life_foundation_responses = [{'details': [{'content': '住宅街で暮らしている。'}]}]
    review_slot(pipeline, '2026-11-24', 12)
    fact = pipeline.store.life_details('fixture')[0]
    candidate = {**fact, 'ref': f"canon:{fact['id']}"}
    assert assemble_packet(pipeline.character, PreJudge(), candidate_memories=[candidate])['canon_facts'] == []
    judge = PreJudge(memory_use=[{'ref': candidate['ref'], 'relevant_now': 'yes', 'counterevidence': 'no', 'continuation': 'no'}])
    assert assemble_packet(pipeline.character, judge, candidate_memories=[candidate])['canon_facts'][0]['content'] == fact['content']
    pipeline.store.change_life_detail('fixture', fact['id'])
    assert not assemble_packet(pipeline.character, judge, candidate_memories=pipeline.store.list_canon('fixture'))['canon_facts']
