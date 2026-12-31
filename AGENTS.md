# AGENTS.md — 在这个仓库里工作的规则

项目：把 LibTV（macOS，`com.liblib.libtvdesktop` 1.1.22）画布上的「本机 H3」入口接到局域网三张 RTX 4090，
**不改 LibTV 生成的 workflow**，只在运行时环境层替换：「LibTV 以为本机有个私有 ComfyUI fork，实际是反代到远端集群」。

先读文档，别从代码猜设计：

- `docs/LibTV-DESIGN.md` — as-built 规格 + 契约（§3 是承重墙）+ 运维入口（§8）+ 测试策略（§9）+ 演进（§11）。
  **判据与设计在本文；逐次真跑的台账、产物 sha、踩坑过程都在 LibTV-RESEARCH §7**，别两处都写。
  §11 里 ✅ 是已收口（别翻旧账）、⚠️ 是实现受限、🔶 是还能做的；当前未收口的是
  §11.2（GUI 无并发入口）与 §11.4/11.6；§11.10 的 full 四格已于 2026-12-30 跑齐 ✅。
  （§11.7 整体 ✅，但里面「官方更新后自动重放补丁」那半步仍未做——做的话是 `ctl` 侧的新入口，不是新契约。）
- `docs/MINIMAX-DESIGN.md` — **MiniMax Design 是第三条线，不属于下面两条通路**：18188 反代、28 个 template
  安装链、桌面依赖预检、自己的状态根 `~/.hub/plugin-data/comfyui/` 与清理闸门。改 `runtime/design_proxy.py`、
  `ctl.py design-*` 或 `tests/test_design_proxy.py` 前先读它；调研、请求号与现场调试全文在
  `docs/MINIMAX-DESIGN-RESEARCH.md`（§1 调研 / §2 会话绑定）。
- `docs/LibTV-RESEARCH.md` — 逆向与实测过程（结论的出处，本文不重复推导）
- `docs/libtv-technical-architecture.svg` — 三条通路的拓扑总览图（改结构/入口后同步它的标签，
  源数据在 `.archify/architecture-libtv-technical-20261228-232315/candidate.json`）
- `docs/LibTV-GUIDE.html` — 人读版全链路指南，内嵌三张交互图（三条线拓扑、通路 1 生成时序、
  通路 2 `run/jobs` 直连与 `models` 经 8188 的时序）。**它是生成物，别手改 HTML**：唯一可编辑源是
  `.archify/explainer-libtv-human-guide-20261228-234927/candidate.archify.md`（图用 `@sequence`/`@architecture`
  管道行 DSL 写在对应 `##` 面板里；`.gitignore` 只忽略 `.archify/**` 下的产物与回执，
  两份 `candidate*` 规格是进仓库的，改图就改它们并同一次提交），重生成 = `node <archify>/bin/archify.mjs finalize explainer <那份 md> docs/LibTV-GUIDE.html --json`。
  「来源」区带不带提交钉 permalink 取决于生成时的仓库状态：旧页面钉在 `46d65af`（已推送的提交），
  本次 HEAD 尚未推送 → 只列 `docs/xxx.md:1–N`，页内来源链接不再是 GitHub permalink。
- `docs/LibTV-TUI-PROTOTYPE.html` — 五段视图**开发前的原型**（五屏等比 mock + 当时的取舍），可直接开在浏览器里。
  它是 as-designed：判据、事件名与预算以 `LibTV-DESIGN.md §8.6.1` 为准（原型提的「`GET /queue` 判排队」已被否掉，
  实现换成 WS `status` 帧的 `queue_remaining` + 只读 `/ws` 探针）。改五段语义时同步它顶部的「差异」框，别让它当第二份规格。
- `docs/Design-TUI-PROTOTYPE.html` — Design（第三条线）四段视图**开发前的原型**：四屏 mock（排队 / 在跑 / 素材没上去 / 空闲复盘）
  + 每行证据标 `[现]/[帧]/[账]`。同样是 as-designed：判据与词汇以 `MINIMAX-DESIGN.md §2`「TUI 的 Design 四段视图」为准，
  顶部 as-built 框记录三档**都已落地**（`[帧]`=design_proxy 的只读 WS 旁路 + 提交后的 `h3d-probe-*` 独立探针、
  `[账]`=`design-generations.jsonl`），原型里剩下的差异只是「③ 的帧有两条源」。

## 两条通路（只有两条）

