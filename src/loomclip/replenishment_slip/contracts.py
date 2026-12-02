"""``loomclip.replenishment_slip.contracts`` 兼容入口。"""

from ..replenishment.contracts import (ACTIVE_STATUSES, Candidate, PickupConfirmation,
                                      PickupItem, ReplenishmentRequest,
                                      STATUS_CANCELLED, STATUS_EXPIRED, STATUS_ISSUED,
                                      STATUS_PARTIAL, STATUS_PICKED, STATUS_REALLOCATED,
                                      STATUS_SHORT)

ReplenishmentSlipRequest = ReplenishmentRequest

__all__ = ['ReplenishmentRequest', 'ReplenishmentSlipRequest', 'PickupConfirmation',
           'PickupItem', 'Candidate', 'ACTIVE_STATUSES', 'STATUS_ISSUED', 'STATUS_PARTIAL',
           'STATUS_PICKED', 'STATUS_CANCELLED', 'STATUS_EXPIRED', 'STATUS_REALLOCATED',
           'STATUS_SHORT']
