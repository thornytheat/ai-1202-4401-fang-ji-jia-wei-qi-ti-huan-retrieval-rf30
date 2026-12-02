from dataclasses import dataclass, field


@dataclass(frozen=True)
class FitShortlistCandidate:
    entry: object
    match: object
    feature: object

    @property
    def part_number(self):
        return self.entry.part_number


@dataclass(frozen=True)
class FitShortlistLine:
    candidate: FitShortlistCandidate
    quantity: int
    reason: str

    def describe(self):
        spare_record = self.candidate.entry
        return {'identifier': spare_record.part_number, 'title': spare_record.description, 'source': spare_record.source,
                'district': spare_record.workshop, 'category': spare_record.machine_family, 'quantity': self.quantity,
                'reason': self.reason, 'capacity': spare_record.pieces, 'needle_gap': spare_record.jaw_opening,
                'until': spare_record.accepted_until, 'signals': self.candidate.feature.describe(),
                'retrieval': self.candidate.match.describe()}


@dataclass(frozen=True)
class FitShortlistDecision:
    lines: tuple[FitShortlistLine, ...] = ()
    status: str = 'no_match'
    reasons: dict = field(default_factory=dict)
    details: dict = field(default_factory=dict)

    def describe(self):
        return {'status': self.status, 'items': [line.describe() for line in self.lines],
                'reason_counts': self.reasons, **self.details}


@dataclass(frozen=True)
class FitShortlistDecisionInput:
    query: object
    demand: object
    at: int
    limit: int
    subject: str
    as_of_receipt: str
    events: tuple[dict, ...]
    control: dict
