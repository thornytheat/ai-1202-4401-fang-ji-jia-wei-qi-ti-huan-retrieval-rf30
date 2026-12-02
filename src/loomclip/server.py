from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from urllib.parse import parse_qs, urlsplit

from .storage import Problem, encoded


ROOT_ROUTE = '/api/spares'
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
                f'POST {ROOT_ROUTE}/feedback', 'GET /api/admin/editions']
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
        raise Problem('route_missing', 'consult GET /routes', 404)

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
