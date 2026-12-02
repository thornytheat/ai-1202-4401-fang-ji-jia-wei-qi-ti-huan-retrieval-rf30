"""M8 补件单：按余量可领、实领幂等、撤单/超期退回、合格凑量与并发仲裁。

覆盖任务描述中的每一条业务规则，并包含真实线程并发与 HTTP/CLI 入口验证。
"""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier, Thread
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from loomclip.desk import SparesDesk
from loomclip.fixtures import load_scenario, load_settings, stage_initial
from loomclip.replenishment import (ReplenishmentDesk, ReplenishmentService,
                                    adjudicate, build_sources)
from loomclip.replenishment.allocation import BuyerPosture, Claim
from loomclip.server import ROOT_ROUTE, Service
from loomclip.storage import Problem


def make_replenishment_desk(folder, stock=None, now=1_780_000_000, settings=None):
    clock = {'now': now}
    desk = ReplenishmentDesk(Path(folder) / 'replenish.sqlite3',
                             settings or load_settings(), clock=lambda: clock['now'])
    if stock is not None:
        desk.load_stock({'rows': stock})
    return desk, clock


def balance(desk, identifier):
    rows = desk.balances(identifier)
    return rows[0] if rows else None


class TestBalanceAndLifecycle(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.desk, self.clock = make_replenishment_desk(
            self.temp.name, [{'identifier': 'P1', 'on_hand': 5, 'qualified': True}])

    def test_issue_claims_against_available_balance_and_retry_is_stable(self):
        doc = {'order_id': 'RP1', 'identifier': 'P1', 'quantity': 3}
        first = self.desk.issue(doc, 'mechanic')
        self.assertEqual(first['status'], 'issued')
        self.assertEqual(first['outcome'], 'claim_issued')
        self.assertEqual(first['claimable_quantity'], 3)
        self.assertEqual(first['shortage_quantity'], 0)
        line = first['lines'][0]
        self.assertEqual(line['identifier'], 'P1')
        self.assertEqual(line['quantity'], 3)
        self.assertEqual(line['role'], 'direct')
        self.assertEqual(line['basis_code'], 'direct_balance')
        self.assertTrue(line['basis'])
        # 签发即占位：可发余量立即从 5 降到 2。
        self.assertEqual((balance(self.desk, 'P1')['on_hand'],
                          balance(self.desk, 'P1')['reserved'],
                          balance(self.desk, 'P1')['available']), (5, 3, 2))
        # 同号完全相同重试只生效一次，且原单照旧可查。
        second = self.desk.issue(doc, 'mechanic')
        self.assertEqual(second, first)
        with self.desk.ledger.transaction() as tx:
            self.assertEqual(tx.sql.execute('SELECT COUNT(*) FROM replenishment_orders').fetchone()[0], 1)
            self.assertEqual(tx.sql.execute('SELECT COUNT(*) FROM replenishment_lines').fetchone()[0], 1)
        view = self.desk.order('RP1')
        self.assertEqual(view['order_id'], 'RP1')
        self.assertEqual(view['lines'][0]['claimable_quantity'], 3)
        # 同号不同参数拒绝，不能覆盖原单。
        with self.assertRaises(Problem) as caught:
            self.desk.issue({'order_id': 'RP1', 'identifier': 'P1', 'quantity': 2}, 'mechanic')
        self.assertEqual(caught.exception.code, 'order_conflict')

    def test_pickup_deducts_stock_immediately_and_confirmation_retry_once(self):
        self.desk.issue({'order_id': 'RP1', 'identifier': 'P1', 'quantity': 3}, 'mechanic')
        confirmation = {'confirmation_id': 'CFM1', 'order_id': 'RP1',
                        'items': [{'identifier': 'P1', 'quantity': 2}]}
        ack = self.desk.confirm_pickup(confirmation, 'warehouse')
        self.assertFalse(ack['duplicate'])
        self.assertEqual(ack['applied'], [{'line_no': 1, 'identifier': 'P1', 'quantity': 2}])
        # 实领立即扣账面库存；未领占位同步核销。
        row = balance(self.desk, 'P1')
        self.assertEqual((row['on_hand'], row['reserved'], row['available']), (3, 1, 2))
        view = self.desk.order('RP1')
        self.assertEqual((view['picked_quantity'], view['lines'][0]['claimable_quantity']), (2, 1))
        # 同确认号重试只生效一次。
        retry = self.desk.confirm_pickup(confirmation, 'warehouse')
        self.assertTrue(retry['duplicate'])
        self.assertEqual(balance(self.desk, 'P1')['on_hand'], 3)
        with self.desk.ledger.transaction() as tx:
            self.assertEqual(tx.sql.execute('SELECT COUNT(*) FROM replenishment_confirmations').fetchone()[0], 1)
        # 同号不同内容冲突。
        with self.assertRaises(Problem) as caught:
            self.desk.confirm_pickup({'confirmation_id': 'CFM1', 'order_id': 'RP1',
                                      'items': [{'identifier': 'P1', 'quantity': 1}]}, 'w')
        self.assertEqual(caught.exception.code, 'confirmation_conflict')
        # 超过未领占位拒绝。
        with self.assertRaises(Problem) as caught:
            self.desk.confirm_pickup({'confirmation_id': 'CFM2', 'order_id': 'RP1',
                                      'items': [{'identifier': 'P1', 'quantity': 5}]}, 'w')
        self.assertEqual(caught.exception.code, 'pickup_exceeds_placeholder')
        # 领完剩余 1 件后订单完成。
        done = self.desk.confirm_pickup({'confirmation_id': 'CFM3', 'order_id': 'RP1',
                                         'items': [{'line_no': 1, 'quantity': 1}]}, 'w')
        self.assertEqual(done['order']['status'], 'picked')
        row = balance(self.desk, 'P1')
        self.assertEqual((row['on_hand'], row['reserved'], row['available']), (2, 0, 2))

    def test_cancel_returns_only_unpicked_placeholder(self):
        self.desk.issue({'order_id': 'RP-C', 'identifier': 'P1', 'quantity': 3}, 'mechanic')
        self.desk.confirm_pickup({'confirmation_id': 'CFM-C', 'order_id': 'RP-C',
                                  'items': [{'identifier': 'P1', 'quantity': 1}]}, 'w')
        result = self.desk.cancel({'order_id': 'RP-C', 'reason': '机台已修复'})
        self.assertFalse(result['duplicate'])
        self.assertEqual(result['status'], 'cancelled')
        self.assertEqual(result['released_quantity'], 2)
        self.assertEqual(result['released_lines'][0]['quantity'], 2)
        # 已实领 1 件不退回；只退回未领的 2 件占位。
        row = balance(self.desk, 'P1')
        self.assertEqual((row['on_hand'], row['reserved'], row['available']), (4, 0, 4))
        view = self.desk.order('RP-C')
        self.assertEqual(view['status'], 'cancelled')
        self.assertEqual((view['lines'][0]['picked_quantity'],
                          view['lines'][0]['released_quantity']), (1, 2))
        # 撤单幂等。
        again = self.desk.cancel({'order_id': 'RP-C'})
        self.assertTrue(again['duplicate'])
        self.assertEqual(balance(self.desk, 'P1')['available'], 4)
        with self.assertRaises(Problem) as caught:
            self.desk.cancel({'order_id': 'MISSING'})
        self.assertEqual(caught.exception.code, 'order_missing')
        with self.assertRaises(Problem) as caught:
            self.desk.confirm_pickup({'confirmation_id': 'CFM-LATE', 'order_id': 'RP-C',
                                      'items': [{'identifier': 'P1', 'quantity': 1}]}, 'w')
        self.assertEqual(caught.exception.code, 'order_closed')

    def test_expiry_sweep_returns_unpicked_and_blocks_late_pickup(self):
        self.clock['now'] = 1000
        self.desk.issue({'order_id': 'RP-E', 'identifier': 'P1', 'quantity': 2,
                         'expires_at': 1100}, 'mechanic')
        self.clock['now'] = 1100
        report = self.desk.expire()
        self.assertEqual(report['released_quantity'], 2)
        self.assertEqual(report['expired'][0]['order_id'], 'RP-E')
        row = balance(self.desk, 'P1')
        self.assertEqual((row['on_hand'], row['reserved'], row['available']), (5, 0, 5))
        self.assertEqual(self.desk.order('RP-E')['status'], 'expired')
        with self.assertRaises(Problem) as caught:
            self.desk.confirm_pickup({'confirmation_id': 'CFM-E', 'order_id': 'RP-E',
                                      'items': [{'identifier': 'P1', 'quantity': 1}]}, 'w')
        self.assertEqual(caught.exception.code, 'order_closed')
        self.assertEqual(self.desk.expire()['expired'], [])

    def test_expiry_is_also_materialized_lazily_on_read(self):
        self.clock['now'] = 1000
        self.desk.issue({'order_id': 'RP-E2', 'identifier': 'P1', 'quantity': 1,
                         'expires_at': 1050}, 'mechanic')
        self.clock['now'] = 1060
        # 未显式扫描，回读时惰性把超期占位退回。
        view = self.desk.order('RP-E2')
        self.assertEqual(view['status'], 'expired')
        self.assertEqual(view['lines'][0]['released_quantity'], 1)
        self.assertEqual(balance(self.desk, 'P1')['available'], 5)
        self.assertEqual(self.desk.expire()['expired'], [])


class TestSubstitutionAndShortage(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def test_qualified_recommendations_fill_the_gap(self):
        desk, _ = make_replenishment_desk(self.temp.name, [
            {'identifier': 'PA', 'on_hand': 1, 'qualified': True},
            {'identifier': 'PB', 'on_hand': 3, 'qualified': True},
            {'identifier': 'PC', 'on_hand': 0, 'qualified': True}])
        result = desk.issue({'order_id': 'RP-S', 'identifier': 'PA', 'quantity': 5,
                              'recommendations': ['PB', 'PC']}, 'mechanic')
        self.assertEqual(result['shortage_quantity'], 1)
        self.assertEqual(result['outcome'], 'shortage_reported')
        ids = [line['identifier'] for line in result['lines']]
        self.assertEqual(ids, ['PA', 'PB'])
        roles = {line['identifier']: line['role'] for line in result['lines']}
        self.assertEqual(roles['PA'], 'direct')
        self.assertEqual(roles['PB'], 'qualified_substitute')
        self.assertEqual([line['allocated_quantity'] for line in result['lines']], [1, 3])
        codes = {line['identifier']: line['basis_code'] for line in result['lines']}
        self.assertEqual(codes['PA'], 'direct_balance')
        self.assertEqual(codes['PB'], 'qualified_recommendation')
        self.assertTrue(any('合格推荐' in s for s in result['basis_summary']))
        self.assertEqual(balance(desk, 'PA')['available'], 0)
        self.assertEqual(balance(desk, 'PB')['available'], 0)

    def test_full_fill_from_substitute_when_primary_short(self):
        desk, _ = make_replenishment_desk(self.temp.name, [
            {'identifier': 'PA', 'on_hand': 1}, {'identifier': 'PB', 'on_hand': 4}])
        result = desk.issue({'order_id': 'RP-F', 'identifier': 'PA', 'quantity': 3,
                              'recommendations': [{'identifier': 'PB', 'reason': '尺寸兼容'}]}, 'm')
        self.assertEqual(result['outcome'], 'claim_issued')
        self.assertEqual(result['shortage_quantity'], 0)
        self.assertEqual(sum(line['allocated_quantity'] for line in result['lines']), 3)

    def test_unfillable_demand_reports_shortage(self):
        desk, _ = make_replenishment_desk(self.temp.name, [
            {'identifier': 'PA', 'on_hand': 0}, {'identifier': 'PB', 'on_hand': 0}])
        result = desk.issue({'order_id': 'RP-X', 'identifier': 'PA', 'quantity': 2,
                              'recommendations': ['PB']}, 'm')
        self.assertEqual(result['status'], 'short')
        self.assertEqual(result['lines'], [])
        self.assertEqual(result['shortage_quantity'], 2)
        self.assertEqual(result['shortage']['quantity'], 2)
        self.assertTrue(any('报缺' in text for text in result['basis_summary']))

    def test_unqualified_candidate_is_skipped(self):
        desk, _ = make_replenishment_desk(self.temp.name, [
            {'identifier': 'PA', 'on_hand': 0},
            {'identifier': 'PB', 'on_hand': 2, 'qualified': False}])
        result = desk.issue({'order_id': 'RP-Q', 'identifier': 'PA', 'quantity': 1,
                              'recommendations': [{'identifier': 'PB', 'qualified': False}]}, 'm')
        self.assertEqual(result['shortage_quantity'], 1)
        self.assertEqual([line['identifier'] for line in result['lines']], [])

    def test_chinese_field_aliases_are_accepted(self):
        desk, _ = make_replenishment_desk(self.temp.name, [{'identifier': 'P1', 'on_hand': 5}])
        result = desk.issue({'单号': 'RP-CN', '料号': 'P1', '数量': 2, '急修': True}, '领班')
        self.assertEqual(result['order_id'], 'RP-CN')
        self.assertTrue(result['urgent'])
        self.assertEqual(result['claimable_quantity'], 2)

    def test_items_list_document_shape_is_accepted(self):
        desk, _ = make_replenishment_desk(self.temp.name, [
            {'identifier': 'P1', 'on_hand': 1}, {'identifier': 'P2', 'on_hand': 3}])
        result = desk.issue({'request_id': 'RP-ITEMS',
                              'items': [{'identifier': 'P1', 'quantity': 2},
                                        {'identifier': 'P2', 'quantity': 1}]}, 'm')
        self.assertEqual(result['order_id'], 'RP-ITEMS')
        self.assertEqual([line['identifier'] for line in result['lines']], ['P1', 'P2'])
        self.assertEqual([line['allocated_quantity'] for line in result['lines']], [1, 1])
        self.assertEqual(result['shortage_quantity'], 0)

    def test_compatibility_alias_packages_share_implementation(self):
        from loomclip.replenishment_slip import ReplenishmentSlipService, ReplenishmentSlipDesk
        from loomclip.replenishment_slip.service import ReplenishmentSlipService as S2
        from loomclip.replacement_slip.service import ReplenishmentSlipService as S3
        self.assertIs(ReplenishmentSlipService, ReplenishmentService)
        self.assertIs(S2, ReplenishmentService)
        self.assertIs(S3, ReplenishmentService)
        self.assertTrue(issubclass(ReplenishmentSlipDesk, ReplenishmentDesk)
                        or ReplenishmentSlipDesk is ReplenishmentDesk)


class TestArbitration(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def desk_with(self, stock, settings=None, now=1000):
        return make_replenishment_desk(self.temp.name, stock, now=now, settings=settings)

    def test_urgent_order_takes_unpicked_hold_from_normal_order(self):
        desk, _ = self.desk_with([{'identifier': 'P', 'on_hand': 3}])
        desk.issue({'order_id': 'A', 'identifier': 'P', 'quantity': 3}, 'normal')
        urgent = desk.issue({'order_id': 'B', 'identifier': 'P', 'quantity': 2,
                              'urgent': True, 'priority': 20}, 'urgent')
        self.assertEqual(urgent['outcome'], 'claim_issued')
        line = urgent['lines'][0]
        self.assertEqual(line['role'], 'arbitrated_transfer')
        self.assertEqual(line['allocated_quantity'], 2)
        self.assertEqual(line['contributions'][0]['ref_order_id'], 'A')
        record = urgent['arbitrations'][0]
        decision = record['decisions'][0]
        self.assertEqual(decision['action'], 'transfer')
        self.assertEqual(decision['basis_code'], 'urgent_repair_preempts_hold')
        self.assertEqual(decision['units'], 2)
        # 原单保留剩余 1 件未领占位，状态仍在途。
        a_view = desk.order('A')
        self.assertEqual(a_view['status'], 'issued')
        self.assertEqual((a_view['lines'][0]['allocated_quantity'],
                          a_view['lines'][0]['preempted_quantity'],
                          a_view['lines'][0]['claimable_quantity']), (3, 2, 1))
        # 总量守恒：账面 3 = 原单剩余占位 1 + 急修占位 2，可发余量为 0 且不为负。
        row = balance(desk, 'P')
        self.assertEqual((row['on_hand'], row['reserved'], row['available']), (3, 3, 0))
        self.assertTrue(all(b['available'] >= 0 for b in desk.balances()))

    def test_non_urgent_order_cannot_touch_existing_hold(self):
        desk, _ = self.desk_with([{'identifier': 'P', 'on_hand': 3}])
        desk.issue({'order_id': 'A', 'identifier': 'P', 'quantity': 3}, 'normal')
        challenger = desk.issue({'order_id': 'B', 'identifier': 'P', 'quantity': 2}, 'normal')
        self.assertEqual(challenger['status'], 'short')
        self.assertEqual(challenger['shortage_quantity'], 2)
        decision = challenger['arbitrations'][0]['decisions'][0]
        self.assertEqual(decision['action'], 'retain')
        self.assertEqual(decision['basis_code'], 'non_urgent_hold_retained')
        a_view = desk.order('A')
        self.assertEqual(a_view['lines'][0]['claimable_quantity'], 3)
        self.assertEqual(balance(desk, 'P')['available'], 0)

    def test_urgent_priority_decides_between_two_urgent_orders(self):
        # 高优先级急修可以腾挪低优先级急修的占位。
        desk, _ = self.desk_with([{'identifier': 'P', 'on_hand': 3}])
        desk.issue({'order_id': 'A', 'identifier': 'P', 'quantity': 3,
                    'urgent': True, 'priority': 5}, 'u1')
        winner = desk.issue({'order_id': 'B', 'identifier': 'P', 'quantity': 2,
                              'urgent': True, 'priority': 20}, 'u2')
        self.assertEqual(winner['lines'][0]['role'], 'arbitrated_transfer')
        self.assertEqual(desk.order('A')['lines'][0]['preempted_quantity'], 2)

        # 反向：原单优先级更高，新急修被裁定保留原单。
        desk2, _ = self.desk_with([{'identifier': 'Q', 'on_hand': 3}])
        desk2.issue({'order_id': 'A2', 'identifier': 'Q', 'quantity': 3,
                      'urgent': True, 'priority': 20}, 'u1')
        loser = desk2.issue({'order_id': 'B2', 'identifier': 'Q', 'quantity': 2,
                              'urgent': True, 'priority': 5}, 'u2')
        self.assertEqual(loser['shortage_quantity'], 2)
        code = loser['arbitrations'][0]['decisions'][0]['basis_code']
        self.assertEqual(code, 'urgent_claim_stronger_retained')

    def test_equal_priority_keeps_first_issued_order(self):
        desk, clock = self.desk_with([{'identifier': 'P', 'on_hand': 3}], now=1000)
        desk.issue({'order_id': 'A', 'identifier': 'P', 'quantity': 3, 'urgent': True}, 'u1')
        clock['now'] = 1001
        challenger = desk.issue({'order_id': 'B', 'identifier': 'P', 'quantity': 2, 'urgent': True}, 'u2')
        self.assertEqual(challenger['shortage_quantity'], 2)
        self.assertEqual(challenger['arbitrations'][0]['decisions'][0]['action'], 'retain')
        self.assertEqual(desk.order('A')['lines'][0]['claimable_quantity'], 3)

    def test_imminent_pickup_hold_is_protected(self):
        settings = load_settings() | {'arbitration_protection_window': 300}
        desk, clock = self.desk_with([{'identifier': 'P', 'on_hand': 3}], settings=settings, now=1000)
        desk.issue({'order_id': 'A', 'identifier': 'P', 'quantity': 3, 'expires_at': 1200}, 'm')
        urgent = desk.issue({'order_id': 'B', 'identifier': 'P', 'quantity': 2, 'urgent': True}, 'u')
        decision = urgent['arbitrations'][0]['decisions'][0]
        self.assertEqual(decision['action'], 'retain')
        self.assertEqual(decision['basis_code'], 'imminent_pickup_protected')
        self.assertEqual(urgent['shortage_quantity'], 2)

    def test_pure_adjudicator_ranks_weakest_claim_first(self):
        buyer = BuyerPosture('B', True, 20, 1000, 300)
        claims = [
            Claim('strong-urgent', 1, 'P', 1, 'p', True, 30, 100, None),
            Claim('normal-old', 1, 'P', 5, 'p', False, 0, 10, 5000),
            Claim('normal-new', 1, 'P', 5, 'p', False, 0, 900, 5000),
        ]
        record, residual = adjudicate(buyer, 'P', 6, claims)
        actions = {(d['order_id']): (d['action'], d['units']) for d in record['decisions']}
        # 普通旧单最弱先被腾 5，再腾普通新单 1；高优先级急修不动。
        self.assertEqual(actions['normal-old'], ('transfer', 5))
        self.assertEqual(actions['normal-new'], ('transfer', 1))
        self.assertEqual(actions['strong-urgent'], ('retain', 0))
        self.assertEqual(residual, 0)


class TestSearchEntryIntegration(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.sample = load_scenario()
        self.now = self.sample['query']['at']
        self.desk = SparesDesk(Path(self.temp.name) / 'live.sqlite3', load_settings(),
                               lambda: self.now)
        self.assertTrue(stage_initial(self.desk, self.sample))
        self.desk.manage('stock', {'rows': [
            {'identifier': 'spares-north', 'on_hand': 2, 'qualified': True},
            {'identifier': 'spares-central', 'on_hand': 3, 'qualified': True},
            {'identifier': 'spares-west', 'on_hand': 0, 'qualified': True},
            {'identifier': 'spares-training', 'on_hand': 2, 'qualified': False}]})

    def test_search_entry_runs_qualified_recommendations_and_allocates(self):
        result = self.desk.replenish({
            'order_id': 'RP-SEARCH-1', 'subject': '二排停机',
            'identifier': 'spares-north', 'quantity': 5,
            'query': {'text': '剑杆夹头', 'needle_gap': 3.2, 'at': self.now}}, 'reader')
        self.assertEqual(result['outcome'], 'claim_issued')
        self.assertEqual(result['shortage_quantity'], 0)
        identifiers = [line['identifier'] for line in result['lines']]
        # north 直接 2 件，不足部分由检索准入+兼容校核合格的 central 凑 3 件；
        # 隔离样本 training 被准入剔除，west 无库存。
        self.assertEqual(identifiers, ['spares-north', 'spares-central'])
        self.assertEqual([line['allocated_quantity'] for line in result['lines']], [2, 3])
        self.assertTrue(all(line['basis'] for line in result['lines']))

    def test_flattened_search_fields_work_as_entry(self):
        desk = SparesDesk(Path(self.temp.name) / 'flat.sqlite3', load_settings(),
                          lambda: self.now)
        stage_initial(desk, self.sample)
        desk.manage('stock', {'rows': [{'identifier': 'spares-north', 'on_hand': 5}]})
        result = desk.replenish({'order_id': 'RP-FLAT', 'text': '剑杆夹头',
                                 'needle_gap': 3.2, 'at': self.now,
                                 'identifier': 'spares-north', 'quantity': 2}, 'reader')
        self.assertEqual(result['lines'][0]['identifier'], 'spares-north')
        self.assertEqual(result['lines'][0]['allocated_quantity'], 2)


def _running(desk):
    from contextlib import contextmanager

    @contextmanager
    def context():
        with Service(('127.0.0.1', 0), desk, 'terminal-operator', {'staff': 'staff-roster-demo'}) as service:
            thread = Thread(target=service.serve_forever, args=(0.01,), daemon=True)
            thread.start()
            try:
                yield 'http://127.0.0.1:' + str(service.server_port)
            finally:
                service.shutdown()
                thread.join(timeout=2)
    return context()


def _ask(site, route, body=None, token=None):
    headers = {'Content-Type': 'application/json'}
    if token is not None:
        headers['Authorization'] = 'Bearer ' + token
    request = Request(site + route, data=json.dumps(body).encode() if body is not None else None,
                     headers=headers)
    try:
        with urlopen(request, timeout=5) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        with error:
            return error.code, json.load(error)


class TestReplenishmentHttp(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.sample = load_scenario()
        self.now = self.sample['query']['at']
        self.desk = SparesDesk(Path(self.temp.name) / 'http.sqlite3', load_settings(),
                               lambda: self.now)
        stage_initial(self.desk, self.sample)
        self.desk.manage('stock', {'rows': [
            {'identifier': 'spares-north', 'on_hand': 3, 'qualified': True},
            {'identifier': 'spares-central', 'on_hand': 2, 'qualified': True}]})

    def test_http_full_flow_and_route_aliases(self):
        with _running(self.desk) as site:
            routes = _ask(site, '/routes')[1]['routes']
            self.assertIn('POST /api/replenishment/orders', routes)
            status, created = _ask(site, '/api/replenishment/orders',
                                   {'order_id': 'HTTP-A', 'identifier': 'spares-north', 'quantity': 3})
            self.assertEqual(status, 200, created)
            self.assertEqual(created['claimable_quantity'], 3)
            status, fetched = _ask(site, '/api/replenishment/orders?order_id=HTTP-A')
            self.assertEqual(status, 200)
            self.assertEqual(fetched['order_id'], 'HTTP-A')
            status, balances = _ask(site, '/api/replenishment/balances')
            self.assertEqual(status, 200)
            north = next(row for row in balances if row['identifier'] == 'spares-north')
            self.assertEqual(north['available'], 0)
            status, ack = _ask(site, '/api/replenishment/pickups',
                               {'confirmation_id': 'HTTP-CFM-1', 'order_id': 'HTTP-A',
                                'items': [{'identifier': 'spares-north', 'quantity': 1}]})
            self.assertEqual(status, 200, ack)
            self.assertFalse(ack['duplicate'])
            _, retry = _ask(site, '/api/replenishment/pickups',
                            {'confirmation_id': 'HTTP-CFM-1', 'order_id': 'HTTP-A',
                             'items': [{'identifier': 'spares-north', 'quantity': 1}]})
            self.assertTrue(retry['duplicate'])
            # 检索入口别名同样可用。
            status, aliased = _ask(site, ROOT_ROUTE + '/replenish',
                                    {'order_id': 'HTTP-B', 'identifier': 'spares-central', 'quantity': 1})
            self.assertEqual(status, 200, aliased)
            self.assertEqual(aliased['order_id'], 'HTTP-B')
            status, cancelled = _ask(site, '/api/replenishment/cancellations',
                                      {'order_id': 'HTTP-B', 'reason': 'http 撤单'})
            self.assertEqual(status, 200, cancelled)
            self.assertEqual(cancelled['released_quantity'], 1)
            status, expire = _ask(site, '/api/replenishment/expire', {})
            self.assertEqual(status, 200, expire)
            # 未知路由仍是 404，不被新分发器吞掉。
            self.assertEqual(_ask(site, '/api/does-not-exist')[0], 404)

    def test_http_concurrent_contention_keeps_invariants(self):
        # 原单 A 占住最后 3 件 north；两个急修单并发争用。
        self.desk.replenish({'order_id': 'HTTP-A', 'identifier': 'spares-north', 'quantity': 3}, 'm')
        barrier = Barrier(2)

        def post(order_id):
            barrier.wait()
            return _ask(site, '/api/replenishment/orders',
                        {'order_id': order_id, 'identifier': 'spares-north', 'quantity': 2,
                         'urgent': True})

        with _running(self.desk) as site:
            with ThreadPoolExecutor(max_workers=2) as pool:
                replies = list(pool.map(post, ('HTTP-U1', 'HTTP-U2')))
        self.assertTrue(all(status == 200 for status, _ in replies), replies)
        for _, body in replies:
            self.assertTrue(body['arbitrations'])
        view_a = self.desk.replenishment_order('m', 'HTTP-A')
        # 三张单对 north 的占位合计不得超过账面 3 件。
        total_held = sum(line['claimable_quantity']
                         for oid in ('HTTP-A', 'HTTP-U1', 'HTTP-U2')
                         for line in self.desk.replenishment_order('m', oid)['lines']
                         if line['identifier'] == 'spares-north')
        self.assertLessEqual(total_held, 3)
        north = self.desk.replenishment_balances('spares-north')[0]
        self.assertGreaterEqual(north['available'], 0)
        self.assertLessEqual(north['reserved'], 3)
        # A 的未领占位被系统裁定腾挪，且每笔裁定都写明依据。
        self.assertEqual(view_a['lines'][0]['preempted_quantity'], 3)


class TestThreadedIssuanceNoOversell(unittest.TestCase):
    def test_many_concurrent_orders_serialize_without_oversell(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        desk, _ = make_replenishment_desk(temp.name, [{'identifier': 'P', 'on_hand': 10}])
        barrier = Barrier(8)

        def issue(index):
            barrier.wait()
            return desk.issue({'order_id': f'T{index}', 'identifier': 'P', 'quantity': 2}, f'w{index}')

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(issue, range(8)))
        allocated = sum(r['allocated_quantity'] for r in results)
        self.assertEqual(allocated, 10)  # 16 件需求对 10 件库存，恰好分完
        row = balance(desk, 'P')
        self.assertEqual((row['on_hand'], row['reserved'], row['available']), (10, 10, 0))
        # 所有订单都可回查。
        orders = desk.list_orders()
        self.assertEqual(len(orders), 8)


class TestCliReplenish(unittest.TestCase):
    def test_replenish_demo_walkthrough(self):
        env = os.environ | {'PYTHONPATH': str(Path(__file__).resolve().parents[1] / 'src')}
        proc = subprocess.run([sys.executable, '-m', 'loomclip', 'replenish-demo'],
                              capture_output=True, text=True, env=env, timeout=20)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        steps = data['steps']
        self.assertGreaterEqual(steps['B_urgent_arbitration']['arbitration_count'], 2)
        self.assertTrue(steps['B_pickup_retry_duplicate']['duplicate'])
        self.assertEqual(steps['C_cancelled_release_unpicked']['released_quantity'], 2)
        self.assertEqual(steps['expire_sweep']['expired'][0]['order_id'], 'RP-EXPIRE-5')
        self.assertEqual(steps['E_shortage_and_retain']['shortage_quantity'], 2)

    def test_cli_stock_and_replenish_against_database(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(__file__).resolve().parents[1]
        env = os.environ | {'PYTHONPATH': str(root / 'src')}
        db = Path(temp.name) / 'cli.sqlite3'
        stock_file = root / 'sample_data' / 'stock_register.json'
        req_file = Path(temp.name) / 'request.json'
        req_file.write_text(json.dumps({'order_id': 'CLI-1', 'identifier': 'spares-north',
                                        'quantity': 2}), encoding='utf-8')
        seed = subprocess.run([sys.executable, '-m', 'loomclip', '--db', str(db), 'stock',
                               str(stock_file)], capture_output=True, text=True, env=env, timeout=20)
        self.assertEqual(seed.returncode, 0, seed.stderr)
        run = subprocess.run([sys.executable, '-m', 'loomclip', '--db', str(db), 'replenish',
                               '--input', str(req_file)], capture_output=True, text=True, env=env, timeout=20)
        self.assertEqual(run.returncode, 0, run.stderr)
        slip = json.loads(run.stdout)
        self.assertEqual(slip['order_id'], 'CLI-1')
        self.assertEqual(slip['lines'][0]['identifier'], 'spares-north')
        self.assertEqual(slip['lines'][0]['allocated_quantity'], 2)


class TestPureRulesExported(unittest.TestCase):
    def test_build_sources_dedupes_and_orders(self):
        from loomclip.replenishment.contracts import Candidate
        sources = build_sources('P1', [Candidate('P2')], [Candidate('P1'), Candidate('P3')])
        self.assertEqual([s.identifier for s in sources], ['P1', 'P2', 'P3'])
        self.assertEqual(sources[0].role, 'direct')
        self.assertTrue(all(s.role == 'qualified_substitute' for s in sources[1:]))

    def test_service_class_alias_exists(self):
        from loomclip.replenishment import ReplenishmentSlipService, ReplenishmentOrderService
        self.assertIs(ReplenishmentSlipService, ReplenishmentService)
        self.assertIs(ReplenishmentOrderService, ReplenishmentService)
        self.assertTrue(hasattr(ReplenishmentDesk, 'issue'))


if __name__ == '__main__':
    unittest.main()
