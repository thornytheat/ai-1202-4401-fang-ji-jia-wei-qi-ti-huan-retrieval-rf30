"""补件单（停机补件）余量分配与并发仲裁契约。

业务口径（见 docs/REPLENISHMENT.md）：

* 补件单从夹纬器停机补件检索入口发起，按仓库当前**可发余量**出可领数量；
* 签发即建立未领占位，占位立即占用可发余量；
* 仓库确认实领后立即扣减账面库存并核销对应占位，同一确认号重试只生效一次；
* 撤单或超期只把**未领**的占位退回可发余量，已实领部分不回退；
* 单一料号不足时按合格推荐料号顺序凑量，仍不足则报缺；
* 两张单并发争最后一批件时，由仲裁规则裁定未领占位留在原单还是腾给急修，
  每张补件结果都写清可领数量与依据。
"""

from dataclasses import dataclass, field
from itertools import count
import uuid

from ..storage import Problem, as_object, key, whole

# 补件单生命周期状态。
STATUS_ISSUED = 'issued'          # 已签发，存在未领占位
STATUS_PARTIAL = 'partial_picked'  # 部分实领，仍有未领占位
STATUS_PICKED = 'picked'          # 应领部分全部实领完毕
STATUS_CANCELLED = 'cancelled'   # 撤单：未领占位已退回
STATUS_EXPIRED = 'expired'        # 超期：未领占位已退回
STATUS_REALLOCATED = 'reallocated'  # 未领占位经仲裁全部腾给急修
STATUS_SHORT = 'short'              # 所有来源都凑不齐，整单仅作报缺记录

ACTIVE_STATUSES = (STATUS_ISSUED, STATUS_PARTIAL)
TERMINAL_STATUSES = (STATUS_CANCELLED, STATUS_EXPIRED, STATUS_PICKED, STATUS_REALLOCATED, STATUS_SHORT)

# 行的来源角色与稳定依据码。
ROLE_DIRECT = 'direct'
ROLE_SUBSTITUTE = 'qualified_substitute'
ROLE_TRANSFER = 'arbitrated_transfer'

BASIS_DIRECT = 'direct_balance'
BASIS_SUBSTITUTE = 'qualified_recommendation'
BASIS_TRANSFER = 'arbitration_transfer'
BASIS_SHORTAGE = 'shortage_uncovered'

# 仲裁结论码。
VERDICT_TRANSFER = 'transfer_to_urgent'
VERDICT_RETAIN = 'retain_original_hold'


def _first(raw, names, default=None):
    for name in names:
        if name in raw and raw[name] is not None:
            return raw[name]
    return default


