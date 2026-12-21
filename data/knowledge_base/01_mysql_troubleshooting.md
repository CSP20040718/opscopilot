---
service: mysql
category: sop
severity: P0
version: "2026.1"
owner: DBA-SRE
---

# MySQL 线上故障排查与应急 SOP 手册

## 1. Error 1213 (40001): Deadlock found when trying to get lock（死锁排查）

### 1.1 故障现象与触发特征
线上订单或库存扣减接口频繁抛出 `com.mysql.cj.jdbc.exceptions.MySQLTransactionRollbackException: Deadlock found when trying to get lock; try restarting transaction`，错误码为 `Error 1213 (SQLSTATE 40001)`。典型诱因包括：
- 两个事务以相反顺序更新多行记录（例如事务 A 先锁订单 1001 再锁 1002，事务 B 相反）；
- 在 `REPEATABLE READ`（默认隔离级别）下，间隙锁（Gap Lock）与插入意向锁（Insert Intention Lock）并发冲突；
- 无索引或索引失效导致行锁升级为表级全扫描加锁。

### 1.2 标准排查步骤
1. 登录问题实例执行 `SHOW ENGINE INNODB STATUS\G`，定位 `LATEST DETECTED DEADLOCK` 区块；
2. 对比 `TRANSACTION (1)` 与 `TRANSACTION (2)` 各自持有的锁（`HOLDS THE LOCK(S)`）和等待的锁（`WAITING FOR THIS LOCK TO BE GRANTED`）；
3. 核查涉及 SQL 的执行计划 `EXPLAIN`，确认是否走了精确唯一索引，避免扫描过多间隙；
4. 检查应用层事务代码是否存在大事务（如在 `@Transactional` 方法内调用外部 HTTP 接口或发送 MQ）。

### 1.3 修复与治理方案
- 批量更新前在 Java 业务层对主键列表进行统一升序排序（`Collections.sort(ids)`），保证加锁顺序一致；
- 拆分大事务，将外部 RPC、日志落盘移出 `@Transactional` 事务边界；
- 业务允许的情况下，可将隔离级别从 `REPEATABLE READ` 调整为 `READ COMMITTED` 以消除大部分间隙锁冲突；
- 对偶发死锁增加幂等重试机制（最多重试 3 次，指数退避 50ms、150ms、300ms）。

> **高危操作警告**：线上严禁直接将 `innodb_deadlock_detect` 关闭（除非已通过压测验证连接池限流兜底），否则一旦发生死锁将一直阻塞到 `innodb_lock_wait_timeout` 超时，迅速拖垮整个微服务线程池。

---

## 2. Error 1146 (SQLSTATE 42S02): Table doesn't exist 与元数据变更异常

### 2.1 故障现象
发版后服务启动或执行查询时抛出 `java.sql.SQLSyntaxErrorException: Table 'order_db.t_order_2026' doesn't exist`，错误码 `Error 1146 (SQLSTATE 42S02)`。注意区分 `SQLSTATE 42S22`（字段列不存在 `Unknown column`）。

### 2.2 标准排查步骤
1. 检查发版工单中的 DDL 变更脚本是否在目标环境（灰度/生产）全部执行成功；
2. 核查 Linux 环境 MySQL 大小写敏感参数 `SHOW VARIABLES LIKE 'lower_case_table_names';`（Linux 默认 0 严格区分大小写，Windows 本地开发为 1，极易造成本地正常、线上报 `42S02`）；
3. 检查 ShardingSphere / 动态数据源配置中的分库分表路由规则，确认是否漏建当月分表（如 `t_order_202612`）；
4. 排查 MyBatis XML 中的表名是否写死库名前缀导致跨库路由失败。

### 2.3 应急止血
- 若为漏建分表或漏执行 DDL，走紧急 DBA 变更通道补齐表结构；
- 若为代码表名大小写拼写错误，立即执行应用版本回滚，切勿在线上直接修改 `lower_case_table_names`（MySQL 8.0 初始化后修改该参数会导致实例无法启动）。

---

## 3. 慢 SQL 引发连接池耗尽（HikariPool Connection is not available）

### 3.1 故障现象
业务接口大量报错 `SQLTransientConnectionException: HikariPool-1 - Connection is not available, request timed out after 30000ms`，同时数据库监控显示 CPU 飙升至 90% 以上、`Threads_running` 暴涨。

### 3.2 标准排查步骤
1. 执行 `SHOW FULL PROCESSLIST;` 找出执行耗时超过 3 秒且处于 `Sending data`、`Sorting result` 或 `Waiting for table metadata lock` 的线程；
2. 对高频慢 SQL 执行 `EXPLAIN ANALYZE`，重点核查是否命中以下索引失效坑：
   - 对索引列做函数计算或隐式类型转换（如 `varchar` 订单号传了数字导致全表扫描）；
   - `LIKE '%keyword'` 左模糊匹配；
   - 联合索引违背最左前缀原则；
   - 深分页 `LIMIT 1000000, 20`。
3. 检查是否因 `ALTER TABLE` 正在等待未提交长事务而触发 **MDL（Metadata Lock）阻塞链**。

### 3.3 应急止血与优化
1. 针对非核心查询的失控慢 SQL，由 DBA 确认后执行 `KILL QUERY <thread_id>;` 立即释放连接与 CPU；
2. 针对深分页，改写为“延迟关联”或游标分页（`WHERE id > last_id LIMIT 20`）；
3. 针对读多写少的慢查询，紧急接入 Redis 缓存或路由到只读从库（需注意主从延迟）。

> **高危操作警告**：执行 `KILL` 操作前必须核对线程是否为核心写事务（如账务入账、清结算），强杀正在回滚的大写事务可能触发长时间 Undo Log 回滚，反而加剧 IO 抖动。

---

## 4. 主从复制延迟（Seconds_Behind_Master 飙高）

### 4.1 故障现象
用户刚下单成功，紧接着刷新订单列表却提示“订单不存在”，监控显示从库 `Seconds_Behind_Master` 超过 30 秒甚至数百秒。

### 4.2 排查与解决
1. 在从库执行 `SHOW REPLICA STATUS\G`（旧版 `SHOW SLAVE STATUS\G`），核查 `Replica_IO_Running` 与 `Replica_SQL_Running` 是否均为 `Yes`；
2. 检查主库是否刚执行了大批量 `DELETE`/`UPDATE` 或无主键大表变更（单线程回放阻塞）；
3. 确认从库是否开启多线程并行复制（`slave_parallel_type = LOGICAL_CLOCK`、`slave_parallel_workers = 8`）；
4. 应用层对“写后立刻读”的强一致场景（如支付回调后查订单状态），强制路由走主库（如使用注解 `@MasterOnly` 或 HintManager）。
