"""补件单存储：库存余量、补件单、行占位、实领确认与事件。

所有写操作都在 ``SparesLedger.transaction(writing=True)`` 的
``BEGIN IMMEDIATE`` 事务内完成，并发签发由 SQLite 写锁串行化；
仲裁在同一事务内读取并改写占位，因此两张单并发争最后一批件时
不会出现超卖或重复占位。
"""

from itertools import count
import uuid

from ..storage import encoded, fingerprint

_SCHEMA_STATEMENTS = (
    '''CREATE TABLE IF NOT EXISTS stock_room (
    identifier TEXT PRIMARY KEY,
    on_hand INTEGER NOT NULL DEFAULT 0 CHECK(on_hand >= 0),
    qualified INTEGER NOT NULL DEFAULT 0,
    note TEXT NOT NULL DEFAULT '',
    updated_at INTEGER NOT NULL DEFAULT 0
)''',
    '''CREATE TABLE IF NOT EXISTS replenishment_orders (
    order_id TEXT PRIMARY KEY,
    principal TEXT NOT NULL,
    subject TEXT NOT NULL DEFAULT '',
    urgent INTEGER NOT NULL DEFAULT 0,
    priority INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    expires_at INTEGER,
    demand_identifier TEXT NOT NULL DEFAULT '',
    demand_quantity INTEGER NOT NULL,
    request_digest TEXT NOT NULL,
    issued_result TEXT NOT NULL,
    updated_at INTEGER NOT NULL
)''',
    '''CREATE TABLE IF NOT EXISTS replenishment_lines (
    line_id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id TEXT NOT NULL,
    line_no INTEGER NOT NULL,
    identifier TEXT NOT NULL,
    role TEXT NOT NULL,
    allocated_qty INTEGER NOT NULL DEFAULT 0 CHECK(allocated_qty >= 0),
    picked_qty INTEGER NOT NULL DEFAULT 0 CHECK(picked_qty >= 0),
    released_qty INTEGER NOT NULL DEFAULT 0 CHECK(released_qty >= 0),
    preempted_qty INTEGER NOT NULL DEFAULT 0 CHECK(preempted_qty >= 0),
    basis_code TEXT NOT NULL DEFAULT '',
    basis TEXT NOT NULL DEFAULT '',
    contributions TEXT NOT NULL DEFAULT '[]',
    UNIQUE(order_id, line_no)
)''',
    'CREATE INDEX IF NOT EXISTS rp_lines_order ON replenishment_lines(order_id)',
    'CREATE INDEX IF NOT EXISTS rp_lines_identifier ON replenishment_lines(identifier)',
    '''CREATE TABLE IF NOT EXISTS replenishment_confirmations (
    confirmation_id TEXT PRIMARY KEY,
    principal TEXT NOT NULL,
    order_id TEXT NOT NULL,
    digest TEXT NOT NULL,
    happened INTEGER NOT NULL,
    ack TEXT NOT NULL
)''',
    '''CREATE TABLE IF NOT EXISTS replenishment_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    happened INTEGER NOT NULL,
    detail TEXT NOT NULL
)''',
    'CREATE INDEX IF NOT EXISTS rp_events_order ON replenishment_events(order_id, event_id)',
)

_ORDER_SEQ = count(1)


def generate_order_id(now):
    return f'RP-{int(now)}-{next(_ORDER_SEQ):04d}-{uuid.uuid4().hex[:6]}'


def ensure_schema(sql):
    # 逐句 execute：executescript 会隐式提交当前事务，破坏 BEGIN IMMEDIATE
    # 对并发签发的串行化保证；CREATE TABLE IF NOT EXISTS 在事务内同样安全。
    for statement in _SCHEMA_STATEMENTS:
        sql.execute(statement)


