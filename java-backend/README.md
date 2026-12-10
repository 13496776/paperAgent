# PaperAgent Java 后端设计与运行

## 架构和职责

Vue → Spring Boot → FastAPI Agent。Spring Boot 负责用户注册、登录、角色检查、禁用账户和统一入口。FastAPI 继续负责模型调用、论文导入、混合检索、工作流和用户级数据隔离。Java 登录签发的 HS256 JWT 的 sub 使用不可变用户 UUID，Python 用现有 issuer、audience 和签名校验该令牌。PostgreSQL 保存账号，Redis 保存登录状态并继续保存 Agent 会话。

技术选型包括 Java 21、Spring Boot 3、Spring Security、OAuth2 Resource Server JWT、Spring JDBC、Flyway、PostgreSQL、Redis、Docker Compose 和 Python FastAPI。数据库连接池由 HikariCP 提供。Java 虚拟线程适合等待上游 I/O 的请求，代理用信号量限制本实例并发，HTTP 客户端设置连接和调用超时。Redis Lua 在一个原子操作中检查并扣减全局、登录来源 IP 和已登录用户的固定窗口配额，多实例共享限额。现有工作流已经在 Agent 内实现计划、确认、暂停、取消和进度轮询。

普通用户可以注册、登录、退出、访问自己的论文、会话和研究工作流。新会话检查点以 PostgreSQL 为准并使用 Redis 锁协调，Redis 缓存过期后仍可恢复最近上下文与摘要引用。管理员可以分页查看账户与启停账户。账号禁用或密码修改后，业务后端在每次请求时检查账户状态及令牌版本，旧令牌立即失效。用户名唯一，密码使用 BCrypt。首次启动默认创建 admin / admin0424，允许使用 BOOTSTRAP_ADMIN_USER 和 BOOTSTRAP_ADMIN_PASSWORD 覆盖。账号只在不存在时创建，重启不会重置已有密码；首次登录后请通过管理页面修改默认密码。

## 数据库与历史数据

Compose 中业务后端与 Agent 共用 PostgreSQL。论文数据、摘要和工作流归档使用 PostgreSQL，论文向量使用 pgvector。Redis 用于会话、令牌和限流。PostgreSQL 本机端口为 15432。Agent 表在首次访问时幂等初始化，首次创建 pgvector 扩展需要相应数据库权限。

SQLite 与 Chroma 的历史数据需要显式迁移。配置 PAPER_DATABASE_URL 后 Agent 使用 PostgreSQL。仅当显式设置 PAPER_LEGACY_SQLITE=1 和旧版 CORECODER_SQLITE_PATH 且未设置新连接时，才会进入旧兼容模式。完整迁移步骤见 [数据库迁移指南](../POSTGRES_MIGRATION.md)。

## 启动

准备 Docker、Compose 和模型凭据，使用安全渠道设置变量，不要把真实密码提交到仓库。推荐在项目根目录填写 `paperagent.config.json` 后设置 `DATABASE_PASSWORD` 并执行 `python run_paperagent.py`；后台运行可加 `--detach`。启动器会将 Paperlist、模型服务及检索参数传给 Agent，并只读挂载本地模型目录。环境变量优先于 JSON。具体说明见 [运行指南](../WORKBENCH.md)。

下列直接 Compose 方式适用于自行配置容器环境的场景：它不会自动读取 `paperagent.config.json` 或挂载本地模型目录。签名密钥至少 32 字节，两个服务必须一致。

```sh
export DATABASE_PASSWORD='替换为数据库密码'
export CORECODER_JWT_KEY='替换为至少32字节的随机密钥'
export BOOTSTRAP_ADMIN_USER='admin'
export BOOTSTRAP_ADMIN_PASSWORD='替换为至少8位、含字母和数字的管理员密码'
export DEEPSEEK_API_KEY='按需配置'
cd java-backend
docker compose up --build
```

Spring 监听宿主机 127.0.0.1:8080。PostgreSQL 的 15432 端口仅绑定本机，Redis 和 Agent 只在 Compose 内网可见。Agent 需要访问模型服务和模型文件，论文检索的 embedding 和 reranker 模型首次使用可能需要下载。模型路径和环境变量见上级 WORKBENCH.md。命名卷保存数据库、Redis 和论文数据。

