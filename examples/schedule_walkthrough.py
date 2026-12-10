"""End-to-end verification for the durable scheduled-release flow.

Run:
    python3 examples/schedule_walkthrough.py all

Each scenario gets a disposable volume and a real HTTP service (subprocess).
The crash scenarios use SIGKILL and restart against the same volume directory,
mirroring the recovery guarantees in PROJECT_SPEC.md.
"""
import argparse
import json
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from walkthrough import Workbench, V4, V6  # noqa: E402

V4 = '198.51.100.129'
V6 = '2001:db8:0:1::1'


def ms_ahead(seconds):
    return int(time.time() * 1000) + int(seconds * 1000)


def schedule(bank, request, base, changes, run_at, expected=201, **extra):
    payload = {'run_at': run_at, 'base': base, 'request': request, 'changes': changes, **extra}
    return bank.call('schedule', payload, expected)


def wait_state(bank, sid, states=('executed', 'conflict', 'cancelled'), deadline=10.0):
    until = time.monotonic() + deadline
    last = None
    while time.monotonic() < until:
        try:
            last = bank.call('schedule', id=sid)
        except (urllib.error.URLError, ConnectionError, OSError):
            time.sleep(0.02)
            continue
        if last['state'] in states:
            return last
        time.sleep(0.02)
    raise RuntimeError(f'schedule {sid} did not reach {states}; last={last}')


def try_receipt(bank, request):
    try:
        return bank.call('receipt', request=request)
    except AssertionError as exc:
        if '404' in str(exc):
            return None
        raise


def raw_get(url, timeout=2):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as reply:
            return reply.status, json.loads(reply.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())
    except (urllib.error.URLError, ConnectionError, OSError):
        return None, None


DUAL_BATCH = [
    {'prefix': '198.51.100.0/24', 'outlet': 'night-amber'},
    {'prefix': '198.51.100.128/25', 'outlet': 'night-flint'},
    {'prefix': '2001:db8::/32', 'outlet': 'night-quartz'},
    {'prefix': '2001:db8:0:1::/64', 'outlet': 'night-spruce'},
    {'prefix': '2001:db8:0:1::1/128', 'outlet': 'night-flint'},
]


def basic(bank):
    run_at = ms_ahead(0.6)
    created = schedule(bank, 'sch-basic-dual', 0, DUAL_BATCH, run_at)
    sid = created['id']
    assert created['state'] == 'waiting' and created['run_at'] == run_at
    assert created['base'] == 0 and created['count'] == 5
    assert len(created['changes']) == 5 and created['digest']
    # The page-facing detail carries the exact time and the whole batch.
    detail = bank.call('schedule', id=sid)
    assert detail['run_at_iso'] and detail['run_at_text'] and detail['changes'] == created['changes']
    final = wait_state(bank, sid)
    assert final['state'] == 'executed', final
    assert final['revision'] == 1 and final['repeated'] is False
    receipt = bank.call('receipt', request='sch-basic-dual')
    assert receipt['revision'] == 1 and receipt['digest'] == final['digest']
    assert bank.probe(V4)['match']['outlet'] == 'night-flint'
    assert bank.probe(V6)['match']['outlet'] == 'night-flint'
    listed = bank.call('schedules')['schedules']
    assert any(item['id'] == sid and item['state'] == 'executed' for item in listed)
    return {'schedule': final['id'], 'revision': final['revision'], 'receipt': receipt,
            'probe_v4': bank.probe(V4)['match']['outlet'], 'probe_v6': bank.probe(V6)['match']['outlet']}


