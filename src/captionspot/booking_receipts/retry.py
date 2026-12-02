"""Short-window retry correlation for booking receipts.

A refresh that repeats the same business conditions with only a small time
adjustment is one logical attempt (a *retry chain*), not a brand new order.
The receipt journal records the chain on every decision; the funnel uses
:func:`isolate_by_route` to collapse a chain's repeated outcome rows into a
single logical observation while keeping the raw counts for audit.

The idempotency contract is unchanged: ``(epoch, request_id)`` still binds the
*whole* request body (including ``at``).  A reused request number with a
different time or condition raises ``REUSED_REQUEST_ID`` and never rewrites the
original receipt.  Retry chains therefore only connect distinct runs that share
the stable condition fingerprint below and arrive within :data:`SHORT_RETRY_WINDOW`.
"""

from dataclasses import dataclass

from ..model import fingerprint

#: "短窗" length in seconds.  It matches the smallest rolling funnel bound.
SHORT_RETRY_WINDOW = 300


def condition_payload(request):
    """Stable business conditions that identify the same recommendation.

    ``at`` is the mutable refresh clock, ``request_id`` is the strict
    idempotency key (its own binding lives in ``RunKey``) and ``cursor`` is
    paging state anchored to a specific request time, so none of them belong
    to the retry identity.
    """
    return {
        'query': request.query,
        'region': request.region,
        'actor': request.actor,
        'roles': sorted(request.roles),
        'facets': request.facets,
        'follow_up': request.follow_up,
        'limit': request.limit,
    }


def condition_fingerprint(request):
    """Hash of the condition subset; equal for time-only refreshes."""
    return fingerprint(condition_payload(request))


def chain_identity(prior, run, at, window=SHORT_RETRY_WINDOW):
    """Pure form of the chain assignment rule used by ``Receipts._assign_chain``.

    ``prior`` is an iterable of mappings with ``chain``, ``run`` and ``at`` for
    earlier decisions in the same epoch/route/condition, most recent first.
    Returns ``(chain_id, chain_seq)`` for the new run.  A gap larger than
    ``window`` (or a request time before every stored attempt) starts a new
    chain rooted at ``run``.
    """
    for row in prior:
        gap = int(at) - int(row['at'])
        if gap < 0:
            continue
        if gap <= window:
            chain = row.get('chain') or row['run']
            return chain, int(row.get('chain_seq') or 1) + 1
    return run, 1


@dataclass(frozen=True)
class RetryChain:
    route: str
    chain: str
    runs: tuple
    first_at: int
    last_at: int
    outcome_rows: int
    raw_failures: int
    terminal_failed: bool

    @property
    def retried_rows(self):
        return max(0, self.outcome_rows - 1)


def group_chain_rows(rows):
    """Group joined outcome/decision rows into :class:`RetryChain` objects."""
    groups = {}
    for row in rows:
        chain = row.get('chain') or row['run']
        key = (row['route'], chain)
        groups.setdefault(key, []).append(row)
    chains = []
    for (route, chain), members in groups.items():
        ordered = sorted(members, key=lambda item: (
            int(item['outcome_at']), int(item['request_at']), str(item['run']), str(item.get('event', ''))))
        runs = tuple(dict.fromkeys(str(item['run']) for item in ordered))
        chains.append(RetryChain(
            route=route,
            chain=chain,
            runs=runs,
            first_at=min(int(item['request_at']) for item in members),
            last_at=max(int(item['request_at']) for item in members),
            outcome_rows=len(members),
            raw_failures=sum(1 for item in members if bool(item['failed'])),
            terminal_failed=bool(ordered[-1]['failed']),
        ))
    return sorted(chains, key=lambda item: (item.route, item.first_at, item.chain))


def isolate_by_route(rows):
    """Collapse outcome rows to one logical attempt per ``(route, chain)``.

    A chain's logical result is its terminal (latest recorded) outcome; the
    raw counters remain available on every route statistic.
    """
    by_route = {}
    for chain in group_chain_rows(rows):
        stat = by_route.setdefault(chain.route, {
            'chains': 0,
            'logical_observed': 0,
            'logical_failed': 0,
            'chains_failed_any': 0,
            'raw_observed': 0,
            'raw_failed': 0,
            'collapsed_observations': 0,
        })
        stat['chains'] += 1
        stat['logical_observed'] += 1
        stat['logical_failed'] += int(chain.terminal_failed)
        stat['chains_failed_any'] += int(chain.raw_failures > 0)
        stat['raw_observed'] += chain.outcome_rows
        stat['raw_failed'] += chain.raw_failures
    for stat in by_route.values():
        stat['collapsed_observations'] = stat['raw_observed'] - stat['logical_observed']
        stat['error_rate'] = (round(stat['logical_failed'] / stat['logical_observed'], 6)
                              if stat['logical_observed'] else None)
        stat['raw_error_rate'] = (round(stat['raw_failed'] / stat['raw_observed'], 6)
                                  if stat['raw_observed'] else None)
    return by_route


def isolation_totals(by_route, window=SHORT_RETRY_WINDOW):
    """Aggregate :func:`isolate_by_route` statistics across routes."""
    chains = sum(stat['chains'] for stat in by_route.values())
    logical_failed = sum(stat['logical_failed'] for stat in by_route.values())
    raw_observed = sum(stat['raw_observed'] for stat in by_route.values())
    raw_failed = sum(stat['raw_failed'] for stat in by_route.values())
    return {
        'retry_window_seconds': window,
        'chains': chains,
        'observed': chains,
        'failed': logical_failed,
        'error_rate': round(logical_failed / chains, 6) if chains else None,
        'raw_observed': raw_observed,
        'raw_failed': raw_failed,
        'collapsed_observations': raw_observed - chains,
        'chains_failed_any': sum(stat['chains_failed_any'] for stat in by_route.values()),
        'by_route': {route: dict(stat) for route, stat in sorted(by_route.items())},
    }
