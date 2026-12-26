#!/usr/bin/env python3
"""Offline-Selbsttest für xiaomi_unlock_termux.py.

Prüft die portierte Kernlogik (Parsing, Token-Handling, Zeitmathematik,
lokales Buch und den run_batch-Ablauf) ohne Zugriff auf Xiaomi oder NTP.
Nutzung:  python3 selftest.py
"""
import importlib.util
import json
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path

PATH = Path(__file__).resolve().parent / 'xiaomi_unlock_termux.py'
spec = importlib.util.spec_from_file_location('xut', PATH)
app = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = app
spec.loader.exec_module(app)


class FakeClock:
    def __init__(self, timestamp=1000.0):
        self._ts = timestamp

    def now(self):
        return self._ts

    def wait_until(self, target, cancel):
        if cancel.is_set():
            return False
        self._ts = max(self._ts, target)
        return True


class FakeClient:
    def __init__(self, outcomes=None, state='ready'):
        self.outcomes = list(outcomes or [])
        self.state = app.Outcome(state, state)
        self.sends = 0
        self.checks = 0

    def identify(self, credential):
        return '12345'

    def status(self, credential, cancel=None):
        self.checks += 1
        return self.state

    def apply(self, credential, deadline=None):
        self.sends += 1
        return self.outcomes.pop(0)


def collect():
    events = []
    return events, (lambda kind, value: events.append((kind, value)))


class _FakeResp:
    def __init__(self, method, url, posts):
        self.headers = {}
        if method == 'POST' and '/apply/bl-auth' in url:
            posts[0] += 1
            payload = {"code": 0, "data": {"apply_result": 1}}
        elif '/user/bl-switch/state' in url:
            payload = {"code": 0, "data": {"is_pass": 4, "button_state": 1}}
        else:
            payload = {"code": 0, "data": {}}
        self.status = 200
        self.data = json.dumps(payload).encode()

    def release_conn(self):
        pass


class _FakeHTTP:
    def __init__(self):
        self.posts = [0]

    def request(self, method, url, headers=None, body=None, **kw):
        return _FakeResp(method, url, self.posts)

    def clear(self):
        pass


class TokenTests(unittest.TestCase):
    def test_valid_token(self):
        self.assertTrue(app.valid_token('abc123DEF'))
        for bad in ['', 'N/A', '1', 'a;b', 'a,b', 'a"b', 'a\\b', 'a\nb', 'x' * 9000]:
            self.assertFalse(app.valid_token(bad), bad)

    def test_clean_token_plain(self):
        self.assertEqual(app.clean_token('  tok3n  '), 'tok3n')
        self.assertEqual(app.clean_token('"tok3n"'), 'tok3n')

    def test_clean_token_from_cookie_string(self):
        raw = 'foo=1; new_bbs_serviceToken=THE_TOKEN; versionCode=500411;'
        self.assertEqual(app.clean_token(raw), 'THE_TOKEN')

    def test_clean_token_from_named_pair(self):
        self.assertEqual(app.clean_token('new_bbs_serviceToken=ABC'), 'ABC')

    def test_clean_token_preserves_equals_in_value(self):
        # Tokens may contain '=' (base64 padding). It must never be split off.
        self.assertEqual(app.clean_token('AbC12='), 'AbC12=')
        self.assertEqual(app.clean_token('a+b/c=='), 'a+b/c==')
        self.assertEqual(app.clean_token('new_bbs_serviceToken=ABC=; versionCode=1'), 'ABC=')
        self.assertEqual(app.clean_token('"x1y2=z3="'), 'x1y2=z3=')

    def test_url_decode(self):
        # The real-world case: '=' arrives as '%3D', '+' as '%2B', '/' as '%2F'.
        self.assertEqual(app.maybe_url_decode('Pdb123%3D'), ('Pdb123=', True))
        self.assertEqual(app.maybe_url_decode('a%2Bb%2Fc%3D'), ('a+b/c=', True))
        # Nothing to decode -> unchanged, not flagged.
        self.assertEqual(app.maybe_url_decode('Pdb123='), ('Pdb123=', False))
        self.assertEqual(app.maybe_url_decode('plainTOKEN'), ('plainTOKEN', False))
        # A decode that would introduce an illegal char (';') is rejected.
        self.assertEqual(app.maybe_url_decode('a%3Bb'), ('a%3Bb', False))

    def test_cookie_json_export(self):
        export = json.dumps([
            {"domain": "c.mi.com", "name": "other", "value": "nope"},
            {"domain": "c.mi.com", "name": "new_bbs_serviceToken", "value": "SHORT"},
            {"domain": ".mi.com", "name": "new_bbs_serviceToken", "value": "LONG_FULL_VALUE%3D"},
        ])
        self.assertEqual(app.extract_token_from_cookie_json(export), 'LONG_FULL_VALUE%3D')

    def test_cookie_json_single_and_nested(self):
        self.assertEqual(app.extract_token_from_cookie_json(
            '{"name":"new_bbs_serviceToken","value":"ABC123"}'), 'ABC123')
        self.assertEqual(app.extract_token_from_cookie_json(
            '{"cookies":[{"name":"new_bbs_serviceToken","value":"XYZ"}]}'), 'XYZ')
        self.assertIsNone(app.extract_token_from_cookie_json('[{"name":"foo","value":"bar"}]'))
        self.assertIsNone(app.extract_token_from_cookie_json('not json'))

    def test_token_from_blob(self):
        self.assertEqual(app.token_from_blob(
            '[{"domain":".mi.com","name":"new_bbs_serviceToken","value":"JV%3D"}]'), 'JV%3D')
        self.assertEqual(app.token_from_blob('foo=1; new_bbs_serviceToken=HdR=; v=2'), 'HdR=')
        self.assertEqual(app.token_from_blob('  plainTOKEN123  '), 'plainTOKEN123')

    def test_token_reject_reason(self):
        self.assertIn('empty', app.token_reject_reason(''))
        self.assertIn('SPACE', app.token_reject_reason('abc def'))
        self.assertIn('NON-ASCII', app.token_reject_reason('abcé'))


