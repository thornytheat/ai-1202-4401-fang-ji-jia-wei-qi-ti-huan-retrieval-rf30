from .history import freshness, partition_observations, reconcile, select, selection_counts


class WearHistoryObservations:
    def __init__(self, settings):
        self.settings = settings

    def append(self, maintenance_book_transaction, worksheet_form):
        latest = maintenance_book_transaction.edition('observations')
        maintenance_book_rows, worksheet_rejects = reconcile(latest.value or (), worksheet_form.get('rows'))
        actual = maintenance_book_transaction.append('observations', worksheet_form.get('expected_generation'), worksheet_form.get('effective_at'), maintenance_book_rows)
        return {'edition': actual.marker, 'stored': len(maintenance_book_rows), 'rejected': worksheet_rejects}

    def at(self, maintenance_book_transaction, spare_entries, as_of):
        published = maintenance_book_transaction.edition('observations', at=as_of)
        grouped = partition_observations(published, spare_entries)
        values = {}
        for item in spare_entries:
            series = grouped[item.part_number]
            values[item.part_number] = select(series, as_of, item.usual_wear, self.settings)
        return published.marker, values
