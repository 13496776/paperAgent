# PostgreSQL 和 pgvector 迁移

当前 Compose 配置使用 PostgreSQL 16 + pgvector，Agent 通过 PAPER_DATABASE_URL 使用 PostgreSQL 保存论文、分块、向量、摘要与已完成工作流。Redis 仍保存活动会话、会话锁、令牌和限流计数。默认使用精确向量搜索，随着数据增长应单独评估查询性能及合适的向量索引。只有显式设置 PAPER_LEGACY_SQLITE=1 与 CORECODER_SQLITE_PATH 时才启用旧运行路径。

## 停写与备份

1. 等待正在运行的工作流和论文索引完成，停止旧版前后端及所有写入进程。
2. 一致地备份 SQLite 数据库（包括尚未检查点化的 WAL）、所有 Chroma 数据目录和 workflow_results/。先在备份副本上执行迁移，保留原件用于核验和回退。Chroma 数据库文件可能在读取时由其客户端初始化，使用备份副本执行。
3. 盘点 JWT 用户 ID。默认保留原 owner，若从 local-user 切换到新账号 UUID，准备 JSON 映射，例如 {"local-user":"新用户UUID"}。迁移工具不更改 Redis 中现存的活动会话键；用户 ID 改变时应在切换前完成任务并重新登录。
4. 旧版 vector_path 记录的是运行时绝对路径。准备 JSON 文件，将旧路径映射到 Chroma 备份目录，例如 {"/旧绝对路径/paperagent-chroma":"/备份目录/paperagent-chroma"}。路径不可用或需要更换 embedding 模型时，可选择重新生成向量。

## 配置 PostgreSQL

安装 Python 项目依赖 pip install -e '.[web,papers]'，并安装项目配置的 embedding 与 reranker 模型。Spring Boot 使用 Flyway V3 管理研究表，独立运行 Agent 时会幂等初始化相同表结构。PostgreSQL 账户需要访问目标数据库、创建项目表和扩展的权限。生产环境可先由数据库管理员创建 vector 扩展，再授予应用账户所需表权限。

使用仓库的 Compose 时，先配置 DATABASE_PASSWORD，在 java-backend 目录仅启动数据库：

    docker compose up -d postgres
    export PGPASSWORD="$DATABASE_PASSWORD"
    export PAPER_DATABASE_URL='host=127.0.0.1 port=15432 dbname=paperagent user=paperagent'

迁移工具要求目标库的 research_* 表为空，已有的业务用户表可以保留。请确保新旧 Agent 均已停止，迁移期间不要启动写入进程。

## 执行迁移

在仓库根目录执行，SQLite 路径指向备份副本：

    python -m scripts.migrate_sqlite_postgres --sqlite /备份目录/旧数据库.sqlite3 --dsn "$PAPER_DATABASE_URL" --owner-map /备份目录/owner-map.json

在命令后添加 --vector-path-map /备份目录/vector-path-map.json，确保读取备份目录。无需映射用户时省略 --owner-map。工具以只读方式打开 SQLite，在一个 PostgreSQL 事务内复制论文、分块、向量、摘要和已完成工作流。工具校验向量 ID，发现来源缺失、目标表非空、用户映射冲突等情况会报错，数据写入事务回滚。不要向目标库同时写入数据；完成后检查输出的各类记录数。

无法读取旧向量时，在备份确认无误的前提下加入 --rebuild-vectors，就绪论文会被标记为待索引。导入后配置 PAPER_EMBED_MODEL，执行：

    python -m scripts.reindex_postgres --dsn "$PAPER_DATABASE_URL"

该命令从已迁移的分块正文重新生成向量，失败论文会保持待索引状态，可在处理错误后重试。共享 JSON 语料的旧向量缓存不会导入。需要共享向量检索时，另外执行 python -m scripts.reindex_postgres --shared-json /路径/共享语料.json；否则共享语料仅使用关键词召回。

## 启动与核验

确认 PAPER_DATABASE_URL 已配置，或在 paperagent.config.json 中填写 database_url；密码通过 PGPASSWORD 或 PostgreSQL 支持的其他安全方式提供。旧库兼容运行还需显式设置 PAPER_LEGACY_SQLITE=1，PostgreSQL 连接优先。Compose 会自动为 Agent 配置数据库连接。原 workflow_results/ 文件可继续作为历史文件保留，若需要由新进程继续写入同一目录，设置 PAPER_WORKFLOW_RESULTS_PATH 并检查用户权限。

核对论文和分块数量、用户隔离、摘要、历史工作流、元数据、索引状态与向量条数，使用真实账号测试上传、删除、会话恢复及论文检索。PostgreSQL 全文检索沿用中文二字词项，但排序使用 ts_rank，与 SQLite FTS5 BM25 不完全相同；应重新运行标注集并记录 Recall@5、MRR@5。旧系统与数据备份保留到业务核验完成。

PostgreSQL 集成测试使用独立数据库：

    PAPER_TEST_POSTGRES_DSN="$PAPER_DATABASE_URL" python -m pytest tests/test_postgres_migration.py -q

测试账号需允许创建临时 schema 和 pgvector 扩展。当前工作区仅包含环境演示时产生的空研究库，用户自己的历史库需要自行提供到运行迁移工具的机器。


## 历史会话

升级后的新会话会把最近上下文、摘要引用和工作流状态写入 PostgreSQL，会话列表按登录用户隔离。旧版已完成工作流可从迁移后的归档中列出；若旧活动会话仍在 Redis 中，且对应 workflow_results 文件保留了相同 owner 与 session，系统也可发现并加载它。旧版只保存在 Redis 中、已经过期且没有持久检查点的会话无法自动恢复。迁移时如果改变 owner，需要保留映射并在切换前完成活动任务；迁移工具不会重写 Redis 键或历史 JSON 文件。
