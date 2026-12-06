# dbbench —— 页式数据库的可配置缓存与写盘调度对比实验

一个零第三方依赖（Python 3.11 标准库）的页式数据库 + 本地负载基准，用来回答一个具体问题：

> 全表长扫描会把写入热点挤出缓存；前台提交必须刷 WAL；只读事务还长期借用旧页。
> 让扫描器反馈读意图、提交/淘汰端辨别缓存帧何时可回用、后台写盘线程按脏页积压调整额度——
> 在「主键热点写 + 长扫描 + 短暂写盘阻塞」的本地负载下，
> **扫描绕过缓存（`bypass`）** 与 **限制扫描驻留（`residency`）** 两种办法相比，
> 提交延迟如何？崩溃恢复后实际可见的数据是否正确？

仓库同时包含一个无限制 LRU 基线（`lru`）用于复现「扫描赶走热点」的污染病理。

## 一键运行

```bash
# 完整对比：三策略各跑独立进程（推荐，避免同进程跨模式污染），
# 产物写入 results/benchmark_results.json、results/REPORT.md、results/charts.html
bash scripts/run_compare.sh

# 或单进程顺序跑三策略
python3 -m dbbench benchmark

# 小规模冒烟（2 万行 / 8s 阶段，约 1 分钟）
python3 -m dbbench benchmark --quick

# 正确性与恢复测试（页编解码、WAL 崩溃恢复、缓冲池策略、并发压力、
# 真实 SIGKILL -9 子进程恢复、三策略端到端冒烟）
python3 -m dbbench selftest
```

运行环境：Linux/WSL2，Python 3.11，12 核；数据目录默认在 `/tmp/dbbench_1448`
（本地 overlay 文件系统），报告与图表写入 `/workspace/results`。
图表 `results/charts.html` 是自包含内联 SVG（无网络依赖），浏览器直接打开，
支持柱/点悬停数值与浅色/深色模式。

## 机制映射（任务要求 → 实现位置）

| 任务要求 | 实现 | 代码 |
|---|---|---|
| 页式数据库、可配置缓存 | 定长 4096B 页 + 槽位目录；pid 0 为元数据页；固定帧数缓冲池（默认 256 帧 = 1 MiB），所有参数集中在 `Config` | `dbbench/page.py`, `dbbench/buffer.py`, `dbbench/config.py` |
| 全表扫描赶走写入热点 | `lru` 基线：扫描与点查走同一 Clock，扫描帧灌满池（监控到 scan_frames ≈ 190/256），淘汰计数 ~10 万 | `dbbench/buffer.py` (`_pick_clock_victim_locked`) |
| 前台提交需要刷日志 | 每事务一个带 CRC32 的 WAL 批，追加在提交锁内、`os.write` 循环后 `os.fsync`；LSN 按提交顺序分配 | `dbbench/wal.py` (`Wal.append_commit`) |
| 只读事务借用旧页 | `Txn.borrow(pk)` 对热点页 `fix` 并持有 pin 到 `end()`（模拟 reader_hold）；淘汰/写盘遇 `pin>0` 跳过并计数 | `dbbench/engine.py`, `dbbench/buffer.py` |
| 扫描器反馈读意图 | 每次扫描申请 `ScanIntent(scan_id, mode)`，逐页 `touch`；三种模式对意图的处理不同 | `dbbench/engine.py` (`start_scan/scan_all`), `dbbench/buffer.py` |
| 提交端辨别缓存页何时可回用 | 帧四态分类计数：`pin>0`（借用中）/ `active_mods` 非空（未提交，No-Steal）/ `dirty` 已提交（刷后回用）/ `clean`（立即回用） | `dbbench/buffer.py` (`_eligible/_classify_reuse/flush_dirty_batch`) |
| 写盘线程按积压调整额度 | 后台守护线程 50Hz 采样 `backlog`，`quota=clamp(min 4 + 0.35·backlog, 4, 96)`，每轮有界扫描脏队列；刷写期间再脏按代际重入队 | `dbbench/writer.py`, `dbbench/buffer.py` |
| 短暂写盘阻塞 | 注入写延迟窗口（5–9s，每页写 60µs 基线 + 90% 概率 +1500µs）与 7.5s 处 350ms 写闸门；闸门同时作用于页写与 WAL fsync | `dbbench/pager.py` (`FaultInjector`) |
| 核对提交延迟 | 每线程逐事务记录 WAL 刷日志耗时、端到端事务耗时、页 fix 耗时，按正常/扰动/事后窗口切片 p50/p95/p99；另分解 WAL 锁等待与 fsync | `dbbench/workload.py`, `dbbench/wal.py` |
| 恢复后实际可见数据 | 受控崩溃（停写盘、关 fd、不 flush、丢内存）+ 重开 WAL redo（页头 LSN 幂等）+ 重建 PK 索引；核对 8 个标记提交键、1 个故意未提交键回退、64 热点、全部冷更新键、行数与 64 位整表校验和；另有真实 `SIGKILL -9` 子进程测试 | `dbbench/workload.py`, `dbbench/wal.py`, `dbbench/selftest.py`, `dbbench/recovery_child.py` |