class DeadlineTests(unittest.TestCase):
    def test_variants(self):
        app.LANGUAGE = 'en'
        self.assertEqual(app.render(app.display_deadline('12/31')), '31 Dec')
        self.assertEqual(app.render(app.display_deadline('1/2/2026')), '02 Jan/2026')
        self.assertIn('Beijing', app.render(app.display_deadline('1/2 09:30')))
        self.assertEqual(app.render(app.display_deadline('garbage')),
                         app.CATALOG['en']['deadline_unknown'])
        app.LANGUAGE = 'de'
        self.assertEqual(app.render(app.display_deadline('12/31')), '31.12')


class StatusTests(unittest.TestCase):
    def test_states(self):
        self.assertEqual(app.parse_status({'code': 0, 'data': {'is_pass': 4, 'button_state': 1}}).kind, 'ready')
        self.assertEqual(app.parse_status({'code': 0, 'data': {'is_pass': 4, 'button_state': 2, 'deadline_format': '1/2'}}).kind, 'blocked')
        self.assertEqual(app.parse_status({'code': 0, 'data': {'is_pass': 4, 'button_state': 3}}).kind, 'young')
        self.assertEqual(app.parse_status({'code': 0, 'data': {'is_pass': 1, 'deadline_format': '1/2'}}).kind, 'approved')
        self.assertEqual(app.parse_status({'code': 100004}).kind, 'expired')
        for bad in [{}, {'code': 9, 'data': {'is_pass': 4, 'button_state': 1}},
                    {'code': 0, 'data': None}, {'code': 0, 'data': {'is_pass': 4, 'button_state': 9}},
                    {'code': 0, 'data': {'is_pass': 'x'}}]:
            self.assertEqual(app.parse_status(bad).kind, 'error', bad)

    def test_private_fields_never_leak(self):
        payload = {'code': 0, 'data': {'is_pass': 3, 'token': 'secret', 'email': 'a@b.test'}}
        rendered = app.render(app.parse_status(payload).message)
        self.assertNotIn('secret', rendered)
        self.assertNotIn('a@b.test', rendered)