| 通路 | 载体 | 生命周期 | 谁启动 |
| --- | --- | --- | --- |
| 1 本机 H3 托管 | `patch/patch_asar.py`（11 处门禁补丁）+ `runtime/shim.py` | shim 随主程序生灭，端口随机、只在隧道内可达 | **LibTV 主进程**（把 `python_embeded/python.exe` 当 shim spawn） |
| 2 comfy-mcp 把远端当本机 | `runtime/proxy.py`（8188/8189/8190 → 10.203.3.52:8000/8001/8002）+ comfy-cli `background` 键 | 需要常驻，唯一我方长期持有的进程 | `python3 ctl.py up` |

通路 2 的 `models` 族硬编码回落 `127.0.0.1:8188` → `proxy.py` 不是兜底，是必经件。

MiniMax Design（`127.0.0.1:18188` → 同一批远端）是**独立第三条线**，没有 asar 补丁、没有 guardian、
也不走 `local-h3/`；别把它的概念（`managedBy`、`.ready`、template installs）套到两条通路上，反之亦然。

## 关键路径（副本名会漂，必须动态发现）

```
仓库            ~/Documents/Code/LibTV-Local-Proxy
原版备份        vendor/app.asar.orig（+ 同名 .unpacked 符号链接，缺它 extract 报 ENOENT）
补丁产物        build/app.asar.patched            ← 唯一产物
运行副本        /tmp/LibTV-<字母>.app 或 /private/tmp/…  ← 名字会变、可能多个并存、/tmp 会被清理
受管安装树      ~/Library/Application Support/LibTV/local-h3/
受管 shim       local-h3/runtime/*/python_embeded/python.exe   = "#!/usr/bin/python3" + runtime/shim.py 全文
受管 proxy 副本  local-h3/proxy/{proxy,shim}.py                ← LaunchAgent 跑这份，不是仓库那份（TCC）
上游集群 sidecar  local-h3/shim-upstream.json                   ← 缺省即用内置三实例（8000/8001/8002, vram_free）
                                                                    填局域网口；公网口是同一实例但大响应慢 2 倍
                                                                    且无认证暴露，别当默认（DESIGN §8.3）
节点缓存        local-h3/shim-nodes.json                       ← /object_info 节点名 + 集群指纹 + 24h TTL（0600，H3_NODES_FILE 可隔离）
亲和表          local-h3/shim-routes.json                      ← prompts/clients/artifacts/assets/graphs + 已回写命名空间（0600）
任务台账        local-h3/state/tasks/<attemptId>.json（phase / lastProgress* / runtimeGeneration / deliveredAtMs）
事件流 / 主进程日志  ~/Library/Application Support/LibTV/logs/
                    （h3-shim.log、h3-proxy.log、h3-shim.err.log 与主进程 main*.log **同一目录**；
                     `H3_LOG_DIR` 可整体改址 —— 测试就是这么隔离的，别污染生产日志）
```

`/tmp` 与 `/private/tmp` 是同一处：发现副本必须 `os.path.realpath` 归一，否则同一副本被数两遍。

## 入口：一切经 `ctl.py`（别手搓 cp / pkill）

