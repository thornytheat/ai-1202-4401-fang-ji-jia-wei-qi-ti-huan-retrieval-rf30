from collections import Counter
from dataclasses import replace
from itertools import groupby
from math import log1p

from .contracts import FitShortlistDecision, FitShortlistLine


def ordered(spare_candidates, penalty):
    return sorted(spare_candidates, key=lambda item: (*penalty(item), -item.match.relevance, item.part_number))


def allocate(spare_candidates, limit, amount, reason):
    remaining = amount
    accepted = []
    for spare_candidate in spare_candidates:
        allocated = min(remaining, spare_candidate.entry.pieces)
        if allocated > 0:
            accepted.append(FitShortlistLine(spare_candidate, allocated, reason))
            remaining -= allocated
        if remaining == 0 or len(accepted) == limit:
            break
    return tuple(accepted), remaining


def placed(rack_records, limit, quantity, why):
    return tuple(FitShortlistLine(item, quantity, why) for item in rack_records[:limit])


def diversify(rack_records, limit, per_group, attribute, penalty):
    remaining = list(rack_records)
    used = Counter()
    worksheet_issued = []
    while remaining and len(worksheet_issued) < limit:
        valid = [item for item in remaining if used[getattr(item.entry, attribute)] < per_group]
        if not valid:
            break
        choice = min(valid, key=lambda c: (*penalty(c, used[getattr(c.entry, attribute)]),
                                           -c.match.relevance, c.part_number))
        used[getattr(choice.entry, attribute)] += 1
        remaining.remove(choice)
        worksheet_issued.append(choice)
    return worksheet_issued, dict(used)


def plan(spare_candidates, view, settings):
    if not spare_candidates:
        return FitShortlistDecision(reasons={'no_candidates': 1})
    return decide(spare_candidates, view, settings)


def decide(spare_candidates, view, settings):
    requested_gap = view.demand.jaw_opening
    def distance(item):
        return abs(item.entry.jaw_opening - requested_gap) if requested_gap is not None else 0

    direct = [item for item in spare_candidates if 'factory' in item.entry.origin_marks]
    alternate = [item for item in spare_candidates if 'factory' not in item.entry.origin_marks]
    worksheet_issued = ordered(direct, lambda item: (distance(item), item.feature.value))
    worksheet_issued.extend(ordered(alternate, lambda item: (distance(item), -item.entry.drawing_grade, item.feature.value)))
    replacements, shortage = allocate(worksheet_issued, view.limit, view.demand.amount, 'specification_fit')
    match_types = {line.candidate.part_number: ('original' if 'factory' in line.candidate.entry.origin_marks else 'compatible')
                   for line in replacements}
    return FitShortlistDecision(replacements, 'parts_proposed', details={'shortage': shortage, 'fit_types': match_types})


def explain(plan, spare_candidates, view):
    clipped, filled = [], 0
    for offer in plan.lines:
        maintenance_book_data = offer.candidate.entry
        if maintenance_book_data.origin_marks and 'certified_adapter' in maintenance_book_data.origin_marks:
            clipped.append(maintenance_book_data.part_number)
        filled += offer.quantity
    return {'specified_gap':view.demand.jaw_opening,'fulfilled_parts':filled,
            'adapter_rechecks':clipped,'available_candidate_parts':sum(part.entry.pieces for part in spare_candidates)}
