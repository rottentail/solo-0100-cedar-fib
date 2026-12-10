"""Bounded walkthroughs of the running service on disposable volumes."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from time import monotonic, sleep
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SAMPLE = json.loads((HERE / 'cedar-release.json').read_text())
V4 = '198.51.100.129'
V6 = '2001:db8:0:1::1'


class Workbench:
    def __init__(self):
        self.scratch = tempfile.TemporaryDirectory(prefix='cedar-walk-')
        self.path = Path(self.scratch.name)
        self.process = None

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *_):
        self.stop()
        self.scratch.cleanup()

    def start(self):
        self.process = subprocess.Popen([sys.executable, '-m', 'cedarfib', '--port', '0',
                                         '--volume', str(self.path)], cwd=ROOT,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        line = self.process.stdout.readline().strip()
        if not line.startswith('杉径 '):
            raise RuntimeError(self.process.stderr.read())
        self.url = line.split(' ', 1)[1]

    def stop(self, abrupt=False):
        if self.process is not None:
            if self.process.poll() is None:
                (self.process.kill if abrupt else self.process.terminate)()
            self.process.communicate(timeout=10)
            self.process = None

    def call(self, endpoint, payload=None, expected=200, **query):
        url = self.url + '/cedar/v1/' + endpoint
        if query:
            url += '?' + urlencode(query)
        request = Request(url, None if payload is None else json.dumps(payload).encode(),
                          {'Content-Type': 'application/json'})
        try:
            with urlopen(request, timeout=5) as reply:
                result, status = json.load(reply), reply.status
        except HTTPError as exc:
            with exc:
                result, status = json.load(exc), exc.code
        assert status == expected, (endpoint, status, expected, result)
        return result

    def publish(self, base, request, *changes, expected=201):
        body = {'base': base, 'request': request,
                'changes': [{'prefix': prefix, 'outlet': outlet} for prefix, outlet in changes]}
        return self.call('publish', body, expected)

    def seed(self):
        return self.call('publish', SAMPLE, 201)

    def pin(self):
        return self.call('pin', {}, 201)['ticket']

    def probe(self, ip=V4, ticket=None):
        query = {'address': ip}
        if ticket is not None:
            query['ticket'] = ticket
        return self.call('probe', **query)

    def queue(self, action):
        return self.call('maintain', {'action': action}, 202)['job']

    def wait(self, token):
        until = monotonic() + 5
        while monotonic() < until:
            final = self.call('job', job=token)
            if final['state'] in ('done', 'failed'):
                assert final['state'] == 'done', final
                return final
            sleep(.005)
        raise RuntimeError('维护操作没有在演练时限内完成')

    def maintain(self, action):
        return self.wait(self.queue(action))


def publish(bank):
    receipt = bank.seed()
    rejection = bank.publish(0, 'stale', ('2001:db8::/32', None), expected=409)
    assert rejection['code'] == 'stale' and bank.probe(V6)['match']['outlet'] == 'flint'
    return {'confirmed': receipt, 'stale': rejection}


def receipt(bank):
    initial = bank.seed()
    bank.publish(1, 'newer', ('::/0', 'dune'))
    repeated = bank.call('publish', {**SAMPLE, 'changes': SAMPLE['changes'][::-1]})
    denied = bank.publish(1, SAMPLE['request'], ('::/0', 'dune'), expected=409)
    assert repeated['repeated'] and repeated['revision'] == initial['revision']
    assert denied['code'] == 'request-reused'
    return {'receipt': bank.call('receipt', request='cedar-first'), 'repeated': repeated['repeated'], 'denied': denied['code']}


def probe(bank):
    bank.seed()
    before = bank.probe()
    bank.publish(1, 'withdraw', ('198.51.100.128/25', None), ('2001:db8:0:1::1/128', None))
    after, v6, missing = bank.probe(), bank.probe(V6), bank.probe('2001:db9::1')
    assert before['match']['outlet'] == 'flint' and after['match']['outlet'] == 'amber'
    assert v6['match']['outlet'] == 'spruce' and missing['match'] is None
    return {'before': before, 'after': after, 'ipv6': v6, 'uncovered': missing}


def pin(bank):
    bank.seed()
    first = bank.pin()
    bank.publish(1, 'new', ('198.51.100.128/25', None))
    old, current = bank.probe(ticket=first), bank.probe()
    assert old['match']['outlet'] == 'flint' and current['match']['outlet'] == 'amber'
    return {'fixed': old, 'live': current}


def unpin(bank):
    bank.seed()
    first = bank.pin()
    bank.call('unpin', {'ticket': first})
    failure = bank.call('probe', expected=404, address=V4, ticket=first)
    assert failure['code'] == 'ticket' and bank.probe()['revision'] == 1
    return {'release_error': failure['code'], 'live_revision': 1}


def compare(bank):
    bank.seed()
    first = bank.pin()
    bank.publish(1, 'same-outlet', ('198.51.100.128/25', 'amber'),
                 ('198.51.100.192/26', 'amber'), ('2001:db8:0:1::1/128', 'spruce'))
    second = bank.pin()
    bank.publish(2, 'same-coverage', ('198.51.100.128/25', None), ('2001:db8:0:1::1/128', None))
    old_now = bank.call('compare', {'left': first, 'right': None, 'addresses': [V4, '198.51.100.193', V6]})
    changed = bank.call('compare', {'left': second, 'right': None, 'addresses': [V4, V6]})
    assert [r['change'] for r in old_now['probes']] == ['outlet'] * 3
    assert [r['change'] for r in changed['probes']] == ['coverage'] * 2
    assert bank.call('compare', {'left': None, 'right': None, 'addresses': [V4, V4]}, 422)['code'] == 'compare-repeat'
    return {'across_two': old_now, 'coverage_only': changed}


def handoff(bank):
    bank.seed()
    old = bank.pin()
    before = bank.call('table', ticket=old)
    bank.maintain('checkpoint')
    bank.publish(1, 'drop', ('198.51.100.128/25', None))
    bank.maintain('checkpoint')
    bank.maintain('compact')
    frozen, live = bank.call('table', ticket=old), bank.call('table')
    assert frozen == before and frozen['sha256'] != live['sha256']
    assert len(frozen['table']['routes']) == 6 and len(live['table']['routes']) == 5
    assert bank.call('table', expected=404, ticket='released')['code'] == 'ticket'
    return {'fixed_sha256': frozen['sha256'], 'fixed_count': 6, 'live_sha256': live['sha256'], 'live_count': 5}


def verify(bank):
    bank.seed()
    package = bank.call('table')
    ok = bank.call('verify-table', package)
    package['table']['routes'][0]['outlet'] = 'different'
    bad = bank.call('verify-table', package, 422)
    assert ok['routes'] == 6 and bad['code'] == 'bad-table' and bank.probe()['revision'] == 1
    return {'verified': ok, 'reject': bad['code'], 'live_revision': 1}


def checkpoint(bank):
    bank.seed()
    first, second = (bank.maintain('checkpoint') for _ in range(2))
    state = bank.call('state')
    assert first['changed'] and not second['changed'] and state['through'] == 1 and state['active'] == 0
    return {'first': first, 'empty': second, 'layers': len(state['layers'])}


def compact(bank):
    bank.seed()
    no_op = bank.maintain('compact')
    pinned = bank.pin()
    bank.maintain('checkpoint')
    bank.publish(1, 'withdraw', ('198.51.100.128/25', None))
    bank.maintain('checkpoint')
    token = bank.queue('compact')
    with ThreadPoolExecutor(max_workers=3) as pool:
        views = list(pool.map(lambda ticket: bank.probe(ticket=ticket), [pinned, None, pinned]))
    done = bank.wait(token)
    assert not no_op['changed'] and done['removed'] == 2
    assert [response['match']['outlet'] for response in views] == ['flint', 'amber', 'flint']
    return {'empty': no_op, 'job': done, 'pinned_and_live': views}


def recovery(bank):
    bank.seed()
    bank.maintain('checkpoint')
    receipt = bank.publish(1, 'withdraw', ('198.51.100.128/25', None))
    bank.stop(abrupt=True)
    with (bank.path / 'cedar.wal').open('ab') as stream:
        stream.write(b'CFW1\x00\x00')
    bank.start()
    first = bank.call('state')['restart']
    after = bank.probe()
    assert first['discarded_bytes'] == 6 and first['replayed'] == 1
    assert after['match']['outlet'] == 'amber' and bank.call('receipt', request='withdraw') == {key: value for key, value in receipt.items() if key != 'repeated'}
    bank.stop(abrupt=True)
    bank.start()
    second = bank.call('state')['restart']
    assert second['discarded_bytes'] == 0 and bank.probe() == after
    return {'first': first, 'second': second, 'probe': after}


def volume(bank):
    bank.seed()
    locked = subprocess.run([sys.executable, '-m', 'cedarfib', '--port', '0', '--volume', str(bank.path)],
                            cwd=ROOT, capture_output=True, text=True, timeout=3)
    state = bank.call('state')
    assert locked.returncode == 2 and state['revision'] == 1 and state['writable']
    return {'second_owner_rejected': locked.returncode, 'state': state}


GUARD_BASE = {
    'request': 'guard-base', 'base': 0,
    'changes': [
        {'prefix': '198.51.100.0/24', 'outlet': 'office'},
        {'prefix': '198.51.100.128/25', 'outlet': 'office'},
        {'prefix': '2001:db8:0:1::/64', 'outlet': 'office'},
        {'prefix': '2001:db8:0:1::1/128', 'outlet': 'office'},
    ],
}
GUARD_ADDRESSES = ['198.51.100.129', '2001:db8:0:1::1']
GUARD_INHERIT = [
    {'prefix': '198.51.100.128/25', 'outlet': None},
    {'prefix': '2001:db8:0:1::1/128', 'outlet': None},
]
GUARD_STACKED = [
    {'prefix': '198.51.100.128/25', 'outlet': None},
    {'prefix': '198.51.100.0/24', 'outlet': 'relay'},
    {'prefix': '2001:db8:0:1::1/128', 'outlet': None},
    {'prefix': '2001:db8:0:1::/64', 'outlet': 'relay'},
]


def guard(bank):
    """批内保护地址：同名祖先继承放行；叠批改出口整批拒签；范围冲突可判。"""
    bank.call('publish', GUARD_BASE, 201)
    inherit_body = {'base': 1, 'request': 'guard-inherit',
                    'changes': GUARD_INHERIT, 'protected': GUARD_ADDRESSES}
    allowed = bank.call('publish', inherit_body, 201)
    assert [p['change'] for p in allowed['guard']['probes']] == ['coverage'] * 2
    assert bank.probe('198.51.100.129')['match']['outlet'] == 'office'
    assert bank.probe(V6)['match']['prefix'] == '2001:db8:0:1::/64'
    blocked = bank.call('publish', {'base': 2, 'request': 'guard-stacked',
                                    'changes': GUARD_STACKED, 'protected': GUARD_ADDRESSES}, 422)
    assert blocked['code'] == 'guard' and blocked['blocked'] == 2
    assert {p['address']: p['reason'] for p in blocked['probes']} == {
        '198.51.100.129': 'outlet-change', '2001:db8:0:1::1': 'outlet-change'}
    assert bank.call('state')['revision'] == 2
    bank.call('receipt', request='guard-stacked', expected=404)
    # 同一请求标识带不同保护范围 -> 内容冲突，沿用 request-reused 体验。
    clash = bank.call('publish', {**inherit_body, 'protected': ['198.51.100.129']}, 409)
    assert clash['code'] == 'request-reused'
    # 原封不动重试（含基准与保护范围）-> 原回执，repeated 且不增代次。
    retry = bank.call('publish', inherit_body, 200)
    assert retry['repeated'] and retry['revision'] == allowed['revision']
    assert bank.call('state')['revision'] == 2
    return {'allowed_revision': allowed['revision'],
            'blocked_reasons': [p['reason'] for p in blocked['probes']],
            'scope_clash': clash['code'], 'retry_repeated': retry['repeated']}


WORKFLOWS = {fn.__name__: fn for fn in (publish, receipt, probe, pin, unpin, compare, handoff,
                                        verify, checkpoint, compact, recovery, volume, guard)}


def main():
    parser = argparse.ArgumentParser(description='在临时卷演练杉径服务')
    parser.add_argument('workflow', choices=[*WORKFLOWS, 'all'])
    requested = parser.parse_args().workflow
    for name in WORKFLOWS if requested == 'all' else [requested]:
        with Workbench() as bank:
            result = WORKFLOWS[name](bank)
        print(json.dumps({'workflow': name, 'result': result}, ensure_ascii=False, sort_keys=True))


if __name__ == '__main__':
    main()