class ApplicationTests(unittest.TestCase):
    def test_codes(self):
        self.assertEqual(app.parse_application({'code': 0, 'data': {'apply_result': 1}}).kind, 'approved')
        self.assertEqual(app.parse_application({'code': 0, 'data': {'apply_result': 3, 'deadline_format': '1/2'}}).kind, 'quota')
        self.assertEqual(app.parse_application({'code': 0, 'data': {'apply_result': 4, 'deadline_format': '1/2'}}).kind, 'blocked')
        self.assertEqual(app.parse_application({'code': 0, 'data': {'apply_result': 5}}).kind, 'deferred')
        self.assertEqual(app.parse_application({'code': 0, 'data': {'apply_result': 6}}).kind, 'cooldown')
        self.assertEqual(app.parse_application({'code': 100003}).kind, 'verify')
        self.assertEqual(app.parse_application({'code': 100004}).kind, 'expired')
        self.assertEqual(app.parse_application({'code': 100001, 'msg': 'need login'}).kind, 'expired')
        self.assertEqual(app.parse_application({'code': 100001}).kind, 'parameters')
        self.assertEqual(app.parse_application({'code': 100002}).kind, 'csrf')
        self.assertEqual(app.parse_application('not-a-dict').kind, 'uncertain')


class IdentityTests(unittest.TestCase):
    def test_identity(self):
        self.assertEqual(app.parse_identity({'code': 0, 'data': {'user_id': 42}}).account_id, '42')
        self.assertEqual(app.parse_identity({'code': 0, 'data': {'userId': 'abc'}}).account_id, 'abc')
        self.assertEqual(app.parse_identity({'code': 0, 'data': {'user_id': 1, 'userId': 2}}).kind, 'error')
        self.assertEqual(app.parse_identity({'code': 0, 'data': {'user_id': 0}}).kind, 'error')
        self.assertEqual(app.parse_identity({'code': 9, 'data': {}}).kind, 'error')


class ClockTests(unittest.TestCase):
    def test_next_midnight_is_beijing(self):
        ts = app.next_midnight(1000.0)
        dt = datetime.fromtimestamp(ts, app.BEIJING)
        self.assertEqual((dt.hour, dt.minute, dt.second), (0, 0, 0))
        self.assertGreater(ts, 1000.0)

    def test_synced_clock_reanchor_rejects_big_jump(self):
        base = app.SyncedClock(1000.0)

        class Other:
            def now(self):
                return 1000.5
        self.assertAlmostEqual(base.reanchor(Other()), 0.5, delta=0.2)

        class Far:
            def now(self):
                return 9999.0
        with self.assertRaises(app.UserError):
            base.reanchor(Far())

    def test_wait_until_honours_cancel(self):
        clk = app.SyncedClock(1000.0)
        ev = threading.Event()
        ev.set()
        self.assertFalse(clk.wait_until(clk.now() + 100, ev))


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.ledger = app.AttemptLedger(Path(self.dir.name) / 'a.sqlite3')

    def tearDown(self):
        self.dir.cleanup()

    def test_one_per_day(self):
        now = 1_700_000_000.0
        self.assertIsNone(self.ledger.reserve('acct', now, target=now))
        # Second reservation same Beijing day is blocked.
        guard = self.ledger.reserve('acct', now, target=now)
        self.assertEqual(guard.kind, 'local_limit')

    def test_release_frees_slot(self):
        now = 1_700_000_000.0
        self.assertIsNone(self.ledger.reserve('acct', now, target=now))
        self.ledger.release('acct', now, now)
        self.assertIsNone(self.ledger.reserve('acct', now, target=now))

    def test_cooldown_blocks(self):
        now = 1_700_000_000.0
        self.ledger.remember('acct', app.Outcome('cooldown', 'x', retry_at=now + 3600), now)
        guard = self.ledger.check('acct', now)
        self.assertEqual(guard.kind, 'cooldown')


