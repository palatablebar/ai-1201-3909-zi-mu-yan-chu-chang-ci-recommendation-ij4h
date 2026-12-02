from collections import Counter
import json

from ..model import Conflict, ContractError, Missing, encoded
from .contracts import Exposure, RunKey
from .handover import Journal, decision
from .retry import SHORT_RETRY_WINDOW


class Receipts:
    def __init__(self, path):
        self.journal = Journal(path)

    @staticmethod
    def _match(row, key):
        if row and row['signature'] != key.request_hash:
            raise Conflict('REUSED_REQUEST_ID')
        return json.loads(row['response']) if row else None

    def replay(self, key):
        with self.journal.open() as conn:
            return self._match(decision(conn, key.epoch, key.request_id), key)

    @staticmethod
    def _assign_chain(conn, key, route):
        """Correlate a fresh run with the short-window retry chain of its conditions.

        Only distinct runs reach here: a reused ``(epoch, request_id)`` with a
        changed body is rejected by :meth:`_match` before the insert.
        """
        if not key.condition_hash:
            return key.request_id, 1
        prior = conn.execute('''SELECT chain, run, chain_seq, at FROM decisions
                                WHERE epoch=? AND route=? AND condition=? AND at<=?
                                ORDER BY at DESC, rowid DESC LIMIT 1''',
                             (key.epoch, route, key.condition_hash, key.at)).fetchone()
        if prior is None or key.at - prior['at'] > SHORT_RETRY_WINDOW:
            return key.request_id, 1
        chain = prior['chain'] or prior['run']
        next_seq = conn.execute('SELECT COALESCE(MAX(chain_seq), 0) + 1 AS next FROM decisions '
                                'WHERE epoch=? AND chain=?', (key.epoch, chain)).fetchone()['next']
        return chain, int(next_seq)

    def save(self, key, route, response):
        envelope = {'run': key.request_id, 'epoch': key.epoch, 'version': key.version, **response}
        with self.journal.open(writer=True) as conn:
            existing = self._match(decision(conn, key.epoch, key.request_id), key)
            if existing is not None:
                return existing
            chain, chain_seq = self._assign_chain(conn, key, route)
            envelope['chain'] = chain
            envelope['chain_seq'] = chain_seq
            conn.execute('''INSERT INTO decisions
                           (epoch, run, signature, at, route, response, condition, chain, chain_seq)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                         (key.epoch, key.request_id, key.request_hash, key.at, route, encoded(envelope),
                          key.condition_hash or '', chain, chain_seq))
        return envelope

    def record_outcome(self, body):
        exp = Exposure.parse(body)
        with self.journal.open(writer=True) as conn:
            origin = decision(conn, exp.epoch, exp.run)
            if origin is None:
                raise Missing('EXPOSURE_NOT_FOUND')
            if origin['at'] > exp.at:
                raise ContractError('OUTCOME_PRECEDES_REQUEST')
            known = conn.execute('SELECT * FROM outcomes WHERE event=? OR (epoch=? AND run=?)', (exp.event, exp.epoch, exp.run)).fetchall()
            expected = (exp.event, exp.epoch, exp.run, exp.at, int(exp.failed), origin['route'])
            if known and (len(known) != 1 or tuple(known[0]) != expected):
                raise Conflict('OUTCOME_ALREADY_RECORDED')
            if not known:
                conn.execute('INSERT INTO outcomes VALUES (?, ?, ?, ?, ?, ?)', expected)
        return {'event': exp.event, 'route': origin['route'], 'duplicate': bool(known)}

    def observations(self, epoch, first, last):
        with self.journal.open() as conn:
            stats = conn.execute('''SELECT route, count(*) AS total, sum(failed) AS failed
                                    FROM outcomes WHERE epoch=? AND at>=? AND at<? GROUP BY route''',
                                 (epoch, first, last))
            return {row['route']: {'total': row['total'], 'failed': row['failed']} for row in stats}

    def chain_rows(self, epoch, first, last):
        """Outcome rows joined to their decision's retry chain for funnel isolation."""
        with self.journal.open() as conn:
            rows = conn.execute('''SELECT o.route AS route, o.at AS outcome_at, o.failed AS failed,
                                          o.event AS event, o.run AS run,
                                          COALESCE(NULLIF(d.chain, ''), d.run) AS chain,
                                          d.at AS request_at, d.condition AS condition
                                   FROM outcomes o
                                   JOIN decisions d ON d.epoch = o.epoch AND d.run = o.run
                                   WHERE o.epoch=? AND o.at>=? AND o.at<?
                                   ORDER BY o.at, d.at, o.run''',
                                (epoch, first, last))
            return [dict(row) for row in rows]

    def summary(self, epoch):
        with self.journal.open() as conn:
            rows = conn.execute('SELECT route, response FROM decisions WHERE epoch=?', (epoch,)).fetchall()
        reasons = Counter()
        routes = Counter()
        for row in rows:
            data = json.loads(row['response'])
            routes[row['route']] += 1
            reasons.update(data.get('filtered', {}))
        return {'requests': len(rows), 'routes': dict(routes), 'filtered': dict(reasons)}

    def recall_decision(self, epoch, run):
        with self.journal.open() as conn:
            row = decision(conn, epoch, run)
            if row is None:
                raise Missing('RUN_NOT_FOUND')
            return {'run': run, 'epoch': epoch, 'at': row['at'], 'route': row['route'],
                    'response': json.loads(row['response'])}

    def timeline(self, epoch, after, limit):
        with self.journal.open() as conn:
            rows = conn.execute('''SELECT run, at, route, chain, chain_seq FROM decisions
                                   WHERE epoch=? AND at>=? ORDER BY at, run LIMIT ?''',
                                (epoch, after, limit)).fetchall()
        return [dict(row) for row in rows]
