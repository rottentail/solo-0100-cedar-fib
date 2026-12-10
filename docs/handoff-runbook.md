# 杉径（Cedar FIB）接班与事故处理值班说明

> 适用对象：杉径值班/接班人。本文的每条处置都已用**隔离卷真实复核**，
> 复核脚本 `examples/handoff_drill.py`、只读检查器 `examples/inspect_volume.py`
> 与首批证据包 `evidence/handoff-runs/20261210-111657/`（84/84 检查通过）。
> 配套一页纸识别卡：[`handoff-triage-card.md`](./handoff-triage-card.md)；
> 证据索引与独立复核方法：[`../evidence/README.md`](../evidence/README.md)。

本文覆盖夜班遇到的三种相似现场：

| 现场 | 物理事实 | 一句话结论 |
| --- | --- | --- |
| A 不完整日志尾 | 进程结束时 `cedar.wal` 末尾不足一帧 | **可清理、可接单**；清理后原回执仍在 |
| B 完整坏帧 / 已刷边界损坏 | 完整帧校验错，或清单引用的段/边界对不上 | **拒启、封存**；不能把坏完整帧当半帧切掉 |
| C 另一进程持有原卷 | `cedar.lock` 被活进程 `flock` 持有 | **不启第二实例**；换端口无用，先交接持有者 |

---

## 1. 接班前必须接受的五条机制事实

1. **一个卷目录只允许一个接单进程。** 独占的单位是卷目录里的 `cedar.lock`
   （POSIX `flock` 排他锁），**不是 HTTP 端口**。第二实例在绑定端口之前就会
   在取锁时退出，退出码 `2`，stderr 为
   `卷启动失败：[Errno 11] Resource temporarily unavailable`。
2. **恢复是严格链检查，不是“能读多少读多少”。**
   `cedar.wal` 一发布一帧（魔术 `CFW1` + 长度 + 代次 + CRC32），代次必须从 1
   连续；只有“末尾不足一帧”（帧头不全或声明的体没收全）可以在启动时截断清理；
   **完整帧的魔数/长度/代次/校验任一错误、清单指纹错误、段校验错误、日志完整链
   落后于已刷边界，一律 `DamagedVolume` 拒启（exit 2），且不会清理坏文件。**
3. **发布回执跨重启保留；固定读票不跨进程。** 回执由完整日志帧重放得到
   （`GET receipt`）；读票只存在于当前进程内存（最多 12 张），进程重启或
   `POST unpin` 后，用旧票探查得到 `404 {"code":"ticket"}`。维护作业号同理随
   进程重启失效。
4. **“完整记录刷盘后才对读者可见”，发布契约有基准代次栅栏。** 新发布必须带
   当前 `base=现行代次`；基准过期返回 `409 {"code":"stale","revision":<现行>}`，
   不追加帧。同一 `request` + 同一内容重试返回原回执（`repeated:true`），即使
   基准已推进；同 `request` 不同内容返回 `409 request-reused`。
5. **启动本身可能写原卷。** 正常启动恢复时可能截断不完整尾
   （`state.restart.discarded_bytes`），并清理清单未引用的 `layer-*.run`
   孤儿段。因此在**判定完成之前，禁止对原卷启动杉径、禁止手工截断/改清单/改段**；
   所有判定先用只读手段和隔离副本完成（见第 3 节硬闸门）。

---

## 2. 五分钟识别卡（每类状态都要能在 5 分钟内给出判定和第一步）

计时从拿到卷路径和现场口述开始。工具：`python3 examples/inspect_volume.py
--volume <卷目录> --json`（严格只读，约 0.04–1 秒出结果；人工留足命令与核对
时间，预算 300 秒/类）。

| 时间 | 动作 |
| --- | --- |
| 0:00–1:00 | 确认卷路径；`ps -ef \| grep cedarfib`（或直接用检查器的锁持有报告）；若已知端口，`curl -s http://127.0.0.1:<端口>/cedar/v1/state` |
| 1:00–3:00 | 跑只读检查器，保存 JSON；对卷目录做 `sha256sum` 清单（第 3 节） |
| 3:00–4:00 | 对照下表签名分类，必要时对副本再跑一次 |
| 4:00–5:00 | 说出**第一步**，在接班记录上写判定、证据目录、是否动原卷 |

### 2.1 判定签名对照表（与产品真实输出一一对应）