## 三种扫描策略

- **`bypass`（扫描绕过缓存）**：扫描器经 `Pager.read_page` 直接读页文件，完全不安装缓冲帧。
  扫描流量对缓冲池零污染，热点页（pk 0–63 集中在 pid 1、2）始终由写/读线程的高频访问保活。
  代价：扫描不享受任何帧复用，每次全表扫描都走页文件读（本机 OS 页缓存命中时仍很快，
  实测全表 ~3244 页、12 万行扫描约 0.76–0.88s，约 13–16 万行/s）。
- **`residency`（限制扫描驻留）**：扫描页进入缓冲池但打 `scan_id/scan_seq` 标记，
  扫描标记帧有**硬上限** `scan_residency_limit=32`；满额时在有界扫描环中回收最旧扫描帧
  （优先 refbit=0）；点查/写访问命中扫描帧会立即摘除标记，点分配优先牺牲扫描帧。
  实测监控 `scan_frames` 峰值 36–37（32 环 + 少量命中即标记的溢出），
  `scan_cap_forced` 数万次，热点点查命中率仍为 100%。
  代价：扫描缓存占用至多 32 帧（128 KiB）额度，扫描路径本身有池管理开销。
- **`lru`（无限制基线）**：扫描与点查走同一 Clock，标记不影响受害者选择。
  长扫描把 3000+ 页循环灌进 256 帧的池，监控 `scan_frames` 均值 ~191、峰值 ~216，
  阶段内淘汰 ~10 万次（bypass 仅 ~2.1 万次点缺页），Clock 二次机会 ~10 万次，
  pin 跳过计数也显著升高——这就是「全表扫描赶走写入热点」的污染现场。

## 负载与测量方法

- 数据：120,000 行，定长载荷 96B（每行记录 106B，每页 37 行），表约 3,244 个数据页；
  主键索引在 bulk load 时建立并写入元数据页。
- 并发：4 个写线程（85% 更新 64 个主键热点，15% 随机冷键；每事务单行、提交即 WAL fsync）、
  3 个只读事务线程（借用随机热点页并持有 ~1ms，半数额外点查冷键）、
  1 个长扫描线程（t=1s 起循环全表扫描，每次都做全量行解码与 64 位校验和）、
  1 个后台写盘线程、1 个 50ms 监控线程。
- 扰动：见上表；阻塞闸门在 `block_at_s` 触发 `block_duration_s` 的 `Event` 闸门，
  所有经过 `FaultInjector` 的页写与 WAL fsync 在闸门前等待，因此阻塞同时体现在
  写盘积压/额度时间轴与提交延迟窗口中。
- 测量阶段 20s；结束后 `flush_all` + fsync 排空，再提交 8 个带模式/run_id 标记的核对键，
  然后开启 1 个保留键的未提交事务并保持 0.3s（其脏帧带 `active_mods`，写盘线程必须跳过），
  随后 `Database.crash()` 模拟崩溃。
- 恢复核对在重开的 `Database` 上进行：逐键比对载荷、热点 64/64、冷键全量、行数、
  以及对「最新已提交值映射」计算的整表 `RowChecksum` 与恢复后 bypass 扫描校验和一致；
  并要求 WAL 无 CRC 错误、无截断尾异常。

## 实测结论（本次交付运行）

