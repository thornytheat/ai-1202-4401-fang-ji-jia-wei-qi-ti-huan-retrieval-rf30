from collections import defaultdict
from dataclasses import asdict

from ..storage import Problem, as_object, key, many, whole
from .contracts import ChangeablePartsChange, ChangeablePartsEntry


def change_feed(maintenance_book_rows):
    accepted = defaultdict(list)
    worksheet_rejects = []
    for line, raw in enumerate(many(maintenance_book_rows, 'changes'), 1):
        try:
            maintenance_book_row = as_object(raw, 'change')
            spare_reference = key(maintenance_book_row.get('identifier'), 'identifier')
            operation = maintenance_book_row.get('operation')
            sequence = whole(maintenance_book_row.get('sequence'), 'sequence', 1)
            if operation not in ('upsert', 'withdraw'):
                raise Problem('bad_operation', 'use upsert or withdraw')
            spare = ChangeablePartsEntry.read(maintenance_book_row) if operation == 'upsert' else None
            accepted[spare_reference].append(ChangeablePartsChange(line, spare_reference, sequence, spare))
        except Problem as error:
            worksheet_rejects.append({'row': line, 'reason': error.code})
    return accepted, worksheet_rejects


def consolidate(maintenance_book_rows, maintenance_book_previous):
    accepted, worksheet_rejects = change_feed(maintenance_book_rows)
    merged = {spare_reference: dict(state) for spare_reference, state in maintenance_book_previous.items()}
    applied = []
    for spare_reference, changes in sorted(accepted.items()):
        sequence = max(change.sequence for change in changes)
        latest = [change for change in changes if change.sequence == sequence]
        if any(change.entry != latest[0].entry for change in latest[1:]):
            worksheet_rejects.extend({'row': change.row, 'reason': 'conflicting_change'} for change in latest)
            continue
        winner = latest[0]
        next_version = {'sequence': sequence, 'entry': asdict(winner.entry) if winner.entry else None}
        old = merged.get(spare_reference)
        if old and sequence <= old['sequence']:
            same = ChangeablePartsEntry.from_snapshot(old['entry']) if old['entry'] is not None else None
            if sequence != old['sequence'] or same != winner.entry:
                worksheet_rejects.append({'row': winner.row, 'reason': 'stale_row_sequence'})
            continue
        merged[spare_reference] = next_version
        applied.append(spare_reference)
    return merged, sorted(worksheet_rejects, key=lambda rejection: rejection['row']), applied


def restore_heads(prior, latest):
    restored = {}
    for spare_reference in sorted(prior.keys() | latest.keys()):
        present = latest.get(spare_reference, {'sequence': 0, 'entry': None})
        historical = prior.get(spare_reference, {'sequence': 0, 'entry': None})
        # Feed sequence is monotone even when the visible content is restored.
        restored[spare_reference] = {'sequence': max(present['sequence'], historical['sequence']),
                                'entry': historical['entry']}
    return restored


def visible_entries(maintenance_book_version):
    source = maintenance_book_version.value or {}
    return tuple(ChangeablePartsEntry.from_snapshot(item['entry']) for _, item in sorted(source.items()) if item['entry'] is not None)
