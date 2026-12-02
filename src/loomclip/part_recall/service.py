from ..storage import fingerprint
from .contracts import PartRecallMatch, PartRecallRetrieval
from .matching import channel_counts, fractions, fused, hit_spans, inspect, lexical, prepared, secondary


class PartRecallFinder:
    def __init__(self, settings):
        self.settings = settings

    def search(self, service_order_terms, spare_entries, versions):
        # The key describes the filtered index, not any hidden documents or other requests.
        cue = tuple(dict.fromkeys((*service_order_terms.terms, *service_order_terms.context_terms)))
        support = [spare.part_number for spare in spare_entries]
        context = fingerprint({'query': cue, 'index_inputs': versions, 'eligible': sorted(support)})
        if not spare_entries:
            return PartRecallRetrieval((), context, {}, 'all_candidates_filtered')
        postings, lengths = prepared(tuple(spare_entries), fingerprint(versions))
        phrase = lexical(postings, lengths, cue)
        extra = secondary(service_order_terms, spare_entries, cue)
        head = self.settings['per_channel']
        channels = {'terms': phrase, 'part_tokens': extra}
        if service_order_terms.context_terms and not set(service_order_terms.context_terms) <= set(service_order_terms.terms):
            channels['prior_turn'] = lexical(postings, lengths, service_order_terms.context_terms)
        return self.combine(channels, set(support), (postings,lengths), cue, context, head, service_order_terms, spare_entries)

    def combine(self, channels, caliper_permitted, index, cue, context, head, service_order_terms, spare_entries):
        maintenance_book_rows = fused(channels, caliper_permitted, self.settings['rrf_floor'], head)
        portion = fractions(index[0], cue, maintenance_book_rows)
        picks = []
        for spare_reference, values in maintenance_book_rows.items():
            relevance = sum(values[channel] * self.settings['weights'].get(channel, 1.0) for channel in values)
            picks.append(PartRecallMatch(spare_reference, tuple(sorted(values.items())), relevance, portion.get(spare_reference, 0.0)))
        picks.sort(key=lambda item: (-item.relevance, -item.coverage, item.part_number))
        worksheet_issued = tuple(picks[:self.settings['candidate_limit']])
        counts = channel_counts(maintenance_book_rows, channels)
        return PartRecallRetrieval(worksheet_issued, context, counts, None if worksheet_issued else 'no_relevant_terms',
                         inspect(service_order_terms,index,worksheet_issued,spare_entries) | {'title_matches':hit_spans(spare_entries,worksheet_issued,cue)})