> 最终数字以 `results/REPORT.md` 与 `results/benchmark_results.json` 为准
> （由 `scripts/run_compare.sh` 的三独立进程合并生成）。本节数字为最近一次完整运行摘录。

### 本次交付的最终运行（2026-12-07，三策略各一个独立进程，完整默认配置）

数据由 `bash scripts/run_compare.sh` 同构流程产生：每模式独立 `python3 -m dbbench benchmark`
（120,000 行 / 256 帧 / 20s 阶段 / 故障注入全开），再 `python3 -m dbbench merge` 合并到 `results/`。
完整 13 列对比、窗口切片、WAL 分解、时间轴与恢复明细见 `results/REPORT.md` 与 `results/charts.html`。

| 策略 | 提交数 | 吞吐/s | WAL刷日志 p50/p95/p99 (ms) | 事务端到端 p99 (ms) | 前台点查命中 | 热点页命中 | 扫描帧 均值/峰值 | 淘汰总数 | 扫描环上限强制 | 恢复核对 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| `bypass` | 3370 | 168.5 | 22.29 / 32.28 / 55.59 | 55.62 | 70.05% | 100% (48493/48495) | 0 / 0 | 21,247 | 0 | ✅ 全部正确 |
| `residency` | 3419 | 170.95 | 22.34 / 30.59 / 39.24 | 39.27 | 70.15% | 100% (46374/46376) | 30.5 / 35 | 85,008 | 50,733 | ✅ 全部正确 |
| `lru` | 3151 | 157.55 | 26.83 / 30.35 / 40.87 | 40.91 | 69.98% | 100% (47331/47333) | 190.1 / 215 | 97,571 | —（标记不参与选择） | ✅ 全部正确 |

提交路径分解（`REPORT.md` 4.1）：三模式 fsync p50 均约 5.2–6.3ms、p99 约 10–15ms；
WAL 锁等待 p50 约 16.6–20.1ms（4 个写线程串行提交、锁内 fsync 的排队为主）。
350ms 写闸门位于 WAL fsync 路径内，三策略提交 max 均被抬到 372–379ms；
写盘时间轴捕捉到闸门期间一个写盘批次耗时 346.6ms（residency）/348.0ms（lru）。

恢复后实际可见数据（每模式独立崩溃-重开）：

- 8 个带模式/run_id 标记的已提交键：**8/8 全部可见且载荷逐字节一致**；
- 1 个已修改未提交键（`pk=119999`）：**全部回退为基线载荷**（其脏帧受 `active_mods` 保护，
  写盘线程在崩溃前从未刷回）；
- 64 个主键热点最终值 **64/64 一致**；其余被更新的冷键分别 462/462、469/469、435/435 一致；
- 恢复后主键索引行数 = 120,000；全表 64 位 `RowChecksum` 与按最新提交值计算的期望校验和一致；
  WAL 解析无 CRC 错误、无截断尾异常；本次运行中后台写盘已把大部分提交页盖 LSN 落盘，
  故 redo 计数为 0、LSN 幂等跳过 3378/3427/3159 条（重写页 429/435/402，重开墙钟约 0.57s）。
- 另有 `selftest` 的真实 `SIGKILL -9` 子进程用例：60 个持续提交后强杀，重开可见第 60 个提交值；
  保持未提交事务时强杀，未提交键回退基线——全部通过。

**如何解读这组数字（重要）**：本负载的热点是 64 个键集中在 pid 1/2 两个页上的极端形状，
高频重引用使 Clock 第二机会在三种策略下都保住了热点页（命中率均 100%、平均驻留 ~99.8%），
因此提交延迟的策略间差异是二阶的——提交延迟主要由必需的 WAL fsync 与提交锁排队决定，
并受本机 VM fsync 抖动影响（bypass 本轮 p99 偏高即来自一次 fsync 尾尖，分解表可归因）。
策略效应的**一阶、确定性证据在缓存驻留结构**：`bypass` 扫描帧占用恒为 0、淘汰最少、
扫描吞吐最高（164,428 行/s）；`residency` 用 32 帧硬环把扫描足迹钉死在 ~35 帧以内
（5 万次上限回收），以约 17% 的扫描吞吐代价换取扫描缓存的有界复用与显式意图协同；
`lru` 让扫描标记帧平均占据 190/256 帧、触发 ~9.8 万次淘汰与 ~9.9 万次 Clock 二次机会、
pin/未提交跳过计数最高，污染结构清晰可见——当热点工作集扩大或缓存更小时，
这一污染会直接转化为热点缺页与同步脏页淘汰写，正是本实验计数器与配置要刻画的拐点。
早期单进程顺序运行中 lru 曾出现 p50≈139ms 的极端尾延迟，经三独立进程复跑与 WAL 分解核对，
确认主要是该时间窗的宿主 fsync 抖动/同进程顺序污染，而非策略代码的确定性效应；
故正式产物采用独立进程合并的数据集。

