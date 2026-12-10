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
| `POST compare` | `left`、`right` 为读票或 `null`，`addresses` 为待比较地址；可带 `disabled` 做同一次停用演练 |
| `POST drill` | `addresses`（1 至 64 个）与 `disabled`（最多 8 个出口），可带 `ticket`，返回平时命中、本次备选与被跳过的有效命中 |
| `GET table` | 可带 `ticket`，返回指定视图的转发表和摘要 |
| `POST verify-table` | 原样提交交付表，返回字节语义和摘要核验结果 |
| `POST maintain` / `GET job` | `action` 为 `checkpoint` 或 `compact`，返回 `job` 并按该标识查询结果 |

## 出口停用演练

`POST drill` 在不发布、不撤告、不产生回执、不改变转发表的前提下，对一批地址模拟「某些出口本次不可用」。每个地址返回：

- `normal`：该视图下平时的最长前缀命中（不含本次停用判断）。
- `match`：跳过停用出口后本次会采用的备选命中，没有可用命中时为 `null`。
- `skipped`：本来有效、但因出口在 `disabled` 中而被跳过的命中，按前缀由具体到宽泛排列。
- `outcome`：`normal`（首选未受影响）、`fallback`（改用更短前缀的备选）、`exhausted`（本有路由但命中出口全部停用）或 `uncovered`（该地址族原本就无覆盖）。

停用判断只按出口名作用于各自地址族，IPv4 与 IPv6 互不串查；IPv6 `/128`、`::/0` 默认路由与 IPv4 `/0` 各自独立。固定读票上的演练按该票代次解释，重复演练不会随现行卷漂移。`POST compare` 带上同一个 `disabled` 时，左右两个视图都按各自代次做这次演练并并排呈现。64 个地址、8 个停用出口的在线演练在 1 秒内返回。

## 构建与演练

```bash
python3 -m compileall -q cedarfib
python3 examples/walkthrough.py all
```

演练自动为每条工作流使用临时卷，包含进程强杀、截断尾部和再次重启。`drill` 工作流用 `/25` 与 `/26` 都指向 `flint`、`/24` 指向 `amber` 的双栈卷，核对停用 `flint` 后穿过两层更具体命中回退、撤告 `/24` 后区分「原本无路」与「有路但都停用」、IPv6 `/128` 与默认路由、固定票不漂移，以及 64 个地址、8 个停用出口在 1 秒内返回。项目的独立测试套件延后建立。发布规则和本地卷的边界见 `PROJECT_SPEC.md`。
