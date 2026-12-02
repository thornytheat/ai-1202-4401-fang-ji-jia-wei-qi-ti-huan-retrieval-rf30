"""余量分配与并发仲裁的纯规则（不接触数据库与时钟之外的状态）。

分配顺序：

1. 主料号按当前可发余量直接占位（``direct_balance``）；
2. 缺口按“合格推荐料号”顺序（显式推荐 → 检索准入与兼容校核后的推荐）凑量
   （``qualified_recommendation``）；
3. 免费余量耗尽仍有缺口时，若新单是急修，系统对同一料号上**已签发未实领**的
   占位按确定性强弱规则裁定：弱占位腾给急修（``arbitration_transfer``），
   受保护的原单保留（``retain_original_hold``）；
4. 所有来源与仲裁都无法凑齐的数量记为缺口（``shortage_uncovered``）。

平局一律按标识/序号稳定打破，保证同一输入在任意线程调度下结论一致。
"""

from dataclasses import dataclass, field

from .contracts import (BASIS_DIRECT, BASIS_SHORTAGE, BASIS_SUBSTITUTE, BASIS_TRANSFER,
                       ROLE_DIRECT, ROLE_SUBSTITUTE, ROLE_TRANSFER, VERDICT_RETAIN,
                       VERDICT_TRANSFER, Candidate)


@dataclass(frozen=True)
class Source:
    identifier: str
    role: str
    basis_code: str
    label: str = ''
    reason: str = ''


@dataclass
class Contribution:
    kind: str
    quantity: int
    basis_code: str
    basis: str
    ref_order_id: str | None = None
    ref_line_no: int | None = None


@dataclass
class LinePlan:
    identifier: str
    contributions: list[Contribution] = field(default_factory=list)

    @property
    def allocated(self):
        return sum(item.quantity for item in self.contributions)

    @property
    def role(self):
        kinds = {item.basis_code for item in self.contributions}
        if BASIS_DIRECT in kinds:
            return ROLE_DIRECT
        if BASIS_TRANSFER in kinds:
            return ROLE_TRANSFER
        return ROLE_SUBSTITUTE

    def basis_text(self):
        return '；'.join(item.basis for item in self.contributions)

    def basis_codes(self):
        return tuple(dict.fromkeys(item.basis_code for item in self.contributions))


@dataclass(frozen=True)
class Claim:
    order_id: str
    line_no: int
    identifier: str
    remaining: int
    principal: str
    urgent: bool
    priority: int
    created_at: int
    expires_at: int | None

    @classmethod
    def from_row(cls, row):
        return cls(order_id=row['order_id'], line_no=int(row['line_no']), identifier=row['identifier'],
                   remaining=int(row['remaining']), principal=row['principal'],
                   urgent=bool(row['urgent']), priority=int(row['priority']),
                   created_at=int(row['created_at']),
                   expires_at=None if row['expires_at'] is None else int(row['expires_at']))

    def ranking_key(self):
        # 最弱占位先被裁定腾挪：普通单先于急修单、低优先级先于高优先级、
        # 更早签发且剩余有效期更长的“留得太早”占位先于新近占位。
        return (1 if self.urgent else 0, self.priority, self.created_at,
                self.expires_at if self.expires_at is not None else 10**12,
                self.order_id, self.line_no)


@dataclass(frozen=True)
class BuyerPosture:
    order_id: str
    urgent: bool
    priority: int
    now: int
    protection_window: int


def build_sources(demand_identifier, explicit_candidates, recommendation):
    """组装有序料号来源；同一料号只出现一次，保留最先确立的角色。"""
    sources = []
    seen = set()
    if demand_identifier:
        sources.append(Source(demand_identifier, ROLE_DIRECT, BASIS_DIRECT,
                              label=demand_identifier, reason='申请的单一料号'))
        seen.add(demand_identifier)
    for candidate in tuple(explicit_candidates) + tuple(recommendation or ()):
        if not isinstance(candidate, Candidate):
            candidate = Candidate(identifier=str(candidate))
        if not candidate.qualified or candidate.identifier in seen:
            continue
        label = candidate.title or candidate.identifier
        reason = candidate.reason or ('检索准入与尺寸兼容校核通过的合格推荐料号'
                                      if candidate.source == 'search' else '登记为合格推荐料号')
        sources.append(Source(candidate.identifier, ROLE_SUBSTITUTE, BASIS_SUBSTITUTE,
                              label=label, reason=reason))
        seen.add(candidate.identifier)
    return tuple(sources)


def allocate_free(need, sources, balances):
    """只用各料号当前可发余量（已扣除全部未领占位）做第一轮分配。"""
    plans = {}
    order = []
    remaining = int(need)
    for source in sources:
        if remaining <= 0:
            break
        balance = balances.get(source.identifier) or {'available': 0, 'on_hand': 0, 'reserved': 0}
        free = max(0, int(balance.get('available', 0)))
        take = min(remaining, free)
        if take <= 0:
            continue
        if source.role == ROLE_DIRECT:
            basis = (f"主料号 {source.identifier} 当前可发余量 {free} 件（账面 {balance.get('on_hand', 0)}、"
                     f"已占位 {balance.get('reserved', 0)}），按申请数量占位 {take} 件")
            contribution = Contribution(BASIS_DIRECT, take, BASIS_DIRECT, basis)
        else:
            basis = (f"主料号余量不足，启用合格推荐料号 {source.identifier}（{source.label}；{source.reason}）"
                     f"，其可发余量 {free} 件，凑量 {take} 件")
            contribution = Contribution(BASIS_SUBSTITUTE, take, BASIS_SUBSTITUTE, basis)
        plans[source.identifier] = LinePlan(source.identifier, [contribution])
        order.append(source.identifier)
        remaining -= take
    return plans, order, remaining


