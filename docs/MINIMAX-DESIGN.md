# MiniMax Design（第三条线）设计与运维

> 日期：2026-12-28（12-31 文档治理；2027-01-02 Design 线收官） · 状态：**验收收官** —— L1 反代与 L2
> 安装链落地、LaunchAgent `com.libtv.design-proxy` 常驻；采样覆盖图片（T2I/edit 回流复验）、视频
> （标准/fal I2V·R2V）、音频（Music 3 文生音乐 + 人声歌词两条）；IR 2K 整类按 01-02 决策退出验收
> （依赖 MiniMax 官方云端服务，代理不支持）。旧画布卡片 `/run` 已定性为 4.0.25 上游 renderer 漏接
> `openPlugin`，按 12-31 决策不打第三方补丁（WONTFIX-UPSTREAM）；模板采样覆盖见 §6
> 适用版本：MiniMax Design 4.0.24 / 远端 ComfyUI 0.49.3 × 3（10.203.3.52:8000-8002）
> 前置阅读：`MINIMAX-DESIGN-RESEARCH.md` §1（兼容调研与取证，本文不重复推导）；画布 `/run` 断链现场见同文 §2
> 从 `LibTV-DESIGN.md` §8.7 拆出（12-28）。**本文只放判据与规格；Design 的逐次实测写
> `MINIMAX-DESIGN-RESEARCH.md`，H3 的写 `LibTV-RESEARCH.md` §7，别两处都写。**

---

## 0. 定位：第三条线，不是 LibTV 的第三种形态

Design 与 LibTV 两条通路（`LibTV-DESIGN.md` §2.1）互不相干：不同的运行体（`runtime/design_proxy.py`）、
不同的状态根（`~/.hub/plugin-data/comfyui/`）、不同的门禁（安装态 `.ready`、`managedBy` marker、
桌面依赖预检）。它不做 guardian 协议、不做 history 归一化、不做产物回写、不碰云 API。
三条线放在一起的总览图见 `docs/libtv-technical-architecture.svg`（改结构或入口时同步它的标签）。

**唯一交点：三条线共用同一批 4090 与远端权重池** —— Design 提交会占掉 `shim.py` 选路时看到的
`queued`/`vram_free`（`LibTV-DESIGN.md` §11.1），反之亦然。

---

## 1. L1：把 Design 固定访问的 18188 变成本地 ComfyUI

`runtime/design_proxy.py` 把 Design 插件固定访问的 `127.0.0.1:18188` 转到
`10.203.3.52:8000-8002`。它不是 LibTV shim 的第三种运行形态，不做 guardian、history 归一化、
产物回写或云 API 转换；除 `GET /system_stats` 的 `system.argv`（`--base-directory`/`--port`，
外加两条物理链路入口互换：远端自报的另一入口 IP 一律换成当前实际在连的那个，见下）外，
HTTP 与 WebSocket 均透传，并处理插件所需 CORS/PNA。`/api` 前缀只用于内部选路与响应改写，
转发仍保留原始 `self.path`。远端会对 `Sec-Fetch-Site: cross-site` 返回 403 空响应，
因此 HTTP 与 WS 上游请求都剥离该头，浏览器侧 CORS/PNA 响应头由代理补齐。
普通请求不自动重试或故障转移；流式 `/view` 若上游提前 EOF，代理按剩余 `Content-Length`
检测截断并关闭客户端连接，响应头已发出后不再尝试补写 502。

argv 里远端自报的 IP 是它自己 `--listen` 的那一口（`10.203.3.52`），与实际所连地址一致：但若远端某天
自报的是另一条物理链路入口（`121.17.49.99`），Design 内置 agent 读到它会去探一条已关闭的链路、超时后误诊成
「代理断开」。所以 `rewrite_system_stats()` 把 `LINK_HOSTS`（`10.203.3.52` / `121.17.49.99`，同一批实例的两条
物理链路入口，业务上不区分）中「非当前 upstream host」的那个 IP 在所有 argv 字符串里替换为当前 upstream 的
host（当前就在 `10.203.3.52` 上时原样不动）。`--upstream` 指向非这两个地址（第三方）时不做任何 IP 替换，
避免拿我们的地址去换陌生地址。

`GET /system_stats` 另有就绪缓存：成功响应保存 5 s；过期后仍立即返回最后成功体并由
单飞后台任务刷新，冷启动则并发请求三台、采用首个 200 且可解析的响应（总等待预算 8 s）；
全部失败后的 5 s 退避由并发等待者共享，不串行重复抓取。
成功体原子持久化到 `~/.hub/plugin-data/comfyui/system-stats-cache.json`，进程重启后可直接
复用；版本或字段类型不合法的缓存按未命中处理。缓存的是已完成 argv 重写的响应体，
不改变 client/prompt/history 的实例亲和。
`design-up` 使用 `spawn_detached()` 独立会话启动，并在 15 s 内轮询启动后的 stats。

---

## 2. 运维入口

```bash
python3 ctl.py design-up [--prepare-only] [--upstream H:PORT ...]
python3 ctl.py design-install-service [--force] [--dry-run|--json]
python3 ctl.py design-uninstall-service [--dry-run|--json]
python3 ctl.py design-status [--json] [--plugin-dir DIR]
python3 ctl.py design-models status-all [--json]
python3 ctl.py design-models enable-all [--dry-run|--json]
python3 ctl.py design-models disable-all [--dry-run|--json]
python3 ctl.py design-models preflight-enable [--dry-run|--json]
python3 ctl.py design-models preflight-disable [--dry-run|--json]
python3 ctl.py design-down [--purge-state]
```

状态根默认 `~/.hub/plugin-data/comfyui/`，可用 `HUB_PLUGIN_DATA_DIR` 或 `--data-dir` 隔离；
自定义安装根必须在 up/down 时传同一个 `--install-dir`。`current.json` 的 `directory` 由官方
bundle 的 `version/buildId/target` 哈希计算，不能硬编码为版本号。预置只在没有真实
`current.json` 时创建；已有版本漂移或真实安装缺 `.ready` 会拒绝接管。`design-down` 只停
我方的 `design_proxy`（服务形态下先 `bootout`，见下），恢复/删除我方 `backend-state.json`；
`--purge-state` 只删带 `managedBy=libtv-local-proxy` 的 `current.json/.ready`，始终保留 `userdata/`。

