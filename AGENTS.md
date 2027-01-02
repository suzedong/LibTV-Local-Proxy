# AGENTS.md — 仓库工作规则

项目：把 LibTV 画布上的「本机 H3」接到局域网三张 RTX 4090；**不改 LibTV workflow**，只在运行时环境层把
「本机私有 ComfyUI」替换成远端集群。本机 Python 3.9：注解用 `from __future__ import annotations`。

**文档分工（别复制第二份）**：契约、判据、as-built 规格 → `docs/LibTV-DESIGN.md` / `docs/MINIMAX-DESIGN.md`；
逐次真跑台账、sha、逆向与踩坑过程 → `docs/LibTV-RESEARCH.md` §7 / `docs/MINIMAX-DESIGN-RESEARCH.md`。
本文件只保留每次开工都要遵守的规则与入口；细节查对应章节。

## 先读哪份

| 要改/要查 | 先读 |
| --- | --- |
| `runtime/shim.py`、补丁、多实例/产物/亲和 | `LibTV-DESIGN.md` §3（契约承重墙）、§11.1/§11.1.8 |
| `ctl.py`、TUI、日志/台账/观察层、smoke/generate | 同文 §8.6、§8.6.1、§9、§11.11 |
| 部署、上游 sidecar、服务、回滚 | 同文 §8、§10；失效表现查 §7 |
| MiniMax Design（`design_proxy.py`、`ctl.py design-*`、其测试） | `MINIMAX-DESIGN.md` §1/§2/§7；现场调研在其 RESEARCH §1/§2 |
| 演进项是否已做 | `LibTV-DESIGN.md` §11 的标记：已收口别翻旧账，受限/可做先看正文 |

- Design 是**独立第三条线**：`127.0.0.1:18188` → 同一批远端；没有 asar 补丁、guardian、`local-h3/` 或 attempt 台账。
  别把它的 `managedBy`/`.ready`/template installs 套到两条 H3 通路，反之亦然。
  **01-02 已验收收官**：采样边界定格在 MINIMAX-DESIGN §6（未列变体按同类外推，不再逐模板补采样；
  IR 2K 整类因依赖 MiniMax 官方云端服务而退出验收）。后续只有三类事件驱动动作：客户端升级顺序、
  `design_proxy.py`/`shim.py` 改动后 `design-install-service --force`、doctor 副本/staleness 告警。
- 改三条线的结构或入口：同步 `docs/libtv-technical-architecture.svg` 标签（源数据在
  `.archify/architecture-libtv-technical-20261228-232315/candidate.json`）。
- `docs/LibTV-GUIDE.html` 是生成物，**别手改**；源是 `.archify/explainer-libtv-human-guide-20261228-234927/candidate.archify.md`，
  改图后用 `archify finalize explainer <该 md> docs/LibTV-GUIDE.html --json` 重生成，规格与 HTML 同一次提交。
- 两份 TUI PROTOTYPE HTML 只是开发前 mock；判据以 DESIGN §8.6.1 与 MINIMAX-DESIGN §2 为准，改语义时同步原型顶部差异框。

## 两条 H3 通路

| 通路 | 载体 | 生命周期 / 启动者 |
| --- | --- | --- |
| 1 本机 H3 托管 | `patch/patch_asar.py` + `runtime/shim.py` | 随主程序生灭；**只由 LibTV 主进程 spawn**，端口随机 |
| 2 comfy-mcp 当本机 | `runtime/proxy.py`：8188/8189/8190 → 8000/8001/8002（按实例可达性在 `10.203.3.52` / `121.17.49.99` 两条物理链路间自动回退） | 常驻；`python3 ctl.py up` / LaunchAgent。`models` 硬编码回落 8188，proxy 是必经件 |

## 关键路径（副本名会漂，必须动态发现）

