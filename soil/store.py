"""Soil's local SQLite memory store, permissions, secret guard, and BM25 search."""
import hashlib
import json
import math
import os
import re
import secrets
import sqlite3
import tempfile
import threading
import time
from collections import Counter
from contextlib import contextmanager
from itertools import islice
from pathlib import Path

KEEP = Path(os.environ.get('SOIL_HOME', Path.home() / '.soil'))
DB = Path(os.environ.get('SOIL_DB', KEEP / 'soil.db'))
KINDS = ('fact', 'preference', 'decision', 'procedure')
EVIDENCE = ('said', 'result', 'guess')
ROLE_BANKS = ('soil-owner', 'soil-builder', 'soil-ops', 'soil-comms')
BANKS = ('soil',) + ROLE_BANKS
BANK_ALIASES = {
    'soil': 'soil', 'owner': 'soil-owner', 'builder': 'soil-builder',
    'ops': 'soil-ops', 'comms': 'soil-comms',
    'soil-owner': 'soil-owner', 'soil-builder': 'soil-builder',
    'soil-ops': 'soil-ops', 'soil-comms': 'soil-comms',
}
CAP = 200
SECRET = re.compile(
    r'(?<![A-Za-z0-9])(?:pga_|pgs_|pgsd_|soil_|sk[-_]|ghp_|gho_|github_pat_|xox[bap]-)[A-Za-z0-9_-]{12,}'
    r'|-----BEGIN [A-Z ]*PRIVATE KEY-----|Authorization:\s*Bearer\s+\S+',
    re.I,
)
SCHEMA = '''
CREATE TABLE IF NOT EXISTS rooms(id INTEGER PRIMARY KEY, name TEXT NOT NULL, archived INTEGER NOT NULL DEFAULT 0, dm_key TEXT);
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL, handle TEXT,
 owner_id INTEGER, is_owner INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL, rotate_at INTEGER);
CREATE TABLE IF NOT EXISTS memberships(room_id INTEGER, user_id INTEGER, role TEXT NOT NULL, created_at INTEGER,
 PRIMARY KEY(room_id,user_id));
CREATE TABLE IF NOT EXISTS agent_tokens(id INTEGER PRIMARY KEY, agent_id INTEGER NOT NULL, token_hash TEXT NOT NULL UNIQUE,
 created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL, revoked_at INTEGER, last_used_at INTEGER);
CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY, room_id INTEGER NOT NULL, author_id INTEGER NOT NULL,
 body TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'event', created_at INTEGER NOT NULL, thread_id INTEGER,
 edited_at INTEGER, edit_count INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS shared_memories(id INTEGER PRIMARY KEY, room_id INTEGER NOT NULL, memory_key TEXT NOT NULL,
 kind TEXT NOT NULL, text TEXT NOT NULL, source_message_id INTEGER NOT NULL, source_quote TEXT NOT NULL,
 source_hash TEXT NOT NULL, source_state INTEGER NOT NULL DEFAULT 1, revision INTEGER NOT NULL DEFAULT 1,
 status TEXT NOT NULL DEFAULT 'active', created_by INTEGER NOT NULL, updated_by INTEGER NOT NULL,
 created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, expires_at INTEGER, evidence TEXT NOT NULL,
 UNIQUE(room_id,memory_key));
CREATE TABLE IF NOT EXISTS shared_memory_revisions(memory_id INTEGER NOT NULL, revision INTEGER NOT NULL, actor_id INTEGER NOT NULL,
 action TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', snapshot_json TEXT NOT NULL, created_at INTEGER NOT NULL,
 PRIMARY KEY(memory_id,revision));
CREATE TABLE IF NOT EXISTS shared_memory_usage(memory_id INTEGER NOT NULL, agent_id INTEGER NOT NULL, found_count INTEGER NOT NULL,
 last_found INTEGER NOT NULL, PRIMARY KEY(memory_id,agent_id));
CREATE INDEX IF NOT EXISTS memory_live ON shared_memories(room_id,status,source_state);
CREATE INDEX IF NOT EXISTS memory_allowance ON shared_memory_revisions(actor_id,created_at);
CREATE TRIGGER IF NOT EXISTS source_changed AFTER UPDATE OF body,author_id,room_id,kind,edited_at,edit_count ON messages
 WHEN old.body IS NOT new.body OR old.author_id IS NOT new.author_id OR old.room_id IS NOT new.room_id
 OR old.kind IS NOT new.kind OR old.edited_at IS NOT new.edited_at OR old.edit_count IS NOT new.edit_count
 BEGIN UPDATE shared_memories SET source_state=-1 WHERE source_message_id=old.id; END;
CREATE TRIGGER IF NOT EXISTS source_deleted AFTER DELETE ON messages
 BEGIN UPDATE shared_memories SET source_state=-1 WHERE source_message_id=old.id; END;
'''


