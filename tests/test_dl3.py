import json

import pytest

from cbs import clock
from cbs.daily_life import run_life_activity
from cbs.inner import recent_monologues
from cbs.memory import recent_impressions
from cbs.runtime import read_prompt


CID = 'fixture'
NOW = '2026-12-10 23:00'


def request_context(pipeline, schema):
    [call] = [call for call in pipeline.client.calls if call.get('schema', {}).get('title') == schema]
    return json.loads(call['messages'][0]['content'])


def add_activity(db, at, topic, *, kind='daily_life', status='completed', cid=CID):
    at = clock.parse(at).isoformat()
    run = db.execute("INSERT INTO inner_life_runs (character_id,created_at,action,reason,status,trace_json) "
                     "VALUES (?,?,?,?,?,'{}')",
                     (cid, at, kind, 'テスト', status))
    return db.execute('INSERT INTO activities (character_id,run_id,kind,topic,summary,created_at,status) '
                      'VALUES (?,?,?,?,?,?,?)', (cid, run.lastrowid, kind, topic, topic * 3, at, status)).lastrowid


def add_episode(db, conversation, at, summary, impression, *, created_at=NOW, job_id=None, cid=CID):
    started_at = clock.parse(at).isoformat() if at else ''
    return db.execute(
        'INSERT INTO memory_episodes (character_id,conversation_id,job_id,started_at,ended_at,created_at,'
        'summary,details,importance,pinned,impression) VALUES (?,?,?,?,?,?,?,?,0.5,0,?)',
        (cid, conversation, job_id, started_at, started_at or clock.parse(created_at).isoformat(),
         clock.parse(created_at).isoformat(), summary, '会話の詳しい内容', impression),
    ).lastrowid


def test_recent_monologues_default_to_eight_in_time_order(store):
    past = [(f'2026-12-10 22:{minute:02}', f'{minute}番目' + 'あ' * 220) for minute in range(10)]
    with clock.at(NOW), store.connect() as db:
        db.executemany('INSERT INTO monologues (character_id,created_at,text,trigger_ref) VALUES (?,?,?,?)',
                       [(CID, clock.parse(at).isoformat(), line, 'test') for at, line in reversed(past)]
                       + [('other', clock.iso(), '別の人物', 'test')])
    with clock.at(NOW):
        expected = [{'time': clock.stamp(at), 'text': line[:200]} for at, line in reversed(past[-8:])]
        assert recent_monologues(store, CID) == expected
        assert recent_monologues(store, CID, limit=2) == expected[:2]


@pytest.mark.parametrize('extra_event', [False, True], ids=['seven_days', 'eighteen_events'])
def test_daily_life_gets_its_own_bounded_history(pipeline, extra_event):
    store = pipeline.store
    recent = [(NOW, '今日' * 100), ('2026-12-09 20:00', '昨日' * 100)]
    recent += [(f'2026-12-08 22:{minute:02}', 'おととい' * 40 + str(minute)) for minute in reversed(range(15))]
    boundary = ('2026-12-04 04:00', '窓の最初' * 40)
    extra = ('2026-12-06 12:00', '数日前' * 50)
    with clock.at(NOW):
        with store.connect() as db:
            add_activity(db, *boundary)
            for at, topic in recent:
                add_activity(db, at, topic)
            if extra_event:
                add_activity(db, *extra)
            add_activity(db, '2026-12-04 03:59', '窓の外')
            add_activity(db, '2026-12-10 23:01', '未来')
            add_activity(db, '2026-12-10 22:59', '失敗', status='failed')
            add_activity(db, '2026-12-10 22:59', '別の人物', cid='other')
            add_activity(db, '2026-12-09 22:00', '昨日の考え事', kind='self_reflection')
        life_events = store.life_events(CID, limit=None)
        assert [event['topic'] for event in life_events] == ['昨日の考え事', recent[1][1], recent[0][1]]

        assert run_life_activity(pipeline, 'daily_life', clock.day(NOW), 22, clock.parse('2026-12-10 19:00'))
        context = request_context(pipeline, 'DailyLifeEvent')
        expected = [{'time': clock.stamp(at), 'topic': topic[:120], 'summary': (topic * 3)[:160]}
                    for at, topic in [*recent, extra if extra_event else boundary]]
        assert context['recent_daily_life'] == expected
        assert context['life_events'] == life_events
        assert 'recent_reflections' not in context and 'recent_impressions' not in context
        assert 'recent_daily_life' not in request_context(pipeline, 'DailyLifeFoundation')


