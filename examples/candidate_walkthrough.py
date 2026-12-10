"""候选发布协作台的端到端演练：两页协作、冲突取舍、钉版发布、外部推进、
重启/刷段/误重送 durability，以及 10 并行会话 200 条变更的保存时延。

运行：
    python3 examples/candidate_walkthrough.py all
    python3 examples/candidate_walkthrough.py collab
"""
import json
import statistics
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from walkthrough import SAMPLE, Workbench  # noqa: E402


def create_candidate(bank, title="双栈候选 R002"):
    return bank.call("candidate-create", {"title": title}, 201)["candidate"]


def save_part(bank, cid, revision, author, changes, name=None, request=None):
    body = {"candidate": cid, "revision": revision, "author": author,
            "changes": [{"prefix": p, "outlet": o} for p, o in changes]}
    if name is not None:
        body["name"] = name
    if request is not None:
        body["request"] = request
    return bank.call("candidate-save", body, 201)


def get_candidate(bank, cid):
    return bank.call("candidate", id=cid)["candidate"]


# ------------------------------------------------------------- 场景一/二/三
def collab(bank):
    """两位从同一候选版本改不同前缀；同前缀冲突留给签发者；签发钉版后新修订不混入。"""
    bank.seed()  # 卷代次 1，样例六行
    cand = create_candidate(bank)
    cid, rev0 = cand["id"], cand["revision"]
    assert rev0 == 0 and cand["base"] == 1

    # 页面一：运营，只改 IPv4 段；页面二：变更工程师，只改 IPv6 段。
    a = save_part(bank, cid, 0, "ops", [
        ("10.20.0.0/24", "ridge"), ("10.20.1.0/24", "ridge")], name="运营")
    b = save_part(bank, cid, 0, "engineer", [
        ("2001:db8:20::/48", "cedar"), ("2001:db8:20:1::/64", "cedar")], name="变更工程师")
    assert a["save"]["revision"] == 1 and b["save"]["revision"] == 2
    cand = get_candidate(bank, cid)
    merged = {e["prefix"]: e for e in cand["entries"]}
    assert set(merged) == {"10.20.0.0/24", "10.20.1.0/24",
                           "2001:db8:20::/48", "2001:db8:20:1::/64"}
    assert merged["10.20.0.0/24"]["sources"] == ["运营"]
    assert merged["2001:db8:20::/48"]["sources"] == ["变更工程师"]
    assert bank.call("candidates")["candidates"][0]["revision"] == 2

    # 第二轮：同一前缀分别撤告 / 改出口；同一出口的重复提交合为一处。
    save_part(bank, cid, 2, "ops", [
        ("10.20.0.0/24", None), ("10.20.1.0/24", "ridge"),
        ("10.30.0.0/24", "moss")], name="运营")
    save_part(bank, cid, 3, "engineer", [
        ("2001:db8:20::/48", "cedar"), ("2001:db8:20:1::/64", "cedar"),
        ("10.20.0.0/24", "slate"), ("10.30.0.0/24", "moss")], name="变更工程师")
    cand = get_candidate(bank, cid)
    conflict = next(e for e in cand["entries"] if e["prefix"] == "10.20.0.0/24")
    assert conflict["status"] == "conflict"
    assert {o["outlet"] for o in conflict["options"]} == {None, "slate"}
    dup = next(e for e in cand["entries"] if e["prefix"] == "10.30.0.0/24")
    assert dup["status"] == "merged" and dup["submissions"] == 2 and dup["outlet"] == "moss"
    assert {tuple(sorted(o["authors"])) for o in dup["options"]} == {("变更工程师", "运营")}

    # 签发者未明确取舍时不得签发。
    blocked = bank.call("candidate-sign",
                        {"candidate": cid, "revision": 4, "signer": "值班签发者"}, 409)
    assert blocked["code"] == "conflict-unresolved"
    assert blocked["conflicts"][0]["prefix"] == "10.20.0.0/24"

    # 签发者明确选择工程师的出口 slate，确认候选 r4。
    signed = bank.call("candidate-sign", {
        "candidate": cid, "revision": 4, "signer": "值班签发者",
        "decisions": {"10.20.0.0/24": "slate"}}, 201)["signing"]
    sid = signed["id"]
    assert signed["candidate_revision"] == 4 and signed["base"] == 1
    assert {c["prefix"]: c["outlet"] for c in signed["changes"]} == {
        "10.20.0.0/24": "slate", "10.20.1.0/24": "ridge", "10.30.0.0/24": "moss",
        "2001:db8:20::/48": "cedar", "2001:db8:20:1::/64": "cedar"}

    # 确认之后，另一页刚保存了新修订 r5（含一个新 IPv6 前缀）。
    newer = save_part(bank, cid, 4, "engineer", [
        ("2001:db8:20::/48", "cedar"), ("2001:db8:20:1::/64", "cedar"),
        ("10.20.0.0/24", "slate"), ("10.30.0.0/24", "moss"),
        ("2001:db8:99::/64", "latent")], name="变更工程师")
    assert newer["save"]["revision"] == 5

    # 只能发布刚确认的 r4 签发版；r5 的修改不得上线。
    published = bank.call("candidate-publish", {"signing": sid}, 201)
    receipt = published["receipt"]
    assert receipt["revision"] == 2 and receipt["count"] == 5
    assert receipt["request"] == "cand-" + sid[4:]
    assert published["repeated"] is False

    probes = {addr: bank.probe(addr)["match"] for addr in
              ("10.20.0.1", "10.20.1.1", "10.30.0.1",
               "2001:db8:20:1::1", "2001:db8:99::1", "198.51.100.129")}
    assert probes["10.20.0.1"]["outlet"] == "slate"
    assert probes["10.20.1.1"]["outlet"] == "ridge"
    assert probes["10.30.0.1"]["outlet"] == "moss"
    assert probes["2001:db8:20:1::1"]["outlet"] == "cedar"
    assert probes["2001:db8:99::1"]["prefix"] == "2001:db8::/32"  # 仍是样例覆盖
    assert probes["198.51.100.129"]["outlet"] == "flint"

    # 误重送签发页面：同一签发再发布，返回唯一原回执。
    again = bank.call("candidate-publish", {"signing": sid}, 200)
    assert again["repeated"] is True and again["receipt"] == receipt
    via_receipt = bank.call("receipt", request=receipt["request"])
    assert via_receipt == {k: v for k, v in receipt.items()}

    cand = get_candidate(bank, cid)
    assert cand["revision"] == 5 and cand["base"] == 2 and cand["review_required"] is False
    assert any(s["id"] == sid and s["status"] == "published"
               and s["receipt"]["revision"] == 2 for s in cand["signings"])
    return {"candidate": cid, "signing": sid, "receipt": receipt,
            "probes": {k: (v or {}).get("outlet") for k, v in probes.items()},
            "duplicate_merged": "10.30.0.0/24", "pinned_revision": 4,
            "pending_next_revision": 5}


