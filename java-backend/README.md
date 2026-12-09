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

管理员启停账户时，在 PostgreSQL 同一事务中锁定用户行、更新状态并写入账户事件表。状态未变化的重复请求不产生新事件。后台轮询使用 `FOR UPDATE SKIP LOCKED` 分配待投递事件，通过 Redis Lua 将事件写入 `account-events:{events}:stream` 并保存事件 ID 标记，随后标记 PostgreSQL 记录为已发布。投递失败保留待投递记录并重试；Redis 写入成功而数据库标记失败时，重试通过事件 ID 避免重复写入 Stream。管理员可通过 GET /api/admin/account-events 查看事件及发布时间。

该事件通道用于账户状态变更。下游消费者需要按 event_id 幂等处理并自行确认消费；当前没有实现下游消费者、死信队列或事件清理。去重标记与 Stream 必须一同持久化和备份，不设置自动过期或截断。Redis 数据在数据库标记已发布后丢失时，需要从 PostgreSQL 事件表进行人工对账和重放。部署时应配置 Redis 持久化、容量监控及非淘汰策略。

## 面向完整生产系统还需要建设

- 账号：邮箱验证、密码重置、管理员操作审计、账户锁定、细粒度权限和安全的凭据轮换。
- 流量：网关限制无效认证请求、按可信来源限流，设置请求体大小限制、反向代理超时、TLS、连接池和上游熔断。Redis 配额限制请求速率，Java 信号量只限制单个实例中正在执行的 Agent 请求。
- 长任务：持久化任务队列、幂等任务 ID、重试及退避、失败队列、取消传播和重启恢复。HTTP 超时不等于 Agent 任务终止。批量导入可交由独立 worker，按 CPU、内存和模型容量限制并发。
- 数据：为 PostgreSQL 建立备份与恢复流程，按数据规模评估向量索引、查询计划和文件存储。完成数据迁移核验和容量测试后再启用多副本。Redis 不作为永久结果的唯一存储。
- 运维：集中日志与脱敏、指标和链路追踪、告警、备份恢复演练、依赖漏洞扫描以及容量和压力测试。保护 Prometheus 等管理端点。
- 安全：限制注册滥用和登录爆破，保护服务间通信并隔离内网，设置密钥管理、备份权限和网络策略；Redis 示例用于单机开发，生产需要认证、TLS 和资源限制。

本项目提供账号与 Agent 对接的可运行基础，尚未实现持久任务队列、完整网关限流和这些运维功能。

## 集成验证

在专用的空 PostgreSQL 和 Redis 上启动后端，设置 `BOOTSTRAP_ADMIN_USER=admin`、`BOOTSTRAP_ADMIN_PASSWORD=admin-testing-123`，并通过启动参数设置 `--app.rate-limit.window-millis=3000 --app.rate-limit.user-per-window=8 --app.rate-limit.auth-ip-per-window=6 --app.rate-limit.global-per-window=10000 --app.account-events.poll-millis=500`。使用项目 Python 虚拟环境（需安装 pytest、httpx 和 redis）执行：

```sh
PAPER_TEST_URL=http://127.0.0.1:8080 PAPER_TEST_REDIS=redis://127.0.0.1:6379/0   ../.venv/bin/python -m pytest tests/test_backend_integration.py -q
```

测试会创建用户并临时替换账户事件 Stream，只能对独立的测试环境运行。