class RunBatchTests(unittest.TestCase):
    def setUp(self):
        self.target = 10_000.0
        self.cancel = threading.Event()

    def test_ready_then_approved(self):
        client = FakeClient(outcomes=[app.Outcome('approved', 'ok')], state='ready')
        clock = FakeClock(self.target - 3600)
        events, emit = collect()
        out = app.run_batch(client, app.Credential('tok'), clock, self.target, 1,
                            self.cancel, emit, resynchronize=None, lead=0.0)
        self.assertEqual(out.kind, 'approved')
        self.assertEqual(client.sends, 1)

    def test_not_ready_sends_nothing(self):
        client = FakeClient(state='blocked')
        clock = FakeClock(self.target - 3600)
        events, emit = collect()
        out = app.run_batch(client, app.Credential('tok'), clock, self.target, 1,
                            self.cancel, emit, resynchronize=None, lead=0.0)
        self.assertEqual(out.kind, 'blocked')
        self.assertEqual(client.sends, 0)

    def test_connect_failed_is_retried(self):
        client = FakeClient(outcomes=[app.Outcome('connect_failed', 'x'),
                                      app.Outcome('approved', 'ok')], state='ready')
        clock = FakeClock(self.target - 3600)
        events, emit = collect()
        out = app.run_batch(client, app.Credential('tok'), clock, self.target, 1,
                            self.cancel, emit, resynchronize=None, lead=0.0)
        self.assertEqual(out.kind, 'approved')
        self.assertEqual(client.sends, 2)

    def test_cancel_before_send(self):
        client = FakeClient(outcomes=[app.Outcome('approved', 'ok')], state='ready')
        clock = FakeClock(self.target - 3600)
        self.cancel.set()
        events, emit = collect()
        out = app.run_batch(client, app.Credential('tok'), clock, self.target, 1,
                            self.cancel, emit, resynchronize=None, lead=0.0)
        self.assertEqual(out.kind, 'cancelled')
        self.assertEqual(client.sends, 0)


class DispatchTests(unittest.TestCase):
    """Regression: apply() must not refuse with 'prepare_early' when the client
    uses the same synchronized clock as the scheduler (now=clock.now)."""

    def test_apply_fires_at_target_with_synced_clock_ahead_of_system(self):
        # Synced clock 50 ms ahead of the system clock: the old bug (apply using
        # time.time) fired a hair early and returned 'prepare_early'.
        clock = app.SyncedClock(time.time() + 0.050)
        http = _FakeHTTP()
        client = app.MiClient(http=http, ledger=None, now=clock.now)
        cred = app.Credential('tok')
        target = clock.now()  # fire immediately
        self.assertIsNone(client.prepare_application(cred, target, lead=0.0))
        out = client.apply(cred, deadline=target + 1.0)
        self.assertEqual(out.kind, 'approved')
        self.assertEqual(http.posts[0], 1)

    def test_apply_with_system_clock_can_refuse_early(self):
        # Demonstrates WHY the wiring matters: a client on the system clock while
        # the target is set from a 500 ms-ahead synced clock refuses to send.
        clock = app.SyncedClock(time.time() + 0.500)
        http = _FakeHTTP()
        client = app.MiClient(http=http, ledger=None, now=time.time)
        cred = app.Credential('tok')
        target = clock.now()
        self.assertIsNone(client.prepare_application(cred, target, lead=0.0))
        out = client.apply(cred, deadline=target + 1.0)
        self.assertEqual(out.kind, 'error')  # prepare_early -> nothing sent
        self.assertEqual(http.posts[0], 0)


class DryRunTests(unittest.TestCase):
    def test_apply_dry_run_sends_nothing(self):
        client = app.MiClient(http=object(), ledger=None, dry_run=True)
        out = client.apply(app.Credential('tok'))
        self.assertEqual(out.kind, 'finished')
        self.assertIn('TEST', app.render(out.message).upper())


# ---------------------------------------------------------------------------
# Aggressiver Burst
# ---------------------------------------------------------------------------

class FakeBurstSender:
    """Stand-in for BurstSender: no sockets, scripted outcomes."""
    def __init__(self, script=None, default='rejected', date=None):
        self.script = list(script or [])
        self.default = default
        self.date = date
        self.calls = 0
        self._lock = threading.Lock()

    def warm(self):
        return self.date

    def send_once(self):
        with self._lock:
            self.calls += 1
            kind = self.script.pop(0) if self.script else self.default
        return app.Outcome(kind, kind), self.date

    def close(self):
        pass


class _FixedClock:
    def __init__(self, t=1700000000.0):
        self.t = t

    def now(self):
        return self.t

    def wait_until(self, target, cancel):
        return not cancel.is_set()