```
python3 ctl.py doctor [--json]      # 体检，有 ERR 则 exit 1；末尾直接告诉你能不能安全重部署
python3 ctl.py status  [--json]     # 进程 / 端口 / 副本 / attempt 台账 / 日志体积
python3 ctl.py tail    [--src shim,proxy,main,design --since 30m --level warn --attempt N --follow]
python3 ctl.py explain [--json]     # 事件流 × 台账 × §7 失效表 → 根因候选（排查从这里开始）
python3 ctl.py snapshot [--src shim,proxy,main,design --since 30m --level warn --events N --inspect N --noise --json]
                                    #   --json 带 `stage` 块（与 TUI 的五段视图同一份判定，别在别处再算一遍）
python3 ctl.py tui [--refresh 3]   # curses 版 snapshot：**五段视图（一次生成卡在哪一段、是不是超时）**+ 三盏灯
                                    #   + Design 18188 + 合流时间线 + 1-0 钻取（↑↓/jk 滚动）
                                    #   + n 折叠/展开心跳与高频轮询 + f 切到 design（Design 视图收起 LibTV 明细；有 ERR 则 exit 1）
                                    #     Design 屏的主角是**四段**（① 会话素材 ② 会话提交 ③ 远端执行 ④ 产物回传）：
                                    #     Design 没有 attempt 台账、没有托管启动段、没有「入库」信号 → 段边界由
                                    #     `ctl.design_attempt()` 从 `http.request` 现推；判据只在 `ctl.design_stage_state()`
                                    #     一处（`design_stage_lines` 排版、`snapshot --json` 的 `design_stage` 块同源），
                                    #     ③ 终点 = 台账里的远端收线帧（`generation.finish`），没台账才退回第一个 `/view`；
                                    #     ④ 用 `/view` 的 `durationMs` 求和；③ 的预算：同签名（`sig`）历史满 3 次 → 同类实测
                                    #     p50/p90（`budget_source="cohort"`），否则内置经验（`"builtin"`）；
                                    #     采样 N/M、节点名、`queue_remaining` 来自 `design_proxy` 的只读 WS 旁路（`remote.*`）
                                    #     与提交后自己开的 `h3d-probe-*` 探针（浏览器那条断了也还有帧）；
                                    #     终点措辞只说「产物已回传」，**不写「已交付」**；
                                    #     `bind_failed` / `managedBy` 非我方 → 四段一律灰、先修反代（详见 MINIMAX-DESIGN §2）
                                    #   + d 切「明细页」：全量体检（含 OK/INFO，与页脚计数同源）+ 台账 / comfy job / 端口
                                    #     终端矮到装不下时底栏给「↕ a-b/c」，↑↓/jk、Home/End、PgUp/PgDn 滚正文（时间线先少显示几条、
                                    #     钻取窗口保底不丢），别把「按了没反应」当成键位坏了
                                    #   五段 = ① 托管启动 ② 选路提交 ③ 远端执行 ④ 产物回传 ⑤ 交付入库（判据与预算见 DESIGN §8.6.1）；
                                    #   条形是「已用 ÷ 该段 p50 预算」不是完成度（填满=到 p50，整条 `▓`=已超 p50），
                                    #   ① 没有起点时画 `─`（复用 runtime）不假装 0 秒；
                                    #   空闲那一屏复盘上次 attempt（全程 vs 同类 p50/p90、慢在哪段），别留空判断行
                                    #   取数在后台线程（一屏 = 日志尾部 + 体检，首屏最坏几秒），主线程只画最近快照，
                                    #   --refresh 只管热半屏（日志游标 + 台账，每 tick 现读）；体检与进程/服务现场
                                    #   按 COLD_TTL(30s) 复用、锚点按内容指纹缓存、远端按 REMOTE_TTL/退避；
                                    #   ③ 段的证据来自 shim 的 30s 心跳 → 刷得再快它也不会更早动，别去轮询 /queue
                                    #   （r = 体检类缓存全部作废现跑；--no-cache / H3_CTL_NO_CACHE=1 连日志游标一起绕过）
python3 ctl.py smoke [--since 3h --attempt N --json]  # --since 默认 3h；要覆盖最近 4h 可显式传 4h
                       # 真跑一次之后的冒烟判定（只读）：事件链齐全 / 两侧失败码缺席 / 台账终态 /
                       #   产物不变量 / 成片同 sha 回流；不驱动 GUI，判定别靠回忆（有 FAIL 则 exit 1）
python3 ctl.py generate [--prompt TEXT] [--appear 180 --wait 600] [--find-timeout 90 --tab 项目名]
                       [--no-wait] [--dry-run] [--allow-parallel] [--json]
                       # 可重放的「点画布」：AppleScript 走辅助功能 → 描述含「输入 @ 引用节点」的输入框 + 右下「发送」
                       #   几何配对；保存并还原剪贴板，粘贴后按 Return（AX 点发送不触发 React onClick）；
                       #   提示词必须含 GENERATE_TOKEN，否则可能落云端链路；attempt 只按台账 ordinal 认，不靠时间戳。
                       #   枚举不到提交对时在 --find-timeout 窗口内重试（画布 DOM 只在项目页被激活后才挂进 AX 树）；
                       #   **每轮重试前先查台账**：ordinal 已前进 = 上次提交只是落地慢，直接 Refused 而不是再点一次；
                       #   --tab 用 CGEvent 真点顶部标签页（标签是 React 组件，AXPress/AXPick/AXSelected 都不生效）。
                       #   画布上一个 attempt 在飞时「发送」会变「处理中」→ 没有并发入口（§11.2）；
                       #   --allow-parallel 只松我方 assert_no_running，别指望真能并行。
                       #   它只触发 + 追终态，契约判定仍是 smoke —— 闭环就是 generate → smoke
python3 ctl.py build   [--deploy [--seed]] [--bundle APP] [--no-shim]
                       [--orig ORIG.asar] [--seed-from APP]
                       # --orig/--seed-from 用于官方新版尚未装入 /Applications 时从下载产物构建；
                       # orig 的同名 .unpacked 必须配对
python3 ctl.py start   [--no-proxy | --no-app] [--bundle APP --wait SEC] [--once] [--refresh 3] [--dry-run]
                       # 一键：通路 2 端口齐了 / 补丁副本在跑了就跳过，缺什么补什么，然后直接进 TUI
                       #   常驻 proxy 副本过期（doctor 的「常驻 proxy 副本 == 工作区」）会自动同步 + 重启服务，
                       #   不必再手工 install-service --force
                       #   （不 pkill shim、不 spawn shim；/Applications 原版在跑时会拒绝，避免 open 只激活原版）
python3 ctl.py up | down [--shim] | launch [--bundle APP --force --wait SEC] | rollback [--purge …]
                       # launch/start 的 --wait 只等 shim（默认 0 = 不等）；主进程发现窗口约 180 s
python3 ctl.py install-service [--force] | uninstall-service   # 通路 2 常驻：LaunchAgent RunAtLoad + KeepAlive
python3 ctl.py design-install-service [--force] | design-uninstall-service
                       # 第三条线常驻：同一套 TCC 副本规则，服务跑 ~/.hub/plugin-data/comfyui/service/{design_proxy,shim}.py
                       #   （plist 不钉 --data-dir，安装根运行时解析；没装时 doctor 对第三条线一句都不说）
```

