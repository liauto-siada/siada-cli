# 插件 Hook

Siada 支持九种生命周期事件。将 Hook 配置放在插件的 `hooks/hooks.json`，
安装插件并重启 CLI 后生效。命令在会话工作目录执行，从 stdin 接收 JSON；
`CLAUDE_PLUGIN_ROOT` 指向已安装的插件目录。

| 事件 | 触发时机 | 模型上下文 |
| --- | --- | --- |
| `SessionStart` | 会话初始化 | 注入第一次模型请求 |
| `PreTurn` | 每个回合开始前 | 注入本回合第一次模型请求 |
| `UserPromptSubmit` | 字符串输入处理前 | 注入本回合第一次模型请求 |
| `PreToolUse` | FunctionTool 执行前 | 注入下一次模型请求 |
| `PostToolUse` | FunctionTool 执行后 | 注入下一次模型请求 |
| `Stop` | Agent 运行返回后 | 仅显示 |
| `PostTurn` | 回合及后续策略完成后 | 仅显示 |
| `OnError` | 回合抛出异常时 | 仅显示 |
| `SessionEnd` | 会话退出时 | 仅显示 |

`PreTurn` 每个回合触发一次，自动继续的回合也会触发；它不会在每次模型调用前
触发。列表形式的输入不触发 `UserPromptSubmit`。工具 Hook 当前仅覆盖
FunctionTool，不覆盖此机制之外的 MCP 和提供商原生工具。
`Stop` 无法撤回已流式输出的回复，也不会要求模型继续处理，不能作为完成验收门禁。

## 命令输出

同步命令可以输出 JSON 对象：

```json
{
  "message": "正在获取当前时间",
  "additionalContext": "当前时间：2026-01-01T10:00:00+08:00"
}
```

- `message` 仅显示在 UI。
- `additionalContext` 在上表支持的事件中进入模型上下文。
- 不填写 `message` 时，为兼容旧插件，`additionalContext` 也会显示。
  设置 `"message": ""` 可仅注入、隐藏提示。
- 旧字段 `systemMessage` 继续作为 `additionalContext` 的别名；
  也支持 `hookSpecificOutput.additionalContext`。

成功命令的普通文本 stdout：在 `SessionStart`、`PreTurn`、
`UserPromptSubmit` 中自动显示并注入，其他事件仅显示。
合法 JSON 必须为对象，数组和标量属于无效 Hook 返回值；失败命令的 stdout 不注入。

上下文在模型请求前持久化，准入时将一份输出写入历史并清理已提交队列。
模型失败后不会把已提交输出再次放回队列；存储失败会阻止模型调用，保留未提交
输出供重试。已进入历史的 Hook 内容在后续请求中仍可见，直到正常上下文压缩。

## 超时与失败策略

```json
{
  "PreTurn": [
    {
      "command": "date -Iseconds",
      "timeout": 5,
      "on_error": "continue"
    }
  ]
}
```

`timeout` 为正的有限秒数，默认 5 秒。`on_error` 为 `continue`（默认）或
`stop`。非零退出、超时和无效结构化输出会显示 Hook 提示；
选择 `stop` 时，不再执行该事件的后续命令。

在 `PreTurn`、`UserPromptSubmit` 中，`stop` 阻止本次 Agent 运行；
工具 Hook 可中止当前运行。`SessionStart` 被中止后，该 CLI 实例不再运行 Agent，
修复 Hook 后重启。回合结束和会话退出事件无法撤销已完成的操作。
在支持中止的事件中，返回 `"continue": false` 和 `"stopReason": "..."`
也可以主动中止。

`"async": true` 在后台执行并忽略 stdout，不能保证在模型请求前完成，
也不能配置 `on_error: "stop"`。上下文注入和前置校验使用同步 Hook，
独立日志和通知可使用异步 Hook。

## 示例：当前时间和会话耗时

复制[计时插件](../examples/hook-timing/)到本地目录，在 CLI 执行：

```text
/plugin install /absolute/path/to/hook-timing
```

重启 CLI。会话开始时记录单调时钟并显示当前本地时间；
每个回合开始前显示并注入 `date` 输出；会话结束时记录和显示耗时秒数。
计时记录保存在安装后的插件目录 `.timing/` 下。

验证模型可见性：发送“Hook 给出的当前时间是什么？”，预期回答使用注入的时间。
验证仅显示：让一个命令返回 `{"message":"UI_ONLY_MARKER"}`，
预期 UI 出现 Hook 提示，模型输入中没有该标记。

每回合准备用 `PreTurn`，每回合收尾用 `PostTurn`，会话收尾用 `SessionEnd`。
强制杀进程时不能保证 `SessionEnd` 执行。