import json
from datetime import timedelta

from cbs import clock
from cbs.autonomy import catch_up
from cbs.daily_life import reflection_time, slot_jitter_minutes, slot_time
from cbs.steward import submit


DAY = '2026-11-24'
CID = 'fixture'


def review(pipeline, at):
    with clock.at(at):
        submit(pipeline.store, catch_up, pipeline, 0).result(timeout=10)


def contexts(pipeline, name):
    return [json.loads(call['messages'][0]['content']) for call in pipeline.client.calls
            if call.get('schema', {}).get('title') == name]


def test_jitter_is_deterministic_and_varies_with_every_part_of_the_slot():
    original = (CID, DAY, 'daily_life', 22)
    assert slot_jitter_minutes(*original) == slot_jitter_minutes(*original) == -8
    assert slot_jitter_minutes(CID, DAY, 'self_reflection', -1) == 6

    variations = (
        [(f'character_{i}', DAY, 'daily_life', 22) for i in range(20)],
        [(CID, f'2026-11-{i:02}', 'daily_life', 22) for i in range(1, 21)],
        [(CID, DAY, 'daily_life', i) for i in range(24)],
        [(CID, DAY, kind, 22) for kind in ('daily_life', 'self_reflection')],
    )
    for slots in variations:
        offsets = {slot_jitter_minutes(*slot) for slot in slots}
        assert len(offsets) > 1
        assert all(-10 <= offset <= 15 for offset in offsets)


def test_slot_and_reflection_stay_within_the_four_am_day():
    day_start = clock.day_start(DAY)
    day_end = day_start + timedelta(days=1, minutes=-1)
    assert slot_jitter_minutes(CID, DAY, 'daily_life', 4) == -4
    assert slot_time(DAY, 4, cid=CID) == day_start
    assert slot_time(DAY, 3, cid=CID) == clock.parse('2026-11-25 02:59')
    assert reflection_time(DAY, [3, 4], cid=CID) == day_end
    assert reflection_time(DAY, [4], cid=CID) == clock.parse(f'{DAY} 05:06')

    assert slot_time(DAY, 22) == clock.parse(f'{DAY} 22:00')
    assert reflection_time(DAY, [12, 18, 22]) == clock.parse(f'{DAY} 23:00')
    assert reflection_time(DAY, [12, 18, 22], cid=CID) == clock.parse(f'{DAY} 23:06')


def test_reflection_waits_until_the_later_slot_and_runs_once(pipeline):
    pipeline.config.autonomy.daily_life.enabled = True
    review(pipeline, f'{DAY} 22:20')
    assert [event['slot_hour'] for event in contexts(pipeline, 'DailyLifeEvent')] == [22]
    assert contexts(pipeline, 'SelfReflection') == []
    review(pipeline, f'{DAY} 23:05')
    assert contexts(pipeline, 'SelfReflection') == []
    review(pipeline, f'{DAY} 23:20')
    review(pipeline, f'{DAY} 23:30')
    assert len(contexts(pipeline, 'SelfReflection')) == 1
    assert [a['kind'] for a in pipeline.store.list_activities(CID)] == ['self_reflection', 'daily_life']


def test_only_writers_receive_the_latest_eight_bounded_monologues(pipeline):
    pipeline.config.autonomy.daily_life.enabled = True
    review(pipeline, f'{DAY} 22:20')
    past = [(clock.parse(f'{DAY} 22:{30 + minute}').isoformat(), f'{minute}番目' + 'あ' * 220)
            for minute in range(9)]
    with pipeline.store.connect() as db:
        db.executemany('INSERT INTO monologues (character_id,created_at,text,trigger_ref) VALUES (?,?,?,?)',
                       [(CID, *entry, f'test:{i}') for i, entry in enumerate(reversed(past))] +
                       [('other', clock.parse(f'{DAY} 22:40').isoformat(), '別の人物の独り言', 'test:other')])
    current = f'{DAY} 23:20'
    new_text = '今日は少し肩の力が抜けた。'
    pipeline.client.monologue_responses = [{'text': new_text}]
    with clock.at(current):
        expected = [{'time': clock.stamp(created_at), 'text': text[:200]} for created_at, text in reversed(past[1:])]
    review(pipeline, current)

    assert 'recent_monologues' not in contexts(pipeline, 'DailyLifeEvent')[0]
    assert 'recent_monologues' not in contexts(pipeline, 'DailyLifeFoundation')[0]
    assert contexts(pipeline, 'SelfReflection')[0]['recent_monologues'] == expected
    assert contexts(pipeline, 'Monologue')[-1]['recent_monologues'] == expected
    assert 'recent_monologues' not in contexts(pipeline, 'InnerUpdate')[-1]
    assert 'recent_monologues' not in contexts(pipeline, 'VoiceCheck')[-1]
    assert pipeline.store.list_monologues(CID)[-1]['text'] == new_text
