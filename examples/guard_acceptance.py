"""杉径 · 批内保护地址（guard）双栈验收。

逐条兑现任务约定：

1. 双栈样例：IPv4 与 IPv6 各一条「细前缀 → 与祖先同名出口」的继承链；
2. 撤掉较细前缀、由祖先继承同名出口（coverage）放行；
3. 两个编辑叠起来才改掉保护地址出口时整批拦阻（单编辑对照同样验证）；
4. 出口变化 / 失去原出口 / 从无路变有路三类分别给出逐地址原命中与拟命中；
5. 同请求标识同保护范围重试返回原回执；不同保护范围判为 request-reused；
6. 256 条编辑 + 64 个保护地址，确认与拒签解释均在 1 秒内返回；
7. 另一位提交同基准批次并完成一次刷段后，任何拒签都不留新代次/日志帧/回执；
8. 已批准的完整结果在进程重启后仍可查到（回执、探查、交付表摘要）。

每个场景使用独立临时卷和真实 HTTP 服务（复用 walkthrough.Workbench）。
运行：python3 examples/guard_acceptance.py
"""
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))

from cedarfib.frames import walk as wal_frames  # noqa: E402
from walkthrough import Workbench  # noqa: E402

V4_INHERIT = "198.51.100.129"      # 细 /25 office，祖先 /24 office
V6_INHERIT = "2001:db8:0:1::1"     # 细 /128 office，祖先 /64 office
GUARDS_DUAL = [V4_INHERIT, V6_INHERIT]

# 双栈同名出口基线：细前缀与覆盖它的祖先使用同一个出口名 office。
DUALSTACK_BASE = {
    "request": "ga-dual-base",
    "base": 0,
    "changes": [
        {"prefix": "198.51.100.0/24", "outlet": "office"},
        {"prefix": "198.51.100.128/25", "outlet": "office"},
        {"prefix": "2001:db8:0:1::/64", "outlet": "office"},
        {"prefix": "2001:db8:0:1::1/128", "outlet": "office"},
    ],
}

# 放行批：只撤两个细前缀，保护地址回退到同名祖先出口。
ALLOW_FOLLOWUP = [
    {"prefix": "198.51.100.128/25", "outlet": None},
    {"prefix": "2001:db8:0:1::1/128", "outlet": None},
]

# 叠批：先撤细前缀，再把祖先出口改名 relay；两个编辑单独都不改保护出口，
# 合起来才让保护地址从 office 变成 relay。
STACKED_FOLLOWUP = [
    {"prefix": "198.51.100.128/25", "outlet": None},
    {"prefix": "198.51.100.0/24", "outlet": "relay"},
    {"prefix": "2001:db8:0:1::1/128", "outlet": None},
    {"prefix": "2001:db8:0:1::/64", "outlet": "relay"},
]

ANCESTOR_RETARGET_ONLY = [
    {"prefix": "198.51.100.0/24", "outlet": "relay"},
    {"prefix": "2001:db8:0:1::/64", "outlet": "relay"},
]

# 三类拒签条件的互斥双栈拓扑。
REASONS_BASE = {
    "request": "ga-reasons-base",
    "base": 0,
    "changes": [
        {"prefix": "198.51.100.128/25", "outlet": "office"},   # 出口变化
        {"prefix": "198.51.200.0/24", "outlet": "office"},    # 失去出口
        {"prefix": "2001:db8:0:1::1/128", "outlet": "office"},  # 出口变化(v6)
        {"prefix": "2001:db8:2::/64", "outlet": "office"},     # 失去出口(v6)
    ],
}
REASONS_GUARDS = [
    "198.51.100.129",    # outlet-change
    "198.51.200.7",      # egress-lost
    "198.51.201.9",      # route-gained
    "2001:db8:0:1::1",   # outlet-change
    "2001:db8:2::7",     # egress-lost
    "2001:db8:3::9",     # route-gained
]
REASONS_BATCH = [
    {"prefix": "198.51.100.128/25", "outlet": "vpn"},
    {"prefix": "198.51.200.0/24", "outlet": None},
    {"prefix": "198.51.201.0/24", "outlet": "office"},
    {"prefix": "2001:db8:0:1::1/128", "outlet": "vpn"},
    {"prefix": "2001:db8:2::/64", "outlet": None},
    {"prefix": "2001:db8:3::/64", "outlet": "office"},
]

