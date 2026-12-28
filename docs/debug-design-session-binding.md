# Debug Session: design-session-binding
- **Status**: [OPEN]
- **progress_status**: root-cause-located
- **Issue**: Design 4.0.24 workspace gateway 的 ComfyUI `/run` 两次均 `delivered=true` 并创建节点草稿，但 90 秒后等待队列超时；可见 resource_v3 画布未打开 ComfyUI 编辑器，18188 未收到新 `/prompt`。
- **Evidence Source**: gateway 日志、asar 静态调用链、ComfyUI `hub-bootstrap.js`、canvas SQLite（只读）、既有 18188/远端观察。
- **Evidence Dir**: `/tmp/libtv-design-debug/design-session-binding`
- **NDJSON**: `/tmp/libtv-design-debug/design-session-binding/trae-debug-log-design-session-binding.ndjson`
- **Env**: `/tmp/libtv-design-debug/design-session-binding/design-session-binding.env`

## Reproduction Steps
1. 保持 18188 Design proxy、8003 workspace gateway 和 `design-h3-i2v工作流` 打开。
2. 对 H3 local workflow `user:ZGVzaWduLWgzLWkydi1yZW1vdGUuanNvbg` 调用 `POST /api/comfyui/workflows/{id}/run`，body `{"target":"new"}`，带 workspace claim/instance/generation 头。
3. 观察 gateway 响应、canvas command journal、可见画布、18188 `/prompt` 和远端 queue/history。
4. 本轮只分析既有两次请求，没有再次提交生成，也没有调用 `/open` 或写入 WS 命令。

## Hypotheses & Verification
| ID | Hypothesis | Conclusion | Evidence |
|----|------------|------------|----------|
| A | 命令广播到隐藏/陈旧 renderer，当前可见会话未收到 | **INCONCLUSIVE；“未定向”已确认** | 两次均无 `session_id`；`runForWorkspace()` 固定 `dispatch(void 0, ...)`，广播给所有 OPEN client。`delivered=true` 不证明可见会话收到；未取得当前可见 `uiSessionId`，不能断言投错会话。 |
| B | resource_v3 不处理 legacy `canvas_focus/pluginOpenRequest` | **CONFIRMED（主要断点）** | gateway 只发 `canvas_focus` 和 `pluginOpenRequest`；legacy focus 仅消费节点/镜头/选择字段，v3 无 `onCanvasFocus/pluginOpenRequest` 消费点。没有代码把该请求转成 viewer store 的 `enter(nodeId, request, presentation)`。 |
| C | 节点写入 `default` canvas，与另一个画布文档不一致 | **REJECTED（“写错文档”版本）** | 唯一 v3 `document` id=1、canvasId=`default`；两个插件节点均在其中，三个 composition 均 active，`hidden=false`。这不能排除视口/当前 composition 的可见性问题，但不是另一张 canvas 文档。 |
| D | UI 收到命令但 ComfyUI 插件运行时加载失败 | **INCONCLUSIVE；无证据支持** | 两个命令 UUID 均无 ack，最后一次 iframe `index.html` 加载早于两次尝试。更早的手工加载产生过插件 ack，因此不能归因于全局插件运行时损坏；当前命令根本没有走到可确认的 bootstrap 阶段。 |
| E | gateway 等待条件与实际 prompt/request 事件错配 | **REJECTED** | 没有对应 ack、没有新 `POST /prompt`，远端 queue/history 也没有新 prompt；不是“已排队但关联错 requestId”。 |

## Log Evidence
- 请求与超时：gateway log 第 22096/22219 行（07:57:45Z → 07:59:15Z，90197ms），第 22707/22899 行（08:03:50Z → 08:05:20Z，90134ms）。
- 命令：`4c8295a7-24a2-44d9-9fb6-b57702ee0fe3` / `plugin-0c252d85-16b7-4ac4-8fec-80e19c18e973`；`c984b16e-e96c-4b92-ab6c-adcc88d617f6` / `plugin-eed47ff4-c38f-43b8-aea0-4f783d67270f`。两者均无 `/api/comfyui/commands/{requestId}/ack`。
- 最后一次 `/api/plugins/comfyui/static/index.html`：06:39:13.973Z，早于两次失败尝试。
- 结构化观察已写入 NDJSON 的 5 条事件（A-E，runId=`pre-fix`）。
- 原始响应：`/tmp/h3-text-only-submission-workspace.json`、`/tmp/h3-text-only-submission-workspace-2.json`。

## Verification Conclusion
根因不是远端模型或 `/prompt` 关联，而是 workspace `/run` 的 UI 命令投递/编辑器打开契约在当前 `resource_v3` 画布中断链：

1. 未传 `session_id` 时只广播，不能定向到可见 UI；即使补正确 `session_id`，也只解决“谁收到 focus”。
2. `canvas_focus` 的 `pluginOpenRequest` 没有被现有 focus handler 转成插件编辑器打开请求；v3 没有对应订阅。
3. 因此 iframe 不会取得 `hubWorkflowRequestId`，不会加载并排队 workflow，也不会回 `queued`，gateway 等待 90 秒后超时。

最小应用修补点：在 v3/workspace 适配层消费 `pluginOpenRequest`，调用 viewer fullscreen store 的 `enter(nodeId, request, presentation)`，并确保 request 被编码为 iframe 的 `hubWorkflowRequestId/hubWorkflowCommand`。

最小自动化绕行：改用 `POST /api/internal/sessions/{runtimeSessionId}/run-comfyui-workflow`。`runForRuntimeSession()` 直接编译、`queueExecutableSnapshot()` 并登记 agent batch，不经过 `dispatch()` 或 renderer ack；已有 `source_node_id` 可绕过 Agent-enabled 检查。该入口会真实排队生成，未获授权不得调用。

## Final Evidence Gate
- **Evidence Sources**: gateway 运行日志 + 两次响应 + 只读 SQLite + asar/bundled-plugin 静态代码 + 既有 18188/远端观察。
- **progress_status**: root-cause-located
- **Hypothesis Conclusions**: A 部分确认但投错会话未证实；B CONFIRMED；C/E REJECTED；D INCONCLUSIVE。
- **Post-fix Verification**: 未做。没有修改第三方 app 或业务代码，也没有再次生成。
- **Cleanup**: 临时 Debug Server（pid 52414）已停止；证据文件保留，未删除节点、workflow 或其他用户文件。
