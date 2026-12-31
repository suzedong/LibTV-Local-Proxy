# MiniMax Design（第三条线）设计与运维

> 日期：2026-12-28（12-31 文档治理） · 状态：L1 反代与 L2 安装链已落地，LaunchAgent
> `com.libtv.design-proxy` 常驻；画布图片提交与 direct T2V 均已到达 `/prompt` 并物化产物，
> 但旧画布卡片 `/run` 的 gateway ack 断链仍未收口，模板采样覆盖见 §6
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

## 5. 状态与权重口径

**当前状态以命令现查，不在文档里记 PID / 请求数 / 磁盘余量**：

```bash
python3 ctl.py design-status --json       # 18188、服务副本漂移、bundle 与安装态
python3 ctl.py design-models status-all   # 28 个官方变体的哈希、安装、selectable、ready
```

最近一次完整核对为 2026-12-29：28/28 mapped、mappingValid、graphMatches、installed、selectable、ready，
桌面预检 `configured=True missing=0`；12-29 晚四个 BF16 权重补齐后，三台远端按安装图口径也是 28/28 齐全。
服务自 12-29 起由 LaunchAgent `com.libtv.design-proxy` 常驻，进程与交接细节见 RESEARCH §2。
`ready` 只证明安装与桌面依赖齐全，**不证明该图已完成采样**；远端权重齐全也不等于本地预检通过。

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
| 经 18188 的两次完整生成（12-29） | 代理侧 `POST /prompt` → `/history` → `/view` 200，曾被 `backend.begin` 拦下的 client 也已继续 | 未对上 gateway requestId/ack，不能据此判旧卡片箭头验收通过 |
| 4.0.25 画布 Qwen Turbo T2I（12-29） | 我方明确点击提交箭头，`/prompt` → `/view` → PNG 进入项目 `assets/` 与 `store/`；画布提交可达 `/prompt` 已确证 | 仅限该图片模板；不代表所有模板或旧 `/run` 链 |
| BF16 满血 T2I（12-29） | 实际采样成功，证明新补的 BF16 权重可用，不只是 `/object_info` 可见 | 不代表 BF16 turbo、其他图片/音频模板都已采样 |
| 12-31 图像/视频真跑 | 验证 WS 旁路、独立探针与四段观察链；三次台账均无 `finish`，③ 仍走首个 `/view` 回退 | 不扩大上述模板采样矩阵 |

**仍未收口 / 未验证**：

- 旧画布卡片 `/run` → workflow `/run` → gateway ack / `pluginOpenRequest` 链仍未对上，不能改判收口；
  但也别把「旧 `/run` ack 未收口」说成「所有画布提交都到不了 `/prompt`」。
- I2V/R2V、三种 fal LoRA、BF16 turbo 独立采样、多 client `/queue` 聚合与混合素材仍缺真跑。
- 28 个模板的本地 `ready` 与远端权重齐全，都不能代替逐图采样验证。
- Design 画布不导出 AX，输入条 Return 是换行；图片文本节点聚焦后用 **Cmd+Return** 提交，底部 `⊕/箭头` 是工具栏。
  `ctl generate` 的 AppleScript/AX 驱动**不适用于第三条线**。

---

## 7. 判据与测试（原 `LibTV-DESIGN.md` §9 表的 Design 行）

**自动化与实测**

- `test_design_proxy.py` 覆盖（用例数以实际运行输出为准，不在文档手写易过期数量）：安装态预置匹配清单且幂等、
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
- 门禁：跑全部 `tests/test_*.py` + `ctl doctor`；H3 真跑后另跑 `smoke`。逐次结果记在
  `MINIMAX-DESIGN-RESEARCH.md` §2。改了 `runtime/design_proxy.py` 或它 `import` 的 `shim.py`
  必须 `design-install-service --force`（服务跑状态根副本，见 §2），否则 `doctor` 的
  「常驻 design 副本 == 工作区」会 WARN。
- 安装链：28 变体版本表（15 视频 + 12 图片 + 1 音频）、H3 loader 替换与媒体图原样安装、
  双哈希/幂等/拒绝覆盖/只删自有映射；26 个唯一依赖的预检 marker、幂等与只删自有文件。
- 官方脚本与真 app/gateway：Design 4.0.24 画布与已有素材预览正常；28 个模板的当前安装、
  `ready` 和桌面依赖状态见 §5，不在此重复。

**缺口**：以 §6 的验证矩阵为准。核心边界是 —— 本地 `ready`、远端权重齐全、`/object_info` 可见，
都不能代替逐图真跑；旧画布卡片 `/run` 的 ack 链仍未收口，I2V/R2V/LoRA 等组合仍待采样。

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