`ctl.py start` 另装了一个 macOS 命令 `libtv-h3`（`~/.local/bin/libtv-h3`，参数直接透传给 `start`）；
它只是 `python3 ctl.py start` 的薄包装，仓库改名/挪位置后改 `LIBTV_H3_ROOT`（或重装那个脚本）。

除 `start` 外，写操作都吃 `--dry-run`（打印的就是真正执行的那条命令）与 `--json`（只出计划、不执行）；
`start` 默认进入 TUI，目前只有 `--dry-run`，没有 `--json`。
只读观察类（`doctor` / `status` / `tail` / `explain` / `snapshot` / `smoke` / `tui` / `start`）都吃 `--no-cache`：
锚点指纹、远端退避、体检 TTL、日志游标一律不复用，全部现跑（等价 `H3_CTL_NO_CACHE=1`）——
要判「到底有没有漂移」就用它，别信同进程里重复跑出来的第二遍。

## 硬规则（违反 = 破坏运行中的环境，代码里已有断言）

1. **绝不从 `/Applications/LibTV.app` 启动** —— 那份 asar 没打补丁，启动 = 托管环境起不来（`runtime-start-timeout`）。
2. **有 running 任务时拒绝改运行体** —— 不 pkill shim、不 `build --deploy`、不回滚（→ `H3_INTERRUPTED` / `runtime-crashed`）。
3. **绝不手动 spawn shim** —— 只有主进程会 spawn（`generation++`）；手工起会与受管实例抢同一个 `local-h3`。重载只走 pkill。
4. **绝不碰远端 `launch_comfyui` / `stop_comfyui`**；对远端只读 `/system_stats`。
5. **产物 sha ≠ 正在跑的副本** → 先提示，必须显式 `--deploy` 才覆盖（副本里可能有一次性 `[H3DBG]` 探针，会一并冲掉）。
6. 未获明确授权：不重启/不改动运行中的托管环境、不删文件、不 `git commit`/`push`。
7. 别在仓库目录里 `cp` app bundle：macOS「App 管理」TCC 会一律 `Operation not permitted`。仓库里**不放 bundle**。
   `vendor/app.asar.orig.unpacked` 是指向 `/Applications/…/app.asar.unpacked` 的符号链接（`build.sh` 解包要它配对），
   但**别用 Read/Grep 直读它**（会向用户要 Full Disk Access）——判定补丁状态用 `python3 patch/verify_patch.py`，
   要看内容就复制到 `/tmp` 后在临时目录里查。
8. 绝不往 `build/` 提交大产物：`build/python.exe.prev-*`、`app.asar.patched.from-*` 是回退备份，`.gitignore` 已排除，别 `git add -f`。

## 契约红线（改 `runtime/shim.py` 前必须过一遍，完整见 LibTV-DESIGN §3）

- bootstrap = 56 B（`"H3B1"` + u32BE generation + 16B instance + 32B secret）；attestation 走 **fd 3**，且必须 `close(3)`。
- attestation payload 键序 = `uf` 排序、紧凑 JSON、与主进程重序列化**逐字节相等**；`nodes` 按 UTF-8 字节严格升序且 ⊇ 28 个 requiredNodes。
- challenge 响应 **body 必须为空**，凭证在响应头；签名请求被钉在同一 keep-alive socket → 必须正确回 `Content-Length`。
- 转发前剥掉 6 个 `X-LibTV-H3-*` 签名头；`/system_stats` 只改 4 个字段（os / embedded_python / pytorch_version / devices）。
- history：产物项键集**恰好** `{filename, subfolder, type}`（远端多带 `id`/`metadata` → 每次轮询被拒、任务永远 running）；`outputs` 键 ⊆ `{92} ∪ LoadVideo 节点`。
- 产物落盘：**先落盘再返回 `/history`**；`/view` 按 1 MiB 分块写入 `outputs/` 之外的临时文件，`fsync` 并校验完整后 `os.replace`；0600、`nlink==1`、命名空间目录内恰好 1 个文件；文件名不可改写（完成凭证绑它）。
- 不改 graph、不改产物名、不注册自定义节点。
- 多实例（LibTV-DESIGN §11.1）：`history`/产物/输入素材都是**实例本地**的 → 一台用过的 `prompt_id`/`client_id`/产物坐标
  必须回到那台（`shim-routes.json`），别按显存重新分配；`/upload` 必须 fan-out，ComfyUI 撞名会静默改名
  （`foo_0001.png`），改名即说明那台没有这张图 → 从候选里剔掉，否则 `/prompt` 被上游 400。
