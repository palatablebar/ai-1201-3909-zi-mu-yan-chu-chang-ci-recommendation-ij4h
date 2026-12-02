import json
import subprocess
import sys
import threading
from http.server import HTTPStatus
from urllib.error import HTTPError
from urllib.request import Request as Call, urlopen

from captionspot.booking_receipts.contracts import RunKey
from captionspot.booking_receipts.retry import SHORT_RETRY_WINDOW, chain_identity
from captionspot.http_api import Server
from captionspot.model import Conflict, Request
from tests.fixture import Base, DEGRADED, QUERY, REGISTRY


def payload(request_id, at, **overrides):
    body = {**QUERY, 'request_id': request_id, 'at': at}
    body.update(overrides)
    return body


def outcome(run, event, at, failed):
    return {'event': event, 'run': run, 'epoch': 1, 'at': at, 'failed': failed}


class TestRequestBindingConflict(Base):
    def test_same_request_id_new_time_conflicts_and_keeps_receipt(self):
        self.publish()
        first = self.desk.find(QUERY)
        self.assertEqual(first['run'], 'day-shift')
        with self.assertRaisesRegex(Conflict, 'REUSED_REQUEST_ID'):
            self.desk.find({**QUERY, 'at': QUERY['at'] + 30})

        original = self.desk.receipts.recall_decision(1, 'day-shift')
        self.assertEqual(original['at'], QUERY['at'])
        self.assertEqual(original['response']['at'], QUERY['at'])
        self.assertEqual([item['key'] for item in original['response']['items']], ['first', 'backup'])
        self.assertEqual(self.desk.receipts.summary(1)['requests'], 1)

        key = RunKey.build(Request.parse(QUERY), self.desk.catalog.read())
        replayed = self.desk.receipts.replay(key)
        self.assertEqual(replayed['run'], 'day-shift')
        self.assertEqual([item['key'] for item in replayed['items']], ['first', 'backup'])

    def test_same_request_id_changed_conditions_conflicts(self):
        self.publish()
        self.desk.find(QUERY)
        for changed in ({'limit': 2}, {'query': '旧城来信'},
                        {'facets': {**QUERY.get('facets', {}), 'step_free': 'yes'}}):
            with self.subTest(changed=changed):
                with self.assertRaisesRegex(Conflict, 'REUSED_REQUEST_ID'):
                    self.desk.find({**QUERY, **changed})
        self.assertEqual(self.desk.receipts.summary(1)['requests'], 1)

    def test_same_request_id_across_generation_is_recomputed(self):
        self.publish()
        self.desk.find(QUERY)
        self.assertEqual(self.desk.catalog.promote(DEGRADED)['epoch'], 2)
        # Same request number and a later clock, but a new active generation:
        # the binding is scoped to the epoch, so this re-evaluates instead of conflict.
        renewed = self.desk.find({**QUERY, 'at': 12800})
        self.assertEqual((renewed['epoch'], renewed['version'], renewed['run']), (2, 2, 'day-shift'))
        self.assertEqual([item['key'] for item in renewed['items']], ['backup'])
        # The epoch-1 receipt is still the original decision.
        old = self.desk.receipts.recall_decision(1, 'day-shift')
        self.assertEqual(old['at'], QUERY['at'])
        self.assertIn('first', [item['key'] for item in old['response']['items']])

    def test_conflict_over_http_is_409_and_original_served_afterwards(self):
        with Server(('127.0.0.1', 0), self.home) as server:
            runner = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .02})
            runner.start()
            try:
                base = f'http://127.0.0.1:{server.server_port}'

                def post(path, body):
                    req = Call(base + path, data=json.dumps(body).encode(),
                               headers={'Content-Type': 'application/json'})
                    try:
                        with urlopen(req, timeout=3) as res:
                            return res.status, json.load(res)
                    except HTTPError as error:
                        return error.code, json.load(error)

                self.assertEqual(post('/releases', REGISTRY)[0], 200)
                status, first = post('/recommend-seat', QUERY)
                self.assertEqual(status, 200)
                self.assertEqual(first['run'], 'day-shift')
                status, error = post('/recommend-seat', {**QUERY, 'at': QUERY['at'] + 1})
                self.assertEqual(status, HTTPStatus.CONFLICT.value)
                self.assertEqual(error['error'], 'REUSED_REQUEST_ID')
                status, again = post('/recommend-seat', QUERY)
                self.assertEqual(status, 200)
                self.assertEqual(again, first)
            finally:
                server.shutdown()
                runner.join(timeout=3)


