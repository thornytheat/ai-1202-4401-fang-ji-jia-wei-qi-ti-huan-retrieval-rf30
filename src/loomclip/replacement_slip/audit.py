from collections import Counter
from dataclasses import asdict
import json

from ..storage import Problem, fingerprint
from .contracts import ReplacementSlipBinding


OUTPUT = 'part_numbers'


def assemble(service_order, service_order_terms, spare_hits, interchange_review, worksheet, binding, lookup):
    worksheet_payload = worksheet.describe()
    picks = worksheet_payload.pop('items')
    return {'request_id': service_order['request_id'], 'subject': service_order['subject'], 'as_of': service_order['at'],
            OUTPUT: picks, 'outcome': worksheet_payload.pop('status'), 'details': worksheet_payload, 'eligible_count': len(interchange_review.accepted),
            'rejected': interchange_review.reasons, 'retrieval': {'channels': spare_hits.channels, 'fallback': spare_hits.reason, 'diagnostics': spare_hits.diagnostics},
            'query': {'normalized': service_order_terms.text, 'replacements': service_order_terms.replacements, 'anchors': service_order_terms.anchors},
            'context_terms': tuple(dict.fromkeys((*service_order_terms.terms, *service_order_terms.context_terms))),
            'referenced_receipt': service_order.get('from_request') if service_order_terms.continuation else None,
            'binding': binding.describe(), 'selection': lookup(picks, service_order, worksheet_payload)}


def verified(proposal_result, versions):
    worksheet_form = proposal_result['binding']
    holder = ReplacementSlipBinding(worksheet_form['query_editions'], worksheet_form['live_editions'], worksheet_form['retrieval_key'])
    outdated = holder.outdated(versions)
    if outdated:
        raise Problem('edition_changed', ', '.join(outdated), 409)
    return proposal_result


def event_target(proposal_result, item, kind):
    if kind == 'zero_results':
        if item or proposal_result[OUTPUT]:
            raise Problem('unexpected_result_feedback', 'zero_results requires an empty result')
        return ''
    if item not in {line['identifier'] for line in proposal_result[OUTPUT]}:
        raise Problem('item_not_presented', 'item is not part of this receipt')
    return proposal_result['details'].get('delivery_keys', {}).get(item, item)


def occurrences(maintenance_book_transaction, mechanic, subject, at, window, kinds, global_events):
    lower = max(0, at - window)
    rules = 'happened > ? AND happened <= ?'
    values = [lower, at]
    if not global_events:
        rules += ' AND principal=?'
        values.append(mechanic)
    quote_events = []
    for maintenance_book_row in maintenance_book_transaction.sql.execute(f'SELECT * FROM actions WHERE {rules} ORDER BY happened DESC, action_id LIMIT 4000', values):
        if maintenance_book_row['kind'] not in kinds:
            continue
        maintenance_book_data = json.loads(maintenance_book_row['extra'])
        if maintenance_book_data['subject'] == subject or global_events:
            quote_events.append({'kind': maintenance_book_row['kind'], 'item_id': maintenance_book_row['item_id'], 'happened': maintenance_book_row['happened']})
    return tuple(quote_events)


def action_signature(action):
    return fingerprint(asdict(action))


def pick_totals(picks):
    worksheet_chosen = Counter()
    allocated = 0
    for item in picks:
        worksheet_chosen[item['source']] += 1
        allocated += item['quantity']
    return worksheet_chosen, allocated


def outcome_view(picks, service_order, maintenance_book_data):
    by_source, volume = pick_totals(picks)
    return {'part_quantities': {item['identifier']: item['quantity'] for item in picks},
            'parts_short': max(0, service_order['amount'] - volume), 'supplier_lines': dict(by_source)}