- 同流同卡（LibTV-DESIGN §11.1.8）：签名 = `class_type` 集合 + 模型名输入，**别拿全 graph 哈希**（提示词每次不同 → 永不命中）；
  `/ws` 也必须按 `last_sig` 选（它先于 `/prompt`，而 `find_client` 是**硬** sticky，会吞掉 graph 偏好）；
  soft 只在「那台可达且 `queued <= STICKY_MAX_QUEUE`(=1)」时压过 `vram_free` 排序 —— 权重热不值一整条队列。
- 探测只许只读（`/queue`、`/system_stats`）且必须带 TTL（`PROBE_TTL`）：主进程每 ~2 s 轮询 `/history`，
  没缓存就会把每次轮询放大成三路上游请求。③ 段进度用的 `/ws` 探针同样只读：不发控制帧、不写亲和表、不改隧道字节。

## 可观测层约定

- `shim.py` 是**单文件**：部署形态 = 整份文件贴进 `python.exe`，拆模块会全 `ModuleNotFoundError`。事件格式（`_emit`/`ev`/`make_emitter`）由 `proxy.py` `import shim` 复用，别各写一套。
- shim 侧**禁止再往 stderr 打印**：主进程把 stderr 逐行转进 `main*.log`，而那里只认白名单
  （scope `host.local-h3` + 8 类 msg，见 `ctl.py MAIN_MSGS`）——非白名单文本 = 污染唯一可读日志。诊断走 JSONL 事件流。
- 时间戳：两套日志的 `ts` **都是 UTC 带 `Z`**（实测 `main*.log` 里 `+08:00` 出现 0 次），但 `ctl.py` 显示本地钟；
  跨源比较/`--since` 一律先经 `ctl.py _epoch()` 归一，**别拿显示的本地时间当原始 `ts` 去比**（差 8 小时）。
- 事件只说明「发生过的通信」，不证明产物内容一致；shim 事件必须归属 `host_spawned` 为真的那次 `start`，孤儿事件剔除并报 INFO。
- ③ 段（远端执行，占全程九成）的证据只有两条**只读旁路**，都在 shim 已有的 WS 通路上：隧道旁路 `_ws_note()`
  顺路读主进程 `/ws` 上 ComfyUI 推的帧（事件 ≥2 s 节流、单次 attempt ≤120 条、**转写字节不许改**，
  归属判断要在去重之前 —— 别人 job 的 `executing:{node:null}` 会吃掉我们的收线帧）；`_progress_probe()`
  提交后向跑这张图的那台开 `GET /ws?clientId=h3-probe-<pid8>`（只读、不进亲和表、≤4 并发、`prompt_done`/900 s/300 s 静默即关）。
  计数由 30 s 心跳带出（`remote_value/remote_max/remote_at/remote_node/queue_remaining`）。
  台账 `lastProgressPercent` 提交后十几秒就冻结（LibTV 自己关 `/ws`），**别拿它当进度**；
  想看进度也**别去轮询 `/queue`**（响应带整张 prompt 图，MiB 级）。
  `ctl.py` 侧「远端在跑」只认 `remote.*` 帧 —— `http.request` 是主进程打到 shim 本地 `/history` 的轮询，把它算进活性
  = 远端停了屏幕还亮绿。五段的判据只在 `ctl.stage_state()` 一处（`stage_lines` 排版、`stage_json` 序列化、
  `explain` 不叠第二套）；要新证据就加事件，别在观察层再造一个判据。
