# 杉径接班复核证据

本目录存放**接班/事故处理说明的隔离复核证据**。所有证据由仓库内的标准库脚本
真实驱动杉径服务生成，不是手工编写的结论截图。值班员（接班人）可以按本文件
独立重算、重跑，不需要信任生成脚本的自述。

- 值班说明：[`../docs/handoff-runbook.md`](../docs/handoff-runbook.md)
- 五分钟识别卡：[`../docs/handoff-triage-card.md`](../docs/handoff-triage-card.md)
- 复核演练脚本：[`../examples/handoff_drill.py`](../examples/handoff_drill.py)
- 只读分诊检查器：[`../examples/inspect_volume.py`](../examples/inspect_volume.py)
- 最新一次运行指针：[`handoff-runs/LATEST.json`](./handoff-runs/LATEST.json)

## 首批留档运行

`handoff-runs/20261210-111657/`（2026-12-10T11:17:00Z，Python 3.11.2，
基线提交 `7ce9b12`）：**84/84 项检查通过，退出码 0**；证据包 123 个文件，
`sha256sum -c evidence-manifest.sha256` 全部 OK。

每次运行目录结构：

```
<hidden-run-id>/
  summary.json                 # 全部检查的 expected/actual 与通过状态（机器可读）
  RUN-RECORD.md                # 人读摘要与独立检查步骤（脚本生成）
  transcript.log               # 带 UTC 毫秒时间戳的操作流水
  http-transcript.jsonl        # 每个 HTTP 请求体/响应/耗时
  evidence-manifest.sha256     # 包内全部文件 SHA-256（sha256sum -c 校验）
  triage/                      # 每个现场原卷的只读检查 JSON + 判定前后清单哈希
  checks/                      # 关键 HTTP 证据（回执、state、409、点查、签名比对）
  logs/                        # 服务启动/停止日志与拒启进程的 stdout/stderr/rc
  scenes/                      # 真实隔离卷（含 WAL/清单/段/锁文件，体积很小）
    tail/                      # 现场 A：不完整尾 + 恢复副本 + 接续闭环
    walbad/                    # 现场 B1：坏原卷、两个副本、拒启副本、完好链副本
    boundary/                  # 现场 B2：截断段、边界缺口、拒启副本、完好副本
    owner/                     # 现场 C：被持有原卷（演练末已优雅停止，判 clean）
```

> 证据 JSON 中的绝对路径与 PID 是录制环境（`/workspace` 容器）的历史事实；
> 在你自己的机器上复跑会得到新的运行目录与新的 UUID 段名/请求后缀，错误签名、
> 检查结论和检查数量保持一致。

## 需求覆盖与证据定位