CHECKS = []
TIMINGS = {}


def check(name, condition, detail=None):
    if not condition:
        raise AssertionError(f"检查失败：{name}；证据：{json.dumps(detail, ensure_ascii=False) if detail is not None else ''}")
    CHECKS.append(name)


def post_raw(bank, endpoint, payload, timeout=10):
    """POST JSON without status assertion; return (status, body, wall_ms)."""
    request = Request(bank.url + "/cedar/v1/" + endpoint,
                     json.dumps(payload).encode(),
                     {"Content-Type": "application/json"})
    started = time.perf_counter()
    try:
        with urlopen(request, timeout=timeout) as reply:
            body, status = json.load(reply), reply.status
    except HTTPError as exc:
        with exc:
            body, status = json.load(exc), exc.code
    wall_ms = round((time.perf_counter() - started) * 1000, 2)
    return status, body, wall_ms


def wal_frame_count(bank):
    path = bank.path / "cedar.wal"
    if not path.exists():
        return 0
    return sum(1 for _ in wal_frames(path.read_bytes()))


def probe_outlet(bank, address):
    match = bank.probe(address).get("match")
    return None if match is None else (match["outlet"], match["prefix"])


# ---------------------------------------------------------------------------
# 场景 1：双栈同名祖先继承 -> 放行
# ---------------------------------------------------------------------------
def scenario_inheritance():
    with Workbench() as bank:
        seed = bank.call("publish", DUALSTACK_BASE, 201)
        check("双栈基线代次为 1", seed["revision"] == 1, seed)
        body = {"base": 1, "request": "ga-allow", "changes": ALLOW_FOLLOWUP,
                "protected": GUARDS_DUAL}
        ok = bank.call("publish", body, 201)
        check("放行批返回新代次 2", ok["revision"] == 2 and ok["repeated"] is False, ok)
        check("响应回显保护范围", ok.get("protected") == GUARDS_DUAL, ok)
        probes = ok["guard"]["probes"]
        check("逐地址报告含双栈两条", [p["address"] for p in probes] == GUARDS_DUAL, probes)
        for item in probes:
            check(f"{item['address']} 判定放行且仅前缀变化",
                  item["blocked"] is False and item["change"] == "coverage"
                  and item["reason"] is None, item)
            check(f"{item['address']} 原命中为细前缀 office",
                  item["before"]["outlet"] == "office"
                  and item["before"]["prefix"] in ("198.51.100.128/25", "2001:db8:0:1::1/128"),
                  item["before"])
            check(f"{item['address']} 拟命中为同名祖先 office",
                  item["after"]["outlet"] == "office"
                  and item["after"]["prefix"] in ("198.51.100.0/24", "2001:db8:0:1::/64"),
                  item["after"])
        check("IPv4 现行回退 /24 office", probe_outlet(bank, V4_INHERIT) == ("office", "198.51.100.0/24"))
        check("IPv6 现行回退 /64 office", probe_outlet(bank, V6_INHERIT) == ("office", "2001:db8:0:1::/64"))
        return {"revision": ok["revision"], "probes": probes}


