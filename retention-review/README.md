# 杉径日志保留决策 · 实验工作台（retention-review）

本目录是「日志保留技术决策」的**测量与证据包**。它只通过真实 HTTP 服务和
`cedarfib` 自带的格式/恢复模块读取或构造卷，**不修改 `cedarfib/` 应用代码与
`examples/`、`web/` 行为**；所有结论可由下列脚本从零复现。

## 目录

| 路径 | 作用 |
| --- | --- |
| `RETENTION_DECISION.md` | 技术决策记录（中文，主交付物）：现状、政策对比、故障矩阵、500 ms 目标、建议与推翻条件、在线复核 runbook |
| `RETENTION_EVIDENCE.md` | 由 `run_all.py` 从 `evidence/*.json` 自动渲染的实测表 |
| `lab/cedarlab.py` | 公共库：HTTP 工作台、计时/统计、冷页驱逐、帧遍历、环境信息 |
| `lab/builder.py` | 构建短卷（≈49 KiB/71 帧）与长卷（≈2.44 MiB/3601 帧）：同一组 14 个覆盖前缀、终态路由与 14 样点命中完全一致 |
| `lab/measure_startup.py` | 每卷 9 次冷-ish 重启 + 4 个全新副本首发布：就绪时间、应用初始化耗时、分层历史回执可达、重试/冲突/探查 |
| `lab/sweep_recovery.py` | 48 KiB–30 MiB 规模扫描：政策 A 真实 `Volume` 恢复 vs 政策 B 参考模型恢复，定位 500 ms 拐点 |
| `lab/policy_lab.py` | 政策 B（边界锚定 WAL + 校验回执索引）参考模型与物化/恢复；仅用于决策验证，不是应用代码 |
| `lab/fault_matrix.py` | 15 项故障/政策矩阵：历史回执、同标识异内容、完整坏帧（早/边界/后缀/回执索引）、半帧尾、刷段 SIGKILL 竞态与确定性崩溃窗口 |
| `lab/policy_c_window.py` | 政策 C（纯窗口保留、无回执索引）对照：窗口外旧回执不可达、跨边界冲突保护丢失 |
| `lab/verify_digest_identity.py` | 验证回执 digest 恒等于规范帧体 SHA-256（两对比卷+场景+见证卷共 11,107 帧 0 不一致） |
| `lab/witness.py` | 在线发布 + 固定票读并发见证（含维护并发、优雅重启对账、加载中 SIGKILL 对账、P2 模型复核） |
| `lab/run_all.py` | 一键顺序执行全部阶段 + `compileall` + `examples/walkthrough.py all`，生成证据与报告 |
| `evidence/*.json` | 各阶段机器可读实测结果 |
| `evidence/raw/` | 各阶段原始日志与服务器日志 |

## 一键复现

```bash
# 仓库根目录 /workspace
python3 retention-review/lab/run_all.py
```

- 需要 Python 3.11+，仅标准库 + 仓库自身 `cedarfib` 包。
- 实验卷默认写在 `/tmp/cedar-retention-lab`（容器本地文件系统；可用
  `CEDAR_LAB_ROOT=/path/to/lab` 覆盖），不进入 git 工作树。
- 全量运行约 5–10 分钟；各脚本也可单独运行（先跑 `builder.py`）。
- 快速冒烟（约 30 秒，数据量小，仅用于验证管线）：

```bash
WITNESS_ROUNDS=60 WITNESS_PHASE1_S=4 WITNESS_PHASE2_S=4 WITNESS_CRASH_AT_S=1.5 \
  python3 retention-review/lab/witness.py
```

## 测量口径

- **可接单时间**有三个时钟：进程 `Popen` → 读到杉径就绪横幅（含解释器/导入/
  卷恢复/绑定端口）；`GET state` 内应用自报的 `restart.elapsed_ms`（`Volume`
  构造全程）；全新副本上 `Popen` → 首个发布返回 201。
- 每次重启前用 `posix_fadvise(DONTNEED)` 尽力驱逐卷文件干净页缓存（无需 root），
  并报告驱逐文件数；统计给 median/min/max/p95。
- 两个对比卷均由真实子进程服务（`python3 -m cedarfib --port 0`）通过 HTTP
  构建；长卷的每一字节 WAL 都来自对同一覆盖集的真实发布，含多次刷段/压实。
- 政策 B 的数字来自 `policy_lab.recover_b` 参考模型（复用 `cedarfib` 的清单
  校验与 CRC 规则），并在每个规模点证明其回执映射与政策 A 真实恢复**逐字段相等**；
- 应用行为保持的证据：`run_all.py` 末尾运行 `python3 -m compileall -q cedarfib`
  与 `python3 examples/walkthrough.py all`（12 个工作流，含强杀/截尾/重启/
  卷独占），日志在 `evidence/raw/run-walkthrough-all.log`。
