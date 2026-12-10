# 杉径接班与事故处理 · 值班入口

> 本文件是值班台入口。完整操作依据见
> [`docs/handoff-runbook.md`](docs/handoff-runbook.md)，可打印的一页纸识别卡见
> [`docs/handoff-triage-card.md`](docs/handoff-triage-card.md)，隔离复核证据见
> [`evidence/README.md`](evidence/README.md)。

夜班三类相似现场的判定都已用隔离卷真实复核（`python3 examples/handoff_drill.py`，
留档运行 `evidence/handoff-runs/20261210-111657/`，84/84 检查通过）。

## 铁律

1. **判定前原卷写入次数必须为 0**：只跑只读检查/GET，不启动杉径、不截断、
   不改清单与段；证据固化后在 `cp -a` 的隔离副本或授权后的原卷上处置。
2. **一个卷只有一个接单进程**，独占锁是卷目录里的 `cedar.lock`（flock），
   与 HTTP 端口无关；换端口的第二实例仍 `exit 2`：
   `卷启动失败：[Errno 11] Resource temporarily unavailable`。
3. **末尾不足一帧可清理；完整坏帧/清单或段边界错误必须拒启封存**，
   不能把完整坏帧当半帧切掉。
4. **读票随进程重启失效（404 `ticket`）；发布回执跨重启保留**
   （`GET receipt`）。作业号同样不跨进程。

## 5 分钟判定与第一步

```bash
python3 examples/inspect_volume.py --volume "$VOL" --json   # 严格只读，输出 classification
```

| classification | 现场 | 第一步 |
| --- | --- | --- |
| `incomplete-tail-recoverable` | 不完整日志尾（如 6 字节 `CFW1…` 残尾），完整帧与回执链完好 | 存证+副本复核 → 原卷启动清理；核对 `restart.discarded_bytes`=尾字节数、原回执可查 → 跑接续回路 |
| `wal-complete-bad-frame` | 完整帧 CRC/头坏（`invalid journal checksum at revision K`）；拒启且文件不变 | 停止重启/截断；原卷与所有副本封存并比对签名（偏移/代次/哈希）；隔离复现拒启；从最后完好链恢复 |
| `flushed-boundary-damage` | 已刷段坏（`layer could not be verified: layer-….run`） | 封存损坏段+清单+拒启日志；不改清单；用边界一致的完好副本恢复 |
| `flushed-boundary-gap` / `manifest-damaged` | `journal ended before installed boundary` / `manifest could not be verified` | 封存转调查；核对副本来源；换完好副本 |
| `live-owner-held` | `cedar.lock` 被活进程持有（JSON 给出 PID/cmdline） | 不起第二实例；经持有者端口 `GET state` 线上交接；换班先 SIGTERM 等锁释放再同卷启动 |
| `clean` | 链完整、锁空闲 | 记基线后启动/接管，跑接续回路 |

每类状态的识别与第一步应在 5 分钟内完成；检查器本身耗时约 0.1 秒以内，
人工命令预算 300 秒/类。

## 接续成功回路（四步留证）

1. `GET /cedar/v1/state` 现取 `revision=N`（旧交班条可能已过期）。
2. `POST /cedar/v1/publish` 用 `"base": N` 和**新 request 标识**发一次发布
   → 期望 `201 revision=N+1`（`200 repeated:true` 是旧回执，不算新接续）。
3. `GET /cedar/v1/probe?address=<新前缀内地址>` 点查新出口与 `published=N+1`，
   再点一个锚点地址。
4. SIGTERM 停服 → 同卷再次启动 → `state.revision=N+1`、
   `discarded_bytes=0`；`GET receipt?request=<新标识>` digest 一致；点查不变。

## 原服务仍在发布、证据过期

旧证据（某代次的 state/快照/base）在活卷推进后即过期：用旧 `base` 发布会得
`409 {"code":"stale","revision":<现行>}` 且不追加帧。处置：重新 `GET state`
取新 base 再发；同 request 同内容重试仍回原回执（`repeated:true`）。
需要文件级证据时优先停服窗口后 `cp -a`，或把活卷副本标注为移动靶；
**不得用旧副本覆盖原卷**。

## 独立复核

```bash
python3 examples/handoff_drill.py --out /tmp/cedar-recheck   # 全新隔离复跑
cd evidence/handoff-runs/20261210-111657 && sha256sum -c evidence-manifest.sha256
```

完整流程、命令、错误签名对照表与接班记录模板见
[`docs/handoff-runbook.md`](docs/handoff-runbook.md)。
