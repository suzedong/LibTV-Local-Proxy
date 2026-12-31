# MiniMax Design（第三条线）设计与运维

> 日期：2026-12-28（12-29 复检与服务化，见 §2/§5/§7） · 状态：L1 反代与 L2 安装链已落地，
> L1 反代自 12-29 16:32 起由 LaunchAgent `com.libtv.design-proxy` 常驻；18188 上已有
> 两次完整 `/prompt`→`/view`，但触发入口未确证，画布卡片 `/run` 的 ack 断链仍未收口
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
产物回写或云 API 转换；除 `GET /system_stats` 的 `system.argv`（`--base-directory`/`--port`）外，
HTTP 与 WebSocket 均透传，并处理插件所需 CORS/PNA。`/api` 前缀只用于内部选路与响应改写，
转发仍保留原始 `self.path`。远端会对 `Sec-Fetch-Site: cross-site` 返回 403 空响应，
因此 HTTP 与 WS 上游请求都剥离该头，浏览器侧 CORS/PNA 响应头由代理补齐。
普通请求不自动重试或故障转移；流式 `/view` 若上游提前 EOF，代理按剩余 `Content-Length`
检测截断并关闭客户端连接，响应头已发出后不再尝试补写 502。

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
`design-install-service --force` → 7 套件 + `doctor`。升级前先存基线：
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
代理重启后恢复；上游 `host:port` 列表变化时旧映射整份作废。它仍不聚合 `/queue`、不复制上传，
当前承诺边界是单 Design 编辑器/单 client。

### TUI 的 Design 四段视图（`ctl tui` 按 `f` 那一屏）

开发前的原型在 `docs/Design-TUI-PROTOTYPE.html`（四屏 mock + `[现]/[帧]/[账]` 证据标注），它是 as-designed，
本节才是判据的单一出处。

LibTV 的五段（`LibTV-DESIGN.md` §8.6.1）在第三条线上不能用：Design **没有 attempt 台账、没有托管启动段、
也没有「入库」信号**，所以这一段是**观察层从事件流现推**的四段，判据只在 `ctl.design_stage_state()` 一处
（`design_stage_lines` 排版、`design_stage_json` 序列化、`snapshot --json` 的 `design_stage` 块同源）。

| 段 | 起点 → 终点（全部来自 `http.request`） | 说明 |
| --- | --- | --- |
| ① 会话素材 | 链式会话起点 → 最后一次 `/upload/image` 尝试 | 起点沿 `/upload*` + `/object_info` 往回串，间隔 > `DSEG_START_GAP`(120 s) 就断；静态资源与 `/system_stats` 不算，免得把浏览时间算进 ① |
| ② 会话提交 | → `POST /prompt 2xx` | 失败上传也算 ① 的终点（卡在这段的证据就在 ① 里） |
| ③ 远端执行 | 提交 → **远端收线帧**（台账里的 `generation.finish`），没台账才退回**第一个 `/view 2xx`** | 收线帧 = `executing:{node:null}`，才是「远端真算完」；`/history 2xx` 只当活性证据，**不是终点**。**现网实际一直走回退那条**：远端执行期只推 `status`（见下），收线帧从没到过，三次真跑台账 0 行 `finish` |
| ④ 产物回传 | 第一个 `/view` → 最后一个 `/view` | `el` = 各 `/view` 的 `durationMs` **求和**（真传输秒数），`span` 另存两路相隔 |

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
- 措辞红线：终点写「产物已回传（/view ×N，传了 …s）」，**不写「已交付」**——入库信号只有 Design 侧有。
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
  `ctl.py` 侧：同 `sig` 且 `phase=="executed"` 的 `remote_s` 排序成 cohort，满 3 条才把 ③ 的 p50/p90 换成实测
  （就近秩：p50=`same[n//2]`、p90=`same[ceil(0.9n)-1]`，只有 3 条时 p90 就是最大值，别拿中位数冒充上界）。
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
- 真实日志里 `18188` 上只有 `ctl doctor` 自己打的 `/system_stats`，没有 Design 生成流量 → 四态屏用合成事件覆盖
  （`test_design_stage_covers_the_four_states`），真日志只验「渲染不崩 + 老实说没有正在跟的这次」。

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
映射到其他 local id 时拒绝覆盖。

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

