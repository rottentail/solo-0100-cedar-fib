# 杉径日志保留决策 · 实测证据报告（自动生成）

- 生成时间：2026-12-10T06:46:14+0000；Python 3.11.2；Linux-7.2.12-orbstack-00394-gbecdd6130068-aarch64-with-glibc2.36
- 实验卷根目录：`/tmp/cedar-retention-lab`（文件系统 `overlayfs`）；仓库位于 `fuseblk` 的 virtiofs 挂载
- 代码基线：`7ce9b128a528`；工作树改动：`?? retention-review/`
- 恢复目标：长卷本机恢复（进程启动到可接单）≤ **500 ms**

## 1. 两个隔离对比卷（终态转发规则一致）

| 卷 | WAL 字节 | WAL 帧 | 最终代次 | 终态 through | 终态段数 | 终态路由数 |
| --- | --- | --- | --- | --- | --- | --- |
| 短卷 short | 50,321（49.1 KiB） | 71 | 71 | 71 | 1 | 14 |
| 长卷 long | 2,555,592（2.44 MiB） | 3601 | 3601 | 3601 | 1 | 14 |
| 比值 | 50.79× | — | — | — | — | — |

- 最终前缀→出口映射完全一致：`True`；14 个样点地址的最长前缀命中（前缀+出口）逐一一致：`True`。
- 长卷的历史全部由对同一组 14 个规范前缀的**覆盖发布**构成（3600 轮、每轮同一覆盖集、新请求标识），并在过程中多次刷段/压实；不是追加无关文件。

## 2. 可接单时间与旧回执可达性（每卷 9 次冷-ish 重启 + 4 个全新副本首发布）

| 卷 | 进程启动→就绪横幅 ms（9 次） | 应用 Volume 初始化 ms（含全量重放） | 副本 spawn→首个 201 ms（4 次） | 回执/重试/对照/探查 | 500ms（就绪最大值） |
| --- | --- | --- | --- | --- | --- |
| 短卷 | 54.139（49.546–60.218，p95 60.218） | 8.774（8.263–8.988） | 57.248（56.49–62.17） | 全部通过 | 达标 |
| 长卷 | 432.506（424.747–628.606，p95 628.606） | 390.329（383.123–417.995） | 445.995（443.428–448.766） | 全部通过 | 越界 |

每次重启对 27/28 个分层抽样历史回执做真实 HTTP 比对（与离线 P1 恢复结果逐字段相等），并执行原载荷重试（200 repeated=true、原代次）、同标识异内容（409 request-reused）与 14 地址探查，9/9 轮全部 complete。详见 `evidence/startup-short.json`、`evidence/startup-long.json`、`evidence/accept-short.json`、`evidence/accept-long.json`。

## 3. 历史长度规模扫描与 500 ms 边界（同覆盖密度，真实帧/清单代码造夹具）

| 目标 WAL | 实际 MiB | 帧数 | P1 应用初始化中位 ms（7 次） | P1 子进程就绪中位 ms（2 次） | P2 参考恢复中位 ms（7 次） | P2/P1 回执映射 | P2 回执索引 B |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 48 KiB | 0.046 | 69 | 7.292（max 7.613） | 51.327 | 0.308 | 一致 | 10,203 |
| 1024 KiB | 1.003 | 1487 | 159.507（max 191.423） | 211.114 | 6.077 | 一致 | 224,917 |
| 2048 KiB | 2.007 | 2974 | 320.393（max 345.238） | 368.507 | 11.774 | 一致 | 450,941 |
| 3072 KiB | 3.012 | 4462 | 476.177（max 494.754） | 534.685 | 18.828 | 一致 | 677,117 |
| 4096 KiB | 4.016 | 5949 | 643.767（max 645.748） | 691.654 | 23.504 | 一致 | 903,141 |
| 8192 KiB | 8.034 | 11898 | 1283.72（max 1455.141） | 1340.465 | 47.118 | 一致 | 1,809,288 |
| 16384 KiB | 16.08 | 23763 | 2708.568（max 3101.765） | 3119.283 | 96.751 | 一致 | 3,648,396 |
| 30720 KiB | 30.159 | 44557 | 4857.837（max 4947.053） | 4964.758 | 203.336 | 一致 | 6,850,672 |

**P1 中位恢复越过 500 ms 的插值点：WAL ≈ 3.15 MiB / ≈ 4673 帧（夹点 476.177 → 643.767 ms）。**
开销构成（长卷 profile）：CRC+分帧约 3 ms；主要成本是对每一帧重新 `parse_prefix`/规范化并重算 digest（50,428 次 `ip_network`），即**成本随历史帧数×变更条数线性增长，与页面显示的“重放 0 次”无关**——`restart.replayed` 只统计 manifest 边界之后的活动层增量。

## 4. 保留政策故障矩阵（15 项演练，全部通过）