注册、登录及退出：

```sh
curl -X POST http://127.0.0.1:8080/api/auth/register -H 'Content-Type: application/json' -d '{"username":"researcher","password":"choose-a-long-password1"}'
curl -X POST http://127.0.0.1:8080/api/auth/login -H 'Content-Type: application/json' -d '{"username":"researcher","password":"choose-a-long-password1"}'
```

访问 http://127.0.0.1:3000/ 进入登录与注册页面，注册密码至少 8 位并包含字母和数字。登录后左侧显示本人历史会话。管理员可以分页查看用户、启用或停用账户、查看账号状态操作记录以及修改自己的密码。退出调用 POST /api/auth/logout。后端接口仍接受 Authorization: Bearer <token>。

## 限流与账户状态事件

业务入口默认使用 60 秒固定窗口，全局 1200 次、每用户 120 次、登录及注册每来源 IP 20 次。配置项分别为 `app.rate-limit.global-per-window`、`user-per-window`、`auth-ip-per-window` 和 `window-millis`。超限返回 429 与 Retry-After，限流 Redis 不可用时返回 503。来源 IP 使用 TCP 直连地址，不信任客户端提供的转发头；反向代理部署下需由可信网关负责真实客户端 IP 限流。JWT 校验在这个过滤器之前，网关仍应限制无效令牌及整体入口流量。固定窗口边界可能出现短时突发。

### 幂等、事务与过载

管理员启停账户可传 `Idempotency-Key`（8～128 位字母、数字或 `._~-`），相同账户、操作、键与请求体返回原结果；同键不同请求返回 409。用户行锁、业务状态、幂等键、Outbox 记录及容量计数在**同一 PostgreSQL 事务**提交，失败回滚；该事务不调用 Redis 或其他远程服务。保留无键请求以兼容旧客户端，业务状态不变时也不会再次生成事件；无键请求不提供通用响应重放保证。幂等记录目前不会自动过期，应在制定重放窗口和数据保留策略后归档，不能随意清理正在使用的键。

Agent 代理的 POST/DELETE 可使用相同头部约定。每个用户的键绑定方法、路径、查询、Content-Type 及请求体 SHA-256；同键同内容在结果确定时重放状态和正文，返回 `Idempotency-Replayed: true`，同键不同内容返回 409。仅支持非 multipart、最大 1 MiB 的请求和最大 1 MiB 的可重放响应。上游 5xx、超时、响应过大或服务重启导致的未确认请求保留为 UNKNOWN/IN_FLIGHT，不自动重发；管理员可查看 `/api/admin/uncertain-agent-requests`，核对会话或文献库后再决定如何处理。**无法跨 HTTP 和数据库提供 exactly-once**；这些代理记录不覆盖未携带键的请求、PDF multipart 上传或 Agent 内部直接触发的写入。注册和密码修改可单独传入幂等键；修改密码后旧令牌失效，重试须先用新密码重新登录。其回执保留 BCrypt 密码哈希，需保护数据库及备份，并制定安全的回执保留与清理策略。响应正文以明文保存在 PostgreSQL 中，数据库及备份需要与论文内容同等保护。前端对账户状态、创建会话、工作流 JSON 写请求和删除论文使用会话级幂等键：同一标签页内遇到不确定结果后，相同请求会复用键，确认成功才释放；标签页关闭或浏览器存储不可用时无法保证跨会话复用。其他调用方必须自行保存并重用同一键。

账户事件尚未被本系统投影消费者成功处理（含发布端与消费端积压、死信）的数量达到 `app.account-events.max-outstanding`（默认 10000）后，新状态变更在本地事务中返回 503；不改变状态、键或事件。容量在消费者完成数据库去重和投影的同一事务中释放；迁移前已经标记发布的历史事件不占用新配额。该单行计数器提供严格上限，也会串行化账户状态写入，需要压测。认证入口每实例由 `app.auth-concurrency`（默认 8）个信号量保护，Agent 代理每实例 64 个并发槽；过载时快速返回 503。Redis 固定窗口只限制速率，不能取代入口连接数限制或 CPU/IO 全面的隔离。

### 账户事件 Outbox、消费与对账

