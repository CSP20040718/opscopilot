---
service: redis
category: sop
severity: P0
version: "2026.1"
owner: Middleware-SRE
---

# Redis 线上高可用故障排查与应急 SOP 手册

## 1. 缓存击穿（Hotspot Invalid）应急排查

### 1.1 故障现象
某个超高并发热点 Key（例如大促秒杀商品详情 `product:detail:8848`）突然过期失效，瞬间数万并发请求同时穿透缓存直打 MySQL，导致数据库 CPU 100%、接口大面积超时。

### 1.2 排查确认步骤
1. 通过监控查看 Redis 命中率（`keyspace_hits / (keyspace_hits + keyspace_misses)`）是否断崖式下跌；
2. 抓取 MySQL 慢查询与实时 `PROCESSLIST`，确认是否大量相同主键的单条 `SELECT` 查询扎堆涌入；
3. 检查热点 Key 的 TTL 设置与业务代码，确认是否缺少防击穿保护。

### 1.3 标准治理方案
- **方案 A：互斥锁（分布式锁）重建缓存**：缓存未命中时，通过 Redisson `RLock.tryLock()` 只放行 1 个线程查库重建缓存，其余线程短暂休眠重试或读旧值；
- **方案 B：逻辑过期（永不过期策略）**：Redis 物理不设 TTL，而在 JSON Value 中嵌入 `expireTime` 字段；发现逻辑过期后，**直接返回旧数据保证响应毫秒级**，同时异步提交独立线程池去重建最新缓存（最适合商品详情、配置中心等容忍秒级最终一致性的场景）；
- **热点探测前置**：接入本地二级缓存（Caffeine）抗住单机最高频读流量，防止单个 Redis 分片网卡被打满。

---

## 2. 缓存穿透（Cache Penetration）治理

### 2.1 故障现象
恶意爬虫或异常调用方频繁请求数据库中**根本不存在**的 ID（例如 `user_id = -1` 或随机 UUID），导致每次请求既无法命中 Redis、查 MySQL 也返回空，持续消耗数据库资源。

### 2.2 标准防御措施
1. **入口参数强校验**：在网关与 Controller 层直接拦截非法 ID（负数、超长字符串、格式不符）；
2. **缓存空对象（Null Value Caching）**：查询数据库为空时，向 Redis 写入占位空值（如 `""` 或 `"NULL"`）并设置较短的随机过期时间（例如 60 到 120 秒），同时注意新数据写入时主动删除空缓存；
3. **布隆过滤器（Bloom Filter）**：使用 Redisson `RBloomFilter` 将所有合法存在的主键提前预热；查询前先过布隆过滤器，判定“一定不存在”则直接拦截返回（允许极低误判率，注意普通布隆过滤器不支持删除元素）。

---

## 3. 缓存雪崩（Cache Avalanche）排查与止血

### 3.1 故障现象
同一时间点大量不同业务 Key 集中失效（例如凌晨 00:00 批量刷入的缓存统一设置了 `TTL=3600s`），或者 Redis 集群主节点宕机，引发全链路数据库雪崩。

### 3.2 应急与根治方案
1. **打散过期时间**：所有批量缓存写入必须增加随机抖动值，例如 `TTL = 基础时间 + Random(60, 300)` 秒；
2. **高可用架构兜底**：线上必须采用 Redis Sentinel（哨兵）或 Redis Cluster 主从集群，严禁生产使用单点 Redis；
3. **服务降级与限流**：触发数据库保护阈值时，通过 Sentinel / Resilience4j 对非核心查询接口执行熔断降级，优先保住下单、支付核心链路。

---

## 4. BigKey 阻塞与 RedisCommandTimeoutException 排查

### 4.1 故障现象
Java 应用（Lettuce / Redisson）频繁抛出 `io.lettuce.core.RedisCommandTimeoutException: Command timed out after 3 second(s)`，Redis 监控出现周期性延迟毛刺（Latency Spike），单核 CPU 瞬间飙高。

### 4.2 排查步骤
1. 查看 Redis 慢日志：`SLOWLOG GET 20`，找出耗时超过 10ms 的命令（重点警惕 `KEYS *`、`HGETALL`、`LRANGE 0 -1`、`SMEMBERS`）；
2. **在从库（Slave）** 上执行大 Key 扫描命令：`redis-cli --bigkeys` 或 `MEMORY USAGE <key>`；
3. 核查大 Key 判定红线：String 类型超过 **10KB**、Hash/List/Set/ZSet 元素个数超过 **5000 个**即视为 BigKey。

### 4.3 治理与安全删除
- **拆分大 Key**：将大 Hash 按 `hash(field) % 100` 拆成 100 个小桶，或按天/按用户分片；
- **替换危险查询**：严禁业务代码执行 `KEYS *`（必须改用 `SCAN` 渐进式迭代），大集合严禁全量 `HGETALL`（改用 `HSCAN`）；
- **安全异步删除**：删除大 Key 必须使用 **`UNLINK <key>`**（非阻塞后台线程释放内存），或者配置 `lazyfree-lazy-eviction yes`。

> **高危操作警告**：线上发现数百万元素的 BigKey 时，**绝对禁止直接执行 `DEL <key>`**，也**严禁在主库（Master）直接运行 `redis-cli --bigkeys` 或 `KEYS *`**！因为 Redis 命令执行为单线程模型，直接 `DEL` 超大集合会阻塞主线程数秒甚至数十秒，直接导致主从切换失败与全站雪崩！

---

## 5. Redis OOM（OOM command not allowed when used memory > 'maxmemory'）

### 5.1 故障现象
写接口报错 `OOM command not allowed when used memory > 'maxmemory'`，读请求正常但所有 `SET` / `HSET` 写入失败。

### 5.2 排查与应急步骤
1. 执行 `INFO memory` 检查 `used_memory_human`、`maxmemory_human`、`mem_fragmentation_ratio`（内存碎片率超过 1.5 说明碎片严重）以及 `maxmemory_policy`；
2. 确认淘汰策略是否误配成了默认的 `noeviction`（内存满直接拒绝写入）；纯缓存业务建议改为 `allkeys-lru` 或 `volatile-lru`；
3. 排查是否存在未设置过期时间的僵尸 Key（如日志缓存、临时 Token 漏设 TTL）；
4. 紧急情况下，先联系运维临时调大 `maxmemory` 止血（`CONFIG SET maxmemory ...`），再定位内存泄漏业务并批量清理过期数据。
