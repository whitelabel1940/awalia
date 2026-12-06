import json

import pytest

from cbs import clock
from cbs.character import Domain
from cbs.daily_life import run_life_activity
from cbs.inner import relationship_domains_summary, update_inner
from cbs.steward import submit


def test_relationship_domains_summary_filters_and_bounds_input(character):
    learned = [{'text': word * 210, 'conditions': '条件', 'episode_refs': ['episode:1']}
               for word in ('古', '前', '新')]
    rows = [
        Domain(id='R01', label='関' * 85, status='supported', known='既' * 210,
               evidence=['author:1'], related_signatures=['sig:1'], learned=learned),
        Domain(id='R02', label='未確定', status='open', known='対象外', learned=learned),
        Domain(id='R03', label='内容なし', status='tentative', known='', learned=[]),
        Domain(id='R04', label='既知のみ', status='well_supported', known='自分の時間も大切にする', learned=None),
        Domain(id='R10', label='学んだことのみ', status='contested', learned=learned[:1]),
    ]
    rows.extend(Domain(id=domain_id, label='対象外', status='supported', known='対象外')
                for domain_id in ('CBS01', 'CBS24', 'R00', 'R11', 'R010'))
    character.model.domains = rows

    assert relationship_domains_summary(character.model) == [
        {'id': 'R01', 'label': '関' * 80, 'status': 'supported', 'known': '既' * 200,
         'learned': [{'text': '新' * 200}, {'text': '前' * 200}]},
        {'id': 'R04', 'label': '既知のみ', 'status': 'well_supported',
         'known': '自分の時間も大切にする', 'learned': []},
        {'id': 'R10', 'label': '学んだことのみ', 'status': 'contested', 'known': None,
         'learned': [{'text': '古' * 200}]},
    ]


@pytest.fixture
def inner_inputs(pipeline):
    store, cid = pipeline.store, pipeline.config.character.id
    domain = Domain(id='R01', label='距離感', status='supported', known='ひとりの時間も大切にする')
    pipeline.character.model.domains = [domain]

    deleted = store.add_aspect(cid, 'belief', '削除した考え方')
    assert store.delete_aspect(cid, deleted)
    store.add_aspect(cid, 'communication', '話し方のくせ')
    beliefs = ['急がず考える' * 40, '迷ったら休む' * 40, '相手のペースを大切にする', '小さな変化を楽しむ']
    active = [store.add_aspect(cid, 'belief', belief) for belief in beliefs]
    # An overfull stored list exercises the input limit independently of the write limit.
    with store.connect() as db:
        db.execute('INSERT INTO partner_aspects (character_id,kind,content,origin,status,evidence_json,created_at,updated_at) '
                   'SELECT character_id,kind,?,origin,status,evidence_json,created_at,updated_at '
                   'FROM partner_aspects WHERE id=?', ('上限を超える考え方', active[-1]))
    return [belief[:200] for belief in beliefs], [
        {'id': 'R01', 'label': '距離感', 'status': 'supported', 'known': 'ひとりの時間も大切にする', 'learned': []},
    ]


def call_context(pipeline, schema):
    call, = [c for c in pipeline.client.calls if c.get('schema', {}).get('title') == schema]
    return json.loads(call['messages'][0]['content'])


def test_inner_update_receives_relationship_domains_and_active_beliefs(pipeline, inner_inputs):
    beliefs, domains = inner_inputs
    with clock.at('2026-11-24 22:20'):
        submit(pipeline.store, update_inner, pipeline, 'test:1', {'kind': 'gap'}).result(timeout=10)

    context = call_context(pipeline, 'InnerUpdate')
    assert context['beliefs'] == beliefs
    assert context['relationship_domains'] == domains
    assert pipeline.store.list_inner_updates(pipeline.config.character.id)[0]['status'] == 'completed'


def test_life_contexts_share_beliefs_and_reflection_gets_relationship_domains(pipeline, inner_inputs):
    beliefs, domains = inner_inputs
    day = '2026-11-24'
    store = pipeline.store
    with clock.at(f'{day} 22:20'):
        daily = submit(store, run_life_activity, pipeline, 'daily_life', day, 22,
                       clock.parse(f'{day} 18:00')).result(timeout=10)
    with clock.at(f'{day} 23:20'):
        reflection = submit(store, run_life_activity, pipeline, 'self_reflection', day, -1,
                            clock.parse(f'{day} 22:00')).result(timeout=10)

    assert daily and reflection
    daily_context = call_context(pipeline, 'DailyLifeEvent')
    assert daily_context['beliefs'] == beliefs
    assert 'relationship_domains' not in daily_context
    reflection_context = call_context(pipeline, 'SelfReflection')
    assert reflection_context['beliefs'] == beliefs
    assert reflection_context['relationship_domains'] == domains
