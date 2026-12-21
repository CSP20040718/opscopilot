---
service: jvm-spring
category: sop
severity: P0
version: "2026.1"
owner: Platform-SRE
---

# JVM 与 Spring Cloud 微服务线上排障 SOP 手册

## 1. JVM OOM（OutOfMemoryError）与频繁 Full GC 排查

### 1.1 常见 OOM 报错分类与根因
- **`java.lang.OutOfMemoryError: Java heap space`**：堆内存耗尽。常见原因：大查询一次性 `SELECT *` 拉取数十万行数据进内存、未设上限的本地 `HashMap/ArrayList` 缓存持续增长导致内存泄漏、大文件导出（EasyExcel/POI）未走流式写。
- **`java.lang.OutOfMemoryError: Metaspace`**：元空间溢出。常见原因：动态代理（CGLIB / ByteBuddy / Groovy 脚本）无限生成新 Class 类未被卸载、`-XX:MaxMetaspaceSize` 设置过小。
- **`java.lang.OutOfMemoryError: unable to create new native thread`**：操作系统的线程数/文件句柄达上限，通常是代码中每次请求都 `new Thread()` 或 `Executors.newCachedThreadPool()` 未复用线程池。

### 1.2 标准排查步骤（必须先留现场再重启！）
1. 确认告警节点并先从网关/注册中心（Nacos）摘除流量，**严禁不留现场直接强杀重启**；
2. 执行 `jstat -gcutil <pid> 1000 10` 观察老年代（`O`）占比与 `FGC` 次数是否每秒暴涨且回收后老年代依然接近 100%；
3. 导出堆内存快照（若启动参数已配 `-XX:+HeapDumpOnOutOfMemoryError -XX:HeapDumpPath=/data/dumps`，直接拉取自动生成的 `.hprof` 文件；否则手动执行 `jmap -dump:live,format=b,file=/data/dumps/heap.hprof <pid>`）；
4. 使用 **MAT（Memory Analyzer Tool）** 打开 `.hprof`，优先看 **Dominator Tree（支配树）** 与 **Leak Suspects（泄漏疑点报告）**，直接锁定占用内存最大的对象及其 GC Roots 引用链；
5. 若排查 CPU 100% 或死循环，执行 `top -Hp <pid>` 找到最吃 CPU 的线程 ID，转成 16 进制（`printf "%x\n" <tid>`），再用 `jstack <pid> | grep -A 30 <hex_tid>` 精准定位代码行（或直接使用 **Arthas** 的 `thread -n 5` / `dashboard` 命令）。

> **高危操作警告**：在生产流量尚未摘除的实例上，**严禁直接运行 `jmap -dump:live` 或 `jmap -histo:live`**！这两个命令会触发一次全停顿（STW）的 Full GC，8GB 以上大堆可能让服务瞬间假死 10 到 30 秒，引发上游大规模调用超时。务必先摘流再 dump！

---

## 2. Spring Cloud 网关频繁报 HTTP 502 Bad Gateway / 504 Gateway Timeout

### 2.1 错误码快速区分
- **`HTTP 502 Bad Gateway`（ERR_502）**：网关连不上上游微服务，或者上游服务进程刚被 OOM Killer 强杀、连接被中途重置（Connection Reset by Peer）。
- **`HTTP 504 Gateway Timeout`（ERR_504）**：网关成功连上了上游，但上游处理太慢，超过了网关配置的读取超时时间（如 10 秒）。

### 2.2 标准排查步骤
1. **排查 502（进程存活与注册中心一致性）**：
   - 登录目标机器执行 `dmesg -T | grep -i "killed process"`，检查是否因容器内存超限被 Linux **OOM Killer** 强杀；
   - 检查 Nacos 注册中心实例列表，确认是否开启优雅下线（`graceful shutdown`），避免旧实例已关机但网关本地路由缓存还没刷新（Nacos 推送延迟）导致请求打到死节点；
   - 核查上游 Tomcat / Undertow 的 Keep-Alive 空闲超时时间是否**小于** Nginx/Gateway 的 Keep-Alive 超时（典型坑：上游先关了连接，网关复用半开连接发请求立刻报 502）。
2. **排查 504（慢链路与线程池打满）**：
   - 通过 SkyWalking / TraceId 追踪整条调用链，定位最慢的一跳（往往是某下游慢 SQL、第三方外部接口无超时设置、或 `ThreadPoolExecutor` 队列堆积）；
   - 检查 OpenFeign 的连接超时（`connectTimeout`）与读取超时（`readTimeout`）是否大于网关总超时，防止级联重试放大流量。

### 2.3 治理规范
- 网关层开启针对幂等 GET 请求的有限重试，对 POST 写请求**严禁盲目自动重试**（防止重复扣款或重复下单）；
- 接入 **Sentinel** 配置熔断降级规则（慢调用比例熔断 + 异常比例熔断）与舱壁隔离（核心接口与非核心接口拆分独立线程池），防止单个边缘服务拖垮整个网关。

---

## 3. JUC 线程池耗尽与 `RejectedExecutionException` 排查

### 3.1 故障现象
日志大量抛出 `java.util.concurrent.RejectedExecutionException: Task ... rejected from ThreadPoolExecutor`。

### 3.2 排查与治理
1. 用 `jstack <pid>` 或 Arthas 查看线程池中所有工作线程的状态：
   - 大量 `TIMED_WAITING` / `RUNNABLE` 卡在 Socket Read → 下游接口没设超时时间；
   - 大量 `BLOCKED` → 存在粗粒度 `synchronized` 锁竞争或死锁；
2. 禁止使用 `Executors.newFixedThreadPool`（默认无界队列 `LinkedBlockingQueue` 会堆积到 OOM）或 `newCachedThreadPool`（最大线程数 `Integer.MAX_VALUE` 会打爆系统线程）；
3. 必须手动通过 `new ThreadPoolExecutor(...)` 显式指定有界队列容量、有意义的线程命名工厂（方便排查日志）、以及合理的拒绝策略（非核心异步任务落盘降级或使用 `CallerRunsPolicy` 反压，注意高并发 Web 场景慎用 `CallerRunsPolicy` 以免阻塞 Tomcat 主线程）。