## 5. 当前状态快照

**2026-12-29 复检**：`design-models status-all` 仍为 **28/28** mapped、mappingValid、
graphMatches、installed、selectable、ready，桌面预检 `configured=True missing=0`；
反代当时是手工 `design-up`（14:19 起，`spawn_detached()` 独立会话，PID 7832；16:32 起改由
LaunchAgent 持有，见下），18188 `responding=true`，
`current=0.1.15 / build-20261113085225 / managedBy=libtv-local-proxy`，`system.argv` 的
`--base-directory` 指向 `…/comfyui/userdata`。当日 `/system_stats` 3758 次全 200（`statsCache`
以 `stale` 为主），12-28 那批 `upstream.error` 在 14:19 之后为 0。14:30 与 14:35 各有一次经
18188 的完整 `POST /prompt` → `/history` 轮询 → `/view` 200（上游 8001 / 8000，产物
`design-h3-full-t2v-remote_00001_.mp4` / `Local H3_00001_.mp4`），`prompt_id`/`filename`
亲和按 `router-routes.json` 落回同一实例 —— 但**触发入口（画布卡片 vs internal direct run）
未从 gateway/ack 侧确证**，逐次证据与判定边界见 `MINIMAX-DESIGN-RESEARCH.md` §2。
远端权重缺口沿用 12-28 的核对结论（未复核）：见下段与 `MINIMAX-DESIGN-RESEARCH.md` §1.6。

**16:32 起第三条线也常驻**（17:07 快照，17:2x 复核）：LaunchAgent `com.libtv.design-proxy` 已加载，
pid 链 7832 → 53183 → 53286 → 53496 → **72255**（17:2x 因 `runtime/design_proxy.py` 改了绑定失败处理
而 `--force` 重刷副本），跑 `~/.hub/plugin-data/comfyui/service/{design_proxy,shim}.py`
副本，`design-status --json` 的 `service.drift=[]`、`pids=[<服务 pid>]`、`responding=true`，
18188 的 `base-directory` 校验通过；`doctor` 的两条 Design 检查均 ✅、exit 0。
同时刻安装链未漂移：28/28 `mapped/mappingValid/graphMatches/workflowExists`、
28/28 `selectable=True`、28/28 `readiness=ready`，预检 `configured=True missing=0`
（26 个 marker `state=ours`）。实测行为：`kill` 掉服务 pid 后 20 s 内 launchd 拉起新 pid、
18188 恢复应答且只有一个进程；往副本里追加一行 → `doctor` 的「常驻 design 副本 == 工作区」转
WARN → `design-install-service --force` 消除；`design-up` 在服务已加载时只报「由 LaunchAgent
常驻」，不再另起第二个进程。让位没打断桌面：交接窗口 08:30Z→09:07Z 的 201 条事件**全 info**、
`start`/`stop` 各 3 次（正好三次交接），主体是 Design 自己的 `http.request` 轮询。
逐次数据与判定见 `MINIMAX-DESIGN-RESEARCH.md` §2。

**4.0.25 上注册表与一次生成的复检**（12-29 18:24 拉取 / 18:30 生成）：客户端升到
**4.0.25 / 4.0.25.189**，`hub/backend-bundle.json` 与 4.0.24 基线逐字节一致 → 后端三元组未变、
安装态与常驻服务原地不动。注册表总数的判据是客户端缓存
`~/.hub/plugin-data/comfyui/local-models-config-cache-v3.json`（**不是 asar**，asar 里不内嵌这些 id）：
现值 29 条 = 28 个官方变体 + 1 条测试模板 `hub-sd15-text-to-image`「文生图最简（测试）」
（11-26 那份缓存里就有，UI 的「本地模型」页不展示它）→ **官方 template 仍是 28 个**；
与 11-26(25 条) 按 `workflow_id` 对齐 diff：共有 25 条 sha/name/profile/capability **零漂移**，
新增 4 条即 12-12 那批 `image_minimax_h3_image_*`，我方 28 条 pins 全部命中注册表 —— §3 的版本表不用动。
注意注册表的 `template_sha256` 与我方 `officialSha256` **不是同一坐标系**（前者 = CDN 模板文件本体），
别拿它们做漂移判定。18:29:43 起画布驱动的 Qwen Turbo 文生图：`POST /prompt` 200 → 8002、
`prompt_id 4bd099b1-…`、`/history` 200 轮询 15 次、`GET /view` 200，56 s 交付 1024×1024 PNG
（sha `026f63f8…`）到项目 `assets/` 与 `store/`（同 inode），内容与提示词一致。