class TestShortWindowRetryIsolation(Base):
    def setUp(self):
        super().setUp()
        self.publish()

    def burst(self, *, mixed=False, gap=10):
        root = self.desk.find(payload('chain-root', 12000))
        runs = [('chain-root', 12000)]
        refreshes = [('refresh-1', 12000 + gap), ('refresh-2', 12000 + 2 * gap),
                     ('refresh-3', 12000 + 3 * gap)]
        answers = [root]
        for rid, at in refreshes:
            answers.append(self.desk.find(payload(rid, at)))
            runs.append((rid, at))
        results = [True, True, False] if mixed else [True, True, True]
        for (rid, at), failed in zip(refreshes, results):
            self.desk.receipts.record_outcome(outcome(rid, f'evt-{rid}', at + 1, failed))
        return answers, runs

    def test_chain_links_time_only_refreshes(self):
        answers, _ = self.burst()
        root, r1, r2, r3 = answers
        self.assertEqual(root['chain'], 'chain-root')
        self.assertEqual((r1['chain'], r1['chain_seq']), ('chain-root', 2))
        self.assertEqual((r2['chain'], r2['chain_seq']), ('chain-root', 3))
        self.assertEqual((r3['chain'], r3['chain_seq']), ('chain-root', 4))

    def test_funnel_collapses_failed_retry_burst_to_one_attempt(self):
        self.burst()
        funnel = self.desk.funnel({'at': 12040})
        window = funnel['windows'][0]
        self.assertEqual(funnel['retry_window_seconds'], SHORT_RETRY_WINDOW)
        # Raw audit counts are untouched.
        self.assertEqual(window['observed'], 3)
        self.assertEqual(window['failed'], 3)
        self.assertEqual(window['error_rate'], 1.0)
        # Short-window retries are isolated as a single logical attempt.
        self.assertEqual(window['retry_chains'], 1)
        self.assertEqual(window['logical_observed'], 1)
        self.assertEqual(window['logical_failed'], 1)
        self.assertEqual(window['logical_error_rate'], 1.0)
        self.assertEqual(window['retry_observations'], 2)
        route = window['isolated']['by_route']['standard']
        self.assertEqual(route['chains'], 1)
        self.assertEqual(route['raw_observed'], 3)
        self.assertEqual(route['collapsed_observations'], 2)

    def test_terminal_outcome_decides_mixed_retry_chain(self):
        self.burst(mixed=True)
        window = self.desk.funnel({'at': 12040})['windows'][0]
        self.assertEqual(window['observed'], 3)
        self.assertEqual(window['failed'], 2)
        self.assertAlmostEqual(window['error_rate'], 2 / 3, places=6)
        self.assertEqual(window['logical_observed'], 1)
        self.assertEqual(window['logical_failed'], 0)
        self.assertEqual(window['logical_error_rate'], 0.0)
        self.assertEqual(window['isolated']['chains_failed_any'], 1)

    def test_refreshes_beyond_short_window_stay_separate_chains(self):
        self.desk.find(payload('gap-root', 12000))
        self.desk.receipts.record_outcome(outcome('gap-root', 'evt-gap-root', 12001, True))
        self.desk.find(payload('gap-late', 12000 + SHORT_RETRY_WINDOW + 1))
        self.desk.receipts.record_outcome(outcome('gap-late', 'evt-gap-late',
                                                 12000 + SHORT_RETRY_WINDOW + 2, True))
        funnel = self.desk.funnel({'at': 12000 + SHORT_RETRY_WINDOW + 11})
        wide = funnel['windows'][1]  # 1800s window covers both bursts
        self.assertEqual(wide['observed'], 2)
        self.assertEqual(wide['retry_chains'], 2)
        self.assertEqual(wide['logical_observed'], 2)
        self.assertEqual(wide['logical_failed'], 2)
        narrow = funnel['windows'][0]  # 300s window only sees the late burst
        self.assertEqual(narrow['observed'], 1)
        self.assertEqual(narrow['retry_chains'], 1)

    def test_chain_assignment_boundary_is_inclusive(self):
        prior = [{'chain': 'root', 'run': 'root', 'at': 1000, 'chain_seq': 1}]
        self.assertEqual(chain_identity(prior, 'same-edge', 1300), ('root', 2))
        chain, seq = chain_identity(prior, 'far', 1301)
        self.assertEqual((chain, seq), ('far', 1))

    def test_isolation_survives_process_restart(self):
        self.burst()
        reopened = self.restart()
        window = reopened.funnel({'at': 12040})['windows'][0]
        self.assertEqual(window['logical_observed'], 1)
        self.assertEqual(window['logical_failed'], 1)
        timeline = reopened.receipts.timeline(1, 12000, 20)
        self.assertEqual({row['chain'] for row in timeline}, {'chain-root'})
        self.assertEqual(len(timeline), 4)

    def test_funnel_cli_subcommand_reports_isolation(self):
        self.burst()
        spec = json.dumps({'at': 12040})
        request_file = self.home / 'funnel-request.json'
        request_file.write_text(spec, encoding='utf-8')
        output = subprocess.check_output(
            [sys.executable, '-m', 'captionspot', '--state', str(self.home),
             'funnel', str(request_file)], text=True)
        result = json.loads(output)
        self.assertEqual(result['epoch'], 1)
        self.assertEqual(result['windows'][0]['logical_observed'], 1)
        self.assertEqual(result['windows'][0]['logical_failed'], 1)


