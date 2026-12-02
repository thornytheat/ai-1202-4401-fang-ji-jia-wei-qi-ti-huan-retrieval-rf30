from ..read_catalog import SnapshotReaders
from ..storage import Problem, key, whole
from .changes import consolidate, restore_heads, visible_entries


class ChangeablePartsCatalog:
    def __init__(self):
        self.snapshots = SnapshotReaders(visible_entries)

    def stage(self, maintenance_book_transaction, worksheet_form):
        spare_reference = key(worksheet_form.get('draft'), 'draft')
        expected = whole(worksheet_form.get('expected_generation'), 'expected_generation')
        maintenance_book_rows = worksheet_form.get('changes')
        head = maintenance_book_transaction.edition('catalog')
        base = maintenance_book_transaction.edition('catalog', generation=expected)
        if expected and not base.generation:
            raise Problem('unknown_generation', str(expected), 404)
        prepared, refused, updates = consolidate(maintenance_book_rows, base.value or {})
        existing = None
        try:
            existing = maintenance_book_transaction.prepared(spare_reference)
        except Problem as error:
            if error.code != 'draft_missing':
                raise
        proposal_result = {'snapshot': prepared, 'refused': refused, 'updates': updates}
        if expected != head.generation and existing is None:
            raise Problem('stale_generation', f'catalog head is {head.generation}', 409)
        maintenance_book_transaction.draft(spare_reference, expected, proposal_result)
        return {'draft': spare_reference, 'base': expected, 'updated': updates, 'rejected': refused}

    def publish(self, maintenance_book_transaction, worksheet_form):
        spare_reference = key(worksheet_form.get('draft'), 'draft')
        effective = whole(worksheet_form.get('effective_at'), 'effective_at')
        base, draft, published = maintenance_book_transaction.prepared(spare_reference)
        if published is not None:
            maintenance_book_edition = maintenance_book_transaction.edition('catalog', generation=published)
            if effective != maintenance_book_edition.starts:
                raise Problem('publication_conflict', spare_reference, 409)
            return {'draft': spare_reference, 'edition': maintenance_book_edition.marker}
        if not draft['updates']:
            raise Problem('no_catalog_changes', 'the draft has no publishable changes', 409)
        proposal_result = maintenance_book_transaction.append('catalog', base, effective, draft['snapshot'])
        maintenance_book_transaction.mark_promoted(spare_reference, proposal_result.generation)
        return {'draft': spare_reference, 'edition': proposal_result.marker}

    def restore(self, maintenance_book_transaction, worksheet_form):
        desired = whole(worksheet_form.get('target_generation'), 'target_generation', 1)
        baseline = maintenance_book_transaction.edition('catalog', generation=desired)
        if baseline.generation == 0:
            raise Problem('unknown_generation', str(desired), 404)
        latest = maintenance_book_transaction.edition('catalog')
        head = restore_heads(baseline.value, latest.value)
        maintenance_book_edition = maintenance_book_transaction.append('catalog', worksheet_form.get('expected_generation'), worksheet_form.get('effective_at'), head)
        return {'restored_from': desired, 'edition': maintenance_book_edition.marker}

    def at(self, maintenance_book_transaction, at):
        maintenance_book_version = maintenance_book_transaction.edition('catalog', at=at)
        return maintenance_book_version.marker, self.snapshots.load(maintenance_book_version)