| 检查器 `classification` | 现场 | 关键签名 | 能否接单 | 第一步（必须先说出口） |
| --- | --- | --- | --- | --- |
| `incomplete-tail-recoverable` | **A 不完整尾** | `wal.verified_frames=N`、`last_revision=N`；`trailing_bytes>0`（如 6）；尾 hex 以 `CFW1` 开头但凑不齐 20 字节帧头/声明体 | **可**：证据固化后在原卷启动，产品清理尾并重放 | 先封存只读清单与副本 → 启动原卷 → 核对 `discarded_bytes` 与尾字节数相等、原回执可查 → 走第 5 节接续回路 |
| `wal-complete-bad-frame` | **B1 完整坏帧** | 检查器/启动 stderr：`invalid journal checksum at revision K` 或 `invalid journal header at byte <off>`；坏帧偏移、代次、CRC 记录在案；**拒启后 WAL 哈希不变** | **否，封存** | 立即停止一切重启与截断；原样封存该卷和全部副本（记录三份签名）；在隔离副本复现拒启留日志；转调查，从最后完好链副本恢复 |
| `flushed-boundary-damage` | **B2 已刷段损坏** | stderr：`卷启动失败：layer could not be verified: layer-<32hex>.run`；检查器 `segments[].ok=false` | **否，封存** | 停止启动；封存损坏段、清单与拒启日志；不要手工删清单引用或改摘要；用边界一致的完好副本恢复 |
| `flushed-boundary-gap` | **B2 边界代次缺口** | stderr：`journal ended before installed boundary`；检查器 `manifest.through > wal.last_revision` | **否，封存** | 核对是否拿错副本/ WAL 被截断；封存现场；换用清单边界与日志链一致的完好副本 |
| `manifest-damaged` | **B2 清单损坏** | stderr：`卷启动失败：manifest could not be verified`（或 `manifest missing from used volume`） | **否，封存** | 封存 `cedar.manifest` 及副本；用完好清单+段链恢复；禁止手改摘要行 |
| `live-owner-held` | **C 卷被持有** | 检查器 `owner.flock="held"` 且 `owners[].pid/cmdline` 指向在跑的 `python3 -m cedarfib`；第二实例 rc=2 `Resource temporarily unavailable`；持有者 `GET state` 200 | **持有者在服务则可接单（由持有者接）；不得起第二实例** | 不启动新进程；用持有者端口 `GET state` 记录现行代次并与在岗人交接；需要换班走第 7.3 节优雅重启 |
| `clean` | 链完整、无锁 | 帧/清单/段全部校验通过，`flock=free-acquired-and-released` | 可按流程启动或接管 | 记录 `state` 基线后启动/交接，执行第 5 节验收 |

> 检查器自身退出码：A/`clean`/`live-owner-held`/空目录为 `0`；四类拒启损坏为
> `3`。退出码只表示文件分诊结论，**不等于服务是否在跑**，锁状态看 JSON 的
> `owner` 字段。

### 2.2 “三种很像”的鉴别要点

- **A 与 B1 都表现为“日志最后有异常字节”**：区别在最后一帧是否**完整**。
  尾字节凑不齐帧头或声明体 → A（可清）；帧头 20 字节齐全、长度合法、代次连续、
  整帧在文件内，但 CRC/头校验失败 → B1（必须拒启封存）。**绝不能把 B1 的完整
  坏帧按半帧 `truncate` 掉**——那会销毁一条“已提交外观”的记录并破坏调查现场。
- **B1 与“读了不同副本”**：对每个副本分别跑检查器。若多个独立副本在**同一偏移、
  同一代次、同一错误、同一 WAL SHA-256** 上失败（复核样例中三份签名完全一致，
  偏移 475、rev 3、
  `278ccd39…fd6aac`），说明损坏在卷数据本身；若某副本 `clean`/仅 A 类，则该
  副本是候选恢复源，但仍要先在隔离副本启动验证。
- **C 与进程崩溃**：`cedar.lock` 文件永远留在目录里（空文件），**锁状态不看文件
  是否存在，只看 `flock` 是否被持有**。进程被 `SIGKILL`/崩溃后内核释放锁；活
  进程在则锁在。换 `--port`、换主机端口映射都不改变卷锁。

---

## 3. 判定前原卷写入次数必须为 0（硬闸门）

**规则：在第 2 节分类结论形成并完成证据固化之前，对“现场原卷”只允许只读访问
（读文件、`stat`、`sha256sum`、只读检查器、对持有者发 HTTP GET）。不得启动
杉径、不得 `truncate`/`rm`/`mv`/`chmod` 改卷内文件、不得用编辑器打开后保存。**
把原卷 `cp -a` 到证据区是“读原卷 + 写证据副本”，不计入原卷写入。

值班员手工留证（在卷的上级或证据目录执行，路径按实际替换 `$VOL`）：

```bash
VOL=/srv/cedar/vol-01          # 现场原卷目录（含 cedar.manifest 的那一层）
EVID=/var/cedar-handoff/$(date -u +%Y%m%dT%H%M%SZ)-vol-01
mkdir -p "$EVID"

# 1) 只读清单：每个文件的大小、mtime/ctime 纳秒与 SHA-256
python3 - "$VOL" "$EVID/inventory-before.json" <<'PY'
import hashlib, json, sys
from pathlib import Path
root = Path(sys.argv[1]); out = {}
for p in sorted(x for x in root.rglob("*") if x.is_file()):
    st = p.stat(); h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    out[p.relative_to(root).as_posix()] = {"sha256": h.hexdigest(), "size": st.st_size,
        "mtime_ns": st.st_mtime_ns, "ctime_ns": st.st_ctime_ns}
Path(sys.argv[2]).write_text(json.dumps(out, ensure_ascii=False, indent=2))
PY

# 2) 只读分诊（检查器内置审计钩子，报告 writable_open_events / mutation_events）
python3 examples/inspect_volume.py --volume "$VOL" --json > "$EVID/inspect-before.json"
# 3) 原样复制一份用于隔离复核（不向原卷写任何字节）
cp -a "$VOL" "$EVID/copy-for-recheck"
# 4) 判定后再做一次清单，与 before 逐字段比对必须完全一致
#    （复核演练由 handoff_drill.py 自动完成这一步并写入 summary.json）
```

