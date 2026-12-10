# 杉径接班 5 分钟识别卡（值班台张贴版）

**铁闸门：判定前，原卷写入次数必须为 0。** 只用只读命令；不启动杉径、不截断、
不改清单/段。留证后所有复核在 `cp -a` 副本上做。

```bash
python3 examples/inspect_volume.py --volume "$VOL" --json > "$EVID/inspect.json"
```

## 30 秒：先看有没有活进程

- 检查器 JSON 的 `owner.flock`：`held` → 有实例持有（看 `owner.holders[].pid/cmdline`）。
- 已知端口就 `curl -s http://127.0.0.1:<port>/cedar/v1/state`：200 且
  `writable=true` = 持有者健康。
- 第二实例（哪怕换 `--port`）对同卷必退：`exit=2`，
  `卷启动失败：[Errno 11] Resource temporarily unavailable`。
  **独占单位是卷目录的 `cedar.lock`，不是端口。**

## 四类判定与第一步（5 分钟内必须说出第一步）

| 检查器 classification | 一眼签名 | 判定 | 第一步 |
| --- | --- | --- | --- |
| `incomplete-tail-recoverable` | `trailing_bytes>0`（如 6），完整帧 `verified_frames=N`、末代次 N；尾 `CFW1…` 凑不齐帧 | **A 尾不全 → 可接单** | 固化清单哈希+副本 → 原卷启动；核对 `restart.discarded_bytes`=尾字节数、`replayed`=N → 核回执 → 跑接续回路 |
| `wal-complete-bad-frame` | 完整帧 CRC/头错：`invalid journal checksum at revision K` / `invalid journal header at byte …`；拒启后 WAL 哈希不变 | **B1 完整坏帧 → 拒启封存** | **停止一切重启/截断**；原卷+所有副本各存检查 JSON 与签名（偏移/代次/哈希）；隔离副本复现拒启留日志；从最后完好链恢复 |
| `flushed-boundary-damage` | `layer could not be verified: layer-<hex>.run`（段截断/摘要/顺序错） | **B2 边界损坏 → 拒启封存** | 停启动；封存损坏段+清单+拒启日志；不改清单引用；用边界一致的完好副本恢复 |
| `flushed-boundary-gap` / `manifest-damaged` | `journal ended before installed boundary` / `manifest could not be verified` | **B2 边界缺口/清单坏 → 拒启封存** | 同上封存转调查；核对是否拿错副本；换完好副本 |
| `live-owner-held` | `flock=held` + PID；持有者 state 200 | **C 有人持有 → 不启第二实例** | 线上交接：记现行 `revision`；要换班先 `kill -TERM <pid>` 等锁释放，再同卷（可换端口）启动；卡死才 KILL 并重判 A/B |
| `clean` | 帧/清单/段全过、锁空闲 | 可启动/可接管 | 记 state 基线 → 启动 → 跑下面的接续回路 |

> 多个副本结论要比对：同一偏移+代次+错误+WAL 哈希 = 同源损坏，全部封存；
> 有 `clean`/仅 A 的副本 = 候选恢复源（先隔离启动验证）。

## 接续成功回路（四步，缺一不可，证据存档）

1. `GET state` 现取 `revision=N`（不抄旧条）。
2. `POST publish` 用 `"base": N` + **新 request 标识** + 至少一条变更 → 期望
   `201 revision=N+1`（`200 repeated:true` 是旧回执，不算新接续）。
3. `GET probe?address=<新前缀内地址>` → 新出口、`published=N+1`；再点一个锚点
   地址确认旧语义。
4. SIGTERM 停服 → 同卷再启动 → `state.revision=N+1`、
   `restart.discarded_bytes=0`；`GET receipt?request=<新标识>` digest 一致；
   点查出口不变。

## 凭证分开清点

- **读票 ticket / 作业号**：进程内存，重启或释放即废 → 旧票探查
  `404 {"code":"ticket"}`；需要视图就对当前实例重新 `POST pin`。
- **发布回执 receipt**：写在 WAL，跨重启有效 → `GET receipt?request=…` 核
  `revision/digest/count`；查无是 `404 receipt`，同 id 异内容是 `409
  request-reused`。
- **证据过期**：活卷 `state.revision` 超过证据代次即过期；旧 base 发布得
  `409 stale`（body 带现行 revision）→ 重新观察再发，**不要用旧副本覆盖原卷**。

## 留证清单（写进交班记录）

- [ ] 检查器 JSON（classification、耗时、`zero_volume_writes=true`）
- [ ] 判定前后卷清单哈希一致（或演练包 `triage/*.inventory-*.json`）
- [ ] 持有者 PID/端口/cmdline 或“无实例”
- [ ] 拒启 stderr 原文与退出码（B/C 类）
- [ ] 回执核对结果；旧票 404 记录
- [ ] 接续四步的请求/响应；新证据目录路径；封存物与保管人

完整说明：[`handoff-runbook.md`](./handoff-runbook.md)；
复核样例：`python3 examples/handoff_drill.py`；
已留证据：`evidence/handoff-runs/LATEST.json`。
