#!/usr/bin/env bash
# 读侧重构的可复跑兼容证据（仅本机回环，不依赖外部网络）。
#
# 用法：
#   examples/read_compat_driver.sh                 # 全流程
#   examples/read_compat_driver.sh http            # 仅 HTTP 表示与既有卷复用对照
#   examples/read_compat_driver.sh bench [轮数]    # 重构前后性能对照（默认各 3 轮）
#
# 流程：
#   1. 进程内验收：旧发布 → 同前缀多次覆盖 → 撤告，分布在多个有序段与活动层，
#      断言点查祖先继承、两代对照、交付代次与旧票在刷段/压实/并发发布前后的稳定性；
#   2. HTTP 验收：真实启动服务抓取整段 JSON 响应，强杀后以同一卷目录重启，逐条
#      对照命中、对照、交付摘要与卷状态，证明 HTTP 表示和既有卷兼容；
#   3. 性能验收：用基线提交（默认 merge-base HEAD main，可用 BASELINE_REF 覆盖）
#      的 git worktree 跑同一基准脚本，比较整表与点查稳定批次 p95，阈值 1.25 倍。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
REPORT_DIR="$ROOT/.cedar-read-evidence"
BASELINE="${BASELINE_REF:-$(git -C "$ROOT" merge-base HEAD main 2>/dev/null || echo HEAD)}"
THRESHOLD="1.25"
mkdir -p "$REPORT_DIR"

