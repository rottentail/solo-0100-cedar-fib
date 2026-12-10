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

## 接班与事故处理

夜里常见的三种相似现场——进程留下不完整日志尾、不同副本里的完整坏帧/已刷边界损坏、
另一进程仍持有原卷——都有可照做的值班说明和隔离复核证据：

- 值班说明：[`docs/handoff-runbook.md`](docs/handoff-runbook.md)（5 分钟识别卡、零写入闸门、
  分类处置、接续验收回路、读票与回执分离、证据过期处置）
- 一页纸识别卡：[`docs/handoff-triage-card.md`](docs/handoff-triage-card.md)
- 只读卷检查器：`python3 examples/inspect_volume.py --volume .cedar-volume --json`
- 隔离复核演练（自动生成证据包）：`python3 examples/handoff_drill.py`
- 已留证据与独立检查方法：[`evidence/README.md`](evidence/README.md)（首批运行
  `evidence/handoff-runs/20261210-111657/`，84/84 检查通过）

要点：判定前对原卷只读、写入次数为 0；末尾不足一帧可由启动清理且原回执保留；
完整坏帧或清单/段边界错误一律拒启封存，不得当半帧截断；卷独占绑定
`cedar.lock` 而非端口，换端口不能启动第二实例；接续成功必须完成“新发布 +
点查 + 再次启动”，并区分随重启失效的读票与跨重启保留的发布回执。

## 构建与演练

```bash
python3 -m compileall -q cedarfib
python3 examples/walkthrough.py all
python3 examples/handoff_drill.py
```

演练自动为每条工作流使用临时卷，包含进程强杀、截断尾部和再次重启。项目的独立测试套件延后建立。发布规则和本地卷的边界见 `PROJECT_SPEC.md`；接班分诊与事故处置见 `docs/handoff-runbook.md`。