2026-12-28 批量安装后初次实测：15 项均 `mapped=true / graphMatches=true / installed=true`，
但只有 12 个非 LoRA 项 ready，3 个 fal LoRA 项因缺少
`h3-realism-people-t2v-i2v-r2v.safetensors` 为 missing。同日补齐该文件后，
随后复检为 **15/15 mapped、graphMatches、installed、selectable、ready，缺失依赖为空**。
真实文件大小 131,229,656 B，
sha256 `acc529601d2da117fb81179e76c56e488a3beab1171659d305f04fa3655b787e`；
远端三台实例共享目录为 `C:\Users\Lenovo\ComfyUI-Shared\models\loras`，
8000/8001/8002 的 `/models/loras` 均已识别。Design 桌面依赖检查扫描的是 Mac 本地注册根，
因此同一份真实文件也必须存在于 `<data-dir>/h3-preflight-models/loras/`；仅部署远端不会让
gateway 变为 ready。网关缺失结果有数秒缓存，写入后需重新读取 catalog。
**readiness 只证明安装与依赖齐全，不证明 LoRA 图已完成采样验证。**
同日加入 12 个 Qwen/H3 Image 与 1 个 Music 3 后，`design-models status-all` 为
**28/28 mapped、mappingValid、graphMatches、installed、selectable、ready**，桌面预检 missing=0。
但三台远端 `/object_info` 只读核对显示，新增 13 项初次只有 Music 3、Qwen Image int8 edit、
H3 Image int8 T2I/edit 共 **4 项权重齐全**。经授权补齐 Qwen int8 PE/Turbo UNET 后，
**7/13 项在三台均具备全部 loader 模型**；剩余 6 个 Qwen/H3 Image BF16 变体当时仍缺 5 个文件。
（这句是当时的口径，不是现状：下一段 12-29 按安装图 `widgets_values` 复核为**缺 4 个文件**，已全部补齐。）
不能把本地 ready 当作可生成；缺失清单、SHA 和体积见 `MINIMAX-DESIGN-RESEARCH.md` §1.6。
**12-29 按安装图重新核对后台**（判据 = 图里 `widgets_values` 的派生 loader 名）：初跑 **22/28 齐全、
缺 4 文件 ≈81.95 GiB**；当晚经授权分两批从 ModelScope 补齐 `qwen_image_2.1_bf16`、
`qwen_image_2.1_turbo_bf16`（各 14,230,280,616 B → `diffusion_models/`）与
`minimax_h3_image_pruned_bf16`（40,234,657,162 B → `diffusion_models/`）、
`qwen3.5_9b_bf16`（19,306,312,328 B → `text_encoders/`），四个 sha256 均与各自钉 revision 的官方
lfs oid 逐字节一致，放入共享目录后**三台免重启**即可见，复跑为 **28/28 三台齐全**
（代价：C: 盘 191.7 → 130.7 GB free）。别拿图里的 `properties.models[].name` + HF url
核对后台：那是官方原始 BF16 名与桌面下载元数据，不是提交给上游的名字。

---

## 6. 生成链验证到哪一步