- Design 那一屏（`f`）的四段判据同样只在一处：`ctl.design_stage_state()`（排版 `design_stage_lines`、
  序列化 `design_stage_json`），证据在 `screen()` 的 `design_evs`（吃全量窗口，不只 `--since`），
  别把 LibTV 五段的段名或 attempt 台账套过去。两屏共用同一套占位词汇与列规则：段名都是 6 显示字符、
  条形起点第 12 格、说明列起点第 48 格（`SEG_TAIL` 用 `pad(cut(tail, …, ellipsis=False), SEG_TAIL)` 按**显示宽度**补，
  **别退回 `{tail:<22}`** —— 全角尾串（「边界未知（并入下一段）」「复用已在跑的 runtime」）会让说明列整体右移两格，
  `test_design_stage_columns_match_the_five_stage_screen` 锁这个不变量。
  四段屏的 `el` 从 `http.request` 现推，但 ③ 的终点**优先**用台账里的收线帧（`generation.finish`），没收线帧才退回
  第一个 `/view`；④ = `/view` 的 `durationMs` 求和。`[帧]`/`[账]` 已在运行体里，且 ③ 的帧有**两条只读源**：
  `design_proxy._ws_tunnel`（浏览器那条流上顺路读）与 `design_proxy.probe_generation()`（提交后自己开
  `GET /ws?clientId=h3d-probe-<pid8>`，复用泛化后的 `shim._progress_probe`，规矩与通路 1 同一条），
  两处都复用 `shim._ws_note()`（**必须**传 `emit=ev, stats=None` —— 两条通路不许写同一个 `STATS`；
  探针还要传 `mine={prompt_id: True}` 与 `on_frame=_gen_frame`），归属 = `GEN_ACTIVE ∪ GEN_ATTR`
  （收线后 600 s 内仍算我们的，否则同块里紧接着的 `status` 帧会被当别人 job 丢掉），台账是
  `<data-dir>/design-generations.jsonl`（0600，`submit`/`finish` 两类行，`sig` 用 `shim.workflow_signature`）；
  两条源同时收线也只落**一行** `finish`（`GEN_ACTIVE.pop` 在锁里），观察层不必认源（`via` 只用于措辞）。
  改这些要授权 + `design-install-service --force`；记账在 `_send_response` **之后**（观察不许拖慢转发）→ 读台账/事件要轮询等待。
- 日志读法 = 按 (inode, 字节偏移) 的**游标**只读新增字节，解析结果按文件缓存，`--since` 只在缓存出的事件上现过滤
  （过滤条件进缓存 = 换窗口读到旧结果的空集）。判据：游标结果必须与「此刻冷读」及改动前实现**逐事件相等**；
  inode 变 / 文件被换小 / 被删 → 退回冷读。怀疑缓存藏住了真漂移就 `--no-cache`（或 `H3_CTL_NO_CACHE=1`），
  别给观察层再加第二套缓存。

## 改动的门禁

- 改补丁 → 只改 `patch/patch_asar.py`（锚点单一事实源）；LibTV 升级后先 `python3 patch/verify_patch.py` 看 DRIFT，修完 `--record` 重写基线，再重部署。
- 改 `runtime/shim.py` → `python3 ctl.py build`（它负责备份旧部署体、写 shebang+全文、0 running 才 pkill、`verify_patch` 复检）；
  **只改 shim 不用 `--deploy`** —— `--deploy` 是覆盖 app 副本里的 asar，运行中的副本会被闸门拒。
  改完 `shim.py`/`proxy.py` 还要 `python3 ctl.py install-service --force`：通路 2 的 LaunchAgent 跑的是受管副本（TCC）。
  第三条线常驻后同理：改 `runtime/design_proxy.py`（或它 `import` 的 `shim.py`）→
  `python3 ctl.py design-install-service --force`，`doctor` 的「常驻 design 副本 == 工作区」是漂移判据。
- 任何改动后：8 个测试套件（含观察层 `test_ctl_observability.py`：日志游标必须与「此刻冷读」和改动前那套实现
  逐事件相等；含第三条线的 `test_design_proxy.py`，它自己用临时目录隔离 `HUB_PLUGIN_DATA_DIR`）
  + `ctl doctor` 必须绿（`build.sh` 末尾会自动跑测试）。
- 真跑过一次生成后：`python3 ctl.py smoke --since 4h`（或 `--attempt N`）判定那次，它断言事件链齐全、
  两侧失败码缺席、台账终态、产物不变量（0600/nlink==1/目录内唯一/sha 与 `output.backfilled` 一致）、
  成片同 sha 回流到项目 resources；只读，**不驱动 GUI**（判定在 `ctl.py do_smoke()`，
  别往 `runtime/` 运行体里塞判定）；单次
  `h3-observation-failed{failures:1}` 只有在 attemptId 精确匹配、无 `h3-observation-abandoned`、
  且 attempt 最终 succeeded/delivered 时才降为 WARN；重复失败、failures>1、未交付或其他失败码仍判 ERR
  （见 LibTV-DESIGN §7/§9）；
  触发那一步用 `ctl generate`
  （要辅助功能授权、项目画布已打开；它会在 Return 前逐闸校验，闸没过就不会提交）。

