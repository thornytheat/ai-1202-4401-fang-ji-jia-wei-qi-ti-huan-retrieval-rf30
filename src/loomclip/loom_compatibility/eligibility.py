from collections import Counter, defaultdict

from ..gripper_terms.contracts import fold


def active_policy(gates, at, mechanic):
    suspended = defaultdict(list)
    audience = {'public'}
    for gate in gates:
        if not gate.accepted_from <= at < gate.accepted_until:
            continue
        if gate.kind == 'allow':
            mechanic_principal, role = gate.subject.split(':', 1)
            if mechanic_principal == mechanic:
                audience.add(role)
        else:
            suspended[(gate.selector, gate.subject)].append(gate.reason)
    return audience, suspended


def blocked(spare, policies):
    # Item-level documentation wins over location-wide restrictions in explanations.
    for spare_name in ('identifier', 'source', 'district', 'category'):
        spare_hits = policies.get((spare_name, getattr(spare, {'identifier': 'part_number', 'district': 'workshop', 'category': 'machine_family'}.get(spare_name, spare_name))))
        if spare_hits:
            return sorted(spare_hits)[0]
    return None


def prefilter(spare_entries, gates, service_order_terms, service_order_demand, at, settings):
    public, interchange_constraints = active_policy(gates, at, service_order_demand.actor)
    passed = []
    reasons = Counter()
    for spare in spare_entries:
        if not public.intersection(spare.permitted_readers):
            continue
        reason = blocked(spare, interchange_constraints) or structural_reason(spare, service_order_demand, service_order_terms, at)
        reason = reason or domain_reason(spare, service_order_demand, settings)
        if reason:
            reasons[reason] += 1
        else:
            passed.append(spare)
    return tuple(passed), dict(sorted(reasons.items()))


def structural_reason(spare, service_order_demand, service_order_terms, at):
    if not spare.accepted_from <= at < spare.accepted_until:
        return 'window_closed'
    if service_order_demand.workshop and spare.workshop != service_order_demand.workshop:
        return 'district_mismatch'
    if service_order_demand.machine_family and spare.machine_family != service_order_demand.machine_family:
        return 'category_mismatch'
    if spare.pieces <= 0:
        return 'no_capacity'
    source = fold(' '.join((spare.part_number, spare.description, spare.fit_record, *spare.usage_markers)))
    if service_order_terms.anchors and not all(anchor in source for anchor in service_order_terms.anchors):
        return 'wrong_model'
    if any(term in source for term in service_order_terms.excluded):
        return 'excluded_phrase'
    return None


def domain_reason(spare, service_order_demand, settings):
    if 'parts_quarantined' in spare.origin_marks:
        return 'awaiting_metrology'
    if service_order_demand.jaw_opening is not None:
        tolerance = settings['measurement_tolerance'] * (2 if 'certified_adapter' in spare.origin_marks else 1)
        if abs(spare.jaw_opening - service_order_demand.jaw_opening) > tolerance:
            return 'jaw_opening_out_of_tolerance'
    return None
