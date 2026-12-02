from math import isfinite

from ..storage import Problem
from .contracts import FitShortlistCandidate, FitShortlistDecisionInput
from .selection import explain, plan


class FitShortlistDeskDecision:
    def __init__(self, settings):
        self.settings = settings

    def choose(self, spare_entries, spare_hits, survey_signals, inquiry, service_order_demand, service_order, at, quote_events, control=None):
        by_identifier = {spare.part_number: spare for spare in spare_entries}
        spare_candidates = []
        for match in spare_hits:
            item = by_identifier.get(match.part_number)
            survey_feature = survey_signals.get(match.part_number)
            if item is None or survey_feature is None:
                raise Problem('candidate_context_changed', 'inconsistent catalog, retrieval or feature input', 409)
            spare_candidates.append(FitShortlistCandidate(item, match, survey_feature))
        environment = FitShortlistDecisionInput(inquiry, service_order_demand, at, service_order['limit'], service_order['subject'],
                                    service_order['request_id'], tuple(quote_events), control or {})
        worksheet_selection = plan(tuple(spare_candidates), environment, self.settings)
        self.validate(worksheet_selection, by_identifier, environment)
        worksheet_selection.details['allocation_notes'] = explain(worksheet_selection, spare_candidates, environment)
        return worksheet_selection

    def validate(self, plan_result, indexed, service_order):
        identifiers = [line.candidate.part_number for line in plan_result.lines]
        if len(identifiers) != len(set(identifiers)) or len(identifiers) > service_order.limit:
            raise Problem('invalid_selection_count', 'recommendations exceed the allowed display count', 409)
        for line in plan_result.lines:
            item = line.candidate
            capacity = indexed[item.part_number].pieces
            if not 0 < line.quantity <= capacity or not isfinite(item.feature.value):
                raise Problem('invalid_selection_quantity', 'selection exceeds capacity or uses an invalid signal', 409)
        if self.settings.get('collective_amount') and sum(line.quantity for line in plan_result.lines) > service_order.demand.amount:
            raise Problem('invalid_selection_quantity', 'allocation exceeds requested quantity', 409)
        self.verify_evidence(plan_result,indexed)

    def verify_evidence(self, plan_result, indexed):
        identifiers = [line.candidate.part_number for line in plan_result.lines]
        if not self.settings['citations']:
            return
        source_ids = []
        for span in plan_result.details.get('citations', ()):
            spare_ref = span['identifier']
            spare = indexed.get(spare_ref)
            if spare is None or spare.fit_record[span['start']:span['end']] != span['quote']:
                raise Problem('citation_changed', 'citation no longer maps to its exact source', 409)
            source_ids.append(spare_ref)
        if source_ids != identifiers:
            raise Problem('citation_missing', 'every answer must have the matching source span', 409)