**常驻形态（`design-install-service` / `design-uninstall-service`）**：与通路 2 同一个 TCC 约束 ——
launchd 起的后台进程没有「文稿文件夹」授权，直接指仓库里的 `runtime/design_proxy.py` 会
`can't open file …: Operation not permitted`，KeepAlive 于是变成每 15 s 的失败重试。所以服务跑
`<data-dir>/service/{design_proxy,shim}.py` 副本（`design_proxy.py` 会 `import shim`，两份都得在），
plist = `com.libtv.design-proxy`：RunAtLoad + KeepAlive + ThrottleInterval 15 +
`HUB_PLUGIN_DATA_DIR` 钉死；**不钉** `--data-dir/--install-dir`，安装根由 bundle 发现在运行时解析。
LaunchAgent 已加载时 `design-up` 不另起进程：18188 正常就报「由 LaunchAgent 常驻」，不在听就
`launchctl kickstart -k` 重拉那一个 job（KeepAlive 在 15 s 退避窗口里不会自己动）。
`design-install-service` 装之前先让手工起的 `design_proxy` 让位并清掉记账 pid 文件，否则 18188
绑不上端口、服务被反复重启；`design-down` 在服务已加载时先 `bootout` 再谈停进程（只 kill 会被
KeepAlive 拉回）。改了 `runtime/design_proxy.py` 或 `runtime/shim.py` 必须
`design-install-service --force`，`doctor` 的「常驻 design 副本 == 工作区」就是这条漂移判据
（**没装服务时 `doctor` 一句都不说**，第三条线不会被塞进 LibTV 体检）；
`design-uninstall-service` 只删 plist，`service/` 副本与 `design-proxy.jsonl` 保留。
进程判据是 `script_pids()`（`ps -axo` + argv[1] 完整路径前缀匹配），**不能用 `pgrep -f`**：
pgrep 用 POSIX ERE，`(?:a|b)` 会 `repetition-operator operand invalid` 编译失败 → 判据恒空。

**客户端升级时（顺序不能换）**：新版 app 的 `hub/backend-bundle.json` 三元组一变，我方预置的
`current.json` 就成了旧 bundle 的安装态 —— `doctor` 的「Design 安装态 == app bundle」转 WARN，
`design-status` 打同一行；判据与 `prepare_state()` 的拒绝闸一致（比的是 manifest 的 **target 键**，
不是 bundle 内层的 target 字段）。**升级完先别开 Design 客户端**：它对不上 bundle 就会自己去装那个
889 MB 真后端，而真后端要绑的正是 18188，跟常驻服务撞上后两边都不健康。顺序是
`design-down --purge-state`（只删 `managedBy=libtv-local-proxy` 的 `current.json/.ready`，
官方安装态一律不碰）→ `design-up`（按新 bundle 重新预置）→ `design-models status-all` 看 28 个
pins 漂没漂（漂了就是要从新包重取 graph SHA，`enable-all` 对未知官方图哈希是拒绝覆盖）→
`design-install-service --force` → 全部 `tests/test_*.py` + `doctor`。升级前先存基线：
`vendor/design-4.0.24/`（app 的 `backend-bundle.json` + 状态根的
`backend_current / backend-state / featured-workflow-installs / model-paths / router-routes`
+ `SHA256SUMS`；`vendor/` 已 gitignore，不进仓库）。`design-status --plugin-dir` 可以指向另一份
app 的 `bundled-plugins/comfyui`，不装也能先把三元组读出来比一遍。
端口真被抢也不会静默：`design_proxy.py` 绑不上 18188 会落一条 `bind_failed` **error** 事件再退出，
launchd 每 15 s 重试 → `ctl tail --src design --level warn` 一眼可见（只往 stderr 打就等于假装活着）。

事件流为 `<data-dir>/design-proxy.jsonl`，stdout/stderr 为 `design-proxy.out.log`。
生成台账为 `<data-dir>/design-generations.jsonl`（0600，同目录的 `submit`/`finish` 两类行，见下面四段视图），
它是「同类实测」预算与 ③ 收线终点的来源，不是任务状态机——Design 侧仍然没有 attempt 台账。
client/prompt/file/name 亲和及轮询位置原子持久化到 `<data-dir>/router-routes.json`（0600），
代理重启后恢复；上游 `host:port` 列表变化时旧映射整份作废。`/queue` 在多上游时由代理并发查询并
合并 `queue_running` / `queue_pending`（0.5 s 单飞缓存）；`POST /prompt` 200 会推进 queue epoch，
提交前的缓存立即失效，提交前开始的旧 fan-out 也不能跨世代回填。任一上游不可用就返回 502，而不是给出
可能漏掉任务的残缺队列；`/history/{prompt_id}` 仍按精确亲和转发。三台远端的 input/output 目录虽由
当前部署共享，Mac gateway 暂存的 `<hub-data>/userdata/input` 却不会自动出现在远端：`/prompt` 选定
上游后，代理会检查 `LoadImage` / `LoadVideo` / `LoadAudio` 的输入引用，缺失时从本机输入目录流式补传
到**本次选中的上游**并记录 input 亲和。只接受该目录内的普通文件，忽略 output/temp、绝对路径与 `..`；
这不是三实例全量 fan-out，换非共享远端目录时已有 output 的跨实例读取仍需另做同步。
**客户端还有独立并发闸**：4.0.25 gateway 的 `LOCAL_TASK_LIMIT=2`，本地任务最多两个执行槽，第三个
在 gateway 队列等待；代理的三实例容量不能突破这个常量。`SharedComputeCapacityAdapter` 把 H3、Qwen
等所有本地模型统一归入 `local-processing`，所以**不是每个模型各 2 槽**；canvas 与 agent（日志
`source=frontend/agent`）共用同一容量组，云端模型才按各自 model/resource 限额分组。未 patch 第三方时，
Design 单客户端的承诺是 **2 个并行 + 后续排队**，第三张 4090 可服务 H3 通路，不代表 Design 能同时跑 3 个。

### TUI 的 Design 四段视图（`ctl tui` 按 `f` 那一屏）

开发前的原型在 `docs/Design-TUI-PROTOTYPE.html`（四屏 mock + `[现]/[帧]/[账]` 证据标注），它是 as-designed，
本节才是判据的单一出处。

LibTV 的五段（`LibTV-DESIGN.md` §8.6.1）在第三条线上不能用：Design **没有 attempt 台账、没有托管启动段、
也没有「入库」信号**，所以这一段是**观察层从事件流现推**的四段，判据只在 `ctl.design_stage_state()` 一处
（`design_stage_lines` 排版、`design_stage_json` 序列化、`snapshot --json` 的 `design_stage` 块同源）。

| 段 | 起点 → 终点（常规边界来自 `http.request`；编译前失败另见 gateway 例外） | 说明 |
| --- | --- | --- |
| ① 会话素材 | 链式会话起点 → 最后一次 `/upload/image` 尝试 | 起点沿 `/upload*` + `/object_info` 往回串，间隔 > `DSEG_START_GAP`(120 s) 就断；静态资源与 `/system_stats` 不算，免得把浏览时间算进 ① |
| ② 会话提交 | → `POST /prompt 2xx`；或 gateway 的编译前失败/结束 | 失败上传也算 ① 的终点（卡在这段的证据就在 ① 里）；gateway 已接单但未到 `/prompt` 时，① 标 `边界未知`、② 标进行中/失败，③④ 等待 |
| ③ 远端执行 | 提交 → **远端收线帧**（台账里的 `generation.finish`）→ gateway `provider.status=computed` → 第一个 `/view 2xx`，按可得性依次回退 | 收线帧 = `executing:{node:null}`，才是「远端真算完」；`/history 2xx` 只当活性证据，**不是终点**。现网多次没有 `finish`，可用 gateway 的 `computed` 收 ③；两者都没有才退回 `/view`，不能把缺少 `finish` 本身当成故障 |
| ④ 产物回传 | 第一个 `/view` → 最后一个 `/view` | `el` = 各 `/view` 的 `durationMs` **求和**（真传输秒数），`span` 另存两路相隔 |