# ---------------------------------------------------------------------------
# 场景 2：两个编辑叠起来才改出口 -> 整批拦阻；两个单编辑对照均放行
# ---------------------------------------------------------------------------
def scenario_stacked_block():
    with Workbench() as bank:
        bank.call("publish", DUALSTACK_BASE, 201)
        status, body, wall_ms = post_raw(bank, "publish", {
            "base": 1, "request": "ga-stack", "changes": STACKED_FOLLOWUP,
            "protected": GUARDS_DUAL})
        TIMINGS["stacked_reject_wall_ms"] = wall_ms
        check("叠批拒签 HTTP 422", status == 422, (status, body))
        check("拒签码为 guard", body.get("code") == "guard", body)
        check("给出两条逐地址报告", len(body.get("probes", [])) == 2, body)
        check("两条均为违例", len(body.get("violations", [])) == 2 and body.get("blocked") == 2, body)
        reasons = {p["address"]: p["reason"] for p in body["probes"]}
        check("双栈均判出口变化", reasons == {V4_INHERIT: "outlet-change", V6_INHERIT: "outlet-change"}, reasons)
        for item in body["probes"]:
            check(f"{item['address']} 原命中是细前缀 office",
                  item["before"] and item["before"]["outlet"] == "office"
                  and ("/25" in item["before"]["prefix"] or "/128" in item["before"]["prefix"]),
                  item["before"])
            check(f"{item['address']} 拟命中是改名后的祖先 relay",
                  item["after"] and item["after"]["outlet"] == "relay"
                  and (item["after"]["prefix"] in ("198.51.100.0/24", "2001:db8:0:1::/64")),
                  item["after"])
            # 兼容键名同样可用
            check(f"{item['address']} 兼容键 original/proposed",
                  item["original"] == item["before"] and item["proposed"] == item["after"])
        state = bank.call("state")
        check("拒签后代次仍是 1", state["revision"] == 1, state)
        check("拒签后日志只有基线一帧", wal_frame_count(bank) == 1)
        bank.call("receipt", request="ga-stack", expected=404)
        check("现行 IPv4 仍是细前缀 office（未应用）",
              probe_outlet(bank, V4_INHERIT) == ("office", "198.51.100.128/25"))
        # 同一标识再次提交仍是拒签，且依然没有回执。
        status2, _, _ = post_raw(bank, "publish", {
            "base": 1, "request": "ga-stack", "changes": STACKED_FOLLOWUP,
            "protected": GUARDS_DUAL})
        check("拒签请求可重复得到同一拒签", status2 == 422, status2)
        bank.call("receipt", request="ga-stack", expected=404)

    # 对照 A：只撤细前缀（祖先同名 office）-> 放行。
    with Workbench() as bank:
        bank.call("publish", DUALSTACK_BASE, 201)
        ok = bank.call("publish", {"base": 1, "request": "ga-edit1",
                                   "changes": ALLOW_FOLLOWUP, "protected": GUARDS_DUAL}, 201)
        check("单编辑对照 A（撤细前缀）放行",
              all(not p["blocked"] and p["change"] == "coverage" for p in ok["guard"]["probes"]), ok)

    # 对照 B：只改祖先出口名（细前缀仍覆盖保护地址）-> 放行，命中完全不变。
    with Workbench() as bank:
        bank.call("publish", DUALSTACK_BASE, 201)
        ok = bank.call("publish", {"base": 1, "request": "ga-edit2",
                                   "changes": ANCESTOR_RETARGET_ONLY,
                                   "protected": GUARDS_DUAL}, 201)
        check("单编辑对照 B（改祖先名）放行",
              all(not p["blocked"] and p["change"] == "same" for p in ok["guard"]["probes"]), ok)
        check("对照 B 保护地址仍命中细前缀 office",
              probe_outlet(bank, V4_INHERIT) == ("office", "198.51.100.128/25")
              and probe_outlet(bank, V6_INHERIT) == ("office", "2001:db8:0:1::1/128"))
    return {"stacked_reject_wall_ms": wall_ms}


# ---------------------------------------------------------------------------
# 场景 3：三类出口分歧，双栈逐地址分类
# ---------------------------------------------------------------------------
def scenario_reasons():
    with Workbench() as bank:
        bank.call("publish", REASONS_BASE, 201)
        status, body, _ = post_raw(bank, "publish", {
            "base": 1, "request": "ga-reasons", "changes": REASONS_BATCH,
            "protected": REASONS_GUARDS})
        check("三类分歧批拒签 422", status == 422, (status, body))
        by_addr = {p["address"]: p for p in body["probes"]}
        expected = {
            "198.51.100.129": ("outlet-change", "office", "vpn", "198.51.100.128/25", "198.51.100.128/25"),
            "198.51.200.7": ("egress-lost", "office", None, "198.51.200.0/24", None),
            "198.51.201.9": ("route-gained", None, "office", None, "198.51.201.0/24"),
            "2001:db8:0:1::1": ("outlet-change", "office", "vpn", "2001:db8:0:1::1/128", "2001:db8:0:1::1/128"),
            "2001:db8:2::7": ("egress-lost", "office", None, "2001:db8:2::/64", None),
            "2001:db8:3::9": ("route-gained", None, "office", None, "2001:db8:3::/64"),
        }
        check("六地址逐报告齐全", set(by_addr) == set(REASONS_GUARDS), list(by_addr))
        for address, (reason, bo, ao, bp, ap) in expected.items():
            item = by_addr[address]
            check(f"{address} 分类 {reason}", item["reason"] == reason and item["blocked"] is True, item)
            before, after = item["before"], item["after"]
            check(f"{address} 原命中出口", (before or {}).get("outlet") == bo, before)
            check(f"{address} 拟命中出口", (after or {}).get("outlet") == ao, after)
            check(f"{address} 原命中前缀", (before or {}).get("prefix") == bp, before)
            check(f"{address} 拟命中前缀", (after or {}).get("prefix") == ap, after)
        check("6 条违例全部上送", len(body["violations"]) == 6, body.get("violations"))
        check("拒签不留帧", wal_frame_count(bank) == 1)
        bank.call("receipt", request="ga-reasons", expected=404)
        return {"classified": len(expected)}


