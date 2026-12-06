import json
import sqlite3

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from cbs import clock
from cbs.backup import SCHEMA_VERSION
from cbs.inner import BASELINE, InnerUpdate, update_inner
from cbs.store import Store
from cbs.web import create_app


FEELING = {'sentence': 'ゆっくりひと息つけた。', 'levels': BASELINE}
LINE = 'お茶を淹れたところ。ひと息。'


def insert_status(db, at, line, *, origin='llm', cid='fixture'):
    db.execute(
        'INSERT INTO inner_states (character_id,created_at,sentence,levels_json,trigger_ref,origin,status_line) '
        'VALUES (?,?,?,?,?,?,?)',
        (cid, at, FEELING['sentence'], json.dumps(BASELINE), 'event:fixture', origin, line),
    )


def test_status_line_migrates_existing_inner_states(tmp_path):
    path = tmp_path / 'legacy.sqlite3'
    with sqlite3.connect(path) as db:
        db.executescript(f"""
            PRAGMA user_version={SCHEMA_VERSION};
            CREATE TABLE inner_states (
                id INTEGER PRIMARY KEY, character_id TEXT NOT NULL, created_at TEXT NOT NULL,
                sentence TEXT NOT NULL, levels_json TEXT NOT NULL, trigger_ref TEXT NOT NULL,
                origin TEXT NOT NULL DEFAULT 'llm', current_expression TEXT, expression_at TEXT
            );
        """)
        db.execute(
            'INSERT INTO inner_states (character_id,created_at,sentence,levels_json,trigger_ref) VALUES (?,?,?,?,?)',
            ('fixture', clock.iso(), FEELING['sentence'], json.dumps(BASELINE), 'event:legacy'),
        )
    store = Store(path)
    with store.connect() as db:
        row = db.execute('SELECT sentence,status_line FROM inner_states').fetchone()
        assert row['sentence'] == FEELING['sentence']
        assert row['status_line'] is None
    assert store.current_status_line('fixture') is None


def test_inner_update_status_line_length():
    assert InnerUpdate(feeling=FEELING).status_line is None
    assert InnerUpdate(feeling=FEELING, status_line='  \n\t ').status_line is None
    assert InnerUpdate(feeling=FEELING, status_line='  ' + '雨' * 40).status_line == '雨' * 40
    with pytest.raises(ValidationError, match='status_line'):
        InnerUpdate(feeling=FEELING, status_line='雨' * 41)


def test_inner_update_writes_status_only_for_live_clean_output(pipeline):
    store, cid = pipeline.store, pipeline.config.character.id
    with clock.at('2026-12-02T12:00:00'):
        updates = [
            ('activity:1', '  お茶を淹れたところ。\n\tひと息。　', False),
            ('activity:2', '仕事中。Packetを確認。', False),
            ('activity:3', '片づけが終わったところ。', True),
        ]
        for ref, line, retroactive in updates:
            pipeline.client.inner_update_responses.append({'feeling': FEELING, 'status_line': line})
            before = len(pipeline.client.calls)
            update_inner(pipeline, ref, {'kind': 'activity'}, retroactive=retroactive)
            calls = pipeline.client.calls[before:]
            assert [call['schema']['title'] for call in calls] == ['InnerUpdate', 'Monologue', 'VoiceCheck']
            context = json.loads(calls[0]['messages'][0]['content'])
            assert context['current_status_line'] == (None if ref == 'activity:1' else 'お茶を淹れたところ。 ひと息。')
            assert 'status_line' not in (context['feeling'] or {})
        with store.connect() as db:
            rows = db.execute('SELECT origin,status_line FROM inner_states ORDER BY id').fetchall()
        assert [tuple(row) for row in rows] == [('llm', 'お茶を淹れたところ。 ひと息。'), ('llm', None), ('retroactive', None)]
        assert store.current_status_line(cid) == 'お茶を淹れたところ。 ひと息。'
        runs = store.list_inner_updates(cid)
        assert [run['status'] for run in runs] == ['completed'] * 3
        assert any('内部識別子' in warning for warning in runs[1]['trace']['warnings'])


def test_current_status_line_requires_latest_llm_value_in_same_living_day(store):
    with store.connect() as db:
        insert_status(db, '2026-12-02T20:00:00', LINE)
        insert_status(db, '2026-12-02T19:59:00', '以前のひとこと。')
        insert_status(db, '2026-12-02T23:00:00', '過去取り込み。', origin='retroactive')
        insert_status(db, '2026-12-02T23:00:00', '時間減衰。', origin='time')
        insert_status(db, '2026-12-02T23:01:00', None)
        insert_status(db, '2026-12-02T23:02:00', '')
        insert_status(db, '2026-12-02T23:03:00', '別のパートナー。', cid='other')
    with clock.at('2026-12-03T00:00:00'):
        assert store.current_status_line('fixture') == LINE
        assert store.current_status_line('fixture', max_hours=3) is None
    with clock.at('2026-12-03T03:59:59'):
        assert store.current_status_line('fixture') == LINE
    with clock.at('2026-12-03T04:00:00'):
        assert store.current_status_line('fixture', max_hours=12) is None
    with store.connect() as db:
        insert_status(db, '2026-12-03T07:00:00', LINE)
    with clock.at('2026-12-03T15:00:00'):
        assert store.current_status_line('fixture') == LINE
    with clock.at('2026-12-03T15:00:01'):
        assert store.current_status_line('fixture') is None


def test_note_api_keeps_status_line_and_summary_separate(pipeline, tmp_path):
    cid = pipeline.config.character.id
    pipeline.config.inner.status_line_hours = 1.5
    summary = 'テスト係は見本帳の整理に関心を寄せている。'
    with pipeline.store.connect() as db:
        insert_status(db, '2026-12-02T12:00:00', LINE, cid=cid)
        db.execute('INSERT INTO now_summaries (character_id,summary,local_day) VALUES (?,?,?) '
                   'ON CONFLICT(character_id) DO UPDATE SET summary=excluded.summary,local_day=excluded.local_day',
                   (cid, summary, '2026-12-02'))
    with TestClient(create_app(pipeline, settings_dir=tmp_path / 'settings')) as client:
        with clock.at('2026-12-02T13:30:00'):
            note = client.get('/api/note').json()
            assert (note['status_line'], note['now_summary']) == (LINE, summary)
        with clock.at('2026-12-02T13:31:00'):
            note = client.get('/api/note').json()
            assert (note['status_line'], note['now_summary']) == (None, summary)
