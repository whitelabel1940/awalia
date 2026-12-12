"""Persistent feelings and wants. Only the steward interprets events."""
from cbs.storage import dump_trace
import json
from typing import ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from cbs import clock
from cbs.aspects import aspect_texts
from cbs.autonomy_store import bounded_threads, thread_prompt_view
from cbs.situation import public_situation

LEVELS = {'energy': ('低い', 'ふつう', '高い'), 'social': ('低い', 'ふつう', '高い'),
          'concern': ('なし', '少し', '強い')}
BASELINE = {'energy': 'ふつう', 'social': 'ふつう', 'concern': 'なし'}
RELATIONSHIP_DOMAIN_IDS = {f'R{i:02d}' for i in range(1, 11)}
Direction = Literal['気にかける', '伝えたい', '自分のことを話したい', '思い出を話したい', '黙ってそばにいたい', '知りたい', '約束']


class InnerField(BaseModel):
    model_config = ConfigDict(extra='forbid')


class FeelingLevels(InnerField):
    energy: Literal['低い', 'ふつう', '高い']
    social: Literal['低い', 'ふつう', '高い']
    concern: Literal['なし', '少し', '強い']


class Feeling(InnerField):
    sentence: str = Field(min_length=1, max_length=500)
    levels: FeelingLevels


class Want(InnerField):
    operation: Literal['new', 'append', 'skip'] = 'new'
    private: bool = False
    fact_ref: str | None = None
    thread_ref: str | None = None
    direction: Direction
    motive: str = Field(min_length=1, max_length=600)
    topic: str = Field(min_length=1, max_length=300)
    detail: str = Field(min_length=1, max_length=1000)
    weight: float = Field(ge=0, le=1)
    trigger_ref: str = Field(min_length=1)


class InnerUpdate(InnerField):
    llm_role: ClassVar[str] = 'steward'
    feeling: Feeling
    wants: list[Want] = Field(default_factory=list, max_length=5)
    current_expression: Literal['neutral', 'smile', 'shy', 'surprised', 'sad', 'troubled', 'thinking', 'pout', 'unchanged'] = 'unchanged'
    status_line: str | None = Field(default=None, max_length=40)

    @field_validator('status_line', mode='before')
    @classmethod
    def one_line(cls, value):
        return (' '.join(value.split()) or None) if isinstance(value, str) else value


def relationship_domains_summary(model):
    summary = []
    for domain in model.domains:
        if domain.id not in RELATIONSHIP_DOMAIN_IDS or domain.status == 'open':
            continue
        learned = [{'text': item['text'][:200]} for item in reversed(getattr(domain, 'learned', None) or [])
                   if isinstance(item, dict) and item.get('text')][:2]
        if not (domain.known or learned):
            continue
        summary.append({'id': domain.id, 'label': domain.label[:80], 'status': domain.status,
                        'known': domain.known[:200] if domain.known is not None else None,
                        'learned': learned})
    return summary


def recent_monologues(store, cid, limit=8):
    with store.connect() as db:
        rows = db.execute('SELECT created_at, text FROM monologues WHERE character_id=? '
                          'ORDER BY julianday(created_at) DESC, id DESC LIMIT ?', (cid, limit)).fetchall()
    return [{'time': clock.stamp(row['created_at']), 'text': row['text'][:200]} for row in rows]