零写入的判定标准（复核脚本对每个现场都强制执行并记录
`triage/<case>-<label>.inventory-before/after.json` 与
`*.inspect.json` 的 `read_only_audit.zero_volume_writes`）：

- 前后清单逐文件 `sha256/size/mtime_ns/ctime_ns` 完全相同；
- 检查器自审计没有任何可写打开、没有 `write/truncate/unlink/rename/chmod`
  等事件；
- 对 C 类，两次抢锁尝试（见 4.4）前后清单同样不变。

> 说明：运行检查器/服务时 Python 可能在**仓库的** `cedarfib/__pycache__` 写
> 字节码缓存，那不在卷目录内；零写入统计的范围始终是 `$VOL`。

---

## 4. 三类现场的标准处置

### 4.1 现场 A：不完整日志尾 —— 清理后原回执仍在，可接单

**已复核事实**（证据包 `scenes/tail/`，17 项检查全过）：

1. 卷内有代次 1（样例六路由，回执 `seed-<run>`）和代次 2（撤告
   `198.51.100.128/25`，回执 `drop-<run>`）两个完整帧；进程被强杀后人为/自然
   留下 6 字节 `CFW1 00 00` 残尾（不足 20 字节帧头）。
2. 只读检查器判 `incomplete-tail-recoverable`：`verified_frames=2`、
   `trailing_bytes=6`，判定阶段零写入。
3. 在**隔离副本** `scenes/tail/recovery-copy/` 启动：
   `state.restart = {replayed: 2, discarded_bytes: 6}`，代次仍为 2，
   `wal_bytes` 恰好回到残尾前的 466 字节；第二次启动
   `discarded_bytes=0, replayed=3`（接续发布后）。
4. 恢复后 `GET receipt?request=seed-...` 与 `drop-...` 返回的
   `revision/digest/count` 与事故前回执**逐字段一致**；点查
   `198.51.100.129` 从 `flint`（/25）回退到祖先 `/24` 的 `amber`，与撤告语义
   一致。
5. 崩溃前的旧读票 `GET probe?ticket=<old>` 返回 **404 `ticket`**；而两张发布
   回执照常可查——这就是“票失效、回执有效”的实物证据。

**生产处置步骤**：

1. 完成第 3 节留证与分类（A 类）。把 `inspect-before.json`、清单、副本路径写
   进交班记录。
2. （推荐但非必须）先在 `$EVID/copy-for-recheck` 副本上启动一次，确认同样的
   `discarded_bytes` 与回执；**副本只用于复核，不承担接单**。
3. 在原卷启动当班服务（端口按值班表）：

   ```bash
   python3 -m cedarfib --volume "$VOL" --port 8741
   # 期望首行：杉径 http://127.0.0.1:8741
   curl -s http://127.0.0.1:8741/cedar/v1/state | python3 -m json.tool
   ```

   核对 `restart.discarded_bytes` **等于检查器报告的 `trailing_bytes`**，
   `restart.replayed` 等于完整校验帧数，`revision` 与事故前最后回执代次一致。
   若数字对不上，立即停止操作、不要继续发布，转 B 类封存流程。
4. 按第 6 节核对所有在途发布回执；按第 5 节完成接续验收回路后宣布卷可接单。
5. 残尾字节已在启动时被产品截断；被截掉的仅是未提交的半帧。事故前的完整回执
   不受影响。把首次启动的 `state` JSON 与服务 stderr 归入证据目录。

### 4.2 现场 B1：完整帧坏码 —— 拒启，文件不被清理，封存调查

**已复核事实**（`scenes/walbad/`，15 项检查全过）：

- 在一条完好的 rev1+rev2 链后追加一个**结构完整**（20 字节头 + 12 字节体、
  代次 3 连续、长度合法）但体被翻转 1 字节的帧；检查器在偏移 475 报
  `invalid journal checksum at revision 3`。
- 原卷与两个独立副本 `copy-1/copy-2` 的签名完全相同
  （`damage_offset=475, bad_revision=3, wal_sha256=278ccd39…fd6aac`，
  见 `checks/walbad-copy-signatures.json`）。
- 对隔离副本启动：进程退出码 **2**、无横幅，stderr 原文
  `卷启动失败：invalid journal checksum at revision 3`
  （`logs/walbad-start.reject.stderr.log`）；拒启前后整卷清单哈希不变——
  **产品没有截断、没有改写 WAL**。
