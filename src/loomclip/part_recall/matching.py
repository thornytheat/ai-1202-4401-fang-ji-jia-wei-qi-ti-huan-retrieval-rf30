from collections import Counter, defaultdict
from math import log1p

from ..gripper_terms.contracts import fold
from ..gripper_terms.service import token_values


def term_field(spare):
    found = Counter(token_values(spare.fit_record))
    for term, weight in Counter(token_values(spare.description)).items():
        found[term] += 3 * weight
    for tag in spare.usage_markers:
        found.update(token_values(tag))
    return found


def reversed_fields(spare_entries):
    lengths = {}
    postings = defaultdict(dict)
    for spare in spare_entries:
        counts = term_field(spare)
        lengths[spare.part_number] = sum(counts.values())
        for term, count in counts.items():
            postings[term][spare.part_number] = count
    return postings, lengths


def lexical(postings, lengths, terms):
    if not lengths:
        return {}
    average = sum(lengths.values()) / len(lengths)
    if not average:
        return {}
    results = defaultdict(float)
    for word in sorted(set(terms)):
        docs = postings.get(word, {})
        idf = log1p((len(lengths) - len(docs) + 0.5) / (len(docs) + 0.5))
        for spare_reference, count in docs.items():
            norm = 1.4 * (0.3 + 0.7 * lengths[spare_reference] / average)
            results[spare_reference] += idf * (count * 2.4) / (count + norm)
    return dict(results)


def fractions(postings, terms, identifiers):
    term_set = set(terms)
    if not term_set:
        return {}
    hits = Counter(spare_reference for word in term_set for spare_reference in postings.get(word, {}))
    return {spare_reference: hits[spare_reference] / len(term_set) for spare_reference in identifiers}


def fused(channels, caliper_permitted, base, limit):
    from .contracts import valid_scores

    ranks = defaultdict(dict)
    for channel, phase_current in channels.items():
        phase_current = valid_scores(phase_current, caliper_permitted)
        maintenance_book_previous = None
        rank = 0
        for place, (spare_reference, survey_value) in enumerate(sorted(phase_current.items(), key=lambda pair: (-pair[1], pair[0])), 1):
            if survey_value != maintenance_book_previous:
                rank = place
                maintenance_book_previous = survey_value
            if rank > limit:
                break
            ranks[spare_reference][channel] = 1 / (base + rank)
    return ranks


def secondary(service_order_terms, spare_entries, cue):
    wanted = {token for token in cue if len(token) >= 2}
    spare_hits = {}
    for spare in spare_entries:
        labels = set(token_values(' '.join((spare.description, spare.part_number, *spare.usage_markers))))
        exact = wanted & labels
        extension = {term for term in wanted - exact if any(label.startswith(term) for label in labels)}
        if exact or extension:
            spare_hits[spare.part_number] = 3 * len(exact) + len(extension)
    return spare_hits

from functools import lru_cache


@lru_cache(maxsize=8)
def prepared(spare_entries, edition_key):
    return reversed_fields(spare_entries)


def channel_counts(by_identifier, flags):
    totals = dict.fromkeys(flags, 0)
    for votes in by_identifier.values():
        for channel in votes:
            totals[channel] += 1
    return totals


def inspect(service_order_terms, index, spare_ranked, documents):
    postings, sizes = index
    proposal_result = spare_ranked[0] if spare_ranked else None
    label = proposal_result.part_number if proposal_result else None
    survey_observed = sorted({word for word in service_order_terms.terms if label in postings.get(word,{})})
    hints = {'catalogue_entries': len(sizes), 'preferred_part':label, 'specification_terms':survey_observed,
             'query_terms_missing':sorted(set(service_order_terms.terms) - set(survey_observed))}
    if proposal_result:
        hints['highest_relevance'] = round(proposal_result.relevance,8)
    return hints

def hit_spans(documents, spare_ranked, cue):
    # Show original title intervals without disclosing any text from hidden documents.
    from ..gripper_terms.service import tokenize

    by_ref = {maintenance_book_edition.part_number:maintenance_book_edition for maintenance_book_edition in documents}
    words = set(cue)
    proposal_result = {}
    for hit in spare_ranked:
        title = by_ref[hit.part_number].description
        material = {}
        for occurrence in tokenize(title):
            if occurrence.text not in words:
                continue
            interval = occurrence.start, occurrence.end
            material[interval] = title[interval[0]:interval[1]]
            if len(material) == 8:
                break
        if material:
            proposal_result[hit.part_number] = [{'start':left,'end':right,'text':text}
                                      for (left,right),text in sorted(material.items())]
    return proposal_result