| 任务要求 | 对应场景与检查 id（`summary.json`） | 关键证据文件 |
| --- | --- | --- |
| 尾部清理后原回执仍在 | `tail.recovery-trim`、`tail.receipt-rev1-survives`、`tail.receipt-rev2-survives` | `checks/tail-recovery-state.json`（discarded=6/replayed=2/rev=2）、`checks/tail-receipts-after-recovery.json` |
| 一次新发布 + 点查 + 再次启动证明接续 | `tail.continue-publish`、`tail.continue-point-query`、`tail.second-restart-revision`、`tail.second-restart-receipt-and-probe` | `checks/tail-continue-probe.json`、`checks/tail-second-restart-state.json` |
| 已刷边界不完整 → 拒启 | `boundary.triage-segment-class`、`boundary.boundary-segment-start.rc`、其 stderr 含 `layer could not be verified: layer-….run`、`...files-untouched` | `logs/boundary-segment-start.reject.stderr.log`、`logs/boundary-segment-start.reject.json`、`checks/boundary-segment-damage.json` |
| 完整帧坏码 → 拒启（含不同副本） | `walbad.triage-bad-original-class`、`walbad.triage-copy-1/2-class`、`walbad.copies-agree`、`walbad.walbad-start.rc`、`...files-untouched` | `checks/walbad-copy-signatures.json`（三副本同偏移 475/rev3/同 WAL 哈希）、`logs/walbad-start.reject.stderr.log` |
| 边界代次缺口 → 拒启 | `boundary.triage-gap-class`、`boundary.boundary-gap-start.rc` | `logs/boundary-gap-start.reject.stderr.log`（`journal ended before installed boundary`） |
| 端口可换但卷独占不消失 | `owner.owner-second-port0.rc`、`owner.owner-second-port-fixed.rc`（两个不同端口均 rc=2 `Resource temporarily unavailable`）、`owner.lock-holder-identified`、`owner.holder-unaffected` | `logs/owner-second-port0.reject.stderr.log`、`logs/owner-second-port-fixed.reject.*`、`triage/owner-live.inspect.json`（holders PID/cmdline） |
| 判定前原卷写入次数为 0 | 每个 `triage-*-zero-write` 检查；`summary.json` 各 `triage[].zero_original_writes=true` | `triage/*inventory-before.json` 与 `*inventory-after.json` 逐字段相同；`*.inspect.json` 的 `read_only_audit` |
| 已失效读票 vs 仍有效回执 | `tail.old-ticket-dead`、`tail.new-ticket-dead-after-second-restart`；`owner.owner-old-ticket-dead`；`tail.receipt-*`、`owner.restart-receipt-*` | `checks/tail-old-ticket-after-restart.json`（404 ticket）、`checks/tail-receipts-after-recovery.json`、`checks/owner-handover-restart-state.json` |
| 原服务仍在发布、证据随卷过期的处置 | `owner.live-advances`、`owner.stale-evidence-rejected`（base=1→409 stale revision=2）、`owner.fresh-base-continues`（base=2→rev3）、`owner.same-volume-new-port` | `checks/owner-handover-evidence-rev1.json`（过期证据包）、`checks/owner-stale-base-409.json`、`checks/owner-after-handover.json` |
| 可继续的完好链 / 该封存的坏卷 | `walbad.good-chain-continues`、`boundary.boundary-good-continues`；坏卷保留在 `scenes/walbad/bad-original`、`scenes/boundary/original` | `checks/walbad-good-chain.json`、`checks/boundary-good-chain.json` |

## 接手人独立检查（约 3 分钟）

```bash
# A. 校验留档证据包字节完整性（输出应全部 OK）
cd evidence/handoff-runs/20261210-111657
sha256sum -c evidence-manifest.sha256 | grep -v ': OK'   # 无输出即完整
cd /workspace

# B. 不看脚本断言，亲自对封存现场卷跑只读检查器
python3 examples/inspect_volume.py --volume \
  evidence/handoff-runs/20261210-111657/scenes/tail/original --json | grep -E '"classification"|"trailing_bytes"'
python3 examples/inspect_volume.py --volume \
  evidence/handoff-runs/20261210-111657/scenes/walbad/bad-original --json | grep classification
python3 examples/inspect_volume.py --volume \
  evidence/handoff-runs/20261210-111657/scenes/boundary/original --json | grep classification

# C. 全新隔离复跑（写到 /tmp，不污染仓库；应 84/84 通过、退出码 0）
python3 examples/handoff_drill.py --out /tmp/cedar-handoff-recheck
(cd /tmp/cedar-handoff-recheck && sha256sum -c evidence-manifest.sha256 | grep -v ': OK')
```

## 重新生成证据

```bash
python3 examples/handoff_drill.py            # 新包落在 evidence/handoff-runs/<时间戳>/ 并更新 LATEST.json
```

脚本对每个场景都在 `scenes/` 下自建一次性卷；对“现场原卷”的判定阶段强制
零写入闸门（前后清单哈希 + 检查器审计钩子），所有启动/修复只发生在隔离副本。
脚本退出码非 0 即存在未通过检查，`summary.json` 中可定位失败项。

## 与既有演练的关系

`examples/walkthrough.py` 的 `recovery` 工作流覆盖截尾与二启一致，`volume`
工作流覆盖第二所有者退出码 2；`handoff_drill.py` 是面向接班场景的超集编排
（增加完整坏帧、两类边界损坏、多副本签名、零写入审计、读票/回执分离和过期
证据处置），两者共用同一套产品代码与 HTTP 契约，互不修改产品行为。