- 对照：注入坏帧之前的完好链副本 `scenes/walbad/healthy` 复制为
  `good-restart` 后启动成功，代次 2、两张回执在、`198.51.100.193` 命中
  `walnut`（/26）、`198.51.100.129` 命中 `flint`（/25）。

**生产处置步骤**：

1. 判定 B1 后，**第一步是停止一切重启尝试**（重复启动只会重复拒启并在 stderr
   留下记录，但不会自愈）；不要执行任何“把最后一帧截掉/重算 CRC/用编辑器修
   WAL”的操作。
2. 封存：对原卷和所有到手副本各跑一次检查器并存 JSON；记录坏帧偏移、代次、
   错误串、WAL SHA-256；把拒启的 stderr/stdout（或终端截图+命令）归档；
   必要时按本机制度对证据目录加只读权限并登记保管人。
3. 鉴别副本来源：让所有可能的备份/副本各跑一次检查器（第 2.2 节）。签名一致
   → 同源损坏；存在 `clean`/A 类副本 → 该副本是候选恢复源。
4. 恢复接单走**最后一条完好链**：用检查器判定 `clean` 或仅 A 类的副本/备份，
   先在隔离目录启动并完成第 5 节验收，再把服务指向该卷（新目录即新卷路径；
   若要求沿用原路径，需由调查负责人批准用完好副本替换并保留坏卷封存）。
5. 通知发布方：事故期间未确认的发布（没有持久回执的请求）需要用原请求内容
   重新发布；**有回执的请求在完好链上仍可 `GET receipt` 核对**。

### 4.3 现场 B2：已刷边界不完整或清单缺口 —— 拒启，封存

刷段/压实后，可信状态由 `cedar.manifest`（带 SHA-256 摘要行）与它引用的
不可变 `layer-<32hex>.run` 段共同界定；WAL 在本版本全量保留。复核覆盖了
两种边界损坏（`scenes/boundary/`，21 项检查全过）：

- **段文件物理不完整**：已刷出的段被截断一半。检查器判
  `flushed-boundary-damage` 并给出 `segments[0].error`；隔离副本启动 rc=2，
  stderr 原文
  `卷启动失败：layer could not be verified: layer-9f711aebecb5466aa0f7936cee4c181d.run`
  （文件名每次运行不同，模式固定）；拒启前后卷哈希不变。
- **清单边界高于日志完整链**：清单 `through=1`（已刷代次 1），WAL 被截到
  只剩帧 1 的 23 字节（帧头+3 字节体），完整链末代次为 0。检查器判
  `flushed-boundary-gap`；启动 rc=2，stderr 原文
  `卷启动失败：journal ended before installed boundary`。注意该检查发生在
  尾部清理之前，所以这种“带残尾”也不会被自动修剪。
- **完好对照**：同一卷在损坏前的 `healthy`（代次 2、清单 through=1、一个段、
  活动层含刷段后的 /32）复制为 `good-restart`，启动后 `revision=2`、
  `through=1`、`198.51.100.200` 命中 `boundary-relay`，回执可查。

**生产处置与 B1 相同的封存纪律**，额外要点：

- 证据里要同时保存 `cedar.manifest` 原文、其中引用的段名/摘要/through、
  每个段的检查器报告与拒启日志——后续调查需要判断是写盘未兑现、复制截断还是
  介质问题（规范也声明：崩溃演练覆盖“操作系统已收到的文件字节”，掉电保证
  仍依赖设备与文件系统的同步语义）。
- 本版本**没有**“跳过坏段/忽略清单引用启动”的开关，这是刻意的安全边界；
  不要通过改清单、删段引用来“强行启动”。恢复以边界一致的完好副本为准。

### 4.4 现场 C：另一进程还持有原卷 —— 端口可换，卷独占不消失

**已复核事实**（`scenes/owner/`，31 项检查全过）：

- 持有者 H 在 `scenes/owner/original` 上以随机端口启动（检查器 `/proc/*/fd`
  扫描直接给出 `pid` 与完整 cmdline，`owner.flock="held"`）。
- 对**同一卷**分别用 `--port 0` 和一个新选的显式空闲端口启动第二进程：
  两次都 rc=2、无横幅，stderr 均为
  `卷启动失败：[Errno 11] Resource temporarily unavailable`
  （证据 `logs/owner-second-port0.reject.*`、
  `logs/owner-second-port-fixed.reject.*`）；两次尝试前后卷清单不变。
- 持有者全程正常：`GET state` 始终 200；两次抢锁失败不影响它查询与发布。
- 复核还完整演练了“持有者仍在接受发布”和证据过期（见第 7 节），最后对持有者
  发 `SIGTERM`（rc=0，锁释放），在**同一卷、换新端口**启动新进程：
  `revision=3, replayed=3, discarded_bytes=0`，三张回执全在，旧读票 404。

**生产处置步骤**：