http_check() {
  python3 - "$ROOT" "$REPORT_DIR" <<'PY'
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.request import Request, urlopen

root, report_dir = Path(sys.argv[1]), Path(sys.argv[2])


class Bank:
    def __init__(self, volume):
        self.volume = volume
        self.process = subprocess.Popen(
            [sys.executable, "-m", "cedarfib", "--port", "0", "--volume", str(volume)],
            cwd=root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.url = self.process.stdout.readline().strip().split(" ", 1)[1] + "/cedar/v1"

    def call(self, endpoint, payload=None, **query):
        from urllib.parse import urlencode
        url = self.url + "/" + endpoint + (("?" + urlencode(query)) if query else "")
        data = None if payload is None else json.dumps(payload).encode()
        headers = {"Content-Type": "application/json"} if data else {}
        with urlopen(Request(url, data, headers), timeout=10) as reply:
            return json.load(reply)

    def maintain(self, action):
        job = self.call("maintain", {"action": action})["job"]
        for _ in range(500):
            record = self.call("job", job=job)
            if record["state"] in ("done", "failed"):
                assert record["state"] == "done", record
                return record
            time.sleep(0.01)
        raise RuntimeError("维护作业超时")

    def stop(self, abrupt=False):
        (self.process.kill if abrupt else self.process.terminate)()
        self.process.communicate(timeout=10)


with tempfile.TemporaryDirectory(prefix="cedar-http-compat-") as scratch:
    volume = Path(scratch) / "vol"
    volume.mkdir()
    bank = Bank(volume)
    sample = json.loads((root / "examples" / "cedar-release.json").read_text())

    # 第一代旧发布并刷段，固定一张旧票。
    bank.call("publish", sample)
    bank.maintain("checkpoint")
    ticket = bank.call("pin", {})["ticket"]

    # 第二代同前缀覆盖并刷段；覆盖后再固定一张中间票（同出口、仅前缀将变化）。
    bank.call("publish", {"base": 1, "request": "override", "changes": [
        {"prefix": "198.51.100.128/25", "outlet": "amber"},
        {"prefix": "198.51.100.192/26", "outlet": "amber"}]})
    bank.maintain("checkpoint")
    middle_ticket = bank.call("pin", {})["ticket"]

    # 第三代撤告，留在活动层。
    bank.call("publish", {"base": 2, "request": "withdraw", "changes": [
        {"prefix": "198.51.100.128/25", "outlet": None},
        {"prefix": "2001:db8:0:1::1/128", "outlet": None}]})

    probe_live = bank.call("probe", address="198.51.100.129")
    probe_pin = bank.call("probe", address="198.51.100.129", ticket=ticket)
    probe_empty = bank.call("probe", address="2001:db9::1")
    # 对照：中间票到现行是同出口（amber）仅命中前缀变化 coverage；
    # 旧票到现行是 flint→amber 的出口切换 outlet。
    compare_coverage = bank.call("compare", {"left": middle_ticket, "right": None,
                                             "addresses": ["198.51.100.129"]})
    compare_outlet = bank.call("compare", {"left": ticket, "right": None,
                                           "addresses": ["2001:db8:0:1::1"]})
    table_live = bank.call("table")
    table_pin = bank.call("table", ticket=ticket)
    verify = bank.call("verify-table", table_live)
    state_before = bank.call("state")

    # 强杀后以同一卷目录重启（读票按契约随进程失效，持久事实必须保留）。
    bank.stop(abrupt=True)
    bank = Bank(volume)
    state_after = bank.call("state")
    probe_reopen = bank.call("probe", address="198.51.100.129")
    table_reopen = bank.call("table")
    receipt = bank.call("receipt", request="withdraw")
    bank.stop()

checks = {
    "撤告后点查继承祖先 /24 amber": probe_live["match"] == {
        "prefix": "198.51.100.0/24", "outlet": "amber", "published": 1},
    "固定票仍见撤告前 /25 flint": probe_pin["match"]["outlet"] == "flint"
        and probe_pin["revision"] == 1,
    "跨族空洞返回空命中": probe_empty["match"] is None,
    "对照区分同出口前缀变化 coverage": [row["change"] for row in compare_coverage["probes"]] == ["coverage"],
    "对照识别出口切换 outlet": [row["change"] for row in compare_outlet["probes"]] == ["outlet"],
    "现行交付不含撤告前缀": all(row["prefix"] not in (
        "198.51.100.128/25", "2001:db8:0:1::1/128") for row in table_live["table"]["routes"]),
    "固定交付保留撤告前六行": len(table_pin["table"]["routes"]) == 6,
    "交付只带 1..revision 的发布代次": all(
        1 <= row["published"] <= table_live["table"]["revision"]
        for row in table_live["table"]["routes"]),
    "交付核验通过且不改卷": verify["valid"] and verify["routes"] == len(table_live["table"]["routes"]),
    "重启后现行命中逐条不变": probe_reopen == probe_live,
    "重启后交付字节摘要不变": table_reopen == table_live,
    "重启恢复全部发布代次": state_after["revision"] == state_before["revision"] == 3,
    "重启后段层与活动项一致": (state_after["through"], state_after["active"],
        len(state_after["layers"])) == (state_before["through"], state_before["active"],
                                        len(state_before["layers"])),
    "发布回执跨重启保留": receipt["request"] == "withdraw" and receipt["revision"] == 3,
}
failed = [name for name, ok in checks.items() if not ok]
result = {"passed": not failed, "checks": checks,
          "table_live_sha256": table_live["sha256"], "table_pin_sha256": table_pin["sha256"],
          "live_routes": len(table_live["table"]["routes"]),
          "pinned_routes": len(table_pin["table"]["routes"])}
with (report_dir / "http-compat.json").open("w") as stream:
    json.dump(result, stream, ensure_ascii=False, indent=2, sort_keys=True)
for name, ok in checks.items():
    print(("  ✓ " if ok else "  ✗ ") + name)
if failed:
    raise SystemExit("HTTP 兼容断言失败：" + "、".join(failed))
print(f"HTTP 兼容证据已写入 {report_dir / 'http-compat.json'}")
PY
}

bench_pair() {
  local repeats="${1:-3}"
  local work="$REPORT_DIR/baseline-worktree"
  rm -rf "$work"
  git -C "$ROOT" worktree prune
  git -C "$ROOT" worktree add --detach "$work" "$BASELINE" >/dev/null
  # 任何中途失败都先注销临时 worktree，避免留下 missing 注册项。
  trap 'git -C "$ROOT" worktree remove --force "$work" 2>/dev/null || true; git -C "$ROOT" worktree prune' EXIT
  local i
  for ((i = 1; i <= repeats; i++)); do
    echo "== 基线 $BASELINE 第 $i/$repeats 轮"
    # 基准 worktree 早于本脚本，按绝对路径调用，脚本自身把所在代码树加入 sys.path。
    (cd "$work" && python3 "$ROOT/examples/read_benchmark.py" --out "$REPORT_DIR/baseline-$i.json" >/dev/null)
    echo "== 重构后第 $i/$repeats 轮"
    (cd "$ROOT" && python3 "$ROOT/examples/read_benchmark.py" --out "$REPORT_DIR/refactored-$i.json" >/dev/null)
  done
  git -C "$ROOT" worktree remove --force "$work"
  git -C "$ROOT" worktree prune
  trap - EXIT
  python3 - "$REPORT_DIR" "$repeats" "$THRESHOLD" <<'PY'
import json, sys
report_dir, repeats, threshold = sys.argv[1], int(sys.argv[2]), float(sys.argv[3])
def load(kind, index):
    with open(f"{report_dir}/{kind}-{index}.json") as stream:
        return json.load(stream)
summary = {"threshold": threshold, "rounds": []}
worst = 0.0
for index in range(1, repeats + 1):
    base, ref = load("baseline", index), load("refactored", index)
    row = {"round": index}
    for metric in ("table", "probe"):
        for stat in ("p95_median_ms", "p95_max_ms", "median_of_medians_ms"):
            b, r = base[metric][stat], ref[metric][stat]
            ratio = r / b if b else 1.0
            row[f"{metric}_{stat}"] = {"baseline_ms": b, "refactored_ms": r,
                                       "ratio": round(ratio, 4)}
            if stat == "p95_median_ms":
                worst = max(worst, ratio)
    row["rules_equal"] = base["visible_rules"] == ref["visible_rules"] == 16388
    row["segments"] = {"baseline": base["segments"], "refactored": ref["segments"]}
    summary["rounds"].append(row)
summary["worst_p95_ratio"] = round(worst, 4)
summary["passed"] = worst <= threshold and all(row["rules_equal"] for row in summary["rounds"])
with open(f"{report_dir}/benchmark-summary.json", "w") as stream:
    json.dump(summary, stream, ensure_ascii=False, indent=2, sort_keys=True)
for row in summary["rounds"]:
    print(f"第 {row['round']} 轮 整表 p95 比值 {row['table_p95_median_ms']['ratio']}，"
          f"点查 p95 比值 {row['probe_p95_median_ms']['ratio']}（规则数一致={row['rules_equal']}）")
print(f"最差稳定批次 p95 比值 {summary['worst_p95_ratio']}，阈值 {threshold}")
if not summary["passed"]:
    raise SystemExit("性能阈值未达标或可见规则数不一致")
print(f"基准对照已写入 {report_dir}/benchmark-summary.json")
PY
}

case "${1:-all}" in
  http) http_check ;;
  bench) bench_pair "${2:-3}" ;;
  all)
    python3 "$ROOT/examples/read_compat_scenario.py" | tail -1
    http_check
    bench_pair "${2:-3}"
    ;;
  *) echo "未知参数：$1" >&2; exit 2 ;;
esac