```
vendor/app.asar.orig(+ .unpacked 实体目录)   原版备份；缺兄弟目录 build 会 ENOENT
build/app.asar.patched                       唯一补丁产物
/tmp/LibTV-*.app（=/private/tmp/…）           运行副本；可能多个并存，发现后必须 realpath 归一
~/Library/Application Support/LibTV/local-h3/ 受管安装树根
  runtime/*/python_embeded/python.exe        = shebang + shim.py 全文
  proxy/{proxy,shim}.py                      通路 2 LaunchAgent 实际运行的副本（TCC）
  shim-upstream.json                         上游覆盖；只在 shim 启动时读一次（存在 = 钉死，`upstream set` 拒绝）
  upstream-profile.json                      偏好链路档案（lan/wan）；同一批实例的两条物理链路，业务上不区分，
                                             三条线按实例可达性自动回退，`ctl upstream set` 只写偏好
  shim-nodes.json / shim-routes.json         节点缓存 / 实例亲和（0600）
  state/tasks/<attemptId>.json               attempt 台账
~/Library/Application Support/LibTV/logs/     h3-{shim,proxy}.log 与 main*.log 同目录
                                             H3_LOG_DIR 可整体改址（测试必须用它隔离）
```

## 入口：一切经 `ctl.py`，别手搓 cp/pkill

```bash
python3 ctl.py doctor [--json]          # 体检；ERR → exit 1，并提示能否安全重部署
python3 ctl.py status [--json]
python3 ctl.py explain [--json]         # 排查起点：事件 × 台账 × 失效表
python3 ctl.py tail|snapshot [--src shim,proxy,main,design] [--since 30m] [--level warn] [--json]
python3 ctl.py tui [--refresh 3]        # 五段视图；f=Design 四段，d=全量明细，r=作废缓存，u=改偏好链路，q 退出
python3 ctl.py smoke [--since 4h|--attempt N]   # 真跑后的只读契约判定；不驱动 GUI
python3 ctl.py generate [--prompt …] [--tab 项目名] [--no-wait] [--dry-run|--json]
python3 ctl.py build [--deploy] [--seed] [--orig X.asar --seed-from APP]
python3 ctl.py start [--no-proxy|--no-app] [--once] [--dry-run]   # 幂等补齐并进 TUI；会同步过期 proxy 服务副本
python3 ctl.py up|down [--shim] | launch [--bundle APP --force --wait SEC] | rollback [--purge …]
python3 ctl.py upstream status|set lan|wan|sync-background [--dry-run|--json]
                                            # 偏好链路（两条物理链路自动回退，无需 VPN/手切）；set 需 0 running；
                                            # sync-background 只把 comfy-cli background 指到当前可达实例
python3 ctl.py install-service [--force] | uninstall-service
python3 ctl.py design-up|design-down|design-status
python3 ctl.py design-install-service [--force] | design-uninstall-service
python3 ctl.py design-models status-all|enable-all|disable-all|preflight-* [--dry-run|--json]
```

- 除 `start` 外写操作支持 `--dry-run` / `--json`；`start` 只有 `--dry-run`。`start` 另装 `~/.local/bin/libtv-h3`
  薄包装，仓库移动后改 `LIBTV_H3_ROOT` 或重装。
- 只读命令的 `--no-cache`（或 `H3_CTL_NO_CACHE=1`）绕过锚点、远端 TTL/退避、体检与日志游标；
  判漂移用它，`ctl doctor` 本身永远现跑。
- TUI 热半屏（日志游标 + 台账）每 tick 现读；体检/进程现场按 `COLD_TTL` 复用。③ 段证据来自 shim 30 s 心跳，
  刷新更快不会让它更早动；**不要轮询 `/queue` 补进度**（整图 MiB 级）。详见 DESIGN §8.6。

## 硬规则（违反会破坏运行中的环境）

1. **绝不从 `/Applications/LibTV.app` 启动**；那是未打补丁的原版。只启动动态发现的 `/tmp` 补丁副本。
2. **有 running 任务时不改运行体**：不 pkill shim、不 `build --deploy`、不回滚。
3. **绝不手动 spawn shim**；只有主进程能 spawn。重载只在 0 running 时走 `ctl down --shim`。
4. **绝不碰远端 `launch_comfyui`/`stop_comfyui`**；健康/选路探测只读且带 TTL。
5. 产物 sha ≠ 正在跑的副本时，必须显式 `--deploy` 才覆盖（可能冲掉一次性调试探针）。
6. 未获明确授权：不重启/不改动运行中的托管环境、不删文件、不 `git commit`/`push`。
7. 不在仓库里 cp app bundle（TCC 会拒绝），仓库不放 bundle；不直读 `vendor/*.unpacked` 符号链接
   （会触发 Full Disk Access），判定用 `patch/verify_patch.py`，要看内容先复制到 `/tmp`。
