# Siada Web UI

## 随手记导入 Markdown

在随手记首页点击 `＋` 直接选择 `.md` 或 `.zip`；点击旁边的文件夹按钮可导入整个目录中的一篇文档。
如果有多篇文档，选择其中一篇。导入会直接保存并打开详情，首页草稿单独保留。
导入直接保存为原始记录，跳过追问和自动整理。成功读取的本地图片以 `attachment:0` 等附件引用在正文原位置显示。
本地图片支持 PNG、JPEG、WebP，包括相对路径和 Obsidian 的 `![[图片名]]`。
Markdown 源文件最多 512 KiB，转成随手记后的正文最多 32,000 字符，最多 32 张图片，单张 16 MiB，合计 64 MiB。图片缺失时会提示，超过容量限制时需调整后重新导入。

Siada 的统一 Web 前端目录，后续 Web UI 功能在本目录内扩展。当前提供 Journal、Goals、Reviews 页面，默认首页为随手记。旧的 `#home` 链接自动跳转到 `#journal`。
内置人物、记录和草稿均为虚构示例；主题整理和草稿准备使用本地预设逻辑。
正式随手记通过 Python 页面服务提供决策与整理。Node 开发服务只保留本地原话，不调用模型或生成追问。
左侧菜单的「与 Siada 对话」进入真实 ACP 对话页。使用 Python 产品页面服务时，客户端宿主连接现有 Siada Agent；Node 静态开发服务缺少宿主，会报告连接失败并禁用发送。

## 目录

本目录与终端 UI 的 `siada_cli_ui/` 并列，作为 Siada Web UI 的开发目录：

- `public/`：HTML、浏览器 JS、CSS、图标和样例数据，Web 服务直接托管。
- `dev/`：Node 静态资源服务与本地记录处理，仅用于开发和验证。
- `tests/`：协议、业务状态与浏览器交互测试。
- `package.json`：开发启动、检查和测试命令。

Python 发包收录 `public/` 资源与客户端宿主，安装后的页面路径仍为 `siada_ui/public/`。正式记事本与独立对话启动见[本地页面服务](../docs/zh-CN/PROACTIVE_WEB_zh.md)。

## 启动

需要 Node.js 22 或更新的 LTS 版本，无需安装依赖。从仓库根目录运行：

```bash
npm --prefix siada_ui start
```

浏览器打开 <http://127.0.0.1:4173>。端口被占用时：

```bash
PORT=4174 npm --prefix siada_ui start
```

静态体验的记录、目标、证据、个人回顾和正文校正保存在当前浏览器的 localStorage 中。正式对话使用现有 ACP 会话存储，浏览器仅保存客户端身份、选中会话和未发送草稿。
侧栏的「体验指南」可以重置示例。`⌘/Ctrl K` 打开对话，`N` 开始记录；随手记正文中 `Enter` 换行，`⌘/Ctrl Enter` 保存。对话中 `Enter` 发送，`Shift + Enter` 换行。

推荐体验：

1. 在随手记留下一条包含「作品集」的想法，保存后查看异步整理的主题标签。
2. 从目标或待办的原文入口在独立标签页打开完整记录。
3. 从 Goals 打开作品集目标中的待办，让 Siada 准备示例草稿，编辑草稿并记录完成证据。
4. 在 Goals 勾选待办，查看目标的待办完成数立即变化；取消勾选可以恢复待完成，进展证据可以随后补充。
5. 在 Reviews 切换日、周、月，读重要经历和变化；打开新标签页查看原文依据和编辑理解。
   使用「按我的理解调整」全文编辑 Markdown 正文。
6. 在 Journal 上部记录原话，在下部查看已保存的原始记录。完整追问与整理流程使用 Python 页面服务。
7. 标为重要后，原始记录会进入对应的日、周、月回顾。
8. 使用 Python 产品页面服务打开「与 Siada 对话」，选择真实工作目录，新建会话并提交任务。查看文本与工具输出、响应权限或取消执行，刷新后核实会话与未发送草稿。

网页版和桌面主窗口可从「随手记」顶部的「笔记」菜单按类型筛选，记录按保存时间分组和倒序排列。可从记录卡片或详情页删除记录，确认前会显示相关应用引用。Node 服务保存原话与草稿，不生成追问；已有问答可保留并结束。正式服务的记录、追问及整理状态以 Python 后端为准。使用正式服务时，已关联目标的随手记可直接添加或勾选待办。点开待办标题后，可以查看说明和排期，发起实现、编辑或删除待办。删除后可短时撤销。展开「原始记录与补充」可以回看原始输入和追问，追加的内容与详情页共用本地存储。完整记录页可以修改记录，正文中的问句照常存为笔记。

