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

## 候选发布协作台（共同修订）

在控制台导航打开「候选发布台」（`http://127.0.0.1:8741/cedar-ui/candidate.html`），或从发布区的「共同修订候选发布」进入。候选是钉在某一卷代次上的协作修订：

- 新建候选时锚定卷现行代次；把链接带上 `?id=<候选标识>&role=ops|engineer` 发给两位值班同事，即可用两页浏览器从同一候选版本分别保存自己的部分（运营改 IPv4、变更工程师改 IPv6）。
- 每次「保存我的部分」生成候选修订号与保存回执；服务端按规范前缀合并各部分，不同前缀的保存全部保留，相同前缀、相同出口的重复提交合为一处。
- 同一前缀出现撤告与不同出口时，合并结果标记冲突并列出各方主张；签发者在「签发者取舍与确认」中逐项明确选择（或指定其他出口）后才能签发。
- 签发记录不可变地钉住所选候选版本与取舍；之后其他页面再保存的新修订只成为下一版，发布时只提交刚签发的那一版。签发与发布均带幂等标识，签发页误重送、服务重启后重试都返回同一条唯一发布回执。
- 卷被外部推进时，候选原样保留，页面给出复核差异与「复核并重新锚定」；重新锚定生成新候选版本，重新签发后才可发布。
- 候选事件日志、签发记录保存在卷目录的 `candidates/` 下，重启后自动重放核对；「下载候选 JSON / 导入候选 JSON」支持值班之间只传 JSON 交接。

候选接口均在 `/cedar/v1/` 下：`candidates`（GET 列表）、`candidate`（GET `id`）、`candidate-create`、`candidate-save`、`candidate-resolve`、`candidate-sign`、`candidate-publish`、`candidate-rebase`、`candidate-export`、`candidate-import`、`signing`（GET `id`）。

候选协作的两页验收、外部推进、重启/刷段/误重送与 10 会话 200 条变更时延演练：

```bash
python3 examples/candidate_walkthrough.py all
```

## 构建与演练

```bash
python3 -m compileall -q cedarfib
python3 examples/walkthrough.py all
python3 examples/candidate_walkthrough.py all
```

演练自动为每条工作流使用临时卷，包含进程强杀、截断尾部和再次重启。项目的独立测试套件延后建立。发布规则和本地卷的边界见 `PROJECT_SPEC.md`。