1. 检查器判 `live-owner-held` 后，**第一步永远是确认持有者身份并走线上交接，
   不是再拉一个进程“重启一下”**。用检查器 JSON 的 `owner.holders`（或
   `ps -ef | grep 'cedarfib --volume <VOL>'`、`ls -l /proc/<pid>/fd` 中指向
   `$VOL/cedar.lock` 的符号链接）拿到 PID、启动命令、端口。
2. 对持有者端口做只读健康检查：`curl -s http://127.0.0.1:<port>/cedar/v1/state`。
   - 返回 200 且 `writable=true`：服务健康。接班 = 与在岗值班核对现行
     `revision`、未结发布、固定读票与维护作业；**读票和作业号属于那个进程**，
     交接后继续用原端口即可（浏览器/发布方无需改动）。
   - 端口无响应但锁仍被持有（进程卡死）：先 `ps -o pid,stat,etime,cmd -p <pid>`
     留证，尝试让其优雅退出（`kill -TERM <pid>`，杉径信号处理会停服务并
     `volume.close()` 释放锁）；等待最多约 15 秒。仍不退出再 `kill -KILL`；
     内核会释放 flock，但强杀可能留下 A 类残尾——随后对原卷跑检查器重新分类，
     按 A 或 B 流程处置。
3. **需要换端口/换机器重启时**：先优雅停旧进程（SIGTERM，等退出），确认检查器
   对 `$VOL` 报告 `flock=free-acquired-and-released`，再用新 `--port` 在同一
   卷启动。换端口本身不提供任何并发保护，独占永远跟着卷目录走。
4. 切勿为了“抢占”删除 `cedar.lock`：锁是内核态 flock，删除锁文件不会释放旧
   进程已持有的锁，反而会让后续排查混乱；正确做法是停掉持有进程。

---

## 5. 接续成功验收回路：一次新发布 + 点查 + 再次启动

无论从 A 类恢复、从完好副本切换，还是 C 类优雅换班，**只有跑完下面四步并留下
记录，才能在交班记录上写“接续成功、卷可接单”**。复核脚本在 `tail` 与
`owner` 场景各完整跑了一遍（证据 `checks/tail-continue-probe.json`、
`checks/tail-second-restart-state.json`、`checks/owner-after-handover.json`）。

设 `BASE=http://127.0.0.1:8741`（用实际端口），`TAG=$(date -u +%m%d%H%M%S)`。

**第 1 步：观察现行代次（必须现取，不能抄旧交班条）。**

```bash
STATE=$(curl -s "$BASE/cedar/v1/state")
echo "$STATE" | python3 -m json.tool
N=$(echo "$STATE" | python3 -c 'import json,sys; print(json.load(sys.stdin)["revision"])')
```

**第 2 步：用 `base=$N` 做一次可识别的新发布**（用一个新的 request 标识，避免
与重试混淆；变更选一个有点查地址的规范前缀）：

```bash
cat > /tmp/handoff-publish-$TAG.json <<JSON
{"base": $N, "request": "handoff-continue-$TAG",
 "changes": [{"prefix": "198.51.100.200/32", "outlet": "handoff-relay"}]}
JSON
curl -s -i -X POST "$BASE/cedar/v1/publish" \
  -H 'Content-Type: application/json' --data @/tmp/handoff-publish-$TAG.json
# 期望 HTTP 201，body: {"revision": N+1, "request": "handoff-continue-...",
#   "digest": "...", "count": 1, "repeated": false}
```

注意：若返回 `200` 且 `repeated:true`，说明该 request+内容以前确认过、返回的是
**原回执**，没有产生新代次——这不能当作“接续发布”的证据，请换一个新 request
标识重发。若返回 `409 stale` 且 body 带 `revision`，说明你用的 base 已过期，
按第 7 节重新观察后再发。

**第 3 步：点查新前缀与一个锚点地址。**

```bash
curl -s "$BASE/cedar/v1/probe?address=198.51.100.200" | python3 -m json.tool
# 期望 match = {"prefix":"198.51.100.200/32","outlet":"handoff-relay",
#               "published": N+1}，外层 revision = N+1
curl -s "$BASE/cedar/v1/probe?address=198.51.100.129" | python3 -m json.tool
# 锚点按本卷实际种子选择（示例卷：撤告 /25 后应为 198.51.100.0/24 -> amber）
```

点查同时验证“新写可见”和“旧语义没被恢复破坏”（最长前缀/撤告回退/地址族不串）。

**第 4 步：再次启动同一卷，证明持久接续。**

```bash
# 优雅停止当前服务（按实际 PID；若是前台进程用 Ctrl-C 或 kill -TERM）
kill -TERM <cedarfib-pid>; while kill -0 <cedarfib-pid> 2>/dev/null; do sleep 0.2; done
python3 -m cedarfib --volume "$VOL" --port 8741   # 可换端口
# 启动后重复：
curl -s "$BASE/cedar/v1/state" | python3 -m json.tool
# 期望 revision 仍为 N+1；restart.discarded_bytes = 0（链已干净）；
# restart.replayed = N+1
curl -s "$BASE/cedar/v1/receipt?request=handoff-continue-$TAG" | python3 -m json.tool
# 期望 revision=N+1、digest 与第 2 步一致
curl -s "$BASE/cedar/v1/probe?address=198.51.100.200" | python3 -m json.tool
# 期望出口仍是 handoff-relay、published=N+1
```