class HttpDateTests(unittest.TestCase):
    def test_parses_rfc1123(self):
        from email.utils import formatdate
        epoch = 1700000000
        self.assertAlmostEqual(app.parse_http_date(formatdate(epoch, usegmt=True)),
                               float(epoch), places=3)

    def test_rejects_junk(self):
        self.assertIsNone(app.parse_http_date('not a date'))
        self.assertIsNone(app.parse_http_date(None))
        self.assertIsNone(app.parse_http_date(''))


class BurstResultTests(unittest.TestCase):
    def test_keeps_most_important(self):
        r = app._BurstResult()
        for kind in ('rejected', 'uncertain', 'rejected', 'quota', 'rejected'):
            r.record(app.Outcome(kind, kind))
        self.assertEqual(r.outcome.kind, 'quota')
        self.assertEqual(r.count, 5)
        self.assertEqual(r.by_kind['rejected'], 3)

    def test_approved_beats_quota(self):
        r = app._BurstResult()
        r.record(app.Outcome('quota', 'q'))
        r.record(app.Outcome('approved', 'a'))
        self.assertEqual(r.outcome.kind, 'approved')


class ServerOffsetTests(unittest.TestCase):
    def test_measures_and_corrects_truncation(self):
        from email.utils import formatdate
        base = 1700000000.0
        sender = FakeBurstSender(date=formatdate(int(base + 3), usegmt=True))
        applied, measured = app._measure_server_offset(
            sender, _FixedClock(base), threading.Event(), 3, None)
        self.assertAlmostEqual(measured, 3.5, delta=0.01)
        self.assertAlmostEqual(applied, 3.5, delta=0.01)

    def test_small_offset_is_ignored(self):
        from email.utils import formatdate
        base = 1700000000.0
        sender = FakeBurstSender(date=formatdate(int(base), usegmt=True))
        applied, measured = app._measure_server_offset(
            sender, _FixedClock(base), threading.Event(), 3, None)
        self.assertAlmostEqual(measured, 0.5, delta=0.01)
        self.assertEqual(applied, 0.0)

    def test_no_date_header(self):
        sender = FakeBurstSender(date=None)
        applied, measured = app._measure_server_offset(
            sender, _FixedClock(), threading.Event(), 2, None)
        self.assertEqual(applied, 0.0)
        self.assertIsNone(measured)


class BurstDispatchTests(unittest.TestCase):
    def test_stops_on_approved(self):
        clock = app.SyncedClock(time.time())
        target = clock.now() + 0.3
        sender = FakeBurstSender(script=['rejected', 'rejected', 'approved'])
        _, emit = collect()
        outcome, sent = app.dispatch_burst(sender, clock, target, threading.Event(),
                                           emit, None, workers=3, lead=0.0,
                                           pre_ms=60, post_ms=150, send=True)
        self.assertEqual(outcome.kind, 'approved')
        self.assertGreaterEqual(sent, 3)

    def test_rejected_window_finishes(self):
        clock = app.SyncedClock(time.time())
        target = clock.now() + 0.3
        sender = FakeBurstSender(default='rejected')
        _, emit = collect()
        outcome, sent = app.dispatch_burst(sender, clock, target, threading.Event(),
                                           emit, None, workers=2, lead=0.0,
                                           pre_ms=40, post_ms=120, send=True)
        self.assertIn(outcome.kind, ('rejected', 'finished'))
        self.assertGreater(sent, 0)

    def test_dry_run_sends_nothing(self):
        clock = app.SyncedClock(time.time())
        target = clock.now() + 0.3
        sender = FakeBurstSender(default='rejected')
        _, emit = collect()
        outcome, sent = app.dispatch_burst(sender, clock, target, threading.Event(),
                                           emit, None, workers=2, lead=0.0,
                                           pre_ms=40, post_ms=120, send=False)
        self.assertEqual(sent, 0)
        self.assertEqual(outcome.kind, 'finished')
        self.assertEqual(sender.calls, 0)

    def test_quota_keeps_firing_through_window(self):
        # Regression: before the midnight reset the server reports the previous
        # day's full quota. The burst must NOT stop on the first 'quota' or it
        # misses the real opening -> keep firing the whole window.
        clock = app.SyncedClock(time.time())
        target = clock.now() + 0.3
        sender = FakeBurstSender(default='quota')
        _, emit = collect()
        outcome, sent = app.dispatch_burst(sender, clock, target, threading.Event(),
                                           emit, None, workers=2, lead=0.0,
                                           pre_ms=50, post_ms=200, send=True)
        self.assertEqual(outcome.kind, 'quota')
        self.assertGreater(sent, 2)  # did not stop on the first quota

    def test_terminal_after_reset_stops(self):
        # A genuinely terminal code (expired) fired AFTER the reset stops the
        # burst via the center gate.
        clock = app.SyncedClock(time.time())
        target = clock.now() + 0.2
        sender = FakeBurstSender(default='expired')
        _, emit = collect()
        outcome, sent = app.dispatch_burst(sender, clock, target, threading.Event(),
                                           emit, None, workers=2, lead=0.0,
                                           pre_ms=0, post_ms=400, send=True)
        self.assertEqual(outcome.kind, 'expired')
        self.assertGreater(sent, 0)

    def test_cooldown_stops_that_worker_only(self):
        clock = app.SyncedClock(time.time())
        target = clock.now() + 0.3
        # every send is a 429 -> each worker fires exactly once then backs off
        sender = FakeBurstSender(default='cooldown')
        _, emit = collect()
        outcome, sent = app.dispatch_burst(sender, clock, target, threading.Event(),
                                           emit, None, workers=3, lead=0.0,
                                           pre_ms=40, post_ms=300, send=True)
        self.assertEqual(outcome.kind, 'cooldown')
        self.assertEqual(sent, 3)  # one per worker, no hammering after 429

    def test_cancel_before_fire(self):
        clock = app.SyncedClock(time.time())
        target = clock.now() + 5.0
        cancel = threading.Event()
        cancel.set()
        sender = FakeBurstSender(default='rejected')
        _, emit = collect()
        outcome, sent = app.dispatch_burst(sender, clock, target, cancel,
                                           emit, None, workers=2, lead=0.0,
                                           pre_ms=40, post_ms=120, send=True)
        self.assertEqual(outcome.kind, 'cancelled')
        self.assertEqual(sent, 0)


