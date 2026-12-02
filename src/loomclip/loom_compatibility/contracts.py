from dataclasses import dataclass

from ..storage import Problem, as_object, key, many, number, whole


@dataclass(frozen=True)
class LoomCompatibilityGate:
    selector: str
    subject: str
    kind: str
    accepted_from: int
    accepted_until: int
    reason: str

    @classmethod
    def read(cls, raw):
        maintenance_book_row = as_object(raw, 'restriction')
        selector = maintenance_book_row.get('selector')
        kind = maintenance_book_row.get('kind')
        if selector not in ('identifier', 'source', 'district', 'category', 'audience'):
            raise Problem('unknown_selector', 'restriction selector is not recognized')
        if (kind not in ('suspend', 'allow') or (selector == 'audience') != (kind == 'allow')):
            raise Problem('unknown_rule', 'allow rules require audience and suspension requires a catalog selector')
        opens = whole(maintenance_book_row.get('opens'), 'opens')
        closes = whole(maintenance_book_row.get('closes'), 'closes')
        if opens >= closes:
            raise Problem('invalid_window', 'restriction must have a positive interval')
        return cls(selector, key(maintenance_book_row.get('subject'), 'subject'), kind, opens, closes,
                   key(maintenance_book_row.get('reason'), 'reason'))


@dataclass(frozen=True)
class LoomCompatibilityDemand:
    workshop: str | None
    machine_family: str | None
    amount: int
    jaw_opening: float | None
    actor: str

    @classmethod
    def read(cls, raw, mechanic):
        district = key(raw['district'], 'district') if 'district' in raw else None
        category = key(raw['category'], 'category') if 'category' in raw else None
        amount = whole(raw.get('amount', 1), 'amount', 1, 100_000)
        measure = number(raw['needle_gap'], 'needle_gap') if 'needle_gap' in raw else None
        return cls(district, category, amount, measure, mechanic)


@dataclass(frozen=True)
class LoomCompatibilityReview:
    accepted: tuple
    reasons: dict[str, int]
    edition: dict