# ---------------------------------------------------------------------------
# 场景 4：回执与重试体验；同标识不同保护范围必须判出
# ---------------------------------------------------------------------------
def scenario_receipt_scope():
    with Workbench() as bank:
        bank.call("publish", DUALSTACK_BASE, 201)
        body = {"base": 1, "request": "scope-r1", "changes": ALLOW_FOLLOWUP,
                "protected": list(reversed(GUARDS_DUAL))}  # 顺序不同，规范后同范围
        first = bank.call("publish", body, 201)
        retry_same_order = bank.call("publish", body, 200)
        check("同内容重试 repeated", retry_same_order["repeated"] is True, retry_same_order)
        check("重试返回原代次与摘要",
              retry_same_order["revision"] == first["revision"]
              and retry_same_order["digest"] == first["digest"],
              (first, retry_same_order))
        retry_canonical = bank.call("publish",
                                    {**body, "protected": GUARDS_DUAL}, 200)
        check("保护地址顺序不影响请求身份",
              retry_canonical["repeated"] is True
              and retry_canonical["digest"] == first["digest"], retry_canonical)
        clash = bank.call("publish", {**body, "protected": [V4_INHERIT]}, 409)
        check("不同保护范围判 request-reused",
              clash["code"] == "request-reused" and clash["revision"] == first["revision"], clash)
        record = bank.call("receipt", request="scope-r1")
        check("原回执摘要未被异范围请求改写", record["digest"] == first["digest"], record)
        clash_changes = bank.call("publish", {**body, "changes": STACKED_FOLLOWUP}, 409)
        check("同标识不同变更仍拒绝", clash_changes["code"] == "request-reused", clash_changes)
        # 别名字段与规范字段等价进入同一身份。
        alias_body = {"base": 2, "request": "scope-alias", "changes": ALLOW_FOLLOWUP,
                     "protected_addresses": GUARDS_DUAL}
        alias_ok = bank.call("publish", alias_body, 201)
        check("protected_addresses 别名可用", alias_ok["revision"] == 3 and alias_ok["protected"] == GUARDS_DUAL, alias_ok)
        alias_clash = bank.call("publish",
                                {"base": 2, "request": "scope-alias", "changes": ALLOW_FOLLOWUP,
                                 "guards": [V4_INHERIT]}, 409)
        check("别名与规范字段混用时按范围冲突判出", alias_clash["code"] == "request-reused", alias_clash)
        return {"first_revision": first["revision"], "digest": first["digest"]}


