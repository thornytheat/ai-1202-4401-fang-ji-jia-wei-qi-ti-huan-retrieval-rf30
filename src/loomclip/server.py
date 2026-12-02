from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from urllib.parse import parse_qs, urlsplit

from .storage import Problem, encoded


ROOT_ROUTE = '/api/spares'
REPLENISH_ROUTE = '/api/replenishment'
MAX_BODY = 1_000_000
LOG = logging.getLogger(__name__)


class Service(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, desk, operator=None, readers=None):
        self.desk = desk
        self.operator = operator
        self.readers = readers or {}
        super().__init__(address, JSONHandler)

    def principal(self, authorization, operator=False):
        if authorization is None and not operator:
            return 'reader'
        prefix, _, token = (authorization or '').partition(' ')
        if prefix.casefold() != 'bearer' or not token or not token.isascii():
            raise Problem('unauthenticated', 'supply a valid bearer key', 401)
        if operator:
            if self.operator and compare_digest(self.operator, token):
                return 'operator'
            raise Problem('operator_required', 'operator key required', 403)
        for principal, key in self.readers.items():
            if compare_digest(key, token):
                return principal
        raise Problem('unauthenticated', 'reader key is unknown', 401)

    def routes(self):
        base = ['GET /healthz', 'GET /routes', f'POST {ROOT_ROUTE}', f'GET {ROOT_ROUTE}/receipt?request_id=…',
                f'POST {ROOT_ROUTE}/feedback', 'GET /api/admin/editions',
                f'POST {REPLENISH_ROUTE}/orders', f'GET {REPLENISH_ROUTE}/orders?order_id=…',
                f'POST {REPLENISH_ROUTE}/pickups', f'POST {REPLENISH_ROUTE}/cancellations',
                f'POST {REPLENISH_ROUTE}/expire', f'GET {REPLENISH_ROUTE}/balances?identifier=…',
                f'POST {ROOT_ROUTE}/replenish', f'POST {ROOT_ROUTE}/pickup',
                f'POST {ROOT_ROUTE}/cancel-order', f'GET {ROOT_ROUTE}/replenishment?order_id=…']
        return base + [f'POST /api/admin/{name}' for name in self.desk.commands]


