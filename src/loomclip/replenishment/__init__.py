"""夹纬器停机补件单：按余量可领、占位/实领/退回、合格凑量与并发仲裁。"""

from .allocation import (Claim, IssuePlan, LinePlan, Source, adjudicate, allocate_free,
                        build_sources, plan_issue)
from .contracts import (ACTIVE_STATUSES, Candidate, PickupConfirmation, PickupItem,
                        ReplenishmentRequest, STATUS_CANCELLED, STATUS_EXPIRED, STATUS_ISSUED,
                        STATUS_PARTIAL, STATUS_PICKED, STATUS_REALLOCATED, STATUS_SHORT)
from .service import ReplenishmentDesk, ReplenishmentService

__all__ = [
    'ReplenishmentService', 'ReplenishmentDesk', 'ReplenishmentRequest', 'PickupConfirmation',
    'PickupItem', 'Candidate', 'Claim', 'IssuePlan', 'LinePlan', 'Source',
    'plan_issue', 'build_sources', 'allocate_free', 'adjudicate',
    'STATUS_ISSUED', 'STATUS_PARTIAL', 'STATUS_PICKED', 'STATUS_CANCELLED',
    'STATUS_EXPIRED', 'STATUS_REALLOCATED', 'STATUS_SHORT', 'ACTIVE_STATUSES',
]

# 命名别名，方便按“补件单服务”的不同习惯导入。
ReplenishmentSlipService = ReplenishmentService
ReplenishmentOrderService = ReplenishmentService
ReplenishmentSlip = ReplenishmentDesk