class RunBatchDispatchTests(unittest.TestCase):
    def test_ready_calls_dispatch(self):
        target = 1_000_000.0
        clock = FakeClock(target - 3600)
        client = FakeClient(state='ready')
        _, emit = collect()
        seen = {}

        def dispatch(when, lead):
            seen['when'] = when
            seen['lead'] = lead
            return app.Outcome('approved', 'ok')

        outcome = app.run_batch(client, app.Credential('toktoktoktok'), clock, target,
                                1, threading.Event(), emit, resynchronize=None,
                                lead=0.0, dispatch=dispatch)
        self.assertEqual(outcome.kind, 'approved')
        self.assertEqual(seen['when'], target)
        self.assertEqual(seen['lead'], 0.0)

    def test_blocked_status_skips_dispatch(self):
        target = 1_000_000.0
        clock = FakeClock(target - 3600)
        client = FakeClient(state='blocked')
        _, emit = collect()
        called = []
        outcome = app.run_batch(
            client, app.Credential('toktoktoktok'), clock, target, 1,
            threading.Event(), emit, resynchronize=None, lead=0.0,
            dispatch=lambda when, lead: called.append(1) or app.Outcome('approved', 'x'))
        self.assertEqual(outcome.kind, 'blocked')
        self.assertFalse(called)


class ServerBoundaryTests(unittest.TestCase):
    def test_recovers_offset_from_second_boundary(self):
        # Fake server whose Date header = floor(local_now + OFFSET). Sampling
        # across >1 s must recover OFFSET to within the sampling gap.
        from email.utils import formatdate

        OFFSET = 0.2
        clock = app.SyncedClock(time.time())

        class BoundarySender:
            def warm(self_):
                return formatdate(int(clock.now() + OFFSET), usegmt=True)

        off, jitter, n = app._measure_server_boundary(
            BoundarySender(), clock, threading.Event(), seconds=1.3, gap=0.02)
        self.assertIsNotNone(off)
        self.assertGreaterEqual(n, 1)
        self.assertAlmostEqual(off, OFFSET, delta=0.06)

    def test_no_transition_returns_none(self):
        # A sender with no Date header yields no transitions.
        class Blind:
            def warm(self_):
                return None
        off, jitter, n = app._measure_server_boundary(
            Blind(), app.SyncedClock(time.time()), threading.Event(),
            seconds=0.2, gap=0.02)
        self.assertIsNone(off)
        self.assertEqual(n, 0)


