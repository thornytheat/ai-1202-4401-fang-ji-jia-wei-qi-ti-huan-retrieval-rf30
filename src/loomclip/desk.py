from dataclasses import replace
from time import time

from .storage import SparesLedger, Problem, as_object, fingerprint, key, number, whole
from .gripper_terms.service import GripperTermsRewriter
from .changeable_parts.service import ChangeablePartsCatalog
from .loom_compatibility.contracts import LoomCompatibilityDemand
from .loom_compatibility.service import LoomCompatibilityRestrictions
from .part_recall.service import PartRecallFinder
from .wear_history.service import WearHistoryObservations, freshness, selection_counts
from .fit_shortlist.service import FitShortlistDeskDecision
from .replacement_slip.contracts import ReplacementSlipBinding
from .replacement_slip.service import ReplacementSlipReceipts
from .replenishment.contracts import Candidate, ReplenishmentRequest
from .replenishment.service import ReplenishmentService



class SparesDesk:
    def __init__(self, path, settings, clock=None):
        self.clock = clock or (lambda: int(time()))
        self.settings = settings
        self.ledger = SparesLedger(path)
        self.rewrite = GripperTermsRewriter()
        self.catalog = ChangeablePartsCatalog()
        self.policies = LoomCompatibilityRestrictions(settings)
        self.finder = PartRecallFinder(settings)
        self.features = WearHistoryObservations(settings)
        self.decider = FitShortlistDeskDecision(settings)
        self.receipts = ReplacementSlipReceipts(settings)
        self.replenishment = ReplenishmentService(settings, clock=self.clock)
        self.experiments = None
        self.commands = {'stage': self.catalog.stage, 'publish': self.catalog.publish, 'restore': self.catalog.restore,
                         'lexicon': self.rewrite.update, 'restrictions': self.policies.update,
                         'observations': self.features.append, 'stock': self.replenishment.load_stock}
        self.streams = ['catalog', 'lexicon', 'restrictions', 'observations']
        if self.experiments is not None:
            self.streams.append('experiments')
            self.commands['experiment'] = self.experiments.update

    def manage(self, action, worksheet_form):
        interchange_endpoint = self.commands.get(action)
        if interchange_endpoint is None:
            raise Problem('operation_missing', action, 404)
        with self.ledger.transaction(writing=True) as maintenance_book_transaction:
            return interchange_endpoint(maintenance_book_transaction, as_object(worksheet_form, 'administrative document'))

    def editions(self):
        with self.ledger.transaction() as maintenance_book_transaction:
            now = self.clock()
            return {spare_name: {'active': maintenance_book_transaction.edition(spare_name, at=now).marker, 'head': maintenance_book_transaction.edition(spare_name).marker}
                    for spare_name in self.streams}

    def _live(self, maintenance_book_transaction, now):
        live = {spare_name: maintenance_book_transaction.edition(spare_name, at=now).marker for spare_name in self.streams}
        return live | {'settings': fingerprint(self.settings)}

    def _request(self, worksheet_form, now):
        maintenance_book_data = as_object(worksheet_form, 'query')
        caliper_permitted = {'text', 'scope', 'request_id', 'subject', 'at', 'amount', 'limit', 'district', 'category',
                   'needle_gap', 'from_request', 'experiment'}
        unknown = sorted(maintenance_book_data.keys() - caliper_permitted)
        if unknown:
            raise Problem('unrecognized_query_field', ', '.join(unknown))
        proposal_result = {spare_name: key(maintenance_book_data[spare_name], spare_name) for spare_name in ('scope', 'district', 'category', 'from_request', 'experiment') if spare_name in maintenance_book_data}
        proposal_result['request_id'] = key(maintenance_book_data.get('request_id'), 'request_id')
        proposal_result['subject'] = key(maintenance_book_data.get('subject', proposal_result['request_id']), 'subject')
        proposal_result['text'] = key(maintenance_book_data.get('text'), 'text', 420)
        proposal_result['limit'] = whole(maintenance_book_data.get('limit', 4), 'limit', 1, self.settings['display_limit'])
        proposal_result['amount'] = whole(maintenance_book_data.get('amount', 1), 'amount', 1, self.settings['max_request'])
        if 'needle_gap' in maintenance_book_data:
            proposal_result['needle_gap'] = number(maintenance_book_data['needle_gap'], 'needle_gap')
        if 'at' in maintenance_book_data:
            proposal_result['at'] = whole(maintenance_book_data['at'], 'at', high=now)
        return proposal_result

    def search(self, worksheet_form, mechanic):
        mechanic = key(mechanic, 'actor')
        with self.ledger.transaction(writing=True) as maintenance_book_transaction:
            now = self.clock()
            service_order = self._request(worksheet_form, now)
            digest = self.receipts.request_key(service_order)
            service_order.setdefault('at', now)
            live = self._live(maintenance_book_transaction, now)
            existing = self.receipts.cached(maintenance_book_transaction, mechanic, service_order['request_id'], digest, live)
            if existing is not None:
                return self.receipts.recheck(maintenance_book_transaction, existing, mechanic, now, self.catalog, self.policies)
            return self.execute(maintenance_book_transaction, mechanic, service_order, now, live, digest)

    def candidates_at(self, maintenance_book_transaction, service_order_demand, as_of, now):
        maintenance_book_version, spare_entries = self.catalog.at(maintenance_book_transaction, as_of)
        if as_of != now:
            # Grant history is usable only when the principal still has access.
            permitted = self.policies.covers(maintenance_book_transaction, service_order_demand.actor, spare_entries, now)
            spare_entries = tuple(item for item in spare_entries if item.part_number in permitted)
            if self.settings['citations']:
                phase_current = {item.part_number: item for item in self.catalog.at(maintenance_book_transaction, now)[1]}
                spare_entries = tuple(item for item in spare_entries if phase_current.get(item.part_number) == item)
        return maintenance_book_version, spare_entries

    def execute(self, maintenance_book_transaction, mechanic, service_order, now, live, digest):
        at = service_order['at']
        maintenance_book_history = ()
        if 'from_request' in service_order:
            earlier = self.receipts.retrieve(maintenance_book_transaction, mechanic, service_order['from_request'], live)
            if earlier['as_of'] > at or earlier['subject'] != service_order['subject']:
                raise Problem('invalid_conversation', 'prior turn belongs to another subject or later time', 409)
            self.receipts.recheck(maintenance_book_transaction, earlier, mechanic, now, self.catalog, self.policies)
            maintenance_book_history = earlier['context_terms']
        words = self.rewrite.prepare(maintenance_book_transaction, service_order, at, maintenance_book_history)
        service_order_demand = LoomCompatibilityDemand.read(service_order, mechanic)
        catalog_version, spare_entries = self.candidates_at(maintenance_book_transaction, service_order_demand, at, now)
        guarded = self.policies.apply(maintenance_book_transaction, spare_entries, words, service_order_demand, at)
        ancestry = {'catalog': catalog_version, 'lexicon': words.edition, 'restrictions': guarded.edition}
        spare_hits = self.finder.search(words, guarded.accepted, ancestry)
        names = {spare_candidate.part_number for spare_candidate in spare_hits.matches}
        matched_entries = tuple(spare for spare in guarded.accepted if spare.part_number in names)
        ancestry['observations'], survey_signals = self.features.at(maintenance_book_transaction, matched_entries, at)
        phase_current = self.receipts.history(maintenance_book_transaction, mechanic, service_order['subject'], at)
        control = self.experiments.assignment(maintenance_book_transaction, service_order, service_order_demand, at, now) if self.experiments is not None else None
        worksheet_selection = self.decider.choose(matched_entries, spare_hits.matches, survey_signals, words, service_order_demand, service_order, at, phase_current, control)
        if self.experiments is not None and worksheet_selection.lines:
            ancestry['experiments'] = live['experiments']
            self.experiments.log_display(maintenance_book_transaction, control, worksheet_selection.details['routing'], now)
        worksheet_selection.details['signal_summary'] = selection_counts(survey_signals)
        worksheet_selection.details['signal_freshness'] = freshness(survey_signals,self.settings['feature_ttl'])
        binding = ReplacementSlipBinding(ancestry, live, spare_hits.context_key)
        return self.receipts.write(maintenance_book_transaction, mechanic, service_order, digest, words, spare_hits, guarded, worksheet_selection, binding)

    def receipt(self, mechanic, request_id):
        with self.ledger.transaction() as maintenance_book_transaction:
            now = self.clock()
            proposal_result = self.receipts.retrieve(maintenance_book_transaction, mechanic, key(request_id, 'request_id'), self._live(maintenance_book_transaction, now))
            return self.receipts.recheck(maintenance_book_transaction, proposal_result, mechanic, now, self.catalog, self.policies)

    def feedback(self, mechanic, worksheet_form):
        with self.ledger.transaction(writing=True) as maintenance_book_transaction:
            now = self.clock()
            return self.receipts.feedback(maintenance_book_transaction, mechanic, worksheet_form, now, self._live(maintenance_book_transaction, now),
                                          lambda proposal_result: self.receipts.recheck(maintenance_book_transaction, proposal_result, mechanic, now, self.catalog, self.policies))

    # ------------------------------------------------------------------
    # M8 补件单：按余量可领、占位/实领/退回、合格凑量与并发仲裁
    # ------------------------------------------------------------------
    def _replenishment_recommendations(self, request, mechanic):
        """复用检索入口的准入与兼容校核，取完整合格推荐排序（不受本次需求量截断）。"""
        if not request.search:
            return ()
        search_document = dict(request.search)
        # 推荐探测使用独立回执号，避免与业务查询的同号重试摘要冲突。
        search_document['request_id'] = f'{request.order_id}:recommend'
        search_document['amount'] = self.settings['max_request']
        search_document['limit'] = self.settings['display_limit']
        verdict = self.search(search_document, mechanic)
        return tuple(Candidate(identifier=line['identifier'], rank=index, source='search',
                               title=line.get('title', ''), reason=line.get('reason', ''))
                     for index, line in enumerate(verdict.get('part_numbers', ())))

    def replenish(self, worksheet_form, mechanic='reader'):
        """从补件检索入口出一张按余量可领的补件单。"""
        mechanic = key(mechanic, 'actor')
        now = self.clock()
        request = ReplenishmentRequest.read(worksheet_form, mechanic, now, self.settings)
        recommendation = self._replenishment_recommendations(request, mechanic)
        with self.ledger.transaction(writing=True) as journal:
            return self.replenishment.issue(journal, request, mechanic, now, recommendation=recommendation)

    issue_replenishment = replenish
    create_replenishment_order = replenish
    issue_replenishment_slip = replenish

    def confirm_pickup(self, mechanic, worksheet_form):
        """仓库确认实领；同一确认号重试只生效一次。"""
        mechanic = key(mechanic, 'actor')
        now = self.clock()
        with self.ledger.transaction(writing=True) as journal:
            return self.replenishment.confirm_pickup(journal, worksheet_form, mechanic, now)

    pickup = confirm_pickup
    receive_pickup = confirm_pickup
    confirm_receipt = confirm_pickup

    def cancel_replenishment(self, mechanic, worksheet_form):
        """撤单：只把未领占位退回可发余量。"""
        mechanic = key(mechanic, 'actor')
        now = self.clock()
        with self.ledger.transaction(writing=True) as journal:
            return self.replenishment.cancel(journal, worksheet_form, mechanic, now)

    cancel_order = cancel_replenishment

    def expire_replenishment(self, worksheet_form=None, mechanic='system'):
        """超期扫描：到期补件单的未领占位退回可发余量。"""
        now = self.clock()
        with self.ledger.transaction(writing=True) as journal:
            return self.replenishment.expire(journal, worksheet_form or {}, mechanic, now)

    expire_orders = expire_replenishment

    def replenishment_order(self, mechanic, order_id):
        """回读原补件单（含实领进度、仲裁记录与最新余量）。"""
        mechanic = key(mechanic or 'reader', 'actor')
        now = self.clock()
        with self.ledger.transaction(writing=True) as journal:
            return self.replenishment.get(journal, order_id, mechanic, now)

    get_replenishment_order = replenishment_order
    replenishment_receipt = replenishment_order

    def list_replenishment_orders(self, mechanic=None, status=None):
        with self.ledger.transaction() as journal:
            return self.replenishment.list_orders(journal, mechanic, status)

    def replenishment_balances(self, identifier=None):
        with self.ledger.transaction() as journal:
            return self.replenishment.balances(journal, identifier)

    stock_balances = replenishment_balances