- **gateway 观测（例外源也是任务身份源）**：读取最近两个 `~/Library/Application Support/@hilo/desktop/logs/gateway/gateway-*.log`
  （测试设置 `H3_LOG_DIR` 时改读 `$H3_LOG_DIR/gateway/`），只解析 `[generation-diagnostic]` 里的
  `provider.submit.begin` / `comfy.compile.begin` / `comfy.submit.begin` / `comfy.failed` /
  `provider.submit.end` / `provider.status` 与 `[task] failed`，普通 HTTP 行不进缓存。每次 begin 按
  `task_id + submission_id` 独立成记录；`provider.submit.end.accepted` 的 `provider_task_id` 就是
  proxy 的 `prompt_id`，后续 `provider.status` 必须同时匹配 `task_id + provider_task_id`，避免同 task
  重试把别的 attempt 状态接过来。只有尚未交出 `/prompt` 的记录才走 gateway 专属 ② 屏；其预算是
  `DESIGN_GATEWAY_BUDGET`（p50 12 s / max 60 s，包含内嵌前端初始化与编译，**不能**套用纯 HTTP 的 1/4 s），
  JSON 给 `preflight=true` 与 `gateway{phase,code,message,…}`。
- **并发任务目录与切换**：`design_task_entries()` 按 `prompt_id`（其次 gateway `task_id/submission_id`）
  合并所有 `/prompt` 与 gateway begin，默认选中最新一次；`s['design_select']`、`snapshot --task` 与
  `tui --task` 接受完整 id 或前缀。TUI 在 Design 屏按 `[` 看更新任务、`]` 看更旧任务并循环；主四段只画
  选中任务，任务行显示 `i/N`，其他任务只摘要仍在跑或近 30 min 内 ERR/WARN 的项。`design_stage_json()`
  同步给 `task_key/task_id/prompt_id/tasks[]`，每项含选中标记、级别、判断、活性与 gateway 状态。
  任务目录从 gateway `provider.submit.begin` 或 proxy `/prompt` 起算；第三个任务在拿到客户端执行槽前的
  `generation-queue` 等待没有这些事件，因此**不伪造第三个四段任务，也不另加客户端排队屏**（2026-12-31
  真实双任务 + 排队验证后收口）。
- **每个任务的证据边界**：上传按「上一次同 upstream `/prompt` 之后、本次 `/prompt` 之前」切分；
  `/history/{prompt_id}`、带 id 的远端帧与 `/view` 只归匹配任务。较早任务遇到下一个同 upstream
  `/prompt` 后，不再吃后面的裸 `/history`、无 id `/view` 或通用错误。同 upstream 两个任务的 gateway
  存活区间重叠（缺终态时保守按开始时间相差 ≤ `DSEG_LIVE`）时，裸 `/history` 与无 id `/view` 一律视为
  **不可归属**；若已有 `computed`/收线结论，④ 标 `边界未知`，不得猜给其中一个任务。
- **`/view` 精确归因（需新版 proxy 运行副本）**：`design_proxy` 从 `/history` 响应学习
  `(type, subfolder, filename) → prompt_id`，只存内存、不进路由持久化文件；同一名对应多个 prompt
  或身份不足时返回空 id。随后 `/view` 的 `http.request` 增加 `data.prompt_id`，转发、选路和响应不变。
  旧运行副本没有这个字段时，ctl 按上一条保守处理；`doctor` 的副本一致性是漂移判据。
- 占位词汇与五段屏完全同一套，**不许自造**：`█/░`（已用 / 等待或边界未知）、`▓`×12（已超该段 p50）、
  `─`×12 只属于 LibTV ①（复用 runtime）；未走到的段画 `░░░░░░░░░░░░  等待`。
- 列对齐按**显示宽度**（`ctl.cells/pad/cut`，CJK=2）：四段屏与五段屏的条形起点都在第 12 格、说明列起点都在第 48 格。
  五段屏原先用 `{tail:<22}` 按字符数补齐，遇到「边界未知（并入下一段）」这类全角尾串会整体右移两格，已改成
  `pad(cut(tail, SEG_TAIL, ellipsis=False), SEG_TAIL)`；`tests/test_ctl_observability.py` 断言两个屏各自四/五行同列且互相同列。
- ③ 的活性：有远端帧就只认帧（`remote.*`），没帧才退到 `history` 轮询速率：`polls_rate > 0.2/s` 只证明
  **没被放弃**，不证明在算（与通路 1 同一条禁令）。`DSEG_QUEUE`(30 s) 用来区分「多半在排队」与「已在出图量级」；
  没帧时措辞必须承认「浏览器那条 WS 上没读到，或它已经断」。
- 预算默认是**内置经验**（`DESIGN_BUDGET`，③ 借同集群 LibTV cohort 的实测跨度），屏上标「内置经验…（借同集群 LibTV 实测）」；
  台账里同签名凑满 3 次后 ③ 换成**同类实测** p50/p90（见下），JSON `budget_source="cohort"`。
- 措辞红线：终点写「产物已回传（/view ×N，传了 …s）」，**不写「已交付」**——Design 没有 LibTV 式入库信号。
  `bind_failed` 或 `managedBy` 非我方 → 反代不健康：四段一律灰、不判段，先修反代。
- `[帧]`（已落地）：`_ws_tunnel` 在**上游→浏览器**那一向的 `pump` 上挂只读旁路，复用 `shim._ws_note()`
  （共用件只有一份：转写字节一个不改、`sendall` 之后才顺路读、不发控制帧、不轮询 `/queue`、不进亲和表）。
  归属 = `GEN_ACTIVE` ∪ `GEN_ATTR`（`design_proxy._Mine`）：只有我方 `POST /prompt` 换到的 `prompt_id` 才算我们的；
  真 ComfyUI 的 `status` 帧**不带 prompt_id**（它是「这台卡前排了几路」）→ 落在会话窗口里就用，别因没身份就丢。
  收线不等于归属结束：`_gen_finish` 把该 id 挪进 `GEN_ATTR`（TTL 600 s、上限 64）——立刻删掉会把同块里紧接着的
  `status`/迟到帧当成别人 job 的丢掉（实测就是少了那条 `remote.status`）。
  没有数据目录（裸 Router / 测试）时**干脆不旁路**：没台账就没归属，不归属的帧会把别人 job 的进度算到我们头上。
