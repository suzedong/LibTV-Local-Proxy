# MiniMax Design（第三条线）设计与运维

> 日期：2026-12-28（12-29 复检，见 §5/§7） · 状态：L1 反代与 L2 安装链已落地；18188 上已有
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
python3 ctl.py design-status [--json]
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

事件流为 `<data-dir>/design-proxy.jsonl`，stdout/stderr 为 `design-proxy.out.log`。
client/prompt/file/name 亲和及轮询位置原子持久化到 `<data-dir>/router-routes.json`（0600），
代理重启后恢复；上游 `host:port` 列表变化时旧映射整份作废。它仍不聚合 `/queue`、不复制上传，
当前承诺边界是单 Design 编辑器/单 client。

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
反代常驻 PID 7832（`design-up` 于 14:19 起，`spawn_detached()` 独立会话），18188 `responding=true`，
`current=0.1.15 / build-20261113085225 / managedBy=libtv-local-proxy`，`system.argv` 的
`--base-directory` 指向 `…/comfyui/userdata`。当日 `/system_stats` 3758 次全 200（`statsCache`
以 `stale` 为主），12-28 那批 `upstream.error` 在 14:19 之后为 0。14:30 与 14:35 各有一次经
18188 的完整 `POST /prompt` → `/history` 轮询 → `/view` 200（上游 8001 / 8000，产物
`design-h3-full-t2v-remote_00001_.mp4` / `Local H3_00001_.mp4`），`prompt_id`/`filename`
亲和按 `router-routes.json` 落回同一实例 —— 但**触发入口（画布卡片 vs internal direct run）
未从 gateway/ack 侧确证**，逐次证据与判定边界见 `MINIMAX-DESIGN-RESEARCH.md` §2。
远端权重缺口沿用 12-28 的核对结论（未复核）：见下段与 `MINIMAX-DESIGN-RESEARCH.md` §1.6。

**16:32 起第三条线也常驻**：`design-install-service` 装好 `com.libtv.design-proxy`，跑
`~/.hub/plugin-data/comfyui/service/{design_proxy,shim}.py` 副本，18188 的 `base-directory`
校验通过。实测：`kill` 掉服务 pid 后 20 s 内 launchd 拉起新 pid、18188 恢复应答且只有一个进程；
往副本里追加一行 → `doctor` 的「常驻 design 副本 == 工作区」转 WARN → `design-install-service
--force` 消除；`design-up` 在服务已加载时只报「由 LaunchAgent 常驻」，不再另起第二个进程。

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
**7/13 项在三台均具备全部 loader 模型**；剩余 6 个 Qwen/H3 Image BF16 变体仍缺 5 个文件。
不能把本地 ready 当作可生成；缺失清单、SHA 和体积见 `MINIMAX-DESIGN-RESEARCH.md` §1.6。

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

---

## 7. 判据与测试（原 `LibTV-DESIGN.md` §9 表的 Design 行）

**自动化与实测**

- `test_design_proxy.py` ✅ **22 项**（2026-12-29 服务化后复跑全绿）：安装态预置匹配清单且幂等、
  版本漂移与真实半装拒绝接管、只清理本方创建的文件；argv 改写（含 `/api/system_stats`）；
  `/system_stats` 就绪缓存 7 项（5 s TTL 下单飞后台刷新、重启后从磁盘恢复最后成功体、
  持久化字段非法按未命中、冷启动失败由并发等待者共享退避、broken pipe 仍调度刷新、
  冷启动三台取首个 200、上游全失败仍返回最后成功体）；client/prompt/file/name 亲和与
  运行中任务的重启恢复；CORS/PNA 与跨站头剥离在 HTTP/WS 假上游往返中覆盖；
  流式 `/view` 提前 EOF 时关闭连接且代理存活；28 变体 installs 的双哈希/幂等/可逆、
  未知官方图与用户改过的文件拒绝覆盖、`ref2va` 派生与 int8 保持不变、
  预检 marker 只删自有文件；服务化 3 项（plist 指状态根副本而非仓库路径、RunAtLoad/KeepAlive/
  ThrottleInterval 与 `HUB_PLUGIN_DATA_DIR` 形状、副本内容漂移可判可刷、
  进程判据同时认仓库与 `service/` 副本并钉死 `pgrep` ERE 那个坑）。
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
- 新增图片/音频只完成结构、映射和远端权重核对，尚未真实采样；6 个 BF16 变体仍缺远端权重。

---

## 8. 过程与现场在哪

| 要什么 | 去哪 |
| --- | --- |
| 为什么是 18188、网关劫持为什么不做、与 LibTV 的同构对照、逐次取证与请求号 | `MINIMAX-DESIGN-RESEARCH.md` §1（1.1–1.7） |
| 画布卡片 `/run` / `pluginOpenRequest` / 会话绑定这条断链的现场 | `MINIMAX-DESIGN-RESEARCH.md` §2（原 debug 记录已并入） |
| H3（两条通路）的判据与逐次台账 | `LibTV-DESIGN.md` §3 / §9，`LibTV-RESEARCH.md` §7 |

新的 Design 逐次实测（装了哪些图、缺哪些权重、哪一次 run 到哪一步）写进
`MINIMAX-DESIGN-RESEARCH.md` §1/§2；本文只更新 §5 的状态快照与 §7 的判据格。