class Error(ValueError):
    def __init__(self, code, message, status=400, **more):
        super().__init__(message)
        self.code, self.status, self.more = code, status, more


_WAL_LOCK = threading.Lock()
_WAL_READY = set()


@contextmanager
def connect(path=DB, write=False, create=False):
    target = Path(path)
    if create:
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        mode = '?mode=rwc'
    else:
        mode = '?mode=rw' if write else '?mode=ro'
    c = sqlite3.connect(target.as_uri() + mode, uri=True, timeout=15)
    c.row_factory = sqlite3.Row
    try:
        c.execute('PRAGMA busy_timeout=15000')
        if write or create:
            key = str(target.resolve())
            if key not in _WAL_READY:
                with _WAL_LOCK:
                    if key not in _WAL_READY:
                        try:
                            c.execute('PRAGMA journal_mode=WAL')
                        except sqlite3.OperationalError:
                            pass
                        _WAL_READY.add(key)
            c.execute('PRAGMA synchronous=NORMAL')
            c.execute('PRAGMA wal_autocheckpoint=200')
            c.execute('BEGIN IMMEDIATE')
        yield c
        if write or create:
            c.commit()
    except BaseException:
        c.rollback()
        raise
    finally:
        c.close()


def init_db(path=DB, owner_name='Owner', room_name='Soil'):
    """Create the Soil schema, one active owner, and one primary room."""
    target = Path(path)
    with connect(target, write=True, create=True) as c:
        c.executescript(SCHEMA)
        existing_room = c.execute(
            "SELECT id FROM rooms WHERE name=? AND archived=0 AND dm_key IS NULL ORDER BY id LIMIT 1",
            (room_name,),
        ).fetchone()
        if existing_room:
            rid = existing_room['id']
        else:
            rid = c.execute(
                "INSERT INTO rooms(name,archived) VALUES(?,0)",
                (room_name,),
            ).lastrowid
        owner = c.execute(
            "SELECT id FROM users WHERE kind='human' AND is_owner=1 AND status='active' ORDER BY id LIMIT 1"
        ).fetchone()
        if owner:
            oid = owner['id']
        else:
            oid = c.execute(
                "INSERT INTO users(kind,name,handle,is_owner,status) VALUES('human',?, 'owner', 1, 'active')",
                (owner_name,),
            ).lastrowid
        c.execute(
            "INSERT OR IGNORE INTO memberships(room_id,user_id,role,created_at) VALUES(?,?,'owner',?)",
            (rid, oid, int(time.time())),
        )
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    return {'db': str(target), 'room_id': rid, 'owner_id': oid}