def conflict(bank):
    # Business keeps publishing while schedules wait.
    bank.publish(0, 'business-1', ('10.0.0.0/8', 'biz-east'))
    stale = schedule(bank, 'sch-stale-base', 0,
                     [{'prefix': '198.51.100.128/25', 'outlet': 'old-flint'}], ms_ahead(0.4))
    final = wait_state(bank, stale['id'])
    assert final['state'] == 'conflict', final
    assert final['conflict']['code'] == 'stale-base'
    assert final['conflict']['current_revision'] == 1
    assert final['conflict']['produced_by_request'] == 'business-1'
    # Old content is retained verbatim for operator review.
    kept = bank.call('schedule', id=stale['id'])
    assert kept['changes'] == [{'prefix': '198.51.100.128/25', 'outlet': 'old-flint'}]
    assert try_receipt(bank, 'sch-stale-base') is None
    assert bank.probe('10.1.2.3')['match']['outlet'] == 'biz-east'

    # Two schedules on the same (now current) base: exactly one wins and
    # the loser names the winner schedule and the revision it produced.
    current = bank.call('state')['revision']
    winner = schedule(bank, 'sch-sibling-winner', current,
                     [{'prefix': '172.20.0.0/16', 'outlet': 'winner-out'}], ms_ahead(0.5))
    loser = schedule(bank, 'sch-sibling-loser', current,
                     [{'prefix': '172.21.0.0/16', 'outlet': 'loser-out'}], ms_ahead(0.55))
    wf = wait_state(bank, winner['id'])
    lf = wait_state(bank, loser['id'])
    assert wf['state'] == 'executed' and wf['revision'] == current + 1, wf
    assert lf['state'] == 'conflict' and lf['conflict']['current_revision'] == current + 1, lf
    assert lf['conflict']['winner_id'] == wf['id']
    assert lf['conflict']['winner_request'] == 'sch-sibling-winner'
    assert lf['conflict']['winner_revision'] == current + 1
    assert try_receipt(bank, 'sch-sibling-loser') is None
    assert bank.call('state')['receipts'] == 2  # business-1 + winner
    return {'stale': final['conflict'], 'winner_revision': wf['revision'],
            'loser_witness': lf['conflict']}


def cancel_then_restart(bank):
    run_at = ms_ahead(2.0)
    created = schedule(bank, 'sch-cancel-durable', 0, DUAL_BATCH, run_at)
    sid = created['id']
    cancelled = bank.call('schedule-cancel', {'id': sid}, 200)
    assert cancelled['state'] == 'cancelled' and cancelled['cancel']['applied'] is True
    assert cancelled['cancelled_at'] is not None
    # Abrupt stop immediately after the durable cancel response.
    bank.stop(abrupt=True)
    assert (bank.path / 'cedar.schedules').exists()
    # Restart only after the window time has passed.
    time.sleep(2.2)
    bank.start()
    time.sleep(0.8)
    record = bank.call('schedule', id=sid)
    assert record['state'] == 'cancelled', record
    assert try_receipt(bank, 'sch-cancel-durable') is None
    assert bank.call('state')['revision'] == 0
    # A second restart must still never send it.
    bank.stop(abrupt=True)
    bank.start()
    time.sleep(0.6)
    record2 = bank.call('schedule', id=sid)
    assert record2['state'] == 'cancelled'
    assert try_receipt(bank, 'sch-cancel-durable') is None
    assert bank.call('state')['revision'] == 0
    return {'state': record2['state'], 'revision': bank.call('state')['revision']}


def crash_before_window_restart_overdue(bank):
    run_at = ms_ahead(1.4)
    created = schedule(bank, 'sch-crash-before', 0, DUAL_BATCH, run_at)
    sid = created['id']
    # Stop before the window opens.
    bank.stop(abrupt=True)
    # Machine is down across the due instant; restart after the time passed.
    time.sleep(1.8)
    bank.start()
    final = wait_state(bank, sid, deadline=8)
    assert final['state'] == 'executed', final
    assert final['revision'] == 1, final
    receipt = bank.call('receipt', request='sch-crash-before')
    assert receipt['revision'] == 1
    state = bank.call('state')
    assert state['revision'] == 1 and state['receipts'] == 1
    assert bank.probe(V4)['match']['outlet'] == 'night-flint'
    # Same batch request retry converges on the same receipt and no new generation.
    replay = bank.call('publish',
                       {'base': 0, 'request': 'sch-crash-before', 'changes': DUAL_BATCH}, 200)
    assert replay['repeated'] is True and replay['revision'] == 1
    assert bank.call('state')['revision'] == 1
    return {'terminal': final['state'], 'revision': final['revision'], 'replay_repeated': replay['repeated']}


