import argparse
import json
import logging
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory

from .desk import SparesDesk
from .fixtures import (load_scenario, load_settings, load_stock_scenario, stage_initial,
                       walkthrough)
from .server import Service, credentials
from .storage import Problem


def parser():
    root = argparse.ArgumentParser(prog='loomclip', description='纺机夹纬器替换检索')
    root.add_argument('--db', default=os.environ.get('SEARCH_DB', 'state/desk.sqlite3'))
    root.add_argument('--settings', type=Path)
    commands = root.add_subparsers(dest='command', required=True)
    demo = commands.add_parser('demo', help='run the local business walkthrough')
    demo.add_argument('--dirty', action='store_true', help='apply a second edition with late and invalid rows')
    serve = commands.add_parser('serve', help='run the HTTP JSON service')
    serve.add_argument('--host', default='127.0.0.1')
    serve.add_argument('--port', type=int, default=8000)
    serve.add_argument('--seed', action='store_true')
    commands.add_parser('seed', help='load the local business register into an empty database')
    commands.add_parser('versions', help='show scheduled and active editions')
    inquiry = commands.add_parser('spares', help='evaluate a spares request')
    inquiry.add_argument('text', nargs='?')
    inquiry.add_argument('--input', type=Path, help='request JSON file containing filters and an optional as-of epoch')
    inquiry.add_argument('--request-id')
    inquiry.add_argument('--actor', default='reader')
    receipt = commands.add_parser('receipt', help='read a decision while its original editions remain valid')
    receipt.add_argument('request_id')
    receipt.add_argument('--actor', default='reader')
    feedback = commands.add_parser('feedback', help='record an action about a presented result')
    feedback.add_argument('input', type=Path)
    feedback.add_argument('--actor', default='reader')
    upload = commands.add_parser('load', help='apply a versioned operational document')
    upload.add_argument('operation', choices=('stage', 'publish', 'restore', 'lexicon', 'restrictions', 'observations'))
    upload.add_argument('input', type=Path)
    replenish = commands.add_parser('replenish', aliases=['replenishment', '补件'],
                                    help='从补件检索入口出一张按余量可领的补件单')
    replenish.add_argument('text', nargs='?', help='检索词（如 剑杆夹头）；与 --input 二选一或并用')
    replenish.add_argument('--input', type=Path, help='补件请求 JSON 文件')
    replenish.add_argument('--order-id', dest='order_id')
    replenish.add_argument('--identifier', dest='identifier')
    replenish.add_argument('--quantity', type=int, default=1)
    replenish.add_argument('--needle-gap', type=float, dest='needle_gap')
    replenish.add_argument('--district')
    replenish.add_argument('--category')
    replenish.add_argument('--urgent', action='store_true', help='标记急修')
    replenish.add_argument('--priority', type=int)
    replenish.add_argument('--expires-at', type=int, dest='expires_at')
    replenish.add_argument('--actor', default='reader')
    pickup = commands.add_parser('pickup', aliases=['confirm-pickup', '实领'], help='确认仓库实领（同确认号重试幂等）')
    pickup.add_argument('input', type=Path)
    pickup.add_argument('--actor', default='warehouse')
    cancel_order = commands.add_parser('cancel-order', aliases=['cancel', '撤单'], help='撤单并退回未领占位')
    cancel_order.add_argument('order_id')
    cancel_order.add_argument('--reason')
    cancel_order.add_argument('--actor', default='reader')
    slip = commands.add_parser('slip', aliases=['order', '补件单'], help='回读补件单当前状态与依据')
    slip.add_argument('order_id')
    slip.add_argument('--actor', default='reader')
    balances = commands.add_parser('balances', aliases=['余量'], help='查看各料号可发余量')
    balances.add_argument('--identifier')
    expire = commands.add_parser('expire', aliases=['超期'], help='扫描超期补件单并退回未领占位')
    expire.add_argument('--at', type=int)
    stock = commands.add_parser('stock', aliases=['库存'], help='登记仓库库存余量 JSON')
    stock.add_argument('input', type=Path)
    commands.add_parser('replenish-demo', aliases=['补件演示'], help='运行补件单余量与仲裁业务走查')
    return root


def document(file):
    with file.open(encoding='utf-8') as handle:
        return json.load(handle)


def command(args):
    settings = load_settings(args.settings)
    if args.command == 'demo':
        with TemporaryDirectory(prefix='loomclip-') as home:
            desk = SparesDesk(Path(home)/'walkthrough.sqlite3', settings)
            return walkthrough(desk, args.dirty)
    if args.command in ('replenish-demo', '补件演示'):
        from .replenishment.walkthrough import run_replenishment_demo
        return run_replenishment_demo(settings)
    desk = SparesDesk(args.db, settings)
    if args.command == 'serve':
        if args.seed and stage_initial(desk, load_scenario()):
            desk.manage('stock', load_stock_scenario())
        logging.basicConfig(level=logging.INFO)
        operator, readers = credentials()
        with Service((args.host, args.port), desk, operator, readers) as server:
            LOG_ADDRESS = server.server_address
            print(json.dumps({'service': 'loomclip', 'host': LOG_ADDRESS[0], 'port': LOG_ADDRESS[1], 'status': 'listening'}), flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                return None
        return None
    if args.command == 'seed':
        seeded = stage_initial(desk, load_scenario())
        if seeded:
            desk.manage('stock', load_stock_scenario())
        return {'seeded': seeded, 'editions': desk.editions()}
    if args.command == 'versions':
        return desk.editions()
    if args.command == 'receipt':
        return desk.receipt(args.actor, args.request_id)
    if args.command == 'feedback':
        return desk.feedback(args.actor, document(args.input))
    if args.command == 'load':
        return desk.manage(args.operation, document(args.input))
    if args.command in ('stock', '库存'):
        return desk.manage('stock', document(args.input))
    if args.command in ('replenish', 'replenishment', '补件'):
        if args.input:
            request = document(args.input)
        else:
            request = {'text': args.text or '剑杆夹头', 'quantity': args.quantity}
        for flag, field in (('order_id', 'order_id'), ('identifier', 'identifier'),
                             ('needle_gap', 'needle_gap'), ('district', 'district'),
                             ('category', 'category'), ('priority', 'priority'),
                             ('expires_at', 'expires_at')):
            value = getattr(args, flag, None)
            if value is not None:
                request[field] = value
        if args.urgent:
            request['urgent'] = True
        return desk.replenish(request, args.actor)
    if args.command in ('pickup', 'confirm-pickup', '实领'):
        return desk.confirm_pickup(args.actor, document(args.input))
    if args.command in ('cancel-order', 'cancel', '撤单'):
        return desk.cancel_replenishment(args.actor,
                                         {'order_id': args.order_id, 'reason': args.reason})
    if args.command in ('slip', 'order', '补件单'):
        return desk.replenishment_order(args.actor, args.order_id)
    if args.command in ('balances', '余量'):
        return desk.replenishment_balances(args.identifier)
    if args.command in ('expire', '超期'):
        return desk.expire_replenishment({'at': args.at} if args.at else {})
    if args.input:
        request = document(args.input)
    else:
        request = {'text': args.text, 'request_id': args.request_id}
    return desk.search(request, args.actor)


def main():
    args = parser().parse_args()
    try:
        out = command(args)
        if out is not None:
            print(json.dumps(out, ensure_ascii=False, indent=2, allow_nan=False))
        return 0
    except (ValueError, OSError, sqlite3.Error) as error:
        print(json.dumps({'error': error.code if isinstance(error, Problem) else 'operation_failed',
                          'detail': str(error)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