把以上请求/响应原文、时间、PID、端口存进当班证据目录。**四步全部符合预期，
才允许在交班记录签署“接续成功”。**

---

## 6. 已失效的读票 vs 仍有效的发布回执（交班时分开清点）

| 凭证 | 存放在哪 | 重启后 | 失效条件与表现 | 接班时怎么核 |
| --- | --- | --- | --- | --- |
| 固定读票 `ticket` | 服务进程内存 `Tickets.active`（每进程最多 12 张） | **全部失效** | 进程重启/退出；`POST unpin` 释放；用它开新查询 → `404 {"code":"ticket","message":"找不到读票，可能已经释放或进程已重启。"}` | 对交班条上的每张票发 `GET probe?address=...&ticket=<t>`；404 即作废，需要固定视图就对**当前活着的实例**重新 `POST pin` |
| 维护作业号 `job` | 进程内存 `Jobs.records`（保留最近 24 条） | **失效** | 重启后 `GET job?job=<t>` → `404 {"code":"job"}` | 维护结果以卷上的段/清单/`state.layers` 为准，不依赖作业号 |
| 发布回执 `receipt` | `cedar.wal` 完整帧 → 启动重放进 `Volume.receipts` | **跨重启保留** | 仅当请求从未确认（`GET receipt` → `404 {"code":"receipt"}`）；同 id 异内容 → `409 request-reused` | 对交班条上每个 `request` 调 `GET receipt?request=<id>`，核对 `revision/digest/count` 与发布方记录 |
| 交付表包 `table` | 可下载的 JSON 文件（含 `sha256` 与来源代次） | 文件本身永久有效；其中 `ticket` 只在导出当时有效 | 用旧票重新 `GET table?ticket=` 会 404；已下载的包可用 `POST verify-table` 独立核验，核验不改卷 | 对留存的交付包调 `POST verify-table`（`examples/walkthrough.py verify` 已覆盖篡改拒绝） |

复核证据中的直接对照（同一恢复后的实例上）：

- 旧读票：`checks/tail-old-ticket-after-restart.json` →
  `{"status": 404, "body": {"code": "ticket", ...}}`；
- 旧回执：`checks/tail-receipts-after-recovery.json` → 两张回执逐字段保留；
- 二启后新建的读票同样 404（`checks/tail-second-restart-ticket.json`），
  而新发布回执与点查不变。

**交班话术**：“读票是某一任进程借给你的固定视图，人走票销；回执是写在卷日志
里的发布确认，卷在回执在。” 不要把交班笔记里的 ticket 字符串当作恢复凭证去
要求新实例承认。

---

## 7. 原服务仍在接受发布；接手证据随卷推进而过期

### 7.1 证据的新鲜度字段

每份接手证据都必须带：采集时间（UTC）、卷绝对路径、持有者 PID 与 HTTP base、
当时 `state.revision`、`wal_bytes`、清单 `generation/through` 与文件哈希。
证据是否过期，用当前只读观察判定：

- 活实例 `GET state` 的 `revision` 大于证据里的代次，或 `wal_bytes` 增长，
  或持有者 PID 变化 → 该证据的**基线快照已过期**；
- 证据里的 ticket 若来自已退出的进程，直接失效（第 6 节）；
- 从旧副本做的隔离复核只证明“那一批字节”的处置正确性，不代表原卷当前状态。

过期证据**仍是有效历史记录**（调查、对账用），但不能再当作发布 `base`、
不能据此判断“卷停在代次 N”、更不能把旧副本覆盖回原卷（会丢掉之后已确认的
发布并破坏日志代次链）。

### 7.2 原服务健康且在发布时的处置（C 类的常态）

复核 `owner` 场景给出的标准路径（证据 `checks/owner-stale-base-409.json`、
`owner-handover-evidence-rev1.json`）：

1. 不打扰持有者，先 `GET state` 取**当前**代次与 `wal_bytes`；需要留证就把
   响应存档。
2. 若交班条/旧证据建议用 `base=1` 发接续发布而卷已到 rev2，产品会拒绝：
   `409 {"code":"stale","revision":2}`，且**不追加帧、代次不变**
   （复核中 `state_revision` 仍为 2）。
3. 处置动作：重新 `GET state` → 用新 `base` 发接续发布（用新 request 标识）→
   点查 → 需要换班时按 4.4 第 3 步优雅重启并跑第 5 节第 4 步。复核中
   base=2 的 `own-continue-*` 落到 rev3，点查 `198.51.100.210` 命中
   `owner-relay`，换端口重启后回执与点查全部保留。
4. 若发布方拿旧请求做**同内容重试**：即使基准推进，只要 `request` 与内容
   digest 匹配，返回原回执且 `repeated:true`，不产生新代次（见
   `examples/walkthrough.py receipt`）。这不是过期错误，按原回执对账即可。

