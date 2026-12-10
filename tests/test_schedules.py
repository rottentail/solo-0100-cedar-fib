"""In-process tests for the durable scheduled-release flow.

Run from the repository root:
    python3 -m unittest discover -s tests -v
"""
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from cedarfib.errors import DamagedVolume, Fault
from cedarfib.httpd import Server
from cedarfib.jobs import Jobs
from cedarfib.routes import Routes
from cedarfib.schedules import (CANCELLED, CONFLICT, EXECUTED, WAITING,
                                Scheduler)
from cedarfib.volume import Volume


def ms_ahead(seconds):
    return int(time.time() * 1000) + int(seconds * 1000)


BATCH = [{'prefix': '198.51.100.0/24', 'outlet': 'amber'},
         {'prefix': '2001:db8::/32', 'outlet': 'quartz'}]


class SchedulerCoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='cedar-test-sch-')
        self.root = self.tmp.name
        self.volume = Volume(self.root)
        self.scheduler = Scheduler(self.volume, tick_seconds=0.01)
        self.scheduler.start()

    def tearDown(self):
        if self.scheduler is not None:
            self.scheduler.close()
        if self.volume is not None:
            self.volume.close()
        self.tmp.cleanup()

    def wait_for(self, sid, state, deadline=5):
        until = time.monotonic() + deadline
        while time.monotonic() < until:
            record = self.scheduler.get(key=sid)
            if record['state'] == state:
                return record
            time.sleep(0.01)
        self.fail(f'schedule {sid} never reached {state}: {record}')

    def test_create_validates_time_and_batch(self):
        with self.assertRaises(Fault) as ctx:
            self.scheduler.create({'base': 0, 'request': 'no-time', 'changes': BATCH})
        self.assertEqual(ctx.exception.code, 'schedule-time')
        with self.assertRaises(Fault) as ctx:
            self.scheduler.create({'run_at': 'soon', 'base': 0, 'request': 'bad',
                                   'changes': BATCH})
        self.assertEqual(ctx.exception.status, 422)
        with self.assertRaises(Fault):
            self.scheduler.create({'run_at': ms_ahead(1), 'base': 0,
                                    'request': 'bad prefix!', 'changes': BATCH})
        with self.assertRaises(Fault):
            self.scheduler.create({'run_at': ms_ahead(1), 'base': 0, 'request': 'bad-batch',
                                   'changes': [{'prefix': 'nope', 'outlet': 'x'}]})

    def test_due_executes_once_and_replays_idempotently(self):
        wire, created = self.scheduler.create(
            {'run_at': ms_ahead(0.15), 'base': 0, 'request': 'core-exec', 'changes': BATCH})
        self.assertTrue(created)
        self.assertEqual(wire['state'], WAITING)
        final = self.wait_for(wire['id'], EXECUTED)
        self.assertEqual(final['revision'], 1)
        self.assertFalse(final['repeated'])
        receipt = self.volume.receipt('core-exec')
        self.assertEqual(receipt['revision'], 1)
        # Re-posting the same schedule request+content returns the same record.
        replay, created_replay = self.scheduler.create(
            {'run_at': ms_ahead(0.15), 'base': 0, 'request': 'core-exec', 'changes': BATCH})
        self.assertFalse(created_replay)
        self.assertEqual(replay['id'], wire['id'])
        self.assertEqual(replay['state'], EXECUTED)
        # Different content under the same request id is rejected.
        with self.assertRaises(Fault) as ctx:
            self.scheduler.create({'run_at': ms_ahead(60), 'base': 0,
                                   'request': 'core-exec',
                                   'changes': [{'prefix': '1.2.3.0/24', 'outlet': 'x'}]})
        self.assertEqual(ctx.exception.code, 'request-reused')
        self.assertEqual(self.volume.inspect()['revision'], 1)

    def test_stale_base_conflict_keeps_batch_and_names_winner(self):
        winner, _ = self.scheduler.create(
            {'run_at': ms_ahead(0.12), 'base': 0, 'request': 'core-winner',
             'changes': [{'prefix': '10.0.0.0/16', 'outlet': 'win'}]})
        loser, _ = self.scheduler.create(
            {'run_at': ms_ahead(0.18), 'base': 0, 'request': 'core-loser',
             'changes': [{'prefix': '10.1.0.0/16', 'outlet': 'lose'}]})
        wf = self.wait_for(winner['id'], EXECUTED)
        lf = self.wait_for(loser['id'], CONFLICT)
        self.assertEqual(wf['revision'], 1)
        self.assertEqual(lf['conflict']['code'], 'stale-base')
        self.assertEqual(lf['conflict']['current_revision'], 1)
        self.assertEqual(lf['conflict']['winner_request'], 'core-winner')
        self.assertEqual(lf['conflict']['winner_revision'], 1)
        kept = self.scheduler.get(key=loser['id'])
        self.assertEqual(kept['changes'], [{'prefix': '10.1.0.0/16', 'outlet': 'lose'}])
        with self.assertRaises(Fault):
            self.volume.receipt('core-loser')

    def test_cancel_is_durable_across_restart(self):
        wire, _ = self.scheduler.create(
            {'run_at': ms_ahead(3600), 'base': 0, 'request': 'core-cancel', 'changes': BATCH})
        cancelled = self.scheduler.cancel({'id': wire['id']})
        self.assertEqual(cancelled['state'], CANCELLED)
        self.assertTrue(cancelled['cancel']['applied'])
        self.scheduler.close()
        self.volume.close()
        self.scheduler = None
        self.volume = None

        volume2 = Volume(self.root)
        scheduler2 = Scheduler(volume2, tick_seconds=0.01)
        try:
            record = scheduler2.get(request='core-cancel')
            self.assertEqual(record['state'], CANCELLED)
            # An overdue sweep must not resurrect a cancelled schedule.
            scheduler2.sweep()
            self.assertEqual(scheduler2.get(request='core-cancel')['state'], CANCELLED)
            with self.assertRaises(Fault):
                volume2.receipt('core-cancel')
        finally:
            scheduler2.close()
            volume2.close()

    def test_corrupt_schedule_document_refuses_startup(self):
        Path(self.root, 'cedar.schedules').write_bytes(
            b'0' * 64 + b'\n{"format":"cedar-schedules-1","records":[]}')
        with self.assertRaises(DamagedVolume):
            Scheduler(self.volume)


