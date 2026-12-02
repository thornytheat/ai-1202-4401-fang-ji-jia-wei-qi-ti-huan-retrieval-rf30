import json

from ..storage import Problem, encoded, fingerprint
from .audit import action_signature, assemble, event_target, occurrences, outcome_view, verified
from .contracts import ReplacementSlipAction


class ReplacementSlipReceipts:
    def __init__(self, settings):
        self.settings = settings

    def request_key(self, service_order):
        # An omitted time stays absent from the retry signature.
        return fingerprint(service_order)

    def cached(self, maintenance_book_transaction, mechanic, request_id, digest, editions):
        maintenance_book_previous = maintenance_book_transaction.receipt(mechanic, request_id)
        if maintenance_book_previous is None:
            return None
        token, proposal_result = maintenance_book_previous
        if digest != token:
            raise Problem('request_conflict', 'same request_id with different parameters', 409)
        return verified(proposal_result, editions)

    def retrieve(self, maintenance_book_transaction, mechanic, request_id, editions):
        stored = maintenance_book_transaction.receipt(mechanic, request_id)
        if stored is None:
            raise Problem('receipt_missing', 'no receipt for the current reader', 404)
        return verified(stored[1], editions)

    def write(self, maintenance_book_transaction, mechanic, service_order, digest, service_order_terms, spare_hits, interchange_review, worksheet, binding):
        proposal_result = assemble(service_order, service_order_terms, spare_hits, interchange_review, worksheet, binding, outcome_view)
        maintenance_book_transaction.save_receipt(mechanic, service_order['request_id'], digest, proposal_result)
        return json.loads(encoded(proposal_result))

    def recheck(self, maintenance_book_transaction, proposal_result, mechanic, now, maintenance_book, interchange_constraints):
        saved = {line['identifier'] for line in proposal_result['part_numbers']}
        if not saved:
            return proposal_result
        generation = proposal_result['binding']['query_editions']['catalog']['generation']
        published, current_entries = maintenance_book.at(maintenance_book_transaction, now)
        if generation != published['generation'] and not self.settings['citations']:
            current_entries = maintenance_book.at(maintenance_book_transaction, proposal_result['as_of'])[1]
        targets = tuple(spare for spare in current_entries if spare.part_number in saved)
        caliper_permitted = interchange_constraints.covers(maintenance_book_transaction, mechanic, targets, now)
        if saved != caliper_permitted:
            raise Problem('eligibility_changed', 'cited or selected entries are no longer available', 409)
        return proposal_result

    def history(self, maintenance_book_transaction, mechanic, subject, at):
        return occurrences(maintenance_book_transaction, mechanic, subject, at, self.settings['event_horizon'], self.settings['actions'],
                           self.settings['shared_history'])

    def feedback(self, maintenance_book_transaction, mechanic, raw, time, editions, recheck):
        action = ReplacementSlipAction.read(raw)
        if self.settings['shared_history'] and mechanic not in self.settings['feedback_authorities']:
            raise Problem('feedback_authority_required', 'shared attendance requires staff', 403)
        if action.kind not in self.settings['actions']:
            raise Problem('unknown_feedback', action.kind)
        signature = action_signature(action)
        maintenance_book_previous = maintenance_book_transaction.action(mechanic, action.action_id)
        if maintenance_book_previous is not None:
            if json.loads(maintenance_book_previous['extra'])['signature'] != signature:
                raise Problem('action_conflict', action.action_id, 409)
            return {'action_id': action.action_id, 'recorded_at': maintenance_book_previous['happened'], 'duplicate': True}
        answer = recheck(self.retrieve(maintenance_book_transaction, mechanic, action.request_id, editions))
        if time < answer['as_of']:
            raise Problem('early_feedback', 'feedback cannot precede the decision')
        caliper_target = event_target(answer, action.item_id, action.kind)
        routing = answer['details'].get('routing', {})
        maintenance_book_transaction.save_action(mechanic, action.action_id, action.request_id, caliper_target, action.kind, time,
                       {'signature': signature, 'subject': answer['subject'], 'note': action.note,
                        'variant': routing.get('variant'), 'experiment': routing.get('name')})
        return {'action_id': action.action_id, 'recorded_at': time, 'duplicate': False}


# M8 补件单（仓库余量、占位、实领与并发仲裁）的服务别名；实现位于 loomclip.replenishment。
from ..replenishment.service import ReplenishmentDesk, ReplenishmentService  # noqa: E402

ReplenishmentSlipService = ReplenishmentService
ReplenishmentSlipDesk = ReplenishmentDesk
