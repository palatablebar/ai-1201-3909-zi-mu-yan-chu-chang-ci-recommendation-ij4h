from collections import Counter

from ..model import ContractError, mapping
from .contracts import Window, has_role, region_visible
from .clearance import compile_rules, evaluate


# Access/disclosure gates are intentionally kept out of the operational denial
# counters in ``available`` (they are not time-boundary failures).
SILENT_DENIALS = ('AUDIENCE_DENIED', 'UNVERIFIED_DISCLOSURE')

# Time-window boundaries that turn a previously recommendable session into an
# eliminated one once the request clock crosses them.
BOUNDARY_REASONS = ('MISSED_RELEASE_CUTOFF', 'OUTSIDE_VALIDITY')


def validate(policy):
    return compile_rules(mapping(policy.get('guard', {}), 'guard'))


def visibility(snapshot, request):
    """Return ``(eligible, states)``.

    ``states`` maps every region/role-visible key that did not survive the
    gates to its concrete reason, including the silent access/disclosure codes.
    The ordered checks mirror :func:`available` exactly.
    """
    rules = validate(snapshot.policy)
    eligible, states = {}, {}
    for key, row in snapshot.rows.items():
        live = snapshot.holds.get(key, {})
        if not region_visible(row, request) or not has_role(row, request):
            # Keep restricted items out of counts, scored sets and candidate evidence.
            continue
        try:
            reason = evaluate(row, request, rules)
        except ContractError:
            reason = 'INVALID_ELIGIBILITY_DATA'
        if reason in SILENT_DENIALS:
            states[key] = reason
            continue
        # Live hold and the half-open validity interval take precedence and may
        # refine an earlier cutoff verdict (TRAP-23: end is exclusive).
        if live.get('blocked'):
            reason = 'LIVE_HOLD'
        elif not Window(row['starts'], row['ends']).includes(request.at):
            reason = 'OUTSIDE_VALIDITY'
        if reason is None:
            eligible[key] = row
        else:
            states[key] = reason
    return eligible, states


def available(snapshot, request):
    eligible, states = visibility(snapshot, request)
    denials = Counter(reason for reason in states.values() if reason not in SILENT_DENIALS)
    return eligible, dict(sorted(denials.items()))


def denial_total(denials):
    return sum(count for count in denials.values() if count>=0)


def eligible_revision(snapshot, request, key, revision):
    rows, _ = available(snapshot, request)
    item = rows.get(key)
    if item and item['revision'] == revision:
        return item
    return None