- `[账]`（已落地）：`<data-dir>/design-generations.jsonl`（0600，>256 KiB 截尾留 64 KiB）两类行——
  `submit`（`promptId/at/upstream/sig`）与 `finish`（`phase=executed|error/remote_s/samples/node/err`）。
  `sig` = `shim.workflow_signature`（class_type 集合 + 模型名输入，**不含提示词**），与通路 1 同一条「同流同卡」判据。
  记账发生在 `_send_response` **之后** → 观察不许拖慢转发（代价：读台账/事件要轮询等待，测试就是这么写的）。
  已知边界：旧实现若在上游 200 后回写时遇到 gateway 断开，`client.disconnected` 会提前 return，
  submit 行与自动探针都不会建立；2026-12-31 H3 图片编辑即因此只有 gateway failed，而远端 pid 可从
  `router-routes.json` 找回并经 history 补证（同一次 task 的两个 attempt 各复现一遍，两次都拿到远端
  success）。现已让断开分支与正常路径共用 `_note_prompt_submission()`，此时也会落 submit、保留
  GEN_ACTIVE 并启动探针，`client.disconnected.data` 带 `prompt_id/sig`；回归测试模拟 `_send_response`
  抛 BrokenPipe，并已随 `design-install-service` 部署到常驻 service。01-02 收官前补了真跑对照：
  Music 3 首跑（`6840623f-…`）走正常路径，`prompt.submitted` 在响应之后落账、探针随即建立，全程无
  `client.disconnected` —— **正常路径已真跑实证；断管分支本身仍只有回归覆盖**。
  这只修观察链：不解决素材补传耗时、gateway 60 s 超时或画布不回流，也不会补上事故当时缺的 submit 行。
  素材暂存另有两处改动（2026-12-31，已随 `design-install-service --force` 部署）：HEAD/上传的 300 s
  单步超时换成 `MEDIA_STAGE_TIMEOUT=45` s 的**整段**预算（HEAD 与每次上传只取剩余预算，不是每步各 45 s，
  否则两段能叠到 90 s 又顶穿 gateway 60 s），超时返回 **504**（其他上游错误仍 502），不再静默拖过 gateway 60 s；
  代理自己判定的失败改回 JSON envelope `{error:{type,status_code,message},node_errors:{}}`（`_send_error_json`），
  不再用 `send_error` 的 HTML 页——gateway 会把它降级成 `PROVIDER_OUTCOME_UNKNOWN: Unexpected token '<'`；
  `_stage_prompt_media` 在每个 ref 上记录 `head_ms/upload_ms/action/bytes` 并入 `prompt.media.data`
  的 `ms/refs`，失败落 warn 级 `prompt.media.failed`（带 `error`）后按原路径返回 504。常规路径成功时
  `prompt.media` 字段只增不改，失败事件是新增项，已有 `prompt.media` 消费者不受影响。
- **`prompt.media` 带连接键 `sig` + `client_id`**（`sig = shim.workflow_signature(request_json)`，与那次
  `POST /prompt` 的 `http.request.sig` 同源；此刻还没转发，拿不到 `prompt_id`）。观察层的 ① 会话素材：
  客户端侧没有 `/upload/image` 可对（素材是反代自己 PUT 的）时，边界取这条事件、时长取它的 `ms`
  ——那是反代自己量的秒数，与 ④ 的 `durationMs` 同类，所以 6.3 s 这类短暂存也照实画，不再退回「边界未知」；
  `sig` 对不上就不认领（退回原判定）。客户端真自己传了图（有 `/upload`）时仍以那条为准。
  当前 ctl 仍不把 `router-routes.json` 的持久映射自动并入 gateway task，所以历史上的
  `failed/timeout` 不等于“确定未入队/未执行”；不得手改台账冒充常规 submit。
  `ctl.py` 侧：同 `sig` 且 `phase=="executed"` 的 `remote_s` 排序成 cohort，满 3 条才把 ③ 的 p50/p90 换成实测
  （就近秩：p50=`same[n//2]`、p90=`same[ceil(0.9n)-1]`，只有 3 条时 p90 就是最大值，别拿中位数冒充上界）。
  `ctl.py` 侧的归属硬规则（2026-12-31 修）：只有 gateway 侧证据、反代没有这次 `POST /prompt` 的条目一律走
  `design_gateway_stage_state()`，**不许**回退成「窗口里最近一次 /prompt」；无 `prompt_id` 且无 `upstream`
  的 `upstream.error` 超过 `DSEG_LIVE` 就不归这次；这次提交以 4xx 收尾时失败时刻即 `terminal_at`
  （没有产物 ≠ 还在跑）。三者缺一就会把两小时前的失败画成「正在跟的这次 · 已用 150m」，③ 在这种情况下
  画「边界未知」而不是「等待」。
- **compile 期静态件本地缓存**：两类「地址即内容」的 GET 命中即从内存回，不再占远端的时间窗 ——
  `/extensions/*`、`/scripts/*`（跟着远端安装走），以及 `/api/global_subgraphs/<≥16 位 hex>`
  （URL 里就是内容 sha256，变了自然换键，无需失效逻辑；一次 compile 能拉上百个，是量最大的一类）。
  判据只有「同实例同 path、200、`Content-Encoding` 为空或 identity、体积 ≤ 4 MiB、未过 6 h TTL、
  无 query」；`/api/*` 其余端点（依 userdata 变）与 `/view`（产物）永不缓存；不带哈希的
  `/api/global_subgraphs` 列表也不缓存。上限 128 MiB / 4096 条，LRU 淘汰；缓存键是
  `(实例, 完整 path)`——不同实例扩展集可能不同，且 `/x` 与 `/api/x` 是上游两条路，不能共槽。
  为拿到确定字节，缓存类路径向上游**不发** `Accept-Encoding`；带编码的响应一律不缓存。
  可观测：`http.request` 上带 `cache:"hit"|"miss"`，另有 60 s 至多一条 `static.cache`
  （`hits/misses/stores/evictions/entries/bytes`）。失效只靠 TTL 与进程重启 —— 远端装了什么
  变了，bundle drift 会先报，重启即清空。**404 不缓存**（subgraph 的 404 可能是刚上传、
  远端还没落盘，负缓存会把本来能成的 compile 打死）。实测：真实请求序列 65 条 17.30 s → 3.82 s，
  200 的 47 条单条 1 ms，残差全是 18 条必走的 404（见 RESEARCH §2）。
- 这次提交以 4xx 收尾（`missing_node_type`、`image too large`…）→ **② 就是终点**：状态 `fail`（`✗`）、主角停在
  ②、③④ 保持「等待」。以前 ② 画成「进行中」，等于让一次已被拒的提交一直占着「正在跟的这次」。