浏览器和桌面主窗口从本地 Siada 服务加载同一套工作区。随手记的搜索、筛选和日历位于左侧二级栏。对话、目标、回顾和笔记本也可折叠各自的二级栏，折叠状态保存在当前客户端。窄窗可以用页眉的侧栏按钮展开目录。点击记录卡片进入详情，返回时恢复原来的列表位置。

在浏览器或桌面主窗口新建、修改随手记时，正文会直接显示标题、粗体、斜体、列表和引用。新建记录的格式工具栏位于正文下方，修改已有记录时位于正文上方。选中文字可应用格式，点亮粗体或斜体后继续输入也会沿用该格式。修改已有记录时，可点「Markdown」切换到源码编辑。含有可视化编辑器无法保留的格式时会自动打开源码。

在正式随手记中，点击输入框下方的图片图标上传，或在输入框里直接粘贴图片。可以只提交图片，也可以附上文字。首页正文最多 32,000 字符，每条记录最多 32 张 PNG、JPEG 或 WebP 图片，单张最多 16 MiB，合计最多 64 MiB。保存后，记录列表和完整记录都会显示缩略图，点击即可打开原图。

移动端底部导航和左侧菜单提供相同的一级入口。使用 Python 产品页面服务时，在「回顾」页点「日报」前面的「今日规划」，可查看当天排期的待办。点击 Siada 品牌返回随手记首页。独立对话通过标准 ACP 复用现有 Agent 与工具执行能力，各会话上下文独立，关闭网页后进程继续运行。历史读取和任务执行由 Siada 后端负责，普通对话不自动写入随手记。

分享会目标直接包含 10 个待办，其中 2 个已完成。至少有一个待办且全部完成后，目标自动完成；没有待办的目标显示「待拆解」。已有体验数据会在刷新后自动迁移，保留记录、待办、证据和操作。

记录整理后更新主题标签。完成待办后，下一步从目标下已有未完成待办中读取，计划日期保持用户设置。建议生成、处理页面与提示开关已移除；旧本地状态升级时清除这些字段，已建立的目标、关联、记录与校正继续保留。

回顾首屏展示重要经历、认识变化、创意和仍待探索的问题，统计与行动清单在页面下方折叠展示。
示例包含不关联目标的生活、关系与认知经历，日、周、月使用不同角度的预设理解。
用户新增的重要记录按原话展示，可以补充意义和编辑回顾；不会套用示例结论。
主题仍在随手记内串联较早与最近的记录，无需维护独立页面。

## 回顾正文与数据来源

回顾保存完整 Markdown 正文，文字页直接阅读、编辑和导出，内部组织按内容决定。
正式服务的互动页根据正文、来源记录及独立统计生成展示代码；页面生成失败仍可阅读文字。
正文来源链接必须指向可用记录。自由正文的引语与解释是否准确，需要结合原文核实，
文本与链接校验不代替内容判断。

空间样例数据位于 [datasets/sample.json](./public/datasets/sample.json)，包括模拟主题规则、回顾和草稿模板。[conversation.js](./public/conversation.js) 实现正式 ACP 浏览器客户端。
[data-source.js](./public/data-source.js) 通过 [source-config.js](./public/source-config.js) 中的 `DATA_SOURCE_URL` 加载并校验数据；
请求失败、JSON 或协议错误会显示加载失败与重试入口。
数据集外层为 `{schemaVersion: 1, datasetId, revision, workspace}`；
`workspace` 包含 `entries`、`goals`、`actions` 和 `reviewCards`。
字段、关联和时间要求以当前样例与加载器的校验为准。

可在 `public/source-config.js` 中把 URL 改为另一份同源 JSON 或 `/api/workspace`；
同源服务返回相同结构后，页面仍使用现有组件。内置静态服务器只提供允许的本地资源；
使用 `/api/workspace` 时，需要由提供该接口的同源开发服务同时托管页面。
切换读取来源后，用户操作仍保存于浏览器；正式后端写入与版本冲突处理需另行实现。

同一个 `datasetId` 保留用户原始记录、标记、操作和校正，升级 `revision` 可以更新生成内容与模拟模板。
用户已确认或校正的理解保留原来的内容，并提示存在新的整理版本。
不同 `datasetId` 使用各自的本地状态。旧版卡片、固定字段回顾和整理消息在读取边界转换为文字，保留用户校正。

样例带有 `clock.anchorDate`，日期在首次加载时整体平移到当天；以后刷新保留该日期基准。
需要重新体验当天的数据时，在「体验指南」中重置示例。真实后端不带样例时钟，实际日期原样保留。

## 验证

主题编辑器的资源随 Python 包分发。升级 EasyMDE 后，在仓库根目录重新生成浏览器资源。

```bash
npm --prefix siada_ui ci
npm --prefix siada_ui run build:topic-editor
```

```bash
npm --prefix siada_ui run check
npm --prefix siada_ui test
```