def crash_around_commit(bank):
    run_at = ms_ahead(0.9)
    created = schedule(bank, 'sch-crash-commit', 0, DUAL_BATCH, run_at)
    sid = created['id']
    # Watch for the receipt becoming visible (commit durable) then kill before
    # the page/schedule terminal state is necessarily observed.
    deadline = time.monotonic() + 1.6
    killed = False
    while time.monotonic() < deadline:
        status, _ = raw_get(bank.url + '/cedar/v1/receipt?request=sch-crash-commit')
        if status == 200:
            time.sleep(0.03)
            bank.stop(abrupt=True)
            killed = True
            break
        time.sleep(0.01)
    if not killed:
        bank.stop(abrupt=True)
    time.sleep(0.3)
    bank.start()
    final = wait_state(bank, sid, deadline=8)
    assert final['state'] == 'executed', final
    assert final['revision'] == 1
    receipt = bank.call('receipt', request='sch-crash-commit')
    assert receipt['revision'] == 1 and receipt['request'] == 'sch-crash-commit'
    state = bank.call('state')
    assert state['revision'] == 1 and state['receipts'] == 1, state
    # Reconciliation must not produce a second receipt even if fire retries.
    again = bank.call('schedule', id=sid)
    assert again['state'] == 'executed' and again['revision'] == 1
    return {'killed_around_commit': killed, 'terminal': final['state'],
            'receipt_revision': receipt['revision'], 'receipts': state['receipts']}


def _unobserved_create_cycle(bank, request, linger):
    """Send a create over a raw socket, never read the response, then kill.

    ``linger`` lets the server process and durably persist the submission
    before the kill (the response itself is never consumed)."""
    from urllib.parse import urlsplit
    import socket
    body = json.dumps({'run_at': ms_ahead(3600), 'base': 0, 'request': request,
                       'changes': DUAL_BATCH}).encode()
    parts = urlsplit(bank.url)
    sock = socket.create_connection((parts.hostname, parts.port), timeout=5)
    try:
        sock.sendall(
            b'POST /cedar/v1/schedule HTTP/1.1\r\nHost: 127.0.0.1\r\n'
            b'Content-Type: application/json\r\nContent-Length: ' + str(len(body)).encode() +
            b'\r\nConnection: close\r\n\r\n' + body)
    finally:
        sock.close()
    if linger:
        time.sleep(linger)
    bank.stop(abrupt=True)
    bank.start()

    def fetch_by_request():
        try:
            return bank.call('schedule', request=request)
        except AssertionError as exc:
            if '404' in str(exc):
                return None
            raise

    landed = None
    deadline = time.monotonic() + 2.5
    while time.monotonic() < deadline:
        landed = fetch_by_request()
        if landed is not None:
            break
        time.sleep(0.05)
    # Retry the identical submission from the page/operator after restart.
    retry_status, retry_body = raw_http_post(bank.url + '/cedar/v1/schedule',
                                            {'run_at': ms_ahead(3600), 'base': 0,
                                             'request': request, 'changes': DUAL_BATCH})
    assert retry_status in (200, 201), (retry_status, retry_body)
    record = fetch_by_request()
    assert record is not None and record['request'] == request
    assert record['state'] == 'waiting'
    raw = (bank.path / 'cedar.schedules').read_bytes()
    document = json.loads(raw.split(b'\n', 1)[1])
    matches = [item for item in document['records'] if item['request'] == request]
    assert len(matches) == 1, len(matches)
    return {'linger_ms': int(linger * 1000), 'landed_before_kill': landed is not None,
            'retry_status': retry_status, 'schedule_id': record['id'],
            'durable_copies': len(matches)}


def create_in_flight_crash(bank):
    # Cycle 1: kill immediately after the bytes hit the loopback (may precede
    # processing). Cycle 2: let the durable create land while the response is
    # still unread, then kill before the page could see the result.
    fast = _unobserved_create_cycle(bank, 'sch-inflight-fast', 0.0)
    durable = _unobserved_create_cycle(bank, 'sch-inflight-durable', 0.6)
    # Both request identities must coexist as exactly one schedule each.
    for request in ('sch-inflight-fast', 'sch-inflight-durable'):
        record = bank.call('schedule', request=request)
        assert record['state'] == 'waiting'
    return {'fast_cycle': fast, 'durable_cycle': durable}