```
for t in tests/test_*.py; do H3_LOG_DIR=/tmp/h3_test_logs python3 "$t"; done   # 隔离日志，别污染生产
python3 ctl.py doctor
python3 ctl.py smoke --since 4h        # 仅在真跑过一次之后有意义；窗口内没 attempt 会直接 FAIL
```

跑测试需要能连远端 `10.203.3.52:8000`（`test_guardian.py` 走真远端，`/object_info` 约 25 s）。
契约 fixture 在 `/tmp/h3_probe/`（`remote_history.json`、`history.json`、`upload_raw.json`、`upload.json`、`prompt.json`）——
被 `/tmp` 清理后须人工重抓（先按 DESIGN §8.3 在 sidecar 显式开 `debug_dir`；新 history 文件带 prompt_id，
喂 fixture 前按测试需要整理为 `history.json`），**不可伪造**（伪造的 history 会让回归基线失去意义）。

## 已知坑（别在这里重复踩）

- 补丁副本名会漂，可能多副本并存且共用同一个 `local-h3` → 多实例并行会互相踩任务台账。
- 副本主程序的可执行文件名是 **`Contents/MacOS/LibTV Desktop`（带空格）**：pgrep 模式若写成 `…/MacOS/LibTV$`
  会永远匹配不上 → 把成功的启动误判成失败（`ctl.py app_pid()` 曾踩）。用不带 `$` 锚的前缀。
- `open <副本>` 对一份**新拷贝**的 bundle 要先过 syspolicyd 评估 + `local-h3` 重建，进程可能 2 分钟后才出现；
  `ctl launch` 的等待窗口已放到 180 s，别在脚本里自己 `sleep 5` 就判失败。
- LibTV 自动更新会覆盖 `/Applications` 的 `Contents/Resources/app.asar`：`doctor` 比对 `vendor` 与 `/Applications` 的 sha，不同就先刷新 vendor 备份。
  #25 前实测它以 `update-install` 正常退出并升级原版，`/tmp/LibTV-P.app` 的 asar 未被覆盖；重启补丁副本前仍要核对 hash/锚点，别直接启动原版。
- `ctl generate` 快速 AX 遍历找不到发送按钮时会自动用 `entire contents` 回退（`e<N>` 路径）；若在 Return 前
  返回 `paste_missing val=`，先在画布上真实点击一次输入框再重跑（AX focused ≠ React 已拿到原生粘贴焦点）。
- 「终态」≠「已交付」：台账 `phase=succeeded` 之后 `deliveredAtMs` 还会晚几秒才写。`ctl generate` 因此会
  继续轮询到 `--wait` 结束才判；`ctl smoke` 的「心跳 `backfilled` 峰值」要等过一个 30 s 心跳周期再跑，
  否则产物明明已落盘却读到 0（attempt #19 实测：刚跑完就判 → 假 ❌ + 假 WARN）。
- `verify_patch` 里「受管 python.exe == 工作区 shim.py」的 DRIFT **不是补丁漂移**，不阻断 `ctl build`
  （build 末尾的 `deploy_shim` 就是消除它的）；把它算进漂移会让「改 shim → build」这条路径死锁。
- 远端 `vram_free` 低 **≠** 这张卡不能用：实测 `:8001` 只剩 1.06 GB free，钉死它（sidecar `policy=fixed`）
  仍跑通一个 H3（attempt #21，台账跨度 2m41s，smoke 0 提醒），跑完再探那张卡有 22.38 GB free（驻留被释放）
  —— 那 22.9 GB 是上次跑过模型留下的权重，新任务会把它换出。`_pick` 按 `vram_free` 排序只是偏好，**别加显存地板**（会把可用卡误剔）；
  两条通路共用同一批 4090。
- `shim-upstream.json` 只在 shim 启动时读一次（`_apply_upstream_config()` 由 `main()` 调）→ 改或删 sidecar 之后
  必须 `ctl down --shim`（0 running 才允许）重载才生效，别指望运行中的 shim 重新读配置。`ctl down --shim` 会顺带
  bootout 通路 2 的 LaunchAgent，恢复用 `ctl install-service --force`；删掉 sidecar = 回到内置三实例（`policy=vram_free`）。
  `policy=fixed` 时 shim **不发** `route.selected`，在台账时间窗里查不到选路事件不是丢日志（#28–#32 就是这样）。
- 本机 Python 是 3.9：注解要 `from __future__ import annotations`，别用 3.10+ 运行时语法。
- Design 屏上 `/api/view` 的 `Broken pipe` **不是上游故障、别去修转发**：内嵌前端重渲染时中断在途预览下载，
  断的是我方写客户端那一头（上游每请求新建连接，读上游只会 EOF）。`design_proxy` 因此记
  `client.disconnected`（info）而不是 `upstream.error`；混在一起会把一次成功的生成染成 ERR。
