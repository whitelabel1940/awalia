"""Daily slots and persistence. All choices about life belong to the steward."""
from datetime import datetime, timedelta
from hashlib import sha256
from typing import ClassVar, Literal

from pydantic import Field

from cbs import clock
from cbs.aspects import aspect_texts
from cbs.autonomy import AutonomyField, ask, extract_activity
from cbs.display_text import display_call
from cbs.inner import recent_monologues, relationship_domains_summary, update_inner
from cbs.memory import recent_impressions, related_past_memories
from cbs.situation import NORMAL_TURN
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
            'beliefs': aspect_texts(store.list_aspects(cid))['beliefs'],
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
                "AND julianday(t.created_at)<=julianday(?) AND NOT EXISTS "
                "(SELECT 1 FROM situations p WHERE p.character_id=s.character_id AND p.turn_id=t.id AND p.private=1) "
                "ORDER BY t.id DESC LIMIT 32", (cid, clock.today().isoformat(), clock.iso()))]
        # What was said today, with times; never traces or photo payloads.
        context['today_turns'] = [
            {'time': clock.stamp(t['created_at']), 'user_text': (t['user_text'] or '')[:800],
             'assistant_text': (t['assistant_text'] or '')[:800]}
            for t in model_turns(store, list(reversed(turns)))
        ]
    return context


def ensure_foundation(pipeline, *, snapshot=None, kind='daily_life'):
    store, cid = pipeline.store, pipeline.config.character.id
    with store.connect() as db:
        db.execute('INSERT OR IGNORE INTO daily_life_state(character_id) VALUES (?)', (cid,))
        if db.execute('SELECT foundation_done FROM daily_life_state WHERE character_id=?', (cid,)).fetchone()[0]:
            return True
    context = life_context(pipeline)
    result, trace = display_call(lambda: ask(pipeline, 'daily_life_foundation', DailyLifeFoundation, context),
                                lambda r: [d.content for d in r[0].details])
    with store.autonomy_transaction() as db:
        if snapshot and not snapshot.permits(store.activity_state(db, cid, pipeline.config.situation), kind):
            return False
        if db.execute('SELECT foundation_done FROM daily_life_state WHERE character_id=?', (cid,)).fetchone()[0]:
            return True
        for detail in result.details:
            store._canon(db, cid, detail.kind, detail.content, None, None, provenance='daily_life_foundation')
        # Even an empty foundation is finished: author canon may already cover everything.
        db.execute('UPDATE daily_life_state SET foundation_done=1 WHERE character_id=?', (cid,))
    return True


def _defer(db, cid, day):
    db.execute('UPDATE daily_life_state SET deferred_day=? WHERE character_id=?', (day, cid))


def _consume(db, cid, day, kind, hours, *, catchup=False, deferred=False):
    insert = 'INSERT OR IGNORE INTO daily_life_slots(character_id,day,hour,kind) VALUES (?,?,?,?)'
    if not db.execute(insert, (cid, day, hours[-1], kind)).rowcount:
        return False
    db.executemany(insert, [(cid, day, hour, kind) for hour in hours[:-1]])
    if kind == 'daily_life':
        db.execute('UPDATE daily_life_state SET catchup_day=CASE WHEN ? THEN ? ELSE catchup_day END, deferred_day=? '
                   'WHERE character_id=?', (catchup, day, day if deferred else None, cid))
    return True


def _allowed(db, cid, day, kind, snapshot, current):
    if clock.today().isoformat() != day:
        return False
    if snapshot.permits(current, kind):
        return True
    if kind == 'daily_life':
        _defer(db, cid, day)
    return False


