from dataclasses import dataclass

from ..storage import Problem, as_object, key, many, number, whole

MEASURE = 'needle_gap'


def words(maintenance_book_row, field, default=None):
    supplied = maintenance_book_row.get(field, [] if default is None else default)
    return tuple(sorted({key(survey_value, field) for survey_value in many(supplied, field, 64)}))


@dataclass(frozen=True)
class ChangeablePartsEntry:
    part_number: str
    description: str
    fit_record: str
    source: str
    workshop: str
    machine_family: str
    usage_markers: tuple[str, ...]
    permitted_readers: tuple[str, ...]
    accepted_from: int
    accepted_until: int
    pieces: int
    jaw_opening: float
    usual_wear: float
    drawing_grade: float
    origin_marks: tuple[str, ...]
    supplier_batch: str

    @classmethod
    def read(cls, raw):
        maintenance_book_row = as_object(raw, 'catalog entry')
        opens = whole(maintenance_book_row.get('opens'), 'opens')
        closes = whole(maintenance_book_row.get('closes'), 'closes')
        if closes <= opens:
            raise Problem('invalid_window', 'entry closes must be after opens')
        return cls(
            part_number=key(maintenance_book_row.get('identifier'), 'identifier'), description=key(maintenance_book_row.get('title'), 'title', 240),
            fit_record=key(maintenance_book_row.get('detail'), 'detail', 3000), source=key(maintenance_book_row.get('source'), 'source'),
            workshop=key(maintenance_book_row.get('district'), 'district'), machine_family=key(maintenance_book_row.get('category'), 'category'),
            usage_markers=words(maintenance_book_row, 'tags'), permitted_readers=words(maintenance_book_row, 'audience', ['public']),
            accepted_from=opens, accepted_until=closes, pieces=whole(maintenance_book_row.get('capacity'), 'capacity', 0, 1_000_000),
            jaw_opening=number(maintenance_book_row.get(MEASURE), MEASURE), usual_wear=number(maintenance_book_row.get('fallback'), 'fallback'),
            drawing_grade=number(maintenance_book_row.get('quality'), 'quality', 0.0, 1.0), origin_marks=words(maintenance_book_row, 'flags'),
            supplier_batch=key(maintenance_book_row.get('partner', maintenance_book_row.get('source')), 'partner'),
        )

    @classmethod
    def from_snapshot(cls, maintenance_book_row):
        return cls(**(maintenance_book_row | {field: tuple(maintenance_book_row[field]) for field in ('usage_markers', 'permitted_readers', 'origin_marks')}))


@dataclass(frozen=True)
class ChangeablePartsChange:
    row: int
    part_number: str
    sequence: int
    entry: ChangeablePartsEntry | None
