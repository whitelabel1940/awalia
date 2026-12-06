"""Conversation-owned present state and the publication guard for autonomy."""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from threading import Lock
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from cbs import clock


SCHEMA = """
CREATE TABLE IF NOT EXISTS situations (
 id INTEGER PRIMARY KEY AUTOINCREMENT, character_id TEXT NOT NULL, created_at TEXT NOT NULL,
 turn_id INTEGER, op TEXT NOT NULL, co_presence TEXT NOT NULL, frame TEXT, partner_state TEXT,
 user_state TEXT, ends TEXT NOT NULL, until_date TEXT, private INTEGER NOT NULL DEFAULT 0,
 frame_confirmed_at TEXT, co_presence_confirmed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_situations_char_id ON situations(character_id, id DESC);
"""

NORMAL_TURN = """t.status='completed' AND t.kind='conversation' AND trim(t.user_text) <> ''
 AND t.session_id NOT IN (SELECT session_id FROM import_items WHERE session_id IS NOT NULL)"""


class SituationUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid')

    op: Literal['set', 'clear']
    co_presence: Literal['together', 'apart', 'unknown'] = Field(default_factory=lambda: 'unknown')
    frame: str | None = None
    partner_state: str | None = None
    user_state: str | None = None
    ends: Literal['today', 'date', 'unknown'] = Field(default_factory=lambda: 'today')
    until_date: str | None = None
    private: bool = Field(default_factory=bool)
    confirmed_frame: bool = Field(default_factory=bool)
    confirmed_co_presence: bool = Field(default_factory=bool)

    @field_validator('until_date', mode='before')
    @classmethod
    def date_text(cls, value):
        return value if isinstance(value, str) else None


def _latest(db, cid):
    return db.execute('SELECT * FROM situations WHERE character_id=? ORDER BY id DESC LIMIT 1', (cid,)).fetchone()


def _duration_end(anchor, seconds):
    return clock.parse(datetime.fromtimestamp(anchor.timestamp() + seconds, timezone.utc))


def _expiry(row, config):
    if row['ends'] == 'date':
        day = date.fromisoformat(row['until_date']) + timedelta(days=1)
    elif row['ends'] == 'unknown':
        day = clock.local_date(row['frame_confirmed_at'] or row['created_at']) + timedelta(days=config.unknown_end_days)
    else:
        day = clock.local_date(row['co_presence_confirmed_at'] or row['created_at']) + timedelta(days=1)
    # Interpret 04:00 at its own local offset when a daylight-saving change intervenes.
    return clock.day_start(day).replace(tzinfo=None).astimezone()


def _resolve(row, config, current):
    if row is None or row['op'] == 'clear':
        return None
    today = clock.local_date(current)
    confirmed = clock.parse(row['co_presence_confirmed_at'] or row['created_at'])
    if row['ends'] == 'today' and clock.local_date(confirmed) != today:
        return None
    if current.timestamp() >= _expiry(row, config).timestamp():
        return None
    elapsed = current.timestamp() - confirmed.timestamp()
    stale = elapsed < 0 or (row['ends'] == 'today' and elapsed >= config.stale_hours * 3600)
    view = {key: row[key] for key in ('co_presence', 'frame', 'partner_state', 'user_state', 'ends', 'until_date', 'private')}
    view['private'] = bool(view['private'])
    view['freshness'] = 'stale' if stale else 'fresh'
    if stale:
        view['elapsed'] = f'{int(elapsed // 3600)}時間前' if elapsed >= 0 else '確認時刻が現在より後'
    if row['ends'] != 'today' and clock.local_date(row['created_at']) != today:
        view['partner_state'] = view['user_state'] = None
    return view


def clear_situation(db, cid, *, turn_id=None, at=None):
    return db.execute(
        "INSERT INTO situations(character_id,created_at,turn_id,op,co_presence,ends) VALUES (?,?,?,'clear','unknown','today')",
        (cid, at or clock.iso(), turn_id)).lastrowid