| 编号 | 演练 | 政策 | 结果 |
| --- | --- | --- | --- |
| F01 | P1 冷重启后全部历史回执可达（含已刷边界与后缀） | A 全量WAL | PASS |
| F02 | P2 锚定回收+回执索引：历史/边界/后缀回执与 P1 完全一致 | B 锚定+回执索引 | PASS |
| F03 | 现状应用直接打开 P2 锚定 WAL 会拒启（政策 B 需应用改造，本任务不改应用） | A 应用 / B 布局 | PASS |
| F04 | 完整损坏帧·早期第1帧（rev1，已被段覆盖）：P1 严格拒启，不按半帧清理 | A 全量WAL | PASS |
| F05 | 完整损坏帧·刷段边界帧（rev31）：P1 严格拒启，不按半帧清理 | A 全量WAL | PASS |
| F06 | 完整损坏帧·刷段后后缀帧（rev62）：P1 严格拒启，不按半帧清理 | A 全量WAL | PASS |
| F07 | P2 回执索引完整坏帧：严格拒绝恢复（与 WAL 同等级校验） | B 锚定+回执索引 | PASS |
| F08 | P2 锚定 WAL 后缀完整坏帧：严格拒恢复 | B 锚定+回执索引 | PASS |
| F09 | 末尾不足一帧（6 字节坏头）：清理后完整回执与转发保留，可继续发布 | A 全量WAL | PASS |
| F10 | 刷段作业中 SIGKILL 竞态 8 次：任一崩溃点后重启均恢复代次/回执/命中并可发布 | A 全量WAL + 段协议 | PASS |
| F11a | 确定性崩溃点·段临时文件残留：不参与引用，重启正常接单（临时文件不自动回收，运维需知晓） | A 段原子写 | PASS |
| F11b | 确定性崩溃点·段已改名但清单未安装：重启按 WAL 重建活动层并清理未引用段 | A 清单+收集 | PASS |
| F11c | 确定性崩溃点·压实清单已安装、旧段未收集：下次启动收集 2 个旧段，票/回执/命中不变 | A 压实协议 | PASS |
| F12a | P2 崩溃点·回执索引已持久化而 WAL 尚未回收：旧全量链+索引合并恢复，结论不丢 | B 锚定+回执索引 | PASS |
| F12b | P2 旋转若留下半截后缀：参考模型只认完整帧并报告 10 字节尾；正式协议须用原子改名避免此态 | B 旋转协议约束 | PASS |

F10 的 8 次 SIGKILL 竞态自然命中崩溃状态：before-segment-or-clean, checkpoint-installed, segment-renamed-manifest-old；每次重启后代次、回执数、4 个前缀命中与新发布全部正确。

## 5. 在线发布 + 固定票读并发见证

| 承诺检查 | 结果 |
| --- | --- |
| phase1_all_receipts_audited_live | PASS |
| phase1_pin_views_frozen | PASS |
| phase1_live_hits_stable | PASS |
| phase1_collisions_rejected | PASS |
| phase1_retries_confirmed | PASS |
| restart_all_confirmations_reachable | PASS |
| old_tickets_invalid_after_restart | PASS |
| new_pins_work_after_restart | PASS |
| crash_reconciled_and_resumed | PASS |
| p2_model_matches_all_confirmations | PASS |

Phase1（18.0s）计数：{"publish_201": 4639, "publish_200_retry": 463, "collision_409": 272, "publish_error": 0, "probe_200": 6597, "probe_error": 0, "pin_probe_200": 19795, "pin_probe_error": 0, "pin_violation": 0}

- 固定票探查 19795 次、现行探查 6597 次，冻结视图违规 0、现行命中漂移 0。
- 在线对账：存活时回执 4639/4639；优雅重启后 4639/4639；旧读票重启后均 404 `ticket`，新票正常。
- Phase2 在加载中于 t=6.004s 对服务进程 SIGKILL（rc=-9）：1831 次发布尝试全部有耐久回执（durable=1831，未提交=0），重启后新发布 rev=7372 成功。
- 同一并发工作负载在 P2 参考模型上复核：模型回执 7372 条，见证确认 6470 条，缺失/不一致 0 条，ok=True。

## 6. 政策 C（纯窗口保留、无回执索引）对照

| 窗口 | 保留代次范围 | 关键旧回执可达 | 跨边界冲突保护 |
| --- | --- | --- | --- |
| 最近 10 帧 | 54–63 | early(rev1)=False / boundary(rev31)=False / covered61=True / suffix=True,True | False |
| 最近 30 帧 | 34–63 | early(rev1)=False / boundary(rev31)=False / covered61=True / suffix=True,True | False |

结论：窗口外的历史回执不可达，且跨回收边界的同标识异内容冲突失去回执层拦截。

## 7. 回执 digest 与帧体 SHA-256 恒等式

| 卷 | 校验帧数 | 不一致数 | 全部相等 |
| --- | --- | --- | --- |
| short | 71 | 0 | 是 |
| long | 3601 | 0 | 是 |
| scenario | 63 | 0 | 是 |
| witness | 7372 | 0 | 是 |

主张：Receipt.digest == sha256(canonical frame body) for every frame；所有卷成立=True。这说明现状恢复路径中重解析/重编码/重算 digest 对回执重建是冗余成本。

## 8. 应用行为保持验证

| 检查 | 结果 |
| --- | --- |
| `python3 -m compileall -q cedarfib` | rc=0 |
| `python3 examples/walkthrough.py all` | rc=0；工作流 12/12：publish, receipt, probe, pin, unpin, compare, handoff, verify, checkpoint, compact, recovery, volume |

## 9. 编排阶段记录：

| 阶段 | rc | 耗时 s | 日志 |
| --- | --- | --- | --- |
| build-pair | 0 | 8.6 | run-build-pair.log |
| startup | 0 | 11.8 | run-startup.log |
| sweep | 0 | 124.7 | run-sweep.log |
| fault-matrix | 0 | 5.3 | run-fault-matrix.log |
| witness | 0 | 35.6 | run-witness.log |