8. 不提交 `build/` 大产物或备份（`.gitignore` 已排除，别 `git add -f`）。

## 改动门禁

| 改了什么 | 必做 |
| --- | --- |
| 补丁锚点 | 只改 `patch/patch_asar.py`；LibTV 升级后先 `verify_patch.py`，DRIFT 修好再 `--record` 基线、重部署 |
| `runtime/shim.py` | `python3 ctl.py build`（备份、写部署体、0 running 才重载、复检）；**只改 shim 不要 `--deploy`** |
| `shim.py` / `proxy.py` | 再 `ctl.py install-service --force`，刷新 LaunchAgent 的 TCC 副本 |
| `design_proxy.py` / 其引用的 `shim.py` | 先获授权重载，再 `ctl.py design-install-service --force`；doctor 的副本一致性是漂移判据 |
| 任何改动 | 跑全部 `tests/test_*.py` + `ctl.py doctor`；真跑过生成后再 `smoke --since 4h`（或 `--attempt N`） |

```bash
for t in tests/test_*.py; do H3_LOG_DIR=/tmp/h3_test_logs python3 "$t"; done
python3 ctl.py doctor
```

- 测试需连 `10.203.3.52:8000`（guardian 走真远端）。契约 fixture 在 `/tmp/h3_probe/`；丢失后按 DESIGN §8.3
  开 `debug_dir` 人工重抓，**不可伪造**。
- `smoke` 是只读判定，不驱动 GUI；`generate` 只负责触发和追终态，闭环是 `generate → smoke`。
  单次 `h3-observation-failed{failures:1}` 的降级条件见 DESIGN §9，其余失败仍判 ERR。
- **不要仅因行数机械拆分 `ctl.py`**：测试大量直接替换 `ctl.<name>`/全局变量，函数拆到别的模块后全局查找会变，
  monkeypatch 与缓存语义容易失效。文件内顺序：体检/探测 → 日志游标/explain → smoke → generate/AX →
  五段与 Design 判定/TUI → 部署/服务 → design 命令 → argparse；用 Grep 定位后按区间读，别整文件载入。
  要拆先按 `generate` / `design` 等子系统迁移并同步测试，作为独立重构验证。

## 契约与观察红线

改 `runtime/shim.py` 前逐条读 DESIGN §3；最容易造成永久 running/产物拒绝的是：

- bootstrap 56 B；attestation 走 **fd 3 且必须关闭**；payload 键序与 nodes 排序/数量逐字节符合契约。
- challenge 响应 **body 为空**、凭证在头；签名连接钉在同一 keep-alive socket，必须正确回 `Content-Length`。
- 转发前剥 6 个 `X-LibTV-H3-*` 头；`/system_stats` 只改规定的 4 个字段。**proxy 原样透传远端 stats，别把两者混改。**
- history 产物项键集**恰好** `{filename, subfolder, type}`；`outputs` 只允许规定节点。
- 先落盘再回 `/history`；`/view` 临时文件 `fsync` + 校验后 `os.replace`；0600、`nlink==1`、命名空间内唯一、文件名不可改。
- 不改 graph/产物名，不注册自定义节点。实例本地的 history/产物/素材必须按亲和回原实例；`/upload` 必须 fan-out。
- 同流同卡签名 = `class_type` 集合 + 模型名输入（**不是全 graph hash**）；`/ws` 按 `last_sig` 选路。

可观测层：

- `shim.py` 必须保持**单文件**（整份贴进 `python.exe`）；事件格式由 `proxy.py import shim` 复用。
  shim 禁止写 stderr（会进主进程白名单外日志），诊断走 JSONL。
- 两套日志原始 `ts` 都是 UTC `Z`，显示才是本地钟；跨源比较先过 `ctl._epoch()`。shim 事件须归属 `host_spawned`
  为真的那次 start，孤儿事件剔除；事件只证明通信，不证明产物内容一致。
