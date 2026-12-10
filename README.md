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
5. 在「影响范围对照」选择两张读票，填入前缀（如 `::/0`）或「起 止」地址范围，生成只含变化地址的逐段影响视图。

## 影响范围对照

`POST impact` 面向故障回退交接，回答「这两代之间究竟哪个前缀在接流量」。请求体含 `left`、`right`（读票或 `null` 表示现行视图）和 1 至 8 段 `ranges`，每段范围可写成前缀字符串（`198.51.100.128/25`、`::/0`）或 `{"start": ..., "end": ...}` 起止地址。

返回按范围逐段列出变化区间，每段给出起止地址、地址数、左右实际命中（前缀、出口、发布代次）和变化类型：

- `outlet` 出口改变（含无路变有路 `appeared` 之外的出口切换；无路侧以 `null` 表示）
- `coverage` 出口相同但命中前缀改变
- `withdrawn` 有路变无路，`appeared` 无路变有路

相邻且左右命中事实一致的区间自动连成一段；范围以外和没有变化的地址不会出现。同一对读票重复查询得到相同的代次和区间，刷段与压实只改变存储层、不改变报告。两代各 5000 条路由、相差 50 个前缀时，本机结果在数十毫秒内返回。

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
| `POST impact` | 同样指定两张读票，`ranges` 为前缀或起止地址，返回范围内逐段影响区间 |
| `GET table` | 可带 `ticket`，返回指定视图的转发表和摘要 |
| `POST verify-table` | 原样提交交付表，返回字节语义和摘要核验结果 |
| `POST maintain` / `GET job` | `action` 为 `checkpoint` 或 `compact`，返回 `job` 并按该标识查询结果 |

## 构建与演练

```bash
python3 -m compileall -q cedarfib
python3 examples/walkthrough.py all
```

演练自动为每条工作流使用临时卷，包含进程强杀、截断尾部和再次重启。项目的独立测试套件延后建立。发布规则和本地卷的边界见 `PROJECT_SPEC.md`。
