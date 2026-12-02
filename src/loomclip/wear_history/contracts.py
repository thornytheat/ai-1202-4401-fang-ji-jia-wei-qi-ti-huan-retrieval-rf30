from dataclasses import dataclass

from ..storage import Problem, as_object, key, number, whole

LABEL = 'gap_mm'
CURRENT = 'mm'
LEGACY = '寸'


@dataclass(frozen=True)
class WearHistoryObservation:
    part_number: str
    sampled: int
    received: int
    schema: int
    unit: str
    value: float
    origin: str

    @classmethod
    def read(cls, raw):
        maintenance_book_row = as_object(raw, 'observation')
        if maintenance_book_row.get('field') != LABEL:
            raise Problem('unknown_feature', LABEL)
        sampled = whole(maintenance_book_row.get('sampled'), 'sampled')
        received = whole(maintenance_book_row.get('received'), 'received')
        if received < sampled:
            raise Problem('observation_clock_order', 'received before sampling')
        unit = key(maintenance_book_row.get('unit'), 'unit')
        schema = whole(maintenance_book_row.get('schema'), 'schema', 1, 100)
        survey_value = number(maintenance_book_row.get('value'), 'value')
        return cls(key(maintenance_book_row.get('identifier'), 'identifier'), sampled, received,
                   schema, unit, survey_value, key(maintenance_book_row.get('origin'), 'origin'))

    @property
    def unique_key(self):
        return self.part_number, self.sampled, self.received, self.schema, self.origin


@dataclass(frozen=True)
class WearHistoryFeature:
    value: float
    source: str
    age: int | None
    reason: str | None
    observations: tuple[tuple[str, int], ...] = ()

    def describe(self):
        return {'field': LABEL, 'value': self.value, 'unit': CURRENT, 'source': self.source,
                'age': self.age, 'reason': self.reason, 'observations': self.observations}