# ---------------------------------------------------------------------------
# 场景 5：256 编辑 + 64 保护地址，1 秒内确认或给出拒签解释
# ---------------------------------------------------------------------------
def scenario_performance():
    with Workbench() as bank:
        bank.call("publish", {"request": "perf-base", "base": 0, "changes": [
            {"prefix": "198.51.100.0/24", "outlet": "office"},
            {"prefix": "2001:db8::/32", "outlet": "office-v6"},
        ]}, 201)
        guards64 = [f"198.51.100.{i}" for i in range(1, 65)]
        big_edits = [{"prefix": f"10.0.{i}.0/24", "outlet": f"edge-{i % 8}"}
                     for i in range(256)]
        check("规模构造为 256 编辑 + 64 护址", len(big_edits) == 256 and len(guards64) == 64)
        status, ok, wall_ok = post_raw(bank, "publish", {
            "base": 1, "request": "perf-ok", "changes": big_edits, "protected": guards64})
        TIMINGS["perf_approve_wall_ms"] = wall_ok
        check("大批量确认 201", status == 201, (status, ok))
        check("大批量确认端到端 < 1000ms", wall_ok < 1000, wall_ok)
        check("64 护址全部放行", ok["guard"]["checked"] == 64 and ok["guard"]["blocked"] == 0,
              ok.get("guard"))
        TIMINGS["perf_guard_eval_ok_ms"] = ok["guard"]["elapsed_ms"]

        bad_edits = [{"prefix": f"10.0.{i}.0/24", "outlet": f"edge-{i % 8}"}
                     for i in range(255)]
        bad_edits.append({"prefix": "198.51.100.0/24", "outlet": "relay"})
        status, bad, wall_bad = post_raw(bank, "publish", {
            "base": 2, "request": "perf-bad", "changes": bad_edits, "protected": guards64})
        TIMINGS["perf_reject_wall_ms"] = wall_bad
        check("大批量拒签 422", status == 422, (status, bad))
        check("拒签解释端到端 < 1000ms", wall_bad < 1000, wall_bad)
        check("64 条逐地址解释齐全且全部违例",
              len(bad["probes"]) == 64 and bad["blocked"] == 64
              and all(p["reason"] == "outlet-change" for p in bad["probes"]), bad)
        TIMINGS["perf_guard_eval_bad_ms"] = bad["elapsed_ms"]
        state = bank.call("state")
        check("大批量拒签不推进代次（停在 2）", state["revision"] == 2, state)
        check("日志帧恰为两笔已批准发布", wal_frame_count(bank) == 2)
        bank.call("receipt", request="perf-bad", expected=404)
        return {"approve_wall_ms": wall_ok, "reject_wall_ms": wall_bad,
                "eval_ok_ms": ok["guard"]["elapsed_ms"], "eval_bad_ms": bad["elapsed_ms"]}


