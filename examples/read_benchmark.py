"""读侧性能基准：16388 条可见规则、两张固定票、4 个并行读者。

在临时卷里通过真实发布（每批 256 条，配合刷段制造多有序段）构建 16388 条
可见规则，随后由 4 个并行读者分别对整表交付和点查计时。每个稳定批次的 p95
与中位耗时写入 JSON，供 examples/read_compat_driver.sh 对照重构前后。

脚本同时兼容重构前基线（ReadView 没有 rules() 时回退到 table()/version()），
因此同一脚本可在两个提交上运行，结果可直接比较。
"""

import argparse
import json
import statistics
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cedarfib.volume import Volume
from cedarfib.prefix import parse_prefix, address
from cedarfib import forward, exchange
from cedarfib.release import Release
from cedarfib.rules import Edit

TARGET_RULES = 16388
READERS = 4
BATCHES = 32
WARMUP = 4
TABLE_BATCH = 16       # 每批整表任务数（4 读者）
PROBE_BATCH = 256      # 每批点查任务数（4 读者）


def publish(volume, request, base, changes):
    volume.commit(Release(request, base, tuple(
        Edit(parse_prefix(prefix), outlet) for prefix, outlet in changes)))


def visible_count(view):
    if hasattr(view, "rules"):
        return sum(1 for _ in view.rules())
    return sum(1 for _ in view.table())


def timed_batch(pool, task, width):
    """并行执行 width 个任务，返回每个任务的毫秒耗时。"""
    timings = []

    def one():
        start = perf_counter()
        task()
        timings.append((perf_counter() - start) * 1000.0)

    list(pool.map(lambda _: one(), range(width)))
    return timings


def percentile(values, pct):
    ordered = sorted(values)
    index = min(len(ordered) - 1, round((pct / 100.0) * (len(ordered) - 1)))
    return ordered[index]


def summarize(batches):
    p95 = [percentile(batch, 95) for batch in batches]
    med = [statistics.median(batch) for batch in batches]
    return {"p95_ms": [round(value, 4) for value in p95],
            "median_ms": [round(value, 4) for value in med],
            "p95_median_ms": round(statistics.median(p95), 4),
            "p95_max_ms": round(max(p95), 4),
            "median_of_medians_ms": round(statistics.median(med), 4)}


def build_volume(root):
    volume = Volume(root)
    # 16384 条独立 /24（10.0.0.0/24 起），加 4 条样例层级，现行与固定视图都恰好
    # 16388 条可见规则。
    bulk = TARGET_RULES - 4
    base = 0
    request_id = 0
    for start in range(0, bulk, 256):
        changes = []
        for index in range(start, min(start + 256, bulk)):
            octet_a, octet_b = index // 256, index % 256
            changes.append((f"10.{octet_a}.{octet_b}.0/24", f"out-{index:05d}"))
        request_id += 1
        publish(volume, f"bulk-{request_id}", base, changes)
        base += 1
        if request_id % 16 == 0:
            volume.maintain("checkpoint")
    # 样例层级：默认路由 + /24 + /25 + 一条 IPv6，共 4 条。
    publish(volume, "sample", base, [
            ("0.0.0.0/0", "harbor"),
            ("198.51.100.0/24", "amber"),
            ("198.51.100.128/25", "flint"),
            ("2001:db8:0:1::/64", "spruce")])
    base += 1
    early_ticket = volume.pin()["ticket"]
    # 覆盖加撤告：新增一条、撤告一条、覆盖一条，可见规则总数保持 16388。
    publish(volume, "move", base, [
            ("198.51.100.128/25", "amber"),            # 同前缀覆盖（出口切换）
            ("2001:db8:0:1::/64", None),               # 撤告遮蔽
            ("203.0.113.0/24", "cedar")])              # 补一条新规则
    base += 1
    volume.maintain("checkpoint")
    late_ticket = volume.pin()["ticket"]
    return volume, early_ticket, late_ticket


def main():
    parser = argparse.ArgumentParser(description="杉径读侧性能基准")
    parser.add_argument("--batches", type=int, default=BATCHES)
    parser.add_argument("--out", help="把 JSON 报告写入该路径")
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix="cedar-bench-") as scratch:
        volume, early_ticket, late_ticket = build_volume(Path(scratch))
        identity = volume.manifest.identity
        live = volume.view()
        early = volume.view(early_ticket)
        late = volume.view(late_ticket)
        assert visible_count(live) == TARGET_RULES, visible_count(live)
        assert visible_count(early) == TARGET_RULES
        state = volume.inspect()

        # 点查地址池：命中深层样例、命中大批量 /24、回退默认路由、IPv6 各占一部分。
        probes = [address("198.51.100.129"), address("198.51.100.193"),
                  address("10.0.0.5"), address("10.1.2.7"), address("10.63.255.9"),
                  address("203.0.113.7"), address("2001:db8:0:1::1"),
                  address("2001:db8:0:1::9")]
        assert forward.probe(live, probes[6])["match"] is None  # /64 已撤告，无其他 v6 覆盖
        views = [live, late, early, live]
        probe_index = 0
        probe_lock = threading.Lock()

        def probe_task():
            nonlocal probe_index
            with probe_lock:
                ip = probes[probe_index % len(probes)]
                view = views[probe_index % READERS]
                probe_index += 1
            forward.probe(view, ip)

        def table_task():
            exchange.freeze(identity, live if table_task.toggle % 3 else late)
            table_task.toggle += 1

        table_task.toggle = 0

        table_batches, probe_batches = [], []
        with ThreadPoolExecutor(max_workers=READERS) as pool:
            for _ in range(WARMUP):
                timed_batch(pool, table_task, TABLE_BATCH)
                timed_batch(pool, probe_task, PROBE_BATCH)
            for _ in range(args.batches):
                table_batches.append(timed_batch(pool, table_task, TABLE_BATCH))
                probe_batches.append(timed_batch(pool, probe_task, PROBE_BATCH))

        report = {
            "visible_rules": TARGET_RULES,
            "segments": len(state["layers"]),
            "active": state["active"],
            "revision": state["revision"],
            "readers": READERS,
            "batches": args.batches,
            "table": summarize(table_batches),
            "probe": summarize(probe_batches),
        }
        volume.close()

    text = json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2)
    if args.out:
        Path(args.out).write_text(text + "\n")
    print(text)


if __name__ == "__main__":
    main()