账户状态、审计事件和容量计数一起落库。发布器以小批量、`FOR UPDATE SKIP LOCKED` 和租约领取已提交事件，**数据库事务结束后**调用 Redis，随后在短事务中记录发布完成；容量由消费事务释放。失败以有上限的指数退避和抖动重试；默认 8 次后转为数据库 `DEAD`。按账户的事件序列阻止后续事件越过未发布或死信事件，代价是同一账户会发生队头阻塞。多实例使用领取令牌和 CAS 避免过期领取者错误更新状态；Redis 标记辅助去重，系统仍按**至少一次投递**设计，消费者必须幂等。

内置 `account-projection-v1` Redis Stream 消费组，用 PostgreSQL `(consumer_name,event_id)` 唯一约束与账户投影的序列 CAS 在一次本地事务中完成去重和更新；提交后 ACK，崩溃重放安全。未确认记录按有限批次回收并退避，超过上限先持久化到 `account_consumer_dead_letters` 再 ACK。发布器、消费者、对账各占独立单线程定时执行器，只调度固定的三个周期任务。

管理员接口：

- `GET /api/admin/account-events`、`GET /api/admin/account-events/dead`：查看状态及生产端死信。
- `POST /api/admin/account-events/{id}/redrive`：有审计记录地将生产端死信重新排队；同账户后续事件此前保持阻塞。
- `GET /api/admin/consumer-dead-letters`、`POST /api/admin/consumer-dead-letters/{id}/redrive`：查看消费死信并异步重新投递，记录操作人；仍失败的消息会再次进入死信。
- `GET /api/admin/reconciliation-issues`：查看未消费的已发布事件、账户投影不一致和 Outbox 容量计数不一致。对账每批最多处理 100 条，问题写入数据库并自动标记解决；不自动猜测第三方或丢失数据的修复方式。

V6 升级会按旧事件 `created_at,id` 回填序号并更新历史表；旧 `created_at` 是事务时间而不是提交序号，因此不能保证还原真实提交顺序。该迁移会持有数据库锁，升级前应备份、评估数据量并安排维护窗口，当前不是零停机迁移。Redis Stream 和去重标记都必须持久化并一同备份，禁止无计划的裁剪或淘汰。若 Redis 在 PostgreSQL 已标记发布后丢失事件，对账能发现未消费记录，但对于发布超过五分钟仍无消费记录、且没有未处理消费死信的事件，恢复任务每批最多重投 20 条，使用五分钟 Redis 限频标记与消费端数据库去重；重投仍可能重复，不代表 exactly-once。Redis 和数据库同时受损或消费死信仍需人工处理；当前不提供上游第三方对账。当前没有历史事件归档、死信清理或自动工单通知。

### 可观测与运行

入口接受合法 32 位小写十六进制 `X-Trace-Id`，无效或缺失时生成新值，并在响应、Java 日志、FastAPI 日志、Agent 工作流及账户事件中传递。日志不记录请求正文或凭证。这是**关联 ID**，不是已接入 OpenTelemetry 的完整分布式追踪；外部模型、arXiv、Paperlist 以及数据库驱动未自动形成跨服务 span。

`/actuator/health/liveness` 与 `/actuator/health/readiness` 区分存活和依赖就绪，后者检查 PostgreSQL 与 Redis；`/actuator/metrics` 及子路径仅管理员可读。Micrometer 指标包括 `paperagent.outbox.pending/dead/inflight/oldest_seconds`、`paperagent.outbox.publish`、`paperagent.outbox.admission`、`paperagent.consumer.pending/dead`、`paperagent.consumer`、`paperagent.consumer.redrive`、`paperagent.reconciliation.open`、`paperagent.ratelimit`、`paperagent.auth.overload`、`paperagent.agent.overload`、`paperagent.agent.idempotency`、`paperagent.agent.breaker`，以及 Spring HTTP/连接池指标。容量以消费者数据库事务完成为准，不直接限制 Redis 待确认列表：如果投影成功但 XACK 持续失败，待确认消息仍可能积压，应对 `paperagent.consumer.pending` 配置告警并限制入口。没有内置 Prometheus 导出器、采集、告警和仪表板；需要在部署中配置。