# ------------------------------------------------------------- 场景四
def external(bank):
    """卷被外部推进：候选保留并提示复核；重新锚定后可再签发发布。"""
    bank.seed()
    cand = create_candidate(bank)
    cid = cand["id"]
    save_part(bank, cid, 0, "ops", [("10.77.0.0/24", "loop")], name="运营")
    signed = bank.call("candidate-sign",
                       {"candidate": cid, "revision": 1, "signer": "签发者"}, 201)["signing"]
    sid = signed["id"]
    assert signed["base"] == 1

    # 外部进程/值班台直接推进卷（绕过候选台）。
    external_receipt = bank.publish(1, "external-advance",
                                   ("10.77.0.0/24", "external-out"), expected=201)
    assert external_receipt["revision"] == 2

    # 发布旧锚定的签发版必须被卷栅栏拒绝。
    stale = bank.call("candidate-publish", {"signing": sid}, 409)
    assert stale["code"] == "stale" and stale["revision"] == 2

    # 候选与签发内容完整保留，并给出复核信号与差异。
    cand = get_candidate(bank, cid)
    assert cand["revision"] == 1 and cand["base"] == 1 and cand["volume_revision"] == 2
    assert cand["review_required"] is True
    drift = next(d for d in cand["drift"] if d["prefix"] == "10.77.0.0/24")
    assert drift["want"] == "loop" and drift["live"] == "external-out"
    kept_signing = bank.call("signing", id=sid)["signing"]
    assert kept_signing["changes"][0]["outlet"] == "loop" and kept_signing["status"] == "signed"

    # 签发者复核并重新锚定到现行代次，生成复核修订 r2，再签发 r2。
    rebased = bank.call("candidate-rebase",
                        {"candidate": cid, "revision": 1, "signer": "值班签发者"}, 201)["candidate"]
    assert rebased["revision"] == 2 and rebased["base"] == 2 and rebased["review_required"] is False
    signed2 = bank.call("candidate-sign",
                        {"candidate": cid, "revision": 2, "signer": "值班签发者"}, 201)["signing"]
    assert signed2["base"] == 2
    pub = bank.call("candidate-publish", {"signing": signed2["id"]}, 201)
    assert pub["receipt"]["revision"] == 3
    assert bank.probe("10.77.0.1")["match"]["outlet"] == "loop"  # 候选取舍覆盖外部值
    return {"external_revision": 2, "stale_code": stale["code"],
            "candidate_kept": cid, "rebased_to": 2, "final_receipt": pub["receipt"]}