def adjudicate(buyer, identifier, gap, claims):
    """对同一料号上的既有未领占位做并发仲裁，返回逐笔裁定与腾挪方案。"""
    evaluations = []
    transfers = []
    left = int(gap)
    ranked = sorted(claims, key=Claim.ranking_key)
    for claim in ranked:
        eligible, code, reason = _eligibility(buyer, claim)
        units = 0
        action = 'retain'
        if eligible and left > 0 and claim.remaining > 0:
            units = min(left, claim.remaining)
            left -= units
            action = 'transfer'
            transfers.append({'identifier': identifier, 'units': units,
                              'victim_order_id': claim.order_id, 'victim_line_no': claim.line_no,
                              'victim_principal': claim.principal, 'victim_urgent': claim.urgent,
                              'victim_priority': claim.priority, 'victim_created_at': claim.created_at,
                              'victim_expires_at': claim.expires_at})
            reason = (f"新单 {buyer.order_id} 为急修（优先级 {buyer.priority}），原单 {claim.order_id}"
                      f"{'也是急修但优先级较低' if claim.urgent else '为普通补件单'}，"
                      f"裁定将其 {identifier} 未领占位 {units} 件腾给急修单")
        elif eligible and left <= 0:
            code = 'contention_gap_already_closed'
            reason = '本料号缺口已由裁定腾挪补齐，其余原单占位维持不动'
        evaluations.append({
            'order_id': claim.order_id, 'line_no': claim.line_no, 'principal': claim.principal,
            'remaining': claim.remaining, 'urgent': claim.urgent, 'priority': claim.priority,
            'created_at': claim.created_at, 'expires_at': claim.expires_at,
            'eligible': eligible, 'action': action, 'units': units,
            'basis_code': code, 'basis': reason,
        })
    record = {
        'at': buyer.now, 'identifier': identifier, 'gap': int(gap),
        'transferred': int(gap - left), 'residual': left,
        'buyer_order_id': buyer.order_id, 'buyer_urgent': buyer.urgent,
        'buyer_priority': buyer.priority,
        'decisions': evaluations, 'transfers': transfers,
    }
    return record, left


def _eligibility(buyer, claim):
    if not buyer.urgent:
        return False, 'non_urgent_hold_retained', '新单非急修，无权动用原单已签发未领占位，原单照旧保留'
    if claim.urgent and buyer.priority <= claim.priority:
        return False, 'urgent_claim_stronger_retained', (
            f"原单 {claim.order_id} 同为急修且优先级 {claim.priority} 不低于本单 {buyer.priority}，"
            '按优先级与先签发顺序，未领件留在原单')
    if (claim.expires_at is not None
            and claim.expires_at - buyer.now <= buyer.protection_window):
        return False, 'imminent_pickup_protected', (
            f"原单 {claim.order_id} 占位距超期/到库领取不足 {buyer.protection_window} 秒，"
            '保留占位以免机修领班到库扑空')
    return True, 'urgent_repair_preempts_hold', '急修需求优先于普通在途占位'


def plan_issue(req, recommendation, balances, claims_by_identifier, protection_window):
    """完整签发规划：免费分配 + 并发仲裁 + 缺口核算。"""
    sources = build_sources(req.demand_identifier, req.candidates, recommendation)
    plans, order, residual = allocate_free(req.demand_quantity, sources, balances)
    arbitrations = []
    buyer = BuyerPosture(req.order_id, req.urgent, req.priority, req.created_at, protection_window)

    if residual > 0:
        for source in sources:
            if residual <= 0:
                break
            claims = claims_by_identifier.get(source.identifier, ())
            if not claims:
                continue
            record, residual = adjudicate(buyer, source.identifier, residual, claims)
            if record['transfers'] or record['decisions']:
                arbitrations.append(record)
            for transfer in record['transfers']:
                identifier = transfer['identifier']
                plan = plans.get(identifier)
                if plan is None:
                    plan = LinePlan(identifier, [])
                    plans[identifier] = plan
                    order.append(identifier)
                basis = (f"并发争用最后一批 {identifier}：系统裁定原单 {transfer['victim_order_id']} "
                         f"第 {transfer['victim_line_no']} 行的未领占位 {transfer['units']} 件"
                         f"{'（急修优先级更低）' if transfer['victim_urgent'] else '（普通补件）'}"
                         '腾给本急修单')
                plan.contributions.append(Contribution(BASIS_TRANSFER, transfer['units'],
                                                        BASIS_TRANSFER, basis,
                                                        ref_order_id=transfer['victim_order_id'],
                                                        ref_line_no=transfer['victim_line_no']))
    # 按来源顺序输出行；仲裁新增的料号插入到其来源位置（order 已按追加顺序维护）。
    lines = [plans[identifier] for identifier in order if identifier in plans and plans[identifier].allocated > 0]
    shortage = max(0, req.demand_quantity - sum(line.allocated for line in lines))
    shortage_reasons = []
    if shortage:
        for source in sources:
            balance = balances.get(source.identifier) or {'available': 0}
            shortage_reasons.append({
                'identifier': source.identifier, 'role': source.role,
                'available_now': max(0, int(balance.get('available', 0))),
                'reason': ('该料号可发余量与合格推荐来源均已用尽，且无可以裁定腾挪的未领占位'
                           if not arbitrations else '合格来源与仲裁腾挪后仍不足'),
            })
    return IssuePlan(tuple(lines), shortage, tuple(arbitrations), tuple(sources), tuple(shortage_reasons))


@dataclass(frozen=True)
class IssuePlan:
    lines: tuple[LinePlan, ...]
    shortage: int
    arbitrations: tuple[dict, ...]
    sources: tuple[Source, ...]
    shortage_sources: tuple[dict, ...]