- `doctor` 的「常驻 design 副本 == 工作区」只比 sha，看不见**副本已同步但进程没重载**（pid 21836→73129 那次就是靠
  文件 sha 才发现的）。补判据 `design_runtime_staleness()`：状态根副本 mtime 晚于进程起始时刻（`ps -o etime=` 解析，
  macOS 没有 `etimes`；留 2 s 容差 —— `design-install-service` 是先拷后 bootstrap，正常顺序下副本必然更旧）→ WARN，
  处置写 `launchctl kickstart -k <domain>/com.libtv.design-proxy`（只差重载，不必重写副本）。判运行体永远看
  pid 起始时刻与副本 mtime 的先后，别只信 sha。
- `design-install-service` 的就绪判据分两份（**别合并**）：`design_ready_check` 服务手工 `design-up`
  （进程是我方 spawn，15 s 必开端口），`design_service_ready_check` 服务 bootstrap 之后 —— plist 的
  `KeepAlive` 退避正好 15 s，而 `bootout` 刚杀的旧进程可能还占着端口，新进程第一次 bind 会失败且 launchd
  在退避里不会自己再试；单次 15 s 探测会把「马上就来」判成失败（真实发生过：`--force` exit 1、服务随后起来）。
  所以等到 `DESIGN_READY_TIMEOUT=45 s`（两个退避周期），并在 `DESIGN_KICK_AFTER=15 s` 仍无端口时补一次
  `kickstart -k`；那一刻若 job 已不在 launchd 里，就是没起来，立刻失败而不干等。两路都复用
  `design_argv_check`（`/system_stats` 必须是我方反代且 `base-directory` 已改写）。
- `backend-state.json` 的 `pid` 是**进程启动时**自己写的记录值，不是现役判定：反代被 kill 却没走
  `restore-state`、或 `prepare-state` 先写过，文件就留着上个 pid（`design-status` 曾出现
  `backend-state pid=21831` 而现役 21836）。现役一律看 `design_proxy_pids()`；不一致时**打印的就是现役 pid**，
  过期的记录值只放在括号里交代来历：`backend-state: 现役 pid=73129（文件记录 21836 已过期；反代启动时才重写）`；
  `design_summary()["stateStale"]`、`design-status --json` 与 TUI 的 `backend` 行同样标注。
- 共用的 `shim._ws_note(chunk, st, emit=None, stats=…)`：Design 传 `emit=ev, stats=None`——**不许**写通路 1 的
  `STATS`（两条通路的计数器互相污染，③ 段的 `remote_value` 会变成别人的 job）。`stats` 缺省用哨兵对象、调用时
  才解析成 `STATS`（测试会整体换掉那个字典，把默认值写在 `def` 上就会指向旧的那份）。
- `[帧]` 的第二条源（已落地）：`design_proxy.probe_generation()` 在 `POST /prompt` 成功后复用
  `shim._progress_probe()`（同一条规矩：握手后一个字节不发、不进亲和表、不重连、
  寿命/空闲/并发都有硬上限），只是换口与换落笔处——`prefix="h3d-probe"`、`via="design-probe"`、
  `emit=ev`、`stats=None`、`mine={prompt_id: True}`、`on_frame=_gen_frame`。
  于是浏览器那条 WS 一断（换页、关标签、Design 自己收流），③ 仍有采样与收线帧；
  两条源都调 `_gen_finish`，但 `GEN_ACTIVE` 的 pop 在锁里 → **台账只落一行 `finish`**，帧事件会重复但归属不重复。
- **浏览器那条 WS 常常挂在与图不同的上游**：12-31 两次真跑都是如此（图在 8000 而浏览器流在 8002、
  图在 8002 而浏览器流在 8001）。隧道旁路结构上就收不到我们这次的帧 → 提交后自开探针是**必需件**，
  不是「浏览器那条断了才用」的兜底。
- 远端在执行期间**只推 `status`**，不推 `progress`/`executing`（12-31 两次真跑实测）：一次图像
  探针收线 `bytes=702 frames=5 secs=330.7`、一次视频 `bytes=0 frames=0 secs=300.3`，全程事件只有
  提交后那几条 `remote.status`（`queue_remaining`）。真在推采样进度的话字节数是几十 KB 量级。
  → ③ 段在 Design 这条线上可得的证据就是 `queue_remaining`，`rsamp`/`rnode`/`done_at` 必然为空，
  **别把它当成探针坏了**。读 `ws.probe_closed` 时注意 `bytes`/`frames` 只数握手 101 之后 recv 循环里的帧，
  **不含**紧跟在 101 响应尾巴上一起到达的首帧（首帧恰好就是那条 `status`）。
- 客户端取消**不是**上游故障：内嵌前端边跑边拉 `/api/view` 预览，重渲染时中断在途下载 →
  反代写 `wfile` 得到 `EPIPE`/`ECONNRESET`。上游那条连接每个请求都新建、小请求头不可能 EPIPE，
  读上游只会 EOF / `RemoteDisconnected`，所以这类断管一律记 **`client.disconnected`（info）**，
  不再混进 `upstream.error`。混在一起会把一次完全成功的生成染成 ERR（12-31 那次 11 条就是）。
  回归 = `tests/test_design_proxy.py::test_client_abort_on_view_is_not_an_upstream_error`
  （上游慢慢灌 + 客户端 RST；一次性写完会撞进内核收发缓存，测不到取消那条路径）。
- 同理，`GET /queue` 的三实例 fanout **不是生成链路的一环**：它是 gateway 的聚合活性检查
  （每 ~2.5 s 一次），任一台抖动超时就记一条 `upstream.error{path:"/queue"}`——data 无
  `upstream`/`prompt_id` 字段（实例名只在 err 字符串里），且整体返回 502。01-02 真跑实测
  把走 8001 的成功 Music 3 生成染成 ERR。观察层对它**不归任何一次提交**；
  回归 = `tests/test_ctl_observability.py::test_design_queue_fanout_error_never_stains_a_generation`
  （同测试里带 upstream 的生成链路 `upstream.error` 仍照旧归属，防规则扩大化）。
- 没有 `/prompt`/`upload` 时仍可能有 gateway 编译前任务，两种「没有 attempt」必须分开：前者显示 ② 的
  gateway 进度或失败，后者才说「没有正在跟的这次」。四态、编译前例外、同卡并发切换与旧任务右边界由
  合成事件覆盖（`test_design_stage_covers_the_four_states`、
  `test_design_gateway_preprompt_failure_replaces_an_old_prompt`、
  `test_design_concurrent_tasks_are_independent_and_selectable`、
  `test_design_older_task_stops_before_the_next_prompt`）；proxy 侧另有 `/queue` 三实例合并、同名冲突
  与 HTTP 往返 `/view` 归因测试。真实双任务日志另验默认选中新任务、`--task` 选回旧失败任务，以及
  JSON `tasks[]`；修复后的真实 2 并行 + 第 3 个排队见 RESEARCH §2026-12-31 第六次。

---

## 3. L2：28 个官方 template 的版本表

