"""Daily slots and persistence. All choices about life belong to the steward."""
from datetime import timedelta
from hashlib import sha256
from typing import ClassVar, Literal

from pydantic import Field

from cbs import clock
from cbs.autonomy import AutonomyField, ask, extract_activity
from cbs.display_text import display_call
from cbs.inner import recent_monologues, update_inner
from cbs.storage import dump_trace


class LifeDetail(AutonomyField):
    kind: Literal['daily_life'] = 'daily_life'
    content: str = Field(min_length=1, max_length=1000)


class DailyLifeFoundation(AutonomyField):
    llm_role: ClassVar[str] = 'steward'
    details: list[LifeDetail] = Field(default_factory=list, max_length=40)


class DailyLifeEvent(AutonomyField):
    llm_role: ClassVar[str] = 'steward'
    topic: str = Field(min_length=1, max_length=300)
    summary: str = Field(min_length=1, max_length=1800)
    details: list[LifeDetail] = Field(default_factory=list, max_length=5)


class SelfReflection(AutonomyField):
    llm_role: ClassVar[str] = 'steward'
    topic: str = Field(min_length=1, max_length=300)
    summary: str = Field(min_length=1, max_length=1800)


def life_context(pipeline, *, include_turns=True):
    store, cid = pipeline.store, pipeline.config.character.id
    model = store.current_model(pipeline.character)
    character = store.current_character(pipeline.character)
    canon = store.list_canon(cid)
    details = store.life_details(cid, pipeline.config.autonomy.daily_life.details_max)
    context = {'now': clock.stamp(clock.iso()), 'season': clock.season(clock.now().month),
            'author_sources': character.sources, 'character_summary': model.summary,
            'life_history_known': [{k: v for k, v in e.items() if k != 'major_unknowns'}
                                   for e in model.life_history.elements()],
            'current_life': character.expression.current_life, 'world': character.world,
            'canon_facts': [c for c in canon if c['provenance'] not in ('daily_life_foundation', 'daily_life')],
            'life_details': details, 'now_summary': store.now_summary(cid),
            'life_events': store.life_events(cid, limit=None),
            'agreed_plans': [p for p in store.list_plans(cid, active_only=True) if p['state'] in ('agreed', 'rescheduled')],
            'feeling': store.current_feeling(cid),
            'wants': [{k: t.get(k) for k in ('kind', 'topic', 'detail', 'direction', 'motive')}
                      for t in sorted(store.list_threads(cid, eligible_only=True), key=lambda t: -(t.get('weight') or 0))[:10]],
            'private_facts_policy': store.private_context(cid)}
    if include_turns:
        from cbs.photos import model_turns
        with store.connect() as db:
            turns = [dict(r) for r in db.execute(
                "SELECT t.id, t.created_at, t.user_text, t.assistant_text FROM turns t JOIN sessions s ON s.id=t.session_id WHERE s.character_id=? "
                "AND t.status='completed' AND " + clock.sql_day('t.created_at') + "=? "
                "AND julianday(t.created_at)<=julianday(?) ORDER BY t.id", (cid, clock.today().isoformat(), clock.iso()))]
        # What was said today, with times; never traces or photo payloads.
        context['today_turns'] = [
            {'time': clock.stamp(t['created_at']), 'user_text': t['user_text'], 'assistant_text': t['assistant_text']}
            for t in model_turns(store, turns)
        ]
    return context


def ensure_foundation(pipeline):
    store, cid = pipeline.store, pipeline.config.character.id
    with store.connect() as db:
        db.execute('INSERT OR IGNORE INTO daily_life_state(character_id) VALUES (?)', (cid,))
        if db.execute('SELECT foundation_done FROM daily_life_state WHERE character_id=?', (cid,)).fetchone()[0]:
            return
    context = life_context(pipeline)
    result, trace = display_call(lambda: ask(pipeline, 'daily_life_foundation', DailyLifeFoundation, context),
                                lambda r: [d.content for d in r[0].details])
    with store.connect() as db:
        for detail in result.details:
            store._canon(db, cid, detail.kind, detail.content, None, None, provenance='daily_life_foundation')
        # Even an empty foundation is finished: author canon may already cover everything.
        db.execute('UPDATE daily_life_state SET foundation_done=1 WHERE character_id=?', (cid,))