## 测试

`python3 -m dbbench selftest` 包含：

1. `test_page_codec`：64B 载荷时每页恰 52 行、编解码往返、定长槽原地覆写；
2. `test_wal_crash_recovery`：提交值恢复、LSN 幂等跳过、未提交键回退、CRC/截断处理、rollback 路径；
3. `test_buffer_policy`：residency 扫描环硬上限（≤3）、点查钉住的页不被扫描回收、
   `active_mods` 帧不可刷、发布后可刷；
4. `test_concurrent_stress`：4 写 + 2 读 + 1 扫描并发后崩溃，全部最后值与整表校验和一致；
5. `test_subprocess_sigkill`：子进程持续提交 60 个事务后 `SIGKILL -9`，重开核对第 60 个提交值；
   另一个变体保持一个未提交事务时被杀，核对该键回退基线；
6. `test_run_mode_smoke`：三种策略端到端小规模跑通且 `all_visible_correct=True`。

## 代码结构

```
dbbench/
  config.py         # Config 全部可调参数、三种扫描模式常量、quick_config
  page.py           # 定长页/槽位/记录编解码、元数据页、RowChecksum
  pager.py          # 页文件同步 IO + FaultInjector（延迟窗口/写闸门）
  wal.py            # WAL 帧格式、CRC32、追加提交（含锁等待/fsync 分解计时）、redo 恢复
  buffer.py         # Frame/BufferPool：Clock、pin、回用分类、扫描意图环、脏队列与批量写
  writer.py         # BackgroundWriter：积压驱动的自适应额度 + 50Hz tick 序列
  engine.py         # Database/Txn/ScanIntent：事务、borrow/get/put/commit、扫描、崩溃/重开
  workload.py       # run_mode：负载线程、扰动、窗口统计、崩溃恢复核对、结果 schema
  report.py         # 中文 Markdown 报告 + JSON 落盘
  charts.py         # 自包含 SVG 仪表盘 charts.html（分组柱/时间轴/恢复表/悬停/深色模式）
  aggregate.py      # 合并多个单模式进程的结果
  benchmark.py      # CLI：benchmark [--quick] [--modes] [--phase] [--rows] ...
  selftest.py       # 六组测试
  recovery_child.py # SIGKILL 测试用子进程负载
  __main__.py       # 命令分发
scripts/run_compare.sh
results/            # 交付产物：benchmark_results.json / REPORT.md / charts.html
```

## 设计说明与已知边界

- 这是**教学/实验级**存储引擎：单进程多线程、同步 IO、No-Steal + WAL-redo；
  没有实现 B+ 树（主键索引是启动时扫描页建立的 dict）、多版本、undo、checkpoint 等。
  但任务要求的缓存/调度/意图/回用判定/恢复核对机制都是真实可执行的并发代码，而非模拟日志。
- 提交延迟在本机主要由 WAL `fsync` + 4 线程提交锁排队决定（干净运行中
  fsync p50 ≈ 5ms、锁等待 p50 ≈ 16ms），扫描策略对提交延迟的影响是**二阶**的
  （CPU/池锁/GIL 争用与闸门对齐），而对**缓存驻留结构**的影响是一阶且确定性的：
  `results/REPORT.md` 第 3、3.1、5、6 节给出全部计数。
- 本地 VM 的 fsync 有秒级以下的偶发抖动；单进程顺序跑三策略时，第三个模式可能正好
  赶上宿主抖动窗口（首次完整运行中 lru 的高尾延迟即含此成分）。因此正式产物采用
  **每模式独立进程**的 `scripts/run_compare.sh`，并在报告中保留窗口切片与 WAL 分解，
  便于把「环境 fsync 噪声」与「策略机制效应」分开。