L2 入口使用独立的 `featured-workflow-installs.json` 映射，不覆盖用户已导入的 turbo 图。
`DESIGN_VARIANTS` 是 **28 个官方 template** 的版本表：`H3_VARIANTS` 为 15 个视频图（满血、
轻量、两种 IR 2K、fal LoRA，各含 T2V/I2V/R2V），`MEDIA_VARIANTS` 为 12 个图片图和
1 个 Music 3 音频图。每行固定官方 canonical graph SHA、注册源 SHA、本地文件名、根 widget 数
以及是否替换 loader。`enable-all` 先完整预检全部派生和冲突再落盘，任一未知图或冲突都不写入。
CLI 统一为 `design-models`，只有 `status-all/enable-all/disable-all/preflight-*`，
不保留单 I2V 特殊命令或旧命令别名。

H3 视频派生替换 subgraph 中唯一的 UNET/CLIP loader：BF16 fl2va/ref2va 与 BF16 CLIP 改为远端
实有的 int8/NVFP4 名称，已经是 int8/NVFP4 的图保持不变；普通图根 widgets 为 5 个，IR 2K 为
4 个。图片/音频的官方 loader 名与远端一致，`swapLoaders=false`，图原样保留；没有 subgraph 的
图片编辑图允许 `rootWidgets=null`。`graph_sha256` 记派生图哈希，installs 的
`source_sha256` 记注册能力要求的官方 raw template SHA，二者不能混用。`disable-all` 只删除
本实现拥有的 28 个 template 映射并保留工作流文件；已有同路径异内容文件、未知官方图哈希或
映射到其他 local id 时拒绝覆盖。IR 2K 图还保留官方 `MinimaxH3PromptExpandNode` /
`MinimaxH3VideoEnhancementNode`；`status-all` 的 `ready` 只判桌面安装与模型依赖，不判这些远端
class 是否存在。01-02 决策：这两类节点依赖 MiniMax 官方云端服务，代理不支持，**IR 2K 整类退出
验收范围**（提示口径与实际阻塞证据见 §6）。

---

## 4. 桌面依赖预检（marker 不是真权重）

`enable-all` 只代表 **installed**；网关另查各 template 的 `modelDependencies`。
`preflight-enable` 在 `<data-dir>/h3-preflight-models/` 为 `DESIGN_ALL_DEPENDENCIES` 中的
26 个唯一依赖补齐带 marker 的最小合法 safetensors（1 个 F32 张量、4 字节数据），并把该目录加入
`model-paths.json` 的 `directories`；原配置备份为 `model-paths.json.libtv-h3-preflight-backup`。
它不是真实权重，只通过桌面存在/完整性检查；实际执行仍由远端提供模型。fal LoRA 不使用 marker；
2026-12-28 已把真实 LoRA 放入 `<data-dir>/h3-preflight-models/loras/` 供桌面扫描。
`preflight-disable` 只删除带本实现 marker 的文件，同名真实文件（含 LoRA）保留；
不会改动 `activeDirectory`。

---

## 5. 状态与权重口径

**当前状态以命令现查，不在文档里记 PID / 请求数 / 磁盘余量**：

```bash
python3 ctl.py design-status --json       # 18188、服务副本漂移、bundle 与安装态
python3 ctl.py design-models status-all   # 28 个官方变体的哈希、安装、selectable、ready
```

最近一次完整核对为 2027-01-02：28/28 mapped、mappingValid、graphMatches、installed、selectable、ready，
桌面预检 `configured=True missing=0`；远端权重按安装图口径 28/28 齐全（12-29 补齐 4 个 BF16 后未再漂移）。
服务自 12-29 起由 LaunchAgent `com.libtv.design-proxy` 常驻，进程与交接细节见 RESEARCH §2。
`ready` 只证明安装与桌面依赖齐全，**不证明该图已完成采样**；远端权重齐全也不等于本地预检通过。
收官后 `status-all` 仍是升级/漂移判据（bundle 三元组、pins），但不再作为采样进度依据——采样边界以 §6 为准。

**注册表口径（4.0.25 复检）**：`hub/backend-bundle.json` 与 4.0.24 基线一致；客户端缓存
`~/.hub/plugin-data/comfyui/local-models-config-cache-v3.json` 当时为 29 条 = 28 个官方变体 +
1 条不展示的测试模板 `hub-sd15-text-to-image`。注册表的 `template_sha256` 是 CDN 模板文件本体，
与我方 `officialSha256` **不是同一坐标系**，别拿它判漂移。逐次 diff 见 RESEARCH §2。