# ------------------------------------------------------------- 持久化演练
def durability(bank):
    """后台刷段、强杀重启、签发页误重送后，候选/签发/唯一回执均可核对。"""
    bank.seed()
    bank.maintain("checkpoint")  # 样例进入有序段（截止代次 1）
    cand = create_candidate(bank)
    cid = cand["id"]
    save_part(bank, cid, 0, "ops", [("10.88.0.0/24", "driftwood")], name="运营")
    signed = bank.call("candidate-sign",
                       {"candidate": cid, "revision": 1, "signer": "签发者"}, 201)["signing"]
    sid = signed["id"]
    pub = bank.call("candidate-publish", {"signing": sid}, 201)
    receipt = pub["receipt"]
    bank.maintain("checkpoint")  # 候选发布的新活动记录再刷一段（截止代次 2）

    # 签发页面误重送（发布请求重复）。
    dup = bank.call("candidate-publish", {"signing": sid}, 200)
    assert dup["repeated"] is True and dup["receipt"] == receipt

    # 进程强杀后重启同一卷。
    bank.stop(abrupt=True)
    bank.start()
    state = bank.call("state")
    assert state["revision"] == receipt["revision"]
    cand = get_candidate(bank, cid)
    assert cand["revision"] == 1 and cand["entries"][0]["outlet"] == "driftwood"
    sig = bank.call("signing", id=sid)["signing"]
    assert sig["status"] == "published" and sig["receipt"] == receipt
    assert bank.call("receipt", request=receipt["request"]) == receipt
    # 重启后再次误重送，仍是唯一回执。
    again = bank.call("candidate-publish", {"signing": sid}, 200)
    assert again["repeated"] is True and again["receipt"]["request"] == receipt["request"]
    assert bank.probe("10.88.0.1")["match"]["outlet"] == "driftwood"

    # 重启后后台压实仍可运行（两段合并），旧候选与回执不受影响。
    compacted = bank.maintain("compact")
    assert compacted["changed"] is True
    cand2 = get_candidate(bank, cid)
    assert cand2["id"] == cid and cand2["signings"][0]["receipt"]["revision"] == receipt["revision"]
    return {"receipt": receipt, "restart_replayed": state["restart"]["replayed"],
            "compact_removed": compacted["removed"],
            "probe_after_restart": bank.probe("10.88.0.1")["match"]["outlet"],
            "unique_request": receipt["request"]}


