"""页式数据库：可配置缓存 + 写盘调度 + 扫描意图反馈 + WAL 恢复。

模块划分：
  config   全部可配置项（缓存帧数、扫描策略、驻留上限、写盘额度、故障注入、负载）
  page     定长页 / 槽位目录 / 行记录编解码 / 元数据页
  pager    页文件 IO 与可注入的磁盘延迟/写阻塞
  wal      提交批 WAL（CRC、LSN、fsync）与崩溃重放（redo）
  buffer   缓冲池：钉住、脏页、Clock 替换、扫描意图与驻留限额、回用判定
  writer   后台写盘线程：按脏页积压自适应调整每轮额度
  engine   Database / Txn / 批量装载 / 全表扫描 / 崩溃与重开恢复
  workload 主键热点写 + 长扫描 + 只读借用 + 写盘阻塞的本地负载
  benchmark 两种扫描办法（绕过缓存 / 限制驻留）+ LRU 基线的对比与报告
  selftest 无第三方依赖的正确性 / 并发 / SIGKILL 恢复测试
"""

__version__ = "1.0.0"
