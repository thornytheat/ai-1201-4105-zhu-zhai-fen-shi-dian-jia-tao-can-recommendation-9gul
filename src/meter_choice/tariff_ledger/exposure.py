from dataclasses import dataclass

from ..contracts import Rejected, identifier, integer, object_value

PENDING = 'pending'
RELEASED = 'released'
HELD = 'held'

WINDOW_HOLD = 'outside-effective-window'
SAMPLE_HOLD = 'sample-conflict'


@dataclass(frozen=True)
class ExposureRequest:
    base: int
    operation_id: str
    at: int | None
    approved: tuple[str, ...]
    trial_rows: tuple[dict, ...]
    release_docket: str | None

    @property
    def is_release(self):
        return self.release_docket is not None

    @classmethod
    def from_body(cls, tariff_request_body):
        exposure = object_value(tariff_request_body, 'exposure request')
        unknown = exposure.keys() - {'base', 'operation_id', 'at', 'approved', 'trial', 'release'}
        if unknown:
            raise Rejected('unknown-fields', 'unsupported exposure fields: ' + ', '.join(sorted(unknown)))
        base = integer(exposure.get('base'), 'base')
        operation_id = identifier(exposure.get('operation_id'), 'operation_id')
        release_name = identifier(exposure['release'], 'release') if 'release' in exposure else None
        if release_name is not None:
            extra = exposure.keys() - {'base', 'operation_id', 'release'}
            if extra:
                raise Rejected('invalid-exposure-release', 'a release only carries base, operation_id and release')
            return cls(base, operation_id, None, (), (), release_name)
        trial_rows = exposure.get('trial', [])
        if not isinstance(trial_rows, list) or not trial_rows or len(trial_rows) > 3000:
            raise Rejected('invalid-exposure-rows', 'trial must be a non-empty list of at most 3000 records')
        if any(not isinstance(row, dict) for row in trial_rows):
            raise Rejected('invalid-exposure-rows', 'each trial row must be an object')
        if any(any(key.startswith('_') for key in row) for row in trial_rows):
            raise Rejected('invalid-exposure-rows', 'internal row fields are reserved')
        trial_keys = tuple(identifier(row.get('id'), 'trial id') for row in trial_rows)
        if len(trial_keys) != len(set(trial_keys)):
            raise Rejected('invalid-exposure-rows', 'trial identifiers must be distinct')
        approved_raw = exposure.get('approved', [])
        if not isinstance(approved_raw, list) or not approved_raw:
            raise Rejected('invalid-exposure-approval', 'an exposure docket needs at least one approved tier')
        approved = tuple(identifier(key, 'approved') for key in approved_raw)
        if len(approved) != len(set(approved)):
            raise Rejected('invalid-exposure-approval', 'approved tiers must be distinct')
        if not set(approved) <= set(trial_keys):
            raise Rejected('invalid-exposure-approval', 'every approved tier must belong to the trial rows')
        observed_at = integer(exposure['at'], 'at') if 'at' in exposure else None
        return cls(base, operation_id, observed_at, approved, trial_rows, None)


def pending_trial_keys(book):
    """Trial identifiers owned by dockets that have not produced a release."""
    keys = set()
    for docket in book['exposures'].values():
        if docket['status'] == PENDING:
            keys.update(docket['trial_keys'])
    return sorted(keys)


def _entry_verdict(entry):
    # Service adjudication: an approved tier is releasable only when its
    # effective window is open at the docket clock and its two sample versions
    # agree. Projected savings never participate in this decision.
    if not entry['window_open']:
        return False, WINDOW_HOLD
    if entry['sample_conflict']:
        return False, SAMPLE_HOLD
    return True, None


def adjudicate_docket(docket):
    """Split approved tiers into the releasable set and documented holds."""
    releasable, held = [], []
    evidence_by_plan = {entry['tariff_plan']: entry for entry in docket['evidence']}
    for plan in docket['approved']:
        entry = evidence_by_plan[plan]
        allowed, reason = _entry_verdict(entry)
        if allowed:
            releasable.append(plan)
        else:
            held.append({'tariff_plan': plan, 'reason': reason})
    return sorted(releasable), held


def publish_docket(book, docket, next_revision, record_release):
    """Atomically turn every releasable trial row into one catalog revision."""
    releasable, held = adjudicate_docket(docket)
    if not releasable:
        docket['status'] = HELD
        return {'docket': docket['name'], 'status': HELD, 'revision': book['head'],
                'released': [], 'held': held, 'release_scope': []}
    overlay = {}
    for row in docket['trial_rows']:
        if row['id'] in releasable:
            overlay[row['id']] = dict(row, _revision=next_revision)
    head_chapter = book['releases'][str(book['head'])]
    chapter = {'rules': head_chapter['rules'], 'records': {**head_chapter['records'], **overlay}}
    audit = {'exposure_docket': docket['name'], 'released': len(overlay), 'held': len(held)}
    result = record_release(next_revision, chapter, audit)
    docket['status'] = RELEASED
    docket['released_revision'] = result['revision']
    return {'docket': docket['name'], 'status': RELEASED, 'revision': result['revision'],
            'released': releasable, 'held': held,
            'release_scope': releasable, 'parent': result['parent']}