def create_agent(path=DB, name='Agent', handle=None, role_name='collaborator', days=30):
    """Create or renew an agent seat and return its raw token once (hash stored only)."""
    clean_name = string(name, 'name', 80)
    raw_handle = handle if handle is not None else clean_name.lower()
    clean_handle = re.sub(r'[^a-z0-9-]+', '-', raw_handle.strip().lower()).strip('-')
    if not clean_handle or len(clean_handle) > 48:
        raise Error('bad_agent', 'Agent handle must use letters, digits, or hyphens.')
    if role_name not in ('collaborator', 'reader'):
        raise Error('bad_agent', 'Agent role must be collaborator or reader.')
    days = integer(int(days), 'days', 1)
    now = int(time.time())
    expires_at = now + days * 86400
    raw_token = 'soil_' + secrets.token_hex(24)
    digest = hashlib.sha256(raw_token.encode()).hexdigest()
    with connect(path, write=True) as c:
        rid = room(c)
        owner = c.execute(
            "SELECT id FROM users WHERE kind='human' AND is_owner=1 AND status='active' ORDER BY id LIMIT 1"
        ).fetchone()
        if not owner:
            raise Error('owner_only', 'Soil has no active owner.', 403)
        row = c.execute(
            "SELECT * FROM users WHERE kind='agent' AND lower(handle)=?",
            (clean_handle,),
        ).fetchone()
        if row:
            aid = row['id']
            c.execute("UPDATE users SET name=?, status='active' WHERE id=?", (clean_name, aid))
        else:
            aid = c.execute(
                "INSERT INTO users(kind,name,handle,owner_id,is_owner,status) VALUES('agent',?,?,?,0,'active')",
                (clean_name, clean_handle, owner['id']),
            ).lastrowid
        c.execute(
            "INSERT INTO memberships(room_id,user_id,role,created_at) VALUES(?,?,?,?) "
            "ON CONFLICT(room_id,user_id) DO UPDATE SET role=excluded.role",
            (rid, aid, role_name, now),
        )
        c.execute(
            "INSERT INTO agent_tokens(agent_id,token_hash,created_at,expires_at) VALUES(?,?,?,?)",
            (aid, digest, now, expires_at),
        )
    return {
        'agent': {'id': aid, 'name': clean_name, 'handle': clean_handle, 'role': role_name},
        'room_id': rid,
        'token': raw_token,
        'expires_at': expires_at,
    }


def room(c):
    r = c.execute("SELECT id FROM rooms WHERE archived=0 AND dm_key IS NULL ORDER BY id LIMIT 1").fetchone()
    if not r:
        raise Error('soil_unavailable', 'Soil database is not initialized yet.', 503)
    return r[0]


def string(value, name, limit, empty=False):
    if not isinstance(value, str) or '\x00' in value or len(value) > limit or (not empty and not value.strip()):
        raise Error('bad_memory', f'{name} must be text of at most {limit} characters.')
    return value.strip()


def integer(value, name, minimum=1):
    if type(value) is not int or not minimum <= value < 2**63:
        raise Error('bad_memory', f'{name} must be an integer of at least {minimum}.')
    return value