### 7.3 需要文件级证据而卷还在写时

- 优先用 HTTP 证据（`state`/`receipt`/`probe`/`table`）在已知代次上固化；
- 必须复制卷目录做离线复核时，最稳妥是先与当班持有者约定窗口，发 `SIGTERM`
  优雅停服（已确认发布均已 fsync，优雅停止不留残尾），再 `cp -a`；
- 无法停服时，`cp -a` 得到的是移动靶副本，可能恰好截到追加中的 WAL 而呈现
  A 类尾——对该副本跑检查器按 A 处理即可，但要在证据上标注
  `copy_taken_while_live=true` 与采集时的 `revision/wal_bytes`，不得把它当作
  原卷损坏的结论。

### 7.4 隔离复核证据本身过期怎么办

仓库里的证据包是**机制复核**（脚本用一次性临时卷构造三类现场），不随生产卷
推进而失效——它证明的是软件对这类字节的行为。值班员引用它时：

- 讲流程、对错误签名、学命令：直接引用 `evidence/handoff-runs/` 中最新一包；
- 对**当前生产现场**下结论：必须当场对生产原卷跑检查器并留存新 JSON；
- 想验证仓库脚本与当前代码仍一致：重跑
  `python3 examples/handoff_drill.py --out /tmp/cedar-recheck`，应得到
  “N/N 检查通过”且退出码 0（当前版本为 84/84）。

---

## 8. 隔离复核样例与证据记录（接手人可独立检查）

### 8.1 一键复跑

```bash
cd /workspace            # 仓库根（包含 cedarfib/ 与 examples/）
python3 -m compileall -q cedarfib
python3 examples/handoff_drill.py                 # 新证据包写入 evidence/handoff-runs/<UTC时间戳>/
python3 examples/handoff_drill.py --out /tmp/cedar-handoff-recheck   # 或写到临时目录
```

脚本只用 Python 标准库与本仓库代码，自动：构造种子卷与回执/读票 → 注入三类
现场 → 对每个现场原卷执行“前后清单哈希 + 只读检查器”的零写入闸门 → 在隔离
副本上真实启动/拒启/重启/发布/点查 → 生成 `summary.json`、`RUN-RECORD.md`、
`transcript.log`、`http-transcript.jsonl`、`triage/`、`checks/`、`logs/`、
`scenes/` 与 `evidence-manifest.sha256`。任一检查失败则退出码 1。

基线回归另跑：`python3 examples/walkthrough.py all`（含 `recovery` 截尾与
`volume` 独占工作流）。

### 8.2 接手人独立检查首批证据包（不相信脚本自述）

```bash
RUN=evidence/handoff-runs/20261210-111657
# 1) 证据包完整性：123 个文件的 SHA-256 必须全部 OK
(cd "$RUN" && sha256sum -c evidence-manifest.sha256) | grep -v ': OK' ; echo "剩余非 OK 行应为空"
# 2) 对包里封存的现场原卷亲自跑只读检查器
python3 examples/inspect_volume.py --volume "$RUN/scenes/tail/original"        --json
python3 examples/inspect_volume.py --volume "$RUN/scenes/walbad/bad-original"  --json
python3 examples/inspect_volume.py --volume "$RUN/scenes/boundary/original"    --json
python3 examples/inspect_volume.py --volume "$RUN/scenes/boundary/gap-original" --json
python3 examples/inspect_volume.py --volume "$RUN/scenes/owner/original"       --json
# 3) 查看真实拒启日志与机器可读结论
cat "$RUN/logs/walbad-start.reject.stderr.log"
cat "$RUN/logs/boundary-segment-start.reject.stderr.log"
cat "$RUN/logs/owner-second-port0.reject.stderr.log"
python3 -c "import json; s=json.load(open('$RUN/summary.json')); print(s['all_checks_passed'], s['totals'])"
# 4) 全新复跑（见 8.1），对比结论结构
```

证据包目录说明见 [`../evidence/README.md`](../evidence/README.md)；最新一包指针在
`evidence/handoff-runs/LATEST.json`。

### 8.3 值班时对生产卷的最小命令集

```bash
# 只读分诊（输出 JSON，存档）
python3 examples/inspect_volume.py --volume "$VOL" --json > "$EVID/inspect.json"
# 持有者是谁（检查器已含；也可手工）
ps -ef | grep '[c]edarfib'
curl -s --max-time 5 http://127.0.0.1:<port>/cedar/v1/state
# 回执核对
curl -s "http://127.0.0.1:<port>/cedar/v1/receipt?request=<request-id>"
```

---

## 9. 接班记录模板（每次交接必填）