Agent 上游按实例设置信号量、5 秒连接超时、10 分钟请求超时及默认 600 秒的响应体读取期限（`app.agent-read-timeout-seconds`）。连续失败默认达到 5 次打开熔断，30 秒后允许单次探测；该熔断器按实例统计，**不会重试写入**。HTTP 请求超时不等于远端任务停止。停机开启 Spring graceful shutdown，三个定时线程等待已运行任务；实际负载均衡器摘流、外部消费者和编排平台发布流程需由部署环境配置和演练。

## 面向完整生产系统还需要建设

- 账号：邮箱验证、密码重置、管理员操作审计、账户锁定、细粒度权限和安全的凭据轮换。
- 流量：网关限制无效认证请求、按可信来源限流，完善网关连接数限制、反向代理超时、TLS、熔断的分布式指标和策略。Redis 配额限制请求速率，Java 信号量只限制单个实例中正在执行的 Agent 请求。
- 长任务：持久化任务队列、幂等任务 ID、重试及退避、失败队列、取消传播和重启恢复。HTTP 超时不等于 Agent 任务终止。批量导入可交由独立 worker，按 CPU、内存和模型容量限制并发。
- 数据：为 PostgreSQL 建立备份与恢复流程，按数据规模评估向量索引、查询计划和文件存储。完成数据迁移核验和容量测试后再启用多副本。Redis 不作为永久结果的唯一存储。
- 运维：集中日志与脱敏、指标和链路追踪、告警、备份恢复演练、依赖漏洞扫描以及容量和压力测试。保护 Prometheus 等管理端点。
- 安全：限制注册滥用和登录爆破，保护服务间通信并隔离内网，设置密钥管理、备份权限和网络策略；Redis 示例用于单机开发，生产需要认证、TLS 和资源限制。

当前账户事件链路有有限的持久投递与对账能力，但 Agent 长任务、PDF 入库及其他业务写路径尚未全部纳入统一幂等和消息事务；不能宣称全系统 exactly-once 或已具备完整生产运维能力。

## 集成验证

在专用的空 PostgreSQL 和 Redis 上启动后端，设置 `BOOTSTRAP_ADMIN_USER=admin`、`BOOTSTRAP_ADMIN_PASSWORD=admin-testing-123`，并通过启动参数设置 `--app.rate-limit.window-millis=3000 --app.rate-limit.user-per-window=8 --app.rate-limit.auth-ip-per-window=6 --app.rate-limit.global-per-window=10000 --app.account-events.poll-millis=500`。使用项目 Python 虚拟环境（需安装 pytest、httpx 和 redis）执行：

```sh
PAPER_TEST_URL=http://127.0.0.1:8080 PAPER_TEST_REDIS=redis://127.0.0.1:6379/0   ../.venv/bin/python -m pytest tests/test_backend_integration.py -q
```

测试会创建用户并临时替换账户事件 Stream，只能对独立的测试环境运行。

### 可靠性集成测试

`tests/test_reliability_integration.py` 只能指向独立的临时 PostgreSQL、Redis 和后端；破坏性场景会替换 Redis Stream。可运行 `python java-backend/tests/fake_agent.py` 并将 Agent 上游指向 `http://127.0.0.1:18105`，然后在专用后端启用较短间隔：`--app.account-events.poll-millis=300 --app.account-events.max-attempts=2 --app.account-events.max-outstanding=2 --app.account-events.consumer-poll-millis=300 --app.account-events.consumer-reclaim-seconds=1 --app.account-events.consumer-max-deliveries=2 --app.account-events.reconcile-millis=500 --app.agent-breaker.failure-threshold=3 --app.agent-breaker.cooldown-seconds=1 --app.agent-read-timeout-seconds=1`。设置 `PAPER_TEST_URL`、`PAPER_TEST_REDIS`、`PAPER_TEST_POSTGRES_DSN`、`PAPER_TEST_ADMIN_PASSWORD`、`PAPER_TEST_FAKE_AGENT=1`、`PAPER_TEST_ALLOW_DESTRUCTIVE=1` 和 `PAPER_TEST_MAX_OUTSTANDING=2`、`PAPER_TEST_BREAKER_COOLDOWN=1`、`PAPER_TEST_READ_TIMEOUT=1` 后执行 `python -m pytest java-backend/tests/test_reliability_integration.py -q`。严禁使用现网或有价值的数据。
