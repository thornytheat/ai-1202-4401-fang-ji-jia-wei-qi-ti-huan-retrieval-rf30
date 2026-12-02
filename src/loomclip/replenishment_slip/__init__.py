"""补件单（余量分配与并发仲裁）的命名兼容包。

主实现位于 :mod:`loomclip.replenishment`；本包按“补件单 = replenishment slip”
的命名习惯再导出同一套服务与契约，不引入第二份状态。
"""

from ..replenishment import (Candidate, PickupConfirmation, PickupItem,
                            ReplenishmentDesk, ReplenishmentRequest,
                            ReplenishmentService)
from ..replenishment.allocation import (Claim, IssuePlan, LinePlan, Source,
                                       adjudicate, allocate_free, build_sources,
                                       plan_issue)
from ..replenishment.contracts import (ACTIVE_STATUSES, STATUS_CANCELLED,
                                       STATUS_EXPIRED, STATUS_ISSUED, STATUS_PARTIAL,
                                       STATUS_PICKED, STATUS_REALLOCATED, STATUS_SHORT)

ReplenishmentSlipService = ReplenishmentService
ReplenishmentSlipDesk = ReplenishmentDesk
ReplenishmentSlipRequest = ReplenishmentRequest

__all__ = [
    'ReplenishmentService', 'ReplenishmentDesk', 'ReplenishmentSlipService',
    'ReplenishmentSlipDesk', 'ReplenishmentRequest', 'ReplenishmentSlipRequest',
    'PickupConfirmation', 'PickupItem', 'Candidate', 'Claim', 'IssuePlan', 'LinePlan',
    'Source', 'plan_issue', 'build_sources', 'allocate_free', 'adjudicate',
    'STATUS_ISSUED', 'STATUS_PARTIAL', 'STATUS_PICKED', 'STATUS_CANCELLED',
    'STATUS_EXPIRED', 'STATUS_REALLOCATED', 'STATUS_SHORT', 'ACTIVE_STATUSES',
]