def _truthy(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ('1', 'true', 'yes', 'y', 'rush', 'urgent', '急修', '是')
    return bool(value)


_CONFIRMATION_SEQ = count(1)


def generate_confirmation_id(now):
    return f'CFM-{int(now)}-{next(_CONFIRMATION_SEQ):04d}-{uuid.uuid4().hex[:6]}'


@dataclass(frozen=True)
class Candidate:
    """一个合格候选料号（主料号或合格推荐料号）。"""

    identifier: str
    rank: int = 0
    role: str = ROLE_SUBSTITUTE
    source: str = ''
    title: str = ''
    reason: str = ''
    qualified: bool = True

    def describe(self):
        return {'identifier': self.identifier, 'rank': self.rank, 'role': self.role,
                'source': self.source, 'title': self.title, 'reason': self.reason,
                'qualified': self.qualified}


@dataclass(frozen=True)
class ReplenishmentRequest:
    order_id: str
    subject: str
    demand_identifier: str | None
    demand_quantity: int
    urgent: bool
    priority: int
    created_at: int
    expires_at: int | None
    candidates: tuple[Candidate, ...]
    search: dict | None
    note: str

    def digest_view(self):
        return {
            'order_id': self.order_id,
            'subject': self.subject,
            'demand_identifier': self.demand_identifier,
            'demand_quantity': self.demand_quantity,
            'urgent': self.urgent,
            'priority': self.priority,
            'expires_at': self.expires_at,
            'candidates': [c.describe() for c in self.candidates],
            'search': self.search,
            'note': self.note,
        }

    @classmethod
    def read(cls, raw, actor, now, settings, id_generator=None):
        document = as_object(raw, '补件单请求')
        actor = key(actor or 'reader', 'actor')
        max_quantity = whole(settings.get('replenish_max_quantity', 100_000), 'replenish_max_quantity', 1)
        hold_ttl = whole(settings.get('replenish_hold_ttl', 1800), 'replenish_hold_ttl', 0, 10**9)
        urgent_threshold = whole(settings.get('urgent_priority_threshold', 10), 'urgent_priority_threshold', 0, 1000)

        supplied_id = _first(document, ('order_id', 'slip_id', 'replenishment_id', 'order_no',
                                        'request_id', '补件单号', '单号'))
        if supplied_id is None or (isinstance(supplied_id, str) and not supplied_id.strip()):
            if id_generator is None:
                from .store import generate_order_id
                id_generator = generate_order_id
            order_id = id_generator(now)
        else:
            order_id = key(supplied_id, 'order_id', 120)

        subject = key(_first(document, ('subject', 'work_order', 'workorder', 'machine', '工单', '业务'),
                             order_id), 'subject', 240)

        demand_identifier = _first(document, ('identifier', 'part_number', 'material', 'primary',
                                             'wanted', 'part', '料号', '主料号'))
        quantity_raw = _first(document, ('quantity', 'amount', 'requested_quantity', 'need', 'qty',
                                         'pieces', '数量', '需求数量'))
        # 兼容以明细行表达的补件单：取首行作为单一主料号需求，其余行作为显式候选。
        explicit_items = _first(document, ('items', 'lines', 'order_items', 'details', '明细', '补件明细'))
        extra_item_candidates = []
        if isinstance(explicit_items, list) and explicit_items:
            first_row = explicit_items[0] if isinstance(explicit_items[0], dict) else None
            if first_row is not None:
                if demand_identifier is None:
                    demand_identifier = _first(first_row, ('identifier', 'part_number', 'material', '料号'))
                if quantity_raw is None:
                    quantity_raw = _first(first_row, ('quantity', 'amount', 'requested_quantity',
                                                     'qty', '数量'))
            for index, row in enumerate(explicit_items[1:]):
                if isinstance(row, dict):
                    extra_id = _first(row, ('identifier', 'part_number', 'material', '料号'))
                    if extra_id:
                        extra_item_candidates.append(Candidate(
                            identifier=key(extra_id, f'items[{index + 1}].identifier', 120),
                            rank=len(extra_item_candidates), role=ROLE_SUBSTITUTE,
                            reason='补件单明细行指定料号'))
        if demand_identifier is not None:
            demand_identifier = key(demand_identifier, 'identifier', 120)

        demand_quantity = whole(quantity_raw if quantity_raw is not None else 1, 'quantity', 1, max_quantity)

        urgent = _truthy(_first(document, ('urgent', 'emergency', 'rush', 'is_urgent', 'urgent_repair',
                                           '急修', '加急'), False))
        priority_raw = _first(document, ('priority', 'level', 'urgency_level', '优先级'))
        priority = whole(priority_raw if priority_raw is not None else (urgent_threshold if urgent else 0),
                         'priority', 0, 1000)
        if priority >= urgent_threshold:
            urgent = True

        expires_at = cls._read_expiry(document, now, hold_ttl)

        candidates = cls._read_candidates(document)
        if extra_item_candidates:
            seen = {c.identifier for c in candidates}
            candidates = candidates + tuple(c for c in extra_item_candidates if c.identifier not in seen)
        search = cls._read_search(document, demand_quantity, now)
        if demand_identifier is None and search is None and not candidates:
            raise Problem('demand_required', '补件单必须给出单一料号、检索条件或合格推荐料号', 422)

        note_value = _first(document, ('note', 'reason', 'remark', '备注'))
        note = key(note_value, 'note', 400) if note_value else ''
        return cls(order_id=order_id, subject=subject, demand_identifier=demand_identifier,
                   demand_quantity=demand_quantity, urgent=urgent, priority=priority, created_at=now,
                   expires_at=expires_at, candidates=candidates, search=search, note=note)

    @staticmethod
    def _read_expiry(document, now, hold_ttl):
        if _truthy(document.get('no_expiry', False)):
            return None
        absolute = _first(document, ('expires_at', 'expire_at', 'expiry_at', 'deadline', '超期时刻'))
        if absolute is not None:
            expires_at = whole(absolute, 'expires_at', 1, 10**12)
            if expires_at <= now:
                raise Problem('invalid_expiry', '占位超期时刻必须晚于当前时刻', 422)
            return expires_at
        ttl = _first(document, ('hold_ttl', 'ttl', 'valid_seconds', '占位有效期'))
        if ttl is not None:
            seconds = whole(ttl, 'hold_ttl', 0, 10**9)
            return now + seconds if seconds > 0 else None
        if hold_ttl > 0:
            return now + hold_ttl
        return None

    @staticmethod
    def _read_candidates(document):
        raw = _first(document, ('recommendations', 'candidates', 'alternatives', 'qualified_parts',
                                '推荐料号', '合格推荐'))
        if raw is None:
            return ()
        if not isinstance(raw, list) or len(raw) > 64:
            raise Problem('invalid_candidates', '推荐料号必须是至多 64 项的数组', 422)
        candidates = []
        seen = set()
        for index, item in enumerate(raw):
            if isinstance(item, str):
                identifier = key(item, f'candidates[{index}]', 120)
                qualified = True
                reason = title = source = ''
            elif isinstance(item, dict):
                identifier = key(_first(item, ('identifier', 'part_number', 'material', '料号')),
                                 f'candidates[{index}].identifier', 120)
                qualified = _truthy(item.get('qualified', True))
                reason = str(item.get('reason', item.get('basis', '')) or '')[:200]
                title = str(item.get('title', '') or '')[:240]
                source = str(item.get('source', '') or '')[:120]
            else:
                raise Problem('invalid_candidate', f'candidates[{index}] must be a string or object', 422)
            if identifier in seen:
                continue
            seen.add(identifier)
            candidates.append(Candidate(identifier=identifier, rank=len(candidates),
                                        role=ROLE_SUBSTITUTE, source=source, title=title,
                                        reason=reason, qualified=qualified))
        return tuple(candidates)

    @staticmethod
    def _read_search(document, demand_quantity, now):
        nested = document.get('query')
        if isinstance(nested, dict):
            search = dict(nested)
        elif document.get('text') is not None or document.get('q') is not None or document.get('query_text') is not None:
            text = _first(document, ('text', 'q', 'query_text', 'query', '查询', '检索词'))
            search = {'text': text}
            for source_name, target in (('scope', 'scope'), ('district', 'district'),
                                        ('category', 'category'), ('needle_gap', 'needle_gap'),
                                        ('at', 'at'), ('limit', 'limit'), ('subject', 'subject'),
                                        ('from_request', 'from_request'), ('experiment', 'experiment')):
                if source_name in document and document[source_name] is not None:
                    search[target] = document[source_name]
            if 'amount' not in search:
                search['amount'] = demand_quantity
        else:
            return None
        text = search.get('text')
        if not isinstance(text, str) or not text.strip():
            raise Problem('invalid_search', '检索条件缺少 text 查询词', 422)
        if 'at' in search:
            search['at'] = whole(search['at'], 'at', 0, now if now > 0 else 10**12)
        return search


@dataclass(frozen=True)
class PickupItem:
    identifier: str | None
    line_no: int | None
    quantity: int


@dataclass(frozen=True)
class PickupConfirmation:
    confirmation_id: str
    order_id: str
    items: tuple[PickupItem, ...]
    note: str

    @classmethod
    def read(cls, raw):
        document = as_object(raw, '实领确认')
        supplied_confirmation = _first(document, ('confirmation_id', 'confirm_id', 'action_id',
                                                   'pickup_id', 'receipt_id', '确认号'))
        if supplied_confirmation is None or (isinstance(supplied_confirmation, str)
                                              and not supplied_confirmation.strip()):
            confirmation_id = generate_confirmation_id(0)
        else:
            confirmation_id = key(supplied_confirmation, 'confirmation_id', 120)
        order_id = key(_first(document, ('order_id', 'slip_id', 'replenishment_id', 'order_no',
                                         'request_id', '补件单号')), 'order_id', 120)
        items_raw = _first(document, ('items', 'lines', 'pickups', '实领明细'))
        items = []
        if items_raw is None:
            identifier = _first(document, ('identifier', 'part_number', 'material', '料号'))
            quantity = whole(_first(document, ('quantity', 'amount', 'picked_quantity', 'qty', '数量'), 1),
                             'quantity', 1, 100_000)
            line_no = document.get('line_no') or document.get('line')
            line_no = whole(line_no, 'line_no', 1) if line_no is not None else None
            items.append(PickupItem(key(identifier, 'identifier', 120) if identifier is not None else None,
                                    line_no, quantity))
        else:
            if not isinstance(items_raw, list) or not items_raw or len(items_raw) > 64:
                raise Problem('invalid_pickup_items', '实领明细必须是非空数组（至多 64 行）', 422)
            for index, row in enumerate(items_raw):
                if not isinstance(row, dict):
                    raise Problem('invalid_pickup_item', f'items[{index}] must be an object', 422)
                identifier = _first(row, ('identifier', 'part_number', 'material', '料号'))
                line_no = row.get('line_no') or row.get('line')
                quantity = whole(_first(row, ('quantity', 'amount', 'picked_quantity', 'qty', '数量'), 1),
                                 'quantity', 1, 100_000)
                items.append(PickupItem(key(identifier, 'identifier', 120) if identifier is not None else None,
                                         whole(line_no, 'line_no', 1) if line_no is not None else None, quantity))
        return cls(confirmation_id=confirmation_id, order_id=order_id, items=tuple(items),
                   note=str(document.get('note', '') or '')[:400])
