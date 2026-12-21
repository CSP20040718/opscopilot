---
service: postmortem
category: incident
severity: P0
version: "2026.2"
owner: SRE-Committee
---

# 线上典型 P0 事故复盘案例集（Postmortem）

## 事故案例 #INC-2026-014：大促零点抢购触发 Redis 缓存击穿与 MySQL 连接池雪崩

### 基本信息
- **事故等级**：P0（核心下单链路中断 18 分钟）
- **受影响服务**：`order-service`、`product-service`、`api-gateway`
- **触发报错**：`HikariPool-1 - Connection is not available, request timed out after 30000ms` 与大量网关 `HTTP 504`

### 根因链路还原
1. 运营同学在大促前一天通过后台脚本批量预热了 500 个主推商品缓存，脚本统一写死了 `EXPIRE 86400`，导致次日 00:00:00 整点 500 个热点商品缓存**同一秒集体失效**（缓存雪崩叠加单品击穿）；
2. `product-service` 查询商品详情时既没有本地二级缓存（Caffeine），也没有分布式互斥锁保护，瞬间 1.8 万 QPS 全部打穿到 MySQL 主库；
3. 商品查询 SQL 中包含一条 `ORDER BY create_time DESC` 未命中联合索引的慢查询，迅速耗尽 `product-service` 的 HikariCP 50 个连接；
4. 上游 `order-service` 调用 `product-service` 的 OpenFeign 读超时配了 30 秒且未配置 Sentinel 熔断隔离，导致 `order-service` Tomcat 线程池在 20 秒内全部卡死，整站不可用。

### 应急止血过程
1. 00:03：值班 SRE 通过 Sentinel 控制台对非核心的商品评价、推荐接口执行降级限流；
2. 00:06：DBA 临时将商品查询只读流量切往 2 台备用只读从库，并对慢 SQL 临时加覆盖索引；
3. 00:12：运维触发预热脚本重新写入热点商品缓存并加上 `300 到 900 秒` 随机过期抖动，系统逐步恢复。

### 永久改进项（Action Items）
- 所有缓存预热脚本强制叠加随机 TTL 抖动，热点商品改用 **逻辑过期 + 异步线程池重建 + Caffeine 本地缓存**；
- `order-service` 对所有下游 RPC 强制收紧 Feign 超时至 `1500ms` 并配置 Sentinel 慢调用比例熔断。

---

## 事故案例 #INC-2026-029：RocketMQ 误开自动建 Topic 与消费毒丸引发千万级消息积压

### 基本信息
- **事故等级**：P1（支付状态通知延迟 42 分钟）
- **受影响服务**：`payment-callback-service`、`notify-service`
- **触发报错**：`MQClientException: No route info of this topic`（前期）与 `ConsumeMessageConcurrentlyService` 消费组积压 320 万条

### 根因链路还原
1. 新上线活动通知功能时，研发忘记提前申请生产 Topic，报 `No route info of this topic` 后，值班同学违规临时在单台 Broker-A 上开启了 `autoCreateTopicEnable=true` 应急；
2. 结果该 Topic 的 4 个写队列全部落在了 Broker-A 单机上，大促流量涌入导致 Broker-A 磁盘 IO 飙高且队列数严重不足；
3. 同时消费端处理某条缺失 `userId` 字段的异常回调消息时抛出 `NullPointerException`，未做异常分级不断返回 `RECONSUME_LATER` 重试，且因消费组仅有 4 个 Queue，扩容到 12 台消费者实例依然有 8 台完全空转。

### 应急止血过程
1. 立刻关闭 `autoCreateTopicEnable`，按 SOP 新建 32 队列的临时中转 Topic `TMP_NOTIFY_FLOOD_TOPIC` 均匀分布到 4 组 Broker；
2. 部署极简转发服务把 320 万条积压高速转入临时 Topic，并修复毒丸消息空指针（缺失必填字段直接记录告警表并返回 `CONSUME_SUCCESS` 放行）；
3. 扩容 16 台消费者在 11 分钟内将 320 万条积压全部清空。

---

## 事故案例 #INC-2026-041：发版遗漏分表 DDL 引发 SQLSTATE 42S02 与线上 502

### 基本信息
- **事故等级**：P1（新订单写入报错 9 分钟）
- **触发报错**：`SQLSyntaxErrorException: Table 'order_db.t_order_log_202612' doesn't exist (SQLSTATE 42S02)`，伴随网关零星 `HTTP 502`

### 根因与教训
1. 跨月定时建表任务因分布式锁配置异常未触发，导致 12 月 1 日零点写入 `t_order_log_202612` 报 `SQLSTATE 42S02`；
2. 回滚发版期间，某节点 K8s `preStop` 钩子未等待 Nacos 下线通知广播完成即直接 `kill -9`，造成正在处理的请求被强行断开连接，网关返回 `HTTP 502 Bad Gateway`；
3. 改进项：跨月分表改为提前 7 天自动预建 + 每日巡检告警；所有 Spring Boot 服务强制开启 `server.shutdown=graceful` 并在 K8s `preStop` 中配置先调 Nacos 下线接口再等待 15 秒。
