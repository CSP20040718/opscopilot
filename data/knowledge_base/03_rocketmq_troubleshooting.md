---
service: rocketmq
category: sop
severity: P0
version: "2026.1"
owner: Messaging-SRE
---

# RocketMQ 线上故障排查与应急 SOP 手册

## 1. MQClientException: No route info of this topic 排查

### 1.1 故障现象
Producer 发送消息时立即抛出 `org.apache.rocketmq.client.exception.MQClientException: No route info of this topic, ORDER_CREATE_TOPIC`。

### 1.2 标准排查步骤
1. **核查 NameServer 地址**：检查微服务配置项 `rocketmq.name-server` 是否指向正确的环境地址（常见失误：测试/预发配置误发到生产或端口 `9876` 防火墙未放通）；
2. **确认 Topic 是否已创建**：登录 RocketMQ Dashboard 或执行 `mqadmin topicList -n <namesrv_addr>`，检查目标 Topic 是否存在；
3. **检查 Broker 注册状态**：执行 `mqadmin clusterList -n <namesrv_addr>`，确认 Broker 是否正常向 NameServer 上报心跳（若 Broker 磁盘使用率超过 `85%`，默认会拒绝写入并摘除写队列权限）；
4. **排查网络与 ACL 鉴权**：若集群开启了 ACL，确认 Producer 配置的 `accessKey` 与 `secretKey` 对目标 Topic 拥有 `PUB` 写权限。

### 1.3 修复措施
- 由运维通过管理命令或 Dashboard 手动创建目标 Topic 并规划合理的读/写队列数（如 `readQueueNums=8, writeQueueNums=8`）；
- 修正 NameServer 地址或补充 ACL 权限后滚动重启服务。

> **高危操作警告**：**生产环境严禁通过开启 Broker 的 `autoCreateTopicEnable=true` 来临时绕过该报错！** 自动创建的 Topic 会沿用默认模板 `TBW102` 落到单一 Broker 上，导致路由分布极度不均、队列数不符合预期，甚至引发单点磁盘打满与路由漂移故障。

---

## 2. 消息积压（Consumer Lag 暴涨）应急排查

### 2.1 故障现象
监控报警某核心消费组（如 `order_pay_consumer_group`）的 `DiffTotal`（消息堆积量）持续飙升超过 10 万条，下游业务状态延迟数十分钟更新。

### 2.2 标准排查步骤
1. 登录 RocketMQ Dashboard 查看对应消费组详情，确认积压是**所有 Queue 均匀积压**还是**单个 Queue 卡死**；
2. 检查消费端实例的消费 TPS 与单条消息平均耗时（RT）：
   - 若 RT 飙升：通常是消费逻辑里的 **MySQL 慢 SQL、下游 RPC 超时或外部接口限流**导致消费线程全部阻塞；
   - 若出现大量 `RECONSUME_LATER` 重试：说明某批“毒丸消息”触发了空指针或数据格式异常，进入死信队列前反复重试拖慢吞吐；
3. 核查消费组内 **Consumer 实例数是否超过 Topic 的队列总数（QueueCount）**：RocketMQ 集群消费模式下，一个 Queue 同时只能被一个 Consumer 实例消费，多出来的实例处于空转闲置状态；
4. 检查是否频繁发生 **Rebalance（重平衡）**：若消费者频繁 Full GC 或心跳超时掉线，会触发消费组不停重平衡导致消费停滞。

### 2.3 紧急止血与泄洪方案
1. **常规扩容**：先修复下游慢接口/毒丸 Bug；若 Consumer 数量小于 Queue 数量，先扩容 Consumer 实例并适当调大 `consumeThreadMax`；
2. **千万级积压极限泄洪（经典面试高频SOP）**：
   - 当积压量达数百万甚至千万级且原有 Queue 数量（如只有 4 个）已成瓶颈时：
   - 第 1 步：新建一个临时中转 Topic，分配 10 倍数量的 Queue（如 40 个 Queue）；
   - 第 2 步：下线原缓慢消费者，部署一批**极简转发程序**消费原 Topic，不做耗时业务处理，直接原样高速转发到临时 Topic；
   - 第 3 步：临时扩容 10 倍消费者实例并行消费临时 Topic，快速消化历史积压；
   - 第 4 步：积压清零后切回原架构并下线临时资源。

---

## 3. 消息重复消费与业务幂等治理

### 3.1 为什么会出现重复消费？
RocketMQ 遵循 **At-Least-Once（至少投递一次）** 语义，无法从中间件层面 100% 消除重复。常见触发原因：
- Producer 发送成功但等待 Broker ACK 时网络抖动超时，触发自动重试导致同一业务发了两次；
- Consumer 业务执行完成但提交 Offset 之前进程崩溃重启，或触发 Rebalance 导致已处理消息被重新分配。

### 3.2 标准幂等设计规范
消费端必须以**业务唯一键（如 `order_no` 或全局幂等 `biz_id`，切勿用 RocketMQ 自动生成的 `msgId`）**做幂等防护：
1. **数据库唯一索引兜底（最可靠）**：在流水表/幂等表对 `(biz_type, biz_id)` 建唯一索引，插入冲突捕获 `DuplicateKeyException` 后直接返回 `CONSUME_SUCCESS`；
2. **状态机 CAS 条件更新**：例如支付成功更新订单状态写为 `UPDATE t_order SET status = 'PAID' WHERE order_no = ? AND status = 'UNPAID'`，受影响行数为 0 说明已处理过；
3. **Redis `SETNX` 配合数据库**：仅靠 Redis 做去重存在 Redis 宕机丢 Key 风险，涉及资金、扣库存等核心写链路必须以数据库唯一约束作为最终防线。

---

## 4. 顺序消息局部卡死（Head-of-Line Blocking）

### 4.1 故障现象
使用 `MessageListenerOrderly`（局部顺序消费）的订单状态同步队列，因为某一条异常消息一直消费失败重试，导致同一个 Queue 后面所有正常用户的订单状态全部卡死不动。

### 4.2 处理规范
- 对顺序消息消费逻辑必须做好异常分级：明确区分**可重试系统异常**（如网络抖动）与**不可恢复业务异常**（如数据格式错误、记录已注销）；
- 对不可恢复异常或超过最大重试阈值（如 3 次）的异常消息，**严禁无限返回 `SUSPEND_CURRENT_QUEUE_A_MOMENT`**，必须将异常消息落库告警表（人工补偿表）并放行队列，防止单条毒丸消息拖垮整条队列。
