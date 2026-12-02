from collections import Counter, defaultdict
from dataclasses import asdict

from ..storage import Problem, many
from .contracts import CURRENT, LEGACY, WearHistoryFeature, WearHistoryObservation


def reconcile(existing, supplied):
    maintenance_book_rows = {item.unique_key: item for item in (WearHistoryObservation(**raw) for raw in existing)}
    retired = []
    grouped = defaultdict(list)
    for line, raw in enumerate(many(supplied, 'rows'), 1):
        try:
            survey_sample = WearHistoryObservation.read(raw)
            grouped[survey_sample.unique_key].append((line, survey_sample))
        except Problem as error:
            retired.append({'row': line, 'reason': error.code})
    for spare_reference, group in grouped.items():
        first = group[0][1]
        existing_row = maintenance_book_rows.get(spare_reference)
        if (existing_row and existing_row != first) or any(item != first for _, item in group[1:]):
            retired.extend({'row': line, 'reason': 'conflicting_observation'} for line, _ in group)
            continue
        maintenance_book_rows[spare_reference] = first
    return [asdict(maintenance_book_rows[spare_reference]) for spare_reference in sorted(maintenance_book_rows)], sorted(retired, key=lambda x: x['row'])


def normalized(maintenance_book_row, settings):
    if maintenance_book_row.schema == 2 and maintenance_book_row.unit == CURRENT:
        survey_value = maintenance_book_row.value
    elif maintenance_book_row.schema == 1 and maintenance_book_row.unit == LEGACY:
        survey_value = maintenance_book_row.value * settings['legacy_factor']
    else:
        return None
    if not 0 <= survey_value <= settings['signal_max']:
        return None
    return round(survey_value, 8)


def select(maintenance_book_history, at, survey_baseline, settings):
    eligible = [maintenance_book_row for maintenance_book_row in maintenance_book_history if maintenance_book_row.sampled <= at and maintenance_book_row.received <= at]
    if not eligible:
        return WearHistoryFeature(survey_baseline, 'baseline', None, 'no_observation_as_of')
    phase_current = [maintenance_book_row for maintenance_book_row in eligible if at - maintenance_book_row.sampled < settings['feature_ttl']]
    if not phase_current:
        return WearHistoryFeature(survey_baseline, 'baseline', None, 'expired_observation')
    converted = [(maintenance_book_row, normalized(maintenance_book_row, settings)) for maintenance_book_row in phase_current]
    usable = [(maintenance_book_row, survey_value) for maintenance_book_row, survey_value in converted if survey_value is not None]
    if not usable:
        return WearHistoryFeature(survey_baseline, 'baseline', None, 'incompatible_schema')
    return live_feature(usable, at, settings)


def live_feature(usable, at, settings):
    maintenance_book_row, amount = max(usable, key=lambda pair: (pair[0].sampled, pair[0].schema, pair[0].received, pair[0].origin))
    return WearHistoryFeature(amount, 'live' if maintenance_book_row.schema == 2 else 'converted', at - maintenance_book_row.sampled, None,
                   ((maintenance_book_row.origin, maintenance_book_row.sampled),))


def partition_observations(maintenance_book_version, requested):
    """Bridge one edition to the current possible items and drop all unrelated histories."""
    spare_candidates = {spare.part_number: [] for spare in requested}
    for snapshot in maintenance_book_version.value or ():
        spare_ref = snapshot['part_number']
        if spare_ref in spare_candidates:
            spare_candidates[spare_ref].append(WearHistoryObservation(**snapshot))
    return spare_candidates


def selection_counts(survey_signals):
    active = {key: survey_feature for key, survey_feature in survey_signals.items() if survey_feature.reason is None}
    unavailable = [key for key in sorted(survey_signals) if key not in active]
    report = {'catalogue_gap_only': unavailable}
    report['measured_jaws'] = {spare_ref: item.value for spare_ref, item in sorted(active.items())}
    report['source_sample_counts'] = {
        key: len(survey_feature.observations) for key,survey_feature in active.items()
    }
    raw = [item.value for item in active.values()]
    limits = sorted(raw)
    if limits:
        report['spread_mm'] = round(limits[-1]-limits[0],3)
        report['requires_caliper_review'] = report['spread_mm'] > .8
    else:
        report['requires_caliper_review'] = bool(survey_signals)
    report['catalogue_only_parts'] = sorted(set(survey_signals)-set(active))
    return report


def freshness(survey_signals, horizon):
    updated = []
    near_expiry = []
    unsampled = []
    for reference, measurement in sorted(survey_signals.items()):
        if measurement.age is None:
            unsampled.append(reference)
            continue
        if measurement.age * 2 >= horizon:
            near_expiry.append(reference)
        else:
            updated.append(reference)
    return {'within_half_ttl': updated, 'older_readings': near_expiry, 'baseline_only': unsampled}