class ArbitrationTests(unittest.TestCase):
    """Cancel vs due execution linearization with a stopped worker thread."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='cedar-test-race-')
        self.volume = Volume(self.tmp.name)
        self.scheduler = Scheduler(self.volume, tick_seconds=10)  # no background sweep

    def tearDown(self):
        self.scheduler.close()
        self.volume.close()
        self.tmp.cleanup()

    def test_concurrent_cancel_and_fire_have_one_winner(self):
        for round_index in range(20):
            current = self.volume.inspect()['revision']
            wire, _ = self.scheduler.create(
                {'run_at': ms_ahead(3600), 'base': current,
                 'request': f'race-{round_index}',
                 'changes': [{'prefix': f'10.{round_index}.0.0/16', 'outlet': f'r{round_index}'}]})
            sid = wire['id']
            barrier = threading.Barrier(2)
            outcomes = {}

            def fire():
                barrier.wait()
                outcomes['fire'] = self.scheduler.fire(sid).state

            def cancel():
                barrier.wait()
                outcomes['cancel'] = self.scheduler.cancel({'id': sid})['state']

            t1 = threading.Thread(target=fire)
            t2 = threading.Thread(target=cancel)
            t1.start(); t2.start(); t1.join(); t2.join()

            final = self.scheduler.get(key=sid)
            self.assertIn(final['state'], (EXECUTED, CANCELLED))
            if final['state'] == EXECUTED:
                self.assertEqual(final['revision'], current + 1)
                receipt = self.volume.receipt(f'race-{round_index}')
                self.assertEqual(receipt['revision'], current + 1)
                # Cancel reported that it did not apply.
                self.assertFalse(final['cancel']['applied'])
            else:
                with self.assertRaises(Fault):
                    self.volume.receipt(f'race-{round_index}')
                self.assertTrue(final['cancel']['applied'])
        self.assertEqual(self.volume.inspect()['revision'],
                         sum(1 for i in range(20)
                             if self.scheduler.get(request=f'race-{i}')['state'] == EXECUTED))


class HttpScheduleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='cedar-test-http-')
        self.volume = Volume(self.tmp.name)
        self.jobs = Jobs(self.volume)
        self.scheduler = Scheduler(self.volume, tick_seconds=0.02)
        self.routes = Routes(self.volume, self.jobs, self.scheduler)
        self.server = Server(('127.0.0.1', 0), self.routes)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={'poll_interval': 0.02}, daemon=True)
        self.thread.start()
        self.scheduler.start()
        self.base = f'http://127.0.0.1:{self.port}/cedar/v1/'

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.scheduler.close()
        self.jobs.close()
        self.volume.close()
        self.tmp.cleanup()

    def call(self, operation, payload=None, query=None):
        url = self.base + operation
        if query:
            from urllib.parse import urlencode
            url += '?' + urlencode(query)
        data = json.dumps(payload).encode() if payload is not None else None
        headers = {'Content-Type': 'application/json'} if data is not None else {}
        request = urllib.request.Request(url, data=data, headers=headers,
                                         method='POST' if data is not None else 'GET')
        try:
            with urllib.request.urlopen(request, timeout=5) as reply:
                return reply.status, json.loads(reply.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_http_flow_aliases_and_assets(self):
        status, page = self.call('schedule', {'run_at': ms_ahead(0.2), 'base': 0,
                                              'request': 'http-one', 'changes': BATCH})
        self.assertEqual(status, 201)
        sid = page['id']
        status, listed = self.call('schedules')
        self.assertEqual(status, 200)
        self.assertEqual(listed['count'], 1)
        status, detail = self.call('schedule', query={'id': sid})
        self.assertEqual(status, 200)
        self.assertEqual(detail['request'], 'http-one')
        for _ in range(50):
            status, record = self.call('schedule', query={'id': sid})
            if record['state'] != WAITING:
                break
            time.sleep(0.02)
        self.assertEqual(record['state'], EXECUTED, record)
        self.assertEqual(record['revision'], 1)
        status, receipt = self.call('receipt', query={'request': 'http-one'})
        self.assertEqual(status, 200)
        self.assertEqual(receipt['revision'], 1)

        status, created = self.call('schedules', {'run_at': ms_ahead(3600), 'base': 1,
                                                   'request': 'http-two', 'changes': BATCH})
        self.assertEqual(status, 201)
        status, cancelled = self.call('cancel-schedule', {'schedule_id': created['id']})
        self.assertEqual(status, 200)
        self.assertEqual(cancelled['state'], CANCELLED)

        status, state = self.call('state')
        self.assertEqual(status, 200)
        self.assertEqual(state['schedules']['total'], 2)
        self.assertEqual(state['schedules']['cancelled'], 1)
        self.assertEqual(state['schedules']['executed'], 1)

        with urllib.request.urlopen(f'http://127.0.0.1:{self.port}/', timeout=5) as reply:
            self.assertIn('schedule-zone', reply.read().decode())
        with urllib.request.urlopen(
                f'http://127.0.0.1:{self.port}/cedar-ui/schedule.js', timeout=5) as reply:
            self.assertEqual(reply.status, 200)
            self.assertIn('mountSchedule', reply.read().decode())

    def test_http_validation_errors(self):
        status, body = self.call('schedule', {'base': 0, 'request': 'x', 'changes': BATCH})
        self.assertEqual(status, 422)
        self.assertEqual(body['code'], 'schedule-time')
        status, body = self.call('schedule', {'run_at': 'nope', 'base': 0,
                                               'request': 'x', 'changes': BATCH})
        self.assertEqual(status, 422)
        self.assertEqual(body['code'], 'schedule-time')
        status, body = self.call('nope-route')
        self.assertEqual(status, 404)
        self.assertEqual(body['code'], 'route')


if __name__ == '__main__':
    unittest.main()