def save_situation(db, turn, update, config):
    cid, turn_id = turn['character_id'], turn['id']
    if not db.execute(f'SELECT 1 FROM turns t WHERE t.id=? AND {NORMAL_TURN}', (turn_id,)).fetchone():
        return None
    last_applied = db.execute('SELECT MAX(turn_id) FROM situations WHERE character_id=?', (cid,)).fetchone()[0]
    if last_applied is not None and turn_id <= last_applied:
        return None
    at = turn['assistant_at'] or turn['created_at']
    previous = _latest(db, cid)
    # A reply already delivered before a manual clear can still be in Extract.
    if (previous and previous['op'] == 'clear' and previous['turn_id'] is None
            and clock.parse(at) < clock.parse(previous['created_at'])):
        return None
    if update['op'] == 'clear':
        return clear_situation(db, cid, turn_id=turn_id, at=at)
    if _resolve(previous, config, clock.parse(at)) is None:
        previous = None
    frame = (update['frame'] or '').strip()[:80] or (previous['frame'] if previous else None)
    co_presence = update['co_presence']
    ends, until_date = update['ends'], None
    if ends == 'date':
        try:
            candidate = update['until_date'] or ''
            if date.fromisoformat(candidate).isoformat() == candidate and candidate != date.max.isoformat():
                until_date = candidate
        except ValueError:
            pass
        if until_date is None:
            ends = 'unknown'
    frame_at = previous['frame_confirmed_at'] if previous else None
    presence_at = (previous['co_presence_confirmed_at'] or previous['created_at']) if previous else at
    if frame and (not previous or frame != previous['frame'] or update['confirmed_frame']):
        frame_at = at
    elif previous and previous['ends'] == ends == 'unknown' and frame_at is None:
        # An undated situation can start before it has a named frame. Keep
        # that first row's expiry anchor across later changes to other fields.
        frame_at = previous['created_at']
    if not previous or co_presence != previous['co_presence'] or update['confirmed_co_presence']:
        presence_at = at
    private = update['private'] or bool(previous and previous['private'] and frame == previous['frame'])
    partner = (update['partner_state'] or '').strip()[:60] or None
    user = (update['user_state'] or '').strip()[:60] or None
    return db.execute(
        """INSERT INTO situations(character_id,created_at,turn_id,op,co_presence,frame,partner_state,user_state,
                                  ends,until_date,private,frame_confirmed_at,co_presence_confirmed_at)
           VALUES (?,?,?,'set',?,?,?,?,?,?,?,?,?)""",
        (cid, at, turn_id, co_presence, frame, partner, user, ends, until_date, private, frame_at, presence_at)
    ).lastrowid


def public_situation(view):
    if view is None or view['private'] or view['freshness'] != 'fresh':
        return None
    return {key: view[key] for key in ('co_presence', 'frame', 'partner_state')}


def situation_replaced_after(db, cid, at):
    return db.execute(
        """WITH history AS (
               SELECT created_at,op,co_presence,frame,
                      LAG(co_presence) OVER age AS previous_presence, LAG(frame) OVER age AS previous_frame
               FROM situations WHERE character_id=? WINDOW age AS (ORDER BY id)
           )
           SELECT 1 FROM history WHERE julianday(created_at)>julianday(?) AND
               (op='clear' OR co_presence IS NOT COALESCE(previous_presence,'unknown')
                 OR frame IS NOT previous_frame) LIMIT 1""",
        (cid, at)).fetchone() is not None


@dataclass(frozen=True)
class ActivityState:
    turn_id: int | None
    conversation_at: datetime | None
    generation: int
    situation_id: int | None
    conversation_active: bool
    together: bool

    def blocks(self, kind):
        return self.conversation_active or (self.together and kind != 'self_reflection')

    def permits(self, current, kind):
        return (not current.blocks(kind) and self.generation == current.generation
                and self.turn_id == current.turn_id
                and (kind == 'self_reflection' or self.situation_id == current.situation_id))


