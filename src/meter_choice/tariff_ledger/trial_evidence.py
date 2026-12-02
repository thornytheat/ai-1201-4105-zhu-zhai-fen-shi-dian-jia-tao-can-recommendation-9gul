"""Trial docket comparison evidence.

A docket compares, per tier, the *live* catalog row against the *trial* new-price
row.  The service adjudication gate uses only:

* whether the tier is explicitly approved on the docket;
* whether its effective window is open at the docket clock;
* whether the two sample versions tell the same story.

The projected savings figure is a human-facing reference: when the two sample
versions disagree it is flagged ``savings_admissible = false`` and must never be
treated as release evidence.
"""
from decimal import Decimal, ROUND_HALF_UP

from ..contracts import Rejected, integer
from ..interval_usage.observations import observations


def _cash(value):
    return str(Decimal(str(value)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))


def sample_feature(row, rules, observed_at):
    """Return (value, conflict, issues) using the current feature rules."""
    values, issues = observations(row, rules, observed_at)
    if not values:
        return None, False, sorted(issues)
    most_recent = max(reading.observed_at for reading in values)
    nearest = [reading for reading in values if reading.observed_at == most_recent]
    native = [reading for reading in nearest if reading.marker == 'native']
    nearest = native or nearest
    if len({reading.value for reading in nearest}) != 1:
        return None, True, sorted(issues)
    return min(nearest, key=lambda reading: reading.tariff_version).value, False, sorted(issues)


def _expense(row, units):
    fixed = Decimal(str(row.get('fixed_fee', 0)))
    variable = Decimal(str(row.get('usage_fee', 0)))
    return fixed + variable * Decimal(str(units))


def _window_open(row, observed_at):
    try:
        begin = integer(row.get('meter_offer_live_from'), 'meter_offer_live_from')
        end = integer(row.get('meter_offer_live_until'), 'meter_offer_live_until')
    except Rejected:
        return False
    return begin < end and begin <= observed_at < end


def compare_trial_rows(book, update, observed_at):
    chapter = book['releases'][str(book['head'])]
    rules, live_records = chapter['rules'], chapter['records']
    if observed_at is None:
        raise Rejected('invalid-exposure-clock', 'an exposure docket requires an integer at field')
    approved = set(update.approved)
    evidence = []
    for trial_row in update.trial_rows:
        plan = trial_row['id']
        live_row = live_records.get(plan)
        trial_value, trial_conflict, trial_issues = sample_feature(trial_row, rules, observed_at)
        if live_row is None:
            # Brand-new tier: there is no incumbent sample version to disagree
            # with, so sample consistency can only fail on the trial row itself.
            live_value, live_conflict, live_issues = None, False, []
            consistent = trial_value is not None and not trial_conflict
            sample_conflict = trial_conflict
        else:
            live_value, live_conflict, live_issues = sample_feature(live_row, rules, observed_at)
            sample_conflict = trial_conflict or live_conflict or (
                live_value is not None and trial_value is not None and live_value != trial_value)
            consistent = (not sample_conflict) and live_value is not None and trial_value is not None
        window_open = _window_open(trial_row, observed_at)
        projected_savings = None
        savings_admissible = False
        if consistent:
            baseline = Decimal(str(rules.get('baseline_rate', 0.67)))
            demand = Decimal(str(trial_value))
            projected_savings = _cash(demand * baseline - _expense(trial_row, trial_value))
            # Savings are reference information only; the gate never depends on
            # their sign or magnitude.
            savings_admissible = plan in approved and window_open
        entry = {
            'tariff_plan': plan,
            'approved': plan in approved,
            'window_open': window_open,
            'sample_consistent': consistent,
            'sample_conflict': sample_conflict,
            'live_sample_value': live_value,
            'trial_sample_value': trial_value,
            'live_sample_issues': live_issues,
            'trial_sample_issues': trial_issues,
            'projected_savings': projected_savings,
            'savings_admissible': savings_admissible,
        }
        evidence.append(entry)
    return evidence