class JSONHandler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(12)

    def log_message(self, format, *args):
        if len(args) >= 2:
            LOG.info('HTTP %s %s', self.command, args[1])

    def send_json(self, status, response):
        blob = encoded(response).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(blob)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(blob)

    def payload(self):
        if self.headers.get('Content-Type', '').partition(';')[0].strip().lower() != 'application/json':
            raise Problem('invalid_content_type', 'expected application/json', 415)
        declared = self.headers.get('Content-Length', '')
        if not declared.isascii() or len(declared) > 12 or not declared.isdecimal():
            raise Problem('length_required', 'send a bounded Content-Length', 411)
        length = int(declared)
        if not 0 < length <= MAX_BODY:
            raise Problem('oversize_body', 'payload size is outside the accepted range', 413)
        try:
            payload = self.rfile.read(length)
            return json.loads(payload.decode('utf-8'), parse_constant=reject_number)
        except (UnicodeError, ValueError, RecursionError) as error:
            raise Problem('invalid_json', 'payload is not a UTF-8 JSON document', 400) from error

    def dispatch(self):
        operator_prefix = '/api/admin/'
        found = urlsplit(self.path)
        server = self.server
        if self.command == 'GET' and found.path == '/healthz':
            return {'status': 'ok', 'service': 'loomclip', 'engine': 'sqlite-wal'}
        if self.command == 'GET' and found.path == '/routes':
            return {'routes': server.routes()}
        if found.path.startswith(operator_prefix):
            server.principal(self.headers.get('Authorization'), operator=True)
            operation = found.path.removeprefix(operator_prefix)
            if self.command == 'GET' and operation == 'editions':
                return server.desk.editions()
            if self.command == 'POST' and operation in server.desk.commands:
                return server.desk.manage(operation, self.payload())
        if found.path == ROOT_ROUTE and self.command == 'POST':
            return server.desk.search(self.payload(), server.principal(self.headers.get('Authorization')))
        if found.path == ROOT_ROUTE + '/feedback' and self.command == 'POST':
            return server.desk.feedback(server.principal(self.headers.get('Authorization')), self.payload())
        if found.path == ROOT_ROUTE + '/receipt' and self.command == 'GET':
            actor = server.principal(self.headers.get('Authorization'))
            parameters = parse_qs(found.query, keep_blank_values=True, max_num_fields=8)
            ids = parameters.get('request_id', [])
            if len(ids) != 1:
                raise Problem('invalid_request_id', 'send one receipt identifier', 400)
            return server.desk.receipt(actor, ids[0])
        replenishment = self.dispatch_replenishment(found)
        if replenishment is not None:
            return replenishment
        raise Problem('route_missing', 'consult GET /routes', 404)

    def dispatch_replenishment(self, found):
        server = self.server
        path = found.path
        command = self.command
        parameters = parse_qs(found.query, keep_blank_values=True, max_num_fields=8)

        def one(name):
            values = parameters.get(name, [])
            return values[0] if len(values) == 1 and values[0] else None

        handled = (
            path in (REPLENISH_ROUTE + '/orders', REPLENISH_ROUTE + '/slips',
                     REPLENISH_ROUTE + '/issue', REPLENISH_ROUTE + '/pickups',
                     REPLENISH_ROUTE + '/confirm', REPLENISH_ROUTE + '/cancellations',
                     REPLENISH_ROUTE + '/cancel', REPLENISH_ROUTE + '/expire',
                     REPLENISH_ROUTE + '/balances', ROOT_ROUTE + '/replenish',
                     ROOT_ROUTE + '/pickup', ROOT_ROUTE + '/cancel-order',
                     ROOT_ROUTE + '/replenishment')
            or path.startswith(REPLENISH_ROUTE + '/orders/')
            or path.startswith(REPLENISH_ROUTE + '/slips/')
        )
        if not handled:
            return None
        actor = server.principal(self.headers.get('Authorization'))

        if path in (REPLENISH_ROUTE + '/orders', REPLENISH_ROUTE + '/slips',
                    REPLENISH_ROUTE + '/issue') and command == 'POST':
            return server.desk.replenish(self.payload(), actor)
        if path in (REPLENISH_ROUTE + '/orders', REPLENISH_ROUTE + '/slips') and command == 'GET':
            order_id = one('order_id')
            return server.desk.replenishment_order(actor, order_id) if order_id else \
                server.desk.list_replenishment_orders(actor)
        if (path.startswith(REPLENISH_ROUTE + '/orders/')
                or path.startswith(REPLENISH_ROUTE + '/slips/')) and command == 'GET':
            prefix = REPLENISH_ROUTE + ('/orders/' if path.startswith(REPLENISH_ROUTE + '/orders/') else '/slips/')
            order_id = path.removeprefix(prefix).strip('/')
            if not order_id or '/' in order_id:
                raise Problem('invalid_order_id', 'send one order identifier', 400)
            return server.desk.replenishment_order(actor, order_id)
        if path in (REPLENISH_ROUTE + '/pickups', REPLENISH_ROUTE + '/confirm') and command == 'POST':
            return server.desk.confirm_pickup(actor, self.payload())
        if path in (REPLENISH_ROUTE + '/cancellations', REPLENISH_ROUTE + '/cancel') and command == 'POST':
            return server.desk.cancel_replenishment(actor, self.payload())
        if path == REPLENISH_ROUTE + '/expire' and command == 'POST':
            declared = self.headers.get('Content-Length', '0')
            has_body = declared.isascii() and declared.isdecimal() and int(declared) > 0
            return server.desk.expire_replenishment(self.payload() if has_body else {})
        if path == REPLENISH_ROUTE + '/balances' and command == 'GET':
            return server.desk.replenishment_balances(one('identifier'))
        # 检索入口下的等价别名，方便从 /api/spares 一个入口完成补件闭环。
        if path == ROOT_ROUTE + '/replenish' and command == 'POST':
            return server.desk.replenish(self.payload(), actor)
        if path == ROOT_ROUTE + '/pickup' and command == 'POST':
            return server.desk.confirm_pickup(actor, self.payload())
        if path == ROOT_ROUTE + '/cancel-order' and command == 'POST':
            return server.desk.cancel_replenishment(actor, self.payload())
        if path == ROOT_ROUTE + '/replenishment' and command == 'GET':
            order_id = one('order_id')
            if not order_id:
                raise Problem('invalid_order_id', 'send one order identifier', 400)
            return server.desk.replenishment_order(actor, order_id)
        return None

    def respond(self):
        try:
            body = self.dispatch()
            self.send_json(200, body)
        except Problem as error:
            self.send_json(error.status, {'error': error.code, 'detail': str(error)})
        except (ValueError, TimeoutError):
            self.send_json(400, {'error': 'bad_request'})
        except (BrokenPipeError, ConnectionResetError):
            return

    do_GET = respond
    do_POST = respond


def reject_number(value):
    raise ValueError(f'{value} is not a JSON number')


def credentials():
    operator = os.getenv('SEARCH_OPERATOR_KEY') or None
    tokens = json.loads(os.getenv('SEARCH_READER_KEYS') or '{}')
    if not isinstance(tokens, dict) or any(not isinstance(key, str) or not key.isascii() or not key
                                           for key in tokens.values()):
        raise ValueError('SEARCH_READER_KEYS must map principal names to ASCII keys')
    if operator and not operator.isascii():
        raise ValueError('SEARCH_OPERATOR_KEY must be ASCII')
    if len(set(tokens.values())) != len(tokens) or (operator is not None and operator in tokens.values()):
        raise ValueError('reader and operator keys must be distinct')
    if 'reader' in tokens:
        raise ValueError('reader is reserved for anonymous public access')
    return operator, tokens