class SituationStore:
    def _initialize_situation_guard(self):
        self._situation_lock = Lock()
        self._conversation_flights = {}
        self._conversation_generations = {}

    @contextmanager
    def conversation_in_flight(self, cid):
        with self._situation_lock:
            self._conversation_flights[cid] = self._conversation_flights.get(cid, 0) + 1
            # The revision also catches a turn that started and failed entirely
            # while an activity was generating, without moving the active clock.
            self._conversation_generations[cid] = self._conversation_generations.get(cid, 0) + 1
        try:
            yield
        finally:
            with self._situation_lock:
                self._conversation_flights[cid] -= 1

    @contextmanager
    def autonomy_transaction(self):
        # A foreground turn registers with the same lock before Vision. Hold it
        # through commit so registration cannot slip between validation and publication.
        with self._situation_lock, self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            yield db

    def activity_state(self, db, cid, config):
        """Read while holding autonomy_transaction (including the in-memory state)."""
        current = clock.now()
        row = db.execute(
            f"""SELECT t.id, COALESCE(t.assistant_at,t.created_at) AS at
                FROM turns t JOIN sessions s ON s.id=t.session_id WHERE s.character_id=? AND {NORMAL_TURN}
                ORDER BY julianday(at) DESC,t.id DESC LIMIT 1""", (cid,)).fetchone()
        at = clock.parse(row['at']) if row else None
        active = at is not None and 0 <= current.timestamp() - at.timestamp() < config.conversation_active_minutes * 60
        latest = _latest(db, cid)
        view = _resolve(latest, config, current)
        return ActivityState(row['id'] if row else None, at, self._conversation_generations.get(cid, 0),
                             latest['id'] if latest else None, active or bool(self._conversation_flights.get(cid)),
                             bool(view and view['co_presence'] == 'together' and view['freshness'] == 'fresh'))

    def current_situation(self, cid, config):
        with self.connect() as db:
            return _resolve(_latest(db, cid), config, clock.now())

    def inspect_situations(self, db, cid, config):
        rows = db.execute('SELECT * FROM situations WHERE character_id=? ORDER BY id DESC LIMIT 5', (cid,)).fetchall()
        current = _resolve(rows[0], config, clock.now()) if rows else None
        if current is not None:
            current.setdefault('elapsed', None)
        return {'current_situation': current, 'situations': [{**row, 'private': bool(row['private'])} for row in rows]}

    def private_situation_turns(self, cid):
        with self.connect() as db:
            return {r[0] for r in db.execute(
                'SELECT turn_id FROM situations WHERE character_id=? AND private=1 AND turn_id IS NOT NULL', (cid,))}

    def activity_permitted(self, snapshot, cid, config, kind):
        with self.autonomy_transaction() as db:
            return snapshot.permits(self.activity_state(db, cid, config), kind)

    def today_situations(self, cid):
        with self.connect() as db:
            rows = db.execute(
                "SELECT co_presence,frame,private,created_at FROM situations WHERE character_id=? AND op='set' "
                f"AND {clock.sql_day('created_at')}=? AND julianday(created_at)<=julianday(?) ORDER BY id DESC LIMIT 3",
                (cid, clock.today().isoformat(), clock.iso())).fetchall()
        return [{'co_presence': row['co_presence']} if row['private'] else
                {'frame': row['frame'], 'time': clock.parse(row['created_at']).strftime('%H:%M')} for row in rows]

    def last_together_end(self, db, cid, config):
        row = db.execute("SELECT * FROM situations WHERE character_id=? AND op='set' AND co_presence='together' "
                         'ORDER BY id DESC LIMIT 1', (cid,)).fetchone()
        if row is None:
            return None
        end = _expiry(row, config)
        if row['ends'] == 'today':
            confirmed = clock.parse(row['co_presence_confirmed_at'] or row['created_at'])
            end = min(end, _duration_end(confirmed, config.stale_hours * 3600), key=datetime.timestamp)
        successor = db.execute('SELECT created_at FROM situations WHERE character_id=? AND id>? ORDER BY id LIMIT 1',
                               (cid, row['id'])).fetchone()
        if successor:
            end = min(end, clock.parse(successor['created_at']), key=datetime.timestamp)
        return end if end.timestamp() <= clock.now().timestamp() else None
