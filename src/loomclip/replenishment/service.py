"""补件单领域服务：签发占位、实领核销、撤单/超期退回与并发仲裁落账。

服务方法与仓库内其他模块一致，第一个参数是 ``SparesJournal``，
由 ``SparesDesk`` 在写事务中调用；``ReplenishmentDesk`` 是自带
SQLite 台账的薄封装，便于脱离检索台直接使用。
"""

from dataclasses import asdict
import json
from time import time

from ..storage import Problem, as_object, encoded, key
from .allocation import Claim, build_sources, plan_issue
from .contracts import (PickupConfirmation, ReplenishmentRequest, STATUS_CANCELLED,
                        STATUS_EXPIRED, STATUS_ISSUED, STATUS_PARTIAL, STATUS_PICKED,
                        STATUS_REALLOCATED, STATUS_SHORT)
from .store import ReplenishmentStore, ensure_schema, request_digest


class ReplenishmentService:
    def __init__(self, settings=None, clock=None):
        self.settings = settings or {}
        self.clock = clock or (lambda: int(time()))
        self.store = ReplenishmentStore()
        self.protection_window = int(self.settings.get('arbitration_protection_window', 300))

    def _now(self, value):
        return int(self.clock() if value is None else value)

    # ------------------------------------------------------------------
    # 库存登记
    # ------------------------------------------------------------------
    def load_stock(self, journal, form):
        sql = journal.sql
        ensure_schema(sql)
        document = as_object(form, '库存登记')
        rows = self._parse_stock_rows(document)
        now = self._now(document.get('effective_at') if isinstance(document, dict) else None)
        self.store.upsert_stock(sql, rows, now)
        return {'loaded': len(rows), 'at': now,
                'balances': list(self.store.balance_view(sql, [row['identifier'] for row in rows]).values())}

    @staticmethod
    def _parse_stock_rows(document):
        raw_rows = document.get('rows') or document.get('stock') or document.get('items')
        rows = []
        if isinstance(raw_rows, list):
            for index, row in enumerate(raw_rows):
                if not isinstance(row, dict):
                    raise Problem('invalid_stock_row', f'stock[{index}] must be an object', 422)
                identifier = key(row.get('identifier') or row.get('part_number') or row.get('material'),
                                 f'stock[{index}].identifier', 120)
                quantity = row.get('on_hand', row.get('quantity', row.get('stock', row.get('balance'))))
                if quantity is None:
                    quantity = 0
                from ..storage import whole
                on_hand = whole(quantity, 'on_hand', 0, 10**12)
                rows.append({'identifier': identifier, 'on_hand': on_hand,
                             'qualified': bool(row.get('qualified', row.get('certified', False))),
                             'note': str(row.get('note', '') or '')[:200]})
        balances = document.get('balances')
        if isinstance(balances, dict):
            for identifier, quantity in balances.items():
                from ..storage import whole
                rows.append({'identifier': key(identifier, 'balances.identifier', 120),
                             'on_hand': whole(quantity, 'balances.on_hand', 0, 10**12),
                             'qualified': True, 'note': ''})
        if not rows:
            raise Problem('empty_stock', '库存登记需要 rows/stock 数组或 balances 对象', 422)
        # 同一料号以后出现的登记为准。
        merged = {row['identifier']: row for row in rows}
        return list(merged.values())

    def balances(self, journal, identifier=None):
        ensure_schema(journal.sql)
        return list(self.store.balance_view(journal.sql, [identifier] if identifier else None).values())

    # ------------------------------------------------------------------
    # 签发补件单
    # ------------------------------------------------------------------
    def issue(self, journal, request, actor='reader', now=None, recommendation=()):
        sql = journal.sql
        ensure_schema(sql)
        moment = self._now(now)
        req = request if isinstance(request, ReplenishmentRequest) else \
            ReplenishmentRequest.read(request, actor, moment, self.settings)
        actor = key(actor or 'reader', 'actor')

        # 超期占位先退回，避免过期占位继续挡住新单。
        expired_sweep = self._sweep_expired(sql, moment)

        digest = request_digest(req.digest_view())
        existing = self.store.get_order_row(sql, req.order_id)
        if existing is not None:
            if existing['request_digest'] != digest:
                raise Problem('order_conflict',
                              f'补件单号 {req.order_id} 已存在但请求参数不同；同号重试必须完全一致', 409)
            return json.loads(existing['issued_result'])

        candidate_ids = [source.identifier for source in
                        build_sources(req.demand_identifier, req.candidates, recommendation)]
        balances = self.store.balance_view(sql, candidate_ids)
        claims_by_id = {}
        for row in self.store.active_claims(sql, candidate_ids):
            claims_by_id.setdefault(row['identifier'], []).append(Claim.from_row(row))

        plan = plan_issue(req, recommendation, balances, claims_by_id, self.protection_window)

        # 先落行与仲裁效果，再算最终余量与响应，最后写订单（结果快照即同号重试回执）。
        source_meta = {source.identifier: source for source in plan.sources}
        line_views = []
        for line_no, line_plan in enumerate(plan.lines, start=1):
            meta = source_meta.get(line_plan.identifier)
            basis_code = line_plan.basis_codes()[0] if line_plan.basis_codes() else ''
            line_id = self.store.insert_line(sql, {
                'order_id': req.order_id, 'line_no': line_no, 'identifier': line_plan.identifier,
                'role': line_plan.role, 'allocated_qty': line_plan.allocated,
                'basis_code': basis_code, 'basis': line_plan.basis_text(),
                'contributions': [asdict(item) for item in line_plan.contributions]})
            view = self._line_view(line_no, line_plan.identifier, line_plan.role,
                                   line_plan.allocated, 0, 0, 0,
                                   [asdict(item) for item in line_plan.contributions],
                                   line_plan.basis_text(), line_plan.basis_codes(), meta)
            view['line_id'] = line_id
            line_views.append(view)

        arbitration_records = list(plan.arbitrations)
        for record in arbitration_records:
            self.store.add_event(sql, req.order_id, 'arbitration', moment, record)
            for transfer in record['transfers']:
                victim_line = self.store.get_line(sql, transfer['victim_order_id'],
                                                   line_no=transfer['victim_line_no'])
                if victim_line is None:
                    raise Problem('arbitration_context_changed', '仲裁引用的原单行已不存在', 409)
                self.store.preempt_line(sql, victim_line['line_id'], transfer['units'])
                self.store.add_event(sql, transfer['victim_order_id'], 'placeholder_preempted', moment, {
                    'buyer_order_id': req.order_id, 'identifier': transfer['identifier'],
                    'units': transfer['units'], 'basis_code': 'urgent_repair_preempts_hold',
                    'basis': next((d['basis'] for d in record['decisions']
                                   if d['order_id'] == transfer['victim_order_id']
                                   and d['action'] == 'transfer'), '未领占位裁定腾给急修'),
                })
                self._refresh_status(sql, transfer['victim_order_id'], moment)

        balances_after = self.store.balance_view(sql, candidate_ids)
        total_allocated = sum(line['allocated_quantity'] for line in line_views)
        outcome = 'claim_issued' if plan.shortage == 0 and total_allocated > 0 else 'shortage_reported'
        status = STATUS_ISSUED if total_allocated > 0 else STATUS_SHORT
        basis_summary = self._basis_summary(req, line_views, plan)
        response = {
            'order_id': req.order_id,
            'slip_id': req.order_id,
            'request_id': req.order_id,
            'principal': actor,
            'subject': req.subject,
            'created_at': moment,
            'expires_at': req.expires_at,
            'urgent': req.urgent,
            'priority': req.priority,
            'status': status,
            'outcome': outcome,
            'demand': {'identifier': req.demand_identifier, 'quantity': req.demand_quantity},
            'requested_quantity': req.demand_quantity,
            'allocated_quantity': total_allocated,
            'claimable_quantity': total_allocated,
            'claimable': total_allocated,
            'picked_quantity': 0,
            'released_quantity': 0,
            'preempted_quantity': 0,
            'shortage_quantity': plan.shortage,
            'shortage': {'quantity': plan.shortage, 'sources': list(plan.shortage_sources)},
            'shortages': list(plan.shortage_sources),
            'lines': [{k: v for k, v in line.items() if k != 'line_id'} for line in line_views],
            'arbitrations': arbitration_records,
            'arbitration_count': sum(len(r['transfers']) for r in arbitration_records),
            'balances': balances_after,
            'balance_snapshot': balances_after,
            'basis_summary': basis_summary,
            'expired_sweep': expired_sweep,
            'note': req.note,
            'duplicate': False,
        }
        self.store.insert_order(sql, {
            'order_id': req.order_id, 'principal': actor, 'subject': req.subject,
            'urgent': req.urgent, 'priority': req.priority, 'status': status,
            'created_at': moment, 'expires_at': req.expires_at,
            'demand_identifier': req.demand_identifier or '', 'demand_quantity': req.demand_quantity,
            'request_digest': digest, 'issued_result': encoded(response), 'updated_at': moment})
        self.store.add_event(sql, req.order_id, 'order_issued', moment, {
            'demand_quantity': req.demand_quantity, 'allocated': total_allocated,
            'shortage': plan.shortage, 'urgent': req.urgent})
        return response

    # ------------------------------------------------------------------
    # 实领确认（同确认号幂等）
    # ------------------------------------------------------------------
    def confirm_pickup(self, journal, raw, actor='warehouse', now=None):
        sql = journal.sql
        ensure_schema(sql)
        moment = self._now(now)
        confirmation = PickupConfirmation.read(raw)
        actor = key(actor or 'warehouse', 'actor')
        digest = request_digest({
            'confirmation_id': confirmation.confirmation_id, 'order_id': confirmation.order_id,
            'note': confirmation.note,
            'items': [(item.line_no, item.identifier, item.quantity) for item in confirmation.items]})

        previous = self.store.get_confirmation(sql, confirmation.confirmation_id)
        if previous is not None:
            if previous['digest'] != digest:
                raise Problem('confirmation_conflict',
                              f'确认号 {confirmation.confirmation_id} 已用于不同实领内容', 409)
            ack = json.loads(previous['ack'])
            ack['duplicate'] = True
            ack['order'] = self.order_view(journal, confirmation.order_id, moment)
            return ack

        order_row = self.store.get_order_row(sql, confirmation.order_id)
        if order_row is None:
            raise Problem('order_missing', f'补件单 {confirmation.order_id} 不存在', 404)
        if order_row['status'] in (STATUS_CANCELLED, STATUS_EXPIRED):
            raise Problem('order_closed',
                          f"补件单 {confirmation.order_id} 已{('撤单' if order_row['status'] == STATUS_CANCELLED else '超期退回')}，"
                          '未领占位已退回，不能再确认实领', 409)

        applied = []
        touched = []
        for item in confirmation.items:
            line = self.store.get_line(sql, confirmation.order_id, line_no=item.line_no,
                                       identifier=item.identifier)
            if line is None:
                raise Problem('line_missing',
                              f"补件单 {confirmation.order_id} 上找不到第 {item.line_no or item.identifier} 行", 404)
            open_qty = self._open_qty(line)
            if item.quantity > open_qty:
                raise Problem('pickup_exceeds_placeholder',
                              f"{line['identifier']} 本次实领 {item.quantity} 超过未领占位 {open_qty}", 409)
            self.store.confirm_line_pickup(sql, line['line_id'], item.quantity)
            self.store.deduct_stock(sql, line['identifier'], item.quantity, moment)
            applied.append({'line_no': line['line_no'], 'identifier': line['identifier'],
                            'quantity': item.quantity})
            touched.append(line['identifier'])

        self.store.add_event(sql, confirmation.order_id, 'pickup_confirmed', moment,
                             {'confirmation_id': confirmation.confirmation_id, 'principal': actor,
                              'items': applied, 'note': confirmation.note})
        self._refresh_status(sql, confirmation.order_id, moment)
        order_view = self.order_view(journal, confirmation.order_id, moment)
        ack = {'confirmation_id': confirmation.confirmation_id, 'order_id': confirmation.order_id,
               'duplicate': False, 'recorded_at': moment, 'principal': actor,
               'applied': applied, 'balances': self.store.balance_view(sql, sorted(set(touched))),
               'order': order_view}
        self.store.insert_confirmation(sql, {
            'confirmation_id': confirmation.confirmation_id, 'principal': actor,
            'order_id': confirmation.order_id, 'digest': digest, 'happened': moment, 'ack': ack})
        return ack

    # ------------------------------------------------------------------
    # 撤单 / 超期
    # ------------------------------------------------------------------
    def cancel(self, journal, raw, actor='reader', now=None):
        sql = journal.sql
        ensure_schema(sql)
        moment = self._now(now)
        document = as_object(raw, '撤单请求')
        order_id = key(document.get('order_id') or document.get('slip_id') or document.get('request_id')
                      or document.get('补件单号'), 'order_id', 120)
        reason = str(document.get('reason', document.get('note', '领班撤单')) or '领班撤单')[:200]
        self._sweep_expired(sql, moment)
        order_row = self.store.get_order_row(sql, order_id)
        if order_row is None:
            raise Problem('order_missing', f'补件单 {order_id} 不存在', 404)
        if order_row['status'] in (STATUS_CANCELLED, STATUS_EXPIRED):
            return {'order_id': order_id, 'duplicate': True, 'status': order_row['status'],
                    'released_quantity': 0, 'order': self.order_view(journal, order_id, moment)}
        if order_row['status'] == STATUS_PICKED:
            raise Problem('order_not_cancellable', '补件单已全部实领，不能撤单', 409)
        release = self._release_all_open(sql, order_id, moment, 'order_cancelled', f'撤单：{reason}')
        self.store.update_order_status(sql, order_id, STATUS_CANCELLED, moment)
        return {'order_id': order_id, 'duplicate': False, 'status': STATUS_CANCELLED,
                'reason': reason, **release,
                'balances_after': self.store.balance_view(sql, list(release['balances_returned'])),
                'order': self.order_view(journal, order_id, moment)}

    def expire(self, journal, raw=None, actor='system', now=None):
        sql = journal.sql
        ensure_schema(sql)
        moment = self._now(now)
        summaries = self._sweep_expired(sql, moment)
        total = sum(item['released_quantity'] for item in summaries)
        return {'at': moment, 'actor': actor, 'expired': summaries, 'released_quantity': total}

    def _sweep_expired(self, sql, moment):
        rows = sql.execute("""SELECT order_id FROM replenishment_orders
                              WHERE status IN ('issued','partial_picked')
                                AND expires_at IS NOT NULL AND expires_at <= ?
                              ORDER BY expires_at, order_id""", (moment,)).fetchall()
        summaries = []
        for row in rows:
            order_id = row['order_id']
            release = self._release_all_open(sql, order_id, moment, 'order_expired',
                                             '占位超期：未领占位退回可发余量')
            self.store.update_order_status(sql, order_id, STATUS_EXPIRED, moment)
            summaries.append({'order_id': order_id, 'expires_at': self.store.get_order_row(sql, order_id)['expires_at'],
                              **release})
        return summaries

    def _release_all_open(self, sql, order_id, moment, kind, reason):
        released_lines = []
        returned = {}
        total = 0
        for line in self.store.get_lines(sql, order_id):
            open_qty = self._open_qty(line)
            if open_qty <= 0:
                continue
            self.store.release_line(sql, line['line_id'], open_qty)
            released_lines.append({'line_no': line['line_no'], 'identifier': line['identifier'],
                                   'quantity': open_qty})
            returned[line['identifier']] = returned.get(line['identifier'], 0) + open_qty
            total += open_qty
        self.store.add_event(sql, order_id, kind, moment,
                             {'reason': reason, 'released': released_lines,
                              'released_quantity': total, 'balances_returned': returned})
        return {'released_quantity': total, 'released_lines': released_lines,
                'balances_returned': returned}

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def get(self, journal, order_id, actor=None, now=None):
        moment = self._now(now)
        self._sweep_expired(journal.sql, moment)
        return self.order_view(journal, key(order_id, 'order_id', 120), moment)

    def list_orders(self, journal, actor=None, status=None, limit=100):
        ensure_schema(journal.sql)
        rows = self.store.list_order_rows(journal.sql, principal=actor, status=status, limit=limit)
        return [{'order_id': row['order_id'], 'principal': row['principal'], 'subject': row['subject'],
                 'urgent': bool(row['urgent']), 'priority': row['priority'], 'status': row['status'],
                 'created_at': row['created_at'], 'expires_at': row['expires_at'],
                 'demand_identifier': row['demand_identifier'],
                 'demand_quantity': row['demand_quantity']} for row in rows]

    def order_view(self, journal, order_id, now=None):
        sql = journal.sql
        row = self.store.get_order_row(sql, order_id)
        if row is None:
            raise Problem('order_missing', f'补件单 {order_id} 不存在', 404)
        moment = self._now(now)
        lines = []
        for line in self.store.get_lines(sql, order_id):
            contributions = json.loads(line['contributions'] or '[]')
            meta = None
            lines.append(self._line_view(line['line_no'], line['identifier'], line['role'],
                                         line['allocated_qty'], line['picked_qty'],
                                         line['released_qty'], line['preempted_qty'],
                                         contributions, line['basis'],
                                         tuple(dict.fromkeys(c.get('basis_code', '') for c in contributions
                                                             if c.get('basis_code'))), meta,
                                         stored=line))
        events = []
        arbitrations = []
        adjustments = []
        for event in self.store.get_events(sql, order_id):
            detail = json.loads(event['detail'] or '{}')
            entry = {'kind': event['kind'], 'happened': event['happened'], 'detail': detail}
            events.append(entry)
            if event['kind'] == 'arbitration':
                arbitrations.append(detail)
            if event['kind'] == 'placeholder_preempted':
                adjustments.append(detail)
        total_allocated = sum(item['allocated_quantity'] for item in lines)
        total_picked = sum(item['picked_quantity'] for item in lines)
        total_open = sum(item['claimable_quantity'] for item in lines)
        total_released = sum(item['released_quantity'] for item in lines)
        total_preempted = sum(item['preempted_quantity'] for item in lines)
        identifiers = [item['identifier'] for item in lines]
        return {
            'order_id': row['order_id'], 'slip_id': row['order_id'], 'request_id': row['order_id'],
            'principal': row['principal'], 'subject': row['subject'],
            'created_at': row['created_at'], 'updated_at': row['updated_at'],
            'expires_at': row['expires_at'], 'urgent': bool(row['urgent']),
            'priority': row['priority'], 'status': row['status'],
            'demand': {'identifier': row['demand_identifier'] or None,
                       'quantity': row['demand_quantity']},
            'requested_quantity': row['demand_quantity'],
            'allocated_quantity': total_allocated,
            'claimable_quantity': total_open, 'claimable': total_open,
            'picked_quantity': total_picked, 'released_quantity': total_released,
            'preempted_quantity': total_preempted,
            'shortage_quantity': max(0, row['demand_quantity'] - total_allocated),
            'lines': lines, 'arbitrations': arbitrations,
            'arbitration_adjustments': adjustments, 'events': events,
            'balances': self.store.balance_view(sql, identifiers),
        }

    # ------------------------------------------------------------------
    # 视图与状态辅助
    # ------------------------------------------------------------------
    @staticmethod
    def _open_qty(line):
        return (int(line['allocated_qty']) - int(line['picked_qty'])
                - int(line['released_qty']) - int(line['preempted_qty']))

    def _line_view(self, line_no, identifier, role, allocated, picked, released, preempted,
                   contributions, basis, basis_codes, meta, stored=None):
        open_qty = max(0, int(allocated) - int(picked) - int(released) - int(preempted))
        title = getattr(meta, 'label', '') if meta is not None else ''
        reason = getattr(meta, 'reason', '') if meta is not None else ''
        return {
            'line_no': line_no,
            'identifier': identifier,
            'part_number': identifier,
            'title': title,
            'role': role,
            'basis_code': (basis_codes[0] if basis_codes else ''),
            'basis_codes': list(basis_codes),
            'basis': basis,
            'reason': basis or reason,
            'quantity': int(allocated),
            'allocated_quantity': int(allocated),
            'reserved_quantity': open_qty + int(picked),
            'claimable_quantity': open_qty,
            'claimable': open_qty,
            'open_quantity': open_qty,
            'picked_quantity': int(picked),
            'released_quantity': int(released),
            'preempted_quantity': int(preempted),
            'contributions': contributions,
        }

    def _refresh_status(self, sql, order_id, moment):
        row = self.store.get_order_row(sql, order_id)
        if row is None or row['status'] in (STATUS_CANCELLED, STATUS_EXPIRED):
            return row['status'] if row else None
        lines = self.store.get_lines(sql, order_id)
        if not lines:
            return row['status']
        open_total = sum(self._open_qty(line) for line in lines)
        picked_total = sum(int(line['picked_qty']) for line in lines)
        if open_total > 0:
            status = STATUS_PARTIAL if picked_total > 0 else STATUS_ISSUED
        elif picked_total > 0:
            status = STATUS_PICKED
        else:
            status = STATUS_REALLOCATED
        self.store.update_order_status(sql, order_id, status, moment)
        return status

    @staticmethod
    def _basis_summary(req, line_views, plan):
        summary = []
        for line in line_views:
            summary.append(f"第{line['line_no']}行 {line['identifier']} 可领 {line['claimable_quantity']} 件：{line['basis']}")
        for record in plan.arbitrations:
            moved = record['transferred'] and sum(t['units'] for t in record['transfers']) or 0
            if moved:
                summary.append(
                    f"并发仲裁：{record['identifier']} 最后批次中 {moved} 件裁定由原单腾给急修单 {req.order_id}")
            retained = [d for d in record['decisions'] if d['action'] == 'retain']
            for decision in retained:
                summary.append(f"仲裁保留：原单 {decision['order_id']} 的 {record['identifier']} "
                               f"{decision['remaining']} 件未领占位维持不动（{decision['basis_code']}）")
        if plan.shortage:
            ids = '、'.join(source['identifier'] for source in plan.shortage_sources) or '全部候选料号'
            summary.append(f"报缺：需求 {req.demand_quantity} 件，已可领 {req.demand_quantity - plan.shortage} 件，"
                           f"缺口 {plan.shortage} 件（尝试来源：{ids}）")
        if not summary:
            summary.append('无可用余量且无合格推荐来源，整单报缺')
        return summary


