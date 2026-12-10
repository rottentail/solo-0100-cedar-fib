"""读侧重构的可复跑验收脚本（进程内，不依赖 HTTP）。

在一个临时卷上依次制造「旧发布 → 同前缀多次覆盖 → 撤告遮蔽」三种状态，并把
它们分别留在多个有序段与活动记录中，随后逐条断言：

1. 点查在撤告后仍继承同族较短祖先，且不跨地址族；
2. 两代对照能区分同出口的前缀变化（coverage）与出口切换（outlet）；
3. 交付表只包含真实存在（未撤告）的规则，并带正确发布代次；
4. 同一张旧读票在刷段、压实和并发发布前后给出完全相同的命中与交付摘要；
5. 现行读随发布前进，固定视图保持原状态。

脚本同时兼容重构前的基线代码（没有 view.rules/VisibleRule 时走旧接口），
便于 examples/read_compat_driver.sh 跨提交比对。
"""

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cedarfib.volume import Volume
from cedarfib.prefix import parse_prefix, address
from cedarfib import forward, exchange
from cedarfib.rules import Version


def publish(volume, request, base, *pairs):
    from cedarfib.release import Release
    from cedarfib.rules import Edit
    changes = tuple(Edit(parse_prefix(prefix), outlet) for prefix, outlet in pairs)
    return volume.commit(Release(request, base, changes))


def view(volume, ticket=None):
    return volume.view(ticket)


def rule_rows(volume, ticket=None):
    """返回 {prefix: (outlet, published)}，兼容重构前后的 ReadView。"""
    current = view(volume, ticket)
    if hasattr(current, "rules"):
        return {rule.prefix.text: (rule.outlet, rule.revision) for rule in current.rules()}
    rows = {}
    for layer in current.layers:
        rows.update(layer.entries)
    rows.update(current.active)
    return {prefix.text: (version.outlet, version.revision)
            for prefix, version in rows.items() if version.outlet is not None}


def check(condition, detail):
    if not condition:
        raise AssertionError(detail)
    print(f"  ✓ {detail}")