def raw_http_post(url, payload):
    data = json.dumps(payload).encode()
    request = urllib.request.Request(url, data=data,
                                      headers={'Content-Type': 'application/json'}, method='POST')
    try:
        with urllib.request.urlopen(request, timeout=5) as reply:
            return reply.status, json.loads(reply.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def twenty_schedules_sla(bank):
    # 19 far-future schedules coexist with one due, executable target.
    for index in range(19):
        schedule(bank, f'sch-future-{index:02d}', 0,
                 [{'prefix': f'10.{index}.0.0/16', 'outlet': f'future-{index}'}],
                 ms_ahead(3600 + index))
    due_delay = 0.6
    run_at = ms_ahead(due_delay)
    due_monotonic = time.monotonic() + (run_at / 1000 - time.time())
    target = schedule(bank, 'sch-sla-target', 0,
                      [{'prefix': '198.51.100.0/24', 'outlet': 'sla-amber'}], run_at)
    sid = target['id']
    receipt_seen = None
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        status, body = raw_get(bank.url + '/cedar/v1/receipt?request=sch-sla-target')
        if status == 200:
            receipt_seen = body
            break
        time.sleep(0.005)
    assert receipt_seen is not None, 'target receipt never appeared'
    latency_after_due = time.monotonic() - due_monotonic
    assert latency_after_due <= 2.0, f'receipt latency after due {latency_after_due:.3f}s > 2s'
    final = wait_state(bank, sid)
    assert final['state'] == 'executed' and final['revision'] == 1
    listed = bank.call('schedules')['schedules']
    assert len(listed) == 20
    waiting = [item for item in listed if item['state'] == 'waiting']
    assert len(waiting) == 19
    return {'schedules': len(listed), 'latency_after_due_ms': round(latency_after_due * 1000, 1),
            'target_revision': receipt_seen['revision']}


def twenty_same_base(bank):
    run_at = ms_ahead(0.7)
    ids = []
    for index in range(20):
        created = schedule(bank, f'sch-samebase-{index:02d}', 0,
                           [{'prefix': f'172.30.{index}.0/24', 'outlet': f'same-{index:02d}'}],
                           run_at + index)  # stagger ms; order still deterministic
        ids.append((created['id'], f'sch-samebase-{index:02d}'))
    # Make them all effectively simultaneous by also accepting the stagger;
    # settle every record to a terminal state.
    deadline = time.monotonic() + 15
    finals = {}
    while time.monotonic() < deadline and len(finals) < 20:
        listed = bank.call('schedules')['schedules']
        for item in listed:
            if item['request'].startswith('sch-samebase-') and item['state'] in ('executed', 'conflict'):
                finals[item['request']] = item
        time.sleep(0.05)
    assert len(finals) == 20, f'only {len(finals)} reached terminal: {{k: v["state"] for k, v in finals.items()}}'
    executed = [item for item in finals.values() if item['state'] == 'executed']
    conflicts = [item for item in finals.values() if item['state'] == 'conflict']
    assert len(executed) == 1, [(i['request'], i['revision']) for i in executed]
    winner = executed[0]
    assert winner['revision'] == 1
    assert len(conflicts) == 19
    for loser in conflicts:
        assert loser['conflict']['code'] == 'stale-base'
        assert loser['conflict']['winner_request'] == winner['request']
        assert loser['conflict']['winner_revision'] == 1
    state = bank.call('state')
    assert state['revision'] == 1 and state['receipts'] == 1
    return {'winner': winner['request'], 'winner_revision': winner['revision'],
            'conflicts': len(conflicts), 'receipts': state['receipts']}


def cancel_overlap(bank, rounds=10):
    outcomes = {'cancelled': 0, 'executed': 0}
    details = []
    for round_index in range(rounds):
        current = bank.call('state')['revision']
        due_in = 0.22
        created = schedule(bank, f'sch-overlap-{round_index:02d}', current,
                           [{'prefix': f'172.40.{round_index}.0/24', 'outlet': f'over-{round_index}'}],
                           ms_ahead(due_in))
        sid = created['id']

        def cancel_soon(delay):
            time.sleep(delay)
            try:
                bank.call('schedule-cancel', {'id': sid}, 200)
            except Exception:
                pass

        # Cancel attempts straddle the due instant.
        delay = 0.05 + (round_index % 5) * 0.06  # 50ms .. 290ms
        worker = threading.Thread(target=cancel_soon, args=(delay,))
        worker.start()
        final = wait_state(bank, sid, deadline=8)
        worker.join(timeout=5)
        assert final['state'] in ('cancelled', 'executed'), final
        if final['state'] == 'cancelled':
            outcomes['cancelled'] += 1
            assert try_receipt(bank, f'sch-overlap-{round_index:02d}') is None
        else:
            outcomes['executed'] += 1
            receipt = bank.call('receipt', request=f'sch-overlap-{round_index:02d}')
            assert receipt['revision'] == final['revision']
            assert final['revision'] == current + 1
        details.append({'round': round_index, 'delay_ms': int(delay * 1000),
                        'outcome': final['state'], 'revision': final.get('revision')})
    state = bank.call('state')
    assert state['receipts'] == outcomes['executed'], state
    return {'outcomes': outcomes, 'details': details, 'total_revisions': state['revision']}


def aliases_and_ui(bank):
    with urllib.request.urlopen(bank.url + '/', timeout=5) as reply:
        page = reply.read().decode()
    assert 'schedule-zone' in page and '定时发布' in page
    with urllib.request.urlopen(bank.url + '/cedar-ui/schedule.js', timeout=5) as reply:
        js = reply.read().decode()
    assert reply.status == 200 and 'mountSchedule' in js
    with urllib.request.urlopen(bank.url + '/cedar-ui/schedule.css', timeout=5) as reply:
        css = reply.read().decode()
    assert '.badge.conflict' in css
    created = bank.call('schedules',
                        {'run_at': ms_ahead(3600), 'base': 0, 'request': 'sch-alias-create',
                         'changes': [{'prefix': '192.0.2.0/24', 'outlet': 'alias'}]}, 201)
    assert created['id']
    listed = bank.call('schedules')
    assert any(item['request'] == 'sch-alias-create' for item in listed['schedules'])
    detail = bank.call('schedule', request='sch-alias-create')
    assert detail['id'] == created['id']
    cancelled = bank.call('cancel-schedule', {'schedule_id': created['id']}, 200)
    assert cancelled['state'] == 'cancelled'
    # state exposes the schedule summary for the page meters.
    summary = bank.call('state')['schedules']
    assert summary['total'] >= 1 and summary['cancelled'] >= 1
    return {'page': 'schedule-zone present', 'assets': ['schedule.js', 'schedule.css'],
            'aliases': ['POST /schedules', 'GET /schedules', 'GET /schedule?request=',
                        'POST /cancel-schedule', 'GET state.schedules'], 'summary': summary}


def validation(bank):
    def expect(payload):
        req = urllib.request.Request(bank.url + '/cedar/v1/schedule',
                                     data=json.dumps(payload).encode(),
                                     headers={'Content-Type': 'application/json'}, method='POST')
        try:
            with urllib.request.urlopen(req, timeout=5) as reply:
                return reply.status, json.loads(reply.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    status, body = expect({'base': 0, 'request': 'v1', 'changes': DUAL_BATCH})
    assert status == 422 and body['code'] == 'schedule-time', body
    status, body = expect({'run_at': 'not-a-time', 'base': 0, 'request': 'v2', 'changes': DUAL_BATCH})
    assert body['code'] == 'schedule-time', body
    status, body = expect({'run_at': ms_ahead(1), 'base': 0, 'request': 'v3',
                           'changes': [{'prefix': 'bad-prefix', 'outlet': 'x'}]})
    assert status == 422, body
    status, body = expect({'run_at': ms_ahead(1), 'base': -1, 'request': 'v4', 'changes': DUAL_BATCH})
    assert body['code'] == 'release', body
    status, body = expect({'run_at': ms_ahead(1), 'base': 0, 'request': 'bad id!',
                            'changes': DUAL_BATCH})
    assert body['code'] == 'release', body
    # Unknown route still 404.
    status, body = raw_get(bank.url + '/cedar/v1/whatever-schedule')
    assert status == 404 and body['code'] == 'route'
    return {'checked': ['missing-time', 'bad-time', 'bad-prefix', 'bad-base', 'bad-request', 'unknown-route']}


WORKFLOWS = {fn.__name__: fn for fn in (
    basic, conflict, cancel_then_restart, crash_before_window_restart_overdue,
    crash_around_commit, create_in_flight_crash, twenty_schedules_sla,
    twenty_same_base, cancel_overlap, aliases_and_ui, validation)}


def main():
    parser = argparse.ArgumentParser(description='定时发布流程端到端演练')
    parser.add_argument('workflow', choices=[*WORKFLOWS, 'all'])
    args = parser.parse_args()
    names = list(WORKFLOWS) if args.workflow == 'all' else [args.workflow]
    for name in names:
        with Workbench() as bank:
            started = time.monotonic()
            result = WORKFLOWS[name](bank)
            print(json.dumps({'workflow': name, 'elapsed_s': round(time.monotonic() - started, 2),
                              'result': result}, ensure_ascii=False, sort_keys=True))


if __name__ == '__main__':
    main()