# ------------------------------------------------------------- 性能演练
def performance(bank):
    """10 个并行会话共 200 条变更；每次保存往返（含可见候选回包）< 1 秒。"""
    bank.seed()
    cand = create_candidate(bank, "200 条并行变更")
    cid = cand["id"]
    latencies, failures = [], []
    lock = threading.Lock()
    barrier = threading.Barrier(10)

    def session(i):
        author = f"perf-{i}"
        changes = [(f"10.{i}.{j}.0/24", f"out{i % 8}") for j in range(20)]
        barrier.wait()
        cumulative = []
        for k in range(20):
            cumulative.append(changes[k])
            started = time.perf_counter()
            try:
                response = bank.call("candidate-save",
                                     {"candidate": cid, "revision": 0, "author": author,
                                      "name": f"并行会话{i}",
                                      "changes": [{"prefix": p, "outlet": o}
                                                 for p, o in cumulative]}, 201)
                elapsed = time.perf_counter() - started
                assert response["save"]["count"] == k + 1
            except AssertionError as exc:  # 状态码断言失败
                failures.append(str(exc))
                return
            with lock:
                latencies.append(elapsed)

    with ThreadPoolExecutor(max_workers=10) as pool:
        list(pool.map(session, range(10)))
    assert not failures, failures
    assert len(latencies) == 200
    worst = max(latencies)
    assert worst < 1.0, f"最慢保存 {worst:.3f}s 超过 1 秒"
    cand = get_candidate(bank, cid)
    assert len(cand["entries"]) == 200 and cand["counts"]["conflicts"] == 0
    fetch_started = time.perf_counter()
    bank.call("candidate", id=cid)
    fetch_ms = (time.perf_counter() - fetch_started) * 1000

    signed = bank.call("candidate-sign",
                       {"candidate": cid, "revision": cand["revision"], "signer": "压测签发"}, 201)["signing"]
    assert len(signed["changes"]) == 200
    pub = bank.call("candidate-publish", {"signing": signed["id"]}, 201)
    assert pub["receipt"]["count"] == 200 and pub["receipt"]["revision"] == 2
    return {"saves": len(latencies), "changes": 200, "sessions": 10,
            "latency_ms": {"max": round(worst * 1000, 2),
                           "p95": round(sorted(latencies)[int(len(latencies) * 0.95) - 1] * 1000, 2),
                           "avg": round(statistics.mean(latencies) * 1000, 2)},
            "candidate_fetch_ms": round(fetch_ms, 2),
            "publish_receipt": pub["receipt"]}


# ------------------------------------------------------------- JSON 交接
def handoff(bank):
    """值班互传 JSON：导出候选包，在另一个卷实例导入后仍可核对候选与签发内容。"""
    bank.seed()
    cand = create_candidate(bank, "JSON 交接候选")
    cid = cand["id"]
    save_part(bank, cid, 0, "ops", [("172.16.5.0/24", "bridge")], name="运营")
    signed = bank.call("candidate-sign",
                       {"candidate": cid, "revision": 1, "signer": "签发者"}, 201)["signing"]
    bundle = bank.call("candidate-export", id=cid)
    assert bundle["format"] == "cedar-candidate-bundle-1"
    assert bundle["candidate"]["id"] == cid and len(bundle["signings"]) == 1

    other = Workbench()
    other.__enter__()
    try:
        imported = other.call("candidate-import", bundle, 201)
        assert imported["imported"] == cid and imported["signings"] == 1
        got = other.call("candidate", id=cid)["candidate"]
        assert got["entries"][0]["outlet"] == "bridge"
        sig = other.call("signing", id=signed["id"])["signing"]
        assert sig["changes"][0] == {"prefix": "172.16.5.0/24", "outlet": "bridge"}
        assert other.call("candidates")["candidates"][0]["id"] == cid
    finally:
        other.__exit__(None, None, None)
    return {"bundle_bytes": len(json.dumps(bundle, ensure_ascii=False).encode()),
            "imported": cid, "signing_kept": signed["id"]}


WORKFLOWS = {fn.__name__: fn for fn in (collab, external, durability, performance, handoff)}


def main():
    import argparse
    parser = argparse.ArgumentParser(description="候选发布协作台演练")
    parser.add_argument("workflow", choices=[*WORKFLOWS, "all"])
    args = parser.parse_args()
    names = list(WORKFLOWS) if args.workflow == "all" else [args.workflow]
    for name in names:
        with Workbench() as bank:
            result = WORKFLOWS[name](bank)
        print(json.dumps({"workflow": name, "result": result}, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