# ---------------------------------------------------------------------------
# 场景 6：同基准另一提交者 + 后台刷段；拒签无痕；批准结果重启可查
# ---------------------------------------------------------------------------
def scenario_concurrency_restart():
    with Workbench() as bank:
        bank.call("publish", DUALSTACK_BASE, 201)  # 代次 1

        def guard_client():
            return post_raw(bank, "publish", {
                "base": 1, "request": "concurrent-guard", "changes": STACKED_FOLLOWUP,
                "protected": GUARDS_DUAL})

        def other_client():
            return bank.call("publish", {
                "base": 1, "request": "other-same-base",
                "changes": [{"prefix": "172.16.0.0/12", "outlet": "backbone"}]}, 201)

        with ThreadPoolExecutor(max_workers=2) as pool:
            guard_future = pool.submit(guard_client)
            other_future = pool.submit(other_client)
            g_status, g_body, _ = guard_future.result()
            other = other_future.result()
        check("另一位同基准批次先/后串行提交成功到代次 2",
              other["revision"] == 2 and other["request"] == "other-same-base", other)
        # 护址批要么在基准 1 上被策略拒签（422 guard），要么因另一提交先推进
        # 基准而收到过期 409；两者都必须零副作用。
        check("并发护址批得到拒签或过期",
              (g_status == 422 and g_body.get("code") == "guard")
              or (g_status == 409 and g_body.get("code") == "stale"),
              (g_status, g_body))
        check("并发拒签标识无回执", bank.call("receipt", request="concurrent-guard", expected=404).get("code") == "receipt")

        job = bank.queue("checkpoint")
        done = bank.wait(job)
        check("后台刷段完成且截止代次 2", done["state"] == "done" and done["changed"] is True
              and done["through"] == 2, done)
        state = bank.call("state")
        check("刷段后现行代次仍为 2、已刷到 2", state["revision"] == 2 and state["through"] == 2, state)
        frames_after_flush = wal_frame_count(bank)
        wal_bytes_after_flush = state["wal_bytes"]
        check("刷段不写日志帧（仍是 2 帧）", frames_after_flush == 2, frames_after_flush)

        # 刷段之后再拒一次：读路径已含有序段，模拟必须仍正确。
        status, after_bad, _ = post_raw(bank, "publish", {
            "base": 2, "request": "after-flush-guard",
            "changes": [{"prefix": "198.51.100.128/25", "outlet": "vpn"}],
            "protected": [V4_INHERIT]})
        check("刷段后护址拒签 422", status == 422 and after_bad["code"] == "guard", (status, after_bad))
        check("刷段后拒签给出原命中 office/25 与拟命中 vpn/25",
              after_bad["probes"][0]["before"]["outlet"] == "office"
              and after_bad["probes"][0]["after"]["outlet"] == "vpn", after_bad)
        state2 = bank.call("state")
        check("拒签不留下新代次", state2["revision"] == 2, state2)
        check("拒签不留下日志字节", state2["wal_bytes"] == wal_bytes_after_flush,
              (state2["wal_bytes"], wal_bytes_after_flush))
        check("拒签不留下日志帧", wal_frame_count(bank) == frames_after_flush == 2)
        check("拒签不留下回执", bank.call("receipt", request="after-flush-guard", expected=404)["code"] == "receipt")

        # 批准一个完整护址批（同名祖先继承），随后重启。
        approved = bank.call("publish", {
            "base": 2, "request": "approved-guard", "changes": ALLOW_FOLLOWUP,
            "protected": GUARDS_DUAL}, 201)
        check("刷段后批准护址批到代次 3", approved["revision"] == 3
              and all(not p["blocked"] for p in approved["guard"]["probes"]), approved)
        receipt_before = bank.call("receipt", request="approved-guard")
        table_before = bank.call("table")
        probe_before_v4 = bank.probe(V4_INHERIT)
        probe_before_v6 = bank.probe(V6_INHERIT)

        bank.stop()
        bank.start()
        restart_state = bank.call("state")
        # 清单已刷到代次 2，故重启只需把边界之后的第 3 帧重放进活动层；
        # 三张帧的回执都会在重放中重建。
        check("重启后恢复到代次 3 并重放边界后 1 帧",
              restart_state["revision"] == 3 and restart_state["restart"]["replayed"] == 1,
              restart_state["restart"])
        receipt_after = bank.call("receipt", request="approved-guard")
        check("已批准回执重启后逐字段可查", receipt_after == receipt_before,
              {"before": receipt_before, "after": receipt_after})
        check("被拒标识重启后仍无回执（并发批）",
              bank.call("receipt", request="concurrent-guard", expected=404)["code"] == "receipt")
        check("被拒标识重启后仍无回执（刷段后批）",
              bank.call("receipt", request="after-flush-guard", expected=404)["code"] == "receipt")
        check("重启后保护地址出口保持继承结果",
              bank.probe(V4_INHERIT) == probe_before_v4
              and bank.probe(V6_INHERIT) == probe_before_v6,
              {"v4": bank.probe(V4_INHERIT), "v6": bank.probe(V6_INHERIT)})
        table_after = bank.call("table")
        check("重启后完整交付表摘要一致", table_after["sha256"] == table_before["sha256"],
              {"before": table_before["sha256"], "after": table_after["sha256"]})
        check("重启后日志帧仍为 3（拒签从未入帧）", wal_frame_count(bank) == 3)
        return {
            "approved_revision": approved["revision"],
            "receipt_digest": receipt_before["digest"],
            "table_sha256": table_before["sha256"],
            "restart_replayed": restart_state["restart"]["replayed"],
        }


SCENARIOS = [
    ("dualstack_ancestor_inheritance", scenario_inheritance),
    ("stacked_two_edits_block", scenario_stacked_block),
    ("three_rejection_reasons_dualstack", scenario_reasons),
    ("receipt_retry_and_scope_collision", scenario_receipt_scope),
    ("scale_256_edits_64_guards_1s", scenario_performance),
    ("concurrent_same_base_flush_restart", scenario_concurrency_restart),
]


def main():
    results = {}
    for name, fn in SCENARIOS:
        print(f"[guard-accept] 场景开始：{name}", flush=True)
        results[name] = fn()
        print(f"[guard-accept] 场景通过：{name}（累计 {len(CHECKS)} 项断言）", flush=True)
    report = {"ok": True, "checks": len(CHECKS), "timings_ms": TIMINGS, "scenarios": results}
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    print(f"\nGUARD ACCEPTANCE PASSED：{len(CHECKS)} 项断言，{len(SCENARIOS)} 个双栈场景全部通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