画布卡片的两次 `/run` 均未到达
ComfyUI `/prompt`；但经明确授权后，2026-12-28 使用 T2V `workflow_id` 调用
`/api/internal/sessions/{runtimeSessionId}/run-comfyui-workflow` 直达成功：一次 `POST /prompt`
到 `10.203.3.52:8001`，远端 `success`，`/view` 下载后在 v3 画布物化 MP4 并创建视频节点。
这验证了 direct run 全链，但未验证 I2V/R2V/LoRA。后续复验中，`/open` 曾超时但同节点
延迟回 ack；一次箭头先遇 `CANVAS_V3_REVISION_CONFLICT`，重载后的干净点击已成功提交
`generation.start`（rev 17→18），却又在 `backend.begin` 因 18188 就绪探测失败、
启动脚本报“端口被其他程序占用”而终止，未到 workflow `/run` 或 `/prompt`。
因此旧的“已确认没有 `pluginOpenRequest` 消费点”仍只是待复验假设；详见
`MINIMAX-DESIGN-RESEARCH.md` §2。
请求号与现场证据见同文 §1.6。

2026-12-29 14:19 重启反代（PID 7832）后，18188 上出现两次完整 `POST /prompt` → `/history` →
`/view` 200（8001 / 8000，跨度 2m52s / 1m49s），其中一次的 client 为上述 `tsk_66fdc1a10f88`；
即 §12-28 那次「`backend.begin` 就绪探测失败 → 端口占用」的拦下点已不在。但这两次只有代理侧
证据，没对上 gateway 的 requestId/ack 与 workflow `/run`，**不能据此判画布箭头验收通过**。
逐次台账与判定边界见 `MINIMAX-DESIGN-RESEARCH.md` §2。

**2026-12-29 18:29:43，触发入口第一次由我方自己钉死**：在 4.0.25 的 GUI 里走
「本地模型 → 使用 → 新建创作页并使用」建了 `image_qwen_image_2_1_turbo_t2i` 工作区，
在画布提示卡上点提交箭头，代理侧随即 `POST /prompt` 200 → 8002 → `/history`×15 → `/view` 200，
56 s 后 1024×1024 PNG 落进项目 `assets/` 与 `store/`。这条链不必再靠 gateway 的
requestId/ack 反推 —— 提交动作是我方做的，**画布提交路径可达 `/prompt` 已确证**（仅限
4.0.25 的图片模板；视频、LoRA、I2V/R2V 仍未验证）。
代价是这条路**没有可重放入口**：Design 画布区不导出 AX（输入条与按钮都不在 UI 树里），
只能 grounding 取点，且画布输入条里 Return 是换行、不是提交 —— `ctl.py generate` 那套
AppleScript/AX 驱动对第三条线不适用，别指望它能替 Design 点画布。

**2026-12-29 19:58，BF16 满血版 T2I 也跑通**：`image_qwen_image_2_1_t2i_bf16` 新工作区，
`POST /prompt` 200 → 8001（`518541fe-f18b-47d6-a924-1ad4a64f942c`），约 79 s 后
`GET /view` 200，1024×1024 PNG（1,718,166 B，sha256 `cb6614fa…b1abadda`）落入项目
`assets/0-Local_H3_00003.png` 与 `store/ver_7a501cf852f1.png`（同 inode）。上游图确认用的是
`qwen_image_2.1_bf16` UNET + `qwen3vl_8b_bf16` CLIP + BF16 VAE，25 steps / cfg 1.0，
证明新补的权重可采样，不只是 `/object_info` 可见。该模板的提交键是**文本节点聚焦后
Cmd+Return**；底部 `⊕/箭头` 行是画布工具栏，不是发送。turbo BF16 已部署且三台可见，
但尚未单独跑。

---

## 7. 判据与测试（原 `LibTV-DESIGN.md` §9 表的 Design 行）

**自动化与实测**