def run_life_activity(pipeline, kind, day, hour, period_start):
    store, cid = pipeline.store, pipeline.config.character.id
    trace, activity_id = {}, None
    try:
        ensure_foundation(pipeline)
        context = {**life_context(pipeline, include_turns=(kind != 'daily_life')),
                   'period_start': clock.stamp(period_start),
                   'period_end': clock.stamp(clock.iso()), 'slot_hour': hour}
        if kind == 'self_reflection':
            context['recent_monologues'] = recent_monologues(store, cid)
        schema = DailyLifeEvent if kind == 'daily_life' else SelfReflection
        result, trace = display_call(lambda: ask(pipeline, kind, schema, context),
            lambda r: [r[0].topic, r[0].summary, *[d.content for d in getattr(r[0], 'details', [])]])
        with store.connect() as db:
            run = db.execute("INSERT INTO inner_life_runs(character_id,created_at,action,reason,status,trace_json) "
                             "VALUES (?,?,?,?,'completed',?)",
                             (cid, clock.iso(), kind, '暮らしの時刻', dump_trace(trace)))
            activity = db.execute("INSERT INTO activities(character_id,run_id,kind,topic,summary,created_at,status) "
                                  "VALUES (?,?,?,?,?,?,'completed')",
                                  (cid, run.lastrowid, kind, result.topic, result.summary, clock.iso()))
            activity_id = activity.lastrowid
            db.execute('UPDATE daily_life_slots SET activity_id=? WHERE character_id=? AND day=? AND hour=? AND kind=?',
                       (activity_id, cid, day, hour, kind))
            for detail in getattr(result, 'details', []):
                store._canon(db, cid, detail.kind, detail.content, None, None,
                             provenance='daily_life', source_activity=activity_id)
        if kind == 'daily_life':
            extract_activity(pipeline, activity_id, kind, result.topic, result.summary, trace)
        event = next(a for a in store.life_events(cid, limit=None) if a['id'] == activity_id)
        update_inner(pipeline, f'activity:{activity_id}', {'kind': 'activity', 'activity': event})
        with store.connect() as db:
            db.execute('UPDATE inner_life_runs SET trace_json=? WHERE id=?',
                       (dump_trace(pipeline._safe_trace(trace)), run.lastrowid))
        from cbs.note import fill_activity_notes
        fill_activity_notes(pipeline)
        return activity_id
    except Exception as error:
        from cbs.telemetry import record_error
        record_error(store, 'autonomy', error)
        trace = {'error': '暮らしの記録に失敗しました。保存済みの記録は保持します。', 'error_type': type(error).__name__}
        with store.connect() as db:
            db.execute("INSERT INTO inner_life_runs(character_id,created_at,action,reason,status,trace_json) "
                       "VALUES (?,?,?,?,'failed',?)", (cid, clock.iso(), kind, '暮らしの時刻', dump_trace(trace)))
        return activity_id


def slot_jitter_minutes(cid, day, kind, hour) -> int:
    digest = sha256(f'{cid}:{day}:{kind}:{hour}'.encode('utf-8')).digest()
    return int.from_bytes(digest[:4], 'big') % 26 - 10


def slot_time(day, hour, *, cid=None, kind='daily_life'):
    base = clock.parse(day) + timedelta(hours=hour, days=int(hour < clock.DAY_START_HOUR))
    if cid is None:
        return base
    target = base + timedelta(minutes=slot_jitter_minutes(cid, day, kind, hour))
    day_start = clock.day_start(day)
    day_end = day_start + timedelta(days=1, minutes=-1)
    return min(day_end, max(day_start, target))


def reflection_time(day, hours, *, cid=None):
    last_hour = max(hours, key=lambda h: slot_time(day, h))
    target = slot_time(day, last_hour) + timedelta(hours=1)
    if cid is not None:
        target += timedelta(minutes=slot_jitter_minutes(cid, day, 'self_reflection', -1))
    day_end = clock.day_start(day) + timedelta(days=1, minutes=-1)
    earliest = min(day_end, slot_time(day, last_hour, cid=cid) + timedelta(minutes=30))
    return min(day_end, max(earliest, target))


def catch_up_daily_life(pipeline):
    """Called only on the existing per-DB queue, once per slot, no previous-day replay."""
    store, cid, cfg = pipeline.store, pipeline.config.character.id, pipeline.config.autonomy.daily_life
    if store.upkeep_stop.is_set() or not pipeline.config.autonomy.inner_life or not cfg.enabled:
        return
    if getattr(store, 'costs', None) and store.costs.paused():
        return
    day = clock.today().isoformat()
    slots = {h: slot_time(day, h, cid=cid) for h in cfg.hours}
    hours = sorted(slots, key=slots.__getitem__)
    last_hour = hours[-1]
    with store.connect() as db:
        db.execute('INSERT OR IGNORE INTO daily_life_state(character_id) VALUES (?)', (cid,))
        used = {r[0] for r in db.execute("SELECT hour FROM daily_life_slots WHERE character_id=? AND day=? AND kind='daily_life'", (cid, day))}
        due = [h for h in hours if h not in used and slots[h] <= clock.now()]
        if due:
            caught = db.execute('SELECT catchup_day FROM daily_life_state WHERE character_id=?', (cid,)).fetchone()[0]
            # Consume all skipped slots, making a single current-day catch-up at most.
            db.executemany("INSERT INTO daily_life_slots(character_id,day,hour,kind) VALUES (?,?,?,'daily_life')",
                           [(cid, day, h) for h in due])
            if len(due) > 1:
                db.execute('UPDATE daily_life_state SET catchup_day=? WHERE character_id=?', (day, cid))
                if caught == day:
                    due = []
    if due:
        previous = [h for h in hours if slots[h] < slots[due[0]]]
        yesterday = (clock.local_date(day) - timedelta(days=1)).isoformat()
        start = slots[previous[-1]] if previous else slot_time(yesterday, last_hour, cid=cid)
        run_life_activity(pipeline, 'daily_life', day, due[-1], start)
    if cfg.reflection and reflection_time(day, hours, cid=cid) <= clock.now():
        with store.connect() as db:
            completed = db.execute("SELECT 1 FROM daily_life_slots s JOIN activities a ON a.id=s.activity_id "
                "WHERE s.character_id=? AND s.day=? AND s.hour=? AND s.kind='daily_life' AND a.status='completed'", (cid, day, last_hour)).fetchone()
            if not completed:
                return
            claimed = db.execute("INSERT OR IGNORE INTO daily_life_slots(character_id,day,hour,kind) VALUES (?,?,-1,'self_reflection')", (cid, day))
            if not claimed.rowcount:
                return
        run_life_activity(pipeline, 'self_reflection', day, -1, clock.day_start(day))