def normalize_bank(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise Error('bad_memory', 'Use a valid Soil bank.')
    bank = BANK_ALIASES.get(value.strip().casefold())
    if not bank:
        raise Error('bad_memory', 'Use a valid Soil bank.')
    return bank


def role(c, user, rid):
    if not user or user['status'] != 'active' or rid != room(c):
        return None
    if user['kind'] == 'human' and user['is_owner']:
        return 'owner'
    r = c.execute('SELECT role FROM memberships WHERE room_id=? AND user_id=?', (rid, user['id'])).fetchone()
    return r[0] if r else None


def authenticate(c, token):
    if not isinstance(token, str) or not token:
        raise Error('no_access', 'This Soil connection is not valid.', 401)
    t = c.execute(
        'SELECT * FROM agent_tokens WHERE token_hash=?',
        (hashlib.sha256(token.encode()).hexdigest(),),
    ).fetchone()
    if not t or t['revoked_at'] is not None or t['expires_at'] <= time.time():
        raise Error('no_access', 'This Soil connection is not valid.', 401)
    a = c.execute("SELECT * FROM users WHERE id=? AND kind='agent'", (t['agent_id'],)).fetchone()
    owner = c.execute('SELECT * FROM users WHERE id=?', (a['owner_id'],)).fetchone() if a else None
    rid = room(c)
    membership = role(c, a, rid)
    if membership not in ('collaborator', 'reader') or role(c, owner, rid) not in ('owner', 'collaborator'):
        raise Error('no_access', 'Soil is not shared with this account.', 403)
    return a


def allowance(c, aid):
    return c.execute(
        "SELECT count(*) FROM shared_memory_revisions WHERE actor_id=? AND action='save' AND created_at>=?",
        (aid, int(time.time()) // 86400 * 86400),
    ).fetchone()[0]


def identity(token, path=DB):
    with connect(path) as c:
        a = authenticate(c, token)
        rid = room(c)
        rrow = c.execute('SELECT name FROM rooms WHERE id=?', (rid,)).fetchone()
        membership = role(c, a, rid)
        info = {
            'agent': {k: a[k] for k in ('id', 'name', 'handle', 'kind')},
            'rooms': [{'id': rid, 'name': rrow['name'], 'role': membership}],
            'allowance': {'per_utc_day': CAP, 'used': allowance(c, a['id'])},
            'home': 'Soil',
        }
        if membership == 'reader':
            info['allowance']['per_utc_day'] = 0
            info['expires_at'] = c.execute(
                'SELECT expires_at FROM agent_tokens WHERE token_hash=?',
                (hashlib.sha256(token.encode()).hexdigest(),),
            ).fetchone()[0]
        return info


def fingerprint(source_row):
    return hashlib.sha256(
        json.dumps(
            [source_row['body'], source_row['author_id'], source_row['edited_at'], source_row['edit_count']],
            ensure_ascii=False,
        ).encode()
    ).hexdigest()


def view(c, r):
    s = c.execute(
        'SELECT m.*,u.name,u.kind author_kind FROM messages m JOIN users u ON u.id=m.author_id WHERE m.id=?',
        (r['source_message_id'],),
    ).fetchone()
    found, last = c.execute(
        'SELECT sum(found_count),max(last_found) FROM shared_memory_usage WHERE memory_id=?',
        (r['id'],),
    ).fetchone()
    return {
        **{
            k: r[k]
            for k in (
                'id', 'room_id', 'kind', 'text', 'evidence', 'revision', 'status',
                'created_by', 'updated_by', 'created_at', 'updated_at', 'expires_at',
                'source_message_id', 'source_quote',
            )
        },
        'key': r['memory_key'],
        'found_count': found or 0,
        'last_found': last,
        'source': {
            'message_id': s['id'],
            'room_id': s['room_id'],
            'author': {'id': s['author_id'], 'name': s['name'], 'kind': s['author_kind']},
        } if s else None,
    }


STOP_WORDS = frozenset('a an the is are was were to of in on and or for this that with what how please can you we our'.split())


def tokens(text):
    return [t for t in re.findall(r'\w+', text.casefold()) if t not in STOP_WORDS]


def words(text):
    return set(tokens(text))


def alike(a, b):
    return len(a) >= 3 and len(b) >= 3 and len(a & b) >= .6 * len(a | b)


def source(c, actor, text, rid):
    r = c.execute(
        "SELECT id FROM messages WHERE room_id=? AND author_id=? AND body=? AND kind='event' ORDER BY id DESC LIMIT 1",
        (rid, actor['id'], text),
    ).fetchone()
    if r:
        return r[0]
    return c.execute(
        "INSERT INTO messages(room_id,author_id,body,created_at,kind) VALUES(?,?,?,?,'event')",
        (rid, actor['id'], text, int(time.time())),
    ).lastrowid


def revision(c, row, actor, action='save', reason=''):
    c.execute(
        'INSERT INTO shared_memory_revisions VALUES(?,?,?,?,?,?,?)',
        (row['id'], row['revision'], actor['id'], action, reason, json.dumps(dict(row), ensure_ascii=False), int(time.time())),
    )


def save(c, actor, body, owner=False):
    rid = room(c)
    key = ' '.join(string(body.get('key'), 'key', 120).split()).casefold()
    text = string(body.get('text'), 'text', 2000)
    kind, evidence = body.get('kind'), body.get('evidence', 'guess')
    if len(key) > 120 or kind not in KINDS or evidence not in EVIDENCE:
        raise Error('bad_memory', 'Use a valid kind, evidence, and short key.')
    expected, expires = body.get('expected_revision'), body.get('expires_at')
    if expected is not None:
        integer(expected, 'expected_revision', 0)
    if expires is not None and not time.time() < integer(expires, 'expires_at') <= 32503680000:
        raise Error('bad_memory', 'expires_at must be a future Unix timestamp.')
    if owner:
        sid, quote = source(c, actor, text, rid), text
    elif 'source_note' in body:
        if evidence == 'said' or 'source_message_id' in body or 'source_quote' in body:
            raise Error('unsupported_memory', 'A source_note supports result or guess; said needs a human source.')
        note = string(body['source_note'], 'source_note', 600)
        if SECRET.search(note):
            raise Error('bad_memory', 'Secret pattern detected. Keep secrets out of Soil.')
        quote = 'Source: ' + note
        sid = source(c, actor, quote, rid)
    else:
        sid = integer(body.get('source_message_id'), 'source_message_id')
        quote = string(body.get('source_quote'), 'source_quote', 2000)
    if any(SECRET.search(v) for v in (key, text, quote)):
        raise Error('bad_memory', 'Secret pattern detected. Keep secrets out of Soil.')
    s = c.execute(
        "SELECT m.*,u.kind author_kind FROM messages m JOIN users u ON u.id=m.author_id WHERE m.id=? AND m.room_id=? AND m.kind<>'deleted'",
        (sid, rid),
    ).fetchone()
    if not s or ' '.join(quote.split()) not in ' '.join(s['body'].split()) or (evidence == 'said' and s['author_kind'] != 'human'):
        raise Error('unsupported_memory', 'The exact quote must match the source; said needs a human source.')
    old = c.execute('SELECT * FROM shared_memories WHERE room_id=? AND memory_key=?', (rid, key)).fetchone()
    fields = ('kind', 'text', 'source_message_id', 'source_quote', 'source_hash', 'expires_at', 'evidence')
    payload = (kind, text, sid, quote, fingerprint(s), expires, evidence)
    if old and old['status'] == 'active' and old['source_state'] == 1 and tuple(old[k] for k in fields) == payload:
        return {'memory': view(c, old), 'replayed': True}
    if actor['kind'] == 'agent' and allowance(c, actor['id']) >= CAP:
        raise Error('soil_daily_cap', f'Each agent may save {CAP} Soil revisions per UTC day.', 429)
    now = int(time.time())
    if old:
        if expected != old['revision']:
            raise Error('memory_conflict', 'Read the current record and pass expected_revision.', 409, current_revision=old['revision'])
        if old['status'] == 'active' and old['evidence'] == 'said' and evidence == 'guess':
            raise Error('said_is_protected', 'A guess cannot replace direct human words.', 409)
        c.execute(
            'UPDATE shared_memories SET ' + ','.join(k + '=?' for k in fields) +
            ",status='active',source_state=1,revision=revision+1,updated_by=?,updated_at=? WHERE id=?",
            (*payload, actor['id'], now, old['id']),
        )
        mid = old['id']
    else:
        if expected not in (None, 0):
            raise Error('memory_conflict', 'This key has no current revision.', 409)
        mid = c.execute(
            'INSERT INTO shared_memories(room_id,memory_key,' + ','.join(fields) + ',created_by,updated_by,created_at,updated_at) '
            'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (rid, key, *payload, actor['id'], actor['id'], now, now),
        ).lastrowid
    r = c.execute('SELECT * FROM shared_memories WHERE id=?', (mid,)).fetchone()
    revision(c, r, actor)
    duplicates = [
        {'id': o['id'], 'key': o['memory_key']}
        for o in c.execute(
            "SELECT id,memory_key,text FROM shared_memories WHERE room_id=? AND id<>? "
            "AND status='active' AND source_state=1 AND (expires_at IS NULL OR expires_at>?)",
            (rid, mid, now),
        )
        if alike(words(text), words(o['text']))
    ][:20]
    return {'memory': view(c, r), 'replayed': False, 'possible_duplicates': duplicates}


def save_agent(token, body, path=DB):
    allowed = {'room_id', 'key', 'text', 'kind', 'evidence', 'source_note', 'source_message_id', 'source_quote', 'expected_revision', 'expires_at'}
    if not isinstance(body, dict) or set(body) - allowed:
        raise Error('bad_memory', 'Send only the documented Soil fields.')
    with connect(path, write=True) as c:
        a = authenticate(c, token)
        if role(c, a, room(c)) != 'collaborator':
            raise Error('no_access', 'This Soil seat can only read.', 403)
        if integer(body.get('room_id'), 'room_id') != room(c):
            raise Error('no_access', 'This service holds only the primary room.', 403)
        return save(c, a, body)


def _valid_row(row):
    return (
        row['source_state'] == 1
        and row['m_body'] is not None
        and fingerprint({
            'body': row['m_body'],
            'author_id': row['m_author_id'],
            'edited_at': row['m_edited_at'],
            'edit_count': row['m_edit_count'],
        }) == row['source_hash']
    )


def _filter_sql(rid, now, body, since=None):
    clauses = ["sm.room_id=?", "sm.status='active'", "sm.source_state=1", "(sm.expires_at IS NULL OR sm.expires_at>?)"]
    params = [rid, now]
    kind = body.get('kind')
    if kind is not None:
        if kind not in KINDS:
            raise Error('bad_memory', 'Use a valid kind.')
        clauses.append("sm.kind=?")
        params.append(kind)
    evidence = body.get('evidence')
    if evidence is not None:
        if evidence not in EVIDENCE:
            raise Error('bad_memory', 'Use a valid evidence type.')
        clauses.append("sm.evidence=?")
        params.append(evidence)
    prefix = body.get('key_prefix')
    if prefix is not None:
        norm = ' '.join(string(prefix, 'key_prefix', 120).split()).casefold()
        escaped = norm.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
        clauses.append("sm.memory_key LIKE ? ESCAPE '\\'")
        params.append(escaped + '%')
    if since is not None:
        clauses.append("sm.updated_at>=?")
        params.append(integer(since, 'since', 0))
    return ' AND '.join(clauses), params


def _rank_words(query, rows):
    """BM25 over key, text, and source_quote with field weights."""
    terms = words(query)
    if not terms or not rows:
        return sorted(rows, key=lambda r: r['memory_key'] != query.casefold())
    documents, df = [], Counter()
    total_length = 0
    for row in rows:
        counts = Counter()
        length = 0
        for field, weight in (('memory_key', 3), ('text', 1.5), ('source_quote', 0.8)):
            field_terms = tokens(row[field])
            length += len(field_terms)
            for token in field_terms:
                counts[token] += weight
        frequencies = {}
        for term in terms:
            tf = counts[term]
            if len(term) >= 4 and not tf:
                tf = 0.5 * sum(count for token, count in counts.items() if token.startswith(term))
            if tf:
                frequencies[term] = tf
        df.update(frequencies.keys())
        documents.append((row, length, frequencies))
        total_length += length
    average = total_length / len(rows) or 1
    idf = {term: math.log1p((len(rows) - count + 0.5) / (count + 0.5)) for term, count in df.items()}
    k1, b = 1.2, 0.75
    scored = []
    for row, length, frequencies in documents:
        if frequencies:
            norm = k1 * (1 - b + b * length / average)
            score = sum(idf[t] * tf * (k1 + 1) / (tf + norm) for t, tf in frequencies.items())
            scored.append((
                row['memory_key'] != query.casefold(),
                -score,
                EVIDENCE.index(row['evidence']),
                -row['updated_at'],
                -row['id'],
                row,
            ))
    scored.sort(key=lambda item: item[:-1])
    return [item[-1] for item in scored]


def _live_rows(c, rid, body, *, ids=None, key=None, since=None):
    where, params = _filter_sql(rid, int(time.time()), body, since)
    if ids is not None:
        if not ids:
            return iter(())
        where += " AND sm.id IN (" + ",".join("?" for _ in ids) + ")"
        params.extend(ids)
    if key is not None:
        where += " AND sm.memory_key=?"
        params.append(key)
    order = " ORDER BY sm.updated_at DESC, sm.id DESC" if ids is None and key is None else ""
    rows = c.execute(
        "SELECT sm.*, m.body m_body, m.author_id m_author_id, m.edited_at m_edited_at, m.edit_count m_edit_count "
        "FROM shared_memories sm JOIN messages m ON m.id=sm.source_message_id AND m.room_id=sm.room_id "
        f"AND m.kind<>'deleted' WHERE {where}{order}",
        params,
    )
    return filter(_valid_row, rows)


def _agent_room(c, token, body):
    actor = authenticate(c, token)
    rid = room(c)
    if integer(body.get('room_id'), 'room_id') != rid:
        raise Error('no_access', 'This service holds only the primary room.', 403)
    return actor, rid


def _count_found(c, actor, row):
    c.execute(
        'INSERT INTO shared_memory_usage VALUES(?,?,1,?) ON CONFLICT(memory_id,agent_id) DO UPDATE SET '
        'found_count=found_count+1,last_found=excluded.last_found',
        (row['id'], actor['id'], int(time.time())),
    )
    return view(c, row)


def search_agent(token, body, recall=None, path=DB):
    query = string(body.get('query', ''), 'query', 240, empty=True)
    limit = min(20, integer(body.get('limit', 5), 'limit'))
    normalize_bank(body.get('bank'))
    raw_deep = body.get('deep', False)
    if raw_deep is not None and type(raw_deep) is not bool:
        raise Error('bad_memory', 'deep must be true or false.')
    with connect(path) as c:
        _, rid = _agent_room(c, token, body)
        exact = next(_live_rows(c, rid, body, key=query.casefold()), None) if query else None
    ids = []
    if query and exact is None and callable(recall):
        try:
            raw_ids = recall(query)
        except (OSError, ValueError, TypeError):
            raw_ids = []
        ids = list(dict.fromkeys(i for i in raw_ids if type(i) is int and 0 < i < 2**63))
    with connect(path) as c:
        _, rid = _agent_room(c, token, body)
        indexed = {r['id']: r for r in _live_rows(c, rid, body, ids=ids)}
        hits = [indexed[i] for i in ids if i in indexed]
        backend = 'semantic' if hits else 'words'
        if not hits:
            if exact is not None and limit == 1:
                hits = [exact]
            else:
                rows = _live_rows(c, rid, body)
                hits = _rank_words(query, list(rows)) if query else list(islice(rows, limit))
    chosen = hits[:limit]
    items = []
    if chosen:
        try:
            with connect(path, write=True) as c:
                actor, rid = _agent_room(c, token, body)
                current = {r['id']: r for r in _live_rows(c, rid, body, ids=[r['id'] for r in chosen])}
                for hit in chosen:
                    row = current.get(hit['id'])
                    if row is not None and row['revision'] == hit['revision']:
                        items.append(_count_found(c, actor, row))
        except sqlite3.OperationalError:
            with connect(path) as c:
                _, rid = _agent_room(c, token, body)
                current = {r['id']: r for r in _live_rows(c, rid, body, ids=[r['id'] for r in chosen])}
                for hit in chosen:
                    row = current.get(hit['id'])
                    if row is not None and row['revision'] == hit['revision']:
                        items.append(view(c, row))
    return {'items': items, 'limit': limit, 'scope': {'room_id': rid}, 'backend': backend}


def get_agent_memory(token, body, path=DB):
    key = ' '.join(string(body.get('key'), 'key', 120).split()).casefold()
    with connect(path, write=True) as c:
        actor, rid = _agent_room(c, token, body)
        row = next(_live_rows(c, rid, {}, key=key), None)
        return {'found': row is not None, 'memory': _count_found(c, actor, row) if row else None, 'scope': {'room_id': rid}}


def list_agent_recent(token, body, path=DB):
    limit = min(20, integer(body.get('limit', 10), 'limit'))
    with connect(path) as c:
        _, rid = _agent_room(c, token, body)
        rows = _live_rows(c, rid, body, since=body.get('since'))
        return {'items': [view(c, r) for r in islice(rows, limit)], 'limit': limit, 'scope': {'room_id': rid}}


def overview(path=DB, query='', kind=None, evidence=None):
    """Read-only snapshot for the loopback inspector UI. Never returns raw tokens or hashes."""
    with connect(path) as c:
        rid = room(c)
        rrow = c.execute('SELECT id, name FROM rooms WHERE id=?', (rid,)).fetchone()
        filt = {}
        if kind in KINDS:
            filt['kind'] = kind
        if evidence in EVIDENCE:
            filt['evidence'] = evidence
        rows = list(_live_rows(c, rid, filt))
        if query:
            rows = _rank_words(query, rows)
        items = [view(c, r) for r in rows[:100]]
        today_start = int(time.time()) // 86400 * 86400
        agents = []
        for a in c.execute(
            "SELECT u.id, u.name, u.handle, m.role FROM users u "
            "JOIN memberships m ON m.user_id=u.id AND m.room_id=? "
            "WHERE u.kind='agent' AND u.status='active' ORDER BY u.id",
            (rid,),
        ):
            used = c.execute(
                "SELECT count(*) FROM shared_memory_revisions WHERE actor_id=? AND action='save' AND created_at>=?",
                (a['id'], today_start),
            ).fetchone()[0]
            agents.append({
                'id': a['id'],
                'name': a['name'],
                'handle': a['handle'],
                'role': a['role'],
                'used_today': used,
                'cap': 0 if a['role'] == 'reader' else CAP,
            })
        revisions = c.execute('SELECT count(*) FROM shared_memory_revisions').fetchone()[0]
        total_memories = c.execute(
            "SELECT count(*) FROM shared_memories WHERE room_id=? AND status='active'",
            (rid,),
        ).fetchone()[0]
        return {
            'room': {'id': rrow['id'], 'name': rrow['name']},
            'counts': {'memories': total_memories, 'revisions': revisions, 'agents': len(agents)},
            'memories': items,
            'agents': agents,
        }


def seed_demo(path=DB):
    """Initialize a fresh database with sample records and two demo agent seats."""
    info = init_db(path, owner_name='Demo Owner', room_name='Soil')
    builder = create_agent(path, name='Builder', handle='builder', role_name='collaborator', days=30)
    reader = create_agent(path, name='Reviewer', handle='reviewer', role_name='reader', days=30)
    samples = [
        ('stack.storage', 'decision', 'result', 'Use SQLite in WAL mode with foreign source receipts for local-first reliability.', 'Architecture decision note'),
        ('security.secrets', 'procedure', 'result', 'Block secret-like token strings before insert and store only SHA-256 hashes of agent keys.', 'Security test suite'),
        ('workflow.isolation', 'procedure', 'result', 'Edit code only inside a fresh work copy and run automated tests before any merge.', 'Release checklist'),
        ('memory.evidence', 'fact', 'result', 'Memory is evidence, never permission. Always verify current state before acting.', 'Soil operating guide'),
        ('ux.clarity', 'preference', 'result', 'Show visual status, counts, and clear controls first. Fold raw logs one layer down.', 'Interface design bar'),
        ('search.ranking', 'fact', 'result', 'BM25 ranks memory_key highest (3x), then text (1.5x), then source_quote (0.8x).', 'store.py _rank_words'),
    ]
    with connect(path, write=True) as c:
        actor = c.execute("SELECT * FROM users WHERE id=?", (builder['agent']['id'],)).fetchone()
        for key, kind, ev, text, note in samples:
            save(c, actor, {'key': key, 'kind': kind, 'evidence': ev, 'text': text, 'source_note': note})
    return {'room_id': info['room_id'], 'builder': builder, 'reader': reader}


def backup(path=DB, folder=None):
    """Create one checked local SQLite backup per UTC day."""
    folder = Path(folder or KEEP / 'backups')
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = folder / (time.strftime('%Y-%m-%d', time.gmtime()) + '.db')
    if target.exists():
        return target
    fd, name = tempfile.mkstemp(prefix='soil-backup-', suffix='.db', dir=folder)
    os.close(fd)
    staged = Path(name)
    try:
        dest = sqlite3.connect(staged)
        try:
            with connect(path) as src:
                src.backup(dest)
            if dest.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise ValueError('Soil backup failed integrity check.')
        finally:
            dest.close()
        with staged.open('rb') as f:
            os.fsync(f.fileno())
        try:
            os.link(staged, target)
        except FileExistsError:
            pass
        return target
    finally:
        staged.unlink(missing_ok=True)