- 五段判据只在 `ctl.stage_state()`；排版/序列化/`snapshot --json` 同源，`explain` 不另造判定。
  远端活性只认 `remote.*` 帧，**不认 `/history` 的 `http.request` 轮询**。`lastProgressPercent` 会冻结。
- Design 四段判据只在 `ctl.design_stage_state()`；别套 attempt 台账或五段名称。帧归属、`finish` 去重与记账时机
  （响应之后）见 `MINIMAX-DESIGN.md` §2。两屏列宽由显示宽度计算，
  `test_design_stage_columns_match_the_five_stage_screen` 锁死，别退回 `{tail:<22}`。
- 两条 WS 通路复用 `shim._ws_note()` 时必须 `emit=ev, stats=None`，禁止共用 `STATS`；归属判断先于帧去重。
- 日志游标必须与「此刻冷读」逐事件相等；inode 变化/截断/删除退回冷读。怀疑缓存藏漂移就 `--no-cache`，
  别在观察层另加第二套缓存。

## 高频坑（完整解释查 DESIGN §7/§8/§11.11 与 RESEARCH §7）

- 多份 `/tmp/LibTV-*.app` 可能共用同一 `local-h3`，并行副本会互踩台账；可执行名是 `LibTV Desktop`（带空格）。
- 新副本首次启动可能要 ~180 s（syspolicyd + 重建），别 `sleep 5` 就判失败；自动更新后先核对 asar hash/锚点。
- `verify_patch` 报「受管 python.exe != 工作区 shim.py」**不是补丁漂移**，不阻断 `build`（末尾会部署消除）。
- sidecar 改/删后只在 shim 重启时生效：`down --shim`（会顺带 bootout 通路 2 服务）再按需 `install-service --force`；
  `policy=fixed` 不发 `route.selected`，查不到选路事件不是丢日志。
- `vram_free` 低不等于不能跑（权重驻留会被换出），**别加显存地板**；两条通路共用同一批 4090。
- `phase=succeeded` 不等于 `deliveredAtMs` 已写；smoke 的 backfilled 峰值要等过一个 30 s 心跳周期。
- `ctl generate` 找不到输入框 = 没提交；返回 `paste_missing` 先真实点击画布输入框。重试只认台账 `ordinal`，
  已前进就拒绝再点，别在命令外自己重试。画布在首页时先用真指针事件切项目标签。LibTV 无并发入口，
  `--allow-parallel` 只松我方闸门。
- 档位是节点属性：lite 节点不能就地跑 full；r2v 只要 1 张参考，台账路径是 `request.nodeSettings.referenceNodes`；
  跑前确认参考素材仍在画布上。
- Design `/api/view` 的 `Broken pipe` 多为前端取消预览，记 `client.disconnected`，**不是上游故障，别修转发**。
- `h3-runtime-vram-headroom-skipped {reason:"missing"}` 是 Mac 无 NVIDIA 本机探测的正常 WARN，别修。
- `ctl up` 不能用 `nohup &`（会被进程组回收），必须走 `spawn_detached()`；launchd 也不能直接跑 TCC 保护的仓库路径。
- 判远端慢先确认在同一局域网；公网口与局域网口是同一实例，ICMP 被过滤不代表 HTTP/WS 故障，吞吐只看 MiB 级响应。
- `10.203.3.52` 与 `121.17.49.99` 是同一批 3 个实例的**两条物理链路**，业务上不区分，只是不想依赖 VPN
  （VPN 客户端断网不能自动重启）。`shim.resolve_cluster()` 逐实例挑可达入口（5 s TTL + 滞回，偏好链路变了清滞回），
  两条链路全断才回落偏好入口让上层照常报 unreachable；shim/proxy 运行期自动回退，Design 反代在启动时解析
  （保护 01-02 亲和验收）。`upstream-profile.json` 的 `profile` 只表示**偏好链路**，不是业务模式；
  `ctl upstream set`/TUI `u` 写偏好并重启三条线（有 running / 新地址全不通 / sidecar 钉死时拒绝）；
  `ctl upstream sync-background` 只改 comfy-cli 的 `background` 键到当前可达实例，doctor 按可达性判。
  别再拿「公网暴露 WARN」「切回局域网」「VPN 是前提」当结论。