- `history` 归一化的「多键」现象不是 ComfyUI bug，而是 LibTV 硬校验（`is()`）与远端 0.49.3 原生响应不匹配；outputs 允许集对 `LoadVideo`/`GetVideoComponents` 的放行还会让它们额外产生输出项（LibTV-DESIGN §3.6）。
- `ctl up` **不能**用 `nohup … &`：那只挡 SIGHUP，proxy 仍在调用方进程组里，AI 的 Shell 一收尾就被整组杀掉
  （症状：当场三端口在听、几分钟后 `doctor` 又报没在听；pid 4531 / 42093 两次都这样）。
  常驻启动一律走 `ctl.py spawn_detached()`（中间进程 `os.setsid()` 后 fork，自己立刻退出）。
  别把 proxy 与 shim 的 `/system_stats` 行为搞混：proxy **原样透传**远端形态（`vram_free`/`torch_vram_*`），
  改那 4 个字段是通路 1 shim 的契约（LibTV-DESIGN §3.4）。
- LaunchAgent **不能直接跑仓库里的 `runtime/proxy.py`**：`~/Documents` 归 TCC 管，launchd 起的后台进程没有
  「文稿文件夹」授权 → 实测 `can't open file …: Operation not permitted`、`last exit code = 2`、
  `state = spawn scheduled`，KeepAlive 变成每 15 s 的失败重试。`ctl install-service` 因此先把
  `proxy.py`+`shim.py` 同步到 `local-h3/proxy/`（proxy 会 `import shim`）再指过去；改了这两个文件要
  `install-service --force` 刷新副本（`doctor` 的「常驻 proxy 副本 == 工作区」会报漂移）。
  `launchctl bootstrap` 在受限上下文里回 `Bootstrap failed: 5`，代码退回 `load -w`；改 plist 前要先 `bootout`。
- 主进程那条 `h3-runtime-vram-headroom-skipped {reason:"missing"}` WARN **不是故障、也别想去修**：
  它读的是主进程对**本机**的 NVIDIA 显存探测（`hostProbe.vramTotalsMib()`），探测只在 `platform==="win32"` 跑，
  Mac 上永远 `void 0` → `reason:"missing"`，跳过的是传给 `prepareLaunch` 的 headroom GiB，启动照常。
  跟 shim 改写 `/system_stats` 那 4 个字段无关（LibTV-DESIGN §7）。
- 判「远端慢」之前先确认本机**真的在同一局域网**：`ping 10.203.3.52` 的 RTT 应是 <5 ms 量级，实测有次 80 ms
  （= 当时不在局域网），那一刻做的「局域网口 vs 公网口」对比没有意义。公网口 `121.17.49.99:8000` 是**同一实例**
  （`vram_free`、`/object_info` 字节数完全一致），ICMP 被过滤（`ping` 100% 丢包）而 HTTP/WS 正常 ——
  我方 shim/proxy/`ctl` 从不 `ping`，别把「ping 不通」当故障，也别把小请求的抖动当快慢结论；
  入口快慢只看 MiB 级响应（`/object_info`、`/view`）的吞吐（LibTV-DESIGN §8.3、RESEARCH §7）。
- `ctl generate` 的「没找到画布 Agent 输入框」是**枚举阶段**的 Refused → 必然没提交（`submit` 还没跑、没按 Return）。
  多跑一次卡（#30 = #29 的重复采样）来自**把已经提交成功的命令重跑一遍**，不是「报错后重试」。
  判提交过没有只认台账 `ordinal`；这套判断已固化在 `discover_composers()`：窗口内重试、每轮重试前查台账
  （ordinal 已前进 → Refused 并给出 `tail --attempt` / `smoke --attempt` 的下一步）、`--tab` 用 CGEvent 切页，
  别在命令外面自己搓重试。
  画布停在首页时，画布那块 DOM 也不会挂进辅助功能树 —— 要先用真指针事件（CoreGraphics）切到项目标签页。
- **档位是节点属性**：lite 建的节点不能就地跑 full（画布 Agent 会拒），要新档位就让它新建节点。
  r2v 只要 **1 张**参考，且参考可以是画布上现存的素材节点（不必手工「上传 → 本地上传」）；
  参考在台账里的路径是 `request.nodeSettings.referenceNodes`（**不是** `request.referenceNodes`，读错会把有参考读成没参考）。
  画布上的参考素材可能被移走，跑前让 Agent 确认参考还在（`@` 提及弹层枚举不到，别指望它）。
