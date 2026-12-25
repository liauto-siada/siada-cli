# Proactive 开发规范

适用于 `siada/services/proactive/` 下的数据库访问和业务代码。

## 数据库

- 业务 SQL 必须同时兼容本地 SQLite 和云端 MySQL。优先复用两端支持的同一条参数化 SQL。确需使用方言时，通过 [`JournalSQL`](db/journal_db.py) 提供 SQLite 和 MySQL 两种实现，并保持业务语义一致。
- 业务读写统一通过 [`ProactiveStorage.transaction()`](storage.py) 获取 `JournalDBService`。改动 SQL 时核对两端的查询结果、排序和分页，以及写入的影响行数和返回值。云端语句同时要符合实际使用的查询限制和写入白名单。
- 涉及数据库行为的变更应验证两套存储的相关业务路径，并说明哪些检查实际执行了 MySQL。

## 业务代码

- 核心业务方法放在 [`business_services/`](business_services/)，包括业务校验、数据查询与更新、状态流转和关联维护。新增和修改功能时优先复用该目录已有方法，让 API、后台任务和 Agent 工具调用同一份业务逻辑。
- 数据库连接、事务和 SQL 方言适配留在存储层。API、后台任务和 Agent 工具负责接入与编排。