def test_reflection_gets_its_own_history_and_spaced_impressions(pipeline):
    store = pipeline.store
    reflections = [(f'2026-11-{day:02} 23:00', f'{day}日の考え事' * 30) for day in range(1, 9)]
    impressions = [
        (NOW, 'いちばん新しい会話' * 24, '少し気になった' * 32),
        ('2026-12-09 22:00', 'きのうの会話', 'きのうの印象'),
        ('2026-12-05 21:00', '開始時刻のない会話', '数日後も残った印象'),
        ('2026-12-02 14:00', '一週間前の会話', '一週間前の印象'),
        ('2026-11-27 04:00', '十四日窓の先頭の会話', 'いちばん古い印象'),
    ]
    with clock.at(NOW):
        conversation = store.prepare_conversation(store.create_session(CID)['id'])
        with store.connect() as db:
            for at, topic in reversed(reflections):
                add_activity(db, at, topic, kind='self_reflection')
            add_activity(db, '2026-12-10 23:01', '未来', kind='self_reflection')
            add_activity(db, '2026-12-10 22:59', '失敗', kind='self_reflection', status='failed')
            add_activity(db, '2026-12-10 22:59', '別の人物', kind='self_reflection', cid='other')
            add_activity(db, '2026-12-10 22:59', '暮らしの出来事')
            for at, summary, impression in impressions:
                add_episode(db, conversation, '' if at == impressions[2][0] else at, summary, impression,
                            created_at=at if at == impressions[2][0] else NOW)
            add_episode(db, conversation, '2026-11-27 03:59', '期間外', '期間外の印象')
            add_episode(db, conversation, '2026-12-10 23:01', '未来', '未来の印象')
            add_episode(db, conversation, '2026-12-10 22:59', '別の人物', '別の人物の印象', cid='other')
            for value in (None, '', ' \t\u3000'):
                add_episode(db, conversation, '2026-12-10 22:59', '空の印象', value)

        assert run_life_activity(pipeline, 'self_reflection', clock.day(NOW), -1, clock.day_start(NOW))
        context = request_context(pipeline, 'SelfReflection')
        assert context['recent_reflections'] == [
            {'time': clock.stamp(at), 'topic': topic[:120], 'summary': (topic * 3)[:240]}
            for at, topic in reversed(reflections[1:])
        ]
        expected = [{'time': clock.stamp(at), 'summary': summary[:180], 'impression': impression[:200]}
                    for at, summary, impression in (impressions[0], impressions[2], impressions[-1])]
        assert context['recent_impressions'] == recent_impressions(store, CID) == expected
        assert 'recent_daily_life' not in context


def test_reflection_impressions_share_the_d3_private_exclusions(pipeline):
    store = pipeline.store
    earlier = '2026-12-08 12:00'
    with clock.at(earlier):
        session = store.create_session(CID)['id']
        conversation = store.prepare_conversation(session)
        first, private_turn, last = [store.add_turn(session, '会話の文', '返事', {}) for _ in range(3)]
    with clock.at(NOW):
        with store.connect() as db:
            job = db.execute('INSERT INTO memory_jobs (conversation_id,first_turn,last_turn) VALUES (?,?,?)',
                             (conversation, first, last)).lastrowid
            db.execute('INSERT INTO situations (character_id,created_at,turn_id,op,co_presence,ends,private) '
                       "VALUES (?,?,?,'set','apart','today',1)", (CID, clock.parse(earlier).isoformat(), private_turn))
            add_episode(db, conversation, earlier, '非公開の状況', '状況からの印象', job_id=job)
            denied = add_episode(db, conversation, NOW, '触れない事実', '触れない印象')
            allowed_at = '2026-12-10 22:00'
            allowed = add_episode(db, conversation, allowed_at, '許可された事実', '許可された印象')
            public_at = '2026-12-09 14:00'
            add_episode(db, conversation, public_at, '普通の会話', '普通の印象')
            db.execute("INSERT INTO private_preferences (character_id,category,allow_mention) VALUES (?,'other',1)",
                       (CID,))
            db.executemany(
                'INSERT INTO user_facts (character_id,content,source_episode,status,learned_at,last_confirmed_at,'
                "importance,pinned,private,private_category,mention_override) VALUES (?,?,?,?,?,?,0.5,0,1,'other',?)",
                [(CID, '以前の私的な事実', denied, 'superseded', clock.iso(), clock.iso(), 0),
                 (CID, '許可された私的な事実', allowed, 'current', clock.iso(), clock.iso(), 1)],
            )

        assert run_life_activity(pipeline, 'self_reflection', clock.day(NOW), -1, clock.day_start(NOW))
        assert request_context(pipeline, 'SelfReflection')['recent_impressions'] == [
            {'time': clock.stamp(allowed_at), 'summary': '許可された事実', 'impression': '許可された印象'},
            {'time': clock.stamp(public_at), 'summary': '普通の会話', 'impression': '普通の印象'},
        ]


@pytest.mark.parametrize(('prompt', 'phrases'), [
    ('daily_life', ('recent_daily_life', 'ひと息つく場面ばかりに寄せず', '答えが出ない',
                    'private_facts_policy', '罪悪感', '共有の過去', '秘められた過去', '同行と食い違う')),
    ('self_reflection', ('recent_monologues', 'recent_reflections', 'recent_impressions',
                         '結論が出ないままでもよい', 'その日の実感が穏やかなら',
                         'そこに書かれていない出来事・事実・共有の過去を足さない',
                         '【作らないもの】', 'private_facts_policy', 'allow_mention=false', '罪悪感', '秘められた過去')),
    ('note_monologue', ('recent_monologues', 'daily_life', 'self_reflection', '素直なぼやき', '言いっぱなしの余韻',
                        'private_facts_policy', '共有の過去や約束の実行を作りません', '未開示の過去を漏らさず')),
    ('episodizer', ('心が動いた時だけ', '少し迷った、引っかかった、うまく言葉にできなかった、意外だった',
                    '挨拶・事務連絡だけの時', '時は null', '会話にない出来事を作ったりせず',
                    '未開示の秘密や触れてはいけない private な事情の細部は含めない')),
])
def test_dl3_prompt_instructions_preserve_safeguards(prompt, phrases):
    instructions = read_prompt(prompt)
    for phrase in phrases:
        assert phrase in instructions