- `test_design_proxy.py` ✅ **26 项**（2026-12-29 服务化 + 升级闸门后复跑全绿）：安装态预置匹配清单且幂等、
  版本漂移与真实半装拒绝接管、只清理本方创建的文件；argv 改写（含 `/api/system_stats`）；
  `/system_stats` 就绪缓存 7 项（5 s TTL 下单飞后台刷新、重启后从磁盘恢复最后成功体、
  持久化字段非法按未命中、冷启动失败由并发等待者共享退避、broken pipe 仍调度刷新、
  冷启动三台取首个 200、上游全失败仍返回最后成功体）；client/prompt/file/name 亲和与
  运行中任务的重启恢复；CORS/PNA 与跨站头剥离在 HTTP/WS 假上游往返中覆盖；
  流式 `/view` 提前 EOF 时关闭连接且代理存活；28 变体 installs 的双哈希/幂等/可逆、
  未知官方图与用户改过的文件拒绝覆盖、`ref2va` 派生与 int8 保持不变、
  预检 marker 只删自有文件；服务化 3 项（plist 指状态根副本而非仓库路径、RunAtLoad/KeepAlive/
  ThrottleInterval 与 `HUB_PLUGIN_DATA_DIR` 形状、副本内容漂移可判可刷、
  进程判据同时认仓库与 `service/` 副本并钉死 `pgrep` ERE 那个坑；升级闸门 4 项
  （bundle↔安装态与 `prepare_state()` 的拒绝闸**同判**、bundle 读不到只 WARN 不抛、
  端口被占落 `bind_failed` error 事件且不写 `start`、`design-status` 两条视图带漂移且不打挂））。
- 门禁：这轮（12-29 服务化）7 个套件 + `ctl doctor` + `smoke --since 20h` 全绿，逐次计数在
  `MINIMAX-DESIGN-RESEARCH.md` §2。改了 `runtime/design_proxy.py` 或它 `import` 的 `shim.py`
  必须 `design-install-service --force`（服务跑状态根副本，见 §2），否则 `doctor` 的
  「常驻 design 副本 == 工作区」会 WARN。
- 安装链：28 变体版本表（15 视频 + 12 图片 + 1 音频）、H3 loader 替换与媒体图原样安装、
  双哈希/幂等/拒绝覆盖/只删自有映射；26 个唯一依赖的预检 marker、幂等与只删自有文件。
- 官方脚本与真 app/gateway：Design 4.0.24 画布与已有素材预览正常；28 个模板的当前安装、
  `ready` 和桌面依赖状态见 §5，不在此重复。

**缺口**

- 26 个依赖的本地 marker 只用于桌面预检；实际采样已由一次 T2V internal direct run 证明，
  但不能外推到其他图。
- fal LoRA 已部署且被三台远端与桌面检查识别，但三种 LoRA 图尚未真跑。
- 「卡在 `backend.begin`、到不了 `/prompt`」这条拦下点已解：2026-12-29 14:30/14:35 有两次经
  18188 的完整 `POST /prompt` → `/history` 轮询 → `/view` 200，其中一次的 client 是 12-28 被
  `backend.begin` 拦下的同一个 `tsk_66fdc1a10f88`（`:generate:0:2`，疑似 retry）。但**触发入口
  未确证**：gateway 的 requestId/ack、workflow `/run`、canvas command 这条链没有对上，
  所以「画布卡片 `/run` 的 ack 断链」不能改判收口。direct run 的 `/prompt`、远端 success、
  `/view`、MP4 物化和 v3 视频节点回流已验证，详见 §6 与调研文档 §2。
- I2V/R2V/LoRA、多 client `/queue` 聚合与混合素材仍未验证。
- 新增图片/音频只完成结构、映射和远端权重核对，尚未真实采样；6 个 BF16 变体的远端权重**已在 12-29 补齐**
  （三台 28/28 齐全，见 §5），欠的只是采样验证。

---

## 8. 过程与现场在哪

| 要什么 | 去哪 |
| --- | --- |
| 为什么是 18188、网关劫持为什么不做、与 LibTV 的同构对照、逐次取证与请求号 | `MINIMAX-DESIGN-RESEARCH.md` §1（1.1–1.7） |
| 画布卡片 `/run` / `pluginOpenRequest` / 会话绑定这条断链的现场 | `MINIMAX-DESIGN-RESEARCH.md` §2（原 debug 记录已并入） |
| H3（两条通路）的判据与逐次台账 | `LibTV-DESIGN.md` §3 / §9，`LibTV-RESEARCH.md` §7 |

新的 Design 逐次实测（装了哪些图、缺哪些权重、哪一次 run 到哪一步）写进
`MINIMAX-DESIGN-RESEARCH.md` §1/§2；本文只更新 §5 的状态快照与 §7 的判据格。