def run():
    with tempfile.TemporaryDirectory(prefix="cedar-read-compat-") as scratch:
        root = Path(scratch)
        volume = Volume(root)
        identity = volume.manifest.identity

        # 第一代：旧发布，建立同族三级覆盖与双栈默认路由。
        publish(volume, "seed", 0,
                ("0.0.0.0/0", "harbor"),
                ("198.51.100.0/24", "amber"),
                ("198.51.100.128/25", "flint"),
                ("2001:db8::/32", "quartz"),
                ("2001:db8:0:1::/64", "spruce"),
                ("2001:db8:0:1::1/128", "flint"))
        volume.maintain("checkpoint")  # 段 1：旧发布事实
        seed_ticket = volume.pin()["ticket"]
        seed_package = exchange.freeze(identity, view(volume, seed_ticket))

        # 第二代：同前缀多次覆盖（同出口换前缀、再换出口），留在活动层后刷段。
        publish(volume, "override-a", 1,
                ("198.51.100.128/25", "amber"),       # 同出口覆盖
                ("198.51.100.192/26", "amber"),
                ("2001:db8:0:1::1/128", "spruce"))
        mid_ticket = volume.pin()["ticket"]
        publish(volume, "override-b", 2,
                ("198.51.100.128/25", "flint"))       # 再次覆盖，出口切回
        volume.maintain("checkpoint")  # 段 2：覆盖事实

        # 第三代：撤告遮蔽。先刷一段，再留一条撤告在活动层。
        publish(volume, "withdraw-a", 3,
                ("2001:db8:0:1::1/128", None))
        volume.maintain("checkpoint")  # 段 3：部分撤告
        publish(volume, "withdraw-b", 4,
                ("198.51.100.128/25", None))          # 活动层撤告

        print("场景：旧发布 / 覆盖 / 撤告分布在 3 个有序段与活动层")
        state = volume.inspect()
        check(len(state["layers"]) == 3 and state["active"] == 1,
              f"三段加一条活动记录（layers={len(state['layers'])}, active={state['active']}）")

        # 1. 点查继承祖先：/25 撤告后回退 /24；v6 /128 撤告后回退 /64。
        hit = forward.probe(view(volume), address("198.51.100.129"))
        check(hit["match"] == {"prefix": "198.51.100.0/24", "outlet": "amber", "published": 1},
              "撤告后点查回退到仍可见的祖先 /24 amber")
        v6 = forward.probe(view(volume), address("2001:db8:0:1::1"))
        check(v6["match"]["prefix"] == "2001:db8:0:1::/64" and v6["match"]["outlet"] == "spruce",
              "IPv6 撤告 /128 后回退 /64 spruce")
        naked = forward.probe(view(volume), address("203.0.113.7"))
        check(naked["match"] == {"prefix": "0.0.0.0/0", "outlet": "harbor", "published": 1},
              "无更具体覆盖时命中默认路由")
        check(forward.probe(view(volume), address("2001:db9::1"))["match"] is None,
              "默认路由不跨地址族，另一族空洞返回空命中")

        # 旧票仍看到撤告前的 /25 flint（祖先继承 + 快照隔离）。
        old_hit = forward.probe(view(volume, seed_ticket), address("198.51.100.129"))
        check(old_hit["match"]["outlet"] == "flint" and old_hit["match"]["prefix"] == "198.51.100.128/25",
              "旧读票保留撤告前的最长前缀命中")

        # 2. 对照：同出口的前缀变化是 coverage，出口切换是 outlet。
        from cedarfib.comparison import compare
        coverage = compare(view(volume, mid_ticket), view(volume),
                           [address("198.51.100.129"), address("2001:db8:0:1::1")])
        check([row["change"] for row in coverage["probes"]] == ["coverage", "coverage"],
              "同出口仅命中前缀变化标记为 coverage")
        outlet_change = compare(view(volume, seed_ticket), view(volume, mid_ticket),
                                [address("198.51.100.129")])
        check(outlet_change["probes"][0]["change"] == "outlet",
              "出口切换标记为 outlet")

        # 3. 交付只含真实存在的规则与正确发布代次。
        live_rows = rule_rows(volume)
        check("198.51.100.128/25" not in live_rows and "2001:db8:0:1::1/128" not in live_rows,
              "交付中不含已撤告前缀")
        check(live_rows["198.51.100.192/26"] == ("amber", 2),
              "覆盖规则带最新发布代次 2")
        check(live_rows["198.51.100.0/24"] == ("amber", 1) and live_rows["0.0.0.0/0"] == ("harbor", 1),
              "未触动的祖先规则保留原代次 1")
        live_package = exchange.freeze(identity, view(volume))
        check(exchange.verify(json.loads(json.dumps(live_package)))["valid"],
              "现行交付包可独立核验通过")
        check(len(live_package["table"]["routes"]) == len(live_rows),
              f"交付条目数与可见规则一致（{len(live_rows)} 条）")
        check(all(1 <= row["published"] <= volume.revision for row in live_package["table"]["routes"]),
              "每条交付规则的发布代次落在卷代次范围内")

        # 4. 同一旧票在刷段、压实、并发发布前后命中与摘要完全相同。
        def ticket_stable(tag):
            check(forward.probe(view(volume, seed_ticket), address("198.51.100.129")) == old_hit,
                  f"{tag}后旧票点查命中不变")
            package = exchange.freeze(identity, view(volume, seed_ticket))
            check(package == seed_package, f"{tag}后旧票交付摘要与条目字节级不变")

        ticket_stable("刷段")
        compact_result = volume.maintain("compact")
        check(compact_result["changed"] and compact_result["removed"] >= 2,
              f"压实合并并移除旧段（removed={compact_result['removed']}）")
        ticket_stable("压实")
        # 压实后现行解释不变。
        check(forward.probe(view(volume), address("198.51.100.129"))["match"]["outlet"] == "amber",
              "压实后现行读仍回退 /24 amber")
        check(rule_rows(volume) == live_rows, "压实后现行可见规则集合不变")

        # 并发发布：多个写线程在基准代次上竞争，只有一个能推进。
        import threading
        outcomes = []

        def contender(token):
            try:
                outcomes.append((token, publish(volume, f"race-{token}", volume.revision,
                                                ("198.51.100.0/24", "coral"))))
            except Exception as exc:  # noqa: BLE001 - 记录失败候选即可
                outcomes.append((token, getattr(exc, "body", {"code": type(exc).__name__})))

        threads = [threading.Thread(target=contender, args=(i,)) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        winners = [item for item in outcomes if isinstance(item[1], tuple)]
        check(len(winners) == 1, f"并发发布仅一个候选成功（{len(winners)}/4）")
        ticket_stable("并发发布")

        # 5. 现行读随发布前进，固定视图不动。
        advanced = forward.probe(view(volume), address("198.51.100.129"))
        check(advanced["match"]["outlet"] == "coral" and advanced["revision"] == volume.revision,
              f"现行读随发布前进到 coral（代次 {volume.revision}）")
        check(view(volume, seed_ticket).revision == 1, "固定视图仍指向代次 1")
        frozen_rows = rule_rows(volume, seed_ticket)
        check(frozen_rows["198.51.100.128/25"] == ("flint", 1) and len(frozen_rows) == 6,
              "固定交付仍含撤告前的 6 条规则")

        volume.close()
        print(f"全部读侧兼容断言通过，最终代次 {volume.revision}。")
        return {"revision": volume.revision, "visible_rules": len(live_rows),
                "pinned_rules": len(frozen_rows), "segments": len(state["layers"])}


if __name__ == "__main__":
    print(json.dumps(run(), ensure_ascii=False, sort_keys=True))