def run_life_activity(pipeline, kind, day, hour, period_start, *, snapshot=None, due=None, catchup=False):
    store, cid = pipeline.store, pipeline.config.character.id
    cfg = pipeline.config.situation
    due = [hour] if due is None else due
    trace, activity_id = {}, None
    with store.autonomy_transaction() as db:
        db.execute('INSERT OR IGNORE INTO daily_life_state(character_id) VALUES (?)', (cid,))
        current = store.activity_state(db, cid, cfg)
        snapshot = snapshot or current
        if not _allowed(db, cid, day, kind, snapshot, current):
            return
    try:
        if kind == 'daily_life' and not ensure_foundation(pipeline, snapshot=snapshot, kind=kind):
            with store.connect() as db:
                _defer(db, cid, day)
            return
        context = {**life_context(pipeline, include_turns=(kind != 'daily_life')),
                   'period_start': clock.stamp(period_start),
                   'period_end': clock.stamp(clock.iso()), 'slot_hour': hour}
        if kind == 'daily_life':
            since = (clock.today() - timedelta(days=6)).isoformat()
            context['recent_daily_life'] = store.recent_life_events(cid, kind, limit=18, summary_limit=160, since=since)
            context['today_situations'] = store.today_situations(cid)
            view = store.current_situation(cid, cfg)
            if view and view['co_presence'] == 'together' and view['freshness'] == 'stale':
                context['current_situation'] = {k: view[k] for k in ('co_presence', 'freshness', 'elapsed')}
                if not view['private']:
                    context['current_situation']['frame'] = view['frame']
        else:
            context['recent_reflections'] = store.recent_life_events(cid, kind, limit=7, summary_limit=240)
            context['recent_impressions'] = recent_impressions(store, cid)
            context['related_past_memories'] = related_past_memories(pipeline, context)
            context['recent_monologues'] = recent_monologues(store, cid)
            context['relationship_domains'] = relationship_domains_summary(store.current_model(pipeline.character))
        with store.autonomy_transaction() as db:
            if not _allowed(db, cid, day, kind, snapshot, store.activity_state(db, cid, cfg)):
                return
        schema = DailyLifeEvent if kind == 'daily_life' else SelfReflection
        result, trace = display_call(lambda: ask(pipeline, kind, schema, context),
            lambda r: [r[0].topic, r[0].summary, *[d.content for d in getattr(r[0], 'details', [])]])
        with store.autonomy_transaction() as db:
            if not _allowed(db, cid, day, kind, snapshot, store.activity_state(db, cid, cfg)):
                return
            if not _consume(db, cid, day, kind, due, catchup=catchup):
                return
            run = db.execute("INSERT INTO inner_life_runs(character_id,created_at,action,reason,status,trace_json) "
                             "VALUES (?,?,?,?,'completed',?)",
                             (cid, clock.iso(), kind, '暮らしの時刻', dump_trace(trace)))
            activity = db.execute("INSERT INTO activities(character_id,run_id,kind,topic,summary,created_at,status) "
                                  "VALUES (?,?,?,?,?,?,'completed')",
                                  (cid, run.lastrowid, kind, result.topic, result.summary, clock.iso()))
            saved_id = activity.lastrowid
            db.execute('UPDATE daily_life_slots SET activity_id=? WHERE character_id=? AND day=? AND hour=? AND kind=?',
                       (saved_id, cid, day, hour, kind))
            for detail in getattr(result, 'details', []):
                store._canon(db, cid, detail.kind, detail.content, None, None,
                             provenance='daily_life', source_activity=saved_id)
        activity_id = saved_id
        if kind == 'daily_life':
            extract_activity(pipeline, activity_id, kind, result.topic, result.summary, trace)
        event = next(a for a in store.life_events(cid, limit=None) if a['id'] == activity_id)
        update_inner(pipeline, f'activity:{activity_id}', {'kind': 'activity', 'activity': event},
                     activity_snapshot=snapshot, activity_kind=kind)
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
        with store.autonomy_transaction() as db:
            if activity_id is None:
                if not _allowed(db, cid, day, kind, snapshot, store.activity_state(db, cid, cfg)):
                    return
                if not _consume(db, cid, day, kind, due, catchup=catchup):
                    return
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
    situation_cfg = pipeline.config.situation
    with store.autonomy_transaction() as db:
        db.execute('INSERT OR IGNORE INTO daily_life_state(character_id) VALUES (?)', (cid,))
        snapshot = store.activity_state(db, cid, situation_cfg)
        used = {r[0] for r in db.execute("SELECT hour FROM daily_life_slots WHERE character_id=? AND day=? AND kind='daily_life'", (cid, day))}
        due = [h for h in hours if h not in used and slots[h] <= clock.now()]
        catchup = False
        if due:
            if snapshot.blocks('daily_life'):
                _defer(db, cid, day)
                due = []
            else:
                state = db.execute('SELECT catchup_day,deferred_day FROM daily_life_state WHERE character_id=?',
                                   (cid,)).fetchone()
                together_end = store.last_together_end(db, cid, situation_cfg)
                conversation_at = snapshot.conversation_at
                conversation_overlaps = (conversation_at is not None and
                    conversation_at.timestamp() + situation_cfg.conversation_active_minutes * 60 > slots[due[0]].timestamp())
                deferred = (state['deferred_day'] == day or conversation_overlaps or
                            (together_end is not None and together_end.timestamp() >= slots[due[0]].timestamp()))
                catchup = len(due) > 1 and not deferred
                first_in_period = due[-1] if deferred else due[0]
                previous = [h for h in hours if slots[h] < slots[first_in_period]]
                yesterday = (clock.local_date(day) - timedelta(days=1)).isoformat()
                start = slots[previous[-1]] if previous else slot_time(yesterday, last_hour, cid=cid)
                if deferred:
                    start = max((at for at in (start, conversation_at, together_end) if at is not None),
                                key=datetime.timestamp)
                elif together_end is not None and together_end.timestamp() > start.timestamp():
                    start = together_end
                if (catchup and state['catchup_day'] == day) or start.timestamp() >= clock.now().timestamp():
                    _consume(db, cid, day, 'daily_life', due, catchup=catchup, deferred=deferred)
                    due = []
    if due:
        run_life_activity(pipeline, 'daily_life', day, due[-1], start, snapshot=snapshot, due=due, catchup=catchup)
    if cfg.reflection and reflection_time(day, hours, cid=cid) <= clock.now():
        with store.autonomy_transaction() as db:
            snapshot = store.activity_state(db, cid, situation_cfg)
            if snapshot.blocks('self_reflection') or db.execute(
                "SELECT 1 FROM daily_life_slots WHERE character_id=? AND day=? AND kind='self_reflection'",
                (cid, day)).fetchone():
                return
            completed = db.execute("SELECT 1 FROM daily_life_slots s JOIN activities a ON a.id=s.activity_id "
                "WHERE s.character_id=? AND s.day=? AND s.hour=? AND s.kind='daily_life' AND a.status='completed'", (cid, day, last_hour)).fetchone()
            if not completed:
                state = db.execute('SELECT deferred_day FROM daily_life_state WHERE character_id=?', (cid,)).fetchone()
                if state['deferred_day'] != day:
                    return
                active_today = db.execute(
                    f"""SELECT 1 FROM turns t JOIN sessions s ON s.id=t.session_id WHERE s.character_id=?
                        AND {NORMAL_TURN} AND {clock.sql_day('COALESCE(t.assistant_at,t.created_at)')}=?
                        UNION ALL SELECT 1 FROM activities WHERE character_id=? AND status='completed'
                        AND {clock.sql_day('created_at')}=? LIMIT 1""", (cid, day, cid, day)).fetchone()
                if not active_today:
                    return
        run_life_activity(pipeline, 'self_reflection', day, -1, clock.day_start(day), snapshot=snapshot)
