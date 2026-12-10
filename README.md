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
| `GET state` | 卷代次、活动项、段、日志字节与本次启动事实（含 `schedules` 排期计数） |
| `POST publish` | `base`、`request`、`changes`。示例见 `examples/cedar-release.json` |
| `GET receipt` | 查询参数 `request`，返回已确认发布 |
| `GET probe` | `address`，可带 `ticket`，返回命中或空值 |
| `POST pin` / `POST unpin` | 空对象创建读票，传 `ticket` 释放 |
| `POST compare` | `left`、`right` 为读票或 `null`，`addresses` 为待比较地址 |
| `GET table` | 可带 `ticket`，返回指定视图的转发表和摘要 |
| `POST verify-table` | 原样提交交付表，返回字节语义和摘要核验结果 |
| `POST maintain` / `GET job` | `action` 为 `checkpoint` 或 `compact`，返回 `job` 并按该标识查询结果 |
| `POST schedule` | 定时发布：在发布契约三件套之外加 `run_at`（epoch 毫秒/秒或 ISO 8601）。同 `request` 同内容重投返回原排期；`POST schedules` 为同义入口 |
| `GET schedule` | 带 `id`（或 `schedule_id`/`sid`/`request`）查单条；不带标识返回 `{"schedules":[…],"count":n,"summary":{…}}`。`GET schedules` 同义 |
| `POST schedule-cancel` | `{"id": "sch-…"}`（也接受 `schedule_id`/`sid`/`request`），耐久取消；`POST cancel-schedule` 同义 |

定时排期状态为 `waiting`（待执行）、`executed`（已按原请求标识签发并产生代次）、`conflict`（执行时基准已变或请求标识被占用，整批保留）、`cancelled`（取消已耐久确认）。到期由后台线程按 `(run_at, created_at, id)` 排序串行仲裁；取消与到期在同一把锁上线性化，列表与详情会注明获胜动作及其产生的代次（`conflict.winner_*`）。排期保存在卷目录 `cedar.schedules`（校验和快照、原子替换并 fsync），创建与取消先落盘再响应；执行仍走 `POST publish` 的同一提交路径和同一 `request` 回执，因此窗口前停机、过时再启动、提交后未见结果即停机，都能对账到唯一终态和至多一张回执。

## 构建与演练

```bash
python3 -m compileall -q cedarfib
python3 examples/walkthrough.py all
python3 examples/schedule_walkthrough.py all
python3 -m unittest discover -s tests -v
```

演练自动为每条工作流使用临时卷，包含进程强杀、截断尾部和再次重启。`schedule_walkthrough.py all` 额外覆盖定时发布的到期签发、基准冲突与胜者溯源、取消跨重启耐久、窗口前后停机恢复、创建请求已提交但响应未读即停机、20 条排期 2 秒回执、20 条同基准仲裁和取消/到期重叠；`tests/` 下的标准库 unittest 覆盖进程内接口、HTTP 别名与并发仲裁。发布规则和本地卷的边界见 `PROJECT_SPEC.md`。
