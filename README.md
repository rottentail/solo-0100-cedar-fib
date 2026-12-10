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
| `POST publish` | `base`、`request`、`changes`。示例见 `examples/cedar-release.json` |
| `GET receipt` | 查询参数 `request`，返回已确认发布 |
| `GET probe` | `address`，可带 `ticket`，返回命中或空值 |
| `POST pin` / `POST unpin` | 空对象创建读票，传 `ticket` 释放 |
| `POST compare` | `left`、`right` 为读票或 `null`，`addresses` 为待比较地址 |
| `GET table` | 可带 `ticket`，返回指定视图的转发表和摘要 |
| `POST verify-table` | 原样提交交付表，返回字节语义和摘要核验结果 |
| `POST maintain` / `GET job` | `action` 为 `checkpoint` 或 `compact`，返回 `job` 并按该标识查询结果 |

## 构建与演练

```bash
python3 -m compileall -q cedarfib
python3 examples/walkthrough.py all
```

演练自动为每条工作流使用临时卷，包含进程强杀、截断尾部和再次重启。项目的独立测试套件延后建立。发布规则和本地卷的边界见 `PROJECT_SPEC.md`。

## 读侧可见性的唯一入口

点查（`GET probe`）、两代对照（`POST compare`）和整卷交付（`GET table`）解释的是同一组事实：同前缀在多个有序段与活动层之间的覆盖先后、撤告墓碑的遮蔽、以及每条规则的发布代次。这些规则只在 `cedarfib/visibility.py` 维护一处：

| 想改的规则 | 改动位置 |
| --- | --- |
| 同前缀覆盖先后、撤告墓碑如何遮蔽 | `visibility.resolve_version` 与 `visibility.is_visible` |
| 整卷可见条目的族序、前缀序、发布代次 | `visibility.ReadView.rules`（`VisibleRule`） |
| 最长前缀命中与撤告后的祖先回退 | `visibility.ReadView.match` |

`cedarfib/forward.py` 只负责把 `ReadView.match` 的结果组装成既有 HTTP 表示，`cedarfib/exchange.py` 只遍历 `ReadView.rules`，`cedarfib/comparison.py` 复用 `forward.match`，压实（`cedarfib/maintenance.py`）复用 `is_visible` 决定墓碑不落新段。改一次可见性规则，四个入口同时生效；HTTP 字段、交付包格式和段文件格式均不变。

### 可复跑的兼容证据

```bash
examples/read_compat_driver.sh          # 全部三项
examples/read_compat_driver.sh http     # 仅 HTTP 表示与既有卷重启复用
examples/read_compat_driver.sh bench 3  # 重构前后各 3 轮性能对照
```

- `examples/read_compat_scenario.py`：进程内把旧发布、同前缀多次覆盖和撤告分别留在多个有序段与活动记录，断言点查祖先继承、对照的 `coverage`/`outlet` 区分、交付只含真实规则与正确代次，以及同一张旧票在刷段、压实和并发发布前后命中与交付摘要字节级不变。
- `read_compat_driver.sh http`：经真实 HTTP 抓取整段响应，强杀进程后以同一卷目录重启，逐条复核命中、对照、交付摘要、核验和回执，并把结果写入 `.cedar-read-evidence/http-compat.json`。
- `read_compat_driver.sh bench`：在 16388 条可见规则、5 个有序段、两张固定票和 4 个并行读者下，用基线提交的 git worktree 跑同一个 `examples/read_benchmark.py`，比较整表与点查稳定批次的 p95；阈值为基线的 1.25 倍，结果写入 `.cedar-read-evidence/benchmark-summary.json`。基准提交可用 `BASELINE_REF=<ref>` 覆盖。
