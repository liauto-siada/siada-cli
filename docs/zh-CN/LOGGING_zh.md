# 日志关联与轮转

日志包含 `pid`、`sessionId`、`requestId`、`agent` 和 `agentRunId`；
UI 和代理还包含进程的 `instanceId`。`sessionId` 是真实会话 ID，
`requestId` 标识一次用户请求，通过 ACP 元数据传递。
`agentRunId` 标识一次 SDK agent 执行，可以区分同名 agent 的并行运行。
子 agent 和后台 agent 保留来源请求，使用自己的名称和执行 ID。
启动阶段或没有关联会话的工作使用 `-`。

按 `requestId` 筛选，可以关联 UI、传输、主 agent、memory agent、
验证 agent 和子 agent；按 `agentRunId` 筛选，可以查看单次 agent 执行。
这些字段只用于诊断，不改变 JSON-RPC 请求 ID，也不会进入模型输入。

| 日志 | 默认位置 | 轮转规则 |
| --- | --- | --- |
| CLI | `~/.siada-cli/logs/siada_cli.log` | macOS/Linux：午夜或 10 MiB，保留 30 个备份；Windows：10 MiB，保留 30 个备份 |
| UI | `~/.siada-cli/logs/ui/siada-ui.log` | 10 MiB，最多 30 个备份，删除超过 7 天的备份 |
| Chrome ACP 代理，INFO 和 DEBUG | `~/.siada-cli/logs/proxy/acp-proxy-<时间>-<pid>-<uuid>.log` | 10 MiB，每进程 30 个备份；清理超过 7 天的文件，保护存活进程的日志 |
| 代理启动诊断 | `~/.siada-cli/logs/proxy/acp-proxy-launch.log` | 每次启动检查：10 MiB，3 个备份 |

CLI 使用跨进程文件锁协调轮转，并在其他进程轮转后重新打开当前文件。
UI 每次追加都打开当前路径，备份名称保证唯一，清理时保留活动日志。
代理各进程使用不同的文件路径。大小是轮转阈值，单条日志可能使文件超过阈值。
UI 轮转没有跨进程锁；多个 UI 同时写入时，可能超过大小阈值或在同时轮转时
产生额外备份。唯一备份路径避免不同进程覆盖彼此的备份。

`SIADA_CLI_LOG_DIR` 统一覆盖日志根目录，包括 `ui/` 和 `proxy/` 子目录；
`SIADA_UI_LOG_DIR` 和 `SIADA_PROXY_LOG_DIR` 单独覆盖组件目录。启动器会把实际
解析到的根目录传给子进程，包括 CLI 使用可写目录回退的情况。

默认记录 INFO 及更高等级。代理 `--debug` 增加 DEBUG 日志。
`SIADA_DEBUG=true`、`1` 或 `yes` 开启 CLI 与 UI 的 DEBUG 日志；
`false`、`0`、`no` 不会开启，UI 的 `--log-level debug` 也可开启。
Siada 托管启动的代理，在 logger 初始化后将 stdout/stderr 送入轮转日志；
连接 banner 和二维码只在前台启动时展示。启动诊断文件记录初始化前的错误。
已运行的进程在重启后使用新路径，已有归档保留。

## PTY 命令诊断

在 macOS 和 Linux 上，如果需要终端的命令启动失败，可在 CLI 日志中搜索
`[run_cmd][pty-spawn]`。日志用 `id` 关联同一次启动，记录 `waiting`、
`starting`、`started`、`aborted` 或 `failed` 阶段，以及排队耗时 `wait_ms`、
启动耗时 `spawn_ms`、子进程 `pid`、平台和已安装的 filelock、pexpect、
ptyprocess 版本。失败记录包含异常堆栈；中止记录的原因为 `cancelled` 或
`timeout`。无需开启 DEBUG 即可查看这些记录。

只有 PTY 启动阶段串行，命令运行仍可并行；排队时间计入命令超时预算。
`[run_cmd][pty]` 的完成记录包含命令退出码，启动成功不代表命令执行成功。
Windows 保持现有 subprocess/PowerShell 路径，不产生 PTY 启动记录。
需要从更新后的安装重启后端，修复才会生效。启动元数据不记录命令参数和
环境变量值，但分享日志前仍应检查异常详情。

## Responses 提示词缓存诊断

要比对真实主请求与 `/goal` 验证请求，从更新后的工作区启动 CLI，并设置
`SIADA_RESPONSES_CACHE_DIAGNOSTICS=1`。该模式默认关闭，开启后只在 CLI 日志
文件中以 INFO 记录 `[RESPONSES-CACHE]`，不需要 DEBUG，也不会刷终端。
取消该变量并重启可停止采集。每条输入前缀都会记录摘要，长历史会增加日志体积；
复现后请保留对应的轮转日志。

`[request]` 在 OpenAI SDK 完成序列化、模型名转换及 `extra_body` 合并后，
为实际 HTTP 请求体计算摘要。找到同一会话中相邻的主请求和验证请求，比较以下字段。
验证请求的 `sessionId` 和 task ID 可能带 `-goalverify-<序号>` 后缀；
按父会话 ID 筛选时，请包含这些记录：

- `instructions_sha256`：完整 instructions。
- `tools_sha256`：完整、有序的工具 schema；数组顺序参与比较。
- `params_sha256`：除 `input` 和 `stream` 外的所有请求体参数，包括缓存路由字段。
  即使 instructions 与 tools 相同，此项不同也仍需排查。
