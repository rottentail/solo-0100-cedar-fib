# 杉径接班隔离复核记录（自动生成）

- 运行编号：`20261210-111657`
- 开始(UTC)：2026-12-10T11:16:57Z　结束(UTC)：2026-12-10T11:17:00Z
- 命令：`python3 examples/handoff_drill.py --out /workspace/evidence/handoff-runs/20261210-111657`
- Python：3.11.2　平台：Linux-7.2.12-orbstack-00394-gbecdd6130068-aarch64-with-glibc2.36
- 检查合计：84 项，通过 84 项，失败 0 项
- 只读分诊最长耗时：0.057 s（值班预算 300 s/类）
- 总体结论：**全部通过**

## 场景与判定

| 场景 | 只读判定 | 关键结论 | 检查通过 |
| --- | --- | --- | --- |
| 现场一：进程结束留下不完整日志尾 | original=incomplete-tail-recoverable(零写入,0.037s) | 尾 6 字节被隔离副本清理且 discarded=6；seed/drop 回执跨恢复保留；新发布 rev3+点查+二启一致；旧票 404。 | 17/17 |
| 现场二A：不同副本里的完整坏帧（坏校验码） | bad-original=wal-complete-bad-frame(零写入,0.034s); copy-1=wal-complete-bad-frame(零写入,0.041s); copy-2=wal-complete-bad-frame(零写入,0.04s) | 原卷与两副本同签名坏帧（rev3 checksum）；拒启 rc=2 且文件不变；完好链副本 rev2 正常。 | 15/15 |
| 现场二B：已刷边界不完整或边界代次缺口 | segment=flushed-boundary-damage(零写入,0.034s); gap=flushed-boundary-gap(零写入,0.057s) | 截断段→layer 校验拒启；边界缺口→journal ended before installed boundary 拒启；完好副本 rev2 正常。 | 21/21 |
| 现场三：另一进程仍持有原卷（端口可换、独占不消失） | live=live-owner-held(零写入,0.041s); after-stop=clean(零写入,0.041s) | 同卷换端口第二进程 rc=2（Errno 11）；持有者持续发布至 rev3；过期 base 得 409 stale；新鲜 base 接续并优雅换端口重启成功；旧票失效、回执保留。 | 31/31 |

## 接手人独立检查步骤

1. 校验证据包完整性：`cd /workspace/evidence/handoff-runs/20261210-111657 && sha256sum -c evidence-manifest.sha256`
2. 对封存的现场原卷重做只读分诊，例如：
   `python3 examples/inspect_volume.py --volume scenes/tail/original --json`
   `python3 examples/inspect_volume.py --volume scenes/walbad/bad-original --json`
   `python3 examples/inspect_volume.py --volume scenes/boundary/original --json`
   `python3 examples/inspect_volume.py --volume scenes/owner/original --json`
3. 换新目录完整复跑：`python3 examples/handoff_drill.py --out /tmp/cedar-recheck`
4. 阅读 `summary.json` 中每项检查的 expected/actual 与 `logs/*.reject.stderr.log`。

操作依据见 `docs/handoff-runbook.md`；证据目录索引见 `evidence/README.md`。