def update_inner(pipeline, trigger_ref, event, *, retroactive=False, activity_snapshot=None, activity_kind='inner_life'):
    """Called on the per-DB queue. Each source event is applied atomically at most once."""
    if getattr(pipeline.store, 'costs', None) and pipeline.store.costs.paused():
        return
    store, cid, trace, run_id = pipeline.store, pipeline.config.character.id, {}, None
    situation_cfg = pipeline.config.situation
    try:
        with store.autonomy_transaction() as db:
            if activity_snapshot and not activity_snapshot.permits(store.activity_state(db, cid, situation_cfg), activity_kind):
                return
            # Only a fully committed update is terminal. A process can stop
            # between the durable running marker and its atomic application.
            db.execute("DELETE FROM inner_update_runs WHERE character_id=? AND trigger_ref=? AND status='running'", (cid, trigger_ref))
            cursor = db.execute("INSERT OR IGNORE INTO inner_update_runs (character_id,created_at,trigger_ref,status) VALUES (?,?,?,'running')",
                                (cid, clock.iso(), trigger_ref))
            if not cursor.rowcount:
                return
            run_id = cursor.lastrowid
        from cbs.autonomy import ask
        model = store.current_model(pipeline.character)
        threads = store.list_threads(cid, eligible_only=True)
        from cbs.sharing import ShareChoice, share_candidates
        shares = share_candidates(pipeline, json.dumps(event, ensure_ascii=False))
        threads = list({t['ref']: t for t in [*threads, *shares]}.values())
        context = {'now': clock.iso(), 'feeling': store.current_feeling(cid),
                   'wants': bounded_threads(threads, keep_refs={s['ref'] for s in shares}),
                   'share_candidates': [thread_prompt_view(s) for s in shares],
                   'trigger_ref': trigger_ref, 'event': event, 'character_summary': model.summary,
                   'relationship_domains': relationship_domains_summary(model),
                   'beliefs': aspect_texts(store.list_aspects(cid))['beliefs'],
                   'signatures': [s.model_dump(mode='json') for s in model.signatures],
                   'demeanor': pipeline.store.current_character(pipeline.character).expression.model_dump(mode='json').get('demeanor', {}),
                   'private_facts_policy': store.private_context(cid)}
        context['current_situation'] = public_situation(store.current_situation(cid, situation_cfg))
        context['current_expression'] = store.resident_expression(
            cid, pipeline.config.autonomy.resident_expression_neutral_minutes)['expression']
        context['current_status_line'] = store.current_status_line(cid, max_hours=pipeline.config.inner.status_line_hours)
        # Order inner choices by decision start, rather than slow completion time.
        expression_at = context['now']
        output, state_trace = ask(pipeline, 'inner_update', InnerUpdate, context)
        trace['inner'] = state_trace
        from cbs.pipeline import INTERNAL_MARKERS
        status_line = output.status_line
        if status_line and INTERNAL_MARKERS.search(status_line):
            trace.setdefault('warnings', []).append('ひとことステータスに内部識別子が含まれていたため除外しました。')
            status_line = None
        from cbs.voice_text import Monologue, voice_call
        monologue = voice_call(pipeline, 'note_monologue', Monologue,
                              {'event': event, 'feeling': output.feeling.model_dump(mode='json'),
                               'recent_monologues': recent_monologues(store, cid)},
                              lambda e: [e.text], purpose='autonomy', trace=trace)
        available = {t['ref']: t for t in threads}
        allowed_triggers = {trigger_ref} | {t['trigger_ref'] for t in threads if t['trigger_ref']} | {t['source_ref'] for t in threads}
        with store.autonomy_transaction() as db:
            if activity_snapshot and not activity_snapshot.permits(store.activity_state(db, cid, situation_cfg), activity_kind):
                db.execute("DELETE FROM inner_update_runs WHERE id=?", (run_id,))
                return
            db.execute('INSERT INTO inner_states '
                '(character_id,created_at,sentence,levels_json,trigger_ref,origin,current_expression,expression_at,status_line) '
                'VALUES (?,?,?,?,?,?,?,?,?)',
                (cid, clock.iso(), output.feeling.sentence, output.feeling.levels.model_dump_json(), trigger_ref,
                 'retroactive' if retroactive else 'llm',
                 None if output.current_expression == 'unchanged' else output.current_expression, expression_at,
                 None if retroactive else status_line))
            for n, want in enumerate(output.wants):
                if want.operation == 'skip':
                    continue
                if want.trigger_ref not in allowed_triggers or (want.thread_ref and want.thread_ref not in available):
                    trace.setdefault('warnings', []).append('想いの未知の参照を除外しました。')
                    continue
                allowed_fact = next((f for f in context['private_facts_policy'] if f['ref'] == want.fact_ref and f['allow_mention']), None)
                if want.fact_ref and (not want.private or not allowed_fact or
                                     (want.thread_ref and available[want.thread_ref]['source_ref'] != want.fact_ref)):
                    trace.setdefault('warnings', []).append('想いの私的な事実の参照を除外しました。')
                    continue
                if want.private and not allowed_fact and not (want.thread_ref and available[want.thread_ref].get('private') and available[want.thread_ref].get('may_initiate')):
                    if want.thread_ref:
                        old = db.execute('SELECT * FROM threads WHERE id=? AND character_id=?', (available[want.thread_ref]['id'],cid)).fetchone()
                        store._thread_status(db,old,'dropped')
                    trace.setdefault('warnings', []).append('私的な話題の想いは自発話に使いません。')
                    continue
                if want.operation == 'append' and not want.thread_ref:
                    trace.setdefault('warnings', []).append('追記先のない想いを除外しました。')
                    continue
                if want.thread_ref and available[want.thread_ref]['status'] == 'used' and want.operation != 'append':
                    trace.setdefault('warnings', []).append('使用済みの想いには明示された新しい点だけ追記できます。')
                    continue
                shared = not want.thread_ref or available[want.thread_ref]['kind'] in ('share', 'want')
                if shared and want.private and allowed_fact and not want.thread_ref:
                    if db.execute("SELECT 1 FROM threads WHERE character_id=? AND kind='want' AND source_ref=?", (cid, want.fact_ref)).fetchone():
                        trace.setdefault('warnings', []).append('既存の私的な想いには新しい点の明示された追記が必要です。')
                        continue
                    tid = store._thread(db, cid, 'want', want.topic, want.detail, want.fact_ref, want.weight)
                elif shared:
                    tid = store.apply_share_choice(db, cid, ShareChoice(
                        operation='append' if want.thread_ref else 'new', thread_ref=want.thread_ref, detail=want.detail),
                        threads, want.topic, want.detail, f'inner_update:{run_id}:{n}', want.weight, kind='want')
                elif want.thread_ref:
                    tid = available[want.thread_ref]['id']
                before = dict(db.execute('SELECT * FROM threads WHERE id=? AND character_id=?', (tid, cid)).fetchone())
                # Preserve kind/source/due date. Only an explicit append above
                # can reopen a used share/want; follow-up eligibility is intact.
                db.execute('UPDATE threads SET topic=?,detail=?,direction=?,motive=?,trigger_ref=?,weight=?,weight_at=?,updated_at=? WHERE id=?',
                    (before['topic'] if shared else want.topic, before['detail'] if shared else want.detail,
                     want.direction, want.motive, want.trigger_ref, want.weight, clock.iso(), clock.iso(), tid))
                store._thread_history(db, tid, 'inner_update', before)
            db.execute('INSERT INTO monologues (character_id,created_at,text,trigger_ref) VALUES (?,?,?,?)',
                       (cid, clock.iso(), monologue.text, trigger_ref))
            store.consume_private_followups(db, cid, trace.get('used_private_followups', []))
            db.execute("UPDATE inner_update_runs SET status='completed',trace_json=? WHERE id=?",
                       (dump_trace(pipeline._safe_trace(trace)), run_id))
    except Exception as error:
        # Never expose an exception string: provider errors may contain credentials.
        trace = pipeline._safe_trace(trace or getattr(error, 'trace', None) or {})
        trace['error'] = '内面の更新に失敗しました。会話・活動と前の内面を保持します。'
        if run_id is not None:
            try:
                with store.connect() as db:
                    db.execute("UPDATE inner_update_runs SET status='failed',trace_json=? WHERE id=?",
                               (dump_trace(trace), run_id))
            except Exception:
                pass  # A failed diagnostic write must not propagate into a conversation/activity.


def update_long_gap(pipeline, *, activity_snapshot=None):
    previous = pipeline.store.previous_utterance(pipeline.config.character.id)
    if previous and (clock.now() - clock.parse(previous)).total_seconds() >= pipeline.config.inner.long_gap_hours * 3600:
        update_inner(pipeline, f'gap:{previous}:{clock.today().isoformat()}',
                     {'kind': 'gap', 'previous_utterance': previous, 'elapsed': clock.gap(previous)},
                     activity_snapshot=activity_snapshot)


def inspector_inner(pipeline):
    store, cid = pipeline.store, pipeline.config.character.id
    store.expire_threads(cid, pipeline.config.autonomy.thread_expiry_days)
    return {'feelings': store.list_inner_states(cid), 'wants': store.list_threads(cid, with_history=True),
            'monologues': store.list_monologues(cid), 'decisions': store.list_proactive(cid),
            'updates': store.list_inner_updates(cid)}
