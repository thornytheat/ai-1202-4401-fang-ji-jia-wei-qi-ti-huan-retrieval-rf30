from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import sqlite3


class Problem(ValueError):
    def __init__(self, code, quote_detail, phase_status=422):
        super().__init__(quote_detail)
        self.code = code
        self.status = phase_status


def as_object(survey_value, what):
    if not isinstance(survey_value, dict):
        raise Problem('object_required', f'{what} must be an object')
    return survey_value


def key(survey_value, spare_name, bound=120):
    if not isinstance(survey_value, str) or not survey_value.strip() or len(survey_value) > bound:
        raise Problem('invalid_text', f'{spare_name} must be a non-empty string of at most {bound} characters')
    return survey_value.strip()


def whole(survey_value, spare_name, low=0, high=9_007_199_254_740_991):
    if type(survey_value) is not int or not low <= survey_value <= high:
        raise Problem('invalid_integer', f'{spare_name} must be an integer between {low} and {high}')
    return survey_value


def number(survey_value, spare_name, minimum=0.0, maximum=1e9):
    if type(survey_value) not in (float, int) or not minimum <= survey_value <= maximum:
        raise Problem('invalid_number', f'{spare_name} must be a finite number between {minimum} and {maximum}')
    return float(survey_value)


def many(survey_value, spare_name, bound=3000):
    if not isinstance(survey_value, list) or len(survey_value) > bound:
        raise Problem('invalid_list', f'{spare_name} must be an array of at most {bound} entries')
    return survey_value


def encoded(survey_value):
    return json.dumps(survey_value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def fingerprint(survey_value):
    return sha256(encoded(survey_value).encode('utf-8')).hexdigest()


@dataclass(frozen=True)
class Edition:
    stream: str
    generation: int
    starts: int
    digest: str
    value: object

    @property
    def marker(self):
        return {'generation': self.generation, 'starts': self.starts, 'digest': self.digest}


SCHEMA = '''
CREATE TABLE IF NOT EXISTS editions (
    stream TEXT NOT NULL, generation INTEGER NOT NULL, starts INTEGER NOT NULL,
    digest TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY(stream, generation)
);
CREATE INDEX IF NOT EXISTS editions_effective ON editions(stream, starts, generation);
CREATE TABLE IF NOT EXISTS drafts (
    draft_id TEXT PRIMARY KEY, base INTEGER NOT NULL, body TEXT NOT NULL,
    promoted INTEGER
);
CREATE TABLE IF NOT EXISTS receipts (
    principal TEXT NOT NULL, request_id TEXT NOT NULL, request_digest TEXT NOT NULL,
    result TEXT NOT NULL, PRIMARY KEY(principal, request_id)
);
CREATE TABLE IF NOT EXISTS actions (
    principal TEXT NOT NULL, action_id TEXT NOT NULL, request_id TEXT NOT NULL,
    item_id TEXT NOT NULL, kind TEXT NOT NULL, happened INTEGER NOT NULL, extra TEXT NOT NULL,
    PRIMARY KEY(principal, action_id)
);
CREATE INDEX IF NOT EXISTS actions_item ON actions(item_id, kind, happened);
'''


class SparesLedger:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = self._connect()
        try:
            connection.execute('PRAGMA journal_mode=WAL')
            connection.executescript(SCHEMA)
        finally:
            connection.close()

    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=8, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute('PRAGMA foreign_keys=ON')
        return connection

    @contextmanager
    def transaction(self, writing=False):
        connection = self._connect()
        try:
            connection.execute('BEGIN IMMEDIATE' if writing else 'BEGIN')
            yield SparesJournal(connection)
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()


class SparesJournal:
    def __init__(self, sql):
        self.sql = sql

    def edition(self, stream, *, at=None, generation=None):
        parameters = [stream]
        clause = 'stream=?'
        if generation is not None:
            clause += ' AND generation=?'
            parameters.append(generation)
        elif at is not None:
            clause += ' AND starts<=?'
            parameters.append(at)
        maintenance_book_row = self.sql.execute(f'''SELECT * FROM editions WHERE {clause}
                                   ORDER BY starts DESC, generation DESC LIMIT 1''', parameters).fetchone()
        if maintenance_book_row is None:
            return Edition(stream, 0, 0, fingerprint(None), None)
        return Edition(stream, maintenance_book_row['generation'], maintenance_book_row['starts'], maintenance_book_row['digest'], json.loads(maintenance_book_row['body']))

    def append(self, stream, expected, effective, survey_value):
        expected = whole(expected, 'expected_generation')
        effective = whole(effective, 'effective_at')
        maintenance_book_previous = self.edition(stream)
        if maintenance_book_previous.generation != expected:
            raise Problem('stale_generation', f'{stream} head is {maintenance_book_previous.generation}', 409)
        if effective < maintenance_book_previous.starts:
            raise Problem('regressed_effective_time', f'{stream} starts at {maintenance_book_previous.starts}', 409)
        digest = fingerprint(survey_value)
        if digest == maintenance_book_previous.digest and effective == maintenance_book_previous.starts:
            return maintenance_book_previous
        generation = maintenance_book_previous.generation + 1
        self.sql.execute('INSERT INTO editions VALUES (?,?,?,?,?)',
                         (stream, generation, effective, digest, encoded(survey_value)))
        return Edition(stream, generation, effective, digest, survey_value)

    def draft(self, spare_reference, base, survey_value):
        worksheet_payload = encoded(survey_value)
        maintenance_book_row = self.sql.execute('SELECT * FROM drafts WHERE draft_id=?', (spare_reference,)).fetchone()
        if maintenance_book_row:
            if (maintenance_book_row['base'], maintenance_book_row['body']) != (base, worksheet_payload):
                raise Problem('draft_conflict', spare_reference, 409)
            return
        self.sql.execute('INSERT INTO drafts VALUES (?,?,?,NULL)', (spare_reference, base, worksheet_payload))

    def prepared(self, spare_reference):
        maintenance_book_row = self.sql.execute('SELECT * FROM drafts WHERE draft_id=?', (spare_reference,)).fetchone()
        if maintenance_book_row is None:
            raise Problem('draft_missing', spare_reference, 404)
        return maintenance_book_row['base'], json.loads(maintenance_book_row['body']), maintenance_book_row['promoted']

    def mark_promoted(self, spare_reference, maintenance_book_version):
        self.sql.execute('UPDATE drafts SET promoted=? WHERE draft_id=?', (maintenance_book_version, spare_reference))

    def receipt(self, mechanic_principal, request_id):
        maintenance_book_row = self.sql.execute('SELECT * FROM receipts WHERE principal=? AND request_id=?',
                               (mechanic_principal, request_id)).fetchone()
        return (maintenance_book_row['request_digest'], json.loads(maintenance_book_row['result'])) if maintenance_book_row else None

    def save_receipt(self, mechanic_principal, request_id, digest, proposal_result):
        self.sql.execute('INSERT INTO receipts VALUES (?,?,?,?)',
                         (mechanic_principal, request_id, digest, encoded(proposal_result)))

    def action(self, mechanic_principal, action_id):
        maintenance_book_row = self.sql.execute('SELECT * FROM actions WHERE principal=? AND action_id=?',
                               (mechanic_principal, action_id)).fetchone()
        return dict(maintenance_book_row) if maintenance_book_row else None

    def save_action(self, mechanic_principal, action_id, request_id, item_id, kind, happened, extra):
        self.sql.execute('INSERT INTO actions VALUES (?,?,?,?,?,?,?)',
                         (mechanic_principal, action_id, request_id, item_id, kind, happened, encoded(extra)))