```markdown
# 杉径接班记录 <UTC时间>

- 值班/接班人：____  交班人：____
- 卷目录 VOL：____  证据目录 EVID：____
- 在跑实例：PID ____ 端口 ____ 启动命令 ____（或“无实例”）
- 当前 state：revision=__ through=__ wal_bytes=__ writable=__ restart=____
- 5 分钟判定（圈选）：A 尾不全 / B1 完整坏帧 / B2 边界损坏或缺口 / C 持有者 / clean / 其他
- 检查器 JSON：$EVID/inspect.json（classification=____，耗时 __s）
- 判定前原卷写入次数：0（前后清单一致：是/否；检查器 zero_volume_writes=____）
- 副本复核：路径 ____ 结论 ____（discarded_bytes=__ replayed=__；拒启错误原文 ____）
- 处置决定：□ 原卷启动恢复(A) □ 封存转调查(B) □ 不启第二实例、线上交接(C) □ 优雅换班重启
- 回执清点：有效 request 列表 ____（GET receipt 均 200）
- 读票清点：旧 ticket 均已 404 ticket（是/否/不适用）；新票 ____
- 接续回路：新发布 request=____ base=__ → revision=__；点查地址 ____ 出口 ____；
  二启后 revision=__ receipt digest 一致=是/否；点查一致=是/否
- 过期证据处置：是否使用旧 base/旧快照 → 409 stale？重新观察后的 base=__
- 封存项（坏卷/副本/日志/哈希）：____ 保管人 ____
- 未决风险与后续调查：____
- 接班人签名：____ 时间：____
```

---

## 10. 升级路径与安全边界

- 任何“检查器判损坏但你觉得命令不对”“启动报错不在附录 B 签名表内”“同一卷
  多个副本结论冲突”的情况：**按 B 类封存，不尝试绕过**，升级给存储/发布
  负责人与后续调查；仓库 `PROJECT_SPEC.md` 的“存储责任与异常边界”是权威
  职责表。
- 杉径只监听本机回环；不要把卷目录放到多主机共享写文件系统上让两个主机各起
  实例——`flock` 的排他语义依赖同一 POSIX 文件系统与内核锁实现。
- 规范明确：崩溃演练覆盖操作系统已收到的文件字节；掉电、存储设备是否兑现
  `fsync` 语义不在软件保证内。B 类证据（偏移、哈希、段摘要）正是后续区分
  “软件拒绝”与“介质/文件系统损坏”的依据。
- 本说明与脚本不改变产品行为；如后续修改 `cedarfib/` 的帧、恢复或锁逻辑，
  必须重跑 `python3 examples/handoff_drill.py` 与 `python3 examples/walkthrough.py all`，
  并更新本文件附录 B 的错误签名。

## 附录 A：不依赖检查器的手工只读帧核查（备用）

```bash
# 看 WAL 尾部 64 字节的十六进制（A 类残尾常以 CFW1 开头且不足 20 字节帧头）
xxd -s -$(( $(stat -c %s "$VOL/cedar.wal") - 64 )) "$VOL/cedar.wal" 2>/dev/null ||
  python3 - "$VOL/cedar.wal" <<'PY'
import sys
data = open(sys.argv[1], "rb").read()
print("wal_bytes=", len(data), "tail_hex=", data[-64:].hex())
PY
# 清单与段哈希核对（清单首行是 payload 的 sha256）
head -c 80 "$VOL/cedar.manifest"; echo
ls -la "$VOL"
```

结构化判定一律以 `examples/inspect_volume.py`（复用 `cedarfib.frames` 与
`cedarfib.segments` 的同一套校验）为准，避免手工解析与产品判定漂移。

## 附录 B：本版本真实错误签名对照表

| 触发 | 进程结果 | 原文（`__main__.py` 统一加前缀） |
| --- | --- | --- |
| 末尾不足一帧 | 启动成功，自动截断 | `state.restart.discarded_bytes>0`，无 stderr 错误 |
| 完整帧 CRC 错 | exit 2 | `卷启动失败：invalid journal checksum at revision K` |
| 帧头魔数/长度/代次错 | exit 2 | `卷启动失败：invalid journal header at byte <off> ...` |
| 日志链代次不连续/发布链异常 | exit 2 | `卷启动失败：invalid release at revision K` |
| 清单指纹/格式/边界错 | exit 2 | `卷启动失败：manifest could not be verified` |
| 清单引用的段缺失/摘要/顺序/代次错 | exit 2 | `卷启动失败：layer could not be verified: layer-<32hex>.run` |
| 日志完整链落后已刷边界 | exit 2 | `卷启动失败：journal ended before installed boundary` |
| 卷已被另一实例持有 | exit 2 | `卷启动失败：[Errno 11] Resource temporarily unavailable` |
| 用已失效/已释放/重启前读票 | HTTP 404 | `{"code":"ticket","message":"找不到读票，可能已经释放或进程已重启。"}` |
| 查询不存在的回执 | HTTP 404 | `{"code":"receipt","message":"找不到已确认的发布。"}` |
| 过期基准发布 | HTTP 409 | `{"code":"stale", ..., "revision":<现行代次>}` |
| 同 request 异内容 | HTTP 409 | `{"code":"request-reused", ..., "revision":<原代次>}` |
| 写日志失败后 | HTTP 503 | `{"code":"write-uncertain", ...}` 并置 fenced；重启后用原标识核对 |