class ReplenishmentStore:
    # ---- 库存 ---------------------------------------------------------
    def upsert_stock(self, sql, rows, now):
        for row in rows:
            identifier = row['identifier']
            on_hand = int(row['on_hand'])
            qualified = 1 if row.get('qualified', False) else 0
            note = row.get('note', '') or ''
            sql.execute('''INSERT INTO stock_room(identifier, on_hand, qualified, note, updated_at)
                           VALUES(?,?,?,?,?)
                           ON CONFLICT(identifier) DO UPDATE SET
                               on_hand=excluded.on_hand, qualified=excluded.qualified,
                               note=excluded.note, updated_at=excluded.updated_at''',
                        (identifier, on_hand, qualified, note, now))

    def stock_map(self, sql, identifiers=None):
        if identifiers:
            marks = ','.join('?' for _ in identifiers)
            rows = sql.execute(f'SELECT * FROM stock_room WHERE identifier IN ({marks})',
                               tuple(identifiers)).fetchall()
        else:
            rows = sql.execute('SELECT * FROM stock_room').fetchall()
        return {row['identifier']: dict(row) for row in rows}

    def deduct_stock(self, sql, identifier, quantity, now):
        row = sql.execute('SELECT on_hand FROM stock_room WHERE identifier=?', (identifier,)).fetchone()
        if row is None:
            # 占位必然来自已有余量的料号；防御性补登，避免确认实领时丢账。
            sql.execute("""INSERT INTO stock_room(identifier, on_hand, qualified, note, updated_at)
                           VALUES(?,?,1,'实领补登',?)""", (identifier, 0, now))
            row = sql.execute('SELECT on_hand FROM stock_room WHERE identifier=?', (identifier,)).fetchone()
        if row['on_hand'] < quantity:
            from ..storage import Problem
            raise Problem('stock_exhausted', f'{identifier} 账面库存不足，无法确认实领 {quantity}', 409)
        sql.execute('UPDATE stock_room SET on_hand=on_hand-?, updated_at=? WHERE identifier=?',
                    (quantity, now, identifier))

    def held_map(self, sql, identifiers=None):
        """每个料号当前未领占位合计 = 已分配 - 已实领 - 已退回 - 被仲裁腾挪。"""
        clauses = []
        params = []
        if identifiers:
            marks = ','.join('?' for _ in identifiers)
            clauses.append(f'l.identifier IN ({marks})')
            params.extend(identifiers)
        where = ('WHERE ' + ' AND '.join(clauses)) if clauses else ''
        rows = sql.execute(f'''SELECT l.identifier AS identifier,
                                      COALESCE(SUM(l.allocated_qty - l.picked_qty
                                                   - l.released_qty - l.preempted_qty), 0) AS held
                               FROM replenishment_lines l {where}
                               GROUP BY l.identifier''', tuple(params)).fetchall()
        return {row['identifier']: int(row['held']) for row in rows}

    def balance_view(self, sql, identifiers=None):
        stock = self.stock_map(sql, identifiers)
        held = self.held_map(sql, identifiers)
        ids = set(stock) | set(held)
        if identifiers:
            ids |= set(identifiers)
        view = {}
        for identifier in sorted(ids):
            on_hand = int(stock.get(identifier, {}).get('on_hand', 0))
            reserved = int(held.get(identifier, 0))
            available = on_hand - reserved
            view[identifier] = {
                'identifier': identifier,
                'on_hand': on_hand,
                # 常用别名：账面库存（实领确认时立即扣减）。
                'stock': on_hand,
                'balance': on_hand,
                'quantity_on_hand': on_hand,
                'reserved': reserved,
                'held': reserved,
                # 可发余量 = 账面库存 − 未领占位；新单按此数可领。
                'available': available,
                'available_balance': available,
                'claimable': available,
                'qualified': bool(stock.get(identifier, {}).get('qualified', False)),
                'note': stock.get(identifier, {}).get('note', ''),
            }
        return view

    # ---- 补件单 -------------------------------------------------------
    def insert_order(self, sql, order):
        sql.execute('''INSERT INTO replenishment_orders
                        (order_id, principal, subject, urgent, priority, status, created_at,
                         expires_at, demand_identifier, demand_quantity, request_digest,
                         issued_result, updated_at)
                        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                     (order['order_id'], order['principal'], order['subject'],
                      1 if order['urgent'] else 0, order['priority'], order['status'],
                      order['created_at'], order['expires_at'], order['demand_identifier'] or '',
                      order['demand_quantity'], order['request_digest'], order['issued_result'],
                      order['updated_at']))

    def get_order_row(self, sql, order_id):
        return sql.execute('SELECT * FROM replenishment_orders WHERE order_id=?', (order_id,)).fetchone()

    def list_order_rows(self, sql, principal=None, status=None, limit=100):
        clauses, params = [], []
        if principal is not None:
            clauses.append('principal=?')
            params.append(principal)
        if status is not None:
            clauses.append('status=?')
            params.append(status)
        where = ('WHERE ' + ' AND '.join(clauses)) if clauses else ''
        rows = sql.execute(f'SELECT * FROM replenishment_orders {where} ORDER BY created_at DESC, order_id DESC LIMIT ?',
                           (*params, int(limit))).fetchall()
        return [dict(row) for row in rows]

    def insert_line(self, sql, line):
        cursor = sql.execute('''INSERT INTO replenishment_lines
                                (order_id, line_no, identifier, role, allocated_qty, picked_qty,
                                 released_qty, preempted_qty, basis_code, basis, contributions)
                                VALUES(?,?,?,?,?,0,0,0,?,?,?)''',
                             (line['order_id'], line['line_no'], line['identifier'], line['role'],
                              line['allocated_qty'], line['basis_code'], line['basis'],
                              encoded(line['contributions'])))
        return cursor.lastrowid

    def get_lines(self, sql, order_id):
        rows = sql.execute('SELECT * FROM replenishment_lines WHERE order_id=? ORDER BY line_no',
                           (order_id,)).fetchall()
        return [dict(row) for row in rows]

    def get_line(self, sql, order_id, line_no=None, identifier=None):
        if line_no is not None:
            row = sql.execute('SELECT * FROM replenishment_lines WHERE order_id=? AND line_no=?',
                              (order_id, line_no)).fetchone()
            if row:
                return dict(row)
        if identifier is not None:
            rows = sql.execute('SELECT * FROM replenishment_lines WHERE order_id=? AND identifier=?',
                               (order_id, identifier)).fetchall()
            if len(rows) == 1:
                return dict(rows[0])
            if len(rows) > 1:
                from ..storage import Problem
                raise Problem('ambiguous_line', f'{order_id} 中料号 {identifier} 存在多行，请用 line_no 指定', 409)
        return None

    def add_line_allocation(self, sql, line_id, quantity):
        sql.execute('UPDATE replenishment_lines SET allocated_qty=allocated_qty+? WHERE line_id=?',
                    (quantity, line_id))

    def append_contribution(self, sql, line_id, contributions):
        row = sql.execute('SELECT contributions FROM replenishment_lines WHERE line_id=?', (line_id,)).fetchone()
        existing = json_loads(row['contributions'])
        existing.extend(contributions)
        sql.execute('UPDATE replenishment_lines SET contributions=? WHERE line_id=?',
                    (encoded(existing), line_id))

    def set_line_basis(self, sql, line_id, basis_code, basis):
        sql.execute('UPDATE replenishment_lines SET basis_code=?, basis=? WHERE line_id=?',
                    (basis_code, basis, line_id))

    def confirm_line_pickup(self, sql, line_id, quantity):
        sql.execute('UPDATE replenishment_lines SET picked_qty=picked_qty+? WHERE line_id=?',
                    (quantity, line_id))

    def release_line(self, sql, line_id, quantity):
        sql.execute('UPDATE replenishment_lines SET released_qty=released_qty+? WHERE line_id=?',
                    (quantity, line_id))

    def preempt_line(self, sql, line_id, quantity):
        sql.execute('UPDATE replenishment_lines SET preempted_qty=preempted_qty+? WHERE line_id=?',
                    (quantity, line_id))

    def update_order_status(self, sql, order_id, status, now, issued_result=None):
        if issued_result is None:
            sql.execute('UPDATE replenishment_orders SET status=?, updated_at=? WHERE order_id=?',
                        (status, now, order_id))
        else:
            sql.execute('UPDATE replenishment_orders SET status=?, updated_at=?, issued_result=? WHERE order_id=?',
                        (status, now, encoded(issued_result), order_id))

    # ---- 确认幂等 -----------------------------------------------------
    def get_confirmation(self, sql, confirmation_id):
        row = sql.execute('SELECT * FROM replenishment_confirmations WHERE confirmation_id=?',
                          (confirmation_id,)).fetchone()
        return dict(row) if row else None

    def insert_confirmation(self, sql, confirmation):
        sql.execute('''INSERT INTO replenishment_confirmations
                       (confirmation_id, principal, order_id, digest, happened, ack)
                       VALUES(?,?,?,?,?,?)''',
                     (confirmation['confirmation_id'], confirmation['principal'],
                      confirmation['order_id'], confirmation['digest'], confirmation['happened'],
                      encoded(confirmation['ack'])))

    # ---- 事件与仲裁线索 -----------------------------------------------
    def add_event(self, sql, order_id, kind, happened, detail):
        sql.execute('INSERT INTO replenishment_events(order_id, kind, happened, detail) VALUES(?,?,?,?)',
                    (order_id, kind, happened, encoded(detail)))

    def get_events(self, sql, order_id):
        rows = sql.execute('SELECT * FROM replenishment_events WHERE order_id=? ORDER BY event_id',
                           (order_id,)).fetchall()
        return [dict(row) for row in rows]

    def active_claims(self, sql, identifiers=None):
        """汇总所有仍有未领占位的行，连同所属补件单属性，供仲裁裁定。"""
        clauses = ['(l.allocated_qty - l.picked_qty - l.released_qty - l.preempted_qty) > 0',
                   "o.status IN ('issued','partial_picked')"]
        params = []
        if identifiers:
            marks = ','.join('?' for _ in identifiers)
            clauses.append(f'l.identifier IN ({marks})')
            params.extend(identifiers)
        where = 'WHERE ' + ' AND '.join(clauses)
        rows = sql.execute(f'''SELECT l.line_id AS line_id, l.order_id AS order_id, l.line_no AS line_no,
                                      l.identifier AS identifier,
                                      (l.allocated_qty - l.picked_qty - l.released_qty - l.preempted_qty) AS remaining,
                                      o.principal AS principal, o.urgent AS urgent, o.priority AS priority,
                                      o.created_at AS created_at, o.expires_at AS expires_at
                               FROM replenishment_lines l
                               JOIN replenishment_orders o ON o.order_id = l.order_id
                               {where}
                               ORDER BY o.created_at ASC, o.order_id ASC, l.line_no ASC''',
                           tuple(params)).fetchall()
        return [dict(row) for row in rows]


def json_loads(blob):
    import json
    return json.loads(blob)


def request_digest(view):
    return fingerprint(view)
