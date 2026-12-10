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

    def drill(self, addresses, disabled, ticket=None):
        body = {'addresses': addresses, 'disabled': disabled}
        if ticket is not None:
            body['ticket'] = ticket
        return self.call('drill', body)

    def compare(self, left, right, addresses, disabled=None):
        body = {'left': left, 'right': right, 'addresses': addresses}
        if disabled is not None:
            body['disabled'] = disabled
        return self.call('compare', body)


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


def drill(bank):
    # 双栈基线：/25 与 /26 都指向 flint，/24 指向 amber，外加两族默认路由和 IPv6 精确/聚合命中。
    bank.publish(0, 'drill-seed',
                 ('0.0.0.0/0', 'harbor'), ('198.51.100.0/24', 'amber'),
                 ('198.51.100.128/25', 'flint'), ('198.51.100.192/26', 'flint'),
                 ('2001:db8::/32', 'quartz'), ('2001:db8:0:1::/64', 'spruce'),
                 ('2001:db8:0:1::1/128', 'flint'), ('::/0', 'dune'))
    old = bank.pin()

    def row(result, address):
        return next(item for item in result['probes'] if item['address'] == address)

    # flint 停用：200 同时被 /26 与 /25 两层更具体的 flint 命中，必须穿过两者回退到 amber。
    through = bank.drill(['198.51.100.200'], ['flint'])
    hit = row(through, '198.51.100.200')
    assert hit['outcome'] == 'fallback'
    assert hit['normal'] == {'prefix': '198.51.100.192/26', 'outlet': 'flint', 'published': 1}
    assert hit['match'] == {'prefix': '198.51.100.0/24', 'outlet': 'amber', 'published': 1}
    assert [item['prefix'] for item in hit['skipped']] == ['198.51.100.192/26', '198.51.100.128/25']
    # /25 区间内但不在 /26 的地址，只穿过一层 flint。
    other = row(bank.drill(['198.51.100.130'], ['flint']), '198.51.100.130')
    assert other['normal']['prefix'] == '198.51.100.128/25'
    assert [item['prefix'] for item in other['skipped']] == ['198.51.100.128/25']
    # 没有停用出口时按普通最长前缀命中，结果为 normal。
    plain = row(bank.drill(['198.51.100.200'], []), '198.51.100.200')
    assert plain['outcome'] == 'normal' and plain['match'] == plain['normal'] and plain['skipped'] == []

    # 再停用 amber：备选继续下沉到默认路由 harbor，跳过三段有效命中。
    deeper = row(bank.drill(['198.51.100.200'], ['flint', 'amber']), '198.51.100.200')
    assert deeper['match']['outlet'] == 'harbor'
    assert [item['prefix'] for item in deeper['skipped']] == [
        '198.51.100.192/26', '198.51.100.128/25', '198.51.100.0/24']

    # 把 /24 与 IPv4 默认路由一并撤告：区分「有路但都停用」和「原本就无路」。
    bank.publish(1, 'drill-drop', ('198.51.100.0/24', None), ('0.0.0.0/0', None))
    exhausted = row(bank.drill(['198.51.100.200'], ['flint']), '198.51.100.200')
    assert exhausted['outcome'] == 'exhausted' and exhausted['match'] is None
    assert [item['prefix'] for item in exhausted['skipped']] == ['198.51.100.192/26', '198.51.100.128/25']
    uncovered = row(bank.drill(['192.0.2.7'], ['flint']), '192.0.2.7')
    assert uncovered['outcome'] == 'uncovered' and uncovered['normal'] is None and uncovered['skipped'] == []

    # IPv6 /128 精确命中停用后回退到 /64；再停用 spruce 回退到 /32；全部停用为 exhausted。
    v6 = row(bank.drill(['2001:db8:0:1::1'], ['flint']), '2001:db8:0:1::1')
    assert v6['normal']['prefix'] == '2001:db8:0:1::1/128'
    assert v6['match'] == {'prefix': '2001:db8:0:1::/64', 'outlet': 'spruce', 'published': 1}
    v6_again = row(bank.drill(['2001:db8:0:1::9'], ['spruce']), '2001:db8:0:1::9')
    assert v6_again['match']['outlet'] == 'quartz'
    v6_dead = row(bank.drill(['2001:db8:0:1::9'], ['spruce', 'quartz', 'dune']), '2001:db8:0:1::9')
    assert v6_dead['outcome'] == 'exhausted' and v6_dead['match'] is None

    # 另一地址族：flint 是双族共用名，但只影响各自同族命中，互不串查。
    cross = row(bank.drill(['198.51.100.200', '2001:db8:0:1::1'], ['flint']), '2001:db8:0:1::1')
    assert cross['match']['outlet'] == 'spruce'

    # 现行继续发布并维护：演练期间刷段、再发布，固定旧票（代次 1）的演练不随现行卷漂移。
    bank.maintain('checkpoint')
    bank.publish(2, 'drill-live', ('198.51.100.128/25', 'amber'), ('198.51.100.192/26', 'amber'))
    bank.maintain('checkpoint')
    legacy = bank.compare(old, None, ['198.51.100.200'], ['flint'])['probes'][0]
    # 旧票仍按代次 1 解释：撤告尚未发生，跳过两个 flint 后回退到 amber。
    assert legacy['left']['revision'] == 1 and legacy['left']['outcome'] == 'fallback'
    assert legacy['left']['match']['outlet'] == 'amber'
    # 现行代次把两个 flint 前缀改成 amber：停用 flint 不再影响命中，结果为 normal。
    assert legacy['right']['revision'] == 3 and legacy['right']['outcome'] == 'normal'
    assert legacy['right']['match']['outlet'] == 'amber'
    assert legacy['change'] == 'coverage'
    repeat = bank.compare(old, None, ['198.51.100.200'], ['flint'])['probes'][0]
    assert repeat == legacy
    pinned = bank.drill(['198.51.100.200'], ['flint'], ticket=old)['probes'][0]
    assert pinned['outcome'] == 'fallback' and pinned['revision'] == 1 and pinned['match']['outlet'] == 'amber'
    # 现行视图的演练与对照右侧一致，确认固定票没有被现行卷污染。
    current = bank.drill(['198.51.100.200'], ['flint'])['probes'][0]
    assert current['revision'] == 3 and current['outcome'] == 'normal'

    # 只读保证：演练不产生新回执、不推进代次、不改转发表。
    state = bank.call('state')
    assert state['revision'] == 3 and state['receipts'] == 3

    # 64 个地址、8 个停用出口的在线演练须在 1 秒内返回。
    addresses = [f'198.51.100.{index}' for index in range(64)]
    outlets = [f'out-{index}' for index in range(8)]
    started = monotonic()
    bulk = bank.drill(addresses, outlets)
    elapsed = monotonic() - started
    assert len(bulk['probes']) == 64 and elapsed < 1.0

    # 入参边界。
    assert bank.call('drill', {'addresses': [], 'disabled': []}, 422)['code'] == 'drill-size'
    assert bank.call('drill', {'addresses': ['1.1.1.1', '1.1.1.1'], 'disabled': []}, 422)['code'] == 'drill-repeat'
    assert bank.call('drill', {'addresses': ['1.1.1.1'], 'disabled': ['UPPER']}, 422)['code'] == 'drill-outlets'
    assert bank.call('drill', {'addresses': ['1.1.1.1'], 'disabled': outlets + ['out-8']}, 422)['code'] == 'drill-outlets'
    # 旧的单点探查和无停用对照入口保持原样可用。
    assert bank.probe('198.51.100.200')['match']['outlet'] == 'amber'
    classic = bank.call('compare', {'left': None, 'right': None,
                                    'addresses': ['198.51.100.200', V6]})
    assert 'disabled' not in classic and set(classic['probes'][0]) == {'address', 'left', 'right', 'change'}
    return {'through_two_flint': hit, 'exhausted': exhausted, 'uncovered': uncovered,
            'ipv6': v6, 'cross_family': cross, 'pinned_stable': pinned,
            'bulk_ms': round(elapsed * 1000, 3), 'revision': state['revision']}


WORKFLOWS = {fn.__name__: fn for fn in (publish, receipt, probe, pin, unpin, compare, drill, handoff,
                                        verify, checkpoint, compact, recovery, volume)}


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