class BurstSenderConfigTests(unittest.TestCase):
    def test_short_read_timeout(self):
        sender = app.BurstSender(app.Credential('tok'), 8)
        try:
            self.assertEqual(sender.pool.timeout.read_timeout, app.BURST_READ_SECONDS)
            self.assertLessEqual(app.BURST_READ_SECONDS, 3.0)
        finally:
            sender.close()

    def test_cookie_header_carries_token(self):
        sender = app.BurstSender(app.Credential('MYTOKEN', device_id='DEAD' * 10), 4)
        try:
            self.assertIn('new_bbs_serviceToken=MYTOKEN', sender.post_headers['Cookie'])
            self.assertIn('deviceId=DEAD', sender.post_headers['Cookie'])
            self.assertEqual(sender.post_headers['Content-Type'],
                             'application/json; charset=utf-8')
            self.assertEqual(sender.body, b'{"is_retry":true}')
        finally:
            sender.close()


class _FakeWall:
    """Deterministic wall clock + sleep for daily_loop tests. sleep_until jumps
    straight to the requested epoch (no real waiting) so a multi-night loop runs
    instantly."""
    def __init__(self, start):
        self.t = start

    def now(self):
        return self.t

    def sleep_until(self, epoch, cancel):
        if cancel.is_set():
            return False
        if epoch > self.t:
            self.t = epoch
        return True


class DailyLoopTests(unittest.TestCase):
    def _run(self, acquire, run_night, **kw):
        wall = _FakeWall(1_700_000_000.0)
        calls = []

        def night(token, target):
            calls.append((token, target))
            return run_night(token, target)

        final = app.daily_loop(
            acquire, night, threading.Event(),
            lambda *a, **k: None, lambda *a, **k: None,
            now_fn=wall.now, sleep_until=wall.sleep_until, **kw)
        return final, calls, wall

    def test_stops_on_approved(self):
        kinds = iter(['quota', 'quota', 'approved'])
        final, calls, _ = self._run(lambda: 'tok', lambda t, g: next(kinds))
        self.assertEqual(final, 'approved')
        self.assertEqual(len(calls), 3)

    def test_each_night_is_a_distinct_beijing_day(self):
        kinds = iter(['quota', 'approved'])
        _, calls, _ = self._run(lambda: 'tok', lambda t, g: next(kinds))
        targets = [g for _t, g in calls]
        # Consecutive nights are ~24 h apart.
        self.assertAlmostEqual(targets[1] - targets[0], 86400, delta=5)

    def test_skips_night_without_token(self):
        tokens = iter(['', 'tok'])
        final, calls, _ = self._run(lambda: next(tokens), lambda t, g: 'approved')
        self.assertEqual(final, 'approved')
        self.assertEqual(len(calls), 1)  # the empty night did not call run_night

    def test_max_nights_stops_loop(self):
        final, calls, _ = self._run(lambda: 'tok', lambda t, g: 'quota', max_nights=2)
        self.assertEqual(final, 'quota')
        self.assertEqual(len(calls), 2)

    def test_cancel_during_wait(self):
        # Ctrl+C while waiting for the next night: sleep_until reports cancelled.
        final = app.daily_loop(
            lambda: 'tok', lambda t, g: 'approved', threading.Event(),
            lambda *a, **k: None, lambda *a, **k: None,
            now_fn=_FakeWall(1_700_000_000.0).now,
            sleep_until=lambda epoch, cancel: False)
        self.assertEqual(final, 'cancelled')


class DailyCliTests(unittest.TestCase):
    def test_daily_flag_parses(self):
        args = app.build_parser().parse_args(['--daily'])
        self.assertTrue(args.daily)

    def test_daily_rejects_check_only(self):
        rc = app.main(['--daily', '--check-only', '--token', 'x'])
        self.assertEqual(rc, 2)

    def test_daily_rejects_target_in(self):
        rc = app.main(['--daily', '--target-in', '120', '--token', 'x'])
        self.assertEqual(rc, 2)


if __name__ == '__main__':
    unittest.main(verbosity=2)