Node 测试覆盖客户端请求、Markdown 与来源安全、浏览器状态迁移、草稿保留及数据源失败重试。
正式页面与 ACP 浏览器验证使用本机 Google Chrome，运行：

```bash
poetry run python -m pytest tests/ui tests/agent_hub/proactive/test_*browser.py -q
```

浏览器测试使用临时目录、随机端口、真实 HTTP/SQLite 和 ACP SDK；模型响应或执行任务由合成测试数据提供。
覆盖记录保存、回顾编辑与导出、待办跳转、权限、取消和会话恢复。

## Run in English

This is Siada's shared Web UI directory. Future Web UI features belong here.
It currently implements Journal, Goals, and Reviews, with Journal as the homepage.
Legacy `#home` links redirect to `#journal`.
It uses fictional fixtures, local rules, and editable sample artifacts. The Node
development service keeps original notes locally without model calls or generated
questions. The Python page service provides the complete journal workflow.
The sidebar's “与 Siada 对话” menu opens the conversation page; the same entry appears in the mobile bottom navigation.

Browser assets live in `public/`, development server code in `dev/`, and tests in `tests/`.
Python distributions include the frontend's `public/` resources and browser client host.
The browser and the desktop main window load the same navigation, notebook, and conversation UI from the local Siada service.
Select a Journal card to open its detail in the current view. Returning restores the list position.
See [Local Web Service](../docs/PROACTIVE_WEB.md) for the Python service and model configuration.

With Node.js 22 or newer, run `npm --prefix siada_ui start` from the repository root, then open
<http://127.0.0.1:4173>. No dependency installation is needed. Use `PORT=4174` to select another port.
State and content edits are saved in the browser. The sidebar's guide includes a sample-data reset.
Desktop and mobile navigation offer Journal, Goals, Reviews, and conversation.
The Siada brand returns to Journal. Open tasks from Goals to prepare and edit sample drafts.
Write notes in Journal; local rules enrich topic tags. Open a full record to link it to an existing goal.
Completing an action selects the next existing action under the goal without changing its date.
Proposal generation, its UI, and its notification preference have been removed. Existing records,
applied goal relationships, edits, and drafts survive the browser-state migration.
Command/Control+K opens conversation. Enter sends a message and Shift+Enter inserts a line.
The Python product page service connects conversation to the existing Siada agent
through standard ACP. Select an absolute working directory, start a session, send
tasks, inspect tool output, respond to permissions or cancel the current turn.
Refreshing the page retains the ACP process and per-session drafts. Chat history
uses the agent's existing session storage. The Node static server has no ACP host;
the page reports a connection failure and disables sending there.
Goal progress comes directly from linked tasks. Checking or unchecking a task updates it immediately;
evidence can be added later. Existing sessions migrate on reload without resetting their records.
Reviews lead with important experiences, perspectives, and life changes. Daily, weekly, and monthly
interpretations differ; counts and action lists are collapsed below the main content.
Journal has one input above the record list. Enter adds a line and Command/Control+Enter saves.
The Node service preserves original text and drafts without generating questions.
Existing saved answers remain available and can be finished. The Python backend
owns the complete decision, clarification and summary workflow.
Marked user notes enter the relevant
periods as their original text, with optional personal context. Review edits retain raw sources.
Topics connect records inside Journal
rather than introducing another input view.
Reviews store complete Markdown prose, with full-text editing and direct export.
The production interactive page chooses its presentation from prose, source records and separate statistics.
Source links must refer to available records; prose validation cannot establish factual or quotation accuracy.
Workspace fixtures, topic rules, and artifact templates are in [sample.json](./public/datasets/sample.json);
the ACP browser client is in [conversation.js](./public/conversation.js).
The loader reads the single `DATA_SOURCE_URL` in [source-config.js](./public/source-config.js), validates the
workspace, and shows loading, error, and retry states. Another same-origin service can return the same
envelope at `/api/workspace`; the bundled static server does not implement that endpoint.
Changing the read URL keeps writes local. Production persistence and conflict handling remain separate work.
Each `datasetId` has independent browser state; generated-content updates retain confirmed and corrected
content and original records. Legacy card content is converted to prose at the storage boundary. Sample dates shift only on the first load
and stay anchored until reset; real backend dates are never shifted.
Run `npm --prefix siada_ui run check` and `npm --prefix siada_ui test` for client requests,
prose and source safety, local HTTP loading, state migrations, drafts and retries.
For product browser checks, run `poetry run python -m pytest tests/ui tests/agent_hub/proactive/test_*browser.py -q`.
These checks require local Google Chrome and use temporary HTTP/SQLite storage and the real ACP SDK
with synthetic model responses or tasks. They cover recording, review editing/export,
todo navigation, permissions, cancellation and session recovery.