class ReplenishmentDesk:
    """自带台账的薄封装，便于脚本与独立测试直接使用。"""

    def __init__(self, path, settings=None, clock=None):
        from ..storage import SparesLedger
        self.ledger = SparesLedger(path)
        self.settings = settings or {}
        self.clock = clock or (lambda: int(time()))
        self.service = ReplenishmentService(self.settings, self.clock)

    def _write(self, fn):
        with self.ledger.transaction(writing=True) as journal:
            return fn(journal)

    def load_stock(self, document):
        return self._write(lambda tx: self.service.load_stock(tx, document))

    def issue(self, document, actor='reader', now=None, recommendation=()):
        return self._write(lambda tx: self.service.issue(tx, document, actor, now, recommendation))

    def confirm_pickup(self, document, actor='warehouse', now=None):
        return self._write(lambda tx: self.service.confirm_pickup(tx, document, actor, now))

    def cancel(self, document, actor='reader', now=None):
        return self._write(lambda tx: self.service.cancel(tx, document, actor, now))

    def expire(self, document=None, now=None):
        return self._write(lambda tx: self.service.expire(tx, document or {}, now=now))

    def order(self, order_id, now=None):
        return self._write(lambda tx: self.service.get(tx, order_id, now=now))

    def balances(self, identifier=None):
        return self._write(lambda tx: self.service.balances(tx, identifier))

    def list_orders(self, actor=None, status=None):
        return self._write(lambda tx: self.service.list_orders(tx, actor, status))
