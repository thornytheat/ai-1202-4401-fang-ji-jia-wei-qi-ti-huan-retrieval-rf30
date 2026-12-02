from dataclasses import asdict
from itertools import groupby

from ..storage import Problem, many
from .contracts import LoomCompatibilityGate, LoomCompatibilityReview
from .eligibility import prefilter


def compiled_gates(maintenance_book_rows):
    warnings = []
    parsed = []
    for position, maintenance_book_row in enumerate(many(maintenance_book_rows, 'rules'), 1):
        try:
            gate = LoomCompatibilityGate.read(maintenance_book_row)
            if gate.kind == 'allow':
                parts = gate.subject.split(':')
                if len(parts) != 2 or not all(parts) or parts[0] == 'reader':
                    raise Problem('invalid_grant', 'grant subject must be principal:role')
            parsed.append(gate)
        except Problem as error:
            warnings.append({'row': position, 'reason': error.code})
    by_subject = lambda rule: (rule.kind, rule.selector, rule.subject, rule.reason)
    merged = []
    for _, group in groupby(sorted(parsed, key=lambda r: (*by_subject(r), r.accepted_from, r.accepted_until)), key=by_subject):
        ranges = iter(group)
        phase_current = next(ranges)
        for item in ranges:
            if item.accepted_from <= phase_current.accepted_until:
                phase_current = LoomCompatibilityGate(phase_current.selector, phase_current.subject, phase_current.kind, phase_current.accepted_from,
                               max(phase_current.accepted_until, item.accepted_until), phase_current.reason)
            else:
                merged.append(phase_current)
                phase_current = item
        merged.append(phase_current)
    return merged, warnings


class LoomCompatibilityRestrictions:
    def __init__(self, settings):
        self.settings = settings

    def update(self, maintenance_book_transaction, worksheet_form):
        rules = worksheet_form.get('rules')
        parsed, worksheet_rejects = compiled_gates(rules)
        # An invalid replacement must never silently drop an active closure or ACL.
        if worksheet_rejects:
            raise Problem('invalid_restrictions', f'invalid policy rows: {worksheet_rejects}')
        maintenance_book_edition = maintenance_book_transaction.append('restrictions', worksheet_form.get('expected_generation'), worksheet_form.get('effective_at'),
                            [asdict(gate) for gate in parsed])
        return {'edition': maintenance_book_edition.marker, 'rules': len(parsed), 'rejected': worksheet_rejects}

    def apply(self, maintenance_book_transaction, spare_entries, service_order_terms, service_order_demand, at):
        maintenance_book_edition = maintenance_book_transaction.edition('restrictions', at=at)
        gates = tuple(LoomCompatibilityGate(**rule) for rule in maintenance_book_edition.value or ())
        worksheet_issued, worksheet_rejects = prefilter(spare_entries, gates, service_order_terms, service_order_demand, at, self.settings)
        return LoomCompatibilityReview(worksheet_issued, worksheet_rejects, maintenance_book_edition.marker)

    def covers(self, maintenance_book_transaction, mechanic_principal, spare_entries, at):
        from .eligibility import active_policy, blocked

        stored = maintenance_book_transaction.edition('restrictions', at=at)
        grants, suspended = active_policy(tuple(LoomCompatibilityGate(**maintenance_book_row) for maintenance_book_row in stored.value or ()), at, mechanic_principal)
        return {spare.part_number for spare in spare_entries if spare.accepted_from <= at < spare.accepted_until and
                grants.intersection(spare.permitted_readers) and not blocked(spare, suspended)}