class TestBoundaryCrossingRecompute(Base):
    def test_crossing_cutoff_recomputes_and_eliminates_session(self):
        self.publish()
        early = self.desk.find(payload('cut-early', 14639))
        self.assertIn('first', [item['key'] for item in early['items']])
        self.assertEqual(early['freshness']['boundary_eliminated'], [])

        late = self.desk.find(payload('cut-late', 14640))
        self.assertNotIn('first', [item['key'] for item in late['items']])
        self.assertEqual(late['filtered']['MISSED_RELEASE_CUTOFF'], 1)
        self.assertIn({'key': 'first', 'reason': 'MISSED_RELEASE_CUTOFF'},
                      late['freshness']['boundary_eliminated'])
        # The new request is a fresh decision, not a replay of the early receipt.
        self.assertEqual((late['run'], late['at']), ('cut-late', 14640))

        at_end = self.desk.find(payload('cut-end', 14700))
        self.assertEqual(at_end['filtered']['OUTSIDE_VALIDITY'], 1)
        self.assertEqual(at_end['freshness']['boundary_eliminated'][0]['reason'], 'OUTSIDE_VALIDITY')

        # The pre-crossing receipt remains intact for audit reproduction.
        preserved = self.desk.receipts.recall_decision(1, 'cut-early')
        self.assertEqual(preserved['at'], 14639)
        self.assertIn('first', [item['key'] for item in preserved['response']['items']])

    def test_crossing_forecast_expiry_downgrades_session(self):
        registry = json.loads(json.dumps(REGISTRY))
        registry['expected_epoch'] = 0
        registry['policy']['signal'] = {'baseline': 0.72, 'history': 60}
        self.desk.catalog.promote(registry)

        fresh = self.desk.find(payload('forecast-fresh', 12000))
        first_fresh = next(item for item in fresh['items'] if item['key'] == 'first')
        self.assertAlmostEqual(first_fresh['score'], 0.95958, places=5)
        self.assertIn('FEATURE_V2',
                      [e.get('origin') for e in first_fresh['evidence'] if e['type'] == 'signal'])

        stale = self.desk.find(payload('forecast-stale', 12100))
        first_stale = next(item for item in stale['items'] if item['key'] == 'first')
        origins = [e.get('origin') for e in first_stale['evidence'] if e['type'] == 'signal']
        self.assertTrue(any(origin and 'EXPIRED_SIGNAL' in origin for origin in origins))
        self.assertLess(first_stale['score'], first_fresh['score'])
        self.assertIn('first', stale['freshness']['forecast_expired'])
        downgraded = {entry['key']: entry for entry in stale['freshness']['downgraded']}
        self.assertIn('first', downgraded)
        self.assertIn('EXPIRED_SIGNAL', downgraded['first']['origin'])
