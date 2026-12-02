"""``loomclip.replenishment_slip.service`` 兼容入口。"""

from ..replenishment.service import ReplenishmentDesk, ReplenishmentService

ReplenishmentSlipService = ReplenishmentService
ReplenishmentSlipDesk = ReplenishmentDesk

__all__ = ['ReplenishmentService', 'ReplenishmentDesk',
           'ReplenishmentSlipService', 'ReplenishmentSlipDesk']
