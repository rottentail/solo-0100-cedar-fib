# 杉径 · Cedar FIB

杉径是双栈转发表发布和验证服务。一次发布可同时新增、替换和撤告前缀。浏览器可固定一代、核对目的地址命中的出口、对照两代或下载指定代次的完整转发表。后台刷段和压实使用真实磁盘文件。

## 启动工作台

需要 macOS 或 Linux、Python 3.11 及以上版本和现代浏览器。Python 服务仅使用标准库。

```bash
python3 -m cedarfib --volume .cedar-volume --port 8741
```

在浏览器打开 `http://127.0.0.1:8741`。首次用空目录启动。切勿让其他程序改写打开中的卷文件。

1. 点击「载入样例」「确认发布」，再探查 `198.51.100.129`，命中 `/25` 的 `flint`。
2. 点击「固定现行代次」。发布 `198.51.100.128/25 撤告`。用原读票和现行视图对照，后者回退到 `/24` 的 `amber`。
3. 点击「刷出有序段」。再发布一次变更、刷段、压实，旧读票仍能选择原出口。
4. 下载固定视图的交付表，再用页面上的文件选择器核验。

## HTTP 入口

均在 `/cedar/v1/` 下。写入 JSON 请求用 `Content-Type: application/json`。错误响应包含 `code` 和 `message`。

| 方法与路径 | 参数与结果 |
| --- | --- |
| `GET state` | 卷代次、活动项、段、日志字节与本次启动事实 |
| `POST publish` | `base`、`request`、`changes`，可选本批 `protected` 保护地址。示例见 `examples/cedar-release.json` |
| `GET receipt` | 查询参数 `request`，返回已确认发布 |
| `GET probe` | `address`，可带 `ticket`，返回命中或空值 |
| `POST pin` / `POST unpin` | 空对象创建读票，传 `ticket` 释放 |
| `POST compare` | `left`、`right` 为读票或 `null`，`addresses` 为待比较地址 |
| `GET table` | 可带 `ticket`，返回指定视图的转发表和摘要 |
| `POST verify-table` | 原样提交交付表，返回字节语义和摘要核验结果 |
| `POST maintain` / `GET job` | `action` 为 `checkpoint` 或 `compact`，返回 `job` 并按该标识查询结果 |

## 批内保护地址（发布护址）

发布表单可以填「本批保护地址」（JSON 字段 `protected`，1 至 64 个 IPv4/IPv6 地址，可留空；`protected_addresses`、`guards`、`addresses` 等别名同样接受）。保护范围只对这一次发布生效：

1. 系统先按请求的同一 `base` 取基准视图（仍要求 `base` 等于现行代次）；
2. 在内存中把**整批** `changes` 全部叠加到基准上，得到拟发布视图——两个编辑叠起来的效果也会被计算；
3. 对每个保护地址分别取原命中与拟命中的最长前缀出口；
4. 只要任一地址的出口名发生变化、命中从有到无（失去原出口）或从无到有（无路变有路），整批拒签：HTTP `422`、`code` 为 `guard`，响应里 `probes` 给出逐地址的 `before`/`after`（与 `left`/`right` 同值）、`change`（`same`/`coverage`/`outlet`）和 `reason`（`outlet-change`/`egress-lost`/`route-gained`），`violations` 只列违例地址。
5. 撤掉较细前缀、由祖先继承**同名出口**时，命中前缀变化但出口不变（`coverage`），放行；完全相同为 `same`。

拒签发生在写日志和换代次之前，因此不留下新代次、日志帧或回执，现行视图与磁盘卷都不变。批准后沿用既有回执与重试体验：同一 `request` 且规范内容（含保护范围）相同的重试返回原回执（`repeated: true`）；同一请求标识带了不同保护范围（或不同变更/基准内容）返回 `409 request-reused`，并可回查原收据。

双栈验收（含同名祖先继承放行、叠批拦阻、三类分歧分类、范围冲突、256 编辑 + 64 护址 1 秒预算、同基准并发与刷段、重启后回执可查）：

```bash
python3 examples/guard_acceptance.py
python3 examples/walkthrough.py guard
python3 -m unittest discover -s tests -v
```

## 构建与演练

```bash
python3 -m compileall -q cedarfib
python3 examples/walkthrough.py all
python3 examples/guard_acceptance.py
python3 -m unittest discover -s tests -v
```

演练自动为每条工作流使用临时卷，包含进程强杀、截断尾部和再次重启。`walkthrough.py` 的 `guard` 工作流与 `examples/guard_acceptance.py` 专门验收批内保护地址的双栈行为。项目的独立测试套件逐步建立中，`tests/` 目前覆盖护址解析、分类与卷事务。发布规则和本地卷的边界见 `PROJECT_SPEC.md`。