- `input_count` 与 `input_prefix_sha256`：若主请求有 `N > 0` 条输入，比较主请求
  和验证请求前缀数组中下标 `N - 1` 的元素。相同表示前 `N` 条序列化输入一致，
  包括 ID 和 encrypted reasoning。验证请求追加输入，因此完整 `input_sha256`
  通常不同。前缀摘要使用 `hash_version` 标识的版本化链，不是输入切片的普通 SHA-256。

`body_sha256` 是 HTTP 原始字节的摘要；其他摘要使用对象键排序、保留数组顺序的
规范化 JSON，不能与旧请求组装层的 MD5 指纹直接比较。该模式不记录 instructions、
工具 schema、会话正文、认证信息或缓存键的原始值。

`diagnostic_id` 关联 `[request]`、`[http]` 和 `[response]`；`attempt` 区分 HTTP
重试，`wire_uuid` 在有对应请求头时用于关联网关记录，`upstream_request_id` 记录
可获取的 HTTP `x-request-id`。task ID、event type 和 sticky key 摘要用于观察
路由差异，不修改这些字段。session、turn 和 agent 标识沿用已有日志前缀。
`prompt_cache_key_sha256`、`user_sha256` 和 `gateway_user_sha256` 用于比较
缓存键、请求体 user 和网关 user，不记录这些字段的原始值。
`[response]` 在 usage 归一化前记录原始 `reported_input_tokens`、`cached_tokens`、
输出、推理及总 token；`input_tokens_total` 为总 token 减输出 token。
缺失的统计为 `null`，不会当作已报告的零。

这些日志只能证明客户端发往网关的请求是否一致，不能证明网关转发正文一致或缓存
已经恢复。必须观察真实响应的缓存读取；必要时继续比对网关的上游正文、部署和缓存路由键。

逐次按键诊断、逐片 ACP 解析、会话更新、生命周期增量、token/cache 状态、子 agent 内容、
stdin 写入及轨迹转发改为 DEBUG。开始、完成、状态变化、告警和错误保留
INFO 或更高等级。开启 DEBUG 后，流式输出仍会产生较多日志。
未完整到达的 JSON 缓冲诊断、清屏事件和缓存状态也只在 DEBUG 打印。
持续高内存告警每个 UI 实例最多每 5 分钟打印一次，内存仍每 30 秒检查；
内容增量缺少消息对象的重复诊断最多每分钟打印一次。
后端 stderr 由适配器统一记录，UI 事件监听器不再重复写入同一条告警。
轮转失败的诊断每个 handler 每分钟最多向 stderr 输出一次，
避免重试刷屏或污染 ACP stdout。

定时记忆分析从导出的 Markdown 头部读取来源会话 ID，并生成新的请求 ID。
旧导出缺少该头部时，会话 ID 为 `-`。自定义集成如果直接调用 agents SDK，
没有经过 Siada 的日志 runner，需要自行设置日志上下文。

每次 `run_subtask` 执行都会将对话及统计写入
`~/.siada-cli/data/tmp/<项目哈希>/sessions/<根会话ID>/subagents/<agentID>.log`。
有根会话的普通、命名、fork、后台和递归子任务均支持，不依赖 SDK tracing
或递归开关。每次完成的模型请求记录序号、实际使用的模型、
输入/输出/缓存读取/缓存写入/总 token、人民币估算费用及秒数 `Duration`。
token 沿用 Siada 的 provider 归一化口径。`Input` 表示非缓存输入，
缓存读取和缓存写入分别列出。`Usage Details` 以格式化 JSON 保留 SDK 的
`input_tokens`、`input_tokens_details`、`output_tokens`、
`output_tokens_details` 和 `total_tokens`，同时保留 `requests` 及
SDK 重试返回的逐次 `request_usage_entries` 明细。
`Reasoning Tokens` 单独记录返回的推理 token，它属于输出 token 的子集，
不会再次计入输出、总 token 或费用。可识别的缺失推理明细标记为不可用；
SDK 会将未提供的推理明细默认成零，因此日志中的零不能证明上游报告了零。
汇总累计 SDK 返回的推理值。空的 SDK `Usage()` 视为缺失 usage，
已返回请求次数且 token 为零的统计仍视为有效的零值。
明细 JSON 序列化失败只将 `Usage Details` 标记为不可用，保留 token 和费用统计。
单次请求耗时包含模型调用、
传输重试和退避等待，不包含请求之间的工具执行；
reasoning-only 空回答触发的继续请求单独记录。
`SDK Reported Requests` 记录 SDK 返回的请求次数，
一次模型调用经过 SDK 重试时可能包含多次请求。
显式返回的缓存写入 token 大于零时优先使用，否则沿用现有推导方式。

结束时的 `SUB-AGENT USAGE SUMMARY` 记录累计 token、已知费用、
模型请求累计耗时和整个子任务耗时（包含工具执行）。
缺失 usage、未配置模型价格或请求中断时，费用标记为不可用，
并在汇总中列出未知费用的请求数。费用沿用现有模型定价配置，
属于估算值。时间戳包含完整日期，同一子任务跨午夜继续写同一个文件。
传输失败且未返回 usage 的尝试无法纳入费用估算。
公共的每日 subtask trace 继续保留；已有日志不回填统计。