**权重与预检的两个不同根**：远端三台共享 `C:\Users\Lenovo\ComfyUI-Shared\models\`，而 Design 桌面依赖检查扫的是
Mac 本地 `<data-dir>/h3-preflight-models/`（如 `loras/`）。只把文件放到远端，gateway 不会变 ready；
写入本地缺失文件后，网关的缺失结果还有数秒缓存。本地 marker 只代表预检，不代表远端可采样。

核对远端权重必须看安装图 `widgets_values` 派生的 loader 名；**不要**拿 `properties.models[].name` + HF URL
判断，那是官方原始名与桌面下载元数据，不是提交给上游的名字。12-29 按此口径补齐 4 个 BF16 文件后
三台 28/28 可见；具体文件、sha、体积与当时缺口见 RESEARCH §1.6。

---

## 6. 生成链验证到哪一步

本节只保留**验证边界**；逐次 requestId、prompt_id、sha 与现场日志都在 RESEARCH §2。

| 路径 | 结论 | 不能外推成什么 |
| --- | --- | --- |
| internal direct T2V（12-28） | `/prompt` → 远端 success → `/view` → v3 画布 MP4/视频节点物化，全链已验证 | 不证明画布卡片 `/run` 的 gateway ack 已通，也不覆盖 I2V/R2V/LoRA |
| 经 18188 的两次完整生成（12-29） | 代理侧 `POST /prompt` → `/history` → `/view` 200，曾被 `backend.begin` 拦下的 client 也已继续 | 与旧 `/run` 的 gateway requestId/ack 不是同一条链，不能据此判 `/run` 验收通过 |
| 4.0.25 画布 Qwen Turbo T2I（12-29） | 我方明确点击提交箭头，`/prompt` → `/view` → PNG 进入项目 `assets/` 与 `store/`；画布提交可达 `/prompt` 已确证 | 仅限该图片模板；不代表所有模板或旧 `/run` 链 |
| BF16 满血 T2I（12-29） | 实际采样成功，证明新补的 BF16 权重可用，不只是 `/object_info` 可见 | 不代表 BF16 turbo、其他图片/音频模板都已采样 |
| 12-31 图像/视频真跑 | 验证 WS 旁路、独立探针与四段观察链；三次台账均无 `finish`，③ 仍走首个 `/view` 回退 | 不扩大上述模板采样矩阵 |
| 12-31 旧卡片 `/run` 复核 | 已确证断在 Design 4.0.25 renderer：gateway 发 `openPlugin/pluginOpenRequest` 并等 90 s ack，但 renderer 未消费 `openPlugin`；与 18188 反代无关。决定不改第三方，状态 WONTFIX-UPSTREAM | 不能宣称 `/run` 已修复；也不能把它等同于聊天/internal 入口或普通模板提交 |
| 12-31 完整可测矩阵 | BF16 turbo T2I、标准 I2V/R2V、fal T2V/I2V/R2V、图片＋视频混合均真实 success，并核对 history 的实际 loader/LoRA/素材、store 校验和与 assets；排队取消、运行态取消及真实 `provider_running` 取消均到 `cancelled`。queue 单上游失败整体 502 由合成回归与隔离 closed-port 黑盒验证覆盖，逐项 task/pid 见 RESEARCH §2 | fal 卡片名里的 BF16 不代表实际 UNET 是 BF16；修复前的首跑误判与 queue epoch 后 I2V/R2V 全新首跑的单次通过见下；未采样模板仍不能外推 |
| 12-31 IR 2K T2V 首跑 | 唯一一次真实提交在 8002 `POST /prompt` 400：缺 `MinimaxH3PromptExpandNode`（`105:119`），无 prompt_id、未入队、无产物；三台也都没有 `MinimaxH3VideoEnhancementNode`。**01-02 决策：整类退出验收范围**——两节点依赖 MiniMax 官方云端服务，代理不支持，不再重复提交复测；提示口径见「仍未验证」节 | 只证明 int8 T2V 被远端节点能力阻断；其余五个 IR 2K 变体未提交（静态同含两类节点），按决策也不再采样 |
| 12-31 H3 图片编辑首跑 | `tsk_d6bbd21921d5` 的素材补传超过 gateway 60 s，gateway 对两个 attempt 都先判 `PROVIDER_OUTCOME_UNKNOWN`；代理随后仍分别提交到 8001（`9976f004…` → `Local H3_00035_.png`）和 8000（`94747342…` → `Local H3_00036_.png`），两次远端 success、都是 2048×2048，经 18188 `/view` 哈希一致。项目里 `深蓝围巾编辑结果.png` 与 8000 那次输出字节相同，但 `source="import"`、`task_id=null`（人工导入），task 仍 `failed`、预留版本无 `resource_versions` 行、画布成员未接收 | 只证明该图的远端执行与代理亲和下载成功，**不证明 gateway 任务或画布物化成功**；旧副本两次都因响应断管漏掉 submit 台账/自动探针（记账修复已部署，真实断管未复验），不能把 gateway timeout 当成确定未入队 |
| 01-02 H3 图片编辑画布回流复验 | `tsk_745fd0215479`（capability `generate_image:local:minimax-h3-image-edit`）：素材 staging 仅 ~1 s（media.begin→staged），compile 24 s，submit.end → computed → collect，产物物化且画布接收（`深灰背景结果.png`）；同轮 `tsk_c1ef21554975` 亦 succeeded。此前两次「素材补传超 60 s」未再现 | 只覆盖该工作流在该项目的回流一次成功；不证明旧 gateway timeout 根因已消除（当时是否记账断管仍未复验），其余 edit 变体仍未采样 |
| 01-02 Music 3 人声+歌词分支 | 同会话追加「女声流行短歌，带歌词『夏天的风，吹过海边』」→ `tsk_a442c1f6ad38` / prompt `0459df92-…` 走 **8000**（同 sig `c8c7a053de7ad657`），compile ~6 s（热缓存），提交 → queue 1→0 → `/view` 200 仅 **~31 s**；四段判据 OK（d2 6.3 s / d3 29.3 s / d4 1.3 s）；GUI《夏天的风·女声流行短歌》~20 s、含核心歌词落画布「音乐 2」 | 人声分支一条样本；不能外推长时长、多段歌词或音频编辑行为 |
| 01-02 Music 3 音频（28 变体里最后一个整类未测） | 自然语言入口（agent 自选模板）→ compile → `POST /prompt` 200（`6840623f-…`，走 8001）→ 探针 `remote.status` queue 1→0 → `/view` 200 带 prompt_id，全程 ~111 s；GUI「生成音乐/处理媒体」双完成，产物 29.99 s 无人声钢琴曲（Music 3 原始 24.4 s 调速到 30 s）落当前项目。附带修掉 `/queue` fanout 染色误报（§2）。gateway 侧 `tsk_8add80d304d8`（capability `generate_music:local:minimax-music3-fp16`）完整轨迹：submit.end → comfy.query.failed（即 /queue fanout 那次）→ computed → collect.begin/end，画布回流成立。**01-02 收官口径：本表即验收边界**——已采样类别按行内结论收口，未列出的变体/分支是同类外推、不再逐模板补采样（IR 2K 按决策退出除外，见上） | 音频整类已达闭环（文生音乐 + 人声歌词两条），超长时长与音频编辑未采样；不能外推到全部音频模板行为 |

**仍未验证 / 不再作为我方修复项**：

- 旧画布卡片 `/run` → workflow `/run` → gateway ack 是**上游 4.0.25 协议断链**，已按用户决策明确
  不 patch 第三方；它不是我方 proxy 的待修项，也不表示「所有画布提交都到不了 `/prompt`」。
  证据与升级后的复查方法见 RESEARCH §2 末节。
- IR 2K：**按决策整类退出验收范围（01-02）**。12-31 int8 T2V 真实首跑被远端缺失的官方扩写/增强节点
  挡在 `/prompt`（400 `missing_node_type`，台账见 RESEARCH §2），其余五图静态含同类节点；两节点明确
  依赖 MiniMax 官方云端服务，代理线**不支持**——不改写绕过、不做本地直出降级冒充 IR 2K，也不再
  重复提交复测。对用户的提示口径：「IR 2K 依赖 MiniMax 官方云端服务，本代理不支持，非故障」。
  H3 图片编辑在 01-02 复验中已取得远端成功 + 画布回流（`tsk_745fd0215479`，素材 staging
  仅 ~1 s；此前两次超 60 s 的「provider timeout 而远端照跑」形状未再现，但根因未证伪）。
  音频已有 01-02 文生音乐 + 人声歌词两条闭环（见 §6 Music 3 两行）；收官后其余图片 edit、
  超长时长与未列变体按同类外推处理，不再逐模板补采样；
  多编辑器/多 client 的状态一致性也不在当前承诺内。本地 `ready` 与远端权重齐全不能代替真跑，
  也不能证明远端存在模板所需的全部自定义节点。
- fal I2V/R2V 在修复前的首次提交均 `/prompt` 200、远端继续执行，却被 gateway 以 “no longer has
  this task in its queue or history” 判失败；同一 task 重试后成功。R2V 已证实命中提交前的 0.5 s
  缓存；I2V 只能证实 queue 响应不含新 pid，尚未区分在途旧 fan-out 与上游短暂可见性延迟。工作区
  已加入 epoch 防护及两种竞态回归，常驻副本同日重载且 `drift=[]`。**修复后已各做一次全新真实首跑**：
  I2V `tsk_8a98c80aae5d` / `7aede366-882c-4b80-9ddd-ec266006d042` / 8001，R2V
  `tsk_99806e1f89fe` / `49bfc3c8-9fb7-42a1-b9cc-dec14d8eaaca` / 8000；两者都只有
  `generate:0:1`，直接 accepted，随后 computed → collected → completed，未再出现
  `COMFYUI_PROMPT_LOST` 或 `PROVIDER_OUTCOME_UNKNOWN`。这给该修复增加了两条真实首跑样本，但各仅
  一次，不能外推成所有 queue 可见性延迟或上游故障均已排除；其他故障形态见下文并发队列边界。
- WS 旁路不重组跨 recv 的单个帧：正常拆包产生多条 `remote.executing` 不影响 finish；若 `node=null`
  自身被拆碎，可能漏写 finish 并留下陈旧 `GEN_ACTIVE`。这只影响观察台账，不影响转发、gateway 判定或产物。
- 并发 `/queue` 聚合已由真实多任务覆盖；单上游故障返回 502 另有独立进程的 closed-port 黑盒验证，
  但未真实停远端进程，也未覆盖超时、半开连接等全部故障形态。
  取消已覆盖 gateway 客户端排队、远端排队和真实执行中三种状态；`/run` 卡片本身仍属上述上游断链。
- Design 画布不导出 AX，输入条 Return 是换行；图片文本节点聚焦后用 **Cmd+Return** 提交，底部 `⊕/箭头` 是工具栏。
  `ctl generate` 的 AppleScript/AX 驱动**不适用于第三条线**。

---

## 7. 判据与测试（原 `LibTV-DESIGN.md` §9 表的 Design 行）

**自动化与实测**

- `test_design_proxy.py` 覆盖（用例数以实际运行输出为准，不在文档手写易过期数量）：安装态预置匹配清单且幂等、
  版本漂移与真实半装拒绝接管、只清理本方创建的文件；argv 改写（含 `/api/system_stats`）与
  另一物理链路入口的替换（实际连 `121.17.49.99` 时把 argv 里的 `10.203.3.52` 换成它、连 `10.203.3.52` 时原样不动、第三方 upstream 不替换）；
  `/system_stats` 就绪缓存 7 项（5 s TTL 下单飞后台刷新、重启后从磁盘恢复最后成功体、
  持久化字段非法按未命中、冷启动失败由并发等待者共享退避、broken pipe 仍调度刷新、
  冷启动三台取首个 200、上游全失败仍返回最后成功体）；client/prompt/file/name 亲和与
  运行中任务的重启恢复；`/prompt` 本地图片/视频/音频引用的安全路径、HEAD、缺失上传、二次跳过与
  input 亲和；queue 三上游合并、单飞缓存、单上游失败整体 502，以及成功 `/prompt` 后旧缓存/在途
  fan-out 两种世代竞态；CORS/PNA 与跨站头剥离在 HTTP/WS 假上游往返中覆盖；
  流式 `/view` 提前 EOF 时关闭连接且代理存活；28 变体 installs 的双哈希/幂等/可逆、
  未知官方图与用户改过的文件拒绝覆盖、`ref2va` 派生与 int8 保持不变、
  预检 marker 只删自有文件；服务化 3 项（plist 指状态根副本而非仓库路径、RunAtLoad/KeepAlive/
  ThrottleInterval 与 `HUB_PLUGIN_DATA_DIR` 形状、副本内容漂移可判可刷、
  进程判据同时认仓库与 `service/` 副本并钉死 `pgrep` ERE 那个坑；升级闸门 4 项
  （bundle↔安装态与 `prepare_state()` 的拒绝闸**同判**、bundle 读不到只 WARN 不抛、
  端口被占落 `bind_failed` error 事件且不写 `start`、`design-status` 两条视图带漂移且不打挂））。
- 门禁：跑全部 `tests/test_*.py` + `ctl doctor`；H3 真跑后另跑 `smoke`。逐次结果记在
  `MINIMAX-DESIGN-RESEARCH.md` §2。改了 `runtime/design_proxy.py` 或它 `import` 的 `shim.py`
  必须 `design-install-service --force`（服务跑状态根副本，见 §2），否则 `doctor` 的
  「常驻 design 副本 == 工作区」会 WARN。
- 安装链：28 变体版本表（15 视频 + 12 图片 + 1 音频）、H3 loader 替换与媒体图原样安装、
  双哈希/幂等/拒绝覆盖/只删自有映射；26 个唯一依赖的预检 marker、幂等与只删自有文件。
- 官方脚本与真 app/gateway：Design 4.0.24 画布与已有素材预览正常；28 个模板的当前安装、
  `ready` 和桌面依赖状态见 §5，不在此重复。

**缺口**：以 §6 的验证矩阵为准（**01-02 收官：本表即验收边界**——已采样类别按行内结论收口，未列出的
变体/分支按同类外推处理、不再逐模板补采样）。核心边界是 —— 本地 `ready`、远端权重齐全、`/object_info` 可见，
都不能代替逐图真跑；旧画布卡片 `/run` 的 ack 链是已定性的上游缺陷且决定不修（见 §6）。
**IR 2K 整类按决策退出验收范围（01-02）**：扩写/增强两节点明确依赖 MiniMax 官方云端服务，
代理线不支持——不改写工作流绕过、不做本地直出降级冒充 IR 2K，后续也不再重复提交或复测该六变体
（int8 T2V 的 400 `missing_node_type` 实证与其余五图的静态同构见 §6/RESEARCH）；
用户侧提示口径 = 「IR 2K 依赖 MiniMax 官方云端服务，本代理不支持，非故障」。H3 图片编辑
12-31 只取得远端成功、未取得画布回流（01-02 复验回流已成立，见 §6），其余图片 edit 与其余模板按同类外推。fal queue epoch 误判已有 I2V/R2V 各一次真实首跑复验，
但 WS `finish` 缺帧等观察层边界仍按 §2 保留，未扩成全模板或所有时序的保证。

---

## 8. 过程与现场在哪

| 要什么 | 去哪 |
| --- | --- |
| 为什么是 18188、网关劫持为什么不做、与 LibTV 的同构对照、逐次取证与请求号 | `MINIMAX-DESIGN-RESEARCH.md` §1（1.1–1.7） |
| 画布卡片 `/run` / `pluginOpenRequest` / 会话绑定这条断链的现场 | `MINIMAX-DESIGN-RESEARCH.md` §2（原 debug 记录已并入） |
| H3（两条通路）的判据与逐次台账 | `LibTV-DESIGN.md` §3 / §9，`LibTV-RESEARCH.md` §7 |

新的 Design 逐次实测（装了哪些图、缺哪些权重、哪一次 run 到哪一步）写进
`MINIMAX-DESIGN-RESEARCH.md` §1/§2；本文只更新 §5 的最近结论与现查命令、§6 验证矩阵和 §7 判据，
**不复制逐次日志、PID、请求数或 sha**。
