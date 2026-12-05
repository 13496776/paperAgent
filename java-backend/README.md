# PaperAgent Java 后端设计与运行

## 架构和职责

Vue → Spring Boot → FastAPI Agent。Spring Boot 负责用户注册、登录、角色检查、禁用账户和统一入口。FastAPI 继续负责模型调用、论文导入、混合检索、工作流和用户级数据隔离。Java 登录签发的 HS256 JWT 的 sub 使用不可变用户 UUID，Python 用现有 issuer、audience 和签名校验该令牌。PostgreSQL 保存账号，Redis 保存登录状态并继续保存 Agent 会话。

技术选型包括 Java 21、Spring Boot 3、Spring Security、OAuth2 Resource Server JWT、Spring JDBC、Flyway、PostgreSQL、Redis、Docker Compose 和 Python FastAPI。数据库连接池由 HikariCP 提供。Java 虚拟线程适合等待上游 I/O 的请求，代理用信号量限制本实例并发，HTTP 客户端设置连接和调用超时。现有工作流已经在 Agent 内实现计划、确认、暂停、取消和进度轮询。

普通用户可以注册、登录、退出、访问自己的论文、会话和研究工作流。管理员可以分页查看账户与启停账户。账号禁用后，Java 在每次请求时检查数据库，令牌立即失效。用户名唯一，密码使用 BCrypt。初始化管理员只在配置了管理员名及密码时创建，后续启动不会覆盖现有账户。

## 已有数据库

Agent 中 SQLite 同时保存论文元数据、正文分块、全文索引、对话摘要及完成结果，Chroma 保存向量索引。现有数据需要由现有 Python 逻辑维护，两者的 ID、索引状态及备份必须一致。Java 不直接写入这些文件。迁移到 PostgreSQL 和独立向量数据库时，需要设计数据迁移、索引重建、用户 ID 映射、校验和回滚；高并发多实例部署应先完成这一迁移，避免让多个 Agent 副本并发读写同一 SQLite 和嵌入式 Chroma。当前容器示例使用独立持久卷并启动一个 Agent，已有数据库不会自动导入。原来的 JWT sub 如使用 local-user，迁移时也需要映射到新账号 UUID，否则新账号看不到原用户的数据。

## 启动

准备 Docker、Compose 和模型凭据，使用安全渠道设置变量，不要把真实密码提交到仓库。签名密钥至少 32 字节，两个服务必须一致。

```sh
export DATABASE_PASSWORD='替换为数据库密码'
export CORECODER_JWT_KEY='替换为至少32字节的随机密钥'
export BOOTSTRAP_ADMIN_USER='admin'
export BOOTSTRAP_ADMIN_PASSWORD='替换为至少12字符的管理员密码'
export DEEPSEEK_API_KEY='按需配置'
cd java-backend
docker compose up --build
```

Spring 监听宿主机 127.0.0.1:8080。PostgreSQL、Redis 和 Agent 只在 Compose 内网可见。Agent 需要访问模型服务和模型文件，论文检索的 embedding 和 reranker 模型首次使用可能需要下载。模型路径和环境变量见上级 WORKBENCH.md。命名卷保存数据库、Redis 和论文数据。

注册、登录及退出：

```sh
curl -X POST http://127.0.0.1:8080/api/auth/register -H 'Content-Type: application/json' -d '{"username":"researcher","password":"choose-a-long-password"}'
curl -X POST http://127.0.0.1:8080/api/auth/login -H 'Content-Type: application/json' -d '{"username":"researcher","password":"choose-a-long-password"}'
```

登录返回 accessToken。将其填入现有 Vue 页面“访问令牌”，并将 Vite 的 /api 代理目标设为 http://127.0.0.1:8080。也可用 Authorization: Bearer <token> 调用现有 /api/corpus 和 /api/sessions 接口。退出调用 POST /api/auth/logout。管理接口 GET /api/admin/users?page=0 和 PATCH /api/admin/users/{uuid}，后者接收 {"enabled":false}。

## 面向完整生产系统还需要建设

- 账号：邮箱验证、密码重置、管理员操作审计、账户锁定、细粒度权限和安全的凭据轮换。
- 流量：网关按账号与来源限流、请求体大小限制、反向代理超时、TLS、连接池和上游熔断。Java 信号量仅约束单个 Java 实例，不能作为全局配额。
- 长任务：持久化任务队列、幂等任务 ID、重试及退避、失败队列、取消传播和重启恢复。HTTP 超时不等于 Agent 任务终止。批量导入可交由独立 worker，按 CPU、内存和模型容量限制并发。
- 数据：迁移 SQLite 到 PostgreSQL，向量数据使用独立服务，文件存储采用对象存储。完成数据迁移核验和索引重建后再启用多副本。Redis 不作为永久结果的唯一存储。
- 运维：集中日志与脱敏、指标和链路追踪、告警、备份恢复演练、依赖漏洞扫描以及容量和压力测试。保护 Prometheus 等管理端点。
- 安全：限制注册滥用和登录爆破，保护服务间通信并隔离内网，设置密钥管理、备份权限和网络策略；Redis 示例用于单机开发，生产需要认证、TLS 和资源限制。

本项目提供账号与 Agent 对接的可运行基础，尚未实现持久任务队列、生产级限流、数据迁移和这些运维功能。
